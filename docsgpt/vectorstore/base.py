import hashlib
import logging
import re
import threading
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple

import requests

from docsgpt.core.settings import settings
from docsgpt.storage.db.document_identity import is_manual_chunk
from docsgpt.vectorstore.embeddings_openai import OpenAIEmbeddings
from docsgpt.vectorstore.model_registry import (
    dimension_for,
    max_input_tokens_for,
    resolve,
)


def _key_fingerprint(api_key: Optional[str]) -> str:
    """Non-reversible tag for an API key, so it can be named without being exposed.

    Part of every cached client's identity: the cache used to be keyed without
    the key, so the first caller's key served every later caller in the
    process. Also what an auth failure logs in place of the key.

    Args:
        api_key: The key, or ``None``/empty for none.

    Returns:
        str: The first 16 hex characters of the key's SHA-256, or ``"nokey"``.
    """
    if not api_key:
        return "nokey"
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def clip_query(text: str, counter_for: Callable[[], Any]) -> str:
    """Clip a search query to ``EMBEDDINGS_MAX_QUERY_TOKENS``.

    Every embedder's ``embed_query`` runs its input through here, so each
    query path -- chat retrieval, ``/api/search``, the search tools, GraphRAG
    -- is bounded whatever the embedder. Documents are not: ``embed_documents``
    never calls this.

    Args:
        text: The query.
        counter_for: Returns the token counter of the embedding model. Called
            only for a query that might be over the limit, so a short query
            never loads a tokenizer.

    Returns:
        str: ``text``, or its leading part that fits the limit. A limit of 0
        leaves it unchanged.
    """
    limit = settings.EMBEDDINGS_MAX_QUERY_TOKENS
    if not limit or not isinstance(text, str):
        return text
    # Every token covers at least one byte, so a query no longer in bytes
    # than the limit cannot exceed it.
    if len(text.encode("utf-8")) <= limit:
        return text
    counter = counter_for()
    if counter.count(text) <= limit:
        return text
    logging.info("Clipping a %d-character search query to %d tokens", len(text), limit)
    pieces = counter.split(text, limit)
    return pieces[0] if pieces else text


def _embeddings_name_is_explicit() -> bool:
    """True when ``EMBEDDINGS_NAME`` names a model somebody actually chose.

    Not ``model_fields_set``: pydantic marks a field as set for any value that
    reached it, including one read from ``.env``, and every setup script has
    always written ``EMBEDDINGS_NAME`` unconditionally. An install carrying the
    legacy name a script wrote years ago would read as a deliberate choice and
    lend a remote server that model's context window.
    """
    fields = getattr(type(settings), "model_fields", None)
    if not isinstance(fields, dict):
        return False
    field = fields.get("EMBEDDINGS_NAME")
    if field is None:
        return False
    return settings.EMBEDDINGS_NAME != field.default


class RemoteEmbeddings:
    """
    Wrapper for remote embeddings API (OpenAI-compatible).
    Used when EMBEDDINGS_BASE_URL is configured.
    Sends requests to {base_url}/v1/embeddings in OpenAI format.
    """

    def __init__(self, api_url: str, model_name: str, api_key: str = None):
        self.api_url = api_url.rstrip("/")
        self.model_name = model_name
        self.key_fingerprint = _key_fingerprint(api_key)
        self.headers = {"Content-Type": "application/json"}
        if api_key:
            self.headers["Authorization"] = f"Bearer {api_key}"
        # Width comes from the registry. This used to be a hardcoded 768 that
        # ``embed_query`` claimed to correct on first use -- but the correction
        # was guarded by ``if self.dimension is None``, which the hardcode made
        # unreachable, so a remote model of any other width silently produced a
        # ``vector(768)`` column. ``None`` here means "unknown", and the probe
        # below now genuinely runs.
        self.dimension = dimension_for(model_name)

    def _token_counter(self):
        """Counter matching the remote model's tokenizer, cached per process."""
        from docsgpt.parser.tokenization import get_token_counter

        return get_token_counter(self.model_name)

    def _resolve_input_limit(self):
        """Token ceiling for a single embed input, or ``None`` for no limit.

        ``EMBEDDINGS_MAX_INPUT_TOKENS`` wins when set. Otherwise a registered
        model contributes its own context window, so a request that the server
        would reject -- or silently truncate -- is clipped here instead of
        being sent and paid for.

        That fallback needs the name to mean something. For a remote server it
        is only a label forwarded as the ``model`` field, so the settings
        default must not lend the server mpnet's 384-token window: a name
        nobody chose describes nothing, and clipping on it would silently
        discard most of every chunk.
        """
        configured = settings.EMBEDDINGS_MAX_INPUT_TOKENS
        if configured and configured > 0:
            return configured
        if not _embeddings_name_is_explicit():
            return None
        model_limit = max_input_tokens_for(self.model_name)
        return model_limit if model_limit and model_limit > 0 else None

    def _truncate_inputs(self, inputs):
        """Clip each input to the resolved token limit.

        The remote server (e.g. llama.cpp) hard-rejects any single input
        larger than its physical batch size with a 500, so oversized inputs are
        truncated before the request and the overflow is dropped (lossy by
        design).

        Counting uses the embedding model's own tokenizer where it is known, so
        the limit and the count are in the same unit. When it is not -- an
        unregistered model, or no tokenizer available -- this falls back to
        tiktoken, and the limit should then carry headroom to absorb the skew
        between the two tokenizers.

        Args:
            inputs: A single string or a list of strings to embed.

        Returns:
            The inputs with each string clipped to the token limit, or the
            inputs unchanged when no limit applies.
        """
        limit = self._resolve_input_limit()
        if not limit:
            return inputs

        counter = self._token_counter()

        def clip(text):
            if not isinstance(text, str):
                return text
            count = counter.count(text)
            if count <= limit:
                return text
            logging.warning(
                "Truncating remote embeddings input from %d to %d tokens (%d dropped)",
                count,
                limit,
                count - limit,
            )
            pieces = counter.split(text, limit)
            return pieces[0] if pieces else text

        if isinstance(inputs, list):
            return [clip(text) for text in inputs]
        return clip(inputs)

    def _embed(self, inputs):
        """Send embedding request to remote API in OpenAI-compatible format."""
        inputs = self._truncate_inputs(inputs)
        payload = {"input": inputs}
        if self.model_name:
            payload["model"] = self.model_name

        url = f"{self.api_url}/v1/embeddings"
        response = requests.post(url, headers=self.headers, json=payload, timeout=180)
        if response.status_code in (401, 403):
            # A rejected key is configuration, not a transient fault: every
            # later request fails the same way until the key is fixed.
            logging.error(
                "embeddings_auth_failed status_code=%s model=%s key_fingerprint=%s: "
                "the embeddings endpoint rejected this process's key; check EMBEDDINGS_KEY",
                response.status_code,
                self.model_name,
                self.key_fingerprint,
                extra={
                    "event": "embeddings_auth_failed",
                    "status_code": response.status_code,
                    "key_fingerprint": self.key_fingerprint,
                },
            )
        response.raise_for_status()
        result = response.json()

        # Handle OpenAI-compatible response format
        if isinstance(result, dict):
            if "error" in result:
                raise ValueError(f"Remote embeddings API error: {result['error']}")
            if "data" in result:
                # Sort by index to ensure correct order
                data = sorted(result["data"], key=lambda x: x.get("index", 0))
                return [item["embedding"] for item in data]
            raise ValueError(
                f"Unexpected response format from remote embeddings API: {result}"
            )
        else:
            raise ValueError(
                f"Unexpected response format from remote embeddings API: {result}"
            )

    def embed_query(self, query: str):
        """Embed a single query string, clipped to ``EMBEDDINGS_MAX_QUERY_TOKENS``."""
        embeddings_list = self._embed(clip_query(query, self._token_counter))
        if (
            isinstance(embeddings_list, list)
            and len(embeddings_list) == 1
            and isinstance(embeddings_list[0], list)
        ):
            if self.dimension is None:
                self.dimension = len(embeddings_list[0])
            return embeddings_list[0]
        raise ValueError(
            f"Unexpected result structure after embedding query: {embeddings_list}"
        )

    def embed_documents(self, documents: list):
        """Embed a list of documents."""
        if not documents:
            return []
        embeddings_list = self._embed(documents)
        if self.dimension is None and embeddings_list:
            self.dimension = len(embeddings_list[0])
        return embeddings_list

    def __call__(self, text):
        if isinstance(text, str):
            return self.embed_query(text)
        elif isinstance(text, list):
            return self.embed_documents(text)
        else:
            raise ValueError("Input must be a string or a list of strings")


def _get_embeddings_wrapper():
    """Lazy import of EmbeddingsWrapper, so a remote setup never loads ONNX."""
    from docsgpt.vectorstore.embeddings_local import EmbeddingsWrapper

    return EmbeddingsWrapper


class EmbeddingsSingleton:
    """Process-wide cache of embedding runners, one per model (or remote endpoint).

    Each runner is built once, under ``_lock``: concurrent first requests
    would otherwise each load the model, holding several copies in memory.
    """

    _instances = {}
    _lock = threading.Lock()

    @staticmethod
    def _remote_instance(embeddings_name, embeddings_key=None):
        """Return a cached ``RemoteEmbeddings`` for the configured remote API.

        Centralizes the ``EMBEDDINGS_BASE_URL`` dispatch so every caller —
        including code that calls :meth:`get_instance` directly (GraphRAG,
        semantic chunking) rather than via
        :meth:`BaseVectorStore._get_embeddings` — routes to the remote
        embeddings server instead of attempting a local model download.

        Args:
            embeddings_name: Model name forwarded to the remote API.
            embeddings_key: Optional API key; falls back to
                ``settings.EMBEDDINGS_KEY`` when not provided.

        Returns:
            RemoteEmbeddings: Shared instance keyed by base URL, model name and
            a fingerprint of the key, so a caller holding a different key never
            gets a client that authenticates with someone else's.
        """
        api_key = embeddings_key if embeddings_key is not None else settings.EMBEDDINGS_KEY
        cache_key = (
            f"remote_{settings.EMBEDDINGS_BASE_URL}_{embeddings_name}_{_key_fingerprint(api_key)}"
        )
        return EmbeddingsSingleton._get_or_create(
            cache_key,
            lambda: RemoteEmbeddings(
                api_url=settings.EMBEDDINGS_BASE_URL,
                model_name=embeddings_name,
                api_key=api_key,
            ),
        )

    @staticmethod
    def _get_or_create(cache_key, factory):
        """Return the cached runner for ``cache_key``, building it once under the lock."""
        instance = EmbeddingsSingleton._instances.get(cache_key)
        if instance is not None:
            return instance
        with EmbeddingsSingleton._lock:
            instance = EmbeddingsSingleton._instances.get(cache_key)
            if instance is None:
                instance = factory()
                EmbeddingsSingleton._instances[cache_key] = instance
            return instance

    @staticmethod
    def get_instance(embeddings_name, *args, **kwargs):
        if settings.EMBEDDINGS_BASE_URL:
            # A direct caller hands its key over positionally or as
            # ``openai_api_key``; either wins over EMBEDDINGS_KEY.
            explicit = kwargs.get("openai_api_key", args[0] if args else None)
            return EmbeddingsSingleton._remote_instance(
                embeddings_name, explicit if isinstance(explicit, str) else None
            )
        # A keyed runner (OpenAI) is cached per key. A local model takes no key
        # and stays under its bare name, which the boot hook evicts it by.
        key = kwargs.get("openai_api_key")
        cache_key = embeddings_name if key is None else f"{embeddings_name}_{_key_fingerprint(key)}"
        return EmbeddingsSingleton._get_or_create(
            cache_key,
            lambda: EmbeddingsSingleton._create_instance(embeddings_name, *args, **kwargs),
        )

    @staticmethod
    def _create_instance(embeddings_name, *args, **kwargs):
        """Build the runner for ``embeddings_name``, per the model registry.

        The registry replaced a hand-maintained factory dict whose entries
        existed only to rewrite a configured name into a repository id. That
        rewrite is now a registry field, so an unknown name needs no entry
        here: it is passed through as a Hugging Face repository.
        """
        spec = resolve(embeddings_name)
        if spec is not None and spec.provider == "openai":
            # An Azure deployment name, passed as ``model``, wins: on Azure the
            # deployment decides the model.
            if not kwargs.get("model"):
                kwargs["model"] = spec.api_model
            return OpenAIEmbeddings(*args, **kwargs)

        EmbeddingsWrapper = _get_embeddings_wrapper()
        if spec is not None and (args or kwargs):
            logging.debug(
                "Dropping %d positional and %d keyword argument(s) for registered "
                "embeddings model %s: the registry supplies its configuration.",
                len(args),
                len(kwargs),
                embeddings_name,
            )
            return EmbeddingsWrapper(embeddings_name)
        return EmbeddingsWrapper(embeddings_name, *args, **kwargs)


def _azure_configured() -> bool:
    """True when the Azure OpenAI deployment settings are all present."""
    return bool(
        settings.OPENAI_API_BASE
        and settings.OPENAI_API_VERSION
        and settings.AZURE_DEPLOYMENT_NAME
    )


def _delegation_enabled() -> bool:
    """True when this process should embed on the worker rather than locally.

    Compared against ``True`` rather than coerced: tests patch ``settings``
    with a ``MagicMock``, whose every attribute is a truthy object, and
    ``bool()`` on that would silently route them through the broker.
    """
    return settings.EMBEDDINGS_DELEGATE_TO_WORKER is True


def get_embeddings(
    embeddings_name: Optional[str] = None, embeddings_key: Optional[str] = None
):
    """Resolve the configured embeddings instance. The single entry point.

    Callers that reach for :meth:`EmbeddingsSingleton.get_instance` directly
    skip the remote dispatch and the OpenAI/Azure key handling. Route every
    caller through here.

    With ``EMBEDDINGS_DELEGATE_TO_WORKER`` this returns a client that runs the
    model on the Celery worker, so an API process never loads one. The client
    embeds locally when it finds itself inside a worker task, so the worker is
    unaffected.

    Args:
        embeddings_name: Model name; defaults to ``settings.EMBEDDINGS_NAME``.
        embeddings_key: API key; defaults to ``settings.EMBEDDINGS_KEY``.

    Returns:
        The shared embeddings instance for the resolved model.
    """
    embeddings_name = embeddings_name or settings.EMBEDDINGS_NAME
    if not settings.EMBEDDINGS_BASE_URL and _delegation_enabled():
        # Keyed by the key too: inside a worker the client embeds locally with
        # the key it was built with. A dispatched embed carries no key -- the
        # worker embeds with its own EMBEDDINGS_KEY, which it shares with this
        # process -- so no secret ever travels over the broker.
        api_key = embeddings_key if embeddings_key is not None else settings.EMBEDDINGS_KEY

        def _delegated():
            from docsgpt.vectorstore.embeddings_delegated import DelegatedEmbeddings

            return DelegatedEmbeddings(embeddings_name, api_key)

        return EmbeddingsSingleton._get_or_create(
            f"delegated_{embeddings_name}_{_key_fingerprint(api_key)}", _delegated
        )
    return build_local_embeddings(embeddings_name, embeddings_key)


def build_local_embeddings(
    embeddings_name: Optional[str] = None, embeddings_key: Optional[str] = None
):
    """Resolve the embeddings instance that runs in *this* process.

    Bypasses worker delegation, so it is what the worker's embed task and the
    boot hook use. Everything else should call :func:`get_embeddings`.

    Args:
        embeddings_name: Model name; defaults to ``settings.EMBEDDINGS_NAME``.
        embeddings_key: API key; defaults to ``settings.EMBEDDINGS_KEY``.

    Returns:
        The shared in-process embeddings instance for the resolved model.
    """
    embeddings_name = embeddings_name or settings.EMBEDDINGS_NAME
    embeddings_key = (
        embeddings_key if embeddings_key is not None else settings.EMBEDDINGS_KEY
    )

    # Check for remote embeddings first
    if settings.EMBEDDINGS_BASE_URL:
        logging.info(
            f"Using remote embeddings API at: {settings.EMBEDDINGS_BASE_URL}"
        )
        return EmbeddingsSingleton._remote_instance(embeddings_name, embeddings_key)

    # Match through the registry, not on the canonical string: the bare
    # ``text-embedding-ada-002`` alias resolves here too, and skipping this
    # branch would drop the Azure deployment name and the API key.
    spec = resolve(embeddings_name)
    if spec is not None and spec.provider == "openai":
        if _azure_configured():
            embedding_instance = EmbeddingsSingleton.get_instance(
                embeddings_name, model=settings.AZURE_EMBEDDINGS_DEPLOYMENT_NAME
            )
        else:
            embedding_instance = EmbeddingsSingleton.get_instance(
                embeddings_name, openai_api_key=embeddings_key
            )
    else:
        # No per-model branching: the registry resolves names and FastEmbed
        # caches artifacts under EMBEDDINGS_CACHE_DIR, which is where the
        # image warms them at build time.
        embedding_instance = EmbeddingsSingleton.get_instance(embeddings_name)
    return embedding_instance


def legacy_path_key(metadata: Dict[str, Any]) -> Optional[str]:
    """The tree path a chunk was stored under: its ``file_path``, else its ``key``, else its ``title``.

    An ingest that predates ``file_path`` on every web page named the tree
    entry by the document's ``key`` or ``title``, in that order.

    Args:
        metadata: The chunk's metadata.

    Returns:
        The path, or ``None`` when the chunk carries none of them.
    """
    for field in ("file_path", "key", "title"):
        value = metadata.get(field)
        if value:
            return str(value)
    return None


class InvalidChunkMetadataError(ValueError):
    """Chunk metadata the store cannot write, such as a key it reserves.

    A client-input error, distinct from a store or embedding failure: the
    chunk routes answer it with a 400 rather than a 500.
    """


class ParentClearError(RuntimeError):
    """A parent metadata clear failed after updating some chunks.

    Attributes:
        remapped_ids: Completed ``(old_id, new_id)`` writes, in update order.
    """

    def __init__(self, remapped_ids: List[Tuple[str, str]], cause: Exception):
        super().__init__(f"Failed to clear parent metadata: {cause}")
        self.remapped_ids = remapped_ids
        self.__cause__ = cause


class StagedIndexIncomplete(RuntimeError):
    """A staged rebuild holds fewer chunks than were embedded, so it doesn't replace the live index."""


#: Store tiers (M00), most promised first. ``full`` has every feature;
#: ``standard`` all but keyword search and GraphRAG; ``basic`` the basic contract
#: (ingest, vector search, delete a source, list/add/delete single chunks), with
#: the rest through the base class's fallbacks or off.
STORE_TIERS = ("full", "standard", "basic")

#: What a store can promise beyond the basic contract. App code asks these
#: (``BaseVectorStore.capabilities``), never the store's name.
CAPABILITIES: FrozenSet[str] = frozenset({
    # ``update_chunks_metadata`` rewrites metadata without embedding again.
    "metadata_rewrite",
    # An edited chunk keeps its id (``update_chunk`` in place).
    "stable_chunk_ids",
    # A full rebuild never shows an empty or half-built source: it is built
    # beside the live index and swapped in when done.
    "staged_rebuild",
    # ``search_with_scores`` reports cosine similarity, which a source's
    # ``score_threshold`` applies to.
    "score_threshold",
    # ``keyword_search`` answers, for the hybrid retriever.
    "keyword_search",
    # ``get_chunk_by_key`` finds a citation's chunk without scanning the source.
    "keyed_lookup",
    # ``search``/``search_with_scores`` take ``doc_ids=`` (a set of document
    # ids, M03) and return only those documents' chunks, the best k of them:
    # in the query, or exactly in process. Without it a document filter (D28)
    # runs after the search on a wider pool.
    "filtered_search",
    # Graph sources and the graph tool.
    "graphrag",
    # A word-rarity keyword index over each chunk's text and its document's
    # names (``docsgpt.vectorstore.lexical``), kept beside the vectors and
    # written with them: ``lexical_status``, ``lexical_df``, ``lexical_rank``,
    # ``lexical_dense`` and ``index_lexical_batch``. The hybrid retriever
    # ranks with it (``docsgpt.retriever.lexical_rank``).
    "lexical_index",
    # The re-embed script, the orphan sweep and the boot dimension check.
    "ops_tooling",
})


class BaseVectorStore(ABC):
    def __init__(self):
        pass

    def search(self, question, k=2, *args, **kwargs):
        """Search for similar documents/chunks in the vectorstore.

        Implementations accept an optional ``query_vector`` kwarg: the query
        already embedded by the caller, so a multi-source retrieval embeds once
        instead of once per store. A store that cannot use it must still swallow
        the kwarg (every signature here ends in ``**kwargs``) and embed the
        question itself.

        The default returns the documents of :meth:`search_with_scores`, so a
        store implements one of the two.

        Raises:
            NotImplementedError: The store implements neither.
        """
        if type(self).search_with_scores is BaseVectorStore.search_with_scores:
            raise NotImplementedError(f"{type(self).__name__} implements neither search nor search_with_scores")
        return [doc for doc, _ in self.search_with_scores(question, k, *args, **kwargs)]

    def keyword_search(self, question, k=10, doc_ids=None):
        """Keyword/full-text search.

        Default returns no results so hybrid retrieval degrades to vector-only
        on stores without keyword support. Override in stores that support it;
        a store that declares ``filtered_search`` applies ``doc_ids`` (D28)
        before its limit, as its vector search does.
        """
        return []

    # The store's tier, one of ``STORE_TIERS``; a store that declares none is basic.
    tier = "basic"

    # What the store promises beyond the basic contract (``CAPABILITIES``),
    # declared per store rather than inferred from its overrides.
    _capabilities: FrozenSet[str] = frozenset()

    @classmethod
    def capabilities(cls, config: Any = None) -> FrozenSet[str]:
        """What this store can do beyond the basic contract, as names from ``CAPABILITIES``.

        Args:
            config: The settings to judge by, for a store whose capabilities
                depend on its configuration; the app's settings when None.

        Returns:
            The store's capabilities.
        """
        return cls._capabilities

    # Form fields of the files a build leaves in its scratch directory, for a
    # store that builds a source's index as local files the API stores whole
    # when the build ends (FAISS). Such a build writes nothing anyone else
    # reads until then, so it can't resume after its task dies and a refused
    # upload leaves nothing behind. Empty for a store that writes to its index
    # as it embeds.
    index_file_fields: Tuple[str, ...] = ()

    # Whether the app creates this store's schema at boot and checks its
    # dimension there (``storage.db.bootstrap.ensure_vector_schema``).
    creates_schema_at_boot = False

    # Recovery instructions for stores without a re-embed routine.
    reingest_hint = "Delete the affected sources and add their files again."

    @classmethod
    def builds_index_files(cls) -> bool:
        """Whether a build of this store is local files that the API stores whole (see ``index_file_fields``)."""
        return bool(cls.index_file_fields)

    @classmethod
    def index_files_missing(cls, storage: Any, source_id: str) -> bool:
        """Whether all the source's index files are absent. Stores writing directly have none to lose."""
        return False

    @classmethod
    def index_files(cls, directory: str) -> Dict[str, str]:
        """The files of an index built in ``directory``, by upload field; none for a store that writes in place.

        Args:
            directory: The build's scratch directory.

        Returns:
            ``{field: local path}``, with a key per ``index_file_fields``.

        Raises:
            FileNotFoundError: One of the files is missing.
        """
        return {}

    @classmethod
    def store_index_files(cls, storage: Any, source_id: str, payloads: Dict[str, bytes]) -> None:
        """Store the index files a worker uploaded for ``source_id``; nothing to do for a store that writes in place.

        Args:
            storage: The storage backend.
            source_id: The source the index belongs to.
            payloads: The uploaded files' bytes, by ``index_file_fields`` field.

        Raises:
            ValueError: The files are not an index of this store; nothing was stored.
        """

    @classmethod
    def delete_index_files(cls, storage: Any, source_id: str) -> None:
        """Delete the index files stored for ``source_id``; nothing for a store that keeps none.

        Args:
            storage: The storage backend.
            source_id: The source.
        """

    @classmethod
    def chunk_counts_by_source(cls) -> Optional[Dict[str, int]]:
        """Every source id in the store with its chunk count, or None when the store can't count cheaply.

        Returns:
            ``{source_id: chunk count}``, or None.
        """
        return None

    @classmethod
    def index_dimension(cls) -> Optional[int]:
        """The vector width of the store's shared index, for the boot dimension check; None when unknown.

        For a store that keeps every source in one collection of a fixed
        width that the app doesn't create at boot (Qdrant). pgvector's table
        is checked where it is created (``creates_schema_at_boot``), FAISS's
        per-source index when it is opened.

        Returns:
            The width, or None (no such index, or none yet).

        Raises:
            Exception: The store can't be reached.
        """
        return None

    # Whether ``score_threshold`` holds for some of the store's indexes and
    # not others (FAISS: an index of unit vectors reports cosine), so the
    # store can't declare the capability but applies it where it can.
    score_threshold_per_index = False

    # What ``search_with_scores`` reports, so a caller can label the number.
    # ``cosine_similarity`` is higher-is-better in [0, 1]; ``l2_distance`` is
    # lower-is-better and unbounded. None = this store reports no score.
    score_kind = None

    def search_with_scores(self, question, k=2, *args, **kwargs):
        """Search, pairing each hit with its raw relevance score.

        Default pairs every hit from :meth:`search` with ``None`` so stores that
        surface no score still satisfy the contract. Stores that already compute
        one override this and set :attr:`score_kind`.

        Returns:
            A list of ``(Document, score | None)`` in the same rank order
            :meth:`search` would return.
        """
        return [
            (doc, None) for doc in self.search(question, k, *args, **kwargs) or []
        ]

    @abstractmethod
    def add_texts(self, texts, metadatas=None, *args, **kwargs):
        """Add texts with their embeddings to the vectorstore"""
        pass

    def delete_index(self, *args, **kwargs):
        """Delete the entire index/collection"""
        pass

    def purge_index(self, batch_size: int = 1000) -> Optional[int]:
        """Delete every chunk of this source; a store that can, does it ``batch_size`` rows at a time.

        Args:
            batch_size: Rows per delete, for stores that batch.

        Returns:
            The number of chunks deleted, or ``None`` when the store cannot say.
        """
        self.delete_index()
        return None

    def save_local(self, *args, **kwargs):
        """Save vectorstore to local storage"""
        pass

    def get_chunks(self, *args, **kwargs):
        """Every chunk of this source, ``[]`` when the store fails (logged).

        The default reads :meth:`_scan_chunks` when the store overrides it,
        so a store implements the unguarded listing once; it returns ``None``
        for a store that can list neither way.
        """
        if type(self)._scan_chunks is BaseVectorStore._scan_chunks:
            return None
        try:
            return self._scan_chunks()
        except Exception as e:
            logging.error("Error getting chunks: %s", e, exc_info=True)
            return []

    def add_chunk(self, text, metadata=None, *args, **kwargs):
        """Add a single chunk to the vectorstore"""
        pass

    def delete_chunk(self, chunk_id, *args, **kwargs):
        """Delete one of this source's chunks, True when it went.

        The default goes through :meth:`delete_chunks` when the store
        overrides it, and does nothing otherwise.
        """
        if type(self).delete_chunks is BaseVectorStore.delete_chunks:
            return None
        return self.delete_chunks([chunk_id]) == 1

    def update_chunk(self, chunk_id: str, text: str, metadata: dict) -> str:
        """Replace a chunk's text and metadata, returning the id it is now under.

        Stores that can rewrite a row in place override this and keep both the
        id and the chunk's position in :meth:`get_chunks`. This default works
        for any store but re-adds the chunk and deletes the old one, so the
        returned id differs and the chunk moves; callers holding the old id
        (graph links, for one) must follow the returned id.

        Args:
            chunk_id: Id of the chunk to replace.
            text: The chunk's new text.
            metadata: The chunk's complete new metadata.

        Returns:
            The id the updated chunk is stored under.

        Raises:
            RuntimeError: The old chunk could not be deleted. The new chunk is
                deleted again (best effort) so no duplicate is left behind.
        """
        new_chunk_id = self.add_chunk(text, metadata)
        delete_error: Optional[Exception] = None
        try:
            deleted = self.delete_chunk(chunk_id)
        except Exception as err:
            deleted, delete_error = False, err
        if deleted:
            return new_chunk_id
        try:
            self.delete_chunk(new_chunk_id)
        except Exception:
            logging.error(
                "Failed to roll back new chunk %s after old chunk %s could not be deleted",
                new_chunk_id,
                chunk_id,
                exc_info=True,
            )
        raise RuntimeError(f"Failed to delete old chunk {chunk_id} during update") from delete_error

    def clear_parent_text(self, chunk_ids: Iterable[str]) -> List[Tuple[str, str]]:
        """Remove stored parent windows from chunks without changing their text.

        Every shipped store overrides this to rewrite the metadata alone. This
        fallback, kept for custom stores, goes through :meth:`update_chunk`:
        it embeds each chunk again with the current model under a new id, so
        on a source indexed by another model it writes vectors of the wrong
        space. A chunk delete calls it, and a delete isn't refused on a model
        mismatch, so a custom store should override it too.

        Args:
            chunk_ids: IDs of chunks whose parent window should be removed.

        Returns:
            Pairs of ``(old_id, new_id)`` for stores whose fallback changes IDs.
        """
        wanted = {str(chunk_id) for chunk_id in chunk_ids}
        if not wanted:
            return []
        updated_ids: List[Tuple[str, str]] = []
        try:
            # Some adapters expose their live internal list. The fallback update
            # can delete and re-add rows, so always iterate a stable snapshot.
            chunks = list(self.get_chunks() or [])
            found = set()
            for chunk in chunks:
                chunk_id = str(chunk.get("doc_id") or "")
                metadata = dict(chunk.get("metadata") or {})
                if chunk_id not in wanted:
                    continue
                found.add(chunk_id)
                if not metadata.get("parent_text"):
                    continue
                metadata.pop("parent_text", None)
                new_id = self.update_chunk(chunk_id, chunk.get("text", ""), metadata)
                updated_ids.append((chunk_id, str(new_id)))
            missing = wanted - found
            if missing:
                raise RuntimeError(f"Chunks disappeared while clearing parent metadata: {sorted(missing)}")
        except Exception as err:
            raise ParentClearError(updated_ids, err) from err
        return updated_ids

    def update_chunks_metadata(self, updates: Dict[str, Dict[str, Any]]) -> int:
        """Replace several chunks' metadata, keeping their text.

        Stores that can rewrite metadata without embedding the text again
        override this; the default goes through :meth:`update_chunk`, which
        embeds each chunk's text again.

        Args:
            updates: ``{chunk id: complete new metadata}``.

        Returns:
            How many chunks were updated; ids this source doesn't hold are skipped.
        """
        if not updates:
            return 0
        texts = {str(chunk.get("doc_id")): chunk.get("text") or "" for chunk in self._scan_chunks()}
        updated = 0
        for chunk_id, metadata in updates.items():
            if str(chunk_id) not in texts:
                continue
            self.update_chunk(str(chunk_id), texts[str(chunk_id)], metadata)
            updated += 1
        return updated

    @classmethod
    def supports_staged_rebuild(cls) -> bool:
        """Whether a full rebuild can embed under another id and then replace this source's chunks at once.

        True for stores with the ``staged_rebuild`` capability that stage it
        under another id (they override :meth:`promote_staged`). FAISS has the
        capability without a staging id: its rebuild is a new index file,
        stored whole when it is done. The others are rebuilt in place: their
        old chunks are deleted when the rebuild starts.
        """
        return (
            "staged_rebuild" in cls.capabilities()
            and cls.promote_staged is not BaseVectorStore.promote_staged
        )

    def shares_catalog_transaction(self) -> bool:
        """Whether :meth:`promote_staged` can run the document catalog's writes inside its own swap.

        True only for a store whose chunks live in the database that holds
        ``source_documents`` (pgvector on the app's own database): a rebuild's
        document rows then become current in the transaction that swaps its
        index in (decision D39). Other stores swap first and the catalog is
        written right after.
        """
        return False

    def promote_staged(
        self, staging_id: str, expected: Optional[int] = None, in_swap: Optional[Callable[[Any], None]] = None,
    ) -> int:
        """Replace this source's chunks with the ones a rebuild embedded under ``staging_id``.

        Stores that can swap a staged index in override this (see
        :meth:`supports_staged_rebuild`); a reader never sees a half-built
        index. In one transaction (pgvector) a reader sees either the old
        chunks or the new ones, and a promote that fails keeps the old ones.
        Qdrant needs two calls: between them a search finds both sets, and
        when the second fails both stay until the source's next promote.

        Args:
            staging_id: The id the rebuild embedded under; its chunks move to this source.
            expected: How many chunks the rebuild embedded; when the staging id
                holds another number, nothing is changed.
            in_swap: Run with the store's database cursor inside the swap,
                before it commits; a failure rolls the swap back. Only for a
                store whose :meth:`shares_catalog_transaction` is true.

        Returns:
            The number of chunks moved in.

        Raises:
            StagedIndexIncomplete: The staging id holds another number of chunks than ``expected``;
                nothing has changed.
            NotImplementedError: The store cannot swap a staged index in.
        """
        raise NotImplementedError(f"{type(self).__name__} cannot swap in a staged index")

    def delete_chunks_by_source_path(self, path: str) -> int:
        """Delete every chunk whose ``metadata.source`` equals ``path``; returns how many were deleted.

        Raises:
            NotImplementedError: The store cannot list its chunks, so a failed
                listing is never a silent no-op.
        """
        ids = self.chunk_ids_by_source_paths([path])
        return self.delete_chunks(ids) if ids else 0

    def _chunk_ids_where(self, key: Callable[[dict], Any], paths: Iterable[str]) -> List[str]:
        """Ids of the chunks whose ``key(metadata)`` is one of ``paths``, in :meth:`_scan_chunks` order.

        Args:
            key: Reads the matched value from a chunk's metadata.
            paths: The values to match.

        Returns:
            The ids; none for no ``paths``, without listing the store.

        Raises:
            NotImplementedError: The store cannot list its chunks.
        """
        wanted = set(paths)
        if not wanted:
            return []
        return [str(chunk.get("doc_id")) for chunk in self._scan_chunks() if key(chunk.get("metadata") or {}) in wanted]

    def chunk_ids_by_source_paths(self, paths: Iterable[str], manual: bool = True) -> List[str]:
        """Ids of the chunks whose ``metadata.source`` is one of ``paths``.

        Args:
            paths: The ``source`` values to match.
            manual: False leaves out the chunks added by hand (D23).
        """
        if manual:
            return self._chunk_ids_where(lambda metadata: metadata.get("source"), paths)
        return self._chunk_ids_where(
            lambda metadata: None if is_manual_chunk(metadata) else metadata.get("source"), paths,
        )

    def count_chunks(self) -> int:
        """Count this index's stored rows, raising if the store cannot be read."""
        return len(self._scan_chunks())

    def has_expected_rows(self, texts: List[str]) -> bool:
        """Check the destination itself, accounting for stores that split long texts across rows."""
        return self.count_chunks() == self.rows_for(texts)

    def rows_for(self, texts: List[str]) -> int:
        """How many ids :meth:`add_texts` returns for ``texts``: one per row it writes.

        One per text here; a store that writes a long text as several rows
        (Milvus) overrides this, so a caller can tell a complete write from a
        short one.

        Args:
            texts: The texts about to be added.

        Returns:
            The number of rows, and so of ids, a complete write gives back.
        """
        return len(texts)

    def add_chunks(self, texts: List[str], metadatas: Optional[List[Dict[str, Any]]] = None) -> List[str]:
        """Add several chunks, all or none; stores that save per write override this to save once.

        Adds them one by one with :meth:`add_chunk`. If one fails, the ones
        already added are deleted again (best effort, logged when it falls
        short) and the error is raised, so a caller is never left holding
        chunks it has no ids for.

        Args:
            texts: The chunks' texts.
            metadatas: Their metadata, one dict per text; ``None`` for none.

        Returns:
            The new chunks' ids, in order.

        Raises:
            Exception: Whatever adding a chunk raised, after the rollback.
        """
        metadatas = list(metadatas) if metadatas is not None else [{} for _ in texts]
        ids: List[str] = []
        try:
            for text, metadata in zip(texts, metadatas):
                ids.append(self.add_chunk(text, metadata))
        except Exception:
            added = [chunk_id for chunk_id in ids if chunk_id is not None]
            if added:
                try:
                    deleted = self.delete_chunks(added)
                except Exception:  # noqa: BLE001 - the original error is the one to report
                    deleted = 0
                    logging.error("delete_chunks failed during the rollback", exc_info=True)
                if not isinstance(deleted, int) or deleted < len(added):
                    logging.error(
                        "Could not roll back the chunks added before a failure; they may stay stored: %s", added,
                    )
            raise
        return ids

    def chunk_ids_by_file_paths(self, paths: Iterable[str], manual: bool = True) -> List[str]:
        """Ids of the chunks whose ``metadata.file_path`` is one of ``paths``.

        For a page whose tree entry predates entries carrying the page's
        address: its chunks are found by the tree path they were stored under.
        A chunk from an ingest older still carries no ``file_path``; its tree
        entry was named by its ``key``, or without one by its ``title``, so
        those are matched for it (``legacy_path_key``).

        Args:
            paths: The tree paths to match.
            manual: False leaves out the chunks added by hand (D23).
        """
        if manual:
            return self._chunk_ids_where(legacy_path_key, paths)
        return self._chunk_ids_where(
            lambda metadata: None if is_manual_chunk(metadata) else legacy_path_key(metadata), paths,
        )

    def delete_chunks(self, chunk_ids: Iterable[str]) -> int:
        """Delete several chunks, returning how many went (a missing or failed id isn't counted).

        Stores that save per write override this to save once. A caller that
        must know every chunk is gone lists them again when the count is short.
        """
        deleted = 0
        for chunk_id in chunk_ids:
            if self.delete_chunk(chunk_id):
                deleted += 1
        return deleted

    def _scan_chunks(self) -> List[dict]:
        """Every chunk of this source, raising when the store cannot list them.

        ``get_chunks`` reads a store error as "no chunks" in several stores;
        a lookup must not, or a citation that is only unreachable would tell
        the reader its passage is gone. Stores that swallow errors in
        ``get_chunks`` override this with the unguarded listing.

        Returns:
            list[dict]: ``{"doc_id", "text", "metadata"}`` per chunk.

        Raises:
            NotImplementedError: The store has no ``get_chunks``.
        """
        chunks = self.get_chunks()
        if chunks is None:
            raise NotImplementedError(f"{type(self).__name__} cannot list its chunks")
        return chunks

    def index_totals(self) -> Tuple[int, int]:
        """How many chunks this source holds and the UTF-8 bytes of their text, raising when it can't list them.

        The default reads every chunk once through :meth:`_scan_chunks`; a store
        that can count where the chunks live overrides it.

        Returns:
            ``(chunk_count, byte_size)``.
        """
        chunks = self._scan_chunks()
        return len(chunks), sum(len((chunk.get("text") or "").encode("utf-8")) for chunk in chunks)

    def get_chunk_by_key(
        self, key: str, excerpt: Optional[str] = None, doc_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Return the chunk whose text hashes to ``key``, in document ``doc_id`` when one has it, or ``None``.

        ``key`` is a citation's ``chunk_key`` (the MD5 of the chunk text, see
        ``docsgpt.retriever.labels.chunk_key``) and ``doc_id`` its document
        (D26), so text two documents share (a footer, a licence) reopens the
        document the answer cited. A re-chunked source no longer has the key,
        so the same pass also looks for ``excerpt``, the start of the passage
        the answer saved. The cited document comes first: its copy of the key,
        then the chunk of it where the excerpt sits earliest (the one holding
        most of the passage, not the overlapping chunk before it), and only
        then the key in another document and the excerpt in another document.
        A citation saved before documents had ids matches the key anywhere,
        then the excerpt anywhere; among equals the first copy wins. Default
        implementation hashes every chunk in one pass of :meth:`_scan_chunks`;
        override with a query where the store can hash server-side.

        Args:
            key: The chunk key, 32 lowercase hex characters.
            excerpt: Text to fall back on, matched case-insensitively.
            doc_id: The citation's document id, when it has one.

        Returns:
            dict | None: ``{"doc_id", "text", "metadata"}`` for the chunk.

        Raises:
            NotImplementedError: The store cannot list its chunks.
        """
        from docsgpt.retriever.labels import chunk_key

        needle = (excerpt or "").strip().lower()
        other_key = None
        # (where the excerpt starts, chunk): the cited document's (or, without one, any), and another document's.
        own_excerpt: Optional[Tuple[int, dict]] = None
        other_excerpt: Optional[Tuple[int, dict]] = None
        for chunk in self._scan_chunks():
            text = chunk.get("text") or ""
            own = not doc_id or (chunk.get("metadata") or {}).get("doc_id") == doc_id
            if chunk_key(text) == key:
                if own:
                    return _chunk_row(chunk)
                other_key = other_key or chunk
            at = text.lower().find(needle) if needle else -1
            if at < 0:
                continue
            if own and (own_excerpt is None or at < own_excerpt[0]):
                own_excerpt = (at, chunk)
            elif not own and (other_excerpt is None or at < other_excerpt[0]):
                other_excerpt = (at, chunk)
        found = own_excerpt[1] if own_excerpt else other_key or (other_excerpt[1] if other_excerpt else None)
        return _chunk_row(found) if found else None

    def cited_text_intact(self, key: str, excerpt: str, chunk: dict) -> bool:
        """Whether the text a citation hashed to ``key`` is still in ``chunk``'s document, word for word.

        For a chunk :meth:`get_chunk_by_key` found by the excerpt: the source
        was cut into chunks again (an edit earlier in the document, a new
        chunk size, another parser), so no chunk hashes to the key, but the
        cited text may be unchanged and only split differently. See
        :func:`cited_text_in`. The default reads the document's chunks through
        :meth:`_document_chunks`.

        Args:
            key: The citation's chunk key.
            excerpt: The start of the cited text, as the answer saved it.
            chunk: The chunk the excerpt was found in.

        Returns:
            bool: ``True`` only when some run of the document's text starting
            at the excerpt hashes to ``key`` and ``chunk``, from where the
            excerpt starts in it, agrees with that text as far as both go: a
            copy of the opening words elsewhere vouches for no other chunk.

        Raises:
            NotImplementedError: The store cannot list its chunks.
        """
        cited = cited_text_in(key, excerpt, self._document_chunks(chunk))
        if cited is None:
            return False
        text = chunk.get("text") or ""
        found = re.compile(re.escape((excerpt or "").strip()), re.IGNORECASE).search(text)
        if found is None:
            return False
        # The cited text may start with whitespace the excerpt trimmed; the chunk
        # may end before it (the rest is in the next chunk) or run on past it.
        shown, cited = text[found.start():], cited.lstrip()
        common = min(len(shown), len(cited))
        return shown[:common] == cited[:common]

    def _document_chunks(self, chunk: dict) -> List[dict]:
        """The chunks of ``chunk``'s document: those with its ``doc_id``, else its ``source``; else ``chunk`` alone.

        The default filters :meth:`_scan_chunks`; a store that can filter by
        metadata where the chunks live overrides it.

        Args:
            chunk: A ``{"doc_id", "text", "metadata"}`` row.

        Returns:
            list[dict]: The document's chunks, in any order.
        """
        field, value = document_field_of(chunk)
        if not field:
            return [chunk]
        return [c for c in self._scan_chunks() if (c.get("metadata") or {}).get(field) == value]

    def chunks_of_documents(self, doc_keys: Iterable[str], limit: int = 5000) -> List[dict]:
        """The chunks of several documents, each named by its ``doc_id`` (else its ``source``), in document order.

        The default filters :meth:`_scan_chunks`; a store that can filter
        where the chunks live overrides it.

        Args:
            doc_keys: The documents' keys (``docsgpt.vectorstore.lexical.document_key``).
            limit: Most chunks returned.

        Returns:
            list[dict]: ``{"doc_id", "text", "metadata"}`` rows.
        """
        from docsgpt.vectorstore.lexical import document_key

        wanted = {str(key) for key in doc_keys if key}
        if not wanted:
            return []
        rows = [chunk for chunk in self._scan_chunks() if document_key(chunk.get("metadata") or {}) in wanted]

        def document_order(chunk: dict) -> Tuple[int, float, int, int, str]:
            # The chunk's ordinal where it has one, then its id: numeric ids by value, any other id
            # (a UUID, an ObjectId) after them as text, so a document's start is read before the limit.
            ordinal = (chunk.get("metadata") or {}).get("ordinal")
            placed = isinstance(ordinal, (int, float)) and not isinstance(ordinal, bool)
            chunk_id = str(chunk.get("doc_id", ""))
            numeric = chunk_id.isdigit()
            return (0 if placed else 1, ordinal if placed else 0, 0 if numeric else 1, int(chunk_id) if numeric else 0,
                    "" if numeric else chunk_id)

        return sorted(rows, key=document_order)[:limit]

    def lexical_status(self) -> Any:
        """How far the source's word-rarity index is written (``lexical_index`` stores only)."""
        raise NotImplementedError(f"{type(self).__name__} keeps no lexical index")

    def is_azure_configured(self):
        """Kept for compatibility; delegates to the module-level check."""
        return _azure_configured()

    def _get_embeddings(self, embeddings_name, embeddings_key=None):
        """Resolve embeddings for this store; see :func:`get_embeddings`."""
        return get_embeddings(embeddings_name, embeddings_key)


def _chunk_row(chunk: dict) -> dict:
    """The ``{"doc_id", "text", "metadata"}`` shape a chunk lookup returns."""
    return {
        "doc_id": str(chunk.get("doc_id", "")),
        "text": chunk.get("text", ""),
        "metadata": chunk.get("metadata") or {},
    }


# The longest cited text :func:`cited_text_in` tries: a 4,096-token chunk (the
# cap) at over twelve characters a token.
_CITED_TEXT_MAX_CHARS = 50_000
# How many places the excerpt starts at, and how much whitespace before each
# (a chunk can start with the space or line break the saved excerpt trims), it tries.
_CITED_TEXT_STARTS_MAX = 5
_CITED_TEXT_LEAD_MAX = 8


def document_field_of(chunk: dict) -> Tuple[Optional[str], Any]:
    """The metadata field and value that name ``chunk``'s document: ``doc_id``, else ``source``; ``(None, None)``."""
    metadata = chunk.get("metadata") or {}
    for field in ("doc_id", "source"):
        value = metadata.get(field)
        if isinstance(value, str) and value:
            return field, value
    return None, None


def _document_runs(chunks: Iterable[dict]) -> List[str]:
    """A document's text as its chunks join it: one string per unbroken stretch.

    A chunk whose ``char_start``/``char_end`` is its own text's range in the
    document is laid at that range, in ``ordinal`` order; the next one extends
    the stretch when it starts inside or right at its end and agrees with the
    text they overlap on (a chunk overlap). Anything else starts a new stretch:
    a gap, a range that disagrees, and every chunk without a range, which is
    a stretch of its own.

    Args:
        chunks: The document's ``{"text", "metadata"}`` rows.

    Returns:
        list[str]: The stretches.
    """
    placed: List[Tuple[int, int, str]] = []
    runs: List[str] = []
    for chunk in chunks:
        text = chunk.get("text") or ""
        metadata = chunk.get("metadata") or {}
        start, end, ordinal = metadata.get("char_start"), metadata.get("char_end"), metadata.get("ordinal")
        if all(isinstance(n, int) and not isinstance(n, bool) for n in (start, end)) and end - start == len(text):
            placed.append((ordinal if isinstance(ordinal, int) else -1, start, text))
        elif text:
            runs.append(text)
    run_start, run = 0, None
    for _, start, text in sorted(placed, key=lambda item: item[:2]):
        if run is not None and run_start <= start <= run_start + len(run):
            seam = run_start + len(run) - start
            if run[start - run_start:start - run_start + len(text)] == text[:seam]:
                run += text[seam:]
                continue
        if run:
            runs.append(run)
        run_start, run = start, text
    if run:
        runs.append(run)
    return runs


def cited_text_in(key: str, excerpt: str, chunks: Iterable[dict]) -> Optional[str]:
    """The run of the document's text that starts at ``excerpt`` and hashes to the citation's ``key``, if any.

    A citation saves only its chunk's key (the MD5 of the whole text) and the
    start of the text: finding the excerpt says the opening words are still
    there, not the rest. This checks the rest: from each place the excerpt
    starts in the stretches :func:`_document_runs` joins (and from the
    whitespace just before it), it hashes every longer run, so a match is the
    cited text, word for word, now cut into chunks differently. Text the
    chunker did not cut from one range of the document (a header repeated on
    each chunk, a chunk added by hand) can't be confirmed this way.

    Args:
        key: The citation's chunk key, 32 lowercase hex characters.
        excerpt: The start of the cited text, matched case-insensitively.
        chunks: The document's chunks.

    Returns:
        str | None: The cited text when it is there unchanged, else ``None``.
    """
    excerpt = (excerpt or "").strip()
    try:
        target = bytes.fromhex(key)
    except ValueError:
        return None
    if not excerpt:
        return None
    pattern = re.compile(re.escape(excerpt), re.IGNORECASE)
    tried = 0
    for run in _document_runs(chunks):
        for found in pattern.finditer(run):
            if tried >= _CITED_TEXT_STARTS_MAX:
                return None
            tried += 1
            first = found.start()
            while first > 0 and found.start() - first < _CITED_TEXT_LEAD_MAX and run[first - 1].isspace():
                first -= 1
            for begin in range(first, found.start() + 1):
                digest = hashlib.md5(usedforsecurity=False)
                for end, char in enumerate(run[begin:begin + _CITED_TEXT_MAX_CHARS], start=begin + 1):
                    digest.update(char.encode())
                    if digest.copy().digest() == target:
                        return run[begin:end]
    return None
