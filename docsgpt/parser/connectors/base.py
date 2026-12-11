"""
Base classes for external knowledge base connectors.

This module provides minimal abstract base classes that define the essential
interface for external knowledge base connectors.
"""

import hashlib
import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Literal, Optional, Tuple

from docsgpt.parser.schema.base import Document

#: Why a file could not be read: ``transient`` may pass on a later try (rate
#: limit, 5xx, timeout, refused connection); ``permanent`` follows from the
#: file itself (unsupported, corrupt, over a size cap) and only changes with it.
FailureKind = Literal["transient", "permanent"]


@dataclass(frozen=True)
class FileEntry:
    """One file of a connector selection, as its provider lists it.

    Attributes:
        id: The provider's id for the file; stable across renames and moves.
        path: Where the file lands under the download directory (``os.sep``-joined),
            which is also the ``source`` its chunks carry.
        version: The provider's version marker (Drive ``modifiedTime``, a
            SharePoint ``cTag``/``eTag``...); changes when the content does.
            ``None`` when the provider gave none, which counts as changed on every sync.
        url: The file's link in the provider, or ``None``.
        size: The bytes a download of the file fetches, as the provider lists
            them, or ``None`` when the listing does not say: a Confluence
            page, or a native Google Doc, Sheet or Slides file (Drive lists
            its storage size, not the size of the export that is downloaded).
        mime_type: The MIME type the provider lists, or ``None``.
        key: The file's document key (D11, ``docsgpt.storage.db.document_identity``)
            when it is not the provider id itself: a Confluence page's
            ``cloud:space:page``. ``None`` keys the file by ``id``
            (``docsgpt.parser.connector_documents.connector_key``).
        title: The file's title as the provider shows it, when that is not its
            file name: a Confluence page's title, a native Google Doc's name.
            ``None`` titles it by the parser's title, else its file name.
        created_at: When the provider says the file was created, as it spells it (D17).
        modified_at: When the provider says it last changed.
        author: Its owner's or creator's name, as the listing gives it.
        origin: Provider-specific facts the listing gives (parents, drive,
            item, page and space ids, cTag/eTag, version number), for the
            document's ``origin`` (``connector_documents.connector_facts``).
            Every one of these comes from the listing a sync already makes,
            never from a request of its own. ``size`` and ``mime_type`` above
            describe the original as the provider stores it; the downloaded
            copy (an exported Google Doc) is described by the local tree.
    """

    id: str
    path: str
    version: Optional[str] = None
    url: Optional[str] = None
    size: Optional[int] = None
    mime_type: Optional[str] = None
    key: Optional[str] = None
    title: Optional[str] = None
    created_at: Optional[str] = None
    modified_at: Optional[str] = None
    author: Optional[str] = None
    origin: Optional[Dict[str, Any]] = field(default=None, hash=False)


@dataclass
class SelectionListing:
    """Every file of a selection, listed from metadata without downloading.

    Attributes:
        entries: The files, one per path.
        complete: Whether every folder and item could be read. An incomplete
            listing may leave out files that still exist, so a sync must not
            treat a missing file as removed.
        skipped: ``{reason: count}`` for what the listing filter left out on
            purpose (``docsgpt.parser.connectors.listing_filter``): pruned
            folders, excluded types and oversized files. They are not entries,
            so a sync neither downloads nor retries them, and they do not make
            the listing incomplete.
    """

    entries: List[FileEntry] = field(default_factory=list)
    complete: bool = True
    #: Items or folders that could not be read (what ``complete`` is False for).
    unread: int = 0
    skipped: Dict[str, int] = field(default_factory=dict)

    def deduplicated(self) -> "SelectionListing":
        """One entry per path and per id, as a download leaves the files.

        A download that writes two files to one path keeps the later one; a
        file reached twice (picked, and in a picked folder) is kept at its later
        path, the copy at the earlier path being one a full download also
        writes but no sync tracks.
        """
        by_path: Dict[str, FileEntry] = {}
        for entry in self.entries:
            by_path.pop(entry.path, None)
            by_path[entry.path] = entry
        by_id: Dict[str, FileEntry] = {}
        for entry in by_path.values():
            by_id.pop(entry.id, None)
            by_id[entry.id] = entry
        return SelectionListing(
            entries=list(by_id.values()), complete=self.complete, unread=self.unread, skipped=dict(self.skipped),
        )

    def by_id(self) -> Dict[str, FileEntry]:
        """The entries keyed by file id."""
        return {entry.id: entry for entry in self.entries}

    def by_path(self) -> Dict[str, FileEntry]:
        """The entries keyed by path."""
        return {entry.path: entry for entry in self.entries}


class ConnectorAuthError(ValueError):
    """The provider still rejects the access token after a refresh, or the token cannot be refreshed.

    A download raises it instead of skipping the item, since every request after it would fail
    the same way. A refresh failure is chained as ``__cause__``.
    """


class ListingDeadlineExceeded(Exception):
    """A listing ran past the deadline its caller gave it (``BaseConnectorLoader.listing_deadline``).

    It is neither a failure of the selection nor an incomplete listing: the
    caller asked for an answer within a time, and there is none.
    """


class BaseConnectorAuth(ABC):
    """
    Abstract base class for connector authentication.
    
    Defines the minimal interface that all connector authentication
    implementations must follow.
    """
    
    @abstractmethod
    def get_authorization_url(self, state: Optional[str] = None) -> str:
        """
        Generate authorization URL for OAuth flows.
        
        Args:
            state: Optional state parameter for CSRF protection
            
        Returns:
            Authorization URL
        """
        pass
    
    @abstractmethod
    def exchange_code_for_tokens(self, authorization_code: str) -> Dict[str, Any]:
        """
        Exchange authorization code for access tokens.
        
        Args:
            authorization_code: Authorization code from OAuth callback
            
        Returns:
            Dictionary containing token information
        """
        pass
    
    @abstractmethod
    def refresh_access_token(self, refresh_token: str) -> Dict[str, Any]:
        """
        Refresh an expired access token.
        
        Args:
            refresh_token: Refresh token
            
        Returns:
            Dictionary containing refreshed token information
        """
        pass
    
    @abstractmethod
    def is_token_expired(self, token_info: Dict[str, Any]) -> bool:
        """
        Check if a token is expired.

        Args:
            token_info: Token information dictionary

        Returns:
            True if token is expired, False otherwise
        """
        pass

    def picker_options(self, token_info: Dict[str, Any]) -> Dict[str, Any]:
        """Settings a browser-side picker needs for this sign-in, sent with its access token.

        Args:
            token_info: The connection's stored token info.
        """
        return {}

    def sanitize_token_info(self, token_info: Dict[str, Any], **extra_fields) -> Dict[str, Any]:
        """Extract the fields safe to persist in the session store.
        """
        return {
            "access_token": token_info.get("access_token"),
            "refresh_token": token_info.get("refresh_token"),
            "token_uri": token_info.get("token_uri"),
            "expiry": token_info.get("expiry"),
            **extra_fields,
        }


class BaseConnectorLoader(ABC):
    """
    Abstract base class for connector loaders.
    
    Defines the minimal interface that all connector loader
    implementations must follow. A loader reads its OAuth tokens through
    ``docsgpt.connectors.service`` from the connection it was built for,
    either directly (``connection_id``, what background sync uses) or through
    a legacy browser ``session_token`` that names the connection.
    """

    connection_id: Optional[str] = None
    #: ``time.monotonic()`` after which :meth:`list_selection` gives up with
    #: :class:`ListingDeadlineExceeded`; ``None`` (the default) lists to the end.
    #: Set through :meth:`set_listing_deadline`.
    listing_deadline: Optional[float] = None

    def set_listing_deadline(self, deadline: Optional[float]) -> None:
        """Give this loader's listings a deadline, for a caller that needs one within a time (a request).

        The deadline is checked between a listing's requests. A loader whose
        client would wait longer on one request than the time allowed
        overrides this to bound its requests as well.

        Args:
            deadline: A ``time.monotonic()`` value, or ``None`` for no deadline.
        """
        self.listing_deadline = deadline

    def _check_listing_deadline(self) -> None:
        """Stop a listing whose deadline has passed; called between a listing's requests.

        Raises:
            ListingDeadlineExceeded: ``listing_deadline`` is set and has passed.
        """
        if self.listing_deadline is not None and time.monotonic() > self.listing_deadline:
            raise ListingDeadlineExceeded("The listing took longer than its caller allowed")

    def _listing_timeout(self, default: float) -> float:
        """Seconds one request of a listing may take.

        Args:
            default: The request's usual timeout.

        Returns:
            ``default``, cut to what is left of ``listing_deadline`` (never under one second).
        """
        if self.listing_deadline is None:
            return default
        return max(1.0, min(float(default), self.listing_deadline - time.monotonic()))

    @abstractmethod
    def __init__(self, session_token: Optional[str] = None, *, connection_id: Optional[str] = None):
        """
        Initialize the connector loader.
        
        Args:
            session_token: Legacy browser session token naming the connection.
            connection_id: The connection to read tokens from.
        """
        pass

    def _load_token_info(
        self, session_token: Optional[str], connection_id: Optional[str],
    ) -> Tuple[str, Dict[str, Any]]:
        """Resolve the connection and return ``(connection_id, token_info)``.

        Raises:
            ValueError: The connection is missing or needs reconnecting.
        """
        from docsgpt.connectors import service

        resolved = connection_id or service.connection_id_for_session_token(session_token)
        self.connection_id = resolved
        return resolved, service.get_valid_token_info(resolved)

    def _refresh_rejected_token(self, access_token: Optional[str]) -> Dict[str, Any]:
        """Token info after the provider answered 401 to ``access_token``.

        Refreshes under the connection's row lock and persists the rotated
        refresh token, or returns the token another worker already renewed.
        """
        from docsgpt.connectors import service

        if not self.connection_id:
            raise ValueError("Loader has no connection to refresh")
        return service.get_valid_token_info(self.connection_id, rejected_access_token=access_token)
    
    @abstractmethod
    def load_data(self, inputs: Dict[str, Any]) -> List[Document]:
        """
        Load documents from the external knowledge base.
        
        Args:
            inputs: Configuration dictionary containing:
                - file_ids: Optional list of specific file IDs to load
                - folder_ids: Optional list of folder IDs to browse/download
                - limit: Maximum number of items to return
                - list_only: If True, return metadata without content
                - recursive: Whether to recursively process folders
                
        Returns:
            List of Document objects
        """
        pass
    
    @abstractmethod
    def download_to_directory(self, local_dir: str, source_config: Dict[str, Any] = None) -> Dict[str, Any]:
        """
        Download files/folders to a local directory.
        
        Args:
            local_dir: Local directory path to download files to
            source_config: Configuration for what to download
            
        Returns:
            Dictionary containing download results:
                - files_downloaded: Number of files downloaded
                - files_failed: Files that could not be downloaded (optional; the ingest
                  finishes as partial when this or folders_failed is set)
                - folders_failed: Folders that could not be listed, so their files are missing (optional)
                - files_skipped: Files left out on purpose, such as unsupported types (optional)
                - skipped: ``{reason: count}`` for what the listing filter left out
                  (``excluded_dir``, ``excluded_type``, ``file_too_big``); these are
                  counted in files_skipped too (optional)
                - directory_path: Path where files were downloaded
                - empty_result: Whether no files were downloaded
                - source_type: Type of connector
                - config_used: Configuration that was used
                - error: Error message if download failed (optional)
        """
        pass

    def sync_fingerprint(self, source_config: Dict[str, Any]) -> Optional[str]:
        """Fingerprint what a sync would download, without downloading it.

        A sync compares this with the value stored at the last
        ingest and skips the re-ingest when they match. Connectors that cannot
        tell cheaply return ``None``, and every sync re-ingests.

        Args:
            source_config: The source's stored selection (``file_ids``, ``folder_ids``...).

        Returns:
            A string that changes whenever the selected content changes, or ``None``.
        """
        return None

    @staticmethod
    def listing_fingerprint(listing: Optional[SelectionListing]) -> Optional[str]:
        """A stable hash of every listed file's path, id, version and link (M06b), or ``None``.

        ``None`` when the listing is missing or incomplete: it would not
        describe the whole selection. For a loader whose :meth:`sync_fingerprint`
        is its listing (SharePoint, Confluence: neither offers a change token
        a selection of files and folders can use without broader access).
        """
        if listing is None or not listing.complete:
            return None
        rows = sorted([entry.path, entry.id, entry.version, entry.url] for entry in listing.entries)
        return hashlib.sha256(json.dumps(rows, default=str).encode("utf-8")).hexdigest()

    def list_selection(self, source_config: Dict[str, Any]) -> Optional[SelectionListing]:
        """List the selected files from metadata alone, without downloading them.

        A sync diffs this against the files it last indexed and downloads only
        the added and changed ones. The paths must match where
        :meth:`download_to_directory` writes each file. Loaders that cannot list
        return ``None``, and every sync downloads the whole selection.

        Args:
            source_config: The source's stored selection (``file_ids``, ``folder_ids``, ``recursive``).

        Returns:
            The listing, or ``None`` when this loader cannot list.

        Raises:
            ConnectorAuthError: The provider rejected the connection's sign-in.
            ListingDeadlineExceeded: ``listing_deadline`` passed before the listing ended.
        """
        return None

    def download_files(self, local_dir: str, file_ids: Iterable[str]) -> Dict[str, Any]:
        """Download only the given files of the last listed selection, each to its listed path.

        Args:
            local_dir: Directory to write into; nothing is written outside it.
            file_ids: Ids from :meth:`list_selection`'s entries.

        Returns:
            ``files_downloaded``, ``files_failed``, ``file_ids`` (path under
            ``local_dir`` → id), ``file_urls`` (path → link) and ``failures``
            (id → ``{"kind": "transient" | "permanent", "error": str}``).

        Raises:
            NotImplementedError: This loader can only download a whole selection.
            ConnectorAuthError: The provider rejected the connection's sign-in.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot download single files")
