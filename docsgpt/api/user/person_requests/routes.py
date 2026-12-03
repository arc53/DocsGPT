"""Person requests REST API: read a request, answer it, or cancel it (its starter).

A request is read by the people it asks and by the person who started the
run, while they are in its workspace; anyone else gets 404, so nobody learns
it exists. Only people answer: the routes need a signed-in session. A
personal access token is refused centrally (``api/pat/rules.py``, ``DENIED``),
since an answer is a person's decision and a script holding a token would
turn it into a rubber stamp; an agent API key, a widget or a public link has
no session here and gets 401, as they are never among the people asked.

Errors are ``{"success": false, "error": <code>, "message": <sentence>}``,
plus the request's detail (``request``) when the caller may read it, so a
late answer learns who answered first. The domain rules live in
``docsgpt.person_requests.service``; these routes only map them to HTTP.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from flask import jsonify, make_response, request
from flask_restx import Namespace, Resource, fields

from docsgpt.api import api
from docsgpt.api.user.utils import get_user_id
from docsgpt.person_requests import service
from docsgpt.person_requests.asked import may_view
from docsgpt.person_requests.serialize import serialize_request
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.session import db_readonly

logger = logging.getLogger(__name__)

person_requests_ns = Namespace(
    "person_requests", description="Requests a run makes of a person (Ask a Person)", path="/api"
)

#: HTTP status of each error code.
ERROR_STATUS = {
    "unauthorized": 401,
    service.NOT_FOUND: 404,
    service.NOT_ALLOWED: 403,
    service.NOT_STARTER: 403,
    service.BAD_REQUEST: 400,
    service.BAD_ANSWER: 400,
    service.BAD_FIELD_VALUES: 400,
    service.COMMENT_TOO_LONG: 400,
    service.ALREADY_ANSWERED: 409,
    service.EXPIRED: 409,
    service.CANCELLED: 409,
    "internal_error": 500,
}

_MESSAGES = {
    **service.ERROR_MESSAGES,
    "unauthorized": "Sign in to answer requests.",
    "internal_error": "Something went wrong; try again.",
}


def _error(code: str, *, detail: Optional[dict] = None, field_errors: Optional[list] = None):
    body: dict[str, Any] = {"success": False, "error": code, "message": _MESSAGES.get(code, code)}
    if detail is not None:
        body["request"] = detail
    if field_errors:
        body["errors"] = list(field_errors)
    return make_response(jsonify(body), ERROR_STATUS.get(code, 400))


def _reply(outcome: service.Outcome):
    if outcome.error:
        return _error(outcome.error, detail=outcome.request, field_errors=outcome.field_errors)
    return make_response(jsonify({"success": True, "request": outcome.request}), 200)


answer_model = api.model(
    "PersonRequestAnswer",
    {
        "answer": fields.String(required=True, description="The chosen answer's id (answers[].sourceHandle)."),
        "comment": fields.String(required=False, description="A comment the starter sees with the answer."),
        "field_values": fields.Raw(
            required=False, description="{field key: value} for the details the request asks for; blank = default."
        ),
    },
)


@person_requests_ns.route("/person_requests/<string:request_id>")
class PersonRequest(Resource):
    @api.doc(
        description=(
            "One request as the caller sees it: the message, answers and fields, who was asked, the deadline, "
            "and once settled who answered, with what and their comment. `you` says whether the caller was "
            "asked, started it, and may answer or cancel it now. The run and chat ids are the starter's only. "
            "404 for anyone neither asked nor its starter, or no longer in its workspace."
        )
    )
    def get(self, request_id: str):
        user_id = get_user_id()
        if not user_id:
            return _error("unauthorized")
        try:
            with db_readonly() as conn:
                row = PersonRequestsRepository(conn).get(request_id)
                if row is None or not may_view(conn, row, user_id):
                    return _error(service.NOT_FOUND)
                detail = serialize_request(conn, row, user_id)
        except Exception:
            logger.exception("reading person request %s failed", request_id)
            return _error("internal_error")
        return make_response(jsonify(detail), 200)


@person_requests_ns.route("/person_requests/<string:request_id>/answer")
class AnswerPersonRequest(Resource):
    @api.expect(answer_model)
    @api.doc(
        description=(
            "Answer a request. The first answer wins: a later one gets 409 `already_answered` with the request, "
            "which names who answered. 409 `expired` once the deadline has passed (even before the sweep ran), "
            "409 `cancelled` after the starter cancelled. 403 `not_allowed` when the caller is not asked or no "
            "longer holds the role asked; 400 `bad_answer`, `bad_field_values` (with `errors`), "
            "`comment_too_long` or `bad_request` for what was sent."
        )
    )
    def post(self, request_id: str):
        user_id = get_user_id()
        if not user_id:
            return _error("unauthorized")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _error(service.BAD_REQUEST)
        try:
            outcome = service.answer_request(
                request_id,
                user_id,
                answer=body.get("answer"),
                comment=body.get("comment"),
                field_values=body.get("field_values"),
            )
        except Exception:
            logger.exception("answering person request %s failed", request_id)
            return _error("internal_error")
        return _reply(outcome)


@person_requests_ns.route("/person_requests/<string:request_id>/cancel")
class CancelPersonRequest(Resource):
    @api.doc(
        description=(
            "Cancel a request: its starter only (403 `not_starter` for others asked), only while it is open "
            "and before its deadline (409 `already_answered`, `expired` or `cancelled` otherwise). The run "
            "that waits on it ends as cancelled."
        )
    )
    def post(self, request_id: str):
        user_id = get_user_id()
        if not user_id:
            return _error("unauthorized")
        try:
            outcome = service.cancel_request(request_id, user_id)
        except Exception:
            logger.exception("cancelling person request %s failed", request_id)
            return _error("internal_error")
        return _reply(outcome)
