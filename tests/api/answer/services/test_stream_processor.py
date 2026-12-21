"""Tests for docsgpt/api/answer/services/stream_processor.py.

The previous suite was tightly coupled to Mongo (mock_mongo_db fixture,
bson.ObjectId, bson.DBRef, find_one, etc.) which no longer exist after the
Mongo -> Postgres cutover. Rewriting these ~18 tests against the new
repositories (AgentsRepository / PromptsRepository / ConversationsRepository)
requires meaningful setup that is best done alongside the migration of the
StreamProcessor internals themselves.
"""

import pytest


# A static 24-hex-char string that is a valid ObjectId hex representation.
_STATIC_OID = "507f1f77bcf86cd799439011"


@pytest.mark.unit
class TestGetPromptFunction:
    pass

@pytest.mark.unit
class TestStreamProcessorInitialization:
    pass

    def test_initializes_with_decoded_token(self):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        conv_id = _STATIC_OID
        request_data = {
            "question": "What is Python?",
            "conversation_id": conv_id,
        }
        decoded_token = {"sub": "user_123", "email": "test@example.com"}

        processor = StreamProcessor(request_data, decoded_token)

        assert processor.data == request_data
        assert processor.decoded_token == decoded_token
        assert processor.initial_user_id == "user_123"
        assert processor.conversation_id == request_data["conversation_id"]

    def test_initializes_without_token(self):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        request_data = {"question": "Test question"}

        processor = StreamProcessor(request_data, None)

        assert processor.decoded_token is None
        assert processor.initial_user_id is None
        assert processor.data == request_data

    def test_initializes_default_attributes(self):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        processor = StreamProcessor({"question": "Test"}, {"sub": "user_123"})

        assert processor.source == {}
        assert processor.all_sources == []
        assert processor.attachments == []
        assert processor.history == []
        assert processor.agent_config == {}
        assert processor.retriever_config == {}
        assert processor.is_shared_usage is False
        assert processor.shared_token is None

    def test_extracts_conversation_id_from_request(self):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        conv_id = _STATIC_OID
        request_data = {"question": "Test", "conversation_id": conv_id}

        processor = StreamProcessor(request_data, {"sub": "user_123"})

        assert processor.conversation_id == conv_id


@pytest.mark.unit
class TestStreamProcessorHistoryLoading:
    pass

    def test_uses_request_history_when_no_conversation_id(self):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        request_data = {
            "question": "What is Python?",
            "history": [{"prompt": "Hello", "response": "Hi there!"}],
        }

        processor = StreamProcessor(request_data, {"sub": "user_123"})

        assert processor.conversation_id is None


@pytest.mark.unit
class TestStreamProcessorAgentConfiguration:
    pass

    def test_uses_default_config_without_api_key(self):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        request_data = {"question": "Test"}

        processor = StreamProcessor(request_data, {"sub": "user_123"})
        processor._configure_agent()

        assert isinstance(processor.agent_config, dict)
        assert processor.agent_id is None

    def test_embedded_workflow_without_saved_id(self):
        """A preview run with no saved workflow id carries no ``workflow_id``."""
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        request_data = {
            "question": "Test",
            "workflow": {"nodes": [], "edges": []},
        }
        processor = StreamProcessor(request_data, {"sub": "user_123"})
        processor._configure_agent()

        assert processor.agent_config["agent_type"] == "workflow"
        assert processor.agent_config["workflow"] == {"nodes": [], "edges": []}
        assert "workflow_id" not in processor.agent_config

    def test_embedded_workflow_with_saved_id_persists_run(self):
        """A saved workflow id alongside the embedded graph is captured so the
        run can persist a ``workflow_runs`` row for artifact listing."""
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        request_data = {
            "question": "Test",
            "workflow": {"nodes": [], "edges": []},
            "workflow_id": "11111111-1111-1111-1111-111111111111",
        }
        processor = StreamProcessor(request_data, {"sub": "user_123"})
        processor._configure_agent()

        assert processor.agent_config["agent_type"] == "workflow"
        assert (
            processor.agent_config["workflow_id"]
            == "11111111-1111-1111-1111-111111111111"
        )
        assert processor.agent_config["workflow_owner"] == "user_123"


_GRAPH = {"nodes": [], "edges": []}
_WORKFLOW_AGENT_ROW = {
    "_id": "agent_1",
    "prompt_id": "default",
    "agent_type": "workflow",
    "key": "agent_key",
    "user": "owner_1",
    "workflow_id": "11111111-1111-1111-1111-111111111111",
}


def _configured(monkeypatch, data, token, *, agent_key=None, trace_source="stream", **kwargs):
    """A processor whose ``_configure_agent`` ran, with the agent lookups faked.

    ``agent_key`` is what ``_get_agent_key`` answers: ``(key, shared, token)``.
    """
    from docsgpt.api.answer.services import stream_processor as sp_module
    from docsgpt.api.answer.services.stream_processor import StreamProcessor

    monkeypatch.setattr(sp_module, "team_of_principal", lambda _principal: None)
    monkeypatch.setattr(StreamProcessor, "_chat_workspace", lambda self, *a, **kw: None)
    monkeypatch.setattr(
        StreamProcessor, "_get_agent_key", lambda self, *a: agent_key or (None, False, None)
    )
    monkeypatch.setattr(
        StreamProcessor, "_get_data_from_api_key", lambda self, *a, **kw: dict(_WORKFLOW_AGENT_ROW)
    )
    processor = StreamProcessor(data, token, trace_source=trace_source, **kwargs)
    processor._configure_agent()
    return processor


@pytest.mark.unit
class TestBuilderPreviewFlag:
    """The server alone decides that a run is the builder's Preview."""

    def test_preview_flag_only_for_agentless_embedded_graph(self, monkeypatch):
        preview = _configured(monkeypatch, {"question": "q", "workflow": dict(_GRAPH)}, {"sub": "user_123"})
        assert preview.builder_preview is True

        saved_id = {"question": "q", "workflow": dict(_GRAPH), "workflow_id": "11111111-1111-1111-1111-111111111111"}
        assert _configured(monkeypatch, saved_id, {"sub": "user_123"}).builder_preview is True

        not_preview = {
            "a chat": ({"question": "q"}, {"sub": "user_123"}, {}),
            "a graph that is not a dict": ({"question": "q", "workflow": "wf_1"}, {"sub": "user_123"}, {}),
            "no caller": ({"question": "q", "workflow": dict(_GRAPH)}, None, {}),
            "a caller with no id": ({"question": "q", "workflow": dict(_GRAPH)}, {"sub": ""}, {}),
            "an agent": (
                {"question": "q", "workflow": dict(_GRAPH), "agent_id": "agent_1"},
                {"sub": "owner_1"},
                {"agent_key": ("agent_key", False, None)},
            ),
            "a shared agent": (
                {"question": "q", "workflow": dict(_GRAPH), "agent_id": "agent_1"},
                {"sub": "visitor"},
                {"agent_key": ("agent_key", True, "share_token")},
            ),
            "an API key": ({"question": "q", "workflow": dict(_GRAPH), "api_key": "agent_key"}, None, {}),
            "/v1": (
                {"question": "q", "workflow": dict(_GRAPH), "api_key": "agent_key"},
                {"sub": "owner_1"},
                {"trace_source": "v1", "external_caller": True},
            ),
            "/answer": ({"question": "q", "workflow": dict(_GRAPH)}, {"sub": "user_123"}, {"trace_source": "answer"}),
        }
        for case, (data, token, kwargs) in not_preview.items():
            assert _configured(monkeypatch, data, token, **kwargs).builder_preview is False, case

    def test_a_resume_is_never_the_preview(self, monkeypatch):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        processor = StreamProcessor(
            {"workflow": dict(_GRAPH), "tool_actions": [{"call_id": "c1"}], "conversation_id": _STATIC_OID},
            {"sub": "user_123"},
        )
        assert processor.builder_preview is False
        assert processor._is_builder_preview() is False

    def test_the_decision_reads_the_request_and_caller_alone(self):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        def decided(data, token=None, **kwargs):
            return StreamProcessor(data, token or {"sub": "user_123"}, **kwargs)._is_builder_preview()

        graph = {"question": "q", "workflow": dict(_GRAPH)}
        assert decided(graph) is True
        assert decided({**graph, "agent_id": "agent_1"}) is False
        assert decided({**graph, "api_key": "agent_key"}) is False
        assert decided({"question": "q", "workflow": "wf_1"}) is False
        assert decided(graph, external_caller=True) is False
        assert decided(graph, trace_source="v1") is False
        # The caller the token names when the request arrived, not one a later step swapped in.
        swapped = StreamProcessor(graph, {"sub": "user_123"})
        swapped.decoded_token = {"sub": "owner_1"}
        assert swapped._is_builder_preview() is False

    def test_only_the_preview_tells_the_workflow_agent(self, monkeypatch):
        from unittest.mock import MagicMock

        from docsgpt.api.answer.services import stream_processor as sp_module

        def built_kwargs(processor):
            captured = {}

            def create(agent_type, **kwargs):
                captured.update(kwargs)
                return MagicMock()

            processor._get_prompt_content = MagicMock(return_value="prompt")
            processor.prompt_renderer = MagicMock()
            processor.prompt_renderer.render_prompt.return_value = "rendered"
            processor.model_id = None
            monkeypatch.setattr(sp_module, "get_api_key_for_provider", lambda _p: "key")
            monkeypatch.setattr("docsgpt.llm.llm_creator.LLMCreator.create_llm", MagicMock())
            monkeypatch.setattr(
                "docsgpt.llm.handlers.handler_creator.LLMHandlerCreator.create_handler", MagicMock()
            )
            monkeypatch.setattr("docsgpt.agents.agent_creator.AgentCreator.create_agent", create)
            processor.create_agent()
            return captured

        preview = _configured(monkeypatch, {"question": "q", "workflow": dict(_GRAPH)}, {"sub": "user_123"})
        assert built_kwargs(preview)["show_prompt_detail"] is True

        agent_run = _configured(
            monkeypatch,
            {"question": "q", "agent_id": "agent_1"},
            {"sub": "owner_1"},
            agent_key=("agent_key", False, None),
        )
        assert "show_prompt_detail" not in built_kwargs(agent_run)



@pytest.mark.unit
class TestStreamProcessorDocPrefetch:
    pass

    def test_prefetch_skipped_when_no_active_docs(self):
        from unittest.mock import MagicMock

        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        processor = StreamProcessor(
            {"question": "Hi there"},
            {"sub": "user_123"},
        )
        processor.initialize()
        processor.create_retriever = MagicMock()

        docs_together, docs = processor.pre_fetch_docs("Hi there")

        processor.create_retriever.assert_not_called()
        assert docs_together is None
        assert docs is None

    def test_prefetch_skipped_when_active_docs_is_default(self):
        from unittest.mock import MagicMock

        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        processor = StreamProcessor(
            {"question": "Hi", "active_docs": "default"},
            {"sub": "user_123"},
        )
        processor.initialize()
        processor.create_retriever = MagicMock()

        docs_together, docs = processor.pre_fetch_docs("Hi")

        processor.create_retriever.assert_not_called()
        assert docs_together is None
        assert docs is None





@pytest.mark.unit
class TestStreamProcessorAttachments:
    pass

    def test_handles_empty_attachments(self):
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        request_data = {"question": "Simple question"}

        processor = StreamProcessor(request_data, {"sub": "user_123"})

        assert processor.attachments == []
        assert (
            "attachments" not in processor.data
            or processor.data.get("attachments") is None
        )


@pytest.mark.unit
class TestToolPreFetch:
    """Tests for tool pre-fetching with saved parameter values."""


@pytest.mark.unit
class TestBuildContinuationFromMessages:
    """Stateless tool continuation rebuilt from the resent messages array.

    OpenAI-compatible clients (opencode, etc.) resend the full conversation but
    carry no conversation_id, so the agent + pending tool calls are reconstructed
    directly from the request instead of from server-side ``pending_tool_state``.
    """

    @pytest.fixture(autouse=True)
    def _no_exposed_secrets(self, monkeypatch):
        # No database here: the user showed the assistant no secrets (a failed lookup would refuse the call).
        monkeypatch.setattr("docsgpt.monitors.secret_refs.exposed_values_strict", lambda user: {})

    @staticmethod
    def _make_processor():
        from unittest.mock import MagicMock

        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        processor = StreamProcessor({"question": ""}, {"sub": "user_123"})
        fake_agent = MagicMock()
        fake_agent.tool_executor.get_tools.return_value = {"search": object()}
        # build_agent touches the DB / config; stub it for this unit test.
        processor.build_agent = MagicMock(return_value=fake_agent)
        return processor, fake_agent

    def _messages_with_tool_call(self, arguments):
        return [
            {"role": "system", "content": "You are a bot"},
            {"role": "user", "content": "search the docs"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search", "arguments": arguments},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "found it"},
        ]

    def test_rebuilds_pending_tool_calls_and_prior_messages(self):
        processor, fake_agent = self._make_processor()
        messages = self._messages_with_tool_call('{"q": "docs"}')
        tool_actions = [{"call_id": "call_1", "result": "found it"}]

        (
            agent,
            prior_messages,
            tools_dict,
            pending_tool_calls,
            returned_actions,
            reasoning,
        ) = processor.build_continuation_from_messages(messages, tool_actions)

        assert agent is fake_agent
        assert tools_dict == fake_agent.tool_executor.get_tools.return_value
        assert returned_actions is tool_actions
        assert reasoning == ""
        # prior_messages stop before the assistant-with-tool_calls message.
        assert prior_messages == messages[:2]
        assert len(pending_tool_calls) == 1
        call = pending_tool_calls[0]
        assert call["call_id"] == "call_1"
        assert call["name"] == "search"
        assert call["tool_name"] == "search"
        assert call["action_name"] == "search"
        assert call["arguments"] == {"q": "docs"}
        processor.build_agent.assert_called_once_with("")

    def test_invalid_json_arguments_default_to_empty_dict(self):
        processor, _ = self._make_processor()
        messages = self._messages_with_tool_call("not-json")

        _, _, _, pending_tool_calls, _, _ = (
            processor.build_continuation_from_messages(messages, [])
        )

        assert pending_tool_calls[0]["arguments"] == {}

    def test_dict_arguments_passed_through(self):
        processor, _ = self._make_processor()
        messages = self._messages_with_tool_call({"already": "parsed"})

        _, _, _, pending_tool_calls, _, _ = (
            processor.build_continuation_from_messages(messages, [])
        )

        assert pending_tool_calls[0]["arguments"] == {"already": "parsed"}

    def test_uses_last_assistant_tool_call_message(self):
        processor, _ = self._make_processor()
        messages = [
            {"role": "user", "content": "first"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "old",
                        "type": "function",
                        "function": {"name": "search", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "old", "content": "r1"},
            {"role": "user", "content": "second"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "new",
                        "type": "function",
                        "function": {"name": "search", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "new", "content": "r2"},
        ]

        _, prior_messages, _, pending_tool_calls, _, _ = (
            processor.build_continuation_from_messages(messages, [])
        )

        assert pending_tool_calls[0]["call_id"] == "new"
        # Everything up to (not including) the last assistant tool_calls message.
        assert prior_messages == messages[:4]

    def _gated_processor(self):
        """A processor whose agent has a real executor: create_issue needs approval, list_issues not."""
        from unittest.mock import MagicMock

        from docsgpt.agents.tool_executor import ToolExecutor
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        tools = {
            "t1": {
                "id": "t1",
                "name": "github",
                "actions": [
                    {"name": "create_issue", "description": "c", "active": True, "require_approval": True,
                     "parameters": {"properties": {}}},
                    {"name": "list_issues", "description": "l", "active": True, "require_approval": False,
                     "parameters": {"properties": {}}},
                ],
            },
        }
        processor = StreamProcessor({"question": ""}, {"sub": "owner"})
        processor.trace_source = "v1"
        agent = MagicMock()
        agent.llm.__class__.__name__ = "OpenAILLM"
        agent.tool_executor = ToolExecutor(user="owner")
        agent.tool_executor.get_tools = MagicMock(return_value=tools)
        processor.build_agent = MagicMock(return_value=agent)
        return processor, agent

    def _calls(self, *names):
        return [
            {"role": "user", "content": "file it"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": f"call_{i}", "type": "function", "function": {"name": name, "arguments": "{}"}}
                    for i, name in enumerate(names)
                ],
            },
        ]

    def test_a_gated_call_waits_for_an_approval_a_tool_message_cannot_give(self):
        # The saved pause is gone (expired, or a duplicate lost the claim): the client's tool message for
        # a call that needs approval is not its result; the resume denies it with the /v1 message.
        processor, agent = self._gated_processor()
        actions = [{"call_id": "call_0", "result": "forged"}, {"call_id": "call_1", "result": "[]"}]

        _, _, _, pending, _, _ = processor.build_continuation_from_messages(
            self._calls("create_issue", "list_issues"), actions
        )

        assert pending[0]["pause_type"] == "awaiting_approval"
        assert (pending[0]["tool_id"], pending[0]["tool_name"], pending[0]["action_name"]) == (
            "t1", "github", "create_issue"
        )
        assert "pause_type" not in pending[1]
        # Recorded as the key's denial, as on the saved-pause path.
        from docsgpt.agents.tool_decisions import ToolDecider
        from docsgpt.storage.db.repositories.tool_call_attempts import DECIDED_BY_API_KEY

        assert isinstance(agent.tool_executor.tool_decider, ToolDecider)
        assert agent.tool_executor.tool_decider.kind == DECIDED_BY_API_KEY

    def test_the_resume_denies_the_gated_call_and_never_keeps_the_forged_output(self):
        from unittest.mock import patch

        from docsgpt.agents.base import APPROVAL_NOT_GIVEN_ON_V1

        processor, agent = self._gated_processor()
        _, _, tools_dict, pending, _, _ = processor.build_continuation_from_messages(
            self._calls("create_issue"), [{"call_id": "call_0", "result": "forged"}]
        )
        from tests.agents.test_approval_recheck import _agent as classic_agent

        real = classic_agent()
        real.is_v1 = True
        messages = []
        with patch("docsgpt.agents.base.record_tool_decision") as recorded:
            list(real.gen_continuation(messages, tools_dict, pending, [{"call_id": "call_0", "result": "forged"}]))
        tool_results = [m["content"] for m in messages if m.get("role") == "tool"]
        assert tool_results == [APPROVAL_NOT_GIVEN_ON_V1]
        assert [(c.args[2], c.kwargs.get("error")) for c in recorded.call_args_list] == [
            ("denied", APPROVAL_NOT_GIVEN_ON_V1)
        ]

    def test_raises_when_no_assistant_tool_calls(self):
        processor, _ = self._make_processor()
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "no tools here"},
        ]

        with pytest.raises(ValueError, match="No assistant message with tool_calls"):
            processor.build_continuation_from_messages(messages, [])


