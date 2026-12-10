"""Tool scripts: the model writes Python that calls the turn's read-only tool actions, run in the Monty sandbox."""

from __future__ import annotations

import builtins
import datetime as _dt
import json
import keyword
import logging
import math
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from jsonschema.protocols import Validator
from jsonschema.validators import extend
from referencing import Registry
from referencing.exceptions import Unresolvable

from docsgpt.agents import tool_search
from docsgpt.agents.tools.action_contracts import action_contract, find_action, structured_value
from docsgpt.core.run_budget import RoundDeferred, is_budget_exhausted
from docsgpt.core.settings import settings

logger = logging.getLogger(__name__)

RUN_TOOL_SCRIPT_TOOL_ID = "run_tool_script"
RUN_TOOL_SCRIPT = "run_tool_script"

#: Tools a script never calls: the turn's machinery, tools that pause or act on the user's devices or
#: sandbox, artifact writers, images for the model, and the meta-tools themselves.
EXCLUDED_TOOLS = frozenset(
    {
        "ask_user", "remote_device", "code_executor", "artifact_generator", "check_job", "view_image",
        "report_cannot_complete", "think", "search_tools", RUN_TOOL_SCRIPT, "query_tool_result",
    }
)
#: Read-only actions a script never calls: ``monitor_list`` may show a secret its owner exposed to the
#: model, and ``attachments_read`` hands the model images.
EXCLUDED_ACTIONS = frozenset({"monitor_list", "attachments_read", "docsgpt_attachments_read"})
#: Arguments the background layer reads; a script's calls always run in the foreground.
_CONTROL_ARGS = ("background", "watch")
# Nested calls are built as plain ``name`` + dict arguments, which the OpenAI-format parser reads.
_LLM_CLASS = "OpenAILLM"

MAX_CODE_CHARS = 20_000
_MAX_PRINT_BYTES = 1_000_000
# Seconds past the compute limit before the pool kills a worker that stopped answering.
_KILL_GRACE_SECONDS = 10.0
# Suspensions besides tool calls (each awaited call takes two) Monty may service: name lookups, OS calls.
_SPARE_SUSPENSIONS = 50
# Characters of the tool's description, sent every turn it is offered; past it stubs get shorter.
_DESCRIPTION_BUDGET = 4_500
_NAMES_LISTED = 30
_DOC_CHARS = 100
_FIELDS_SHOWN = 12
_LITERAL_VALUES = 10
_LITERAL_CHARS = 40
_CALLS_LISTED = 12
_ARGS_CHARS = 80
_OUTPUT_DEPTH = 64
# Nodes one value crossing the boundary may have; repeated references count every time.
_MAX_NODES = 500_000
# Bytes one call's arguments may take as JSON.
MAX_ARGUMENT_BYTES = 128 * 1024
# Names a script needs for itself: the modules it imports and the stub helpers.
_RESERVED = frozenset(
    set(dir(builtins))
    | {
        "json", "re", "math", "statistics", "collections", "datetime", "itertools", "asyncio", "functools",
        "typing", "random", "time", "csv", "base64", "hashlib", "bisect", "dataclasses", "copy", "decimal",
        "Any", "Literal", "TypedDict",
    }
)
_NOT_IDENTIFIER = re.compile(r"\W")
_UNDEFINED_NAME = re.compile(r"Name `([^`]+)` used when not defined")

_INTRO = (
    "Run a short Python script that calls tools as async functions and returns only its final value to you. Use it "
    "to call tools many times (fetch each item of a list, page through results) and to filter, join, count or "
    "summarize what they return, instead of calling tools one by one and reading every result.\n"
    "- Await every call: `issues = await list_issues(repo=\"docs\")`. A function takes the tool's parameters, by "
    "keyword, and returns its result as JSON-like values (dicts, lists, strings, numbers).\n"
    "- The script's last expression is the result (print() also works); return only what you need.\n"
    "- Only read-only tools can be called, one at a time (asyncio.gather works but runs them in turn). A script "
    "that calls any other tool (one that writes, say) is rejected before it runs. A call that fails, or is "
    "refused when it runs (it needs approval or a connection), raises an exception the script can catch; call such "
    "a tool directly.\n"
    "- At most {calls} tool calls and {seconds:g} s of computing per script. Standard library modules such as json, "
    "re, math, statistics, collections, datetime, itertools and functools are there; files, network and other "
    "imports are not.\n"
)
_SEARCH_NOTE = (
    "- search_tools finds more tools; a read-only one it finds can be called from a script by its name (with any "
    "character that is not a letter, digit or _ written as _).\n"
)


@dataclass
class ScriptParam:
    """One parameter of a script function, as the tool's schema gives it."""

    name: str
    schema: Dict[str, Any]
    required: bool


@dataclass
class ScriptFunction:
    """A read-only action a script may call, under a Python name."""

    name: str
    llm_name: str
    tool_id: str
    action_name: str
    tool_name: str
    description: str
    params: List[ScriptParam]
    kwargs_only: bool
    returns: Optional[Dict[str, Any]]
    active: bool
    # Whether it counts toward TOOL_SCRIPT_MIN_ACTIONS: not a default chat tool the turn has implicitly.
    counts: bool = True


@dataclass
class CallRecord:
    """A call the script made: the function, its arguments and how it ended."""

    name: str
    arguments: Dict[str, Any]
    outcome: str


class ScriptStopped(Exception):
    """The host stopped a script (a limit it enforces); the message says why."""


# --- settings -----------------------------------------------------------------------------------------------


def enabled_for(agent: Any) -> bool:
    """Whether ``agent`` offers scripts: its ``config.tool_script`` over ``TOOL_SCRIPT_ENABLED``."""
    enabled = bool(getattr(settings, "TOOL_SCRIPT_ENABLED", True))
    override = getattr(agent, "tool_script_config", None)
    if override is not None and getattr(override, "enabled", None) is not None:
        enabled = bool(override.enabled)
    return enabled


@dataclass(frozen=True)
class Limits:
    """A script's limits, read from the settings."""

    max_calls: int
    max_turn_calls: int
    seconds: float
    memory_bytes: int


def _setting(name: str) -> Any:
    """A script setting's value, else the default its field declares."""
    value = getattr(settings, name, None)
    return value if value else type(settings).model_fields[name].default


def limits() -> Limits:
    """The instance's script limits."""
    return Limits(
        max_calls=max(1, int(_setting("TOOL_SCRIPT_MAX_CALLS"))),
        max_turn_calls=max(1, int(_setting("TOOL_SCRIPT_MAX_CALLS_PER_TURN"))),
        seconds=float(_setting("TOOL_SCRIPT_TIMEOUT_SECONDS")),
        memory_bytes=max(16, int(_setting("TOOL_SCRIPT_MAX_MEMORY_MB"))) * 1024 * 1024,
    )


def min_actions() -> int:
    """Read-only actions a turn needs, the default chat tools not counted, before it is offered scripts."""
    return max(1, int(_setting("TOOL_SCRIPT_MIN_ACTIONS")))


@lru_cache(maxsize=1)
def available() -> bool:
    """Whether Monty and its worker binary are installed here."""
    try:
        import pydantic_monty  # noqa: F401
    except ImportError:
        return False
    try:
        from pydantic_monty._binary import find_monty_binary
    except ImportError:
        return True
    try:
        find_monty_binary()
    except Exception:
        logger.warning("The Monty worker binary was not found; run_tool_script is not offered.")
        return False
    return True


# --- eligibility --------------------------------------------------------------------------------------------


def _identifier(name: str) -> str:
    """``name`` as a Python identifier: other characters become ``_``, a reserved name gets ``_tool``."""
    out = _NOT_IDENTIFIER.sub("_", name) or "tool"
    if out[0].isdigit():
        out = f"_{out}"
    if keyword.iskeyword(out) or out in _RESERVED:
        out = f"{out}_tool"
    return out


def _params(parameters: Any) -> Tuple[List[ScriptParam], bool]:
    """The parameters in signature order (required first) and whether some name can't be a keyword argument."""
    if not isinstance(parameters, dict) or not isinstance(parameters.get("properties"), dict):
        return [], False
    required = set(parameters.get("required") or [])
    params = [
        ScriptParam(name=str(name), schema=schema if isinstance(schema, dict) else {}, required=name in required)
        for name, schema in parameters["properties"].items()
        if name not in _CONTROL_ARGS
    ]
    params.sort(key=lambda p: not p.required)
    kwargs_only = any(not p.name.isidentifier() or keyword.iskeyword(p.name) for p in params)
    return params, kwargs_only


def eligible_functions(executor: Any, tools_dict: Optional[Mapping[str, Any]] = None) -> List[ScriptFunction]:
    """The read-only actions of the turn a script may call, sent to the model or held back for search."""
    catalog = tool_search.catalog_of(executor)
    if catalog is None:
        return []
    tools = tools_dict if isinstance(tools_dict, Mapping) else catalog.tools_dict
    if not isinstance(tools, Mapping):
        return []
    return _eligible(executor, catalog.catalog(), tools, catalog.is_active)


def _eligible(
    executor: Any,
    entries: Sequence[tool_search.CatalogEntry],
    tools: Mapping[str, Any],
    is_active: Callable[[str], bool],
) -> List[ScriptFunction]:
    """The read-only actions among ``entries`` a script may call."""
    functions: List[ScriptFunction] = []
    taken: set = set()
    for entry in entries:
        tool = tools.get(entry.tool_id)
        if not isinstance(tool, dict) or tool.get("client_side"):
            continue
        tool_name = str(tool.get("name") or "")
        if tool_name in EXCLUDED_TOOLS or entry.action_name in EXCLUDED_ACTIONS:
            continue
        action = find_action(tool, entry.action_name)
        if action is None or action.get("require_approval") or (tool.get("config") or {}).get("require_approval"):
            continue
        try:
            contract = action_contract(tool, entry.action_name)
        except Exception:
            logger.debug("reading the contract of %s failed", entry.name, exc_info=True)
            continue
        if not contract.read_only:
            continue
        function = entry.schema.get("function") or {}
        params, kwargs_only = _params(function.get("parameters"))
        name = base = _identifier(entry.name)
        counter = 2
        while name in taken:
            name = f"{base}_{counter}"
            counter += 1
        taken.add(name)
        functions.append(
            ScriptFunction(
                name=name,
                llm_name=entry.name,
                tool_id=entry.tool_id,
                action_name=entry.action_name,
                tool_name=tool_name,
                description=_first_sentence(function.get("description")),
                params=params,
                kwargs_only=kwargs_only,
                returns=contract.returns,
                active=is_active(entry.name),
                counts=not _implicit_default(executor, tool),
            )
        )
    return functions


def _implicit_default(executor: Any, tool: Mapping[str, Any]) -> bool:
    """Whether ``tool`` is a default chat tool an agentless chat gets without anyone adding it."""
    if not tool.get("default") or tool.get("builtin"):
        return False
    return getattr(executor, "agent_id", None) is None and getattr(executor, "allowed_tool_ids", None) is None


def _first_sentence(text: Any) -> str:
    """The first sentence of a description, on one line and short."""
    flat = " ".join(str(text or "").split())
    match = re.match(r"(.+?[.!?])(\s|$)", flat)
    sentence = match.group(1) if match else flat
    if len(sentence) > _DOC_CHARS:
        sentence = sentence[: _DOC_CHARS - 1].rstrip() + "…"
    return sentence


# --- stubs --------------------------------------------------------------------------------------------------


def _camel(name: str) -> str:
    """``list_issues`` as ``ListIssues``."""
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[_\W]+", name) if part) or "Value"


def _literal(values: Sequence[Any]) -> Optional[str]:
    """``Literal["a", "b"]`` for a short enum of strings, numbers or booleans, else None."""
    if not values or len(values) > _LITERAL_VALUES:
        return None
    parts = []
    for value in values:
        if isinstance(value, bool):
            parts.append(str(value))
        elif isinstance(value, int):
            parts.append(str(value))
        elif isinstance(value, str) and len(value) <= _LITERAL_CHARS:
            parts.append(json.dumps(value))
        else:
            return None
    return f"Literal[{', '.join(parts)}]"


_SCALARS = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "null": "None"}


def _union(types: Sequence[str]) -> str:
    """``a | b``, duplicates dropped; ``Any`` swallows the rest."""
    unique = list(dict.fromkeys(types))
    if not unique or "Any" in unique:
        return "Any"
    return " | ".join(unique)


def param_type(schema: Any, *, precise: bool = True, depth: int = 0) -> str:
    """The Python type of a parameter schema; ``precise`` off drops enums (for the type checker)."""
    if not isinstance(schema, dict) or depth > 3:
        return "Any"
    enum = schema.get("enum")
    if precise and isinstance(enum, list):
        literal = _literal(enum)
        if literal:
            return literal
    variants = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(variants, list) and variants:
        return _union([param_type(v, precise=precise, depth=depth + 1) for v in variants[:5]])
    kind = schema.get("type")
    kinds = kind if isinstance(kind, list) else [kind]
    out = []
    for one in kinds:
        if one in _SCALARS:
            out.append(_SCALARS[one])
        elif one == "array":
            out.append(f"list[{param_type(schema.get('items'), precise=precise, depth=depth + 1)}]")
        elif one == "object":
            out.append("dict[str, Any]")
        else:
            out.append("Any")
    return _union(out)


_MAX_NULLABILITY_STEPS = 400


class _NullabilityBudgetExceeded(Exception):
    """Nullability evaluation exceeded its work allowance."""


def _bounded_nullability_validator(
    validated: set[int],
) -> type[Validator]:
    """Create a validator with a shared nullability evaluation budget.

    Args:
        validated: Identities of previously validated schema objects.

    Returns:
        A validator class whose keyword handlers share a per-evaluation
        work allowance.
    """
    remaining = _MAX_NULLABILITY_STEPS

    def bounded(
        validate: Callable[
            [Validator, Any, Any, Any],
            Optional[Iterator[ValidationError]],
        ],
    ) -> Callable[
        [Validator, Any, Any, Any],
        Optional[Iterator[ValidationError]],
    ]:
        """Wrap a validation keyword handler with budget accounting.

        Args:
            validate: The original JSON Schema keyword handler.

        Returns:
            A handler that consumes one step before delegating validation.
        """

        def run(
            validator: Validator,
            value: Any,
            instance: Any,
            schema: Any,
        ) -> Optional[Iterator[ValidationError]]:
            """Consume a validation step and invoke the original handler.

            Args:
                validator: The active JSON Schema validator.
                value: The validation keyword's value.
                instance: The instance being validated.
                schema: The current schema.

            Returns:
                Validation errors, if produced by the original handler.

            Raises:
                _NullabilityBudgetExceeded: If the work allowance is exhausted.
            """
            nonlocal remaining
            remaining -= 1
            if remaining < 0:
                raise _NullabilityBudgetExceeded
            return validate(validator, value, instance, schema)

        return run

    validator_class = extend(
        Draft202012Validator,
        {
            name: bounded(validate)
            for name, validate in Draft202012Validator.VALIDATORS.items()
        },
    )

    original_evolve = validator_class.evolve

    def guarded_evolve(
        self: Validator, **changes: Any
    ) -> Validator:
        """Validate new schema targets and prevent dialect switching.

        Args:
            self: The active bounded validator.
            **changes: Attributes supplied to the evolved validator.

        Returns:
            An evolved validator using the bounded validator class.

        Raises:
            _NullabilityBudgetExceeded: If a schema declares a dialect
                or exceeds the structural budget.
        """
        schema = changes.get("schema", self.schema)

        if isinstance(schema, dict) and "$schema" in schema:
            raise _NullabilityBudgetExceeded

        if id(schema) not in validated:
            Draft202012Validator.check_schema(schema)

            if not _supported_nullability_schema(schema, validated):
                raise _NullabilityBudgetExceeded

        return original_evolve(self, **changes)

    validator_class.evolve = guarded_evolve

    return validator_class


def _supported_nullability_schema(
    schema: Any,
    validated: set[int],
) -> bool:
    """Check whether a schema can be evaluated within structural limits.

    Args:
        schema: The parameter's JSON Schema.
        validated: Identities of schema objects covered by
            metaschema validation.

    Returns:
        True if the schema fits the structural budget and does not
        declare a validator dialect in a schema position.
    """
    remaining = _MAX_NULLABILITY_STEPS

    schema_maps = {
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
    }

    schema_arrays = {
        "allOf",
        "anyOf",
        "oneOf",
        "prefixItems",
    }

    schema_values = {
        "additionalProperties",
        "unevaluatedProperties",
        "propertyNames",
        "items",
        "contains",
        "unevaluatedItems",
        "not",
        "if",
        "then",
        "else",
        "contentSchema",
    }

    def visit(value: Any, position: str = "data") -> bool:
        """Inspect a value while consuming the structural budget.

        Args:
            value: The current schema or literal value.
            position: Whether the value is a schema, schema container,
                or literal data.

        Returns:
            True if the value and its descendants satisfy the limits.
        """
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            return False

        if isinstance(value, dict):
            if position == "schema":
                if "$schema" in value:
                    return False

                validated.add(id(value))

                for key, item in value.items():
                    if key in schema_maps:
                        child_position = "map"
                    elif key in schema_arrays:
                        child_position = "array"
                    elif key in schema_values:
                        child_position = "schema"
                    else:
                        child_position = "data"

                    if not visit(item, child_position):
                        return False

                return True

            child_position = "schema" if position == "map" else "data"
            return all(
                visit(item, child_position)
                for item in value.values()
            )

        if isinstance(value, list):
            child_position = "schema" if position == "array" else "data"
            return all(
                visit(item, child_position)
                for item in value
            )

        return True

    return visit(schema, "schema")

def _takes_none(schema: Any) -> bool:
    """Determine whether a parameter accepts an explicit null value.

    Args:
        schema: The parameter's JSON Schema.

    Returns:
        True if the schema permits null within the evaluation budget.
        False for non-nullable, malformed, unresolved, or unsupported
        schemas, preserving existing argument omission semantics.
    """
    if not isinstance(schema, dict):
        return False

    # Preserve omission semantics for parameters without explicit
    # type or value constraints.
    if not any(
        key in schema
        for key in ("type", "enum", "const", "anyOf", "oneOf", "allOf", "not", "$ref")
    ):
        return False

    try:
        validated: set[int] = set()

        if not _supported_nullability_schema(schema, validated):
            return False

        Draft202012Validator.check_schema(schema)

        return _bounded_nullability_validator(validated)(
            schema,
            registry=Registry(),
        ).is_valid(None)

    except (
        SchemaError,
        Unresolvable,
        RecursionError,
        TypeError,
        ValueError,
        _NullabilityBudgetExceeded,
    ):
        return False


class _ReturnTypes:
    """Renders return schemas as Python types, collecting the TypedDict classes they need."""

    def __init__(self, detailed: bool) -> None:
        self.detailed = detailed
        self.classes: List[str] = []
        self._names: set = set()

    def render(self, schema: Any, hint: str, depth: int = 0) -> str:
        """The type of ``schema``; objects with properties become TypedDicts while ``detailed``."""
        if not isinstance(schema, dict) or not schema:
            return "Any"
        variants = schema.get("anyOf") or schema.get("oneOf")
        if isinstance(variants, list) and variants:
            return _union([self.render(v, f"{hint}{i + 1}", depth + 1) for i, v in enumerate(variants[:3])])
        enum = schema.get("enum")
        if isinstance(enum, list):
            literal = _literal(enum)
            if literal:
                return literal
        kind = schema.get("type")
        if isinstance(kind, list):
            return _union([self.render({**schema, "type": k}, hint, depth) for k in kind[:4]])
        if kind == "array":
            return f"list[{self.render(schema.get('items'), f'{hint}Item', depth + 1)}]"
        properties = schema.get("properties")
        if kind in ("object", None) and isinstance(properties, dict) and properties:
            if not self.detailed or depth > 2:
                return "dict[str, Any]"
            return self._typed_dict(properties, set(schema.get("required") or []), hint, depth)
        if kind == "object" or (kind is None and isinstance(schema.get("additionalProperties"), dict)):
            extra = schema.get("additionalProperties")
            inner = self.render(extra, f"{hint}Value", depth + 1) if isinstance(extra, dict) and extra else "Any"
            return f"dict[str, {inner}]"
        return _SCALARS.get(kind, "Any") if isinstance(kind, str) else "Any"

    def _typed_dict(self, properties: Dict[str, Any], required: set, hint: str, depth: int) -> str:
        """A TypedDict class for ``properties``, added to the classes; its name."""
        name = base = hint or "Value"
        counter = 2
        while name in self._names:
            name = f"{base}{counter}"
            counter += 1
        self._names.add(name)
        fields = list(properties.items())
        shown = fields[:_FIELDS_SHOWN]
        total = all(key in required for key, _schema in fields)
        typed = [(str(key), self.render(sub, f"{hint}{_camel(str(key))}", depth + 1)) for key, sub in shown]
        more = len(fields) - len(shown)
        if all(key.isidentifier() and not keyword.iskeyword(key) for key, _t in typed):
            header = f"class {name}(TypedDict{'' if total else ', total=False'}):"
            lines = [header] + [f"    {key}: {kind}" for key, kind in typed]
            if more:
                lines.append(f"    # +{more} more keys")
            text = "\n".join(lines)
        else:
            body = ", ".join(f"{json.dumps(key)}: {kind}" for key, kind in typed)
            text = f"{name} = TypedDict({json.dumps(name)}, {{{body}}}{'' if total else ', total=False'})"
            if more:
                text += f"  # +{more} more keys"
        self.classes.append(text)
        return name


def _signature(function: ScriptFunction, *, precise: bool) -> str:
    """``(repo: str, state: str | None = None)``, or ``(**kwargs: Any)`` when a name can't be a keyword."""
    if function.kwargs_only:
        return "(**kwargs: Any)"
    parts = []
    for param in function.params:
        kind = param_type(param.schema, precise=precise)
        if param.required:
            parts.append(f"{param.name}: {kind}")
        else:
            optional = kind if kind == "Any" or "None" in kind.split(" | ") else f"{kind} | None"
            parts.append(f"{param.name}: {optional} = None")
    return f"({', '.join(parts)})"


def _stub(function: ScriptFunction, returns: str, *, docs: bool) -> str:
    """One function's stub, with its one-line description."""
    line = f"async def {function.name}{_signature(function, precise=True)} -> {returns}:"
    doc = function.description
    if function.kwargs_only:
        names = ", ".join(f"{p.name}{'' if p.required else '?'}" for p in function.params)
        doc = f"{doc} Keyword arguments: {names}.".strip()
    if function.name != function.llm_name:
        doc = f"{doc} (tool {function.llm_name})".strip()
    if docs and doc:
        # Kept a valid docstring: no backslash escapes, no closing quotes inside.
        text = doc.replace("\\", "/").replace('"', "'")
        return f'{line}\n    """{text}"""'
    return f"{line} ..."


def render_stubs(functions: Sequence[ScriptFunction], *, detailed: bool = True, docs: bool = True) -> str:
    """Python stubs for ``functions``: their TypedDicts, then one ``async def`` each."""
    types = _ReturnTypes(detailed)
    stubs = []
    for function in functions:
        returns = types.render(function.returns, _camel(function.name) + "Result") if function.returns else "Any"
        stubs.append(_stub(function, returns, docs=docs))
    return "\n".join(types.classes + stubs)


def checker_stubs(functions: Sequence[ScriptFunction]) -> str:
    """The declarations the type checker reads: every callable function, any return type."""
    lines = ["from typing import Any"]
    for function in functions:
        lines.append(f"async def {function.name}{_signature(function, precise=False)} -> Any: ...")
    return "\n".join(lines) + "\n"


def describe(functions: Sequence[ScriptFunction], *, searching: bool) -> str:
    """The ``run_tool_script`` description: how scripts work and stubs for the listed read-only actions."""
    bounds = limits()
    head = _INTRO.format(calls=bounds.max_calls, seconds=bounds.seconds)
    if searching:
        head += _SEARCH_NOTE
    listed = [f for f in functions if f.active]
    if not listed:
        return head + "No listed tool can be called from a script yet; search_tools finds them."
    for detailed, docs in ((True, True), (False, True), (False, False)):
        text = f"{head}Functions:\n{render_stubs(listed, detailed=detailed, docs=docs)}"
        if len(text) <= _DESCRIPTION_BUDGET:
            return text
    shown: List[ScriptFunction] = []
    for function in listed:
        if len(_names_fallback(head, shown + [function], listed)) > _DESCRIPTION_BUDGET:
            break
        shown.append(function)
    return _names_fallback(head, shown, listed)


def _names_fallback(head: str, shown: Sequence[ScriptFunction], listed: Sequence[ScriptFunction]) -> str:
    """The description with signatures for ``shown`` and only the names of the rest of ``listed``."""
    rest = [f.name for f in listed[len(shown):]]
    names = ", ".join(rest[:_NAMES_LISTED])
    if len(rest) > _NAMES_LISTED:
        names += f", and {len(rest) - _NAMES_LISTED} more"
    return (
        f"{head}Functions:\n{render_stubs(shown, detailed=False, docs=False)}\n"
        f"# Also callable with the same parameters as the tool of that name: {names}"
    )


# --- offering the tool --------------------------------------------------------------------------------------


def run_tool_script_action(description: str = "") -> Dict[str, Any]:
    """The ``run_tool_script`` action as the model sees it."""
    return {
        "name": RUN_TOOL_SCRIPT,
        "description": description or _INTRO.format(calls=limits().max_calls, seconds=limits().seconds).strip(),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "The Python script. Its last expression (or what it prints) is the result.",
                },
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    }


def name_free(tools_dict: Mapping[str, Any], executor: Any) -> bool:
    """Whether no other action of the turn is already called ``run_tool_script``."""
    mapping = getattr(executor, "_name_to_tool", None)
    if isinstance(mapping, dict) and RUN_TOOL_SCRIPT in mapping:
        return mapping[RUN_TOOL_SCRIPT] == (RUN_TOOL_SCRIPT_TOOL_ID, RUN_TOOL_SCRIPT)
    return RUN_TOOL_SCRIPT_TOOL_ID not in tools_dict


def offer(agent: Any, tools_dict: Any, *, force: bool = False) -> bool:
    """Add ``run_tool_script`` with enough read-only actions and one listed (or ``force``, or scripted before)."""
    if not isinstance(tools_dict, dict):
        return False
    if RUN_TOOL_SCRIPT_TOOL_ID in tools_dict:
        # A resumed or re-prepared turn keeps the tool it was offered.
        return True
    executor = getattr(agent, "tool_executor", None)
    catalog = tool_search.catalog_of(executor)
    supports = getattr(agent, "_llm_supports_tools", None)
    if catalog is None or not enabled_for(agent) or (callable(supports) and not supports()):
        return False
    append = getattr(executor, "append_tools_for_llm", None)
    tools = getattr(agent, "tools", None)
    if not callable(append) or not isinstance(tools, list) or not name_free(tools_dict, executor):
        return False
    functions = eligible_functions(executor, tools_dict)
    if sum(1 for f in functions if f.counts) < min_actions() or not available():
        return False
    if not force and not any(f.active and f.counts for f in functions) and not _scripted_before(agent):
        # Stubs for nothing would cost every round; a search or a call by name that lists one offers it then,
        # and so does a call to the tool itself.
        catalog.after_activate = lambda: _offer_later(agent, tools_dict)
        catalog.offer_scripts = lambda: offer(agent, tools_dict, force=True)
        return False
    action = run_tool_script_action(describe(functions, searching=catalog.searching))
    tools_dict[RUN_TOOL_SCRIPT_TOOL_ID] = {
        "id": RUN_TOOL_SCRIPT_TOOL_ID,
        "name": RUN_TOOL_SCRIPT,
        "actions": [{**action, "active": True}],
        "config": {},
    }
    schemas = append(tools_dict, [RUN_TOOL_SCRIPT_TOOL_ID])
    if not schemas:
        tools_dict.pop(RUN_TOOL_SCRIPT_TOOL_ID, None)
        return False
    # In place: the turn's catalog holds this very list.
    tools.extend(schemas)
    catalog.after_activate = None
    catalog.offer_scripts = None
    catalog.register(schemas, getattr(executor, "_name_to_tool", None) or {})
    logger.info("tool_script_offered", extra={"functions": len(functions)})
    return True


def _scripted_before(agent: Any) -> bool:
    """Whether an earlier turn of the conversation, or this one before a resume, ran a script."""
    called = tool_search.called_in_history(getattr(agent, "chat_history", None))
    called |= set(getattr(agent, "_turn_called_names", None) or ())
    return RUN_TOOL_SCRIPT in called


def _offer_later(agent: Any, tools_dict: Dict[str, Any]) -> Optional[str]:
    """Offer ``run_tool_script`` after a search listed more actions; a note for the search result when it did."""
    if not offer(agent, tools_dict):
        return None
    return (
        f"{RUN_TOOL_SCRIPT} is now available too: one Python script can call read-only tools like these many times "
        "and return only what you need."
    )


def could_offer(agent: Any, tools_dict: Mapping[str, Any], entries: Sequence[tool_search.CatalogEntry]) -> bool:
    """Whether a turn with ``entries`` gets ``run_tool_script`` once one of its read-only actions is listed."""
    supports = getattr(agent, "_llm_supports_tools", None)
    if not enabled_for(agent) or (callable(supports) and not supports()):
        return False
    executor = getattr(agent, "tool_executor", None)
    functions = _eligible(executor, entries, tools_dict, lambda _name: False)
    return sum(1 for f in functions if f.counts) >= min_actions() and available()


# --- values across the boundary -----------------------------------------------------------------------------


class OverBudget(ScriptStopped):
    """A value crossing the sandbox boundary grew past its budget."""


class Budget:
    """How many nodes and bytes (as JSON would take them) one value may have when it crosses the boundary."""

    def __init__(self, max_bytes: int, max_nodes: int, what: str) -> None:
        self.max_bytes = max_bytes
        self.max_nodes = max_nodes
        self.what = what
        self.bytes = 0
        self.nodes = 0

    def charge(self, size: int) -> None:
        """Count one node of ``size`` bytes; raise once over either limit."""
        self.nodes += 1
        self.bytes += size
        if self.nodes > self.max_nodes or self.bytes > self.max_bytes:
            raise OverBudget(
                f"{self.what} would be more than {self.max_bytes:,} bytes or {self.max_nodes:,} items as JSON "
                "(a list or dict used many times counts every time). Make it smaller."
            )


def _scalar_size(value: Any) -> int:
    """About what JSON takes for a scalar."""
    if isinstance(value, str):
        return len(value) + 2
    return 8


def _default_budget(what: str) -> Budget:
    """The budget for a value with no tighter one: what a script may return."""
    limit = int(getattr(settings, "TOOL_RESULT_REF_MAX_BYTES", 8_000_000) or 8_000_000)
    return Budget(limit, _MAX_NODES, what)


def to_script(value: Any, depth: int = 0, budget: Optional[Budget] = None) -> Any:
    """``value`` as plain JSON-like data for the sandbox: dicts with string keys, lists and scalars."""
    budget = budget if budget is not None else _default_budget("A tool result")
    if value is None or isinstance(value, (bool, int, str)):
        budget.charge(_scalar_size(value))
        return value
    if isinstance(value, float):
        budget.charge(8)
        return value if math.isfinite(value) else str(value)
    budget.charge(2)
    if depth >= _OUTPUT_DEPTH:
        return "…"
    if isinstance(value, Mapping):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            budget.charge(len(name) + 3)
            out[name] = to_script(item, depth + 1, budget)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_script(item, depth + 1, budget) for item in value]
    if isinstance(value, bytes):
        budget.charge(len(value))
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    text = str(value)
    budget.charge(len(text))
    return text


def from_script(value: Any, depth: int = 0, budget: Optional[Budget] = None) -> Any:
    """A value the sandbox gave back as JSON-ready data; anything else becomes its text."""
    budget = budget if budget is not None else _default_budget("The script's value")
    if value is None or isinstance(value, (bool, str)):
        budget.charge(_scalar_size(value))
        return value
    if isinstance(value, int):
        budget.charge(8)
        # Past ~4300 digits ``str`` (and JSON) refuse an int.
        return value if value.bit_length() < 10_000 else f"<integer of {value.bit_length()} bits>"
    if isinstance(value, float):
        budget.charge(8)
        return value if math.isfinite(value) else str(value)
    # Monty keeps shared references, so a container is charged every time it is reached.
    budget.charge(2)
    if depth >= _OUTPUT_DEPTH:
        return "…"
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            name = _key(key, budget)
            budget.charge(len(name) + 3)
            out[name] = from_script(item, depth + 1, budget)
        return out
    if isinstance(value, (list, tuple)):
        return [from_script(item, depth + 1, budget) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [from_script(item, depth + 1, budget) for item in value]
        try:
            return sorted(items)
        except TypeError:
            return items
    if isinstance(value, bytes):
        budget.charge(len(value))
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return value.total_seconds()
    text = repr(value)[:500]
    budget.charge(len(text))
    return text


def _key(key: Any, budget: Budget) -> str:
    """A dict key as JSON allows it."""
    if isinstance(key, str):
        return key
    converted = from_script(key, budget=budget)
    return converted if isinstance(converted, str) else json.dumps(converted)


def json_size(value: Any) -> int:
    """Bytes ``value`` takes as UTF-8 JSON (or as text, for a string)."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return len(text.encode("utf-8"))


# --- the bridge ---------------------------------------------------------------------------------------------


@contextmanager
def nested_calls(executor: Any) -> Iterator[None]:
    """Run a script's calls in the foreground, structured results kept, and leave the turn's state as it was."""
    saved_background = getattr(executor, "background", None)
    saved_keep = getattr(executor, "keep_structured_results", False)
    saved_call_id = getattr(executor, "current_call_id", None)
    saved_parts = list(getattr(executor, "pending_native_parts", None) or [])
    # Images nested calls return are dropped, so they don't use up the turn's image allowance.
    saved_images = getattr(executor, "images_shown", 0)
    calls = getattr(executor, "tool_calls", None)
    recorded = len(calls) if isinstance(calls, list) else 0
    executor.background = None
    executor.keep_structured_results = True
    try:
        yield
    finally:
        executor.background = saved_background
        executor.keep_structured_results = saved_keep
        executor.current_call_id = saved_call_id
        executor.structured_result = None
        executor.pending_native_parts = saved_parts
        executor.images_shown = saved_images
        # The script's call is what the conversation keeps; its nested calls live in the journal.
        if isinstance(calls, list) and calls is getattr(executor, "tool_calls", None):
            del calls[recorded:]


def _raised(exc_type: str, message: str) -> Dict[str, Any]:
    """An exception for the sandbox to raise where the call was awaited."""
    return {"exc_type": exc_type, "message": message[:2000]}


def _preview(value: Any) -> str:
    """A short one-line view of a call's arguments or a failure."""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    text = " ".join(text.split())
    return text if len(text) <= _ARGS_CHARS else text[: _ARGS_CHARS - 1] + "…"


@dataclass
class ScriptRun:
    """One script's calls: routes each to the executor, in order, and remembers how they went."""

    executor: Any
    tools_dict: Dict[str, Any]
    functions: Dict[str, ScriptFunction]
    parent_call_id: str
    max_calls: int
    max_turn_calls: int
    memory_bytes: int
    calls: List[CallRecord] = field(default_factory=list)
    attempts: int = 0
    # Tells this run's nested journal keys from those of the same script run again (a deferred round).
    nonce: str = field(default_factory=lambda: uuid.uuid4().hex[:8])

    def call(self, name: str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> Dict[str, Any]:
        """Run one call the script made; its result or the exception to raise in the script."""
        function = self.functions.get(name)
        if function is None:
            return _raised("NameError", self._unknown(name))
        kind = "TypeError"
        try:
            arguments, problem = self._arguments(function, args, kwargs)
        except OverBudget as exc:
            arguments, problem, kind = {}, str(exc), "ValueError"
        if problem:
            self.calls.append(CallRecord(name, {}, f"not run: {problem}"))
            return _raised(kind, problem)
        if self.attempts >= self.max_calls:
            raise ScriptStopped(
                f"The script tried to make more than {self.max_calls} tool calls, the most one script may make. "
                "Call fewer tools (narrow the query, or fetch fewer items) and run it again."
            )
        executor = self.executor
        used = int(getattr(executor, "script_calls", 0) or 0)
        if used >= self.max_turn_calls:
            raise ScriptStopped(
                f"Scripts in this turn already made {used} tool calls, the most one turn's scripts may make "
                f"({self.max_turn_calls}). Answer with what you have, or call the tools you still need directly."
            )
        from docsgpt.llm.handlers.base import ToolCall

        self.attempts += 1
        executor.script_calls = used + 1
        # The journal key carries the script's own call id, which links each nested call to it.
        call = ToolCall(
            id=f"{self.parent_call_id}:script:{self.nonce}:{self.attempts}",
            name=function.llm_name,
            arguments=arguments,
        )
        record = CallRecord(name, arguments, "running")
        self.calls.append(record)
        pause = executor.check_pause(self.tools_dict, call, _LLM_CLASS)
        if pause is not None:
            reason = self._refusal(function, pause)
            record.outcome = f"refused: {reason}"
            self._note_refusal(function, call, arguments, pause, reason)
            return _raised("PermissionError", reason)
        # A script's searches count against the turn's search limit, as the model's own do.
        from docsgpt.agents.tool_executor import SEARCH_LIMIT_RESULT, SEARCH_TOOLS, take_search_call

        if function.tool_name in SEARCH_TOOLS and not take_search_call(executor):
            record.outcome = "not run: the search limit for this turn was reached"
            return _raised("RuntimeError", SEARCH_LIMIT_RESULT)
        before = len(executor.tool_calls)
        try:
            result, _call_id = _drive(executor.execute(self.tools_dict, call, _LLM_CLASS, activate_deferred=False))
        except RoundDeferred:
            # Raised at the call's start, before it ran: the script ends here and the round defers after it.
            record.outcome = "not run: the round ran out of time"
            ran = sum(1 for r in self.calls if r.outcome == "ok" or r.outcome.startswith("failed"))
            raise ScriptStopped(
                f"This round ran out of time, so the script stopped after {ran} tool call(s) ran. "
                "Run a shorter script, or call the remaining tools directly."
            ) from None
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.info("tool_script_call_failed", extra={"action": function.llm_name, "error": type(exc).__name__})
            text = str(exc) or type(exc).__name__
            record.outcome = f"failed: {_preview(text)}"
            return _raised("RuntimeError", f"{function.name} failed: {text}")
        finally:
            # Images a call returned are for the model's own calls; the script gets the call's value.
            executor.pending_native_parts = []
        entry = executor.tool_calls[-1] if len(executor.tool_calls) > before else {}
        if entry.get("status") == "error":
            text = result if isinstance(result, str) else json.dumps(to_script(result), ensure_ascii=False)
            record.outcome = f"failed: {_preview(text)}"
            return _raised("RuntimeError", f"{function.name} failed: {text}")
        value = structured_value(function.tool_name, result, executor.structured_result, function.returns)
        executor.structured_result = None
        budget = Budget(self.memory_bytes, _MAX_NODES * 4, f"The result of {function.name}")
        try:
            converted = to_script(value, budget=budget)
        except OverBudget as exc:
            # The script didn't build the result, so it gets a chance to ask for less.
            text = str(exc).replace("Make it smaller.", "Call it for less: a filter, a page or fewer items.")
            record.outcome = f"failed: {_preview(text)}"
            return _raised("ValueError", text)
        record.outcome = "ok"
        return {"return_value": converted}

    def called_actions(self) -> List[str]:
        """LLM names of the actions the script called, each once, in order (calls with bad arguments left out)."""
        names: List[str] = []
        for record in self.calls:
            function = self.functions.get(record.name)
            if function is not None and not record.outcome.startswith("not run") and function.llm_name not in names:
                names.append(function.llm_name)
        return names

    def _arguments(
        self, function: ScriptFunction, args: Sequence[Any], kwargs: Mapping[str, Any]
    ) -> Tuple[Dict[str, Any], Optional[str]]:
        """The call's arguments by parameter name, or why they don't fit the function."""
        budget = Budget(MAX_ARGUMENT_BYTES, _MAX_NODES // 20, f"The arguments of {function.name}()")
        arguments = {str(key): from_script(value, budget=budget) for key, value in kwargs.items()}
        if args:
            if function.kwargs_only:
                return {}, f"{function.name}() takes keyword arguments only."
            if len(args) > len(function.params):
                return {}, f"{function.name}() takes at most {len(function.params)} positional arguments."
            for param, value in zip(function.params, args):
                if param.name in arguments:
                    return {}, f"{function.name}() got multiple values for argument '{param.name}'."
                arguments[param.name] = from_script(value, budget=budget)
        for key in _CONTROL_ARGS:
            arguments.pop(key, None)
        known = {param.name: param for param in function.params}
        unknown = sorted(set(arguments) - set(known))
        if unknown and known:
            return {}, (
                f"{function.name}() got unexpected arguments: {', '.join(unknown)}. "
                f"It takes: {', '.join(known)}."
            )
        nullable = {
            param.name
            for param in function.params
            if param.name in arguments
            and arguments[param.name] is None
            and _takes_none(param.schema)
        }
        missing = [
            param.name
            for param in function.params
            if param.required
            and (param.name not in arguments or (arguments[param.name] is None and param.name not in nullable))
        ]
        if missing:
            return {}, f"{function.name}() is missing required arguments: {', '.join(missing)}."
        # An argument passed as None was not given, unless its schema allows null.
        arguments = {
            key: value for key, value in arguments.items() if value is not None or key not in known or key in nullable
        }
        size = json_size(arguments)
        if size > MAX_ARGUMENT_BYTES:
            raise OverBudget(
                f"The arguments of {function.name}() are {size:,} bytes as JSON; a call from a script may send at "
                f"most {MAX_ARGUMENT_BYTES:,}."
            )
        return arguments, None

    def _note_refusal(
        self, function: ScriptFunction, call: Any, arguments: Dict[str, Any], pause: Mapping[str, Any], reason: str
    ) -> None:
        """Journal a nested call that did not run, and report it with a headless run's refusals."""
        from docsgpt.agents.tool_executor import journal_refused_call, refusal_texts

        executor = self.executor
        info = {
            **pause,
            "call_id": call.id,
            "name": function.llm_name,
            "llm_name": function.llm_name,
            "tool_name": function.tool_name,
            "tool_id": function.tool_id,
            "action_name": function.action_name,
            "arguments": arguments,
        }
        if not info.get("deny_reason"):
            info["deny_reason"] = reason
        try:
            journal_refused_call(executor, info, refusal_texts(executor, reason)[1])
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.warning("journaling a refused script call failed", exc_info=True)
        denials = getattr(executor, "headless_denials", None)
        if getattr(executor, "headless", False) and pause.get("pause_type") == "headless_denied" and isinstance(
            denials, list
        ):
            denials.append(info)

    def _unknown(self, name: str) -> str:
        """Why ``name`` can't be called from a script."""
        catalog = tool_search.catalog_of(self.executor)
        names = {entry.name for entry in catalog.catalog()} if catalog is not None else set()
        if name in names or any(_identifier(n) == name for n in names):
            return (
                f"{name} can't be called from a script: only read-only tools that need no approval can. "
                "Call it directly as a tool."
            )
        return f"name '{name}' is not defined (it is not a tool a script can call)"

    @staticmethod
    def _refusal(function: ScriptFunction, pause: Mapping[str, Any]) -> str:
        """Why a call that would pause or was refused did not run."""
        kind = pause.get("pause_type")
        if kind == "headless_denied":
            reason = str(pause.get("deny_reason") or "this call is not allowed here")
            return f"{function.name} was not run: {reason}"
        if pause.get("connection_required"):
            return f"{function.name} needs its service connected first; call it directly as a tool."
        return f"{function.name} needs approval, so it can't run from a script; call it directly as a tool."


def _drive(generator: Any) -> Tuple[Any, Any]:
    """Run an ``execute`` generator to its ``(result, call_id)``, dropping its stream events."""
    while True:
        try:
            next(generator)
        except StopIteration as stop:
            value = stop.value
            return value if isinstance(value, tuple) and len(value) == 2 else (value, None)


def _resume_script(snapshot: Any, script: ScriptRun) -> Any:
    """Answer the script's suspensions until it completes; its final value."""
    from pydantic_monty import FunctionSnapshot, FutureSnapshot, MontyComplete, NameLookupSnapshot

    settled: Dict[int, Dict[str, Any]] = {}
    while not isinstance(snapshot, MontyComplete):
        if isinstance(snapshot, FunctionSnapshot):
            if snapshot.is_os_function:
                snapshot = snapshot.resume_not_handled()
                continue
            # Run now, in call order; the script gets a future it awaits (asyncio.gather included).
            settled[snapshot.call_id] = script.call(str(snapshot.function_name), snapshot.args, snapshot.kwargs)
            snapshot = snapshot.resume({"future": ...})
        elif isinstance(snapshot, FutureSnapshot):
            ready = {call_id: settled.pop(call_id) for call_id in snapshot.pending_call_ids if call_id in settled}
            if not ready:
                raise ScriptStopped("The script waited on something that is not a tool call.")
            snapshot = snapshot.resume(ready)
        elif isinstance(snapshot, NameLookupSnapshot):
            # A tool function used as a value rather than called (``f = list_issues``) is not defined.
            snapshot = snapshot.resume()
        else:
            raise ScriptStopped("The script stopped in a way scripts can't continue from.")
    return snapshot.output


# --- running a script ---------------------------------------------------------------------------------------


def run(executor: Any, code: Any) -> Any:
    """Run ``code`` against the turn's read-only actions; its final value, or an error the model can act on."""
    # A script that never starts called nothing; an earlier run's list must not land on this call's entry.
    executor.last_script_actions = None
    if not isinstance(code, str) or not code.strip():
        return "Error: code is required: a Python script whose last expression is the result."
    if len(code) > MAX_CODE_CHARS:
        return f"Error: the script is {len(code):,} characters; a script may have at most {MAX_CODE_CHARS:,}."
    catalog = tool_search.catalog_of(executor)
    if catalog is None or not isinstance(catalog.tools_dict, dict):
        return "Error: tool scripts can't run in this turn."
    if not available():
        return "Error: tool scripts can't run on this server (the Monty sandbox is not installed)."
    functions = eligible_functions(executor, catalog.tools_dict)
    bounds = limits()
    script = ScriptRun(
        executor=executor,
        tools_dict=catalog.tools_dict,
        functions={f.name: f for f in functions},
        parent_call_id=str(getattr(executor, "current_call_id", None) or "script"),
        max_calls=bounds.max_calls,
        max_turn_calls=bounds.max_turn_calls,
        memory_bytes=bounds.memory_bytes,
    )
    from pydantic_monty import CollectString, Monty

    printed = CollectString(max_bytes=_MAX_PRINT_BYTES)
    try:
        # One single-worker pool per run: nothing is shared across threads or inherited through a fork.
        with nested_calls(executor):
            with Monty(
                min_processes=0, max_processes=1, request_timeout=bounds.seconds + _KILL_GRACE_SECONDS
            ) as pool:
                with pool.checkout(
                    script_name="script.py",
                    limits={
                        "max_feed_duration_secs": bounds.seconds,
                        "max_memory": bounds.memory_bytes,
                        "max_suspensions": bounds.max_calls * 2 + _SPARE_SUSPENSIONS,
                    },
                    type_check=True,
                    type_check_stubs=checker_stubs(functions),
                    type_check_format="concise",
                    os_policy={"sleep": "zero"},
                ) as session:
                    output = _resume_script(session.feed_start(code, print_callback=printed), script)
                    # Read while the session is open; a value too large to return stops here too.
                    return _success(output, _printed(printed))
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        return _failure(exc, script, _printed(printed), bounds)
    finally:
        executor.last_script_actions = script.called_actions()
        _log(script)


def _printed(collector: Any) -> str:
    """What the script printed so far."""
    try:
        return str(collector.output or "")
    except Exception:
        return ""


def _success(output: Any, printed: str) -> Any:
    """The tool result for a script that finished: its value, what it printed, or both; raises when too large."""
    limit = int(getattr(settings, "TOOL_RESULT_REF_MAX_BYTES", 8_000_000) or 8_000_000)
    value = from_script(output, budget=Budget(limit, _MAX_NODES, "The script's value"))
    printed = printed.rstrip("\n")
    if value is None:
        if printed:
            result: Any = printed
        else:
            return "The script finished without a value. End it with an expression (or print()) holding the result."
    elif printed:
        result = {"result": value, "printed": printed}
    elif isinstance(value, (bool, int, float)):
        return json.dumps(value)
    else:
        result = value
    size = json_size(result)
    if size > limit:
        raise ScriptStopped(
            f"The script's result is {size:,} bytes, more than the {limit:,} a script may return. "
            "Return less (filter, aggregate or slice it in the script) and print less."
        )
    return result


def _failure(exc: Exception, script: ScriptRun, printed: str, bounds: Limits) -> str:
    """The tool result for a script that did not finish: what went wrong and which calls already ran."""
    from pydantic_monty import (
        MontyCrashedError,
        MontyError,
        MontyRuntimeError,
        MontySyntaxError,
        MontyTypingError,
    )

    hint = ""
    if isinstance(exc, ScriptStopped):
        detail = str(exc)
    elif isinstance(exc, MontyTypingError):
        detail = "The script did not pass type checking:\n" + exc.display().strip()
        hint = _unknown_names_hint(exc.display(), script)
    elif isinstance(exc, MontySyntaxError):
        detail = exc.display().strip()
    elif isinstance(exc, MontyRuntimeError):
        detail = exc.display().strip()
        kind = exc.display("type-msg")
        if kind.startswith("TimeoutError") and "time limit" in kind:
            hint = f"The script computed for more than {bounds.seconds:g} s (time spent in tool calls not counted)."
        elif kind.startswith("MemoryError"):
            hint = (
                f"The script used more than its {bounds.memory_bytes // (1024 * 1024)} MB of memory, or printed "
                "too much."
            )
        elif "suspension limit" in kind:
            hint = f"The script made too many calls; at most {bounds.max_calls} tool calls per script."
        elif "coroutine" in kind:
            hint = "Tool functions are async: write `await name(...)`."
    elif isinstance(exc, MontyCrashedError):
        detail = (
            "The script was stopped: it ran too long without answering."
            if getattr(exc, "timed_out", False)
            else "The script's sandbox stopped unexpectedly."
        )
    elif isinstance(exc, MontyError):
        logger.warning("tool_script_sandbox_error", extra={"error": type(exc).__name__}, exc_info=True)
        detail = "The script could not run in the sandbox right now."
    else:
        logger.warning("tool_script_failed", extra={"error": type(exc).__name__}, exc_info=True)
        detail = "The script could not run."
    parts = [f"Error: the script did not finish.\n{detail}"]
    if hint:
        parts.append(hint)
    parts.append(_calls_text(script.calls))
    if printed:
        parts.append("It printed:\n" + printed[-2000:])
    parts.append("Fix the script and run it again.")
    return "\n".join(parts)


def _unknown_names_hint(display: str, script: ScriptRun) -> str:
    """Why names the type checker could not find are not script functions, when they are tools."""
    notes = []
    for name in dict.fromkeys(_UNDEFINED_NAME.findall(display)):
        text = script._unknown(name)
        if "can't be called from a script" in text:
            notes.append(text)
    return "\n".join(notes)


def _calls_text(calls: Sequence[CallRecord]) -> str:
    """Which tool calls the script made before it stopped."""
    if not calls:
        return "No tool calls ran."
    lines = [f"Tool calls it made ({len(calls)}):"]
    for record in calls[:_CALLS_LISTED]:
        lines.append(f"- {record.name}({_preview(record.arguments)}): {record.outcome}")
    if len(calls) > _CALLS_LISTED:
        lines.append(f"- and {len(calls) - _CALLS_LISTED} more")
    return "\n".join(lines)


def _log(script: ScriptRun) -> None:
    """Log how many calls a script made and how they ended."""
    outcomes: Dict[str, int] = {}
    for record in script.calls:
        key = record.outcome.split(":", 1)[0]
        outcomes[key] = outcomes.get(key, 0) + 1
    logger.info("tool_script_ran", extra={"calls": len(script.calls), "outcomes": outcomes})
