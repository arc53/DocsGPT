"""Parent-derived authorization helpers for artifact access."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional

from flask import request
from sqlalchemy import text

from docsgpt.api.user.workflow_runs.access import run_in_reach
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.shared_conversations import (
    SharedConversationsRepository,
)
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.storage.db.session import db_readonly


@dataclass(frozen=True)
class Principal:
    """The resolved caller of an artifact route.

    A decoded JWT is a full *owner* session (``agent_id`` is ``None``). An
    ``api_key`` is a low-trust, publicly-distributed *agent* credential -- it is
    embedded client-side in the widget and accepted from the query string or an
    ``Authorization: Bearer`` header -- so
    it resolves to the owning ``user_id`` but stays **agent-scoped**: it may reach
    an artifact only when the request also carries that artifact's parent
    ``conversation_id`` (the unguessable per-visitor secret), confining it to a
    single conversation rather than the agent's whole corpus, and may not perform
    mutating operations.
    """

    user_id: Optional[str] = None
    agent_id: Optional[str] = None

    @property
    def is_agent_scoped(self) -> bool:
        """True for an api_key (agent) principal that must be confined to its agent."""
        return self.agent_id is not None


def principal_for(decoded_token: Optional[dict], api_key: Optional[str]) -> Principal:
    """Resolve a caller from its decoded JWT or ``api_key``, independent of the web framework.

    Priority: a decoded JWT (owner session) first, then the ``api_key``
    (agent-scoped). An unresolvable caller yields an anonymous principal (both
    fields ``None``) that only a valid ``share_token`` can authorize. So does a
    key whose outside access is paused (the agent's team locked, its owner or
    payer deactivated, nobody paying): the key reaches the agent's artifacts
    only while it could chat with the agent.
    """
    # Lazy: owner_pause reaches the quota and workspace modules.
    from docsgpt.api.owner_pause import outside_access_refusal

    if decoded_token:
        return Principal(user_id=decoded_token.get("sub"))

    if api_key:
        with db_readonly() as conn:
            agent = AgentsRepository(conn).find_by_key(api_key)
            paused = bool(agent) and outside_access_refusal(conn, agent) is not None
        if agent and not paused and agent.get("user_id") and agent.get("id"):
            return Principal(user_id=str(agent["user_id"]), agent_id=str(agent["id"]))
    return Principal()


def bearer_agent_key(headers: Mapping[str, str]) -> Optional[str]:
    """The ``Authorization: Bearer`` value when it is an agent API key, else None.

    Agent keys are UUIDs. A session JWT (dot-separated segments) or a personal
    access token (its own prefix) never is, so those still go through the
    regular decoder: a JWT authenticates its owner and a PAT stays barred from
    the artifact routes. Callers that see a key here skip that decoder, which
    would reject the key as an invalid JWT.

    Args:
        headers: The request headers.

    Returns:
        The key, or None.
    """
    header = headers.get("Authorization")
    if not header or not isinstance(header, str):
        return None
    scheme, _, value = header.partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not looks_like_uuid(value):
        return None
    return value


def resolve_principal() -> Principal:
    """Resolve the current Flask request's caller to a :class:`Principal`.

    Reads the decoded JWT, then an agent API key sent as ``Authorization:
    Bearer``, then an ``api_key`` query/form param; see :func:`principal_for`.
    """
    return principal_for(
        getattr(request, "decoded_token", None),
        bearer_agent_key(request.headers) or request.args.get("api_key") or request.form.get("api_key"),
    )


def _shared_row_for(conn, conversation_id, share_token):
    """Return the shared_conversations row iff share_token grants this conversation, else None."""
    if not share_token:
        return None
    shared = SharedConversationsRepository(conn).find_by_uuid(share_token)
    if not shared or str(shared.get("conversation_id")) != str(conversation_id):
        return None
    # Lazy: the sharing routes module registers its namespace on import.
    from docsgpt.api.user.sharing.routes import chat_link_paused

    row = conn.execute(
        text("SELECT team_id, agent_id FROM conversations WHERE id = CAST(:id AS uuid)"), {"id": str(conversation_id)}
    ).mappings().first()
    if row is not None and chat_link_paused(conn, dict(row)):
        # A locked team's chat links are paused, and so are links to its agent's answers, with the artifacts
        # they reach.
        return None
    return shared


def user_can_access_conversation(
    conn, conversation_id: str, user_id: Optional[str], share_token: Optional[str]
) -> bool:
    """Allow if the caller owns/shares the conversation, or holds a valid share token.

    Conversation-level gate only. Reuses ``ConversationsRepository.get`` (owner OR
    ``shared_with``) so artifact access tracks message access, and honours a valid
    share token. A share-token caller reaches the conversation here but must still
    be snapshot-scoped per-artifact by the caller (see ``authorize_artifact``): a
    valid token does NOT imply access to every artifact in the conversation.
    """
    if user_id:
        if ConversationsRepository(conn).get(conversation_id, user_id) is not None:
            return True
    return _shared_row_for(conn, conversation_id, share_token) is not None


def agent_key_reads_conversation(conn, conversation_id: str, principal: Principal) -> bool:
    """Whether an agent-scoped principal's key may read what a conversation produced.

    The same rule as continuing the conversation with the key: a promptable
    share link hands its key to everyone who opens it, so that key reads only
    hidden conversations.

    Args:
        conn: Open connection.
        conversation_id: The conversation's UUID.
        principal: The agent-scoped caller.

    Returns:
        False also for a conversation that doesn't exist.
    """
    # Lazy: the sharing package registers its routes on import.
    from docsgpt.api.user.sharing.snapshot import key_may_use_conversation

    agent = AgentsRepository(conn).get_by_id(str(principal.agent_id))
    row = conn.execute(
        text("SELECT agent_id, api_key, visibility FROM conversations WHERE id = CAST(:id AS uuid)"),
        {"id": str(conversation_id)},
    ).mappings().first()
    return bool(agent and row) and key_may_use_conversation(conn, dict(row), agent.get("key"), agent["id"])


def authorize_artifact(
    conn,
    artifact: dict,
    principal: Principal,
    args: Optional[Mapping[str, str]] = None,
) -> bool:
    """Authorize a READ of ``artifact`` for ``principal``; missing parent fails closed.

    A low-trust agent api_key is confined to a single conversation it proves by
    carrying that artifact's parent ``conversation_id`` query param (owner match +
    matching conversation + agent scope) and never inherits share-link access. A
    JWT owner or ``shared_with`` collaborator gets full access to every artifact of
    the parent; a share-token holder is confined to the shared ``first_n_queries``
    snapshot (an artifact whose ``message_id`` is outside it, or NULL, is denied).

    ``args`` are the request's query params; they default to the current Flask
    request's, and a native-async route passes its own.
    """
    if args is None:
        args = request.args

    if principal.is_agent_scoped:
        # An agent key is not the owner's session and is embedded in public widget
        # JS, so require the artifact to belong to the owner AND the request to
        # carry the parent conversation_id (the unguessable per-visitor secret):
        # the key alone, without that id, cannot download a known artifact.
        if str(artifact.get("user_id")) != str(principal.user_id):
            return False
        req_conv = args.get("conversation_id")
        parent = artifact.get("conversation_id")
        if not req_conv or parent is None or str(parent) != str(req_conv):
            return False
        if not agent_key_reads_conversation(conn, str(parent), principal):
            return False
        return ArtifactsRepository(conn).artifact_in_agent_scope(
            str(artifact.get("id")), str(principal.agent_id)
        )

    conversation_id = artifact.get("conversation_id")
    workflow_run_id = artifact.get("workflow_run_id")
    share_token = args.get("share_token")

    if conversation_id is not None:
        # Owner or shared_with collaborator: full access to every artifact.
        if principal.user_id and ConversationsRepository(conn).get(
            str(conversation_id), principal.user_id
        ) is not None:
            return True
        # Share-token holder: only artifacts inside the shared first_n_queries snapshot.
        shared = _shared_row_for(conn, str(conversation_id), share_token)
        if shared is None:
            return False
        message_id = artifact.get("message_id")
        if not message_id:
            return False
        first_n = int(shared.get("first_n_queries") or 0)
        return ConversationsRepository(conn).message_in_first_n(
            str(conversation_id), str(message_id), first_n
        )
    if workflow_run_id is not None:
        if not principal.user_id:
            return False
        run = WorkflowRunsRepository(conn).get(str(workflow_run_id))
        # A team workflow's run closes to someone who left the team.
        return (
            run is not None and run.get("user_id") == principal.user_id
            and run_in_reach(conn, run, principal.user_id)
        )
    # No parent row reachable -> deny (e.g. deleted conversation/run).
    return False


def authorize_artifact_write(conn, artifact: dict, principal: Principal) -> bool:
    """Authorize a *mutating* artifact operation (e.g. delete / restore).

    Stricter than :func:`authorize_artifact`: a write requires an authenticated
    *owner* of the parent. Low-trust agent api_keys, share links, and
    ``shared_with`` collaborators inherit read/download access only, so an
    agent-scoped, anonymous, or share-token-only caller is denied -- they can read
    an artifact but never mutate it.
    """
    if principal.is_agent_scoped or not principal.user_id:
        return False
    conversation_id = artifact.get("conversation_id")
    workflow_run_id = artifact.get("workflow_run_id")

    if conversation_id is not None:
        return (
            ConversationsRepository(conn).get_owned(str(conversation_id), principal.user_id)
            is not None
        )
    if workflow_run_id is not None:
        run = WorkflowRunsRepository(conn).get(str(workflow_run_id))
        return (
            run is not None and run.get("user_id") == principal.user_id
            and run_in_reach(conn, run, principal.user_id)
        )
    # No parent row reachable -> deny (e.g. deleted conversation/run).
    return False
