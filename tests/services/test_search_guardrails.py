"""The agent's ``retrieval`` guardrails on ``POST /api/search`` and the MCP server's ``search_docs``.

The search service resolves the agent by its key and screens the hits it would return with the engine a chat turn
of that agent runs with. A hit any control withholds is left out (the caller reads every hit), a redaction masks a
hit's text, and the decisions are recorded against the agent. The judge here is a stand-in: it calls any text holding
"forbidden" a violation.
"""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest

from docsgpt.guardrails.config import GuardrailsConfig
from docsgpt.guardrails.types import CheckOutcome
from docsgpt.retriever.labels import chunk_key
from docsgpt.services import search_service
from docsgpt.services.search_service import search
from tests.services.test_search_service import CODE_QUERY, _fake_db_readonly, _named, _named_store

pytestmark = pytest.mark.unit

HITS = [
    ("src-1", {"text": "Alpha facts.", "title": "alpha.md", "source": "alpha.md"}),
    ("src-1", {"text": "A forbidden plan. Key AKIAIOSFODNN7EXAMPLE.", "title": "plan.md", "source": "plan.md"}),
    ("src-2", {"text": "Gamma facts.", "title": "gamma.md", "source": "https://docs.example.com/gamma"}),
]
SETTINGS = {
    "denylist": {"terms": ["forbidden"]},
    "url": {"block_hosts": ["evil.example"]},
    "policy": {"policy": "Never discuss forbidden plans or anything about them."},
}


def _control(check, action="block"):
    control = {"check": check, "stage": "retrieval", "action": action}
    if check in SETTINGS:
        control["settings"] = SETTINGS[check]
    return control


def _guardrails(*controls, mode="scan_all"):
    return {"enabled": True, "mode": mode, "controls": list(controls)}


class _Search:
    """One agent behind one key, its sources answering ``hits``; ``rows`` is what the journal would get."""

    def __init__(self, monkeypatch, guardrails=None, hits=HITS, floor=None):
        self.agent = {"id": "agent-1", "user_id": "owner", "key": "k", "extra_source_ids": ["src-1", "src-2"],
                      "config": {"guardrails": guardrails} if guardrails else {}}
        self.hits = hits
        self.rows = []
        self.flushed = []
        monkeypatch.setattr("docsgpt.guardrails.runtime.instance_floor", lambda: floor)
        monkeypatch.setattr(search_service, "_search_sources", self._search_sources)
        rows, flushed = self.rows, self.flushed

        def flush(recorder, message_id=None):
            flushed.append(message_id)
            rows.extend((r["check_name"], r["action"], r["item_ref"], r["user_id"], r["agent_id"])
                        for r in recorder._rows)
            recorder._rows = []
            return len(rows)

        monkeypatch.setattr("docsgpt.guardrails.runtime.GuardrailRecorder.flush", flush)

    def _search_sources(self, query, source_ids, chunks, origins=None):
        if origins is not None:
            origins.extend(source_id for source_id, _ in self.hits)
        return [dict(hit) for _, hit in self.hits]

    def __call__(self, query="q"):
        with _fake_db_readonly(self.agent):
            return search("k", query, 5)


def _ref(source_id, text):
    return f"chunk:{source_id}:{chunk_key(text)}"


def _texts(results):
    return [r["text"] for r in results]


@pytest.fixture
def judge(monkeypatch):
    """The texts the policy judge read, one per call."""
    read = []

    def scan(self, text, stage, context):
        read.append(text)
        return CheckOutcome.hit(categories=["POLICY"]) if "forbidden" in text else CheckOutcome.clean()

    monkeypatch.setattr("docsgpt.guardrails.checks.judge.PolicyCheck.scan", scan)
    return read


class TestNoControls:
    @pytest.mark.parametrize("guardrails", [
        None,
        _guardrails({"check": "denylist", "stage": "input", "action": "block", "settings": SETTINGS["denylist"]}),
        {**_guardrails(_control("denylist")), "enabled": False},
    ], ids=["none", "other-stage", "disabled"])
    def test_the_stored_hits_come_back_and_no_engine_is_built(self, monkeypatch, guardrails):
        run = _Search(monkeypatch, guardrails)
        monkeypatch.setattr("docsgpt.background.guard.engine_for_row", Mock(side_effect=AssertionError("built")))

        assert run() == [hit for _, hit in HITS]
        assert run.rows == [] and run.flushed == []


class TestLocalControls:
    def test_a_block_leaves_the_hit_out_and_keeps_the_order(self, monkeypatch):
        run = _Search(monkeypatch, _guardrails(_control("denylist")))

        assert _texts(run()) == ["Alpha facts.", "Gamma facts."]
        assert run.rows == [("denylist", "block", _ref("src-1", HITS[1][1]["text"]), "owner", "agent-1")]
        assert run.flushed == [None]

    def test_a_redaction_masks_the_text_and_leaves_the_labels(self, monkeypatch):
        run = _Search(monkeypatch, _guardrails(_control("secrets", "redact")))

        results = run()

        assert len(results) == 3
        assert "AKIAIOSFODNN7EXAMPLE" not in results[1]["text"] and "[REDACTED]" in results[1]["text"]
        assert {k: v for k, v in results[1].items() if k != "text"} == {"title": "plan.md", "source": "plan.md"}
        assert results[0] == HITS[0][1] and results[2] == HITS[2][1]

    def test_a_flag_changes_nothing_and_is_recorded_against_the_hit(self, monkeypatch):
        run = _Search(monkeypatch, _guardrails(_control("denylist", "flag")))

        assert run() == [hit for _, hit in HITS]
        assert run.rows == [("denylist", "flag", _ref("src-1", HITS[1][1]["text"]), "owner", "agent-1")]

    @pytest.mark.parametrize("hit, control", [
        ({"text": "Clean.", "title": "The forbidden plan", "source": "plan.md"}, _control("denylist")),
        ({"text": "Clean.", "title": "Plan", "source": "plans/forbidden/plan.md"}, _control("denylist")),
        ({"text": "Clean.", "title": "Plan", "source": "https://evil.example/plan"}, _control("url")),
        ({"text": "Clean.", "title": "Plan", "source": "plan.md", "url": "https://evil.example/plan"}, _control("url")),
        (
            {"text": "Clean.", "title": "Plan", "source": "https://evil.example/plan", "url": "https://ok.example/plan"},
            _control("url"),
        ),
    ], ids=["title", "path", "address", "link", "address-beside-link"])
    def test_a_label_a_block_matches_leaves_the_hit_out(self, monkeypatch, hit, control):
        run = _Search(monkeypatch, _guardrails(control), hits=[HITS[0], ("src-1", hit)])

        assert _texts(run()) == ["Alpha facts."]


class TestJudge:
    def test_the_judge_reads_the_response_once(self, monkeypatch, judge):
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))

        assert run() == [hit for _, hit in HITS]
        (read,) = judge
        assert '<document index="3">' in read and "Gamma facts." in read
        assert run.rows == [("policy", "flag", None, "owner", "agent-1")]

    def test_a_block_empties_the_response(self, monkeypatch, judge):
        run = _Search(monkeypatch, _guardrails(_control("policy")))

        assert run() == []
        assert len(judge) == 1

    def test_hits_a_local_control_withheld_are_not_judged(self, monkeypatch, judge):
        run = _Search(monkeypatch, _guardrails(_control("policy"), _control("denylist")))

        assert _texts(run()) == ["Alpha facts.", "Gamma facts."]
        (read,) = judge
        assert "forbidden" not in read

    def test_the_judge_bills_the_agents_published_access_payer_for_a_team_agent(self, monkeypatch, judge):
        from docsgpt.quotas.payer import current_run_billing

        payers = []
        monkeypatch.setattr(
            "docsgpt.guardrails.checks.judge.PolicyCheck.scan",
            lambda self, text, stage, context: payers.append(getattr(current_run_billing(), "payer", None))
            or CheckOutcome.clean(),
        )
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))
        run.agent["access_payer_id"] = "sponsor"
        run.agent["user_id"] = "__team__t1"

        run()

        assert payers == ["sponsor"]


class TestItemLevel:
    @pytest.fixture
    def scorer(self, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.decisions.testing import FakeDecider, installed

        monkeypatch.setattr(settings, "DECISION_INJECTION_ENABLED", True)
        monkeypatch.setattr(settings, "GUARDRAILS_INJECTION_LIVE_ITEMS", 8)
        fake = FakeDecider({"injection": lambda state, question: 0.97 if "forbidden" in state["text"] else 0.02})
        with installed(fake):
            yield fake

    def test_a_flagged_hit_is_left_out(self, monkeypatch, scorer):
        run = _Search(monkeypatch, _guardrails(_control("injection_model")))

        assert _texts(run()) == ["Alpha facts.", "Gamma facts."]
        assert ("injection_model", "block", _ref("src-1", HITS[1][1]["text"]), "owner", "agent-1") in run.rows

    def test_a_chunk_its_owner_allowed_is_kept(self, monkeypatch, scorer):
        from docsgpt.guardrails import injection_scoring

        allowed = {"src-1": {injection_scoring.content_hash(HITS[1][1]["text"])}}
        monkeypatch.setattr(injection_scoring, "allowed_hashes", lambda source_ids: allowed)
        run = _Search(monkeypatch, _guardrails(_control("injection_model")))

        assert run() == [hit for _, hit in HITS]


class TestModeAndFloor:
    def test_monitor_mode_records_and_changes_nothing(self, monkeypatch, judge):
        run = _Search(monkeypatch, _guardrails(_control("denylist"), _control("secrets", "redact"),
                                               _control("policy"), mode="monitor_only"))

        assert run() == [hit for _, hit in HITS]
        ref = _ref("src-1", HITS[1][1]["text"])
        assert sorted(run.rows, key=str) == sorted([
            ("denylist", "flag", ref, "owner", "agent-1"), ("secrets", "flag", ref, "owner", "agent-1"),
            ("policy", "flag", None, "owner", "agent-1"),
        ], key=str)

    def test_the_instance_floor_applies_to_an_agent_without_controls(self, monkeypatch):
        floor = GuardrailsConfig.model_validate(_guardrails(_control("denylist")))
        run = _Search(monkeypatch, None, floor=floor)

        assert _texts(run()) == ["Alpha facts.", "Gamma facts."]


class TestFailure:
    def test_a_failed_scan_lets_the_hits_through(self, monkeypatch):
        monkeypatch.setattr("docsgpt.guardrails.hits.screen_hits_locally", Mock(side_effect=RuntimeError("boom")))
        run = _Search(monkeypatch, _guardrails(_control("denylist")))

        assert run() == [hit for _, hit in HITS]

    def test_an_engine_that_cannot_be_built_fails_the_search(self, monkeypatch):
        monkeypatch.setattr("docsgpt.background.guard.engine_for_row", Mock(side_effect=RuntimeError("broken")))
        run = _Search(monkeypatch, _guardrails(_control("denylist")))

        with pytest.raises(search_service.SearchFailed):
            run()

    def test_local_controls_do_not_need_the_judges_model(self, monkeypatch):
        monkeypatch.setattr("docsgpt.core.model_utils.get_default_model_id", Mock(side_effect=RuntimeError("down")))
        monkeypatch.setattr("docsgpt.core.model_utils.validate_model_id", Mock(side_effect=RuntimeError("down")))
        run = _Search(monkeypatch, _guardrails(_control("denylist")))

        assert _texts(run()) == ["Alpha facts.", "Gamma facts."]

    def test_a_hit_with_no_text_comes_back_as_stored(self, monkeypatch):
        hit = {"text": None, "title": "t", "source": "t"}
        run = _Search(monkeypatch, _guardrails(_control("secrets", "redact")), hits=[("src-1", hit)])

        assert run() == [hit]


class TestNameLookupOrder:
    def test_the_named_documents_still_lead_the_hits_left(self, monkeypatch):
        store = _named_store()
        usual = store.search.side_effect
        store.search.side_effect = lambda q, **kw: [
            {**hit, "text": "usual 1 is forbidden"} if hit["text"] == "usual 1" else hit for hit in usual(q, **kw)
        ]
        agent = {"id": "agent-1", "user_id": "owner", "source_id": "a",
                 "config": {"guardrails": _guardrails(_control("denylist"))}}
        monkeypatch.setattr("docsgpt.guardrails.runtime.instance_floor", lambda: None)
        monkeypatch.setattr("docsgpt.guardrails.runtime.GuardrailRecorder.flush", lambda self, mid=None: 0)
        with _fake_db_readonly(agent), patch(
            "docsgpt.services.search_service.VectorCreator.create_vectorstore", return_value=store
        ), _named():
            results = search("k", CODE_QUERY, 5)

        assert _texts(results) == ["named 0", "named 1", "usual 0", "usual 2"]


class TestEntryPoints:
    def test_the_route_returns_the_screened_hits(self, monkeypatch, flask_app):
        from docsgpt.api.answer.routes.search import SearchResource

        run = _Search(monkeypatch, _guardrails(_control("denylist")))
        with _fake_db_readonly(run.agent), flask_app.app_context(), flask_app.test_request_context(
            json={"question": "q", "api_key": "k"}
        ):
            response = SearchResource().post()

        assert response.status_code == 200
        assert _texts(response.json) == ["Alpha facts.", "Gamma facts."]

    @pytest.mark.asyncio
    async def test_search_docs_returns_the_screened_hits(self, monkeypatch):
        from docsgpt.mcp_server import search_docs

        run = _Search(monkeypatch, _guardrails(_control("denylist")))
        with _fake_db_readonly(run.agent), patch(
            "docsgpt.mcp_server.get_http_headers", return_value={"authorization": "Bearer k"}
        ), patch("docsgpt.mcp_server.origin_refusal", return_value=None):
            results = await search_docs(query="q")

        assert _texts(results) == ["Alpha facts.", "Gamma facts."]


class TestRedactedLabels:
    EMAIL = "ada@example.com"

    def test_a_redaction_masks_a_hits_title_and_leaves_its_source(self, monkeypatch):
        hit = {"text": "Clean.", "title": f"Termination - {self.EMAIL}", "source": f"letters/{self.EMAIL}.pdf"}
        run = _Search(monkeypatch, _guardrails({"check": "pii", "stage": "retrieval", "action": "redact",
                                                "settings": {"entities": ["EMAIL"]}}), hits=[("src-1", hit)])

        assert run() == [{"text": "Clean.", "title": "Termination - [EMAIL]", "source": f"letters/{self.EMAIL}.pdf"}]

    def test_without_a_redaction_the_title_comes_back_as_stored(self, monkeypatch):
        hit = {"text": "Clean.", "title": f"Termination - {self.EMAIL}", "source": "letters/t.pdf"}
        run = _Search(monkeypatch, _guardrails(_control("secrets")), hits=[("src-1", hit)])

        assert run() == [hit]


class TestWholeLabels:
    """The caller reads a hit's whole title and source, so the controls read them whole."""

    @pytest.mark.parametrize("hit", [
        {"text": "Clean.", "title": "x" * 320 + " forbidden", "source": "t.md"},
        {"text": "Clean.", "title": "Plan", "source": "docs/" + "x" * 320 + "/forbidden.md"},
    ], ids=["title", "source"])
    def test_a_block_term_past_the_prompts_cut_leaves_the_hit_out(self, monkeypatch, hit):
        run = _Search(monkeypatch, _guardrails(_control("denylist")), hits=[HITS[0], ("src-1", hit)])

        assert _texts(run()) == ["Alpha facts."]


def _reached(outside=True):
    import datetime

    from docsgpt.quotas.run_limits import RunLimitReached
    from docsgpt.quotas.service import QuotaExceeded

    exceeded = QuotaExceeded(
        user_id="owner", bucket="agent", budget="tokens", usage=10, limit=10, source="user", source_id=None,
        resets_at=datetime.datetime(2030, 1, 1, tzinfo=datetime.timezone.utc),
    )
    return RunLimitReached(exceeded, outside=outside)


class _Limits:
    """A run's limits: ``check_call`` refuses once ``reached`` is set."""

    def __init__(self, reached=None):
        self.reached = reached

    def check_call(self):
        if self.reached is not None:
            raise self.reached


class TestJudgeLimits:
    """The judge's model call on a search is checked against the limits a chat turn of the agent gets."""

    @pytest.fixture
    def limits(self, monkeypatch):
        from docsgpt.quotas.run_limits import RunLimits

        started = []
        current = _Limits()

        def start(cls, payer, **kwargs):
            started.append((payer, kwargs))
            return current

        monkeypatch.setattr(RunLimits, "start", classmethod(start))
        current.started = started
        return current

    def test_the_judge_runs_billed_to_the_payer_under_the_agents_limits(self, monkeypatch, limits):
        from docsgpt.quotas.payer import current_run_billing

        seen = []
        monkeypatch.setattr("docsgpt.guardrails.checks.judge.PolicyCheck.scan",
                            lambda self, text, stage, context: seen.append(current_run_billing())
                            or CheckOutcome.clean())
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))

        assert run() == [hit for _, hit in HITS]
        ((payer, kwargs),) = limits.started
        assert payer == "owner" and kwargs["bucket"] == "agent" and kwargs["outside"] is True
        assert (seen[0].payer, seen[0].kind, seen[0].limits) == ("owner", "published", limits)

    def test_the_deployments_budget_is_asked_about_a_published_run(self, monkeypatch, judge):
        from docsgpt.quotas import providers, run_limits

        asked = []

        class Provider(providers.QuotaDefaultsProvider):
            def run_budget_exceeded(self, payer, kind):
                asked.append((payer, kind))
                return None

        monkeypatch.setattr(providers, "_provider", Provider())
        # Stored limits that cannot be read leave none to check: only the deployment's budget is asked.
        monkeypatch.setattr(run_limits, "db_readonly", Mock(side_effect=RuntimeError("no stored limits")))
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))

        assert run() == [hit for _, hit in HITS]
        assert asked == [("owner", "published")] and len(judge) == 1

    def test_a_used_up_limit_refuses_the_search_before_the_judge(self, monkeypatch, limits, judge):
        from docsgpt.quotas.run_limits import RunLimitReached

        limits.reached = _reached()
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))

        with pytest.raises(RunLimitReached):
            run()
        assert judge == []

    def test_a_limit_that_stops_the_judge_returns_no_unjudged_hits(self, monkeypatch, limits, judge):
        from docsgpt.quotas.run_limits import RunLimitReached

        def scan(self, text, stage, context):
            limits.reached = _reached()
            raise limits.reached

        monkeypatch.setattr("docsgpt.guardrails.checks.judge.PolicyCheck.scan", scan)
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))

        with pytest.raises(RunLimitReached):
            run()

    def test_a_team_agent_nobody_pays_for_is_refused_before_the_judge(self, monkeypatch, limits, judge):
        from docsgpt.api.owner_pause import AgentNoPayerError

        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))
        run.agent["user_id"] = "__team__t1"

        with pytest.raises(AgentNoPayerError):
            run()
        assert judge == [] and limits.started == []

    def test_limits_that_find_no_payer_refuse_the_search_as_the_key_does(self, monkeypatch, judge):
        from docsgpt.api.owner_pause import AgentNoPayerError
        from docsgpt.quotas.run_limits import RunLimits
        from docsgpt.quotas.service import NoPayerError

        monkeypatch.setattr(RunLimits, "start", classmethod(lambda cls, payer, **kw: (_ for _ in ()).throw(
            NoPayerError(payer))))
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))

        with pytest.raises(AgentNoPayerError):
            run()
        assert judge == []

    def test_a_used_up_limit_refuses_a_search_that_matches_nothing_too(self, monkeypatch, limits, judge):
        from docsgpt.quotas.run_limits import RunLimitReached

        limits.reached = _reached()
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")), hits=[])

        with pytest.raises(RunLimitReached):
            run()
        assert judge == []

    @staticmethod
    def _without_sources(monkeypatch, run):
        run.agent["extra_source_ids"] = []
        monkeypatch.setattr("docsgpt.api.user.folder_knowledge.folder_source_ids", lambda *a, **k: [])
        monkeypatch.setattr("docsgpt.api.user.resource_access.reader_sources", lambda *a, **k: [])
        searched = Mock(side_effect=AssertionError("an agent without sources searched"))
        monkeypatch.setattr(search_service, "_search_sources", searched)
        return run

    def test_a_used_up_limit_refuses_a_search_of_an_agent_without_sources(self, monkeypatch, limits, judge):
        from docsgpt.quotas.run_limits import RunLimitReached

        limits.reached = _reached()
        run = self._without_sources(monkeypatch, _Search(monkeypatch, _guardrails(_control("policy", "flag"))))

        with pytest.raises(RunLimitReached):
            run()
        assert judge == []

    def test_an_agent_without_sources_within_its_limits_gets_nothing_and_no_judge(self, monkeypatch, limits, judge):
        run = self._without_sources(monkeypatch, _Search(monkeypatch, _guardrails(_control("policy", "flag"))))

        assert run() == []
        assert judge == [] and len(limits.started) == 1

    def test_an_agent_without_a_judge_or_sources_reads_no_limits(self, monkeypatch, limits):
        limits.reached = _reached()
        run = self._without_sources(monkeypatch, _Search(monkeypatch, _guardrails(_control("denylist"))))

        assert run() == [] and limits.started == []

    def test_a_search_that_matches_nothing_calls_no_judge(self, monkeypatch, limits, judge):
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")), hits=[])

        assert run() == []
        assert judge == [] and len(limits.started) == 1

    def test_an_agent_without_a_judge_reads_no_limits_for_an_empty_search(self, monkeypatch, limits):
        limits.reached = _reached()
        run = _Search(monkeypatch, _guardrails(_control("denylist")), hits=[])

        assert run() == [] and limits.started == []

    def test_an_agent_without_a_judge_starts_no_limits(self, monkeypatch, limits):
        limits.reached = _reached()
        run = _Search(monkeypatch, _guardrails(_control("denylist")))

        assert _texts(run()) == ["Alpha facts.", "Gamma facts."]
        assert limits.started == []

    def test_the_route_answers_a_used_up_limit_as_an_answer_request_does(self, monkeypatch, flask_app, limits, judge):
        from docsgpt.api.answer.routes.search import SearchResource
        from docsgpt.api.owner_pause import PAUSED_CODE

        limits.reached = _reached()
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))
        with _fake_db_readonly(run.agent), flask_app.app_context(), flask_app.test_request_context(
            json={"question": "q", "api_key": "k"}
        ):
            response = SearchResource().post()

        assert response.status_code == 429 and response.json["code"] == PAUSED_CODE

    def test_the_route_answers_an_engine_failure_with_its_failure(self, monkeypatch, flask_app):
        from docsgpt.api.answer.routes.search import SearchResource

        monkeypatch.setattr("docsgpt.background.guard.engine_for_row", Mock(side_effect=RuntimeError("broken")))
        run = _Search(monkeypatch, _guardrails(_control("denylist")))
        with _fake_db_readonly(run.agent), flask_app.app_context(), flask_app.test_request_context(
            json={"question": "q", "api_key": "k"}
        ):
            response = SearchResource().post()

        assert response.status_code == 500

    @pytest.mark.asyncio
    async def test_search_docs_raises_the_paused_error(self, monkeypatch, limits, judge):
        from docsgpt.api.owner_pause import PAUSED_MESSAGE
        from docsgpt.mcp_server import search_docs

        limits.reached = _reached()
        run = _Search(monkeypatch, _guardrails(_control("policy", "flag")))
        with _fake_db_readonly(run.agent), patch(
            "docsgpt.mcp_server.get_http_headers", return_value={"authorization": "Bearer k"}
        ), patch("docsgpt.mcp_server.origin_refusal", return_value=None):
            with pytest.raises(PermissionError, match=PAUSED_MESSAGE):
                await search_docs(query="q")
