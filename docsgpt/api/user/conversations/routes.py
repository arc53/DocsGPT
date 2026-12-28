"""Conversation management routes."""

import datetime

from flask import current_app, jsonify, make_response, request
from flask_restx import fields, Namespace, Resource
from sqlalchemy import text as sql_text

from docsgpt.api import api
from docsgpt.api.audit import record_event
from docsgpt.api.answer.services.compression.types import is_compression_summary_row
from docsgpt.api.answer.services.continuation_service import RETIRED_EXPIRED, paused_message_view
from docsgpt.api.answer.services.conversation_service import (
    TERMINATED_RESPONSE_PLACEHOLDER,
)
from docsgpt.api.pat.rules import used_by_agent_allowlist
from docsgpt.api.user.conversations.agent_links import agent_link_tokens
from docsgpt.api.user.sharing.snapshot import key_may_use_conversation
from docsgpt.person_requests.chat import is_request_turn, outside_metadata
from docsgpt.storage.db.base_repository import looks_like_uuid, row_to_dict
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.attachments import AttachmentsRepository
from docsgpt.storage.db.repositories.conversations import (
    ConversationsRepository,
    conversation_workspace,
    team_visible_sql,
)
from docsgpt.storage.db.repositories.message_events import MessageEventsRepository
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.utils import check_required_fields
from docsgpt.workspaces.context import WorkspaceError, current_workspace

conversations_ns = Namespace(
    "conversations", description="Conversation management operations", path="/api"
)


@conversations_ns.route("/delete_conversation")
class DeleteConversation(Resource):
    @api.doc(
        description="Deletes a conversation by ID",
        params={"id": "The ID of the conversation to delete"},
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        conversation_id = request.args.get("id")
        if not conversation_id:
            return make_response(
                jsonify({"success": False, "message": "ID is required"}), 400
            )
        user_id = decoded_token["sub"]
        try:
            with db_session() as conn:
                repo = ConversationsRepository(conn)
                conv = repo.get_any(conversation_id, user_id)
                if conv is not None:
                    repo.delete(str(conv["id"]), user_id)
                    record_event(
                        conn,
                        "conversation.deleted",
                        actor=user_id,
                        conversation_id=str(conv["id"]),
                    )
        except Exception as err:
            current_app.logger.error(
                f"Error deleting conversation: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@conversations_ns.route("/delete_all_conversations")
class DeleteAllConversations(Resource):
    @api.doc(
        description=(
            "Deletes all of the caller's listed conversations (the chat list) in the current workspace (the "
            "workspace header; Personal without it). Conversations made through an agent's API key, widget or "
            "share link are kept. A team's needs current membership (404 otherwise)."
        ),
    )
    def delete(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user_id = decoded_token.get("sub")
        try:
            with db_session() as conn:
                try:
                    workspace = current_workspace(conn)
                except WorkspaceError as err:
                    return err.response()
                deleted = ConversationsRepository(conn).delete_all_for_user(user_id, workspace.team_id)
                # Nothing deleted is not an event; the endpoint is idempotent
                # and a row here would render as a destructive action.
                if deleted:
                    record_event(
                        conn,
                        "conversation.deleted_all",
                        actor=user_id,
                        deleted=deleted,
                        team_id=workspace.team_id,
                    )
        except Exception as err:
            current_app.logger.error(
                f"Error deleting all conversations: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


def _parse_list_limit(raw: str | None, default: int = 30) -> int:
    """Parse a ``limit`` query param, clamped to 1..100.

    Args:
        raw: The raw query-string value, or ``None``.
        default: Value used when ``raw`` is missing or not an integer.

    Returns:
        The clamped limit.
    """
    try:
        limit = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        limit = default
    return max(1, min(limit, 100))


def _parse_cursor_date(raw: str | None) -> datetime.datetime | None:
    """Parse an ISO-8601 keyset cursor timestamp.

    A naive value is taken as UTC. A ``+`` offset that arrived unencoded in
    the query string (decoded to a space) is repaired before giving up.

    Args:
        raw: The raw ``before`` query-string value, or ``None``.

    Returns:
        A timezone-aware datetime, or ``None`` if ``raw`` is missing or invalid.
    """
    if not raw:
        return None
    for candidate in (raw, raw.replace(" ", "+")):
        try:
            parsed = datetime.datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed
    return None


@conversations_ns.route("/get_conversations")
class GetConversations(Resource):
    @api.doc(
        description=(
            "Retrieve the user's sidebar conversations (visibility = listed) in the "
            "workspace the X-DocsGPT-Workspace header names (Personal without it), "
            "newest first, ordered by ``date`` DESC then ``id`` DESC. Each item "
            "carries ``date`` (ISO-8601) and ``workspace`` ({kind, team_id}). To page "
            "older conversations, pass the last item's ``date`` and ``id`` as "
            "``before`` and ``before_id``. Invalid params are ignored. A team the "
            "caller is not in answers 404 workspace_not_found."
        ),
        params={
            "limit": "Maximum number of results (default 30, clamped to 1-100)",
            "before": "Keyset cursor: ISO-8601 ``date`` of the last item seen (needs before_id)",
            "before_id": "Keyset cursor: ``id`` of the last item seen (needs before)",
        },
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user_id = decoded_token.get("sub")
        limit = _parse_list_limit(request.args.get("limit"))
        before = _parse_cursor_date(request.args.get("before"))
        before_id = request.args.get("before_id")
        if before is None or not looks_like_uuid(before_id):
            before, before_id = None, None
        try:
            with db_readonly() as conn:
                try:
                    workspace = current_workspace(conn)
                except WorkspaceError as err:
                    return err.response()
                conversations = ConversationsRepository(conn).list_for_user(
                    user_id, limit=limit, before=before, before_id=before_id, team_id=workspace.team_id
                )
                links = agent_link_tokens(conn, user_id, conversations, used_by_agent_allowlist(request))
            list_conversations = [
                {
                    "id": str(conversation["id"]),
                    "name": conversation["name"],
                    "agent_id": (
                        str(conversation["agent_id"])
                        if conversation.get("agent_id")
                        else None
                    ),
                    "is_shared_usage": conversation.get("is_shared_usage", False),
                    # The agent's live link, never a copy stored on the chat.
                    "shared_token": links.get(str(conversation["id"])),
                    "date": conversation.get("date"),
                    # A message landed the user has not seen (cleared by
                    # POST /api/conversations/<id>/read).
                    "unread": conversation.get("unread_at") is not None,
                    "workspace": conversation_workspace(conversation),
                }
                for conversation in conversations
            ]
        except Exception as err:
            current_app.logger.error(
                f"Error retrieving conversations: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify(list_conversations), 200)


@conversations_ns.route("/search_conversations")
class SearchConversations(Resource):
    @staticmethod
    def _build_match_snippet(text_value: str, query: str, radius: int = 60) -> str:
        if not text_value:
            return ""
        idx = text_value.lower().find(query.lower())
        if idx == -1:
            snippet = text_value[: radius * 2]
            return snippet + ("…" if len(text_value) > len(snippet) else "")
        start = max(0, idx - radius)
        end = min(len(text_value), idx + len(query) + radius)
        snippet = text_value[start:end]
        if start > 0:
            snippet = "…" + snippet
        if end < len(text_value):
            snippet = snippet + "…"
        return snippet

    @api.doc(
        description=(
            "Search the authenticated user's conversations by name or "
            "message content (case-insensitive substring match). Mirrors "
            "the visibility and workspace filter and response shape of /get_conversations, "
            "and additionally returns ``match_field`` (``name``, ``prompt`` "
            "or ``response``) and ``match_snippet`` (a short excerpt of the "
            "matched text centered on the query) for each result."
        ),
        params={
            "q": "Search term (required)",
            "limit": "Maximum number of results to return (default 30, max 100)",
        },
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        query = (request.args.get("q") or "").strip()
        if not query:
            return make_response(
                jsonify({"success": False, "message": "q is required"}), 400
            )
        try:
            limit = int(request.args.get("limit", 30))
        except (TypeError, ValueError):
            limit = 30
        limit = max(1, min(limit, 100))
        user_id = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                try:
                    workspace = current_workspace(conn)
                except WorkspaceError as err:
                    return err.response()
                conversations = ConversationsRepository(conn).search_for_user(
                    user_id, query, limit=limit, team_id=workspace.team_id
                )
                links = agent_link_tokens(conn, user_id, conversations, used_by_agent_allowlist(request))
            list_conversations = [
                {
                    "id": str(conversation["id"]),
                    "name": conversation["name"],
                    "agent_id": (
                        str(conversation["agent_id"])
                        if conversation.get("agent_id")
                        else None
                    ),
                    "is_shared_usage": conversation.get("is_shared_usage", False),
                    # The agent's live link, never a copy stored on the chat.
                    "shared_token": links.get(str(conversation["id"])),
                    "match_field": conversation.get("match_field"),
                    "match_snippet": self._build_match_snippet(
                        conversation.get("match_text") or "", query
                    ),
                    "workspace": conversation_workspace(conversation),
                }
                for conversation in conversations
            ]
        except Exception as err:
            current_app.logger.error(
                f"Error searching conversations: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify(list_conversations), 200)


@conversations_ns.route("/get_single_conversation")
class GetSingleConversation(Resource):
    @api.doc(
        description="Retrieve a single conversation by ID",
        params={"id": "The conversation ID"},
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        conversation_id = request.args.get("id")
        if not conversation_id:
            return make_response(
                jsonify({"success": False, "message": "ID is required"}), 400
            )
        user_id = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                repo = ConversationsRepository(conn)
                conversation = repo.get_any(conversation_id, user_id)
                if not conversation:
                    return make_response(jsonify({"status": "not found"}), 404)
                conv_pg_id = str(conversation["id"])
                messages = repo.get_messages(conv_pg_id)
                link = agent_link_tokens(conn, user_id, [conversation], used_by_agent_allowlist(request)).get(conv_pg_id)
                # Someone the chat is shared with reads a request as a share's reader does: never who was
                # asked, who answered or the comment.
                outsider = str(conversation.get("user_id")) != str(user_id)

                # Resolve attachment details (id, fileName) for each message.
                attachments_repo = AttachmentsRepository(conn)
                queries = []
                for msg in messages:
                    metadata = msg.get("metadata") or {}
                    hide_prompt = outsider and is_request_turn(metadata)
                    if outsider:
                        metadata = outside_metadata(metadata)
                    query = {
                        # The rest of a run after its request: the prompt names the answer and the comment.
                        "prompt": "" if hide_prompt else msg.get("prompt"),
                        "response": msg.get("response"),
                        "thought": msg.get("thought"),
                        "sources": msg.get("sources") or [],
                        "tool_calls": msg.get("tool_calls") or [],
                        "timestamp": msg.get("timestamp"),
                        "model_id": msg.get("model_id"),
                        # Lets the client distinguish placeholder rows from
                        # finalised answers and tail-poll in-flight ones.
                        "message_id": str(msg["id"]) if msg.get("id") else None,
                        "status": msg.get("status"),
                        "request_id": msg.get("request_id"),
                        "last_heartbeat_at": metadata.get("last_heartbeat_at"),
                        # Surfaced from metadata so the chat can render a
                        # workflow run's produced artifacts on reload.
                        "workflow_run_id": metadata.get("workflow_run_id"),
                        # The order the answer's parts streamed in, so a
                        # reload lays out text, reasoning and tool calls as live.
                        "segments": metadata.get("segments"),
                    }
                    if (
                        metadata.get("resume_retryable") and not outsider
                        and PendingToolStateRepository(conn).message_pause(conv_pg_id, user_id, query["message_id"])
                    ):
                        # Failed before accepting a decision. The same message
                        # still owns the pause, so let the client tail it.
                        query["status"] = "streaming"
                    if metadata:
                        query["metadata"] = metadata
                    # A summary row an earlier version stored: the client hides
                    # it but keeps its slot, as edits and feedback address
                    # messages by position.
                    if is_compression_summary_row(msg):
                        query["compression_summary"] = True
                    # Feedback on conversation_messages is a JSONB blob with
                    # shape {"text": <str>, "timestamp": <iso>}. The legacy
                    # frontend consumed a flat scalar feedback string, so
                    # unwrap the ``text`` field for compat.
                    feedback = msg.get("feedback")
                    if feedback is not None:
                        if isinstance(feedback, dict):
                            query["feedback"] = feedback.get("text")
                            if feedback.get("timestamp"):
                                query["feedback_timestamp"] = feedback["timestamp"]
                        else:
                            query["feedback"] = feedback
                    attachments = msg.get("attachments") or []
                    if attachments:
                        attachment_details = []
                        for attachment_id in attachments:
                            try:
                                att = attachments_repo.get_any(
                                    str(attachment_id), user_id
                                )
                                if att:
                                    attachment_details.append(
                                        {
                                            "id": str(att["id"]),
                                            "fileName": att.get(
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
                    queries.append(query)
        except Exception as err:
            current_app.logger.error(
                f"Error retrieving conversation: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        data = {
            "queries": queries,
            # The title, for a chat that is not in the sidebar's loaded page.
            "name": conversation.get("name"),
            "agent_id": (
                str(conversation["agent_id"]) if conversation.get("agent_id") else None
            ),
            "is_shared_usage": conversation.get("is_shared_usage", False),
            # The agent's live link, never a copy stored on the chat.
            "shared_token": link,
            # The chat's own workspace; a link to it switches the app there.
            "workspace": conversation_workspace(conversation),
        }
        if conversation.get("passthrough"):
            # The latest turn's request values (an API or widget end user's id).
            data["passthrough"] = conversation["passthrough"]
        return make_response(jsonify(data), 200)


@conversations_ns.route("/conversation_tool_result")
class ConversationToolResult(Resource):
    @api.doc(
        description=(
            "Download the whole result of a tool call that was too large for the model's context. "
            "The chat's tool step offers it when the call carries a result_ref."
        ),
        params={
            "conversation_id": "The conversation the tool call belongs to",
            "ref": "The tool call's result_ref (res-YYYYMMDD-<hex>)",
        },
    )
    def get(self):
        """Serve a stored tool result to the user whose turn stored it.

        Returns:
            The result as a JSON or text attachment, 401 without a session, 400 without a
            ``conversation_id`` or with a missing or malformed ``ref``, and 404 when the
            conversation is unknown or not the caller's to read (a malformed id included) or the
            result is unknown or past its retention.
        """
        from docsgpt.agents.tool_result_refs import conversation_result_file, is_ref

        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        conversation_id = request.args.get("conversation_id")
        ref = request.args.get("ref")
        if not conversation_id or not is_ref(ref):
            return make_response(
                jsonify({"success": False, "message": "conversation_id and a valid ref are required"}), 400
            )
        user_id = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                conversation = ConversationsRepository(conn).get_any(conversation_id, user_id)
            if not conversation:
                return make_response(jsonify({"success": False, "message": "Not found"}), 404)
            found = conversation_result_file(ref, user=user_id, conversation_id=str(conversation["id"]))
        except Exception as err:
            current_app.logger.error(f"Error reading stored tool result: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        if found is None:
            return make_response(
                jsonify({"success": False, "message": "The full result is no longer available"}), 404
            )
        body, mime_type, filename = found
        response = make_response(body, 200)
        response.headers["Content-Type"] = mime_type
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response.headers["Cache-Control"] = "private, no-store"
        return response


@conversations_ns.route("/update_conversation_name")
class UpdateConversationName(Resource):
    @api.expect(
        api.model(
            "UpdateConversationModel",
            {
                "id": fields.String(required=True, description="Conversation ID"),
                "name": fields.String(
                    required=True, description="New name of the conversation"
                ),
            },
        )
    )
    @api.doc(
        description="Updates the name of a conversation",
    )
    def post(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        data = request.get_json()
        required_fields = ["id", "name"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        user_id = decoded_token.get("sub")
        try:
            with db_session() as conn:
                repo = ConversationsRepository(conn)
                conv = repo.get_any(data["id"], user_id)
                if conv is not None:
                    repo.rename(str(conv["id"]), user_id, data["name"])
        except Exception as err:
            current_app.logger.error(
                f"Error updating conversation name: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@conversations_ns.route("/feedback")
class SubmitFeedback(Resource):
    @api.expect(
        api.model(
            "FeedbackModel",
            {
                "question": fields.String(
                    required=False, description="The user question"
                ),
                "answer": fields.String(required=False, description="The AI answer"),
                "feedback": fields.String(required=True, description="User feedback"),
                "question_index": fields.Integer(
                    required=True,
                    description="The question number in that particular conversation",
                ),
                "conversation_id": fields.String(
                    required=True, description="id of the particular conversation"
                ),
                "api_key": fields.String(description="Optional API key"),
            },
        )
    )
    @api.doc(
        description="Submit feedback for a conversation",
    )
    def post(self):
        data = request.get_json() or {}
        decoded_token = request.decoded_token
        # api_key callers (widgets) carry no JWT; resolve the key to its owner.
        key_agent = None
        api_key = data.get("api_key")
        if not decoded_token:
            if api_key:
                with db_readonly() as conn:
                    key_agent = AgentsRepository(conn).find_by_key(api_key)
            if not key_agent:
                return make_response(jsonify({"success": False}), 401)
            decoded_token = {"sub": key_agent.get("user_id")}
        required_fields = ["feedback", "conversation_id", "question_index"]
        missing_fields = check_required_fields(data, required_fields)
        if missing_fields:
            return missing_fields
        user_id = decoded_token.get("sub")
        feedback_value = data["feedback"]
        question_index = int(data["question_index"])
        # Normalize string feedback to lowercase so analytics queries
        # (which match 'like'/'dislike') count rows correctly. Tolerate
        # legacy uppercase clients on ingest. Non-string values pass through.
        if isinstance(feedback_value, str):
            feedback_value = feedback_value.lower()
        feedback_payload = (
            None
            if feedback_value is None
            else {
                "text": feedback_value,
                "timestamp": datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat(),
            }
        )
        try:
            with db_session() as conn:
                repo = ConversationsRepository(conn)
                conv = repo.get_any(data["conversation_id"], user_id)
                # A key may only rate conversations it started, and of those the ones it may continue.
                if conv is None or (
                    key_agent
                    and (
                        conv.get("api_key") != key_agent["key"]
                        or not key_may_use_conversation(conn, conv, key_agent["key"], key_agent["id"])
                    )
                ):
                    return make_response(
                        jsonify({"success": False, "message": "Not found"}), 404
                    )
                repo.set_feedback(str(conv["id"]), question_index, feedback_payload)
        except Exception as err:
            current_app.logger.error(f"Error submitting feedback: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(jsonify({"success": True}), 200)


@conversations_ns.route("/messages/<string:message_id>/tail")
class GetMessageTail(Resource):
    @api.doc(
        description=(
            "Current state of one conversation_messages row, scoped to the "
            "authenticated user. Used to reconnect to an in-flight stream "
            "after a refresh."
        ),
        params={"message_id": "Message UUID"},
    )
    def get(self, message_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        if not looks_like_uuid(message_id):
            return make_response(
                jsonify({"success": False, "message": "Invalid message id"}), 400
            )
        user_id = decoded_token.get("sub")
        try:
            with db_readonly() as conn:
                # Owner-or-shared and still in the chat's team, matching
                # ``ConversationsRepository.get``.
                row = conn.execute(
                    sql_text(
                        "SELECT m.*, c.user_id AS conversation_owner FROM conversation_messages m "
                        "JOIN conversations c ON c.id = m.conversation_id "
                        "WHERE m.id = CAST(:mid AS uuid) "
                        "AND (c.user_id = :uid OR :uid = ANY(c.shared_with)) "
                        f"AND {team_visible_sql('c', 'uid')}"
                    ),
                    {"mid": message_id, "uid": user_id},
                ).fetchone()
                if row is None:
                    return make_response(jsonify({"status": "not found"}), 404)
                msg = row_to_dict(row)
                # Mid-stream the row's response is the placeholder; rebuild
                # the live partial from the journal so /tail mirrors SSE.
                status = msg.get("status")
                response = msg.get("response")
                thought = msg.get("thought")
                sources = msg.get("sources") or []
                tool_calls = msg.get("tool_calls") or []
                segments = (msg.get("message_metadata") or {}).get("segments")
                retryable = (msg.get("message_metadata") or {}).get("resume_retryable")
                if status in ("pending", "streaming") or retryable:
                    pause = PendingToolStateRepository(conn).message_pause(msg["conversation_id"], user_id, message_id)
                    if pause:
                        expired = pause["status"] == "pending" and pause["expired"]
                        status = "complete" if expired else "streaming"
                        partial = paused_message_view(conn, pause, RETIRED_EXPIRED if expired else None)
                    elif status != "failed" and response == TERMINATED_RESPONSE_PLACEHOLDER:
                        partial = MessageEventsRepository(conn).reconstruct_partial(message_id)
                    else:
                        partial = None
                    if partial:
                        response = partial["response"]
                        thought = partial["thought"] or thought
                        sources = partial["sources"] if pause else partial["sources"] or sources
                        tool_calls = partial["tool_calls"] if pause else partial["tool_calls"] or tool_calls
                        segments = partial["segments"] or None
        except Exception as err:
            current_app.logger.error(
                f"Error tailing message {message_id}: {err}", exc_info=True
            )
            return make_response(jsonify({"success": False}), 400)
        metadata = msg.get("message_metadata") or {}
        if str(msg.get("conversation_owner")) != str(user_id):
            # Someone the chat is shared with: the request's status, title and deadline only.
            metadata = outside_metadata(metadata)
        return make_response(
            jsonify(
                {
                    "message_id": str(msg["id"]),
                    "status": status,
                    "response": response,
                    "thought": thought,
                    "sources": sources,
                    "tool_calls": tool_calls,
                    "segments": segments,
                    "request_id": msg.get("request_id"),
                    "last_heartbeat_at": metadata.get("last_heartbeat_at"),
                    "error": metadata.get("error"),
                    # Curated failures carry a code (context_length_exceeded)
                    # the chat acts on; older rows have none.
                    "error_code": metadata.get("error_code"),
                    # The values the curated text is built from, so the
                    # chat can word it in the user's language.
                    "error_params": metadata.get("error_params"),
                    # A turn (or the rest of a run, in a new message) that
                    # stopped at an Ask a Person step: the chat draws its
                    # request card from this, as it does on a reload.
                    "person_request": metadata.get("person_request"),
                    "workflow_run_id": metadata.get("workflow_run_id"),
                }
            ),
            200,
        )
