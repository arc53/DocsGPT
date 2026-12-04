"""What a tool action returns and whether it only reads, for code that calls tools rather than the model.

Two optional keys on an action's metadata, never sent in the function-calling tool definitions:

- ``returns``: JSON Schema of the value a code caller gets (see :func:`structured_value`): a built-in tool's
  ``execute_action`` value (parsed when the tool answers in JSON text), an MCP tool's structured content
  (its ``outputSchema``), an API action's 2xx response body.
- ``annotations``: ``{"readOnlyHint": bool}``, the MCP tool annotation. True only for an action with no side
  effects beyond the turn itself. An API action without one reads when its method is GET or HEAD.

Code-defined tools keep theirs in ``action_contracts`` on the class, so rows stored before a contract changed
still resolve to the current one; MCP and API tools carry them on the stored action.
"""

from __future__ import annotations

import copy
import importlib
import inspect
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Union

RETURNS = "returns"
ANNOTATIONS = "annotations"
READ_ONLY_HINT = "readOnlyHint"
# Tools whose actions come from their stored config (an MCP server, an imported API), not from code.
CONFIG_DEFINED_TOOLS = frozenset({"mcp_tool", "api_tool"})
READ_ONLY_METHODS = frozenset({"GET", "HEAD"})

# Bounds on a schema taken from outside (an MCP server's outputSchema, an OpenAPI response).
MAX_SCHEMA_DEPTH = 6
MAX_SCHEMA_BYTES = 8_000
MAX_PROPERTIES = 60
MAX_ENUM = 50
MAX_VARIANTS = 10
MAX_DESCRIPTION_CHARS = 200
# Schemas visited per call: refs shared by many properties would otherwise fan out before the size check.
MAX_SCHEMA_NODES = 2_000
_KEPT_KEYWORDS = ("type", "format", "const", "nullable")
_VARIANT_KEYWORDS = ("anyOf", "oneOf", "allOf")
_TOOL_MODULE = re.compile(r"^[a-z][a-z0-9_]*$")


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


def with_contracts(actions: Iterable[Dict[str, Any]], contracts: Mapping[str, Mapping[str, Any]]) -> List[Dict]:
    """``actions`` with each one's contract filled in; keys an action already has are kept."""
    out = []
    for action in actions:
        found = contracts.get(action.get("name")) if isinstance(action, dict) else None
        if not found:
            out.append(action)
            continue
        merged = dict(action)
        for key, value in found.items():
            merged.setdefault(key, copy.deepcopy(value))
        out.append(merged)
    return out


@lru_cache(maxsize=128)
def _class_contracts(tool_name: str) -> Dict[str, Dict[str, Any]]:
    """The ``action_contracts`` of the tool class ``docsgpt.agents.tools.<tool_name>`` defines."""
    from docsgpt.agents.tools.base import Tool

    if not _TOOL_MODULE.match(tool_name) or tool_name in CONFIG_DEFINED_TOOLS:
        return {}
    try:
        module = importlib.import_module(f"docsgpt.agents.tools.{tool_name}")
    except ImportError:
        return {}
    for _name, cls in inspect.getmembers(module, inspect.isclass):
        if issubclass(cls, Tool) and cls is not Tool and cls.__module__ == module.__name__ and cls.action_contracts:
            return cls.action_contracts
    return {}


def _own(tool_name: str, action: Mapping[str, Any]) -> Mapping[str, Any]:
    """The contract for ``action``: the tool class's when it has one, else the action's own keys."""
    if tool_name not in CONFIG_DEFINED_TOOLS:
        found = _class_contracts(tool_name).get(str(action.get("name") or ""))
        if found:
            return found
    return action


def returns_schema(tool_name: str, action: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """JSON Schema of the value a code caller gets from ``action``, or None when unknown."""
    schema = _own(tool_name, action).get(RETURNS)
    return copy.deepcopy(schema) if isinstance(schema, dict) and schema else None


def is_read_only(tool_name: str, action: Mapping[str, Any]) -> bool:
    """Whether ``action`` only reads: its ``readOnlyHint``, else for an API action a GET or HEAD method."""
    annotations = _own(tool_name, action).get(ANNOTATIONS)
    if isinstance(annotations, dict) and isinstance(annotations.get(READ_ONLY_HINT), bool):
        return annotations[READ_ONLY_HINT]
    if tool_name == "api_tool":
        return str(action.get("method") or "").upper() in READ_ONLY_METHODS
    return False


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
    if not isinstance(ref, str) or not ref.startswith("#"):
        return None
    node = root
    for part in [p for p in ref[1:].split("/") if p]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


def _bound(
    schema: Any, root: Any, depth: int, max_depth: int, seen: tuple, budget: List[int]
) -> Optional[Dict[str, Any]]:
    """A copy of ``schema`` with local refs inlined, cut at ``max_depth`` and to the kept keywords."""
    if isinstance(schema, bool):
        return {} if schema else None
    if not isinstance(schema, dict):
        return None
    budget[0] -= 1
    ref = schema.get("$ref")
    if isinstance(ref, str):
        if ref in seen:
            return {"type": "object", "description": "Recursive; same shape as its parent."}
        target = resolve_pointer(root, ref)
        if not isinstance(target, dict):
            return {}
        return _bound(target, root, depth, max_depth, seen + (ref,), budget)
    out: Dict[str, Any] = {}
    for key in _KEPT_KEYWORDS:
        value = schema.get(key)
        if isinstance(value, (str, bool, int, float)) or (key == "type" and isinstance(value, list)):
            out[key] = value
    description = schema.get("description") or schema.get("title")
    if isinstance(description, str) and description.strip():
        out["description"] = " ".join(description.split())[:MAX_DESCRIPTION_CHARS]
    enum = schema.get("enum")
    if isinstance(enum, list):
        out["enum"] = [v for v in enum if isinstance(v, (str, int, float, bool)) or v is None][:MAX_ENUM]
    if depth >= max_depth or budget[0] <= 0:
        return out
    properties = schema.get("properties")
    if isinstance(properties, dict):
        kept = {}
        for name, sub in list(properties.items())[:MAX_PROPERTIES]:
            bounded = _bound(sub, root, depth + 1, max_depth, seen, budget)
            if bounded is not None:
                kept[str(name)] = bounded
        out["properties"] = kept
        out.setdefault("type", "object")
        required = schema.get("required")
        if isinstance(required, list):
            out["required"] = [r for r in required if isinstance(r, str) and r in kept]
    extra = schema.get("additionalProperties")
    if isinstance(extra, dict):
        bounded = _bound(extra, root, depth + 1, max_depth, seen, budget)
        if bounded:
            out["additionalProperties"] = bounded
    items = schema.get("items")
    if isinstance(items, dict):
        bounded = _bound(items, root, depth + 1, max_depth, seen, budget)
        out["items"] = bounded if bounded is not None else {}
        out.setdefault("type", "array")
    for key in _VARIANT_KEYWORDS:
        variants = schema.get(key)
        if isinstance(variants, list):
            kept_variants = [_bound(v, root, depth + 1, max_depth, seen, budget) for v in variants[:MAX_VARIANTS]]
            kept_variants = [v for v in kept_variants if v is not None]
            if kept_variants:
                out[key] = kept_variants
    return out


def bounded_schema(
    schema: Any, *, root: Any = None, max_depth: int = MAX_SCHEMA_DEPTH, max_bytes: int = MAX_SCHEMA_BYTES
) -> Optional[Dict[str, Any]]:
    """A JSON Schema from outside made safe to store: local ``$ref``s inlined, depth and size capped.

    Args:
        schema: The schema; ``$ref``s point into ``root``.
        root: The document local refs resolve against (an OpenAPI spec); the schema itself when omitted.
        max_depth: Nesting levels kept; deeper ones keep only their type and description.
        max_bytes: Most bytes of serialized JSON; a larger schema is cut shallower until it fits.

    Returns:
        The bounded schema, or None when there is nothing to describe.
    """
    if not isinstance(schema, dict):
        return None
    base = schema if root is None else root
    for depth in range(max(max_depth, 0), -1, -1):
        bounded = _bound(schema, base, 0, depth, (), [MAX_SCHEMA_NODES])
        if not bounded:
            return None
        if len(json.dumps(bounded, ensure_ascii=False)) <= max_bytes:
            return bounded
    return None


def unwrap_result_schema(schema: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The inner schema of an object whose only property is ``result`` (FastMCP wraps non-object returns so)."""
    if not isinstance(schema, dict):
        return schema
    properties = schema.get("properties")
    if isinstance(properties, dict) and set(properties) == {"result"} and isinstance(properties["result"], dict):
        return properties["result"]
    return schema


def unwrap_result(value: Any) -> Any:
    """The value of a structured result ``{"result": ...}``, as :func:`unwrap_result_schema` describes it."""
    if isinstance(value, dict) and set(value) == {"result"}:
        return value["result"]
    return value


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


def structured_value(
    tool_name: str,
    result: Any,
    structured: Optional[Mapping[str, Any]] = None,
    returns: Optional[Mapping[str, Any]] = None,
) -> Any:
    """The value a code caller gets for a tool result, the one ``returns`` describes.

    Args:
        tool_name: The ``tools_dict`` entry's ``name``.
        result: What ``ToolExecutor.execute`` returned (screened, as the model would see it).
        structured: ``ToolExecutor.structured_result`` for the same call: ``{"value": ...}`` or None.
        returns: The action's return schema; a JSON-text result is parsed unless it says ``string``.

    Returns:
        The structured value; a failed call's result as it was.
    """
    if isinstance(structured, Mapping) and "value" in structured:
        return structured["value"]
    if tool_name == "api_tool" and isinstance(result, dict) and "data" in result:
        status = result.get("status_code")
        return result["data"] if isinstance(status, int) and 200 <= status < 300 else result
    if tool_name == "mcp_tool" and isinstance(result, dict) and "content" in result:
        if result.get("isError"):
            return result
        text = _mcp_text(result)
        return result if text is None else unwrap_result(_parse_json(text))
    if isinstance(result, str) and isinstance(returns, Mapping) and returns.get("type") not in (None, "string"):
        return _parse_json(result)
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
