"""Conversation sharing routes."""

import logging
import uuid
from typing import Any, NamedTuple, Optional

from flask import current_app, jsonify, make_response, request
from flask_restx import fields, inputs, Namespace, Resource
from sqlalchemy import text as _sql_text

from docsgpt.api import api
from docsgpt.api.user.resource_access import borrowed_refs, borrowed_refusal
from docsgpt.api.user.sharing.snapshot import link_conversation, public_turn, snapshot_messages
from docsgpt.storage.db import agent_defaults
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import STORED_PROMPT_PRESETS, AgentsRepository
from docsgpt.storage.db.repositories.attachments import AttachmentsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.shared_conversations import (
    SharedConversationsRepository,
)
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.utils import check_required_fields
from docsgpt.visuals.sliders import question_parts
from docsgpt.workspaces.outside import CODE_TEAM_LOCKED, POLICY_LOCKED, may_take_outside, outside_minimum, team_policy

logger = logging.getLogger(__name__)

#: Error code of sharing a chat the caller can open but doesn't own.
CODE_NOT_OWNER = "not_owner"


sharing_ns = Namespace(
    "sharing", description="Conversation sharing operations", path="/api"
)


def _resolve_prompt_pg_id(conn, prompt_id_raw, user_id):
    """Translate an incoming prompt id (UUID or legacy Mongo ObjectId) to a PG UUID.

    Scoped by ``user_id`` so a caller can't link another user's prompt
    into their share record. Returns ``None`` for sentinel values
    (``"default"``) or unresolved ids.
    """
    if not prompt_id_raw or prompt_id_raw == "default":
        return None
    value = str(prompt_id_raw)
    # Already UUID — trust it but still require ownership. A shape-gate
    # (rather than a loose ``len == 36 and '-' in value`` check) keeps
    # non-UUID input out of ``CAST(:pid AS uuid)``; the cast would raise
    # and poison the readonly transaction otherwise.
    if looks_like_uuid(value):
        row = conn.execute(
            _sql_text(
                "SELECT id FROM prompts WHERE id = CAST(:pid AS uuid) "
                "AND user_id = :uid"
            ),
            {"pid": value, "uid": user_id},
        ).fetchone()
        return str(row[0]) if row else None
    # Legacy Mongo ObjectId fallback.
    row = conn.execute(
        _sql_text(
            "SELECT id FROM prompts WHERE legacy_mongo_id = :pid "
            "AND user_id = :uid"
        ),
        {"pid": value, "uid": user_id},
    ).fetchone()
    return str(row[0]) if row else None


def _resolve_source_pg_id(conn, source_raw, user=None):
    """Translate a source id (UUID or legacy Mongo ObjectId) to a PG UUID.

    ``source_raw`` is client-supplied and was resolved with no ownership
    predicate, so a caller could bake any tenant's source id into the agent
    this share creates — and ``/api/search`` then searched it. ``user`` is
    required to authorize; without it nothing resolves.
    """
    if not source_raw:
        return None
    if not user:
        logger.warning("Refusing to resolve a share source with no principal.")
        return None
    value = str(source_raw)
    # See ``_resolve_prompt_pg_id`` for the shape-gate rationale.
    if looks_like_uuid(value):
        row = conn.execute(
            _sql_text(
                "SELECT id FROM sources WHERE id = CAST(:sid AS uuid)"
            ),
            {"sid": value},
        ).fetchone()
        return _authorized_source(conn, row, user)
    row = conn.execute(
        _sql_text("SELECT id FROM sources WHERE legacy_mongo_id = :sid"),
        {"sid": value},
    ).fetchone()
    return _authorized_source(conn, row, user)


def _authorized_source(conn, row, user):
    """Return the resolved source id only if ``user`` may reference it."""
    if not row:
        return None
    resolved = str(row[0])
    from docsgpt.api.user.team_sharing import can_access

    if not can_access(conn, "source", resolved, user):
        logger.warning(
            "Refusing to attach source %s to a share: %s has no access.",
            resolved, user,
        )
        return None
    return resolved


#: A promptable link's chunk count when none, or none readable, is sent.
SHARE_DEFAULT_CHUNKS = 6
#: The most chunks a link's agent retrieves, as a source's own setting allows.
SHARE_MAX_CHUNKS = 500


def _share_chunks(raw: Any) -> int:
    """The chunk count a promptable link's agent runs on, held to 1 to 500.

    The count was stored as sent, negative or huge. It is clamped rather than
    refused, as the runtime clamps an agent's ``chunks`` and a source's
    ``RetrievalConfig`` does, so a count that would run the same way is stored
    the same way and doesn't make another hidden agent. 0 (no retrieval) is
    raised to 1: a link that names a source should search it.

    Args:
        raw: The request's ``chunks``: a number, a numeric string, or anything else.

    Returns:
        The count, or ``SHARE_DEFAULT_CHUNKS`` when ``raw`` isn't a number.
    """
    if isinstance(raw, bool):
        return SHARE_DEFAULT_CHUNKS
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return SHARE_DEFAULT_CHUNKS
    return max(1, min(value, SHARE_MAX_CHUNKS))


def _find_reusable_share_agent(
    conn, user_id, *, prompt_pg_id, chunks, source_pg_id, retriever, prompt_preset=None,
):
    """Find an existing share-as-agent key row matching these parameters.

    Mirrors the legacy Mongo ``agents_collection.find_one`` pre-existence
    check. Used to reuse an api key across repeated shares of the same
    conversation with the same prompt/chunks/source/retriever.
    """
    clauses = ["user_id = :uid", "key IS NOT NULL"]
    params: dict = {"uid": user_id}
    if prompt_pg_id is None:
        clauses.append("prompt_id IS NULL")
        # ``creative`` / ``strict`` live in ``prompt_preset`` (no prompts row).
        if prompt_preset is None:
            clauses.append("prompt_preset IS NULL")
        else:
            clauses.append("prompt_preset = :preset")
            params["preset"] = prompt_preset
    else:
        clauses.append("prompt_id = CAST(:pid AS uuid)")
        params["pid"] = prompt_pg_id
    if chunks is None:
        clauses.append("chunks IS NULL")
    else:
        clauses.append("chunks = :chunks")
        params["chunks"] = int(chunks)
    if source_pg_id is None:
        clauses.append("source_id IS NULL")
    else:
        clauses.append("source_id = CAST(:sid AS uuid)")
        params["sid"] = source_pg_id
    if retriever is None:
        clauses.append("retriever IS NULL")
    else:
        clauses.append("retriever = :retr")
        params["retr"] = retriever
    sql = (
        "SELECT * FROM agents WHERE "
        + " AND ".join(clauses)
        + " LIMIT 1"
    )
    row = conn.execute(_sql_text(sql), params).fetchone()
    if row is None:
        return None
    mapping = dict(row._mapping)
    mapping["id"] = str(mapping["id"]) if mapping.get("id") else None
    return mapping


def team_chat_link_paused(conn, team_id: Optional[Any]) -> bool:
    """Whether a chat's share link is paused because its team is locked.

    A team chat's link takes the chat outside the team, so it follows the
    team's outside policy: while the team is locked its links answer as if
    they didn't exist, and unlocking brings them back. A Personal chat
    (``team_id`` None) never depends on a team.

    Args:
        conn: Open connection.
        team_id: The conversation's ``team_id``.

    Returns:
        bool: True while the chat's team is locked.
    """
    return team_id is not None and team_policy(conn, str(team_id)) == POLICY_LOCKED


def agent_team_locked(conn, agent_id: Optional[Any], *, lock: Optional[str] = None) -> bool:
    """Whether the team that owns a chat's agent is locked.

    A chat's link carries its agent's answers outside, so the outside policy
    of the agent's team holds as well as the chat's own team's: a receiving
    team's chat on another team's agent pauses while that team is locked, as
    every other way outside to that agent does. A personal agent never
    depends on a team.

    Args:
        conn: Open connection.
        agent_id: The conversation's ``agent_id``.
        lock: ``share`` to hold the team row until the transaction ends (a write racing a lock).

    Returns:
        bool: True while the agent's team is locked.
    """
    from docsgpt.api.user.resource_access import resource_owner
    from docsgpt.workspaces.principal import team_of_principal

    if not agent_id or not looks_like_uuid(str(agent_id)):
        return False
    team_id = team_of_principal(resource_owner(conn, "agent", str(agent_id)))
    return team_id is not None and team_policy(conn, team_id, lock=lock) == POLICY_LOCKED


def chat_link_paused(conn, conversation: dict) -> bool:
    """Whether a chat's share link is paused: its team or its agent's team is locked.

    Args:
        conn: Open connection.
        conversation: The conversation row (``team_id``, ``agent_id``).

    Returns:
        bool: True while either team is locked.
    """
    return team_chat_link_paused(conn, conversation.get("team_id")) or agent_team_locked(
        conn, conversation.get("agent_id")
    )


class _ShareRefusal(NamedTuple):
    """Why a chat can't be shared: an error code, its message, and which team roles could."""

    code: str
    message: str
    who: Optional[str] = None


def _share_refusal(
    conn, conversation: dict, user: str, is_promptable: bool = False, *, lock: Optional[str] = None
) -> Optional[_ShareRefusal]:
    """Why the owner of a chat may not share it, or None.

    Who may make a team chat's link follows the team's outside policy: Admins,
    or Editors too under ``editors``; nobody while the team is locked
    (``team_locked``). Any chat, Personal included, also waits while the team
    that owns its agent is locked (``team_locked``).

    Args:
        conn: Open connection.
        conversation: The conversation row (the caller's own).
        user: The caller.
        is_promptable: A promptable link was asked for.
        lock: ``share`` to hold the policy rows until the share is written, so
            a lock set meanwhile lands first or waits for it.

    Returns:
        The refusal, or None when the share may go ahead.
    """
    from docsgpt.workspaces.roles import role_at_least, team_role_for

    if agent_team_locked(conn, conversation.get("agent_id"), lock=lock):
        return _ShareRefusal(
            CODE_TEAM_LOCKED, "The team that owns this chat's agent is locked: its answers can't be shared outside."
        )
    team_id = conversation.get("team_id")
    if not team_id:
        return None
    if is_promptable:
        return _ShareRefusal(
            "promptable_share_personal_only", "A chat in a team workspace can only be shared as a read-only link."
        )
    role = team_role_for(conn, user, str(team_id))
    policy = team_policy(conn, str(team_id), lock=lock)
    if may_take_outside(role, policy):
        return None
    if policy == POLICY_LOCKED and role_at_least(role, "editor"):
        return _ShareRefusal(CODE_TEAM_LOCKED, "This team is locked: its chats can't be shared outside it.")
    who = "admins and editors" if outside_minimum(policy) == "editor" else "admins"
    return _ShareRefusal(
        "workspace_role_required", f"Only the team's {who} can share a chat from its workspace.", who
    )


def _active_links(conn, conversation_id: str, user: str) -> list:
    """A chat's links as its owner's share dialog lists them, newest first.

    Args:
        conn: Open connection.
        conversation_id: The chat's id.
        user: The chat's owner.

    Returns:
        One dict per link. A promptable link names the caller's agent whose key
        it hands out (None for another person's, or a deleted one) and the
        caller's other links on that key.
    """
    shared_repo = SharedConversationsRepository(conn)
    agents_repo = AgentsRepository(conn)
    links = []
    for share in shared_repo.list_for_conversation(conversation_id):
        agent, other_links = None, []
        key = share.get("api_key") if share["is_promptable"] else None
        if key:
            row = agents_repo.find_by_key(key)
            if row and row.get("user_id") == user:
                agent = {"id": str(row["id"]), "name": row.get("name"), "agent_type": row.get("agent_type")}
            other_links = [
                {"conversation_name": other.get("conversation_name"), "created_at": other["created_at"]}
                for other in shared_repo.list_by_api_key(key, user)
                if other["id"] != share["id"]
            ]
        links.append(
            {
                "identifier": str(share["uuid"]),
                "is_promptable": bool(share["is_promptable"]),
                "first_n_queries": share.get("first_n_queries") or 0,
                "created_at": share["created_at"],
                "agent": agent,
                "other_links": other_links,
            }
        )
    return links


@sharing_ns.route("/share")
class ShareConversation(Resource):
    share_conversation_model = api.model(
        "ShareConversationModel",
        {
            "conversation_id": fields.String(
                required=True, description="Conversation ID"
            ),
            "user": fields.String(description="User ID (optional)"),
            "prompt_id": fields.String(description="Prompt ID (optional)"),
            "chunks": fields.Integer(
                description="Chunks a promptable link retrieves, 1 to 500 (optional, default 6; clamped)"
            ),
        },
    )

    @api.doc(
        description="List a conversation's public links (its owner only) and what the caller may create",
        params={"conversation_id": "Conversation ID"},
    )
    def get(self):
        """The chat's active links, newest first, and whether the caller may make another."""
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        conversation_id = request.args.get("conversation_id")
        if not conversation_id:
            return make_response(jsonify({"success": False, "message": "conversation_id is required"}), 400)
        try:
            with db_readonly() as conn:
                conversation = ConversationsRepository(conn).get_any(conversation_id, user)
                if conversation is None:
                    return make_response(
                        jsonify({"status": "error", "message": "Conversation does not exist"}), 404
                    )
                if conversation["user_id"] != user:
                    body = {
                        "can_create": False, "can_prompt": False, "reason": CODE_NOT_OWNER, "who": None, "links": [],
                    }
                else:
                    refusal = _share_refusal(conn, conversation, user)
                    body = {
                        "can_create": refusal is None,
                        # A team chat's links are read-only whoever makes them.
                        "can_prompt": refusal is None and not conversation.get("team_id"),
                        "reason": refusal.code if refusal else None,
                        "who": refusal.who if refusal else None,
                        "links": _active_links(conn, str(conversation["id"]), user),
                    }
            return make_response(jsonify({"success": True, **body}), 200)
        except Exception as err:
            current_app.logger.error(f"Error listing share links: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)

    @api.expect(share_conversation_model)
    @api.doc(description="Share a conversation")
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        data = request.get_json()
        required_fields = ["conversation_id"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        is_promptable = request.args.get("isPromptable", type=inputs.boolean)
        if is_promptable is None:
            return make_response(
                jsonify({"success": False, "message": "isPromptable is required"}), 400
            )
        conversation_id = data["conversation_id"]

        try:
            with db_session() as conn:
                conv_repo = ConversationsRepository(conn)
                shared_repo = SharedConversationsRepository(conn)
                agents_repo = AgentsRepository(conn)

                conversation = conv_repo.get_any(conversation_id, user)
                if conversation is None:
                    return make_response(
                        jsonify(
                            {
                                "status": "error",
                                "message": "Conversation does not exist",
                            }
                        ),
                        404,
                    )
                if conversation["user_id"] != user:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "error": CODE_NOT_OWNER,
                                "message": "Only the chat's owner can share it.",
                            }
                        ),
                        403,
                    )
                conv_pg_id = str(conversation["id"])
                # Outward exposure belongs to the team: a team chat's link is
                # a read-only snapshot made by whom its outside policy allows;
                # the promptable link, which mints an agent and key, stays Personal.
                if refusal := _share_refusal(conn, conversation, user, is_promptable, lock="share"):
                    return make_response(
                        jsonify({"success": False, "error": refusal.code, "message": refusal.message}), 403
                    )
                current_n_queries = conv_repo.message_count(conv_pg_id)

                if is_promptable:
                    prompt_id_raw = data.get("prompt_id", "default")
                    chunks_int = _share_chunks(data.get("chunks"))

                    prompt_pg_id = _resolve_prompt_pg_id(conn, prompt_id_raw, user)
                    prompt_preset = (
                        str(prompt_id_raw) if str(prompt_id_raw) in STORED_PROMPT_PRESETS else None
                    )
                    source_pg_id = _resolve_source_pg_id(
                        conn, data.get("source"), user
                    )
                    retriever = data.get("retriever")
                    # The link hands its agent's API key to every browser that
                    # opens it: never with someone else's source.
                    borrowed = borrowed_refs(conn, user, [("source", source_pg_id)] if source_pg_id else [])
                    if borrowed:
                        body, status = borrowed_refusal(conn, borrowed, user)
                        source = body["resources"][0]
                        owner = source["owner"]["label"] or "someone else"
                        body["message"] = body["error"] = (
                            f'A promptable link can\'t use the source "{source["name"]}" from {owner}: anyone '
                            "who opens the link can search it. Share without that source, or pick one of your own."
                        )
                        return make_response(jsonify(body), status)

                    reusable = _find_reusable_share_agent(
                        conn, user,
                        prompt_pg_id=prompt_pg_id,
                        chunks=chunks_int,
                        source_pg_id=source_pg_id,
                        retriever=retriever,
                        prompt_preset=prompt_preset,
                    )
                    if reusable:
                        api_uuid = reusable.get("key")
                    else:
                        api_uuid = str(uuid.uuid4())
                        name = (conversation.get("name") or "") + "(shared)"
                        agents_repo.create(
                            user,
                            name,
                            "published",
                            key=api_uuid,
                            agent_type="classic",
                            retriever=retriever,
                            chunks=chunks_int,
                            prompt_id=prompt_pg_id or prompt_preset,
                            source_id=source_pg_id,
                            # The share's agent starts from the admin's default guardrails.
                            config=agent_defaults.seed(conn, None),
                        )

                    share = shared_repo.get_or_create(
                        conv_pg_id,
                        user,
                        is_promptable=True,
                        first_n_queries=current_n_queries,
                        api_key=api_uuid,
                        prompt_id=prompt_pg_id,
                        chunks=chunks_int,
                    )
                    return make_response(
                        jsonify(
                            {
                                "success": True,
                                "identifier": str(share["uuid"]),
                            }
                        ),
                        201 if reusable is None else 200,
                    )

                # Non-promptable share path.
                share = shared_repo.get_or_create(
                    conv_pg_id,
                    user,
                    is_promptable=False,
                    first_n_queries=current_n_queries,
                    api_key=None,
                )
                return make_response(
                    jsonify(
                        {
                            "success": True,
                            "identifier": str(share["uuid"]),
                        }
                    ),
                    201,
                )
        except Exception as err:
            current_app.logger.error(
                f"Error sharing conversation: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)


@sharing_ns.route("/share/<string:identifier>")
class RevokeShareLink(Resource):
    @api.doc(description="Revoke one public link of a conversation the caller owns")
    def delete(self, identifier: str):
        """Delete one link. The chat, its other links and the agent behind a promptable one stay."""
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        try:
            with db_session() as conn:
                shared_repo = SharedConversationsRepository(conn)
                share = shared_repo.find_by_uuid(identifier)
                # Owning the chat is enough, whatever the team's role or policy:
                # nobody else could take the page down. Someone else's link
                # answers like one that doesn't exist.
                owned = share and ConversationsRepository(conn).get_owned(str(share["conversation_id"]), user)
                if not owned or not shared_repo.delete(identifier):
                    return make_response(jsonify({"success": False, "error": "not_found"}), 404)
            return make_response(jsonify({"success": True}), 200)
        except Exception as err:
            current_app.logger.error(f"Error revoking a share link: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)


@sharing_ns.route("/shared_conversation/<string:identifier>")
class GetPubliclySharedConversations(Resource):
    @api.doc(description="Get publicly shared conversations by identifier")
    def get(self, identifier: str):
        try:
            with db_readonly() as conn:
                shared_repo = SharedConversationsRepository(conn)
                conv_repo = ConversationsRepository(conn)
                attach_repo = AttachmentsRepository(conn)

                shared = shared_repo.find_by_uuid(identifier)
                if not shared or not shared.get("conversation_id"):
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "error": "might have broken url or the conversation does not exist",
                            }
                        ),
                        404,
                    )
                conv_pg_id = str(shared["conversation_id"])
                owner_user = shared.get("user_id")

                conversation = link_conversation(conn, shared)
                if conversation is None:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "error": "might have broken url or the conversation does not exist",
                            }
                        ),
                        404,
                    )
                if chat_link_paused(conn, conversation):
                    # Answered like a link that doesn't exist: a locked team's chats, and its agent's answers,
                    # don't leave it.
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "error": "might have broken url or the conversation does not exist",
                            }
                        ),
                        404,
                    )

                messages = conv_repo.get_messages(conv_pg_id)
                conversation_queries = []
                for msg in snapshot_messages(messages, shared.get("first_n_queries")):
                    query = public_turn(msg)
                    query.update(question_parts(query["prompt"]))
                    attachments = msg.get("attachments") or []
                    if attachments:
                        attachment_details = []
                        for attachment_id in attachments:
                            try:
                                attachment = attach_repo.get_any(
                                    str(attachment_id), owner_user,
                                ) if owner_user else None
                                if attachment:
                                    # The name only: the id would let a promptable link's key open the file.
                                    attachment_details.append(
                                        {
                                            "fileName": attachment.get(
                                                "filename", "Unknown file"
                                            ),
                                        }
                                    )
                            except Exception as e:
                                current_app.logger.error(
                                    f"Error retrieving attachment {attachment_id}: {e}",
                                    exc_info=True,
                                )
                        query["attachments"] = attachment_details
                    conversation_queries.append(query)

                created = conversation.get("created_at") or conversation.get("date")
                date_iso = (
                    created.isoformat()
                    if hasattr(created, "isoformat")
                    else (str(created) if created is not None else None)
                )
                res = {
                    "success": True,
                    "queries": conversation_queries,
                    "title": conversation.get("name"),
                    "timestamp": date_iso,
                }
                if shared.get("is_promptable") and shared.get("api_key"):
                    res["api_key"] = shared["api_key"]
                return make_response(jsonify(res), 200)
        except Exception as err:
            current_app.logger.error(
                f"Error getting shared conversation: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
