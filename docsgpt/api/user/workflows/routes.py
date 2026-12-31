"""Workflow management routes."""

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from flask import Response, current_app, jsonify, make_response, request
from flask_restx import Namespace, Resource
from sqlalchemy import text as sql_text

from docsgpt.agents.workflows.limits import overlong_path, same_path_inputs
from docsgpt.agents.workflows.schemas import (
    AI_DECISION_MAX_BRANCHES,
    AI_DECISION_NO_MATCH,
    ASK_FIELD_TYPES,
    ASK_MODES,
    ASK_PERSON_MAX_ANSWERS,
    ASK_PERSON_RESERVED_KEYS,
    ASK_ROLES,
    DEFAULT_WAIT,
    LOOP_BODY_NODE_TYPES,
    LOOP_RESERVED_VARIABLES,
    NO_ANSWER_HANDLE,
    NodeType,
    STREAM_OUTPUT_VALUES,
    WAIT_SECONDS,
    branch_key,
    parent_id_of,
)
from docsgpt.agents.workflows.retry import validate_retry_config
from docsgpt.agents.workflows.cel_evaluator import (
    CelEvaluationError,
    validate_cel_expression,
)
from docsgpt.api.pat.rules import missing_scope_response
from docsgpt.api.user import resource_access
from docsgpt.api.user.resource_access import (
    AccessDenied,
    SponsorPlan,
    best_effort,
    borrowed_refs,
    borrowed_refusal,
    cached_resolves,
    holder_has_outside_access,
    named_ref_keys,
    parse_confirmations,
    plan_sponsors,
    ref_attachable,
    resolve,
    resource_states,
    sponsor_audience,
    sponsor_details,
    sponsor_refusal,
)
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.workflow_edges import WorkflowEdgesRepository
from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.context import WorkspaceError, current_workspace, require_workspace_role
from docsgpt.workspaces.locks import lock_owner_items
from docsgpt.workspaces.outside import team_policy
from docsgpt.workspaces.principal import is_principal_id, team_of_principal
from docsgpt.workspaces.roles import team_role_for
from docsgpt.core.json_schema_utils import (
    JsonSchemaValidationError,
    normalize_json_schema_payload,
)
from docsgpt.core.model_utils import get_model_capabilities
from docsgpt.core.settings import settings
from docsgpt.api.user.utils import (
    error_response,
    get_user_id,
    require_auth,
    require_fields,
    success_response,
)

workflows_ns = Namespace("workflows", path="/api")


def _workflow_error_response(message: str, err: Exception):
    current_app.logger.error(f"{message}: {err}", exc_info=True)
    return error_response(message)


def _resolve_workflow(repo: WorkflowsRepository, workflow_id: str, user_id: str):
    """Resolve a workflow by UUID or legacy Mongo id, scoped to user."""
    if not workflow_id:
        return None
    if looks_like_uuid(workflow_id):
        row = repo.get(workflow_id, user_id)
        if row is not None:
            return row
    return repo.get_by_legacy_id(workflow_id, user_id)


def _workflow_access(conn, workflow_id: str, user_id: str, action: str):
    """Resolve a workflow the caller may ``action``, and the id to act as.

    The caller's own workflow is always theirs. Otherwise access comes from
    an agent of the workflow's owner that uses it: ``view`` to read it,
    ``edit`` to change it, ``delete`` to remove it (checked on that agent).

    Args:
        conn: Open database connection.
        workflow_id: Workflow UUID or legacy id.
        user_id: The caller.
        action: Agent action required (``view``, ``edit`` or ``delete``).

    Returns:
        ``(workflow, acting_user_id)``.

    Raises:
        AccessDenied: 404 when not visible, 403 when the role can't ``action``.
    """
    repo = WorkflowsRepository(conn)
    own = _resolve_workflow(repo, workflow_id, user_id)
    if own is not None:
        return own, user_id
    if not looks_like_uuid(str(workflow_id)):
        raise AccessDenied(404, "Workflow not found")
    workflow = repo.get_by_id(str(workflow_id))
    if workflow is None:
        raise AccessDenied(404, "Workflow not found")
    if is_principal_id(workflow.get("user_id")):
        # A team's workflow, with or without an agent on it, answers from the
        # caller's team role, the same as the team's agents.
        role = None if is_principal_id(user_id) else team_role_for(
            conn, user_id, team_of_principal(workflow["user_id"])
        )
        if role is None:
            raise AccessDenied(404, "Workflow not found")
        team_id = team_of_principal(workflow["user_id"])
        if action not in resource_access.workspace_allowed_actions("agent", role, policy=team_policy(conn, team_id)):
            raise AccessDenied(403, "Your access to this item doesn't allow that")
        return workflow, workflow["user_id"]
    agent_ids = conn.execute(
        sql_text(
            "SELECT id FROM agents WHERE workflow_id = CAST(:wid AS uuid) AND user_id = :owner"
        ),
        {"wid": str(workflow["id"]), "owner": workflow["user_id"]},
    ).scalars().all()
    visible = False
    for agent_id in agent_ids:
        ra = resolve(conn, "agent", str(agent_id), user_id)
        if ra is None:
            continue
        visible = True
        if ra.can(action):
            return workflow, ra.owner_id
    if not visible:
        raise AccessDenied(404, "Workflow not found")
    raise AccessDenied(403, "Your access to this item doesn't allow that")


def _node_refs(nodes: List[Dict]) -> List[Tuple[str, str]]:
    """The ``(type, id)`` tools, sources and saved prompts a workflow's agent nodes reference.

    A node's prompt (``prompt_id``) is a ref like an agent's: a preset name
    counts too, and the checks that take these pairs pass presets as nobody's.

    Args:
        nodes: Nodes as the builder sends them (config under ``data`` or
            ``data.config``, like the engine reads it).

    Returns:
        list: ``("tool", id)``, ``("source", id)`` and ``("prompt", id)`` pairs, node by node.
    """
    refs: List[Tuple[str, str]] = []
    for node in nodes or []:
        if not isinstance(node, dict) or node.get("type") != "agent":
            continue
        data = node.get("data") or {}
        cfg = data.get("config") if isinstance(data.get("config"), dict) else data
        for resource_type, key in (("tool", "tools"), ("source", "sources")):
            values = cfg.get(key) or []
            if isinstance(values, (str, int)):
                values = [values]
            refs.extend((resource_type, str(v)) for v in values if v)
        prompt_id = cfg.get("prompt_id")
        if isinstance(prompt_id, str) and prompt_id.strip():
            refs.append(("prompt", prompt_id.strip()))
    return refs


def _node_folder_refs(nodes: List[Dict]) -> List[str]:
    """The knowledge folders a workflow's agent nodes read (``config.folders``), lower-case, each once.

    Kept apart from :func:`_node_refs`: a folder reads as its owner's filing,
    so it never needs a sponsor and has no run state of its own.

    Args:
        nodes: Nodes in builder shape.

    Returns:
        list: Folder ids, in node order.
    """
    out: List[str] = []
    for node in nodes or []:
        if not isinstance(node, dict) or node.get("type") != "agent":
            continue
        data = node.get("data") or {}
        cfg = data.get("config") if isinstance(data.get("config"), dict) else data
        values = cfg.get("folders") or []
        if isinstance(values, (str, int)):
            values = [values]
        for value in values:
            key = str(value).strip().lower() if value else ""
            if key and key not in out:
                out.append(key)
    return out


def _node_ref_details(
    nodes: List[Dict],
    visible: Optional[Set[str]] = None,
    viewer: Optional[str] = None,
    workflow: Optional[Dict] = None,
) -> Dict[str, List[Dict]]:
    """Names of the tools, sources and saved prompts the graph's agent nodes reference.

    Looked up by id whoever owns them, so an editor's node pickers can show
    (and remove) the owner's private tools, sources and prompts. Builtin tool
    ids and prompt presets always resolve; any other id only when its
    ``"<type>:<id>"`` key is in ``visible`` (see ``resource_access.named_ref_keys``),
    so a node naming someone else's resource never reveals its name.

    Knowledge folders (``config.folders``) are named whoever owns them, as on
    an agent (``folder_knowledge.folder_details``).

    Args:
        nodes: Nodes in builder shape.
        visible: Keys whose names may be read; None allows every id.
        viewer: Who reads the folder details (``owner_id`` and ``owner_name`` name other owners).
        workflow: The workflow row the nodes belong to (a teammate's folder stops with their edit access).

    Returns:
        dict: ``tools`` as ``[{id, name, display_name}]``, ``sources`` and
        ``prompts`` as ``[{id, name}]`` (a preset by its label, a deleted prompt
        with ``name`` None) and ``folders`` as
        ``[{id, name, owner_id?, owner_name?, source_count}]``, each id once.
    """
    from docsgpt.agents.default_tools import is_synthesized_tool_id
    from docsgpt.api.user.base import (
        is_prompt_preset,
        resolve_prompt_details,
        resolve_source_details,
        resolve_tool_details,
    )

    def _nobodys(resource_type: str, resource_id: str) -> bool:
        if resource_type == "tool":
            return is_synthesized_tool_id(resource_id)
        return resource_type == "prompt" and is_prompt_preset(resource_id)

    buckets: Dict[str, List[str]] = {"tool": [], "source": [], "prompt": []}
    for resource_type, resource_id in _node_refs(nodes):
        if (
            visible is not None
            and not _nobodys(resource_type, resource_id)
            and f"{resource_type}:{resource_id.lower()}" not in visible
        ):
            continue
        bucket = buckets[resource_type]
        if resource_id not in bucket:
            bucket.append(resource_id)
    from docsgpt.api.user.folder_knowledge import resolve_folder_details

    return {
        "tools": resolve_tool_details(buckets["tool"]),
        "sources": resolve_source_details(buckets["source"]),
        "prompts": resolve_prompt_details(buckets["prompt"]),
        "folders": resolve_folder_details(
            _node_folder_refs(nodes), viewer, "workflow" if workflow else None, workflow
        ),
    }


def _new_node_ref_denied(
    conn, previous_nodes: List[Dict], new_nodes: List[Dict], caller: str, owner_id: Optional[str] = None
) -> Optional[AccessDenied]:
    """403 for the first node tool, source or prompt ``caller`` newly adds but can't use.

    A workflow runs as its owner, so an editor saving the owner's graph must
    not reference the owner's private tools, sources or prompts: the caller's
    own access counts (``use_in_own`` for a tool, ``use`` for a source or a
    prompt), not the owner's. Prompt presets pass. The owner's own saves are checked the same way, so no graph
    names a resource its owner never could use. Refs already in the stored
    graph stay, like an agent's.

    Args:
        conn: Open database connection.
        previous_nodes: The stored graph's nodes, in builder shape (empty
            when creating the workflow).
        new_nodes: The nodes being saved.
        caller: The user saving, owner or editor.
        owner_id: The workflow's owner; a team's principal attaches the team's own folders.

    Returns:
        An :class:`AccessDenied` to return, or None when every new ref is fine.
    """
    existing = set(_node_refs(previous_nodes))
    for resource_type, resource_id in _node_refs(new_nodes):
        if (resource_type, resource_id) in existing:
            continue
        if not ref_attachable(conn, resource_type, resource_id, caller):
            return AccessDenied(403, f"{resource_type.capitalize()} not accessible")
    # A knowledge folder reads as its owner's filing: only its owner attaches it.
    from docsgpt.api.user.folder_knowledge import unattachable_folder

    if unattachable_folder(
        conn, _node_folder_refs(new_nodes), caller, _node_folder_refs(previous_nodes), holder_owner=owner_id,
    ):
        return AccessDenied(403, "Folder not accessible")
    return None


class GraphRefused(AccessDenied):
    """A refused graph save that answers with its own JSON body (a workspace mismatch)."""

    def __init__(self, body: Dict, status: int) -> None:
        super().__init__(status, body["message"])
        self.body = body


def workspace_graph_refusal(
    conn, owner_id: Optional[str], previous_nodes: List[Dict], new_nodes: List[Dict], caller: str
) -> Optional[GraphRefused]:
    """400 ``workspace_mismatch`` for node refs a team's workflow may not hold, or None.

    A team's workflow runs as the team's principal, so a node may name only the
    team's own sources, tools and folders (builtin tools always pass). Only
    refs the save adds are judged, as for the other node checks; a personal
    workflow is never judged here.

    Args:
        conn: Open database connection.
        owner_id: The workflow's owner.
        previous_nodes: The stored graph's nodes (empty when creating it).
        new_nodes: The nodes being saved.
        caller: The user saving (names in the refusal follow what they can reach).

    Returns:
        The refusal, or None.
    """
    if not is_principal_id(owner_id):
        return None
    before = set(_node_refs(previous_nodes)) | {("folder", f) for f in _node_folder_refs(previous_nodes)}
    added = [
        ref for ref in _node_refs(new_nodes) + [("folder", f) for f in _node_folder_refs(new_nodes)]
        if ref not in before
    ]
    bad = resource_access.workspace_mismatches(conn, owner_id, added)
    if not bad:
        return None
    body, status = resource_access.workspace_mismatch_refusal(conn, bad, caller)
    return GraphRefused(body, status)


def _denied(err: AccessDenied):
    """403/404 in this module's ``error`` shape, plus the shared ``message`` key; a :class:`GraphRefused` keeps its
    own body."""
    body = getattr(err, "body", None)
    if body is not None:
        return make_response(jsonify(body), err.status)
    return make_response(
        jsonify({"success": False, "error": err.message, "message": err.message}), err.status
    )


def _write_graph(
    conn,
    pg_workflow_id: str,
    graph_version: int,
    nodes_data: List[Dict],
    edges_data: List[Dict],
) -> List[Dict]:
    """Bulk-create nodes + edges for one graph version. Uses ON CONFLICT upsert.

    Edges arrive with source/target as user-provided node-id strings. We
    insert nodes first, capture their ``node_id → UUID`` map, then
    translate edges before insertion. Edges referencing missing nodes are
    dropped with a warning.
    """
    nodes_repo = WorkflowNodesRepository(conn)
    edges_repo = WorkflowEdgesRepository(conn)

    if nodes_data:
        created_nodes = nodes_repo.bulk_create(
            pg_workflow_id, graph_version,
            [
                {
                    "node_id": n["id"],
                    "node_type": n["type"],
                    "title": n.get("title", ""),
                    "description": n.get("description", ""),
                    "position": n.get("position", {"x": 0, "y": 0}),
                    "config": n.get("data", {}),
                }
                for n in nodes_data
            ],
        )
        node_uuid_by_str = {n["node_id"]: n["id"] for n in created_nodes}
    else:
        created_nodes = []
        node_uuid_by_str = {}

    if edges_data:
        translated_edges: List[Dict] = []
        for e in edges_data:
            src = e.get("source")
            tgt = e.get("target")
            from_uuid = node_uuid_by_str.get(src)
            to_uuid = node_uuid_by_str.get(tgt)
            if not from_uuid or not to_uuid:
                current_app.logger.warning(
                    "Workflow graph write: dropping edge %s; node refs unresolved "
                    "(source=%s, target=%s)",
                    e.get("id"), src, tgt,
                )
                continue
            translated_edges.append({
                "edge_id": e["id"],
                "from_node_id": from_uuid,
                "to_node_id": to_uuid,
                "source_handle": e.get("sourceHandle"),
                "target_handle": e.get("targetHandle"),
            })
        if translated_edges:
            edges_repo.bulk_create(
                pg_workflow_id, graph_version, translated_edges,
            )

    return created_nodes


#: Node types a stored graph may hold (``schemas.NodeType``).
GRAPH_NODE_TYPES = frozenset(t.value for t in NodeType)


def workflow_graph_shape_errors(nodes: Any, edges: Any) -> List[str]:
    """Why a graph can't be stored, or ``[]``: the checks a draft gets.

    A draft may be unfinished (no end node, an unconnected agent), but it
    must be a graph the builder can load and the store can write: node
    objects with a unique string ``id``, a known ``type``, object (or
    absent) ``position``, ``data`` and ``data.config``, and a text (or
    absent) ``title`` and ``description``; edge objects with a unique string
    ``id``, string ``source`` and ``target``, and text (or absent) handles.

    Args:
        nodes: The ``nodes`` value as sent.
        edges: The ``edges`` value as sent.

    Returns:
        list[str]: The errors, empty when the shape is fine.
    """
    if not isinstance(nodes, list):
        return ["Workflow nodes must be a list"]
    if not isinstance(edges, list):
        return ["Workflow edges must be a list"]
    errors: List[str] = []
    seen: Set[str] = set()
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            errors.append(f"Node {index + 1} must be an object")
            continue
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id.strip():
            errors.append(f"Node {index + 1} needs an id")
            continue
        if node_id in seen:
            errors.append(f"Duplicate node id: {node_id}")
        seen.add(node_id)
        node_type = node.get("type")
        if not isinstance(node_type, str) or node_type not in GRAPH_NODE_TYPES:
            errors.append(f"Node {node_id} has an unknown type: {node_type}")
        for key in ("position", "data"):
            if node.get(key) is not None and not isinstance(node.get(key), dict):
                errors.append(f"Node {node_id} {key} must be an object")
        data = node.get("data")
        if isinstance(data, dict) and data.get("config") is not None and not isinstance(data["config"], dict):
            # The engine reads a node's settings from ``data.config`` when present.
            errors.append(f"Node {node_id} config must be an object")
        elif node_type == "agent" and isinstance(data, dict):
            settings_ = data["config"] if isinstance(data.get("config"), dict) else data
            folders = settings_.get("folders")
            if folders is not None and (
                not isinstance(folders, list) or not all(isinstance(f, str) and looks_like_uuid(f) for f in folders)
            ):
                errors.append(f"Node {node_id} folders must be a list of folder ids")
            prompt_id = settings_.get("prompt_id")
            if prompt_id is not None and not isinstance(prompt_id, str):
                errors.append(f"Node {node_id} prompt_id must be a prompt id or a preset name")
        for key in ("title", "description"):
            if node.get(key) is not None and not isinstance(node.get(key), str):
                errors.append(f"Node {node_id} {key} must be text")
    seen_edges: Set[str] = set()
    for index, edge in enumerate(edges):
        if not isinstance(edge, dict) or not all(
            isinstance(edge.get(key), str) and edge.get(key) for key in ("id", "source", "target")
        ):
            errors.append(f"Edge {index + 1} needs an id, a source and a target")
            continue
        edge_id = edge["id"]
        if edge_id in seen_edges:
            errors.append(f"Duplicate edge id: {edge_id}")
        seen_edges.add(edge_id)
        for key in ("sourceHandle", "targetHandle"):
            if edge.get(key) is not None and not isinstance(edge.get(key), str):
                errors.append(f"Edge {edge_id} {key} must be text")
    return errors


def parse_workflow_graph(raw: Any) -> Tuple[Optional[Dict], Optional[str]]:
    """The ``workflow_graph`` of an agent save: an object, or its JSON text from a form.

    Args:
        raw: The request value.

    Returns:
        ``(graph, error)``: ``graph`` has ``nodes``, ``edges`` (default
        ``[]``) and ``retry_defaults`` only when it was sent.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None, "workflow_graph must be a JSON object"
    if not isinstance(raw, dict):
        return None, "workflow_graph must be a JSON object"
    graph: Dict[str, Any] = {"nodes": raw.get("nodes"), "edges": raw.get("edges", [])}
    if "retry_defaults" in raw:
        graph["retry_defaults"] = raw.get("retry_defaults")
    return graph, None


def workflow_graph_errors(
    graph: Dict,
    *,
    draft: bool,
    user_id: Optional[str],
    editor_id: Optional[str] = None,
    ask_scope: bool = True,
    stored_nodes: Optional[List[Dict]] = None,
    stored_edges: Optional[List[Dict]] = None,
    path_limit: bool = True,
) -> List[str]:
    """Why a graph can't be saved: the shape for a draft, the full validation to publish.

    A draft also checks that the people its Ask a Person steps name are in the team: publishing exempts
    every name the stored graph holds, so each one must have been checked when it was named.

    Args:
        graph: ``{nodes, edges, retry_defaults?}``.
        draft: True to check the shape and the people named only.
        user_id: Whose models the nodes run with (the owner).
        editor_id: A team editor saving the owner's graph, if any.
        ask_scope: False when ``user_id`` is not yet the owner: the caller then runs
            :func:`ask_person_scope_errors` once it knows the owner.
        stored_nodes: The graph's nodes as stored before this save, when it replaces one.
        stored_edges: The stored edges, only when something already runs the stored graph
            (:func:`validate_workflow_structure`).
        path_limit: False to leave out the visit limit (:func:`validate_workflow_structure`).

    Returns:
        list[str]: The errors, empty when the graph may be saved.
    """
    errors = workflow_graph_shape_errors(graph.get("nodes"), graph.get("edges"))
    if not errors and not draft:
        errors = validate_workflow_structure(
            graph["nodes"], graph["edges"], user_id=user_id, editor_id=editor_id, ask_scope=ask_scope,
            stored_nodes=stored_nodes, stored_edges=stored_edges, path_limit=path_limit,
        )
    elif not errors and ask_scope:
        errors = ask_person_scope_errors(graph["nodes"], user_id, stored=stored_nodes, named_only=True)
    retry_error = retry_config_error(graph.get("retry_defaults"))
    if retry_error:
        errors.append(f"Workflow retry defaults {retry_error}")
    if not errors:
        _warm_decision_model(graph.get("nodes"))
    return errors


def path_warnings(graph: Dict) -> List[str]:
    """What to tell the caller of a save that passed validation but kept a path over the visit limit.

    Args:
        graph: The saved graph.

    Returns:
        list[str]: The path to shorten, or nothing when every path fits.
    """
    path = overlong_path(graph["nodes"], graph["edges"])
    return [path.message()] if path else []


def _warm_decision_model(nodes: Any) -> None:
    """Start loading the decision model when a graph holds an AI decision, so its first run doesn't wait on it."""
    for node in nodes if isinstance(nodes, list) else []:
        data = node.get("data") if isinstance(node, dict) else None
        config = data.get("config", data) if isinstance(data, dict) else None
        if node.get("type") == "condition" and isinstance(config, dict) and config.get("mode") == "ai":
            from docsgpt import decisions

            decisions.warm()
            return


def stored_graph(conn, workflow: Dict) -> Tuple[List[Dict], List[Dict]]:
    """The current graph version's nodes and edges in builder shape.

    Args:
        conn: Open database connection.
        workflow: The workflow row.

    Returns:
        ``(nodes, edges)``.
    """
    wid = str(workflow["id"])
    version = get_workflow_graph_version(workflow)
    edges = [serialize_edge(e) for e in WorkflowEdgesRepository(conn).find_by_version(wid, version)]
    return stored_nodes(conn, workflow), edges


def stored_nodes(conn, workflow: Optional[Dict]) -> List[Dict]:
    """The current graph version's nodes in builder shape.

    Args:
        conn: Open database connection.
        workflow: The workflow row, or None (no nodes).

    Returns:
        list: The nodes.
    """
    if not workflow:
        return []
    wid = str(workflow["id"])
    version = get_workflow_graph_version(workflow)
    return [serialize_node(n) for n in WorkflowNodesRepository(conn).find_by_version(wid, version)]


@dataclass
class GraphSave:
    """A graph save that passed the node ref gate, ready to write.

    Attributes:
        workflow: The workflow row before the save; None to create one.
        graph: ``{nodes, edges, retry_defaults?}``, agent node schemas normalized.
        plan: The workflow's sponsor plan; refuse the save when
            ``sponsor_refusal`` says so.
    """

    workflow: Optional[Dict]
    graph: Dict
    plan: SponsorPlan


def plan_graph_save(
    conn,
    workflow: Optional[Dict],
    owner_id: str,
    caller: str,
    graph: Dict,
    confirmed: Set[str],
    confirmed_folders: Set[str] = frozenset(),
) -> "GraphSave | AccessDenied":
    """Check a graph save without writing anything: the node ref gate, then the sponsor plan.

    The one path for POST/PUT /api/workflows and an agent save with an
    inline ``workflow_graph``. A stored workflow is read again holding its
    row lock, so a save that overlaps another builds on the version that
    one wrote rather than writing into it.

    Args:
        conn: Open database connection.
        workflow: The workflow row, or None when the save creates it.
        owner_id: The workflow's owner (who it runs as).
        caller: The user saving, owner or editor.
        graph: A graph that passed :func:`workflow_graph_errors`.
        confirmed: ``confirm_sponsor`` keys.
        confirmed_folders: Folder ids the caller confirmed
            (``folder_knowledge.folder_confirmations``).

    Returns:
        The :class:`GraphSave`, or the :class:`AccessDenied` to answer with.
    """
    team_items = connection_tools = False
    if workflow is not None:
        # Lazy: graph_checks imports this module.
        from docsgpt.api.user.agents.graph_checks import node_team_connection_tools, workflow_team_refs

        # An import locks the agent before the graph. Even a private draft save
        # touches them in the opposite order, so serialize both with moves first.
        lock_owner_items(conn, owner_id)
        workflow = WorkflowsRepository(conn).get_for_update(str(workflow["id"]))
        if workflow is None or workflow["user_id"] != owner_id:
            return AccessDenied(404, "Workflow not found")
        # Another team's item on a node is checked below against who the workflow's agents are shared with;
        # a share made at the same time takes the same lock.
        team_items = bool(workflow_team_refs(conn, workflow, owner_id, graph["nodes"]))
        # A tool on a team's account is checked below against who the workflow's agents reach.
        connection_tools = bool(node_team_connection_tools(conn, graph["nodes"]))
    nodes = normalize_agent_node_json_schemas(graph["nodes"])
    previous_nodes = stored_graph(conn, workflow)[0] if workflow is not None else []
    # A team's workflow holds only the team's own items.
    mismatch = workspace_graph_refusal(conn, owner_id, previous_nodes, nodes, caller)
    if mismatch is not None:
        return mismatch
    # Every newly referenced node tool or source must be one the caller may
    # use, the owner included.
    denied = _new_node_ref_denied(conn, previous_nodes, nodes, caller, owner_id)
    if denied is not None:
        return denied
    # A team's item reaches only people who already reach it: none is added to
    # a graph whose agents are shared with a team, or a person, who can't use it.
    if team_items:
        from docsgpt.api.user.agents.graph_checks import workflow_team_items_refusal

        refusal = workflow_team_items_refusal(conn, workflow, owner_id, previous_nodes, nodes, caller)
        if refusal is not None:
            return GraphRefused(*refusal)
    # A tool on a team's account stays inside the team: none is added to a graph whose agents reach outside it.
    if workflow is not None and connection_tools:
        from docsgpt.api.user.agents.graph_checks import workflow_team_connection_refusal

        refusal = workflow_team_connection_refusal(conn, workflow, previous_nodes, nodes)
        if refusal is not None:
            return GraphRefused(*refusal)
    # Someone else's tool or source, reached through a grant, never goes out
    # through the key, link or webhook of an agent that runs this graph; one
    # already on a node stays.
    if holder_has_outside_access(conn, "workflow", workflow):
        def _borrowed(graph_nodes: List[Dict]) -> list:
            return borrowed_refs(
                conn, owner_id, _node_refs(graph_nodes), _node_folder_refs(graph_nodes),
                holder_type="workflow", holder=workflow,
            )

        before = set(_borrowed(previous_nodes))
        added = [ref for ref in _borrowed(nodes) if ref not in before]
        if added:
            body, status = borrowed_refusal(conn, added, caller, workflow, attaching=True)
            return AccessDenied(status, body["message"])
    # A node tool/source the owner can't use runs as the editor who attached
    # it (its sponsor): only someone who owns or edits it, and only once
    # ``confirm_sponsor`` lists it.
    plan = plan_sponsors(
        conn, "workflow", workflow, owner_id, caller, _node_refs(nodes),
        previous_refs=_node_refs(previous_nodes), confirmed=confirmed,
    )
    # A teammate's own knowledge folder on a node: confirmed like a sponsored source.
    from docsgpt.api.user.folder_knowledge import plan_folder_confirmations

    plan_folder_confirmations(
        plan, owner_id, caller, _node_folder_refs(nodes), _node_folder_refs(previous_nodes), confirmed_folders,
    )
    return GraphSave(workflow=workflow, graph={**graph, "nodes": nodes}, plan=plan)


def write_graph_save(
    conn, save: GraphSave, owner_id: str, name: str, description: Optional[str], created_by: Optional[str] = None,
) -> str:
    """Write a checked graph save: a new workflow at version 1, or the next version of the stored one.

    Args:
        conn: Open database connection (the caller's transaction).
        save: The result of :func:`plan_graph_save`.
        owner_id: The workflow's owner.
        name: The workflow's name.
        description: Its description.
        created_by: Who adds a new workflow (needed when ``owner_id`` is a team's principal).

    Returns:
        str: The workflow id.
    """
    graph = save.graph
    repo = WorkflowsRepository(conn)
    if save.workflow is None:
        workflow = repo.create(
            owner_id, name, description=description, retry_defaults=graph.get("retry_defaults"), created_by=created_by,
        )
        workflow_id = str(workflow["id"])
        _write_graph(conn, workflow_id, 1, graph["nodes"], graph["edges"])
        if save.plan.sponsors:
            repo.update(workflow_id, owner_id, {"resource_sponsors": save.plan.sponsors})
        return workflow_id
    workflow_id = str(save.workflow["id"])
    next_version = get_workflow_graph_version(save.workflow) + 1
    _write_graph(conn, workflow_id, next_version, graph["nodes"], graph["edges"])
    fields: Dict[str, Any] = {"name": name, "description": description, "current_graph_version": next_version}
    # A client that doesn't send the key keeps the saved defaults.
    if "retry_defaults" in graph:
        fields["retry_defaults"] = graph.get("retry_defaults")
    if save.plan.sponsors != (save.workflow.get("resource_sponsors") or {}):
        fields["resource_sponsors"] = save.plan.sponsors
    repo.update(workflow_id, owner_id, fields)
    WorkflowNodesRepository(conn).delete_other_versions(workflow_id, next_version)
    WorkflowEdgesRepository(conn).delete_other_versions(workflow_id, next_version)
    return workflow_id


def serialize_workflow(w: Dict) -> Dict:
    """Serialize workflow row to API response format."""
    created_at = w.get("created_at")
    updated_at = w.get("updated_at")
    return {
        "id": str(w["id"]),
        "name": w.get("name"),
        "description": w.get("description"),
        "retry_defaults": w.get("retry_defaults"),
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
    }


def serialize_node(n: Dict) -> Dict:
    """Serialize workflow node row to API response format."""
    return {
        "id": n["node_id"],
        "type": n["node_type"],
        "title": n.get("title"),
        "description": n.get("description"),
        "position": n.get("position"),
        "data": n.get("config", {}) or {},
    }


def serialize_edge(e: Dict) -> Dict:
    """Serialize workflow edge row to API response format."""
    return {
        "id": e["edge_id"],
        "source": e.get("source_id"),
        "target": e.get("target_id"),
        "sourceHandle": e.get("source_handle"),
        "targetHandle": e.get("target_handle"),
    }


def get_workflow_graph_version(workflow: Dict) -> int:
    """Get current graph version with fallback."""
    raw_version = workflow.get("current_graph_version", 1)
    try:
        version = int(raw_version)
        return version if version > 0 else 1
    except (ValueError, TypeError):
        return 1


def validate_json_schema_payload(
    json_schema: Any,
) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate and normalize optional JSON schema payload for structured output."""
    if json_schema is None:
        return None, None
    try:
        return normalize_json_schema_payload(json_schema), None
    except JsonSchemaValidationError as exc:
        return None, str(exc)


def normalize_agent_node_json_schemas(nodes: List[Dict]) -> List[Dict]:
    """Normalize agent-node JSON schema payloads before persistence."""
    normalized_nodes: List[Dict] = []
    for node in nodes:
        if not isinstance(node, dict):
            normalized_nodes.append(node)
            continue

        normalized_node = dict(node)
        if normalized_node.get("type") != "agent":
            normalized_nodes.append(normalized_node)
            continue

        raw_config = normalized_node.get("data")
        if not isinstance(raw_config, dict) or "json_schema" not in raw_config:
            normalized_nodes.append(normalized_node)
            continue

        normalized_config = dict(raw_config)
        try:
            normalized_config["json_schema"] = normalize_json_schema_payload(
                raw_config.get("json_schema")
            )
        except JsonSchemaValidationError:
            # Validation runs before normalization; keep original on unexpected shape.
            normalized_config["json_schema"] = raw_config.get("json_schema")
        normalized_node["data"] = normalized_config
        normalized_nodes.append(normalized_node)

    return normalized_nodes


def retry_config_error(raw: Any) -> Optional[str]:
    """Why a node's ``retry`` or a workflow's ``retry_defaults`` is invalid, or None."""
    return validate_retry_config(
        raw,
        max_attempts=int(settings.WORKFLOW_RETRY_MAX_ATTEMPTS),
        max_delay=float(settings.WORKFLOW_RETRY_MAX_DELAY_SECONDS),
    )


def _editor_only_model(model_id: Any, owner_id: str | None, editor_id: str | None) -> bool:
    """Whether ``model_id`` is a custom model of the editor that the owner lacks.

    A node's model resolves in the workflow owner's account whoever runs it,
    so an editor's own custom model on the owner's workflow can never run.

    Args:
        model_id: The node's ``model_id``.
        owner_id: The workflow's owner.
        editor_id: The team editor saving it, or None for the owner's own save.

    Returns:
        True when the editor has the model and the owner doesn't.
    """
    if not editor_id or not owner_id or editor_id == owner_id:
        return False
    if not isinstance(model_id, str) or not model_id.strip():
        return False
    from docsgpt.core.model_registry import ModelRegistry

    registry = ModelRegistry.get_instance()
    model_id = model_id.strip()
    return registry.model_exists(model_id, user_id=editor_id) and not registry.model_exists(
        model_id, user_id=owner_id
    )


#: The refusal code of a team item that names a person's custom model.
CODE_CUSTOM_MODEL_PERSONAL_ONLY = "custom_model_personal_only"
CUSTOM_MODEL_PERSONAL_ONLY_MESSAGE = (
    "A team's agents and workflows can use the team's custom models only. "
    "Pick one of the team's models or a model the whole instance offers."
)
#: The refusal of a personal item, or another team's, that names a team's custom model.
CUSTOM_MODEL_TEAM_ONLY_MESSAGE = (
    "A team's custom model can be used only by that team's agents and workflows. "
    "Pick one of your own models or a model the whole instance offers."
)


def _ai_decision_errors(title: str, config: Dict, cases: List) -> List[str]:
    """What is wrong with an AI decision's branch names, confidence floor, fit option and retry settings."""
    errors: List[str] = []
    seen: Set[str] = set()
    for case in cases:
        name = str(case.get("name") or "").strip() if isinstance(case, dict) else ""
        if not name:
            continue
        key = branch_key(name)
        if key == AI_DECISION_NO_MATCH:
            errors.append(
                f"AI decision '{title}' can't name a branch '{name}': Else takes what fits no branch"
            )
        elif key in seen:
            errors.append(f"AI decision '{title}' has more than one branch named '{name}'")
        seen.add(key)
    if len(seen) > AI_DECISION_MAX_BRANCHES:
        errors.append(f"AI decision '{title}' can have at most {AI_DECISION_MAX_BRANCHES} branches")
    min_confidence = config.get("min_confidence")
    if min_confidence is not None and (
        isinstance(min_confidence, bool)
        or not isinstance(min_confidence, (int, float))
        or not 0 <= min_confidence <= 1
    ):
        errors.append(f"AI decision '{title}' minimum confidence must be a number from 0 to 1")
    else_when_no_fit = config.get("else_when_no_fit")
    if else_when_no_fit is not None and not isinstance(else_when_no_fit, bool):
        errors.append(f"AI decision '{title}' 'go to Else when no branch fits' must be on or off")
    fit_threshold = config.get("fit_threshold")
    if fit_threshold is not None and (
        isinstance(fit_threshold, bool)
        or not isinstance(fit_threshold, (int, float))
        or not 0 <= fit_threshold <= 1
    ):
        errors.append(f"AI decision '{title}' fit threshold must be a number from 0 to 1")
    retry_error = retry_config_error(config.get("retry"))
    if retry_error:
        errors.append(f"AI decision '{title}' retry {retry_error}")
    return errors


def graph_model_ids(nodes: Any) -> List[str]:
    """The ``model_id`` of every agent node of a graph (from ``data.config`` when present).

    Args:
        nodes: The graph's nodes, as the builder sends them.

    Returns:
        The non-empty model ids, in node order.
    """
    out: List[str] = []
    for node in nodes if isinstance(nodes, list) else []:
        if not isinstance(node, dict) or node.get("type") != "agent":
            continue
        cfg = node.get("data") or {}
        if isinstance(cfg, dict) and isinstance(cfg.get("config"), dict):
            cfg = cfg["config"]
        model_id = cfg.get("model_id") if isinstance(cfg, dict) else None
        if isinstance(model_id, str) and model_id.strip():
            out.append(model_id.strip())
    return out


@dataclass(frozen=True)
class CustomModelRefusal:
    """Why a save that names custom models its owner can't run with is refused.

    Attributes:
        code: ``custom_model_personal_only`` or ``custom_model_team_only``.
        message: The message shown to the person saving.
        models: The offending model ids, as given.
    """

    code: str
    message: str
    models: List[str]


def _refused_custom_models(conn, owner_id: Optional[str], model_ids: List[Any]) -> Tuple[List[str], List[str]]:
    """The custom models an item owned by ``owner_id`` may not name: ``(people's, teams')``.

    A custom model resolves in its owner's account, so an item runs only on
    its own owner's. A team's item may name none of a person's, and no item
    may name a team's model unless it is that team's. A person's item naming
    someone else's personal model is left to the checks it had before (a
    personal workflow's editor gets a validation error).

    Args:
        conn: Open database connection.
        owner_id: The item's owner: a person or a team's principal.
        model_ids: Model ids the item names (blank, non-string and catalog ids are ignored).

    Returns:
        The refused ids, as given: people's models and teams' models.
    """
    from docsgpt.storage.db.repositories.user_custom_models import UserCustomModelsRepository
    from docsgpt.workspaces.team_models import is_team_model, unowned_custom_models

    unowned = unowned_custom_models(conn, owner_id, model_ids)
    if not unowned:
        return [], []
    repo = UserCustomModelsRepository(conn)
    teams = [m for m in unowned if is_team_model(repo.get_by_id(m))]
    people = [m for m in unowned if m not in teams] if is_principal_id(owner_id) else []
    return people, teams


def refused_custom_models(conn, owner_id: Optional[str], model_ids: List[Any]) -> List[str]:
    """Every custom model among ``model_ids`` that an item owned by ``owner_id`` may not name.

    Args:
        conn: Open database connection.
        owner_id: The item's owner: a person or a team's principal.
        model_ids: Model ids the item names.

    Returns:
        The refused ids, as given (see :func:`custom_model_refusal`).
    """
    people, teams = _refused_custom_models(conn, owner_id, model_ids)
    return people + teams


def custom_model_refusal(conn, owner_id: Optional[str], model_ids: List[Any]) -> Optional[CustomModelRefusal]:
    """Why a save naming ``model_ids`` on an item owned by ``owner_id`` is refused, or None.

    A person's model on a team's item is ``custom_model_personal_only``; a
    team's model on a personal item or on another team's item is
    ``custom_model_team_only``. When both kinds are named, the person's
    models are reported first.

    Args:
        conn: Open database connection.
        owner_id: The item's owner: a person or a team's principal.
        model_ids: Model ids the item names.

    Returns:
        The :class:`CustomModelRefusal`, or None when the save may go ahead.
    """
    from docsgpt.workspaces.team_models import CODE_CUSTOM_MODEL_TEAM_ONLY

    people, teams = _refused_custom_models(conn, owner_id, model_ids)
    if people:
        return CustomModelRefusal(CODE_CUSTOM_MODEL_PERSONAL_ONLY, CUSTOM_MODEL_PERSONAL_ONLY_MESSAGE, people)
    if teams:
        return CustomModelRefusal(CODE_CUSTOM_MODEL_TEAM_ONLY, CUSTOM_MODEL_TEAM_ONLY_MESSAGE, teams)
    return None


def _model_refusal_response(refusal: CustomModelRefusal):
    """The 400 of a workflow save refused for its custom models: ``code``, ``message``, ``errors`` and ``models``."""
    return error_response(
        refusal.message, code=refusal.code, message=refusal.message, errors=[refusal.message], models=refusal.models,
    )


#: What a team editor's node model picker reads of the owner's custom models: what
#: it shows (name, provider) and checks (structured output for a node with a schema).
_OWNER_MODEL_FIELDS = (
    "id", "display_name", "provider", "source", "supports_structured_output", "context_window", "hosted_docsgpt",
)


def _owner_models(owner_id: str) -> List[Dict]:
    """The owner's enabled custom models, for a team editor's node model picker.

    A node's model resolves in the owner's account, so these are the custom
    models an editor can set (their own are refused on save). Only the fields
    the picker needs are sent: the owner's endpoint, description and other
    settings stay theirs.

    Args:
        owner_id: The workflow's owner.

    Returns:
        Each model's ``_OWNER_MODEL_FIELDS``, as ``/api/models`` names them.
    """
    from docsgpt.core.model_registry import ModelRegistry

    models = ModelRegistry.get_instance().get_enabled_models(user_id=owner_id)
    return [
        {k: v for k, v in model.to_dict().items() if k in _OWNER_MODEL_FIELDS}
        for model in models
        # A team workflow's owner is the team's principal, whose models are the team's.
        if model.source in ("user", "team")
    ]


def validate_workflow_structure(
    nodes: List[Dict],
    edges: List[Dict],
    user_id: str | None = None,
    editor_id: str | None = None,
    *,
    ask_scope: bool = True,
    stored_nodes: Optional[List[Dict]] = None,
    stored_edges: Optional[List[Dict]] = None,
    path_limit: bool = True,
) -> List[str]:
    """Validate workflow graph structure.

    ``user_id`` is required so per-user BYOM custom-model UUIDs resolve
    when checking each agent node's structured-output capability.

    Args:
        nodes: The graph's nodes.
        edges: The graph's edges.
        user_id: The workflow's owner, whose account a node's model resolves in.
        editor_id: A team editor saving the owner's workflow, if any. A node
            set to one of the editor's own custom models is refused: the owner
            has no copy of it, so the node would fail for everyone.
        ask_scope: Whether to check who Ask a Person steps ask against the
            owner's workspace (:func:`ask_person_scope_errors`). A caller that
            doesn't know the owner yet passes False and runs that check itself.
        stored_nodes: The graph as stored before this save, if any: the people
            its Ask a Person steps already name are not checked again.
        stored_edges: The stored graph's edges, passed only by a save of a graph
            that something already runs. A path over the visit limit may then
            stay as it was stored; every run still stops at the limit.
        path_limit: False to leave out the visit limit, for a graph nothing
            runs. It is checked before anything can run the graph.

    Returns:
        The errors found; empty when the graph is valid.
    """
    errors = []

    if not nodes:
        errors.append("Workflow must have at least one node")
        return errors

    start_nodes = [n for n in nodes if n.get("type") == "start"]
    if len(start_nodes) != 1:
        errors.append("Workflow must have exactly one start node")

    end_nodes = [n for n in nodes if n.get("type") == "end"]
    if not end_nodes:
        errors.append("Workflow must have at least one end node")

    node_ids = {n.get("id") for n in nodes}
    incoming: dict[str, list[str]] = {}

    for edge in edges:
        source_id = edge.get("source")
        target_id = edge.get("target")
        if source_id not in node_ids:
            errors.append(f"Edge references non-existent source: {source_id}")
        if target_id not in node_ids:
            errors.append(f"Edge references non-existent target: {target_id}")
        if source_id in node_ids and target_id in node_ids:
            incoming.setdefault(target_id, []).append(source_id)

    # One reverse walk for every decision and Ask a Person exit. A long
    # branch must give a visit-limit error without exhausting the call stack.
    reaches_end = {n.get("id") for n in end_nodes}
    pending = list(reaches_end)
    while pending:
        for source in incoming.get(pending.pop(), []):
            if source not in reaches_end:
                reaches_end.add(source)
                pending.append(source)

    if start_nodes:
        start_id = start_nodes[0].get("id")
        if not any(e.get("source") == start_id for e in edges):
            errors.append("Start node must have at least one outgoing edge")

    condition_nodes = [n for n in nodes if n.get("type") == "condition"]
    for cnode in condition_nodes:
        cnode_id = cnode.get("id")
        cnode_title = cnode.get("title", cnode_id)
        outgoing = [e for e in edges if e.get("source") == cnode_id]
        if len(outgoing) < 2:
            errors.append(
                f"Condition node '{cnode_title}' must have at least 2 outgoing edges"
            )
        node_data = cnode.get("data", {}) or {}
        if isinstance(node_data.get("config"), dict):
            node_data = node_data["config"]
        ai_mode = node_data.get("mode") == "ai"
        # A rule case is set by its expression; an AI decision's branch by its name.
        case_key = "name" if ai_mode else "expression"
        case_word = "a name" if ai_mode else "an expression"
        cases = node_data.get("cases", [])
        if not isinstance(cases, list):
            cases = []
        if not cases or not any(
            isinstance(c, dict) and str(c.get(case_key) or "").strip() for c in cases
        ):
            errors.append(
                f"Condition node '{cnode_title}' must have at least one case with {case_word}"
            )
        if ai_mode:
            errors.extend(_ai_decision_errors(cnode_title, node_data, cases))

        case_handles: Set[str] = set()
        duplicate_case_handles: Set[str] = set()
        for case in cases:
            if not isinstance(case, dict):
                continue
            raw_handle = case.get("sourceHandle", "")
            handle = raw_handle.strip() if isinstance(raw_handle, str) else ""
            if not handle:
                errors.append(
                    f"Condition node '{cnode_title}' has a case without a branch handle"
                )
                continue
            if handle in case_handles:
                duplicate_case_handles.add(handle)
            case_handles.add(handle)

        for handle in duplicate_case_handles:
            errors.append(
                f"Condition node '{cnode_title}' has duplicate case handle '{handle}'"
            )

        outgoing_by_handle: Dict[str, List[Dict]] = {}
        for out_edge in outgoing:
            raw_handle = out_edge.get("sourceHandle", "")
            handle = raw_handle.strip() if isinstance(raw_handle, str) else ""
            outgoing_by_handle.setdefault(handle, []).append(out_edge)

        for handle, handle_edges in outgoing_by_handle.items():
            if not handle:
                errors.append(
                    f"Condition node '{cnode_title}' has an outgoing edge without sourceHandle"
                )
                continue
            if handle != "else" and handle not in case_handles:
                errors.append(
                    f"Condition node '{cnode_title}' has a connection from unknown branch '{handle}'"
                )
            if len(handle_edges) > 1:
                errors.append(
                    f"Condition node '{cnode_title}' has multiple outgoing edges from branch '{handle}'"
                )

        if "else" not in outgoing_by_handle:
            errors.append(f"Condition node '{cnode_title}' must have an 'else' branch")

        for case in cases:
            if not isinstance(case, dict):
                continue
            raw_handle = case.get("sourceHandle", "")
            handle = raw_handle.strip() if isinstance(raw_handle, str) else ""
            if not handle:
                continue

            raw_expression = case.get(case_key, "")
            has_expression = isinstance(raw_expression, str) and bool(
                raw_expression.strip()
            )
            has_outgoing = bool(outgoing_by_handle.get(handle))
            if has_expression and not has_outgoing:
                errors.append(
                    f"Condition node '{cnode_title}' case '{handle}' has {case_word} but no outgoing edge"
                )
            if not has_expression and has_outgoing:
                errors.append(
                    f"Condition node '{cnode_title}' case '{handle}' has an outgoing edge but no {case_key}"
                )
            if has_expression and not ai_mode:
                try:
                    validate_cel_expression(raw_expression)
                except CelEvaluationError as exc:
                    errors.append(
                        f"Condition node '{cnode_title}' case '{handle}' "
                        f"has an invalid expression: {exc}"
                    )

        # Inside a loop body a branch ends the item where it stops; there is
        # no end node to reach.
        in_loop_body = parent_id_of(cnode.get("data")) is not None
        for handle, handle_edges in outgoing_by_handle.items():
            if not handle or in_loop_body:
                continue
            for out_edge in handle_edges:
                target = out_edge.get("target")
                if target and target not in reaches_end:
                    errors.append(
                        f"Branch '{handle}' of condition '{cnode_title}' "
                        f"must eventually reach an end node"
                    )

    # Set State nodes were validated nowhere. A node whose CEL does not compile
    # saves and publishes clean, then aborts the run on first execution — the
    # user only finds out as a failed answer, with no pointer to the node.
    state_nodes = [n for n in nodes if n.get("type") == "state"]
    for snode in state_nodes:
        snode_title = snode.get("title", snode.get("id"))
        node_data = snode.get("data", {}) or {}
        # The builder writes state config under ``data.config`` but other
        # payloads keep it flat on ``data``; the engine reads
        # ``node.config.get("config", node.config)`` for exactly this reason,
        # so accept both rather than silently validating nothing.
        nested = node_data.get("config")
        source = nested if isinstance(nested, dict) else node_data
        operations = source.get("operations", [])
        if not isinstance(operations, list):
            continue
        for index, operation in enumerate(operations):
            if not isinstance(operation, dict):
                continue
            raw_expression = operation.get("expression", "")
            target_variable = operation.get("target_variable", "")
            has_expression = isinstance(raw_expression, str) and bool(
                raw_expression.strip()
            )
            has_target = isinstance(target_variable, str) and bool(
                target_variable.strip()
            )
            # The engine silently skips an operation missing either half
            # (workflow_engine._execute_state_node), so downstream nodes read a
            # variable that never gets set. Surface it at save time instead.
            if has_expression and not has_target:
                errors.append(
                    f"Set State node '{snode_title}' operation {index + 1} "
                    f"has an expression but no target variable"
                )
            if has_target and not has_expression:
                errors.append(
                    f"Set State node '{snode_title}' operation {index + 1} "
                    f"has a target variable but no expression"
                )
            if has_expression:
                try:
                    validate_cel_expression(raw_expression)
                except CelEvaluationError as exc:
                    errors.append(
                        f"Set State node '{snode_title}' operation {index + 1} "
                        f"has an invalid expression: {exc}"
                    )

    agent_nodes = [n for n in nodes if n.get("type") == "agent"]
    for agent_node in agent_nodes:
        agent_title = agent_node.get("title", agent_node.get("id", "unknown"))
        raw_config = agent_node.get("data", {}) or {}
        if not isinstance(raw_config, dict):
            errors.append(f"Agent node '{agent_title}' has invalid configuration")
            continue
        # The engine reads a node's settings from ``data.config`` when present.
        if isinstance(raw_config.get("config"), dict):
            raw_config = raw_config["config"]
        normalized_schema, schema_error = validate_json_schema_payload(
            raw_config.get("json_schema")
        )
        has_json_schema = normalized_schema is not None

        model_id = raw_config.get("model_id")
        if _editor_only_model(model_id, user_id, editor_id):
            errors.append(
                f"Agent node '{agent_title}' uses your custom model, which the workflow's owner "
                "doesn't have. Pick a model the owner can use."
            )
        if has_json_schema and isinstance(model_id, str) and model_id.strip():
            capabilities = get_model_capabilities(model_id.strip(), user_id=user_id)
            if capabilities and not capabilities.get("supports_structured_output", True):
                errors.append(
                    f"Agent node '{agent_title}' selected model does not support structured output"
                )
        if schema_error:
            errors.append(f"Agent node '{agent_title}' JSON schema {schema_error}")
        retry_error = retry_config_error(raw_config.get("retry"))
        if retry_error:
            errors.append(f"Agent node '{agent_title}' retry {retry_error}")

    code_nodes = [n for n in nodes if n.get("type") == "code"]
    for code_node in code_nodes:
        code_title = code_node.get("title", code_node.get("id", "unknown"))
        raw_config = code_node.get("data", {}) or {}
        if not isinstance(raw_config, dict):
            errors.append(f"Code node '{code_title}' has invalid configuration")
            continue
        if not str(raw_config.get("code", "")).strip():
            errors.append(f"Code node '{code_title}' must have code to execute")
        _, schema_error = validate_json_schema_payload(raw_config.get("json_schema"))
        if schema_error:
            errors.append(f"Code node '{code_title}' JSON schema {schema_error}")
        retry_error = retry_config_error(raw_config.get("retry"))
        if retry_error:
            errors.append(f"Code node '{code_title}' retry {retry_error}")

    errors.extend(_ask_person_errors(nodes, edges, reaches_end))
    if ask_scope:
        errors.extend(ask_person_scope_errors(nodes, user_id, stored=stored_nodes))

    errors.extend(_loop_errors(nodes, edges))

    for node in nodes:
        if not node.get("id"):
            errors.append("All nodes must have an id")
        if not node.get("type"):
            errors.append(f"Node {node.get('id', 'unknown')} must have a type")
        data = node.get("data") or {}
        config = data.get("config", data) if isinstance(data, dict) else {}
        stream_output = config.get("stream_output") if isinstance(config, dict) else None
        if stream_output is not None and stream_output not in STREAM_OUTPUT_VALUES:
            errors.append(
                f"Node '{node.get('title') or node.get('id')}' has an invalid stream_output; "
                f"use one of: {', '.join(STREAM_OUTPUT_VALUES)}"
            )

    if not errors and path_limit and (path := overlong_path(nodes, edges)):
        if stored_edges is None or not same_path_inputs(stored_nodes or [], stored_edges, nodes, edges):
            errors.append(path.message())
    return errors


def _node_settings(node: Dict) -> Dict:
    """A node's settings as the engine reads them: ``data.config`` when it is an object, else ``data``."""
    data = node.get("data") or {}
    if not isinstance(data, dict):
        return {}
    nested = data.get("config")
    return nested if isinstance(nested, dict) else data


def _handle(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _ask_person_errors(nodes: List[Dict], edges: List[Dict], reaches_end: Set[str]) -> List[str]:
    """Problems with the graph's Ask a Person steps, apart from who they ask (:func:`ask_person_scope_errors`).

    A step needs a message and 1 to 4 answers with a label and a unique handle (``no_answer`` is the reserved
    way out when nobody answers); its fields need a label, a unique key that is a variable name and not one the
    answer itself takes, a known type, and options when they are a choice; ``wait`` and ``ask`` take known
    values. Connections leave the step only from its answers' handles and ``no_answer``, one each; every
    answer is connected, and every way out reaches an end node.

    Args:
        nodes: Nodes in builder shape.
        edges: The graph's edges.
        reaches_end: The ids of nodes with a path to an End, including End itself.

    Returns:
        list: One message per problem.
    """
    errors: List[str] = []
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != NodeType.ASK_PERSON.value:
            continue
        title = node.get("title") or node.get("id") or "unknown"
        prefix = f"Ask a Person step '{title}'"
        config = _node_settings(node)

        message = config.get("message")
        if not isinstance(message, str) or not message.strip():
            errors.append(f"{prefix} needs a message")

        answers = config.get("answers")
        answers = answers if isinstance(answers, list) else []
        if not 1 <= len(answers) <= ASK_PERSON_MAX_ANSWERS:
            errors.append(f"{prefix} needs 1 to {ASK_PERSON_MAX_ANSWERS} answers")
        handles: List[str] = []
        for answer in answers:
            answer = answer if isinstance(answer, dict) else {}
            handle = _handle(answer.get("sourceHandle"))
            if not handle:
                errors.append(f"{prefix} has an answer without a handle")
            elif handle == NO_ANSWER_HANDLE:
                errors.append(f"{prefix} cannot use '{NO_ANSWER_HANDLE}' for an answer: it is reserved for No answer")
            elif handle in handles:
                errors.append(f"{prefix} has a duplicate answer '{handle}'")
            else:
                handles.append(handle)
            if not _handle(answer.get("label")):
                errors.append(f"{prefix} has an answer without a label")

        fields = config.get("fields")
        if "fields" in config and not isinstance(fields, list):
            errors.append(f"{prefix} fields must be a list")
        keys: Set[str] = set()
        for field in fields if isinstance(fields, list) else []:
            field = field if isinstance(field, dict) else {}
            label = _handle(field.get("label"))
            key = field.get("key") if isinstance(field.get("key"), str) else ""
            if not label:
                errors.append(f"{prefix} has a field without a label")
            if not _IDENTIFIER_RE.match(key):
                errors.append(
                    f"{prefix} cannot use field key '{key}': use letters, digits and underscores, "
                    "not starting with a digit"
                )
            elif key in ASK_PERSON_RESERVED_KEYS:
                errors.append(f"{prefix} cannot use field key '{key}': the answer itself is saved under it")
            elif key in keys:
                errors.append(f"{prefix} has a duplicate field '{key}'")
            keys.add(key)
            field_type = field.get("type", "text")
            if field_type not in ASK_FIELD_TYPES:
                errors.append(f"{prefix} field '{label or key}' has an unknown type '{field_type}'")
            elif field_type == "choice":
                options = field.get("options")
                if not isinstance(options, list) or not any(_handle(o) for o in options):
                    errors.append(f"{prefix} field '{label or key}' is a choice and needs options")

        wait = config.get("wait", DEFAULT_WAIT)
        if wait not in WAIT_SECONDS:
            errors.append(f"{prefix} has an unknown wait '{wait}'; use one of {', '.join(WAIT_SECONDS)}")
        if "ask" in config and not isinstance(config["ask"], dict):
            errors.append(f"{prefix} ask must be an object")
        ask = config.get("ask") if isinstance(config.get("ask"), dict) else {}
        mode = ask.get("mode", "starter")
        if mode not in ASK_MODES:
            errors.append(f"{prefix} has an unknown choice of who is asked: '{mode}'")
        elif mode == "roles" and ask.get("role", "admin") not in ASK_ROLES:
            errors.append(f"{prefix} asks an unknown role '{ask.get('role')}'; use admin or editor")
        if "people" in ask and not (
            isinstance(ask["people"], list) and all(isinstance(p, str) and p for p in ask["people"])
        ):
            errors.append(f"{prefix} people must be a list of user ids")

        outgoing: Dict[str, List[Dict]] = {}
        for edge in edges:
            if edge.get("source") == node.get("id"):
                outgoing.setdefault(_handle(edge.get("sourceHandle")), []).append(edge)
        for handle, handle_edges in outgoing.items():
            if not handle:
                errors.append(f"{prefix} has a connection without an answer")
                continue
            if handle != NO_ANSWER_HANDLE and handle not in handles:
                errors.append(f"{prefix} has a connection from unknown answer '{handle}'")
            if len(handle_edges) > 1:
                errors.append(f"{prefix} has more than one connection from '{handle}'")
        for handle in handles:
            if handle not in outgoing:
                errors.append(f"{prefix} answer '{handle}' is not connected")
        for handle, handle_edges in outgoing.items():
            if not handle:
                continue
            for out_edge in handle_edges:
                target = out_edge.get("target")
                if target and target not in reaches_end:
                    errors.append(f"Way out '{handle}' of '{title}' must eventually reach an end node")
    return errors


def _ask_people(node: Dict) -> List[str]:
    """The people an Ask a Person node names, whatever its mode."""
    ask = _node_settings(node).get("ask")
    people = ask.get("people") if isinstance(ask, dict) else None
    return [p for p in people or [] if isinstance(p, str) and p]


def ask_person_scope_errors(
    nodes: List[Dict],
    owner_id: Optional[str],
    conn=None,
    *,
    stored: Optional[List[Dict]] = None,
    named_only: bool = False,
) -> List[str]:
    """Whom the graph's Ask a Person steps may ask, given the workflow's owner.

    In Personal a step asks only whoever started the run (there is nobody else). In a team it may ask roles,
    or named people, who must be in the team (its owner, or a member of any role); that is read from the
    database, and newly named people are refused when it can't be read: a draft stores the names it checked,
    and publishing does not check them again. An unknown owner skips the check. Someone the
    same step named before who has since left does not block an unrelated save (the run then skips them),
    the rule tool approvals follow (``unattended_approvals.scope_errors``).

    Args:
        nodes: Nodes in builder shape.
        owner_id: The workflow's owner: a person (Personal) or a team's principal.
        conn: An open connection to read the team with; one is opened when needed and not given.
        stored: The graph's nodes as stored before this save, if any (builder or stored shape); the
            people a step already names in Specific people mode are not checked again. Names it kept
            under another mode were never checked, so they are.
        named_only: True for a draft: check only that named people are in the team, not that a step
            is finished (names somebody) or that Personal asks only the starter.

    Returns:
        list: One message per problem.
    """
    if not owner_id:
        return []
    team_id = team_of_principal(owner_id)
    if named_only and team_id is None:
        return []
    known: Dict[str, set] = {}
    for old in stored or []:
        if isinstance(old, dict) and old.get("type") == NodeType.ASK_PERSON.value and old.get("id"):
            old_ask = _node_settings(old).get("ask")
            if isinstance(old_ask, dict) and old_ask.get("mode") == "people":
                known[str(old["id"])] = set(_ask_people(old))
    errors: List[str] = []
    named: Dict[str, List[str]] = {}
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != NodeType.ASK_PERSON.value:
            continue
        title = node.get("title") or node.get("id") or "unknown"
        ask = _node_settings(node).get("ask")
        ask = ask if isinstance(ask, dict) else {}
        mode = ask.get("mode", "starter")
        if mode not in ("roles", "people"):
            continue
        if team_id is None:
            errors.append(
                f"Ask a Person step '{title}' can only ask whoever started the run in Personal. "
                "Move the workflow to a team to ask other people."
            )
            continue
        if mode == "people":
            people = _ask_people(node)
            if not people:
                if not named_only:
                    errors.append(f"Ask a Person step '{title}' asks specific people but names nobody")
                continue
            new = [p for p in people if p not in known.get(str(node.get("id")), set())]
            if new:
                named.setdefault(title, []).extend(new)
    if not named:
        return errors
    from docsgpt.person_requests.asked import people_outside_team

    strangers = people_outside_team(team_id, [p for people in named.values() for p in people], conn)
    if strangers is None:
        errors.extend(
            f"Ask a Person step '{title}' names people who could not be checked against the team. Try again."
            for title in named
        )
        return errors
    for title, people in named.items():
        outside = sorted({p for p in people if p in strangers})
        if outside:
            errors.append(f"Ask a Person step '{title}' names people who are not in the team: {', '.join(outside)}")
    return errors


_LOOP_ITEMS_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _loop_errors(nodes: List[Dict], edges: List[Dict]) -> List[str]:
    """Problems with the graph's loop nodes and the nodes inside them.

    Args:
        nodes: Nodes in builder shape; a body node names its loop in
            ``data.parent_id``.
        edges: The graph's edges.

    Returns:
        list: One message per problem.
    """
    errors: List[str] = []
    node_map = {n.get("id"): n for n in nodes if isinstance(n, dict)}

    def title(node: Dict) -> str:
        return node.get("title") or node.get("id") or "unknown"

    for node in node_map.values():
        parent = parent_id_of(node.get("data"))
        if parent is None:
            continue
        loop = node_map.get(parent)
        if loop is None or loop.get("type") != "loop":
            errors.append(f"Node '{title(node)}' is inside '{parent}', which is not a loop")
        elif node.get("type") not in LOOP_BODY_NODE_TYPES:
            errors.append(f"Loop '{title(loop)}' cannot contain {node.get('type')} nodes")

    for edge in edges:
        source, target = node_map.get(edge.get("source")), node_map.get(edge.get("target"))
        if source is None or target is None:
            continue
        if parent_id_of(source.get("data")) != parent_id_of(target.get("data")):
            errors.append(
                f"The connection from '{title(source)}' to '{title(target)}' crosses a loop's boundary"
            )

    for loop in (n for n in node_map.values() if n.get("type") == "loop"):
        loop_title = title(loop)
        raw = loop.get("data") or {}
        nested = raw.get("config") if isinstance(raw, dict) else None
        config = nested if isinstance(nested, dict) else raw if isinstance(raw, dict) else {}

        items = config.get("items")
        if not isinstance(items, str) or not items.strip():
            errors.append(f"Loop '{loop_title}' must name the state list to loop over")
        elif not _LOOP_ITEMS_PATH_RE.match(items.strip()):
            errors.append(f"Loop '{loop_title}' items must be a state path such as extracted.items")

        item_variable = config.get("item_variable", "item")
        if (
            not isinstance(item_variable, str)
            or not _IDENTIFIER_RE.match(item_variable.strip())
            or item_variable.strip() in LOOP_RESERVED_VARIABLES
        ):
            errors.append(f"Loop '{loop_title}' cannot use '{item_variable}' as its item variable")

        for key in ("concurrency", "max_items"):
            if key not in config:
                continue
            value = config[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                errors.append(f"Loop '{loop_title}' {key} must be a whole number of at least 1")

        if config.get("on_item_error", "fail") not in ("fail", "skip", "collect"):
            errors.append(f"Loop '{loop_title}' on_item_error must be fail, skip or collect")

        for key in ("output_variable", "result_variable"):
            value = config.get(key)
            if value not in (None, "") and not isinstance(value, str):
                errors.append(f"Loop '{loop_title}' {key} must be text")

        body_ids = {
            n.get("id")
            for n in node_map.values()
            if parent_id_of(n.get("data")) == loop.get("id") and n.get("type") != "note"
        }
        if not body_ids:
            errors.append(f"Loop '{loop_title}' needs at least one node inside it")
            continue
        targets = {e.get("target") for e in edges if e.get("source") in body_ids}
        if len(body_ids - targets) != 1:
            errors.append(f"Loop '{loop_title}' body must start at exactly one node")

    return errors


@workflows_ns.route("/workflows")
class WorkflowList(Resource):

    @require_auth
    @require_fields(["name"])
    def post(self):
        """Create a new workflow with nodes and edges."""
        user_id = get_user_id()
        data = request.get_json()

        name = data.get("name", "").strip()
        description = data.get("description", "")
        nodes_data = data.get("nodes", [])
        edges_data = data.get("edges", [])

        retry_defaults = data.get("retry_defaults")

        graph = {"nodes": nodes_data, "edges": edges_data, "retry_defaults": retry_defaults}
        # Created in the current workspace: a team's needs its Editor role and
        # is owned by the team's principal.
        try:
            with db_readonly() as conn:
                workspace = current_workspace(conn)
                require_workspace_role(workspace, "editor")
                owner_id, created_by = workspace.owner_for_create(user_id)
                model_refusal = custom_model_refusal(conn, owner_id, graph_model_ids(nodes_data))
        except WorkspaceError as err:
            return err.response()
        if model_refusal is not None:
            return _model_refusal_response(model_refusal)
        validation_errors = workflow_graph_errors(graph, draft=False, user_id=owner_id, editor_id=user_id)
        if validation_errors:
            return error_response(
                "Workflow validation failed", errors=validation_errors
            )

        try:
            with db_session() as conn:
                save = plan_graph_save(conn, None, owner_id, user_id, graph, set())
                if isinstance(save, AccessDenied):
                    return _denied(save)
                pg_workflow_id = write_graph_save(conn, save, owner_id, name, description, created_by=created_by)
        except Exception as err:
            return _workflow_error_response("Failed to create workflow", err)

        return success_response({"id": pg_workflow_id}, 201)


@workflows_ns.route("/workflows/<string:workflow_id>")
class WorkflowDetail(Resource):

    @workflows_ns.param("node_count_only", "Return only the current graph's node count", type="boolean")
    @require_auth
    def get(self, workflow_id: str) -> Response:
        """Get workflow details, or only its current node count before export.

        Args:
            workflow_id: The workflow to read with the caller's view access.

        Returns:
            Workflow details or, with ``node_count_only=true``, the count across all branches and current file limit.
        """
        user_id = get_user_id()
        try:
            with db_readonly() as conn:
                try:
                    workflow, _acting = _workflow_access(conn, workflow_id, user_id, "view")
                except AccessDenied as denied:
                    return _denied(denied)
                pg_workflow_id = str(workflow["id"])
                graph_version = get_workflow_graph_version(workflow)
                if request.args.get("node_count_only") == "true":
                    count = WorkflowNodesRepository(conn).count_by_version(pg_workflow_id, graph_version)
                    data = {"node_count": count, "file_node_limit": settings.AGENT_IMPORT_MAX_WORKFLOW_NODES}
                    return make_response(jsonify({"success": True, "data": data}), 200)
                nodes = WorkflowNodesRepository(conn).find_by_version(
                    pg_workflow_id, graph_version,
                )
                edges = WorkflowEdgesRepository(conn).find_by_version(
                    pg_workflow_id, graph_version,
                )
                serialized_nodes = [serialize_node(n) for n in nodes]
                # Edit-page detail (sponsors, run state, names of node
                # resources) only for people who may edit the workflow.
                sponsored: list = []
                states: list = []
                audience = None
                owner_models: Optional[List[Dict]] = None
                visible: Optional[Set[str]] = None
                with cached_resolves():
                    if resource_access.holder_editable_by(conn, "workflow", workflow, user_id):
                        # A token reads them only with the scope /api/models asks for.
                        if workflow["user_id"] != user_id and missing_scope_response(request, "models:read") is None:
                            owner_models = best_effort(
                                conn, "the owner's custom models", lambda: _owner_models(workflow["user_id"]), [],
                            )
                        refs = _node_refs(serialized_nodes)
                        sponsored = sponsor_details(conn, "workflow", workflow, viewer=user_id)
                        # Run state never fails the read; node names follow
                        # the same rule as the state's names.
                        states = best_effort(
                            conn, "the workflow's resource states",
                            lambda: resource_states(conn, "workflow", workflow, refs, user_id), [],
                        )
                        audience = best_effort(
                            conn, "the workflow's audience",
                            lambda: sponsor_audience(conn, "workflow", workflow, states, sponsored), None,
                        )
                        visible = named_ref_keys(states)
            ref_details = (
                _node_ref_details(serialized_nodes, visible, user_id, workflow)
                if visible is not None
                else {"tools": [], "sources": [], "prompts": [], "folders": []}
            )
        except Exception as err:
            return _workflow_error_response("Failed to fetch workflow", err)

        return success_response(
            {
                "workflow": serialize_workflow(workflow),
                "nodes": serialized_nodes,
                "edges": [serialize_edge(e) for e in edges],
                "resource_sponsors": sponsored,
                "resource_states": states,
                "ref_details": ref_details,
                **({"sponsor_audience": audience} if audience is not None else {}),
                **({"owner_models": owner_models} if owner_models is not None else {}),
            }
        )

    @require_auth
    @require_fields(["name"])
    def put(self, workflow_id: str):
        """Update workflow and replace nodes/edges."""
        user_id = get_user_id()
        data = request.get_json()
        name = data.get("name", "").strip()
        description = data.get("description", "")
        nodes_data = data.get("nodes", [])
        edges_data = data.get("edges", [])

        try:
            with db_session() as conn:
                try:
                    workflow, acting = _workflow_access(conn, workflow_id, user_id, "edit")
                except AccessDenied as denied:
                    return _denied(denied)
                # Validated as the owner: the workflow runs with the owner's
                # models, so their BYOM ids are the ones that must resolve.
                graph = {"nodes": nodes_data, "edges": edges_data}
                if "retry_defaults" in data:
                    graph["retry_defaults"] = data.get("retry_defaults")
                model_refusal = custom_model_refusal(conn, acting, graph_model_ids(nodes_data))
                if model_refusal is not None:
                    return _model_refusal_response(model_refusal)
                # Lazy: graph_checks imports this module.
                from docsgpt.api.user.agents.graph_checks import workflow_runs_elsewhere

                # Read the stored graph holding the lock every graph save takes: an overlong
                # path may only stay as it is, not come back over a save that shortened it.
                lock_owner_items(conn, acting)
                workflow = WorkflowsRepository(conn).get_for_update(str(workflow["id"]))
                if workflow is None or workflow["user_id"] != acting:
                    return _denied(AccessDenied(404, "Workflow not found"))
                live = workflow_runs_elsewhere(conn, workflow["id"])
                old_nodes, old_edges = stored_graph(conn, workflow)
                validation_errors = workflow_graph_errors(
                    graph, draft=False, user_id=acting, editor_id=user_id,
                    stored_nodes=old_nodes, stored_edges=old_edges, path_limit=live,
                )
                if validation_errors:
                    return error_response(
                        "Workflow validation failed", errors=validation_errors
                    )
                from docsgpt.api.user.folder_knowledge import folder_confirmations

                save = plan_graph_save(
                    conn, workflow, acting, user_id, graph, parse_confirmations(data.get("confirm_sponsor")),
                    confirmed_folders=folder_confirmations(data.get("confirm_sponsor")),
                )
                if isinstance(save, AccessDenied):
                    return _denied(save)
                refusal = sponsor_refusal(conn, "workflow", workflow, save.plan)
                if refusal is not None:
                    body, status = refusal
                    body.setdefault("error", body["message"])
                    return make_response(jsonify(body), status)
                write_graph_save(conn, save, acting, name, description)
                # The graph is its agents' content: a builder holding an
                # agent's old stamp must get a stale write, not overwrite it.
                AgentsRepository(conn).touch_for_workflow(str(workflow["id"]))
        except Exception as err:
            return _workflow_error_response("Failed to update workflow", err)

        warnings = path_warnings(graph)
        return success_response({"warnings": warnings} if warnings else None)

    @require_auth
    def delete(self, workflow_id: str):
        """Delete workflow and its graph."""
        user_id = get_user_id()
        try:
            with db_session() as conn:
                repo = WorkflowsRepository(conn)
                try:
                    workflow, acting = _workflow_access(conn, workflow_id, user_id, "delete")
                except AccessDenied as denied:
                    return _denied(denied)
                # ON DELETE CASCADE on workflow_nodes/edges cleans children.
                repo.delete(str(workflow["id"]), acting)
        except Exception as err:
            return _workflow_error_response("Failed to delete workflow", err)

        return success_response()
