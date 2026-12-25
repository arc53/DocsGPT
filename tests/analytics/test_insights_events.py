from unittest.mock import MagicMock, patch

import pytest

from docsgpt.analytics.tasks import INSIGHTS_UPDATED, Sweep


def test_publish_insights_updated_deduplicates_and_includes_agent_owner():
    sweep = Sweep(model_version="test-model")
    sweep._agents["agent-1"] = type("FakeAgent", (), {"row": {"user_id": "owner-1"}})()

    sweep._touch("user-a", "agent-1")
    sweep._touch("user-a", "agent-1")
    sweep._touch("user-b", None)

    with patch("docsgpt.events.publisher.publish_user_event") as mock_publish:
        sweep._publish_insights_updated()

    calls = [(c.args, c.kwargs) for c in mock_publish.call_args_list]
    assert calls == [
        (("owner-1", INSIGHTS_UPDATED, {"agent_id": "agent-1"}), {"scope": {"kind": "agent", "id": "agent-1"}}),
        (("user-a", INSIGHTS_UPDATED, {"agent_id": "agent-1"}), {"scope": {"kind": "agent", "id": "agent-1"}}),
        (("user-b", INSIGHTS_UPDATED, {}), {"scope": {}}),
    ]


def test_publish_insights_updated_noop_when_nothing_touched():
    sweep = Sweep(model_version="test-model")
    with patch("docsgpt.events.publisher.publish_user_event") as mock_publish:
        sweep._publish_insights_updated()
    mock_publish.assert_not_called()


def test_publish_insights_updated_runs_even_if_later_step_raises():
    sweep = Sweep(model_version="test-model")

    def boom():
        sweep._touch("user-a", None)
        raise RuntimeError("later pass failed")

    with (
        patch.object(sweep, "pending_pass", side_effect=boom),
        patch.object(sweep, "_publish_insights_updated") as mock_publish,
        pytest.raises(RuntimeError, match="later pass failed"),
    ):
        sweep.run()

    mock_publish.assert_called_once()


def test_touch_resolves_uncached_owner_when_requested():
    sweep = Sweep(model_version="test-model")
    fake_conn = MagicMock()
    fake_agent = type("FakeAgent", (), {"row": {"user_id": "owner-pending"}})()

    cm = MagicMock()
    cm.__enter__.return_value = fake_conn
    cm.__exit__.return_value = False

    with (
        patch("docsgpt.analytics.tasks.db_readonly", return_value=cm),
        patch.object(sweep, "_agent", return_value=fake_agent) as mock_agent,
    ):
        sweep._touch("user-a", "agent-pending", resolve_owner=True)

    mock_agent.assert_called_once_with(fake_conn, "agent-pending")
    assert sweep._touched == {("user-a", "agent-pending"), ("owner-pending", "agent-pending")}
