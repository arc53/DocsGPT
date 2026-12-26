"""Web page → Markdown of its main content, and the fetch and URL helpers the web loaders share.

The page's main content is kept, without the site's header, menu and footer,
and converted with the same Markdown conventions as uploaded HTML
(``html_parser.soup_to_markdown``).

Links keep their text. Their URLs are dropped by default: measured on ten
real pages, URLs in the chunk text added up to 40% tokens and ranked answers
lower. ``keep_links`` keeps them for links inside sentences only; menus and
lists of bare links never carry them.
"""

import codecs
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import SplitResult, quote, urldefrag, urljoin, urlparse, urlsplit, urlunsplit

import idna
import requests
from bs4 import BeautifulSoup, CData, Comment, FeatureNotFound, NavigableString, Tag

from docsgpt.core.settings import settings
from docsgpt.parser.markdown_conversion import WhitespacePreservingConverter
from docsgpt.parser.file.html_parser import (
    MARKDOWNIFY_OPTIONS,
    MarkupTooDeepError,
    cap_markup_bytes,
    soup_to_markdown,
)
from docsgpt.parser.remote.base import fetch_failure, normalize_page_url, url_to_virtual_path
from docsgpt.parser.remote.remote_documents import remote_identity
from docsgpt.parser.schema.base import Document
from docsgpt.security.safe_url import pinned_fetch_bytes
from docsgpt.storage.db.document_identity import document_facts, url_key

logger = logging.getLogger(__name__)

# The most of one page a fetch reads when MARKUP_MAX_BYTES is off (0): the
# gate keeps the parser bounded, this keeps the download bounded.
_PAGE_CEILING_BYTES = 50 * 1024 * 1024


def page_fetch_bytes() -> int:
    """How much of a page body a fetch reads.

    Returns:
        One byte over ``MARKUP_MAX_BYTES``, so ``cap_markup_bytes`` still
        sees the page as too large, cuts it on a line and logs it.
    """
    cap = int(settings.MARKUP_MAX_BYTES)
    return cap + 1 if cap > 0 else _PAGE_CEILING_BYTES


# The request headers of every web fetch (pages, links, robots.txt,
# sitemaps): some sites refuse python-requests' User-Agent.
PAGE_HEADERS: Dict[str, str] = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
    "Referer": "https://www.google.com/",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

# Redirect hops one fetch follows, as browsers and crawlers allow a handful.
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


class RedirectError(requests.RequestException):
    """A redirect a fetch won't follow: no ``Location``, a loop, too many hops, or no budget left."""


class RefusedRedirectError(RedirectError):
    """A redirect to an address no load fetches: the address asked for leads there, and no retry will change that."""


class DisallowedRedirectError(RefusedRedirectError):
    """A redirect to an address the site's robots.txt disallows: nothing was asked of it, and no retry will."""


class CredentialsInUrlError(requests.exceptions.InvalidURL):
    """An address with ``user:password@`` in it: a fetch would send it as Basic auth and the citation keep it."""


def has_userinfo(url: str) -> bool:
    """Whether an address carries ``user[:password]@`` before its host.

    Args:
        url: An address.

    Returns:
        True when its authority has an ``@``; False for one that doesn't
        parse (its fetch fails on its own).
    """
    try:
        return "@" in urlsplit(url).netloc
    except ValueError:
        return False


# The longest address a load fetches or a config holds: many servers and
# browsers refuse longer ones anyway.
MAX_URL_LENGTH = 2048
# The most ``/`` a fetched address's path may hold. Each is a folder of the
# source's file tree, and a link trap (``/a/a/a/…``) nests without end.
MAX_PATH_SEGMENTS = 64


def within_url_limits(url: str) -> bool:
    """Whether a load may fetch an address: at most ``MAX_URL_LENGTH`` long, ``MAX_PATH_SEGMENTS`` deep.

    Args:
        url: An address.

    Returns:
        False for one past either limit, or one that doesn't parse.
    """
    if len(url) > MAX_URL_LENGTH:
        return False
    try:
        return urlsplit(url).path.count("/") <= MAX_PATH_SEGMENTS
    except ValueError:
        return False


def without_userinfo(url: str) -> str:
    """An address with any ``user[:password]@`` taken out, for logs and messages.

    Args:
        url: An address.

    Returns:
        The address without its userinfo; unchanged when it has none or doesn't parse.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def _header_text(value: str) -> str:
    """A header value ``http.client`` read as latin-1, re-read as the UTF-8 its sender wrote (else unchanged)."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return value


def _sendable(value: str) -> bool:
    """Whether a header value can go back in a request as it is.

    ``http.client`` sends header values as latin-1, and ``requests`` refuses
    one with leading whitespace or a line break.

    Args:
        value: The header value.

    Returns:
        False when sending it would raise.
    """
    try:
        value.encode("latin-1")
        requests.utils.check_header_validity(("If-None-Match", value))
    except (UnicodeEncodeError, requests.exceptions.InvalidHeader):
        return False
    return True


#: ``304 Not Modified``: a conditional request's answer that the page is the one the validators name.
NOT_MODIFIED = 304


def conditional_headers(validators: Any) -> Optional[Dict[str, str]]:
    """The request headers that ask for a page only when it changed since its last fetch (D22), or ``None``.

    Built from the ``ETag`` and ``Last-Modified`` the page's last response
    sent (``http_etag``, ``http_last_modified``); ``None`` when it sent
    neither, so the page is fetched as usual. Each goes back as it was kept,
    the text ``http.client`` read the response's bytes as (latin-1), so the
    request carries those bytes whatever their encoding.

    Args:
        validators: What the index holds of the page (``BaseRemote.previous``).
    """
    if not isinstance(validators, dict):
        validators = dict(validators or {}) if hasattr(validators, "items") else {}
    headers = {}
    for name, value in (
        ("If-None-Match", validators.get("http_etag")), ("If-Modified-Since", validators.get("http_last_modified")),
    ):
        # One no request can carry (kept decoded from UTF-8, say) is left out: the page is fetched whole.
        if isinstance(value, str) and value.strip() and _sendable(value):
            headers[name] = value
    return {**PAGE_HEADERS, **headers} if headers else None


_CONDITIONAL_HEADERS = ("If-None-Match", "If-Modified-Since")


def _is_conditional(headers: Optional[Dict[str, str]]) -> bool:
    """Whether request headers ask for the page only if it changed: a 304 is an answer only then."""
    return bool(headers) and any(name in headers for name in _CONDITIONAL_HEADERS)


def document_key(url: str) -> Optional[str]:
    """A page address's ``doc_key`` (``url_key``), or ``None`` when it has none."""
    try:
        return url_key(url)
    except ValueError:
        return None


def fetch_page(
    url: str,
    max_bytes: Optional[int] = None,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30.0,
    truncate: bool = True,
    budget: Optional["FetchBudget"] = None,
    check_hop: Optional[Callable[[str], None]] = None,
) -> requests.Response:
    """GET ``url`` through the SSRF-pinned fetcher, reading at most ``max_bytes``.

    The body is streamed and counted after Content-Encoding is undone, so a
    gzip bomb or a server that never stops sending can't exhaust memory.

    Redirects are followed by hand, up to ``MAX_REDIRECTS``: each ``Location``
    is made absolute against the address that sent it and fetched through
    the same pinned fetcher, so every hop passes the SSRF guard on its own.
    A 3xx is never returned as content, nor is an HTML stub that refreshes
    to another address at once (``refresh_target``): it is a hop like a 3xx.

    Args:
        url: The address to fetch.
        max_bytes: The byte ceiling; ``None`` for a page's (``page_fetch_bytes``).
            A ``304 Not Modified`` to a conditional request
            (``conditional_headers``) is returned as it is, with no body.
        headers: Request headers; ``None`` for ``PAGE_HEADERS``. Its validators
            go with the first request only: a redirect target is fetched whole.
        timeout: Seconds per connect and read.
        truncate: Keep the first ``max_bytes`` of a larger body; ``False``
            raises ``ResponseTooLargeError`` instead.
        budget: The load's fetch budget, charged one fetch per redirect hop
            (the caller has paid for the first request).
        check_hop: Called with each redirect target before anything is asked
            of it; what it raises ends the fetch (``RobotsFilter.check_hop``).
            The first address is the caller's to check.

    Returns:
        The final response, its ``content`` the capped body and its ``url``
        the address that answered (not the dialed IP). An error status has an
        empty body; call ``raise_for_status`` as usual.

    Raises:
        UnsafeUserUrlError: If the URL, or a redirect target, fails the SSRF guard.
        RedirectError: A 3xx without a ``Location``, a redirect loop, more
            than ``MAX_REDIRECTS`` hops, a target past ``within_url_limits``
            (``RefusedRedirectError``), or a spent budget mid-chain. Also what ``check_hop`` raises.
        CredentialsInUrlError: The URL, or a redirect target, has ``user:password@``.
        ResponseTooLargeError: If the body is too large and ``truncate`` is off.
        requests.RequestException: For network failures.
    """
    if has_userinfo(url):
        raise CredentialsInUrlError(f"{without_userinfo(url)} has credentials in its address; not fetching it")
    current = url
    seen = {url}
    sent = PAGE_HEADERS if headers is None else headers
    for hop in range(MAX_REDIRECTS + 1):
        if hop:
            # The validators name the page asked for, never where it now leads:
            # another page must not answer 304 to them.
            sent = {name: value for name, value in sent.items() if name not in _CONDITIONAL_HEADERS}
        body, response = pinned_fetch_bytes(
            current,
            max_bytes=page_fetch_bytes() if max_bytes is None else max_bytes,
            headers=sent,
            timeout=timeout,
            truncate=truncate,
        )
        status = response.status_code
        if status == NOT_MODIFIED and _is_conditional(sent):
            # The answer to a conditional request (``conditional_headers``): no body, nothing to follow.
            response._content = b""
            response.url = current
            return response
        if 300 <= status < 400:
            location = _header_text(response.headers.get("Location") or "").strip()
            if status not in _REDIRECT_STATUSES or not location:
                raise RedirectError(f"{current} answered {status} with no redirect to follow")
            target = urldefrag(urljoin(current, location))[0]
        else:
            # The stream is spent and closed; hand the capped body back as the
            # response's content, so callers read ``content`` and ``text`` as
            # usual. ``url`` is the pinned IP until it is set to the page's.
            response._content = body
            response.url = current
            # A stub that sends the browser on at once ("Redirecting…") is a
            # redirect too; a page that refreshes to itself is a page.
            target = refresh_target(response, current)
            if target is None or target in seen:
                return response
        if hop == MAX_REDIRECTS:
            raise RedirectError(f"{url} took more than {MAX_REDIRECTS} redirects")
        if has_userinfo(target):
            raise CredentialsInUrlError(f"{url} redirects to an address with credentials; not following it")
        if target in seen:
            raise RedirectError(f"{url} redirects in a loop at {target}")
        if not within_url_limits(target):
            raise RefusedRedirectError(f"{url} redirects to an address too long or too deep to fetch")
        if check_hop is not None:
            check_hop(target)
        if budget is not None and not budget.take():
            raise RedirectError(f"Fetch budget spent following {url} to {target}")
        seen.add(target)
        current = target
    raise RedirectError(f"{url} took more than {MAX_REDIRECTS} redirects")  # pragma: no cover - loop returns


# A ``<meta http-equiv=refresh>`` waiting at most this many seconds is a
# redirect stub; a longer wait is a page that shows its text first.
_REFRESH_MAX_DELAY = 1
# How much of a page is searched for a refresh: it sits in the ``<head>``.
_REFRESH_SCAN_BYTES = 64 * 1024
# A refresh's ``content``: the delay, then optionally ``;`` or ``,`` and the
# address, itself optionally after ``url=``.
_REFRESH_CONTENT = re.compile(r"\s*(\d+)(?:\.\d*)?\s*(?:[;,]\s*(?:url\s*=\s*)?(.*))?", re.IGNORECASE | re.DOTALL)


def _is_refresh(value: Optional[str]) -> bool:
    """Whether an ``http-equiv`` value is ``refresh``, in any case."""
    return bool(value) and value.strip().lower() == "refresh"


def refresh_target(response: requests.Response, url: str) -> Optional[str]:
    """Where a page's ``<meta http-equiv=refresh>`` sends the browser at once (a "Redirecting…" stub), if anywhere.

    Args:
        response: A response, its ``content`` the body.
        url: The address it answered from, for a relative target.

    Returns:
        The http(s) address, without its fragment, of a refresh waiting at
        most ``_REFRESH_MAX_DELAY`` seconds; ``None`` for a response that
        isn't a 2xx HTML page, has no such refresh, or names no address.
    """
    if not 200 <= response.status_code < 300:
        return None
    content_type = response.headers.get("Content-Type")
    body = response.content
    if not is_html(content_type) or not isinstance(body, bytes):
        return None
    head = body[:_REFRESH_SCAN_BYTES]
    if b"refresh" not in head.lower():
        return None
    meta = html_soup(head, header_charset(content_type)).find("meta", attrs={"http-equiv": _is_refresh})
    match = _REFRESH_CONTENT.match(str(meta.get("content") or "")) if meta is not None else None
    if match is None or int(match.group(1)) > _REFRESH_MAX_DELAY:
        return None
    address = (match.group(2) or "").strip()
    if address[:1] in ("'", '"'):
        address = address[1:].split(address[0], 1)[0].strip()
    if not address:
        return None
    try:
        target = urldefrag(urljoin(url, address))[0]
        return target if urlsplit(target).scheme in ("http", "https") else None
    except ValueError:
        return None


def final_url(response: Any, requested: str) -> str:
    """The address a fetched page answered from, after redirects.

    Args:
        response: A ``fetch_page`` response.
        requested: The address that was asked for, used when the response
            carries none.

    Returns:
        The final URL.
    """
    url = getattr(response, "url", None)
    return url if isinstance(url, str) and url else requested


def ascii_host(host: Optional[str]) -> str:
    """A host in the lower-case ASCII form a browser's ``new URL()`` gives it.

    A label with non-ASCII characters is mapped (UTS #46, non-transitional:
    ``faß`` stays distinct from ``fass``) and written in punycode, so
    ``bücher.de`` and ``xn--bcher-kva.de`` are one host. An ASCII label is
    only lower-cased, whatever IDNA thinks of it (``a_b`` stays).

    Args:
        host: A host name as ``urlsplit`` reads it.

    Returns:
        The ASCII form; the lower-cased host as given when IDNA refuses it.
    """
    host = host or ""
    if host.isascii():
        return host.lower()
    try:
        mapped = idna.uts46_remap(host, std3_rules=False, transitional=False)
        labels = [label if label.isascii() else idna.alabel(label).decode("ascii") for label in mapped.split(".")]
    except (idna.IDNAError, UnicodeError, ValueError):
        return host.lower()
    return ".".join(labels).lower()


def bare_host(host: Optional[str]) -> str:
    """A host compared case-insensitively in its ASCII form, with ``www.`` treated as the bare host."""
    host = ascii_host(host).rstrip(".")
    return host[4:] if host.startswith("www.") else host


_DEFAULT_PORTS = {"http": 80, "https": 443}


def explicit_port(parts: SplitResult) -> Optional[int]:
    """The port an address names, unless it is its scheme's own (80 for http, 443 for https).

    Args:
        parts: The ``urlsplit`` of an address.

    Returns:
        The port, or ``None`` when there is none or it is the default.

    Raises:
        ValueError: If the port is not a number in range.
    """
    port = parts.port
    return None if port is None or port == _DEFAULT_PORTS.get(parts.scheme) else port


def host_with_port(parts: SplitResult, host: str) -> str:
    """A key's host part: ``host``, plus ``:port`` when the address names a port of its own.

    Args:
        parts: The ``urlsplit`` of an address.
        host: Its host as the key spells it (``bare_host`` or as written).

    Returns:
        ``host`` or ``host:port``; an IPv6 host goes in brackets.

    Raises:
        ValueError: If the port is not a number in range.
    """
    if ":" in host:
        host = f"[{host}]"
    port = explicit_port(parts)
    return host if port is None else f"{host}:{port}"


def _is_dot_segment(segment: str, dots: str) -> bool:
    """Whether a path segment is ``dots`` (``.`` or ``..``), each dot plain or written ``%2e``/``%2E``."""
    return segment.lower().replace("%2e", ".") == dots


def remove_dot_segments(path: str) -> str:
    """A URL path with its ``.`` and ``..`` segments resolved (RFC 3986, 5.2.4).

    Servers resolve them, so ``/docs/../admin`` is ``/admin``; a percent-encoded
    dot (``%2e``) counts too, as many servers decode it first. Only whole
    segments are dots: ``/a..b`` stays. ``..`` never climbs above the root.

    Args:
        path: The path part of a URL.

    Returns:
        The path the server would serve; a dot segment at the end leaves a
        trailing slash (``/a/b/..`` is ``/a/``).
    """
    if "." not in path and "%2" not in path:
        return path
    segments = path.split("/")
    resolved = segments[:1]  # "" for an absolute path: the root is never popped
    for index, segment in enumerate(segments[1:], start=1):
        is_last = index == len(segments) - 1
        if _is_dot_segment(segment, "."):
            pass
        elif _is_dot_segment(segment, ".."):
            if len(resolved) > 1:
                resolved.pop()
        else:
            resolved.append(segment)
            continue
        if is_last:
            resolved.append("")
    return "/".join(resolved) or "/"


# Characters RFC 3986 never needs encoded: ``%41`` is ``A`` to every server.
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_PERCENT_TRIPLET = re.compile(r"%([0-9A-Fa-f]{2})")
# Encoded separators: a server may decode them into a path's ``/`` or ``\``.
_ENCODED_SEPARATOR = re.compile(r"%(?:2F|5C)", re.IGNORECASE)


def _encode_char(char: str) -> str:
    """One character as UTF-8 percent triplets; a lone surrogate as U+FFFD, as a browser writes it."""
    if 0xD800 <= ord(char) <= 0xDFFF:
        char = "�"
    return "".join(f"%{byte:02X}" for byte in char.encode("utf-8"))


def normalize_percent_encoding(text: str) -> str:
    """A URL path (or query) in one spelling, however it was percent-encoded.

    Every non-ASCII character, space and control character is percent-encoded
    as UTF-8; then each ``%XX`` that encodes an unreserved character
    (``A-Z a-z 0-9 - . _ ~``) is decoded and every other one gets upper-case
    hex digits. ``%2F`` stays encoded: it is not the path's ``/``. A ``%``
    not followed by two hex digits is left as it is.

    Args:
        text: The path or query, as written.

    Returns:
        ``/caf%C3%A9`` for ``/café``, ``/caf%c3%a9`` and ``/caf%C3%A9`` alike;
        ``/~a`` for ``/%7Ea``.
    """
    text = "".join(_encode_char(char) if ord(char) <= 0x20 or ord(char) >= 0x7F else char for char in text)

    def triplet(match: "re.Match[str]") -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else f"%{match.group(1).upper()}"

    return _PERCENT_TRIPLET.sub(triplet, text)


def normalized_path(path: str) -> str:
    """A key's path: percent-encoding normalised (``normalize_percent_encoding``), then dot segments resolved.

    Args:
        path: The path part of a URL.

    Returns:
        The path the server would serve, in one spelling.
    """
    return remove_dot_segments(normalize_percent_encoding(path))


def is_ambiguous_path(path: str) -> bool:
    """Whether servers could read a path as another one: an encoded ``/`` or ``\\``, or a dot segment.

    Scope and skip checks treat such a path as out of scope rather than
    guess how the server resolves (or decodes) it.

    Args:
        path: The path part of a URL, as written.

    Returns:
        True for ``/docs/..%2Fadmin``, ``/a%5Cb``, ``/docs/./a`` or
        ``/a/%2e%2e/b``; a name with dots in it (``/a..b``) is no dot segment.
    """
    normalized = normalize_percent_encoding(path)
    if _ENCODED_SEPARATOR.search(normalized):
        return True
    return any(segment in (".", "..") for segment in normalized.split("/"))


def page_key(url: str, keep_www: bool = False) -> str:
    """One key per page: scheme, ``www.``, fragment, query order, a trailing slash and dot segments don't count.

    A port does, unless it is the scheme's own: ``x.io:8443/a`` is another
    server's page than ``x.io/a`` (and ``x.io:443/a``). The host is compared
    in its ASCII form (``ascii_host``) and the path and query in one
    percent-encoding (``normalize_percent_encoding``), so ``/café`` and
    ``/caf%c3%a9`` are one page.

    Args:
        url: A page URL.
        keep_www: Keep the host's ``www.``, as a section skip rule matches its
            host exactly (``https://www.x.io/*`` is the ``www.x.io`` folder).

    Returns:
        ``host[:port]/path`` (plus ``?query``), for comparing pages and skip
        rules; ``/docs/../a`` keys as ``/a``, the page a server answers with.

    Raises:
        ValueError: If the URL cannot be parsed.
    """
    parts = urlsplit(normalize_page_url(url.strip()))
    host = ascii_host(parts.hostname).rstrip(".") if keep_www else bare_host(parts.hostname)
    key = f"{host_with_port(parts, host)}{normalized_path(parts.path).rstrip('/')}"
    return f"{key}?{normalize_percent_encoding(parts.query)}" if parts.query else key


def is_refused_redirect(url: str, error: Optional[BaseException]) -> bool:
    """Whether fetching ``url`` ended at a redirect to an address no load fetches.

    Disallowed by robots.txt, past ``within_url_limits``, or with credentials
    in it. It tells where ``url`` leads, though a ``RequestException`` like a failed fetch.
    """
    return isinstance(error, RefusedRedirectError) or (
        isinstance(error, CredentialsInUrlError) and not has_userinfo(url)
    )


def _same_page(url: str, other: str) -> bool:
    """Whether two addresses are one page (``page_key``); one that can't be parsed is no other's."""
    try:
        return page_key(url) == page_key(other)
    except ValueError:
        return False


def note_where_it_led(
    led_to: Dict[str, Set[str]], url: str, hops: Iterable[str], error: Optional[BaseException] = None,
    loaded: bool = False,
) -> None:
    """Record in ``led_to`` (``BaseRemote.led_to``) where an address leads, when its fetch told.

    Told by a page that loaded, or by a redirect to another page that
    answered or that no load fetches. Not told by a fetch that failed
    (``fetch_failure``), wherever it got to: the address it stopped at may
    redirect further, or be where a site sends whoever it turns away. Nor by
    an address that answered for itself with no text, also through a redirect
    to another spelling of it (``https``, ``www.``, a slash).

    Args:
        led_to: The record; an address fetched twice keeps both answers.
        url: The address asked for.
        hops: The addresses its redirects led to.
        error: What ended the fetch, if anything did.
        loaded: Whether a page came of it, or its page is unchanged.
    """
    refused = is_refused_redirect(url, error)
    if error is not None and not refused and fetch_failure(error):
        return
    hops = set(hops)
    if loaded or refused or any(not _same_page(hop, url) for hop in hops):
        led_to.setdefault(url, set()).update(hops)


def note_requested_url(document: Document, requested: str) -> None:
    """Record on a web page's document that fetching ``requested`` ended at it.

    ``extra_info["requested_urls"]`` lists, in the order they were met, the
    distinct addresses (by ``page_key``) that led to the page, other than the
    page's own (its ``source``, or another spelling of it, such as ``www.``).

    Args:
        document: A web page's document; ``extra_info["source"]`` its address.
        requested: The address that was fetched.
    """
    info = document.extra_info
    urls = info.setdefault("requested_urls", [])
    source = info.get("source") or ""
    if requested == source:
        return
    try:
        requested_key = page_key(requested)
        if requested_key == page_key(source) or any(page_key(url) == requested_key for url in urls):
            return
    except ValueError:
        if requested in urls:
            return
    urls.append(requested)


def merge_requested_urls(kept: Document, duplicate: Document) -> None:
    """Fold the addresses that led to ``duplicate`` (the same page, loaded again) into ``kept``.

    Args:
        kept: The page's document that stays.
        duplicate: A later document of the same page, dropped by the caller.
    """
    kept.extra_info.setdefault("requested_urls", [])
    for requested in duplicate.extra_info.get("requested_urls") or []:
        note_requested_url(kept, requested)


class FetchBudget:
    """Fetches one load may still make, and until when, shared by every loader it runs."""

    def __init__(self, limit: int, deadline: Optional[float] = None):
        """
        Args:
            limit: How many fetches the load may make in all.
            deadline: The ``time.monotonic()`` past which it may start none;
                ``None`` for no time limit.
        """
        self.remaining = max(0, int(limit))
        self.deadline = deadline

    def spent(self) -> bool:
        """Whether the load may start no more fetches: none left, or its deadline passed.

        Returns:
            True when spent; a budget past its deadline has no fetches left.
        """
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self.remaining = 0
        return self.remaining <= 0

    def take(self) -> bool:
        """Spend one fetch.

        Returns:
            False, spending nothing, when the budget is used up or its
            deadline has passed.
        """
        if self.spent():
            return False
        self.remaining -= 1
        return True


# Site chrome: never the page's content. Headers and footers go only at page
# level (see ``_strip_chrome``).
_CHROME_TAGS = ["script", "style", "svg", "iframe", "nav"]
# What keeps a footer: an article's byline or a quote's attribution is content.
_FOOTER_KEEPERS = ("article", "main", "blockquote")
# Elements whose adjacent links stay on their line, a space between them: a
# list can't sit in a heading or a table cell.
_ONE_LINE_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6", "td", "th")
# Code: its links are left exactly as written.
_CODE_TAGS = ("pre", "code")
# Controls and hidden markup: removed too, but a page may render its content
# inside one (a whole-page <form>, a JS app's <noscript> or <template>), so
# the near-empty guard measures the page before these go.
_CONTROL_TAGS = ["noscript", "template", "form", "button", "select"]
_CHROME_ROLES = ["navigation", "banner", "contentinfo", "search"]
# Heading permalinks ("¶", "#") and edit links.
_ANCHOR_SELECTORS = "a.headerlink, a.anchor, a.hash-link, a[aria-hidden=true], .mw-editsection"
# Elements that start a block of their own: beside a link run they are
# layout, not the sentence the links sit in.
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "details", "dd", "div", "dl", "dt", "figcaption", "figure",
    "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
    "section", "summary", "table", "ul",
})
# Elements whose text a link must fill on its own to count as a bare link.
_TEXT_BLOCKS = ["p", "li", "td", "th", "dd", "dt", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "figcaption"]

# A root holding less than this share of the page's text is a wrapper, not the content.
_MIN_ROOT_SHARE = 0.25
# An extract below this share of the root's text means the stripping ate the
# content (a JS app, content inside a <form>); the page keeps its plain text.
_MIN_EXTRACT_SHARE = 0.3
# An aside with at least this share of its text in links is a menu; a lower
# one is a footnote or callout and stays.
_ASIDE_LINK_SHARE = 0.6


@dataclass
class PageContent:
    """A page's main content and what the citation needs about it.

    ``author``, ``published``, ``modified`` and ``canonical`` are what the
    page's own ``<meta>`` and ``<link rel=canonical>`` say, as written (best
    effort; ``None`` when it says nothing).
    """

    text: str
    title: Optional[str]
    language: Optional[str]
    author: Optional[str] = None
    published: Optional[str] = None
    modified: Optional[str] = None
    canonical: Optional[str] = None


# ``<meta>`` names (``name``, ``property`` or ``itemprop``, lower-case) that
# give a page's author and dates, most specific first.
_AUTHOR_META = ("author", "article:author", "dc.creator", "dcterms.creator", "citation_author")
_PUBLISHED_META = (
    "article:published_time", "datepublished", "dcterms.created", "dc.date", "date", "citation_publication_date",
)
_MODIFIED_META = ("article:modified_time", "og:updated_time", "datemodified", "dcterms.modified", "last-modified")


def _page_meta(soup: BeautifulSoup, base_url: str) -> Dict[str, Optional[str]]:
    """The author, dates and canonical address a page states about itself.

    Reads ``<meta name|property|itemprop=... content=...>`` (first of each
    name wins) and the first ``<link rel=canonical>``, resolved against the
    page's address and kept only when it is an ``http(s)`` address. An author
    given as an address (``article:author`` may name a profile page) is no name
    and is skipped. Nothing is fetched.
    """
    named: Dict[str, str] = {}
    for tag in soup.find_all("meta"):
        content = tag.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        for attribute in ("name", "property", "itemprop"):
            name = tag.get(attribute)
            if isinstance(name, str) and name.strip():
                named.setdefault(name.strip().lower(), _without_nul(content).strip())

    def first(names: Sequence[str], skip_addresses: bool = False) -> Optional[str]:
        for name in names:
            value = named.get(name)
            if value and not (skip_addresses and value.lower().startswith(("http://", "https://"))):
                return value
        return None

    canonical = None
    for link in soup.find_all("link", href=True):
        rel = link.get("rel")
        rels = rel if isinstance(rel, list) else str(rel or "").split()
        if "canonical" not in (r.lower() for r in rels):
            continue
        try:
            address = urljoin(base_url, str(link["href"]).strip())
        except ValueError:
            break
        if urlsplit(address).scheme in ("http", "https"):
            canonical = _without_nul(address)
        break
    return {
        "author": first(_AUTHOR_META, skip_addresses=True),
        "published": first(_PUBLISHED_META),
        "modified": first(_MODIFIED_META),
        "canonical": canonical,
    }


class _LinkConverter(WhitespacePreservingConverter):
    """Markdown with link URLs dropped, or kept only for links inside sentences."""

    def __init__(self, base_url: str, keep_links: bool):
        # Identifiers like ensure_ascii and MAX_TOKENS must stay searchable.
        super().__init__(**MARKDOWNIFY_OPTIONS, escape_underscores=False, escape_asterisks=False, escape_misc=False)
        self.base_url = base_url
        self.keep_links = keep_links
        # Each text block's text, and each element's block, found once per conversion.
        self._block_text: Dict[int, str] = {}
        self._block_of: Dict[int, Optional[Tag]] = {}

    def convert_a(self, el, text, *args, **kwargs):
        text = (text or "").strip()
        if not text:
            return ""
        if not self.keep_links or _is_bare_link(el, self._block_text, self._block_of):
            return text
        href = (el.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            return text
        try:
            url = urljoin(self.base_url, href)
            scheme = urlparse(url).scheme
        except ValueError:
            return text
        if scheme not in ("http", "https"):
            return text
        return f"[{text}]({_link_destination(url)})"


def _link_destination(url: str) -> str:
    """``url`` as a Markdown link destination nothing in it can end early (``<url>`` when it holds parentheses)."""
    url = re.sub(r"[\s<>]", lambda m: quote(m.group(0), safe=""), url)
    return f"<{url}>" if "(" in url or ")" in url else url


def _nearest_ancestor(tag: Tag, names: Sequence[str], memo: Dict[int, Optional[Tag]]) -> Optional[Tag]:
    """The nearest element above ``tag`` named in ``names``; ``memo`` (one per tree and ``names``) saves re-walks."""
    path = []
    node = tag.parent
    found = None
    while node is not None:
        if id(node) in memo:
            found = memo[id(node)]
            break
        if node.name in names:
            found = node
            break
        path.append(node)
        node = node.parent
    for walked in path:
        memo[id(walked)] = found
    return found


def _is_bare_link(link: Tag, block_text: Dict[int, str], block_of: Dict[int, Optional[Tag]]) -> bool:
    """Whether a link is the whole text of its text block (a menu item, a card), or sits in none."""
    block = _nearest_ancestor(link, _TEXT_BLOCKS, block_of)
    if block is None:
        return True
    text = block_text.get(id(block))
    if text is None:
        text = block_text[id(block)] = block.get_text(" ", strip=True)
    return text == link.get_text(" ", strip=True)


def link_base(soup: BeautifulSoup, page_url: str) -> str:
    """The address a page's relative links resolve against: its first ``<base href>``, else its own.

    Args:
        soup: The parsed page.
        page_url: The page's address.

    Returns:
        The ``<base href>`` made absolute against ``page_url`` when it is an
        http(s) address with a host; ``page_url`` otherwise.
    """
    base = soup.find("base", href=True)
    if base is None:
        return page_url
    try:
        resolved = urljoin(page_url, str(base["href"]).strip())
        parts = urlsplit(resolved)
    except ValueError:
        return page_url
    return resolved if parts.scheme in ("http", "https") and parts.hostname else page_url


def _text_length(element: Tag) -> int:
    """How many characters of visible text an element holds."""
    return len(element.get_text(" ", strip=True))


# The strings ``get_text`` reads inside an ordinary element.
_TEXT_STRINGS = (NavigableString, CData)


def _measure_text(root: Tag) -> Dict[int, Tuple[int, int]]:
    """Every element's ``_text_length`` and the share of it inside links, in one pass, children before parents.

    Args:
        root: The element whose descendants (and itself) are measured.

    Returns:
        By element ``id``: ``(text length, link text length)``, the second
        the sum of ``_text_length`` of every ``<a>`` inside it (itself too),
        as summing them one by one would count it.
    """
    # By element id: [characters, non-blank strings, link characters].
    sums: Dict[int, List[int]] = {}
    measures: Dict[int, Tuple[int, int]] = {}
    nodes = [root, *root.descendants]
    for node in reversed(nodes):
        parent = node.parent if node is not root else None
        if isinstance(node, Tag):
            chars, count, linked = sums.pop(id(node), (0, 0, 0))
            length = chars + max(count - 1, 0)
            if node.name == "a":
                linked += length
            measures[id(node)] = (length, linked)
        elif type(node) in _TEXT_STRINGS:
            chars, count, linked = len(node.strip()), 1, 0
            if not chars:
                continue
        else:
            continue
        if parent is not None:
            total = sums.setdefault(id(parent), [0, 0, 0])
            total[0] += chars
            total[1] += count
            total[2] += linked
    return measures


def _pick_root(soup: BeautifulSoup) -> Tag:
    """The page's main content element: a single ``main``/``article``, else ``body``."""
    body = soup.body or soup
    total = _text_length(body)
    for selector in ("main", "[role=main]", "article"):
        found = soup.select(selector)
        if len(found) == 1 and total and _text_length(found[0]) / total >= _MIN_ROOT_SHARE:
            return found[0]
    return body


def _is_link_list(total: int, linked: int) -> bool:
    """Whether an aside measured ``total`` characters of text, ``linked`` of them in links, is a menu."""
    return total == 0 or linked / total >= _ASIDE_LINK_SHARE


def _strip_chrome(root: Tag) -> None:
    """Remove site chrome in place: scripts, menus, page headers and footers, link-list asides, permalinks.

    A footer inside an article, ``<main>`` or a quote stays, as an article's
    header does. Controls are left for ``_strip_controls``.
    """
    for tag in root.find_all(_CHROME_TAGS):
        tag.decompose()
    for role in _CHROME_ROLES:
        for tag in root.select(f"[role={role}]"):
            tag.decompose()
    # A page-level header is site chrome; an article's own header holds its title.
    in_article: Dict[int, Optional[Tag]] = {}
    page_headers = [
        tag for tag in root.find_all("header") if _nearest_ancestor(tag, ("article", "main"), in_article) is None
    ]
    # Innermost first, so no header is removed after the one around it.
    for tag in reversed(page_headers):
        tag.decompose()
    in_content: Dict[int, Optional[Tag]] = {}
    page_footers = [
        tag for tag in root.find_all("footer") if _nearest_ancestor(tag, _FOOTER_KEEPERS, in_content) is None
    ]
    for tag in reversed(page_footers):
        tag.decompose()
    complementary = {id(tag) for tag in root.select("[role=complementary]")}
    asides = [tag for tag in root.find_all(True) if tag.name == "aside" or id(tag) in complementary]
    if asides:
        # Each aside is judged on the tree as it is before any aside goes, so
        # one measure of the whole tree serves them all.
        measures = _measure_text(root)
        menus = [tag for tag in asides if _is_link_list(*measures[id(tag)])]
        # Innermost first, so no aside is removed after the one around it.
        for tag in reversed(menus):
            tag.decompose()
    for tag in root.select(_ANCHOR_SELECTORS):
        tag.decompose()


def _strip_controls(root: Tag) -> None:
    """Remove forms, buttons, selects and ``<noscript>``/``<template>`` markup in place."""
    for tag in root.find_all(_CONTROL_TAGS):
        tag.decompose()


def _images_to_alt_text(root: Tag) -> None:
    """Replace each image with its alt text, in place."""
    for img in root.find_all("img"):
        alt = (img.get("alt") or "").strip()
        img.replace_with(NavigableString(alt))


def _holds_running_text(parent: Tag, measures: Dict[int, Tuple[int, int]]) -> bool:
    """Whether a direct child is text, or an inline element other than a link holding text (``_measure_text``)."""
    for child in parent.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            if child.strip():
                return True
        elif isinstance(child, Tag) and child.name != "a" and child.name not in _BLOCK_TAGS:
            if id(child) in measures:
                has_text = measures[id(child)][0] > 0
            else:
                has_text = bool(child.get_text(strip=True))
            if has_text:
                return True
    return False


def _listify_link_runs(soup: BeautifulSoup, root: Tag) -> None:
    """Turn runs of adjacent links (card grids, tag lists) into a list.

    With no text between them, markdownify glues their labels into one word
    ("QuickstartConcepts"). Links inside running text ("Install with pip
    conda or from source") stay in their sentence, a space put between any
    that touch; so do links in a heading or table cell, where a list can't
    go. Links in code are left as written.
    """
    # Measured once up front: moving links into a list changes no element's text.
    measures = _measure_text(root)
    in_code: Dict[int, Optional[Tag]] = {}
    in_line: Dict[int, Optional[Tag]] = {}
    for parent in [root, *root.find_all(True)]:
        run = []
        runs = []
        for child in list(parent.children):
            if getattr(child, "name", None) == "a":
                run.append(child)
            elif isinstance(child, NavigableString) and not child.strip():
                continue
            else:
                if len(run) > 1:
                    runs.append(run)
                run = []
        if len(run) > 1:
            runs.append(run)
        if not runs:
            continue
        if parent.name in _CODE_TAGS or _nearest_ancestor(parent, _CODE_TAGS, in_code) is not None:
            continue
        one_line = parent.name in _ONE_LINE_TAGS or _nearest_ancestor(parent, _ONE_LINE_TAGS, in_line) is not None
        if one_line or _holds_running_text(parent, measures):
            for links in runs:
                for link in links[1:]:
                    if getattr(link.previous_sibling, "name", None) == "a":
                        link.insert_before(NavigableString(" "))
            continue
        for links in runs:
            listing = soup.new_tag("ul")
            links[0].insert_before(listing)
            for link in links:
                item = soup.new_tag("li")
                listing.append(item)
                item.append(link.extract())


def _page_title(soup: BeautifulSoup) -> str:
    """The text of the page's first ``<title>`` outside inline SVG or MathML (whose titles name an icon), or ``""``."""
    in_graphic: Dict[int, Optional[Tag]] = {}
    for tag in soup.find_all("title"):
        if _nearest_ancestor(tag, ("svg", "math"), in_graphic) is None:
            return tag.get_text(strip=True)
    return ""


def _first_heading(root: Tag) -> Optional[str]:
    """The text of the first ``<h1>``, or ``None``."""
    heading = root.find("h1")
    text = heading.get_text(" ", strip=True) if heading else ""
    return text or None


def extract_page(
    html: Union[str, bytes], url: str, keep_links: bool = False, encoding: Optional[str] = None,
) -> PageContent:
    """Extract a page's main content as Markdown.

    Args:
        html: The page. Pass bytes when you have them: BeautifulSoup then reads
            the charset from the page itself.
        url: The page's address, for resolving relative links.
        keep_links: Keep the URL of links that sit inside a sentence.
        encoding: The charset the HTTP ``Content-Type`` declares
            (``header_charset``); it wins over a ``<meta>`` tag, as in browsers.

    Returns:
        The Markdown, the ``<title>`` (else the first heading) and the
        ``lang`` attribute. When the extract is near-empty against the page's
        text without its chrome (the controls stripped after it can hold the
        content), the text is that plain text instead. A page nested too deep
        to convert is parsed again the way browsers close implied end tags
        (``lxml``), and keeps its plain text when that is still too deep.
    """
    if isinstance(html, bytes):
        html = cap_markup_bytes(html, int(settings.MARKUP_MAX_BYTES), url)
    try:
        return _extract(html_soup(html, encoding), url, keep_links, plain_when_too_deep=False)
    except MarkupTooDeepError:
        pass
    # html.parser nests every unclosed <p> or <li> in the one before it, so a
    # long list written the HTML 4 way nests hundreds deep; lxml closes them.
    logger.info(f"Page {url} nests too deep to convert; parsing it again with lxml")
    try:
        soup = html_soup(html, encoding, parser="lxml")
    except FeatureNotFound:
        soup = html_soup(html, encoding)
    return _extract(soup, url, keep_links, plain_when_too_deep=True)


def _extract(soup: BeautifulSoup, url: str, keep_links: bool, plain_when_too_deep: bool) -> PageContent:
    """``extract_page`` of a parsed page, changed in place.

    Raises:
        MarkupTooDeepError: The page is too deep to convert and ``plain_when_too_deep`` is off.
    """
    title = _page_title(soup)
    language = (soup.html.get("lang") if soup.html else None) or None
    base_url = link_base(soup, url)
    stated = _page_meta(soup, url)
    root = _pick_root(soup)
    title = title or _first_heading(root)
    # Measured once the chrome is gone: a long menu beside a short article
    # isn't content the extract lost. Only the controls, which can hold a
    # page's content, count against the extract.
    _strip_chrome(root)
    plain = root.get_text("\n", strip=True)
    _strip_controls(root)
    _images_to_alt_text(root)
    _listify_link_runs(soup, root)
    markdown = soup_to_markdown(
        root, converter=_LinkConverter(base_url, keep_links), plain_when_too_deep=plain_when_too_deep,
    )

    if len(markdown) < _MIN_EXTRACT_SHARE * len(plain):
        logger.info(f"Page extract of {url} is near-empty ({len(markdown)} of {len(plain)} chars); keeping plain text")
        markdown = re.sub(r"\n{3,}", "\n\n", plain)
    return PageContent(text=markdown, title=title or None, language=language, **stated)


# Text a page address may serve instead of HTML (llms.txt, a raw README), kept
# as written. JSON counts only for a page added by address: there it was asked
# for, while a crawl or sitemap reaching JSON has hit an API or a feed.
_PLAIN_TEXT_TYPES = ("text/plain", "text/markdown", "text/x-markdown")
# A level-one ATX heading line. Linear on any input: the closing ``#`` run is
# stripped in Python (a lazy group between optional runs backtracked cubically).
_ATX_TITLE = re.compile(r"^#[ \t]+(.*)$", re.MULTILINE)
# A title is the text's first heading; only this much of the start is searched.
_TITLE_SCAN_CHARS = 4096


def _markdown_title(text: str) -> Optional[str]:
    """The first ``# Heading`` near the start of plain text or Markdown, without its closing ``#`` run, or ``None``."""
    match = _ATX_TITLE.search(text, 0, _TITLE_SCAN_CHARS)
    if not match:
        return None
    title = match.group(1).rstrip(" \t")
    # A closing run counts only after a space: ``# C#`` keeps its ``#``.
    unclosed = title.rstrip("#")
    if unclosed != title and (not unclosed or unclosed[-1] in " \t"):
        title = unclosed.rstrip(" \t")
    return title or None


def _media_type(content_type: Optional[str]) -> str:
    """The bare, lower-case media type of a ``Content-Type`` header."""
    return (content_type or "").split(";")[0].strip().lower()


def is_html(content_type: Optional[str]) -> bool:
    """Whether a response is an HTML page (and so may hold links to follow).

    Args:
        content_type: The response's ``Content-Type``; ``None`` is taken as HTML.

    Returns:
        True for HTML and XHTML.
    """
    if not content_type:
        return True
    media = _media_type(content_type)
    return media in ("text/html", "application/xhtml+xml") or media.endswith("+html")


def _is_plain_text(content_type: Optional[str], explicit: bool) -> bool:
    """Whether a non-HTML response is text to keep as written."""
    media = _media_type(content_type)
    if media in _PLAIN_TEXT_TYPES:
        return True
    return explicit and (media == "application/json" or media.endswith("+json"))


_BOMS = (codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)

# UTF-16 and UTF-32 as a guesser or ``<meta>`` may spell them; BeautifulSoup
# matches names lower-cased but otherwise as written.
_WIDE_ENCODINGS = frozenset(
    f"utf{dash}{bits}{order}"
    for bits in ("16", "32")
    for dash in ("-", "_", "")
    for order in ("", "le", "be", "-le", "-be", "_le", "_be")
)


def header_charset(content_type: Optional[str]) -> Optional[str]:
    """The charset a ``Content-Type`` header declares, when Python knows it.

    Args:
        content_type: The response's ``Content-Type``.

    Returns:
        The charset label as written, or ``None`` when there is none or it
        names no text encoding: Python also knows ``base64``, ``zlib`` or
        ``rot13`` as codecs, but bytes-to-bytes ones that no text decodes by,
        and ``idna``/``punycode`` encode host names, not pages.
    """
    match = re.search(r"charset\s*=\s*[\"']?([\w.:-]+)", content_type or "", re.IGNORECASE)
    if not match:
        return None
    try:
        codec = codecs.lookup(match.group(1))
    except LookupError:
        return None
    if not getattr(codec, "_is_text_encoding", True) or codec.name in _HOST_NAME_CODECS:
        return None
    return match.group(1)


# Codecs Python counts as text encodings that no page is written in.
_HOST_NAME_CODECS = frozenset({"idna", "punycode"})


def html_soup(html: Union[str, bytes], encoding: Optional[str] = None, parser: str = "html.parser") -> BeautifulSoup:
    """Parse a page, decoding bytes by the header's charset when it gives one.

    Args:
        html: The page.
        encoding: The ``Content-Type`` charset (``header_charset``); ``None``
            leaves BeautifulSoup to read the page's ``<meta>`` or guess. A
            byte-order mark wins over it, as in browsers. Without either, the
            page is never read as UTF-16 or UTF-32, which browsers don't guess
            either: a guesser takes a page with stray NUL bytes for UTF-16.
        parser: The BeautifulSoup tree builder.

    Returns:
        The parsed page.

    Raises:
        FeatureNotFound: If ``parser`` isn't installed.
    """
    if isinstance(html, bytes) and not html.startswith(_BOMS):
        if encoding:
            return BeautifulSoup(html, parser, from_encoding=encoding)
        return BeautifulSoup(html, parser, exclude_encodings=_WIDE_ENCODINGS)
    return BeautifulSoup(html, parser)


def _decode_text(body: Union[str, bytes], content_type: Optional[str], url: str) -> str:
    """A plain-text body cut at ``MARKUP_MAX_BYTES`` on a line, decoded by its declared charset (else UTF-8)."""
    if isinstance(body, str):
        body = body.encode("utf-8")
    body = cap_markup_bytes(body, int(settings.MARKUP_MAX_BYTES), url)
    try:
        return body.decode(header_charset(content_type) or "utf-8", errors="replace")
    except (LookupError, UnicodeError, ValueError) as e:
        # A codec that refuses ``errors="replace"`` or fails outright: the
        # page is still read, as UTF-8.
        logger.info(f"Decoding {url} by its declared charset failed ({e}); reading it as UTF-8")
        return body.decode("utf-8", errors="replace")


def _without_nul(text: str) -> str:
    """``text`` without U+0000, which PostgreSQL text and JSONB refuse to store."""
    return text.replace("\x00", "")


def _page_facts(
    content_type: Optional[str], headers: Optional[Any], page: Optional[PageContent] = None,
) -> Dict[str, Any]:
    """What the response and the page say about the page (M04), from the one fetch.

    The stable facts (``document_facts``) are what the page says of itself:
    its ``<meta>`` author and published and modified times, its canonical
    address and language, and its media type. The response's ``ETag`` and
    ``Last-Modified`` are kept as ``http_etag`` / ``http_last_modified``,
    which are volatile: a deploy changes them for every page whose text did
    not change, and that must not rewrite them. The fetch time is not an
    origin date.
    """
    def header(name: str) -> Optional[str]:
        # As ``http.client`` read it (latin-1), not decoded: the bytes it stands for are what goes back.
        value = headers.get(name) if headers is not None else None
        return _without_nul(value).strip() or None if isinstance(value, str) else None

    language = _without_nul(page.language or "").strip() if page is not None else ""
    facts = document_facts(
        media_type=_media_type(content_type) or None,
        origin_created_at=page.published if page is not None else None,
        origin_modified_at=page.modified if page is not None else None,
        author=page.author if page is not None else None,
        origin={"canonical_url": page.canonical if page is not None else None, "language": language},
    )
    for key, name in (("http_etag", "ETag"), ("http_last_modified", "Last-Modified")):
        value = header(name)
        # A conditional request sends it back as it is (``conditional_headers``).
        if value:
            facts[key] = value
    return facts


def page_document(
    body: Union[str, bytes],
    content_type: Optional[str],
    url: str,
    include_host: bool = False,
    keep_links: bool = False,
    explicit: bool = False,
    headers: Optional[Any] = None,
) -> Optional[Document]:
    """Build the ingest ``Document`` for a fetched page.

    Args:
        body: The response body (bytes preferred, see ``extract_page``).
        content_type: The response's ``Content-Type``; ``None`` is taken as HTML.
        url: The page's address, stored as ``source``.
        include_host: Prefix the host in ``file_path`` (an ingest spanning hosts).
        keep_links: Keep the URL of links inside sentences.
        explicit: The page was added by its address, not found by a crawl or
            sitemap; JSON is then kept as text too.
        headers: The response's headers, for its ``ETag`` and ``Last-Modified``
            (``_page_facts``, volatile); nothing else is fetched for them.

    Returns:
        The document, or ``None`` for a binary response (a PDF or image a
        sitemap or crawl reached) or a page with no text. Plain text and
        Markdown are kept as written, titled by their first ``#`` heading.
        NUL characters are dropped from the text, title and language.
    """
    if not is_html(content_type):
        if not _is_plain_text(content_type, explicit):
            logger.info(f"Skipping {url}: {content_type} is not a web page")
            return None
        text = _without_nul(_decode_text(body, content_type, url)).strip()
        if not text:
            logger.info(f"Skipping {url}: no text")
            return None
        metadata = {"source": url}
        # JSON has no headings to title it by.
        title = _markdown_title(text) if _media_type(content_type) in _PLAIN_TEXT_TYPES else None
        if title:
            metadata["title"] = title
        metadata["file_path"] = url_to_virtual_path(url, include_host)
        metadata.update(remote_identity(url_key, url, url=url))
        metadata.update(_page_facts(content_type, headers))
        return Document(text, extra_info=metadata)
    page = extract_page(body, url, keep_links=keep_links, encoding=header_charset(content_type))
    text = _without_nul(page.text)
    if not text.strip():
        logger.info(f"Skipping {url}: no text")
        return None
    metadata = {"source": url}
    title = _without_nul(page.title or "").strip()
    if title:
        metadata["title"] = title
    language = _without_nul(page.language or "").strip()
    if language:
        metadata["language"] = language
    # The worker keys the file tree by file_path; the chunks view filters by it.
    metadata["file_path"] = url_to_virtual_path(url, include_host)
    # The page's identity is its normalised address: two hosts serving one path are two documents.
    metadata.update(remote_identity(url_key, url, url=url))
    metadata.update(_page_facts(content_type, headers, page))
    return Document(text, extra_info=metadata)
