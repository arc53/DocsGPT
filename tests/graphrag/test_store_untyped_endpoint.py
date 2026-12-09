"""A name first seen as a relationship endpoint becomes the typed entity a later chunk extracts.

The endpoint gets an untyped node. Nodes merge on their name and type (D34), so
without a hand-over the typed entity found later would be a second node of the
same name, with the edge left on the untyped one. Runs without the pgvector
extension: ``vector`` is a ``float8[]`` domain here, and nothing read here
compares vectors.
"""

from __future__ import annotations

import re
import uuid

import psycopg
import pytest

from docsgpt.graphrag.store import GraphStore

_VECTOR_TYPE = re.compile(r"vector\(\d+\)")


class _Cursor:
    """Cursor that creates the graph schema with ``vector`` as a domain."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, query, params=None):
        if isinstance(query, str):
            query = query.replace("CREATE EXTENSION IF NOT EXISTS vector;", "SELECT 1;")
            query = _VECTOR_TYPE.sub("vector", query)
        return self._cursor.execute(query, params)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _Conn:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return _Cursor(self._conn.cursor())

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture
def graph(postgresql):
    """A graph store on a database with the graph schema and no pgvector."""
    info = postgresql.info
    password = f":{info.password}" if info.password else ""
    dsn = f"postgresql://{info.user}{password}@{info.host}:{info.port}/{info.dbname}"
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "DO $$ BEGIN IF to_regtype('vector') IS NULL THEN CREATE DOMAIN vector AS float8[]; END IF; END $$;"
        )
        GraphStore.create_schema(_Conn(conn), dimension=8)
    store = GraphStore(connection_string=dsn)
    store._pool_max_size = 0
    store._tables_ensured = True
    try:
        yield store, dsn
    finally:
        store.close()


def _entity(name, type_=None, description=None):
    return {"name": name, "normalized_name": name.lower(), "type": type_, "description": description}


def _rel(src, dst):
    return {"source": src, "target": dst, "type": "works_at", "description": f"{src} works at {dst}"}


def _nodes(dsn, source_id):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            "SELECT id::text, name, type, type_key FROM graph_nodes WHERE source_id = %s ORDER BY name, type_key;",
            (source_id,),
        ).fetchall()


def _edge_target(dsn, source_id):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            "SELECT dst_node_id::text FROM graph_edges WHERE source_id = %s;", (source_id,)
        ).fetchone()[0]


def _chunks_of(dsn, node_id):
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT chunk_id FROM graph_node_chunks WHERE node_id = %s;", (node_id,)).fetchall()
    return sorted(row[0] for row in rows)


@pytest.mark.integration
@pytest.mark.fresh_db
class TestAnUntypedEndpointTakesTheTypeFoundLater:
    def test_the_typed_entity_is_the_endpoints_node(self, graph):
        store, dsn = graph
        sid = str(uuid.uuid4())
        store.apply_chunk(sid, "c1", [_entity("Bob", "Person")], [_rel("Bob", "Acme")], {})
        store.apply_chunk(sid, "c2", [_entity("Acme", "Organization", "A company.")], [], {})

        acme = [row for row in _nodes(dsn, sid) if row[1] == "Acme"]
        assert [(row[2], row[3]) for row in acme] == [("Organization", "organization")]
        assert _edge_target(dsn, sid) == acme[0][0]
        assert _chunks_of(dsn, acme[0][0]) == ["c2"]

    def test_a_second_type_of_the_name_stays_a_node_of_its_own(self, graph):
        store, dsn = graph
        sid = str(uuid.uuid4())
        store.apply_chunk(sid, "c1", [_entity("Bob", "Person")], [_rel("Bob", "Acme")], {})
        store.apply_chunk(sid, "c2", [_entity("Acme", "Organization")], [], {})
        store.apply_chunk(sid, "c3", [_entity("Acme", "Product")], [], {})

        acme = {row[3]: row[0] for row in _nodes(dsn, sid) if row[1] == "Acme"}
        assert set(acme) == {"organization", "product"}
        assert _edge_target(dsn, sid) == acme["organization"]
        assert _chunks_of(dsn, acme["product"]) == ["c3"]

    def test_a_typed_node_already_there_is_not_merged_with_another_type(self, graph):
        """Only an untyped node is handed over: two typed entities of one name never become one."""
        store, dsn = graph
        sid = str(uuid.uuid4())
        store.apply_chunk(sid, "c1", [_entity("Acme", "Product")], [], {})
        store.apply_chunk(sid, "c2", [_entity("Acme", "Organization")], [], {})

        assert sorted(row[3] for row in _nodes(dsn, sid)) == ["organization", "product"]

    def test_a_redelivered_chunk_changes_nothing(self, graph):
        store, dsn = graph
        sid = str(uuid.uuid4())
        store.apply_chunk(sid, "c1", [_entity("Bob", "Person")], [_rel("Bob", "Acme")], {})
        store.apply_chunk(sid, "c2", [_entity("Acme", "Organization")], [], {})
        before = _nodes(dsn, sid)

        assert store.apply_chunk(sid, "c2", [_entity("Acme", "Organization")], [], {}) == (0, 0)
        assert store.apply_chunk(sid, "c1", [_entity("Bob", "Person")], [_rel("Bob", "Acme")], {}) == (0, 0)
        assert _nodes(dsn, sid) == before
