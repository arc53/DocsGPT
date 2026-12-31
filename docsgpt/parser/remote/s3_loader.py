import hashlib
import io
import json
import logging
import mimetypes
import os
import tempfile
from contextlib import closing
from typing import Any, Dict, Iterable, List, Mapping, Optional

from docsgpt.core.settings import settings
from docsgpt.core.url_validation import HostLookupError, SSRFError, validate_url
from docsgpt.parser.connectors.listing_filter import EXCLUDED_TYPE, FILE_TOO_BIG, ListingFilter, listed_size
from docsgpt.parser.file.base_parser import OcrRefusedError
from docsgpt.parser.file.constants import SUPPORTED_SOURCE_DOCUMENT_EXTENSIONS, SUPPORTED_SOURCE_IMAGE_EXTENSIONS
from docsgpt.parser.file.ocr_parser import OcrLanguageError
from docsgpt.parser.file.ocr_usage import ocr_is_off
from docsgpt.parser.file.tesseract import LanguageWarning
from docsgpt.parser.incremental import EMPTY, IMAGE_OCR_OFF, NO_TEXT, UNDECODABLE, SkippedFile
from docsgpt.parser.ingest_limits import check_file_count
from docsgpt.parser.parse_record import incomplete_ocr
from docsgpt.parser.remote.base import GONE_STATUSES, BaseRemote
from docsgpt.parser.remote.remote_documents import remote_identity
from docsgpt.parser.schema.base import Document
from docsgpt.security.safe_url import UnsafeUserUrlError, check_connections
from docsgpt.storage.db.document_identity import document_facts, s3_key, upstream_time

try:
    import boto3
    from botocore.exceptions import ClientError, NoCredentialsError
except ImportError:
    boto3 = None

logger = logging.getLogger(__name__)

# The reader's own keys on a parsed file (its temporary name, its token count):
# not the parser's, so not carried onto the S3 document.
_READER_KEYS = {"title", "source", "file_path", "filename", "file_name", "token_count"}
# What S3 answers for an object stored without a content type: no type at all.
_NO_CONTENT_TYPE = {"binary/octet-stream", "application/octet-stream"}
# Content types that uploaders guess for files the loader reads: TypeScript has the extension of an MPEG
# transport stream, and Office files are ZIP containers. For these pairs only, the type excludes nothing.
_MISLEADING_TYPES = {
    ".ts": "video/mp2t",
    ".docx": "application/zip",
    ".xlsx": "application/zip",
    ".pptx": "application/zip",
}


def download_policy_key() -> str:
    """Identify the download rules used to admit an S3 object, including GET-only MIME checks."""
    types = sorted({entry.strip().lower() for entry in settings.INGEST_EXCLUDE_TYPES})
    policy = json.dumps([settings.INGEST_MAX_FILE_BYTES, types])
    return hashlib.sha256(policy.encode()).hexdigest()


def is_image(key: str) -> bool:
    """Whether an object is an image the loader reads while OCR is on, by its extension."""
    return os.path.splitext(key)[1].lower() in SUPPORTED_SOURCE_IMAGE_EXTENSIONS


def _reads_images() -> bool:
    """Whether images are read now: OCR is on for the server, and for the source being loaded.

    The source's switch is known only inside ``ocr_usage.ocr_turned_off``, which wraps the
    listing, its fingerprint and the load.
    """
    return bool(settings.OCR_ENABLED) and not ocr_is_off()


def _read_body(body: Any, limit: int) -> Optional[bytes]:
    """Read through EOF or the first byte over the limit, even when the stream returns short reads.

    Args:
        body: The open GetObject response body.
        limit: Maximum bytes to accept. Zero allows any size.

    Returns:
        The complete object or None when it is too large. Never return a prefix to a parser.
    """
    if not limit:
        return body.read()
    content = io.BytesIO()
    while content.tell() <= limit:
        chunk = body.read(min(64 * 1024, limit + 1 - content.tell()))
        if not chunk:
            return content.getvalue()
        content.write(chunk)
    return None


def carried_parser_metadata(documents: Iterable[Any], temp_name: str) -> Dict[str, Any]:
    """The parser's metadata of a file parsed to several documents, for the one document they are joined into.

    Finding 6: the S3 loader joins a parsed file's documents (a PDF's pages)
    into one text, which used to drop everything the parser said about it.
    A key every document gives the same value (the engine, a page count, OCR
    diagnostics) is the file's and is kept; one that differs between them (a
    page number) described a part and is dropped. The reader's own keys are
    left out, and its title too unless it is the parser's (not the temporary
    file's name). File-level keys stay on the document only (chunks never
    carry them, D20); the file's parse record travels as ``Document.parse``
    (``S3Loader.parse_records``).

    Args:
        documents: The parsed documents.
        temp_name: The name of the temporary file they were parsed from.

    Returns:
        ``{key: value}`` to carry; ``title`` only when the parser gave one.
    """
    metadatas = [doc.extra_info for doc in documents if isinstance(getattr(doc, "extra_info", None), dict)]
    if not metadatas:
        return {}
    shared = {
        key: value for key, value in metadatas[0].items()
        if all(key in meta and meta[key] == value for meta in metadatas[1:])
    }
    title = shared.get("title")
    carried = {key: value for key, value in shared.items() if key not in _READER_KEYS and value is not None}
    if isinstance(title, str) and title.strip() and title != temp_name:
        carried["title"] = title
    return carried


def object_facts(response: Dict[str, Any]) -> Dict[str, Any]:
    """What a ``GetObject`` response says about an object (M04, ``document_facts``).

    ``version`` is its ``ETag``; its ``LastModified`` is when it last changed;
    its ``ContentType`` is its media type unless S3 only defaulted one;
    ``origin`` keeps its ``VersionId`` (a versioned bucket), size and user
    metadata (:func:`_user_metadata`). Read from the response the load already has: nothing is requested.
    """
    content_type = response.get("ContentType")
    version_id = response.get("VersionId")
    size = response.get("ContentLength")
    return document_facts(
        version=response.get("ETag"),
        media_type=None if str(content_type or "").lower() in _NO_CONTENT_TYPE else content_type,
        origin_modified_at=response.get("LastModified"),
        origin={
            "version_id": version_id if version_id != "null" else None,
            "size": size if isinstance(size, int) and not isinstance(size, bool) else None,
            "metadata": _user_metadata(response.get("Metadata")),
        },
    )


def _user_metadata(metadata: Any) -> Optional[List[Dict[str, str]]]:
    """An object's user metadata as ``[{"name", "value"}]`` sorted by name.

    A list of pairs rather than an object keyed by the user's own names, so a
    store that maps every metadata key to a field (Elasticsearch) gains two
    fields, not one per name anyone ever used.
    """
    if not isinstance(metadata, dict):
        return None
    return [{"name": str(name), "value": str(value)} for name, value in sorted(metadata.items())]


class S3EndpointRefused(ValueError):
    """An S3 source's custom endpoint is at an address that may not be connected to; loading again won't help."""


def _check_client_connections(client: Any) -> None:
    """Make every connection of an S3 client go to an address that passed the check for user-supplied URLs.

    botocore has no public setting for the connections it opens, so this
    reaches for the client's own HTTP session: its CA bundle, timeouts and
    pool size stay as configured. A botocore that keeps them elsewhere raises
    ``AttributeError`` here instead of connecting unchecked.

    Args:
        client: The client, before its first request.
    """
    check_connections(client._endpoint.http_session._manager)
    client.meta.events.register_first("needs-retry.s3", _raise_refused_address)


def _raise_refused_address(caught_exception: Optional[Exception] = None, **_: Any) -> None:
    """End a request whose endpoint resolved to a refused address: a retry would only repeat the answer.

    A botocore ``needs-retry`` handler; any other outcome is left to botocore's own.

    Raises:
        S3EndpointRefused: The endpoint's host may not be connected to, worded as at the start of a load.
    """
    refused = getattr(caught_exception, "kwargs", {}).get("error")
    if isinstance(refused, UnsafeUserUrlError):
        raise S3EndpointRefused(f"Invalid S3 endpoint_url: {refused}") from caught_exception


# Plain-text suffixes the loader reads directly (no document parser).
_TEXT_EXTENSIONS = {
        ".txt",
        ".md",
        ".markdown",
        ".rst",
        ".json",
        ".xml",
        ".yaml",
        ".yml",
        ".py",
        ".js",
        ".ts",
        ".jsx",
        ".tsx",
        ".java",
        ".c",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".go",
        ".rs",
        ".rb",
        ".php",
        ".swift",
        ".kt",
        ".scala",
        ".html",
        ".css",
        ".scss",
        ".sass",
        ".less",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".sql",
        ".r",
        ".m",
        ".mat",
        ".ini",
        ".cfg",
        ".conf",
        ".config",
        ".env",
        ".gitignore",
        ".dockerignore",
        ".editorconfig",
        ".log",
        ".csv",
        ".tsv",
    }


class S3Loader(BaseRemote):
    """Load documents from an AWS S3 bucket."""

    def __init__(self):
        if boto3 is None:
            raise ImportError(
                "boto3 is required for S3Loader. Install it with: pip install boto3"
            )
        self.s3_client = None
        #: The objects of the last load left out because OCR was refused for
        #: it (``{key: reason}``): they have no text without OCR. Not gone
        #: from the bucket, so a sync keeps what the source has of them.
        self.ocr_refused: Dict[str, str] = {}
        self.ocr_language_warnings: Dict[str, LanguageWarning] = {}
        #: What the last load read about each object (M04), by key: the
        #: parser's metadata of a parsed document (``carried_parser_metadata``)
        #: and the ``GetObject`` response's facts (``object_facts``).
        self.parser_metadata: Dict[str, Dict[str, Any]] = {}
        self.parse_records: Dict[str, Dict[str, Any]] = {}
        self.object_facts: Dict[str, Dict[str, Any]] = {}
        #: ``{key: reason}`` of the objects the last load listed but could not
        #: download (throttled, a 5xx, refused; not one deleted since the
        #: listing): a sync keeps their indexed chunks (D1).
        self.fetch_failed: Dict[str, str] = {}
        #: Revisions excluded by policy or read whole with no text to index (``UNREADABLE_REASONS``),
        #: separate from both failures and indexed validators.
        self.skipped: Dict[str, SkippedFile] = {}
        #: Set by the worker before a load: the parse settings it reads files with, and what the last
        #: sync skipped. An object it read whole without finding text isn't read, nor billed, again.
        self.read_with: Optional[str] = None
        self.held_skips: Mapping[str, SkippedFile] = {}
        self.gone: set[str] = set()
        self.listing_changed = False
        #: What the last listing said of each object, by key: ``ETag``, ``LastModified``, ``Size``.
        self.listed: Dict[str, Dict[str, Any]] = {}
        # ``(bucket, prefix, keys)`` of the last listing, reused by a load of the same objects.
        self._listing: Optional[tuple] = None
        #: Only a complete listing establishes that an unlisted key is gone.
        #: A GET can independently confirm the deletion of a listed object.
        self.listing_complete = False
        self._listing_cut_short = False

    def _normalize_endpoint_url(self, endpoint_url: str, bucket: str) -> tuple[str, str]:
        """
        Normalize endpoint URL for S3-compatible services.

        Detects common mistakes like using bucket-prefixed URLs and extracts
        the correct endpoint and bucket name.

        Args:
            endpoint_url: The provided endpoint URL
            bucket: The provided bucket name

        Returns:
            Tuple of (normalized_endpoint_url, bucket_name)
        """
        import re
        from urllib.parse import urlparse

        if not endpoint_url:
            return endpoint_url, bucket

        parsed = urlparse(endpoint_url)
        host = parsed.netloc or parsed.path

        # Check for DigitalOcean Spaces bucket-prefixed URL pattern
        # e.g., https://mybucket.nyc3.digitaloceanspaces.com
        do_match = re.match(r"^([^.]+)\.([a-z0-9]+)\.digitaloceanspaces\.com$", host)
        if do_match:
            extracted_bucket = do_match.group(1)
            region = do_match.group(2)
            correct_endpoint = f"https://{region}.digitaloceanspaces.com"
            logger.warning(
                f"Detected bucket-prefixed DigitalOcean Spaces URL. "
                f"Extracted bucket '{extracted_bucket}' from endpoint. "
                f"Using endpoint: {correct_endpoint}"
            )
            # If bucket wasn't provided or differs, use extracted one
            if not bucket or bucket != extracted_bucket:
                logger.info(f"Using extracted bucket name: '{extracted_bucket}' (was: '{bucket}')")
                bucket = extracted_bucket
            return correct_endpoint, bucket

        # Check for just "digitaloceanspaces.com" without region
        if host == "digitaloceanspaces.com":
            logger.error(
                "Invalid DigitalOcean Spaces endpoint: missing region. "
                "Use format: https://<region>.digitaloceanspaces.com (e.g., https://lon1.digitaloceanspaces.com)"
            )

        return endpoint_url, bucket

    def _init_client(
        self,
        aws_access_key_id: str,
        aws_secret_access_key: str,
        region_name: str = "us-east-1",
        endpoint_url: Optional[str] = None,
        bucket: Optional[str] = None,
    ) -> Optional[str]:
        """
        Initialize the S3 client with credentials.

        Returns:
            The potentially corrected bucket name if endpoint URL was normalized
        """
        from botocore.config import Config

        client_kwargs = {
            "aws_access_key_id": aws_access_key_id,
            "aws_secret_access_key": aws_secret_access_key,
            "region_name": region_name,
        }

        logger.info(f"Initializing S3 client with region: {region_name}")

        corrected_bucket = bucket
        if endpoint_url:
            # Normalize the endpoint URL and potentially extract bucket name
            normalized_endpoint, corrected_bucket = self._normalize_endpoint_url(endpoint_url, bucket)
            logger.info(f"Original endpoint URL: {endpoint_url}")
            logger.info(f"Normalized endpoint URL: {normalized_endpoint}")
            logger.info(f"Bucket name: '{corrected_bucket}'")

            try:
                normalized_endpoint = validate_url(normalized_endpoint)
            except HostLookupError as e:
                raise ValueError(f"Invalid S3 endpoint_url: {e}") from e
            except SSRFError as e:
                raise S3EndpointRefused(f"Invalid S3 endpoint_url: {e}") from e

            client_kwargs["endpoint_url"] = normalized_endpoint
            # Use path-style addressing for S3-compatible services
            # (DigitalOcean Spaces, MinIO, etc.). No proxy, whatever the
            # environment says: it would resolve the endpoint's name itself.
            client_kwargs["config"] = Config(s3={"addressing_style": "path"}, proxies={})
        else:
            logger.info("Using default AWS S3 endpoint")

        self.s3_client = boto3.client("s3", **client_kwargs)
        if endpoint_url:
            _check_client_connections(self.s3_client)
        logger.info("S3 client initialized successfully")

        return corrected_bucket

    def is_text_file(self, file_path: str) -> bool:
        """Determine if a file is a text file based on extension."""
        text_extensions = _TEXT_EXTENSIONS

        file_lower = file_path.lower()
        for ext in text_extensions:
            if file_lower.endswith(ext):
                return True

        mime_type, _ = mimetypes.guess_type(file_path)
        if mime_type and (
            mime_type.startswith("text")
            or mime_type in ["application/json", "application/xml"]
        ):
            return True

        return False

    def is_supported_document(self, file_path: str) -> bool:
        """Check if file is a supported document type for parsing."""
        # The upload whitelist plus the historical S3 list, so an object the
        # upload API accepts is never silently skipped here.
        document_extensions = (set(SUPPORTED_SOURCE_DOCUMENT_EXTENSIONS) - _TEXT_EXTENSIONS) | {
            ".pdf",
            ".docx",
            ".doc",
            ".xlsx",
            ".xls",
            ".pptx",
            ".ppt",
            ".epub",
            ".odt",
            ".rtf",
        }

        file_lower = file_path.lower()
        for ext in document_extensions:
            if file_lower.endswith(ext):
                return True

        return False

    def list_objects(self, bucket: str, prefix: str = "") -> List[str]:
        """
        List all objects in the bucket with the given prefix.

        Args:
            bucket: S3 bucket name
            prefix: Optional path prefix to filter objects

        Returns:
            List of object keys
        """
        objects = []
        self.listed = {}
        paginator = self.s3_client.get_paginator("list_objects_v2")
        # botocore stops without an error when a page says there is more but
        # names no continuation token (some S3-compatible services).
        # No response page at all is not a confirmed empty prefix.
        self._listing_cut_short = True

        logger.info(f"Listing objects in bucket: '{bucket}' with prefix: '{prefix}'")
        logger.debug(f"S3 client endpoint: {self.s3_client.meta.endpoint_url}")

        try:
            page_count = 0
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                page_count += 1
                self._listing_cut_short = bool(page.get("IsTruncated"))
                logger.debug(f"Processing page {page_count}, keys in response: {list(page.keys())}")
                if "Contents" in page:
                    for obj in page["Contents"]:
                        key = obj["Key"]
                        if not key.endswith("/"):
                            objects.append(key)
                            # What the listing says, for a conditional read (D22).
                            self.listed[key] = {
                                name: obj.get(name) for name in ("ETag", "LastModified", "Size") if name in obj
                            }
                            logger.debug(f"Found object: {key}")
                else:
                    logger.info(f"Page {page_count} has no 'Contents' key - bucket may be empty or prefix not found")

            logger.info(f"Found {len(objects)} objects in bucket '{bucket}'")
            if self._listing_cut_short:
                logger.warning(f"The listing of bucket '{bucket}' ended without a final page")

        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            error_message = e.response.get("Error", {}).get("Message", "")
            logger.error(f"ClientError listing objects - Code: {error_code}, Message: {error_message}")
            logger.error(f"Full error response: {e.response}")
            logger.error(f"Bucket: '{bucket}', Prefix: '{prefix}', Endpoint: {self.s3_client.meta.endpoint_url}")

            if error_code == "NoSuchBucket":
                raise Exception(f"S3 bucket '{bucket}' does not exist")
            elif error_code == "AccessDenied":
                raise Exception(
                    f"Access denied to S3 bucket '{bucket}'. Check your credentials and permissions."
                )
            elif error_code == "NoSuchKey":
                # This is unusual for ListObjectsV2 - may indicate endpoint/bucket configuration issue
                logger.error(
                    "NoSuchKey error on ListObjectsV2 - this may indicate the bucket name "
                    "is incorrect or the endpoint URL format is wrong. "
                    "For DigitalOcean Spaces, the endpoint should be like: "
                    "https://<region>.digitaloceanspaces.com and bucket should be just the space name."
                )
                raise Exception(
                    f"S3 error: {e}. For S3-compatible services, verify: "
                    f"1) Endpoint URL format (e.g., https://nyc3.digitaloceanspaces.com), "
                    f"2) Bucket name is just the space/bucket name without region prefix"
                )
            else:
                raise Exception(f"S3 error: {e}")
        except NoCredentialsError:
            raise Exception(
                "AWS credentials not found. Please provide valid credentials."
            )

        return objects

    def _skip(self, key: str, reason: str, response: Optional[dict] = None) -> None:
        """Record the skipped revision, preferring the object actually returned to the earlier listing."""
        version = (response or {}).get("ETag") or self.listed.get(key, {}).get("ETag")
        self.skipped[key] = SkippedFile(
            id=key, path=key, version=version, reason=reason,
            limit=settings.INGEST_MAX_FILE_BYTES if reason == FILE_TOO_BIG else None,
            read_with=self.read_with if reason == NO_TEXT else None,
        )

    def _still_without_text(self, key: str) -> bool:
        """Whether the last sync read this version of an object, with the same settings, and found no text in it."""
        held = self.held_skips.get(key)
        if (
            held is None or held.reason != NO_TEXT or not held.read_with or held.read_with != self.read_with
            or not held.version or held.version != self.listed.get(key, {}).get("ETag")
        ):
            return False
        self.skipped[key] = held
        return True

    def _eligible(self, key: str, policy: ListingFilter) -> bool:
        """Apply the rules available at listing time before counting files or trusting an old ETag."""
        size = listed_size(self.listed.get(key, {}).get("Size"))
        reason = policy.skip_reason(key, size=size)
        if not reason and not (self.is_text_file(key) or self.is_supported_document(key)):
            if not is_image(key):
                reason = EXCLUDED_TYPE
            elif not _reads_images():
                # It has no text without OCR, so it is not downloaded.
                reason = IMAGE_OCR_OFF
        if reason:
            # A zero-byte marker (``_SUCCESS``, ``.gitkeep``) is empty whatever its type.
            self._skip(key, EMPTY if size == 0 else reason)
            return False
        return True

    def get_object_content(self, bucket: str, key: str, policy: Optional[ListingFilter] = None) -> Optional[str]:
        """
        Get the content of an S3 object as text.

        Args:
            bucket: S3 bucket name
            key: Object key
            policy: The listing filter that already admitted the key, when called by load_data.

        Returns:
            File content as string, or None if file should be skipped
        """
        if policy is None:
            policy = ListingFilter.from_settings()
            if not self._eligible(key, policy):
                return None

        try:
            response = self.s3_client.get_object(Bucket=bucket, Key=key)
            with closing(response["Body"]) as body:
                # ListObjectsV2 has no MIME type and an object can change between the list and GET.
                mime = str(response.get("ContentType") or "").partition(";")[0].strip().lower()
                if _MISLEADING_TYPES.get(os.path.splitext(key)[1].lower()) == mime:
                    mime = ""
                length = listed_size(response.get("ContentLength"))
                listed = self.listed.get(key, {})
                size = listed_size(listed.get("Size"))
                if (
                    (size is not None and length is not None and size != length)
                    or (listed.get("ETag") and response.get("ETag") and listed["ETag"] != response["ETag"])
                ):
                    self.listing_changed = True
                reason = policy.skip_reason(key, mime, length)
                if reason and length != 0:
                    self._skip(key, reason, response)
                    return None
                content = _read_body(body, settings.INGEST_MAX_FILE_BYTES)
                if content is None:
                    # The stream outgrew the listing. The same listing cannot vouch for this skip.
                    self.listing_changed = True
                    self._skip(key, FILE_TOO_BIG, response)
                    return None
                if size is not None and len(content) != size:
                    self.listing_changed = True
                if length is not None and length >= 0 and length != len(content):
                    self.fetch_failed[key] = "The S3 response did not match its content length"
                    return None
            self.object_facts[key] = object_facts(response)

            if self.is_text_file(key):
                reason = EMPTY
                try:
                    text = content.decode("utf-8").strip()
                except UnicodeDecodeError:
                    text, reason = None, UNDECODABLE
            else:
                # Some text files (``.mdx``) are parsed as documents.
                reason = EMPTY if not content or content.isspace() else NO_TEXT
                text = self._process_document(content, key) if content else None
                if key in self.fetch_failed or key in self.ocr_refused:
                    return None
            if text and text.strip():
                return text
            if length is None and size is not None and len(content) < size:
                self.fetch_failed[key] = "The S3 response was shorter than the listed size"
            elif self._partly_parsed(key):
                self.fetch_failed[key] = "OCR could not read every page, and the rest has no text"
            else:
                # Read whole: a sync drops what it had of the object and doesn't read this revision again.
                self._skip(key, reason, response)
            return None

        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if error_code in {"NoSuchKey", "404", "410"} or (
                status in GONE_STATUSES and error_code in {"", "NotFound", "Gone"}
            ):
                # A bucket or permission error can also have HTTP status 404.
                # Only a missing object establishes a deletion.
                self.gone.add(key)
                self.listing_changed = True
                return None
            # Throttled, a 5xx or refused: listed but unreadable for now, so a
            # sync keeps what it has indexed, not read as removed (D1).
            self.fetch_failed[key] = (str(e) or error_code or type(e).__name__)[:300]
            if error_code == "AccessDenied":
                logger.warning(f"Access denied to object: {key}")
            else:
                logger.warning(f"Could not download object {key}: {e}")
            return None

    def _partly_parsed(self, key: str) -> bool:
        """Whether the parse of a document left out pages or languages, which may hold text."""
        return incomplete_ocr(self.parser_metadata.get(key, {})) or bool(
            self.parse_records.get(key, {}).get("partial")
        )

    def _process_document(self, content: bytes, key: str) -> Optional[str]:
        """
        Process a document file (PDF, DOCX, an image, etc.) and extract text.

        Args:
            content: File content as bytes
            key: Object key (filename)

        Returns:
            Extracted text content. What the parser said about the file
            (:func:`carried_parser_metadata`) goes to ``self.parser_metadata[key]``.
        """
        ext = os.path.splitext(key)[1].lower()

        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp_file:
            tmp_file.write(content)
            tmp_path = tmp_file.name

        try:
            from docsgpt.parser.file.bulk import SimpleDirectoryReader

            # A file callback, so the documents carry the parser's metadata (finding 6).
            reader = SimpleDirectoryReader(input_files=[tmp_path], file_metadata=lambda name: {})
            documents = reader.load_data()
            if documents:
                self.parser_metadata[key] = carried_parser_metadata(documents, os.path.basename(tmp_path))
                if warning := self.parser_metadata[key].get("ocr_language_warning"):
                    self.ocr_language_warnings[key] = warning
                # The file's parse record (engine, pages, OCR...), for the document's row (M05).
                record = getattr(documents[0], "parse", None)
                if isinstance(record, dict):
                    self.parse_records[key] = record
                return "\n\n".join(doc.text for doc in documents if doc.text)
            return None
        except OcrLanguageError as exc:
            self.ocr_language_warnings[key] = exc.warning
            self.fetch_failed[key] = str(OcrLanguageError(exc.warning, key))[:300]
            return None
        except OcrRefusedError as refused:
            # Not the object's fault: OCR may not run for this load.
            logger.info("Leaving out %s: %s", key, refused)
            self.ocr_refused[key] = refused.reason
            return None
        except Exception as e:
            # A parser timeout or crash: the object is there, so a sync keeps
            # what it has indexed of it and reads it again next time (D1).
            logger.warning(f"Could not parse object {key}: {e}")
            self.fetch_failed[key] = f"Could not parse the file: {str(e) or type(e).__name__}"[:300]
            return None
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def load_data(self, inputs) -> List[Document]:
        """
        Load documents from an S3 bucket.

        Args:
            inputs: JSON string or dict containing:
                - aws_access_key_id: AWS access key ID
                - aws_secret_access_key: AWS secret access key
                - bucket: S3 bucket name
                - prefix: Optional path prefix to filter objects
                - region: AWS region (default: us-east-1)
                - endpoint_url: Custom S3 endpoint URL (for MinIO, R2, etc.)

        Returns:
            List of Document objects
        """
        self.listing_complete = False
        bucket, prefix = self._open(inputs)
        self.ocr_refused = {}
        self.ocr_language_warnings = {}
        self.parser_metadata = {}
        self.parse_records = {}
        self.object_facts = {}
        self.fetch_failed = {}
        self.skipped = {}
        self.gone = set()
        self.listing_changed = False
        self.not_modified = set()
        policy = ListingFilter.from_settings()
        objects = [key for key in self._list(bucket, prefix) if self._eligible(key, policy)]
        check_file_count(len(objects))
        documents = []

        for key in objects:
            if self._still_without_text(key):
                continue
            if self._unchanged(bucket, key):
                # The listing's ETag is the one indexed: the same object, not read again (D22).
                self.not_modified.add(s3_key(bucket, key))
                continue
            content = self.get_object_content(bucket, key, policy)
            if not content:
                continue

            parsed = self.parser_metadata.get(key, {})
            documents.append(
                Document(
                    text=content,
                    doc_id=key,
                    extra_info={
                        # The parser's metadata first (finding 6): the loader's names and identity win.
                        **parsed,
                        "title": parsed.get("title") or os.path.basename(key),
                        "source": f"s3://{bucket}/{key}",
                        "bucket": bucket,
                        "key": key,
                        # An ``s3://`` address is no link a reader can follow: no ``url``.
                        **remote_identity(s3_key, bucket, key),
                        **self.object_facts.get(key, {}),
                    },
                    parse=self.parse_records.get(key),
                )
            )

        logger.info(
            f"Loaded {len(documents)} documents from S3 bucket '{bucket}' ({len(self.not_modified)} unchanged)"
        )
        # Set last: a listing or read that raised above leaves it False.
        self.listing_complete = not self._listing_cut_short
        return documents

    def _open(self, inputs: Any) -> tuple:
        """Read the inputs and open the client: ``(bucket, prefix)``.

        Raises:
            ValueError: The inputs aren't JSON, or lack a credential or the bucket.
        """
        if isinstance(inputs, str):
            try:
                data = json.loads(inputs)
            except json.JSONDecodeError as e:
                raise ValueError(f"Invalid JSON input: {e}")
        else:
            data = inputs

        required_fields = ["aws_access_key_id", "aws_secret_access_key", "bucket"]
        missing_fields = [field for field in required_fields if not data.get(field)]
        if missing_fields:
            raise ValueError(f"Missing required fields: {', '.join(missing_fields)}")

        aws_access_key_id = data["aws_access_key_id"]
        aws_secret_access_key = data["aws_secret_access_key"]
        bucket = data["bucket"]
        prefix = data.get("prefix", "")
        region = data.get("region", "us-east-1")
        endpoint_url = data.get("endpoint_url", "")

        logger.info(f"Loading data from S3 - Bucket: '{bucket}', Prefix: '{prefix}', Region: '{region}'")
        if endpoint_url:
            logger.info(f"Custom endpoint URL provided: '{endpoint_url}'")

        corrected_bucket = self._init_client(
            aws_access_key_id, aws_secret_access_key, region, endpoint_url or None, bucket
        )

        # Use the corrected bucket name if endpoint URL normalization extracted one
        if corrected_bucket and corrected_bucket != bucket:
            logger.info(f"Using corrected bucket name: '{corrected_bucket}' (original: '{bucket}')")
            bucket = corrected_bucket
        return bucket, prefix

    def _list(self, bucket: str, prefix: str) -> List[str]:
        """The object keys under ``prefix``: the listing :meth:`sync_fingerprint` just made, else a new one."""
        if self._listing is not None and self._listing[:2] == (bucket, prefix):
            objects = self._listing[2]
        else:
            objects = self.list_objects(bucket, prefix)
        self._listing = None
        return objects

    def _unchanged(self, bucket: str, key: str) -> bool:
        """Whether the listing shows the object the index holds: the same ETag and LastModified as its last read (D22).

        Replacing an object's metadata in place keeps its bytes and ETag but
        moves its ``LastModified``: it is read again, so its facts are. A
        record kept before the time was a validator compares the ETag alone.
        The times are compared at whole seconds: the kept one is ``GetObject``'s
        ``Last-Modified`` header, which has none, and some stores (MinIO) list
        milliseconds.
        """
        held = self.previous_validators(s3_key(bucket, key))
        listed = self.listed.get(key, {})
        etag = listed.get("ETag")
        if not held.get("version") or not isinstance(etag, str) or etag != held["version"]:
            return False
        held_time = upstream_time(held.get("origin_modified_at"))
        listed_time = upstream_time(listed.get("LastModified"))
        return (
            held_time is None or listed_time is None
            or held_time.replace(microsecond=0) == listed_time.replace(microsecond=0)
        )

    def sync_fingerprint(self, inputs: Any) -> Optional[str]:
        """A hash of the bucket listing under the prefix: every object's key, ETag, size and time (D22).

        One listing, which the load that follows reuses; no object is read.
        Compute it where the load runs (inside ``ocr_usage.ocr_turned_off``):
        it says whether that load reads images.
        ``None`` for a listing cut short: it does not show the whole prefix,
        so it may not vouch for the index nor match the last complete one.
        """
        bucket, prefix = self._open(inputs)
        objects = self.list_objects(bucket, prefix)
        self._listing = (bucket, prefix, objects)
        if self._listing_cut_short:
            return None
        listed = [
            [key, str(self.listed.get(key, {}).get("ETag")), str(self.listed.get(key, {}).get("Size")),
             str(self.listed.get(key, {}).get("LastModified"))]
            for key in sorted(objects)
        ]
        payload = json.dumps({
            "bucket": bucket, "prefix": prefix, "objects": listed,
            "policy": download_policy_key(), "max_files": settings.INGEST_MAX_FILES,
            # Here and not in the policy key: a source from before images were read loads once and
            # downloads only them, while the validators of its other objects still hold.
            "images": sorted(SUPPORTED_SOURCE_IMAGE_EXTENSIONS) if _reads_images() else [],
        }, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
