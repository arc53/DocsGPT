#!/usr/bin/env python3
"""Run the name-search questions against a source's retrieval test and report per group.

Each question of ``cases.json`` (``gen_corpus.py``) goes to
``POST /api/sources/<id>/search``, the production retrieval path for one
source, in one of three runs:

=========  ===================================================================
baseline   The question alone. The server runs with
           ``RETRIEVAL_NAME_LOOKUP_ENABLED=false``. Shows the failure.
explicit   The question with ``filter: {"name_contains": <code>}``. Shows the
           filter. A question that names nothing is sent without a filter.
automatic  The question alone, the server's name lookup on. Shows the lookup.
=========  ===================================================================

``baseline`` and ``automatic`` send the same request; the lookup is the
server's setting, so the run's name only labels the result. A baseline in
which a result is marked ``name_match`` is reported as a wrong setup.

Per group the report gives: the right document in the top k, the mean
reciprocal rank, how often the top hit is a sibling manual (same family,
another product) or any other product's manual, the share of results marked
``name_match``, the p50 and
p95 of the server's ``latency_ms``, and the share of questions that pass the
group's own rule (see ``README.md``). The follow-up questions need chat
history, which the retrieval test does not take; the answer run asks them.

``compare`` reads two result files and says, for the general and the
year-or-voltage questions, whether both runs returned the same chunks in the
same order: the name lookup must not change a question that names nothing.

Usage::

    python scripts/qa/name_search/run_retrieval.py baseline --source <id> --corpus <dir> --out base.json
    python scripts/qa/name_search/run_retrieval.py explicit --source <id> --corpus <dir> --out explicit.json
    python scripts/qa/name_search/run_retrieval.py compare base.json automatic.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

RUNS = ("baseline", "explicit", "automatic")

#: Report order; a group the cases file adds is appended.
GROUP_ORDER = (
    "title",
    "filename",
    "folder",
    "variant",
    "near_miss",
    "absent",
    "body_code",
    "general",
    "year_voltage",
)

#: The groups the name lookup must leave exactly as they are.
UNCHANGED_GROUPS = ("general", "year_voltage")

DEFAULT_API = "http://127.0.0.1:7091"


class ApiError(RuntimeError):
    """The API could not be reached or refused the setup of the run."""


def post_json(url: str, body: dict, token: Optional[str], timeout: float) -> tuple[int, dict, float]:
    """POST ``body`` as JSON.

    Args:
        url: The address.
        body: The request body.
        token: A bearer token, for an instance with authentication on.
        timeout: Seconds to wait.

    Returns:
        ``(status, parsed body, milliseconds)``. A body that is not a JSON object comes back as ``{}``.

    Raises:
        ApiError: The API did not answer.
    """
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - the operator's own API
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as err:
        status, raw = err.code, err.read()
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise ApiError(f"no answer from {url}: {err}") from err
    elapsed = (time.monotonic() - started) * 1000
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        parsed = {}
    return status, parsed if isinstance(parsed, dict) else {}, elapsed


def percentile(values: list[float], share: float) -> Optional[float]:
    """The nearest-rank percentile of ``values``.

    Args:
        values: The measurements.
        share: The percentile as a share, ``0.5`` for the median.

    Returns:
        The value, or ``None`` without measurements.
    """
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


class Corpus:
    """The generated corpus, as far as telling a right hit from a sibling's needs it."""

    def __init__(self, manifest: dict) -> None:
        self.documents = {doc["path"]: doc for doc in manifest["documents"]}

    def path_of(self, chunk: dict) -> Optional[str]:
        """The corpus path of a returned chunk's document.

        The chunk's ``source`` is its file's path in the source; an upload
        that kept the zip's name in front of it still ends with the corpus path.

        Args:
            chunk: A chunk of the search response.

        Returns:
            The path as the manifest has it, or ``None`` for a document the corpus does not have.
        """
        source = str(chunk.get("source") or "").replace("\\", "/")
        if source in self.documents:
            return source
        for path in self.documents:
            if source.endswith("/" + path):
                return path
        return None

    def family_of(self, path: Optional[str]) -> Optional[int]:
        """The family of the manual at ``path``, or ``None`` for anything that is not a product manual."""
        doc = self.documents.get(path or "")
        if not doc or doc.get("kind") != "manual":
            return None
        return doc["family"]


def chunk_identity(chunk: dict) -> str:
    """What makes a returned chunk the same chunk in another run.

    Args:
        chunk: A chunk of the search response.

    Returns:
        Its document id and chunk key, or a hash of its text when the store gave neither.
    """
    if chunk.get("chunk_key"):
        return f"{chunk.get('doc_id') or ''}:{chunk['chunk_key']}"
    return "text:" + hashlib.sha256(str(chunk.get("text") or "").encode("utf-8")).hexdigest()[:24]


def judge(case: dict, run: str, record: dict) -> bool:
    """Whether a question passes its group's rule.

    Args:
        case: The question.
        run: ``baseline``, ``explicit`` or ``automatic``.
        record: The question's result so far (``hits``, ``rank``, ``filter``, ``total``, ``status``).

    Returns:
        ``True`` when it passes.
    """
    hits = record["hits"]
    if case["group"] == "absent":
        if run == "explicit":
            # 0 is "no document has that name"; null would be "not known".
            matched = (record.get("filter") or {}).get("matched_documents")
            return record["status"] == 200 and record["total"] == 0 and matched == 0
        return not any(hit["name_match"] for hit in hits)
    if record["rank"] is None:
        return False
    if case["group"] == "near_miss":
        if run == "explicit":
            # A substring match also finds the longer neighbour; nothing else may come back.
            return all(hit["path"] in case.get("substring_paths", case["expected_paths"]) for hit in hits)
        named = [hit for hit in hits if hit["name_match"]]
        if run == "automatic" and not named:
            return False
        return all(hit["path"] in case["expected_paths"] for hit in named)
    return True


def run_case(args: argparse.Namespace, corpus: Corpus, case: dict, retrieval: Optional[dict]) -> dict:
    """Ask one question and judge what came back.

    Args:
        args: The run's options.
        corpus: The corpus.
        case: The question.
        retrieval: An ad-hoc retrieval config to send, or ``None`` for the source's saved one.

    Returns:
        The question's result record.
    """
    body: dict[str, Any] = {"query": case["question"]}
    if retrieval is not None:
        body["retrieval"] = retrieval
    if args.run == "explicit" and case.get("name_contains"):
        body["filter"] = {"name_contains": case["name_contains"]}
    url = f"{args.api.rstrip('/')}/api/sources/{args.source}/search"
    status, answer, client_ms = post_json(url, body, args.token, args.timeout)
    chunks = answer.get("chunks") if isinstance(answer.get("chunks"), list) else []
    hits = []
    for index, chunk in enumerate(chunks, start=1):
        hits.append(
            {
                "rank": index,
                "path": corpus.path_of(chunk),
                "title": chunk.get("title"),
                "identity": chunk_identity(chunk),
                "score": chunk.get("score"),
                "name_match": chunk.get("name_match") is True,
            }
        )
    expected = case["expected_paths"]
    rank = next((hit["rank"] for hit in hits if hit["path"] in expected), None)
    family = case.get("family")
    top = hits[0]["path"] if hits else None
    record = {
        "id": case["id"],
        "group": case["group"],
        "question": case["question"],
        "sent_filter": body.get("filter"),
        "status": status,
        "message": answer.get("message") if status != 200 else None,
        # The name matches more than 200 documents (D46): an outcome of the filter, not a failed request.
        "too_broad": status == 400 and "documents have" in str(answer.get("message")),
        "total": len(hits),
        "latency_ms": answer.get("latency_ms"),
        "client_ms": round(client_ms, 1),
        "filter": answer.get("filter"),
        "rank": rank,
        # A manual of the same family for another product: what a question that names the kind of
        # device lands on. A question with the bare code lands on any family's manual.
        "top_sibling": (
            None
            if family is None or family < 0 or not expected
            else bool(hits) and top not in expected and corpus.family_of(top) == family
        ),
        "top_other_manual": (
            None if not expected else bool(hits) and top not in expected and corpus.family_of(top) is not None
        ),
        "hits": hits,
    }
    record["passed"] = judge(case, args.run, record)
    return record


def summarize(records: list[dict], groups: list[str]) -> dict[str, dict]:
    """The per-group numbers.

    Args:
        records: The questions' results.
        groups: The groups, in report order.

    Returns:
        ``{group: numbers}``; a number that does not apply to a group is ``None``.
    """
    summary: dict[str, dict] = {}
    for group in groups:
        rows = [record for record in records if record["group"] == group]
        if not rows:
            continue
        wanted = [row for row in rows if group != "absent"]
        siblings = [row["top_sibling"] for row in rows if row["top_sibling"] is not None]
        others = [row["top_other_manual"] for row in rows if row["top_other_manual"] is not None]
        hits = [hit for row in rows for hit in row["hits"]]
        latencies = [float(row["latency_ms"]) for row in rows if isinstance(row["latency_ms"], (int, float))]
        summary[group] = {
            "questions": len(rows),
            "in_top_k": sum(1 for row in wanted if row["rank"] is not None) / len(wanted) if wanted else None,
            "mrr": sum(1 / row["rank"] for row in wanted if row["rank"]) / len(wanted) if wanted else None,
            "top_sibling": sum(siblings) / len(siblings) if siblings else None,
            "top_other_manual": sum(others) / len(others) if others else None,
            "name_match": sum(1 for hit in hits if hit["name_match"]) / len(hits) if hits else None,
            "p50_ms": percentile(latencies, 0.5),
            "p95_ms": percentile(latencies, 0.95),
            "passed": sum(1 for row in rows if row["passed"]) / len(rows),
            "too_broad": sum(1 for row in rows if row["too_broad"]),
            "errors": sum(1 for row in rows if row["status"] != 200 and not row["too_broad"]),
        }
    return summary


def _share(value: Optional[float]) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def _number(value: Optional[float], digits: int = 0) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def markdown_table(result: dict) -> str:
    """The per-group report as a Markdown table.

    Args:
        result: A result as :func:`run` builds it.

    Returns:
        The table, one row per group.
    """
    k = result["k"]
    lines = [
        f"| Group | Questions | In top {k} | MRR | Top hit: sibling | Top hit: any wrong manual | name_match "
        "| p50 ms | p95 ms | Passed |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for group, numbers in result["groups"].items():
        lines.append(
            f"| {group} | {numbers['questions']} | {_share(numbers['in_top_k'])} | {_number(numbers['mrr'], 2)} "
            f"| {_share(numbers['top_sibling'])} | {_share(numbers['top_other_manual'])} "
            f"| {_share(numbers['name_match'])} "
            f"| {_number(numbers['p50_ms'])} | {_number(numbers['p95_ms'])} | {_share(numbers['passed'])} |"
        )
    return "\n".join(lines)


def check_lines(run_name: str, cases: list[dict], records: list[dict]) -> list[str]:
    """The two rules of the plan that are about name matches, spelled out with their counts.

    Args:
        run_name: ``baseline``, ``explicit`` or ``automatic``.
        cases: The questions asked.
        records: Their results, in the same order.

    Returns:
        One line per rule that has questions in this run.
    """
    lines = []
    near = [(case, record) for case, record in zip(cases, records) if case["group"] == "near_miss"]
    if near:
        named = [(case, hit) for case, record in near for hit in record["hits"] if hit["name_match"]]
        wrong = sum(1 for case, hit in named if hit["path"] not in case["expected_paths"])
        neighbour = sum(1 for case, hit in named if hit["path"] in case.get("near_miss_paths", []))
        lines.append(
            f"near_miss: {len(named)} results are marked name_match, {wrong} of them not the asked product's "
            f"manual ({neighbour} a near-miss neighbour's)."
        )
        if run_name == "explicit":
            outside = sum(
                1
                for case, record in near
                for hit in record["hits"]
                if hit["path"] not in case.get("substring_paths", case["expected_paths"])
            )
            both = sum(
                1
                for case, record in near
                if (record.get("filter") or {}).get("matched_documents") == len(case.get("substring_paths", []))
            )
            lines.append(
                f"near_miss, explicit: {outside} results are outside the code's substring matches; "
                f"matched_documents is the expected number for {both}/{len(near)} questions."
            )
    absent = [record for record in records if record["group"] == "absent"]
    if absent:
        named = sum(1 for record in absent for hit in record["hits"] if hit["name_match"])
        line = f"absent: {named} results are marked name_match"
        if run_name == "explicit":
            zero = sum(1 for record in absent if (record.get("filter") or {}).get("matched_documents") == 0)
            empty = sum(1 for record in absent if record["status"] == 200 and record["total"] == 0)
            line += f"; matched_documents is 0 for {zero}/{len(absent)} questions, and {empty} returned no result"
        lines.append(line + ".")
    return lines


def run(args: argparse.Namespace) -> int:
    """Run the questions and write the result.

    Args:
        args: The run's options.

    Returns:
        The exit code: 0 when every request was answered, 2 when the API refused the run.
    """
    corpus_dir = Path(args.corpus)
    cases_file = json.loads((corpus_dir / "cases.json").read_text(encoding="utf-8"))
    corpus = Corpus(json.loads((corpus_dir / "manifest.json").read_text(encoding="utf-8")))
    cases = [case for case in cases_file["cases"] if not case.get("answer_only")]
    if args.only:
        wanted = set(args.only.split(","))
        cases = [case for case in cases if case["group"] in wanted or case["id"] in wanted]
    skipped = sum(1 for case in cases_file["cases"] if case.get("answer_only"))

    # One request first: it loads the embedding model, and its answer holds the source's saved config.
    url = f"{args.api.rstrip('/')}/api/sources/{args.source}/search"
    status, probe, _ = post_json(url, {"query": "warm-up"}, args.token, args.timeout)
    if status != 200:
        raise ApiError(f"the source's retrieval test answered {status}: {probe.get('message') or probe}")
    saved = probe.get("retrieval") or {}
    retrieval: Optional[dict] = None
    if args.k or args.retriever:
        retrieval = dict(saved)
        if args.k:
            retrieval["chunks"] = args.k
        if args.retriever:
            retrieval["retriever"] = args.retriever
    used = retrieval or saved
    if args.run == "explicit":
        status, probe, _ = post_json(
            url, {"query": "warm-up", "filter": {"name_contains": "warm-up"}}, args.token, args.timeout
        )
        if status == 400 and "unknown fields" in str(probe.get("message")):
            raise ApiError("this API has no filter.name_contains yet (step 3 of the plan adds it)")

    started = datetime.now(timezone.utc)
    records = []
    for index, case in enumerate(cases, start=1):
        records.append(run_case(args, corpus, case, retrieval))
        if not args.quiet and (index % 20 == 0 or index == len(cases)):
            print(f"  {index}/{len(cases)} questions", file=sys.stderr)

    groups = [group for group in GROUP_ORDER if any(case["group"] == group for case in cases)]
    groups += sorted({case["group"] for case in cases} - set(groups))
    result = {
        "run": args.run,
        "api": args.api,
        "source_id": args.source,
        "started_at": started.isoformat(timespec="seconds"),
        "corpus": {key: cases_file.get(key) for key in ("seed", "manuals", "families")},
        "k": used.get("chunks"),
        "retrieval": used,
        "ad_hoc_retrieval": retrieval is not None,
        "questions": len(records),
        "skipped_answer_only": skipped,
        "groups": summarize(records, groups),
        "cases": records,
    }
    marked = sum(1 for record in records for hit in record["hits"] if hit["name_match"])
    result["name_match_results"] = marked
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")

    print(
        f"Run: {args.run}. Source {args.source}, retriever {used.get('retriever')}, k = {used.get('chunks')}, "
        f"{cases_file.get('manuals')} manuals, {len(records)} questions "
        f"({skipped} follow-ups left to the answer run)."
    )
    print()
    print(markdown_table(result))
    print()
    for line in check_lines(args.run, cases, records):
        print(line)
    errors = [record for record in records if record["status"] != 200 and not record["too_broad"]]
    broad = sum(1 for record in records if record["too_broad"])
    if broad:
        print(f"{broad} questions were refused because their name matches more than 200 documents (D46).")
    if errors:
        first = errors[0]
        print(f"{len(errors)} requests were refused; the first ({first['id']}): {first['status']} {first['message']}")
    if args.run == "baseline" and marked:
        print(f"WRONG SETUP: {marked} results are marked name_match, so the server's name lookup is on. "
              "A baseline needs RETRIEVAL_NAME_LOOKUP_ENABLED=false.")
    if args.run == "automatic" and not marked:
        print("No result is marked name_match: the server's name lookup looks off (RETRIEVAL_NAME_LOOKUP_ENABLED).")
    if args.out:
        print(f"Result: {args.out}")
    return 0


def compare(args: argparse.Namespace) -> int:
    """Say whether two runs returned the same results for the questions that name nothing.

    Args:
        args: The two result files and the groups to compare.

    Returns:
        0 when the groups are identical, 1 when a question differs.
    """
    first, second = (json.loads(Path(path).read_text(encoding="utf-8")) for path in (args.first, args.second))
    groups = args.groups.split(",")
    theirs = {record["id"]: record for record in second["cases"]}
    different = 0
    print(f"{first['run']} ({args.first}) against {second['run']} ({args.second})")
    if first.get("retrieval") != second.get("retrieval") or first.get("source_id") != second.get("source_id"):
        print("Note: the two runs used another source or another retrieval config.")
    for group in groups:
        rows = [record for record in first["cases"] if record["group"] == group]
        differing = []
        for record in rows:
            other = theirs.get(record["id"])
            mine = [(hit["identity"], hit["name_match"]) for hit in record["hits"]]
            if other is None or mine != [(hit["identity"], hit["name_match"]) for hit in other["hits"]]:
                differing.append(record["id"])
        different += len(differing)
        verdict = "identical" if rows and not differing else "DIFFERENT" if rows else "no questions"
        print(f"  {group}: {verdict} ({len(rows) - len(differing)}/{len(rows)} questions the same)")
        for case_id in differing:
            print(f"    {case_id}")
    return 1 if different else 0


def main(argv: Optional[list[str]] = None) -> int:
    """Run a named run, or compare two results.

    Args:
        argv: Command-line arguments; ``sys.argv`` when omitted.

    Returns:
        The exit code.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="run", required=True)
    for name in RUNS:
        sub = commands.add_parser(name, help=f"the {name} run")
        sub.add_argument("--source", required=True, help="id of the source the corpus was uploaded to")
        sub.add_argument("--corpus", required=True, help="directory with cases.json and manifest.json")
        sub.add_argument("--api", default=os.environ.get("DOCSGPT_API", DEFAULT_API), help="API base URL")
        sub.add_argument("--token", default=os.environ.get("DOCSGPT_TOKEN"), help="bearer token, with auth on")
        sub.add_argument("--k", type=int, help="chunks to ask for (default: the source's saved number)")
        sub.add_argument("--retriever", help="retriever to test with, e.g. hybrid (default: the source's saved one)")
        sub.add_argument("--only", help="comma-separated groups or question ids to run")
        sub.add_argument("--out", help="write the result JSON here")
        sub.add_argument("--timeout", type=float, default=120.0, help="seconds to wait for one answer")
        sub.add_argument("--quiet", action="store_true", help="no progress lines")
        sub.set_defaults(func=run)
    diff = commands.add_parser("compare", help="compare two result files")
    diff.add_argument("first", help="a result file")
    diff.add_argument("second", help="another result file")
    diff.add_argument("--groups", default=",".join(UNCHANGED_GROUPS), help="comma-separated groups to compare")
    diff.set_defaults(func=compare)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ApiError as err:
        print(f"Not run: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
