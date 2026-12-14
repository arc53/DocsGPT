"""Graph extraction asks for enough output on a provider that applies a default limit.

Anthropic sends ``max_tokens`` on every call (4,096 unless the caller names one), and a
dense chunk's entities, relationships and evidence quotes run past that: the answer is
cut mid-JSON and the chunk is lost. Extraction names a higher limit only where the
provider applies one; an answer still cut off is asked once more with a higher limit,
never repeated as it was, and is never written as a finished chunk.
"""

from __future__ import annotations

import json
import types
import uuid
from unittest.mock import MagicMock

import pytest

import docsgpt.graphrag.extraction as extraction
from docsgpt.core.model_settings import ModelCapabilities
from docsgpt.llm.anthropic import AnthropicLLM
from docsgpt.llm.llm_creator import LLMCreator
from docsgpt.storage.db.source_config import SourceConfig

GOOD = json.dumps({"entities": [{"name": "Ada", "type": "person", "description": "d"}], "relationships": []})
CUT = '{"entities":[{"name":"Ada","type":"person","description":"d"}],"relationships":[{"source":"Ada","tar'


class _Messages:
    """Messages API stand-in: answers in order, each a (text, stop_reason) pair."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        text, stop_reason = self.answers.pop(0)
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text=text)],
            stop_reason=stop_reason,
            usage=types.SimpleNamespace(
                input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0
            ),
        )


def _anthropic(answers, capabilities=None):
    llm = AnthropicLLM(api_key="sk-ant-test", model_id="claude-sonnet-4-6", capabilities=capabilities)
    messages = _Messages(answers)
    llm.anthropic = types.SimpleNamespace(messages=messages)
    return llm, messages


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "LLM_CACHE_ENABLED", False)


@pytest.mark.unit
class TestTheOutputLimit:
    def test_an_anthropic_call_asks_for_more_than_the_provider_default(self):
        llm, messages = _anthropic([(GOOD, "end_turn")])

        assert extraction._extract_chunk(llm, "Ada wrote code.", "c1") is not None

        assert [r["max_tokens"] for r in messages.requests] == [extraction.EXTRACTION_MAX_TOKENS]
        assert 4096 < extraction.EXTRACTION_MAX_TOKENS < extraction.EXTRACTION_RETRY_MAX_TOKENS <= 16384

    def test_a_provider_that_sends_no_limit_still_gets_none(self):
        seen = []

        class _OpenAILike:
            model_id = "gpt-x"

            def gen(self, model=None, messages=None, **kwargs):
                seen.append(kwargs)
                return GOOD

        assert extraction._extract_chunk(_OpenAILike(), "Ada wrote code.", "c1") is not None
        assert seen == [{}]

    def test_the_llm_names_a_limit_only_where_the_provider_applies_one(self):
        from docsgpt.llm.base import BaseLLM

        llm, _ = _anthropic([])
        assert llm.output_token_limit(12000) == 12000
        assert BaseLLM.default_max_tokens is None
        # The model's own cap still lowers what is asked for.
        capped, _ = _anthropic([], capabilities=ModelCapabilities(max_output_tokens=4096))
        assert capped.output_token_limit(12000) == 4096


@pytest.mark.unit
class TestACutOffAnswer:
    def test_is_asked_again_with_a_higher_limit(self):
        llm, messages = _anthropic([(CUT, "max_tokens"), (GOOD, "end_turn")])

        parsed = extraction._extract_chunk(llm, "Ada wrote code.", "c1")

        assert parsed["entities"][0]["name"] == "Ada"
        assert [r["max_tokens"] for r in messages.requests] == [
            extraction.EXTRACTION_MAX_TOKENS,
            extraction.EXTRACTION_RETRY_MAX_TOKENS,
        ]

    def test_cut_off_again_is_dropped_even_when_it_parses(self):
        """A cut answer can end on a closing brace and parse; what it lost is still lost."""
        partial = json.dumps({"entities": [{"name": "Ada"}]})
        llm, messages = _anthropic([(partial, "max_tokens"), (partial, "max_tokens")])

        assert extraction._extract_chunk(llm, "Ada wrote code.", "c1") is None
        assert len(messages.requests) == 2

    def test_is_not_asked_again_when_the_model_cannot_answer_longer(self):
        """A model capped at the limit already asked for would answer the same call the same way."""
        llm, messages = _anthropic([(CUT, "max_tokens")], capabilities=ModelCapabilities(max_output_tokens=4096))

        assert extraction._extract_chunk(llm, "Ada wrote code.", "c1") is None
        assert [r["max_tokens"] for r in messages.requests] == [4096]

    def test_from_a_provider_with_no_limit_to_raise_is_dropped(self):
        class _Gemini:
            model_id = "gemini-x"
            _last_finish_reason = None

            def __init__(self):
                self.calls = 0

            def gen(self, model=None, messages=None, **kwargs):
                self.calls += 1
                self._last_finish_reason = "length"
                return json.dumps({"entities": [{"name": "Ada"}]})

        llm = _Gemini()
        assert extraction._extract_chunk(llm, "Ada wrote code.", "c1") is None
        assert llm.calls == 1

    def test_is_never_marked_done(self, monkeypatch):
        store = MagicMock(name="GraphStore")
        store.pending_chunks.return_value = ["c1"]
        store.apply_chunk.return_value = (1, 0)
        store.count_nodes.return_value = 0
        monkeypatch.setattr("docsgpt.graphrag.store.GraphStore", lambda *a, **k: store)
        monkeypatch.setattr(extraction, "get_task_model_id", lambda user: "task-model")
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "EMBEDDINGS_BASE_URL", None)
        embedding = MagicMock()
        embedding.embed_documents.side_effect = lambda docs: [[0.0] * 8 for _ in docs]
        monkeypatch.setattr(extraction.EmbeddingsSingleton, "get_instance", staticmethod(lambda *a, **k: embedding))
        partial = json.dumps({"entities": [{"name": "Ada"}]})
        llm, messages = _anthropic([(partial, "max_tokens")] * 4)
        monkeypatch.setattr(LLMCreator, "create_llm", staticmethod(lambda *a, **k: llm))

        summary = extraction.extract_graph_for_source(
            str(uuid.uuid4()), user="owner-1", chunks=[{"doc_id": "c1", "text": "Ada wrote code."}],
            config=SourceConfig(),
        )

        assert summary["failed_chunks"] == 1 and summary["chunks_processed"] == 0
        assert not store.apply_chunk.called
        assert [c.args[1:3] for c in store.mark_chunk.call_args_list] == [("c1", "failed")]
        # Each pass asks once at the usual limit and once higher; none repeats a call as it was.
        assert [r["max_tokens"] for r in messages.requests] == [
            extraction.EXTRACTION_MAX_TOKENS,
            extraction.EXTRACTION_RETRY_MAX_TOKENS,
        ] * 2


def _down(*args, **kwargs):
    raise RuntimeError("primary down")


@pytest.mark.unit
class TestAFallback:
    """The limit is mapped through the model that answers, not copied from the primary's request."""

    def test_an_anthropic_fallback_behind_an_openai_primary_gets_the_limit_and_the_retry(self):
        from docsgpt.llm.openai import OpenAILLM

        primary = OpenAILLM(api_key="sk-test", model_id="gpt-4o-mini")
        primary._raw_gen = _down
        fallback, messages = _anthropic([(CUT, "max_tokens"), (GOOD, "end_turn")])
        primary._fallback_llm = fallback

        parsed = extraction._extract_chunk(primary, "Ada wrote code.", "c1")

        assert parsed["entities"][0]["name"] == "Ada"
        assert [r["max_tokens"] for r in messages.requests] == [
            extraction.EXTRACTION_MAX_TOKENS,
            extraction.EXTRACTION_RETRY_MAX_TOKENS,
        ]

    def test_an_openai_fallback_behind_an_anthropic_primary_gets_no_limit(self):
        from docsgpt.llm.openai import OpenAILLM

        primary, _ = _anthropic([])
        primary.anthropic = types.SimpleNamespace(messages=types.SimpleNamespace(create=_down))
        fallback = OpenAILLM(api_key="sk-test", model_id="gpt-4o-mini")
        sent = []

        def create(**kwargs):
            sent.append(kwargs)
            message = types.SimpleNamespace(content=GOOD, tool_calls=None)
            return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)], usage=None)

        fallback.client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
        )
        primary._fallback_llm = fallback

        assert extraction._extract_chunk(primary, "Ada wrote code.", "c1") is not None

        assert len(sent) == 1
        assert not {"max_tokens", "max_completion_tokens", "_output_tokens_wanted"} & set(sent[0])

    def test_a_cut_off_fallback_that_cannot_answer_longer_is_not_asked_again(self):
        from docsgpt.llm.openai import OpenAILLM

        primary = OpenAILLM(api_key="sk-test", model_id="gpt-4o-mini")
        primary._raw_gen = _down
        fallback, messages = _anthropic([(CUT, "max_tokens")], capabilities=ModelCapabilities(max_output_tokens=4096))
        primary._fallback_llm = fallback

        assert extraction._extract_chunk(primary, "Ada wrote code.", "c1") is None
        assert [r["max_tokens"] for r in messages.requests] == [4096]


@pytest.mark.unit
def test_the_prompt_asks_for_short_quotes_and_compact_json():
    prompt = extraction._SYSTEM_PROMPT.lower()
    assert "compact" in prompt and "short" in prompt
    assert extraction.EXTRACTION_PROMPT_VERSION != "graph-extract-2"
