"""The retrieval stage's whole-text controls on a search's hits.

Prefetched documents are formatted into one text and every whole-text
retrieval control reads it once (``BaseAgent._build_document_block``). A
search's hits are never part of that text, so they are screened here, before
the search formats them, records them for the sources and numbers them:

* a **local** check (a pattern match: denylist, url, pii, secrets, heuristic
  injection) reads each hit on its own, its text, citation snippet, labels and
  graph relationships, and acts on that hit alone;
* a **remote** check (the policy judge) reads a call's hits once, formatted as
  prefetched documents are, so it reads what it reads on the prefetch path and
  costs one call per search, never one per hit; a block withholds every hit
  of the call.

Item-level checks (the injection model) score an agent's hits one by one in
``BaseAgent._screen_docs``; a caller with no agent (the search API) scores
them with ``screen_hits_items``. Nothing in this module needs an agent: a
caller brings the run's engine, a dict that caches verdicts for the run, and
the hits.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, MutableMapping, Optional, Tuple

from docsgpt.guardrails.types import Action, Stage

logger = logging.getLogger(__name__)

#: The text a withheld document or hit carries instead of its own.
RETRIEVAL_WITHHELD_TEXT = "[Withheld by a content policy.]"


def chunk_ref(doc: Dict) -> str:
    """``chunk:<source_id>:<doc_id>:<chunk_key>``, the ref a retrieved document's guardrail verdicts carry.

    The document's id (D26, as ``citation_key`` reads it) tells apart one
    passage in two documents of a source; a legacy chunk with none gets
    ``chunk:<source_id>:<chunk_key>``.
    """
    from docsgpt.retriever.labels import chunk_key

    document = f"{doc['doc_id']}:" if doc.get("doc_id") else ""
    return f"chunk:{doc.get('source_id') or ''}:{document}{doc.get('chunk_key') or chunk_key(doc.get('text'))}"


def retrieval_hints(docs: List[Dict]) -> Optional[List[Dict]]:
    """Per document, whether its own source's owner marked the text safe from injection screening."""
    from docsgpt.core.settings import settings

    if not settings.DECISION_INJECTION_ENABLED:
        return None
    from docsgpt.guardrails import injection_scoring

    allowed = injection_scoring.allowed_hashes(d.get("source_id") for d in docs)
    return [
        {"allowed": injection_scoring.content_hash(d["text"]) in allowed.get(str(d.get("source_id") or ""), ())}
        for d in docs
    ]


def guarded_copy(doc: Dict, text: str, *, preserve_guarded_citation: bool = False) -> Dict:
    """Replace a guarded document's text and discard its unscreened child snippet.

    Args:
        doc: A retrieved document whose text was blocked or redacted.
        text: The withheld or redacted text to retain.
        preserve_guarded_citation: Keep a separately screened citation
            when a parent is redacted. Blocked documents must discard it.

    Returns:
        A copy with guarded ``text`` and no stale ``matched_text`` nor the
        graph relationships read from the withheld text.
    """
    guarded = {**doc, "text": text}
    guarded.pop("matched_text", None)
    guarded.pop("graph_relations", None)
    if not preserve_guarded_citation:
        guarded.pop("_guarded_citation_text", None)
    return guarded


def withheld_copy(doc: Dict) -> Dict:
    """A hit withheld on its own: ``RETRIEVAL_WITHHELD_TEXT``, ``withheld: "policy"``, its place and labels kept.

    The citation identity is pinned to the original text (``chunk_key``), so a
    chunk one call withholds and another returned raw is one source with one
    number.
    """
    from docsgpt.retriever.labels import chunk_key

    withheld = {**guarded_copy(doc, RETRIEVAL_WITHHELD_TEXT), "withheld": "policy"}
    withheld.setdefault("chunk_key", chunk_key(doc.get("text")))
    return withheld


def local_controls(config: Any) -> List[Any]:
    """The retrieval stage's controls whose check reads each hit on its own: neither remote nor item-level.

    Args:
        config: The run's ``GuardrailsConfig``.

    Returns:
        The controls, their actions after the agent's mode (``monitor_only``
        makes each a flag).
    """
    return [c for c in config.controls_for(Stage.RETRIEVAL, item_level=False) if not _remote(c.check)]


def remote_controls(config: Any) -> List[Any]:
    """The retrieval stage's whole-text controls whose check makes a remote call (the policy judge)."""
    return [c for c in config.controls_for(Stage.RETRIEVAL, item_level=False) if _remote(c.check)]


def _remote(check: str) -> bool:
    from docsgpt.guardrails.guardrail_creator import GuardrailCreator

    try:
        return bool(GuardrailCreator.get(check).remote)
    except ValueError:
        return False


def screen_hits(
    engine: Any, cache: MutableMapping, hits: List[Any], *, items: bool = False, whole_labels: bool = False
) -> List[Any]:
    """Screen a search call's hits with the retrieval stage's whole-text controls.

    The local controls first, per hit (``screen_hits_locally``), then the
    remote ones once over the hits still shown (``judge_hits``). A pass that
    fails is logged and lets the hits through, as the stage does; a run out of
    time or allowance stops.

    Args:
        engine: The run's ``GuardrailEngine``.
        cache: Verdicts for the run, keyed by what was read.
        hits: The hits, in the order the search returned them.
        items: Score them with the item-level controls first
            (``screen_hits_items``), for a caller that has not.
        whole_labels: Read each label whole (``label_values``), for a caller
            whose reader gets the labels as stored, not as the prompt cuts them.

    Returns:
        The hits as they may reach the model, the client and the stored turn,
        one per hit, in order.
    """
    from docsgpt.core.run_budget import is_budget_exhausted

    passes: List[Any] = [
        lambda found: screen_hits_locally(engine, cache, found, whole_labels=whole_labels),
        lambda found: judge_hits(engine, cache, found),
    ]
    if items:
        passes.insert(0, lambda found: screen_hits_items(engine, cache, found, whole_labels=whole_labels))
    for screen in passes:
        try:
            hits = screen(hits)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.exception("Retrieval guardrail on a search call's hits failed")
    return hits


def label_values(doc: Dict, *, whole: bool = False) -> List[Tuple[str, str]]:
    """``(field, value)`` of each label a reader of the hit reads.

    Args:
        doc: A retrieved document or hit.
        whole: The value as stored, for a reader that gets it so (the search
            API's caller); else as the prompt shows it (``prompt_fields``: one
            line, cut at its limit).

    Returns:
        The pairs, in ``PROMPT_FIELDS`` order.
    """
    from docsgpt.retriever.labels import PROMPT_FIELDS, prompt_fields

    if not whole:
        keys = {name: key for key, name in PROMPT_FIELDS}
        return [(keys[name], value) for name, value in prompt_fields(doc)]
    return [
        (key, doc[key].strip()) for key, _name in PROMPT_FIELDS
        if isinstance(doc.get(key), str) and doc[key].strip()
    ]


def redact_labels(
    engine: Any, cache: MutableMapping, docs: List[Any], controls: Optional[List[Any]] = None
) -> List[Any]:
    """Mask each document's names (``REDACTED_FIELDS``: title, author, file name, path) with the redact controls.

    The same mask the controls put in a document's text, on the document
    itself, so the prompt, the tool result, the answer's sources and the
    stored turn all read one masked value. Its location is left as stored. A
    value is read once for the run (one journal row per distinct value, with
    the first document's ref). A value a fail-closed control could not read
    becomes ``RETRIEVAL_WITHHELD_TEXT``. Citation identity is untouched: it
    keys on ``chunk_key``, the original text's.

    Args:
        engine: The run's ``GuardrailEngine``.
        cache: Verdicts for the run.
        docs: Retrieved documents or hits.
        controls: The redact controls; the stage's local ones that redact by
            default (none in ``monitor_only`` mode, which masks nothing).

    Returns:
        The documents, each one with a masked name replaced by a copy.
    """
    from docsgpt.retriever.labels import REDACTED_FIELDS

    if controls is None:
        controls = [c for c in local_controls(engine.config) if c.action is Action.REDACT]
    if not controls:
        return docs
    masked = []
    for doc in docs:
        changed: Dict[str, str] = {}
        for field in REDACTED_FIELDS if isinstance(doc, dict) else ():
            value = doc.get(field)
            if not isinstance(value, str) or not value:
                continue
            key = (Stage.RETRIEVAL, "redact-label", value)
            if key not in cache:
                cache[key] = engine.evaluate(value, Stage.RETRIEVAL, controls=controls, item_ref=chunk_ref(doc))
            decision = cache[key]
            if decision.blocked:
                changed[field] = RETRIEVAL_WITHHELD_TEXT
            elif decision.redacted:
                changed[field] = decision.text
        masked.append({**doc, **changed} if changed else doc)
    return masked


def record_each_item(engine: Any, cache: MutableMapping, items: List[Tuple[tuple, str]]) -> None:
    """Give each item its own journal rows when its verdict was scored for another item with the same text.

    Item verdicts are cached by source and text, so two documents of a
    source with one text are scored once, under the first one's ref. Each
    other ref gets the decision recorded again under its own (once per run:
    a marker in ``cache`` remembers it), so the journal names every document
    the verdict withheld or flagged.

    Args:
        engine: The run's ``GuardrailEngine``.
        cache: Verdicts for the run.
        items: ``(cache key, ref)`` per item, the key as ``BaseAgent._screen_docs`` builds it.
    """
    for key, ref in items:
        decision = cache.get(key)
        marker = (Stage.RETRIEVAL, "item-ref", key, ref)
        if decision is None or marker in cache:
            continue
        cache[marker] = True
        if any(verdict.item_ref != ref for verdict in decision.verdicts):
            engine.record_as(decision, ref)


def screen_hits_items(
    engine: Any, cache: MutableMapping, hits: List[Any], *, whole_labels: bool = False
) -> List[Any]:
    """Score each hit with the retrieval stage's item-level controls (the injection model), in one batch.

    What ``BaseAgent._screen_docs`` does for a turn's documents, for a caller
    with no agent: a hit's text is scored with the hints a chat uses (its
    source owner's allowances, ``retrieval_hints``), so a chunk an owner
    allowed is not withheld here either, and a blocked one is withheld
    (``withheld_copy``). The labels the model would read (``prompt_fields``)
    are scored in the same batch, and a blocked one is listed under
    ``prompt_withheld``. Verdicts share ``_screen_docs``' run-cache keys.

    Args:
        engine: The run's ``GuardrailEngine``.
        cache: Verdicts for the run.
        hits: The hits; each one's ``source_id`` keys its allowances.
        whole_labels: Read each label whole (``label_values``).

    Returns:
        The hits, the blocked ones withheld and the blocked labels listed.
    """
    from docsgpt.retriever.labels import WITHHELD_FIELDS_KEY

    if not engine.config.controls_for(Stage.RETRIEVAL, item_level=True):
        return hits

    def text_key(doc: Dict) -> tuple:
        # By source too: an owner's allowance makes the text clean for that source only.
        return (Stage.RETRIEVAL, "item", str(doc.get("source_id") or ""), doc.get("text"))

    def field_key(value: str) -> tuple:
        return (Stage.RETRIEVAL, "field", value)

    texts: Dict[tuple, Dict] = {}
    fields: Dict[tuple, tuple] = {}
    for doc in hits:
        if not isinstance(doc, dict):
            continue
        if not doc.get("withheld") and isinstance(doc.get("text"), str) and doc["text"]:
            if text_key(doc) not in cache:
                texts.setdefault(text_key(doc), doc)
        for _field, value in label_values(doc, whole=whole_labels):
            if field_key(value) not in cache:
                fields.setdefault(field_key(value), (value, chunk_ref(doc)))
    todo = list(texts.values())
    hints = (retrieval_hints(todo) if todo else None) or [None] * len(todo)
    keys = [*texts, *fields]
    if keys:
        decisions = engine.evaluate_items(
            [doc["text"] for doc in todo] + [value for value, _ in fields.values()],
            Stage.RETRIEVAL,
            [chunk_ref(doc) for doc in todo] + [ref for _, ref in fields.values()],
            [*hints, *([None] * len(fields))],
        )
        cache.update(zip(keys, decisions))

    screened = []
    for doc in hits:
        if not isinstance(doc, dict):
            screened.append(doc)
            continue
        decision = cache.get(text_key(doc)) if not doc.get("withheld") else None
        if decision is not None and decision.blocked:
            doc = withheld_copy(doc)
        blocked = tuple(
            field for field, value in label_values(doc, whole=whole_labels)
            if (verdict := cache.get(field_key(value))) is not None and verdict.blocked
        )
        if blocked:
            doc = {**doc, WITHHELD_FIELDS_KEY: tuple(dict.fromkeys((*(doc.get(WITHHELD_FIELDS_KEY) or ()), *blocked)))}
        screened.append(doc)
    return screened


def screen_hits_locally(
    engine: Any, cache: MutableMapping, hits: List[Any], *, whole_labels: bool = False
) -> List[Any]:
    """Run the local retrieval controls on each hit on its own; each verdict is cached for the run.

    A hit's text is read with every local control: a block withholds that hit
    alone (``withheld_copy``), a redaction masks it, a flag is recorded. Its
    citation snippet (``matched_text``) is read the same way: a block drops it
    and the graph relationships read from it; when a control redacts, it
    becomes the screened citation the client shows. A hit already withheld is
    not read again.

    The labels the model reads in the hit's header (``prompt_fields``: title,
    path, url, date, author, location), its source's name and its graph
    relationships are read with the controls that block or flag. A blocked
    label is listed under ``prompt_withheld`` and left out of the prompt (the
    client keeps it), a blocked name or relationship is dropped. A redact
    control then masks the hit's title, author and file name on the hit, for
    every reader (``redact_labels``); the rest of its header, its location
    included, is masked where the model reads it, in the search's result
    (``ToolExecutor._guardrail_tool_result``).

    Verdicts carry the hit's ref (``chunk_ref``; ``source:<id>`` for a
    source's name). A text's verdict is cached by chunk and text, so each chunk
    a control matched is a journal row of its own and a chunk several calls
    return is read once; a label's by its value, so a title the chunks of one
    document share is one row, with the first hit's ref.

    Args:
        engine: The run's ``GuardrailEngine``.
        cache: Verdicts for the run.
        hits: The hits.

    Returns:
        The hits, each one a control changed replaced by a changed copy.
    """
    from docsgpt.connectors.attribution import GuardedCitationText
    from docsgpt.retriever.base import one_line
    from docsgpt.retriever.graph_relations import GRAPH_RELATIONS_KEY, format_graph_relation
    from docsgpt.retriever.labels import WITHHELD_FIELDS_KEY

    controls = local_controls(engine.config)
    if not controls:
        return hits
    label_controls = [c for c in controls if c.action is not Action.REDACT]
    redacts = len(label_controls) < len(controls)

    def verdict(text: str, ref: str, subset: List[Any], kind: str, *, per_chunk: bool = True):
        # A hit's text by its chunk too, so each chunk a control matches is a row of its own; a label by its value
        # alone, so a title the chunks of one document share is one row.
        key = (Stage.RETRIEVAL, kind, ref, text) if per_chunk else (Stage.RETRIEVAL, kind, text)
        if key not in cache:
            cache[key] = engine.evaluate(text, Stage.RETRIEVAL, controls=subset, item_ref=ref)
        return cache[key]

    def blocks(text: str, ref: str) -> bool:
        return bool(label_controls) and verdict(text, ref, label_controls, "local-label", per_chunk=False).blocked

    screened = []
    for doc in hits:
        if not isinstance(doc, dict):
            screened.append(doc)
            continue
        ref = chunk_ref(doc)
        text = doc.get("text")
        decision = None
        if not doc.get("withheld") and isinstance(text, str) and text:
            decision = verdict(text, ref, controls, "local")
        if decision is not None and decision.blocked:
            doc = withheld_copy(doc)
        else:
            matched_text = doc.get("matched_text")
            if not doc.get("withheld") and isinstance(matched_text, str) and matched_text:
                child = verdict(matched_text, ref, controls, "local")
                if child.blocked:
                    doc = {k: v for k, v in doc.items() if k not in ("matched_text", GRAPH_RELATIONS_KEY)}
                elif redacts:
                    doc = {k: v for k, v in doc.items() if k != "matched_text"}
                    doc["_guarded_citation_text"] = GuardedCitationText(child.text)
            if decision is not None and decision.redacted:
                doc = guarded_copy(doc, decision.text, preserve_guarded_citation=True)
        blocked = tuple(field for field, value in label_values(doc, whole=whole_labels) if blocks(value, ref))
        if blocked:
            withheld = tuple(dict.fromkeys((*(doc.get(WITHHELD_FIELDS_KEY) or ()), *blocked)))
            doc = {**doc, WITHHELD_FIELDS_KEY: withheld}
        name = one_line(doc.get("source_name"))
        if name and blocks(name, f"source:{doc.get('source_id') or ''}"):
            doc = {k: v for k, v in doc.items() if k != "source_name"}
        relations = doc.get(GRAPH_RELATIONS_KEY)
        if isinstance(relations, list) and relations:
            kept = [r for r in relations if not ((line := format_graph_relation(r)) and blocks(line, ref))]
            if len(kept) < len(relations):
                doc = {**doc, GRAPH_RELATIONS_KEY: kept} if kept else {
                    k: v for k, v in doc.items() if k != GRAPH_RELATIONS_KEY
                }
        screened.append(doc)
    return redact_labels(engine, cache, screened, [c for c in controls if c.action is Action.REDACT])


def judge_hits(engine: Any, cache: MutableMapping, hits: List[Any]) -> List[Any]:
    """Run the remote retrieval controls once over a call's hits; a block withholds every hit of the call.

    The hits not withheld already are formatted as prefetched documents are
    (``format_docs_for_prompt``), labels included, and read in one
    evaluation, cached by that text for the run, so a repeated call is not
    judged twice. Unlike on the prefetch path, where every control reads the
    raw documents at once, the judge reads the hits after the local controls,
    so a span they masked reads masked. A block withholds each of those hits and the labels the
    judge read with it (``prompt_withheld``, the source's name), since a
    remote check reports no span; a flag is recorded once for the call.

    Args:
        engine: The run's ``GuardrailEngine``.
        cache: Verdicts for the run.
        hits: The hits, after ``screen_hits_locally``.

    Returns:
        The hits, every shown one withheld when a control blocked.
    """
    from docsgpt.api.answer.services.prompt_renderer import format_docs_for_prompt
    from docsgpt.retriever.labels import PROMPT_FIELDS, WITHHELD_FIELDS_KEY

    controls = remote_controls(engine.config)
    if not controls:
        return hits
    shown = [doc for doc in hits if isinstance(doc, dict) and not doc.get("withheld")]
    formatted = format_docs_for_prompt(shown)
    if not formatted:
        return hits
    key = (Stage.RETRIEVAL, "judge", formatted)
    if key not in cache:
        cache[key] = engine.evaluate(formatted, Stage.RETRIEVAL, controls=controls)
    if not cache[key].blocked:
        return hits
    labels = tuple(key for key, _name in PROMPT_FIELDS)
    return [
        {
            **{k: v for k, v in withheld_copy(doc).items() if k != "source_name"},
            WITHHELD_FIELDS_KEY: labels,
        }
        if isinstance(doc, dict) and not doc.get("withheld")
        else doc
        for doc in hits
    ]
