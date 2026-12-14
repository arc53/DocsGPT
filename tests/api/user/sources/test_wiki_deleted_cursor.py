"""Paging the wiki's deleted pages by the last one listed (GET /wiki/deleted?after=), so a restore between
requests neither skips nor repeats a page."""

import uuid

import pytest
from flask import Flask

from tests.api.user.sources.test_wiki_routes import _call, _wiki_with_page


@pytest.fixture
def app():
    return Flask(__name__)


def _delete_pages(pg_conn, sid, owner, count):
    from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

    pages = WikiPagesRepository(pg_conn)
    edit = WikiEdit(actor=owner, channel="human")
    for n in range(count):
        pages.upsert(sid, f"/p{n}.md", str(n), edit=edit)
        pages.delete_by_path(sid, f"/p{n}.md", edit=edit)
    return pages, edit


class TestDeletedPagesAfter:
    def test_a_restore_between_requests_skips_no_page(self, app, pg_conn):
        owner = "u-del-after"
        sid, _ = _wiki_with_page(pg_conn, owner)
        pages, edit = _delete_pages(pg_conn, sid, owner, 5)

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?limit=2")
        first = response.json["pages"]
        assert response.json["has_more"] is True
        # Someone restores a page already listed before the next request.
        pages.restore(sid, first[0]["id"], edit, expected_version=0)

        seen = [p["path"] for p in first]
        after = first[-1]["id"]
        for _ in range(5):
            response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?limit=2&after={after}")
            assert response.status_code == 200
            batch = response.json["pages"]
            seen += [p["path"] for p in batch]
            if not response.json["has_more"]:
                break
            after = batch[-1]["id"]
        assert not response.json["has_more"]
        assert sorted(seen) == [f"/p{n}.md" for n in range(5)]

    def test_after_a_page_restored_since_still_continues_after_it(self, app, pg_conn):
        owner = "u-del-after-gone"
        sid, _ = _wiki_with_page(pg_conn, owner)
        pages, edit = _delete_pages(pg_conn, sid, owner, 3)

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?limit=1")
        [last] = response.json["pages"]
        pages.restore(sid, last["id"], edit, expected_version=0)
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?after={last['id']}")
        rest = [p["path"] for p in response.json["pages"]]
        assert len(rest) == 2 and last["path"] not in rest

    def test_an_after_that_is_no_revision_id_is_400(self, app, pg_conn):
        owner = "u-del-after-bad"
        sid, _ = _wiki_with_page(pg_conn, owner)
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?after=nope")
        assert response.status_code == 400

    @pytest.mark.parametrize("foreign", [True, False])
    def test_an_after_this_wiki_does_not_hold_is_409_not_the_end_of_the_list(self, app, pg_conn, foreign):
        owner = "u-del-after-other"
        sid, _ = _wiki_with_page(pg_conn, owner)
        other, _ = _wiki_with_page(pg_conn, owner)
        _delete_pages(pg_conn, sid, owner, 2)
        _delete_pages(pg_conn, other, owner, 1)
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{other}/wiki/deleted")
        after = response.json["pages"][0]["id"] if foreign else str(uuid.uuid4())
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?after={after}")
        assert response.status_code == 409
        assert response.json["success"] is False
        assert "pages" not in response.json

    def test_an_after_whose_tombstone_was_pruned_since_is_409_not_the_end_of_the_list(self, app, pg_conn, monkeypatch):
        import docsgpt.storage.db.repositories.wiki_pages as wiki_pages

        monkeypatch.setattr(wiki_pages, "WIKI_REVISIONS_KEPT", 2)
        owner = "u-del-after-pruned"
        sid, _ = _wiki_with_page(pg_conn, owner)
        pages, edit = _delete_pages(pg_conn, sid, owner, 3)
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?limit=1")
        assert response.json["has_more"] is True
        [last] = response.json["pages"]
        # The page is brought back and edited until its tombstone is pruned from its history.
        restored = pages.restore(sid, last["id"], edit, expected_version=0)
        for n in range(2):
            pages.upsert(sid, restored["path"], f"edit {n}", edit=edit)

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?limit=1&after={last['id']}")
        assert response.status_code == 409
        assert response.json["success"] is False
        assert "pages" not in response.json
