from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from docsgpt.analytics.tasks import INSIGHTS_UPDATED, Sweep


def test_publish_insights_updated_deduplicates_and_includes_authorized_agent_readers():
    sweep = Sweep(model_version="test-model")
    sweep._touch("user-a", "agent-1")
    sweep._touch("user-a", "agent-1")
    sweep._touch("user-b", None)

    with (
        patch.object(sweep, "_resolve_agent_recipients", return_value=["owner-1", "editor-2", "user-a"]),
        patch("docsgpt.events.publisher.publish_user_event") as mock_publish,
    ):
        sweep._publish_insights_updated()

    calls = [(c.args, c.kwargs) for c in mock_publish.call_args_list]
    assert calls == [
        (("editor-2", INSIGHTS_UPDATED, {"agent_id": "agent-1"}), {"scope": {"kind": "agent", "id": "agent-1"}}),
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


def test_resolve_agent_recipients_guards_lookup_failures():
    sweep = Sweep(model_version="test-model")
    with patch("docsgpt.analytics.tasks.db_readonly", side_effect=RuntimeError("db down")):
        assert sweep._resolve_agent_recipients("agent-1") == []


def test_resolve_agent_recipients_retries_transient_failure():
    sweep = Sweep(model_version="test-model")
    fake_conn = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = fake_conn
    cm.__exit__.return_value = False
    fake_repo = MagicMock()
    fake_repo.get_by_id.return_value = {"id": "agent-1", "user_id": "__team__t1"}

    with (
        patch("docsgpt.analytics.tasks.db_readonly", side_effect=[RuntimeError("transient"), cm]),
        patch("docsgpt.analytics.tasks.AgentsRepository", return_value=fake_repo),
        patch("docsgpt.analytics.digest.editor_ids", return_value=["owner-1", "editor-1"]),
    ):
        assert sweep._resolve_agent_recipients("agent-1") == ["owner-1", "editor-1"]


def test_pending_pass_touches_outcome_deletion():
    sweep = Sweep(model_version="test-model")
    fake_conn = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = fake_conn
    cm.__exit__.return_value = False
    fake_repo = MagicMock()
    fake_repo.pending_resolutions.side_effect = [
        [{"conversation_id": "c-1", "user_id": "user-a", "agent_id": "agent-team"}],
        [],
    ]

    with (
        patch("docsgpt.analytics.tasks.db_readonly", return_value=cm),
        patch("docsgpt.analytics.tasks.db_session", return_value=cm),
        patch("docsgpt.analytics.tasks.ConversationLabelsRepository", return_value=fake_repo),
        patch.object(sweep, "_load", return_value=[]),
        patch.object(sweep, "_conversation_rows", return_value=[]),
        patch.object(sweep, "_release"),
    ):
        sweep.pending_pass()

    fake_repo.delete_outcome.assert_called_once_with("c-1")
    assert sweep._touched == {("user-a", "agent-team")}
    assert sweep._touched_agents == {"agent-team"}


def test_write_does_not_touch_rolled_back_group():
    sweep = Sweep(model_version="test-model")
    fake_conn = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = fake_conn
    cm.__exit__.side_effect = IntegrityError("stmt", {}, Exception("commit failed"))
    rows = [{"conversation_id": "c-1", "user_id": "user-a", "agent_id": "agent-1", "label": "topic", "message_id": "m-1"}]

    with (
        patch("docsgpt.analytics.tasks.db_session", return_value=cm),
        patch.object(sweep, "_write_group", return_value=("user-a", "agent-1")),
    ):
        sweep._write(rows, conversation_level=False)

    assert sweep._touched == set()
    assert sweep._touched_agents == set()


def test_pending_pass_does_not_touch_rolled_back_deletion():
    sweep = Sweep(model_version="test-model")
    fake_conn = MagicMock()
    read_cm = MagicMock()
    read_cm.__enter__.return_value = fake_conn
    read_cm.__exit__.return_value = False
    write_cm = MagicMock()
    write_cm.__enter__.return_value = fake_conn
    write_cm.__exit__.side_effect = IntegrityError("stmt", {}, Exception("commit failed"))
    fake_repo = MagicMock()
    fake_repo.pending_resolutions.side_effect = [
        [{"conversation_id": "c-1", "user_id": "user-a", "agent_id": "agent-team"}],
        [],
    ]

    with (
        patch("docsgpt.analytics.tasks.db_readonly", return_value=read_cm),
        patch("docsgpt.analytics.tasks.db_session", return_value=write_cm),
        patch("docsgpt.analytics.tasks.ConversationLabelsRepository", return_value=fake_repo),
        patch.object(sweep, "_load", return_value=[]),
        patch.object(sweep, "_conversation_rows", return_value=[]),
        patch.object(sweep, "_release"),
    ):
        sweep.pending_pass()

    assert sweep._touched == set()
    assert sweep._touched_agents == set()


def test_write_touches_committed_group():
    sweep = Sweep(model_version="test-model")
    fake_conn = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = fake_conn
    cm.__exit__.return_value = False
    rows = [{"conversation_id": "c-1", "user_id": "user-a", "agent_id": "agent-1", "label": "topic", "message_id": "m-1"}]

    with (
        patch("docsgpt.analytics.tasks.db_session", return_value=cm),
        patch.object(sweep, "_write_group", return_value=("user-a", "agent-1")),
        patch.object(sweep, "_written"),
    ):
        sweep._write(rows, conversation_level=False)

    assert sweep._touched == {("user-a", "agent-1")}
    assert sweep._touched_agents == {"agent-1"}
