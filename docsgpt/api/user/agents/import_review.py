"""Detect destructive imports against the actual agent and graph, independent of the file's age."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections import Counter
from dataclasses import dataclass
from typing import NamedTuple, Optional

from sqlalchemy import Connection

from docsgpt.api.user.resource_access import agent_refs
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository


class ImportRefused(Exception):
    """An import would break a save rule or needs an explicit decision. Nothing is committed."""

    def __init__(self, body: dict, status: int) -> None:
        super().__init__(body.get("message") or body.get("error") or "import_refused")
        self.body = body
        self.status = status


class Dependency(NamedTuple):
    """One reference on the agent (empty step) or on a specific workflow step."""

    step: str
    kind: str
    item: str


def _people(ask: object) -> list[str]:
    """Only a named recipient is a dependency. Never return names in a review."""
    if not isinstance(ask, dict) or ask.get("mode") != "people":
        return []
    return [p for p in ask.get("people") or [] if isinstance(p, str) and p]


def dependencies(agent: dict, nodes: list[dict]) -> set[Dependency]:
    """Collect live or proposed references, keeping the same item on different steps distinct."""
    from docsgpt.api.user.workflows.routes import _node_folder_refs, _node_refs, _node_settings

    refs = {Dependency("", k, rid.lower()) for k, rid in agent_refs(agent) if rid != "default"}
    refs.update(Dependency("", "folder", str(f).lower()) for f in agent.get("knowledge_folder_ids") or [])
    refs.update(Dependency("", "model", str(m)) for m in agent.get("models") or [] if m)
    if default := agent.get("default_model_id"):
        refs.add(Dependency("", "default_model", str(default)))
    approvals = (agent.get("config") or {}).get("unattended_approvals")
    if isinstance(approvals, dict):
        refs.update(Dependency("", "approver", p) for p in _people(approvals.get("ask")))
    if agent.get("agent_type") == "workflow" and agent.get("workflow_id"):
        refs.add(Dependency("", "workflow", str(agent["workflow_id"])))
        for node in nodes:
            step = str(node["id"])
            refs.update(Dependency(step, k, rid.lower()) for k, rid in _node_refs([node]) if rid != "default")
            refs.update(Dependency(step, "folder", fid) for fid in _node_folder_refs([node]))
            if node.get("type") == "ask_person":
                refs.update(Dependency(step, "approver", p) for p in _people(_node_settings(node).get("ask")))
    return refs


def stale_review() -> ImportRefused:
    """Return a conflict that requires a new plan, never a fallback to creation or another target."""
    return ImportRefused({
        "success": False, "error": "import_review_stale",
        "message": "The file, destination or changes no longer match your review. Review the import again.",
    }, 409)


@dataclass
class ImportTarget:
    """A snapshot taken before an import writes any dependencies or replaces a graph version."""

    agent: dict
    workflow: Optional[dict]
    nodes: list[dict]
    matched_by: Optional[str]

    @classmethod
    def read(
        cls, conn: Connection, owner: str, target: dict, metadata: dict, *, lock: bool = False,
    ) -> ImportTarget:
        """Read the agent and its graph, holding both rows through apply after the owner lock.

        Args:
            conn: The plan or apply transaction.
            owner: The destination workspace's owner.
            target: The match found in that workspace.
            metadata: The file's metadata. A slug match must still be true after locking.
            lock: True on apply. A plan never locks or writes.
        """
        from docsgpt.api.user.workflows.routes import stored_nodes

        aid = target.get("agent_id")
        if not aid:
            return cls({}, None, [], None)
        agents = AgentsRepository(conn)
        agent = agents.get_for_update(aid) if lock else agents.get(aid, owner)
        if not agent or agent["user_id"] != owner:
            raise stale_review()
        if target["matched_by"] == "slug" and agent.get("slug") != str(metadata.get("slug")):
            raise stale_review()
        target["status"] = agent.get("status")
        workflow = None
        if wid := agent.get("workflow_id"):
            workflows = WorkflowsRepository(conn)
            workflow = workflows.get_for_update(str(wid)) if lock else workflows.get(str(wid), owner)
            if workflow and workflow["user_id"] != owner:
                raise stale_review()
        return cls(agent, workflow, stored_nodes(conn, workflow), target["matched_by"])

    def review(self, actor: str, owner: str, document: str, metadata: dict, fields: dict, nodes: list[dict]) -> dict:
        """Report losses by kind and step, signing the exact changes without exposing private ids.

        Args:
            actor: The person importing.
            owner: The destination workspace owner.
            document: The submitted YAML bytes decoded as UTF-8.
            metadata: The file's metadata, for detecting an id from another agent.
            fields: The proposed agent fields.
            nodes: The proposed graph in builder shape, including the unchanged graph when kept.

        Returns:
            A review token and the safe information a caller needs to make a decision.
        """
        before = dependencies(self.agent, self.nodes)
        after = dependencies({**self.agent, **fields}, nodes)
        lost = before - after
        titles = {str(n["id"]): n.get("title") or str(n["id"]) for n in self.nodes}
        removals = []
        counts = Counter((ref.step, ref.kind) for ref in lost)
        for (step, kind), count in sorted(counts.items()):
            entry = {"kind": kind, "count": count}
            if step:
                entry.update(step_id=step, step_title=titles[step])
            removals.append(entry)
        collision = self.matched_by == "slug" and bool(metadata.get("id"))
        # Bind the same file and actor, current agent revision, workflow version and actual *identities* lost.
        # Created ids are intentionally absent: a plan cannot know them, and they cannot be on the live target.
        revision = {k: self.agent.get(k) for k in ("id", "name", "slug", "status", "updated_at", "workflow_id")}
        payload = json.dumps([
            actor, owner, hashlib.sha256(document.encode()).hexdigest(), self.matched_by, revision,
            (self.workflow or {}).get("current_graph_version"), sorted(before), sorted(lost),
        ], default=str, separators=(",", ":")).encode()
        token = hmac.new(
            settings.JWT_SECRET_KEY.encode(), b"docsgpt:import-review:v1\0" + payload, "sha256",
        ).hexdigest()
        return {
            "token": token, "target_name": self.agent.get("name"),
            "slug_collision": collision, "removals": removals,
        }


def require_confirmation(review: dict, resolution: dict) -> None:
    """Reject stale decisions, and require explicit consent for the exact set of identified losses."""
    confirmed = resolution.get("confirm_removals")
    for supplied in (resolution.get("review_token"), confirmed):
        if isinstance(supplied, str) and len(supplied) == 64:
            if not hmac.compare_digest(supplied.encode(), review["token"].encode()):
                raise stale_review()
    if (review["removals"] or review["slug_collision"]) and confirmed != review["token"]:
        raise ImportRefused({
            "success": False, "error": "import_confirmation_required", "review": review,
            "message": "Review the target and the items this import removes. Resolve them or confirm the changes.",
        }, 409)
