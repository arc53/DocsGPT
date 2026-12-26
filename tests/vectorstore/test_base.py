from unittest.mock import Mock, patch

import pytest

from docsgpt.vectorstore.base import (
    BaseVectorStore,
    EmbeddingsSingleton,
    ParentClearError,
    RemoteEmbeddings,
    _key_fingerprint,
    get_embeddings,
)

HF_MPNET = "huggingface_sentence-transformers/all-mpnet-base-v2"
LOCAL_MPNET = "/app/models/all-mpnet-base-v2"


# --- RemoteEmbeddings ---


@pytest.mark.unit
class TestRemoteEmbeddings:
    def test_init_sets_url_and_headers(self):
        emb = RemoteEmbeddings(
            api_url="http://localhost:8080/", model_name="model-v1", api_key="sk-key"
        )
        assert emb.api_url == "http://localhost:8080"
        assert emb.model_name == "model-v1"
        assert emb.headers["Authorization"] == "Bearer sk-key"

    def test_init_no_api_key(self):
        emb = RemoteEmbeddings(api_url="http://host", model_name="m")
        assert "Authorization" not in emb.headers

    def test_a_common_openai_name_is_probed_not_assumed(self):
        """A remote server serving its own model as text-embedding-3-small gets its width probed."""
        emb = RemoteEmbeddings(api_url="http://host", model_name="text-embedding-3-small")
        assert emb.dimension is None

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_embed_sends_correct_payload(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            "data": [{"index": 0, "embedding": [0.1, 0.2]}]
        }
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "model-v1")
        result = emb._embed("test input")

        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args
        assert call_kwargs[1]["json"]["input"] == "test input"
        assert call_kwargs[1]["json"]["model"] == "model-v1"
        assert result == [[0.1, 0.2]]

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_embed_sorts_by_index(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            "data": [
                {"index": 1, "embedding": [0.3, 0.4]},
                {"index": 0, "embedding": [0.1, 0.2]},
            ]
        }
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        result = emb._embed(["a", "b"])
        assert result == [[0.1, 0.2], [0.3, 0.4]]

    @pytest.mark.parametrize("status", [401, 403])
    @patch("docsgpt.vectorstore.base.requests.post")
    def test_auth_error_logs_the_key_fingerprint_not_the_key(self, mock_post, status, caplog):
        """An auth failure is a configuration error, reported once, naming no secret."""
        import requests

        response = requests.Response()
        response.status_code = status
        response.url = "http://host/v1/embeddings"
        mock_post.return_value = response

        emb = RemoteEmbeddings("http://host", "m", api_key="sk-secret-value")
        with caplog.at_level("ERROR"), pytest.raises(requests.HTTPError):
            emb._embed("test")

        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1
        message = errors[0].getMessage()
        assert str(status) in message
        assert _key_fingerprint("sk-secret-value") in message
        assert "sk-secret-value" not in message
        assert errors[0].event == "embeddings_auth_failed"

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_server_error_is_not_reported_as_an_auth_error(self, mock_post, caplog):
        import requests

        response = requests.Response()
        response.status_code = 503
        response.url = "http://host/v1/embeddings"
        mock_post.return_value = response

        emb = RemoteEmbeddings("http://host", "m", api_key="sk-key")
        with caplog.at_level("ERROR"), pytest.raises(requests.HTTPError):
            emb._embed("test")

        assert not [r for r in caplog.records if r.levelname == "ERROR"]

    def test_key_fingerprint_is_stable_and_not_the_key(self):
        assert _key_fingerprint(None) == "nokey"
        assert _key_fingerprint("") == "nokey"
        assert _key_fingerprint("abc") == _key_fingerprint("abc")
        assert _key_fingerprint("abc") != _key_fingerprint("abd")
        assert "abc" not in _key_fingerprint("abc")

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_embed_raises_on_error_response(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = {"error": "rate limit exceeded"}
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        with pytest.raises(ValueError, match="rate limit exceeded"):
            emb._embed("test")

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_embed_raises_on_unexpected_format(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = {"unexpected": True}
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        with pytest.raises(ValueError, match="Unexpected response format"):
            emb._embed("test")

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_embed_raises_on_non_dict_response(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = [1, 2, 3]
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        with pytest.raises(ValueError, match="Unexpected response format"):
            emb._embed("test")

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_embed_query(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]
        }
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        emb.dimension = None  # Reset so it gets set from response
        result = emb.embed_query("hello")
        assert result == [0.1, 0.2, 0.3]
        assert emb.dimension == 3

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_embed_query_raises_on_bad_structure(self, mock_post):
        mock_resp = Mock()
        # Return multiple embeddings for a single query
        mock_resp.json.return_value = {
            "data": [
                {"index": 0, "embedding": [0.1]},
                {"index": 1, "embedding": [0.2]},
            ]
        }
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        with pytest.raises(ValueError, match="Unexpected result structure"):
            emb.embed_query("hello")

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_embed_documents(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            "data": [
                {"index": 0, "embedding": [0.1, 0.2]},
                {"index": 1, "embedding": [0.3, 0.4]},
            ]
        }
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        emb.dimension = None  # Reset so it gets set from response
        result = emb.embed_documents(["doc1", "doc2"])
        assert result == [[0.1, 0.2], [0.3, 0.4]]
        assert emb.dimension == 2

    def test_embed_documents_empty(self):
        emb = RemoteEmbeddings("http://host", "m")
        assert emb.embed_documents([]) == []

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_call_with_string(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            "data": [{"index": 0, "embedding": [0.5]}]
        }
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        result = emb("hello")
        assert result == [0.5]

    @patch("docsgpt.vectorstore.base.requests.post")
    def test_call_with_list(self, mock_post):
        mock_resp = Mock()
        mock_resp.json.return_value = {
            "data": [{"index": 0, "embedding": [0.5]}]
        }
        mock_resp.raise_for_status = Mock()
        mock_post.return_value = mock_resp

        emb = RemoteEmbeddings("http://host", "m")
        result = emb(["hello"])
        assert result == [[0.5]]

    def test_call_with_invalid_type(self):
        emb = RemoteEmbeddings("http://host", "m")
        with pytest.raises(ValueError, match="Input must be a string or a list"):
            emb(123)


# --- EmbeddingsSingleton ---


@pytest.mark.unit
class TestEmbeddingsSingleton:
    def setup_method(self):
        EmbeddingsSingleton._instances = {}

    @patch("docsgpt.vectorstore.base.OpenAIEmbeddings")
    def test_get_instance_openai(self, mock_openai_cls):
        mock_instance = Mock()
        mock_openai_cls.return_value = mock_instance

        result = EmbeddingsSingleton.get_instance("openai_text-embedding-ada-002")
        assert result is mock_instance

    @patch("docsgpt.vectorstore.base.OpenAIEmbeddings")
    def test_singleton_returns_same_instance(self, mock_openai_cls):
        mock_instance = Mock()
        mock_openai_cls.return_value = mock_instance

        r1 = EmbeddingsSingleton.get_instance("openai_text-embedding-ada-002")
        r2 = EmbeddingsSingleton.get_instance("openai_text-embedding-ada-002")
        assert r1 is r2
        mock_openai_cls.assert_called_once()

    @pytest.mark.parametrize(
        "name, api_model",
        [
            ("openai_text-embedding-ada-002", "text-embedding-ada-002"),
            ("openai_text-embedding-3-small", "text-embedding-3-small"),
        ],
    )
    @patch("docsgpt.vectorstore.base.OpenAIEmbeddings")
    def test_openai_runner_asks_for_the_configured_model(self, mock_openai_cls, name, api_model):
        EmbeddingsSingleton.get_instance(name, openai_api_key="sk-key")

        mock_openai_cls.assert_called_once_with(openai_api_key="sk-key", model=api_model)

    @patch("docsgpt.vectorstore.base.OpenAIEmbeddings")
    def test_azure_deployment_name_wins_over_the_model_name(self, mock_openai_cls):
        """On Azure the deployment is the model: a 3-small deployment named
        under the ada entry keeps working."""
        EmbeddingsSingleton.get_instance("openai_text-embedding-ada-002", model="my-3-small-deployment")

        mock_openai_cls.assert_called_once_with(model="my-3-small-deployment")

    @patch("docsgpt.vectorstore.base._get_embeddings_wrapper")
    def test_get_instance_huggingface(self, mock_get_wrapper):
        mock_wrapper_cls = Mock()
        mock_instance = Mock()
        mock_wrapper_cls.return_value = mock_instance
        mock_get_wrapper.return_value = mock_wrapper_cls

        result = EmbeddingsSingleton.get_instance(
            "huggingface_sentence-transformers/all-mpnet-base-v2"
        )
        assert result is mock_instance

    @patch("docsgpt.vectorstore.base._get_embeddings_wrapper")
    def test_get_instance_unknown_falls_back_to_wrapper(self, mock_get_wrapper):
        mock_wrapper_cls = Mock()
        mock_instance = Mock()
        mock_wrapper_cls.return_value = mock_instance
        mock_get_wrapper.return_value = mock_wrapper_cls

        result = EmbeddingsSingleton.get_instance("custom_model_name")
        mock_wrapper_cls.assert_called_once_with("custom_model_name")
        assert result is mock_instance

    @patch("docsgpt.vectorstore.base.settings")
    def test_get_instance_uses_remote_when_base_url_set(self, mock_settings):
        """Direct callers (GraphRAG, semantic chunking) must route to the
        remote embeddings API instead of loading a local model."""
        mock_settings.EMBEDDINGS_BASE_URL = "http://remote:8080"
        mock_settings.EMBEDDINGS_KEY = "sk-remote"

        result = EmbeddingsSingleton.get_instance("embeddinggemma", "sk-remote")

        assert isinstance(result, RemoteEmbeddings)
        assert result.api_url == "http://remote:8080"
        assert result.model_name == "embeddinggemma"
        assert result.headers["Authorization"] == "Bearer sk-remote"

    @pytest.mark.parametrize(
        "args, kwargs",
        [(("sk-explicit",), {}), ((), {"openai_api_key": "sk-explicit"})],
    )
    @patch("docsgpt.vectorstore.base.settings")
    def test_get_instance_remote_forwards_an_explicit_key(self, mock_settings, args, kwargs):
        """A direct caller's key wins over EMBEDDINGS_KEY, as it does via ``get_embeddings``."""
        mock_settings.EMBEDDINGS_BASE_URL = "http://remote:8080"
        mock_settings.EMBEDDINGS_KEY = "sk-from-settings"

        result = EmbeddingsSingleton.get_instance("embeddinggemma", *args, **kwargs)

        assert result.headers["Authorization"] == "Bearer sk-explicit"

    @patch("docsgpt.vectorstore.base.settings")
    def test_get_instance_remote_falls_back_to_settings_key(self, mock_settings):
        """When no key is passed, the remote dispatch uses EMBEDDINGS_KEY."""
        mock_settings.EMBEDDINGS_BASE_URL = "http://remote:8080"
        mock_settings.EMBEDDINGS_KEY = "sk-from-settings"

        result = EmbeddingsSingleton.get_instance("embeddinggemma")

        assert isinstance(result, RemoteEmbeddings)
        assert result.headers["Authorization"] == "Bearer sk-from-settings"


    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base._get_embeddings_wrapper")
    def test_get_instance_hf_ignores_positional_key(
        self, mock_get_wrapper, mock_settings
    ):
        """A stray key must not reach the wrapper for a registered model.

        Registered models take their whole configuration from the registry, so
        a caller that passes ``settings.EMBEDDINGS_KEY`` positionally (as the
        vector stores do) must have it dropped rather than forwarded.
        """
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_wrapper_cls = Mock()
        mock_instance = Mock()
        mock_wrapper_cls.return_value = mock_instance
        mock_get_wrapper.return_value = mock_wrapper_cls

        result = EmbeddingsSingleton.get_instance(HF_MPNET, None)

        assert result is mock_instance
        # The configured name is passed through; the registry maps it to a repo.
        mock_wrapper_cls.assert_called_once_with(HF_MPNET)

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base._get_embeddings_wrapper")
    def test_get_instance_hf_ignores_keyword_args(
        self, mock_get_wrapper, mock_settings
    ):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_wrapper_cls = Mock()
        mock_get_wrapper.return_value = mock_wrapper_cls

        EmbeddingsSingleton.get_instance(HF_MPNET, openai_api_key="sk-nope")

        mock_wrapper_cls.assert_called_once_with(HF_MPNET)


@pytest.mark.unit
class TestEmbeddingsCacheIsKeyedByApiKey:
    """A cached client must never serve a caller that holds a different key.

    The cache used to be keyed without the key, so the first caller's key won
    for the life of the process: a store built with the legacy ``"embeddings"``
    placeholder (a source delete) left every later retrieval sending
    ``Bearer embeddings`` and getting 401s.
    """

    def setup_method(self):
        EmbeddingsSingleton._instances = {}

    def teardown_method(self):
        EmbeddingsSingleton._instances = {}

    @patch("docsgpt.vectorstore.base.settings")
    def test_remote_client_not_shared_across_keys(self, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = "http://remote:8080"
        mock_settings.EMBEDDINGS_KEY = "real"

        poisoned = get_embeddings("m", "embeddings")
        real = get_embeddings("m", "real")

        assert real is not poisoned
        assert real.headers["Authorization"] == "Bearer real"
        assert poisoned.headers["Authorization"] == "Bearer embeddings"

    @patch("docsgpt.vectorstore.base.settings")
    def test_remote_client_shared_for_same_key(self, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = "http://remote:8080"
        mock_settings.EMBEDDINGS_KEY = "real"

        first = get_embeddings("m", "real")
        second = get_embeddings("m", "real")
        from_settings = get_embeddings("m")

        assert first is second
        assert from_settings is first

    @patch("docsgpt.vectorstore.base.settings")
    def test_remote_cache_key_does_not_contain_the_key(self, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = "http://remote:8080"
        mock_settings.EMBEDDINGS_KEY = "sk-secret-value"

        get_embeddings("m")

        assert not any("sk-secret-value" in key for key in EmbeddingsSingleton._instances)

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.OpenAIEmbeddings")
    def test_openai_client_not_shared_across_keys(self, mock_openai_cls, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.OPENAI_API_BASE = None
        mock_settings.OPENAI_API_VERSION = None
        mock_settings.AZURE_DEPLOYMENT_NAME = None
        mock_settings.EMBEDDINGS_DELEGATE_TO_WORKER = False
        mock_settings.EMBEDDINGS_KEY = "sk-real"
        mock_openai_cls.side_effect = lambda **kwargs: Mock(**kwargs)

        poisoned = get_embeddings("openai_text-embedding-ada-002", "embeddings")
        real = get_embeddings("openai_text-embedding-ada-002", "sk-real")
        again = get_embeddings("openai_text-embedding-ada-002")

        assert real is not poisoned
        assert real.openai_api_key == "sk-real"
        assert again is real
        assert mock_openai_cls.call_count == 2

    @patch("docsgpt.vectorstore.base.settings")
    def test_delegated_client_not_shared_across_keys(self, mock_settings):
        """The worker-local fallback of a delegated client embeds with its key."""
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.EMBEDDINGS_DELEGATE_TO_WORKER = True
        mock_settings.EMBEDDINGS_KEY = "sk-real"

        poisoned = get_embeddings("m", "embeddings")
        real = get_embeddings("m", "sk-real")

        assert real is not poisoned
        assert real.embeddings_key == "sk-real"
        assert get_embeddings("m", "sk-real") is real

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base._get_embeddings_wrapper")
    def test_local_model_cache_key_stays_the_model_name(self, mock_get_wrapper, mock_settings):
        """The boot hook evicts the local model by its bare name."""
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.EMBEDDINGS_KEY = "sk-ignored"
        mock_get_wrapper.return_value = Mock()

        get_embeddings(HF_MPNET, "sk-ignored")

        assert set(EmbeddingsSingleton._instances) == {HF_MPNET}


# --- BaseVectorStore ---


class ConcreteVectorStore(BaseVectorStore):
    """Concrete implementation for testing base class methods."""

    def search(self, *args, **kwargs):
        return []

    def add_texts(self, texts, metadatas=None, *args, **kwargs):
        return []


@pytest.mark.unit
class TestBaseVectorStore:
    def setup_method(self):
        EmbeddingsSingleton._instances = {}

    def test_default_methods_are_noop(self):
        store = ConcreteVectorStore()
        assert store.delete_index() is None
        assert store.save_local() is None
        assert store.get_chunks() is None
        assert store.add_chunk("text") is None
        assert store.delete_chunk("id") is None

    @patch("docsgpt.vectorstore.base.settings")
    def test_is_azure_configured_true(self, mock_settings):
        mock_settings.OPENAI_API_BASE = "https://azure.openai.com"
        mock_settings.OPENAI_API_VERSION = "2023-05-15"
        mock_settings.AZURE_DEPLOYMENT_NAME = "my-deploy"

        store = ConcreteVectorStore()
        assert store.is_azure_configured()

    @patch("docsgpt.vectorstore.base.settings")
    def test_is_azure_configured_false(self, mock_settings):
        mock_settings.OPENAI_API_BASE = None
        mock_settings.OPENAI_API_VERSION = None
        mock_settings.AZURE_DEPLOYMENT_NAME = None

        store = ConcreteVectorStore()
        assert not store.is_azure_configured()

    @patch("docsgpt.vectorstore.base.settings")
    def test_get_embeddings_remote(self, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = "http://remote:8080"

        store = ConcreteVectorStore()
        result = store._get_embeddings("model-name", "api-key")

        assert isinstance(result, RemoteEmbeddings)
        assert result.api_url == "http://remote:8080"

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_get_embeddings_openai(self, mock_get_instance, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.OPENAI_API_BASE = None
        mock_settings.OPENAI_API_VERSION = None
        mock_settings.AZURE_DEPLOYMENT_NAME = None

        mock_emb = Mock()
        mock_get_instance.return_value = mock_emb

        store = ConcreteVectorStore()
        result = store._get_embeddings("openai_text-embedding-ada-002", "sk-key")
        assert result is mock_emb

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_get_embeddings_openai_azure(self, mock_get_instance, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.OPENAI_API_BASE = "https://azure.openai.com"
        mock_settings.OPENAI_API_VERSION = "2023-05-15"
        mock_settings.AZURE_DEPLOYMENT_NAME = "deploy"
        mock_settings.AZURE_EMBEDDINGS_DEPLOYMENT_NAME = "embed-deploy"

        mock_emb = Mock()
        mock_get_instance.return_value = mock_emb

        store = ConcreteVectorStore()
        result = store._get_embeddings("openai_text-embedding-ada-002", "sk-key")
        assert result is mock_emb

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    @patch("os.path.exists", return_value=False)
    def test_get_embeddings_huggingface_no_local_model(
        self, mock_exists, mock_get_instance, mock_settings
    ):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_emb = Mock()
        mock_get_instance.return_value = mock_emb

        store = ConcreteVectorStore()
        result = store._get_embeddings(
            "huggingface_sentence-transformers/all-mpnet-base-v2"
        )
        assert result is mock_emb

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_get_embeddings_registered_model_passes_configured_name(
        self, mock_get_instance, mock_settings
    ):
        """No bundled-path branch any more: the name goes straight through.

        FastEmbed resolves artifacts through its own cache (warmed in the
        image), so the old ``/app/models/...`` probe has no job to do.
        """
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_emb = Mock()
        mock_get_instance.return_value = mock_emb

        store = ConcreteVectorStore()
        result = store._get_embeddings(
            "huggingface_sentence-transformers/all-mpnet-base-v2"
        )
        assert result is mock_emb
        mock_get_instance.assert_called_with(
            "huggingface_sentence-transformers/all-mpnet-base-v2"
        )

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_get_embeddings_generic(self, mock_get_instance, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_emb = Mock()
        mock_get_instance.return_value = mock_emb

        store = ConcreteVectorStore()
        result = store._get_embeddings("some_custom_embedding")
        assert result is mock_emb
        mock_get_instance.assert_called_with("some_custom_embedding")


@pytest.mark.unit
class TestSearchWithScoresDefault:
    def test_pairs_hits_with_none(self):
        """A store that reports no score still satisfies the contract, so the
        retriever never has to special-case it."""
        from docsgpt.vectorstore.base import BaseVectorStore

        class _Store(BaseVectorStore):
            def search(self, question, k=2, *args, **kwargs):
                return ["a", "b"]

            def add_texts(self, texts, metadatas=None, *args, **kwargs):
                return []

        store = _Store()
        assert store.score_kind is None
        assert store.search_with_scores("q", k=2) == [("a", None), ("b", None)]

    def test_handles_store_returning_none(self):
        from docsgpt.vectorstore.base import BaseVectorStore

        class _Store(BaseVectorStore):
            def search(self, question, k=2, *args, **kwargs):
                return None

            def add_texts(self, texts, metadatas=None, *args, **kwargs):
                return []

        assert _Store().search_with_scores("q") == []


# --- get_embeddings (the single resolver) ---


@pytest.mark.unit
class TestGetEmbeddingsResolver:
    """``get_embeddings`` is the one entry point every caller must use.

    Calling ``EmbeddingsSingleton.get_instance`` directly reproduces neither the
    bundled local-model path nor the OpenAI/Azure key handling.
    """

    def setup_method(self):
        EmbeddingsSingleton._instances = {}

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base._get_embeddings_wrapper")
    @patch("os.path.exists", return_value=False)
    def test_defaults_from_settings_do_not_raise(
        self, _mock_exists, mock_get_wrapper, mock_settings
    ):
        """The default config (HF mpnet name, no key) must resolve, not crash."""
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.EMBEDDINGS_NAME = HF_MPNET
        mock_settings.EMBEDDINGS_KEY = None
        mock_wrapper_cls = Mock()
        mock_instance = Mock()
        mock_wrapper_cls.return_value = mock_instance
        mock_get_wrapper.return_value = mock_wrapper_cls

        result = get_embeddings()

        assert result is mock_instance
        assert set(EmbeddingsSingleton._instances) == {HF_MPNET}

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base._get_embeddings_wrapper")
    @patch("os.path.exists", return_value=False)
    def test_shares_cache_entry_with_vectorstore_helper(
        self, _mock_exists, mock_get_wrapper, mock_settings
    ):
        """Same object, same cache key as the vector stores get — one model."""
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.EMBEDDINGS_NAME = HF_MPNET
        mock_settings.EMBEDDINGS_KEY = None
        mock_wrapper_cls = Mock()
        mock_wrapper_cls.return_value = Mock()
        mock_get_wrapper.return_value = mock_wrapper_cls

        store_result = ConcreteVectorStore()._get_embeddings(HF_MPNET, None)
        resolver_result = get_embeddings()

        assert resolver_result is store_result
        assert set(EmbeddingsSingleton._instances) == {HF_MPNET}
        mock_wrapper_cls.assert_called_once()

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base._get_embeddings_wrapper")
    def test_repeated_resolution_loads_one_model(
        self, mock_get_wrapper, mock_settings
    ):
        """A second call must not load a second copy of the model.

        The instance is keyed by the configured name. It used to be keyed by a
        bundled filesystem path when one happened to exist, which meant the
        same model could be cached twice under two keys.
        """
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.EMBEDDINGS_NAME = HF_MPNET
        mock_settings.EMBEDDINGS_KEY = None
        mock_wrapper_cls = Mock()
        mock_wrapper_cls.return_value = Mock()
        mock_get_wrapper.return_value = mock_wrapper_cls

        first = get_embeddings()
        second = get_embeddings()

        assert first is second
        assert set(EmbeddingsSingleton._instances) == {HF_MPNET}
        mock_wrapper_cls.assert_called_once_with(HF_MPNET)

    @patch("docsgpt.vectorstore.base.settings")
    def test_remote_when_base_url_configured(self, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = "http://remote:8080"
        mock_settings.EMBEDDINGS_NAME = HF_MPNET
        mock_settings.EMBEDDINGS_KEY = "sk-remote"

        result = get_embeddings()

        assert isinstance(result, RemoteEmbeddings)
        assert result.api_url == "http://remote:8080"
        assert result.model_name == HF_MPNET
        assert result.headers["Authorization"] == "Bearer sk-remote"

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_openai_passes_key(self, mock_get_instance, mock_settings):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.OPENAI_API_BASE = None
        mock_settings.OPENAI_API_VERSION = None
        mock_settings.AZURE_DEPLOYMENT_NAME = None
        mock_settings.EMBEDDINGS_NAME = "openai_text-embedding-ada-002"
        mock_settings.EMBEDDINGS_KEY = "sk-from-settings"

        get_embeddings()

        mock_get_instance.assert_called_once_with(
            "openai_text-embedding-ada-002", openai_api_key="sk-from-settings"
        )

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_openai_azure_uses_deployment_name(
        self, mock_get_instance, mock_settings
    ):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.OPENAI_API_BASE = "https://azure.openai.com"
        mock_settings.OPENAI_API_VERSION = "2023-05-15"
        mock_settings.AZURE_DEPLOYMENT_NAME = "deploy"
        mock_settings.AZURE_EMBEDDINGS_DEPLOYMENT_NAME = "embed-deploy"
        mock_settings.EMBEDDINGS_NAME = "openai_text-embedding-ada-002"
        mock_settings.EMBEDDINGS_KEY = "sk-key"

        get_embeddings()

        mock_get_instance.assert_called_once_with(
            "openai_text-embedding-ada-002", model="embed-deploy"
        )

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_openai_alias_also_reaches_the_azure_deployment(
        self, mock_get_instance, mock_settings
    ):
        """The registry accepts the bare alias, so the key handling must too.

        Matching on the canonical string alone sent the alias down the generic
        branch, where the deployment name is never passed and Azure answers
        every embed with DeploymentNotFound.
        """
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.OPENAI_API_BASE = "https://azure.openai.com"
        mock_settings.OPENAI_API_VERSION = "2023-05-15"
        mock_settings.AZURE_DEPLOYMENT_NAME = "deploy"
        mock_settings.AZURE_EMBEDDINGS_DEPLOYMENT_NAME = "embed-deploy"
        mock_settings.EMBEDDINGS_NAME = "text-embedding-ada-002"
        mock_settings.EMBEDDINGS_KEY = "sk-key"

        get_embeddings()

        mock_get_instance.assert_called_once_with(
            "text-embedding-ada-002", model="embed-deploy"
        )

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_openai_name_is_matched_case_insensitively(
        self, mock_get_instance, mock_settings
    ):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.OPENAI_API_BASE = None
        mock_settings.OPENAI_API_VERSION = None
        mock_settings.AZURE_DEPLOYMENT_NAME = None
        mock_settings.EMBEDDINGS_NAME = "OpenAI_Text-Embedding-Ada-002"
        mock_settings.EMBEDDINGS_KEY = "sk-from-settings"

        get_embeddings()

        mock_get_instance.assert_called_once_with(
            "OpenAI_Text-Embedding-Ada-002", openai_api_key="sk-from-settings"
        )

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.EmbeddingsSingleton.get_instance")
    def test_explicit_arguments_win_over_settings(
        self, mock_get_instance, mock_settings
    ):
        mock_settings.EMBEDDINGS_BASE_URL = None
        mock_settings.EMBEDDINGS_NAME = HF_MPNET
        mock_settings.EMBEDDINGS_KEY = "sk-from-settings"

        get_embeddings("some_custom_embedding", "sk-explicit")

        mock_get_instance.assert_called_once_with("some_custom_embedding")

    @patch("docsgpt.vectorstore.base.settings")
    @patch("docsgpt.vectorstore.base.get_embeddings")
    def test_vectorstore_helper_delegates_to_resolver(
        self, mock_resolver, _mock_settings
    ):
        """``BaseVectorStore._get_embeddings`` is a thin delegate now."""
        sentinel = Mock()
        mock_resolver.return_value = sentinel

        result = ConcreteVectorStore()._get_embeddings("a-name", "a-key")

        assert result is sentinel
        mock_resolver.assert_called_once_with("a-name", "a-key")


class _RecordingStore(ConcreteVectorStore):
    """Store whose add/delete calls are recorded, for the update fallback."""

    def __init__(self, delete_result=True, delete_error=None):
        super().__init__()
        self.calls = []
        self._delete_result = delete_result
        self._delete_error = delete_error

    def add_chunk(self, text, metadata=None, *args, **kwargs):
        self.calls.append(("add", text, metadata))
        return "new-id"

    def delete_chunk(self, chunk_id, *args, **kwargs):
        self.calls.append(("delete", chunk_id))
        if chunk_id != "old-id":
            return True
        if self._delete_error is not None:
            raise self._delete_error
        return self._delete_result


@pytest.mark.unit
class TestBaseUpdateChunkFallback:
    def test_adds_then_deletes_and_returns_the_new_id(self):
        store = _RecordingStore()

        new_id = store.update_chunk("old-id", "new text", {"k": "v"})

        assert new_id == "new-id"
        assert store.calls == [("add", "new text", {"k": "v"}), ("delete", "old-id")]

    def test_false_delete_rolls_back_the_new_chunk_and_raises(self):
        store = _RecordingStore(delete_result=False)

        with pytest.raises(RuntimeError, match="old-id"):
            store.update_chunk("old-id", "new text", {})

        assert store.calls == [
            ("add", "new text", {}),
            ("delete", "old-id"),
            ("delete", "new-id"),
        ]

    def test_raising_delete_rolls_back_the_new_chunk_and_raises(self):
        store = _RecordingStore(delete_error=ConnectionError("milvus down"))

        with pytest.raises(RuntimeError, match="old-id") as excinfo:
            store.update_chunk("old-id", "new text", {})

        assert isinstance(excinfo.value.__cause__, ConnectionError)
        assert store.calls[-1] == ("delete", "new-id")

    def test_failed_rollback_still_raises_the_update_error(self, caplog):
        store = _RecordingStore(delete_result=False)
        real_delete = store.delete_chunk

        def delete(chunk_id, *args, **kwargs):
            if chunk_id == "new-id":
                store.calls.append(("delete", chunk_id))
                raise ConnectionError("rollback failed")
            return real_delete(chunk_id)

        store.delete_chunk = delete

        with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="old-id"):
            store.update_chunk("old-id", "new text", {})

        assert ("delete", "new-id") in store.calls
        assert "new-id" in caplog.text

    def test_failed_add_skips_the_delete(self):
        store = _RecordingStore()
        store.add_chunk = Mock(side_effect=RuntimeError("embed down"))

        with pytest.raises(RuntimeError):
            store.update_chunk("old-id", "new text", {})

        assert ("delete", "old-id") not in store.calls

    def test_milvus_keeps_the_default(self):
        """Milvus has no in-place update here; it re-adds under a new id."""
        from docsgpt.vectorstore.milvus import MilvusStore

        assert MilvusStore.update_chunk is BaseVectorStore.update_chunk


class _ChunkListStore(ConcreteVectorStore):
    def __init__(self, chunks):
        super().__init__()
        self._chunks = chunks

    def get_chunks(self, *args, **kwargs):
        return self._chunks


class _ParentClearFallbackStore(_ChunkListStore):
    def __init__(self, chunks):
        super().__init__(chunks)
        self._next_id = len(chunks) - 1

    def add_chunk(self, text, metadata=None, *args, **kwargs):
        self._next_id += 1
        chunk_id = f"new-{self._next_id}"
        self._chunks.append({"doc_id": chunk_id, "text": text, "metadata": metadata or {}})
        return chunk_id

    def delete_chunk(self, chunk_id, *args, **kwargs):
        before = len(self._chunks)
        self._chunks[:] = [chunk for chunk in self._chunks if chunk["doc_id"] != chunk_id]
        return len(self._chunks) < before


@pytest.mark.unit
def test_base_clear_parent_text_fallback_preserves_id_remapping_information():
    store = _ParentClearFallbackStore([
        {"doc_id": "old", "text": "child", "metadata": {"parent_text": "parent"}}
    ])

    changed_ids = store.clear_parent_text(["old"])

    assert changed_ids == [("old", "new-1")]
    assert store.get_chunks() == [{"doc_id": "new-1", "text": "child", "metadata": {}}]


@pytest.mark.unit
def test_base_clear_parent_text_snapshots_a_live_list_before_readding_siblings():
    parent = "parent window"
    store = _ParentClearFallbackStore([
        {"doc_id": f"old-{i}", "text": f"child-{i}", "metadata": {"parent_text": parent}}
        for i in range(4)
    ])

    remaps = store.clear_parent_text([f"old-{i}" for i in range(4)])

    assert len(remaps) == 4
    assert len({new_id for _, new_id in remaps}) == 4
    assert len(store.get_chunks()) == 4
    assert all("parent_text" not in chunk["metadata"] for chunk in store.get_chunks())


@pytest.mark.unit
def test_base_clear_parent_text_preserves_completed_remaps_on_later_failure():
    class FailsSecondUpdate(_ParentClearFallbackStore):
        def __init__(self, chunks):
            super().__init__(chunks)
            self._updates = 0

        def update_chunk(self, chunk_id, text, metadata):
            self._updates += 1
            if self._updates == 2:
                raise RuntimeError("second update failed")
            return super().update_chunk(chunk_id, text, metadata)

    store = FailsSecondUpdate([
        {"doc_id": f"old-{i}", "text": f"child-{i}", "metadata": {"parent_text": "p"}}
        for i in range(3)
    ])

    with pytest.raises(ParentClearError) as exc:
        store.clear_parent_text(["old-0", "old-1", "old-2"])

    assert exc.value.remapped_ids == [("old-0", "new-3")]
    assert isinstance(exc.value.__cause__, RuntimeError)


@pytest.mark.unit
def test_base_clear_parent_text_fails_closed_when_scan_silently_omits_requested_ids():
    store = _ParentClearFallbackStore([])

    with pytest.raises(ParentClearError, match="disappeared"):
        store.clear_parent_text(["expected-sibling"])


@pytest.mark.unit
class TestBaseGetChunkByKey:
    """The default lookup hashes the source's chunks until one matches."""

    def test_returns_the_chunk_whose_text_hashes_to_the_key(self):
        from docsgpt.retriever.labels import chunk_key

        store = _ChunkListStore([
            {"doc_id": "1", "text": "first", "metadata": {}},
            {"doc_id": "2", "text": "second", "metadata": {"title": "b"}},
        ])
        found = store.get_chunk_by_key(chunk_key("second"))
        assert found == {"doc_id": "2", "text": "second", "metadata": {"title": "b"}}

    def test_first_copy_wins_for_duplicate_text(self):
        from docsgpt.retriever.labels import chunk_key

        store = _ChunkListStore([
            {"doc_id": "1", "text": "boilerplate", "metadata": {}},
            {"doc_id": "2", "text": "boilerplate", "metadata": {}},
        ])
        assert store.get_chunk_by_key(chunk_key("boilerplate"))["doc_id"] == "1"

    def test_no_match_is_none(self):
        assert _ChunkListStore([{"doc_id": "1", "text": "x"}]).get_chunk_by_key("0" * 32) is None

    def test_a_store_without_get_chunks_cannot_look_up(self):
        # Elasticsearch has no ``get_chunks``; the base one returns None,
        # which must not read as "the chunk is gone".
        with pytest.raises(NotImplementedError):
            ConcreteVectorStore().get_chunk_by_key("0" * 32)

    def test_a_scan_error_propagates(self):
        class _Down(ConcreteVectorStore):
            def _scan_chunks(self):
                raise RuntimeError("down")

        with pytest.raises(RuntimeError):
            _Down().get_chunk_by_key("0" * 32)

    def test_a_key_miss_falls_back_to_the_excerpt_in_the_same_scan(self):
        store = _ChunkListStore([
            {"doc_id": "1", "text": "Other clause", "metadata": {}},
            {"doc_id": "2", "text": "Late Pickup fees apply after 6pm", "metadata": {}},
        ])
        found = store.get_chunk_by_key("0" * 32, excerpt="late pickup fees")
        assert found["doc_id"] == "2"

    def test_the_key_wins_over_an_earlier_excerpt_match(self):
        from docsgpt.retriever.labels import chunk_key

        store = _ChunkListStore([
            {"doc_id": "1", "text": "Late pickup, older copy", "metadata": {}},
            {"doc_id": "2", "text": "Late pickup", "metadata": {}},
        ])
        assert store.get_chunk_by_key(chunk_key("Late pickup"), excerpt="Late pickup")["doc_id"] == "2"

    def test_a_blank_excerpt_matches_nothing(self):
        store = _ChunkListStore([{"doc_id": "1", "text": "x", "metadata": {}}])
        assert store.get_chunk_by_key("0" * 32, excerpt="   ") is None


@pytest.mark.unit
class TestBaseChunksBySourcePath:
    """Listing and deleting a page's chunks by ``metadata.source``."""

    def _store(self):
        return _ChunkListStore([
            {"doc_id": "1", "text": "a", "metadata": {"source": "https://x.io/a"}},
            {"doc_id": "2", "text": "b", "metadata": {"source": "https://x.io/b"}},
            {"doc_id": "3", "text": "a2", "metadata": {"source": "https://x.io/a"}},
        ])

    def test_lists_the_ids_of_the_chunks_of_the_given_pages(self):
        store = self._store()
        assert store.chunk_ids_by_source_paths(["https://x.io/a"]) == ["1", "3"]
        assert store.chunk_ids_by_source_paths(["https://x.io/a", "https://x.io/b"]) == ["1", "2", "3"]
        assert store.chunk_ids_by_source_paths([]) == []

    def test_chunks_added_by_hand_can_be_left_out(self):
        store = _ChunkListStore([
            {"doc_id": "1", "text": "a", "metadata": {"source": "https://x.io/a"}},
            {"doc_id": "2", "text": "m", "metadata": {"source": "https://x.io/a", "chunk_origin": "manual"}},
        ])
        assert store.chunk_ids_by_source_paths(["https://x.io/a"]) == ["1", "2"]
        assert store.chunk_ids_by_source_paths(["https://x.io/a"], manual=False) == ["1"]

    def test_delete_chunks_deletes_each_id_and_counts_the_deleted(self):
        store = self._store()
        store.delete_chunk = Mock(side_effect=lambda chunk_id: chunk_id != "3")
        assert store.delete_chunks(["1", "3"]) == 1
        assert [c.args[0] for c in store.delete_chunk.call_args_list] == ["1", "3"]

    def test_delete_by_source_path_deletes_the_pages_chunks_in_one_call(self):
        store = self._store()
        store.delete_chunks = Mock(return_value=2)
        assert store.delete_chunks_by_source_path("https://x.io/a") == 2
        store.delete_chunks.assert_called_once_with(["1", "3"])
        assert store.delete_chunks_by_source_path("https://x.io/gone") == 0
        store.delete_chunks.assert_called_once()

    @pytest.mark.parametrize("call", [
        lambda store: store.delete_chunks_by_source_path("https://x.io/a"),
        lambda store: store.chunk_ids_by_source_paths(["https://x.io/a"]),
        lambda store: store.chunk_ids_by_file_paths(["a.md"]),
    ], ids=["delete_by_source_path", "ids_by_source_paths", "ids_by_file_paths"])
    def test_a_failed_listing_is_an_error_not_a_silent_no_op(self, call):
        # qdrant, milvus and mongodb read a store error in ``get_chunks`` as
        # "no chunks"; a delete that trusted it would quietly do nothing.
        class _Down(ConcreteVectorStore):
            def get_chunks(self, *args, **kwargs):
                return []

            def _scan_chunks(self):
                raise RuntimeError("down")

        with pytest.raises(RuntimeError):
            call(_Down())

    def test_a_store_without_chunk_listing_cannot_delete_by_path(self):
        with pytest.raises(NotImplementedError):
            ConcreteVectorStore().delete_chunks_by_source_path("https://x.io/a")

    def test_lists_a_legacy_pages_chunks_by_their_tree_path(self):
        store = _ChunkListStore([
            {"doc_id": "1", "text": "a", "metadata": {"source": "https://x.io/a", "file_path": "a.md"}},
            {"doc_id": "2", "text": "b", "metadata": {"source": "https://x.io/b", "file_path": "b.md"}},
        ])
        assert store.chunk_ids_by_file_paths(["a.md"]) == ["1"]
        assert store.chunk_ids_by_file_paths([]) == []

    def test_a_legacy_pages_chunks_added_by_hand_can_be_left_out(self):
        store = _ChunkListStore([
            {"doc_id": "1", "text": "a", "metadata": {"file_path": "a.md"}},
            {"doc_id": "2", "text": "m", "metadata": {"file_path": "a.md", "chunk_origin": "manual"}},
        ])
        assert store.chunk_ids_by_file_paths(["a.md"]) == ["1", "2"]
        assert store.chunk_ids_by_file_paths(["a.md"], manual=False) == ["1"]

    def test_an_older_chunk_without_a_path_is_found_by_its_key_or_title(self):
        # An ingest before file_path named the tree entry by key, else title.
        store = _ChunkListStore([
            {"doc_id": "1", "text": "a", "metadata": {"source": "https://x.io/a", "key": "a-key"}},
            {"doc_id": "2", "text": "b", "metadata": {"source": "https://x.io/b", "title": "Page B"}},
            {"doc_id": "3", "text": "c", "metadata": {"file_path": "c.md", "title": "Page B"}},
            {"doc_id": "4", "text": "d", "metadata": {"key": "d-key", "title": "a-key"}},
        ])
        assert store.chunk_ids_by_file_paths(["a-key", "Page B"]) == ["1", "2"]

    def test_add_chunks_adds_each_in_order(self):
        store = ConcreteVectorStore()
        store.add_chunk = Mock(side_effect=["1", "2"])
        assert store.add_chunks(["a", "b"], [{"source": "x"}, {"source": "y"}]) == ["1", "2"]
        assert [c.args for c in store.add_chunk.call_args_list] == [("a", {"source": "x"}), ("b", {"source": "y"})]

    def test_add_chunks_takes_the_added_ones_back_out_on_a_failure(self):
        store = ConcreteVectorStore()
        store.add_chunk = Mock(side_effect=["1", RuntimeError("embedding down")])
        store.delete_chunks = Mock(return_value=1)
        with pytest.raises(RuntimeError, match="embedding down"):
            store.add_chunks(["a", "b"], [{}, {}])
        store.delete_chunks.assert_called_once_with(["1"])

    def test_add_chunks_reports_the_original_error_when_the_rollback_fails(self, caplog):
        store = ConcreteVectorStore()
        store.add_chunk = Mock(side_effect=["1", RuntimeError("embedding down")])
        store.delete_chunks = Mock(return_value=0)
        with pytest.raises(RuntimeError, match="embedding down"):
            store.add_chunks(["a", "b"], [{}, {}])
        assert "roll back" in caplog.text


@pytest.mark.unit
class TestBaseDerivesTheRestOfTheContract:
    """A store implements search_with_scores, _scan_chunks and delete_chunks; the base derives the rest."""

    class _Minimal(BaseVectorStore):
        def __init__(self, chunks=None, fail=False):
            super().__init__()
            self.chunks = list(chunks or [])
            self.fail = fail
            self.deleted = []

        def search_with_scores(self, question, k=2, *args, **kwargs):
            return [(f"doc-{i}", 1.0 - i / 10) for i in range(k)]

        def add_texts(self, texts, metadatas=None, *args, **kwargs):
            return []

        def _scan_chunks(self):
            if self.fail:
                raise RuntimeError("store down")
            return self.chunks

        def delete_chunks(self, chunk_ids):
            ids = [str(c) for c in chunk_ids]
            self.deleted.extend(ids)
            return sum(1 for c in self.chunks if c["doc_id"] in ids)

    def test_search_returns_the_documents_of_search_with_scores(self):
        assert self._Minimal().search("q", 2) == ["doc-0", "doc-1"]

    def test_a_store_with_neither_search_raises(self):
        class _NoSearch(BaseVectorStore):
            def add_texts(self, texts, metadatas=None, *args, **kwargs):
                return []

        with pytest.raises(NotImplementedError):
            _NoSearch().search("q")

    def test_get_chunks_lists_through_scan_and_reads_a_failure_as_none_found(self):
        chunks = [{"doc_id": "a", "text": "t", "metadata": {}}]
        assert self._Minimal(chunks).get_chunks() == chunks
        assert self._Minimal(fail=True).get_chunks() == []
        with pytest.raises(RuntimeError):
            self._Minimal(fail=True)._scan_chunks()

    def test_a_store_that_lists_nothing_still_reports_none(self):
        assert ConcreteVectorStore().get_chunks() is None
        with pytest.raises(NotImplementedError):
            ConcreteVectorStore()._scan_chunks()

    def test_delete_chunk_goes_through_delete_chunks(self):
        store = self._Minimal([{"doc_id": "a", "text": "t", "metadata": {}}])
        assert store.delete_chunk("a") is True
        assert store.delete_chunk("missing") is False
        assert store.deleted == ["a", "missing"]
        assert ConcreteVectorStore().delete_chunk("a") is None


@pytest.mark.unit
class TestUpdateChunksMetadataFallback:
    def test_a_store_without_its_own_rewrite_goes_through_update_chunk(self):
        from unittest.mock import MagicMock

        from docsgpt.vectorstore.base import BaseVectorStore

        class Store(BaseVectorStore):
            def search(self, *args, **kwargs):
                return []

            def add_texts(self, *args, **kwargs):
                return []

            def get_chunks(self, *args, **kwargs):
                return [{"doc_id": "1", "text": "one", "metadata": {}}]

        store = Store()
        store.update_chunk = MagicMock(return_value="1")
        assert store.update_chunks_metadata({}) == 0
        assert store.update_chunks_metadata({"1": {"source": "b"}, "missing": {}}) == 1
        store.update_chunk.assert_called_once_with("1", "one", {"source": "b"})
