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
