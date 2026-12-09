"""Topic discovery against a real schema with pgvector: what is embedded, how groups keep their ids, naming."""

from __future__ import annotations

import contextlib
import datetime
import json
import zlib

import numpy as np
import pytest
from sqlalchemy import text

from docsgpt.analytics import discover, tasks
from docsgpt.core.settings import settings
from docsgpt.decisions.testing import FakeDecider, installed
from docsgpt.storage.db.repositories.discovered_topics import DiscoveredTopicsRepository
from tests.analytics.test_sweep import ANSWERS, TOPICS, _agent, _conversation, _message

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
