"""Repository for the ``users`` table.

Covers every operation the legacy Mongo code performs on
``users_collection``:

1. ``ensure_user_doc`` in ``docsgpt/api/user/base.py`` (upsert + get)
2. Pin/unpin agents in ``docsgpt/api/user/agents/routes.py`` (add/remove
   on ``agent_preferences.pinned``)
3. Share accept/reject in ``docsgpt/api/user/agents/sharing.py`` (add/
   bulk-remove on ``agent_preferences.shared_with_me``)
4. Cascade delete of an agent id from both arrays at once

All array mutations are implemented as single atomic UPDATE statements
using JSONB operators (``jsonb_set``, ``jsonb_array_elements``, ``@>``)
so there is no read-modify-write race between concurrent writers on the
same user row.

The repository takes a ``Connection`` and does not manage its own
transactions. Callers are responsible for wrapping writes in
``with engine.begin() as conn:`` (production) or the test fixture's
rollback-per-test connection (tests).
"""

from __future__ import annotations

from typing import Iterable, Optional
from uuid import UUID

from sqlalchemy import Connection, text

from docsgpt.storage.db import request_memo
from docsgpt.storage.db.base_repository import row_to_dict
from docsgpt.workspaces.principal import is_principal_id, principal_id, team_of_principal


_DEFAULT_PREFERENCES = '{"pinned": [], "shared_with_me": []}'


def _canonical_uuid(value: str) -> Optional[str]:
    """Return the canonical UUID string for ``value``, or ``None`` when malformed."""
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return None


class UsersRepository:
    """Postgres-backed replacement for Mongo ``users_collection`` writes/reads."""

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    def get(self, user_id: str) -> Optional[dict]:
        """Return the user row as a dict, or ``None`` if missing.

        Args:
            user_id: Auth-provider ``sub`` (opaque string).

        Returns:
            The row, with ``kind`` (``user``, ``team`` or ``system``), or ``None``.
        """
        def load() -> Optional[dict]:
            result = self._conn.execute(
                text("SELECT * FROM users WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
            row = result.fetchone()
            return row_to_dict(row) if row is not None else None

        return request_memo.memoized("users", f"get:{user_id}", load)

    def team_principal(self, team_id: str) -> Optional[dict]:
        """The principal row of a team (the ``users`` row that owns its items), or ``None``.

        Args:
            team_id: The team's UUID.

        Returns:
            The ``kind = 'team'`` row, or ``None`` when the team has none or ``team_id`` is malformed.
        """
        try:
            user_id = principal_id(team_id)
        except ValueError:
            return None
        row = self.get(user_id)
        return row if row is not None and row.get("kind") == "team" else None

    @request_memo.writes("users")
    def create_team_principal(self, team_id: str) -> dict:
        """Insert a team's principal row if it is missing, and return it.

        Called in the transaction that creates the team, so the principal exists
        before any item could be written under it.

        Args:
            team_id: The team's UUID (the team row must exist).

        Returns:
            The principal row.
        """
        user_id = principal_id(team_id)
        self._conn.execute(
            text(
                """
                INSERT INTO users (user_id, kind, team_id)
                VALUES (:user_id, 'team', CAST(:team_id AS uuid))
                ON CONFLICT (user_id) DO NOTHING
                """
            ),
            {"user_id": user_id, "team_id": team_of_principal(user_id)},
        )
        return self.get(user_id)

    # ------------------------------------------------------------------
    # Upsert
    # ------------------------------------------------------------------
    @request_memo.writes("users")
    def upsert(self, user_id: str, email: Optional[str] = None) -> dict:
        """Ensure a row exists for ``user_id`` and return it.

        Matches Mongo's ``find_one_and_update(..., $setOnInsert, upsert=True,
        return_document=AFTER)`` semantics: if the row exists, preferences
        are preserved untouched; if it doesn't, a new row is created with
        default preferences.

        ``email`` (from the OIDC claim) is set on insert and refreshed on
        conflict, but only when provided — ``COALESCE`` preserves a previously
        stored email when a non-OIDC caller upserts with ``email=None`` (most
        upserts come from request paths that don't carry the email claim).

        The conflict branch also updates ``user_id`` (a no-op) so ``RETURNING *``
        fires on both the insert and conflict paths. A row that is not a person
        (a team principal, ``__system__``) keeps its email.

        Raises:
            ValueError: ``user_id`` is a team principal id with no row: only
                :meth:`create_team_principal` makes those.
        """
        if is_principal_id(user_id):
            existing = self.get(user_id)
            if existing is None:
                raise ValueError("a team principal is created with its team, not upserted")
            return existing
        result = self._conn.execute(
            text(
                """
                INSERT INTO users (user_id, email, agent_preferences)
                VALUES (:user_id, :email, CAST(:default_prefs AS jsonb))
                ON CONFLICT (user_id) DO UPDATE
                    SET user_id = EXCLUDED.user_id,
                        email = CASE WHEN users.kind = 'user'
                                     THEN COALESCE(EXCLUDED.email, users.email)
                                     ELSE users.email END
                RETURNING *
                """
            ),
            {"user_id": user_id, "email": email, "default_prefs": _DEFAULT_PREFERENCES},
        )
        return row_to_dict(result.fetchone())

    @request_memo.writes("users")
    def set_email(self, user_id: str, email: Optional[str]) -> None:
        """Set a user's email when provided (targeted update, no full upsert).

        Used to backfill an existing user's email from the OIDC claim on login
        without re-running the upsert. No-op when ``email`` is falsy so a login
        without the claim never wipes a stored value, and for a row that is not
        a person.
        """
        if not email:
            return
        self._conn.execute(
            text("UPDATE users SET email = :email WHERE user_id = :user_id AND kind = 'user'"),
            {"user_id": user_id, "email": email},
        )

    def find_by_email(self, email: str) -> Optional[dict]:
        """Return the user row whose email matches ``email`` (case-insensitive).

        Used by the add-team-member-by-email flow to resolve an email to its
        ``user_id`` (sub). Persons only. Returns None when no user has that email.
        """
        if not email or not email.strip():
            return None
        result = self._conn.execute(
            text("SELECT * FROM users WHERE lower(email) = lower(:email) AND kind = 'user' LIMIT 1"),
            {"email": email.strip()},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # Pinned agents
    # ------------------------------------------------------------------
    def emails_for(self, user_ids: Iterable[str]) -> dict[str, str]:
        """Map each given user id that has a stored email to that email.

        Args:
            user_ids: Auth ``sub`` values to look up.

        Returns:
            ``{user_id: email}`` for the ids with a non-null email; the rest are absent.
        """
        ids = list(dict.fromkeys(user_ids))
        if not ids:
            return {}
        result = self._conn.execute(
            text("SELECT user_id, email FROM users WHERE user_id = ANY(:ids) AND email IS NOT NULL"),
            {"ids": ids},
        )
        return {row[0]: row[1] for row in result.fetchall()}

    def principal_labels(self, user_ids: Iterable[str]) -> dict[str, str]:
        """Map each given team principal id to ``"Team <name>"``.

        Args:
            user_ids: Any ids; only those with the principal prefix are looked up.

        Returns:
            ``{principal_id: "Team <name>"}`` for principals whose team exists.
        """
        ids = sorted({uid for uid in user_ids if is_principal_id(uid)})
        if not ids:
            return {}
        result = self._conn.execute(
            text(
                "SELECT u.user_id, t.name FROM users u JOIN teams t ON t.id = u.team_id "
                "WHERE u.user_id = ANY(:ids) AND u.kind = 'team'"
            ),
            {"ids": ids},
        )
        return {row[0]: f"Team {row[1]}" for row in result.fetchall()}

    def add_pinned(self, user_id: str, agent_id: str) -> None:
        """Idempotently append ``agent_id`` to ``agent_preferences.pinned``.

        Uses ``@>`` containment so a duplicate add is a no-op rather than a
        silent double-insert. The whole update is a single atomic statement
        so concurrent add_pinned calls on the same user cannot interleave
        into a read-modify-write race.
        """
        self._append_to_jsonb_array(user_id, "pinned", agent_id)

    def remove_pinned(self, user_id: str, agent_id: str) -> None:
        """Remove ``agent_id`` from ``agent_preferences.pinned`` if present."""
        self._remove_from_jsonb_array(user_id, "pinned", [agent_id])

    def remove_pinned_bulk(self, user_id: str, agent_ids: Iterable[str]) -> None:
        """Remove every id in ``agent_ids`` from ``agent_preferences.pinned``.

        No-op if the list is empty. Unknown ids are silently ignored so
        callers can pass the full "stale" set without pre-filtering.
        """
        ids = list(agent_ids)
        if not ids:
            return
        self._remove_from_jsonb_array(user_id, "pinned", ids)

    # ------------------------------------------------------------------
    # Shared-with-me agents
    # ------------------------------------------------------------------
    def add_shared(self, user_id: str, agent_id: str) -> None:
        """Idempotently append ``agent_id`` to ``agent_preferences.shared_with_me``."""
        self._append_to_jsonb_array(user_id, "shared_with_me", agent_id)

    def remove_shared_bulk(self, user_id: str, agent_ids: Iterable[str]) -> None:
        """Bulk-remove from ``agent_preferences.shared_with_me``. Empty list is a no-op."""
        ids = list(agent_ids)
        if not ids:
            return
        self._remove_from_jsonb_array(user_id, "shared_with_me", ids)

    # ------------------------------------------------------------------
    # Combined removal — called when an agent is hard-deleted
    # ------------------------------------------------------------------
    @request_memo.writes("users")
    def remove_agent_from_all(self, user_id: str, agent_id: str) -> None:
        """Remove ``agent_id`` from BOTH pinned and shared_with_me atomically.

        Mirrors the Mongo ``$pull`` that targets both nested array fields
        in one ``update_one`` — see ``docsgpt/api/user/agents/routes.py``
        around the agent-delete path.
        """
        self._conn.execute(
            text(
                """
                UPDATE users
                SET
                    agent_preferences = jsonb_set(
                        jsonb_set(
                            agent_preferences,
                            '{pinned}',
                            COALESCE(
                                (
                                    SELECT jsonb_agg(elem)
                                    FROM jsonb_array_elements(
                                        COALESCE(agent_preferences->'pinned', '[]'::jsonb)
                                    ) AS elem
                                    WHERE (elem #>> '{}') != :agent_id
                                ),
                                '[]'::jsonb
                            )
                        ),
                        '{shared_with_me}',
                        COALESCE(
                            (
                                SELECT jsonb_agg(elem)
                                FROM jsonb_array_elements(
                                    COALESCE(agent_preferences->'shared_with_me', '[]'::jsonb)
                                ) AS elem
                                WHERE (elem #>> '{}') != :agent_id
                            ),
                            '[]'::jsonb
                        )
                    ),
                    updated_at = now()
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user_id, "agent_id": agent_id},
        )

    @request_memo.writes("users")
    def set_default_tool_enabled(
        self, user_id: str, tool_name: str, enabled: bool
    ) -> None:
        """Toggle a default chat tool in ``tool_preferences`` (idempotent)."""
        self.upsert(user_id)
        if enabled:
            self._conn.execute(
                text(
                    """
                    UPDATE users
                    SET tool_preferences = jsonb_set(
                        COALESCE(tool_preferences, '{}'::jsonb),
                        '{disabled_default_tools}',
                        COALESCE(
                            (
                                SELECT jsonb_agg(elem)
                                FROM jsonb_array_elements(
                                    COALESCE(
                                        tool_preferences->'disabled_default_tools',
                                        '[]'::jsonb
                                    )
                                ) AS elem
                                WHERE (elem #>> '{}') != :tool_name
                            ),
                            '[]'::jsonb
                        )
                    ),
                    updated_at = now()
                    WHERE user_id = :user_id
                    """
                ),
                {"user_id": user_id, "tool_name": tool_name},
            )
        else:
            self._conn.execute(
                text(
                    """
                    UPDATE users
                    SET tool_preferences = jsonb_set(
                        COALESCE(tool_preferences, '{}'::jsonb),
                        '{disabled_default_tools}',
                        CASE
                            WHEN COALESCE(
                                tool_preferences->'disabled_default_tools',
                                '[]'::jsonb
                            ) @> to_jsonb(CAST(:tool_name AS text))
                                THEN tool_preferences->'disabled_default_tools'
                            ELSE
                                COALESCE(
                                    tool_preferences->'disabled_default_tools',
                                    '[]'::jsonb
                                ) || to_jsonb(CAST(:tool_name AS text))
                        END
                    ),
                    updated_at = now()
                    WHERE user_id = :user_id
                    """
                ),
                {"user_id": user_id, "tool_name": tool_name},
            )

    @request_memo.writes("users")
    def set_chat_prompt_id(self, user_id: str, prompt_id: str, only_if_unset: bool = False) -> bool:
        """Store the prompt the user's chats use in ``tool_preferences.chat_prompt_id``.

        It sits beside ``disabled_default_tools``: both are the user's chat
        settings. The caller validates the id (a preset name or a prompt the
        user can read); the other keys are kept.

        Args:
            user_id: Auth-provider ``sub``.
            prompt_id: A preset name or a prompt's canonical UUID.
            only_if_unset: Write only when no chat prompt was ever stored (no
                non-empty string under the key), checked in the same statement
                so a choice saved concurrently is never overwritten.

        Returns:
            bool: Whether the value was written; always true without
            ``only_if_unset``.
        """
        self.upsert(user_id)
        unset_only = (
            """
                  AND (jsonb_typeof(COALESCE(tool_preferences, '{}'::jsonb) -> 'chat_prompt_id')
                           IS DISTINCT FROM 'string'
                       OR tool_preferences ->> 'chat_prompt_id' = '')
            """
            if only_if_unset
            else ""
        )
        result = self._conn.execute(
            text(
                f"""
                UPDATE users
                SET tool_preferences = COALESCE(tool_preferences, '{{}}'::jsonb)
                        || jsonb_build_object('chat_prompt_id', CAST(:prompt_id AS text)),
                    updated_at = now()
                WHERE user_id = :user_id
                {unset_only}
                """
            ),
            {"user_id": user_id, "prompt_id": prompt_id},
        )
        return result.rowcount > 0

    @request_memo.writes("users")
    def set_task_model_id(self, user_id: str, model_id: Optional[str]) -> None:
        """Store the model the user's DocsGPT jobs run on in ``tool_preferences.task_model_id``.

        The caller validates the id (a model the user can use). ``None``
        removes the key, so the instance's task model applies again; the
        other keys are kept.

        Args:
            user_id: Auth-provider ``sub``.
            model_id: A model id, or ``None`` to use the instance's.
        """
        self.upsert(user_id)
        if model_id is None:
            statement = """
                UPDATE users
                SET tool_preferences = COALESCE(tool_preferences, '{}'::jsonb) - 'task_model_id',
                    updated_at = now()
                WHERE user_id = :user_id
            """
        else:
            statement = """
                UPDATE users
                SET tool_preferences = COALESCE(tool_preferences, '{}'::jsonb)
                        || jsonb_build_object('task_model_id', CAST(:model_id AS text)),
                    updated_at = now()
                WHERE user_id = :user_id
            """
        self._conn.execute(text(statement), {"user_id": user_id, "model_id": model_id})

    # ------------------------------------------------------------------
    # SCIM provisioning
    # ------------------------------------------------------------------
    @request_memo.writes("users")
    def create(self, user_id: str, active: bool = True) -> Optional[dict]:
        """Insert a new user row; ``None`` means a user with that id already exists.

        SCIM ``userName`` is case-insensitive (caseExact=false), so a row that
        differs only by case counts as a duplicate. The pre-check keeps SCIM
        from provisioning a second row for a user the OIDC login already
        created under different casing; the ``ON CONFLICT`` clause remains an
        exact-match backstop for the concurrent-insert race. An id with the
        team principal prefix is refused the same way (it is reserved).
        """
        if is_principal_id(user_id) or is_principal_id(str(user_id).lower()):
            return None
        existing = self._conn.execute(
            text("SELECT 1 FROM users WHERE lower(user_id) = lower(:user_id)"),
            {"user_id": user_id},
        ).first()
        if existing is not None:
            return None
        result = self._conn.execute(
            text(
                """
                INSERT INTO users (user_id, agent_preferences, active)
                VALUES (:user_id, CAST(:default_prefs AS jsonb), :active)
                ON CONFLICT (user_id) DO NOTHING
                RETURNING *
                """
            ),
            {"user_id": user_id, "default_prefs": _DEFAULT_PREFERENCES, "active": active},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def get_by_pk(self, pk: str) -> Optional[dict]:
        """Return the person row by primary-key ``id``, or ``None``.

        SCIM is its only caller, so a row that is not a person (a team
        principal, ``__system__``) reads as missing, and so do malformed UUIDs.
        """
        canonical = _canonical_uuid(pk)
        if canonical is None:
            return None
        result = self._conn.execute(
            text("SELECT * FROM users WHERE id = CAST(:pk AS uuid) AND kind = 'user'"),
            {"pk": canonical},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    @request_memo.writes("users")
    def set_active(self, pk: str, active: bool) -> Optional[dict]:
        """Set ``active`` on the person row with primary-key ``id`` and return the updated row.

        A row that is not a person is left alone and ``None`` is returned.
        """
        canonical = _canonical_uuid(pk)
        if canonical is None:
            return None
        result = self._conn.execute(
            text(
                """
                UPDATE users
                SET active = :active, updated_at = now()
                WHERE id = CAST(:pk AS uuid) AND kind = 'user'
                RETURNING *
                """
            ),
            {"pk": canonical, "active": active},
        )
        row = result.fetchone()
        return row_to_dict(row) if row is not None else None

    def has_shared(self, user_id: str, agent_id: str) -> bool:
        """Whether ``agent_id`` is in ``user_id``'s ``agent_preferences.shared_with_me``.

        The entry is written when the user opens the agent's share link.

        Args:
            user_id: Auth-provider ``sub``.
            agent_id: The agent's id.

        Returns:
            True when the user opened that agent's share link.
        """
        if not user_id or not agent_id:
            return False
        row = self._conn.execute(
            text(
                "SELECT 1 FROM users WHERE user_id = :user_id "
                "AND COALESCE(agent_preferences->'shared_with_me', '[]'::jsonb) @> to_jsonb(CAST(:agent_id AS text))"
            ),
            {"user_id": user_id, "agent_id": str(agent_id).lower()},
        ).first()
        return row is not None

    def deactivated_among(self, user_ids: Iterable[str]) -> set[str]:
        """Return the ids in ``user_ids`` whose account is deactivated.

        An id with no row counts as active, as for personal access tokens.

        Args:
            user_ids: Auth-provider ``sub`` values.

        Returns:
            The subset with ``active = false``.
        """
        ids = sorted({str(user_id) for user_id in user_ids if user_id})
        if not ids:
            return set()
        rows = self._conn.execute(
            text("SELECT user_id FROM users WHERE user_id = ANY(:ids) AND active = false"),
            {"ids": ids},
        ).fetchall()
        return {row[0] for row in rows}

    def account_state(self, user_id: str) -> tuple[bool, list[str]]:
        """Return whether an account is active and the elevated roles granted to it, in one query.

        Read on every signed-in request. An id with no row counts as active, as in
        :meth:`deactivated_among`.

        Args:
            user_id: Auth-provider ``sub``.

        Returns:
            ``(active, roles)``; ``roles`` as in ``UserRolesRepository.role_names_for``.
        """
        row = self._conn.execute(
            text(
                "SELECT NOT EXISTS (SELECT 1 FROM users WHERE user_id = :user_id AND active = false), "
                "ARRAY(SELECT DISTINCT role FROM user_roles WHERE user_id = :user_id)"
            ),
            {"user_id": user_id},
        ).one()
        return bool(row[0]), list(row[1])

    def list_paginated(
        self, user_name: Optional[str], offset: int, limit: int
    ) -> tuple[int, list[dict]]:
        """Return ``(total, page)`` of person rows ordered by ``created_at, id``; optional exact ``user_id`` filter.

        SCIM is its only caller: team principals and ``__system__`` are never listed.
        """
        where = "WHERE kind = 'user'"
        filter_params: dict = {}
        if user_name is not None:
            # SCIM userName is case-insensitive (caseExact=false); match on
            # lower(user_id) so the IdP finds the account regardless of casing.
            where += " AND lower(user_id) = lower(:user_name)"
            filter_params = {"user_name": user_name}
        total = self._conn.execute(
            text(f"SELECT count(*) FROM users {where}"), filter_params
        ).scalar_one()
        result = self._conn.execute(
            text(
                f"""
                SELECT * FROM users
                {where}
                ORDER BY created_at, id
                LIMIT :limit OFFSET :offset
                """
            ),
            {**filter_params, "limit": limit, "offset": offset},
        )
        return int(total), [row_to_dict(row) for row in result.fetchall()]

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------
    @request_memo.writes("users")
    def _append_to_jsonb_array(self, user_id: str, key: str, agent_id: str) -> None:
        """Idempotent append of ``agent_id`` to ``agent_preferences.<key>``.

        The ``key`` argument is NOT user input — it's hard-coded by the
        calling method (``pinned`` / ``shared_with_me``). It goes into the
        SQL literal because ``jsonb_set`` requires a path literal, not a
        bind parameter. This is safe as long as callers never pass
        untrusted strings for ``key``.
        """
        if key not in ("pinned", "shared_with_me"):
            raise ValueError(f"unsupported jsonb key: {key!r}")
        self._conn.execute(
            text(
                f"""
                UPDATE users
                SET
                    agent_preferences = jsonb_set(
                        agent_preferences,
                        '{{{key}}}',
                        CASE
                            WHEN agent_preferences->'{key}' @> to_jsonb(CAST(:agent_id AS text))
                                THEN agent_preferences->'{key}'
                            ELSE
                                COALESCE(agent_preferences->'{key}', '[]'::jsonb)
                                || to_jsonb(CAST(:agent_id AS text))
                        END
                    ),
                    updated_at = now()
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user_id, "agent_id": agent_id},
        )

    @request_memo.writes("users")
    def _remove_from_jsonb_array(
        self, user_id: str, key: str, agent_ids: list[str]
    ) -> None:
        """Remove every id in ``agent_ids`` from ``agent_preferences.<key>``."""
        if key not in ("pinned", "shared_with_me"):
            raise ValueError(f"unsupported jsonb key: {key!r}")
        self._conn.execute(
            text(
                f"""
                UPDATE users
                SET
                    agent_preferences = jsonb_set(
                        agent_preferences,
                        '{{{key}}}',
                        COALESCE(
                            (
                                SELECT jsonb_agg(elem)
                                FROM jsonb_array_elements(
                                    COALESCE(agent_preferences->'{key}', '[]'::jsonb)
                                ) AS elem
                                WHERE NOT ((elem #>> '{{}}') = ANY(:agent_ids))
                            ),
                            '[]'::jsonb
                        )
                    ),
                    updated_at = now()
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user_id, "agent_ids": agent_ids},
        )
