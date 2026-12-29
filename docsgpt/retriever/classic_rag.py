import contextvars
import logging
import threading
from typing import Any, Dict, List, Optional, Tuple

from docsgpt.core.settings import settings
from docsgpt.tracing.retrieval import (
    describe_documents,
    start_retrieval_span,
    start_source_search_span,
)
from docsgpt.llm.llm_creator import LLMCreator
from docsgpt.retriever.base import (
    BaseRetriever, SearchOutcome, budget_text, expand_to_parent, parent_dedupe_key,
)
from docsgpt.retriever.fanout import fetch_per_source, max_parallel_sources
from docsgpt.retriever.filters import (
    FILTERED_SEARCH, POST_FILTER_MAX, POST_FILTER_WIDEN, FilterScope, filter_scope, keep_hits, store_capabilities,
)
from docsgpt.retriever.labels import document_id_of, labels_from_metadata
from docsgpt.retriever.name_lookup import lead_with_name_hits, search_named_documents
from docsgpt.utils import num_tokens_from_string
from docsgpt.vectorstore.vector_creator import VectorCreator

logger = logging.getLogger(__name__)

#: Characters of the previous question a joined follow-up carries (``rephrase_with: previous_question``).
PREVIOUS_QUESTION_CHARS = 300


def _max_parallel_sources(n_sources: int) -> int:
    """Worker count for the per-source fan-out, bounded by the source count."""
    return max_parallel_sources(n_sources, settings)


class ClassicRAG(BaseRetriever):
    # The group's real top-k, set by the Dispatcher when it inflates ``chunks``
    # for a prescreen fetch. None → ``chunks`` is already the top-k.
    base_chunks = None
    # Set by the Dispatcher when a rerank stage chooses from a wider pool: the
    # pool size and its token budget. Every candidate is then tagged ``_base``,
    # True for the docs this retrieval returns without the pool. None → no pool.
    candidate_k = None
    candidate_tokens = None

    def __init__(
        self,
        source,
        chat_history=None,
        prompt="",
        chunks=6,
        doc_token_limit=50000,
        model_id=None,
        user_api_key=None,
        agent_id=None,
        llm_name=None,
        api_key=None,
        decoded_token=None,
        model_user_id=None,
        defer_rephrase=False,
        request_id=None,
        include_scores=False,
    ):
        self.include_scores = include_scores
        self.original_question = source.get("question", "")
        self.chat_history = chat_history if chat_history is not None else []
        self.prompt = prompt
        if isinstance(chunks, str):
            try:
                self.chunks = int(chunks)
            except ValueError:
                logger.warning(
                    f"Invalid chunks value '{chunks}', using default value 6"
                )
                self.chunks = 6
        else:
            self.chunks = chunks
        user_id = decoded_token.get("sub") if decoded_token else "default"
        logger.info(
            f"ClassicRAG initialized with chunks={self.chunks}, user_id={user_id}, "
            f"sources={'active_docs' in source and source['active_docs'] is not None}"
        )
        self.model_id = model_id
        self.model_user_id = model_user_id
        self.doc_token_limit = doc_token_limit
        self.user_api_key = user_api_key
        self.agent_id = agent_id
        self.llm_name = llm_name
        self.api_key = api_key
        # A first turn, an internal search or a retrieval test can run without any chat model.
        self.llm = None
        self.decoded_token = decoded_token
        self.request_id = request_id

        if "active_docs" in source and source["active_docs"] is not None:
            if isinstance(source["active_docs"], list):
                self.vectorstores = source["active_docs"]
            else:
                self.vectorstores = [source["active_docs"]]
        else:
            self.vectorstores = []
        # Per-source retrieval overrides ({doc_id: RetrievalConfig}); set by the
        # Dispatcher. Empty → global behaviour, byte-identical to today.
        self.per_source_retrieval = {}
        # Every source's retrieval config, overridden or not ({doc_id: RetrievalConfig}),
        # for the options only a subclass reads (the hybrid retriever's excerpts
        # and file list). Set by the Dispatcher; empty → each option's default.
        self.source_retrievals = {}
        # Rephrased query is computed lazily when deferred, and by every
        # ``search(query)``, so sources that don't use it (``question_for``)
        # skip the LLM side-call entirely.
        self._rephrased_question = None
        # The follow-up behind its previous question, when a source searches with that.
        self._joined_question = None
        if defer_rephrase:
            self.question = self.original_question
        else:
            self.question = self._rephrase_query()
            self._rephrased_question = self.question
        self._validate_vectorstore_config()

    @property
    def search_query(self) -> str:
        """The query this retrieval searched with: the rephrase or the joined question a source used, else the message."""
        return self._rephrased_question or self._joined_question or self.original_question

    def _get_rephrased_question(self) -> str:
        """Return the rephrased query, computing it once and caching it."""
        if self._rephrased_question is None:
            self._rephrased_question = self._rephrase_query()
            self.question = self._rephrased_question
        return self._rephrased_question

    def reset_question(self, query: str) -> None:
        """Take ``query`` as the message to search for.

        The rephrase is left to the sources that ask for it (``question_for``),
        so a retrieval whose sources all skip it makes no model call.
        """
        self.original_question = query
        self.question = query
        self._rephrased_question = None
        self._joined_question = None

    def _get_joined_question(self) -> str:
        """The follow-up with the previous question in front of it; the message as typed when there is none."""
        if self._joined_question is None:
            previous = self.chat_history[-1] if self.chat_history else None
            prompt = previous.get("prompt") if isinstance(previous, dict) else None
            prompt = prompt.strip()[:PREVIOUS_QUESTION_CHARS] if isinstance(prompt, str) else ""
            self._joined_question = f"{prompt} {self.original_question}" if prompt else self.original_question
        return self._joined_question

    def question_for(self, retrieval: Optional[Any]) -> str:
        """The query a source is searched with, by its ``rephrase_query`` and ``rephrase_with``.

        Only a source that asks for the model's rewrite makes the model call,
        and all of them share one.

        Args:
            retrieval: The source's retrieval config, or None for one at the defaults.

        Returns:
            str: The rewrite, the joined question or the message as typed.
        """
        follow_up = retrieval.follow_up if retrieval is not None else "model"
        if follow_up == "as_typed":
            return self.original_question
        if follow_up == "previous_question":
            return self._get_joined_question()
        return self._get_rephrased_question()

    def _validate_vectorstore_config(self):
        """Validate vectorstore IDs and remove any empty/invalid entries"""
        if not self.vectorstores:
            logger.warning("No vectorstores configured for retrieval")
            return
        invalid_ids = [
            vs_id for vs_id in self.vectorstores if not vs_id or not vs_id.strip()
        ]
        if invalid_ids:
            logger.warning(f"Found invalid vectorstore IDs: {invalid_ids}")
            self.vectorstores = [
                vs_id for vs_id in self.vectorstores if vs_id and vs_id.strip()
            ]

    def _rephrase_query(self) -> str:
        """Rewrite a follow-up with the selected model only when there is history to use.

        Returns:
            The standalone search query, or the original when no rephrase is possible.
        """
        if (
            not self.original_question
            or not self.chat_history
            or not self.model_id
            or self.chunks == 0
            or not self.vectorstores
        ):
            return self.original_question
        prompt = (
            "Given the following conversation history:\n"
            f"{self.chat_history}\n\n"
            "Rephrase the following user question to be a standalone search query "
            "that captures all relevant context from the conversation. "
            "Keep every name, number, model or product code exactly as written, "
            'and when the question refers to one from the conversation ("it", "this model"), '
            "put that name or code in the query:\n"
        )

        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": self.original_question},
        ]

        try:
            if self.llm is None:
                self.llm = LLMCreator.create_llm(
                    self.llm_name,
                    api_key=self.api_key,
                    user_api_key=self.user_api_key,
                    decoded_token=self.decoded_token,
                    model_id=self.model_id,
                    agent_id=self.agent_id,
                    model_user_id=self.model_user_id,
                    stateless=True,
                )
                self.llm._token_usage_source = "rag_condense"
                self.llm._request_id = self.request_id
            # Send the upstream name resolved from the owner's registry id.
            rephrased_query = self.llm.gen(
                model=getattr(self.llm, "model_id", None) or self.model_id,
                messages=messages,
            )
            logger.debug(f"Rephrased query: {rephrased_query}")
            return rephrased_query if rephrased_query else self.original_question
        except Exception as e:
            logger.error(f"Error rephrasing query: {e}", exc_info=True)
            return self.original_question

    def _fetch_candidates(
        self,
        docsearch,
        question: str,
        src_k: int,
        score_threshold: Optional[float],
        query_vector: Optional[List[float]] = None,
        candidate_k: Optional[int] = None,
        scope: Optional[FilterScope] = None,
    ):
        """Fetch candidate hits for one vector store (vector search).

        Returns plain hits, or ``(hit, score)`` pairs when ``include_scores`` is
        set. Subclasses override this to change candidate sourcing (e.g. RRF
        fusion) while inheriting the surrounding per-source resolution and
        budgeting.

        Args:
            query_vector: Query embedding computed once for the whole
                retrieval. Forwarded so the store skips embedding the query
                again; stores that don't support it ignore the kwarg.
            candidate_k: The source's share of a rerank pool, passed only when
                there is one; the fetch is raised to it.
            scope: How this source applies the search's document filter (D28):
                the store's own ``doc_ids=`` when it filters in the search,
                else a wider fetch filtered here.
        """
        # ``score_threshold`` is honoured where the store reports cosine
        # similarity (pgvector, milvus, qdrant on ``Cosine``, a faiss index of
        # unit vectors) and ignored by the others (native-score elasticsearch
        # and mongodb). The candidate count is clamped to a ceiling to bound
        # memory/latency.
        k = min(max(src_k * 2, 20, candidate_k or 0), 500)
        search_kwargs = {"k": k}
        if score_threshold is not None:
            search_kwargs["score_threshold"] = score_threshold
        if query_vector is not None:
            search_kwargs["query_vector"] = query_vector
        post_filter = self._apply_scope(scope, search_kwargs)
        if self.include_scores:
            hits = docsearch.search_with_scores(question, **search_kwargs)
        else:
            hits = docsearch.search(question, **search_kwargs)
        return keep_hits(hits, scope) if post_filter else hits

    @staticmethod
    def _apply_scope(scope: Optional[FilterScope], search_kwargs: Dict[str, Any]) -> bool:
        """Put a document filter into a store search's kwargs; True when the hits must be filtered after.

        A store that filters in the search gets ``doc_ids``; otherwise the
        fetch is widened (``POST_FILTER_WIDEN``, at most ``POST_FILTER_MAX``)
        so enough of the source survives the filter.

        Args:
            scope: The source's filter scope, or None.
            search_kwargs: The search's kwargs, ``k`` included; changed in place.

        Returns:
            bool: Whether the caller filters the hits (``keep_hits``).
        """
        if scope is None:
            return False
        if scope.in_store:
            search_kwargs["doc_ids"] = scope.doc_ids
            return False
        search_kwargs["k"] = min(search_kwargs["k"] * POST_FILTER_WIDEN, POST_FILTER_MAX)
        return True

    def _score_kind(self, docsearch):
        """Label for the scores ``_fetch_candidates`` attaches (None if unscored)."""
        return getattr(docsearch, "score_kind", None)

    def _resolve_source(
        self, vectorstore_id: str, chunks_per_source: int
    ) -> Dict[str, Any]:
        """Resolve one source's fetch parameters (top-k, threshold, query).

        Per-source overrides come from the Dispatcher; absent, the source gets
        the global behaviour — byte-identical to the pre-override path.
        """
        src_cfg = self.per_source_retrieval.get(vectorstore_id)
        if src_cfg is None:
            # No per-source override → the effective rephrase_query defaults to
            # True, so use the (lazily-cached) rephrased question. In the
            # non-deferred path the cache is already populated.
            return {
                "id": vectorstore_id,
                "src_k": chunks_per_source,
                "score_threshold": None,
                "question": self.question_for(None),
            }
        src_k = max(1, int(src_cfg.chunks))
        # Prescreen fetches a larger candidate set up front; the Dispatcher's
        # prescreen stage trims back to max_keep afterwards. Raise the fetch
        # size to candidate_k here.
        ps_cfg = (
            src_cfg.prescreen_config() if hasattr(src_cfg, "prescreen_config") else None
        )
        if ps_cfg is not None:
            src_k = max(src_k, int(ps_cfg.candidate_k))
        return {
            "id": vectorstore_id,
            "src_k": src_k,
            "score_threshold": src_cfg.score_threshold,
            "question": self.question_for(src_cfg),
        }

    def _plan_sources(self, chunks_per_source: int) -> List[Dict[str, Any]]:
        """Resolve every source's fetch parameters, in source order.

        Runs on the calling thread: the lazy rephrase behind it is an LLM
        side-call that must happen once, not once per worker.
        """
        plans = []
        for vectorstore_id in self.vectorstores:
            if not vectorstore_id:
                continue
            try:
                plans.append(self._resolve_source(vectorstore_id, chunks_per_source))
            except Exception as e:
                logger.error(
                    f"Error searching vectorstore {vectorstore_id}: {e}", exc_info=True
                )
        return plans

    def _search_source(
        self,
        plan: Dict[str, Any],
        docsearch=None,
        query_vector: Optional[List[float]] = None,
    ) -> Optional[Tuple[Any, Optional[str]]]:
        """Search one source, returning ``(candidates, score_kind)``.

        Builds the vector store when not supplied, so each worker thread owns
        its own store instance (and therefore its own DB connection). Errors are
        logged and reported as ``None`` so one bad source cannot take the rest
        of the retrieval down with it.
        """
        span = start_source_search_span(
            plan["id"],
            top_k=plan["src_k"],
            **{
                "docsgpt.vector_store": settings.VECTOR_STORE,
                "docsgpt.retriever": type(self).__name__,
                "docsgpt.shared_query_vector": query_vector is not None,
            },
        )
        try:
            if docsearch is None:
                docsearch = VectorCreator.create_vectorstore(
                    settings.VECTOR_STORE, plan["id"], settings.EMBEDDINGS_KEY
                )
            pool = {"candidate_k": plan["candidate_k"]} if plan.get("candidate_k") else {}
            capabilities = store_capabilities(docsearch)
            scope = filter_scope(self.document_filter, plan["id"], capabilities)
            if scope is not None:
                pool["scope"] = scope
                if scope.too_broad:
                    self.__dict__.setdefault("_filter_too_broad", []).append(plan["id"])
                elif not scope.in_store:
                    self.__dict__.setdefault("_filtered_after", []).append(plan["id"])
                if scope.documents is not None:
                    self.__dict__.setdefault("_filter_documents", {})[plan["id"]] = scope.documents
            # A name that matches too many documents picks none (D46): the source is not searched.
            if scope is not None and (scope.empty or scope.too_broad):
                docs_temp = []
            else:
                docs_temp = self._source_candidates(docsearch, plan, query_vector, pool, capabilities)
            score_kind = self._score_kind(docsearch) if self.include_scores else None
            try:
                candidates = len(docs_temp)
            except TypeError:
                candidates = None
            span.end(attributes={"docsgpt.candidate_count": candidates})
            return docs_temp, score_kind
        except Exception as e:
            span.end(error=e)
            logger.error(
                f"Error searching vectorstore {plan['id']}: {e}", exc_info=True
            )
            return None

    def _source_candidates(
        self,
        docsearch: Any,
        plan: Dict[str, Any],
        query_vector: Optional[List[float]],
        pool: Dict[str, Any],
        capabilities: Any,
    ) -> Any:
        """One source's ranked candidates: its search, led by the documents the question names (D48).

        A subclass that ranks another way overrides this; ``plan`` is where it
        leaves what its ranking found for :meth:`_extra_entries`.

        Args:
            docsearch: The source's store.
            plan: The source's plan (``_resolve_source``).
            query_vector: The retrieval's query embedding, if any.
            pool: ``candidate_k`` and ``scope`` when set, for ``_fetch_candidates``.
            capabilities: What the store declares.

        Returns:
            The hits, as ``_fetch_candidates`` returns them.
        """
        docs_temp = self._fetch_candidates(
            docsearch,
            plan["question"],
            plan["src_k"],
            plan["score_threshold"],
            query_vector=query_vector,
            **pool,
        )
        # A search that a filter already narrows is left alone (D48).
        if pool.get("scope") is None and FILTERED_SEARCH in capabilities:
            name_hits = self._name_hits(docsearch, plan, query_vector)
            docs_temp, plan["name_hits"] = lead_with_name_hits(name_hits, docs_temp, plan["src_k"])
        return docs_temp

    def _extra_entries(
        self, plans: List[Dict[str, Any]], docs: List[Dict[str, Any]], token_room: int,
    ) -> List[Dict[str, Any]]:
        """Entries added after the selected chunks, within ``token_room`` tokens; none here.

        The hybrid retriever adds excerpt windows and a file list
        (``HybridRetriever._extra_entries``). Entries carry a ``kind``
        (``excerpt`` or ``catalogue``) so the stages after the retrieval pass
        them through.

        Args:
            plans: The searched sources' plans.
            docs: The selected entries.
            token_room: Tokens left of the retrieval's budget.

        Returns:
            list: The entries to append.
        """
        return []

    def _release_plans(self, plans: List[Dict[str, Any]]) -> None:
        """Close the stores a ranking kept in its plan (``plan["_store"]``) once the retrieval is done with them.

        Args:
            plans: The retrieval's plans.
        """
        for plan in plans:
            plan.pop("hydrate", None)
            store = plan.pop("_store", None)
            close = getattr(store, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    logger.debug("closing the store of %s failed", plan.get("id"), exc_info=True)

    def _prefetch_labels_beside(self, source_ids: List[str]) -> Optional[threading.Thread]:
        """Look the sources' labels up on a thread of its own while the caller searches them.

        The lookup reads the app database only, so it runs on a thread of its
        own rather than one of the vector store's helper threads, which are
        kept for reads that hold a vector connection. Its errors are logged by
        ``prefetch``, which never raises.

        Args:
            source_ids: The sources about to be searched.

        Returns:
            threading.Thread | None: The running lookup, for the caller to join.
        """
        if not source_ids:
            return None
        context = contextvars.copy_context()
        thread = threading.Thread(
            target=context.run, args=(self._connector_labels.prefetch, list(source_ids)),
            name="rag-labels", daemon=True,
        )
        thread.start()
        return thread

    def _name_hits(self, docsearch, plan: Dict[str, Any], query_vector: Optional[List[float]]) -> List[Any]:
        """The hits of the documents the question names by a code (D48, automatic name lookup).

        The caller has checked that the search has no document filter and that
        the store filters in its search; :func:`search_named_documents` decides
        the rest, reading the source query, then the question as asked.

        Args:
            docsearch: The source's store.
            plan: The source's plan (``_resolve_source``).
            query_vector: The retrieval's query embedding, if any.

        Returns:
            list: The named documents' hits, best first, as ``_fetch_candidates``
            returns them; empty when the lookup does not apply or names nothing.
        """

        def fetch(ids: frozenset) -> Any:
            scope = FilterScope(ids, True, lambda metadata: document_id_of(metadata) in ids, complete=True)
            return self._fetch_candidates(
                docsearch, plan["question"], plan["src_k"], plan["score_threshold"],
                query_vector=query_vector, scope=scope,
            )

        return search_named_documents(plan["id"], (plan["question"], self.original_question), fetch)

    def _fetch_all(
        self, plans: List[Dict[str, Any]]
    ) -> List[Optional[Tuple[Any, Optional[str]]]]:
        """Fetch every source's candidates, one embedding and one fan-out.

        Shares :func:`~docsgpt.retriever.fanout.fetch_per_source` with the
        search service so both paths order, embed and degrade identically.
        """
        return fetch_per_source(
            plans,
            lambda plan: VectorCreator.create_vectorstore(
                settings.VECTOR_STORE, plan["id"], settings.EMBEDDINGS_KEY
            ),
            self._search_source,
            lambda plan: plan["question"],
            label_of=lambda plan: plan["id"],
            workers_for=_max_parallel_sources,
        )

    def _get_data(self):
        # Sources whose document filter runs after the search (``last_filter_after``).
        self._filtered_after: List[str] = []
        self.last_filter_after = ()
        # How many documents the filter resolved to, per source whose catalog
        # is complete (``last_filter_documents``), and the sources skipped
        # because its name is too broad (``last_filter_too_broad``).
        self._filter_documents: Dict[str, int] = {}
        self.last_filter_documents = {}
        self._filter_too_broad: List[str] = []
        self.last_filter_too_broad = ()
        if self.chunks == 0 or not self.vectorstores:
            logger.info(
                f"ClassicRAG._get_data: Skipping retrieval - chunks={self.chunks}, "
                f"vectorstores_count={len(self.vectorstores) if self.vectorstores else 0}"
            )
            self.last_outcome = SearchOutcome()
            return []

        all_docs = []
        # Tracks parent windows already added so sibling children produced by the
        # parent_child chunking strategy don't repeat the same passage N times.
        seen_parents: set = set()
        # The Dispatcher inflates ``chunks`` to a prescreen source's candidate_k
        # so the fetch is large enough for the screening stage. That inflated
        # number must not become the top-k of the *other* sources in the group,
        # so the fallback splits the group's real top-k (``base_chunks``) when
        # the Dispatcher supplied one.
        base_chunks = self.base_chunks if self.base_chunks is not None else self.chunks
        chunks_per_source = max(1, base_chunks // len(self.vectorstores))
        token_budget = max(int(self.doc_token_limit * 0.9), 100)
        cumulative_tokens = 0
        # A rerank pool runs a second selection beside the usual one, with its
        # own size and budget: a doc joins if either takes it, and ``_base``
        # says whether the usual one did, so the stage can fall back to exactly
        # that. Without a pool only the usual selection runs, as it always has.
        pooled = self.candidate_k is not None
        pool_budget = max(int(max(self.doc_token_limit, self.candidate_tokens or 0) * 0.9), 100)
        pool_tokens = 0

        # Resolve every source, then fetch them all (one query embedding, one
        # bounded fan-out). The merge below stays serial and in source order, so
        # dedupe/budget/trim semantics are exactly what they were.
        plans = self._plan_sources(chunks_per_source)
        if pooled:
            share = max(1, self.candidate_k // len(self.vectorstores))
            for plan in plans:
                plan["candidate_k"] = max(plan["src_k"], share)
        # The labels need only the source ids, so they are looked up while the sources are searched.
        labels = self._prefetch_labels_beside([plan["id"] for plan in plans]) if plans else None
        results = self._fetch_all(plans) if plans else []
        if labels is not None:
            labels.join()
        # A source whose plan, store, query embedding or search failed (each
        # already logged) contributes nothing, exactly like one that matched
        # nothing; recorded so the answer can tell the two apart.
        planned = {plan["id"] for plan in plans}
        failed = [vs_id for vs_id in self.vectorstores if vs_id and vs_id not in planned]
        failed += [plan["id"] for plan, result in zip(plans, results) if result is None]
        # Sources whose hits failed to read mid-merge: given back whole, as a source whose search failed.
        dropped = set()

        for plan, result in zip(plans, results):
            if result is None:
                continue
            vectorstore_id = plan["id"]
            src_k = plan["src_k"]
            pool_k = plan.get("candidate_k", 0)
            docs_temp, score_kind = result
            # The leading hits of the documents the question names (D48), marked ``name_match`` below.
            name_hits = plan.get("name_hits", 0)
            # Hits ranked without their text are read in full before they are used (``HybridRetriever``).
            hydrate = plan.get("hydrate")
            # A source whose hits fail to read after some are taken gives back what it took: all of a
            # source's entries or none, as when its search fails.
            taken = (len(all_docs), cumulative_tokens, pool_tokens, set(seen_parents)) if hydrate else None
            try:
                # ``_fetch_candidates`` over-fetches (k >= 20) so a prescreen
                # stage has candidates to filter; trim back to src_k so
                # ``chunks`` is the final top-k it claims to be. With
                # prescreen on, src_k is already raised to candidate_k above,
                # so the stage still sees its full candidate set.
                kept = 0
                pool_kept = 0

                for position, doc in enumerate(docs_temp):
                    in_selection = kept < src_k and cumulative_tokens < token_budget
                    in_pool = pooled and pool_kept < pool_k and pool_tokens < pool_budget
                    if not in_selection and not in_pool:
                        break
                    if hydrate is not None:
                        doc = hydrate(position)
                        if doc is None:
                            continue

                    score = None
                    if isinstance(doc, tuple):
                        doc, score = doc

                    if hasattr(doc, "page_content") and hasattr(doc, "metadata"):
                        page_content = doc.page_content
                        metadata = doc.metadata
                    else:
                        page_content = doc.get("text", doc.get("page_content", ""))
                        metadata = doc.get("metadata", {})

                    # Parent-child expansion: substitute the larger parent window
                    # for the narrow child chunk that was embedded, so the LLM
                    # receives richer context.  For every other chunking strategy
                    # expand_to_parent is a no-op (no "parent_text" key → returns
                    # page_content unchanged).
                    effective_text = expand_to_parent(metadata, page_content)

                    # Deduplication: sibling children of the same parent window
                    # all expand to identical text.  Keep only the first (highest-
                    # ranked) one and skip the rest to avoid sending the same
                    # passage multiple times.
                    parent_key = parent_dedupe_key(metadata, page_content, vectorstore_id)
                    if parent_key is not None and parent_key in seen_parents:
                        continue

                    labels = labels_from_metadata(metadata, page_content, vectorstore_id)
                    attribution = self._connector_labels.for_source(vectorstore_id, metadata)

                    doc_tokens = num_tokens_from_string(
                        budget_text(labels["filename"], effective_text, attribution.get("source_name"))
                    )

                    selected = in_selection and cumulative_tokens + doc_tokens < token_budget
                    if selected or (in_pool and pool_tokens + doc_tokens < pool_budget):
                        if parent_key is not None:
                            seen_parents.add(parent_key)
                        entry = {
                            "text": effective_text,
                            **labels,
                            **attribution,
                        }
                        if effective_text != page_content:
                            entry["matched_text"] = page_content
                        if position < name_hits:
                            entry["name_match"] = True
                        if self.include_scores:
                            entry["score"] = score
                            entry["score_kind"] = score_kind
                        if pooled:
                            entry["_base"] = selected
                            pool_tokens += doc_tokens
                            pool_kept += 1
                        all_docs.append(entry)
                        if selected:
                            cumulative_tokens += doc_tokens
                            kept += 1

                if cumulative_tokens >= token_budget and not (pooled and pool_tokens < pool_budget):
                    break

            except Exception as e:
                logger.error(
                    f"Error searching vectorstore {vectorstore_id}: {e}",
                    exc_info=True,
                )
                if taken is not None:
                    del all_docs[taken[0]:]
                    cumulative_tokens, pool_tokens = taken[1], taken[2]
                    seen_parents.clear()
                    seen_parents.update(taken[3])
                    dropped.add(vectorstore_id)
                failed.append(vectorstore_id)
                continue

        # ``chunks_per_source`` has a floor of 1 so no attached source is
        # starved, which means N sources always yield at least N documents —
        # ``chunks=6`` across 8 sources returned 8, though ``chunks`` is
        # documented as a top-k. Bound the overshoot to exactly that floor so
        # attaching more sources can no longer inflate the result without limit.
        # Ceiling on ``self.chunks`` (the actual fetch target), not
        # ``base_chunks``: under prescreen the former is the inflated
        # candidate_k the Dispatcher asked for and trims itself later.
        ceiling = max(self.chunks, len(self.vectorstores))
        if pooled:
            # The ceiling bounds the usual selection; the pool keeps every doc
            # of it and at most ``candidate_k`` (or that ceiling) in all.
            taken = 0
            for entry in all_docs:
                if entry["_base"]:
                    taken += 1
                    entry["_base"] = taken <= ceiling
            pool_ceiling = max(ceiling, self.candidate_k)
            all_docs = [entry for i, entry in enumerate(all_docs) if i < pool_ceiling or entry["_base"]]
        elif len(all_docs) > ceiling:
            logger.info(
                "ClassicRAG._get_data: trimming %d documents to the %d ceiling "
                "(top-k=%d across %d sources).",
                len(all_docs), ceiling, base_chunks, len(self.vectorstores),
            )
            all_docs = all_docs[:ceiling]

        # A source given back whole gets no excerpts or file list either, as one whose search failed.
        searched = [
            plan for plan, result in zip(plans, results) if result is not None and plan["id"] not in dropped
        ]
        try:
            extras = self._extra_entries(searched, all_docs, token_budget - cumulative_tokens) if searched else []
        finally:
            # Hand back the connections the ranking kept now, not whenever the garbage collector gets to them.
            self._release_plans(plans)
        if extras:
            if pooled:
                for entry in extras:
                    entry["_base"] = True
            all_docs = all_docs + extras

        self.last_outcome = SearchOutcome.of(self.vectorstores, failed)
        self.last_filter_after = tuple(dict.fromkeys(self._filtered_after))
        self.last_filter_documents = dict(self._filter_documents)
        self.last_filter_too_broad = tuple(dict.fromkeys(self._filter_too_broad))
        logger.info(
            f"ClassicRAG._get_data: Retrieval complete - retrieved {len(all_docs)} documents "
            f"(requested chunks={self.chunks}, chunks_per_source={chunks_per_source}, "
            f"cumulative_tokens={cumulative_tokens}/{token_budget})"
        )
        return all_docs

    def search(self, query: str = ""):
        """Search for documents using optional query override"""
        with start_retrieval_span(
            f"retrieval {type(self).__name__}",
            sources=self.vectorstores,
            **{"docsgpt.retriever": type(self).__name__, "docsgpt.top_k": self.chunks},
        ) as span:
            if query:
                self.reset_question(query)
            docs = self._get_data()
            searched = self.search_query
            span.set(**{"docsgpt.rephrased": searched != self.original_question})
            describe_documents(span, docs, query=searched)
            return docs
