#!/usr/bin/env python3
"""Time the name lookup on a large source (D44 of the plan: is an index on the catalog needed?).

``--build`` writes a throwaway source into a pgvector database by SQL:
100,000 catalog rows and 300,000 chunks with random vectors, marked fully
cataloged, so the catalog answers for every chunk as it does for a source
ingested by this build. A third of the documents has its code only in the
title, a third only in the file name and a third only in a folder, as in
``gen_corpus.py``. Five documents share one code, and every title-only
document is an "Installation Manual", so ``manual`` matches far more than the
200 documents a name may match (D46).

Without ``--build`` or ``--clean`` the script times, 50 runs each, with the
product's own functions:

* the filter's catalog query (``lookup_documents``) for a unique code, for the
  code five documents share, for ``manual`` and for a code no document has;
* the automatic lookup's catalog query (``named_documents``) for a question
  with one code-like term and with five.

The limit: the lookup adds at most 50 ms at p95 for one term. The exit code is
1 when a catalog query for one term is over it.

With ``--api`` it also times whole retrieval-test calls
(``POST /api/sources/<id>/search``): a question that names the unique code, a
question that names nothing, the code as ``filter.name_contains``, and
``manual`` as the filter (refused with 400). Whether the automatic lookup is
on is the server's setting: run it once with ``RETRIEVAL_NAME_LOOKUP_ENABLED``
on and once off, with ``--label``, and compare the first row.

``--trigram`` times the same conditions written as ``LIKE`` over a trigram
index it creates for the run and drops after it, to show what an index would
buy. The product's condition (``strpos``, with the separators as a bind
parameter) cannot use such an index as it is written.

The database is named explicitly (``--dsn`` or ``NAME_SEARCH_DSN``) and is
never one called ``docsgpt``. ``--clean`` removes the source.

Usage::

    export NAME_SEARCH_DSN=postgresql://user:password@localhost:5432/docsgpt_namesearch
    python scripts/qa/name_search/scale.py --build
    python scripts/qa/name_search/scale.py --api http://127.0.0.1:7094 --label lookup-on --out scale-on.json
    python scripts/qa/name_search/scale.py --clean
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import psycopg

from run_retrieval import ApiError, percentile, post_json

SOURCE_NAME = "name-search-scale"
#: The throwaway source's id: always the same, so ``--clean`` finds what ``--build`` wrote.
SOURCE_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "docsgpt:scripts/qa/name_search/scale"))

RUNS = 50
LIMIT_MS = 50.0
VECTOR_SIZE = 768
BATCH_DOCUMENTS = 5000

#: A code one document has, the code five documents share, and one no document has.
UNIQUE_CODE = "S1050000"
SHARED_CODE = "QUINT5551"
ABSENT_CODE = "S9999999"
ONE_TERM_QUESTION = f"How do I set up {UNIQUE_CODE}?"
FIVE_TERM_QUESTION = f"Is the {UNIQUE_CODE} from 2023 on 230V the same as {SHARED_CODE} or the S1077777?"
PLAIN_QUESTION = "How do I reset the unit after a power failure?"

#: The catalog's name fields as one text, as ``docsgpt.retriever.filters.name_clause`` builds it, with
#: the separators as a constant: an expression index needs one.
_NAME_EXPRESSION = (
    "translate(lower(coalesce(title, '') || chr(10) || coalesce(filename, '') || chr(10) || coalesce(path, '')), "
    "' -_./\\', '')"
)
_TRIGRAM_INDEX = "name_search_scale_trgm_idx"


def database_name(dsn: str) -> str:
    """The database a DSN names.

    Args:
        dsn: A Postgres URI.

    Returns:
        The database name, ``""`` when the URI has none.
    """
    return urlsplit(dsn).path.lstrip("/")


def plain_dsn(dsn: str) -> str:
    """``dsn`` as psycopg reads it (an SQLAlchemy driver suffix such as ``+psycopg`` removed)."""
    scheme, _, rest = dsn.partition("://")
    return f"{scheme.split('+')[0]}://{rest}"


def connect(dsn: str) -> psycopg.Connection:
    """Open an autocommit connection.

    Args:
        dsn: The database.

    Returns:
        The connection.
    """
    return psycopg.connect(plain_dsn(dsn), autocommit=True)


def build(conn: psycopg.Connection, documents: int, chunks: int, user: str, model: str) -> None:
    """Write the throwaway source: its row, its catalog and its chunks.

    Args:
        conn: The database.
        documents: Catalog rows to write.
        chunks: Chunks per document.
        user: The source's owner, so the API's caller may search it.
        model: The embedding model the source's row names.
    """
    clean(conn, quiet=True)
    mark = {"done": True, "legacy": 0, "version": 2, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    stamped = {"documents_stamped": mark}
    conn.execute(
        "INSERT INTO sources (id, user_id, name, type, model, metadata, chunk_count, created_by) "
        "VALUES (%s, %s, %s, 'local', %s, %s::jsonb, %s, %s)",
        (SOURCE_ID, user, SOURCE_NAME, model, json.dumps(stamped), documents * chunks, user),
    )
    # Document n has the code S<1000000 + n>. By turns the code is only in the title, only in the file
    # name, only in a folder. The first five documents share SHARED_CODE instead.
    names = f"""
        SELECT n,
               md5('{SOURCE_ID}:' || n)::uuid AS id,
               CASE WHEN n <= 5 THEN '{SHARED_CODE}' ELSE 'S' || (1000000 + n) END AS code
        FROM generate_series(%(first)s::int, %(last)s::int) AS n
    """
    named = f"""
        SELECT n, id, code,
               CASE WHEN n <= 5 THEN 'sets/{SHARED_CODE}/part-' || n || '.md'
                    WHEN n %% 3 = 0 THEN 'library/doc-' || lpad(n::text, 7, '0') || '.html'
                    WHEN n %% 3 = 1 THEN 'files/' || code || '.md'
                    ELSE 'manuals/' || code || '/setup.md' END AS path,
               CASE WHEN n > 5 AND n %% 3 = 0 THEN code || ' Installation Manual' END AS own_title
        FROM ({names}) AS numbered
    """
    started = time.monotonic()
    for first in range(1, documents + 1, BATCH_DOCUMENTS):
        span = {"first": first, "last": min(documents, first + BATCH_DOCUMENTS - 1), "chunks": chunks}
        with conn.transaction():
            conn.execute(
                f"""
                INSERT INTO source_documents (id, source_id, doc_key, path, filename, title, indexed_at)
                SELECT id, '{SOURCE_ID}'::uuid, path, path, regexp_replace(path, '^.*/', ''),
                       coalesce(own_title, regexp_replace(path, '^.*/', '')), now()
                FROM ({named}) AS docs
                """,
                span,
            )
            # The reference to the outer row makes Postgres draw a new vector for every chunk.
            conn.execute(
                f"""
                INSERT INTO documents (text, embedding, metadata, source_id)
                SELECT 'Scale test passage ' || ordinal || ' of document ' || n
                           || '. Tighten the bolts, connect the supply and wait for the self-test to finish.',
                       (SELECT array_agg(random() - 0.5) FROM generate_series(1, {VECTOR_SIZE})
                         WHERE n IS NOT NULL AND ordinal IS NOT NULL)::vector,
                       jsonb_build_object(
                           'doc_id', id::text, 'doc_key', path, 'path', path, 'source', path,
                           'filename', regexp_replace(path, '^.*/', ''),
                           'title', coalesce(own_title, regexp_replace(path, '^.*/', '')),
                           'ordinal', ordinal, 'source_id', '{SOURCE_ID}', 'token_count', 24),
                       '{SOURCE_ID}'
                FROM ({named}) AS docs, generate_series(0, %(chunks)s::int - 1) AS ordinal
                """,
                span,
            )
        done = span["last"]
        if done % (BATCH_DOCUMENTS * 4) == 0 or done == documents:
            print(f"  {done:,}/{documents:,} documents ({time.monotonic() - started:.0f} s)", file=sys.stderr)
    conn.execute("ANALYZE source_documents")
    conn.execute("ANALYZE documents")
    print(f"Built source {SOURCE_ID}: {documents:,} catalog rows, {documents * chunks:,} chunks, "
          f"in {time.monotonic() - started:.0f} s.")


def clean(conn: psycopg.Connection, quiet: bool = False) -> None:
    """Remove the throwaway source and everything written for it.

    Args:
        conn: The database.
        quiet: Print nothing.
    """
    conn.execute(f"DROP INDEX IF EXISTS {_TRIGRAM_INDEX}")
    chunks = conn.execute("DELETE FROM documents WHERE source_id = %s", (SOURCE_ID,)).rowcount
    rows = conn.execute("DELETE FROM source_documents WHERE source_id = %s::uuid", (SOURCE_ID,)).rowcount
    conn.execute("DELETE FROM sources WHERE id = %s::uuid AND name = %s", (SOURCE_ID, SOURCE_NAME))
    if chunks or rows:
        # Give the space back to the tables' other rows.
        conn.execute("VACUUM (ANALYZE) documents")
        conn.execute("VACUUM (ANALYZE) source_documents")
    if not quiet:
        print(f"Removed source {SOURCE_ID}: {rows:,} catalog rows, {chunks:,} chunks.")


def timed(call: Callable[[], Any], runs: int = RUNS) -> tuple[list[float], Any]:
    """Time ``call``, after one run that is not counted.

    Args:
        call: What to time.
        runs: How many runs to count.

    Returns:
        ``(milliseconds per run, the last result)``.
    """
    result = call()
    times = []
    for _ in range(runs):
        started = time.perf_counter()
        result = call()
        times.append((time.perf_counter() - started) * 1000)
    return times, result


def row(name: str, times: list[float], note: str, limit: Optional[float] = None) -> dict:
    """One measurement of the report.

    Args:
        name: What was timed.
        times: Milliseconds per run.
        note: What the call returned.
        limit: The p95 it must stay under, if it has one.

    Returns:
        The measurement.
    """
    p95 = percentile(times, 0.95)
    return {
        "name": name,
        "runs": len(times),
        "p50_ms": round(percentile(times, 0.5) or 0, 1),
        "p95_ms": round(p95 or 0, 1),
        "limit_ms": limit,
        "passed": None if limit is None else (p95 or 0) <= limit,
        "result": note,
    }


def time_catalog() -> list[dict]:
    """Time the product's catalog queries on the throwaway source.

    Returns:
        The measurements.

    Raises:
        RuntimeError: The source is not built, or its catalog does not count as covering every chunk.
    """
    from docsgpt.retriever.filters import DocumentFilter, lookup_documents, name_candidates
    from docsgpt.retriever.name_lookup import TERM_CANDIDATES, code_terms, named_documents

    def lookup(name: str) -> Any:
        return lookup_documents(SOURCE_ID, DocumentFilter.parse(name_contains=name))

    probe = lookup(UNIQUE_CODE)
    if probe is None or not probe.complete:
        raise RuntimeError("the scale source is not built, or its catalog does not cover every chunk (--build)")

    out = []
    times, found = timed(lambda: lookup(UNIQUE_CODE))
    out.append(row(f"filter: unique code ({UNIQUE_CODE})", times, f"{len(found.ids)} document", LIMIT_MS))
    times, found = timed(lambda: lookup(SHARED_CODE))
    out.append(row(f"filter: code of 5 documents ({SHARED_CODE})", times, f"{len(found.ids)} documents", LIMIT_MS))
    times, found = timed(lambda: lookup("manual"))
    out.append(row("filter: manual (too broad, D46)", times, f"too_broad={found.too_broad}", LIMIT_MS))
    times, found = timed(lambda: lookup(ABSENT_CODE))
    out.append(row(f"filter: absent code ({ABSENT_CODE})", times, f"{len(found.ids)} documents", LIMIT_MS))

    one, five = code_terms(ONE_TERM_QUESTION), code_terms(FIVE_TERM_QUESTION)
    times, named = timed(lambda: named_documents(SOURCE_ID, one))
    out.append(row(f"automatic: 1 term {list(one)}", times, f"{len(named)} document named", LIMIT_MS))
    times, named = timed(lambda: named_documents(SOURCE_ID, five))
    out.append(row(f"automatic: 5 terms {list(five)}", times, f"{len(named)} documents named"))
    times, found = timed(lambda: name_candidates(SOURCE_ID, five, TERM_CANDIDATES + 1))
    counts = {term: len(rows) for term, rows in (found or {}).items()}
    out.append(row("automatic: 5 terms, the catalog query alone", times, f"candidates {counts}"))
    return out


def time_api(api: str, token: Optional[str], runs: int) -> list[dict]:
    """Time whole retrieval-test calls on the throwaway source.

    Args:
        api: The API's base URL.
        token: A bearer token, with authentication on.
        runs: How many calls to count per kind.

    Returns:
        The measurements: the client's time, with the server's own ``latency_ms`` in the note.
    """
    url = f"{api.rstrip('/')}/api/sources/{SOURCE_ID}/search"
    out = []
    for name, body in (
        ("search: question naming the unique code, no filter", {"query": ONE_TERM_QUESTION}),
        ("search: question naming nothing, no filter", {"query": PLAIN_QUESTION}),
        (
            "search: filter.name_contains = the unique code",
            {"query": ONE_TERM_QUESTION, "filter": {"name_contains": UNIQUE_CODE}},
        ),
        (
            "search: filter.name_contains = manual (400, D46)",
            {"query": PLAIN_QUESTION, "filter": {"name_contains": "manual"}},
        ),
    ):
        server: list[float] = []
        state: dict[str, Any] = {}

        def call(body: dict = body, server: list[float] = server, state: dict = state) -> None:
            status, answer, _ = post_json(url, body, token, 300.0)
            if isinstance(answer.get("latency_ms"), (int, float)):
                server.append(float(answer["latency_ms"]))
            chunks = answer.get("chunks") or []
            state.update(
                status=status,
                total=len(chunks),
                name_match=sum(1 for chunk in chunks if chunk.get("name_match")),
                matched=(answer.get("filter") or {}).get("matched_documents"),
            )

        times, _ = timed(call, runs)
        note = f"HTTP {state['status']}, {state['total']} chunks, {state['name_match']} name_match"
        if state["matched"] is not None:
            note += f", matched_documents {state['matched']}"
        if server:
            # The first call is the uncounted one.
            note += f"; server latency_ms p50 {percentile(server[1:], 0.5):.0f}, p95 {percentile(server[1:], 0.95):.0f}"
        out.append(row(name, times, note))
    return out


def time_trigram(conn: psycopg.Connection) -> list[dict]:
    """Time the name conditions as ``LIKE`` over a trigram index made for the run, then drop it.

    Args:
        conn: The database.

    Returns:
        The measurements, the index's build time and size in the first note.
    """
    conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    started = time.monotonic()
    conn.execute(f"CREATE INDEX {_TRIGRAM_INDEX} ON source_documents USING gin (({_NAME_EXPRESSION}) gin_trgm_ops)")
    built = time.monotonic() - started
    size = conn.execute(f"SELECT pg_size_pretty(pg_relation_size('{_TRIGRAM_INDEX}'))").fetchone()[0]
    out = []
    try:
        conn.execute("ANALYZE source_documents")
        for name, word, limit in (
            (f"trigram index: unique code ({UNIQUE_CODE})", UNIQUE_CODE, 201),
            (f"trigram index: code of 5 documents ({SHARED_CODE})", SHARED_CODE, 201),
            ("trigram index: manual (too broad)", "manual", 201),
            (f"trigram index: absent code ({ABSENT_CODE})", ABSENT_CODE, 201),
        ):
            pattern = "%" + word.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            query = (
                f"SELECT id FROM source_documents WHERE source_id = %s::uuid AND {_NAME_EXPRESSION} LIKE %s "
                f"LIMIT {limit}"
            )

            def fetch(query: str = query, pattern: str = pattern) -> list:
                return conn.execute(query, (SOURCE_ID, pattern)).fetchall()

            times, rows = timed(fetch)
            out.append(row(name, times, f"{len(rows)} rows", LIMIT_MS))
        out[0]["result"] += f"; index built in {built:.1f} s, {size}"
    finally:
        conn.execute(f"DROP INDEX IF EXISTS {_TRIGRAM_INDEX}")
    return out


def markdown_table(rows: list[dict]) -> str:
    """The measurements as a Markdown table.

    Args:
        rows: The measurements.

    Returns:
        The table.
    """
    lines = ["| What | p50 ms | p95 ms | Limit | Result |", "| --- | --- | --- | --- | --- |"]
    for item in rows:
        verdict = "-"
        if item["passed"] is not None:
            verdict = f"{'pass' if item['passed'] else 'FAIL'} ({item['limit_ms']:.0f} ms)"
        lines.append(f"| {item['name']} | {item['p50_ms']} | {item['p95_ms']} | {verdict} | {item['result']} |")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    """Build, time or clean the scale source.

    Args:
        argv: Command-line arguments; ``sys.argv`` when omitted.

    Returns:
        The exit code: 0, 1 when a one-term catalog query is over the limit, 2 when nothing was run.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dsn", default=os.environ.get("NAME_SEARCH_DSN"), help="the test database (or NAME_SEARCH_DSN)"
    )
    parser.add_argument("--build", action="store_true", help="write the throwaway source")
    parser.add_argument("--clean", action="store_true", help="remove the throwaway source")
    parser.add_argument("--documents", type=int, default=100_000, help="catalog rows to build (default: 100,000)")
    parser.add_argument("--chunks", type=int, default=3, help="chunks per document (default: 3)")
    parser.add_argument("--user", default="local", help="owner of the source (default: local)")
    parser.add_argument("--api", help="also time whole retrieval-test calls against this API")
    parser.add_argument("--api-runs", type=int, default=RUNS, help="calls to count per kind (default: 50)")
    parser.add_argument("--token", default=os.environ.get("DOCSGPT_TOKEN"), help="bearer token, with auth on")
    parser.add_argument(
        "--trigram", action="store_true", help="also time the conditions over a temporary trigram index"
    )
    parser.add_argument("--label", default="", help="a name for this run in the result, e.g. lookup-on")
    parser.add_argument("--out", help="write the result JSON here")
    args = parser.parse_args(argv)

    if not args.dsn:
        parser.error("name the test database with --dsn or NAME_SEARCH_DSN")
    name = database_name(args.dsn)
    if not name or name in ("docsgpt", "postgres"):
        print(
            f"Not run: the database is '{name}'. Point --dsn at a test database, never at 'docsgpt'.", file=sys.stderr
        )
        return 2

    # The product's functions read the database from the settings: point them at the same one,
    # before the package is imported.
    os.environ["POSTGRES_URI"] = args.dsn
    os.environ["PGVECTOR_CONNECTION_STRING"] = args.dsn
    os.environ.setdefault("AUTO_MIGRATE", "false")
    os.environ.setdefault("AUTO_CREATE_DB", "false")
    if importlib.util.find_spec("docsgpt") is None:
        sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    import docsgpt
    from docsgpt.core.settings import settings

    if database_name(settings.POSTGRES_URI or "") != name:
        print("Not run: the settings point at another database than --dsn.", file=sys.stderr)
        return 2

    with connect(args.dsn) as conn:
        if args.clean:
            clean(conn)
            return 0
        if args.build:
            build(conn, args.documents, args.chunks, args.user, settings.EMBEDDINGS_NAME)
            return 0
        try:
            rows = time_catalog()
            if args.api:
                rows += time_api(args.api, args.token, args.api_runs)
            if args.trigram:
                rows += time_trigram(conn)
        except (RuntimeError, ApiError) as err:
            print(f"Not run: {err}", file=sys.stderr)
            return 2
        sizes = conn.execute(
            "SELECT (SELECT count(*) FROM source_documents WHERE source_id = %s::uuid), "
            "(SELECT count(*) FROM documents WHERE source_id = %s)",
            (SOURCE_ID, SOURCE_ID),
        ).fetchone()

    result = {
        "label": args.label,
        "database": name,
        "source_id": SOURCE_ID,
        "catalog_rows": sizes[0],
        "chunks": sizes[1],
        "runs": RUNS,
        "limit_ms": LIMIT_MS,
        "code": str(Path(docsgpt.__file__).resolve().parent),
        "rows": rows,
    }
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(f"Scale{' (' + args.label + ')' if args.label else ''}: {sizes[0]:,} catalog rows, {sizes[1]:,} chunks, "
          f"database {name}, {RUNS} runs each. Code: {result['code']}")
    print()
    print(markdown_table(rows))
    print()
    failed = [item["name"] for item in rows if item["passed"] is False and not item["name"].startswith("trigram")]
    print(f"Limit ({LIMIT_MS:.0f} ms at p95 for one term): {'FAIL: ' + '; '.join(failed) if failed else 'pass'}")
    if args.out:
        print(f"Result: {args.out}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
