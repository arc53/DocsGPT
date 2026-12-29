"""The search model finds a question's passages before the agent's model answers (``docsgpt.agents.search_scout``)."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from docsgpt.agents import search_scout
from docsgpt.agents.search_scout import (
    ScoutReport,
    _action,
    _json_object,
    _numbers,
    outcome_after,
    scout_documents,
    scouts,
)
from docsgpt.core.run_budget import RunDeadlineExceeded
from docsgpt.core.settings import settings
from docsgpt.retriever.base import SearchOutcome

MODEL = "fast-model"


def _doc(name: str, text: str = "", **extra) -> dict:
    return {"title": name, "text": text or f"text of {name}", "source_id": "src", **extra}


class _LLM:
    """Replies with the scripted steps, one per call, and keeps what it was asked."""

    structured_output_kwarg = "response_format"
    model_id = "upstream-fast"

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []
        self.requests = []

    def gen(self, model, messages, **kwargs):
        self.prompts.append(messages[-1]["content"])
        self.requests.append({"model": model, **kwargs})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = reply()
        return reply if isinstance(reply, str) else json.dumps(reply)


class _Catalogue:
    """A library of file names: a name filter matches by substring, a query lists the first ``limit``."""

    def __init__(self, names):
        self.names = names
        self.calls = []

    def __call__(self, source_ids, *, query=None, flt=None, limit=None, **_):
        self.calls.append({"query": query, "name": getattr(flt, "name_contains", None), "limit": limit})
        words = (getattr(flt, "name_contains", None) or "").lower().split()
        found = [name for name in self.names if all(word in name.lower() for word in words)]
        return {"rows": [SimpleNamespace(name=name) for name in found[:limit]], "total": len(found)}


@pytest.fixture
def world(monkeypatch):
    """The model, the catalogue and the search tool the scout reaches, all scripted."""
    state = SimpleNamespace(
        llm=_LLM([]), catalogue=_Catalogue(["AB80-manual.pdf"]), results={}, ran=[], created=[], usable=True,
    )

    class _Tool:
        def __init__(self, config):
            self.config = config
            self.retrieved_docs = []

        def execute_action(self, name, **kwargs):
            state.ran.append((name, kwargs, self.config))
            named = kwargs.get("name_contains")
            key = kwargs.get("file") or (f"{named}: {kwargs['query']}" if named else kwargs["query"])
            result = state.results.get(key, "No documents found")
            if isinstance(result, Exception):
                raise result
            if isinstance(result, str):
                return result
            self.retrieved_docs = list(result)
            return "found"

    def _create(provider, **kwargs):
        state.created.append({"provider": provider, **kwargs})
        return state.llm

    monkeypatch.setattr(search_scout, "model_is_usable", lambda model, user_id=None: state.usable)
    monkeypatch.setattr("docsgpt.core.model_utils.get_provider_from_model_id", lambda model, user_id=None: "prov")
    monkeypatch.setattr("docsgpt.core.model_utils.get_api_key_for_provider", lambda provider: "key")
    monkeypatch.setattr("docsgpt.llm.llm_creator.LLMCreator.create_llm", _create)
    monkeypatch.setattr("docsgpt.retriever.catalogue.list_documents", lambda ids, **kw: state.catalogue(ids, **kw))
    monkeypatch.setattr("docsgpt.agents.tools.internal_search.InternalSearchTool", _Tool)
    return state


CONFIG = {
    "source": {"active_docs": ["src"]}, "sources": [{"id": "src", "retrieval": None}], "model_id": "main",
    "model_user_id": "owner", "user_api_key": "agent-key", "decoded_token": {"sub": "caller"},
    "agent_id": "agent", "request_id": "req",
}


def _scout(world, documents, replies, question="How heavy is the AB80?", history=None):
    world.llm = _LLM(replies)
    return scout_documents(
        question, documents, search_model=MODEL, search_config=CONFIG, chat_history=history,
    )


@pytest.mark.unit
class TestChoosing:
    def test_enough_at_once_keeps_the_chosen_passages_in_order(self, world):
        documents = [_doc(f"d{n}") for n in range(1, 7)]
        report = _scout(world, documents, [{"keep": [4, 2, 5], "enough": True, "actions": []}])
        assert [doc["title"] for doc in report.documents] == ["d4", "d2", "d5"]
        assert report.finished is True
        assert not world.ran and len(world.llm.prompts) == 1

    def test_a_short_choice_is_filled_up_from_the_first_retrieval(self, world):
        documents = [_doc(f"d{n}") for n in range(1, 7)]
        report = _scout(world, documents, [{"keep": [5], "enough": True}])
        assert [doc["title"] for doc in report.documents] == ["d5", "d1", "d2"]

    def test_the_first_retrievals_file_list_stays_last_and_is_not_numbered(self, world):
        listing = _doc("Files matching the question", "a.pdf", kind="catalogue")
        report = _scout(world, [_doc("d1"), listing, _doc("d2"), _doc("d3")], [{"keep": [2, 3, 1], "enough": True}])
        assert [doc["title"] for doc in report.documents] == ["d2", "d3", "d1", "Files matching the question"]
        assert "[3] d3" in world.llm.prompts[0]

    def test_at_most_max_keep_passages(self, world):
        documents = [_doc(f"d{n}") for n in range(1, 31)]
        report = _scout(world, documents, [{"keep": list(range(1, 31)), "enough": True}])
        assert len(report.documents) == search_scout.MAX_KEEP


@pytest.mark.unit
class TestActions:
    def test_searches_and_reads_add_passages_the_next_step_can_keep(self, world):
        world.results = {"AB80 spec: weight": [_doc("spec", "It weighs 3 kg")], "AB80-manual.pdf": [_doc("manual", "3 kg net")]}
        report = _scout(world, [_doc("d1")], [
            {"keep": [], "enough": False, "actions": [
                {"tool": "search", "query": "weight", "file_words": ["AB80", "spec"]},
                {"tool": "read", "file": "AB80-manual.pdf", "query": "net weight"},
            ]},
            {"keep": [2, 3, 1], "enough": True, "actions": []},
        ])
        assert [doc["title"] for doc in report.documents] == ["spec", "manual", "d1"]
        ran = {name: (kwargs, config) for name, kwargs, config in world.ran}
        assert ran["search"][0] == {"query": "weight", "name_contains": "AB80 spec"}
        assert ran["read_document"][0] == {"file": "AB80-manual.pdf", "query": "net weight"}
        # The tool gets the sources and identity the agent's own would, and a config of its own.
        assert ran["search"][1] == CONFIG and ran["search"][1] is not CONFIG
        assert "-> 1 new passages" in world.llm.prompts[1]

    def test_a_list_reaches_the_model_and_the_agent(self, world):
        world.catalogue = _Catalogue([f"AB{n}-cert.pdf" for n in range(120)])
        report = _scout(world, [_doc("d1")], [
            {"keep": [1], "enough": False, "actions": [{"tool": "list", "words": "cert"}]},
            {"keep": [1], "enough": True},
        ], question="Which certificates exist?")
        entry = report.documents[-1]
        assert entry["kind"] == "catalogue" and entry["source_id"] == "src"
        assert entry["text"].startswith("120 files have 'cert' in their name, the first 100.\nAB0-cert.pdf")
        assert "FILE LISTS:\n120 files" in world.llm.prompts[1]

    @pytest.mark.parametrize("words, text", [
        ("cert", "1 files have 'cert' in their name. 1 of the sources can't be listed, so their files are not counted. "
                 "There are more than are read at once.\nAB1-cert.pdf"),
        ("warranty", "No file has 'warranty' in its name. 1 of the sources can't be listed, so their files are not "
                     "counted. There are more than are read at once."),
    ])
    def test_a_list_says_what_it_leaves_out(self, world, words, text):
        listed = _Catalogue(["AB1-cert.pdf"])
        world.catalogue = lambda ids, **kw: {**listed(ids, **kw), "unavailable": ["other"], "truncated": True}
        report = _scout(world, [_doc("d1")], [
            {"keep": [1], "enough": False, "actions": [{"tool": "list", "words": words}]},
            {"keep": [1], "enough": True},
        ])
        assert report.documents[-1]["text"] == text

    def test_a_long_list_is_cut_at_a_line(self, world, monkeypatch):
        monkeypatch.setattr(search_scout, "LIST_CHARS", 100)
        world.catalogue = _Catalogue([f"AB{n:02}-cert.pdf" for n in range(50)])
        report = _scout(world, [], [
            {"keep": [], "enough": False, "actions": [{"tool": "list", "words": "cert"}]},
            {"keep": [], "enough": True},
        ])
        *names, last = report.documents[-1]["text"].splitlines()
        assert last == "[... the rest of the list was cut]"
        assert all(name.endswith("-cert.pdf") for name in names[1:])

    def test_an_action_is_not_run_twice_and_ends_the_scouting(self, world):
        action = {"tool": "search", "query": "weight", "file_words": ""}
        report = _scout(world, [_doc("d1")], [
            {"keep": [1], "enough": False, "actions": [action, action]},
            {"keep": [1], "enough": False, "actions": [action]},
        ])
        assert len(world.ran) == 1 and len(world.llm.prompts) == 2
        assert [doc["title"] for doc in report.documents] == ["d1"]
        assert "No documents found" in world.llm.prompts[1]

    def test_the_last_step_only_chooses(self, world):
        steps = [{"keep": [1], "enough": False, "actions": [{"tool": "search", "query": f"q{n}"}]} for n in range(9)]
        report = _scout(world, [_doc("d1")], steps)
        assert len(world.llm.prompts) == search_scout.MAX_STEPS
        assert len(world.ran) == search_scout.MAX_STEPS - 1
        assert search_scout._LAST_STEP in world.llm.prompts[-1]
        assert report.finished is False, "its last word was that something is missing"

    @pytest.mark.parametrize("last, finished", [
        ({"enough": True}, True), ({"enough": "true"}, False), ({"enough": False}, False), ({}, False),
    ])
    def test_a_partial_answer_to_an_every_item_question_is_not_finished(self, world, last, finished):
        """The agent is then told nothing was settled, and keeps its own search rounds."""
        report = _scout(world, [_doc("d1"), _doc("d2")], [
            {"keep": [1], "enough": False, "actions": [{"tool": "search", "query": "suppliers"}]},
            {"keep": [1], "enough": False, "actions": [{"tool": "search", "query": "vendors"}]},
            {"keep": [1], "actions": [], **last},
        ], question="Table of all suppliers")
        assert report.finished is finished

    @pytest.mark.parametrize("action", [
        {"tool": "search", "query": "weight", "file_words": "Report"},
        {"tool": "read", "file": "AB80-spec-made-up.pdf", "query": "weight"},
    ])
    def test_a_file_name_that_finds_nothing_searches_every_file(self, world, action):
        world.results = {"weight": [_doc("spec", "3 kg")]}
        report = _scout(world, [_doc("d1")], [
            {"keep": [], "enough": False, "actions": [action]}, {"keep": [2], "enough": True},
        ])
        assert report.documents[0]["title"] == "spec"
        assert len(world.ran) == 2 and world.ran[-1][:2] == ("search", {"query": "weight"})
        assert "No documents found. Every file was searched instead: 1 new passages" in world.llm.prompts[1]

    def test_no_second_search_starts_once_the_time_is_up(self, world):
        scout = search_scout._Scout("weight", [], "fast", dict(CONFIG), [])
        action = {"tool": "read", "file": "AB80-spec.pdf", "query": "weight"}
        scout._deadline = time.monotonic() - 1
        assert scout._act(action) == ([], "No documents found")
        assert len(world.ran) == 1

    def test_one_step_runs_at_most_max_actions(self, world):
        actions = [{"tool": "search", "query": f"q{n}"} for n in range(search_scout.MAX_ACTIONS + 3)]
        _scout(world, [_doc("d1")], [{"keep": [1], "enough": False, "actions": actions}, {"keep": [1], "enough": True}])
        assert len(world.ran) == search_scout.MAX_ACTIONS

    def test_a_list_that_matches_no_file_is_noted_and_not_handed_over(self, world):
        report = _scout(world, [_doc("d1")], [
            {"keep": [1], "enough": False, "actions": [{"tool": "list", "words": "warranty"}]},
            {"keep": [1], "enough": True},
        ])
        assert "no file has these words" in world.llm.prompts[1]
        assert [doc["title"] for doc in report.documents] == ["d1"]

    def test_a_passage_found_twice_is_kept_once(self, world):
        world.results = {"weight": [_doc("d1"), _doc("empty", " "), _doc("new")]}
        report = _scout(world, [_doc("d1")], [
            {"keep": [], "enough": False, "actions": [{"tool": "search", "query": "weight"}]},
            {"keep": [1, 2, 3], "enough": True},
        ])
        assert [doc["title"] for doc in report.documents] == ["d1", "new"]
        assert "-> 1 new passages" in world.llm.prompts[1]

    def test_a_failed_action_does_not_lose_the_others(self, world):
        world.results = {"bad": RuntimeError("store down"), "good": [_doc("g")]}
        report = _scout(world, [_doc("d1")], [
            {"keep": [], "enough": False, "actions": [
                {"tool": "search", "query": "bad"}, {"tool": "search", "query": "good"},
            ]},
            {"keep": [2], "enough": True},
        ])
        assert report.documents[0]["title"] == "g"
        assert "did not finish" in world.llm.prompts[1]


@pytest.mark.unit
class TestWhatTheModelReads:
    def test_the_prompt_holds_names_conversation_passages_and_question(self, world):
        world.catalogue = _Catalogue(["AB80-manual.pdf", "AB90-manual.pdf", "notes.txt"])
        history = [{"prompt": f"q{n}", "response": f"a{n}"} for n in range(5)]
        _scout(world, [_doc("d1", "It weighs 3 kg")], [{"keep": [1], "enough": True}], history=history)
        prompt = world.llm.prompts[0]
        assert "User: q4\nAssistant: a4" in prompt and "q1" not in prompt, "the last turns only"
        assert "[1] d1\nIt weighs 3 kg" in prompt
        assert prompt.endswith("QUESTION:\nHow heavy is the AB80?")
        # The files of the code's family come by name, whatever the question's own ranking gave.
        assert {"query": None, "name": "AB", "limit": search_scout.MAX_CODE_NAMES} in world.catalogue.calls

    def test_the_names_stop_at_their_cap(self, world):
        world.catalogue = _Catalogue([f"{code}{n}.pdf" for code in ("AB", "CD", "EF", "GH") for n in range(50)])
        _scout(world, [], [{"keep": [], "enough": True}], question="Compare AB1, CD1, EF1 and GH1")
        assert world.llm.prompts[0].split("CONVERSATION:")[0].count(".pdf") == search_scout.MAX_NAMES
        assert "GH" not in [call["name"] for call in world.catalogue.calls], "enough names before the last code"

    def test_the_names_stop_when_the_time_is_up(self, world):
        listed = world.catalogue = _Catalogue(["AB80-manual.pdf"])
        scout = search_scout._Scout("AB80 or CD90", [], "fast", dict(CONFIG), [])
        scout._deadline = time.monotonic() - 1
        assert scout._file_names() == ["AB80-manual.pdf"]
        assert [call["name"] for call in listed.calls] == [None], "no lookup by code any more"

    def test_a_word_most_files_share_adds_no_names(self, world):
        world.catalogue = _Catalogue([f"ISO-{n}.pdf" for n in range(200)])
        _scout(world, [], [{"keep": [], "enough": True}], question="What does ISO 9001 ask for?")
        names = world.llm.prompts[0].split("CONVERSATION:")[0]
        assert names.count(".pdf") == search_scout.RANKED_NAMES

    def test_a_long_passage_is_shown_around_what_matched(self, world):
        text = "\n".join([f"filler line {n}" for n in range(300)] + ["The AB80 is heavy: 3 kg"])
        _scout(world, [_doc("d1", text)], [{"keep": [1], "enough": True}])
        assert "The AB80 is heavy: 3 kg" in world.llm.prompts[0]
        assert "filler line 0\n" not in world.llm.prompts[0]

    def test_the_call_is_billed_and_resolved_as_the_owners_model(self, world):
        _scout(world, [_doc("d1")], [{"keep": [1], "enough": True}])
        [created] = world.created
        assert created["model_id"] == MODEL and created["model_user_id"] == "owner"
        assert created["user_api_key"] == "agent-key" and created["agent_id"] == "agent"
        assert created["stateless"] is True and created["decoded_token"] == {"sub": "caller"}
        assert world.llm._token_usage_source == "rag_scout" and world.llm._request_id == "req"
        assert world.llm.requests[0]["model"] == "upstream-fast"
        assert world.llm.requests[0]["response_format"] == {"type": "json_object"}

    def test_a_provider_without_json_mode_is_asked_in_words_only(self, world):
        world.llm = _LLM([{"keep": [1], "enough": True}])
        world.llm.structured_output_kwarg = "response_schema"
        scout_documents("q", [_doc("d1")], search_model=MODEL, search_config=CONFIG)
        assert "response_format" not in world.llm.requests[0]


@pytest.mark.unit
class TestFailures:
    def test_an_unusable_model_changes_nothing(self, world):
        world.usable = False
        assert _scout(world, [_doc("d1")], []) is None
        assert not world.created

    @pytest.mark.parametrize("reply", [RuntimeError("provider down"), "sorry, no JSON", "[1, 2]"])
    def test_no_usable_reply_changes_nothing(self, world, reply):
        assert _scout(world, [_doc("d1")], [reply]) is None

    def test_a_later_failure_hands_over_everything_found(self, world):
        world.results = {"weight": [_doc("spec"), _doc("extra")]}
        report = _scout(world, [_doc("d1"), _doc("d2")], [
            {"keep": [2], "enough": False, "actions": [{"tool": "search", "query": "weight"}]},
            RuntimeError("provider down"),
        ])
        assert report.finished is False
        assert [doc["title"] for doc in report.documents] == ["d2", "d1", "spec", "extra"]

    def test_an_empty_reply_settles_nothing(self, world):
        documents = [_doc(f"d{n}") for n in range(1, 7)]
        report = _scout(world, documents, [{}])
        assert report.finished is False and report.documents == documents

    def test_a_slow_call_does_not_hold_the_turn(self, world, monkeypatch):
        monkeypatch.setattr(settings, "SEARCH_MODEL_TIMEOUT_SECONDS", 0.05)
        release = threading.Event()
        started = time.monotonic()
        try:
            assert _scout(world, [_doc("d1")], [lambda: release.wait(10) and "{}"]) is None
            assert time.monotonic() - started < 5
        finally:
            release.set()

    def test_no_model_call_starts_once_the_time_is_up(self, world, monkeypatch):
        monkeypatch.setattr(settings, "SEARCH_MODEL_TIMEOUT_SECONDS", 0.05)
        asked = MagicMock(return_value={"enough": True})
        monkeypatch.setattr(search_scout._Scout, "_ask", asked)
        monkeypatch.setattr(search_scout._Scout, "_file_names", lambda self: time.sleep(0.1))
        assert _scout(world, [_doc("d1")], []) is None
        asked.assert_not_called()

    def test_a_spent_run_still_stops(self, world):
        class _Spent(Exception):
            stops_run = True

        with pytest.raises(_Spent):
            _scout(world, [_doc("d1")], [_Spent()])

    def test_a_run_out_of_time_is_not_taken_for_a_slow_call(self, world):
        with pytest.raises(RunDeadlineExceeded):
            _scout(world, [_doc("d1")], [RunDeadlineExceeded()])

    def test_an_unexpected_failure_keeps_the_first_retrieval(self, world, monkeypatch):
        monkeypatch.setattr(search_scout, "_source_ids", MagicMock(side_effect=RuntimeError("bad config")))
        assert _scout(world, [_doc("d1")], []) is None

    def test_a_catalogue_failure_leaves_the_names_out(self, world):
        world.catalogue = MagicMock(side_effect=RuntimeError("no catalogue"))
        report = _scout(world, [_doc("d1")], [{"keep": [1], "enough": True}])
        assert report.finished is True and "FILE NAMES (the library's best matches):\n(none)" in world.llm.prompts[0]


@pytest.mark.unit
class TestOutcome:
    def test_a_source_it_found_passages_in_no_longer_counts_as_failed(self):
        first = SearchOutcome.of(["a", "b", "c", "d"], ["b", "c", "d"])
        report = ScoutReport([
            _doc("x", source_id="a"), _doc("y", source_id="b"), _doc("files", source_id="c", kind="catalogue"),
        ], True)
        assert outcome_after(first, report) == SearchOutcome(("a", "b", "c", "d"), ("c", "d"))


@pytest.mark.unit
class TestReading:
    @pytest.mark.parametrize("agent_type, model, expected", [
        ("classic", MODEL, True), ("Agentic ", MODEL, True), (None, MODEL, True), ("react", MODEL, True),
        ("research", MODEL, False), ("workflow", MODEL, False), ("classic", None, False), ("classic", "", False),
    ])
    def test_scouts(self, agent_type, model, expected):
        assert scouts(agent_type, model) is expected

    def test_numbers(self):
        assert _numbers([1, "2", "[3]", 0, 9, "x", None, 2.5, True], 3) == [1, 2, 3]
        assert _numbers("1, 2", 3) == []

    @pytest.mark.parametrize("raw, expected", [
        ({"tool": "search"}, {"tool": "search", "query": "asked", "file_words": ""}),
        ({"tool": "search", "query": " a  b ", "file_words": ["X", "Y"]},
         {"tool": "search", "query": "a b", "file_words": "X Y"}),
        ({"tool": "read", "query": "x"}, None),
        ({"tool": "read", "file": "f.pdf"}, {"tool": "read", "file": "f.pdf", "query": ""}),
        ({"tool": "list", "words": ""}, None),
        ({"tool": "delete", "words": "x"}, None),
        ("search", None),
    ])
    def test_action(self, raw, expected):
        assert _action(raw, "asked") == expected

    @pytest.mark.parametrize("raw, expected", [
        ('{"keep": [1]}', {"keep": [1]}),
        ('```json\n{"keep": [1]}\n```', {"keep": [1]}),
        ("{broken", None), ("{'a': 1}", None), ("", None), (None, None),
    ])
    def test_json_object(self, raw, expected):
        assert _json_object(raw) == expected
