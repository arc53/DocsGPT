"""A page whose URL path holds an empty segment (``/a//b``) gets the tree path its tree, chunks and row all share."""

import pytest

from docsgpt.api.user.sources.chunks import _chunk_matches_path
from docsgpt.parser import incremental
from docsgpt.parser.remote.base import dedupe_virtual_paths, url_to_virtual_path
from docsgpt.parser.remote.remote_documents import remote_identity, stamp_remote_documents
from docsgpt.parser.remote.website_loader import WebsiteLoader
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.document_identity import url_key
from docsgpt.worker import add_file_to_structure
from tests.parser.remote.test_website_loader import page, web  # noqa: F401 - web is a fixture

SOURCE_ID = "00000000-0000-0000-0000-000000000001"


def _page(url: str) -> Document:
    info = {"source": url, "file_path": url_to_virtual_path(url), **remote_identity(url_key, url, url=url)}
    document = Document(text=f"text of {url}", extra_info=info)
    stamp_remote_documents([document], SOURCE_ID)
    return document


def _tree_path(document: Document) -> str:
    tree: dict = {}
    add_file_to_structure(tree, document.extra_info["file_path"], "text/markdown", size_bytes=1, token_count=1)
    return next(iter(incremental.structure_files(tree)))


@pytest.mark.parametrize(
    "url, path",
    [
        ("https://x.io/a//b", "a/b.md"),
        ("https://x.io//a", "a.md"),
        ("https://x.io/a//b/", "a/b.md"),
        ("https://x.io/a///b?page=2", "a/b__page=2.md"),
        ("https://x.io//", "index.md"),
    ],
)
def test_an_empty_segment_is_dropped(url, path):
    assert url_to_virtual_path(url) == path


def test_an_empty_segment_is_dropped_under_the_host_folder():
    assert url_to_virtual_path("https://x.io/a//b", include_host=True) == "x.io/a/b.md"


def test_the_tree_the_chunks_and_the_row_share_the_path():
    document = _page("https://x.io/a//b")
    info = document.extra_info
    assert _tree_path(document) == info["path"] == info["file_path"] == "a/b.md"
    # Its key keeps the address as it is: the page is still the one at ``/a//b``.
    assert info["doc_key"] == url_key("https://x.io/a//b")
    assert _chunk_matches_path(info, _tree_path(document))


def test_the_page_beside_the_one_without_the_empty_segment_is_told_apart():
    pages = dedupe_virtual_paths([_page("https://x.io/a/b"), _page("https://x.io/a//b")])
    assert sorted(doc.extra_info["file_path"] for doc in pages) == ["a/b-2.md", "a/b.md"]


def test_a_page_kept_unchanged_at_its_old_path_is_fetched_again_to_move(web):  # noqa: F811
    """Indexed as ``a//b.md`` before: a ``304`` would leave it there, beside the tree's ``a/b.md``."""
    url = "https://x.io/a//b"
    web({url: page("B") + ({"ETag": '"v1"'},)})
    loader = WebsiteLoader()
    loader.previous = {url_key(url): {"http_etag": '"v1"'}}
    loader.held_paths = {url_key(url): "a//b.md"}

    docs = loader.load_data({"entries": [{"url": url, "mode": "page"}]})

    assert not loader.not_modified
    assert [doc.extra_info["file_path"] for doc in docs] == ["a/b.md"]


def test_a_page_kept_unchanged_at_its_path_stays_unfetched(web):  # noqa: F811
    url = "https://x.io/a//b"
    web({url: page("B") + ({"ETag": '"v1"'},)})
    loader = WebsiteLoader()
    loader.previous = {url_key(url): {"http_etag": '"v1"'}}
    loader.held_paths = {url_key(url): "a/b.md"}

    assert loader.load_data({"entries": [{"url": url, "mode": "page"}]}) == []
    assert len(loader.not_modified) == 1


def test_a_page_whose_move_fetch_fails_stays_kept_unchanged(web, monkeypatch):  # noqa: F811
    """The move's fetch failing is not the page gone: it stays as indexed, so a sync does not delete it."""
    import requests

    url = "https://x.io/a//b"
    fake = web({url: page("B") + ({"ETag": '"v1"'},)})
    asked = []

    def first_then_timeout(address, **kwargs):
        asked.append(address)
        if len(asked) > 1:
            raise requests.exceptions.Timeout("too slow")
        return fake(address, **kwargs)

    monkeypatch.setattr("docsgpt.parser.remote.page_content.pinned_fetch_bytes", first_then_timeout)
    loader = WebsiteLoader()
    loader.previous = {url_key(url): {"http_etag": '"v1"'}}
    loader.held_paths = {url_key(url): "a//b.md"}

    docs = loader.load_data({"entries": [{"url": url, "mode": "page"}]})

    assert len(asked) == 2 and docs == []
    assert loader.not_modified == {url_key(url)}
    assert loader.fetch_failed and not loader.gone
