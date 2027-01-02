"""SSRF protection for user-supplied OpenAI-compatible base URLs.

This module is the single chokepoint for validating any URL that a user
provides as an OpenAI-compatible ``base_url`` ("Bring Your Own Model").
The backend will later issue outbound HTTP requests to that URL on the
user's behalf, so we must reject anything that could be used to reach
internal-network resources (cloud metadata services, RFC 1918 ranges,
loopback, link-local, etc.).

Five entry points:

* :func:`validate_user_base_url` — called at create/update time on REST
  routes that persist the URL, to give the user immediate feedback.
* :func:`pinned_post` — called at dispatch time when the caller drives
  ``requests`` directly (e.g. the ``/api/models/test`` endpoint).
  Resolves once, dials the IP literal, preserves the original hostname
  in the ``Host`` header and via SNI / cert verification for HTTPS.
* :func:`pinned_httpx_client` — called at dispatch time when the caller
  hands an ``httpx2.Client`` to a third-party SDK (e.g. the OpenAI
  Python SDK via ``OpenAI(http_client=...)``). Same DNS-rebinding
  closure on the httpx transport layer.
* :func:`guarded_async_client` — an ``httpx2.AsyncClient`` for async SDKs
  (MCP) that may send requests to hosts beyond the validated URL: every
  host is checked and pinned on first use.
* :func:`check_connections` — makes a ``urllib3.PoolManager`` that a
  third-party SDK owns (boto3) check the host again for each connection it
  opens, and dial the address that passed.

Why all of them: the OpenAI / httpx ecosystem performs its own DNS lookup
inside ``socket.getaddrinfo`` when a connection opens, so a hostile DNS
server can hand a public IP to the validator and a loopback / link-local
address to the HTTP client. Validate-then-construct-SDK is unsafe; the
pinned variants close that TOCTOU window by resolving exactly once and
dialing the chosen IP literal directly.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import unquote, urlsplit, urlunsplit

# httpx2 (the maintained fork of httpx, by its original author, published by
# Pydantic at github.com/pydantic/httpx2) is what the OpenAI and Anthropic
# SDKs run on; a client built on the old ``httpx`` is rejected at their
# construction. This module uses it only for the pinned clients below — its
# own fetches go through ``requests``.
import anyio
import httpx2 as httpx
import requests
import urllib3
from requests.adapters import HTTPAdapter

# Allowed URL schemes. Anything else (file, gopher, ftp, data, ...) is
# rejected outright because it either bypasses HTTP entirely or enables
# protocol smuggling against the proxy stack.
_ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})

# Hostnames that resolve to a loopback / metadata / unspecified address
# but which we want to reject *by name* as well, so the rejection
# message is unambiguous and so we never accidentally call DNS on them.
_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "0.0.0.0",
        "::",
        "::1",
        "ip6-localhost",
        "ip6-loopback",
        # GCP metadata service. AWS/Azure use 169.254.169.254 which the
        # IP-range check below already covers via the link-local range,
        # but Google's hostname does not always resolve to a link-local
        # IP from every VPC, so we hard-deny the string too.
        "metadata.google.internal",
    }
)

# Carrier-grade NAT (RFC 6598). Python's ``ipaddress`` module does NOT
# classify this range as ``is_private``, so we must check it explicitly.
_CGNAT_NETWORK_V4: ipaddress.IPv4Network = ipaddress.IPv4Network("100.64.0.0/10")

# Cloud metadata services outside the link-local range. Together with every
# link-local and unspecified address, ``SAFE_URL_ALLOWED_HOSTS`` never opens them.
_METADATA_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.ip_address("fd00:ec2::254"),  # AWS IMDS over IPv6
        ipaddress.ip_address("fd20:ce::254"),  # Google Cloud metadata over IPv6
        ipaddress.ip_address("100.100.100.200"),  # Alibaba Cloud, inside CGNAT
    }
)


class UnsafeUserUrlError(ValueError):
    """Raised when a user-supplied URL fails SSRF validation.

    Subclasses :class:`ValueError` so call sites that already treat
    invalid input as a 400-class error continue to work. The string
    message names the specific reason (scheme, hostname, resolved IP,
    DNS failure, ...) so that it can be surfaced to the user verbatim.
    """


class UnresolvableHostError(UnsafeUserUrlError):
    """Raised when a URL's hostname could not be resolved (a DNS failure).

    Unlike the other rejections it says nothing about the address being
    unsafe: the lookup failed, perhaps only for now. A caller that must tell
    "unreachable" from "refused" (a sync deciding whether a site's pages are
    gone) catches this one.
    """


class ResponseTooLargeError(Exception):
    """Raised by :func:`pinned_fetch_bytes` and :func:`pinned_request` when a response body exceeds
    the caller's byte ceiling (declared via ``Content-Length`` or found
    during the bounded read)."""


def _strip_ipv6_brackets(host: str) -> str:
    """Return ``host`` with surrounding ``[`` / ``]`` removed if present."""

    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return ``True`` if ``ip`` falls in any range we refuse to dial.

    This is the single source of truth for the IP-range policy:

    * loopback (``127.0.0.0/8``, ``::1``)
    * private (RFC 1918, ULA ``fc00::/7``)
    * link-local (``169.254.0.0/16``, ``fe80::/10``)
    * multicast (``224.0.0.0/4``, ``ff00::/8``)
    * unspecified (``0.0.0.0``, ``::``)
    * reserved (``240.0.0.0/4``, etc.)
    * carrier-grade NAT (``100.64.0.0/10``) — not covered by ``is_private``

    An IPv4-mapped IPv6 address (``::ffff:a.b.c.d``) reaches the IPv4 host on a
    dual-stack socket, so it is judged by the IPv4 address it carries.
    """

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    ):
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK_V4:
        return True
    return False


def _allowlist(
    allowed_hosts: list[str] | None,
) -> tuple[set[str], list[ipaddress.IPv4Network | ipaddress.IPv6Network]]:
    """Split the operator's entries into lowercase IDNA hostnames and networks."""
    if allowed_hosts is None:
        from docsgpt.core.settings import settings

        allowed_hosts = getattr(settings, "SAFE_URL_ALLOWED_HOSTS", None) or []

    names: set[str] = set()
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for raw in allowed_hosts:
        entry = _strip_ipv6_brackets(str(raw or "").strip()).lower().rstrip(".")
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            # Not an address or range, so a hostname; one with no IDNA form never matches.
            try:
                names.add(_ascii_host(entry))
            except UnsafeUserUrlError:
                continue
    return names, networks


def allowed_by_operator(
    host: str | None, ip: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allowed_hosts: list[str] | None = None,
) -> bool:
    """Whether the operator lets the caller reach the blocked address ``ip``.

    An IP/CIDR entry opens the addresses inside it; a hostname entry opens
    whatever ``host`` resolved to, except loopback. Link-local, cloud metadata
    and unspecified addresses are never opened.

    Args:
        host: The URL's hostname, or ``None`` when the URL names an IP literal.
        ip: An address the URL's host resolved to (or the literal itself).
        allowed_hosts: Connector-specific entries. Only HTTP callers use the default URL list.
    """

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_link_local or ip.is_unspecified or ip in _METADATA_IPS:
        return False
    names, networks = _allowlist(allowed_hosts)
    if any(ip in network for network in networks):
        return True
    if host is None or ip.is_loopback:
        return False
    try:
        return _ascii_host(host.lower().rstrip(".")) in names
    except UnsafeUserUrlError:
        return False


def _resolve(host: str) -> Iterable[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve ``host`` to every A/AAAA record returned by the system.

    Returning *all* addresses (rather than the first one) is critical:
    a hostile DNS server can return a public IP first followed by a
    private IP, and the underlying HTTP client may fail over to the
    private one on connect. We treat the set as unsafe if any element
    is unsafe.
    """

    try:
        results = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:  # noqa: PERF203 — re-raise as our own type
        raise UnresolvableHostError(f"could not resolve hostname {host!r}: {exc}") from exc
    except UnicodeError as exc:
        # The resolver's IDNA codec refuses a name DNS can't carry (an empty
        # or over-long label): an invalid host, not a crash.
        raise UnsafeUserUrlError(f"hostname {host!r} is not a valid DNS name: {exc}") from exc

    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for entry in results:
        sockaddr = entry[4]
        # IPv4 sockaddr: (host, port). IPv6 sockaddr: (host, port, flowinfo, scope_id).
        ip_str = sockaddr[0]
        # Strip IPv6 zone-id ("fe80::1%lo0") before parsing.
        if "%" in ip_str:
            ip_str = ip_str.split("%", 1)[0]
        try:
            addresses.append(ipaddress.ip_address(ip_str))
        except ValueError:
            # An entry we can't parse is itself suspicious; treat as unsafe.
            raise UnsafeUserUrlError(
                f"hostname {host!r} resolved to unparseable address {ip_str!r}"
            ) from None
    return addresses


def _urllib3_host(url: str) -> str | None:
    """Host of ``url`` as urllib3 reads it, or ``None`` if it cannot parse it."""

    try:
        return urllib3.util.parse_url(url).host
    except urllib3.exceptions.LocationParseError:
        return None


def _ascii_host(host: str) -> str:
    """``host`` in urllib3's IDNA (punycode) form, so DNS, ``Host`` and TLS agree with the host dialed.

    Raises:
        UnsafeUserUrlError: If the name has no IDNA form.
    """

    if host.isascii():
        return host
    encoded = _urllib3_host(f"http://{host}/")
    if not encoded or not encoded.isascii():
        raise UnsafeUserUrlError(f"hostname {host!r} is not a valid internationalized domain name")
    return encoded


def reject_ambiguous_url(url: str) -> None:
    """Refuse a URL whose host the HTTP libraries could read differently from ``urlsplit``.

    The SSRF guard checks the host ``urlsplit`` finds, but ``requests`` and
    ``boto`` dial the host urllib3 finds. For ``http://127.0.0.1\\@1.1.1.1``
    ``urlsplit`` reads ``1.1.1.1`` (``127.0.0.1\\`` as userinfo) while urllib3
    ends the authority at the backslash and dials ``127.0.0.1``. ``urlsplit``
    also silently drops tabs and newlines that other parsers keep.

    Raises:
        UnsafeUserUrlError: If the URL contains control characters, a
            backslash or whitespace in its authority, a percent-encoded
            host, or a host urllib3 reads differently.
    """

    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise UnsafeUserUrlError(f"url {url!r} contains control characters")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError as exc:
        raise UnsafeUserUrlError(f"could not parse url {url!r}: {exc}") from exc
    if "\\" in parts.netloc or any(ch.isspace() for ch in parts.netloc):
        raise UnsafeUserUrlError(f"url {url!r} has a backslash or whitespace in its host part")
    if not host:
        return
    # urllib3 decodes percent-escapes in a host and urlsplit keeps them, so the
    # two spellings can differ; a hostname never needs them.
    if "%" in host:
        raise UnsafeUserUrlError(f"url {url!r} percent-encodes its host")
    # Re-parse the host urlsplit found so both sides get urllib3's spelling
    # (IDNA, brackets, case) before they are compared.
    bracketed = f"[{host}]" if ":" in host else host
    expected = _urllib3_host(f"{parts.scheme}://{bracketed}/")
    actual = _urllib3_host(url)
    if expected is None or expected != actual:
        raise UnsafeUserUrlError(f"url {url!r} names its host ambiguously ({host!r} vs {actual!r})")


def _validate_and_pick_ip(
    url: str,
) -> tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address, "urlsplit"]:
    """Run the SSRF guard and return the data needed to dial safely.

    Performs every check :func:`validate_user_base_url` performs, but
    additionally returns ``(hostname, ip, parts)`` where ``ip`` is one
    of the validated addresses (the first record returned by the
    resolver, or the literal itself if the URL already used an IP) and
    ``parts`` is the :func:`urllib.parse.urlsplit` result so callers do
    not have to re-parse the URL.

    Raises :class:`UnsafeUserUrlError` on the same conditions as
    :func:`validate_user_base_url`.
    """

    if not isinstance(url, str) or not url.strip():
        raise UnsafeUserUrlError("url must be a non-empty string")

    reject_ambiguous_url(url)
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise UnsafeUserUrlError(f"could not parse url {url!r}: {exc}") from exc

    scheme = parts.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise UnsafeUserUrlError(
            f"scheme {scheme!r} is not allowed; only http and https are permitted"
        )

    # ``urlsplit`` returns the bracketed form for IPv6 in ``netloc`` but
    # the bare form in ``hostname``. Normalize via lower() because
    # hostnames are case-insensitive and we compare against a lowercase
    # blocklist.
    raw_host = parts.hostname
    if not raw_host:
        raise UnsafeUserUrlError(f"url {url!r} has no hostname")

    return raw_host.lower(), resolve_outbound_addresses(raw_host)[0], parts


def resolve_outbound_addresses(
    raw_host: str, *, allowed_hosts: list[str] | None = None,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Check all addresses of a single host and return them in resolver order.

    Args:
        raw_host: A hostname or IP literal parsed by the caller, without a port.
        allowed_hosts: The connector's own list, or None for the URL policy.

    Raises:
        UnsafeUserUrlError: The name or one of its addresses is unavailable or disallowed.
    """
    if not raw_host:
        raise UnsafeUserUrlError("hostname is required")
    host = raw_host.lower()
    ascii_host = _ascii_host(host)

    # If the host is already an IP literal (with or without IPv6 brackets),
    # check it directly without going to DNS — DNS for an IP literal is a
    # no-op but it's clearer to short-circuit and gives a better message.
    candidate = _strip_ipv6_brackets(host)
    try:
        literal = ipaddress.ip_address(candidate)
    except ValueError:
        literal = None
    # An address the operator listed passes even when the blocklist below
    # spells it (``::1``); names (``localhost``) never do.
    operator_ip = (
        literal is not None and _is_blocked_ip(literal)
        and allowed_by_operator(None, literal, allowed_hosts=allowed_hosts)
    )

    # Check the literal-string blocklist first. urlsplit().hostname strips
    # IPv6 brackets, so we also test the bracketed form for completeness
    # (matches the public-spec note about ``[::]``).
    # A trailing dot names the same host (``localhost.``), so it is dropped first.
    name = host.rstrip(".")
    blocked_name = (
        name in _BLOCKED_HOSTNAMES
        or ascii_host.rstrip(".") in _BLOCKED_HOSTNAMES
        or f"[{name}]" in _BLOCKED_HOSTNAMES
    )
    if blocked_name and not operator_ip:
        raise UnsafeUserUrlError(
            f"hostname {raw_host!r} is not allowed (matches internal-only name)"
        )

    if literal is not None:
        if _is_blocked_ip(literal) and not operator_ip:
            raise UnsafeUserUrlError(
                f"hostname {raw_host!r} resolves to blocked address {literal} "
                f"(loopback/private/link-local/multicast/reserved/CGNAT)"
            )
        return [literal]

    # Hostname (not an IP literal) — resolve and validate every record. The
    # IDNA form is resolved: it is the name the request will carry.
    addresses = list(dict.fromkeys(_resolve(ascii_host)))
    for ip in addresses:
        if _is_blocked_ip(ip) and not allowed_by_operator(ascii_host, ip, allowed_hosts=allowed_hosts):
            raise UnsafeUserUrlError(
                f"hostname {raw_host!r} resolves to blocked address {ip} "
                f"(loopback/private/link-local/multicast/reserved/CGNAT)"
            )
    if not addresses:
        # ``getaddrinfo`` would normally raise instead of returning an
        # empty list, but treat the degenerate case as unsafe too — we
        # have nothing to bind a connection to.
        raise UnsafeUserUrlError(
            f"hostname {raw_host!r} returned no addresses from DNS"
        )
    return addresses


def validate_user_base_url(url: str) -> None:
    """Validate that ``url`` is safe to use as an outbound base URL.

    Resolve the URL's hostname to one or more IPs and reject if any
    resolved IP is private/loopback/link-local/multicast/reserved, or if
    the URL uses a non-http(s) scheme, or if the hostname is one of the
    known dangerous strings (``localhost``, ``0.0.0.0``, ``[::]``). A
    private address the operator opened with ``SAFE_URL_ALLOWED_HOSTS``
    passes (see :func:`allowed_by_operator`).

    Raises :class:`UnsafeUserUrlError` on rejection. Returns ``None`` on
    success.

    This function is the create/update-time check. At dispatch time use
    :func:`pinned_post` instead, which performs the same validation
    *and* pins the outbound connection to the validated IP so a DNS
    rebinder cannot flip the resolution between check and connect.

    Args:
        url: The user-supplied URL to validate. Expected to be an
            absolute URL with an ``http`` or ``https`` scheme.

    Raises:
        UnsafeUserUrlError: If the URL fails to parse, uses a forbidden
            scheme, has an empty/blocklisted hostname, fails DNS
            resolution, or resolves to any IP in a blocked range.
    """

    _validate_and_pick_ip(url)


class _Watchdog:
    """Cuts a fetch's connections once its wall-clock budget is spent.

    Socket timeouts bound each read, not the fetch: a server trickling bytes
    can keep every read inside the timeout for as long as it likes. When the
    timer fires it shuts down every socket the fetch opened, so the blocked
    read returns at once.

    Each socket is tracked through a duplicate of its descriptor, held until
    :meth:`cancel`: shutting the duplicate down ends the connection even
    after TLS has wrapped (and detached) the original, and a held descriptor
    can't be reused by an unrelated connection before the timer fires.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.ends = time.monotonic() + seconds
        self.expired = False
        self._lock = threading.Lock()
        self._done = False
        self._sockets: list[socket.socket] = []
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True

    def start(self) -> None:
        """Start the clock: the timer, and the deadline the body reads check."""
        self.ends = time.monotonic() + self.seconds
        self._timer.start()

    def watch(self, sock: socket.socket) -> None:
        """Track a newly opened connection socket (before TLS wrapping); shut it at once if time is up."""
        try:
            duplicate = sock.dup()
        except Exception:  # noqa: BLE001 — a socket that can't be duplicated is left to its read timeout
            return
        with self._lock:
            if self._done:
                duplicate.close()
                return
            self._sockets.append(duplicate)
            if self.expired:
                _shutdown(duplicate)

    def cancel(self) -> None:
        """Stop the timer and let go of the tracked sockets. Safe to call more than once."""
        self._timer.cancel()
        with self._lock:
            self._done = True
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            sock.close()

    def _expire(self) -> None:
        with self._lock:
            if self._done:
                return
            self.expired = True
            for sock in self._sockets:
                _shutdown(sock)


def _shutdown(sock: socket.socket) -> None:
    """Shut both directions of ``sock``, ignoring a socket that is already gone."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _WatchedConnection:
    """Connection mixin that hands each new socket to the class's :class:`_Watchdog`."""

    _watchdog: _Watchdog

    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()  # type: ignore[misc]
        self._watchdog.watch(sock)
        return sock


def _watch_pools(manager: urllib3.PoolManager, watchdog: _Watchdog) -> None:
    """Make every connection a fresh ``manager`` opens report its socket to ``watchdog``, by subclassing its pools."""
    watched: dict[str, type] = {}
    for scheme, pool_cls in manager.pool_classes_by_scheme.items():
        conn_cls = type(
            f"_Watched{pool_cls.ConnectionCls.__name__}",
            (_WatchedConnection, pool_cls.ConnectionCls),
            {"_watchdog": watchdog},
        )
        watched[scheme] = type(f"_Watched{pool_cls.__name__}", (pool_cls,), {"ConnectionCls": conn_cls})
    manager.pool_classes_by_scheme = watched


class _CheckedConnection:
    """Connection mixin that resolves and checks its host each time it opens a socket, and dials what passed.

    Only the address dialled changes: ``host`` stays the name, so the ``Host``
    header, SNI and the certificate check are the ones urllib3 would use.
    """

    def _new_conn(self) -> socket.socket:
        """Open the socket to the first checked address that answers, in resolver order.

        Raises:
            UnsafeUserUrlError: The host, or an address it resolves to, is not allowed.
            urllib3.exceptions.HTTPError: The lookup or the connection failed, as urllib3 reports it.
        """
        try:
            addresses = resolve_outbound_addresses(self._dns_host)
        except UnresolvableHostError as exc:
            # A failed lookup is a network error like any other: the SDK may retry it.
            reason = exc.__cause__ if isinstance(exc.__cause__, socket.gaierror) else socket.gaierror(str(exc))
            raise urllib3.exceptions.NameResolutionError(self.host, self, reason) from exc
        failure: OSError | None = None
        for address in addresses:
            try:
                return urllib3.util.connection.create_connection(
                    (str(address), self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except OSError as exc:
                failure = exc
        if isinstance(failure, TimeoutError):
            raise urllib3.exceptions.ConnectTimeoutError(
                self, f"Connection to {self.host} timed out. (connect timeout={self.timeout})"
            ) from failure
        raise urllib3.exceptions.NewConnectionError(
            self, f"Failed to establish a new connection: {failure}"
        ) from failure


def check_connections(manager: urllib3.PoolManager) -> None:
    """Make every connection ``manager`` opens from now on go to an address checked at that moment.

    For an SDK that brings its own urllib3 pools. The host is resolved and
    checked by :func:`resolve_outbound_addresses` for each new connection
    (first request, retry, redirect, another host), so nothing the name
    resolved to earlier is relied on; streaming, timeouts and pooling are
    untouched. The manager must not go through a proxy, which would resolve
    the name itself.

    Args:
        manager: The pool manager, before it has opened a connection. Its
            pool classes are subclassed, so the SDK's own behaviour is kept.
    """
    checked: dict[str, type] = {}
    for scheme, pool_cls in manager.pool_classes_by_scheme.items():
        conn_cls = type(
            f"_Checked{pool_cls.ConnectionCls.__name__}", (_CheckedConnection, pool_cls.ConnectionCls), {}
        )
        checked[scheme] = type(f"_Checked{pool_cls.__name__}", (pool_cls,), {"ConnectionCls": conn_cls})
    manager.pool_classes_by_scheme = checked


class _WatchedAdapter(HTTPAdapter):
    """Adapter whose connections, direct or through a proxy, are watched by a :class:`_Watchdog` (if given)."""

    def __init__(self, *args: Any, watchdog: _Watchdog | None = None, **kwargs: Any) -> None:
        self._watchdog = watchdog
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        if self._watchdog is not None:
            _watch_pools(self.poolmanager, self._watchdog)

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> urllib3.PoolManager:
        fresh = proxy not in self.proxy_manager
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        if fresh and self._watchdog is not None:
            _watch_pools(manager, self._watchdog)
        return manager


class _PinnedHostAdapter(_WatchedAdapter):
    """HTTPS adapter that performs SNI and cert verification against a
    fixed hostname even when the URL connects to an IP literal.

    Used by :func:`pinned_post` so that resolving the user-supplied
    hostname once and dialing the resolved IP doesn't break TLS.
    Without this, ``urllib3`` would default ``server_hostname`` /
    ``assert_hostname`` to the connect host (the IP) and either send the
    wrong SNI or fail cert verification — the cert is for the original
    hostname, not the IP literal.
    """

    def __init__(self, server_hostname: str, *args: Any, **kwargs: Any) -> None:
        self._server_hostname = server_hostname
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        kwargs["server_hostname"] = self._server_hostname
        kwargs["assert_hostname"] = self._server_hostname
        super().init_poolmanager(*args, **kwargs)


def _ip_to_url_host(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """Return ``ip`` formatted for use in a URL netloc (brackets for v6)."""

    if isinstance(ip, ipaddress.IPv6Address):
        return f"[{ip}]"
    return str(ip)


class _PinnedSession(requests.Session):
    """A session that works out a redirect only when it is to follow it.

    With ``allow_redirects`` off, ``requests`` still reads a 3xx body in full
    to work out ``response.next``, before any byte cap is applied; off here,
    the body is left for the capped read and the caller follows the redirect
    as a new pinned request.
    """

    follow_redirects: bool = False

    def get_redirect_target(self, resp: requests.Response) -> str | None:
        """The redirect target when redirects are followed, else ``None``, so no 3xx body is read here."""
        if not self.follow_redirects:
            return None
        return super().get_redirect_target(resp)


def _pinned_session(
    url: str,
    headers: dict[str, str] | None,
    *,
    url_credentials: bool = True,
    watchdog: _Watchdog | None = None,
    allow_redirects: bool = False,
) -> tuple[requests.Session, str, dict[str, str]]:
    """Run the SSRF guard once and build a session pinned to the chosen IP.

    Single home for the pinning preamble (validate/pick IP, netloc rewrite,
    ``Host`` header, HTTPS adapter mount) shared by :func:`pinned_request`
    and :func:`pinned_fetch_bytes`, so the guard cannot drift between them.

    Args:
        url: The URL to validate and pin.
        headers: Caller headers; ``Host`` is replaced.
        url_credentials: Send the URL's ``user:password@`` as Basic auth;
            off, it is dropped and never sent.
        watchdog: When given, every connection the session opens is
            reported to it, so it can cut them when time is up.
        allow_redirects: Whether the session follows redirects; off, it
            never reads a 3xx body to work one out.

    Returns:
        Tuple of the session (caller must close it), the IP-literal URL,
        and the request headers carrying the original ``Host``.

    Raises:
        UnsafeUserUrlError: If the URL fails the SSRF guard.
    """

    host, ip, parts = _validate_and_pick_ip(url)
    # ``Host``, SNI and the certificate check all take the IDNA form: http.client
    # can't send a non-Latin-1 header, and certificates name the ASCII form.
    host = _ascii_host(host)

    # The dialed URL is rebuilt from the validated IP alone: userinfo is sent
    # as Basic auth (or dropped), never copied, so no user-written authority
    # text reaches the parser that picks the connect host.
    netloc = _ip_to_url_host(ip)
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    pinned_url = urlunsplit(
        (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
    )

    request_headers = dict(headers or {})
    host_header = host if parts.port is None else f"{host}:{parts.port}"
    request_headers["Host"] = host_header

    session = _PinnedSession()
    session.follow_redirects = allow_redirects
    # Off, or an env proxy would re-resolve the hostname and dial from its own
    # vantage point: the validated IP is dropped and the TOCTOU window reopens.
    session.trust_env = False
    # ``trust_env`` also carries the CA bundle, which says nothing about which
    # address is dialled: keep an operator's private CA for internal hosts.
    session.verify = (
        os.environ.get("REQUESTS_CA_BUNDLE")
        or os.environ.get("CURL_CA_BUNDLE")
        or os.environ.get("SSL_CERT_FILE")
        or True
    )
    if url_credentials and parts.username is not None:
        session.auth = (unquote(parts.username), unquote(parts.password or ""))
    if watchdog is not None:
        session.mount("http://", _WatchedAdapter(watchdog=watchdog))
        session.mount("https://", _WatchedAdapter(watchdog=watchdog))
    if parts.scheme == "https":
        session.mount("https://", _PinnedHostAdapter(host, watchdog=watchdog))
    return session, pinned_url, request_headers


def pinned_request(
    method: str,
    url: str,
    *,
    data: Any = None,
    json: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 90.0,
    allow_redirects: bool = False,
    max_bytes: int | None = None,
    total_timeout: float | None = None,
) -> requests.Response:
    """Send an HTTP request with the connection pinned to a validated IP,
    closing the DNS-rebinding TOCTOU window left by the naive
    validate-then-``requests`` pattern.

    With neither ``max_bytes`` nor ``total_timeout`` the body is read by
    ``requests`` as usual. With either, it is streamed: a successful (2xx)
    body over ``max_bytes`` is refused (a declared ``Content-Length`` before
    any body is read), any other status keeps its body cut at ``max_bytes``,
    so its status still reaches the caller; and the request as a whole,
    headers and body, is bounded by ``total_timeout`` the way
    :func:`pinned_fetch_bytes` bounds a fetch. The returned response is then
    already read and closed; ``content``, ``text`` and ``json()`` work as usual.

    Args:
        method: The HTTP method.
        url: Absolute http(s) URL; a ``user:password@`` in it is sent as Basic auth.
        data: Request body, passed to ``requests``.
        json: JSON request body, passed to ``requests``.
        headers: Extra request headers; ``Host`` is always the validated one.
        timeout: Seconds for the connect and for each socket read.
        allow_redirects: Forwarded to ``requests``; off, since only the
            given URL is validated.
        max_bytes: The body ceiling, counted after Content-Encoding is
            undone; ``None`` for no ceiling.
        total_timeout: Seconds the request may take in all; ``None`` for no
            total deadline.

    Returns:
        The response.

    Raises:
        UnsafeUserUrlError: If the URL fails the SSRF guard.
        ResponseTooLargeError: If a 2xx body exceeds ``max_bytes``.
        requests.ReadTimeout: If the request takes longer than ``total_timeout``.
        requests.RequestException: For network-level failures.
    """

    if max_bytes is None and total_timeout is None:
        session, pinned_url, request_headers = _pinned_session(url, headers, allow_redirects=allow_redirects)
        try:
            return session.request(
                method=method.upper(),
                url=pinned_url,
                data=data,
                json=json,
                headers=request_headers,
                timeout=timeout,
                allow_redirects=allow_redirects,
            )
        finally:
            session.close()

    watchdog = _Watchdog(total_timeout) if total_timeout is not None else None
    session, pinned_url, request_headers = _pinned_session(
        url, headers, watchdog=watchdog, allow_redirects=allow_redirects
    )
    try:
        if watchdog is not None:
            watchdog.start()
        response = session.request(
            method=method.upper(),
            url=pinned_url,
            data=data,
            json=json,
            headers=request_headers,
            timeout=timeout,
            allow_redirects=allow_redirects,
            stream=True,
        )
        try:
            # A HEAD answer has no body; its Content-Length is the one a GET would get.
            body = b"" if method.upper() == "HEAD" else _read_body(
                response, max_bytes=max_bytes, truncate=response.status_code >= 300, watchdog=watchdog
            )
        finally:
            response.close()
    except ResponseTooLargeError:
        raise
    except Exception as exc:
        # A cut connection surfaces as whatever the read was doing; report it as the timeout.
        if watchdog is not None and watchdog.expired:
            raise _fetch_timeout(watchdog.seconds) from exc
        raise
    finally:
        if watchdog is not None:
            watchdog.cancel()
        session.close()
    if watchdog is not None and watchdog.expired:
        raise _fetch_timeout(watchdog.seconds)
    # The stream is spent and closed: hand the capped body back as the content.
    response._content = body
    response._content_consumed = True
    return response


# The least a body read gets in all when ``total_timeout`` is left to default,
# so a large download on a short per-read timeout still has room.
_MIN_TOTAL_TIMEOUT = 30.0
_BODY_CHUNK = 65536


# What a content decoder raises on bad input, as urllib3 itself catches it.
_DECODER_ERRORS: tuple[type[Exception], ...] = (
    *urllib3.response.BaseHTTPResponse.DECODER_ERROR_CLASSES,
    urllib3.exceptions.DecodeError,
)


def _body_chunks(response: requests.Response, chunk_size: int) -> Iterable[bytes]:
    """The decoded body, one piece per socket read, so the caller's deadline is checked between reads.

    ``iter_content`` blocks until a whole ``chunk_size`` arrives, and
    urllib3's own decoding loops on the socket while the decoder yields
    nothing; so the body is read raw with ``read1`` and decoded here, a read
    that decodes to nothing handed back as ``b""``. Decoding is capped at
    ``chunk_size`` per piece, so a small raw read can't inflate past the
    caller's ceiling unchecked. Errors are raised as ``iter_content`` does.

    Args:
        response: A streamed response.
        chunk_size: The most bytes per piece.

    Yields:
        Body bytes, Content-Encoding undone; ``b""`` for a raw read that
        decoded to nothing yet.
    """
    raw = getattr(response, "raw", None)
    if not isinstance(raw, urllib3.response.BaseHTTPResponse):
        # Not a urllib3 stream (a stand-in): it has only iter_content.
        yield from response.iter_content(chunk_size=chunk_size)
        return
    # The decoder urllib3 would pick for this Content-Encoding (stacked ones
    # included), or None when the body is sent as is.
    raw._init_decoder()
    decoder = raw._decoder
    while True:
        try:
            data = raw.read1(chunk_size, decode_content=False)
        except urllib3.exceptions.ProtocolError as exc:
            raise requests.exceptions.ChunkedEncodingError(exc) from exc
        except urllib3.exceptions.ReadTimeoutError as exc:
            raise requests.exceptions.ConnectionError(exc) from exc
        except urllib3.exceptions.SSLError as exc:
            raise requests.exceptions.SSLError(exc) from exc
        if decoder is None:
            if not data:
                return
            yield data
            continue
        if data:
            yield _decode(lambda: decoder.decompress(data, max_length=chunk_size))
        # Drain what the cap held back; at the end of the body, flush too.
        while decoder.has_unconsumed_tail:
            piece = _decode(lambda: decoder.decompress(b"", max_length=chunk_size))
            if not piece:
                break
            yield piece
        if not data:
            tail = _decode(decoder.flush)
            if tail:
                yield tail
            return


def _decode(step: Callable[[], bytes]) -> bytes:
    """Run one decoder step, raising a bad body as ``requests`` does (``ContentDecodingError``)."""
    try:
        return step()
    except _DECODER_ERRORS as exc:
        raise requests.exceptions.ContentDecodingError(exc) from exc


def pinned_fetch_bytes(
    url: str,
    *,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
    allow_redirects: bool = False,
    truncate: bool = False,
    total_timeout: float | None = None,
) -> tuple[bytes, requests.Response]:
    """GET ``url`` with SSRF pinning, streaming at most ``max_bytes`` of body.

    The size limit is enforced twice: a declared ``Content-Length`` above
    the ceiling is rejected before any body is read, and the streamed
    read itself stops the moment the ceiling is crossed — a server that
    lies about (or omits) ``Content-Length`` cannot bypass the cap. With
    ``truncate`` the read stops at the ceiling and returns the first
    ``max_bytes`` instead of raising (a page watched for changes).

    A ``user:password@`` in the URL is dropped, never sent as Basic auth.

    ``timeout`` bounds the connect and each socket read; the fetch as a
    whole — headers and body — is bounded by ``total_timeout``, so a server
    that trickles header lines or body bytes just inside the read timeout
    can't hold the fetch open forever. A watchdog started before the request
    shuts the connection down when that time is up (see :class:`_Watchdog`).

    Args:
        url: Absolute http(s) URL to GET.
        max_bytes: The body ceiling, counted after Content-Encoding is undone.
        headers: Extra request headers; ``Host`` is always the validated one.
        timeout: Seconds for the connect and for each socket read.
        allow_redirects: Forwarded to ``requests``; off, since only the
            given URL is validated.
        truncate: Return the first ``max_bytes`` of a larger body instead of
            raising.
        total_timeout: Seconds the fetch may take in all; ``None`` for
            twice ``timeout``, at least ``_MIN_TOTAL_TIMEOUT``.

    Returns:
        Tuple of the body bytes (``b""`` for a 3xx or an error status, whose
        body is not read) and the (already-closed) ``Response``, kept for
        its status code and headers.

    Raises:
        UnsafeUserUrlError: If the URL fails the SSRF guard.
        ResponseTooLargeError: If the body exceeds ``max_bytes``.
        requests.ReadTimeout: If the fetch takes longer than ``total_timeout``.
        requests.RequestException: For network-level failures.
    """

    if total_timeout is None:
        total_timeout = max(2 * timeout, _MIN_TOTAL_TIMEOUT)
    watchdog = _Watchdog(total_timeout)
    # A fetched page or image is public: credentials in its address are never
    # sent, here or on a redirect hop (no session auth to carry over).
    session, pinned_url, request_headers = _pinned_session(
        url, headers, url_credentials=False, watchdog=watchdog, allow_redirects=allow_redirects
    )
    try:
        watchdog.start()
        result = _read_pinned(
            session,
            pinned_url,
            request_headers,
            max_bytes=max_bytes,
            timeout=timeout,
            allow_redirects=allow_redirects,
            truncate=truncate,
            watchdog=watchdog,
        )
    except ResponseTooLargeError:
        raise
    except Exception as exc:
        # A cut connection surfaces as whatever the read was doing (a
        # disconnect, a protocol or TLS error); report it as the timeout.
        if watchdog.expired:
            raise _fetch_timeout(total_timeout) from exc
        raise
    finally:
        watchdog.cancel()
        session.close()
    # A cut connection can also end cleanly (an EOF mid-headers or in a body
    # with no length): what was read then is not the whole response.
    if watchdog.expired:
        raise _fetch_timeout(total_timeout)
    return result


def _fetch_timeout(total_timeout: float) -> requests.exceptions.ReadTimeout:
    """The error a fetch that ran past ``total_timeout`` raises."""
    return requests.exceptions.ReadTimeout(f"the fetch took longer than {total_timeout:g}s")


def _read_pinned(
    session: requests.Session,
    pinned_url: str,
    request_headers: dict[str, str],
    *,
    max_bytes: int,
    timeout: float,
    allow_redirects: bool,
    truncate: bool,
    watchdog: _Watchdog,
) -> tuple[bytes, requests.Response]:
    """Send the pinned GET and read at most ``max_bytes`` of its body: the body half of :func:`pinned_fetch_bytes`."""
    response = session.request(
        method="GET",
        url=pinned_url,
        headers=request_headers,
        timeout=timeout,
        allow_redirects=allow_redirects,
        stream=True,
    )
    try:
        # A redirect's or an error response's body is never used (callers
        # follow the Location or raise_for_status) — skip the transfer, so a
        # large one neither fails the fetch nor is held in memory.
        if response.status_code >= 300:
            return b"", response
        return _read_body(response, max_bytes=max_bytes, truncate=truncate, watchdog=watchdog), response
    finally:
        response.close()


def _read_body(
    response: requests.Response,
    *,
    max_bytes: int | None,
    truncate: bool,
    watchdog: _Watchdog | None,
) -> bytes:
    """Read a streamed body, at most ``max_bytes`` of it, before the watchdog's deadline.

    Args:
        response: A streamed response; the caller closes it.
        max_bytes: The body ceiling, counted after Content-Encoding is undone;
            ``None`` for no ceiling.
        truncate: Return the first ``max_bytes`` of a larger body instead of raising.
        watchdog: The request's deadline, checked between reads; ``None`` for none.

    Returns:
        The body bytes, Content-Encoding undone.

    Raises:
        ResponseTooLargeError: If the body, or its declared ``Content-Length``,
            exceeds ``max_bytes`` and ``truncate`` is off.
        requests.ReadTimeout: If the watchdog's deadline passes mid-body.
    """
    declared = response.headers.get("Content-Length")
    # The declared length counts the bytes on the wire; the cap counts them
    # decoded. They match only for a body sent as is; an encoded one is
    # held to the cap by the read below.
    encoding = response.headers.get("Content-Encoding", "").strip().lower()
    if (
        max_bytes is not None
        and not truncate
        and encoding in ("", "identity")
        and declared
        and declared.isdigit()
        and int(declared) > max_bytes
    ):
        raise ResponseTooLargeError(
            f"response declares {declared} bytes, over the "
            f"{max_bytes}-byte limit"
        )
    chunks: list[bytes] = []
    received = 0
    for chunk in _body_chunks(response, _BODY_CHUNK):
        if watchdog is not None and time.monotonic() > watchdog.ends:
            raise _fetch_timeout(watchdog.seconds)
        received += len(chunk)
        # Truncating, stop once the cap is reached rather than reading one piece past
        # it, so a server that stalls right at the cap can't hold the fetch open.
        if truncate and max_bytes is not None and received >= max_bytes:
            chunks.append(chunk[: max_bytes - (received - len(chunk))])
            break
        if max_bytes is not None and received > max_bytes:
            raise ResponseTooLargeError(
                f"response body exceeds the {max_bytes}-byte limit"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def pinned_post(
    url: str,
    *,
    json: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
    allow_redirects: bool = False,
) -> requests.Response:
    """POST to ``url`` with the outbound connection pinned to a single
    validated IP, closing the DNS-rebinding TOCTOU window left by the
    naive validate-then-``requests.post`` pattern.

    The URL's hostname is resolved exactly once. Every returned address
    must pass the same SSRF guard as :func:`validate_user_base_url`. The
    outbound request is issued against the chosen IP literal (so
    ``urllib3`` cannot ask the resolver again and receive a different
    answer); the original hostname is preserved in the ``Host`` header
    and, for HTTPS, via :class:`_PinnedHostAdapter` for SNI and cert
    verification.

    Args:
        url: Absolute http(s) URL to POST to.
        json: JSON-serializable payload — passed through to ``requests``.
        headers: Caller-supplied headers. Any caller-supplied ``Host``
            entry is overwritten so the in-flight request matches what
            was validated.
        timeout: Per-request timeout (seconds).
        allow_redirects: Forwarded to ``requests``. Defaults to
            ``False`` because the SSRF guard only inspects the supplied
            URL — following redirects would let a hostile upstream
            bounce the request to an internal address.

    Raises:
        UnsafeUserUrlError: If the URL fails the SSRF guard.
        requests.RequestException: For network-level failures.
    """

    return pinned_request(
        "POST",
        url,
        json=json,
        headers=headers,
        timeout=timeout,
        allow_redirects=allow_redirects,
    )


class _PinnedHTTPSTransport(httpx.HTTPTransport):
    """``httpx`` transport pinned to a single validated IP literal.

    Closes the DNS-rebinding TOCTOU window that
    :func:`validate_user_base_url` cannot close on its own. The OpenAI
    Python SDK (and any other SDK that uses ``httpx``) re-resolves the
    hostname inside ``socket.getaddrinfo`` at request time, so a
    hostile DNS server can return a public IP at validation time and a
    private IP at request time. This transport rewrites every outgoing
    request's URL host to the validated IP literal so ``httpcore``
    dials that IP without a fresh lookup.

    The original hostname is preserved in two places:

    1. ``Host`` header — ``httpx.Request._prepare`` set it from the URL
       netloc *before* this transport runs, so it carries the hostname
       not the IP literal. We deliberately do not touch headers here.
    2. TLS SNI / cert verification — set via the
       ``request.extensions["sni_hostname"]`` extension which
       ``httpcore`` feeds into ``start_tls``'s ``server_hostname``
       parameter. Without this, ``urllib3``-equivalent code would use
       the IP literal as SNI and cert verification would fail (the
       cert is for the original hostname, not the IP). It must be a
       ``str``: ``httpcore`` passes it through to
       ``ssl.SSLContext.wrap_socket``, and the ``truststore`` backend
       httpx2 uses on macOS encodes it rather than accepting bytes.
    """

    def __init__(
        self,
        validated_host: str,
        validated_ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
        **kwargs: Any,
    ) -> None:
        # http2=False (the httpx default) — defense in depth against
        # HTTP/2 connection coalescing (RFC 7540 §9.1.1), where a
        # client may reuse a TCP connection for any host whose cert
        # covers it. Per-IP pinning never shares connections across
        # hosts, but explicit is safer than relying on the default.
        kwargs.setdefault("http2", False)
        super().__init__(**kwargs)
        self._host = _ascii_host(validated_host.lower())
        self._ip_netloc = _ip_to_url_host(validated_ip)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # Defense in depth: refuse if the request URL's host doesn't
        # match what we validated. Catches any future SDK regression
        # that rewrites the URL between Request construction and dial,
        # and any rare case where the SDK reuses our pinned client for
        # a different host (which it shouldn't, but assert it anyway).
        # Compare on ``raw_host`` (ASCII IDNA) rather than ``host``, which
        # httpx decodes back to Unicode for punycode labels.
        request_host = request.url.raw_host.decode("ascii")
        if request_host != self._host:
            raise UnsafeUserUrlError(
                f"pinned transport bound to {self._host!r}, refused "
                f"request for {request_host!r}"
            )
        # SNI/server_hostname for TLS verification. httpcore reads this
        # extension at _sync/connection.py and feeds it into
        # start_tls's server_hostname argument. Set before the URL host
        # is rewritten so cert validation continues to use the original
        # hostname even though TCP dials the IP literal.
        request.extensions = {
            **request.extensions,
            "sni_hostname": self._host,
        }
        request.url = request.url.copy_with(host=self._ip_netloc)
        return super().handle_request(request)


def pinned_httpx_client(
    base_url: str,
    *,
    timeout: float = 600.0,
) -> httpx.Client:
    """Return an :class:`httpx.Client` whose connections are pinned to
    one validated IP, closing the DNS-rebinding TOCTOU window the naive
    ``OpenAI(base_url=...)`` flow leaves open.

    The hostname in ``base_url`` is resolved exactly once. Every
    returned address must pass :func:`_validate_and_pick_ip`'s SSRF
    guard (loopback, RFC 1918, link-local, multicast, reserved, CGNAT,
    cloud metadata names). The chosen IP becomes the URL host on every
    outgoing request so ``httpcore`` cannot ask the resolver again.

    Pass via ``OpenAI(http_client=pinned_httpx_client(base_url))`` (or
    any other SDK that accepts an ``httpx.Client``) to make BYOM
    dispatch immune to DNS-rebinding TOCTOU.

    Args:
        base_url: User-supplied http(s) URL. Validated through the same
            SSRF guard as :func:`validate_user_base_url`.
        timeout: Per-request timeout (seconds). Defaults to 600 to
            match the OpenAI SDK's default; callers should override
            for non-LLM workloads.

    Raises:
        UnsafeUserUrlError: If ``base_url`` fails the SSRF guard.
    """

    host, ip, _parts = _validate_and_pick_ip(base_url)
    transport = _PinnedHTTPSTransport(host, ip)
    # follow_redirects=False — the SSRF guard only inspects the
    # supplied URL; following 3xx would let a hostile upstream bounce
    # the in-network request to an internal address (cloud metadata,
    # RFC1918, loopback) carrying whatever credentials the SDK adds.
    return httpx.Client(
        transport=transport,
        timeout=timeout,
        follow_redirects=False,
    )


class _GuardedAsyncTransport(httpx.AsyncBaseTransport):
    """Async ``httpx`` transport that runs the SSRF guard on every host it is sent to.

    Unlike :class:`_PinnedHTTPSTransport` it is not bound to one host: SDKs
    such as MCP's send OAuth discovery and token requests to hosts the remote
    server names, so each new host is validated (every DNS answer) on first
    use and pinned to the chosen IP for the transport's lifetime. The dial
    goes to that IP literal; the ``Host`` header and TLS SNI keep the
    hostname. The caller's request is not mutated, so redirect and
    relative-URL handling above the transport still see the hostname.

    Each hostname gets its own connection pool: pooled connections are
    matched on the dialed IP, so hostnames sharing an IP would otherwise
    reuse a TLS connection whose certificate was checked for only one of them.
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("http2", False)
        self._transport_kwargs = kwargs
        self._hosts: dict[str, tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, httpx.AsyncHTTPTransport]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        entry = self._hosts.get(host)
        if entry is None:
            _host, ip, _parts = await anyio.to_thread.run_sync(_validate_and_pick_ip, str(request.url))
            entry = self._hosts.setdefault(host, (ip, httpx.AsyncHTTPTransport(**self._transport_kwargs)))
        ip, transport = entry
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=_ip_to_url_host(ip)),
            headers=request.headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return await transport.handle_async_request(pinned)

    async def aclose(self) -> None:
        for _ip, transport in self._hosts.values():
            await transport.aclose()


def guarded_async_client(
    *,
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | float | None = 30.0,
    auth: httpx.Auth | None = None,
) -> httpx.AsyncClient:
    """Return an :class:`httpx.AsyncClient` that SSRF-checks and pins every host it dials.

    For async SDKs that take a client factory and may send requests beyond
    the URL validated up front (MCP transports and their OAuth flows).
    Redirects are not followed; env proxies are not used, since passing a
    transport turns them off in ``httpx``.

    Args:
        headers: Default headers for every request.
        timeout: Client timeout.
        auth: Optional ``httpx`` auth flow; its own requests go through the
            same guarded transport.
    """

    return httpx.AsyncClient(
        transport=_GuardedAsyncTransport(),
        headers=headers,
        timeout=timeout,
        auth=auth,
        follow_redirects=False,
    )
