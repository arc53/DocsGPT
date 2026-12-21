"""Agent management webhook handlers."""

import json
import secrets
import uuid

from flask import current_app, jsonify, make_response, request
from flask_restx import Namespace, Resource
from sqlalchemy import text as sql_text

from docsgpt.api import api
from docsgpt.api.audit import record_event
from docsgpt.api.user.agents.graph_checks import refuse_borrowed_outside_access, refuse_unfinished_graph
from docsgpt.api.user.agents.sharing import access_payer_fields
from docsgpt.api.user.base import require_agent
from docsgpt.api.user.resource_access import AccessDenied, require
from docsgpt.api.user.tasks import process_agent_webhook
from docsgpt.core.settings import settings
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.idempotency import IdempotencyRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.locks import lock_owner_items


agents_webhooks_ns = Namespace(
    "agents", description="Agent management operations", path="/api"
)


_IDEMPOTENCY_KEY_MAX_LEN = 256


def _read_idempotency_key():
    """Return (key, error_response). Empty header → (None, None); oversized → (None, 400)."""
    key = request.headers.get("Idempotency-Key")
    if not key:
        return None, None
    if len(key) > _IDEMPOTENCY_KEY_MAX_LEN:
        return None, make_response(
            jsonify(
                {
                    "success": False,
                    "message": (
                        f"Idempotency-Key exceeds maximum length of "
                        f"{_IDEMPOTENCY_KEY_MAX_LEN} characters"
                    ),
                }
            ),
            400,
        )
    return key, None


def _scoped_idempotency_key(idempotency_key, scope):
    """``{scope}:{key}`` so different agents can't collide on the same key."""
    if not idempotency_key or not scope:
        return None
    return f"{scope}:{idempotency_key}"


@agents_webhooks_ns.route("/agent_webhook")
class AgentWebhook(Resource):
    @api.doc(
        params={
            "id": "ID of the agent",
            "existing_only": "true to only read the URL the agent has: webhook_url is null when it has none",
        },
        description=(
            "Generate webhook URL for the agent, or return the one it has. With existing_only=true it never "
            "makes one."
        ),
    )
    def get(self):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        agent_id = request.args.get("id")
        if not agent_id:
            return make_response(
                jsonify({"success": False, "message": "ID is required"}), 400
            )
        try:
            with db_readonly() as conn:
                # The webhook URL is an access detail; it is minted as the owner.
                try:
                    ra = require(conn, "agent", agent_id, user, "manage_access_details")
                except AccessDenied as denied:
                    return make_response(
                        jsonify({"success": False, "message": denied.message}), denied.status
                    )
                agent = AgentsRepository(conn).get_by_id(ra.resource_id)
            if not agent:
                return make_response(
                    jsonify({"success": False, "message": "Agent not found"}), 404
                )
            webhook_token = agent.get("incoming_webhook_token")
            if not webhook_token and request.args.get("existing_only", "").lower() == "true":
                # Access details reads the URL on open; that read must never turn a webhook on.
                return make_response(jsonify({"success": True, "webhook_url": None}), 200)
            if not webhook_token:
                with db_session() as conn:
                    # The checks and the new token share one transaction, so a move of the owner's
                    # items runs wholly before the checks or after the token.
                    lock_owner_items(conn, ra.owner_id)
                    agent = AgentsRepository(conn).get_by_id(ra.resource_id)
                    if not agent:
                        return make_response(
                            jsonify({"success": False, "message": "Agent not found"}), 404
                        )
                    webhook_token = agent.get("incoming_webhook_token")
                    if not webhook_token:
                        # A new token runs the agent's graph headless: a workflow
                        # agent's must be a finished one, and it must not use someone
                        # else's tool or source (the sender never had it shared).
                        refusal = refuse_unfinished_graph(conn, agent)
                        if refusal is None:
                            refusal = refuse_borrowed_outside_access(conn, agent, user)
                        if refusal is not None:
                            return refusal
                        webhook_token = secrets.token_urlsafe(32)
                        AgentsRepository(conn).update(
                            str(agent["id"]), ra.owner_id,
                            # A team Admin who turns the webhook on pays for its runs.
                            {"incoming_webhook_token": webhook_token,
                             **access_payer_fields(ra, agent, user, turning_on=True)},
                        )
            base_url = settings.API_URL.rstrip("/")
            full_webhook_url = f"{base_url}/api/webhooks/agents/{webhook_token}"
        except Exception as err:
            current_app.logger.error(
                f"Error generating webhook URL: {err}", exc_info=True
            )
            return make_response(
                jsonify({"success": False, "message": "Error generating webhook URL"}),
                400,
            )
        return make_response(
            jsonify({"success": True, "webhook_url": full_webhook_url}), 200
        )

    @api.doc(
        params={"id": "ID of the agent"},
        description=(
            "Turn an agent's webhook off. Its URL stops working at once and the agent has no webhook until one is "
            "generated again, which makes a new URL. Turning off a webhook that is already off changes nothing. "
            "Owner, or a team agent's admin."
        ),
    )
    def delete(self):
        """Clear the agent's webhook token, so its URL stops working and the agent reads as having no webhook.

        Returns:
            Response: ``{"success": true}``; 400 without ``id``, 403 or 404 when the caller may not manage the
            agent's access details, 500 when nothing was written (the agent changed owner meanwhile).
        """
        if not (decoded_token := request.decoded_token):
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        agent_id = request.args.get("id")
        if not agent_id:
            return make_response(jsonify({"success": False, "message": "ID is required"}), 400)
        try:
            with db_session() as conn:
                try:
                    ra = require(conn, "agent", agent_id, user, "manage_access_details")
                except AccessDenied as denied:
                    return make_response(jsonify({"success": False, "message": denied.message}), denied.status)
                repo = AgentsRepository(conn)
                # Locked, so a Reset running at the same time ends wholly before or after this.
                agent = repo.get_for_update(ra.resource_id)
                if not agent:
                    return make_response(jsonify({"success": False, "message": "Agent not found"}), 404)
                if agent.get("incoming_webhook_token"):
                    # Who pays stays, as when a public link is turned off: only Take over moves it.
                    if not repo.update(str(agent["id"]), ra.owner_id, {"incoming_webhook_token": None}):
                        # The agent changed owner since the access check: nothing was written.
                        return make_response(
                            jsonify({"success": False, "message": "Error turning off the webhook"}), 500
                        )
                    record_event(
                        conn, "agent.webhook_turned_off", actor=user, agent_id=str(agent["id"]),
                        name=agent.get("name"),
                    )
        except Exception as err:
            current_app.logger.error(f"Error turning off agent webhook: {err}", exc_info=True)
            return make_response(jsonify({"success": False, "message": "Error turning off the webhook"}), 500)
        return make_response(jsonify({"success": True}), 200)


@agents_webhooks_ns.route("/agent_webhook/regenerate")
class RegenerateAgentWebhook(Resource):
    @api.doc(
        params={"id": "ID of the agent"},
        description=(
            "Reset an agent's webhook URL: the token in it is replaced, the previous URL stops working at once, "
            "and the new URL is returned. Only for a webhook that is on; it never turns one on. "
            "Owner, or a team agent's admin."
        ),
    )
    def post(self):
        """Replace the agent's webhook token with a new one and return the new URL.

        Unlike an API key reset nothing else stores the token, so only the agent row changes. On a team agent
        who pays stays (one with none recorded gets the caller, as a key reset does).

        Returns:
            Response: ``{"success": true, "webhook_url": ...}``; 400 without ``id`` or while the webhook is off
            (a Turn off that commits while this runs counts), 403 or 404 when the caller may not manage the agent's
            access details, 500 when nothing was written (the agent changed owner meanwhile).
        """
        if not (decoded_token := request.decoded_token):
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")
        agent_id = request.args.get("id")
        if not agent_id:
            return make_response(jsonify({"success": False, "message": "ID is required"}), 400)
        try:
            with db_session() as conn:
                # The same rule as an API key reset: the owner, or an editor while
                # ``editors_can_manage_access_details`` is on.
                try:
                    ra = require(conn, "agent", agent_id, user, "manage_access_details")
                except AccessDenied as denied:
                    return make_response(jsonify({"success": False, "message": denied.message}), denied.status)
                repo = AgentsRepository(conn)
                # Locked, so a Turn off committed meanwhile is seen here (the webhook is off) and never undone.
                agent = repo.get_for_update(ra.resource_id)
                if not agent:
                    return make_response(jsonify({"success": False, "message": "Agent not found"}), 404)
                if not agent.get("incoming_webhook_token"):
                    # A reset replaces a URL that works; turning one on is Generate.
                    return make_response(
                        jsonify({"success": False, "message": "The webhook is off: generate its URL instead"}), 400
                    )
                webhook_token = secrets.token_urlsafe(32)
                updated = repo.update(
                    str(agent["id"]), ra.owner_id,
                    {"incoming_webhook_token": webhook_token,
                     **access_payer_fields(ra, agent, user, turning_on=False)},
                )
                if not updated:
                    # The agent changed owner since the access check: the new URL was never stored.
                    return make_response(
                        jsonify({"success": False, "message": "Failed to reset the webhook URL"}), 500
                    )
                record_event(
                    conn, "agent.webhook_regenerated", actor=user, agent_id=str(agent["id"]),
                    name=agent.get("name"),
                )
        except Exception as err:
            current_app.logger.error(f"Error resetting agent webhook URL: {err}", exc_info=True)
            return make_response(jsonify({"success": False, "message": "Error resetting the webhook URL"}), 500)
        full_webhook_url = f"{settings.API_URL.rstrip('/')}/api/webhooks/agents/{webhook_token}"
        return make_response(jsonify({"success": True, "webhook_url": full_webhook_url}), 200)


def _describe_payload(payload) -> str:
    """The payload's size and shape for a log line, never anything it holds.

    A webhook body can hold whole PR diffs and whatever secrets its sender
    included, and none of that belongs in the log pipeline. Key names are left
    out too: the sender chooses them, so one can itself be an email address,
    a person's name or a token.

    Args:
        payload: The parsed webhook body or query arguments.

    Returns:
        str: E.g. ``"1234 characters, 3 keys"`` or ``"80 characters, list of 2"``.
    """
    try:
        size = f"{len(json.dumps(payload))} characters"
    except (TypeError, ValueError):
        size = "unknown size"
    if isinstance(payload, dict):
        return f"{size}, {len(payload)} keys"
    if isinstance(payload, list):
        return f"{size}, list of {len(payload)}"
    return f"{size}, {type(payload).__name__}"


@agents_webhooks_ns.route("/webhooks/agents/<string:webhook_token>")
class AgentWebhookListener(Resource):
    method_decorators = [require_agent]

    def _enqueue_webhook_task(self, agent_id_str, payload, source_method, agent=None):
        if not payload:
            current_app.logger.warning(
                f"Webhook ({source_method}) received for agent {agent_id_str} with empty payload."
            )
        current_app.logger.info(
            "Incoming %s webhook for agent %s. Enqueuing task with payload: %s",
            source_method,
            agent_id_str,
            _describe_payload(payload),
        )

        idempotency_key, key_error = _read_idempotency_key()
        if key_error is not None:
            return key_error
        # Resolve to PG UUID first so dedup writes don't crash on legacy ids.
        agent_uuid = None
        if agent is not None:
            candidate = str(agent.get("id") or "")
            if looks_like_uuid(candidate):
                agent_uuid = candidate
        if idempotency_key and agent_uuid is None:
            current_app.logger.warning(
                "Skipping webhook idempotency dedup: agent %s has non-UUID id",
                agent_id_str,
            )
            idempotency_key = None
        # Agent-scoped (webhooks have no user_id).
        scoped_key = _scoped_idempotency_key(idempotency_key, agent_uuid)
        # Claim before enqueue; the loser returns the winner's task_id.
        predetermined_task_id = None
        if scoped_key:
            predetermined_task_id = str(uuid.uuid4())
            with db_session() as conn:
                claimed = IdempotencyRepository(conn).record_webhook(
                    key=scoped_key,
                    agent_id=agent_uuid,
                    task_id=predetermined_task_id,
                    response_json={
                        "success": True, "task_id": predetermined_task_id,
                    },
                )
            if claimed is None:
                with db_readonly() as conn:
                    cached = IdempotencyRepository(conn).get_webhook(scoped_key)
                if cached is not None:
                    return make_response(jsonify(cached["response_json"]), 200)
                return make_response(
                    jsonify({"success": True, "task_id": "deduplicated"}), 200
                )

        try:
            apply_kwargs = dict(
                kwargs={
                    "agent_id": agent_id_str,
                    "payload": payload,
                    # Scoped so the worker dedup row matches the HTTP claim.
                    "idempotency_key": scoped_key or idempotency_key,
                },
            )
            if predetermined_task_id is not None:
                apply_kwargs["task_id"] = predetermined_task_id
            task = process_agent_webhook.apply_async(**apply_kwargs)
            current_app.logger.info(
                f"Task {task.id} enqueued for agent {agent_id_str} ({source_method})."
            )
            response_payload = {"success": True, "task_id": task.id}
            return make_response(jsonify(response_payload), 200)
        except Exception as err:
            current_app.logger.error(
                f"Error enqueuing webhook task ({source_method}) for agent {agent_id_str}: {err}",
                exc_info=True,
            )
            if scoped_key:
                # Roll back the claim so a retry can succeed.
                try:
                    with db_session() as conn:
                        conn.execute(
                            sql_text(
                                "DELETE FROM webhook_dedup "
                                "WHERE idempotency_key = :k"
                            ),
                            {"k": scoped_key},
                        )
                except Exception:
                    current_app.logger.exception(
                        "Failed to release webhook_dedup claim for key=%s",
                        scoped_key,
                    )
            return make_response(
                jsonify({"success": False, "message": "Error processing webhook"}), 500
            )

    @api.doc(
        description=(
            "Webhook listener for agent events (POST). Expects JSON payload, which "
            "is used to trigger processing. Honors an optional ``Idempotency-Key`` "
            "header: a repeat request with the same key within 24h returns the "
            "original cached response and does not re-enqueue the task."
        ),
    )
    def post(self, webhook_token, agent, agent_id_str):
        payload = request.get_json()
        if payload is None:
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": "Invalid or missing JSON data in request body",
                    }
                ),
                400,
            )
        return self._enqueue_webhook_task(
            agent_id_str, payload, source_method="POST", agent=agent,
        )

    @api.doc(
        description=(
            "Webhook listener for agent events (GET). Uses URL query parameters as "
            "payload to trigger processing. Honors an optional ``Idempotency-Key`` "
            "header: a repeat request with the same key within 24h returns the "
            "original cached response and does not re-enqueue the task."
        ),
    )
    def get(self, webhook_token, agent, agent_id_str):
        payload = request.args.to_dict(flat=True)
        return self._enqueue_webhook_task(
            agent_id_str, payload, source_method="GET", agent=agent,
        )
