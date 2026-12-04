"""Tool search: past a threshold a turn sends its core tool actions and finds the rest with ``search_tools``."""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from docsgpt.core.settings import settings

logger = logging.getLogger(__name__)

SEARCH_TOOLS_TOOL_ID = "search_tools"
SEARCH_TOOLS = "search_tools"
RUN_TOOL_SCRIPT = "run_tool_script"
#: Key of the ``search_tools`` entry's config listing ``[tool_id, action_name]`` made callable this turn.
ACTIVATED = "activated"
#: Key of the ``search_tools`` entry's config listing the action names the prompt template named.
NAMED = "named"
DEFAULT_LIMIT = 5
MAX_LIMIT = 10

#: Tools a turn adds itself: never deferred and not counted toward the threshold.
CORE_TOOL_IDS = frozenset(
    {
        SEARCH_TOOLS_TOOL_ID,
        "query_tool_result",
        RUN_TOOL_SCRIPT,
        "report_cannot_complete",
        "view_image",
        "check_job",
        "ask_user",
        "attachments",
        "internal",
        "graph_search",
        "wiki",
        "think",
    }
)

#: The order of the tools a turn adds itself in the model's list, whenever they joined it.
_CORE_ORDER = (
    "internal", "graph_search", "wiki", "attachments", "think", "report_cannot_complete", "view_image",
    "check_job", "ask_user", SEARCH_TOOLS_TOOL_ID, RUN_TOOL_SCRIPT, "query_tool_result",
)

_GROUPS_IN_DESCRIPTION = 12
_DESCRIPTION_CHARS = 240
_LABEL_CHARS = 60
_PARAMS_SHOWN = 12
_RETURN_KEYS_SHOWN = 8
_K1 = 1.2
_B = 0.75
# Field weights: a word in the action's name says more than one in its description.
_NAME_WEIGHT = 3.0
_TOOL_WEIGHT = 2.0
_PARAM_WEIGHT = 1.5
_TEXT_WEIGHT = 1.0
_PREFIX_FACTOR = 0.5
# Share of the best score a hit needs to be returned.
_WEAK_HIT = 0.3
_WORD = re.compile(r"[^\W_]+")
_NAME_WORD = re.compile(r"[\w-]+")
# A name of more than one word: ``memory_view``, ``list-issues``, ``getPage``.
_COMPOUND = re.compile(r"[_-]|[a-z0-9][A-Z]")
_NOT_PLURAL = frozenset(
    {
        "news", "series", "species", "always", "perhaps", "does", "this", "status", "alias", "analysis", "basis",
        "axis", "thesis", "campus", "bonus", "census", "corpus", "virus", "focus", "radius", "canvas", "atlas",
    }
)
_NOT_PLURAL_ENDINGS = ("ss",)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_STOPWORDS = frozenset(
    {
        "a", "an", "the", "to", "of", "in", "on", "for", "and", "or", "with", "by", "from", "is", "are", "be",
        "this", "that", "it", "as", "at", "my", "me", "i", "you", "your", "into", "via", "any", "some", "tool",
        "tools", "can", "do", "does", "how", "what", "which", "use",
    }
)


def tokenize(text: Any) -> List[str]:
    """Lower-case word stems of ``text``, its snake_case and camelCase parts split, stopwords dropped."""
    out: List[str] = []
    for word in _WORD.findall(str(text or "")):
        for part in _CAMEL.split(word):
            token = part.lower()
            if token and token not in _STOPWORDS:
                out.append(_stem(token))
    return out


def _stem(token: str) -> str:
    """``token`` without a plural ending, so "issues" finds "issue" (never "news" to "new")."""
    if len(token) < 4 or token in _NOT_PLURAL or token.endswith(_NOT_PLURAL_ENDINGS):
        return token
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if token.endswith("s"):
        return token[:-1]
    return token


@dataclass
class CatalogEntry:
    """One LLM-visible action of the turn, sent or deferred."""

    name: str
    tool_id: str
    action_name: str
    tool_name: str
    label: str
    schema: Dict[str, Any]
    core: bool


def tool_label(tool: Mapping[str, Any]) -> str:
    """The name a person gave the tool, else its display name, else its type."""
    for key in ("custom_name", "display_name", "displayName", "name"):
        value = tool.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:_LABEL_CHARS]
    return ""


class ToolCatalog:
    """A turn's LLM-visible actions: the ones the model has now, the ones waiting for search, and their ranking.

    ``sent`` is the very list the agent hands the model as ``tools``; making an action callable appends to it.
    """

    def __init__(self, entries: Sequence[CatalogEntry], sent: List[Dict], active: Iterable[str], tools_dict: Dict):
        self.entries: Dict[str, CatalogEntry] = {entry.name: entry for entry in entries}
        self.sent = sent
        self._active: Set[str] = set(active)
        self._tools_dict = tools_dict
        self._index: Optional[Tuple[List[CatalogEntry], List[Counter], List[float], Dict[str, int], float]] = None
        #: Called after actions are listed (``run_tool_script`` waits for a read-only one); returns a note or None.
        self.after_activate: Optional[Callable[[], Optional[str]]] = None
        #: Offers ``run_tool_script`` before a read-only action is listed, when the model calls it by name.
        self.offer_scripts: Optional[Callable[[], Any]] = None
        self._notes: List[str] = []

    @property
    def tools_dict(self) -> Dict:
        """The turn's tools the catalog was made from."""
        return self._tools_dict

    @property
    def searching(self) -> bool:
        """Whether some actions wait for ``search_tools`` this turn."""
        return any(entry.tool_id == SEARCH_TOOLS_TOOL_ID for entry in self.entries.values())

    def catalog(self) -> List[CatalogEntry]:
        """Every LLM-visible action of the turn, sent or not, in catalog order."""
        return list(self.entries.values())

    def active_entries(self) -> List[CatalogEntry]:
        """The actions the model has now, in the order it got them."""
        names = [s.get("function", {}).get("name") for s in self.sent if isinstance(s, dict)]
        return [self.entries[name] for name in names if name in self.entries]

    def deferred_entries(self) -> List[CatalogEntry]:
        """The actions still waiting for a search or a call by name."""
        return [entry for entry in self.entries.values() if entry.name not in self._active]

    def is_active(self, name: str) -> bool:
        """Whether the model has ``name`` in its tool list now."""
        return name in self._active

    def is_deferred(self, name: str) -> bool:
        """Whether ``name`` is an action of the turn the model does not have yet."""
        return name in self.entries and name not in self._active

    def activate(self, names: Iterable[str]) -> List[str]:
        """Give the model the deferred ``names`` for the rest of the turn; the ones newly added."""
        added: List[str] = []
        for name in names:
            if name == RUN_TOOL_SCRIPT and name not in self.entries:
                self._offer_scripts()
                continue
            if not isinstance(name, str) or not self.is_deferred(name):
                continue
            entry = self.entries[name]
            self._active.add(name)
            self.sent.append(entry.schema)
            added.append(name)
            self._record(entry)
        if added:
            logger.info("tool_search_activated", extra={"actions": added})
            self._after_activate()
        return added

    def _offer_scripts(self) -> None:
        """Run the ``offer_scripts`` hook once."""
        hook, self.offer_scripts = self.offer_scripts, None
        if hook is None:
            return
        try:
            hook()
        except Exception:
            logger.warning("tool_search_offer_scripts_failed", exc_info=True)

    def _after_activate(self) -> None:
        """Run the ``after_activate`` hook, keeping its note for the search result."""
        hook = self.after_activate
        if hook is None:
            return
        try:
            note = hook()
        except Exception:
            logger.warning("tool_search_after_activate_failed", exc_info=True)
            return
        if isinstance(note, str) and note:
            self._notes.append(note)

    def register(self, schemas: Sequence[Dict], mapping: Mapping[str, Any]) -> None:
        """Add tools a turn joined after its catalog was made (``query_tool_result``) as core and already sent."""
        for entry in _catalog(self._tools_dict, list(schemas), mapping, set()):
            if entry.name not in self.entries:
                entry.core = True
                self.entries[entry.name] = entry
                self._active.add(entry.name)
                self._index = None
                # Kept in the order it joined, so a resume sends the same list.
                self._record(entry)

    def ordered(self, schemas: Sequence[Dict]) -> List[Dict]:
        """``schemas`` in the turn's fixed order, the same on a resume: the starting list, then what joined later.

        With actions held back for search, the tools the turn adds itself come first, then the agent's own
        that are always sent; without, the agent's own come first. Either way the tools a turn adds itself keep
        ``_CORE_ORDER`` and the rest the catalog's order; what joined the list mid-turn follows, as it joined.
        """
        position = {name: index for index, name in enumerate(self.entries)}
        names = {(entry.tool_id, entry.action_name): entry.name for entry in self.entries.values()}
        joined = {
            names[pair]: index for index, pair in enumerate(_activated(self._tools_dict)) if pair in names
        }
        searching = self.searching

        def key(item: Tuple[int, Dict]) -> Tuple[int, int, int]:
            index, schema = item
            name = (schema.get("function") or {}).get("name") if isinstance(schema, dict) else None
            if name in joined:
                return 2, joined[name], index
            entry = self.entries.get(name) if isinstance(name, str) else None
            own = entry is None or entry.tool_id not in CORE_TOOL_IDS
            rank = _CORE_ORDER.index(entry.tool_id) if entry and entry.tool_id in _CORE_ORDER else len(_CORE_ORDER)
            order = position.get(name, len(position)) if own else rank
            return (int(own) if searching else int(not own)), order, index

        return [schema for _index, schema in sorted(enumerate(schemas), key=key)]

    def _record(self, entry: CatalogEntry) -> None:
        """Keep ``entry`` callable in a resume of this turn (the paused turn saves ``tools_dict``)."""
        holder = self._tools_dict.get(SEARCH_TOOLS_TOOL_ID)
        if not isinstance(holder, dict):
            return
        config = holder.get("config")
        if not isinstance(config, dict):
            config = holder["config"] = {}
        kept = config.get(ACTIVATED)
        if not isinstance(kept, list):
            kept = config[ACTIVATED] = []
        pair = [entry.tool_id, entry.action_name]
        if pair not in kept:
            kept.append(pair)

    def _searchable(self) -> List[CatalogEntry]:
        """The actions a search ranks: the agent's own, not the tools the turn adds itself."""
        return [entry for entry in self.entries.values() if entry.tool_id not in CORE_TOOL_IDS]

    def _build_index(self) -> Tuple[List[CatalogEntry], List[Counter], List[float], Dict[str, int], float]:
        """Weighted term counts per action, document frequencies and the mean length."""
        docs: List[CatalogEntry] = self._searchable()
        counts: List[Counter] = []
        lengths: List[float] = []
        frequency: Dict[str, int] = {}
        for entry in docs:
            tool = self._tools_dict.get(entry.tool_id) or {}
            function = entry.schema.get("function") or {}
            params = (function.get("parameters") or {}).get("properties") or {}
            bag: Counter = Counter()
            for text, weight in (
                (f"{entry.name} {entry.action_name}", _NAME_WEIGHT),
                (f"{entry.label} {entry.tool_name}", _TOOL_WEIGHT),
                (" ".join(str(key) for key in params), _PARAM_WEIGHT),
                (f"{function.get('description') or ''} {tool.get('description') or ''}", _TEXT_WEIGHT),
            ):
                for token in tokenize(text):
                    bag[token] += weight
            counts.append(bag)
            lengths.append(sum(bag.values()))
            for token in bag:
                frequency[token] = frequency.get(token, 0) + 1
        mean = (sum(lengths) / len(lengths)) if lengths else 1.0
        return docs, counts, lengths, frequency, mean or 1.0

    def search(self, query: str, limit: int = DEFAULT_LIMIT) -> List[CatalogEntry]:
        """The actions that best match ``query`` (BM25 over name, tool, parameter names and description)."""
        if self._index is None:
            self._index = self._build_index()
        docs, counts, lengths, frequency, mean = self._index
        terms = list(dict.fromkeys(tokenize(query)))
        exact = str(query or "").strip().lower()
        total = len(docs)
        scored: List[Tuple[float, int]] = []
        for position, entry in enumerate(docs):
            bag, length = counts[position], lengths[position]
            score = 100.0 if exact and exact in (entry.name.lower(), entry.action_name.lower()) else 0.0
            for term in terms:
                best = 0.0
                for token, factor in _expansions(term, bag):
                    df = frequency.get(token, 0)
                    idf = math.log(1 + (total - df + 0.5) / (df + 0.5))
                    tf = bag[token]
                    weight = idf * tf * (_K1 + 1) / (tf + _K1 * (1 - _B + _B * length / mean))
                    best = max(best, weight * factor)
                score += best
            if score > 0:
                scored.append((score, position))
        scored.sort(key=lambda item: (-item[0], item[1]))
        # Hits far below the best are noise (a shared word): not returned, so never made callable.
        floor = scored[0][0] * _WEAK_HIT if scored else 0.0
        return [docs[position] for score, position in scored[: max(1, limit)] if score >= floor]

    def groups(self) -> List[Tuple[str, int]]:
        """``(tool label, actions)`` of the agent's tools that have actions waiting, in catalog order."""
        return _groups(self.entries.values())

    def run_search(self, query: Any, limit: Any = None) -> str:
        """The ``search_tools`` result for ``query``: the matches, made callable, as compact text."""
        try:
            count = int(limit) if limit is not None else DEFAULT_LIMIT
        except (TypeError, ValueError):
            count = DEFAULT_LIMIT
        count = min(max(count, 1), MAX_LIMIT)
        text = str(query or "").strip()
        if not text:
            return f"Error: query is required. {self._groups_line()}"
        found = self.search(text, count)
        if not found:
            return f'No tools match "{text}". Try other words. {self._groups_line()}'
        self._notes = []
        newly = set(self.activate([entry.name for entry in found]))
        lines = [f'{len(found)} tool(s) match "{text}"; call them directly now:']
        for entry in found:
            lines.append(self._summary(entry, newly_added=entry.name in newly))
        lines.extend(self._notes)
        self._notes = []
        return "\n".join(lines)

    def _groups_line(self) -> str:
        """One line naming the tools a search can reach."""
        groups = self.groups()
        return f"Searchable tools (actions): {_groups_text(groups)}." if groups else ""

    def _summary(self, entry: CatalogEntry, *, newly_added: bool) -> str:
        """One line on ``entry``: name, tool, description, parameters and what it returns."""
        function = entry.schema.get("function") or {}
        description = " ".join(str(function.get("description") or "").split())
        if len(description) > _DESCRIPTION_CHARS:
            description = description[: _DESCRIPTION_CHARS - 1].rstrip() + "…"
        line = f"- {entry.name}"
        if entry.label:
            line += f" ({entry.label})"
        if description:
            line += f": {description}" + ("" if description.endswith((".", "!", "?", "…")) else ".")
        line += f" Parameters: {parameter_summary(function.get('parameters'))}."
        returns = self._returns(entry)
        if returns:
            line += f" Returns: {returns}."
        if not newly_added:
            line += " (already available)"
        return line

    def _returns(self, entry: CatalogEntry) -> str:
        """A compact summary of what ``entry`` returns, or "" when unknown."""
        from docsgpt.agents.tools.action_contracts import action_contract

        tool = self._tools_dict.get(entry.tool_id)
        if not isinstance(tool, dict):
            return ""
        try:
            schema = action_contract(tool, entry.action_name).returns
        except Exception:
            logger.debug("reading the return schema of %s failed", entry.name, exc_info=True)
            return ""
        return returns_summary(schema) if schema else ""


def _expansions(term: str, bag: Mapping[str, float]) -> List[Tuple[str, float]]:
    """``(token, factor)`` in ``bag`` that ``term`` matches: itself fully, a longer word it starts at half."""
    found = [(term, 1.0)] if term in bag else []
    if len(term) >= 3:
        found.extend((token, _PREFIX_FACTOR) for token in bag if token != term and token.startswith(term))
    return found


def _type_text(schema: Any) -> str:
    """A short type of a parameter or return schema: ``string``, ``"a"|"b"``, ``array of integer``."""
    if not isinstance(schema, dict):
        return "any"
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        shown = "|".join(f'"{value}"' if isinstance(value, str) else str(value) for value in enum[:5])
        return shown + ("|…" if len(enum) > 5 else "")
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = "|".join(str(k) for k in kind)
    if kind == "array":
        return f"array of {_type_text(schema.get('items'))}"
    return str(kind or "any")


def parameter_summary(parameters: Any) -> str:
    """``name: type`` for each parameter, optional ones marked ``?``; ``none`` without any."""
    if not isinstance(parameters, dict):
        return "none"
    properties = parameters.get("properties") if isinstance(parameters.get("properties"), dict) else {}
    if not properties:
        return "none"
    required = set(parameters.get("required") or [])
    parts = [
        f"{name}{'' if name in required else '?'}: {_type_text(details)}"
        for name, details in list(properties.items())[:_PARAMS_SHOWN]
    ]
    if len(properties) > _PARAMS_SHOWN:
        parts.append(f"+{len(properties) - _PARAMS_SHOWN} more")
    return ", ".join(parts)


def returns_summary(schema: Any) -> str:
    """What a return schema describes, in a few words: ``object {id, title}``, ``array of object {id}``."""
    if not isinstance(schema, dict):
        return ""
    variants = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(variants, list) and variants:
        return " or ".join(filter(None, (returns_summary(v) for v in variants[:3])))
    kind = schema.get("type")
    if kind == "array":
        inner = returns_summary(schema.get("items"))
        return f"array of {inner}" if inner else "array"
    properties = schema.get("properties")
    if (kind == "object" or kind is None) and isinstance(properties, dict) and properties:
        keys = list(properties)[:_RETURN_KEYS_SHOWN]
        more = ", …" if len(properties) > _RETURN_KEYS_SHOWN else ""
        return f"object {{{', '.join(keys)}{more}}}"
    return _type_text(schema)


def _resolved(agent: Any) -> Tuple[bool, int]:
    """Whether tool search is on for ``agent`` and its threshold: the agent's config over the instance's."""
    enabled = bool(getattr(settings, "TOOL_SEARCH_ENABLED", True))
    threshold = int(getattr(settings, "TOOL_SEARCH_THRESHOLD", 30) or 30)
    override = getattr(agent, "tool_search_config", None)
    if override is not None:
        if getattr(override, "enabled", None) is not None:
            enabled = bool(override.enabled)
        if getattr(override, "threshold", None) is not None:
            threshold = int(override.threshold)
    return enabled, threshold


def called_in_history(chat_history: Any) -> Set[str]:
    """LLM names of the actions earlier turns of the conversation called, a script's calls included."""
    names: Set[str] = set()
    for turn in chat_history or []:
        if not isinstance(turn, dict):
            continue
        for call in turn.get("tool_calls") or []:
            if not isinstance(call, dict) or call.get("tool_name") in (None, "", "unknown"):
                continue
            name = call.get("action_name")
            if isinstance(name, str) and name:
                names.add(name)
            nested = call.get("script_actions")
            if isinstance(nested, list):
                names.update(n for n in nested if isinstance(n, str) and n)
    return names


def called_in_messages(messages: Any, pending: Any = None) -> Set[str]:
    """LLM names of the tool calls in a turn's messages and its paused calls."""
    names: Set[str] = set()
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = function.get("name") or call.get("name")
            if isinstance(name, str) and name:
                names.add(name)
    for call in pending or []:
        if isinstance(call, dict):
            name = call.get("llm_name") or call.get("name")
            if isinstance(name, str) and name:
                names.add(name)
    return names


def _catalog(tools_dict: Dict, schemas: List[Dict], mapping: Mapping[str, Any], called: Set[str]) -> List[CatalogEntry]:
    """An entry per prepared schema, marked core when it is never deferred."""
    entries: List[CatalogEntry] = []
    for schema in schemas:
        name = (schema.get("function") or {}).get("name") if isinstance(schema, dict) else None
        target = mapping.get(name) if isinstance(name, str) else None
        if not isinstance(target, tuple) or len(target) != 2:
            continue
        tool_id, action_name = str(target[0]), str(target[1])
        tool = tools_dict.get(tool_id) if isinstance(tools_dict.get(tool_id), dict) else {}
        core = tool_id in CORE_TOOL_IDS or bool(tool.get("client_side")) or name in called
        entries.append(
            CatalogEntry(
                name=name,
                tool_id=tool_id,
                action_name=action_name,
                tool_name=str(tool.get("name") or ""),
                label=tool_label(tool),
                schema=schema,
                core=core,
            )
        )
    return entries


def _saved(tools_dict: Dict, key: str) -> List[Any]:
    """A list the ``search_tools`` entry's config keeps under ``key``."""
    holder = tools_dict.get(SEARCH_TOOLS_TOOL_ID)
    config = holder.get("config") if isinstance(holder, dict) else None
    kept = config.get(key) if isinstance(config, dict) else None
    return kept if isinstance(kept, list) else []


def _activated(tools_dict: Dict) -> List[Tuple[str, str]]:
    """``(tool_id, action_name)`` made callable earlier in this turn, in that order."""
    kept = _saved(tools_dict, ACTIVATED)
    return [(str(p[0]), str(p[1])) for p in kept if isinstance(p, (list, tuple)) and len(p) == 2]


def _groups(entries: Iterable[CatalogEntry]) -> List[Tuple[str, int]]:
    """``(tool label, actions held back)`` per tool of the agent's own, in catalog order."""
    seen: Dict[str, int] = {}
    for entry in entries:
        if entry.core or entry.tool_id in CORE_TOOL_IDS:
            continue
        label = entry.label or entry.tool_name
        seen[label] = seen.get(label, 0) + 1
    return list(seen.items())


def _groups_text(groups: List[Tuple[str, int]]) -> str:
    """``GitHub (20), Notion (12)``, the first few groups and how many more."""
    shown = ", ".join(f"{label} ({count})" for label, count in groups[:_GROUPS_IN_DESCRIPTION])
    more = f", and {len(groups) - _GROUPS_IN_DESCRIPTION} more" if len(groups) > _GROUPS_IN_DESCRIPTION else ""
    return shown + more


def _search_description(groups: List[Tuple[str, int]], scripts: bool = False) -> str:
    """The ``search_tools`` description: what it does, which tools it reaches, and whether scripts can call them."""
    script_note = (
        f"Read-only tools it finds can also be combined in one Python script with {RUN_TOOL_SCRIPT}, which is "
        "offered once one is found. "
        if scripts
        else ""
    )
    return (
        "More tools are available than are listed here. Search them by what you need to do (a few words, "
        "e.g. 'create issue' or 'send message'); the matches become callable right away. Search before "
        f"saying a task can't be done. {script_note}Searchable tools (actions): {_groups_text(groups)}."
    )


def activate_called(executor: Any, name: Any) -> None:
    """Declare a held-back action the model called, whether the call then runs, pauses or is refused."""
    catalog = catalog_of(executor)
    if catalog is not None and isinstance(name, str):
        catalog.activate([name])


def prompt_named(template: Any, names: Iterable[str]) -> Set[str]:
    """The ``names`` a prompt template mentions: a compound name as a word, a one-word name only as code or a call."""
    if not isinstance(template, str) or not template:
        return set()
    words = set(_NAME_WORD.findall(template))
    found: Set[str] = set()
    for name in names:
        if name not in words:
            continue
        if _COMPOUND.search(name) or re.search(rf"`{re.escape(name)}`|(?<![\w-]){re.escape(name)}\s*\(", template):
            found.add(name)
    return found


def _named_by_action(prompt: Any, names: Iterable[Any], mapping: Mapping[str, Any]) -> Set[str]:
    """Names the executor renamed to tell tools apart (``search_pages`` twice), when the prompt names the action."""
    renamed: Dict[str, Set[str]] = {}
    for name in names:
        target = mapping.get(name) if isinstance(name, str) else None
        if isinstance(target, tuple) and len(target) == 2 and isinstance(target[1], str) and target[1] != name:
            renamed.setdefault(target[1], set()).add(name)
    found: Set[str] = set()
    for action in prompt_named(prompt, renamed):
        found |= renamed[action]
    return found


def prepare(
    agent: Any, tools_dict: Any, schemas: Any, called: Optional[Set[str]] = None, prompt: Optional[str] = None
) -> Any:
    """The tools the model gets this turn, decided once per ``tools_dict``: all, or the core and ``search_tools``."""
    executor = getattr(agent, "tool_executor", None)
    if executor is None:
        return schemas
    try:
        executor.tool_catalog = None
    except Exception:
        return schemas
    mapping = getattr(executor, "_name_to_tool", None)
    if not isinstance(schemas, list) or not isinstance(tools_dict, dict) or not isinstance(mapping, dict):
        return schemas
    # Decided once per turn, whose tools are this very dict.
    decided = getattr(agent, "_tool_search_tools", None) is tools_dict
    agent._tool_search_tools = tools_dict
    names = [(schema.get("function") or {}).get("name") for schema in schemas if isinstance(schema, dict)]
    # Named by the prompt template; a resume, built without it, reads the turn's from its entry.
    named = prompt_named(prompt, [n for n in names if isinstance(n, str)])
    named |= _named_by_action(prompt, names, mapping)
    named |= {n for n in _saved(tools_dict, NAMED) if isinstance(n, str)}
    called = set(called or ()) | called_in_history(getattr(agent, "chat_history", None)) | named
    entries = _catalog(tools_dict, schemas, mapping, called)
    if SEARCH_TOOLS_TOOL_ID not in tools_dict:
        if decided or not _should_defer(agent, entries, mapping, executor):
            executor.tool_catalog = ToolCatalog(entries, schemas, {entry.name for entry in entries}, tools_dict)
            schemas[:] = executor.tool_catalog.ordered(schemas)
            return schemas
        from docsgpt.agents import tool_scripts
        from docsgpt.agents.tools.search_tools import add_search_tools_tool

        try:
            scripts = tool_scripts.could_offer(agent, tools_dict, entries)
        except Exception:
            logger.debug("deciding whether scripts can call found tools failed", exc_info=True)
            scripts = False
        add_search_tools_tool(tools_dict, _search_description(_groups(entries), scripts))
        tools_dict[SEARCH_TOOLS_TOOL_ID]["config"][NAMED] = sorted(named)
        added = executor.append_tools_for_llm(tools_dict, [SEARCH_TOOLS_TOOL_ID])
        if not isinstance(added, list) or not added:
            tools_dict.pop(SEARCH_TOOLS_TOOL_ID, None)
            executor.tool_catalog = ToolCatalog(entries, schemas, {entry.name for entry in entries}, tools_dict)
            return schemas
        entries.extend(_catalog(tools_dict, added, mapping, called))
    by_target = {(entry.tool_id, entry.action_name): entry for entry in entries}
    activated = [by_target[pair] for pair in _activated(tools_dict) if pair in by_target]
    later = {entry.name for entry in activated}
    sent = [entry.schema for entry in entries if entry.core and entry.name not in later]
    sent.extend(entry.schema for entry in activated)
    active = {entry.name for entry in entries if entry.core} | later
    catalog = ToolCatalog(entries, sent, active, tools_dict)
    sent[:] = catalog.ordered(sent)
    executor.tool_catalog = catalog
    logger.info(
        "tool_search_deferred",
        extra={"sent": len(sent), "deferred": len(entries) - len(active), "catalog": len(entries)},
    )
    return sent


def settle_order(agent: Any) -> None:
    """Put the model's tool list in the turn's fixed order, in place, once the turn's tools are all added."""
    catalog = catalog_of(getattr(agent, "tool_executor", None))
    tools = getattr(agent, "tools", None)
    if catalog is None or not isinstance(tools, list) or tools is not catalog.sent:
        return
    tools[:] = catalog.ordered(tools)


def keep_decision(agent: Any, tools_dict: Any) -> None:
    """Make ``agent`` follow the choice a saved turn made: deferring with its ``search_tools`` entry, else not."""
    agent._tool_search_tools = tools_dict


def _should_defer(agent: Any, entries: List[CatalogEntry], mapping: Mapping[str, Any], executor: Any) -> bool:
    """Whether this turn holds back actions: on, over the threshold, something to hold back, and room for the tool."""
    enabled, threshold = _resolved(agent)
    if not enabled or SEARCH_TOOLS in mapping or not callable(getattr(executor, "append_tools_for_llm", None)):
        return False
    supports = getattr(agent, "_llm_supports_tools", None)
    if callable(supports) and not supports():
        return False
    own = [entry for entry in entries if entry.tool_id not in CORE_TOOL_IDS]
    if len(own) <= threshold:
        return False
    return any(not entry.core for entry in own)


def catalog_of(executor: Any) -> Optional[ToolCatalog]:
    """The executor's catalog for this turn, or None before an agent prepared its tools."""
    catalog = getattr(executor, "tool_catalog", None)
    return catalog if isinstance(catalog, ToolCatalog) else None
