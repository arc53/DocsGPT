"""A source's name and description: ``PATCH /api/sources/<id>``."""

from __future__ import annotations

from typing import Any, Optional

from flask import Response, current_app, jsonify, make_response, request
from flask_restx import fields, Resource

from docsgpt.api import api
from docsgpt.api.audit import record_event
from docsgpt.api.user.resource_access import AccessDenied
from docsgpt.api.user.sources.access import denied_response, load_source
from docsgpt.api.user.sources.routes import sources_ns
from docsgpt.api.user.utils import error_response
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.session import db_session

#: Longest source name, as a source made from attachments caps it.
MAX_NAME_CHARS = 255
#: Longest description.
MAX_DESCRIPTION_CHARS = 2000


def _changes(body: Any) -> tuple[Optional[dict], Optional[Response]]:
    """The columns a body asks to change, validated, or the 400 that refuses it.

    Args:
        body: The request's JSON.

    Returns:
        ``(fields, None)`` with ``name`` (trimmed, non-empty) and/or
        ``description`` (trimmed; empty clears it to ``None``), or
        ``(None, refusal)``.
    """
    if not isinstance(body, dict) or not ({"name", "description"} & body.keys()):
        return None, error_response("Send a name or a description", 400, code="nothing_to_change")
    changes: dict = {}
    if "name" in body:
        name = body["name"].strip() if isinstance(body["name"], str) else ""
        if not name or len(name) > MAX_NAME_CHARS:
            return None, error_response(
                f"A name is 1 to {MAX_NAME_CHARS} characters", 400, code="invalid_name"
            )
        changes["name"] = name
    if "description" in body:
        description = body["description"]
        if description is not None and not isinstance(description, str):
            return None, error_response("A description is text", 400, code="invalid_description")
        description = (description or "").strip()
        if len(description) > MAX_DESCRIPTION_CHARS:
            return None, error_response(
                f"A description is at most {MAX_DESCRIPTION_CHARS} characters", 400, code="invalid_description"
            )
        changes["description"] = description or None
    return changes, None


@sources_ns.route("/sources/<string:source_id>")
class SourceDetails(Resource):
    details_model = api.model(
        "SourceDetailsModel",
        {
            "name": fields.String(description=f"The new name, 1 to {MAX_NAME_CHARS} characters"),
            "description": fields.String(
                description=f"A note about the source, at most {MAX_DESCRIPTION_CHARS} characters; empty clears it"
            ),
        },
    )

    @api.expect(details_model)
    @api.doc(
        description=(
            "Rename a source or change its description. Owner or editor (a viewer gets 403, a caller who can't "
            "see the source 404); a field the body leaves out keeps its value. Agents and folders refer to the "
            "source by id, so a rename changes only the name they show. Audited as source.updated. Returns "
            "{success, id, name, description, updated_at}; 400 with code nothing_to_change, invalid_name or "
            "invalid_description."
        )
    )
    def patch(self, source_id: str) -> Response:
        """Change a source's name and description.

        Args:
            source_id: The source's id.

        Returns:
            Response: The saved fields, or the refusal.
        """
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        changes, refusal = _changes(request.get_json(silent=True))
        if refusal is not None:
            return refusal
        try:
            with db_session() as conn:
                doc, ra = load_source(conn, source_id, user, "edit")
                repo = SourcesRepository(conn)
                resolved = str(doc["id"])
                repo.update(resolved, ra.owner_id, changes)
                saved = repo.get_by_id(resolved) or {}
                record_event(
                    conn,
                    "source.updated",
                    actor=user,
                    source_id=resolved,
                    fields=sorted(changes),
                    name=saved.get("name"),
                    previous_name=doc.get("name") if "name" in changes else None,
                    # A team editor can change a source they do not own.
                    owner=ra.owner_id if ra.owner_id != user else None,
                )
        except AccessDenied as err:
            return denied_response(err)
        except Exception as err:
            current_app.logger.error(f"Error updating source {source_id}: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
        return make_response(
            jsonify(
                {
                    "success": True,
                    "id": resolved,
                    "name": saved.get("name"),
                    "description": saved.get("description"),
                    "updated_at": saved.get("updated_at"),
                }
            ),
            200,
        )
