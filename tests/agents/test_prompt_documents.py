"""The retrieved documents reach the model once, wherever the prompt puts them.

One rule for a chat, an unattended run, and a workflow step's system prompt
and message: ``{summaries}`` holds the documents, beside ``{{ }}`` variables
too, and a prompt without a document variable gets them with the question.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple
from unittest.mock import MagicMock, Mock, patch

import pytest

from docsgpt.agents.classic_agent import ClassicAgent
from tests.agents.test_headless_runner_sources import _run as _run_headless
from tests.agents.test_headless_runner_sources import _source
from tests.agents.test_workflow_node_prompt import _engine, _node, _run

pytestmark = pytest.mark.unit

TEXT = "Refunds take ZEBRA days."
DOCS = [{"text": TEXT, "title": "Refunds", "filename": "refunds.md", "source": "s1", "source_id": "s1"}]
QUESTION = "How long do refunds take?"
SP = "docsgpt.api.answer.services.stream_processor"

# Prompts that hold the documents themselves.
HOLDS_DOCUMENTS = [
    pytest.param("Today is {{ system.date }}.\n{summaries}", id="summaries-beside-a-variable"),
    pytest.param("{summaries}\n{{ source.citation_rules }}", id="summaries-beside-the-citation-rules"),
    pytest.param('{"day": "{{ system.date }}", "documents": {summaries}}', id="summaries-as-a-json-value"),
    pytest.param("Use these: {{ source['content'] }}", id="quoted-key"),
    pytest.param('Use these: {{ source[ "summaries" ] }}', id="double-quoted-key"),
]
# Prompts that hold none, though they look like it.
HOLDS_NONE = [
    pytest.param("Today is {{ system.date }}. Use {{summaries}}.", id="double-brace-typo"),
    pytest.param("An error's body is in resource.content.", id="plain-text-with-a-similar-name"),
    pytest.param("Read source.content of the ticket.", id="plain-text-with-the-same-name"),
    pytest.param("{{ system.date }}: the body is in resource.content.", id="template-with-a-similar-name"),
    pytest.param(
        "{{ agent.ticket.source.content }} {{ passthrough.source['content'] }}", id="source-key-of-another-value"
    ),
]


def _to_model(kwargs: Dict[str, Any], question: str = QUESTION) -> Tuple[str, str]:
    """The system prompt and the user message an agent built from ``kwargs`` sends."""
    llm = MagicMock(model_id="m")
    llm.get_supported_attachment_types = Mock(return_value=[])
    agent = ClassicAgent(**{**kwargs, "llm": llm, "llm_handler": Mock(), "tool_executor": MagicMock()})
    with patch("docsgpt.core.model_utils.get_token_limit", return_value=100_000):
        messages = agent._build_messages(kwargs["prompt"], question)
    return messages[0]["content"], messages[-1]["content"]


def _chat(prompt: str, _monkeypatch) -> Tuple[str, str]:
    from docsgpt.api.answer.services.prompt_renderer import format_docs_for_prompt
    from docsgpt.api.answer.services.stream_processor import StreamProcessor

    sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
    sp.agent_config = {"agent_type": "classic", "prompt_id": "custom", "user_api_key": None}
    sp.model_id = "m1"
    sp.source = {"active_docs": ["s1"]}
    sp.retrieved_docs = [dict(doc) for doc in DOCS]
    with patch(f"{SP}.get_prompt", return_value=prompt), patch(
        f"{SP}.get_provider_from_model_id", return_value="openai"
    ), patch(f"{SP}.get_api_key_for_provider", return_value="k"), patch(
        "docsgpt.llm.llm_creator.LLMCreator.create_llm"
    ), patch("docsgpt.llm.handlers.handler_creator.LLMHandlerCreator.create_handler"), patch(
        "docsgpt.agents.agent_creator.AgentCreator.create_agent"
    ) as create, patch.object(StreamProcessor, "_enabled_tool_names", return_value=set()):
        sp.create_agent(docs=sp.retrieved_docs, docs_together=format_docs_for_prompt(sp.retrieved_docs))
    return _to_model(create.call_args.kwargs)


def _headless(endpoint: str):
    def run(prompt: str, monkeypatch) -> Tuple[str, str]:
        monkeypatch.setattr("docsgpt.agents.headless_runner.authorized_prompt_id", lambda pid, *_a, **_k: pid)
        retriever = MagicMock()
        retriever.search.return_value = [dict(doc) for doc in DOCS]
        seen = _run_headless(
            monkeypatch, "classic", [_source("s1")], prompt_id="custom", prompt_text=prompt,
            retriever=retriever, endpoint=endpoint,
        )
        return _to_model(seen["agent_kwargs"])

    return run


def _step(monkeypatch, **config) -> Tuple[str, str]:
    """What a workflow step with one source sends."""
    engine, built = _engine(monkeypatch, docs=DOCS)
    # A step's message reads the documents the step's own search stored on the run.
    engine.agent.retrieved_docs = [dict(doc) for doc in DOCS]
    _run(engine, _node(sources=["s1"], **config))
    kwargs = {key: value for key, value in built[0].kwargs.items() if key not in (
        "agent_type", "tool_ids", "tool_owner", "tool_holder",
    )}
    return _to_model({**kwargs, "prompt": built[0].prompt}, built[0].queries[0])


def _step_prompt(prompt: str, monkeypatch) -> Tuple[str, str]:
    return _step(monkeypatch, system_prompt=prompt)


WAYS_TO_RUN = [
    pytest.param(_chat, id="chat"),
    pytest.param(_headless("webhook"), id="webhook"),
    pytest.param(_headless("schedule"), id="schedule"),
    pytest.param(_step_prompt, id="step"),
]


@pytest.mark.parametrize("run", WAYS_TO_RUN)
class TestSystemPrompt:
    @pytest.mark.parametrize("prompt", HOLDS_DOCUMENTS)
    def test_the_prompt_that_places_the_documents_holds_them(self, monkeypatch, run, prompt):
        system, user = run(prompt, monkeypatch)
        assert (system.count(TEXT), user.count(TEXT)) == (1, 0)
        assert "{summaries}" not in system

    @pytest.mark.parametrize("prompt", HOLDS_NONE)
    def test_any_other_prompt_gets_them_with_the_question(self, monkeypatch, run, prompt):
        system, user = run(prompt, monkeypatch)
        assert (system.count(TEXT), user.count(TEXT)) == (0, 1)

    def test_the_editors_citation_suggestion_keeps_the_documents(self, monkeypatch, run):
        from docsgpt.drafter.prompt_checks import prompt_checks

        def codes(prompt: str) -> set:
            return {check["code"] for check in prompt_checks(prompt)}

        prompt = "You answer questions about our product.\n{summaries}"
        assert "citations_missing" in codes(prompt)
        followed = prompt.replace("\n", "\n{{ source.citation_rules }}\n")
        assert "citations_missing" not in codes(followed)
        system, user = run(followed, monkeypatch)
        assert (system.count(TEXT), user.count(TEXT)) == (1, 0)
        assert "## Citations" in system


@pytest.mark.parametrize("run", WAYS_TO_RUN[:-1])
def test_a_plain_prompt_with_the_marker_holds_the_documents(monkeypatch, run):
    # A step sends text without a variable as typed (TestInlineText covers its system prompt).
    system, user = run("Use these:\n{summaries}", monkeypatch)
    assert (system.count(TEXT), user.count(TEXT)) == (1, 0)


class TestStepMessage:
    @pytest.mark.parametrize("message", HOLDS_DOCUMENTS)
    def test_a_message_that_places_the_documents_holds_them_once(self, monkeypatch, message):
        system, user = _step(monkeypatch, prompt_template=message)
        assert (system.count(TEXT), user.count(TEXT)) == (0, 1)
        assert "<documents>" not in user
        assert "{summaries}" not in user

    @pytest.mark.parametrize("message", HOLDS_NONE)
    def test_any_other_message_gets_them_beside_it(self, monkeypatch, message):
        system, user = _step(monkeypatch, prompt_template=message)
        assert (system.count(TEXT), user.count(TEXT)) == (0, 1)
        assert "<documents>" in user

    def test_a_message_without_variables_is_sent_as_typed_with_the_documents(self, monkeypatch):
        _system, user = _step(monkeypatch, prompt_template="Keep {summaries} as it is.")
        assert "Keep {summaries} as it is." in user
        assert user.count(TEXT) == 1
