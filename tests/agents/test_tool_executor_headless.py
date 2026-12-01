"""Headless mode + tool allowlist enforcement on ToolExecutor.check_pause."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from docsgpt.agents.tool_executor import ToolExecutor


@pytest.fixture(autouse=True)
def _no_exposed_secrets(monkeypatch):
    # No database here: the user showed the assistant no secrets (a failed lookup would refuse the call).
    monkeypatch.setattr("docsgpt.monitors.secret_refs.exposed_values_strict", lambda user: {})


def _call(name: str, args: dict | None = None, call_id: str = "c1"):
    import json
    return SimpleNamespace(
        id=call_id,
        name=name,
        arguments=json.dumps(args or {}),
        thought_signature=None,
    )


def _executor(*, headless=False, allowlist=None):
    ex = ToolExecutor(headless=headless, tool_allowlist=allowlist or [])
    ex._name_to_tool = {
        "send": ("tool-a", "send"),
        "freecall": ("tool-b", "freecall"),
        "client_only": ("ct0", "client_only"),
    }
    return ex


def _tools_dict():
    return {
        "tool-a": {
            "id": "tool-a",
            "name": "telegram",
            "actions": [
                {"name": "send", "require_approval": True},
            ],
        },
        "tool-b": {
            "id": "tool-b",
            "name": "noop",
            "actions": [
                {"name": "freecall", "require_approval": False},
            ],
        },
        "ct0": {
            "name": "client_only",
            "client_side": True,
            "actions": [
                {"name": "client_only"},
            ],
        },
    }


class TestHeadlessApproval:
    def test_denied_when_not_in_allowlist(self):
        ex = _executor(headless=True, allowlist=[])
        result = ex.check_pause(_tools_dict(), _call("send"), "MockLLM")
        assert result is not None
        assert result["pause_type"] == "headless_denied"
        assert result["error_type"] == "tool_not_allowed"

    def test_allowed_when_in_allowlist(self):
        ex = _executor(headless=True, allowlist=["tool-a"])
        assert ex.check_pause(_tools_dict(), _call("send"), "MockLLM") is None

    def test_non_approval_tool_runs_freely(self):
        ex = _executor(headless=True, allowlist=[])
        assert ex.check_pause(_tools_dict(), _call("freecall"), "MockLLM") is None


class TestHeadlessClientSide:
    def test_client_side_always_denied_in_headless(self):
        # Client-side ignores the allowlist; no headless answer is possible.
        ex = _executor(headless=True, allowlist=["ct0"])
        result = ex.check_pause(_tools_dict(), _call("client_only"), "MockLLM")
        assert result is not None
        assert result["pause_type"] == "headless_denied"


class TestNormalModeUnchanged:
    def test_approval_still_pauses_without_headless(self):
        ex = _executor(headless=False)
        result = ex.check_pause(_tools_dict(), _call("send"), "MockLLM")
        assert result["pause_type"] == "awaiting_approval"

    def test_client_side_still_pauses_without_headless(self):
        ex = _executor(headless=False)
        result = ex.check_pause(_tools_dict(), _call("client_only"), "MockLLM")
        assert result["pause_type"] == "requires_client_execution"


# ---------------------------------------------------------------------------
# Scheduler exclusion in headless runs — chat-only tool must not appear in
# the toolset when a scheduled / webhook LLM runs, else it could re-schedule.
# ---------------------------------------------------------------------------
class TestHeadlessSchedulerExclusion:
    def test_synthesized_default_tools_drops_scheduler_in_headless(self):
        from docsgpt.agents.default_tools import (
            loaded_default_tools,
            synthesized_default_tools,
        )

        # Sanity: scheduler is on for normal chats…
        names_chat = {r["name"] for r in synthesized_default_tools(None)}
        if "scheduler" in loaded_default_tools():
            assert "scheduler" in names_chat
        # …and silently absent for headless runs.
        names_headless = {
            r["name"]
            for r in synthesized_default_tools(None, headless=True)
        }
        assert "scheduler" not in names_headless

    def test_get_user_tools_filters_scheduler_when_headless(
        self, monkeypatch,
    ):
        from docsgpt.agents import tool_executor as te_module
        from docsgpt.agents.default_tools import (
            default_tool_id,
            loaded_default_tools,
        )

        if "scheduler" not in loaded_default_tools():
            import pytest as _pytest  # local alias to keep top-of-module noise low
            _pytest.skip("scheduler not loaded in this env")

        # Stub the DB layer: no explicit user_tools so the synthesized
        # defaults are the only ``scheduler`` source — that path is what
        # this test pins.
        from contextlib import contextmanager

        @contextmanager
        def _fake_readonly():
            yield object()

        monkeypatch.setattr(te_module, "db_readonly", _fake_readonly)
        monkeypatch.setattr(
            te_module, "UserToolsRepository",
            lambda _c: type("R", (), {
                "list_active_for_user": lambda _self, _u: [],
            })(),
        )
        monkeypatch.setattr(
            te_module, "UsersRepository",
            lambda _c: type("R", (), {
                "get": lambda _self, _u: None,
            })(),
        )
        # No team tools switched into chats either.
        monkeypatch.setattr(
            te_module.ToolExecutor, "_shared_in_chat_tools",
            staticmethod(lambda _conn, _user: []),
        )

        sched_id = default_tool_id("scheduler")

        ex_chat = te_module.ToolExecutor(headless=False)
        tools_chat = ex_chat._get_user_tools("u-test")
        assert sched_id in tools_chat

        ex_headless = te_module.ToolExecutor(headless=True)
        tools_headless = ex_headless._get_user_tools("u-test")
        assert sched_id not in tools_headless

    def test_get_tools_by_api_key_drops_scheduler_when_headless(
        self, monkeypatch,
    ):
        """An agent-bound headless run (e.g. webhook) skips scheduler even if
        the author added the synthetic id to ``agents.tools``."""
        from docsgpt.agents import tool_executor as te_module
        from docsgpt.agents.default_tools import default_tool_id

        sched_id = default_tool_id("scheduler")
        from contextlib import contextmanager

        @contextmanager
        def _fake_readonly():
            yield object()

        class _AgentsRepo:
            def __init__(self, _conn):
                pass

            def find_by_key(self, _k):
                return {"user_id": "u1", "tools": [sched_id]}

        class _UTRepo:
            def __init__(self, _conn):
                pass

            def get_any(self, _t, _u):
                return None

        monkeypatch.setattr(te_module, "db_readonly", _fake_readonly)
        monkeypatch.setattr(te_module, "AgentsRepository", _AgentsRepo)
        monkeypatch.setattr(te_module, "UserToolsRepository", _UTRepo)

        ex_normal = te_module.ToolExecutor(
            user_api_key="k", headless=False, agent_id="a",
        )
        tools_normal = ex_normal._get_tools_by_api_key("k")
        assert sched_id in tools_normal

        ex_headless = te_module.ToolExecutor(
            user_api_key="k", headless=True, agent_id="a",
        )
        tools_headless = ex_headless._get_tools_by_api_key("k")
        assert sched_id not in tools_headless


class TestTeamPrincipalCaller:
    """A team agent's API key runs as the team itself: nobody can be asked.

    The call is refused with a reason the caller reads (the model answers
    with it), so no pause is saved under the team where nobody would see it.
    """

    TEAM_ID = "3f1d2c4b-5a69-4e7f-8a1b-2c3d4e5f6a7b"

    def _team_executor(self, **kwargs):
        from docsgpt.workspaces.principal import principal_id

        ex = ToolExecutor(user=principal_id(self.TEAM_ID), **kwargs)
        ex._name_to_tool = {
            "send": ("tool-a", "send"),
            "freecall": ("tool-b", "freecall"),
            "client_only": ("ct0", "client_only"),
        }
        return ex

    def test_an_approval_is_refused_not_paused(self):
        ex = self._team_executor(external_caller=True)
        result = ex.check_pause(_tools_dict(), _call("send"), "MockLLM")
        assert result["pause_type"] == "headless_denied"
        assert result["error_type"] == "tool_not_allowed"
        assert "team agent's API key" in result["deny_reason"]
        assert result["call_id"] == "c1"

    def test_a_tool_without_approval_still_runs(self):
        ex = self._team_executor(external_caller=True)
        assert ex.check_pause(_tools_dict(), _call("freecall"), "MockLLM") is None

    def test_a_client_tool_is_still_the_callers(self):
        ex = self._team_executor(external_caller=True)
        result = ex.check_pause(_tools_dict(), _call("client_only"), "MockLLM")
        assert result["pause_type"] == "requires_client_execution"

    def test_a_person_still_gets_the_approval(self):
        ex = ToolExecutor(user="alice", external_caller=True)
        ex._name_to_tool = {"send": ("tool-a", "send")}
        result = ex.check_pause(_tools_dict(), _call("send"), "MockLLM")
        assert result["pause_type"] == "awaiting_approval"


class TestAskingForApproval:
    """With the agent's ``unattended_approvals`` on ``ask`` the gated call pauses instead of being denied."""

    def test_a_headless_gated_call_waits_for_approval(self):
        ex = _executor(headless=True, allowlist=[])
        ex.asks_for_approval = True
        result = ex.check_pause(_tools_dict(), _call("send", {"text": "hi"}), "MockLLM")
        assert result["pause_type"] == "awaiting_approval"
        assert result["tool_id"] == "tool-a" and result["action_name"] == "send"
        assert result["arguments"] == {"text": "hi"}

    def test_a_ticked_tool_still_runs_unasked(self):
        ex = _executor(headless=True, allowlist=["tool-a"])
        ex.asks_for_approval = True
        assert ex.check_pause(_tools_dict(), _call("send"), "MockLLM") is None

    def test_a_client_side_tool_is_still_denied(self):
        ex = _executor(headless=True)
        ex.asks_for_approval = True
        assert ex.check_pause(_tools_dict(), _call("client_only"), "MockLLM")["pause_type"] == "headless_denied"

    def test_off_by_default(self):
        assert _executor(headless=True).asks_for_approval is False

    def test_a_team_agents_key_asks_instead_of_refusing(self):
        ex = _executor(headless=False)
        ex.user = "__team__5b0e0000-0000-0000-0000-000000000000"
        refused = ex.check_pause(_tools_dict(), _call("send"), "MockLLM")
        assert refused["pause_type"] == "headless_denied"
        ex.asks_for_approval = True
        assert ex.check_pause(_tools_dict(), _call("send"), "MockLLM")["pause_type"] == "awaiting_approval"


class TestAskingAtTheCap:
    """Past the cap of an agent's open tool requests a gated call is refused as with the setting off."""

    AGENT = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

    def _asking(self, ex):
        ex.asks_for_approval = True
        ex.agent_id = self.AGENT
        return ex

    def test_a_headless_call_is_refused_with_a_reason_the_caller_reads(self, monkeypatch):
        from docsgpt.agents import unattended_approvals as ua

        counted = []
        monkeypatch.setattr(ua, "tool_requests_full", lambda agent_id: counted.append(agent_id) or True)
        ex = self._asking(_executor(headless=True, allowlist=[]))
        result = ex.check_pause(_tools_dict(), _call("send"), "MockLLM")
        assert result["pause_type"] == "headless_denied"
        assert result["error_type"] == "tool_not_allowed"
        assert result["deny_reason"] == ua.TOO_MANY_WAITING
        assert counted == [self.AGENT]

    def test_a_team_key_call_is_refused_with_a_reason_the_caller_reads(self, monkeypatch):
        from docsgpt.agents import unattended_approvals as ua

        monkeypatch.setattr(ua, "tool_requests_full", lambda agent_id: True)
        ex = self._asking(_executor(headless=False))
        ex.user = "__team__5b0e0000-0000-0000-0000-000000000000"
        result = ex.check_pause(_tools_dict(), _call("send"), "MockLLM")
        assert result["pause_type"] == "headless_denied"
        assert result["deny_reason"] == ua.TOO_MANY_WAITING

    def test_under_the_cap_the_call_still_waits(self, monkeypatch):
        from docsgpt.agents import unattended_approvals as ua

        monkeypatch.setattr(ua, "tool_requests_full", lambda agent_id: False)
        ex = self._asking(_executor(headless=True, allowlist=[]))
        assert ex.check_pause(_tools_dict(), _call("send"), "MockLLM")["pause_type"] == "awaiting_approval"

    def test_a_ticked_tool_is_never_counted(self, monkeypatch):
        from docsgpt.agents import unattended_approvals as ua

        def _never(agent_id):
            raise AssertionError("counted")

        monkeypatch.setattr(ua, "tool_requests_full", _never)
        ex = self._asking(_executor(headless=True, allowlist=["tool-a"]))
        assert ex.check_pause(_tools_dict(), _call("send"), "MockLLM") is None
