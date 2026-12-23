"""Retrieval test — preview the chunks a query actually retrieves from a source.

The chunk browser's ``search`` (``/api/get_chunks``) is a substring filter over
stored text; it says nothing about what a RAG query would retrieve. This
endpoint runs the *production* retrieval path against a single source so a user
can see the real ranked chunks for a query, and try retrieval settings without
saving them.

It deliberately builds a ``Dispatcher`` — the same object the answer pipeline
uses — so retriever selection, per-source ``chunks`` / ``score_threshold``, the
prescreen stage and the token budget all behave exactly as they do at answer
time, rather than drifting from them.

Where the operator lets the decision model score chunks
(``DECISION_RELEVANCE_ENABLED``), a config's relevance runs here as it does at
answer time, outside the rollout, under the feature label ``retrieval_test``. With ``compare`` the
response also lists every candidate in retriever order, with its relevance and
whether it was kept, so the model's choice can be read against the retriever's.
"""

import logging
import math
import time
from typing import Any, Optional

from flask import Response, jsonify, make_response, request
from flask_restx import fields, Namespace, Resource
from pydantic import ValidationError

from docsgpt.api import api
from docsgpt.api.user.resource_access import AccessDenied
from docsgpt.api.user.sources.access import denied_response, load_source
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_utils import get_default_model_id
from docsgpt.core.settings import settings
from docsgpt.decisions import record
from docsgpt.llm.credential_scope import CredentialScopeError
from docsgpt.llm.llm_creator import ModelNotAvailableError
from docsgpt.retriever.dispatcher import Dispatcher
from docsgpt.retriever.filters import MAX_NAME_DOCUMENTS, MAX_NAME_LENGTH, MAX_NAME_WORDS, DocumentFilter
from docsgpt.retriever.labels import PROMPT_FIELDS
from docsgpt.retriever.stages.relevance import relevance_enabled
from docsgpt.storage.db.session import db_readonly
from docsgpt.storage.db.source_config import RetrievalConfig, SourceConfig, validation_message
from docsgpt.utils import num_tokens_from_string
from docsgpt.workspaces.context import WorkspaceError, current_workspace

logger = logging.getLogger(__name__)

sources_search_ns = Namespace(
    "sources", description="Source retrieval testing", path="/api"
)

# A retrieval query is a search query, not a document.
MAX_QUERY_LENGTH = 2000

# The answer pipeline's default; keeps the preview's budgeting identical to it.
DOC_TOKEN_LIMIT = 50000

# Cost-attribution tag for any LLM call the preview makes (prescreen only —
# with no chat history the rephrase side-call is skipped entirely), and the
# decision feature label of its relevance stages.
USAGE_SOURCE = "retrieval_test"

# Ceiling on the prescreen LLM calls a single test may trigger.
MAX_PRESCREEN_BATCHES = 20

# What a test's ``filter`` may name (``retriever.filters.DocumentFilter``).
_FILTER_FIELDS = ("doc_ids", "name_contains", "path_prefix", "date_from", "date_to")

# The allowlisted facts the model is shown with each chunk (D27), as the test returns them. The path (D54) is
# prompt-only (``connectors.attribution.PROMPT_ONLY_KEYS``), so the test returns what it did before. ``loc`` is
# for the client alone: the parts the English ``location`` is worded from, which the tester words in its language.
_METADATA_FIELDS = (*(key for key, _ in PROMPT_FIELDS if key != "path"), "loc")


@sources_search_ns.route("/sources/<string:source_id>/search")
class SourceSearch(Resource):
    search_model = api.model(
        "SourceSearchModel",
        {
            "query": fields.String(
                required=True, description="The query to retrieve for"
            ),
            "retrieval": fields.Raw(
                required=False,
                description="Ad-hoc retrieval config to test with. Omit to use "
                "the source's saved config. Never persisted.",
            ),
            "compare": fields.Boolean(
                required=False,
                description="Also return `candidates`: every chunk the stages "
                "received, in retriever order, with its relevance and whether "
                "it was kept.",
            ),
            "filter": fields.Raw(
                required=False,
                description="Narrow the search to documents: `doc_ids` (list), "
                "`name_contains` (words that must all be in the document's title, "
                "file name or path, in any order; case and the separators "
                f"space - _ . / \\ are ignored; at most {MAX_NAME_LENGTH} characters and {MAX_NAME_WORDS} words), "
                "`path_prefix` (a path in the source; ending in / names a folder), "
                "`date_from` / `date_to` (YYYY-MM-DD, the document's origin date). "
                "The response's `filter.applied` says whether the store applied it "
                "in the search or it ran after the search on a wider pool, and "
                "`filter.matched_documents` how many documents it resolved to "
                f"(null when not known). A name that matches more than {MAX_NAME_DOCUMENTS} "
                "documents is refused with 400.",
            ),
        },
    )

    @api.expect(search_model)
    @api.doc(
        description="Run the real retrieval pipeline against one source and "
        "return the ranked chunks it produces, optionally under an ad-hoc "
        "retrieval config. Read-only: nothing is saved."
    )
    def post(self, source_id):
        decoded_token = request.decoded_token
        if not decoded_token:
            return make_response(jsonify({"success": False}), 401)
        user = decoded_token.get("sub")

        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return make_response(
                jsonify({"success": False, "message": "Invalid request body"}), 400
            )
        query = (body.get("query") or "").strip()
        if not query:
            return make_response(
                jsonify({"success": False, "message": "Query is required"}), 400
            )
        if len(query) > MAX_QUERY_LENGTH:
            return make_response(
                jsonify(
                    {
                        "success": False,
                        "message": f"Query must be at most {MAX_QUERY_LENGTH} characters",
                    }
                ),
                400,
            )

        try:
            # Read access = owner or any team grant (viewer included), matching
            # the other source read endpoints (wiki pages, graph).
            with db_readonly() as conn:
                doc, _ra = load_source(conn, source_id, user, "use")
                # Match /api/models. Permission to read a shared source does not
                # grant access to its owner's personal models or credentials.
                model_owner = current_workspace(conn).owner_id
        except WorkspaceError as err:
            return err.response()
        except AccessDenied as err:
            return denied_response(err)
        except Exception as e:
            # An unresolvable id is AccessDenied (404); reaching here means the
            # lookup itself failed, which is ours, not the caller's.
            logger.error(f"Error resolving source: {e}", exc_info=True)
            return make_response(
                jsonify({"success": False, "message": "Could not resolve source"}), 500
            )
        resolved_id = str(doc["id"])

        # A supplied config is validated exactly as strictly as a saved one (D7
        # strict-on-write), with the same static message so validation internals
        # aren't echoed back. Absent → the source's saved config.
        saved = SourceConfig.parse(doc.get("config")).retrieval
        if body.get("retrieval") is not None:
            try:
                retrieval = RetrievalConfig.model_validate(body["retrieval"])
            except ValidationError as err:
                message = validation_message(
                    err, "Invalid retrieval config: one or more fields failed validation."
                )
                return make_response(jsonify({"success": False, "message": message}), 400)
        else:
            retrieval = saved

        # "Ad-hoc" means the caller is testing something the source is NOT
        # already configured to do. The client always sends the config it has on
        # screen — including an untouched one — so compare by value rather than
        # trusting the body's presence, or a source whose saved config is
        # expensive could never be tested at all (see the ceiling below).
        ad_hoc = retrieval != saved

        # Prescreen screens candidate_k candidates in batches of batch_size, one
        # synchronous LLM call each, so candidate_k=500 / batch_size=1 is 500
        # provider calls in one request; RetrievalConfig bounds each field but
        # not their ratio. Only an ad-hoc config is capped: a config already
        # saved on the source runs at answer time anyway, so refusing to test it
        # would defeat the endpoint.
        #
        # Relevance is one decision-model call, capped at
        # DECISION_RELEVANCE_MAX_PASSAGES chunks.
        if ad_hoc:
            ps = retrieval.prescreen_config()
            if ps is not None:
                batches = math.ceil(ps.candidate_k / ps.batch_size)
                if batches > MAX_PRESCREEN_BATCHES:
                    return make_response(
                        jsonify(
                            {
                                "success": False,
                                "message": (
                                    f"This prescreen config needs {batches} LLM "
                                    f"calls to test (limit "
                                    f"{MAX_PRESCREEN_BATCHES}). Raise batch_size "
                                    "or lower candidate_k."
                                ),
                            }
                        ),
                        400,
                    )
            reranker = retrieval.reranker_config()
            scored = reranker.pool if reranker is not None and relevance_enabled() else 0
            limit = settings.DECISION_RELEVANCE_MAX_PASSAGES
            if scored > limit:
                return make_response(
                    jsonify(
                        {
                            "success": False,
                            "message": (
                                f"This config scores {scored} chunks with the "
                                f"decision model (limit {limit}). Lower "
                                "candidate_k."
                            ),
                        }
                    ),
                    400,
                )

        raw_filter = body.get("filter")
        if raw_filter is not None and not isinstance(raw_filter, dict):
            return make_response(jsonify({"success": False, "message": "filter must be an object"}), 400)
        try:
            raw_filter = raw_filter or {}
            unknown = set(raw_filter) - set(_FILTER_FIELDS)
            if unknown:
                raise ValueError(f"filter has unknown fields: {', '.join(sorted(unknown))}")
            document_filter = DocumentFilter.parse(**raw_filter)
        except (TypeError, ValueError) as err:
            return make_response(jsonify({"success": False, "message": f"Invalid filter: {err}"}), 400)

        # No chat to inherit from. An explicit prescreen model takes precedence even when
        # the deployment has no default. Plain retrieval needs neither.
        default_model_id = get_default_model_id()
        prescreen = retrieval.prescreen_config()
        if prescreen:
            model_id = prescreen.model or default_model_id
            model = ModelRegistry.get_instance().get_dispatch_model(model_id, user_id=model_owner) if model_id else None
            if not model or not model.enabled:
                return _unavailable_prescreen()

        compare = body.get("compare") is True
        decisions_seen = record.DecisionRecord()
        try:
            started = time.monotonic()
            # Dispatcher directly, NOT build_dispatcher: the
            # PER_SOURCE_RETRIEVAL_ENABLED kill-switch would fall back to a
            # stock classic retriever and ignore the config under test. The
            # operator's DECISION_RELEVANCE_ENABLED still applies; the rollout
            # does not, since a test has no conversation to hash.
            retriever = Dispatcher(
                source={"active_docs": [resolved_id], "question": query},
                chat_history=[],  # no history ⇒ no rephrase side-call
                chunks=retrieval.chunks,
                doc_token_limit=DOC_TOKEN_LIMIT,
                decoded_token=decoded_token,
                sources=[{"id": resolved_id, "retrieval": retrieval}],
                include_scores=True,
                usage_source=USAGE_SOURCE,
                require_prescreen_model=True,
                relevance_feature=USAGE_SOURCE,
                apply_rollout=False,
                record_candidates=compare,
                model_id=default_model_id,
                model_user_id=model_owner,
            )
            if document_filter.active:
                retriever.document_filter = document_filter
            with record.activate(decisions_seen):
                docs = retriever.search(query) or []
            latency_ms = int((time.monotonic() - started) * 1000)
        except (ModelNotAvailableError, CredentialScopeError):
            # The model can disappear while retrieval is collecting candidates.
            return _unavailable_prescreen()
        except Exception as e:
            logger.error(f"Retrieval test failed: {e}", exc_info=True)
            return make_response(
                jsonify({"success": False, "message": "Retrieval failed"}), 500
            )

        # A name that matches too many documents picks none, so the retriever
        # left the source unsearched (D46). Only the search knows that, so it
        # is answered here rather than with the other filter errors above.
        too_broad = getattr(retriever, "last_filter_too_broad", ())
        if isinstance(too_broad, (tuple, list)) and too_broad:
            return make_response(
                jsonify({"success": False, "message": _too_broad_message(document_filter.name_contains)}), 400
            )

        chunks = [_chunk(d, rank=idx) for idx, d in enumerate(docs, start=1)]
        payload = {
            "success": True,
            "query": query,
            "retriever": retrieval.retriever,
            "retrieval": retrieval.model_dump(),
            "total": len(chunks),
            "latency_ms": latency_ms,
            "chunks": chunks,
            "relevance": _relevance_summary(decisions_seen),
            "filter": _filter_summary(
                document_filter,
                getattr(retriever, "last_filter_after", ()),
                _matched_documents(getattr(retriever, "last_filter_documents", None), resolved_id),
            ),
        }
        if compare:
            ranks = {id(d): idx for idx, d in enumerate(docs, start=1)}
            payload["candidates"] = [
                {
                    **_chunk(c["doc"], rank=ranks.get(id(c["doc"]))),
                    "rank_before": idx,
                    "relevance": c["relevance"],
                    "kept": id(c["doc"]) in ranks,
                    # In the selection the retrieval makes without the model.
                    "baseline": c["base"],
                }
                for idx, c in enumerate(retriever.last_candidates, start=1)
            ]
        return make_response(jsonify(payload), 200)


def _unavailable_prescreen() -> Response:
    """Explain why the requested screening could not be tested without disclosing the endpoint."""
    return make_response(
        jsonify({
            "success": False,
            "code": "model_unavailable",
            "message": "Choose an available prescreen model, turn off prescreening or ask an administrator "
            "to configure a default model.",
        }),
        400,
    )


def _too_broad_message(name: str) -> str:
    """What a test is told when its name matches too many documents to pick one (D46).

    Args:
        name: The filter's ``name_contains``.

    Returns:
        str: The message, asking for more of the name.
    """
    return (
        f"More than {MAX_NAME_DOCUMENTS} documents have '{name}' in their title, file name or path. "
        "Give more of the name."
    )


def _matched_documents(documents: Any, source_id: str) -> Optional[int]:
    """How many documents the filter resolved to in ``source_id``; ``None`` when not known.

    The retriever reports a count only for a source whose catalog covers every
    chunk (``last_filter_documents``); a source it leaves out is not known,
    which is not the same as zero.

    Args:
        documents: The retriever's ``last_filter_documents``, ``{source_id: count}``.
        source_id: The source the test searched.

    Returns:
        int | None: The count, or ``None``.
    """
    if not isinstance(documents, dict):
        return None
    count = documents.get(source_id)
    return count if isinstance(count, int) and not isinstance(count, bool) else None


def _filter_summary(
    document_filter: DocumentFilter, filtered_after: Any, matched_documents: Optional[int] = None,
) -> Optional[dict]:
    """The filter the test ran with and how it was applied, or ``None`` without one.

    ``applied`` is ``in_search`` when the store searched only the filtered
    documents, ``after_search`` when the filter ran after a wider search
    (a store without ``filtered_search``, or a source with no document
    catalog yet). ``matched_documents`` is how many documents the filter
    resolved to, or ``None`` when that is not known.

    Args:
        document_filter: The filter the test ran with.
        filtered_after: The retriever's ``last_filter_after``.
        matched_documents: The count from :func:`_matched_documents`.

    Returns:
        dict | None: The summary.
    """
    if not document_filter.active:
        return None
    after = isinstance(filtered_after, (tuple, list)) and bool(filtered_after)
    return {
        "doc_ids": sorted(document_filter.doc_ids),
        "name_contains": document_filter.name_contains or None,
        "path_prefix": document_filter.path_prefix or None,
        "date_from": document_filter.date_from.isoformat() if document_filter.date_from else None,
        "date_to": document_filter.date_to.isoformat() if document_filter.date_to else None,
        "matched_documents": matched_documents,
        "applied": "after_search" if after else "in_search",
    }


def _chunk(doc: dict, *, rank: Optional[int]) -> dict:
    """One retrieved chunk as the test returns it.

    Besides the text and score it carries the chunk's identity (``doc_id``,
    its document; ``chunk_key``, what a citation finds it by; ``source_id``),
    the allowlisted ``metadata`` the model is shown with it (D27) and the
    ``loc`` its ``location`` is worded from, ``parent_expanded``: whether a
    parent window replaced the chunk that matched (``matched_text``),
    ``name_match``: whether the automatic name lookup found it (D48), and
    ``kind`` for an entry the hybrid retriever added after the chunks
    (``excerpt``, ``catalogue``).

    Args:
        doc: A retrieved doc.
        rank: Its 1-based place in the result, or ``None`` when it was not kept.
    """
    matched = doc.get("matched_text")
    expanded = isinstance(matched, str) and bool(matched)
    chunk = {
        "rank": rank,
        "text": doc.get("text", ""),
        "title": doc.get("title"),
        "filename": doc.get("filename"),
        "source": doc.get("source"),
        "source_id": doc.get("source_id"),
        "doc_id": doc.get("doc_id"),
        "chunk_key": doc.get("chunk_key"),
        "metadata": {key: doc[key] for key in _METADATA_FIELDS if doc.get(key)},
        "parent_expanded": expanded,
        "tokens": num_tokens_from_string(doc.get("text", "")),
        # None for retrievers/stores that produce no comparable score
        # (graphrag's PPR ranking, stores without a score seam).
        "score": doc.get("score"),
        "score_kind": doc.get("score_kind"),
        # The decision model's p(relevant), when a relevance stage ordered the
        # result by it.
        "relevance": doc.get("relevance"),
        # Found by the automatic name lookup (D48): the question names its document by a code.
        "name_match": bool(doc.get("name_match")),
    }
    if expanded:
        chunk["matched_text"] = matched
    # What the hybrid retriever added after the chunks: an ``excerpt`` window or a ``catalogue`` file list.
    if doc.get("kind"):
        chunk["kind"] = doc["kind"]
    return chunk


def _relevance_summary(rec: record.DecisionRecord) -> Optional[dict]:
    """What the decision model did in the test, or ``None`` when no relevance stage ran.

    ``applied`` is whether a stage acted on its scores, ``fallback`` the
    status of a call that kept the retrieval's own selection,
    and ``latency_ms`` the time spent waiting for the model.
    """
    entries = [e for e in (rec.snapshot() or {}).get("entries", []) if e.get("feature") == USAGE_SOURCE]
    if not entries:
        return None
    return {
        "applied": any(e.get("applied") for e in entries),
        "fallback": next((e["status"] for e in entries if e.get("status") != "ok"), None),
        "latency_ms": int(sum(e.get("ms") or 0 for e in entries)),
    }
