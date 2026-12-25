"""Tests for docsgpt/api/user/sources/routes.py."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import text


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
    ), patch(
        "docsgpt.api.user.sources.upload.db_session", _yield
    ):
        yield


def _yield_conn(conn):
    @contextmanager
    def _yield():
        yield conn

    return _yield


def _seed_source(pg_conn, user, **kwargs):
    from docsgpt.storage.db.repositories.sources import SourcesRepository
    return SourcesRepository(pg_conn).create(
        kwargs.pop("name", "src"),
        user_id=user,
        **kwargs,
    )


class TestGetProviderFromRemoteData:
    def test_returns_none_for_empty(self):
        from docsgpt.api.user.sources.routes import (
            _get_provider_from_remote_data,
        )
        assert _get_provider_from_remote_data(None) is None
        assert _get_provider_from_remote_data("") is None

    def test_returns_from_dict(self):
        from docsgpt.api.user.sources.routes import (
            _get_provider_from_remote_data,
        )
        assert (
            _get_provider_from_remote_data({"provider": "gdrive"})
            == "gdrive"
        )

    def test_returns_from_json_string(self):
        from docsgpt.api.user.sources.routes import (
            _get_provider_from_remote_data,
        )
        assert (
            _get_provider_from_remote_data('{"provider": "github"}')
            == "github"
        )

    def test_returns_none_for_malformed_json(self):
        from docsgpt.api.user.sources.routes import (
            _get_provider_from_remote_data,
        )
        assert _get_provider_from_remote_data("not-json") is None


class TestCombinedJson:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import CombinedJson

        with app.test_request_context("/api/sources"):
            from flask import request
            request.decoded_token = None
            response = CombinedJson().get()
        assert response.status_code == 401

    def test_returns_only_real_user_sources(self, app, pg_conn):
        """No synthetic "Default" row: every entry is an ingested source
        with an id, so clients never have to special-case a placeholder."""
        from docsgpt.api.user.sources.routes import CombinedJson

        user = "u-list-sources"
        _seed_source(pg_conn, user, name="doc1", tokens="100")

        with _patch_db(pg_conn), app.test_request_context("/api/sources"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = CombinedJson().get()

        assert response.status_code == 200
        names = [d["name"] for d in response.json]
        assert "Default" not in names
        assert names == ["doc1"]
        assert all(d.get("id") for d in response.json)

    def test_a_web_source_carries_its_website_summary_and_file_count(self, app, pg_conn):
        # Citation links fall back to this list; without ``website`` a website
        # source would open as a plain file tree.
        from docsgpt.api.user.sources.routes import CombinedJson

        user = "u-list-web"
        leaf = {"type": "text/markdown", "size_bytes": 1, "token_count": 1}
        _seed_source(
            pg_conn, user, name="web", type="website",
            remote_data={"entries": [{"url": "https://www.docs.x.io/", "mode": "site"}]},
            directory_structure={
                "index.md": {**leaf, "url": "https://www.docs.x.io/"},
                "guide": {"a.md": {**leaf, "url": "https://www.docs.x.io/guide/a"}},
            },
        )
        _seed_source(pg_conn, user, name="flat", type="local")

        with _patch_db(pg_conn), app.test_request_context("/api/sources"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = CombinedJson().get()

        rows = {row["name"]: row for row in response.json}
        assert rows["web"]["website"] == {"hosts": ["docs.x.io"], "pages": 2}
        assert rows["web"]["files"] == 2
        assert rows["flat"]["website"] is None
        assert rows["flat"]["files"] is None

    def test_a_source_with_no_files_says_it_is_blank(self, app, pg_conn):
        # A blank source converts to a wiki in place, which an editor of a shared one may do.
        from docsgpt.api.user.sources.routes import CombinedJson

        user = "u-list-blank"
        _seed_source(pg_conn, user, name="filled", directory_structure={"a.md": {"type": "text/markdown"}})
        _seed_source(pg_conn, user, name="blank", type="local")

        with _patch_db(pg_conn), app.test_request_context("/api/sources"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = CombinedJson().get()

        rows = {row["name"]: row for row in response.json}
        assert (rows["filled"]["blank"], rows["blank"]["blank"]) == (False, True)

    def test_returns_empty_list_when_user_has_no_sources(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import CombinedJson

        with _patch_db(pg_conn), app.test_request_context("/api/sources"):
            from flask import request
            request.decoded_token = {"sub": "u-no-sources"}
            response = CombinedJson().get()

        assert response.status_code == 200
        assert response.json == []

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.sources.routes import CombinedJson

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.sources.routes.db_readonly", _broken
        ), app.test_request_context("/api/sources"):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = CombinedJson().get()
        assert response.status_code == 400


class TestPaginatedSources:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import PaginatedSources

        with app.test_request_context("/api/sources/paginated"):
            from flask import request
            request.decoded_token = None
            response = PaginatedSources().get()
        assert response.status_code == 401

    def test_returns_pagination_shape(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-pag"
        for i in range(5):
            _seed_source(pg_conn, user, name=f"doc-{i}")

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?page=1&rows=2"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        assert response.status_code == 200
        data = response.json
        assert data["total"] == 5
        assert data["totalPages"] == 3
        assert data["currentPage"] == 1
        assert len(data["paginated"]) == 2

    def test_counts_files_in_the_tree(self, app, pg_conn):
        """A card shows how many files a synced source holds."""
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-files"
        _seed_source(
            pg_conn, user, name="bucket",
            directory_structure={
                "a.pdf": {"type": "application/pdf", "token_count": 10},
                "docs": {"b.md": {"type": "text/markdown", "token_count": 5}},
            },
        )
        _seed_source(pg_conn, user, name="flat")

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?rows=10"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        by_name = {d["name"]: d for d in response.json["paginated"]}
        assert by_name["bucket"]["files"] == 2
        assert by_name["flat"]["files"] is None
        # A blank source converts to a wiki in place, which an editor of a shared one may do.
        assert (by_name["bucket"]["blank"], by_name["flat"]["blank"]) == (False, True)

    def test_search_filter(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-search"
        _seed_source(pg_conn, user, name="Alpha doc")
        _seed_source(pg_conn, user, name="Beta doc")

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?search=alpha"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        assert response.status_code == 200
        data = response.json
        assert data["total"] == 1
        assert data["paginated"][0]["name"] == "Alpha doc"

    def test_pagination_across_multiple_pages(self, app, pg_conn):
        """Every seeded doc surfaces exactly once across paginated windows."""
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-multi-page"
        expected = {f"doc-{i}" for i in range(7)}
        for name in expected:
            _seed_source(pg_conn, user, name=name)

        seen: set[str] = set()
        for page in (1, 2, 3):
            with _patch_db(pg_conn), app.test_request_context(
                f"/api/sources/paginated?page={page}&rows=3"
            ):
                from flask import request
                request.decoded_token = {"sub": user}
                response = PaginatedSources().get()
            assert response.status_code == 200
            for doc in response.json["paginated"]:
                seen.add(doc["name"])
        assert seen == expected

    def test_out_of_range_page_returns_empty_window(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-oor"
        _seed_source(pg_conn, user, name="only-one")
        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?page=99&rows=10"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        assert response.status_code == 200
        data = response.json
        assert data["total"] == 1
        # Prior behavior clamps ``currentPage`` back into range.
        assert data["currentPage"] == 1
        assert len(data["paginated"]) == 1

    def test_empty_result_set_shape(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import PaginatedSources

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?page=1&rows=10"
        ):
            from flask import request
            request.decoded_token = {"sub": "u-empty"}
            response = PaginatedSources().get()
        assert response.status_code == 200
        data = response.json
        assert data["total"] == 0
        # Legacy route returned ``max(1, ceil(0/rows)) == 1`` for empties.
        assert data["totalPages"] == 1
        assert data["paginated"] == []

    def test_search_hits_sql_not_post_filter(self, app, pg_conn):
        """Search must narrow ``total`` at the DB level, not in Python."""
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-sql-search"
        _seed_source(pg_conn, user, name="needle in a haystack")
        _seed_source(pg_conn, user, name="plain")
        _seed_source(pg_conn, user, name="another plain")

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?search=NEEDLE"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        data = response.json
        # ``total`` reflects the filtered count — would be 3 if filtering
        # happened after an unbounded fetch.
        assert data["total"] == 1
        assert data["paginated"][0]["name"] == "needle in a haystack"

    def test_response_shape_preserved(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-shape"
        _seed_source(pg_conn, user, name="shape-doc")
        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?page=1&rows=10"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        data = response.json
        # Top-level contract the frontend relies on.
        assert set(data.keys()) >= {"total", "totalPages", "currentPage", "paginated"}
        # Each paginated entry exposes the legacy per-row keys.
        row = data["paginated"][0]
        for key in (
            "id", "name", "date", "model", "location", "tokens",
            "retriever", "syncFrequency", "provider", "isNested", "type",
            "ingestStatus",
        ):
            assert key in row

    def test_a_web_source_carries_its_hosts_and_page_count(self, app, pg_conn):
        # The Knowledge card shows where a website source comes from.
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-web-card"
        leaf = {"type": "text/markdown", "size_bytes": 1, "token_count": 1}
        _seed_source(
            pg_conn, user, name="web", type="website",
            remote_data={"entries": [
                {"url": "https://www.docs.x.io/", "mode": "site"},
                {"url": "https://github.com/a/b", "mode": "page"},
            ]},
            directory_structure={
                "docs.x.io": {"index.md": {**leaf, "url": "https://www.docs.x.io/"}},
                "github.com": {"a": {"b.md": {**leaf, "url": "https://github.com/a/b"}}},
            },
        )
        # Ingested before pages carried their URL: every leaf is still a page.
        _seed_source(
            pg_conn, user, name="legacy", type="crawler", remote_data={"url": "https://y.io/"},
            directory_structure={"index.md": leaf, "guide": {"a.md": leaf, "b.md": leaf}},
        )
        _seed_source(pg_conn, user, name="upload", type="local")
        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?page=1&rows=10&sort=name&order=asc"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        rows = {row["name"]: row for row in response.json["paginated"]}
        assert rows["web"]["website"] == {"hosts": ["docs.x.io", "github.com"], "pages": 2}
        assert rows["legacy"]["website"] == {"hosts": ["y.io"], "pages": 3}
        assert rows["upload"]["website"] is None

    def test_a_bad_stored_web_row_does_not_break_the_listing(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-web-bad"
        leaf = {"type": "text/markdown", "size_bytes": 1, "token_count": 1}
        _seed_source(pg_conn, user, name="bad-legacy", type="url", remote_data={"url": "http://[x"})
        _seed_source(
            pg_conn, user, name="bad-website", type="website",
            remote_data={"entries": [{"url": "http://[x", "mode": "page"}]},
        )
        _seed_source(
            pg_conn, user, name="good", type="website",
            remote_data={"entries": [{"url": "https://x.io/", "mode": "site"}]},
            directory_structure={"index.md": {**leaf, "url": "https://x.io/"}},
        )
        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?page=1&rows=10&sort=name&order=asc"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        assert response.status_code == 200
        rows = {row["name"]: row for row in response.json["paginated"]}
        assert rows["bad-legacy"]["website"] is None
        assert rows["bad-website"]["website"] is None
        assert rows["good"]["website"] == {"hosts": ["x.io"], "pages": 1}

    def test_an_address_stored_without_a_scheme_still_names_its_host(self, app):
        from docsgpt.api.user.sources.routes import _website_summary

        row = {"type": "website", "remote_data": {"entries": [
            {"url": "docs.x.io/a", "mode": "page"},
            {"url": "www.docs.x.io/b", "mode": "page"},
            {"url": "Y.io/c", "mode": "page"},
        ]}}
        with app.app_context():
            assert _website_summary(row) == {"hosts": ["docs.x.io", "y.io"], "pages": 0}

    def test_one_failing_summary_does_not_fail_the_listing(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-web-raise"
        _seed_source(
            pg_conn, user, name="web", type="website",
            remote_data={"entries": [{"url": "https://x.io/", "mode": "site"}]},
        )
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.config_from_legacy", side_effect=RuntimeError("boom")
        ), app.test_request_context("/api/sources/paginated?page=1&rows=10"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        assert response.status_code == 200
        assert response.json["paginated"][0]["website"] is None

    def test_a_converted_wiki_has_no_website_summary(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-web-wiki"
        leaf = {"type": "text/markdown", "size_bytes": 1, "token_count": 1}
        _seed_source(
            pg_conn, user, name="wiki", type="website", config={"kind": "wiki"},
            remote_data={"entries": [{"url": "https://x.io/", "mode": "site"}]},
            directory_structure={"index.md": {**leaf, "url": "https://x.io/"}},
        )
        with _patch_db(pg_conn), app.test_request_context("/api/sources/paginated?page=1&rows=10"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        assert response.json["paginated"][0]["website"] is None

    def test_exposes_stalled_ingest_status(self, app, pg_conn):
        """A source whose ingest the reconciler escalated to 'stalled'
        surfaces ingestStatus='failed' so the UI can badge it.
        """
        from docsgpt.api.user.sources.routes import PaginatedSources

        user = "u-ingest-status"
        src = _seed_source(pg_conn, user, name="stalled-doc", type="file")
        pg_conn.execute(
            text(
                """
                INSERT INTO ingest_chunk_progress (
                    source_id, total_chunks, embedded_chunks, last_index,
                    status
                )
                VALUES (CAST(:sid AS uuid), 907, 9, 8, 'stalled')
                """
            ),
            {"sid": str(src["id"])},
        )
        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/paginated?page=1&rows=10"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = PaginatedSources().get()
        row = response.json["paginated"][0]
        assert row["ingestStatus"] == "failed"


class TestDeleteOldIndexes:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        with app.test_request_context("/api/delete_old?source_id=x"):
            from flask import request
            request.decoded_token = None
            response = DeleteOldIndexes().get()
        assert response.status_code == 401

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        with app.test_request_context("/api/delete_old"):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = DeleteOldIndexes().get()
        assert response.status_code == 400

    def test_returns_404_missing_source(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        with _patch_db(pg_conn), app.test_request_context(
            "/api/delete_old?source_id=00000000-0000-0000-0000-000000000000"
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = DeleteOldIndexes().get()
        assert response.status_code == 404

    def test_deletes_non_faiss_source(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        user = "u-del-src"
        src = _seed_source(pg_conn, user, name="remove-me")

        fake_storage = MagicMock()
        fake_storage.is_directory.return_value = False
        fake_vs = MagicMock()

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE",
            "milvus",
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage",
            return_value=fake_storage,
        ), patch(
            "docsgpt.api.user.sources.routes.VectorCreator.create_vectorstore",
            return_value=fake_vs,
        ), app.test_request_context(
            f"/api/delete_old?source_id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteOldIndexes().get()
        assert response.status_code == 200
        fake_vs.delete_index.assert_called_once()

    def test_deleting_a_source_drops_its_staged_rebuild(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        user = "u-del-staged"
        src = _seed_source(pg_conn, user, name="remove-me")
        fake_storage = MagicMock()
        fake_storage.is_directory.return_value = False
        discarded = []

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE", "pgvector",
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage", return_value=fake_storage,
        ), patch(
            "docsgpt.api.user.sources.routes.VectorCreator.create_vectorstore", return_value=MagicMock(),
        ), patch(
            "docsgpt.api.user.sources.routes.discard_staged_index", side_effect=discarded.append,
        ), app.test_request_context(
            f"/api/delete_old?source_id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteOldIndexes().get()
        assert response.status_code == 200
        assert discarded == [str(src["id"])]

    @pytest.mark.parametrize("graph_fails", [False, True])
    def test_deleting_a_source_deletes_its_graph(self, app, pg_conn, graph_fails):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        user = "u-del-graph"
        src = _seed_source(pg_conn, user, name="graph-src")
        fake_storage = MagicMock()
        fake_storage.is_directory.return_value = False
        graph = MagicMock()
        if graph_fails:
            graph.delete_by_source.side_effect = RuntimeError("graph db down")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE", "pgvector",
        ), patch(
            "docsgpt.api.user.sources.routes.settings.GRAPHRAG_ENABLED", True,
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage", return_value=fake_storage,
        ), patch(
            "docsgpt.api.user.sources.routes.VectorCreator.create_vectorstore", return_value=MagicMock(),
        ), patch(
            "docsgpt.api.user.sources.routes.discard_staged_index",
        ), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=graph,
        ), app.test_request_context(
            f"/api/delete_old?source_id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteOldIndexes().get()

        # A graph that could not be deleted is left to the orphan sweep; the source still goes.
        assert response.status_code == 200
        graph.delete_by_source.assert_called_once_with(str(src["id"]), keep_tombstones=False)

    def test_a_source_without_graphrag_touches_no_graph(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        user = "u-del-nograph"
        src = _seed_source(pg_conn, user, name="plain-src")
        fake_storage = MagicMock()
        fake_storage.is_directory.return_value = False

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE", "milvus",
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage", return_value=fake_storage,
        ), patch(
            "docsgpt.api.user.sources.routes.VectorCreator.create_vectorstore", return_value=MagicMock(),
        ), patch("docsgpt.graphrag.store.GraphStore") as graph_store, app.test_request_context(
            f"/api/delete_old?source_id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteOldIndexes().get()

        assert response.status_code == 200
        graph_store.assert_not_called()

    def test_deletes_faiss_source(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        user = "u-faiss-del"
        src = _seed_source(
            pg_conn, user, name="faiss-src", file_path="/tmp/x"
        )

        fake_storage = MagicMock()
        fake_storage.file_exists.return_value = True
        fake_storage.is_directory.return_value = False

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE",
            "faiss",
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage",
            return_value=fake_storage,
        ), app.test_request_context(
            f"/api/delete_old?source_id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteOldIndexes().get()
        assert response.status_code == 200
        assert fake_storage.delete_file.call_count >= 2

    def test_delete_ignores_missing_file_error(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        user = "u-nofile"
        src = _seed_source(
            pg_conn, user, name="nofile", file_path="/tmp/missing",
        )

        fake_storage = MagicMock()
        fake_storage.file_exists.return_value = False
        fake_storage.is_directory.return_value = False
        fake_storage.delete_file.side_effect = FileNotFoundError("gone")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE",
            "milvus",
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage",
            return_value=fake_storage,
        ), patch(
            "docsgpt.api.user.sources.routes.VectorCreator.create_vectorstore",
            return_value=MagicMock(),
        ), app.test_request_context(
            f"/api/delete_old?source_id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteOldIndexes().get()
        assert response.status_code == 200


class TestDeleteKeepsSharedFiles:
    """Two sources of one name used to be stored in one folder; deleting one must not take the other's files."""

    FOLDER = "inputs/u/docs"

    def _storage(self):
        files = [f"{self.FOLDER}/a.md", f"{self.FOLDER}/b.md"]
        storage = MagicMock(files=files)
        storage.is_directory.side_effect = lambda path: any(f.startswith(f"{path}/") for f in files)
        storage.list_files.side_effect = lambda path: [f for f in files if f.startswith(f"{path}/")]

        def delete_file(path):
            if path not in files:
                raise FileNotFoundError(path)
            files.remove(path)
            return True

        storage.delete_file.side_effect = delete_file
        return storage

    def _delete(self, app, pg_conn, src, storage, **patches):
        from docsgpt.api.user.sources import routes

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE", "milvus",
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage", return_value=storage,
        ), patch(
            "docsgpt.api.user.sources.routes.VectorCreator.create_vectorstore",
        ) as create_store, app.app_context():
            if patches:
                with patch.multiple("docsgpt.api.user.sources.routes", **patches):
                    return routes.delete_source(src["user_id"], src), create_store
            return routes.delete_source(src["user_id"], src), create_store

    def _row(self, pg_conn, src):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        return SourcesRepository(pg_conn).get_any(str(src["id"]), src["user_id"])

    def test_the_files_go_with_the_last_source_of_the_folder(self, app, pg_conn):
        # A source moved to a team keeps its folder, so the other one can have another owner.
        mine = _seed_source(pg_conn, "u", name="docs", file_path=self.FOLDER)
        other = _seed_source(pg_conn, "someone-else", name="docs", file_path=self.FOLDER)
        storage = self._storage()

        deleted, create_store = self._delete(app, pg_conn, mine, storage)

        assert deleted is True
        assert self._row(pg_conn, mine) is None
        create_store.return_value.delete_index.assert_called_once()
        assert len(storage.files) == 2

        assert self._delete(app, pg_conn, other, storage)[0] is True
        assert storage.files == []

    def test_a_folder_of_its_own_is_deleted(self, app, pg_conn):
        src = _seed_source(pg_conn, "u", name="docs", file_path=self.FOLDER)
        _seed_source(pg_conn, "u", name="docs", file_path=f"{self.FOLDER}-1a2b3c4d")
        storage = self._storage()

        assert self._delete(app, pg_conn, src, storage)[0] is True
        assert storage.files == []

    @pytest.mark.fresh_db
    def test_two_deletes_at_once_leave_no_files_behind(self, app, pg_engine):
        # Each on connections of its own: the second waits for the first, then finds itself the last.
        from docsgpt.api.user.sources import routes
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        with pg_engine.begin() as conn:
            sources = [_seed_source(conn, owner, name="docs", file_path=self.FOLDER) for owner in ("u", "someone-else")]
        storage = self._storage()
        started, inside, most = threading.Barrier(2), [0], [0]

        def delete_index():
            inside[0] += 1
            most[0] = max(most[0], inside[0])
            # Long enough for the other delete to get this far too, were it not waiting.
            time.sleep(0.3)
            inside[0] -= 1

        def delete(src):
            with app.app_context():
                started.wait(timeout=10)
                return routes.delete_source(src["user_id"], src)

        with patch("docsgpt.api.user.sources.routes.db_session", pg_engine.begin), patch(
            "docsgpt.api.user.sources.routes.db_readonly", pg_engine.connect,
        ), patch("docsgpt.api.user.sources.upload.db_session", pg_engine.begin), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE", "milvus",
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage", return_value=storage,
        ), patch(
            "docsgpt.api.user.sources.routes.VectorCreator.create_vectorstore",
            return_value=MagicMock(delete_index=delete_index),
        ), ThreadPoolExecutor(2) as pool:
            deleted = list(pool.map(delete, sources))

        assert deleted == [True, True]
        assert most[0] == 1
        with pg_engine.connect() as conn:
            repo = SourcesRepository(conn)
            assert [repo.get_any(str(src["id"]), src["user_id"]) for src in sources] == [None, None]
        assert storage.files == []

    @pytest.mark.parametrize("still_stored", [True, False])
    @pytest.mark.parametrize("path", [FOLDER, f"{FOLDER}.md"])
    def test_a_file_the_store_did_not_remove_keeps_the_source(self, app, pg_conn, path, still_stored):
        # S3 answers False for a failed delete; local storage does for a file already gone.
        src = _seed_source(pg_conn, "u", name="docs", file_path=path)
        storage = self._storage()

        def delete_file(stored):
            if not still_stored and stored in storage.files:
                storage.files.remove(stored)
            return False

        storage.delete_file.side_effect = delete_file
        # For the folder, not even S3's own check for the file says it is there.
        storage.file_exists.side_effect = lambda stored: still_stored and stored == f"{self.FOLDER}.md"

        assert self._delete(app, pg_conn, src, storage)[0] is not still_stored
        assert (self._row(pg_conn, src) is not None) is still_stored

    @pytest.mark.parametrize("raise_busy", [True, False])
    def test_a_folder_that_stays_busy_keeps_the_source(self, app, pg_conn, raise_busy):
        from docsgpt.api.user.sources import routes
        from docsgpt.api.user.sources.upload import SourceFilesBusy
        from docsgpt.vectorstore.index_lock import SourceBusy

        src = _seed_source(pg_conn, "u", name="docs", file_path=self.FOLDER)
        lock = MagicMock(side_effect=SourceFilesBusy(self.FOLDER))

        with patch.object(routes, "_source_files_lock", lock), app.app_context(), _patch_db(pg_conn):
            if raise_busy:
                with pytest.raises(SourceBusy):
                    routes.delete_source("u", src, raise_busy=True)
            else:
                assert routes.delete_source("u", src) is False
        lock.assert_called_once_with(self.FOLDER)
        assert self._row(pg_conn, src) is not None

    def test_a_failed_lock_keeps_the_source(self, app, pg_conn):
        src = _seed_source(pg_conn, "u", name="docs", file_path=self.FOLDER)
        storage = self._storage()

        deleted, create_store = self._delete(
            app, pg_conn, src, storage, _source_files_lock=MagicMock(side_effect=RuntimeError("db down")),
        )

        assert deleted is False
        assert self._row(pg_conn, src) is not None
        create_store.assert_not_called()

    def test_nothing_is_deleted_when_sharing_cannot_be_told(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        src = _seed_source(pg_conn, "u", name="docs", file_path=self.FOLDER)
        storage = self._storage()

        with patch.object(SourcesRepository, "shares_file_path", side_effect=RuntimeError("db down")):
            deleted, create_store = self._delete(app, pg_conn, src, storage)

        assert deleted is False
        assert self._row(pg_conn, src) is not None
        create_store.assert_not_called()
        assert len(storage.files) == 2


class TestDeleteMovesWaitingAgents:
    """Deleting a source makes the agent moves its wiki copies wait on, before ``ON DELETE SET NULL`` empties them."""

    def _delete(self, app, pg_conn, user, source_id, **patches):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        storage = MagicMock()
        storage.is_directory.return_value = False
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.settings.VECTOR_STORE", "milvus",
        ), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage", return_value=storage,
        ), patch(
            "docsgpt.api.user.sources.routes.VectorCreator.create_vectorstore", return_value=MagicMock(),
        ), app.test_request_context(f"/api/delete_old?source_id={source_id}"):
            from flask import request

            request.decoded_token = {"sub": user}
            if patches:
                with patch.multiple("docsgpt.worker", **patches):
                    return DeleteOldIndexes().get()
            return DeleteOldIndexes().get()

    def _copy(self, pg_conn, owner, original_id, actor):
        return str(_seed_source(
            pg_conn, owner, name="orig (wiki)", type="wiki", config={"kind": "wiki"},
            metadata={"agents_move_pending": {"from": original_id, "actor": actor}},
        )["id"])

    def _pending(self, pg_conn, copy_id, owner):
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.source_record import SourceOperationalState

        row = SourcesRepository(pg_conn).get_any(copy_id, owner)
        return SourceOperationalState.parse(row["metadata"]).agents_move_pending

    def test_the_waiting_agents_move_to_the_copy(self, app, pg_conn):
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        user = "u-del-pending-move"
        original = str(_seed_source(pg_conn, user, name="orig")["id"])
        other = str(_seed_source(pg_conn, user, name="other")["id"])
        copy_id = self._copy(pg_conn, user, original, user)
        agents = AgentsRepository(pg_conn)
        primary = agents.create(user, "primary", "published", source_id=original)
        extra = agents.create(user, "extra", "published", source_id=other, extra_source_ids=[original])

        response = self._delete(app, pg_conn, user, original)

        assert response.status_code == 200
        assert str(agents.get_any(str(primary["id"]), user)["source_id"]) == copy_id
        assert [str(s) for s in agents.get_any(str(extra["id"]), user)["extra_source_ids"]] == [copy_id]
        assert self._pending(pg_conn, copy_id, user) is None

    def test_an_agent_the_person_who_asked_may_not_edit_stays(self, app, pg_conn):
        # The move runs as the person who asked for it, not as whoever deletes the original.
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        user = "u-del-pending-actor"
        original = str(_seed_source(pg_conn, user, name="orig")["id"])
        copy_id = self._copy(pg_conn, user, original, "someone-else")
        agents = AgentsRepository(pg_conn)
        agent = agents.create(user, "private", "published", source_id=original)

        response = self._delete(app, pg_conn, user, original)

        assert response.status_code == 200
        assert agents.get_any(str(agent["id"]), user)["source_id"] is None
        assert self._pending(pg_conn, copy_id, user) is None

    def test_a_failed_move_still_deletes_the_source(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-del-pending-fail"
        original = str(_seed_source(pg_conn, user, name="orig")["id"])
        copy_id = self._copy(pg_conn, user, original, user)

        response = self._delete(
            app, pg_conn, user, original, _move_agents_to_copy=MagicMock(side_effect=RuntimeError("db down")),
        )

        assert response.status_code == 200
        assert SourcesRepository(pg_conn).get_any(original, user) is None
        assert SourcesRepository(pg_conn).get_any(copy_id, user) is not None


class TestDeleteUnderTheIndexLock:
    """A delete holds the source's index lock: a sync or page change saving meanwhile would bring its index back."""

    def _delete(self, app, pg_conn, user, src, lock, storage):
        from docsgpt.api.user.sources.routes import DeleteOldIndexes

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.access.source_index_lock", lock,
        ), patch("docsgpt.api.user.sources.routes.settings.VECTOR_STORE", "faiss"), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage", return_value=storage,
        ), app.test_request_context(f"/api/delete_old?source_id={src['id']}"):
            from flask import request
            request.decoded_token = {"sub": user}
            return DeleteOldIndexes().get()

    def test_the_index_and_row_go_while_the_lock_is_held(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-del-locked"
        src = _seed_source(pg_conn, user, name="faiss-src")
        held = []
        storage = MagicMock()
        storage.file_exists.return_value = True
        storage.delete_file.side_effect = lambda path: held.append(("deleted", path))

        @contextmanager
        def fake_lock(source_id, wait_seconds, **kwargs):
            held.append(("locked", source_id, wait_seconds))
            yield
            held.append(("released", SourcesRepository(pg_conn).get_any(str(src["id"]), user)))

        response = self._delete(app, pg_conn, user, src, fake_lock, storage)

        assert response.status_code == 200, response.json
        assert held[0][:2] == ("locked", str(src["id"]))
        # A request waits seconds, not the worker's hour.
        assert 0 < held[0][2] <= 5
        assert ("deleted", f"indexes/{src['id']}/index.faiss") in held
        # The row is gone before the lock is released.
        assert held[-1] == ("released", None)

    def test_a_busy_source_is_409_and_kept(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.vectorstore.index_lock import SourceBusy

        user = "u-del-busy"
        src = _seed_source(pg_conn, user, name="faiss-src")
        storage = MagicMock()
        storage.file_exists.return_value = True

        @contextmanager
        def busy(*args, **kwargs):
            raise SourceBusy("busy")
            yield

        response = self._delete(app, pg_conn, user, src, busy, storage)

        assert response.status_code == 409
        assert response.json["success"] is False
        assert response.json["code"] == "source_busy"
        storage.delete_file.assert_not_called()
        assert SourcesRepository(pg_conn).get_any(str(src["id"]), user) is not None

    def test_a_busy_source_fails_a_delete_that_asked_for_a_bool(self, app, pg_conn):
        # Removing a connection with its sources lists a busy one as failed.
        from docsgpt.api.user.sources.routes import delete_source
        from docsgpt.vectorstore.index_lock import SourceBusy

        user = "u-del-busy-bool"
        src = _seed_source(pg_conn, user, name="faiss-src")

        @contextmanager
        def busy(*args, **kwargs):
            raise SourceBusy("busy")
            yield

        with _patch_db(pg_conn), patch("docsgpt.api.user.sources.access.source_index_lock", busy), patch(
            "docsgpt.api.user.sources.routes.StorageCreator.get_storage", return_value=MagicMock(),
        ), app.app_context():
            assert delete_source(user, src) is False


class TestRedirectToSources:
    def test_redirects(self, app):
        from docsgpt.api.user.sources.routes import RedirectToSources

        with app.test_request_context("/api/combine"):
            response = RedirectToSources().get()
        assert response.status_code == 301


class TestManageSync:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import ManageSync

        with app.test_request_context(
            "/api/manage_sync", method="POST",
            json={"source_id": "x", "sync_frequency": "daily"},
        ):
            from flask import request
            request.decoded_token = None
            response = ManageSync().post()
        assert response.status_code == 401

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.sources.routes import ManageSync

        with app.test_request_context(
            "/api/manage_sync", method="POST", json={"source_id": "x"}
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = ManageSync().post()
        assert response.status_code == 400

    def test_returns_400_invalid_frequency(self, app):
        from docsgpt.api.user.sources.routes import ManageSync

        with app.test_request_context(
            "/api/manage_sync",
            method="POST",
            json={"source_id": "x", "sync_frequency": "hourly"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = ManageSync().post()
        assert response.status_code == 400
        assert response.json["code"] == "bad_sync_frequency"
        assert response.json["error"] == response.json["message"]

    def test_returns_404_missing_source(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ManageSync

        with _patch_db(pg_conn), app.test_request_context(
            "/api/manage_sync",
            method="POST",
            json={
                "source_id": "00000000-0000-0000-0000-000000000000",
                "sync_frequency": "daily",
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = ManageSync().post()
        assert response.status_code == 404

    def test_updates_sync_frequency(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ManageSync
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-sync"
        src = _seed_source(pg_conn, user, name="sync-src")

        with _patch_db(pg_conn), app.test_request_context(
            "/api/manage_sync",
            method="POST",
            json={"source_id": str(src["id"]), "sync_frequency": "weekly"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ManageSync().post()
        assert response.status_code == 200
        got = SourcesRepository(pg_conn).get_any(str(src["id"]), user)
        assert got["sync_frequency"] == "weekly"

    def test_a_wiki_cannot_be_scheduled(self, app, pg_conn):
        """A sync would replace a wiki's pages with the remote content."""
        from docsgpt.api.user.sources.routes import ManageSync
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-sync-wiki"
        src = _seed_source(pg_conn, user, name="wiki", config={"kind": "wiki"})

        with _patch_db(pg_conn), app.test_request_context(
            "/api/manage_sync",
            method="POST",
            json={"source_id": str(src["id"]), "sync_frequency": "weekly"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ManageSync().post()
        assert response.status_code == 400
        assert response.json["code"] == "wiki"
        assert response.json["error"] == response.json["message"]
        got = SourcesRepository(pg_conn).get_any(str(src["id"]), user)
        assert got["sync_frequency"] in (None, "never")

    def test_a_wiki_can_still_be_set_to_never(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ManageSync
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-sync-wiki-never"
        src = _seed_source(
            pg_conn, user, name="wiki", config={"kind": "wiki"},
            sync_frequency="weekly",
        )

        with _patch_db(pg_conn), app.test_request_context(
            "/api/manage_sync",
            method="POST",
            json={"source_id": str(src["id"]), "sync_frequency": "never"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ManageSync().post()
        assert response.status_code == 200
        got = SourcesRepository(pg_conn).get_any(str(src["id"]), user)
        assert got["sync_frequency"] == "never"


class TestSyncSource:
    def test_returns_400_for_a_wiki(self, app, pg_conn):
        """Sync now on a wiki would replace its pages with the remote content."""
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-sync-now-wiki"
        src = _seed_source(
            pg_conn, user, name="wiki", type="crawler", config={"kind": "wiki"},
            remote_data=json.dumps({"url": "https://example.com"}),
        )

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.sync_source.delay",
        ) as mock_delay, app.test_request_context(
            "/api/sync_source", method="POST", json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SyncSource().post()
        assert response.status_code == 400
        mock_delay.assert_not_called()
        # The connection drawer reads ``error``; ``code`` lets the UI word it.
        assert response.json["code"] == "wiki"
        assert response.json["error"] == response.json["message"]

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import SyncSource

        with app.test_request_context(
            "/api/sync_source", method="POST", json={"source_id": "x"}
        ):
            from flask import request
            request.decoded_token = None
            response = SyncSource().post()
        assert response.status_code == 401

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.sources.routes import SyncSource

        with app.test_request_context(
            "/api/sync_source", method="POST", json={}
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = SyncSource().post()
        assert response.status_code == 400

    def test_returns_404_inaccessible_source(self, app, pg_conn):
        # No ownership and no team grant: the source isn't visible → 404
        # (403 is reserved for a visible source the role can't change).
        from docsgpt.api.user.sources.routes import SyncSource

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sync_source",
            method="POST",
            json={"source_id": "00000000-0000-0000-0000-000000000000"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = SyncSource().post()
        assert response.status_code == 404

    def test_returns_400_for_connector_type(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-conn"
        src = _seed_source(
            pg_conn, user, name="connector-src", type="connector_github",
            remote_data=json.dumps({"provider": "github"}),
        )

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sync_source",
            method="POST",
            json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SyncSource().post()
        assert response.status_code == 400
        assert response.json["code"] == "connector_source"
        assert response.json["error"] == response.json["message"]

    def test_returns_400_for_non_syncable(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-nosync"
        src = _seed_source(pg_conn, user, name="nosync", type="file")

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sync_source",
            method="POST",
            json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SyncSource().post()
        assert response.status_code == 400
        assert response.json == {
            "success": False,
            "error": "Source is not syncable",
            "message": "Source is not syncable",
            "code": "not_syncable",
        }

    def test_triggers_sync_task(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-trigger"
        src = _seed_source(
            pg_conn, user, name="remote-src", type="github",
            remote_data=json.dumps({"provider": "github", "url": "x"}),
        )

        fake_task = MagicMock(id="task-123")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.sync_source.delay",
            return_value=fake_task,
        ), app.test_request_context(
            "/api/sync_source",
            method="POST",
            json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SyncSource().post()
        assert response.status_code == 200
        assert response.json["task_id"] == "task-123"

    def test_syncs_with_the_sources_connection(self, app, pg_conn):
        """A source synced from a connection (S3, GitHub) reads with that connection's keys."""
        from sqlalchemy import text

        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-conn-sync"
        cid = str(pg_conn.execute(text(
            "INSERT INTO connector_sessions (user_id, provider, connector_key, auth_kind, status) "
            "VALUES (:u, 'github', 'github', 'api_key', 'connected') RETURNING id"
        ), {"u": user}).scalar())
        src = _seed_source(
            pg_conn, user, name="repo", type="github",
            remote_data=json.dumps({"repo_url": "acme/private"}),
        )
        pg_conn.execute(text("UPDATE sources SET connection_id = CAST(:c AS uuid) WHERE id = :s"),
                        {"c": cid, "s": src["id"]})

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.sync_source.delay",
            return_value=MagicMock(id="task-conn"),
        ) as mock_delay, app.test_request_context(
            "/api/sync_source", method="POST", json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SyncSource().post()

        assert response.status_code == 200
        assert mock_delay.call_args.kwargs["connection_id"] == cid
        assert mock_delay.call_args.kwargs["source_data"] == "acme/private"

    def test_normalizes_dict_remote_data_before_dispatch(self, app, pg_conn):
        """The route hands the sync task the Website config converted from the legacy row."""
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-normalize"
        src = _seed_source(
            pg_conn, user, name="crawl-src", type="crawler",
            remote_data=json.dumps(
                {"url": "https://example.com", "provider": "crawler"}
            ),
        )

        fake_task = MagicMock(id="task-norm")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.sync_source.delay",
            return_value=fake_task,
        ) as mock_delay, app.test_request_context(
            "/api/sync_source",
            method="POST",
            json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SyncSource().post()

        assert response.status_code == 200
        assert mock_delay.call_args.kwargs["source_data"]["entries"] == [{
            "url": "https://example.com", "mode": "site", "max_pages": 10, "path_prefix": "",
            "include_subdomains": False, "discovery": "links", "sitemap_url": None,
        }]
        assert mock_delay.call_args.kwargs["loader"] == "crawler"

    def test_sync_task_raises_returns_400(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SyncSource

        user = "u-fail"
        src = _seed_source(
            pg_conn, user, name="fail-src", type="github",
            remote_data=json.dumps({"provider": "github"}),
        )

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.sync_source.delay",
            side_effect=RuntimeError("boom"),
        ), app.test_request_context(
            "/api/sync_source",
            method="POST",
            json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SyncSource().post()
        assert response.status_code == 400


class TestReingestSource:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import ReingestSource

        with app.test_request_context(
            "/api/sources/reingest", method="POST", json={"source_id": "x"}
        ):
            from flask import request
            request.decoded_token = None
            response = ReingestSource().post()
        assert response.status_code == 401

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.sources.routes import ReingestSource

        with app.test_request_context(
            "/api/sources/reingest", method="POST", json={}
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = ReingestSource().post()
        assert response.status_code == 400

    def test_returns_404_inaccessible_source(self, app, pg_conn):
        # No ownership and no team grant: the source isn't visible → 404
        # (403 is reserved for a visible source the role can't change).
        from docsgpt.api.user.sources.routes import ReingestSource

        with _patch_db(pg_conn), app.test_request_context(
            "/api/sources/reingest",
            method="POST",
            json={"source_id": "00000000-0000-0000-0000-000000000000"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = ReingestSource().post()
        assert response.status_code == 404

    def test_a_failed_lookup_is_400_with_a_code(self, app, pg_conn):
        """Shaped and coded as /api/sync_source's refusal, so the UI words it."""
        from docsgpt.api.user.sources.routes import ReingestSource

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.load_source", side_effect=RuntimeError("db down"),
        ), app.test_request_context(
            "/api/sources/reingest", method="POST", json={"source_id": "x"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = ReingestSource().post()
        assert response.status_code == 400
        assert response.json == {
            "success": False, "error": "Invalid source ID", "message": "Invalid source ID", "code": "invalid_source",
        }

    def test_triggers_reingest_task(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ReingestSource

        user = "u-reingest"
        src = _seed_source(pg_conn, user, name="stalled-src", type="file")

        fake_task = MagicMock(id="reingest-task-1")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reingest_source_task.delay",
            return_value=fake_task,
        ) as mock_delay, app.test_request_context(
            "/api/sources/reingest",
            method="POST",
            json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ReingestSource().post()

        assert response.status_code == 200
        assert response.json["task_id"] == "reingest-task-1"
        assert mock_delay.call_args.kwargs["source_id"] == str(src["id"])
        assert mock_delay.call_args.kwargs["user"] == user
        assert mock_delay.call_args.kwargs["idempotency_key"].startswith(
            f"reingest-source:{user}:{src['id']}:"
        )

    def test_each_reingest_gets_its_own_key_unless_the_client_names_one(self, app, pg_conn):
        """A per-source key would replay the last completed reingest for 24h
        instead of running a new one; a client's Idempotency-Key still
        collapses its own repeats.
        """
        from docsgpt.api.user.sources.routes import ReingestSource

        user = "u-reingest-again"
        src = _seed_source(pg_conn, user, name="again-src", type="file")

        def reingest(headers):
            with _patch_db(pg_conn), patch(
                "docsgpt.api.user.sources.routes.reingest_source_task.delay",
                return_value=MagicMock(id="t"),
            ) as mock_delay, app.test_request_context(
                "/api/sources/reingest", method="POST",
                json={"source_id": str(src["id"])}, headers=headers,
            ):
                from flask import request
                request.decoded_token = {"sub": user}
                assert ReingestSource().post().status_code == 200
            return mock_delay.call_args.kwargs["idempotency_key"]

        assert reingest({}) != reingest({})
        assert reingest({"Idempotency-Key": "k1"}) == reingest({"Idempotency-Key": "k1"})

    def test_team_editor_reingests_as_owner(self, app, pg_conn):
        """A team editor (not the owner) can reingest a shared source; the
        task dispatches AS the real owner so the owner-scoped pipeline and
        the owner-agnostic vector partition stay consistent.
        """
        import uuid

        from docsgpt.api.user.sources.routes import ReingestSource
        from docsgpt.storage.db.repositories.team_members import (
            TeamMembersRepository,
        )
        from docsgpt.storage.db.repositories.team_resource_grants import (
            TeamResourceGrantsRepository,
        )
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner = "alice-reingest"
        editor = "bob-reingest"
        src = _seed_source(pg_conn, owner, name="shared-src", type="file")
        sid = str(src["id"])
        team = TeamsRepository(pg_conn).create(
            "Acme", f"acme-{uuid.uuid4().hex[:8]}", owner
        )
        TeamMembersRepository(pg_conn).add_member(
            team["id"], editor, role="team_member"
        )
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", sid, owner_id=owner, granted_by=owner,
            access_level="editor",
        )

        fake_task = MagicMock(id="reingest-task-editor")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reingest_source_task.delay",
            return_value=fake_task,
        ) as mock_delay, app.test_request_context(
            "/api/sources/reingest",
            method="POST",
            json={"source_id": sid},
        ):
            from flask import request
            request.decoded_token = {"sub": editor}
            response = ReingestSource().post()

        assert response.status_code == 200
        assert mock_delay.call_args.kwargs["source_id"] == sid
        # Dispatched AS the owner, not the editor caller.
        assert mock_delay.call_args.kwargs["user"] == owner
        assert mock_delay.call_args.kwargs["idempotency_key"].startswith(
            f"reingest-source:{owner}:{sid}:"
        )

    def test_clears_stalled_ingest_progress_row(self, app, pg_conn):
        """Reingest drops the stale chunk-progress row so the sources
        list stops deriving a 'failed' ingest status for the source.
        """
        from docsgpt.api.user.sources.routes import ReingestSource

        user = "u-reingest-clear"
        src = _seed_source(pg_conn, user, name="stalled-doc", type="file")
        pg_conn.execute(
            text(
                """
                INSERT INTO ingest_chunk_progress (
                    source_id, total_chunks, embedded_chunks, last_index,
                    status
                )
                VALUES (CAST(:sid AS uuid), 100, 9, 8, 'stalled')
                """
            ),
            {"sid": str(src["id"])},
        )

        fake_task = MagicMock(id="reingest-task-2")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reingest_source_task.delay",
            return_value=fake_task,
        ), app.test_request_context(
            "/api/sources/reingest",
            method="POST",
            json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ReingestSource().post()

        assert response.status_code == 200
        remaining = pg_conn.execute(
            text(
                "SELECT count(*) FROM ingest_chunk_progress "
                "WHERE source_id = CAST(:sid AS uuid)"
            ),
            {"sid": str(src["id"])},
        ).scalar()
        assert remaining == 0

    def test_reingest_task_raises_returns_400(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import ReingestSource

        user = "u-reingest-fail"
        src = _seed_source(pg_conn, user, name="fail-src", type="file")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.reingest_source_task.delay",
            side_effect=RuntimeError("boom"),
        ), app.test_request_context(
            "/api/sources/reingest",
            method="POST",
            json={"source_id": str(src["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = ReingestSource().post()
        assert response.status_code == 400


def _reingest(app, pg_conn, user, source_id, headers=None, mocks=None, body=None, **patches):
    """POST /api/sources/reingest with the sync and reingest tasks stubbed; returns (response, mocks).

    ``mocks["sync"]``, ``mocks["connector"]`` and ``mocks["reingest"]`` are
    called with each queued task's kwargs; ``mocks["task_ids"]`` lists the
    task id each was queued under through ``apply_async`` (``None`` when the
    route didn't pick one; a reingest queued with ``delay`` adds none). Pass ``mocks`` back in to
    send a second request against the same stubs.
    """
    from docsgpt.api.user.sources.routes import ReingestSource

    if mocks is None:
        mocks = {
            "reingest": MagicMock(return_value=MagicMock(id="reingest-task")),
            "sync": MagicMock(return_value=MagicMock(id="sync-task")),
            "connector": MagicMock(return_value=MagicMock(id="connector-task")),
            "task_ids": [],
        }

    def _apply_async(name):
        def queue(kwargs=None, task_id=None, **_options):
            mocks["task_ids"].append(task_id)
            result = mocks[name](**(kwargs or {}))
            return MagicMock(id=task_id) if task_id else result

        return queue

    @contextmanager
    def _yield():
        yield pg_conn

    with _patch_db(pg_conn), patch("docsgpt.api.user.sources.upload.db_session", _yield), patch(
        "docsgpt.api.user.sources.upload.db_readonly", _yield,
    ), patch(
        "docsgpt.api.user.sources.routes.reingest_source_task.delay", mocks["reingest"],
    ), patch(
        "docsgpt.api.user.sources.routes.reingest_source_task.apply_async", side_effect=_apply_async("reingest"),
    ), patch(
        "docsgpt.api.user.sources.routes.sync_source.apply_async", side_effect=_apply_async("sync"),
    ), patch(
        "docsgpt.api.user.sources.routes.ingest_connector_task.apply_async", side_effect=_apply_async("connector"),
    ), patch(
        "docsgpt.connectors.service.owner_sync_connection", patches.get("connection", MagicMock(return_value=None)),
    ), app.test_request_context(
        "/api/sources/reingest", method="POST", json={"source_id": source_id, **(body or {})}, headers=headers or {},
    ):
        from flask import request
        request.decoded_token = {"sub": user}
        response = ReingestSource().post()
    return response, mocks


def _connection(pg_conn, user, provider="google_drive", source=None):
    """A connector session row for ``user``, linked to ``source`` when given; its id."""
    from sqlalchemy import text

    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    connection = str(ConnectorSessionsRepository(pg_conn).upsert(user, provider, status="authorized")["id"])
    if source is not None:
        pg_conn.execute(
            text("UPDATE sources SET connection_id = CAST(:c AS uuid) WHERE id = CAST(:s AS uuid)"),
            {"c": connection, "s": str(source["id"])},
        )
    return connection


class _ManualStore:
    """A store holding fetched chunks and chunks added by hand (D23)."""

    def __init__(self, chunks):
        self.chunks = {c["doc_id"]: c for c in chunks}

    def get_chunks(self):
        return list(self.chunks.values())

    def delete_chunk(self, chunk_id):
        return self.chunks.pop(chunk_id, None) is not None

    def delete_chunks(self, chunk_ids):
        return sum(1 for chunk_id in chunk_ids if self.delete_chunk(chunk_id))


def _manual(cid, path="a.md"):
    return {"doc_id": cid, "text": f"hand {cid}", "metadata": {"source": path, "chunk_origin": "manual"}}


class TestReingestRemovesHandAddedChunks:
    """D23: "Also remove chunks added by hand" on the re-ingest dialog; off by default."""

    def _run(self, app, pg_conn, user, src, store, **kwargs):
        with patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store), patch(
            "docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn),
        ):
            return _reingest(app, pg_conn, user, str(src["id"]), **kwargs)

    def test_by_default_the_hand_added_chunks_stay(self, app, pg_conn):
        user = "u-reingest-keep"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        store = _ManualStore([_manual("m1"), {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])

        response, mocks = self._run(app, pg_conn, user, src, store)

        assert response.status_code == 200 and set(store.chunks) == {"m1", "f1"}
        mocks["reingest"].assert_called_once()

    def test_asked_to_it_removes_them_before_queueing_the_reingest(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-reingest-drop"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _ManualStore([
            _manual("m1"), _manual("m2", "gone.md"),
            {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}},
        ])

        response, mocks = self._run(app, pg_conn, user, src, store, body={"remove_manual": True})

        assert response.status_code == 200
        assert response.json["manual_chunks_removed"] == 2
        assert set(store.chunks) == {"f1"}
        mocks["reingest"].assert_called_once()
        assert "manual_chunks" not in (SourcesRepository(pg_conn).get(str(src["id"]), user)["metadata"] or {})

    @pytest.mark.parametrize("short", [False, True])
    def test_a_reingest_that_fails_to_queue_still_reports_the_chunks_it_removed(self, app, pg_conn, short):
        """The removal the caller asked for is done before the queueing fails; the answer says so, not just failure."""
        user = f"u-reingest-drop-unqueued-{short}"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        store = _ManualStore([_manual("m1"), _manual("m2", "gone.md"),
                              {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])
        if short:
            store.delete_chunks = lambda ids: int(store.delete_chunk("m1"))
        mocks = {
            "reingest": MagicMock(side_effect=RuntimeError("broker down")),
            "sync": MagicMock(), "connector": MagicMock(), "task_ids": [],
        }

        response, _ = self._run(app, pg_conn, user, src, store, body={"remove_manual": True}, mocks=mocks)

        assert response.status_code == 400 and response.json["success"] is False
        if short:
            # Nothing was queued: the error neither says it was nor that it wasn't.
            assert response.json["manual_chunks_removed"] == 1
            assert response.json["manual_chunks_error"].startswith("1 chunk added by hand could not be removed")
            assert "queued" not in response.json["manual_chunks_error"]
            assert set(store.chunks) == {"m2", "f1"}
        else:
            assert response.json["manual_chunks_removed"] == 2
            assert "manual_chunks_error" not in response.json
            assert set(store.chunks) == {"f1"}

    def test_an_index_that_cannot_be_opened_is_still_reingested_and_the_answer_says_the_chunks_stay(
        self, app, pg_conn,
    ):
        """An index that can't be read is a reason to re-ingest: the removal failing doesn't stop it."""
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-reingest-drop-unopened"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", [{"source": "a.md"}])

        with patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", side_effect=FileNotFoundError("index.faiss"),
        ), patch("docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn)):
            response, mocks = _reingest(app, pg_conn, user, str(src["id"]), body={"remove_manual": True})

        assert response.status_code == 200 and response.json["success"] is True
        mocks["reingest"].assert_called_once()
        assert "manual_chunks_removed" not in response.json
        assert "keeps" in response.json["manual_chunks_error"]
        assert "queued" not in response.json["manual_chunks_error"]
        assert SourcesRepository(pg_conn).get(str(src["id"]), user)["metadata"]["manual_chunks"] == [
            {"source": "a.md"},
        ]

    def test_a_removal_that_falls_short_is_reported_with_what_it_removed(self, app, pg_conn):
        """A store that deletes fewer than asked: the reingest is queued, and the answer says some stay."""
        user = "u-reingest-drop-short"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        store = _ManualStore([_manual("m1"), _manual("m2", "gone.md")])
        store.delete_chunks = lambda ids: int(store.delete_chunk("m1"))

        response, mocks = self._run(app, pg_conn, user, src, store, body={"remove_manual": True})

        assert response.status_code == 200 and response.json["success"] is True
        assert response.json["manual_chunks_removed"] == 1
        assert response.json["manual_chunks_error"].startswith("1 chunk added by hand could not be removed")
        assert set(store.chunks) == {"m2"}
        mocks["reingest"].assert_called_once()

    def test_a_repeat_with_the_same_key_removes_nothing_again(self, app, pg_conn):
        """The first request's reingest holds its key: a repeat answers with its task and keeps chunks added since."""
        from docsgpt.api.user.sources.upload import reingest_idempotency_key
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

        user = "u-reingest-drop-repeat"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        store = _ManualStore([_manual("m1"), {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])
        headers = {"Idempotency-Key": "drop-once"}
        body = {"remove_manual": True}

        first, mocks = self._run(app, pg_conn, user, src, store, body=body, headers=headers)
        # What the worker writes when it takes the queued task: the id the route claimed and queued it under.
        key = reingest_idempotency_key(user, str(src["id"]), "drop-once")
        assert IdempotencyRepository(pg_conn).get_task(key)["task_id"] == first.json["task_id"]
        store.chunks["m2"] = _manual("m2")
        repeat, _ = self._run(app, pg_conn, user, src, store, body=body, headers=headers, mocks=mocks)

        assert first.json["manual_chunks_removed"] == 1
        assert mocks["task_ids"] == [first.json["task_id"]]
        assert (repeat.status_code, repeat.json["task_id"]) == (200, first.json["task_id"])
        assert "manual_chunks_removed" not in repeat.json
        assert set(store.chunks) == {"f1", "m2"}
        mocks["reingest"].assert_called_once()

    def test_a_repeat_before_a_worker_takes_the_task_removes_nothing_again(self, app, pg_conn):
        """The route claims the key before it queues: a repeat in between finds it, not only once a worker runs."""
        user = "u-reingest-drop-early-repeat"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        store = _ManualStore([_manual("m1"), {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])
        headers = {"Idempotency-Key": "drop-early"}
        body = {"remove_manual": True}

        first, mocks = self._run(app, pg_conn, user, src, store, body=body, headers=headers)
        store.chunks["m2"] = _manual("m2")  # added after the first request, before any worker ran
        repeat, _ = self._run(app, pg_conn, user, src, store, body=body, headers=headers, mocks=mocks)

        assert first.json["manual_chunks_removed"] == 1
        assert (repeat.status_code, repeat.json) == (200, {"success": True, "task_id": first.json["task_id"]})
        assert set(store.chunks) == {"f1", "m2"}
        mocks["reingest"].assert_called_once()

    def test_a_reingest_that_fails_to_queue_frees_its_key_for_a_retry(self, app, pg_conn):
        user = "u-reingest-drop-key-retry"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        store = _ManualStore([_manual("m1")])
        headers = {"Idempotency-Key": "drop-key-retry"}
        mocks = {
            "reingest": MagicMock(side_effect=[RuntimeError("broker down"), MagicMock(id="reingest-task")]),
            "sync": MagicMock(), "connector": MagicMock(), "task_ids": [],
        }

        failed, _ = self._run(app, pg_conn, user, src, store, body={"remove_manual": True}, headers=headers,
                              mocks=mocks)
        retried, _ = self._run(app, pg_conn, user, src, store, body={"remove_manual": True}, headers=headers,
                               mocks=mocks)

        assert (failed.status_code, failed.json["manual_chunks_removed"]) == (400, 1)
        assert (retried.status_code, retried.json["manual_chunks_removed"]) == (200, 0)
        assert retried.json["task_id"] == mocks["task_ids"][1]
        assert mocks["reingest"].call_count == 2

    def test_a_repeat_of_a_reingest_that_failed_runs_again(self, app, pg_conn):
        from docsgpt.api.user.sources.upload import reingest_idempotency_key
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

        user = "u-reingest-drop-retry"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        store = _ManualStore([_manual("m1")])
        key = reingest_idempotency_key(user, str(src["id"]), "drop-retry")
        dedup = IdempotencyRepository(pg_conn)
        dedup.claim_task(key, "reingest_source_task", "failed-task")
        dedup.finalize_task(key, result_json=None, status="failed")

        response, mocks = self._run(
            app, pg_conn, user, src, store, body={"remove_manual": True}, headers={"Idempotency-Key": "drop-retry"},
        )

        assert (response.status_code, response.json["manual_chunks_removed"]) == (200, 1)
        mocks["reingest"].assert_called_once()

    def test_a_busy_source_is_refused_and_nothing_queued(self, app, pg_conn):
        from docsgpt.vectorstore.index_lock import SourceBusy

        user = "u-reingest-busy"
        src = _seed_source(pg_conn, user, file_path="inputs/x")
        store = _ManualStore([_manual("m1")])

        @contextmanager
        def _busy(source_id, **kwargs):
            raise SourceBusy(source_id)
            yield

        with patch("docsgpt.api.user.sources.routes.edit_lock", _busy):
            response, mocks = self._run(app, pg_conn, user, src, store, body={"remove_manual": True})

        assert response.status_code == 409 and response.json["code"] == "source_busy"
        assert set(store.chunks) == {"m1"}
        mocks["reingest"].assert_not_called()

    def test_a_repeat_while_a_busy_source_refuses_the_first_holds_no_task_id(self, app, pg_conn):
        """The key is claimed once the chunks are gone: a repeat is never handed a task that is then not queued."""
        from docsgpt.api.user.sources.upload import reingest_idempotency_key
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository
        from docsgpt.vectorstore.index_lock import SourceBusy

        user = "u-rebuild-drop-busy"
        src = _seed_source(pg_conn, user, name="Docs", type="url", remote_data="https://docs.x.io/a")
        headers = {"Idempotency-Key": "drop-busy"}
        body = {"remove_manual": True}
        mocks = {
            "reingest": MagicMock(), "sync": MagicMock(return_value=MagicMock(id="sync-task")),
            "connector": MagicMock(), "task_ids": [],
        }
        replies = []

        @contextmanager
        def _busy(source_id, **_kwargs):
            if not replies:
                # The client's repeat arrives while the first request waits on the source's lock.
                replies.append(None)
                replies.append(_reingest(app, pg_conn, user, str(src["id"]), headers=headers, body=body,
                                         mocks=mocks)[0])
            raise SourceBusy(source_id)
            yield

        with patch("docsgpt.api.user.sources.routes.edit_lock", _busy):
            first, _ = _reingest(app, pg_conn, user, str(src["id"]), headers=headers, body=body, mocks=mocks)

        assert first.status_code == 409 and replies[1].status_code == 409
        assert mocks["sync"].call_count == 0
        assert IdempotencyRepository(pg_conn).get_task(reingest_idempotency_key(user, str(src["id"]), "drop-busy")) \
            is None

    @staticmethod
    def _repeat_waits_on_the_lock(repeat, on_release):
        """A stand-in for the source's edit lock that ``repeat`` waits on while the first request holds it.

        Once the first request takes the lock, ``repeat`` starts on a thread,
        and the first request goes on only when the repeat waits on the lock:
        the repeat looked the key up before the first request claimed it. When
        the first request lets go, ``on_release`` runs, the repeat takes the
        lock, and the first request waits for the repeat to finish, so the two
        never use the database at once.
        """
        gate = threading.Lock()
        waiting = threading.Event()
        state = {}

        @contextmanager
        def lock(source_id, **_kwargs):
            if "thread" in state:
                waiting.set()
                with gate:
                    yield
                return
            state["thread"] = threading.Thread(target=repeat, daemon=True)
            gate.acquire()
            state["thread"].start()
            # The gate is let go and the repeat waited for even when this fails, so the repeat's patches never
            # outlive the test's.
            try:
                assert waiting.wait(5), "the repeat never waited on the lock"
                yield
            finally:
                on_release()
                gate.release()
                state["thread"].join(5)
            assert not state["thread"].is_alive(), "the repeat never finished"

        return lock

    @staticmethod
    def _site_or_files(pg_conn, user, kind):
        if kind == "files":
            return _seed_source(pg_conn, user, file_path="inputs/x")
        return _seed_source(pg_conn, user, name="Docs", type="website",
                            remote_data={"entries": [{"url": "https://docs.x.io/a", "mode": "page"}]})

    @pytest.mark.parametrize("kind", ["files", "website"])
    def test_a_repeat_waiting_on_the_lock_finds_the_first_requests_claim_and_removes_nothing(
        self, app, pg_conn, kind,
    ):
        """The key is looked up, the chunks removed and the key claimed under one hold of the source's lock.

        A repeat that found no claim before the lock, and waited on it while
        the first request removed the chunks, takes it once the key is
        claimed: a chunk added by hand in between stays, and one task is queued.
        """
        user = f"u-reingest-drop-interleave-{kind}"
        src = self._site_or_files(pg_conn, user, kind)
        store = _ManualStore([_manual("m1"), {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])
        headers = {"Idempotency-Key": "drop-interleave"}
        body = {"remove_manual": True}
        mocks = {
            "reingest": MagicMock(), "sync": MagicMock(), "connector": MagicMock(), "task_ids": [],
        }
        replies = []

        def _repeat():
            replies.append(self._run(app, pg_conn, user, src, store, body=body, headers=headers, mocks=mocks)[0])

        def _add_by_hand():
            store.chunks["m2"] = _manual("m2")  # added by hand once the first request lets go of the lock

        lock = self._repeat_waits_on_the_lock(_repeat, _add_by_hand)
        with patch("docsgpt.api.user.sources.routes.edit_lock", lock), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", lock,
        ):
            first, _ = self._run(app, pg_conn, user, src, store, body=body, headers=headers, mocks=mocks)

        repeat = replies[0]
        assert set(store.chunks) == {"f1", "m2"}
        assert (first.status_code, first.json["manual_chunks_removed"]) == (200, 1)
        assert (repeat.status_code, repeat.json) == (200, {"success": True, "task_id": first.json["task_id"]})
        assert mocks["task_ids"] == [first.json["task_id"]]

    def test_a_same_key_rebuild_that_removes_nothing_claims_while_the_removal_holds_the_lock(self, app, pg_conn):
        """A request that removes nothing claims the key without the lock; one that removes then answers with its task.

        The second request comes in after the first looked the key up under
        the lock and before it claimed it. The chunks the first was asked to
        remove are gone, the first answers with the second's task and how
        many it removed, and one rebuild is queued.
        """
        user = "u-rebuild-same-key-unlocked"
        src = self._site_or_files(pg_conn, user, "website")
        store = _ManualStore([_manual("m1"), {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])
        headers = {"Idempotency-Key": "rebuild-same-key"}
        mocks = {"reingest": MagicMock(), "sync": MagicMock(), "connector": MagicMock(), "task_ids": []}
        replies = []
        delete_chunks = store.delete_chunks

        def _delete_then_the_plain_request_arrives(chunk_ids):
            removed = delete_chunks(chunk_ids)
            replies.append(self._run(app, pg_conn, user, src, store, headers=headers, mocks=mocks)[0])
            return removed

        store.delete_chunks = _delete_then_the_plain_request_arrives
        first, _ = self._run(app, pg_conn, user, src, store, body={"remove_manual": True}, headers=headers,
                             mocks=mocks)

        (plain,) = replies
        assert (plain.status_code, plain.json["success"]) == (200, True)
        assert (first.status_code, first.json) == (
            200, {"success": True, "task_id": plain.json["task_id"], "manual_chunks_removed": 1},
        )
        assert set(store.chunks) == {"f1"}
        assert mocks["task_ids"] == [plain.json["task_id"]]
        assert not mocks["reingest"].called

    @pytest.mark.parametrize("kind", ["files", "website"])
    def test_a_repeat_while_the_reingest_holds_the_source_answers_with_its_task(self, app, pg_conn, kind):
        """The worker holds the source's lock for its whole run: a repeat sent meanwhile is not refused as busy."""
        from docsgpt.vectorstore.index_lock import SourceBusy

        user = f"u-reingest-drop-repeat-running-{kind}"
        src = self._site_or_files(pg_conn, user, kind)
        store = _ManualStore([_manual("m1"), {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])
        headers = {"Idempotency-Key": "drop-running"}
        body = {"remove_manual": True}

        first, mocks = self._run(app, pg_conn, user, src, store, body=body, headers=headers)
        store.chunks["m2"] = _manual("m2")

        @contextmanager
        def _held_by_the_run(source_id, **_kwargs):
            raise SourceBusy(source_id)
            yield

        with patch("docsgpt.api.user.sources.routes.edit_lock", _held_by_the_run), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", _held_by_the_run,
        ):
            repeat, _ = self._run(app, pg_conn, user, src, store, body=body, headers=headers, mocks=mocks)

        assert (first.status_code, first.json["manual_chunks_removed"]) == (200, 1)
        assert (repeat.status_code, repeat.json) == (200, {"success": True, "task_id": first.json["task_id"]})
        assert set(store.chunks) == {"f1", "m2"}
        assert mocks["task_ids"] == [first.json["task_id"]]

    @pytest.mark.parametrize("kind", ["files", "website"])
    def test_a_repeat_whose_key_cannot_be_read_removes_nothing_and_can_be_retried(self, app, pg_conn, kind):
        """A failed key lookup is not a key no task holds: the chunks added since the first request stay."""
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

        user = f"u-reingest-drop-unread-repeat-{kind}"
        src = self._site_or_files(pg_conn, user, kind)
        store = _ManualStore([_manual("m1"), {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])
        headers = {"Idempotency-Key": "drop-unread"}
        body = {"remove_manual": True}

        first, mocks = self._run(app, pg_conn, user, src, store, body=body, headers=headers)
        store.chunks["m2"] = _manual("m2")
        with patch.object(IdempotencyRepository, "get_task", side_effect=RuntimeError("connection reset")):
            repeat, _ = self._run(app, pg_conn, user, src, store, body=body, headers=headers, mocks=mocks)
        retried, _ = self._run(app, pg_conn, user, src, store, body=body, headers=headers, mocks=mocks)

        assert (repeat.status_code, repeat.json["code"]) == (503, "idempotency_unavailable")
        assert "manual_chunks_removed" not in repeat.json
        assert set(store.chunks) == {"f1", "m2"}
        assert (retried.status_code, retried.json) == (200, {"success": True, "task_id": first.json["task_id"]})
        assert mocks["task_ids"] == [first.json["task_id"]]

    @pytest.mark.parametrize("kind", ["files", "website"])
    def test_a_key_that_cannot_be_read_under_the_lock_removes_nothing_and_queues_nothing(self, app, pg_conn, kind):
        from docsgpt.api.user.sources.upload import reingest_idempotency_key
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

        user = f"u-reingest-drop-unread-locked-{kind}"
        src = self._site_or_files(pg_conn, user, kind)
        store = _ManualStore([_manual("m1")])
        held = []
        read = IdempotencyRepository.get_task

        @contextmanager
        def _lock(source_id, **_kwargs):
            held.append(source_id)
            try:
                yield
            finally:
                held.pop()

        def _get_task(repo, key):
            if held:
                raise RuntimeError("connection reset")
            return read(repo, key)

        with patch("docsgpt.api.user.sources.routes.edit_lock", _lock), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", _lock,
        ), patch.object(IdempotencyRepository, "get_task", _get_task):
            response, mocks = self._run(app, pg_conn, user, src, store, body={"remove_manual": True},
                                        headers={"Idempotency-Key": "drop-unread-locked"})

        assert (response.status_code, response.json["code"]) == (503, "idempotency_unavailable")
        assert set(store.chunks) == {"m1"}
        assert mocks["task_ids"] == [] and not mocks["reingest"].called and not mocks["sync"].called
        assert IdempotencyRepository(pg_conn).get_task(
            reingest_idempotency_key(user, str(src["id"]), "drop-unread-locked"),
        ) is None

    @pytest.mark.parametrize("short", [False, True])
    @pytest.mark.parametrize("kind", ["files", "website"])
    def test_a_key_that_cannot_be_claimed_once_the_chunks_are_gone_says_so_and_queues_nothing(
        self, app, pg_conn, kind, short,
    ):
        """The claim fails after the removal: the 503 reports the chunks removed, nothing is queued."""
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository

        user = f"u-reingest-drop-unclaimed-{kind}-{short}"
        src = self._site_or_files(pg_conn, user, kind)
        store = _ManualStore([_manual("m1"), _manual("m2"), {"doc_id": "f1", "text": "fetched",
                                                             "metadata": {"source": "a.md"}}])
        if short:
            store.delete_chunks = lambda ids: int(store.delete_chunk("m1"))
        entered, held = [], []

        @contextmanager
        def _lock(source_id, **_kwargs):
            entered.append(source_id)
            held.append(source_id)
            try:
                yield
            finally:
                held.pop()

        with patch("docsgpt.api.user.sources.routes.edit_lock", _lock), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", _lock,
        ), patch.object(IdempotencyRepository, "claim_task", side_effect=RuntimeError("connection reset")):
            response, mocks = self._run(app, pg_conn, user, src, store, body={"remove_manual": True},
                                        headers={"Idempotency-Key": "drop-unclaimed"})

        assert (response.status_code, response.json["code"]) == (503, "idempotency_unavailable")
        if short:
            # Nothing was queued: the error neither says it was nor that it wasn't.
            assert response.json["manual_chunks_removed"] == 1
            assert response.json["manual_chunks_error"].startswith("1 chunk added by hand could not be removed")
            assert "queued" not in response.json["manual_chunks_error"]
            assert set(store.chunks) == {"m2", "f1"}
        else:
            assert response.json["manual_chunks_removed"] == 2
            assert "manual_chunks_error" not in response.json
            assert set(store.chunks) == {"f1"}
        assert mocks["task_ids"] == [] and not mocks["reingest"].called and not mocks["sync"].called
        assert entered == [str(src["id"])] and held == []

    @pytest.mark.parametrize("kind", ["files", "website"])
    def test_a_busy_source_leaves_the_key_unclaimed_and_the_chunks_in_place(self, app, pg_conn, kind):
        from docsgpt.api.user.sources.upload import reingest_idempotency_key
        from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository
        from docsgpt.vectorstore.index_lock import SourceBusy

        user = f"u-reingest-drop-busy-key-{kind}"
        src = self._site_or_files(pg_conn, user, kind)
        store = _ManualStore([_manual("m1")])

        @contextmanager
        def _busy(source_id, **kwargs):
            raise SourceBusy(source_id)
            yield

        with patch("docsgpt.api.user.sources.routes.edit_lock", _busy), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", _busy,
        ):
            response, mocks = self._run(app, pg_conn, user, src, store, body={"remove_manual": True},
                                        headers={"Idempotency-Key": "drop-busy-key"})

        assert response.status_code == 409 and response.json["code"] == "source_busy"
        assert set(store.chunks) == {"m1"}
        assert mocks["task_ids"] == [] and not mocks["reingest"].called and not mocks["sync"].called
        assert IdempotencyRepository(pg_conn).get_task(
            reingest_idempotency_key(user, str(src["id"]), "drop-busy-key"),
        ) is None

    def test_a_website_rebuilds_repeat_after_it_was_queued_removes_nothing_again(self, app, pg_conn):
        user = "u-rebuild-drop-repeat"
        src = self._site_or_files(pg_conn, user, "website")
        store = _ManualStore([_manual("m1"), {"doc_id": "f1", "text": "fetched", "metadata": {"source": "a.md"}}])
        headers = {"Idempotency-Key": "rebuild-drop-once"}
        body = {"remove_manual": True}

        first, mocks = self._run(app, pg_conn, user, src, store, body=body, headers=headers)
        store.chunks["m2"] = _manual("m2")
        repeat, _ = self._run(app, pg_conn, user, src, store, body=body, headers=headers, mocks=mocks)

        assert (first.status_code, first.json["manual_chunks_removed"]) == (200, 1)
        assert (repeat.status_code, repeat.json) == (200, {"success": True, "task_id": first.json["task_id"]})
        assert set(store.chunks) == {"f1", "m2"}
        assert mocks["task_ids"] == [first.json["task_id"]]


class TestReingestARemoteSource:
    """A source with no stored files (Website, crawler, connector) is rebuilt by a sync of its stored config.

    The UI waits on the returned ``task_id``; the sync's events carry that id.
    """

    @pytest.mark.parametrize("type_, remote_data", [
        ("website", {"entries": [{"url": "https://docs.x.io/a", "mode": "page"}]}),
        ("crawler", {"urls": ["https://docs.x.io/"]}),
        ("url", "https://docs.x.io/a"),
    ])
    def test_queues_a_sync(self, app, pg_conn, type_, remote_data):
        user = "u-reingest-site"
        src = _seed_source(pg_conn, user, name="Docs", type=type_, remote_data=remote_data, sync_frequency="weekly")

        response, mocks = _reingest(app, pg_conn, user, str(src["id"]))

        assert response.status_code == 200
        assert response.json == {"success": True, "task_id": "sync-task"}
        mocks["reingest"].assert_not_called()
        kwargs = mocks["sync"].call_args.kwargs
        assert kwargs["doc_id"] == str(src["id"]) and kwargs["user"] == user and kwargs["loader"] == type_
        assert kwargs["source_data"]

    def test_a_rebuild_keeps_an_unfinished_checkpoint_to_resume(self, app, pg_conn):
        """The rebuild resumes a stalled embed when its content chunks the same way."""
        from sqlalchemy import text

        user = "u-reingest-resume"
        src = _seed_source(pg_conn, user, name="Docs", type="crawler", remote_data={"urls": ["https://docs.x.io/"]})
        pg_conn.execute(
            text(
                "INSERT INTO ingest_chunk_progress (source_id, total_chunks, embedded_chunks, last_index, status) "
                "VALUES (CAST(:sid AS uuid), 100, 9, 8, 'stalled')"
            ),
            {"sid": str(src["id"])},
        )

        response, _ = _reingest(app, pg_conn, user, str(src["id"]))

        assert response.status_code == 200
        row = pg_conn.execute(
            text("SELECT status, embedded_chunks FROM ingest_chunk_progress WHERE source_id = CAST(:sid AS uuid)"),
            {"sid": str(src["id"])},
        ).fetchone()
        assert (row.status, row.embedded_chunks) == ("active", 9)

    def test_a_connector_source_queues_a_connector_sync(self, app, pg_conn):
        user = "u-reingest-drive"
        src = _seed_source(
            pg_conn, user, name="Drive", type="connector:file", sync_frequency="daily",
            remote_data={"provider": "google_drive", "file_ids": ["f1"], "folder_ids": ["d1"], "recursive": False},
        )
        linked = _connection(pg_conn, user, source=src)
        connection = MagicMock(return_value={"id": "conn-1"})

        response, mocks = _reingest(app, pg_conn, user, str(src["id"]), connection=connection)

        assert response.status_code == 200
        assert response.json == {"success": True, "task_id": "connector-task"}
        mocks["reingest"].assert_not_called()
        kwargs = mocks["connector"].call_args.kwargs
        assert kwargs["operation_mode"] == "sync" and kwargs["doc_id"] == str(src["id"])
        assert kwargs["user"] == user and kwargs["connection_id"] == "conn-1"
        assert kwargs["source_type"] == "google_drive"
        assert kwargs["file_ids"] == ["f1"] and kwargs["folder_ids"] == ["d1"] and kwargs["recursive"] is False
        assert connection.call_args.args[1:4] == (user, "google_drive", linked)
        assert kwargs["actor_id"] == user

    def test_a_team_editors_connector_reingest_runs_as_the_owner_and_reaches_the_editor(self, app, pg_conn):
        import uuid

        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner, editor = "alice-reingest-drive", "bob-reingest-drive"
        src = _seed_source(
            pg_conn, owner, name="Drive", type="connector:file", remote_data={"provider": "google_drive"},
        )
        linked = _connection(pg_conn, owner, source=src)
        team = TeamsRepository(pg_conn).create("Acme", f"acme-{uuid.uuid4().hex[:8]}", owner)
        TeamMembersRepository(pg_conn).add_member(team["id"], editor, role="team_member")
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", str(src["id"]), owner_id=owner, granted_by=owner, access_level="editor",
        )

        response, mocks = _reingest(
            app, pg_conn, editor, str(src["id"]), connection=MagicMock(return_value={"id": linked}),
        )

        assert response.status_code == 200, response.json
        kwargs = mocks["connector"].call_args.kwargs
        assert kwargs["user"] == owner and kwargs["connection_id"] == linked
        assert kwargs["actor_id"] == editor

    def test_a_connector_source_without_a_usable_connection_is_refused(self, app, pg_conn):
        user = "u-reingest-drive-off"
        src = _seed_source(
            pg_conn, user, name="Drive", type="connector:file", remote_data={"provider": "google_drive"},
        )
        _connection(pg_conn, user, source=src)

        response, mocks = _reingest(app, pg_conn, user, str(src["id"]))

        assert response.status_code == 409
        assert response.json["success"] is False and response.json["code"] == "reconnect_needed"
        mocks["connector"].assert_not_called()
        mocks["reingest"].assert_not_called()

    def test_a_connector_source_whose_connection_was_removed_is_refused(self, app, pg_conn):
        """As its Sync now: another of the owner's accounts must not read the selection and re-link it."""
        user = "u-reingest-drive-gone"
        _connection(pg_conn, user)  # another account for the provider
        src = _seed_source(
            pg_conn, user, name="Drive", type="connector:file", remote_data={"provider": "google_drive"},
        )
        connection = MagicMock(return_value={"id": "conn-other"})

        response, mocks = _reingest(app, pg_conn, user, str(src["id"]), connection=connection)

        assert response.status_code == 409
        assert response.json["code"] == "connection_missing"
        assert response.json["error"] == (
            "This source's account connection was removed; connect the account again to sync it."
        )
        connection.assert_not_called()
        mocks["connector"].assert_not_called()
        mocks["reingest"].assert_not_called()

    def test_a_wiki_is_refused(self, app, pg_conn):
        user = "u-reingest-wiki"
        src = _seed_source(
            pg_conn, user, name="Docs", type="website", config={"kind": "wiki"},
            remote_data={"entries": [{"url": "https://docs.x.io/a", "mode": "page"}]},
        )

        response, mocks = _reingest(app, pg_conn, user, str(src["id"]))

        assert response.status_code == 400 and response.json["code"] == "wiki"
        mocks["sync"].assert_not_called()
        mocks["reingest"].assert_not_called()

    def test_a_wiki_with_stored_files_is_refused(self, app, pg_conn):
        """A wiki converted from an upload keeps its files; re-reading them would replace the wiki's pages."""
        user = "u-reingest-upload-wiki"
        src = _seed_source(
            pg_conn, user, name="Notes", type="local", config={"kind": "wiki"}, file_path=f"inputs/{user}/notes",
        )

        response, mocks = _reingest(app, pg_conn, user, str(src["id"]))

        assert response.status_code == 400 and response.json["code"] == "wiki"
        mocks["reingest"].assert_not_called()
        mocks["sync"].assert_not_called()

    def test_a_source_with_stored_files_still_reingests(self, app, pg_conn):
        user = "u-reingest-local"
        src = _seed_source(pg_conn, user, name="Files", type="local", file_path=f"inputs/{user}/files")

        response, mocks = _reingest(app, pg_conn, user, str(src["id"]))

        assert response.json == {"success": True, "task_id": "reingest-task"}
        mocks["sync"].assert_not_called()


class TestReingestARemoteSourceWithAnIdempotencyKey:
    """A rebuild honours the Idempotency-Key header as a reingest does: one key, one sync."""

    def _website(self, pg_conn, user):
        return _seed_source(
            pg_conn, user, name="Docs", type="website",
            remote_data={"entries": [{"url": "https://docs.x.io/a", "mode": "page"}]},
        )

    def test_a_repeated_key_queues_one_sync_and_answers_its_task(self, app, pg_conn):
        user = "u-rebuild-key"
        src = self._website(pg_conn, user)
        headers = {"Idempotency-Key": "retry-1"}

        first, mocks = _reingest(app, pg_conn, user, str(src["id"]), headers=headers)
        second, mocks = _reingest(app, pg_conn, user, str(src["id"]), headers=headers, mocks=mocks)

        assert first.status_code == 200 and second.status_code == 200, (first.json, second.json)
        assert mocks["sync"].call_count == 1
        assert first.json["task_id"] == mocks["task_ids"][0]
        assert second.json == {"success": True, "task_id": first.json["task_id"]}

    def test_another_key_or_none_queues_another_sync(self, app, pg_conn):
        user = "u-rebuild-keys"
        src = self._website(pg_conn, user)

        _, mocks = _reingest(app, pg_conn, user, str(src["id"]), headers={"Idempotency-Key": "a"})
        _reingest(app, pg_conn, user, str(src["id"]), headers={"Idempotency-Key": "b"}, mocks=mocks)
        _reingest(app, pg_conn, user, str(src["id"]), mocks=mocks)
        _reingest(app, pg_conn, user, str(src["id"]), mocks=mocks)

        assert mocks["sync"].call_count == 4

    def test_a_connector_rebuild_carries_the_reingest_key(self, app, pg_conn):
        user = "u-rebuild-key-drive"
        src = _seed_source(
            pg_conn, user, name="Drive", type="connector:file", remote_data={"provider": "google_drive"},
        )
        linked = _connection(pg_conn, user, source=src)
        connection = MagicMock(return_value={"id": linked})
        headers = {"Idempotency-Key": "retry-2"}

        first, mocks = _reingest(app, pg_conn, user, str(src["id"]), headers=headers, connection=connection)
        second, mocks = _reingest(
            app, pg_conn, user, str(src["id"]), headers=headers, mocks=mocks, connection=connection,
        )

        assert mocks["connector"].call_count == 1
        assert mocks["connector"].call_args.kwargs["idempotency_key"] == f"reingest-source:{user}:{src['id']}:retry-2"
        assert second.json["task_id"] == first.json["task_id"] == mocks["task_ids"][0]

    def test_a_keyless_connector_rebuild_gets_a_key_of_its_own(self, app, pg_conn):
        user = "u-rebuild-nokey-drive"
        src = _seed_source(
            pg_conn, user, name="Drive", type="connector:file", remote_data={"provider": "google_drive"},
        )
        connection = MagicMock(return_value={"id": _connection(pg_conn, user, source=src)})

        _, mocks = _reingest(app, pg_conn, user, str(src["id"]), connection=connection)
        _reingest(app, pg_conn, user, str(src["id"]), mocks=mocks, connection=connection)

        keys = [call.kwargs["idempotency_key"] for call in mocks["connector"].call_args_list]
        assert len(set(keys)) == 2
        assert all(key.startswith(f"reingest-source:{user}:{src['id']}:") for key in keys)

    def test_a_failed_dispatch_frees_the_key_for_a_retry(self, app, pg_conn):
        user = "u-rebuild-key-retry"
        src = self._website(pg_conn, user)
        headers = {"Idempotency-Key": "retry-3"}
        mocks = {
            "reingest": MagicMock(),
            "sync": MagicMock(side_effect=[RuntimeError("broker down"), MagicMock(id="sync-task")]),
            "connector": MagicMock(),
            "task_ids": [],
        }

        failed, mocks = _reingest(app, pg_conn, user, str(src["id"]), headers=headers, mocks=mocks)
        retried, mocks = _reingest(app, pg_conn, user, str(src["id"]), headers=headers, mocks=mocks)

        assert failed.status_code == 400
        assert retried.status_code == 200
        assert mocks["sync"].call_count == 2
        assert retried.json["task_id"] == mocks["task_ids"][1]


class TestDirectoryStructure:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import DirectoryStructure

        with app.test_request_context("/api/directory_structure?id=x"):
            from flask import request
            request.decoded_token = None
            response = DirectoryStructure().get()
        assert response.status_code == 401

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.sources.routes import DirectoryStructure

        with app.test_request_context("/api/directory_structure"):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = DirectoryStructure().get()
        assert response.status_code == 400

    def test_returns_404_missing_doc(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DirectoryStructure

        with _patch_db(pg_conn), app.test_request_context(
            "/api/directory_structure?id=00000000-0000-0000-0000-000000000000"
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = DirectoryStructure().get()
        assert response.status_code == 404

    def _get(self, app, pg_conn, user, src, store=None):
        from docsgpt.api.user.sources.routes import DirectoryStructure

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.get_vector_store", return_value=store,
        ), app.test_request_context(f"/api/directory_structure?id={src['id']}"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DirectoryStructure().get()
        assert response.status_code == 200
        return response.json

    def test_a_document_failing_its_fetches_is_marked_and_stale_after_five(self, app, pg_conn):
        """D1 (M06b): the tree marks a file whose last syncs could not fetch it, stale from the fifth."""
        import datetime

        from docsgpt.storage.db.document_identity import DocumentRecord
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-dir-stale"
        tree = {"a.md": {"type": "text/markdown"}, "b.md": {"type": "text/markdown"}, "c.md": {"type": "text/plain"}}
        src = _seed_source(pg_conn, user, directory_structure=tree)
        since = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
        SourceDocumentsRepository(pg_conn).upsert(src["id"], [
            DocumentRecord(doc_key="ka", path="a.md"), DocumentRecord(doc_key="kb", path="b.md"),
        ])
        SourceDocumentsRepository(pg_conn).record_fetch_failures(src["id"], {
            "a.md": (5, "read timed out", since), "b.md": (2, "reset", since),
        })
        # A legacy file with no row: its count is read from the source's own record.
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "fetch_failures", {
            "c.md": {"failures": 6, "error": "gone dark", "since": since.isoformat()},
        })

        data = self._get(app, pg_conn, user, src)

        failing = data["fetch_failures"]
        assert set(failing) == {"a.md", "b.md", "c.md"}
        assert (failing["a.md"]["failures"], failing["a.md"]["error"], failing["a.md"]["stale"]) == (
            5, "read timed out", True,
        )
        assert failing["b.md"]["stale"] is False and failing["c.md"]["stale"] is True
        assert failing["a.md"]["since"].startswith("2026-12-01")
        assert "manual_chunks" not in data

    def test_hand_added_chunks_whose_document_is_gone_are_counted(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-dir-manual"
        src = _seed_source(pg_conn, user, directory_structure={"docs": {"a.md": {"type": "text/markdown"}}})
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _ManualStore([
            _manual("m1", "docs/a.md"), _manual("m2", "gone.md"), _manual("m3", "src"),
            {"doc_id": "f1", "text": "x", "metadata": {"source": "gone.md"}},
        ])

        data = self._get(app, pg_conn, user, src, store)

        # m2 and m3 ("hand m2", "hand m3") have no file: three tokens each.
        assert data["manual_chunks"] == {"total": 3, "unattached": 2, "unattached_tokens": 6}

    def test_hand_added_chunks_all_tied_to_a_file_are_counted_with_none_unattached(self, app, pg_conn):
        """The re-ingest prompt reads the total: a source whose hand-added chunks all have a file still says so."""
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-dir-manual-attached"
        src = _seed_source(pg_conn, user, directory_structure={"a.md": {"type": "text/markdown"}})
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _ManualStore([_manual("m1", "a.md")])

        data = self._get(app, pg_conn, user, src, store)

        assert data["manual_chunks"] == {"total": 1, "unattached": 0, "unattached_tokens": 0}

    def test_a_stored_token_count_is_used_for_the_group_total(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-dir-manual-tokens"
        src = _seed_source(pg_conn, user, directory_structure={})
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        chunk = _manual("m1", "gone.md")
        chunk["metadata"]["token_count"] = 41
        store = _ManualStore([chunk])

        data = self._get(app, pg_conn, user, src, store)

        assert data["manual_chunks"]["unattached_tokens"] == 41

    def test_returns_structure(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DirectoryStructure

        user = "u-dir"
        src = _seed_source(
            pg_conn, user, name="nested",
            directory_structure={"root": {"a.txt": None}},
            file_path="/data/nested",
            remote_data=json.dumps({"provider": "gdrive"}),
        )

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/directory_structure?id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DirectoryStructure().get()
        assert response.status_code == 200
        data = response.json
        assert data["provider"] == "gdrive"
        assert data["base_path"] == "/data/nested"

    def test_team_viewer_can_read(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DirectoryStructure
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner, viewer = "u-dir-owner", "u-dir-viewer"
        src = _seed_source(
            pg_conn, owner, name="shared",
            directory_structure={"a.docx": {"type": "application/docx"}},
        )
        team = TeamsRepository(pg_conn).create("Acme", "acme-dir", owner)
        TeamMembersRepository(pg_conn).add_member(team["id"], viewer, role="team_member")
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", str(src["id"]), owner_id=owner, granted_by=owner,
            access_level="viewer",
        )

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/directory_structure?id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": viewer}
            response = DirectoryStructure().get()
        assert response.status_code == 200
        assert response.json["directory_structure"] == {"a.docx": {"type": "application/docx"}}

    def test_non_owner_without_grant_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import DirectoryStructure

        src = _seed_source(
            pg_conn, "u-dir-owner2", name="private",
            directory_structure={"a.txt": None},
        )

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/directory_structure?id={src['id']}"
        ):
            from flask import request
            request.decoded_token = {"sub": "u-dir-stranger"}
            response = DirectoryStructure().get()
        assert response.status_code == 404


class TestSourceConfigResource:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import SourceConfigResource

        with app.test_request_context(
            "/api/sources/x/config", method="PATCH", json={}
        ):
            from flask import request
            request.decoded_token = None
            response = SourceConfigResource().patch("x")
        assert response.status_code == 401

    def test_invalid_config_rejected(self, app, pg_conn):
        # Strict-on-write: an unknown field fails validation → 400.
        from docsgpt.api.user.sources.routes import SourceConfigResource

        user = "u-cfg-bad"
        src = _seed_source(pg_conn, user, name="cfg-src", type="file")

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{src['id']}/config",
            method="PATCH",
            json={"retrieval": {"bogus_field": 1}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(str(src["id"]))
        assert response.status_code == 400

    def test_an_unknown_retriever_is_refused(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-unknown"
        src = _seed_source(pg_conn, user, name="cfg-unknown", type="file")

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{src['id']}/config",
            method="PATCH",
            json={"retrieval": {"retriever": "bogus"}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(str(src["id"]))
        assert response.status_code == 400
        assert response.json["message"] == "Unknown retriever 'bogus'."
        got = SourcesRepository(pg_conn).get_any(str(src["id"]), user)
        assert (got.get("config") or {}).get("retrieval", {}).get("retriever", "classic") == "classic"

    def test_owner_updates_retrieval_no_reingest(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-owner"
        src = _seed_source(pg_conn, user, name="cfg-live", type="file")

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{src['id']}/config",
            method="PATCH",
            json={"retrieval": {"chunks": 7, "rephrase_query": False}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(str(src["id"]))

        assert response.status_code == 200
        # Retrieval-only change takes effect live, no re-ingest needed.
        assert response.json["requires_reingest"] is False
        got = SourcesRepository(pg_conn).get_any(str(src["id"]), user)
        assert got["config"]["retrieval"]["chunks"] == 7
        assert got["config"]["retrieval"]["rephrase_query"] is False

    def test_relevance_and_llm_screening_together_say_why(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.source_config import RELEVANCE_OR_PRESCREEN

        user = "u-cfg-both"
        src = _seed_source(pg_conn, user, name="cfg-both", type="file")
        body = {"retrieval": {"reranker": {"min_relevance": 0.3}, "prescreen": {"candidate_k": 40}}}
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{src['id']}/config", method="PATCH", json=body
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(str(src["id"]))
        assert response.status_code == 400
        assert response.json["message"] == RELEVANCE_OR_PRESCREEN

    def test_retrieval_alone_keeps_the_saved_chunking(self, app, pg_conn):
        # The retrieval test's "Save to source" sends only the retrieval settings.
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-keep"
        src = _seed_source(pg_conn, user, name="cfg-keep", type="file")
        SourcesRepository(pg_conn).update(
            str(src["id"]), user, {"config": {"chunking": {"max_tokens": 800}, "graph": {"gleanings": 1}}}
        )
        reranker = {"type": "decision", "min_relevance": 0.3, "candidate_k": None}
        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{src['id']}/config", method="PATCH", json={"retrieval": {"reranker": reranker}}
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(str(src["id"]))
        assert response.status_code == 200 and response.json["requires_reingest"] is False
        got = SourcesRepository(pg_conn).get_any(str(src["id"]), user)["config"]
        # The retired ``gleanings`` key goes; the rest of the saved config stays.
        assert got["chunking"]["max_tokens"] == 800 and "gleanings" not in got["graph"]
        assert got["retrieval"]["reranker"] == reranker

    def _patch(self, app, pg_conn, src, user, body):
        from docsgpt.api.user.sources.routes import SourceConfigResource

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{src['id']}/config", method="PATCH", json=body
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            return SourceConfigResource().patch(str(src["id"]))

    def test_ocr_can_be_turned_off_and_on_for_a_source(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-ocr"
        src = _seed_source(pg_conn, user, name="cfg-ocr", type="file")

        off = self._patch(app, pg_conn, src, user, {"parsing": {"ocr": "off"}})

        assert off.status_code == 200 and off.json["config"]["parsing"] == {"ocr": "off"}
        # Text already extracted is kept: nothing is parsed again for it.
        assert off.json["requires_reingest"] is False
        assert SourcesRepository(pg_conn).get_any(str(src["id"]), user)["config"]["parsing"] == {"ocr": "off"}

        on = self._patch(app, pg_conn, src, user, {"parsing": {"ocr": "auto"}})
        # Back to the default, which a config does not spell out.
        assert on.status_code == 200 and "parsing" not in on.json["config"]
        assert "parsing" not in SourcesRepository(pg_conn).get_any(str(src["id"]), user)["config"]
        assert on.json["requires_reingest"] is False

    @pytest.mark.parametrize("bad", [{"ocr": "on"}, {"ocr": 1}, {"ocr": "off", "engine": "tesseract"}])
    def test_an_unknown_ocr_value_is_rejected(self, app, pg_conn, bad):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-ocr-bad"
        src = _seed_source(pg_conn, user, name="cfg-ocr-bad", type="file")

        response = self._patch(app, pg_conn, src, user, {"parsing": bad})

        assert response.status_code == 400
        assert "parsing" not in (SourcesRepository(pg_conn).get_any(str(src["id"]), user)["config"] or {})

    def test_another_sections_edit_keeps_ocr_off(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-ocr-keep"
        src = _seed_source(pg_conn, user, name="cfg-ocr-keep", type="file")
        SourcesRepository(pg_conn).update(str(src["id"]), user, {"config": {"parsing": {"ocr": "off"}}})

        response = self._patch(app, pg_conn, src, user, {"retrieval": {"chunks": 5}})

        assert response.status_code == 200
        got = SourcesRepository(pg_conn).get_any(str(src["id"]), user)["config"]
        assert got["parsing"] == {"ocr": "off"} and got["retrieval"]["chunks"] == 5

    def _waiting(self, pg_conn, user, **fields):
        """An upload read with OCR off, two of whose files were left out for it."""
        fields = {
            "type": "local", "file_path": f"inputs/{user}/scans", "config": {"parsing": {"ocr": "off"}},
            "metadata": {"ocr_skipped": {"reason": "off", "files": 2, "since": "2026-11-30T00:00:00+00:00"}},
            **fields,
        }
        return _seed_source(pg_conn, user, name="scans", **fields)

    def test_turning_ocr_back_on_for_an_upload_offers_the_reingest_that_reads_its_scans(self, app, pg_conn):
        """An upload has no sync to read them on: the answer says a reingest will (``reingest_for_ocr``)."""
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-ocr-upload"
        src = self._waiting(pg_conn, user)

        response = self._patch(app, pg_conn, src, user, {"parsing": {"ocr": "auto"}})

        assert response.status_code == 200 and response.json["reingest_for_ocr"] is True
        # Not a chunking change: that reingest reads the files left out, and re-chunks none of the others.
        assert response.json["requires_reingest"] is False
        assert "rechunk_pending" not in SourcesRepository(pg_conn).get_any(str(src["id"]), user)["metadata"]

    @pytest.mark.parametrize("fields, body", [
        # No file was left out for it.
        ({"metadata": {}}, {"parsing": {"ocr": "auto"}}),
        # Its files wait for an allowance, not for the switch.
        ({"metadata": {"ocr_skipped": {"reason": "budget", "files": 2}}}, {"parsing": {"ocr": "auto"}}),
        # A synced source reads them on its next sync.
        ({"type": "connector:file", "file_path": None}, {"parsing": {"ocr": "auto"}}),
        # It stays off, or the edit is of another section.
        ({}, {"parsing": {"ocr": "off"}}),
        ({}, {"retrieval": {"chunks": 5}}),
    ])
    def test_no_reingest_is_offered_where_none_would_read_anything(self, app, pg_conn, fields, body):
        user = "u-cfg-ocr-none"
        src = self._waiting(pg_conn, user, **fields)

        response = self._patch(app, pg_conn, src, user, body)

        assert response.status_code == 200 and response.json["reingest_for_ocr"] is False

    def test_chunking_change_requires_reingest(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceConfigResource

        user = "u-cfg-chunk"
        src = _seed_source(pg_conn, user, name="cfg-chunk", type="file", file_path="inputs/u-cfg-chunk/cfg-chunk")

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{src['id']}/config",
            method="PATCH",
            json={"chunking": {"max_tokens": 800}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(str(src["id"]))

        assert response.status_code == 200
        assert response.json["requires_reingest"] is True
        # The next reingest re-chunks every file, not only edited ones.
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        row = SourcesRepository(pg_conn).get_any(str(src["id"]), user)
        assert row["metadata"]["rechunk_pending"] is True

    def _patch_config(self, app, pg_conn, user, src, body, store=None):
        from docsgpt.api.user.sources.routes import SourceConfigResource

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.get_vector_store", return_value=store,
        ), app.test_request_context(f"/api/sources/{src['id']}/config", method="PATCH", json=body):
            from flask import request
            request.decoded_token = {"sub": user}
            return SourceConfigResource().patch(str(src["id"]))

    def test_a_reingest_prompt_carries_the_hand_added_chunk_counts(self, app, pg_conn):
        """D23: the prompt offers "Also remove N chunks added by hand" only for a source that holds some."""
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-manual"
        src = _seed_source(
            pg_conn, user, name="cfg-manual", type="file", file_path="inputs/u-cfg-manual/x",
            directory_structure={"a.md": {"type": "text/markdown"}},
        )
        # Counted from the source's mark, which lists them; the save never reads the index.
        SourcesRepository(pg_conn).set_metadata_key(
            str(src["id"]), user, "manual_chunks", [{"source": "a.md"}, {"source": "gone.md"}],
        )

        response = self._patch_config(app, pg_conn, user, src, {"chunking": {"max_tokens": 800}}, store=None)

        assert response.status_code == 200
        assert response.json["requires_reingest"] is True
        assert response.json["manual_chunks"] == {"total": 2, "unattached": 1}

    def test_a_reingest_prompt_for_a_source_without_hand_added_chunks_counts_none(self, app, pg_conn):
        user = "u-cfg-no-manual"
        src = _seed_source(pg_conn, user, name="cfg-no-manual", type="file", file_path="inputs/u-cfg-no-manual/x")

        # The store is never listed: the source's mark says it holds none.
        response = self._patch_config(app, pg_conn, user, src, {"chunking": {"max_tokens": 800}}, store=None)

        assert response.json["manual_chunks"] == {"total": 0, "unattached": 0}

    def test_a_save_that_needs_no_reingest_carries_no_counts(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-manual-live"
        src = _seed_source(pg_conn, user, name="cfg-manual-live", type="file", file_path="inputs/u-cfg-manual-live/x")
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = _ManualStore([_manual("m1")])

        response = self._patch_config(app, pg_conn, user, src, {"retrieval": {"chunks": 4}}, store)

        assert response.json["requires_reingest"] is False
        assert "manual_chunks" not in response.json

    def test_hand_added_chunks_that_cannot_be_listed_leave_the_counts_out(self, app, pg_conn):
        """Unknown is not none: the prompt then offers the checkbox without a count."""
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        class _Broken:
            def get_chunks(self):
                raise RuntimeError("store down")

        user = "u-cfg-manual-broken"
        src = _seed_source(pg_conn, user, name="cfg-manual-broken", type="file", file_path="inputs/u-cfg-mb/x")
        SourcesRepository(pg_conn).set_metadata_key(str(src["id"]), user, "manual_chunks", True)

        response = self._patch_config(app, pg_conn, user, src, {"chunking": {"max_tokens": 800}}, _Broken())

        assert response.status_code == 200
        assert "manual_chunks" not in response.json

    def test_chunking_change_on_a_source_without_files_sets_no_flag(self, app, pg_conn):
        # Its reingest is a sync, which re-chunks everything anyway.
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-chunk-web"
        src = _seed_source(pg_conn, user, name="cfg-web", type="website")

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{src['id']}/config",
            method="PATCH",
            json={"chunking": {"max_tokens": 800}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(str(src["id"]))

        assert response.json["requires_reingest"] is True
        row = SourcesRepository(pg_conn).get_any(str(src["id"]), user)
        assert "rechunk_pending" not in (row["metadata"] or {})

    def test_viewer_rejected(self, app, pg_conn):
        # A team VIEWER (not editor) cannot edit config → 403.
        import uuid

        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.team_members import (
            TeamMembersRepository,
        )
        from docsgpt.storage.db.repositories.team_resource_grants import (
            TeamResourceGrantsRepository,
        )
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner = "alice-cfg"
        viewer = "bob-cfg-viewer"
        src = _seed_source(pg_conn, owner, name="shared-cfg", type="file")
        sid = str(src["id"])
        team = TeamsRepository(pg_conn).create(
            "AcmeCfg", f"acmecfg-{uuid.uuid4().hex[:8]}", owner
        )
        TeamMembersRepository(pg_conn).add_member(
            team["id"], viewer, role="team_member"
        )
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", sid, owner_id=owner, granted_by=owner,
            access_level="viewer",
        )

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/config",
            method="PATCH",
            json={"retrieval": {"chunks": 5}},
        ):
            from flask import request
            request.decoded_token = {"sub": viewer}
            response = SourceConfigResource().patch(sid)
        assert response.status_code == 403
        # The write must NOT have landed.
        got = SourcesRepository(pg_conn).get_any(sid, owner)
        assert got["config"] == {}

    def test_team_editor_writes_under_owner(self, app, pg_conn):
        # A team EDITOR can edit; the write lands under the OWNER's id.
        import uuid

        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.repositories.team_members import (
            TeamMembersRepository,
        )
        from docsgpt.storage.db.repositories.team_resource_grants import (
            TeamResourceGrantsRepository,
        )
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner = "alice-cfg-edit"
        editor = "bob-cfg-editor"
        src = _seed_source(pg_conn, owner, name="shared-cfg-edit", type="file")
        sid = str(src["id"])
        team = TeamsRepository(pg_conn).create(
            "AcmeEdit", f"acmeedit-{uuid.uuid4().hex[:8]}", owner
        )
        TeamMembersRepository(pg_conn).add_member(
            team["id"], editor, role="team_member"
        )
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", sid, owner_id=owner, granted_by=owner,
            access_level="editor",
        )

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/config",
            method="PATCH",
            json={"retrieval": {"chunks": 9}},
        ):
            from flask import request
            request.decoded_token = {"sub": editor}
            response = SourceConfigResource().patch(sid)

        assert response.status_code == 200
        # The write landed under the owner id (not the editor's), so the
        # owner-scoped read sees it.
        got = SourcesRepository(pg_conn).get_any(sid, owner)
        assert got["config"]["retrieval"]["chunks"] == 9

    def test_kind_flip_to_wiki_rejected(self, app, pg_conn):
        # Flipping kind to wiki must route through /wiki/convert, not config.
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-wiki-flip"
        src = _seed_source(pg_conn, user, name="cfg-wiki", type="file")
        sid = str(src["id"])

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/config",
            method="PATCH",
            json={"kind": "wiki"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(sid)

        assert response.status_code == 400
        # The kind must NOT have silently flipped.
        from docsgpt.storage.db.source_config import SourceConfig

        got = SourcesRepository(pg_conn).get_any(sid, user)
        assert SourceConfig.parse(got.get("config")).kind != "wiki"

    def test_other_edits_work_on_wiki_source(self, app, pg_conn):
        # A wiki source can still edit retrieval (kind stays wiki, no reject).
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-cfg-wiki-edit"
        src = _seed_source(
            pg_conn, user, name="wiki-cfg", type="wiki",
            config={"kind": "wiki"},
        )
        sid = str(src["id"])

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/config",
            method="PATCH",
            json={"kind": "wiki", "retrieval": {"chunks": 4}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(sid)

        assert response.status_code == 200
        got = SourcesRepository(pg_conn).get_any(sid, user)
        assert got["config"]["retrieval"]["chunks"] == 4

    def test_partial_edit_preserves_wiki_kind(self, app, pg_conn):
        # A partial edit that OMITS kind must not demote a wiki to classic
        # (SourceConfig.kind defaults to "classic" on a full-replace write).
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.source_config import SourceConfig

        user = "u-cfg-wiki-partial"
        src = _seed_source(
            pg_conn, user, name="wiki-partial", type="wiki",
            config={"kind": "wiki"},
        )
        sid = str(src["id"])

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/config",
            method="PATCH",
            json={"retrieval": {"chunks": 6}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(sid)

        assert response.status_code == 200
        assert response.json["config"]["kind"] == "wiki"
        got = SourcesRepository(pg_conn).get_any(sid, user)
        assert SourceConfig.parse(got.get("config")).kind == "wiki"
        assert got["config"]["retrieval"]["chunks"] == 6

    def test_explicit_kind_demotion_from_wiki_rejected(self, app, pg_conn):
        # Demoting wiki -> classic via config is rejected; use /wiki/convert.
        from docsgpt.api.user.sources.routes import SourceConfigResource
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.source_config import SourceConfig

        user = "u-cfg-wiki-demote"
        src = _seed_source(
            pg_conn, user, name="wiki-demote", type="wiki",
            config={"kind": "wiki"},
        )
        sid = str(src["id"])

        with _patch_db(pg_conn), app.test_request_context(
            f"/api/sources/{sid}/config",
            method="PATCH",
            json={"kind": "classic"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceConfigResource().patch(sid)

        assert response.status_code == 400
        got = SourcesRepository(pg_conn).get_any(sid, user)
        assert SourceConfig.parse(got.get("config")).kind == "wiki"
