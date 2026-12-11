"""The source config save answers from what it committed: it never reads the index for the hand-added chunk counts."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask

from docsgpt.api.user.sources.routes import SourceConfigResource
from docsgpt.storage.db.repositories.sources import SourcesRepository


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch("docsgpt.api.user.sources.routes.db_session", _yield), patch(
        "docsgpt.api.user.sources.routes.db_readonly", _yield
    ):
        yield


def _source(pg_conn, user, mark):
    src = SourcesRepository(pg_conn).create(
        "cfg", user_id=user, type="file", file_path=f"inputs/{user}/cfg",
        directory_structure={"a.md": {"type": "text/markdown"}},
    )
    SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", mark)
    return src


class _SlowStore:
    """An index whose listing never answers in time: a read inside the save fails it."""

    def __init__(self):
        self.listed = 0

    def get_chunks(self):
        self.listed += 1
        raise TimeoutError("index read timed out")


def _patch_config(app, pg_conn, user, src, body, store):
    with _patch_db(pg_conn), patch("docsgpt.api.user.sources.routes.get_vector_store", return_value=store), patch(
        "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
    ), app.test_request_context(f"/api/sources/{src['id']}/config", method="PATCH", json=body):
        from flask import request

        request.decoded_token = {"sub": user}
        return SourceConfigResource().patch(str(src["id"]))


def _saved_chunking(pg_conn, user, src):
    return SourcesRepository(pg_conn).get(str(src["id"]), user)["config"]["chunking"]["max_tokens"]


class TestTheConfigSaveReadsOnlyTheMark:
    def test_a_mark_listing_its_chunks_is_counted_without_reading_the_index(self, app, pg_conn):
        user = "u-cfg-mark-list"
        src = _source(pg_conn, user, [{"source": "a.md", "tokens": 3}, {"source": "gone.md", "tokens": 5}])

        store = _SlowStore()
        response = _patch_config(app, pg_conn, user, src, {"chunking": {"max_tokens": 800}}, store)

        assert response.status_code == 200
        assert response.json["requires_reingest"] is True
        assert response.json["manual_chunks"] == {"total": 2, "unattached": 1}
        assert store.listed == 0

    def test_a_mark_kept_as_true_leaves_the_counts_out_and_keeps_the_prompt(self, app, pg_conn):
        """Unknown, not none: the prompt offers the checkbox without a count; the tree open upgrades the mark."""
        user = "u-cfg-mark-true"
        src = _source(pg_conn, user, True)

        store = _SlowStore()
        response = _patch_config(app, pg_conn, user, src, {"chunking": {"max_tokens": 800}}, store)

        assert response.status_code == 200
        assert response.json["success"] is True
        assert response.json["requires_reingest"] is True
        assert "manual_chunks" not in response.json
        assert _saved_chunking(pg_conn, user, src) == 800
        assert store.listed == 0
        # The mark is left for the file tree to upgrade, off the save.
        assert SourcesRepository(pg_conn).get(str(src["id"]), user)["metadata"]["manual_chunks"] is True

    def test_counts_that_fail_after_the_commit_leave_a_saved_answer(self, app, pg_conn):
        user = "u-cfg-mark-fail"
        src = _source(pg_conn, user, [{"source": "a.md"}])

        with patch("docsgpt.api.user.sources.routes.manual_chunk_counts", side_effect=RuntimeError("boom")):
            response = _patch_config(app, pg_conn, user, src, {"chunking": {"max_tokens": 800}}, _SlowStore())

        assert response.status_code == 200
        assert response.json["success"] is True
        assert response.json["requires_reingest"] is True
        assert "manual_chunks" not in response.json
        assert _saved_chunking(pg_conn, user, src) == 800
