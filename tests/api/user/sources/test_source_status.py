"""What the sources listing says of a source's state: paused after failures, partly indexed, OCR skipped.

And the routes that resume a paused source: a person asking for a sync lifts the pause.
"""

import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from docsgpt.api.user.sources.routes import _ingest_limit, _ocr_skipped, _sync_paused
from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository

PAUSE = {
    "reason": "too_big_estimated", "since": "2026-11-27T18:24:00+00:00", "limit": 20_000_000, "count": 84_100_000,
    "tokens": 84_100_000, "files": 4048, "bytes": 7_600_000_000, "selection": "abc123",
}
PARTIAL = {
    "state": "partial", "indexed_files": 3120, "total_files": 4048, "skipped_files": 928,
    "indexed_tokens": 19_900_000, "limit": 20_000_000, "at": "2026-11-27T18:24:00+00:00",
}
SKIPPED = {"reason": "budget", "files": 214, "since": "2026-11-20T00:00:00+00:00", "period_start": "2026-11-01"}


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
    ), patch("docsgpt.api.connector.routes.db_session", _yield), patch(
        "docsgpt.api.connector.routes.db_readonly", _yield
    ), patch("docsgpt.connectors.service.db_session", _yield), patch(
        "docsgpt.connectors.service.db_readonly", _yield
    ):
        yield


@pytest.mark.unit
class TestListingFields:
    def test_a_pause_after_failures_carries_the_numbers_that_say_why(self):
        assert _sync_paused({"metadata": {"sync_paused": PAUSE}}) == {
            "reason": "too_big_estimated", "since": "2026-11-27T18:24:00+00:00",
            "detail": {"limit": 20_000_000, "count": 84_100_000, "tokens": 84_100_000, "files": 4048,
                       "bytes": 7_600_000_000},
        }

    def test_what_only_the_server_needs_stays_there(self):
        assert "selection" not in json.dumps(_sync_paused({"metadata": json.dumps({"sync_paused": PAUSE})}))

    def test_a_pause_for_want_of_a_payer_reads_as_before(self):
        row = {"metadata": {"sync_paused": {"reason": "sync_no_payer", "since": "2026-11-01", "extra": "x"}}}
        assert _sync_paused(row) == {"reason": "sync_no_payer", "since": "2026-11-01"}
        assert _sync_paused({"metadata": {"sync_paused": "yes"}}) == {"reason": None, "since": None}
        assert _sync_paused({"metadata": {}}) is None and _sync_paused({"metadata": "not json"}) is None

    def test_a_partly_indexed_source(self):
        assert _ingest_limit({"metadata": {"ingest_limit": PARTIAL}}) == PARTIAL
        assert _ingest_limit({"metadata": json.dumps({"ingest_limit": PARTIAL})}) == PARTIAL

    @pytest.mark.parametrize("metadata", [{}, None, "not json", {"ingest_limit": "partial"}, {"ingest_limit": {}}])
    def test_a_source_that_fits_has_none(self, metadata):
        assert _ingest_limit({"metadata": metadata}) is None

    def test_files_waiting_for_ocr(self):
        assert _ocr_skipped({"metadata": {"ocr_skipped": SKIPPED}}) == {
            "reason": "budget", "files": 214, "since": "2026-11-20T00:00:00+00:00",
        }

    @pytest.mark.parametrize("metadata", [{}, None, {"ocr_skipped": {"reason": "budget", "files": 0}}])
    def test_no_file_waiting_is_none(self, metadata):
        assert _ocr_skipped({"metadata": metadata}) is None


def _paused_source(pg_conn, user, **kwargs):
    src = SourcesRepository(pg_conn).create(kwargs.pop("name", "paused"), user_id=user, **kwargs)
    repo = SourcesRepository(pg_conn)
    repo.set_metadata_key(str(src["id"]), user, "sync_paused", PAUSE)
    repo.set_metadata_key(str(src["id"]), user, "sync_failures", {"count": 1, "reason": "too_big_estimated"})
    return src


def _metadata(pg_conn, src, user):
    return SourcesRepository(pg_conn).get(str(src["id"]), user)["metadata"]


class TestSyncNowResumes:
    def test_a_remote_sources_pause_is_lifted_and_the_sync_queued(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-resume-remote"
        src = _paused_source(pg_conn, user, type="crawler", remote_data=json.dumps({"url": "https://example.com"}))

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.sync_source.delay", return_value=MagicMock(id="task-1"),
        ) as delay, app.test_request_context(
            "/api/sync_source", method="POST", json={"source_id": str(src["id"])},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = SyncSource().post()

        assert response.status_code == 200 and delay.call_count == 1
        metadata = _metadata(pg_conn, src, user)
        assert "sync_paused" not in metadata and "sync_failures" not in metadata

    def test_a_refused_request_lifts_nothing(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-resume-wiki"
        src = _paused_source(
            pg_conn, user, type="crawler", config={"kind": "wiki"},
            remote_data=json.dumps({"url": "https://example.com"}),
        )

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sync_source", method="POST", json={"source_id": str(src["id"])},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            assert SyncSource().post().status_code == 400

        assert _metadata(pg_conn, src, user)["sync_paused"] == PAUSE

    def test_a_pause_for_want_of_a_payer_is_not_lifted_by_it(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-resume-nopayer"
        src = SourcesRepository(pg_conn).create(
            "s", user_id=user, type="crawler", remote_data=json.dumps({"url": "https://example.com"}),
        )
        no_payer = {"reason": "sync_no_payer", "since": "2026-11-01"}
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "sync_paused", no_payer)

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.sync_source.delay", return_value=MagicMock(id="task-1"),
        ), app.test_request_context("/api/sync_source", method="POST", json={"source_id": str(src["id"])}):
            from flask import request

            request.decoded_token = {"sub": user}
            SyncSource().post()

        assert _metadata(pg_conn, src, user)["sync_paused"] == no_payer

    def test_a_connector_sources_pause_is_lifted_too(self, app, pg_conn):
        from docsgpt.api.connector.routes import ConnectorSync

        user = "u-resume-connector"
        src = _paused_source(
            pg_conn, user, remote_data={"provider": "github", "file_ids": [], "folder_ids": []},
        )
        sessions = ConnectorSessionsRepository(pg_conn)
        session = sessions.upsert(user, "github", status="authorized")
        sessions.update(str(session["id"]), {"session_token": "st"})

        with _patch_db(pg_conn), patch(
            "docsgpt.api.connector.routes.ingest_connector_task.delay", return_value=MagicMock(id="task-2"),
        ) as delay, app.test_request_context(
            "/api/connectors/sync", method="POST", json={"source_id": str(src["id"]), "session_token": "st"},
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = ConnectorSync().post()

        assert response.status_code == 200 and delay.call_count == 1
        metadata = _metadata(pg_conn, src, user)
        assert "sync_paused" not in metadata and "sync_failures" not in metadata

    def test_a_database_failure_does_not_stop_the_sync(self, app, pg_conn):
        from docsgpt.api.user.sources import routes

        @contextmanager
        def _down():
            raise RuntimeError("database is down")
            yield  # pragma: no cover

        with app.app_context(), patch.object(routes, "db_session", _down):
            routes.resume_paused_sync("44444444-4444-4444-8444-444444444444", "u")
