"""``ToolExecutor.check_pause``: the whole refusal or approval each branch returns, key order included.

These pin every ``headless_denied`` branch and both approval branches (headless and in the app) so a refactor
of the approval code cannot change what the caller or the model reads.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from docsgpt.agents import tool_executor as te
from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.unattended_approvals import TOO_MANY_WAITING

TEAM_KEY_REFUSAL = (
    "This action needs someone to approve it, and nobody can approve it for a call made with a team "
    "agent's API key. Ask the team to run it from the team's chat in DocsGPT instead."
)
NOT_ALLOWLISTED = "This tool requires approval and is not in the run's tool_allowlist."
ARGUMENTS_UNCHECKED = "This call's arguments could not be checked for secrets, so nothing ran. Try again."
DENIED_KEYS = [
    "call_id", "name", "tool_name", "tool_id", "action_name", "llm_name", "arguments",
    "pause_type", "deny_reason", "error_type", "thought_signature",
]
APPROVAL_KEYS = [
    "call_id", "name", "tool_name", "tool_id", "action_name", "llm_name", "arguments",
    "pause_type", "thought_signature", "sent_arguments",
]


def _call(name: str = "send", args: dict | None = None):
    return SimpleNamespace(id="c1", name=name, arguments=json.dumps(args or {"text": "hi"}), thought_signature="sig")


def _tools(tool_name: str = "telegram", *, require_approval: bool = True, client_side: bool = False) -> dict:
    tool = {"id": "tool-a", "name": tool_name, "actions": [{"name": "send", "require_approval": require_approval}]}
    if client_side:
        tool["client_side"] = True
    return {"tool-a": tool}


def _executor(**kwargs) -> ToolExecutor:
    ex = ToolExecutor(**kwargs)
    ex._name_to_tool = {"send": ("tool-a", "send")}
    return ex


def _denied(reason: str, error_type: str = "tool_not_allowed", tool_name: str = "telegram") -> dict:
    return {
        "call_id": "c1",
        "name": "send",
        "tool_name": tool_name,
        "tool_id": "tool-a",
        "action_name": "send",
        "llm_name": "send",
        "arguments": {"text": "hi"},
        "pause_type": "headless_denied",
        "deny_reason": reason,
        "error_type": error_type,
        "thought_signature": "sig",
    }


def _approval(**extra) -> dict:
    return {
        "call_id": "c1",
        "name": "send",
        "tool_name": "telegram",
        "tool_id": "tool-a",
        "action_name": "send",
        "llm_name": "send",
        "arguments": {"text": "hi"},
        "pause_type": "awaiting_approval",
        "thought_signature": "sig",
        # The action declares no parameters, so nothing the model sent would be sent.
        "sent_arguments": {},
        **extra,
    }


def _assert_denied(result: dict, expected: dict) -> None:
    assert result == expected
    assert list(result) == DENIED_KEYS


def _connection(**overrides):
    values = {
        "available": True,
        "writes_allowed": True,
        "delegated": False,
        "connector_name": "GitHub",
        "connector_key": None,
        "paused_for": None,
        "row": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _with_connection(monkeypatch, ex: ToolExecutor, resolved, *, team_denial=None) -> None:
    monkeypatch.setattr(ex, "_resolve_connection", lambda tool_data: resolved)
    monkeypatch.setattr(ex, "_team_connection_denial", lambda r: team_denial)


@pytest.fixture(autouse=True)
def _no_exposed_secrets(monkeypatch):
    monkeypatch.setattr(te.secret_refs, "exposed_values_strict", lambda user: {})


@pytest.fixture
def full_count(monkeypatch):
    """Counts ``tool_requests_full`` reads; ``state['full']`` is what they return."""
    state = {"full": False, "calls": 0}

    def _full(agent_id):
        state["calls"] += 1
        return state["full"]

    monkeypatch.setattr(te.unattended_approvals, "tool_requests_full", _full)
    return state


class TestEarlyRefusals:
    def test_a_client_side_tool_in_a_headless_run(self):
        ex = _executor(headless=True)
        result = ex.check_pause(_tools("client_only", client_side=True), _call(), "MockLLM")
        _assert_denied(
            result,
            _denied("Client-side tools cannot run in headless / scheduled runs.", tool_name="client_only"),
        )

    def test_a_team_connection_refusal(self, monkeypatch):
        ex = _executor()
        _with_connection(monkeypatch, ex, _connection(), team_denial=("team_connection_outside", "Not yours."))
        _assert_denied(ex.check_pause(_tools(), _call(), "MockLLM"), _denied("Not yours.", "team_connection_outside"))

    @pytest.mark.parametrize("kwargs", [{"headless": True}, {"external_caller": True}])
    def test_a_connection_that_needs_signing_in(self, monkeypatch, kwargs):
        ex = _executor(**kwargs)
        _with_connection(monkeypatch, ex, _connection(available=False))
        _assert_denied(
            ex.check_pause(_tools(), _call(), "MockLLM"),
            _denied("GitHub needs to be connected before this tool can run.", "connection_required"),
        )

    def test_a_connection_that_needs_signing_in_without_a_name(self, monkeypatch):
        ex = _executor(headless=True)
        _with_connection(monkeypatch, ex, _connection(available=False, connector_name=None))
        _assert_denied(
            ex.check_pause(_tools(), _call(), "MockLLM"),
            _denied("This service needs to be connected before this tool can run.", "connection_required"),
        )

    @pytest.mark.parametrize("name, said", [("GitHub", "GitHub"), (None, "this service")])
    def test_writes_turned_off_by_an_admin(self, monkeypatch, name, said):
        ex = _executor()
        _with_connection(monkeypatch, ex, _connection(writes_allowed=False, connector_name=name))
        _assert_denied(
            ex.check_pause(_tools(), _call(), "MockLLM"),
            _denied(f"An admin turned off changes through {said}. It can only look things up."),
        )

    @pytest.mark.parametrize(
        "kwargs, route",
        [({"external_caller": True}, "for API or widget callers"), ({"public_link_caller": True}, "from its public link")],
    )
    @pytest.mark.parametrize(
        "resolved, target",
        [(_connection(), "the owner's GitHub account"), (None, "the owner's credentials")],
    )
    def test_a_write_on_the_owners_credentials(self, monkeypatch, kwargs, route, resolved, target):
        ex = _executor(**kwargs)
        _with_connection(monkeypatch, ex, resolved)
        monkeypatch.setattr(ex, "_on_owner_credentials", lambda *a, **k: True)
        _assert_denied(
            ex.check_pause(_tools(require_approval=False), _call(), "MockLLM"),
            _denied(
                f"This agent can't take this action with {target} {route}. "
                "The owner can allow it in the agent's Access details."
            ),
        )

    def test_an_allowlisted_write_on_the_owners_credentials_runs(self, monkeypatch):
        ex = _executor(external_caller=True, api_write_allowlist=["tool-a:send"])
        _with_connection(monkeypatch, ex, None)
        monkeypatch.setattr(ex, "_on_owner_credentials", lambda *a, **k: True)
        assert ex.check_pause(_tools(), _call(), "MockLLM") is None

    def test_a_call_that_cannot_take_a_secret(self, monkeypatch):
        ex = _executor()
        monkeypatch.setattr(te.secret_refs, "plan", lambda *a: SimpleNamespace(refusal="No secrets here.", refs=()))
        _assert_denied(ex.check_pause(_tools(require_approval=False), _call(), "MockLLM"), _denied("No secrets here."))


class TestUncheckedArguments:
    """The secrets the user showed the assistant could not be read: the call is refused, never asked about with ``{}``."""

    @pytest.fixture(autouse=True)
    def _lookup_fails(self, monkeypatch):
        def _broken(user):
            raise te.secret_refs.RedactionUnavailable("db down")

        monkeypatch.setattr(te.secret_refs, "exposed_values_strict", _broken)

    @pytest.mark.parametrize("kwargs", [{}, {"headless": True}, {"external_caller": True}])
    @pytest.mark.parametrize("require_approval", [True, False])
    def test_the_call_is_refused_with_its_arguments_withheld(self, kwargs, require_approval, full_count):
        ex = _executor(user="alice", **kwargs)
        ex.asks_for_approval = True
        _assert_denied(
            ex.check_pause(_tools(require_approval=require_approval), _call(), "MockLLM"),
            {**_denied(ARGUMENTS_UNCHECKED, "arguments_unchecked"), "arguments": {}},
        )
        assert full_count["calls"] == 0


class TestHeadlessApproval:
    def test_not_allowlisted_and_not_asking(self, full_count):
        ex = _executor(headless=True)
        _assert_denied(ex.check_pause(_tools(), _call(), "MockLLM"), _denied(NOT_ALLOWLISTED))
        assert full_count["calls"] == 0

    def test_allowlisted_runs(self, full_count):
        ex = _executor(headless=True, tool_allowlist=["tool-a"])
        ex.asks_for_approval = True
        assert ex.check_pause(_tools(), _call(), "MockLLM") is None
        assert full_count["calls"] == 0

    def test_a_denylist_forced_prompt_ignores_the_allowlist(self, monkeypatch, full_count):
        ex = _executor(headless=True, tool_allowlist=["tool-a"])
        monkeypatch.setattr(ex, "_remote_device_requires_approval", lambda *a: (True, True))
        _assert_denied(
            ex.check_pause(_tools("remote_device"), _call(), "MockLLM"),
            _denied(NOT_ALLOWLISTED, tool_name="remote_device"),
        )
        assert full_count["calls"] == 0

    def test_asking_under_the_cap_waits(self, full_count):
        ex = _executor(headless=True)
        ex.asks_for_approval = True
        result = ex.check_pause(_tools(), _call(), "MockLLM")
        assert result == _approval()
        assert list(result) == APPROVAL_KEYS
        assert full_count["calls"] == 1

    def test_asking_at_the_cap_is_refused(self, full_count):
        full_count["full"] = True
        ex = _executor(headless=True)
        ex.asks_for_approval = True
        _assert_denied(ex.check_pause(_tools(), _call(), "MockLLM"), _denied(TOO_MANY_WAITING))
        assert full_count["calls"] == 1

    def test_a_secret_call_is_not_asked(self, monkeypatch, full_count):
        ex = _executor(headless=True)
        ex.asks_for_approval = True
        monkeypatch.setattr(te.secret_refs, "plan", lambda *a: SimpleNamespace(refusal=None, refs=("ref-1",)))
        _assert_denied(ex.check_pause(_tools(require_approval=False), _call(), "MockLLM"), _denied(NOT_ALLOWLISTED))
        assert full_count["calls"] == 0


class TestInteractiveApproval:
    TEAM_KEY = "__team__5b0e0000-0000-0000-0000-000000000000"

    def test_a_person_gets_the_card(self, full_count):
        ex = _executor(user="alice")
        ex.asks_for_approval = True
        result = ex.check_pause(_tools(), _call(), "MockLLM")
        assert result == _approval()
        assert list(result) == APPROVAL_KEYS
        assert full_count["calls"] == 0

    def test_a_call_the_model_sent_empty_keeps_its_empty_arguments(self, full_count):
        # A lookup that worked and found nothing shown passes the arguments on as they are, ``{}`` included.
        ex = _executor(user="alice")
        ex.asks_for_approval = True
        call = SimpleNamespace(id="c1", name="send", arguments="{}", thought_signature="sig")
        expected = _approval(arguments={})
        del expected["sent_arguments"]  # what is sent is what the model sent
        assert ex.check_pause(_tools(), call, "MockLLM") == expected

    def test_a_person_gets_the_card_with_the_secrets_it_fills_in(self, monkeypatch, full_count):
        ex = _executor()
        monkeypatch.setattr(te.secret_refs, "plan", lambda *a: SimpleNamespace(refusal=None, refs=("ref-1",)))
        assert ex.check_pause(_tools(require_approval=False), _call(), "MockLLM") == _approval(secret_refs=["ref-1"])
        assert full_count["calls"] == 0

    def test_a_team_key_not_asking_is_refused(self, full_count):
        ex = _executor(user=self.TEAM_KEY)
        _assert_denied(ex.check_pause(_tools(), _call(), "MockLLM"), _denied(TEAM_KEY_REFUSAL))
        assert full_count["calls"] == 0

    def test_a_team_key_asking_under_the_cap_waits(self, full_count):
        ex = _executor(user=self.TEAM_KEY)
        ex.asks_for_approval = True
        assert ex.check_pause(_tools(), _call(), "MockLLM") == _approval()
        assert full_count["calls"] == 1

    def test_a_team_key_asking_at_the_cap_is_refused(self, full_count):
        full_count["full"] = True
        ex = _executor(user=self.TEAM_KEY)
        ex.asks_for_approval = True
        _assert_denied(ex.check_pause(_tools(), _call(), "MockLLM"), _denied(TOO_MANY_WAITING))
        assert full_count["calls"] == 1

    def test_a_team_key_secret_call_is_refused(self, monkeypatch, full_count):
        ex = _executor(user=self.TEAM_KEY)
        ex.asks_for_approval = True
        monkeypatch.setattr(te.secret_refs, "plan", lambda *a: SimpleNamespace(refusal=None, refs=("ref-1",)))
        _assert_denied(ex.check_pause(_tools(require_approval=False), _call(), "MockLLM"), _denied(TEAM_KEY_REFUSAL))
        assert full_count["calls"] == 0
