"""Resolve workflow step models without turning a lost selection into implicit inheritance."""

from __future__ import annotations

from typing import Optional

from sqlalchemy import Connection

from docsgpt.api.user.agents.import_review import ImportRefused
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_utils import model_is_usable
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.user_custom_models import UserCustomModelsRepository


def _enabled_custom(row: Optional[dict], owner: str) -> bool:
    """Match the registry: a key that no longer decrypts cannot be used for dispatch."""
    return bool(row and row.get("enabled") and UserCustomModelsRepository._decrypt_api_key(
        row.get("api_key_encrypted") or "", owner,
    ))


def replacement_models(conn: Connection, owner: str) -> list[dict[str, str]]:
    """Offer only enabled catalog models and the destination's custom models, without endpoints or secrets."""
    options = [
        {"id": m.id, "name": m.display_name or m.id}
        for m in ModelRegistry.get_instance().get_enabled_models()
        if not looks_like_uuid(m.id)
    ]
    options.extend(
        {"id": str(row["id"]), "name": row["display_name"]}
        for row in UserCustomModelsRepository(conn).list_for_user(owner)
        if _enabled_custom(row, owner)
    )
    return options


def resolve_step_models(
    conn: Connection, owner: str, before: list[dict], proposed: list[dict],
    model_ids: dict[str, Optional[str]], resolution: dict, *, plan: Optional[list[dict]] = None,
) -> list[dict]:
    """Set each step's resolved model in place and collect outstanding decisions for a plan.

    A file may name a raw id or a portable model. A described but unavailable
    custom model never falls through to a catalog id with the same name. A
    legacy empty selection needs a decision if the live step was explicit.
    When an explicit step disappears, newly introduced empty steps also need
    a decision, so simply renaming the step cannot bypass the check.

    Args:
        conn: The transaction importing the file, including any new models.
        owner: The destination workspace's owner.
        before: The target's live graph in builder shape.
        proposed: The incoming graph in builder shape.
        model_ids: File key to resolved id, or None for unavailable entries.
        resolution: Explicit per-step model choices from the importer.
        plan: The plan's model entries, or None for an apply.

    Raises:
        ImportRefused: An apply would still leave a model unresolved.
    """
    from docsgpt.api.user.workflows.routes import _node_settings

    previous = {str(n["id"]): _node_settings(n).get("model_id") for n in before if n.get("type") == "agent"}
    agents = [n for n in proposed if n.get("type") == "agent"]
    removed = any(previous[step] for step in previous.keys() - {str(n["id"]) for n in agents})
    decisions = resolution.get("workflow_models")
    if not isinstance(decisions, dict):
        decisions = {}
    creatable = {m.get("key") or m.get("display_name") for m in plan or [] if m["status"] == "create"}
    custom = UserCustomModelsRepository(conn)
    checked: dict[str, Optional[str]] = {}

    def usable(mid: object) -> Optional[str]:
        """Check custom ids against this transaction, never another account or a stale model cache."""
        if not isinstance(mid, str) or not mid.strip():
            return None
        if mid not in checked:
            if looks_like_uuid(mid):
                row = custom.get(mid, owner)
                checked[mid] = str(row["id"]) if _enabled_custom(row, owner) else None
            else:
                checked[mid] = mid if model_is_usable(mid) else None
        return checked[mid]

    missing = []
    for node in agents:
        step = str(node["id"])
        cfg = _node_settings(node)
        raw = cfg.get("model_id")
        if step in decisions:
            choice = decisions[step] if isinstance(decisions[step], dict) else {}
            if choice.get("decision") == "inherit" and not choice.get("model_id"):
                cfg["model_id"] = None
                cfg.pop("llm_name", None)
                continue
            if choice.get("decision") == "replace" and (replacement := usable(choice.get("model_id"))):
                cfg["model_id"] = replacement
                # The old dispatch provider must not override the replacement's provider.
                cfg.pop("llm_name", None)
                continue
        elif raw is None or raw == "":
            if not previous.get(step) and not (removed and step not in previous):
                continue
        elif isinstance(raw, str) and (resolved := usable(model_ids.get(raw, raw))):
            cfg["model_id"] = resolved
            continue

        entry = {"step_id": step, "step_title": node.get("title") or step}
        if isinstance(raw, str) and raw in creatable:
            entry["create_model"] = raw
        missing.append(entry)
    if missing and plan is None:
        raise ImportRefused({
            "success": False, "error": "import_model_resolution_required", "model_choices": missing,
            "message": "Choose a replacement or explicitly use the run's model for each unresolved workflow step.",
        }, 409)
    return missing
