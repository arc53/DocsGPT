"""Tests for ``docsgpt/storage/db/request_memo.py`` and the repositories that use it."""

from __future__ import annotations

import ast
import contextvars
import inspect
import re
import textwrap
import threading
import uuid

import pytest
from sqlalchemy import event

from docsgpt.storage.db import request_memo
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.prompts import PromptsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.users import UsersRepository


@pytest.fixture()
def memo():
    token = request_memo.start()
    yield
    request_memo.end(token)


class _Loader:
    def __init__(self, row):
        self.row, self.calls = row, 0

    def __call__(self):
        self.calls += 1
        return self.row


@pytest.mark.unit
class TestMemo:
    def test_reads_every_time_outside_a_request(self):
        load = _Loader({"id": 1})
        for _ in range(2):
            request_memo.memoized("agents", "k", load)
        assert load.calls == 2

    def test_reads_once_inside_one_and_hands_out_copies(self, memo):
        load = _Loader({"tools": ["a"]})
        request_memo.memoized("agents", "k", load)["tools"].append("changed")
        second = request_memo.memoized("agents", "k", load)
        second["tools"].append("changed too")
        assert "changed too" not in request_memo.memoized("agents", "k", load)["tools"]
        assert "changed" not in second["tools"]
        assert load.calls == 1

    def test_reads_every_time_once_stopped(self, memo):
        load = _Loader({"id": 1})
        request_memo.memoized("agents", "k", load)
        request_memo.stop()
        for _ in range(2):
            request_memo.memoized("agents", "k", load)
        assert load.calls == 3

    @pytest.mark.parametrize("step", ["check_pause", "execute"])
    def test_a_tool_call_is_checked_against_the_database(self, memo, step):
        """A grant withdrawn while a paused turn resumes must be seen before its tool runs."""
        from types import SimpleNamespace

        from docsgpt.agents.tool_executor import ToolExecutor

        load = _Loader({"id": 1})
        request_memo.memoized("agents", "k", load)
        call = SimpleNamespace(id="c1", name="missing", arguments={})
        ran = getattr(ToolExecutor(), step)({}, call, "OpenAILLM")
        if step == "execute":
            next(ran)
        request_memo.memoized("agents", "k", load)
        assert load.calls == 2

    def test_a_missing_row_is_read_again(self, memo):
        load = _Loader(None)
        for _ in range(2):
            assert request_memo.memoized("agents", "k", load) is None
        assert load.calls == 2

    def test_also_names_the_row_by_other_keys(self, memo):
        request_memo.memoized("agents", "key:x", _Loader({"id": 7}), also=lambda row: [f"id:{row['id']}"])
        by_id = _Loader(None)
        assert request_memo.memoized("agents", "id:7", by_id) == {"id": 7}
        assert by_id.calls == 0

    def test_a_row_is_read_again_once_it_is_old(self, memo, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(request_memo.time, "monotonic", lambda: now[0])
        load = _Loader({"id": 1})
        request_memo.memoized("agents", "k", load)
        now[0] += request_memo.MAX_AGE_S
        request_memo.memoized("agents", "k", load)
        assert load.calls == 1
        now[0] += 0.1
        request_memo.memoized("agents", "k", load)
        assert load.calls == 2

    def test_a_written_table_is_not_memoized_again(self, memo):
        """A read between the write and its commit, on another connection, sees the old row."""
        agents, prompts = _Loader({"id": 1}), _Loader({"id": 2})
        for _ in range(2):
            request_memo.memoized("agents", "k", agents)
            request_memo.memoized("prompts", "k", prompts)
        request_memo.forget("agents")
        for _ in range(2):
            request_memo.memoized("agents", "k", agents)
            request_memo.memoized("prompts", "k", prompts)
        assert (agents.calls, prompts.calls) == (3, 1)

    def test_a_write_during_a_read_wins(self, memo):
        def load():
            request_memo.forget("agents")
            return {"name": "old"}

        request_memo.memoized("agents", "k", load)
        assert request_memo.memoized("agents", "k", _Loader({"name": "new"})) == {"name": "new"}

    def test_requests_do_not_share_rows(self):
        def request():
            token = request_memo.start()
            load = _Loader({"id": 1})
            request_memo.memoized("agents", "k", load)
            request_memo.end(token)
            return load.calls

        assert [contextvars.copy_context().run(request) for _ in range(2)] == [1, 1]

    def test_carry_takes_the_memo_into_a_stream_read_later_on_another_thread(self):
        load = _Loader({"id": 1})

        def body():
            yield request_memo.memoized("agents", "k", load)
            yield request_memo.memoized("agents", "k", load)

        token = request_memo.start()
        request_memo.memoized("agents", "k", load)
        stream = request_memo.carry(body())
        request_memo.end(token)

        rows = []
        thread = threading.Thread(target=lambda: rows.extend(stream))
        thread.start()
        thread.join(5)
        assert rows == [{"id": 1}, {"id": 1}]
        assert load.calls == 1

    def test_carry_closes_the_stream_with_it(self, memo):
        closed = []

        def body():
            try:
                yield 1
            finally:
                closed.append(True)

        stream = request_memo.carry(body())
        next(stream)
        stream.close()
        assert closed == [True]

    def test_carry_without_a_memo_is_the_stream_itself(self):
        stream = iter([1])
        assert request_memo.carry(stream) is stream


_WRITE_SQL = (
    r"\b(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+{table}\b"
    r"|\b(pg_insert|insert|update|delete)\({table}_table|\b{table}_table\.(update|insert|delete)\("
)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("table", "repository"),
    [
        ("agents", AgentsRepository),
        ("prompts", PromptsRepository),
        ("sources", SourcesRepository),
        ("users", UsersRepository),
    ],
)
def test_every_write_to_a_memoized_table_is_marked(table, repository):
    """An unmarked write would leave a request reading the row as it was before it."""
    writes = []
    for name, method in vars(repository).items():
        if not inspect.isfunction(method):
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
        body = tree.body[0].body
        if ast.get_docstring(tree.body[0]):
            body = body[1:]
        code = "\n".join(ast.unparse(node) for node in body).replace("\\n", " ")
        for alias in re.findall(rf"^\s*(\w+) = {table}_table$", code, re.M):
            code = re.sub(rf"\b{alias}\b", f"{table}_table", code)
        if re.search(_WRITE_SQL.format(table=table), code):
            writes.append(name)
            assert getattr(method, "__memo_writes__", None) == table, f"{name} needs @request_memo.writes"
    assert writes, "the pattern no longer finds this repository's writes"
    marked = {name for name, method in vars(repository).items() if hasattr(method, "__memo_writes__")}
    delegating = {"update_by_legacy_id"}  # writes through another marked method
    assert marked - delegating <= set(writes), "the pattern misses a marked write"


@pytest.fixture()
def statements(pg_conn):
    """The statements the test's connection ran."""
    seen = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(pg_conn, "before_cursor_execute", record)
    yield seen
    event.remove(pg_conn, "before_cursor_execute", record)


class TestRepositories:
    def test_an_agent_is_read_once_by_key_and_id(self, pg_conn, statements):
        repo = AgentsRepository(pg_conn)
        key = str(uuid.uuid4())
        agent_id = str(repo.create("owner", "Bot", "published", key=key)["id"])
        token = request_memo.start()
        try:
            statements.clear()
            first = repo.find_by_key(key)
            assert repo.find_by_key(key) == first
            assert repo.get_by_id(agent_id) == first
            assert len(statements) == 1

            repo.update(agent_id, "owner", {"name": "Renamed"})
            assert repo.find_by_key(key)["name"] == "Renamed"
        finally:
            request_memo.end(token)

    def test_a_prompt_locked_for_update_is_read_from_the_table(self, pg_conn, statements):
        repo = PromptsRepository(pg_conn)
        prompt_id = str(repo.create("owner", "P", "text")["id"])
        token = request_memo.start()
        try:
            statements.clear()
            row = repo.get(prompt_id, "owner")
            assert repo.get_for_rendering(prompt_id) == row
            assert repo.get(prompt_id, "someone else") is None
            assert len(statements) == 2
            repo.get(prompt_id, "owner", for_update=True)
            assert "FOR UPDATE" in statements[-1]
        finally:
            request_memo.end(token)
