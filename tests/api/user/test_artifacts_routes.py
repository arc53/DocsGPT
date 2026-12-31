"""Route-layer tests for the artifacts API (parent-derived authz).

Metadata, restore and delete are Flask-RESTX resources driven through a test
request context. The download is a native-async Starlette route
(``docsgpt/api/user/artifacts/download.py``) driven through Starlette's
``TestClient``, with the JWT decoder patched to the caller's claims.
"""

from __future__ import annotations

import io
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import request
from sqlalchemy import text
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import StreamingResponse
from starlette.testclient import TestClient

from docsgpt.api.user.artifacts import authz
from docsgpt.api.user.artifacts.download import artifact_download_routes, download_artifact
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.shared_conversations import (
    SharedConversationsRepository,
)
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from tests.asgi_stream import stream_then_disconnect


OWNER = "artifact_owner"
STRANGER = "artifact_stranger"
SHARED_USER = "artifact_shared_user"


@pytest.fixture
def _patch_db(pg_conn, monkeypatch):
    """Redirect the routes' ``db_readonly`` / ``db_session`` to the test conn."""

    @contextmanager
    def _use_conn():
        yield pg_conn

    monkeypatch.setattr("docsgpt.api.user.artifacts.routes.db_readonly", _use_conn)
    monkeypatch.setattr("docsgpt.api.user.artifacts.routes.db_session", _use_conn)
    monkeypatch.setattr("docsgpt.api.user.artifacts.download.db_readonly", _use_conn)
    return pg_conn


@pytest.fixture
def token_owner():
    return {"sub": OWNER, "email": "owner@example.com"}


def _make_conversation(conn, user_id=OWNER):
    return ConversationsRepository(conn).create(user_id, name="conv")


def _make_workflow(conn, user_id=OWNER):
    res = conn.execute(
        text("INSERT INTO workflows (user_id, name) VALUES (:u, 'wf') RETURNING id"),
        {"u": user_id},
    )
    return str(res.fetchone()[0])


def _make_agent(conn, user_id=OWNER, key="secret-key"):
    return AgentsRepository(conn).create(user_id, "widget-agent", "active", key=key)


def _make_agent_conversation(conn, agent_id, user_id=OWNER):
    return ConversationsRepository(conn).create(
        user_id, name="conv", agent_id=str(agent_id)
    )


def _make_message(conn, conversation_id, prompt="q", response="a"):
    return ConversationsRepository(conn).append_message(
        conversation_id, {"prompt": prompt, "response": response}
    )


def _wire_api_key(monkeypatch, conn):
    """Point ``resolve_principal``'s own readonly conn at the test conn.

    ``resolve_principal`` opens ``db_readonly`` inside authz to resolve the
    api_key via the real ``find_by_key``, so it must see the seeded agent row.
    """
    from contextlib import contextmanager as _cm

    @_cm
    def _use_conn():
        yield conn

    monkeypatch.setattr(authz, "db_readonly", _use_conn)


def _make_artifact(conn, **kwargs):
    return ArtifactsRepository(conn).create_artifact(
        kwargs.pop("user_id", OWNER),
        kwargs.pop("kind", "document"),
        **kwargs,
    )


def _call(flask_app, resource_cls, *args, token=None, query=None, json_body=None, method="get"):
    with flask_app.app_context():
        with flask_app.test_request_context(query_string=query or {}, json=json_body):
            request.decoded_token = token
            resource = resource_cls()
            return getattr(resource, method)(*args)


def _download(artifact_id, *, token=None, query=None, headers=None):
    """GET the native-async download route; ``token`` is what the JWT decoder returns."""
    client = TestClient(Starlette(routes=artifact_download_routes))
    with patch("docsgpt.api.asgi_auth.handle_auth", return_value=token):
        return client.get(
            f"/api/artifacts/{artifact_id}/download",
            params=query or {},
            headers=headers or {},
            follow_redirects=False,
        )


class _FakeStorage:
    def __init__(self, data: bytes = b""):
        self._data = data
        self.deleted: list = []
        self.opened: list = []

    def get_file(self, path):
        handle = io.BytesIO(self._data)
        self.opened.append(handle)
        return handle

    def generate_presigned_url(self, path, expires_in=300):
        return f"https://signed.example/{path}?exp={expires_in}"

    def delete_file(self, path):
        self.deleted.append(path)
        return True


def _use_storage(monkeypatch, storage, strategy="backend"):
    """Serve downloads from ``storage`` under the given ``URL_STRATEGY``."""
    monkeypatch.setattr(
        "docsgpt.api.user.artifacts.download.StorageCreator.get_storage",
        lambda: storage,
    )
    monkeypatch.setattr(
        "docsgpt.api.user.artifacts.download.settings.URL_STRATEGY",
        strategy,
        raising=False,
    )
    return storage


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestListArtifacts:
    def test_owner_lists_conversation_artifacts(
        self, _patch_db, flask_app, token_owner
    ):
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        conv = _make_conversation(_patch_db)
        conv_id = str(conv["id"])
        _make_artifact(_patch_db, conversation_id=conv_id, title="a1")
        _make_artifact(_patch_db, conversation_id=conv_id, title="a2")

        resp = _call(
            flask_app, ListArtifacts, token=token_owner,
            query={"conversation_id": conv_id},
        )
        assert resp.status_code == 200
        assert len(resp.json["artifacts"]) == 2

    def test_list_carries_the_current_versions_file(
        self, _patch_db, flask_app, token_owner
    ):
        """A run's artifact card shows its file type, so the list names the current file."""
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        wf_id = _make_workflow(_patch_db, OWNER)
        run = WorkflowRunsRepository(_patch_db).create(wf_id, OWNER, "completed")
        _make_artifact(
            _patch_db,
            workflow_run_id=str(run["id"]),
            title="Q3 QBR",
            filename="qbr.pdf",
            mime_type="application/pdf",
        )

        resp = _call(
            flask_app, ListArtifacts, token=token_owner,
            query={"workflow_run_id": str(run["id"])},
        )
        assert resp.status_code == 200
        (item,) = resp.json["artifacts"]
        assert item["filename"] == "qbr.pdf"
        assert item["mime_type"] == "application/pdf"
        assert item["current_version"] == 1

    def test_stranger_denied_conversation_list(
        self, _patch_db, flask_app
    ):
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        conv = _make_conversation(_patch_db)
        _make_artifact(_patch_db, conversation_id=str(conv["id"]))

        resp = _call(
            flask_app, ListArtifacts,
            token={"sub": STRANGER},
            query={"conversation_id": str(conv["id"])},
        )
        assert resp.status_code == 403

    def test_no_filter_scopes_to_user(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        owner_conv = _make_conversation(_patch_db)
        owned = _make_artifact(
            _patch_db, conversation_id=str(owner_conv["id"]), user_id=OWNER
        )
        stranger = _make_artifact(
            _patch_db, conversation_id=str(_make_conversation(_patch_db)["id"]),
            user_id=STRANGER,
        )

        resp = _call(flask_app, ListArtifacts, token=token_owner)
        assert resp.status_code == 200
        # The owner id is accounting-only and must not leak in the summary.
        assert all("user_id" not in a for a in resp.json["artifacts"])
        returned_ids = {a["id"] for a in resp.json["artifacts"]}
        assert str(owned["id"]) in returned_ids
        assert str(stranger["id"]) not in returned_ids

    def test_unauthenticated_401(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        resp = _call(flask_app, ListArtifacts, token=None)
        assert resp.status_code == 401

    def test_non_uuid_conversation_id_400(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        # A malformed id must be rejected before reaching CAST(:id AS uuid),
        # which would otherwise raise a DataError and poison the transaction.
        resp = _call(
            flask_app, ListArtifacts, token=token_owner,
            query={"conversation_id": "not-a-uuid"},
        )
        assert resp.status_code == 400

    def test_non_uuid_workflow_run_id_400(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        resp = _call(
            flask_app, ListArtifacts, token=token_owner,
            query={"workflow_run_id": "1234"},
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Get + versions
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestGetArtifact:
    def test_owner_gets_artifact_with_versions(
        self, _patch_db, flask_app, token_owner
    ):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        conv = _make_conversation(_patch_db)
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]), spec={"body": "v1"}
        )
        ArtifactsRepository(_patch_db).append_version(art["id"], spec={"body": "v2"})

        resp = _call(flask_app, GetArtifact, art["id"], token=token_owner)
        assert resp.status_code == 200
        assert resp.json["artifact"]["current_version"] == 2
        assert len(resp.json["artifact"]["versions"]) == 2
        assert resp.json["artifact"]["spec"] == {"body": "v2"}

    def test_stranger_denied_403(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        conv = _make_conversation(_patch_db)
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))

        resp = _call(flask_app, GetArtifact, art["id"], token={"sub": STRANGER})
        assert resp.status_code == 403

    def test_missing_parent_fails_closed(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import GetArtifact
        from sqlalchemy import text

        conv = _make_conversation(_patch_db)
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        # Delete the parent conversation -> the artifact must no longer be reachable.
        _patch_db.execute(
            text("DELETE FROM conversations WHERE id = CAST(:id AS uuid)"),
            {"id": str(conv["id"])},
        )

        resp = _call(flask_app, GetArtifact, art["id"], token=token_owner)
        assert resp.status_code == 403

    def test_unknown_artifact_404(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        resp = _call(flask_app, GetArtifact, str(uuid.uuid4()), token=token_owner)
        assert resp.status_code == 404

    def test_workflow_run_owner_access(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        wf_id = _make_workflow(_patch_db, OWNER)
        run = WorkflowRunsRepository(_patch_db).create(wf_id, OWNER, "completed")
        art = _make_artifact(_patch_db, workflow_run_id=str(run["id"]))

        resp = _call(flask_app, GetArtifact, art["id"], token=token_owner)
        assert resp.status_code == 200

        resp_other = _call(
            flask_app, GetArtifact, art["id"], token={"sub": STRANGER}
        )
        assert resp_other.status_code == 403


@pytest.mark.unit
class TestGetArtifactVersion:
    def test_version_returns_spec(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import GetArtifactVersion

        conv = _make_conversation(_patch_db)
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]), spec={"body": "one"}
        )
        resp = _call(flask_app, GetArtifactVersion, art["id"], 1, token=token_owner)
        assert resp.status_code == 200
        assert resp.json["version"]["spec"] == {"body": "one"}

    def test_missing_version_404(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import GetArtifactVersion

        conv = _make_conversation(_patch_db)
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        resp = _call(flask_app, GetArtifactVersion, art["id"], 99, token=token_owner)
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Shared-conversation inheritance
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestSharedAccess:
    def test_shared_with_user_can_get(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        conv = _make_conversation(_patch_db)
        ConversationsRepository(_patch_db).add_shared_user(str(conv["id"]), SHARED_USER)
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))

        resp = _call(flask_app, GetArtifact, art["id"], token={"sub": SHARED_USER})
        assert resp.status_code == 200

    def test_shared_with_user_can_download(self, _patch_db, monkeypatch):
        conv = _make_conversation(_patch_db)
        ConversationsRepository(_patch_db).add_shared_user(str(conv["id"]), SHARED_USER)
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]),
            filename="f.bin", storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        _use_storage(monkeypatch, _FakeStorage(b"SHARED"))

        resp = _download(art["id"], token={"sub": SHARED_USER})
        assert resp.status_code == 200
        assert resp.content == b"SHARED"

    def test_share_token_holder_can_download(self, _patch_db, monkeypatch):
        conv = _make_conversation(_patch_db)
        # Attach to the first message so it falls inside the first_n_queries snapshot.
        msg = _make_message(_patch_db, str(conv["id"]))
        art = _make_artifact(
            _patch_db,
            conversation_id=str(conv["id"]),
            message_id=str(msg["id"]),
            filename="report.pdf",
            mime_type="application/pdf",
            storage_path="inputs/owner/artifacts/x/v1/report.pdf",
        )
        share = SharedConversationsRepository(_patch_db).create(
            str(conv["id"]), OWNER, first_n_queries=1
        )
        _use_storage(monkeypatch, _FakeStorage(b"PDFDATA"))

        # Anonymous link holder (no JWT) supplies the share token.
        resp = _download(art["id"], token=None, query={"share_token": str(share["uuid"])})
        assert resp.status_code == 200
        assert resp.content == b"PDFDATA"

    def test_anonymous_without_share_token_denied(self, _patch_db, monkeypatch):
        conv = _make_conversation(_patch_db)
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]),
            storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        _use_storage(monkeypatch, _FakeStorage(b"SECRET"))

        resp = _download(art["id"], token=None)
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Share-token snapshot scoping (first_n_queries)
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestShareTokenSnapshotScope:
    """A share link exposes only artifacts within its first_n_queries snapshot."""

    def _seed(self, conn, first_n=1):
        conv = _make_conversation(conn)
        conv_id = str(conv["id"])
        m0 = _make_message(conn, conv_id, prompt="q0")  # position 0 (in snapshot)
        m1 = _make_message(conn, conv_id, prompt="q1")  # position 1 (outside)
        in_art = _make_artifact(
            conn, conversation_id=conv_id, message_id=str(m0["id"]),
            title="in", filename="in.pdf",
            storage_path="inputs/owner/artifacts/in/v1/in.pdf",
        )
        out_art = _make_artifact(
            conn, conversation_id=conv_id, message_id=str(m1["id"]),
            title="out", filename="out.pdf",
            storage_path="inputs/owner/artifacts/out/v1/out.pdf",
        )
        null_art = _make_artifact(
            conn, conversation_id=conv_id, message_id=None, title="null",
            filename="null.pdf",
            storage_path="inputs/owner/artifacts/null/v1/null.pdf",
        )
        share = SharedConversationsRepository(conn).create(
            conv_id, OWNER, first_n_queries=first_n
        )
        return conv_id, in_art, out_art, null_art, str(share["uuid"])

    def test_share_token_list_only_snapshot(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        conv_id, in_art, out_art, null_art, token = self._seed(_patch_db)
        resp = _call(
            flask_app, ListArtifacts, token=None,
            query={"conversation_id": conv_id, "share_token": token},
        )
        assert resp.status_code == 200
        ids = {a["id"] for a in resp.json["artifacts"]}
        assert str(in_art["id"]) in ids
        assert str(out_art["id"]) not in ids  # outside first_n_queries
        assert str(null_art["id"]) not in ids  # NULL message_id -> not in snapshot

    def test_share_token_get_in_snapshot_200(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        _, in_art, _out, _null, token = self._seed(_patch_db)
        resp = _call(
            flask_app, GetArtifact, in_art["id"], token=None,
            query={"share_token": token},
        )
        assert resp.status_code == 200

    def test_share_token_get_names_no_chat_message_or_run(self, _patch_db, flask_app):
        """A promptable link's page has the agent's key, which could go on with a chat whose id it knows."""
        from docsgpt.api.user.artifacts.routes import GetArtifact

        conv_id, in_art, _out, _null, token = self._seed(_patch_db)
        resp = _call(flask_app, GetArtifact, in_art["id"], token=None, query={"share_token": token})
        artifact = resp.json["artifact"]
        assert (artifact["conversation_id"], artifact["message_id"], artifact["workflow_run_id"]) == (None, None, None)
        assert conv_id not in resp.get_data(as_text=True)

        owners = _call(flask_app, GetArtifact, in_art["id"], token={"sub": OWNER})
        assert owners.json["artifact"]["conversation_id"] == conv_id

    def test_share_token_get_out_of_snapshot_403(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        _, _in, out_art, _null, token = self._seed(_patch_db)
        resp = _call(
            flask_app, GetArtifact, out_art["id"], token=None,
            query={"share_token": token},
        )
        assert resp.status_code == 403

    def test_share_token_null_message_id_denied(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        _, _in, _out, null_art, token = self._seed(_patch_db)
        resp = _call(
            flask_app, GetArtifact, null_art["id"], token=None,
            query={"share_token": token},
        )
        assert resp.status_code == 403

    def test_share_token_download_in_snapshot_200(self, _patch_db, monkeypatch):
        _, in_art, _out, _null, token = self._seed(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"INDATA"))
        resp = _download(in_art["id"], token=None, query={"share_token": token})
        assert resp.status_code == 200
        assert resp.content == b"INDATA"

    def test_share_token_download_out_of_snapshot_403(self, _patch_db, monkeypatch):
        _, _in, out_art, _null, token = self._seed(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"OUTDATA"))
        resp = _download(out_art["id"], token=None, query={"share_token": token})
        assert resp.status_code == 403

    def test_share_token_download_null_message_id_403(self, _patch_db, monkeypatch):
        _, _in, _out, null_art, token = self._seed(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"NULLDATA"))
        resp = _download(null_art["id"], token=None, query={"share_token": token})
        assert resp.status_code == 403

    def test_owner_sees_all_artifacts(self, _patch_db, flask_app, token_owner):
        # Snapshot scoping is share-token-only: the owner lists every artifact and
        # can fetch one attached to a message outside the first_n_queries snapshot.
        from docsgpt.api.user.artifacts.routes import GetArtifact, ListArtifacts

        conv_id, in_art, out_art, null_art, _token = self._seed(_patch_db)
        listed = _call(
            flask_app, ListArtifacts, token=token_owner,
            query={"conversation_id": conv_id},
        )
        assert listed.status_code == 200
        ids = {a["id"] for a in listed.json["artifacts"]}
        assert {str(in_art["id"]), str(out_art["id"]), str(null_art["id"])} <= ids

        got = _call(flask_app, GetArtifact, out_art["id"], token=token_owner)
        assert got.status_code == 200

    def test_shared_with_collaborator_sees_all_artifacts(self, _patch_db, flask_app):
        # A read-only shared_with collaborator (JWT) is not snapshot-scoped either.
        from docsgpt.api.user.artifacts.routes import GetArtifact, ListArtifacts

        conv_id, in_art, out_art, null_art, _token = self._seed(_patch_db)
        ConversationsRepository(_patch_db).add_shared_user(conv_id, SHARED_USER)

        listed = _call(
            flask_app, ListArtifacts, token={"sub": SHARED_USER},
            query={"conversation_id": conv_id},
        )
        assert listed.status_code == 200
        ids = {a["id"] for a in listed.json["artifacts"]}
        assert {str(in_art["id"]), str(out_art["id"]), str(null_art["id"])} <= ids

        got = _call(
            flask_app, GetArtifact, out_art["id"], token={"sub": SHARED_USER}
        )
        assert got.status_code == 200


# ---------------------------------------------------------------------------
# Download (native-async route)
# ---------------------------------------------------------------------------
def _seed_download(conn, **over):
    conv = _make_conversation(conn)
    defaults = dict(
        conversation_id=str(conv["id"]),
        filename="deck.pptx",
        mime_type="application/vnd.ms-powerpoint",
        storage_path="inputs/owner/artifacts/x/v1/deck.pptx",
    )
    defaults.update(over)
    return _make_artifact(conn, **defaults)


@pytest.mark.unit
class TestDownloadArtifact:
    def test_local_streams_bytes_with_content_disposition(
        self, _patch_db, token_owner, monkeypatch
    ):
        art = _seed_download(_patch_db)
        storage = _use_storage(monkeypatch, _FakeStorage(b"BINARY"))

        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 200
        assert resp.content == b"BINARY"
        assert resp.headers["content-disposition"] == 'attachment; filename="deck.pptx"'
        assert resp.headers["content-type"] == "application/vnd.ms-powerpoint"
        assert storage.opened[0].closed

    def test_missing_mime_type_defaults_to_octet_stream(
        self, _patch_db, token_owner, monkeypatch
    ):
        art = _seed_download(_patch_db, mime_type=None)
        _use_storage(monkeypatch, _FakeStorage(b"X"))
        resp = _download(art["id"], token=token_owner)
        assert resp.headers["content-type"] == "application/octet-stream"

    def test_missing_filename_falls_back_to_artifact_id(
        self, _patch_db, token_owner, monkeypatch
    ):
        art = _seed_download(_patch_db, filename=None)
        _use_storage(monkeypatch, _FakeStorage(b"X"))
        resp = _download(art["id"], token=token_owner)
        assert resp.headers["content-disposition"] == f'attachment; filename="artifact-{art["id"]}"'

    def test_disk_file_streamed_in_chunks_and_closed(
        self, _patch_db, token_owner, monkeypatch, tmp_path
    ):
        # A real file handle is read off the event loop, chunk by chunk.
        payload = bytes(range(256)) * 800  # 204_800 bytes -> 4 chunks
        path = tmp_path / "deck.pptx"
        path.write_bytes(payload)
        handles = []

        class _DiskStorage:
            def get_file(self, _path):
                handle = open(path, "rb")
                handles.append(handle)
                return handle

        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _DiskStorage())
        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 200
        assert resp.content == payload
        assert handles[0].closed

    def test_explicit_version_served(self, _patch_db, token_owner, monkeypatch):
        art = _seed_download(_patch_db)
        ArtifactsRepository(_patch_db).append_version(
            art["id"], filename="deck-v2.pptx", storage_path="inputs/owner/artifacts/x/v2/deck.pptx",
        )
        seen_paths = []

        class _PathStorage(_FakeStorage):
            def get_file(self, path):
                seen_paths.append(path)
                return super().get_file(path)

        _use_storage(monkeypatch, _PathStorage(b"V1"))
        resp = _download(art["id"], token=token_owner, query={"version": "1"})
        assert resp.status_code == 200
        assert seen_paths == ["inputs/owner/artifacts/x/v1/deck.pptx"]

        _download(art["id"], token=token_owner)
        assert seen_paths[-1] == "inputs/owner/artifacts/x/v2/deck.pptx"

    def test_invalid_version_400(self, _patch_db, token_owner, monkeypatch):
        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"X"))
        resp = _download(art["id"], token=token_owner, query={"version": "latest"})
        assert resp.status_code == 400
        assert resp.json() == {"success": False, "message": "Invalid version"}

    def test_unknown_version_404(self, _patch_db, token_owner, monkeypatch):
        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"X"))
        resp = _download(art["id"], token=token_owner, query={"version": "7"})
        assert resp.status_code == 404
        assert resp.json() == {"success": False, "message": "Version not found"}

    def test_version_without_file_404(self, _patch_db, token_owner, monkeypatch):
        art = _seed_download(_patch_db, storage_path=None)
        _use_storage(monkeypatch, _FakeStorage(b"X"))
        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 404
        assert resp.json() == {"success": False, "message": "No file for this version"}

    def test_missing_bytes_404(self, _patch_db, token_owner, monkeypatch):
        class _GoneStorage(_FakeStorage):
            def get_file(self, path):
                raise FileNotFoundError(path)

        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _GoneStorage())
        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 404
        assert resp.json() == {"success": False, "message": "File not found"}

    def test_storage_failure_400(self, _patch_db, token_owner, monkeypatch):
        class _BrokenStorage(_FakeStorage):
            def get_file(self, path):
                raise RuntimeError("backend exploded")

        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _BrokenStorage())
        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 400
        assert resp.json() == {"success": False}

    def test_s3_strategy_redirects_to_presigned(self, _patch_db, token_owner, monkeypatch):
        art = _seed_download(_patch_db)
        storage = _use_storage(monkeypatch, _FakeStorage(b"unused"), strategy="s3")

        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 302
        assert resp.headers["location"] == (
            "https://signed.example/inputs/owner/artifacts/x/v1/deck.pptx?exp=300"
        )
        assert storage.opened == []

    def test_s3_strategy_disposition_url_returns_json(
        self, _patch_db, token_owner, monkeypatch
    ):
        # ?disposition=url opts into a JSON envelope (for a top-level browser
        # navigation) instead of the CORS-blocked cross-origin 302.
        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"unused"), strategy="s3")

        resp = _download(art["id"], token=token_owner, query={"disposition": "url"})
        assert resp.status_code == 200
        assert resp.json()["success"] is True
        assert resp.json()["url"].startswith("https://signed.example/")
        # The envelope carries a distinctive media type so the client keys off
        # a server signal, not the JSON body shape (open-redirect gadget guard).
        assert resp.headers["content-type"] == "application/vnd.docsgpt.artifact-url+json"

    def test_s3_strategy_accept_json_returns_json(self, _patch_db, token_owner, monkeypatch):
        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"unused"), strategy="s3")

        resp = _download(art["id"], token=token_owner, headers={"Accept": "application/json"})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/vnd.docsgpt.artifact-url+json"

    def test_stranger_denied(self, _patch_db, monkeypatch):
        art = _seed_download(_patch_db)
        storage = _use_storage(monkeypatch, _FakeStorage(b"SECRET"))
        resp = _download(art["id"], token={"sub": STRANGER})
        assert resp.status_code == 403
        assert resp.json() == {"success": False, "message": "Forbidden"}
        assert storage.opened == []

    def test_invalid_bearer_401_with_decoder_payload(self, _patch_db, monkeypatch):
        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"X"))
        err = {"message": "Authentication error: invalid token", "error": "invalid_token"}
        resp = _download(art["id"], token=err)
        assert resp.status_code == 401
        assert resp.json() == err

    def test_s3_strategy_misconfigured_backend_500(
        self, _patch_db, token_owner, monkeypatch
    ):
        class _NoPresignStorage:
            def get_file(self, path):
                return io.BytesIO(b"unused")

            def generate_presigned_url(self, path, expires_in=300):
                raise NotImplementedError("backend cannot mint presigned URLs")

        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _NoPresignStorage(), strategy="s3")

        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 500
        assert resp.json() == {"success": False, "message": "Storage misconfigured"}

    def test_crlf_filename_sanitized_in_header(self, _patch_db, token_owner, monkeypatch):
        art = _seed_download(_patch_db, filename='a"\r\nInjected: x.txt')
        _use_storage(monkeypatch, _FakeStorage(b"X"))
        resp = _download(art["id"], token=token_owner)
        disposition = resp.headers["content-disposition"]
        assert "\r" not in disposition and "\n" not in disposition
        assert disposition == 'attachment; filename="aInjected: x.txt"'
        assert "injected" not in resp.headers

    def test_unicode_filename_served_with_rfc5987_header(self, _patch_db, token_owner, monkeypatch):
        # Latin-1 header encoding used to reject this and return 400 after
        # opening the file.
        art = _seed_download(_patch_db, filename="报告.pdf", mime_type="application/pdf")
        storage = _use_storage(monkeypatch, _FakeStorage(b"PDF"))
        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 200
        assert resp.content == b"PDF"
        assert resp.headers["content-disposition"] == (
            f'attachment; filename="artifact-{art["id"]}.pdf"; '
            "filename*=UTF-8''%E6%8A%A5%E5%91%8A.pdf"
        )
        assert storage.opened[0].closed

    def test_accented_filename_keeps_readable_ascii_fallback(self, _patch_db, token_owner, monkeypatch):
        art = _seed_download(_patch_db, filename="résumé final.pdf")
        _use_storage(monkeypatch, _FakeStorage(b"CV"))
        resp = _download(art["id"], token=token_owner)
        assert resp.status_code == 200
        assert resp.headers["content-disposition"] == (
            'attachment; filename="resume final.pdf"; '
            "filename*=UTF-8''r%C3%A9sum%C3%A9%20final.pdf"
        )

    def test_disk_file_closed_off_the_event_loop(self, _patch_db, token_owner, monkeypatch):
        import threading

        class _TrackedHandle:
            """A non-BytesIO handle, like LocalStorage's open file."""

            def __init__(self, data: bytes):
                self._buf = io.BytesIO(data)
                self.close_thread = None

            def read(self, size=-1):
                return self._buf.read(size)

            def close(self):
                self.close_thread = threading.current_thread().name

        handle = _TrackedHandle(b"DISK")

        class _HandleStorage(_FakeStorage):
            def get_file(self, path):
                return handle

        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _HandleStorage())
        resp = _download(art["id"], token=token_owner)
        assert resp.content == b"DISK"
        assert handle.close_thread == "AnyIO worker thread"

    def test_non_uuid_id_404(self, _patch_db, token_owner):
        resp = _download("legacy-mongo-objectid-aabbcc", token=token_owner)
        assert resp.status_code == 404
        assert resp.json() == {"success": False, "message": "Artifact not found"}

    def test_unknown_artifact_404(self, _patch_db, token_owner):
        resp = _download(str(uuid.uuid4()), token=token_owner)
        assert resp.status_code == 404


@pytest.mark.unit
@pytest.mark.asyncio
class TestDownloadStreaming:
    async def test_download_is_streamed_not_buffered(self, _patch_db, token_owner, monkeypatch):
        # The body must be a chunked stream, not the whole object read into memory.
        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"Z" * 200_000))
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": f"/api/artifacts/{art['id']}/download",
                "path_params": {"artifact_id": str(art["id"])},
                "headers": [],
                "query_string": b"",
            }
        )
        with patch("docsgpt.api.asgi_auth.handle_auth", return_value=token_owner):
            resp = await download_artifact(request)
        assert isinstance(resp, StreamingResponse)
        chunks = [chunk async for chunk in resp.body_iterator]
        assert [len(chunk) for chunk in chunks] == [65536, 65536, 65536, 3392]

    async def test_client_disconnect_closes_file(
        self, _patch_db, token_owner, monkeypatch, tmp_path
    ):
        path = tmp_path / "big.bin"
        path.write_bytes(b"B" * (1024 * 1024))
        handles = []

        class _DiskStorage:
            def get_file(self, _path):
                handle = open(path, "rb")
                handles.append(handle)
                return handle

        art = _seed_download(_patch_db)
        _use_storage(monkeypatch, _DiskStorage())
        with patch("docsgpt.api.asgi_auth.handle_auth", return_value=token_owner):
            status, _, chunks = await stream_then_disconnect(
                Starlette(routes=artifact_download_routes),
                f"/api/artifacts/{art['id']}/download",
                chunks_before_disconnect=1,
            )
        assert status == 200
        assert chunks[0] == b"B" * 65536
        assert handles[0].closed


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestRestoreArtifact:
    def test_restore_appends_new_version(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import RestoreArtifact

        conv = _make_conversation(_patch_db)
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]), spec={"body": "v1"}
        )
        ArtifactsRepository(_patch_db).append_version(art["id"], spec={"body": "v2"})

        resp = _call(
            flask_app, RestoreArtifact, art["id"], token=token_owner,
            json_body={"version": 1}, method="post",
        )
        assert resp.status_code == 200
        assert resp.json["version"]["version"] == 3
        assert resp.json["version"]["spec"] == {"body": "v1"}
        assert ArtifactsRepository(_patch_db).get_artifact(art["id"])["current_version"] == 3

    def test_restore_missing_version_field_400(
        self, _patch_db, flask_app, token_owner
    ):
        from docsgpt.api.user.artifacts.routes import RestoreArtifact

        conv = _make_conversation(_patch_db)
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        resp = _call(
            flask_app, RestoreArtifact, art["id"], token=token_owner,
            json_body={}, method="post",
        )
        assert resp.status_code == 400

    def test_restore_stranger_denied(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import RestoreArtifact

        conv = _make_conversation(_patch_db)
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        resp = _call(
            flask_app, RestoreArtifact, art["id"], token={"sub": STRANGER},
            json_body={"version": 1}, method="post",
        )
        assert resp.status_code == 403

    def test_restore_anonymous_share_token_holder_denied(
        self, _patch_db, flask_app
    ):
        # A share link inherits read/download access only; restore is a WRITE and
        # an anonymous link holder must NOT be able to mutate the artifact.
        from docsgpt.api.user.artifacts.routes import RestoreArtifact

        conv = _make_conversation(_patch_db)
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]), spec={"body": "v1"}
        )
        ArtifactsRepository(_patch_db).append_version(art["id"], spec={"body": "v2"})
        share = SharedConversationsRepository(_patch_db).create(str(conv["id"]), OWNER)

        resp = _call(
            flask_app, RestoreArtifact, art["id"], token=None,
            query={"share_token": str(share["uuid"])},
            json_body={"version": 1}, method="post",
        )
        assert resp.status_code == 403
        # The artifact is unchanged (still at version 2, not reverted/appended).
        assert ArtifactsRepository(_patch_db).get_artifact(art["id"])["current_version"] == 2

    def test_restore_shared_with_collaborator_denied(self, _patch_db, flask_app):
        # A read-only ``shared_with`` collaborator can GET but not restore.
        from docsgpt.api.user.artifacts.routes import RestoreArtifact

        conv = _make_conversation(_patch_db)
        ConversationsRepository(_patch_db).add_shared_user(str(conv["id"]), SHARED_USER)
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        ArtifactsRepository(_patch_db).append_version(art["id"], spec={"body": "v2"})

        resp = _call(
            flask_app, RestoreArtifact, art["id"], token={"sub": SHARED_USER},
            json_body={"version": 1}, method="post",
        )
        assert resp.status_code == 403


@pytest.mark.unit
class TestDeleteArtifact:
    def _seed(self, conn, **over):
        conv = _make_conversation(conn)
        defaults = dict(
            conversation_id=str(conv["id"]),
            filename="f.bin",
            storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        defaults.update(over)
        return _make_artifact(conn, **defaults)

    def test_owner_deletes_and_reaps_bytes(
        self, _patch_db, flask_app, token_owner, monkeypatch
    ):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        art = self._seed(_patch_db)
        storage = _FakeStorage()
        monkeypatch.setattr(
            "docsgpt.api.user.artifacts.routes.StorageCreator.get_storage",
            lambda: storage,
        )
        resp = _call(flask_app, GetArtifact, art["id"], token=token_owner, method="delete")
        assert resp.status_code == 200
        assert ArtifactsRepository(_patch_db).get_artifact(art["id"]) is None
        assert "inputs/owner/artifacts/x/v1/f.bin" in storage.deleted

    def test_stranger_denied(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        art = self._seed(_patch_db)
        resp = _call(
            flask_app, GetArtifact, art["id"], token={"sub": STRANGER}, method="delete"
        )
        assert resp.status_code == 403
        assert ArtifactsRepository(_patch_db).get_artifact(art["id"]) is not None

    def test_share_token_holder_denied(self, _patch_db, flask_app):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        conv = _make_conversation(_patch_db)
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        share = SharedConversationsRepository(_patch_db).create(str(conv["id"]), OWNER)
        resp = _call(
            flask_app, GetArtifact, art["id"], token=None,
            query={"share_token": str(share["uuid"])}, method="delete",
        )
        assert resp.status_code == 403
        assert ArtifactsRepository(_patch_db).get_artifact(art["id"]) is not None

    def test_unknown_artifact_404(self, _patch_db, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        resp = _call(
            flask_app, GetArtifact, str(uuid.uuid4()), token=token_owner, method="delete"
        )
        assert resp.status_code == 404


@pytest.mark.unit
class TestConversationDeleteReapsArtifacts:
    def test_delete_conversation_removes_artifacts_frees_quota_and_reaps_bytes(
        self, _patch_db, flask_app, monkeypatch
    ):
        conv = _make_conversation(_patch_db)
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]),
            storage_path="k/reap.bin", filename="r.bin", size=42,
        )
        storage = _FakeStorage()
        monkeypatch.setattr(
            "docsgpt.storage.storage_creator.StorageCreator.get_storage",
            lambda: storage,
        )

        deleted = ConversationsRepository(_patch_db).delete(str(conv["id"]), OWNER)
        assert deleted is True

        repo = ArtifactsRepository(_patch_db)
        assert repo.get_artifact(art["id"]) is None  # cascade-removed with the parent
        assert repo.count_for_user(OWNER) == 0  # quota freed
        assert "k/reap.bin" in storage.deleted  # bytes reaped


# ---------------------------------------------------------------------------
# Malformed artifact_id path segment -> 404 (no CAST(:id AS uuid) txn poison)
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestMalformedArtifactId:
    @pytest.mark.parametrize(
        "resource_name, extra_args, method, json_body",
        [
            ("GetArtifact", (), "get", None),
            ("GetArtifactVersion", (1,), "get", None),
            ("RestoreArtifact", (), "post", {"version": 1}),
        ],
    )
    def test_non_uuid_id_returns_404(
        self, _patch_db, flask_app, token_owner, resource_name,
        extra_args, method, json_body,
    ):
        from docsgpt.api.user.artifacts import routes as routes_mod

        resource_cls = getattr(routes_mod, resource_name)
        resp = _call(
            flask_app, resource_cls, "legacy-mongo-objectid-aabbcc", *extra_args,
            token=token_owner, method=method, json_body=json_body,
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# api_key -> agent-scoped principal (low-trust, widget-embedded credential)
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestApiKeyPrincipal:
    def test_api_key_reads_artifact_with_matching_conversation_id(
        self, _patch_db, flask_app, monkeypatch
    ):
        # The public widget key reads an artifact ONLY when the request also
        # carries the parent conversation_id (the per-visitor bearer capability).
        from docsgpt.api.user.artifacts.routes import GetArtifact

        agent = _make_agent(_patch_db)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call(
            flask_app, GetArtifact, art["id"], token=None,
            query={"api_key": "secret-key", "conversation_id": str(conv["id"])},
        )
        assert resp.status_code == 200
        assert resp.json["artifact"]["id"] == str(art["id"])

    def test_api_key_get_without_conversation_id_denied(
        self, _patch_db, flask_app, monkeypatch
    ):
        # Regression (critical IDOR): the public widget key alone -- without the
        # unguessable per-visitor conversation_id -- cannot fetch a known artifact.
        from docsgpt.api.user.artifacts.routes import GetArtifact

        agent = _make_agent(_patch_db)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call(
            flask_app, GetArtifact, art["id"], token=None,
            query={"api_key": "secret-key"},
        )
        assert resp.status_code == 403

    def test_api_key_cannot_read_owner_artifact_outside_agent_scope(
        self, _patch_db, flask_app, monkeypatch
    ):
        # Regression (critical IDOR): a public widget key resolves to the owner
        # but must NOT reach an artifact from the owner's OTHER (non-agent)
        # conversation -- even when it supplies that conversation_id, the agent
        # scope gate still blocks it.
        from docsgpt.api.user.artifacts.routes import GetArtifact

        _make_agent(_patch_db)  # the widget agent (key=secret-key)
        other_conv = _make_conversation(_patch_db, user_id=OWNER)  # no agent_id
        art = _make_artifact(_patch_db, conversation_id=str(other_conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call(
            flask_app, GetArtifact, art["id"], token=None,
            query={"api_key": "secret-key", "conversation_id": str(other_conv["id"])},
        )
        assert resp.status_code == 403

    def test_api_key_download_requires_conversation_id(self, _patch_db, monkeypatch):
        # Download follows the same bearer-capability rule as get: the key alone is
        # denied; the key + matching conversation_id is served.
        agent = _make_agent(_patch_db)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]),
            filename="f.bin", storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        _wire_api_key(monkeypatch, _patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))

        denied = _download(art["id"], token=None, query={"api_key": "secret-key"})
        assert denied.status_code == 403

        ok = _download(
            art["id"], token=None,
            query={"api_key": "secret-key", "conversation_id": str(conv["id"])},
        )
        assert ok.status_code == 200
        assert ok.content == b"BYTES"

    def test_api_key_stops_while_the_owner_is_deactivated(self, _patch_db, flask_app, monkeypatch):
        # Outside access pauses with its owner: the key's downloads, reads and list pause with it.
        from docsgpt.api.user.artifacts.routes import GetArtifact, ListArtifacts
        from docsgpt.storage.db.repositories.users import UsersRepository

        agent = _make_agent(_patch_db)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]),
            filename="f.bin", storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        _wire_api_key(monkeypatch, _patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))
        query = {"api_key": "secret-key", "conversation_id": str(conv["id"])}
        assert _download(art["id"], token=None, query=query).status_code == 200

        UsersRepository(_patch_db).upsert(OWNER)
        _patch_db.execute(text("UPDATE users SET active = false WHERE user_id = :u"), {"u": OWNER})

        assert _download(art["id"], token=None, query=query).status_code in (401, 403)
        assert _call(flask_app, GetArtifact, art["id"], token=None, query=query).status_code in (401, 403)
        assert _call(flask_app, ListArtifacts, token=None, query=query).status_code in (401, 403)

    def test_api_key_stops_while_the_agents_team_is_locked(self, _patch_db, monkeypatch):
        from tests.workspaces.move_support import team

        team_id, principal = team(_patch_db)
        agent = AgentsRepository(_patch_db).create(
            principal, "team-widget", "active", key="team-key", access_payer_id="alice", created_by="alice",
        )
        conv = _make_agent_conversation(_patch_db, agent["id"], user_id=principal)
        art = _make_artifact(
            _patch_db, user_id=principal, conversation_id=str(conv["id"]),
            filename="f.bin", storage_path="inputs/team/artifacts/x/v1/f.bin",
        )
        _wire_api_key(monkeypatch, _patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))
        query = {"api_key": "team-key", "conversation_id": str(conv["id"])}
        assert _download(art["id"], token=None, query=query).status_code == 200

        _patch_db.execute(
            text("UPDATE teams SET outside_policy = 'locked' WHERE id = CAST(:t AS uuid)"), {"t": team_id}
        )
        assert _download(art["id"], token=None, query=query).status_code in (401, 403)

    def test_api_key_download_outside_agent_scope_denied(self, _patch_db, monkeypatch):
        _make_agent(_patch_db)
        other_conv = _make_conversation(_patch_db, user_id=OWNER)  # no agent_id
        art = _make_artifact(
            _patch_db, conversation_id=str(other_conv["id"]),
            storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        _wire_api_key(monkeypatch, _patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))

        resp = _download(
            art["id"], token=None,
            query={"api_key": "secret-key", "conversation_id": str(other_conv["id"])},
        )
        assert resp.status_code == 403

    def test_api_key_list_without_conversation_id_forbidden(
        self, _patch_db, flask_app, monkeypatch
    ):
        # Regression (critical IDOR): the public widget key cannot enumerate the
        # agent's artifacts -- a list with no conversation_id is refused outright.
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        agent = _make_agent(_patch_db)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call(flask_app, ListArtifacts, token=None, query={"api_key": "secret-key"})
        assert resp.status_code == 403

    def test_api_key_list_with_conversation_id_scoped_to_it(
        self, _patch_db, flask_app, monkeypatch
    ):
        # With the per-visitor conversation_id the list returns only that
        # conversation's artifacts -- not the agent's other conversations.
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        agent = _make_agent(_patch_db)
        conv_a = _make_agent_conversation(_patch_db, agent["id"])
        conv_b = _make_agent_conversation(_patch_db, agent["id"])
        in_scope = _make_artifact(_patch_db, conversation_id=str(conv_a["id"]))
        other = _make_artifact(_patch_db, conversation_id=str(conv_b["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call(
            flask_app, ListArtifacts, token=None,
            query={"api_key": "secret-key", "conversation_id": str(conv_a["id"])},
        )
        assert resp.status_code == 200
        ids = {a["id"] for a in resp.json["artifacts"]}
        assert str(in_scope["id"]) in ids
        assert str(other["id"]) not in ids

    def test_api_key_list_foreign_conversation_id_returns_empty(
        self, _patch_db, flask_app, monkeypatch
    ):
        # A conversation_id belonging to a DIFFERENT agent leaks nothing: the JOIN
        # filters it out, yielding an empty 200 rather than a cross-visitor leak.
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        agent = _make_agent(_patch_db)
        agent_conv = _make_agent_conversation(_patch_db, agent["id"])
        _make_artifact(_patch_db, conversation_id=str(agent_conv["id"]))
        other_agent = _make_agent(_patch_db, user_id=OWNER, key="other-key")
        other_conv = _make_agent_conversation(_patch_db, other_agent["id"])
        _make_artifact(_patch_db, conversation_id=str(other_conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call(
            flask_app, ListArtifacts, token=None,
            query={"api_key": "secret-key", "conversation_id": str(other_conv["id"])},
        )
        assert resp.status_code == 200
        assert resp.json["artifacts"] == []

    def test_api_key_cannot_delete_even_in_scope(
        self, _patch_db, flask_app, monkeypatch
    ):
        # Mutations require a JWT owner; a low-trust agent key may never delete,
        # even an artifact inside its own agent scope.
        from docsgpt.api.user.artifacts.routes import GetArtifact

        agent = _make_agent(_patch_db)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call(
            flask_app, GetArtifact, art["id"], token=None,
            query={"api_key": "secret-key"}, method="delete",
        )
        assert resp.status_code == 403
        assert ArtifactsRepository(_patch_db).get_artifact(art["id"]) is not None

    def test_api_key_resolving_to_stranger_denied(
        self, _patch_db, flask_app, monkeypatch
    ):
        # A key owned by a different user cannot reach this owner's artifact.
        from docsgpt.api.user.artifacts.routes import GetArtifact

        owner_conv = _make_conversation(_patch_db, user_id=OWNER)
        art = _make_artifact(_patch_db, conversation_id=str(owner_conv["id"]))
        stranger_agent = _make_agent(_patch_db, user_id=STRANGER, key="stranger-key")
        _make_agent_conversation(_patch_db, stranger_agent["id"], user_id=STRANGER)
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call(
            flask_app, GetArtifact, art["id"], token=None,
            query={"api_key": "stranger-key"},
        )
        assert resp.status_code == 403


# A full-app integration test (namespace registration + auth before_request)
# is covered by the e2e suite under tests/e2e; the unit tests above exercise
# the malformed-id gate and the api_key principal path directly against the
# Resource handlers without building the whole app.


# ---------------------------------------------------------------------------
# Agent API key sent as ``Authorization: Bearer``
# ---------------------------------------------------------------------------

AGENT_KEY = "3f0c2b1e-8d4a-4c2e-9b7a-1e2d3c4b5a69"


def _bearer(key=AGENT_KEY):
    return {"Authorization": f"Bearer {key}"}


def _call_with_headers(flask_app, resource_cls, *args, headers=None, query=None, method="get"):
    with flask_app.app_context():
        with flask_app.test_request_context(query_string=query or {}, headers=headers or {}):
            request.decoded_token = None
            return getattr(resource_cls(), method)(*args)


class TestBearerAgentKey:
    def test_bearer_agent_key_shape(self):
        assert authz.bearer_agent_key(_bearer()) == AGENT_KEY
        assert authz.bearer_agent_key({"Authorization": f"bearer {AGENT_KEY}"}) == AGENT_KEY
        # A session JWT and a personal access token keep their own decoders.
        assert authz.bearer_agent_key({"Authorization": "Bearer aaa.bbb.ccc"}) is None
        assert authz.bearer_agent_key({"Authorization": "Bearer dgpt_pat_abc"}) is None
        assert authz.bearer_agent_key({"Authorization": f"Basic {AGENT_KEY}"}) is None
        assert authz.bearer_agent_key({}) is None

    def test_header_key_reads_metadata_with_matching_conversation(self, _patch_db, flask_app, monkeypatch):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        ok = _call_with_headers(
            flask_app, GetArtifact, art["id"], headers=_bearer(), query={"conversation_id": str(conv["id"])}
        )
        assert ok.status_code == 200
        assert ok.json["artifact"]["id"] == str(art["id"])

        missing_conv = _call_with_headers(flask_app, GetArtifact, art["id"], headers=_bearer())
        assert missing_conv.status_code == 403

    def test_header_key_with_wrong_conversation_denied(self, _patch_db, flask_app, monkeypatch):
        from docsgpt.api.user.artifacts.routes import GetArtifact, GetArtifactVersion

        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        other = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        query = {"conversation_id": str(other["id"])}
        assert _call_with_headers(flask_app, GetArtifact, art["id"], headers=_bearer(), query=query).status_code == 403
        version = _call_with_headers(flask_app, GetArtifactVersion, art["id"], 1, headers=_bearer(), query=query)
        assert version.status_code == 403

    def test_header_key_lists_only_its_conversation(self, _patch_db, flask_app, monkeypatch):
        from docsgpt.api.user.artifacts.routes import ListArtifacts

        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        other = _make_agent_conversation(_patch_db, agent["id"])
        mine = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _make_artifact(_patch_db, conversation_id=str(other["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call_with_headers(flask_app, ListArtifacts, headers=_bearer(), query={"conversation_id": str(conv["id"])})
        assert resp.status_code == 200
        assert [a["id"] for a in resp.json["artifacts"]] == [str(mine["id"])]
        enumerate_all = _call_with_headers(flask_app, ListArtifacts, headers=_bearer())
        assert enumerate_all.status_code == 403

    def test_header_key_is_still_read_only(self, _patch_db, flask_app, monkeypatch):
        from docsgpt.api.user.artifacts.routes import GetArtifact

        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)

        resp = _call_with_headers(
            flask_app, GetArtifact, art["id"], headers=_bearer(), query={"conversation_id": str(conv["id"])},
            method="delete",
        )
        assert resp.status_code == 403
        assert ArtifactsRepository(_patch_db).get_artifact(art["id"]) is not None

    def test_unknown_header_key_is_anonymous(self, _patch_db, flask_app, monkeypatch):
        from docsgpt.api.user.artifacts.routes import GetArtifact, ListArtifacts

        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        _wire_api_key(monkeypatch, _patch_db)
        wrong = _bearer("00000000-0000-4000-8000-000000000000")

        query = {"conversation_id": str(conv["id"])}
        assert _call_with_headers(flask_app, GetArtifact, art["id"], headers=wrong, query=query).status_code == 403
        assert _call_with_headers(flask_app, ListArtifacts, headers=wrong, query=query).status_code == 401

    def test_download_with_header_key(self, _patch_db, monkeypatch):
        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]),
            filename="contract.docx", storage_path="inputs/owner/artifacts/x/v1/contract.docx",
        )
        _wire_api_key(monkeypatch, _patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"DOCX"))
        invalid_jwt = {"message": "Authentication error: invalid token", "error": "invalid_token"}

        # The decoder would reject the key as a JWT; the route never asks it.
        ok = _download(art["id"], token=invalid_jwt, query={"conversation_id": str(conv["id"])}, headers=_bearer())
        assert ok.status_code == 200
        assert ok.content == b"DOCX"

        wrong_conv = _download(
            art["id"], token=invalid_jwt,
            query={"conversation_id": str(_make_agent_conversation(_patch_db, agent["id"])["id"])},
            headers=_bearer(),
        )
        assert wrong_conv.status_code == 403
        no_conv = _download(art["id"], token=invalid_jwt, headers=_bearer())
        assert no_conv.status_code == 403
        wrong_key = _download(
            art["id"], token=invalid_jwt, query={"conversation_id": str(conv["id"])},
            headers=_bearer("00000000-0000-4000-8000-000000000000"),
        )
        assert wrong_key.status_code == 403

    def test_download_query_key_still_works(self, _patch_db, monkeypatch):
        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]), storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        _wire_api_key(monkeypatch, _patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))

        resp = _download(art["id"], token=None, query={"api_key": AGENT_KEY, "conversation_id": str(conv["id"])})
        assert resp.status_code == 200 and resp.content == b"BYTES"

    def test_download_header_key_on_s3_redirects_without_the_key(self, _patch_db, monkeypatch):
        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]), storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        _wire_api_key(monkeypatch, _patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"), strategy="s3")

        resp = _download(art["id"], token=None, query={"conversation_id": str(conv["id"])}, headers=_bearer())
        assert resp.status_code == 302
        assert AGENT_KEY not in resp.headers["location"]

    def test_download_pat_still_barred(self, _patch_db, monkeypatch):
        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(
            _patch_db, conversation_id=str(conv["id"]), storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))
        pat_claims = {"sub": OWNER, "auth_method": "pat", "scopes": ["chat"]}

        resp = _download(
            art["id"], token=pat_claims, query={"conversation_id": str(conv["id"])},
            headers={"Authorization": "Bearer dgpt_pat_example"},
        )
        assert resp.status_code == 403


class TestBearerAgentKeyThroughTheApp:
    """The real app's ``authenticate_request`` hook in front of the artifact routes."""

    @pytest.fixture
    def client(self, _patch_db, monkeypatch):
        from docsgpt.app import app

        _wire_api_key(monkeypatch, _patch_db)
        app.config["TESTING"] = True
        return app.test_client()

    def test_hook_skips_the_jwt_decoder_for_an_agent_key(self, client, _patch_db):
        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv = _make_agent_conversation(_patch_db, agent["id"])
        art = _make_artifact(_patch_db, conversation_id=str(conv["id"]))
        invalid_jwt = {"message": "Authentication error: invalid token", "error": "invalid_token"}

        with patch("docsgpt.app.handle_auth", return_value=invalid_jwt) as decoder:
            resp = client.get(
                f"/api/artifacts/{art['id']}", query_string={"conversation_id": str(conv["id"])}, headers=_bearer()
            )
        assert resp.status_code == 200
        assert resp.get_json()["artifact"]["id"] == str(art["id"])
        decoder.assert_not_called()

    def test_hook_still_rejects_a_bad_jwt(self, client, _patch_db):
        art = _make_artifact(_patch_db, conversation_id=str(_make_conversation(_patch_db)["id"]))
        invalid_jwt = {"message": "Authentication error: invalid token", "error": "invalid_token"}

        with patch("docsgpt.app.handle_auth", return_value=invalid_jwt):
            resp = client.get(f"/api/artifacts/{art['id']}", headers={"Authorization": "Bearer aaa.bbb.ccc"})
        assert resp.status_code == 401

    def test_hook_keeps_pats_off_the_artifact_routes(self, client, _patch_db):
        art = _make_artifact(_patch_db, conversation_id=str(_make_conversation(_patch_db)["id"]))
        pat_claims = {"sub": OWNER, "auth_method": "pat", "scopes": ["chat", "agents:read"], "pat_id": "p1"}

        with patch("docsgpt.app.handle_auth", return_value=pat_claims):
            resp = client.get(f"/api/artifacts/{art['id']}", headers={"Authorization": "Bearer dgpt_pat_example"})
        assert resp.status_code == 403

    def test_agent_key_on_other_routes_is_not_special(self, client):
        invalid_jwt = {"message": "Authentication error: invalid token", "error": "invalid_token"}
        with patch("docsgpt.app.handle_auth", return_value=invalid_jwt):
            resp = client.get("/api/get_agents", headers=_bearer())
        assert resp.status_code == 401


def _pat(scopes, resource_filter=None, sub=OWNER):
    return {
        "sub": sub,
        "auth_method": "pat",
        "pat_id": "t1",
        "scopes": list(scopes),
        "resource_filter": resource_filter or {},
    }


@pytest.mark.unit
class TestPersonalAccessTokenDownload:
    def _artifact(self, conn):
        conv = _make_conversation(conn)
        return _make_artifact(
            conn, conversation_id=str(conv["id"]),
            filename="f.bin", storage_path="inputs/owner/artifacts/x/v1/f.bin",
        )

    def test_a_token_with_artifacts_read_downloads_its_owners_artifact(self, _patch_db, monkeypatch):
        art = self._artifact(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))

        resp = _download(art["id"], token=_pat(["artifacts:read"]))

        assert resp.status_code == 200
        assert resp.content == b"BYTES"

    def test_a_token_without_the_scope_is_refused(self, _patch_db, monkeypatch):
        art = self._artifact(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))

        resp = _download(art["id"], token=_pat(["runs:read"]))

        assert resp.status_code == 403
        assert resp.json()["error"] == "insufficient_scope"

    def test_a_restricted_token_is_refused(self, _patch_db, monkeypatch):
        art = self._artifact(_patch_db)
        _use_storage(monkeypatch, _FakeStorage(b"BYTES"))

        resp = _download(art["id"], token=_pat(["artifacts:read"], {"agents": [str(uuid.uuid4())]}))

        assert resp.status_code == 403
        assert resp.json()["error"] == "resource_not_allowed"


# ---------------------------------------------------------------------------
# GET /api/visuals/<id>
# ---------------------------------------------------------------------------


class TestGetVisual:
    PAGE = "<h2>Fees</h2><table><tr><th>Month<th>Late<tr><td>May<td>3</table><script>draw()</script>"
    BLOCKS = [
        {"kind": "text", "text": "Fees"},
        {"kind": "table", "rows": [
            [{"text": "Month", "head": True}, {"text": "Late", "head": True}],
            [{"text": "May", "head": False}, {"text": "3", "head": False}],
        ]},
    ]

    @pytest.fixture
    def shown(self, _patch_db, monkeypatch):
        """A chat with a visual in each of its two answers, and a link to the first one."""
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "INLINE_VISUALS", "on")
        conv_id = str(_make_conversation(_patch_db)["id"])
        ids = [
            ArtifactsRepository(_patch_db).create_visual(
                OWNER, conversation_id=conv_id, message_id=str(_make_message(_patch_db, conv_id)["id"]),
                title="Late fees", html=self.PAGE,
            )
            for _ in range(2)
        ]
        share = SharedConversationsRepository(_patch_db).create(conv_id, OWNER, first_n_queries=1)
        return conv_id, *ids, str(share["uuid"])

    def _get(self, flask_app, visual_id, **kwargs):
        from docsgpt.api.user.artifacts.routes import GetVisual

        return _call(flask_app, GetVisual, visual_id, **kwargs)

    def test_the_owner_gets_the_page(self, shown, flask_app, token_owner):
        _conv, visual_id, _later, _share = shown
        resp = self._get(flask_app, visual_id, token=token_owner)
        assert resp.status_code == 200
        assert resp.json == {
            "success": True,
            "visual": {"id": visual_id, "title": "Late fees", "mode": "on", "html": self.PAGE, "blocks": self.BLOCKS},
        }

    def test_a_timeline_has_the_title(self, shown, _patch_db, flask_app, token_owner):
        conv_id = shown[0]
        visual_id = ArtifactsRepository(_patch_db).create_visual(
            OWNER, conversation_id=conv_id, message_id=str(_make_message(_patch_db, conv_id)["id"]),
            title="Damage claim", html="<ol class=steps><li><b>Claim filed</b><small>By day 30</small></ol>",
        )
        visual = self._get(flask_app, visual_id, token=token_owner).json["visual"]
        assert visual["blocks"] == [{"kind": "text", "text": "Damage claim\nClaim filed (By day 30)"}]

    def test_the_admins_choice_counts_at_once(self, shown, _patch_db, flask_app, token_owner):
        from docsgpt.visuals import mode

        _conv, visual_id, _later, share = shown
        mode.save(_patch_db, "no_scripts")
        visual = self._get(flask_app, visual_id, token=token_owner).json["visual"]
        assert (visual["mode"], visual["html"], visual["blocks"]) == ("no_scripts", self.PAGE, self.BLOCKS)

        mode.save(_patch_db, "off")
        for reader in ({"token": token_owner}, {"query": {"share_token": share}}):
            assert self._get(flask_app, visual_id, **reader).json["visual"] == {
                "id": visual_id, "title": "Late fees", "mode": "off", "html": None,
                "blocks": self.BLOCKS,
            }

    def test_a_link_reads_only_the_answers_it_shares(self, shown, flask_app):
        _conv, visual_id, later, share = shown
        assert self._get(flask_app, visual_id, query={"share_token": share}).status_code == 200
        assert self._get(flask_app, later, query={"share_token": share}).status_code == 403

    def test_someone_the_chat_is_shared_with_reads_it(self, shown, _patch_db, flask_app):
        conv_id, visual_id, _later, _share = shown
        ConversationsRepository(_patch_db).add_shared_user(conv_id, SHARED_USER)
        assert self._get(flask_app, visual_id, token={"sub": SHARED_USER}).status_code == 200

    def test_nobody_else_does(self, shown, flask_app):
        _conv, visual_id, _later, _share = shown
        links = ({"query": {"share_token": token}} for token in (str(uuid.uuid4()), "no-link"))
        for reader in ({"token": {"sub": STRANGER}}, {}, *links):
            resp = self._get(flask_app, visual_id, **reader)
            assert (resp.status_code, resp.json) == (403, {"success": False, "message": "Forbidden"})

    def test_it_goes_with_its_link_and_with_its_chat(self, shown, _patch_db, flask_app, token_owner):
        conv_id, visual_id, _later, share = shown
        SharedConversationsRepository(_patch_db).delete(share)
        assert self._get(flask_app, visual_id, query={"share_token": share}).status_code == 403
        ConversationsRepository(_patch_db).delete(conv_id, OWNER)
        assert self._get(flask_app, visual_id, token=token_owner).status_code == 404

    def test_what_is_no_visual_is_not_found(self, shown, _patch_db, flask_app, token_owner):
        file = _make_artifact(_patch_db, conversation_id=shown[0])
        for visual_id in (str(file["id"]), str(uuid.uuid4()), "not-an-id"):
            resp = self._get(flask_app, visual_id, token=token_owner)
            assert (resp.status_code, resp.json) == (404, {"success": False, "message": "Visual not found"})

    def test_the_artifact_routes_do_not_know_it(self, shown, flask_app, token_owner):
        from docsgpt.api.user.artifacts.routes import GetArtifact, GetArtifactVersion, ListArtifacts

        conv_id, visual_id, _later, share = shown
        for reader in ({"token": token_owner}, {"query": {"share_token": share}}):
            assert _call(flask_app, GetArtifact, visual_id, **reader).status_code == 404
            assert _call(flask_app, GetArtifactVersion, visual_id, 1, **reader).status_code == 404
            assert _call(flask_app, GetArtifact, visual_id, method="delete", **reader).status_code == 404
            assert _download(visual_id, **reader).status_code == 404
        for query in ({"conversation_id": conv_id}, {}):
            assert _call(flask_app, ListArtifacts, token=token_owner, query=query).json["artifacts"] == []

    def test_an_agent_key_reads_it_with_its_chat(self, _patch_db, monkeypatch):
        """Through the real app: its login hook would refuse the key as an invalid session."""
        from docsgpt.app import app

        agent = _make_agent(_patch_db, key=AGENT_KEY)
        conv_id = str(_make_agent_conversation(_patch_db, agent["id"])["id"])
        visual_id = ArtifactsRepository(_patch_db).create_visual(
            OWNER, conversation_id=conv_id, message_id=str(_make_message(_patch_db, conv_id)["id"]), title="t",
            html=self.PAGE,
        )
        _wire_api_key(monkeypatch, _patch_db)
        monkeypatch.setattr("docsgpt.app.handle_auth", lambda _request: {"error": "invalid_token"})
        for query, status in (({"conversation_id": conv_id}, 200), ({}, 403)):
            resp = app.test_client().get(f"/api/visuals/{visual_id}", headers=_bearer(), query_string=query)
            assert resp.status_code == status
