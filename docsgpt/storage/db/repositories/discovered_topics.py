"""Repository for topic discovery: ``discovered_questions``, ``discovered_topics`` and ``discovery_runs``.

The tables need pgvector (migration 0077 leaves them out without it), so every caller checks :meth:`available`
first. Vectors go in as pgvector's text form (``'[0.1,0.2]'``) cast to the column's own type, read from the catalog
so an extension kept in another schema works, and come back as ``real[]``; no psycopg type registration is needed.
The similarity maths runs in numpy (``docsgpt.analytics.discovery``). Rows hold message ids, not text: the
questions are read from ``conversation_messages`` when they are shown or named.

These tables are not in ``docsgpt/storage/db/models.py``: they exist only where pgvector does, and nothing builds
them from the metadata.
"""

from __future__ import annotations

import datetime
import hashlib
from typing import Any, Dict, Iterable, List, Optional, Sequence

from sqlalchemy import Connection, text

from docsgpt.analytics.topics import CONTINUATIONS

#: A reply this likely to continue the turn before it, or to only thank, is not a question of its own.
NOT_A_QUESTION_P = 0.5
#: Reactions that make a message no question of its own: the follow-ups ``topic_effective`` reads plus thanks.
NOT_A_QUESTION_REACTIONS = (*CONTINUATIONS, "thanks or confirmation")
#: ``answer_status`` options that count a turn as not (fully) answered.
NOT_ANSWERED = ("partially answered", "declined, no information", "asked a clarifying question")
#: The prefix stored as a hash and used as the input to discovery embeddings.
EMBED_CHARS = 1000
#: Characters of a question read for an example or a name.
EXAMPLE_CHARS = 300
_WEEK_SECONDS = 7 * 24 * 3600
# A message can change after its vector was saved. Until the next run replaces or drops it,
# leave it out of grouping, counts and examples. Compare only the text that was embedded.
_EMBEDDED_TEXT = f"LEFT(m.prompt, {EMBED_CHARS})"
_CURRENT_QUESTIONS = f"""discovered_questions d JOIN conversation_messages m
    ON m.id = d.message_id AND d.prompt_hash = md5({_EMBEDDED_TEXT})"""

#: SQL: user message ``m``, with its ``answer_status`` row ``a``, is a question of its own: labelled a request,
#: with text, not a reply that mostly continues the turn before it or only thanks, and not chit-chat. Its
#: parameters are ``p`` (``NOT_A_QUESTION_P``) and ``reactions`` (``NOT_A_QUESTION_REACTIONS``).
_QUESTION = """(
    a.label = 'answer_status'
    AND COALESCE((a.probabilities->>'not a request')::float8, 0) < :p
    AND btrim(COALESCE(m.prompt, '')) <> ''
    AND NOT EXISTS (
        SELECT 1 FROM conversation_labels r
        WHERE r.reply_message_id = a.message_id AND r.label = 'reaction'
          AND (SELECT COALESCE(SUM(v.value::float8), 0)
               FROM jsonb_each_text(r.probabilities) AS v(key, value)
               WHERE v.key = ANY(CAST(:reactions AS text[]))) >= :p
    )
    AND NOT EXISTS (
        SELECT 1 FROM conversation_labels t
        WHERE t.message_id = a.message_id AND t.label = 'request_type' AND t.top = 'chit-chat'
          AND t.p_top >= :p
    )
)"""


def prompt_hash(prompt: str) -> str:
    """The md5 of a question's text as read for embedding; equal to Postgres ``md5()`` of the same text."""
    return hashlib.md5(prompt.encode("utf-8"), usedforsecurity=False).hexdigest()


def vector_literal(values: Iterable[float]) -> str:
    """pgvector's text form of ``values``: ``[0.1,0.2]``."""
    return "[" + ",".join(repr(float(v)) for v in values) + "]"


class DiscoveredTopicsRepository:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._vector: Optional[str] = None

    # ---- schema ------------------------------------------------------------------------------------------------

    def available(self) -> bool:
        """Whether migration 0077 created the tables (it does only where pgvector is)."""
        return bool(self._conn.execute(text("SELECT to_regclass('discovered_questions') IS NOT NULL")).scalar())

    def _vector_type(self) -> str:
        """The embedding column's type as SQL, schema-qualified when the extension is off the search path."""
        if self._vector is None:
            self._vector = self._conn.execute(
                text(
                    "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                    "WHERE attrelid = 'discovered_questions'::regclass AND attname = 'embedding'"
                )
            ).scalar()
        return self._vector

    # ---- what to embed -----------------------------------------------------------------------------------------

    def candidates(self, model: str, since: datetime.datetime, limit: int, chars: int) -> List[dict]:
        """Labelled user questions of agents with analytics on, not yet embedded with ``model``, newest first.

        A turn counts once the sweep labelled it (``answer_status``) and is a request (``not a request`` under
        ``NOT_A_QUESTION_P``); a reply that mostly continues the turn before it (a follow-up, a re-ask, a
        correction, a clarification) or only thanks is left out, as is chit-chat (``request_type``). A row embedded
        with another model, or from text since rewritten in place (its ``prompt_hash`` no longer matches), is a
        candidate again.

        Args:
            model: The discovery model.
            since: The oldest message time read.
            limit: Most rows.
            chars: Characters of each question returned.

        Returns:
            ``message_id``, ``conversation_id``, ``agent_id``, ``prompt``, ``occurred_at``.
        """
        result = self._conn.execute(
            text(
                f"""
                SELECT CAST(a.message_id AS text) AS message_id, CAST(a.conversation_id AS text) AS conversation_id,
                       CAST(a.agent_id AS text) AS agent_id, LEFT(m.prompt, :chars) AS prompt, a.occurred_at
                FROM conversation_labels a
                JOIN conversation_messages m ON m.id = a.message_id
                JOIN agents ag ON ag.id = a.agent_id
                WHERE a.agent_id IS NOT NULL AND a.occurred_at >= :since AND {_QUESTION}
                  AND COALESCE(ag.config->'analytics'->>'enabled', 'true') <> 'false'
                  AND NOT EXISTS (
                      SELECT 1 FROM discovered_questions d
                      WHERE d.message_id = a.message_id AND d.model = :model
                        AND d.prompt_hash = md5(LEFT(m.prompt, :chars))
                  )
                ORDER BY a.occurred_at DESC, a.message_id
                LIMIT :limit
                """
            ),
            {"model": model, "since": since, "limit": int(limit), "chars": int(chars), "p": NOT_A_QUESTION_P,
             "reactions": list(NOT_A_QUESTION_REACTIONS)},
        )
        return [dict(row._mapping) for row in result.fetchall()]

    def drop_unqualified(self, since: datetime.datetime, chars: int) -> int:
        """Delete embedded questions from ``since`` on that :meth:`candidates` would no longer pick.

        A message edited in place, or labelled again, can stop being a question of its own (``Thanks!``); its
        embedding then leaves its topic's counts. So does one whose text changed since it was embedded (its
        ``prompt_hash`` no longer matches): it is embedded again from the new text if it still is a question.
        An agent with analytics off keeps its rows; :meth:`candidates` adds none for it.

        Args:
            since: The oldest message time read, as for :meth:`candidates`.
            chars: Characters of each question embedded, as for :meth:`candidates`.

        Returns:
            Rows deleted.
        """
        deleted = self._conn.execute(
            text(
                f"""
                DELETE FROM discovered_questions d
                WHERE d.occurred_at >= :since
                  AND NOT EXISTS (
                      SELECT 1 FROM conversation_messages m
                      JOIN conversation_labels a ON a.message_id = m.id
                      WHERE m.id = d.message_id AND d.prompt_hash = md5(LEFT(m.prompt, :chars)) AND {_QUESTION}
                  )
                """
            ),
            {"since": since, "chars": int(chars), "p": NOT_A_QUESTION_P,
             "reactions": list(NOT_A_QUESTION_REACTIONS)},
        ).rowcount
        return int(deleted or 0)

    def add_questions(self, model: str, rows: Sequence[Dict[str, Any]]) -> int:
        """Store embedded questions, replacing a row of another model.

        Args:
            model: The model that embedded them.
            rows: ``message_id``, ``agent_id``, ``occurred_at``, ``prompt`` (the text embedded), ``embedding``
                (floats), ``topic_id`` (or None) and ``similarity`` (or None).

        Returns:
            Rows stored. A message deleted or rewritten during embedding is skipped.
        """
        if not rows:
            return 0
        vector = self._vector_type()
        result = self._conn.execute(
            text(
                f"""
                INSERT INTO discovered_questions
                    (message_id, conversation_id, agent_id, model, embedding, prompt_hash, topic_id, similarity,
                     occurred_at)
                SELECT m.id, m.conversation_id, CAST(:agent_id AS uuid), :model, CAST(:embedding AS {vector}),
                       :prompt_hash, CAST(:topic_id AS uuid), :similarity, :occurred_at
                FROM conversation_messages m
                WHERE m.id = CAST(:message_id AS uuid) AND md5({_EMBEDDED_TEXT}) = :prompt_hash
                ON CONFLICT (message_id) DO UPDATE SET
                    conversation_id = EXCLUDED.conversation_id, agent_id = EXCLUDED.agent_id,
                    model = EXCLUDED.model, embedding = EXCLUDED.embedding, prompt_hash = EXCLUDED.prompt_hash,
                    topic_id = EXCLUDED.topic_id, similarity = EXCLUDED.similarity,
                    occurred_at = EXCLUDED.occurred_at, created_at = now()
                """
            ),
            [
                {"message_id": r["message_id"], "agent_id": r["agent_id"], "model": model,
                 "embedding": vector_literal(r["embedding"]), "prompt_hash": prompt_hash(r["prompt"]),
                 "topic_id": r.get("topic_id"), "similarity": r.get("similarity"), "occurred_at": r["occurred_at"]}
                for r in rows
            ],
        )
        return result.rowcount

    # ---- grouping ----------------------------------------------------------------------------------------------

    def agents_due(self, model: str, grouped_before: datetime.datetime) -> List[str]:
        """Agents with analytics on and questions under ``model`` never grouped with it, or last grouped before
        ``grouped_before``. An agent turned off keeps its topics, but is not grouped again."""
        result = self._conn.execute(
            text(
                """
                SELECT CAST(q.agent_id AS text) AS agent_id
                FROM (SELECT DISTINCT agent_id FROM discovered_questions WHERE model = :model) q
                JOIN agents ag ON ag.id = q.agent_id
                LEFT JOIN discovery_runs r ON r.agent_id = q.agent_id
                WHERE COALESCE(ag.config->'analytics'->>'enabled', 'true') <> 'false'
                  AND (r.agent_id IS NULL OR r.model <> :model OR r.grouped_at < :before)
                ORDER BY r.grouped_at NULLS FIRST, q.agent_id
                """
            ),
            {"model": model, "before": grouped_before},
        )
        return [row.agent_id for row in result.fetchall()]

    def count_conversations(self, agent_id: str, model: str, since: datetime.datetime) -> int:
        """Distinct conversations among the agent's questions under ``model`` since ``since``."""
        return int(self._conn.execute(
            text(
                f"SELECT COUNT(DISTINCT d.conversation_id) FROM {_CURRENT_QUESTIONS} "
                "WHERE agent_id = CAST(:a AS uuid) AND model = :model AND occurred_at >= :since"
            ),
            {"a": agent_id, "model": model, "since": since},
        ).scalar() or 0)

    def questions(self, agent_id: str, model: str, since: datetime.datetime,
                  limit: Optional[int] = None, *, until: Optional[datetime.datetime] = None,
                  unassigned: bool = False, before: Optional[tuple[datetime.datetime, str]] = None) -> List[dict]:
        """The agent's embedded questions under ``model`` in ``[since, until)``, newest first.

        Args:
            agent_id: Agent whose questions to read.
            model: Model that embedded them.
            since: Inclusive start time.
            limit: Maximum page size.
            until: Exclusive end time.
            unassigned: Only those in no topic.
            before: Last page's final (time, message ID), excluded from this page.

        Returns:
            ``message_id``, ``conversation_id``, ``embedding`` (floats), ``topic_id``, ``occurred_at``, ``prompt_hash``.
        """
        extra = (" AND occurred_at < :until" if until is not None else "") + (
            " AND topic_id IS NULL" if unassigned else "")
        params = {"a": agent_id, "model": model, "since": since, "until": until, "limit": int(limit) if limit else None}
        if before is not None:
            extra += " AND (occurred_at, d.message_id) < (:before, CAST(:before_id AS uuid))"
            params["before"], params["before_id"] = before
        result = self._conn.execute(
            text(
                f"""
                SELECT CAST(message_id AS text) AS message_id, CAST(d.conversation_id AS text) AS conversation_id,
                       CAST(embedding AS real[]) AS embedding, CAST(topic_id AS text) AS topic_id, occurred_at,
                       prompt_hash
                FROM {_CURRENT_QUESTIONS}
                WHERE agent_id = CAST(:a AS uuid) AND model = :model AND occurred_at >= :since{extra}
                ORDER BY occurred_at DESC, d.message_id DESC
                LIMIT :limit
                """
            ),
            params,
        )
        return [dict(row._mapping) for row in result.fetchall()]

    def centroids(self, agent_ids: Iterable[str], model: str) -> Dict[str, Dict[str, List[float]]]:
        """Each agent's topic centres under ``model``: ``{agent_id: {topic_id: centroid}}``."""
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return {}
        result = self._conn.execute(
            text(
                """
                SELECT CAST(agent_id AS text) AS agent_id, CAST(id AS text) AS id,
                       CAST(centroid AS real[]) AS centroid
                FROM discovered_topics
                WHERE agent_id = ANY(CAST(:ids AS uuid[])) AND model = :model
                ORDER BY id
                """
            ),
            {"ids": ids, "model": model},
        )
        out: Dict[str, Dict[str, List[float]]] = {}
        for row in result.fetchall():
            out.setdefault(row.agent_id, {})[row.id] = list(row.centroid)
        return out

    def lock_agent(self, agent_id: str) -> None:
        """Serialize grouping and naming writes for this agent until the transaction ends.

        A transaction lock, not a session one: behind a transaction-mode pooler a session lock can be taken on
        one server connection and left held on it.
        """
        self._conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('discovered_topics:' || :a))"), {"a": agent_id}
        )

    def save_grouping(self, agent_id: str, model: str, groups: Sequence[Dict[str, Any]],
                      now: datetime.datetime, questions: int) -> List[str]:
        """Write one grouping: matched topics updated, new ones added, the agent's topics of another model dropped.

        Args:
            agent_id: The agent.
            model: The model the grouping used.
            groups: Per group ``id`` (the stored topic it kept, or None for a new one), ``centroid``, ``questions``
                and ``conversations``.
            now: The grouping's time (``last_seen``, and ``first_seen`` of a new topic).
            questions: Questions the grouping read, for ``discovery_runs``.

        Returns:
            Each group's topic id, in order.
        """
        vector = self._vector_type()
        self._conn.execute(
            text("DELETE FROM discovered_topics WHERE agent_id = CAST(:a AS uuid) AND model <> :model"),
            {"a": agent_id, "model": model},
        )
        ids: List[str] = []
        for g in groups:
            params = {"a": agent_id, "model": model, "c": vector_literal(g["centroid"]), "q": int(g["questions"]),
                      "n": int(g["conversations"]), "now": now, "id": g.get("id")}
            if g.get("id"):
                self._conn.execute(
                    text(
                        f"""
                        UPDATE discovered_topics SET centroid = CAST(:c AS {vector}), questions = :q,
                               conversations = :n, last_seen = :now, updated_at = now()
                        WHERE id = CAST(:id AS uuid) AND agent_id = CAST(:a AS uuid)
                        """
                    ),
                    params,
                )
                ids.append(str(g["id"]))
            else:
                ids.append(str(self._conn.execute(
                    text(
                        f"""
                        INSERT INTO discovered_topics
                            (agent_id, model, centroid, questions, conversations, first_seen, last_seen)
                        VALUES (CAST(:a AS uuid), :model, CAST(:c AS {vector}), :q, :n, :now, :now)
                        RETURNING id
                        """
                    ),
                    params,
                ).scalar()))
        self._conn.execute(
            text(
                """
                INSERT INTO discovery_runs (agent_id, model, grouped_at, questions)
                VALUES (CAST(:a AS uuid), :model, :now, :q)
                ON CONFLICT (agent_id) DO UPDATE SET model = EXCLUDED.model, grouped_at = EXCLUDED.grouped_at,
                    questions = EXCLUDED.questions
                """
            ),
            {"a": agent_id, "model": model, "now": now, "q": int(questions)},
        )
        return ids

    def settle_first_seen(self, agent_id: str, model: str) -> None:
        """Date each of the agent's topics by its earliest question, when that is earlier than recorded.

        A topic is first seen when its first question was asked, not when a grouping found it: on an agent
        with weeks of traffic, the first grouping's topics are not all new.
        """
        self._conn.execute(
            text(
                f"""
                UPDATE discovered_topics t SET first_seen = q.first
                FROM (SELECT topic_id, MIN(occurred_at) AS first FROM {_CURRENT_QUESTIONS}
                      WHERE agent_id = CAST(:a AS uuid) AND model = :model AND topic_id IS NOT NULL
                      GROUP BY topic_id) q
                WHERE t.id = q.topic_id AND q.first < t.first_seen
                """
            ),
            {"a": agent_id, "model": model},
        )

    def set_topics(self, model: str, assignments: Sequence[tuple[dict, Optional[str], Optional[float]]]) -> int:
        """Assign only the embeddings sampled by the grouping, leaving newer revisions alone.

        Args:
            model: Model used to compute the assignments.
            assignments: Each row from ``questions()`` with its topic ID and similarity, both None for no match.

        Returns:
            Number of sampled questions still present under the same model and prompt hash.
        """
        if not assignments:
            return 0
        rows, topics, sims = zip(*assignments)
        result = self._conn.execute(
            text(
                """
                UPDATE discovered_questions d SET topic_id = u.topic_id, similarity = u.similarity
                FROM unnest(CAST(:ids AS uuid[]), CAST(:hashes AS text[]),
                            CAST(:topics AS uuid[]), CAST(:sims AS real[]))
                    AS u(message_id, prompt_hash, topic_id, similarity)
                WHERE d.message_id = u.message_id AND d.model = :model AND d.prompt_hash = u.prompt_hash
                """
            ),
            {"model": model, "ids": [r["message_id"] for r in rows], "hashes": [r["prompt_hash"] for r in rows],
             "topics": list(topics), "sims": list(sims)},
        )
        return int(result.rowcount or 0)

    # ---- naming ------------------------------------------------------------------------------------------------

    def unnamed(self, model: str, max_attempts: int) -> List[dict]:
        """Topics waiting for a name, of agents with analytics on, with the agent's owner and name, oldest agent first.

        The privacy threshold is checked when reading the examples, since conversations can change between batches.

        Returns:
            ``id``, ``agent_id``, ``owner`` (the agent's ``user_id``) and ``agent_name``.
        """
        result = self._conn.execute(
            text(
                """
                SELECT CAST(t.id AS text) AS id, CAST(t.agent_id AS text) AS agent_id, a.user_id AS owner,
                       a.name AS agent_name
                FROM discovered_topics t JOIN agents a ON a.id = t.agent_id
                WHERE t.model = :model AND t.name IS NULL AND t.name_attempts < :attempts
                  AND COALESCE(a.config->'analytics'->>'enabled', 'true') <> 'false'
                ORDER BY a.created_at, t.agent_id, t.questions DESC, t.id
                """
            ),
            {"model": model, "attempts": int(max_attempts)},
        )
        return [dict(row._mapping) for row in result.fetchall()]

    def examples(
        self, topic_ids: Iterable[str], per_topic: int, chars: int = EXAMPLE_CHARS, *, min_conversations: int
    ) -> Dict[str, List[str]]:
        """Read examples only for topics that still meet the privacy threshold.

        Count distinct conversations in the same snapshot as the examples, before deduplicating questions.
        A question rewritten in place no longer belongs to its old group. Check the embedded prefix
        before trimming it, so examples never include text outside that prefix.

        Returns:
            ``{topic_id: [question]}``, distinct questions closest to the centre first.
        """
        ids = list(dict.fromkeys(topic_ids))
        if not ids:
            return {}
        result = self._conn.execute(
            text(
                f"""
                WITH live AS (
                    SELECT d.topic_id, d.message_id, d.conversation_id, d.similarity,
                           btrim({_EMBEDDED_TEXT}) AS prompt
                    FROM {_CURRENT_QUESTIONS}
                    WHERE d.topic_id = ANY(CAST(:ids AS uuid[]))
                ), eligible AS (
                    SELECT topic_id FROM live
                    GROUP BY topic_id HAVING COUNT(DISTINCT conversation_id) >= :minimum
                )
                SELECT topic_id, prompt FROM (
                    SELECT CAST(x.topic_id AS text) AS topic_id, x.prompt,
                           ROW_NUMBER() OVER (PARTITION BY x.topic_id ORDER BY x.similarity DESC, x.message_id) AS n
                    FROM (
                        SELECT DISTINCT ON (topic_id, lower(prompt))
                               topic_id, message_id, similarity, LEFT(prompt, :chars) AS prompt
                        FROM live JOIN eligible USING (topic_id)
                        ORDER BY topic_id, lower(prompt), similarity DESC, message_id
                    ) x
                ) ranked
                WHERE n <= :per
                ORDER BY topic_id, n
                """
            ),
            {"ids": ids, "per": int(per_topic), "chars": int(chars), "minimum": int(min_conversations)},
        )
        out: Dict[str, List[str]] = {}
        for row in result.fetchall():
            out.setdefault(row.topic_id, []).append(row.prompt)
        return out

    def names(self, agent_id: str, model: str) -> List[str]:
        """The agent's discovered topic names given so far."""
        result = self._conn.execute(
            text("SELECT name FROM discovered_topics WHERE agent_id = CAST(:a AS uuid) AND model = :model "
                 "AND name IS NOT NULL ORDER BY name"),
            {"a": agent_id, "model": model},
        )
        return [row.name for row in result.fetchall()]

    def set_name(self, topic_id: str, name: str, description: str) -> bool:
        """Save the first name for a topic and return whether this run set it."""
        result = self._conn.execute(
            text("UPDATE discovered_topics SET name = :name, description = :d, named_at = now(), "
                 "name_attempts = name_attempts + 1, updated_at = now() "
                 "WHERE id = CAST(:id AS uuid) AND name IS NULL"),
            {"id": topic_id, "name": name, "d": description},
        )
        return result.rowcount == 1

    def name_failed(self, topic_ids: Iterable[str]) -> None:
        """Count failed attempts only for topics still waiting for a name."""
        ids = list(topic_ids)
        if ids:
            self._conn.execute(
                text("UPDATE discovered_topics SET name_attempts = name_attempts + 1, updated_at = now() "
                     "WHERE id = ANY(CAST(:ids AS uuid[])) AND name IS NULL"),
                {"ids": ids},
            )

    # ---- reads for Insights and the digest ---------------------------------------------------------------------

    def topics(self, agent_id: str, model: str) -> List[dict]:
        """The agent's discovered topics under ``model``.

        Returns:
            ``id``, ``name``, ``description``, ``questions``, ``conversations``, ``first_seen``, ``last_seen``,
            ``promoted_topic_id``, ``promoted_at``.
        """
        result = self._conn.execute(
            text(
                """
                SELECT CAST(id AS text) AS id, name, description, questions, conversations, first_seen, last_seen,
                       promoted_topic_id, promoted_at
                FROM discovered_topics WHERE agent_id = CAST(:a AS uuid) AND model = :model
                ORDER BY questions DESC, id
                """
            ),
            {"a": agent_id, "model": model},
        )
        return [dict(row._mapping) for row in result.fetchall()]

    def grouped_at(self, agent_id: str, model: str) -> Optional[datetime.datetime]:
        """When the agent's questions were last grouped with ``model``; None before the first grouping."""
        return self._conn.execute(
            text("SELECT grouped_at FROM discovery_runs WHERE agent_id = CAST(:a AS uuid) AND model = :model"),
            {"a": agent_id, "model": model},
        ).scalar()

    def topic(self, topic_id: str) -> Optional[dict]:
        """One topic: ``id``, ``agent_id``, ``model``, ``name``, ``description``, ``promoted_topic_id``."""
        row = self._conn.execute(
            text(
                "SELECT CAST(id AS text) AS id, CAST(agent_id AS text) AS agent_id, model, name, description, "
                "promoted_topic_id FROM discovered_topics WHERE id = CAST(:id AS uuid)"
            ),
            {"id": topic_id},
        ).first()
        return dict(row._mapping) if row else None

    def weekly_counts(self, agent_id: str, model: str, now: datetime.datetime, weeks: int) -> Dict[str, Any]:
        """Questions per topic per week, week 0 being the 7 days up to ``now``, and how far back data goes.

        Returns:
            ``{"topics": {topic_id: [week 0, week 1, ...]}, "total": [...], "unassigned": [...],
            "oldest": datetime or None}``, each list ``weeks + 1`` long.
        """
        params = {"a": agent_id, "model": model, "now": now, "span": (weeks + 1) * _WEEK_SECONDS,
                  "week": _WEEK_SECONDS}
        result = self._conn.execute(
            text(
                f"""
                SELECT CAST(topic_id AS text) AS topic_id,
                       FLOOR(EXTRACT(EPOCH FROM (:now - occurred_at)) / :week)::int AS week, COUNT(*) AS n
                FROM {_CURRENT_QUESTIONS}
                WHERE agent_id = CAST(:a AS uuid) AND model = :model AND occurred_at <= :now
                  AND occurred_at > :now - make_interval(secs => :span)
                GROUP BY 1, 2
                """
            ),
            params,
        )
        size = weeks + 1
        topics: Dict[str, List[int]] = {}
        total = [0] * size
        unassigned = [0] * size
        for row in result.fetchall():
            if not 0 <= row.week < size:
                continue
            total[row.week] += int(row.n)
            if row.topic_id is None:
                unassigned[row.week] += int(row.n)
            else:
                topics.setdefault(row.topic_id, [0] * size)[row.week] += int(row.n)
        oldest = self._conn.execute(
            text(f"SELECT MIN(occurred_at) FROM {_CURRENT_QUESTIONS} WHERE agent_id = CAST(:a AS uuid) "
                 "AND model = :model"),
            params,
        ).scalar()
        return {"topics": topics, "total": total, "unassigned": unassigned, "oldest": oldest}

    def not_answered(self, agent_id: str, model: str, since: datetime.datetime,
                     schema_hash: str) -> Dict[str, Dict[str, float]]:
        """Per topic, the expected not-answered turns among its questions since ``since``, and how many were labelled.

        Returns:
            ``{topic_id: {"expected": float, "labelled": int}}``.
        """
        result = self._conn.execute(
            text(
                f"""
                SELECT CAST(d.topic_id AS text) AS topic_id, COUNT(*) AS labelled,
                       SUM((SELECT COALESCE(SUM(v.value::float8), 0)
                            FROM jsonb_each_text(l.probabilities) AS v(key, value)
                            WHERE v.key = ANY(CAST(:options AS text[])))) AS expected
                FROM {_CURRENT_QUESTIONS}
                JOIN conversation_labels l
                    ON l.message_id = d.message_id AND l.label = 'answer_status' AND l.schema_hash = :schema_hash
                WHERE d.agent_id = CAST(:a AS uuid) AND d.model = :model AND d.topic_id IS NOT NULL
                  AND d.occurred_at >= :since
                GROUP BY d.topic_id
                """
            ),
            {"a": agent_id, "model": model, "since": since, "schema_hash": schema_hash,
             "options": list(NOT_ANSWERED)},
        )
        return {row.topic_id: {"expected": float(row.expected or 0), "labelled": int(row.labelled)}
                for row in result.fetchall()}

    def promote(self, topic_id: str, owner_topic_id: str) -> None:
        """Record that ``topic_id`` became the agent's own topic ``owner_topic_id``."""
        self._conn.execute(
            text("UPDATE discovered_topics SET promoted_topic_id = :p, promoted_at = now(), updated_at = now() "
                 "WHERE id = CAST(:id AS uuid)"),
            {"id": topic_id, "p": owner_topic_id},
        )

    # ---- retention ---------------------------------------------------------------------------------------------

    def purge_older_than(self, days: int) -> Dict[str, int]:
        """Delete questions older than ``days`` by message time, then topics not seen since, with none left."""
        cutoff = {"days": int(days)}
        questions = self._conn.execute(
            text("DELETE FROM discovered_questions WHERE occurred_at < now() - make_interval(days => :days)"),
            cutoff,
        ).rowcount
        topics = self._conn.execute(
            text(
                """
                DELETE FROM discovered_topics t
                WHERE t.last_seen < now() - make_interval(days => :days)
                  AND NOT EXISTS (SELECT 1 FROM discovered_questions d WHERE d.topic_id = t.id)
                """
            ),
            cutoff,
        ).rowcount
        return {"questions": int(questions or 0), "topics": int(topics or 0)}
