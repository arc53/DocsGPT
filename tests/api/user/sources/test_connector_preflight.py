"""A connector selection too big to ingest is refused by the request, before any task is queued."""

import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, request
from sqlalchemy import text

from docsgpt.core.settings import settings
from docsgpt.parser.connectors import preflight
from docsgpt.parser.connectors.base import BaseConnectorLoader, FileEntry, SelectionListing
from docsgpt.security.encryption import encrypt_json
from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository


class _Loader(BaseConnectorLoader):
    """A connector that lists ``count`` text files of ``size`` bytes each, or fails with ``error``."""

    def __init__(self, count=4, size=4000, error=None):
        super().__init__()
        self.count, self.size, self.error = count, size, error
        self.listed = []

    def load_data(self, inputs):
        return []

    def download_to_directory(self, local_dir, source_config=None):
        raise AssertionError("a preflight never downloads")

    def list_selection(self, source_config):
        self.listed.append(source_config)
        if self.error is not None:
            raise self.error
        return SelectionListing(entries=[
            FileEntry(id=str(i), path=f"{i}.txt", size=self.size, mime_type="text/plain") for i in range(self.count)
        ])


@pytest.fixture
def app():
    return Flask(__name__)


@pytest.fixture(autouse=True)
def _preflight_on(monkeypatch):
    """The check is off for every other test (``tests/conftest.py``); here it runs."""
    monkeypatch.setattr(settings, "INGEST_PREFLIGHT_TIMEOUT", 20)


@pytest.fixture
def lists(monkeypatch):
    """Make the preflight list with the given loader."""

    def use(loader):
        monkeypatch.setattr(
            preflight.ConnectorCreator, "create_connector",
            staticmethod(lambda source_type, session_token=None, connection_id=None: loader),
        )
        return loader

    return use


@contextmanager
def _upload_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch.multiple("docsgpt.api.user.sources.upload", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.connectors.service", db_session=_yield, db_readonly=_yield):
        yield


def _queued():
    return MagicMock(side_effect=lambda *a, **kw: MagicMock(id=kw.get("task_id") or "task-1"))


def _post_remote(app, pg_conn, apply, headers=None, folder_ids=("root",), retriever=None, config=None):
    from docsgpt.api.user.sources.upload import UploadRemote

    repo = ConnectorSessionsRepository(pg_conn)
    session = repo.upsert("u", "google_drive", status="authorized")
    repo.update(str(session["id"]), {"session_token": "tok"})
    selection = {"session_token": "tok", "folder_ids": list(folder_ids), "recursive": True}
    if retriever is not None:
        selection["retriever"] = retriever
    form = {"user": "u", "source": "google_drive", "name": "Dump", "data": json.dumps(selection)}
    if config is not None:
        form["config"] = json.dumps(config)
    with _upload_db(pg_conn), patch(
        "docsgpt.api.user.sources.upload.ingest_connector_task.apply_async", apply,
    ), app.test_request_context(
        "/api/remote", method="POST", headers=headers or {}, data=form, content_type="multipart/form-data",
    ):
        request.decoded_token = {"sub": "u"}
        return UploadRemote().post()


@pytest.mark.unit
class TestRemoteUploadPreflight:
    def test_a_selection_clearly_over_the_cap_is_refused_before_queueing(self, app, pg_conn, lists, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)
        loader = lists(_Loader(count=4, size=4000))
        apply = _queued()

        response = _post_remote(app, pg_conn, apply)

        assert response.status_code == 413
        apply.assert_not_called()
        body = response.get_json()
        assert body["success"] is False and body["code"] == "too_big_estimated"
        assert body["limit"] == 1000
        assert body["estimate"] == {"files": 4, "bytes": 16_000, "unknown_size_files": 0, "tokens": 4000}
        assert "about 4K tokens" in body["error"] and "limit 1K" in body["error"]
        assert loader.listed == [{"file_ids": [], "folder_ids": ["root"], "recursive": True}]

    def test_too_many_files_are_refused_before_queueing(self, app, pg_conn, lists, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 3)
        lists(_Loader(count=4, size=10))
        apply = _queued()

        response = _post_remote(app, pg_conn, apply)

        assert response.status_code == 413
        apply.assert_not_called()
        body = response.get_json()
        assert body["code"] == "too_many_files" and body["limit"] == 3 and "estimate" not in body

    def test_a_selection_within_the_cap_is_queued(self, app, pg_conn, lists):
        lists(_Loader(count=4, size=4000))
        apply = _queued()

        response = _post_remote(app, pg_conn, apply)

        assert response.status_code == 200
        assert apply.call_count == 1
        assert apply.call_args.kwargs["kwargs"]["folder_ids"] == ["root"]

    def test_a_listing_that_fails_does_not_block_the_ingest(self, app, pg_conn, lists):
        lists(_Loader(error=RuntimeError("provider down")))
        apply = _queued()

        response = _post_remote(app, pg_conn, apply)

        assert response.status_code == 200 and apply.call_count == 1

    def test_the_key_is_not_claimed_while_the_selection_is_listed(self, app, pg_conn, lists, monkeypatch):
        """A duplicate request arriving during the listing must not be told a task is running."""
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)
        loader = lists(_Loader(count=4, size=4000))
        seen = []
        listing = loader.list_selection

        def list_and_look(source_config):
            seen.append(pg_conn.execute(text("SELECT count(*) FROM task_dedup")).scalar())
            return listing(source_config)

        loader.list_selection = list_and_look
        apply = _queued()

        response = _post_remote(app, pg_conn, apply, headers={"Idempotency-Key": "listed-first"})

        assert response.status_code == 413
        assert seen == [0]
        assert pg_conn.execute(text("SELECT count(*) FROM task_dedup")).scalar() == 0

    def test_a_repeat_of_an_accepted_request_is_answered_from_its_key_without_listing_again(
        self, app, pg_conn, lists,
    ):
        loader = lists(_Loader(count=4, size=4000))
        apply = _queued()
        headers = {"Idempotency-Key": "accepted-once"}

        first = _post_remote(app, pg_conn, apply, headers=headers)
        # The folder has grown past the cap since: the task already queued is still the answer.
        loader.size = 10**9
        again = _post_remote(app, pg_conn, apply, headers=headers)

        assert first.status_code == again.status_code == 200
        assert again.get_json()["task_id"] == first.get_json()["task_id"]
        assert apply.call_count == 1 and len(loader.listed) == 1

    def test_a_request_the_route_refuses_anyway_is_not_listed(self, app, pg_conn, lists):
        from docsgpt.api.user.sources.upload import UploadRemote

        loader = lists(_Loader(count=4, size=4000))
        apply = _queued()
        with _upload_db(pg_conn), patch(
            "docsgpt.api.user.sources.upload.ingest_connector_task.apply_async", apply,
        ), app.test_request_context(
            "/api/remote", method="POST",
            data={
                "user": "u", "source": "google_drive", "name": "Dump",
                "data": json.dumps({"connection_id": "00000000-0000-0000-0000-000000000000", "folder_ids": ["x"]}),
            },
            content_type="multipart/form-data",
        ):
            request.decoded_token = {"sub": "u"}
            response = UploadRemote().post()

        assert response.status_code == 401
        assert loader.listed == [] and apply.call_count == 0

    def test_a_refusal_leaves_the_idempotency_key_free_for_a_smaller_pick(self, app, pg_conn, lists, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)
        loader = lists(_Loader(count=4, size=4000))
        apply = _queued()
        headers = {"Idempotency-Key": "preflight-retry"}

        refused = _post_remote(app, pg_conn, apply, headers=headers)
        loader.count = 1
        loader.size = 400
        accepted = _post_remote(app, pg_conn, apply, headers=headers)

        assert refused.status_code == 413
        assert accepted.status_code == 200 and apply.call_count == 1


@pytest.mark.unit
class TestOnlyTheOwnersConnectionIsListed:
    """A request that names a connection it may not build from is refused by the route; nothing is listed for it."""

    DATA = {"source": "google_drive", "data": json.dumps({"connection_id": "c-1", "folder_ids": ["root"]})}

    def test_a_personal_request_naming_another_owners_connection_lists_nothing(self, lists, monkeypatch):
        from types import SimpleNamespace

        from docsgpt.api.user.sources import upload
        from docsgpt.connectors import service

        loader = lists(_Loader(count=4, size=10**9))
        monkeypatch.setattr(
            service, "resolve_request_connection",
            lambda user, source, config: {"id": "c-1", "user_id": "someone-else", "provider": "google_drive"},
        )
        workspace = SimpleNamespace(is_team=False)

        assert upload._oversized_connector_selection("u", "u", workspace, self.DATA) is None
        assert loader.listed == []

    def test_a_team_member_refused_the_teams_connection_lists_nothing(self, pg_conn, lists, monkeypatch):
        from types import SimpleNamespace

        from docsgpt.api.user.sources import upload

        loader = lists(_Loader(count=4, size=10**9))
        asked = []

        def _refuse(conn, user, owner, connection_id, source):
            asked.append((user, owner, connection_id, source))
            return None, MagicMock(status_code=403)

        monkeypatch.setattr(upload, "team_connection_for_new_source", _refuse)
        workspace = SimpleNamespace(is_team=True)

        with _upload_db(pg_conn):
            answer = upload._oversized_connector_selection("u", "team:t1", workspace, self.DATA)

        # Not this check's refusal to give: the route gives it. And the account is never read.
        assert answer is None and loader.listed == []
        assert asked == [("u", "team:t1", "c-1", "google_drive")]

    def test_the_owners_own_connection_is_listed(self, lists, monkeypatch):
        from types import SimpleNamespace

        from docsgpt.api.user.sources import upload
        from docsgpt.connectors import service

        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)
        loader = lists(_Loader(count=4, size=4000))
        monkeypatch.setattr(
            service, "resolve_request_connection",
            lambda user, source, config: {"id": "c-1", "user_id": "u", "provider": "google_drive"},
        )

        with Flask(__name__).test_request_context("/api/remote"):
            answer = upload._oversized_connector_selection("u", "u", SimpleNamespace(is_team=False), self.DATA)

        assert answer is not None and answer.status_code == 413 and len(loader.listed) == 1


@contextmanager
def _connections_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch.multiple("docsgpt.api.connector.connections", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.connectors.service", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.api.user.sources.upload", db_session=_yield, db_readonly=_yield):
        yield


def _setup(app, pg_conn, apply, headers=None):
    from docsgpt.api.connector.connections import ConnectionSetup

    values = {
        "user_id": "alice", "provider": "google_drive", "connector_key": "google_drive", "auth_kind": "oauth",
        "status": "connected", "account_label": "alice@example.com",
        "encrypted_credentials": encrypt_json({"token_info": {}}, "alice"),
    }
    cid = str(pg_conn.execute(
        text(
            f"INSERT INTO connector_sessions ({', '.join(values)}) "
            f"VALUES ({', '.join(':' + k for k in values)}) RETURNING id"
        ),
        values,
    ).scalar())
    with _connections_db(pg_conn), patch("docsgpt.api.user.tasks.ingest_connector_task.apply_async", apply), \
            app.test_request_context(
                f"/api/connections/{cid}/setup", method="POST", headers=headers or {},
                json={"sync": {"items": {"folder_ids": ["f1"]}, "frequency": "weekly", "name": "Handbook"}},
            ):
        request.decoded_token = {"sub": "alice"}
        return cid, ConnectionSetup().post(cid)


@pytest.mark.unit
class TestConnectorRetriever:
    """A connector upload's ``data.retriever`` lands in the source's config, its only record now."""

    def _config(self, app, pg_conn, lists, **kwargs):
        lists(_Loader(count=1, size=10))
        apply = _queued()
        response = _post_remote(app, pg_conn, apply, **kwargs)
        assert response.status_code == 200, response.get_json()
        return apply.call_args.kwargs["kwargs"]["config"]

    def test_the_selection_retriever_goes_into_the_config(self, app, pg_conn, lists):
        config = self._config(app, pg_conn, lists, retriever="hybrid")
        assert config["retrieval"]["retriever"] == "hybrid"

    def test_it_joins_a_config_that_names_none(self, app, pg_conn, lists):
        config = self._config(
            app, pg_conn, lists, retriever="hybrid", config={"retrieval": {"chunks": 9}},
        )
        assert (config["retrieval"]["retriever"], config["retrieval"]["chunks"]) == ("hybrid", 9)

    def test_a_retriever_the_config_names_wins(self, app, pg_conn, lists):
        config = self._config(
            app, pg_conn, lists, retriever="hybrid", config={"retrieval": {"retriever": "classic"}},
        )
        assert config["retrieval"]["retriever"] == "classic"

    def test_without_one_nothing_is_added(self, app, pg_conn, lists):
        assert self._config(app, pg_conn, lists) is None

    def test_a_blank_retriever_in_the_config_is_no_retriever(self, app, pg_conn, lists):
        config = self._config(
            app, pg_conn, lists, retriever="hybrid", config={"retrieval": {"retriever": "  "}},
        )
        assert config["retrieval"]["retriever"] == "hybrid"

    @pytest.mark.parametrize("named", [{"retriever": "bogus"}, {"config": {"retrieval": {"retriever": "bogus"}}}])
    def test_an_unknown_retriever_is_refused(self, app, pg_conn, lists, named):
        lists(_Loader(count=1, size=10))
        apply = _queued()
        response = _post_remote(app, pg_conn, apply, **named)
        assert response.status_code == 400
        assert response.get_json()["message"] == "Unknown retriever 'bogus'."
        apply.assert_not_called()

    def test_a_retrieval_that_is_not_an_object_is_refused(self, app, pg_conn, lists):
        lists(_Loader(count=1, size=10))
        apply = _queued()
        response = _post_remote(app, pg_conn, apply, retriever="hybrid", config={"retrieval": "broken"})
        assert response.status_code == 400
        apply.assert_not_called()


@pytest.mark.unit
class TestConnectionSetupPreflight:
    def test_a_selection_clearly_over_the_cap_is_refused_before_queueing(self, app, pg_conn, lists, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)
        loader = lists(_Loader(count=4, size=4000))
        apply = _queued()

        _, response = _setup(app, pg_conn, apply)

        assert response.status_code == 413
        apply.assert_not_called()
        body = response.get_json()
        assert body["success"] is False and body["code"] == "too_big_estimated"
        assert body["estimate"]["tokens"] == 4000 and body["limit"] == 1000
        assert loader.listed == [{"file_ids": [], "folder_ids": ["f1"], "recursive": True}]

    def test_a_selection_within_the_cap_is_queued(self, app, pg_conn, lists):
        lists(_Loader(count=4, size=4000))
        apply = _queued()

        cid, response = _setup(app, pg_conn, apply)

        assert response.status_code == 200
        assert apply.call_args.kwargs["kwargs"]["connection_id"] == cid

    def test_a_repeat_of_an_accepted_setup_is_answered_from_its_key_without_listing_again(
        self, app, pg_conn, lists, monkeypatch,
    ):
        from docsgpt.api.connector.connections import ConnectionSetup

        loader = lists(_Loader(count=4, size=4000))
        apply = _queued()
        headers = {"Idempotency-Key": "setup-accepted-once"}

        cid, first = _setup(app, pg_conn, apply, headers=headers)
        loader.size = 10**9
        with _connections_db(pg_conn), patch("docsgpt.api.user.tasks.ingest_connector_task.apply_async", apply), \
                app.test_request_context(
                    f"/api/connections/{cid}/setup", method="POST", headers=headers,
                    json={"sync": {"items": {"folder_ids": ["f1"]}, "frequency": "weekly", "name": "Handbook"}},
                ):
            request.decoded_token = {"sub": "alice"}
            again = ConnectionSetup().post(cid)

        assert first.status_code == again.status_code == 200
        assert again.get_json()["sources"][0]["task_id"] == first.get_json()["sources"][0]["task_id"]
        assert apply.call_count == 1 and len(loader.listed) == 1

    def test_a_refusal_claims_no_idempotency_key(self, app, pg_conn, lists, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)
        lists(_Loader(count=4, size=4000))
        apply = _queued()

        _, response = _setup(app, pg_conn, apply, headers={"Idempotency-Key": "setup-preflight"})

        assert response.status_code == 413
        claimed = pg_conn.execute(text("SELECT count(*) FROM task_dedup")).scalar()
        assert claimed == 0
