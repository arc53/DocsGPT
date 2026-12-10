"""Repository for ``source_documents``: the original documents a source holds, one row per document.

Rows are written by id, derived from the source and the document's key
(``docsgpt.storage.db.document_identity.document_id``), so a writer never
reads a row first and a retry writes the same one. The catalog follows the
index (decision D39):

* A file-by-file sync writes a document's row after its chunks are stored
  (:meth:`SourceDocumentsRepository.upsert`) and deletes it after they are
  deleted (:meth:`SourceDocumentsRepository.delete_keys`). A crash between
  the two leaves chunks without a row, read as legacy, never a row without
  chunks.
* A full rebuild keeps the rows of its documents pending (in memory, beside
  the chunks it embeds) and makes them current in the step that swaps the
  rebuilt index in: :meth:`SourceDocumentsRepository.replace_for_source`, or
  :func:`replace_statements` run on the vector store's own connection inside
  the swap transaction (pgvector sharing the catalog's database, see
  ``docsgpt.vectorstore.staged_rebuild.promote_staged_index``). A rebuild
  that fails never gets there, so the previous rows stay with the previous index.

The write statements are plain driver SQL (``%(name)s`` parameters) so the
same text runs through SQLAlchemy and on a raw psycopg cursor.
"""

from __future__ import annotations

import datetime
import json
import uuid
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.document_identity import DocumentRecord, document_id
from docsgpt.storage.db.serialization import PGNativeJSONEncoder

#: Record fields a writer sets, and their types in the JSON record set a write sends.
_RECORD_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("id", "uuid"),
    ("doc_key", "text"),
    ("upstream_id", "text"),
    ("path", "text"),
    ("filename", "text"),
    ("title", "text"),
    ("url", "text"),
    ("media_type", "text"),
    ("content_hash", "text"),
    ("version", "text"),
    ("origin_created_at", "timestamptz"),
    ("origin_modified_at", "timestamptz"),
    ("author", "text"),
    ("fetched_at", "timestamptz"),
    ("parse", "jsonb"),
)
_NAMES = ", ".join(name for name, _ in _RECORD_COLUMNS)

# Rows for a source that is gone are not written (the join finds no source).
# A write is the document's content stored again: its fetch failures end.
# ``indexed_at`` is when the document's current revision was indexed: it moves
# when the content hash or the upstream version changes (or a row has neither,
# so a write can't be told from a new revision), never on a write of the same
# revision (a new title, refreshed facts). A record that indexed nothing
# (``DocumentRecord.indexed`` false) never moves it, and its new row has none.
# The id stays either way.
_UPSERT_SQL = f"""
INSERT INTO source_documents (source_id, {_NAMES}, indexed_at)
SELECT s.id, {", ".join(f"r.{name}" for name, _ in _RECORD_COLUMNS)}, CASE WHEN r.indexed THEN now() END
FROM sources s
CROSS JOIN jsonb_to_recordset(CAST(%(rows)s AS jsonb))
    AS r({", ".join(f"{name} {kind}" for name, kind in _RECORD_COLUMNS)}, indexed boolean)
WHERE s.id = CAST(%(source_id)s AS uuid)
ON CONFLICT (id) DO UPDATE SET
    {", ".join(f"{name} = EXCLUDED.{name}" for name, _ in _RECORD_COLUMNS if name != "id")},
    indexed_at = CASE
        WHEN EXCLUDED.indexed_at IS NULL THEN source_documents.indexed_at
        WHEN source_documents.indexed_at IS NULL
          OR (source_documents.content_hash IS NULL AND source_documents.version IS NULL)
          OR source_documents.content_hash IS DISTINCT FROM EXCLUDED.content_hash
          OR source_documents.version IS DISTINCT FROM EXCLUDED.version
        THEN EXCLUDED.indexed_at
        ELSE source_documents.indexed_at
    END,
    fetch_failures = 0,
    last_fetch_error = NULL,
    fetch_failing_since = NULL
"""

#: What a move, a rename or a new link changes: where the document is and what it is called.
_LOCATION_COLUMNS = ("upstream_id", "path", "filename", "title", "url")
#: The upstream facts a listing gives without the content being read again: written when the record names
#: them, kept otherwise (a listing-driven refresh of an unchanged file, M06b).
_LISTED_FACT_COLUMNS = ("media_type", "version", "origin_created_at", "origin_modified_at", "author")

# The document's content was not stored again: its hash, fetch and index
# times and fetch failures stay, as do the facts the record leaves out. A
# document without a row gains one, with no ``indexed_at``: nothing was indexed.
_RELOCATE_SQL = f"""
INSERT INTO source_documents (source_id, {_NAMES})
SELECT s.id, {", ".join(f"r.{name}" for name, _ in _RECORD_COLUMNS)}
FROM sources s
CROSS JOIN jsonb_to_recordset(CAST(%(rows)s AS jsonb))
    AS r({", ".join(f"{name} {kind}" for name, kind in _RECORD_COLUMNS)})
WHERE s.id = CAST(%(source_id)s AS uuid)
ON CONFLICT (id) DO UPDATE SET
    {", ".join(f"{name} = EXCLUDED.{name}" for name in _LOCATION_COLUMNS)},
    {", ".join(f"{name} = COALESCE(EXCLUDED.{name}, source_documents.{name})" for name in _LISTED_FACT_COLUMNS)}
"""

# The stamp pass's catalog repair: the rows follow chunks a job stored and
# whose catalog write failed, so the hash its plan read beside them (an
# upload's tree hash, a manifest's) is the content indexed now. A row whose
# hash that changes loses its index date: it was the older revision's, and
# when the chunks' one was indexed is not known.
_RELOCATE_REFRESH_HASH_SQL = _RELOCATE_SQL.rstrip() + """,
    content_hash = COALESCE(EXCLUDED.content_hash, source_documents.content_hash),
    indexed_at = CASE
        WHEN source_documents.content_hash IS NOT NULL AND EXCLUDED.content_hash IS NOT NULL
          AND source_documents.content_hash <> EXCLUDED.content_hash
        THEN NULL
        ELSE source_documents.indexed_at
    END
"""

# D1: each failing document's count of failed syncs in a row, found by its
# path (a remote row's ``path`` is its file's tree path); every other row of
# the source that still shows failures is cleared.
_FETCH_FAILURES_SQL = """
WITH failing AS (
    SELECT * FROM jsonb_to_recordset(CAST(%(rows)s AS jsonb))
        AS f(path text, failures int, error text, since timestamptz)
)
UPDATE source_documents d SET
    fetch_failures = COALESCE(f.failures, 0),
    last_fetch_error = f.error,
    fetch_failing_since = f.since
FROM source_documents cur
LEFT JOIN failing f ON f.path = cur.path
WHERE d.id = cur.id
  AND cur.source_id = CAST(%(source_id)s AS uuid)
  AND (f.path IS NOT NULL OR cur.fetch_failures > 0 OR cur.last_fetch_error IS NOT NULL)
"""

# A write of the whole catalog ends a repair a failed write asked for
# (``SourcesRepository.request_documents_repair``): the rows match the index again.
_END_REPAIR_SQL = """
UPDATE sources SET metadata = metadata #- '{documents_stamped,repair}'
WHERE id = CAST(%(source_id)s AS uuid) AND metadata -> 'documents_stamped' ->> 'repair' = 'true'
"""

# ... and says how many of the index's chunks carry no identity: merged into
# the stamp pass's mark, whose other keys (a job's ``writing``) stay.
_MARK_WRITTEN_SQL = """
UPDATE sources SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{documents_stamped}',
    CASE WHEN jsonb_typeof(metadata -> 'documents_stamped') = 'object'
    THEN metadata -> 'documents_stamped' ELSE '{}'::jsonb END || CAST(%(mark)s AS jsonb))
WHERE id = CAST(%(source_id)s AS uuid)
"""

_PRUNE_SQL = """
DELETE FROM source_documents
WHERE source_id = CAST(%(source_id)s AS uuid)
  AND id NOT IN (SELECT CAST(r ->> 'id' AS uuid) FROM jsonb_array_elements(CAST(%(rows)s AS jsonb)) AS r)
"""


def _rows_json(source_id: Any, records: Iterable[DocumentRecord]) -> str:
    """The records as the JSON record set the write statements read, one per key (the last wins)."""
    rows: Dict[str, Dict[str, Any]] = {}
    for record in records:
        row = {name: getattr(record, name, None) for name, _ in _RECORD_COLUMNS if name != "id"}
        row["id"] = str(document_id(source_id, record.doc_key))
        row["indexed"] = bool(getattr(record, "indexed", True))
        rows[record.doc_key] = row
    return json.dumps(list(rows.values()), cls=PGNativeJSONEncoder)


def upsert_statement(source_id: Any, records: Sequence[DocumentRecord]) -> Tuple[str, Dict[str, Any]]:
    """The statement that writes ``records`` as the current rows of their documents.

    Args:
        source_id: The source (never a staging id).
        records: The documents' rows.

    Returns:
        ``(sql, params)`` in the driver's ``%(name)s`` style.
    """
    return _UPSERT_SQL, {"source_id": str(uuid.UUID(str(source_id))), "rows": _rows_json(source_id, records)}


def _written_mark(legacy: int) -> Dict[str, Any]:
    """What a whole catalog write merges into the source's stamp mark (``documents_stamped``).

    With every chunk carrying identity the pass has nothing left to do: the
    mark is finished at its version, so a document filter trusts the catalog
    at once. Otherwise only the count changes: a source the pass never
    finished is still visited, to stamp what its rules can recover.
    """
    from docsgpt.parser.document_stamp import STAMP_VERSION

    if legacy:
        return {"legacy": int(legacy)}
    return {
        "version": STAMP_VERSION, "done": True, "legacy": 0,
        "at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def replace_statements(
    source_id: Any, records: Sequence[DocumentRecord], legacy: Optional[int] = None,
) -> List[Tuple[str, Dict[str, Any]]]:
    """The statements that make ``records`` the source's whole catalog: write them, delete every other row.

    Run in one transaction: the swap of a rebuilt index, so the catalog
    changes with the index. Plain driver SQL, for a raw psycopg cursor as
    much as for :meth:`SourceDocumentsRepository.replace_for_source`.

    Args:
        source_id: The source (never a staging id).
        records: Every document the rebuilt index holds.
        legacy: How many of the index's chunks carry no document identity
            (``document_identity.legacy_chunk_count``), recorded on the
            source's stamp mark; ``None`` leaves the mark alone.

    Returns:
        ``[(sql, params), ...]``: the delete of the rows not in ``records``, their write, then the end of
        any repair the source's catalog was marked for, and the count on its mark.
    """
    sql, params = upsert_statement(source_id, records)
    prune = (_PRUNE_SQL, {"source_id": params["source_id"], "rows": params["rows"]})
    ends = [(_END_REPAIR_SQL, {"source_id": params["source_id"]})]
    if legacy is not None:
        ends.append((_MARK_WRITTEN_SQL, {"source_id": params["source_id"], "mark": json.dumps(_written_mark(legacy))}))
    return [prune, (sql, params), *ends] if records else [prune, *ends]


class SourceDocumentsRepository:
    """Read/write helpers for ``source_documents``."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def upsert(self, source_id: Any, records: Sequence[DocumentRecord]) -> int:
        """Write ``records`` as the current rows of their documents (a file-by-file write, after their chunks).

        Args:
            source_id: The source.
            records: The documents' rows; a key given twice is written once, the last one. A record whose
                ``indexed`` is false keeps its row's ``indexed_at`` (none for a row it creates).

        Returns:
            How many rows were written: none when the source is gone.
        """
        if not records:
            return 0
        sql, params = upsert_statement(source_id, records)
        return self._conn.exec_driver_sql(sql, params).rowcount

    def relocate(self, source_id: Any, records: Sequence[DocumentRecord], *, refresh_hash: bool = False) -> int:
        """Write where documents now are and what they are called, after their chunks' metadata was rewritten.

        For a file that moved, was renamed or got a new link upstream without
        new content, or whose listing says more about it than its row holds
        (M06b): ``upstream_id``, ``path``, ``filename``, ``title`` and ``url``
        change, and so do the listed facts (``media_type``, ``version``, origin
        dates, ``author``) the records name; the hash, the facts they leave
        out, fetch and index times and fetch failures stay. A document without
        a row gains one, without ``indexed_at`` (the stamp pass's catalog
        repair writes its rows here too).

        Args:
            source_id: The source.
            records: The documents' rows; a key given twice is written once, the last one.
            refresh_hash: Write the hash a record names too (the catalog
                repair, whose rows follow chunks stored after the row's hash
                was written); a row whose hash that changes loses its
                ``indexed_at``.

        Returns:
            How many rows were written: none when the source is gone.
        """
        if not records:
            return 0
        params = {"source_id": str(uuid.UUID(str(source_id))), "rows": _rows_json(source_id, records)}
        sql = _RELOCATE_REFRESH_HASH_SQL if refresh_hash else _RELOCATE_SQL
        return self._conn.exec_driver_sql(sql, params).rowcount

    def touch_indexed_at(self, source_id: Any, doc_id: Any) -> int:
        """Set a document's ``indexed_at`` to now: its text in the index was changed by hand (the chunk API).

        Nothing else of the row changes: its hash stays the upstream content's,
        so the next sync still tells a new revision by it.

        Args:
            source_id: The source.
            doc_id: The document; anything but a UUID, or a document of another source, matches nothing.

        Returns:
            How many rows were written.
        """
        if not looks_like_uuid(doc_id):
            return 0
        return self._conn.execute(
            text(
                "UPDATE source_documents SET indexed_at = now() "
                "WHERE id = CAST(:id AS uuid) AND source_id = CAST(:source_id AS uuid)"
            ),
            {"id": str(doc_id), "source_id": str(source_id)},
        ).rowcount

    def record_fetch_failures(self, source_id: Any, failing: Mapping[str, Tuple[int, str, Any]]) -> int:
        """Write each failing document's failed syncs in a row and clear the rest (D1).

        Mirrors the sync's per-path count (``sources.metadata.fetch_failures``)
        onto the rows, so a document's own record says it could not be
        fetched. Nothing else on a row changes.

        Args:
            source_id: The source.
            failing: ``{path: (failures, error, since)}`` of the paths this
                sync kept because their fetch failed; ``since`` is when the
                run of failures began.

        Returns:
            How many rows were written (failing ones, and ones cleared).
        """
        rows = [
            {"path": path, "failures": int(failures), "error": (error or "")[:300] or None, "since": since}
            for path, (failures, error, since) in failing.items()
        ]
        params = {
            "source_id": str(uuid.UUID(str(source_id))),
            "rows": json.dumps(rows, cls=PGNativeJSONEncoder),
        }
        return self._conn.exec_driver_sql(_FETCH_FAILURES_SQL, params).rowcount

    def failing_for_source(self, source_id: Any) -> List[Dict[str, Any]]:
        """The source's documents whose last fetches failed, by path (D1)."""
        result = self._conn.execute(
            text(
                "SELECT * FROM source_documents "
                "WHERE source_id = CAST(:source_id AS uuid) AND fetch_failures > 0 ORDER BY path, doc_key"
            ),
            {"source_id": str(source_id)},
        )
        return [row_to_dict(row) for row in result.fetchall()]

    def replace_for_source(
        self, source_id: Any, records: Sequence[DocumentRecord], legacy: Optional[int] = None,
    ) -> Tuple[int, int]:
        """Make ``records`` the source's whole catalog (a rebuild, in the step that swaps its index in).

        Args:
            source_id: The source.
            records: Every document the rebuilt index holds.
            legacy: How many of its chunks carry no document identity, for
                the source's stamp mark (:func:`replace_statements`).

        Returns:
            ``(written, removed)``.
        """
        prune, *rest = replace_statements(source_id, records, legacy)
        removed = self._conn.exec_driver_sql(*prune).rowcount
        written = self._conn.exec_driver_sql(*rest[0]).rowcount if records else 0
        for statement in rest[1 if records else 0:]:
            self._conn.exec_driver_sql(*statement)
        return written, removed

    def delete_keys(self, source_id: Any, doc_keys: Iterable[str]) -> int:
        """Delete the rows of the documents ``doc_keys`` (after their chunks are deleted).

        Returns:
            How many rows went.
        """
        keys = sorted({key for key in doc_keys if isinstance(key, str) and key})
        if not keys:
            return 0
        # Found by their derived ids (the primary key): the key index is over a hash of the key.
        return self._conn.execute(
            text(
                "DELETE FROM source_documents WHERE id = ANY(CAST(:ids AS uuid[])) "
                "AND source_id = CAST(:source_id AS uuid) AND doc_key = ANY(:keys)"
            ),
            {"source_id": str(source_id), "keys": keys, "ids": [str(document_id(source_id, key)) for key in keys]},
        ).rowcount

    def prune(self, source_id: Any, keep_keys: Iterable[str]) -> int:
        """Delete every row of the source but the documents ``keep_keys`` (after the others' chunks are deleted).

        Returns:
            How many rows went.
        """
        keys = sorted({key for key in keep_keys if isinstance(key, str) and key})
        return self._conn.execute(
            text(
                "DELETE FROM source_documents "
                "WHERE source_id = CAST(:source_id AS uuid) AND NOT (doc_key = ANY(:keys))"
            ),
            {"source_id": str(source_id), "keys": keys},
        ).rowcount

    def delete_ids(self, source_id: Any, doc_ids: Iterable[Any]) -> int:
        """Delete the rows of the documents ``doc_ids`` of the source; ids that are no UUID match nothing.

        Returns:
            How many rows went.
        """
        ids = sorted({str(doc_id) for doc_id in doc_ids if looks_like_uuid(doc_id)})
        if not ids:
            return 0
        return self._conn.execute(
            text(
                "DELETE FROM source_documents "
                "WHERE source_id = CAST(:source_id AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"source_id": str(source_id), "ids": ids},
        ).rowcount

    def delete_for_source(self, source_id: Any) -> int:
        """Delete every row of the source (deleting the source does this too, by cascade).

        Returns:
            How many rows went.
        """
        return self._conn.execute(
            text("DELETE FROM source_documents WHERE source_id = CAST(:source_id AS uuid)"),
            {"source_id": str(source_id)},
        ).rowcount

    def list_for_source(self, source_id: Any) -> List[Dict[str, Any]]:
        """Every row of the source, by key."""
        result = self._conn.execute(
            text("SELECT * FROM source_documents WHERE source_id = CAST(:source_id AS uuid) ORDER BY doc_key"),
            {"source_id": str(source_id)},
        )
        return [row_to_dict(row) for row in result.fetchall()]

    def count_for_source(self, source_id: Any) -> int:
        """How many documents the source's catalog holds."""
        return int(self._conn.execute(
            text("SELECT count(*) FROM source_documents WHERE source_id = CAST(:source_id AS uuid)"),
            {"source_id": str(source_id)},
        ).scalar() or 0)

    def get(self, source_id: Any, doc_id: Any) -> Optional[Dict[str, Any]]:
        """The row of document ``doc_id`` when it belongs to the source, else ``None``."""
        if not looks_like_uuid(doc_id):
            return None
        row = self._conn.execute(
            text(
                "SELECT * FROM source_documents "
                "WHERE id = CAST(:id AS uuid) AND source_id = CAST(:source_id AS uuid)"
            ),
            {"id": str(doc_id), "source_id": str(source_id)},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def titles(self, source_id: Any, doc_ids: Iterable[Any]) -> Dict[str, str]:
        """The name each of the source's documents goes by: its title, else its file name.

        Args:
            source_id: The source.
            doc_ids: Document ids; anything but a UUID is skipped.

        Returns:
            ``{doc id: name}``; a document the catalog doesn't hold, or with
            neither, is left out.
        """
        ids = sorted({str(uuid.UUID(str(d))) for d in doc_ids if looks_like_uuid(d)})
        if not ids:
            return {}
        result = self._conn.execute(
            text(
                "SELECT id::text, COALESCE(NULLIF(btrim(title), ''), NULLIF(btrim(filename), '')) "
                "FROM source_documents WHERE source_id = CAST(:source_id AS uuid) "
                "AND id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"source_id": str(source_id), "ids": ids},
        )
        return {row[0]: row[1] for row in result.fetchall() if row[1]}

    def get_by_key(self, source_id: Any, doc_key: str) -> Optional[Dict[str, Any]]:
        """The row of the source's document ``doc_key``, or ``None``."""
        if not isinstance(doc_key, str) or not doc_key:
            return None
        row = self._conn.execute(
            text(
                "SELECT * FROM source_documents WHERE id = CAST(:id AS uuid) "
                "AND source_id = CAST(:source_id AS uuid) AND doc_key = :key"
            ),
            {"id": str(document_id(source_id, doc_key)), "source_id": str(source_id), "key": doc_key},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def get_by_path(self, source_id: Any, path: str) -> Optional[Dict[str, Any]]:
        """The row of the source's document at ``path`` (the first by key when several share it), or ``None``."""
        if not isinstance(path, str) or not path:
            return None
        row = self._conn.execute(
            text(
                "SELECT * FROM source_documents WHERE source_id = CAST(:source_id AS uuid) AND path = :path "
                "ORDER BY doc_key LIMIT 1"
            ),
            {"source_id": str(source_id), "path": path},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def rows_at_path(self, source_id: Any, path: str, limit: int = 2) -> List[Dict[str, Any]]:
        """The rows of the source's documents at ``path``, by key: two files of one name in one folder share it.

        Args:
            source_id: The source.
            path: The document path.
            limit: At most this many rows (2 tells one document from several).

        Returns:
            The rows, first by key; none for a blank path.
        """
        if not isinstance(path, str) or not path:
            return []
        result = self._conn.execute(
            text(
                "SELECT * FROM source_documents WHERE source_id = CAST(:source_id AS uuid) AND path = :path "
                "ORDER BY doc_key LIMIT :limit"
            ),
            {"source_id": str(source_id), "path": path, "limit": int(limit)},
        )
        return [row_to_dict(row) for row in result.fetchall()]

    def has_rows(self, source_id: Any) -> bool:
        """Whether the source's catalog holds any document (one index probe, not a count)."""
        return bool(self._conn.execute(
            text("SELECT EXISTS (SELECT 1 FROM source_documents WHERE source_id = CAST(:source_id AS uuid))"),
            {"source_id": str(source_id)},
        ).scalar())
