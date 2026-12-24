"""An AI Agent step gets the Wiki tool of its own wiki source, as an agent does.

Who started the run decides what the step may do: a chat has the rights of
the person chatting, an unattended run its agent owner's, and an outside
caller (an API key, a widget, a webhook, a public link) only reads until the
wiki's owner allows outside edits. The rest of a run that waited for a
person's answer keeps the rights it started with.

Everything but the model and the vector search is real: the chat processor,
the unattended runner, the resume of a waiting run, the engine, the step's
agent and the Wiki tool.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

import docsgpt.api.user.tools.mcp  # noqa: F401  (loads the tool modules in the app's order)
from docsgpt.agents.headless_runner import run_agent_headless
from docsgpt.llm.openai import OpenAILLM
from docsgpt.person_requests.resume import resume_run
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.folders import FolderItemsRepository, FoldersRepository
from docsgpt.storage.db.repositories.person_requests import PersonRequestsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.users import UsersRepository
from docsgpt.storage.db.repositories.wiki_pages import WikiPagesRepository
from docsgpt.storage.db.repositories.workflow_edges import WorkflowEdgesRepository
from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from docsgpt.storage.db.session import db_readonly, db_session

# A run opens its own transactions, from several modules and, in a loop, several threads.
pytestmark = [pytest.mark.integration, pytest.mark.fresh_db]

OWNER = "alice"
KEY = "agent-key"
PAGE = "/index.md"
READ = {"wiki_view"}
EDIT = READ | {"wiki_create", "wiki_str_replace", "wiki_insert", "wiki_delete", "wiki_rename"}

ASK = {"id": "ask", "type": "ask_person", "title": "Ask", "data": {
    "message": "Go on?", "answers": [{"label": "Yes", "sourceHandle": "yes"}], "wait": "1d",
}}


def _calls(name: str, **arguments: Any) -> list:
    """The model's reply that calls one tool."""
    function = SimpleNamespace(name=name, arguments=json.dumps(arguments))
    call = SimpleNamespace(index=0, id=f"call_{uuid.uuid4().hex[:8]}", function=function)
    return [SimpleNamespace(finish_reason="tool_calls", delta=SimpleNamespace(content=None, tool_calls=[call]))]


def _asked_a_tool(messages: List[dict]) -> bool:
    return any(message["role"] == "tool" for message in messages)


def _writes_a_page(messages: List[dict], _tools: List[str]) -> list:
    """Writes the page, whether or not the tool was offered, then answers."""
    if _asked_a_tool(messages):
        return ["done"]
    return _calls("wiki_create", path=PAGE, content="hello")


class _Model:
    """The steps' model: replies with ``script(messages, tool names)`` and keeps the tools each call offered."""

    def __init__(self) -> None:
        self.script: Callable[[List[dict], List[str]], list] = _writes_a_page
        self.offered: List[set] = []

    def reply(self, messages: List[dict], tools: Optional[List[dict]]) -> list:
        names = [tool["function"]["name"] for tool in tools or []]
        self.offered.append(set(names))
        return self.script(messages, names)

    @property
    def wiki_tools(self) -> set:
        """Every Wiki action offered since the last ``clear``."""
        return {name for names in self.offered for name in names if name.startswith("wiki_")}


@pytest.fixture
def model(monkeypatch) -> _Model:
    """Every model call of the run goes to one script; the provider's own message and tool shaping stays."""
    fake = _Model()

    class _LLM(OpenAILLM):
        def _raw_gen_stream(self, baseself, model, messages, stream=True, tools=None, **_kwargs):
            yield from fake.reply(messages, tools)

        def _raw_gen(self, baseself, model, messages, stream=False, tools=None, **_kwargs):
            chunks = fake.reply(messages, tools)
            if isinstance(chunks[0], str):
                return "".join(chunks)
            return SimpleNamespace(finish_reason="tool_calls", message=chunks[0].delta)

        def _uses_responses_api(self) -> bool:
            return False

    monkeypatch.setattr(
        "docsgpt.llm.llm_creator.LLMCreator.create_llm",
        lambda *_args, **kwargs: _LLM("k", None, decoded_token=kwargs.get("decoded_token"), model_id="m"),
    )
    for module in ("docsgpt.core.model_utils", "docsgpt.api.answer.services.stream_processor"):
        monkeypatch.setattr(f"{module}.get_default_model_id", lambda *_a, **_kw: "m")
        monkeypatch.setattr(f"{module}.get_provider_from_model_id", lambda *_a, **_kw: "openai")
        monkeypatch.setattr(f"{module}.get_api_key_for_provider", lambda *_a, **_kw: "k")
    monkeypatch.setattr("docsgpt.api.answer.services.stream_processor.model_is_usable", lambda *_a, **_kw: True)
    monkeypatch.setattr("docsgpt.core.model_utils.resolve_dispatch_provider", lambda *_a, **_kw: "openai")
    monkeypatch.setattr(
        "docsgpt.retriever.retriever_creator.RetrieverCreator.create_retriever",
        lambda *_a, **_kw: SimpleNamespace(search=lambda _query: [], search_outcome=None),
    )
    for send in ("delay", "apply_async"):
        monkeypatch.setattr(f"docsgpt.api.user.tasks.reembed_wiki_page.{send}", lambda *_a, **_kw: None)
    return fake


def _step(step_id: str = "step", **data: Any) -> Dict[str, Any]:
    config = {"agent_type": "classic", "prompt_template": "Update the wiki.", "tools": [], "stream_to_user": True}
    return {"id": step_id, "type": "agent", "title": "Update wiki", "data": {**config, **data}}


def _wiki(conn, owner: str = OWNER) -> str:
    return str(SourcesRepository(conn).create("Wiki", user_id=owner, config={"kind": "wiki"})["id"])


def _share(conn, kind: str, resource_id: str, **levels: str) -> None:
    """Share one of the owner's items with a team, each member at their own level."""
    team = str(TeamsRepository(conn).create("Acme", f"t-{uuid.uuid4().hex[:8]}", OWNER)["id"])
    for member, level in levels.items():
        TeamMembersRepository(conn).add_member(team, member)
        TeamResourceGrantsRepository(conn).grant(
            team, kind, resource_id, OWNER, OWNER, access_level=level, target_user_id=member,
        )


def _workflow_agent(conn, *steps: Dict[str, Any], body: Optional[list] = None, key: str = KEY) -> str:
    """A published agent of the owner whose saved workflow runs ``steps`` in order; ``body`` nodes have no edges."""
    workflow_id = str(WorkflowsRepository(conn).create(OWNER, "Upkeep")["id"])
    chain = [{"id": "start", "type": "start", "title": "Start"}, *steps, {"id": "end", "type": "end", "title": "End"}]
    row_ids = {
        node["id"]: str(WorkflowNodesRepository(conn).create(
            workflow_id, 1, node["id"], node["type"], title=node["title"], config=node.get("data") or {},
        )["id"])
        for node in [*chain, *(body or [])]
    }
    for number, (source, target) in enumerate(zip(chain, chain[1:])):
        WorkflowEdgesRepository(conn).create(
            workflow_id, 1, f"e{number}", row_ids[source["id"]], row_ids[target["id"]],
            source_handle="yes" if source is ASK else None,
        )
    return str(AgentsRepository(conn).create(
        OWNER, "Keeper", "published", key=key, agent_type="workflow", workflow_id=workflow_id, default_model_id="m",
        shared=True, shared_token=f"t-{uuid.uuid4().hex}",
    )["id"])


def _chat(agent_id: Optional[str], person: Optional[str], **request: Any) -> list:
    """A chat turn, set up from its request; the run's events."""
    from docsgpt.api.answer.services.stream_processor import StreamProcessor

    data = {"question": "go", **({"agent_id": agent_id} if agent_id else {}), **request}
    agent = StreamProcessor(data, {"sub": person} if person else None).build_agent("go")
    return list(agent.gen("go"))


def _unattended(agent_id: str, endpoint: str, person: Optional[str] = None, **caller: bool) -> dict:
    """A run with no live client; ``person`` set the schedule, or is whose chat a follow-up turn carries on."""
    with db_readonly() as conn:
        row = AgentsRepository(conn).get_by_id(agent_id)
    return run_agent_headless(row, "go", endpoint=endpoint, trace_user_id=person, payer=person or OWNER, **caller)


def _page(source_id: str, path: str = PAGE) -> Optional[dict]:
    with db_readonly() as conn:
        return WikiPagesRepository(conn).get_by_path(source_id, path)


@pytest.fixture
def wiki(pg_engine) -> str:
    """The owner's wiki: Ed edits it, Vera reads it, Pat edits it and knows the agent only by its public link."""
    with db_session() as conn:
        source_id = _wiki(conn)
        _share(conn, "source", source_id, ed="editor", vera="viewer", pat="editor")
    return source_id


NOTHING, READS, EDITS = "nothing", "reads", "edits"
AS_OWNER, AS_EDITOR = f"{EDITS} as {OWNER}", f"{EDITS} as ed"

#: How a run starts, what its step may do with the wiki while outside edits are off, and once they are on.
STARTS: Dict[str, tuple] = {
    "chat of the owner": (lambda agent: _chat(agent, OWNER), AS_OWNER, AS_OWNER),
    "chat of an editor": (lambda agent: _chat(agent, "ed"), AS_EDITOR, AS_EDITOR),
    "chat of a viewer": (lambda agent: _chat(agent, "vera"), NOTHING, NOTHING),
    "API key or widget": (lambda _agent: _chat(None, None, api_key=KEY), READS, EDITS),
    "public link, may edit": (lambda agent: _chat(agent, "pat"), READS, EDITS),
    "public link, may not": (lambda agent: _chat(agent, "zoe"), NOTHING, NOTHING),
    "webhook": (lambda agent: _unattended(agent, "webhook"), READS, EDITS),
    "schedule of the owner": (lambda agent: _unattended(agent, "schedule", OWNER), AS_OWNER, AS_OWNER),
    "schedule a viewer set": (lambda agent: _unattended(agent, "schedule", "vera"), AS_OWNER, AS_OWNER),
    "schedule set by API": (lambda agent: _unattended(agent, "schedule", OWNER, external_caller=True), READS, EDITS),
    "schedule set by link": (
        lambda agent: _unattended(agent, "schedule", "pat", public_link_caller=True), READS, EDITS,
    ),
}

#: The turn that follows a background job.
FOLLOW_UPS: Dict[str, tuple] = {
    "follow-up of the owner": (lambda agent: _unattended(agent, "continuation", OWNER), AS_OWNER, AS_OWNER),
    "follow-up of an editor": (lambda agent: _unattended(agent, "continuation", "ed"), AS_EDITOR, AS_EDITOR),
    "follow-up of a viewer": (lambda agent: _unattended(agent, "continuation", "vera"), NOTHING, NOTHING),
}


def _rights(model: _Model, wiki: str, run: Callable[[], Any]) -> str:
    """What the step of ``run`` could do, from the tools it was offered and the page its model tried to write."""
    with db_session() as conn:
        WikiPagesRepository(conn).delete_by_path(wiki, PAGE)
    model.offered.clear()
    run()
    assert model.offered, "the step's model was never called"
    page = _page(wiki)
    if page is None:
        return {frozenset(): NOTHING, frozenset(READ): READS}.get(frozenset(model.wiki_tools), "offered, not written")
    if model.wiki_tools != EDIT:
        return "written, not offered"
    return f"{EDITS} as {page['updated_by']}" if page["updated_by"] else EDITS


@pytest.mark.parametrize("outside_edits", [False, True])
class TestWhoStartedTheRun:
    @pytest.fixture
    def agent(self, wiki, outside_edits) -> Callable[..., str]:
        """Builds the owner's agent, whose last step has the wiki and which Ed and Vera use through their team."""
        with db_session() as conn:
            SourcesRepository(conn).set_wiki_outside_edits(wiki, OWNER, outside_edits)

        def build(*before: Dict[str, Any]) -> str:
            with db_session() as conn:
                agent_id = _workflow_agent(conn, *before, _step(sources=[wiki]))
                _share(conn, "agent", agent_id, ed="viewer", vera="viewer")
                for visitor in ("pat", "zoe"):
                    # Opening the link is what makes someone its user.
                    UsersRepository(conn).upsert(visitor)
                    UsersRepository(conn).add_shared(visitor, agent_id)
            return agent_id

        return build

    def test_decides_what_a_step_may_do(self, wiki, model, agent, outside_edits):
        starts, agent_id = {**STARTS, **FOLLOW_UPS}, agent()

        got = {name: _rights(model, wiki, lambda: run(agent_id)) for name, (run, _off, _on) in starts.items()}

        assert got == {name: on if outside_edits else off for name, (_run, off, on) in starts.items()}

    def test_still_decides_it_once_the_run_waited_for_an_answer(self, wiki, model, agent, outside_edits):
        agent_id = agent(ASK)

        def answered(run: Callable[[str], Any]) -> None:
            run(agent_id)
            assert not model.offered, "the step ran before the answer"
            with db_session() as conn:
                run_id, request_id, asked = conn.execute(text(
                    "SELECT workflow_run_id::text, id::text, asked_user_ids[1] "
                    "FROM person_requests WHERE status = 'open'"
                )).one()
                assert PersonRequestsRepository(conn).claim_answer(request_id, asked, answer="yes").won
            assert resume_run(run_id, request_id)["resumed"]

        got = {name: _rights(model, wiki, lambda: answered(run)) for name, (run, _off, _on) in STARTS.items()}

        assert got == {name: on if outside_edits else off for name, (_run, off, on) in STARTS.items()}


def _run_steps(*steps: Dict[str, Any], body: Optional[list] = None) -> dict:
    """The owner's scheduled run of ``steps``; the saved run."""
    with db_session() as conn:
        agent_id = _workflow_agent(conn, *steps, body=body)
    outcome = _unattended(agent_id, "schedule", OWNER)
    assert outcome["error"] is None
    with db_readonly() as conn:
        steps_saved, = conn.execute(text("SELECT steps FROM workflow_runs")).one()
    return {**outcome, "steps": {saved["node_id"]: saved for saved in steps_saved}}


class TestAStepWithAWiki:
    def _research(self, messages: List[dict], tools: List[str]) -> list:
        """A research agent's own questions first (nothing to clarify, a one-step plan), then the page."""
        system = str(messages[0]["content"]).lower()
        if "clarif" in system:
            return ['{"needs_clarification": false}']
        if "complexity" in system:
            return ['{"complexity": "simple", "steps": [{"query": "wiki", "rationale": "r"}]}']
        return _writes_a_page(messages, tools) if tools else ["report"]

    @pytest.mark.parametrize("agent_type", ["classic", "agentic", "research"])
    def test_every_agent_type_edits_it_and_logs_the_call(self, wiki, model, agent_type):
        if agent_type == "research":
            model.script = self._research

        ran = _run_steps(_step(agent_type=agent_type, sources=[wiki]))

        assert _page(wiki)["content"] == "hello"
        logged = {"tool_name": "wiki", "action_name": "wiki_create", "status": "completed"}
        assert ran["steps"]["step"]["tool_calls"] == [logged]

    def test_its_edit_names_the_message_the_run_answers_in(self, wiki, model):
        with db_session() as conn:
            agent_id = _workflow_agent(conn, _step(sources=[wiki]))
        message_id = str(uuid.uuid4())

        _unattended(agent_id, "continuation", OWNER, message_id=message_id)

        with db_readonly() as conn:
            saved = conn.execute(text("SELECT message_id FROM wiki_page_revisions")).scalar_one()
        assert str(saved) == message_id

    def test_a_wiki_in_a_knowledge_folder_counts(self, wiki, model):
        with db_session() as conn:
            folder = str(FoldersRepository(conn).create(OWNER, "Handbook", resource_type="source")["id"])
            FolderItemsRepository(conn).file(OWNER, "source", wiki, folder)

        _run_steps(_step(folders=[folder]))

        assert model.wiki_tools == EDIT
        assert _page(wiki)["content"] == "hello"

    def test_a_step_with_a_json_schema_edits_it_and_still_answers_in_json(self, wiki, model):
        model.script = lambda messages, tools: (
            ['{"pages": 1}'] if _asked_a_tool(messages) else _writes_a_page(messages, tools)
        )
        schema = {"type": "object", "properties": {"pages": {"type": "integer"}}}

        ran = _run_steps(_step(sources=[wiki], json_schema=schema))

        assert _page(wiki)["content"] == "hello"
        assert ran["steps"]["step"]["state_delta"]["node_step_output"] == {"pages": 1}

    def test_a_loops_items_side_by_side_do_not_overwrite_each_other(self, wiki, model):
        with db_session() as conn:
            WikiPagesRepository(conn).upsert(wiki, PAGE, "log", expected_version=0)
        together = threading.Barrier(3, timeout=20)

        def script(messages: List[dict], _tools: List[str]) -> list:
            results = [str(message["content"]) for message in messages if message["role"] == "tool"]
            if len(results) == 1:
                together.wait()  # Every item has read the same version.
            if results and results[-1].startswith("Text inserted"):
                return ["done"]
            if not results or "changed since it was read" in results[-1]:
                return _calls("wiki_view", path=PAGE)
            item = re.search(r"Item (\d)", str(messages)).group(1)
            return _calls("wiki_insert", path=PAGE, insert_line=1, insert_text=f"item {item}")

        model.script = script
        items = {"id": "set", "type": "state", "title": "Set", "data": {
            "operations": [{"expression": "[1, 2, 3]", "target_variable": "items"}],
        }}
        loop = {"id": "loop", "type": "loop", "title": "Loop", "data": {"items": "items", "concurrency": 3}}

        _run_steps(items, loop, body=[_step(sources=[wiki], prompt_template="Item {{ item }}", parent_id="loop")])

        assert sorted(_page(wiki)["content"].splitlines()) == ["item 1", "item 2", "item 3", "log"]


class TestAStepWithoutOne:
    #: What any step of a scheduled run is offered.
    USUAL = [{"report_cannot_complete"}]

    @pytest.fixture(autouse=True)
    def answers(self, model):
        model.script = lambda _messages, _tools: ["done"]

    def test_another_source_adds_no_tool(self, wiki, model):
        with db_session() as conn:
            docs = str(SourcesRepository(conn).create("Docs", user_id=OWNER)["id"])

        _run_steps(_step(sources=[docs]))

        assert model.offered == self.USUAL

    def test_no_sources_opens_no_connection_to_look(self, wiki, model, monkeypatch):
        with db_session() as conn:
            agent_id = _workflow_agent(conn, _step())
        opened = MagicMock(wraps=db_readonly)
        monkeypatch.setattr("docsgpt.storage.db.session.db_readonly", opened)

        _unattended(agent_id, "schedule", OWNER)

        assert model.offered == self.USUAL
        opened.assert_not_called()

    def test_a_failed_lookup_leaves_the_step_without_the_tool(self, wiki, model, monkeypatch):
        monkeypatch.setattr(
            "docsgpt.api.answer.services.stream_processor.wiki_tool_config",
            MagicMock(side_effect=RuntimeError("down")),
        )

        ran = _run_steps(_step(sources=[wiki]))

        assert model.offered == self.USUAL
        assert ran["answer"] == "done"
