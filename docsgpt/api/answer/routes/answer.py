import logging
import traceback

from flask import make_response, request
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
from docsgpt.error import bounded_error_text, user_facing_error

logger = logging.getLogger(__name__)


@answer_ns.route("/api/answer")
class AnswerResource(Resource, BaseAnswerResource):
    def __init__(self, *args, **kwargs):
        Resource.__init__(self, *args, **kwargs)
        BaseAnswerResource.__init__(self)

    answer_model = answer_ns.model(
        "AnswerModel",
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

    @api.expect(answer_model)
    @api.doc(description="Provide a response based on the question and retriever")
    def post(self):
        data = request.get_json()
        if error := self.validate_request(data):
            return error
        decoded_token = getattr(request, "decoded_token", None)
        processor = StreamProcessor(data, decoded_token, trace_source="answer")
        # ``complete_stream`` is consumed below and writes the trace itself;
        # this covers requests refused before it runs.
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
                    return make_response({"error": "Unauthorized"}, 401)
                if error := self.check_usage_on_resume(
                    processor, data["conversation_id"]
                ):
                    return error
                stream = self.complete_stream(
                    question="",
                    agent=agent,
                    conversation_id=processor.conversation_id,
                    user_api_key=processor.agent_config.get("user_api_key"),
                    decoded_token=processor.decoded_token,
                    agent_id=processor.agent_id,
                    model_id=processor.model_id,
                    trace=processor.trace,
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
                )
            else:
                # ---- Normal mode ----
                # Limits are checked as soon as the caller and agent are
                # known, before setup reaches a model.
                processor.setup_gate = self.setup_gate
                agent = processor.build_agent(data.get("question", ""))
                if not processor.decoded_token:
                    return make_response({"error": "Unauthorized"}, 401)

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
                stream = self.complete_stream(
                    question=data["question"],
                    agent=agent,
                    conversation_id=processor.conversation_id,
                    user_api_key=processor.agent_config.get("user_api_key"),
                    decoded_token=processor.decoded_token,
                    index=None,
                    should_persist=should_persist,
                    visibility=visibility,
                    attachment_ids=data.get("attachments", []),
                    agent_id=processor.agent_id,
                    is_shared_usage=processor.is_shared_usage,
                    model_id=processor.model_id,
                    request_id=processor.request_id,
                    trace=processor.trace,
                    passthrough=processor.passthrough,
                    workspace_team_id=processor.workspace_team_id,
                )

            stream_result = self.process_response_stream(stream)

            if stream_result["error"]:
                body = {"error": stream_result["error"]}
                if stream_result.get("error_code"):
                    body["code"] = stream_result["error_code"]
                if stream_result.get("error_params"):
                    body["params"] = stream_result["error_params"]
                return make_response(body, 400)

            result = {
                "conversation_id": stream_result["conversation_id"],
                "answer": stream_result["answer"],
                "sources": stream_result["sources"],
                "tool_calls": stream_result["tool_calls"],
                "thought": stream_result["thought"],
            }
            for key in ("artifacts", "attachments"):
                if stream_result.get(key):
                    result[key] = stream_result[key]

            extra_info = stream_result.get("extra")
            if extra_info:
                result.update(extra_info)
        except UsageRefused as refused:
            # A limit used up, found before setup reached a model.
            return refused.response
        except (ContextOverflowError, ModelNotAvailableError) as e:
            # Setup failed before a provider call. Return a curated reason and remedy.
            logger.info("/api/answer - cannot start the turn: %s", bounded_error_text(e))
            public = user_facing_error(e)
            body = {"error": public.message, "code": public.code}
            if public.params:
                body["params"] = public.params
            return make_response(body, 400)
        except UnfinishedWorkflowError as e:
            # A draft workflow agent whose stored graph isn't finished. Nothing ran.
            return make_response({"error": e.message, "code": e.code}, 400)
        except AgentPausedError as e:
            # The agent's owner is deactivated: its link and key are paused. Nothing ran.
            return make_response({"error": e.message, "code": e.code}, 403)
        except AgentUnavailableError as e:
            # The agent is gone or no longer lets the caller in (a link turned
            # off or replaced). Nothing ran.
            return make_response({"error": e.message, "code": e.code}, 403)
        except ChatWorkspaceError as e:
            # A team the caller is not in, or an agent from another workspace. Nothing ran.
            return make_response({"error": e.message, "code": e.code}, e.status)
        except ContinuationNotPendingError:
            # A decision for a pause that is over (decided, moved past by a new
            # turn, or expired). Nothing ran.
            logger.info(
                "/api/answer - tool actions for a pause no longer pending in conversation %s",
                data.get("conversation_id"),
            )
            return make_response(
                {"error": NOT_PENDING_MESSAGE, "code": NOT_PENDING_CODE},
                409,
            )
        except (InvalidToolActionsError, ResumeModelUnavailableError) as e:
            # Nothing ran and the pause still waits. Only send the public reason.
            logger.info(
                "/api/answer - tool actions refused for conversation %s: %s",
                data.get("conversation_id"),
                e.message,
            )
            return make_response({"error": e.message, "code": e.code}, 400)
        except ResumeInProgressError as e:
            # Another request already owns this conversation's continuation
            # claim. Same contract as ``/stream`` and ``/v1/chat/completions``:
            # an expected concurrency outcome the caller can retry, not a
            # server fault, so it must not land in the 500 handler below and
            # fill the ERROR channel with tracebacks.
            logger.warning(
                "/api/answer - resume already in progress for conversation %s",
                data.get("conversation_id"),
                extra={"error": str(e)},
            )
            return make_response(
                {"error": RESUME_IN_PROGRESS_MESSAGE, "code": "resume_in_progress"},
                409,
            )
        except Exception as e:
            logger.error(
                f"/api/answer - error: {str(e)} - traceback: {traceback.format_exc()}",
                extra={"error": str(e), "traceback": traceback.format_exc()},
            )
            return make_response({"error": "An error occurred processing your request"}, 500)
        return make_response(result, 200)
