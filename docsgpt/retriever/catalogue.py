"""A compact list of matching files for questions that ask for a list, from the document catalog.

"Which models have an MTBF report?" or "list all the test labs" needs every
matching file, and the top six passages name two or three of them. The file
names usually say what each file is (product, document type, date), and the
source's document catalog (``source_documents``, M03) holds every name. For a
question that reads as a list question (:func:`is_list_question`, a regular
expression, no model call), the hybrid retriever adds one entry: the files
whose names best match the question (:func:`select_rows`), grouped and
counted (:func:`render`), within :data:`TOKEN_BUDGET` tokens.

A source can say how its file names are built with ``retrieval.name_pattern``:
a regular expression with named groups (``(?P<product>[^_]+)_(?P<type>[^_]+)``)
matched against each file name. Its groups are then fields that both match the
question (weighted above the rest of the name) and group the list.

The same rows answer the search tool's ``list_documents`` action
(:func:`list_documents`), with filters instead of a question.
"""

from __future__ import annotations

import logging
import math
import posixpath
import re
import threading
import time
import uuid
from collections import Counter, OrderedDict
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.retriever.filters import (
    MAX_NAME_WORDS,
    NAME_SEPARATORS,
    DocumentFilter,
    _catalog_complete,
    _repair_pending,
    _sql_string,
    name_clause,
    name_has_words,
)
from docsgpt.retriever.labels import web_link
from docsgpt.vectorstore.lexical import query_terms, tokenize

if TYPE_CHECKING:
    from docsgpt.connectors.attribution import ConnectorLabelCache

logger = logging.getLogger(__name__)

#: A question that asks for a list, a count or a table (English only). The things it asks
#: for are plural: "What version of X supports Y?" asks for one.
LIST_QUESTION = re.compile(
    r"\b("
    r"list (out|all|of all|every)|(a|the|full|complete) list of|"
    r"(which|what) (\w+ ){0,3}(models|products|documents|files|reports|certificates|versions|labs|tests)\b|"
    r"how many|"
    r"all (the |of the )?(\w+ ){0,2}(models|products|documents|files|reports|tests|labs|laboratories|"
    r"certificates|versions)\b|"
    r"table of|tabular|in a table"
    r")",
    re.IGNORECASE,
)

#: A source needs this many documents before a list of them helps.
MIN_DOCUMENTS = 20

#: Most files selected, and the share of the best score a file needs.
MAX_SELECTED = 120
RELATIVE_FLOOR = 0.4

#: Most tokens the rendered list takes.
TOKEN_BUDGET = 1500

#: Above this many documents the rows are read already narrowed to the question's words.
PREFILTER_ABOVE = 5000

#: Seconds a source's rows stay cached in process, and how many sources are cached.
ROWS_TTL = 600
ROWS_CACHED_SOURCES = 32

#: ``name_pattern``: its longest form, the longest name it is matched against, and its time limit per name.
PATTERN_MAX_CHARS = 300
NAME_MAX_CHARS = 255
PATTERN_TIMEOUT = 0.05

#: Fielded BM25: saturation, length normalisation, and the weight of each field.
K1, B = 1.2, 0.5
NAME_WEIGHT, FOLDER_WEIGHT, PATTERN_WEIGHT = 1.0, 1.0, 1.5

#: Words of a list question that ask for the list rather than say what to list.
LIST_WORDS = frozenset(
    "list lists listed count number total table tabular which what many all every available have has".split()
)

#: Most rows ``list_documents`` reads, and its page sizes.
LIST_MAX_ROWS = 5000
LIST_DEFAULT_LIMIT = 50
LIST_MAX_LIMIT = 100

_MONTH = re.compile(r"^(\d{4})-(\d{2})(-\d{2})?$")


def is_list_question(question: Any) -> bool:
    """Whether ``question`` asks for a list, a count or a table of things."""
    return isinstance(question, str) and bool(LIST_QUESTION.search(question))


def compile_name_pattern(pattern: Any) -> Any:
    """Compile a source's ``name_pattern``, refusing one that can't name a field.

    Args:
        pattern: A regular expression with at least one named group, at most
            :data:`PATTERN_MAX_CHARS` characters.

    Returns:
        The compiled pattern (the ``regex`` module, which can time out).

    Raises:
        ValueError: It is not text, too long, does not compile, or has no named group.
    """
    import regex

    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("name_pattern must be a regular expression")
    if len(pattern) > PATTERN_MAX_CHARS:
        raise ValueError(f"name_pattern may be at most {PATTERN_MAX_CHARS} characters")
    try:
        compiled = regex.compile(pattern)
    except regex.error as err:
        raise ValueError(f"name_pattern does not compile: {err}") from None
    if not compiled.groupindex:
        raise ValueError("name_pattern needs at least one named group, such as (?P<product>...)")
    return compiled


@dataclass
class CatalogueRow:
    """One document of the catalog, as the list reads it.

    Attributes:
        id: The document id.
        source_id: Its source.
        title: Its title.
        filename: Its file name.
        path: Its path in the source.
        media_type: Its media type.
        date: Its origin date, ``YYYY-MM-DD``, when known.
        fields: The ``name_pattern`` groups its file name matched.
    """

    id: str
    source_id: str
    title: str = ""
    filename: str = ""
    path: str = ""
    media_type: str = ""
    date: str = ""
    fields: Dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        """The file name, else the last part of the path, else the title."""
        return self.filename or posixpath.basename(self.path) or self.title or self.id

    @property
    def folder(self) -> str:
        """The folder the document is in; ``""`` at the top level."""
        return posixpath.dirname(self.path.strip("/")) if self.path else ""

    @property
    def kind(self) -> str:
        """A short type: the file extension, else the media type's subtype."""
        ext = posixpath.splitext(self.name)[1].lstrip(".").lower()
        if ext and len(ext) <= 8:
            return ext
        return self.media_type.rsplit("/", 1)[-1].lower() if self.media_type else ""


def apply_pattern(rows: Sequence[CatalogueRow], pattern: Any) -> None:
    """Fill each row's ``fields`` from its file name with the compiled ``name_pattern``.

    A name the pattern times out on gets no fields.
    """
    if pattern is None:
        return
    for row in rows:
        name = row.name[:NAME_MAX_CHARS]
        try:
            match = pattern.search(name, timeout=PATTERN_TIMEOUT)
        except TimeoutError:
            logger.warning("name_pattern timed out on a file name of source %s", row.source_id)
            continue
        if match:
            row.fields = {key: value for key, value in match.groupdict().items() if value}


def _date_of(created: Any, modified: Any) -> str:
    """The origin date as ``YYYY-MM-DD``: modified, else created."""
    value = modified or created
    return value.date().isoformat() if hasattr(value, "date") else ""


_ROWS_CACHE: "OrderedDict[str, Tuple[float, List[CatalogueRow]]]" = OrderedDict()
_ROWS_LOCK = threading.Lock()


def _source_uuid(source_id: Any) -> Optional[str]:
    try:
        return str(uuid.UUID(str(source_id)))
    except ValueError:
        return None


def load_rows(
    source_id: str,
    flt: Optional[DocumentFilter] = None,
    *,
    words: Sequence[str] = (),
    limit: Optional[int] = None,
    require_complete: bool = True,
    exact_name: Optional[str] = None,
    verbatim_name: Optional[str] = None,
) -> Optional[Tuple[List[CatalogueRow], int]]:
    """The source's catalog rows, and how many documents it has.

    The whole catalog of a source is cached in process for :data:`ROWS_TTL`
    seconds. A source of more than :data:`PREFILTER_ABOVE` documents read for
    a question is narrowed to the names holding one of ``words`` first, with
    the catalog's trigram index.

    Args:
        source_id: The source.
        flt: Narrow the rows by name, path and date (``list_documents``); read in SQL.
        words: The question's words, for the prefilter.
        limit: Most rows read.
        require_complete: Answer only when the catalog covers every chunk.
        exact_name: Only documents whose file name, title or path, without its
            extension and compared as a name filter compares (``normalize_name``), is this.
        verbatim_name: Only documents whose file name, title or path is this, case aside.

    Returns:
        tuple | None: ``(rows, documents in the source)``; None when the
        catalog is not complete (and ``require_complete``), not a source, or unreadable.

    Raises:
        Exception: Only an error that ends the run.
    """
    from sqlalchemy import text

    from docsgpt.storage.db.session import db_readonly

    sid = _source_uuid(source_id)
    if sid is None:
        return None
    cacheable = flt is None and limit is None and require_complete and exact_name is None and verbatim_name is None
    if cacheable:
        with _ROWS_LOCK:
            hit = _ROWS_CACHE.get(sid)
            if hit and hit[0] > time.monotonic():
                return list(hit[1]), len(hit[1])
    params: Dict[str, Any] = {"sid": sid}
    where = ["source_id = CAST(:sid AS uuid)"]
    if exact_name is not None:
        separators = _sql_string(NAME_SEPARATORS)
        # The extension as ``posixpath.splitext`` reads it: the last dot of the base name, unless every
        # character before it is a dot (``.gitignore`` has none; ``notes..txt`` loses ``.txt``).
        stem = (
            "translate(lower(regexp_replace(coalesce({0}, ''), '(^|/)(\\.*[^/.][^/]*)\\.[^./]*$', '\\1\\2')), "
            "{1}, '')"
        )
        where.append(
            "(" + " OR ".join(f"{stem.format(column, separators)} = :exact" for column in ("filename", "title", "path"))
            + ")"
        )
        params["exact"] = exact_name
    if verbatim_name is not None:
        where.append("(lower(filename) = :verbatim OR lower(title) = :verbatim OR lower(path) = :verbatim)")
        params["verbatim"] = verbatim_name.lower()
    if flt is not None:
        if flt.doc_ids:
            where.append("id = ANY(CAST(:doc_ids AS uuid[]))")
            params["doc_ids"] = sorted(flt.doc_ids)
        if flt.name_contains:
            where.append(name_clause(flt.name_terms, params))
        if flt.path_prefix:
            escaped = flt.path_prefix.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("lower(path) LIKE :pattern ESCAPE '\\'")
            params["pattern"] = f"{escaped}%"
        day = "(COALESCE(origin_modified_at, origin_created_at) AT TIME ZONE 'UTC')::date"
        if flt.date_from:
            where.append(f"{day} >= CAST(:date_from AS date)")
            params["date_from"] = flt.date_from.isoformat()
        if flt.date_to:
            where.append(f"{day} <= CAST(:date_to AS date)")
            params["date_to"] = flt.date_to.isoformat()
    try:
        with db_readonly() as conn:
            head = conn.execute(
                text(
                    "SELECT (SELECT metadata -> 'documents_stamped' FROM sources WHERE id = CAST(:sid AS uuid)) "
                    "AS stamped, (SELECT count(*) FROM source_documents WHERE source_id = CAST(:sid AS uuid)) AS total"
                ),
                {"sid": sid},
            ).one()
            if require_complete and (_repair_pending(head.stamped) or not _catalog_complete(head.stamped)):
                return None
            total = int(head.total or 0)
            if flt is None and words and total > PREFILTER_ABOVE:
                clauses = [name_clause((word,), params, prefix=f"w{index}") for index, word in enumerate(words)]
                where.append("(" + " OR ".join(clauses) + ")")
            cap = f" LIMIT {int(limit)}" if limit else ""
            found = conn.execute(
                text(
                    "SELECT id::text AS id, title, filename, path, media_type, origin_created_at, origin_modified_at "
                    f"FROM source_documents WHERE {' AND '.join(where)} ORDER BY lower(coalesce(path, filename, title, "
                    f"'')), id{cap}"
                ),
                params,
            ).all()
    except Exception as exc:
        if is_budget_exhausted(exc):
            raise
        logger.warning("document catalogue lookup failed for %s", source_id, exc_info=True)
        return None
    rows = [
        CatalogueRow(
            id=row.id, source_id=sid, title=row.title or "", filename=row.filename or "", path=row.path or "",
            media_type=row.media_type or "", date=_date_of(row.origin_created_at, row.origin_modified_at),
        )
        for row in found
    ]
    if cacheable and not (words and total > PREFILTER_ABOVE):
        with _ROWS_LOCK:
            _ROWS_CACHE[sid] = (time.monotonic() + ROWS_TTL, rows)
            _ROWS_CACHE.move_to_end(sid)
            while len(_ROWS_CACHE) > ROWS_CACHED_SOURCES:
                _ROWS_CACHE.popitem(last=False)
        rows = list(rows)
    return rows, total


def _fields_of(row: CatalogueRow) -> Dict[str, Tuple[float, Counter]]:
    """A row's fields as terms: its name, its folders and each ``name_pattern`` group."""
    fields = {
        "name": (NAME_WEIGHT, Counter(tokenize(row.title) + tokenize(row.filename))),
        "folder": (FOLDER_WEIGHT, Counter(tokenize(row.folder.replace("/", " ")))),
    }
    for key, value in row.fields.items():
        fields[f"group:{key}"] = (PATTERN_WEIGHT, Counter(tokenize(value)))
    return fields


def _matches(terms: Counter, term: str) -> int:
    """How often ``term`` is in a field: exactly, or as the start of a code.

    ``ip`` matches ``ip67`` (letters, then only digits after them), and a term
    of three characters or more matches a longer code starting with it
    (``ridr`` matches ``ridr80fl60cwp``).
    """
    count = terms.get(term, 0)
    if count:
        return count
    for other, n in terms.items():
        if not other.startswith(term) or other == term:
            continue
        rest = other[len(term):]
        if (term.isalpha() and len(term) >= 2 and rest.isdigit()) or (
            len(term) >= 3 and any(char.isdigit() for char in other)
        ):
            count += n
    return count


def question_words(question: str) -> List[str]:
    """The words of a list question that say what to list (no list words, no framing).

    Words naming a kind of file ("report", "document") stay: a file name often says its kind.
    """
    from docsgpt.retriever.excerpts import FRAMING_WORDS

    framing = FRAMING_WORDS - {"report", "reports", "document", "documents", "file", "files"}
    return [term for term in query_terms(question) if term not in LIST_WORDS and term not in framing]


def score_rows(words: Sequence[str], rows: Sequence[CatalogueRow]) -> List[float]:
    """Fielded BM25 of each row for ``words``, times the share of the words it matches.

    Args:
        words: :func:`question_words`.
        rows: The rows.

    Returns:
        list: A score per row, 0 for a row that matches no word.
    """
    if not rows or not words:
        return [0.0] * len(rows)
    cards = [_fields_of(row) for row in rows]
    names = sorted({name for card in cards for name in card})
    lengths = {name: sum(sum(card[name][1].values()) for card in cards if name in card) / len(cards) for name in names}
    scores = [0.0] * len(rows)
    hit: List[set] = [set() for _ in rows]
    live: set = set()
    for name in names:
        for word in dict.fromkeys(words):
            counts = [_matches(card[name][1], word) if name in card else 0 for card in cards]
            df = sum(1 for n in counts if n)
            if not df:
                continue
            live.add(word)
            weight = math.log(1 + (len(rows) - df + 0.5) / (df + 0.5))
            for index, n in enumerate(counts):
                if not n:
                    continue
                boost, terms = cards[index][name]
                size = sum(terms.values()) or 1
                norm = K1 * (1 - B + B * size / max(lengths[name], 1e-9))
                scores[index] += boost * weight * n * (K1 + 1) / (n + norm)
                hit[index].add(word)
    if live:
        scores = [score * len(hit[index]) / len(live) for index, score in enumerate(scores)]
    return scores


def select_rows(words: Sequence[str], rows: Sequence[CatalogueRow]) -> List[CatalogueRow]:
    """The rows scoring at least :data:`RELATIVE_FLOOR` of the best, best first, at most :data:`MAX_SELECTED`."""
    scores = score_rows(words, rows)
    best = max(scores, default=0.0)
    if best <= 0:
        return []
    chosen = sorted((i for i, score in enumerate(scores) if score >= RELATIVE_FLOOR * best), key=lambda i: -scores[i])
    return [rows[i] for i in chosen[:MAX_SELECTED]]


def rows_for_prompt(
    rows: Sequence[CatalogueRow], links: Optional[ConnectorLabelCache] = None,
) -> Sequence[CatalogueRow]:
    """Apply each source's citation title fallback after matching, leaving cached rows intact.

    Args:
        rows: Documents about to be listed for the model.
        links: The retriever's attribution cache, or None for a standalone listing.

    Returns:
        The rows with hidden URL titles replaced by a file name or the untitled label.
    """
    linked = [i for i, row in enumerate(rows) if web_link(row.title)]
    if not linked:
        return rows
    if links is None:
        from docsgpt.connectors.attribution import ConnectorLabelCache

        links = ConnectorLabelCache()
    links.prefetch([rows[i].source_id for i in linked])
    shown = list(rows)
    for i in linked:
        row = rows[i]
        title = links.for_source(row.source_id, vars(row)).get("title")
        if title:
            # With no file name or path, the title also supplied the name and its pattern groups.
            if web_link(row.name):
                shown[i] = replace(row, title=title, filename=title, fields={})
            else:
                shown[i] = replace(row, title=title)
    return shown


def _row_line(row: CatalogueRow, group_key: Optional[str]) -> str:
    """One file of the list: its name, its other fields, its date."""
    extras = [f"{key}: {value}" for key, value in row.fields.items() if key != group_key]
    month = next((value for value in row.fields.values() if _MONTH.match(value.strip())), "")
    if row.date and not month:
        extras.append(row.date)
    if row.title and row.title != row.name and posixpath.splitext(row.name)[0] != row.title:
        extras.insert(0, f"title: {row.title}")
    return row.name + (f" ({', '.join(extras)})" if extras else "")


def render(
    selected: Sequence[CatalogueRow], total: int, budget: int = TOKEN_BUDGET, *,
    links: Optional[ConnectorLabelCache] = None,
) -> str:
    """The list as the model reads it: files grouped, a count per group, within ``budget`` tokens.

    Files are grouped by the first ``name_pattern`` group when the source has
    one, else by folder.

    Args:
        selected: The rows, best first.
        total: The source's document count.
        budget: Most tokens.
        links: The retriever's per-search attribution cache.

    Returns:
        str: The list, ending with how many files it leaves out when they don't fit.
    """
    from docsgpt.utils import num_tokens_from_string

    selected = rows_for_prompt(selected, links)
    group_key = next((key for row in selected for key in row.fields), None)
    groups: "OrderedDict[str, List[CatalogueRow]]" = OrderedDict()
    for row in sorted(selected, key=lambda r: ((r.fields.get(group_key) if group_key else r.folder) or "", r.name)):
        label = (row.fields.get(group_key) if group_key else row.folder) or ("(other)" if group_key else "(top level)")
        groups.setdefault(label, []).append(row)
    header = (
        f"Files whose names match the question: {len(selected)} of the {total} documents in this source "
        f"(from the file names, grouped by {group_key or 'folder'})."
    )
    lines = [header]
    used = num_tokens_from_string(header)
    shown = 0
    for label, rows in groups.items():
        head = f"- {label} ({len(rows)} file{'s' if len(rows) != 1 else ''}): "
        line = head + "; ".join(_row_line(row, group_key) for row in rows)
        cost = num_tokens_from_string(line)
        if used + cost <= budget:
            lines.append(line)
            used += cost
            shown += len(rows)
            continue
        # The group doesn't fit whole: as many of its files as fit, then stop.
        parts: List[str] = []
        cost = num_tokens_from_string(head)
        for row in rows:
            part = _row_line(row, group_key)
            part_cost = num_tokens_from_string(part) + 1
            if used + cost + part_cost > budget:
                break
            parts.append(part)
            cost += part_cost
        if parts:
            lines.append(head + "; ".join(parts))
            shown += len(parts)
        break
    if shown < len(selected):
        lines.append(f"{len(selected) - shown} more not shown.")
    return "\n".join(lines)


def catalogue_text(
    source_id: str, question: str, name_pattern: Optional[str] = None, *, links: Optional[ConnectorLabelCache] = None,
) -> Optional[str]:
    """The list of matching files for a list question about one source, or None when there is none to give.

    None when the question is no list question, the source's catalog is not
    complete or has fewer than :data:`MIN_DOCUMENTS` documents, or no file
    name matches.

    Args:
        source_id: The source.
        question: The query the source was searched with.
        name_pattern: The source's ``retrieval.name_pattern``.
        links: The retriever's per-search attribution cache.

    Returns:
        str | None: The rendered list.
    """
    if not is_list_question(question):
        return None
    words = question_words(question)
    if not words:
        return None
    loaded = load_rows(source_id, words=words)
    if loaded is None:
        return None
    rows, total = loaded
    if total < MIN_DOCUMENTS:
        return None
    if name_pattern:
        try:
            pattern = compile_name_pattern(name_pattern)
        except ValueError:
            logger.warning("Ignoring the invalid name_pattern of source %s", source_id)
            pattern = None
        rows = [CatalogueRow(**{**row.__dict__, "fields": {}}) for row in rows]
        apply_pattern(rows, pattern)
    selected = select_rows(words, rows)
    if not selected:
        return None
    return render(selected, total, links=links)


def _matches_type(row: CatalogueRow, doc_type: str) -> bool:
    """Whether ``doc_type`` names the row's type: its extension, its media type, or a pattern field."""
    wanted = doc_type.strip().lower().lstrip(".")
    return bool(wanted) and (
        wanted == row.kind
        or wanted in row.media_type.lower()
        or any(wanted in value.lower() for value in row.fields.values())
    )


def list_documents(
    source_ids: Sequence[str],
    *,
    query: Optional[str] = None,
    flt: Optional[DocumentFilter] = None,
    doc_type: Optional[str] = None,
    patterns: Optional[Dict[str, str]] = None,
    offset: int = 0,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """The catalog's documents of some sources, filtered, optionally ranked by a question, one page of them.

    Args:
        source_ids: The sources.
        query: Words to rank the files by name; only the files scoring well are kept
            when no other filter is set.
        flt: Name, path and date filters (``DocumentFilter``), applied in SQL.
        doc_type: A file type (``pdf``), media type or ``name_pattern`` field value.
        patterns: ``{source_id: name_pattern}``.
        offset: The first row of the page.
        limit: Rows per page (at most :data:`LIST_MAX_LIMIT`); :data:`LIST_DEFAULT_LIMIT` when None.

    Returns:
        dict: ``rows`` (the page), ``total`` (rows matching), ``documents``
        (documents in the sources), ``truncated`` (a source had more than
        :data:`LIST_MAX_ROWS` matches), ``facets`` (types and top folders of
        the matches), ``unavailable`` (sources with no catalog).
    """
    limit = max(1, min(int(limit or LIST_DEFAULT_LIMIT), LIST_MAX_LIMIT))
    rows: List[CatalogueRow] = []
    documents = 0
    truncated = False
    unavailable = []
    for source_id in source_ids:
        loaded = load_rows(source_id, flt, limit=LIST_MAX_ROWS + 1, require_complete=False)
        if loaded is None or not loaded[1]:
            unavailable.append(str(source_id))
            continue
        found, total = loaded
        documents += total
        if len(found) > LIST_MAX_ROWS:
            truncated = True
            found = found[:LIST_MAX_ROWS]
        pattern_text = (patterns or {}).get(str(source_id))
        if pattern_text:
            try:
                apply_pattern(found, compile_name_pattern(pattern_text))
            except ValueError:
                # A stored pattern this version refuses: the files are listed without its fields.
                logger.warning("Ignoring the invalid name_pattern of source %s", source_id)
        rows += found
    if doc_type:
        rows = [row for row in rows if _matches_type(row, doc_type)]
    if flt is not None and flt.name_contains:
        rows = [row for row in rows if name_has_words(flt.name_words, row.title, row.filename, row.path)]
    words = question_words(query) if query else []
    if words:
        scores = score_rows(words, rows)
        order = sorted(range(len(rows)), key=lambda i: -scores[i])
        narrowed = not (doc_type or (flt is not None and flt.active))
        best = max(scores, default=0.0)
        rows = [rows[i] for i in order if not narrowed or (best > 0 and scores[i] >= RELATIVE_FLOOR * best)]
    facets = {
        "types": Counter(row.kind or "unknown" for row in rows).most_common(10),
        "folders": Counter(row.folder or "(top level)" for row in rows).most_common(10),
        "dates": (min((row.date for row in rows if row.date), default=""),
                  max((row.date for row in rows if row.date), default="")),
    }
    return {
        "rows": rows[max(0, int(offset)):max(0, int(offset)) + limit],
        "total": len(rows),
        "documents": documents,
        "truncated": truncated,
        "facets": facets,
        "unavailable": unavailable,
        "offset": max(0, int(offset)),
        "limit": limit,
    }


def lookup_failed(source_id: str, loaded: Optional[Tuple[List[CatalogueRow], int]]) -> bool:
    """Whether a source's catalog could not be read, so nothing is known of its documents.

    Args:
        source_id: The source looked in.
        loaded: What ``load_rows`` returned for it with ``require_complete=False``.

    Returns:
        bool: False for an id that names no source: it has no documents.
    """
    return loaded is None and _source_uuid(source_id) is not None


def resolve_document(source_ids: Sequence[str], file: str, limit: int = 30) -> List[CatalogueRow]:
    """The documents a ``read_document`` call names: an exact file name, title or path first, else every name word.

    Args:
        source_ids: The sources.
        file: What the caller wrote: a file name, a title, a path or a part of one.
        limit: Most rows returned.

    Returns:
        list: The matching rows; several when the name is not unique.

    Raises:
        RuntimeError: Nothing matched, but a source's catalog could not be read.
    """
    from docsgpt.retriever.filters import normalize_name

    wanted = (file or "").strip()
    if not wanted:
        return []
    # The name as written first, case aside; then the exact name as a name filter compares it, so names
    # that differ only in separators (``.gitignore``, ``gitignore.md``) or extension come after one written
    # as asked; whatever their length or how many names hold them.
    target = normalize_name(posixpath.splitext(wanted)[0])
    unread = False
    for lookup in ({"verbatim_name": wanted}, {"exact_name": target} if target else None):
        if lookup is None:
            continue
        exact: List[CatalogueRow] = []
        for source_id in source_ids:
            loaded = load_rows(source_id, limit=limit + 1, require_complete=False, **lookup)
            unread = unread or lookup_failed(source_id, loaded)
            if loaded:
                exact += loaded[0]
        if exact:
            return exact[:limit]
    # Else every word of the name, at most a name filter's number of them.
    rows: List[CatalogueRow] = []
    try:
        flt = DocumentFilter.parse(name_contains=" ".join(wanted[:200].split()[:MAX_NAME_WORDS]))
    except ValueError:
        flt = None
    for source_id in source_ids if flt is not None else ():
        loaded = load_rows(source_id, flt, limit=limit + 1, require_complete=False)
        unread = unread or lookup_failed(source_id, loaded)
        if loaded:
            rows += loaded[0]
    if not rows and unread:
        raise RuntimeError("a source's document catalogue could not be read")
    return rows[:limit]
