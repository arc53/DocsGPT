"""Resolve workflow defaults and step models without silently inheriting a lost selection."""

from __future__ import annotations

from typing import Optional

from sqlalchemy import Connection

from docsgpt.api.user.agents.import_review import ImportRefused, ImportTarget
from docsgpt.core.model_registry import ModelRegistry, hosted_endpoint_disabled
from docsgpt.core.model_utils import model_is_usable
from docsgpt.llm.credential_scope import hosted_docsgpt_endpoint, valid_model_endpoint
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.user_custom_models import UserCustomModelsRepository


def complete_custom_model(entry: dict) -> bool:
    """Check the fields required to configure a custom model before asking for its key."""
    return valid_model_endpoint(entry.get("base_url")) and all(
        isinstance(value, str) and value.strip()
        for value in (entry.get("display_name"), entry.get("upstream_model_id"))
    )


def _enabled_custom(row: Optional[dict], owner: str) -> bool:
    """Check the destination policy and key on the same row that an import would use."""
    if not row or not row.get("enabled") or not complete_custom_model(row) or hosted_endpoint_disabled(row["base_url"]):
        return False
    key = UserCustomModelsRepository._decrypt_api_key(row.get("api_key_encrypted") or "", owner)
    return isinstance(key, str) and bool(key.strip())


def replacement_models(conn: Connection, owner: str) -> list[dict]:
    """Offer only enabled catalog models and the destination's custom models, without endpoints or secrets."""
    def option(model_id: str, name: str, hosted: bool) -> dict:
        """Expose hosted destinations even when the owner assigned a different name."""
        result = {"id": model_id, "name": name}
        if hosted:
            result["hosted_docsgpt"] = True
        return result

    options = [
        option(m.id, m.display_name or m.id, m.hosted_docsgpt)
        for m in ModelRegistry.get_instance().get_enabled_models()
        if not looks_like_uuid(m.id)
    ]
    options.extend(
        option(str(row["id"]), row["display_name"], hosted_docsgpt_endpoint(row["base_url"]))
        for row in UserCustomModelsRepository(conn).list_for_user(owner)
        if _enabled_custom(row, owner)
    )
    return options


def resolve_workflow_models(
    conn: Connection, owner: str, live: ImportTarget, spec: dict, proposed: list[dict],
    model_ids: dict[str, Optional[str]], resolution: dict, *, plan: Optional[list[dict]] = None,
) -> tuple[Optional[str], list[dict]]:
    """Resolve the run default separately and set each imported step's model in place.

    A file may name a raw id or a portable model. A described but unavailable
    custom model never falls through to a catalog id with the same name. A
    legacy empty selection needs a decision if the live selection was explicit.
    When an explicit step disappears, newly introduced empty steps also need
    a decision, so simply renaming the step cannot bypass the check.

    Args:
        conn: The transaction importing the file, including any new models.
        owner: The destination workspace's owner.
        live: The target's agent and graph before import.
        spec: The incoming agent specification.
        proposed: The incoming graph in builder shape.
        model_ids: File key to resolved id, or None for unavailable entries.
        resolution: Explicit default and per-step model choices from the importer.
        plan: The plan's model entries, or None for an apply.

    Returns:
        The resolved run default and any outstanding decisions for the plan.

    Raises:
        ImportRefused: An apply would still leave a model unresolved.
    """
    from docsgpt.api.user.workflows.routes import _node_settings

    previous = {str(n["id"]): _node_settings(n).get("model_id") for n in live.nodes if n.get("type") == "agent"}
    # Omitting the graph keeps the stored steps untouched, including when just the run default changes.
    agents = [n for n in proposed if n.get("type") == "agent"] if isinstance(spec.get("workflow"), dict) else []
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

    missing: list[dict] = []

    def select(raw: object, was_explicit: bool, picks: dict, key: str, entry: dict) -> Optional[str]:
        """Resolve one selection or request a decision for its exact location."""
        if key in picks:
            choice = picks[key] if isinstance(picks[key], dict) else {}
            if choice.get("decision") == "inherit" and not choice.get("model_id"):
                return None
            if choice.get("decision") == "replace" and (replacement := usable(choice.get("model_id"))):
                return replacement
        elif raw is None or raw == "":
            if not was_explicit:
                return None
        elif isinstance(raw, str) and (resolved := usable(model_ids.get(raw, raw))):
            return resolved

        if isinstance(raw, str) and raw in creatable:
            entry["create_model"] = raw
        missing.append(entry)
        return None

    default_id = select(
        (spec.get("model") or {}).get("default"), bool(live.agent.get("default_model_id")),
        resolution, "workflow_default", {"workflow_default": True},
    )
    for node in agents:
        step = str(node["id"])
        cfg = _node_settings(node)
        was_explicit = bool(previous.get(step)) or (removed and step not in previous)
        selected = select(
            cfg.get("model_id"), was_explicit, decisions, step,
            {"step_id": step, "step_title": node.get("title") or step},
        )
        if step in decisions:
            # The old dispatch provider must not override the new choice.
            cfg.pop("llm_name", None)
        if selected is not None or step in decisions:
            cfg["model_id"] = selected
    if missing and plan is None:
        raise ImportRefused({
            "success": False, "error": "import_model_resolution_required", "model_choices": missing,
            "message": "Choose a replacement or explicitly choose inheritance for each unresolved workflow model.",
        }, 409)
    return default_id, missing
