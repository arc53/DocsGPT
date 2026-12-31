"""An S3 source with a custom endpoint resolves and checks the endpoint's address for every connection it opens."""

from __future__ import annotations

import datetime
import gzip
import http.server
import ipaddress
import socket
import ssl
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import urllib3
from botocore.awsrequest import AWSHTTPConnectionPool, AWSHTTPSConnectionPool
from botocore.exceptions import ClientError, EndpointConnectionError, SSLError

from docsgpt.core.settings import settings
from docsgpt.parser.connectors.listing_filter import FILE_TOO_BIG
from docsgpt.parser.remote.s3_loader import S3EndpointRefused, S3Loader
from docsgpt.worker import _remote_fingerprint

HOST = "s3.example.test"
PUBLIC = "93.184.216.34"
OTHER_PUBLIC = "93.184.216.35"
PRIVATE = "10.0.0.5"
ETAG = '"v1"'


class Store:
    """A small S3-compatible service on a loopback port, with the requests it received."""

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self.objects: dict[str, bytes] = {"notes.txt": b"hello"}
        self.headers: dict[str, str] = {}
        self.listed_size: int | None = None
        #: Statuses to answer the next requests with, before serving normally.
        self.failures: list[tuple[int, dict[str, str]]] = []
        self.requests: list[tuple[str, dict[str, str]]] = []
        #: When set, a download sends its first byte and waits for it before the rest.
        self.gate: threading.Event | None = None
        self.bodies_sent = 0
        store = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                store.serve(self)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        if tls is not None:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def serve(self, handler: http.server.BaseHTTPRequestHandler) -> None:
        """Answer one request: a scripted failure, the listing, a 304 or an object."""
        self.requests.append((handler.path, dict(handler.headers)))
        if self.failures:
            status, headers = self.failures.pop(0)
            return self.reply(handler, status, headers, b"")
        if "list-type=2" in handler.path:
            return self.reply(handler, 200, {"Content-Type": "application/xml"}, self.listing())
        if handler.headers.get("If-None-Match") == ETAG:
            return self.reply(handler, 304, {"ETag": ETAG}, b"")
        body = self.objects[handler.path.rpartition("/")[2]]
        headers = {"ETag": ETAG, "x-amz-meta-team": "docs", **self.headers}
        return self.reply(handler, 200, headers, body)

    def reply(self, handler: http.server.BaseHTTPRequestHandler, status: int, headers: dict, body: bytes) -> None:
        """Send one answer and close, so that the next request opens a connection of its own."""
        handler.send_response(status)
        for name, value in {**headers, "Content-Length": str(len(body)), "Connection": "close"}.items():
            handler.send_header(name, value)
        handler.end_headers()
        if self.gate is not None and ETAG in headers.values():
            handler.wfile.write(body[:1])
            handler.wfile.flush()
            self.gate.wait(5)
            body = body[1:]
        handler.wfile.write(body)
        self.bodies_sent += 1

    def listing(self) -> bytes:
        """The ListObjectsV2 answer."""
        items = "".join(
            f"<Contents><Key>{key}</Key><Size>{self.listed_size or len(body)}</Size><ETag>{ETAG}</ETag>"
            "<LastModified>2026-12-01T00:00:00.000Z</LastModified></Contents>"
            for key, body in self.objects.items()
        )
        return (
            '<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<Name>b</Name><IsTruncated>false</IsTruncated>{items}</ListBucketResult>"
        ).encode()


class Network:
    """What the endpoint's name resolves to, lookup by lookup, and which store answers at each address."""

    def __init__(self) -> None:
        #: One answer per lookup; the last one repeats.
        self.answers: list[list[str]] = [[PUBLIC]]
        self.stores: dict[str, Store] = {}
        self.dialled: list[str] = []

    def resolve(self, name: str) -> list[str]:
        """The next answer for ``name``; an empty one is a failed lookup."""
        assert name == HOST
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if not answer:
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return answer


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> Iterator[Network]:
    """Two stores, at a public and at a private address, behind one name."""
    net = Network()
    net.stores = {PUBLIC: Store(), PRIVATE: Store()}
    real_getaddrinfo, real_create = socket.getaddrinfo, urllib3.util.connection.create_connection

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> list:
        if host != HOST:
            return real_getaddrinfo(host, port, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)) for ip in net.resolve(host)]

    def create_connection(address: tuple[str, int], *args: Any, **kwargs: Any) -> socket.socket:
        # A caller that hands over the name leaves the lookup to the dial, as urllib3 does.
        host = net.resolve(address[0])[0] if address[0] == HOST else address[0]
        net.dialled.append(host)
        if host not in net.stores:
            raise ConnectionRefusedError(host)
        return real_create(("127.0.0.1", net.stores[host].port), *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", lambda host: net.resolve(host)[0])
    monkeypatch.setattr(urllib3.util.connection, "create_connection", create_connection)
    monkeypatch.setattr("botocore.endpoint.time.sleep", lambda seconds: None)
    monkeypatch.setattr(settings, "SAFE_URL_ALLOWED_HOSTS", [])
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "AWS_RETRY_MODE", "AWS_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    yield net
    for store in net.stores.values():
        store.server.shutdown()
        store.server.server_close()


def _inputs(scheme: str = "http") -> dict[str, str]:
    return {
        "aws_access_key_id": "k", "aws_secret_access_key": "s", "bucket": "b", "endpoint_url": f"{scheme}://{HOST}:9000",
    }


def _client(scheme: str = "http") -> Any:
    """The client a load would use, for a request the loader itself does not send."""
    loader = S3Loader()
    loader._open(_inputs(scheme))
    return loader.s3_client


class TestEveryConnectionIsChecked:
    def test_a_load_dials_the_addresses_it_checked(self, network: Network) -> None:
        documents = S3Loader().load_data(_inputs())
        assert [doc.text for doc in documents] == ["hello"]
        assert network.dialled == [PUBLIC, PUBLIC]
        assert not network.stores[PRIVATE].requests

    @pytest.mark.parametrize(
        ("answers", "served"),
        [
            pytest.param([[PUBLIC], [PRIVATE]], 0, id="before the listing"),
            pytest.param([[PUBLIC], [PUBLIC], [PRIVATE]], 1, id="between the listing and the download"),
            pytest.param([[PUBLIC], [PUBLIC, PRIVATE]], 0, id="one of several addresses"),
        ],
    )
    def test_a_name_that_moves_to_a_private_address_ends_the_load(
        self, network: Network, answers: list[list[str]], served: int
    ) -> None:
        network.answers = answers
        with pytest.raises(S3EndpointRefused, match=f"Invalid S3 endpoint_url: .*{PRIVATE}"):
            S3Loader().load_data(_inputs())
        assert len(network.stores[PUBLIC].requests) == served
        assert PRIVATE not in network.dialled
        assert not network.stores[PRIVATE].requests

    def test_a_retry_checks_again(self, network: Network) -> None:
        network.stores[PUBLIC].failures = [(503, {})]
        network.answers = [[PUBLIC], [PUBLIC], [PRIVATE]]
        with pytest.raises(S3EndpointRefused, match="Invalid S3 endpoint_url"):
            S3Loader().load_data(_inputs())
        assert network.dialled == [PUBLIC]

    @pytest.mark.parametrize("mode", ["legacy", "standard"])
    def test_a_refused_address_is_not_retried(
        self, network: Network, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        monkeypatch.setenv("AWS_RETRY_MODE", mode)
        lookups: list[str] = []
        resolve = network.resolve
        monkeypatch.setattr(network, "resolve", lambda name: lookups.append(name) or resolve(name))
        network.answers = [[PUBLIC], [PRIVATE]]
        with pytest.raises(S3EndpointRefused, match="Invalid S3 endpoint_url"):
            S3Loader().load_data(_inputs())
        assert len(lookups) == 2

    def test_a_sync_stops_when_the_fingerprint_listing_is_refused(self, network: Network) -> None:
        network.answers = [[PUBLIC], [PRIVATE], [PUBLIC]]
        with pytest.raises(S3EndpointRefused):
            _remote_fingerprint(S3Loader(), _inputs(), _inputs())

    def test_the_task_is_not_run_again_for_a_refused_address(self, network: Network) -> None:
        from docsgpt.api.user.tasks import ingest_remote

        assert S3EndpointRefused in ingest_remote.dont_autoretry_for
        network.answers = [[PRIVATE]]
        with pytest.raises(S3EndpointRefused, match="Invalid S3 endpoint_url"):
            S3Loader().load_data(_inputs())

    def test_the_task_is_run_again_when_the_first_lookup_fails(
        self, network: Network, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("docsgpt.core.url_validation.resolve_hostname", lambda host: None)
        with pytest.raises(ValueError, match="Unable to resolve") as failed:
            S3Loader().load_data(_inputs())
        assert not isinstance(failed.value, S3EndpointRefused)

    def test_a_redirect_to_another_address_is_not_followed(self, network: Network) -> None:
        client = _client()
        network.stores[PUBLIC].failures = [(307, {"Location": f"http://{PRIVATE}/b/notes.txt"})]
        with pytest.raises(ClientError):
            client.get_object(Bucket="b", Key="notes.txt")
        # botocore asks the endpoint itself for the bucket's region, over a checked connection too.
        assert set(network.dialled) == {PUBLIC}
        assert not network.stores[PRIVATE].requests


class TestReachingTheEndpoint:
    @pytest.mark.parametrize("entry", [HOST, "10.0.0.0/8"])
    def test_a_private_host_the_operator_listed_works(
        self, network: Network, monkeypatch: pytest.MonkeyPatch, entry: str
    ) -> None:
        monkeypatch.setattr(settings, "SAFE_URL_ALLOWED_HOSTS", [entry])
        network.answers = [[PRIVATE]]
        assert [doc.text for doc in S3Loader().load_data(_inputs())] == ["hello"]
        assert network.dialled == [PRIVATE, PRIVATE]

    def test_the_next_address_is_tried_when_one_does_not_answer(self, network: Network) -> None:
        network.answers = [[OTHER_PUBLIC, PUBLIC]]
        assert [doc.text for doc in S3Loader().load_data(_inputs())] == ["hello"]
        assert network.dialled == [OTHER_PUBLIC, PUBLIC] * 2

    def test_a_failed_lookup_is_retried_as_a_network_error(self, network: Network) -> None:
        network.answers = [[PUBLIC], [], [PUBLIC]]
        assert [doc.text for doc in S3Loader().load_data(_inputs())] == ["hello"]

    def test_an_endpoint_that_never_answers_is_a_connection_error(self, network: Network) -> None:
        network.answers = [[OTHER_PUBLIC]]
        with pytest.raises(EndpointConnectionError):
            S3Loader().load_data(_inputs())

    def test_a_connection_that_times_out_says_so(
        self, network: Network, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def slow(*args: Any, **kwargs: Any) -> None:
            raise TimeoutError("timed out")

        monkeypatch.setattr(urllib3.util.connection, "create_connection", slow)
        with pytest.raises(Exception, match="Connect timeout"):
            S3Loader().load_data(_inputs())

    def test_proxy_variables_are_not_used(self, network: Network, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.test:3128")
        assert [doc.text for doc in S3Loader().load_data(_inputs())] == ["hello"]
        assert network.dialled == [PUBLIC, PUBLIC]


class TestWhatBotocoreDoesIsKept:
    def test_the_signed_host_header_names_the_endpoint(self, network: Network) -> None:
        S3Loader().load_data(_inputs())
        for _, headers in network.stores[PUBLIC].requests:
            assert headers["Host"] == f"{HOST}:9000"
            assert "SignedHeaders=host;" in headers["Authorization"]

    def test_etag_metadata_and_encoded_bytes_arrive_as_stored(self, network: Network) -> None:
        packed = gzip.compress(b"hello")
        store = network.stores[PUBLIC]
        store.objects, store.headers = {"notes.txt": packed}, {"Content-Encoding": "gzip"}
        answer = _client().get_object(Bucket="b", Key="notes.txt")
        assert answer["Body"].read() == packed
        assert (answer["ContentLength"], answer["ETag"]) == (len(packed), ETAG)
        assert answer["Metadata"] == {"team": "docs"}

    def test_a_conditional_request_gets_its_304(self, network: Network) -> None:
        with pytest.raises(ClientError) as unchanged:
            _client().get_object(Bucket="b", Key="notes.txt", IfNoneMatch=ETAG)
        assert unchanged.value.response["ResponseMetadata"]["HTTPStatusCode"] == 304

    def test_a_body_is_streamed(self, network: Network) -> None:
        store = network.stores[PUBLIC]
        store.gate = threading.Event()
        try:
            body = _client().get_object(Bucket="b", Key="notes.txt")["Body"]
            assert body.read(1) == b"h"
            assert store.bodies_sent == 0, "the answer was held until the whole body had arrived"
        finally:
            store.gate.set()
        assert body.read() == b"ello"

    def test_an_object_past_the_size_cap_is_skipped(
        self, network: Network, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 10)
        store = network.stores[PUBLIC]
        store.objects, store.listed_size = {"notes.txt": b"x" * 11}, 5
        loader = S3Loader()
        assert loader.load_data(_inputs()) == []
        assert loader.skipped["notes.txt"].reason == FILE_TOO_BIG

    def test_a_client_without_a_custom_endpoint_is_botocores_own(
        self, network: Network, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
        loader = S3Loader()
        loader._init_client("k", "s")
        session = loader.s3_client._endpoint.http_session
        assert session._manager.pool_classes_by_scheme == {
            "http": AWSHTTPConnectionPool, "https": AWSHTTPSConnectionPool,
        }
        assert session._proxy_config.proxy_url_for("https://s3.amazonaws.com") == "http://proxy.example.test:3128"


@pytest.fixture
def https_store(network: Network, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], list]:
    """Serve HTTPS at the public address with a certificate for a given name; returns the SNI names it saw."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    def start(name: str) -> list:
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.datetime.now(datetime.timezone.utc)
        certificate = (
            x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(name), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        bundle = tmp_path / "ca.pem"
        bundle.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        private = tmp_path / "key.pem"
        private.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(bundle, private)
        seen: list = []
        context.sni_callback = lambda sock, server_name, ctx: seen.append(server_name)
        network.stores["tls"] = network.stores[PUBLIC]
        network.stores[PUBLIC] = Store(tls=context)
        monkeypatch.setenv("AWS_CA_BUNDLE", str(bundle))
        return seen

    return start


class TestHttps:
    def test_sni_and_the_certificate_check_use_the_hostname(self, network: Network, https_store: Callable) -> None:
        names = https_store(HOST)
        assert [doc.text for doc in S3Loader().load_data(_inputs("https"))] == ["hello"]
        assert names == [HOST, HOST]
        assert network.dialled == [PUBLIC, PUBLIC]

    def test_a_certificate_for_another_name_is_refused(self, network: Network, https_store: Callable) -> None:
        https_store("other.example.test")
        with pytest.raises(SSLError, match="doesn't match|not valid for"):
            S3Loader().load_data(_inputs("https"))
        assert not network.stores[PUBLIC].requests
