"""An address that once redirected to an indexed page keeps it only while a sync can't tell where it leads now.

Listed by its old address, a page is indexed under where that redirected. Once the old address leads somewhere
else, the page is judged by its own address and the others that lead there. The tracer's real ``remote_worker``
and ``WebsiteLoader`` over a fake web (``tests/worker/test_document_tracer.py``), synced file by file and rebuilt.
"""

# The fixtures are imported from the tracer tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

import pytest
import requests

from docsgpt.parser.remote import page_content
from tests.parser.remote.test_website_loader import page, urlset
from tests.worker.test_document_tracer import fake_web, remote_world  # noqa: F401 - fixtures taken by name

SITE = "https://docs.example.com/"
ROBOTS, SITEMAP = f"{SITE}robots.txt", f"{SITE}sitemap.xml"
# The old address, the page it led to, another old address of that page, a page beside them.
OLD, TARGET, OTHER_OLD, BESIDE = (f"{SITE}{name}" for name in ("old", "to", "older", "beside"))
PRIVATE, NEW = f"{SITE}private/setup", f"{SITE}new"
ELSEWHERE = "https://login.example.org/setup"
BLANK = ("text/html", "<html><body></body></html>")
TIMEOUT = requests.Timeout("read timed out")
RULES = ("text/plain", "User-agent: *\nDisallow: /private\n")
TO_TARGET = (301, "/to")


def _site(**settings) -> dict:
    return {"entries": [{"url": SITE, "mode": "site", "discovery": "sitemap", **settings}], "respect_robots": True}


def _pages(*urls, **config) -> dict:
    return {"entries": [{"url": url, "mode": "page"} for url in urls], **config}


def _links(*paths) -> tuple:
    anchors = " ".join(f'<a href="{path}">{path}</a>' for path in paths)
    return "text/html", f"<html><body><nav>{anchors}</nav></body></html>"


def _refused(url: str) -> requests.HTTPError:
    response = requests.Response()
    response.status_code, response.url = 403, url
    return requests.HTTPError("403 Client Error", response=response)


# Where the old address leads now, said for certain.
LEADS_ELSEWHERE = [
    pytest.param({OLD: (301, "/private/setup")}, id="disallowed"),
    pytest.param({OLD: (301, "/new"), NEW: (301, "/private/setup")}, id="disallowed further on"),
    pytest.param({OLD: (301, ELSEWHERE), ELSEWHERE: page("Sign in")}, id="out of scope"),
    pytest.param({OLD: (301, "/deep" * 100)}, id="too deep"),
    pytest.param({OLD: (301, "https://user:secret@docs.example.com/new")}, id="with credentials"),
    pytest.param({OLD: (301, "/new"), NEW: BLANK}, id="no text there"),
]
# No answer to where it leads, or it leads to the page still.
NO_ANSWER = [
    pytest.param({OLD: TIMEOUT}, id="out of reach"),
    pytest.param({OLD: _refused(OLD)}, id="refused"),
    pytest.param({TARGET: TIMEOUT}, id="target out of reach"),
    pytest.param({TARGET: BLANK}, id="target without text"),
    # The address between may lead to the page as before.
    pytest.param({OLD: (301, "/new"), NEW: TIMEOUT}, id="out of reach on the way"),
    # A site that turns visitors away for a day often sends them to a sign-in or a block page.
    pytest.param({OLD: (301, "/new"), NEW: _refused(NEW)}, id="refused there"),
    # The old address itself, spelled with a slash: it told nothing of where it leads.
    pytest.param({OLD: (301, "/old/"), f"{OLD}/": _refused(f"{OLD}/")}, id="refused behind a slash"),
]


@pytest.fixture(params=[False, True], ids=["file by file", "rebuild"])
def indexed(request, remote_world, fake_web):
    """Index ``config`` over ``sites``; returns a function that syncs again and gives the pages left."""
    def _index(sites, config, expected):
        web = fake_web(sites)
        remote_world.ingest("website", config)
        assert set(remote_world.rows()) == expected

        def _sync(config=config):
            if request.param:
                remote_world.forget_manifest()
            remote_world.sync("website", config)
            left = set(remote_world.rows())
            assert {chunk["metadata"]["url"] for chunk in remote_world.store().get_chunks()} == left
            assert PRIVATE not in web.fetched
            return left

        return _sync
    return _index


def _web(*listed) -> dict:
    return {
        ROBOTS: RULES, SITEMAP: urlset(*listed), SITE: BLANK, OLD: TO_TARGET, OTHER_OLD: TO_TARGET,
        TARGET: page("Target"), BESIDE: page("Beside"), PRIVATE: page("Private"),
    }


@pytest.mark.unit
class TestAListedAddress:
    @pytest.mark.parametrize("discovery", ["sitemap", "auto"])
    def test_that_now_leads_to_a_disallowed_one_leaves_no_page(self, indexed, discovery):
        sites = _web(OLD)
        sync = indexed(sites, _site(discovery=discovery), {TARGET})
        sites[OLD] = (301, "/private/setup")

        assert sync() == set()

    @pytest.mark.parametrize("answers", LEADS_ELSEWHERE)
    def test_that_leads_elsewhere_keeps_no_old_target_beside_a_page_that_loads(self, indexed, answers):
        sites = _web(OLD, BESIDE)
        sync = indexed(sites, _site(), {TARGET, BESIDE})
        sites.update(answers)

        assert sync() == {BESIDE}

    @pytest.mark.parametrize("answers", NO_ANSWER[:3] + NO_ANSWER[4:])
    def test_with_no_answer_keeps_it(self, indexed, answers):
        sites = _web(OLD, BESIDE)
        sync = indexed(sites, _site(), {TARGET, BESIDE})
        sites.update(answers)

        assert sync() == {TARGET, BESIDE}

    @pytest.mark.parametrize("answers", NO_ANSWER)
    def test_with_no_answer_keeps_it_when_nothing_loads(self, indexed, answers):
        sites = _web(OLD)
        sync = indexed(sites, _site(), {TARGET})
        sites.update(answers)

        assert sync() == {TARGET}

    @pytest.mark.parametrize("answer", [TIMEOUT, BLANK])
    @pytest.mark.parametrize("listed, unread", [
        pytest.param([OLD, TARGET], TARGET, id="itself"), pytest.param([OLD, OTHER_OLD], OTHER_OLD, id="another way"),
    ])
    def test_leaves_a_page_still_listed_otherwise(self, indexed, listed, unread, answer):
        sites = _web(OLD, OTHER_OLD)
        sync = indexed(sites, _site(), {TARGET})
        sites.update({SITEMAP: urlset(*listed), OLD: (301, "/private/setup"), unread: answer})

        assert sync() == {TARGET}

    def test_that_became_a_page_of_its_own_and_moved_on(self, indexed):
        """Unchanged when asked, then read whole to move under its host: it leads to a disallowed address."""
        sites = _web(OLD, OTHER_OLD)
        sync = indexed(sites, _site(), {TARGET})
        sites.update({OLD: page("Old") + ({"ETag": '"v1"'},), OTHER_OLD: TIMEOUT})
        assert sync() == {OLD, TARGET}
        sites[SITEMAP] = urlset(OLD)
        blog = "https://blog.example.org/post"
        sites[blog] = page("Post")
        fetch = page_content.pinned_fetch_bytes

        def _fetch(url, *, headers=None, **kwargs):
            if url == OLD and "If-None-Match" not in (headers or {}):
                sites[OLD] = (301, "/private/setup")
            return fetch(url, headers=headers, **kwargs)

        config = _site()
        config["entries"].append({"url": blog, "mode": "page"})
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(page_content, "pinned_fetch_bytes", _fetch)
            assert sync(config) == {OLD, blog}


@pytest.mark.unit
class TestALinkedAddress:
    CONFIG = _site(discovery="links")

    @pytest.mark.parametrize("answers", LEADS_ELSEWHERE)
    def test_that_leads_elsewhere_keeps_no_old_target(self, indexed, answers):
        sites = _web()
        sites[SITE] = page("Home", links=["/old"])
        sync = indexed(sites, self.CONFIG, {SITE, TARGET})
        sites.update(answers)

        assert sync() == {SITE}

    def test_that_leads_elsewhere_keeps_none_when_nothing_loads(self, indexed):
        sites = _web()
        sites[SITE] = _links("/old")
        sync = indexed(sites, self.CONFIG, {TARGET})
        sites[OLD] = (301, "/private/setup")

        assert sync() == set()

    @pytest.mark.parametrize("answers", NO_ANSWER)
    def test_with_no_answer_keeps_it(self, indexed, answers):
        sites = _web()
        # A disallowed link too, so that robots.txt explains a load of nothing.
        sites[SITE] = _links("/old", "/private/x")
        sync = indexed(sites, self.CONFIG, {TARGET})
        sites.update(answers)

        assert sync() == {TARGET}


@pytest.mark.unit
class TestAPageEntry:
    # A page entry goes wherever it leads, robots.txt or not.
    ELSEWHERE = LEADS_ELSEWHERE[3:]

    @pytest.mark.parametrize("beside", [True, False])
    @pytest.mark.parametrize("answers", ELSEWHERE)
    def test_that_leads_elsewhere_keeps_no_old_target(self, indexed, answers, beside):
        config = _pages(OLD, BESIDE) if beside else _pages(OLD)
        stays = {BESIDE} if beside else set()
        sites = _web()
        sync = indexed(sites, config, {TARGET} | stays)
        sites.update(answers)

        assert sync() == stays

    @pytest.mark.parametrize("answers", NO_ANSWER)
    def test_with_no_answer_keeps_it(self, indexed, answers):
        sites = _web()
        sync = indexed(sites, _pages(OLD), {TARGET})
        sites.update(answers)

        assert sync() == {TARGET}

    def test_that_answers_with_no_text_behind_a_slash_keeps_it(self, indexed):
        """The hop is another spelling of the old address, not another page."""
        sites = _web()
        sync = indexed(sites, _pages(OLD), {TARGET})
        sites.update({OLD: (301, "/old/"), f"{OLD}/": BLANK})

        assert sync() == {TARGET}

    @pytest.mark.parametrize("answers, left", [
        ({OLD: (301, "/new"), NEW: BLANK}, {BESIDE}), ({OLD: TIMEOUT}, {TARGET, BESIDE}),
    ])
    def test_shields_its_target_from_robots_txt_only_while_it_may_lead_there(self, indexed, answers, left):
        sites = _web(BESIDE)
        config = _site()
        config["entries"].append({"url": OLD, "mode": "page"})
        sync = indexed(sites, config, {TARGET, BESIDE})
        # The site can't be listed whole, and the page is one of its own.
        sites.update({ROBOTS: ("text/plain", "User-agent: *\nDisallow: /to\n"), SITEMAP: TIMEOUT, **answers})

        assert sync() == left
