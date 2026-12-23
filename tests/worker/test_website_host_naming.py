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
def site_web(fake_web, monkeypatch):
    """A site of two unchanged pages beside a blog page; ``target`` is where the setup page sends a whole read."""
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

    monkeypatch.setattr(page_content, "pinned_fetch_bytes", _fetch)
    return web


def _late_after(monkeypatch, url):
    """Pass every load deadline once ``url`` was fetched; returns whether that happened."""
    import time

    fetch = page_content.pinned_fetch_bytes
    late = []

    def _fetch(address, **kwargs):
        answer = fetch(address, **kwargs)
        if address == url:
            late.append(address)
        return answer

    monkeypatch.setattr(page_content, "pinned_fetch_bytes", _fetch)
    for module in (page_content, website_loader):
        clock = types.SimpleNamespace(monotonic=lambda: time.monotonic() + (1e9 if late else 0))
        monkeypatch.setattr(module, "time", clock)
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
        self, remote_world, site_web, monkeypatch, respect,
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
        late = _late_after(monkeypatch, MOVED)

        remote_world.sync("website", {"entries": [*sites, self.BLOG], "respect_robots": respect})

        assert late() and _paths(remote_world)[SETUP_URL] == "guide/setup.md"

    def test_a_page_whose_landing_could_not_be_checked_in_time_stays(self, remote_world, site_web, monkeypatch):
        """Every address on the way was allowed, then the time ran out before the page it leads to was taken."""
        remote_world.ingest("website", {"entries": [WHOLE_SITE], "respect_robots": True})
        site_web.target = MOVED
        site_web.sites[MOVED] = page("Moved", "The setup guide at its new address, written out in full.")
        late = _late_after(monkeypatch, MOVED)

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
