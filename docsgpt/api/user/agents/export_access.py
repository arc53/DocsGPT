"""The caller's own access to every item an agent YAML file would carry."""

from __future__ import annotations

from typing import Any

from flask import has_request_context, request
from sqlalchemy import Connection

from docsgpt.api.pat.rules import allowed_ids
from docsgpt.api.user.resource_access import resolve
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.workspaces.outside import POLICY_LOCKED, team_policy
from docsgpt.workspaces.principal import team_of_principal
from docsgpt.workspaces.roles import role_at_least, team_role_for


class ExportAccessDenied(Exception):
    """Refuse the entire file without identifying a private or deleted dependency."""

    code = "export_access_required"
    message = (
        "You need Editor access to the agent and every item it uses. "
        "Ask a colleague with access to export it, or request Editor access to the missing items."
    )

    def __init__(self) -> None:
        super().__init__(self.message)


def check_token(family: str, item_id: str) -> None:
    """Apply a personal access token's resource filter inside the exported graph too."""
    if has_request_context():
        allowed = allowed_ids(request, family)
        if allowed is not None and item_id.lower() not in allowed:
            raise ExportAccessDenied()


class ExportAccess:
    """Authorize as the person exporting. Only after that, read an item under its own owner.

    An agent's owner or a sponsor can supply access for a run, never for an
    export. The cache lasts for one export, including repeated node references.
    """

    def __init__(self, conn: Connection, actor: str, owner: str) -> None:
        self.conn = conn
        self.actor = actor
        self.owner = owner
        self._teams: dict[str, str] = {}
        self._rows: dict[tuple[str, str], dict] = {}

    def check_owner(self, owner: str) -> str:
        """Require the caller's own tree, or Editor membership of an unlocked team.

        Returns:
            The role, so team model endpoints can be restricted to Admins.
        """
        team = team_of_principal(owner)
        if team:
            if team not in self._teams:
                # A direct internal serialization may run as the principal. HTTP always passes the caller.
                role = "owner" if self.actor == owner else team_role_for(self.conn, self.actor, team)
                if not role_at_least(role, "editor") or team_policy(self.conn, team, lock="share") == POLICY_LOCKED:
                    raise ExportAccessDenied()
                self._teams[team] = role
            return self._teams[team]
        if not owner or owner != self.actor:
            raise ExportAccessDenied()
        return "owner"

    def agent(self, agent: dict[str, Any]) -> None:
        """Check the owner of the row read after the route's initial access check."""
        check_token("agents", str(agent["id"]))
        if agent.get("user_id") != self.owner:
            raise ExportAccessDenied()
        if self.actor != self.owner:
            access = resolve(self.conn, "agent", str(agent["id"]), self.actor)
            if not access or not access.can("export") or access.owner_id != self.owner:
                raise ExportAccessDenied()
        if team_of_principal(self.owner):
            self.check_owner(self.owner)

    def row(self, kind: str, item_id: str) -> dict:
        """Load an editable prompt, tool or source. A stale grant must never authorize another owner's row."""
        key = (kind, item_id)
        if key not in self._rows:
            access = resolve(self.conn, kind, item_id, self.actor)
            if not access or not access.can("edit"):
                raise ExportAccessDenied()
            check_token(f"{kind}s", access.resource_id)
            if access.team_id:
                self.check_owner(access.owner_id)
            repo = {"source": SourcesRepository, "tool": UserToolsRepository, "prompt": PromptsRepository}[kind]
            row = repo(self.conn).get(access.resource_id, access.owner_id)
            if not row:
                raise ExportAccessDenied()
            self._rows[key] = row
        return self._rows[key]

    def folders(self, ids: list[str]) -> dict[str, str]:
        """Check the tree and all sources in its subfolders, including a stale filing after a share ends."""
        from docsgpt.api.user.folder_knowledge import _load_folders

        if not ids:
            return {}
        owners, filings = _load_folders(self.conn, ids)
        if set(owners) != set(ids):
            raise ExportAccessDenied()
        for owner in set(owners.values()):
            self.check_owner(owner)
        for _, tree_owner, source_id, owner, *_ in filings:
            if owner == tree_owner:
                # Already checked this whole tree's owner. No need to fetch every source row.
                check_token("sources", source_id)
            else:
                self.row("source", source_id)
        return owners
