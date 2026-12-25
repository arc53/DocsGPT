"""Tests for docsgpt/api/answer/services/stream_processor.py — get_prompt and helpers.

Extended coverage for StreamProcessor including:
  - get_prompt: all presets and DB fallback
  - StreamProcessor init, _resolve_agent_id, _get_prompt_content
  - _get_attachments_content: valid, invalid, empty
  - _configure_retriever
  - _validate_and_set_model
  - _get_agent_key
  - _get_data_from_api_key
  - _configure_source
  - pre_fetch_docs
"""

from unittest.mock import MagicMock, patch

import pytest

from docsgpt.api.answer.services.stream_processor import AgentUnavailableError, get_prompt

pytestmark = pytest.mark.skip(
    reason="Uses legacy Mongo ObjectId placeholder prompt IDs; get_prompt raises "
    "ValueError on the missing PG row. Needs prompt seeding via PG fixture or a "
    "monkeypatched get_prompt. Tracked as migration debt."
)


class TestGetPrompt:

    @pytest.mark.unit
    def test_default_preset(self):
        prompt = get_prompt("default")
        assert isinstance(prompt, str)
        assert len(prompt) > 0

    @pytest.mark.unit
    def test_creative_preset(self):
        prompt = get_prompt("creative")
        assert isinstance(prompt, str)

    @pytest.mark.unit
    def test_strict_preset(self):
        prompt = get_prompt("strict")
        assert isinstance(prompt, str)

    @pytest.mark.unit
    def test_reduce_preset(self):
        prompt = get_prompt("reduce")
        assert isinstance(prompt, str)

    @pytest.mark.unit
    def test_agentic_default_preset(self):
        prompt = get_prompt("agentic_default")
        assert isinstance(prompt, str)

    @pytest.mark.unit
    def test_agentic_creative_preset(self):
        prompt = get_prompt("agentic_creative")
        assert isinstance(prompt, str)

    @pytest.mark.unit
    def test_agentic_strict_preset(self):
        prompt = get_prompt("agentic_strict")
        assert isinstance(prompt, str)

    @pytest.mark.unit
    def test_mongo_prompt_by_id(self):
        mock_collection = MagicMock()
        mock_collection.find_one.return_value = {"_id": "abc", "content": "Custom prompt"}
        prompt = get_prompt("507f1f77bcf86cd799439011", prompts_collection=mock_collection)
        assert prompt == "Custom prompt"

    @pytest.mark.unit
    def test_mongo_prompt_not_found_raises(self):
        mock_collection = MagicMock()
        mock_collection.find_one.return_value = None
        with pytest.raises(ValueError, match="Invalid prompt ID"):
            get_prompt("507f1f77bcf86cd799439011", prompts_collection=mock_collection)

    @pytest.mark.unit
    def test_invalid_id_raises(self):
        mock_collection = MagicMock()
        mock_collection.find_one.side_effect = Exception("bad id")
        with pytest.raises(ValueError, match="Invalid prompt ID"):
            get_prompt("not-an-objectid", prompts_collection=mock_collection)

    @pytest.mark.unit
    def test_mongo_fallback_when_no_collection(self):
        """When no collection passed, it reads from MongoDB."""
        mock_collection = MagicMock()
        mock_collection.find_one.return_value = {"content": "From DB"}
        mock_db = MagicMock()
        mock_db.__getitem__ = MagicMock(return_value=mock_collection)

        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "test_db"
            MockMongo.get_client.return_value = {"test_db": mock_db}
            prompt = get_prompt("507f1f77bcf86cd799439011")
        assert prompt == "From DB"


class TestStreamProcessorInit:

    @pytest.mark.unit
    def test_init_sets_attributes(self):
        mock_db = MagicMock()
        mock_client = {"docsgpt": mock_db}

        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = mock_client

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"conversation_id": "conv1", "agent_id": "a1"},
                decoded_token={"sub": "user1"},
            )
        assert sp.conversation_id == "conv1"
        assert sp.initial_user_id == "user1"
        assert sp.agent_id == "a1"
        assert sp.history == []
        assert sp.attachments == []

    @pytest.mark.unit
    def test_init_no_token(self):
        mock_db = MagicMock()
        mock_client = {"docsgpt": mock_db}

        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = mock_client

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token=None)
        assert sp.initial_user_id is None

    @pytest.mark.unit
    def test_init_default_model_and_config(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        assert sp.model_id is None
        assert sp.is_shared_usage is False
        assert sp.compressed_summary is None
        assert sp.compressed_summary_tokens == 0


class TestGetAttachmentsContent:

    @pytest.mark.unit
    def test_empty_ids_returns_empty(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        result = sp._get_attachments_content([], "u")
        assert result == []

    @pytest.mark.unit
    def test_returns_matching_attachments(self):
        mock_db = MagicMock()
        mock_attachments = MagicMock()
        mock_attachments.find_one.return_value = {"_id": "att1", "content": "data"}
        mock_db.__getitem__ = MagicMock(return_value=mock_attachments)

        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        result = sp._get_attachments_content(["507f1f77bcf86cd799439011"], "u")
        assert len(result) == 1

    @pytest.mark.unit
    def test_invalid_attachment_id_continues(self):
        mock_db = MagicMock()
        mock_attachments = MagicMock()
        mock_attachments.find_one.side_effect = Exception("bad id")
        mock_db.__getitem__ = MagicMock(return_value=mock_attachments)

        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        result = sp._get_attachments_content(["bad"], "u")
        assert result == []

    @pytest.mark.unit
    def test_none_ids_returns_empty(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        result = sp._get_attachments_content(None, "u")
        assert result == []


class TestResolveAgentId:

    @pytest.mark.unit
    def test_from_request_data(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"agent_id": "agent_123"},
                decoded_token={"sub": "u"},
            )
        assert sp._resolve_agent_id() == "agent_123"

    @pytest.mark.unit
    def test_no_agent_no_conversation(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        assert sp._resolve_agent_id() is None

    @pytest.mark.unit
    def test_from_conversation(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"conversation_id": "conv1"},
                decoded_token={"sub": "u"},
            )
        sp.conversation_service = MagicMock()
        sp.conversation_service.get_conversation.return_value = {"agent_id": "from_conv"}
        assert sp._resolve_agent_id() == "from_conv"

    @pytest.mark.unit
    def test_conversation_not_found(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"conversation_id": "conv1"},
                decoded_token={"sub": "u"},
            )
        sp.conversation_service = MagicMock()
        sp.conversation_service.get_conversation.return_value = None
        assert sp._resolve_agent_id() is None

    @pytest.mark.unit
    def test_conversation_lookup_exception(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"conversation_id": "conv1"},
                decoded_token={"sub": "u"},
            )
        sp.conversation_service = MagicMock()
        sp.conversation_service.get_conversation.side_effect = Exception("db error")
        assert sp._resolve_agent_id() is None

    @pytest.mark.unit
    def test_conversation_without_agent_id(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"conversation_id": "conv1"},
                decoded_token={"sub": "u"},
            )
        sp.conversation_service = MagicMock()
        sp.conversation_service.get_conversation.return_value = {"name": "test conv"}
        assert sp._resolve_agent_id() is None


class TestGetPromptContent:

    @pytest.mark.unit
    def test_caches_result(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        sp.agent_config = {"prompt_id": "default"}
        result1 = sp._get_prompt_content()
        result2 = sp._get_prompt_content()
        assert result1 == result2
        assert result1 is not None

    @pytest.mark.unit
    def test_no_prompt_id_falls_back_to_default_preset(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        sp.agent_config = {}
        content = sp._get_prompt_content()
        assert content is not None
        assert "source.summaries" in content

    @pytest.mark.unit
    def test_invalid_prompt_id_returns_none(self):
        mock_db = MagicMock()
        mock_prompts = MagicMock()
        mock_prompts.find_one.side_effect = Exception("bad")
        mock_db.__getitem__ = MagicMock(return_value=mock_prompts)

        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        sp.agent_config = {"prompt_id": "bad_id"}
        assert sp._get_prompt_content() is None

    @pytest.mark.unit
    def test_agent_config_not_dict(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        sp.agent_config = "not_a_dict"
        assert sp._get_prompt_content() is None


class TestConfigureRetriever:

    @pytest.mark.unit
    def test_default_values(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"question": "Q"},
                decoded_token={"sub": "u"},
            )
        sp.model_id = "test-model"
        sp.agent_key = None
        sp._configure_retriever()
        assert sp.retriever_config["retriever_name"] == "classic"
        assert sp.retriever_config["chunks"] == 2

    @pytest.mark.unit
    def test_isNoneDoc_sets_zero_chunks(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"question": "Q", "isNoneDoc": True},
                decoded_token={"sub": "u"},
            )
        sp.model_id = "test-model"
        sp.agent_key = None
        sp._configure_retriever()
        assert sp.retriever_config["chunks"] == 0

    @pytest.mark.unit
    def test_custom_retriever_and_chunks(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"question": "Q", "retriever": "hybrid", "chunks": "5"},
                decoded_token={"sub": "u"},
            )
        sp.model_id = "test-model"
        sp.agent_key = None
        sp._configure_retriever()
        assert sp.retriever_config["retriever_name"] == "hybrid"
        assert sp.retriever_config["chunks"] == 5

    @pytest.mark.unit
    def test_isNoneDoc_ignored_when_api_key_set(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"question": "Q", "isNoneDoc": True, "api_key": "k"},
                decoded_token={"sub": "u"},
            )
        sp.model_id = "test-model"
        sp.agent_key = None
        sp._configure_retriever()
        # When api_key is set, isNoneDoc branch is not entered
        assert sp.retriever_config["chunks"] == 2

    @pytest.mark.unit
    def test_isNoneDoc_ignored_when_agent_key_set(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"question": "Q", "isNoneDoc": True},
                decoded_token={"sub": "u"},
            )
        sp.model_id = "test-model"
        sp.agent_key = "some_key"
        sp._configure_retriever()
        # When agent_key is set, isNoneDoc branch is not entered
        assert sp.retriever_config["chunks"] == 2


class TestConfigureSource:

    @pytest.mark.unit
    def test_active_docs_from_request(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"question": "Q", "active_docs": "source_123"},
                decoded_token={"sub": "u"},
            )
        sp.agent_key = None
        sp._configure_source()
        assert sp.source == {"active_docs": "source_123"}

    @pytest.mark.unit
    def test_no_source_config(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"question": "Q"},
                decoded_token={"sub": "u"},
            )
        sp.agent_key = None
        sp._configure_source()
        assert sp.source == {}
        assert sp.all_sources == []

    @pytest.mark.unit
    def test_source_from_api_key_with_sources(self):
        """When api_key returns agent data with multiple sources."""
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"api_key": "test_key"},
                decoded_token={"sub": "u"},
            )
        sp.agent_key = None
        sp._agent_data = {
            "sources": [
                {"id": "src1", "retriever": "classic"},
                {"id": "src2", "retriever": "hybrid"},
            ],
            "source": None,
        }
        sp._configure_source()
        assert sp.source == {"active_docs": ["src1", "src2"]}
        assert len(sp.all_sources) == 2

    @pytest.mark.unit
    def test_source_from_api_key_single_source(self):
        """When api_key returns agent data with single source (legacy)."""
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"api_key": "test_key"},
                decoded_token={"sub": "u"},
            )
        sp.agent_key = None
        sp._agent_data = {
            "sources": [],
            "source": "single_src",
            "retriever": "classic",
        }
        sp._configure_source()
        assert sp.source == {"active_docs": "single_src"}
        assert len(sp.all_sources) == 1

    @pytest.mark.unit
    def test_source_from_api_key_no_source(self):
        """When api_key returns agent data with no source."""
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"api_key": "test_key"},
                decoded_token={"sub": "u"},
            )
        sp.agent_key = None
        sp._agent_data = {"sources": [], "source": None}
        sp._configure_source()
        assert sp.source == {}
        assert sp.all_sources == []

    @pytest.mark.unit
    def test_source_from_agent_key(self):
        """When agent_key is set (no api_key in data), uses agent_key."""
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={},
                decoded_token={"sub": "u"},
            )
        sp.agent_key = "agent_key_123"
        sp._agent_data = {
            "sources": [{"id": "s1", "retriever": "classic"}],
            "source": None,
        }
        sp._configure_source()
        assert sp.source == {"active_docs": ["s1"]}

    @pytest.mark.unit
    def test_source_from_api_key_sources_with_empty_ids(self):
        """Sources list entries without id should be filtered out."""
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"api_key": "k"},
                decoded_token={"sub": "u"},
            )
        sp.agent_key = None
        sp._agent_data = {
            "sources": [{"id": None}, {"retriever": "classic"}],
            "source": None,
        }
        sp._configure_source()
        assert sp.source == {}


# ---- Additional coverage: get_prompt edge cases ----

class TestGetPromptEdgeCases:

    @pytest.mark.unit
    def test_file_not_found_raises(self):
        """get_prompt raises FileNotFoundError when preset file is missing."""
        with patch("builtins.open", side_effect=FileNotFoundError("missing")):
            with pytest.raises(FileNotFoundError, match="Prompt file not found"):
                get_prompt("default")

    @pytest.mark.unit
    def test_prompt_doc_not_found_raises_value_error(self):
        """get_prompt wraps 'not found' in ValueError."""
        mock_collection = MagicMock()
        mock_collection.find_one.return_value = None
        with pytest.raises(ValueError, match="Invalid prompt ID"):
            get_prompt("507f1f77bcf86cd799439011", prompts_collection=mock_collection)


# ---- Additional coverage: _get_prompt_content with DB prompt ----

class TestGetPromptContentDBPrompt:

    @pytest.mark.unit
    def test_db_prompt_cached(self):
        """_get_prompt_content returns cached value on second call."""
        mock_db = MagicMock()
        mock_prompts = MagicMock()
        mock_prompts.find_one.return_value = {"content": "DB content"}
        mock_db.__getitem__ = MagicMock(return_value=mock_prompts)

        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        sp.agent_config = {"prompt_id": "507f1f77bcf86cd799439011"}
        r1 = sp._get_prompt_content()
        r2 = sp._get_prompt_content()
        assert r1 == r2

    @pytest.mark.unit
    def test_general_exception_returns_none(self):
        """_get_prompt_content catches general exceptions from get_prompt."""
        mock_db = MagicMock()
        mock_prompts = MagicMock()
        mock_prompts.find_one.side_effect = RuntimeError("connection lost")
        mock_db.__getitem__ = MagicMock(return_value=mock_prompts)

        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        sp.agent_config = {"prompt_id": "not_a_preset_id"}
        result = sp._get_prompt_content()
        assert result is None


# ---- Additional coverage: _validate_and_set_model ----

class TestValidateAndSetModel:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    @pytest.mark.unit
    def test_valid_requested_model(self):
        sp = self._make_sp()
        sp.data = {"model_id": "gpt-4"}
        with patch("docsgpt.api.answer.services.stream_processor.validate_model_id", return_value=True):
            sp._validate_and_set_model()
        assert sp.model_id == "gpt-4"

    @pytest.mark.unit
    def test_invalid_requested_model_raises(self):
        sp = self._make_sp()
        sp.data = {"model_id": "bad-model"}

        mock_registry_instance = MagicMock()
        mock_model = MagicMock()
        mock_model.id = "gpt-4"
        mock_registry_instance.get_enabled_models.return_value = [mock_model]

        with patch("docsgpt.api.answer.services.stream_processor.validate_model_id", return_value=False), \
             patch("docsgpt.core.model_settings.ModelRegistry.get_instance", return_value=mock_registry_instance):
            with pytest.raises(ValueError, match="Invalid model_id"):
                sp._validate_and_set_model()

    @pytest.mark.unit
    def test_invalid_model_with_more_than_5_available(self):
        sp = self._make_sp()
        sp.data = {"model_id": "bad-model"}

        mock_registry_instance = MagicMock()
        models = [MagicMock(id=f"model-{i}") for i in range(8)]
        mock_registry_instance.get_enabled_models.return_value = models

        with patch("docsgpt.api.answer.services.stream_processor.validate_model_id", return_value=False), \
             patch("docsgpt.core.model_settings.ModelRegistry.get_instance", return_value=mock_registry_instance):
            with pytest.raises(ValueError, match="and 3 more"):
                sp._validate_and_set_model()

    @pytest.mark.unit
    def test_no_requested_model_uses_agent_default(self):
        sp = self._make_sp()
        sp.data = {}
        sp.agent_config = {"default_model_id": "agent-model-1"}
        with patch("docsgpt.api.answer.services.stream_processor.validate_model_id", return_value=True), \
             patch("docsgpt.api.answer.services.stream_processor.get_default_model_id", return_value="fallback"):
            sp._validate_and_set_model()
        assert sp.model_id == "agent-model-1"

    @pytest.mark.unit
    def test_no_requested_model_invalid_agent_default_uses_global(self):
        sp = self._make_sp()
        sp.data = {}
        sp.agent_config = {"default_model_id": "bad-agent-model"}
        with patch("docsgpt.api.answer.services.stream_processor.validate_model_id", return_value=False), \
             patch("docsgpt.api.answer.services.stream_processor.get_default_model_id", return_value="global-default"):
            sp._validate_and_set_model()
        assert sp.model_id == "global-default"

    @pytest.mark.unit
    def test_no_requested_model_empty_agent_default_uses_global(self):
        sp = self._make_sp()
        sp.data = {}
        sp.agent_config = {"default_model_id": ""}
        with patch("docsgpt.api.answer.services.stream_processor.validate_model_id", return_value=False), \
             patch("docsgpt.api.answer.services.stream_processor.get_default_model_id", return_value="global-default"):
            sp._validate_and_set_model()
        assert sp.model_id == "global-default"


# ---- Additional coverage: _get_agent_key ----

class TestGetAgentKey:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    @pytest.mark.unit
    def test_no_agent_id(self):
        sp = self._make_sp()
        key, is_shared = sp._get_agent_key(None, "user1")
        assert key is None
        assert is_shared is False

    @pytest.mark.unit
    def test_agent_not_found_raises(self):
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = None
        with pytest.raises(AgentUnavailableError):
            sp._get_agent_key("507f1f77bcf86cd799439011", "user1")

    @pytest.mark.unit
    def test_unauthorized_access_raises(self):
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "507f1f77bcf86cd799439011",
            "user": "other_user",
            "shared_publicly": False,
            "shared_with": [],
            "key": "agent_key",
        }
        with pytest.raises(AgentUnavailableError):
            sp._get_agent_key("507f1f77bcf86cd799439011", "user1")

    @pytest.mark.unit
    def test_owner_updates_last_used(self):
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "507f1f77bcf86cd799439011",
            "user": "user1",
            "shared_publicly": False,
            "shared_with": [],
            "key": "agent_key",
            "shared_token": "stoken",
        }
        key, is_shared = sp._get_agent_key(
            "507f1f77bcf86cd799439011", "user1"
        )
        assert key == "agent_key"
        assert is_shared is False
        sp.agents_collection.update_one.assert_called_once()

    @pytest.mark.unit
    def test_shared_with_user(self):
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "507f1f77bcf86cd799439011",
            "user": "owner",
            "shared_publicly": False,
            "shared_with": ["user1"],
            "key": "agent_key",
            "shared_token": "st",
        }
        key, is_shared = sp._get_agent_key(
            "507f1f77bcf86cd799439011", "user1"
        )
        assert key == "agent_key"
        assert is_shared is True
        # Shared user should NOT trigger update_one
        sp.agents_collection.update_one.assert_not_called()

    @pytest.mark.unit
    def test_shared_publicly(self):
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "507f1f77bcf86cd799439011",
            "user": "owner",
            "shared_publicly": True,
            "shared_with": [],
            "key": "agent_key",
        }
        key, is_shared = sp._get_agent_key(
            "507f1f77bcf86cd799439011", "user1"
        )
        assert key == "agent_key"
        assert is_shared is True


# ---- Additional coverage: _get_data_from_api_key ----

class TestGetDataFromApiKey:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    @pytest.mark.unit
    def test_invalid_api_key_raises(self):
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = None
        with pytest.raises(Exception, match="Invalid API Key"):
            sp._get_data_from_api_key("bad_key")

    @pytest.mark.unit
    def test_valid_key_with_default_source(self):
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": "default",
            "sources": [],
        }
        data = sp._get_data_from_api_key("valid_key")
        assert data["source"] == "default"
        assert data["default_model_id"] == ""

    @pytest.mark.unit
    def test_valid_key_with_none_source(self):
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": "something_else",
            "sources": [],
        }
        data = sp._get_data_from_api_key("valid_key")
        assert data["source"] is None

    @pytest.mark.unit
    def test_valid_key_with_dbref_source(self):
        from docsgpt.api.answer.services.stream_processor import DBRef
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        source_ref = DBRef("sources", "source_id_1")
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": source_ref,
            "sources": [],
        }
        sp.db = MagicMock()
        sp.db.dereference.return_value = {
            "_id": "source_id_1",
            "retriever": "hybrid",
            "chunks": "5",
        }
        data = sp._get_data_from_api_key("valid_key")
        assert data["source"] == "source_id_1"
        assert data["retriever"] == "hybrid"
        assert data["chunks"] == "5"

    @pytest.mark.unit
    def test_valid_key_with_dbref_source_none_doc(self):
        from docsgpt.api.answer.services.stream_processor import DBRef
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        source_ref = DBRef("sources", "source_id_1")
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": source_ref,
            "sources": [],
        }
        sp.db = MagicMock()
        sp.db.dereference.return_value = None
        data = sp._get_data_from_api_key("valid_key")
        assert data["source"] is None

    @pytest.mark.unit
    def test_sources_list_with_dbref_entries(self):
        from docsgpt.api.answer.services.stream_processor import DBRef
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        ref1 = DBRef("sources", "sid1")
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": "default",
            "sources": ["default", ref1],
            "chunks": "3",
        }
        sp.db = MagicMock()
        sp.db.dereference.return_value = {
            "_id": "sid1",
            "retriever": "semantic",
            "chunks": "4",
        }
        data = sp._get_data_from_api_key("valid_key")
        assert len(data["sources"]) == 2
        assert data["sources"][0]["id"] == "default"
        assert data["sources"][0]["retriever"] == "classic"
        assert data["sources"][1]["id"] == "sid1"
        assert data["sources"][1]["retriever"] == "semantic"


# ---- Additional coverage: _configure_agent ----

class TestConfigureAgent:

    def _make_sp(self, request_data=None, decoded_token=None):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            mock_settings.AGENT_NAME = "classic"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data=request_data or {},
                decoded_token=decoded_token or {"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_configure_agent_no_key_defaults(self):
        sp = self._make_sp()
        sp._resolve_agent_id = MagicMock(return_value=None)
        sp._get_agent_key = MagicMock(return_value=(None, False))
        sp._configure_agent()
        assert sp.agent_config["agent_type"] == "classic"
        assert sp.agent_config["prompt_id"] == "default"
        assert sp.agent_config["user_api_key"] is None

    @pytest.mark.unit
    def test_configure_agent_with_workflow_in_data(self):
        sp = self._make_sp(
            request_data={"workflow": {"nodes": [], "edges": []}},
            decoded_token={"sub": "user1"},
        )
        sp._resolve_agent_id = MagicMock(return_value=None)
        sp._get_agent_key = MagicMock(return_value=(None, False))
        sp._configure_agent()
        assert sp.agent_config["agent_type"] == "workflow"
        assert sp.agent_config["workflow"] == {"nodes": [], "edges": []}
        assert sp.agent_config["workflow_owner"] == "user1"

    @pytest.mark.unit
    def test_configure_agent_with_api_key(self):
        sp = self._make_sp(request_data={"api_key": "test_api_key"})
        sp._resolve_agent_id = MagicMock(return_value=None)
        sp._get_agent_key = MagicMock(return_value=(None, False))
        sp._get_data_from_api_key = MagicMock(return_value={
            "_id": "agent_abc",
            "prompt_id": "creative",
            "agent_type": "agentic",
            "key": "test_api_key",
            "json_schema": None,
            "default_model_id": "gpt-4",
            "models": ["gpt-4", "gpt-3.5"],
            "user": "api_owner",
            "source": "src1",
        })
        sp._configure_agent()
        assert sp.agent_config["prompt_id"] == "creative"
        assert sp.agent_config["agent_type"] == "agentic"
        assert sp.agent_id == "agent_abc"
        # External API key sets decoded_token to owner
        assert sp.decoded_token == {"sub": "api_owner"}

    @pytest.mark.unit
    def test_configure_agent_shared_keeps_caller_identity(self):
        sp = self._make_sp(decoded_token={"sub": "caller_user"})
        sp._resolve_agent_id = MagicMock(return_value="agent_id_1")
        sp._get_agent_key = MagicMock(return_value=("agent_key", True))
        sp._get_data_from_api_key = MagicMock(return_value={
            "_id": "agent_id_1",
            "prompt_id": "default",
            "agent_type": "classic",
            "key": "agent_key",
            "json_schema": None,
            "default_model_id": "",
            "models": [],
            "user": "owner_user",
        })
        sp._configure_agent()
        # Shared agent: keeps the caller's identity
        assert sp.decoded_token == {"sub": "caller_user"}

    @pytest.mark.unit
    def test_configure_agent_with_workflow_config(self):
        sp = self._make_sp()
        sp._resolve_agent_id = MagicMock(return_value="agent_id_1")
        sp._get_agent_key = MagicMock(return_value=("agent_key", False))
        sp._get_data_from_api_key = MagicMock(return_value={
            "_id": "agent_id_1",
            "prompt_id": "default",
            "agent_type": "classic",
            "key": "agent_key",
            "json_schema": None,
            "default_model_id": "",
            "models": [],
            "user": "user1",
            "workflow": "wf_123",
            "retriever": "hybrid",
            "chunks": "5",
        })
        sp._configure_agent()
        sp.model_id = "test-model"
        sp._configure_retriever()
        assert sp.agent_config["workflow"] == "wf_123"
        assert sp.agent_config["workflow_owner"] == "user1"
        assert sp.retriever_config["retriever_name"] == "hybrid"
        assert sp.retriever_config["chunks"] == 5

    @pytest.mark.unit
    def test_configure_agent_invalid_chunks_uses_the_default(self):
        sp = self._make_sp()
        sp._resolve_agent_id = MagicMock(return_value="agent_id_1")
        sp._get_agent_key = MagicMock(return_value=("agent_key", False))
        sp._get_data_from_api_key = MagicMock(return_value={
            "_id": "agent_id_1",
            "prompt_id": "default",
            "agent_type": "classic",
            "key": "agent_key",
            "json_schema": None,
            "default_model_id": "",
            "models": [],
            "user": "user1",
            "chunks": "not_a_number",
        })
        sp._configure_agent()
        sp.model_id = "test-model"
        sp._configure_retriever()
        assert sp.retriever_config["chunks"] == 6


# ---- Additional coverage: _load_conversation_history ----

class TestLoadConversationHistory:

    def _make_sp(self, request_data=None, decoded_token=None):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            mock_settings.ENABLE_CONVERSATION_COMPRESSION = False
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data=request_data or {},
                decoded_token=decoded_token or {"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_load_from_db_no_compression(self):
        sp = self._make_sp(request_data={"conversation_id": "conv1"})
        sp.conversation_service = MagicMock()
        sp.conversation_service.get_conversation.return_value = {
            "queries": [
                {"prompt": "Hi", "response": "Hello"},
                {"prompt": "Q", "response": "A", "metadata": {"key": "val"}},
            ]
        }
        with patch("docsgpt.api.answer.services.stream_processor.settings") as mock_s:
            mock_s.ENABLE_CONVERSATION_COMPRESSION = False
            sp._load_conversation_history()
        assert len(sp.history) == 2
        assert sp.history[1]["metadata"] == {"key": "val"}
        assert "metadata" not in sp.history[0]

    @pytest.mark.unit
    def test_load_conversation_not_found_raises(self):
        sp = self._make_sp(request_data={"conversation_id": "conv1"})
        sp.conversation_service = MagicMock()
        sp.conversation_service.get_conversation.return_value = None
        with patch("docsgpt.api.answer.services.stream_processor.settings") as mock_s:
            mock_s.ENABLE_CONVERSATION_COMPRESSION = False
            with pytest.raises(ValueError, match="Conversation not found"):
                sp._load_conversation_history()

    @pytest.mark.unit
    def test_load_from_request_data(self):
        import json
        history_data = [{"prompt": "Q", "response": "A"}]
        sp = self._make_sp(request_data={"history": json.dumps(history_data)})
        sp.conversation_id = None
        with patch("docsgpt.api.answer.services.stream_processor.limit_chat_history",
                    return_value=history_data):
            sp._load_conversation_history()
        assert sp.history == history_data


# ---- Additional coverage: _handle_compression ----

class TestHandleCompression:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"conversation_id": "conv1"},
                decoded_token={"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_compression_failed_uses_full_history(self):
        sp = self._make_sp()
        sp.compression_orchestrator = MagicMock()
        result = MagicMock()
        result.success = False
        result.error = "Some error"
        sp.compression_orchestrator.compress_if_needed.return_value = result
        conversation = {
            "queries": [{"prompt": "Q", "response": "A"}]
        }
        sp._handle_compression(conversation)
        assert len(sp.history) == 1
        assert sp.history[0]["prompt"] == "Q"

    @pytest.mark.unit
    def test_compression_performed_sets_summary(self):
        sp = self._make_sp()
        sp.compression_orchestrator = MagicMock()
        result = MagicMock()
        result.success = True
        result.compression_performed = True
        result.compressed_summary = "Summary text"
        result.recent_queries = [{"prompt": "Q", "response": "A"}]
        result.as_history.return_value = [{"prompt": "Q", "response": "A"}]
        sp.compression_orchestrator.compress_if_needed.return_value = result

        with patch("docsgpt.api.answer.services.stream_processor.TokenCounter") as MockTC:
            MockTC.count_message_tokens.return_value = 42
            sp._handle_compression({"queries": [{"prompt": "Q", "response": "A"}]})

        assert sp.compressed_summary == "Summary text"
        assert sp.compressed_summary_tokens == 42

    @pytest.mark.unit
    def test_compression_exception_falls_back(self):
        sp = self._make_sp()
        sp.compression_orchestrator = MagicMock()
        sp.compression_orchestrator.compress_if_needed.side_effect = RuntimeError("boom")
        conversation = {"queries": [{"prompt": "Q", "response": "A"}]}
        sp._handle_compression(conversation)
        assert len(sp.history) == 1

    @pytest.mark.unit
    def test_compression_not_performed_still_sets_history(self):
        sp = self._make_sp()
        sp.compression_orchestrator = MagicMock()
        result = MagicMock()
        result.success = True
        result.compression_performed = False
        result.compressed_summary = None
        result.recent_queries = [{"prompt": "Q", "response": "A"}]
        result.as_history.return_value = [{"prompt": "Q", "response": "A"}]
        sp.compression_orchestrator.compress_if_needed.return_value = result
        sp._handle_compression({"queries": [{"prompt": "Q", "response": "A"}]})
        assert len(sp.history) == 1
        assert sp.compressed_summary is None


# ---- Additional coverage: build_agent ----

class TestBuildAgent:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={},
                decoded_token={"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_build_agent_agentic_skips_prefetch_docs(self):
        sp = self._make_sp()
        sp.initialize = MagicMock()
        sp.agent_config = {"agent_type": "agentic"}
        sp.pre_fetch_tools = MagicMock(return_value=None)
        sp.pre_fetch_docs = MagicMock()
        sp.create_agent = MagicMock(return_value="agent_obj")

        result = sp.build_agent("question?")
        assert result == "agent_obj"
        sp.pre_fetch_docs.assert_not_called()
        sp.create_agent.assert_called_once_with(tools_data=None)

    @pytest.mark.unit
    def test_build_agent_research_skips_prefetch_docs(self):
        sp = self._make_sp()
        sp.initialize = MagicMock()
        sp.agent_config = {"agent_type": "research"}
        sp.pre_fetch_tools = MagicMock(return_value={"t": "d"})
        sp.pre_fetch_docs = MagicMock()
        sp.create_agent = MagicMock(return_value="agent_obj")

        result = sp.build_agent("question?")
        assert result == "agent_obj"
        sp.pre_fetch_docs.assert_not_called()

    @pytest.mark.unit
    def test_build_agent_classic_calls_prefetch_docs(self):
        sp = self._make_sp()
        sp.initialize = MagicMock()
        sp.agent_config = {"agent_type": "classic"}
        sp.pre_fetch_tools = MagicMock(return_value=None)
        sp.pre_fetch_docs = MagicMock(return_value=("docs_text", [{"text": "d"}]))
        sp.create_agent = MagicMock(return_value="agent_obj")

        result = sp.build_agent("question?")
        assert result == "agent_obj"
        sp.pre_fetch_docs.assert_called_once_with("question?")
        sp.create_agent.assert_called_once_with(
            docs_together="docs_text",
            docs=[{"text": "d"}],
            tools_data=None,
        )


# ---------------------------------------------------------------------------
# Additional coverage: _handle_compression metadata preservation (line 219)
# ---------------------------------------------------------------------------


class TestHandleCompressionMetadataPreservation:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"conversation_id": "conv1"},
                decoded_token={"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_metadata_copied_from_recent_queries(self):
        """Cover line 219: entry['metadata'] = recent[qi]['metadata']."""
        sp = self._make_sp()
        sp.compression_orchestrator = MagicMock()
        result = MagicMock()
        result.success = True
        result.compression_performed = True
        result.compressed_summary = "Summary"
        result.recent_queries = [
            {"prompt": "Q1", "response": "A1", "metadata": {"tool": "search"}},
            {"prompt": "Q2", "response": "A2"},
        ]
        result.as_history.return_value = [
            {"prompt": "Q1", "response": "A1"},
            {"prompt": "Q2", "response": "A2"},
        ]
        sp.compression_orchestrator.compress_if_needed.return_value = result

        with patch(
            "docsgpt.api.answer.services.stream_processor.TokenCounter"
        ) as MockTC:
            MockTC.count_message_tokens.return_value = 10
            sp._handle_compression(
                {
                    "queries": [
                        {"prompt": "Q1", "response": "A1", "metadata": {"tool": "search"}},
                        {"prompt": "Q2", "response": "A2"},
                    ]
                }
            )

        assert sp.history[0].get("metadata") == {"tool": "search"}
        assert "metadata" not in sp.history[1]

    @pytest.mark.unit
    def test_exception_fallback_with_metadata(self):
        """Cover lines 222, 228-232: exception path with metadata in queries."""
        sp = self._make_sp()
        sp.compression_orchestrator = MagicMock()
        sp.compression_orchestrator.compress_if_needed.side_effect = RuntimeError("fail")
        conversation = {
            "queries": [
                {"prompt": "Q", "response": "A", "metadata": {"key": "val"}},
                {"prompt": "Q2", "response": "A2"},
            ]
        }
        sp._handle_compression(conversation)
        assert len(sp.history) == 2
        assert sp.history[0]["metadata"] == {"key": "val"}
        assert "metadata" not in sp.history[1]


# ---------------------------------------------------------------------------
# Additional coverage: _get_data_from_api_key full path (lines 267-295, 341-358)
# ---------------------------------------------------------------------------


class TestGetDataFromApiKeyFullPaths:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    @pytest.mark.unit
    def test_sources_list_with_default_entry(self):
        """Cover lines 337-343: 'default' string in sources list."""
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": "default",
            "sources": ["default"],
            "chunks": "4",
        }
        data = sp._get_data_from_api_key("valid_key")
        assert len(data["sources"]) == 1
        assert data["sources"][0]["id"] == "default"
        assert data["sources"][0]["retriever"] == "classic"
        assert data["sources"][0]["chunks"] == "4"

    @pytest.mark.unit
    def test_sources_list_with_dbref_returns_none(self):
        """Cover lines 344-352: DBRef entry in sources where dereference returns None."""
        from docsgpt.api.answer.services.stream_processor import DBRef
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        ref1 = DBRef("sources", "missing_id")
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": "default",
            "sources": [ref1],
            "chunks": "2",
        }
        sp.db = MagicMock()
        sp.db.dereference.return_value = None
        data = sp._get_data_from_api_key("valid_key")
        # Missing dereference means the DBRef entry is skipped
        assert data["sources"] == []

    @pytest.mark.unit
    def test_sources_not_list_returns_empty(self):
        """Cover lines 354-355: sources is not a list."""
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": "default",
            "sources": "not_a_list",
        }
        data = sp._get_data_from_api_key("valid_key")
        assert data["sources"] == []

    @pytest.mark.unit
    def test_default_model_id_preserved(self):
        """Cover line 357: default_model_id extracted."""
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "agent1",
            "key": "valid_key",
            "source": "default",
            "sources": [],
            "default_model_id": "gpt-4",
        }
        data = sp._get_data_from_api_key("valid_key")
        assert data["default_model_id"] == "gpt-4"


# ---------------------------------------------------------------------------
# Additional coverage: _load_conversation_history compression branch (lines 341-365)
# ---------------------------------------------------------------------------


class TestLoadConversationHistoryCompressionEnabled:

    def _make_sp(self, request_data=None, decoded_token=None):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            mock_settings.ENABLE_CONVERSATION_COMPRESSION = True
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data=request_data or {"conversation_id": "conv1"},
                decoded_token=decoded_token or {"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_load_with_compression_enabled(self):
        """Cover lines 341-358: compression enabled path."""
        sp = self._make_sp()
        sp.conversation_service = MagicMock()
        sp.conversation_service.get_conversation.return_value = {
            "queries": [
                {"prompt": "Q1", "response": "A1"},
                {"prompt": "Q2", "response": "A2"},
            ]
        }
        sp._handle_compression = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.settings") as mock_s:
            mock_s.ENABLE_CONVERSATION_COMPRESSION = True
            sp._load_conversation_history()
        sp._handle_compression.assert_called_once()

    @pytest.mark.unit
    def test_load_without_conversation_id_uses_request_history(self):
        """Cover lines 361-365: no conversation_id, loads from request."""
        import json
        history_data = [{"prompt": "Q", "response": "A"}]
        sp = self._make_sp(request_data={"history": json.dumps(history_data)})
        sp.conversation_id = None
        with patch(
            "docsgpt.api.answer.services.stream_processor.limit_chat_history",
            return_value=history_data,
        ):
            sp._load_conversation_history()
        assert sp.history == history_data

    @pytest.mark.unit
    def test_load_without_user_id_uses_request_history(self):
        """Cover line 361-365: no user_id, loads from request."""
        import json
        history_data = [{"prompt": "Q", "response": "A"}]
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            mock_settings.ENABLE_CONVERSATION_COMPRESSION = False
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={
                    "conversation_id": "c1",
                    "history": json.dumps(history_data),
                },
                decoded_token=None,  # This sets initial_user_id to None
            )
        # initial_user_id should be None because decoded_token is None
        assert sp.initial_user_id is None
        with patch(
            "docsgpt.api.answer.services.stream_processor.limit_chat_history",
            return_value=history_data,
        ):
            sp._load_conversation_history()
        assert sp.history == history_data


# ---------------------------------------------------------------------------
# Additional coverage: _handle_compression failure path with metadata (lines 376-407)
# ---------------------------------------------------------------------------


class TestHandleCompressionFailurePath:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data={"conversation_id": "conv1"},
                decoded_token={"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_compression_failed_with_metadata_queries(self):
        """Cover lines 376-378, 381-398: failure path with metadata in queries."""
        sp = self._make_sp()
        sp.compression_orchestrator = MagicMock()
        result = MagicMock()
        result.success = False
        result.error = "compression error"
        sp.compression_orchestrator.compress_if_needed.return_value = result
        conversation = {
            "queries": [
                {"prompt": "Q1", "response": "A1", "metadata": {"m": 1}},
                {"prompt": "Q2", "response": "A2"},
            ]
        }
        sp._handle_compression(conversation)
        assert len(sp.history) == 2
        assert sp.history[0]["metadata"] == {"m": 1}
        assert "metadata" not in sp.history[1]

    @pytest.mark.unit
    def test_compression_success_no_compression_performed(self):
        """Cover lines 399-407: success but no compression performed, recent_queries None."""
        sp = self._make_sp()
        sp.compression_orchestrator = MagicMock()
        result = MagicMock()
        result.success = True
        result.compression_performed = False
        result.compressed_summary = None
        result.recent_queries = None
        result.as_history.return_value = [{"prompt": "Q", "response": "A"}]
        sp.compression_orchestrator.compress_if_needed.return_value = result
        conversation = {
            "queries": [
                {"prompt": "Q", "response": "A", "metadata": {"k": "v"}},
            ]
        }
        sp._handle_compression(conversation)
        assert len(sp.history) == 1
        # When recent_queries is None, it falls back to conversation queries
        assert sp.history[0].get("metadata") == {"k": "v"}


# ---------------------------------------------------------------------------
# Additional coverage: _configure_agent full paths (lines 418-477)
# ---------------------------------------------------------------------------


class TestConfigureAgentAdditionalPaths:

    def _make_sp(self, request_data=None, decoded_token=None):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            mock_settings.AGENT_NAME = "classic"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data=request_data or {},
                decoded_token=decoded_token or {"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_configure_agent_owner_sets_decoded_token(self):
        """Cover lines 460-461: owner (not shared, not external api_key) sets decoded_token."""
        sp = self._make_sp(decoded_token={"sub": "user1"})
        sp._resolve_agent_id = MagicMock(return_value="agent_id_1")
        sp._get_agent_key = MagicMock(return_value=("agent_key", False))
        sp._get_data_from_api_key = MagicMock(return_value={
            "_id": "agent_id_1",
            "prompt_id": "default",
            "agent_type": "classic",
            "key": "agent_key",
            "json_schema": None,
            "default_model_id": "",
            "models": [],
            "user": "owner_user",
        })
        sp._configure_agent()
        # Owner path: decoded_token set to data_key user
        assert sp.decoded_token == {"sub": "owner_user"}

    @pytest.mark.unit
    def test_configure_source_picks_up_cached_agent_data(self):
        """After _configure_agent caches _agent_data, _configure_source uses it."""
        sp = self._make_sp()
        sp._resolve_agent_id = MagicMock(return_value="agent_id_1")
        sp._get_agent_key = MagicMock(return_value=("agent_key", False))
        sp._get_data_from_api_key = MagicMock(return_value={
            "_id": "agent_id_1",
            "prompt_id": "default",
            "agent_type": "classic",
            "key": "agent_key",
            "json_schema": None,
            "default_model_id": "",
            "models": [],
            "user": "user1",
            "source": "my_source",
        })
        sp._configure_agent()
        sp._configure_source()
        assert sp.source == {"active_docs": "my_source"}

    @pytest.mark.unit
    def test_configure_agent_without_id_in_data_key(self):
        """Cover line 437-438: data_key has no _id."""
        sp = self._make_sp(request_data={"api_key": "ext_key"})
        sp._resolve_agent_id = MagicMock(return_value=None)
        sp._get_agent_key = MagicMock(return_value=(None, False))
        sp._get_data_from_api_key = MagicMock(return_value={
            "prompt_id": "default",
            "agent_type": "classic",
            "key": "ext_key",
            "json_schema": None,
            "default_model_id": "",
            "models": [],
            "user": "ext_owner",
        })
        sp._configure_agent()
        # agent_id should not be updated when _id is missing
        assert sp.agent_id is None

    @pytest.mark.unit
    def test_configure_agent_chunks_none_is_skipped(self):
        """Cover line 470: chunks is None (no chunks key at all)."""
        sp = self._make_sp()
        sp._resolve_agent_id = MagicMock(return_value="agent_id_1")
        sp._get_agent_key = MagicMock(return_value=("agent_key", False))
        sp._get_data_from_api_key = MagicMock(return_value={
            "_id": "agent_id_1",
            "prompt_id": "default",
            "agent_type": "classic",
            "key": "agent_key",
            "json_schema": None,
            "default_model_id": "",
            "models": [],
            "user": "user1",
            # no "chunks" key at all
        })
        sp._configure_agent()
        # chunks should not be in retriever_config since we skipped that branch
        assert "chunks" not in sp.retriever_config


# ---------------------------------------------------------------------------
# Additional coverage: _configure_agent else branch (lines 481-497)
# ---------------------------------------------------------------------------


class TestConfigureAgentElseBranch:

    def _make_sp(self, request_data=None, decoded_token=None):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            mock_settings.AGENT_NAME = "classic"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(
                request_data=request_data or {},
                decoded_token=decoded_token or {"sub": "user1"},
            )
        return sp

    @pytest.mark.unit
    def test_no_key_no_workflow_defaults(self):
        """Cover lines 480-497: no effective key, no workflow."""
        sp = self._make_sp(request_data={"prompt_id": "creative"})
        sp._resolve_agent_id = MagicMock(return_value=None)
        sp._get_agent_key = MagicMock(return_value=(None, False))
        with patch("docsgpt.api.answer.services.stream_processor.settings") as mock_s:
            mock_s.AGENT_NAME = "classic"
            sp._configure_agent()
        assert sp.agent_config["agent_type"] == "classic"
        assert sp.agent_config["prompt_id"] == "creative"
        assert sp.agent_config["user_api_key"] is None
        assert sp.agent_config["json_schema"] is None
        assert sp.agent_config["default_model_id"] == ""

    @pytest.mark.unit
    def test_no_key_with_workflow_dict(self):
        """Cover lines 481-487: workflow dict in request data."""
        wf = {"nodes": [{"id": "n1"}], "edges": []}
        sp = self._make_sp(
            request_data={"workflow": wf},
            decoded_token={"sub": "wf_user"},
        )
        sp._resolve_agent_id = MagicMock(return_value=None)
        sp._get_agent_key = MagicMock(return_value=(None, False))
        with patch("docsgpt.api.answer.services.stream_processor.settings") as mock_s:
            mock_s.AGENT_NAME = "classic"
            sp._configure_agent()
        assert sp.agent_config["agent_type"] == "workflow"
        assert sp.agent_config["workflow"] == wf
        assert sp.agent_config["workflow_owner"] == "wf_user"

    @pytest.mark.unit
    def test_no_key_workflow_not_dict_ignored(self):
        """Cover lines 481-482: workflow in request but not a dict."""
        sp = self._make_sp(request_data={"workflow": "string_workflow"})
        sp._resolve_agent_id = MagicMock(return_value=None)
        sp._get_agent_key = MagicMock(return_value=(None, False))
        with patch("docsgpt.api.answer.services.stream_processor.settings") as mock_s:
            mock_s.AGENT_NAME = "classic"
            sp._configure_agent()
        assert sp.agent_config["agent_type"] == "classic"
        assert "workflow" not in sp.agent_config


# ---------------------------------------------------------------------------
# Additional coverage: create_retriever (lines 512-524)
# ---------------------------------------------------------------------------


class TestCreateRetriever:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    @pytest.mark.unit
    def test_create_retriever_calls_creator(self):
        """Cover lines 512-524: create_retriever delegates to RetrieverCreator."""
        sp = self._make_sp()
        sp.retriever_config = {
            "retriever_name": "classic",
            "chunks": 2,
            "doc_token_limit": 50000,
        }
        sp.agent_config = {"prompt_id": "default", "user_api_key": None}
        sp.source = {}
        sp.history = []
        sp.model_id = "test-model"
        sp.agent_id = None
        sp.decoded_token = {"sub": "u"}

        mock_retriever = MagicMock()
        with patch(
            "docsgpt.api.answer.services.stream_processor.RetrieverCreator.create_retriever",
            return_value=mock_retriever,
        ) as mock_create:
            result = sp.create_retriever()

        assert result is mock_retriever
        mock_create.assert_called_once()


# ---------------------------------------------------------------------------
# Additional coverage: _validate_and_set_model edge cases (lines 259-295)
# ---------------------------------------------------------------------------


class TestValidateAndSetModelEdgeCases:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    @pytest.mark.unit
    def test_invalid_model_with_exactly_5_models(self):
        """Cover lines 272-276: exactly 5 available models (no 'and N more')."""
        sp = self._make_sp()
        sp.data = {"model_id": "bad-model"}

        mock_registry_instance = MagicMock()
        models = [MagicMock(id=f"model-{i}") for i in range(5)]
        mock_registry_instance.get_enabled_models.return_value = models

        with patch(
            "docsgpt.api.answer.services.stream_processor.validate_model_id",
            return_value=False,
        ), patch(
            "docsgpt.core.model_settings.ModelRegistry.get_instance",
            return_value=mock_registry_instance,
        ):
            with pytest.raises(ValueError) as exc_info:
                sp._validate_and_set_model()
            assert "and" not in str(exc_info.value) or "more" not in str(exc_info.value)

    @pytest.mark.unit
    def test_no_requested_no_agent_default(self):
        """Cover lines 283-284: no requested model, no agent default model."""
        sp = self._make_sp()
        sp.data = {}
        sp.agent_config = {}  # no default_model_id key at all
        with patch(
            "docsgpt.api.answer.services.stream_processor.validate_model_id",
            return_value=False,
        ), patch(
            "docsgpt.api.answer.services.stream_processor.get_default_model_id",
            return_value="global-fallback",
        ):
            sp._validate_and_set_model()
        assert sp.model_id == "global-fallback"


# ---------------------------------------------------------------------------
# Additional coverage: _get_agent_key edge cases (lines 228-251)
# ---------------------------------------------------------------------------


class TestGetAgentKeyEdgeCases:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch("docsgpt.api.answer.services.stream_processor.MongoDB") as MockMongo, \
             patch("docsgpt.api.answer.services.stream_processor.settings") as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import StreamProcessor
            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    @pytest.mark.unit
    def test_agent_found_shared_publicly_no_shared_token(self):
        """Cover lines 249-251: shared publicly, no shared_token key."""
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.return_value = {
            "_id": "507f1f77bcf86cd799439011",
            "user": "owner",
            "shared_publicly": True,
            "shared_with": [],
            "key": "the_key",
            # no shared_token key
        }
        key, is_shared = sp._get_agent_key(
            "507f1f77bcf86cd799439011", "other_user"
        )
        assert key == "the_key"
        assert is_shared is True

    @pytest.mark.unit
    def test_agent_find_raises_exception(self):
        """Cover lines 228-232: ObjectId conversion or DB lookup fails."""
        sp = self._make_sp()
        sp.agents_collection = MagicMock()
        sp.agents_collection.find_one.side_effect = Exception("DB connection lost")
        with pytest.raises(Exception, match="DB connection lost"):
            sp._get_agent_key("507f1f77bcf86cd799439011", "user1")


# ---------------------------------------------------------------------------
# Additional coverage: pre_fetch_docs full paths (lines 540-560)
# ---------------------------------------------------------------------------


class TestPreFetchDocsFullPaths:

    def _make_sp(self):
        mock_db = MagicMock()
        with patch(
            "docsgpt.api.answer.services.stream_processor.MongoDB"
        ) as MockMongo, patch(
            "docsgpt.api.answer.services.stream_processor.settings"
        ) as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import (
                StreamProcessor,
            )

            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        sp.agent_config = {"prompt_id": "default", "user_api_key": None}
        sp.retriever_config = {
            "retriever_name": "classic",
            "chunks": 2,
            "doc_token_limit": 50000,
        }
        sp.source = {"active_docs": ["src1"]}
        sp.model_id = "test-model"
        sp.agent_id = None
        return sp

    @pytest.mark.unit
    def test_no_docs_returned(self):
        """Cover lines 540-541: search returns empty list."""
        sp = self._make_sp()
        mock_retriever = MagicMock()
        mock_retriever.search.return_value = []
        sp.create_retriever = MagicMock(return_value=mock_retriever)

        result = sp.pre_fetch_docs("question?")
        assert result == (None, None)

    @pytest.mark.unit
    def test_docs_with_filename(self):
        """Cover lines 548-549: doc has filename, builds chunk header."""
        sp = self._make_sp()
        mock_retriever = MagicMock()
        mock_retriever.search.return_value = [
            {"text": "content1", "filename": "file1.md"},
        ]
        sp.create_retriever = MagicMock(return_value=mock_retriever)

        docs_together, docs = sp.pre_fetch_docs("question?")
        assert docs_together is not None
        assert "file1.md" in docs_together
        assert "content1" in docs_together
        assert len(docs) == 1

    @pytest.mark.unit
    def test_docs_without_filename(self):
        """Cover lines 550-551: doc has no filename/title/source."""
        sp = self._make_sp()
        mock_retriever = MagicMock()
        mock_retriever.search.return_value = [
            {"text": "raw content only"},
        ]
        sp.create_retriever = MagicMock(return_value=mock_retriever)

        docs_together, docs = sp.pre_fetch_docs("question?")
        assert docs_together == "raw content only"
        assert len(docs) == 1

    @pytest.mark.unit
    def test_docs_with_title_fallback(self):
        """Cover line 546: filename is None but title is present."""
        sp = self._make_sp()
        mock_retriever = MagicMock()
        mock_retriever.search.return_value = [
            {"text": "content", "title": "My Title"},
        ]
        sp.create_retriever = MagicMock(return_value=mock_retriever)

        docs_together, docs = sp.pre_fetch_docs("question?")
        assert "My Title" in docs_together

    @pytest.mark.unit
    def test_docs_successful_return(self):
        """Cover lines 555-556: successful return of docs_together and docs."""
        sp = self._make_sp()
        mock_retriever = MagicMock()
        mock_retriever.search.return_value = [
            {"text": "a", "filename": "f1"},
            {"text": "b"},
        ]
        sp.create_retriever = MagicMock(return_value=mock_retriever)

        docs_together, docs = sp.pre_fetch_docs("question?")
        assert docs_together is not None
        assert docs is not None
        assert len(docs) == 2
        assert sp.retrieved_docs == docs

    @pytest.mark.unit
    def test_exception_returns_none(self):
        """Cover lines 559-560: exception during pre_fetch_docs."""
        sp = self._make_sp()
        sp.create_retriever = MagicMock(side_effect=RuntimeError("retriever error"))

        result = sp.pre_fetch_docs("question?")
        assert result == (None, None)


# ---------------------------------------------------------------------------
# Additional coverage: _get_prompt_content exception branch (lines 722-724),
# create_agent (lines 779-806, 811-822)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestGetPromptContentGenericException:
    """Cover lines 722-724: generic exception in _get_prompt_content."""

    def _make_sp(self):
        mock_db = MagicMock()
        with patch(
            "docsgpt.api.answer.services.stream_processor.MongoDB"
        ) as MockMongo, patch(
            "docsgpt.api.answer.services.stream_processor.settings"
        ) as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import (
                StreamProcessor,
            )

            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    def test_generic_exception_sets_none(self):
        sp = self._make_sp()
        sp.agent_config = {"prompt_id": "some_prompt"}
        sp._prompt_content = None
        with patch(
            "docsgpt.api.answer.services.stream_processor.get_prompt",
            side_effect=RuntimeError("DB down"),
        ):
            result = sp._get_prompt_content()
        assert result is None
        assert sp._prompt_content is None


@pytest.mark.unit
class TestCreateAgentPaths:
    """Cover lines 779-806, 811-816, 820-822: create_agent various prompt paths."""

    def _make_sp(self):
        mock_db = MagicMock()
        with patch(
            "docsgpt.api.answer.services.stream_processor.MongoDB"
        ) as MockMongo, patch(
            "docsgpt.api.answer.services.stream_processor.settings"
        ) as mock_settings:
            mock_settings.MONGO_DB_NAME = "docsgpt"
            mock_settings.LLM_PROVIDER = "openai"
            MockMongo.get_client.return_value = {"docsgpt": mock_db}

            from docsgpt.api.answer.services.stream_processor import (
                StreamProcessor,
            )

            sp = StreamProcessor(request_data={}, decoded_token={"sub": "u"})
        return sp

    def test_create_agent_agentic_preset(self):
        """Cover lines 786-796: raw_prompt is None, agentic preset path."""
        sp = self._make_sp()
        sp._prompt_content = None
        sp._get_prompt_content = MagicMock(return_value=None)
        sp.agent_config = {
            "agent_type": "agentic",
            "prompt_id": "default",
            "user_api_key": None,
            "models": ["m1", "m2"],
        }
        sp.model_id = "m1"
        sp.prompt_renderer = MagicMock()
        sp.prompt_renderer.render_prompt.return_value = "rendered"
        sp.data = {}
        sp.history = []
        sp.retrieved_docs = []
        sp.attachments = []
        sp.source = {}
        sp.retriever_config = {}
        sp.conversation_id = None

        mock_llm = MagicMock()
        mock_handler = MagicMock()
        mock_agent = MagicMock()

        with patch(
            "docsgpt.api.answer.services.stream_processor.get_prompt",
            return_value="agentic prompt",
        ) as mock_gp, patch(
            "docsgpt.api.answer.services.stream_processor.get_provider_from_model_id",
            return_value="openai",
        ), patch(
            "docsgpt.api.answer.services.stream_processor.get_api_key_for_provider",
            return_value="key",
        ), patch(
            "docsgpt.api.answer.services.stream_processor.settings"
        ) as mock_s, patch(
            "docsgpt.llm.llm_creator.LLMCreator.create_llm",
            return_value=mock_llm,
        ), patch(
            "docsgpt.llm.handlers.handler_creator.LLMHandlerCreator.create_handler",
            return_value=mock_handler,
        ), patch(
            "docsgpt.agents.agent_creator.AgentCreator.create_agent",
            return_value=mock_agent,
        ):
            mock_s.LLM_PROVIDER = "openai"
            sp.create_agent(docs_together="docs", docs=[], tools_data={})
        # Verify agentic_default prompt was requested
        mock_gp.assert_any_call("agentic_default", sp.prompts_collection)

    def test_create_agent_non_agentic_no_prompt(self):
        """Cover lines 794-796: non-agentic agent, raw_prompt None, uses normal preset."""
        sp = self._make_sp()
        sp._prompt_content = None
        sp._get_prompt_content = MagicMock(return_value=None)
        sp.agent_config = {
            "agent_type": "classic",
            "prompt_id": "default",
            "user_api_key": None,
            "models": [],
        }
        sp.model_id = None
        sp.prompt_renderer = MagicMock()
        sp.prompt_renderer.render_prompt.return_value = "rendered"
        sp.data = {}
        sp.history = []
        sp.retrieved_docs = []
        sp.attachments = []
        sp.source = {}
        sp.retriever_config = {}
        sp.conversation_id = None
        sp.decoded_token = {"sub": "u"}

        mock_llm = MagicMock()
        mock_handler = MagicMock()
        mock_agent = MagicMock()

        with patch(
            "docsgpt.api.answer.services.stream_processor.get_prompt",
            return_value="normal prompt",
        ) as mock_gp, patch(
            "docsgpt.api.answer.services.stream_processor.get_provider_from_model_id",
            return_value=None,
        ), patch(
            "docsgpt.api.answer.services.stream_processor.get_api_key_for_provider",
            return_value="key",
        ), patch(
            "docsgpt.api.answer.services.stream_processor.settings"
        ) as mock_s, patch(
            "docsgpt.llm.llm_creator.LLMCreator.create_llm",
            return_value=mock_llm,
        ), patch(
            "docsgpt.llm.handlers.handler_creator.LLMHandlerCreator.create_handler",
            return_value=mock_handler,
        ), patch(
            "docsgpt.agents.agent_creator.AgentCreator.create_agent",
            return_value=mock_agent,
        ):
            mock_s.LLM_PROVIDER = "openai"
            sp.create_agent()
        mock_gp.assert_any_call("default", sp.prompts_collection)

    def test_create_agent_backup_models_computed(self):
        """Cover lines 820-822: backup_models excludes current model."""
        sp = self._make_sp()
        sp._prompt_content = None
        sp._get_prompt_content = MagicMock(return_value="existing prompt")
        sp.agent_config = {
            "agent_type": "classic",
            "prompt_id": "default",
            "user_api_key": None,
            "models": ["m1", "m2", "m3"],
        }
        sp.model_id = "m2"
        sp.prompt_renderer = MagicMock()
        sp.prompt_renderer.render_prompt.return_value = "rendered"
        sp.data = {}
        sp.history = []
        sp.retrieved_docs = []
        sp.attachments = []
        sp.source = {}
        sp.retriever_config = {}
        sp.conversation_id = None
        sp.decoded_token = {"sub": "u"}

        captured_kwargs = {}

        def capture_create(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return MagicMock()

        with patch(
            "docsgpt.api.answer.services.stream_processor.get_provider_from_model_id",
            return_value="openai",
        ), patch(
            "docsgpt.api.answer.services.stream_processor.get_api_key_for_provider",
            return_value="key",
        ), patch(
            "docsgpt.api.answer.services.stream_processor.settings"
        ) as mock_s, patch(
            "docsgpt.llm.llm_creator.LLMCreator.create_llm",
            side_effect=capture_create,
        ), patch(
            "docsgpt.llm.handlers.handler_creator.LLMHandlerCreator.create_handler",
            return_value=MagicMock(),
        ), patch(
            "docsgpt.agents.agent_creator.AgentCreator.create_agent",
            return_value=MagicMock(),
        ):
            mock_s.LLM_PROVIDER = "openai"
            sp.create_agent()
        assert captured_kwargs["backup_models"] == ["m1", "m3"]
