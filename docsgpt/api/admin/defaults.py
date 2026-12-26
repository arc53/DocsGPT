"""Admin > Defaults: the settings a new source (retrieval) and a new agent (guardrails) start with, models, and visuals.

Behind ``@admin_required``. The source and agent defaults are copied into a
source or an agent when it is created (``docsgpt.storage.db.source_defaults``,
``docsgpt.storage.db.agent_defaults``); saving them never changes an existing
one. The GETs also say what the decision model costs on this server, from this
process's measured speed: nothing here loads, warms or times the model.
Members read the defaults themselves, without the cost, from
``GET /api/sources/defaults`` and ``GET /api/agents/defaults``.

Models holds the instance task model (``docsgpt.storage.db.model_defaults``):
the built-in model DocsGPT's own jobs (the drafter, graph extraction, the
monitor judge) run on for a user who picked none in Settings > General. It
applies at once, to existing sources and monitors too. Members read it from
``GET /api/user/preferences`` (``instance_task_model_id``).

Visuals holds whether answers may show visuals (``docsgpt.visuals.mode``), for
every chat at once. Everybody reads it from ``GET /api/config`` (``visuals``).
"""

from __future__ import annotations

import logging

from flask import jsonify, make_response, request
from flask_restx import Resource
from pydantic import ValidationError

from docsgpt import decisions
from docsgpt.api.admin.guardrails import audit, injection_model, validation_error
from docsgpt.api.admin.routes import _actor, admin_ns
from docsgpt.api.user.authz import admin_required
from docsgpt.api.user.me.routes import task_model_status
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_utils import model_is_usable, resolve_task_model_id
from docsgpt.core.settings import settings
from docsgpt.decisions import features
from docsgpt.drafter.service import forget_model_failure
from docsgpt.guardrails.config import GuardrailsConfig
from docsgpt.storage.db import agent_defaults, model_defaults, source_defaults
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.db.source_config import DEFAULT_CANDIDATE_K, RetrievalConfig, validation_message
from docsgpt.visuals import mode as visuals_mode

logger = logging.getLogger(__name__)


def relevance_model() -> dict:
    """The relevance model as the Defaults panel shows it.

    ``predicted_s`` is the measured prediction for one relevance call over the
    default ``candidate_k`` chunks on this machine, in the shape the stage
    sends (best-window passages on a CPU runtime, whole chunks elsewhere), or
    ``None`` before the model has been measured. ``timeout_s`` is the deadline
    past which the call falls back to retriever order (``features.relevance_timeout``:
    longer where the model runs on a CPU), and ``timeout_setting`` the setting
    that holds it.
    """
    info = decisions.model_info()
    runtime = info.runtime if info else None  # one observation for the shape, the deadline and its setting
    predicted = decisions.predict_s(features.shape_of(features.RAG_RERANK, settings, runtime))
    return {
        "enabled": bool(settings.DECISION_RELEVANCE_ENABLED and decisions.available()),
        "predicted_s": None if predicted is None else round(predicted, 3),
        "timeout_s": features.budget(features.RAG_RERANK, settings, runtime),
        "timeout_setting": features.relevance_timeout_setting(runtime),
        "candidate_k": DEFAULT_CANDIDATE_K,
        "runtime": runtime,
    }


def _bad(message: str):
    return make_response(jsonify({"success": False, "message": message}), 400)


def _changes(before: dict, after: dict) -> dict:
    """``{field: [before, after]}`` for the fields of ``after`` that differ from ``before``."""
    return {key: [before.get(key), value] for key, value in after.items() if before.get(key) != value}


def _sources_body(retrieval: dict) -> dict:
    return {"success": True, "retrieval": retrieval, "relevance_model": relevance_model()}


@admin_ns.route("/admin/defaults/sources")
class AdminSourceDefaultsResource(Resource):
    @admin_required
    def get(self):
        """The default retrieval settings for new sources, and what relevance costs on this server."""
        with db_readonly() as conn:
            retrieval = source_defaults.load(conn)
        return make_response(jsonify(_sources_body(retrieval)), 200)

    @admin_required
    def put(self):
        """Store the body's `retrieval` object as the default for new sources; existing sources keep their own."""
        body = request.get_json(silent=True)
        raw = body.get("retrieval") if isinstance(body, dict) else None
        if not isinstance(raw, dict):
            return _bad("retrieval must be an object")
        try:
            retrieval = RetrievalConfig.model_validate(raw)
        except ValidationError as err:
            return _bad(validation_message(err, "Invalid retrieval config: one or more fields failed validation."))
        with db_session() as conn:
            before = source_defaults.load(conn)
            after = source_defaults.save(conn, retrieval)
            changes = _changes(before, after)
            if changes:
                audit(conn, "source_defaults_set", changes)
        logger.info("source_defaults_updated", extra={"admin": _actor(), "fields": sorted(changes)})
        return make_response(jsonify(_sources_body(after)), 200)


def _agents_body(guardrails: dict) -> dict:
    return {"success": True, "guardrails": guardrails, "injection_model": injection_model()}


@admin_ns.route("/admin/defaults/agents")
class AdminAgentDefaultsResource(Resource):
    @admin_required
    def get(self):
        """The guardrails new agents start with, and what the injection model costs on this server."""
        with db_readonly() as conn:
            guardrails = agent_defaults.load(conn)
        return make_response(jsonify(_agents_body(guardrails)), 200)

    @admin_required
    def put(self):
        """Store the body's `guardrails` object as the default for new agents; existing agents keep their own."""
        body = request.get_json(silent=True)
        raw = body.get("guardrails") if isinstance(body, dict) else None
        if not isinstance(raw, dict):
            return _bad("guardrails must be an object")
        try:
            guardrails = GuardrailsConfig.model_validate(raw)
        except ValidationError as err:
            return _bad(validation_error("guardrails", err))
        with db_session() as conn:
            before = agent_defaults.load(conn)
            after = agent_defaults.save(conn, guardrails)
            changes = _changes(before, after)
            if changes:
                audit(conn, "agent_defaults_set", changes)
        logger.info("agent_defaults_updated", extra={"admin": _actor(), "fields": sorted(changes)})
        return make_response(jsonify(_agents_body(after)), 200)


def _builtin_models(*in_use: str | None) -> list[dict]:
    """The enabled built-in models an admin may pick, as ``{id, display_name, provider}``.

    Never the calling admin's own custom models: those resolve for them alone.

    Args:
        in_use: The stored task model and the one that runs without it, listed even when hidden.
    """
    registry = ModelRegistry.get_instance()
    models = [*registry.get_enabled_models(), *(m for m in registry.get_hidden_models() if m.id in in_use)]
    return [
        {"id": m.id, "display_name": m.display_name, "provider": m.display_provider or m.provider.value}
        for m in models
        if getattr(m, "source", "builtin") != "user"
    ]


def _models_body(conn) -> dict:
    """The Models panel: the stored task model, whether it can run, what runs without one, the choices.

    ``task_model_id`` is the stored model while it can still run, else
    ``None``; ``task_model_unavailable`` is true when a model is stored that
    can't run (disabled or removed), which only a null ``PUT`` clears;
    ``task_model_error`` is the last refused-key failure of the model that
    runs for members without a choice (``{model_id, code, at}``), else ``None``.
    """
    stored = model_defaults.stored_task_model(conn)
    fallback = resolve_task_model_id(None, None, None)
    return {
        "success": True,
        **task_model_status(stored, None, fallback),
        "fallback_model_id": fallback,
        "models": _builtin_models(stored, fallback),
    }


@admin_ns.route("/admin/defaults/models")
class AdminModelDefaultsResource(Resource):
    @admin_required
    def get(self):
        """The instance task model, what runs when it is unset (TASK_MODEL_ID or the default), the built-ins.

        `task_model_id` is null when none is stored or the stored one can't run; `task_model_unavailable`
        is then true for the latter, and a PUT with null clears it. `task_model_error` is {model_id, code, at}
        when the model that runs for members without a choice failed a draft because its provider refused the
        key (code model_auth), else null; a draft that works on it, or any PUT, clears it.
        """
        with db_readonly() as conn:
            body = _models_body(conn)
        return make_response(jsonify(body), 200)

    @admin_required
    def put(self):
        """Store the body's `task_model_id` (a built-in model id, or null to clear) as the instance task model."""
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or "task_model_id" not in body:
            return _bad("task_model_id is required (a built-in model id, or null)")
        model_id = body["task_model_id"]
        if isinstance(model_id, str):
            # Blank clears it, as null does.
            model_id = model_id.strip() or None
        if model_id is not None and not (isinstance(model_id, str) and model_is_usable(model_id)):
            return _bad("task_model_id must be an enabled built-in model id, or null")
        with db_session() as conn:
            before = model_defaults.stored_task_model(conn)
            model_defaults.save_task_model(conn, model_id)
            changes = _changes({"task_model_id": before}, {"task_model_id": model_id})
            if changes:
                audit(conn, "model_defaults_set", changes)
            # A failure of the model it replaces no longer applies.
            forget_model_failure(None)
            after = _models_body(conn)
        logger.info("model_defaults_updated", extra={"admin": _actor(), "fields": sorted(changes)})
        return make_response(jsonify(after), 200)


@admin_ns.route("/admin/defaults/visuals")
class AdminVisualsResource(Resource):
    @admin_required
    def get(self):
        """Whether answers show visuals: `mode` is on, no_scripts or off (INLINE_VISUALS until an admin saved one)."""
        with db_readonly() as conn:
            mode = visuals_mode.read(conn)
        return make_response(jsonify({"success": True, "mode": mode}), 200)

    @admin_required
    def put(self):
        """Store the body's `mode` (on, no_scripts or off) for every chat, older answers included."""
        body = request.get_json(silent=True)
        mode = body.get("mode") if isinstance(body, dict) else None
        if mode not in visuals_mode.MODES:
            return _bad(f"mode must be one of {', '.join(visuals_mode.MODES)}")
        with db_session() as conn:
            changes = _changes({"mode": visuals_mode.read(conn)}, {"mode": mode})
            visuals_mode.save(conn, mode)
            if changes:
                audit(conn, "visuals_set", changes)
        visuals_mode.invalidate()
        logger.info("visuals_updated", extra={"admin": _actor(), "fields": sorted(changes)})
        return make_response(jsonify({"success": True, "mode": mode}), 200)
