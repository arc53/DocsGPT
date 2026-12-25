"""Tests for the Website source: scope rules, sitemap discovery and the loader."""

import gzip
import time
from contextlib import ExitStack
from unittest.mock import patch

import pytest
import requests

from docsgpt.parser.remote import website_loader
from docsgpt.parser.remote.crawler_loader import CrawlerLoader
from docsgpt.parser.remote.page_content import (
    MAX_PATH_SEGMENTS,
    MAX_URL_LENGTH,
    PAGE_HEADERS,
    page_key,
    within_url_limits,
)
from docsgpt.parser.remote.sitemap_loader import MAX_SITEMAP_BYTES, MAX_SITEMAPS_PER_WALK, SitemapLoader
from docsgpt.parser.remote.website_loader import (
    MAX_ROBOTS_SITEMAPS,
    SiteScope,
    WebsiteConfigError,
    WebsiteLoader,
    discover_sitemaps,
    is_web_address,
    load_deadline_for,
    parse_website_config,
)
from docsgpt.security.safe_url import ResponseTooLargeError, UnresolvableHostError, UnsafeUserUrlError

HTML = "text/html; charset=utf-8"
XML = "application/xml"


def page(title: str, body: str = "", links=()) -> tuple:
    anchors = "".join(f"<p><a href='{href}'>{href}</a></p>" for href in links)
    text = body or f"{title} has real content about the product, written out in a full sentence."
    return HTML, (
        f"<html><head><title>{title}</title></head><body><main><h1>{title}</h1><p>{text}</p>{anchors}</main>"
        "</body></html>"
    )


def urlset(*pages_) -> tuple:
    locs = "".join(f"<url><loc>{p}</loc></url>" for p in pages_)
    return XML, f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>'


def index(*children) -> tuple:
    locs = "".join(f"<sitemap><loc>{c}</loc></sitemap>" for c in children)
    return XML, (
        f'<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</sitemapindex>'
    )


def robots(*sitemaps) -> tuple:
    return "text/plain", "User-agent: *\nAllow: /\n" + "".join(f"Sitemap: {s}\n" for s in sitemaps)


class FakeWeb:
    """Answers ``pinned_fetch_bytes`` from a URL map; unknown URLs are 404s.

    It keeps the real fetcher's contract: at most ``max_bytes`` of body,
    truncated or refused with ``ResponseTooLargeError``.
    """

    def __init__(self, sites: dict):
        self.sites = sites
        self.fetched = []
        self.limits = {}
        # The request headers each URL was fetched with.
        self.headers = {}

    def __call__(self, url, *, max_bytes, headers=None, timeout=10.0, allow_redirects=False, truncate=False):
        self.fetched.append(url)
        self.limits[url] = (max_bytes, truncate)
        self.headers[url] = headers
        response = requests.Response()
        response.url = url
        response.reason = "Not Found"
        if url not in self.sites:
            response.status_code = 404
            return b"", response
        if isinstance(self.sites[url], BaseException):
            # A fetch that raises: a timeout, a name that does not resolve.
            raise self.sites[url]
        # A page may carry its response headers third: (content type, body, headers).
        content_type, body, *more = self.sites[url]
        if isinstance(content_type, int):
            # A redirect: (status, Location).
            response.status_code = content_type
            response.headers["Location"] = body
            return b"<html><head><title>301 Moved Permanently</title></head></html>", response
        content = body if isinstance(body, bytes) else body.encode()
        sent = more[0] if more else {}
        asked = headers or {}
        if "If-None-Match" in asked:
            # RFC 9110: with If-None-Match sent, If-Modified-Since is ignored.
            unchanged = bool(sent.get("ETag")) and asked["If-None-Match"] == sent["ETag"]
        else:
            unchanged = bool(sent.get("Last-Modified")) and asked.get("If-Modified-Since") == sent["Last-Modified"]
        if unchanged:
            # A conditional request for the page as it still is (D22).
            response.status_code = 304
            response.headers.update(sent)
            return b"", response
        if len(content) > max_bytes:
            if not truncate:
                raise ResponseTooLargeError(f"response body exceeds the {max_bytes}-byte limit")
            content = content[:max_bytes]
        response.status_code = 200
        response.headers["Content-Type"] = content_type
        response.headers.update(more[0] if more else {})
        return content, response


@pytest.fixture
def web():
    """Patch the shared fetch with one fake web; DNS answers a public address."""

    def install(sites):
        fake = FakeWeb(sites)
        stack = ExitStack()
        stack.enter_context(patch("docsgpt.parser.remote.page_content.pinned_fetch_bytes", fake))
        stack.enter_context(patch("docsgpt.core.url_validation.resolve_hostname", return_value="93.184.216.34"))
        install.stacks.append(stack)
        return fake

    install.stacks = []
    yield install
    for stack in install.stacks:
        stack.close()


def sources(docs):
    return [d.extra_info["source"] for d in docs]


class TestConditionalValidators:
    """A server answers ``If-None-Match`` alone when it is sent: ``If-Modified-Since`` is then ignored (RFC 9110)."""

    LAST_MODIFIED = "Tue, 05 Mar 2024 10:00:00 GMT"

    def test_a_page_whose_etag_changed_is_fetched_again_although_its_date_did_not(self, web):
        from docsgpt.storage.db.document_identity import url_key

        url = "https://x.io/a"
        web({url: page("A", "The new text of page A, written out in a full sentence.") + (
            {"ETag": '"v2"', "Last-Modified": self.LAST_MODIFIED},
        )})
        loader = WebsiteLoader()
        loader.previous = {url_key(url): {"http_etag": '"v1"', "http_last_modified": self.LAST_MODIFIED}}

        docs = loader.load_data({"entries": [{"url": url, "mode": "page"}]})

        assert not loader.not_modified
        assert len(docs) == 1 and "new text of page A" in docs[0].text

    def test_a_page_whose_etag_still_matches_is_kept_on_its_304(self, web):
        from docsgpt.storage.db.document_identity import url_key

        url = "https://x.io/a"
        web({url: page("A") + ({"ETag": '"v1"', "Last-Modified": "Wed, 06 Mar 2024 10:00:00 GMT"},)})
        loader = WebsiteLoader()
        loader.previous = {url_key(url): {"http_etag": '"v1"', "http_last_modified": self.LAST_MODIFIED}}

        docs = loader.load_data({"entries": [{"url": url, "mode": "page"}]})

        assert docs == [] and len(loader.not_modified) == 1


class TestSiteScope:
    def test_same_host_with_or_without_www(self):
        scope = SiteScope("https://www.example.com/")

        assert scope.accepts("https://www.example.com/a")
        assert scope.accepts("https://example.com/b")
        assert scope.accepts("http://example.com/c")
        assert not scope.accepts("https://other.com/a")
        assert not scope.accepts("ftp://example.com/a")
        assert not scope.accepts("mailto:team@example.com")

    def test_subdomains_only_when_switched_on(self):
        scope = SiteScope("https://example.co.uk/")
        wide = SiteScope("https://example.co.uk/", include_subdomains=True)

        assert not scope.accepts("https://docs.example.co.uk/a")
        assert wide.accepts("https://docs.example.co.uk/a")
        # The registered domain, not a suffix match: another .co.uk site is out.
        assert not wide.accepts("https://other.co.uk/a")
        assert not wide.accepts("https://evilexample.co.uk/a")

    def test_stay_under_a_path(self):
        scope = SiteScope("https://docs.example.com/Deploying/Docker", path_prefix="/Deploying/")

        assert scope.accepts("https://docs.example.com/Deploying/Kubernetes")
        assert not scope.accepts("https://docs.example.com/Agents/basics")
        # Without the trailing slash the section's own page is in too.
        assert SiteScope("https://x.io/", path_prefix="/guides").accepts("https://x.io/guides")

    @pytest.mark.parametrize(
        "path",
        [
            "/docs/../admin/secret",
            "/docs/./../admin",
            "/docs/%2e%2e/admin",
            "/docs/%2E%2E/admin",
            "/docs/.%2e/admin",
            "/docs/a/../../admin",
            "/docs/..",
        ],
    )
    def test_dot_segments_cannot_leave_the_path(self, path):
        scope = SiteScope("https://x.io/docs/", path_prefix="/docs")

        assert not scope.accepts("https://x.io" + path)

    def test_any_dot_segment_is_out_of_scope(self):
        # Conservative: servers resolve (and decode) dot segments differently.
        scope = SiteScope("https://x.io/docs/", path_prefix="/docs")

        assert not scope.accepts("https://x.io/docs/a/../b")
        assert not scope.accepts("https://x.io/docs/./b")
        assert not SiteScope("https://x.io/").accepts("https://x.io/a/%2E/b")
        # Only whole segments are dots: a name with dots in it is a name.
        assert scope.accepts("https://x.io/docs/..hidden")
        assert scope.accepts("https://x.io/docs/a%2e%2e")

    @pytest.mark.parametrize("path", ["/docs/..%2Fadmin", "/docs/a%2fb", "/docs/a%5Cb", "/docs/%2e%2e%2fadmin"])
    def test_an_encoded_slash_or_backslash_is_out_of_scope(self, path):
        # A server may decode it into a separator and serve another folder.
        assert not SiteScope("https://x.io/docs/", path_prefix="/docs").accepts("https://x.io" + path)
        assert not SiteScope("https://x.io/").accepts("https://x.io" + path)

    @pytest.mark.parametrize(
        "a, b",
        [
            ("https://x.io/café", "https://x.io/caf%C3%A9"),
            ("https://x.io/caf%c3%a9", "https://x.io/caf%C3%A9"),
            ("https://x.io/~user", "https://x.io/%7Euser"),
            ("https://x.io/%7euser", "https://x.io/~user"),
            ("https://x.io/a b", "https://x.io/a%20b"),
            ("https://x.io/%41bc", "https://x.io/Abc"),
            ("https://x.io/a%2d_%2E", "https://x.io/a-_."),
            ("https://x.io/p?q=caf%c3%a9", "https://x.io/p?q=café"),
        ],
    )
    def test_page_key_normalises_percent_encoding(self, a, b):
        assert page_key(a) == page_key(b)

    @pytest.mark.parametrize(
        "url, key",
        [
            # Reserved characters stay encoded, in upper-case hex; a stray ``%`` stays.
            ("https://x.io/a%2fb", "x.io/a%2Fb"),
            ("https://x.io/a%3Fb", "x.io/a%3Fb"),
            ("https://x.io/caf%c3%a9", "x.io/caf%C3%A9"),
            ("https://x.io/100%", "x.io/100%"),
            # Dot segments resolve as a server resolves them; a name with dots is a name.
            ("https://x.io/docs/../a", "x.io/a"),
            ("https://x.io/docs/%2E/a/", "x.io/docs/a"),
            ("https://x.io/..", "x.io"),
            ("https://x.io/a..b", "x.io/a..b"),
            # A port other than the scheme's own counts.
            ("https://www.x.io:8443/a/", "x.io:8443/a"),
            ("https://x.io:443/a", "x.io/a"),
            ("http://x.io:80/a", "x.io/a"),
            ("http://[::1]:8080/a", "[::1]:8080/a"),
            # An international host in its ASCII form, as a browser's ``new URL()`` writes it.
            ("https://bücher.de/a", "xn--bcher-kva.de/a"),
            ("https://xn--bcher-kva.de/a", "xn--bcher-kva.de/a"),
            ("https://BÜCHER.de/a", "xn--bcher-kva.de/a"),
            ("https://www.пример.рф/", "xn--e1afmkfd.xn--p1ai"),
            ("https://faß.de/", "xn--fa-hia.de"),
            # An ASCII label is kept as written, even one IDNA wouldn't take.
            ("https://a_b.ü.de/", "a_b.xn--tda.de"),
            # A host IDNA refuses (a label starting with a combining mark) is lower-cased.
            ("https://\u0301A.de/x", "\u0301a.de/x"),
        ],
    )
    def test_page_key(self, url, key):
        assert page_key(url) == key

    @pytest.mark.parametrize("a, b", [
        ("https://x.io/a%2fb", "https://x.io/a/b"),
        ("https://x.io:8443/a", "https://x.io/a"),
        ("https://x.io:8443/a", "https://x.io:9443/a"),
    ])
    def test_page_key_tells_pages_apart(self, a, b):
        assert page_key(a) != page_key(b)

    def test_page_key_can_keep_www(self):
        assert page_key("https://www.x.io/a/", keep_www=True) == "www.x.io/a"
        assert page_key("https://WWW.x.io./a", keep_www=True) == "www.x.io/a"

    def test_skip_rules_match_any_spelling_of_a_page(self):
        scope = SiteScope("https://x.io/", skip=["https://x.io/caf%C3%A9", "https://x.io/private/*", "https://x.io/Ünï/*"])

        assert not scope.accepts("https://x.io/café")
        assert not scope.accepts("https://x.io/caf%c3%a9")
        assert not scope.accepts("https://x.io/%70rivate/secret")
        assert not scope.accepts("https://x.io/%C3%9Cn%C3%AF/a")
        assert scope.accepts("https://x.io/cafe")

    def test_stay_under_a_path_matches_any_spelling_of_it(self):
        scope = SiteScope("https://x.io/", path_prefix="/Café")

        assert scope.accepts("https://x.io/Caf%c3%a9/a")
        assert scope.accepts("https://x.io/Café/b")
        assert not scope.accepts("https://x.io/cafe/a")
        assert SiteScope("https://x.io/", path_prefix="/%64ocs").accepts("https://x.io/docs/a")

    def test_page_entries_spelled_two_ways_are_one(self):
        config = parse_website_config({"entries": [{"url": "https://x.io/café"}, {"url": "https://x.io/caf%C3%A9"}]})

        assert [entry["url"] for entry in config["entries"]] == ["https://x.io/café"]

    def test_skip_rules_see_through_dot_segments(self):
        scope = SiteScope("https://x.io/", skip=["https://x.io/changelog", "https://x.io/private/*"])

        assert not scope.accepts("https://x.io/docs/../changelog")
        assert not scope.accepts("https://x.io/a/%2e%2e/private/key")
        assert not scope.accepts("https://x.io/./changelog/")

    def test_scope_and_rules_compare_international_hosts_in_ascii(self):
        scope = SiteScope("https://bücher.de/", skip=["https://xn--bcher-kva.de/old", "https://bücher.de/private/*"])
        punycode = SiteScope("https://xn--bcher-kva.de/")

        assert scope.accepts("https://xn--bcher-kva.de/a")
        assert punycode.accepts("https://bücher.de/a")
        assert not scope.accepts("https://bücher.de/old")
        assert not scope.accepts("https://xn--bcher-kva.de/private/key")

    def test_rules_and_scope_tell_ports_apart(self):
        scope = SiteScope("https://x.io/", skip=["https://x.io:8443/guide", "https://x.io:9443/*"])

        assert scope.accepts("https://x.io/guide")
        assert scope.accepts("https://x.io:443/guide")
        assert not scope.accepts("https://x.io:8443/guide")
        # Another port is another server: not the site.
        assert not scope.accepts("https://x.io:8080/other")
        on_port = SiteScope("https://x.io:8443/", skip=["https://x.io:8443/old/*", "https://x.io:443/new/*"])
        assert on_port.accepts("https://x.io:8443/a")
        assert not on_port.accepts("https://x.io/a")
        assert not on_port.accepts("https://x.io:8443/old/page")
        assert on_port.accepts("https://x.io:8443/new/page")
        assert not SiteScope("https://x.io/", skip=["https://x.io:443/new/*"]).accepts("https://x.io/new/page")

    def test_skip_rules_exact_and_prefix(self):
        scope = SiteScope(
            "https://docs.example.com/",
            skip=["https://docs.example.com/changelog", "https://docs.example.com/Deploying/*"],
        )

        assert not scope.accepts("https://docs.example.com/changelog")
        assert not scope.accepts("https://docs.example.com/changelog/")
        assert not scope.accepts("https://docs.example.com/changelog#v2")
        assert not scope.accepts("https://docs.example.com/Deploying/Kubernetes")
        assert scope.accepts("https://docs.example.com/changelogs")
        # The section's own page sits beside its folder (Deploying.md), so
        # removing the folder leaves it.
        assert scope.accepts("https://docs.example.com/Deploying")

    def test_a_host_folder_rule_covers_the_host_root_page(self):
        # A removed host folder in a multi-host source holds host/index.md.
        scope = SiteScope("https://a.io/", skip=["https://b.io/*"], include_subdomains=False)
        wide = SiteScope("https://a.io/", skip=["https://a.io/*"])

        assert not wide.accepts("https://a.io/")
        assert not wide.accepts("https://a.io")
        assert not wide.accepts("https://a.io/?lang=de")
        assert not wide.accepts("https://a.io/docs")
        assert scope.accepts("https://a.io/")
        assert not SiteScope("https://b.io/", skip=["https://b.io/*"]).accepts("https://b.io/")

    def test_a_section_rule_covers_only_its_own_host_folder(self):
        # The tree has a folder per host as written, www. included: removing
        # the www.a.io folder must leave the a.io folder's pages alone.
        www_removed = SiteScope("https://a.io/", skip=["https://www.a.io/*", "https://www.a.io/blog/*"])
        bare_removed = SiteScope("https://a.io/", skip=["https://a.io/docs/*"])

        assert not www_removed.accepts("https://www.a.io/guide")
        assert not www_removed.accepts("https://www.a.io/")
        assert www_removed.accepts("https://a.io/guide")
        assert www_removed.accepts("https://a.io/blog/post")
        assert not bare_removed.accepts("https://a.io/docs/x")
        assert bare_removed.accepts("https://www.a.io/docs/x")
        # A page rule names the page itself, which www. doesn't change.
        assert not SiteScope("https://a.io/", skip=["https://www.a.io/p"]).accepts("https://a.io/p")

    @pytest.mark.parametrize(
        "start, other, own",
        [
            ("https://alice.github.io/", "https://mallory.github.io/x", "https://docs.alice.github.io/x"),
            ("https://foo.vercel.app/", "https://bar.vercel.app/x", "https://preview.foo.vercel.app/x"),
            ("https://myapp.herokuapp.com/", "https://evil.herokuapp.com/x", "https://api.myapp.herokuapp.com/x"),
        ],
    )
    def test_subdomains_never_cross_a_shared_hosting_suffix(self, start, other, own):
        # github.io and friends are public suffixes too (the private part of
        # the list): each tenant is its own registered domain.
        scope = SiteScope(start, include_subdomains=True)

        assert not scope.accepts(other)
        assert scope.accepts(own)

    def test_the_suffix_list_is_read_offline(self):
        with patch("requests.Session.send", side_effect=AssertionError("no network")):
            assert website_loader._registered_domain("a.b.github.io") == "b.github.io"


class TestDiscoverSitemaps:
    def test_reads_sitemap_lines_from_robots_txt(self, web):
        web({"https://www.example.com/robots.txt": robots("https://www.example.com/sitemap.xml")})

        assert discover_sitemaps("https://www.example.com/docs/") == ["https://www.example.com/sitemap.xml"]

    def test_falls_back_to_well_known_locations(self, web):
        web({
            "https://example.com/robots.txt": ("text/plain", "User-agent: *\nAllow: /\n"),
            "https://example.com/sitemap_index.xml": index("https://example.com/sitemap-0.xml"),
        })

        assert discover_sitemaps("https://example.com/") == ["https://example.com/sitemap_index.xml"]

    def test_an_html_page_at_sitemap_xml_is_not_a_sitemap(self, web):
        # Soft 404s: the app answers every path with its HTML shell.
        web({"https://example.com/sitemap.xml": page("Not found")})

        assert discover_sitemaps("https://example.com/") == []

    def test_a_site_with_no_sitemap_reports_no_failed_fetch(self, web):
        web({"https://example.com/robots.txt": ("text/plain", "User-agent: *\n")})
        failed = []

        assert discover_sitemaps("https://example.com/", failed=failed) == []
        assert failed == []

    def test_a_fetch_that_failed_is_reported_apart_from_a_missing_sitemap(self, web):
        web({
            "https://example.com/robots.txt": ("text/plain", "User-agent: *\n"),
            "https://example.com/sitemap.xml": requests.Timeout("read timed out"),
            "https://example.com/sitemap_index.xml": (503, ""),
        })
        failed = []

        assert discover_sitemaps("https://example.com/", failed=failed) == []
        assert failed == ["https://example.com/sitemap.xml", "https://example.com/sitemap_index.xml"]


class TestWebsiteLoaderPages:
    def test_fetches_each_page_once(self, web):
        web({
            "https://docs.example.com/a": page("A"),
            "https://docs.example.com/b": page("B"),
        })
        loader = WebsiteLoader()
        docs = loader.load_data({"entries": [
            {"url": "https://docs.example.com/a", "mode": "page"},
            {"url": "https://docs.example.com/b", "mode": "page"},
            {"url": "https://docs.example.com/a#intro", "mode": "page"},
        ]})

        assert sources(docs) == ["https://docs.example.com/a", "https://docs.example.com/b"]
        assert [d.extra_info["file_path"] for d in docs] == ["a.md", "b.md"]
        assert docs[0].extra_info["title"] == "A"

    def test_pages_on_two_hosts_get_host_folders(self, web):
        web({"https://a.io/x": page("X"), "https://b.io/y": page("Y")})
        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://a.io/x", "mode": "page"}, {"url": "https://b.io/y", "mode": "page"},
        ]})

        assert [d.extra_info["file_path"] for d in docs] == ["a.io/x.md", "b.io/y.md"]


class TestWebsiteLoaderSites:
    SITEMAP_SITE = {
        "https://www.example.com/robots.txt": robots("https://www.example.com/sitemap.xml"),
        "https://www.example.com/sitemap.xml": index("https://www.example.com/sitemap-0.xml"),
        "https://www.example.com/sitemap-0.xml": urlset(
            "https://www.example.com/",
            "https://www.example.com/blog/one",
            "https://www.example.com/blog/two",
            "https://www.example.com/product/agents",
            "https://other.com/elsewhere",
        ),
        "https://www.example.com/": page("Home"),
        "https://www.example.com/blog/one": page("One"),
        "https://www.example.com/blog/two": page("Two"),
        "https://www.example.com/product/agents": page("Agents"),
    }

    def test_automatic_follows_a_sitemap_index_top_to_bottom(self, web):
        fake = web(self.SITEMAP_SITE)
        loader = WebsiteLoader()
        docs = loader.load_data({"entries": [{"url": "https://www.example.com/", "mode": "site", "max_pages": 3}]})

        assert sources(docs) == [
            "https://www.example.com/",
            "https://www.example.com/blog/one",
            "https://www.example.com/blog/two",
        ]
        assert "https://www.example.com/product/agents" not in fake.fetched
        assert loader.report["sites"][0]["found_with"] == "sitemap"
        assert loader.report["sites"][0]["limit_reached"] is True

    def test_skips_and_other_hosts_are_filtered_before_the_limit(self, web):
        web(self.SITEMAP_SITE)
        docs = WebsiteLoader().load_data({
            "entries": [{"url": "https://www.example.com/", "mode": "site", "max_pages": 3}],
            "skip": ["https://www.example.com/blog/*"],
        })

        assert sources(docs) == ["https://www.example.com/", "https://www.example.com/product/agents"]

    def test_stay_under_applies_to_sitemap_pages(self, web):
        web(self.SITEMAP_SITE)
        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://www.example.com/blog/", "mode": "site", "path_prefix": "/blog/"},
        ]})

        assert sources(docs) == ["https://www.example.com/blog/one", "https://www.example.com/blog/two"]

    def test_a_pasted_sitemap_url_is_used_as_the_sitemap(self, web):
        fake = web(self.SITEMAP_SITE)
        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://www.example.com/sitemap-0.xml", "mode": "site", "max_pages": 2},
        ]})

        assert sources(docs) == ["https://www.example.com/", "https://www.example.com/blog/one"]
        assert "https://www.example.com/robots.txt" not in fake.fetched

    def test_gzipped_sitemap_is_read(self, web):
        web({
            "https://x.io/robots.txt": robots("https://x.io/sitemap.xml.gz"),
            "https://x.io/sitemap.xml.gz": ("application/gzip", gzip.compress(urlset("https://x.io/p")[1].encode())),
            "https://x.io/p": page("P"),
        })
        docs = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/", "mode": "site"}]})

        assert sources(docs) == ["https://x.io/p"]

    def test_without_a_sitemap_it_follows_links(self, web):
        web({
            "https://x.io/": page("Home", links=["/guide", "https://other.com/out"]),
            "https://x.io/guide": page("Guide", links=["/"]),
        })
        loader = WebsiteLoader()
        docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site"}]})

        assert sorted(sources(docs)) == ["https://x.io/", "https://x.io/guide"]
        assert loader.report["sites"][0]["found_with"] == "links"
        assert loader.report["sites"][0]["limit_reached"] is False

    def test_follow_links_respects_scope_and_skips(self, web):
        web({
            "https://x.io/docs/": page("Docs", links=["/docs/a", "/docs/b", "/blog/c"]),
            "https://x.io/docs/a": page("A"),
            "https://x.io/docs/b": page("B"),
            "https://x.io/blog/c": page("C"),
        })
        docs = WebsiteLoader().load_data({
            "entries": [{"url": "https://x.io/docs/", "mode": "site", "discovery": "links", "path_prefix": "/docs/"}],
            "skip": ["https://x.io/docs/b"],
        })

        assert sorted(sources(docs)) == ["https://x.io/docs/", "https://x.io/docs/a"]

    def test_an_out_of_scope_start_page_is_followed_but_not_kept(self, web):
        fake = web({
            "https://x.io/": page("Home", links=["/docs/a", "/blog/b"]),
            "https://x.io/docs/a": page("A"),
            "https://x.io/blog/b": page("B"),
        })
        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "discovery": "links", "path_prefix": "/docs"},
        ]})

        assert sources(docs) == ["https://x.io/docs/a"]
        assert "https://x.io/" in fake.fetched

    def test_an_out_of_scope_start_page_does_not_use_up_the_page_limit(self, web):
        fake = web({
            "https://x.io/": page("Home", links=["/docs/a", "/docs/b"]),
            "https://x.io/docs/a": page("A"),
            "https://x.io/docs/b": page("B"),
        })
        loader = WebsiteLoader()
        docs = loader.load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "discovery": "links", "path_prefix": "/docs", "max_pages": 1},
        ]})

        assert sources(docs) == ["https://x.io/docs/a"]
        assert loader.report["sites"][0]["limit_reached"] is True
        # The start page is still a fetch.
        assert fake.fetched[0] == "https://x.io/"

    def test_a_skipped_start_page_is_not_reimported(self, web):
        web({
            "https://x.io/": page("Home", links=["/a"]),
            "https://x.io/a": page("A"),
        })
        docs = WebsiteLoader().load_data({
            "entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}],
            "skip": ["https://x.io/"],
        })

        assert sources(docs) == ["https://x.io/a"]

    def test_page_limit_is_clamped_to_the_admin_cap(self, web):
        links = [f"/p{i}" for i in range(10)]
        sites = {"https://x.io/": page("Home", links=links)}
        sites.update({f"https://x.io/p{i}": page(f"P{i}") for i in range(10)})
        web(sites)
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 3
            fake_settings.WEB_DEFAULT_PAGES = 2
            docs = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/", "mode": "site", "max_pages": 50}]})
            default = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/", "mode": "site"}]})

        assert len(docs) == 3
        assert len(default) == 2

    def test_the_admin_cap_covers_the_whole_source(self, web):
        links = [f"/p{i}" for i in range(10)]
        sites = {"https://x.io/": page("Home", links=links), "https://y.io/a": page("Y")}
        sites.update({f"https://x.io/p{i}": page(f"P{i}") for i in range(10)})
        web(sites)
        loader = WebsiteLoader()
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 3
            fake_settings.WEB_DEFAULT_PAGES = 2
            # The page is listed after the site but is kept: added pages
            # come first, and the site gets what is left.
            docs = loader.load_data({"entries": [
                {"url": "https://x.io/", "mode": "site", "max_pages": 50},
                {"url": "https://y.io/a", "mode": "page"},
            ]})

        assert len(docs) == 3
        assert "https://y.io/a" in sources(docs)
        assert loader.report["sites"][0]["limit_reached"] is True

    def test_sites_share_the_admin_cap(self, web):
        sites = {}
        for host in ("x.io", "z.io"):
            sites[f"https://{host}/"] = page("Home", links=[f"/p{i}" for i in range(5)])
            sites.update({f"https://{host}/p{i}": page(f"P{i}") for i in range(5)})
        web(sites)
        loader = WebsiteLoader()
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 4
            fake_settings.WEB_DEFAULT_PAGES = 4
            docs = loader.load_data({"entries": [
                {"url": "https://x.io/", "mode": "site", "max_pages": 3},
                {"url": "https://z.io/", "mode": "site", "max_pages": 3},
            ]})

        assert len(docs) == 4
        assert [s["pages"] for s in loader.report["sites"]] == [3, 1]
        assert loader.report["sites"][1]["limit_reached"] is True

    def test_keep_links_reaches_the_extractor(self, web):
        web({"https://x.io/a": page("A", body="Read the <a href='https://ref.io/spec'>spec</a> before you start.")})
        plain = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/a", "mode": "page"}]})
        linked = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/a", "mode": "page"}], "keep_links": True})

        assert "](" not in plain[0].text
        assert "[spec](https://ref.io/spec)" in linked[0].text


class TestParseWebsiteConfig:
    def test_fills_site_defaults_and_accepts_json(self):
        config = parse_website_config(
            '{"entries": [{"url": " https://x.io/ ", "mode": "site"}], "skip": ["", "https://x.io/a"]}'
        )

        assert config == {
            "entries": [{
                "url": "https://x.io/", "mode": "site", "max_pages": None, "path_prefix": "",
                "include_subdomains": False, "discovery": "auto", "sitemap_url": None,
            }],
            "skip": ["https://x.io/a"],
            "keep_links": False,
            "respect_robots": False,
        }

    def test_a_page_entry_keeps_only_its_url(self):
        config = parse_website_config({"entries": [{"url": "https://x.io/a", "max_pages": 9}]})

        assert config["entries"] == [{"url": "https://x.io/a", "mode": "page"}]

    def test_variants_of_one_page_are_one_entry(self):
        raw = {"entries": [
            {"url": "https://x.io/new", "mode": "page"},
            {"url": "https://x.io/new/", "mode": "page"},
            {"url": "https://www.x.io/new#a", "mode": "page"},
            {"url": "https://x.io/new", "mode": "site"},
            {"url": "https://x.io/other", "mode": "page"},
        ]}

        written = parse_website_config(raw)
        stored = parse_website_config(raw, enforce_page_cap=False)

        assert [(e["mode"], e["url"]) for e in written["entries"]] == [
            ("page", "https://x.io/new"), ("site", "https://x.io/new"), ("page", "https://x.io/other"),
        ]
        assert len(stored["entries"]) == 5

    def test_duplicates_do_not_count_toward_the_cap(self):
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 2
            config = parse_website_config({"entries": [
                {"url": "https://x.io/a"}, {"url": "https://x.io/a/"}, {"url": "https://x.io/b"},
            ]})

        assert [e["url"] for e in config["entries"]] == ["https://x.io/a", "https://x.io/b"]

    def test_an_address_without_a_scheme_gets_https(self):
        config = parse_website_config({
            "entries": [
                {"url": "x.io/docs", "mode": "page"},
                {"url": " y.io ", "mode": "site", "sitemap_url": "y.io/sitemap.xml"},
                {"url": "http://z.io/", "mode": "page"},
            ],
            "skip": ["y.io/old", "y.io/blog/*", "https://y.io/a"],
        })

        assert config["entries"][0] == {"url": "https://x.io/docs", "mode": "page"}
        assert config["entries"][1]["url"] == "https://y.io"
        assert config["entries"][1]["sitemap_url"] == "https://y.io/sitemap.xml"
        assert config["entries"][2]["url"] == "http://z.io/"
        assert config["skip"] == ["https://y.io/old", "https://y.io/blog/*", "https://y.io/a"]

    @pytest.mark.parametrize(
        "written, stored",
        [
            ("y.io:8080/c", "https://y.io:8080/c"),
            ("y.io:8080", "https://y.io:8080"),
            ("docs.y.io:443?lang=de", "https://docs.y.io:443?lang=de"),
            ("localhost:3000/docs", "https://localhost:3000/docs"),
            ("[::1]:8080/a", "https://[::1]:8080/a"),
            ("http://y.io:8080/c", "http://y.io:8080/c"),
            ("HTTPS://y.io/c", "HTTPS://y.io/c"),
        ],
    )
    def test_a_scheme_less_host_and_port_gets_https(self, written, stored):
        assert is_web_address(written)
        config = parse_website_config({"entries": [{"url": written, "mode": "page"}], "skip": [written]})

        assert config["entries"][0]["url"] == stored
        assert config["skip"] == [stored]

    @pytest.mark.parametrize(
        "url",
        ["mailto:team@y.io", "tel:911", "javascript:alert(1)", "ftp://y.io/a", "y.io:99999/c", "data:text/html,x"],
    )
    def test_other_schemes_are_still_not_web_addresses(self, url):
        assert not is_web_address(url)
        with pytest.raises(WebsiteConfigError) as caught:
            parse_website_config({"entries": [{"url": url, "mode": "page"}]})
        assert caught.value.code == "invalid_address"

    @pytest.mark.parametrize(
        "url",
        [
            "http://\x00/",
            "https://x.io/a\x00b",
            "https://x.io/a\tb",
            "https://x.io/\x7f",
            "exa mple.com",
            "https://exa mple.com/",
            "https://docs..example.com/",
            "https://.x.io/",
            "https://" + "a" * 64 + ".io/",
            "https://" + "ü" * 60 + ".de/",
            "https://alice:s3cret@x.io/a",
            "alice:s3cret@x.io/a",
            "https://alice@x.io/",
            "https://@x.io/",
        ],
    )
    def test_control_characters_bad_hosts_and_credentials_are_not_web_addresses(self, url):
        assert not is_web_address(url)
        with pytest.raises(WebsiteConfigError) as caught:
            parse_website_config({"entries": [{"url": url, "mode": "page"}]})
        assert caught.value.code == "invalid_address"

    @pytest.mark.parametrize(
        "url",
        ["https://x.io./a", "https://bücher.de/", "https://" + "a" * 63 + ".io/", "https://[::1]:8080/a",
         "https://x.io/a b", "https://x.io/?q=a@b"],
    )
    def test_ordinary_hosts_are_still_web_addresses(self, url):
        assert is_web_address(url)

    def test_a_long_run_of_dots_is_checked_in_linear_time(self):
        started = time.perf_counter()
        # A scheme of dots reaches the host:port check, which must not backtrack.
        is_web_address("a" + "." * 20000 + ":x")
        assert time.perf_counter() - started < 0.2

    def test_a_stored_scheme_less_site_still_has_a_host(self, web):
        web({"https://x.io/docs": page("Docs", links=["/docs/a"]), "https://x.io/docs/a": page("A")})

        docs = WebsiteLoader().load_data({"entries": [{"url": "x.io/docs", "mode": "site", "discovery": "links"}]})

        assert sorted(sources(docs)) == ["https://x.io/docs", "https://x.io/docs/a"]

    def test_a_stored_config_reads_past_the_write_limits(self):
        # Reads are lenient: a lowered WEB_MAX_PAGES, or a config that grew
        # past a limit, must not lock the source or break its listing.

        pages = [{"url": f"https://x.io/{i}", "mode": "page"} for i in range(3)]
        sites = [{"url": f"https://s{i}.io/", "mode": "site"} for i in range(website_loader.MAX_SITE_ENTRIES + 1)]
        rules = [f"https://x.io/p{i}" for i in range(website_loader.MAX_SKIP_RULES + 1)]
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 2
            config = parse_website_config({"entries": pages + sites, "skip": rules}, enforce_page_cap=False)

        assert len(config["entries"]) == 3 + len(sites)
        assert len(config["skip"]) == len(rules)


class TestWebsiteConfigErrors:
    """Each refusal carries a code and its numbers, for the API to hand the UI."""

    def _error(self, raw, **kwargs):
        with pytest.raises(WebsiteConfigError) as caught:
            parse_website_config(raw, **kwargs)
        assert isinstance(caught.value, ValueError)
        return caught.value

    def test_limits(self):
        one = [{"url": "https://x.io/", "mode": "site"}]
        sites = [{"url": f"https://s{i}.io/", "mode": "site"} for i in range(website_loader.MAX_SITE_ENTRIES + 1)]
        error = self._error({"entries": sites})
        assert (error.code, error.details) == ("site_limit", {"max_sites": website_loader.MAX_SITE_ENTRIES})
        assert str(error) == f"A website source holds up to {website_loader.MAX_SITE_ENTRIES} sites"

        rules = [f"https://x.io/p{i}" for i in range(website_loader.MAX_SKIP_RULES + 1)]
        error = self._error({"entries": one, "skip": rules})
        assert (error.code, error.details) == ("skip_limit", {"max_skip": website_loader.MAX_SKIP_RULES})
        assert "skip" in str(error)

        for raw in (
            {"entries": [{"url": "https://x.io/" + "a" * 2100, "mode": "page"}]},
            {"entries": [{"url": "https://x.io/", "mode": "site", "sitemap_url": "https://x.io/" + "a" * 2100}]},
            {"entries": one, "skip": ["https://x.io/" + "a" * 2100]},
        ):
            error = self._error(raw)
            assert (error.code, error.details) == ("url_too_long", {"max_length": website_loader.MAX_URL_LENGTH})
            if "skip" in raw:
                assert "skip" in str(error)

    @pytest.mark.parametrize("entries", [
        [{"url": f"https://x.io/{i}", "mode": "page"} for i in range(3)],
        [{"url": "https://x.io/a", "mode": "page"}, {"url": "https://x.io/", "mode": "site"},
         {"url": "https://y.io/", "mode": "site"}],
    ], ids=["pages", "pages-and-sites"])
    def test_page_limit(self, entries):
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 2
            assert len(parse_website_config({"entries": entries[:2]})["entries"]) == 2
            error = self._error({"entries": entries})
        assert (error.code, error.details) == ("page_limit", {"max_pages": 2})
        assert str(error) == "A website source holds up to 2 pages"

    @pytest.mark.parametrize("url", [
        "http://[x", "ftp://x.io/a", "javascript:alert(1)", "https://", "https://x.io:99999/",
    ], ids=["bad-ipv6", "ftp", "javascript", "missing-host", "bad-port"])
    @pytest.mark.parametrize("padding", ["", "  "], ids=["bare", "padded"])
    def test_invalid_address(self, url, padding):
        error = self._error({"entries": [{"url": f"{padding}{url}{padding}", "mode": "page"}]})

        assert (error.code, error.details) == ("invalid_address", {"url": url})

    def test_control_characters_in_a_skip_rule_or_path_are_refused_on_write(self):
        one = [{"url": "https://x.io/", "mode": "site"}]

        error = self._error({"entries": one, "skip": ["https://x.io/ok", "https://x.io/a\x00b/*"]})
        assert (error.code, error.details) == ("invalid_address", {"url": "https://x.io/a\x00b/*"})
        error = self._error({"entries": [{"url": "https://x.io/", "mode": "site", "path_prefix": "/do\x00cs"}]})
        assert error.code == "invalid_config"

    def test_an_address_nested_too_deep_is_refused_on_write(self):
        deep = "https://x.io" + "/a" * (MAX_PATH_SEGMENTS + 1)
        for raw in (
            {"entries": [{"url": deep, "mode": "page"}]},
            {"entries": [{"url": deep, "mode": "site"}]},
            {"entries": [{"url": "https://x.io/", "mode": "site", "sitemap_url": deep + ".xml"}]},
        ):
            error = self._error(raw)
            assert error.code == "invalid_address"
            assert error.details["url"].startswith("https://x.io/a/a")
        # A stored config still reads: its loads leave the page out.
        assert parse_website_config({"entries": [{"url": deep, "mode": "page"}]}, enforce_page_cap=False)
        ok = "https://x.io" + "/a" * MAX_PATH_SEGMENTS
        assert parse_website_config({"entries": [{"url": ok, "mode": "page"}]})["entries"][0]["url"] == ok

    @pytest.mark.parametrize("url", [
        "http://[x", "https://alice:s3cret@x.io/sitemap.xml",
    ], ids=["bad-ipv6", "credentials"])
    def test_invalid_sitemap_address(self, url):
        error = self._error({"entries": [{"url": "https://x.io/", "mode": "site", "sitemap_url": url}]})

        assert (error.code, error.details) == ("invalid_address", {"url": url})

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            "not json",
            [],
            {"entries": "x"},
            {"entries": []},
            {"entries": [{"mode": "page"}]},
            {"entries": [{"url": "https://x.io", "mode": "crawl"}]},
            {"entries": [{"url": "https://x.io", "mode": "site", "discovery": "magic"}]},
            {"entries": [{"url": "https://x.io", "mode": "site", "max_pages": 0}]},
            {"entries": [{"url": "https://x.io", "mode": "site", "max_pages": "50"}]},
            {"entries": [{"url": "https://x.io", "mode": "site", "max_pages": True}]},
        ],
        ids=["none", "bad-json", "list", "entries-string", "empty", "missing-url", "unknown-mode",
             "unknown-discovery", "zero-limit", "string-limit", "boolean-limit"],
    )
    def test_invalid_config(self, raw):
        error = self._error(raw)

        assert (error.code, error.details) == ("invalid_config", {})

    def test_a_long_path_prefix_is_refused(self):
        site = {"url": "https://x.io/", "mode": "site", "path_prefix": "/" + "a" * website_loader.MAX_URL_LENGTH}
        error = self._error({"entries": [site]})

        assert (error.code, error.details) == ("url_too_long", {"max_length": website_loader.MAX_URL_LENGTH})

    def test_a_site_limit_past_the_source_cap_is_cut_to_the_cap(self):
        # Cut, not refused: a site saved before the admin lowered the cap
        # must not block saving the source's settings, which can't edit it.
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 50

            config = parse_website_config({"entries": [{"url": "https://x.io/", "mode": "site", "max_pages": 10 ** 200}]})

        assert config["entries"][0]["max_pages"] == 50

    def test_a_stored_config_past_the_limits_still_reads(self):
        site = {
            "url": "https://x.io/", "mode": "site", "max_pages": 10 ** 6,
            "path_prefix": "/" + "a" * website_loader.MAX_URL_LENGTH,
        }
        config = website_loader.parse_website_config({"entries": [site]}, enforce_page_cap=False)

        assert config["entries"][0]["max_pages"] == 10 ** 6

    def test_a_stored_config_still_raises_typed_errors(self):
        error = self._error({"entries": [{"url": "http://[x", "mode": "page"}]}, enforce_page_cap=False)

        assert error.code == "invalid_address"


class TestWebsiteLoaderLenientRead:
    def test_a_lowered_cap_does_not_fail_the_load(self, web):
        web({f"https://x.io/{i}": page(f"P{i}") for i in range(3)})
        loader = WebsiteLoader()
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 2
            fake_settings.WEB_DEFAULT_PAGES = 2
            docs = loader.load_data({"entries": [{"url": f"https://x.io/{i}", "mode": "page"} for i in range(3)]})

        # The stored config still reads, but the cap holds: page entries are
        # taken in order and the cut is reported.
        assert sources(docs) == ["https://x.io/0", "https://x.io/1"]
        assert loader.report["pages"] == 2
        assert loader.report["limit_reached"] is True

    def test_control_characters_in_rules_and_paths_are_dropped(self):
        # PostgreSQL refuses a NUL in JSONB: a config carrying one failed its save with a 500.

        config = parse_website_config({
            "entries": [{"url": "https://x.io/", "mode": "site", "path_prefix": "/do\x00cs\x01"}],
            "skip": ["https://x.io/a\x00b", "https://x.io/ok", "https://x.io/c\x7f/*"],
        }, enforce_page_cap=False)

        assert config["entries"][0]["path_prefix"] == "/docs"
        assert config["skip"] == ["https://x.io/ok"]

    def test_a_nul_in_an_entry_address_is_refused_even_on_read(self):
        # No stored config can hold one, so only a save can bring it.

        for raw in (
            {"entries": [{"url": "https://x.io/a\x00b", "mode": "page"}]},
            {"entries": [{"url": "https://x.io/", "mode": "site", "sitemap_url": "https://x.io/s\x00.xml"}]},
        ):
            with pytest.raises(WebsiteConfigError) as caught:
                parse_website_config(raw, enforce_page_cap=False)
            assert caught.value.code == "invalid_address"


class TestRedirects:
    def test_a_page_entry_is_stored_under_the_address_it_redirects_to(self, web):
        web({"https://x.io/docs": (301, "/docs/"), "https://x.io/docs/": page("Real docs")})

        docs = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/docs", "mode": "page"}]})

        assert sources(docs) == ["https://x.io/docs/"]
        assert docs[0].extra_info["title"] == "Real docs"
        assert "Moved" not in docs[0].text

    def test_a_redirect_without_a_location_is_not_indexed(self, web):
        web({"https://x.io/docs": (302, "")})

        assert WebsiteLoader().load_data({"entries": [{"url": "https://x.io/docs", "mode": "page"}]}) == []

    def test_a_crawl_drops_a_page_that_redirects_out_of_scope(self, web):
        web({
            "https://x.io/docs/": page("Docs", links=["/docs/a", "/docs/b", "/docs/c"]),
            "https://x.io/docs/a": (301, "https://login.other.io/sso"),
            "https://login.other.io/sso": page("Sign in"),
            "https://x.io/docs/b": (301, "/blog/b"),
            "https://x.io/blog/b": page("Blog B"),
            "https://x.io/docs/c": (308, "/docs/c/"),
            "https://x.io/docs/c/": page("C"),
        })

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/docs/", "mode": "site", "discovery": "links", "path_prefix": "/docs"},
        ]})

        assert sources(docs) == ["https://x.io/docs/", "https://x.io/docs/c/"]

    def test_a_crawl_does_not_load_a_redirect_target_twice(self, web):
        fake = web({
            "https://x.io/": page("Home", links=["/old", "/new"]),
            "https://x.io/old": (301, "/new"),
            "https://x.io/new": page("New"),
        })

        docs = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        assert sources(docs) == ["https://x.io/", "https://x.io/new"]
        assert fake.fetched.count("https://x.io/new") == 1

    def test_a_meta_refresh_stub_is_a_redirect_not_a_page(self, web):
        # What mkdocs-redirects and jekyll-redirect-from leave at a moved page.
        stub = (
            "<!doctype html><html><head><title>Redirecting...</title><link rel='canonical' href='/new/'>"
            "<meta http-equiv='refresh' content='0; url=/new/'></head><body><h1>Redirecting...</h1>"
            "<a href='/new/'>Click here if you are not redirected.</a></body></html>"
        )
        web({
            "https://x.io/": page("Home", links=["/old/", "/new/", "/away/"]),
            "https://x.io/old/": (HTML, stub),
            "https://x.io/away/": (HTML, stub.replace("/new/", "https://other.io/")),
            "https://x.io/new/": page("New"),
        })

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "discovery": "links", "max_pages": 3},
        ]})

        assert sources(docs) == ["https://x.io/", "https://x.io/new/"]
        assert docs[1].extra_info["requested_urls"] == ["https://x.io/old/"]

    def test_a_skip_rule_applies_to_where_a_page_redirects(self, web):
        web({
            "https://x.io/sitemap.xml": urlset("https://x.io/a", "https://x.io/b"),
            "https://x.io/a": (301, "https://x.io/changelog"),
            "https://x.io/changelog": page("Changelog"),
            "https://x.io/b": page("B"),
        })

        docs = WebsiteLoader().load_data({
            "entries": [{"url": "https://x.io/", "mode": "site", "sitemap_url": "https://x.io/sitemap.xml"}],
            "skip": ["https://x.io/changelog"],
        })

        assert sources(docs) == ["https://x.io/b"]

    def test_robots_and_sitemaps_follow_redirects(self, web):
        web({
            "http://x.io/robots.txt": (301, "https://x.io/robots.txt"),
            "https://x.io/robots.txt": robots("http://x.io/sitemap.xml"),
            "http://x.io/sitemap.xml": (301, "https://x.io/sitemap.xml"),
            "https://x.io/sitemap.xml": urlset("https://x.io/a"),
            "https://x.io/a": page("A"),
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "http://x.io/", "mode": "site"}]})

        assert sources(docs) == ["https://x.io/a"]
        assert loader.report["sites"][0]["found_with"] == "sitemap"

    def test_a_start_page_that_redirects_into_scope_counts_toward_the_limit(self, web):
        # Start at / with Stay under /docs: / redirects into /docs/ and is kept.
        web({
            "https://x.io/": (301, "/docs/"),
            "https://x.io/docs/": page("Docs", links=["/docs/a", "/docs/b", "/docs/c"]),
            "https://x.io/docs/a": page("A"),
            "https://x.io/docs/b": page("B"),
            "https://x.io/docs/c": page("C"),
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "discovery": "links", "path_prefix": "/docs", "max_pages": 2},
        ]})

        assert sources(docs) == ["https://x.io/docs/", "https://x.io/docs/a"]
        assert loader.report["sites"][0]["limit_reached"] is True

    def test_a_start_page_redirect_cannot_pass_the_source_cap(self, web):
        sites = {
            "https://x.io/": (301, "/docs/"),
            "https://x.io/docs/": page("Docs", links=[f"/docs/p{i}" for i in range(10)]),
        }
        sites.update({f"https://x.io/docs/p{i}": page(f"P{i}") for i in range(10)})
        web(sites)

        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 3
            fake_settings.WEB_DEFAULT_PAGES = 3
            docs = WebsiteLoader().load_data({"entries": [
                {"url": "https://x.io/", "mode": "site", "discovery": "links", "path_prefix": "/docs"},
            ]})

        assert len(docs) == 3

    def test_links_already_reached_by_a_redirect_are_not_left_over(self, web):
        web({
            "https://x.io/": page("Home", links=["/a", "/b"]),
            "https://x.io/a": (301, "/b"),
            "https://x.io/b": page("B"),
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "discovery": "links", "max_pages": 2},
        ]})

        assert sources(docs) == ["https://x.io/", "https://x.io/b"]
        assert loader.report["limit_reached"] is False

    def test_a_www_redirect_cannot_bypass_a_section_skip(self, web):
        # page_key ignores www., but a section rule names its host exactly.
        web({
            "https://x.io/": page("Home", links=["/docs/a", "/docs/b"]),
            "https://x.io/docs/a": (301, "https://www.x.io/docs/a"),
            "https://www.x.io/docs/a": page("Secret A"),
            "https://x.io/docs/b": page("B"),
        })

        docs = WebsiteLoader().load_data({
            "entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}],
            "skip": ["https://www.x.io/docs/*"],
        })

        assert sources(docs) == ["https://x.io/", "https://x.io/docs/b"]

    def test_a_redirected_page_names_the_address_it_was_asked_under(self, web):
        web({
            "https://x.io/old": (301, "/new"),
            "https://x.io/new": page("New"),
            "https://x.io/same": page("Same"),
            "https://x.io/sitemap.xml": urlset("https://x.io/moved", "https://x.io/kept"),
            "https://x.io/moved": (301, "/landed"),
            "https://x.io/landed": page("Landed"),
            "https://x.io/kept": page("Kept"),
            "https://y.io/": page("Y", links=["/hop"]),
            "https://y.io/hop": (302, "/target"),
            "https://y.io/target": page("Target"),
        })

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/old", "mode": "page"},
            {"url": "https://x.io/same", "mode": "page"},
            {"url": "https://x.io/", "mode": "site", "sitemap_url": "https://x.io/sitemap.xml"},
            {"url": "https://y.io/", "mode": "site", "discovery": "links"},
        ]})

        requested = {d.extra_info["source"]: d.extra_info["requested_urls"] for d in docs}
        assert requested == {
            "https://x.io/new": ["https://x.io/old"],
            "https://x.io/same": [],
            "https://x.io/landed": ["https://x.io/moved"],
            "https://x.io/kept": [],
            "https://y.io/": [],
            "https://y.io/target": ["https://y.io/hop"],
        }
        # Only the list: the singular ``requested_url`` is never written.
        assert not any("requested_url" in d.extra_info for d in docs)

    def test_every_page_lists_the_other_addresses_that_led_to_it(self, web):
        web({
            "https://x.io/old": (301, "/new"),
            "https://x.io/new": page("New"),
            "https://x.io/same": page("Same"),
            "https://x.io/plain": (301, "https://www.x.io/plain"),
            "https://www.x.io/plain": page("Plain"),
        })

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/old"}, {"url": "https://x.io/same"}, {"url": "https://x.io/plain"},
        ]})

        info = {d.extra_info["source"]: d.extra_info for d in docs}
        assert info["https://x.io/new"]["requested_urls"] == ["https://x.io/old"]
        assert info["https://x.io/same"]["requested_urls"] == []
        # Another spelling of the page itself (www.) is no other address.
        assert info["https://www.x.io/plain"]["requested_urls"] == []

    @pytest.mark.parametrize("order", [["old-a", "old-b"], ["old-b", "old-a"]])
    def test_page_entries_that_redirect_to_one_page_are_all_kept(self, web, order):
        web({
            "https://x.io/old-a": (301, "/new"),
            "https://x.io/old-b": (301, "/new"),
            "https://x.io/new": page("New"),
            "https://x.io/other": page("Other"),
        })

        docs = WebsiteLoader().load_data({"entries": [{"url": f"https://x.io/{p}"} for p in [*order, "other"]]})

        assert sources(docs) == ["https://x.io/new", "https://x.io/other"]
        assert docs[0].extra_info["requested_urls"] == [f"https://x.io/{p}" for p in order]

    @pytest.mark.parametrize("order", [["new", "old-a"], ["old-a", "new"]])
    def test_a_page_entry_and_one_that_redirects_to_it(self, web, order):
        web({"https://x.io/old-a": (301, "/new"), "https://x.io/new": page("New")})

        docs = WebsiteLoader().load_data({"entries": [{"url": f"https://x.io/{p}"} for p in order]})

        assert sources(docs) == ["https://x.io/new"]
        assert docs[0].extra_info["requested_urls"] == ["https://x.io/old-a"]

    @pytest.mark.parametrize("links", [["/old-a", "/new"], ["/new", "/old-a"]])
    def test_a_crawl_keeps_a_link_that_redirects_to_a_page_it_has(self, web, links):
        web({
            "https://x.io/": page("Home", links=links),
            "https://x.io/old-a": (301, "/new"),
            "https://x.io/new": page("New"),
        })

        docs = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        info = {d.extra_info["source"]: d.extra_info for d in docs}
        assert set(info) == {"https://x.io/", "https://x.io/new"}
        assert info["https://x.io/new"]["requested_urls"] == ["https://x.io/old-a"]

    @pytest.mark.parametrize("listed", [["old-a", "new"], ["new", "old-a"]])
    def test_a_sitemap_keeps_an_entry_that_redirects_to_a_page_it_has(self, web, listed):
        web({
            "https://x.io/sitemap.xml": urlset(*(f"https://x.io/{p}" for p in listed)),
            "https://x.io/old-a": (301, "/new"),
            "https://x.io/new": page("New"),
        })

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "sitemap_url": "https://x.io/sitemap.xml"},
        ]})

        assert sources(docs) == ["https://x.io/new"]
        assert docs[0].extra_info["requested_urls"] == ["https://x.io/old-a"]

    def test_a_site_page_that_redirects_to_a_page_entry_joins_it(self, web):
        web({
            "https://x.io/": page("Home", links=["/old-a"]),
            "https://x.io/old-a": (301, "/new"),
            "https://x.io/new": page("New"),
        })

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/new"}, {"url": "https://x.io/", "mode": "site", "discovery": "links"},
        ]})

        info = {d.extra_info["source"]: d.extra_info for d in docs}
        assert info["https://x.io/new"]["requested_urls"] == ["https://x.io/old-a"]
        assert info["https://x.io/"]["requested_urls"] == []

    def test_a_relative_robots_sitemap_line_is_resolved(self, web):
        web({"https://x.io/robots.txt": robots("/maps/sitemap.xml", "https://x.io/other.xml")})

        assert discover_sitemaps("https://x.io/docs/") == ["https://x.io/maps/sitemap.xml", "https://x.io/other.xml"]


class TestWebsiteLoaderDedupe:
    def test_sitemap_duplicates_and_variants_do_not_use_up_the_limit(self, web):
        fake = web({
            "https://x.io/sitemap.xml": urlset(
                "https://x.io/p0", "https://x.io/p0", "https://x.io/p0/", "https://x.io/p1",
                "https://x.io/p1#x", "https://www.x.io/p1", "https://x.io/p2", "https://x.io/p3",
            ),
            **{f"https://x.io/p{i}": page(f"P{i}") for i in range(4)},
        })
        loader = WebsiteLoader()
        docs = loader.load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "sitemap_url": "https://x.io/sitemap.xml", "max_pages": 4},
        ]})

        assert sources(docs) == [f"https://x.io/p{i}" for i in range(4)]
        assert loader.report["sites"][0]["limit_reached"] is False
        assert [u for u in fake.fetched if "/p" in u] == [f"https://x.io/p{i}" for i in range(4)]

    def test_a_site_reports_only_the_pages_it_added(self, web):
        web({
            "https://x.io/sitemap.xml": urlset("https://x.io/a", "https://x.io/b"),
            "https://x.io/a": page("A"),
            "https://x.io/b": page("B"),
        })
        loader = WebsiteLoader()
        docs = loader.load_data({"entries": [
            {"url": "https://x.io/a", "mode": "page"},
            {"url": "https://x.io/", "mode": "site", "sitemap_url": "https://x.io/sitemap.xml"},
        ]})

        assert sources(docs) == ["https://x.io/a", "https://x.io/b"]
        assert loader.report["pages"] == 2
        assert loader.report["sites"][0]["pages"] == 1

    def test_the_same_path_on_another_port_is_another_page(self, web):
        web({"https://x.io/guide": page("Prod guide"), "https://x.io:8443/guide": page("Staging guide")})
        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/guide", "mode": "page"},
            {"url": "https://x.io:8443/guide", "mode": "page"},
        ]})

        assert sources(docs) == ["https://x.io/guide", "https://x.io:8443/guide"]


class TestPlainTextPages:
    def test_a_plain_text_page_entry_ingests(self, web):
        web({
            "https://x.io/llms.txt": ("text/plain; charset=utf-8", "# X\n\nX is a product.\n"),
            "https://x.io/api.json": ("application/json", '{"version": 2}'),
        })
        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/llms.txt", "mode": "page"},
            {"url": "https://x.io/api.json", "mode": "page"},
        ]})

        assert sources(docs) == ["https://x.io/llms.txt", "https://x.io/api.json"]
        assert docs[0].text == "# X\n\nX is a product."

    def test_a_crawl_keeps_plain_text_but_follows_no_links_from_it(self, web):
        fake = web({
            "https://x.io/": page("Home", links=["/notes.md", "/data.json"]),
            "https://x.io/notes.md": ("text/markdown", "# Notes\n\n<a href='/hidden'>hidden</a> and [x](/other)\n"),
            "https://x.io/data.json": ("application/json", '{"a": 1}'),
            "https://x.io/hidden": page("Hidden"),
            "https://x.io/other": page("Other"),
        })
        docs = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        assert sorted(sources(docs)) == ["https://x.io/", "https://x.io/notes.md"]
        assert "https://x.io/hidden" not in fake.fetched
        assert "https://x.io/other" not in fake.fetched


class TestBoundedFetching:
    def test_a_page_is_read_only_up_to_the_markup_cap(self, web):
        filler = "<p>" + "word " * 200 + "</p>"
        fake = web({
            "https://x.io/": page("Home", body=filler + "<a href='/late'>late</a>"),
            "https://x.io/late": page("Late"),
        })
        with patch("docsgpt.parser.remote.page_content.settings") as fake_settings:
            fake_settings.MARKUP_MAX_BYTES = 300
            docs = WebsiteLoader().load_data(
                {"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]}
            )

        # The link sits past the cap, so the crawl never sees it.
        assert sources(docs) == ["https://x.io/"]
        assert fake.limits["https://x.io/"] == (301, True)
        assert "https://x.io/late" not in fake.fetched

    def test_robots_and_sitemaps_are_size_capped(self, web):
        fake = web({
            "https://x.io/robots.txt": robots("https://x.io/sitemap.xml"),
            "https://x.io/sitemap.xml": urlset("https://x.io/p"),
            "https://x.io/p": page("P"),
        })
        WebsiteLoader().load_data({"entries": [{"url": "https://x.io/", "mode": "site"}]})

        robots_cap, _ = fake.limits["https://x.io/robots.txt"]
        assert robots_cap <= 512 * 1024
        assert fake.limits["https://x.io/sitemap.xml"] == (MAX_SITEMAP_BYTES, False)

    def test_every_fetch_sends_the_same_browser_headers(self, web):
        # Sites that refuse python-requests' User-Agent refused the crawl and
        # sitemap fetches while serving the page entries.

        fake = web({
            "https://x.io/robots.txt": robots("https://x.io/sitemap.xml"),
            "https://x.io/sitemap.xml": urlset("https://x.io/p"),
            "https://x.io/p": page("P"),
            "https://y.io/": page("Y", links=["/a"]),
            "https://y.io/a": page("A"),
            "https://z.io/page": page("Z"),
        })
        WebsiteLoader().load_data({"entries": [
            {"url": "https://z.io/page", "mode": "page"},
            {"url": "https://x.io/", "mode": "site"},
            {"url": "https://y.io/", "mode": "site", "discovery": "links"},
        ]})

        assert {"https://z.io/page", "https://x.io/robots.txt", "https://x.io/p", "https://y.io/a"} <= set(fake.headers)
        assert all(sent == PAGE_HEADERS for sent in fake.headers.values())
        assert PAGE_HEADERS["User-Agent"].startswith("Mozilla/")

    def test_an_oversized_sitemap_is_skipped(self, web):
        with patch("docsgpt.parser.remote.sitemap_loader.MAX_SITEMAP_BYTES", 50):
            web({
                "https://x.io/robots.txt": robots("https://x.io/sitemap.xml"),
                "https://x.io/sitemap.xml": urlset("https://x.io/p", "https://x.io/q"),
                "https://x.io/": page("Home"),
            })
            loader = WebsiteLoader()
            docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site"}]})

        # No usable sitemap: Automatic falls back to following links.
        assert loader.report["sites"][0]["found_with"] == "links"
        assert sources(docs) == ["https://x.io/"]

    def test_robots_sitemap_lines_are_capped(self, web):
        listed = [f"https://x.io/s{i}.xml" for i in range(MAX_ROBOTS_SITEMAPS + 5)]
        web({"https://x.io/robots.txt": robots(*listed)})

        assert discover_sitemaps("https://x.io/") == listed[:MAX_ROBOTS_SITEMAPS]

    @staticmethod
    def _slow_web(web, sites, seconds_per_fetch):
        """A fake web whose every fetch moves a fake clock on; returns it and the clock patches."""
        clock = [0.0]
        fake = web(sites)
        real = fake.__call__

        def slow(url, **kwargs):
            clock[0] += seconds_per_fetch
            return real(url, **kwargs)

        stack = ExitStack()
        stack.enter_context(patch("docsgpt.parser.remote.page_content.pinned_fetch_bytes", slow))
        for module in ("page_content", "website_loader"):
            timer = stack.enter_context(patch(f"docsgpt.parser.remote.{module}.time"))
            timer.monotonic.side_effect = lambda: clock[0]
        return fake, stack

    def test_addresses_nested_too_deep_or_too_long_are_never_fetched(self, web):
        # A tree a thousand folders deep broke every recursive walk of it.

        deep = "/a" * 1100
        too_many = "/b" * (MAX_PATH_SEGMENTS + 1)
        long = "/" + "c" * MAX_URL_LENGTH
        fake = web({
            "https://x.io/": page("Home", links=["/guide", deep, too_many, long, "/hop"]),
            "https://x.io/guide": page("Guide"),
            "https://x.io/hop": (301, deep),
            "https://y.io/robots.txt": robots("https://y.io/sitemap.xml"),
            "https://y.io/sitemap.xml": urlset("https://y.io/p", "https://y.io" + deep),
            "https://y.io/p": page("P"),
            "https://z.io" + deep: page("Z"),
        })

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://z.io" + deep, "mode": "page"},
            {"url": "https://x.io/", "mode": "site", "discovery": "links"},
            {"url": "https://y.io/", "mode": "site"},
        ]})

        assert sources(docs) == ["https://x.io/", "https://x.io/guide", "https://y.io/p"]
        assert not any(url.endswith("/a/a") or url.endswith("/b/b") or "ccc" in url for url in fake.fetched)

    def test_the_url_limits(self):
        # The crawl, the sitemap walk, page entries and redirects all check
        # them; a scope doesn't, so a stored page past them can still be skipped.

        assert within_url_limits("https://x.io" + "/a" * MAX_PATH_SEGMENTS)
        assert not within_url_limits("https://x.io" + "/a" * (MAX_PATH_SEGMENTS + 1))
        assert not within_url_limits("https://x.io/" + "a" * 2100)
        assert SiteScope("https://x.io/").accepts("https://x.io" + "/a" * (MAX_PATH_SEGMENTS + 1))

    def test_a_tarpit_site_is_cut_off_at_the_load_deadline(self, web):
        links = [f"/p{i}" for i in range(20)]
        sites = {"https://x.io/": page("Home", links=links)}
        sites.update({f"https://x.io{link}": page(link) for link in links})
        fake, stack = self._slow_web(web, sites, 10)
        loader = WebsiteLoader()
        with stack, patch.object(website_loader, "load_deadline_for", return_value=25):
            docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        # Fetches start at 0, 10 and 20 seconds; the one due at 30 is past the deadline.
        assert sources(docs) == ["https://x.io/", "https://x.io/p0", "https://x.io/p1"]
        assert len(fake.fetched) == 3
        assert loader.report["limit_reached"] is True
        assert loader.report["sites"][0]["limit_reached"] is True

    def test_page_entries_past_the_load_deadline_are_left_out(self, web):
        sites = {f"https://x.io/{name}": page(name) for name in "abcd"}
        _, stack = self._slow_web(web, sites, 10)
        loader = WebsiteLoader()
        with stack, patch.object(website_loader, "load_deadline_for", return_value=15):
            docs = loader.load_data({"entries": [
                {"url": f"https://x.io/{name}", "mode": "page"} for name in "abcd"
            ] + [{"url": "https://y.io/", "mode": "site"}]})

        assert sources(docs) == ["https://x.io/a", "https://x.io/b"]
        assert loader.report["limit_reached"] is True
        assert loader.report["sites"] == [
            {
                **SITE_SETTINGS, "url": "https://y.io/", "found_with": None, "pages": 0, "limit_reached": True,
                "robots_skipped": 0,
            },
        ]

    def test_what_the_load_deadline_left_out_is_kept_by_a_sync(self, web):
        # Out of time is not gone: the late page entries are failed, the site unlisted.
        sites = {f"https://x.io/{name}": page(name) for name in "abcd"}
        _, stack = self._slow_web(web, sites, 10)
        loader = WebsiteLoader()
        with stack, patch.object(website_loader, "load_deadline_for", return_value=15):
            loader.load_data({"entries": [
                {"url": f"https://x.io/{name}", "mode": "page"} for name in "abcd"
            ] + [{"url": "https://y.io/", "mode": "site"}]})

        assert list(loader.fetch_failed) == ["https://x.io/c", "https://x.io/d"]
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://y.io/guide")

    def test_a_crawl_cut_off_at_the_load_deadline_vouches_for_no_unreached_page(self, web):
        links = [f"/p{i}" for i in range(5)]
        sites = {"https://x.io/": page("Home", links=links)}
        sites.update({f"https://x.io{link}": page(link) for link in links})
        _, stack = self._slow_web(web, sites, 10)
        loader = WebsiteLoader()
        with stack, patch.object(website_loader, "load_deadline_for", return_value=25):
            loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/p4")

    def test_the_load_deadline_grows_with_the_page_cap(self):
        assert load_deadline_for(1) < load_deadline_for(100) < load_deadline_for(1000)
        # A default source (100 pages) is cut off well before a tarpit's hours.
        assert load_deadline_for(100) <= 30 * 60

    def test_dead_sites_share_one_fetch_budget(self, web):
        # Every site lists pages that aren't HTML: no documents, so a budget
        # that only shrinks for documents would let each site fetch its fill.

        sites = {}
        entries = []
        for i in range(20):
            host = f"https://h{i}.io"
            sites[f"{host}/robots.txt"] = robots(f"{host}/sitemap.xml")
            sites[f"{host}/sitemap.xml"] = urlset(*[f"{host}/f{j}.pdf" for j in range(10)])
            sites.update({f"{host}/f{j}.pdf": ("application/pdf", b"%PDF-1.4") for j in range(10)})
            entries.append({"url": f"{host}/", "mode": "site", "discovery": "sitemap"})
        fake = web(sites)
        loader = WebsiteLoader()
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 5
            fake_settings.WEB_DEFAULT_PAGES = 5
            docs = loader.load_data({"entries": entries})

        assert docs == []
        assert len(fake.fetched) <= website_loader.fetch_budget_for(5)
        assert len(fake.fetched) < 20 * 7
        assert loader.report["sites"][-1]["limit_reached"] is True

    def test_child_sitemaps_per_walk_are_capped(self, web):
        children = [f"https://x.io/c{i}.xml" for i in range(MAX_SITEMAPS_PER_WALK + 30)]
        sites = {"https://x.io/index.xml": index(*children)}
        # Empty children: the page budget never stops the walk on its own.
        sites.update({child: urlset() for child in children})
        fake = web(sites)

        SitemapLoader(limit=100).collect_urls(["https://x.io/index.xml"])

        assert len(fake.fetched) == MAX_SITEMAPS_PER_WALK

    def test_a_nested_entry_that_is_not_a_sitemap_is_not_a_page(self, web):
        # A hostile index lists pages as child sitemaps: they must not reach
        # the source past scope and skips.
        web({
            "https://x.io/robots.txt": robots("https://x.io/sitemap.xml"),
            "https://x.io/sitemap.xml": index("https://evil.io/page", "https://x.io/skipped", "https://x.io/s0.xml"),
            "https://evil.io/page": page("Evil"),
            "https://x.io/skipped": page("Skipped"),
            "https://x.io/s0.xml": urlset("https://x.io/ok"),
            "https://x.io/ok": page("OK"),
        })
        docs = WebsiteLoader().load_data({
            "entries": [{"url": "https://x.io/", "mode": "site"}],
            "skip": ["https://x.io/skipped"],
        })

        assert sources(docs) == ["https://x.io/ok"]


class TestUnencodableHosts:
    """A host with an empty or overlong label skips its page instead of failing the load."""

    BAD = ["https://docs..example.com/x", "https://" + "a" * 64 + ".x.io/p"]

    @pytest.fixture
    def idna_web(self):
        def install(sites):
            def resolve(host):
                host.encode("idna")  # what socket.gethostbyname does first
                return "93.184.216.34"

            fake = FakeWeb(sites)
            stack.enter_context(patch("docsgpt.parser.remote.page_content.pinned_fetch_bytes", fake))
            stack.enter_context(patch("docsgpt.core.url_validation.socket.gethostbyname", side_effect=resolve))
            return fake

        with ExitStack() as stack:
            yield install

    def test_page_entries(self, idna_web):
        idna_web({"https://x.io/a": page("A"), "https://x.io/b": page("B")})

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/a"}, *({"url": url} for url in self.BAD), {"url": "https://x.io/b"},
        ]})

        assert sources(docs) == ["https://x.io/a", "https://x.io/b"]

    def test_a_sitemap_entry(self, idna_web):
        idna_web({
            "https://x.io/sitemap.xml": urlset("https://x.io/a", *self.BAD, "https://x.io/b"),
            "https://x.io/a": page("A"),
            "https://x.io/b": page("B"),
        })

        docs = WebsiteLoader().load_data({"entries": [{
            "url": "https://x.io/", "mode": "site", "include_subdomains": True,
            "sitemap_url": "https://x.io/sitemap.xml",
        }]})

        assert sources(docs) == ["https://x.io/a", "https://x.io/b"]

    def test_a_crawl_that_starts_on_one(self, idna_web):
        idna_web({})

        assert CrawlerLoader(lambda url: True).load_data("https://docs..example.com/") == []

    def test_a_crawled_link_to_one(self, idna_web):
        idna_web({
            "https://x.io/": page("Home", links=[*self.BAD, "/b"]),
            "https://x.io/b": page("B"),
        })

        docs = CrawlerLoader(lambda url: True).load_data("https://x.io/")

        assert sources(docs) == ["https://x.io/", "https://x.io/b"]


class TestCredentialedLinks:
    """A discovered address with ``user:password@`` is never fetched or stored."""

    CREDENTIALED = "https://alice:s3cret@x.io/private"

    def test_a_crawl_skips_a_link_with_credentials(self, web):
        fake = web({
            "https://x.io/": page("Home", links=[self.CREDENTIALED, "/b"]),
            "https://x.io/b": page("B"),
            self.CREDENTIALED: page("Private"),
        })

        # It doesn't use up the page limit either.
        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "discovery": "links", "max_pages": 2},
        ]})

        assert sources(docs) == ["https://x.io/", "https://x.io/b"]
        assert self.CREDENTIALED not in fake.fetched

    def test_a_sitemap_skips_an_entry_with_credentials(self, web):
        fake = web({
            "https://x.io/sitemap.xml": urlset(self.CREDENTIALED, "https://x.io/b"),
            "https://x.io/b": page("B"),
            self.CREDENTIALED: page("Private"),
        })

        docs = WebsiteLoader().load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "sitemap_url": "https://x.io/sitemap.xml", "max_pages": 1},
        ]})

        assert sources(docs) == ["https://x.io/b"]
        assert self.CREDENTIALED not in fake.fetched

    def test_a_redirect_to_an_address_with_credentials_is_not_stored(self, web):
        web({
            "https://x.io/a": (302, self.CREDENTIALED),
            self.CREDENTIALED: page("Private"),
            "https://x.io/b": page("B"),
        })

        docs = WebsiteLoader().load_data({"entries": [{"url": "https://x.io/a"}, {"url": "https://x.io/b"}]})

        assert sources(docs) == ["https://x.io/b"]
        assert not any("s3cret" in str(doc.extra_info) for doc in docs)


class TestMenuOnlyStartPage:
    NAV = "<nav><ul><li><a href='/docs/a'>Guide A</a></li><li><a href='/docs/b'>Guide B</a></li></ul></nav>"

    @pytest.mark.parametrize("discovery", ["links", "auto"])
    def test_a_site_whose_start_page_is_only_a_menu_finds_its_pages(self, web, discovery):
        web({
            "https://x.io/": (HTML, f"<html><body>{self.NAV}</body></html>"),
            "https://x.io/docs/a": page("Guide A"),
            "https://x.io/docs/b": page("Guide B"),
        })

        loader = WebsiteLoader()
        docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": discovery}]})

        assert sources(docs) == ["https://x.io/docs/a", "https://x.io/docs/b"]
        assert loader.report["sites"][0]["found_with"] == "links"


class TestDiscoveryGuard:
    def test_discovery_on_a_blocked_address_fetches_nothing(self):
        # The pinned fetch refuses a private address itself: no DNS, no request.
        assert discover_sitemaps("http://127.0.0.1/") == []
        assert discover_sitemaps("http://169.254.169.254/") == []


class TestFetchFailuresAreReported:
    """A sync keeps what a failed fetch would otherwise drop; a 404 or 410 says the page is gone."""

    UNAVAILABLE = (503, "")

    def test_a_page_entry_that_fails_is_reported_and_one_that_is_gone_is_not(self, web):
        web({"https://x.io/ok": page("Ok"), "https://x.io/down": self.UNAVAILABLE})
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [
            {"url": "https://x.io/ok", "mode": "page"},
            {"url": "https://x.io/down", "mode": "page"},
            {"url": "https://x.io/gone", "mode": "page"},
        ]})

        assert sources(docs) == ["https://x.io/ok"]
        assert list(loader.fetch_failed) == ["https://x.io/down"]
        assert "503" in loader.fetch_failed["https://x.io/down"]
        assert loader.incomplete_scopes == []

    def test_a_sitemap_page_that_fails_is_reported(self, web):
        web({
            "https://x.io/sitemap.xml": urlset("https://x.io/a", "https://x.io/down", "https://x.io/gone"),
            "https://x.io/a": page("A"),
            "https://x.io/down": self.UNAVAILABLE,
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "https://x.io/sitemap.xml", "mode": "site"}]})

        assert sources(docs) == ["https://x.io/a"]
        assert list(loader.fetch_failed) == ["https://x.io/down"]
        # The sitemap was read whole: a page it no longer lists is gone.
        assert loader.incomplete_scopes == []

    def test_a_sitemap_that_could_not_be_read_whole_vouches_for_no_unlisted_page(self, web):
        web({
            "https://x.io/sitemap.xml": index("https://x.io/sitemap-1.xml", "https://x.io/sitemap-2.xml"),
            "https://x.io/sitemap-1.xml": urlset("https://x.io/a"),
            "https://x.io/sitemap-2.xml": self.UNAVAILABLE,
            "https://x.io/a": page("A"),
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "https://x.io/sitemap.xml", "mode": "site"}]})

        assert sources(docs) == ["https://x.io/a"]
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/b")

    def test_a_crawled_page_that_fails_is_reported(self, web):
        web({
            "https://x.io/": page("Home", links=["/a", "/down"]),
            "https://x.io/a": page("A"),
            "https://x.io/down": self.UNAVAILABLE,
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        assert sources(docs) == ["https://x.io/", "https://x.io/a"]
        assert list(loader.fetch_failed) == ["https://x.io/down"]
        # The links of the page that failed were never followed.
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/down/deeper")

    @pytest.mark.parametrize("refusal", [(401, ""), (403, ""), UnsafeUserUrlError("blocked address 10.0.0.5")])
    def test_a_crawled_link_that_is_refused_does_not_hold_back_the_rest_of_the_site(self, web, refusal):
        # A refusal says what is there; it is no reason to keep every page the crawl no longer reaches.
        web({
            "https://x.io/": page("Home", links=["/a", "/private"]),
            "https://x.io/a": page("A"),
            "https://x.io/private": refusal,
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        assert sources(docs) == ["https://x.io/", "https://x.io/a"]
        # The refused page itself is still kept.
        assert list(loader.fetch_failed) == ["https://x.io/private"]
        assert loader.incomplete_scopes == []

    @pytest.mark.parametrize("failure", [(429, ""), requests.Timeout("read timed out")])
    def test_a_crawled_link_that_may_answer_next_time_still_holds_back_the_site(self, web, failure):
        web({
            "https://x.io/": page("Home", links=["/a", "/busy"]),
            "https://x.io/a": page("A"),
            "https://x.io/busy": failure,
        })
        loader = WebsiteLoader()

        loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        assert list(loader.fetch_failed) == ["https://x.io/busy"]
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/busy/deeper")

    def test_a_crawl_with_no_failure_vouches_for_what_it_did_not_reach(self, web):
        web({"https://x.io/": page("Home", links=["/a", "/gone"]), "https://x.io/a": page("A")})
        loader = WebsiteLoader()

        loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        assert loader.fetch_failed == {} and loader.incomplete_scopes == []

    def test_a_site_whose_start_page_fails_vouches_for_none_of_its_pages(self, web):
        # Nothing of the site was read, so nothing of it can be said to be gone.
        web({"https://x.io/": self.UNAVAILABLE, "https://y.io/": page("Other")})
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [
            {"url": "https://x.io/", "mode": "site", "discovery": "links"},
            {"url": "https://y.io/", "mode": "page"},
        ]})

        assert sources(docs) == ["https://y.io/"]
        assert len(loader.incomplete_scopes) == 1
        assert loader.incomplete_scopes[0]("https://x.io/guide/setup")
        assert not loader.incomplete_scopes[0]("https://y.io/")

    def test_a_child_sitemap_whose_host_does_not_resolve_vouches_for_no_unlisted_page(self, web):
        web({
            "https://x.io/sitemap.xml": index("https://x.io/sitemap-1.xml", "https://cdn.x.io/sitemap-2.xml"),
            "https://x.io/sitemap-1.xml": urlset("https://x.io/a"),
            "https://cdn.x.io/sitemap-2.xml": UnresolvableHostError("could not resolve hostname 'cdn.x.io'"),
            "https://x.io/a": page("A"),
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "https://x.io/sitemap.xml", "mode": "site"}]})

        assert sources(docs) == ["https://x.io/a"]
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/b")

    def test_a_child_sitemap_refused_as_unsafe_is_not_a_failed_listing(self, web):
        # The address is refused by policy, not unreachable for now: what it would list is not on the site.
        web({
            "https://x.io/sitemap.xml": index("https://x.io/sitemap-1.xml", "https://x.io/internal.xml"),
            "https://x.io/sitemap-1.xml": urlset("https://x.io/a"),
            "https://x.io/internal.xml": UnsafeUserUrlError("hostname 'x.io' resolves to blocked address 10.0.0.5"),
            "https://x.io/a": page("A"),
        })
        loader = WebsiteLoader()

        loader.load_data({"entries": [{"url": "https://x.io/sitemap.xml", "mode": "site"}]})

        assert loader.incomplete_scopes == []

    def test_a_sitemap_cut_off_part_way_vouches_for_no_unlisted_page(self, web):
        body = (
            '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>https://x.io/a</loc></url><url><loc>https://x.io/b"
        )
        web({"https://x.io/sitemap.xml": (XML, body), "https://x.io/a": page("A")})
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "https://x.io/sitemap.xml", "mode": "site"}]})

        assert sources(docs) == ["https://x.io/a"]
        assert len(loader.incomplete_scopes) == 1

    def test_a_sitemap_whose_fetch_budget_ran_out_vouches_for_no_unfetched_page(self, web):
        web({
            "https://x.io/sitemap.xml": urlset("https://x.io/a", "https://x.io/b", "https://x.io/c"),
            **{f"https://x.io/{name}": page(name) for name in "abc"},
        })
        loader = WebsiteLoader()
        # The sitemap, a and b.
        with patch.object(website_loader, "fetch_budget_for", return_value=3):
            docs = loader.load_data({"entries": [{"url": "https://x.io/sitemap.xml", "mode": "site"}]})

        assert sources(docs) == ["https://x.io/a", "https://x.io/b"]
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/c")

    def test_a_crawl_whose_fetch_budget_ran_out_vouches_for_no_unreached_page(self, web):
        web({
            "https://x.io/": page("Home", links=["/a", "/b"]),
            **{f"https://x.io/{name}": page(name) for name in "ab"},
        })
        loader = WebsiteLoader()
        with patch.object(website_loader, "fetch_budget_for", return_value=2):
            docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "links"}]})

        assert sources(docs) == ["https://x.io/", "https://x.io/a"]
        assert loader.fetch_failed == {}
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/b")

    def test_a_page_entry_left_without_fetch_budget_is_reported(self, web):
        web({f"https://x.io/{name}": page(name) for name in "abc"})
        loader = WebsiteLoader()
        with patch.object(website_loader, "fetch_budget_for", return_value=2):
            docs = loader.load_data({"entries": [{"url": f"https://x.io/{name}", "mode": "page"} for name in "abc"]})

        assert sources(docs) == ["https://x.io/a", "https://x.io/b"]
        assert list(loader.fetch_failed) == ["https://x.io/c"]

    def test_a_site_reached_with_the_fetch_budget_spent_vouches_for_none_of_its_pages(self, web):
        web({"https://x.io/a": page("A"), "https://y.io/": page("Y")})
        loader = WebsiteLoader()
        with patch.object(website_loader, "fetch_budget_for", return_value=1):
            docs = loader.load_data({"entries": [
                {"url": "https://x.io/a", "mode": "page"},
                {"url": "https://y.io/", "mode": "site", "discovery": "links"},
            ]})

        assert sources(docs) == ["https://x.io/a"]
        assert len(loader.incomplete_scopes) == 1
        assert loader.incomplete_scopes[0]("https://y.io/guide") and not loader.incomplete_scopes[0]("https://x.io/b")

    def test_pages_past_the_page_cap_are_not_kept(self, web):
        # A lowered cap must still remove the pages past it: no failure, no incomplete site.
        web({
            **{f"https://x.io/{i}": page(f"P{i}") for i in range(3)},
            "https://y.io/sitemap.xml": urlset(*[f"https://y.io/{i}" for i in range(3)]),
            **{f"https://y.io/{i}": page(f"Y{i}") for i in range(3)},
            "https://z.io/": page("Home", links=["/a", "/b"]),
            **{f"https://z.io/{name}": page(name) for name in "ab"},
        })
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 2
            fake_settings.WEB_DEFAULT_PAGES = 2
            pages = WebsiteLoader()
            pages.load_data({"entries": [{"url": f"https://x.io/{i}", "mode": "page"} for i in range(3)]})
            sitemap = WebsiteLoader()
            sitemap.load_data({"entries": [{"url": "https://y.io/sitemap.xml", "mode": "site"}]})
            crawl = WebsiteLoader()
            crawl.load_data({"entries": [{"url": "https://z.io/", "mode": "site", "discovery": "links"}]})

        for loader in (pages, sitemap, crawl):
            assert loader.report["limit_reached"]
            assert (loader.fetch_failed, loader.incomplete_scopes) == ({}, [])

    def test_a_crawl_after_a_failed_sitemap_still_vouches_for_no_unreached_page(self, web):
        # The crawl finds the linked pages; a page only the sitemap lists may still be there.
        web({
            "https://x.io/sitemap.xml": self.UNAVAILABLE,
            "https://x.io/": page("Home", links=["/a"]),
            "https://x.io/a": page("A"),
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{
            "url": "https://x.io/", "mode": "site", "discovery": "auto", "sitemap_url": "https://x.io/sitemap.xml",
        }]})

        assert sources(docs) == ["https://x.io/", "https://x.io/a"]
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/only-listed")

    def test_a_sitemap_discovery_that_timed_out_vouches_for_no_unlisted_page(self, web):
        # robots.txt (which would name the sitemaps) timed out; the well-known one lists only /a.
        web({
            "https://x.io/robots.txt": requests.Timeout("read timed out"),
            "https://x.io/sitemap.xml": urlset("https://x.io/a"),
            "https://x.io/a": page("A"),
        })
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "sitemap"}]})

        assert sources(docs) == ["https://x.io/a"]
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/b")

    def test_a_site_that_loads_nothing_and_reports_no_failure_vouches_for_none_of_its_pages(self, web):
        # No sitemap found and no crawl: nothing says the indexed pages are gone.
        web({"https://x.io/robots.txt": ("text/plain", "User-agent: *\n")})
        loader = WebsiteLoader()

        docs = loader.load_data({"entries": [{"url": "https://x.io/", "mode": "site", "discovery": "sitemap"}]})

        assert docs == [] and loader.fetch_failed == {}
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/a")

    def test_pages_that_answered_404_or_410_are_reported_gone(self, web):
        web({
            "https://x.io/sitemap.xml": urlset("https://x.io/a", "https://x.io/down", "https://x.io/gone"),
            "https://x.io/a": page("A", links=["/removed"]),
            "https://x.io/down": self.UNAVAILABLE,
            "https://x.io/old": (410, ""),
            "https://y.io/": page("Y", links=["/missing"]),
        })
        loader = WebsiteLoader()

        loader.load_data({"entries": [
            {"url": "https://x.io/sitemap.xml", "mode": "site"},
            {"url": "https://x.io/old", "mode": "page"},
            {"url": "https://y.io/", "mode": "site", "discovery": "links"},
        ]})

        assert loader.gone == {"https://x.io/gone", "https://x.io/old", "https://y.io/missing"}
        assert list(loader.fetch_failed) == ["https://x.io/down"]


class TestCapCountsUnchangedPages:
    """A page kept on ``304 Not Modified`` is one of the source's pages, so it counts toward WEB_MAX_PAGES."""

    ETAG = {"ETag": '"v1"'}

    @staticmethod
    def _held(*urls):
        from docsgpt.storage.db.document_identity import url_key

        return {url_key(url): {"http_etag": '"v1"'} for url in urls}

    def test_a_page_entry_past_the_cap_is_not_fetched_after_an_unchanged_one(self, web):
        a, b = "https://x.io/a", "https://x.io/b"
        fake = web({a: page("A") + (self.ETAG,), b: page("B")})
        loader = WebsiteLoader()
        loader.previous = self._held(a)
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 1
            fake_settings.WEB_DEFAULT_PAGES = 1
            docs = loader.load_data({"entries": [{"url": a, "mode": "page"}, {"url": b, "mode": "page"}]})

        assert len(loader.not_modified) == 1
        assert docs == [] and b not in fake.fetched
        assert loader.report["limit_reached"] is True

    def test_a_second_site_gets_only_what_an_unchanged_first_site_leaves(self, web):
        first = [f"https://x.io/p{i}" for i in range(2)]
        sites = {"https://x.io/sitemap.xml": urlset(*first)}
        sites.update({url: page(url[-2:]) + (self.ETAG,) for url in first})
        sites["https://y.io/"] = page("Y home", links=["/q"])
        sites["https://y.io/q"] = page("Q")
        web(sites)
        loader = WebsiteLoader()
        loader.previous = self._held(*first)
        with patch("docsgpt.parser.remote.website_loader.settings") as fake_settings:
            fake_settings.WEB_MAX_PAGES = 2
            fake_settings.WEB_DEFAULT_PAGES = 2
            docs = loader.load_data({"entries": [
                {"url": "https://x.io/sitemap.xml", "mode": "site"},
                {"url": "https://y.io/", "mode": "site", "discovery": "links"},
            ]})

        assert len(loader.not_modified) == 2
        # Two unchanged pages fill the 2-page cap: the second site adds none.
        assert docs == []


# What a report says of a site entry that sets nothing but its address.
SITE_SETTINGS = {
    "path_prefix": "", "include_subdomains": False, "discovery": "auto", "sitemap_url": None, "max_pages": None,
}


class TestRespectRobots:
    """``respect_robots``: a site's crawl leaves out what its robots.txt disallows for DocsGPT."""

    SITE = {"url": "https://x.io/", "mode": "site"}
    ROBOTS = "https://x.io/robots.txt"
    DISALLOW_PRIVATE = "User-agent: *\nDisallow: /private\n"

    @staticmethod
    def _load(*entries, on=True, **extra):
        loader = WebsiteLoader()
        docs = loader.load_data({"entries": list(entries), "respect_robots": on, **extra})
        return loader, docs

    @staticmethod
    def _text(body):
        return "text/plain", body

    @staticmethod
    def _status(code):
        error = requests.HTTPError(f"{code} Server Error")
        error.response = requests.Response()
        error.response.status_code = code
        return error

    @pytest.mark.parametrize("discovery", ["auto", "sitemap", "links"])
    def test_disallowed_pages_are_left_out_however_they_are_found(self, web, discovery):
        fake = web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE + "Sitemap: https://x.io/map.xml\n"),
            "https://x.io/map.xml": urlset("https://x.io/", "https://x.io/private/a", "https://x.io/b"),
            "https://x.io/": page("Home", links=["/private/a", "/b", "/private/a#top"]),
            "https://x.io/private/a": page("Private"),
            "https://x.io/b": page("B"),
        })

        loader, docs = self._load({**self.SITE, "discovery": discovery})

        assert sources(docs) == ["https://x.io/", "https://x.io/b"]
        assert "https://x.io/private/a" not in fake.fetched
        assert fake.fetched.count(self.ROBOTS) == 1
        assert loader.report["sites"][0]["robots_skipped"] == 1
        # What the site lists and links to besides is all it has.
        assert loader.incomplete_scopes == []

    @pytest.mark.parametrize("discovery", ["sitemap", "links"])
    def test_a_site_stopped_at_its_page_limit_keeps_no_page_for_a_disallowed_one(self, web, discovery):
        # The limit left the others out, not robots.txt: they would pile up past it.
        web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE + "Sitemap: https://x.io/map.xml\n"),
            "https://x.io/map.xml": urlset("https://x.io/private/a", "https://x.io/", "https://x.io/b"),
            "https://x.io/": page("Home", links=["/private/a", "/b"]),
            "https://x.io/b": page("B"),
        })

        loader, docs = self._load({**self.SITE, "discovery": discovery, "max_pages": 1})

        assert sources(docs) == ["https://x.io/"] and loader.report["sites"][0]["limit_reached"] is True
        assert loader.incomplete_scopes == []

    def test_disallowed_pages_do_not_count_toward_the_page_limit(self, web):
        web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE + "Sitemap: https://x.io/map.xml\n"),
            "https://x.io/map.xml": urlset("https://x.io/private/a", "https://x.io/private/b", "https://x.io/c"),
            "https://x.io/c": page("C"),
        })

        loader, docs = self._load({**self.SITE, "discovery": "sitemap", "max_pages": 1})

        assert sources(docs) == ["https://x.io/c"]
        report = loader.report["sites"][0]
        assert (report["robots_skipped"], report["limit_reached"]) == (2, False)

    @pytest.mark.parametrize("discovery", ["sitemap", "links"])
    def test_a_page_that_redirects_into_a_disallowed_path_is_dropped_and_counted(self, web, discovery):
        fake = web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE + "Sitemap: https://x.io/map.xml\n"),
            "https://x.io/map.xml": urlset("https://x.io/", "https://x.io/a"),
            "https://x.io/": page("Home", links=["/a"]),
            "https://x.io/a": (302, "/private/a"),
            "https://x.io/private/a": page("Private"),
        })

        loader, docs = self._load({**self.SITE, "discovery": discovery})

        assert sources(docs) == ["https://x.io/"]
        assert loader.report["sites"][0]["robots_skipped"] == 1
        # Nothing is asked of the disallowed address, and the page did not fail: it is left out.
        assert "https://x.io/private/a" not in fake.fetched
        assert (loader.fetch_failed, loader.gone, loader.incomplete_scopes) == ({}, set(), [])

    @pytest.mark.parametrize("discovery", ["sitemap", "links"])
    @pytest.mark.parametrize("hop, rules_of", [
        ("https://x.io/private/a", "https://x.io/robots.txt"), ("https://go.y.io/private/a", "https://go.y.io/robots.txt"),
    ])
    @pytest.mark.parametrize("refresh", [False, True])
    def test_a_disallowed_address_between_two_allowed_ones_is_not_requested(
        self, web, discovery, hop, rules_of, refresh,
    ):
        stub = (HTML, f"<html><head><meta http-equiv='refresh' content='0; url={hop}'></head></html>")
        fake = web({
            self.ROBOTS: robots("https://x.io/map.xml"),
            rules_of: self._text(self.DISALLOW_PRIVATE + "Sitemap: https://x.io/map.xml\n"),
            "https://x.io/map.xml": urlset("https://x.io/", "https://x.io/a"),
            "https://x.io/": page("Home", links=["/a"]),
            "https://x.io/a": stub if refresh else (302, hop),
            hop: (302, "https://x.io/b"),
            "https://x.io/b": page("B"),
        })

        loader, docs = self._load({**self.SITE, "discovery": discovery})

        assert sources(docs) == ["https://x.io/"]
        assert not {hop, "https://x.io/b"} & set(fake.fetched)
        # What another site disallows is none of this one's pages.
        assert loader.report["sites"][0]["robots_skipped"] == (1 if hop.startswith("https://x.io/") else 0)
        assert (loader.fetch_failed, loader.incomplete_scopes) == ({}, [])

    @pytest.mark.parametrize("discovery", ["sitemap", "links"])
    def test_a_page_that_redirects_where_robots_txt_is_out_of_reach_failed_for_now(self, web, discovery):
        fake = web({
            self.ROBOTS: robots("https://x.io/map.xml"),
            "https://x.io/map.xml": urlset("https://x.io/", "https://x.io/a"),
            "https://go.y.io/robots.txt": requests.Timeout("read timed out"),
            "https://x.io/": page("Home", links=["/a"]),
            "https://x.io/a": (302, "https://go.y.io/a"),
            "https://go.y.io/a": page("Elsewhere"),
        })

        loader, docs = self._load({**self.SITE, "discovery": discovery})

        assert sources(docs) == ["https://x.io/"] and "https://go.y.io/a" not in fake.fetched
        assert "robots.txt could not be read" in loader.fetch_failed["https://x.io/a"]

    def test_a_page_entry_follows_its_redirects_whatever_robots_txt_says(self, web):
        fake = web({
            self.ROBOTS: self._text("User-agent: *\nDisallow: /\n"),
            "https://x.io/a": (302, "/private/a"), "https://x.io/private/a": page("Private"),
        })

        _, docs = self._load({"url": "https://x.io/a", "mode": "page"})

        assert sources(docs) == ["https://x.io/private/a"] and self.ROBOTS not in fake.fetched

    def test_a_start_page_that_redirects_into_a_disallowed_path_leads_nowhere(self, web):
        fake = web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE),
            "https://x.io/": (302, "/private"),
            "https://x.io/private": page("Private", links=["/b"]),
            "https://x.io/b": page("B"),
        })

        loader, docs = self._load({**self.SITE, "discovery": "links"})

        assert docs == [] and not {"https://x.io/private", "https://x.io/b"} & set(fake.fetched)
        assert loader.report["sites"][0]["robots_skipped"] == 1
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/b")

    def test_a_start_page_that_redirects_to_another_site_that_disallows_it_is_no_proof(self, web):
        # A sign-in host that disallows everything says nothing of this site's pages: they are kept.
        fake = web({
            "https://x.io/": (302, "https://login.y.io/"),
            "https://login.y.io/robots.txt": self._text("User-agent: *\nDisallow: /\n"),
            "https://login.y.io/": page("Sign in", links=["https://x.io/a"]),
            "https://x.io/a": page("A"),
        })

        loader, docs = self._load({**self.SITE, "discovery": "links"})

        assert docs == [] and not {"https://login.y.io/", "https://x.io/a"} & set(fake.fetched)
        assert loader.report["sites"][0]["robots_skipped"] == 0
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/a")

    @pytest.mark.parametrize("answer", [None, 401, 403, 410])
    def test_a_missing_or_refused_robots_txt_disallows_nothing(self, web, answer):
        sites = {"https://x.io/": page("Home", links=["/a"]), "https://x.io/a": page("A")}
        if answer:
            sites[self.ROBOTS] = self._status(answer)
        web(sites)

        loader, docs = self._load({**self.SITE, "discovery": "links"})

        assert sources(docs) == ["https://x.io/", "https://x.io/a"]
        assert loader.incomplete_scopes == [] and loader.report["sites"][0]["robots_skipped"] == 0

    def test_a_robots_txt_that_redirects_in_a_circle_disallows_nothing(self, web):
        # It never answers, so waiting for it would hold the site back for good.
        web({self.ROBOTS: (301, self.ROBOTS), "https://x.io/": page("Home")})

        loader, docs = self._load({**self.SITE, "discovery": "links"})

        assert sources(docs) == ["https://x.io/"] and loader.incomplete_scopes == []

    @pytest.mark.parametrize("discovery", ["auto", "sitemap", "links"])
    @pytest.mark.parametrize("failure", ["timeout", 429, 500, 503])
    def test_a_robots_txt_out_of_reach_postpones_the_site(self, web, failure, discovery):
        answer = requests.Timeout("read timed out") if failure == "timeout" else self._status(failure)
        fake = web({
            self.ROBOTS: answer,
            "https://x.io/sitemap.xml": urlset("https://x.io/a"),
            "https://x.io/": page("Home", links=["/a"]),
            "https://x.io/a": page("A"),
        })

        loader, docs = self._load({**self.SITE, "discovery": discovery})

        assert docs == [] and fake.fetched == [self.ROBOTS]
        assert (loader.gone, loader.fetch_failed) == (set(), {})
        assert len(loader.incomplete_scopes) == 1
        scope = loader.incomplete_scopes[0]
        assert scope("https://x.io/a") and not scope("https://y.io/a")
        assert scope.reason == "robots.txt could not be read"
        assert loader.report["sites"] == [
            {
                **SITE_SETTINGS, "url": "https://x.io/", "found_with": None, "pages": 0, "limit_reached": False,
                "robots_skipped": 0, "discovery": discovery,
            },
        ]

    def test_a_postponed_site_holds_back_no_other(self, web):
        web({
            self.ROBOTS: requests.Timeout("read timed out"),
            "https://x.io/": page("X"),
            "https://y.io/": page("Y"),
        })

        loader, docs = self._load(
            {**self.SITE, "discovery": "links"}, {"url": "https://y.io/", "mode": "site", "discovery": "links"},
        )

        assert sources(docs) == ["https://y.io/"] and len(loader.incomplete_scopes) == 1

    @pytest.mark.parametrize("discovery", ["auto", "sitemap", "links"])
    def test_a_site_that_disallows_everything_holds_no_pages(self, web, discovery):
        fake = web({
            self.ROBOTS: self._text("User-agent: *\nDisallow: /\nSitemap: https://x.io/map.xml\n"),
            "https://x.io/map.xml": urlset("https://x.io/", "https://x.io/a"),
            "https://x.io/": page("Home", links=["/a"]),
            "https://x.io/a": page("A"),
        })

        loader, docs = self._load({**self.SITE, "discovery": discovery})

        assert docs == [] and not any(scope("https://x.io/a") for scope in loader.incomplete_scopes)
        assert loader.disallows("https://x.io/a")
        # A sitemap of disallowed pages is a whole listing; from a disallowed start page nothing can be found.
        found_out = (None, 1) if discovery == "links" else (True, 0)
        assert (loader.listing_complete, len(loader.incomplete_scopes)) == found_out
        assert not {"https://x.io/", "https://x.io/a"} & set(fake.fetched)
        assert loader.report["sites"][0]["robots_skipped"] == (1 if discovery == "links" else 2)

    def test_a_site_with_no_sitemap_that_disallows_everything_holds_no_pages(self, web):
        web({self.ROBOTS: self._text("User-agent: *\nDisallow: /\n")})

        loader, docs = self._load({**self.SITE, "discovery": "sitemap"})

        assert docs == [] and not any(scope("https://x.io/a") for scope in loader.incomplete_scopes)
        assert loader.disallows("https://x.io/a")

    def test_a_disallowed_start_address_is_not_fetched_for_its_links(self, web):
        # Outside "Stay under" the start page is normally read for its links only.
        fake = web({
            self.ROBOTS: self._text("User-agent: *\nDisallow: /$\n"),
            "https://x.io/": page("Home", links=["/docs/a"]),
            "https://x.io/docs/a": page("A"),
        })

        loader, docs = self._load({**self.SITE, "discovery": "links", "path_prefix": "/docs"})

        assert docs == [] and fake.fetched == [self.ROBOTS]
        assert loader.report["sites"][0]["robots_skipped"] == 1

    def test_a_disallowed_start_address_leaves_the_sitemap_pages(self, web):
        fake = web({
            self.ROBOTS: self._text("User-agent: *\nDisallow: /$\nSitemap: https://x.io/map.xml\n"),
            "https://x.io/map.xml": urlset("https://x.io/", "https://x.io/a"),
            "https://x.io/a": page("A"),
        })

        loader, docs = self._load(self.SITE)

        assert sources(docs) == ["https://x.io/a"] and "https://x.io/" not in fake.fetched
        assert loader.incomplete_scopes == []
        assert loader.report["sites"][0]["robots_skipped"] == 1

    def test_sitemap_files_are_read_though_disallowed(self, web):
        web({
            self.ROBOTS: self._text("User-agent: *\nDisallow: /*.xml\n"),
            "https://x.io/map.xml": index("https://x.io/child.xml"),
            "https://x.io/child.xml": urlset("https://x.io/a"),
            "https://x.io/a": page("A"),
        })

        for entry in (
            {"url": "https://x.io/map.xml", "mode": "site"},
            {**self.SITE, "discovery": "sitemap", "sitemap_url": "https://x.io/map.xml"},
        ):
            loader, docs = self._load(entry)
            assert sources(docs) == ["https://x.io/a"]
            assert loader.report["sites"][0]["robots_skipped"] == 0

    def test_page_entries_are_fetched_on_a_host_that_disallows_them(self, web):
        fake = web({
            self.ROBOTS: self._text("User-agent: *\nDisallow: /\n"), "https://x.io/a": page("A"),
        })

        loader, docs = self._load({"url": "https://x.io/a", "mode": "page"})

        assert sources(docs) == ["https://x.io/a"] and fake.fetched == ["https://x.io/a"]

    def test_a_page_entry_stays_beside_a_site_that_disallows_it(self, web):
        web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE),
            "https://x.io/": page("Home", links=["/private"]),
            "https://x.io/private": page("Private"),
        })

        _, docs = self._load({"url": "https://x.io/private", "mode": "page"}, {**self.SITE, "discovery": "links"})

        assert sources(docs) == ["https://x.io/private", "https://x.io/"]

    def test_the_docsgpt_group_is_the_one_obeyed(self, web):
        web({
            self.ROBOTS: self._text("User-agent: DocsGPT\nDisallow: /private\n\nUser-agent: *\nDisallow: /\n"),
            "https://x.io/": page("Home", links=["/a", "/private"]),
            "https://x.io/a": page("A"),
            "https://x.io/private": page("Private"),
        })

        _, docs = self._load({**self.SITE, "discovery": "links"})

        assert sources(docs) == ["https://x.io/", "https://x.io/a"]

    def test_two_crawls_of_one_address_are_told_apart_in_the_report(self, web):
        web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE),
            "https://x.io/": page("Home", links=["/private/a", "/public/b"]),
            "https://x.io/public/b": page("B"),
        })
        site = {**self.SITE, "discovery": "links"}

        loader, _ = self._load(
            {**site, "path_prefix": "/private/"}, {**site, "path_prefix": "/public/", "max_pages": 5},
        )

        assert [
            (report["path_prefix"], report["max_pages"], report["robots_skipped"]) for report in loader.report["sites"]
        ] == [("/private/", None, 1), ("/public/", 5, 0)]

    @pytest.mark.parametrize("discovery", ["auto", "sitemap", "links"])
    def test_switched_off_nothing_changes(self, web, discovery):
        sites = {
            self.ROBOTS: self._text("User-agent: *\nDisallow: /\nSitemap: https://x.io/map.xml\n"),
            "https://x.io/map.xml": urlset("https://x.io/", "https://x.io/a"),
            "https://x.io/": page("Home", links=["/a"]),
            "https://x.io/a": page("A"),
        }
        entry = {**self.SITE, "discovery": discovery}
        fake = web(sites)

        loader, docs = self._load(entry, entry, on=False)

        assert sources(docs) == ["https://x.io/", "https://x.io/a"]
        assert loader.report["sites"][0]["robots_skipped"] == 0
        pages_fetched = ["https://x.io/", "https://x.io/a"]
        found_with = [] if discovery == "links" else [self.ROBOTS, "https://x.io/map.xml"]
        assert fake.fetched == (found_with + pages_fetched) * 2

    @pytest.mark.parametrize("discovery", ["auto", "links"])
    def test_one_robots_txt_per_origin_serves_the_whole_load(self, web, discovery):
        fake = web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE),
            "https://x.io/": page("Home", links=["/docs/a", "/private"]),
            "https://x.io/docs/": page("Docs", links=["/docs/a"]),
            "https://x.io/docs/a": page("A"),
        })

        self._load(
            {**self.SITE, "discovery": discovery},
            {"url": "https://x.io/docs/", "mode": "site", "path_prefix": "/docs", "discovery": discovery},
        )

        assert fake.fetched.count(self.ROBOTS) == 1

    def test_each_subdomain_has_its_own_rules(self, web):
        fake = web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE),
            "https://blog.x.io/robots.txt": self._text("User-agent: *\nDisallow: /drafts\n"),
            "https://x.io/": page("Home", links=["https://blog.x.io/private", "https://blog.x.io/drafts"]),
            "https://blog.x.io/private": page("Post"),
            "https://blog.x.io/drafts": page("Draft"),
        })

        loader, docs = self._load({**self.SITE, "discovery": "links", "include_subdomains": True})

        assert sources(docs) == ["https://x.io/", "https://blog.x.io/private"]
        assert "https://blog.x.io/drafts" not in fake.fetched
        assert loader.report["sites"][0]["robots_skipped"] == 1

    @pytest.mark.parametrize("discovery", ["sitemap", "links"])
    def test_a_subdomain_whose_robots_txt_is_out_of_reach_keeps_its_own_pages(self, web, discovery):
        blog = ["https://blog.x.io/a", "https://blog.x.io/b"]
        fake = web({
            self.ROBOTS: robots("https://x.io/map.xml"),
            "https://x.io/map.xml": urlset("https://x.io/", *blog, "https://x.io/c"),
            "https://blog.x.io/robots.txt": requests.Timeout("read timed out"),
            "https://x.io/": page("Home", links=[*blog, "/c"]),
            "https://x.io/c": page("C"),
            **{url: page("Post") for url in blog},
        })

        loader, docs = self._load({**self.SITE, "discovery": discovery, "include_subdomains": True})

        assert sources(docs) == ["https://x.io/", "https://x.io/c"]
        assert fake.fetched.count("https://blog.x.io/robots.txt") == 1
        unread, site = loader.incomplete_scopes
        assert unread.reason == "robots.txt could not be read"
        assert unread("https://blog.x.io/a") and not unread("https://x.io/c")
        assert site("https://x.io/c") and not getattr(site, "reason", None)

    def test_links_to_many_hosts_read_a_robots_txt_only_when_reached(self, web):
        links = [f"https://s{i}.x.io/" for i in range(50)]
        fake = web({"https://x.io/": page("Home", links=links), **{link: page(link) for link in links}})

        _, docs = self._load({**self.SITE, "discovery": "links", "include_subdomains": True, "max_pages": 3})

        assert len(docs) == 3
        assert sum(url.endswith("/robots.txt") for url in fake.fetched) == 3

    def test_a_site_not_listed_whole_does_not_keep_a_disallowed_page(self, web):
        # /down failed for now, so pages it leads to are kept; /private is ruled out all the same.
        web({
            self.ROBOTS: self._text(self.DISALLOW_PRIVATE),
            "https://x.io/": page("Home", links=["/down", "/private"]),
            "https://x.io/down": self._status(503),
        })

        loader, _ = self._load({**self.SITE, "discovery": "links"})

        assert len(loader.incomplete_scopes) == 1
        scope = loader.incomplete_scopes[0]
        assert scope("https://x.io/below-down") and not scope("https://x.io/private/a")

    def test_the_robots_fetch_is_charged_to_the_budget(self, web):
        fake = web({self.ROBOTS: robots(), "https://x.io/": page("Home", links=["/a"]), "https://x.io/a": page("A")})
        with patch.object(website_loader, "fetch_budget_for", return_value=2):
            loader, docs = self._load({**self.SITE, "discovery": "links"})

        assert fake.fetched == [self.ROBOTS, "https://x.io/"] and len(docs) == 1
        assert len(loader.incomplete_scopes) == 1

    def test_the_rules_are_not_checked_past_the_load_deadline(self, web):
        # A sitemap of millions of addresses must not outlast the load's own time limit.
        web({
            self.ROBOTS: robots("https://x.io/map.xml"),
            "https://x.io/map.xml": urlset("https://x.io/a"),
            "https://x.io/a": page("A"),
        })
        collect = SitemapLoader.collect_urls

        def late(loader, sitemaps):
            budget, loader.budget = loader.budget, None
            budget.deadline = time.monotonic() - 1
            return collect(loader, sitemaps)

        with patch.object(SitemapLoader, "collect_urls", late):
            loader, docs = self._load({**self.SITE, "discovery": "sitemap"})

        assert docs == [] and loader.report["sites"][0]["robots_skipped"] == 0
        assert len(loader.incomplete_scopes) == 1 and loader.incomplete_scopes[0]("https://x.io/a")

    def test_a_file_cut_at_the_size_cap_loses_its_last_line(self, web):
        # ``Disallow: /private`` cut to ``Disallow: /`` would rule out the whole site.
        rule = "Disallow: /private"
        cap = website_loader._ROBOTS_MAX_BYTES
        head = "User-agent: *\nDisallow: /a\n#"
        text = head + "x" * (cap - len(head) - len("\nDisallow: /")) + "\n" + rule
        web({self.ROBOTS: self._text(text), "https://x.io/": page("Home", links=["/a"]), "https://x.io/a": page("A")})

        _, docs = self._load({**self.SITE, "discovery": "links"})

        assert sources(docs) == ["https://x.io/"]

    def test_a_config_without_the_setting_reads_as_off(self):
        entries = [{"url": "https://x.io/", "mode": "site"}]
        assert parse_website_config({"entries": entries})["respect_robots"] is False
        assert parse_website_config({"entries": entries, "respect_robots": True})["respect_robots"] is True
