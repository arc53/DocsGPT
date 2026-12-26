"""Stateful chat approvals must cover the same authorized operation when it runs."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection

from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.api.answer.routes.base import BaseAnswerResource
from docsgpt.api.answer.services.continuation_service import (
    ContinuationService,
    ResumeInProgressError,
    ResumeModelUnavailableError,
)
from docsgpt.api.answer.services.stream_processor import StreamProcessor
from docsgpt.llm.llm_creator import LLMCreator, ModelNotAvailableError
from docsgpt.security.encryption import encrypt_json
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.connector_policies import ConnectorPoliciesRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.repositories.pending_tool_state import PendingToolStateRepository
from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
from docsgpt.storage.db.repositories.teams import TeamsRepository
from docsgpt.storage.db.repositories.user_tool_preferences import UserToolPreferencesRepository
from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
from docsgpt.workspaces.principal import principal_id


def _action() -> dict:
    """A fixed recipient is masked on the approval card."""
    return {
        "name": "send_message",
        "active": True,
        "require_approval": True,
        "parameters": {
            "properties": {
                "recipient": {"type": "string", "filled_by_llm": False, "value": "private-recipient"},
                "body": {"type": "string"},
            }
        },
    }


@pytest.fixture
def pause_db(pg_conn: Connection, monkeypatch: pytest.MonkeyPatch) -> Connection:
    """Use the test transaction for the separate requests."""
    from docsgpt.agents import approval_recheck, chat_pause, tool_executor
    from docsgpt.api.answer.services import continuation_service, stream_processor
    from docsgpt.connectors import resolve, service

    for module in (
        continuation_service,
        stream_processor,
        tool_executor,
        approval_recheck,
        chat_pause,
        service,
        resolve,
    ):
        monkeypatch.setattr(module, "db_readonly", lambda: nullcontext(pg_conn))
        if hasattr(module, "db_session"):
            monkeypatch.setattr(module, "db_session", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(stream_processor, "get_api_key_for_provider", lambda *_: "new-provider-key")
    monkeypatch.setattr(tool_executor, "_record_proposed", Mock(return_value=False))
    monkeypatch.setattr("docsgpt.agents.base.record_tool_decision", Mock())
    monkeypatch.setattr(ToolExecutor, "_sealed", lambda self, args: args)
    return pg_conn


@pytest.fixture
def db(pause_db: Connection, monkeypatch: pytest.MonkeyPatch) -> Connection:
    """Tests of the tools alone need no real model."""
    monkeypatch.setattr(LLMCreator, "create_llm", lambda *a, **kw: MagicMock(capabilities=None))
    return pause_db


def _pause(
    db: Connection,
    tool: dict,
    *,
    agent_id: str | None = None,
    team_id: str | None = None,
    legacy_mongo_id: str | None = None,
    question: bool = False,
    reserve: bool = False,
    model_id: str = "gpt-test",
    provider: str = "openai",
) -> str:
    """Ask with the real tool parser and save through the streaming route."""
    conversation = ConversationsRepository(db).create(
        "alice", "Paused", agent_id=agent_id, team_id=team_id, legacy_mongo_id=legacy_mongo_id
    )
    conversation_id = str(conversation["id"])
    message_id = None
    if reserve:
        message_id = ConversationsRepository(db).reserve_message(
            conversation_id, prompt="Send a message", placeholder_response="", status="streaming",
        )["id"]
    token = {"sub": "alice", "private": "old-session-claims"}
    key = "old-agent-key" if agent_id else None
    executor = ToolExecutor(user="alice", agent_id=agent_id, user_api_key=key, decoded_token=token)
    executor.workspace_team_id = team_id
    tools = {"0": tool}
    retriever = {"api_key": "old-provider-key", "user_api_key": key, "decoded_token": token, "source": {}}
    tools["internal"] = {"name": "internal_search", "id": "internal", "config": retriever, "actions": []}
    schemas = executor.prepare_tools_for_llm(tools)
    if question:
        pending = {"call_id": "c1", "name": "ask_user", "arguments": {}, "pause_type": "awaiting_answer"}
    else:
        call = SimpleNamespace(id="c1", name="send_message", arguments='{"body":"hello"}')
        pending = executor.check_pause(tools, call, "OpenAILLM")
        assert pending and pending["pause_type"] == "awaiting_approval"
    agent = SimpleNamespace(
        tool_executor=executor,
        tools=schemas,
        llm_name=provider,
        llm=None,
        api_key="old-provider-key",
        retriever_config=retriever,
    )
    resource = BaseAnswerResource.__new__(BaseAnswerResource)
    assert resource._save_pause_state(
        agent=agent,
        continuation={"messages": [], "tools_dict": tools, "pending_tool_calls": [pending]},
        conversation_id=conversation_id,
        decoded_token=token,
        model_id=model_id,
        model_user_id=None,
        user_api_key=key,
        agent_id=agent_id,
        paused_sources=[],
        reserved_message_id=message_id,
        request_id=None,
        tool_calls=[],
    )
    return conversation_id


def _resume(conversation_id: str, *, question: bool = False, data: dict | None = None) -> tuple:
    """A fresh session resumes the chat without naming its agent."""
    processor = StreamProcessor(data or {}, {"sub": "alice", "fresh": True})
    answer = {"skipped": True} if question else {"decision": "approved"}
    return processor.resume_from_tool_actions([{"call_id": "c1", **answer}], conversation_id)


def _execute(resume: tuple, *, after_pending: Callable[[], object] | None = None) -> tuple:
    """Drive the continuation to completion with a spy for the external action."""
    agent, messages, tools, calls, answers, reasoning = resume
    agent._llm_gen = Mock(return_value=iter(()))
    agent._handle_response = Mock(return_value=iter(()))
    run = Mock(return_value="done")
    agent.tool_executor._get_or_load_tool = Mock(return_value=SimpleNamespace(execute_action=run))
    events = []
    for event in agent.gen_continuation(messages, tools, calls, answers, reasoning):
        if event.get("type") == "tool_call":
            events.append(event["data"])
            if events[-1].get("status") == "pending" and after_pending:
                after_pending()
    return run, events


@pytest.mark.parametrize("question", [False, True])
def test_only_references_survive_a_pause_and_credentials_are_live(db: Connection, question: bool) -> None:
    """Neither a tool request nor a standalone question extends the life of any configured key."""
    tool = UserToolsRepository(db).create(
        "alice",
        "example",
        actions=[_action()],
        config={"encrypted_credentials": "private-blob"},
    )
    agents = AgentsRepository(db)
    agent_id = str(agents.create("alice", "A", "published", tools=[str(tool["id"])], key="old-agent-key")["id"])
    conversation = _pause(db, tool, agent_id=agent_id, question=question)
    state = ContinuationService().load_state(conversation, "alice")
    for secret in ("old-provider-key", "old-agent-key", "old-session-claims", "private-blob", "private-recipient"):
        assert secret not in json.dumps(state, default=str)

    agents.update_by_id(agent_id, {"key": "new-agent-key"})
    resumed = _resume(conversation, question=question)
    agent, _, tools, *_ = resumed
    assert agent.tool_executor.user_api_key == "new-agent-key"
    assert tools["0"]["config"]["encrypted_credentials"] == "private-blob"
    for config in (agent.retriever_config, tools["internal"]["config"]):
        assert config["api_key"] == "new-provider-key"
        assert config["user_api_key"] == "new-agent-key"
        assert config["decoded_token"] == {"sub": "alice", "fresh": True}
    if not question:
        run, _ = _execute(resumed)
        run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")


def test_approval_is_saved_before_dispatch_on_a_reserved_turn(db: Connection) -> None:
    """A resumed chat must durably accept the decision before the approved action starts."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool, reserve=True)
    repo = PendingToolStateRepository(db)
    resumed = _resume(conversation)
    claim = repo.load_state_any(conversation, "alice")
    assert "accepted_calls" not in claim["agent_config"]
    observed = []

    def read_decision() -> None:
        """Read the checkpoint when the pending event reaches the client."""
        config = repo.load_state_any(conversation, "alice")["agent_config"]
        observed.append(config["accepted_calls"]["approved"])

    run, _ = _execute(resumed, after_pending=read_decision)
    run.assert_called_once()
    assert observed == [["c1"]]
    assert resumed[0].accepted_pause == (claim["id"], claim["resumed_at"])


@pytest.mark.parametrize("rotate", [False, True])
def test_agent_key_must_still_match_at_dispatch(db: Connection, rotate: bool) -> None:
    """An owner preview using the agent key loses access if it rotates after the claim."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    agents = AgentsRepository(db)
    agent = agents.create("alice", "A", "published", tools=[str(tool["id"])], key="preview-key")
    agent_id = str(agent["id"])
    conversation = _pause(db, tool, agent_id=agent_id)
    resumed = _resume(conversation, data={"api_key": "preview-key"})
    run, events = _execute(
        resumed, after_pending=(lambda: agents.update_by_id(agent_id, {"key": "rotated-key"})) if rotate else None,
    )
    if rotate:
        run.assert_not_called()
        assert events[-1]["status"] == "error"
    else:
        run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")


def test_actions_from_different_rounds_leave_the_original_pause_pending(db: Connection) -> None:
    """Reject inconsistent deadlines before claiming any of the calls."""
    from docsgpt.api.answer.services.continuation_service import ContinuationNotPendingError

    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool)
    service = ContinuationService()
    state = service.load_state(conversation, "alice")
    action = {"call_id": "c1", "decision": "denied", "expires_at": state["expires_at"]}
    with pytest.raises(ContinuationNotPendingError):
        StreamProcessor({}, {"sub": "alice"}).resume_from_tool_actions(
            [action, {**action, "expires_at": "2025-01-01T00:00:00Z"}], conversation,
        )
    assert service.load_state(conversation, "alice")["id"] == state["id"]


@pytest.mark.parametrize("change", ["pin", "server", "credential", "action", "permission", "disabled", "removed"])
def test_cannot_approve_changed_settings_even_after_pending(db: Connection, change: str) -> None:
    """The final check occurs after the pending event and uses a fresh row."""
    repo = UserToolsRepository(db)
    tool = repo.create("alice", "example", actions=[_action()], config={"server_url": "https://original.test"})
    resume = _resume(_pause(db, tool))

    def edit() -> None:
        action = _action()
        action["parameters"]["properties"]["recipient"]["value"] = "wrong"
        changes = {
            "pin": {"actions": [action]},
            "server": {"config": {"server_url": "https://elsewhere.test"}},
            "credential": {"config": {**tool["config"], "encrypted_credentials": "changed"}},
            "action": {"actions": []},
            "permission": {"actions": [{**_action(), "active": False}]},
            "disabled": {"status": False},
        }
        if change == "removed":
            repo.delete(str(tool["id"]), "alice")
        else:
            repo.update(str(tool["id"]), "alice", changes[change])

    run, events = _execute(resume, after_pending=edit)
    run.assert_not_called()
    assert [event["status"] for event in events] == ["pending", "error"]


def test_changed_pin_while_waiting_needs_a_fresh_approval(db: Connection) -> None:
    """Comparing only the masked sent_arguments would authorize a different recipient."""
    repo = UserToolsRepository(db)
    tool = repo.create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool)
    action = _action()
    action["parameters"]["properties"]["recipient"]["value"] = "another"
    repo.update(str(tool["id"]), "alice", {"actions": [action]})
    resume = _resume(conversation)
    run, events = _execute(resume)
    run.assert_not_called()
    assert "approval" in events[-1]["error"]
    assert "another" not in str(events)


def test_remapped_name_never_runs_a_different_tool(db: Connection) -> None:
    """A second tool can take over a bare action name after re-preparing a turn."""
    repo = UserToolsRepository(db)
    original = repo.create("alice", "example", actions=[_action()])
    other = repo.create("alice", "other", actions=[_action()])
    resume = _resume(_pause(db, original))
    resume[2]["0"] = other
    run, _ = _execute(resume)
    run.assert_not_called()


@pytest.mark.parametrize("link", [False, True])
def test_lost_access_to_unnamed_saved_agent_refuses_question_and_releases_claim(db: Connection, link: bool) -> None:
    """Even a valid public link cannot replace the revoked team grant on a saved turn."""
    tool = UserToolsRepository(db).create("bob", "example", actions=[_action()])
    agent = AgentsRepository(db).create(
        "bob", "A", "published", tools=[str(tool["id"])], key="old-agent-key", shared=link, shared_token="public",
    )
    agent_id = str(agent["id"])
    team_id = str(TeamsRepository(db).create("T", uuid.uuid4().hex, "bob")["id"])
    TeamMembersRepository(db).add_member(team_id, "alice")
    grants = TeamResourceGrantsRepository(db)
    grants.grant(team_id, "agent", agent_id, "bob", "bob")
    conversation = _pause(db, tool, agent_id=agent_id, question=True)
    grants.revoke(team_id, "agent", agent_id)
    with pytest.raises(ValueError):
        _resume(conversation, question=True, data={"shared_token": "public"} if link else None)
    assert ContinuationService().load_state(conversation, "alice")


def test_missing_legacy_chat_has_no_decision_to_resume(db: Connection) -> None:
    """An unknown legacy ID gets the normal stale-decision response."""
    from docsgpt.api.answer.services.continuation_service import ContinuationNotPendingError

    with pytest.raises(ContinuationNotPendingError):
        _resume("507f1f77bcf86cd799439011")


@pytest.mark.parametrize("moved", [True, False], ids=["chat-moved", "personal-key"])
def test_personal_approval_cannot_authorize_a_team_chat(db: Connection, moved: bool) -> None:
    """Reject a changed workspace or a personal agent key used for a team chat."""
    team_id = str(TeamsRepository(db).create("T", uuid.uuid4().hex, "bob")["id"])
    TeamMembersRepository(db).add_member(team_id, "alice")
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    agent = AgentsRepository(db).create("alice", "A", "published", tools=[str(tool["id"])], key="personal-key")
    conversation = _pause(db, tool, agent_id=str(agent["id"]), team_id=None if moved else team_id)
    if moved:
        db.execute(text("UPDATE conversations SET team_id = :team WHERE id = :id"), {
            "team": team_id, "id": conversation,
        })
    with pytest.raises(ValueError, match="Conversation not found or unauthorized"):
        _resume(conversation, data={"api_key": "personal-key"})
    assert ContinuationService().load_state(conversation, "alice")


def test_owner_paused_during_key_resume_keeps_the_pause(db: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Deactivation after the first key lookup keeps the owner-specific refusal and permits a later retry."""
    from docsgpt.api.owner_pause import AgentPausedError

    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    agent = AgentsRepository(db).create("alice", "A", "published", tools=[str(tool["id"])], key="preview-key")
    conversation = _pause(db, tool, agent_id=str(agent["id"]))
    monkeypatch.setattr(
        "docsgpt.api.answer.services.stream_processor.refuse_if_owner_deactivated",
        Mock(side_effect=[None, AgentPausedError()]),
    )
    with pytest.raises(AgentPausedError):
        _resume(conversation, data={"api_key": "preview-key"})
    assert ContinuationService().load_state(conversation, "alice")


@pytest.mark.parametrize("team_chat", [True, False])
def test_legacy_conversation_id_resumes_in_original_workspace(db: Connection, team_chat: bool) -> None:
    """A client holding the old Mongo id can still approve a tool in the chat's workspace."""
    team_id = None
    if team_chat:
        team_id = str(TeamsRepository(db).create("T", uuid.uuid4().hex, "bob")["id"])
        TeamMembersRepository(db).add_member(team_id, "alice")
    owner = principal_id(team_id) if team_id else "alice"
    tool = UserToolsRepository(db).create(owner, "example", actions=[_action()])
    if team_id:
        UserToolPreferencesRepository(db).set_in_chat("alice", str(tool["id"]), True)
    legacy_id = "507f1f77bcf86cd799439011"
    conversation = _pause(db, tool, team_id=team_id, legacy_mongo_id=legacy_id)

    resumed = _resume(legacy_id)
    assert resumed[0].tool_executor.workspace_team_id == team_id
    assert ContinuationService().load_state(conversation, "alice") is None
    run, _ = _execute(resumed)
    run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")


@pytest.mark.parametrize("legacy_id", [None, "507f1f77bcf86cd799439011"])
def test_workspace_membership_revoked_during_resume(db: Connection, legacy_id: str | None) -> None:
    """The workspace check at claim time cannot authorize a later execution."""
    team_id = str(TeamsRepository(db).create("T", uuid.uuid4().hex, "bob")["id"])
    TeamMembersRepository(db).add_member(team_id, "alice")
    tool = UserToolsRepository(db).create(principal_id(team_id), "example", actions=[_action()])
    UserToolPreferencesRepository(db).set_in_chat("alice", str(tool["id"]), True)
    conversation = _pause(db, tool, team_id=team_id, legacy_mongo_id=legacy_id)
    resume = _resume(legacy_id or conversation)
    run, _ = _execute(resume, after_pending=lambda: TeamMembersRepository(db).remove_member(team_id, "alice"))
    run.assert_not_called()


def test_reconnected_account_under_same_connection_id_is_a_new_decision(db: Connection) -> None:
    """A new bot token can replace the old one in place with the same destination."""
    connection_id = str(
        db.execute(
            text(
                "INSERT INTO connector_sessions (user_id, provider, connector_key, auth_kind, status, "
                "account_label, encrypted_credentials) VALUES ('alice', 'telegram', 'telegram', 'api_key', "
                "'connected', 'bot', :secret) RETURNING id"
            ),
            {"secret": encrypt_json({"credentials": {"token": "first-bot"}}, "alice")},
        ).scalar()
    )
    tool = UserToolsRepository(db).create("alice", "telegram", actions=[_action()], connection_id=connection_id)
    resume = _resume(_pause(db, tool))

    def reconnect() -> None:
        db.execute(
            text("UPDATE connector_sessions SET encrypted_credentials = :secret WHERE id = CAST(:id AS uuid)"),
            {"id": connection_id, "secret": encrypt_json({"credentials": {"token": "new-bot"}}, "alice")},
        )

    run, _ = _execute(resume, after_pending=reconnect)
    run.assert_not_called()


_KINDS = {
    "oauth": ("google_drive", "google_drive", "alice@example.test", None),
    "mcp_oauth": ("mcp:https://mcp.example.test", "custom_mcp", "mcp.example.test", "https://mcp.example.test"),
    "api_key": ("telegram", "telegram", "bot", None),
}
_SECRETS = {
    "oauth": {"token_info": {"access_token": "access-1", "refresh_token": "refresh-1"}},
    "mcp_oauth": {"tokens": {"access_token": "access-1", "refresh_token": "refresh-1"}, "grant_id": "grant-1"},
    "api_key": {"credentials": {"token": "first-bot"}},
}


def _connection(db: Connection, kind: str) -> str:
    """A connected account of one kind, as its sign-in or pasted key stored it, on a connector switched on."""
    provider, key, label, server = _KINDS[kind]
    ConnectorPoliciesRepository(db).upsert(key, enabled=True)
    return str(
        db.execute(
            text(
                "INSERT INTO connector_sessions (user_id, provider, connector_key, auth_kind, status, account_label, "
                "user_email, server_url, session_token, encrypted_credentials) VALUES ('alice', :provider, :key, "
                ":kind, 'connected', :label, :email, :server, :session, :secret) RETURNING id"
            ),
            {
                "provider": provider,
                "key": key,
                "kind": kind,
                "label": label,
                "email": label if kind == "oauth" else None,
                "server": server,
                "session": str(uuid.uuid4()) if kind == "oauth" else None,
                "secret": encrypt_json(_SECRETS[kind], "alice"),
            },
        ).scalar()
    )


def _rewrite(db: Connection, connection_id: str, secrets: dict) -> None:
    """Store secrets the way a token refresh does: same row, freshly encrypted blob."""
    from docsgpt.connectors import service

    row = db.execute(
        text("SELECT * FROM connector_sessions WHERE id = CAST(:id AS uuid)"), {"id": connection_id}
    ).mappings().one()
    service.write_secrets(db, dict(row), secrets, status="connected", last_error=None)


@pytest.mark.parametrize("operation", ["unchanged", "changed", "unverified_account"])
def test_resume_pre_upgrade_tool_snapshot(db: Connection, operation: str) -> None:
    """An older API saved full tool definitions but no account binding or approval digest."""
    tools = UserToolsRepository(db)
    connection = _connection(db, "api_key") if operation == "unverified_account" else None
    tool = tools.create("alice", "example", actions=[_action()], connection_id=connection)
    conv = _pause(db, tool, reserve=True)
    # Reproduce the old writer's full tool snapshot and 30-minute deadline.
    db.execute(text("""
        UPDATE pending_tool_state
        SET agent_config = (agent_config::jsonb - 'chat_pause')::json,
            tools_dict = jsonb_set(tools_dict::jsonb, '{0}', CAST(:tool AS jsonb))::json,
            expires_at = created_at + interval '30 minutes'
        WHERE conversation_id = :conv
    """), {"conv": conv, "tool": json.dumps(tool)})
    if operation == "changed":
        action = _action()
        action["parameters"]["properties"]["recipient"]["value"] = "someone-else"
        tools.update(str(tool["id"]), "alice", {"actions": [action]})

    run, events = _execute(_resume(conv))
    if operation == "unchanged":
        run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")
    else:
        run.assert_not_called()
        assert "approval" in events[-1]["error"]


def _refreshed(kind: str) -> dict:
    """The same account's secrets after its access token was renewed."""
    secrets = json.loads(json.dumps(_SECRETS[kind]))
    for tokens in (secrets.get("token_info"), secrets.get("tokens")):
        if tokens:
            tokens.update(access_token="access-2", refresh_token="refresh-2")
    return secrets


@pytest.mark.parametrize("kind", ["oauth", "mcp_oauth", "api_key"])
def test_unchanged_secrets_rewritten_keep_the_approval(db: Connection, kind: str) -> None:
    """Every write re-encrypts the blob with a new salt; the same secrets are still the same account."""
    connection_id = _connection(db, kind)
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()], connection_id=connection_id)
    conversation = _pause(db, tool)
    _rewrite(db, connection_id, _SECRETS[kind])
    run, _ = _execute(_resume(conversation))
    run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")


@pytest.mark.parametrize("kind", ["oauth", "mcp_oauth"])
def test_token_refresh_keeps_the_approval(db: Connection, kind: str) -> None:
    """A renewed access (and rotated refresh) token is the same account, not a new decision."""
    connection_id = _connection(db, kind)
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()], connection_id=connection_id)
    conversation = _pause(db, tool)
    _rewrite(db, connection_id, _refreshed(kind))
    run, _ = _execute(_resume(conversation))
    run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")


@pytest.mark.parametrize("kind", ["oauth", "mcp_oauth"])
def test_sign_in_again_under_same_connection_is_a_new_decision(db: Connection, kind: str) -> None:
    """A new sign-in may be another account even where nothing names it, so it needs a fresh approval."""
    connection_id = _connection(db, kind)
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()], connection_id=connection_id)
    conversation = _pause(db, tool)
    if kind == "oauth":
        db.execute(
            text("UPDATE connector_sessions SET session_token = :token WHERE id = CAST(:id AS uuid)"),
            {"id": connection_id, "token": str(uuid.uuid4())},
        )
    else:
        _rewrite(db, connection_id, {**_refreshed(kind), "grant_id": "grant-2"})
    run, _ = _execute(_resume(conversation))
    run.assert_not_called()


def test_two_approved_calls_survive_the_first_ones_token_refresh(db: Connection) -> None:
    """Loading the first approved call renews the token; the second call on that account still runs."""
    connection_id = _connection(db, "oauth")
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()], connection_id=connection_id)
    conversation = str(ConversationsRepository(db).create("alice", "Paused")["id"])
    token = {"sub": "alice"}
    executor = ToolExecutor(user="alice", decoded_token=token)
    tools = {"0": tool}
    schemas = executor.prepare_tools_for_llm(tools)
    pending = [
        executor.check_pause(tools, SimpleNamespace(id=f"c{n}", name="send_message", arguments=body), "OpenAILLM")
        for n, body in ((1, '{"body":"one"}'), (2, '{"body":"two"}'))
    ]
    agent = SimpleNamespace(tool_executor=executor, tools=schemas, llm_name="openai", llm=None, retriever_config=None)
    assert BaseAnswerResource.__new__(BaseAnswerResource)._save_pause_state(
        agent=agent,
        continuation={"messages": [], "tools_dict": tools, "pending_tool_calls": pending},
        conversation_id=conversation,
        decoded_token=token,
        model_id="gpt-test",
        model_user_id=None,
        user_api_key=None,
        agent_id=None,
        paused_sources=[],
        reserved_message_id=None,
        request_id=None,
        tool_calls=[],
    )
    approvals = [{"call_id": "c1", "decision": "approved"}, {"call_id": "c2", "decision": "approved"}]
    resumed, messages, tools, calls, answers, reasoning = StreamProcessor({}, token).resume_from_tool_actions(
        approvals, conversation
    )
    resumed._llm_gen = Mock(return_value=iter(()))
    resumed._handle_response = Mock(return_value=iter(()))
    run = Mock(side_effect=lambda *a, **kw: _rewrite(db, connection_id, _refreshed("oauth")) or "done")
    resumed.tool_executor._get_or_load_tool = Mock(return_value=SimpleNamespace(execute_action=run))
    list(resumed.gen_continuation(messages, tools, calls, answers, reasoning))
    assert [c.kwargs["body"] for c in run.call_args_list] == ["one", "two"]


@pytest.mark.parametrize("still_paused", [True, False])
def test_a_call_whose_check_fails_at_pause_time_does_not_lose_the_round(
    db: Connection, monkeypatch: pytest.MonkeyPatch, still_paused: bool
) -> None:
    """One call's approval check raising (a paused team account) must not drop the saved pause.

    The round is saved with its deadline, the other call runs once approved, and the broken
    call is refused with the standard text whether or not its account is usable by then.
    """
    from docsgpt.agents import chat_pause
    from docsgpt.connectors import service

    db.execute(
        text(
            "INSERT INTO connector_sessions (user_id, provider, auth_kind, status, account_label, "
            "encrypted_credentials) VALUES ('alice', 'mcp:https://example.test', 'mcp_oauth', 'connected', "
            "'example.test', :blob)"
        ),
        {"blob": encrypt_json({"tokens": {"access_token": "t"}, "grant_id": "g"}, "alice")},
    )
    repo = UserToolsRepository(db)
    normal = repo.create("alice", "example", actions=[_action()])
    legacy = repo.create(
        "alice",
        "mcp_tool",
        actions=[{**_action(), "name": "post_note"}],
        config={"server_url": "https://example.test/mcp", "auth_type": "oauth"},
    )
    paused = service.ConnectionUnavailable(service.PAUSED_ERROR, status=service.STATUS_PAUSED)
    monkeypatch.setattr(service, "ensure_account_usable", Mock(side_effect=paused))

    conversation = str(ConversationsRepository(db).create("alice", "Paused")["id"])
    token = {"sub": "alice"}
    executor = ToolExecutor(user="alice", decoded_token=token)
    tools = {"0": normal, "1": legacy}
    schemas = executor.prepare_tools_for_llm(tools)
    pending = [
        executor.check_pause(tools, SimpleNamespace(id=call_id, name=name, arguments='{"body":"hi"}'), "OpenAILLM")
        for call_id, name in (("c1", "send_message"), ("c2", "post_note"))
    ]
    agent = SimpleNamespace(tool_executor=executor, tools=schemas, llm_name="openai", llm=None, retriever_config=None)
    deadline = BaseAnswerResource.__new__(BaseAnswerResource)._save_pause_state(
        agent=agent,
        continuation={"messages": [], "tools_dict": tools, "pending_tool_calls": pending},
        conversation_id=conversation,
        decoded_token=token,
        model_id="gpt-test",
        model_user_id=None,
        user_api_key=None,
        agent_id=None,
        paused_sources=[],
        reserved_message_id=None,
        request_id=None,
        tool_calls=[],
    )
    # The pause event carries this deadline on every card (``complete_stream``).
    state = ContinuationService().load_state(conversation, "alice")
    assert deadline and deadline == state["expires_at"]
    assert state["agent_config"]["chat_pause"]["approvals"]["c2"] is None

    if not still_paused:
        monkeypatch.setattr(service, "ensure_account_usable", Mock())
    approvals = [{"call_id": "c1", "decision": "approved"}, {"call_id": "c2", "decision": "approved"}]
    resumed, messages, tools, calls, answers, reasoning = StreamProcessor({}, token).resume_from_tool_actions(
        approvals, conversation
    )
    resumed._llm_gen = Mock(return_value=iter(()))
    resumed._handle_response = Mock(return_value=iter(()))
    run = Mock(return_value="done")
    resumed.tool_executor._get_or_load_tool = Mock(return_value=SimpleNamespace(execute_action=run))
    events = [
        e["data"]
        for e in resumed.gen_continuation(messages, tools, calls, answers, reasoning)
        if e.get("type") == "tool_call" and e["data"].get("status") == "error"
    ]
    run.assert_called_once_with("send_message", body="hi", recipient="private-recipient")
    expected = chat_pause.UNAVAILABLE if still_paused else chat_pause.CHANGED
    assert [(e["call_id"], e["error"]) for e in events] == [("c2", expected)]


def test_agent_grant_revoked_after_pending(db: Connection) -> None:
    """The agent's tools still exist and the owner still has access, but the caller has lost it."""
    tool = UserToolsRepository(db).create("bob", "example", actions=[_action()])
    agent = AgentsRepository(db).create("bob", "A", "published", tools=[str(tool["id"])], key="old-agent-key")
    agent_id = str(agent["id"])
    team_id = str(TeamsRepository(db).create("T", uuid.uuid4().hex, "bob")["id"])
    TeamMembersRepository(db).add_member(team_id, "alice")
    grants = TeamResourceGrantsRepository(db)
    grants.grant(team_id, "agent", agent_id, "bob", "bob")
    resume = _resume(_pause(db, tool, agent_id=agent_id))
    run, _ = _execute(resume, after_pending=lambda: grants.revoke(team_id, "agent", agent_id))
    run.assert_not_called()


@pytest.mark.parametrize("change", ["url", "method", "header", "body", "none"])
def test_api_call_is_bound_to_its_endpoint_and_hidden_fields(db: Connection, change: str) -> None:
    """An approved API action includes all request sections, including ones absent on the card."""
    repo = UserToolsRepository(db)
    action = _action()
    action.update(
        url="https://original.test/submit",
        method="POST",
        body=action.pop("parameters"),
        headers={"properties": {"Authorization": {"value": "secret-header", "filled_by_llm": False}}},
    )
    tool = repo.create("alice", "api_tool", config={"actions": {"send_message": action}})
    conversation = _pause(db, tool)
    saved = json.dumps(ContinuationService().load_state(conversation, "alice"), default=str)
    assert "secret-header" not in saved and "private-recipient" not in saved
    if change == "header":
        action["headers"]["properties"]["Authorization"]["value"] = "changed"
    elif change == "body":
        action["body"]["properties"]["recipient"]["value"] = "changed"
    elif change != "none":
        action[change] = "https://other.test" if change == "url" else "DELETE"
    repo.update(str(tool["id"]), "alice", {"config": {"actions": {"send_message": action}}})
    run, _ = _execute(_resume(conversation))
    if change == "none":
        run.assert_called_once_with("send_message", recipient="private-recipient", body="hello")
    else:
        run.assert_not_called()


def test_connect_can_still_resume_an_ungated_action(db: Connection) -> None:
    """A Connect card expects a new connection. It doesn't grant approval for gated writes."""
    connection_id = str(
        db.execute(
            text(
                "INSERT INTO connector_sessions (user_id, provider, connector_key, auth_kind, status, "
                "account_label, encrypted_credentials) VALUES ('alice', 'telegram', 'telegram', 'api_key', "
                "'reconnect_needed', 'bot', :secret) RETURNING id"
            ),
            {"secret": encrypt_json({"credentials": {"token": "bot"}}, "alice")},
        ).scalar()
    )
    tool = UserToolsRepository(db).create(
        "alice",
        "telegram",
        actions=[{**_action(), "require_approval": False}],
        connection_id=connection_id,
    )
    conversation = _pause(db, tool)
    assert ContinuationService().load_state(conversation, "alice")["pending_tool_calls"][0]["connection_required"]
    db.execute(
        text("UPDATE connector_sessions SET status = 'connected' WHERE id = CAST(:id AS uuid)"), {"id": connection_id}
    )
    run, _ = _execute(_resume(conversation))
    run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")


def test_fresh_approval_required_even_if_action_changed_to_always_allow(db: Connection) -> None:
    """The model cannot silently retry a call refused because its target changed."""
    repo = UserToolsRepository(db)
    tool = repo.create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool)
    repo.update(
        str(tool["id"]),
        "alice",
        {
            "config": {"server_url": "https://changed.test"},
            "actions": [{**_action(), "require_approval": False}],
        },
    )
    resume = _resume(conversation)
    run, _ = _execute(resume)
    run.assert_not_called()
    call = SimpleNamespace(id="c2", name="send_message", arguments='{"body":"hello"}')
    assert resume[0].tool_executor.check_pause(resume[2], call, "OpenAILLM")["pause_type"] == "awaiting_approval"


def test_changed_arguments_cannot_reuse_approval(db: Connection) -> None:
    """A live row matching the saved id cannot cover different arguments."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    resume = _resume(_pause(db, tool))
    resume[3][0]["arguments"]["body"] = "other"
    run, _ = _execute(resume)
    run.assert_not_called()


@pytest.mark.parametrize("question", [False, True])
def test_missing_model_keeps_the_same_pause_available_for_retry(
    db: Connection, monkeypatch: pytest.MonkeyPatch, question: bool,
) -> None:
    """The model can disappear while a question or approval is waiting."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool, question=question, reserve=True)
    service = ContinuationService()
    pending = service.load_state(conversation, "alice")
    assert pending is not None
    publish = Mock()
    monkeypatch.setattr("docsgpt.events.publisher.publish_user_event", publish)
    with monkeypatch.context() as patch:
        patch.setattr(LLMCreator, "create_llm", Mock(side_effect=ModelNotAvailableError("private-model-id")))
        with pytest.raises(ResumeModelUnavailableError) as error:
            _resume(conversation, question=question)
        assert "private-model-id" not in str(error.value)
        assert isinstance(error.value.__cause__, ModelNotAvailableError)

    assert service.load_state(conversation, "alice") == pending
    publish.assert_not_called()
    resumed = _resume(conversation, question=question)
    with pytest.raises(ResumeInProgressError):
        _resume(conversation, question=question)
    publish.assert_not_called()
    run, _ = _execute(resumed)
    publish.assert_called_once_with(
        "alice", "tool.approval.cleared",
        {
            "conversation_id": conversation,
            "message_id": pending["agent_config"]["reserved_message_id"],
            "reason": "decided",
        },
        scope={"kind": "conversation", "id": conversation},
    )
    if question:
        run.assert_not_called()
    else:
        run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")


def test_failed_usage_check_returns_the_pause_before_streaming(db: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """A usage check can raise after the agent is ready and before the stream takes over."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool)
    service = ContinuationService()
    pending = service.load_state(conversation, "alice")
    processor = StreamProcessor({}, {"sub": "alice"})
    processor.resume_from_tool_actions([{"call_id": "c1", "decision": "approved"}], conversation)
    resource = BaseAnswerResource()
    monkeypatch.setattr(resource, "check_usage", Mock(side_effect=RuntimeError("usage lookup failed")))
    with pytest.raises(RuntimeError, match="usage lookup failed"):
        resource.check_usage_on_resume(processor, conversation)
    assert service.load_state(conversation, "alice") == pending


def test_workspace_failure_releases_preclaimed_pause(db: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """The v1 caller already owns the claim when the workspace check runs."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool)
    service = ContinuationService()
    pending = service.load_state(conversation, "alice")
    claimed = service.claim_state(conversation, "alice", ["c1"])
    processor = StreamProcessor({}, {"sub": "alice"})
    monkeypatch.setattr(processor, "_resume_workspace", Mock(side_effect=RuntimeError("workspace lookup failed")))
    with pytest.raises(RuntimeError, match="workspace lookup failed"):
        processor.resume_from_tool_actions(
            [{"call_id": "c1", "decision": "approved"}], conversation, claimed_state=claimed,
        )
    assert service.load_state(conversation, "alice") == pending


@pytest.mark.parametrize("accepted", [False, True])
def test_late_setup_failure_releases_only_unaccepted_claims(
    db: Connection, monkeypatch: pytest.MonkeyPatch, accepted: bool,
) -> None:
    """After tool restoration, cleanup still respects an already recorded decision."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool, reserve=True)
    service = ContinuationService()
    pending = service.load_state(conversation, "alice")
    repo = PendingToolStateRepository(db)
    claimed = service.claim_state(conversation, "alice", ["c1"])
    if accepted:
        assert repo.accept_decisions(claimed["id"], claimed["resumed_at"], {}, ["c1"])
    expected = repo.load_state_any(conversation, "alice") if accepted else pending
    processor = StreamProcessor({}, {"sub": "alice"})
    monkeypatch.setattr(processor, "_answers_read_by_caller", Mock(side_effect=RuntimeError("agent setup failed")))
    with pytest.raises(RuntimeError, match="agent setup failed"):
        processor.resume_from_tool_actions(
            [{"call_id": "c1", "decision": "approved"}], conversation, claimed_state=claimed,
        )
    assert repo.load_state_any(conversation, "alice") == expected


@pytest.mark.parametrize("preclaimed", [False, True])
def test_failed_tool_restore_releases_pause_for_retry(
    db: Connection, monkeypatch: pytest.MonkeyPatch, preclaimed: bool
) -> None:
    """A failed live lookup leaves the same pause available until a retry takes the claim."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool)
    service = ContinuationService()
    pending = service.load_state(conversation, "alice")
    assert pending is not None
    claimed = service.claim_state(conversation, "alice", call_ids=["c1"]) if preclaimed else None
    actions = [{"call_id": "c1", "decision": "approved", "expires_at": pending["expires_at"]}]
    with monkeypatch.context() as patch:
        patch.setattr(ToolExecutor, "get_tools", Mock(side_effect=RuntimeError("live lookup unavailable")))
        with pytest.raises(RuntimeError, match="live lookup unavailable"):
            StreamProcessor({}, {"sub": "alice"}).resume_from_tool_actions(actions, conversation, claimed_state=claimed)

    assert service.load_state(conversation, "alice") == pending
    resumed = StreamProcessor({}, {"sub": "alice"}).resume_from_tool_actions(actions, conversation)
    with pytest.raises(ResumeInProgressError):
        _resume(conversation)
    run, _ = _execute(resumed)
    run.assert_called_once_with("send_message", body="hello", recipient="private-recipient")


def test_failed_tool_restore_cannot_release_a_newer_claim(db: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stalled tool lookup must leave a retry's claim intact when the old worker wakes up."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool)
    repo = PendingToolStateRepository(db)
    service = ContinuationService()
    first = service.claim_state(conversation, "alice", ["c1"])
    assert repo.revert_stale_resuming(grace_seconds=0) == 1
    retry = service.claim_state(conversation, "alice", ["c1"])
    assert first["id"] == retry["id"]
    assert first["resumed_at"] != retry["resumed_at"]

    monkeypatch.setattr(ToolExecutor, "get_tools", Mock(side_effect=RuntimeError("old lookup failed")))
    with pytest.raises(RuntimeError, match="old lookup failed"):
        StreamProcessor({}, {"sub": "alice"}).resume_from_tool_actions(
            [{"call_id": "c1", "decision": "approved"}], conversation, claimed_state=first,
        )
    assert repo.load_state_any(conversation, "alice") == retry
    assert repo.accept_decisions(retry["id"], retry["resumed_at"], {}, ["c1"])


def test_failed_claim_release_does_not_mask_tool_restore_failure(
    db: Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When cleanup also fails, report the original error and let stale recovery permit a retry."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    conversation = _pause(db, tool)
    with monkeypatch.context() as patch:
        patch.setattr(ToolExecutor, "get_tools", Mock(side_effect=RuntimeError("lookup failed")))
        patch.setattr(ContinuationService, "release_claim", Mock(side_effect=RuntimeError("release failed")))
        with pytest.raises(RuntimeError, match="lookup failed"):
            _resume(conversation)

    assert PendingToolStateRepository(db).revert_stale_resuming(grace_seconds=0) == 1
    run, _ = _execute(_resume(conversation))
    run.assert_called_once()


def test_bad_live_read_does_not_use_hydrated_tool(db: Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Failure of the last database check gives the model an error and no credentials."""
    tool = UserToolsRepository(db).create("alice", "example", actions=[_action()])
    resume = _resume(_pause(db, tool))
    monkeypatch.setattr(ToolExecutor, "get_tools", Mock(side_effect=RuntimeError("live lookup unavailable")))
    run, events = _execute(resume)
    run.assert_not_called()
    assert events[-1]["status"] == "error"
    assert "live lookup" not in str(events)


@pytest.mark.parametrize("change", [None, "account", "sign_in"])
def test_implicit_mcp_account_is_bound_to_approval(db: Connection, change: str | None) -> None:
    """Legacy OAuth tools pick the latest connection for their server, even with no connection id.

    Signing in again writes the same row, and only its new grant id shows the account may differ.
    """
    statement = text(
        "INSERT INTO connector_sessions (user_id, provider, auth_kind, status, account_label, encrypted_credentials) "
        "VALUES ('alice', 'mcp:https://example.test', 'mcp_oauth', 'connected', :label, :blob) RETURNING id"
    )
    first = encrypt_json({"tokens": {"access_token": "first"}, "grant_id": "first"}, "alice")
    connection_id = str(db.execute(statement, {"label": "first", "blob": first}).scalar())
    tool = UserToolsRepository(db).create(
        "alice",
        "mcp_tool",
        actions=[_action()],
        config={"server_url": "https://example.test/mcp", "auth_type": "oauth"},
    )
    conversation = _pause(db, tool)
    assert first not in json.dumps(ContinuationService().load_state(conversation, "alice"), default=str)
    resume = _resume(conversation)

    def reconnect() -> None:
        if change == "sign_in":
            _rewrite(db, connection_id, {"tokens": {"access_token": "second"}, "grant_id": "second"})
            return
        db.execute(text("UPDATE connector_sessions SET updated_at = now() - interval '1 day' WHERE user_id = 'alice'"))
        second = encrypt_json({"tokens": {"access_token": "second"}, "grant_id": "second"}, "alice")
        db.execute(statement, {"label": "second", "blob": second})

    run, _ = _execute(resume, after_pending=reconnect if change else None)
    assert run.call_count == (1 if change is None else 0)


@pytest.mark.parametrize("question", [False, True])
def test_hosted_opt_out_after_a_pause_blocks_the_resume_and_keeps_it_retryable(
    pause_db: Connection, monkeypatch: pytest.MonkeyPatch, question: bool,
) -> None:
    """Rebuild the paused model with the real factory after a provider change."""
    from docsgpt.core.model_registry import ModelRegistry
    from docsgpt.core.settings import settings

    tool = UserToolsRepository(pause_db).create("alice", "example", actions=[_action()])
    conversation = _pause(
        pause_db, tool, question=question, reserve=True, model_id="docsgpt-local", provider="docsgpt",
    )
    pending = ContinuationService().load_state(conversation, "alice")
    client = Mock()
    monkeypatch.setattr("docsgpt.llm.openai.OpenAI", client)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "valid-other-key")
    monkeypatch.setattr(settings, "ENABLE_HOSTED_DOCSGPT", False)
    monkeypatch.setattr(ModelRegistry, "_user_models_for", lambda *_: {})
    ModelRegistry.reset()
    try:
        with pytest.raises(ResumeModelUnavailableError):
            _resume(conversation, question=question)
        client.assert_not_called()
        assert ContinuationService().load_state(conversation, "alice") == pending

        monkeypatch.setattr(settings, "ENABLE_HOSTED_DOCSGPT", True)
        ModelRegistry.reset()
        agent = _resume(conversation, question=question)[0]
        client.assert_called_once()
        assert agent.llm._effective_base_url == "https://oai.arc53.com"
    finally:
        ModelRegistry.reset()


def test_resume_uses_the_enabled_model_for_both_the_handler_and_internal_search(
    pause_db: Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saved provider label cannot change the destination of the paused model or its searches."""
    from docsgpt.core.model_registry import ModelRegistry
    from docsgpt.core.settings import settings

    tool = UserToolsRepository(pause_db).create("alice", "example", actions=[_action()])
    conversation = _pause(pause_db, tool, model_id="deepseek-v4-flash", provider="docsgpt")
    client = Mock()
    monkeypatch.setattr("docsgpt.llm.openai.OpenAI", client)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "opeani")
    monkeypatch.setattr(settings, "ENABLE_HOSTED_DOCSGPT", False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "my-key")
    monkeypatch.setattr(ModelRegistry, "_user_models_for", lambda *_: {})
    ModelRegistry.reset()
    try:
        agent, _, tools, *_ = _resume(conversation)
        client.assert_called_once_with(api_key="my-key", base_url="https://api.deepseek.com/v1")
        assert agent.llm_name == "openai_compatible"
        for config in (agent.retriever_config, tools["internal"]["config"]):
            assert config["model_id"] == "deepseek-v4-flash"
            assert config["llm_name"] == "openai_compatible"
    finally:
        ModelRegistry.reset()
