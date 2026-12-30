"""A Website source's pages are named by path while it spans one host, under a folder per host once it spans more.

A page that answers ``304 Not Modified`` keeps its chunks as they are; when a
host is added or removed the naming changes, so it is fetched whole to move.
The tracer's real ``remote_worker`` and ``WebsiteLoader`` over a fake web
(``tests/worker/test_document_tracer.py``).
"""

# The fixtures are imported from the tracer tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

import types

import pytest
import requests

from docsgpt.parser.remote import page_content, website_loader
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.parser.remote.test_website_loader import page, urlset
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures taken by name
    OWNER,
    SETUP_URL,
    SOURCE_ID,
    _site,
    fake_web,
    remote_world,
)

BLOG_URL = "https://blog.example.org/post"
VALIDATORS = {"ETag": '"v1"'}


def _paths(world) -> dict:
    return {chunk["metadata"]["url"]: chunk["metadata"]["file_path"] for chunk in world.store().get_chunks()}


@pytest.mark.unit
class TestHostNaming:
    def test_a_page_unchanged_upstream_moves_under_its_host_when_a_second_host_is_added(self, remote_world, fake_web):
        sites = {
            SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents.") + (VALIDATORS,),
            BLOG_URL: page("Post", "A post about the rollout, written out in full on the blog."),
        }
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL))
        assert _paths(remote_world) == {SETUP_URL: "guide/setup.md"}

        remote_world.sync("website", _site(SETUP_URL, BLOG_URL))

        assert _paths(remote_world) == {
            SETUP_URL: "docs.example.com/guide/setup.md", BLOG_URL: "blog.example.org/post.md",
        }
        tree = remote_world.tree()
        assert set(tree) == {"docs.example.com", "blog.example.org"}
        assert set(remote_world.rows()) == {SETUP_URL, BLOG_URL}

    def test_a_page_unchanged_upstream_moves_back_when_the_second_host_is_removed(self, remote_world, fake_web):
        sites = {
            SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents.") + (VALIDATORS,),
            BLOG_URL: page("Post", "A post about the rollout, written out in full on the blog."),
        }
        fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL, BLOG_URL))

        remote_world.sync("website", _site(SETUP_URL))

        assert _paths(remote_world) == {SETUP_URL: "guide/setup.md"}
        assert set(remote_world.tree()) == {"guide"}

    def test_the_same_hosts_keep_a_304_page_unfetched(self, remote_world, fake_web):
        sites = {SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents.") + (VALIDATORS,)}
        web = fake_web(sites)
        remote_world.ingest("website", _site(SETUP_URL))
        remote_world.embedded.clear()
        web.fetched.clear()

        remote_world.sync("website", _site(SETUP_URL))

        assert web.fetched == [SETUP_URL] and remote_world.embedded == []
        assert _paths(remote_world) == {SETUP_URL: "guide/setup.md"}


SITE = "https://docs.example.com/"
SITEMAP, ROBOTS = f"{SITE}sitemap.xml", f"{SITE}robots.txt"
KEPT, PRIVATE, OTHER = f"{SITE}kept", f"{SITE}private/setup", "https://login.example.org/setup"
MOVED = f"{SITE}moved"
PRIVATE_DISALLOWED = ("text/plain", "User-agent: *\nDisallow: /private\n")
WHOLE_SITE = {"url": SITE, "mode": "site", "discovery": "sitemap"}


@pytest.fixture
def site_web(fake_web):
    """A site of two unchanged pages beside a blog page; ``target`` is where the setup page sends a whole read.

    ``patched`` undoes what a test sets on it before ``fake_web`` takes its own fetcher away. The test's
    ``monkeypatch`` can be older than ``fake_web`` and would then put the fake fetcher back for every later test.
    """
    sites = {
        SITEMAP: urlset(SETUP_URL, KEPT),
        SETUP_URL: page("Setup guide", "Install the agent, then point it at your documents.") + (VALIDATORS,),
        KEPT: page("Kept", "A page that stays where it is, written out in full.") + (VALIDATORS,),
        PRIVATE: page("Private", "What the site keeps from crawlers, written out in full."),
        OTHER: page("Sign in", "Sign in to read the setup guide, written out in full."),
        BLOG_URL: page("Post", "A post about the rollout, written out in full on the blog."),
    }
    web = fake_web(sites)
    web.target = None
    fetch = page_content.pinned_fetch_bytes

    def _fetch(url, *, headers=None, **kwargs):
        if url == SETUP_URL and web.target and "If-None-Match" not in (headers or {}):
            kept, sites[SETUP_URL] = sites[SETUP_URL], (302, web.target)
            try:
                return fetch(url, headers=headers, **kwargs)
            finally:
                sites[SETUP_URL] = kept
        return fetch(url, headers=headers, **kwargs)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(page_content, "pinned_fetch_bytes", _fetch)
        web.patched = patched
        yield web


def _late_after(patched, url):
    """Pass every load deadline once ``url`` was fetched; returns whether that happened.

    ``patched`` is ``site_web.patched``, so the fetcher set here is undone in step with the site's own.
    """
    import time

    fetch = page_content.pinned_fetch_bytes
    late = []

    def _fetch(address, **kwargs):
        answer = fetch(address, **kwargs)
        if address == url:
            late.append(address)
        return answer

    patched.setattr(page_content, "pinned_fetch_bytes", _fetch)
    for module in (page_content, website_loader):
        clock = types.SimpleNamespace(monotonic=lambda: time.monotonic() + (1e9 if late else 0))
        patched.setattr(module, "time", clock)
    return lambda: bool(late)


@pytest.mark.unit
class TestMovingASitesPage:
    """A site's page fetched whole to move is still the site's: its scope and robots.txt cover where it leads."""

    BLOG = {"url": BLOG_URL, "mode": "page"}

    def _report(self, world):
        return SourcesRepository(world.pg).get(SOURCE_ID, OWNER)["metadata"]["website"]["sites"][0]

    @pytest.mark.parametrize("respect", [True, False])
    def test_it_moves_when_it_is_still_there(self, remote_world, site_web, respect):
        remote_world.ingest("website", {"entries": [WHOLE_SITE], "respect_robots": respect})
        assert _paths(remote_world)[SETUP_URL] == "guide/setup.md"

        remote_world.sync("website", {"entries": [WHOLE_SITE, self.BLOG], "respect_robots": respect})

        assert _paths(remote_world) == {
            SETUP_URL: "docs.example.com/guide/setup.md", KEPT: "docs.example.com/kept.md",
            BLOG_URL: "blog.example.org/post.md",
        }

    def test_a_disallowed_address_it_now_leads_to_is_neither_requested_nor_indexed(self, remote_world, site_web):
        site_web.sites[ROBOTS] = PRIVATE_DISALLOWED
        remote_world.ingest("website", {"entries": [WHOLE_SITE], "respect_robots": True})
        site_web.target = PRIVATE

        remote_world.sync("website", {"entries": [WHOLE_SITE, self.BLOG], "respect_robots": True})

        assert PRIVATE not in site_web.fetched
        assert set(_paths(remote_world)) == {KEPT, BLOG_URL}
        report = self._report(remote_world)
        assert (report["pages"], report["robots_skipped"]) == (1, 1)

    @pytest.mark.parametrize("respect", [True, False])
    def test_an_address_out_of_scope_it_now_leads_to_is_not_indexed(self, remote_world, site_web, respect):
        remote_world.ingest("website", {"entries": [WHOLE_SITE], "respect_robots": respect})
        site_web.target = OTHER

        remote_world.sync("website", {"entries": [WHOLE_SITE, self.BLOG], "respect_robots": respect})

        assert set(_paths(remote_world)) == {KEPT, BLOG_URL}

    def test_it_stays_as_indexed_while_the_rules_of_where_it_leads_cannot_be_read(self, remote_world, site_web):
        remote_world.ingest("website", {"entries": [WHOLE_SITE], "respect_robots": True})
        site_web.target = OTHER
        site_web.sites["https://login.example.org/robots.txt"] = requests.Timeout("read timed out")

        remote_world.sync("website", {"entries": [WHOLE_SITE, self.BLOG], "respect_robots": True})

        assert OTHER not in site_web.fetched
        assert _paths(remote_world)[SETUP_URL] == "guide/setup.md"

    def test_it_is_removed_when_it_is_gone(self, remote_world, site_web):
        remote_world.ingest("website", {"entries": [WHOLE_SITE], "respect_robots": True})
        # A redirect to a page of the site that is no longer there.
        site_web.target = f"{SITE}retired"

        remote_world.sync("website", {"entries": [WHOLE_SITE, self.BLOG], "respect_robots": True})

        assert set(_paths(remote_world)) == {KEPT, BLOG_URL}

    def test_a_site_left_with_no_page_keeps_the_one_it_had(self, remote_world, site_web):
        site_web.sites[SITEMAP] = urlset(SETUP_URL)
        site_web.sites[ROBOTS] = PRIVATE_DISALLOWED
        remote_world.ingest("website", {"entries": [WHOLE_SITE], "respect_robots": True})
        site_web.target = PRIVATE

        remote_world.sync("website", {"entries": [WHOLE_SITE, self.BLOG], "respect_robots": True})

        assert _paths(remote_world) == {SETUP_URL: "guide/setup.md", BLOG_URL: "blog.example.org/post.md"}

    def test_a_page_entry_the_site_lists_too_goes_where_it_leads(self, remote_world, site_web):
        entry = {"url": SETUP_URL, "mode": "page"}
        site_web.sites[ROBOTS] = PRIVATE_DISALLOWED
        remote_world.ingest("website", {"entries": [entry, WHOLE_SITE], "respect_robots": True})
        site_web.target = PRIVATE

        remote_world.sync("website", {"entries": [entry, WHOLE_SITE, self.BLOG], "respect_robots": True})

        assert set(_paths(remote_world)) == {PRIVATE, KEPT, BLOG_URL}

    @pytest.mark.parametrize("respect", [True, False])
    def test_a_site_that_ran_out_of_time_does_not_turn_the_page_down(
        self, remote_world, site_web, respect,
    ):
        """One site may not go where the page now leads; the deadline passes before the other site is asked."""
        sites = [{**WHOLE_SITE, "path_prefix": "/guide"}, WHOLE_SITE]
        # The first site keeps another page, so nothing but the page's own answer decides.
        first = f"{SITE}guide/first"
        site_web.sites[first] = page("First", "The first page of the guide, written out in full.") + (VALIDATORS,)
        site_web.sites[SITEMAP] = urlset(first, SETUP_URL, KEPT)
        remote_world.ingest("website", {"entries": sites, "respect_robots": respect})
        site_web.target = MOVED
        site_web.sites[MOVED] = page("Moved", "The setup guide at its new address, written out in full.")
        late = _late_after(site_web.patched, MOVED)

        remote_world.sync("website", {"entries": [*sites, self.BLOG], "respect_robots": respect})

        assert late() and _paths(remote_world)[SETUP_URL] == "guide/setup.md"

    def test_a_page_whose_landing_could_not_be_checked_in_time_stays(self, remote_world, site_web):
        """Every address on the way was allowed, then the time ran out before the page it leads to was taken."""
        remote_world.ingest("website", {"entries": [WHOLE_SITE], "respect_robots": True})
        site_web.target = MOVED
        site_web.sites[MOVED] = page("Moved", "The setup guide at its new address, written out in full.")
        late = _late_after(site_web.patched, MOVED)

        remote_world.sync("website", {"entries": [WHOLE_SITE, self.BLOG], "respect_robots": True})

        assert late() and _paths(remote_world)[SETUP_URL] == "guide/setup.md"

    @pytest.mark.parametrize("entry", [WHOLE_SITE, {"url": SETUP_URL, "mode": "page"}])
    def test_where_it_leads_is_reported_when_the_page_there_has_no_text(self, site_web, entry):
        loader = website_loader.WebsiteLoader()
        loader.previous = {SETUP_URL: {"http_etag": VALIDATORS["ETag"]}}
        loader.held_paths = {SETUP_URL: "guide/setup.md"}
        site_web.target = MOVED
        site_web.sites[MOVED] = ("text/html", "<html><body></body></html>")

        loader.load_data({"entries": [entry, self.BLOG], "respect_robots": True})

        assert SETUP_URL in loader.not_modified and {SETUP_URL, MOVED} <= loader.undecided


@pytest.mark.unit
class TestASitemapPageThatLeadsToADisallowedAddress:
    """The sitemap was read whole, so what it no longer lists goes; a page that isn't disallowed itself stays."""

    BLOG = TestMovingASitesPage.BLOG
    SIGN_IN = "https://login.example.org/robots.txt"

    def _ingest(self, world, web, *listed, **site):
        """Index the setup page and the kept one, then have the sitemap list ``listed`` alone."""
        web.sites[ROBOTS] = PRIVATE_DISALLOWED
        config = {"entries": [{**WHOLE_SITE, **site}], "respect_robots": True}
        world.ingest("website", config)
        assert set(_paths(world)) == {SETUP_URL, KEPT}
        web.sites[SITEMAP] = urlset(*listed)
        return config

    def _sync(self, world, config, blog):
        entries = [*config["entries"], self.BLOG] if blog else config["entries"]
        world.sync("website", {**config, "entries": entries})
        return set(_paths(world)) - {BLOG_URL}

    @pytest.mark.parametrize("target, rules", [
        (PRIVATE, {}), (OTHER, {SIGN_IN: ("text/plain", "User-agent: *\nDisallow: /\n")}),
    ])
    @pytest.mark.parametrize("discovery", ["sitemap", "auto"])
    def test_found_so_when_it_must_move(self, remote_world, site_web, discovery, target, rules):
        site_web.sites.update(rules)
        config = self._ingest(remote_world, site_web, SETUP_URL, discovery=discovery)
        site_web.target = target

        assert self._sync(remote_world, config, blog=True) == {SETUP_URL}
        assert target not in site_web.fetched

    @pytest.mark.parametrize("target, rules", [
        (PRIVATE, {}), (OTHER, {SIGN_IN: ("text/plain", "User-agent: *\nDisallow: /\n")}),
    ])
    @pytest.mark.parametrize("discovery", ["sitemap", "auto"])
    @pytest.mark.parametrize("blog", [True, False])
    @pytest.mark.parametrize("rebuild", [False, True])
    def test_found_so_when_it_is_read(self, remote_world, site_web, discovery, target, rules, blog, rebuild):
        site_web.sites.update(rules)
        config = self._ingest(remote_world, site_web, SETUP_URL, discovery=discovery)
        site_web.sites[SETUP_URL] = (302, target)
        site_web.sites[SITE] = ("text/html", "<html><body></body></html>")
        if rebuild:
            remote_world.forget_manifest()

        assert self._sync(remote_world, config, blog) == {SETUP_URL}
        assert target not in site_web.fetched

    @pytest.mark.parametrize("move", [True, False])
    def test_a_page_led_out_of_the_site_beside_it_is_no_proof(self, remote_world, site_web, move):
        """Not robots.txt alone left the site with no page: a sign-in page may stand before all of it."""
        extra = f"{SITE}private-ish"
        site_web.sites[extra] = page("Extra", "Another page of the site, written out in full.") + (VALIDATORS,)
        site_web.sites[SITEMAP] = urlset(SETUP_URL, KEPT, extra)
        site_web.sites[ROBOTS] = ("text/plain", "User-agent: *\nDisallow: /private/\n")
        config = {"entries": [WHOLE_SITE], "respect_robots": True}
        remote_world.ingest("website", config)
        site_web.sites[SITEMAP] = urlset(SETUP_URL, extra)
        fetch = page_content.pinned_fetch_bytes
        whole = {SETUP_URL: (302, PRIVATE), extra: (302, OTHER)}

        def _fetch(url, *, headers=None, **kwargs):
            if url in whole and not (move and "If-None-Match" in (headers or {})):
                site_web.sites[url] = whole[url]
            return fetch(url, headers=headers, **kwargs)

        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(page_content, "pinned_fetch_bytes", _fetch)
            assert self._sync(remote_world, config, blog=True) == {SETUP_URL, extra, KEPT}

    def test_a_page_entry_for_it_goes_where_it_leads(self, remote_world, site_web):
        """A page added by its address is fetched whatever robots.txt says, and answers for the site's copy too."""
        config = self._ingest(remote_world, site_web, SETUP_URL)
        site_web.sites[SETUP_URL] = (302, PRIVATE)
        config["entries"].append({"url": SETUP_URL, "mode": "page"})

        assert self._sync(remote_world, config, blog=False) == {PRIVATE}

    def test_pages_past_the_limit_stay(self, remote_world, site_web):
        config = self._ingest(remote_world, site_web, SETUP_URL, KEPT)
        config["entries"][0]["max_pages"] = 1
        site_web.target = PRIVATE

        assert self._sync(remote_world, config, blog=True) == {SETUP_URL, KEPT}

    @pytest.mark.parametrize("target", [PRIVATE, OTHER])
    @pytest.mark.parametrize("rebuild", [False, True])
    def test_a_link_that_leads_away_is_no_reason_on_a_load_of_nothing(
        self, remote_world, site_web, target, rebuild,
    ):
        """The start page, now without text, links to a disallowed page and to one that leads elsewhere."""
        config = self._ingest(remote_world, site_web, SETUP_URL, discovery="auto")
        config["entries"][0]["discovery"] = "links"
        site_web.sites[SITE] = (
            "text/html", '<html><body><nav><a href="/private/x">x</a> <a href="/guide/setup">s</a></nav></body></html>',
        )
        site_web.sites[SETUP_URL] = (302, target)
        if rebuild:
            remote_world.forget_manifest()

        assert self._sync(remote_world, config, blog=False) == {SETUP_URL}
