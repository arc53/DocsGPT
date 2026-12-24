"""What a tool action returns and whether it only reads, for code that calls tools rather than the model.

Neither is sent in the function-calling tool definitions:

- ``returns``: JSON Schema of the value a code caller gets (see :func:`structured_value`): a built-in tool's
  ``execute_action`` value (parsed when the tool answers in JSON text), an MCP tool's structured content
  (its ``outputSchema``), an API action's 2xx response body.
- ``annotations``: ``{"readOnlyHint": bool}``, the MCP tool annotation.

Code-defined tools declare both in ``action_contracts`` on the class, read from there and never stored on
their rows, and their marks are taken as declared. MCP and API tools carry them on the stored action, which
a server or a client wrote, so their read-only marks are held to the action's name or HTTP method.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from dataclasses import dataclass
from itertools import islice
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

from docsgpt.connectors.permissions import (
    ACCESS_READ,
    READ_ONLY_ENDPOINT,
    READ_ONLY_METHODS,
    hinted_read_only,
)

logger = logging.getLogger(__name__)

RETURNS = "returns"
ANNOTATIONS = "annotations"
READ_ONLY_HINT = "readOnlyHint"
# Tools whose actions come from their stored config (an MCP server, an imported API), not from code.
CONFIG_DEFINED_TOOLS = frozenset({"mcp_tool", "api_tool"})
# FastMCP wraps a non-object return as ``{"result": ...}`` and marks the schema (and the result's meta) so.
FASTMCP_WRAP_MARKER = "x-fastmcp-wrap-result"

# Bounds on a schema taken from outside (an MCP server's outputSchema, an OpenAPI response).
MAX_SCHEMA_DEPTH = 6
MAX_SCHEMA_BYTES = 8_000
MAX_PROPERTIES = 60
MAX_ENUM = 50
MAX_ENUM_CHARS = 100
MAX_VARIANTS = 10
MAX_TYPES = 8
MAX_REQUIRED = 1_000
MAX_NAME_CHARS = 100
MAX_DESCRIPTION_CHARS = 200
MAX_REF_CHARS = 1_000
MAX_REF_HOPS = 32
# Nodes one schema may take, shared refs counted every time they are used.
MAX_SCHEMA_NODES = 400
_KEPT_KEYWORDS = ("format", "const", "nullable")
_VARIANT_KEYWORDS = ("anyOf", "oneOf", "allOf")
_NESTED_KEYWORDS = ("properties", "items", "additionalProperties") + _VARIANT_KEYWORDS
_TOOL_MODULE = re.compile(r"^[a-z][a-z0-9_]*$")
_RECURSIVE = {"type": "object", "description": "Recursive; same shape as its parent."}
# A built-in action renamed to make way for a client tool of the same name (the attachments tool's).
_COLLISION_PREFIX = "docsgpt_"


def obj(properties: Mapping[str, Any], required: Sequence[str] = (), description: str = "") -> Dict[str, Any]:
    """A JSON Schema object with ``properties``."""
    schema: Dict[str, Any] = {"type": "object", "properties": dict(properties)}
    if required:
        schema["required"] = list(required)
    if description:
        schema["description"] = description
    return schema


def arr(items: Mapping[str, Any], description: str = "") -> Dict[str, Any]:
    """A JSON Schema array of ``items``."""
    schema: Dict[str, Any] = {"type": "array", "items": dict(items)}
    if description:
        schema["description"] = description
    return schema


def scalar(
    kind: Union[str, Sequence[str]], description: str = "", enum: Optional[Sequence[Any]] = None
) -> Dict[str, Any]:
    """A JSON Schema of one ``type`` (``string``, ``object``, ...) or a list of them."""
    schema: Dict[str, Any] = {"type": kind if isinstance(kind, str) else list(kind)}
    if description:
        schema["description"] = description
    if enum:
        schema["enum"] = list(enum)
    return schema


def contract(returns: Optional[Mapping[str, Any]] = None, *, read_only: bool) -> Dict[str, Any]:
    """One action's ``returns`` and ``annotations``."""
    out: Dict[str, Any] = {ANNOTATIONS: {READ_ONLY_HINT: bool(read_only)}}
    if returns is not None:
        out[RETURNS] = copy.deepcopy(dict(returns))
    return out


# Resolved per tool key; a key that failed to resolve is tried again next time (an import cycle may have passed).
_CLASSES: Dict[str, type] = {}
_DECLARED_ACCESS: Dict[str, Dict[str, str]] = {}


def _tool_class(tool_name: str) -> Optional[type]:
    """The class ``ToolManager`` runs for a code-defined tool, or None."""
    if not _TOOL_MODULE.match(tool_name) or tool_name in CONFIG_DEFINED_TOOLS:
        return None
    if tool_name in _CLASSES:
        return _CLASSES[tool_name]
    from docsgpt.agents.tools.tool_manager import tool_class

    try:
        cls = tool_class(tool_name)
    except Exception:
        logger.debug("Could not resolve the tool class of %s", tool_name, exc_info=True)
        return None
    if cls is not None:
        _CLASSES[tool_name] = cls
    return cls


def _class_contracts(tool_name: str) -> Dict[str, Dict[str, Any]]:
    """The ``action_contracts`` of the class a code-defined tool runs."""
    cls = _tool_class(tool_name)
    contracts = getattr(cls, "action_contracts", None)
    return contracts if isinstance(contracts, dict) else {}


def _declared_access(tool_name: str) -> Dict[str, str]:
    """``access`` per action as a code-defined tool's own ``get_actions_metadata()`` declares it."""
    if tool_name in _DECLARED_ACCESS:
        return _DECLARED_ACCESS[tool_name]
    cls = _tool_class(tool_name)
    if cls is None:
        return {}
    try:
        # As ``ToolManager`` loads it; the metadata is the code's, never a stored row's.
        metadata = cls({}).get_actions_metadata()
    except Exception:
        # A class that can't be made without more than a config declares nothing here.
        logger.debug("Could not read the action metadata of %s", tool_name, exc_info=True)
        metadata = []
    declared = {
        str(action["name"]): action["access"]
        for action in metadata or []
        if isinstance(action, dict) and action.get("name") and isinstance(action.get("access"), str)
    }
    _DECLARED_ACCESS[tool_name] = declared
    return declared


def _own(tool_name: str, action: Mapping[str, Any]) -> Mapping[str, Any]:
    """The contract for ``action``: its tool class's when the tool is code-defined, else the action's own keys."""
    if tool_name in CONFIG_DEFINED_TOOLS:
        return action
    contracts = _class_contracts(tool_name)
    name = str(action.get("name") or "")
    return contracts.get(name) or contracts.get(name.removeprefix(_COLLISION_PREFIX)) or {}


def returns_schema(tool_name: str, action: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """JSON Schema of the value a code caller gets from ``action``, or None when unknown."""
    schema = _own(tool_name, action).get(RETURNS)
    return copy.deepcopy(schema) if isinstance(schema, dict) and schema else None


def is_read_only(tool_name: str, action: Mapping[str, Any]) -> bool:
    """Whether ``action`` only reads: as its code declares, or by an MCP or API action's hint held to its name."""
    own = _own(tool_name, action)
    if tool_name == "api_tool":
        hinted = hinted_read_only(dict(own))
        return str(action.get("method") or "").upper() in READ_ONLY_METHODS and hinted is not False
    if tool_name == "mcp_tool":
        if own.get(READ_ONLY_ENDPOINT) is True:
            return True
        annotations = own.get(ANNOTATIONS)
        if not isinstance(annotations, dict):
            return False
        return hinted_read_only({"name": action.get("name"), "annotations": annotations}) is True
    # Code-defined: its author's mark counts as written, whatever the action is called.
    annotations = own.get(ANNOTATIONS)
    if isinstance(annotations, dict) and READ_ONLY_HINT in annotations:
        return annotations[READ_ONLY_HINT] is True and annotations.get("destructiveHint") is not True
    name = str(action.get("name") or "")
    declared = _declared_access(tool_name)
    access = declared.get(name, declared.get(name.removeprefix(_COLLISION_PREFIX)))
    return access == ACCESS_READ


@dataclass(frozen=True)
class ActionContract:
    """An action's resolved return schema and read-only mark."""

    returns: Optional[Dict[str, Any]]
    read_only: bool


def find_action(tool: Mapping[str, Any], action_name: str) -> Optional[Dict[str, Any]]:
    """The action named ``action_name`` on a ``tools_dict`` entry (an API tool keeps them in its config)."""
    if tool.get("name") == "api_tool":
        stored = ((tool.get("config") or {}).get("actions") or {}).get(action_name)
        return {**stored, "name": action_name} if isinstance(stored, dict) else None
    for action in tool.get("actions") or []:
        if isinstance(action, dict) and action.get("name") == action_name:
            return action
    return None


def action_contract(tool: Mapping[str, Any], action_name: str) -> ActionContract:
    """The contract of ``action_name`` on a ``tools_dict`` entry; unknown and client-side actions write."""
    action = find_action(tool, action_name)
    # A client's tool names itself, so it can't borrow a built-in tool's contract.
    if action is None or tool.get("client_side"):
        return ActionContract(returns=None, read_only=False)
    tool_name = str(tool.get("name") or "")
    return ActionContract(returns=returns_schema(tool_name, action), read_only=is_read_only(tool_name, action))


def resolve_pointer(root: Any, ref: str) -> Any:
    """The value a local JSON pointer (``#/components/schemas/Pet``) names in ``root``, or None."""
    if not isinstance(ref, str) or not ref.startswith("#") or len(ref) > MAX_REF_CHARS:
        return None
    parts = ref[1:].split("/")
    # Only the leading empty token goes: "#" is the root, and "#/a/" names the key "" under "a" (RFC 6901).
    if parts[0] == "":
        parts = parts[1:]
    node = root
    for part in parts:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


def _scalars(schema: Mapping[str, Any]) -> Dict[str, Any]:
    """A schema's own keywords, each sliced before it is read."""
    out: Dict[str, Any] = {}
    kind = schema.get("type")
    if isinstance(kind, str):
        out["type"] = kind
    elif isinstance(kind, list):
        out["type"] = [k for k in kind[:MAX_TYPES] if isinstance(k, str)]
    for key in _KEPT_KEYWORDS:
        value = schema.get(key)
        if isinstance(value, (bool, int, float)) or (isinstance(value, str) and len(value) <= MAX_ENUM_CHARS):
            out[key] = value
    description = schema.get("description") or schema.get("title")
    if isinstance(description, str):
        text = " ".join(description[: MAX_DESCRIPTION_CHARS * 4].split())[:MAX_DESCRIPTION_CHARS]
        if text:
            out["description"] = text
    enum = schema.get("enum")
    if isinstance(enum, list):
        out["enum"] = [
            v[:MAX_ENUM_CHARS] if isinstance(v, str) else v
            for v in enum[:MAX_ENUM]
            if isinstance(v, (str, int, float, bool)) or v is None
        ]
    return out


class _Builder:
    """One pass over a schema: each ref resolved once, every node counted against one budget."""

    def __init__(self, root: Any, budget: int, max_depth: int, *, input_schema: bool = False) -> None:
        self.root = root
        self.input_schema = input_schema
        self.budget = budget
        self.max_depth = max_depth
        self.memo: Dict[str, Tuple[Dict[str, Any], int]] = {}
        self.active: Set[str] = set()

    def node(self, schema: Any, depth: int) -> Optional[Tuple[Dict[str, Any], int]]:
        """``schema`` bounded, with the nodes it took; None for a schema that matches nothing."""
        if isinstance(schema, bool):
            return ({}, 1) if schema else None
        if not isinstance(schema, dict):
            return None
        chain: List[str] = []
        while isinstance(schema.get("$ref"), str):
            ref = schema["$ref"]
            if ref in self.memo:
                done, size = self.memo[ref]
                if size > self.budget:
                    return ({"type": done["type"]} if "type" in done else {}), 1
                self.budget -= size
                return done, size
            if ref in self.active or ref in chain:
                return dict(_RECURSIVE), 1
            if len(chain) >= MAX_REF_HOPS or self.budget <= 0:
                return {}, 1
            target = resolve_pointer(self.root, ref)
            if not isinstance(target, dict):
                return {}, 1
            chain.append(ref)
            schema = target
        self.active.update(chain)
        try:
            built = self._build(schema, depth)
        finally:
            self.active.difference_update(chain)
        for ref in chain:
            self.memo[ref] = built
        return built

    def _build(self, schema: Dict[str, Any], depth: int) -> Tuple[Dict[str, Any], int]:
        """A schema without a ``$ref``, bounded."""
        self.budget -= 1
        out = _scalars(schema)
        size = 1
        if depth >= self.max_depth or self.budget <= 0:
            return out, size
        properties = schema.get("properties")
        if isinstance(properties, dict):
            kept: Dict[str, Any] = {}
            for name, sub in islice(properties.items(), MAX_PROPERTIES):
                if self.budget <= 0:
                    break
                # Input names are sent on the wire. A truncated name would
                # advertise a different field and can collide with a sibling.
                if self.input_schema and (not isinstance(name, str) or len(name) > MAX_SCHEMA_BYTES):
                    continue
                found = self.node(sub, depth + 1)
                if found is not None:
                    kept[name if self.input_schema else str(name)[:MAX_NAME_CHARS]] = found[0]
                    size += found[1]
            out["properties"] = kept
            out.setdefault("type", "object")
            required = schema.get("required")
            if isinstance(required, list):
                wanted = {r for r in required[:MAX_REQUIRED] if isinstance(r, str)}
                out["required"] = [name for name in kept if name in wanted]
        extra = schema.get("additionalProperties")
        if self.input_schema and isinstance(extra, bool):
            # A closed partial object would forbid the fields we trimmed.
            kept = out.get("properties", {})
            # patternProperties is not retained, so matching keys must remain possible.
            complete = not schema.get("patternProperties") and (
                not isinstance(properties, dict) or properties.keys() == kept.keys()
            )
            required = schema.get("required")
            if isinstance(required, list) and len(required) != len(out.get("required", [])):
                complete = False
            if extra or complete:
                out["additionalProperties"] = extra
        elif isinstance(extra, dict):
            found = self.node(extra, depth + 1)
            if found is not None and found[0]:
                out["additionalProperties"] = found[0]
                size += found[1]
        items = schema.get("items")
        if isinstance(items, dict):
            found = self.node(items, depth + 1)
            out["items"] = found[0] if found is not None else {}
            size += found[1] if found is not None else 0
            out.setdefault("type", "array")
        for key in _VARIANT_KEYWORDS:
            variants = schema.get(key)
            if isinstance(variants, list):
                kept_variants = []
                for variant in variants[:MAX_VARIANTS]:
                    if self.budget <= 0:
                        break
                    found = self.node(variant, depth + 1)
                    if found is not None:
                        kept_variants.append(found[0])
                        size += found[1]
                if kept_variants:
                    out[key] = kept_variants
        return out, size


def _trim(schema: Dict[str, Any], depth: int) -> Dict[str, Any]:
    """A copy of a bounded schema without anything nested deeper than ``depth``."""
    if depth <= 0:
        return {key: value for key, value in schema.items() if key not in _NESTED_KEYWORDS and key != "required"}
    out = {key: value for key, value in schema.items() if key not in _NESTED_KEYWORDS}
    if isinstance(schema.get("properties"), dict):
        out["properties"] = {name: _trim(sub, depth - 1) for name, sub in schema["properties"].items()}
    for key in ("items", "additionalProperties"):
        if isinstance(schema.get(key), dict):
            out[key] = _trim(schema[key], depth - 1)
    if isinstance(schema.get("additionalProperties"), bool):
        out["additionalProperties"] = schema["additionalProperties"]
    for key in _VARIANT_KEYWORDS:
        if isinstance(schema.get(key), list):
            out[key] = [_trim(sub, depth - 1) for sub in schema[key]]
    return out


def bounded_schema(
    schema: Any,
    *,
    root: Any = None,
    max_depth: int = MAX_SCHEMA_DEPTH,
    max_bytes: int = MAX_SCHEMA_BYTES,
    budget: Optional[List[int]] = None,  # A one-item node allowance shared across calls (a spec's operations).
    input_schema: bool = False,
) -> Optional[Dict[str, Any]]:
    """A schema from outside made safe to keep, refs into ``root`` inlined and nodes charged to ``budget``; or None."""
    if not isinstance(schema, dict):
        return None
    allowance = MAX_SCHEMA_NODES if budget is None else min(MAX_SCHEMA_NODES, budget[0])
    if allowance <= 0:
        return None
    builder = _Builder(schema if root is None else root, allowance, max(max_depth, 0), input_schema=input_schema)
    built = builder.node(schema, 0)
    if budget is not None:
        budget[0] -= allowance - max(builder.budget, 0)
    if not built or not built[0]:
        return None
    tree = built[0]
    # A ref built deeper in the tree may be reused higher up, so even the first pass trims.
    for depth in range(max(max_depth, 0), -1, -1):
        candidate = _trim(tree, depth)
        if len(json.dumps(candidate, ensure_ascii=False)) <= max_bytes:
            return candidate or None
    return None


def mcp_returns(output_schema: Any) -> Optional[Dict[str, Any]]:
    """An MCP tool's ``outputSchema`` as the ``returns`` of the value code gets, or None when unusable."""
    if not isinstance(output_schema, dict):
        return None
    schema: Any = output_schema
    if output_schema.get(FASTMCP_WRAP_MARKER) is True:
        properties = output_schema.get("properties")
        schema = properties.get("result") if isinstance(properties, dict) else None
    try:
        return bounded_schema(schema, root=output_schema)
    except (RecursionError, ValueError, TypeError) as exc:
        logger.debug("Ignoring an MCP outputSchema that could not be bounded: %s", exc)
        return None


def mcp_structured(structured: Any, meta: Any) -> Any:
    """A result's structured content, unwrapped when FastMCP's meta says it wrapped it."""
    fastmcp = meta.get("fastmcp") if isinstance(meta, dict) else None
    if isinstance(fastmcp, dict) and fastmcp.get("wrap_result") is True and isinstance(structured, dict):
        return structured.get("result")
    return structured


def _mcp_text(result: Mapping[str, Any]) -> Optional[str]:
    """The text of an MCP result made only of text blocks, or None."""
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return None
    if not all(isinstance(block, dict) and block.get("type") == "text" for block in content):
        return None
    return "\n".join(str(block.get("text") or "") for block in content)


def _parse_json(text: str) -> Any:
    """``text`` parsed as JSON, or ``text`` itself when it is not JSON."""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def _describes_json(returns: Any) -> bool:
    """Whether ``returns`` allows an object or array, so a text result may be JSON to parse."""
    if not isinstance(returns, Mapping):
        return False
    kinds = returns.get("type")
    kinds = [kinds] if isinstance(kinds, str) else kinds if isinstance(kinds, list) else []
    if "object" in kinds or "array" in kinds:
        return True
    return any(_describes_json(variant) for key in _VARIANT_KEYWORDS for variant in returns.get(key) or [])


def structured_value(
    tool_name: str,
    result: Any,
    structured: Optional[Mapping[str, Any]] = None,
    returns: Optional[Mapping[str, Any]] = None,
) -> Any:
    """The value ``returns`` describes for a screened ``execute`` result; ``structured`` is its kept content."""
    if isinstance(structured, Mapping) and "value" in structured:
        return structured["value"]
    if tool_name == "api_tool" and isinstance(result, dict) and "data" in result:
        status = result.get("status_code")
        return result["data"] if isinstance(status, int) and 200 <= status < 300 else result
    if tool_name == "mcp_tool" and isinstance(result, dict) and "content" in result:
        if result.get("isError"):
            return result
        text = _mcp_text(result)
        return result if text is None else _parse_json(text)
    if isinstance(result, str) and _describes_json(returns):
        parsed = _parse_json(result)
        # A refusal in plain text ("Error: ...") stays text; so does a bare number or string.
        return parsed if isinstance(parsed, (dict, list)) else result
    return result


def schema_descriptions(schema: Any, limit: int = 200) -> List[str]:
    """The ``description`` strings in a schema, outermost first, at most ``limit``."""
    found: List[str] = []
    pending = [schema]
    while pending and len(found) < limit:
        node = pending.pop(0)
        if isinstance(node, dict):
            if isinstance(node.get("description"), str) and node["description"].strip():
                found.append(node["description"])
            for key, value in node.items():
                if key == "properties" and isinstance(value, dict):
                    pending.extend(value.values())
                elif key in ("items", "additionalProperties") or key in _VARIANT_KEYWORDS:
                    pending.extend(value if isinstance(value, list) else [value])
    return found
