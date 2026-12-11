"""Repository for the ``wiki_pages`` and ``wiki_page_revisions`` tables.

Authoritative, source-scoped storage for an LLM-editable wiki source. Mirrors
``MemoriesRepository`` but is keyed on ``source_id`` (not ``user_id``/``tool_id``)
and adds wiki-specific semantics: ``content_hash`` short-circuit on identical
writes, a monotonically increasing ``version``, and an ``embed_status`` setter
driving the async per-page re-embed.

Every write (create, edit, rename, delete, restore) keeps a revision in the
same transaction (decision D29): the page's full state, who wrote it and
through which channel (:class:`WikiEdit`, D30). A delete keeps a tombstone
holding the page's last content, so a deleted page can be restored. A page
keeps its last :data:`WIKI_REVISIONS_KEPT` revisions; one agent run's
consecutive edits of a page at one path (same channel, actor, agent and
conversation) are one revision, so a run doesn't push the human history out. Each write is
also audited (``source.wiki_page_<action>``), except a conversion's, which the
copy's ``source.created`` event covers.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Tuple

from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError

from docsgpt.storage.db.base_repository import like_escape, looks_like_uuid, row_to_dict
from docsgpt.utils import num_tokens_from_string

#: The channels a page write comes through (D30; ``conversion`` is D31).
WIKI_CHANNELS = ("human", "agent", "api_key", "widget", "conversion")

#: Channels with no person behind the write: an agent run from its API key or widget.
OUTSIDE_CHANNELS = ("api_key", "widget")

#: How many revisions each page keeps (D29).
WIKI_REVISIONS_KEPT = 50

#: How many deleted pages a wiki's listing shows, newest first.
WIKI_DELETED_LISTED = 200

#: Revision actions that may absorb the next write of the same run.
_COLLAPSIBLE = ("create", "edit", "rename")

_PAST = {"create": "created", "edit": "edited", "rename": "renamed", "delete": "deleted", "restore": "restored"}


@dataclass(frozen=True)
class WikiEdit:
    """Who makes a wiki write and how (decision D30).

    Attributes:
        actor: The person (user id); ``None`` for an API-key or widget run,
            which acts as the agent's owner but is not the owner.
        channel: One of :data:`WIKI_CHANNELS`, or ``None`` when unknown.
        agent_id: The agent whose run wrote it.
        conversation_id: The conversation the run belongs to.
        message_id: The turn that wrote it.
    """

    actor: Optional[str] = None
    channel: Optional[str] = None
    agent_id: Optional[str] = None
    conversation_id: Optional[str] = None
    message_id: Optional[str] = None

    def __post_init__(self) -> None:
        if self.channel is not None and self.channel not in WIKI_CHANNELS:
            raise ValueError(f"Unknown wiki channel {self.channel!r}")


def _uuid_or_none(value: Any) -> Optional[str]:
    return str(value) if value and looks_like_uuid(value) else None


class WikiPageConflict(Exception):
    """Raised when a version-checked upsert loses an optimistic-lock race."""


class WikiDeletedCursorGone(LookupError):
    """Raised when the deleted pages are listed after a revision this wiki no longer holds (or never did).

    A page brought back and then edited past :data:`WIKI_REVISIONS_KEPT` loses its old tombstone, so a cursor a
    client kept from an earlier listing can name a pruned revision: the listing starts again from the top.
    """


def _constraint(err: IntegrityError) -> Optional[str]:
    """The name of the constraint an integrity error broke, when the driver reports it."""
    diag = getattr(getattr(err, "orig", None), "diag", None)
    return getattr(diag, "constraint_name", None)


def _json_or_none(value: Any) -> Optional[str]:
    """``value`` as JSON text for a ``jsonb`` parameter, or ``None``."""
    return json.dumps(value) if value is not None else None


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


def wiki_reembed_target(key: Optional[str]) -> Optional[Tuple[str, int]]:
    """The page id and version a re-embed key names (:func:`wiki_reembed_key` and the keys built on it).

    Args:
        key: An idempotency key, or ``None``.

    Returns:
        ``(page_id, version)``, or ``None`` for any other key.
    """
    parts = (key or "").split(":", 3)
    if len(parts) < 4 or parts[0] != "reembed-wiki" or not parts[1] or not parts[2].isdigit():
        return None
    return parts[1], int(parts[2])


def wiki_reembed_requeue_key(page: dict, generation: int) -> str:
    """The key of a page's re-embed sent again by the reconciler: its own chain, never the budget of the one before.

    Generation 0 is :func:`wiki_reembed_key`; generation ``n`` adds
    ``:requeue:{n}``. The reconciler's page sweep builds the same keys in SQL
    (``ReconciliationRepository.find_stale_pending_wiki_pages``).

    Args:
        page: The page row.
        generation: How many times the reconciler sent it again.

    Returns:
        The key.
    """
    key = wiki_reembed_key(page)
    return key if generation == 0 else f"{key}:requeue:{generation}"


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


def wiki_purge_target(key: str) -> Optional[Tuple[str, str]]:
    """The wiki source and page path a :func:`wiki_purge_key` names, or ``None`` for any other key.

    Args:
        key: An idempotency key.

    Returns:
        ``(source_id, path)``; a path may hold colons.
    """
    prefix, _, rest = key.partition(":")
    source_id, _, rest = rest.partition(":")
    path, _, nonce = rest.rpartition(":")
    if prefix != "purge-wiki" or not source_id or not path or not nonce:
        return None
    return source_id, path


def wiki_purge_generation(key: str) -> int:
    """How many times the reconciler sent the purge a :func:`wiki_purge_key` names again: 0 for the first send."""
    _, _, generation = key.rpartition(":")[2].partition(".")
    return int(generation) if generation.isdigit() else 0


def wiki_purge_next_key(key: str) -> str:
    """The key the reconciler sends a purge again under: its own chain, never the budget of the one before.

    ``purge-wiki:{source_id}:{path}:{nonce}`` becomes ``...:{nonce}.1``, then ``.2``.

    Args:
        key: The purge's current key.

    Returns:
        The next generation's key.
    """
    head, _, nonce = key.rpartition(":")
    base = nonce.partition(".")[0]
    return f"{head}:{base}.{wiki_purge_generation(key) + 1}"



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
        *,
        edit: Optional[WikiEdit] = None,
        origin_documents: Optional[list] = None,
        restored_from: Optional[str] = None,
    ) -> dict:
        """Create or overwrite a page, keeping the write as a revision.

        Short-circuits (no write, returns the row unchanged) when an existing
        page already has the same ``content_hash`` and the same title (or no
        title is given), and is still at ``expected_version`` (and
        ``expected_id``) when they are given: a stale versioned write is a
        conflict even when it would change nothing. Otherwise inserts, or on conflict updates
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
            updated_by: Who wrote it (when ``edit`` is not given).
            updated_via: The channel (when ``edit`` is not given).
            expected_version: The version the writer last read, ``0`` to
                create a missing page only, or ``None``.
            expected_id: The id of the row the writer read, or ``None`` to
                check the version alone.
            edit: Who writes and how; wins over ``updated_by``/``updated_via``.
            origin_documents: A converted page's original documents (D31);
                ``None`` keeps the page's.
            restored_from: The revision a restore copies; the write is kept
                as a ``restore`` revision.

        Returns:
            The page row as written (or unchanged).

        Raises:
            WikiPageConflict: ``expected_version`` (or ``expected_id``) no
                longer matches, the page no longer exists, or (create-only)
                the page exists.
        """
        edit = edit or WikiEdit(actor=updated_by, channel=updated_via)
        updated_by, updated_via = edit.actor, edit.channel
        content_hash = _content_hash(content)

        existing = self.get_by_path(source_id, path)
        if (
            existing is not None
            and existing.get("content_hash") == content_hash
            and (title is None or title == existing.get("title"))
            and self._still_as_read(existing, expected_version, expected_id)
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
            "origin_documents": json.dumps(origin_documents) if origin_documents is not None else None,
        }

        def written(row: Any, created: bool) -> dict:
            page = row_to_dict(row)
            page.pop("_inserted", None)
            action = "restore" if restored_from else ("create" if created else "edit")
            self._revisions.record(page, action, edit, restored_from=restored_from)
            return page

        if expected_version == 0:
            row = self._conn.execute(
                text(
                    """
                    INSERT INTO wiki_pages
                        (source_id, path, title, content, token_count,
                         content_hash, updated_by, updated_via, created_by, origin_documents, embed_status)
                    VALUES
                        (CAST(:source_id AS uuid), :path, :title, :content, :token_count,
                         :content_hash, :updated_by, :updated_via, :updated_by,
                         CAST(:origin_documents AS jsonb), 'pending')
                    ON CONFLICT (source_id, path) DO NOTHING
                    RETURNING *
                    """
                ),
                params,
            ).fetchone()
            if row is None:
                raise WikiPageConflict(f"Page {path} exists; a create-only write doesn't replace it.")
            return written(row, created=True)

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
                        origin_documents = COALESCE(CAST(:origin_documents AS jsonb), origin_documents),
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
            return written(row, created=False)

        result = self._conn.execute(
            text(
                """
                INSERT INTO wiki_pages
                    (source_id, path, title, content, token_count,
                     content_hash, updated_by, updated_via, created_by, origin_documents, embed_status)
                VALUES
                    (CAST(:source_id AS uuid), :path, :title, :content, :token_count,
                     :content_hash, :updated_by, :updated_via, :updated_by,
                     CAST(:origin_documents AS jsonb), 'pending')
                ON CONFLICT (source_id, path)
                DO UPDATE SET
                    title = COALESCE(EXCLUDED.title, wiki_pages.title),
                    content = EXCLUDED.content,
                    token_count = EXCLUDED.token_count,
                    content_hash = EXCLUDED.content_hash,
                    updated_by = EXCLUDED.updated_by,
                    updated_via = EXCLUDED.updated_via,
                    origin_documents = COALESCE(EXCLUDED.origin_documents, wiki_pages.origin_documents),
                    version = wiki_pages.version + 1,
                    embed_status = 'pending',
                    updated_at = now()
                RETURNING *, (xmax::text = '0') AS _inserted
                """
            ),
            params,
        )
        row = result.fetchone()
        return written(row, created=bool(row._mapping["_inserted"]))

    @staticmethod
    def _still_as_read(page: dict, expected_version: Optional[int], expected_id: Optional[str]) -> bool:
        """Whether ``page`` is still the row a versioned writer read (any row when no version is given)."""
        if expected_version is None:
            return True
        if int(page.get("version") or 0) != expected_version:
            return False
        return expected_id is None or str(page.get("id")) == str(expected_id)

    def restore(
        self, source_id: str, revision_id: str, edit: WikiEdit, expected_version: Optional[int] = None,
    ) -> dict:
        """Write a revision's content and title back as a new write (a ``restore`` revision).

        A page that still exists is written at its current path (its title
        kept when the revision has none), locked and matched by id and
        version, so a page that took its old path is never written. A
        deleted page is made again under its own id at the revision's path,
        its version carrying on from its history, its creator and original
        documents from its tombstone, unless another page holds that path now.

        Args:
            source_id: The wiki source.
            revision_id: The revision to restore (a tombstone restores the page it deleted).
            edit: Who restores it (the human channel for the UI).
            expected_version: The live page's version the restorer last read, ``0`` when it read
                the page as deleted (a page back since is a conflict), or ``None``.

        Returns:
            The page row as written (unchanged when it already has that content and title).

        Raises:
            LookupError: The revision is not this wiki's or holds no content.
            WikiPageConflict: The page changed since ``expected_version``, or
                (deleted) another page holds its path, or another restore or
                delete wrote the version this one read.
        """
        revision = self._revisions.get(source_id, revision_id)
        if revision is None or revision.get("content") is None:
            raise LookupError(f"No revision {revision_id} to restore in wiki {source_id}")
        current = self.get_by_id(source_id, revision["page_id"], lock=True)
        if current is not None and expected_version == 0:
            raise WikiPageConflict(f"Page {revision['path']} was restored meanwhile; read its history again.")
        if current is not None:
            # Written to the row read, by its id and version: a page that moved
            # since is a conflict, never the page now at its old path.
            return self.upsert(
                source_id,
                current["path"],
                revision["content"],
                title=revision.get("title"),
                expected_version=expected_version if expected_version is not None else int(current["version"]),
                expected_id=str(current["id"]),
                edit=edit,
                restored_from=str(revision["id"]),
            )
        if expected_version:
            raise WikiPageConflict(f"Page {revision['path']} was deleted (expected version {expected_version}).")
        try:
            # A savepoint: a version another restore took since it was read
            # undoes this write alone, and the caller's transaction carries on.
            with self._conn.begin_nested():
                return self._recreate(source_id, revision, edit)
        except IntegrityError as err:
            if _constraint(err) != "wiki_page_revisions_page_version_key":
                raise
            raise WikiPageConflict(
                f"Page {revision['path']} was restored or deleted meanwhile; read its history again.",
            ) from err

    def _recreate(self, source_id: str, revision: dict, edit: WikiEdit) -> dict:
        """Make a deleted page again from ``revision`` under its own id, its version after its history's last.

        Args:
            source_id: The wiki source.
            revision: The revision restored (a tombstone, or an older revision of the page).
            edit: Who restores it.

        Returns:
            The page row as written.

        Raises:
            WikiPageConflict: Another page holds the revision's path, or the history
                gained a version since it was read.
            IntegrityError: The next version was taken since it was read.
        """
        content = revision["content"]
        page_id = str(revision["page_id"])
        version = self._revisions.last_version(page_id) + 1
        row = self._conn.execute(
            text(
                """
                INSERT INTO wiki_pages
                    (id, source_id, path, title, content, token_count, content_hash,
                     version, updated_by, updated_via, created_by, origin_documents, embed_status)
                VALUES
                    (CAST(:page_id AS uuid), CAST(:source_id AS uuid), :path, :title, :content, :token_count,
                     :content_hash, :version, :updated_by, :updated_via, :created_by,
                     CAST(:origin_documents AS jsonb), 'pending')
                ON CONFLICT DO NOTHING
                RETURNING *
                """
            ),
            {
                "page_id": page_id,
                "source_id": source_id,
                "path": revision["path"],
                "title": revision.get("title"),
                "content": content,
                "token_count": num_tokens_from_string(content),
                "content_hash": _content_hash(content),
                "version": version,
                "updated_by": edit.actor,
                "updated_via": edit.channel,
                # The page's own creator and origins, kept by its tombstone; the restorer is its last editor.
                "created_by": revision.get("page_created_by"),
                "origin_documents": _json_or_none(revision.get("origin_documents")),
            },
        ).fetchone()
        if row is None:
            raise WikiPageConflict(f"Page {revision['path']} is held by another page; it can't be restored there.")
        # Locking a deleted page locks no row, so another restore, its edits and a
        # delete can land between the history read and this insert. Folded edits
        # leave versions free, so the insert alone would not notice; read the
        # history again now that the row is held and give up if it moved past.
        if self._revisions.last_version(page_id) >= version:
            raise WikiPageConflict(f"Page {revision['path']} was restored or deleted meanwhile; read its history again.")
        page = row_to_dict(row)
        self._revisions.record(page, "restore", edit, restored_from=str(revision["id"]))
        return page

    @property
    def _revisions(self) -> "WikiPageRevisionsRepository":
        return WikiPageRevisionsRepository(self._conn)

    def get_by_id(self, source_id: str, page_id: str, *, lock: bool = False) -> Optional[dict]:
        """The page ``page_id`` of the wiki, or ``None``.

        Args:
            source_id: The wiki source.
            page_id: The page.
            lock: Hold the row (``FOR UPDATE``) until the transaction ends, so
                no move or edit lands between this read and a write.

        Returns:
            The page row, or ``None``.
        """
        if not looks_like_uuid(page_id):
            return None
        sql = "SELECT * FROM wiki_pages WHERE source_id = CAST(:source_id AS uuid) AND id = CAST(:id AS uuid)"
        row = self._conn.execute(
            text(sql + (" FOR UPDATE" if lock else "")),
            {"source_id": source_id, "id": str(page_id)},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def existing_ids(self, source_id: str, page_ids: Iterable[str]) -> set[str]:
        """Which of ``page_ids`` are pages of the wiki now: a deleted page has no row until it is restored.

        Args:
            source_id: The wiki source.
            page_ids: Page ids (a revision's ``page_id``); anything that isn't a UUID is left out.

        Returns:
            The ids, as strings, that have a row in this wiki.
        """
        ids = sorted({str(page_id) for page_id in page_ids if page_id and looks_like_uuid(str(page_id))})
        if not ids:
            return set()
        rows = self._conn.execute(
            text(
                "SELECT id FROM wiki_pages "
                "WHERE source_id = CAST(:source_id AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"source_id": source_id, "ids": ids},
        ).fetchall()
        return {str(row[0]) for row in rows}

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

    def delete_by_path(self, source_id: str, path: str, edit: Optional[WikiEdit] = None) -> int:
        """Delete the page at ``path``, leaving a tombstone revision with its last content.

        Args:
            source_id: The wiki source.
            path: The page path.
            edit: Who deletes it and how.

        Returns:
            How many pages were deleted (0 or 1).
        """
        result = self._conn.execute(
            text(
                "DELETE FROM wiki_pages "
                "WHERE source_id = CAST(:source_id AS uuid) AND path = :path RETURNING *"
            ),
            {"source_id": source_id, "path": path},
        )
        return self._tombstones(result.fetchall(), edit)

    def delete_by_prefix(self, source_id: str, prefix: str, edit: Optional[WikiEdit] = None) -> int:
        """Delete every page under ``prefix``, each leaving a tombstone revision.

        Args:
            source_id: The wiki source.
            prefix: The folder path (``/docs/``).
            edit: Who deletes them and how.

        Returns:
            How many pages were deleted.
        """
        result = self._conn.execute(
            text(
                "DELETE FROM wiki_pages "
                "WHERE source_id = CAST(:source_id AS uuid) "
                "AND path LIKE :prefix ESCAPE '\\' RETURNING *"
            ),
            {"source_id": source_id, "prefix": like_escape(prefix) + "%"},
        )
        return self._tombstones(result.fetchall(), edit)

    def _tombstones(self, rows: list, edit: Optional[WikiEdit]) -> int:
        """Keep a tombstone revision for each deleted page row; returns how many there were."""
        for row in rows:
            self._revisions.record(row_to_dict(row), "delete", edit or WikiEdit())
        return len(rows)

    def update_path(
        self,
        source_id: str,
        old_path: str,
        new_path: str,
        updated_by: Optional[str] = None,
        updated_via: Optional[str] = None,
        *,
        edit: Optional[WikiEdit] = None,
    ) -> Optional[dict]:
        """Move a page, bumping its ``version`` and resetting ``embed_status`` to ``pending``; a ``rename`` revision.

        The page is indexed under its path, so a move is a change the index
        has to catch up with, and the re-embed is keyed on the version. A
        move is a write: it records who made it and through which channel.

        Args:
            source_id: The wiki source.
            old_path: The page's current path.
            new_path: Where it moves.
            updated_by: Who moved it; ``None`` keeps the last editor (without ``edit``).
            updated_via: The channel; ``None`` keeps it (without ``edit``).
            edit: Who moves it and how; written as given (an outside run names no person).

        Returns:
            The moved row, or ``None`` when there is no page at ``old_path``
            or one already exists at ``new_path``.
        """
        if self.get_by_path(source_id, new_path) is not None:
            return None
        exact = edit is not None
        edit = edit or WikiEdit(actor=updated_by, channel=updated_via)
        result = self._conn.execute(
            text(
                "UPDATE wiki_pages SET path = :new_path, version = version + 1, "
                "embed_status = 'pending', updated_at = now(), "
                "updated_by = CASE WHEN :exact THEN CAST(:updated_by AS text) "
                "ELSE COALESCE(CAST(:updated_by AS text), updated_by) END, "
                "updated_via = CASE WHEN :exact THEN CAST(:updated_via AS text) "
                "ELSE COALESCE(CAST(:updated_via AS text), updated_via) END "
                "WHERE source_id = CAST(:source_id AS uuid) AND path = :old_path "
                "RETURNING *"
            ),
            {
                "source_id": source_id,
                "old_path": old_path,
                "new_path": new_path,
                "updated_by": edit.actor,
                "updated_via": edit.channel,
                "exact": exact,
            },
        )
        row = result.fetchone()
        if row is None:
            return None
        page = row_to_dict(row)
        self._revisions.record(page, "rename", edit, from_path=old_path)
        return page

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


class WikiPageRevisionsRepository:
    """A wiki's page history (``wiki_page_revisions``); written by :class:`WikiPagesRepository` only."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    def record(
        self, page: dict, action: str, edit: WikiEdit, *, restored_from: Optional[str] = None,
        from_path: Optional[str] = None,
    ) -> str:
        """Keep a page write as a revision, fold it into the run's last one, prune past the cap, and audit it.

        A write by the same channel, actor, agent and conversation as the
        page's latest revision (an agent run editing a page again) replaces
        that revision's state instead of adding one. Deletes and restores
        never fold, nor does a write outside a conversation.

        Args:
            page: The page row as written (the deleted row for ``delete``).
            action: ``create``, ``edit``, ``rename``, ``delete`` or ``restore``.
            edit: Who wrote it and how.
            restored_from: The revision a restore copied.
            from_path: The page's path before a rename (audit only).

        Returns:
            The id of the revision written or folded into.
        """
        page_id = str(page["id"])
        # A tombstone comes after the page's last version, so a restore carries on from it.
        version = int(page.get("version") or 0) + (1 if action == "delete" else 0)
        fields = {
            "page_id": page_id,
            "source_id": str(page["source_id"]),
            "path": page.get("path"),
            "version": version,
            "action": action,
            "title": page.get("title"),
            "content": page.get("content"),
            "content_hash": page.get("content_hash"),
            "actor": edit.actor,
            "channel": edit.channel,
            "agent_id": _uuid_or_none(edit.agent_id),
            "conversation_id": _uuid_or_none(edit.conversation_id),
            "message_id": _uuid_or_none(edit.message_id),
            "restored_from": _uuid_or_none(restored_from),
            "page_created_by": page.get("created_by"),
            "origin_documents": _json_or_none(page.get("origin_documents")),
        }
        latest = self._conn.execute(
            text(
                "SELECT id, path, action, actor, channel, agent_id, conversation_id FROM wiki_page_revisions "
                "WHERE page_id = CAST(:page_id AS uuid) ORDER BY version DESC LIMIT 1"
            ),
            {"page_id": page_id},
        ).fetchone()
        if latest is not None and self._folds(row_to_dict(latest), action, fields):
            revision_id = str(latest._mapping["id"])
            self._conn.execute(
                text(
                    "UPDATE wiki_page_revisions SET version = :version, path = :path, title = :title, "
                    "content = :content, content_hash = :content_hash, message_id = CAST(:message_id AS uuid), "
                    "origin_documents = CAST(:origin_documents AS jsonb), "
                    "created_at = now() WHERE id = CAST(:id AS uuid)"
                ),
                {**fields, "id": revision_id},
            )
        else:
            revision_id = str(self._conn.execute(
                text(
                    """
                    INSERT INTO wiki_page_revisions
                        (page_id, source_id, path, version, action, title, content, content_hash, actor, channel,
                         agent_id, conversation_id, message_id, restored_from, page_created_by, origin_documents)
                    VALUES
                        (CAST(:page_id AS uuid), CAST(:source_id AS uuid), :path, :version, :action, :title,
                         :content, :content_hash, :actor, :channel,
                         (SELECT id FROM agents WHERE id = CAST(:agent_id AS uuid)),
                         CAST(:conversation_id AS uuid), CAST(:message_id AS uuid), CAST(:restored_from AS uuid),
                         :page_created_by, CAST(:origin_documents AS jsonb))
                    RETURNING id
                    """
                ),
                fields,
            ).scalar())
            self._prune(page_id)
        if edit.channel != "conversion":
            self._audit(fields, from_path)
        return revision_id

    @staticmethod
    def _folds(latest: dict, action: str, fields: dict) -> bool:
        """Whether a write folds into the page's latest revision: the same run's next edit or rename.

        A write at another path than that revision's (a move) keeps its own
        revision, so the history of the old path still finds the page.
        """
        if action not in ("edit", "rename") or latest.get("action") not in _COLLAPSIBLE:
            return False
        if latest.get("path") != fields["path"]:
            return False
        if not fields["conversation_id"] or latest.get("conversation_id") != fields["conversation_id"]:
            return False
        return all(latest.get(key) == fields[key] for key in ("channel", "actor", "agent_id"))

    def _prune(self, page_id: str) -> None:
        self._conn.execute(
            text(
                "DELETE FROM wiki_page_revisions WHERE page_id = CAST(:page_id AS uuid) AND id NOT IN ("
                "SELECT id FROM wiki_page_revisions WHERE page_id = CAST(:page_id AS uuid) "
                "ORDER BY version DESC LIMIT :kept)"
            ),
            {"page_id": page_id, "kept": WIKI_REVISIONS_KEPT},
        )

    def _audit(self, fields: dict, from_path: Optional[str]) -> None:
        """One audit event per write, in the write's transaction (best effort: never fails the write)."""
        from docsgpt.api.audit import record_event
        from docsgpt.storage.db.repositories.auth_events import SYSTEM_ACTOR_API_KEY

        actor = fields["actor"] or (SYSTEM_ACTOR_API_KEY if fields["channel"] in OUTSIDE_CHANNELS else None)
        record_event(
            self._conn,
            f"source.wiki_page_{_PAST[fields['action']]}",
            actor=actor,
            source_id=fields["source_id"],
            page_id=fields["page_id"],
            path=fields["path"],
            from_path=from_path,
            version=fields["version"],
            channel=fields["channel"],
            agent_id=fields["agent_id"],
            conversation_id=fields["conversation_id"],
            message_id=fields["message_id"],
            restored_from=fields["restored_from"],
        )

    def get(self, source_id: str, revision_id: str) -> Optional[dict]:
        """One revision of the wiki, with its content and its agent's name (``agent_name``), or ``None``."""
        if not looks_like_uuid(revision_id):
            return None
        row = self._conn.execute(
            text(
                f"SELECT {_columns(True)} {_FROM} "
                "WHERE r.id = CAST(:id AS uuid) AND r.source_id = CAST(:source_id AS uuid)"
            ),
            {"id": str(revision_id), "source_id": source_id},
        ).fetchone()
        return row_to_dict(row) if row is not None else None

    def list_for_page(self, page_id: str, *, content: bool = True) -> list[dict]:
        """A page's revisions, newest first.

        Args:
            page_id: The page.
            content: Include each revision's text (a listing leaves it out).

        Returns:
            The revisions, each with its agent's name (``agent_name``).
        """
        rows = self._conn.execute(
            text(
                f"SELECT {_columns(content)} {_FROM} WHERE r.page_id = CAST(:page_id AS uuid) "
                "ORDER BY r.version DESC"
            ),
            {"page_id": str(page_id)},
        ).fetchall()
        return [row_to_dict(row) for row in rows]

    def list_for_path(self, source_id: str, path: str, *, content: bool = True) -> list[dict]:
        """The revisions of every page that was ever at ``path`` (the page there now, and deleted ones), newest first.

        Args:
            source_id: The wiki source.
            path: A page path.
            content: Include each revision's text.

        Returns:
            The revisions, each naming its ``page_id``.
        """
        rows = self._conn.execute(
            text(
                f"""
                SELECT {_columns(content)} {_FROM}
                WHERE r.source_id = CAST(:source_id AS uuid) AND r.page_id IN (
                    SELECT page_id FROM wiki_page_revisions
                    WHERE source_id = CAST(:source_id AS uuid) AND path = :path
                    UNION
                    SELECT id FROM wiki_pages WHERE source_id = CAST(:source_id AS uuid) AND path = :path
                )
                ORDER BY r.created_at DESC, r.version DESC
                """
            ),
            {"source_id": source_id, "path": path},
        ).fetchall()
        return [row_to_dict(row) for row in rows]

    def list_deleted(
        self, source_id: str, *, limit: int = WIKI_DELETED_LISTED, offset: int = 0, after: Optional[str] = None,
    ) -> list[dict]:
        """The wiki's deleted pages: each one's tombstone, newest first, without its text.

        A page counts as deleted while its latest revision is a ``delete`` and
        no page row has its id (a restore brings it back under that id). The
        order is total (ties broken by id), so ``after`` (or ``offset``) pages
        through them. ``after`` is the safe one: a tombstone stays in the
        history when its page is restored, so the tombstones after it stay the
        same, where an offset would then skip one. A tombstone is removed only
        when its page, brought back, is edited past :data:`WIKI_REVISIONS_KEPT`
        revisions; a cursor naming it then raises rather than ending the list.

        Args:
            source_id: The wiki source.
            limit: The most tombstones returned.
            offset: The tombstones skipped, newest first.
            after: The id of the last tombstone already listed: only those after it in the order.

        Returns:
            The tombstones, each naming its ``page_id``, ``path`` and ``title``.

        Raises:
            WikiDeletedCursorGone: ``after`` names no revision this wiki holds (pruned since, or never its own).
        """
        # The cursor's place in the order is read once, with the check, and
        # bound into the listing: a prune between the two statements (each
        # with its own snapshot) then cannot turn the comparison into NULL
        # and end the list early.
        position = None
        if after is not None:
            position = looks_like_uuid(after) and self._conn.execute(
                text(
                    "SELECT created_at, version, id FROM wiki_page_revisions "
                    "WHERE id = CAST(:after AS uuid) AND source_id = CAST(:source_id AS uuid)"
                ),
                {"after": str(after), "source_id": source_id},
            ).first()
            if not position:
                raise WikiDeletedCursorGone(after)
        cursor = (
            """
                AND (r.created_at, r.version, r.id) < (
                    CAST(:after_created_at AS timestamptz), CAST(:after_version AS integer), CAST(:after_id AS uuid)
                )
            """
            if position
            else ""
        )
        rows = self._conn.execute(
            text(
                f"""
                SELECT {_columns(False)} {_FROM}
                WHERE r.id IN (
                    SELECT DISTINCT ON (page_id) id FROM wiki_page_revisions
                    WHERE source_id = CAST(:source_id AS uuid)
                    ORDER BY page_id, version DESC
                )
                AND r.action = 'delete'
                AND NOT EXISTS (SELECT 1 FROM wiki_pages p WHERE p.id = r.page_id)
                {cursor}
                ORDER BY r.created_at DESC, r.version DESC, r.id DESC
                LIMIT :limit OFFSET :offset
                """
            ),
            {
                "source_id": source_id, "limit": int(limit), "offset": max(0, int(offset)),
                **({"after_created_at": position[0], "after_version": position[1], "after_id": str(position[2])}
                   if position else {}),
            },
        ).fetchall()
        return [row_to_dict(row) for row in rows]

    def last_version(self, page_id: str) -> int:
        """The highest version a page's history holds, or 0."""
        return int(self._conn.execute(
            text("SELECT COALESCE(max(version), 0) FROM wiki_page_revisions WHERE page_id = CAST(:page_id AS uuid)"),
            {"page_id": str(page_id)},
        ).scalar())

    def last_agents(self, page_ids: Iterable[str]) -> dict:
        """The agent of each page's latest revision, for its "Edited by" label.

        Args:
            page_ids: The pages.

        Returns:
            ``{page_id: {"id", "name"}}`` for the pages whose latest revision
            names an agent that still exists.
        """
        ids = [str(page_id) for page_id in page_ids if looks_like_uuid(page_id)]
        if not ids:
            return {}
        rows = self._conn.execute(
            text(
                """
                SELECT latest.page_id, agents.id, agents.name FROM (
                    SELECT DISTINCT ON (page_id) page_id, agent_id FROM wiki_page_revisions
                    WHERE page_id = ANY(CAST(:ids AS uuid[])) ORDER BY page_id, version DESC
                ) AS latest
                JOIN agents ON agents.id = latest.agent_id
                """
            ),
            {"ids": ids},
        ).fetchall()
        return {str(row[0]): {"id": str(row[1]), "name": row[2]} for row in rows}


#: A revision's columns but its text, as a listing shows it; reads add ``r.content``.
_LISTED_COLUMNS = (
    "r.id, r.page_id, r.source_id, r.path, r.version, r.action, r.title, r.content_hash, r.actor, r.channel, "
    "r.agent_id, r.conversation_id, r.message_id, r.restored_from, r.page_created_by, r.origin_documents, "
    "r.created_at, agents.name AS agent_name"
)

#: Revisions with the name of the agent that wrote each (none once the agent is deleted).
_FROM = "FROM wiki_page_revisions r LEFT JOIN agents ON agents.id = r.agent_id"


def _columns(content: bool) -> str:
    return f"{_LISTED_COLUMNS}, r.content" if content else _LISTED_COLUMNS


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
