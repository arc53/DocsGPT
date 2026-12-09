"""
SharePoint/OneDrive loader for DocsGPT.
Loads documents from SharePoint/OneDrive using Microsoft Graph API.
"""

import json
import logging
import os
from dataclasses import dataclass
from typing import List, Dict, Any, Literal, Optional, Tuple
from urllib.parse import quote

import requests

from docsgpt.parser.connectors.base import (
    BaseConnectorLoader,
    ConnectorAuthError,
    FileEntry,
    ListingDeadlineExceeded,
    SelectionListing,
)
from docsgpt.parser.connectors.listing_filter import ListingFilter, listed_size
from docsgpt.parser.connectors.share_point.auth import SharePointAuth
from docsgpt.parser.schema.base import Document


DownloadStatus = Literal['downloaded', 'skipped', 'failed']


def _selection_key(config: Dict[str, Any]) -> str:
    """A selection's identity, to tell whether a listing was made for it."""
    return json.dumps(
        {key: config.get(key) for key in ("file_ids", "folder_ids", "recursive")}, sort_keys=True, default=str,
    )


@dataclass
class DownloadCounts:
    """What a download walk got: files downloaded, skipped or failed, and folders it could not list.

    ``skipped`` counts files of a type no parser reads and what the listing
    filter left out (an excluded folder, counted once, an excluded type, a file
    over the size cap); the filter keeps the count of each of its reasons.
    """

    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    folders_failed: int = 0

    def add(self, status: DownloadStatus) -> None:
        if status == 'downloaded':
            self.downloaded += 1
        elif status == 'skipped':
            self.skipped += 1
        else:
            self.failed += 1

    def merge(self, other: 'DownloadCounts') -> None:
        self.downloaded += other.downloaded
        self.skipped += other.skipped
        self.failed += other.failed
        self.folders_failed += other.folders_failed


class SharePointLoader(BaseConnectorLoader):

    SUPPORTED_MIME_TYPES = {
        'application/pdf': '.pdf',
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
        'image/png': '.png',
    }

    EXTENSION_TO_MIME = {v: k for k, v in SUPPORTED_MIME_TYPES.items()}

    GRAPH_API_BASE = "https://graph.microsoft.com/v1.0"

    def __init__(self, session_token: Optional[str] = None, *, connection_id: Optional[str] = None):
        self.auth = SharePointAuth()
        self.session_token = session_token

        _, token_info = self._load_token_info(session_token, connection_id)
        self._apply_token_info(token_info)
        self.allows_shared_content = token_info.get('allows_shared_content', False)

        if not self.access_token:
            raise ValueError("No access token found in session")

        self.next_page_token = None
        # Downloaded file's local path → its SharePoint link, for ``download_to_directory``.
        self._file_urls: Dict[str, str] = {}
        # The last listed selection's files by id, for ``download_files``.
        self._listed: Dict[str, FileEntry] = {}
        # ``(selection, listing)`` of the last listing, which ``sync_fingerprint`` reuses.
        self._listing: Optional[Tuple[str, SelectionListing]] = None
        # What a listing or a download leaves out before download; each walk starts a new one.
        self._filter = ListingFilter.from_settings()

    def _apply_token_info(self, token_info: Dict[str, Any]) -> None:
        self.access_token = token_info.get('access_token')
        self.expiry = token_info.get('expiry')

    def _get_headers(self) -> Dict[str, str]:
        return {
            'Authorization': f'Bearer {self.access_token}',
            'Accept': 'application/json'
        }

    def _ensure_valid_token(self):
        if not self.access_token:
            raise ValueError("No access token available")

        # The connection service refreshes under a row lock and stores the
        # rotated refresh token; refreshing here would spend it and lose it.
        if self.auth.is_token_expired({'access_token': self.access_token, 'expiry': self.expiry}):
            logging.info("Token expired, attempting refresh")
            try:
                from docsgpt.connectors import service

                self._apply_token_info(service.get_valid_token_info(self.connection_id))
            except Exception as exc:
                raise ConnectorAuthError("Failed to refresh access token") from exc

    def _graph_request(
        self, method: str, url: str, *, headers: Optional[Dict[str, str]] = None, **kwargs: Any,
    ) -> requests.Response:
        """Send a Graph request with an unexpired token; on 401, refresh the token and retry once.

        Raises:
            ConnectorAuthError: The token could not be refreshed, or Graph answered 401 to the refreshed one.
        """
        send = getattr(requests, method.lower())
        # A listing with a deadline never waits on one request past it.
        kwargs['timeout'] = self._listing_timeout(kwargs.get('timeout', 100))
        self._ensure_valid_token()
        response = send(url, headers={**self._get_headers(), **(headers or {})}, **kwargs)
        if response.status_code != 401:
            return response

        logging.warning(f"Graph answered 401, refreshing the access token ({self._describe_auth_failure(response)})")
        try:
            self._apply_token_info(self._refresh_rejected_token(self.access_token))
        except Exception as exc:
            raise ConnectorAuthError(f"Graph rejected the access token and it could not be refreshed: {exc}") from exc

        response = send(url, headers={**self._get_headers(), **(headers or {})}, **kwargs)
        if response.status_code == 401:
            detail = self._describe_auth_failure(response)
            logging.error(f"Graph answered 401 again after the token refresh ({detail})")
            raise ConnectorAuthError(f"Graph rejected the refreshed access token ({detail})")
        return response

    @staticmethod
    def _describe_auth_failure(response: requests.Response) -> str:
        """Graph's error code and message and its ``WWW-Authenticate`` challenge, without the token."""
        try:
            error = response.json().get('error') or {}
            code, message = error.get('code'), error.get('message')
        except Exception:
            code = message = None
        challenge = (response.headers or {}).get('WWW-Authenticate')
        return f"code={code}, message={message}, WWW-Authenticate={challenge}"

    def _get_item_url(self, item_ref: str) -> str:
        if ':' in item_ref:
            drive_id, item_id = item_ref.split(':', 1)
            return f"{self.GRAPH_API_BASE}/drives/{drive_id}/items/{item_id}"
        return f"{self.GRAPH_API_BASE}/me/drive/items/{item_ref}"

    def _process_file(self, file_metadata: Dict[str, Any], load_content: bool = True) -> Optional[Document]:
        try:
            drive_item_id = file_metadata.get('id')
            file_name = file_metadata.get('name', 'Unknown')
            file_data = file_metadata.get('file', {})
            mime_type = file_data.get('mimeType', 'application/octet-stream')

            if mime_type not in self.SUPPORTED_MIME_TYPES:
                logging.info(f"Skipping unsupported file type: {mime_type} for file {file_name}")
                return None

            doc_metadata = {
                'file_name': file_name,
                'mime_type': mime_type,
                'size': file_metadata.get('size'),
                'created_time': file_metadata.get('createdDateTime'),
                'modified_time': file_metadata.get('lastModifiedDateTime'),
                'source': 'share_point'
            }

            if not load_content:
                return Document(
                    text="",
                    doc_id=drive_item_id,
                    extra_info=doc_metadata
                )

            content = self._download_file_content(drive_item_id)
            if content is None:
                logging.warning(f"Could not load content for file {file_name} ({drive_item_id})")
                return None

            return Document(
                text=content,
                doc_id=drive_item_id,
                extra_info=doc_metadata
            )

        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.error(f"Error processing file: {e}")
            return None

    def load_data(self, inputs: Dict[str, Any]) -> List[Document]:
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

            shared = inputs.get('shared', False)

            if file_ids:
                for file_id in file_ids:
                    try:
                        doc = self._load_file_by_id(file_id, load_content=load_content)
                        if doc:
                            if not search_query or (
                                search_query.lower() in doc.extra_info.get('file_name', '').lower()
                            ):
                                documents.append(doc)
                    except ConnectorAuthError:
                        raise
                    except Exception as e:
                        logging.error(f"Error loading file {file_id}: {e}")
                        continue
            elif shared:
                if not self.allows_shared_content:
                    logging.warning("Shared content is only available for work/school Microsoft accounts")
                    return []
                documents = self._list_shared_items(
                    limit=limit,
                    load_content=load_content,
                    page_token=page_token,
                    search_query=search_query
                )
            else:
                parent_id = folder_id if folder_id else 'root'
                documents = self._list_items_in_parent(
                    parent_id,
                    limit=limit,
                    load_content=load_content,
                    page_token=page_token,
                    search_query=search_query
                )

            logging.info(f"Loaded {len(documents)} documents from SharePoint/OneDrive")
            return documents

        except Exception as e:
            logging.error(f"Error loading data from SharePoint/OneDrive: {e}", exc_info=True)
            raise

    def _load_file_by_id(self, file_id: str, load_content: bool = True) -> Optional[Document]:
        try:
            url = self._get_item_url(file_id)
            params = {'$select': 'id,name,file,createdDateTime,lastModifiedDateTime,size'}
            response = self._graph_request('GET', url, params=params)
            response.raise_for_status()

            file_metadata = response.json()
            return self._process_file(file_metadata, load_content=load_content)

        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.error(f"Error loading file {file_id}: {e}")
            return None

    def _list_items_in_parent(self, parent_id: str, limit: int = 100, load_content: bool = False, page_token: Optional[str] = None, search_query: Optional[str] = None) -> List[Document]:
        documents: List[Document] = []

        try:
            url = f"{self._get_item_url(parent_id)}/children"
            params = {'$top': min(100, limit) if limit else 100, '$select': 'id,name,file,folder,createdDateTime,lastModifiedDateTime,size'}
            if page_token:
                params['$skipToken'] = page_token

            if search_query:
                encoded_query = quote(search_query, safe='')
                if ':' in parent_id:
                    drive_id = parent_id.split(':', 1)[0]
                    search_url = f"{self.GRAPH_API_BASE}/drives/{drive_id}/root/search(q='{encoded_query}')"
                else:
                    search_url = f"{self.GRAPH_API_BASE}/me/drive/search(q='{encoded_query}')"
                response = self._graph_request('GET', search_url, params=params)
            else:
                response = self._graph_request('GET', url, params=params)

            response.raise_for_status()

            results = response.json()

            items = results.get('value', [])
            for item in items:
                if 'folder' in item:
                    doc_metadata = {
                        'file_name': item.get('name', 'Unknown'),
                        'mime_type': 'folder',
                        'size': item.get('size'),
                        'created_time': item.get('createdDateTime'),
                        'modified_time': item.get('lastModifiedDateTime'),
                        'source': 'share_point',
                        'is_folder': True
                    }
                    documents.append(Document(text="", doc_id=item.get('id'), extra_info=doc_metadata))
                else:
                    doc = self._process_file(item, load_content=load_content)
                    if doc:
                        documents.append(doc)

                if limit and len(documents) >= limit:
                    break

            next_link = results.get('@odata.nextLink')
            if next_link:
                from urllib.parse import urlparse, parse_qs
                parsed = urlparse(next_link)
                query_params = parse_qs(parsed.query)
                skiptoken_list = query_params.get('$skiptoken')
                if skiptoken_list:
                    self.next_page_token = skiptoken_list[0]
                else:
                    self.next_page_token = None
            else:
                self.next_page_token = None
            return documents

        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.error(f"Error listing items under parent {parent_id}: {e}")
            return documents




    def _resolve_mime_type(self, resource: Dict[str, Any]) -> Tuple[str, bool]:
        """Resolve mime type from resource, falling back to file extension."""
        file_data = resource.get('file', {})
        mime_type = file_data.get('mimeType') if file_data else None

        if mime_type and mime_type in self.SUPPORTED_MIME_TYPES:
            return mime_type, True

        name = resource.get('name', '')
        ext = os.path.splitext(name)[1].lower()
        if ext in self.EXTENSION_TO_MIME:
            return self.EXTENSION_TO_MIME[ext], True

        return mime_type or 'application/octet-stream', False

    def _get_user_drive_web_url(self) -> Optional[str]:
        """Fetch the current user's OneDrive web URL for KQL path exclusion."""
        try:
            response = self._graph_request('GET', f"{self.GRAPH_API_BASE}/me/drive", params={'$select': 'webUrl'})
            response.raise_for_status()
            return response.json().get('webUrl')
        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.warning(f"Could not fetch user drive web URL: {e}")
            return None

    def _build_shared_kql_query(self, search_query: Optional[str], user_drive_url: Optional[str]) -> str:
        """Build KQL query string that excludes the user's own drive items."""
        base_query = search_query if search_query else "*"
        if user_drive_url:
            return f'{base_query} AND -path:"{user_drive_url}"'
        return base_query

    def _list_shared_items(self, limit: int = 100, load_content: bool = False, page_token: Optional[str] = None, search_query: Optional[str] = None) -> List[Document]:
        """Fetch shared drive items using Microsoft Graph Search API with local offset paging.

        We always fetch up to a fixed maximum number of hits from Graph (single request),
        then page through that array locally using `page_token` as a simple integer offset.
        This avoids relying on buggy or inconsistent remote `from`/`size` semantics.
        """
        documents: List[Document] = []

        try:
            user_drive_url = self._get_user_drive_web_url()
            query_text = self._build_shared_kql_query(search_query, user_drive_url)

            url = f"{self.GRAPH_API_BASE}/search/query"
            page_size = 500  # maximum number of hits we care about for selection

            body = {
                "requests": [
                    {
                        "entityTypes": ["driveItem"],
                        "query": {"queryString": query_text},
                        "from": 0,
                        "size": page_size,
                    }
                ]
            }

            response = self._graph_request('POST', url, headers={"Content-Type": "application/json"}, json=body)
            response.raise_for_status()
            results = response.json()

            search_response = results.get("value", [])
            if not search_response:
                logging.warning("Search API returned empty value array")
                self.next_page_token = None
                return documents

            hits_containers = search_response[0].get("hitsContainers", [])
            if not hits_containers:
                logging.warning("Search API returned no hitsContainers")
                self.next_page_token = None
                return documents

            container = hits_containers[0]
            total = container.get("total", 0)
            raw_hits = container.get("hits", [])

            # Deduplicate by effective item ID (driveId:itemId) to avoid the same
            # resource appearing multiple times across the result set.
            deduped_hits = []
            seen_ids = set()
            for hit in raw_hits:
                resource = hit.get("resource", {})
                item_id = resource.get("id")
                drive_id = resource.get("parentReference", {}).get("driveId")
                effective_id = f"{drive_id}:{item_id}" if drive_id and item_id else item_id
                if not effective_id or effective_id in seen_ids:
                    continue
                seen_ids.add(effective_id)
                deduped_hits.append(hit)

            hits = deduped_hits
            logging.info(
                f"Search API returned {total} total results, {len(raw_hits)} raw hits, {len(hits)} unique hits in this batch"
            )
            try:
                offset = int(page_token) if page_token is not None else 0
            except (TypeError, ValueError):
                logging.warning(
                    f"Invalid page_token '{page_token}' for shared items search, defaulting to 0"
                )
                offset = 0

            if offset < 0:
                offset = 0
            if offset >= len(hits):
                self.next_page_token = None
                return documents

            end_index = offset + limit if limit else len(hits)
            end_index = min(end_index, len(hits))

            for hit in hits[offset:end_index]:
                resource = hit.get("resource", {})
                item_name = resource.get("name", "Unknown")
                item_id = resource.get("id")
                drive_id = resource.get("parentReference", {}).get("driveId")

                effective_id = f"{drive_id}:{item_id}" if drive_id and item_id else item_id

                is_folder = "folder" in resource

                if is_folder:
                    doc_metadata = {
                        "file_name": item_name,
                        "mime_type": "folder",
                        "size": resource.get("size"),
                        "created_time": resource.get("createdDateTime"),
                        "modified_time": resource.get("lastModifiedDateTime"),
                        "source": "share_point",
                        "is_folder": True,
                    }
                    documents.append(
                        Document(text="", doc_id=effective_id, extra_info=doc_metadata)
                    )
                else:
                    mime_type, supported = self._resolve_mime_type(resource)
                    if not supported:
                        logging.info(
                            f"Skipping unsupported shared file: {item_name} (mime: {mime_type})"
                        )
                        continue

                    doc_metadata = {
                        "file_name": item_name,
                        "mime_type": mime_type,
                        "size": resource.get("size"),
                        "created_time": resource.get("createdDateTime"),
                        "modified_time": resource.get("lastModifiedDateTime"),
                        "source": "share_point",
                    }

                    content = ""
                    if load_content:
                        content = self._download_file_content(effective_id) or ""

                    documents.append(
                        Document(text=content, doc_id=effective_id, extra_info=doc_metadata)
                    )

            if limit and end_index < len(hits):
                self.next_page_token = str(end_index)
            else:
                self.next_page_token = None

            return documents

        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.error(f"Error listing shared items via search API: {e}", exc_info=True)
            return documents

    def _download_file_content(self, file_id: str) -> Optional[str]:
        try:
            url = f"{self._get_item_url(file_id)}/content"
            response = self._graph_request('GET', url)
            response.raise_for_status()

            try:
                return response.content.decode('utf-8')
            except UnicodeDecodeError:
                logging.error(f"Could not decode file {file_id} as text")
                return None

        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.error(f"Error downloading file {file_id}: {e}")
            return None

    def _download_single_file(self, file_id: str, local_dir: str) -> DownloadStatus:
        try:
            url = self._get_item_url(file_id)
            params = {'$select': 'id,name,file,webUrl,size'}
            response = self._graph_request('GET', url, params=params)
            response.raise_for_status()

            metadata = response.json()
            file_name = metadata.get('name', 'unknown')
            file_data = metadata.get('file', {})
            mime_type = file_data.get('mimeType', 'application/octet-stream')

            if self._filter.skips_file(file_name, mime_type, metadata.get('size')):
                logging.info(f"Skipping excluded or oversized file {file_name} ({mime_type})")
                return 'skipped'
            if mime_type not in self.SUPPORTED_MIME_TYPES:
                logging.info(f"Skipping unsupported file type: {mime_type} for file {file_name}")
                return 'skipped'

            os.makedirs(local_dir, exist_ok=True)
            full_path = os.path.join(local_dir, file_name)

            download_url = f"{self._get_item_url(file_id)}/content"
            download_response = self._graph_request('GET', download_url)
            download_response.raise_for_status()

            with open(full_path, 'wb') as f:
                f.write(download_response.content)

            if metadata.get('webUrl'):
                self._file_urls[full_path] = metadata['webUrl']
            return 'downloaded'
        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.error(f"Error downloading file {file_id}: {e}")
            return 'failed'

    def _download_folder_recursive(self, folder_id: str, local_dir: str, recursive: bool = True) -> DownloadCounts:
        counts = DownloadCounts()
        try:
            os.makedirs(local_dir, exist_ok=True)

            url = f"{self._get_item_url(folder_id)}/children"
            params = {'$top': 1000}

            while url:
                response = self._graph_request('GET', url, params=params)
                response.raise_for_status()

                results = response.json()
                items = results.get('value', [])
                logging.info(f"Found {len(items)} items in folder {folder_id}")

                for item in items:
                    item_name = item.get('name', 'unknown')
                    item_id = item.get('id')

                    item_id = self._child_ref(folder_id, item)
                    if 'folder' in item:
                        if recursive:
                            if self._filter.prunes_dir(item_name):
                                logging.info(f"Skipping folder {item_name}: its name is excluded")
                                counts.add('skipped')
                                continue
                            subfolder_path = os.path.join(local_dir, item_name)
                            os.makedirs(subfolder_path, exist_ok=True)
                            subfolder = self._download_folder_recursive(item_id, subfolder_path, recursive)
                            counts.merge(subfolder)
                            logging.info(f"Downloaded {subfolder.downloaded} files from subfolder {item_name}")
                    elif self._filter.skips_file(
                        item_name, (item.get('file') or {}).get('mimeType'), item.get('size')
                    ):
                        # Left out from the folder's own listing: no request is spent on it.
                        logging.info(f"Skipping excluded or oversized file {item_name}")
                        counts.add('skipped')
                    else:
                        status = self._download_single_file(item_id, local_dir)
                        counts.add(status)
                        if status == 'downloaded':
                            logging.info(f"Downloaded file: {item_name}")
                        elif status == 'failed':
                            logging.warning(f"Failed to download file: {item_name}")

                url = results.get('@odata.nextLink')

            return counts

        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.error(f"Error in _download_folder_recursive for folder {folder_id}: {e}", exc_info=True)
            counts.folders_failed += 1
            return counts

    def _download_file_to_directory(self, file_id: str, local_dir: str) -> DownloadStatus:
        try:
            self._ensure_valid_token()
            return self._download_single_file(file_id, local_dir)
        except ConnectorAuthError:
            raise
        except Exception as e:
            logging.error(f"Error downloading file {file_id}: {e}", exc_info=True)
            return 'failed'

    @staticmethod
    def _child_ref(folder_ref: str, item: Dict[str, Any]) -> str:
        """A folder child's id as ``_get_item_url`` needs it: drive-qualified when its folder was."""
        item_id = item.get('id')
        if ':' in str(folder_ref) and item_id and ':' not in str(item_id):
            drive_id = (item.get('parentReference') or {}).get('driveId') or str(folder_ref).split(':', 1)[0]
            return f"{drive_id}:{item_id}"
        return item_id

    @staticmethod
    def _version_of(item: Dict[str, Any]) -> Optional[str]:
        """The marker that changes with a file's content: its ``cTag``, else ``eTag``, else modified time."""
        return item.get('cTag') or item.get('eTag') or item.get('lastModifiedDateTime')

    def _listed_file(self, item_ref: str, item: Dict[str, Any], rel_dir: str) -> Optional[FileEntry]:
        """A listing entry for a file item, or ``None`` for one the download skips.

        A file the listing filter leaves out (an excluded type, a size over the
        cap) is counted by reason in ``self._filter``; one of a type no parser
        reads is passed over as before.
        """
        mime_type = (item.get('file') or {}).get('mimeType', 'application/octet-stream')
        name = item.get('name', 'unknown')
        if self._filter.skips_file(name, mime_type, item.get('size')):
            return None
        if mime_type not in self.SUPPORTED_MIME_TYPES:
            return None
        parent = item.get('parentReference') if isinstance(item.get('parentReference'), dict) else {}
        return FileEntry(
            id=str(item_ref),
            path=os.path.join(rel_dir, name) if rel_dir else name,
            version=self._version_of(item),
            url=item.get('webUrl'),
            size=listed_size(item.get('size')),
            mime_type=mime_type,
            # The listed item's own facts (D17): no request of their own.
            created_at=item.get('createdDateTime'),
            modified_at=item.get('lastModifiedDateTime'),
            author=_user_name(item.get('createdBy')),
            origin={
                'item_id': item.get('id'),
                'drive_id': parent.get('driveId'),
                'parent_id': parent.get('id'),
                'ctag': item.get('cTag'),
                'etag': item.get('eTag'),
            },
        )

    def _list_folder(self, folder_ref: str, rel_dir: str, recursive: bool, listing: SelectionListing) -> None:
        """Add a folder's files to ``listing`` under ``rel_dir``, as ``_download_folder_recursive`` lays them out.

        A subfolder whose name the listing filter excludes is not listed at all.
        """
        url = f"{self._get_item_url(folder_ref)}/children"
        params: Optional[Dict[str, Any]] = {'$top': 1000}
        while url:
            self._check_listing_deadline()
            response = self._graph_request('GET', url, params=params)
            response.raise_for_status()
            results = response.json()
            for item in results.get('value', []):
                item_ref = self._child_ref(folder_ref, item)
                name = item.get('name', 'unknown')
                if 'folder' in item:
                    if recursive:
                        if self._filter.prunes_dir(name):
                            logging.info(f"Skipping folder {name}: its name is excluded")
                            continue
                        try:
                            self._list_folder(item_ref, os.path.join(rel_dir, name), recursive, listing)
                        except (ConnectorAuthError, ListingDeadlineExceeded):
                            raise
                        except Exception as e:
                            logging.warning(f"Could not list SharePoint folder {name!r}: {e}")
                            listing.complete = False
                            listing.unread += 1
                    continue
                entry = self._listed_file(item_ref, item, rel_dir)
                if entry is not None:
                    listing.entries.append(entry)
            url = results.get('@odata.nextLink')
            params = None

    def list_selection(self, source_config: Dict[str, Any]) -> SelectionListing:
        """List the selection from item metadata alone; each file's version is its ``cTag`` (else ``eTag``).

        Paths match :meth:`download_to_directory`: a picked file at the top,
        a picked folder as a top-level directory. Two files that would land on
        one path keep the later one, as the download overwrites the earlier.
        Entries carry the item's ``size`` and ``file.mimeType``; ``skipped``
        counts what the listing filter left out (a picked folder is listed
        whatever its name).

        Raises:
            ConnectorAuthError: Graph rejects the access token even after a refresh.
            ListingDeadlineExceeded: ``listing_deadline`` passed before the listing ended.
        """
        config = source_config or {}
        listing = SelectionListing()
        self._filter = ListingFilter.from_settings()
        file_ids = config.get('file_ids') or []
        folder_ids = config.get('folder_ids') or []
        if isinstance(file_ids, str):
            file_ids = [file_ids]
        if isinstance(folder_ids, str):
            folder_ids = [folder_ids]
        for file_id in file_ids:
            self._check_listing_deadline()
            try:
                response = self._graph_request('GET', self._get_item_url(file_id))
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                entry = self._listed_file(file_id, response.json(), '')
                if entry is not None:
                    listing.entries.append(entry)
            except ConnectorAuthError:
                raise
            except Exception as e:
                logging.warning(f"Could not read SharePoint file {file_id}: {e}")
                listing.complete = False
                listing.unread += 1
        for folder_id in folder_ids:
            self._check_listing_deadline()
            try:
                response = self._graph_request('GET', self._get_item_url(folder_id), params={'$select': 'id,name'})
                response.raise_for_status()
                folder_name = response.json().get('name', '')
                self._list_folder(folder_id, folder_name, config.get('recursive', True), listing)
            except (ConnectorAuthError, ListingDeadlineExceeded):
                raise
            except Exception as e:
                logging.warning(f"Could not list SharePoint folder {folder_id}: {e}")
                listing.complete = False
                listing.unread += 1
        listing.skipped = self._filter.counts()
        listing = listing.deduplicated()
        self._listed = listing.by_id()
        self._listing = (_selection_key(config), listing)
        return listing

    def sync_fingerprint(self, source_config: Dict[str, Any]) -> Optional[str]:
        """The selection's listing, hashed (``listing_fingerprint``): changes when a file is added, removed,
        moved or gets a new version. ``None`` when part of it could not be listed. The listing this
        loader just made for the same selection is reused (the one a sync downloaded from).
        """
        config = source_config or {}
        if self._listing is not None and self._listing[0] == _selection_key(config):
            return self.listing_fingerprint(self._listing[1])
        return self.listing_fingerprint(self.list_selection(config))

    def download_files(self, local_dir: str, file_ids) -> Dict[str, Any]:
        """Download the given files of the last listed selection, each to its listed path.

        Raises:
            ConnectorAuthError: Graph rejects the access token even after a refresh.
        """
        downloaded = 0
        paths: Dict[str, str] = {}
        file_urls: Dict[str, str] = {}
        failures: Dict[str, Dict[str, str]] = {}
        root = os.path.realpath(local_dir)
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
                response = self._graph_request('GET', f"{self._get_item_url(file_id)}/content")
                response.raise_for_status()
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, 'wb') as f:
                    f.write(response.content)
            except ConnectorAuthError:
                raise
            except Exception as e:
                status = getattr(getattr(e, 'response', None), 'status_code', None)
                logging.warning(f"Could not download SharePoint file {entry.path!r}: {e}")
                failures[file_id] = {
                    "kind": "permanent" if status in (413, 415, 422) else "transient",
                    "error": str(e)[:300],
                }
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

    def download_to_directory(self, local_dir: str, source_config: Dict[str, Any] = None) -> Dict[str, Any]:
        """Download the selected files and folders into ``local_dir``.

        Returns:
            ``files_downloaded``, ``files_failed``, ``folders_failed`` (folders that
            could not be listed, so their files are missing), ``files_skipped``
            (unsupported types, and what the listing filter left out), ``skipped``
            (``{reason: count}`` for the filter's part), ``empty_result``, ``directory_path``,
            ``source_type``, ``config_used`` and ``file_urls``, plus ``error`` when
            the download could not run.

        Raises:
            ConnectorAuthError: Graph rejects the access token even after a refresh.
        """
        if source_config is None:
            source_config = {}

        config = source_config if source_config else getattr(self, 'config', {})
        counts = DownloadCounts()
        self._file_urls = {}
        self._filter = ListingFilter.from_settings()

        try:
            folder_ids = config.get('folder_ids', [])
            file_ids = config.get('file_ids', [])
            recursive = config.get('recursive', True)

            if file_ids:
                if isinstance(file_ids, str):
                    file_ids = [file_ids]

                for file_id in file_ids:
                    counts.add(self._download_file_to_directory(file_id, local_dir))

            if folder_ids:
                if isinstance(folder_ids, str):
                    folder_ids = [folder_ids]

                for folder_id in folder_ids:
                    try:
                        url = self._get_item_url(folder_id)
                        params = {'$select': 'id,name'}
                        response = self._graph_request('GET', url, params=params)
                        response.raise_for_status()

                        folder_metadata = response.json()
                        folder_name = folder_metadata.get('name', '')
                        folder_path = os.path.join(local_dir, folder_name)
                        os.makedirs(folder_path, exist_ok=True)

                        folder = self._download_folder_recursive(folder_id, folder_path, recursive)
                        counts.merge(folder)
                        logging.info(f"Downloaded {folder.downloaded} files from folder {folder_name}")
                    except ConnectorAuthError:
                        raise
                    except Exception as e:
                        logging.error(f"Error downloading folder {folder_id}: {e}", exc_info=True)
                        counts.folders_failed += 1

            if not file_ids and not folder_ids:
                raise ValueError("No folder_ids or file_ids provided for download")

            logging.info(
                f"SharePoint/OneDrive download finished: downloaded={counts.downloaded} skipped={counts.skipped} "
                f"failed={counts.failed} folders_failed={counts.folders_failed}"
            )
            return self._download_result(local_dir, config, counts)

        except ConnectorAuthError:
            raise
        except Exception as e:
            return {**self._download_result(local_dir, config, counts), "empty_result": True, "error": str(e)}

    def _download_result(self, local_dir: str, config: Dict[str, Any], counts: DownloadCounts) -> Dict[str, Any]:
        return {
            "files_downloaded": counts.downloaded,
            "files_failed": counts.failed,
            "folders_failed": counts.folders_failed,
            "files_skipped": counts.skipped,
            "skipped": self._filter.counts(),
            "directory_path": local_dir,
            "empty_result": counts.downloaded == 0,
            "source_type": "share_point",
            "config_used": config,
            "file_urls": self._relative_file_urls(local_dir),
        }

    def _relative_file_urls(self, local_dir: str) -> Dict[str, str]:
        """The downloaded files' links, keyed by their path under ``local_dir``."""
        return {os.path.relpath(path, local_dir): url for path, url in self._file_urls.items()}


def _user_name(identity: Any) -> Optional[str]:
    """The user's display name in a Graph ``identitySet`` (``createdBy``), or ``None``."""
    user = identity.get('user') if isinstance(identity, dict) else None
    name = user.get('displayName') if isinstance(user, dict) else None
    return name if isinstance(name, str) and name.strip() else None
