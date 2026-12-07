"""Tests for the GraphRAG graph-view routes in
docsgpt/api/user/sources/routes.py.

The endpoints are read-access gated (owner or team grant). The ``GraphStore`` is
mocked so no live vector store, embeddings, or LLM calls run; the ``sources`` row
is real so the authz lookup resolves. A separate suite exercises
``GraphStore.get_graph_overview`` against a live pgvector store (skipped when
unreachable) and asserts the SQL is parameterized via a mock cursor.
"""

import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from docsgpt.storage.db.repositories.sources import SourcesRepository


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


def _graphrag_source(pg_conn, user):
    src = SourcesRepository(pg_conn).create(
        "graph-src", user_id=user, type="file",
        config={
            "kind": "graphrag",
            "retrieval": {"retriever": "graphrag"},
        },
        directory_structure={"a.md": {"type": "text/markdown"}},
    )
    return str(src["id"])


@pytest.mark.unit
class TestSourceGraph:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import SourceGraph

        with app.test_request_context("/api/sources/x/graph"):
            from flask import request
            request.decoded_token = None
            response = SourceGraph().get("x")
        assert response.status_code == 401

    def test_owner_gets_bounded_overview(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraph

        user = "u-graph-view-owner"
        sid = _graphrag_source(pg_conn, user)

        store = MagicMock()
        store.count_nodes.return_value = 3
        store.count_edges.return_value = 5
        store.count_unextracted_chunks.return_value = 0
        store.lacks_evidence.return_value = False
        store.get_graph_overview.return_value = {
            "nodes": [
                {"id": "n1", "name": "A", "type": "person",
                 "description": "d", "degree": 2},
                {"id": "n2", "name": "B", "type": "org",
                 "description": "e", "degree": 1},
            ],
            "edges": [
                {"source": "n1", "target": "n2", "type": "rel", "weight": 1.0},
            ],
        }

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(
            f"/api/sources/{sid}/graph?limit=9999"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraph().get(sid)

        assert response.status_code == 200
        assert response.json["success"] is True
        assert {n["id"] for n in response.json["nodes"]} == {"n1", "n2"}
        assert response.json["edges"][0]["source"] == "n1"
        # Totals describe the whole graph, not the bounded overview.
        assert response.json["stats"] == {
            "nodes": 3, "edges": 5, "not_extracted": 0, "needs_evidence_rebuild": False,
        }
        store.count_edges.assert_called_once_with(sid)
        # The store receives the source's resolved id and the clamped limit.
        args = store.get_graph_overview.call_args.args
        assert args[0] == sid
        # The route forwards the raw limit; clamping is the store's job (tested
        # below) but a sane request limit must reach it.
        assert args[1] == 9999

    def test_stats_count_the_chunks_not_extracted(self, app, pg_conn):
        # Chunks past the source's extraction cap (or that failed) are never
        # in the graph; the status says how many rather than staying silent.
        from docsgpt.api.user.sources.routes import SourceGraph

        user = "u-graph-view-cap"
        sid = _graphrag_source(pg_conn, user)
        store = MagicMock()
        store.count_nodes.return_value = 0
        store.count_unextracted_chunks.return_value = 40

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraph().get(sid)

        assert response.json["stats"] == {
            "nodes": 0, "edges": 0, "not_extracted": 40, "needs_evidence_rebuild": False,
        }
        store.count_unextracted_chunks.assert_called_once_with(sid)

    def test_a_graph_built_before_evidence_says_a_rebuild_would_add_it(self, app, pg_conn):
        """D40: an existing graph keeps answering; its status tells the owner a rebuild adds evidence per fact."""
        from docsgpt.api.user.sources.routes import SourceGraph

        user = "u-graph-view-legacy"
        sid = _graphrag_source(pg_conn, user)
        store = MagicMock()
        store.count_nodes.return_value = 2
        store.count_edges.return_value = 1
        store.count_unextracted_chunks.return_value = 0
        store.lacks_evidence.return_value = True
        store.get_graph_overview.return_value = {"nodes": [], "edges": []}

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraph().get(sid)

        assert response.json["stats"]["needs_evidence_rebuild"] is True
        store.lacks_evidence.assert_called_once_with(sid)

    def test_empty_graph_returns_empty_lists(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraph

        user = "u-graph-view-empty"
        sid = _graphrag_source(pg_conn, user)

        store = MagicMock()
        store.count_nodes.return_value = 0
        store.count_unextracted_chunks.return_value = 0

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraph().get(sid)

        assert response.status_code == 200
        assert response.json["nodes"] == []
        assert response.json["edges"] == []
        assert response.json["stats"] == {
            "nodes": 0, "edges": 0, "not_extracted": 0, "needs_evidence_rebuild": False,
        }
        # No graph rows → never query the overview, nor its evidence.
        store.get_graph_overview.assert_not_called()
        store.lacks_evidence.assert_not_called()

    def test_non_owner_without_grant_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraph

        owner = "u-graph-view-owner2"
        stranger = "u-graph-view-stranger"
        sid = _graphrag_source(pg_conn, owner)

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore"
        ) as mock_store, app.test_request_context(
            f"/api/sources/{sid}/graph"
        ):
            from flask import request
            request.decoded_token = {"sub": stranger}
            response = SourceGraph().get(sid)

        assert response.status_code == 404
        mock_store.assert_not_called()

    def test_team_viewer_can_read(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraph

        owner = "alice-graph-view"
        viewer = "bob-graph-view-viewer"
        sid = _graphrag_source(pg_conn, owner)
        _grant_team_access(pg_conn, owner, viewer, sid, "viewer")

        store = MagicMock()
        store.count_nodes.return_value = 1
        store.count_edges.return_value = 0
        store.count_unextracted_chunks.return_value = 0
        store.lacks_evidence.return_value = False
        store.get_graph_overview.return_value = {
            "nodes": [
                {"id": "n1", "name": "A", "type": None,
                 "description": None, "degree": 0},
            ],
            "edges": [],
        }

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph"):
            from flask import request
            request.decoded_token = {"sub": viewer}
            response = SourceGraph().get(sid)

        assert response.status_code == 200
        assert {n["id"] for n in response.json["nodes"]} == {"n1"}
        assert response.json["stats"] == {
            "nodes": 1, "edges": 0, "not_extracted": 0, "needs_evidence_rebuild": False,
        }


def _node_list_store():
    store = MagicMock()
    store.list_nodes.return_value = {
        "nodes": [
            {"id": "n1", "name": "Ada", "type": "Person", "degree": 3,
             "doc_freq": 2},
        ],
        "total": 41,
    }
    store.node_type_facets.return_value = [
        {"key": "person", "label": "Person", "count": 30},
        {"key": "", "label": None, "count": 11},
    ]
    return store


@pytest.mark.unit
class TestSourceGraphNodes:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        with app.test_request_context("/api/sources/x/graph/nodes"):
            from flask import request
            request.decoded_token = None
            response = SourceGraphNodes().get("x")
        assert response.status_code == 401

    def test_owner_gets_paged_nodes_and_type_facets(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        user = "u-graph-nodes-owner"
        sid = _graphrag_source(pg_conn, user)
        store = _node_list_store()

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/nodes"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 200
        assert response.json == {
            "success": True,
            "nodes": [
                {"id": "n1", "name": "Ada", "type": "Person", "degree": 3,
                 "doc_freq": 2},
            ],
            "total": 41,
            "page": 1,
            "per_page": 25,
            "types": [
                {"key": "person", "label": "Person", "count": 30},
                {"key": "", "label": None, "count": 11},
            ],
        }
        store.list_nodes.assert_called_once_with(
            sid, query=None, type_key=None, offset=0, limit=25
        )
        store.node_type_facets.assert_called_once_with(sid)

    def test_forwards_filters_and_clamps_paging(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        user = "u-graph-nodes-params"
        sid = _graphrag_source(pg_conn, user)
        store = _node_list_store()

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(
            f"/api/sources/{sid}/graph/nodes?q=%20ada%20&type=person&page=3&per_page=500"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 200
        assert response.json["page"] == 3
        assert response.json["per_page"] == 100
        store.list_nodes.assert_called_once_with(
            sid, query="ada", type_key="person", offset=200, limit=100
        )

    def test_caps_search_query_length(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        user = "u-graph-nodes-long-q"
        sid = _graphrag_source(pg_conn, user)
        store = _node_list_store()

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(
            f"/api/sources/{sid}/graph/nodes?q=%20{'a' * 500}"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 200
        store.list_nodes.assert_called_once_with(
            sid, query="a" * 200, type_key=None, offset=0, limit=25
        )

    @pytest.mark.parametrize(
        "qs, page, per_page",
        [
            ("page=0&per_page=0", 1, 1),
            ("page=-4&per_page=-9", 1, 1),
            ("page=abc&per_page=xyz", 1, 25),
        ],
    )
    def test_bad_paging_values_fall_back(self, app, pg_conn, qs, page, per_page):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        user = "u-graph-nodes-bad-paging"
        sid = _graphrag_source(pg_conn, user)
        store = _node_list_store()

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/nodes?{qs}"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 200
        assert (response.json["page"], response.json["per_page"]) == (page, per_page)
        kwargs = store.list_nodes.call_args.kwargs
        assert kwargs["offset"] == (page - 1) * per_page
        assert kwargs["limit"] == per_page

    def test_non_owner_without_grant_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        owner = "u-graph-nodes-owner2"
        stranger = "u-graph-nodes-stranger"
        sid = _graphrag_source(pg_conn, owner)

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore"
        ) as mock_store, app.test_request_context(
            f"/api/sources/{sid}/graph/nodes"
        ):
            from flask import request
            request.decoded_token = {"sub": stranger}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 404
        mock_store.assert_not_called()

    def test_team_viewer_can_read(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        owner = "alice-graph-nodes"
        viewer = "bob-graph-nodes-viewer"
        sid = _graphrag_source(pg_conn, owner)
        _grant_team_access(pg_conn, owner, viewer, sid, "viewer")
        store = _node_list_store()

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/nodes"):
            from flask import request
            request.decoded_token = {"sub": viewer}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 200
        assert response.json["total"] == 41
        assert store.list_nodes.call_args.args == (sid,)

    def test_store_failure_returns_400(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        user = "u-graph-nodes-fail"
        sid = _graphrag_source(pg_conn, user)

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", side_effect=RuntimeError("no db")
        ), app.test_request_context(f"/api/sources/{sid}/graph/nodes"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 400


def _real_store_with_mock_conn(fail: bool = False, total: int = 0):
    """A real ``GraphStore`` whose connection is a mock, so the store's own
    error handling runs. ``fail`` makes every query raise."""
    from docsgpt.graphrag.store import GraphStore

    store = GraphStore.__new__(GraphStore)
    cursor = MagicMock()
    cursor.fetchone.return_value = [total]
    cursor.fetchall.return_value = []
    if fail:
        cursor.execute.side_effect = RuntimeError("connection reset")
    conn = MagicMock()
    conn.cursor.return_value = cursor
    store._connection = conn
    store._get_connection = lambda: conn
    store._tables_ensured = True
    return store, cursor


@pytest.mark.unit
class TestSourceGraphNodesRealStore:
    def test_query_failure_returns_400_not_empty_200(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        user = "u-graph-nodes-query-fail"
        sid = _graphrag_source(pg_conn, user)
        store, _ = _real_store_with_mock_conn(fail=True)

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/nodes"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 400
        assert response.json == {"success": False}

    def test_empty_graph_returns_empty_200(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        user = "u-graph-nodes-empty"
        sid = _graphrag_source(pg_conn, user)
        store, _ = _real_store_with_mock_conn(total=0)

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/nodes"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 200
        assert response.json["nodes"] == []
        assert response.json["total"] == 0
        assert response.json["types"] == []

    def _get(self, app, pg_conn, user, store=None, store_error=None, qs=""):
        from docsgpt.api.user.sources.routes import SourceGraphNodes

        sid = _graphrag_source(pg_conn, user)
        kwargs = {"side_effect": store_error} if store_error else {"return_value": store}
        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", **kwargs
        ), app.test_request_context(f"/api/sources/{sid}/graph/nodes{qs}"):
            from flask import request
            request.decoded_token = {"sub": user}
            return SourceGraphNodes().get(sid)

    def test_missing_graph_tables_return_empty_200(self, app, pg_conn):
        import psycopg

        store, cursor = _real_store_with_mock_conn()
        cursor.execute.side_effect = psycopg.errors.UndefinedTable(
            'relation "graph_nodes" does not exist'
        )

        response = self._get(
            app, pg_conn, "u-graph-nodes-no-tables", store=store,
            qs="?type=person&page=2&per_page=10",
        )

        assert response.status_code == 200
        assert response.json == {
            "success": True,
            "nodes": [],
            "total": 0,
            "page": 2,
            "per_page": 10,
            "types": [],
        }

    def test_unconfigured_graph_store_returns_empty_200(self, app, pg_conn):
        response = self._get(
            app, pg_conn, "u-graph-nodes-unconfigured",
            store_error=ValueError("PostgreSQL connection string is required."),
        )

        assert response.status_code == 200
        assert response.json["nodes"] == []
        assert response.json["total"] == 0
        assert response.json["types"] == []

    def test_other_store_errors_still_return_400(self, app, pg_conn):
        import psycopg

        store, cursor = _real_store_with_mock_conn()
        cursor.execute.side_effect = psycopg.errors.InvalidTextRepresentation("bad")

        response = self._get(app, pg_conn, "u-graph-nodes-bad-input", store=store)

        assert response.status_code == 400
        assert response.json == {"success": False}

    def test_huge_page_is_clamped_and_keeps_the_total(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNodes
        from docsgpt.graphrag.store import GRAPH_NODE_LIST_MAX_PAGE

        user = "u-graph-nodes-huge-page"
        sid = _graphrag_source(pg_conn, user)
        store, cursor = _real_store_with_mock_conn(total=41)

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(
            f"/api/sources/{sid}/graph/nodes?page=100000000000000000000&per_page=100"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNodes().get(sid)

        assert response.status_code == 200
        assert response.json["total"] == 41
        assert response.json["nodes"] == []
        assert response.json["page"] == GRAPH_NODE_LIST_MAX_PAGE
        offset = cursor.execute.call_args_list[1].args[1][-1]
        assert offset == (GRAPH_NODE_LIST_MAX_PAGE - 1) * 100
        assert offset < 2**63

@pytest.mark.unit
class TestSourceGraphNode:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import SourceGraphNode

        with app.test_request_context("/api/sources/x/graph/node/n"):
            from flask import request
            request.decoded_token = None
            response = SourceGraphNode().get("x", "n")
        assert response.status_code == 401

    def test_owner_gets_node_detail_with_chunks(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNode

        user = "u-graph-node-owner"
        sid = _graphrag_source(pg_conn, user)

        store = MagicMock()
        store.get_node_detail.return_value = {
            "id": "n1",
            "name": "Ada",
            "type": "person",
            "description": "A mathematician.",
            "degree": 3,
            "doc_freq": 2,
            "relationships": [
                {"id": "n2", "name": "Alan", "type": "person", "degree": 2,
                 "edge_type": "knows", "direction": "out"},
            ],
            "relationships_total": 1204,
            "chunks": [{"chunk_id": "5", "text": "body", "metadata": {}}],
        }
        store.count_unextracted_chunks.return_value = 0

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/node/n1"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNode().get(sid, "n1")

        assert response.status_code == 200
        assert response.json["node"]["name"] == "Ada"
        assert response.json["node"]["chunks"][0]["text"] == "body"
        # The capped list and its true total pass through untouched.
        assert len(response.json["node"]["relationships"]) == 1
        assert response.json["node"]["relationships_total"] == 1204
        store.get_node_detail.assert_called_once_with(sid, "n1")

    def test_names_chunks_and_citations_by_their_catalog_title_and_counts_unextracted(self, app, pg_conn):
        """M11 row 8: a chunk is named by its document's catalog title, and the panel says what isn't extracted."""
        from docsgpt.api.user.sources.routes import SourceGraphNode
        from docsgpt.storage.db.document_identity import DocumentRecord, document_id
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        user = "u-graph-node-titles"
        sid = _graphrag_source(pg_conn, user)
        doc = str(document_id(sid, "file:brief.docx"))
        SourceDocumentsRepository(pg_conn).upsert(
            sid, [DocumentRecord(doc_key="file:brief.docx", filename="brief.docx", title="Account brief")]
        )
        stray = str(uuid.uuid4())

        store = MagicMock()
        store.count_unextracted_chunks.return_value = 12
        store.get_node_detail.return_value = {
            "id": "n1", "name": "Ada", "type": "person", "description": None, "degree": 1, "doc_freq": 1,
            "relationships": [
                {"id": "n2", "name": "Alan", "type": "person", "degree": 1, "edge_type": "knows",
                 "direction": "out", "edge_id": "e1",
                 "citations": [
                     {"chunk_id": "5", "quote": "Ada knew Alan", "doc_id": doc, "document_title": "brief.docx",
                      "location": None, "model": "gpt-x", "run_id": "r1"},
                     {"chunk_id": "6", "quote": None, "doc_id": stray, "document_title": "kept.md",
                      "location": None, "model": None, "run_id": None},
                 ]},
            ],
            "relationships_total": 1,
            "chunks": [{"chunk_id": "5", "text": "body", "metadata": {}, "document_title": "brief.docx",
                        "location": "§ Commercial", "doc_id": doc}],
            "chunks_total": 1,
            "documents_total": 1,
        }

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/node/n1"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNode().get(sid, "n1")

        assert response.status_code == 200
        node = response.json["node"]
        assert node["chunks"][0]["document_title"] == "Account brief"
        first, second = node["relationships"][0]["citations"]
        assert first["document_title"] == "Account brief"
        # A document the catalog doesn't hold keeps the chunk's own title.
        assert second["document_title"] == "kept.md"
        assert node["not_extracted"] == 12
        store.count_unextracted_chunks.assert_called_once_with(sid)

    def test_a_catalog_that_cannot_be_read_keeps_the_chunks_own_titles(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNode
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        user = "u-graph-node-titles-down"
        sid = _graphrag_source(pg_conn, user)
        store = MagicMock()
        store.count_unextracted_chunks.return_value = 0
        store.get_node_detail.return_value = {
            "id": "n1", "name": "Ada", "type": "person", "description": None, "degree": 0, "doc_freq": 1,
            "relationships": [], "relationships_total": 0,
            "chunks": [{"chunk_id": "5", "text": "body", "metadata": {}, "document_title": "brief.docx",
                        "location": None, "doc_id": str(uuid.uuid4())}],
            "chunks_total": 1, "documents_total": 1,
        }

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), patch.object(
            SourceDocumentsRepository, "titles", side_effect=RuntimeError("down")
        ), app.test_request_context(f"/api/sources/{sid}/graph/node/n1"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNode().get(sid, "n1")

        assert response.status_code == 200
        assert response.json["node"]["chunks"][0]["document_title"] == "brief.docx"

    def test_unknown_node_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNode

        user = "u-graph-node-missing"
        sid = _graphrag_source(pg_conn, user)

        store = MagicMock()
        store.get_node_detail.return_value = None

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/node/nope"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNode().get(sid, "nope")

        assert response.status_code == 404

    def test_non_owner_without_grant_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNode

        owner = "u-graph-node-owner2"
        stranger = "u-graph-node-stranger"
        sid = _graphrag_source(pg_conn, owner)

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore"
        ) as mock_store, app.test_request_context(
            f"/api/sources/{sid}/graph/node/n1"
        ):
            from flask import request
            request.decoded_token = {"sub": stranger}
            response = SourceGraphNode().get(sid, "n1")

        assert response.status_code == 404
        mock_store.assert_not_called()


def _chunk_store():
    store = MagicMock()
    store.get_chunk_texts.return_value = {
        "7": {"text": "Halvorsen buys freight from Meridian.",
              "metadata": {"title": "Account brief", "source": "inputs/brief.docx",
                           "loc": {"heading_path": ["Commercial"]}}},
    }
    store.relations_for_chunks.return_value = {
        "7": [{"id": "e1", "source": "Halvorsen", "type": "customer_of", "target": "Meridian",
               "description": "Halvorsen buys freight.", "weight": 9.0,
               "source_node_id": "n1", "target_node_id": "n2"}],
    }
    return store


@pytest.mark.unit
class TestSourceGraphChunk:
    """M11 row 8: a citation opens its chunk with the facts it supports."""

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        with app.test_request_context("/api/sources/x/graph/chunk/7"):
            from flask import request
            request.decoded_token = None
            response = SourceGraphChunk().get("x", "7")
        assert response.status_code == 401

    def test_owner_gets_the_chunk_named_by_its_document_and_its_facts(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        user = "u-graph-chunk-owner"
        sid = _graphrag_source(pg_conn, user)
        store = _chunk_store()

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/chunk/7"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphChunk().get(sid, "7")

        assert response.status_code == 200
        chunk = response.json["chunk"]
        assert chunk["chunk_id"] == "7"
        assert chunk["text"] == "Halvorsen buys freight from Meridian."
        assert chunk["document_title"] == "Account brief"
        assert chunk["location"] == "§ Commercial"
        assert response.json["facts"] == [
            {"id": "e1", "source": "Halvorsen", "type": "customer_of", "target": "Meridian",
             "description": "Halvorsen buys freight.", "weight": 9.0,
             "source_node_id": "n1", "target_node_id": "n2"},
        ]
        store.get_chunk_texts.assert_called_once_with(sid, ["7"], strict=True)

    def test_a_chunk_the_source_does_not_hold_is_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        user = "u-graph-chunk-missing"
        sid = _graphrag_source(pg_conn, user)
        store = _chunk_store()
        store.get_chunk_texts.return_value = {}

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/chunk/99"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphChunk().get(sid, "99")

        assert response.status_code == 404

    def test_non_owner_without_grant_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        sid = _graphrag_source(pg_conn, "u-graph-chunk-owner2")

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore"
        ) as mock_store, app.test_request_context(f"/api/sources/{sid}/graph/chunk/7"):
            from flask import request
            request.decoded_token = {"sub": "u-graph-chunk-stranger"}
            response = SourceGraphChunk().get(sid, "7")

        assert response.status_code == 404
        mock_store.assert_not_called()

    def test_team_viewer_can_read(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        owner = "alice-graph-chunk"
        viewer = "bob-graph-chunk-viewer"
        sid = _graphrag_source(pg_conn, owner)
        _grant_team_access(pg_conn, owner, viewer, sid, "viewer")

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=_chunk_store()
        ), app.test_request_context(f"/api/sources/{sid}/graph/chunk/7"):
            from flask import request
            request.decoded_token = {"sub": viewer}
            response = SourceGraphChunk().get(sid, "7")

        assert response.status_code == 200

    def test_an_overlong_chunk_id_is_400(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        user = "u-graph-chunk-long"
        sid = _graphrag_source(pg_conn, user)

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore"
        ) as mock_store, app.test_request_context(f"/api/sources/{sid}/graph/chunk/x"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphChunk().get(sid, "9" * 200)

        assert response.status_code == 400
        mock_store.assert_not_called()

    def test_a_source_that_cannot_be_resolved_is_400(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        user = "u-graph-chunk-resolve"
        sid = _graphrag_source(pg_conn, user)

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.routes.load_source", side_effect=RuntimeError("down")
        ), patch(
            "docsgpt.graphrag.store.GraphStore"
        ) as mock_store, app.test_request_context(f"/api/sources/{sid}/graph/chunk/7"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphChunk().get(sid, "7")

        assert response.status_code == 400
        mock_store.assert_not_called()

    def test_a_graph_store_that_fails_is_400_not_404(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        user = "u-graph-chunk-down"
        sid = _graphrag_source(pg_conn, user)
        store = _chunk_store()
        store.get_chunk_texts.side_effect = RuntimeError("down")

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/chunk/7"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphChunk().get(sid, "7")

        assert response.status_code == 400
        assert response.json == {"success": False}


#: Stored chunk metadata with keys no chunk route may return beside allowlisted ones.
_LEAKY_METADATA = {
    "title": "Account brief", "source": "inputs/brief.docx", "token_count": 170,
    "loc": {"heading_path": ["Commercial"]},
    "parent_text": "the whole parent section", "origin": {"state": "open"}, "api_token": "sk-secret",
}


@pytest.mark.unit
class TestGraphRoutesAllowlistChunkMetadata:
    """A graph route returns a chunk's allowlisted metadata only, as the citation ``/chunk`` route does."""

    @staticmethod
    def _assert_allowlisted(metadata):
        assert metadata == {
            "title": "Account brief", "source": "inputs/brief.docx", "token_count": 170,
            "loc": {"heading_path": ["Commercial"]},
        }

    def test_the_node_detail_drops_unlisted_chunk_metadata(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphNode

        user = "u-graph-node-allowlist"
        sid = _graphrag_source(pg_conn, user)
        store = MagicMock()
        store.count_unextracted_chunks.return_value = 0
        store.get_node_detail.return_value = {
            "id": "n1", "name": "Ada", "type": None, "description": None, "degree": 0, "doc_freq": 1,
            "relationships": [], "relationships_total": 0,
            "chunks": [{"chunk_id": "5", "text": "body", "metadata": dict(_LEAKY_METADATA),
                        "document_title": "Account brief", "location": "§ Commercial", "doc_id": None}],
        }

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/node/n1"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphNode().get(sid, "n1")

        assert response.status_code == 200
        self._assert_allowlisted(response.json["node"]["chunks"][0]["metadata"])
        assert "sk-secret" not in response.get_data(as_text=True)

    def test_the_graph_chunk_drops_unlisted_chunk_metadata(self, app, pg_conn):
        from docsgpt.api.user.sources.routes import SourceGraphChunk

        user = "u-graph-chunk-allowlist"
        sid = _graphrag_source(pg_conn, user)
        store = _chunk_store()
        store.get_chunk_texts.return_value = {"7": {"text": "body", "metadata": dict(_LEAKY_METADATA)}}

        with _patch_db(pg_conn), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=store
        ), app.test_request_context(f"/api/sources/{sid}/graph/chunk/7"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = SourceGraphChunk().get(sid, "7")

        assert response.status_code == 200
        self._assert_allowlisted(response.json["chunk"]["metadata"])
        assert "sk-secret" not in response.get_data(as_text=True)
