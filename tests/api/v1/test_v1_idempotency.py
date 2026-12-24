"""Layer-1 idempotency for ``/v1/chat/completions`` (non-streaming, OpenAI-style).

Dropping the native ``resume_from_tool_actions`` path removed its
``mark_resuming`` guard, so a duplicated/retried non-streaming POST could
re-run the agent → a duplicate answer row + double token billing. The fix
honors a client-supplied ``Idempotency-Key`` header: a retry returns the
*stored first response* instead of re-running.

These tests pin both layers against an ephemeral Postgres (``pg_engine``):

- the ``docsgpt.api.v1.idempotency`` helper contract directly
  (completed → cached, fresh-pending → 409, stale-pending → re-claim,
  non-2xx → not cached); and
- the real ``/v1/chat/completions`` route end-to-end: the same key twice
  returns the cached body and does NOT re-run the agent or append a second
  conversation row; no key / different keys run independently; a 5xx first
  response is not cached so a retry re-runs.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, List
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import Engine, text

from docsgpt.api.owner_pause import AgentTeamLockedError
from docsgpt.api.v1 import idempotency as v1_idem
from docsgpt.api.v1.idempotency import (
    STALE_PENDING_SECONDS,
    TASK_NAME,
    claim_or_replay,
    finalize,
    release,
    scoped_key,
)
from docsgpt.api.v1.routes import v1_bp

# Reuse the route-level DB wiring + fake answering agent from the tool-pause
# suite so a real two-POST round-trip runs against the ephemeral Postgres.
from tests.api.v1.test_v1_tool_pause_finalization import (
    _seed_agent,
    _seed_user,
    _wire_v1_route_db,
)


pytestmark = pytest.mark.fresh_db


# ---------------------------------------------------------------------------
# Helper-contract tests (drive the real task_dedup row directly)
# ---------------------------------------------------------------------------


def _make_response(app: Flask, body: Dict[str, Any], status: int):
    """Build a real Flask Response inside an app context (for ``finalize``)."""
    from flask import jsonify, make_response

    with app.test_request_context():
        return make_response(jsonify(body), status)


def _wire_idem_db(engine, monkeypatch) -> None:
    """Point the v1 idempotency helper's ``db_session``/``db_readonly`` at
    the ephemeral engine (each call opens its own short-lived connection)."""

    @contextmanager
    def _session():
        conn = engine.connect()
        txn = conn.begin()
        try:
            yield conn
            txn.commit()
        except Exception:
            txn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def _readonly():
        conn = engine.connect()
        try:
            yield conn
        finally:
            conn.close()

    monkeypatch.setattr(v1_idem, "db_session", _session)
    monkeypatch.setattr(v1_idem, "db_readonly", _readonly)


def _backdate_pending(engine, key: str, secs_ago: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE task_dedup "
                "SET created_at = clock_timestamp() - make_interval(secs => :s) "
                "WHERE idempotency_key = :k"
            ),
            {"s": secs_ago, "k": key},
        )


@pytest.mark.integration
class TestIdempotencyHelperContract:
    """The three-outcome claim-before-process contract, against a real row."""

    def test_scoped_key_namespaces_by_agent(self):
        assert scoped_key("abc", "agent-1") == "agent-1:abc"
        # Two agents with the same key value never collide.
        assert scoped_key("abc", "agent-1") != scoped_key("abc", "agent-2")
        # Opt-in: missing either component disables idempotency.
        assert scoped_key(None, "agent-1") is None
        assert scoped_key("abc", None) is None

    def test_request_fingerprint_includes_explicit_context(self) -> None:
        """JSON object order is immaterial, but changing session or conversation is not."""
        digest = v1_idem.request_fingerprint({"a": 1, "b": False})
        assert digest == v1_idem.request_fingerprint({"b": False, "a": 1})
        assert digest != v1_idem.request_fingerprint({"a": 1, "b": False}, session="other")
        assert digest != v1_idem.request_fingerprint({"a": 1, "b": False}, conversation="other")

    def test_first_claim_then_completed_replays_cached(self, pg_engine, monkeypatch):
        # ``claim_or_replay`` builds Flask responses (``jsonify``) for the
        # replay/409 paths, so it runs inside an app context — exactly as it
        # does in the real route.
        app = Flask(__name__)
        _wire_idem_db(pg_engine, monkeypatch)
        key = f"agent:{uuid.uuid4().hex}"

        with app.app_context():
            claimed, replay = claim_or_replay(key, "digest")
            assert claimed is True
            assert replay is None

            # Finalize a 200 with a body, then a retry replays it byte-for-byte
            # without re-claiming.
            body = {"id": "chatcmpl-1", "choices": [{"x": 1}]}
            finalize(key, _make_response(app, body, 200), "digest")

            claimed2, replay2 = claim_or_replay(key, "digest")
            assert claimed2 is False
            assert replay2 is not None
            assert replay2.status_code == 200
            assert replay2.get_json() == body

            # A pre-upgrade row cannot prove a retry has the same body.
            with pg_engine.begin() as conn:
                conn.execute(text("UPDATE task_dedup SET result_json = result_json - 'fingerprint' "
                                  "WHERE idempotency_key = :key"), {"key": key})
            assert v1_idem.replay_completed(key, "digest").status_code == 409
            assert claim_or_replay(key, "digest")[1].status_code == 409

    def test_fresh_pending_returns_409(self, pg_engine, monkeypatch):
        app = Flask(__name__)
        _wire_idem_db(pg_engine, monkeypatch)
        key = f"agent:{uuid.uuid4().hex}"

        with app.app_context():
            claimed, _ = claim_or_replay(key, "digest")
            assert claimed is True  # first request in flight, never finalized

            # A concurrent same-key request sees a fresh pending row → 409.
            claimed2, replay2 = claim_or_replay(key, "digest")
            assert claimed2 is False
            assert replay2 is not None
            assert replay2.status_code == 409
            assert replay2.get_json()["error"]["type"] == "idempotency_conflict"

    def test_completion_between_read_and_reclaim(self, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        """A pending row can finish just before the contender retries its claim."""
        app = Flask(__name__)
        _wire_idem_db(pg_engine, monkeypatch)
        key = f"agent:{uuid.uuid4().hex}"
        assert claim_or_replay(key, "digest")[0]
        with app.app_context(), patch.object(
            v1_idem, "_release_stale_pending",
            side_effect=lambda k: finalize(k, _make_response(app, {"cached": True}, 200), "digest"),
        ):
            claimed, replay = claim_or_replay(key, "digest")
        assert not claimed and replay.status_code == 200
        assert replay.get_json() == {"cached": True}

    def test_stale_pending_is_reclaimed(self, pg_engine, monkeypatch):
        app = Flask(__name__)
        _wire_idem_db(pg_engine, monkeypatch)
        key = f"agent:{uuid.uuid4().hex}"

        with app.app_context():
            claimed, _ = claim_or_replay(key, "digest")
            assert claimed is True
            # The original request "died" before finalize; age the claim past
            # the safety window so a retry may re-claim instead of 409-ing
            # forever.
            _backdate_pending(pg_engine, key, secs_ago=STALE_PENDING_SECONDS + 5)

            claimed2, replay2 = claim_or_replay(key, "digest")
            assert claimed2 is True
            assert replay2 is None

    def test_non_2xx_response_is_not_cached(self, pg_engine, monkeypatch):
        app = Flask(__name__)
        _wire_idem_db(pg_engine, monkeypatch)
        key = f"agent:{uuid.uuid4().hex}"

        with app.app_context():
            claimed, _ = claim_or_replay(key, "digest")
            assert claimed is True
            # A 5xx must release the claim (not cache the error).
            finalize(key, _make_response(app, {"error": {"message": "boom"}}, 500), "digest")

        with pg_engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM task_dedup WHERE idempotency_key = :k"),
                {"k": key},
            ).fetchone()
        assert row is None  # released → a genuine retry can re-claim

    def test_release_drops_pending_claim(self, pg_engine, monkeypatch):
        app = Flask(__name__)
        _wire_idem_db(pg_engine, monkeypatch)
        key = f"agent:{uuid.uuid4().hex}"
        with app.app_context():
            claim_or_replay(key, "digest")
            release(key)
        with pg_engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM task_dedup WHERE idempotency_key = :k"),
                {"k": key},
            ).fetchone()
        assert row is None


# ---------------------------------------------------------------------------
# Route-level tests — same key twice does NOT re-run the agent
# ---------------------------------------------------------------------------


class _CountingAnswerAgent:
    """Agent that answers once per ``gen`` and records how often it ran.

    A class-level counter survives across the fresh instances handed back by
    the patched ``build_agent``, so the route-level test can assert the agent
    ran exactly once across two same-key POSTs.
    """

    ANSWER_TEXT = "The answer is 42."
    gen_calls = 0

    def __init__(self) -> None:
        from tests.api.v1.test_v1_tool_pause_finalization import (
            _FakeClientToolExecutor,
            _FakeLLM,
        )

        self.llm = _FakeLLM()
        self.tool_executor = _FakeClientToolExecutor()
        self.conversation_id = None
        self.initial_user_id = None
        self.tools: List[Dict[str, Any]] = []

    def gen(self, query: str = ""):
        # Write the base-class counter explicitly so subclasses (e.g. a
        # failing variant) share one run-count rather than shadowing it.
        _CountingAnswerAgent.gen_calls += 1
        yield {"answer": self.ANSWER_TEXT}


def _build_app() -> Flask:
    app = Flask(__name__)
    app.register_blueprint(v1_bp)
    return app


def _post_chat(client, body, api_key, idem_key=None):
    headers = {"Authorization": f"Bearer {api_key}"}
    if idem_key is not None:
        headers["Idempotency-Key"] = idem_key
    return client.post("/v1/chat/completions", headers=headers, json=body)


def _conv_count(conn, user_id: str) -> int:
    return conn.execute(
        text("SELECT count(*) FROM conversations WHERE user_id = :u"),
        {"u": user_id},
    ).scalar()


def _row_count(conn, user_id: str) -> int:
    return conn.execute(
        text(
            "SELECT count(*) FROM conversation_messages cm "
            "JOIN conversations c ON c.id = cm.conversation_id "
            "WHERE c.user_id = :u"
        ),
        {"u": user_id},
    ).scalar()


@pytest.mark.integration
class TestV1IdempotencyRoute:
    """Drive the real ``/v1/chat/completions`` route with/without a key."""

    QUESTION = {"messages": [{"role": "user", "content": "what is the answer?"}],
                "docsgpt": {"save_conversation": True}}

    def _fake_build_agent(self, question):  # noqa: ARG002
        return _CountingAnswerAgent()

    def test_same_key_twice_replays_without_rerunning_agent(
        self, pg_engine, monkeypatch
    ):
        user_id = f"user-{uuid.uuid4().hex[:8]}"
        api_key = f"key-{uuid.uuid4().hex[:8]}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user_id)
            _seed_agent(conn, user_id, api_key)

        app = _build_app()
        idem_key = f"idem-{uuid.uuid4().hex}"
        _CountingAnswerAgent.gen_calls = 0

        with _wire_v1_route_db(pg_engine, monkeypatch), patch(
            "docsgpt.api.answer.services.stream_processor.StreamProcessor"
            ".build_agent",
            self._fake_build_agent,
        ):
            _wire_idem_db(pg_engine, monkeypatch)
            with app.test_client() as c:
                resp1 = _post_chat(c, self.QUESTION, api_key, idem_key=idem_key)
                resp2 = _post_chat(c, self.QUESTION, api_key, idem_key=idem_key)

        assert resp1.status_code == 200, resp1.get_data(as_text=True)
        assert resp2.status_code == 200, resp2.get_data(as_text=True)
        body1, body2 = resp1.get_json(), resp2.get_json()
        # The retry returns the cached first response byte-for-byte.
        assert body2 == body1
        assert body2["choices"][0]["message"]["content"] == (
            _CountingAnswerAgent.ANSWER_TEXT
        )

        # Real dedup: the agent ran exactly once across the two POSTs...
        assert _CountingAnswerAgent.gen_calls == 1
        # ...and no duplicate conversation / answer row was appended.
        with pg_engine.connect() as conn:
            assert _conv_count(conn, user_id) == 1
            # One conversation, one terminal answer row (not two).
            assert _row_count(conn, user_id) == 1

    def test_completed_retry_survives_setup_failure(self, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        """The same agent can replay its answer even when setup is now unavailable."""
        user = f"user-{uuid.uuid4().hex}"
        key = f"key-{uuid.uuid4().hex}"
        other = f"key-{uuid.uuid4().hex}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user)
            _seed_agent(conn, user, key)
            _seed_agent(conn, user, other)

        app = _build_app()
        with _wire_v1_route_db(pg_engine, monkeypatch), app.test_client() as client:
            _wire_idem_db(pg_engine, monkeypatch)
            with patch(
                "docsgpt.api.v1.routes.StreamProcessor.build_agent", return_value=_CountingAnswerAgent()
            ):
                original = _post_chat(client, self.QUESTION, key, idem_key="retry")
            assert original.status_code == 200
            with patch(
                "docsgpt.api.v1.routes.StreamProcessor.build_agent", side_effect=RuntimeError("setup unavailable")
            ) as build:
                replay = _post_chat(client, self.QUESTION, key, idem_key="retry")
                assert replay.status_code == 200
                assert replay.data == original.data
                build.assert_not_called()
                # Another agent, even with the same owner, must attempt its own turn.
                assert _post_chat(client, self.QUESTION, other, idem_key="retry").status_code == 500
                build.assert_called_once()

    def test_mismatched_request_never_replays(self, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        """Both lookups reject key reuse, including when the first read missed."""
        user = f"user-{uuid.uuid4().hex}"
        key = f"key-{uuid.uuid4().hex}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user)
            _seed_agent(conn, user, key)

        app = _build_app()
        with (
            _wire_v1_route_db(pg_engine, monkeypatch),
            app.test_client() as client,
            patch("docsgpt.api.v1.routes.StreamProcessor.build_agent", return_value=_CountingAnswerAgent()) as build,
        ):
            _wire_idem_db(pg_engine, monkeypatch)
            original = _post_chat(client, self.QUESTION, key, idem_key="retry")
            assert original.status_code == 200
            different = {"messages": [{"role": "user", "content": "different"}]}
            conflict = _post_chat(client, different, key, idem_key="retry")
            assert conflict.status_code == 409
            assert conflict.get_json()["error"]["type"] == "idempotency_conflict"
            build.assert_called_once()
            with patch.object(v1_idem, "replay_completed", return_value=None):
                late = _post_chat(client, different, key, idem_key="retry")
            assert late.status_code == 409
            assert late.get_json() == conflict.get_json()
            assert build.call_count == 2
            assert _post_chat(client, self.QUESTION, key, idem_key="retry").data == original.data
            with pg_engine.connect() as conn:
                assert _row_count(conn, user) == 1

    def test_completed_retry_still_checks_access(self, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        """A cache hit cannot bypass conversation ownership or a new usage refusal."""
        user = f"user-{uuid.uuid4().hex}"
        key = f"key-{uuid.uuid4().hex}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user)
            agent_id = _seed_agent(conn, user, key)

        app = _build_app()
        with _wire_v1_route_db(pg_engine, monkeypatch), app.test_client() as client:
            _wire_idem_db(pg_engine, monkeypatch)
            scoped = scoped_key("retry", agent_id)
            digest = v1_idem.request_fingerprint(self.QUESTION)
            assert claim_or_replay(scoped, digest)[0]
            finalize(scoped, _make_response(app, {"cached": True}, 200), digest)
            denied = _make_response(app, {"error": "limit"}, 429)
            with (
                patch("docsgpt.api.v1.routes._V1AnswerHelper.check_usage", return_value=denied) as check,
                patch("docsgpt.api.v1.routes.StreamProcessor.build_agent") as build,
            ):
                response = client.post(
                    "/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Idempotency-Key": "retry",
                        "X-DocsGPT-Conversation-ID": str(uuid.uuid4()),
                    },
                    json=self.QUESTION,
                )
                assert response.status_code == 400
                check.assert_not_called()
                assert _post_chat(client, self.QUESTION, key, idem_key="retry").status_code == 429
                check.assert_called_once()
                check.side_effect = RuntimeError("private usage lookup error")
                failed = _post_chat(client, self.QUESTION, key, idem_key="retry")
                assert failed.status_code == 500
                assert failed.get_json() == {"error": {"message": "Internal server error", "type": "server_error"}}
                build.assert_not_called()

    def test_retry_requires_a_successful_access_check(self, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        """A failed policy read cannot release or consume a completed response."""
        user = f"user-{uuid.uuid4().hex}"
        key = f"key-{uuid.uuid4().hex}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user)
            agent_id = _seed_agent(conn, user, key)

        app = _build_app()
        with _wire_v1_route_db(pg_engine, monkeypatch), app.test_client() as client:
            _wire_idem_db(pg_engine, monkeypatch)
            scoped = scoped_key("retry", agent_id)
            digest = v1_idem.request_fingerprint(self.QUESTION)
            assert claim_or_replay(scoped, digest)[0]
            finalize(scoped, _make_response(app, {"cached": True}, 200), digest)
            with (
                patch("docsgpt.api.v1.routes.outside_access_refusal", side_effect=RuntimeError("read failed")),
                patch("docsgpt.api.v1.routes.StreamProcessor.build_agent") as build,
            ):
                response = _post_chat(client, self.QUESTION, key, idem_key="retry")
                assert response.status_code == 503
                assert response.get_json()["error"]["type"] == "server_error"
                build.assert_not_called()
            # A later successful policy read may still refuse outside access.
            with (
                patch("docsgpt.api.v1.routes.outside_access_refusal", return_value=AgentTeamLockedError()),
                patch.object(v1_idem, "replay_completed") as lookup,
            ):
                locked = _post_chat(client, self.QUESTION, key, idem_key="retry")
                assert locked.status_code == 403
                assert locked.get_json()["error"]["code"] == "agent_paused"
                lookup.assert_not_called()
            checks = iter([None, AgentTeamLockedError()])
            with patch("docsgpt.api.v1.routes.outside_access_refusal", side_effect=lambda *_: next(checks)):
                # The team locked access while the completed row was being read.
                refused = _post_chat(client, self.QUESTION, key, idem_key="retry")
                assert refused.status_code == 403
                assert refused.get_json()["error"]["code"] == "agent_paused"
            replay = _post_chat(client, self.QUESTION, key, idem_key="retry")
            assert replay.status_code == 200
            assert replay.get_json() == {"cached": True}

    def test_replay_skips_inline_file_processing(self, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        """A completed request must not store files or enqueue OCR a second time."""
        from tests.api.v1.test_v1_file_attachments_route import BODY

        user = f"user-{uuid.uuid4().hex}"
        key = f"key-{uuid.uuid4().hex}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user)
            agent_id = _seed_agent(conn, user, key)

        app = _build_app()
        with _wire_v1_route_db(pg_engine, monkeypatch), app.test_client() as client:
            _wire_idem_db(pg_engine, monkeypatch)
            scoped = scoped_key("file", agent_id)
            digest = v1_idem.request_fingerprint(BODY)
            assert claim_or_replay(scoped, digest)[0]
            finalize(scoped, _make_response(app, {"cached": True}, 200), digest)
            with patch("docsgpt.api.v1.routes.start_inline_files") as ingest:
                replay = _post_chat(client, BODY, key, idem_key="file")
            assert replay.status_code == 200
            assert replay.get_json() == {"cached": True}
            ingest.assert_not_called()

    def test_failed_replay_and_attachment_lookups_do_not_repeat_ocr(
        self, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The late claim can still replay without storing or queueing the same file."""
        from tests.api.v1.test_v1_file_attachments_route import BODY

        user = f"user-{uuid.uuid4().hex}"
        key = f"key-{uuid.uuid4().hex}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user)
            agent_id = _seed_agent(conn, user, key)

        app = _build_app()
        with _wire_v1_route_db(pg_engine, monkeypatch), app.test_client() as client:
            _wire_idem_db(pg_engine, monkeypatch)
            scoped = scoped_key("file", agent_id)
            digest = v1_idem.request_fingerprint(BODY)
            assert claim_or_replay(scoped, digest)[0]
            finalize(scoped, _make_response(app, {"cached": True}, 200), digest)
            with (
                patch.object(v1_idem, "db_readonly", side_effect=[RuntimeError("read failed"), v1_idem.db_readonly()]),
                patch("docsgpt.api.v1.attachments._find_parsed", side_effect=RuntimeError("read failed")) as find,
                patch("docsgpt.api.v1.attachments._store_original", return_value={"attachment_id": "new"}) as store,
                patch("docsgpt.api.v1.attachments._dispatch_parse") as dispatch,
                patch("docsgpt.api.v1.routes.StreamProcessor.build_agent", return_value=_CountingAnswerAgent()),
            ):
                result = _post_chat(client, BODY, key, idem_key="file")
            assert result.status_code == 200
            assert result.get_json() == {"cached": True}
            find.assert_called_once()
            store.assert_not_called()
            dispatch.assert_not_called()

    def test_failed_file_lookups_never_cache_an_incomplete_new_turn(
        self, pg_engine: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The same key can retry after storage recovers, without sending a raw file to the model."""
        from tests.api.v1.test_v1_file_attachments_route import BODY

        user = f"user-{uuid.uuid4().hex}"
        key = f"key-{uuid.uuid4().hex}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user)
            agent_id = _seed_agent(conn, user, key)
        app = _build_app()
        with _wire_v1_route_db(pg_engine, monkeypatch), app.test_client() as client:
            _wire_idem_db(pg_engine, monkeypatch)
            with (
                patch.object(v1_idem, "db_readonly", side_effect=RuntimeError("read failed")),
                patch("docsgpt.api.v1.attachments._find_parsed", side_effect=RuntimeError("read failed")),
                patch("docsgpt.api.v1.routes.StreamProcessor.build_agent", return_value=_CountingAnswerAgent()) as build,
            ):
                result = _post_chat(client, BODY, key, idem_key="fresh")
            assert result.status_code == 503
            assert result.get_json()["error"]["type"] == "server_error"
            build.assert_not_called()
            assert claim_or_replay(scoped_key("fresh", agent_id), v1_idem.request_fingerprint(BODY))[0]

    def test_no_key_runs_each_time(self, pg_engine, monkeypatch):
        """Opt-in: without a key, behavior is today's — each POST runs."""
        user_id = f"user-{uuid.uuid4().hex[:8]}"
        api_key = f"key-{uuid.uuid4().hex[:8]}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user_id)
            _seed_agent(conn, user_id, api_key)

        app = _build_app()
        _CountingAnswerAgent.gen_calls = 0

        with _wire_v1_route_db(pg_engine, monkeypatch), patch(
            "docsgpt.api.answer.services.stream_processor.StreamProcessor"
            ".build_agent",
            self._fake_build_agent,
        ):
            _wire_idem_db(pg_engine, monkeypatch)
            with app.test_client() as c:
                resp1 = _post_chat(c, self.QUESTION, api_key)
                resp2 = _post_chat(c, self.QUESTION, api_key)

        assert resp1.status_code == 200
        assert resp2.status_code == 200
        # Two independent runs → two conversations.
        assert _CountingAnswerAgent.gen_calls == 2
        with pg_engine.connect() as conn:
            assert _conv_count(conn, user_id) == 2

    def test_different_keys_run_independently(self, pg_engine, monkeypatch):
        user_id = f"user-{uuid.uuid4().hex[:8]}"
        api_key = f"key-{uuid.uuid4().hex[:8]}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user_id)
            _seed_agent(conn, user_id, api_key)

        app = _build_app()
        _CountingAnswerAgent.gen_calls = 0

        with _wire_v1_route_db(pg_engine, monkeypatch), patch(
            "docsgpt.api.answer.services.stream_processor.StreamProcessor"
            ".build_agent",
            self._fake_build_agent,
        ):
            _wire_idem_db(pg_engine, monkeypatch)
            with app.test_client() as c:
                _post_chat(c, self.QUESTION, api_key, idem_key="k-A")
                _post_chat(c, self.QUESTION, api_key, idem_key="k-B")

        assert _CountingAnswerAgent.gen_calls == 2
        with pg_engine.connect() as conn:
            assert _conv_count(conn, user_id) == 2

    def test_5xx_first_response_is_not_cached_and_retry_reruns(
        self, pg_engine, monkeypatch
    ):
        """A failed first response must NOT be cached: a retry re-runs."""
        user_id = f"user-{uuid.uuid4().hex[:8]}"
        api_key = f"key-{uuid.uuid4().hex[:8]}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user_id)
            _seed_agent(conn, user_id, api_key)

        app = _build_app()
        idem_key = f"idem-{uuid.uuid4().hex}"

        class _BoomAgent(_CountingAnswerAgent):
            def gen(self, query: str = ""):
                _CountingAnswerAgent.gen_calls += 1
                raise RuntimeError("upstream exploded")
                yield  # pragma: no cover - keeps gen a generator

        boom_state = {"fail": True}

        def _build(self, question):  # noqa: ARG001
            return _BoomAgent() if boom_state["fail"] else _CountingAnswerAgent()

        _CountingAnswerAgent.gen_calls = 0

        with _wire_v1_route_db(pg_engine, monkeypatch), patch(
            "docsgpt.api.answer.services.stream_processor.StreamProcessor"
            ".build_agent",
            _build,
        ):
            _wire_idem_db(pg_engine, monkeypatch)
            with app.test_client() as c:
                resp1 = _post_chat(c, self.QUESTION, api_key, idem_key=idem_key)
                # First attempt blew up (500) and released the claim. The key
                # is agent-id scoped at the route, so confirm release via a
                # table-wide count for this task_name (no live claim left).
                assert resp1.status_code == 500, resp1.get_data(as_text=True)
                with pg_engine.connect() as conn:
                    rows = conn.execute(
                        text(
                            "SELECT count(*) FROM task_dedup "
                            "WHERE task_name = :n"
                        ),
                        {"n": TASK_NAME},
                    ).scalar()
                assert rows == 0  # error was not cached; claim released

                # Retry: the agent now answers; idempotency did NOT cache the error.
                boom_state["fail"] = False
                resp2 = _post_chat(c, self.QUESTION, api_key, idem_key=idem_key)

        assert resp2.status_code == 200, resp2.get_data(as_text=True)
        # Agent ran twice total: the failing first + the successful retry.
        assert _CountingAnswerAgent.gen_calls == 2
        # The successful retry IS now cached.
        with pg_engine.connect() as conn:
            completed = conn.execute(
                text(
                    "SELECT count(*) FROM task_dedup "
                    "WHERE task_name = :n AND status = 'completed'"
                ),
                {"n": TASK_NAME},
            ).scalar()
        assert completed == 1


@pytest.mark.integration
class TestV1ReplayTrace:
    """A replayed request must not leave a failed trace behind."""

    QUESTION = TestV1IdempotencyRoute.QUESTION

    def test_replay_discards_its_setup_trace(self, pg_engine, monkeypatch):
        from docsgpt import tracing
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "TRACES_ENABLED", True)
        monkeypatch.setattr(settings, "TRACES_OTEL_EXPORT", False)
        user_id = f"user-{uuid.uuid4().hex[:8]}"
        api_key = f"key-{uuid.uuid4().hex[:8]}"
        with pg_engine.begin() as conn:
            _seed_user(conn, user_id)
            _seed_agent(conn, user_id, api_key)

        def _build_agent(processor, question):  # noqa: ARG001
            # What the real setup does: a trace holding the pre-fetch retrieval.
            processor.trace = tracing.start_trace(source="v1", capture_otel_context=False)
            with tracing.activate(processor.trace):
                with tracing.span(tracing.KIND_RETRIEVAL, "retrieval"):
                    pass
            return _CountingAnswerAgent()

        written = []
        app = _build_app()
        idem_key = f"idem-{uuid.uuid4().hex}"
        with _wire_v1_route_db(pg_engine, monkeypatch), patch(
            "docsgpt.api.answer.services.stream_processor.StreamProcessor.build_agent",
            _build_agent,
        ), patch("docsgpt.tracing.sink._write", side_effect=written.append), patch.object(
            # Simulate the first request completing during the retry's setup.
            v1_idem, "replay_completed", return_value=None
        ):
            _wire_idem_db(pg_engine, monkeypatch)
            with app.test_client() as c:
                resp1 = _post_chat(c, self.QUESTION, api_key, idem_key=idem_key)
                resp2 = _post_chat(c, self.QUESTION, api_key, idem_key=idem_key)

        assert resp1.status_code == resp2.status_code == 200
        # The first request's trace is written on the background writer, so
        # wait for it. A replay's trace is dropped synchronously, and an
        # unclaimed-trace flush would be synchronous too, so any stray write
        # is already in ``written`` by the time the responses return.
        deadline = time.monotonic() + 5
        while not written and time.monotonic() < deadline:
            time.sleep(0.02)
        # Only the first request's trace is written, and it is not a failure.
        assert [t.status for t in written] == ["ok"]
