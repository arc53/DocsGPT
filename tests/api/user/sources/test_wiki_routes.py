"""Tests for the wiki source routes in docsgpt/api/user/sources/routes.py."""

import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import text as sa_text


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch(
        "docsgpt.api.user.sources.routes.db_session", _yield
    ), patch(
        "docsgpt.api.user.sources.routes.db_readonly", _yield
    ):
        yield


def _grant_team_access(pg_conn, owner, member, source_id, access_level):
    from docsgpt.storage.db.repositories.team_members import (
        TeamMembersRepository,
    )
    from docsgpt.storage.db.repositories.team_resource_grants import (
        TeamResourceGrantsRepository,
    )
    from docsgpt.storage.db.repositories.teams import TeamsRepository

    team = TeamsRepository(pg_conn).create(
        "Acme", f"acme-{uuid.uuid4().hex[:8]}", owner
    )
    TeamMembersRepository(pg_conn).add_member(
        team["id"], member, role="team_member"
    )
    TeamResourceGrantsRepository(pg_conn).grant(
        team["id"], "source", source_id, owner_id=owner, granted_by=owner,
        access_level=access_level,
    )


class TestCreateWikiSource:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import CreateWikiSource

        with app.test_request_context(
            "/api/sources/wiki", method="POST", json={"name": "w"}
        ):
            from flask import request
            request.decoded_token = None
            response = CreateWikiSource().post()
        assert response.status_code == 401

    def test_returns_400_missing_name(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import CreateWikiSource

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/wiki", method="POST", json={}
        ):
            from flask import request
            request.decoded_token = {"sub": "u-wiki"}
            response = CreateWikiSource().post()
        assert response.status_code == 400

    def test_creates_row_without_ingest(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import CreateWikiSource
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-wiki-create"
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ) as mock_reembed, patch(
            "docsgpt.api.user.tasks.ingest.delay"
        ) as mock_ingest, patch(
            "docsgpt.api.user.tasks.reingest_source_task.delay"
        ) as mock_reingest, app.test_request_context(
            "/api/sources/wiki", method="POST", json={"name": "My Wiki"}
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = CreateWikiSource().post()

        assert response.status_code == 200
        source_id = response.json["source_id"]
        row = SourcesRepository(pg_conn).get_any(source_id, user)
        assert row["type"] == "wiki"
        assert row["config"]["kind"] == "wiki"
        assert int(row["tokens"]) == 0
        # Wiki pages get embedded like any other source, so the row has to name
        # the model that did it. NULL reads as "the legacy model" to the boot
        # mismatch check, which then reports the source as stale forever.
        from docsgpt.core.settings import settings

        assert row["model"] == settings.EMBEDDINGS_NAME
        # No seed content → no re-embed, and never any ingest/reingest task.
        mock_reembed.assert_not_called()
        mock_ingest.assert_not_called()
        mock_reingest.assert_not_called()

    def test_new_wiki_gets_the_same_config_as_a_converted_one(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import CreateWikiSource
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.source_config import SourceConfig

        user = "u-wiki-exposure"
        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/wiki", method="POST", json={"name": "Handbook"}
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = CreateWikiSource().post()

        assert response.status_code == 200
        row = SourcesRepository(pg_conn).get_any(response.json["source_id"], user)
        assert row["config"]["retrieval"]["exposure"] == "agentic_tool"
        assert row["config"] == SourceConfig().wiki_enabled()

    def test_seed_page_roundtrips_and_only_seed_reembeds(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import (
            CreateWikiSource,
            WikiPage,
            WIKI_INDEX_PATH,
        )
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-wiki-seed"
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ) as mock_reembed, patch(
            "docsgpt.api.user.tasks.ingest.delay"
        ) as mock_ingest, patch(
            "docsgpt.api.user.tasks.reingest_source_task.delay"
        ) as mock_reingest, app.test_request_context(
            "/api/sources/wiki",
            method="POST",
            json={"name": "Seeded", "initial_content": "# Hello\nworld"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = CreateWikiSource().post()

        assert response.status_code == 200
        source_id = response.json["source_id"]
        row = SourcesRepository(pg_conn).get_any(source_id, user)
        assert int(row["tokens"]) > 0
        # Re-embed fires once, only for the seed page; no ingest/reingest ever.
        mock_reembed.assert_called_once()
        assert mock_reembed.call_args.args[0] == source_id
        assert mock_reembed.call_args.args[1] == WIKI_INDEX_PATH
        assert mock_reembed.call_args.kwargs["user"] == user
        mock_ingest.assert_not_called()
        mock_reingest.assert_not_called()

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{source_id}/wiki/page?path={WIKI_INDEX_PATH}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            page_response = WikiPage().get(source_id)
        assert page_response.status_code == 200
        assert page_response.json["page"]["content"] == "# Hello\nworld"

    @staticmethod
    def _create(app, pg_conn, user, body):
        from docsgpt.api.user.sources.routes import CreateWikiSource

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ) as mock_reembed, app.test_request_context("/api/sources/wiki", method="POST", json=body):
            from flask import request
            request.decoded_token = {"sub": user}
            return CreateWikiSource().post(), mock_reembed

    @staticmethod
    def _source_count(pg_conn, user):
        from sqlalchemy import text

        return pg_conn.execute(text("SELECT count(*) FROM sources WHERE user_id = :u"), {"u": user}).scalar()

    def test_a_seed_over_the_page_size_cap_is_refused(self, app, pg_conn):
        # The page PUT and the agent tool refuse a page over MAX_WIKI_PAGE_BYTES; the seed must too.
        from docsgpt.agents.tools.wiki import MAX_WIKI_PAGE_BYTES

        user = "u-wiki-seed-big"
        response, mock_reembed = self._create(
            app, pg_conn, user, {"name": "Big", "initial_content": "a" * (MAX_WIKI_PAGE_BYTES + 1)},
        )

        assert response.status_code == 413
        assert str(MAX_WIKI_PAGE_BYTES) in response.json["message"]
        assert self._source_count(pg_conn, user) == 0
        mock_reembed.assert_not_called()

    @pytest.mark.parametrize("initial_content", [5, ["# Hi"], {"text": "# Hi"}, True])
    def test_a_seed_that_is_not_text_is_400(self, app, pg_conn, initial_content):
        user = "u-wiki-seed-bad"
        response, mock_reembed = self._create(app, pg_conn, user, {"name": "Bad", "initial_content": initial_content})

        assert response.status_code == 400
        assert response.json["message"] == "initial_content must be text"
        assert self._source_count(pg_conn, user) == 0
        mock_reembed.assert_not_called()


class TestWikiPages:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import WikiPages

        with app.test_request_context("/api/sources/x/wiki/pages"):
            from flask import request
            request.decoded_token = None
            response = WikiPages().get("x")
        assert response.status_code == 401

    def test_owner_lists_pages(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPages
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-wiki-list"
        src = SourcesRepository(pg_conn).create(
            "wiki-list", user_id=user, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        WikiPagesRepository(pg_conn).upsert(
            sid, "/index.md", "root", updated_by=user, updated_via="agent"
        )
        WikiPagesRepository(pg_conn).upsert(sid, "/docs/a.md", "a", updated_by=user)

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/pages"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPages().get(sid)
        assert response.status_code == 200
        paths = {p["path"] for p in response.json["pages"]}
        assert paths == {"/index.md", "/docs/a.md"}
        via = {p["path"]: p["updated_via"] for p in response.json["pages"]}
        assert via["/index.md"] == "agent"

    def test_non_owner_without_grant_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPages
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        owner = "u-wiki-owner"
        stranger = "u-wiki-stranger"
        src = SourcesRepository(pg_conn).create(
            "wiki-private", user_id=owner, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/pages"
        ):
            from flask import request
            request.decoded_token = {"sub": stranger}
            response = WikiPages().get(sid)
        assert response.status_code == 404

    def test_team_viewer_can_read(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPages
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        owner = "alice-wiki"
        viewer = "bob-wiki-viewer"
        src = SourcesRepository(pg_conn).create(
            "wiki-shared", user_id=owner, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        WikiPagesRepository(pg_conn).upsert(sid, "/index.md", "x", updated_by=owner)
        _grant_team_access(pg_conn, owner, viewer, sid, "viewer")

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/pages"
        ):
            from flask import request
            request.decoded_token = {"sub": viewer}
            response = WikiPages().get(sid)
        assert response.status_code == 200
        assert {p["path"] for p in response.json["pages"]} == {"/index.md"}


class TestWikiPage:
    def test_returns_400_missing_path(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-wiki-page-nopath"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=user, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/page"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPage().get(sid)
        assert response.status_code == 400

    def test_returns_400_traversal_path(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-wiki-page-traversal"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=user, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/page?path=/../secret.md"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPage().get(sid)
        assert response.status_code == 400

    def test_returns_404_unknown_page(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-wiki-page-missing"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=user, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/page?path=/nope.md"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPage().get(sid)
        assert response.status_code == 404

    def test_returns_provenance_and_version(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-wiki-page-provenance"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=user, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        WikiPagesRepository(pg_conn).upsert(
            sid, "/index.md", "x", updated_by=user, updated_via="agent"
        )

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/page?path=/index.md"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPage().get(sid)
        assert response.status_code == 200
        page = response.json["page"]
        assert page["updated_via"] == "agent"
        assert page["updated_by"] == user
        assert page["version"] == 1
        assert page["updated_at"] is not None

    def test_non_owner_without_grant_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        owner = "u-wiki-pg-owner"
        stranger = "u-wiki-pg-stranger"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=owner, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        WikiPagesRepository(pg_conn).upsert(sid, "/index.md", "secret", updated_by=owner)

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/page?path=/index.md"
        ):
            from flask import request
            request.decoded_token = {"sub": stranger}
            response = WikiPage().get(sid)
        assert response.status_code == 404


class TestConvertSourceToWiki:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import ConvertSourceToWiki

        with app.test_request_context(
            "/api/sources/x/wiki/convert", method="POST"
        ):
            from flask import request
            request.decoded_token = None
            response = ConvertSourceToWiki().post("x")
        assert response.status_code == 401

    def test_blank_source_enabled_inline_no_task(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ConvertSourceToWiki
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.source_config import SourceConfig

        user = "u-convert-blank"
        src = SourcesRepository(pg_conn).create(
            "blank", user_id=user, type="file", directory_structure={}
        )
        sid = str(src["id"])

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.convert_source_to_wiki.delay"
        ) as mock_convert, app.test_request_context(
            f"/api/sources/{sid}/wiki/convert", method="POST"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ConvertSourceToWiki().post(sid)

        assert response.status_code == 200
        assert response.json["converted"] is False
        assert response.json["enabled"] is True
        mock_convert.assert_not_called()
        got = SourcesRepository(pg_conn).get_any(sid, user)
        cfg = SourceConfig.parse(got.get("config"))
        assert cfg.kind == "wiki"
        assert cfg.retrieval.exposure == "agentic_tool"

    def test_blank_source_conversion_clears_the_sync_schedule(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ConvertSourceToWiki
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-convert-scheduled"
        src = SourcesRepository(pg_conn).create(
            "blank", user_id=user, type="url", directory_structure={},
            sync_frequency="weekly",
        )
        sid = str(src["id"])

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/wiki/convert", method="POST"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ConvertSourceToWiki().post(sid)

        assert response.status_code == 200
        got = SourcesRepository(pg_conn).get_any(sid, user)
        assert got["sync_frequency"] == "never"

    def test_fileful_source_enqueues_task(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ConvertSourceToWiki
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-convert-files"
        src = SourcesRepository(pg_conn).create(
            "files", user_id=user, type="file",
            directory_structure={"a.md": {"type": "text/markdown"}},
        )
        sid = str(src["id"])

        fake_task = type("T", (), {"id": "task-xyz"})()
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.convert_source_to_wiki.delay",
            return_value=fake_task,
        ) as mock_convert, app.test_request_context(
            f"/api/sources/{sid}/wiki/convert", method="POST"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ConvertSourceToWiki().post(sid)

        assert response.status_code == 200
        assert response.json["task_id"] == "task-xyz"
        mock_convert.assert_called_once()
        kwargs = mock_convert.call_args.kwargs
        assert kwargs["source_id"] == sid
        assert kwargs["user"] == user
        # Each conversion makes its own copy, so it gets its own key: a copy
        # deleted and made again is not answered from the first run's result.
        copy_id = response.json["source_id"]
        assert copy_id != sid
        assert kwargs["copy_id"] == copy_id
        assert kwargs["idempotency_key"] == f"convert-wiki:{sid}:{copy_id}"
        assert kwargs["move_agents"] is False

    def test_move_agents_is_passed_to_the_task(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ConvertSourceToWiki
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-convert-move"
        src = SourcesRepository(pg_conn).create(
            "files", user_id=user, type="file",
            directory_structure={"a.md": {"type": "text/markdown"}},
        )
        sid = str(src["id"])

        fake_task = type("T", (), {"id": "task-xyz"})()
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.convert_source_to_wiki.delay",
            return_value=fake_task,
        ) as mock_convert, app.test_request_context(
            f"/api/sources/{sid}/wiki/convert", method="POST", json={"move_agents": True},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ConvertSourceToWiki().post(sid)

        assert response.status_code == 200
        assert mock_convert.call_args.kwargs["move_agents"] is True

    def _convert_running_the_task(self, app, pg_conn, user, sid, headers=None):
        """POST a conversion whose task runs at once, against ``pg_conn``."""
        from unittest.mock import MagicMock

        from docsgpt import worker
        from docsgpt.api.user.sources.routes import ConvertSourceToWiki

        @contextmanager
        def _yield():
            yield pg_conn

        store = MagicMock(name="vectorstore")
        store.get_chunks.return_value = [{"text": "body.", "metadata": {"source": "a.md"}}]

        def run(**kwargs):
            kwargs.pop("idempotency_key")
            worker.convert_source_to_wiki_worker(MagicMock(), **kwargs)
            return type("T", (), {"id": f"task-{uuid.uuid4().hex[:6]}"})()

        with _patch_db(pg_conn), patch("docsgpt.worker.db_session", _yield), patch(
            "docsgpt.worker.db_readonly", _yield,
        ), patch(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", return_value=store,
        ), patch("docsgpt.api.user.tasks.reembed_wiki_page.delay"), patch(
            "docsgpt.api.user.sources.routes.convert_source_to_wiki.delay", side_effect=run,
        ) as mock_convert, app.test_request_context(
            f"/api/sources/{sid}/wiki/convert", method="POST", headers=headers or {},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ConvertSourceToWiki().post(sid)
        return response, mock_convert

    def _copies(self, pg_conn, user):
        from sqlalchemy import text

        return pg_conn.execute(
            text("SELECT count(*) FROM sources WHERE user_id = :u AND name = 'files (wiki)'"), {"u": user},
        ).scalar()

    def test_a_repeat_with_the_same_idempotency_key_reuses_the_copy(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-convert-repeat"
        sid = str(SourcesRepository(pg_conn).create(
            "files", user_id=user, type="file", directory_structure={"a.md": {"type": "text/markdown"}},
        )["id"])
        headers = {"Idempotency-Key": "modal-open-1"}

        first, first_task = self._convert_running_the_task(app, pg_conn, user, sid, headers)
        again, again_task = self._convert_running_the_task(app, pg_conn, user, sid, headers)

        assert first.status_code == again.status_code == 200
        assert first.json["source_id"] == again.json["source_id"]
        assert first_task.call_args.kwargs["idempotency_key"] == again_task.call_args.kwargs["idempotency_key"]
        assert self._copies(pg_conn, user) == 1

        # Another key (the modal opened again) is another copy.
        other, _ = self._convert_running_the_task(app, pg_conn, user, sid, {"Idempotency-Key": "modal-open-2"})
        assert other.json["source_id"] != first.json["source_id"]
        assert self._copies(pg_conn, user) == 2

    def test_without_an_idempotency_key_each_request_makes_its_own_copy(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-convert-keyless"
        sid = str(SourcesRepository(pg_conn).create(
            "files", user_id=user, type="file", directory_structure={"a.md": {"type": "text/markdown"}},
        )["id"])

        first, _ = self._convert_running_the_task(app, pg_conn, user, sid)
        again, _ = self._convert_running_the_task(app, pg_conn, user, sid)

        assert first.json["source_id"] != again.json["source_id"]
        assert self._copies(pg_conn, user) == 2

    def test_an_oversized_idempotency_key_is_400(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-convert-longkey"
        sid = str(SourcesRepository(pg_conn).create(
            "files", user_id=user, type="file", directory_structure={"a.md": {"type": "text/markdown"}},
        )["id"])

        response, mock_convert = self._convert_running_the_task(
            app, pg_conn, user, sid, {"Idempotency-Key": "k" * 257},
        )

        assert response.status_code == 400
        mock_convert.assert_not_called()

    def test_in_progress_ingest_rejected_409(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ConvertSourceToWiki
        from docsgpt.storage.db.repositories.ingest_chunk_progress import (
            IngestChunkProgressRepository,
        )
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-convert-ingesting"
        src = SourcesRepository(pg_conn).create(
            "ingesting", user_id=user, type="file",
            directory_structure={"a.md": {"type": "text/markdown"}},
        )
        sid = str(src["id"])
        # An active embed in flight (embedded 0 of 5) → "processing".
        IngestChunkProgressRepository(pg_conn).init_progress(sid, 5)

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.convert_source_to_wiki.delay"
        ) as mock_convert, app.test_request_context(
            f"/api/sources/{sid}/wiki/convert", method="POST"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ConvertSourceToWiki().post(sid)

        assert response.status_code == 409
        mock_convert.assert_not_called()

    def test_viewer_rejected_403(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ConvertSourceToWiki
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        owner = "alice-convert"
        viewer = "bob-convert-viewer"
        src = SourcesRepository(pg_conn).create(
            "files", user_id=owner, type="file",
            directory_structure={"a.md": {"type": "text/markdown"}},
        )
        sid = str(src["id"])
        _grant_team_access(pg_conn, owner, viewer, sid, "viewer")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.convert_source_to_wiki.delay"
        ) as mock_convert, app.test_request_context(
            f"/api/sources/{sid}/wiki/convert", method="POST"
        ):
            from flask import request
            request.decoded_token = {"sub": viewer}
            response = ConvertSourceToWiki().post(sid)

        assert response.status_code == 403
        mock_convert.assert_not_called()


class TestWikiPageEdit:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import WikiPage

        with app.test_request_context(
            "/api/sources/x/wiki/page", method="PUT", json={}
        ):
            from flask import request
            request.decoded_token = None
            response = WikiPage().put("x")
        assert response.status_code == 401

    def test_owner_writes_and_enqueues_reembed(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-owner"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=user, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ) as mock_reembed, app.test_request_context(
            f"/api/sources/{sid}/wiki/page",
            method="PUT",
            json={"path": "/notes.md", "content": "body"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPage().put(sid)

        assert response.status_code == 200
        assert response.json["page"]["path"] == "/notes.md"
        assert response.json["page"]["version"] is not None
        assert response.json["page"]["updated_via"] == "human"
        page = WikiPagesRepository(pg_conn).get_by_path(sid, "/notes.md")
        assert page["content"] == "body"
        assert page["updated_via"] == "human"
        mock_reembed.assert_called_once()
        assert mock_reembed.call_args.args[1] == "/notes.md"
        assert mock_reembed.call_args.kwargs["user"] == user

    def test_a_page_over_the_size_cap_is_refused(self, app, pg_conn):
        # The agent tool refuses a page over MAX_WIKI_PAGE_BYTES; a human edit must too.
        from docsgpt.agents.tools.wiki import MAX_WIKI_PAGE_BYTES
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-big"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=user, type="wiki", config={"kind": "wiki"})["id"])

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ) as mock_reembed, app.test_request_context(
            f"/api/sources/{sid}/wiki/page",
            method="PUT",
            # Multi-byte characters: the cap counts UTF-8 bytes, not characters.
            json={"path": "/big.md", "content": "é" * (MAX_WIKI_PAGE_BYTES // 2 + 1)},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPage().put(sid)

        assert response.status_code == 413
        assert str(MAX_WIKI_PAGE_BYTES) in response.json["message"]
        assert WikiPagesRepository(pg_conn).get_by_path(sid, "/big.md") is None
        mock_reembed.assert_not_called()

    def test_team_editor_reembeds_as_owner(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        owner = "alice-edit"
        editor = "bob-edit-editor"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=owner, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        _grant_team_access(pg_conn, owner, editor, sid, "editor")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ) as mock_reembed, app.test_request_context(
            f"/api/sources/{sid}/wiki/page",
            method="PUT",
            json={"path": "/e.md", "content": "edited"},
        ):
            from flask import request
            request.decoded_token = {"sub": editor}
            response = WikiPage().put(sid)

        assert response.status_code == 200
        # Re-embed runs AS the owner so the owner-scoped worker load resolves.
        assert mock_reembed.call_args.kwargs["user"] == owner

    def test_stale_version_returns_409(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-conflict"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=user, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        WikiPagesRepository(pg_conn).upsert(sid, "/c.md", "v1", updated_by=user)
        # Bump to version 2 so a stale expected_version=1 loses the race.
        WikiPagesRepository(pg_conn).upsert(sid, "/c.md", "v2", updated_by=user)

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ) as mock_reembed, app.test_request_context(
            f"/api/sources/{sid}/wiki/page",
            method="PUT",
            json={"path": "/c.md", "content": "v3", "expected_version": 1},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPage().put(sid)

        assert response.status_code == 409
        mock_reembed.assert_not_called()

    def test_a_versioned_edit_of_a_page_deleted_since_returns_409(self, app, pg_conn):
        # Bug: the PUT silently recreated the page the edit was based on.
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-deleted"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=user, type="wiki", config={"kind": "wiki"})["id"])
        page = WikiPagesRepository(pg_conn).upsert(sid, "/d.md", "v1", updated_by=user)
        WikiPagesRepository(pg_conn).delete_by_path(sid, "/d.md")

        response = self._put(
            app, pg_conn, sid, user, {"path": "/d.md", "content": "edit", "expected_version": page["version"]},
        )

        assert response.status_code == 409
        assert WikiPagesRepository(pg_conn).get_by_path(sid, "/d.md") is None

        # Without a version the same save creates the page again.
        assert self._put(app, pg_conn, sid, user, {"path": "/d.md", "content": "edit"}).status_code == 200
        assert WikiPagesRepository(pg_conn).get_by_path(sid, "/d.md")["content"] == "edit"

    def test_a_create_only_edit_of_a_page_recreated_since_returns_409(self, app, pg_conn):
        # The editor's save after "deleted" sends expected_version 0: it must not replace a page recreated meanwhile.
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-recreated"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=user, type="wiki", config={"kind": "wiki"})["id"])
        repo = WikiPagesRepository(pg_conn)
        repo.upsert(sid, "/d.md", "theirs", updated_by="agent", updated_via="agent")

        response = self._put(app, pg_conn, sid, user, {"path": "/d.md", "content": "mine", "expected_version": 0})

        assert response.status_code == 409
        assert repo.get_by_path(sid, "/d.md")["content"] == "theirs"

        # Still absent: the same save creates it.
        response = self._put(app, pg_conn, sid, user, {"path": "/e.md", "content": "mine", "expected_version": 0})
        assert response.status_code == 200
        assert repo.get_by_path(sid, "/e.md")["content"] == "mine"

    @pytest.mark.parametrize("expected_version", ["1", 1.5, True, -1, [1]])
    def test_a_non_integer_expected_version_returns_400(self, app, pg_conn, expected_version):
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-bad-version"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=user, type="wiki", config={"kind": "wiki"})["id"])
        WikiPagesRepository(pg_conn).upsert(sid, "/v.md", "v1", updated_by=user)

        response = self._put(
            app, pg_conn, sid, user, {"path": "/v.md", "content": "v2", "expected_version": expected_version},
        )

        assert response.status_code == 400
        assert WikiPagesRepository(pg_conn).get_by_path(sid, "/v.md")["content"] == "v1"

    def _put(self, app, pg_conn, sid, user, body):
        from docsgpt.api.user.sources.routes import WikiPage

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ), app.test_request_context(
            f"/api/sources/{sid}/wiki/page", method="PUT", json=body,
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            return WikiPage().put(sid)

    def test_a_body_edit_keeps_the_page_title(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-title"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=user, type="wiki", config={"kind": "wiki"})["id"])
        WikiPagesRepository(pg_conn).upsert(sid, "/t.md", "v1", title="Setup guide")

        response = self._put(app, pg_conn, sid, user, {"path": "/t.md", "content": "v2"})

        assert response.status_code == 200
        assert response.json["page"]["title"] == "Setup guide"
        assert WikiPagesRepository(pg_conn).get_by_path(sid, "/t.md")["title"] == "Setup guide"

    def test_a_title_only_edit_is_saved(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-title-only"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=user, type="wiki", config={"kind": "wiki"})["id"])
        WikiPagesRepository(pg_conn).upsert(sid, "/t.md", "same", title="Old")

        response = self._put(app, pg_conn, sid, user, {"path": "/t.md", "content": "same", "title": "New"})

        assert response.status_code == 200
        page = WikiPagesRepository(pg_conn).get_by_path(sid, "/t.md")
        assert page["title"] == "New"
        assert page["version"] == 2

    def test_a_title_that_is_not_text_is_400(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-edit-title-bad"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=user, type="wiki", config={"kind": "wiki"})["id"])

        response = self._put(app, pg_conn, sid, user, {"path": "/t.md", "content": "x", "title": 5})

        assert response.status_code == 400

    def test_a_title_over_the_cap_is_400(self, app, pg_conn):
        # The title is copied into every chunk of the page.
        from docsgpt.api.user.sources.routes import MAX_WIKI_TITLE_CHARS
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        user = "u-edit-title-long"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=user, type="wiki", config={"kind": "wiki"})["id"])

        response = self._put(
            app, pg_conn, sid, user, {"path": "/t.md", "content": "x", "title": "t" * (MAX_WIKI_TITLE_CHARS + 1)},
        )

        assert response.status_code == 400
        assert str(MAX_WIKI_TITLE_CHARS) in response.json["message"]
        assert WikiPagesRepository(pg_conn).get_by_path(sid, "/t.md") is None

        response = self._put(
            app, pg_conn, sid, user, {"path": "/t.md", "content": "x", "title": "é" * MAX_WIKI_TITLE_CHARS},
        )
        assert response.status_code == 200

    def test_traversal_path_returns_400(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-edit-traversal"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=user, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ), app.test_request_context(
            f"/api/sources/{sid}/wiki/page",
            method="PUT",
            json={"path": "/../secret.md", "content": "x"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = WikiPage().put(sid)
        assert response.status_code == 400

    def test_viewer_rejected_403(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiPage
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        owner = "alice-edit-viewer"
        viewer = "bob-edit-viewer"
        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=owner, type="wiki", config={"kind": "wiki"}
        )
        sid = str(src["id"])
        _grant_team_access(pg_conn, owner, viewer, sid, "viewer")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
        ) as mock_reembed, app.test_request_context(
            f"/api/sources/{sid}/wiki/page",
            method="PUT",
            json={"path": "/v.md", "content": "x"},
        ):
            from flask import request
            request.decoded_token = {"sub": viewer}
            response = WikiPage().put(sid)

        assert response.status_code == 403
        mock_reembed.assert_not_called()


def _settings_call(app, pg_conn, sid, user, method="GET", body=None):
    from docsgpt.api.user.sources.routes import WikiSettings

    with _patch_db(pg_conn), app.test_request_context(
        f"/api/sources/{sid}/wiki/settings", method=method, json=body
    ):
        from flask import request
        request.decoded_token = {"sub": user} if user else None
        resource = WikiSettings()
        return resource.get(sid) if method == "GET" else resource.put(sid)


class TestWikiSettings:
    def _wiki(self, pg_conn, owner, kind="wiki"):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        src = SourcesRepository(pg_conn).create(
            "wiki", user_id=owner, type=kind, config={"kind": kind}
        )
        return str(src["id"])

    def _stored(self, pg_conn, sid):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        return SourcesRepository(pg_conn).get_by_id(sid)["wiki_outside_edits"]

    def test_returns_401_unauthenticated(self, app, pg_conn):
        assert _settings_call(app, pg_conn, str(uuid.uuid4()), None).status_code == 401
        assert _settings_call(app, pg_conn, str(uuid.uuid4()), None, "PUT", {}).status_code == 401

    def test_defaults_to_off(self, app, pg_conn):
        sid = self._wiki(pg_conn, "alice-ws")
        response = _settings_call(app, pg_conn, sid, "alice-ws")
        assert response.status_code == 200
        assert response.json["allow_outside_edits"] is False
        assert "manage_settings" in response.json["allowed_actions"]

    def test_owner_turns_it_on_and_off(self, app, pg_conn):
        sid = self._wiki(pg_conn, "alice-ws-on")
        response = _settings_call(
            app, pg_conn, sid, "alice-ws-on", "PUT", {"allow_outside_edits": True}
        )
        assert response.status_code == 200
        assert response.json["allow_outside_edits"] is True
        assert self._stored(pg_conn, sid) is True
        assert _settings_call(app, pg_conn, sid, "alice-ws-on").json["allow_outside_edits"] is True
        _settings_call(app, pg_conn, sid, "alice-ws-on", "PUT", {"allow_outside_edits": False})
        assert self._stored(pg_conn, sid) is False

    def test_change_is_audited(self, app, pg_conn):
        from sqlalchemy import text

        sid = self._wiki(pg_conn, "alice-ws-audit")
        _settings_call(app, pg_conn, sid, "alice-ws-audit", "PUT", {"allow_outside_edits": True})
        row = pg_conn.execute(
            text("SELECT metadata FROM auth_events WHERE event = 'source.wiki_settings_updated' AND actor_id = :a"),
            {"a": "alice-ws-audit"},
        ).fetchone()
        assert row is not None
        assert row[0]["source_id"] == sid and row[0]["allow_outside_edits"] is True

    @pytest.mark.parametrize("level", ["editor", "viewer"])
    def test_team_member_reads_but_cannot_change(self, app, pg_conn, level):
        owner, member = f"alice-ws-{level}", f"bob-ws-{level}"
        sid = self._wiki(pg_conn, owner)
        _grant_team_access(pg_conn, owner, member, sid, level)
        read = _settings_call(app, pg_conn, sid, member)
        assert read.status_code == 200
        assert read.json["allow_outside_edits"] is False
        assert "manage_settings" not in read.json["allowed_actions"]
        response = _settings_call(
            app, pg_conn, sid, member, "PUT", {"allow_outside_edits": True}
        )
        assert response.status_code == 403
        assert self._stored(pg_conn, sid) is False

    def test_stranger_gets_404(self, app, pg_conn):
        sid = self._wiki(pg_conn, "alice-ws-404")
        assert _settings_call(app, pg_conn, sid, "eve-ws").status_code == 404
        response = _settings_call(app, pg_conn, sid, "eve-ws", "PUT", {"allow_outside_edits": True})
        assert response.status_code == 404
        assert self._stored(pg_conn, sid) is False

    @pytest.mark.parametrize("body", [{}, {"allow_outside_edits": "yes"}, {"allow_outside_edits": 1}])
    def test_bad_body_is_400(self, app, pg_conn, body):
        sid = self._wiki(pg_conn, "alice-ws-400")
        response = _settings_call(app, pg_conn, sid, "alice-ws-400", "PUT", body)
        assert response.status_code == 400
        assert self._stored(pg_conn, sid) is False

    def test_not_a_wiki_is_400(self, app, pg_conn):
        sid = self._wiki(pg_conn, "alice-ws-classic", kind="classic")
        response = _settings_call(
            app, pg_conn, sid, "alice-ws-classic", "PUT", {"allow_outside_edits": True}
        )
        assert response.status_code == 400
        assert self._stored(pg_conn, sid) is False

    def test_no_row_updated_is_404(self, app, pg_conn):
        sid = self._wiki(pg_conn, "alice-ws-gone")
        with patch(
            "docsgpt.storage.db.repositories.sources.SourcesRepository.set_wiki_outside_edits",
            return_value=False,
        ):
            response = _settings_call(
                app, pg_conn, sid, "alice-ws-gone", "PUT", {"allow_outside_edits": True}
            )
        assert response.status_code == 404
        assert response.json["success"] is False


# -- revisions (M09b: D29, D30) -------------------------------------------------


def _wiki_with_page(pg_conn, owner, content="body", **edit):
    from docsgpt.storage.db.repositories.sources import SourcesRepository
    from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

    sid = str(SourcesRepository(pg_conn).create("wiki", user_id=owner, type="wiki", config={"kind": "wiki"})["id"])
    page = WikiPagesRepository(pg_conn).upsert(
        sid, "/a.md", content, title="A", edit=WikiEdit(**({"actor": owner, "channel": "human"} | edit)),
    )
    return sid, page


def _call(app, pg_conn, user, path, method="GET", body=None):
    from docsgpt.api.user.sources.routes import (
        WikiDeletedPages, WikiPage, WikiPages, WikiRevision, WikiRevisionRestore, WikiRevisions,
    )

    with _patch_db(pg_conn), patch(
        "docsgpt.api.user.sources.routes.reembed_wiki_page.delay"
    ) as reembed, app.test_request_context(path, method=method, json=body):
        from flask import request

        request.decoded_token = {"sub": user}
        parts = path.split("?")[0].strip("/").split("/")
        sid = parts[2]
        if parts[-1] == "restore":
            response = WikiRevisionRestore().post(sid, parts[-2])
        elif parts[-1] == "deleted":
            response = WikiDeletedPages().get(sid)
        elif parts[-2] == "revisions":
            response = WikiRevision().get(sid, parts[-1])
        elif parts[-1] == "revisions":
            response = WikiRevisions().get(sid)
        elif parts[-1] == "pages":
            response = WikiPages().get(sid)
        elif method == "PUT":
            response = WikiPage().put(sid)
        else:
            response = WikiPage().get(sid)
    return response, reembed


class TestWikiRevisions:
    def test_lists_a_pages_history_without_content_and_reads_one(self, app, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        owner = "u-rev-list"
        sid, _page = _wiki_with_page(pg_conn, owner, "one")
        WikiPagesRepository(pg_conn).upsert(sid, "/a.md", "two", updated_by=owner, updated_via="human")

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert response.status_code == 200
        revisions = response.json["revisions"]
        assert [(r["version"], r["action"], r["channel"]) for r in revisions] == [
            (2, "edit", "human"), (1, "create", "human"),
        ]
        assert "content" not in revisions[0]

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions/{revisions[1]['id']}")
        assert response.status_code == 200
        assert response.json["revision"]["content"] == "one"

    def test_a_widget_edit_shows_the_widget_channel_and_the_agent(self, app, pg_conn):
        from docsgpt.storage.db.repositories.agents import AgentsRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner = "u-rev-widget"
        sid, _ = _wiki_with_page(pg_conn, owner)
        agent = str(AgentsRepository(pg_conn).create(owner, "Support Bot", "published")["id"])
        WikiPagesRepository(pg_conn).upsert(sid, "/a.md", "by the widget", edit=WikiEdit(
            channel="widget", agent_id=agent, conversation_id=str(uuid.uuid4()),
        ))

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/page?path=/a.md")
        page = response.json["page"]
        assert (page["updated_via"], page["updated_by"], page["created_by"]) == ("widget", None, owner)
        assert page["updated_agent"] == {"id": agent, "name": "Support Bot"}

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/pages")
        assert response.json["pages"][0]["updated_agent"]["name"] == "Support Bot"

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        latest = response.json["revisions"][0]
        assert (latest["channel"], latest["actor"], latest["agent"]) == (
            "widget", None, {"id": agent, "name": "Support Bot"},
        )

    def test_delete_then_restore_from_the_tombstone(self, app, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner = "u-rev-restore"
        sid, page = _wiki_with_page(pg_conn, owner, "keep me")
        WikiPagesRepository(pg_conn).delete_by_path(sid, "/a.md", edit=WikiEdit(channel="agent", actor=owner))
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        tombstone = response.json["revisions"][0]
        assert tombstone["action"] == "delete"

        response, reembed = _call(
            app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions/{tombstone['id']}/restore", method="POST",
        )
        assert response.status_code == 200
        restored = response.json["page"]
        assert (restored["path"], restored["updated_via"], restored["updated_by"]) == ("/a.md", "human", owner)
        assert WikiPagesRepository(pg_conn).get_by_path(sid, "/a.md")["content"] == "keep me"
        assert str(WikiPagesRepository(pg_conn).get_by_path(sid, "/a.md")["id"]) == str(page["id"])
        reembed.assert_called_once()
        assert reembed.call_args.kwargs["user"] == owner
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        tree = SourcesRepository(pg_conn).get_any(sid, owner)["directory_structure"]
        assert "a.md" in tree

    def test_a_stale_restore_is_409_and_a_taken_path_too(self, app, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository

        owner = "u-rev-stale"
        sid, _ = _wiki_with_page(pg_conn, owner, "one")
        WikiPagesRepository(pg_conn).upsert(sid, "/a.md", "two", updated_by=owner, updated_via="human")
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        first = response.json["revisions"][-1]

        response, reembed = _call(
            app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions/{first['id']}/restore", method="POST",
            body={"expected_version": 1},
        )
        assert response.status_code == 409
        reembed.assert_not_called()

    def test_a_restore_from_the_deleted_list_sends_version_0_and_is_409_once_the_page_is_back(self, app, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner = "u-rev-zero"
        sid, _ = _wiki_with_page(pg_conn, owner, "old")
        pages = WikiPagesRepository(pg_conn)
        pages.delete_by_path(sid, "/a.md", edit=WikiEdit(actor=owner, channel="human"))
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted")
        tombstone = response.json["pages"][0]["id"]
        path = f"/api/sources/{sid}/wiki/revisions/{tombstone}/restore"

        response, _ = _call(app, pg_conn, owner, path, method="POST", body={"expected_version": 0})
        assert response.status_code == 200
        pages.upsert(sid, "/a.md", "later edit", edit=WikiEdit(actor=owner, channel="human"))
        response, reembed = _call(app, pg_conn, owner, path, method="POST", body={"expected_version": 0})
        assert response.status_code == 409
        reembed.assert_not_called()
        assert pages.get_by_path(sid, "/a.md")["content"] == "later edit"
        response, _ = _call(app, pg_conn, owner, path, method="POST", body={"expected_version": -1})
        assert response.status_code == 400

    def test_a_viewer_reads_history_but_cannot_restore(self, app, pg_conn):
        owner, viewer = "u-rev-owner", "u-rev-viewer"
        sid, _ = _wiki_with_page(pg_conn, owner)
        _grant_team_access(pg_conn, owner, viewer, sid, "viewer")
        response, _ = _call(app, pg_conn, viewer, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert response.status_code == 200
        revision = response.json["revisions"][0]["id"]
        response, _ = _call(app, pg_conn, viewer, f"/api/sources/{sid}/wiki/revisions/{revision}/restore",
                            method="POST")
        assert response.status_code == 403

    def test_a_stranger_and_another_wikis_revision_are_404(self, app, pg_conn):
        owner = "u-rev-404"
        sid, _ = _wiki_with_page(pg_conn, owner)
        other, _ = _wiki_with_page(pg_conn, owner)
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{other}/wiki/revisions?path=/a.md")
        foreign = response.json["revisions"][0]["id"]

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions/{foreign}")
        assert response.status_code == 404
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions/{foreign}/restore",
                            method="POST")
        assert response.status_code == 404
        response, _ = _call(app, pg_conn, "u-stranger", f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert response.status_code == 404

    def test_a_list_needs_a_page_path_or_id(self, app, pg_conn):
        owner = "u-rev-400"
        sid, page = _wiki_with_page(pg_conn, owner)
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions")
        assert response.status_code == 400
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?page_id={page['id']}")
        assert [r["version"] for r in response.json["revisions"]] == [1]


class TestWikiRevisionNames:
    def test_a_revision_names_its_person_by_their_email_and_none_without_one(self, app, pg_conn):
        from docsgpt.storage.db.repositories.users import UsersRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner, editor = "u-rev-name-owner", "u-rev-name-editor"
        UsersRepository(pg_conn).upsert(editor, email="lena@example.com")
        sid, _ = _wiki_with_page(pg_conn, owner, "one")
        WikiPagesRepository(pg_conn).upsert(sid, "/a.md", "two", edit=WikiEdit(actor=editor, channel="human"))

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        names = [(r["actor"], r["actor_name"]) for r in response.json["revisions"]]
        assert names == [(editor, "lena@example.com"), (owner, None)]

        revision = response.json["revisions"][0]["id"]
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions/{revision}")
        assert response.json["revision"]["actor_name"] == "lena@example.com"

    def test_a_team_principal_is_named_by_its_team(self, app, pg_conn):
        from docsgpt.storage.db.repositories.teams import TeamsRepository
        from docsgpt.storage.db.repositories.users import UsersRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner = "u-rev-team-owner"
        team = TeamsRepository(pg_conn).create("Ops", f"ops-{uuid.uuid4().hex[:8]}", owner)
        principal = UsersRepository(pg_conn).team_principal(str(team["id"])) or UsersRepository(
            pg_conn
        ).create_team_principal(str(team["id"]))
        sid, _ = _wiki_with_page(pg_conn, owner, "one")
        WikiPagesRepository(pg_conn).upsert(
            sid, "/a.md", "two", edit=WikiEdit(actor=principal["user_id"], channel="human"),
        )
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert response.json["revisions"][0]["actor_name"] == "Team Ops"

    def test_a_revision_carries_the_conversions_origin_documents(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner = "u-rev-origin"
        sid = str(SourcesRepository(pg_conn).create("wiki", user_id=owner, type="wiki", config={"kind": "wiki"})["id"])
        origin = {"source_id": str(uuid.uuid4()), "path": "contracts/a.pdf", "title": "Contract A"}
        WikiPagesRepository(pg_conn).upsert(
            sid, "/a.md", "converted", edit=WikiEdit(actor=owner, channel="conversion"), origin_documents=[origin],
        )
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert response.json["revisions"][0]["origin_documents"] == [origin]


def _team_wiki_shared_with_dev(pg_conn):
    """A team wiki of Ops (adam, eddie, vera) shared with Dev (dora, rita, eddie), edited by adam, eddie, the team
    and rita (as a former Ops member): ``(source_id, ops_principal)``."""
    from docsgpt.storage.db.repositories.sources import SourcesRepository
    from docsgpt.storage.db.repositories.team_item_shares import TeamItemSharesRepository
    from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository
    from tests.workspaces.move_support import team

    ops, ops_p = team(pg_conn)
    dev, _ = team(pg_conn, owner="dora", name="Dev", members=(("rita", "team_viewer"), ("eddie", "team_member")))
    sid = str(SourcesRepository(pg_conn).create("wiki", user_id=ops_p, type="wiki", config={"kind": "wiki"})["id"])
    pages = WikiPagesRepository(pg_conn)
    for actor, content in (("adam", "one"), ("eddie", "two"), (ops_p, "three"), ("rita", "four")):
        pages.upsert(sid, "/a.md", content, title="A", edit=WikiEdit(actor=actor, channel="human"))
    TeamItemSharesRepository(pg_conn).share(ops, dev, "source", sid, "adam")
    return sid, ops_p


def _personal_wiki_with_two_teams(pg_conn):
    """olly's wiki: Acme (sam, viewer grant) and Builders (xena, editor grant) share it, and sam and xena share no
    team. olly, sam and xena each edited /a.md; xena deleted /gone.md that sam wrote. Returns the source id."""
    from docsgpt.storage.db.repositories.users import UsersRepository
    from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

    users = UsersRepository(pg_conn)
    for user in ("olly", "sam", "xena"):
        users.upsert(user, email=f"{user}@example.com")
    sid, _ = _wiki_with_page(pg_conn, "olly", "one")
    _grant_team_access(pg_conn, "olly", "sam", sid, "viewer")
    _grant_team_access(pg_conn, "olly", "xena", sid, "editor")
    pages = WikiPagesRepository(pg_conn)
    pages.upsert(sid, "/a.md", "two", edit=WikiEdit(actor="sam", channel="human"))
    pages.upsert(sid, "/a.md", "three", edit=WikiEdit(actor="xena", channel="human"))
    pages.upsert(sid, "/gone.md", "by sam", edit=WikiEdit(actor="sam", channel="human"))
    pages.delete_by_path(sid, "/gone.md", edit=WikiEdit(actor="sam", channel="human"))
    return sid


class TestWikiRevisionNamesToReaders:
    """A wiki's history names a person to its reader by the "Added by" rule (people_named_to)."""

    def test_an_owning_team_member_sees_every_editor_named(self, app, pg_conn):
        sid, ops_p = _team_wiki_shared_with_dev(pg_conn)
        response, _ = _call(app, pg_conn, "vera", f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert response.status_code == 200
        assert [(r["actor"], r["actor_name"]) for r in response.json["revisions"]] == [
            ("rita", "rita@example.com"), (ops_p, "Team Ops"),
            ("eddie", "eddie@example.com"), ("adam", "adam@example.com"),
        ]

    def test_a_receiving_team_member_sees_only_people_they_know(self, app, pg_conn):
        sid, ops_p = _team_wiki_shared_with_dev(pg_conn)
        response, _ = _call(app, pg_conn, "rita", f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert response.status_code == 200
        revisions = response.json["revisions"]
        assert [(r["actor"], r["actor_name"]) for r in revisions] == [
            ("rita", "rita@example.com"), (ops_p, "Team Ops"),
            ("eddie", "eddie@example.com"), (None, None),
        ]

        response, _ = _call(app, pg_conn, "rita", f"/api/sources/{sid}/wiki/revisions/{revisions[-1]['id']}")
        assert response.status_code == 200
        assert (response.json["revision"]["actor"], response.json["revision"]["actor_name"]) == (None, None)

    def test_a_personal_sharee_sees_the_owner_and_themself_but_not_a_stranger(self, app, pg_conn):
        sid = _personal_wiki_with_two_teams(pg_conn)
        response, _ = _call(app, pg_conn, "sam", f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert response.status_code == 200
        assert [(r["actor"], r["actor_name"]) for r in response.json["revisions"]] == [
            (None, None), ("sam", "sam@example.com"), ("olly", "olly@example.com"),
        ]

        response, _ = _call(app, pg_conn, "olly", f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        assert [r["actor_name"] for r in response.json["revisions"]] == [
            "xena@example.com", "sam@example.com", "olly@example.com",
        ]

    def test_the_deleted_listing_hides_a_stranger_too(self, app, pg_conn):
        sid = _personal_wiki_with_two_teams(pg_conn)
        response, _ = _call(app, pg_conn, "xena", f"/api/sources/{sid}/wiki/deleted")
        assert response.status_code == 200
        assert [(p["path"], p["actor"], p["actor_name"]) for p in response.json["pages"]] == [
            ("/gone.md", None, None),
        ]

        response, _ = _call(app, pg_conn, "olly", f"/api/sources/{sid}/wiki/deleted")
        assert [(p["actor"], p["actor_name"]) for p in response.json["pages"]] == [("sam", "sam@example.com")]


class TestWikiPageIdsToReaders:
    """A page's ``created_by`` / ``updated_by`` go to the wiki's owning side; anyone else gets only their own id."""

    @staticmethod
    def _ids(page):
        return page["created_by"], page["updated_by"]

    def test_the_owner_sees_both_ids(self, app, pg_conn):
        sid = _personal_wiki_with_two_teams(pg_conn)
        response, _ = _call(app, pg_conn, "olly", f"/api/sources/{sid}/wiki/page?path=/a.md")
        assert self._ids(response.json["page"]) == ("olly", "xena")
        response, _ = _call(app, pg_conn, "olly", f"/api/sources/{sid}/wiki/pages")
        assert [self._ids(p) for p in response.json["pages"]] == [("olly", "xena")]

    def test_a_personal_sharee_gets_no_one_elses_id(self, app, pg_conn):
        sid = _personal_wiki_with_two_teams(pg_conn)
        response, _ = _call(app, pg_conn, "sam", f"/api/sources/{sid}/wiki/page?path=/a.md")
        assert response.status_code == 200
        assert self._ids(response.json["page"]) == (None, None)
        response, _ = _call(app, pg_conn, "sam", f"/api/sources/{sid}/wiki/pages")
        assert [self._ids(p) for p in response.json["pages"]] == [(None, None)]

    def test_a_personal_sharee_gets_their_own_id(self, app, pg_conn):
        sid = _personal_wiki_with_two_teams(pg_conn)
        response, _ = _call(app, pg_conn, "xena", f"/api/sources/{sid}/wiki/page?path=/a.md")
        assert self._ids(response.json["page"]) == (None, "xena")

    def test_an_editor_sharees_write_and_restore_answer_only_their_own_id(self, app, pg_conn):
        sid = _personal_wiki_with_two_teams(pg_conn)
        response, _ = _call(
            app, pg_conn, "xena", f"/api/sources/{sid}/wiki/page", method="PUT",
            body={"path": "/a.md", "content": "four"},
        )
        assert response.status_code == 200, response.json
        assert self._ids(response.json["page"]) == (None, "xena")

        response, _ = _call(app, pg_conn, "xena", f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        first = response.json["revisions"][-1]["id"]
        response, _ = _call(
            app, pg_conn, "xena", f"/api/sources/{sid}/wiki/revisions/{first}/restore", method="POST",
        )
        assert response.status_code == 200, response.json
        assert self._ids(response.json["page"]) == (None, "xena")

    def test_the_owning_team_sees_every_id_and_a_receiving_team_only_its_own(self, app, pg_conn):
        sid, _ = _team_wiki_shared_with_dev(pg_conn)
        response, _ = _call(app, pg_conn, "vera", f"/api/sources/{sid}/wiki/page?path=/a.md")
        assert self._ids(response.json["page"]) == ("adam", "rita")
        response, _ = _call(app, pg_conn, "dora", f"/api/sources/{sid}/wiki/page?path=/a.md")
        assert self._ids(response.json["page"]) == (None, None)
        response, _ = _call(app, pg_conn, "rita", f"/api/sources/{sid}/wiki/page?path=/a.md")
        assert self._ids(response.json["page"]) == (None, "rita")


def _wiki_with_a_deleted_page(pg_conn):
    """A wiki with /gone.md (two versions, then deleted), /x.md (deleted, then a new page there) and /live.md (renamed
    from /old.md), read by a viewer and an editor: ``(source_id, gone_page_id)``."""
    from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

    owner = "u-dh-owner"
    sid, _ = _wiki_with_page(pg_conn, owner)
    _grant_team_access(pg_conn, owner, "u-dh-viewer", sid, "viewer")
    _grant_team_access(pg_conn, owner, "u-dh-editor", sid, "editor")
    pages = WikiPagesRepository(pg_conn)
    edit = WikiEdit(actor=owner, channel="human")
    gone = pages.upsert(sid, "/gone.md", "secret one", edit=edit)
    pages.upsert(sid, "/gone.md", "secret two", edit=edit)
    pages.delete_by_path(sid, "/gone.md", edit=edit)
    pages.upsert(sid, "/x.md", "old x", edit=edit)
    pages.delete_by_path(sid, "/x.md", edit=edit)
    pages.upsert(sid, "/x.md", "new x", edit=edit)
    pages.upsert(sid, "/old.md", "moved", edit=edit)
    pages.update_path(sid, "/old.md", "/live.md", edit=edit)
    return sid, str(gone["id"])


class TestWikiDeletedPageHistoryForEditors:
    """A deleted page's history is for editors: a viewer reads only pages that still exist."""

    def _revisions(self, app, pg_conn, user, sid, query):
        response, _ = _call(app, pg_conn, user, f"/api/sources/{sid}/wiki/revisions?{query}")
        assert response.status_code == 200, response.json
        return response.json["revisions"]

    def test_a_viewer_gets_no_revisions_of_a_deleted_page_by_path_or_page_id(self, app, pg_conn):
        sid, gone = _wiki_with_a_deleted_page(pg_conn)
        assert self._revisions(app, pg_conn, "u-dh-viewer", sid, "path=/gone.md") == []
        assert self._revisions(app, pg_conn, "u-dh-viewer", sid, f"page_id={gone}") == []
        x = self._revisions(app, pg_conn, "u-dh-viewer", sid, "path=/x.md")
        assert [(r["action"], r["version"]) for r in x] == [("create", 1)]

    def test_a_viewer_gets_404_on_a_deleted_pages_tombstone_and_older_revision(self, app, pg_conn):
        sid, gone = _wiki_with_a_deleted_page(pg_conn)
        history = self._revisions(app, pg_conn, "u-dh-editor", sid, f"page_id={gone}")
        assert [r["action"] for r in history] == ["delete", "edit", "create"]
        for revision in (history[0], history[-1]):
            response, _ = _call(app, pg_conn, "u-dh-viewer", f"/api/sources/{sid}/wiki/revisions/{revision['id']}")
            assert response.status_code == 404
            assert response.json == {"success": False, "message": "Revision not found"}

    def test_a_viewer_still_reads_a_live_pages_whole_history_from_before_a_rename(self, app, pg_conn):
        sid, _ = _wiki_with_a_deleted_page(pg_conn)
        live = self._revisions(app, pg_conn, "u-dh-viewer", sid, "path=/live.md")
        assert [(r["action"], r["path"]) for r in live] == [("rename", "/live.md"), ("create", "/old.md")]
        assert [r["id"] for r in self._revisions(app, pg_conn, "u-dh-viewer", sid, "path=/old.md")] == [
            r["id"] for r in live
        ]
        response, _ = _call(app, pg_conn, "u-dh-viewer", f"/api/sources/{sid}/wiki/revisions/{live[-1]['id']}")
        assert response.status_code == 200
        assert response.json["revision"]["content"] == "moved"

    def test_an_editor_still_reads_everything(self, app, pg_conn):
        sid, gone = _wiki_with_a_deleted_page(pg_conn)
        assert len(self._revisions(app, pg_conn, "u-dh-editor", sid, "path=/gone.md")) == 3
        x = self._revisions(app, pg_conn, "u-dh-editor", sid, "path=/x.md")
        assert sorted(r["action"] for r in x) == ["create", "create", "delete"]
        tombstone = self._revisions(app, pg_conn, "u-dh-owner", sid, f"page_id={gone}")[0]
        response, _ = _call(app, pg_conn, "u-dh-editor", f"/api/sources/{sid}/wiki/revisions/{tombstone['id']}")
        assert response.status_code == 200
        assert response.json["revision"]["content"] == "secret two"

    def test_a_page_restored_after_its_deletion_is_readable_by_a_viewer_again(self, app, pg_conn):
        sid, gone = _wiki_with_a_deleted_page(pg_conn)
        tombstone = self._revisions(app, pg_conn, "u-dh-editor", sid, f"page_id={gone}")[0]
        response, _ = _call(
            app, pg_conn, "u-dh-editor", f"/api/sources/{sid}/wiki/revisions/{tombstone['id']}/restore", method="POST",
            body={"expected_version": 0},
        )
        assert response.status_code == 200, response.json
        history = self._revisions(app, pg_conn, "u-dh-viewer", sid, "path=/gone.md")
        assert [r["action"] for r in history] == ["restore", "delete", "edit", "create"]
        response, _ = _call(app, pg_conn, "u-dh-viewer", f"/api/sources/{sid}/wiki/revisions/{tombstone['id']}")
        assert response.status_code == 200


class TestWikiDeletedPages:
    def test_lists_deleted_pages_newest_first_but_not_live_or_restored_ones(self, app, pg_conn):
        from docsgpt.storage.db.repositories.users import UsersRepository
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner = "u-del-list"
        UsersRepository(pg_conn).upsert(owner, email="owner@example.com")
        sid, _ = _wiki_with_page(pg_conn, owner, "a")
        pages = WikiPagesRepository(pg_conn)
        edit = WikiEdit(actor=owner, channel="human")
        pages.upsert(sid, "/b.md", "b", title="B", edit=edit)
        pages.upsert(sid, "/c.md", "c", title="C", edit=edit)
        pages.upsert(sid, "/live.md", "live", edit=edit)
        pages.delete_by_path(sid, "/b.md", edit=edit)
        pages.delete_by_path(sid, "/c.md", edit=edit)
        pages.delete_by_path(sid, "/a.md", edit=edit)
        # One transaction stamps every revision with the same time: make /b.md's deletion the older one.
        assert pg_conn.execute(sa_text(
            "UPDATE wiki_page_revisions SET created_at = created_at - interval '1 hour' "
            "WHERE source_id = CAST(:sid AS uuid) AND path = '/b.md' AND action = 'delete'"
        ), {"sid": str(sid)}).rowcount == 1
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/revisions?path=/a.md")
        pages.restore(sid, response.json["revisions"][0]["id"], edit)

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted")
        assert response.status_code == 200
        deleted = response.json["pages"]
        assert [(p["path"], p["title"], p["action"]) for p in deleted] == [
            ("/c.md", "C", "delete"), ("/b.md", "B", "delete"),
        ]
        assert deleted[0]["actor_name"] == "owner@example.com"
        assert "content" not in deleted[0]

    def test_pages_through_every_deleted_page_with_limit_and_offset(self, app, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner = "u-del-pages"
        sid, _ = _wiki_with_page(pg_conn, owner)
        pages = WikiPagesRepository(pg_conn)
        edit = WikiEdit(actor=owner, channel="human")
        for n in range(5):
            pages.upsert(sid, f"/p{n}.md", str(n), edit=edit)
            pages.delete_by_path(sid, f"/p{n}.md", edit=edit)

        seen, has_more = [], []
        for offset in (0, 2, 4):
            response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?limit=2&offset={offset}")
            assert response.status_code == 200
            seen += [p["path"] for p in response.json["pages"]]
            has_more.append(response.json["has_more"])
        assert has_more == [True, True, False]
        assert sorted(seen) == [f"/p{n}.md" for n in range(5)]
        assert len(seen) == 5

        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted")
        assert len(response.json["pages"]) == 5
        assert response.json["has_more"] is False
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted?limit=0&offset=-3")
        assert response.status_code == 200
        assert len(response.json["pages"]) == 1

    def test_an_editor_reads_them_a_viewer_gets_403_and_a_stranger_404(self, app, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner, editor, viewer = "u-del-owner", "u-del-editor", "u-del-viewer"
        sid, _ = _wiki_with_page(pg_conn, owner)
        WikiPagesRepository(pg_conn).delete_by_path(sid, "/a.md", edit=WikiEdit(actor=owner, channel="human"))
        _grant_team_access(pg_conn, owner, editor, sid, "editor")
        _grant_team_access(pg_conn, owner, viewer, sid, "viewer")

        response, _ = _call(app, pg_conn, editor, f"/api/sources/{sid}/wiki/deleted")
        assert response.status_code == 200
        assert [p["path"] for p in response.json["pages"]] == ["/a.md"]
        response, _ = _call(app, pg_conn, viewer, f"/api/sources/{sid}/wiki/deleted")
        assert response.status_code == 403
        assert "pages" not in response.json
        response, _ = _call(app, pg_conn, "u-del-stranger", f"/api/sources/{sid}/wiki/deleted")
        assert response.status_code == 404

    def test_a_member_of_a_team_the_wiki_was_shared_with_gets_403(self, app, pg_conn):
        sid, _ = _team_wiki_shared_with_dev(pg_conn)
        response, _ = _call(app, pg_conn, "rita", f"/api/sources/{sid}/wiki/deleted")
        assert response.status_code == 403
        response, _ = _call(app, pg_conn, "eddie", f"/api/sources/{sid}/wiki/deleted")
        assert response.status_code == 200

    def test_no_token_is_401(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import WikiDeletedPages

        sid, _ = _wiki_with_page(pg_conn, "u-del-anon")
        with _patch_db(pg_conn), app.test_request_context(f"/api/sources/{sid}/wiki/deleted"):
            from flask import request

            request.decoded_token = None
            response = WikiDeletedPages().get(sid)
        assert response.status_code == 401

    def test_a_listing_that_fails_is_400_not_an_empty_list(self, app, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiPageRevisionsRepository

        owner = "u-del-fail"
        sid, _ = _wiki_with_page(pg_conn, owner)
        with patch.object(WikiPageRevisionsRepository, "list_deleted", side_effect=RuntimeError("down")):
            response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted")
        assert response.status_code == 400
        assert response.json == {"success": False}

    def test_another_wikis_deleted_pages_are_not_listed(self, app, pg_conn):
        from docsgpt.storage.db.repositories.wiki_pages import WikiEdit, WikiPagesRepository

        owner = "u-del-other"
        sid, _ = _wiki_with_page(pg_conn, owner)
        other, _ = _wiki_with_page(pg_conn, owner)
        WikiPagesRepository(pg_conn).delete_by_path(other, "/a.md", edit=WikiEdit(actor=owner, channel="human"))
        response, _ = _call(app, pg_conn, owner, f"/api/sources/{sid}/wiki/deleted")
        assert response.json["pages"] == []
