"""What the source listings say about each source row: counts, retriever, dates, model, description."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from flask import Flask

from docsgpt.storage.db.repositories.sources import SourcesRepository

USER = "u-record"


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


def _paginated(app, pg_conn, query: str = "") -> list:
    from docsgpt.api.user.sources.routes import PaginatedSources

    with _patch_db(pg_conn), app.test_request_context(f"/api/sources/paginated?page=1&rows=50{query}"):
        from flask import request

        request.decoded_token = {"sub": USER}
        response = PaginatedSources().get()
    assert response.status_code == 200
    return response.json["paginated"]


def _combined(app, pg_conn) -> list:
    from docsgpt.api.user.sources.routes import CombinedJson

    with _patch_db(pg_conn), app.test_request_context("/api/sources"):
        from flask import request

        request.decoded_token = {"sub": USER}
        response = CombinedJson().get()
    assert response.status_code == 200
    return response.json


def _both(app, pg_conn) -> list:
    """Each listing's rows by name, the paginated one first."""
    return [{row["name"]: row for row in rows} for rows in (_paginated(app, pg_conn), _combined(app, pg_conn))]


class TestFields:
    def test_tokens_are_numbers_and_sort_numerically(self, app, pg_conn):
        repo = SourcesRepository(pg_conn)
        repo.create("big", user_id=USER, tokens="1200")
        repo.create("small", user_id=USER, tokens="999")
        rows = _paginated(app, pg_conn, "&sort=tokens&order=desc")
        assert [(row["name"], row["tokens"]) for row in rows] == [("big", 1200), ("small", 999)]

    def test_the_retriever_is_the_one_the_config_names(self, app, pg_conn):
        repo = SourcesRepository(pg_conn)
        source = repo.create("graph", user_id=USER)
        # GraphRAG enable writes only the config.
        repo.update(str(source["id"]), USER, {"config": {"kind": "graphrag", "retrieval": {"retriever": "graphrag"}}})
        repo.create("plain", user_id=USER)
        for rows in _both(app, pg_conn):
            assert rows["graph"]["retriever"] == "graphrag"
            assert rows["plain"]["retriever"] == "classic"

    def test_the_index_totals_are_listed_and_unknown_until_counted(self, app, pg_conn):
        repo = SourcesRepository(pg_conn)
        counted = repo.create("counted", user_id=USER, tokens=10)
        repo.update(str(counted["id"]), USER, {"chunk_count": 2, "byte_size": 300})
        repo.create("old", user_id=USER)
        for rows in _both(app, pg_conn):
            assert (rows["counted"]["chunk_count"], rows["counted"]["byte_size"]) == (2, 300)
            assert (rows["old"]["tokens"], rows["old"]["chunk_count"], rows["old"]["byte_size"]) == (None, None, None)

    def test_dates_are_named_by_what_they_mean(self, app, pg_conn):
        import datetime

        synced = datetime.datetime(2025, 3, 4, 5, 6, 7, tzinfo=datetime.timezone.utc)
        SourcesRepository(pg_conn).create("s", user_id=USER, date=synced)
        for rows in _both(app, pg_conn):
            row = rows["s"]
            assert row["last_synced_at"] and row["created_at"] and row["updated_at"]
            assert "2025" in str(row["last_synced_at"])
            # Kept one release for callers that read the old key.
            assert row["date"] == row["last_synced_at"]

    def test_sorting_by_last_synced_at(self, app, pg_conn):
        import datetime

        repo = SourcesRepository(pg_conn)
        repo.create("older", user_id=USER, date=datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc))
        repo.create("newer", user_id=USER, date=datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc))
        rows = _paginated(app, pg_conn, "&sort=last_synced_at&order=asc")
        assert [row["name"] for row in rows] == ["older", "newer"]

    def test_the_model_is_the_one_that_built_the_index(self, app, pg_conn):
        from docsgpt.vectorstore.model_registry import DEFAULT_LEGACY

        repo = SourcesRepository(pg_conn)
        repo.create("built", user_id=USER, model="old-model")
        repo.create("legacy", user_id=USER)
        with patch("docsgpt.api.user.sources.routes.settings.EMBEDDINGS_NAME", "new-model"):
            for rows in _both(app, pg_conn):
                assert rows["built"]["model"] == "old-model"
                assert rows["legacy"]["model"] == DEFAULT_LEGACY

    def test_model_current_says_whether_the_current_embedding_model_built_the_index(self, app, pg_conn):
        repo = SourcesRepository(pg_conn)
        repo.create("built", user_id=USER, model="old-model")
        repo.create("current", user_id=USER, model="new-model")
        with patch("docsgpt.api.user.sources.routes.settings.EMBEDDINGS_NAME", "new-model"):
            for rows in _both(app, pg_conn):
                assert rows["built"]["model_current"] is False
                assert rows["current"]["model_current"] is True

    def test_a_legacy_row_is_current_under_the_legacy_default_model(self, app, pg_conn):
        from docsgpt.vectorstore.model_registry import DEFAULT_LEGACY

        SourcesRepository(pg_conn).create("legacy", user_id=USER)
        with patch("docsgpt.api.user.sources.routes.settings.EMBEDDINGS_NAME", DEFAULT_LEGACY):
            for rows in _both(app, pg_conn):
                assert rows["legacy"]["model_current"] is True

    def test_the_description_is_listed(self, app, pg_conn):
        repo = SourcesRepository(pg_conn)
        src = repo.create("s", user_id=USER)
        repo.update(str(src["id"]), USER, {"description": "What it holds"})
        for rows in _both(app, pg_conn):
            assert rows["s"]["description"] == "What it holds"

    def test_both_listings_spell_the_nested_flag_one_way(self, app, pg_conn):
        repo = SourcesRepository(pg_conn)
        repo.create("tree", user_id=USER, directory_structure={"a.md": {"token_count": 1, "size_bytes": 1}})
        repo.create("flat", user_id=USER)
        for rows in _both(app, pg_conn):
            assert rows["tree"]["isNested"] is True and rows["flat"]["isNested"] is False
            assert "is_nested" not in rows["tree"]
