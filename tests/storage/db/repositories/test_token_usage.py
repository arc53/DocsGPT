"""Tests for TokenUsageRepository against a real Postgres instance."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository


def _repo(conn) -> TokenUsageRepository:
    return TokenUsageRepository(conn)


def _now():
    return datetime.now(timezone.utc)


class TestInsert:
    def test_inserts_row(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(user_id="u1", prompt_tokens=10, generated_tokens=5)
        total = repo.sum_tokens_in_range(
            start=_now() - timedelta(minutes=1), end=_now() + timedelta(minutes=1), user_id="u1"
        )
        assert total == 15

    def test_insert_with_api_key(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(api_key="key-1", prompt_tokens=20, generated_tokens=10)
        total = repo.sum_tokens_in_range(
            start=_now() - timedelta(minutes=1), end=_now() + timedelta(minutes=1), api_key="key-1"
        )
        assert total == 30

    def test_cost_defaults_to_zero_and_round_trips(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(user_id="u-cost", prompt_tokens=1, generated_tokens=1)
        repo.insert(user_id="u-cost", prompt_tokens=1, generated_tokens=1, cost=0.00012345)
        costs = pg_conn.execute(
            text("SELECT cost FROM token_usage WHERE user_id = 'u-cost' ORDER BY id")
        ).scalars().all()
        assert [float(c) for c in costs] == [0.0, 0.00012345]


class TestRollupExclusion:
    def test_sum_tokens_ignores_schedule_rollups(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(user_id="u-roll", prompt_tokens=10, generated_tokens=5, source="agent_stream")
        repo.insert(user_id="u-roll", prompt_tokens=10, generated_tokens=5, source="schedule")
        total = repo.sum_tokens_in_range(
            start=_now() - timedelta(minutes=1), end=_now() + timedelta(minutes=1), user_id="u-roll"
        )
        assert total == 15


class TestUsageTotals:
    def _seed(self, repo):
        repo.insert(user_id="u-tot", prompt_tokens=100, generated_tokens=10, cost=0.5)
        repo.insert(user_id="u-tot", api_key="k", prompt_tokens=20, generated_tokens=2, cost=0.25)
        repo.insert(user_id="u-tot", prompt_tokens=7, generated_tokens=0, cost=0.125, source="title")
        # A keyless agent (or workflow node): an agent id without a key.
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        agent = AgentsRepository(repo._conn).create("u-tot", "keyless", "draft")
        repo.insert(
            user_id="u-tot", agent_id=str(agent["id"]),
            prompt_tokens=4, generated_tokens=0, cost=0.0625,
        )
        repo.insert(user_id="u-tot", prompt_tokens=999, generated_tokens=0, source="schedule")
        repo.insert(user_id="u-other", prompt_tokens=999, generated_tokens=0, cost=9)
        repo.insert(
            user_id="u-tot", prompt_tokens=999, generated_tokens=0, cost=9,
            timestamp=_now() - timedelta(days=40),
        )

    @pytest.mark.parametrize(
        "bucket, expected",
        [("all", (143, 0.9375)), ("direct", (117, 0.625)), ("agent", (26, 0.3125))],
    )
    def test_totals_per_bucket(self, pg_conn, bucket, expected):
        repo = _repo(pg_conn)
        self._seed(repo)
        assert repo.usage_totals(user_id="u-tot", start=_now() - timedelta(days=1), bucket=bucket) == expected

    def test_no_usage_is_zero(self, pg_conn):
        assert _repo(pg_conn).usage_totals(user_id="nobody", start=_now() - timedelta(days=1)) == (0, 0.0)

    def test_unknown_bucket_rejected(self, pg_conn):
        with pytest.raises(ValueError):
            _repo(pg_conn).usage_totals(user_id="u", start=_now(), bucket="nope")


class TestReassignApiKey:
    def test_rewrites_and_preserves_rate_limit_window(self, pg_conn):
        # Rotating an agent key must carry the running 24h usage window over
        # to the new key so rotation cannot be used to reset the limit.
        repo = _repo(pg_conn)
        repo.insert(api_key="tu-old", prompt_tokens=20, generated_tokens=10)
        repo.insert(api_key="tu-other", prompt_tokens=1, generated_tokens=1)

        moved = repo.reassign_api_key(old_key="tu-old", new_key="tu-new")
        assert moved == 1

        window = dict(
            start=_now() - timedelta(minutes=1), end=_now() + timedelta(minutes=1)
        )
        assert repo.sum_tokens_in_range(api_key="tu-old", **window) == 0
        assert repo.sum_tokens_in_range(api_key="tu-new", **window) == 30
        # Unrelated key untouched.
        assert repo.sum_tokens_in_range(api_key="tu-other", **window) == 2

    def test_noop_on_blank_keys(self, pg_conn):
        repo = _repo(pg_conn)
        assert repo.reassign_api_key(old_key="", new_key="x") == 0
        assert repo.reassign_api_key(old_key="x", new_key="") == 0


class TestModelId:
    def _latest_model_id(self, conn, user_id):
        return conn.execute(
            text(
                "SELECT model_id FROM token_usage "
                "WHERE user_id = :u ORDER BY id DESC LIMIT 1"
            ),
            {"u": user_id},
        ).scalar_one()

    def test_persists_model_id(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(user_id="u-model", prompt_tokens=1, generated_tokens=1, model_id="gpt-4o")
        assert self._latest_model_id(pg_conn, "u-model") == "gpt-4o"

    def test_persists_byom_uuid_model_id(self, pg_conn):
        repo = _repo(pg_conn)
        uuid_id = "11111111-1111-1111-1111-111111111111"
        repo.insert(user_id="u-byom", prompt_tokens=1, generated_tokens=1, model_id=uuid_id)
        assert self._latest_model_id(pg_conn, "u-byom") == uuid_id

    def test_model_id_defaults_to_null(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(user_id="u-nomodel", prompt_tokens=1, generated_tokens=1)
        assert self._latest_model_id(pg_conn, "u-nomodel") is None


class TestSumTokensInRange:
    def test_sums_correctly(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(user_id="u1", prompt_tokens=10, generated_tokens=5)
        repo.insert(user_id="u1", prompt_tokens=20, generated_tokens=10)
        repo.insert(user_id="u2", prompt_tokens=100, generated_tokens=50)
        total = repo.sum_tokens_in_range(
            start=_now() - timedelta(minutes=1), end=_now() + timedelta(minutes=1), user_id="u1"
        )
        assert total == 45

    def test_returns_zero_when_no_rows(self, pg_conn):
        repo = _repo(pg_conn)
        total = repo.sum_tokens_in_range(
            start=_now() - timedelta(minutes=1), end=_now() + timedelta(minutes=1), user_id="nobody"
        )
        assert total == 0

    def test_respects_time_range(self, pg_conn):
        repo = _repo(pg_conn)
        old = _now() - timedelta(hours=48)
        repo.insert(user_id="u1", prompt_tokens=100, generated_tokens=0, timestamp=old)
        repo.insert(user_id="u1", prompt_tokens=10, generated_tokens=0)
        total = repo.sum_tokens_in_range(
            start=_now() - timedelta(hours=1), end=_now() + timedelta(minutes=1), user_id="u1"
        )
        assert total == 10


class TestCountInRange:
    def test_counts_rows(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(user_id="u1", prompt_tokens=1, generated_tokens=1)
        repo.insert(user_id="u1", prompt_tokens=1, generated_tokens=1)
        repo.insert(user_id="u2", prompt_tokens=1, generated_tokens=1)
        count = repo.count_in_range(
            start=_now() - timedelta(minutes=1), end=_now() + timedelta(minutes=1), user_id="u1"
        )
        assert count == 2

    def test_filters_by_api_key(self, pg_conn):
        repo = _repo(pg_conn)
        repo.insert(api_key="k1", prompt_tokens=1, generated_tokens=1)
        repo.insert(api_key="k2", prompt_tokens=1, generated_tokens=1)
        count = repo.count_in_range(
            start=_now() - timedelta(minutes=1), end=_now() + timedelta(minutes=1), api_key="k1"
        )
        assert count == 1

    def test_distinct_request_id_collapses_multi_call_stream(self, pg_conn):
        """A multi-tool agent run produces N rows with the same
        ``request_id`` but counts as one user request."""
        repo = _repo(pg_conn)
        rid = "req-multi-1"
        # 4 LLM calls within a single user request.
        for _ in range(4):
            repo.insert(
                user_id="u-multi",
                prompt_tokens=10,
                generated_tokens=20,
                request_id=rid,
            )
        # And a separate request from the same user.
        repo.insert(
            user_id="u-multi",
            prompt_tokens=5,
            generated_tokens=5,
            request_id="req-multi-2",
        )
        count = repo.count_in_range(
            start=_now() - timedelta(minutes=1),
            end=_now() + timedelta(minutes=1),
            user_id="u-multi",
        )
        assert count == 2

    def test_excludes_side_channel_sources(self, pg_conn):
        """Title / compression / rag_condense / fallback rows don't tick
        the request limit — only ``agent_stream`` rows count.
        """
        repo = _repo(pg_conn)
        for src in ("title", "compression", "rag_condense", "fallback"):
            repo.insert(
                user_id="u-side",
                prompt_tokens=5,
                generated_tokens=5,
                source=src,
                request_id="req-side-x",
            )
        # One real user request.
        repo.insert(
            user_id="u-side",
            prompt_tokens=5,
            generated_tokens=5,
            source="agent_stream",
            request_id="req-side-x",
        )
        count = repo.count_in_range(
            start=_now() - timedelta(minutes=1),
            end=_now() + timedelta(minutes=1),
            user_id="u-side",
        )
        assert count == 1

    def test_mixes_legacy_null_and_new_request_id_rows(self, pg_conn):
        """Pre-migration rows have ``request_id=NULL`` and are counted
        one-per-row; new rows are DISTINCT'd. The two branches sum.
        """
        repo = _repo(pg_conn)
        # Two legacy rows (NULL request_id) — count as 2.
        repo.insert(user_id="u-mix", prompt_tokens=1, generated_tokens=1)
        repo.insert(user_id="u-mix", prompt_tokens=1, generated_tokens=1)
        # One new request with 3 rows under the same id — counts as 1.
        for _ in range(3):
            repo.insert(
                user_id="u-mix",
                prompt_tokens=1,
                generated_tokens=1,
                request_id="req-mix",
            )
        count = repo.count_in_range(
            start=_now() - timedelta(minutes=1),
            end=_now() + timedelta(minutes=1),
            user_id="u-mix",
        )
        assert count == 3


class TestBucketedTotals:
    def test_day_bucket_sums_per_day(self, pg_conn):
        repo = _repo(pg_conn)
        t1 = datetime(2026, 4, 10, 10, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 4, 10, 23, 30, tzinfo=timezone.utc)
        t3 = datetime(2026, 4, 11, 0, 15, tzinfo=timezone.utc)
        repo.insert(
            user_id="u-day", prompt_tokens=10, generated_tokens=5, cost=0.5, timestamp=t1
        )
        repo.insert(
            user_id="u-day", prompt_tokens=20, generated_tokens=7, cost=0.25, timestamp=t2
        )
        repo.insert(user_id="u-day", prompt_tokens=1, generated_tokens=1, timestamp=t3)
        rows = repo.bucketed_totals(
            bucket_unit="day",
            user_id="u-day",
            timestamp_gte=datetime(2026, 4, 10, tzinfo=timezone.utc),
            timestamp_lt=datetime(2026, 4, 12, tzinfo=timezone.utc),
        )
        # ``cached_tokens`` is None when no row in the bucket reported a cache
        # breakdown: "the provider said nothing", not "no cache hits".
        assert rows == [
            {
                "bucket": "2026-04-10",
                "prompt_tokens": 30,
                "generated_tokens": 12,
                "cost": 0.75,
                "cached_tokens": None,
                "cache_eligible_prompt_tokens": 0,
            },
            {
                "bucket": "2026-04-11",
                "prompt_tokens": 1,
                "generated_tokens": 1,
                "cost": 0.0,
                "cached_tokens": None,
                "cache_eligible_prompt_tokens": 0,
            },
        ]

    def test_hour_bucket(self, pg_conn):
        repo = _repo(pg_conn)
        t1 = datetime(2026, 4, 10, 10, 5, tzinfo=timezone.utc)
        t2 = datetime(2026, 4, 10, 10, 50, tzinfo=timezone.utc)
        t3 = datetime(2026, 4, 10, 11, 0, tzinfo=timezone.utc)
        repo.insert(user_id="u-hour", prompt_tokens=1, generated_tokens=2, timestamp=t1)
        repo.insert(user_id="u-hour", prompt_tokens=3, generated_tokens=4, timestamp=t2)
        repo.insert(user_id="u-hour", prompt_tokens=5, generated_tokens=6, timestamp=t3)
        rows = repo.bucketed_totals(bucket_unit="hour", user_id="u-hour")
        buckets = {r["bucket"]: r for r in rows}
        assert buckets["2026-04-10 10:00"]["prompt_tokens"] == 4
        assert buckets["2026-04-10 10:00"]["generated_tokens"] == 6
        assert buckets["2026-04-10 11:00"]["prompt_tokens"] == 5

    def test_minute_bucket(self, pg_conn):
        repo = _repo(pg_conn)
        t1 = datetime(2026, 4, 10, 10, 5, 15, tzinfo=timezone.utc)
        t2 = datetime(2026, 4, 10, 10, 5, 45, tzinfo=timezone.utc)
        repo.insert(user_id="u-min", prompt_tokens=1, generated_tokens=2, timestamp=t1)
        repo.insert(user_id="u-min", prompt_tokens=3, generated_tokens=4, timestamp=t2)
        rows = repo.bucketed_totals(bucket_unit="minute", user_id="u-min")
        assert len(rows) == 1
        assert rows[0]["bucket"] == "2026-04-10 10:05:00"
        assert rows[0]["prompt_tokens"] == 4
        assert rows[0]["generated_tokens"] == 6

    def test_filters_by_api_key(self, pg_conn):
        repo = _repo(pg_conn)
        t = datetime(2026, 4, 10, 10, 0, tzinfo=timezone.utc)
        repo.insert(api_key="dash-key", prompt_tokens=1, generated_tokens=1, timestamp=t)
        repo.insert(api_key="other-key", prompt_tokens=99, generated_tokens=99, timestamp=t)
        rows = repo.bucketed_totals(bucket_unit="day", api_key="dash-key")
        assert len(rows) == 1
        assert rows[0]["prompt_tokens"] == 1

    def test_rejects_invalid_bucket_unit(self, pg_conn):
        repo = _repo(pg_conn)
        with pytest.raises(ValueError):
            repo.bucketed_totals(bucket_unit="week")

    def test_respects_timestamp_range(self, pg_conn):
        repo = _repo(pg_conn)
        inside = datetime(2026, 4, 10, 12, 0, tzinfo=timezone.utc)
        outside = datetime(2026, 4, 9, 12, 0, tzinfo=timezone.utc)
        repo.insert(user_id="u-range", prompt_tokens=10, generated_tokens=0, timestamp=inside)
        repo.insert(user_id="u-range", prompt_tokens=99, generated_tokens=0, timestamp=outside)
        rows = repo.bucketed_totals(
            bucket_unit="day",
            user_id="u-range",
            timestamp_gte=datetime(2026, 4, 10, tzinfo=timezone.utc),
            timestamp_lt=datetime(2026, 4, 11, tzinfo=timezone.utc),
        )
        assert len(rows) == 1
        assert rows[0]["prompt_tokens"] == 10


class TestCacheBins:
    def _row(self, pg_conn, user_id):
        return pg_conn.execute(
            text(
                "SELECT cached_tokens, cache_write_tokens FROM token_usage "
                "WHERE user_id = :u ORDER BY id DESC LIMIT 1"
            ),
            {"u": user_id},
        ).fetchone()

    def test_persists_cache_bins(self, pg_conn):
        repo = TokenUsageRepository(pg_conn)
        repo.insert(
            user_id="cache-user",
            prompt_tokens=1000,
            generated_tokens=10,
            cached_tokens=800,
            cache_write_tokens=100,
        )
        assert tuple(self._row(pg_conn, "cache-user")) == (800, 100)

    def test_cache_bins_default_to_null_not_zero(self, pg_conn):
        """NULL means "provider did not report"; 0 means "reported no cache
        activity". Keeping them distinct is what makes a hit-rate query honest."""
        repo = TokenUsageRepository(pg_conn)
        repo.insert(user_id="cache-user-2", prompt_tokens=10, generated_tokens=1)
        assert tuple(self._row(pg_conn, "cache-user-2")) == (None, None)


class TestOneAgentHoweverReached:
    """The agent limit's window: rows through the agent's key, or stamped with its id (keyless runs, workflow steps)."""

    def _window(self):
        return {"start": _now() - timedelta(minutes=1), "end": _now() + timedelta(minutes=1)}

    def _seed(self, conn, repo):
        from docsgpt.storage.db.repositories.agents import AgentsRepository

        self.AGENT = str(AgentsRepository(conn).create("owner", "a", "published", key="k-agent")["id"])
        self.OTHER = str(AgentsRepository(conn).create("owner", "b", "published", key="k-other")["id"])
        repo.insert(user_id="caller", api_key="k-agent", agent_id=self.AGENT, prompt_tokens=10, request_id="r1")
        # A workflow step: the agent's id, no key.
        repo.insert(user_id="setter", agent_id=self.AGENT, prompt_tokens=20, request_id="r2")
        repo.insert(user_id="setter", agent_id=self.AGENT, prompt_tokens=20, request_id="r2")
        # A legacy row with the key only.
        repo.insert(api_key="k-agent", prompt_tokens=5)
        repo.insert(user_id="caller", api_key="k-other", agent_id=self.OTHER, prompt_tokens=100, request_id="r3")

    def test_tokens_match_the_key_or_the_id(self, pg_conn):
        repo = _repo(pg_conn)
        self._seed(pg_conn, repo)
        assert repo.sum_tokens_in_range(api_key="k-agent", agent_id=self.AGENT, **self._window()) == 55
        # The key alone still means what it did.
        assert repo.sum_tokens_in_range(api_key="k-agent", **self._window()) == 15

    def test_requests_match_the_key_or_the_id(self, pg_conn):
        repo = _repo(pg_conn)
        self._seed(pg_conn, repo)
        assert repo.count_in_range(api_key="k-agent", agent_id=self.AGENT, **self._window()) == 3
        assert repo.count_in_range(agent_id=self.AGENT, **self._window()) == 2


class TestOcrRows:
    """A billed OCR request is a row like a model call's: same payer, same totals, its own line in reports."""

    DAY = datetime(2026, 11, 27, 13, 0, tzinfo=timezone.utc)

    def _seed(self, repo: TokenUsageRepository) -> None:
        repo.insert(user_id="u-ocr", prompt_tokens=100, generated_tokens=20, cost=0.5, model_id="gpt-5.5",
                    request_id="chat-1", run_kind="chat", timestamp=self.DAY)
        # A page-billed batch: no tokens, a cost and its pages.
        repo.insert(user_id="u-ocr", source="ocr", model_id="per-page", cost=0.12, billed_pages=30,
                    request_id="ingest-1", run_kind="knowledge", timestamp=self.DAY)
        # A token-billed page.
        repo.insert(user_id="u-ocr", source="ocr", model_id="novita/deepseek/deepseek-ocr-2", prompt_tokens=950,
                    generated_tokens=400, cost=0.0000405, billed_pages=1, request_id="ingest-1",
                    run_kind="knowledge", timestamp=self.DAY)

    def _window(self) -> dict:
        return {"timestamp_gte": self.DAY - timedelta(days=1), "timestamp_lt": self.DAY + timedelta(days=1)}

    def test_ocr_spend_counts_toward_the_payers_totals(self, pg_conn):
        repo = _repo(pg_conn)
        self._seed(repo)
        tokens, cost = repo.usage_totals(user_id="u-ocr", start=self.DAY - timedelta(days=1), bucket="direct")
        assert tokens == 120 + 1350
        assert cost == pytest.approx(0.5 + 0.12 + 0.0000405)

    def test_an_ocr_request_is_not_a_chat_request(self, pg_conn):
        repo = _repo(pg_conn)
        self._seed(repo)
        requests = repo.count_in_range(
            start=self.DAY - timedelta(days=1), end=self.DAY + timedelta(days=1), user_id="u-ocr",
        )
        assert requests == 1

    def test_grouped_by_flow_ocr_is_its_own_line(self, pg_conn):
        repo = _repo(pg_conn)
        self._seed(repo)
        rows = repo.bucketed_totals(bucket_unit="day", user_id="u-ocr", group_by="source", **self._window())
        by_flow = {row["group_key"]: row for row in rows}
        assert set(by_flow) == {"agent_stream", "ocr"}
        assert by_flow["ocr"]["cost"] == pytest.approx(0.1200405)
        assert (by_flow["ocr"]["prompt_tokens"], by_flow["ocr"]["generated_tokens"]) == (950, 400)

    def test_grouped_by_model_each_ocr_model_is_a_line(self, pg_conn):
        repo = _repo(pg_conn)
        self._seed(repo)
        rows = repo.bucketed_totals(bucket_unit="day", user_id="u-ocr", group_by="model", **self._window())
        by_model = {row["group_key"]: row["cost"] for row in rows}
        assert by_model == {
            "gpt-5.5": pytest.approx(0.5), "per-page": pytest.approx(0.12),
            "novita/deepseek/deepseek-ocr-2": pytest.approx(0.0000405),
        }

    def test_ocr_is_shown_without_asking_for_background_tokens(self, pg_conn):
        """It is spend the user caused, not a side channel like a title."""
        assert "ocr" not in TokenUsageRepository.SIDE_CHANNEL_SOURCES
        assert "ocr" not in TokenUsageRepository.ROLLUP_SOURCES

    def test_knowledge_spend_is_split_out_by_kind(self, pg_conn):
        repo = _repo(pg_conn)
        self._seed(repo)
        by_kind = repo.usage_by_kind("u-ocr", self.DAY - timedelta(days=1))
        assert by_kind["knowledge"] == (1350, pytest.approx(0.1200405))
        assert by_kind["chat"] == (120, pytest.approx(0.5))

    def test_pages_can_be_summed(self, pg_conn):
        repo = _repo(pg_conn)
        self._seed(repo)
        pages = pg_conn.execute(
            text("SELECT COALESCE(SUM(billed_pages), 0) FROM token_usage WHERE user_id = 'u-ocr' AND source = 'ocr'")
        ).scalar()
        assert pages == 31
