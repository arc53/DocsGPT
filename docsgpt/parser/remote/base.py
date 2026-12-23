"""Base reader class."""
import hashlib
import os
import re
from abc import abstractmethod
from types import MappingProxyType
from typing import AbstractSet, Any, Dict, List, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

import requests

from docsgpt.parser.schema.base import Document
from docsgpt.security.safe_url import UnresolvableHostError, UnsafeUserUrlError
from docsgpt.vectorstore.document_class import Document as VectorDocument

_PAGE_EXTENSIONS = (".html", ".htm", ".php", ".asp", ".aspx", ".jsp")

# Joins a page's path to its encoded query string in the virtual file name.
_QUERY_SEPARATOR = "__"
# Longest encoded query kept verbatim; longer ones keep a prefix plus a hash.
MAX_QUERY_SEGMENT_LENGTH = 64
_QUERY_HASH_LENGTH = 10
# Anything but letters, digits, ``_``, ``.`` and ``-`` in a query key or value.
_UNSAFE_QUERY_CHARS = re.compile(r"[^\w.-]+")
# Slashes and control characters, which a file tree name may not hold.
_UNSAFE_TREE_CHARS = re.compile(r"[\\/\x00-\x1f]+")


def tree_segment(value: str, fallback: str) -> str:
    """A file tree segment made from upstream text (a title): no slashes or control characters, never empty.

    Args:
        value: The text, e.g. a post's or document's title.
        fallback: The segment when nothing is left of ``value``.

    Returns:
        ``value`` with each run of slashes or control characters as one space,
        stripped of surrounding spaces and dots, cut to 120 characters.
    """
    cleaned = _UNSAFE_TREE_CHARS.sub(" ", value or "").strip().strip(".")
    return cleaned[:120] or fallback


def _query_segment(query: str) -> str:
    """Encode a URL query string as a deterministic, tree-safe name segment.

    Parameters are sorted so the same page maps to the same name across
    re-syncs whatever order its links list them in. Keys and values are
    percent-decoded and every run of characters outside ``[\\w.-]`` becomes
    ``-``, so the segment carries no ``/``, ``?``, ``#`` or ``%``. A segment
    longer than ``MAX_QUERY_SEGMENT_LENGTH`` keeps a prefix and a hash of the
    full query, which keeps it bounded and still distinct.

    Args:
        query: The raw query string, without the leading ``?``.

    Returns:
        The encoded segment, or ``""`` when the query has no parameters.
    """
    pairs = sorted(parse_qsl(query, keep_blank_values=True))
    if not pairs:
        return ""
    parts = []
    for key, value in pairs:
        key = _UNSAFE_QUERY_CHARS.sub("-", key)
        value = _UNSAFE_QUERY_CHARS.sub("-", value)
        parts.append(f"{key}={value}" if value else key)
    segment = "&".join(parts)
    if len(segment) <= MAX_QUERY_SEGMENT_LENGTH:
        return segment
    digest = hashlib.sha1(urlencode(pairs).encode("utf-8")).hexdigest()
    keep = MAX_QUERY_SEGMENT_LENGTH - _QUERY_HASH_LENGTH - 1
    return f"{segment[:keep]}-{digest[:_QUERY_HASH_LENGTH]}"


def url_to_virtual_path(url: str, include_host: bool = False) -> str:
    """Convert a page URL to the virtual ``.md`` path used as its tree key.

    Web ingests store this as the chunk's ``file_path``: the worker keys the
    source's file tree by it and the chunks view filters by it, so the two
    agree on which chunks belong to which file.

    The fragment is dropped (it names a spot on the same page), but the query
    string is kept, encoded into the file name (see ``_query_segment``), so
    ``/p?page=1`` and ``/p?page=2`` stay two files. A URL without a query maps
    exactly as before. Paths that still collide, such as ``/a`` and
    ``/a.html``, are told apart by ``dedupe_virtual_paths``. A folder never
    takes a leaf's name (see ``folder_segment``): ``/guide.md/details`` is
    ``guide.md~/details.md``, beside ``/guide``'s ``guide.md``. An empty
    segment is dropped (``/a//b`` is ``a/b.md``), as the source's file tree
    drops it, so the tree, the chunks and the document's row name the page
    alike; ``dedupe_virtual_paths`` tells it from ``/a/b``.

    Args:
        url: Page URL, e.g. ``"https://docs.docsgpt.cloud/guides/setup"``.
        include_host: Prefix the host, for ingests spanning several hosts
            whose paths would otherwise collide (every root is ``index.md``).

    Returns:
        A relative path such as ``"index.md"``, ``"guides/setup.md"``,
        ``"list__page=2.md"`` or, with ``include_host``,
        ``"docs.docsgpt.cloud/guides/setup.md"``.
    """
    parsed = urlparse(url)
    path = "/".join(part for part in parsed.path.split("/") if part)

    if not path:
        path = "index.md"
    else:
        base, ext = os.path.splitext(path)
        if ext.lower() in _PAGE_EXTENSIONS:
            path = base
        if not path.endswith(".md"):
            path = f"{path}.md"

    query = _query_segment(parsed.query)
    if query:
        path = f"{path[:-len('.md')]}{_QUERY_SEPARATOR}{query}.md"

    *folders, leaf = path.split("/")
    if include_host and parsed.netloc:
        folders.insert(0, parsed.netloc)
    return "/".join([*(folder_segment(folder) for folder in folders), leaf])


# A folder name a leaf could also have: ``.md``, or an escaped one (``.md~``).
_LEAF_LIKE_FOLDER = re.compile(r"\.md~*$")
_ESCAPED_FOLDER = re.compile(r"\.md~+$")


def folder_segment(segment: str) -> str:
    """A folder's name in the virtual tree, never one a page's leaf takes.

    Every leaf ends in ``.md``, so ``/guide`` (``guide.md``) and
    ``/guide.md/details`` (a folder ``guide.md``) would meet in one tree
    entry and one page would vanish from the tree. A folder ending in
    ``.md`` gets a ``~``, and one already ending in ``.md~`` another, so no
    two segments meet either.

    Args:
        segment: A URL path segment above the leaf, or the host.

    Returns:
        The segment, with ``~`` added when it ends in ``.md`` and any ``~``.
    """
    return f"{segment}~" if _LEAF_LIKE_FOLDER.search(segment) else segment


def folder_url_segment(name: str) -> str:
    """The URL path segment (or host) a tree folder stands for: ``folder_segment`` undone.

    Args:
        name: A folder's name in the virtual tree.

    Returns:
        ``guide.md`` for ``guide.md~``; any other name as it is.
    """
    return name[:-1] if _ESCAPED_FOLDER.search(name) else name


def spans_multiple_hosts(urls: List[str]) -> bool:
    """Return whether ``urls`` point at more than one host.

    A URL ``urlparse`` rejects (an unclosed IPv6 bracket, say) is left out:
    it fails validation and is never fetched, so it names no host here.

    Args:
        urls: Page URLs about to be ingested together.

    Returns:
        True when paths alone could collide and need a host prefix.
    """
    hosts = set()
    for url in urls:
        try:
            hosts.add(urlparse(url).netloc)
        except ValueError:
            continue
    return len(hosts) > 1


def normalize_page_url(url: str) -> str:
    """Return the identity of the page ``url`` names, for deduplication.

    The fragment is dropped (it names a spot on the same page) and the query
    parameters are sorted, as ``_query_segment`` sorts them, so
    ``/p?a=1&b=2`` and ``/p?b=2&a=1#top`` are one page. The result is a key
    only; fetch the URL as it was written.

    Args:
        url: Page URL.

    Returns:
        The normalized URL.

    Raises:
        ValueError: If ``urlsplit`` cannot parse ``url``.
    """
    parts = urlsplit(url)
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return urlunsplit(parts._replace(query=query, fragment=""))


def dedupe_virtual_paths(documents: List[Document], reserved: AbstractSet[str] = frozenset()) -> List[Document]:
    """Give distinct pages that share a virtual ``file_path`` distinct ones.

    ``url_to_virtual_path`` folds some different URLs onto one path (``/a`` and
    ``/a.html`` are both ``a.md``), and the worker would then merge those pages
    into one tree entry. Within a path, the pages are ordered by URL (fragment
    dropped, query parameters sorted; see ``normalize_page_url``): the first
    keeps the path and each later one gets ``-2``, ``-3`` and so on before
    ``.md``, skipping any path another page already has.
    Ordering by URL rather than by fetch order keeps the names stable across
    re-syncs of the same pages. Documents for the same URL (one page reached
    via two fragments, or with its query parameters in another order) are one
    page and keep one path.

    A ``reserved`` path belongs to a page the load kept without fetching
    (D22): no loaded page takes it, so the first of them moves on to ``-2``
    too, as it would beside that page in a full load.

    Args:
        documents: Loaded documents; each ``extra_info`` carries ``source``
            (the page URL) and ``file_path``. Others are left untouched.
        reserved: Paths other pages hold.

    Returns:
        ``documents``, with colliding ``file_path`` values rewritten in place.
    """
    pages_by_path: Dict[str, Dict[str, List[Document]]] = {}
    for doc in documents:
        info = doc.extra_info or {}
        path = info.get("file_path")
        if not path:
            continue
        page = normalize_page_url(str(info.get("source") or path))
        pages_by_path.setdefault(path, {}).setdefault(page, []).append(doc)

    taken = set(pages_by_path) | set(reserved)
    for path in sorted(pages_by_path):
        pages = pages_by_path[path]
        # Only a path no other page holds is kept, by the first page at it.
        first = 0 if path in reserved else 1
        if len(pages) <= first:
            continue
        stem = path[: -len(".md")] if path.endswith(".md") else path
        suffix = 1
        for page in sorted(pages)[first:]:
            suffix += 1
            while f"{stem}-{suffix}.md" in taken:
                suffix += 1
            new_path = f"{stem}-{suffix}.md"
            taken.add(new_path)
            for doc in pages[page]:
                doc.extra_info["file_path"] = new_path
    return documents


# HTTP statuses that say a page or file is gone, not out of reach for now.
GONE_STATUSES = frozenset({404, 410})


def fetch_failure(error: BaseException) -> Optional[str]:
    """Why a page or file could not be fetched, or ``None`` when the error says it is gone.

    A loader that leaves a path out records the failure in its
    ``fetch_failed``, so a sync keeps the path's indexed chunks instead of
    reading it as removed; a 404 or 410 confirms the removal.

    Args:
        error: What the fetch raised.

    Returns:
        A short reason, or ``None`` for a 404 or 410.
    """
    response = getattr(error, "response", None)
    if getattr(response, "status_code", None) in GONE_STATUSES:
        return None
    return (str(error) or type(error).__name__)[:300]


def unreachable_for_now(error: BaseException) -> bool:
    """Whether a fetch failed for a reason that may pass, rather than finding nothing there.

    A timeout, a refused connection, a name that did not resolve, a 5xx or a
    429 may pass; a 4xx answer, or an address refused as unsafe, says what
    is (not) there.

    Args:
        error: What the fetch raised.

    Returns:
        True when the fetch may succeed another time.
    """
    if isinstance(error, UnsafeUserUrlError):
        return isinstance(error, UnresolvableHostError)
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status is None:
        return isinstance(error, (requests.RequestException, OSError))
    return status >= 500 or status == 429


class BaseRemote:
    """Utilities for loading data from a directory.

    Conditional fetches (D22, M06b): a sync sets ``previous`` before the load,
    ``{doc_key: validators}`` of the documents the index holds, each with what
    its last fetch kept (``version``: a GitHub blob sha, an S3 ETag;
    ``http_etag`` / ``http_last_modified``: a web page's validators). A loader
    that can tell a document unchanged upstream from them (a tree listing's
    blob sha, a bucket listing's ETag, a ``304 Not Modified``) does not fetch
    it, leaves it out of the documents it returns and names it in
    ``not_modified``; the sync keeps that document's chunks as they are. An
    upload, or a sync with nothing usable, leaves ``previous`` empty and the
    loader reads everything.
    """

    #: What the index holds of each document, by ``doc_key`` (set by a sync before :meth:`load_data`).
    previous: Mapping[str, Mapping[str, Any]] = MappingProxyType({})
    #: The ``doc_key`` of each document the last load found unchanged and did not fetch.
    not_modified: AbstractSet[str] = frozenset()
    #: The addresses or paths the last load asked for, or found listed, that gave it neither a document nor a
    #: reason to remove one (a page or file with no text): a load of nothing is no proof that they are gone.
    undecided: AbstractSet[str] = frozenset()
    #: Those of ``undecided`` that only a redirect of an address asked for led to: the page is known by this very
    #: address, so one that matches no indexed page casts no doubt on the others.
    redirect_targets: AbstractSet[str] = frozenset()
    #: The addresses whose fetch told where they lead (``note_where_it_led``), each with where that is: none is still
    #: a way to a page indexed under another address than those. One that failed for now is not in it.
    led_to: Mapping[str, AbstractSet[str]] = MappingProxyType({})
    #: The tree path of each document in ``previous``, by ``doc_key`` (set by a sync with it).
    held_paths: Mapping[str, str] = MappingProxyType({})

    def sync_fingerprint(self, inputs: Any) -> Optional[str]:
        """A cheap fingerprint of everything a load of ``inputs`` would read, without reading it (M06b).

        A sync compares it with the one stored at its last complete sync and,
        when they match, keeps the index without loading anything (a GitHub
        branch's head commit, an S3 listing's hash). ``None`` (the default)
        when the loader can't tell cheaply: every sync loads.

        Args:
            inputs: What :meth:`load_data` would be given.
        """
        return None

    def previous_validators(self, doc_key: Any) -> Mapping[str, Any]:
        """What ``previous`` holds for a document, ``{}`` when nothing."""
        found = self.previous.get(doc_key) if isinstance(doc_key, str) else None
        return found if isinstance(found, Mapping) else {}

    @abstractmethod
    def load_data(self, *args: Any, **load_kwargs: Any) -> List[Document]:
        """Load data from the input directory."""

    def load_vector_documents(self, **load_kwargs: Any) -> List[VectorDocument]:
        """Load data in the vector-store document format."""
        docs = self.load_data(**load_kwargs)
        return [d.to_vector_format() for d in docs]
