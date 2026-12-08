"""Repository for the ``wiki_pages`` table.

Authoritative, source-scoped storage for an LLM-editable wiki source. Mirrors
``MemoriesRepository`` but is keyed on ``source_id`` (not ``user_id``/``tool_id``)
and adds wiki-specific semantics: ``content_hash`` short-circuit on identical
writes, a monotonically increasing ``version``, and an ``embed_status`` setter
driving the async per-page re-embed.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Optional

from sqlalchemy import Connection, text

from docsgpt.storage.db.base_repository import like_escape, row_to_dict
from docsgpt.utils import num_tokens_from_string


class WikiPageConflict(Exception):
    """Raised when a version-checked upsert loses an optimistic-lock race."""


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def wiki_reembed_key(page: dict) -> str:
    """The idempotency key of a page's re-embed: ``reembed-wiki:{page_id}:{version}:{path}``.

    Every write and every rename bumps the version, so each change gets its
    own key (an edit reverted within the dedup window is not skipped as done),
    while a broker redelivery of the same change is still deduplicated.

    Args:
        page: The page row as written.

    Returns:
        The key.
    """
    return f"reembed-wiki:{page['id']}:{page['version']}:{page['path']}"


def wiki_purge_key(source_id: str, path: str) -> str:
    """A key unique to one purge dispatch of ``path``, so a purge never hits the dedup cache.

    A purge removes the chunks of a page that is gone or moved; replaying an
    earlier run's cached result would leave them searchable.

    Args:
        source_id: The wiki source.
        path: The path whose chunks are purged.

    Returns:
        The key.
    """
    return f"purge-wiki:{source_id}:{path}:{uuid.uuid4().hex}"



class WikiPagesRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def upsert(
        self,
        source_id: str,
        path: str,
        content: str,
        title: Optional[str] = None,
        updated_by: Optional[str] = None,
        updated_via: Optional[str] = None,
        expected_version: Optional[int] = None,
        expected_id: Optional[str] = None,
    ) -> dict:
        """Create or overwrite a page.

        Short-circuits (no write, returns the row unchanged) when an existing
        page already has the same ``content_hash`` and the same title (or no
        title is given). Otherwise inserts, or on conflict updates
        content/title/hash/updated_by, bumps ``version``, and resets
        ``embed_status`` to ``pending``. A title-only change is a write: the
        title is in every chunk's metadata, so the page re-embeds.

        When ``expected_version`` is given, the update on an existing row is
        conditional on its ``version`` still matching; a concurrent write that
        changed the version causes zero rows to update and raises
        :class:`WikiPageConflict` so the caller can re-read and retry. A
        missing row is a conflict too: the page read was deleted since, and a
        versioned write doesn't recreate it. ``expected_version=0`` is
        create-only: it inserts a missing page and raises the conflict when the
        path holds one (a page recreated after the writer saw it gone). With
        ``expected_id`` too, the row must also be the one the writer read: a
        page deleted and recreated at the path starts at version 1 again.

        Args:
            source_id: The wiki source.
            path: The page path.
            content: The page's Markdown.
            title: The page title; ``None`` keeps an existing page's title.
            updated_by: Who wrote it.
            updated_via: The channel (``human`` or ``agent``).
            expected_version: The version the writer last read, ``0`` to
                create a missing page only, or ``None``.
            expected_id: The id of the row the writer read, or ``None`` to
                check the version alone.

        Returns:
            The page row as written (or unchanged).

        Raises:
            WikiPageConflict: ``expected_version`` (or ``expected_id``) no
                longer matches, the page no longer exists, or (create-only)
                the page exists.
        """
        content_hash = _content_hash(content)

        existing = self.get_by_path(source_id, path)
        if (
            existing is not None
            and existing.get("content_hash") == content_hash
            and (title is None or title == existing.get("title"))
        ):
            return existing

        params = {
            "source_id": source_id,
            "path": path,
            "title": title,
            "content": content,
            "token_count": num_tokens_from_string(content),
            "content_hash": content_hash,
            "updated_by": updated_by,
            "updated_via": updated_via,
        }

        if expected_version == 0:
            row = self._conn.execute(
                text(
                    """
                    INSERT INTO wiki_pages
                        (source_id, path, title, content, token_count,
                         content_hash, updated_by, updated_via, embed_status)
                    VALUES
                        (CAST(:source_id AS uuid), :path, :title, :content, :token_count,
                         :content_hash, :updated_by, :updated_via, 'pending')
                    ON CONFLICT (source_id, path) DO NOTHING
                    RETURNING *
                    """
                ),
                params,
            ).fetchone()
            if row is None:
                raise WikiPageConflict(f"Page {path} exists; a create-only write doesn't replace it.")
            return row_to_dict(row)

        if expected_version is not None and existing is None:
            raise WikiPageConflict(f"Page {path} was deleted underneath the edit (expected version {expected_version}).")

        if expected_version is not None:
            result = self._conn.execute(
                text(
                    """
                    UPDATE wiki_pages SET
                        title = COALESCE(CAST(:title AS text), title),
                        content = :content,
                        token_count = :token_count,
                        content_hash = :content_hash,
                        updated_by = :updated_by,
                        updated_via = :updated_via,
                        version = version + 1,
                        embed_status = 'pending',
                        updated_at = now()
                    WHERE source_id = CAST(:source_id AS uuid)
                        AND path = :path
                        AND version = :expected_version
                        AND (CAST(:expected_id AS uuid) IS NULL OR id = CAST(:expected_id AS uuid))
                    RETURNING *
                    """
                ),
                {**params, "expected_version": expected_version, "expected_id": expected_id},
            )
            row = result.fetchone()
            if row is None:
                raise WikiPageConflict(
                    f"Page {path} changed underneath the edit (expected version "
                    f"{expected_version})."
                )
            return row_to_dict(row)

        result = self._conn.execute(
            text(
                """
                INSERT INTO wiki_pages
                    (source_id, path, title, content, token_count,
                     content_hash, updated_by, updated_via, embed_status)
                VALUES
                    (CAST(:source_id AS uuid), :path, :title, :content, :token_count,
                     :content_hash, :updated_by, :updated_via, 'pending')
                ON CONFLICT (source_id, path)
                DO UPDATE SET
                    title = COALESCE(EXCLUDED.title, wiki_pages.title),
                    content = EXCLUDED.content,
                    token_count = EXCLUDED.token_count,
                    content_hash = EXCLUDED.content_hash,
                    updated_by = EXCLUDED.updated_by,
                    updated_via = EXCLUDED.updated_via,
                    version = wiki_pages.version + 1,
                    embed_status = 'pending',
                    updated_at = now()
                RETURNING *
                """
            ),
            params,
        )
        return row_to_dict(result.fetchone())

    def get_by_path(self, source_id: str, path: str) -> Optional[dict]:
        result = self._conn.execute(
            text(
                "SELECT * FROM wiki_pages "
                "WHERE source_id = CAST(:source_id AS uuid) AND path = :path"
            ),
            {"source_id": source_id, "path": path},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def list_by_prefix(self, source_id: str, prefix: str) -> list[dict]:
        result = self._conn.execute(
            text(
                "SELECT * FROM wiki_pages "
                "WHERE source_id = CAST(:source_id AS uuid) "
                "AND path LIKE :prefix ESCAPE '\\' "
                "ORDER BY path"
            ),
            {"source_id": source_id, "prefix": like_escape(prefix) + "%"},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def list_for_source(self, source_id: str) -> list[dict]:
        result = self._conn.execute(
            text(
                "SELECT * FROM wiki_pages "
                "WHERE source_id = CAST(:source_id AS uuid) ORDER BY path"
            ),
            {"source_id": source_id},
        )
        return [row_to_dict(r) for r in result.fetchall()]

    def embed_counts(self, source_id: str) -> tuple[int, int]:
        """How many pages a wiki has, and how many of them are not ``embedded`` (``pending`` or ``failed``).

        Args:
            source_id: The wiki source.

        Returns:
            ``(pages, not embedded)``; the second is 0 once every page is in the index.
        """
        result = self._conn.execute(
            text(
                "SELECT count(*), count(*) FILTER (WHERE embed_status IS DISTINCT FROM 'embedded') "
                "FROM wiki_pages WHERE source_id = CAST(:source_id AS uuid)"
            ),
            {"source_id": source_id},
        )
        pages, unembedded = result.one()
        return int(pages or 0), int(unembedded or 0)

    def delete_by_path(self, source_id: str, path: str) -> int:
        result = self._conn.execute(
            text(
                "DELETE FROM wiki_pages "
                "WHERE source_id = CAST(:source_id AS uuid) AND path = :path"
            ),
            {"source_id": source_id, "path": path},
        )
        return result.rowcount

    def delete_by_prefix(self, source_id: str, prefix: str) -> int:
        result = self._conn.execute(
            text(
                "DELETE FROM wiki_pages "
                "WHERE source_id = CAST(:source_id AS uuid) "
                "AND path LIKE :prefix ESCAPE '\\'"
            ),
            {"source_id": source_id, "prefix": like_escape(prefix) + "%"},
        )
        return result.rowcount

    def update_path(
        self,
        source_id: str,
        old_path: str,
        new_path: str,
        updated_by: Optional[str] = None,
        updated_via: Optional[str] = None,
    ) -> Optional[dict]:
        """Move a page, bumping its ``version`` and resetting ``embed_status`` to ``pending``.

        The page is indexed under its path, so a move is a change the index
        has to catch up with, and the re-embed is keyed on the version. A
        move is a write: it records who made it and through which channel.

        Args:
            source_id: The wiki source.
            old_path: The page's current path.
            new_path: Where it moves.
            updated_by: Who moved it; ``None`` keeps the last editor.
            updated_via: The channel (``human`` or ``agent``); ``None`` keeps it.

        Returns:
            The moved row, or ``None`` when there is no page at ``old_path``
            or one already exists at ``new_path``.
        """
        if self.get_by_path(source_id, new_path) is not None:
            return None
        result = self._conn.execute(
            text(
                "UPDATE wiki_pages SET path = :new_path, version = version + 1, "
                "embed_status = 'pending', updated_at = now(), "
                "updated_by = COALESCE(CAST(:updated_by AS text), updated_by), "
                "updated_via = COALESCE(CAST(:updated_via AS text), updated_via) "
                "WHERE source_id = CAST(:source_id AS uuid) AND path = :old_path "
                "RETURNING *"
            ),
            {
                "source_id": source_id,
                "old_path": old_path,
                "new_path": new_path,
                "updated_by": updated_by,
                "updated_via": updated_via,
            },
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def set_embed_status(
        self, source_id: str, path: str, status: str, version: Optional[int] = None,
        page_id: Optional[str] = None,
    ) -> bool:
        """Set a page's ``embed_status``, only while it is still the page ``page_id`` at ``version`` when given.

        The embed worker passes the page and version it embedded: an edit
        written while it ran bumped the version, so that edit stays ``pending``
        (its own re-embed is queued) instead of being marked with the old
        vectors' status. A page deleted and made again at the same path starts
        at version 1 again, so only its id tells it from the page embedded.

        Args:
            source_id: The wiki source.
            path: The page path.
            status: ``pending``, ``embedded`` or ``failed``.
            version: The page version the status describes; ``None`` for any.
            page_id: The page row the status describes; ``None`` for any.

        Returns:
            Whether a row was updated.
        """
        sql = (
            "UPDATE wiki_pages SET embed_status = :status "
            "WHERE source_id = CAST(:source_id AS uuid) AND path = :path"
        )
        params: dict = {"source_id": source_id, "path": path, "status": status}
        if version is not None:
            sql += " AND version = :version"
            params["version"] = version
        if page_id is not None:
            sql += " AND id = CAST(:page_id AS uuid)"
            params["page_id"] = str(page_id)
        result = self._conn.execute(text(sql), params)
        return result.rowcount > 0


def wiki_tree_path(path: str) -> str:
    """A page path as the source's file tree and its chunks name it: without the leading slash.

    Page rows and the wiki tool use ``/docs/a.md``; the ``directory_structure``
    keys, and the ``source``/``file_path`` of the page's chunks, use ``docs/a.md``.

    Args:
        path: The page path.

    Returns:
        The tree path.
    """
    return (path or "").lstrip("/")


def iso_time(value: object) -> Optional[str]:
    """A row's timestamp as ISO 8601 text, or ``None``; text passes through."""
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def build_wiki_directory_structure(pages: list[dict]) -> dict:
    """Build the nested ``directory_structure`` tree from wiki page rows.

    Mirrors the ingest pipeline's tree shape so ``internal_search.list_files``
    and the UI file tree work unchanged: leaf files carry ``type``,
    ``size_bytes`` and ``token_count`` metadata, plus the page's ``title``,
    ``version``, ``updated_at`` and ``updated_via`` (who last changed it).

    Args:
        pages: The wiki's page rows.

    Returns:
        The tree.
    """
    tree: dict = {}
    for page in pages:
        path = wiki_tree_path(page.get("path") or "")
        if not path:
            continue
        parts = path.split("/")
        current = tree
        for i, part in enumerate(parts):
            if i == len(parts) - 1:
                content = page.get("content") or ""
                current[part] = {
                    "type": "text/markdown",
                    "size_bytes": len(content.encode("utf-8")),
                    "token_count": page.get("token_count") or 0,
                    "title": page.get("title"),
                    "version": page.get("version"),
                    "updated_at": iso_time(page.get("updated_at")),
                    "updated_via": page.get("updated_via"),
                }
            else:
                current = current.setdefault(part, {})
    return tree


def rebuild_wiki_directory_structure(
    conn: Connection, source_id: str, owner_id: str
) -> dict:
    """Recompute ``sources.directory_structure`` from the source's wiki pages.

    Returns the rebuilt tree. The write is owner-scoped so it matches the
    ``sources`` repo's ``WHERE id AND user_id`` update contract.
    """
    from docsgpt.storage.db.repositories.sources import SourcesRepository

    pages = WikiPagesRepository(conn).list_for_source(source_id)
    tree = build_wiki_directory_structure(pages)
    total_tokens = sum(int(page.get("token_count") or 0) for page in pages)
    SourcesRepository(conn).update(
        source_id, owner_id, {"directory_structure": tree, "tokens": total_tokens}
    )
    return tree
