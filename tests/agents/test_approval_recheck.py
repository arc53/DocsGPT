"""Approving a paused call reads the tool's switch and the action's permission again.

The approved call runs from the tools saved at the pause, which can be up to
30 minutes old. A tool switched off, removed, or an action set to Off since
then does not run: the call gets a sentence the model can read, and the
decision is recorded as an approval of a call that did not run.
"""

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.user_tool_preferences import UserToolPreferencesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.workspaces.principal import principal_id

AGENT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


def _actions(permission="ask"):
    return [
        {"name": "create_issue", "active": permission != "off", "require_approval": permission == "ask"},
        {"name": "list_issues", "active": True, "require_approval": False},
    ]


def _pending(tool_key, call_id="c1"):
    return {
        "call_id": call_id,
        "name": "create_issue_0",
        "llm_name": "create_issue",
        "tool_name": "github",
        "tool_id": tool_key,
        "action_name": "create_issue",
        "arguments": {"title": "Bug"},
        "pause_type": "awaiting_approval",
    }


def _executor(*, user="alice", agent_id=None):
    return SimpleNamespace(user=user, agent_id=agent_id, allowed_tool_ids=None)


@pytest.fixture()
def db(pg_conn):
    with patch("docsgpt.agents.approval_recheck.db_readonly", lambda: nullcontext(pg_conn)):
        yield pg_conn


def _tool(conn, user="alice", *, status=True, permission="ask"):
    row = UserToolsRepository(conn).create(user, "github", actions=_actions(permission), status=status)
    return {**row, "id": str(row["id"])}


def _agent_row(conn, owner, tool_ids):
    row = AgentsRepository(conn).create(owner, "A", "published", tools=[str(t) for t in tool_ids])
    return str(row["id"])


def _share(conn, tool_id, member, owner="owner"):
    team = TeamsRepository(conn).create("Acme", f"t-{uuid.uuid4().hex[:8]}", owner)
    TeamMembersRepository(conn).add_member(str(team["id"]), member)
    TeamResourceGrantsRepository(conn).grant(str(team["id"]), "tool", str(tool_id), owner, owner)
    return str(team["id"])


@pytest.mark.unit
class TestApprovedCallRefusal:
    def test_an_unchanged_tool_runs(self, db):
        from docsgpt.agents.approval_recheck import approved_call_refusal

        tool = _tool(db)
        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) is None

    def test_a_tool_switched_off_in_an_agentless_chat_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import TOOL_SWITCHED_OFF, approved_call_refusal

        tool = _tool(db)
        UserToolsRepository(db).update(tool["id"], "alice", {"status": False})

        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) == TOOL_SWITCHED_OFF

    def test_a_shared_tool_switched_out_of_my_chats_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import TOOL_SWITCHED_OFF, approved_call_refusal

        tool = _tool(db, user="owner")
        _share(db, tool["id"], "alice")
        prefs = UserToolPreferencesRepository(db)
        prefs.set_in_chat("alice", tool["id"], True)
        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) is None

        prefs.set_in_chat("alice", tool["id"], False)
        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) == TOOL_SWITCHED_OFF

    def test_an_agents_tool_runs_whatever_its_in_chat_switch(self, db):
        # ``status`` is the tool's "In my chats" switch; an agent runs the tools it lists.
        from docsgpt.agents.approval_recheck import approved_call_refusal

        tool = _tool(db, status=False)
        agent_id = _agent_row(db, "alice", [tool["id"]])
        assert approved_call_refusal(_executor(agent_id=agent_id), {tool["id"]: tool}, _pending(tool["id"])) is None

    @pytest.mark.parametrize("with_agent", [False, True])
    def test_an_action_set_to_off_does_not_run(self, db, with_agent):
        from docsgpt.agents.approval_recheck import ACTION_SWITCHED_OFF, approved_call_refusal

        tool = _tool(db)
        agent_id = _agent_row(db, "alice", [tool["id"]]) if with_agent else None
        UserToolsRepository(db).update(tool["id"], "alice", {"actions": _actions("off")})

        assert (
            approved_call_refusal(_executor(agent_id=agent_id), {"0": tool}, _pending("0")) == ACTION_SWITCHED_OFF
        )

    def test_an_action_set_to_always_allow_still_runs(self, db):
        from docsgpt.agents.approval_recheck import approved_call_refusal

        tool = _tool(db)
        UserToolsRepository(db).update(tool["id"], "alice", {"actions": _actions("always")})

        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) is None

    def test_a_removed_tool_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import TOOL_REMOVED, approved_call_refusal

        tool = _tool(db)
        UserToolsRepository(db).delete(tool["id"], "alice")

        assert approved_call_refusal(_executor(agent_id=AGENT), {"0": tool}, _pending("0")) == TOOL_REMOVED

    def test_a_tool_taken_off_the_agent_does_not_run(self, db):
        # A team agent's editor removes the tool while a scheduled run's call waits.
        from docsgpt.agents.approval_recheck import TOOL_NOT_ON_AGENT, approved_call_refusal

        team = TeamsRepository(db).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", "alice")
        principal = principal_id(str(team["id"]))
        tool = _tool(db, user=principal)
        agent_id = _agent_row(db, principal, [tool["id"]])
        executor = _executor(user=principal, agent_id=agent_id)
        assert approved_call_refusal(executor, {tool["id"]: tool}, _pending(tool["id"])) is None

        AgentsRepository(db).update_by_id(agent_id, {"tools": []})
        assert approved_call_refusal(executor, {tool["id"]: tool}, _pending(tool["id"])) == TOOL_NOT_ON_AGENT

    def test_an_agent_listing_the_tool_by_its_legacy_mongo_id_runs_it(self, db):
        # A Mongo-migrated agent keeps the 24-hex id in ``tools`` until someone re-saves it;
        # the run resolves the tool through that id and keys it by the row's UUID.
        from docsgpt.agents.approval_recheck import approved_call_refusal
        from docsgpt.api.user.resource_access import resolve_holder_tools

        legacy = "64f0c0ffee0ddba11ad5eed1"
        row = UserToolsRepository(db).create(
            "alice", "github", actions=_actions(), status=True, legacy_mongo_id=legacy
        )
        agent = AgentsRepository(db).create("alice", "A", "published", tools=[legacy])
        tools = resolve_holder_tools(
            db, "agent", {**agent, "user_id": "alice"}, [legacy], tools_repo=UserToolsRepository(db)
        )
        tool_id = str(row["id"])
        assert list(tools) == [tool_id]

        executor = _executor(agent_id=str(agent["id"]))
        assert approved_call_refusal(executor, tools, _pending(tool_id)) is None

    def test_a_legacy_id_taken_off_the_agent_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import TOOL_NOT_ON_AGENT, approved_call_refusal

        legacy = "64f0c0ffee0ddba11ad5eed2"
        row = UserToolsRepository(db).create(
            "alice", "github", actions=_actions(), status=True, legacy_mongo_id=legacy
        )
        other = UserToolsRepository(db).create(
            "alice", "github", actions=_actions(), status=True, legacy_mongo_id="64f0c0ffee0ddba11ad5eed3"
        )
        agent = AgentsRepository(db).create("alice", "A", "published", tools=[other["legacy_mongo_id"]])
        tool = {**row, "id": str(row["id"])}
        executor = _executor(agent_id=str(agent["id"]))
        assert approved_call_refusal(executor, {tool["id"]: tool}, _pending(tool["id"])) == TOOL_NOT_ON_AGENT

    def test_a_deleted_agent_runs_nothing(self, db):
        from docsgpt.agents.approval_recheck import TOOL_NOT_ON_AGENT, approved_call_refusal

        tool = _tool(db)
        assert (
            approved_call_refusal(_executor(agent_id=AGENT), {tool["id"]: tool}, _pending(tool["id"]))
            == TOOL_NOT_ON_AGENT
        )

    def test_an_agents_shared_tool_no_longer_shared_with_its_owner_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import TOOL_NO_ACCESS, approved_call_refusal

        tool = _tool(db, user="owner")
        team_id = _share(db, tool["id"], "alice")
        agent_id = _agent_row(db, "alice", [tool["id"]])
        executor = _executor(agent_id=agent_id)
        assert approved_call_refusal(executor, {tool["id"]: tool}, _pending(tool["id"])) is None

        TeamResourceGrantsRepository(db).revoke(team_id, "tool", tool["id"])
        assert approved_call_refusal(executor, {tool["id"]: tool}, _pending(tool["id"])) == TOOL_NO_ACCESS

    def test_a_shared_tool_whose_share_was_revoked_does_not_run_in_my_chat(self, db):
        # Bob shares a tool with Alice, a call waits in her chat, Bob revokes the share.
        from docsgpt.agents.approval_recheck import TOOL_NO_ACCESS, approved_call_refusal

        tool = _tool(db, user="owner")
        team_id = _share(db, tool["id"], "alice")
        UserToolPreferencesRepository(db).set_in_chat("alice", tool["id"], True)
        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) is None

        TeamResourceGrantsRepository(db).revoke(team_id, "tool", tool["id"])
        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) == TOOL_NO_ACCESS

    def test_a_removed_action_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import ACTION_SWITCHED_OFF, approved_call_refusal

        tool = _tool(db)
        UserToolsRepository(db).update(tool["id"], "alice", {"actions": _actions()[1:]})

        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) == ACTION_SWITCHED_OFF

    @pytest.mark.parametrize(
        "tool",
        [
            {"name": "github"},  # no stored row
            {"name": "weather", "client_side": True, "id": "11111111-1111-1111-1111-111111111111"},
        ],
    )
    def test_a_tool_with_no_stored_row_is_not_checked(self, db, tool):
        from docsgpt.agents.approval_recheck import approved_call_refusal

        assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) is None

    def test_a_builtin_tool_taken_off_the_agent_does_not_run(self, db):
        # A scheduled code_executor call waits; an editor removes Code Executor from the agent.
        from docsgpt.agents.approval_recheck import TOOL_NOT_ON_AGENT, approved_call_refusal
        from docsgpt.agents.default_tools import default_tool_id, synthesize_tool_by_name

        tool = synthesize_tool_by_name("code_executor")
        tool_id = default_tool_id("code_executor")
        agent_id = _agent_row(db, "alice", [tool_id])
        executor = _executor(agent_id=agent_id)
        assert approved_call_refusal(executor, {tool_id: tool}, _pending(tool_id)) is None

        AgentsRepository(db).update_by_id(agent_id, {"tools": []})
        assert approved_call_refusal(executor, {tool_id: tool}, _pending(tool_id)) == TOOL_NOT_ON_AGENT

    def test_a_builtin_tool_on_a_deleted_agent_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import TOOL_NOT_ON_AGENT, approved_call_refusal
        from docsgpt.agents.default_tools import default_tool_id, synthesize_tool_by_name

        tool_id = default_tool_id("code_executor")
        tool = synthesize_tool_by_name("code_executor")
        executor = _executor(agent_id=AGENT)
        assert approved_call_refusal(executor, {tool_id: tool}, _pending(tool_id)) == TOOL_NOT_ON_AGENT

    def test_a_builtin_tool_taken_off_the_workflow_node_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import TOOL_NOT_ON_AGENT, approved_call_refusal
        from docsgpt.agents.default_tools import default_tool_id, synthesize_tool_by_name

        tool_id = default_tool_id("code_executor")
        tool = synthesize_tool_by_name("code_executor")
        node = SimpleNamespace(user="alice", agent_id=None, allowed_tool_ids=[tool_id])
        assert approved_call_refusal(node, {tool_id: tool}, _pending(tool_id)) is None

        node.allowed_tool_ids = []
        assert approved_call_refusal(node, {tool_id: tool}, _pending(tool_id)) == TOOL_NOT_ON_AGENT

    def test_a_default_tool_switched_off_in_an_agentless_chat_does_not_run(self, db):
        from docsgpt.agents.approval_recheck import TOOL_SWITCHED_OFF, approved_call_refusal
        from docsgpt.agents.default_tools import default_tool_id, synthesize_tool_by_name
        from docsgpt.storage.db.repositories.users import UsersRepository

        tool_id = default_tool_id("read_webpage")
        tool = synthesize_tool_by_name("read_webpage") or {"name": "read_webpage", "id": tool_id}
        assert approved_call_refusal(_executor(), {tool_id: tool}, _pending(tool_id)) is None

        UsersRepository(db).set_default_tool_enabled("alice", "read_webpage", False)
        assert approved_call_refusal(_executor(), {tool_id: tool}, _pending(tool_id)) == TOOL_SWITCHED_OFF

    def test_a_failed_read_does_not_run_the_call(self):
        from docsgpt.agents.approval_recheck import TOOL_NOT_CHECKED, approved_call_refusal

        def _broken():
            raise RuntimeError("db down")

        tool = {"name": "github", "id": "11111111-1111-1111-1111-111111111111", "actions": _actions()}
        with patch("docsgpt.agents.approval_recheck.db_readonly", _broken):
            assert approved_call_refusal(_executor(), {"0": tool}, _pending("0")) == TOOL_NOT_CHECKED


def _agent():
    from docsgpt.agents.classic_agent import ClassicAgent

    llm = Mock()
    llm._supports_tools = True
    llm._supports_structured_output = Mock(return_value=False)
    llm.__class__.__name__ = "MockLLM"
    llm.gen_stream = Mock(side_effect=lambda *_a, **_k: iter(["Answer"]))
    llm.gen = Mock(side_effect=lambda *_a, **_k: iter(["Answer"]))
    handler = Mock()
    handler.process_message_flow = Mock(return_value=iter([]))
    handler.create_tool_message = Mock(
        side_effect=lambda call, content: {"role": "tool", "tool_call_id": call.id, "content": content}
    )
    executor = Mock()
    executor.tool_calls = []
    executor.prepare_tools_for_llm = Mock(return_value=[])
    executor.get_truncated_tool_calls = Mock(return_value=[])
    executor.headless = False
    executor.execute = Mock()
    return ClassicAgent(
        endpoint="stream",
        llm_name="openai",
        model_id="gpt-4",
        api_key="test",
        agent_id=AGENT,
        decoded_token={"sub": "alice"},
        llm=llm,
        llm_handler=handler,
        tool_executor=executor,
    )


@pytest.mark.unit
class TestApprovingASwitchedOffTool:
    def test_the_call_is_not_run_and_the_approval_says_so(self):
        from docsgpt.agents.approval_recheck import TOOL_SWITCHED_OFF

        agent = _agent()
        messages = [{"role": "system", "content": "s"}]
        with (
            patch("docsgpt.agents.base.approved_call_refusal", return_value=TOOL_SWITCHED_OFF),
            patch("docsgpt.agents.tool_executor.journal_refused_call") as journaled,
            patch("docsgpt.agents.base.record_tool_decision") as recorded,
        ):
            pending = {**_pending("0"), "connector_key": "github", "connector_name": "GitHub", "access": "write"}
            events = list(
                agent.gen_continuation(
                    messages, {"0": {"name": "github"}}, [pending], [{"call_id": "c1", "decision": "approved"}]
                )
            )

        agent.tool_executor.execute.assert_not_called()
        assert [m["content"] for m in messages if m.get("role") == "tool"] == [f"Tool denied: {TOOL_SWITCHED_OFF}"]
        calls = [e["data"] for e in events if e.get("type") == "tool_call"]
        assert [(c["call_id"], c["status"], c["error"], c["error_type"]) for c in calls] == [
            ("c1", "error", TOOL_SWITCHED_OFF, "tool_not_allowed")
        ]
        # The service logo, name and access label survive the refusal.
        assert [(c["connector_key"], c["connector_name"], c["access"]) for c in calls] == [("github", "GitHub", "write")]
        assert [(c["call_id"], c["connector_key"]) for c in agent.tool_calls] == [("c1", "github")]
        assert journaled.call_args.args[2] == f"denied: {TOOL_SWITCHED_OFF}"
        assert [(c.args[1]["call_id"], c.args[2], c.kwargs) for c in recorded.call_args_list] == [
            ("c1", "approved", {"not_run": TOOL_SWITCHED_OFF})
        ]
