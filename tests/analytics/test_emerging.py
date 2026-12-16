"""What Insights shows of new and changing topics, the weekly summary built from it, and the two routes."""

from __future__ import annotations

import contextlib
import datetime
import json
import uuid
from unittest.mock import patch

import pytest
from flask import Flask
from sqlalchemy import Connection, text

from docsgpt.analytics import digest, emerging, schema, tasks, topics
from docsgpt.analytics.config import AnalyticsConfig
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.discovered_topics import DiscoveredTopicsRepository
from docsgpt.storage.db.repositories.folders import FolderItemsRepository
from tests.analytics.test_topic_sources import _folder, _source

pytestmark = pytest.mark.unit

NOW = datetime.datetime(2026, 12, 9, 12, 0, tzinfo=datetime.timezone.utc)
MODEL = "fake-model"


@pytest.fixture
def on(monkeypatch):
    """Analytics and discovery on, with the fake model's name."""
    monkeypatch.setattr(tasks, "enabled", lambda: True)
    monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MODEL", MODEL)
    monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MIN_CONVERSATIONS", 3)
    monkeypatch.setattr(settings, "ANALYTICS_TREND_WEEKS", 4)
    monkeypatch.setattr(settings, "ANALYTICS_TREND_MIN_QUESTIONS", 5)


def _agent(conn, owner="owner", **analytics):
    return AgentsRepository(conn).create(owner, "Docs bot", "published", key=f"k-{uuid.uuid4().hex[:10]}",
                                         config={"analytics": analytics} if analytics else {})


def _message(conn, agent_id, prompt="How do I install it?", when=NOW):
    cid = conn.execute(text(
        "INSERT INTO conversations (user_id, name, agent_id) VALUES ('owner', 'c', CAST(:a AS uuid)) RETURNING id"
    ), {"a": agent_id}).scalar()
    mid = conn.execute(text(
        "INSERT INTO conversation_messages (conversation_id, user_id, position, prompt, response, timestamp) "
        "VALUES (:c, 'owner', 0, :p, 'a', :t) RETURNING id"
    ), {"c": cid, "p": prompt, "t": when}).scalar()
    return str(cid), str(mid)


def _label(conn, agent_id, cid, mid, label, probabilities, when):
    conn.execute(text(
        """
        INSERT INTO conversation_labels (conversation_id, message_id, user_id, agent_id, level, label, probabilities,
                                         derived, schema_hash, model_version, occurred_at)
        VALUES (CAST(:c AS uuid), CAST(:m AS uuid), 'owner', CAST(:a AS uuid), 'turn', :label, CAST(:p AS jsonb),
                true, :h, 'v', :t)
        """
    ), {"c": cid, "m": mid, "a": agent_id, "label": label, "p": json.dumps(probabilities),
        "h": schema.SCHEMA_HASH, "t": when})


def _weeks_ago(n: int, hours: int = 1) -> datetime.datetime:
    return NOW - datetime.timedelta(days=7 * n, hours=hours)


class TestHistoryWeeks:
    def test_counts_whole_weeks_before_the_current_one(self):
        assert emerging.history_weeks(None, NOW, 8) == 0
        assert emerging.history_weeks(NOW - datetime.timedelta(days=3), NOW, 8) == 0
        assert emerging.history_weeks(NOW - datetime.timedelta(days=22), NOW, 8) == 2
        assert emerging.history_weeks(NOW - datetime.timedelta(days=400), NOW, 8) == 8


def _own(*names):
    """The agent's own topics, as its settings store them."""
    return [{"id": f"topic{i:04d}", "name": name} for i, name in enumerate(names)]


class TestOwnerTopicTrends:
    def test_a_topic_that_jumps_this_week_is_rising_and_none_of_these_is_left_out(self, pg_conn, on):
        agent = _agent(pg_conn, topics=_own("install", "auth"))
        aid = str(agent["id"])
        for week, n in ((5, 1), (4, 6), (3, 6), (2, 5), (1, 6), (0, 20)):
            for _ in range(n):
                cid, mid = _message(pg_conn, aid, when=_weeks_ago(week))
                _label(pg_conn, aid, cid, mid, "topic_effective",
                       {"install": 0.9, schema.NONE_OPTION: 0.1}, _weeks_ago(week))
        trends_ = emerging.owner_topic_trends(pg_conn, agent, NOW)
        assert set(trends_) == {"install"}
        install = trends_["install"]
        assert install["trend"] == "rising"
        assert install["questions"] == pytest.approx(18.0)
        assert len(install["history"]) == 4 and install["change"] > 2

    def _weekly(self, conn, aid, weeks, probabilities, n=12):
        for week in weeks:
            for _ in range(n):
                cid, mid = _message(conn, aid, when=_weeks_ago(week))
                _label(conn, aid, cid, mid, "topic_effective", probabilities, _weeks_ago(week))

    def test_summary_reports_an_offered_topic_rising_from_zero(self, pg_conn: Connection, on: None) -> None:
        """Two full weeks offered with no matches give a count in the summary and no percentage."""
        agent = _agent(pg_conn, topics=_own("Billing", "Auth"))
        aid = str(agent["id"])
        self._weekly(pg_conn, aid, (3, 2, 1), {"Billing": 0.0, "Auth": 0.0, schema.NONE_OPTION: 1.0}, n=1)
        self._weekly(pg_conn, aid, (0,), {"Billing": 1.0, "Auth": 0.0, schema.NONE_OPTION: 0.0}, n=12)

        billing = emerging.owner_topic_trends(pg_conn, agent, NOW)["Billing"]
        assert billing["history"] == [0.0, 0.0]
        assert billing["trend"] == "rising" and billing["change"] is None
        assert digest.summary(pg_conn, agent, NOW) == ("↑ Billing 12", f"/agents/manage/insights/{aid}")

    def test_a_renamed_topic_is_compared_only_with_the_weeks_it_was_offered(self, pg_conn, on):
        """12 questions a week throughout; ``Code`` became ``API`` late in week 3."""
        agent = _agent(pg_conn, topics=_own("API", "Other"))
        aid = str(agent["id"])
        self._weekly(pg_conn, aid, (6, 5, 4), {"Code": 1.0, "Other": 0.0, schema.NONE_OPTION: 0.0})
        self._weekly(pg_conn, aid, (3, 2, 1, 0), {"API": 1.0, "Other": 0.0, schema.NONE_OPTION: 0.0})

        trends_ = emerging.owner_topic_trends(pg_conn, agent, NOW)

        # ``Code`` is no longer offered: no -100%. ``API`` reads weeks 1 and 2: not week 3, which it had only the
        # end of, nor the weeks before it.
        assert set(trends_) == {"API", "Other"}
        api = trends_["API"]
        assert api["history"] == [pytest.approx(12.0), pytest.approx(12.0)]
        assert api["trend"] == "steady" and api["change"] == pytest.approx(0.0)

    def test_weeks_a_topic_was_not_offered_are_left_out_of_its_history(self, pg_conn, on):
        agent = _agent(pg_conn, topics=_own("Billing", "Other"))
        aid = str(agent["id"])
        self._weekly(pg_conn, aid, (5, 4), {"Billing": 0.5, "Other": 0.5})
        self._weekly(pg_conn, aid, (3, 2), {"Other": 1.0})  # Billing taken out of the list for two weeks
        self._weekly(pg_conn, aid, (1, 0), {"Billing": 0.5, "Other": 0.5})

        billing = emerging.owner_topic_trends(pg_conn, agent, NOW)["Billing"]

        assert billing["history"] == [pytest.approx(6.0)] * 2  # weeks 1 and 4 of the 4 a trend reads
        assert billing["trend"] == "steady" and billing["change"] == pytest.approx(0.0)

    def test_a_topic_removed_from_the_settings_has_no_trend_before_new_questions_come(self, pg_conn, on):
        """The owner renamed ``Code`` to ``API`` today and nobody has asked since: the labels still name ``Code``."""
        agent = _agent(pg_conn, topics=_own("API", "Other"))
        aid = str(agent["id"])
        self._weekly(pg_conn, aid, (5, 4, 3, 2, 1), {"Code": 0.5, "Other": 0.5}, n=100)

        trends_ = emerging.owner_topic_trends(pg_conn, agent, NOW)

        assert "Code" not in trends_
        assert trends_["Other"]["trend"] == "falling"  # it is still offered, and nobody asked this week

    def test_without_its_settings_the_latest_labels_name_the_topics(self, pg_conn, on, monkeypatch):
        agent = _agent(pg_conn, topics=_own("API", "Other"))
        aid = str(agent["id"])
        self._weekly(pg_conn, aid, (2, 1, 0), {"Code": 0.5, "Other": 0.5})

        def broken(conn, row, config):
            raise RuntimeError("source structure unreadable")

        monkeypatch.setattr(emerging.topics, "options", broken)
        assert set(emerging.owner_topic_trends(pg_conn, agent, NOW)) == {"Code", "Other"}


@pytest.mark.usefixtures("requires_pgvector")
class TestDiscovered:
    def _topic(self, conn, aid, conversations=5, first_seen=None, name="Install trouble"):
        repo = DiscoveredTopicsRepository(conn)
        (tid,) = repo.save_grouping(aid, MODEL, [{"id": None, "centroid": [1.0, 0.0], "questions": conversations,
                                                  "conversations": conversations}], first_seen or NOW, conversations)
        if name:
            repo.set_name(tid, name, "Installing on servers.")
        return tid

    def _questions(self, conn, aid, tid, weeks, prompt="install fails", answered=None):
        repo = DiscoveredTopicsRepository(conn)
        for week, n in weeks:
            for _ in range(n):
                cid, mid = _message(conn, aid, prompt, when=_weeks_ago(week))
                repo.add_questions(MODEL, [{"message_id": mid, "conversation_id": cid, "agent_id": aid,
                                            "occurred_at": _weeks_ago(week), "embedding": [1.0, 0.0],
                                            "topic_id": tid, "similarity": 0.9, "prompt": prompt}])
                if answered is not None:
                    _label(conn, aid, cid, mid, "answer_status", answered, _weeks_ago(week))

    def test_statuses_rates_and_the_privacy_floor(self, pg_conn, on):
        agent = _agent(pg_conn)
        aid = str(agent["id"])
        old = self._topic(pg_conn, aid, first_seen=_weeks_ago(5))
        self._questions(pg_conn, aid, old, [(5, 1), (4, 5), (3, 6), (2, 5), (1, 5), (0, 22)],
                        answered={"fully answered": 0.25, "declined, no information": 0.75})
        new = self._topic(pg_conn, aid, name="SSO setup")
        self._questions(pg_conn, aid, new, [(0, 4)], prompt="sso login")
        rare = self._topic(pg_conn, aid, conversations=2, name="Rare")
        self._questions(pg_conn, aid, rare, [(0, 2)], prompt="rare thing")

        data = emerging.discovered(pg_conn, agent, NOW)

        assert data["reason"] is None and data["weeks"] == 4
        assert [t["name"] for t in data["topics"]] == ["SSO setup", "Install trouble"]  # new first; rare hidden
        sso, install = data["topics"]
        assert sso["status"] == "new" and sso["questions"] == 4 and sso["examples"] == ["sso login"]
        assert install["status"] == "rising" and install["history"] == [5, 5, 6, 5]
        # labelled over the 28-day window: weeks 0-3
        assert install["not_answered"] == pytest.approx(0.75)
        assert sso["not_answered"] is None  # fewer than 10 labelled answers
        assert data["week"] == {"questions": 28, "unassigned": 0}

    def test_reasons_there_is_nothing_to_show(self, pg_conn, on, monkeypatch):
        agent = _agent(pg_conn, enabled=False)
        assert emerging.discovered(pg_conn, agent, NOW)["reason"] == "agent_off"
        monkeypatch.setattr(DiscoveredTopicsRepository, "available", lambda self: False)
        assert emerging.discovered(pg_conn, _agent(pg_conn), NOW)["reason"] == "no_pgvector"
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_ENABLED", False)
        assert emerging.discovered(pg_conn, _agent(pg_conn), NOW)["reason"] == "disabled"

    def test_the_summary_names_new_and_rising_topics_before_gaps(self, pg_conn, on, monkeypatch):
        agent = _agent(pg_conn)
        aid = str(agent["id"])
        old = self._topic(pg_conn, aid, first_seen=_weeks_ago(5))
        self._questions(pg_conn, aid, old, [(5, 1), (4, 5), (3, 6), (2, 5), (1, 5), (0, 22)])
        new = self._topic(pg_conn, aid, name="SSO setup")
        self._questions(pg_conn, aid, new, [(0, 4)], prompt="sso login")
        monkeypatch.setattr("docsgpt.storage.db.repositories.conversation_labels.ConversationLabelsRepository"
                            ".docs_gaps", lambda self, *a: {"expected": 2.0, "topics": {"install": 1.6}})
        body, url = digest.summary(pg_conn, agent, NOW)
        assert body == "✦ SSO setup 4 · ↑ Install trouble +319% · ⚠ install 1.6"
        assert url == f"/agents/manage/insights/{aid}#discovered-topics"

    def test_notification_links_to_a_discovered_topic_rising_from_zero(
        self, pg_conn: Connection, on: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A returning topic can be the only reason for a weekly notification."""
        agent = _agent(pg_conn)
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid, first_seen=_weeks_ago(3), name="Webhooks")
        self._questions(pg_conn, aid, tid, [(3, 1), (0, 12)])
        (topic,) = emerging.discovered(pg_conn, agent, NOW)["topics"]
        assert topic["status"] == "rising" and topic["change"] is None

        monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://test")
        monkeypatch.setattr(digest, "db_readonly", lambda: contextlib.nullcontext(pg_conn))
        with patch("docsgpt.notifications.notify.notify_user") as notify:
            assert digest.send(NOW) == {"agents": 1, "sent": 1}
        notify.assert_called_once()
        assert notify.call_args.kwargs["body"] == "↑ Webhooks 12"
        assert notify.call_args.kwargs["url"] == f"/agents/manage/insights/{aid}#discovered-topics"

    def test_summary_limits_mixed_rises_and_falls(self, pg_conn: Connection, on: None) -> None:
        """Percentage rises come first, then the busiest rises from zero, sharing the same two slots."""
        agent = _agent(pg_conn)
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid, first_seen=_weeks_ago(3), name="Auth")
        self._questions(pg_conn, aid, tid, [(3, 1), (0, 12)])
        owner = {
            "Login": {"trend": "rising", "change": None, "questions": 15},
            "Auth": {"trend": "rising", "change": None, "questions": 15},
            "Setup": {"trend": "rising", "change": 1.25, "questions": 9},
            "Billing": {"trend": "falling", "change": -0.5, "questions": 5},
            "Refunds": {"trend": "falling", "change": -0.8, "questions": 2},
        }
        with patch.object(emerging, "owner_topic_trends", return_value=owner):
            # Only the agent's own Auth fits. Its namesake must not change the link.
            assert digest.summary(pg_conn, agent, NOW) == (
                "↑ Setup +125% · ↑ Auth 15 · ↓ Refunds -80%", f"/agents/manage/insights/{aid}"
            )

    def test_deleting_conversations_takes_a_topic_under_the_floor(self, pg_conn, on):
        agent = _agent(pg_conn)
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid, first_seen=_weeks_ago(5))
        self._questions(pg_conn, aid, tid, [(0, 3)])
        assert [t["id"] for t in emerging.discovered(pg_conn, agent, NOW)["topics"]] == [tid]
        pg_conn.execute(text("DELETE FROM conversations WHERE id IN (SELECT conversation_id FROM "
                             "discovered_questions LIMIT 1)"))
        assert emerging.discovered(pg_conn, agent, NOW)["topics"] == []

    def test_a_summary_naming_only_a_falling_topic_opens_the_discovered_topics(self, pg_conn, on, monkeypatch):
        agent = _agent(pg_conn)
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid, first_seen=_weeks_ago(6), name="Webhooks")
        self._questions(pg_conn, aid, tid, [(5, 1), (4, 10), (3, 11), (2, 10), (1, 10), (0, 1)])
        body, url = digest.summary(pg_conn, agent, NOW)
        assert body.startswith("↓ Webhooks -9")
        assert url.endswith("#discovered-topics")

    def test_a_quiet_week_says_nothing(self, pg_conn, on):
        assert digest.summary(pg_conn, _agent(pg_conn), NOW) is None


class TestRecipients:
    def test_the_owner_and_the_editors_it_shared_with_not_its_viewers(self, pg_conn):
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        team = str(TeamsRepository(pg_conn).create("Ops", f"ops-{uuid.uuid4().hex[:6]}", "owner")["id"])
        members = TeamMembersRepository(pg_conn)
        members.add_member(team, "owner", role="team_admin")
        members.add_member(team, "eddie", role="team_viewer")
        members.add_member(team, "vera", role="team_viewer")
        agent = _agent(pg_conn)
        grants = TeamResourceGrantsRepository(pg_conn)
        grants.grant(team, "agent", str(agent["id"]), "owner", "owner", access_level="editor",
                     target_user_id="eddie")
        grants.grant(team, "agent", str(agent["id"]), "owner", "owner", access_level="viewer")
        assert digest.editor_ids(pg_conn, agent) == ["eddie", "owner"]
        # a deactivated editor keeps the team role, but not the summary
        from docsgpt.storage.db.repositories.users import UsersRepository

        users = UsersRepository(pg_conn)
        row = users.upsert("eddie")
        users.set_active(str(row["id"]), False)
        assert digest.editor_ids(pg_conn, agent) == ["owner"]


# ---- routes ------------------------------------------------------------------------------------------------------


@pytest.fixture
def app():
    return Flask(__name__)


@contextlib.contextmanager
def _db(conn):
    @contextlib.contextmanager
    def same():
        yield conn

    @contextlib.contextmanager
    def nested():
        with conn.begin_nested():
            yield conn

    with patch("docsgpt.api.user.analytics.routes.db_readonly", same), \
            patch("docsgpt.storage.db.session.db_session", nested):
        yield


def _get(app, conn, user, agent_id):
    from flask import request

    from docsgpt.api.user.analytics.routes import GetDiscoveredTopics

    with _db(conn), app.test_request_context(f"/api/analytics/discovered_topics?agent_id={agent_id}"):
        request.decoded_token = {"sub": user}
        return GetDiscoveredTopics().get()


def _promote(app, conn, user, topic_id, body):
    from flask import request

    from docsgpt.api.user.analytics.routes import PromoteDiscoveredTopic

    with _db(conn), app.test_request_context(f"/api/analytics/discovered_topics/{topic_id}/promote",
                                             method="POST", json=body):
        request.decoded_token = {"sub": user}
        return PromoteDiscoveredTopic().post(topic_id)


@pytest.mark.usefixtures("requires_pgvector")
class TestRoutes:
    @staticmethod
    def _options(conn: Connection, aid: str) -> dict[str, str | None]:
        """Read the classifier's actual options after the promotion transaction."""
        agent = AgentsRepository(conn).get_by_id(aid)
        config = AnalyticsConfig.parse((agent["config"] or {}).get("analytics"))
        return topics.options(conn, agent, config)

    def _topic(self, conn, aid, name="SSO setup"):
        # The route reads the real clock, so the topic is found now, not at NOW.
        repo = DiscoveredTopicsRepository(conn)
        (tid,) = repo.save_grouping(aid, MODEL, [{"id": None, "centroid": [1.0, 0.0], "questions": 5,
                                                  "conversations": 5}],
                                    datetime.datetime.now(datetime.timezone.utc), 5)
        if name is not None:
            repo.set_name(tid, name, "Single sign-on with Okta and Azure AD.")
        return tid

    def test_reads_the_agents_discovered_topics(self, app, pg_conn, on):
        agent = _agent(pg_conn)
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid)
        now = datetime.datetime.now(datetime.timezone.utc)
        for _ in range(3):  # three conversations: the floor in these tests
            cid, mid = _message(pg_conn, aid, "sso login", when=now)
            DiscoveredTopicsRepository(pg_conn).add_questions(MODEL, [{
                "message_id": mid, "agent_id": aid, "prompt": "sso login", "occurred_at": now,
                "embedding": [1.0, 0.0], "topic_id": tid, "similarity": 0.9}])
        response = _get(app, pg_conn, "owner", aid)
        assert response.status_code == 200
        body = response.json
        assert body["success"] and body["reason"] is None and body["owner_topics"] == {}
        (topic,) = body["topics"]
        assert topic["name"] == "SSO setup" and topic["status"] == "new" and topic["examples"] == ["sso login"]
        assert isinstance(topic["first_seen"], str)

    def test_someone_else_gets_nothing(self, app, pg_conn, on):
        agent = _agent(pg_conn)
        assert _get(app, pg_conn, "stranger", str(agent["id"])).json["topics"] == []

    def test_logs_access_does_not_grant_folder_details_or_promotion(
        self, app: Flask, pg_conn: Connection, on: None
    ) -> None:
        """An editor may check the folders and promote. A viewer with logs may only read Insights."""
        from flask import request

        from docsgpt.api.user.analytics.routes import GetTopicFolders
        from docsgpt.api.user.resource_access import set_settings
        from tests.api.user.test_analytics import _share_with

        source = _source(pg_conn, "Docs", "owner", {"billing": {"invoices.md": {"token_count": 60}}})
        aid = str(AgentsRepository(pg_conn).create("owner", "Bot", "published", source_id=source)["id"])
        tid = self._topic(pg_conn, aid)
        set_settings(pg_conn, "agent", aid, {"viewers_can_see_logs": True}, "owner")
        for user, expected in (("viewer", 403), ("editor", 200)):
            _share_with(pg_conn, "agent", aid, "owner", user, user)
            discovery = _get(app, pg_conn, user, aid)
            assert discovery.status_code == 200 and "folders" not in discovery.json
            with _db(pg_conn), app.test_request_context(f"/api/analytics/topic_folders?agent_id={aid}"):
                request.decoded_token = {"sub": user}
                folders = GetTopicFolders().get()
            assert folders.status_code == expected
            assert ("folders" in folders.json) == (user == "editor")
            assert _promote(app, pg_conn, user, tid, {"agent_id": aid}).status_code == expected

    def test_promote_adds_the_topic_once(self, app, pg_conn, on):
        agent = _agent(pg_conn, topics=[{"id": "billing01", "name": "Billing"}])
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid)
        first = _promote(app, pg_conn, "owner", tid, {"agent_id": aid})
        assert first.status_code == 200
        added = first.json["topic_id"]
        stored = AgentsRepository(pg_conn).get_by_id(aid)["config"]["analytics"]["topics"]
        assert stored[-1] == {"id": added, "name": "SSO setup", "description": "Single sign-on with Okta and Azure AD.",
                              "overlap": False}
        assert first.json["topic"] == stored[-1]
        again = _promote(app, pg_conn, "owner", tid, {"agent_id": aid, "name": "Login", "description": "Draft"})
        assert again.json == first.json
        assert len(AgentsRepository(pg_conn).get_by_id(aid)["config"]["analytics"]["topics"]) == 2

    def test_promoting_again_returns_the_topic_as_it_is_now(self, app: Flask, pg_conn: Connection, on: None) -> None:
        """A retry after another editor changed the topic must not restore the original text or kind."""
        aid = str(_agent(pg_conn)["id"])
        tid = self._topic(pg_conn, aid, name=None)
        first = _promote(app, pg_conn, "owner", tid, {"agent_id": aid, "name": "Login"})
        topic_id = first.json["topic_id"]
        saved = {"id": topic_id, "name": "Identity", "description": "Sign-in issues.", "overlap": True}
        agents = AgentsRepository(pg_conn)
        agents.update_by_id(aid, {"config": {"analytics": {"topics": [saved]}}})

        retry = _promote(app, pg_conn, "owner", tid, {"agent_id": aid, "name": "Login", "description": "Draft"})
        assert retry.status_code == 200
        assert retry.json == {"success": True, "topic_id": topic_id, "topic": saved}
        assert agents.get_by_id(aid)["config"]["analytics"]["topics"] == [saved]

    @pytest.mark.parametrize("agent_type", ["classic", "workflow"])
    def test_first_promotion_waits_for_a_second_classifier_option(
        self, app: Flask, pg_conn: Connection, on: None, agent_type: str
    ) -> None:
        """The first save is allowed even without folders. Two choices start classification."""
        agent = AgentsRepository(pg_conn).create("owner", "Bot", "published", agent_type=agent_type)
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid, name=None)
        first = _promote(app, pg_conn, "owner", tid, {
            "agent_id": aid, "name": "Billing", "description": "Finding invoices.", "expected_displaced_folder": None,
        })
        assert first.status_code == 200
        assert self._options(pg_conn, aid) == {}

        second = _promote(app, pg_conn, "owner", self._topic(pg_conn, aid), {"agent_id": aid})
        assert second.status_code == 200
        assert self._options(pg_conn, aid) == {
            "Billing": "Finding invoices.", "SSO setup": "Single sign-on with Okta and Azure AD.",
        }

    def test_promotion_reserves_live_folders_even_beyond_capacity_and_preserves_descriptions(
        self, app: Flask, pg_conn: Connection, on: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The settings list, including newly filed sources, controls names and folder displacement."""
        monkeypatch.setattr(settings, "ANALYTICS_MAX_TOPICS", 2)
        direct = _source(pg_conn, "Docs", "owner", {
            "billing": {"invoices.md": {"token_count": 60}},
            "install": {"windows.md": {"token_count": 50}},
            "support": {"contact.md": {"token_count": 40}},
        })
        folder = _folder(pg_conn, "Extra docs", "owner")
        agent = AgentsRepository(pg_conn).create(
            "owner", "Bot", "published", source_id=direct, knowledge_folder_ids=[folder],
            config={"analytics": {"hidden_folders": ["SUPPORT"], "topics": [
                {"id": "overlap1", "name": "Urgent", "overlap": True},
            ]}},
        )
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid, name="Billing")
        # Filed after discovery. Too small to be offered, but still a folder in the editor.
        filed = _source(pg_conn, "More", "owner", {"login": {"sso.md": {"token_count": 10}}})
        FolderItemsRepository(pg_conn).file("owner", "source", filed, folder)
        before = {"billing": "Pages such as: Invoices", "install": "Pages such as: Windows"}
        assert self._options(pg_conn, aid) == before
        for override in ({}, {"name": "  INSTALL "}, {"name": "Login"}, {"name": "urgent"}):
            response = _promote(app, pg_conn, "owner", tid, {
                "agent_id": aid, "expected_displaced_folder": None, **override,
            })
            assert response.status_code == 409 and response.json["code"] == "name_taken"
            assert self._options(pg_conn, aid) == before
            assert DiscoveredTopicsRepository(pg_conn).topic(tid)["promoted_topic_id"] is None

        # A hidden name is available. The smallest offered folder makes way for the new option.
        added = _promote(app, pg_conn, "owner", tid, {"agent_id": aid, "name": "Support", "description": "Contact us."})
        assert added.status_code == 200
        assert self._options(pg_conn, aid) == {"billing": before["billing"], "Support": "Contact us."}
        retry = _promote(app, pg_conn, "owner", tid, {"agent_id": aid})
        assert retry.status_code == 200 and retry.json["topic_id"] == added.json["topic_id"]

    def test_promotion_rechecks_the_displaced_folder_after_a_source_is_filed(
        self, app: Flask, pg_conn: Connection, on: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Filing can add or change the folder at risk without changing the agent's own settings."""
        monkeypatch.setattr(settings, "ANALYTICS_MAX_TOPICS", 2)
        source = _source(pg_conn, "Docs", "owner", {"billing": {"invoices.md": {"token_count": 60}}})
        folder = _folder(pg_conn, "Extra docs", "owner")
        agents = AgentsRepository(pg_conn)
        agent = agents.create("owner", "Bot", "published", source_id=source, knowledge_folder_ids=[folder])
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid)
        for expected, new_name, tokens in ((None, "install", 30), ("install", "login", 50)):
            shown = topics.TopicRules.for_agent(pg_conn, agent).pushes_out(1)
            assert shown == ([expected] if expected else [])
            filed = _source(pg_conn, new_name, "owner", {new_name: {"guide.md": {"token_count": tokens}}})
            FolderItemsRepository(pg_conn).file("owner", "source", filed, folder)
            stale = _promote(app, pg_conn, "owner", tid, {"agent_id": aid, "expected_displaced_folder": expected})
            assert stale.status_code == 409 and stale.json["code"] == "stale_write"
            assert agents.get_by_id(aid)["config"] == agent["config"]
            assert DiscoveredTopicsRepository(pg_conn).topic(tid)["promoted_topic_id"] is None
            assert set(self._options(pg_conn, aid)) == {"billing", new_name}

        # The editor has seen the new preview. Replaying that same save must remain idempotent.
        body = {"agent_id": aid, "expected_displaced_folder": "login"}
        added = _promote(app, pg_conn, "owner", tid, body)
        assert added.status_code == 200
        assert set(self._options(pg_conn, aid)) == {"billing", "SSO setup"}
        retry = _promote(app, pg_conn, "owner", tid, body)
        assert retry.status_code == 200 and retry.json["topic_id"] == added.json["topic_id"]

    def test_a_promotion_the_owner_removed_can_be_made_again(self, app, pg_conn, on):
        agent = _agent(pg_conn, topics=[{"id": "billing01", "name": "Billing"}])
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid)
        now = datetime.datetime.now(datetime.timezone.utc)
        for _ in range(3):
            cid, mid = _message(pg_conn, aid, "sso login", when=now)
            DiscoveredTopicsRepository(pg_conn).add_questions(MODEL, [{
                "message_id": mid, "agent_id": aid, "prompt": "sso login", "occurred_at": now,
                "embedding": [1.0, 0.0], "topic_id": tid, "similarity": 0.9}])
        first = _promote(app, pg_conn, "owner", tid, {"agent_id": aid}).json["topic_id"]
        assert _get(app, pg_conn, "owner", aid).json["topics"][0]["promoted_topic_id"] == first
        # The owner takes it out of the agent's topics again.
        repo = AgentsRepository(pg_conn)
        config = repo.get_by_id(aid)["config"]
        config["analytics"]["topics"] = [t for t in config["analytics"]["topics"] if t["id"] != first]
        repo.update_by_id(aid, {"config": config})

        assert _get(app, pg_conn, "owner", aid).json["topics"][0]["promoted_topic_id"] is None
        again = _promote(app, pg_conn, "owner", tid, {"agent_id": aid})
        assert again.status_code == 200 and again.json["topic_id"] != first
        stored = repo.get_by_id(aid)["config"]["analytics"]["topics"]
        assert [t["id"] for t in stored] == ["billing01", again.json["topic_id"]]
        assert _get(app, pg_conn, "owner", aid).json["topics"][0]["promoted_topic_id"] == again.json["topic_id"]

    def test_promote_refuses_a_taken_name_a_full_list_and_a_reader(self, app, pg_conn, on, monkeypatch):
        agent = _agent(pg_conn, topics=[{"id": "sso00001", "name": "sso setup"}])
        aid = str(agent["id"])
        tid = self._topic(pg_conn, aid)
        taken = _promote(app, pg_conn, "owner", tid, {"agent_id": aid})
        assert taken.status_code == 409 and taken.json["code"] == "name_taken"
        renamed = _promote(app, pg_conn, "owner", tid, {"agent_id": aid, "name": "Single sign-on"})
        assert renamed.status_code == 200

        full = _agent(pg_conn, topics=[{"id": f"topic{i:04d}", "name": f"T{i}"} for i in range(2)])
        monkeypatch.setattr(settings, "ANALYTICS_MAX_TOPICS", 2)
        other = self._topic(pg_conn, str(full["id"]))
        limit = _promote(app, pg_conn, "owner", other, {
            "agent_id": str(full["id"]), "expected_displaced_folder": "old",
        })
        assert limit.status_code == 409 and limit.json["code"] == "topic_limit"

        assert _promote(app, pg_conn, "stranger", other, {"agent_id": str(full["id"])}).status_code == 404

    def test_promote_needs_the_topic_to_be_the_agents(self, app, pg_conn, on):
        mine = _agent(pg_conn)
        theirs = _agent(pg_conn)
        tid = self._topic(pg_conn, str(theirs["id"]))
        assert _promote(app, pg_conn, "owner", tid, {"agent_id": str(mine["id"])}).status_code == 404
        assert _promote(app, pg_conn, "owner", "not-a-uuid", {"agent_id": str(mine["id"])}).status_code == 400


@pytest.mark.usefixtures("requires_pgvector")
class TestRouteEdges:
    def test_reads_need_a_token_and_an_agent(self, app, pg_conn, on):
        from flask import request

        from docsgpt.api.user.analytics.routes import GetDiscoveredTopics, PromoteDiscoveredTopic

        with _db(pg_conn), app.test_request_context("/api/analytics/discovered_topics"):
            request.decoded_token = None
            assert GetDiscoveredTopics().get().status_code == 401
            request.decoded_token = {"sub": "owner"}
            assert GetDiscoveredTopics().get().status_code == 400
        with _db(pg_conn), app.test_request_context("/x", method="POST", json={}):
            request.decoded_token = None
            assert PromoteDiscoveredTopic().post(str(uuid.uuid4())).status_code == 401

    def test_a_read_that_fails_answers_400(self, app, pg_conn, on, monkeypatch):
        monkeypatch.setattr(emerging, "discovered", lambda *a: 1 / 0)
        assert _get(app, pg_conn, "owner", str(_agent(pg_conn)["id"])).status_code == 400

    def test_promote_refuses_an_unnamed_topic_and_a_stale_agent(self, app, pg_conn, on, monkeypatch):
        agent = _agent(pg_conn)
        aid = str(agent["id"])
        repo = DiscoveredTopicsRepository(pg_conn)
        (unnamed,) = repo.save_grouping(aid, MODEL, [{"id": None, "centroid": [1.0, 0.0], "questions": 5,
                                                      "conversations": 5}], NOW, 5)
        assert _promote(app, pg_conn, "owner", unnamed, {"agent_id": aid}).status_code == 400
        named = _promote(app, pg_conn, "owner", unnamed, {"agent_id": aid, "name": "x" * 61})
        assert named.status_code == 400  # the topic would not validate
        monkeypatch.setattr(AgentsRepository, "update_by_id", lambda self, *a, **k: None)
        stale = _promote(app, pg_conn, "owner", unnamed, {"agent_id": aid, "name": "Sign-on"})
        assert stale.status_code == 409 and stale.json["code"] == "stale_write"
        # deleted after it was read: no topic id that was never saved
        monkeypatch.setattr(AgentsRepository, "update_by_id", lambda self, *a, **k: False)
        gone = _promote(app, pg_conn, "owner", unnamed, {"agent_id": aid, "name": "Sign-on"})
        assert gone.status_code == 404 and "topic_id" not in gone.json
        assert repo.topic(unnamed)["promoted_topic_id"] is None
        monkeypatch.setattr(AgentsRepository, "update_by_id", lambda self, *a, **k: 1 / 0)
        assert _promote(app, pg_conn, "owner", unnamed, {"agent_id": aid, "name": "Sign-on"}).status_code == 400
