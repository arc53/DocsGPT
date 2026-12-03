"""The same folder, repository, bucket or site is not added twice by the same owner.

A copy costs its own ingest, sync, storage and OCR; on 2026-11-27 two copies
of one 21.7M-token Drive folder took both ingest workers for five hours.
"""

import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, request
from sqlalchemy import text

from docsgpt.api.user.sources import duplicates
from docsgpt.security.encryption import encrypt_json
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.workspaces.principal import principal_id

CONNECTION = "33333333-3333-4333-8333-333333333333"


def _drive(**selection) -> dict:
    return {"provider": "google_drive", "file_ids": [], "folder_ids": [], "recursive": True, **selection}


# ---------------------------------------------------------------------------
# What makes two selections the same
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestSelectionIdentity:
    def test_a_connector_selection_is_its_account_and_what_was_picked(self):
        same = duplicates.selection_identity("google_drive", _drive(folder_ids=["a", "b"], file_ids=["f"]), CONNECTION)
        assert same is not None
        # The order the ids were picked in does not matter, nor does one named twice.
        assert same == duplicates.selection_identity(
            "google_drive", _drive(folder_ids=["b", "a", "b"], file_ids=["f"]), CONNECTION,
        )
        # A stored row names it ``connector:file`` and keeps the provider in its selection.
        assert same == duplicates.selection_identity(
            "connector:file", _drive(folder_ids=["a", "b"], file_ids=["f"]), CONNECTION,
        )

    @pytest.mark.parametrize("other", [
        _drive(folder_ids=["a", "c"], file_ids=["f"]),                      # another folder
        _drive(folder_ids=["a", "b"], file_ids=["f"], recursive=False),     # the same folders, without subfolders
        _drive(folder_ids=["a", "b"]),                                      # without the file
        _drive(folder_ids=["a", "b"], file_ids=["f"], provider="share_point"),
    ])
    def test_another_selection_is_another_source(self, other):
        picked = _drive(folder_ids=["a", "b"], file_ids=["f"])
        assert duplicates.selection_identity("google_drive", picked, CONNECTION) != duplicates.selection_identity(
            other["provider"], other, CONNECTION,
        )

    def test_another_account_is_another_source(self):
        picked = _drive(folder_ids=["a"])
        assert duplicates.selection_identity("google_drive", picked, CONNECTION) != duplicates.selection_identity(
            "google_drive", picked, "44444444-4444-4444-8444-444444444444",
        )

    def test_subfolders_say_nothing_of_a_selection_of_files_alone(self):
        assert duplicates.selection_identity(
            "google_drive", _drive(file_ids=["f"], recursive=True), CONNECTION,
        ) == duplicates.selection_identity("google_drive", _drive(file_ids=["f"], recursive=False), CONNECTION)

    def test_a_stored_selection_is_read_past_what_a_sync_left_in_it(self):
        stored = {**_drive(folder_ids=["a"]), "sync_fingerprint": "abc", "failed_files": [{"id": "x"}]}
        assert duplicates.selection_identity("connector:file", json.dumps(stored), CONNECTION) == (
            duplicates.selection_identity("google_drive", _drive(folder_ids=["a"]), CONNECTION)
        )

    def test_a_repository_is_its_owner_and_name_however_it_is_written(self):
        forms = [
            "https://github.com/Acme/API", "https://github.com/acme/api.git", "acme/api", "github.com/acme/api/",
            {"repo_url": "https://github.com/acme/api"},
        ]
        identities = {duplicates.selection_identity("github", form, None) for form in forms}
        assert len(identities) == 1 and None not in identities
        # Through a connection or without one, it is the same repository.
        assert duplicates.selection_identity("github", "acme/api", CONNECTION) in identities
        assert duplicates.selection_identity("github", "acme/web", None) not in identities

    def test_a_site_is_its_start_addresses(self):
        site = {"entries": [{"url": "https://docs.example.com/", "mode": "site", "max_pages": 100}]}
        same = {"entries": [{"url": "https://DOCS.example.com", "mode": "site", "max_pages": 500}],
                "skip": ["https://docs.example.com/changelog"]}
        assert duplicates.selection_identity("website", site, None) == duplicates.selection_identity(
            "website", same, None,
        )
        # A crawler source from before Website sources is the same site.
        assert duplicates.selection_identity("crawler", "https://docs.example.com/", None) == (
            duplicates.selection_identity("website", site, None)
        )
        page = {"entries": [{"url": "https://docs.example.com/", "mode": "page"}]}
        assert duplicates.selection_identity("website", page, None) != duplicates.selection_identity(
            "website", site, None,
        )
        other = {"entries": [{"url": "https://docs.example.com/guide", "mode": "site"}]}
        assert duplicates.selection_identity("website", other, None) != duplicates.selection_identity(
            "website", site, None,
        )

    def test_a_bucket_is_its_endpoint_name_and_prefix_never_its_keys(self):
        bucket = {"bucket": "scans", "prefix": "2025/", "aws_access_key_id": "AKIA1", "aws_secret_access_key": "s1"}
        rotated = {"bucket": "scans", "prefix": "2025/", "aws_access_key_id": "AKIA2", "aws_secret_access_key": "s2"}
        assert duplicates.selection_identity("s3", bucket, None) == duplicates.selection_identity(
            "s3", rotated, CONNECTION,
        )
        assert duplicates.selection_identity("s3", {"bucket": "scans", "prefix": "2024/"}, None) != (
            duplicates.selection_identity("s3", bucket, None)
        )
        assert duplicates.selection_identity(
            "s3", {**bucket, "endpoint_url": "https://nyc3.digitaloceanspaces.com"}, None,
        ) != duplicates.selection_identity("s3", bucket, None)

    @pytest.mark.parametrize("other", ["2025", "/2025/", "2025//", ""])
    def test_a_prefix_is_compared_as_s3_matches_it(self, other):
        """``2025`` also lists ``2025-summary.pdf``, and ``/2025/`` only keys that begin with a slash."""
        assert duplicates.selection_identity("s3", {"bucket": "scans", "prefix": other}, None) != (
            duplicates.selection_identity("s3", {"bucket": "scans", "prefix": "2025/"}, None)
        )

    @pytest.mark.parametrize("source_type, selection", [
        ("google_drive", _drive()), ("github", ""), ("github", None), ("website", {"entries": []}),
        ("s3", {"prefix": "x"}), ("local", None), (None, {"x": 1}),
    ])
    def test_nothing_picked_names_nothing(self, source_type, selection):
        assert duplicates.selection_identity(source_type, selection, CONNECTION) is None


# ---------------------------------------------------------------------------
# The owner's sources
# ---------------------------------------------------------------------------


def _source(conn, owner: str, name: str, selection, *, type="connector:file", connection=CONNECTION, **fields):
    row = SourcesRepository(conn).create(name, user_id=owner, type=type, remote_data=selection, **fields)
    if connection:
        conn.execute(
            text("UPDATE sources SET connection_id = CAST(:c AS uuid) WHERE id = :id"),
            {"c": connection, "id": row["id"]},
        )
    return str(row["id"])


@pytest.fixture
def connection(pg_conn):
    """A Drive account ``alice`` connected, under the id the stored selections name."""
    values = {
        "id": CONNECTION, "user_id": "alice", "provider": "google_drive", "connector_key": "google_drive",
        "auth_kind": "oauth", "status": "connected", "account_label": "alice@example.com",
        "encrypted_credentials": encrypt_json({"token_info": {}}, "alice"),
    }
    pg_conn.execute(
        text(
            f"INSERT INTO connector_sessions ({', '.join(values)}) "
            f"VALUES ({', '.join(':' + k for k in values)})"
        ),
        values,
    )
    return CONNECTION


@pytest.mark.unit
class TestFindDuplicate:
    def test_the_owners_source_of_the_same_selection_is_found(self, pg_conn, connection):
        existing = _source(pg_conn, "alice", "SUM CON EE (2025)", _drive(folder_ids=["b", "a"]))
        found = duplicates.find_duplicate(pg_conn, "alice", "google_drive", _drive(folder_ids=["a", "b"]), CONNECTION)
        assert found == {"id": existing, "name": "SUM CON EE (2025)", "type": "connector:file"}

    def test_another_selection_of_the_same_account_is_not(self, pg_conn, connection):
        _source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a"]))
        assert duplicates.find_duplicate(pg_conn, "alice", "google_drive", _drive(folder_ids=["z"]), CONNECTION) is None
        assert duplicates.find_duplicate(
            pg_conn, "alice", "google_drive", _drive(folder_ids=["a"], recursive=False), CONNECTION,
        ) is None

    def test_a_team_and_a_person_do_not_collide(self, pg_conn):
        """A team's connector source reads through the team's own connection; a repository has none to tell by."""
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        team = principal_id(str(TeamsRepository(pg_conn).create("Ops", "ops-duplicates", "alice")["id"]))
        mine = _source(pg_conn, "alice", "acme/api", "https://github.com/acme/api", type="github", connection=None)
        # The team has no such source: alice's own copy is hers.
        assert duplicates.find_duplicate(pg_conn, team, "github", "acme/api", None) is None
        theirs = _source(pg_conn, team, "Team API", "acme/api", type="github", connection=None)
        assert duplicates.find_duplicate(pg_conn, team, "github", "acme/api", None)["id"] == theirs
        assert duplicates.find_duplicate(pg_conn, "alice", "github", "acme/api", None)["id"] == mine
        assert duplicates.find_duplicate(pg_conn, "bob", "github", "acme/api", None) is None

    def test_a_source_from_before_this_check_counts_whatever_shape_its_selection_has(self, pg_conn):
        repo = _source(pg_conn, "alice", "acme/api", "https://github.com/acme/api", type="github", connection=None)
        site = _source(pg_conn, "alice", "Docs", {"url": "https://docs.example.com/"}, type="crawler", connection=None)
        assert duplicates.find_duplicate(pg_conn, "alice", "github", "ACME/api", None)["id"] == repo
        assert duplicates.find_duplicate(
            pg_conn, "alice", "website", {"entries": [{"url": "https://docs.example.com", "mode": "site"}]}, None,
        )["id"] == site

    def test_a_wiki_made_from_a_source_is_not_a_copy_of_it(self, pg_conn):
        _source(pg_conn, "alice", "Docs wiki", {"entries": [{"url": "https://docs.example.com/", "mode": "site"}]},
                type="website", connection=None, config={"kind": "wiki"})
        assert duplicates.find_duplicate(
            pg_conn, "alice", "website", {"entries": [{"url": "https://docs.example.com/", "mode": "site"}]}, None,
        ) is None

    def test_the_oldest_of_several_copies_is_the_one_named(self, pg_conn, connection):
        _source(pg_conn, "alice", "Handbook (2)", _drive(folder_ids=["a"]))
        first = _source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a"]))
        pg_conn.execute(
            text("UPDATE sources SET created_at = now() - interval '8 days' WHERE id = CAST(:id AS uuid)"),
            {"id": first},
        )
        found = duplicates.find_duplicate(pg_conn, "alice", "google_drive", _drive(folder_ids=["a"]), CONNECTION)
        assert found["id"] == first

    def test_a_row_it_cannot_read_is_passed_over(self, pg_conn, connection):
        _source(pg_conn, "alice", "Odd", "not json at all {")
        _source(pg_conn, "alice", "Empty", None)
        assert duplicates.find_duplicate(pg_conn, "alice", "google_drive", _drive(folder_ids=["a"]), CONNECTION) is None

    def test_whether_a_copy_was_asked_for(self):
        for yes in (True, "true", "True", "1", "yes", "on"):
            assert duplicates.allows_duplicate(yes) is True
        for no in (None, False, "", "false", "0", "no", 0):
            assert duplicates.allows_duplicate(no) is False


# ---------------------------------------------------------------------------
# The routes that create a source
# ---------------------------------------------------------------------------


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch.multiple("docsgpt.api.user.sources.upload", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.api.connector.connections", db_session=_yield, db_readonly=_yield), \
            patch.multiple("docsgpt.connectors.service", db_session=_yield, db_readonly=_yield):
        yield


def _queued():
    return MagicMock(side_effect=lambda *a, **kw: MagicMock(id=kw.get("task_id") or "task-1"))


def _claims(conn) -> int:
    """Task claims in ``task_dedup``, not counting the in-flight markers that point at them."""
    from docsgpt.storage.db.repositories.idempotency import IN_FLIGHT_MARKER

    return conn.execute(
        text("SELECT count(*) FROM task_dedup WHERE task_name <> :marker"), {"marker": IN_FLIGHT_MARKER},
    ).scalar()


def _post_remote(app, pg_conn, apply, *, source="google_drive", data=None, headers=None, user="alice", **form):
    from docsgpt.api.user.sources.upload import UploadRemote

    task = "ingest_connector_task" if source == "google_drive" else "ingest_remote"
    with _db(pg_conn), patch(f"docsgpt.api.user.sources.upload.{task}.apply_async", apply), \
            app.test_request_context(
                "/api/remote", method="POST", headers=headers or {},
                data={"user": user, "source": source, "name": "Again", "data": json.dumps(data), **form},
                content_type="multipart/form-data",
            ):
        request.decoded_token = {"sub": user}
        return UploadRemote().post()


def _drive_request(**selection) -> dict:
    return {"connection_id": CONNECTION, "folder_ids": ["a", "b"], "recursive": True, **selection}


@pytest.mark.unit
class TestRemoteUploadRefusesACopy:
    def test_the_same_selection_is_refused_with_the_source_it_is(self, app, pg_conn, connection):
        existing = _source(pg_conn, "alice", "SUM CON EE (2025)", _drive(folder_ids=["b", "a"]))
        apply = _queued()

        response = _post_remote(app, pg_conn, apply, data=_drive_request())

        assert response.status_code == 409
        apply.assert_not_called()
        body = response.get_json()
        assert body["success"] is False and body["code"] == "duplicate_source"
        # Its type tells the client which sync to offer.
        assert body["source"] == {"id": existing, "name": "SUM CON EE (2025)", "type": "connector:file"}
        assert "SUM CON EE (2025)" in body["error"]

    def test_it_is_refused_before_the_selection_is_listed_or_the_key_claimed(
        self, app, pg_conn, connection, monkeypatch,
    ):
        from docsgpt.api.user.sources import upload

        _source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a", "b"]))
        monkeypatch.setattr(upload, "preflight_selection", lambda *a, **k: pytest.fail("a copy was listed"))
        apply = _queued()

        response = _post_remote(app, pg_conn, apply, data=_drive_request(), headers={"Idempotency-Key": "copy-1"})

        assert response.status_code == 409
        assert pg_conn.execute(text("SELECT count(*) FROM task_dedup")).scalar() == 0

    @pytest.mark.parametrize("selection", [
        {"folder_ids": ["a", "c"]},
        {"folder_ids": ["a", "b"], "recursive": False},
        {"folder_ids": ["a", "b"], "file_ids": ["f"]},
    ])
    def test_another_selection_is_queued(self, app, pg_conn, connection, selection):
        _source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a", "b"]))
        apply = _queued()
        response = _post_remote(app, pg_conn, apply, data=_drive_request(**selection))
        assert response.status_code == 200 and apply.call_count == 1

    def test_a_copy_asked_for_is_queued(self, app, pg_conn, connection):
        """Two chunking configs of one folder: the API can still make a second source of it."""
        _source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a", "b"]))
        apply = _queued()
        response = _post_remote(app, pg_conn, apply, data=_drive_request(), allow_duplicate="true")
        assert response.status_code == 200 and apply.call_count == 1

    def test_a_repeat_of_the_request_that_made_the_source_is_still_answered_from_its_key(
        self, app, pg_conn, connection,
    ):
        apply = _queued()
        headers = {"Idempotency-Key": "made-it"}
        first = _post_remote(app, pg_conn, apply, data=_drive_request(), headers=headers)
        # Its ingest has finished: the source exists now.
        _source(pg_conn, "alice", "Again", _drive(folder_ids=["a", "b"]))

        again = _post_remote(app, pg_conn, apply, data=_drive_request(), headers=headers)

        assert first.status_code == again.status_code == 200
        assert again.get_json()["source_id"] == first.get_json()["source_id"] and apply.call_count == 1

    def test_a_second_submit_while_the_first_is_still_ingesting_joins_it(self, app, pg_conn, connection):
        """No source row exists until the first ingest ends: for hours, on a big folder."""
        apply = _queued()

        first = _post_remote(app, pg_conn, apply, data=_drive_request())
        second = _post_remote(app, pg_conn, apply, data=_drive_request(folder_ids=["b", "a"]))

        assert first.status_code == second.status_code == 200 and apply.call_count == 1
        assert second.get_json()["source_id"] == first.get_json()["source_id"]
        assert second.get_json()["in_flight"] is True
        # Another folder is its own ingest.
        other = _post_remote(app, pg_conn, apply, data=_drive_request(folder_ids=["z"]))
        assert other.get_json()["source_id"] != first.get_json()["source_id"] and apply.call_count == 2

    def test_a_first_ingest_that_ends_while_the_selection_is_listed_is_not_started_again(
        self, app, pg_conn, connection, monkeypatch,
    ):
        """Its source did not exist at the copy check and its ingest is gone by the join: the source is found after."""
        from docsgpt.api.user.sources import upload

        made = []
        monkeypatch.setattr(
            upload, "preflight_selection",
            lambda *a, **k: made.append(_source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a", "b"]))),
        )
        apply = _queued()

        response = _post_remote(app, pg_conn, apply, data=_drive_request(), headers={"Idempotency-Key": "late"})

        assert response.status_code == 409 and response.get_json()["source"]["id"] == made[0]
        apply.assert_not_called()
        # Its claim is released (the marker left pointing at it reads as nothing in flight).
        assert _claims(pg_conn) == 0

    def test_a_repository_whose_first_ingest_ends_before_the_join_is_not_started_again(
        self, app, pg_conn, monkeypatch,
    ):
        from docsgpt.api.user.sources import upload

        existing = _source(pg_conn, "alice", "acme/api", "https://github.com/acme/api", type="github", connection=None)
        # The copy check ran while the first ingest was still going: it found no source then.
        monkeypatch.setattr(upload, "source_copy", lambda *a, **k: None)
        apply = _queued()

        response = _post_remote(app, pg_conn, apply, source="github", data={"repo_url": "acme/api"})

        assert response.status_code == 409 and response.get_json()["source"]["id"] == existing
        apply.assert_not_called()
        assert _claims(pg_conn) == 0

    def test_a_repository_already_added_is_refused(self, app, pg_conn):
        existing = _source(pg_conn, "alice", "acme/api", "https://github.com/acme/api", type="github", connection=None)
        apply = _queued()

        response = _post_remote(
            app, pg_conn, apply, source="github", data={"repo_url": "https://github.com/Acme/API.git"},
        )

        assert response.status_code == 409 and response.get_json()["source"]["id"] == existing
        apply.assert_not_called()
        again = _post_remote(
            app, pg_conn, apply, source="github", data={"repo_url": "https://github.com/acme/api"},
            allow_duplicate="1",
        )
        assert again.status_code == 200 and apply.call_count == 1

    def test_a_refused_copy_leaves_its_idempotency_key_free(self, app, pg_conn):
        _source(pg_conn, "alice", "acme/api", "https://github.com/acme/api", type="github", connection=None)
        apply = _queued()
        headers = {"Idempotency-Key": "pick-again"}

        refused = _post_remote(app, pg_conn, apply, source="github", data={"repo_url": "acme/api"}, headers=headers)
        other = _post_remote(app, pg_conn, apply, source="github", data={"repo_url": "acme/web"}, headers=headers)

        assert refused.status_code == 409 and other.status_code == 200 and apply.call_count == 1

    def test_a_site_already_added_is_refused(self, app, pg_conn):
        site = {"entries": [{"url": "https://docs.example.com/", "mode": "site"}]}
        existing = _source(pg_conn, "alice", "Docs", site, type="website", connection=None)
        apply = _queued()
        response = _post_remote(app, pg_conn, apply, source="website", data=site)
        assert response.status_code == 409
        assert response.get_json()["source"] == {"id": existing, "name": "Docs", "type": "website"}
        apply.assert_not_called()

    def test_another_persons_source_is_not_a_copy(self, app, pg_conn):
        _source(pg_conn, "bob", "acme/api", "https://github.com/acme/api", type="github", connection=None)
        apply = _queued()
        response = _post_remote(app, pg_conn, apply, source="github", data={"repo_url": "acme/api"})
        assert response.status_code == 200 and apply.call_count == 1


def _setup(app, pg_conn, apply, sync: dict, headers=None):
    from docsgpt.api.connector.connections import ConnectionSetup

    with _db(pg_conn), patch("docsgpt.api.user.tasks.ingest_connector_task.apply_async", apply), \
            app.test_request_context(
                f"/api/connections/{CONNECTION}/setup", method="POST", headers=headers or {}, json={"sync": sync},
            ):
        request.decoded_token = {"sub": "alice"}
        return ConnectionSetup().post(CONNECTION)


@pytest.mark.unit
class TestConnectionSetupRefusesACopy:
    SYNC = {"items": {"folder_ids": ["a", "b"]}, "frequency": "weekly", "name": "Handbook"}

    def test_the_same_selection_is_refused_with_the_source_it_is(self, app, pg_conn, connection):
        existing = _source(pg_conn, "alice", "SUM CON EE (2025)", _drive(folder_ids=["b", "a"]))
        apply = _queued()

        response = _setup(app, pg_conn, apply, self.SYNC)

        assert response.status_code == 409
        apply.assert_not_called()
        body = response.get_json()
        assert body["code"] == "duplicate_source"
        assert body["source"] == {"id": existing, "name": "SUM CON EE (2025)", "type": "connector:file"}

    def test_another_selection_and_a_copy_asked_for_are_queued(self, app, pg_conn, connection):
        _source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a", "b"]))
        apply = _queued()
        other = _setup(app, pg_conn, apply, {**self.SYNC, "items": {"folder_ids": ["a"]}})
        copy = _setup(app, pg_conn, apply, {**self.SYNC, "allow_duplicate": True})
        assert other.status_code == copy.status_code == 200 and apply.call_count == 2

    def test_a_second_setup_while_the_first_is_still_ingesting_joins_it(self, app, pg_conn, connection):
        apply = _queued()
        first = _setup(app, pg_conn, apply, self.SYNC)
        second = _setup(app, pg_conn, apply, self.SYNC)
        assert first.status_code == second.status_code == 200 and apply.call_count == 1
        assert second.get_json()["sources"][0]["id"] == first.get_json()["sources"][0]["id"]

    def test_a_first_ingest_that_ends_while_the_selection_is_listed_is_answered_not_started_again(
        self, app, pg_conn, connection, monkeypatch,
    ):
        """The tools are made by then, so the sync is not refused: the source it already is is answered."""
        made = []
        monkeypatch.setattr(
            "docsgpt.parser.connectors.preflight.preflight_selection",
            lambda *a, **k: made.append(_source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a", "b"]))),
        )
        apply = _queued()

        response = _setup(app, pg_conn, apply, self.SYNC)

        assert response.status_code == 200
        apply.assert_not_called()
        (source,) = response.get_json()["sources"]
        assert (source["id"], source["task_id"], source["name"]) == (made[0], None, "Handbook")
        assert _claims(pg_conn) == 0

    def test_a_sync_the_broker_refused_leaves_its_key_free_for_the_retry(self, app, pg_conn, connection):
        """A claim left behind would answer the retry with a task that was never queued."""
        headers = {"Idempotency-Key": "setup-broker-down"}
        down = MagicMock(side_effect=ConnectionError("broker is down"))

        failed = _setup(app, pg_conn, down, self.SYNC, headers=headers)

        assert failed.status_code == 500 and down.call_count == 1
        apply = _queued()
        retried = _setup(app, pg_conn, apply, self.SYNC, headers=headers)
        # Queued this time, not answered from the claim of the task that never was.
        assert retried.status_code == 200 and apply.call_count == 1
        assert retried.get_json()["sources"][0]["task_id"] == apply.call_args.kwargs["task_id"]

    def test_the_caller_is_asked_for_pick_again_before_the_sync_is_queued(self, app, pg_conn, connection):
        """Between the listing and the queue a team's account may be reconnected by another Admin."""
        from docsgpt.api.connector import connections

        asked = []
        real = connections._access

        def _reassigned_meanwhile(conn, connection_id, user_id, action):
            asked.append(action)
            if len(asked) == 2:
                return None, connections._error("Only whoever connected it", 403, code="connection_picker_owner_only")
            return real(conn, connection_id, user_id, action)

        apply = _queued()
        with patch.object(connections, "_access", _reassigned_meanwhile):
            response = _setup(app, pg_conn, apply, self.SYNC)

        assert asked == ["pick", "pick"]
        assert response.status_code == 403 and response.get_json()["code"] == "connection_picker_owner_only"
        apply.assert_not_called()

    def test_a_repeat_of_the_request_that_made_the_source_is_answered_from_its_key(self, app, pg_conn, connection):
        apply = _queued()
        headers = {"Idempotency-Key": "setup-once"}
        first = _setup(app, pg_conn, apply, self.SYNC, headers=headers)
        _source(pg_conn, "alice", "Handbook", _drive(folder_ids=["a", "b"]))
        again = _setup(app, pg_conn, apply, self.SYNC, headers=headers)
        assert first.status_code == again.status_code == 200 and apply.call_count == 1
        assert again.get_json()["sources"][0]["id"] == first.get_json()["sources"][0]["id"]
