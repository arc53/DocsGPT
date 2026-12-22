"""Run real chat, schedule and search setup with the SDK boundary recorded."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import Engine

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


@pytest.mark.parametrize("url", ["https://[bad", "http://host:bad/v1", "https://"])
def test_broken_primary_endpoint_cannot_block_an_explicit_alternative(client, monkeypatch, url):
    """An unrelated primary key must not claim a malformed endpoint or prevent an independent dispatch."""
    from docsgpt.llm.credential_scope import credential_hosts

    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "primary-only")
    monkeypatch.setattr(settings, "OPENAI_BASE_URL", url)
    monkeypatch.setattr(settings, "LLM_NAME", "custom")
    assert ModelRegistry.get_instance().default_model_id is None
    llm = _chat(monkeypatch, requested=ALTERNATIVE).build_agent("Hello").llm
    assert llm.gen(model=llm.model_id, messages=[{"role": "user", "content": "Hello"}]) == "ok"
    client.assert_called_once_with(api_key="alternative-key", base_url=DESTINATION)
    assert credential_hosts()["primary-only"] == set()


def test_inherited_agent_default_keeps_the_owners_backup_scope(client, monkeypatch):
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    llm = _chat(monkeypatch, saved="").build_agent("Hello").llm
    assert llm.model_user_id == "owner"
    assert llm._backup_models == ["owner-backup"]


@pytest.mark.parametrize("requested", [None, ALTERNATIVE])
def test_inheriting_a_team_default_preserves_team_scope_for_backups_and_search(
    client, monkeypatch, requested: str | None,
) -> None:
    """Choosing the default explicitly and inheriting it must use the same team credentials."""
    from docsgpt.workspaces.principal import principal_id

    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    chat = _chat(monkeypatch, requested=requested)
    chat.workspace_team_id = "10000000-0000-0000-0000-000000000001"
    agent = chat.build_agent("Hello")
    assert agent.model_id == ALTERNATIVE
    assert agent.llm.model_user_id == principal_id(chat.workspace_team_id)
    assert agent.model_user_id == agent.llm.model_user_id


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


@pytest.mark.fresh_db
@pytest.mark.parametrize(
    ("source", "model_id"),
    [("job", ALTERNATIVE), ("wake", ALTERNATIVE), ("job", "removed"), ("wake", "removed"), ("lost", None)],
)
def test_background_policy_checks_use_the_origin_or_continuation_model(
    client: Mock, monkeypatch: pytest.MonkeyPatch, pg_engine: Engine, source: str, model_id: str | None,
) -> None:
    """A finished job belongs to its starting turn. A new wake belongs to the next continuation."""
    from docsgpt.background import guard, jobs
    from docsgpt.background.context import BackgroundContext
    from docsgpt.guardrails.config import GuardrailsConfig
    from docsgpt.guardrails.types import TOOL_RESULT_BLOCKED_NOTE
    from docsgpt.storage.db.repositories.conversations import ConversationsRepository

    monkeypatch.setattr("docsgpt.storage.db.engine._engine", pg_engine)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "docsgpt")
    assert ModelRegistry.get_instance().default_model_id == "docsgpt-local"
    control = {
        "check": "policy", "stage": "tool_result", "action": "block", "settings": {"policy": "Check the content."}
    }
    floor = GuardrailsConfig(enabled=True, mode="scan_all", fail_open=False, controls=[control])
    monkeypatch.setattr("docsgpt.guardrails.floor._floor", floor)
    reply = SimpleNamespace(message=SimpleNamespace(content='{"violation":false}'))
    create = client.return_value.chat.completions.create
    create.return_value = SimpleNamespace(choices=[reply])
    with pg_engine.begin() as conn:
        repo = ConversationsRepository(conn)
        cid = str(repo.create("caller", "chat")["id"])
        origin = repo.append_message(cid, {"model_id": model_id, "prompt": "first", "response": "ok"})
        if source != "wake":
            repo.append_message(cid, {"model_id": "docsgpt-local", "prompt": "later", "response": "ok"})
        else:
            repo.append_message(cid, {"prompt": "no model", "response": "ok"})

    if source != "wake":
        context = BackgroundContext(
            user_id="caller", conversation_id=cid, origin_message_id=origin["id"] if source == "job" else None
        )
        job, _ = jobs.create_job(context, tool_name="read_webpage", action_name="read", journal_key="c1", arguments={})
        done = jobs.finalize(job["id"], status="completed", result={"text": "private result"}, deliver=False)
        guarded = done["result"]["text"]
    else:
        payload = guard.guard_payload(
            user_id="caller", conversation_id=cid, source="monitor", payload={"text": "private result"}
        )
        guarded = payload.get("withheld") or payload["text"]
    if model_id != ALTERNATIVE:
        client.assert_not_called()
        assert guarded == TOOL_RESULT_BLOCKED_NOTE
    else:
        client.assert_called_once_with(api_key="alternative-key", base_url=DESTINATION)
        create.assert_called_once()
        assert "private result" in create.call_args.kwargs["messages"][-1]["content"]
        assert guarded == "private result"


def test_explicit_schedule_model_uses_its_own_endpoint_and_keeps_the_owners_backups(client, monkeypatch):
    from docsgpt.agents import headless_runner
    from docsgpt.agents.classic_agent import ClassicAgent

    def answer(agent, query):
        assert agent.model_user_id == "owner"
        assert agent.llm._backup_models == ["owner-backup"]
        yield {"answer": agent.llm.gen(model=agent.model_id, messages=[{"role": "user", "content": query}])}

    monkeypatch.setattr(headless_runner, "_check_run_limits", Mock())
    monkeypatch.setattr(headless_runner, "get_prompt", lambda _: "You help.")
    monkeypatch.setattr(headless_runner.ToolExecutor, "get_enabled_tool_names", lambda self: set())
    monkeypatch.setattr(ClassicAgent, "gen", answer)
    result = headless_runner.run_agent_headless(
        {"user_id": "owner", "default_model_id": "removed", "models": [ALTERNATIVE, "owner-backup"]},
        "Hello", endpoint="schedule", model_id_override=ALTERNATIVE, payer="caller",
    )
    assert result["answer"] == "ok"
    client.assert_called_once_with(api_key="alternative-key", base_url=DESTINATION)
    client.return_value.chat.completions.create.assert_called_once()


@pytest.mark.fresh_db
@pytest.mark.parametrize(
    ("queued", "removed"), [(False, False), (True, False), (False, True)], ids=["direct", "queued", "removed"]
)
def test_personal_chat_task_keeps_the_turn_model_at_fire_time(
    client: Mock, monkeypatch: pytest.MonkeyPatch, pg_engine: Engine, queued: bool, removed: bool,
) -> None:
    """Exercise the chat tool and the scheduled worker with a hosted default and private history."""
    from docsgpt.api.user.scheduler_worker import execute_scheduled_run_body
    from docsgpt.background import celery_runner, jobs
    from docsgpt.background.context import bind_turn
    from docsgpt.storage.db.repositories.conversations import ConversationsRepository
    from docsgpt.storage.db.repositories.schedule_runs import ScheduleRunsRepository
    from docsgpt.storage.db.repositories.schedules import SchedulesRepository

    monkeypatch.setattr("docsgpt.storage.db.engine._engine", pg_engine)
    monkeypatch.setattr("docsgpt.notifications.notify.notify_user", Mock())
    monkeypatch.setattr(settings, "LLM_PROVIDER", "docsgpt")
    monkeypatch.setattr(settings, "DEFAULT_CHAT_TOOLS", ["scheduler"])
    assert ModelRegistry.get_instance().default_model_id == "docsgpt-local"
    with pg_engine.begin() as conn:
        repo = ConversationsRepository(conn)
        cid = str(repo.create("caller", "chat")["id"])
        turn = repo.append_message(cid, {"prompt": "private history", "response": "ok", "model_id": ALTERNATIVE})
        mid = str(turn["id"])

    chat = _chat(monkeypatch, requested=ALTERNATIVE)
    chat.conversation_id = cid
    executor = chat.build_agent("Hello").tool_executor
    executor.message_id = mid
    tools = executor.get_tools()
    executor.prepare_tools_for_llm(tools)
    arguments = {"instruction": "follow up", "delay": "1h", "model_id": "docsgpt-local"}
    if queued:
        bind_turn(executor, conversation_id=cid, message_id=mid, decoded_token=chat.decoded_token)
        monkeypatch.setattr(celery_runner, "enqueue", Mock(return_value=True))
        monkeypatch.setattr(jobs, "_deliver", Mock())
        arguments["background"] = True
    call = SimpleNamespace(name="schedule_task", id="call", arguments=json.dumps(arguments), thought_signature=None)
    list(executor.execute(tools, call, "OpenAILLM"))
    if queued:
        job_id, payload = celery_runner.enqueue.call_args.args
        assert celery_runner.run_job(job_id, payload)["state"] == "finished"

    with pg_engine.begin() as conn:
        [task] = SchedulesRepository(conn).list_for_conversation("caller", cid)
        # A later turn chose a different model. The task still belongs to the earlier turn.
        ConversationsRepository(conn).append_message(
            cid, {"prompt": "later", "response": "ok", "model_id": "docsgpt-local"}
        )
        run = ScheduleRunsRepository(conn).record_pending(task["id"], "caller", None, datetime.now(timezone.utc))
    client.assert_called_once_with(api_key="alternative-key", base_url=DESTINATION)
    client.reset_mock()
    if removed:
        monkeypatch.delenv("DEEPSEEK_API_KEY")
        ModelRegistry.reset()
    reply = SimpleNamespace(delta=SimpleNamespace(content="done"), finish_reason="stop")
    create = client.return_value.chat.completions.create
    create.return_value = [SimpleNamespace(choices=[reply])]
    result = execute_scheduled_run_body(run["id"], None)
    if removed:
        client.assert_not_called()
        assert result["status"] == "failed"
    else:
        client.assert_called_once_with(api_key="alternative-key", base_url=DESTINATION)
        create.assert_called_once()
        assert create.call_args.kwargs["model"] == ALTERNATIVE
        assert {"role": "user", "content": "private history"} in create.call_args.kwargs["messages"]
        assert result["status"] == "success"
    assert task["model_id"] == ALTERNATIVE


@pytest.fixture
def corpus(client, monkeypatch):
    """A single in-memory document. Both search paths still use their real retrieval and prescreen code."""
    from tests.api.user.sources.test_retrieval_test import _RankedStore

    store = _RankedStore(["private document"])
    monkeypatch.setattr("docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", lambda *a, **kw: store)
    monkeypatch.setattr(settings, "PER_SOURCE_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(settings, "INTERNAL_SEARCH_TIMEOUT_SECONDS", 0)
    reply = SimpleNamespace(message=SimpleNamespace(content='{"keep":[0]}'))
    client.return_value.chat.completions.create.return_value = SimpleNamespace(choices=[reply])
    return client


def _retrieval(model: str | None = None) -> dict:
    """A prescreen, optionally pinned to a model of its own."""
    return {"chunks": 1, "prescreen": {"candidate_k": 2, "batch_size": 2, "max_keep": 1, "model": model}}


def _assert_one_prescreen(client) -> None:
    """Only the explicitly selected compatible endpoint received the query and the document."""
    client.assert_called_once_with(api_key="alternative-key", base_url=DESTINATION)
    create = client.return_value.chat.completions.create
    create.assert_called_once()
    assert create.call_args.kwargs["model"] == ALTERNATIVE
    content = create.call_args.kwargs["messages"][-1]["content"]
    assert "private query" in content and "private document" in content


@pytest.mark.parametrize("model", [None, "docsgpt-local", "removed", ALTERNATIVE, "off"])
def test_retrieval_test_only_sends_text_to_an_enabled_prescreen_model(corpus, monkeypatch, pg_conn, model):
    from flask import Flask

    from tests.api.user.sources.test_retrieval_test import _patch_db, _post, _seed_source

    if model in ("docsgpt-local", "removed"):
        monkeypatch.setattr(settings, "LLM_PROVIDER", "openai_compatible")
    source = _seed_source(pg_conn)
    retrieval = {} if model == "off" else _retrieval(model)
    with _patch_db(pg_conn):
        response = _post(Flask(__name__), str(source["id"]), {"query": "private query", "retrieval": retrieval})
    if model == ALTERNATIVE:
        _assert_one_prescreen(corpus)
    else:
        corpus.assert_not_called()
    if model in (ALTERNATIVE, "off"):
        assert response.status_code == 200
        assert response.json["chunks"][0]["text"] == "private document"
    else:
        assert response.status_code == 400
        assert response.json["code"] == "model_unavailable"


@pytest.mark.parametrize("removed_before_search", [True, False])
def test_retrieval_test_reports_a_deleted_prescreen_model_even_on_the_first_request(
    corpus, pg_conn, monkeypatch, removed_before_search: bool,
) -> None:
    """A stale catalogue entry must never turn a test into a successful unscreened search."""
    from uuid import uuid4

    from flask import Flask

    from docsgpt.core.model_settings import AvailableModel, ModelProvider
    from tests.api.user.sources.test_retrieval_test import _RankedStore, _patch_db, _post, _seed_source

    source = _seed_source(pg_conn)
    model_id = str(uuid4())
    cached = AvailableModel(
        id=model_id, provider=ModelProvider.OPENAI_COMPATIBLE, display_name="Removed", source="user",
        base_url=DESTINATION, upstream_model_id=ALTERNATIVE, api_key="old-key",
    )
    registry = ModelRegistry.get_instance()
    monkeypatch.setattr(registry, "_user_models_for", lambda user: {model_id: cached})
    # The row disappears before testing or between validation and screening.
    store = Mock(return_value=_RankedStore(["first", "second"]))
    fresh = Mock(side_effect=lambda *args, **kw: None if removed_before_search or store.called else cached)
    monkeypatch.setattr(registry, "get_dispatch_model", fresh)
    monkeypatch.setattr("docsgpt.retriever.classic_rag.VectorCreator.create_vectorstore", store)
    with _patch_db(pg_conn):
        response = _post(
            Flask(__name__), str(source["id"]), {"query": "private query", "retrieval": _retrieval(model_id)},
        )
    assert response.status_code == 400
    assert response.json["code"] == "model_unavailable"
    assert "chunks" not in response.json
    assert store.called is not removed_before_search
    corpus.assert_not_called()


@pytest.mark.parametrize(("choice", "status"), [("team", 200), ("personal", 400), ("outside", 404)])
def test_retrieval_test_resolves_models_in_the_selected_workspace(corpus, pg_conn, monkeypatch, choice, status):
    """A team test can send text only to a model the caller can use in that workspace."""
    from uuid import uuid4

    from flask import Flask, request

    from docsgpt.api.user.sources.retrieval_test import SourceSearch
    from docsgpt.core.model_settings import AvailableModel, ModelProvider
    from docsgpt.storage.db.repositories.teams import TeamsRepository
    from docsgpt.workspaces.context import WORKSPACE_HEADER
    from docsgpt.workspaces.principal import principal_id
    from tests.api.user.sources.test_retrieval_test import _patch_db, _seed_source

    source = _seed_source(pg_conn, user="caller")
    tid = str(TeamsRepository(pg_conn).create("Ops", f"ops-{uuid4().hex[:6]}", "caller")["id"])
    model_id = str(uuid4())
    owner = principal_id(tid) if choice == "team" else "caller"
    model = AvailableModel(
        id=model_id, provider=ModelProvider.OPENAI_COMPATIBLE, display_name="Private model",
        base_url=DESTINATION, upstream_model_id=ALTERNATIVE, api_key="workspace-key",
        source="team" if choice == "team" else "user",
    )
    monkeypatch.setattr(
        ModelRegistry, "_user_models_for", lambda self, user: {model_id: model} if user == owner else {}
    )
    monkeypatch.setattr("docsgpt.security.safe_url.validate_user_base_url", lambda url: None)
    monkeypatch.setattr("docsgpt.security.safe_url.pinned_httpx_client", lambda url: Mock())
    with _patch_db(pg_conn), Flask(__name__).test_request_context(
        "/api/sources/test/search", method="POST",
        headers={WORKSPACE_HEADER: tid if choice != "outside" else str(uuid4())},
        json={"query": "private query", "retrieval": _retrieval(model_id)},
    ):
        request.decoded_token = {"sub": "caller"}
        response = SourceSearch().post(str(source["id"]))
    if choice == "team":
        corpus.return_value.chat.completions.create.assert_called_once()
        assert corpus.call_args.kwargs["api_key"] == "workspace-key"
    else:
        corpus.assert_not_called()
    assert response.status_code == status


@pytest.mark.parametrize(
    ("request_model", "prescreen_model"),
    [(None, None), (None, "docsgpt-local"), ("docsgpt-local", None), (None, ALTERNATIVE), (ALTERNATIVE, None)],
)
def test_internal_search_only_calls_a_selected_model(corpus, request_model, prescreen_model):
    from docsgpt.agents.tools.internal_search import InternalSearchTool, build_internal_tool_config

    config = build_internal_tool_config(
        source={"active_docs": ["source"]}, sources=[{"id": "source", "retrieval": _retrieval(prescreen_model)}],
        decoded_token={"sub": "caller"}, llm_name="docsgpt", **({"model_id": request_model} if request_model else {}),
    )
    result = InternalSearchTool(config)._execute_search(query="private query")
    if ALTERNATIVE in (prescreen_model, request_model):
        _assert_one_prescreen(corpus)
    else:
        corpus.assert_not_called()
    assert "private document" in result


def test_no_model_rephrases_nothing_even_with_history(client):
    from docsgpt.retriever.classic_rag import ClassicRAG
    from docsgpt.retriever.graph_rag import GraphRAGRetriever

    for retriever in (ClassicRAG, GraphRAGRetriever):
        search = retriever(
            source={"active_docs": ["source"], "question": "private query"},
            chat_history=[{"prompt": "private history", "response": "private answer"}],
        )
        assert search.search_query == "private query"
    client.assert_not_called()
