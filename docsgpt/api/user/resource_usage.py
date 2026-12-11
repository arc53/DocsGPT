"""Which agents use a tool, prompt or source: the ``used_by`` field of the Workspace lists.

An agent uses a resource when running it would reach that resource:

- A classic agent (any ``agent_type`` but ``workflow``) through its own
  columns: ``agents.tools`` (a JSON list of tool ids, synthetic uuid5 ids of
  default and builtin tools included), ``agents.prompt_id``,
  ``agents.source_id`` and ``agents.extra_source_ids``. With no
  ``prompt_id``, ``agents.prompt_preset`` names the preset it runs
  (``creative`` or ``strict``), and NULL there too is ``default``.
- A workflow agent through the agent nodes of its workflow's current graph
  version (``workflows.current_graph_version``): their ``tools``,
  ``sources`` and ``folders`` lists and their saved prompt (``prompt_id``, a
  prompt id or a preset name). A node without ``prompt_id`` runs its own
  text and uses no prompt. A workflow agent's classic columns are ignored.

A source folder (kind ``folder``) is used by the classic agents that read it
live (``agents.knowledge_folder_ids``) and by workflow agent nodes naming it in
``folders``. A source is also used by those holders when one of their folders
(its subtree included) feeds it to them (``folder_knowledge.folder_source_ids``).

Only agents the caller can open are listed: their own, the ones a team
shares with them, and the agents of every team workspace they belong to
(narrowed further by a token's agent allowlist; a token without
``agents:read`` lists none). Each listed agent says whether the caller
may open its editor (``can_edit``, the agent action ``view``) and its
``status`` (``draft`` or ``published``). For a resource
the caller may delete (the owner, or an editor the owner let delete), the
agents they can't open (a teammate's) are counted in ``others`` instead, so
they know a delete would break them, and ``others_workflows`` says how many of
those are workflows; for any other resource both are always 0, so nothing is
revealed about agents outside the caller's reach.
"""

from __future__ import annotations

import logging
from typing import Iterable, Literal, Optional

from sqlalchemy import Connection, text

from docsgpt.api.user.resource_access import allowed_actions, settings_many, workspace_allowed_actions
from docsgpt.api.user.team_sharing import visible_with_access
from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.repositories.agents import STORED_PROMPT_PRESETS
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.workspaces.outside import team_policy
from docsgpt.workspaces.principal import PRINCIPAL_PREFIX, is_principal_id, principal_id, team_of_principal
from docsgpt.workspaces.roles import from_stored_role

logger = logging.getLogger(__name__)

UsageKind = Literal["tool", "prompt", "source", "folder"]

#: The ``used_by`` of a resource no agent uses. Compare against it; never mutate it.
EMPTY_USAGE: dict = {"agents": [], "others": 0, "others_workflows": 0}

#: The prompt preset an agent with no ``prompt_id`` and no ``prompt_preset`` runs with.
DEFAULT_PROMPT = "default"

#: Every preset an agent can run: the default and the stored ones.
PROMPT_PRESETS = frozenset({DEFAULT_PROMPT, *STORED_PROMPT_PRESETS})

# A classic agent is anything but a workflow agent.
_CLASSIC = "a.agent_type IS DISTINCT FROM 'workflow'"

# Agents the caller can open: their own, the ones a team shares with them, and
# their teams' own agents (owned by each team's principal).
_VISIBLE = (
    "(a.user_id = :user_id OR a.id = ANY(CAST(:visible AS uuid[])) "
    f"OR a.user_id IN (SELECT '{PRINCIPAL_PREFIX}' || m.team_id::text FROM team_members m "
    "WHERE m.user_id = :user_id))"
)

# Each query reads every agent that uses a resource the caller may delete
# (``:full``: hidden ones are counted in ``others``), but only the agents the
# caller can open for the rest (``:scoped``). ``{match}`` is the WHERE clause
# built by :func:`_match`; ``:ids`` is both lists together.
_CLASSIC_TOOLS_SQL = f"""
    SELECT a.id::text AS agent_id, a.name, a.user_id, a.agent_type, a.status, r.ref
    FROM agents a
    CROSS JOIN LATERAL jsonb_array_elements_text(
        CASE WHEN jsonb_typeof(a.tools) = 'array' THEN a.tools ELSE '[]'::jsonb END
    ) AS r(ref)
    WHERE {_CLASSIC} AND ({{match}})
      AND r.ref = ANY(CAST(:ids AS text[]))
"""
# Uses the GIN index on ``agents.tools`` (migration 0060).
_CLASSIC_TOOLS_MATCH = "a.tools ?| CAST({ids} AS text[])"

_CLASSIC_SOURCES_SQL = f"""
    SELECT a.id::text AS agent_id, a.name, a.user_id, a.agent_type, a.status, s.sid::text AS ref
    FROM agents a
    CROSS JOIN LATERAL unnest(array_append(a.extra_source_ids, a.source_id)) AS s(sid)
    WHERE {_CLASSIC} AND ({{match}})
      AND s.sid = ANY(CAST(:ids AS uuid[]))
"""
# Uses ``agents_source_id_idx`` and the GIN index on ``agents.extra_source_ids`` (migration 0060).
_CLASSIC_SOURCES_MATCH = "(a.source_id = ANY(CAST({ids} AS uuid[])) OR a.extra_source_ids && CAST({ids} AS uuid[]))"

# A source folder an agent reads live (``agents.knowledge_folder_ids``, migration 0064).
_CLASSIC_FOLDERS_SQL = f"""
    SELECT a.id::text AS agent_id, a.name, a.user_id, a.agent_type, a.status, f.fid::text AS ref
    FROM agents a
    CROSS JOIN LATERAL unnest(a.knowledge_folder_ids) AS f(fid)
    WHERE {_CLASSIC} AND ({{match}})
      AND f.fid = ANY(CAST(:ids AS uuid[]))
"""
# Uses the GIN index on ``agents.knowledge_folder_ids`` (migration 0064).
_CLASSIC_FOLDERS_MATCH = "a.knowledge_folder_ids && CAST({ids} AS uuid[])"

_CLASSIC_PROMPTS_SQL = f"""
    SELECT a.id::text AS agent_id, a.name, a.user_id, a.agent_type, a.status,
           COALESCE(a.prompt_id::text, a.prompt_preset, '{DEFAULT_PROMPT}') AS ref
    FROM agents a
    WHERE {_CLASSIC} AND ({{match}})
"""
_CLASSIC_PROMPTS_MATCH = "a.prompt_id = ANY(CAST({ids} AS uuid[]))"
# A preset has no owner, so only agents the caller can open ever count.
_PRESETS_MATCH = (
    f"(a.prompt_id IS NULL AND COALESCE(a.prompt_preset, '{DEFAULT_PROMPT}') = ANY(CAST(:presets AS text[])))"
)

# Agent nodes of each workflow agent's current graph version. The SQL function
# ``workflow_node_refs`` (migration 0060) reads a node's lower-case ids from
# ``config`` or, for graphs saved through the API, ``config.config``, like the
# engine reads them; a lone id is one ref (``_node_refs`` in the workflow routes).
# The match is that function on a constant key, the expression the GIN indexes
# ``workflow_nodes_tool_refs_gin_idx`` / ``workflow_nodes_source_refs_gin_idx`` hold.
# ``folders`` and ``prompt_id`` have no such index: their match reads the agent
# nodes of current versions, as a lone ``prompt_id`` is one ref.
_WORKFLOW_SQL = """
    SELECT a.id::text AS agent_id, a.name, a.user_id, a.agent_type, a.status, r.ref
    FROM workflow_nodes n
    JOIN workflows w ON w.id = n.workflow_id AND n.graph_version = w.current_graph_version
    JOIN agents a ON a.workflow_id = w.id
    CROSS JOIN LATERAL unnest(workflow_node_refs(n.config, '{key}')) AS r(ref)
    WHERE a.agent_type = 'workflow' AND n.node_type = 'agent' AND ({{match}})
      AND r.ref = ANY(CAST(:ids AS text[]))
"""
_WORKFLOW_MATCH = "workflow_node_refs(n.config, '{key}') && CAST({{ids}} AS text[])"

_WORKFLOW_KEY = {"tool": "tools", "source": "sources", "folder": "folders", "prompt": "prompt_id"}

# A preset a workflow node names: like an agent's preset, it has no owner, so
# only workflow agents the caller can open ever count.
_WORKFLOW_PRESETS_MATCH = "workflow_node_refs(n.config, 'prompt_id') && CAST(:presets AS text[])"

# The folders each source is filed in, with every folder above them in the
# same tree (a filing sits in its own user's folder): a holder naming any of
# them reads the source, if the folder feeds it (checked in Python).
_FOLDER_FED_UP = """
    WITH RECURSIVE up(sid, id, level) AS (
        SELECT fi.resource_id, fi.folder_id, 1 FROM folder_items fi
        WHERE fi.resource_type = 'source' AND fi.resource_id = ANY(CAST(:ids AS uuid[]))
        UNION
        SELECT u.sid, p.id, u.level + 1
        FROM up u JOIN folders c ON c.id = u.id JOIN folders p ON p.id = c.parent_id AND p.user_id = c.user_id
        WHERE u.level < 64
    )
"""
_FOLDER_FED_SQL = _FOLDER_FED_UP + f"""
    SELECT DISTINCT a.id::text AS agent_id, a.name, a.user_id, a.agent_type, a.status, u.sid::text AS ref,
           'agent' AS holder_type, a.id::text AS holder_id, u.id::text AS folder_id
    FROM up u JOIN agents a ON u.id = ANY(a.knowledge_folder_ids)
    WHERE {_CLASSIC} AND ({{match}})
    UNION
    SELECT a.id::text, a.name, a.user_id, a.agent_type, a.status, u.sid::text,
           'workflow', w.id::text, u.id::text
    FROM up u
    JOIN workflow_nodes n ON u.id::text = ANY(workflow_node_refs(n.config, 'folders'))
    JOIN workflows w ON w.id = n.workflow_id AND n.graph_version = w.current_graph_version
    JOIN agents a ON a.workflow_id = w.id
    WHERE a.agent_type = 'workflow' AND n.node_type = 'agent' AND ({{match}})
"""
_FOLDER_FED_MATCH = "u.sid = ANY(CAST({ids} AS uuid[]))"

# The workflows whose agent nodes read a candidate folder.
_WORKFLOWS_BY_ID_SQL = "SELECT * FROM workflows WHERE id = ANY(CAST(:ids AS uuid[]))"

# Installs migrated from Mongo (``scripts/db/backfill.py``) may still name a
# tool in ``agents.tools``, or a tool or source in a workflow node, by its
# ObjectId, which the runtime resolves through ``legacy_mongo_id``. The
# classic source columns are uuid and were mapped by the backfill.
_LEGACY_TABLE = {"tool": "user_tools", "source": "sources"}
_LEGACY_SQL = """
    SELECT id::text, legacy_mongo_id FROM {table}
    WHERE id = ANY(CAST(:ids AS uuid[])) AND legacy_mongo_id IS NOT NULL
"""


def empty_usage() -> dict:
    """A fresh ``used_by`` for a resource no agent uses.

    Returns:
        dict: ``{"agents": [], "others": 0, "others_workflows": 0}``.
    """
    return {"agents": [], "others": 0, "others_workflows": 0}


def is_in_use(usage: Optional[dict]) -> bool:
    """Whether a ``used_by`` names any agent, listed or counted in ``others``.

    Args:
        usage: A ``used_by`` value, or None.

    Returns:
        bool: True when some agent uses the resource.
    """
    return bool(usage) and (bool(usage.get("agents")) or usage.get("others", 0) > 0)


def attach_used_by(
    conn: Connection,
    user_id: str,
    kind: UsageKind,
    items: list[dict],
    *,
    deletable_ids: Iterable[str],
    agent_allowlist: Optional[set[str]] = None,
) -> list[dict]:
    """Set ``used_by`` on every listed item, from one :func:`used_by_many` call.

    ``used_by`` only informs the listing, so a failed read is logged and
    leaves it unset (unknown) rather than failing the listing; it runs in a
    savepoint, so the caller's transaction stays usable.

    Args:
        conn: An open connection.
        user_id: The caller.
        kind: ``tool``, ``prompt`` or ``source``.
        items: The rows of a listing, each with an ``id``; changed in place.
        deletable_ids: The ids among them the caller may delete (see :func:`deletable_ids_of`).
        agent_allowlist: A token's agent allowlist, or None.

    Returns:
        list[dict]: ``items``.
    """
    try:
        with conn.begin_nested():
            usage = used_by_many(
                conn, user_id, kind, [str(item["id"]) for item in items],
                deletable_ids=deletable_ids, agent_allowlist=agent_allowlist,
            )
    except Exception:  # noqa: BLE001 - the listing stands without it
        logger.exception("Could not read which agents use the %s listing's items", kind)
        return items
    for item in items:
        item["used_by"] = usage.get(str(item["id"])) or empty_usage()
    return items


def deletable_ids_of(items: Iterable[dict]) -> list[str]:
    """The ids of listed rows whose ``allowed_actions`` include ``delete``.

    Args:
        items: Listing rows carrying ``id`` and the access payload
            (``allowed_actions``); presets without it never count.

    Returns:
        list[str]: The ids the caller may delete.
    """
    return [str(item["id"]) for item in items if "delete" in (item.get("allowed_actions") or ())]


def deletable_row_ids(
    conn: Connection, user_id: str, kind: UsageKind, rows: Iterable[dict], team_shared: dict[str, str]
) -> list[str]:
    """The ids among raw resource rows the caller may delete, for listings without the access payload.

    Args:
        conn: An open connection.
        user_id: The caller.
        kind: ``tool``, ``prompt`` or ``source``.
        rows: Resource rows with ``id`` and ``user_id``.
        team_shared: ``resource_id -> strongest team access`` for the caller.

    Returns:
        list[str]: Owned ids, plus shared ids whose role and owner switches allow ``delete``.
    """
    owned: list[str] = []
    shared: list[str] = []
    for row in rows:
        (owned if str(row.get("user_id")) == str(user_id) else shared).append(str(row["id"]))
    if not shared:
        return owned
    switches = settings_many(conn, kind, shared)
    return owned + [
        rid for rid in shared
        if "delete" in allowed_actions(kind, team_shared.get(rid), switches.get(rid.lower()))
    ]


def _key(resource_id: str) -> str:
    """The form a resource id is matched in: a lower-case UUID, or the id as given."""
    value = str(resource_id).strip()
    return value.lower() if looks_like_uuid(value) else value


def _match(template: str, full_ids: list[str], scoped_ids: list[str], extra: Optional[str] = None) -> str:
    """The WHERE clause of a usage query: any agent for ``:full``, visible agents for ``:scoped``.

    Args:
        template: The match on one id list, with ``{ids}`` for the parameter.
        full_ids: Ids whose every agent is read (the caller may delete them).
        scoped_ids: Ids whose agents are read only when the caller can open them.
        extra: Another match that, like ``scoped_ids``, only reads visible agents.

    Returns:
        str: The clause, ``FALSE`` when there is nothing to match.
    """
    clauses = []
    if full_ids:
        clauses.append(template.format(ids=":full"))
    scoped = [template.format(ids=":scoped")] if scoped_ids else []
    if extra:
        scoped.append(extra)
    if scoped:
        clauses.append(f"({_VISIBLE} AND ({' OR '.join(scoped)}))")
    return " OR ".join(clauses) or "FALSE"


def _legacy_keys(conn: Connection, kind: UsageKind, uuid_ids: list[str]) -> dict[str, str]:
    """The Mongo ObjectIds the given tools or sources may still be named by.

    Args:
        conn: An open connection.
        kind: ``tool``, ``prompt`` or ``source``; prompts have none.
        uuid_ids: Lower-case resource UUIDs.

    Returns:
        dict[str, str]: ``legacy id -> UUID``, each ObjectId as stored and lower-cased
        (workflow node refs are matched lower-case).
    """
    table = _LEGACY_TABLE.get(kind)
    if table is None or not uuid_ids:
        return {}
    legacy: dict[str, str] = {}
    for rid, legacy_id in conn.execute(text(_LEGACY_SQL.format(table=table)), {"ids": uuid_ids}):
        value = str(legacy_id).strip()
        if value:
            legacy[value] = legacy[value.lower()] = rid.lower()
    return legacy


def _usage_rows(
    conn: Connection,
    kind: UsageKind,
    full_ids: list[str],
    scoped_ids: list[str],
    user_id: str,
    team_agents: list[str],
    presets: list[str],
    legacy: Optional[dict[str, str]] = None,
) -> list:
    """Every ``(agent_id, name, user_id, agent_type, status, ref)`` naming one of the ids.

    Any agent for ``full_ids``; only agents the caller can open for
    ``scoped_ids`` and ``presets``. ``legacy`` (ObjectId -> UUID) adds the
    ObjectIds of the ids to the text matches (tool lists and workflow node
    refs), each read as widely as its UUID; the uuid source columns never hold one.
    The agents of the caller's teams (owned by each team's principal) count as ones they can open.
    """
    params = {
        "full": full_ids,
        "scoped": scoped_ids,
        "ids": full_ids + scoped_ids,
        "presets": presets,
        "user_id": user_id,
        "visible": team_agents,
    }
    legacy = legacy or {}
    full_set = set(full_ids)
    full_text = full_ids + sorted(old for old, rid in legacy.items() if rid in full_set)
    scoped_text = scoped_ids + sorted(old for old, rid in legacy.items() if rid not in full_set)
    text_params = {**params, "full": full_text, "scoped": scoped_text, "ids": full_text + scoped_text}
    if kind == "prompt":
        if not (full_ids or scoped_ids or presets):
            return []
        where = _match(_CLASSIC_PROMPTS_MATCH, full_ids, scoped_ids, _PRESETS_MATCH if presets else None)
        rows = list(conn.execute(text(_CLASSIC_PROMPTS_SQL.format(match=where)), params))
        key = _WORKFLOW_KEY[kind]
        workflow_match = _match(
            _WORKFLOW_MATCH.format(key=key), full_ids, scoped_ids, _WORKFLOW_PRESETS_MATCH if presets else None,
        )
        rows.extend(conn.execute(
            text(_WORKFLOW_SQL.format(key=key).format(match=workflow_match)),
            {**params, "ids": full_ids + scoped_ids + presets},
        ).fetchall())
        return rows
    if not (full_ids or scoped_ids):
        return []
    classic_sql, classic_match = {
        "tool": (_CLASSIC_TOOLS_SQL, _CLASSIC_TOOLS_MATCH),
        "source": (_CLASSIC_SOURCES_SQL, _CLASSIC_SOURCES_MATCH),
        "folder": (_CLASSIC_FOLDERS_SQL, _CLASSIC_FOLDERS_MATCH),
    }[kind]
    classic_params = text_params if kind == "tool" else params
    rows = list(conn.execute(
        text(classic_sql.format(match=_match(classic_match, classic_params["full"], classic_params["scoped"]))),
        classic_params,
    ))
    key = _WORKFLOW_KEY[kind]
    workflow_match = _match(_WORKFLOW_MATCH.format(key=key), full_text, scoped_text)
    rows.extend(
        conn.execute(text(_WORKFLOW_SQL.format(key=key).format(match=workflow_match)), text_params).fetchall()
    )
    if kind == "source":
        rows.extend(_folder_fed_rows(conn, full_ids, scoped_ids, params))
    return rows


def _folder_fed_rows(conn: Connection, full_ids: list[str], scoped_ids: list[str], params: dict) -> list[tuple]:
    """The usage rows of sources an agent or workflow node reads through one of its knowledge folders.

    A filing under a holder's folder is a candidate; it counts only when the
    folder feeds that holder the source (``expand_folders``: the folder
    owner may use it, the teammate rules, no borrowed source on a holder
    with outside access).

    Args:
        conn: An open connection.
        full_ids: Source ids whose every agent is read.
        scoped_ids: Source ids whose agents are read only when the caller can open them.
        params: The query parameters of :func:`_usage_rows`.

    Returns:
        list[tuple]: ``(agent_id, name, user_id, agent_type, status, ref)`` rows.
    """
    from docsgpt.api.user.folder_knowledge import expand_folders_of_holders
    from docsgpt.storage.db.repositories.agents import AgentsRepository

    match = _match(_FOLDER_FED_MATCH, full_ids, scoped_ids)
    candidates = conn.execute(text(_FOLDER_FED_SQL.format(match=match)), params).fetchall()
    if not candidates:
        return []
    # Every holder, and what each of its candidate folders feeds it, read together: the holder rules
    # still apply holder by holder, but the rows and folder contents load once for the whole listing.
    folders_of: dict[tuple[str, str], list[str]] = {}
    for *_agent, holder_type, holder_id, folder_id in candidates:
        holder_folders = folders_of.setdefault((holder_type, holder_id), [])
        if folder_id not in holder_folders:
            holder_folders.append(folder_id)
    agent_ids = [hid for kind, hid in folders_of if kind == "agent"]
    workflow_ids = [hid for kind, hid in folders_of if kind == "workflow"]
    holders: dict[tuple[str, str], dict] = {
        ("agent", str(row["id"]).lower()): row for row in AgentsRepository(conn).list_by_ids(agent_ids)
    }
    if workflow_ids:
        for row in conn.execute(text(_WORKFLOWS_BY_ID_SQL), {"ids": workflow_ids}).fetchall():
            workflow = row_to_dict(row)
            holders[("workflow", str(workflow["id"]).lower())] = workflow
    present = [key for key in folders_of if key in holders]
    expanded = expand_folders_of_holders(conn, [(key[0], holders[key], folders_of[key]) for key in present])
    fed: dict[tuple[str, str, str], set[str]] = {
        (*key, folder_id): set(sources)
        for key, by_folder in zip(present, expanded)
        for folder_id, sources in by_folder.items()
    }
    rows: list[tuple] = []
    for agent_id, name, owner, agent_type, status, ref, holder_type, holder_id, folder_id in candidates:
        if ref.lower() in fed.get((holder_type, holder_id, folder_id), ()):
            rows.append((agent_id, name, owner, agent_type, status, ref))
    return rows


def _collect(
    conn: Connection,
    user_id: str,
    kind: UsageKind,
    resource_ids: Iterable[str],
    deletable_ids: Iterable[str],
    agent_allowlist: Optional[set[str]],
) -> tuple[dict[str, str], dict[str, dict[str, tuple[str, str, bool, str]]], dict[str, dict[str, str]]]:
    """Who uses each resource: the agents the caller can open, and the hidden ones of what they may delete.

    Returns:
        tuple: ``keys`` (each id given → its match key), ``listed`` (key →
        ``{agent_id: (name, agent_type, can_edit, status)}``) and ``hidden`` (key →
        ``{agent_id: agent_type}`` of the agents the caller can't open, for deletable keys only).
    """
    keys = {str(rid): _key(rid) for rid in resource_ids}
    wanted = set(keys.values())
    listed: dict[str, dict[str, tuple[str, str, bool, str]]] = {k: {} for k in wanted}
    hidden: dict[str, dict[str, str]] = {k: {} for k in wanted}
    deletable = {_key(rid) for rid in deletable_ids}
    uuid_ids = sorted(k for k in wanted if looks_like_uuid(k))
    presets = sorted(wanted & PROMPT_PRESETS) if kind == "prompt" else []
    if not uuid_ids and not presets:
        return keys, listed, hidden

    team_access = visible_with_access(conn, user_id, "agent")
    team_agents = sorted(team_access)
    # A team's own agents open by the caller's role in that team, not by a
    # grant; read only once a team's agent turns up, so a Personal list costs nothing more.
    roles_box: list[dict[str, Optional[str]]] = []

    def _team_role(owner: str) -> Optional[str]:
        if not is_principal_id(owner):
            return None
        if not roles_box:
            roles_box.append({
                principal_id(team_id): from_stored_role(role)
                for team_id, role in TeamMembersRepository(conn).roles_by_team(user_id).items()
            })
        return roles_box[0].get(owner)

    can_edit_by_owner: dict[str, bool] = {}

    def _can_edit(owner: str) -> bool:
        # The caller's role and the team's policy depend on the owner alone: worked out once per owner,
        # not once per agent and resource.
        if owner not in can_edit_by_owner:
            role = _team_role(owner)
            can_edit_by_owner[owner] = owner == user_id or (
                role is not None
                and "view" in workspace_allowed_actions(
                    "agent", role, policy=team_policy(conn, team_of_principal(owner))
                )
            )
        return can_edit_by_owner[owner]

    def _can_open(agent_id: str, owner: str) -> bool:
        if agent_allowlist is not None and agent_id not in agent_allowlist:
            return False
        return owner == user_id or agent_id in team_access or _team_role(owner) is not None

    shared_listed: set[str] = set()
    full_ids = [k for k in uuid_ids if k in deletable]
    scoped_ids = [k for k in uuid_ids if k not in deletable]
    legacy = _legacy_keys(conn, kind, uuid_ids)
    rows = _usage_rows(conn, kind, full_ids, scoped_ids, user_id, team_agents, presets, legacy)
    for agent_id, name, owner, agent_type, status, ref in rows:
        ref_key = _key(ref)
        ref_key = legacy.get(ref_key, ref_key)
        if ref_key not in wanted:
            continue
        if _can_open(agent_id, owner):
            listed[ref_key][agent_id] = (name, agent_type or "classic", _can_edit(owner), status)
            if owner != user_id and _team_role(owner) is None:
                shared_listed.add(agent_id)
        elif ref_key in deletable:
            hidden[ref_key][agent_id] = agent_type or "classic"
    if shared_listed:
        # A team agent opens in its editor when the caller's role there may ``view`` it.
        switches = settings_many(conn, "agent", shared_listed)
        editable = {
            agent_id for agent_id in shared_listed
            if "view" in allowed_actions("agent", team_access.get(agent_id), switches.get(agent_id))
        }
        for agents in listed.values():
            for agent_id, (name, agent_type, can_edit, status) in agents.items():
                if agent_id in editable:
                    agents[agent_id] = (name, agent_type, True, status)
    return keys, listed, hidden


def _usage(listed: dict[str, tuple[str, str, bool, str]], hidden: dict[str, str]) -> dict:
    """A ``used_by`` from the agents listed and the hidden agents' kinds, agents sorted by name."""
    agents = sorted(listed.items(), key=lambda item: ((item[1][0] or "").casefold(), item[0]))
    hidden_types = [agent_type for agent_id, agent_type in hidden.items() if agent_id not in listed]
    return {
        "agents": [
            {"id": agent_id, "name": name, "agent_type": agent_type, "can_edit": can_edit, "status": status}
            for agent_id, (name, agent_type, can_edit, status) in agents
        ],
        "others": len(hidden_types),
        "others_workflows": hidden_types.count("workflow"),
    }


def used_by_many(
    conn: Connection,
    user_id: str,
    kind: UsageKind,
    resource_ids: Iterable[str],
    *,
    deletable_ids: Iterable[str],
    agent_allowlist: Optional[set[str]] = None,
) -> dict[str, dict]:
    """Map each resource id to the agents that use it, in a fixed number of queries.

    Args:
        conn: An open connection.
        user_id: The caller.
        kind: ``tool``, ``prompt`` or ``source``.
        resource_ids: The ids on the list being built. Prompt presets go in by
            name (``default``, ``creative``, ``strict``); the synthetic ids of
            default and builtin tools match like any other tool id.
        deletable_ids: Which of ``resource_ids`` the caller may delete; only
            those get an ``others`` count (and ``others_workflows``, how many of them are workflows).
        agent_allowlist: A token's agent allowlist (canonical ids), or None.
            Agents outside it are treated as ones the caller can't open.

    Returns:
        dict[str, dict]: ``{resource_id: {"agents": [{"id", "name", "agent_type", "can_edit", "status"}],
        "others": n, "others_workflows": n}}``
        for every id given, agents sorted by name.
    """
    keys, listed, hidden = _collect(conn, user_id, kind, resource_ids, deletable_ids, agent_allowlist)
    return {rid: _usage(listed[key], hidden[key]) for rid, key in keys.items()}
