"""Activity REST API.

``GET /api/activity/now`` is what the Now page and the sidebar marks read;
``GET /api/activity/waiting_for_you`` what the "Waiting for you" toast lists
and the workspace switcher marks count (every workspace at once).
Now, planned and history are per workspace: the ``X-DocsGPT-Workspace``
header (or ``?workspace=``) picks it, Personal without one, and a team the
caller is not in answers 404 ``workspace_not_found``.
``POST /api/messages/<id>/cancel`` stops a chat answer from outside its chat:
a stream otherwise ends only when its connection closes.
``POST /api/messages/<id>/steer`` adds an instruction to a running answer; the
run reads it at its next safe step, without restarting.
"""

from __future__ import annotations

import logging
from typing import Optional

from flask import jsonify, make_response, request
from flask_restx import Namespace, Resource, fields
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from docsgpt.activity.flags import request_stop
from docsgpt.activity.history import KINDS, STATUSES, list_history
from docsgpt.activity.now import build_now
from docsgpt.activity.planned import WindowError, build_planned, parse_window, parse_zone
from docsgpt.activity.steering import (
    MAX_INSTRUCTION_LENGTH,
    MAX_PENDING_INSTRUCTIONS,
    STEERING_CLOSED,
    STEERING_FULL,
    STEERING_QUEUED,
)
from docsgpt.activity.waiting import waiting_for_you
from docsgpt.api import api
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.conversations import team_visible_sql
from docsgpt.storage.db.repositories.steering import SteeringRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.context import WorkspaceError, current_workspace

logger = logging.getLogger(__name__)

activity_ns = Namespace("activity", description="What runs now and what is planned", path="/api")


def _user_id() -> Optional[str]:
    """The caller's user id from the decoded token, or ``None``."""
    decoded = getattr(request, "decoded_token", None)
    return decoded.get("sub") if isinstance(decoded, dict) else None


def _err(message: str, status: int, **extra):
    """A ``{"success": false, "message": ...}`` response with ``status``.

    ``extra`` adds fields such as the stable ``code`` clients translate.
    """
    return make_response(jsonify({"success": False, "message": message, **extra}), status)


@activity_ns.route("/activity/now")
class ActivityNow(Resource):
    @api.doc(
        description=(
            "What runs for the caller now (chat answers, background jobs, scheduled, webhook and "
            "workflow runs, ingests; a run waiting for someone's answer says who), what waits for them "
            "(requests they may answer, tool approvals, questions, schedules paused after failures), what runs "
            "in the next 24 hours, and the 24-hour counts."
        ),
    )
    def get(self):
        """Return the caller's Now snapshot.

        Returns:
            A Flask response with ``running``, ``needs_you``, ``up_next``,
            ``approval_conversations``, ``failed_conversations`` and ``stats``.
        """
        user_id = _user_id()
        if not user_id:
            return _err("Unauthorized", 401)
        try:
            with db_readonly() as conn:
                workspace = current_workspace(conn)
                snapshot = build_now(conn, user_id, workspace=workspace)
        except WorkspaceError as err:
            return err.response()
        except Exception:
            logger.exception("activity: building the Now snapshot failed")
            return _err("Failed to load activity", 500)
        return make_response(jsonify(snapshot), 200)


@activity_ns.route("/activity/waiting_for_you")
class ActivityWaitingForYou(Resource):
    @api.doc(
        description=(
            "What waits for the caller in every workspace they belong to, for the \"Waiting for you\" toast: open "
            "requests they may answer and their chat turns paused on a tool approval or on questions, each with "
            "its workspace, and how many wait in each workspace, for the workspace switcher (exact, where the "
            "rows stop at 50 open requests and 50 paused chats, the approval and question chats sharing those 50), "
            "with `more`, how many both leave out. Not per workspace: the workspace header is ignored."
        ),
    )
    def get(self):
        """Return what waits for the caller across workspaces.

        Returns:
            A Flask response with ``items`` (``request``, ``approval`` and ``question`` rows), ``counts``
            (``{workspaces: {"personal" | team id: {requests, turns, total}}, total}``) and ``more`` (how many
            wait past the rows).
        """
        user_id = _user_id()
        if not user_id:
            return _err("Unauthorized", 401)
        try:
            with db_readonly() as conn:
                waiting = waiting_for_you(conn, user_id)
        except Exception:
            logger.exception("activity: listing what waits across workspaces failed")
            return _err("Failed to load activity", 500)
        return make_response(jsonify(waiting), 200)


@activity_ns.route("/activity/planned")
class ActivityPlanned(Resource):
    @api.doc(
        description=(
            "The caller's calendar for a window: planned schedule runs (from cron or run_at), past "
            "and in-flight runs with their status, coming knowledge syncs (kind sync: one event each "
            "time the sources of a frequency that sync in the same hour do, or in the same day in a "
            "window longer than eight days), and monitors as date ranges. The window may span at "
            "most 62 days. A frequent schedule with more events than one schedule may list is "
            "summed up per day in tz: one event per day and routine state, with count and until."
        ),
        params={
            "from": {"description": "Window start, ISO 8601.", "required": True},
            "to": {"description": "Window end (exclusive), ISO 8601.", "required": True},
            "tz": {"description": "The viewer's IANA time zone, which days are split in (default UTC)."},
        },
    )
    def get(self):
        """Return the caller's calendar window.

        Returns:
            A Flask response with ``from``, ``to``, ``events`` (schedule and
            sync events, by ``kind``), ``monitors`` and ``truncated``, or 400
            for a bad window or time zone.
        """
        user_id = _user_id()
        if not user_id:
            return _err("Unauthorized", 401)
        try:
            start, end = parse_window(request.args.get("from"), request.args.get("to"))
            tz = parse_zone(request.args.get("tz"))
        except WindowError as exc:
            return _err(str(exc), 400)
        try:
            with db_readonly() as conn:
                workspace = current_workspace(conn)
                window = build_planned(conn, user_id, start, end, tz=tz, workspace=workspace)
        except WorkspaceError as err:
            return err.response()
        except Exception:
            logger.exception("activity: building the calendar failed")
            return _err("Failed to load the calendar", 500)
        return make_response(jsonify(window), 200)


def _int_arg(name: str, default: int) -> int:
    """Query parameter ``name`` as an int, ``default`` when absent or not a number."""
    try:
        return int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default


@activity_ns.route("/activity/history")
class ActivityHistory(Resource):
    @api.doc(
        description=(
            "The caller's finished runs of every kind, newest first: scheduled, webhook and workflow "
            "runs, background jobs, monitor wakes, and closed requests they were asked or started "
            "(status answered, expired or cancelled), with one status vocabulary."
        ),
        params={
            "kind": f"One of {', '.join(KINDS)}; all when left out.",
            "status": f"One of {', '.join(STATUSES)} (failed includes timed out); all when left out.",
            "q": "Text matched against the run, agent and conversation names.",
            "days": "How far back to look (default 30, at most 90).",
            "limit": "Rows per page (default 50, at most 200).",
            "offset": "Rows to skip.",
        },
    )
    def get(self):
        """Return one page of the caller's finished runs.

        Returns:
            A Flask response with ``runs`` and ``has_more``, or 400 for an
            unknown ``kind`` or ``status``.
        """
        user_id = _user_id()
        if not user_id:
            return _err("Unauthorized", 401)
        try:
            with db_readonly() as conn:
                workspace = current_workspace(conn)
                page = list_history(
                    conn,
                    user_id,
                    team_id=workspace.team_id,
                    kind=request.args.get("kind") or None,
                    status=request.args.get("status") or None,
                    query=request.args.get("q") or None,
                    days=_int_arg("days", 30),
                    limit=_int_arg("limit", 50),
                    offset=_int_arg("offset", 0),
                )
        except WorkspaceError as err:
            return err.response()
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception:
            logger.exception("activity: listing history failed")
            return _err("Failed to load history", 500)
        return make_response(jsonify(page), 200)


@activity_ns.route("/messages/<string:message_id>/cancel")
class MessageCancel(Resource):
    @api.doc(
        description=(
            "Stop the caller's chat answer that is still being written. The stream ends as if its "
            "client had disconnected and keeps what it wrote. Answers 202 once the request is stored; "
            "the stream sees it within a few seconds, or when a long tool call returns."
        ),
    )
    def post(self, message_id: str):
        """Ask a running answer to stop.

        Args:
            message_id: The answer's message id.

        Returns:
            202 when the stop was requested, 404 when the caller has no such
            message, 409 when it is not running (finished, or paused for a
            tool approval), 503 without Redis.
        """
        user_id = _user_id()
        if not user_id:
            return _err("Unauthorized", 401)
        if not looks_like_uuid(message_id):
            return _err("Message not found", 404)
        with db_readonly() as conn:
            row = conn.execute(
                text(
                    "SELECT m.status, EXISTS ("
                    "  SELECT 1 FROM pending_tool_state p"
                    "  WHERE p.conversation_id = m.conversation_id AND p.user_id = m.user_id"
                    "    AND p.status = 'pending'"
                    "    AND p.agent_config ->> 'reserved_message_id' = m.id::text"
                    ") AS paused "
                    "FROM conversation_messages m "
                    "WHERE m.id = CAST(:id AS uuid) AND m.user_id = :user_id"
                ),
                {"id": message_id, "user_id": user_id},
            ).first()
        if row is None:
            return _err("Message not found", 404)
        # A paused answer has no stream to see the request; the flag would
        # outlive it and stop the resumed answer, which reuses the message id.
        if row.status not in ("pending", "streaming") or row.paused:
            return _err("The answer is not running", 409)
        if not request_stop(message_id):
            return _err("Stopping is unavailable right now", 503)
        return make_response(jsonify({"success": True}), 202)


_steer_request = api.model("SteeringRequest", {
    "instruction": fields.String(
        required=True, min_length=1, max_length=MAX_INSTRUCTION_LENGTH,
        description="Non-blank steering text, trimmed before validation.",
    ),
    "steering_id": fields.String(
        min_length=1, max_length=128, description="Optional printable client ID for correlating steering events.",
    ),
})
_steer_accepted = api.model("SteeringAccepted", {"success": fields.Boolean(required=True)})
_steer_error = api.model("SteeringError", {
    "success": fields.Boolean(required=True),
    "message": fields.String(required=True),
    "code": fields.String(description="Stable refusal code."),
})


@activity_ns.route("/messages/<string:message_id>/steer")
class MessageSteer(Resource):
    @api.expect(_steer_request)
    @api.param("message_id", "UUID of an answer owned by the caller.", _in="path", required=True)
    @api.param("Authorization", "Bearer session token when authentication is enabled.", _in="header")
    @api.response(202, "Instruction queued", _steer_accepted)
    @api.response(400, "Invalid instruction or steering ID", _steer_error)
    @api.response(401, "Unauthorized", _steer_error)
    @api.response(404, "Message not found or not owned by the caller", _steer_error)
    @api.response(409, "Steering is unsupported or the answer is no longer accepting instructions", _steer_error)
    @api.response(429, "Steering queue is full", _steer_error)
    @api.response(503, "Steering storage is unavailable", _steer_error)
    @api.doc(
        description=(
            "Queue an instruction for the caller's running native chat agent. The run reads it at its next "
            "tool-round checkpoint. Instructions queued too late for another checkpoint are reported as "
            "not_applied. The endpoint returns 202 when queued, 429 when the queue is full, and 409 when "
            "steering is unsupported or the run has stopped accepting instructions."
        ),
    )
    def post(self, message_id: str):
        """Queue a steering instruction for a running answer.

        Args:
            message_id: The running answer's message id.

        Returns:
            202 when the instruction was queued and the run is still writing,
            400 for an invalid instruction or steering id, 404 when the caller has
            no such message, 409 for an unsupported run or an answer that is
            paused, finished or no longer accepting instructions,
            429 when its queue is full, 503 when the write cannot be confirmed.
        """
        user_id = _user_id()
        if not user_id:
            return _err("Unauthorized", 401, code="unauthorized")
        data = request.get_json(silent=True) or {}
        instruction = data.get("instruction") if isinstance(data, dict) else None
        if not isinstance(instruction, str) or not instruction.strip():
            return _err("An instruction is required", 400, code="instruction_required")
        instruction = instruction.replace("\x00", "").strip()
        if not instruction:
            return _err("An instruction is required", 400, code="instruction_required")
        if len(instruction) > MAX_INSTRUCTION_LENGTH:
            return _err(
                f"The instruction must be at most {MAX_INSTRUCTION_LENGTH} characters",
                400,
                code="instruction_too_long",
            )
        steering_id = data.get("steering_id") if isinstance(data, dict) else None
        if steering_id is not None and not isinstance(steering_id, str):
            return _err("A steering id must be a string", 400, code="steering_id_invalid")
        if isinstance(steering_id, str):
            steering_id = steering_id.strip()
            if not steering_id or len(steering_id) > 128 or not steering_id.isprintable():
                return _err(
                    "A steering id must be 1 to 128 printable characters",
                    400,
                    code="steering_id_invalid",
                )
        if not looks_like_uuid(message_id):
            return _err("Message not found", 404, code="message_not_found")
        from uuid import UUID

        message_id = str(UUID(message_id))
        try:
            with db_session() as conn:
                row = conn.execute(
                    text(
                        "SELECT m.status, m.steering_state, "
                        "m.message_metadata -> 'steering_supported' = 'true'::jsonb AS supported, "
                        "(SELECT p.status FROM pending_tool_state p "
                        " WHERE p.conversation_id = m.conversation_id AND p.user_id = m.user_id "
                        " AND p.status IN ('pending', 'resuming') "
                        " AND p.agent_config ->> 'reserved_message_id' = m.id::text LIMIT 1) AS tool_state "
                        "FROM conversation_messages m JOIN conversations c ON c.id = m.conversation_id "
                        "WHERE m.id = CAST(:id AS uuid) AND m.user_id = :user_id "
                        f"AND {team_visible_sql('c')} FOR UPDATE OF m"
                    ),
                    {"id": message_id, "user_id": user_id},
                ).first()
                if row is None:
                    return _err("Message not found", 404, code="message_not_found")
                if row.status not in ("pending", "streaming") or row.tool_state == "pending":
                    return _err("The answer is not running", 409, code="answer_not_running")
                if not row.supported or row.tool_state == "resuming":
                    return _err("Steering is not supported for this run", 409, code="steering_not_supported")
                outcome = SteeringRepository(conn).accept(message_id, row.steering_state, instruction, steering_id)
        except (SQLAlchemyError, OSError):
            logger.exception("Could not confirm steering acceptance for %s", message_id)
            return _err("Steering is unavailable right now", 503, code="steering_unavailable")
        if outcome == STEERING_QUEUED:
            return make_response(jsonify({"success": True}), 202)
        if outcome == STEERING_FULL:
            return _err(
                f"The answer already waits on {MAX_PENDING_INSTRUCTIONS} instructions",
                429,
                code="steering_queue_full",
            )
        if outcome == STEERING_CLOSED:
            return _err(
                "The answer is finishing and no longer takes instructions",
                409,
                code="steering_closed",
            )
        return _err("Steering is unavailable right now", 503, code="steering_unavailable")
