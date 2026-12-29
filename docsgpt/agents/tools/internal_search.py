import contextvars
import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from docsgpt.agents.citations import register_citation
from docsgpt.agents.tools.action_contracts import contract, scalar
from docsgpt.agents.tools.base import Tool
from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.core.settings import settings
from docsgpt.retriever.base import SearchOutcome, named_sources, quote_source_name
from docsgpt.retriever.dispatcher import Dispatcher, build_dispatcher
from docsgpt.retriever.filters import (
    MAX_DOC_IDS,
    MAX_NAME_DOCUMENTS,
    DocumentFilter,
    name_has_words,
    name_words,
)
from docsgpt.retriever.labels import UNTITLED, is_file_list, labels_from_metadata, prompt_fields
from docsgpt.retriever.retriever_creator import RetrieverCreator

logger = logging.getLogger(__name__)

#: The most entries one ``list_files`` call lists (D51); ``offset`` pages through the rest.
MAX_LIST_ENTRIES = 200

#: Documents a ``read_document`` name may match before none is read and the matches are listed.
READ_MAX_MATCHES = 4
#: Matches listed when the name is not unique.
READ_LIST_MATCHES = 30
#: Windows one ``read_document`` call returns, and most chunks of a document it reads.
READ_EXCERPTS = 4
READ_MAX_CHUNKS = 5000

#: The keys that make a ``directory_structure`` dict a file's metadata rather than a folder.
_FILE_KEYS = ("type", "size_bytes", "token_count")


def _is_file(value) -> bool:
    """Whether a ``directory_structure`` entry is a file: a plain value, or a dict of file metadata.

    A dict is file metadata when it has at least one of ``_FILE_KEYS`` and
    each one it has holds a plain value. A folder may be named ``type`` (or
    the other keys); its value is then a dict, so the folder holding it stays
    a folder.

    Args:
        value: The entry's value in the tree.

    Returns:
        bool: True for a file, False for a folder.
    """
    if not isinstance(value, dict):
        return True
    present = [value[key] for key in _FILE_KEYS if key in value]
    return bool(present) and all(item is None or isinstance(item, (str, int, float)) for item in present)


def _parse_offset(value) -> int:
    """``list_files``'s ``offset``: a whole number, 0 or more; 0 when not given.

    A model may send the number as text (``"200"``) or as a whole float
    (``200.0``); both are read.

    Args:
        value: What the caller sent.

    Returns:
        int: The offset.

    Raises:
        ValueError: The value is not a whole number of 0 or more.
    """
    if value is None or value == "":
        return 0
    number = None
    if isinstance(value, int) and not isinstance(value, bool):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        number = int(value.strip())
    if number is None or number < 0:
        raise ValueError("offset must be a whole number, 0 or more")
    return number


def _listing_page(header: str, folders: List[str], files: List[str], offset: int, narrow: str) -> str:
    """One page of a ``list_files`` listing: folders first, at most ``MAX_LIST_ENTRIES`` entries from ``offset``.

    A listing that is cut, or a page after the first, ends with which entries
    it shows; a cut one also gives the next offset.

    Args:
        header: The listing's first line.
        folders: The folder lines, in order.
        files: The file lines, in order.
        offset: The entry to start from.
        narrow: How the footer says to narrow the listing (``"name_contains"``).

    Returns:
        str: The page, or why ``offset`` is past the end.
    """
    total = len(folders) + len(files)
    if not total:
        return "\n".join([header, "  (empty)"])
    if offset >= total:
        return f"offset={offset} is past the end: the listing has {total:,} entries, so pass an offset below {total}."
    end = min(offset + MAX_LIST_ENTRIES, total)
    page_folders = folders[offset:end]
    page_files = files[max(0, offset - len(folders)):max(0, end - len(folders))]
    lines = [header]
    if page_folders:
        lines += ["Folders:", *page_folders]
    if page_files:
        lines += ["Files:", *page_files]
    if offset or end < total:
        footer = f"Showing {offset + 1:,} to {end:,} of {total:,}."
        if end < total:
            footer += f" Pass offset={end} for more, or {narrow} to narrow it."
        lines += ["", footer]
    return "\n".join(lines)


def _named(label: str, source_ids, names: Dict[str, str]) -> str:
    """``" <label> (...): "name", "name"."`` (``named_sources``), or ``""`` when none has a known name.

    ``names`` comes from ``InternalSearchTool._source_names``, already
    screened one by one inside an agent; the whole result then passes the
    tool-result stage's whole-text controls like any tool output.
    """
    line = named_sources(label, source_ids, names)
    return f" {line}" if line else ""


class _NamedDocuments(NamedTuple):
    """What a call's ``doc_ids`` means (``InternalSearchTool._document_ids``).

    Attributes:
        ids: The document ids, each once, in the order they were given.
        unknown: Entries that name no document.
        failed: Entries whose lookup failed, so whether they name a document is not known.
        cut: Names with more documents than the filter had room for.
    """

    ids: List[str]
    unknown: List[str]
    failed: List[str]
    cut: List[str]

    @property
    def unresolved(self) -> str:
        """Which entries gave no document and why, as the start of a sentence; ``""`` when all did."""
        parts = [f"no document of these sources is {_quoted(self.unknown)}"] if self.unknown else []
        parts += [f"looking up {_quoted(self.failed)} failed"] if self.failed else []
        text = ", and ".join(parts)
        return text[:1].upper() + text[1:]


def _quoted(entries: List[str]) -> str:
    """``'a', 'b' or 'c'``: the first few entries of a call's ``doc_ids``, each cut to a readable length."""
    shown = [f"'{entry[:120]}'" for entry in entries[:5]]
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} or {shown[-1]}"


def _filter_note(document_filter: DocumentFilter, filtered_after) -> str:
    """``" <what a filtered result leaves out>"``, or ``""`` when nothing needs saying.

    Args:
        document_filter: The search's filter.
        filtered_after: The sources whose filter ran after the search
            (``last_filter_after``): their store can't filter, or they have no
            document catalog yet.

    Returns:
        str: The note, with a leading space.
    """
    lines = []
    if document_filter.date_from or document_filter.date_to:
        lines.append("Documents without a known date are left out of a date filter.")
    if document_filter.active and isinstance(filtered_after, (tuple, list)) and filtered_after:
        lines.append(
            "The filter was applied after the search for some sources, so matches ranked below "
            "the search's first results there were not looked at."
        )
    return "".join(f" {line}" for line in lines)


def _filter_reports(retriever) -> Tuple[Dict[str, int], Tuple[str, ...]]:
    """What the retriever reported about its last filter: ``(documents per source, sources too broad)``.

    A retriever that keeps no reports (a stub, a mock) reports nothing, so
    each is used only when it has the shape the retrievers set.

    Args:
        retriever: The retriever whose ``search()`` just returned.

    Returns:
        tuple: ``last_filter_documents`` (``{source_id: count}``, only the
        sources whose count is known) and ``last_filter_too_broad``.
    """
    documents = getattr(retriever, "last_filter_documents", {})
    too_broad = getattr(retriever, "last_filter_too_broad", ())
    counts = {
        str(source_id): count
        for source_id, count in (documents.items() if isinstance(documents, dict) else ())
        if isinstance(count, int) and not isinstance(count, bool)
    }
    return counts, tuple(too_broad) if isinstance(too_broad, (tuple, list)) else ()


def _too_broad_message(document_filter: DocumentFilter) -> str:
    """What a search says when its name matched too many documents of a source to search it (D46)."""
    return (
        f"More than {MAX_NAME_DOCUMENTS} documents have '{document_filter.name_contains}' in their title, "
        "file name or path. Give more of the name."
    )


def _empty_name_result(
    document_filter: DocumentFilter, query: str, outcome, documents: Dict[str, int], too_broad: Tuple[str, ...]
) -> str:
    """Why a search by name found nothing (D47), or ``""`` when that is not known.

    A source's count is of the documents inside the whole filter, so with a
    path, dates or ids beside the name, 0 does not say no document has the
    name, and the message names the whole filter instead.

    Args:
        document_filter: The search's filter.
        query: The search's query.
        outcome: The retriever's ``last_outcome``; no source of it failed.
        documents: ``{source_id: count}`` for the sources whose count is known.
        too_broad: The sources not searched because the name is too broad.

    Returns:
        str: The message; ``""`` without a name, or when no source's count
        is known and some source's count is not.
    """
    if not document_filter.name_contains:
        return ""
    if too_broad:
        return _too_broad_message(document_filter)
    name_only = document_filter == DocumentFilter(name_contains=document_filter.name_contains)
    which = f"named '{document_filter.name_contains}'" if name_only else (
        f"matching the filter ({document_filter.describe()})"
    )
    total = sum(documents.values())
    if total:
        searched = f"{total} document {which} was" if total == 1 else f"{total} documents {which} were"
        return f"{searched} searched, but no passage matched '{query}'. Try a broader query."
    searched_sources = outcome.answered if isinstance(outcome, SearchOutcome) else ()
    if not searched_sources or any(source_id not in documents for source_id in searched_sources):
        return ""
    if name_only:
        return (
            f"No document's title, file name or path contains '{document_filter.name_contains}'. "
            "Search again without name_contains and put the name in the query."
        )
    return (
        f"No document matches the filter ({document_filter.describe()}). "
        "Search again with fewer filters, or without name_contains and with the name in the query."
    )


def _hit_header(number: int, doc: Dict) -> str:
    """A search hit's first line: ``[n] "title" (knowledge: …, url: …, date: …, author: …, location: …, document: id)``.

    The same allowlist the pre-fetched documents get (D27, ``prompt_fields``),
    each value JSON-quoted (``quote_source_name``) so it stays on its line and
    in its field. Never the chunk's raw ``source``: that is a stored path, a
    worker's temp path, or an address shown only while links are on. The
    document id is ours (a UUID), for narrowing a later search to it.

    Args:
        number: The hit's citation number.
        doc: The retrieved document.

    Returns:
        str: The header line.
    """
    fields = prompt_fields(doc)
    title = next((value for name, value in fields if name == "source"), "")
    parts = []
    knowledge = quote_source_name(doc.get("source_name"))
    if knowledge:
        parts.append(f"knowledge: {knowledge}")
    parts += [f"{name}: {quote_source_name(value)}" for name, value in fields if name != "source"]
    if doc.get("doc_id"):
        parts.append(f"document: {doc['doc_id']}")
    header = f"[{number}] {quote_source_name(title) or UNTITLED}"
    return f"{header} ({', '.join(parts)})" if parts else header


class InternalSearchTool(Tool):
    """Wraps the ClassicRAG retriever as an LLM-callable tool.

    Instead of pre-fetching docs into the prompt, the LLM decides
    when and what to search. Supports multiple searches per session.

    Search can be narrowed to documents (D28): ``doc_ids`` (the ids hits
    show; a hit's number or a file name is read too), ``name_contains`` (words of the title, file name or path;
    ``path_filter`` is its old name, still accepted, D43),
    ``date_from``/``date_to`` (origin date) and, when sources have a
    ``directory_structure``, ``path_prefix`` plus the ``list_files`` action
    to browse it. The retriever applies the filter in the store where it
    can; where it can't, the result says the filter ran after the search.
    An empty search by name says why (D47).
    """

    internal = True

    def __init__(self, config: Dict):
        self.config = config
        self.retrieved_docs: List[Dict] = []
        # The hits of the last result that showed any, in the order it numbered them.
        self._last_shown: List[Dict] = []
        self._retriever = None
        self._directory_structure: Optional[Dict] = None
        self._dir_structure_loaded = False

    def _get_retriever(self):
        if self._retriever is None:
            retriever_kwargs = dict(
                source=self.config.get("source", {}),
                chat_history=[],
                prompt="",
                chunks=int(self.config.get("chunks", 6)),
                doc_token_limit=int(self.config.get("doc_token_limit", 50000)),
                model_id=self.config.get("model_id"),
                model_user_id=self.config.get("model_user_id"),
                user_api_key=self.config.get("user_api_key"),
                agent_id=self.config.get("agent_id"),
                llm_name=self.config.get("llm_name"),
                api_key=self.config.get("api_key"),
                decoded_token=self.config.get("decoded_token"),
                request_id=self.config.get("request_id"),
            )

            def _legacy_classic():
                return RetrieverCreator.create_retriever(
                    self.config.get("retriever_name", "classic"),
                    **retriever_kwargs,
                )

            # Dispatch per-source so on-demand agentic search honours the same
            # per-source config as pre-fetch; kill-switch falls back to legacy.
            # A document filter is applied by the retrieval itself, so a
            # rerank chooses the most relevant chunks inside it.
            self._retriever = build_dispatcher(
                _legacy_classic,
                sources=self.config.get("sources") or [],
                conversation_id=self.config.get("conversation_id"),
                **retriever_kwargs,
            )
        return self._retriever

    def _get_directory_structure(self) -> Optional[Dict]:
        """Load directory structure from Postgres for the configured sources."""
        if self._dir_structure_loaded:
            return self._directory_structure

        self._dir_structure_loaded = True
        source = self.config.get("source", {})
        active_docs = source.get("active_docs", [])
        if not active_docs:
            return None

        try:
            # Per-operation session: this tool runs inside the answer
            # generator hot path, so we open a short-lived read
            # connection for the batch lookup and release immediately.
            from docsgpt.storage.db.repositories.sources import (
                SourcesRepository,
            )
            from docsgpt.storage.db.session import db_readonly

            if isinstance(active_docs, str):
                active_docs = [active_docs]

            decoded_token = self.config.get("decoded_token") or {}
            # Resolve the agent's sources as their OWNER: for a team-shared
            # agent run by a member, the sources belong to the owner, so using
            # the member's sub would 404. ``source_owner_id`` is the agent owner
            # (set at config-build time); fall back to the BYOM model_user_id,
            # then the invoker. Running the agent already authorized these
            # sources.
            user_id = (
                self.config.get("source_owner_id")
                or self.config.get("model_user_id")
                or (decoded_token.get("sub") if decoded_token else None)
            )

            merged_structure = {}
            with db_readonly() as conn:
                repo = SourcesRepository(conn)
                for doc_id in active_docs:
                    try:
                        source_doc = repo.get_any(str(doc_id), user_id) if user_id else None
                        if not source_doc:
                            continue
                        dir_str = source_doc.get("directory_structure")
                        if dir_str:
                            if isinstance(dir_str, str):
                                dir_str = json.loads(dir_str)
                            source_name = source_doc.get("name", doc_id)
                            if len(active_docs) > 1:
                                merged_structure[source_name] = dir_str
                            else:
                                merged_structure = dir_str
                    except Exception as e:
                        logger.debug(f"Could not load dir structure for {doc_id}: {e}")

            self._directory_structure = merged_structure if merged_structure else None
        except Exception as e:
            logger.debug(f"Failed to load directory structures: {e}")

        return self._directory_structure

    def execute_action(self, action_name: str, **kwargs):
        if action_name == "search":
            return self._execute_search(**kwargs)
        elif action_name == "list_files":
            return self._execute_list_files(**kwargs)
        elif action_name == "list_documents":
            return self._execute_list_documents(**kwargs)
        elif action_name == "read_document":
            return self._execute_read_document(**kwargs)
        return f"Unknown action: {action_name}"

    def _search_with_timeout(self, retriever, query: str) -> Optional[List[Dict]]:
        """Run ``retriever.search(query)``, giving up after ``INTERNAL_SEARCH_TIMEOUT_SECONDS``.

        The search runs on a thread of its own with the caller's context
        (tracing, request ids); on a timeout it is left to finish there and
        the retriever is dropped, so the next call builds a fresh one rather
        than share state with it.

        Args:
            retriever: The tool's retriever, its document filter already set.
            query: The search query.

        Returns:
            list | None: The documents, or None when the search timed out.

        Raises:
            Exception: Whatever the search raised.
        """
        timeout = int(settings.INTERNAL_SEARCH_TIMEOUT_SECONDS or 0)
        if timeout <= 0:
            return retriever.search(query)
        context = contextvars.copy_context()
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="internal-search")
        try:
            future = pool.submit(context.run, retriever.search, query)
            try:
                return future.result(timeout=timeout)
            except FutureTimeout as exc:
                if is_budget_exhausted(exc):
                    # The run's own deadline is a TimeoutError too.
                    raise
                logger.warning("internal_search timed out after %ss", timeout)
                self._retriever = None
                return None
        finally:
            pool.shutdown(wait=False)

    def _execute_search(self, **kwargs) -> str:
        query = kwargs.get("query", "")

        if not query:
            return "Error: 'query' parameter is required."
        named = self._document_ids(kwargs.get("doc_ids"))
        if named.unresolved and not named.ids:
            return (
                f"{named.unresolved}, so nothing was searched. "
                "Search again without doc_ids, or with name_contains and words of the name."
            )
        try:
            document_filter = DocumentFilter.parse(
                doc_ids=named.ids,
                path_prefix=kwargs.get("path_prefix"),
                date_from=kwargs.get("date_from"),
                date_to=kwargs.get("date_to"),
                # ``path_filter`` is the old name (D43): saved turns and older prompts still send it, and on
                # ``main`` it matched the source, file name or title, so it means a name, never a prefix.
                name_contains=kwargs.get("name_contains") or kwargs.get("path_filter"),
            )
        except ValueError as err:
            return f"Error: {err}."

        try:
            retriever = self._get_retriever()
            dispatched = isinstance(retriever, Dispatcher)
            retriever.document_filter = document_filter if document_filter.active else None
            try:
                docs = self._search_with_timeout(retriever, query)
            finally:
                retriever.document_filter = None
        except Exception as e:
            if is_budget_exhausted(e):
                raise
            logger.error(f"Internal search failed: {e}", exc_info=True)
            return "Search failed: an internal error occurred."
        if docs is None:
            return (
                f"The search did not finish within {settings.INTERNAL_SEARCH_TIMEOUT_SECONDS} seconds, "
                "so it returned nothing; this is not a sign that nothing matches."
            )
        # The file list a list question gets in the prompt is list_documents' job here.
        docs = [doc for doc in docs if not is_file_list(doc)]

        candidates = retriever.last_candidate_count if dispatched else len(docs)
        outcome = getattr(retriever, "last_outcome", None)
        failed = outcome.failed if isinstance(outcome, SearchOutcome) else ()
        note = _filter_note(document_filter, getattr(retriever, "last_filter_after", ()))
        if named.unresolved:
            note += f" {named.unresolved}; the others given were searched."
        if named.cut:
            note += (
                f" More documents than one search takes ({MAX_DOC_IDS}) are named {_quoted(named.cut)}, so some of "
                "them were not searched; give fewer names, or narrow with path_prefix or name_contains instead of "
                "doc_ids."
            )
        documents, too_broad = _filter_reports(retriever)
        # A source whose name matched too many documents was not searched, so
        # it is never "searched with no match": the too-broad note covers it.
        no_match = () if docs or not failed else tuple(
            source_id for source_id in outcome.answered if source_id not in too_broad
        )
        # Only the names the result lists: the failed sources, plus the ones
        # searched with no match when nothing came back.
        names = self._source_names((*failed, *no_match)) if failed else {}
        if not docs and failed and not outcome.answered:
            # Every source failed: nothing was looked at, so "no documents
            # found" would be a false claim about them.
            return (
                "Search failed: the sources could not be searched, "
                "so this is not a sign that nothing matches." + _named("Could not be searched", failed, names)
            )
        if not docs and failed:
            too_broad_note = (
                f" {_too_broad_message(document_filter)}" if document_filter.name_contains and too_broad else ""
            )
            return (
                "No documents found matching your query, but not every source could be searched."
                + _named("Could not be searched", failed, names)
                + _named("Searched with no match", no_match, names)
                + note
                + too_broad_note
            )
        if not docs:
            # A name says which of its three ends it met (D47); when that is
            # not known, the messages below say what they always did.
            by_name = _empty_name_result(document_filter, query, outcome, documents, too_broad)
            if by_name:
                return by_name + note
            if not candidates and document_filter.active:
                return f"No documents found matching query '{query}' {document_filter.describe()}." + note
            if not candidates:
                return "No documents found matching your query."
            # The retrieval's own chunks were there; the relevance stages kept none.
            return f"No relevant documents found for '{query}'." + note

        # Inside an agent each hit is screened as a retrieved document first,
        # so a hit a retrieval control withholds is replaced on its own.
        screen = self.config.get("retrieval_screen")
        if callable(screen):
            docs = screen(docs)

        # Accumulate for source tracking
        for doc in docs:
            if doc not in self.retrieved_docs:
                self.retrieved_docs.append(doc)
        self._last_shown = list(docs)

        # Format results for the LLM. Inside an agent the labels come from
        # the answer's shared registry, so ``[n]`` is the n-th source the
        # client shows, not the n-th hit of this call. Each hit shows the part
        # of its passage that matched (``excerpt_of``), around the small chunk
        # that matched when a wider parent window was retrieved for it; the
        # source keeps the whole passage for its citation.
        from docsgpt.retriever.excerpts import excerpt_of

        registry = self.config.get("citation_registry")
        formatted = []
        for i, doc in enumerate(docs, 1):
            number = register_citation(registry, doc) or i
            shown = excerpt_of(doc.get("text", ""), query, focus=doc.get("matched_text"))
            formatted.append(f"{_hit_header(number, doc)}\n{shown}")

        result = "\n\n---\n\n".join(formatted)
        if note:
            result += f"\n\n---\n\n{note.strip()}"
        if document_filter.name_contains and too_broad:
            result += f"\n\n---\n\n{_too_broad_message(document_filter)}"
        if failed:
            result += (
                "\n\n---\n\nSome sources could not be searched; "
                "these results come only from the others." + _named("Could not be searched", failed, names)
            )
        return result

    def _document_ids(self, given) -> _NamedDocuments:
        """The document ids ``doc_ids`` means, and what became of the entries that gave none.

        A model often sends what a result shows instead of its id: the
        ``[n]`` of a hit, or the file name. Both are read, so the search runs
        rather than coming back as an error for the model to try again.

        Args:
            given: The call's ``doc_ids``: ids, hit numbers or names, as a list or one of them.

        Returns:
            _NamedDocuments: More than ``MAX_DOC_IDS`` ids come back as sent, for the filter's own error.
        """
        from docsgpt.retriever.catalogue import resolve_document

        ids: Dict[str, None] = {}  # In order, each once.
        unknown, failed, cut = [], [], []
        registry = self.config.get("citation_registry")
        # ``[n]`` is the answer's n-th source, or without an answer to number them the last result's n-th hit.
        shown = registry if isinstance(registry, list) else self._last_shown
        # An empty value is a filter left out; entries that are all blank are a filter that means nothing.
        entries = given if isinstance(given, (list, tuple, set)) else [] if given in (None, "") else [given]
        named = [entry for entry in dict.fromkeys(str(value).strip() for value in entries) if entry]
        if entries and not named:
            unknown.append("(blank)")
        lookups = 0
        for entry in named:
            try:
                ids[str(uuid.UUID(entry))] = None
                continue
            except ValueError:
                # Not an id: a hit's number or a file name, read below.
                pass
            number = entry.strip("[]")
            if number.isascii() and number.isdigit() and 0 < int(number) <= len(shown):
                doc_id = shown[int(number) - 1].get("doc_id")
                if doc_id:
                    ids[str(doc_id)] = None
                    continue
            lookups += 1
            if lookups > MAX_DOC_IDS:
                cut.append(entry)
                continue
            try:
                # One past the cap tells a name that fills it from one with more.
                found = [row.id for row in resolve_document(self._source_ids(), entry, limit=MAX_DOC_IDS + 1)]
            except Exception as exc:
                if is_budget_exhausted(exc):
                    raise
                logger.warning("doc_ids lookup by name failed", exc_info=True)
                failed.append(entry)
                continue
            if not found:
                unknown.append(entry)
            # A name that is not unique adds what the filter still has room for.
            new = [doc_id for doc_id in found if doc_id not in ids]
            room = max(0, MAX_DOC_IDS - len(ids))
            ids.update(dict.fromkeys(new[:room]))
            if len(new) > room:
                cut.append(entry)
        return _NamedDocuments(list(ids), unknown, failed, cut)

    def _source_ids(self) -> List[str]:
        """The sources this tool searches (``active_docs``)."""
        active = (self.config.get("source") or {}).get("active_docs") or []
        return [str(active)] if isinstance(active, str) else [str(source_id) for source_id in active if source_id]

    def _name_patterns(self) -> Dict[str, str]:
        """``{source_id: retrieval.name_pattern}`` for the sources that set one."""
        patterns: Dict[str, str] = {}
        for entry in self.config.get("sources") or []:
            retrieval = entry.get("retrieval") if isinstance(entry, dict) else None
            pattern = getattr(retrieval, "name_pattern", None)
            if pattern is None and isinstance(retrieval, dict):
                pattern = retrieval.get("name_pattern")
            if isinstance(pattern, str) and pattern.strip() and entry.get("id"):
                patterns[str(entry["id"])] = pattern
        return patterns

    def _execute_list_documents(self, **kwargs) -> str:
        """List the sources' documents from their catalog, filtered and optionally ranked by words of their names.

        Args:
            **kwargs: ``query`` (words to rank names by), ``name_contains``,
                ``path_prefix``, ``doc_type``, ``date_from``, ``date_to`` and
                ``offset``.

        Returns:
            str: A count with the matches' types, folders and dates, then one page of documents.
        """
        from docsgpt.retriever.catalogue import list_documents, rows_for_prompt

        try:
            document_filter = DocumentFilter.parse(
                path_prefix=kwargs.get("path_prefix"),
                date_from=kwargs.get("date_from"),
                date_to=kwargs.get("date_to"),
                name_contains=kwargs.get("name_contains"),
            )
            offset = _parse_offset(kwargs.get("offset"))
        except ValueError as err:
            return f"Error: {err}."
        query = kwargs.get("query") if isinstance(kwargs.get("query"), str) else None
        doc_type = kwargs.get("doc_type") if isinstance(kwargs.get("doc_type"), str) else None
        sources = self._source_ids()
        if not sources:
            return "No sources are attached, so there are no documents to list."
        try:
            found = list_documents(
                sources,
                query=query,
                flt=document_filter if document_filter.active else None,
                doc_type=doc_type,
                patterns=self._name_patterns(),
                offset=offset,
            )
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.error("list_documents failed", exc_info=True)
            return "Listing failed: an internal error occurred."
        if not found["documents"]:
            return (
                "These sources have no document catalog yet (it is written as they are ingested or synced), "
                "so their documents can't be listed; use the search action instead."
            )
        total = found["total"]
        # What the counts leave out: sources with no catalog, and matches past the rows read at once.
        caveats = ""
        if found["unavailable"]:
            names = self._source_names(found["unavailable"])
            caveats += (
                f" {len(found['unavailable'])} source(s) have no document catalog yet, so their documents are not "
                "counted; the search action searches them." + _named("Not counted", found["unavailable"], names)
            )
        if found["truncated"]:
            caveats += " A source has more matches than are read at once; narrow the filters to see them all."
        if not total:
            return f"None of the {found['documents']:,} documents matches these filters." + caveats
        start, rows = found["offset"], found["rows"]
        if not rows:
            return f"offset={start} is past the end: {total:,} documents match, so pass an offset below {total}."
        facets = found["facets"]
        summary = [f"{total:,} of {found['documents']:,} documents match.{caveats}"]
        summary.append("Types: " + ", ".join(f"{kind} ({count})" for kind, count in facets["types"]) + ".")
        summary.append(
            "Folders: " + ", ".join(f"{quote_source_name(folder)} ({count})" for folder, count in facets["folders"])
            + "."
        )
        first, last = facets["dates"]
        if first:
            summary.append(f"Dates: {first} to {last}.")
        lines = [" ".join(summary), ""]
        for row in rows_for_prompt(rows):
            parts = [quote_source_name(row.path or row.name)]
            if row.title and row.title not in (row.name, row.path):
                parts.append(f"title: {quote_source_name(row.title)}")
            parts += [f"{key}: {quote_source_name(value)}" for key, value in row.fields.items()]
            if row.kind:
                parts.append(row.kind)
            if row.date:
                parts.append(row.date)
            parts.append(f"document: {row.id}")
            lines.append("- " + " | ".join(parts))
        end = start + len(rows)
        if start or end < total:
            footer = f"Showing {start + 1:,} to {end:,} of {total:,}."
            if end < total:
                footer += f" Pass offset={end} for more, or add filters to narrow it."
            lines += ["", footer]
        return "\n".join(lines)

    def _read_target(self, file: str) -> Tuple[List, str]:
        """The documents a ``read_document`` call names, and why none could be read (``""`` when one can).

        Raises:
            RuntimeError: None was found, but a source's catalog could not be read.
        """
        from docsgpt.retriever.catalogue import CatalogueRow, load_rows, lookup_failed, resolve_document

        sources = self._source_ids()
        try:
            doc_id = str(uuid.UUID(file.strip()))
        except ValueError:
            doc_id = None
        if doc_id:
            unread = False
            for source_id in sources:
                loaded = load_rows(source_id, DocumentFilter(doc_ids=frozenset({doc_id})), require_complete=False)
                unread = unread or lookup_failed(source_id, loaded)
                matches = [row for row in (loaded or ([], 0))[0] if row.id == doc_id]
                if matches:
                    return matches, ""
            if unread:
                raise RuntimeError("a source's document catalogue could not be read")
            return [], f"No document of these sources has the id {doc_id}."
        rows: List[CatalogueRow] = resolve_document(sources, file, limit=READ_LIST_MATCHES + 1)
        if not rows:
            return [], (
                f"No document's title, file name or path matches '{file}'. "
                "list_documents shows the names, and search finds passages by their content."
            )
        if len(rows) > READ_MAX_MATCHES:
            listed = "\n".join(
                f"- {quote_source_name(row.path or row.name)} (document: {row.id})" for row in rows[:READ_LIST_MATCHES]
            )
            more = " (and more)" if len(rows) > READ_LIST_MATCHES else ""
            return [], (
                f"{len(rows)}{more} documents match '{file}', so none was read. "
                f"Give the exact file name or one document id:\n{listed}"
            )
        return rows, ""

    def _execute_read_document(self, **kwargs) -> str:
        """Read inside one document: the windows that best match ``query``, or its start without one.

        Args:
            **kwargs: ``file`` (a file name, title, path or document id) and ``query``.

        Returns:
            str: The windows, each labelled with its citation number and its lines, or why nothing was read.
        """
        from docsgpt.retriever.excerpts import best_excerpts, document_start, ordered_chunks
        from docsgpt.vectorstore.vector_creator import VectorCreator

        file = kwargs.get("file")
        if not isinstance(file, str) or not file.strip():
            return "Error: 'file' parameter is required."
        query = kwargs.get("query") if isinstance(kwargs.get("query"), str) else ""
        try:
            rows, reason = self._read_target(file)
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.error("read_document lookup failed", exc_info=True)
            return "Reading failed: an internal error occurred."
        if reason:
            return reason
        documents = []
        cut = False
        try:
            for row in rows:
                store = VectorCreator.create_vectorstore(settings.VECTOR_STORE, row.source_id, settings.EMBEDDINGS_KEY)
                read = store.chunks_of_documents([row.id], limit=READ_MAX_CHUNKS + 1)
                cut = cut or len(read) > READ_MAX_CHUNKS
                chunks = ordered_chunks(read[:READ_MAX_CHUNKS])
                if chunks:
                    documents.append((row, chunks))
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            logger.error("read_document failed", exc_info=True)
            return "Reading failed: an internal error occurred."
        if not documents:
            return f"{quote_source_name(rows[0].path or rows[0].name)} has no indexed text to read."
        picked: List[Tuple[Any, str, Dict]] = []
        if query.strip():
            # A part number asked for inside a known document counts; the document's own name doesn't.
            found = best_excerpts(
                query, [(row.id, chunks) for row, chunks in documents], limit=READ_EXCERPTS, keep_codes=True,
            )
            by_id = {row.id: row for row, _ in documents}
            picked = [(by_id[excerpt.document], excerpt.text, excerpt.chunk) for excerpt in found]
            if not picked:
                names = ", ".join(quote_source_name(row.path or row.name) for row, _ in documents)
                partly = f" (only its first {READ_MAX_CHUNKS:,} chunks were read)" if cut else ""
                return (
                    f"No passage of {names}{partly} matches '{query}' beyond the words of its name. "
                    "Use other words for the item, or leave query empty to read the start of the document."
                )
        else:
            row, chunks = documents[0]
            text, chunk = document_start(chunks)
            if chunk is not None:
                picked = [(row, text, chunk)]
        from docsgpt.connectors.attribution import ConnectorLabelCache

        # The connector's name and the file's link, as a search hit of the same chunk carries them.
        attribution = ConnectorLabelCache()
        entries = []
        for row, text, chunk in picked:
            metadata = chunk.get("metadata") or {}
            labels = labels_from_metadata(metadata, chunk.get("text") or "", row.source_id)
            entries.append({"text": text, **labels, **attribution.for_source(row.source_id, metadata)})
        screen = self.config.get("retrieval_screen")
        if callable(screen):
            entries = screen(entries)
        registry = self.config.get("citation_registry")
        if entries:
            self._last_shown = list(entries)
        formatted = []
        for i, entry in enumerate(entries, 1):
            if entry not in self.retrieved_docs:
                self.retrieved_docs.append(entry)
            number = register_citation(registry, entry) or i
            formatted.append(f"{_hit_header(number, entry)}\n{entry.get('text', '')}")
        if not formatted:
            return "The passages found were withheld by a retrieval control."
        if not query.strip():
            formatted[0] += "\n[... the start of the document; pass query to read the parts about an item]"
        if cut:
            formatted.append(f"Only the first {READ_MAX_CHUNKS:,} chunks of the document were read.")
        return "\n\n---\n\n".join(formatted)

    def _source_names(self, source_ids) -> Dict[str, str]:
        """``{source_id: name}`` for the sources the result names, screened inside an agent.

        A source's name is any owner's text. Inside an agent the tool-result
        stage skips its item-level controls for this tool, whose hits were
        screened as retrieved documents (``retrieval_screen``); these names
        are not hits, so the agent's name screen (``source_name_screen``)
        scores them and drops a blocked one. Used on its own, the tool lists
        them unscreened.

        Args:
            source_ids: The sources to name.

        Returns:
            dict: The names that may be listed.
        """
        from docsgpt.connectors.attribution import source_names

        names = source_names(list(source_ids))
        screen = self.config.get("source_name_screen")
        return screen(names) if callable(screen) and names else names

    def _execute_list_files(self, **kwargs) -> str:
        """List a folder of the sources' file tree, or find files and folders below it by name (D51).

        Args:
            **kwargs: ``path`` (the folder; the root when empty),
                ``name_contains`` (words of the names, the D41 rule) and
                ``offset`` (the entry to start from).

        Returns:
            str: One page of the listing, or why it could not be listed.
        """
        path = kwargs.get("path") or ""
        try:
            name = DocumentFilter.parse(name_contains=kwargs.get("name_contains")).name_contains
            offset = _parse_offset(kwargs.get("offset"))
        except ValueError as err:
            return f"Error: {err}."

        dir_structure = self._get_directory_structure()
        if not dir_structure:
            return "No file structure available for the current sources."

        # Navigate to the requested path
        current = dir_structure
        parts: List[str] = []
        if path:
            for part in str(path).strip("/").split("/"):
                if not part:
                    continue
                if not _is_file(current) and part in current:
                    current = current[part]
                    parts.append(part)
                else:
                    return f"Path '{path}' not found in the file structure."

        if name and not _is_file(current):
            return self._format_matches(current, path or "/", parts, name, offset)
        return self._format_structure(current, path or "/", offset)

    def _format_structure(self, node: Dict, current_path: str, offset: int = 0) -> str:
        """One page of a folder's own subfolders and files, folders first, each sorted by name.

        Args:
            node: The folder's ``directory_structure`` node.
            current_path: The folder as the caller named it.
            offset: The entry to start from.

        Returns:
            str: The page; a file's node says it is a file.
        """
        if _is_file(node):
            return f"'{current_path}' is a file, not a directory."

        folders, files = [], []
        for name, value in sorted(node.items()):
            (files if _is_file(value) else folders).append(self._entry_line(name, value))
        return _listing_page(f"File structure at '{current_path}':\n", folders, files, offset, "name_contains")

    def _format_matches(self, node: Dict, current_path: str, parts: List[str], name: str, offset: int) -> str:
        """One page of the files and folders below ``node`` whose names hold every word of ``name`` (D41).

        An entry's names are its own and those of the folders between it and
        ``node`` (not ``node``'s own path), each one a field of the match, so
        two words may be in a folder's name and a file's. A folder that
        matches is listed once, without its contents: everything below it
        matches too, and one line for it keeps a large matching folder from
        filling the page. Entries are listed by their full paths, folders
        first, each sorted name by name along the path (the order a folder's
        own listing uses, one level at a time).

        Args:
            node: The folder searched.
            current_path: That folder as the caller named it.
            parts: That folder's path from the root, one name per item.
            name: The checked ``name_contains`` value.
            offset: The entry to start from.

        Returns:
            str: The page, or that nothing has the name.
        """
        words = name_words(name)
        folders, files = [], []
        pending = [(node, ())]
        while pending:
            folder, trail = pending.pop()
            for key, value in folder.items():
                names = (*trail, key)
                if name_has_words(words, *names):
                    full_path = "/".join((*parts, *names))
                    (files if _is_file(value) else folders).append((names, self._entry_line(full_path, value)))
                elif not _is_file(value):
                    pending.append((value, names))
        if not folders and not files:
            return (
                f"No file or folder under '{current_path}' has '{name}' in its name. "
                "The search action's name_contains also looks in document titles."
            )
        header = (
            f"Files and folders under '{current_path}' whose names contain '{name}' "
            "(full paths; a matching folder is listed without its contents):\n"
        )
        return _listing_page(
            header,
            [line for _names, line in sorted(folders)],
            [line for _names, line in sorted(files)],
            offset,
            "add words to name_contains",
        )

    def _entry_line(self, label: str, value) -> str:
        """A listing's line for one entry: ``label (type, N tokens)`` for a file, ``label/ (N items)`` for a folder."""
        if not _is_file(value):
            return f"  {label}/ ({self._count_files(value)} items)"
        info_parts = []
        if isinstance(value, dict):
            if value.get("type", ""):
                info_parts.append(value["type"])
            if value.get("token_count", ""):
                info_parts.append(f"{value['token_count']} tokens")
        info = f" ({', '.join(info_parts)})" if info_parts else ""
        return f"  {label}{info}"

    def _count_files(self, node: Dict) -> int:
        count = 0
        for value in node.values():
            count += 1 if _is_file(value) else self._count_files(value)
        return count

    action_contracts = {
        "search": contract(
            scalar("string", "The matching passages, each labelled [n] with its source, or why none were found."),
            read_only=True,
        ),
        "list_files": contract(
            scalar(
                "string",
                "The folder's subfolders and files (or those below it whose names match), at most "
                f"{MAX_LIST_ENTRIES} per call, or why they could not be listed.",
            ),
            read_only=True,
        ),
        "list_documents": contract(
            scalar(
                "string",
                "How many documents match, their types, folders and dates, then one page of them with their "
                "document ids, or why they could not be listed.",
            ),
            read_only=True,
        ),
        "read_document": contract(
            scalar("string", "The passages of one document that match, each labelled [n], or why none was read."),
            read_only=True,
        ),
    }

    def get_actions_metadata(self):
        actions = [
            {
                "name": "search",
                "description": (
                    "Search the user's uploaded documents and knowledge base. "
                    "Use this before answering questions about their content. "
                    "Each result is labelled [n], its number among the answer's "
                    "sources, names its source document (title, path, date) and "
                    "shows the part of the passage that matched. You can call this "
                    "multiple times with different phrasings to improve coverage; "
                    "when a result comes from the right document but misses the "
                    "item asked about, read_document reads inside that document."
                ),
                "parameters": {
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "The search query. Be specific and focused.",
                            "filled_by_llm": True,
                            "required": True,
                        },
                    }
                },
            }
        ]

        # path_prefix and list_files only if directory structure exists
        has_structure = self.config.get("has_directory_structure", False)
        actions[0]["parameters"]["properties"].update(filter_parameters(has_structure))
        if has_structure:
            actions.append(list_files_action())
        actions += [list_documents_action(), read_document_action()]

        return actions

    def get_config_requirements(self):
        return {}


# Constants for building synthetic tools_dict entries
INTERNAL_TOOL_ID = "internal"


def filter_parameters(has_directory_structure: bool) -> Dict[str, Dict]:
    """The search action's document filter parameters (D28); ``path_prefix`` only for sources with a file tree.

    ``name_contains`` is offered for every source (D42): every document has a
    title, file name or path in the catalog, a file tree or not.

    Args:
        has_directory_structure: Whether the sources have a file tree to browse.

    Returns:
        dict: ``{name: parameter schema}``.
    """
    params: Dict[str, Dict] = {
        "name_contains": {
            "type": "string",
            # D50: the model may keep the name in ``query`` too; it is told only where the name goes.
            "description": (
                "Optional: search only documents whose title, file name or path contains these words (every "
                "word, in any order; case and separators such as - _ . are ignored). Use it when the question "
                "names a product, a model number or a document, and write `query` about what you need from "
                "that document."
            ),
            "filled_by_llm": True,
            "required": False,
        },
        "doc_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                f"Optional: search only these documents, by the document ids earlier results show, or by "
                f"their exact file names (at most {MAX_DOC_IDS})."
            ),
            "filled_by_llm": True,
            "required": False,
        },
        "date_from": {
            "type": "string",
            "description": (
                "Optional: only documents dated (last modified, else created) on or after this day, YYYY-MM-DD. "
                "Documents without a known date are left out."
            ),
            "filled_by_llm": True,
            "required": False,
        },
        "date_to": {
            "type": "string",
            "description": "Optional: only documents dated on or before this day, YYYY-MM-DD.",
            "filled_by_llm": True,
            "required": False,
        },
    }
    if has_directory_structure:
        params = {
            "path_prefix": {
                "type": "string",
                "description": (
                    "Optional: search only files whose path starts with this; end it with / for a folder. "
                    "Use list_files first to see available paths."
                ),
                "filled_by_llm": True,
                "required": False,
            },
            **params,
        }
    return params


def list_files_action() -> Dict:
    """The ``list_files`` action (D51), offered only for sources with a file tree.

    One definition for the tool's own metadata and for the synthetic
    ``tools_dict`` entry, as :func:`filter_parameters` is for search.

    Returns:
        dict: The action's name, description and parameter schema.
    """
    return {
        "name": "list_files",
        "description": (
            "Browse the file and folder structure of the knowledge base. "
            "Use this to see what files are available before searching. "
            "Optionally provide a path to browse a specific folder, or name_contains to find files and "
            f"folders by name in it and every folder below it. Lists at most {MAX_LIST_ENTRIES} entries per "
            "call; use offset for the rest."
        ),
        "parameters": {
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Optional: folder path to browse. Leave empty for root.",
                    "filled_by_llm": True,
                    "required": False,
                },
                "name_contains": {
                    "type": "string",
                    "description": (
                        "Optional: list only the files and folders, in this folder and every folder below it, "
                        "whose names contain these words (every word, in any order, in the file's name or the "
                        "names of the folders above it; case and separators such as - _ . are ignored). Lists "
                        "full paths; a matching folder is listed without its contents."
                    ),
                    "filled_by_llm": True,
                    "required": False,
                },
                "offset": {
                    "type": "integer",
                    "description": (
                        f"Optional: the entry to start from, for a listing longer than {MAX_LIST_ENTRIES} entries; "
                        "a cut listing ends with the offset to pass next. Leave empty to start at the first."
                    ),
                    "filled_by_llm": True,
                    "required": False,
                },
            }
        },
    }


def list_documents_action() -> Dict:
    """The ``list_documents`` action: the sources' documents from their catalog, with facets, one page at a time.

    Returns:
        dict: The action's name, description and parameter schema.
    """
    return {
        "name": "list_documents",
        "description": (
            "List the documents of the knowledge base by name, type, folder and date, from its document catalog. "
            "Use it for questions that list, count or compare documents, products, versions or reports, and to "
            "check whether a document of some kind exists. It answers with how many documents match, their types, "
            "folders and dates, then one page of matches, each with its path, title, type, date and document id "
            "(for search's doc_ids or read_document). Every filter is optional; they combine."
        ),
        "parameters": {
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Optional: words of the names to rank documents by; with no other filter only the "
                        "documents whose names match them well are listed."
                    ),
                    "filled_by_llm": True,
                    "required": False,
                },
                "name_contains": {
                    "type": "string",
                    "description": (
                        "Optional: only documents whose title, file name or path contains these words (every "
                        "word, in any order; case and separators such as - _ . are ignored)."
                    ),
                    "filled_by_llm": True,
                    "required": False,
                },
                "doc_type": {
                    "type": "string",
                    "description": "Optional: only documents of this type, such as pdf, docx or md.",
                    "filled_by_llm": True,
                    "required": False,
                },
                "path_prefix": {
                    "type": "string",
                    "description": "Optional: only documents whose path starts with this; end it with / for a folder.",
                    "filled_by_llm": True,
                    "required": False,
                },
                "date_from": {
                    "type": "string",
                    "description": "Optional: only documents dated on or after this day, YYYY-MM-DD.",
                    "filled_by_llm": True,
                    "required": False,
                },
                "date_to": {
                    "type": "string",
                    "description": "Optional: only documents dated on or before this day, YYYY-MM-DD.",
                    "filled_by_llm": True,
                    "required": False,
                },
                "offset": {
                    "type": "integer",
                    "description": (
                        "Optional: the match to start from, for the next page. Leave empty to start at the first."
                    ),
                    "filled_by_llm": True,
                    "required": False,
                },
            }
        },
    }


def read_document_action() -> Dict:
    """The ``read_document`` action: the passages inside one document that match a query.

    Returns:
        dict: The action's name, description and parameter schema.
    """
    return {
        "name": "read_document",
        "description": (
            "Read inside one document: returns the passages (a few lines of context each, labelled [n]) that "
            "best match query. Use it when the document is known, from search or list_documents, and a specific "
            "clause, table row, component, value or list inside it is needed. Write query with the words the "
            "document itself would use for the item, without the document's own name. Leave query empty to read "
            "the start of the document."
        ),
        "parameters": {
            "properties": {
                "file": {
                    "type": "string",
                    "description": (
                        "The document: its file name as results show it, a unique part of it, or its document id."
                    ),
                    "filled_by_llm": True,
                    "required": True,
                },
                "query": {
                    "type": "string",
                    "description": "Optional: words for the item sought inside the document.",
                    "filled_by_llm": True,
                    "required": False,
                },
            }
        },
    }


def build_internal_tool_entry(has_directory_structure: bool = False) -> Dict:
    """Build the tools_dict entry for InternalSearchTool.

    Dynamically includes list_files and path_prefix based on
    whether the sources have directory structure.
    """
    search_params = {
        "properties": {
            "query": {
                "type": "string",
                "description": "The search query. Be specific and focused.",
                "filled_by_llm": True,
                "required": True,
            }
        }
    }

    actions = [
        {
            "name": "search",
            "description": (
                "Search the user's uploaded documents and knowledge base. "
                "Use this to find relevant information before answering questions. "
                "Each result is labelled [n], its number among the answer's sources, names its "
                "document (title, path, date) and shows the part of the passage that matched. "
                "You can call this multiple times with different queries; when a result comes from "
                "the right document but misses the item asked about, read_document reads inside it."
            ),
            "active": True,
            "parameters": search_params,
        }
    ]

    search_params["properties"].update(filter_parameters(has_directory_structure))
    if has_directory_structure:
        actions.append({**list_files_action(), "active": True})
    actions += [{**list_documents_action(), "active": True}, {**read_document_action(), "active": True}]

    return {"name": "internal_search", "actions": actions}


# Keep backward compat
INTERNAL_TOOL_ENTRY = build_internal_tool_entry(has_directory_structure=False)


def sources_have_directory_structure(source: Dict) -> bool:
    """Check if any of the active sources have a ``directory_structure`` row."""
    active_docs = source.get("active_docs", [])
    if not active_docs:
        return False

    try:
        # TODO(pg-cutover): SourcesRepository.get_any requires ``user_id``
        # scoping, but callers in the agent build path don't always
        # thread the decoded token through here. Use a direct
        # short-lived SQL lookup instead of the repo until the call
        # sites are updated to propagate user context.
        from sqlalchemy import text as _text

        from docsgpt.storage.db.session import db_readonly

        if isinstance(active_docs, str):
            active_docs = [active_docs]

        with db_readonly() as conn:
            for doc_id in active_docs:
                try:
                    value = str(doc_id)
                    if len(value) == 36 and "-" in value:
                        row = conn.execute(
                            _text(
                                "SELECT directory_structure FROM sources "
                                "WHERE id = CAST(:id AS uuid)"
                            ),
                            {"id": value},
                        ).fetchone()
                    else:
                        row = conn.execute(
                            _text(
                                "SELECT directory_structure FROM sources "
                                "WHERE legacy_mongo_id = :lid"
                            ),
                            {"lid": value},
                        ).fetchone()
                    if row is not None and row[0]:
                        return True
                except Exception:
                    continue
    except Exception as e:
        logger.debug(f"Could not check directory structure: {e}")

    return False


def add_internal_search_tool(tools_dict: Dict, retriever_config: Dict) -> None:
    """Add the internal search tool to tools_dict if sources are configured.

    Shared by AgenticAgent and ResearchAgent to avoid duplicate setup logic.
    Mutates tools_dict in place.
    """
    source = retriever_config.get("source", {})
    has_sources = bool(source.get("active_docs"))
    if not retriever_config or not has_sources:
        return

    has_dir = sources_have_directory_structure(source)
    internal_entry = build_internal_tool_entry(has_directory_structure=has_dir)
    # The executor resolves a tool row by ``id``; the internal tool is synthetic
    # (no DB row), so stamp its sentinel id or _get_or_load_tool drops it with
    # ``tool_missing_row_id``.
    internal_entry["id"] = INTERNAL_TOOL_ID
    internal_entry["config"] = build_internal_tool_config(
        **retriever_config,
        has_directory_structure=has_dir,
    )
    tools_dict[INTERNAL_TOOL_ID] = internal_entry


def build_internal_tool_config(
    source: Dict,
    retriever_name: str = "classic",
    chunks: int = 6,
    doc_token_limit: int = 50000,
    sources: Optional[List[Dict]] = None,
    model_id: Optional[str] = None,
    model_user_id: Optional[str] = None,
    source_owner_id: Optional[str] = None,
    user_api_key: Optional[str] = None,
    agent_id: Optional[str] = None,
    llm_name: Optional[str] = None,
    api_key: Optional[str] = None,
    decoded_token: Optional[Dict] = None,
    request_id: Optional[str] = None,
    has_directory_structure: bool = False,
) -> Dict:
    """Build the config dict for InternalSearchTool."""
    return {
        "source": source,
        "retriever_name": retriever_name,
        "chunks": chunks,
        "doc_token_limit": doc_token_limit,
        # Per-source list threaded through to the Dispatcher in _get_retriever.
        "sources": sources or [],
        "model_id": model_id,
        "model_user_id": model_user_id,
        # The agent owner — the sources belong to them, so directory-structure
        # resolution uses this (a team member running a shared agent has a
        # different sub). Independent of the BYOM ``model_user_id``.
        "source_owner_id": source_owner_id,
        "user_api_key": user_api_key,
        "agent_id": agent_id,
        "llm_name": llm_name,
        "api_key": api_key,
        "decoded_token": decoded_token,
        "request_id": request_id,
        "has_directory_structure": has_directory_structure,
    }
