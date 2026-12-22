"""Run real chat, schedule and search setup with the SDK boundary recorded."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from docsgpt.api.answer.services.stream_processor import StreamProcessor
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_yaml import BUILTIN_MODELS_DIR, load_model_yamls
from docsgpt.core.settings import settings
from docsgpt.llm.llm_creator import ModelNotAvailableError

ALTERNATIVE = "deepseek-v4-flash"
DESTINATION = "https://api.deepseek.com/v1"


@pytest.fixture
def client(monkeypatch):
    """One enabled alternative, a typo in the default provider and no outside calls."""
    for key in (
        "API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY",
        "OPEN_ROUTER_API_KEY", "NOVITA_API_KEY", "LLM_NAME", "OPENAI_BASE_URL", "MODELS_CONFIG_DIR",
        "FALLBACK_LLM_PROVIDER", "FALLBACK_LLM_NAME", "FALLBACK_LLM_API_KEY", "GUARDRAILS_JUDGE_MODEL",
    ):
        monkeypatch.setattr(settings, key, None)
    for catalog in load_model_yamls([BUILTIN_MODELS_DIR]):
        if catalog.api_key_env:
            monkeypatch.delenv(catalog.api_key_env, raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "alternative-key")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "opeani")
    monkeypatch.setattr(settings, "ENABLE_HOSTED_DOCSGPT", False)
    monkeypatch.setattr(ModelRegistry, "_user_models_for", lambda self, user_id: {})
    client = Mock()
    reply = SimpleNamespace(message=SimpleNamespace(content="ok"))
    client.return_value.chat.completions.create.return_value = SimpleNamespace(choices=[reply])
    monkeypatch.setattr("docsgpt.llm.openai.OpenAI", client)
    monkeypatch.setattr("docsgpt.llm.base.gen_cache", lambda method: method)
    monkeypatch.setattr("docsgpt.llm.base.gen_token_usage", lambda method: method)
    ModelRegistry.reset()
    yield client
    ModelRegistry.reset()


def _chat(monkeypatch, *, requested=None, saved=None):
    """Build an ordinary or shared-agent chat with no stored history, sources or tools."""
    processor = StreamProcessor({"model_id": requested, "question": "Hello"}, {"sub": "caller"})
    processor.agent_config.update(agent_type="classic", user_api_key=None, prompt_id="default")
    if saved is not None:
        processor._agent_data = {"user": "owner"}
        processor.agent_config.update(default_model_id=saved, user_id="owner", models=["owner-backup"])
    monkeypatch.setattr(processor, "_configure_agent", lambda: None)
    monkeypatch.setattr(processor, "_load_conversation_history", lambda: None)
    monkeypatch.setattr(processor, "pre_fetch_tools", lambda: {})
    monkeypatch.setattr(processor, "_get_prompt_content", lambda: "You help.")
    return processor


@pytest.mark.parametrize(
    ("provider", "url", "name"),
    [("opeani", None, None), ("openai", None, None), ("openai", "https://", "local"),
     ("openai_compatible", None, "glm-5.3")],
)
def test_no_default_refuses_chat_before_any_prefetch(client, monkeypatch, provider, url, name):
    monkeypatch.setattr(settings, "LLM_PROVIDER", provider)
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", url)
    monkeypatch.setattr(settings, "LLM_NAME", name)
    chat = _chat(monkeypatch)
    prefetch = Mock(return_value=(None, []))
    monkeypatch.setattr(chat, "pre_fetch_docs", prefetch)
    with pytest.raises(ModelNotAvailableError):
        chat.build_agent("Hello")
    prefetch.assert_not_called()
    client.assert_not_called()


@pytest.mark.parametrize("agent", [False, True])
def test_stale_hosted_choice_cannot_be_replaced_by_a_working_default(client, monkeypatch, agent):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    assert ModelRegistry.get_instance().default_model_id == ALTERNATIVE
    chat = _chat(monkeypatch, saved="docsgpt-local") if agent else _chat(monkeypatch, requested="docsgpt-local")
    with pytest.raises(ModelNotAvailableError):
        chat.build_agent("Hello")
    client.assert_not_called()


@pytest.mark.parametrize("agent", [False, True])
def test_explicit_chat_alternative_reaches_its_own_endpoint_despite_provider_typo(client, monkeypatch, agent):
    chat = _chat(monkeypatch, requested="docsgpt-local", saved=ALTERNATIVE) if agent else _chat(
        monkeypatch, requested=ALTERNATIVE
    )
    llm = chat.build_agent("Hello").llm
    assert llm.model_user_id == ("owner" if agent else "caller")
    assert llm.gen(model=llm.model_id, messages=[{"role": "user", "content": "Hello"}]) == "ok"
    client.assert_called_once_with(api_key="alternative-key", base_url=DESTINATION)
    client.return_value.chat.completions.create.assert_called_once()


def test_inherited_agent_default_keeps_the_owners_backup_scope(client, monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    llm = _chat(monkeypatch, saved="").build_agent("Hello").llm
    assert llm.model_user_id == "owner"
    assert llm._backup_models == ["owner-backup"]


@pytest.mark.parametrize("selected", [None, "docsgpt-local", "removed"])
def test_schedule_without_its_model_does_not_switch_to_another_client(client, monkeypatch, selected):
    from docsgpt.agents import headless_runner
    from docsgpt.api.user.scheduler_worker import _agent_config_for_schedule

    if selected:
        monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    schedule = {"user_id": "owner", "model_id": selected}
    monkeypatch.setattr(headless_runner, "_check_run_limits", Mock())
    monkeypatch.setattr(headless_runner, "get_prompt", lambda _: "You help.")
    prefetch = Mock(return_value=Mock(search=Mock(return_value=[])))
    monkeypatch.setattr(headless_runner.RetrieverCreator, "create_retriever", prefetch)
    with pytest.raises(ModelNotAvailableError):
        headless_runner.run_agent_headless(
            _agent_config_for_schedule(schedule), "Hello", endpoint="schedule", model_id_override=selected
        )
    prefetch.assert_not_called()
    client.assert_not_called()


def test_background_judge_does_not_substitute_a_default_for_a_saved_model(client, monkeypatch):
    from docsgpt.background.guard import _EngineOwner
    from docsgpt.guardrails.runtime import _judge_factory

    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    context = _EngineOwner(
        user_id="owner", agent_id="agent", agent_row={"default_model_id": "docsgpt-local"}, config=None
    )
    with pytest.raises(ModelNotAvailableError):
        _judge_factory(context)()
    client.assert_not_called()
    _judge_factory(context)(ALTERNATIVE)
    client.assert_called_once_with(api_key="alternative-key", base_url=DESTINATION)
