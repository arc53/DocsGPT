"""Tests for the job lifecycle against a real database."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from docsgpt.background import jobs
from docsgpt.background.context import BackgroundContext
from docsgpt.storage.db.repositories.background_jobs import BackgroundJobsRepository
from docsgpt.storage.db.repositories.tool_call_attempts import ToolCallAttemptsRepository


pytestmark = pytest.mark.fresh_db


def _context(conversation_id, message_id, auto_resume=True):
    context = BackgroundContext(user_id="u1", conversation_id=conversation_id, origin_message_id=message_id)
    context._auto_resume = auto_resume
    return context


def _seed_turn(engine, message_id, *, job_id_entry=None):
    """Give the origin message a running tool-call entry and a proposed journal row."""
    with engine.begin() as conn:
        entries = [{"call_id": "c1", "status": "pending", "result": "running", "job_id": job_id_entry}]
        conn.execute(
            text("UPDATE conversation_messages SET tool_calls = CAST(:tc AS jsonb) WHERE id = CAST(:id AS uuid)"),
            {"tc": json.dumps(entries), "id": message_id},
        )
        ToolCallAttemptsRepository(conn).record_proposed(
            f"{message_id}:c1", "read_webpage", "read", {"url": "u"}, message_id=message_id, user_id="u1"
        )


def _job_row(engine, job_id):
    with engine.connect() as conn:
        return BackgroundJobsRepository(conn).get(job_id)


def _journal(engine, key):
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT status, result, error FROM tool_call_attempts WHERE call_id = :k"), {"k": key}
        ).fetchone()
    return row._mapping if row is not None else None


def _entry(engine, message_id):
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT tool_calls FROM conversation_messages WHERE id = CAST(:id AS uuid)"), {"id": message_id}
        ).fetchone()[0][0]


class _Tool:
    def __init__(self):
        self.drained = False

    def get_artifact_id(self, action_name, **kwargs):
        return "art-1"

    def get_artifacts(self, action_name, **kwargs):
        return [
            {"id": "art-1", "filename": "out.csv", "ref": "A1", "version": 3},
            {"id": "art-2", "filename": "legacy.csv", "ref": "A2"},
        ]

    def drain_native_parts(self):
        self.drained = True
        return [{"label": "chart"}]


class TestCreate:
    def test_writes_a_redacted_working_job(self, bg_db, conversation, monkeypatch):
        published = []
        monkeypatch.setattr(jobs, "publish_job_updated", published.append)
        conversation_id, message_id = conversation
        row, created = jobs.create_job(
            _context(conversation_id, message_id),
            tool_name="code_executor",
            action_name="run_code",
            journal_key=f"{message_id}:c1",
            arguments={"code": "x" * 9000, "api_key": "sk-secret"},
        )
        assert created is True
        assert row["kind"] == "code_exec"
        assert row["args"]["api_key"] == "[REDACTED]"
        assert len(row["args"]["code"]) < 9000
        assert row["lease_owner"]
        assert row["auto_resume"] is True
        assert published and published[0]["id"] == row["id"]

    def test_a_job_started_by_a_continuation_turn_says_so(self, bg_db, conversation, monkeypatch):
        monkeypatch.setattr(jobs, "publish_job_updated", lambda row: None)
        conversation_id, message_id = conversation
        context = _context(conversation_id, message_id)
        plain, _ = jobs.create_job(context, tool_name="t", action_name="a", journal_key="k1", arguments={})
        assert "started_by_continuation" not in plain["external"]

        context.continuation = True
        woken, _ = jobs.create_job(
            context, tool_name="t", action_name="a", journal_key="k2", arguments={}, external={"handle": "h"}
        )
        assert woken["external"] == {"handle": "h", "started_by_continuation": True}

    def test_caps(self, bg_db, conversation, monkeypatch):
        conversation_id, message_id = conversation
        context = _context(conversation_id, message_id)
        monkeypatch.setattr(jobs.settings, "BACKGROUND_MAX_JOBS_PER_CONVERSATION", 1)
        assert jobs.within_caps(context) is True
        jobs.create_job(context, tool_name="t", action_name="a", journal_key="k1", arguments={})
        assert jobs.within_caps(context) is False


class TestFinalize:
    def test_completed_call_settles_journal_and_entry(self, bg_db, conversation, monkeypatch):
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id),
            tool_name="read_webpage",
            action_name="read",
            journal_key=f"{message_id}:c1",
            arguments={"url": "u"},
        )
        _seed_turn(bg_db, message_id, job_id_entry=row["id"])
        tool = _Tool()
        done = jobs.complete_from_tool(
            row["id"], tool=tool, action_name="read", parameters={}, value={"text": "page \x00body"}
        )
        assert done["status"] == "completed"
        assert done["result"]["status"] == "completed"
        assert "\x00" not in done["result"]["text"]
        assert done["result"]["artifacts"] == tool.get_artifacts("read")
        assert tool.drained is True
        journal = _journal(bg_db, f"{message_id}:c1")
        assert journal["status"] == "confirmed"
        entry = _entry(bg_db, message_id)
        assert entry["status"] == "completed"
        assert entry["job_status"] == "completed"
        assert entry["artifact_id"] == "art-1"
        assert entry["artifacts"] == done["result"]["artifacts"]
        assert entry["job_started_at"] and entry["job_finished_at"] >= entry["job_started_at"]
        assert entry["job_notices"] == []

    @pytest.mark.parametrize("guardrails", [True, False])
    def test_a_result_too_long_to_show_is_stored_whole_for_the_conversation(
        self, bg_db, conversation, monkeypatch, tmp_path, guardrails
    ):
        from types import SimpleNamespace

        from docsgpt.agents import tool_result_refs
        from docsgpt.background.results import final_view
        from docsgpt.storage.local import LocalStorage

        store = LocalStorage(base_dir=str(tmp_path))
        monkeypatch.setattr(tool_result_refs, "_storage", lambda: store)
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        # Switching guardrails off skips the scan, not the whole result's storage.
        monkeypatch.setattr(jobs.settings, "GUARDRAILS_ENABLED", guardrails)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="mcp_tool", action_name="list_orders",
            journal_key=f"{message_id}:c1", arguments={},
        )
        _seed_turn(bg_db, message_id, job_id_entry=row["id"])
        orders = [{"id": i, "total": i * 2} for i in range(2000)]
        value = {"content": [{"type": "text", "text": json.dumps(orders)}], "isError": False}

        done = jobs.complete_from_tool(row["id"], tool=object(), action_name="list_orders", parameters={}, value=value)

        ref = done["result"]["result_ref"]
        assert "JSON array of 2,000 items" in done["result"]["ref_text"]
        # The job keeps its bounded text for the card and the journal.
        assert len(done["result"]["text"]) <= 64_000
        assert _entry(bg_db, message_id)["result_ref"] == ref
        reader = SimpleNamespace(user="u1", conversation_id=str(conversation_id))
        assert tool_result_refs.load_result(ref, executor=reader).data == orders
        other = SimpleNamespace(user="u2", conversation_id=str(conversation_id))
        assert tool_result_refs.load_result(ref, executor=other) is None
        view = final_view(done, max_chars=16_000, by_ref=True)
        assert view["result_ref"] == ref and "query_tool_result" in view["result"]

    def test_a_filled_secret_escaped_go_style_is_not_stored_decoded(self, bg_db, conversation, monkeypatch, tmp_path):
        from types import SimpleNamespace

        from docsgpt.agents import tool_result_refs
        from docsgpt.storage.local import LocalStorage

        monkeypatch.setattr(tool_result_refs, "_storage", lambda: LocalStorage(base_dir=str(tmp_path)))
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="mcp_tool", action_name="list_orders",
            journal_key=f"{message_id}:c1", arguments={},
        )
        _seed_turn(bg_db, message_id, job_id_entry=row["id"])
        orders = [{"id": i, "total": i * 2} for i in range(2000)]
        # Go's json.Marshal escapes &, < and >, so the call's raw-string redaction never saw the secret.
        text = json.dumps({"t": "a&b<c>", "orders": orders}).replace("a&b<c>", "a\\u0026b\\u003cc\\u003e")
        assert "a&b<c>" not in text
        value = {"content": [{"type": "text", "text": text}], "isError": False}

        done = jobs.complete_from_tool(
            row["id"], tool=object(), action_name="list_orders", parameters={}, value=value,
            secrets={"a&b<c>": "{{secret:K}}"},
        )

        reader = SimpleNamespace(user="u1", conversation_id=str(conversation_id))
        stored = tool_result_refs.load_result(done["result"]["result_ref"], executor=reader).data
        assert stored["t"] == "{{secret:K}}" and stored["orders"] == orders
        # The job's own copies (its text, the card's entry) get the reference too, not the escaped form.
        kept = json.dumps([done["result"], _entry(bg_db, message_id)], default=str)
        assert "a&b<c>" not in kept and "a\\u0026b" not in kept and "a\\\\u0026b" not in kept

    def test_the_guardrails_scan_a_stored_result_decoded(self, bg_db, conversation, monkeypatch, tmp_path):
        from docsgpt.agents import tool_result_refs
        from docsgpt.storage.local import LocalStorage

        monkeypatch.setattr(tool_result_refs, "_storage", lambda: LocalStorage(base_dir=str(tmp_path)))
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        scanned = []

        def guard(job, *values):
            scanned.append(values[0])
            return values

        monkeypatch.setattr("docsgpt.background.guard.guard_job_texts", guard)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="mcp_tool", action_name="a", journal_key="k", arguments={}
        )
        rows = [{"id": i, "note": "blocked térm"} for i in range(2000)]
        # The server escapes é, so the envelope's text only has it double-escaped.
        value = {"content": [{"type": "text", "text": json.dumps(rows)}], "isError": False}
        assert "térm" not in json.dumps(value, ensure_ascii=False)

        done = jobs.complete_from_tool(row["id"], tool=object(), action_name="a", parameters={}, value=value)

        assert "result_ref" in done["result"]
        assert "blocked térm" in scanned[0] and '"content"' not in scanned[0]

    def test_a_long_result_the_guardrails_change_is_not_stored(self, bg_db, conversation, monkeypatch, tmp_path):
        from docsgpt.agents import tool_result_refs
        from docsgpt.storage.local import LocalStorage

        monkeypatch.setattr(tool_result_refs, "_storage", lambda: LocalStorage(base_dir=str(tmp_path)))
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        scanned = []

        def guard(job, *values):
            scanned.append(values[0])
            return ("[redacted]",) + values[1:]

        monkeypatch.setattr("docsgpt.background.guard.guard_job_texts", guard)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="t", action_name="a", journal_key="k", arguments={}
        )
        whole = json.dumps([{"id": i, "secret": "sk-x"} for i in range(2000)])

        done = jobs.complete_from_tool(row["id"], tool=object(), action_name="a", parameters={}, value=whole)

        assert scanned == [whole]
        assert done["result"]["text"] == "[redacted]"
        assert "result_ref" not in done["result"]
        assert not (tmp_path / tool_result_refs.ROOT).exists()

    def test_the_entry_keeps_the_jobs_notices(self, bg_db, conversation):
        _conversation_id, message_id = conversation
        _seed_turn(bg_db, message_id, job_id_entry="job-x")
        with bg_db.begin() as conn:
            jobs.patch_origin_entry(conn, {
                "id": "job-x", "origin_message_id": message_id, "status": "lost",
                "error": {"type": "DeviceInterrupted", "pid": 4242}, "result": {"truncated": True},
            })
        entry = _entry(bg_db, message_id)
        assert entry["job_status"] == "lost" and entry["status"] == "error"
        assert entry["job_notices"] == [{"code": "device_interrupted", "pid": 4242}, {"code": "output_truncated"}]

    def test_a_tool_can_shape_what_its_job_keeps(self, bg_db, conversation, monkeypatch):
        """code_executor drops its environment banner and session from a background result (job_result)."""
        from docsgpt.agents.tools.code_executor import CodeExecutorTool

        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="code_executor", action_name="run_code",
            journal_key=f"{message_id}:c9", arguments={},
        )

        class _Code(_Tool):
            job_result = staticmethod(CodeExecutorTool.job_result)

        value = {"status": "ok", "session": "new", "environment": "banner", "stdout_tail": "done"}
        done = jobs.complete_from_tool(row["id"], tool=_Code(), action_name="run_code", parameters={}, value=value)
        assert json.loads(done["result"]["text"]) == {"status": "ok", "stdout_tail": "done"}

    def test_a_code_runs_own_exception_is_kept_on_the_job(self, bg_db, conversation, monkeypatch):
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="code_executor", action_name="run_code",
            journal_key="k", arguments={},
        )

        class _Code(_Tool):
            def job_script_error(self):
                return "AttributeError"

        value = {"status": "error", "error": "AttributeError: 'str' object has no attribute 'save'"}
        done = jobs.complete_from_tool(row["id"], tool=_Code(), action_name="run_code", parameters={}, value=value)
        assert done["status"] == "failed"
        assert done["result"]["script_error"] == "AttributeError"

    def test_in_band_error_fails_the_job(self, bg_db, conversation, monkeypatch):
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="t", action_name="a", journal_key="k", arguments={}
        )
        done = jobs.complete_from_tool(
            row["id"], tool=object(), action_name="a", parameters={}, value={"status": "error", "error": "nope"}
        )
        assert done["status"] == "failed"
        assert done["result"]["status"] == "error"

    def test_exception_fails_the_job_and_the_journal(self, bg_db, conversation, monkeypatch):
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id),
            tool_name="read_webpage",
            action_name="read",
            journal_key=f"{message_id}:c1",
            arguments={},
        )
        _seed_turn(bg_db, message_id, job_id_entry=row["id"])
        done = jobs.complete_from_tool(
            row["id"], tool=object(), action_name="read", parameters={}, error=TimeoutError("read timed out")
        )
        assert done["status"] == "failed"
        assert done["error"] == {"type": "TimeoutError", "message": "read timed out"}
        assert _journal(bg_db, f"{message_id}:c1")["status"] == "failed"
        assert _entry(bg_db, message_id)["status"] == "error"

    def test_a_requested_cancel_wins(self, bg_db, conversation, monkeypatch):
        monkeypatch.setattr(jobs, "_deliver", lambda row: None)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="t", action_name="a", journal_key="k", arguments={}
        )
        with bg_db.begin() as conn:
            BackgroundJobsRepository(conn).request_cancel(row["id"], "u1")
        done = jobs.complete_from_tool(row["id"], tool=object(), action_name="a", parameters={}, value="ok")
        assert done["status"] == "cancelled"
        assert done["result"]["text"] == "ok"

    def test_finishes_once_and_delivers_once(self, bg_db, conversation, monkeypatch):
        delivered = []
        monkeypatch.setattr(jobs, "_deliver", delivered.append)
        conversation_id, message_id = conversation
        row, _ = jobs.create_job(
            _context(conversation_id, message_id), tool_name="t", action_name="a", journal_key="k", arguments={}
        )
        assert jobs.finalize(row["id"], status="lost") is not None
        assert jobs.finalize(row["id"], status="completed", result={"text": "late"}) is None
        assert _job_row(bg_db, row["id"])["status"] == "lost"
        assert len(delivered) == 1


def test_a_cancel_that_lands_before_the_final_write_wins(bg_db, conversation, monkeypatch):
    """The cancel check is part of the final UPDATE, not a read before it."""
    monkeypatch.setattr(jobs, "_deliver", lambda row: None)
    conversation_id, message_id = conversation
    row, _ = jobs.create_job(
        _context(conversation_id, message_id), tool_name="t", action_name="a", journal_key="k", arguments={}
    )
    real_finish = BackgroundJobsRepository.finish

    def cancel_then_finish(self, job_id, **kwargs):
        with bg_db.begin() as conn:
            BackgroundJobsRepository(conn).request_cancel(job_id, "u1")
        return real_finish(self, job_id, **kwargs)

    monkeypatch.setattr(BackgroundJobsRepository, "finish", cancel_then_finish)
    done = jobs.finalize(row["id"], status="completed", result={"text": "ok"})
    assert done["status"] == "cancelled"
