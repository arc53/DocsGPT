"""Current-principal endpoint.

``GET /api/user/me`` returns the caller's user id and resolved roles, sourced
only from ``request.decoded_token`` (already populated and role-resolved by the
auth chokepoint in ``app.py``). Auth-mode-agnostic. ``email``/``name``/
``picture`` are OIDC-only and optional — they are echoed from the token and are
never present for ``simple_jwt``/``session_jwt``/no-auth modes.

``GET /api/user/quota`` returns the caller's usage against the limits an admin
set for them, without naming the policies behind those limits. For a caller
with a limit it also says how near they are (``notice``, from 80%), what
their use this period went to (``parts``) and, once a limit is reached, what
they pay for that has stopped (``paused``).

``GET``/``PUT /api/user/preferences`` read and set the caller's settings that
follow them across devices, stored in ``users.tool_preferences``: the prompt
their chats use (``chat_prompt_id``) and the model their DocsGPT jobs run on
(``task_model_id``: the drafter, graph extraction, the monitor judge). ``GET``
also says whether a chat prompt was ever stored (``chat_prompt_set``), so a
browser moves its pre-upgrade choice only to an account that holds none; the
move's ``PUT`` sends ``only_if_unset`` so a choice saved meanwhile elsewhere
still wins.
"""

from __future__ import annotations

import logging
import math
from typing import Optional

from flask import current_app, jsonify, make_response, request
from flask_restx import Namespace, Resource, fields
from sqlalchemy import Connection, text

from docsgpt.api import api
from docsgpt.api.pat.rules import allowed_ids, missing_scope_response, used_by_agent_allowlist
from docsgpt.api.pat.tokens import is_pat
from docsgpt.api.user.prompts.routes import PRESET_PROMPTS
from docsgpt.api.user.resource_access import AccessDenied, require, resolve
from docsgpt.api.user.utils import error_response
from docsgpt.core.model_utils import model_is_usable, resolve_task_model_id
from docsgpt.core.settings import settings
from docsgpt.pricing import COST_DECIMALS
from docsgpt.quotas.pause import PAYER_OUT_OF_ALLOWANCE, PayerChecks, outside_access_pause, schedule_pause
from docsgpt.quotas.service import REQUEST_BUCKETS, BucketStatus, QuotaService
from docsgpt.quotas.windows import window_bounds
from docsgpt.storage.db import model_defaults
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.session import db_readonly, db_session

logger = logging.getLogger(__name__)

me_ns = Namespace("me", description="Current user identity and roles", path="/api")


@me_ns.route("/user/me")
class MeResource(Resource):
    def get(self):
        """Return ``{user_id, roles, email?, name?, picture?}`` for the caller."""
        decoded_token = getattr(request, "decoded_token", None)
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        body = {
            "success": True,
            "user_id": decoded_token.get("sub"),
            "roles": decoded_token.get("roles") or ["user"],
        }
        for field in ("email", "name", "picture"):
            value = decoded_token.get(field)
            if value:
                body[field] = value
        if is_pat(decoded_token):
            # Lets a CLI or pipeline confirm what its token is allowed to do.
            body["auth_method"] = "pat"
            body["token"] = {
                "id": decoded_token.get("pat_id"),
                "name": decoded_token.get("pat_name"),
                "scopes": decoded_token.get("scopes") or [],
                "resource_filter": decoded_token.get("resource_filter") or {},
            }
        return make_response(jsonify(body), 200)


def _own_budget(budget: dict) -> dict:
    return {"limit": budget["limit"], "used": budget["used"]}


#: Use, in percent of a limit, from which the caller is told they are near it.
NEAR_PERCENT = 80

#: The parts of a person's use, in the order the meter shows them.
QUOTA_PARTS = ("chat", "schedule", "published", "other")

#: Which part each run kind counts toward; a kind not named here (and rows with none) is ``other``.
_PART_OF_KIND = {
    "chat": "chat",
    "drafter": "chat",
    "schedule": "schedule",
    "monitor": "schedule",
    "published": "published",
}


def quota_notice(statuses: list[BucketStatus]) -> Optional[dict]:
    """The budget the caller has used most of, once that is at least :data:`NEAR_PERCENT`.

    Args:
        statuses: The caller's bucket statuses (``all``, ``direct``, ``agent``).

    Returns:
        ``{level: "near" | "reached", percent, bucket, budget: "tokens" | "cost", resets_at}``, or None
        when every limit is unlimited or under 80% used. ``percent`` is whole, rounded down, at most 100.
    """
    best = None
    for status in statuses:
        for budget, limit, used in (
            ("tokens", status.limits.tokens, status.tokens_used),
            ("cost", status.limits.cost, status.cost_used),
        ):
            if limit.unlimited:
                continue
            ratio = used / limit.limit if limit.limit > 0 else 1.0
            if best is None or ratio > best[0]:
                best = (ratio, status, budget)
    if best is None:
        return None
    ratio, status, budget = best
    # Rounded first so float noise (0.29 * 100 = 28.999…) doesn't drop a point.
    percent = min(100, math.floor(round(ratio * 100, 6)))
    if percent < NEAR_PERCENT:
        return None
    return {
        "level": "reached" if ratio >= 1 else "near",
        "percent": percent,
        "bucket": status.bucket,
        "budget": budget,
        "resets_at": status.resets_at.isoformat(),
    }


def quota_parts(conn: Connection, user_id: str) -> list[dict]:
    """This period's use by the caller, split as the meter shows it.

    Args:
        conn: Open connection.
        user_id: The caller.

    Returns:
        ``[{kind, tokens, cost}]`` for each of :data:`QUOTA_PARTS`, in order, zeros included.
    """
    start, _ = window_bounds(settings.QUOTA_PERIOD)
    totals = {part: [0, 0.0] for part in QUOTA_PARTS}
    for kind, (tokens, cost) in TokenUsageRepository(conn).usage_by_kind(user_id, start).items():
        part = totals[_PART_OF_KIND.get(kind or "", "other")]
        part[0] += tokens
        part[1] += cost
    return [
        {"kind": part, "tokens": tokens, "cost": round(cost, COST_DECIMALS)} for part, (tokens, cost) in totals.items()
    ]


_OUTSIDE_ACCESS_ON = (
    "(COALESCE(key, '') <> '' OR (shared AND COALESCE(shared_token, '') <> '') "
    "OR COALESCE(incoming_webhook_token, '') <> '')"
)


def stopped_for_allowance(conn: Connection, user_id: str) -> dict:
    """What the caller pays for that their used-up allowance has stopped.

    Args:
        conn: Open connection.
        user_id: The caller.

    Returns:
        ``{schedules: n, published: [{agent_id, name, access: [api_key|public_link|webhook]}]}``: the
        running schedules they set, and the agents whose outside access they pay for, that are paused
        because they are out of allowance (not for another reason). A ``public_link`` there is stopped
        only for visitors who aren't signed in: a signed-in visitor pays for their own chat.
    """
    checks = PayerChecks()
    schedules = conn.execute(
        text(
            "SELECT a.id, a.user_id, a.key FROM schedules s LEFT JOIN agents a ON a.id = s.agent_id "
            "WHERE s.user_id = :user AND s.status = 'active'"
        ),
        {"user": user_id},
    ).mappings().fetchall()
    stopped = 0
    for row in schedules:
        agent = {"id": str(row["id"]), "user_id": row["user_id"], "key": row["key"]} if row["id"] else None
        pause = schedule_pause(conn, {"user_id": user_id}, agent, checks=checks)
        if pause is not None and pause.reason == PAYER_OUT_OF_ALLOWANCE:
            stopped += 1
    # The agents they pay outside traffic for: a team agent naming them, or their own personal agent.
    agents = conn.execute(
        text(
            "SELECT id, name, user_id, access_payer_id, key, shared, shared_token, incoming_webhook_token "
            "FROM agents WHERE (access_payer_id = :user OR (user_id = :user AND access_payer_id IS NULL)) "
            f"AND {_OUTSIDE_ACCESS_ON} ORDER BY name, id"
        ),
        {"user": user_id},
    ).mappings().fetchall()
    published = []
    for row in agents:
        agent = dict(row)
        pause = outside_access_pause(conn, agent, checks=checks)
        if pause is None or pause.reason != PAYER_OUT_OF_ALLOWANCE:
            continue
        access = [
            name
            for name, on in (
                ("api_key", agent.get("key")),
                ("public_link", agent.get("shared") and agent.get("shared_token")),
                ("webhook", agent.get("incoming_webhook_token")),
            )
            if on
        ]
        published.append({"agent_id": str(agent["id"]), "name": agent["name"], "access": access})
    return {"schedules": stopped, "published": published}


@me_ns.route("/user/quota")
class MyQuotaResource(Resource):
    def get(self):
        """Return the caller's limited buckets, the near-limit notice, the parts of their use, and what stopped.

        ``buckets``: ``{bucket, tokens, cost, resets_at}`` each. ``notice``: see :func:`quota_notice`.
        ``parts``: see :func:`quota_parts`, only when a limit is set. ``paused``: see
        :func:`stopped_for_allowance`, only when ``notice.level`` is ``reached``. Each of the three is
        null otherwise, and null too when it can't be worked out: the buckets still answer. For a
        personal access token, ``paused.published`` keeps only the agents it may read.
        """
        decoded_token = getattr(request, "decoded_token", None)
        user_id = decoded_token.get("sub") if decoded_token else None
        if not user_id:
            return make_response(jsonify({"success": False}), 401)
        statuses = QuotaService.status(user_id, ("all", *REQUEST_BUCKETS))
        buckets = []
        for status in statuses:
            if status.limits.unlimited:
                continue
            data = status.to_dict()
            buckets.append(
                {
                    "bucket": data["bucket"],
                    "tokens": _own_budget(data["tokens"]),
                    "cost": _own_budget(data["cost"]),
                    "resets_at": data["resets_at"],
                }
            )
        notice = quota_notice(statuses)
        parts = paused = None
        if buckets:
            # An unlimited caller costs no usage query: none of this applies to them.
            try:
                with db_readonly() as conn:
                    parts = quota_parts(conn, user_id)
            except Exception:
                logger.exception("quota parts failed for user %s", user_id)
        if notice is not None and notice["level"] == "reached":
            try:
                with db_readonly() as conn:
                    paused = stopped_for_allowance(conn, user_id)
            except Exception:
                logger.exception("quota paused items failed for user %s", user_id)
            # A token names only the agents it may read: none without ``agents:read``.
            readable = used_by_agent_allowlist(request)
            if paused is not None and readable is not None:
                paused["published"] = [p for p in paused["published"] if p["agent_id"] in readable]
        return make_response(
            jsonify(
                {
                    "success": True,
                    "period": settings.QUOTA_PERIOD,
                    "buckets": buckets,
                    "notice": notice,
                    "parts": parts,
                    "paused": paused,
                }
            ),
            200,
        )


#: The chat prompt of a user who never picked one, or whose pick is gone.
DEFAULT_CHAT_PROMPT = "default"


def _readable_chat_prompt(conn: Connection, user_id: str, stored: Optional[str]) -> str:
    """The stored chat prompt if the user may still read it, else ``default``.

    Args:
        conn: Open database connection.
        user_id: The caller.
        stored: The stored ``chat_prompt_id``, if any.

    Returns:
        str: A preset name or a prompt id the user can read today.
    """
    if not isinstance(stored, str) or not stored:
        return DEFAULT_CHAT_PROMPT
    if stored in PRESET_PROMPTS:
        return stored
    if not looks_like_uuid(stored):
        return DEFAULT_CHAT_PROMPT
    # A deleted prompt or a revoked share both read as no access.
    ra = resolve(conn, "prompt", stored, user_id)
    return ra.resource_id if ra is not None and ra.can("use") else DEFAULT_CHAT_PROMPT


#: Longest model id ``task_model_id`` accepts; registry ids are far shorter.
MAX_MODEL_ID_LENGTH = 256


def task_model_status(choice: Optional[str], user_id: Optional[str], fallback: Optional[str]) -> dict:
    """The task model fields Settings › General's and Admin › Defaults' GETs share.

    Args:
        choice: The stored task model: the user's, or the instance's when ``user_id`` is None.
        user_id: Whose choice; None for the instance's.
        fallback: What runs without a choice.

    Returns:
        dict: ``task_model_id``, the choice while it can still run (else
        ``None``); ``task_model_unavailable``, whether a choice is stored that
        can't run (a disabled or deleted model), which only a null ``PUT``
        clears; and ``task_model_error``, the last refused-key failure of the
        task model that runs now (``{model_id, code, at}``) or ``None``.
    """
    from docsgpt.drafter.service import model_failure

    usable = model_is_usable(choice, user_id)
    return {
        "task_model_id": choice if usable else None,
        "task_model_unavailable": choice is not None and not usable,
        "task_model_error": model_failure(user_id, choice if usable else fallback),
    }


def _task_models(conn: Connection, user_id: str) -> dict:
    """The caller's task model as GET reports it.

    Args:
        conn: Open database connection.
        user_id: The caller.

    Returns:
        dict: :func:`task_model_status` for the caller's choice, and
        ``instance_task_model_id``, what runs without one (the admin's,
        ``TASK_MODEL_ID`` or the default model).
    """
    user_choice, instance_choice = model_defaults.stored_task_models(conn, user_id)
    instance_model = resolve_task_model_id(None, None, instance_choice)
    return {**task_model_status(user_choice, user_id, instance_model), "instance_task_model_id": instance_model}


def _task_model_value(value) -> tuple[bool, Optional[str]]:
    """``(valid, model_id)`` for a sent ``task_model_id``: null or a blank string clears it to ``None``."""
    if value is None:
        return True, None
    if not isinstance(value, str) or len(value) > MAX_MODEL_ID_LENGTH:
        return False, None
    return True, value.strip() or None


@me_ns.route("/user/preferences")
class PreferencesResource(Resource):
    preferences_model = api.model(
        "UserPreferencesModel",
        {
            "chat_prompt_id": fields.String(
                required=False,
                description="The prompt chats use: default, creative, strict, or the id of a prompt the caller can read",
            ),
            "only_if_unset": fields.Boolean(
                required=False,
                description=(
                    "Store it only when no chat prompt was ever stored (moving a browser's old choice); "
                    "otherwise the stored one is kept and returned. Refused to a token restricted to "
                    "specific prompts"
                ),
            ),
            "task_model_id": fields.String(
                required=False,
                description=(
                    "The model the caller's DocsGPT jobs run on (drafting, graph extraction, monitor judging): "
                    "a model the caller can use, their own custom models included; null uses the instance's. "
                    "A token needs models:write to send it"
                ),
            ),
        },
    )

    @api.doc(
        description=(
            "The caller's preferences: {success, chat_prompt_id, chat_prompt_set, task_model_id, "
            "task_model_unavailable, task_model_error, instance_task_model_id}. chat_prompt_id is default when none was set or "
            "the stored prompt was deleted or is no longer shared with the caller. chat_prompt_set is true once a "
            "chat prompt was ever stored, default included, even when it now reads as default. task_model_id is "
            "the model the caller's DocsGPT jobs run on, null when they picked none or can no longer use it; "
            "task_model_unavailable is true when a choice is stored that can no longer run (a disabled or "
            "deleted model): the instance's runs meanwhile, the stored one again if it comes back, until a PUT "
            "with task_model_id null clears it. task_model_error is {model_id, code, at} when the task model that runs now "
            "failed its last draft because its provider refused the key (code model_auth, at ISO 8601), else null; "
            "a draft that works on it, or a PUT of task_model_id, clears it. instance_task_model_id is the one that runs without a usable "
            "choice, null when no model can. A token gets the chat prompt fields with prompts:read (never when "
            "restricted to specific prompts) and the task model fields with models:read."
        )
    )
    def get(self):
        """Return the chat prompt and the task model fields the caller may read.

        A token reads only the parts its scopes cover: the chat prompt with
        ``prompts:read`` and no prompt allowlist (the stored id can't be
        proven inside one), the task model with ``models:read``.

        Returns:
            Response: The preferences the caller may read.
        """
        decoded_token = getattr(request, "decoded_token", None)
        user_id = decoded_token.get("sub") if decoded_token else None
        if not user_id:
            return make_response(jsonify({"success": False}), 401)
        reads_prompt = (
            missing_scope_response(request, "prompts:read") is None and allowed_ids(request, "prompts") is None
        )
        reads_task_model = missing_scope_response(request, "models:read") is None
        body: dict = {"success": True}
        try:
            with db_readonly() as conn:
                if reads_prompt:
                    user_doc = UsersRepository(conn).get(user_id) or {}
                    prefs = user_doc.get("tool_preferences") or {}
                    stored = prefs.get("chat_prompt_id") if isinstance(prefs, dict) else None
                    body["chat_prompt_id"] = _readable_chat_prompt(conn, user_id, stored)
                    # A stored default, or a prompt since deleted or unshared, is still a choice.
                    body["chat_prompt_set"] = isinstance(stored, str) and bool(stored)
                if reads_task_model:
                    body.update(_task_models(conn, user_id))
        except Exception as err:
            current_app.logger.error(f"Error reading preferences: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)
        return make_response(jsonify(body), 200)

    @api.expect(preferences_model)
    @api.doc(
        description=(
            "Set the prompt the caller's chats use, the model their DocsGPT jobs run on, or both; send at "
            "least one. Answers {success} with chat_prompt_id and applied when a chat prompt was sent, and "
            "task_model_id when one was. With only_if_unset and a chat prompt already stored, the chat prompt "
            "is not written, applied is false and chat_prompt_id is the stored one as GET reads it. 400 for a "
            "chat_prompt_id that is neither a preset nor a prompt id, a non-boolean only_if_unset, or a "
            "task_model_id the caller can't use (code invalid_model), in which case nothing is written; 403 "
            "for only_if_unset from a token restricted to specific prompts, or a token without prompts:write "
            "(chat_prompt_id) or models:write (task_model_id); 404 when the caller can't read the prompt; 500 "
            "when the read or write fails."
        )
    )
    def put(self):
        """Store ``chat_prompt_id`` and/or ``task_model_id`` after checking the caller may use them.

        Returns:
            Response: ``{success}`` plus, for a sent chat prompt,
            ``chat_prompt_id`` and ``applied`` (false only when
            ``only_if_unset`` found a stored chat prompt, whose readable value
            ``chat_prompt_id`` then carries), and for a sent task model,
            ``task_model_id`` as stored (``None``: the instance's applies).
        """
        decoded_token = getattr(request, "decoded_token", None)
        user_id = decoded_token.get("sub") if decoded_token else None
        if not user_id:
            return make_response(jsonify({"success": False}), 401)
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            body = {}
        sets_prompt = "chat_prompt_id" in body or "only_if_unset" in body or "task_model_id" not in body
        sets_task_model = "task_model_id" in body
        for wanted, scope in ((sets_prompt, "prompts:write"), (sets_task_model, "models:write")):
            refused = missing_scope_response(request, scope) if wanted else None
            if refused:
                return make_response(jsonify(refused[0]), refused[1])
        value = body.get("chat_prompt_id")
        if sets_prompt and not (isinstance(value, str) and (value in PRESET_PROMPTS or looks_like_uuid(value))):
            return error_response(
                "chat_prompt_id must be default, creative, strict or a prompt id", 400, code="invalid_prompt"
            )
        only_if_unset = body.get("only_if_unset", False)
        if not isinstance(only_if_unset, bool):
            return error_response("only_if_unset must be a boolean", 400, code="invalid_request")
        valid, task_model_id = _task_model_value(body.get("task_model_id"))
        if sets_task_model and not (valid and (task_model_id is None or model_is_usable(task_model_id, user_id))):
            return error_response("task_model_id must be a model you can use, or null", 400, code="invalid_model")
        response: dict = {"success": True}
        try:
            with db_session() as conn:
                users = UsersRepository(conn)
                if sets_prompt:
                    if value not in PRESET_PROMPTS:
                        value = require(conn, "prompt", value, user_id, "use").resource_id
                    applied = users.set_chat_prompt_id(user_id, value, only_if_unset=only_if_unset)
                    if not applied:
                        prefs = (users.get(user_id) or {}).get("tool_preferences") or {}
                        stored = prefs.get("chat_prompt_id") if isinstance(prefs, dict) else None
                        value = _readable_chat_prompt(conn, user_id, stored)
                    response.update(chat_prompt_id=value, applied=applied)
                if sets_task_model:
                    users.set_task_model_id(user_id, task_model_id)
                    response["task_model_id"] = task_model_id
            if sets_task_model:
                from docsgpt.drafter.service import forget_model_failure

                # A failure of the model it replaces no longer applies.
                forget_model_failure(user_id)
        except AccessDenied as err:
            return error_response(err.message, err.status)
        except Exception as err:
            current_app.logger.error(f"Error saving preferences: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)
        return make_response(jsonify(response), 200)
