"""Detect destructive imports against the actual agent and graph, independent of the file's age."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import NamedTuple, Optional

from sqlalchemy import Connection

from docsgpt.api.user.resource_access import REF_USE_ACTION, agent_refs, ref_access, resolve
from docsgpt.core.secret_key import resolve_jwt_secret_key
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.agents import BOOKKEEPING_COLUMNS, AgentsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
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
            if node.get("type") == "agent" and (model := _node_settings(node).get("model_id")):
                refs.add(Dependency(step, "model", str(model)))
            if node.get("type") == "ask_person":
                refs.update(Dependency(step, "approver", p) for p in _people(_node_settings(node).get("ask")))
    return refs


def source_key(entry: dict) -> str:
    """Use the unique key for same-named sources and the original name for older files."""
    key = entry.get("key")
    return key if isinstance(key, str) and key else str(entry.get("name") or "")


def _same_item(conn: Connection, kind: str, owner: str, rid: str, entry: dict) -> bool:
    """Match the same fields as normal reuse. Never edit another owner's item from a file."""
    if kind == "source":
        row = SourcesRepository(conn).get(rid, owner)
        # Source exports write an empty string for a missing type.
        return bool(
            row and row.get("name") == entry.get("name") and (row.get("type") or "") == (entry.get("type") or "")
        )
    if kind == "tool":
        row = UserToolsRepository(conn).get(rid, owner)
        return bool(row and row["name"] == entry.get("type") and (row.get("custom_name") or "") == entry.get("name"))
    row = PromptsRepository(conn).get(rid, owner)
    return bool(row and row.get("name") == entry.get("name") and row.get("content") == entry.get("content"))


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
        # The slug column ignores case, as the lookup that made this match does.
        if target["matched_by"] == "slug" and str(agent.get("slug")).lower() != str(metadata.get("slug")).lower():
            raise stale_review()
        target["status"] = agent.get("status")
        workflow = None
        if wid := agent.get("workflow_id"):
            workflows = WorkflowsRepository(conn)
            workflow = workflows.get_for_update(str(wid)) if lock else workflows.get(str(wid), owner)
            if workflow and workflow["user_id"] != owner:
                raise stale_review()
        return cls(agent, workflow, stored_nodes(conn, workflow), target["matched_by"])

    def retained(self, conn: Connection, actor: str, spec: dict) -> dict[tuple[str, str], str]:
        """Keep a matching file ref only where this exact agent already uses it with current access.

        A workflow key may be used by several steps. It is safe to resolve it to a shared item only
        when *every* use was already there. A new use, changed prompt or revoked share falls back to
        normal destination-only matching and the loss review. A slug never proves identity.
        """
        from docsgpt.api.user.workflows.routes import _node_refs

        if self.matched_by != "id":
            return {}
        graph = spec.get("agent_type") == "workflow"
        holder_type, holder = ("workflow", self.workflow) if graph else ("agent", self.agent)
        if not holder or graph != (self.agent.get("agent_type") == "workflow"):
            return {}
        before = dependencies(self.agent, self.nodes)
        uses: dict[tuple[str, str], set[str]] = defaultdict(set)
        if graph:
            for node in (spec.get("workflow") or {}).get("nodes") or []:
                config = node.get("config")
                if isinstance(config, dict):
                    for key in _node_refs([{"type": node.get("type"), "data": config}]):
                        uses[key].add(str(node.get("id")))

        entries = [
            ("source", source_key(src), src) for src in spec.get("sources") or [] if src.get("type") != "folder"
        ]
        entries.extend(("tool", f"tool-{i}", t) for i, t in enumerate(spec.get("tools") or []) if not t.get("builtin"))
        if graph:
            entries.extend(("prompt", str(p.get("key")), p) for p in spec.get("prompts") or [] if isinstance(p, dict))
        elif isinstance(spec.get("prompt"), dict):
            entries.append(("prompt", "", spec["prompt"]))
        counts = Counter((kind, key) for kind, key, _ in entries)
        retained = {}
        for kind, key, entry in entries:
            rid = str(entry.get("ref") or "").lower()
            steps = uses[kind, key] if graph else {""}
            if not rid or not steps or counts[kind, key] != 1:
                continue
            if any(Dependency(step, kind, rid) not in before for step in steps):
                continue
            access = resolve(conn, kind, rid, actor)
            if not access or not access.can(REF_USE_ACTION[kind]):
                continue
            if not ref_access(conn, holder_type, holder, kind, rid).principal:
                continue
            if _same_item(conn, kind, access.owner_id, rid, entry):
                retained[kind, key] = rid
        return retained

    def review(
        self, actor: str, owner: str, document: str, metadata: dict, fields: dict, nodes: list[dict],
        *, deletes_workflow: bool,
    ) -> dict:
        """Report losses by kind and step, signing the exact changes without exposing private ids.

        Args:
            actor: The person importing.
            owner: The destination workspace owner.
            document: The submitted YAML bytes decoded as UTF-8.
            metadata: The file's metadata, for detecting an id from another agent.
            fields: The proposed agent fields.
            nodes: The proposed graph in builder shape, including the unchanged graph when kept.
            deletes_workflow: Unlinking would also delete the last copy, its history and its artifacts.

        Returns:
            A review token and the safe information a caller needs to make a decision.
        """
        before = dependencies(self.agent, self.nodes)
        after = dependencies({**self.agent, **fields}, nodes)
        # The workflow default and surviving steps have their own, stronger model decision gate.
        # Removing a whole step still requires reviewing its lost model.
        surviving = {str(n["id"]) for n in nodes if n.get("type") == "agent"}
        lost = {
            d for d in before - after
            if not (d.kind == "model" and d.step and d.step in surviving)
            and not (d.kind == "default_model" and fields.get("agent_type") == "workflow")
        }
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
        # Multiple writes in one transaction share the same Postgres now(). Include the
        # content as well as updated_at, excluding usage counters and credentials.
        revision = {k: v for k, v in self.agent.items() if k not in BOOKKEEPING_COLUMNS or k == "slug"}
        payload = json.dumps([
            actor, owner, hashlib.sha256(document.encode()).hexdigest(), self.matched_by, revision,
            (self.workflow or {}).get("current_graph_version"), sorted(before), sorted(lost), deletes_workflow,
        ], default=str, sort_keys=True, separators=(",", ":")).encode()
        secret = resolve_jwt_secret_key(settings.JWT_SECRET_KEY, settings.DEPLOYMENT_TYPE)
        token = hmac.new(secret.encode(), b"docsgpt:import-review:v1\0" + payload, "sha256").hexdigest()
        return {
            "token": token, "target_name": self.agent.get("name"),
            "slug_collision": collision, "removals": removals, "deletes_workflow": deletes_workflow,
        }


def require_confirmation(review: dict, resolution: dict) -> None:
    """Reject stale decisions, and require explicit consent for the exact set of identified losses."""
    confirmed = resolution.get("confirm_removals")
    if "review_token" in resolution:
        supplied = resolution["review_token"]
        if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode(), review["token"].encode()):
            raise stale_review()
    if isinstance(confirmed, str) and len(confirmed) == 64:
        if not hmac.compare_digest(confirmed.encode(), review["token"].encode()):
            raise stale_review()
    needs_confirmation = review["removals"] or review["slug_collision"] or review["deletes_workflow"]
    if needs_confirmation and confirmed != review["token"]:
        raise ImportRefused({
            "success": False, "error": "import_confirmation_required", "review": review,
            "message": "Review the target and the items this import removes. Resolve them or confirm the changes.",
        }, 409)
