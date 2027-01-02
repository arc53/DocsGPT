"""Unit tests for ``docsgpt.security.safe_url``.

These tests must run offline, so every "valid public host" case mocks
``socket.getaddrinfo`` to return a known public IP. Cases that test
IP-literal validation do not need DNS at all and rely on the
short-circuit path inside ``validate_user_base_url``.
"""

from __future__ import annotations

import socket
from unittest import mock

import pytest
import requests

from docsgpt.security.safe_url import (
    ResponseTooLargeError,
    UnresolvableHostError,
    UnsafeUserUrlError,
    _GuardedAsyncTransport,
    _PinnedHTTPSTransport,
    _pinned_session,
    guarded_async_client,
    pinned_fetch_bytes,
    pinned_request,
    reject_ambiguous_url,
    pinned_httpx_client,
    pinned_post,
    validate_user_base_url,
)


def _addrinfo(*ips: str) -> list[tuple]:
    """Build a fake ``socket.getaddrinfo`` return value for ``ips``."""

    out: list[tuple] = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        port_tuple = (ip, 0, 0, 0) if family == socket.AF_INET6 else (ip, 0)
        out.append((family, socket.SOCK_STREAM, 0, "", port_tuple))
    return out


# Valid URLs (DNS mocked to a known-public IP)


@pytest.mark.unit
def test_allows_openai_api():
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")):
        assert validate_user_base_url("https://api.openai.com/v1") is None


@pytest.mark.unit
def test_allows_mistral_api():
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("172.67.144.116")):
        assert validate_user_base_url("https://api.mistral.ai/v1") is None


@pytest.mark.unit
def test_allows_http_with_port():
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        assert validate_user_base_url("http://example.com:8080/v1") is None


# Scheme rejection


@pytest.mark.unit
def test_rejects_file_scheme():
    with pytest.raises(UnsafeUserUrlError, match="scheme"):
        validate_user_base_url("file:///etc/passwd")


@pytest.mark.unit
def test_rejects_gopher_scheme():
    with pytest.raises(UnsafeUserUrlError, match="scheme"):
        validate_user_base_url("gopher://example.com")


@pytest.mark.unit
def test_rejects_ftp_scheme():
    with pytest.raises(UnsafeUserUrlError, match="scheme"):
        validate_user_base_url("ftp://example.com")


# Hostname-string blocklist


@pytest.mark.unit
def test_rejects_localhost_hostname():
    with pytest.raises(UnsafeUserUrlError, match="not allowed"):
        validate_user_base_url("https://localhost/v1")


@pytest.mark.unit
def test_rejects_localhost_localdomain():
    with pytest.raises(UnsafeUserUrlError, match="not allowed"):
        validate_user_base_url("https://localhost.localdomain/v1")


@pytest.mark.unit
def test_rejects_localhost_uppercase():
    # Hostname check must be case-insensitive.
    with pytest.raises(UnsafeUserUrlError, match="not allowed"):
        validate_user_base_url("https://LocalHost/v1")


@pytest.mark.unit
def test_rejects_ip6_localhost_alias():
    with pytest.raises(UnsafeUserUrlError, match="not allowed"):
        validate_user_base_url("https://ip6-localhost/v1")


@pytest.mark.unit
def test_rejects_gcp_metadata_hostname():
    with pytest.raises(UnsafeUserUrlError, match="not allowed"):
        validate_user_base_url("https://metadata.google.internal/computeMetadata/v1/")


# IP-literal rejection (no DNS hit needed; covered by short-circuit)


@pytest.mark.unit
def test_rejects_loopback_ipv4_literal():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://127.0.0.1/v1")


@pytest.mark.unit
def test_rejects_loopback_ipv6_literal():
    with pytest.raises(UnsafeUserUrlError, match="not allowed|blocked"):
        validate_user_base_url("https://[::1]/v1")


@pytest.mark.unit
def test_rejects_private_10_8():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://10.0.0.5/v1")


@pytest.mark.unit
def test_rejects_private_172_16_low_boundary():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://172.16.0.5/v1")


@pytest.mark.unit
def test_rejects_private_172_16_high_boundary():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://172.31.0.5/v1")


@pytest.mark.unit
def test_rejects_private_192_168():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://192.168.1.1/v1")


@pytest.mark.unit
def test_rejects_aws_metadata_link_local():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://169.254.169.254/latest/meta-data/")


@pytest.mark.unit
def test_rejects_unique_local_ipv6():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://[fc00::1]/v1")


@pytest.mark.unit
def test_rejects_link_local_ipv6():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://[fe80::1]/v1")


@pytest.mark.unit
def test_rejects_multicast_ipv4():
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://224.0.0.1/v1")


@pytest.mark.unit
def test_rejects_unspecified_zero_address():
    # 0.0.0.0 is in the literal hostname blocklist AND also caught as
    # unspecified; either error message is acceptable.
    with pytest.raises(UnsafeUserUrlError, match="not allowed|blocked"):
        validate_user_base_url("https://0.0.0.0/v1")


@pytest.mark.unit
def test_rejects_carrier_grade_nat():
    # 100.64.0.0/10 is NOT covered by ``ipaddress.is_private``.
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("https://100.64.0.1/v1")


@pytest.mark.unit
@pytest.mark.parametrize(
    "address",
    [
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:169.254.0.1",
        "::ffff:100.64.0.1",
    ],
)
def test_rejects_ipv4_mapped_ipv6_literal(address):
    # ``::ffff:a.b.c.d`` reaches the IPv4 host on a dual-stack socket, so it
    # is judged by the IPv4 address it carries.
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url(f"https://[{address}]/v1")


@pytest.mark.unit
def test_rejects_hostname_resolving_to_ipv4_mapped_cgnat():
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("::ffff:100.64.0.1")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url("https://mapped.example.com/v1")


# Parse / structural failures


@pytest.mark.unit
def test_rejects_garbage_string():
    with pytest.raises(UnsafeUserUrlError):
        validate_user_base_url("not a url")


@pytest.mark.unit
def test_rejects_empty_string():
    with pytest.raises(UnsafeUserUrlError, match="non-empty"):
        validate_user_base_url("")


@pytest.mark.unit
def test_rejects_whitespace_only_string():
    with pytest.raises(UnsafeUserUrlError, match="non-empty"):
        validate_user_base_url("   ")


@pytest.mark.unit
def test_rejects_url_without_hostname():
    with pytest.raises(UnsafeUserUrlError):
        validate_user_base_url("https:///v1")


# DNS-mocking tests for hostnames (rebinding-style scenarios)


@pytest.mark.unit
def test_rejects_hostname_resolving_only_to_private():
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.0.0.5")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url("https://internal.example.com/v1")


@pytest.mark.unit
def test_rejects_hostname_with_mixed_public_and_private():
    # Public IP first, private second — must still reject because ANY
    # blocked address in the answer set is enough.
    with mock.patch(
        "socket.getaddrinfo",
        return_value=_addrinfo("93.184.216.34", "10.0.0.5"),
    ):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url("https://rebinding.example.com/v1")


@pytest.mark.unit
def test_rejects_hostname_when_dns_fails():
    with mock.patch(
        "socket.getaddrinfo",
        side_effect=socket.gaierror("nodename nor servname provided"),
    ):
        with pytest.raises(UnsafeUserUrlError, match="could not resolve") as raised:
            validate_user_base_url("https://nonexistent.invalid/v1")
    # Told apart from a refusal: the lookup failed, the address was not found unsafe.
    assert isinstance(raised.value, UnresolvableHostError)


@pytest.mark.unit
def test_rejects_hostname_resolving_to_metadata_ip_via_dns():
    # Even if a hostname looks innocent, if DNS hands us 169.254.169.254
    # we must refuse — defense-in-depth at dispatch time.
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("169.254.169.254")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url("https://innocent.example.com/v1")


@pytest.mark.unit
def test_rejects_hostname_resolving_to_ipv6_loopback_via_dns():
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("::1")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url("https://aaaa-only.example.com/v1")


# pinned_post — single-resolve, IP-pinned outbound HTTP


class _StubResponse:
    """Drop-in for a ``requests.Response`` that ``Session.send`` returns."""

    def __init__(self, status_code: int = 200) -> None:
        self.status_code = status_code
        self.text = ""
        self.headers = {"Content-Type": "application/json"}


def _capture_send(monkeypatch):
    """Replace ``requests.Session.send`` with a capturing stub.

    Returns a dict that fills with ``prepared`` (the
    ``PreparedRequest``) and ``send_kwargs`` once a request is issued,
    plus ``adapters`` so callers can inspect what was mounted on the
    session.
    """
    captured: dict = {}

    def _send(self, prepared, **kwargs):
        captured["prepared"] = prepared
        captured["send_kwargs"] = kwargs
        captured["adapters"] = dict(self.adapters)
        return _StubResponse()

    monkeypatch.setattr(requests.Session, "send", _send)
    return captured


@pytest.mark.unit
def test_pinned_post_rewrites_host_to_resolved_ipv4(monkeypatch):
    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")):
        pinned_post(
            "https://api.openai.com/v1/chat/completions",
            json={"hi": True},
            headers={"Authorization": "Bearer sk-x"},
            timeout=5,
            allow_redirects=False,
        )

    prepared = captured["prepared"]
    assert prepared.url == "https://104.18.6.192/v1/chat/completions"
    # Host header carries the original hostname so vhost-routing and
    # SNI/cert verification target the right server.
    assert prepared.headers["Host"] == "api.openai.com"
    # Caller-supplied headers are preserved.
    assert prepared.headers["Authorization"] == "Bearer sk-x"
    # The body was sent as JSON.
    assert prepared.body == b'{"hi": true}'


@pytest.mark.unit
def test_pinned_post_brackets_ipv6_in_url(monkeypatch):
    captured = _capture_send(monkeypatch)
    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("2606:4700::6810:1234")
    ):
        pinned_post(
            "https://example.com/v1/x",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )
    assert (
        captured["prepared"].url == "https://[2606:4700::6810:1234]/v1/x"
    )
    assert captured["prepared"].headers["Host"] == "example.com"


@pytest.mark.unit
def test_pinned_post_preserves_explicit_port(monkeypatch):
    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        pinned_post(
            "https://api.example.com:8443/v1/test",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )
    assert captured["prepared"].url == "https://93.184.216.34:8443/v1/test"
    # Host header keeps the original :port — proxies and vhost routers
    # rely on this, and SNI conventionally carries the bare hostname.
    assert captured["prepared"].headers["Host"] == "api.example.com:8443"


@pytest.mark.unit
def test_pinned_post_preserves_url_userinfo(monkeypatch):
    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        pinned_post(
            "https://user:pass@api.example.com:8443/v1/test",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )
    prepared = captured["prepared"]
    # Credentials travel as a header, never as raw userinfo in the dialed URL.
    assert prepared.url == "https://93.184.216.34:8443/v1/test"
    assert prepared.headers["Host"] == "api.example.com:8443"
    assert prepared.headers["Authorization"] == "Basic dXNlcjpwYXNz"


@pytest.mark.unit
def test_pinned_post_decodes_percent_encoded_userinfo(monkeypatch):
    import base64

    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        pinned_post("https://us%40er:p%3Ass@api.example.com/v1", json={}, timeout=5)
    prepared = captured["prepared"]
    assert prepared.url == "https://93.184.216.34/v1"
    assert prepared.headers["Authorization"] == "Basic " + base64.b64encode(b"us@er:p:ss").decode()


@pytest.mark.unit
def test_pinned_post_handles_ip_literal_url_without_dns(monkeypatch):
    """If the URL already has an IP literal, no DNS lookup happens."""

    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo") as gai:
        pinned_post(
            "https://93.184.216.34/v1/x",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )
        assert gai.call_count == 0
    assert captured["prepared"].url == "https://93.184.216.34/v1/x"
    assert captured["prepared"].headers["Host"] == "93.184.216.34"


@pytest.mark.unit
def test_pinned_post_resolves_dns_exactly_once(monkeypatch):
    """The whole point of the helper: one resolution, one connection.

    A DNS-rebinding attacker wins by getting a second ``getaddrinfo``
    call after the first one was validated. If this assertion ever
    fails, the SSRF guard has regressed.
    """

    captured = _capture_send(monkeypatch)
    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")
    ) as gai:
        pinned_post(
            "https://api.openai.com/v1/chat/completions",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )
        assert gai.call_count == 1
    assert captured["prepared"].url.startswith("https://104.18.6.192/")


@pytest.mark.unit
def test_pinned_post_mounts_pinned_adapter_for_https(monkeypatch):
    """For HTTPS, a custom adapter must be mounted that overrides
    ``server_hostname`` / ``assert_hostname`` so SNI and cert
    verification target the original hostname even though we connect
    to an IP literal.
    """

    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")):
        pinned_post(
            "https://api.openai.com/v1/x",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )

    https_adapter = captured["adapters"]["https://"]
    # _PinnedHostAdapter is the symbol we expect; also check it carries
    # the original hostname so SNI/cert verification line up.
    assert type(https_adapter).__name__ == "_PinnedHostAdapter"
    assert https_adapter._server_hostname == "api.openai.com"


@pytest.mark.unit
def test_pinned_post_does_not_mount_https_adapter_for_http(monkeypatch):
    """For HTTP, no SNI/cert logic is needed — the default adapter
    should remain in place; only the URL rewrite + Host header matter."""

    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        pinned_post(
            "http://example.com/v1/x",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )
    https_adapter = captured["adapters"]["https://"]
    assert type(https_adapter).__name__ == "HTTPAdapter"


@pytest.mark.unit
def test_pinned_post_raises_for_blocked_dns_result(monkeypatch):
    """A hostname that resolves to a private IP must be rejected
    *before* any HTTP request is dispatched."""

    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.0.0.5")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            pinned_post(
                "https://internal.example.com/v1/x",
                json={},
                headers={},
                timeout=5,
                allow_redirects=False,
            )
    assert "prepared" not in captured


@pytest.mark.unit
def test_pinned_post_raises_for_loopback_ip_literal(monkeypatch):
    captured = _capture_send(monkeypatch)
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        pinned_post(
            "https://127.0.0.1/v1/x",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )
    assert "prepared" not in captured


@pytest.mark.unit
def test_pinned_post_raises_for_disallowed_scheme(monkeypatch):
    captured = _capture_send(monkeypatch)
    with pytest.raises(UnsafeUserUrlError, match="scheme"):
        pinned_post(
            "ftp://example.com/v1/x",
            json={},
            headers={},
            timeout=5,
            allow_redirects=False,
        )
    assert "prepared" not in captured


@pytest.mark.unit
def test_pinned_post_overrides_caller_supplied_host_header(monkeypatch):
    """If the caller passes their own Host header, the helper must
    still set it to the resolved hostname so the in-flight request
    doesn't disagree with what was validated."""

    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")):
        pinned_post(
            "https://api.openai.com/v1/x",
            json={},
            headers={"Host": "evil.example.com"},
            timeout=5,
            allow_redirects=False,
        )
    assert captured["prepared"].headers["Host"] == "api.openai.com"


# pinned_httpx_client — DNS-rebinding-safe httpx transport for SDK use


def _capture_httpx_handle_request(monkeypatch):
    """Patch ``httpx.HTTPTransport.handle_request`` to record the
    request reaching the parent transport, and return a fake response.

    The pinned transport's ``handle_request`` rewrites
    ``request.url.host`` and sets ``sni_hostname`` *before* delegating
    to ``super().handle_request``. Capturing what the parent sees
    gives us the actual values that would feed httpcore's connect
    (and thus what TCP would dial / SNI would advertise) without
    opening a real socket.
    """

    import httpx2

    captured: dict = {}

    def fake_handle(self, request):
        captured["url"] = request.url
        captured["sni"] = request.extensions.get("sni_hostname")
        captured["host_header"] = request.headers.get("host")
        return httpx2.Response(200, content=b"ok")

    monkeypatch.setattr(
        "httpx2.HTTPTransport.handle_request", fake_handle
    )
    return captured


@pytest.mark.unit
def test_pinned_httpx_client_returns_pinned_transport():
    """The factory must wire its transport in unchanged and bind it
    to the validated host and IP."""

    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")
    ):
        client = pinned_httpx_client("https://api.example.com/v1")
    try:
        assert isinstance(client._transport, _PinnedHTTPSTransport)
        assert client._transport._host == "api.example.com"
        assert client._transport._ip_netloc == "104.18.6.192"
    finally:
        client.close()


@pytest.mark.unit
def test_pinned_httpx_client_disables_redirects():
    """SSRF guard only inspects the supplied URL — following 3xx would
    let a hostile upstream bounce the in-network request to an
    internal address."""

    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")
    ):
        client = pinned_httpx_client("https://api.example.com/v1")
    try:
        assert client.follow_redirects is False
    finally:
        client.close()


@pytest.mark.unit
def test_pinned_httpx_transport_rewrites_url_to_validated_ip(monkeypatch):
    """The core invariant: every request reaching httpcore has its URL
    host pointed at the IP literal we validated, so TCP dials that IP
    rather than triggering a fresh DNS resolution."""

    captured = _capture_httpx_handle_request(monkeypatch)

    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")
    ):
        client = pinned_httpx_client("https://api.example.com/v1")
    try:
        client.get("https://api.example.com/v1/test")
    finally:
        client.close()

    assert captured["url"].host == "104.18.6.192"


@pytest.mark.unit
def test_pinned_httpx_transport_sets_sni_for_original_hostname(monkeypatch):
    """TLS SNI / cert verification must use the original hostname; the
    transport sets it via the ``sni_hostname`` extension that
    httpcore forwards to ``start_tls``'s ``server_hostname``.

    The value must be a ``str``, not ascii bytes: httpcore passes it
    straight to ``ssl.SSLContext.wrap_socket``, and the ``truststore``
    backend httpx2 uses for the default system trust store encodes it
    rather than accepting bytes — so bytes fail every real handshake
    while passing any test that stubs the transport out.
    """

    captured = _capture_httpx_handle_request(monkeypatch)

    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")
    ):
        client = pinned_httpx_client("https://api.example.com/v1")
    try:
        client.get("https://api.example.com/v1/test")
    finally:
        client.close()

    assert captured["sni"] == "api.example.com"
    assert isinstance(captured["sni"], str)


@pytest.mark.unit
def test_pinned_httpx_transport_preserves_host_header(monkeypatch):
    """``Host`` is auto-set by ``httpx.Request._prepare`` from the URL
    netloc *before* our transport rewrites the URL host. The header
    must still carry the original hostname."""

    captured = _capture_httpx_handle_request(monkeypatch)

    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")
    ):
        client = pinned_httpx_client("https://api.example.com/v1")
    try:
        client.get("https://api.example.com/v1/test")
    finally:
        client.close()

    assert captured["host_header"] == "api.example.com"


@pytest.mark.unit
def test_pinned_httpx_client_closes_dns_rebinding_window(monkeypatch):
    """The TOCTOU lock-in test: validate against a public IP, then
    have DNS rebind to a private (loopback) IP, then send a request.
    The transport must dial the *first* validated IP — not the
    rebound one — guaranteeing no second DNS lookup interferes."""

    captured = _capture_httpx_handle_request(monkeypatch)

    # First lookup (at validation time) returns a public IP.
    public = _addrinfo("104.18.6.192")
    # Subsequent lookups (which the transport must NEVER trigger)
    # would return loopback if a hostile resolver flipped them.
    private = _addrinfo("127.0.0.1")

    getaddrinfo_calls: list = []

    def fake_getaddrinfo(*args, **kwargs):
        getaddrinfo_calls.append((args, kwargs))
        # First call = validation; everything after = post-rebind.
        return public if len(getaddrinfo_calls) == 1 else private

    monkeypatch.setattr("socket.getaddrinfo", fake_getaddrinfo)

    client = pinned_httpx_client("https://api.attacker.example/v1")
    try:
        client.get("https://api.attacker.example/v1/test")
    finally:
        client.close()

    # Whatever happens below the transport, the URL handed to
    # httpcore must be the IP from the *first* getaddrinfo call.
    assert captured["url"].host == "104.18.6.192", (
        "pinned transport must dial the IP validated at construction, "
        "not whatever DNS returns at request time"
    )


@pytest.mark.unit
def test_pinned_httpx_client_rejects_blocked_dns_result():
    """If the validation lookup itself returns a private IP, the
    factory must refuse to construct a client at all."""

    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("169.254.169.254")
    ):
        with pytest.raises(UnsafeUserUrlError, match="link-local"):
            pinned_httpx_client("https://api.attacker.example/v1")


@pytest.mark.unit
def test_pinned_httpx_client_rejects_loopback_literal():
    """An IP literal in the supplied URL goes through the same guard
    even when DNS isn't called."""

    with pytest.raises(UnsafeUserUrlError):
        pinned_httpx_client("http://127.0.0.1:8080/v1")


@pytest.mark.unit
def test_pinned_httpx_transport_refuses_unexpected_host(monkeypatch):
    """Defense in depth: if the SDK ever rewrites the request URL to a
    different host between Request construction and dial, the
    transport refuses rather than silently dialing the validated IP
    with a different host's credentials."""

    import httpx2

    with mock.patch(
        "socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")
    ):
        client = pinned_httpx_client("https://api.example.com/v1")
    try:
        with pytest.raises(UnsafeUserUrlError, match="refused request"):
            client.get("https://other.example.com/v1/test")
    except httpx2.RequestError:
        # Some httpx versions may wrap the transport error; accept
        # either path so long as the request didn't succeed.
        pass
    finally:
        client.close()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("base_url", "request_url"),
    [
        ("https://xn--bcher-kva.example/v1", "https://xn--bcher-kva.example/v1/models"),
        ("https://bücher.example/v1", "https://bücher.example/v1/models"),
        ("https://bücher.example/v1", "https://xn--bcher-kva.example/v1/models"),
        ("https://xn--bcher-kva.example/v1", "https://bücher.example/v1/models"),
    ],
)
def test_pinned_httpx_client_allows_idn_hosts_with_ascii_sni(
    monkeypatch, base_url, request_url
):
    """Punycode and Unicode IDN endpoints must match the pinned host and
    pass ASCII punycode as ``sni_hostname`` (matching ``Host`` and TLS certs)."""

    captured = _capture_httpx_handle_request(monkeypatch)

    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")):
        client = pinned_httpx_client(base_url)
    try:
        client.get(request_url)
    finally:
        client.close()

    assert captured["url"].host == "104.18.6.192"
    assert captured["sni"] == "xn--bcher-kva.example"
    assert isinstance(captured["sni"], str)
    assert captured["host_header"] == "xn--bcher-kva.example"


# pinned_fetch_bytes: streamed, size-bounded GET


class _StreamStubResponse:
    """Streamed drop-in for ``requests.Response`` (``iter_content``-based)."""

    def __init__(self, body: bytes = b"", status_code: int = 200, headers=None):
        self._body = body
        self.status_code = status_code
        self.headers = headers if headers is not None else {}
        self.closed = False

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        self.closed = True

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code))


def _capture_stream_send(monkeypatch, response: _StreamStubResponse):
    """Replace ``Session.send`` with a stub returning ``response``."""

    captured: dict = {}

    def _send(self, prepared, **kwargs):
        captured["prepared"] = prepared
        captured["send_kwargs"] = kwargs
        return response

    monkeypatch.setattr(requests.Session, "send", _send)
    return captured


@pytest.mark.unit
def test_pinned_fetch_bytes_returns_body_and_response(monkeypatch):
    body = b"<html><body>hello</body></html>"
    stub = _StreamStubResponse(body, headers={"Content-Type": "text/html"})
    captured = _capture_stream_send(monkeypatch, stub)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        content, response = pinned_fetch_bytes(
            "http://example.com/page", max_bytes=1024,
        )
    assert content == body
    assert response.headers["Content-Type"] == "text/html"
    # The request must stream (no full-body buffering by requests) and
    # still carry the pinned-IP URL rewrite + original Host header.
    assert captured["send_kwargs"].get("stream") is True
    assert captured["prepared"].url == "http://93.184.216.34/page"
    assert captured["prepared"].headers["Host"] == "example.com"
    # Response closed before the session is torn down.
    assert stub.closed is True


@pytest.mark.unit
def test_pinned_fetch_bytes_rejects_declared_content_length_over_limit(monkeypatch):
    stub = _StreamStubResponse(
        b"x" * 100, headers={"Content-Length": "100"},
    )
    _capture_stream_send(monkeypatch, stub)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        with pytest.raises(ResponseTooLargeError):
            pinned_fetch_bytes("http://example.com/big", max_bytes=10)
    assert stub.closed is True


@pytest.mark.unit
def test_pinned_fetch_bytes_rejects_oversized_body_without_content_length(monkeypatch):
    # No Content-Length header — the limit must be enforced during the
    # bounded read, not just from the declared size.
    stub = _StreamStubResponse(b"x" * 100)
    _capture_stream_send(monkeypatch, stub)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        with pytest.raises(ResponseTooLargeError):
            pinned_fetch_bytes("http://example.com/big", max_bytes=10)
    assert stub.closed is True


@pytest.mark.unit
def test_pinned_fetch_bytes_body_exactly_at_limit_passes(monkeypatch):
    stub = _StreamStubResponse(b"x" * 10, headers={"Content-Length": "10"})
    _capture_stream_send(monkeypatch, stub)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        content, _ = pinned_fetch_bytes("http://example.com/ok", max_bytes=10)
    assert content == b"x" * 10


@pytest.mark.unit
def test_pinned_fetch_bytes_rejects_unsafe_url():
    with pytest.raises(UnsafeUserUrlError):
        pinned_fetch_bytes("http://127.0.0.1/latest/meta-data", max_bytes=10)


@pytest.mark.unit
def test_pinned_fetch_bytes_skips_body_read_on_error_status(monkeypatch):
    # An error response's body is dead weight — don't spend up to
    # max_bytes of transfer on it, and don't let its size trump the
    # more informative HTTP-status error in the caller.
    stub = _StreamStubResponse(
        b"x" * 100, status_code=404, headers={"Content-Length": "100"},
    )
    _capture_stream_send(monkeypatch, stub)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        content, response = pinned_fetch_bytes(
            "http://example.com/missing", max_bytes=10,
        )
    assert content == b""
    assert response.status_code == 404
    assert stub.closed is True


@pytest.mark.unit
def test_pinned_fetch_bytes_passes_headers(monkeypatch):
    stub = _StreamStubResponse(b"ok")
    captured = _capture_stream_send(monkeypatch, stub)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        pinned_fetch_bytes(
            "http://example.com/", max_bytes=10,
            headers={"User-Agent": "DocsGPT-Agent/1.0"},
        )
    assert captured["prepared"].headers["User-Agent"] == "DocsGPT-Agent/1.0"


@pytest.mark.unit
def test_pinned_fetch_bytes_truncates_instead_of_raising_when_asked(monkeypatch):
    stub = _StreamStubResponse(b"x" * 5000, headers={"Content-Length": "5000"})
    _capture_stream_send(monkeypatch, stub)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        content, _ = pinned_fetch_bytes("http://example.com/big", max_bytes=1500, truncate=True)
        assert content == b"x" * 1500
        with pytest.raises(ResponseTooLargeError):
            pinned_fetch_bytes("http://example.com/big", max_bytes=1500)


@pytest.mark.unit
def test_pinned_fetch_bytes_truncate_still_refuses_private_addresses():
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.0.0.5")):
        with pytest.raises(UnsafeUserUrlError):
            pinned_fetch_bytes("http://intranet.example/", max_bytes=10, truncate=True)


@pytest.fixture
def local_server(monkeypatch):
    """A 127.0.0.1 HTTP server (the SSRF guard let through) serving one handler per path."""
    import http.server
    import threading

    from docsgpt.security import safe_url

    monkeypatch.setattr(safe_url, "_is_blocked_ip", lambda ip: False)
    routes: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            routes[self.path](self)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", routes
    finally:
        server.shutdown()
        server.server_close()


def _trickle(handler, pause: float = 0.3, pieces: int = 40) -> None:
    """Send a body one small piece at a time, each well inside the read timeout."""
    import time

    handler.send_response(200)
    handler.send_header("Content-Type", "text/html")
    handler.send_header("Connection", "close")
    handler.end_headers()
    try:
        for _ in range(pieces):
            handler.wfile.write(b"<p>x</p>")
            handler.wfile.flush()
            time.sleep(pause)
    except (BrokenPipeError, ConnectionResetError):
        pass


@pytest.mark.unit
def test_pinned_fetch_bytes_total_timeout_defaults_to_twice_the_timeout(local_server, monkeypatch):
    import time

    from docsgpt.security import safe_url

    monkeypatch.setattr(safe_url, "_MIN_TOTAL_TIMEOUT", 0)
    base, routes = local_server
    routes["/slow"] = _trickle

    started = time.monotonic()
    with pytest.raises(requests.Timeout):
        pinned_fetch_bytes(base + "/slow", max_bytes=1_000_000, timeout=0.5)

    assert time.monotonic() - started < 3


@pytest.mark.unit
def test_pinned_fetch_bytes_reads_chunked_gzip_bodies_from_a_real_socket(local_server):
    import gzip

    base, routes = local_server
    body = b"<html>" + b"hello " * 5000 + b"</html>"
    packed = gzip.compress(body)

    def chunked_gzip(handler):
        handler.send_response(200)
        handler.send_header("Content-Encoding", "gzip")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        for i in range(0, len(packed), 1000):
            piece = packed[i:i + 1000]
            handler.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
        handler.wfile.write(b"0\r\n\r\n")

    routes["/gz"] = chunked_gzip

    content, response = pinned_fetch_bytes(base + "/gz", max_bytes=1_000_000, timeout=5)

    assert content == body
    assert response.status_code == 200
    with pytest.raises(ResponseTooLargeError):
        pinned_fetch_bytes(base + "/gz", max_bytes=1000, timeout=5)
    small, _ = pinned_fetch_bytes(base + "/gz", max_bytes=1000, timeout=5, truncate=True)
    assert small == body[:1000]


def _trickled_headers(handler) -> None:
    """Header lines, each well inside the read timeout; the body never comes."""
    import time

    try:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\n")
        for i in range(40):
            handler.wfile.write(b"X-Pad-%d: a\r\n" % i)
            handler.wfile.flush()
            time.sleep(0.2)
    except (BrokenPipeError, ConnectionResetError):
        pass


def _gzip_of_empty_blocks(handler, pause: float = 0.2, blocks: int = 40) -> None:
    """A gzip body that sends empty stored blocks: bytes keep arriving, none decode."""
    import time

    handler.send_response(200)
    handler.send_header("Content-Encoding", "gzip")
    handler.send_header("Connection", "close")
    handler.end_headers()
    try:
        handler.wfile.write(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff")
        for _ in range(blocks):
            handler.wfile.write(b"\x00\x00\x00\xff\xff")
            handler.wfile.flush()
            time.sleep(pause)
    except (BrokenPipeError, ConnectionResetError):
        pass


@pytest.mark.unit
@pytest.mark.parametrize(
    "serve",
    [_trickle, _trickled_headers, _gzip_of_empty_blocks],
    ids=["a trickling body", "trickled headers", "a compressed body that decodes to nothing"],
)
def test_pinned_fetch_bytes_total_timeout_stops(local_server, serve):
    import time

    base, routes = local_server
    routes["/slow"] = serve

    started = time.monotonic()
    with pytest.raises(requests.Timeout):
        pinned_fetch_bytes(base + "/slow", max_bytes=1000, timeout=1.0, total_timeout=1.0)

    # Each piece arrives within the 1 s read timeout; only the total stops it.
    assert time.monotonic() - started < 3


class _PieceReader:
    """A raw stream handing out one queued piece per read, as a socket does."""

    def __init__(self, pieces: list[bytes]) -> None:
        self._pieces = list(pieces)

    def read1(self, amt: int = -1) -> bytes:
        return self._pieces.pop(0) if self._pieces else b""

    def read(self, amt: int = -1) -> bytes:
        return self.read1(amt)

    @property
    def closed(self) -> bool:
        return not self._pieces

    def close(self) -> None:
        pass


def _raw_response(pieces: list[bytes], encoding: str):
    """A ``requests.Response`` whose ``raw`` is a urllib3 stream over ``pieces``."""
    import urllib3

    raw = urllib3.response.HTTPResponse(
        body=_PieceReader(pieces),
        headers={"Content-Encoding": encoding},
        preload_content=False,
        decode_content=True,
    )
    response = requests.Response()
    response.raw = raw
    response.status_code = 200
    return response


@pytest.mark.unit
def test_body_chunks_hands_back_every_raw_read_even_when_it_decodes_to_nothing():
    import gzip

    from docsgpt.security.safe_url import _body_chunks

    tail = gzip.compress(b"done")[10:]
    pieces = [b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"] + [b"\x00\x00\x00\xff\xff"] * 5 + [tail]

    chunks = list(_body_chunks(_raw_response(pieces, "gzip"), 65536))

    # One piece per raw read, so the caller's deadline check runs on each.
    assert len(chunks) >= len(pieces)
    assert b"".join(chunks) == b"done"


@pytest.mark.unit
def test_body_chunks_inflates_one_raw_read_in_bounded_pieces():
    import gzip

    from docsgpt.security.safe_url import _body_chunks

    bomb = gzip.compress(b"\0" * 5_000_000)

    pieces = iter(_body_chunks(_raw_response([bomb], "gzip"), 4096))
    first = [next(pieces) for _ in range(3)]

    assert all(len(piece) <= 4096 for piece in first)
    assert sum(len(piece) for piece in pieces) + sum(map(len, first)) == 5_000_000


@pytest.mark.unit
@pytest.mark.parametrize("encoding", ["deflate", "deflate, gzip", "gzip, gzip"])
def test_body_chunks_decodes_deflate_and_stacked_encodings(encoding):
    import gzip
    import zlib

    from docsgpt.security.safe_url import _body_chunks

    body = b"<p>hello</p>" * 2000
    packed = body
    for coding in [c.strip() for c in encoding.split(",")]:
        packed = gzip.compress(packed) if coding == "gzip" else zlib.compress(packed)
    pieces = [packed[i:i + 500] for i in range(0, len(packed), 500)]

    assert b"".join(_body_chunks(_raw_response(pieces, encoding), 4096)) == body


@pytest.mark.unit
def test_body_chunks_raises_a_decoding_error_for_a_corrupt_body():
    from docsgpt.security.safe_url import _body_chunks

    with pytest.raises(requests.exceptions.ContentDecodingError):
        list(_body_chunks(_raw_response([b"this is not gzip at all"], "gzip"), 4096))


def _test_hosts_to_loopback(monkeypatch) -> list[str]:
    """Send every ``*.test`` lookup to 127.0.0.1 and record the names looked up."""
    real = socket.getaddrinfo
    asked: list[str] = []

    def fake(host, *args, **kwargs):
        if isinstance(host, str) and host.endswith(".test"):
            asked.append(host)
            host = "127.0.0.1"
        return real(host, *args, **kwargs)

    monkeypatch.setattr("socket.getaddrinfo", fake)
    return asked


@pytest.mark.unit
@pytest.mark.parametrize(("host", "ascii_host"), [
    ("bücher.test", "xn--bcher-kva.test"),
    ("пример.test", "xn--e1afmkfd.test"),
    ("straße.test", "xn--strae-oqa.test"),
])
def test_pinned_fetch_bytes_sends_an_internationalized_host_as_its_ascii_name(
    host, ascii_host, local_server, monkeypatch,
):
    base, routes = local_server
    port = base.rsplit(":", 1)[1]
    asked = _test_hosts_to_loopback(monkeypatch)
    seen: list[str] = []

    def record_host(handler):
        seen.append(handler.headers["Host"])
        handler.send_response(200)
        handler.send_header("Content-Length", "2")
        handler.end_headers()
        handler.wfile.write(b"ok")

    routes["/"] = record_host

    body, _ = pinned_fetch_bytes(f"http://{host}:{port}/", max_bytes=100, timeout=5)

    assert body == b"ok"
    assert seen == [f"{ascii_host}:{port}"]
    # The name resolved is the one sent, not an IDNA 2003 reading of it.
    assert asked == [ascii_host]


@pytest.mark.unit
def test_pinned_session_verifies_tls_against_the_ascii_name(monkeypatch):
    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")):
        pinned_post("https://bücher.example/v1", json={}, timeout=5)

    assert captured["adapters"]["https://"]._server_hostname == "xn--bcher-kva.example"
    assert captured["prepared"].headers["Host"] == "xn--bcher-kva.example"


_CA_VARIABLES = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE")


def _session_for_ca_test():
    """A pinned session for a resolvable public host, without touching DNS."""
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")):
        return _pinned_session("https://api.openai.com/v1", None)[0]


@pytest.mark.unit
@pytest.mark.parametrize("variable", _CA_VARIABLES)
def test_pinned_session_keeps_a_custom_ca_bundle(monkeypatch, tmp_path, variable):
    """A private CA still verifies: it does not change which address is dialled."""
    bundle = tmp_path / "corp-ca.pem"
    bundle.write_text("")
    for name in _CA_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(variable, str(bundle))

    session = _session_for_ca_test()
    try:
        assert session.verify == str(bundle)
    finally:
        session.close()


@pytest.mark.unit
def test_pinned_session_verify_stays_on_without_a_custom_ca(monkeypatch):
    """With no CA in the environment, verification stays on with the shipped bundle."""
    for name in _CA_VARIABLES:
        monkeypatch.delenv(name, raising=False)

    session = _session_for_ca_test()
    try:
        assert session.verify is True
    finally:
        session.close()


@pytest.mark.unit
def test_pinned_session_ignores_environment_proxies(monkeypatch):
    """A proxy would re-resolve the host and discard the validated IP."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("104.18.6.192")):
        session, pinned_url, _headers = _pinned_session("https://api.openai.com/v1", None)
    try:
        assert session.trust_env is False
        assert session.merge_environment_settings(pinned_url, {}, None, None, None)["proxies"] == {}
    finally:
        session.close()


@pytest.mark.unit
def test_pinned_fetch_bytes_dials_the_pinned_ip_not_the_environment_proxy(local_server, monkeypatch):
    base, routes = local_server
    port = base.rsplit(":", 1)[1]
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    _test_hosts_to_loopback(monkeypatch)
    seen: list[str] = []

    def record_host(handler):
        seen.append(handler.headers["Host"])
        handler.send_response(200)
        handler.send_header("Content-Length", "2")
        handler.end_headers()
        handler.wfile.write(b"ok")

    routes["/"] = record_host

    body, response = pinned_fetch_bytes(f"http://pinned.test:{port}/", max_bytes=100, timeout=5)

    assert body == b"ok"
    assert response.status_code == 200
    assert seen == [f"pinned.test:{port}"]


@pytest.mark.unit
@pytest.mark.parametrize("url", [
    "http://" + "a" * 64 + ".com/",
    "http://x..y.com/",
])
def test_a_host_dns_cannot_encode_is_a_validation_error(url):
    with pytest.raises(UnsafeUserUrlError):
        validate_user_base_url(url)


@pytest.mark.unit
def test_pinned_fetch_bytes_never_sends_url_credentials(local_server):
    base, routes = local_server
    port = base.rsplit(":", 1)[1]
    seen: list[tuple[str, str | None]] = []

    def record(handler, status: int = 200, location: str | None = None):
        seen.append((handler.path, handler.headers.get("Authorization")))
        handler.send_response(status)
        if location:
            handler.send_header("Location", location)
        handler.send_header("Content-Length", "2")
        handler.end_headers()
        handler.wfile.write(b"ok")

    routes["/a"] = lambda handler: record(handler, 302, f"http://bob:pw@127.0.0.1:{port}/b")
    routes["/b"] = record

    body, _ = pinned_fetch_bytes(f"http://alice:s3cret@127.0.0.1:{port}/b", max_bytes=100, timeout=5)
    pinned_fetch_bytes(f"http://alice:s3cret@127.0.0.1:{port}/a", max_bytes=100, timeout=5, allow_redirects=True)

    assert body == b"ok"
    assert seen == [("/b", None), ("/a", None), ("/b", None)]


# guarded_async_client: per-request SSRF guard for async SDKs (MCP)


def _capture_async_handle_request(monkeypatch) -> list[dict]:
    """Record what the guarded transport hands to the base async transport."""

    import httpx2

    captured: list[dict] = []

    async def fake_handle(self, request):
        captured.append(
            {
                "url": request.url,
                "sni": request.extensions.get("sni_hostname"),
                "host_header": request.headers.get("host"),
            }
        )
        return httpx2.Response(200, content=b"ok")

    monkeypatch.setattr("httpx2.AsyncHTTPTransport.handle_async_request", fake_handle)
    return captured


def _fake_dns(monkeypatch, table: dict[str, list[list[str]]]) -> dict[str, int]:
    """Serve ``table[host]`` answers in order (last one repeats); return lookup counts."""

    calls: dict[str, int] = {}

    def fake_getaddrinfo(host, *args, **kwargs):
        answers = table[host]
        n = calls.get(host, 0)
        calls[host] = n + 1
        return _addrinfo(*answers[min(n, len(answers) - 1)])

    monkeypatch.setattr("socket.getaddrinfo", fake_getaddrinfo)
    return calls


def _get(client, *urls: str) -> list:
    import asyncio

    async def run():
        async with client:
            return [await client.get(u) for u in urls]

    return asyncio.run(run())


@pytest.mark.unit
def test_guarded_async_client_dials_validated_ip_with_original_host(monkeypatch):
    captured = _capture_async_handle_request(monkeypatch)
    _fake_dns(monkeypatch, {"mcp.example.com": [["104.18.6.192"]]})

    (response,) = _get(guarded_async_client(), "https://mcp.example.com/mcp")

    assert captured[0]["url"].host == "104.18.6.192"
    assert captured[0]["sni"] == "mcp.example.com"
    assert captured[0]["host_header"] == "mcp.example.com"
    # The caller's request is untouched, so redirect and relative-URL handling
    # still see the hostname.
    assert response.request.url.host == "mcp.example.com"


@pytest.mark.unit
def test_guarded_async_client_closes_dns_rebinding_window(monkeypatch):
    captured = _capture_async_handle_request(monkeypatch)
    calls = _fake_dns(monkeypatch, {"mcp.attacker.example": [["104.18.6.192"], ["127.0.0.1"]]})

    _get(guarded_async_client(), "https://mcp.attacker.example/mcp", "https://mcp.attacker.example/mcp")

    assert calls["mcp.attacker.example"] == 1
    assert [c["url"].host for c in captured] == ["104.18.6.192", "104.18.6.192"]


@pytest.mark.unit
def test_guarded_async_client_refuses_private_aaaa_beside_public_a(monkeypatch):
    # A client that prefers IPv6 would dial ::1 even though the A record is public.
    captured = _capture_async_handle_request(monkeypatch)
    _fake_dns(monkeypatch, {"mcp.attacker.example": [["104.18.6.192", "::1"]]})

    with pytest.raises(UnsafeUserUrlError, match="blocked address ::1"):
        _get(guarded_async_client(), "https://mcp.attacker.example/mcp")
    assert captured == []


@pytest.mark.unit
def test_guarded_async_client_checks_every_host_it_is_sent_to(monkeypatch):
    # OAuth discovery sends requests to hosts the MCP server names.
    captured = _capture_async_handle_request(monkeypatch)
    _fake_dns(
        monkeypatch,
        {"mcp.example.com": [["104.18.6.192"]], "auth.example.com": [["104.18.6.193"]]},
    )

    _get(guarded_async_client(), "https://mcp.example.com/mcp", "https://auth.example.com/token")
    assert [c["url"].host for c in captured] == ["104.18.6.192", "104.18.6.193"]

    with pytest.raises(UnsafeUserUrlError):
        _get(guarded_async_client(), "http://169.254.169.254/latest/meta-data")
    with pytest.raises(UnsafeUserUrlError):
        _get(guarded_async_client(), "http://[::ffff:10.0.0.1]/")
    assert len(captured) == 2


@pytest.mark.unit
def test_guarded_async_client_brackets_ipv6(monkeypatch):
    captured = _capture_async_handle_request(monkeypatch)
    _fake_dns(monkeypatch, {"mcp.example.com": [["2606:4700::6812:6c0"]]})

    _get(guarded_async_client(), "https://mcp.example.com:8443/mcp")

    assert captured[0]["url"].host == "2606:4700::6812:6c0"
    assert captured[0]["url"].port == 8443
    assert captured[0]["sni"] == "mcp.example.com"


@pytest.mark.unit
def test_guarded_async_client_follows_no_redirects_and_ignores_env_proxies(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://10.0.0.1:3128")
    client = guarded_async_client(headers={"X-Test": "1"})
    try:
        assert client.follow_redirects is False
        assert client.headers["X-Test"] == "1"
        assert isinstance(client._transport_for_url(client._merge_url("https://a.example/")), _GuardedAsyncTransport)
    finally:
        import asyncio

        asyncio.run(client.aclose())


@pytest.mark.unit
def test_guarded_async_client_keeps_connections_apart_per_hostname(monkeypatch):
    # Pooled connections are matched on the dialed IP; two hostnames behind one
    # IP must not share a TLS connection verified for only one of them.
    import httpx2

    pools: list[tuple[str, int]] = []

    async def fake_handle(self, request):
        pools.append((request.extensions["sni_hostname"], id(self)))
        return httpx2.Response(200)

    monkeypatch.setattr("httpx2.AsyncHTTPTransport.handle_async_request", fake_handle)
    _fake_dns(
        monkeypatch,
        {"mcp.example.com": [["104.18.6.192"]], "auth.example.com": [["104.18.6.192"]]},
    )

    _get(
        guarded_async_client(),
        "https://mcp.example.com/mcp",
        "https://auth.example.com/token",
        "https://mcp.example.com/mcp",
    )

    (mcp_first, auth, mcp_again) = pools
    assert mcp_first[1] != auth[1]
    assert mcp_first[1] == mcp_again[1]


@pytest.mark.unit
def test_guarded_async_client_uses_ascii_sni_for_idn_hosts(monkeypatch):
    """Unicode and punycode spellings of the same IDN share one pinned entry
    and pass ASCII punycode as ``sni_hostname``."""

    captured = _capture_async_handle_request(monkeypatch)
    calls = _fake_dns(monkeypatch, {"xn--bcher-kva.example": [["104.18.6.192"]]})

    _get(
        guarded_async_client(),
        "https://bücher.example/mcp",
        "https://xn--bcher-kva.example/token",
    )

    assert calls["xn--bcher-kva.example"] == 1
    assert [c["url"].host for c in captured] == ["104.18.6.192", "104.18.6.192"]
    assert [c["sni"] for c in captured] == ["xn--bcher-kva.example", "xn--bcher-kva.example"]
    assert [c["host_header"] for c in captured] == ["xn--bcher-kva.example", "xn--bcher-kva.example"]


# Parser-differential URLs (GHSA-gccc-rwf6-qrpp): urlsplit reads the host after
# the backslash, urllib3 (requests, boto) reads the one before it.


@pytest.fixture
def loopback_listener():
    """An HTTP server on 127.0.0.1 that records every request it gets."""
    import http.server
    import threading

    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"internal")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], hits
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.unit
@pytest.mark.parametrize("template", [
    "http://127.0.0.1:{port}\\@1.1.1.1/",
    "http://127.0.0.1:{port}\\\\\\@1.1.1.1/",
    "http://127.0.0.1:{port}\\@1.1.1.1:80/x",
])
def test_pinned_fetchers_refuse_a_backslash_host_split(template, loopback_listener):
    port, hits = loopback_listener
    url = template.format(port=port)

    with pytest.raises(UnsafeUserUrlError):
        pinned_fetch_bytes(url, max_bytes=100, timeout=2)
    with pytest.raises(UnsafeUserUrlError):
        pinned_request("GET", url, timeout=2)
    assert hits == []


@pytest.mark.unit
@pytest.mark.parametrize("url", [
    "http://127.0.0.1\\@1.1.1.1/",
    "http://127.0.0.1:80\\\\@1.1.1.1",
    "http://1.1.1.1\\.example.com/",
    "http://127.0.0.1\t@1.1.1.1/",
    "http://127.0.0.1\n@1.1.1.1/",
    "http://1.1.1.1/\r\nX-Injected: 1",
    "http://exa mple.com/",
])
def test_reject_ambiguous_url_refuses(url):
    with pytest.raises(UnsafeUserUrlError):
        reject_ambiguous_url(url)


@pytest.mark.unit
@pytest.mark.parametrize("url", [
    "https://api.example.com/v1?q=a\\b",
    "https://api.example.com/path\\segment",
    "https://user:p@ss@api.example.com/",
    "https://us%40er:p%3Ass@api.example.com/",
    "https://bücher.example/x",
    "http://[2606:4700::1]:8080/",
    "HTTPS://API.Example.COM/",
    "https://api.example.com/search?q=hello world",
])
def test_reject_ambiguous_url_accepts(url):
    assert reject_ambiguous_url(url) is None


# Percent-encoded hosts are refused outright.


@pytest.mark.unit
@pytest.mark.parametrize("url", [
    "http://127%2e0%2e0%2e1/",
    "http://%31%32%37.0.0.1/",
    "http://localhost%2e/",
    "http://exa%6dple.com/",
])
def test_percent_encoded_host_is_refused(url):
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        with pytest.raises(UnsafeUserUrlError, match="percent-encodes its host"):
            validate_user_base_url(url)


# Operator allowlist (SAFE_URL_ALLOWED_HOSTS)


@pytest.fixture
def allow_hosts(monkeypatch):
    """Set ``SAFE_URL_ALLOWED_HOSTS`` for one test."""
    from docsgpt.core.settings import settings

    def _set(*entries: str) -> None:
        monkeypatch.setattr(settings, "SAFE_URL_ALLOWED_HOSTS", list(entries))

    return _set


@pytest.mark.unit
def test_private_host_stays_blocked_with_an_empty_allowlist(allow_hosts):
    allow_hosts()
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.16.0.5")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url("https://docs.intranet.example/")


@pytest.mark.unit
def test_allowlisted_hostname_passes_for_a_private_address(allow_hosts):
    allow_hosts("Docs.Intranet.Example")
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.16.0.5")):
        assert validate_user_base_url("https://docs.intranet.example/v1") is None


@pytest.mark.unit
def test_pinned_request_dials_the_validated_ip_of_an_allowlisted_host(allow_hosts, monkeypatch):
    allow_hosts("docs.intranet.example")
    captured = _capture_send(monkeypatch)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.16.0.5")):
        pinned_request("GET", "http://docs.intranet.example:8080/api", timeout=5)

    assert captured["prepared"].url == "http://10.16.0.5:8080/api"
    assert captured["prepared"].headers["Host"] == "docs.intranet.example:8080"


@pytest.mark.unit
def test_allowlisted_hostname_is_matched_in_idna_form(allow_hosts):
    allow_hosts("xn--bcher-kva.intranet")
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.16.0.5")):
        assert validate_user_base_url("https://bücher.intranet/") is None


@pytest.mark.unit
@pytest.mark.parametrize("host", ["evil.example.com", "example.com.evil.net", "xexample.com"])
def test_allowlisted_hostname_match_is_exact(allow_hosts, host):
    allow_hosts("example.com")
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.16.0.5")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url(f"https://{host}/")


@pytest.mark.unit
def test_cidr_entry_allows_addresses_inside_it(allow_hosts):
    allow_hosts("10.16.0.0/16")
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.16.200.7")):
        assert validate_user_base_url("https://wiki.corp.example/") is None
    assert validate_user_base_url("http://10.16.3.4:9000/") is None


@pytest.mark.unit
def test_cidr_entry_blocks_addresses_outside_it(allow_hosts):
    allow_hosts("10.16.0.0/16")
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.17.0.1")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url("https://wiki.corp.example/")
    with pytest.raises(UnsafeUserUrlError, match="blocked address"):
        validate_user_base_url("http://192.168.1.1/")


@pytest.mark.unit
def test_every_resolved_address_must_be_public_or_allowed(allow_hosts):
    allow_hosts("10.16.0.0/16")
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("10.16.0.5", "192.168.1.1")):
        with pytest.raises(UnsafeUserUrlError, match="192.168.1.1"):
            validate_user_base_url("https://wiki.corp.example/")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("entries", "url", "resolved"),
    [
        (("169.254.169.254",), "http://169.254.169.254/latest/meta-data/", None),
        (("169.254.0.0/16",), "http://169.254.170.2/v2/credentials", None),
        (("0.0.0.0/0",), "http://169.254.169.254/", None),
        (("fd00:ec2::254",), "http://[fd00:ec2::254]/", None),
        (("fd00::/8",), "http://[fd00:ec2::254]/", None),
        (("fd00::/8",), "http://[fd20:ce::254]/", None),
        (("meta.corp.example", "fd00::/8"), "http://meta.corp.example/", "fd20:ce::254"),
        (("100.100.100.200",), "http://100.100.100.200/", None),
        (("::ffff:169.254.169.254",), "http://[::ffff:169.254.169.254]/", None),
        (("0.0.0.0",), "http://0.0.0.0/", None),
        (("::/0",), "http://[::]/", None),
        (("metadata.google.internal",), "http://metadata.google.internal/", None),
        (("meta.corp.example",), "http://meta.corp.example/", "169.254.169.254"),
        (("meta.corp.example",), "http://meta.corp.example/", "fe80::1"),
    ],
)
def test_metadata_and_unspecified_addresses_are_never_allowlistable(allow_hosts, entries, url, resolved):
    allow_hosts(*entries)
    if resolved is None:
        with pytest.raises(UnsafeUserUrlError):
            validate_user_base_url(url)
        return
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo(resolved)):
        with pytest.raises(UnsafeUserUrlError):
            validate_user_base_url(url)


@pytest.mark.unit
def test_localhost_hostname_entry_does_not_unlock_loopback(allow_hosts):
    allow_hosts("localhost")
    with pytest.raises(UnsafeUserUrlError):
        validate_user_base_url("http://localhost:7091/")


@pytest.mark.unit
def test_hostname_entry_does_not_unlock_a_loopback_address(allow_hosts):
    allow_hosts("docs.intranet.example")
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("127.0.0.1")):
        with pytest.raises(UnsafeUserUrlError, match="blocked address"):
            validate_user_base_url("http://docs.intranet.example/")


@pytest.mark.unit
def test_loopback_passes_only_when_listed_as_an_ip(allow_hosts):
    allow_hosts("127.0.0.1", "::1")
    assert validate_user_base_url("http://127.0.0.1:7091/") is None
    assert validate_user_base_url("http://[::1]:7091/") is None
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("127.0.0.1")):
        assert validate_user_base_url("http://docs.intranet.example/") is None
    with pytest.raises(UnsafeUserUrlError):
        validate_user_base_url("http://127.0.0.2/")
    with pytest.raises(UnsafeUserUrlError):
        validate_user_base_url("http://localhost/")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("url", "resolved"),
    [("http://localhost./", "127.0.0.1"), ("http://metadata.google.internal./", "10.16.0.5")],
)
def test_trailing_dot_blocked_names_stay_blocked_by_name(allow_hosts, url, resolved):
    allow_hosts("127.0.0.0/8", "10.16.0.0/16")
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo(resolved)):
        with pytest.raises(UnsafeUserUrlError, match="internal-only name"):
            validate_user_base_url(url)


@pytest.mark.unit
def test_allowlist_reads_a_comma_list_from_the_environment(monkeypatch):
    from docsgpt.core.settings.server import ServerSettings

    monkeypatch.setenv("SAFE_URL_ALLOWED_HOSTS", "docs.intranet.example, 10.16.0.0/16")
    assert ServerSettings().SAFE_URL_ALLOWED_HOSTS == ["docs.intranet.example", "10.16.0.0/16"]


@pytest.mark.unit
def test_guarded_async_client_honours_the_allowlist(allow_hosts, monkeypatch):
    allow_hosts("mcp.intranet.example")
    captured = _capture_async_handle_request(monkeypatch)
    _fake_dns(monkeypatch, {"mcp.intranet.example": [["10.16.0.9"]]})

    _get(guarded_async_client(), "http://mcp.intranet.example/mcp")

    assert captured[0]["url"].host == "10.16.0.9"
    assert captured[0]["host_header"] == "mcp.intranet.example"


# pinned_request: an opt-in byte cap and total deadline


def _real_stream_response(pieces: list[bytes], status_code: int = 200, headers=None) -> requests.Response:
    """A real streamed ``requests.Response`` whose body arrives one piece per read."""
    import urllib3
    from requests.structures import CaseInsensitiveDict

    headers = dict(headers or {})
    raw = urllib3.response.HTTPResponse(
        body=_PieceReader(pieces),
        headers=headers,
        status=status_code,
        preload_content=False,
        decode_content=True,
    )
    response = requests.Response()
    response.raw = raw
    response.status_code = status_code
    response.headers = CaseInsensitiveDict(headers)
    response.encoding = "utf-8"
    return response


def _send_returning(monkeypatch, response: requests.Response) -> dict:
    """Replace ``Session.send`` with one handing back ``response``; returns what it was sent."""
    captured: dict = {}

    def _send(self, prepared, **kwargs):
        captured["prepared"] = prepared
        captured["send_kwargs"] = kwargs
        response.request = prepared
        return response

    monkeypatch.setattr(requests.Session, "send", _send)
    return captured


@pytest.mark.unit
def test_pinned_request_without_a_cap_is_not_streamed(monkeypatch):
    captured = _send_returning(monkeypatch, _real_stream_response([b"ok"]))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        pinned_request("GET", "http://example.com/", timeout=5)
    assert not captured["send_kwargs"].get("stream")


@pytest.mark.unit
def test_pinned_request_reads_a_body_within_the_cap(monkeypatch):
    body = [b'{"items": ', b"[1, 2, 3]}"]
    response = _real_stream_response(body, headers={"Content-Type": "application/json"})
    captured = _send_returning(monkeypatch, response)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        result = pinned_request("GET", "http://example.com/items", timeout=5, max_bytes=1000, total_timeout=60)
    assert captured["send_kwargs"].get("stream") is True
    assert result.status_code == 200
    assert result.content == b'{"items": [1, 2, 3]}'
    assert result.json() == {"items": [1, 2, 3]}


@pytest.mark.unit
@pytest.mark.parametrize("headers", [{}, {"Content-Length": "4000"}], ids=["no length", "declared length"])
def test_pinned_request_refuses_a_body_over_the_cap_naming_it(monkeypatch, headers):
    response = _real_stream_response([b"x" * 1000] * 4, headers=headers)
    _send_returning(monkeypatch, response)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        with pytest.raises(ResponseTooLargeError, match="2500-byte limit"):
            pinned_request("GET", "http://example.com/big", timeout=5, max_bytes=2500)


@pytest.mark.unit
def test_pinned_request_keeps_an_error_body_cut_at_the_cap(monkeypatch):
    response = _real_stream_response([b'{"error": "bad"}', b"x" * 5000], status_code=422)
    _send_returning(monkeypatch, response)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        small = pinned_request("POST", "http://example.com/items", json={"a": 1}, timeout=5, max_bytes=16)
    assert small.status_code == 422
    assert small.content == b'{"error": "bad"}'
    assert small.json() == {"error": "bad"}


@pytest.mark.unit
def test_pinned_request_still_sends_url_credentials_when_capped(monkeypatch):
    captured = _send_returning(monkeypatch, _real_stream_response([b"ok"]))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        pinned_request("GET", "http://user:secret@example.com/", timeout=5, max_bytes=100, total_timeout=60)
    assert captured["prepared"].headers["Authorization"].startswith("Basic ")


@pytest.mark.unit
def test_pinned_request_total_timeout_stops_a_dripping_body(monkeypatch):
    import itertools
    import types

    from docsgpt.security import safe_url

    # Each look at the clock is ten seconds later; the body never ends in time.
    clock = itertools.count(0, 10)
    monkeypatch.setattr(safe_url, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    _send_returning(monkeypatch, _real_stream_response([b"x"] * 50))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        with pytest.raises(requests.Timeout, match="longer than 30s"):
            pinned_request("GET", "http://example.com/slow", timeout=5, max_bytes=1000, total_timeout=30)


@pytest.mark.unit
def test_pinned_request_head_is_not_refused_for_the_length_it_declares(monkeypatch):
    # A HEAD answer declares the length of the body a GET would get, and sends none.
    _send_returning(monkeypatch, _real_stream_response([], headers={"Content-Length": "9000"}))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        result = pinned_request("HEAD", "http://example.com/big", timeout=5, max_bytes=100, total_timeout=60)
    assert result.status_code == 200
    assert result.content == b""


def _adapter_returning(monkeypatch, response: requests.Response) -> None:
    """Replace ``HTTPAdapter.send`` with one handing back ``response``; ``Session.send`` still runs."""
    from requests.adapters import HTTPAdapter

    def _send(self, prepared, **kwargs):
        response.request = prepared
        response.url = prepared.url
        return response

    monkeypatch.setattr(HTTPAdapter, "send", _send)


def _redirect_with_body(pieces: list[bytes]) -> requests.Response:
    """A streamed 302 with a ``Location`` and ``pieces`` as its body."""
    return _real_stream_response(pieces, status_code=302, headers={"Location": "/elsewhere"})


def _unread_pieces(response: requests.Response) -> int:
    """How many body pieces were never read off ``response``'s stream."""
    return len(response.raw._fp._pieces)


@pytest.mark.unit
def test_pinned_request_reads_a_redirect_body_only_to_the_cap(monkeypatch):
    redirect = _redirect_with_body([b"x" * 1000] * 50)
    _adapter_returning(monkeypatch, redirect)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        result = pinned_request("GET", "http://example.com/moved", timeout=5, max_bytes=1000, total_timeout=60)
    assert result.status_code == 302
    assert result.headers["Location"] == "/elsewhere"
    assert result.content == b"x" * 1000
    assert _unread_pieces(redirect) > 0


@pytest.mark.unit
def test_pinned_request_stops_reading_a_redirect_body_at_exactly_the_cap(monkeypatch):
    # A body that has reached the cap is not read further, so a server that stalls there can't hold the fetch.
    redirect = _redirect_with_body([b"x" * 1000, b"y", b"z"])
    _adapter_returning(monkeypatch, redirect)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        result = pinned_request("GET", "http://example.com/moved", timeout=5, max_bytes=1000, total_timeout=60)
    assert result.status_code == 302
    assert result.content == b"x" * 1000
    assert _unread_pieces(redirect) == 2


@pytest.mark.unit
def test_pinned_request_keeps_a_redirect_body_within_the_cap(monkeypatch):
    _adapter_returning(monkeypatch, _redirect_with_body([b"moved ", b"here"]))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        result = pinned_request("GET", "http://example.com/moved", timeout=5, max_bytes=1000, total_timeout=60)
    assert result.status_code == 302
    assert result.content == b"moved here"


def _gzip_of_random_bytes(size: int) -> tuple[bytes, bytes]:
    """``size`` incompressible bytes and their gzip, which is longer on the wire."""
    import gzip
    import random

    body = random.Random(0).randbytes(size)
    return body, gzip.compress(body, mtime=0)


def _gzip_response(packed: bytes) -> requests.Response:
    """A streamed gzip response declaring its wire length."""
    headers = {"Content-Encoding": "gzip", "Content-Length": str(len(packed))}
    return _real_stream_response([packed], headers=headers)


@pytest.mark.unit
def test_pinned_request_takes_a_gzip_body_within_the_cap_longer_on_the_wire(monkeypatch):
    body, packed = _gzip_of_random_bytes(990)
    assert len(packed) > 1000
    _send_returning(monkeypatch, _gzip_response(packed))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        result = pinned_request("GET", "http://example.com/gz", timeout=5, max_bytes=1000, total_timeout=60)
    assert result.content == body


@pytest.mark.unit
def test_pinned_fetch_bytes_takes_a_gzip_body_within_the_cap_longer_on_the_wire(monkeypatch):
    body, packed = _gzip_of_random_bytes(990)
    _send_returning(monkeypatch, _gzip_response(packed))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        content, _ = pinned_fetch_bytes("http://example.com/gz", max_bytes=1000)
    assert content == body


@pytest.mark.unit
def test_pinned_request_still_refuses_a_gzip_body_over_the_cap_declaring_its_length(monkeypatch):
    _, packed = _gzip_of_random_bytes(1200)
    _send_returning(monkeypatch, _gzip_response(packed))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        with pytest.raises(ResponseTooLargeError, match="exceeds the 1000-byte limit"):
            pinned_request("GET", "http://example.com/gz", timeout=5, max_bytes=1000, total_timeout=60)


@pytest.mark.unit
@pytest.mark.parametrize("encoding", ["identity", " Identity "])
def test_pinned_request_refuses_an_identity_body_by_its_declared_length(monkeypatch, encoding):
    headers = {"Content-Encoding": encoding, "Content-Length": "4000"}
    _send_returning(monkeypatch, _real_stream_response([b"x" * 1000] * 4, headers=headers))
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        with pytest.raises(ResponseTooLargeError, match="declares 4000 bytes"):
            pinned_request("GET", "http://example.com/big", timeout=5, max_bytes=2500, total_timeout=60)


@pytest.mark.unit
def test_pinned_fetch_bytes_follows_a_redirect_with_an_over_cap_chunked_body(monkeypatch):
    # No Content-Length: the body runs past the cap, and it is never read.
    redirect = _redirect_with_body([b"x" * 1000] * 50)
    _adapter_returning(monkeypatch, redirect)
    with mock.patch("socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")):
        content, response = pinned_fetch_bytes("http://example.com/moved", max_bytes=1000)
    assert response.status_code == 302
    assert response.headers["Location"] == "/elsewhere"
    assert content == b""
    assert _unread_pieces(redirect) == 50
