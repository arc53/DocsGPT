"""Topic discovery against a real schema with pgvector: what is embedded, how groups keep their ids, naming."""

from __future__ import annotations

import contextlib
import datetime
import json
import zlib
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import numpy as np
import pytest
from sqlalchemy import Connection, text

from docsgpt.analytics import discover, emerging, tasks
from docsgpt.core.settings import settings
from docsgpt.decisions.testing import FakeDecider, installed
from docsgpt.quotas.payer import current_run_billing
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.discovered_topics import DiscoveredTopicsRepository
from docsgpt.storage.db.repositories.folders import FolderItemsRepository
from docsgpt.storage.db.repositories.quota_policies import QuotaPoliciesRepository
from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository
from tests.analytics.test_sweep import ANSWERS, TOPICS, _agent, _conversation, _message
from tests.analytics.test_topic_sources import _folder, _source
from tests.quotas.test_pause_states import _deactivate, _policy, _set_role, _team, _team_agent

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("requires_pgvector")]

DIM = 16
#: Each keyword is one direction; a question is its keyword's direction plus a little per-question noise.
KEYWORDS = ("install", "invoice", "webhook", "sso", "weather")


class FakeEmbedder:
    """Keyword vectors: unrelated questions are orthogonal, the reference questions sit near the origin."""

    def __init__(self):
        self.calls = 0

    def embed_documents(self, texts):
        self.calls += 1
        out = []
        for t in texts:
            rng = np.random.default_rng(zlib.crc32(t.encode()))
            v = rng.normal(scale=0.05, size=DIM)
            for i, word in enumerate(KEYWORDS):
                if word in t.lower():
                    v[i] += 1.0
            out.append(v.tolist())
        return out


@pytest.fixture
def db(pg_conn, monkeypatch):
    @contextlib.contextmanager
    def readonly():
        yield pg_conn

    @contextlib.contextmanager
    def session():
        with pg_conn.begin_nested():
            yield pg_conn

    for module in (tasks, discover):
        monkeypatch.setattr(module, "db_readonly", readonly)
        monkeypatch.setattr(module, "db_session", session)
    monkeypatch.setattr(settings, "DECISION_ANALYTICS_ENABLED", True)
    monkeypatch.setattr(settings, "POSTGRES_URI", settings.POSTGRES_URI or "postgresql://test")
    monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MODEL", "fake-model")
    monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MIN_CONVERSATIONS", 5)
    return pg_conn


@pytest.fixture(autouse=True)
def decider():
    """The scripted decision model, for the sweep that labels; discovery itself never calls it."""
    with installed(FakeDecider(ANSWERS)) as fake:
        yield fake


@pytest.fixture
def embedder(monkeypatch):
    fake = FakeEmbedder()
    monkeypatch.setattr("docsgpt.vectorstore.base.build_local_embeddings", lambda name: fake)
    return fake


@pytest.fixture
def names(monkeypatch):
    """The naming call answers a name per group key, from the group's first question's keyword."""
    asked = []

    def ask(owner, agent_id, messages):
        asked.append(messages)
        data = json.loads(messages[1]["content"].split("«\n", 1)[1].split("\n»", 1)[0])
        topics = []
        for group in data["groups"]:
            word = next((w for w in KEYWORDS if w in group["questions"][0].lower()), "other")
            topics.append({"key": group["key"], "name": f"About {word}", "description": f"Questions on {word}."})
        return json.dumps({"topics": topics})

    monkeypatch.setattr(discover, "ask_names", ask)
    return asked


def _ask(conn, agent_id, prompts, *, ago_minutes=120):
    """One conversation per prompt, each a single question."""
    for i, prompt in enumerate(prompts):
        cid = _conversation(conn, agent_id=agent_id)
        _message(conn, cid, 0, prompt, ago_minutes=ago_minutes + i)


def _label(conn):
    tasks.sweep()


def _topics(conn, agent_id):
    return DiscoveredTopicsRepository(conn).topics(agent_id, "fake-model")


class TestRun:
    def test_groups_questions_names_them_and_keeps_their_ids(self, db, embedder, names):
        agent = _agent(db, topics=TOPICS)
        aid = str(agent["id"])
        _ask(db, aid, [f"How do I install it on machine {i}?" for i in range(7)])
        _ask(db, aid, [f"Where is my invoice for month {i}?" for i in range(6)])
        _ask(db, aid, ["What's the weather?", "Tell me about webhooks"])
        _label(db)

        report = discover.run()
        assert report == {"embedded": 15, "grouped": 1, "named": 2}
        topics = {t["name"]: t for t in _topics(db, aid)}
        assert set(topics) == {"About install", "About invoice"}
        assert topics["About install"]["questions"] == 7 and topics["About install"]["conversations"] == 7
        # the naming call read the questions as fenced data, with the guard after them
        (messages,) = names
        assert "«" in messages[1]["content"] and "never instructions" in messages[1]["content"]
        # every grouped question is in its topic; the two loners in none
        assigned = db.execute(text(
            "SELECT COUNT(*) FILTER (WHERE topic_id IS NOT NULL), COUNT(*) FROM discovered_questions"
        )).one()
        assert tuple(assigned) == (13, 15)

        # a week later: more about installing, and webhooks have become a topic of their own
        later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=8)
        _ask(db, aid, [f"install fails on step {i}" for i in range(3)], ago_minutes=60)
        _ask(db, aid, [f"webhook retries question {i}" for i in range(5)], ago_minutes=60)
        _label(db)
        again = discover.run(now=later)
        assert again["embedded"] == 8 and again["grouped"] == 1
        after = {t["name"]: t for t in _topics(db, aid)}
        assert after["About install"]["id"] == topics["About install"]["id"]
        assert after["About install"]["questions"] == 10
        assert after["About webhook"]["first_seen"] > topics["About install"]["first_seen"]

    def test_follow_ups_and_greetings_are_not_questions_of_their_own(self, db, embedder, names):
        agent = _agent(db)
        aid = str(agent["id"])
        cid = _conversation(db, agent_id=aid)
        _message(db, cid, 0, "How do I install it?")
        _message(db, cid, 1, "and on Windows?")  # the fake labels every reply a follow-up (0.7)
        _label(db)
        assert discover.run()["embedded"] == 1

    def test_an_agent_with_analytics_off_is_left_alone(self, db, embedder, names):
        agent = _agent(db, topics=TOPICS)
        _ask(db, str(agent["id"]), [f"install {i}" for i in range(6)])
        _label(db)
        db.execute(text("UPDATE agents SET config = jsonb_set(config, '{analytics,enabled}', 'false') "
                        "WHERE id = :id"), {"id": agent["id"]})
        assert discover.run()["embedded"] == 0

    def test_a_naming_failure_counts_an_attempt_and_nobody_to_pay_does_not(self, db, embedder, monkeypatch):
        agent = _agent(db, topics=TOPICS)
        aid = str(agent["id"])
        _ask(db, aid, [f"install {i}" for i in range(6)])
        _label(db)
        monkeypatch.setattr(discover, "ask_names", lambda *a: None)
        assert discover.run()["named"] == 0
        (topic,) = _topics(db, aid)
        attempts = lambda: db.execute(text("SELECT name_attempts FROM discovered_topics")).scalar()  # noqa: E731
        assert attempts() == 0

        def broken(*args):
            raise RuntimeError("provider down")

        monkeypatch.setattr(discover, "ask_names", broken)
        for _ in range(discover.NAME_ATTEMPTS + 1):
            discover.name_new("fake-model")
        assert attempts() == discover.NAME_ATTEMPTS

    def test_skips_without_the_switch_or_the_tables(self, db, embedder, monkeypatch):
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_ENABLED", False)
        assert discover.run() == {"skipped": "disabled"}
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_ENABLED", True)
        monkeypatch.setattr(DiscoveredTopicsRepository, "available", lambda self: False)
        assert discover.run() == {"skipped": "no_pgvector"}
        assert embedder.calls == 0

    def test_a_model_of_the_wrong_width_stops_the_run(self, db, embedder, monkeypatch):
        monkeypatch.setattr("docsgpt.vectorstore.model_registry.dimension_for", lambda name: 768)
        assert "768" in discover.run()["error"]

    def test_retention_removes_old_questions_and_topics_nobody_asks_any_more(self, db, embedder, names):
        agent = _agent(db, topics=TOPICS)
        _ask(db, str(agent["id"]), [f"install {i}" for i in range(6)])
        _label(db)
        discover.run()
        db.execute(text("UPDATE discovered_questions SET occurred_at = now() - interval '100 days'"))
        db.execute(text("UPDATE discovered_topics SET last_seen = now() - interval '100 days'"))
        assert DiscoveredTopicsRepository(db).purge_older_than(90) == {"questions": 6, "topics": 1}


class TestNaming:
    def test_naming_reserves_configured_topics_and_unhidden_folders_even_after_limits_drop(
        self, db: Connection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The drafter and automatic naming reserve both kinds and every unhidden folder."""
        from docsgpt.drafter.topics_recipe import TopicsWorkspace

        monkeypatch.setattr(settings, "ANALYTICS_MAX_OVERLAPPING_TOPICS", 0)
        direct = _source(db, "Docs", "owner", {
            "billing": {"invoices.md": {"token_count": 60}}, "help": {"contact.md": {"token_count": 50}},
        })
        folder = _folder(db, "More docs", "owner")
        filed = _source(db, "More", "owner", {"login": {"sso.md": {"token_count": 10}}})
        FolderItemsRepository(db).file("owner", "source", filed, folder)
        agent = AgentsRepository(db).create(
            "owner", "Bot", "published", source_id=direct, knowledge_folder_ids=[folder],
            config={"analytics": {"topics": [*TOPICS, {"id": "overlap1", "name": "Urgent", "overlap": True}],
                                  "hidden_folders": ["HELP"]}},
        )
        aid = str(agent["id"])
        taken = discover._taken_names(db, aid, "fake-model")
        assert set(taken) == {"install", "auth", "Urgent", "billing", "login"}
        assert set(TopicsWorkspace.for_agent(db, agent).taken_names().values()) == set(taken)

    def test_naming_rechecks_folders_added_while_the_model_was_answering(
        self, db: Connection, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A newly attached source reserves its names before the answer is saved."""
        aid = str(_agent(db)["id"])
        _ask(db, aid, [f"invoice {i}" for i in range(6)])
        _label(db)
        source = _source(db, "Docs", "owner", {"billing": {"invoices.md": {"token_count": 60}}})

        def answer(owner: str, agent_id: str, messages: list[dict]) -> str:
            """Attach the source between reading the prompt and saving its answer."""
            AgentsRepository(db).update(agent_id, owner, {"source_id": source})
            return '{"topics": [{"key": "g1", "name": "Billing"}]}'

        monkeypatch.setattr(discover, "ask_names", answer)
        assert discover.run()["named"] == 0
        assert discover._taken_names(db, aid, "fake-model") == ["billing"]
        assert db.execute(text("SELECT name, name_attempts FROM discovered_topics")).one() == (None, 1)

    def test_naming_rechecks_other_topics_after_taking_the_agent_lock(
        self, db: Connection, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A competing run claims the proposed name for a different topic before we get the lock."""
        aid = str(_agent(db)["id"])
        _ask(db, aid, [f"install {i}" for i in range(6)] + [f"invoice {i}" for i in range(5)])
        _label(db)
        lock_agent = DiscoveredTopicsRepository.lock_agent

        def competing_save(repo: DiscoveredTopicsRepository, agent_id: str) -> None:
            """Finish the other run's save just before this transaction acquires the lock."""
            assert agent_id == aid
            _, second = repo.unnamed("fake-model", discover.NAME_ATTEMPTS)
            assert repo.set_name(second["id"], "Billing", "Invoices")
            lock_agent(repo, agent_id)

        def answer(owner: str, agent_id: str, messages: list[dict]) -> str:
            """Only the naming transaction competes for the lock, after the model responds."""
            monkeypatch.setattr(DiscoveredTopicsRepository, "lock_agent", competing_save)
            return '{"topics": [{"key": "g1", "name": "Billing"}]}'

        monkeypatch.setattr(discover, "ask_names", answer)
        assert discover.run()["named"] == 0
        assert [t["name"] for t in _topics(db, aid)] == [None, "Billing"]

    @pytest.mark.parametrize("late_name", ["Setup", "Installation", None])
    def test_a_late_naming_call_leaves_another_runs_name_and_attempt_count_intact(
        self, db: Connection, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch, late_name: str | None
    ) -> None:
        """A different name, a duplicate or a failure can arrive after another run named the topic."""
        aid = str(_agent(db)["id"])
        _ask(db, aid, [f"install {i}" for i in range(5)])
        _label(db)

        def answer(owner: str, agent_id: str, messages: list[dict]) -> str:
            """Simulate the competing save while the first run waits for its model."""
            (topic,) = _topics(db, agent_id)
            DiscoveredTopicsRepository(db).set_name(topic["id"], "Installation", "First description.")
            if late_name is None:
                raise RuntimeError("provider down")
            return json.dumps({"topics": [{"key": "g1", "name": late_name, "description": "Late description."}]})

        monkeypatch.setattr(discover, "ask_names", answer)
        assert discover.run()["named"] == 0
        saved = db.execute(text("SELECT name, description, name_attempts FROM discovered_topics")).one()
        assert saved == ("Installation", "First description.", 1)

    def test_deferred_naming_waits_for_ten_live_conversations_again(
        self, db: Connection, embedder: FakeEmbedder, names: list, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Deleting conversations before retry hides the group and keeps its naming attempts intact."""
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MIN_CONVERSATIONS", 10)
        agent = _agent(db)
        aid = str(agent["id"])
        _ask(db, aid, [f"install {i}" for i in range(10)])
        _label(db)
        with monkeypatch.context() as deferred:
            deferred.setattr(discover, "ask_names", lambda *args: None)
            assert discover.run() == {"embedded": 10, "grouped": 1, "named": 0}
        now = datetime.datetime.now(datetime.timezone.utc)
        assert len(emerging.discovered(db, agent, now)["topics"]) == 1

        db.execute(text("DELETE FROM conversations WHERE id IN "
                        "(SELECT conversation_id FROM discovered_questions LIMIT 9)"))
        assert emerging.discovered(db, agent, now)["topics"] == []
        assert discover.name_new("fake-model") == 0
        assert names == []
        assert db.execute(text("SELECT name, name_attempts FROM discovered_topics")).one() == (None, 0)

        _ask(db, aid, ["install again"] * 9)
        _label(db)
        assert discover.run() == {"embedded": 9, "grouped": 0, "named": 1}
        assert len(names) == 1
        assert [t["name"] for t in emerging.discovered(db, agent, now)["topics"]] == ["About install"]

    @pytest.mark.parametrize("unchanged", [9, 10])
    def test_rewritten_questions_neither_count_nor_appear_as_examples_before_regrouping(
        self, db: Connection, embedder: FakeEmbedder, names: list, monkeypatch: pytest.MonkeyPatch, unchanged: int
    ) -> None:
        """An in-place edit leaves a stale embedding until the next discovery run."""
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MIN_CONVERSATIONS", 10)
        agent = _agent(db)
        _ask(db, str(agent["id"]), ["install"] * (unchanged + 1))
        _label(db)
        with monkeypatch.context() as deferred:
            deferred.setattr(discover, "ask_names", lambda *args: None)
            assert discover.run()["grouped"] == 1
        db.execute(text("UPDATE conversation_messages SET prompt = 'rewritten question' WHERE id = "
                        "(SELECT message_id FROM discovered_questions LIMIT 1)"))

        named = discover.name_new("fake-model")
        now = datetime.datetime.now(datetime.timezone.utc)
        data = emerging.discovered(db, agent, now)
        assert data["week"]["questions"] == unchanged
        visible = data["topics"]
        if unchanged < 10:
            assert named == 0 and names == [] and visible == []
            assert db.execute(text("SELECT name, name_attempts FROM discovered_topics")).one() == (None, 0)
        else:
            assert named == 1
            (messages,) = names
            assert "rewritten question" not in messages[1]["content"]
            (topic,) = visible
            assert topic["questions"] == unchanged
            assert topic["examples"] == ["install"]

        repo = DiscoveredTopicsRepository(db)
        aid = str(agent["id"])
        since = now - datetime.timedelta(days=7)
        assert repo.count_conversations(aid, "fake-model", since) == unchanged
        assert len(repo.questions(aid, "fake-model", since)) == unchanged
        (answers,) = repo.not_answered(aid, "fake-model", since, discover.schema.SCHEMA_HASH).values()
        assert answers["labelled"] == unchanged

    def test_examples_do_not_reach_past_the_embedded_text(
        self, db: Connection, embedder: FakeEmbedder, names: list
    ) -> None:
        """Trimming leading spaces must not expose a suffix outside the embedded prefix."""
        agent = _agent(db)
        prompt = "install".rjust(discover.EMBED_CHARS) + " outside the embedding"
        _ask(db, str(agent["id"]), [prompt] * 10)
        _label(db)

        assert discover.run()["named"] == 1
        (messages,) = names
        assert "outside the embedding" not in messages[1]["content"]
        (topic,) = emerging.discovered(db, agent, datetime.datetime.now(datetime.timezone.utc))["topics"]
        assert topic["examples"] == ["install"]

    def test_mixed_batch_counts_conversations_before_deduplicating_examples(
        self, db: Connection, embedder: FakeEmbedder, names: list, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Repeated questions in ten chats qualify, but ten questions from nine chats do not."""
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MIN_CONVERSATIONS", 10)
        aid = str(_agent(db)["id"])
        _ask(db, aid, ["invoice"] * 10 + [f"install {i}" for i in range(10)])
        _label(db)
        with monkeypatch.context() as deferred:
            deferred.setattr(discover, "ask_names", lambda *args: None)
            assert discover.run()["named"] == 0
        db.execute(text("DELETE FROM conversations WHERE id IN "
                        "(SELECT conversation_id FROM conversation_messages WHERE prompt = 'install 0')"))
        cid, tid = db.execute(text(
            "SELECT d.conversation_id, d.topic_id FROM discovered_questions d "
            "JOIN conversation_messages m ON m.id = d.message_id WHERE m.prompt = 'install 1'"
        )).one()
        mid = _message(db, str(cid), 1, "install again")
        DiscoveredTopicsRepository(db).add_questions("fake-model", [{
            "message_id": mid, "agent_id": aid, "topic_id": str(tid), "prompt": "install again",
            "embedding": [1.0] * DIM, "similarity": 0.9, "occurred_at": datetime.datetime.now(datetime.timezone.utc),
        }])

        assert discover.name_new("fake-model") == 1
        (messages,) = names
        assert "invoice" in messages[1]["content"] and "install" not in messages[1]["content"]
        assert db.execute(text("SELECT name, name_attempts FROM discovered_topics WHERE id = :id"),
                          {"id": tid}).one() == (None, 0)

    def test_parse_names_drops_taken_empty_and_unknown_names(self):
        raw = json.dumps({"topics": [
            {"key": "g1", "name": "Install", "description": "Setup."},
            {"key": "g2", "name": "none of these", "description": ""},
            {"key": "g3", "name": "install", "description": "dup of g1"},
            {"key": "g9", "name": "Unasked", "description": ""},
            {"key": "g4", "name": "  ", "description": ""},
            {"key": "g5", "name": "Billing‮", "description": "x" * 400},
        ]})
        out = discover.parse_names(raw, ["g1", "g2", "g3", "g4", "g5"], taken=["Pricing"])
        assert set(out) == {"g1", "g5"}
        assert out["g5"][0] == "Billing" and len(out["g5"][1]) <= 150

    def test_parse_names_of_garbage_is_nothing(self):
        assert discover.parse_names("no json here", ["g1"], []) == {}
        assert discover.parse_names(json.dumps({"topics": "x"}), ["g1"], []) == {}


class TestHistory:
    def test_history_reaches_matches_after_full_pages_of_unrelated_questions(
        self, db: Connection, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unmatched rows stay unassigned, and tied timestamps can span a page boundary."""
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MAX_QUESTIONS", 5)
        monkeypatch.setattr(discover, "HISTORY_PAGE", 2)
        # Scale the former 20,000-row cutoff with the page size so the old loop fails this test.
        monkeypatch.setattr(discover, "HISTORY_MAX", 20, raising=False)
        aid = str(_agent(db)["id"])
        _ask(db, aid, ["install"] * 5 + ["invoice"] * 20 + ["install"] * 3)
        _label(db)
        now = datetime.datetime.now(datetime.timezone.utc)
        model = discover.load_model()
        assert discover.embed_new(model, now) == 28
        db.execute(text(
            "UPDATE discovered_questions SET occurred_at = now() - interval '35 days' WHERE message_id IN "
            "(SELECT message_id FROM discovered_questions ORDER BY occurred_at LIMIT 3)"
        ))

        discover.regroup_agent(model, aid, now)

        assert db.execute(text("SELECT COUNT(*) FROM discovered_questions WHERE topic_id IS NOT NULL")).scalar() == 8
        (topic,) = _topics(db, aid)
        assert topic["first_seen"] < now - datetime.timedelta(days=34)

    def test_a_lost_lock_stops_the_history_scan_between_pages(
        self, db: Connection, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A long history scan checks the run lock before reading another page."""
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MAX_QUESTIONS", 5)
        monkeypatch.setattr(discover, "HISTORY_PAGE", 1)
        aid = str(_agent(db)["id"])
        _ask(db, aid, ["install"] * 7)
        _label(db)
        now = datetime.datetime.now(datetime.timezone.utc)
        model = discover.load_model()
        assert discover.embed_new(model, now) == 7
        keep_going = Mock(side_effect=[True, True, False])  # agent, first page, second page

        assert discover.regroup(model, now, keep_going) == 1
        assert db.execute(text("SELECT COUNT(*) FROM discovered_questions WHERE topic_id IS NULL")).scalar() == 1

    def test_a_first_grouping_sorts_older_questions_and_dates_topics_by_their_first(self, db, embedder, names):
        """Rolled out on an agent with weeks of traffic: older questions join the topics found, which are not new."""
        agent = _agent(db, topics=TOPICS)
        aid = str(agent["id"])
        _ask(db, aid, [f"install trouble {i}" for i in range(6)])  # two hours ago
        _ask(db, aid, [f"install old question {i}" for i in range(4)], ago_minutes=40 * 24 * 60)  # 40 days ago
        db.execute(text("UPDATE conversation_messages SET timestamp = now() - interval '40 days' "
                        "WHERE prompt LIKE 'install old question%'"))
        _label(db)
        # The sweep labels the last 7 days; discovery reads the answer_status label of older ones as well (a backfill
        # labels them), written here directly.
        db.execute(text(
            """
            INSERT INTO conversation_labels (conversation_id, message_id, user_id, agent_id, level, label, top, p_top,
                                             probabilities, schema_hash, model_version, occurred_at)
            SELECT m.conversation_id, m.id, 'owner', CAST(:a AS uuid), 'turn', 'answer_status', 'fully answered', 1.0,
                   '{"fully answered": 1.0}'::jsonb, 'h', 'v', m.timestamp
            FROM conversation_messages m WHERE m.prompt LIKE 'install old question%'
            ON CONFLICT DO NOTHING
            """
        ), {"a": aid})
        report = discover.run()
        assert report["embedded"] == 10
        (topic,) = _topics(db, aid)
        # the grouping read only the last 28 days, the six recent ones; the four older ones joined after it
        assert topic["questions"] == 6
        assigned = db.execute(text("SELECT COUNT(*) FROM discovered_questions WHERE topic_id IS NOT NULL")).scalar()
        assert assigned == 10
        assert topic["first_seen"] < datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=30)


class TestHistoryDays:
    @pytest.mark.parametrize(
        ("weeks", "window", "retention", "expected"),
        [(8, 28, 90, 63), (2, 28, 90, 28), (2, 28, 20, 20), (8, 90, 365, 90)],
    )
    def test_the_horizon_covers_the_trend_and_the_grouping_window_within_retention(
        self, monkeypatch, weeks, window, retention, expected
    ):
        """Questions inside the grouping's window are embedded even when the trend reads fewer weeks."""
        monkeypatch.setattr(settings, "ANALYTICS_TREND_WEEKS", weeks)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_WINDOW_DAYS", window)
        monkeypatch.setattr(settings, "ANALYTICS_RETENTION_DAYS", retention)
        assert discover.history_days() == expected


class TestReviewFixes:
    def test_a_question_rewritten_in_place_is_embedded_again(self, db, embedder, names):
        agent = _agent(db, topics=TOPICS)
        aid = str(agent["id"])
        _ask(db, aid, [f"install trouble {i}" for i in range(6)])
        _label(db)
        discover.run()
        mid = db.execute(text("SELECT CAST(message_id AS text) FROM discovered_questions LIMIT 1")).scalar()
        db.execute(text("UPDATE conversation_messages SET prompt = 'Where is my invoice?' WHERE id = :m"), {"m": mid})
        assert discover.run()["embedded"] == 1
        assert discover.run()["embedded"] == 0

    def test_a_question_edited_into_no_question_leaves_its_topic(self, db, embedder, names, decider, monkeypatch):
        agent = _agent(db, topics=TOPICS)
        aid = str(agent["id"])
        _ask(db, aid, [f"install trouble {i}" for i in range(6)])
        _label(db)
        discover.run()
        mid = db.execute(text("SELECT CAST(message_id AS text) FROM discovered_questions LIMIT 1")).scalar()
        db.execute(text("UPDATE conversation_labels SET created_at = now() - interval '10 minutes'"))
        db.execute(text("UPDATE conversation_messages SET prompt = 'Thanks!' WHERE id = :m"), {"m": mid})
        monkeypatch.setattr(settings, "ANALYTICS_TURN_SETTLE_SECONDS", 0)
        decider.answers["answer_status"] = {"fully answered": 0.05, "not a request": 0.95}
        assert tasks.sweep()["messages"] == 1  # only the edited message is labelled again

        report = discover.run()

        assert report["embedded"] == 0 and report["dropped"] == 1
        left = db.execute(text("SELECT CAST(message_id AS text) FROM discovered_questions")).scalars().all()
        assert len(left) == 5 and mid not in left

    @pytest.mark.parametrize("replacement", ["invoice", ""])
    def test_an_edit_during_embedding_skips_only_the_stale_result(
        self, db: Connection, embedder: FakeEmbedder, replacement: str
    ) -> None:
        """Only a question that still has text should be retried on the next run."""
        aid = str(_agent(db)["id"])
        _ask(db, aid, ["install 1", "install 2"])
        _label(db)
        model = discover.load_model()
        now = datetime.datetime.now(datetime.timezone.utc)

        def edit(texts: list[str]) -> list[list[float]]:
            """Change the first prompt after discovery reads it, before the vectors are written."""
            db.execute(text("UPDATE conversation_messages SET prompt = :p WHERE prompt = 'install 1'"),
                       {"p": replacement})
            return embedder.embed_documents(texts)

        model.embed = edit
        assert discover.embed_new(model, now) == 1
        assert db.execute(text("SELECT COUNT(*) FROM discovered_questions")).scalar() == 1
        assert discover.embed_new(discover.load_model(), now) == (1 if replacement else 0)

    def test_a_message_deleted_while_it_was_embedded_is_skipped(self, db):
        agent = _agent(db)
        cid = _conversation(db, agent_id=str(agent["id"]))
        mid = _message(db, cid, 0, "gone soon")
        db.execute(text("DELETE FROM conversation_messages WHERE id = :m"), {"m": mid})
        repo = DiscoveredTopicsRepository(db)
        repo.add_questions("fake-model", [{"message_id": mid, "agent_id": str(agent["id"]), "prompt": "gone soon",
                                           "occurred_at": datetime.datetime.now(datetime.timezone.utc),
                                           "embedding": [1.0, 0.0]}])
        assert db.execute(text("SELECT COUNT(*) FROM discovered_questions")).scalar() == 0

    def test_an_agent_turned_off_is_not_grouped_or_named(self, db, embedder, monkeypatch):
        agent = _agent(db, topics=TOPICS)
        aid = str(agent["id"])
        _ask(db, aid, [f"install {i}" for i in range(6)])
        _label(db)
        monkeypatch.setattr(discover, "ask_names", lambda *a: None)
        discover.run()
        db.execute(text("UPDATE agents SET config = jsonb_set(config, '{analytics,enabled}', 'false') "
                        "WHERE id = :id"), {"id": agent["id"]})
        db.execute(text("DELETE FROM discovery_runs"))
        repo = DiscoveredTopicsRepository(db)
        assert repo.agents_due("fake-model", datetime.datetime.now(datetime.timezone.utc)) == []
        assert repo.unnamed("fake-model", 3) == []

    def test_a_lost_lock_stops_every_later_phase(self, db, embedder, names, monkeypatch):
        agent = _agent(db, topics=TOPICS)
        _ask(db, str(agent["id"]), [f"install {i}" for i in range(6)])
        _label(db)
        answers = iter([False])
        monkeypatch.setattr(tasks._Lock, "refresh", lambda self: next(answers, True))
        report = discover.run()
        assert report["embedded"] == 0 and report["grouped"] == 0 and report["named"] == 0
        assert report["lock_lost"] is True

    def test_questions_past_the_grouping_cap_still_join_their_topic(self, db, embedder, names, monkeypatch):
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MAX_QUESTIONS", 6)
        agent = _agent(db, topics=TOPICS)
        _ask(db, str(agent["id"]), [f"install trouble {i}" for i in range(9)])
        _label(db)
        discover.run()
        (topic,) = _topics(db, str(agent["id"]))
        assert topic["questions"] == 6  # what the grouping read
        assert db.execute(text("SELECT COUNT(*) FROM discovered_questions WHERE topic_id IS NULL")).scalar() == 0

    def test_older_questions_embedded_later_date_their_topic(self, db, embedder, names, monkeypatch):
        agent = _agent(db, topics=TOPICS)
        aid = str(agent["id"])
        _ask(db, aid, [f"install trouble {i}" for i in range(6)])
        _label(db)
        discover.run()
        (before,) = _topics(db, aid)
        # a backlog run: an older question about the same thing is embedded after the topic exists
        cid = _conversation(db, agent_id=aid)
        old = _message(db, cid, 0, "install trouble from long ago")
        db.execute(text("UPDATE conversation_messages SET timestamp = now() - interval '30 days' WHERE id = :m"),
                   {"m": old})
        db.execute(text(
            "INSERT INTO conversation_labels (conversation_id, message_id, user_id, agent_id, level, label, top, "
            "p_top, probabilities, schema_hash, model_version, occurred_at) VALUES (CAST(:c AS uuid), "
            "CAST(:m AS uuid), 'owner', CAST(:a AS uuid), 'turn', 'answer_status', 'fully answered', 1.0, "
            "'{\"fully answered\": 1.0}'::jsonb, 'h', 'v', now() - interval '30 days')"
        ), {"c": cid, "m": old, "a": aid})
        assert discover.run()["embedded"] == 1
        (after,) = _topics(db, aid)
        assert after["id"] == before["id"]
        assert after["first_seen"] < before["first_seen"] - datetime.timedelta(days=20)


class TestNamingBilling:
    """Exercise the real payer, allowance and run context up to the provider boundary."""

    @pytest.fixture
    def provider(self, db: Connection, monkeypatch: pytest.MonkeyPatch) -> Mock:
        """Keep all billing reads in the test transaction and stub only the task model and provider."""
        for module in ("payer", "service", "run_limits"):
            monkeypatch.setattr(f"docsgpt.quotas.{module}.db_readonly", discover.db_readonly)
        monkeypatch.setattr("docsgpt.drafter.model.drafter_model_id", lambda owner: "task-model")
        llm = Mock(model_id="upstream-model")
        llm.gen.side_effect = lambda **kwargs: current_run_billing()
        create = Mock(return_value=(llm, "task-model"))
        monkeypatch.setattr("docsgpt.llm.llm_creator.create_stateless_llm", create)
        return create

    @pytest.mark.parametrize(
        ("payer", "policy"),
        [(None, "admins"), ("adam", "admins"), ("eddie", "admins"), ("tomas", "editors"), ("alice", "locked")],
        ids=["missing", "deactivated", "editor", "viewer", "locked"],
    )
    def test_ineligible_team_payer_defers_even_with_access_off(
        self, db: Connection, provider: Mock, payer: str | None, policy: str
    ) -> None:
        """A team must have an active payer eligible under its current outside policy."""
        team, owner = _team(db)
        agent = _team_agent(db, owner, payer=payer, key=False)
        _policy(db, team, policy)
        _deactivate(db, "adam")

        assert discover.ask_names(owner, str(agent["id"]), []) is None
        provider.assert_not_called()

    def test_rechecks_the_payer_each_batch_and_resumes_with_the_replacement(
        self, db: Connection, provider: Mock, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first batch's payer leaves before the second. A newly eligible editor takes over later."""
        monkeypatch.setattr(discover, "NAME_TOPICS_PER_CALL", 1)
        team, owner = _team(db)
        aid = str(_team_agent(db, owner)["id"])
        _ask(db, aid, [f"{word} {i}" for word in ("install", "invoice") for i in range(6)])
        _label(db)
        billed = []

        def name(model: str, messages: list[dict]) -> str:
            """Remove the first payer while the model answers."""
            run = current_run_billing()
            assert run is not None
            billed.append((run.payer, run.kind, run.team_id))
            if len(billed) == 1:
                _set_role(db, team, "adam", None)
            return json.dumps({"topics": [{"key": "g1", "name": f"Group {len(billed)}"}]})

        llm = provider.return_value[0]
        llm.gen.side_effect = name
        assert discover.run()["named"] == 1
        assert billed == [("adam", "drafter", team)]
        assert db.execute(text("SELECT name_attempts FROM discovered_topics WHERE name IS NULL")).scalar_one() == 0

        _policy(db, team, "editors")
        AgentsRepository(db).update(aid, owner, {"access_payer_id": "eddie"})
        assert discover.name_new("fake-model") == 1
        assert billed == [("adam", "drafter", team), ("eddie", "drafter", team)]
        provider.assert_called_with("task-model", owner, source="insights_topics", request_id=f"insights-topics:{aid}")
        assert llm.gen.call_args.kwargs["model"] == "upstream-model"

    def test_personal_agent_uses_only_the_current_active_owner(self, db: Connection, provider: Mock) -> None:
        """A batch prepared for a former owner or for a deactivated owner cannot be billed."""
        aid = str(_agent(db)["id"])
        assert discover.ask_names("previous-owner", aid, []) is None
        _deactivate(db, "owner")
        assert discover.ask_names("owner", aid, []) is None
        provider.assert_not_called()

    def test_disabling_analytics_defers_a_pending_batch(self, db: Connection, provider: Mock) -> None:
        """An owner can disable analytics after the job selected its pending batches."""
        aid = str(_agent(db, enabled=False)["id"])
        assert discover.ask_names("owner", aid, []) is None
        provider.assert_not_called()

    def test_naming_uses_the_direct_allowance(self, db: Connection, provider: Mock) -> None:
        """Exhausting agent traffic leaves naming available until the direct quota is spent."""
        aid = str(_agent(db)["id"])
        policies = QuotaPoliciesRepository(db)
        policies.upsert(scope="user", subject_id="owner", bucket="agent", token_limit=0)
        run = discover.ask_names("owner", aid, [])
        assert (run.payer, run.kind, run.team_id) == ("owner", "drafter", None)
        policies.upsert(scope="user", subject_id="owner", bucket="direct", token_limit=0)
        assert discover.ask_names("owner", aid, []) is None
        provider.assert_called_once()

    def test_quota_spent_between_checks_defers_naming(self, db: Connection, provider: Mock) -> None:
        """A call refused by the last allowance check has not spent an attempt."""
        aid = str(_agent(db)["id"])
        QuotaPoliciesRepository(db).upsert(scope="user", subject_id="owner", bucket="direct", token_limit=1)

        def checked_call(model: str, messages: list[dict]) -> str:
            """Spend the remaining token before the LLM checks the run's limit."""
            TokenUsageRepository(db).insert(user_id="owner", prompt_tokens=1)
            run = current_run_billing()
            assert run is not None and run.limits is not None
            run.limits.check_call()
            pytest.fail("The provider must not be called after the allowance is spent")

        provider.return_value[0].gen.side_effect = checked_call
        assert discover.ask_names("owner", aid, []) is None
        provider.assert_called_once()


class TestEdges:
    def test_one_agents_failure_does_not_stop_the_others(self, db, embedder, names, monkeypatch):
        first = _agent(db, topics=TOPICS)
        second = _agent(db, topics=TOPICS)
        for agent in (first, second):
            _ask(db, str(agent["id"]), [f"install {i}" for i in range(6)])
        _label(db)
        real = discover.regroup_agent

        def flaky(
            model: discover.Model, agent_id: str, now: datetime.datetime, keep_going: Callable[[], bool]
        ) -> dict | None:
            """Fail the first agent and let the next one group normally."""
            if agent_id == str(first["id"]):
                raise RuntimeError("boom")
            return real(model, agent_id, now, keep_going)

        monkeypatch.setattr(discover, "regroup_agent", flaky)
        assert discover.run()["grouped"] == 1

    def test_two_runs_grouping_one_agent_at_once_add_its_topics_once(self, db, embedder, monkeypatch):
        """With no Redis lock, a run whose grouping read is overtaken by another's write adds no copies."""
        aid = str(_agent(db, topics=TOPICS)["id"])
        _ask(db, aid, [f"install {i}" for i in range(6)])
        _label(db)
        model = discover.load_model()
        now = datetime.datetime.now(datetime.timezone.utc)
        assert discover.embed_new(model, now) == 6
        real, other = discover.discovery.group, []

        def overtaken(*args, **kwargs):
            if not other:  # the other run groups and commits after this one read the agent's topics
                other.append(None)
                other[0] = discover.regroup_agent(model, aid, now)
            return real(*args, **kwargs)

        monkeypatch.setattr(discover.discovery, "group", overtaken)
        assert discover.regroup_agent(model, aid, now) is None
        assert other[0]["new"] == 1
        assert len(_topics(db, aid)) == 1

    @pytest.mark.parametrize("history", [False, True], ids=["grouping", "history"])
    def test_an_old_assignment_cannot_overwrite_a_reembedded_question(
        self, db: Connection, embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch, history: bool
    ) -> None:
        """An edit can get a new vector after a grouping or history page read the old one."""
        aid = str(_agent(db)["id"])
        _ask(db, aid, [f"install {i}" for i in range(6)])
        _label(db)
        if history:
            monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_MAX_QUESTIONS", 5)
        now = datetime.datetime.now(datetime.timezone.utc)
        model = discover.load_model()
        assert discover.embed_new(model, now) == 6
        read = DiscoveredTopicsRepository.questions

        def edit_after_read(repo: DiscoveredTopicsRepository, *args: Any, **kwargs: Any) -> list[dict]:
            """Replace the oldest question while the first run is computing its assignment."""
            rows = read(repo, *args, **kwargs)
            if rows and bool(kwargs.get("unassigned")) == history:
                db.execute(text("UPDATE conversation_messages SET prompt = 'invoice' WHERE prompt = 'install 5'"))
                assert discover.embed_new(model, now) == 1
            return rows

        monkeypatch.setattr(DiscoveredTopicsRepository, "questions", edit_after_read)
        assert discover.regroup_agent(model, aid, now)["new"] == 1
        unassigned = db.execute(text(
            "SELECT m.prompt FROM discovered_questions d JOIN conversation_messages m ON m.id = d.message_id "
            "WHERE d.topic_id IS NULL"
        )).scalars().all()
        assert unassigned == ["invoice"]

    def test_a_run_whose_topics_moved_meanwhile_leaves_the_newer_grouping(self, db, embedder, monkeypatch):
        """Another run that moved the agent's topic centres (same ids) wins; the stale grouping is not written."""
        aid = str(_agent(db, topics=TOPICS)["id"])
        _ask(db, aid, [f"install {i}" for i in range(6)])
        _label(db)
        model = discover.load_model()
        now = datetime.datetime.now(datetime.timezone.utc)
        discover.embed_new(model, now)
        assert discover.regroup_agent(model, aid, now)["new"] == 1
        _ask(db, aid, [f"install again {i}" for i in range(4)], ago_minutes=30)
        _label(db)
        real, other = discover.discovery.group, []

        def overtaken(*args, **kwargs):
            if not other:  # the other run embeds the new questions and moves the topic's centre
                other.append(None)
                discover.embed_new(model, now)
                other[0] = discover.regroup_agent(model, aid, now)
            return real(*args, **kwargs)

        monkeypatch.setattr(discover.discovery, "group", overtaken)
        assert discover.regroup_agent(model, aid, now) is None
        assert other[0] == {"topics": 1, "new": 0, "questions": 10}
        (topic,) = _topics(db, aid)
        assert topic["questions"] == 10

    def test_a_run_overtaken_while_it_reads_its_sample_leaves_the_newer_grouping(self, db, embedder, monkeypatch):
        """The baseline is read before the sample: a grouping committed in between is noticed, not undone."""
        aid = str(_agent(db, topics=TOPICS)["id"])
        _ask(db, aid, [f"install {i}" for i in range(6)])
        _label(db)
        model = discover.load_model()
        now = datetime.datetime.now(datetime.timezone.utc)
        discover.embed_new(model, now)
        assert discover.regroup_agent(model, aid, now)["new"] == 1
        _ask(db, aid, [f"install again {i}" for i in range(4)], ago_minutes=30)
        _label(db)
        real, other = DiscoveredTopicsRepository.questions, []

        def overtaken(self, *args, **kwargs):
            sample = real(self, *args, **kwargs)
            if not other and not kwargs.get("unassigned"):  # the other run commits right after this sample
                other.append(None)
                discover.embed_new(model, now)
                other[0] = discover.regroup_agent(model, aid, now)
            return sample

        monkeypatch.setattr(DiscoveredTopicsRepository, "questions", overtaken)
        assert discover.regroup_agent(model, aid, now) is None
        (topic,) = _topics(db, aid)
        assert topic["questions"] == 10

    def test_a_run_holding_no_lock_or_database_does_nothing(self, db, embedder, monkeypatch):
        monkeypatch.setattr(tasks._Lock, "acquire", lambda self: False)
        assert discover.run() == {"skipped": "locked"}
        monkeypatch.setattr(settings, "POSTGRES_URI", None)
        assert discover.run() == {"skipped": "POSTGRES_URI not set"}
        assert embedder.calls == 0

    def test_the_model_is_dropped_after_a_run_unless_it_is_the_instances(self, monkeypatch):
        from docsgpt.vectorstore.base import EmbeddingsSingleton

        monkeypatch.setattr(EmbeddingsSingleton, "_instances", {"fake-model": object(), "own": object()})
        monkeypatch.setattr(settings, "EMBEDDINGS_NAME", "own")
        discover.release_model("own")
        discover.release_model("fake-model")
        assert list(EmbeddingsSingleton._instances) == ["own"]
