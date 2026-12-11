"""
Google Drive loader for DocsGPT.
Loads documents from Google Drive using Google Drive API.
"""

import contextlib
import hashlib
import io
import json
import logging
import os
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from googleapiclient.http import MediaIoBaseDownload
from googleapiclient.errors import HttpError

from docsgpt.parser.connectors.base import BaseConnectorLoader, FileEntry, SelectionListing
from docsgpt.parser.connectors.google_drive.auth import GoogleDriveAuth
from docsgpt.parser.connectors.listing_filter import ListingFilter, listed_size
from docsgpt.parser.schema.base import Document

_FOLDER_MIME = 'application/vnd.google-apps.folder'
_SHORTCUT_MIME = 'application/vnd.google-apps.shortcut'
# Native Docs, Sheets and Slides (and folders and shortcuts) share this MIME prefix.
_NATIVE_MIME_PREFIX = 'application/vnd.google-apps.'
# Metadata read for every walked item; shortcutDetails says where a shortcut points,
# inheritedPermissionsDisabled whether an item keeps its folder's sharing, and size
# lets an oversized file be skipped unread (see ``_listed_bytes`` for native files).
# createdTime, parents and owners are the document's facts (D17): asked for in the
# same listing request, never in one of their own.
_ITEM_FIELDS = (
    'id,name,mimeType,size,modifiedTime,driveId,webViewLink,inheritedPermissionsDisabled,'
    'shortcutDetails(targetId,targetMimeType),createdTime,parents,owners(displayName)'
)
# What Google's client waits on a connection unless told otherwise.
_HTTP_TIMEOUT_SECONDS = 60
# Retries after the first attempt. Google's client retries 5xx, 429, rate-limit
# 403s and dropped connections with exponential backoff and jitter (1s, 2s, 4s...).
_NUM_RETRIES = 5
_RATE_LIMIT_REASONS = {'rateLimitExceeded', 'userRateLimitExceeded'}
# Download refusals that follow from the file's content, which only changes
# with its modifiedTime. Other refusals (sharing, permissions) can lift
# without it changing, so they keep the selection from being fingerprinted.
_CONTENT_REFUSAL_REASONS = {'exportSizeLimitExceeded', 'fileNotDownloadable'}
# Longest file name most filesystems accept, in bytes.
_MAX_NAME_BYTES = 255


class GoogleDriveLoader(BaseConnectorLoader):

    SUPPORTED_MIME_TYPES = {
        'application/pdf': '.pdf',
        'application/vnd.google-apps.document': '.docx',
        'application/vnd.google-apps.presentation': '.pptx',
        'application/vnd.google-apps.spreadsheet': '.xlsx',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
        'application/vnd.openxmlformats-officedocument.presentationml.presentation': '.pptx',
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': '.xlsx',
        'application/msword': '.doc',
        'application/vnd.ms-powerpoint': '.ppt',
        'application/vnd.ms-excel': '.xls',
        'text/plain': '.txt',
        'text/csv': '.csv',
        'text/html': '.html',
        'text/markdown': '.md',
        'text/x-rst': '.rst',
        'application/json': '.json',
        'application/epub+zip': '.epub',
        'application/rtf': '.rtf',
        'image/jpeg': '.jpg',
        'image/jpg': '.jpg',
        'image/png': '.png',
    }

    EXPORT_FORMATS = {
        'application/vnd.google-apps.document': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        'application/vnd.google-apps.presentation': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
        'application/vnd.google-apps.spreadsheet': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    }

    def __init__(self, session_token: Optional[str] = None, *, connection_id: Optional[str] = None):
        self.auth = GoogleDriveAuth()
        self.session_token = session_token

        _, token_info = self._load_token_info(session_token, connection_id)
        self._token_info = token_info
        # Google refresh tokens do not rotate, so the credentials object may
        # renew the access token in memory for the rest of this run.
        self.credentials = self.auth.create_credentials_from_token_info(token_info)
        # The client that reads a picked folder's contents, chosen on first use.
        self._folder_reader = None
        # Seconds a request of the clients may wait; None is the library's own (see ``set_listing_deadline``).
        self._client_timeout: Optional[float] = None

        try:
            self.service = self.auth.build_drive_service(self.credentials)
        except Exception as e:
            logging.warning(f"Could not build Google Drive service: {e}")
            self.service = None

        self.next_page_token = None
        # The last listed selection, so a fingerprint, a download or a
        # ``download_files`` after ``list_selection`` doesn't walk it again.
        self._listing_key: Optional[str] = None
        self._listed: List[Tuple[Dict[str, Any], Tuple[str, ...], Any]] = []
        self._listed_complete = True
        self._listed_stats: Tuple[int, int] = (0, 0)
        # What the listing filter left out of that walk, by reason.
        self._listed_skips: Dict[str, int] = {}

    def _process_file(self, file_metadata: Dict[str, Any], load_content: bool = True) -> Optional[Document]:
        try:
            file_id = file_metadata.get('id')
            file_name = file_metadata.get('name', 'Unknown')
            mime_type = file_metadata.get('mimeType', 'application/octet-stream')

            if mime_type not in self.SUPPORTED_MIME_TYPES and not mime_type.startswith('application/vnd.google-apps.'):
                return None
            if mime_type not in self.SUPPORTED_MIME_TYPES and not mime_type.startswith('application/vnd.google-apps.'):
                logging.info(f"Skipping unsupported file type: {mime_type} for file {file_name}")
                return None
            # Google Drive provides timezone-aware ISO8601 dates
            doc_metadata = {
                'file_name': file_name,
                'mime_type': mime_type,
                'size': file_metadata.get('size', None),
                'created_time': file_metadata.get('createdTime'),
                'modified_time': file_metadata.get('modifiedTime'),
                'parents': file_metadata.get('parents', []),
                'source': 'google_drive'
            }

            if not load_content:
                return Document(
                    text="",
                    doc_id=file_id,
                    extra_info=doc_metadata
                )

            content = self._download_file_content(file_id, mime_type)
            if content is None:
                logging.warning(f"Could not load content for file {file_name} ({file_id})")
                return None

            return Document(
                text=content,
                doc_id=file_id,
                extra_info=doc_metadata
            )

        except Exception as e:
            logging.error(f"Error processing file: {e}")
            return None

    def load_data(self, inputs: Dict[str, Any]) -> List[Document]:
        session_token = inputs.get('session_token')
        if session_token and session_token != self.session_token:
            logging.warning("Session token in inputs differs from loader's session token. Using loader's session token.")
        self.config = inputs

        try:
            documents: List[Document] = []

            folder_id = inputs.get('folder_id')
            file_ids = inputs.get('file_ids', [])
            limit = inputs.get('limit', 100)
            list_only = inputs.get('list_only', False)
            load_content = not list_only
            page_token = inputs.get('page_token')
            search_query = inputs.get('search_query')
            self.next_page_token = None

            if file_ids:
                # Specific files requested: load them
                for file_id in file_ids:
                    try:
                        doc = self._load_file_by_id(file_id, load_content=load_content)
                        if doc:
                            if not search_query or (
                                search_query.lower() in doc.extra_info.get('file_name', '').lower()
                            ):
                                documents.append(doc)
                        elif hasattr(self, '_credential_refreshed') and self._credential_refreshed:
                            self._credential_refreshed = False
                            logging.info(f"Retrying load of file {file_id} after credential refresh")
                            doc = self._load_file_by_id(file_id, load_content=load_content)
                            if doc and (
                                not search_query or 
                                search_query.lower() in doc.extra_info.get('file_name', '').lower()
                            ):
                                documents.append(doc)
                    except Exception as e:
                        logging.error(f"Error loading file {file_id}: {e}")
                        continue
            else:
                # Browsing mode: list immediate children of provided folder or root
                parent_id = folder_id if folder_id else 'root'
                # The top level also offers the user's shared drives, as
                # folders listed ahead of My Drive on the first page.
                shared_drives: List[Document] = []
                if not folder_id and not page_token and not search_query:
                    shared_drives = self._list_shared_drives(limit - 1 if limit else 100)
                documents = shared_drives + self._list_items_in_parent(
                    parent_id,
                    limit=limit - len(shared_drives) if limit else limit,
                    load_content=load_content,
                    page_token=page_token,
                    search_query=search_query
                )

            logging.info(f"Loaded {len(documents)} documents from Google Drive")
            return documents

        except Exception as e:
            logging.error(f"Error loading data from Google Drive: {e}", exc_info=True)
            raise



    def _load_file_by_id(self, file_id: str, load_content: bool = True) -> Optional[Document]:
        self._ensure_service()

        try:
            file_metadata = self.service.files().get(
                fileId=file_id,
                fields='id,name,mimeType,size,createdTime,modifiedTime,parents',
                supportsAllDrives=True
            ).execute(num_retries=_NUM_RETRIES)

            return self._process_file(file_metadata, load_content=load_content)

        except HttpError as e:
            logging.error(f"HTTP error loading file {file_id}: {e.resp.status} - {e.content}")

            if e.resp.status in [401, 403]:
                if hasattr(self.credentials, 'refresh_token') and self.credentials.refresh_token:
                    try:
                        from google.auth.transport.requests import Request
                        self.credentials.refresh(Request())
                        self._ensure_service()
                        return None
                    except Exception as refresh_error:
                        raise ValueError(f"Authentication failed and could not be refreshed: {refresh_error}")
                else:
                    raise ValueError("Authentication failed and cannot be refreshed: missing refresh_token")

            return None
        except Exception as e:
            logging.error(f"Error loading file {file_id}: {e}")
            return None


    def _list_items_in_parent(self, parent_id: str, limit: int = 100, load_content: bool = False, page_token: Optional[str] = None, search_query: Optional[str] = None) -> List[Document]:
        self._ensure_service()

        documents: List[Document] = []

        try:
            query = f"'{parent_id}' in parents and trashed=false"

            if search_query:
                safe_search = search_query.replace("'", "\\'")
                query += f" and name contains '{safe_search}'"

            next_token_out: Optional[str] = None
            drive_scope = self._drive_scope(parent_id)

            while True:
                page_size = 100
                if limit:
                    remaining = max(0, limit - len(documents))
                    if remaining == 0:
                        break
                    page_size = min(100, remaining)

                results = self.service.files().list(
                    q=query,
                    fields='nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime,parents)',
                    pageToken=page_token,
                    pageSize=page_size,
                    orderBy='name',
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                    **drive_scope
                ).execute(num_retries=_NUM_RETRIES)

                items = results.get('files', [])
                for item in items:
                    mime_type = item.get('mimeType')
                    if mime_type == 'application/vnd.google-apps.folder':
                        doc_metadata = {
                            'file_name': item.get('name', 'Unknown'),
                            'mime_type': mime_type,
                            'size': item.get('size', None),
                            'created_time': item.get('createdTime'),
                            'modified_time': item.get('modifiedTime'),
                            'parents': item.get('parents', []),
                            'source': 'google_drive',
                            'is_folder': True
                        }
                        documents.append(Document(text="", doc_id=item.get('id'), extra_info=doc_metadata))
                    else:
                        doc = self._process_file(item, load_content=load_content)
                        if doc:
                            documents.append(doc)

                    if limit and len(documents) >= limit:
                        self.next_page_token = results.get('nextPageToken')
                        return documents

                page_token = results.get('nextPageToken')
                next_token_out = page_token
                if not page_token:
                    break

            self.next_page_token = next_token_out
            return documents
        except Exception as e:
            logging.error(f"Error listing items under parent {parent_id}: {e}")
            return documents




    def _list_shared_drives(self, limit: int) -> List[Document]:
        """The shared drives the user is a member of, as folders to browse into.

        Args:
            limit: The most drives to return.
        """
        if limit <= 0:
            return []
        try:
            results = self.service.drives().list(
                pageSize=min(100, limit),
                fields='drives(id,name)',
            ).execute(num_retries=_NUM_RETRIES)
        except Exception as e:
            logging.warning(f"Could not list shared drives: {e}")
            return []
        return [
            Document(
                text="",
                doc_id=drive['id'],
                extra_info={
                    'file_name': drive.get('name', 'Unknown'),
                    'mime_type': _FOLDER_MIME,
                    'source': 'google_drive',
                    'is_folder': True,
                    'shared_drive': True,
                },
            )
            for drive in results.get('drives', [])
        ]

    def _drive_scope(self, folder_id: str) -> Dict[str, str]:
        """``files.list`` arguments that list a folder within its shared drive.

        The default corpus only holds files the user owns or was shared
        directly, so a shared drive's folders are listed within that drive.
        Empty for My Drive, or when the folder cannot be read.
        """
        if folder_id == 'root':
            return {}
        try:
            drive_id = self.service.files().get(
                fileId=folder_id,
                fields='driveId',
                supportsAllDrives=True,
            ).execute(num_retries=_NUM_RETRIES).get('driveId')
        except Exception as e:
            logging.warning(f"Could not read folder {folder_id}: {e}")
            return {}
        return {'corpora': 'drive', 'driveId': drive_id} if drive_id else {}

    def _download_file_content(self, file_id: str, mime_type: str) -> Optional[str]:
        if not self.credentials.token:
            logging.warning("No access token in credentials, attempting to refresh")
            if hasattr(self.credentials, 'refresh_token') and self.credentials.refresh_token:
                try:
                    from google.auth.transport.requests import Request
                    self.credentials.refresh(Request())
                    logging.info("Credentials refreshed successfully")
                    self._ensure_service()
                except Exception as e:
                    logging.error(f"Failed to refresh credentials: {e}")
                    raise ValueError("Authentication failed and cannot be refreshed: missing or invalid refresh_token")
            else:
                logging.error("No access token and no refresh_token available")
                raise ValueError("Authentication failed and cannot be refreshed: missing refresh_token")

        if self.credentials.expired:
            logging.warning("Credentials are expired, attempting to refresh")
            if hasattr(self.credentials, 'refresh_token') and self.credentials.refresh_token:
                try:
                    from google.auth.transport.requests import Request
                    self.credentials.refresh(Request())
                    logging.info("Credentials refreshed successfully")
                    self._ensure_service()
                except Exception as e:
                    logging.error(f"Failed to refresh expired credentials: {e}")
                    raise ValueError("Authentication failed and cannot be refreshed: expired credentials")
            else:
                logging.error("Credentials expired and no refresh_token available")
                raise ValueError("Authentication failed and cannot be refreshed: missing refresh_token")

        try:
            if mime_type in self.EXPORT_FORMATS:
                export_mime_type = self.EXPORT_FORMATS[mime_type]
                request = self.service.files().export_media(
                    fileId=file_id,
                    mimeType=export_mime_type
                )
            else:
                request = self.service.files().get_media(fileId=file_id, supportsAllDrives=True)

            file_io = io.BytesIO()
            downloader = MediaIoBaseDownload(file_io, request)

            done = False
            while done is False:
                try:
                    _, done = downloader.next_chunk(num_retries=_NUM_RETRIES)
                except HttpError as e:
                    logging.error(f"HTTP error downloading file {file_id}: {e.resp.status} - {e.content}")
                    return None
                except Exception as e:
                    logging.error(f"Error during download of file {file_id}: {e}")
                    return None

            content_bytes = file_io.getvalue()

            try:
                return content_bytes.decode('utf-8')
            except UnicodeDecodeError:
                logging.error(f"Could not decode file {file_id} as text")
                return None

        except HttpError as e:
            logging.error(f"HTTP error downloading file {file_id}: {e.resp.status} - {e.content}")

            if e.resp.status in [401, 403]:
                logging.error(f"Authentication error downloading file {file_id}")

                if hasattr(self.credentials, 'refresh_token') and self.credentials.refresh_token:
                    logging.info(f"Attempting to refresh credentials for file {file_id}")
                    try:
                        from google.auth.transport.requests import Request
                        self.credentials.refresh(Request())
                        logging.info("Credentials refreshed successfully")
                        self._credential_refreshed = True
                        self._ensure_service()
                        return None
                    except Exception as refresh_error:
                        logging.error(f"Error refreshing credentials: {refresh_error}")
                        raise ValueError(f"Authentication failed and could not be refreshed: {refresh_error}")
                else:
                    logging.error("Cannot refresh credentials: missing refresh_token")
                    raise ValueError("Authentication failed and cannot be refreshed: missing refresh_token")

            return None
        except Exception as e:
            logging.error(f"Error downloading file {file_id}: {e}")
            return None

    def _ensure_service(self):
        if not self.service:
            try:
                self.service = self.auth.build_drive_service(self.credentials, **self._client_options())
            except Exception as e:
                raise ValueError(f"Cannot access Google Drive: {e}")

    def _folder_service(self):
        """The Drive client that lists a picked folder's contents and downloads them.

        The user's own sign-in when it reads the whole Drive (``drive.readonly``).
        A ``drive.file`` sign-in sees only the picked folder itself, so its
        contents are read through the service account, which sees the folder
        once the user shares it.

        Raises:
            ValueError: Per-file access and no service account is configured.
        """
        if self._folder_reader is None:
            if self.auth.reads_whole_drive(self._token_info):
                self._folder_reader = self.service
            else:
                reader = self.auth.build_service_account_service(**self._client_options())
                if reader is None:
                    raise ValueError(
                        "Reading a Google Drive folder needs GOOGLE_SERVICE_ACCOUNT_KEY "
                        "(or GOOGLE_DRIVE_ACCESS=readonly)"
                    )
                self._folder_reader = reader
        return self._folder_reader

    def _get_item(self, item_id: str, service=None) -> Dict[str, Any]:
        """Fetch one item's metadata, retrying rate limits and server errors.

        Args:
            item_id: The file or folder.
            service: The client to ask; the user's own sign-in by default.
        """
        return (service or self.service).files().get(
            fileId=item_id,
            fields=_ITEM_FIELDS,
            supportsAllDrives=True,
        ).execute(num_retries=self._walk_retries())

    def _walk_retries(self) -> int:
        """Retries of one request of a selection walk.

        The client's own backoff over ``_NUM_RETRIES`` can take a minute, so a
        walk with a deadline (a request sizing a selection) does not retry:
        what it could not read, the worker's own listing reads.
        """
        return 0 if self.listing_deadline is not None else _NUM_RETRIES

    def set_listing_deadline(self, deadline: Optional[float]) -> None:
        """Give listings a deadline, and rebuild the Drive clients so no request of one outlasts it.

        Google's client waits 60 seconds on a connection by default, and the
        deadline is only checked between requests. The clients built here
        give up after the time the deadline leaves when it is set.

        Args:
            deadline: A ``time.monotonic()`` value, or ``None`` for no deadline.
        """
        super().set_listing_deadline(deadline)
        self._client_timeout = None if deadline is None else self._listing_timeout(_HTTP_TIMEOUT_SECONDS)
        self._folder_reader = None
        # The walk kept from before goes with its key: one cut short by the
        # deadline sets neither, and ``download_files`` reads the list as it is.
        self._listing_key = None
        self._listed = []
        self._listed_complete = True
        self._listed_stats = (0, 0)
        self._listed_skips = {}
        try:
            self.service = self.auth.build_drive_service(self.credentials, **self._client_options())
        except Exception as e:
            logging.warning(f"Could not build Google Drive service: {e}")
            self.service = None

    def _client_options(self) -> Dict[str, Any]:
        """The arguments a Drive client is built with: its request timeout, under a deadline."""
        return {} if self._client_timeout is None else {"timeout": self._client_timeout}

    def _list_children(self, folder: Dict[str, Any], service=None) -> Iterator[Dict[str, Any]]:
        """Yield every untrashed child of ``folder``, page by page.

        Items in a shared drive are listed within that drive (``corpora=drive``);
        the default corpus only holds files the user owns or was shared directly.

        Args:
            folder: The folder's metadata.
            service: The client to list with; the user's own sign-in by default.
        """
        params: Dict[str, Any] = {
            'q': f"'{folder['id']}' in parents and trashed=false",
            'fields': f'nextPageToken,files({_ITEM_FIELDS})',
            'pageSize': 1000,
            'supportsAllDrives': True,
            'includeItemsFromAllDrives': True,
        }
        if folder.get('driveId'):
            params['corpora'] = 'drive'
            params['driveId'] = folder['driveId']
        page_token = None
        while True:
            results = (service or self.service).files().list(
                pageToken=page_token, **params
            ).execute(num_retries=self._walk_retries())
            yield from results.get('files', [])
            page_token = results.get('nextPageToken')
            if not page_token:
                return

    def _resolve_shortcut(self, item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return the item a shortcut points to, under the shortcut's own name.

        Items that are not shortcuts come back unchanged. ``None`` when the
        target was deleted or is no longer shared with the user.
        """
        if item.get('mimeType') != _SHORTCUT_MIME:
            return item
        target_id = (item.get('shortcutDetails') or {}).get('targetId')
        if not target_id:
            return None
        try:
            target = self._get_item(target_id)
        except HttpError as e:
            if _is_permanent_error(e):
                logging.info(f"Skipping shortcut {item.get('name')!r}: its target is not available")
                return None
            raise
        return {**target, 'name': item.get('name') or target.get('name')}

    def _walk_selection(
        self, config: Dict[str, Any], stats: '_WalkStats'
    ) -> Iterator[Tuple[Dict[str, Any], Tuple[str, ...], Any]]:
        """Yield ``(file_metadata, relative_path_parts, service)`` for every file in a selection.

        ``service`` is the client that downloads the file. A picked file is
        read with the user's own sign-in; a selected folder's contents with
        :meth:`_folder_service`. A picked folder is first read with the user's
        sign-in, which proves the user may see it: with ``drive.file`` that
        only succeeds for a folder the user picked. When the service account
        reads the contents, an item that does not inherit the picked folder's
        sharing (``inheritedPermissionsDisabled``) is left out, and shortcuts
        are resolved with the user's sign-in, so the walk never reaches what
        the user could not open themselves.

        Selected folders become top-level directories and their subfolders are
        walked when ``recursive`` is set. Shortcuts are followed; a folder or
        file reached twice (a shortcut to an ancestor, or to a file that is also
        selected) is visited once. Each path part is a sanitized, de-duplicated
        file name, so two items called ``report.pdf`` become ``report.pdf`` and
        ``report_1.pdf`` instead of one overwriting the other.

        An item that cannot be read is logged and counted in ``stats``; the walk
        carries on with the rest.

        The listing filter (``ListingFilter``) is applied here, before anything
        is listed further or downloaded: a folder inside the selection whose
        name is excluded is not listed, and a file of an excluded type or over
        the size cap is left out. Each is counted by reason in ``stats.filter``.
        A folder picked by itself is walked whatever its name.

        Args:
            config: ``file_ids``, ``folder_ids`` (lists or single ids) and ``recursive``.
            stats: Collects counts of failed and skipped items.
        """
        recursive = config.get('recursive', True)
        listing_filter = stats.filter
        seen_folders: Set[str] = set()
        # Folders a walk left out for their name: one of them picked by itself is still read.
        pruned_folders: Set[str] = set()
        seen_files: Set[str] = set()
        taken: Set[Tuple[Tuple[str, ...], str]] = set()

        def visit(item: Dict[str, Any], parent: Tuple[str, ...], top_level: bool, reader):
            # Outside every ``except`` below: a deadline ends the whole walk.
            self._check_listing_deadline()
            try:
                resolved = self._resolve_shortcut(item)
            except Exception as e:
                stats.record_failure(item.get('name') or item.get('id'), e)
                return
            if resolved is None:
                stats.skipped += 1
                return
            item_id = resolved.get('id')
            mime_type = resolved.get('mimeType')
            if mime_type == _FOLDER_MIME:
                if not (top_level or recursive):
                    return
                if item_id in seen_folders and not (top_level and item_id in pruned_folders):
                    return
                # Seen once whatever the outcome, so a folder reached twice is counted once.
                seen_folders.add(item_id)
                # Read from here on, so a second pick of it (a shortcut) is not read again.
                pruned_folders.discard(item_id)
                if not top_level and listing_filter.prunes_dir(resolved.get('name')):
                    logging.info(f"Skipping Google Drive folder {resolved.get('name')!r}: its name is excluded")
                    stats.skipped += 1
                    pruned_folders.add(item_id)
                    return
                if top_level:
                    reader = self._top_level_folder_reader(resolved, stats)
                    if reader is None:
                        return
                folder_parts = parent + (_unique_name(taken, parent, _safe_name(resolved.get('name')), is_dir=True),)
                try:
                    children = list(self._list_children(resolved, reader))
                except Exception as e:
                    stats.record_failure(resolved.get('name') or item_id, e)
                    return
                for child in children:
                    if reader is not self.service and child.get('inheritedPermissionsDisabled'):
                        # Shared apart from the picked folder: the user's access
                        # to that folder says nothing about this item.
                        logging.info(f"Skipping Google Drive item {child.get('name')!r}: its sharing is restricted")
                        stats.skipped += 1
                        continue
                    yield from visit(child, folder_parts, top_level=False, reader=reader)
                return
            if item_id in seen_files:
                return
            # Seen once whatever the outcome, so a file reached twice is counted once.
            seen_files.add(item_id)
            if listing_filter.skips_file(resolved.get('name'), mime_type, _listed_bytes(resolved)):
                stats.skipped += 1
                return
            if mime_type not in self.SUPPORTED_MIME_TYPES:
                stats.skipped += 1
                return
            name = _unique_name(taken, parent, self._local_file_name(resolved), is_dir=False)
            yield resolved, parent + (name,), reader

        for key in ('file_ids', 'folder_ids'):
            ids = config.get(key) or []
            if isinstance(ids, str):
                ids = [ids]
            for item_id in ids:
                self._check_listing_deadline()
                try:
                    item = self._get_item(item_id)
                except Exception as e:
                    stats.record_failure(item_id, e)
                    continue
                yield from visit(item, (), top_level=True, reader=self.service)

    def _top_level_folder_reader(self, folder: Dict[str, Any], stats: '_WalkStats'):
        """The client that reads a selected folder's contents, or None when nothing can.

        The service account must see the folder itself before it is listed:
        listing a folder it cannot see returns nothing rather than an error.
        A folder that cannot be read is counted as skipped, so the rest of the
        selection still syncs; once it is shared, its files change the
        fingerprint and the next sync picks them up.
        """
        name = folder.get('name') or folder.get('id')
        try:
            reader = self._folder_service()
        except Exception as e:
            # No service account, or a key Google's client cannot load.
            logging.warning(f"Skipping Google Drive folder {name!r}: {e}")
            stats.skipped += 1
            return None
        if reader is self.service:
            return reader
        try:
            self._get_item(folder['id'], reader)
        except Exception as e:
            if not _is_permanent_error(e):
                stats.record_failure(name, e)
                return None
            logging.warning(
                f"Skipping Google Drive folder {name!r}: it is not shared with "
                f"{self.auth.service_account_email()}"
            )
            stats.skipped += 1
            return None
        return reader

    def _local_file_name(self, file_metadata: Dict[str, Any]) -> str:
        """The sanitized name a file is saved under, with an extension its parser recognizes."""
        name = _safe_name(file_metadata.get('name'))
        mime_type = file_metadata.get('mimeType')
        if mime_type in self.EXPORT_FORMATS:
            extension = self.SUPPORTED_MIME_TYPES[mime_type]
            if not name.lower().endswith(extension):
                name += extension
        elif not os.path.splitext(name)[1]:
            name += self.SUPPORTED_MIME_TYPES.get(mime_type, '')
        return _fit_name(name)

    def _download_file(self, file_metadata: Dict[str, Any], path: str, service=None) -> None:
        """Download (or export, for Google Docs, Sheets and Slides) one file to ``path``.

        A partly written file is removed when the download fails.

        Args:
            file_metadata: The file's metadata.
            path: Where to write it.
            service: The client to download with; the user's own sign-in by default.
        """
        service = service or self.service
        file_id = file_metadata['id']
        mime_type = file_metadata['mimeType']
        if mime_type in self.EXPORT_FORMATS:
            request = service.files().export_media(
                fileId=file_id,
                mimeType=self.EXPORT_FORMATS[mime_type]
            )
        else:
            request = service.files().get_media(fileId=file_id, supportsAllDrives=True)

        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, 'wb') as f:
                downloader = MediaIoBaseDownload(f, request)
                done = False
                while not done:
                    _, done = downloader.next_chunk(num_retries=_NUM_RETRIES)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(path)
            raise

    def _walk_cached(self, source_config: Dict[str, Any]) -> Tuple[List[Tuple[Dict[str, Any], Tuple[str, ...], Any]], bool]:
        """Walk the selection once per loader and config; later calls reuse that walk.

        Returns:
            ``([(file_metadata, path_parts, service), ...], complete)``; ``complete`` is
            False when an item or folder could not be read.
        """
        key = _config_key(source_config)
        if self._listing_key != key:
            self._ensure_service()
            stats = _WalkStats()
            self._listed = list(self._walk_selection(source_config, stats))
            self._listed_complete = not stats.failed
            self._listed_stats = (stats.failed, stats.skipped)
            self._listed_skips = stats.filter.counts()
            self._listing_key = key
        return self._listed, self._listed_complete

    def list_selection(self, source_config: Dict[str, Any]) -> SelectionListing:
        """List the selection from file metadata alone; each file's version is its ``modifiedTime``.

        Entries carry the listed ``size`` (none for native Docs, Sheets and
        Slides, see ``_listed_bytes``) and ``mimeType``; ``skipped`` counts what
        the listing filter left out. A native Doc, Sheet or Slides file, saved
        under its name plus the export's extension, is titled by its name.
        """
        walked, complete = self._walk_cached(source_config)
        return SelectionListing(
            unread=self._listed_stats[0],
            entries=[
                FileEntry(
                    id=str(meta.get('id')),
                    path=os.path.join(*parts),
                    version=meta.get('modifiedTime'),
                    url=meta.get('webViewLink'),
                    size=_listed_bytes(meta),
                    mime_type=meta.get('mimeType'),
                    title=(meta.get('name') or None) if meta.get('mimeType') in self.EXPORT_FORMATS else None,
                    created_at=meta.get('createdTime'),
                    modified_at=meta.get('modifiedTime'),
                    author=_owner_name(meta),
                    origin={'parents': meta.get('parents'), 'drive_id': meta.get('driveId')},
                )
                for meta, parts, _ in walked
            ],
            complete=complete,
            skipped=dict(self._listed_skips),
        )

    def sync_fingerprint(self, source_config: Dict[str, Any]) -> Optional[str]:
        """Fingerprint the selection from file metadata alone, without downloading.

        Changes when a file is added, removed, renamed, moved or modified.
        ``None`` when part of the selection could not be read, since the
        fingerprint would then not describe all of it.
        """
        walked, complete = self._walk_cached(source_config)
        if not complete:
            return None
        return _fingerprint([(parts, meta.get('id'), meta.get('modifiedTime')) for meta, parts, _ in walked])

    def download_files(self, local_dir: str, file_ids) -> Dict[str, Any]:
        """Download the given files of the last listed selection, each to its listed path.

        Args:
            local_dir: Directory to write into; nothing is written outside it.
            file_ids: Ids from :meth:`list_selection`; one not in that listing fails as ``transient``.

        Returns:
            ``files_downloaded``, ``files_failed``, ``file_ids``, ``file_urls`` and ``failures``
            (see :meth:`BaseConnectorLoader.download_files`).
        """
        listed = {str(meta.get('id')): (meta, parts, reader) for meta, parts, reader in self._listed}
        downloaded = 0
        paths: Dict[str, str] = {}
        file_urls: Dict[str, str] = {}
        failures: Dict[str, Dict[str, str]] = {}
        os.makedirs(local_dir, exist_ok=True)
        for file_id in dict.fromkeys(str(i) for i in file_ids):
            if file_id not in listed:
                failures[file_id] = {"kind": "transient", "error": "not in the listed selection"}
                continue
            meta, parts, reader = listed[file_id]
            try:
                self._download_file(meta, _safe_join(local_dir, parts), reader)
            except Exception as e:
                logging.warning(f"Could not download Google Drive file {meta.get('name')!r}: {e}")
                failures[file_id] = {"kind": _failure_kind(e), "error": str(e)[:300]}
                continue
            downloaded += 1
            rel_path = os.path.join(*parts)
            paths[rel_path] = file_id
            if meta.get('webViewLink'):
                file_urls[rel_path] = meta['webViewLink']
        return {
            "files_downloaded": downloaded,
            "files_failed": len(failures),
            "file_ids": paths,
            "file_urls": file_urls,
            "failures": failures,
        }

    def download_to_directory(self, local_dir: str, source_config: dict = None) -> dict:
        """Download the selected files and folders into ``local_dir``.

        Each file is downloaded on its own: one that fails (an export over
        Google's size limit, a file type Google cannot download) is logged and
        counted, and the rest still arrive. A selection already walked by
        :meth:`list_selection` (or :meth:`sync_fingerprint`) is not walked again.

        Args:
            local_dir: Directory to write into; nothing is written outside it.
            source_config: ``file_ids``, ``folder_ids`` and ``recursive``.

        Returns:
            The download summary: ``files_downloaded``, ``files_failed``,
            ``files_skipped``, ``skipped`` (``{reason: count}`` for what the
            listing filter left out), ``sync_fingerprint``, ``directory_path``,
            ``empty_result``, ``source_type``, ``config_used``, ``file_urls``
            and ``file_ids`` (each downloaded file's path under ``local_dir`` →
            its Drive link / its id), ``failures`` (id → ``{"kind", "error"}``
            for each file whose download failed or was refused), plus ``error``
            when the download could not run. ``sync_fingerprint`` describes
            every listed file, downloaded or not, and is ``None`` only when
            part of the selection could not be listed.
        """
        if source_config is None:
            source_config = {}

        config = source_config if source_config else getattr(self, 'config', {})
        stats = _WalkStats()
        files_downloaded = 0
        file_urls = {}
        file_ids = {}
        failures: Dict[str, Dict[str, str]] = {}
        walked: List[Tuple[Dict[str, Any], Tuple[str, ...], Any]] = []
        complete = True
        skipped: Dict[str, int] = {}

        try:
            if not config.get('file_ids') and not config.get('folder_ids'):
                raise ValueError("No folder_ids or file_ids provided for download")

            walked, complete = self._walk_cached(config)
            # What the walk could not read, or left out on purpose.
            stats.failed, stats.skipped = self._listed_stats
            skipped = dict(self._listed_skips)
            os.makedirs(local_dir, exist_ok=True)

            for file_metadata, parts, reader in walked:
                try:
                    self._download_file(file_metadata, _safe_join(local_dir, parts), reader)
                    files_downloaded += 1
                    rel_path = os.path.join(*parts)
                    file_ids[rel_path] = file_metadata.get('id')
                    if file_metadata.get('webViewLink'):
                        file_urls[rel_path] = file_metadata['webViewLink']
                except Exception as e:
                    stats.record_failure(file_metadata.get('name'), e)
                    failures[str(file_metadata.get('id'))] = {"kind": _failure_kind(e), "error": str(e)[:300]}

            logging.info(
                f"Google Drive download finished: downloaded={files_downloaded} "
                f"skipped={stats.skipped} failed={stats.failed}"
            )
            return {
                "files_downloaded": files_downloaded,
                "files_failed": stats.failed,
                "files_skipped": stats.skipped,
                "skipped": skipped,
                "sync_fingerprint": (
                    _fingerprint([(parts, meta.get('id'), meta.get('modifiedTime')) for meta, parts, _ in walked])
                    if complete else None
                ),
                "directory_path": local_dir,
                "empty_result": files_downloaded == 0,
                "source_type": "google_drive",
                "config_used": config,
                "file_urls": file_urls,
                "file_ids": file_ids,
                "failures": failures,
            }

        except Exception as e:
            return {
                "files_downloaded": files_downloaded,
                "files_failed": stats.failed,
                "files_skipped": stats.skipped,
                "skipped": skipped,
                "sync_fingerprint": None,
                "directory_path": local_dir,
                "empty_result": True,
                "source_type": "google_drive",
                "config_used": config,
                "file_urls": file_urls,
                "file_ids": file_ids,
                "failures": failures,
                "error": str(e)
            }


class _WalkStats:
    """Counts the items a walk could not read (``failed``) or left out on purpose (``skipped``).

    ``skipped`` includes what the listing filter left out (an excluded folder,
    an excluded type, a file over the size cap), which ``filter`` also counts by reason.

    Refusals that retrying would not change (a deleted item, an unreadable
    folder, an export over Google's size limit) count as skipped and do not
    block the sync fingerprint on their own. An item the walk could not read
    is absent from the fingerprint, and every sync walks again, so its files
    change the fingerprint once it can be read. A refused *download* is
    different, since the fingerprint walk never downloads: ``download_to_directory``
    withholds the fingerprint unless the refusal is about the file's content.
    """

    def __init__(self) -> None:
        self.failed = 0
        self.skipped = 0
        #: Decides what the walk leaves out before download, and counts it by reason.
        self.filter = ListingFilter.from_settings()

    def record_failure(self, name: Any, error: Exception) -> None:
        if _is_permanent_error(error):
            self.skipped += 1
            logging.info(f"Skipping Google Drive item {name!r}: {error}")
        else:
            self.failed += 1
            logging.warning(f"Could not download Google Drive item {name!r}: {error}")


def _owner_name(meta: Dict[str, Any]) -> Optional[str]:
    """The name of a file's first owner; ``None`` in a shared drive (whose files have no owner)."""
    owners = meta.get('owners')
    owner = owners[0] if isinstance(owners, list) and owners and isinstance(owners[0], dict) else {}
    name = owner.get('displayName')
    return name if isinstance(name, str) and name.strip() else None


def _listed_bytes(meta: Dict[str, Any]) -> Optional[int]:
    """The bytes a download of this file would fetch, as far as the listing says; ``None`` when it doesn't.

    Drive lists a ``size`` for native Docs, Sheets and Slides too, but it is
    what the file takes in Drive's own format, not the size of the export
    that is downloaded and parsed. So a native file has no listed size: it is
    never skipped by ``INGEST_MAX_FILE_BYTES``, and a size estimate counts it
    as unknown.

    Args:
        meta: The file's metadata.
    """
    if str(meta.get('mimeType') or '').startswith(_NATIVE_MIME_PREFIX):
        return None
    return listed_size(meta.get('size'))


def _is_permanent_error(error: Exception) -> bool:
    """Whether Google refused for good, rather than for now (rate limit, outage, expired sign-in)."""
    if not isinstance(error, HttpError):
        return False
    status = error.resp.status
    if status in (401, 429) or status >= 500:
        return False
    return not _error_reasons(error) & _RATE_LIMIT_REASONS


def _failure_kind(error: Exception) -> str:
    """``permanent`` for a download refused because of the file's content, else ``transient``.

    Only a content refusal (an export over Google's size limit, a file Google
    cannot download) follows the file's ``modifiedTime``; a refusal for sharing
    or permissions can lift without the file changing, so it is retried.
    """
    return "permanent" if _error_reasons(error) & _CONTENT_REFUSAL_REASONS else "transient"


def _config_key(config: Dict[str, Any]) -> str:
    """A key for a selection config, to tell whether a cached walk covers it."""
    return json.dumps(config or {}, sort_keys=True, default=str)


def _error_reasons(error: Exception) -> Set[str]:
    """The ``reason`` codes of a Drive API error (``exportSizeLimitExceeded``...); empty for other errors."""
    details = getattr(error, 'error_details', None)
    if not isinstance(error, HttpError) or not isinstance(details, list):
        return set()
    return {d.get('reason') for d in details if isinstance(d, dict) and d.get('reason')}


def _safe_name(name: Optional[str]) -> str:
    """A Drive name made safe as one path part: no separators, no ``.``/``..``, no NUL."""
    cleaned = (name or '').replace('\x00', '').replace('/', '_').replace('\\', '_').strip()
    return '_' if cleaned in ('', '.', '..') else cleaned


def _fit_name(name: str, suffix: str = '', is_dir: bool = False) -> str:
    """``name`` with ``suffix`` added before its extension, cut to the filesystem's name limit."""
    stem, extension = (name, '') if is_dir else os.path.splitext(name)
    if len(extension.encode('utf-8')) > 32:
        stem, extension = name, ''
    budget = _MAX_NAME_BYTES - len(suffix.encode('utf-8')) - len(extension.encode('utf-8'))
    stem = stem.encode('utf-8')[:budget].decode('utf-8', 'ignore') or '_'
    return f"{stem}{suffix}{extension}"


def _unique_name(
    taken: Set[Tuple[Tuple[str, ...], str]], parent: Tuple[str, ...], name: str, is_dir: bool
) -> str:
    """Claim ``name`` in ``parent``, numbering it ``name_1``, ``name_2``... when already used.

    Names compare case-insensitively, so they stay distinct on a
    case-insensitive filesystem too.
    """
    candidate = _fit_name(name, is_dir=is_dir)
    counter = 0
    while (parent, candidate.casefold()) in taken:
        counter += 1
        candidate = _fit_name(name, f'_{counter}', is_dir=is_dir)
    taken.add((parent, candidate.casefold()))
    return candidate


def _safe_join(root: str, parts: Tuple[str, ...]) -> str:
    """Join ``parts`` under ``root``, refusing any path that would land outside it."""
    root_real = os.path.realpath(root)
    path = os.path.realpath(os.path.join(root_real, *parts))
    if os.path.commonpath([root_real, path]) != root_real or path == root_real:
        raise ValueError(f"Refusing to write outside the download directory: {parts!r}")
    return path


def _fingerprint(entries: List[Tuple[Tuple[str, ...], Optional[str], Optional[str]]]) -> str:
    """A stable hash of ``(path, id, modifiedTime)`` for every file in a selection."""
    payload = json.dumps(sorted([list(parts), file_id, modified] for parts, file_id, modified in entries))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()
