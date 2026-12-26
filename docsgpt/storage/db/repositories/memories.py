"""Repository for the ``memories`` table.

Covers the operations in ``docsgpt/agents/tools/memory.py``:
- upsert (create/overwrite file)
- find by path (view file)
- find by path prefix (view directory, regex scan)
- delete by path / path prefix
- rename (update path)
- search (rank files against a plain-language query)
"""

from __future__ import annotations

import re
from typing import Optional

from sqlalchemy import Connection, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.types import Text

from docsgpt.storage.db.base_repository import like_escape, row_to_dict


#: Characters of a file that are searched and read back: ``to_tsvector`` refuses more than 1 MB.
SEARCH_CONTENT_CHARS = 100_000
#: Most terms of a query that are matched.
MAX_SEARCH_TERMS = 24

#: Scripts written without spaces between words (Kana, CJK ideographs, Thai): PostgreSQL's parser reads a whole
#: run of them as one word, so they are matched by pairs of characters instead.
_UNSPACED = re.compile("[\u0e00-\u0e7f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+")
_WORD = re.compile(r"\w+")


def search_terms(query: str) -> tuple[list[str], list[str]]:
    """What a query is matched by: its words, and the character pairs of its unspaced scripts.

    Args:
        query: The plain-language query.

    Returns:
        ``(words, pairs)``, each lowercased, without repeats and capped at :data:`MAX_SEARCH_TERMS`.
    """
    lowered = (query or "").lower()
    pairs: list[str] = []
    for run in _UNSPACED.findall(lowered):
        pairs.extend([run] if len(run) < 3 else [run[i:i + 2] for i in range(len(run) - 1)])
    words = _WORD.findall(_UNSPACED.sub(" ", lowered).replace("_", " "))
    return list(dict.fromkeys(words))[:MAX_SEARCH_TERMS], list(dict.fromkeys(pairs))[:MAX_SEARCH_TERMS]


class MemoriesRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def upsert(self, user_id: str, tool_id: str, path: str, content: str) -> dict:
        result = self._conn.execute(
            text(
                """
                INSERT INTO memories (user_id, tool_id, path, content)
                VALUES (:user_id, CAST(:tool_id AS uuid), :path, :content)
                ON CONFLICT (user_id, tool_id, path)
                DO UPDATE SET content = EXCLUDED.content, updated_at = now()
                RETURNING *
                """
            ),
            {"user_id": user_id, "tool_id": tool_id, "path": path, "content": content},
        )
        return row_to_dict(result.fetchone())

    def insert_new(self, user_id: str, tool_id: str, path: str, content: str) -> bool:
        """Create a file; False, changing nothing, when the path is already taken."""
        result = self._conn.execute(
            text(
                """
                INSERT INTO memories (user_id, tool_id, path, content)
                VALUES (:user_id, CAST(:tool_id AS uuid), :path, :content)
                ON CONFLICT (user_id, tool_id, path) DO NOTHING
                """
            ),
            {"user_id": user_id, "tool_id": tool_id, "path": path, "content": content},
        )
        return result.rowcount > 0

    def get_by_path(self, user_id: str, tool_id: str, path: str, *, for_update: bool = False) -> Optional[dict]:
        """Fetch one file.

        Args:
            user_id: The memory's owner.
            tool_id: The Memory tool it belongs to.
            path: The file's path.
            for_update: Lock the row until the transaction ends, for a caller that writes back what it read.

        Returns:
            The row, or None.
        """
        result = self._conn.execute(
            text(
                "SELECT * FROM memories WHERE user_id = :user_id "
                "AND tool_id = CAST(:tool_id AS uuid) AND path = :path" + (" FOR UPDATE" if for_update else "")
            ),
            {"user_id": user_id, "tool_id": tool_id, "path": path},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def list_by_prefix(self, user_id: str, tool_id: str, prefix: str) -> list[dict]:
        result = self._conn.execute(
            text(
                "SELECT * FROM memories WHERE user_id = :user_id "
                "AND tool_id = CAST(:tool_id AS uuid) AND path LIKE :prefix ESCAPE '\\'"
            ),
            {"user_id": user_id, "tool_id": tool_id, "prefix": like_escape(prefix) + "%"},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def list_recent(self, user_id: str, tool_id: str, *, limit: int) -> list[dict]:
        """One tool's files, the last changed first, their content cut to :data:`SEARCH_CONTENT_CHARS`."""
        result = self._conn.execute(
            text(
                "SELECT path, left(content, :chars) AS content, updated_at FROM memories "
                "WHERE user_id = :user_id AND tool_id = CAST(:tool_id AS uuid) "
                "ORDER BY updated_at DESC, path LIMIT :limit"
            ),
            {"user_id": user_id, "tool_id": tool_id, "chars": SEARCH_CONTENT_CHARS, "limit": int(limit)},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def search(self, user_id: str, tool_id: str, query: str, *, limit: int = 5) -> list[dict]:
        """Rank one tool's files against a plain-language query, best first.

        PostgreSQL full-text search over the path and the content, any word
        of the query counting: as written (``simple``, by prefix, for every
        language) and stemmed without stop words (``english``). A word that
        English drops as a stop word only counts when the query has no other.
        Unspaced scripts are matched by character pairs.

        Args:
            user_id: The memory's owner.
            tool_id: The Memory tool searched; no other tool's files are read.
            query: What to look for.
            limit: Most files to return.

        Returns:
            Rows with ``path``, ``content`` (its first :data:`SEARCH_CONTENT_CHARS`), ``updated_at`` and
            ``score``; empty when nothing matches or the query has no words.
        """
        words, pairs = search_terms(query)
        if not words and not pairs:
            return []
        statement = text(
            """
            WITH terms AS (
                SELECT word, plainto_tsquery('english', word)::text = '' AS stop
                FROM unnest(CAST(:words AS text[])) AS word
            ),
            kept AS (
                SELECT word FROM terms WHERE NOT stop OR NOT EXISTS (SELECT 1 FROM terms WHERE NOT stop)
            ),
            query AS (
                SELECT CAST(COALESCE((SELECT string_agg(quote_literal(word) || ':*', ' | ') FROM kept), '') AS tsquery)
                           AS plain,
                       CAST(replace(plainto_tsquery('english', COALESCE((SELECT string_agg(word, ' ') FROM kept), ''))
                           ::text, '&', '|') AS tsquery) AS stemmed
            ),
            files AS (
                SELECT path, left(content, :chars) AS content, updated_at,
                       translate(path, '/._-', '    ') || ' ' || left(content, :chars) AS body
                FROM memories
                WHERE user_id = :user_id AND tool_id = CAST(:tool_id AS uuid)
            ),
            scored AS (
                SELECT f.path, f.content, f.updated_at,
                       ts_rank(to_tsvector('simple', f.body), q.plain, 1)
                       + ts_rank(to_tsvector('english', f.body), q.stemmed, 1)
                       + (SELECT count(*) FROM unnest(CAST(:pairs AS text[])) AS pair
                          WHERE position(pair IN lower(f.body)) > 0)::real
                         / GREATEST(cardinality(CAST(:pairs AS text[])), 1) AS score
                FROM files f CROSS JOIN query q
            )
            SELECT path, content, updated_at, score FROM scored
            WHERE score > 0
            ORDER BY score DESC, updated_at DESC, path
            LIMIT :limit
            """
        ).bindparams(bindparam("words", type_=ARRAY(Text)), bindparam("pairs", type_=ARRAY(Text)))
        result = self._conn.execute(
            statement,
            {
                "user_id": user_id, "tool_id": tool_id, "words": words, "pairs": pairs,
                "chars": SEARCH_CONTENT_CHARS, "limit": max(1, int(limit)),
            },
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def delete_by_path(self, user_id: str, tool_id: str, path: str) -> int:
        result = self._conn.execute(
            text(
                "DELETE FROM memories WHERE user_id = :user_id "
                "AND tool_id = CAST(:tool_id AS uuid) AND path = :path"
            ),
            {"user_id": user_id, "tool_id": tool_id, "path": path},
        )
        return result.rowcount

    def delete_by_prefix(self, user_id: str, tool_id: str, prefix: str) -> int:
        result = self._conn.execute(
            text(
                "DELETE FROM memories WHERE user_id = :user_id "
                "AND tool_id = CAST(:tool_id AS uuid) AND path LIKE :prefix ESCAPE '\\'"
            ),
            {"user_id": user_id, "tool_id": tool_id, "prefix": like_escape(prefix) + "%"},
        )
        return result.rowcount

    def delete_all(self, user_id: str, tool_id: str) -> int:
        result = self._conn.execute(
            text(
                "DELETE FROM memories WHERE user_id = :user_id AND tool_id = CAST(:tool_id AS uuid)"
            ),
            {"user_id": user_id, "tool_id": tool_id},
        )
        return result.rowcount

    def delete_orphans(self, keep_tool_ids: Optional[list[str]] = None) -> int:
        """Delete memories whose tool_id has no user_tools row, except keep_tool_ids."""
        keep = [str(tid) for tid in (keep_tool_ids or [])]
        result = self._conn.execute(
            text(
                """
                DELETE FROM memories
                WHERE tool_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM user_tools u WHERE u.id = memories.tool_id
                  )
                  AND NOT (tool_id = ANY(CAST(:keep AS uuid[])))
                """
            ),
            {"keep": keep},
        )
        return result.rowcount

    def update_path(self, user_id: str, tool_id: str, old_path: str, new_path: str) -> bool:
        result = self._conn.execute(
            text(
                "UPDATE memories SET path = :new_path, updated_at = now() "
                "WHERE user_id = :user_id AND tool_id = CAST(:tool_id AS uuid) AND path = :old_path"
            ),
            {"user_id": user_id, "tool_id": tool_id, "old_path": old_path, "new_path": new_path},
        )
        return result.rowcount > 0
