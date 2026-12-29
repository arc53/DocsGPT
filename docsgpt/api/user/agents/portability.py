"""Agent YAML export / import.

Agents are mostly references (sources, tools, prompt, models). Export
translates those into portable identifiers and never emits a secret;
import resolves them back inside the request's workspace — matching existing
resources or creating them from the file plus user-supplied tokens. In a
team every row an import writes is the team's (owned by its principal, with
the importer as creator, secrets sealed to the team). New references resolve
among the destination's own items. Only an exact round trip can retain a
shared item already in use on that agent and step, subject to current access.
A matching model ref keeps the destination's exact record and its credentials.
Otherwise a team agent reuses the team's model at the same endpoint. Only a team Admin
adds a missing one (in the app, never with a token). An export shows a
team model's endpoint only to the team's Admins.

Re-import is idempotent at every level: the agent is matched by
``metadata.id`` then ``metadata.slug``, tools by ``(type, name)``,
prompts by ``(name, content)``, custom models by
``(display_name, upstream_model_id, base_url)`` (a team's by endpoint and
upstream id alone) — so the same file
applied twice updates rather than duplicating.

Knowledge folders an agent (or a workflow agent node) reads live travel as
``spec.sources`` entries with ``type: folder``: by name, plus the path for a
folder of a tree the exporter can edit (their own, or a team's tree).
Import matches the workspace's folder tree by path, then by name, and
drops the rest with a warning. A folder picked by hand is keyed by the
entry's ``key``, its full path, or its name when no other folder entry shares it.

Workflow agents additionally carry their graph under ``spec.workflow``.
The graph's agent nodes reference tools, sources and models by raw id in
their config; export rewrites those into the same portable identities the
top-level sections use (``tool-N`` keys into ``spec.tools``, source names,
custom-model display names), and import resolves them back and writes the
graph through the same validation gate as the workflow API.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from collections import Counter
from typing import Any, NamedTuple, Optional
from urllib.parse import urlsplit, urlunsplit

import yaml
from flask import Response, current_app, has_request_context, jsonify, make_response, request
from flask_restx import Namespace, Resource
from sqlalchemy import Connection

from docsgpt.agents.tool_pins import iter_parameters
from docsgpt.agents.unattended_approvals import forget_named_people
from docsgpt.agents.workflows.limits import overlong_path
from docsgpt.agents.default_tools import (
    default_tool_id,
    is_synthesized_tool_id,
    synthesize_tool_by_name,
    synthesized_tool_name_for_id,
)
from docsgpt.api import api
from docsgpt.api.pat.rules import allowed_ids
from docsgpt.api.pat.tokens import is_pat
from docsgpt.api.user.agents.export_access import (
    REASON_PRIVATE, REASON_TOKEN, SYSTEM_OWNERS, ExportAccess, ExportAccessDenied, token_covers,
)
from docsgpt.api.user.agents.import_models import complete_custom_model, replacement_models, resolve_workflow_models
from docsgpt.api.user.agents.import_review import (
    ImportRefused,
    ImportTarget,
    dependencies,
    require_confirmation,
    source_key,
    stale_review,
)
from docsgpt.api.user.agents.starters import StartersError, normalize_starters, stored_starters
from docsgpt.api.user.resource_access import (
    AccessDenied,
    require,
    resolve,
    resource_owner,
    workspace_mismatch_refusal,
    workspace_mismatches,
    workspace_minimum,
)
from docsgpt.connectors.resolve import carry_removed_connection
from docsgpt.core.model_registry import ModelRegistry, hosted_endpoint_disabled
from docsgpt.core.model_utils import validate_model_id
from docsgpt.core.settings import settings
from docsgpt.core.settings.agents import WORKFLOW_MAX_VISITS
from docsgpt.core.url_validation import SSRFError, validate_url
from docsgpt.guardrails.config import search_model_of
from docsgpt.llm.credential_scope import hosted_docsgpt_endpoint
from docsgpt.person_requests.asked import forget_ask_people
from docsgpt.security.safe_url import UnsafeUserUrlError, validate_user_base_url
from docsgpt.storage.db import agent_defaults
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import STORED_PROMPT_PRESETS, AgentsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.user_custom_models import (
    UserCustomModelsRepository,
)
from docsgpt.storage.db.repositories.user_tool_preferences import UserToolPreferencesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.repositories.workflow_edges import WorkflowEdgesRepository
from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.context import (
    PERSONAL,
    Workspace,
    WorkspaceError,
    current_workspace,
    require_workspace_role,
)
from docsgpt.workspaces.locks import lock_owner_items
from docsgpt.workspaces.outside import CODE_TEAM_LOCKED, POLICY_EDITORS, POLICY_LOCKED, team_policy
from docsgpt.workspaces.principal import is_principal_id
from docsgpt.workspaces.roles import role_at_least
from docsgpt.workspaces.team_models import (
    CODE_CUSTOM_MODEL_ADMIN_REQUIRED,
    CODE_NOT_AVAILABLE_TO_TOKENS,
    MODEL_ACTIONS,
    endpoint_key,
    matching_model,
    unowned_custom_models,
)


logger = logging.getLogger(__name__)

API_VERSION = "docsgpt.arc53.com/v1"
KIND = "Agent"

# Import safety bounds (DoS) are settings (``AGENT_IMPORT_MAX_*``): the document's size in bytes, the request
# body's, and the number of child resources one import may reference or create. Export holds a file to the same
# bounds (``_check_export_bounds``, ``check_export_size``), so an agent never exports a file its import refuses.


class AgentFileError(Exception):
    """A file refusal with optional details the web app can translate.

    Args:
        message: Description for clients that use the human-readable message.
        **details: Additional fields such as a stable code and the two counts.
    """

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details

    def response(self) -> Response:
        """Return the same actionable error for review, import and export."""
        return make_response(jsonify({"success": False, "message": str(self), **self.details}), 400)


class AgentImportError(AgentFileError):
    """Raised when an agent YAML document is malformed or unsupported."""


class AgentExportError(AgentFileError):
    """Raised when an agent cannot be exported as a document import would accept."""


class ImportWorkspaceMismatch(Exception):
    """An import would bind items from outside its workspace; nothing is written.

    Attributes:
        refs: The offending ``(type, id)`` pairs.
        body: The 400 ``workspace_mismatch`` body to answer with.
    """

    def __init__(self, refs: list[tuple[str, str]], body: dict) -> None:
        super().__init__(body.get("message") or "workspace_mismatch")
        self.refs = refs
        self.body = body


def _personal_workspace(user: str) -> Workspace:
    """The caller's own workspace, for a call that names none."""
    return Workspace(kind=PERSONAL, team_id=None, owner_id=user, role="owner")


def _outside_workspace(conn, owner: str, refs) -> list[tuple[str, str]]:
    """The refs an import into ``owner``'s workspace may not bind.

    A team's holder takes the team's own items or live incoming shares
    (:func:`workspace_mismatches`); a person's holder takes nothing a team owns.

    Args:
        conn: Open database connection.
        owner: The imported agent's owner: the importer, or the team's principal.
        refs: ``(type, id)`` pairs the import writes, folders as ``("folder", id)``.

    Returns:
        list[tuple[str, str]]: The offending pairs, ids lower-case.
    """
    if is_principal_id(owner):
        return workspace_mismatches(conn, owner, refs)
    out: list[tuple[str, str]] = []
    for resource_type, resource_id in refs:
        if not resource_id or not str(resource_id).strip():
            continue
        pair = (resource_type, str(resource_id).strip().lower())
        if pair not in out and is_principal_id(resource_owner(conn, resource_type, pair[1])):
            out.append(pair)
    return out


def _refuse_outside(conn, owner: str, actor: str, refs) -> None:
    """Raise :class:`ImportWorkspaceMismatch` when the import would bind items from another workspace.

    Args:
        conn: Open database connection.
        owner: The imported agent's owner.
        actor: The person importing; the refusal names only what they can reach.
        refs: ``(type, id)`` pairs the import writes.

    Raises:
        ImportWorkspaceMismatch: With the 400 ``workspace_mismatch`` body.
    """
    bad = _outside_workspace(conn, owner, refs)
    if not bad:
        return
    logger.warning("Agent import refused: workspace mismatch (user=%s, refs=%s)", actor, bad)
    body, _ = workspace_mismatch_refusal(conn, bad, actor)
    if not is_principal_id(owner):
        body["message"] = "A personal agent can't use a team's items. Pick your own, or import into the team."
    raise ImportWorkspaceMismatch(bad, body)


def _unowned_models(conn, owner: str, model_ids) -> set[str]:
    """The custom models among ``model_ids`` an agent of ``owner`` can't run with: anyone else's (lower-case).

    A custom model resolves in its owner's account, so a team's agent may name only the team's models and a
    person's agent only their own.
    """
    return {str(m).lower() for m in unowned_custom_models(conn, owner, [str(m) for m in model_ids if m])}


def _model_add_refusal(team: bool, role: Optional[str]) -> Optional[str]:
    """Why this import may not add a custom model to its workspace, or None when it may.

    A person adds their own models freely. A team's model carries the team's provider key, so only its
    Admins and Owner add one, and only in the app (never with a personal access token).

    Args:
        team: Whether the import lands in a team.
        role: The importer's role there.

    Returns:
        ``not_available_to_tokens``, ``custom_model_admin_required`` or None.
    """
    if not team:
        return None
    if has_request_context() and is_pat(getattr(request, "decoded_token", None)):
        return CODE_NOT_AVAILABLE_TO_TOKENS
    if not role_at_least(role, MODEL_ACTIONS["manage"]):
        return CODE_CUSTOM_MODEL_ADMIN_REQUIRED
    return None


def _model_left_off(display_name: str, refusal: str) -> str:
    """The warning for a described custom model the import may not add to the team."""
    if refusal == CODE_NOT_AVAILABLE_TO_TOKENS:
        return f"Custom model '{display_name}' isn't the team's yet, and a token can't add one; it will be left off"
    return f"Custom model '{display_name}' isn't the team's yet, and only a team Admin can add it; it will be left off"


def _team_tool_refusal(tool_type: str, config: Optional[dict]) -> Optional[str]:
    """Why a team can't hold a tool of this kind (a ``*_personal_only`` code), or None.

    The tools routes own the rule. Imported lazily, like the other route
    helpers here, so loading the agents package never pulls in the tools routes.

    Args:
        tool_type: The tool's catalog name.
        config: The tool's config.

    Returns:
        Optional[str]: The refusal code, or None.
    """
    from docsgpt.api.user.tools.routes import team_tool_refusal

    return team_tool_refusal(tool_type, config)


def _not_here(owner: str) -> str:
    """How a warning says a hand-picked item is outside the import's workspace."""
    return "is not the team's" if is_principal_id(owner) else "is not yours"


class _SafeNoAliasLoader(yaml.SafeLoader):
    """SafeLoader that also rejects anchors/aliases (billion-laughs guard)."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.events.AliasEvent):
            raise AgentImportError("YAML anchors/aliases are not allowed")
        return super().compose_node(parent, index)


# ---------------------------------------------------------------------------
# Slug helpers
# ---------------------------------------------------------------------------


def slugify(name: Optional[str]) -> str:
    """Turn an agent name into a url-safe slug; never empty."""
    s = (name or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s or "agent"


def _unique_slug(
    repo: AgentsRepository,
    user: str,
    base: str,
    *,
    exclude_id: Optional[str] = None,
) -> str:
    """Return ``base`` (slugified) or the first ``-N`` variant free for ``user``."""
    base = slugify(base)
    candidate = base
    n = 2
    while True:
        found = repo.find_by_slug(user, candidate)
        if found is None or (exclude_id and str(found["id"]) == str(exclude_id)):
            return candidate
        candidate = f"{base}-{n}"
        n += 1


def ensure_agent_slug(conn, agent: dict, user: str) -> str:
    """Return the agent's slug, lazily assigning and persisting one if absent."""
    existing = agent.get("slug")
    if existing:
        return str(existing)
    repo = AgentsRepository(conn)
    slug = _unique_slug(repo, user, agent.get("name"), exclude_id=str(agent["id"]))
    repo.update(str(agent["id"]), user, {"slug": slug})
    return slug


# ---------------------------------------------------------------------------
# Tool-manager access (lazy — avoids importing the tool registry at module load)
# ---------------------------------------------------------------------------


def _tool_manager():
    from docsgpt.api.user.tools.routes import tool_manager

    return tool_manager


def _tool_instance(tool_type: str):
    return _tool_manager().tools.get(tool_type)


def _secret_field_names(config_requirements: dict, *, required_only: bool = False) -> list:
    out = []
    for key, spec in (config_requirements or {}).items():
        if not isinstance(spec, dict) or not spec.get("secret"):
            continue
        if required_only and not spec.get("required"):
            continue
        out.append(key)
    return out


def _live_requires_secrets(tool_type: str) -> list:
    inst = _tool_instance(tool_type)
    if inst is None:
        return []
    return _secret_field_names(inst.get_config_requirements() or {})


def _portable_url(value: str) -> str:
    """Keep the action endpoint without URL credentials, query parameters or fragments."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))


def _safe_export_config(stored_config: dict, config_requirements: dict) -> dict:
    """Return the public fields declared by the tool, with credentials and URL parameters removed.

    A stored schema may be stale. Always exclude the credential fields used by
    built-in tools, sign-in handles, encrypted values and free-form headers.
    API actions travel separately through ``_export_api_tool_actions``.
    """
    from docsgpt.agents.tool_executor import API_TOOL_SECRETS_KEY

    reserved = {
        "actions", "headers", "encrypted_credentials", "auth_credentials", API_TOOL_SECRETS_KEY,
        "api_key", "password", "bearer_token", "token", "oauth_task_id",
        "access_token", "refresh_token", "client_secret",
    }
    requirements = config_requirements or {}
    safe: dict[str, Any] = {}
    for key, value in (stored_config or {}).items():
        spec = requirements.get(key)
        if not isinstance(spec, dict) or spec.get("secret") or key.lower() in reserved:
            continue
        if key.lower() in ("url", "server_url", "base_url") and isinstance(value, str):
            value = _portable_url(value)
        safe[key] = value
    return safe


# Param-type sections an action may carry. Fixed ``value``s are exported only
# for ``parameters`` (declared function args, treated as non-secret throughout:
# returned to the client, shown in the actions editor). The free-form HTTP
# types routinely hold credentials (an ``Authorization`` header fixed as a
# value), so for those only the ``filled_by_llm`` flag travels — same posture
# as ``_safe_export_config`` dropping free-form config.
#
# Scope note: ``actions``-column rows come from ``transform_actions`` over live
# tool metadata, which today only ever emits ``parameters`` sections — the
# HTTP types appear only in ``api_tool``'s ``config["actions"]``, which travel
# through ``_export_api_tool_actions`` / ``_sanitize_api_tool_actions`` below.
# The full tuple is kept here so a hand-edited file naming those sections is
# handled (flags applied, values refused) rather than silently ignored.
_ACTION_PARAM_TYPES = ("parameters", "query_params", "headers", "body")
_ACTION_VALUE_SAFE_TYPES = frozenset({"parameters"})

# Action keys copied verbatim by ``_export_api_tool_actions`` — everything
# except ``url`` (query-string-stripped) and the param sections (redacted).
_API_ACTION_SAFE_KEYS = (
    "name",
    "description",
    "method",
    "active",
    "require_approval",
    "max_result_tokens",
    "body_content_type",
    "body_encoding_rules",
)


def _portable_api_action(action: dict, *, exporting: bool) -> dict:
    """Detach HTTP parameters from the original tool's credential store.

    Args:
        action: A stored action selected for export or an action from a file.
        exporting: Blank fixed HTTP values on export. An import may supply new ones.

    Returns:
        A copy with no requests to retain or rename credentials, including
        markers left in files by older exports.
    """
    result = copy.deepcopy(action)
    for section, _, details in iter_parameters(result):
        if section in _ACTION_VALUE_SAFE_TYPES:
            continue
        details.pop("has_value", None)
        details.pop("renamed_from", None)
        if exporting and "value" in details:
            details["value"] = ""
    return result


def _export_api_tool_actions(stored_config: dict) -> dict:
    """Redacted copy of an ``api_tool``'s ``config["actions"]``.

    ``api_tool`` is the one tool type whose actions are user-authored data in
    ``config["actions"]`` (a dict keyed by action name) rather than the
    ``actions`` column (the executor reads exactly that — see ToolExecutor).
    The action *shape* — endpoint, method, param schemas, ``filled_by_llm``
    flags, fixed ``parameters`` values — is what makes the tool work, so it
    travels. Fixed values in the free-form HTTP sections and URL query
    strings routinely hold credentials, so those are blanked — same posture
    as ``_safe_export_config``.
    """
    actions = stored_config.get("actions")
    if not isinstance(actions, dict):
        return {}
    out: dict[str, Any] = {}
    for name, action in actions.items():
        if not isinstance(action, dict):
            continue
        entry = {k: action[k] for k in _API_ACTION_SAFE_KEYS if k in action}
        entry["url"] = _portable_url(str(action.get("url") or ""))
        for param_type in _ACTION_PARAM_TYPES:
            section = action.get(param_type)
            if isinstance(section, dict):
                entry[param_type] = section
        out[str(name)] = _portable_api_action(entry, exporting=True)
    return out


def _sanitize_api_tool_actions(raw, tool_label: str, warnings: list) -> dict:
    """Vet a hand-editable ``config["actions"]`` block before storing it.

    Unlike column actions — whose schema comes from live tool code, so the
    YAML may contribute flags and scalar values only — ``api_tool`` actions
    ARE user-authored schema, and the whole definition is accepted. Each
    action's URL goes through the same SSRF gate as the tool-config routes
    (``_validate_tool_urls``); an action with a missing or unsafe URL is
    dropped with a warning rather than failing the import.
    """
    if not isinstance(raw, dict):
        return {}
    if len(raw) > settings.AGENT_IMPORT_MAX_API_ACTIONS:
        raise AgentImportError(f"Too many api_tool actions (max {settings.AGENT_IMPORT_MAX_API_ACTIONS})")
    out: dict[str, Any] = {}
    for name, action in raw.items():
        if not isinstance(action, dict):
            continue
        url = str(action.get("url") or "").strip()
        if not url:
            warnings.append(
                f"Tool '{tool_label}' action '{name}' has no URL; dropped"
            )
            continue
        try:
            validate_url(url)
        except SSRFError:
            warnings.append(
                f"Tool '{tool_label}' action '{name}' has an unsafe URL; dropped"
            )
            continue
        # Export blanks fixed values in the free-form HTTP sections (they
        # routinely hold credentials); a param left pinned with an empty
        # value is silently omitted from the request at run time, so
        # surface it now instead.
        pinned_empty = [
            f"{param_type}.{pname}"
            for param_type in _ACTION_PARAM_TYPES
            if param_type not in _ACTION_VALUE_SAFE_TYPES
            and isinstance(action.get(param_type), dict)
            for pname, details in (action[param_type].get("properties") or {}).items()
            if isinstance(details, dict)
            and details.get("filled_by_llm") is False
            and not details.get("value")
        ]
        if pinned_empty:
            warnings.append(
                f"Tool '{tool_label}' action '{name}': fixed values for "
                f"{', '.join(pinned_empty)} don't travel in the file; set them "
                "in the tool's settings or the request will omit them"
            )
        out[str(name)] = _portable_api_action(action, exporting=False)
    return out


def _export_action_overrides(actions) -> list:
    """Compact per-action customizations that deviate from factory defaults.

    ``transform_actions`` initializes every action ``active`` with every param
    ``filled_by_llm: true, value: ""`` — anything else is a user customization
    (a fixed ``chat_id``, a disabled action) that must survive export, or the
    imported tool silently reverts to "let the LLM fill everything".
    """
    out = []
    for action in actions or []:
        if not isinstance(action, dict) or not action.get("name"):
            continue
        override: dict[str, Any] = {"name": action["name"]}
        customized = False
        if action.get("active", True) is False:
            override["active"] = False
            customized = True
        for param_type in _ACTION_PARAM_TYPES:
            section = action.get(param_type)
            props = section.get("properties") if isinstance(section, dict) else None
            if not isinstance(props, dict):
                continue
            for pname, details in props.items():
                if not isinstance(details, dict):
                    continue
                filled = details.get("filled_by_llm", True)
                value = details.get("value", "")
                if filled and not value:
                    continue
                entry: dict[str, Any] = {"filled_by_llm": bool(filled)}
                if param_type in _ACTION_VALUE_SAFE_TYPES:
                    entry["value"] = value
                override.setdefault(param_type, {})[pname] = entry
                customized = True
        if customized:
            out.append(override)
    return out


def _apply_action_overrides(base_actions: list, overrides, tool_type: str, warnings: list) -> list:
    """Overlay exported customizations onto freshly transformed live metadata.

    Matched strictly by (action name, param-type, param name): the YAML
    contributes flags and scalar values only, never schema — a hand-edited
    file can't inject a doctored action definition — and the merge survives
    tool-version drift. Unknown names are skipped with a warning. Values are
    accepted only for the ``parameters`` type, mirroring export.
    """
    if not isinstance(overrides, list) or not overrides:
        return base_actions
    by_name = {a.get("name"): a for a in base_actions if isinstance(a, dict)}
    for override in overrides:
        if not isinstance(override, dict):
            continue
        name = override.get("name") or ""
        action = by_name.get(name)
        if action is None:
            warnings.append(
                f"Tool '{tool_type}' action '{name}' no longer exists; customization skipped"
            )
            continue
        if override.get("active") is False:
            action["active"] = False
        for param_type in _ACTION_PARAM_TYPES:
            override_props = override.get(param_type)
            if not isinstance(override_props, dict):
                continue
            section = action.get(param_type)
            props = section.get("properties") if isinstance(section, dict) else {}
            for pname, entry in override_props.items():
                details = props.get(pname) if isinstance(props, dict) else None
                if not isinstance(details, dict) or not isinstance(entry, dict):
                    warnings.append(
                        f"Tool '{tool_type}' action '{name}' has no parameter "
                        f"'{pname}'; customization skipped"
                    )
                    continue
                details["filled_by_llm"] = bool(entry.get("filled_by_llm", True))
                if param_type in _ACTION_VALUE_SAFE_TYPES:
                    value = entry.get("value", "")
                    if isinstance(value, (str, int, float, bool)) or value is None:
                        details["value"] = "" if value is None else value
                elif not details["filled_by_llm"] and not details.get("value"):
                    # Pinned but valueless: the executor omits the param from
                    # the LLM schema AND skips the empty fixed value, so the
                    # request silently goes out without it. Values for the
                    # free-form HTTP types never travel in the file, so this
                    # can only be repaired in the tool's settings.
                    warnings.append(
                        f"Tool '{tool_type}' action '{name}': fixed value for "
                        f"{param_type} '{pname}' doesn't travel in the file; set "
                        "it in the tool's settings or the request will omit it"
                    )
    return base_actions


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def _serialize_prompt(access: ExportAccess, agent: dict) -> str | dict:
    """A preset name or an editable prompt, including a shared one. A missing one runs as the default."""
    prompt_id = agent.get("prompt_id")
    if not prompt_id or prompt_id == "default":
        return "default"
    if str(prompt_id) in STORED_PROMPT_PRESETS:
        # A preset has no row: the file carries its name.
        return str(prompt_id)
    row = access.row("prompt", str(prompt_id))
    if row is None:
        return "default"
    entry = {"name": row.get("name") or "", "content": row.get("content") or ""}
    if row["user_id"] != access.owner:
        entry["ref"] = str(row["id"])
    return entry


def _serialize_sources(access: ExportAccess, agent: dict) -> list:
    """All direct source references that resolve, in order, with the same checks on primary and extra sources."""
    ids: list[str] = []
    if agent.get("source_id"):
        ids.append(str(agent["source_id"]))
    for sid in agent.get("extra_source_ids") or []:
        s = str(sid)
        if s and s not in ids:
            ids.append(s)
    out = []
    for sid in ids:
        if sid == "default":
            continue
        row = access.row("source", sid)
        if row is None:
            continue
        out.append(
            {
                "name": row.get("name") or "",
                "type": row.get("type") or "",
                "ref": sid,
            }
        )
    _assign_source_keys(out)
    return out


def _assign_source_keys(entries: list[dict]) -> dict[str, list[str]]:
    """Give repeated source references distinct keys in file order.

    Args:
        entries: Source entries to update, excluding folders. An older file uses names as keys.

    Returns:
        The replacement keys for each repeated reference. Keep literal names and file keys reserved.
    """
    counts = Counter(source_key(entry) for entry in entries)
    replacements = {key: [] for key, count in counts.items() if count > 1}
    reserved = set(counts) | {str(entry.get("name") or "") for entry in entries}
    index = 0
    for entry in entries:
        key = source_key(entry)
        if key in replacements:
            while f"source-{index}" in reserved:
                index += 1
            entry["key"] = f"source-{index}"
            replacements[key].append(entry["key"])
            index += 1
    return replacements


#: The ``spec.sources`` entry type of a knowledge folder.
FOLDER_ENTRY_TYPE = "folder"


def _is_folder_entry(entry: Any) -> bool:
    """Whether a ``spec.sources`` entry names a knowledge folder rather than a source."""
    return isinstance(entry, dict) and entry.get("type") == FOLDER_ENTRY_TYPE


def _folder_key(index: int) -> str:
    """A folder entry's ``key``: how a workflow node names it (``folder-N``)."""
    return f"folder-{index}"


def _folder_entries(access: ExportAccess, folder_ids: list) -> list[tuple[str, dict]]:
    """Export editable knowledge folders by path, after checking the entire subtree."""
    from docsgpt.api.user.folders.service import folder_paths
    from docsgpt.storage.db.repositories.folders import FoldersRepository

    ids = list(dict.fromkeys(str(f).lower() for f in folder_ids or [] if f))
    owners = access.folders(ids)
    paths: dict[str, dict] = {}
    out: list[tuple[str, dict]] = []
    for fid in ids:
        if fid not in owners:
            continue
        owner = owners[fid]
        if owner not in paths:
            paths[owner] = folder_paths(FoldersRepository(access.conn).list_for_user(owner, "source"))
        path = [part["name"] or "" for part in paths[owner].get(fid, [])]
        if not path:
            raise ExportAccessDenied()
        out.append((fid, {
            "name": path[-1], "type": FOLDER_ENTRY_TYPE, "key": _folder_key(len(out)), "path": path, "ref": fid,
        }))
    return out


def _serialize_tools(access: ExportAccess, agent: dict) -> list:
    """Export builtins and editable tools under the same credential redaction rules."""
    out = []
    for tid in agent.get("tools") or []:
        tid_str = str(tid)
        if is_synthesized_tool_id(tid_str):
            out.append(
                {
                    "type": synthesized_tool_name_for_id(tid_str),
                    "builtin": True,
                    "ref": tid_str,
                }
            )
            continue
        row = access.row("tool", tid_str)
        if row is None:
            continue
        requirements = row.get("config_requirements") or {}
        requires_secrets = _secret_field_names(requirements)
        config = _safe_export_config(row.get("config") or {}, requirements)
        if (row.get("name") or "") == "api_tool":
            # api_tool's actions live in config, not the actions column — an
            # export without them imports as a dead tool.
            exported_actions = _export_api_tool_actions(row.get("config") or {})
            if exported_actions:
                config["actions"] = exported_actions
        entry: dict[str, Any] = {
            "type": row.get("name") or "",
            # Raw custom_name (may be "") so import matching is symmetric and
            # idempotent — see _find_user_tool.
            "name": row.get("custom_name") or "",
            "display_name": row.get("display_name") or "",
            "description": row.get("description") or "",
            "config": config,
            "ref": tid_str,
        }
        action_overrides = _export_action_overrides(row.get("actions"))
        if action_overrides:
            entry["actions"] = action_overrides
        if requires_secrets:
            entry["requires_secrets"] = requires_secrets
        out.append(entry)
    return out


def _serialize_models(
    access: ExportAccess, agent: dict, *, endpoints: bool = True, workflow: bool = False
) -> dict:
    """The portable ``spec.model`` block: catalog ids as they are, custom models described.

    Args:
        access: The caller and the model-owning workspace.
        agent: The agent row (or the ids a workflow's nodes name).
        endpoints: Whether a team's model may carry its base URL. Only Admins see it.
        workflow: A deleted model travels as an unresolved run default or step selection. On another agent
            it is left out.

    Returns:
        ``{default, available}``.
    """
    repo = UserCustomModelsRepository(access.conn)

    def describe(model_id: str) -> str | dict | None:
        mid = str(model_id)
        if looks_like_uuid(mid):
            row = repo.get_by_id(mid)
            if row is None or row["user_id"] in SYSTEM_OWNERS:
                return None
            if row["user_id"] != access.owner or access.owner_refusal(access.owner):
                # The workflow builder shows an Editor the owner's models by name. No other page does.
                named = access.holder[0] == "workflow" and row["user_id"] == access.owner
                access.block("model", mid, REASON_PRIVATE, row.get("display_name") if named else None)
                return None
            role = access.role(access.owner)
            described = {
                "type": "custom",
                "display_name": row.get("display_name") or "",
                "upstream_model_id": row.get("upstream_model_id") or "",
                "base_url": row.get("base_url") or "",
                "capabilities": row.get("capabilities") or {},
                "requires_secrets": ["api_key"],
                "ref": mid,
            }
            hide_endpoint = is_principal_id(access.owner) and (
                not endpoints or not role_at_least(role, MODEL_ACTIONS["manage"])
            )
            if hide_endpoint or _portable_url(described["base_url"]) != described["base_url"]:
                # Never change the destination of a custom model. A ref can resolve only in its own workspace.
                del described["base_url"]
            return described
        return mid

    available = []
    for m in agent.get("models") or []:
        described = describe(m)
        if described is not None:
            available.append(described)

    raw_default = str(agent.get("default_model_id") or "")
    default_value: str | dict = raw_default
    if looks_like_uuid(raw_default) and not any(
        isinstance(m, dict) and m["ref"].lower() == raw_default.lower() for m in available
    ):
        # A default does not imply an allowlist. Carry its description so an
        # importer cannot mistake its name for a catalog id or a different model.
        default_only = describe(raw_default)
        if isinstance(default_only, dict):
            available.append({**default_only, "default_only": True})
        else:
            # Only a workflow's import asks for a replacement.
            default_value = {"unresolved": True} if workflow else ""

    names = Counter(entry["display_name"] if isinstance(entry, dict) else entry for entry in available)
    if raw_default and not looks_like_uuid(raw_default):
        names[raw_default] += 1
    for index, entry in enumerate(available):
        if not isinstance(entry, dict):
            continue
        name = entry["display_name"]
        if not name or names[name] > 1:
            # Shared display names, even a catalog id, must not collapse two
            # steps or let a single API key silently serve two endpoints.
            key = f"custom-model-{index}"
            while key in names:
                key += "-"
            entry["key"] = key
        if entry["ref"].lower() == raw_default.lower():
            default_value = entry.get("key") or name
    return {"default": default_value, "available": available}


def _effective_node_config(config: dict) -> dict:
    """Return the dict a node's settings actually live in.

    The builder writes some node configs nested under ``config`` while other
    payloads keep them flat; the engine reads
    ``node.config.get("config", node.config)``. Mirror that here so reference
    rewriting touches the dict the engine will read.
    """
    nested = config.get("config")
    return nested if isinstance(nested, dict) else config


def _node_values(value: Any) -> list:
    """Accept the same singleton references as the graph save's reference checks."""
    return value if isinstance(value, list) else [value] if value else []


def _strip_shadowed_ref_keys(config: dict) -> None:
    """Drop flat ``tools``/``sources``/``folders``/``model_id`` shadowed by a nested config.

    When a node stores its settings under ``config["config"]``, the engine
    reads only the nested dict — flat leftovers of those keys are inert, but
    on export they would leak the exporter's raw ids into the file, and on
    import they would store a hand-edited file's raw ids verbatim.
    """
    if isinstance(config.get("config"), dict):
        for key in ("tools", "sources", "folders", "model_id", "prompt_id"):
            config.pop(key, None)


def _prompt_key(index: int) -> str:
    """The portable key a workflow node uses for the ``index``-th entry of ``spec.prompts``."""
    return f"prompt-{index}"


def _serialize_node_prompts(access: ExportAccess, prompt_ids: list[str]) -> tuple[list, dict[str, str]]:
    """The ``spec.prompts`` section for the saved prompts a workflow's nodes name, and each id's key.

    Each prompt the exporter can edit travels as ``{key, name, content}``, like a classic agent's prompt.
    One that no longer resolves has no entry, and its nodes are written with the ``default`` preset they run.
    """
    section: list = []
    key_by_id: dict[str, str] = {}
    for prompt_id in prompt_ids:
        prompt = _serialize_prompt(access, {"prompt_id": prompt_id})
        if isinstance(prompt, dict):
            key = _prompt_key(len(section))
            key_by_id[prompt_id.lower()] = key
            section.append({"key": key, **prompt})
    return section, key_by_id


def _serialize_workflow(
    access: ExportAccess, agent: dict, *, model_endpoints: bool = True
) -> tuple[Optional[dict], list, list, dict, list]:
    """Build the portable ``spec.workflow`` block plus its reference sections.

    Agent nodes hold raw tool/source/folder/model/prompt ids; those are
    collected (deduped, in first-appearance order) into the same top-level
    ``tools`` / ``sources`` / ``model`` sections a classic export uses, plus
    ``prompts`` for the nodes' saved prompts, and the node configs are
    rewritten to portable keys: ``tool-N``, the source's name, a folder
    entry's ``folder-N`` key (two folders may share a name), a custom model's
    display name, ``prompt-N`` (a preset keeps its name). All attached
    resources are checked against the person exporting.
    Returns ``(workflow_block, tools, sources, model, prompts)``; the block is
    None when the agent has no resolvable workflow.
    """
    run_default = {"default_model_id": agent.get("default_model_id")}
    workflow_id = agent.get("workflow_id")
    if not workflow_id:
        model = _serialize_models(access, run_default, endpoints=model_endpoints, workflow=True)
        return None, [], [], model, []
    conn = access.conn
    row = WorkflowsRepository(conn).get(str(workflow_id), access.owner)
    if row is None or not token_covers("workflows", str(workflow_id)):
        stored = row or WorkflowsRepository(conn).get_by_id(str(workflow_id))
        # A run can't read a template's own graph, so the file goes without one.
        if stored and stored["user_id"] not in SYSTEM_OWNERS:
            access.block("workflow", str(workflow_id), REASON_TOKEN if row else REASON_PRIVATE)
        model = _serialize_models(access, run_default, endpoints=model_endpoints, workflow=True)
        return None, [], [], model, []
    access.holder = ("workflow", row)
    # Lazy import, same as _apply_workflow — keeps route modules decoupled at load.
    from docsgpt.api.user.workflows.routes import get_workflow_graph_version

    version = get_workflow_graph_version(row)
    node_rows = WorkflowNodesRepository(conn).find_by_version(str(row["id"]), version)
    edge_rows = WorkflowEdgesRepository(conn).find_by_version(str(row["id"]), version)

    # Pass 1: collect referenced ids across agent nodes, deduped and ordered.
    tool_ids: list[str] = []
    source_ids: list[str] = []
    folder_ids: list[str] = []
    model_ids: list[str] = []
    prompt_ids: list[str] = []
    for n in node_rows:
        if n.get("node_type") != "agent":
            continue
        cfg = _effective_node_config(n.get("config") or {})
        pid = cfg.get("prompt_id")
        if isinstance(pid, str) and looks_like_uuid(pid) and pid.lower() not in prompt_ids:
            prompt_ids.append(pid.lower())
        for tid in _node_values(cfg.get("tools")):
            if str(tid) and str(tid) not in tool_ids:
                tool_ids.append(str(tid))
        for sid in _node_values(cfg.get("sources")):
            if str(sid) and str(sid) not in source_ids:
                source_ids.append(str(sid))
        for fid in _node_values(cfg.get("folders")):
            if str(fid).lower() and str(fid).lower() not in folder_ids:
                folder_ids.append(str(fid).lower())
        mid = cfg.get("model_id")
        if mid and str(mid) not in model_ids:
            model_ids.append(str(mid))

    # Serialize the references through the classic per-resource serializers so
    # access, secret redaction and identity rules stay in one place.
    tools: list = []
    tool_key_by_id: dict[str, str] = {}
    for entry in _serialize_tools(access, {"tools": tool_ids}):
        tool_key_by_id[str(entry["ref"])] = _tool_key(len(tools))
        tools.append(entry)

    sources: list = []
    source_name_by_id: dict[str, str] = {}
    for entry in _serialize_sources(access, {"extra_source_ids": source_ids}):
        source_name_by_id[str(entry["ref"])] = source_key(entry)
        sources.append(entry)
    folder_key_by_id: dict[str, str] = {}
    for fid, entry in _folder_entries(access, folder_ids):
        folder_key_by_id[fid] = entry["key"]
        sources.append(entry)

    model = _serialize_models(
        access, {**run_default, "models": model_ids}, endpoints=model_endpoints, workflow=True
    )
    model_name_by_id: dict[str, str] = {}
    for entry in model["available"]:
        if isinstance(entry, dict):
            model_name_by_id[str(entry["ref"])] = entry.get("key") or entry["display_name"]
        elif isinstance(entry, str):
            model_name_by_id[entry] = entry
    prompts, prompt_key_by_id = _serialize_node_prompts(access, prompt_ids)

    # Pass 2: emit nodes/edges with agent node configs rewritten to the
    # portable keys. (Node settings sit under ``config`` here; the workflow
    # API's wire shape calls that field ``data`` — import converts.)
    nodes_out = []
    for n in node_rows:
        approvers_omitted = False
        config = copy.deepcopy(n.get("config") or {})
        if n.get("node_type") == "agent":
            cfg = _effective_node_config(config)
            cfg["tools"] = [
                tool_key_by_id[str(t)]
                for t in _node_values(cfg.get("tools"))
                if str(t) in tool_key_by_id
            ]
            cfg["sources"] = [
                source_name_by_id[str(s)]
                for s in _node_values(cfg.get("sources"))
                if str(s) in source_name_by_id
            ]
            if "folders" in cfg:
                cfg["folders"] = [
                    folder_key_by_id[str(f).lower()]
                    for f in _node_values(cfg.get("folders"))
                    if str(f).lower() in folder_key_by_id
                ]
            if cfg.get("model_id"):
                # A deleted custom model has no safe description. Keep the fact
                # that this was an explicit selection, without carrying its id.
                cfg["model_id"] = model_name_by_id.get(str(cfg["model_id"]), {"unresolved": True})
            pid = cfg.get("prompt_id")
            if pid and pid not in ("default", *STORED_PROMPT_PRESETS):
                # A prompt that no longer resolves runs as the default preset, so it travels as one.
                cfg["prompt_id"] = prompt_key_by_id.get(str(pid).lower(), "default")
            _strip_shadowed_ref_keys(config)
        elif n.get("node_type") == "ask_person":
            # The people an Ask a Person step names are this workspace's users: their ids stay here, and
            # the step asks Admins instead (``personal=False``: where the file lands is not known yet).
            approvers_omitted = forget_ask_people(_effective_node_config(config).get("ask"))
            if isinstance(config.get("config"), dict):
                config.pop("ask", None)
        nodes_out.append(
            {
                "id": n["node_id"],
                "type": n["node_type"],
                **({"approvers_omitted": True} if approvers_omitted else {}),
                "title": n.get("title") or "",
                "description": n.get("description") or "",
                "position": n.get("position") or {"x": 0, "y": 0},
                "config": config,
            }
        )
    edges_out = [
        {
            "id": e["edge_id"],
            "source": e.get("source_id"),
            "target": e.get("target_id"),
            "sourceHandle": e.get("source_handle"),
            "targetHandle": e.get("target_handle"),
        }
        for e in edge_rows
    ]
    block = {
        "name": row.get("name") or "",
        "description": row.get("description") or "",
        "nodes": nodes_out,
        "edges": edges_out,
    }
    if row.get("retry_defaults"):
        block["retry_defaults"] = row["retry_defaults"]
    return block, tools, sources, model, prompts


_ORIGIN_FIELDS = ("restrict_origins", "allowed_origins")


def _config_valid(raw) -> bool:
    """Whether a file's ``config`` passes the API's validation as written."""
    from docsgpt.api.user.agents.routes import normalize_agent_config

    try:
        normalize_agent_config(raw)
    except ValueError:
        return False
    return True


def _valid_parts(raw: dict) -> dict:
    """The settings of an invalid ``config`` that still validate, each on its own.

    A setting that fails validation is left out, so it contributes nothing.
    The origin policy is read leniently instead: a bad entry is dropped but a
    restriction stays on, so a bad file can't open a key to any origin.
    """
    from docsgpt.api.user.agents.routes import normalize_agent_config
    from docsgpt.guardrails.config import AgentConfig

    parts: dict = {}
    for key, value in raw.items():
        if key in _ORIGIN_FIELDS:
            continue
        try:
            parts[key] = normalize_agent_config({key: value})[key]
        except (ValueError, KeyError):
            continue
    origins = {field: raw[field] for field in _ORIGIN_FIELDS if field in raw}
    if origins:
        policy = AgentConfig.parse(origins)
        parts.update({field: copy.deepcopy(getattr(policy, field)) for field in origins})
    return parts


def _import_config(spec: dict, current: Optional[dict], warnings: list, *, personal: bool = False) -> dict:
    """Validate a spec's ``config`` through the same gate as the API.

    A YAML is hand-editable, so it must not be a way to install a control the
    write path would have rejected. An invalid block does not fail the whole
    import: the settings that still validate are kept (see ``_valid_parts``).

    On an update, an origin setting the file does not state keeps the agent's
    stored value, so a file exported before origins existed, or one with no
    config, can't open the agent's key to any origin. A setting the file
    states, ``restrict_origins: false`` included, is applied.

    The people the tool approvals setting names are forgotten, as on export
    (a hand-edited file could name anyone), and in Personal it asks the owner
    (``forget_named_people``): the save would refuse roles or people there.

    Args:
        spec: The file's ``spec``.
        current: The matched agent's stored config on an update, None on create.
        warnings: Gets a note when the config is not imported as written.
        personal: The agent lands in Personal.
    """
    return forget_named_people(_validated_import_config(spec, current, warnings), personal=personal)


def _with_usable_search_model(conn: Connection, owner: str, config: dict, warnings: list) -> dict:
    """``config`` without a search model the imported agent can't run with.

    A file names it by registry id, so an export goes back into its own
    workspace whole; another workspace's custom model, or one this instance
    doesn't have, is left off with a warning.

    Args:
        conn: Open database connection.
        owner: The workspace account that owns the import.
        config: The config the agent would get.
        warnings: Gets a note when the model is left off.

    Returns:
        ``config`` itself, or a copy with no search model.
    """
    search_model = search_model_of(config)
    if not search_model:
        return config
    if not _unowned_models(conn, owner, [search_model]) and validate_model_id(search_model, owner):
        return config
    warnings.append(f"Search model '{search_model}' not available; left off")
    return {**config, "search_model": None}


def _raw_import_config(spec: dict) -> Any:
    """Read a mapping or JSON-encoded settings for both the preview and the config validator."""
    raw = spec.get("config")
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except ValueError:
            pass
    return raw


def _validated_import_config(spec: dict, current: Optional[dict], warnings: list) -> dict:
    """The spec's ``config`` through the API's gate, as :func:`_import_config` describes; arguments the same."""
    from docsgpt.api.user.agents.routes import normalize_agent_config

    raw = _raw_import_config(spec)
    kept = {field: current[field] for field in _ORIGIN_FIELDS if field in (current or {})}
    if (raw is None or raw == "") and kept:
        raw = {}
    if isinstance(raw, dict):
        raw = {**{field: value for field, value in kept.items() if field not in raw}, **raw}
    try:
        return normalize_agent_config(raw) or {}
    except ValueError as err:
        reason = str(err)
    if isinstance(raw, dict):
        current_app.logger.warning("Dropping the invalid parts of an imported agent config")
        warnings.append(f"Invalid config ({reason}); imported only the parts that are valid")
        return _valid_parts(raw)
    current_app.logger.warning("Ignoring an imported agent config that is not a mapping")
    warnings.append("Config is not a mapping; it was not imported")
    return _valid_parts(kept)


def serialize_agent(
    conn: Connection, agent: dict, user: str, exporter: Optional[str] = None, *, model_endpoints: bool = True
) -> dict:
    """Build the portable export document for an agent row.

    Args:
        conn: Open database connection.
        agent: The agent row.
        user: Whom its references resolve as (the agent's owner).
        exporter: The actual caller. Defaults to the owner for internal callers.
        model_endpoints: Whether a team's custom model carries its base URL. Only the team's Admins and
            Owner see it, so an Editor's export leaves it out.

    Returns:
        dict: The export document. References to deleted items and to a template's own are left out.

    Raises:
        ExportAccessDenied: The exporter has no Editor access to an item, or may not export it.
    """
    access = ExportAccess(conn, exporter or user, user)
    access.agent(agent)
    is_workflow = (agent.get("agent_type") or "") == "workflow"
    if is_workflow:
        # Steps carry their own dependencies. The agent's default model
        # supplies the run model for steps with no explicit selection.
        workflow_block, tools, sources, model, node_prompts = _serialize_workflow(
            access, agent, model_endpoints=model_endpoints
        )
        prompt = "default"
    else:
        tools = _serialize_tools(access, agent)
        sources = _serialize_sources(access, agent)
        sources.extend(entry for _, entry in _folder_entries(access, agent.get("knowledge_folder_ids") or []))
        model = _serialize_models(access, agent, endpoints=model_endpoints)
        prompt = _serialize_prompt(access, agent)
    spec = {
        "name": agent.get("name") or "",
        "description": agent.get("description") or "",
        "starters": stored_starters(agent),
        "agent_type": agent.get("agent_type") or "classic",
        "retriever": agent.get("retriever") or "classic",
        "chunks": int(agent["chunks"]) if agent.get("chunks") is not None else None,
        "prompt": prompt,
        "model": model,
        "sources": sources,
        "tools": tools,
        "limits": {
            "limited_token_mode": bool(agent.get("limited_token_mode", False)),
            "token_limit": agent.get("token_limit"),
            "limited_request_mode": bool(agent.get("limited_request_mode", False)),
            "request_limit": agent.get("request_limit"),
        },
        "json_schema": agent.get("json_schema"),
        "allow_system_prompt_override": bool(agent.get("allow_system_prompt_override", False)),
        # The people named to approve unattended tool calls are this workspace's users: their ids stay here.
        "config": forget_named_people(agent.get("config") or {}),
    }
    if spec["config"] != (agent.get("config") or {}):
        spec["approvers_omitted"] = True
    if is_workflow:
        spec["workflow"] = workflow_block
        if node_prompts:
            # The saved prompts the graph's steps run, keyed ``prompt-N`` in their configs.
            spec["prompts"] = node_prompts
    access.require_complete()
    _check_export_bounds(spec)
    return {
        "apiVersion": API_VERSION,
        "kind": KIND,
        "metadata": {"id": str(agent["id"]), "slug": agent.get("slug") or ""},
        "spec": spec,
    }


class _AgentYamlDumper(yaml.SafeDumper):
    """SafeDumper that renders multi-line strings as block scalars."""


def _str_representer(dumper, data):
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_AgentYamlDumper.add_representer(str, _str_representer)


def _size_label(size: int) -> str:
    """A byte bound as it is usually set: ``512 KB``, ``2 MB``, else ``1,000 bytes``."""
    if size % (1024 * 1024) == 0:
        return f"{size // (1024 * 1024)} MB"
    if size % 1024 == 0:
        return f"{size // 1024} KB"
    return f"{size:,} bytes"


def _document_bytes(text: str) -> int:
    """The size of an agent document as import measures it: its UTF-8 bytes, not its characters."""
    return len(text.encode("utf-8", "surrogatepass"))


def _document_too_large() -> AgentImportError:
    """The import refusal of a document over ``AGENT_IMPORT_MAX_BYTES``, naming the bound."""
    return AgentImportError(
        f"The agent file is larger than {_size_label(settings.AGENT_IMPORT_MAX_BYTES)}, the most an import accepts"
    )


def _over_count_bound(spec: dict) -> Optional[tuple[str, int, int]]:
    """The first section of ``spec`` with more entries than an import accepts.

    Counts the reference lists (``sources``, ``tools``, ``prompts``, ``model.available``) and, for a workflow
    agent, the graph's nodes and edges. Import and export both read it, so the two hold the same bounds.

    Args:
        spec: An agent document's ``spec``.

    Returns:
        ``(what, count, bound)`` for the first section over its bound, or None when every one fits.
    """
    references = settings.AGENT_IMPORT_MAX_REFERENCES
    model = spec.get("model")
    sections = [(key, spec.get(key), references) for key in ("sources", "tools", "prompts")]
    sections.append(("models", model.get("available") if isinstance(model, dict) else None, references))
    workflow = spec.get("workflow")
    if spec.get("agent_type") == "workflow" and isinstance(workflow, dict):
        sections.append(("workflow nodes", workflow.get("nodes"), settings.AGENT_IMPORT_MAX_WORKFLOW_NODES))
        sections.append(("workflow edges", workflow.get("edges"), settings.AGENT_IMPORT_MAX_WORKFLOW_EDGES))
    for what, value, bound in sections:
        if isinstance(value, list) and len(value) > bound:
            return what, len(value), bound
    return None


def _check_file_counts(spec: dict, *, exporting: bool = False) -> None:
    """Check counts before export, at parse and before applying a parsed import.

    Args:
        spec: The agent document's ``spec``.
        exporting: Report an export refusal when writing a file.

    Raises:
        AgentImportError: A section of an incoming file is over its limit.
        AgentExportError: A section of an outgoing file is over its limit.
    """
    if over := _over_count_bound(spec):
        what, count, bound = over
        if what == "workflow nodes":
            error = AgentExportError if exporting else AgentImportError
            raise error(
                f"This file contains {count} workflow nodes across all branches. Agent files accept at most {bound}.",
                code="workflow_file_node_limit",
                nodes=count,
                limit=bound,
            )
        if exporting:
            raise AgentExportError(
                f"This agent can't be exported: it has {count} {what}, and an import accepts at most {bound}"
            )
        raise AgentImportError(f"Too many {what} (max {bound})")


def _check_export_bounds(spec: dict) -> None:
    """Refuse an export whose counts an import of the file would refuse.

    The reference lists, the workflow's nodes and edges (see :func:`_over_count_bound`) and the actions of
    each API tool: import refuses a tool with more actions than ``AGENT_IMPORT_MAX_API_ACTIONS`` when it
    creates it, which it does on any instance that lacks the tool.

    Args:
        spec: The export document's ``spec``.

    Raises:
        AgentExportError: A count is over its bound; the message names the bound.
    """
    _check_file_counts(spec, exporting=True)
    bound = settings.AGENT_IMPORT_MAX_API_ACTIONS
    for tool in spec.get("tools") or []:
        actions = (tool.get("config") or {}).get("actions") if tool.get("type") == "api_tool" else None
        if isinstance(actions, dict) and len(actions) > bound:
            label = tool.get("display_name") or tool.get("name") or "api_tool"
            raise AgentExportError(
                f"This agent can't be exported: its API tool '{label}' has {len(actions)} actions, "
                f"and an import accepts at most {bound}"
            )


def check_export_size(text: str) -> None:
    """Refuse an exported YAML document larger than an import accepts, measured in UTF-8 bytes as import does.

    Args:
        text: The document :func:`agent_to_yaml` wrote.

    Raises:
        AgentExportError: The document is over ``AGENT_IMPORT_MAX_BYTES``; the message names the bound.
    """
    size = _document_bytes(text)
    bound = settings.AGENT_IMPORT_MAX_BYTES
    if size > bound:
        raise AgentExportError(
            f"This agent can't be exported: its file would be {size:,} bytes, over the "
            f"{_size_label(bound)} ({bound:,} bytes) an import accepts"
        )


def agent_to_yaml(export: dict) -> str:
    """Serialize an export document to YAML, preserving key order."""
    return yaml.dump(
        export,
        Dumper=_AgentYamlDumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )


# ---------------------------------------------------------------------------
# Parse
# ---------------------------------------------------------------------------


def _validate_workflow_shape(spec: dict) -> None:
    """Shallow-validate ``spec.workflow`` (deep graph validation runs at apply).

    A missing key or explicit null is allowed — a draft workflow agent may have
    no graph yet; only a present block must be well-formed. Its node and edge
    counts are bounded first, by :func:`_over_count_bound`.
    """
    workflow = spec.get("workflow")
    if workflow is None:
        return
    if not isinstance(workflow, dict):
        raise AgentImportError("spec.workflow must be a mapping")
    nodes = workflow.get("nodes")
    edges = workflow.get("edges")
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise AgentImportError("spec.workflow.nodes and spec.workflow.edges must be lists")
    for node in nodes:
        if not isinstance(node, dict) or not node.get("id") or not node.get("type"):
            raise AgentImportError("Every workflow node needs an 'id' and a 'type'")
    for edge in edges:
        if not isinstance(edge, dict) or not edge.get("id"):
            raise AgentImportError("Every workflow edge needs an 'id'")


def parse_agent_yaml(text: str) -> dict:
    """Parse and shallow-validate an agent YAML document.

    Args:
        text: The document.

    Returns:
        The parsed document.

    Raises:
        AgentImportError: The document is malformed, unsupported, or over a bound (its UTF-8 bytes, a
            reference list, the workflow's nodes or edges); a bound's message names it.
    """
    if text and _document_bytes(text) > settings.AGENT_IMPORT_MAX_BYTES:
        raise _document_too_large()
    try:
        doc = yaml.load(text, Loader=_SafeNoAliasLoader)
    except yaml.YAMLError as exc:
        raise AgentImportError(f"Invalid YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise AgentImportError("Top-level YAML must be a mapping")
    if doc.get("kind") != KIND:
        raise AgentImportError(f"Unsupported kind {doc.get('kind')!r}; expected {KIND!r}")
    if not str(doc.get("apiVersion") or "").startswith("docsgpt."):
        raise AgentImportError(f"Unsupported apiVersion {doc.get('apiVersion')!r}")
    spec = doc.get("spec")
    if not isinstance(spec, dict):
        raise AgentImportError("Missing or invalid 'spec'")
    if not spec.get("name"):
        raise AgentImportError("spec.name is required")
    _check_file_counts(spec)
    if spec.get("agent_type") == "workflow":
        _validate_workflow_shape(spec)
    # Held to the same rules as the agent routes; a file without them has none.
    try:
        spec["starters"] = normalize_starters(spec.get("starters"))
    except StartersError as exc:
        raise AgentImportError(f"spec.starters: {exc}") from exc
    return doc


# ---------------------------------------------------------------------------
# Reference resolution (shared by plan + apply)
# ---------------------------------------------------------------------------


def _resolve_target(conn, user: str, metadata: dict) -> dict:
    """The agent a file updates, matched by id then slug among ``user``'s own (the workspace's owner)."""
    repo = AgentsRepository(conn)
    metadata = metadata or {}
    agent_id = metadata.get("id")
    if agent_id and looks_like_uuid(str(agent_id)):
        row = repo.get(str(agent_id), user)
        if row:
            return {
                "action": "update",
                "agent_id": str(row["id"]),
                "matched_by": "id",
                "status": row.get("status"),
            }
    slug = metadata.get("slug")
    if slug:
        row = repo.find_by_slug(user, str(slug))
        if row:
            return {
                "action": "update",
                "agent_id": str(row["id"]),
                "matched_by": "slug",
                "status": row.get("status"),
            }
    return {"action": "create", "agent_id": None, "matched_by": None, "status": None}


def _find_user_tool(user_tools: list, tool_type: str, custom_name: str):
    """Match a stored tool by ``(type, custom_name)`` for idempotent reuse.

    Compares against the stored ``custom_name`` directly (export emits the
    raw value), so a named tool matches exactly and an unnamed one (``""``)
    reuses the first same-type tool rather than spawning a duplicate.
    """
    target = custom_name or ""
    for row in user_tools:
        if (row.get("name") or "") != tool_type:
            continue
        if (row.get("custom_name") or "") == target:
            return row
    return None


def _find_custom_model(customs: list[dict], spec_model: dict, *, by_endpoint: bool = False) -> Optional[dict]:
    """The stored model a file's custom model entry names, or None.

    Two models at the same endpoint can use different credentials. Prefer
    the exact destination-owned ref when its visible description matches.
    Without a base URL, only that exact match can resolve the entry.

    Args:
        customs: The workspace owner's models.
        spec_model: The file's entry.
        by_endpoint: Match on the endpoint and upstream id alone (case and trailing slash aside), so a team
            reuses its model whatever it is called; otherwise the name must match too.

    Returns:
        The matching row, or None.
    """
    ref = str(spec_model.get("ref") or "").strip().lower()
    base_url = spec_model.get("base_url") or ""
    upstream = spec_model.get("upstream_model_id") or ""
    name = spec_model.get("display_name") or ""
    fallback = None
    for row in customs:
        if row["display_name"] != name or row["upstream_model_id"] != upstream:
            continue
        if base_url and row["base_url"] != base_url:
            if not by_endpoint or endpoint_key(row["base_url"], upstream) != endpoint_key(base_url, upstream):
                continue
        if ref and str(row["id"]).lower() == ref:
            return row
        if fallback is None:
            fallback = row
    if not base_url:
        return None
    return matching_model(customs, base_url, upstream) if by_endpoint else fallback


def _tool_key(index: int) -> str:
    return f"tool-{index}"


# ---------------------------------------------------------------------------
# Plan (dry run)
# ---------------------------------------------------------------------------


def _plan_workflow_removal(conn: Connection, user: str, live: ImportTarget) -> Optional[dict]:
    """Show the permanent deletion caused by an explicit null on the last draft using a graph."""
    from docsgpt.api.user.workflows.routes import get_workflow_graph_version

    if not live.workflow or live.agent.get("status") == "published":
        return None
    wid = str(live.workflow["id"])
    if AgentsRepository(conn).count_by_workflow(wid, user) != 1:
        return None
    version = get_workflow_graph_version(live.workflow)
    return {
        "action": "delete",
        "nodes": len(live.nodes),
        "edges": len(WorkflowEdgesRepository(conn).find_by_version(wid, version)),
    }


def _workflow_will_run(conn: Connection, agent: dict | None, existing: dict | None) -> bool:
    """Check whether this import would change a graph runnable outside its builder.

    Args:
        conn: Open database connection.
        agent: The matched agent, if any.
        existing: The workflow the import will replace, locked during apply.

    Returns:
        Whether the target or another agent on the same graph can run it.
    """
    from docsgpt.api.user.agents.graph_checks import runs_outside_builder, workflow_runs_elsewhere

    return bool(agent) and (
        runs_outside_builder(conn, agent)
        or (existing is not None and workflow_runs_elsewhere(conn, existing["id"], str(agent["id"])))
    )


def _import_path_problem(workflow: dict) -> dict | None:
    """Check the portable graph without resolving or rewriting any references.

    Args:
        workflow: The file's workflow block after shallow validation.

    Returns:
        A review hint for a known overlong path. Apply validates the actual
        graph again under lock, including malformed edges skipped here.
    """
    nodes = [
        {
            "id": str(node["id"]),
            "type": node["type"],
            "title": str(node.get("title") or ""),
            "data": node.get("config"),
        }
        for node in workflow["nodes"]
    ]
    edges = [
        {"id": str(edge["id"]), "source": edge["source"], "target": edge["target"]}
        for edge in workflow["edges"]
        if isinstance(edge.get("source"), str) and isinstance(edge.get("target"), str)
    ]
    path = overlong_path(nodes, edges)
    if path is None:
        return None
    problem: dict[str, int | str] = {"visits": path.visits, "limit": WORKFLOW_MAX_VISITS}
    if path.loop:
        problem["loop"] = path.loop
    return problem


def _approvers_omitted(spec: dict) -> bool:
    """Flag anonymized recipients even in a new draft. A file marker is informational only."""
    config = _raw_import_config(spec)
    if spec.get("approvers_omitted") is True or forget_named_people(config) != config:
        return True
    workflow = spec.get("workflow")
    if spec.get("agent_type") == "workflow" and isinstance(workflow, dict):
        for node in workflow.get("nodes") or []:
            if node.get("type") != "ask_person":
                continue
            data = node.get("config")
            ask = _effective_node_config(data).get("ask") if isinstance(data, dict) else None
            if node.get("approvers_omitted") is True or (isinstance(ask, dict) and ask.get("mode") == "people"):
                return True
    return False


def plan_import(
    conn: Connection, user: str, doc: dict, resolution: Optional[dict] = None, *,
    workspace: Optional[Workspace] = None, document: Optional[str] = None,
) -> dict:
    """Resolve every reference without writing; returns a resolution report.

    New references resolve inside the workspace. An exact update can retain
    a live share on the same agent and step. A team can't take a personal-only tool, and a
    custom model the team lacks is added only by an Admin, so those read
    ``unavailable`` with a ``reason`` code.

    Args:
        conn: Open database connection.
        user: The person importing.
        doc: The parsed document.
        resolution: Optional mappings to preview along with automatic matches.
        workspace: Where the import lands; Personal when None.
        document: The original YAML text, so even whitespace changes require a fresh review.

    Returns:
        dict: ``target``, ``sources`` (folder entries also carry ``key``,
        ``path``, ``path_key`` and ``target_path``), ``tools``, ``prompt``,
        ``prompts`` (a workflow's step prompts: ``[{key, name, status}]``,
        ``reuse`` or ``create``), ``models``, ``model_choices``, ``replacement_models``,
        ``workflow``, ``warnings``, ``workspace``, ``approvers_omitted`` and ``review``.
    """
    ws = workspace or _personal_workspace(user)
    owner = ws.owner_id
    team = ws.is_team
    spec = doc["spec"]
    metadata = doc.get("metadata") or {}
    target = _resolve_target(conn, owner, metadata)
    if has_request_context() and (reason := _restricted_token_denial(conn, user, doc, owner, target=target)):
        raise ImportRefused({"success": False, "error": "resource_not_allowed", "message": reason}, 403)
    live = ImportTarget.read(conn, owner, target, metadata)
    resolution = resolution if isinstance(resolution, dict) else {}

    warnings: list[str] = []
    spec = _with_source_keys(spec, warnings)
    retained = live.retained(conn, user, spec)
    finder = _FolderFinder(conn, owner)
    ambiguous: dict[str, str] = {}
    source_ids, source_map = _apply_sources(
        conn, owner, spec, resolution, warnings, retained=retained, ambiguous=ambiguous,
    )
    folder_ids, folder_map = _apply_folders(conn, owner, spec, resolution, warnings, finder=finder)
    sources = []
    folder_handles = iter(_folder_handles(spec))
    for src in spec.get("sources") or []:
        if _is_folder_entry(src):
            handle = next(folder_handles)
            name = src.get("name") or ""
            folder_id = folder_map.get(handle.key if src.get("key") else name)
            sources.append(
                {
                    "name": name,
                    "type": FOLDER_ENTRY_TYPE,
                    "status": "matched" if folder_id else "missing",
                    "target_id": folder_id,
                    "key": handle.key,
                    "path": handle.path,
                    "path_key": handle.path_key,
                    "target_path": finder.path_names(folder_id) if folder_id else None,
                }
            )
            continue
        name = src.get("name") or ""
        key = source_key(src)
        sid = source_map.get(key)
        sources.append({
            "name": name,
            "type": src.get("type") or "",
            "status": "matched" if sid else "missing",
            "target_id": sid,
            **({"key": key} if src.get("key") else {}),
            **({"reason": "ambiguous", "warning": ambiguous[key]} if key in ambiguous else {}),
        })

    tool_ids, tool_map = _apply_tools(conn, owner, spec, resolution, [], retained=retained, dry_run=True)
    tools = []
    for index, tool in enumerate(spec.get("tools") or []):
        tool_type = tool.get("type") or ""
        if tool.get("builtin"):
            available = tool_map.get(_tool_key(index))
            tools.append(
                {
                    "key": _tool_key(index),
                    "type": tool_type,
                    "builtin": True,
                    "status": "builtin" if available else "unavailable",
                    "target_id": default_tool_id(tool_type) if available else None,
                }
            )
            continue
        custom_name = tool.get("name") or ""
        match = tool_map.get(_tool_key(index))
        if match:
            tools.append(
                {
                    "key": _tool_key(index),
                    "type": tool_type,
                    "name": custom_name,
                    "status": "reuse",
                    "target_id": match,
                }
            )
            continue
        available = _tool_instance(tool_type) is not None
        refusal = _team_tool_refusal(tool_type, tool.get("config")) if team and available else None
        entry = {
            "key": _tool_key(index),
            "type": tool_type,
            "name": custom_name,
            "status": "create" if available and not refusal else "unavailable",
            "requires_secrets": [] if refusal else tool.get("requires_secrets") or _live_requires_secrets(tool_type),
        }
        if refusal:
            entry["reason"] = refusal
            warnings.append(f"Tool '{tool_type}' can only be added in a Personal workspace; it will be left off")
        tools.append(entry)

    prompt_spec = spec.get("prompt")
    prompt_id = None
    stored = _prompt_spec(spec)
    if stored is not None:
        name, content = stored
        if prompt_id := retained.get(("prompt", "")):
            status = "reuse"
        elif match := PromptsRepository(conn).find(owner, name, content):
            status = "reuse"
            prompt_id = str(match["id"])
        elif match := _editable_prompt(conn, owner, target.get("agent_id"), name):
            status = "update"
            prompt_id = str(match["id"])
        else:
            status = "create"
        prompt = {"status": status, "name": name}
    elif prompt_spec in STORED_PROMPT_PRESETS:
        prompt_id = prompt_spec
        prompt = {"status": "preset", "name": prompt_spec}
    else:
        prompt = {"status": "default"}
    prompts_repo = PromptsRepository(conn)
    node_prompts = []
    prompt_ids = {}
    for key, name, content in _node_prompt_entries(spec):
        if rid := retained.get(("prompt", key)):
            prompt_ids[key] = rid
        elif match := prompts_repo.find(owner, name, content):
            prompt_ids[key] = str(match["id"])
        node_prompts.append({"key": key, "name": name, "status": "reuse" if key in prompt_ids else "create"})

    models = []
    resolved_models = _apply_models(
        conn, owner, spec, resolution, warnings, live=live, add_refusal=_model_add_refusal(team, ws.role), plan=models,
    )

    file_config = _raw_import_config(spec)
    if isinstance(file_config, dict):
        _with_usable_search_model(conn, owner, file_config, warnings)

    workflow_plan = None
    wf_spec = spec.get("workflow")
    if spec.get("agent_type") == "workflow":
        if isinstance(wf_spec, dict):
            workflow_plan = {
                "nodes": len(wf_spec.get("nodes") or []),
                "edges": len(wf_spec.get("edges") or []),
                "file_node_limit": settings.AGENT_IMPORT_MAX_WORKFLOW_NODES,
                "action": "update" if live.workflow else "create",
            }
            if workflow_plan["nodes"] > WORKFLOW_MAX_VISITS and _workflow_will_run(
                conn, live.agent, live.workflow
            ):
                if problem := _import_path_problem(wf_spec):
                    workflow_plan["overlong_path"] = problem
        elif "workflow" in spec:
            # Explicit ``workflow: null`` (vs. an omitted key, which changes
            # nothing). Apply clears the link and reaps the row when no other
            # agent references it, destroying the graph, its run history and
            # its artifacts — the dry-run has to say so before the user commits.
            workflow_plan = _plan_workflow_removal(conn, owner, live)

    # Use the same resolvers as apply, without creating missing rows or collecting secrets.
    # New ids can never preserve an existing dependency.
    fields = _reference_fields(live, spec, prompt_id, source_ids, folder_ids, tool_ids, resolved_models)
    # Named people are never installed from a file, even a hand-edited one.
    fields["config"] = {}
    nodes = _import_nodes(
        conn, owner, spec, live, tool_map, source_map, folder_map, prompt_ids, [], personal=not team,
    )
    choices = []
    if spec.get("agent_type") == "workflow":
        fields["default_model_id"], choices = resolve_workflow_models(
            conn, owner, live, spec, nodes, resolved_models.by_key, resolution, plan=models,
        )
    if spec.get("agent_type") == "workflow" and "workflow" in spec and wf_spec is None:
        if target["status"] != "published":
            fields["workflow_id"] = None
    review = live.review(
        user, owner, document or agent_to_yaml(doc), metadata, fields, nodes,
        deletes_workflow=(workflow_plan or {}).get("action") == "delete",
    )
    return {
        "review": review,
        "approvers_omitted": _approvers_omitted(spec),
        "target": target,
        "sources": sources,
        "tools": tools,
        "prompt": prompt,
        "prompts": node_prompts,
        "models": models,
        "model_choices": choices,
        "replacement_models": replacement_models(conn, owner) if choices else [],
        "workflow": workflow_plan,
        "warnings": warnings,
        "workspace": ws.payload(),
    }


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _prompt_spec(spec: dict) -> Optional[tuple[str, str]]:
    """The file's stored prompt as ``(name, content)``, or None for a preset or the default."""
    prompt_spec = spec.get("prompt")
    if not isinstance(prompt_spec, dict):
        return None
    return prompt_spec.get("name") or "Imported prompt", prompt_spec.get("content") or ""


def _editable_prompt(
    conn, owner: str, agent_id: Optional[str], name: str, *, for_update: bool = False
) -> Optional[dict]:
    """The updated agent's own prompt, when the file keeps its name and no other agent or workflow step uses it.

    Re-applying an edited file then changes that prompt in place, as an edit in the UI would, instead
    of leaving the old text behind as another prompt with the same name on every apply.

    Args:
        conn: Open database connection.
        owner: The workspace's owner.
        agent_id: The agent the file updates; None when it creates one.
        name: The file's prompt name.
        for_update: Lock the prompt before counting its agents and workflow steps, for a caller that
            then edits it. Pointing an agent at a prompt takes a key-share lock on it through the
            foreign key, and an import reusing it for a workflow step locks it outright
            (:func:`_apply_node_prompts`); this lock waits for either and then blocks both, so the
            count stays true until the edit commits.

    Returns:
        The prompt row, or None.
    """
    if not agent_id:
        return None
    agents = AgentsRepository(conn)
    agent = agents.get(agent_id, owner)
    prompt_id = str((agent or {}).get("prompt_id") or "")
    if not prompt_id or prompt_id in STORED_PROMPT_PRESETS:
        return None
    row = PromptsRepository(conn).get(prompt_id, owner, for_update=for_update)
    if row is None or row.get("name") != name:
        return None
    if agents.count_by_prompt(prompt_id, exclude_agent_id=agent_id):
        return None
    if WorkflowNodesRepository(conn).count_by_prompt(prompt_id):
        return None
    return row


def _apply_prompt(
    conn, user: str, spec: dict, created_by: Optional[str] = None, agent_id: Optional[str] = None
) -> Optional[str]:
    """The agent's ``prompt_id`` for the file's prompt.

    Args:
        conn: Open database connection.
        user: The workspace's owner (the importer, or the team's principal).
        spec: The document's ``spec``.
        created_by: The person importing, recorded on a prompt made here.
        agent_id: The agent the file updates, whose own prompt takes an edit in place.

    Returns:
        A preset name (``creative`` / ``strict``), the id of the owner's prompt
        with the file's name and content (made when missing, or the agent's
        own prompt edited to match), or None for the default and for an
        unknown name.
    """
    prompt_spec = spec.get("prompt")
    if prompt_spec in STORED_PROMPT_PRESETS:
        return prompt_spec
    stored = _prompt_spec(spec)
    if stored is None:
        return None
    name, content = stored
    repo = PromptsRepository(conn)
    # Locked until the agent points at it: another import editing it in place waits, then
    # counts this agent and leaves it alone; one that edited it first leaves it unmatched here.
    row = repo.find(user, name, content, for_update=True)
    if row is None:
        row = _editable_prompt(conn, user, agent_id, name, for_update=True)
        if row is not None:
            repo.update(str(row["id"]), user, name, content)
    # A team's prompt names who added it: the trigger fills that in for a person only.
    row = row or repo.create(user, name, content, created_by=created_by)
    return str(row["id"])


def _node_prompt_entries(spec: dict) -> list[tuple[str, str, str]]:
    """A workflow file's step prompts (``spec.prompts``) as ``(key, name, content)``, malformed entries skipped.

    Args:
        spec: The document's ``spec``.

    Returns:
        list: One tuple per entry with a key, in file order.
    """
    if (spec.get("agent_type") or "") != "workflow" or not isinstance(spec.get("prompts"), list):
        return []
    entries = []
    for entry in spec["prompts"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str) or not entry["key"]:
            continue
        name = entry.get("name") if isinstance(entry.get("name"), str) else ""
        content = entry.get("content") if isinstance(entry.get("content"), str) else ""
        entries.append((entry["key"], name or "Imported prompt", content))
    return entries


def _apply_node_prompts(
    conn: Connection, user: str, spec: dict, created_by: Optional[str] = None,
    *, retained: Optional[dict[tuple[str, str], str]] = None,
) -> dict[str, str]:
    """The workspace's prompt for each of a workflow file's step prompts, made when missing.

    Matched like a classic agent's prompt, by name and content among the
    workspace owner's prompts, so the same file applied twice reuses them.

    Args:
        conn: Open database connection.
        user: The workspace's owner (the importer, or the team's principal).
        spec: The document's ``spec``.
        created_by: The person importing, recorded on a prompt made here.
        retained: Existing references verified against all uses on this workflow.

    Returns:
        dict: Prompt id by the file's ``prompt-N`` key.
    """
    repo = PromptsRepository(conn)
    ids: dict[str, str] = {}
    for key, name, content in _node_prompt_entries(spec):
        if rid := (retained or {}).get(("prompt", key)):
            ids[key] = rid
            continue
        # Locked until the steps naming it are written, as in _apply_prompt: an import editing
        # it in place waits, then counts those steps and leaves it alone.
        row = repo.find(user, name, content, for_update=True) or repo.create(
            user, name, content, created_by=created_by
        )
        ids[key] = str(row["id"])
    return ids


def _with_source_keys(spec: dict, warnings: list[str]) -> dict:
    """Give a legacy file the same mapping keys as a new export without changing the reviewed document.

    A step listing all occurrences of a repeated name uses the whole group. For a subset, the old
    file cannot say which source belonged on that step. Never add the others by guessing.
    """
    sources = spec.get("sources") or []
    if not isinstance(sources, list) or any(not isinstance(entry, dict) for entry in sources):
        raise AgentImportError("spec.sources must be a list of mappings")
    entries = [entry.copy() for entry in sources]
    replacements = _assign_source_keys([entry for entry in entries if not _is_folder_entry(entry)])
    if not replacements:
        return spec
    spec = {**spec, "sources": entries}
    if spec.get("agent_type") != "workflow" or not spec.get("workflow"):
        return spec
    spec["workflow"] = copy.deepcopy(spec["workflow"])
    for node in spec["workflow"].get("nodes") or []:
        if node.get("type") != "agent" or not isinstance(node.get("config"), dict):
            continue
        cfg = _effective_node_config(node["config"])
        refs = [str(ref) for ref in _node_values(cfg.get("sources"))]
        for name, keys in replacements.items():
            if name not in refs:
                continue
            if refs.count(name) == len(keys):
                ordered = iter(keys)
                refs = [next(ordered) if ref == name else ref for ref in refs]
            else:
                refs = [ref for ref in refs if ref != name]
                warnings.append(
                    f"Workflow step '{node['id']}' left out ambiguous source '{name}'. "
                    "Re-export the agent or use distinct source keys in the file."
                )
        cfg["sources"] = refs
    return spec


def _apply_sources(
    conn: Connection, user: str, spec: dict, resolution: dict, warnings: list, *,
    retained: dict[tuple[str, str], str], ambiguous: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, Optional[str]]]:
    """Resolve by explicit pick, retained reference, then a unique name in both file and workspace.

    A plan links each ambiguity warning to its key so the importer can show it beside that choice.
    """
    repo = SourcesRepository(conn)
    mapping = resolution.get("sources")
    if not isinstance(mapping, dict):
        mapping = {}
    entries = [src for src in spec.get("sources") or [] if isinstance(src, dict) and not _is_folder_entry(src)]
    counts = Counter(str(src.get("name") or "").lower() for src in entries)
    id_by_key = {}
    for src in entries:
        key = source_key(src)
        name = str(src.get("name") or "")
        label = f"'{name}' ({key})" if key != name else f"'{name}'"
        sid = retained.get(("source", key))
        if mapped := mapping.get(key):
            if str(mapped) != sid:
                owned = repo.get_any(str(mapped), user)
                sid = str(owned["id"]) if owned else None
                if not sid:
                    warnings.append(f"Source mapping for {label} {_not_here(user)} and was left unattached")
        elif not sid:
            repeated = counts[name.lower()] > 1
            matches = [] if repeated else repo.matching_ids_by_name(user, name)
            if repeated or len(matches) > 1:
                warning = f"Source {label} has an ambiguous name and was left unattached"
                warnings.append(warning)
                if ambiguous is not None:
                    ambiguous[key] = warning
            elif matches:
                sid = matches[0]
            else:
                warnings.append(f"Source {label} not found; left unattached")
        id_by_key[key] = sid
    return list(dict.fromkeys(sid for sid in id_by_key.values() if sid)), id_by_key


def _folder_missing(name: str) -> str:
    return f"Folder '{name}' not found; left unattached"


class _FolderFinder:
    """The workspace's folder tree, matched to a file's folder entries by path, then by name.

    The tree is its owner's one tree: the importer's own in Personal, the
    team's in a team. Names compare ignoring case; among several matches the
    oldest folder wins.
    """

    def __init__(self, conn, owner: str) -> None:
        from docsgpt.api.user.folders.service import folder_paths
        from docsgpt.storage.db.repositories.folders import FoldersRepository

        folders = FoldersRepository(conn).list_for_user(owner)
        self._paths = folder_paths(folders)
        # Indexed once, oldest first, so each entry is one lookup and the first folder of a path or name wins.
        self._by_path: dict[tuple, str] = {}
        self._by_name: dict[str, str] = {}
        for folder in folders:
            fid = str(folder["id"])
            self._by_path.setdefault(self._key(p["name"] for p in self._paths.get(fid, [])), fid)
            self._by_name.setdefault(str(folder.get("name") or "").strip().casefold(), fid)

    @staticmethod
    def _key(names) -> tuple:
        return tuple(str(n or "").strip().casefold() for n in names)

    def path_names(self, folder_id: str) -> list[str]:
        """The names from the top-level folder down to ``folder_id`` in this tree."""
        return [p["name"] or "" for p in self._paths.get(str(folder_id).lower(), [])]

    def find(self, entry: dict) -> Optional[str]:
        """The id of the tree's folder an entry names, or None."""
        path = entry.get("path")
        if isinstance(path, list) and path:
            match = self._by_path.get(self._key(path))
            if match is not None:
                return match
        name = str(entry.get("name") or "").strip().casefold()
        if not name:
            return None
        return self._by_name.get(name)


class _FolderHandle(NamedTuple):
    """How a client names one folder entry of a file when it picks its folder by hand.

    Attributes:
        key: The entry's ``key``, or ``folder-N`` by its place among the folder entries.
        path: The names down to it, when the file carries them.
        path_key: ``path`` joined with ``/``.
        name: The folder's name.
    """

    key: str
    path: Optional[list[str]]
    path_key: Optional[str]
    name: str

    def labels(self) -> list[str]:
        """The keys a hand-picked folder may come under, most exact first, each once."""
        return list(dict.fromkeys(label for label in (self.key, self.path_key, self.name) if label))


def _folder_handles(spec: dict) -> list[_FolderHandle]:
    """One :class:`_FolderHandle` per folder entry of ``spec.sources``, in order."""
    out: list[_FolderHandle] = []
    for entry in spec.get("sources") or []:
        if not _is_folder_entry(entry):
            continue
        key = entry.get("key")
        key = key if isinstance(key, str) and key else _folder_key(len(out))
        raw_path = entry.get("path")
        path = [str(p or "") for p in raw_path] if isinstance(raw_path, list) and raw_path else None
        out.append(_FolderHandle(key, path, "/".join(path) if path else None, str(entry.get("name") or "")))
    return out


def _hand_picked(mapping: dict, handles: list[_FolderHandle], warnings: list) -> list[Optional[str]]:
    """The folder id a client picked for each folder entry, or None.

    ``resolution["folders"]`` is keyed by an entry's ``key``, its full path
    (``path_key``) or its name. A key that fits more than one entry of the
    file (two folders of one name, say) can't say which it means, so it is
    ignored with a warning; the entry falls back to matching.

    Args:
        mapping: ``resolution["folders"]``.
        handles: The file's folder entries (:func:`_folder_handles`).
        warnings: Gets a note per ambiguous key.

    Returns:
        list: One raw folder id (unchecked) or None per entry.
    """
    counts = Counter(label for handle in handles for label in handle.labels())
    warned: set[str] = set()
    out: list[Optional[str]] = []
    for handle in handles:
        picked = None
        for label in handle.labels():
            value = mapping.get(label)
            if not value or not isinstance(value, str):
                continue
            if counts[label] > 1:
                if label not in warned:
                    warned.add(label)
                    warnings.append(f"Folder mapping '{label}' names more than one folder in the file; ignored")
                continue
            picked = value
            break
        out.append(picked)
    return out


def _apply_folders(
    conn: Connection, user: str, spec: dict, resolution: dict, warnings: list, *,
    finder: Optional[_FolderFinder] = None,
) -> tuple[list[str], dict[str, Optional[str]]]:
    """Resolve the file's knowledge folders in the workspace's tree; returns ``(ids, id_by_ref)``.

    A ``resolution["folders"]`` entry picks a folder by hand (see
    :func:`_hand_picked`); it must be a folder of the workspace's tree. An
    entry left unmatched is dropped with a warning. ``id_by_ref`` maps each
    entry's ``key`` (``folder-N``, how a workflow node names it) to its
    folder, and each name to the first folder of that name, for older files
    whose nodes name folders.

    Args:
        conn: Open database connection.
        user: The workspace's owner (the importer, or the team's principal).
        spec: The document's ``spec``.
        resolution: The client's picks.
        warnings: Gets a note per folder left off.
        finder: Reuse the tree loaded for a plan's folder paths.
    """
    from docsgpt.api.user.folder_knowledge import owned_source_folders

    mapping = resolution.get("folders")
    if not isinstance(mapping, dict):
        mapping = {}
    finder = finder or _FolderFinder(conn, user)
    entries = [entry for entry in spec.get("sources") or [] if _is_folder_entry(entry)]
    picks = _hand_picked(mapping, _folder_handles(spec), warnings)
    resolved: list[str] = []
    id_by_name: dict[str, Optional[str]] = {}
    id_by_key: dict[str, Optional[str]] = {}
    for entry, picked in zip(entries, picks):
        name = entry.get("name") or ""
        id_by_name.setdefault(name, None)
        key = entry.get("key")
        key = key if isinstance(key, str) and key else None
        if key:
            id_by_key[key] = None
        folder_id = None
        if picked:
            owned = owned_source_folders(conn, [picked], user)
            if owned:
                folder_id = owned[0]
            else:
                warnings.append(f"Folder mapping for '{name}' {_not_here(user)}; ignored")
        if folder_id is None:
            folder_id = finder.find(entry)
        if folder_id is None:
            warnings.append(_folder_missing(name))
            continue
        folder_id = folder_id.lower()
        id_by_name[name] = id_by_name[name] or folder_id
        if key:
            id_by_key[key] = folder_id
        if folder_id not in resolved:
            resolved.append(folder_id)
    return resolved, {**id_by_name, **id_by_key}


def _validate_tool_urls(tool_type: str, config: dict) -> Optional[str]:
    """SSRF-guard imported tool config to parity with the create routes.

    Returns an error message if a URL is unsafe, else None.
    """
    try:
        if tool_type == "mcp_tool":
            server_url = (config.get("server_url") or "").strip()
            if server_url:
                validate_url(server_url)
        elif tool_type == "api_tool":
            url = (config.get("url") or "").strip()
            if url:
                validate_url(url)
    except SSRFError:
        return f"Tool '{tool_type}' has an unsafe URL; not created"
    return None


def _create_tool_from_spec(
    conn, user: str, tool: dict, secrets: dict, warnings: list, created_by: Optional[str] = None
) -> Optional[str]:
    """Create the file's tool for the workspace's owner, or skip it with a warning.

    In a team the tool is the team's: its secrets are sealed to the team's
    principal (every member's run opens them as the team), it names the
    importer as its creator, and it is in the importer's chats by their own
    preference, not by the row's ``status``. A kind a team can't hold is skipped.

    Args:
        conn: Open database connection.
        user: The workspace's owner (the importer, or the team's principal).
        tool: The file's tool entry.
        secrets: The client's values for its secret fields.
        warnings: Gets a note when it is skipped.
        created_by: The person importing.

    Returns:
        The new tool's id, or None.
    """
    from docsgpt.api.user.tools.routes import _encrypt_secret_fields, _seal_api_tool_secrets, transform_actions

    tool_type = tool.get("type") or ""
    inst = _tool_instance(tool_type)
    if inst is None:
        warnings.append(f"Tool type '{tool_type}' not available on this instance; skipped")
        return None
    config_requirements = inst.get_config_requirements() or {}
    # An imported tool starts with no note that a connection was removed.
    config = carry_removed_connection(dict(tool.get("config") or {}), None)
    config.update(secrets or {})
    team = is_principal_id(user)
    if team and _team_tool_refusal(tool_type, config):
        warnings.append(f"Tool '{tool_type}' can only be added in a Personal workspace; skipped")
        return None
    if tool_type == "api_tool":
        label = tool.get("display_name") or tool.get("name") or tool_type
        config["actions"] = _sanitize_api_tool_actions(
            config.get("actions"), label, warnings
        )
        if not config["actions"]:
            # Zero actions means a dead tool — the executor resolves api_tool
            # calls exclusively through config["actions"]. Reachable via older
            # exports (which couldn't carry actions) or a fully-dropped block.
            warnings.append(
                f"API tool '{label}' was created without any actions; "
                "configure its actions in the tool's settings before use"
            )
    missing = [k for k in _secret_field_names(config_requirements, required_only=True) if not config.get(k)]
    if missing:
        warnings.append(f"Tool '{tool_type}' needs secret(s) {missing}; not created")
        return None
    url_error = _validate_tool_urls(tool_type, config)
    if url_error:
        warnings.append(url_error)
        return None
    provided_secrets = [k for k in _secret_field_names(config_requirements) if config.get(k)]
    storage_config = _encrypt_secret_fields(config, config_requirements, user)
    if tool_type == "api_tool":
        # Header and query values a file carries are sealed under the owner like
        # the create route's, not stored as plaintext in the actions.
        storage_config = _seal_api_tool_secrets(storage_config, {}, user)
    if provided_secrets and not storage_config.get("encrypted_credentials"):
        warnings.append(f"Tool '{tool_type}' secret encryption failed; not created")
        return None
    actions = transform_actions(inst.get_actions_metadata() or [])
    actions = _apply_action_overrides(actions, tool.get("actions"), tool_type, warnings)
    created = UserToolsRepository(conn).create(
        user,
        tool_type,
        config=storage_config,
        custom_name=tool.get("name") or "",
        display_name=tool.get("display_name") or tool_type,
        description=tool.get("description") or "",
        config_requirements=config_requirements,
        actions=actions,
        status=not team,
        created_by=created_by,
    )
    if team and created_by:
        UserToolPreferencesRepository(conn).set_in_chat(created_by, str(created["id"]), True)
    return str(created["id"])


def _apply_tools(
    conn: Connection, user: str, spec: dict, resolution: dict, warnings: list, created_by: Optional[str] = None,
    *, retained: dict[tuple[str, str], str], dry_run: bool = False,
) -> tuple[list[str], dict[str, Optional[str]]]:
    """Resolve spec tools among ``user``'s (the workspace's owner's); returns ``(ids, id_by_key)``.

    A tool the file needs and the workspace lacks is created for its owner,
    naming ``created_by`` (see :func:`_create_tool_from_spec`).
    ``id_by_key`` maps each spec entry's ``tool-N`` key to its resolved id
    (or None when skipped/unavailable) so a workflow graph's node configs —
    which reference tools by those keys — can be rewritten from the same
    resolution.
    """
    repo = UserToolsRepository(conn)
    user_tools = repo.list_for_user(user)
    decisions = resolution.get("tools")
    if not isinstance(decisions, dict):
        decisions = {}
    out: list[str] = []
    id_by_key: dict[str, Optional[str]] = {}

    def _resolve(key: str, tid: Optional[str]) -> None:
        id_by_key[key] = tid
        if tid:
            out.append(tid)

    for index, tool in enumerate(spec.get("tools") or []):
        key = _tool_key(index)
        tool_type = tool.get("type") or ""
        decision = decisions.get(key)
        if not isinstance(decision, dict):
            decision = {}
        choice = decision.get("decision")

        if tool.get("builtin"):
            if synthesize_tool_by_name(tool_type) is None:
                warnings.append(f"Built-in tool '{tool_type}' unavailable; skipped")
                _resolve(key, None)
                continue
            _resolve(key, default_tool_id(tool_type))
            continue

        if choice == "skip":
            _resolve(key, None)
            continue
        existing = retained.get(("tool", key))
        if existing and choice != "create" and (choice != "reuse" or decision.get("tool_id") == existing):
            _resolve(key, existing)
            continue
        if choice == "reuse" and decision.get("tool_id"):
            # Ownership-check the client-supplied id before linking (IDOR guard).
            tid = str(decision["tool_id"])
            if is_synthesized_tool_id(tid) or repo.get_any(tid, user):
                _resolve(key, tid)
            else:
                warnings.append(f"Tool reuse id '{tid}' {_not_here(user)}; ignored")
                _resolve(key, None)
            continue

        custom_name = tool.get("name") or ""
        match = _find_user_tool(user_tools, tool_type, custom_name)
        if match and choice != "create":
            _resolve(key, str(match["id"]))
            continue

        if dry_run:
            _resolve(key, None)
            continue
        created_id = _create_tool_from_spec(
            conn, user, tool, decision.get("secrets") or {}, warnings, created_by=created_by
        )
        _resolve(key, created_id)
        if created_id:
            # Record so a later identical spec entry reuses rather than re-creates.
            user_tools.append({"id": created_id, "name": tool_type, "custom_name": custom_name})
    return out, id_by_key


class _ResolvedModels(NamedTuple):
    """Model references for this import, and whether it added any registry entries."""

    allowed: Optional[list[str]]
    default_id: Optional[str]
    by_key: dict[str, Optional[str]]
    created: bool


def _apply_models(
    conn: Connection,
    user: str,
    spec: dict,
    resolution: dict,
    warnings: list,
    *,
    live: ImportTarget,
    created_by: Optional[str] = None,
    add_refusal: Optional[str] = None,
    plan: Optional[list[dict]] = None,
) -> _ResolvedModels:
    """Resolve the file's models for ``user`` (the workspace's owner).

    A model id that names a custom model ``user`` doesn't own is dropped. In a team a described custom model
    reuses the team's model with the same endpoint, whatever its name; without one it is added for the team
    (``created_by`` recorded and audited) unless ``add_refusal`` says the importer may not.

    Args:
        conn: Open connection.
        user: The workspace's owner: the importer, or the team's principal.
        spec: The file's ``spec``.
        resolution: The client's picks (``models``: display name -> ``{api_key}``).
        warnings: Collects what was left off.
        live: The target before import, including its currently selected model ids.
        created_by: The person importing, recorded on a model added for a team.
        add_refusal: Why no custom model may be added (from :func:`_model_add_refusal`), or None.
        plan: Collect status entries instead of creating missing models during a dry run.

    Returns:
        The model selections, key mapping and whether the registry needs refreshing after commit.
    """
    model_spec = spec.get("model") or {}
    repo = UserCustomModelsRepository(conn)
    team = is_principal_id(user)
    customs = repo.list_for_user(user)
    decisions = resolution.get("models")
    if not isinstance(decisions, dict):
        decisions = {}
    name_to_id: dict[str, Optional[str]] = {}
    models: list[str] = []
    created_any = False

    available = model_spec.get("available") or []
    live_models: set[str] = set()
    if available and spec.get("agent_type") == "workflow" and live.agent:
        live_models = {
            dep.item.lower() for dep in dependencies(live.agent, live.nodes) if dep.kind in {"default_model", "model"}
        }
    keys = Counter(
        entry if isinstance(entry, str) else str(entry.get("key") or entry.get("display_name") or "")
        for entry in available if isinstance(entry, (str, dict))
    )
    ambiguous = {key for key, count in keys.items() if count > 1}
    for key in sorted(ambiguous):
        warnings.append(f"Multiple models share the name '{key}'. Choose a model for each use.")

    refused = _unowned_models(conn, user, [e for e in available if isinstance(e, str)])
    for entry in available:
        if isinstance(entry, str):
            usable = entry.lower() not in refused and validate_model_id(entry, user)
            if plan is not None:
                plan.append({"id": entry, "status": "matched" if usable else "unavailable"})
            name_to_id[entry] = entry if usable and entry not in ambiguous else None
            if usable:
                models.append(entry)
            elif entry.lower() in refused:
                warnings.append(f"Model '{entry}' is a custom model of another workspace; skipped")
            else:
                warnings.append(f"Model '{entry}' not available; skipped")
            continue
        if not isinstance(entry, dict):
            continue
        display_name = entry.get("display_name") or ""
        key = str(entry.get("key") or display_name)
        default_only = entry.get("default_only") is True and key == model_spec.get("default")
        # Reserve even unresolvable names: never substitute a catalog model
        # or another custom model that happens to share the display name.
        name_to_id[key] = None
        match = _find_custom_model(customs, entry, by_endpoint=team)
        # A file may name a saved alias by ref alone, without disclosing its URL.
        endpoint = (match or entry).get("base_url") or ""
        if hosted_endpoint_disabled(endpoint):
            if plan is not None:
                plan.append({
                    "display_name": display_name, "status": "unavailable", "requires_secrets": [],
                    "reason": "hosted_docsgpt_disabled", **({"key": key} if entry.get("key") else {}),
                })
            warnings.append(f"Custom model '{display_name}' uses disabled hosted DocsGPT and was skipped")
            continue
        # A portable match can serve another workspace. If this file names a live
        # selection that disappeared, a different account needs an explicit choice.
        ref = str(entry.get("ref") or "").strip().lower()
        changed_ref = match is not None and ref in live_models and str(match["id"]).lower() != ref
        if match and not changed_ref:
            if not default_only:
                models.append(str(match["id"]))
            if key not in ambiguous:
                name_to_id[key] = str(match["id"])
        can_create = not match and not add_refusal and complete_custom_model(entry)
        if not match and add_refusal:
            warnings.append(_model_left_off(display_name, add_refusal))
        elif not match and not can_create:
            warnings.append(f"Custom model '{display_name}' needs a name, upstream model ID and endpoint; skipped")
        if plan is not None:
            status = "reuse" if match else "create"
            if key in ambiguous or changed_ref or (not match and not can_create):
                status = "unavailable"
            if match and not match.get("enabled"):
                status = "unavailable"
            report = {
                "display_name": display_name, "status": status,
                "requires_secrets": ["api_key"] if status == "create" else [],
            }
            if hosted_docsgpt_endpoint(endpoint):
                report["hosted_docsgpt"] = True
            if entry.get("key"):
                report["key"] = key
            if not match and add_refusal:
                report["reason"] = add_refusal
            plan.append(report)
            continue
        if not can_create or key in ambiguous:
            continue
        decision = decisions.get(key)
        api_key = decision.get("api_key") if isinstance(decision, dict) else None
        if not isinstance(api_key, str) or not api_key.strip():
            warnings.append(f"Custom model '{display_name}' needs an API key; skipped")
            continue
        base_url = entry.get("base_url") or ""
        try:
            validate_user_base_url(base_url)
        except UnsafeUserUrlError:
            warnings.append(f"Custom model '{display_name}' has an unsafe base URL; skipped")
            continue
        created = repo.create(
            user,
            entry.get("upstream_model_id") or "",
            display_name,
            base_url,
            api_key,
            capabilities=entry.get("capabilities") or {},
            created_by=created_by if team else None,
        )
        created_any = True
        if not created.get("api_key_encrypted"):
            warnings.append(f"Custom model '{display_name}' key encryption failed; skipped")
            continue
        if team:
            # Lazy: the models routes import much of the API. A team's model added here is audited like one
            # added on the Custom models page.
            from docsgpt.api.user.models.routes import _audit_team_model

            _audit_team_model(
                conn, created_by, "team.model_added", created, display_name=created["display_name"],
                upstream_model_id=created["upstream_model_id"], copied=False,
            )
        # A later entry for the same model reuses this one.
        customs.append(created)
        if not default_only:
            models.append(str(created["id"]))
        name_to_id[key] = str(created["id"])

    if spec.get("agent_type") == "workflow":
        # The run default and step selections share the same strict resolver.
        # A default never restricts which other models a step can select.
        return _ResolvedModels(None, None, name_to_id, created_any)

    default_id = ""
    raw_default = model_spec.get("default") or ""
    if raw_default:
        if raw_default in name_to_id:
            default_id = name_to_id[raw_default]
        elif validate_model_id(raw_default, user):
            default_id = raw_default
        else:
            # Custom-model default carried as its display_name — resolve against
            # the user's own models even if it wasn't in `available`.
            owned = next(
                (c for c in customs if (c.get("display_name") or "") == raw_default), None
            )
            if owned:
                default_id = str(owned["id"])
            else:
                warnings.append(f"Default model '{raw_default}' not resolved")
    if default_id and _unowned_models(conn, user, [default_id]):
        warnings.append(f"Default model '{raw_default}' is a custom model of another workspace; left off")
        default_id = ""
    return _ResolvedModels(models or None, default_id or None, name_to_id, created_any)


def _limit(spec: dict, key: str):
    return (spec.get("limits") or {}).get(key)


# Sentinel: the file omitted ``spec.workflow`` entirely, so the agent's
# existing workflow link is left untouched (vs. explicit null = clear).
_WORKFLOW_UNCHANGED = object()


def _rewrite_node_refs(
    conn,
    user: str,
    cfg: dict,
    tool_ids_by_key: dict,
    source_ids_by_name: dict,
    warnings: list,
    folder_ids_by_name: Optional[dict] = None,
    prompt_ids_by_key: Optional[dict] = None,
) -> None:
    """Resolve an agent node's portable references back to the importer's ids.

    Export writes ``tool-N`` keys / source names / ``folder-N`` keys (an
    older file names its folders) / model display names / ``prompt-N`` keys
    (a preset by its name), and a hand-edited file may also carry raw ids —
    those are accepted only when they are a builtin synthetic id or
    ownership-check against ``user``, the workspace's owner (IDOR guard).
    Anything unresolvable is dropped with a warning so the graph imports
    degraded rather than pointing at foreign resources (a step without its
    prompt runs its own text). Model choices are checked separately by
    ``resolve_workflow_models`` against the live graph.
    """
    tools_repo = UserToolsRepository(conn)
    sources_repo = SourcesRepository(conn)

    resolved_tools = []
    for ref in _node_values(cfg.get("tools")):
        ref = str(ref)
        if ref in tool_ids_by_key:
            tid = tool_ids_by_key[ref]
            if tid:
                resolved_tools.append(tid)
            else:
                warnings.append(f"Workflow node tool '{ref}' not resolved; removed")
        elif is_synthesized_tool_id(ref):
            resolved_tools.append(ref)
        elif looks_like_uuid(ref) and tools_repo.get_any(ref, user):
            resolved_tools.append(ref)
        else:
            warnings.append(f"Workflow node tool '{ref}' not resolved; removed")
    cfg["tools"] = resolved_tools

    resolved_sources = []
    for ref in _node_values(cfg.get("sources")):
        ref = str(ref)
        if ref in source_ids_by_name:
            sid = source_ids_by_name[ref]
            if sid:
                resolved_sources.append(sid)
            else:
                warnings.append(f"Workflow node source '{ref}' not resolved; removed")
        elif looks_like_uuid(ref) and sources_repo.get_any(ref, user):
            resolved_sources.append(ref)
        else:
            warnings.append(f"Workflow node source '{ref}' not resolved; removed")
    # An explicit mapping may intentionally pick the same source twice.
    cfg["sources"] = list(dict.fromkeys(resolved_sources))

    if "folders" in cfg:
        from docsgpt.api.user.folder_knowledge import owned_source_folders

        folder_ids_by_name = folder_ids_by_name or {}
        resolved_folders = []
        for ref in _node_values(cfg.get("folders")):
            ref = str(ref)
            if ref in folder_ids_by_name:
                fid = folder_ids_by_name[ref]
            else:
                # A raw id must be one of the importer's own folders (only a folder's owner attaches it).
                owned = owned_source_folders(conn, [ref], user)
                fid = owned[0] if owned else None
            if fid:
                resolved_folders.append(fid)
            else:
                warnings.append(f"Workflow node folder '{ref}' not resolved; removed")
        cfg["folders"] = list(dict.fromkeys(resolved_folders))

    raw_prompt = cfg.get("prompt_id")
    if raw_prompt:
        raw_prompt = str(raw_prompt)
        prompt_ids_by_key = prompt_ids_by_key or {}
        if raw_prompt in prompt_ids_by_key:
            cfg["prompt_id"] = prompt_ids_by_key[raw_prompt]
        elif raw_prompt in ("default", *STORED_PROMPT_PRESETS):
            cfg["prompt_id"] = raw_prompt
        elif looks_like_uuid(raw_prompt) and PromptsRepository(conn).get(raw_prompt, user):
            cfg["prompt_id"] = raw_prompt
        else:
            warnings.append(f"Workflow node prompt '{raw_prompt}' not resolved; removed")
            cfg["prompt_id"] = None


def _import_nodes(
    conn: Connection,
    user: str,
    spec: dict,
    live: ImportTarget,
    tool_ids_by_key: dict,
    source_ids_by_name: dict,
    folder_ids_by_name: dict,
    prompt_ids_by_key: dict,
    warnings: list,
    *,
    personal: bool,
) -> list[dict]:
    """Resolve the exact graph shape used by both the loss review and the graph write.

    Omitted graphs and explicit null on published targets keep the existing graph.
    A hand-edited file can never set Ask a Person recipients by id.
    """
    if spec.get("agent_type") != "workflow":
        return []
    wf_spec = spec.get("workflow")
    if not isinstance(wf_spec, dict):
        return live.nodes if "workflow" not in spec or live.agent.get("status") == "published" else []
    nodes_data = []
    for node in wf_spec.get("nodes") or []:
        config = copy.deepcopy(node.get("config") or {})
        if not isinstance(config, dict):
            config = {}
        if node.get("type") == "agent":
            _rewrite_node_refs(
                conn,
                user,
                _effective_node_config(config),
                tool_ids_by_key,
                source_ids_by_name,
                warnings,
                folder_ids_by_name,
                prompt_ids_by_key,
            )
            _strip_shadowed_ref_keys(config)
        elif node.get("type") == "ask_person":
            forget_ask_people(_effective_node_config(config).get("ask"), personal=personal)
            if isinstance(config.get("config"), dict):
                config.pop("ask", None)
        position = node.get("position")
        nodes_data.append(
            {
                "id": str(node.get("id")),
                "type": str(node.get("type")),
                "title": node.get("title") or "",
                "description": node.get("description") or "",
                "position": position if isinstance(position, dict) else {"x": 0, "y": 0},
                "data": config,
            }
        )
    return nodes_data


def _apply_workflow(
    conn: Connection, user: str, spec: dict, live: ImportTarget, nodes_data: list[dict], created_by: str,
) -> object:
    """Write the imported graph for ``user`` (the workspace's owner); returns the workflow id, None, or the sentinel.

    The graph goes through the same validation gate as an agent save with an
    inline graph, so a hand-edited YAML can't install a graph the write path
    would have rejected: the shape and the retry defaults always, and the full
    ``validate_workflow_structure`` when the graph will run outside a builder.
    A new agent lands as a draft and an update keeps the target's status, so
    that is when the matched agent, or another agent on its workflow, already
    runs outside its builder (``runs_outside_builder``). When the matched
    agent already owns a workflow the graph lands as a new version of it,
    read holding its row lock (mirroring ``PUT /api/workflows/<id>``);
    otherwise a new workflow is created, naming ``created_by``. A node that
    would still name an item from outside the workspace refuses the whole
    import (:class:`ImportWorkspaceMismatch`) before anything is written.
    """
    if "workflow" not in spec:
        return _WORKFLOW_UNCHANGED
    wf_spec = spec.get("workflow")
    if not isinstance(wf_spec, dict):
        return None
    from docsgpt.api.user.workflows.routes import (
        _node_folder_refs,
        _node_refs,
        _write_graph,
        get_workflow_graph_version,
        normalize_agent_node_json_schemas,
        retry_config_error,
        validate_workflow_structure,
        workflow_graph_shape_errors,
    )

    edges_data = [
        {
            "id": str(edge.get("id")),
            "source": edge.get("source"),
            "target": edge.get("target"),
            "sourceHandle": edge.get("sourceHandle"),
            "targetHandle": edge.get("targetHandle"),
        }
        for edge in wf_spec.get("edges") or []
    ]

    wf_repo = WorkflowsRepository(conn)
    existing = live.workflow
    runs = _workflow_will_run(conn, live.agent, existing)

    errors = workflow_graph_shape_errors(nodes_data, edges_data)
    if not errors and runs:
        errors = validate_workflow_structure(nodes_data, edges_data, user_id=user)
    retry_defaults = wf_spec.get("retry_defaults")
    retry_error = retry_config_error(retry_defaults)
    if retry_error:
        errors.append(f"Workflow retry defaults {retry_error}")
    if errors:
        raise AgentImportError("Workflow validation failed: " + "; ".join(errors[:5]))
    nodes_data = normalize_agent_node_json_schemas(nodes_data)
    _refuse_outside(
        conn, user, created_by or user,
        _node_refs(nodes_data) + [("folder", f) for f in _node_folder_refs(nodes_data)],
    )

    name = wf_spec.get("name") or spec.get("name") or "Imported workflow"
    description = wf_spec.get("description") or ""

    if existing is not None:
        from docsgpt.api.user.resource_access import prune_sponsors
        from docsgpt.api.user.workflows.routes import _node_refs

        pg_workflow_id = str(existing["id"])
        next_version = get_workflow_graph_version(existing) + 1
        _write_graph(conn, pg_workflow_id, next_version, nodes_data, edges_data)
        workflow_fields = {
            "name": name,
            "description": description,
            "current_graph_version": next_version,
            "retry_defaults": retry_defaults,
        }
        # Sponsors of node resources the file dropped go too, so a stale
        # record can't vouch for the resource if someone adds it back.
        sponsors = existing.get("resource_sponsors") or {}
        pruned = prune_sponsors(sponsors, _node_refs(nodes_data))
        if pruned != sponsors:
            workflow_fields["resource_sponsors"] = pruned
        wf_repo.update(pg_workflow_id, user, workflow_fields)
        WorkflowNodesRepository(conn).delete_other_versions(pg_workflow_id, next_version)
        WorkflowEdgesRepository(conn).delete_other_versions(pg_workflow_id, next_version)
        return pg_workflow_id

    created = wf_repo.create(
        user, name, description=description, retry_defaults=retry_defaults, created_by=created_by
    )
    _write_graph(conn, str(created["id"]), 1, nodes_data, edges_data)
    return str(created["id"])


def _items_before_import(conn: Connection, live: ImportTarget) -> Optional[tuple[dict, dict, set]]:
    """The locked agent's outside items and tools on a team account, before replacing its graph."""
    if not live.agent:
        return None
    from docsgpt.api.user.agents.graph_checks import agent_team_connection_tools, agent_team_refs

    refs = agent_team_refs(conn, live.agent, live.nodes)
    tools = agent_team_connection_tools(conn, live.agent, live.nodes)
    return live.agent, refs, {t["id"] for t in tools}


def _refuse_import_over(conn, before: Optional[tuple[dict, dict, set]], fields: dict, actor: str) -> None:
    """Raise :class:`ImportRefused` when an import over an agent adds what its save would refuse.

    The agent save's two rules for an agent that reaches outside its team: no tool on the team's account is
    added to one with a key, public link, webhook or a share with another team, and no team's item is added to
    one shared with a team or person who can't reach it. Items already on the agent stay.

    Args:
        conn: Open database connection, holding ``lock_owner_items`` (see :func:`apply_import`).
        before: From :func:`_items_before_import`; None for a new agent, which reaches no one yet.
        fields: The columns the import writes; the graph it wrote is read from the agent's workflow.
        actor: The person importing.

    Raises:
        ImportRefused: With the save's 409 body.
    """
    if before is None:
        return
    from docsgpt.api.user.agents.graph_checks import (
        WorkflowReads,
        added_team_refs,
        agent_team_connection_tools,
        agent_team_refs,
        team_connection_added_refusal,
        team_items_shared_outside_refusal,
    )

    agent, had_refs, had_tools = before
    after = {**agent, **fields}
    # Read once the graph is written, so not shared with the reads made before it.
    reads = WorkflowReads(conn)
    added = added_team_refs(had_refs, agent_team_refs(conn, after, reads=reads))
    refusal = team_items_shared_outside_refusal(conn, [agent], added, actor)
    if refusal is None:
        added_tools = [t for t in agent_team_connection_tools(conn, after, reads=reads) if t["id"] not in had_tools]
        refusal = team_connection_added_refusal(conn, [agent], added_tools)
    if refusal is not None:
        body, status = refusal
        logger.info("Agent import refused: %s (user=%s, agent=%s)", body.get("error"), actor, agent.get("id"))
        raise ImportRefused(body, status)


def _prune_agent_sponsors(agents_repo: AgentsRepository, agent_id: str, user: str) -> None:
    """Drop sponsor records of resources the imported agent no longer references.

    Args:
        agents_repo: Repository on the import's connection.
        agent_id: The updated agent.
        user: Its owner.
    """
    from docsgpt.api.user.resource_access import agent_refs, prune_sponsors

    row = agents_repo.get(agent_id, user)
    if not row:
        return
    sponsors = row.get("resource_sponsors") or {}
    pruned = prune_sponsors(sponsors, agent_refs(row))
    if pruned != sponsors:
        agents_repo.update(agent_id, user, {"resource_sponsors": pruned})


def _reference_fields(
    live: ImportTarget, spec: dict, prompt_id: Optional[str], source_ids: list[str],
    folder_ids: list[str], tool_ids: list[str], models: _ResolvedModels,
) -> dict:
    """The proposed agent dependencies, shared between plan and apply.

    Workflow model selections are resolved against the live graph separately. Keep a classic primary source only if
    the resolved list still contains it, so explicitly clearing all sources also clears the primary.
    """
    kind = spec.get("agent_type") or "classic"
    workflow = kind == "workflow"
    primary = str(live.agent.get("source_id") or "")
    return {
        "agent_type": kind,
        "prompt_id": None if workflow else prompt_id,
        "tools": [] if workflow else tool_ids,
        "models": models.allowed,
        "default_model_id": models.default_id,
        "source_id": primary if not workflow and primary in source_ids else None,
        "extra_source_ids": [] if workflow else source_ids,
        "knowledge_folder_ids": [] if workflow else folder_ids,
    }


def apply_import(
    conn: Connection, user: str, doc: dict, resolution: Optional[dict] = None, *,
    workspace: Optional[Workspace] = None, document: Optional[str] = None,
) -> dict:
    """Create or update an agent from a parsed YAML doc, in ``workspace``.

    A newly created agent lands as a draft. An update to an existing agent
    (matched by id or slug) preserves that agent's current status, so
    re-importing over a published agent keeps it live — its API key and any
    active users are unaffected — rather than silently reverting it to draft.

    Removing a dependency or updating a different agent matched only by slug
    requires an explicit confirmation of the reviewed changes. A savepoint
    rolls back child resources too, even for a caller that catches the refusal.

    Everything resolves and lands in the workspace: in a team the agent and
    any prompt, tool or workflow made for it are owned by the team's
    principal with ``user`` as creator. New matches stay in that workspace.
    Existing shared items are checked again by agent and step. The caller has already
    checked the importer may create there (Editor in a team). A new agent is
    a draft with no key, so an import never publishes a team's agent.

    Args:
        conn: Open database connection.
        user: The person importing.
        doc: The parsed document.
        resolution: The client's picks and optional review confirmation.
        workspace: Where the import lands; Personal when None.
        document: The original YAML text submitted to the HTTP route.

    Returns:
        dict: ``agent_id``, ``action``, ``status``, ``agent_type``, ``slug``,
        ``warnings``, ``approvers_omitted``, ``workspace`` and the internal ``models_created`` flag.

    Raises:
        AgentImportError: The document fails a write-path check.
        ImportWorkspaceMismatch: It would bind an item from another workspace.
        ImportRefused: A change needs confirmation, the review is stale or the save would refuse an addition.
    """
    ws = workspace or _personal_workspace(user)
    picks = resolution if isinstance(resolution, dict) else {}
    with conn.begin_nested():
        lock_owner_items(conn, ws.owner_id)
        result = _apply_locked(conn, user, doc, picks, ws, document or agent_to_yaml(doc))
        result["approvers_omitted"] = _approvers_omitted(doc["spec"])
        return result


def _apply_locked(
    conn: Connection, user: str, doc: dict, resolution: dict, ws: Workspace, document: str,
) -> dict:
    """Resolve the target and compare its actual changes under the destination owner's lock."""
    owner, created_by = ws.owner_for_create(user)
    spec = doc["spec"]
    _check_file_counts(spec)
    metadata = doc.get("metadata") or {}
    warnings: list[str] = []

    target = _resolve_target(conn, owner, metadata)
    if has_request_context() and (reason := _restricted_token_denial(conn, user, doc, owner, target=target)):
        raise ImportRefused({"success": False, "error": "resource_not_allowed", "message": reason}, 403)
    live = ImportTarget.read(conn, owner, target, metadata, lock=True)
    before = _items_before_import(conn, live)

    spec = _with_source_keys(spec, warnings)
    retained = live.retained(conn, user, spec)
    prompt_id = retained.get(("prompt", "")) or _apply_prompt(conn, owner, spec, created_by, target.get("agent_id"))
    source_ids, source_ids_by_name = _apply_sources(conn, owner, spec, resolution, warnings, retained=retained)
    folder_ids, folder_ids_by_name = _apply_folders(conn, owner, spec, resolution, warnings)
    tool_ids, tool_ids_by_key = _apply_tools(conn, owner, spec, resolution, warnings, created_by, retained=retained)
    models = _apply_models(
        conn, owner, spec, resolution, warnings, live=live,
        created_by=created_by, add_refusal=_model_add_refusal(ws.is_team, ws.role),
    )
    # Check new matches and retained shares against the same workspace boundary as a save.
    _refuse_outside(
        conn, owner, user,
        [("source", sid) for sid in source_ids]
        + ([("prompt", prompt_id)] if prompt_id else [])
        + [("tool", tid) for tid in tool_ids]
        + [("folder", fid) for fid in folder_ids],
    )

    is_workflow = (spec.get("agent_type") or "classic") == "workflow"

    agents_repo = AgentsRepository(conn)
    is_update = bool(target.get("action") == "update" and target.get("agent_id"))
    exclude_id = str(target["agent_id"]) if is_update else None
    # Slug is recomputed from the file, not preserved from the matched row:
    # a round-tripped export carries metadata.slug so it stays stable, but an
    # update-by-id whose file omits the slug and renames the agent rewrites the
    # slug to follow the new name (excluding the row's own slug from collision
    # checks). Intended — the slug tracks the file.
    slug = _unique_slug(agents_repo, owner, metadata.get("slug") or spec.get("name"), exclude_id=exclude_id)

    try:
        chunks_value = int(spec["chunks"]) if spec.get("chunks") is not None else 6
    except (TypeError, ValueError):
        chunks_value = 6

    # YAML-authoritative fields — written even when the resolved value is None,
    # so a re-import can CLEAR models / json_schema / prompt-to-default. On
    # create, AgentsRepository.create() skips None kwargs, so Nones become
    # column defaults.
    authoritative: dict[str, Any] = {
        "description": spec.get("description") or "",
        "starters": normalize_starters(spec.get("starters")),
        **_reference_fields(live, spec, prompt_id, source_ids, folder_ids, tool_ids, models),
        "chunks": chunks_value,
        "json_schema": spec.get("json_schema"),
        "limited_token_mode": bool(_limit(spec, "limited_token_mode")),
        "limited_request_mode": bool(_limit(spec, "limited_request_mode")),
        "allow_system_prompt_override": bool(spec.get("allow_system_prompt_override")),
        "config": _with_usable_search_model(
            conn, owner, _import_config(spec, live.agent.get("config"), warnings, personal=not ws.is_team), warnings,
        ),
        "slug": slug,
    }
    orphaned_workflow_id: Optional[str] = None
    nodes = []
    if is_workflow:
        prior_workflow_id = live.agent.get("workflow_id")
        published = (target.get("status") or "") == "published"
        prompt_ids = (
            _apply_node_prompts(conn, owner, spec, created_by, retained=retained)
            if isinstance(spec.get("workflow"), dict) else {}
        )
        nodes = _import_nodes(
            conn, owner, spec, live, tool_ids_by_key, source_ids_by_name,
            folder_ids_by_name, prompt_ids, warnings, personal=not ws.is_team,
        )
        authoritative["default_model_id"], _ = resolve_workflow_models(
            conn, owner, live, spec, nodes, models.by_key, resolution,
        )
        workflow_result = _apply_workflow(conn, owner, spec, live, nodes, created_by)
        # A published workflow agent with no graph can't run — the create and
        # update routes both reject that state, so import must not install it
        # through the back door (e.g. a file that flips ``agent_type`` to
        # workflow over a published classic agent).
        if workflow_result is _WORKFLOW_UNCHANGED:
            if published and not prior_workflow_id:
                raise AgentImportError(
                    "A published workflow agent needs a workflow; this file has none"
                )
        elif workflow_result is None and published:
            if not prior_workflow_id:
                raise AgentImportError(
                    "A published workflow agent needs a workflow; this file has none"
                )
            warnings.append(
                "File has no workflow; the published agent kept its existing one"
            )
        else:
            authoritative["workflow_id"] = workflow_result
            if workflow_result is None and prior_workflow_id:
                # Explicit ``workflow: null`` on a draft: remember the old
                # link so the row can be reaped after the update — there is
                # no workflow-list API independent of agents, so an
                # unlinked workflow would be unreachable forever.
                orphaned_workflow_id = str(prior_workflow_id)

    deletes_workflow = bool(orphaned_workflow_id and agents_repo.count_by_workflow(orphaned_workflow_id, owner) == 1)
    review = live.review(user, owner, document, metadata, authoritative, nodes, deletes_workflow=deletes_workflow)
    require_confirmation(review, resolution)

    # Optional fields — applied only when present so a partial file doesn't wipe them.
    optional = {
        "retriever": spec.get("retriever") or ("classic" if not source_ids else None),
        "token_limit": _limit(spec, "token_limit"),
        "request_limit": _limit(spec, "request_limit"),
    }
    optional = {k: v for k, v in optional.items() if v is not None}

    if is_update:
        # Status is intentionally omitted so an update never changes it:
        # re-importing over a published agent keeps it live (its API key and
        # any active users are unaffected) instead of reverting it to draft.
        # Only a brand-new agent (the create path below) starts as a draft.
        fields = {**authoritative, **optional, "name": spec.get("name")}
        _refuse_import_over(conn, before, fields, user)
        if agents_repo.update(str(target["agent_id"]), owner, fields):
            _prune_agent_sponsors(agents_repo, str(target["agent_id"]), owner)
            if orphaned_workflow_id and not agents_repo.count_by_workflow(
                orphaned_workflow_id, owner
            ):
                if not deletes_workflow:
                    # Another agent has just let go of the graph. Unlink consent is not delete consent.
                    raise stale_review()
                # Nothing references it anymore; delete (cascades nodes/edges
                # and reaps run artifacts) rather than stranding the row.
                WorkflowsRepository(conn).delete(orphaned_workflow_id, owner)
                # Destructive and irreversible — the graph, its run history and
                # its artifacts (rows and stored bytes) all go. Say so.
                warnings.append(
                    "File has no workflow; the agent's workflow was deleted "
                    "along with its run history and artifacts"
                )
            return {
                "agent_id": str(target["agent_id"]),
                "action": "updated",
                "models_created": models.created,
                "status": target.get("status") or "draft",
                "agent_type": authoritative["agent_type"],
                "slug": slug,
                "warnings": warnings,
                "workspace": ws.payload(),
            }
        raise stale_review()

    # A new agent starts from the admin's default guardrails, under the file's
    # own. Of a file config that failed validation, only the settings that
    # validate count.
    file_config = spec.get("config")
    if not _config_valid(file_config):
        file_config = authoritative["config"]
    created_config = _with_usable_search_model(
        conn, owner,
        _import_config({"config": agent_defaults.seed(conn, file_config)}, None, [], personal=not ws.is_team), [],
    )
    # A team's agent names who added it: the trigger fills that in for a person only.
    row = agents_repo.create(
        owner, spec.get("name"), "draft",
        **{**authoritative, **optional, "config": created_config, "created_by": created_by},
    )
    return {
        "agent_id": str(row["id"]),
        "action": "created",
        "models_created": models.created,
        "status": "draft",
        "agent_type": authoritative["agent_type"],
        "slug": slug,
        "warnings": warnings,
        "workspace": ws.payload(),
    }


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------

agents_portability_ns = Namespace(
    "agents", description="Agent import/export operations", path="/api"
)


def _read_import_payload(req) -> tuple[str, dict]:
    """Pull (yaml_text, resolution) from a JSON body or uploaded file.

    Enforces a body-size cap before reading so a giant document can't be
    buffered into memory. The body's bound (``AGENT_IMPORT_MAX_REQUEST_BYTES``)
    is apart from the document's (``AGENT_IMPORT_MAX_BYTES``, checked here on an
    uploaded or raw document and by :func:`parse_agent_yaml` on a JSON one): a
    JSON body escapes the YAML and carries the resolution, so it is larger than
    the document it holds. The body's bound is never below the document's.

    Args:
        req: The Flask request.

    Returns:
        The YAML text and the resolution (empty unless the body is JSON).

    Raises:
        AgentImportError: The body or the document is over its bound; the message names it.
    """
    document_bound = settings.AGENT_IMPORT_MAX_BYTES
    body_bound = max(settings.AGENT_IMPORT_MAX_REQUEST_BYTES, document_bound)
    if req.content_length and req.content_length > body_bound:
        raise AgentImportError(
            f"The import request is larger than {_size_label(body_bound)}, the most an import accepts"
        )
    content_type = req.content_type or ""
    if "application/json" in content_type:
        data = req.get_json(silent=True) or {}
        resolution = data.get("resolution")
        return (
            data.get("yaml") or data.get("content") or "",
            resolution if isinstance(resolution, dict) else {},
        )
    # Only a multipart body may hold a ``file`` field. Looking for one in any
    # other body makes Werkzeug parse it as a form and use up the stream, so
    # ``curl --data-binary @agent.yaml`` (sent as form-urlencoded) read empty.
    if content_type.startswith("multipart/form-data") and "file" in req.files:
        raw = req.files["file"].read(document_bound + 1)
        if len(raw) > document_bound:
            raise _document_too_large()
        return raw.decode("utf-8", "replace"), {}
    # Raw body: read from the stream with a hard cap so a chunked request
    # (no Content-Length) can't be buffered unbounded into memory.
    raw = req.stream.read(document_bound + 1)
    if len(raw) > document_bound:
        raise _document_too_large()
    return raw.decode("utf-8", "replace"), {}


def _restricted_token_denial(
    conn: Connection, user: str, doc: dict, owner: Optional[str] = None, *, target: Optional[dict] = None,
) -> Optional[str]:
    """Why a resource-restricted personal access token may not import ``doc``, if it may not.

    An import resolves sources, prompts and tools by name and may create them,
    so a token restricted on any of those families cannot be held to its
    allowlist here. A token restricted to specific agents may update exactly
    those; it can never create one. ``owner`` is the workspace's owner, whose
    agent the file would update (``user`` when None).
    """
    for family in ("sources", "prompts", "tools", "workflows"):
        if allowed_ids(request, family) is not None:
            return f"A token restricted to specific {family} cannot import agents"
    allowed_agents = allowed_ids(request, "agents")
    if allowed_agents is None:
        return None
    target = target or _resolve_target(conn, owner or user, doc.get("metadata") or {})
    if target["action"] != "update" or target["agent_id"] not in allowed_agents:
        return "This token is restricted to specific agents and may only update those"
    return None


def _export_access_refusal(denied: ExportAccessDenied) -> Response:
    """The 403 for an export the caller may not make.

    Args:
        denied: What blocks it. ``items`` is empty when the agent itself does.

    Returns:
        A Flask response with what to do and each blocking item's ``type``, ``id``, ``name`` and ``reason``.
    """
    return make_response(jsonify({
        "success": False, "error": denied.code, "message": denied.message, "items": denied.items,
    }), 403)


def _export_refusal(conn, agent_id: str, user: str, denied: AccessDenied):
    """The response for an export :func:`require` refused.

    A team member whose role exports under an open policy is refused only
    because the team is locked (an export takes the agent outside the
    team), and is told so with ``team_locked``.

    Args:
        conn: Open connection.
        agent_id: The agent asked for.
        user: The caller.
        denied: What :func:`require` raised.

    Returns:
        A Flask response with ``denied``'s status.
    """
    if denied.status == 403:
        ra = resolve(conn, "agent", agent_id, user)
        if (
            ra is not None
            and ra.team_role is not None
            and role_at_least(ra.team_role, workspace_minimum("agent", "export", policy=POLICY_EDITORS) or "owner")
            and team_policy(conn, ra.team_id) == POLICY_LOCKED
        ):
            return make_response(
                jsonify({
                    "success": False,
                    "error": CODE_TEAM_LOCKED,
                    "message": "This team is locked: its agents can't be exported.",
                }),
                403,
            )
        return _export_access_refusal(ExportAccessDenied())
    return make_response(jsonify({"success": False, "message": denied.message}), denied.status)


@agents_portability_ns.route("/export_agent")
class ExportAgent(Resource):
    @api.doc(
        params={"id": "Agent ID"},
        description="Export an agent as YAML. Requires Editor access to the agent and every item it uses.",
    )
    def get(self) -> Response:
        """Return one YAML file, or a refusal naming the items the caller may not export."""
        if not (decoded_token := request.decoded_token):
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        agent_id = request.args.get("id")
        if not agent_id:
            return make_response(jsonify({"success": False, "message": "id is required"}), 400)
        with db_session() as conn:
            repo = AgentsRepository(conn)
            try:
                ra = require(conn, "agent", agent_id, user, "export")
            except AccessDenied as denied:
                return _export_refusal(conn, agent_id, user, denied)
            agent = repo.get_by_id(ra.resource_id)
            if not agent:
                return make_response(
                    jsonify({"success": False, "message": "Agent not found"}), 404
                )
            try:
                export = serialize_agent(conn, agent, ra.owner_id, exporter=user)
                export["metadata"]["slug"] = ensure_agent_slug(conn, agent, ra.owner_id)
                body = agent_to_yaml(export)
                # Import measures the file in bytes; refuse here a file it would refuse.
                check_export_size(body)
            except ExportAccessDenied as denied:
                return _export_access_refusal(denied)
            except AgentExportError as exc:
                return exc.response()
        filename = f"{export['metadata'].get('slug') or 'agent'}.agent.yaml"
        response = make_response(body, 200)
        response.headers["Content-Type"] = "application/x-yaml; charset=utf-8"
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


def _import_workspace(conn) -> Workspace:
    """The workspace an import lands in: the request's, where the caller must be an Editor or above.

    Raises:
        WorkspaceError: 404 for a team the caller isn't in, 403 for a Viewer.
    """
    workspace = current_workspace(conn)
    require_workspace_role(workspace, "editor")
    return workspace


@agents_portability_ns.route("/import_agent/plan")
class ImportAgentPlan(Resource):
    @api.doc(
        description=(
            "Dry-run an agent YAML import into the request's workspace (X-DocsGPT-Workspace) and return "
            "the resolution plan. A team needs the editor role. Knowledge-folder entries carry key, path, "
            "path_key and target_path; a team's plan marks a custom model or a personal-only tool "
            "unavailable with a reason. The review includes changes requiring confirmation and a token "
            "bound to this file, caller, workspace, target and revision. model_choices lists any unresolved "
            "workflow run default (workflow_default: true) and steps (step_id) requiring a model decision."
        )
    )
    def post(self):
        if not (decoded_token := request.decoded_token):
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            yaml_text, resolution = _read_import_payload(request)
            doc = parse_agent_yaml(yaml_text)
        except AgentImportError as exc:
            return exc.response()
        try:
            with db_readonly() as conn:
                try:
                    workspace = _import_workspace(conn)
                except WorkspaceError as err:
                    return err.response()
                plan = plan_import(conn, user, doc, resolution, workspace=workspace, document=yaml_text)
        except ImportRefused as exc:
            return make_response(jsonify(exc.body), exc.status)
        except AgentImportError as exc:
            return make_response(jsonify({"success": False, "message": str(exc)}), 400)
        except Exception:
            current_app.logger.error("Agent import plan failed", exc_info=True)
            return make_response(
                jsonify({"success": False, "message": "Could not analyze the agent file"}), 500
            )
        return make_response(jsonify({"success": True, "plan": plan}), 200)


@agents_portability_ns.route("/import_agent")
class ImportAgent(Resource):
    @api.doc(
        description=(
            "Import an agent from YAML into the request's workspace (X-DocsGPT-Workspace): create a draft, "
            "or update the workspace's agent matched by id or slug. A team needs the editor role; the "
            "agent and what the import creates are the team's. resolution.folders is keyed by a folder "
            "entry's key, its path_key, or its name when no other folder entry shares it. Resolve dependencies "
            "or send the reviewed token as resolution.confirm_removals before removing references or updating "
            "a different agent by slug. Use resolution.workflow_default for the run default and "
            "resolution.workflow_models by step id for overrides. Choose inherit or replace with model_id. "
            "Missing decisions and stale reviews return 409."
        )
    )
    def post(self):
        if not (decoded_token := request.decoded_token):
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            yaml_text, resolution = _read_import_payload(request)
            doc = parse_agent_yaml(yaml_text)
        except AgentImportError as exc:
            return exc.response()
        try:
            with db_session() as conn:
                try:
                    workspace = _import_workspace(conn)
                except WorkspaceError as err:
                    return err.response()
                result = apply_import(conn, user, doc, resolution, workspace=workspace, document=yaml_text)
        except ImportWorkspaceMismatch as exc:
            # Raised before the transaction commits, so nothing of the import stays.
            return make_response(jsonify(exc.body), 400)
        except ImportRefused as exc:
            # Also raised before the commit.
            return make_response(jsonify(exc.body), exc.status)
        except AgentImportError as exc:
            # Apply-time rejection of the user's document (e.g. the workflow
            # graph failing the API's validation gate) — a client error, with
            # the detail surfaced, matching how PUT /workflows reports it.
            return exc.response()
        except Exception:
            current_app.logger.error("Agent import failed", exc_info=True)
            return make_response(
                jsonify({"success": False, "message": "Import failed"}), 500
            )
        if result.pop("models_created"):
            # Only refresh after commit, when other requests can see the new rows.
            ModelRegistry.invalidate_user(workspace.owner_id)
        return make_response(jsonify({"success": True, **result}), 200)
