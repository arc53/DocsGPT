"""Tool management routes."""

import copy
import hashlib
import hmac
import json
import math
import uuid
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from typing import Any, Optional
from urllib.parse import urlparse

from flask import Response, current_app, jsonify, make_response, request
from flask_restx import fields, Namespace, Resource
from sqlalchemy import Connection, text

from docsgpt.agents.default_tools import (
    builtin_agent_tools_for_management,
    BUILTIN_AGENT_TOOLS,
    default_tool_name_for_id,
    default_tools_for_management,
    is_builtin_agent_tool_id,
    is_default_tool_id,
    is_synthesized_tool_id,
    WORKFLOW_ONLY_BUILTINS,
)
from docsgpt.agents.tool_executor import API_TOOL_SECRET_SECTIONS, API_TOOL_SECRETS_KEY
from docsgpt.agents.tool_pins import iter_parameters, llm_fills, merge_submitted_actions, PinChangeRefused
from docsgpt.agents.tools.spec_parser import parse_spec
from docsgpt.agents.tools.tool_manager import ToolManager
from docsgpt.api import api
from docsgpt.api.pat.rules import filter_listing, used_by_agent_allowlist
from docsgpt.api.pat.tokens import is_pat, TOKEN_PREFIX
from docsgpt.api.user.artifacts.authz import Principal, authorize_artifact
from docsgpt.api.user.folders.service import FolderError, ItemFiling, filing_folder, filing_owner
from docsgpt.api.user.resource_access import (
    _user_labels,
    AccessDenied,
    created_by_payload,
    creator_payloads,
    delete_settings,
    payload_for,
    require,
    ResourceAccess,
    settings_many,
)
from docsgpt.api.user.received_shares import received_into
from docsgpt.api.user.resource_usage import attach_used_by, deletable_ids_of
from docsgpt.api.user.team_sharing import visible_with_access
from docsgpt.api.user.tools.permission_audit import record_permission_changes
from docsgpt.api.user.tools.tool_audit import (
    changed_action_names,
    changed_config_fields,
    record_tool_event,
    record_tool_update,
    TOOL_ACTIONS_CHANGED,
    TOOL_CONFIG_CHANGED,
    TOOL_CREATED,
    TOOL_DELETED,
    TOOL_STATUS_CHANGED,
)
from docsgpt.connectors.catalog import (
    UrlParametersRequired,
    base_url,
    check_url_parameters,
    definition_for_tool,
)
from docsgpt.connectors.resolve import carry_removed_connection
from docsgpt.connectors.service import account_tool_names, ConnectorDisabled, ensure_connector_allowed
from docsgpt.connectors.permissions import action_access, owner_credential_writes
from docsgpt.connectors.postgres import InvalidPostgresConnection, connection_params
from docsgpt.core.settings import settings
from docsgpt.core.url_validation import SSRFError, validate_url
from docsgpt.security.encryption import (
    CredentialDecryptionError,
    encrypt_tool_credentials,
    load_tool_credentials,
)
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
from docsgpt.storage.db.repositories.folders import FolderItemsRepository
from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository
from docsgpt.storage.db.repositories.notes import NotesRepository
from docsgpt.storage.db.repositories.team_scope import live_grant_sql
from docsgpt.storage.db.repositories.todos import TodosRepository
from docsgpt.storage.db.repositories.user_tool_preferences import (
    UserToolPreferencesRepository,
)
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.upload_limits import (
    read_text_upload_limited,
    upload_limit_message,
    UploadTooLargeError,
)
from docsgpt.utils import check_required_fields, validate_function_name
from docsgpt.workspaces.context import (
    current_workspace,
    parse_workspace_ref,
    require_workspace_role,
    Workspace,
    WorkspaceError,
)
from docsgpt.workspaces.principal import is_principal_id

tool_config = {}
tool_manager = ToolManager(config=tool_config)


# ---------------------------------------------------------------------------
# Shape translation helpers
# ---------------------------------------------------------------------------
# The frontend speaks camelCase (``displayName`` / ``customName`` /
# ``configRequirements``). The PG ``user_tools`` table stores snake_case
# (``display_name`` / ``custom_name`` / ``config_requirements``). Keep the
# translation localized to this module so repositories stay pure.

_CAMEL_TO_SNAKE = {
    "displayName": "display_name",
    "customName": "custom_name",
    "configRequirements": "config_requirements",
}
_SNAKE_TO_CAMEL = {v: k for k, v in _CAMEL_TO_SNAKE.items()}


def _row_to_api(row: dict) -> dict:
    """Rename DB-native snake_case keys to the camelCase shape the frontend expects."""
    out = dict(row)
    for snake, camel in _SNAKE_TO_CAMEL.items():
        if snake in out:
            out[camel] = out.pop(snake)
    # ``user_id`` is exposed as ``user`` in the legacy API shape.
    if "user_id" in out:
        out["user"] = out.pop("user_id")
    return out


def _api_to_update_fields(data: dict) -> dict:
    """Rename incoming camelCase update keys to the repo's snake_case columns."""
    fields_out: dict = {}
    for key, value in data.items():
        fields_out[_CAMEL_TO_SNAKE.get(key, key)] = value
    return fields_out


def _encrypt_secret_fields(config, config_requirements, user_id):
    secret_keys = [
        key for key, spec in config_requirements.items()
        if spec.get("secret") and key in config and config[key]
    ]
    if not secret_keys:
        return config

    storage_config = config.copy()
    secret_values = {k: config[k] for k in secret_keys}
    storage_config["encrypted_credentials"] = encrypt_tool_credentials(secret_values, user_id)
    for key in secret_keys:
        storage_config.pop(key, None)
    return storage_config


def _validate_config(config, config_requirements, has_existing_secrets=False):
    errors = {}
    for key, spec in config_requirements.items():
        depends_on = spec.get("depends_on")
        if depends_on:
            if not all(config.get(dk) == dv for dk, dv in depends_on.items()):
                continue
        if spec.get("required") and not config.get(key):
            if has_existing_secrets and spec.get("secret"):
                continue
            errors[key] = f"{spec.get('label', key)} is required"
        value = config.get(key)
        if value is not None and value != "":
            if spec.get("type") == "number":
                try:
                    num = float(value)
                    if key == "timeout" and (num < 1 or num > 300):
                        errors[key] = "Timeout must be between 1 and 300"
                except (ValueError, TypeError):
                    errors[key] = f"{spec.get('label', key)} must be a number"
            if spec.get("enum") and value not in spec["enum"]:
                errors[key] = f"Invalid value for {spec.get('label', key)}"
    return errors


def _secret_keys_in_scope(config: dict, config_requirements: dict) -> list[str]:
    """Secret keys whose ``depends_on`` condition the given config meets.

    MCP declares ``api_key``, ``bearer_token`` and ``password`` as separate
    optional secrets; only the one for the chosen ``auth_type`` is in scope,
    so a save never has to retain secrets the tool does not use.

    Args:
        config: The effective non-secret config.
        config_requirements: The tool's config schema.

    Returns:
        The secret keys the config currently needs.
    """
    keys = []
    for key, spec in config_requirements.items():
        if not spec.get("secret"):
            continue
        depends_on = spec.get("depends_on")
        if depends_on and not all(config.get(dk) == dv for dk, dv in depends_on.items()):
            continue
        keys.append(key)
    return keys


def _merge_secrets_on_update(new_config, existing_config, config_requirements, user_id):
    """Merge incoming config with existing encrypted secrets and re-encrypt.

    For updates, the client may omit unchanged secret values.  This helper
    decrypts any previously stored secrets, overlays whatever the client *did*
    send, strips plain-text secrets from the stored config, and re-encrypts
    the merged result.

    A stored blob no available key opens is only a dead end when a value would
    have to be kept from it.  Re-entering every secret the tool needs replaces
    the unreadable ciphertext with a fresh v2 blob instead.

    Returns the final ``config`` dict ready for persistence.

    Raises:
        StoredCredentialsUnreadable: The stored blob cannot be opened and some
            secret it would have supplied was not sent again.
    """
    secret_keys = [
        key for key, spec in config_requirements.items()
        if spec.get("secret")
    ]

    if not secret_keys:
        return new_config

    existing_secrets = {}
    if "encrypted_credentials" in existing_config:
        try:
            existing_secrets = load_tool_credentials(
                existing_config["encrypted_credentials"], user_id
            )
        except CredentialDecryptionError as err:
            # Judge completeness against the config the save would store: the
            # stored non-secrets overlaid with the submitted ones, so a partial
            # config cannot hide a still-needed secret.
            effective = {
                k: v for k, v in existing_config.items()
                if k not in secret_keys and k != "encrypted_credentials"
            }
            effective.update(
                {k: v for k, v in new_config.items() if k not in secret_keys}
            )
            missing = [
                key for key in _secret_keys_in_scope(effective, config_requirements)
                if not _has_value(new_config.get(key))
            ]
            if missing:
                raise StoredCredentialsUnreadable(
                    _STORED_SECRETS_UNREADABLE
                ) from err

    merged_secrets = existing_secrets.copy()
    for key in secret_keys:
        if key in new_config and new_config[key]:
            merged_secrets[key] = new_config[key]

    # Start from existing non-secret values, then overlay incoming non-secrets
    storage_config = {
        k: v for k, v in existing_config.items()
        if k not in secret_keys and k != "encrypted_credentials"
    }
    storage_config.update(
        {k: v for k, v in new_config.items() if k not in secret_keys}
    )

    if merged_secrets:
        storage_config["encrypted_credentials"] = encrypt_tool_credentials(
            merged_secrets, user_id
        )
    else:
        storage_config.pop("encrypted_credentials", None)

    storage_config.pop("has_encrypted_credentials", None)
    return storage_config


# ---------------------------------------------------------------------------
# Access + secrets helpers
# ---------------------------------------------------------------------------
_CREDENTIALS_FOR_NEW_SERVER = "Enter credentials for the new server"
_STORED_SECRETS_UNREADABLE = (
    "Stored credentials could not be read. Enter them again to save this tool."
)
_FORBIDDEN_MESSAGE = "Your access to this item doesn't allow that"
_MCP_CREDENTIAL_AUTH_TYPES = {"api_key", "bearer", "basic"}
# ``name`` (the tool type) and ``actions`` are handled on their own.
_META_KEYS = ("displayName", "customName", "description")
_TYPE_IS_FIXED = "A tool's type can't be changed"
_TOKEN_TOOL_NEEDS_SESSION = "A tool that holds an access token can only be changed while signed in"
_FIXED_VALUES_OWNER_ONLY = "Only the tool's owner can change fixed values"
_MOVE_THROUGH_MCP_SAVE = (
    "This server signs in through a connection: change its address or sign-in by saving the "
    "server again (/api/mcp_server/save)"
)


class InvalidBodyValue(ValueError):
    """A text-only editor submitted an invalid replacement for a typed value."""


class CredentialsRequired(Exception):
    """A save requested a stored secret that cannot be carried forward."""


class StoredCredentialsUnreadable(Exception):
    """Stored secrets exist but no available key opens them, so a save must not overwrite them."""


def denied_response(err: AccessDenied):
    """JSON response for an :class:`AccessDenied` (403 or 404)."""
    return make_response(jsonify({"success": False, "message": err.message}), err.status)


def check_action(ra: ResourceAccess, action: str) -> None:
    """Raise a 403 :class:`AccessDenied` unless ``ra`` allows ``action``."""
    if not ra.can(action):
        raise AccessDenied(403, _FORBIDDEN_MESSAGE)


def holds_owner_rights(ra: ResourceAccess) -> bool:
    """Whether the caller decides what only a tool's owner decides: its fixed values and pinned parameters.

    On a personal tool that is its person-owner; a grantee's ``edit_credentials``
    is not enough, since the owner's account is behind those values. A team's
    tool has no person-owner: the team holds it, and the roles that may change
    its credentials (Editor and up) also set its fixed values.

    Args:
        ra: The caller's access to the tool.

    Returns:
        bool: True for the owner, or for a team role with ``edit_credentials``.
    """
    return ra.access == "owner" or (ra.is_team_item and ra.can("edit_credentials"))


# What a team workspace can't hold: a paired device runs on one person's
# machine; a connected service's tool runs on the team's own connection (set
# up from it) or on each person's own account (``/api/tools/member``).
CODE_OAUTH_PERSONAL_ONLY = "oauth_personal_only"
CODE_REMOTE_DEVICE_PERSONAL_ONLY = "remote_device_personal_only"
CODE_CONNECTOR_PERSONAL_ONLY = "connector_personal_only"
_PERSONAL_ONLY_MESSAGES = {
    CODE_OAUTH_PERSONAL_ONLY: "A server you sign in to can only be added in your Personal workspace for now",
    CODE_REMOTE_DEVICE_PERSONAL_ONLY: "A paired device can only be added in your Personal workspace",
    CODE_CONNECTOR_PERSONAL_ONLY: "A connected service can only be added in your Personal workspace for now",
}


def personal_only_response(code: str):
    """403 ``{success: false, error: code, message}`` for something a team workspace can't hold.

    Args:
        code: One of the ``CODE_*_PERSONAL_ONLY`` codes.

    Returns:
        The Flask response.
    """
    return WorkspaceError(403, code, _PERSONAL_ONLY_MESSAGES[code]).response()


def team_tool_refusal(
    tool_name: str, config: Optional[dict] = None, *, member: bool = False, team_connection: bool = False,
) -> Optional[str]:
    """Why a team workspace can't hold a tool of this kind, or None when it can.

    A paired device runs on one person's machine. A connected service's tool
    needs an account: in a team either each person's own (``member``) or a
    connection the team holds (``team_connection``); with neither (a pasted
    secret, an imported agent's tool) it can't be held. An MCP server you sign
    in to is still personal here.

    Args:
        tool_name: The tool's catalog name (``remote_device``, ``telegram``, ``mcp_tool``, ...).
        config: The tool's config; only an MCP server's ``auth_type`` is read. Without it (the
            catalog), the kind alone decides.
        member: The tool runs on each person's own account.
        team_connection: The tool runs on a connection the team holds.

    Returns:
        Optional[str]: One of the ``CODE_*_PERSONAL_ONLY`` codes, or None.
    """
    if tool_name == "remote_device":
        return CODE_REMOTE_DEVICE_PERSONAL_ONLY
    if definition_for_tool(tool_name) is not None and not (member or team_connection):
        return CODE_CONNECTOR_PERSONAL_ONLY
    if tool_name == "mcp_tool" and isinstance(config, dict) and config.get("auth_type") == "oauth":
        return CODE_OAUTH_PERSONAL_ONLY
    return None


def create_workspace(conn: Connection) -> Workspace:
    """The workspace a create goes into, checked: Personal, or a team where the caller is Editor or above.

    Args:
        conn: Open connection.

    Returns:
        Workspace: Where the new item lives; ``owner_for_create`` gives its owner and creator.

    Raises:
        WorkspaceError: 404 for a team the caller isn't in, 403 ``workspace_role_required`` for a Viewer.
    """
    workspace = current_workspace(conn)
    require_workspace_role(workspace, "editor")
    return workspace


def team_access_compat(team_role: Optional[str]) -> str:
    """The legacy ``team_access`` of a team row (today's UI knows ``viewer`` and ``editor`` only)."""
    return "viewer" if team_role in (None, "viewer") else "editor"


def check_token_tool_untouched(decoded_token: Optional[dict], tool_doc: dict, owner_id: str) -> None:
    """Refuse a personal access token changing an api_tool that holds one.

    Such a tool lets agents call this API as the account. Its owner decides
    which actions are on and where they point; an agent that could edit the
    tool through the token would switch a delete on, or point an allowed
    action at another endpoint, with nobody asked.

    Args:
        decoded_token: The caller's decoded credential.
        tool_doc: The stored ``user_tools`` row.
        owner_id: The tool's owner, whose key seals the stored secrets.

    Raises:
        AccessDenied: 403, the caller is a token and the tool holds one.
    """
    if not is_pat(decoded_token) or tool_doc.get("name") != "api_tool":
        return
    secrets, unreadable = _stored_api_tool_secrets(tool_doc.get("config") or {}, owner_id)
    if unreadable:
        raise AccessDenied(403, _TOKEN_TOOL_NEEDS_SESSION)
    for sections in secrets.values():
        for values in sections.values():
            if any(isinstance(value, str) and TOKEN_PREFIX in value for value in values.values()):
                raise AccessDenied(403, _TOKEN_TOOL_NEEDS_SESSION)


_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def url_origin(url: Any) -> str:
    """``scheme://host:port`` of ``url``, lower-cased, default port filled in.

    Saved secrets follow the origin, not just the host: the same host over
    ``http`` would send them in cleartext, and another port can be another
    service. ``''`` when the URL has no host or doesn't parse.
    """
    try:
        parts = urlparse(str(url or "").strip())
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return ""
    if not host:
        return ""
    scheme = (parts.scheme or "").lower()
    return f"{scheme}://{host}:{port or _DEFAULT_PORTS.get(scheme, '')}"


def _has_value(value: Any) -> bool:
    return value is not None and value != ""


def _secret_props(action: Any):
    """Yield ``(section, param, spec)`` for an api_tool action's secret-bearing params."""
    if not isinstance(action, dict):
        return
    for section in API_TOOL_SECRET_SECTIONS:
        block = action.get(section)
        props = block.get("properties") if isinstance(block, dict) else None
        if not isinstance(props, dict):
            continue
        for param, spec in props.items():
            if isinstance(spec, dict):
                yield section, param, spec


def _stored_api_tool_secrets(config: dict, owner_id: str) -> tuple[dict, bool]:
    """Decrypted ``{action: {section: {param: value}}}`` plus legacy plaintext values.

    Args:
        config: The stored ``user_tools.config``.
        owner_id: The tool row's ``user_id`` — the encryption key owner.

    Returns:
        ``(secrets, unreadable)``.  ``unreadable`` reports an encrypted blob no
        available key opens, so a caller that needs a stored value can refuse
        while one that replaces every value can still save.
    """
    config = config or {}
    blob = config.get(API_TOOL_SECRETS_KEY)
    unreadable = False
    try:
        secrets: dict = load_tool_credentials(blob, owner_id) if blob else {}
    except CredentialDecryptionError:
        secrets, unreadable = {}, True
    for name, action in (config.get("actions") or {}).items():
        for section, param, spec in _secret_props(action):
            value = spec.get("value")
            if _has_value(value):
                secrets.setdefault(name, {}).setdefault(section, {}).setdefault(param, value)
    return secrets, unreadable


def mask_api_tool_config(config: dict) -> dict:
    """Copy of an api_tool config with header/query values blanked and ``has_value`` set.

    Args:
        config: The stored ``user_tools.config``.

    Returns:
        A deep copy safe to return to any caller: the encrypted blob is dropped
        and every header / query-param entry has ``value: ""`` plus ``has_value``.
    """
    out = copy.deepcopy(config or {})
    out.pop(API_TOOL_SECRETS_KEY, None)
    for action in (out.get("actions") or {}).values():
        for _section, _param, spec in _secret_props(action):
            spec["has_value"] = _has_value(spec.get("value")) or bool(spec.get("has_value"))
            spec["value"] = ""
    return out


def _seal_api_tool_secrets(new_config: dict, existing_config: dict, owner_id: str) -> dict:
    """Move api_tool header/query values into an encrypted blob keyed by the owner.

    An incoming value replaces the stored one. An empty value keeps the stored
    one (including legacy plaintext) if ``has_value`` is set and clears it otherwise.
    Whitespace alone counts as empty for required imported credentials.
    An authorized rename may consume a stored value once under its original key
    in the same action and section. No secret follows a change of origin. If a
    stored blob cannot be opened, the caller must re-enter every value to keep.

    Args:
        new_config: The config the client sent.
        existing_config: The stored config (``{}`` on create).
        owner_id: The tool row's ``user_id`` — the encryption key owner.

    Returns:
        The config to persist.

    Raises:
        CredentialsRequired: The origin changed or a saved key is missing or reused.
        StoredCredentialsUnreadable: The stored blob cannot be opened and a
            value it would have supplied was not sent again.
    """
    existing_config = existing_config or {}
    stored, unreadable = _stored_api_tool_secrets(existing_config, owner_id)
    old_actions = existing_config.get("actions") or {}
    out = copy.deepcopy(new_config or {})
    out.pop(API_TOOL_SECRETS_KEY, None)
    sealed: dict = {}
    for name, action in (out.get("actions") or {}).items():
        old = old_actions.get(name) if isinstance(old_actions, dict) else None
        moved = isinstance(old, dict) and url_origin(old.get("url")) != url_origin(
            action.get("url") if isinstance(action, dict) else ""
        )
        prior = {} if moved else stored.get(name, {})
        retained: set[tuple[str, str]] = set()
        for section, param, spec in _secret_props(action):
            source = spec.pop("renamed_from", param)
            value = spec.get("value")
            # The editor's trim() also treats a byte order mark as whitespace.
            # Test for a blank entry without trimming any part of a real key.
            if (
                spec.get("spec_required") is True
                and isinstance(value, str)
                and not value.replace("\ufeff", "").strip()
            ):
                value = ""
            if _has_value(value):
                kept = value
            elif spec.get("has_value"):
                if not isinstance(source, str) or (section, source) in retained:
                    raise CredentialsRequired("Each saved parameter can only be renamed once")
                retained.add((section, source))
                kept = (prior.get(section) or {}).get(source)
                if not _has_value(kept):
                    if moved:
                        raise CredentialsRequired(_CREDENTIALS_FOR_NEW_SERVER)
                    if unreadable:
                        raise StoredCredentialsUnreadable(
                            _STORED_SECRETS_UNREADABLE
                        )
                    raise CredentialsRequired("Enter a value for the renamed or missing parameter")
            else:
                kept = None
            spec["value"] = ""
            spec["has_value"] = kept is not None
            if kept is not None:
                sealed.setdefault(name, {}).setdefault(section, {})[param] = kept
    if sealed:
        out[API_TOOL_SECRETS_KEY] = encrypt_tool_credentials(sealed, owner_id)
    return out


def _api_tool_config_needs_credentials(new_config: dict, existing_config: dict) -> bool:
    """Whether an api_tool config change touches endpoints or secrets.

    Descriptions, parameter schemas and on/off flags are ``edit``; a new or
    changed URL, a new action (it brings a URL), a secret value or any other
    config key is ``edit_credentials``.
    """
    new_config = new_config or {}
    existing_config = existing_config or {}
    ignore = ("actions", API_TOOL_SECRETS_KEY, "has_encrypted_credentials")
    if {k: v for k, v in new_config.items() if k not in ignore} != {
        k: v for k, v in existing_config.items() if k not in ignore
    }:
        return True
    old_actions = existing_config.get("actions") or {}
    for name, action in (new_config.get("actions") or {}).items():
        old = old_actions.get(name)
        if not isinstance(old, dict) or not isinstance(action, dict):
            return True
        if str(action.get("url") or "") != str(old.get("url") or ""):
            return True
        for _section, _param, spec in _secret_props(action):
            if "renamed_from" in spec or _has_value(spec.get("value")):
                return True
    return False


def _api_tool_param_state(section: str, spec: dict, *, stored: bool) -> tuple:
    """Who fills an api_tool parameter and which value it keeps.

    A header / query value is only ever shown masked, so a stored one (sealed,
    or legacy plaintext) reads as ``"stored"`` and any value a client sends
    is a new one.

    Args:
        section: ``headers``, ``query_params`` or ``body``.
        spec: The parameter's schema.
        stored: Whether ``spec`` comes from the stored config.

    Returns:
        ``(filled_by_llm, value marker)``; the marker is None without a value.
    """
    value = spec.get("value")
    if section in API_TOOL_SECRET_SECTIONS:
        if _has_value(value):
            marker: Any = "stored" if stored else ("new", value)
        else:
            marker = "stored" if spec.get("has_value") else None
    else:
        marker = value if _has_value(value) else None
    return llm_fills(spec), marker


def _same_fixed_value(left: Any, right: Any) -> bool:
    """Compare JSON values without treating booleans as numbers, even in nested defaults."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_fixed_value(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same_fixed_value(a, b) for a, b in zip(left, right))
    return left == right


def _api_tool_fixed_values_changed(new_config: dict, existing_config: dict) -> bool:
    """Whether an api_tool save changes a fixed value of an existing action.

    A fixed value may be a secret (an API key in a query) or where a call
    goes, so changing who fills a parameter, or its value, or clearing a
    stored one is the owner's. Flipping ``filled_by_llm`` on a stored secret
    would hand it to the model and show it in the chat. A parameter that
    carries no value can be added or removed freely; a new action brings a
    URL and is judged by :func:`_api_tool_config_needs_credentials`.

    Args:
        new_config: The config the client sent.
        existing_config: The stored config.

    Returns:
        True when any existing action's fixed values would differ.
    """
    old_actions = (existing_config or {}).get("actions") or {}
    new_actions = (new_config or {}).get("actions") or {}
    if not isinstance(old_actions, dict) or not isinstance(new_actions, dict):
        return bool(old_actions) or bool(new_actions)
    for name, action in new_actions.items():
        # A remap can swap two masked values without changing either key's marker.
        if any("renamed_from" in spec for _, _, spec in _secret_props(action)):
            return True
        old = old_actions.get(name)
        if not isinstance(old, dict) or not isinstance(action, dict):
            continue
        before = {(s, p): _api_tool_param_state(s, d, stored=True) for s, p, d in iter_parameters(old)}
        after = {(s, p): _api_tool_param_state(s, d, stored=False) for s, p, d in iter_parameters(action)}
        for key in before.keys() | after.keys():
            if key in before and key in after:
                was_model, old_value = before[key]
                now_model, new_value = after[key]
                if was_model != now_model or not _same_fixed_value(old_value, new_value):
                    return True
            elif (before.get(key) or after.get(key))[1] is not None:
                return True
    return False


def _mcp_url_parameters_refused(tool_name: Optional[str], config: Optional[dict]):
    """A 400 when an MCP tool's new URL is at a preset's server and lacks a parameter it needs, else None.

    The same check as ``/api/mcp_server/save``, so these routes can't put a
    tool back on a preset's plain URL (Supabase's without its project ref).

    Args:
        tool_name: The tool's template name.
        config: The incoming ``config``.

    Returns:
        The response to send, or None to go on.
    """
    if tool_name != "mcp_tool" or not isinstance(config, dict) or "server_url" not in config:
        return None
    try:
        check_url_parameters(str(config.get("server_url") or "").strip())
    except UrlParametersRequired as exc:
        return make_response(jsonify({"success": False, "message": str(exc)}), 400)
    return None


def _connection_server_moved(tool_doc: dict, new_config: Optional[dict]) -> bool:
    """Whether a config save re-points a connection-backed MCP tool.

    The connection holds the key for one server and one way of signing in;
    a tool moved on these routes would keep a connection that no longer
    applies (it is refused at run time) and the new key would be stored
    where nothing reads it. ``/api/mcp_server/save`` moves a server properly.

    Args:
        tool_doc: The stored ``user_tools`` row.
        new_config: The incoming ``config``.

    Returns:
        True when the base URL or ``auth_type`` would change.
    """
    if tool_doc.get("name") != "mcp_tool" or not tool_doc.get("connection_id"):
        return False
    existing = tool_doc.get("config") or {}
    new_config = new_config if isinstance(new_config, dict) else {}
    if "server_url" in new_config and base_url(str(new_config.get("server_url") or "").strip()) != base_url(
        existing.get("server_url")
    ):
        return True
    return "auth_type" in new_config and (new_config.get("auth_type") or "none") != (
        existing.get("auth_type") or "none"
    )


def _mcp_origin_changed(new_config: dict, existing_config: dict) -> bool:
    """Whether a save moves an MCP server to another scheme, host or port."""
    old_url = (existing_config or {}).get("server_url")
    return bool(old_url) and url_origin(old_url) != url_origin((new_config or {}).get("server_url"))


def keep_mcp_headers(config: dict, saved: dict) -> None:
    """Keep omitted headers when editing the same account at the exact saved endpoint.

    A header can select a particular project or workspace. Reconnect forms
    omit this field. An explicit empty mapping clears the saved headers.

    Args:
        config: The authorized edit, updated in place.
        saved: The selected account's previous tool configuration.
    """
    if (
        "headers" not in config
        and isinstance(saved.get("headers"), dict)
        and saved.get("server_url")
        and config.get("server_url") == saved["server_url"]
        and (config.get("auth_type") or "none") == (saved.get("auth_type") or "none")
    ):
        config["headers"] = saved["headers"].copy()


SHARED_OAUTH_OWNER_ONLY = "Only the owner can change or reconnect this server"


def check_oauth_mcp_owner_only(
    ra: ResourceAccess, existing_config: Optional[dict], new_config: Optional[dict]
) -> None:
    """Keep a shared OAuth MCP server's connection with its owner.

    MCP OAuth tokens are looked up by owner + server URL and a shared server
    runs as its owner, so a grantee who moved an OAuth server, switched a
    server to OAuth, or re-ran its sign-in would be using the owner's account
    somewhere the owner never chose. Until connectors own OAuth accounts, any
    connection change on a server that is (or would become) OAuth is
    owner-only. A team's tool has no person-owner (``access`` is never
    ``owner`` on it), so nobody changes an OAuth server there: a team can't
    hold one in v1.

    Args:
        ra: The caller's access to the tool.
        existing_config: The stored ``config``.
        new_config: The incoming ``config``.

    Raises:
        AccessDenied: 403 when a non-owner touches an OAuth server's config.
    """
    if ra.access == "owner":
        return
    configs = [c if isinstance(c, dict) else {} for c in (existing_config, new_config)]
    auth_types = {c.get("auth_type") for c in configs}
    if "oauth" in auth_types:
        raise AccessDenied(403, SHARED_OAUTH_OWNER_ONLY)


def check_api_tool_fixed_values(
    ra: ResourceAccess, new_config: Optional[dict], existing_config: Optional[dict]
) -> None:
    """Keep an api_tool's fixed header, query and body values with its owner.

    Args:
        ra: The caller's access to the tool.
        new_config: The incoming ``config``.
        existing_config: The stored ``config``.

    Raises:
        AccessDenied: 403 when someone without owner rights (:func:`holds_owner_rights`) changes a fixed
            value (see :func:`_api_tool_fixed_values_changed`).
    """
    # Compare the same native values that both update routes will save.
    owner = holds_owner_rights(ra)
    try:
        _restore_typed_values(new_config or {}, existing_config or {})
    except InvalidBodyValue:
        if not owner:
            raise AccessDenied(403, _FIXED_VALUES_OWNER_ONLY) from None
        raise
    if not owner and _api_tool_fixed_values_changed(new_config or {}, existing_config or {}):
        raise AccessDenied(403, _FIXED_VALUES_OWNER_ONLY)


def _exact_float(text: str) -> float:
    """Accept a decimal only if serializing the parsed number preserves its value."""
    number = float(text)
    if not math.isfinite(number) or Decimal(text) != Decimal(str(number)):
        raise ValueError("Number cannot round-trip through JSON")
    return number


def _restore_typed_values(config: dict, existing: dict) -> None:
    """Keep native body values intact when an older client edits them as text.

    Decode changed text even after a prior save cleared the value.
    Leave untouched legacy strings, explicit clears and type changes alone.
    """
    types = {"array": (list,), "object": (dict,), "boolean": (bool,), "number": (int, float), "integer": (int,)}
    old_actions = existing.get("actions") or {}
    actions = config.get("actions")
    if not isinstance(actions, dict):
        return
    for name, action in actions.items():
        old = old_actions.get(name) if isinstance(old_actions, dict) else None
        if not isinstance(action, dict) or not isinstance(old, dict):
            continue
        prior = {key: field for section, key, field in iter_parameters(old) if section == "body"}
        for section, key, field in iter_parameters(action):
            value = field.get("value")
            if section != "body" or not isinstance(value, str) or not value:
                continue
            before = prior.get(key, {})
            kind = field.get("type")
            if not isinstance(kind, str) or kind not in types or before.get("type") != kind:
                continue
            if before.get("value") == value:
                continue
            try:
                parsed = json.loads(value, parse_float=_exact_float, parse_constant=_exact_float)
            except (ValueError, InvalidOperation, RecursionError) as exc:
                raise InvalidBodyValue(f"Expected a JSON {kind} for {key}") from exc
            if type(parsed) not in types[kind]:
                raise InvalidBodyValue(f"Expected a JSON {kind} for {key}")
            field["value"] = parsed


def _prepare_tool_config(tool_doc: dict, new_config: dict, config_requirements: dict) -> dict:
    """Merge an incoming config with the stored one, as the owner.

    Handles the three secret stores: ``config_requirements`` secrets
    (``encrypted_credentials``), api_tool header/query values, and the MCP
    origin-change rule (a new scheme, host or port drops stored credentials).
    A removed connection's note is carried over from the stored config; the
    client's copy is ignored.

    Raises:
        CredentialsRequired: the MCP origin changed and no new secret arrived.
    """
    owner_id = tool_doc["user_id"]
    existing_config = tool_doc.get("config") or {}
    # The note that its connection was removed is the server's to keep.
    new_config = carry_removed_connection(new_config, existing_config)
    if tool_doc.get("name") == "api_tool":
        return _seal_api_tool_secrets(new_config, existing_config, owner_id)
    if tool_doc.get("name") == "mcp_tool":
        new_config = new_config.copy()
        if "transport_type" in existing_config:
            new_config.setdefault("transport_type", existing_config["transport_type"])
        keep_mcp_headers(new_config, existing_config)
    moved = tool_doc.get("name") == "mcp_tool" and _mcp_origin_changed(new_config, existing_config)
    if moved:
        existing_config = {k: v for k, v in existing_config.items() if k != "encrypted_credentials"}
    final = _merge_secrets_on_update(new_config, existing_config, config_requirements, owner_id)
    if moved and final.get("auth_type") in _MCP_CREDENTIAL_AUTH_TYPES and not final.get(
        "encrypted_credentials"
    ):
        raise CredentialsRequired(_CREDENTIALS_FOR_NEW_SERVER)
    return final


def _shared_via(conn: Connection, user_id: str, tool_ids: list) -> dict:
    """``tool_id -> team name`` through which a grant reaches ``user_id``.

    Only a grant that gives access counts: one whose owner left that team is paused.
    """
    ids = [str(t) for t in tool_ids if looks_like_uuid(str(t))]
    if not ids:
        return {}
    rows = conn.execute(
        text(
            f"""
            SELECT DISTINCT ON (g.resource_id) g.resource_id, t.name
            FROM team_resource_grants g
            JOIN team_members m ON m.team_id = g.team_id
            JOIN teams t ON t.id = g.team_id
            WHERE m.user_id = :user_id AND g.resource_type = 'tool'
              AND g.resource_id = ANY(CAST(:ids AS uuid[]))
              AND (g.target_user_id IS NULL OR g.target_user_id = :user_id)
              AND {live_grant_sql("tool")}
            ORDER BY g.resource_id, (g.access_level = 'editor') DESC, t.name
            """
        ),
        {"user_id": user_id, "ids": ids},
    ).fetchall()
    return {str(r[0]): r[1] for r in rows}


def _owner_labels(conn: Connection, owner_ids) -> dict:
    """``user_id -> label`` for the owners that have one: a person's email, a team principal's team name.

    A team's tool is named by its team, never by the principal id.
    """
    return _user_labels(conn, (str(o) for o in owner_ids if o))


def _load_owned_row(conn: Connection, ra: ResourceAccess, *, for_update: bool = False) -> Optional[dict]:
    """The tool row behind ``ra``, read as its owner; ``for_update`` row-locks it until the transaction ends."""
    return UserToolsRepository(conn).get_any(ra.resource_id, ra.owner_id, for_update=for_update)


def _locked_row(conn: Connection, tool_doc: dict, owner_id: str) -> Optional[dict]:
    """The tool as stored now, locked until the write commits: the baseline of its audit diff.

    The row read to check a save can have been changed by another save since,
    and a diff against that read would leave out (or invent) a change.
    """
    return UserToolsRepository(conn).get(str(tool_doc["id"]), owner_id, for_update=True)


def _load_for_edit(conn: Connection, ra: ResourceAccess, data: dict) -> Optional[dict]:
    """Normalize and authorize API config edits against the row held until the write.

    Avoid locking unrelated tool types during external credential validation.
    """
    tool = _load_owned_row(conn, ra)
    if tool and tool.get("name") == "api_tool" and "config" in data:
        return _locked_row(conn, tool, ra.owner_id)
    return tool


def _validate_postgres_edit(user: str, data: dict) -> None:
    """Check a replacement connection string without holding a database session during DNS.

    The tool type is fixed at creation. Read it from the stored tool, then
    check permissions again in the write transaction as for any other edit.
    """
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    config = data.get("config")
    if not isinstance(config, dict) or config.get("token") in (None, ""):
        return
    with db_readonly() as conn:
        access = require(conn, "tool", data["id"], user, "use")
        tool = _load_owned_row(conn, access)
        if not tool or tool.get("name") != "postgres":
            return
        check_action(access, "edit_credentials")
        if connection_id := tool.get("connection_id"):
            if ConnectorSessionsRepository(conn).get_for_user(str(connection_id), user) is None:
                raise AccessDenied(403, "Only the owner can change the credentials")
    connection_params(config["token"])


def transform_actions(actions_metadata: list[dict]) -> list[dict]:
    """Normalize action properties and set default flags for storage.

    Used by both the generic create_tool and MCP save routes. Invalid property
    maps become empty maps, and invalid definitions are removed before storage.

    Args:
        actions_metadata: Tool action metadata to normalize in place.

    Returns:
        Active actions with valid parameter definitions and default flags.
    """
    transformed = []
    for action in actions_metadata:
        action["active"] = True
        if "parameters" in action:
            props = action["parameters"].get("properties", {})
            if not isinstance(props, dict):
                props = {}
            props = {
                name: details for name, details in props.items()
                if isinstance(details, dict)
            }
            action["parameters"]["properties"] = props
            for param_details in props.values():
                param_details["filled_by_llm"] = True
                param_details["value"] = ""
        transformed.append(action)
    return transformed


def _stored_actions(tool_doc: dict) -> list:
    """A tool's stored actions, or its class's own for a row stored without any.

    Args:
        tool_doc: The ``user_tools`` row.

    Returns:
        The action list submitted actions are validated against.
    """
    actions = tool_doc.get("actions") or []
    if actions or tool_doc.get("name") in ("mcp_tool", "api_tool"):
        return actions
    tool_instance = tool_manager.tools.get(tool_doc.get("name"))
    if tool_instance is None:
        return actions
    return transform_actions(copy.deepcopy(tool_instance.get_actions_metadata()))


tools_ns = Namespace("tools", description="Tool management operations", path="/api")

# Tools the Connectors page adds through "Add custom connector" rather than
# the Add Tool modal.
_CUSTOM_CONNECTOR_TOOLS = {"mcp_tool": "custom_mcp", "api_tool": "custom_openapi"}


@tools_ns.route("/available_tools")
class AvailableTools(Resource):
    @api.doc(
        description=(
            "Get the tools the caller can add in the current workspace. A team workspace leaves out "
            "what a team can't hold (connected services and the paired-device tool). The response "
            "echoes ``workspace`` ({kind, team_id, role})."
        )
    )
    def get(self):
        if not request.decoded_token:
            return make_response(jsonify({"success": False}), 401)
        from docsgpt.connectors import service as connection_service

        workspace: Optional[Workspace] = None
        try:
            with db_readonly() as conn:
                workspace = current_workspace(conn)
                policies = connection_service.load_policies(conn)
        except WorkspaceError as err:
            return err.response()
        except Exception:
            # Without the admin's switches, fall back to the defaults (a
            # connector is on when its server settings are present).
            current_app.logger.warning("Could not read connector policies", exc_info=True)
            policies = {}
        # Unread membership must not widen a team's list: a named team still gets the team's.
        in_team = workspace.is_team if workspace is not None else parse_workspace_ref(request) is not None
        # The services the team holds a connection for; any other one's tool runs on each person's own.
        team_keys = _team_connector_keys(workspace) if in_team else set()
        tools_metadata = []
        for tool_name, tool_instance in tool_manager.tools.items():
            # One broken tool (a custom one without a class docstring, or one
            # whose metadata raises) is skipped and logged, so it can't empty
            # the Add Tool catalog for everyone.
            try:
                doc = (tool_instance.__doc__ or tool_name).strip()
                lines = doc.split("\n", 1)
                name = lines[0].strip()
                description = lines[1].strip() if len(lines) > 1 else ""
                config_req = tool_instance.get_config_requirements()
                actions = tool_instance.get_actions_metadata()
                definition = definition_for_tool(tool_name)
                if definition is not None:
                    if not (definition.configured and connection_service.connector_is_enabled(
                        policies, definition.key,
                    )):
                        continue
                    group, connector_key = "service", definition.key
                    # One name everywhere: the connector's, not the tool's own.
                    name = definition.name
                elif tool_name in _CUSTOM_CONNECTOR_TOOLS:
                    group, connector_key = "custom", _CUSTOM_CONNECTOR_TOOLS[tool_name]
                else:
                    group, connector_key = "built_in", None
                if in_team and team_tool_refusal(tool_name, member=group == "service") is not None:
                    continue
            except Exception as err:
                current_app.logger.error(
                    f"Skipping tool {tool_name!r} in available tools: {err}", exc_info=True
                )
                continue
            entry = {
                "name": tool_name,
                "displayName": name,
                "description": description,
                "configRequirements": config_req,
                "actions": actions,
                "group": group,
                "connector_key": connector_key,
            }
            if in_team and group == "service":
                # Without a team connection for it, only "each person signs in" is on offer.
                entry["member_only"] = connector_key not in team_keys
            tools_metadata.append(entry)
        return make_response(
            jsonify(
                {
                    "success": True,
                    "data": tools_metadata,
                    "workspace": workspace.payload() if workspace is not None else None,
                }
            ),
            200,
        )


def _team_connector_keys(workspace: Optional[Workspace]) -> set:
    """The catalog keys of the connections a team workspace holds; empty when unknown."""
    if workspace is None or not workspace.is_team:
        return set()
    from docsgpt.connectors.catalog import connector_key_for_row
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    try:
        with db_readonly() as conn:
            rows = ConnectorSessionsRepository(conn).list_for_user(workspace.owner_id)
    except Exception:
        current_app.logger.warning("Could not read the team's connections", exc_info=True)
        return set()
    return {connector_key_for_row(row) for row in rows}


def _stamp_action_access(tool: dict) -> dict:
    """Mark each of a listed tool's actions ``read`` or ``write``.

    Stored rows only carry ``access`` when their catalog or MCP server said
    so; the rest are judged by the same rule the runtime uses, so the tool
    editor can group every tool's actions the same way.

    Args:
        tool: A tool shaped for the API, changed in place.

    Returns:
        The same tool.
    """
    name = tool.get("name")
    actions = tool.get("actions")
    if isinstance(actions, list):
        for action in actions:
            if isinstance(action, dict) and action.get("access") not in ("read", "write"):
                action["access"] = action_access(name, action)
    return tool


def _redact_read_only_values(tool: dict) -> None:
    """Keep action schemas and permissions while removing stored parameter values.

    Args:
        tool: A read-only tool response. Its API config is already a masked copy,
            but ordinary actions still reference the database row.
    """
    actions = tool.get("actions")
    if isinstance(actions, list):
        actions = copy.deepcopy(actions)
        tool["actions"] = actions
    else:
        actions = []
    if tool.get("name") == "api_tool":
        actions = [*actions, *(tool["config"].get("actions") or {}).values()]
    for action in actions:
        if isinstance(action, dict):
            for _, _, param in iter_parameters(action):
                if _has_value(param.get("value")):
                    param.pop("value")


def _tool_create_key(user: str, workspace: Workspace) -> Optional[str]:
    """Scope an optional create key to the caller and destination owner."""
    key = request.headers.get("Idempotency-Key")
    if not key:
        return None
    scope = json.dumps([user, workspace.owner_id, key]).encode()
    return "create_tool:" + hashlib.sha256(scope).hexdigest()


def _created_tool(conn: Connection, key: str) -> dict:
    """Return a committed create receipt while the 24-hour deduplication window is open."""
    row = IdempotencyRepository(conn).get_task(key)
    if row and row["task_name"] == "create_tool" and row["status"] == "completed":
        return row["result_json"]
    return {}


def _tool_create_fingerprints(key: str, data: dict) -> Iterator[str]:
    """Yield the fingerprint to store, then any older ones this request can replay.

    Args:
        key: The idempotency key scoped to the caller and workspace.
        data: The submitted tool configuration, which may contain secrets.

    Yields:
        The API signs new receipts independently of credential encryption.
        Older receipts and callers without an initialized API signing key use
        the original HMAC format, readable during encryption key rotation.
    """
    body = json.dumps([key, data], sort_keys=True).encode()
    if settings.JWT_SECRET_KEY:
        message = b"docsgpt:create_tool:v2\0" + body
        yield "v2:" + hmac.new(settings.JWT_SECRET_KEY.encode(), message, "sha256").hexdigest()
    for secret in (settings.ENCRYPTION_SECRET_KEY, settings.ENCRYPTION_SECRET_KEY_PREVIOUS):
        if secret:
            yield hmac.new(secret.encode(), body, "sha256").hexdigest()


def _replay_tool_create(receipt: dict, key: str, data: dict) -> Response:
    """Replay the original ID for an identical request or reject conflicting key reuse."""
    saved = receipt.get("fingerprint", "")
    if any(hmac.compare_digest(saved, candidate) for candidate in _tool_create_fingerprints(key, data)):
        return make_response(jsonify({"id": receipt["id"]}), 200)
    return make_response(jsonify({"success": False, "error": "idempotency_conflict"}), 409)


@tools_ns.route("/get_tools")
class GetTools(Resource):
    @api.doc(
        description=(
            "Get the tools of the workspace the request names (header X-DocsGPT-Workspace, default Personal): "
            "in a team, the team's tools with the caller's team role, then those other teams share with it (origin "
            "team_shared, shared_from {team_id, name}, the receiver's actions); in Personal, the caller's own and those "
            "shared with them, never a team's. Each row carries workspace, created_by {user_id, label}, access, "
            "allowed_actions, team_role, origin and its filing in the workspace's folder tree (folder_id, "
            "folder_path [{id, name}] from the top-level folder down; built-in tools have none); the response "
            "echoes workspace {kind, team_id, role}. With a built-in create's Idempotency-Key header, "
            "created_tool_id identifies its listed tool for 24 hours, or is null if unavailable. "
            "Stored parameter values are omitted for callers without edit access."
        )
    )
    def get(self):
        try:
            decoded_token = request.decoded_token
            if not decoded_token:
                return make_response(jsonify({"success": False}), 401)
            user = decoded_token.get("sub")
            with db_readonly() as conn:
                workspace = current_workspace(conn)
                tools_repo = UserToolsRepository(conn)
                user_doc = UsersRepository(conn).get(user)
                if workspace.is_team:
                    # The team's tools by the caller's role, then those other teams share with it; nobody's
                    # personal ones.
                    rows = []
                    team_rows = tools_repo.list_for_user(workspace.owner_id)
                    received = received_into(conn, workspace, "tool")
                    received_rows = tools_repo.list_by_ids(list(received))
                    team_ids = [str(r["id"]) for r in [*team_rows, *received_rows]]
                    shared_rows, shared_ids, team_shared = [], [], {}
                    owner_labels = _owner_labels(conn, [workspace.owner_id])
                else:
                    rows = [r for r in tools_repo.list_for_user(user) if not is_principal_id(r.get("user_id"))]
                    team_rows, team_ids = [], []
                    received, received_rows = {}, []
                    owned_ids = {str(r["id"]) for r in rows}
                    # Tools shared with the caller's teams. Secrets are stripped
                    # unconditionally below — a grantee never sees the owner's
                    # credentials (they only run with the owner's creds server-side).
                    team_shared = visible_with_access(conn, user, "tool")
                    shared_ids = [tid for tid in team_shared if tid not in owned_ids]
                    # A team's tool never shows in Personal, whatever a lookup answered.
                    shared_rows = [
                        r for r in tools_repo.list_by_ids(shared_ids) if not is_principal_id(r.get("user_id"))
                    ]
                    shared_ids = [str(r["id"]) for r in shared_rows]
                    owner_labels = _owner_labels(conn, [r.get("user_id") for r in shared_rows])
                owned_ids = {str(r["id"]) for r in rows}
                # "Telegram · Alerts bot" when the owner has several bots.
                account_names = account_tool_names(conn, [*rows, *shared_rows, *team_rows, *received_rows])
                switches = settings_many(conn, "tool", [*owned_ids, *shared_ids])
                # A member's "In my chats" switch is theirs, for shared and team tools alike.
                prefs = UserToolPreferencesRepository(conn).in_chat_many(user, [*shared_ids, *team_ids])
                shared_via = _shared_via(conn, user, shared_ids)
                creators = creator_payloads(conn, user, [*rows, *shared_rows, *team_rows, *received_rows])
                # Each tool's filing in this workspace's folder tree.
                filing = ItemFiling(conn, workspace.owner_id, "tool")
            user_tools = []

            def _shape_tool(row, *, ownership="user", force_strip_secret=False):
                tool_copy = _row_to_api(row)
                # The writes an agent's API write allowlist can cover (read
                # from the stored row, before any secret is masked).
                tool_copy["owner_credential_writes"] = owner_credential_writes(row)
                config_req = tool_copy.get("configRequirements", {})
                if not config_req:
                    tool_instance = tool_manager.tools.get(tool_copy.get("name"))
                    if tool_instance:
                        config_req = tool_instance.get_config_requirements()
                        tool_copy["configRequirements"] = config_req
                has_secrets = any(
                    spec.get("secret") for spec in config_req.values()
                ) if config_req else False
                if (has_secrets or force_strip_secret) and "encrypted_credentials" in tool_copy.get(
                    "config", {}
                ):
                    tool_copy["config"]["has_encrypted_credentials"] = True
                    tool_copy["config"].pop("encrypted_credentials", None)
                if tool_copy.get("connection_id"):
                    # The secret lives on the connection; the form must not
                    # ask for it again.
                    tool_copy.setdefault("config", {})["has_encrypted_credentials"] = True
                if tool_copy.get("name") == "api_tool":
                    # Header / query-param values are secrets for everyone.
                    tool_copy["config"] = mask_api_tool_config(tool_copy.get("config") or {})
                tool_copy["ownership"] = ownership
                tool_copy["created_by"] = created_by_payload(row, creators)
                tool_copy.update(filing.fields(row["id"]))
                if str(row["id"]) in account_names:
                    tool_copy["customName"] = tool_copy["displayName"] = account_names[str(row["id"])]
                return _stamp_action_access(tool_copy)

            for row in rows:
                shaped = _shape_tool(row)
                shaped.update(payload_for("tool", "owner", switches.get(str(row["id"]))))
                shaped["in_chat"] = bool(row.get("status"))
                user_tools.append(shaped)
            for row in shared_rows:
                tid = str(row["id"])
                shaped = _shape_tool(row, ownership="team", force_strip_secret=True)
                shaped["team_access"] = team_shared.get(tid)
                shaped.update(payload_for("tool", team_shared.get(tid), switches.get(tid)))
                shaped["in_chat"] = prefs.get(tid, False)
                shaped["shared_via"] = shared_via.get(tid)
                shaped["owner_label"] = owner_labels.get(row.get("user_id"))
                user_tools.append(shaped)
            for row in team_rows:
                tid = str(row["id"])
                # Compat: today's UI reads a team row like a shared one (secrets stripped, owner named).
                shaped = _shape_tool(row, ownership="team", force_strip_secret=True)
                shaped["team_access"] = team_access_compat(workspace.role)
                shaped.update(payload_for(
                    "tool", None, None, team_id=workspace.team_id, team_role=workspace.role,
                    policy=workspace.outside_policy,
                ))
                # ``status`` is nobody's switch on a team tool: each member has their own.
                shaped["in_chat"] = prefs.get(tid, False)
                shaped["owner_label"] = owner_labels.get(row.get("user_id"))
                user_tools.append(shaped)
            for row in received_rows:
                tid = str(row["id"])
                access = received[tid.lower()]
                # As a team row (secrets stripped), named by the team that shares it; filed in no tree here.
                shaped = _shape_tool(row, ownership="team", force_strip_secret=True)
                shaped.update({"folder_id": None, "folder_path": []})
                shaped["team_access"] = "viewer"
                shaped.update(access)
                shaped["in_chat"] = prefs.get(tid, False)
                shaped["owner_label"] = access["shared_from"]["name"]
                user_tools.append(shaped)

            for tool in user_tools:
                # Tool edits and connection management have different grants.
                if "edit" not in tool["allowed_actions"]:
                    _redact_read_only_values(tool)

            # ``scheduler`` is dual-registered (default chat tool + agent-
            # selectable builtin) and resolves to the same synthetic uuid5 id.
            # Surface a single row with both flags so the frontend can show it
            # in the management page (toggle) and the agent picker.
            seen_ids: set = set()
            for default_row in default_tools_for_management(user_doc):
                default_copy = _stamp_action_access(_row_to_api(default_row))
                default_copy["default"] = True
                default_copy["in_chat"] = bool(default_copy.get("status"))
                if default_copy.get("name") in BUILTIN_AGENT_TOOLS:
                    default_copy["builtin"] = True
                seen_ids.add(str(default_copy["id"]))
                user_tools.append(default_copy)
            # Builtins (e.g. scheduler) hidden from Add-Tool catalog, visible
            # to the agent picker. Skip ones already added via the default
            # path — both registries share ``_DEFAULT_TOOL_NAMESPACE``.
            # ``workflow_only`` builtins (e.g. ``read_document``) carry that
            # flag so the classic picker can hide them and the workflow node
            # picker can keep them.
            for builtin_row in builtin_agent_tools_for_management():
                builtin_copy = _stamp_action_access(_row_to_api(builtin_row))
                if str(builtin_copy["id"]) in seen_ids:
                    continue
                builtin_copy["builtin"] = True
                builtin_copy["default"] = False
                builtin_copy["workflow_only"] = (
                    builtin_copy.get("name") in WORKFLOW_ONLY_BUILTINS
                )
                user_tools.append(builtin_copy)
            # A resource-restricted token sees only its allowed tools. Default
            # and builtin rows have ids too, so they follow the same allowlist.
            user_tools = filter_listing(request, "tools", user_tools)
            body = {"success": True, "tools": user_tools, "workspace": workspace.payload()}
            with db_readonly() as conn:
                if key := _tool_create_key(user, workspace):
                    created_id = _created_tool(conn, key).get("id")
                    body["created_tool_id"] = created_id if any(t["id"] == created_id for t in user_tools) else None
                attach_used_by(
                    conn, user, "tool", user_tools,
                    deletable_ids=deletable_ids_of(user_tools), agent_allowlist=used_by_agent_allowlist(request),
                )
        except WorkspaceError as err:
            return err.response()
        except Exception as err:
            current_app.logger.error(f"Error getting user tools: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify(body), 200)


@tools_ns.route("/create_tool")
class CreateTool(Resource):
    @api.expect(
        api.model(
            "CreateToolModel",
            {
                "name": fields.String(required=True, description="Name of the tool"),
                "displayName": fields.String(
                    required=True, description="Display name for the tool"
                ),
                "description": fields.String(
                    required=True, description="Tool description"
                ),
                "config": fields.Raw(
                    required=True, description="Configuration of the tool"
                ),
                "customName": fields.String(
                    required=False, description="Custom name for the tool"
                ),
                "status": fields.Boolean(
                    required=True, description="Status of the tool"
                ),
                "folder_id": fields.String(
                    required=False, description="A folder of the workspace's tree to file the new tool in"
                ),
            },
        )
    )
    @api.doc(description=(
        "Create a new tool. For built-ins an optional Idempotency-Key header replays the original id "
        "for the same caller and workspace for 24 hours. Reusing the key with a different body returns 409."
    ))
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = [
            "name",
            "displayName",
            "description",
            "config",
            "status",
        ]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        if isinstance(data.get("config"), dict):
            # Only removing a connection notes that it was removed.
            data["config"] = carry_removed_connection(data["config"], None)
        try:
            with db_readonly() as conn:
                workspace = create_workspace(conn)
                if not isinstance(data["name"], str):
                    return make_response(jsonify({"success": False}), 400)
                if workspace.is_team:
                    refusal = team_tool_refusal(data["name"], data.get("config"))
                    if refusal is not None:
                        return personal_only_response(refusal)
                owner_id, created_by = workspace.owner_for_create(user)
                definition = definition_for_tool(data["name"])
                new_postgres_connection = data["name"] == "postgres" and not data.get("connection_id")
                if new_postgres_connection:
                    ensure_connector_allowed(conn, "postgres")
                built_in = definition is None and data["name"] not in _CUSTOM_CONNECTOR_TOOLS
                key = _tool_create_key(user, workspace) if built_in else None
                # A completed create no longer needs its original folder or template.
                if key and (receipt := _created_tool(conn, key)):
                    return _replay_tool_create(receipt, key, data)
                # A folder of the tree the new tool lands in: the caller's own, or the team's.
                folder_pg = filing_folder(conn, owner_id, data.get("folder_id"))
        except (WorkspaceError, FolderError) as err:
            return err.response()
        except ConnectorDisabled:
            return make_response(jsonify({"success": False, "message": "PostgreSQL is turned off by an admin."}), 403)
        try:
            if new_postgres_connection:
                connection_params((data.get("config") or {}).get("token"))
            if data["name"] == "mcp_tool":
                server_url = (data.get("config", {}).get("server_url") or "").strip()
                if server_url:
                    try:
                        validate_url(server_url)
                    except SSRFError as exc:
                        return make_response(
                            jsonify({"success": False, "message": f"Invalid server URL: {exc}"}),
                            400,
                        )
            refused = _mcp_url_parameters_refused(data["name"], data.get("config"))
            if refused is not None:
                return refused
            tool_instance = tool_manager.tools.get(data["name"])
            if not tool_instance:
                return make_response(
                    jsonify({"success": False, "message": "Tool not found"}), 404
                )
            actions_metadata = tool_instance.get_actions_metadata()
            transformed_actions = transform_actions(actions_metadata)
        except InvalidPostgresConnection as err:
            return make_response(jsonify({"success": False, "message": str(err)}), 400)
        except Exception as err:
            current_app.logger.error(
                f"Error getting tool actions: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        if definition is not None:
            connected = _create_connected_tool(user, data, definition, tool_instance, folder_id=folder_pg)
            if connected is not None:
                return connected
        try:
            config_requirements = tool_instance.get_config_requirements()
            if config_requirements:
                validation_errors = _validate_config(
                    data["config"], config_requirements
                )
                if validation_errors:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": "Validation failed",
                                "errors": validation_errors,
                            }
                        ),
                        400,
                    )
            # Secrets are sealed under the owner: the team's principal for a team tool,
            # so every member's run decrypts them as the team.
            if data["name"] == "api_tool":
                storage_config = _seal_api_tool_secrets(data["config"], {}, owner_id)
            else:
                storage_config = _encrypt_secret_fields(
                    data["config"], config_requirements, owner_id
                )
            in_chat = bool(data.get("status", True))
            with db_session() as conn:
                if key:
                    # The claim, insertion, filing and receipt commit together. A concurrent
                    # retry waits for the winner or takes over when that transaction rolls back.
                    dedup = IdempotencyRepository(conn)
                    if dedup.claim_task(key, "create_tool", str(uuid.uuid4())) is None:
                        return _replay_tool_create(_created_tool(conn, key), key, data)
                created = UserToolsRepository(conn).create(
                    owner_id,
                    data["name"],
                    config=storage_config,
                    custom_name=data.get("customName", ""),
                    display_name=data["displayName"],
                    description=data["description"],
                    config_requirements=config_requirements,
                    actions=transformed_actions,
                    # A team tool's ``status`` stays off: each member switches it into
                    # their own chats, the creator included.
                    status=in_chat and workspace.is_personal,
                    created_by=created_by,
                )
                if workspace.is_team and in_chat:
                    UserToolPreferencesRepository(conn).set_in_chat(created_by, str(created["id"]), True)
                if folder_pg:
                    FolderItemsRepository(conn).file(owner_id, "tool", str(created["id"]), folder_pg)
                new_id = str(created["id"])
                record_tool_event(conn, TOOL_CREATED, actor=user, tool=created)
                if key:
                    fingerprint = next(_tool_create_fingerprints(key, data))
                    dedup.finalize_task(key, status="completed", result_json={"id": new_id, "fingerprint": fingerprint})
        except Exception as err:
            current_app.logger.error(f"Error creating tool: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"id": new_id}), 200)


CODE_CONNECT_PERSONAL_FIRST = "connect_personal_first"
CODE_MEMBER_MODE_NOT_ALLOWED = "member_mode_not_allowed"


@tools_ns.route("/tools/member")
class CreateMemberTool(Resource):
    @api.expect(
        api.model(
            "CreateMemberToolModel",
            {
                "connector_key": fields.String(
                    required=True, description="The service each person signs in to (a catalog key)"
                ),
                "server_url": fields.String(
                    required=False,
                    description="For custom_mcp: the sign-in MCP server each person signs in to (a preset's "
                    "server counts as that preset)",
                ),
                "transport_type": fields.String(
                    required=False, description="For custom_mcp: auto (default), http or sse"
                ),
                "displayName": fields.String(required=False, description="For custom_mcp: the tool's name"),
                "permissions": fields.Raw(
                    required=False, description="Per-action permission overrides: {action: always|ask|off}"
                ),
                "folder_id": fields.String(
                    required=False, description="A folder of the team's tree to file the new tool in"
                ),
                "status": fields.Boolean(
                    required=False, description="Switch it into the creator's own chats (default true)"
                ),
            },
        )
    )
    @api.doc(
        description=(
            "Add a team tool that runs on each person's own account for a service (member mode). "
            "Editor and up in the team the workspace header names. No secret is stored: each run uses "
            "the caller's own connection. An MCP service's actions are read with the creator's own "
            "connection (409 connect_personal_first without one). 409 member_mode_not_allowed when an "
            "admin makes every tool of that service run on its owner's account. A custom sign-in MCP server "
            "(connector_key custom_mcp with server_url) is read with the creator's own sign-in to that server."
        )
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json(silent=True) or {}
        from docsgpt.connectors import catalog as connector_catalog
        from docsgpt.connectors import service as connection_service
        from docsgpt.connectors.permissions import apply_default_permissions, apply_permission
        from docsgpt.connectors.resolve import MODE_OWNER, own_connection

        key = str(data.get("connector_key") or "").strip()
        server_url = None
        if key == "custom_mcp":
            server_url, refused = _member_custom_server(data)
            if refused is not None:
                return refused
            preset = connector_catalog.preset_for_url(server_url)
            if preset is not None:
                # A preset's server is that preset, with its own tool.
                key, server_url = preset.key, None
        definition = connector_catalog.get_definition(key) if key else None
        permissions = data.get("permissions") if isinstance(data.get("permissions"), dict) else {}
        try:
            with db_readonly() as conn:
                workspace = create_workspace(conn)
                if not workspace.is_team:
                    raise WorkspaceError(
                        400, "team_workspace_required", "A tool for each person's own account is added in a team",
                    )
                owner_id, created_by = workspace.owner_for_create(user)
                folder_pg = filing_folder(conn, owner_id, data.get("folder_id"))
                custom_server = server_url is not None
                if definition is None or not definition.tool_templates or (
                    definition.publisher == "custom" and not custom_server
                ):
                    return make_response(
                        jsonify({"success": False, "message": "This service has no tool to add"}), 400,
                    )
                if not (definition.configured and connection_service.connector_is_enabled(
                    connection_service.load_policies(conn), definition.key,
                )):
                    return make_response(jsonify({"success": False, "message": "This service is turned off"}), 403)
                if connection_service.forced_credential_mode(conn, definition.key) == MODE_OWNER:
                    return WorkspaceError(
                        409, CODE_MEMBER_MODE_NOT_ALLOWED,
                        "An admin set this service to run on the account of whoever sets it up",
                    ).response()
                template = definition.tool_templates[0]
                tool_instance = tool_manager.tools.get(template)
                if tool_instance is None:
                    return make_response(jsonify({"success": False, "message": "Tool not found"}), 404)
                config: dict = {}
                mine = None
                if template == "mcp_tool":
                    probe = {"name": template, "connector_key": definition.key,
                             "config": {"server_url": server_url if custom_server else definition.mcp_url}}
                    mine = own_connection(conn, user, probe)
                    if custom_server and mine is not None and mine.get("auth_kind") != "mcp_oauth":
                        # A custom server on each person's account is one each person signs in to.
                        mine = None
        except WorkspaceError as err:
            return err.response()
        except FolderError as err:
            return err.response()
        description = (tool_instance.__doc__ or template).strip().split("\n", 1)
        description = description[1].strip() if len(description) > 1 else ""
        display_name = definition.name
        if template == "mcp_tool":
            if mine is None:
                return _connect_personal_first(definition.key)
            if custom_server:
                config = _custom_member_config(server_url, data.get("transport_type"))
                display_name = str(data.get("displayName") or "").strip() or urlparse(server_url).netloc
            else:
                config = connection_service.connection_mcp_config(definition, connection=mine)
            if config is None:
                return make_response(
                    jsonify({"success": False, "message": "This service needs its server address first"}), 400,
                )
            from docsgpt.connectors import mcp as connector_mcp

            try:
                # Read with the creator's own sign-in; none of its tokens are kept on the tool.
                if custom_server:
                    discovered = connector_mcp.discover_server_actions(user, mine, config)
                else:
                    discovered = connector_mcp.discover_connection_actions(user, mine)
            except connection_service.ConnectionUnavailable:
                return _connect_personal_first(definition.key)
            except Exception as err:
                from docsgpt.agents.tools.mcp_tool import hint_fields

                current_app.logger.warning(f"Could not read {definition.key} actions: {err}", exc_info=True)
                return make_response(
                    jsonify({
                        "success": False, "message": "Could not read the service's actions", **hint_fields(err),
                    }),
                    502,
                )
            actions = transform_actions(copy.deepcopy(discovered))
            if definition.publisher == "preset" or custom_server:
                description = connection_service.mcp_tool_description(config)
        else:
            actions = transform_actions(copy.deepcopy(tool_instance.get_actions_metadata()))
        actions = apply_default_permissions(template, actions, definition.default_actions)
        try:
            for index, action in enumerate(actions):
                permission = permissions.get(action.get("name"))
                if permission:
                    actions[index] = apply_permission(action, permission)
        except ValueError as err:
            return make_response(jsonify({"success": False, "message": str(err)}), 400)
        in_chat = bool(data.get("status", True))
        try:
            with db_session() as conn:
                created = UserToolsRepository(conn).create(
                    owner_id,
                    template,
                    config=config,
                    custom_name=display_name,
                    display_name=display_name,
                    description=description,
                    config_requirements=tool_instance.get_config_requirements(),
                    actions=actions,
                    # A team tool's ``status`` stays off: each member switches it into their own chats.
                    status=False,
                    credential_mode="member",
                    connector_key=definition.key,
                    created_by=created_by,
                )
                if in_chat:
                    UserToolPreferencesRepository(conn).set_in_chat(created_by, str(created["id"]), True)
                if folder_pg:
                    FolderItemsRepository(conn).file(owner_id, "tool", str(created["id"]), folder_pg)
                record_tool_event(conn, TOOL_CREATED, actor=user, tool=created)
        except Exception as err:
            current_app.logger.error(f"Error creating member tool: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True, "id": str(created["id"])}), 200)


_MEMBER_MCP_TRANSPORTS = ("auto", "http", "sse")


def _member_custom_server(data: dict):
    """The custom MCP server a member-mode tool names, checked against the outbound URL rules.

    Args:
        data: The request body (``server_url``, ``transport_type``).

    Returns:
        ``(server_url, None)``, or ``(None, response)`` with a 400 to return.
    """
    server_url = str(data.get("server_url") or "").strip()
    if not server_url:
        return None, make_response(jsonify({"success": False, "message": "server_url is required"}), 400)
    if (data.get("transport_type") or "auto").lower() not in _MEMBER_MCP_TRANSPORTS:
        return None, make_response(jsonify({"success": False, "message": "Unsupported transport_type"}), 400)
    try:
        validate_url(server_url)
    except SSRFError as exc:
        message = f"Invalid server URL: {exc}"
        return None, make_response(jsonify({"success": False, "error": message, "message": message}), 400)
    return server_url, None


def _custom_member_config(server_url: str, transport_type: Optional[str]) -> dict:
    """The stored config of a custom sign-in server's tool on each person's own account: no secret, no account."""
    return {
        "server_url": server_url,
        "auth_type": "oauth",
        "transport_type": (transport_type or "auto").lower(),
        "timeout": 30,
    }


def _connect_personal_first(connector_key: str):
    """409 ``connect_personal_first``: the caller connects their own account to the service first."""
    return make_response(jsonify({
        "success": False, "error": CODE_CONNECT_PERSONAL_FIRST, "connector_key": connector_key,
        "message": "Connect your own account to this service first",
    }), 409)


def _create_connected_tool(user, data, definition, tool_instance, folder_id: Optional[str] = None):
    """Create a service tool whose secret lives on a connection, not the tool.

    Uses ``connection_id`` when given, otherwise stores the pasted secret on
    a connection (reusing an identical one). Returns None to fall back to the
    legacy path when a multi-user install still runs on the default key.
    ``folder_id`` (one of the caller's folders, already checked) files the new
    tool there.
    """
    from docsgpt.connectors import catalog as connector_catalog
    from docsgpt.connectors import service as connection_service
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    config_requirements = tool_instance.get_config_requirements()
    public, secrets = connection_service.split_secrets(data.get("config") or {}, config_requirements)
    connection_id = data.get("connection_id")
    # An existing connection supplies the secrets the request leaves out.
    validation_errors = _validate_config(
        data.get("config") or {}, config_requirements, has_existing_secrets=bool(connection_id),
    )
    if validation_errors:
        return make_response(
            jsonify({"success": False, "message": "Validation failed", "errors": validation_errors}), 400,
        )
    try:
        with db_session() as conn:
            if connection_id:
                connection = ConnectorSessionsRepository(conn).get_for_user(str(connection_id), user)
                if connection is None or connector_catalog.connector_key_for_row(connection) != definition.key:
                    return make_response(jsonify({"success": False, "message": "Connection not found"}), 404)
            else:
                connection, _ = connection_service.create_api_key_connection(conn, user, definition, secrets)
            created = connection_service.create_tool_for_connection(
                conn,
                user,
                connection,
                template=data["name"],
                display_name=data.get("customName") or data.get("displayName") or definition.name,
                config=public,
                status=bool(data.get("status", True)),
            )
            if folder_id:
                FolderItemsRepository(conn).file(user, "tool", str(created["id"]), folder_id)
            record_tool_event(conn, TOOL_CREATED, actor=user, tool=created)
    except connection_service.EncryptionKeyNotConfigured:
        return None
    except connection_service.ConnectorDisabled as err:
        return make_response(jsonify({"success": False, "message": str(err)}), 403)
    except ValueError as err:
        return make_response(jsonify({"success": False, "message": str(err)}), 400)
    return make_response(jsonify({"id": str(created["id"]), "connection_id": str(connection["id"])}), 200)


def _update_connection_secrets(conn, user, tool_doc, config, config_requirements):
    """Write changed secrets onto the tool's connection; return the tool's public config.

    Returns None when the caller does not own the connection (an editor on a
    team share may change actions, never the owner's credentials).
    """
    from docsgpt.connectors import service as connection_service
    from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

    public, secrets = connection_service.split_secrets(config or {}, config_requirements)
    if secrets:
        connection = ConnectorSessionsRepository(conn).get_for_user(str(tool_doc["connection_id"]), user)
        if connection is None:
            return None
        try:
            stored = connection_service.read_secrets(connection)
        except CredentialDecryptionError:
            # Unreadable after a lost key: the new secret replaces it.
            stored = {}
        credentials = {**(stored.get("credentials") or {}), **secrets}
        connection_service.write_secrets(
            conn, connection, {**stored, "credentials": credentials},
            status=connection_service.STATUS_CONNECTED, last_error=None,
        )
        connection_service.resume_sources(conn, str(connection["id"]))
    return public


_TOOL_CONFIG_DESCRIPTION = (
    "Tool configuration. To rename a saved API header or query parameter, send its original name as "
    "renamed_from on the new property with has_value true and an empty value. The caller must be allowed "
    "to change fixed values. Only one property in the same action and section can retain each saved value, "
    "and a change of URL origin requires new values."
)


@tools_ns.route("/update_tool")
class UpdateTool(Resource):
    @api.expect(
        api.model(
            "UpdateToolModel",
            {
                "id": fields.String(required=True, description="Tool ID"),
                "name": fields.String(description="Name of the tool"),
                "displayName": fields.String(description="Display name for the tool"),
                "customName": fields.String(description="Custom name for the tool"),
                "description": fields.String(description="Tool description"),
                "config": fields.Raw(description=_TOOL_CONFIG_DESCRIPTION),
                "actions": fields.List(
                    fields.Raw, description="Actions the tool can perform"
                ),
                "status": fields.Boolean(description="Status of the tool"),
                "folder_id": fields.String(
                    description="File the tool in this folder of its workspace's tree; null takes it out"
                ),
            },
        )
    )
    @api.doc(description="Update a tool by ID")
    def post(self):
        """Update a tool's names, actions, config or chat switch.

        The tool type (``name``) never changes. ``actions`` are checked
        against the stored ones like ``/api/update_tool_actions``: nothing
        is added and fixed values are the owner's. A connection-backed MCP
        server is moved only through ``/api/mcp_server/save``.

        Returns:
            ``{"success": true}``, or 400 / 403 / 404 with a message.
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["id"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        # Default-tool branch first: a dual-registered tool (e.g. ``scheduler``)
        # matches BOTH ``is_default_tool_id`` and ``is_builtin_agent_tool_id``.
        # The toggle in Tools settings is the per-user opt-out for the
        # agentless default — it must reach the ``set_default_tool_enabled``
        # path, not the builtin "not editable" reject.
        if is_default_tool_id(data["id"]):
            if "status" not in data:
                return make_response(
                    jsonify(
                        {
                            "success": False,
                            "message": "Default tools are not editable; "
                            "only their on/off status can be changed.",
                        }
                    ),
                    400,
                )
            tool_name = default_tool_name_for_id(data["id"])
            try:
                with db_session() as conn:
                    UsersRepository(conn).set_default_tool_enabled(
                        user, tool_name, bool(data["status"])
                    )
            except Exception as err:
                current_app.logger.error(
                    f"Error updating default tool: {err}", exc_info=True
                )
                return make_response(jsonify({"success": False}), 400)
            return make_response(jsonify({"success": True}), 200)
        if is_builtin_agent_tool_id(data["id"]):
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": "Built-in agent tools are not editable; "
                        "add them to an agent via the agent picker.",
                    }
                ),
                400,
            )
        if "config" in data and isinstance(data["config"], dict) and "actions" in data["config"]:
            for action_name in list((data["config"]["actions"] or {}).keys()):
                if not validate_function_name(action_name):
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": f"Invalid function name '{action_name}'. Function names must match pattern '^[a-zA-Z0-9_-]+$'.",
                                "param": "tools[].function.name",
                            }
                        ),
                        400,
                    )
        # The config as sent: a secret in it is sealed away by the save, so only its name is audited.
        submitted_config = data.get("config") if isinstance(data.get("config"), dict) else None
        try:
            _validate_postgres_edit(user, data)
            update_data: dict = {}
            for key in _META_KEYS:
                if key in data:
                    update_data[key] = data[key]
            with db_session() as conn:
                ra = require(conn, "tool", data["id"], user, "use")
                tool_doc = _load_for_edit(conn, ra, data)
                if not tool_doc:
                    return make_response(
                        jsonify({"success": False, "message": "Tool not found"}), 404,
                    )
                check_token_tool_untouched(decoded_token, tool_doc, ra.owner_id)
                if "name" in data and data["name"] != tool_doc.get("name"):
                    # The type decides what the config and the connection's
                    # credentials are used for; it is set once, on create.
                    return make_response(jsonify({"success": False, "message": _TYPE_IS_FIXED}), 400)
                if update_data or "actions" in data:
                    check_action(ra, "edit")
                if "actions" in data:
                    # The stored actions are the schema, and a fixed value is
                    # the owner's (as on /api/update_tool_actions).
                    try:
                        update_data["actions"] = merge_submitted_actions(
                            _stored_actions(tool_doc), data["actions"], may_change_pins=holds_owner_rights(ra),
                        )
                    except PinChangeRefused as err:
                        return make_response(jsonify({"success": False, "message": str(err)}), 403)
                    except ValueError as err:
                        return make_response(jsonify({"success": False, "message": str(err)}), 400)
                if "config" in data:
                    tool_name = tool_doc.get("name")
                    existing_config = tool_doc.get("config", {}) or {}
                    if tool_name == "mcp_tool":
                        check_oauth_mcp_owner_only(ra, existing_config, data["config"])
                    if _connection_server_moved(tool_doc, data["config"]):
                        return make_response(jsonify({"success": False, "message": _MOVE_THROUGH_MCP_SAVE}), 400)
                    refused = _mcp_url_parameters_refused(tool_name, data["config"])
                    if refused is not None:
                        return refused
                    if tool_name == "api_tool":
                        check_api_tool_fixed_values(ra, data["config"], existing_config)
                    if tool_name == "api_tool" and not _api_tool_config_needs_credentials(
                        data["config"], existing_config
                    ):
                        check_action(ra, "edit")
                    else:
                        check_action(ra, "edit_credentials")
                    tool_instance = tool_manager.tools.get(tool_name)
                    config_requirements = (
                        tool_instance.get_config_requirements() if tool_instance else {}
                    )
                    has_existing_secrets = (
                        "encrypted_credentials" in existing_config or bool(tool_doc.get("connection_id"))
                    )
                    # Validate before touching the connection: a rejected
                    # edit must not have rotated its credentials.
                    if config_requirements:
                        validation_errors = _validate_config(
                            data["config"], config_requirements,
                            has_existing_secrets=has_existing_secrets,
                        )
                        if validation_errors:
                            return make_response(
                                jsonify({
                                    "success": False,
                                    "message": "Validation failed",
                                    "errors": validation_errors,
                                }),
                                400,
                            )
                    if tool_doc.get("connection_id"):
                        # The connection may back the owner's other tools too,
                        # so its secret stays the owner's to change even when
                        # an editor may change the tool's own credentials.
                        new_config = _update_connection_secrets(
                            conn, user, tool_doc, data["config"], config_requirements,
                        )
                        if new_config is None:
                            return make_response(
                                jsonify({"success": False, "message": "Only the owner can change the credentials"}),
                                403,
                            )
                        data = {**data, "config": new_config}

                    update_data["config"] = _prepare_tool_config(
                        tool_doc, data["config"], config_requirements
                    )
                if "status" in data:
                    if ra.access == "owner":
                        update_data["status"] = bool(data["status"])
                    else:
                        # A grantee's chat switch is personal; the owner's
                        # ``status`` is the owner's own chat setting.
                        check_action(ra, "use_in_own")
                        UserToolPreferencesRepository(conn).set_in_chat(
                            user, str(tool_doc["id"]), bool(data["status"])
                        )
                if "folder_id" in data:
                    # A team's tool is filed in the team's tree, anyone else's in the caller's own.
                    check_action(ra, "move_folder")
                    tree_owner = filing_owner(ra, user)
                    FolderItemsRepository(conn).file(
                        tree_owner, "tool", str(tool_doc["id"]), filing_folder(conn, tree_owner, data["folder_id"]),
                    )
                if update_data:
                    fields_out = _api_to_update_fields(update_data)
                    current = _locked_row(conn, tool_doc, ra.owner_id)
                    if current is not None and UserToolsRepository(conn).update(
                        str(tool_doc["id"]), ra.owner_id, fields_out,
                    ):
                        before = {**current, "actions": _stored_actions(current)}
                        record_permission_changes(conn, actor=user, before=before, after=fields_out)
                        record_tool_update(
                            conn, actor=user, before=before, written=fields_out, submitted_config=submitted_config,
                        )
        except AccessDenied as err:
            return denied_response(err)
        except FolderError as err:
            return err.response()
        except (CredentialsRequired, StoredCredentialsUnreadable, InvalidPostgresConnection, InvalidBodyValue) as err:
            return make_response(jsonify({"success": False, "message": str(err)}), 400)
        except Exception as err:
            current_app.logger.error(f"Error updating tool: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@tools_ns.route("/update_tool_config")
class UpdateToolConfig(Resource):
    @api.expect(
        api.model(
            "UpdateToolConfigModel",
            {
                "id": fields.String(required=True, description="Tool ID"),
                "config": fields.Raw(required=True, description=_TOOL_CONFIG_DESCRIPTION),
            },
        )
    )
    @api.doc(description="Update the configuration of a tool")
    def post(self):
        """Replace a tool's config, keeping stored secrets the client left out.

        A connection-backed tool's new key goes to its connection (the
        owner's to change) and its server cannot be moved here; an api_tool's
        fixed values are the owner's.

        Returns:
            ``{"success": true}``, or 400 / 403 / 404 with a message.
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["id", "config"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        if is_synthesized_tool_id(data["id"]):
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": "Default and built-in tools are config-free "
                        "and cannot be configured.",
                    }
                ),
                400,
            )
        try:
            _validate_postgres_edit(user, data)
            with db_session() as conn:
                repo = UserToolsRepository(conn)
                ra = require(conn, "tool", data["id"], user, "edit_credentials")
                tool_doc = _load_for_edit(conn, ra, data)
                if not tool_doc:
                    return make_response(jsonify({"success": False}), 404)
                check_token_tool_untouched(decoded_token, tool_doc, ra.owner_id)

                tool_name = tool_doc.get("name")
                if tool_name == "mcp_tool":
                    check_oauth_mcp_owner_only(ra, tool_doc.get("config"), data["config"])
                    server_url = (data["config"].get("server_url") or "").strip()
                    if server_url:
                        try:
                            validate_url(server_url)
                        except SSRFError as exc:
                            return make_response(
                                jsonify({"success": False, "message": f"Invalid server URL: {exc}"}),
                                400,
                            )
                if _connection_server_moved(tool_doc, data["config"]):
                    return make_response(jsonify({"success": False, "message": _MOVE_THROUGH_MCP_SAVE}), 400)
                refused = _mcp_url_parameters_refused(tool_name, data["config"])
                if refused is not None:
                    return refused
                if tool_name == "api_tool":
                    check_api_tool_fixed_values(ra, data["config"], tool_doc.get("config"))
                tool_instance = tool_manager.tools.get(tool_name)
                config_requirements = (
                    tool_instance.get_config_requirements() if tool_instance else {}
                )
                existing_config = tool_doc.get("config", {}) or {}
                has_existing_secrets = (
                    "encrypted_credentials" in existing_config or bool(tool_doc.get("connection_id"))
                )

                if config_requirements:
                    validation_errors = _validate_config(
                        data["config"], config_requirements,
                        has_existing_secrets=has_existing_secrets,
                    )
                    if validation_errors:
                        return make_response(
                            jsonify({
                                "success": False,
                                "message": "Validation failed",
                                "errors": validation_errors,
                            }),
                            400,
                        )

                config = data["config"]
                if tool_doc.get("connection_id"):
                    # The tool runs with its connection's key: a new one goes
                    # there (the owner's to change), not into this config.
                    config = _update_connection_secrets(conn, user, tool_doc, config, config_requirements)
                    if config is None:
                        return make_response(
                            jsonify({"success": False, "message": "Only the owner can change the credentials"}),
                            403,
                        )
                final_config = _prepare_tool_config(tool_doc, config, config_requirements)

                current = _locked_row(conn, tool_doc, ra.owner_id)
                written = current is not None and repo.update(
                    str(tool_doc["id"]), ra.owner_id, {"config": final_config},
                )
                # An API tool's actions, and any tool's own approval switch, live in its config.
                record_permission_changes(conn, actor=user, before=tool_doc, after={"config": final_config})
                # Names only: the config holds the tool's secrets.
                changed = changed_config_fields(current.get("config"), final_config, data["config"]) if written else []
                if changed:
                    record_tool_event(conn, TOOL_CONFIG_CHANGED, actor=user, tool=current, fields=changed)
        except AccessDenied as err:
            return denied_response(err)
        except (CredentialsRequired, StoredCredentialsUnreadable, InvalidPostgresConnection, InvalidBodyValue) as err:
            return make_response(jsonify({"success": False, "message": str(err)}), 400)
        except Exception as err:
            current_app.logger.error(
                f"Error updating tool config: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@tools_ns.route("/update_tool_actions")
class UpdateToolActions(Resource):
    @api.expect(
        api.model(
            "UpdateToolActionsModel",
            {
                "id": fields.String(required=True, description="Tool ID"),
                "actions": fields.List(
                    fields.Raw,
                    required=True,
                    description="Actions the tool can perform",
                ),
            },
        )
    )
    @api.doc(description="Update the actions of a tool")
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["id", "actions"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        if is_synthesized_tool_id(data["id"]):
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": "Default and built-in tools' actions are not editable.",
                    }
                ),
                400,
            )
        try:
            with db_session() as conn:
                # ``edit`` covers action on/off, descriptions and approval
                # (``require_approval``); actions carry no credentials.
                ra = require(conn, "tool", data["id"], user, "edit")
                # Locked until the write commits: the audit diff is against the row it overwrites.
                tool_doc = _load_owned_row(conn, ra, for_update=True)
                if not tool_doc:
                    return make_response(
                        jsonify({"success": False, "message": "Tool not found"}), 404,
                    )
                check_token_tool_untouched(decoded_token, tool_doc, ra.owner_id)
                # The stored actions are the schema: nothing can be added,
                # and a fixed value is the owner's to set (an editor pinning
                # a Telegram chat would redirect the owner's bot).
                try:
                    actions = merge_submitted_actions(
                        _stored_actions(tool_doc), data["actions"], may_change_pins=holds_owner_rights(ra),
                    )
                except PinChangeRefused as err:
                    return make_response(jsonify({"success": False, "message": str(err)}), 403)
                except ValueError as err:
                    return make_response(jsonify({"success": False, "message": str(err)}), 400)
                written = UserToolsRepository(conn).update(str(tool_doc["id"]), ra.owner_id, {"actions": actions})
                before = {**tool_doc, "actions": _stored_actions(tool_doc)}
                record_permission_changes(conn, actor=user, before=before, after={"actions": actions})
                changed = changed_action_names(before, {**before, "actions": actions}) if written else []
                if changed:
                    record_tool_event(conn, TOOL_ACTIONS_CHANGED, actor=user, tool=tool_doc, actions=changed)
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(
                f"Error updating tool actions: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@tools_ns.route("/update_tool_status")
class UpdateToolStatus(Resource):
    @api.expect(
        api.model(
            "UpdateToolStatusModel",
            {
                "id": fields.String(required=True, description="Tool ID"),
                "status": fields.Boolean(
                    required=True, description="Status of the tool"
                ),
            },
        )
    )
    @api.doc(description="Update the status of a tool")
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["id", "status"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        try:
            # Default branch first so a dual-registered id (e.g. ``scheduler``)
            # writes the per-user opt-out instead of being rejected as a
            # not-editable builtin (both predicates match the same uuid5).
            # The opt-out is the caller's own, like a member's chat switch: not audited.
            if is_default_tool_id(data["id"]):
                tool_name = default_tool_name_for_id(data["id"])
                with db_session() as conn:
                    UsersRepository(conn).set_default_tool_enabled(
                        user, tool_name, bool(data["status"])
                    )
                return make_response(jsonify({"success": True}), 200)
            if is_builtin_agent_tool_id(data["id"]):
                return make_response(
                    jsonify(
                        {
                            "success": False,
                            "message": "Built-in agent tools have no per-user "
                            "toggle; add them to an agent via the agent picker.",
                        }
                    ),
                    400,
                )
            with db_session() as conn:
                ra = require(conn, "tool", data["id"], user, "use")
                # The owner's write is audited against the row as locked for it.
                tool_doc = _load_owned_row(conn, ra, for_update=ra.access == "owner") or {}
                check_token_tool_untouched(decoded_token, tool_doc, ra.owner_id)
                if ra.access == "owner":
                    written = UserToolsRepository(conn).update(
                        ra.resource_id, ra.owner_id, {"status": bool(data["status"])},
                    )
                    # Only the tool's own switch is audited, and only when it moves.
                    if written and tool_doc and bool(tool_doc.get("status")) != bool(data["status"]):
                        record_tool_event(
                            conn, TOOL_STATUS_CHANGED, actor=user, tool=tool_doc, status=bool(data["status"]),
                        )
                else:
                    # A grantee's "In my chats" switch is personal, and not audited.
                    check_action(ra, "use_in_own")
                    UserToolPreferencesRepository(conn).set_in_chat(
                        user, ra.resource_id, bool(data["status"])
                    )
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(
                f"Error updating tool status: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@tools_ns.route("/delete_tool")
class DeleteTool(Resource):
    @api.expect(
        api.model(
            "DeleteToolModel",
            {"id": fields.String(required=True, description="Tool ID")},
        )
    )
    @api.doc(description="Delete a tool by ID")
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["id"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        if is_synthesized_tool_id(data["id"]):
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": "Built-in tools cannot be deleted; disable them instead.",
                    }
                ),
                400,
            )
        try:
            with db_session() as conn:
                ra = require(conn, "tool", data["id"], user, "delete")
                # Locked until the delete commits: the event names the row the delete removes.
                tool_doc = _load_owned_row(conn, ra, for_update=True)
                # Grants are removed by the ``user_tools`` delete trigger and
                # chat preferences by FK cascade; the switches have no FK.
                deleted = UserToolsRepository(conn).delete(ra.resource_id, ra.owner_id)
                delete_settings(conn, "tool", ra.resource_id)
                if deleted and tool_doc:
                    record_tool_event(conn, TOOL_DELETED, actor=user, tool=tool_doc)
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(f"Error deleting tool: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@tools_ns.route("/parse_spec")
class ParseSpec(Resource):
    @api.doc(
        description="Parse an API specification (OpenAPI 3.x or Swagger 2.0) and return actions"
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        if "file" in request.files:
            file = request.files["file"]
            if not file.filename:
                return make_response(
                    jsonify({"success": False, "message": "No file selected"}), 400
                )
            try:
                spec_content = read_text_upload_limited(
                    file, max_bytes=settings.PARSE_SPEC_MAX_BYTES
                )
            except UploadTooLargeError:
                return make_response(
                    jsonify(
                        {
                            "success": False,
                            "message": upload_limit_message(
                                settings.PARSE_SPEC_MAX_BYTES
                            ),
                        }
                    ),
                    413,
                )
            except UnicodeDecodeError:
                return make_response(
                    jsonify({"success": False, "message": "Invalid file encoding"}), 400
                )
        elif request.is_json:
            data = request.get_json()
            spec_content = data.get("spec_content", "")
        else:
            return make_response(
                jsonify({"success": False, "message": "No spec provided"}), 400
            )
        if (
            not isinstance(spec_content, str)
            or len(spec_content.encode("utf-8")) > settings.PARSE_SPEC_MAX_BYTES
        ):
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": upload_limit_message(
                            settings.PARSE_SPEC_MAX_BYTES
                        ),
                    }
                ),
                413,
            )
        if not spec_content or not spec_content.strip():
            return make_response(
                jsonify({"success": False, "message": "Empty spec content"}), 400
            )
        try:
            metadata, actions = parse_spec(spec_content)
            return make_response(
                jsonify(
                    {
                        "success": True,
                        "metadata": metadata,
                        "actions": actions,
                    }
                ),
                200,
            )
        except ValueError as e:
            current_app.logger.error(f"Spec validation error: {e}")
            return make_response(jsonify({"success": False, "error": "Invalid specification format"}), 400)
        except Exception as err:
            current_app.logger.error(f"Error parsing spec: {err}", exc_info=True)
            return make_response(jsonify({"success": False, "error": "Failed to parse specification"}), 500)


@tools_ns.route("/artifact/<artifact_id>")
class GetArtifact(Resource):
    @api.doc(description="Get artifact data by artifact ID. Returns all todos for the tool when fetching a todo artifact.")
    def get(self, artifact_id: str):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user_id = decoded_token.get("sub")

        try:
            with db_readonly() as conn:
                notes_repo = NotesRepository(conn)
                todos_repo = TodosRepository(conn)

                # Artifact IDs may be PG UUIDs (post-cutover) or legacy
                # Mongo ObjectIds embedded in older conversation history.
                # Both repos' ``get_any`` handles the id-shape branching
                # internally so a non-UUID input never reaches
                # ``CAST(:id AS uuid)`` (which would poison the readonly
                # transaction and break the fallback below).
                note_doc = notes_repo.get_any(artifact_id, user_id)

                if note_doc:
                    content = note_doc.get("note", "") or note_doc.get("content", "")
                    line_count = len(content.split("\n")) if content else 0
                    updated = note_doc.get("updated_at")
                    artifact = {
                        "artifact_type": "note",
                        "data": {
                            "content": content,
                            "line_count": line_count,
                            "updated_at": (
                                updated.isoformat()
                                if hasattr(updated, "isoformat")
                                else updated
                            ),
                        },
                    }
                    return make_response(
                        jsonify({"success": True, "artifact": artifact}), 200
                    )

                todo_doc = todos_repo.get_any(artifact_id, user_id)
                if todo_doc:
                    tool_id = todo_doc.get("tool_id")
                    all_todos = todos_repo.list_for_tool(user_id, tool_id) if tool_id else []
                    items = []
                    open_count = 0
                    completed_count = 0
                    for t in all_todos:
                        # PG ``todos`` stores a ``completed BOOLEAN`` column;
                        # the legacy Mongo shape used a ``status`` string.
                        # Keep the response shape stable by translating here.
                        status = "completed" if t.get("completed") else "open"
                        if status == "open":
                            open_count += 1
                        else:
                            completed_count += 1
                        created = t.get("created_at")
                        updated = t.get("updated_at")
                        items.append({
                            "todo_id": t.get("todo_id"),
                            "title": t.get("title", ""),
                            "status": status,
                            "created_at": (
                                created.isoformat()
                                if hasattr(created, "isoformat")
                                else created
                            ),
                            "updated_at": (
                                updated.isoformat()
                                if hasattr(updated, "isoformat")
                                else updated
                            ),
                        })
                    artifact = {
                        "artifact_type": "todo_list",
                        "data": {
                            "items": items,
                            "total_count": len(items),
                            "open_count": open_count,
                            "completed_count": completed_count,
                        },
                    }
                    return make_response(
                        jsonify({"success": True, "artifact": artifact}), 200
                    )

                # Generalized document/file artifacts live in the
                # ``artifacts`` store, authorized by their parent (not user_id).
                # Shape-gate the UUID lookup so a non-UUID id (legacy note/todo
                # ObjectId already handled above) never reaches the CAST that
                # would poison this read-only transaction.
                artifact_doc = None
                if looks_like_uuid(artifact_id):
                    artifacts_repo = ArtifactsRepository(conn)
                    artifact_doc = artifacts_repo.get_artifact(artifact_id)
                if artifact_doc and authorize_artifact(
                    conn, artifact_doc, Principal(user_id=user_id)
                ):
                    current = artifacts_repo.get_version(
                        artifact_id, artifact_doc.get("current_version")
                    )
                    artifact = {
                        "artifact_type": (
                            "document"
                            if artifact_doc.get("kind") != "file"
                            else "file"
                        ),
                        "data": {
                            "id": str(artifact_doc.get("id")),
                            "kind": artifact_doc.get("kind"),
                            "title": artifact_doc.get("title"),
                            "current_version": artifact_doc.get("current_version"),
                            "mime_type": current.get("mime_type") if current else None,
                            "filename": current.get("filename") if current else None,
                            "size": current.get("size") if current else None,
                            "download_url": (
                                f"/api/artifacts/{artifact_id}/download"
                                if current and current.get("storage_path")
                                else None
                            ),
                        },
                    }
                    return make_response(
                        jsonify({"success": True, "artifact": artifact}), 200
                    )
        except Exception as err:
            current_app.logger.error(
                f"Error retrieving artifact: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)

        return make_response(
            jsonify({"success": False, "message": "Artifact not found"}), 404
        )
