"""Boot's move of a graph built on the name alone to the name + type node key.

Every node's ``type_key`` is its type folded in Python (``graph_type_key``),
exactly what the move wrote one type at a time before; it is now written in
one pass over the table, however many types the graph holds.
"""

from __future__ import annotations

import uuid

import pytest

from docsgpt.graphrag.store import NODE_KEY_INDEX, GraphStore, graph_type_key

TYPES = [
    None, "", "Person", "PERSON", "per son", "Org-Unit_2", "---", " ", "Компания", "компания", "Ком-пания",
    "人物", "人 物", "it's", "100%", "a_b", "Straße", "ǅ",
]


class _CountingCursor:
    """A cursor recording how many times the move scanned and rewrote ``graph_nodes`` rows."""

    def __init__(self, cursor):
        self._c = cursor
        self.updates = 0
        self.scans = 0

    def execute(self, query, params=None):
        statement = query.lstrip().upper() if isinstance(query, str) else ""
        if statement.startswith("UPDATE GRAPH_NODES"):
            self.updates += 1
        if statement.startswith("SELECT DISTINCT TYPE FROM GRAPH_NODES"):
            self.scans += 1
        return self._c.execute(query, params)

    def __getattr__(self, name):
        return getattr(self._c, name)


def _legacy_graph(conn, extra_types: int = 0) -> None:
    """A graph_nodes table as written before the type key, each type on several nodes."""
    conn.execute(
        """
        CREATE TABLE graph_nodes (
            id UUID PRIMARY KEY, source_id UUID NOT NULL, name TEXT, normalized_name TEXT, type TEXT,
            description TEXT, degree INT DEFAULT 0, doc_freq INT DEFAULT 0,
            UNIQUE (source_id, normalized_name)
        );
        """
    )
    types = TYPES + [f"Type {i}" for i in range(extra_types)]
    sources = [str(uuid.uuid4()) for _ in range(3)]
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO graph_nodes (id, source_id, name, normalized_name, type) VALUES (%s, %s, %s, %s, %s);",
            [
                (str(uuid.uuid4()), source, f"n{index}", f"n{index}", type_)
                for index, type_ in enumerate(types)
                for source in sources
            ],
        )


@pytest.mark.integration
def test_every_node_gets_the_key_its_type_folds_to(postgresql):
    _legacy_graph(postgresql)
    cursor = _CountingCursor(postgresql.cursor())

    GraphStore._migrate_node_key(cursor)

    rows = postgresql.execute("SELECT type, type_key FROM graph_nodes;").fetchall()
    assert len(rows) == 3 * len(TYPES)
    assert all(key == graph_type_key(type_) for type_, key in rows), [
        row for row in rows if row[1] != graph_type_key(row[0])
    ]
    # NULL and the types folding to nothing share the empty key; spellings of one type share theirs.
    assert {key for type_, key in rows if type_ in (None, "", "---", " ")} == {""}
    assert {key for type_, key in rows if type_ in ("Person", "PERSON", "per son")} == {"person"}
    nullable = postgresql.execute(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = 'graph_nodes' AND column_name = 'type_key';"
    ).fetchone()[0]
    assert nullable == "NO"
    assert postgresql.execute("SELECT to_regclass(%s) IS NOT NULL;", (NODE_KEY_INDEX,)).fetchone()[0]


@pytest.mark.integration
def test_the_move_is_one_pass_however_many_types_the_graph_has(postgresql):
    _legacy_graph(postgresql, extra_types=200)
    cursor = _CountingCursor(postgresql.cursor())

    GraphStore._migrate_node_key(cursor)

    assert cursor.updates == 1
    assert postgresql.execute("SELECT count(*) FROM graph_nodes WHERE type_key = 'type7';").fetchone()[0] == 3


@pytest.mark.integration
def test_a_moved_graph_is_left_alone(postgresql):
    _legacy_graph(postgresql)
    GraphStore._migrate_node_key(postgresql.cursor())
    postgresql.execute("UPDATE graph_nodes SET type_key = 'kept' WHERE type IS NULL;")
    cursor = _CountingCursor(postgresql.cursor())

    GraphStore._migrate_node_key(cursor)

    assert cursor.updates == 0
    assert cursor.scans == 0
    assert postgresql.execute("SELECT count(*) FROM graph_nodes WHERE type_key = 'kept';").fetchone()[0] == 3

