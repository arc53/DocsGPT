"""Smoke tests for ``agent_webhook_worker`` (the shared headless runner).

``agent_webhook_worker`` doesn't write to Postgres directly — it only
*reads* the agent row. The concrete PG side-effect we assert is
therefore a read: the task has to resolve the row from the ephemeral
DB to proceed at all; if the lookup returned ``None`` the task would
short-circuit with a "not found" error.

The LLM, retriever, and agent factory are all stubbed — we only care
that the PG read path wires up correctly.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from docsgpt.storage.db.repositories.agents import AgentsRepository


@pytest.mark.unit
class TestAgentWebhookWorker:
    def test_resolves_agent_by_uuid_and_runs_logic(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.agents import headless_runner

        agent = AgentsRepository(pg_conn).create(
            user_id="alice",
            name="hook-agent",
            status="active",
            agent_type="classic",
            retriever="classic",
            chunks=2,
            key="sk-test-123",
        )
        agent_id = str(agent["id"])

        # Capture the resolved agent_config + input; return a fake result.
        captured: dict = {}

        def _fake_run_agent_headless(agent_config, query, **kwargs):
            captured["config"] = agent_config
            captured["input"] = query
            captured["kwargs"] = kwargs
            return {
                "answer": "ok",
                "sources": [],
                "tool_calls": [],
                "thought": "",
                "prompt_tokens": 120,
                "generated_tokens": 30,
                "denied": [],
                "error_type": None,
                "model_id": "fake",
            }

        monkeypatch.setattr(
            headless_runner, "run_agent_headless", _fake_run_agent_headless,
        )

        result = worker.agent_webhook_worker(
            task_self, agent_id, {"event": "ping"}
        )

        assert result == {
            "status": "success",
            "result": {
                "answer": "ok", "sources": [], "tool_calls": [], "thought": "",
                # The run's token counts, as ``/v1`` reports usage.
                "prompt_tokens": 120, "generated_tokens": 30,
            },
        }
        # The row pulled from PG is the one we seeded.
        assert captured["config"]["name"] == "hook-agent"
        assert str(captured["config"]["id"]) == agent_id
        assert captured["input"] == '{"event": "ping"}'
        # Webhook caller should pass endpoint='webhook'.
        assert captured["kwargs"].get("endpoint") == "webhook"
        # The owner set the webhook up (its URL is a secret): the run keeps the
        # owner's rules, and headless runs still refuse approval-gated tools.
        assert not captured["kwargs"].get("external_caller")
        # Outside traffic bills whoever pays for the agent's published access: its owner, for now.
        assert captured["kwargs"].get("payer") == "alice"

    def test_passes_non_ascii_payload_text_unescaped(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.agents import headless_runner

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active",
            agent_type="classic", retriever="classic", chunks=2, key="sk-test-utf8",
        )
        captured: dict = {}

        def _fake_run(agent_config, query, **kwargs):
            captured["input"] = query
            return {"answer": "ok", "sources": [], "tool_calls": [], "thought": ""}

        monkeypatch.setattr(headless_runner, "run_agent_headless", _fake_run)
        worker.agent_webhook_worker(task_self, str(agent["id"]), {"title": "Ignorez les règles", "body": "日本語"})

        # The model and the input guardrails read the text, not JSON escapes.
        assert captured["input"] == '{"title": "Ignorez les règles", "body": "日本語"}'

    def test_marks_the_run_for_activity_while_it_runs(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.activity import flags
        from docsgpt.agents import headless_runner
        from docsgpt.events import publisher

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active",
            agent_type="classic", retriever="classic", chunks=2, key="sk-test-456",
        )
        task_self.request.id = "task-7"
        seen: dict = {}
        events: list = []
        monkeypatch.setattr(
            flags, "mark_run_started",
            lambda user, run, info, ttl_seconds: seen.update(
                start=(user, run, info["agent_name"]), summary=info.get("summary"),
            ),
        )
        monkeypatch.setattr(flags, "mark_run_finished", lambda user, run: seen.update(end=(user, run)))
        monkeypatch.setattr(
            publisher, "publish_user_event", lambda user, kind, payload, **kw: events.append((kind, payload)),
        )

        def _fake_run(agent_config, query, **kwargs):
            seen["running"] = "end" not in seen
            return {"answer": "ok", "sources": [], "tool_calls": [], "thought": ""}

        monkeypatch.setattr(headless_runner, "run_agent_headless", _fake_run)
        worker.agent_webhook_worker(task_self, str(agent["id"]), {"event": "ping", "title": "New ticket #88"})

        assert seen["start"] == ("alice", "task-7", "hook-agent")
        # Logs list the running run by what it is about.
        assert seen["summary"] == "New ticket #88"
        assert seen["running"] is True
        assert seen["end"] == ("alice", "task-7")
        assert [payload["running"] for kind, payload in events if kind == "activity.updated"] == [True, False]

    def test_missing_agent_raises(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        from docsgpt import worker
        from docsgpt.agents import headless_runner

        monkeypatch.setattr(
            headless_runner, "run_agent_headless", lambda *a, **k: {},
        )
        with pytest.raises(ValueError, match="not found"):
            worker.agent_webhook_worker(task_self, "no-such-agent", {})

    def test_agent_webhook_worker_propagates_runtime_errors(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """Headless runner errors must raise — a returned dict reads as success."""
        from docsgpt import worker
        from docsgpt.agents import headless_runner
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active",
            agent_type="classic", retriever="classic", chunks=2, key="sk-test-123",
        )
        agent_id = str(agent["id"])

        def _boom(*a, **k):
            raise RuntimeError("LLM exploded")

        monkeypatch.setattr(headless_runner, "run_agent_headless", _boom)

        with pytest.raises(RuntimeError, match="LLM exploded"):
            worker.agent_webhook_worker(task_self, agent_id, {"event": "ping"})

    @pytest.mark.parametrize(
        "error_type,error,answer",
        [
            ("stream_error", "Fallback LLM also failed mid-stream", "half an ans"),
            ("tool_not_allowed", "headless allowlist blocked required tool: send_message", ""),
        ],
    )
    def test_a_run_that_returned_an_error_is_reported_failed(
        self, pg_conn, patch_worker_db, task_self, monkeypatch, error_type, error, answer
    ):
        """The caller polls ``/api/task_status``: the task ends ``SUCCESS`` with this dict as its ``result``."""
        import json

        from docsgpt import worker
        from docsgpt.agents import headless_runner

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active",
            agent_type="classic", retriever="classic", chunks=2, key="sk-test-f",
        )
        monkeypatch.setattr(
            headless_runner,
            "run_agent_headless",
            lambda *a, **k: {
                "answer": answer, "sources": [], "tool_calls": [{"tool_name": "t"}], "thought": "",
                "prompt_tokens": 9, "generated_tokens": 2, "error_type": error_type, "error": error,
            },
        )

        result = worker.agent_webhook_worker(task_self, str(agent["id"]), {"event": "ping"})

        # Round-tripped as the result backend stores it.
        assert json.loads(json.dumps(result)) == result
        assert result["status"] == "failed"
        assert result["error_type"] == error_type
        assert result["error"] == error
        # What the run produced is kept.
        assert result["result"]["answer"] == answer
        assert result["result"]["tool_calls"] == [{"tool_name": "t"}]
        assert (result["result"]["prompt_tokens"], result["result"]["generated_tokens"]) == (9, 2)

    def test_quota_refusal_is_returned_not_retried(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """A spent quota cannot succeed on retry, so the task must not raise.

        The payer's allowance reads to the webhook caller as a pause, without the payer's numbers.
        """
        from datetime import datetime, timezone

        from docsgpt import worker
        from docsgpt.agents import headless_runner
        from docsgpt.api.owner_pause import PAUSED_CODE, PAUSED_MESSAGE
        from docsgpt.quotas.service import QuotaExceeded, QuotaExceededError

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active",
            agent_type="classic", retriever="classic", chunks=2, key="sk-test-q",
        )
        exceeded = QuotaExceeded(
            user_id="alice", bucket="all", budget="cost", usage=5.0, limit=5.0,
            source="user", source_id=None,
            resets_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
        )

        def _refuse(*a, **k):
            raise QuotaExceededError(exceeded)

        monkeypatch.setattr(headless_runner, "run_agent_headless", _refuse)

        result = worker.agent_webhook_worker(task_self, str(agent["id"]), {"event": "ping"})

        assert result == {"status": PAUSED_CODE, "error": PAUSED_MESSAGE}
        assert "$5.00" not in result["error"]

    def test_a_workflow_waiting_for_a_person_ends_the_task_cleanly(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """An Ask a Person step stops the run: the task returns ``waiting`` and the request, not a failure."""
        from docsgpt import worker
        from docsgpt.agents import headless_runner

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active",
            agent_type="classic", retriever="classic", chunks=2, key="sk-test-w",
        )
        request = {"id": "11111111-1111-1111-1111-111111111111", "status": "open", "title": "Approve", "deadline": "d"}
        monkeypatch.setattr(
            headless_runner,
            "run_agent_headless",
            lambda *a, **k: {"answer": "Checked.", "sources": [], "tool_calls": [], "thought": "", "waiting": request},
        )

        result = worker.agent_webhook_worker(task_self, str(agent["id"]), {"event": "ping"})

        assert result["status"] == "waiting"
        assert result["waiting"] == {
            "status": "waiting", "request_id": request["id"], "title": "Approve", "deadline": "d",
        }
        assert result["result"]["answer"] == "Checked."

    def test_soft_time_limit_is_returned_as_timeout(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """A run past WEBHOOK_RUN_TIMEOUT ends with a timeout result, not a crash."""
        from celery.exceptions import SoftTimeLimitExceeded

        from docsgpt import worker
        from docsgpt.agents import headless_runner

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active",
            agent_type="classic", retriever="classic", chunks=2, key="sk-test-t",
        )

        def _too_slow(*a, **k):
            raise SoftTimeLimitExceeded()

        monkeypatch.setattr(headless_runner, "run_agent_headless", _too_slow)

        result = worker.agent_webhook_worker(task_self, str(agent["id"]), {"event": "ping"})

        assert result["status"] == "timeout"
        assert "WEBHOOK_RUN_TIMEOUT" in result["error"]

    def test_webhook_journals_headless_denial_for_approval_gated_tool(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        """Wire-through: approval-gated denial journals to tool_call_attempts."""
        from contextlib import contextmanager
        from types import SimpleNamespace

        from docsgpt import worker
        from docsgpt.agents import headless_runner
        from docsgpt.agents.tool_executor import ToolExecutor
        from docsgpt.llm.handlers.base import (
            LLMHandler,
            ToolCall,
        )
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active",
            agent_type="classic", retriever="classic", chunks=2,
            key="sk-deny-test",
        )
        agent_id = str(agent["id"])

        @contextmanager
        def _use_pg_conn():
            yield pg_conn

        monkeypatch.setattr(
            "docsgpt.agents.tool_executor.db_session", _use_pg_conn,
        )

        # Stub model resolution + retriever so the call threads through.
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_default_model_id",
            lambda: "gpt-4",
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.validate_model_id",
            lambda m, **_kwargs: True,
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_provider_from_model_id",
            lambda m, **_kwargs: "openai",
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda p: "sk-test",
        )
        monkeypatch.setattr(
            "docsgpt.utils.calculate_doc_token_budget",
            lambda model_id=None, **_kwargs: 1000,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.get_prompt",
            lambda prompt_id: "prompt text",
        )
        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
            lambda *a, **kw: SimpleNamespace(search=lambda q: []),
        )

        # Approval-gated tool + an agent that funnels one call through handle_tool_calls.
        approval_tool_id = "tool-approval-gated"
        approval_tool_row = {
            "id": approval_tool_id,
            "name": "telegram",
            "actions": [
                {
                    "name": "send_message",
                    "active": True,
                    "require_approval": True,
                    "parameters": {"type": "object", "properties": {}},
                },
            ],
        }

        def _fake_agent_factory(*a, **kw):
            executor: ToolExecutor = kw["tool_executor"]
            tools_dict = {approval_tool_id: approval_tool_row}
            executor._name_to_tool = {
                "send_message": (approval_tool_id, "send_message"),
            }

            class _MockLLM:
                token_usage: dict = {}

            class _FakeAgent:
                def __init__(self):
                    self.tool_executor = executor
                    self.llm = _MockLLM()
                    self.conversation_id = None

                def bind_guardrail_message_id(self, message_id):
                    pass

                def gen(self, query):
                    # arguments must be a JSON string for the default OpenAI-shaped parser.
                    import json as _json
                    call = ToolCall(
                        id="webhook-denial-call",
                        name="send_message",
                        arguments=_json.dumps({"to": "x"}),
                    )

                    class _Handler(LLMHandler):
                        def parse_response(self, response):
                            return None

                        def create_tool_message(self, tool_call, result):
                            return {
                                "role": "tool",
                                "tool_call_id": tool_call.id,
                                "content": result,
                            }

                        def _iterate_stream(self, response):
                            yield from ()

                    handler = _Handler()
                    for evt in handler.handle_tool_calls(
                        self, [call], tools_dict, [],
                    ):
                        yield evt
                    yield {"answer": "ack"}

            return _FakeAgent()

        monkeypatch.setattr(
            "docsgpt.agents.agent_creator.AgentCreator.create_agent",
            _fake_agent_factory,
        )
        monkeypatch.setattr(headless_runner, "db_readonly", _use_pg_conn)

        result = worker.agent_webhook_worker(
            task_self, agent_id, {"event": "ping"}
        )

        assert result["status"] == "success"

        from sqlalchemy import text as sql_text

        row = pg_conn.execute(
            sql_text(
                "SELECT status, error FROM tool_call_attempts "
                "WHERE call_id = :cid"
            ),
            {"cid": "webhook-denial-call"},
        ).fetchone()
        assert row is not None, "denial must be journaled"
        assert row.status == "failed"
        assert (row.error or "").startswith("headless: ")


@pytest.mark.unit
class TestRunAgentHeadlessFromWebhook:
    def test_reads_source_row_from_pg(
        self, pg_conn, patch_worker_db, monkeypatch
    ):
        """Smoke-test that run_agent_headless reads the source row from PG."""
        from contextlib import contextmanager

        from docsgpt.agents import headless_runner
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        @contextmanager
        def _use_pg_conn():
            yield pg_conn
        monkeypatch.setattr(headless_runner, "db_readonly", _use_pg_conn)

        src = SourcesRepository(pg_conn).create(
            "src",
            user_id="alice",
            type="local",
        )
        source_id = str(src["id"])

        # Silence model/provider resolution so we don't need a real key.
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_default_model_id", lambda: "gpt-4"
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.validate_model_id", lambda m, **_kwargs: True
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_provider_from_model_id",
            lambda m, **_kwargs: "openai",
        )
        monkeypatch.setattr(
            "docsgpt.core.model_utils.get_api_key_for_provider",
            lambda p: "sk-test",
        )
        monkeypatch.setattr(
            "docsgpt.utils.calculate_doc_token_budget",
            lambda model_id=None, **_kwargs: 1000,
        )
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.get_prompt",
            lambda prompt_id: "prompt text",
        )

        # Retriever search returns no docs; agent gen yields a single answer
        # line so the aggregation loop runs through.
        captured_source: dict = {}

        class _FakeRetriever:
            def __init__(self, *args, **kwargs):
                captured_source.update(kwargs.get("source", {}))

            def search(self, query):
                return []

        monkeypatch.setattr(
            "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
            lambda *a, **kw: _FakeRetriever(**kw),
        )

        fake_agent = MagicMock(name="agent")
        fake_agent.gen.return_value = iter([{"answer": "done"}])
        fake_agent.current_token_count = 0
        monkeypatch.setattr(
            "docsgpt.agents.agent_creator.AgentCreator.create_agent",
            lambda *a, **kw: fake_agent,
        )

        agent_config = {
            "id": "agent-uuid",
            "source_id": source_id,
            "user_id": "alice",
            "key": "sk-user",
            "agent_type": "classic",
            "chunks": 2,
            "prompt_id": "default",
        }

        outcome = headless_runner.run_agent_headless(agent_config, "hello")

        assert outcome["answer"] == "done"
        assert captured_source.get("active_docs") == [source_id]


def _pr_payload(diff_chars=30000):
    return {
        "event": "pr_opened",
        "pr": {
            "number": 42,
            "url": "https://example.test/pr/42",
            "title": "Fix login redirect",
            "body": "Users were sent to /home after signing in from a deep link.",
            "diff_excerpt": "+" * diff_chars,
        },
        "repository": {"full_name": "acme/app", "id": 12345},
    }


@pytest.mark.unit
class TestWebhookRetrievalQuery:
    """A webhook run searches with the payload's human-written text, bounded.

    The whole JSON used to be the retrieval query: keys, ids, URLs and a diff
    of tens of thousands of characters, which drowned what the event was
    about and OOM-killed a long-context embedder.
    """

    def test_prefers_title_and_body_over_the_diff(self):
        from docsgpt.worker import _webhook_retrieval_query

        query = _webhook_retrieval_query(_pr_payload())

        assert query == (
            "Fix login redirect\nUsers were sent to /home after signing in from a deep link."
        )

    def test_is_bounded(self):
        from docsgpt.worker import _WEBHOOK_QUERY_MAX_CHARS, _webhook_retrieval_query

        payload = _pr_payload()
        payload["pr"]["body"] = "x" * 50000

        assert len(_webhook_retrieval_query(payload)) <= _WEBHOOK_QUERY_MAX_CHARS

    def test_without_text_fields_falls_back_to_the_json_bounded(self):
        import json

        from docsgpt.worker import _WEBHOOK_QUERY_MAX_CHARS, _webhook_retrieval_query

        payload = {"id": 7, "values": list(range(5000))}
        query = _webhook_retrieval_query(payload)

        assert query == json.dumps(payload)[:_WEBHOOK_QUERY_MAX_CHARS]

    def test_the_documented_question_field_is_searched(self):
        """The webhook docs' own examples send ``question``."""
        from docsgpt.worker import _webhook_retrieval_query

        payload = {"metadata": {"trace": "x" * 5000}, "question": "Summarize order 4567"}

        assert _webhook_retrieval_query(payload) == "Summarize order 4567"

    def test_query_and_prompt_fields_are_searched(self):
        from docsgpt.worker import _webhook_retrieval_query

        assert _webhook_retrieval_query({"query": "refund policy"}) == "refund policy"
        assert _webhook_retrieval_query({"prompt": "draft a reply"}) == "draft a reply"

    def test_repeated_text_is_kept_once(self):
        from docsgpt.worker import _webhook_retrieval_query

        payload = {"title": "Outage", "issue": {"title": "Outage", "summary": "DB down"}}

        assert _webhook_retrieval_query(payload) == "Outage\nDB down"

    def test_lists_are_searched(self):
        from docsgpt.worker import _webhook_retrieval_query

        payload = {"commits": [{"message": "Bump deps"}, {"message": "Fix typo"}]}

        assert _webhook_retrieval_query(payload) == "Bump deps\nFix typo"

    def test_a_non_dict_payload_still_yields_a_query(self):
        from docsgpt.worker import _webhook_retrieval_query

        assert _webhook_retrieval_query([{"text": "hello"}]) == "hello"
        assert _webhook_retrieval_query("plain") == '"plain"'

    def test_worker_passes_the_query_and_keeps_the_full_json_for_the_llm(
        self, pg_conn, patch_worker_db, task_self, monkeypatch
    ):
        import json

        from docsgpt import worker
        from docsgpt.agents import headless_runner

        agent = AgentsRepository(pg_conn).create(
            user_id="alice", name="hook-agent", status="active", agent_type="classic",
        )
        captured: dict = {}

        def _fake_run_agent_headless(agent_config, query, **kwargs):
            captured["input"] = query
            captured["kwargs"] = kwargs
            return {"answer": "ok"}

        monkeypatch.setattr(headless_runner, "run_agent_headless", _fake_run_agent_headless)
        payload = _pr_payload()

        worker.agent_webhook_worker(task_self, str(agent["id"]), payload)

        assert captured["input"] == json.dumps(payload)
        assert captured["kwargs"]["retrieval_query"] == worker._webhook_retrieval_query(payload)
