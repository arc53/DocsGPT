from unittest.mock import patch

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
