"""The caller's own access to every item an agent YAML file would carry."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Optional

from flask import has_request_context, request
from sqlalchemy import Connection

from docsgpt.api.pat.rules import allowed_ids
from docsgpt.api.user.resource_access import (
    REASON_TEAM_LOCKED, best_effort, ref_names, resolve, resource_owner, resource_states, sponsor_key,
)
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.workspaces.outside import POLICY_LOCKED, team_policy
from docsgpt.workspaces.principal import team_of_principal
from docsgpt.workspaces.roles import role_at_least, team_role_for

#: Owners of template items. Nobody can be given access to one, and a run of an adopted copy leaves them out.
SYSTEM_OWNERS = frozenset({"system", "__system__"})

#: Why an item blocks the file. Someone can give the caller Editor access to it.
REASON_ACCESS = "access"
#: Nobody can: a custom model, a personal folder or a workflow is never shared on its own.
REASON_PRIVATE = "private"
#: The personal access token in use doesn't cover it.
REASON_TOKEN = "token"

_REASON_MESSAGES = (
    (REASON_ACCESS, "You need Editor access to: {items}. "
                    "Ask for it, or ask a colleague who has it to export the agent."),
    (REASON_PRIVATE, "Only the owner can export: {items}. Access to these can't be shared. "
                     "Ask the owner to export the agent, or take them off it first."),
    (REASON_TEAM_LOCKED, "A locked team's items can't be exported: {items}. "
                         "The team has to unlock first, or take them off the agent."),
    (REASON_TOKEN, "This access token doesn't cover: {items}. Use one that does."),
)


class ExportAccessDenied(Exception):
    """Refuse the entire file, naming the items that block it.

    Attributes:
        items: Per item ``{type, id, name, reason}``. ``name`` is None where the caller may not learn it.
            Empty when the agent itself is what the caller can't export.
    """

    code = "export_access_required"
    message = (
        "You need Editor access to the agent and every item it uses. "
        "Ask a colleague with access to export it, or request Editor access to the missing items."
    )

    def __init__(self, items: Iterable[dict] = ()) -> None:
        self.items = list(items)
        parts = []
        for reason, template in _REASON_MESSAGES:
            labels = [
                f"{i['type'].capitalize()} \"{i['name']}\"" if i["name"] else f"{i['type'].capitalize()} {i['id']}"
                for i in self.items if i["reason"] == reason
            ]
            if labels:
                parts.append(template.format(items=", ".join(labels)))
        if parts:
            self.message = " ".join(parts)
        super().__init__(self.message)


def token_covers(family: str, item_id: str) -> bool:
    """Apply a personal access token's resource filter inside the exported graph too."""
    allowed = allowed_ids(request, family) if has_request_context() else None
    return allowed is None or item_id.lower() in allowed


class ExportAccess:
    """Authorize as the person exporting. Only after that, read an item under its own owner.

    An agent's owner or a sponsor can supply access for a run, never for an
    export. An item the caller may not export is recorded and left out of
    what the serializers see, and :meth:`require_complete` then refuses the
    file. A deleted item, or a template's, is only left out: no run uses it.
    The cache lasts for one export, including repeated node references.
    """

    def __init__(self, conn: Connection, actor: str, owner: str) -> None:
        self.conn = conn
        self.actor = actor
        self.owner = owner
        #: What names the items: the agent, or its workflow while the graph is read.
        self.holder: tuple[str, dict] = ("agent", {})
        self._teams: dict[str, str] = {}
        self._rows: dict[tuple[str, str], Optional[dict]] = {}
        self._attached: set[tuple[str, str]] = set()
        self._blocked: dict[tuple[str, str], dict] = {}

    def block(self, kind: str, item_id: str, reason: str, name: Optional[str] = None) -> None:
        """Record an item that refuses the file.

        Args:
            kind: ``source``, ``tool``, ``prompt``, ``folder``, ``model``, ``workflow`` or ``agent``.
            item_id: Its id, as the agent or graph carries it.
            reason: One of the reasons above, or ``team_locked``.
            name: Its name, only when the caller may learn it.
        """
        self._blocked.setdefault(
            (kind, item_id.lower()), {"type": kind, "id": item_id, "name": name, "reason": reason},
        )

    def owner_refusal(self, owner: str) -> Optional[str]:
        """Require the caller's own tree, or Editor membership of an unlocked team.

        Args:
            owner: The item's owner.

        Returns:
            None when the caller may export the owner's items, else the reason.
        """
        team = team_of_principal(owner)
        if not team:
            return None if owner and owner == self.actor else REASON_PRIVATE
        if team not in self._teams:
            # A direct internal serialization may run as the principal. HTTP always passes the caller.
            role = "owner" if self.actor == owner else team_role_for(self.conn, self.actor, team)
            if not role_at_least(role, "editor"):
                return REASON_ACCESS
            if team_policy(self.conn, team, lock="share") == POLICY_LOCKED:
                return REASON_TEAM_LOCKED
            self._teams[team] = role
        return None

    def role(self, owner: str) -> str:
        """The caller's role on what ``owner`` owns, once :meth:`owner_refusal` passed it.

        Args:
            owner: A person or a team's principal.

        Returns:
            The role, so team model endpoints can be restricted to Admins.
        """
        return self._teams.get(team_of_principal(owner) or "", "owner")

    def agent(self, agent: dict[str, Any]) -> None:
        """Check the owner of the row read after the route's initial access check."""
        self.holder = ("agent", agent)
        if not token_covers("agents", str(agent["id"])):
            self.block("agent", str(agent["id"]), REASON_TOKEN)
            self.require_complete()
        if agent.get("user_id") != self.owner:
            raise ExportAccessDenied()
        if self.actor != self.owner:
            access = resolve(self.conn, "agent", str(agent["id"]), self.actor)
            if not access or not access.can("export") or access.owner_id != self.owner:
                raise ExportAccessDenied()
        if team_of_principal(self.owner) and self.owner_refusal(self.owner):
            raise ExportAccessDenied()

    def row(self, kind: str, item_id: str) -> Optional[dict]:
        """An editable prompt, tool or source attached to the agent or a step.

        Args:
            kind: ``source``, ``tool`` or ``prompt``.
            item_id: The referenced id.

        Returns:
            The row, or None to leave the reference out: it no longer resolves, or it refuses the file.
        """
        self._attached.add((kind, item_id.lower()))
        return self._item(kind, item_id)

    def _item(self, kind: str, item_id: str) -> Optional[dict]:
        key = (kind, item_id.lower())
        if key not in self._rows:
            self._rows[key] = self._read(kind, item_id)
        return self._rows[key]

    def _read(self, kind: str, item_id: str) -> Optional[dict]:
        """Load one item. A stale grant must never authorize another owner's row."""
        access = resolve(self.conn, kind, item_id, self.actor)
        row = None
        if access and access.can("edit"):
            repo = {"source": SourcesRepository, "tool": UserToolsRepository, "prompt": PromptsRepository}[kind]
            row = repo(self.conn).get(access.resource_id, access.owner_id)
        if not row:
            owner = resource_owner(self.conn, kind, item_id)
            # A deleted item reads as nobody's, as in ``ref_access``. A template's is usable only through a grant.
            if owner is not None and (access or owner not in SYSTEM_OWNERS):
                self.block(kind, item_id, REASON_ACCESS)
            return None
        if not token_covers(f"{kind}s", access.resource_id):
            self.block(kind, item_id, REASON_TOKEN)
            return None
        if access.team_id and (reason := self.owner_refusal(access.owner_id)):
            self.block(kind, item_id, reason)
            return None
        return row

    def folders(self, ids: list[str]) -> dict[str, str]:
        """Check the tree and all sources in its subfolders, including a stale filing after a share ends.

        Args:
            ids: Lower-case folder ids.

        Returns:
            ``folder_id -> owner`` of the ones the caller may export. Deleted folders are left out.
        """
        from docsgpt.api.user.folder_knowledge import _load_folders

        ids = [fid for fid in ids if looks_like_uuid(fid)]
        if not ids:
            return {}
        owners, filings = _load_folders(self.conn, ids)
        allowed = {}
        for fid, owner in owners.items():
            if reason := self.owner_refusal(owner):
                # The pages that show a holder's folders name them whoever owns them.
                self.block("folder", fid, reason, ref_names(self.conn, [("folder", fid)]).get(f"folder:{fid}"))
            else:
                allowed[fid] = owner
        for root, tree_owner, source_id, owner, *_ in filings:
            if root.lower() not in allowed:
                continue
            if owner != tree_owner:
                self._item("source", source_id)
            elif not token_covers("sources", source_id):
                # This whole tree's owner is checked. No need to fetch every source row.
                self.block("source", source_id, REASON_TOKEN)
        return allowed

    def require_complete(self) -> None:
        """Refuse the file if anything in it was blocked.

        Raises:
            ExportAccessDenied: With every blocked item, named by the rule the agent and workflow pages use.
        """
        if not self._blocked:
            return
        holder_type, holder = self.holder
        # A token gets no names outside its reach.
        unnamed = {
            key: item for key, item in self._blocked.items() if not item["name"] and item["reason"] != REASON_TOKEN
        }
        attached = [key for key in unnamed if key in self._attached]
        states = best_effort(
            self.conn, "the names of the items that block an export",
            lambda: resource_states(self.conn, holder_type, holder, attached, self.actor), [],
        )
        by_key = {state["key"]: state for state in states}
        for (kind, rid), item in unnamed.items():
            if state := by_key.get(sponsor_key(kind, rid)):
                item["name"] = state["name"]
                if state["reason"] == REASON_TEAM_LOCKED:
                    item["reason"] = REASON_TEAM_LOCKED
            elif resolve(self.conn, kind, rid, self.actor):
                # It reaches the agent through a folder, which names no sources.
                item["name"] = ref_names(self.conn, [(kind, rid)]).get(sponsor_key(kind, rid))
        raise ExportAccessDenied(self._blocked.values())
