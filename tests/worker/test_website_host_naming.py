"""A Website source's pages are named by path while it spans one host, under a folder per host once it spans more.

A page that answers ``304 Not Modified`` keeps its chunks as they are; when a
host is added or removed the naming changes, so it is fetched whole to move.
The tracer's real ``remote_worker`` and ``WebsiteLoader`` over a fake web
(``tests/worker/test_document_tracer.py``).
"""

# The fixtures are imported from the tracer tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

import pytest

from tests.parser.remote.test_website_loader import page
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures taken by name
    SETUP_URL,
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
