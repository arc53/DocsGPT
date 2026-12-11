import functools
import json
import logging
import os
from collections import Counter
from dataclasses import replace
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests

from docsgpt.parser.connectors.base import BaseConnectorLoader, ConnectorAuthError, FileEntry, SelectionListing
from docsgpt.parser.connectors.confluence.auth import ConfluenceAuth
from docsgpt.parser.connectors.listing_filter import ListingFilter, listed_size
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.document_identity import confluence_key

logger = logging.getLogger(__name__)

API_V2 = "https://api.atlassian.com/ex/confluence/{cloud_id}/wiki/api/v2"
DOWNLOAD_BASE = "https://api.atlassian.com/ex/confluence/{cloud_id}/wiki"

SUPPORTED_ATTACHMENT_TYPES = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/msword": ".doc",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.ms-excel": ".xls",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "text/html": ".html",
    "text/markdown": ".md",
    "application/json": ".json",
    "application/epub+zip": ".epub",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}


#: The longest file name, in UTF-8 bytes, most file systems hold (``NAME_MAX``).
MAX_FILE_NAME_BYTES = 255


def _page_file_name(title: Any) -> str:
    """The file a page is saved as: its title with unsafe characters replaced, plus ``.html``."""
    safe_name = "".join(c if c.isalnum() or c in " -_" else "_" for c in str(title))
    return f"{safe_name}.html"


def _attachment_file_name(raw_name: Any) -> str:
    """The file an attachment is saved as: its base name with unsafe characters replaced."""
    return "".join(
        c if c.isalnum() or c in " -_." else "_"
        for c in os.path.basename(str(raw_name))
    ) or "attachment"


def _version_number(item: Dict[str, Any]) -> Optional[str]:
    """A page's or attachment's ``version.number`` as a string; ``None`` when Confluence gave none."""
    number = (item.get("version") or {}).get("number") if isinstance(item.get("version"), dict) else None
    return str(number) if number is not None else None


def _version_field(item: Dict[str, Any], name: str) -> Any:
    """One field of a page's or attachment's ``version`` object (``createdAt``, ``authorId``), or ``None``."""
    version = item.get("version")
    return version.get(name) if isinstance(version, dict) else None


def _selection_key(config: Dict[str, Any]) -> str:
    """A selection's identity, to tell whether a listing was made for it."""
    return json.dumps(
        {key: config.get(key) for key in ("file_ids", "folder_ids")}, sort_keys=True, default=str,
    )


def _distinct_paths(entries: List[FileEntry]) -> List[FileEntry]:
    """One entry per item, each at a path no other item of the listing has.

    Pages and attachments all land at the top of the download directory, so
    two that share a name would overwrite each other (finding 1). An item
    listed twice (a picked page that is also in a picked space) is kept once,
    at its later place; items whose names match, case aside as on a
    case-insensitive disk, each take their Confluence id before the
    extension: ``Overview (123456).html``. A sanitized name never has
    brackets, so that name is no other item's. The name before the id is
    cut (on a character boundary) so the file name stays within
    :data:`MAX_FILE_NAME_BYTES`; the id is always whole.
    """
    by_id: Dict[str, FileEntry] = {}
    for entry in entries:
        by_id.pop(entry.id, None)
        by_id[entry.id] = entry
    names = Counter(entry.path.casefold() for entry in by_id.values())
    distinct = []
    for entry in by_id.values():
        if names[entry.path.casefold()] > 1:
            stem, extension = os.path.splitext(entry.path)
            suffix = f" ({entry.id.split(':', 1)[-1]}){extension}"
            room = max(MAX_FILE_NAME_BYTES - len(suffix.encode("utf-8")), 0)
            stem = stem.encode("utf-8")[:room].decode("utf-8", errors="ignore")
            entry = replace(entry, path=f"{stem}{suffix}")
        distinct.append(entry)
    return distinct


def _retry_on_auth_failure(func):
    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        except requests.exceptions.HTTPError as e:
            # A 403 is retried once with a fresh token too (as before), but
            # only a 401 that persists means the sign-in itself is refused.
            if e.response is not None and e.response.status_code in (401, 403):
                logger.info(
                    "Auth failure in %s, refreshing token and retrying", func.__name__
                )
                try:
                    new_token_info = self._refresh_rejected_token(self.access_token)
                    self.access_token = new_token_info["access_token"]
                except Exception as refresh_err:
                    raise ConnectorAuthError(
                        f"Authentication failed and could not be refreshed: {refresh_err}"
                    ) from e
                try:
                    return func(self, *args, **kwargs)
                except requests.exceptions.HTTPError as retry_err:
                    status = retry_err.response.status_code if retry_err.response is not None else None
                    if status == 401:
                        # Still refused with a fresh token: the sign-in itself.
                        raise ConnectorAuthError(f"Confluence rejected the refreshed access token ({status})") from retry_err
                    raise
            raise

    return wrapper


class ConfluenceLoader(BaseConnectorLoader):

    def __init__(self, session_token: Optional[str] = None, *, connection_id: Optional[str] = None):
        self.auth = ConfluenceAuth()
        self.session_token = session_token

        _, token_info = self._load_token_info(session_token, connection_id)
        missing = [f for f in ("access_token", "cloud_id") if not token_info.get(f)]
        if missing:
            raise ValueError(f"Missing required token fields: {missing}")
        self.access_token = token_info["access_token"]
        self.cloud_id = token_info["cloud_id"]

        self.base_url = API_V2.format(cloud_id=self.cloud_id)
        self.download_base = DOWNLOAD_BASE.format(cloud_id=self.cloud_id)
        self.next_page_token = None
        # The site's web address (``https://acme.atlassian.net/wiki``), from the first response that names it.
        self._site_base: Optional[str] = None
        # The last listed selection: entries by id, and each attachment's download link.
        self._listed: Dict[str, FileEntry] = {}
        self._listed_downloads: Dict[str, str] = {}
        # The selection the last listing was made for, and that listing, for a download of the same selection.
        self._listing: Optional[Tuple[str, SelectionListing]] = None
        # What a listing or a download leaves out of the attachments; each walk starts a new one.
        self._filter = ListingFilter.from_settings()

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
        }

    @_retry_on_auth_failure
    def load_data(self, inputs: Dict[str, Any]) -> List[Document]:
        folder_id = inputs.get("folder_id")
        file_ids = inputs.get("file_ids", [])
        limit = inputs.get("limit", 100)
        list_only = inputs.get("list_only", False)
        page_token = inputs.get("page_token")
        search_query = inputs.get("search_query")
        self.next_page_token = None

        if file_ids:
            return self._load_pages_by_ids(file_ids, list_only, search_query)

        if folder_id:
            return self._list_pages_in_space(
                folder_id, limit, list_only, page_token, search_query
            )

        return self._list_spaces(limit, page_token, search_query)

    def download_to_directory(self, local_dir: str, source_config: dict = None) -> dict:
        """Download every page and attachment of the selection, each to the path its listing gives it.

        The selection is listed (or the listing of it just made is reused) and
        downloaded as listed, so the files are exactly the listing's: two items
        that share a name keep two files (``_distinct_paths``).

        Args:
            local_dir: Directory to write into; nothing is written outside it.
            source_config: ``file_ids`` (pages) and ``folder_ids`` (spaces); the loader's ``config`` when ``None``.

        Returns:
            ``files_downloaded``, ``files_failed``, ``failures``, ``file_ids``
            (path → id), ``file_urls`` (path → web link), ``files_skipped`` and
            ``skipped`` (what the listing filter left out), ``directory_path``,
            ``empty_result``, ``source_type`` and ``config_used``, plus
            ``folders_failed`` (the pages and spaces that could not be read)
            when the listing is incomplete.

        Raises:
            ConnectorAuthError: Confluence rejects the connection's sign-in even after a refresh.
        """
        config = source_config or getattr(self, "config", {}) or {}
        os.makedirs(local_dir, exist_ok=True)
        listed = self._listing
        listing = listed[1] if listed is not None and listed[0] == _selection_key(config) else None
        if listing is None:
            listing = self.list_selection(config)
        result = self.download_files(local_dir, [entry.id for entry in listing.entries])
        # What the listing could not read is missing from the download: reported
        # as failed, so a selection none of which could be read is an error, not
        # an empty source.
        unread = {} if listing.complete else {"folders_failed": max(1, listing.unread)}
        return {
            **result,
            **unread,
            # Attachments the listing filter left out: an excluded type, or over the size cap.
            "files_skipped": sum(listing.skipped.values()),
            "skipped": dict(listing.skipped),
            "directory_path": local_dir,
            "empty_result": result["files_downloaded"] == 0,
            "source_type": "confluence",
            "config_used": config,
        }

    def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        response = requests.get(f"{self.base_url}{path}", headers=self._headers(), params=params or {}, timeout=30)
        response.raise_for_status()
        data = response.json()
        self._note_site(data.get("_links") if isinstance(data, dict) else None)
        return data if isinstance(data, dict) else {}

    def _document_key(self, space_id: Any, page_id: Any, attachment_id: Any = None) -> Optional[str]:
        """A page's or attachment's document key, ``cloud:space:page[/attachment]``; ``None`` without a space."""
        try:
            return confluence_key(self.cloud_id, space_id, page_id, attachment_id)
        except ValueError:
            return None

    def _list_page(
        self, page: Dict[str, Any], entries: List[FileEntry], links: Dict[str, str], space_id: Optional[str] = None,
    ) -> bool:
        """Add a page and its supported attachments to ``entries``; False when its attachments can't be listed.

        An attachment lists its ``fileSize`` and ``mediaType``, so one the
        listing filter leaves out (an excluded type, a size over the cap) is
        counted in ``self._filter`` and not listed. A page lists neither.
        Each entry carries its document key, and a page its title.

        Args:
            page: The page as Confluence lists it.
            entries: The listing's entries; appended to.
            links: Each entry's web link by id; added to.
            space_id: The space the page was listed from, for a page that does not name its own.
        """
        # Outside the ``except`` below: a deadline ends the whole listing.
        self._check_listing_deadline()
        page_id = str(page.get("id"))
        space = page.get("spaceId") or space_id
        page_links = page.get("_links") if isinstance(page.get("_links"), dict) else {}
        title = page.get("title")
        entries.append(FileEntry(
            id=f"page:{page_id}",
            path=_page_file_name(page.get("title", page_id)),
            version=_version_number(page),
            key=self._document_key(space, page_id),
            title=str(title) if title else None,
            # What the listing says (D17); the author is an account id, its name would cost a request.
            created_at=page.get("createdAt"),
            modified_at=_version_field(page, "createdAt"),
            origin={
                "cloud_id": self.cloud_id,
                "space_id": space,
                "page_id": page_id,
                "parent_id": page.get("parentId"),
                "parent_type": page.get("parentType"),
                "status": page.get("status"),
                "version_number": _version_number(page),
                "author_id": page.get("authorId"),
            },
        ))
        if page_links.get("webui"):
            links[f"page:{page_id}"] = str(page_links["webui"])
        cursor = None
        try:
            while True:
                params: Dict[str, Any] = {"limit": 100}
                if cursor:
                    params["cursor"] = cursor
                data = self._get_json(f"/pages/{page_id}/attachments", params)
                for att in data.get("results", []):
                    if self._filter.skips_file(att.get("title"), att.get("mediaType"), att.get("fileSize")):
                        continue
                    if att.get("mediaType", "") not in SUPPORTED_ATTACHMENT_TYPES:
                        continue
                    att_links = att.get("_links") if isinstance(att.get("_links"), dict) else {}
                    if not att_links.get("download"):
                        continue
                    entry_id = f"attachment:{att.get('id')}"
                    entries.append(FileEntry(
                        id=entry_id,
                        path=_attachment_file_name(att.get("title", att.get("id", "attachment"))),
                        version=_version_number(att),
                        size=listed_size(att.get("fileSize")),
                        mime_type=att.get("mediaType") or None,
                        key=self._document_key(space, page_id, att.get("id")),
                        created_at=att.get("createdAt"),
                        modified_at=_version_field(att, "createdAt"),
                        origin={
                            "cloud_id": self.cloud_id,
                            "space_id": space,
                            "page_id": page_id,
                            "attachment_id": att.get("id"),
                            "file_id": att.get("fileId"),
                            "version_number": _version_number(att),
                            "author_id": _version_field(att, "authorId"),
                        },
                    ))
                    self._listed_downloads[entry_id] = str(att_links["download"])
                    if att_links.get("webui"):
                        links[entry_id] = str(att_links["webui"])
                cursor = self._extract_cursor(data.get("_links", {}).get("next"))
                if not cursor:
                    return True
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 401:
                raise
            logger.warning("Could not list the attachments of page %s: %s", page_id, e)
            return False
        except Exception as e:
            logger.warning("Could not list the attachments of page %s: %s", page_id, e)
            return False

    @_retry_on_auth_failure
    def list_selection(self, source_config: Dict[str, Any]) -> SelectionListing:
        """List the selected pages and their attachments, each versioned by its ``version.number``.

        Every page and attachment sits at the top of the directory, which
        :meth:`download_to_directory` downloads as listed; items that share a
        name each take their id in it (``_distinct_paths``).
        """
        config = source_config or {}
        file_ids = config.get("file_ids") or []
        folder_ids = config.get("folder_ids") or []
        if isinstance(file_ids, str):
            file_ids = [file_ids]
        if isinstance(folder_ids, str):
            folder_ids = [folder_ids]
        entries: List[FileEntry] = []
        links: Dict[str, str] = {}
        unread = 0
        self._listed_downloads = {}
        self._filter = ListingFilter.from_settings()
        for page_id in file_ids:
            self._check_listing_deadline()
            try:
                page = self._get_json(f"/pages/{page_id}")
            except requests.exceptions.HTTPError as e:
                if e.response is not None and e.response.status_code == 401:
                    raise
                if e.response is not None and e.response.status_code == 404:
                    continue
                logger.warning("Could not read Confluence page %s: %s", page_id, e)
                unread += 1
                continue
            except Exception as e:
                logger.warning("Could not read Confluence page %s: %s", page_id, e)
                unread += 1
                continue
            unread += 0 if self._list_page(page, entries, links) else 1
        for space_id in folder_ids:
            cursor = None
            while True:
                self._check_listing_deadline()
                params: Dict[str, Any] = {"limit": 250}
                if cursor:
                    params["cursor"] = cursor
                try:
                    data = self._get_json(f"/spaces/{space_id}/pages", params)
                except requests.exceptions.HTTPError as e:
                    if e.response is not None and e.response.status_code == 401:
                        raise
                    logger.warning("Could not list the pages of space %s: %s", space_id, e)
                    unread += 1
                    break
                except Exception as e:
                    logger.warning("Could not list the pages of space %s: %s", space_id, e)
                    unread += 1
                    break
                for page in data.get("results", []):
                    unread += 0 if self._list_page(page, entries, links, space_id=str(space_id)) else 1
                cursor = self._extract_cursor(data.get("_links", {}).get("next"))
                if not cursor:
                    break
        absolute = ("https://", "http://")
        base = self._site_base
        if base is None and any(not link.startswith(absolute) for link in links.values()):
            base = self._fetch_site_base()
        resolved = []
        for entry in entries:
            link = links.get(entry.id)
            if link and not link.startswith(absolute):
                link = f"{base.rstrip('/')}/{link.lstrip('/')}" if base else None
            resolved.append(replace(entry, url=link))
        listing = SelectionListing(
            entries=_distinct_paths(resolved), complete=not unread, unread=unread, skipped=self._filter.counts(),
        )
        self._listed = listing.by_id()
        self._listing = (_selection_key(config), listing)
        return listing

    def sync_fingerprint(self, source_config: Dict[str, Any]) -> Optional[str]:
        """The selection's listing, hashed (``listing_fingerprint``): changes when a page or attachment is
        added, removed, renamed or gets a new version. ``None`` when part of it could not be listed. The
        download that follows reuses the listing, and so does this: the listing this loader just made for the
        same selection (the one a sync downloaded from) is not walked again.
        """
        config = source_config or {}
        if self._listing is not None and self._listing[0] == _selection_key(config):
            return self.listing_fingerprint(self._listing[1])
        return self.listing_fingerprint(self.list_selection(config))

    def _authorized_get(self, url: str, **kwargs: Any) -> requests.Response:
        """GET with the connection's token; on 401 the token is refreshed once and the GET sent again.

        Raises:
            ConnectorAuthError: Confluence still refuses the refreshed token, or it could not be refreshed.
            requests.HTTPError: Any other error status.
        """
        kwargs.setdefault("timeout", 30)
        response = requests.get(url, headers=self._headers(), **kwargs)
        # Only 401 is about the sign-in: a 403 is one item the account may not
        # open (restricted since the listing), a failure of that file alone.
        if response.status_code == 401:
            try:
                self.access_token = self._refresh_rejected_token(self.access_token)["access_token"]
            except Exception as exc:
                raise ConnectorAuthError(f"Confluence rejected the access token and it could not be refreshed: {exc}") from exc
            response = requests.get(url, headers=self._headers(), **kwargs)
            if response.status_code == 401:
                raise ConnectorAuthError("Confluence rejected the refreshed access token (401)")
        response.raise_for_status()
        return response

    def download_files(self, local_dir: str, file_ids: Iterable[str]) -> Dict[str, Any]:
        """Download the given pages and attachments of the last listed selection, each to its listed path.

        A page renamed since the listing still lands at its listed path, so it
        never overwrites another file of the same download.

        Raises:
            ConnectorAuthError: Confluence rejects the connection's sign-in even after a refresh.
        """
        os.makedirs(local_dir, exist_ok=True)
        root = os.path.realpath(local_dir)
        downloaded = 0
        paths: Dict[str, str] = {}
        file_urls: Dict[str, str] = {}
        failures: Dict[str, Dict[str, str]] = {}
        for file_id in dict.fromkeys(str(i) for i in file_ids):
            entry = self._listed.get(file_id)
            if entry is None:
                failures[file_id] = {"kind": "transient", "error": "not in the listed selection"}
                continue
            target = os.path.realpath(os.path.join(root, entry.path))
            if os.path.commonpath([root, target]) != root or target == root:
                failures[file_id] = {"kind": "permanent", "error": "path outside the download directory"}
                continue
            try:
                if file_id.startswith("page:"):
                    page = self._authorized_get(
                        f"{self.base_url}/pages/{file_id.split(':', 1)[1]}", params={"body-format": "storage"},
                    ).json()
                    body = page.get("body", {}).get("storage", {}).get("value", "")
                    with open(target, "w", encoding="utf-8") as f:
                        f.write(body)
                else:
                    response = self._authorized_get(
                        f"{self.download_base}{self._listed_downloads[file_id]}", timeout=60, stream=True,
                    )
                    with open(target, "wb") as f:
                        for chunk in response.iter_content(chunk_size=8192):
                            f.write(chunk)
            except ConnectorAuthError:
                raise
            except Exception as e:
                logger.warning("Could not download Confluence file %s: %s", entry.path, e)
                failures[file_id] = {"kind": "transient", "error": str(e)[:300]}
                continue
            downloaded += 1
            paths[entry.path] = file_id
            if entry.url:
                file_urls[entry.path] = entry.url
        return {
            "files_downloaded": downloaded,
            "files_failed": len(failures),
            "file_ids": paths,
            "file_urls": file_urls,
            "failures": failures,
        }

    def _note_site(self, links: Any) -> None:
        """Keep the site's web address from a response's ``_links.base``."""
        if not self._site_base and isinstance(links, dict) and links.get("base"):
            self._site_base = str(links["base"])

    def _fetch_site_base(self) -> Optional[str]:
        """Read the site's web address from a one-item space listing; ``None`` when it cannot."""
        try:
            response = requests.get(
                f"{self.base_url}/spaces", headers=self._headers(), params={"limit": 1}, timeout=30
            )
            response.raise_for_status()
            return response.json().get("_links", {}).get("base") or None
        except Exception as e:
            logger.warning("Could not read the Confluence site address: %s", e)
            return None

    def _list_spaces(
        self, limit: int, cursor: Optional[str], search_query: Optional[str]
    ) -> List[Document]:
        documents: List[Document] = []
        params: Dict[str, Any] = {"limit": min(limit, 250)}
        if cursor:
            params["cursor"] = cursor

        response = requests.get(
            f"{self.base_url}/spaces",
            headers=self._headers(),
            params=params,
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()

        for space in data.get("results", []):
            name = space.get("name", "")
            if search_query and search_query.lower() not in name.lower():
                continue

            documents.append(
                Document(
                    text="",
                    doc_id=space["id"],
                    extra_info={
                        "file_name": name,
                        "mime_type": "folder",
                        "size": None,
                        "created_time": space.get("createdAt"),
                        "modified_time": None,
                        "source": "confluence",
                        "is_folder": True,
                        "space_key": space.get("key"),
                    },
                )
            )

        next_link = data.get("_links", {}).get("next")
        self.next_page_token = self._extract_cursor(next_link)
        return documents

    def _list_pages_in_space(
        self,
        space_id: str,
        limit: int,
        list_only: bool,
        cursor: Optional[str],
        search_query: Optional[str],
    ) -> List[Document]:
        documents: List[Document] = []
        params: Dict[str, Any] = {"limit": min(limit, 250)}
        if cursor:
            params["cursor"] = cursor

        response = requests.get(
            f"{self.base_url}/spaces/{space_id}/pages",
            headers=self._headers(),
            params=params,
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()

        for page in data.get("results", []):
            title = page.get("title", "")
            if search_query and search_query.lower() not in title.lower():
                continue

            doc = self._page_to_document(
                page, load_content=not list_only, space_id=space_id
            )
            if doc:
                documents.append(doc)

        next_link = data.get("_links", {}).get("next")
        self.next_page_token = self._extract_cursor(next_link)
        return documents

    def _load_pages_by_ids(
        self, page_ids: List[str], list_only: bool, search_query: Optional[str]
    ) -> List[Document]:
        documents: List[Document] = []
        for page_id in page_ids:
            try:
                params: Dict[str, str] = {}
                if not list_only:
                    params["body-format"] = "storage"

                response = requests.get(
                    f"{self.base_url}/pages/{page_id}",
                    headers=self._headers(),
                    params=params,
                    timeout=30,
                )
                response.raise_for_status()
                page = response.json()

                title = page.get("title", "")
                if search_query and search_query.lower() not in title.lower():
                    continue

                doc = self._page_to_document(page, load_content=not list_only)
                if doc:
                    documents.append(doc)
            except Exception as e:
                logger.error("Error loading page %s: %s", page_id, e)
        return documents

    def _page_to_document(
        self,
        page: Dict[str, Any],
        load_content: bool = False,
        space_id: Optional[str] = None,
    ) -> Optional[Document]:
        page_id = page.get("id")
        title = page.get("title", "Unknown")
        version = page.get("version", {})
        modified_time = version.get("createdAt") if isinstance(version, dict) else None
        created_time = page.get("createdAt")
        resolved_space_id = space_id or page.get("spaceId")

        text = ""
        if load_content:
            body = page.get("body", {})
            storage = body.get("storage", {}) if isinstance(body, dict) else {}
            text = storage.get("value", "") if isinstance(storage, dict) else ""

        return Document(
            text=text,
            doc_id=str(page_id),
            extra_info={
                "file_name": title,
                "mime_type": "text/html",
                "size": len(text) if text else None,
                "created_time": created_time,
                "modified_time": modified_time,
                "source": "confluence",
                "is_folder": False,
                "page_id": str(page_id),
                "space_id": resolved_space_id,
                "cloud_id": self.cloud_id,
            },
        )

    @staticmethod
    def _extract_cursor(next_link: Optional[str]) -> Optional[str]:
        if not next_link:
            return None
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(next_link)
        cursors = parse_qs(parsed.query).get("cursor")
        return cursors[0] if cursors else None
