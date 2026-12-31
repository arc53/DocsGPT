import logging
import traceback
from typing import Any, List, Optional

from flask import jsonify, make_response, request, Response
from flask_restx import fields, Resource

from docsgpt.agents.context_overflow import ContextOverflowError
from docsgpt.llm.llm_creator import ModelNotAvailableError
from docsgpt.api import api

from docsgpt.api.answer.routes.base import answer_ns, BaseAnswerResource, UsageRefused

from docsgpt.api.answer.services.continuation_service import (
    NOT_PENDING_CODE,
    NOT_PENDING_MESSAGE,
    RESUME_IN_PROGRESS_MESSAGE,
    ContinuationNotPendingError,
    InvalidToolActionsError,
    ResumeInProgressError,
    ResumeModelUnavailableError,
)
from docsgpt.api.answer.services.persistence_policy import resolve_persistence
from docsgpt.api.owner_pause import AgentPausedError
from docsgpt.api.answer.services.stream_processor import (
    AgentUnavailableError,
    ChatWorkspaceError,
    StreamProcessor,
    UnfinishedWorkflowError,
    flush_trace_after_request,
)
from docsgpt.error import bounded_error_text
from docsgpt.storage.db import request_memo
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.session import db_readonly
from docsgpt.streaming.sse_keepalive import with_sse_keepalive

logger = logging.getLogger(__name__)

#: The code of a refused edit or retry that would delete a turn waiting for a person.
REQUEST_OPEN_CODE = "request_open"
#: The code of an edit or retry refused because its open requests could not be checked; it may be sent again.
REQUEST_CHECK_FAILED_CODE = "request_check_failed"


class OpenRequestCheckError(Exception):
    """The open requests an edit would delete could not be looked up, so the edit may not go ahead."""


def is_message_position(index: Any) -> bool:
    """Whether ``index`` names a message position: a non-negative int, and not a bool.

    Args:
        index: The request's ``index`` value.

    Returns:
        True for a position an edit or retry may start at.
    """
    return isinstance(index, int) and not isinstance(index, bool) and index >= 0


def open_requests_an_edit_deletes(conversation_id: Optional[str], user_id: Optional[str], index: Any) -> List[str]:
    """The open person requests an edit or retry at ``index`` would delete the turns of.

    Such a request would stay open in Activity while its turn is gone, and its answer would land in a
    rewritten chat. Nothing else refuses the deletion, so a lookup that fails refuses the edit too.

    Args:
        conversation_id: The chat edited.
        user_id: The caller; a chat they can't read finds nothing.
        index: The first message position the edit replaces.

    Returns:
        The open requests' ids; empty when the edit may go ahead.

    Raises:
        OpenRequestCheckError: The lookup failed.
    """
    if not conversation_id or not user_id or not is_message_position(index):
        return []
    try:
        with db_readonly() as conn:
            conversation = ConversationsRepository(conn).get_any(str(conversation_id), user_id)
            if conversation is None:
                return []
            return PersonRequestsRepository(conn).open_in_conversation_from(str(conversation["id"]), index)
    except Exception as error:
        logger.warning("Could not check chat %s for open requests before an edit", conversation_id, exc_info=True)
        raise OpenRequestCheckError() from error


@answer_ns.route("/stream")
class StreamResource(Resource, BaseAnswerResource):
    def __init__(self, *args, **kwargs):
        Resource.__init__(self, *args, **kwargs)
        BaseAnswerResource.__init__(self)

    stream_model = answer_ns.model(
        "StreamModel",
        {
            "question": fields.String(
                required=True, description="Question to be asked"
            ),
            "history": fields.List(
                fields.String,
                required=False,
                description="Conversation history (only for new conversations)",
            ),
            "conversation_id": fields.String(
                required=False,
                description=(
                    "Existing conversation ID (loads history). With an api_key, it must be a conversation of the "
                    "key's agent"
                ),
            ),
            "share_link_id": fields.String(
                required=False,
                description=(
                    "The promptable share link the question is asked through, with the link's api_key. The history "
                    "is then the link's snapshot and the conversation's stored turns; `history` is ignored"
                ),
            ),
            "skip_pause_expires_at": fields.String(
                required=False,
                description=(
                    "To skip a displayed pause with a new question, send its exact expires_at value. "
                    "If that round is no longer pending, the request returns 409 without sending the question."
                ),
            ),
            "prompt_id": fields.String(
                required=False, default="default", description="Prompt ID"
            ),
            "chunks": fields.Integer(
                required=False, default=6, description="Number of chunks"
            ),
            "retriever": fields.String(required=False, description="Retriever type"),
            "api_key": fields.String(required=False, description="API key"),
            "agent_id": fields.String(required=False, description="Agent ID"),
            "active_docs": fields.String(
                required=False, description="Active documents"
            ),
            "active_folders": fields.List(
                fields.String,
                required=False,
                description=(
                    "Agentless chats only: the caller's own source folders to search as a whole, every source "
                    "filed in them (subfolders included), unioned with active_docs. Ignored when an agent answers"
                ),
            ),
            "isNoneDoc": fields.Boolean(
                required=False, description="Flag indicating if no document is used"
            ),
            "index": fields.Integer(
                required=False, description="Index of the query to update"
            ),
            "save_conversation": fields.Boolean(
                required=False,
                description=(
                    "Deprecated, no effect: conversations always persist. "
                    "Use `visibility` to control sidebar listing."
                ),
            ),
            "visibility": fields.String(
                required=False,
                default="hidden",
                description=(
                    "'listed' shows the conversation in the owner's sidebar; "
                    "any other value (or omitting it) persists it hidden."
                ),
            ),
            "model_id": fields.String(
                required=False,
                description="Model ID to use for this request",
            ),
            "attachments": fields.List(
                fields.String, required=False, description="List of attachment IDs"
            ),
            "slider_values": fields.List(
                fields.Raw,
                required=False,
                description=(
                    "Sliders the reader moved in a visual of this chat, at most 10: {visual: the visual's title, "
                    "label, value: a number as text, such as '20,000'}, and at most 10 results that such a visual "
                    "then showed, each also with result: true. They become part of the question"
                ),
            ),
            "passthrough": fields.Raw(
                required=False,
                description="Dynamic parameters to inject into prompt template",
            ),
            "timezone": fields.String(
                required=False,
                description=(
                    "IANA time zone (such as 'Europe/Berlin') of the prompt's system.local_date, "
                    "system.local_time and system.timezone. Left out, or not a known zone: UTC"
                ),
            ),
            "capabilities": fields.List(
                fields.String,
                required=False,
                description=(
                    "What this client can render. 'forms': the assistant may ask clarifying questions "
                    "(ask_user), which pause the turn on an awaiting_answer tool call carrying `message` and "
                    "`questions`; resume it with tool_actions [{call_id, answer}] or [{call_id, skipped: true}]. "
                    "Optional and not enforced: unknown values are ignored, and without 'forms' the assistant "
                    "never asks and answers as usual."
                ),
            ),
        },
    )

    @api.expect(stream_model)
    @api.doc(description="Stream a response based on the question and retriever")
    def post(self):
        data = request.get_json()
        if error := self.validate_request(data, "index" in data):
            return error
        # An edit or retry deletes the messages from ``index`` on: a value that is no position (``true``
        # would truncate after message 0) is refused before anything reads or writes the chat.
        if data.get("index") is not None and not is_message_position(data["index"]):
            return make_response(
                jsonify({"success": False, "message": "index must be a non-negative integer"}), 400
            )
        decoded_token = getattr(request, "decoded_token", None)
        processor = StreamProcessor(data, decoded_token, trace_source="stream")
        flush_trace_after_request(processor)

        try:
            # ---- Continuation mode ----
            if data.get("tool_actions"):
                (
                    agent,
                    messages,
                    tools_dict,
                    pending_tool_calls,
                    tool_actions,
                    reasoning_content,
                ) = processor.resume_from_tool_actions(
                    data["tool_actions"], data["conversation_id"]
                )
                if not processor.decoded_token:
                    processor.release_resume_claim(data["conversation_id"])
                    return Response(
                        self.error_stream_generate("Unauthorized"),
                        status=401,
                        mimetype="text/event-stream",
                    )
                if error := self.check_usage_on_resume(
                    processor, data["conversation_id"]
                ):
                    return error
                return Response(
                    with_sse_keepalive(
                        request_memo.carry(self.complete_stream(
                            question="",
                            agent=agent,
                            conversation_id=processor.conversation_id,
                            user_api_key=processor.agent_config.get("user_api_key"),
                            decoded_token=processor.decoded_token,
                            agent_id=processor.agent_id,
                            model_id=processor.model_id,
                            model_user_id=processor.model_user_id,
                            trace=processor.handoff_trace(),
                            passthrough=processor.passthrough,
                            _continuation={
                                "messages": messages,
                                "tools_dict": tools_dict,
                                "pending_tool_calls": pending_tool_calls,
                                "tool_actions": tool_actions,
                                "reserved_message_id": processor.reserved_message_id,
                                "request_id": processor.request_id,
                                "reasoning_content": reasoning_content,
                                "prior_tool_calls": processor.prior_tool_calls,
                                "resume_claim": processor.resume_claim,
                                "prior_turn": processor.prior_turn,
                            },
                        )),
                    ),
                    mimetype="text/event-stream",
                )

            # ---- Normal mode ----
            # Limits are checked as soon as the caller and agent are known,
            # before setup reaches a model.
            processor.setup_gate = self.setup_gate
            agent = processor.build_agent(data["question"])
            if not processor.decoded_token:
                return Response(
                    self.error_stream_generate("Unauthorized"),
                    status=401,
                    mimetype="text/event-stream",
                )
            try:
                open_requests = open_requests_an_edit_deletes(
                    processor.conversation_id, processor.decoded_token.get("sub"), data.get("index")
                )
            except OpenRequestCheckError:
                return Response(
                    self.error_stream_generate(
                        "Could not check this chat for requests waiting for a person. Try again.",
                        code=REQUEST_CHECK_FAILED_CODE,
                    ),
                    status=503,
                    mimetype="text/event-stream",
                )
            if open_requests:
                return Response(
                    self.error_stream_generate(
                        "This chat waits for a person's answer. Earlier messages can be edited once the "
                        "request is answered or cancelled.",
                        code=REQUEST_OPEN_CODE,
                    ),
                    status=409,
                    mimetype="text/event-stream",
                )

            if processor.setup_gate_passed is not True and (
                error := self.check_usage(
                    processor.agent_config,
                    processor.decoded_token,
                    agent_id=processor.agent_id,
                )
            ):
                return error
            should_persist, visibility = resolve_persistence(
                visibility_flag=data.get("visibility"),
                persist_flag=data.get("persist"),
            )
            return Response(
                with_sse_keepalive(
                    request_memo.carry(self.complete_stream(
                        question=data["question"],
                        agent=agent,
                        conversation_id=processor.conversation_id,
                        user_api_key=processor.agent_config.get("user_api_key"),
                        decoded_token=processor.decoded_token,
                        index=data.get("index"),
                        should_persist=should_persist,
                        visibility=visibility,
                        attachment_ids=data.get("attachments", []),
                        agent_id=processor.agent_id,
                        is_shared_usage=processor.is_shared_usage,
                        model_id=processor.model_id,
                        model_user_id=processor.model_user_id,
                        request_id=processor.request_id,
                        trace=processor.handoff_trace(),
                        passthrough=processor.passthrough,
                        workspace_team_id=processor.workspace_team_id,
                    )),
                ),
                mimetype="text/event-stream",
            )
        except UsageRefused as refused:
            # A limit used up, found before setup reached a model.
            return refused.response
        except (ContextOverflowError, ModelNotAvailableError) as e:
            # Setup failed before a provider call. Return a curated reason and remedy.
            logger.info("/stream - cannot start the turn: %s", bounded_error_text(e))
            return Response(
                self.curated_error_stream_generate(e),
                status=400,
                mimetype="text/event-stream",
            )
        except UnfinishedWorkflowError as e:
            # A draft workflow agent whose stored graph isn't finished. Nothing ran.
            return Response(
                self.error_stream_generate(e.message, code=e.code),
                status=400,
                mimetype="text/event-stream",
            )
        except AgentPausedError as e:
            # The agent's owner is deactivated: its link and key are paused. Nothing ran.
            return Response(
                self.error_stream_generate(e.message, code=e.code),
                status=403,
                mimetype="text/event-stream",
            )
        except AgentUnavailableError as e:
            # The agent is gone or no longer lets the caller in (a link turned
            # off or replaced). Nothing ran.
            return Response(
                self.error_stream_generate(e.message, code=e.code),
                status=403,
                mimetype="text/event-stream",
            )
        except ChatWorkspaceError as e:
            # A team the caller is not in, or an agent from another workspace. Nothing ran.
            return Response(
                self.error_stream_generate(e.message, code=e.code),
                status=e.status,
                mimetype="text/event-stream",
            )
        except ContinuationNotPendingError:
            # A decision for a pause that is over: decided already, moved past
            # by a new turn, or expired (a stale tab). Nothing ran; the code
            # lets the chat reload the turn instead of showing a failure.
            logger.info(
                "/stream - tool actions for a pause no longer pending in conversation %s",
                data.get("conversation_id"),
            )
            return Response(
                self.error_stream_generate(NOT_PENDING_MESSAGE, code=NOT_PENDING_CODE),
                status=409,
                mimetype="text/event-stream",
            )
        except (InvalidToolActionsError, ResumeModelUnavailableError) as e:
            # Nothing ran and the pause still waits. Only send the public reason.
            logger.info(
                "/stream - tool actions refused for conversation %s: %s",
                data.get("conversation_id"),
                e.message,
            )
            return Response(
                self.error_stream_generate(e.message, code=e.code),
                status=400,
                mimetype="text/event-stream",
            )
        except ResumeInProgressError as e:
            # Another request already owns this conversation's continuation
            # claim — an expected concurrency outcome, not a bad request. It
            # must be caught ahead of ``ValueError`` (its base class), or it
            # lands in the handler below and is reported to the user as a
            # malformed body while filling the ERROR channel with tracebacks.
            # ``/v1/chat/completions`` has answered 409 for this since
            # 2026-07-13; this is the same contract on the primary route.
            logger.warning(
                "/stream - resume already in progress for conversation %s",
                data.get("conversation_id"),
                extra={"error": str(e)},
            )
            return Response(
                self.error_stream_generate(RESUME_IN_PROGRESS_MESSAGE),
                status=409,
                mimetype="text/event-stream",
            )
        except ValueError as e:
            message = "Malformed request body"
            logger.error(
                f"/stream - error: {message} - specific error: {str(e)} - traceback: {traceback.format_exc()}",
                extra={"error": str(e), "traceback": traceback.format_exc()},
            )
            return Response(
                self.error_stream_generate(message),
                status=400,
                mimetype="text/event-stream",
            )
        except Exception as e:
            logger.error(
                f"/stream - error: {str(e)} - traceback: {traceback.format_exc()}",
                extra={"error": str(e), "traceback": traceback.format_exc()},
            )
            return Response(
                self.error_stream_generate("Unknown error occurred"),
                status=400,
                mimetype="text/event-stream",
            )
