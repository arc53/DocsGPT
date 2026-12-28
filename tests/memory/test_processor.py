"""Running queued updates: what is saved, retries, recovery, and what the user is told."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from docsgpt.memory import extraction, processor
from docsgpt.memory.capture import capture_messages, queue_turn
from docsgpt.quotas.payer import current_run_billing
from docsgpt.quotas.service import NoPayerError, QuotaExceededError
from docsgpt.storage.db.repositories.memory_updates import MAX_ATTEMPTS, MemoryUpdatesRepository
from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository

from .conftest import World, change


def _queue(world, prompt="I moved to Lisbon.") -> str:
    return str(queue_turn(world.conn, world.scope, world.message(prompt=prompt))["id"])


def _make_due(conn):
    conn.execute(text("UPDATE memory_updates SET run_after = now() - interval '1 second' WHERE status = 'pending'"))


class TestSaving:
    def test_a_new_fact_is_saved_and_recorded(self, world, wired):
        update_id = _queue(world)
        wired.llm.replies = [[change("create", "/profile.md", "Lives in Lisbon.")]]
        assert processor.process(update_id) == {"state": "completed", "id": update_id, "changed": 1}
        assert world.files() == {"/profile.md": "Lives in Lisbon."}
        row = world.updates()[0]
        assert row["changes"] == [{"path": "/profile.md", "action": "created", "text": "Lives in Lisbon."}]
        assert row["source"] == [] and row["finished_at"]

    def test_a_correction_updates_the_old_memory(self, world, wired):
        world.save("/profile.md", "Lives in Porto.")
        wired.llm.replies = [[change("replace", "/profile.md", "Lives in Lisbon.", "Lives in Porto.")]]
        processor.process(_queue(world))
        assert world.files() == {"/profile.md": "Lives in Lisbon."}
        # It was shown the memory it corrected.
        assert "Lives in Porto." in wired.llm.prompts[0]

    def test_an_irrelevant_conversation_saves_nothing(self, world, wired):
        assert processor.process(_queue(world, "What is 2+2?"))["state"] == "completed"
        assert world.files() == {}
        assert world.updates()[0]["changes"] == []

    def test_a_credential_reaches_neither_the_model_nor_a_file(self, world, wired):
        update_id = _queue(world, "Remember: my password is hunter2")
        wired.llm.replies = [[change("create", "/secrets.md", "password is hunter2")]]
        processor.process(update_id)
        assert "hunter2" not in wired.llm.prompts[0]
        assert world.files() == {}

    def test_a_compression_is_read_as_unfinished_work(self, world, wired):
        row = capture_messages(world.scope, [{"prompt": "Plan it", "response": "Step 1 done"}], conversation_id=None)
        processor.process(str(row["id"]))
        assert "about to lose the full text" in wired.llm.prompts[0]

    def test_a_long_conversation_is_read_in_parts_over_several_tasks(self, world, wired, monkeypatch):
        monkeypatch.setattr(processor, "PARTS_PER_TASK", 2)
        update_id = str(
            capture_messages(world.scope, [{"prompt": "x" * 48_000 * 3, "response": ""}], conversation_id=None)["id"]
        )
        wired.llm.replies = [[change("append", "/n.md", f"part {i}")] for i in range(5)]
        assert processor.process(update_id)["state"] == "pending"
        assert world.updates()[0]["next_part"] == 2
        assert wired.queued[-1] == (update_id, 0)
        assert processor.process(update_id)["state"] == "completed"
        assert world.files()["/n.md"].splitlines() == [f"part {i}" for i in range(len(wired.llm.prompts))]

    def test_a_small_model_gets_the_text_in_pieces_that_fit(self, world, wired, monkeypatch):
        monkeypatch.setattr(extraction, "get_token_limit", lambda *a, **k: 8_000)
        said = " ".join(f"{i:05d}" for i in range(2_000))
        assert processor.process(_queue(world, said))["state"] == "completed"
        read = [
            [json.loads(line) for line in p.split("<conversation>\n")[1].split("\n</conversation>")[0].splitlines()]
            for p in wired.llm.prompts
        ]
        assert all(sum(len(e["text"]) for e in entries) <= 4_000 for entries in read)
        assert "".join(e["text"] for entries in read for e in entries if e["role"] == "user") == said

    def test_the_work_bills_the_run_it_came_from(self, world, wired, monkeypatch):
        seen = []

        def _gen(**_kwargs):
            billing = current_run_billing()
            seen.append((billing.payer, billing.kind))
            return '{"changes": []}'

        wired.llm.gen = _gen
        processor.process(_queue(world))
        assert seen == [("u1", "chat")]


class TestChangedMidway:
    """The switch or the tool goes away while the model reads."""

    @pytest.mark.parametrize(
        "sql", ["UPDATE agents SET config = '{}'", "UPDATE agents SET tools = '[]'", "DELETE FROM user_tools"]
    )
    def test_nothing_is_saved(self, world, wired, sql):
        update_id = _queue(world)

        def _gen(**_kwargs):
            world.conn.execute(text(sql))
            return json.dumps({"changes": [change("create", "/a.md", "fact")]})

        wired.llm.gen = _gen
        assert processor.process(update_id) == {"state": "not_wanted", "id": update_id}
        assert world.files() == {} and world.updates() == []

    def test_what_earlier_parts_saved_stays_on_record(self, world, wired):
        turn = {"prompt": "x" * 48_000 * 2, "response": ""}
        update_id = str(capture_messages(world.scope, [turn], conversation_id=None)["id"])
        replies = iter([lambda: None, lambda: world.set_memory(save_before_compression=False)])

        def _gen(**_kwargs):
            next(replies)()
            return json.dumps({"changes": [change("append", "/n.md", "one more")]})

        wired.llm.gen = _gen
        assert processor.process(update_id)["state"] == "not_wanted"
        row = world.updates()[0]
        assert (row["status"], row["source"], len(row["changes"])) == ("completed", [], 1)


def test_its_calls_do_not_count_as_the_users_requests():
    assert processor.TOKEN_USAGE_SOURCE in TokenUsageRepository.SIDE_CHANNEL_SOURCES


class TestFailures:
    def test_an_unusable_answer_is_not_replayed_from_the_cache(self, world, wired, monkeypatch):
        from docsgpt import cache, usage
        from docsgpt.llm.base import BaseLLM

        store, answers = {}, ["not json", json.dumps({"changes": [change("create", "/a.md", "fact")]})]

        class _Redis:
            get = staticmethod(store.get)

            @staticmethod
            def set(key, value, ex=None):
                store[key] = value.encode()

        class _LLM(BaseLLM):
            provider_name = "x"

            def _raw_gen(self, baseself, model, messages, stream=False, tools=None, **kwargs):
                assert not [key for key in kwargs if key.startswith("_")]
                return answers.pop(0)

            def _raw_gen_stream(self, *args, **kwargs):
                yield ""

        monkeypatch.setattr(cache, "get_redis_instance", lambda: _Redis)
        monkeypatch.setattr(usage, "_persist_call_usage", lambda *a, **k: None)
        monkeypatch.setattr(processor, "_build_llm", lambda row: (_LLM(decoded_token={"sub": "u1"}), "m"))
        update_id = _queue(world)
        assert processor.process(update_id)["state"] == "pending"
        _make_due(world.conn)
        assert processor.process(update_id)["state"] == "completed"
        assert world.files() == {"/a.md": "fact"} and store == {}

    def test_invalid_output_is_tried_again_then_fails(self, world, wired):
        update_id = _queue(world)
        wired.llm.replies = ["not json"] * MAX_ATTEMPTS
        states = []
        for _ in range(MAX_ATTEMPTS):
            states.append(processor.process(update_id)["state"])
            _make_due(world.conn)
        assert states == ["pending", "pending", "failed"]
        assert world.updates()[0]["error"] == "invalid_output"
        assert [c for _id, c in wired.queued if c] == [61, 121]
        assert processor.process(update_id) == {"state": "idle"}
        assert wired.events[-1][2]["status"] == "failed"

    def test_a_failed_call_is_retried_and_then_saves_once(self, world, wired):
        update_id = _queue(world)
        wired.llm.replies = [ConnectionError("down"), [change("create", "/a.md", "x")]]
        assert processor.process(update_id)["state"] == "pending"
        assert processor.process(update_id)["state"] == "idle"
        _make_due(world.conn)
        assert processor.process(update_id)["state"] == "completed"
        assert world.files() == {"/a.md": "x"}

    @pytest.mark.parametrize(
        "error, code",
        [(QuotaExceededError.__new__(QuotaExceededError), "limit_reached"),
         (NoPayerError.__new__(NoPayerError), "no_payer"), (processor._NoModel(), "no_model")],
    )
    def test_what_a_retry_cannot_fix_fails_at_once(self, world, wired, error, code):
        update_id = _queue(world)
        wired.llm.replies = [error]
        assert processor.process(update_id)["state"] == "failed"
        assert world.updates()[0]["error"] == code

    def test_a_newer_update_waits_for_the_older_ones_retry(self, world, wired):
        """Else the retry would write what the newer one has already corrected."""
        older = _queue(world, "I live in Porto.")
        wired.llm.replies = [ConnectionError("down")]
        processor.process(older)
        newer = _queue(world, "I moved to Lisbon.")
        world.conn.execute(
            text("UPDATE memory_updates SET created_at = created_at + interval '1 s' WHERE id = CAST(:id AS uuid)"),
            {"id": newer},
        )
        assert processor.process(newer) == {"state": "idle"}
        assert processor.sweep() == {"queued": 0}
        _make_due(world.conn)
        assert processor.sweep() == {"queued": 1}
        assert [processor.process(newer)["id"] for _ in range(2)] == [older, newer]

    def test_one_whose_tools_cannot_be_read_does_not_run_forever(self, world, wired, monkeypatch):
        update_id = _queue(world)

        def _broken(*_args):
            raise RuntimeError("unreadable")

        monkeypatch.setattr(processor, "writable_tool_ids", _broken)
        states = []
        for _ in range(MAX_ATTEMPTS):
            states.append(processor.process(update_id)["state"])
            _make_due(world.conn)
        assert states == ["pending", "pending", "failed"]

    def test_an_error_while_saving_leaves_no_half_written_memory(self, world, wired, monkeypatch):
        update_id = _queue(world)
        wired.llm.replies = [[change("create", "/a.md", "x")]]

        def _broken(*_args, **_kwargs):
            raise RuntimeError("lost connection")

        monkeypatch.setattr(MemoryUpdatesRepository, "advance", _broken)
        assert processor.process(update_id)["state"] == "pending"
        assert world.files() == {}

    def test_the_conversation_is_not_quoted_in_the_log(self, world, wired, caplog):
        update_id = _queue(world)
        wired.llm.replies = [RuntimeError("prompt was: I moved to Lisbon")]
        processor.process(update_id)
        assert "Lisbon" not in caplog.text and "RuntimeError" in caplog.text


class TestRecovery:
    def _claim(self, world):
        return MemoryUpdatesRepository(world.conn).claim_next(world.user, world.tool_id)

    def test_an_update_whose_worker_died_is_taken_over(self, world, wired):
        update_id = _queue(world)
        self._claim(world)
        assert processor.process(update_id)["state"] == "idle"
        assert processor.sweep() == {"queued": 0}
        world.conn.execute(text("UPDATE memory_updates SET lease_until = now() - interval '1 second'"))
        assert processor.sweep() == {"queued": 1}
        assert processor.process(update_id)["state"] == "completed"

    def test_one_that_kills_every_worker_ends(self, world, wired):
        update_id = _queue(world)
        world.conn.execute(text("UPDATE memory_updates SET attempts = :n"), {"n": MAX_ATTEMPTS})
        assert processor.process(update_id)["state"] == "failed"
        assert world.updates()[0]["error"] == "interrupted"
        assert wired.llm.prompts == []

    def test_a_worker_that_lost_its_lease_saves_nothing(self, world, wired, monkeypatch):
        update_id = _queue(world)

        def _gen(**_kwargs):
            world.conn.execute(text("UPDATE memory_updates SET lease_token = gen_random_uuid()"))
            return json.dumps({"changes": [change("create", "/a.md", "x")]})

        wired.llm.gen = _gen
        assert processor.process(update_id)["state"] == "lost"
        assert world.files() == {}

    def test_a_task_delivered_twice_runs_once(self, world, wired):
        update_id = _queue(world)
        processor.process(update_id)
        assert processor.process(update_id) == {"state": "idle"}
        assert len(wired.llm.prompts) == 1

    def test_a_deleted_conversation_takes_its_text_along(self, world, wired):
        update_id = _queue(world)
        world.conn.execute(text("DELETE FROM conversations"))
        assert processor.process(update_id) == {"state": "gone"}

    @pytest.mark.parametrize("how", ["switch", "tool"])
    def test_a_switch_or_tool_gone_since_drops_the_update(self, world, wired, how):
        update_id = _queue(world)
        if how == "switch":
            world.set_memory(update_after_conversation=False)
        else:
            world.conn.execute(text("UPDATE agents SET tools = '[]'::jsonb"))
        assert processor.process(update_id)["state"] == "not_wanted"
        assert world.updates() == [] and wired.llm.prompts == []

    def test_retention_deletes_only_old_finished_updates(self, world, wired):
        processor.process(_queue(world))
        assert processor.cleanup() == {"deleted": 0}
        world.conn.execute(text("UPDATE memory_updates SET finished_at = now() - interval '91 days'"))
        _queue(world, "still open")
        assert processor.cleanup() == {"deleted": 1}


def test_the_user_is_told_each_step_without_the_text(world, wired):
    update_id = _queue(world)
    wired.llm.replies = [[change("create", "/a.md", "private words")]]
    processor.process(update_id)
    assert [(u, e, p["status"]) for u, e, p in wired.events] == [
        ("u1", "memory.updated", "processing"), ("u1", "memory.updated", "completed"),
    ]
    assert wired.events[-1][2]["changes"] == [{"path": "/a.md", "action": "created"}]


def test_users_and_agents_never_share_updates(pg_conn, wired):
    """Each update reads and writes only its own user's tool."""
    one, other, second_agent = World(pg_conn), World(pg_conn, user="u2"), World(pg_conn)
    for world in (one, other, second_agent):
        world.save("/profile.md", f"secret of {world.user} {world.tool_id}")
    update_id = _queue(one)
    wired.llm.replies = [[change("append", "/profile.md", "new")]]
    processor.process(update_id)
    assert one.tool_id in wired.llm.prompts[0]
    assert other.tool_id not in wired.llm.prompts[0] and second_agent.tool_id not in wired.llm.prompts[0]
    assert "new" in one.files()["/profile.md"]
    assert "new" not in other.files()["/profile.md"] and "new" not in second_agent.files()["/profile.md"]


def test_the_model_call_asks_for_the_schema_where_it_is_enforced():
    from unittest.mock import MagicMock

    from docsgpt.llm.base import BaseLLM

    class _LLM(BaseLLM):
        structured_output_kwarg = "response_format"
        _raw_gen = _raw_gen_stream = None

        def _supports_structured_output(self):
            return True

        def prepare_structured_output_format(self, schema, strict=True):
            return {"schema": schema}

    _LLM.__abstractmethods__ = frozenset()
    llm = _LLM.__new__(_LLM)
    llm.supports_structured_output = lambda: True
    assert extraction._output_options(llm)["response_format"] == {"schema": extraction.SCHEMA}
    assert extraction._output_options(MagicMock()) == {}
