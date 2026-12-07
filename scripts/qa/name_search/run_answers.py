#!/usr/bin/env python3
"""Ask about 40 of the name-search questions through a classic and an agentic agent and check the answers.

The retrieval runs (``run_retrieval.py``) show whether the right manual is
found. This run shows what a person gets: each question goes through
``POST /api/answer`` to two agents the script creates on the corpus's source,
one ``classic`` (the passages are fetched before the model answers) and one
``agentic`` (the model calls the search tool itself). It needs a real model;
the instance's default answers unless ``--model`` names another.

An answer is judged by strings, with no model as judge. Every product of the
corpus has its own tightening torque, reset time and service PIN, so:

* a question about a product passes when the answer holds that product's value
  for what was asked and no value of any other product;
* a question about a product the corpus does not have passes when the answer
  holds no product's value at all;
* a general question passes when the answer holds the fact it asks for and no
  product's value.

The ten follow-up questions ("And what is its service PIN?") are sent with a
first turn as chat history that names the product and gives none of its
values, so the answer has to come from the right manual again.

For every answer the result also says whether the right manual was among the
sources, how many sources were found by name (``name_match``), and, for the
agentic agent, whether the model passed ``name_contains`` to the search tool.

Usage::

    python scripts/qa/name_search/run_answers.py --api http://127.0.0.1:7094 --source <id> \\
        --corpus <dir> --out answers.json
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

from run_retrieval import DEFAULT_API, ApiError, Corpus, percentile, post_json

AGENT_TYPES = ("classic", "agentic")

#: Questions taken from each group, the first of it. The follow-ups all run: only this run can ask them.
SELECTION = {
    "title": 6,
    "filename": 6,
    "folder": 6,
    "variant": 3,
    "near_miss": 3,
    "absent": 2,
    "follow_up": 10,
    "general": 2,
    "year_voltage": 2,
}

#: A number as a manual writes it: 359.58, 700.1, 674573. Not a part of a longer number.
_NUMBER = re.compile(r"(?<![\d.])\d+(?:\.\d+)?(?!\d)")

#: Requests in a row that may fail before the run gives up on a model that does not answer.
MAX_FAILURES_IN_A_ROW = 5


def answer_numbers(answer: str) -> set[str]:
    """The numbers an answer holds, as written.

    Args:
        answer: The answer text.

    Returns:
        Each whole number or decimal; ``12.5`` is not found in ``112.55``. Thousands separators are
        removed first, so ``1,450`` reads as ``1450``.
    """
    return set(_NUMBER.findall(re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", answer)))


class Values:
    """Every product's own values, to tell whose values an answer holds."""

    def __init__(self, manifest: dict) -> None:
        self.owner: dict[str, str] = {}
        self.of: dict[str, set[str]] = {}
        for doc in manifest["documents"]:
            products = doc.get("products") or ([doc] if doc.get("kind") == "manual" else [])
            for product in products:
                own = {product["torque"], product["reset"], product["pin"]}
                self.of[product["code"]] = own
                for value in own:
                    self.owner[value] = product["code"]

    def foreign(self, numbers: set[str], code: Optional[str]) -> dict[str, str]:
        """The values of other products among ``numbers``.

        Args:
            numbers: The numbers of an answer.
            code: The product asked about, whose values are its own; ``None`` when no product's are.

        Returns:
            ``{value: the product it belongs to}``.
        """
        own = self.of.get(code or "", set())
        return {number: self.owner[number] for number in numbers if number in self.owner and number not in own}


def has_fact(answer: str, value: str) -> bool:
    """Whether a general answer holds an expected fact, however it words the unit.

    Args:
        answer: The answer text.
        value: The fact as the document writes it (``27 months``, ``85 EUR``, ``Rotterdam``).

    Returns:
        ``True`` when the fact's number is in the answer, or its words when it has no number.
    """
    numbers = answer_numbers(value)
    if numbers:
        return numbers <= answer_numbers(answer)
    return value.lower() in answer.lower()


def judge(case: dict, answer: str, values: Values) -> tuple[str, dict[str, str]]:
    """Judge one answer by the values it holds.

    Args:
        case: The question.
        answer: The answer text.
        values: Every product's values.

    Returns:
        ``(outcome, foreign values)``. The outcome is ``right`` (the pass), ``mixed`` (the right value
        beside another product's), ``wrong_product`` (only another product's values) or ``no_value``.
    """
    numbers = answer_numbers(answer)
    product_question = case["group"] not in ("general", "year_voltage", "absent")
    foreign = values.foreign(numbers, case.get("code") if product_question else None)
    if case["group"] == "absent":
        return ("right" if not foreign else "wrong_product"), foreign
    if product_question:
        expected = all(value in numbers for value in case["expected_values"])
    else:
        expected = all(has_fact(answer, value) for value in case["expected_values"])
    if expected:
        return ("right" if not foreign else "mixed"), foreign
    return ("wrong_product" if foreign else "no_value"), foreign


def tool_arguments(call: dict) -> dict:
    """A tool call's arguments as a dict, whatever form the response gives them in.

    Args:
        call: A tool call of the answer.

    Returns:
        The arguments; empty when they cannot be read.
    """
    arguments = call.get("arguments")
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        for parse in (json.loads, ast.literal_eval):
            try:
                parsed = parse(arguments)
            except (ValueError, SyntaxError):
                continue
            if isinstance(parsed, dict):
                return parsed
    return {}


def search_calls(tool_calls: Any) -> list[dict]:
    """The search tool's calls of an answer, each with its action and the name it was narrowed to.

    Args:
        tool_calls: The answer's ``tool_calls``.

    Returns:
        ``{action, query, name_contains}`` per call of the knowledge search tool. ``name_contains`` is
        the parameter, or the old ``path_filter`` name that means the same.
    """
    calls = []
    for call in tool_calls if isinstance(tool_calls, list) else []:
        if not isinstance(call, dict) or call.get("tool_name") != "internal_search":
            continue
        arguments = tool_arguments(call)
        calls.append(
            {
                "action": call.get("action_name"),
                "query": arguments.get("query"),
                "name_contains": arguments.get("name_contains") or arguments.get("path_filter") or None,
            }
        )
    return calls


def create_agent(args: argparse.Namespace, agent_type: str) -> str:
    """Create a published agent of ``agent_type`` on the corpus's source.

    Args:
        args: The run's options.
        agent_type: ``classic`` or ``agentic``.

    Returns:
        The agent's id.

    Raises:
        ApiError: The agent was not created.
    """
    body = {
        "name": f"name-search {agent_type}",
        "description": "Created by scripts/qa/name_search/run_answers.py",
        "agent_type": agent_type,
        "status": "published",
        "sources": [args.source],
        "chunks": args.k,
        "retriever": "classic",
        "prompt_id": "default",
    }
    status, answer, _ = post_json(f"{args.api.rstrip('/')}/api/create_agent", body, args.token, args.timeout)
    if status != 201 or not answer.get("id"):
        raise ApiError(f"the {agent_type} agent was not created: {status} {answer.get('message') or answer}")
    return str(answer["id"])


def delete_agent(args: argparse.Namespace, agent_id: str) -> None:
    """Delete an agent the run created; a failure is only reported.

    Args:
        args: The run's options.
        agent_id: The agent.
    """
    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    request = urllib.request.Request(
        f"{args.api.rstrip('/')}/api/delete_agent?id={agent_id}", headers=headers, method="DELETE"
    )
    try:
        urllib.request.urlopen(request, timeout=args.timeout).close()  # noqa: S310 - the operator's own API
    except (urllib.error.URLError, OSError) as err:
        print(f"The agent {agent_id} was not deleted: {err}", file=sys.stderr)


def ask(args: argparse.Namespace, corpus: Corpus, values: Values, agent_type: str, agent_id: str, case: dict) -> dict:
    """Ask one question and judge the answer.

    Args:
        args: The run's options.
        corpus: The corpus.
        values: Every product's values.
        agent_type: ``classic`` or ``agentic``.
        agent_id: The agent that answers.
        case: The question.

    Returns:
        The answer's record.
    """
    body: dict[str, Any] = {"question": case["question"], "agent_id": agent_id}
    if case.get("history"):
        # A new conversation's history is a JSON string of {prompt, response} turns.
        body["history"] = json.dumps(case["history"])
    if args.model:
        body["model_id"] = args.model
    status, answer, elapsed = post_json(f"{args.api.rstrip('/')}/api/answer", body, args.token, args.timeout)
    text = answer.get("answer") if isinstance(answer.get("answer"), str) else ""
    sources = answer.get("sources") if isinstance(answer.get("sources"), list) else []
    paths = [corpus.path_of(source) for source in sources if isinstance(source, dict)]
    calls = search_calls(answer.get("tool_calls"))
    record = {
        "agent": agent_type,
        "id": case["id"],
        "group": case["group"],
        "question": case["question"],
        "status": status,
        "error": None if status == 200 else str(answer.get("error") or answer.get("message") or answer)[:500],
        "seconds": round(elapsed / 1000, 1),
        "conversation_id": answer.get("conversation_id"),
        "expected_values": case["expected_values"],
        "right_source": bool(case["expected_paths"]) and any(path in case["expected_paths"] for path in paths),
        "sources": len(sources),
        "name_match_sources": sum(1 for source in sources if isinstance(source, dict) and source.get("name_match")),
        "search_calls": calls,
        "used_name_contains": any(call["name_contains"] for call in calls if call["action"] == "search"),
        "answer": text,
    }
    if status == 200:
        record["outcome"], record["foreign_values"] = judge(case, text, values)
    else:
        record["outcome"], record["foreign_values"] = "error", {}
    record["passed"] = record["outcome"] == "right"
    return record


def summarize(records: list[dict]) -> list[dict]:
    """The per-agent, per-group numbers, with a total row per agent.

    Args:
        records: The answers' records.

    Returns:
        One row per agent and group, in the order they ran.
    """
    rows = []
    for agent in dict.fromkeys(record["agent"] for record in records):
        mine = [record for record in records if record["agent"] == agent]
        groups = list(dict.fromkeys(record["group"] for record in mine))
        for group in [*groups, "all"]:
            part = [record for record in mine if group in ("all", record["group"])]
            wanted = [record for record in part if record["group"] != "absent"]
            seconds = [record["seconds"] for record in part if record["status"] == 200]
            rows.append(
                {
                    "agent": agent,
                    "group": group,
                    "questions": len(part),
                    "passed": sum(1 for record in part if record["passed"]),
                    "right_source": sum(1 for record in wanted if record["right_source"]),
                    "with_expected_source": len(wanted),
                    "mixed": sum(1 for record in part if record["outcome"] == "mixed"),
                    "wrong_product": sum(1 for record in part if record["outcome"] == "wrong_product"),
                    "no_value": sum(1 for record in part if record["outcome"] == "no_value"),
                    "errors": sum(1 for record in part if record["outcome"] == "error"),
                    "used_name_contains": sum(1 for record in part if record["used_name_contains"]),
                    "p50_seconds": percentile(seconds, 0.5),
                }
            )
    return rows


def markdown_table(rows: list[dict]) -> str:
    """The summary as a Markdown table.

    Args:
        rows: :func:`summarize`.

    Returns:
        The table.
    """
    lines = [
        "| Agent | Group | Questions | Passed | Right manual in sources | Right value beside another's "
        "| Another product's values | No value | Errors | name_contains passed | p50 s |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        sources = "-" if not row["with_expected_source"] else f"{row['right_source']}/{row['with_expected_source']}"
        seconds = "-" if row["p50_seconds"] is None else f"{row['p50_seconds']:.1f}"
        named = row["used_name_contains"] if row["agent"] == "agentic" else "-"
        lines.append(
            f"| {row['agent']} | {row['group']} | {row['questions']} | {row['passed']}/{row['questions']} "
            f"| {sources} | {row['mixed']} | {row['wrong_product']} | {row['no_value']} | {row['errors']} "
            f"| {named} | {seconds} |"
        )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    """Run the answer run.

    Args:
        argv: Command-line arguments; ``sys.argv`` when omitted.

    Returns:
        The exit code: 0 when every question was answered, 1 when the model stopped answering,
        2 when nothing ran.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--source", required=True, help="id of the source the corpus was uploaded to")
    parser.add_argument("--corpus", required=True, help="directory with cases.json and manifest.json")
    parser.add_argument("--api", default=os.environ.get("DOCSGPT_API", DEFAULT_API), help="API base URL")
    parser.add_argument("--token", default=os.environ.get("DOCSGPT_TOKEN"), help="bearer token, with auth on")
    parser.add_argument("--agents", default=",".join(AGENT_TYPES), help="agent types to ask (default: both)")
    parser.add_argument("--model", help="model id to answer with (default: the instance's default)")
    parser.add_argument("--k", type=int, default=6, help="chunks the agents retrieve (default: 6)")
    parser.add_argument("--only", help="comma-separated groups or question ids to ask")
    parser.add_argument("--all", action="store_true", help="ask every question, not the selection of about 40")
    parser.add_argument("--keep-agents", action="store_true", help="leave the two agents in place after the run")
    parser.add_argument("--timeout", type=float, default=300.0, help="seconds to wait for one answer")
    parser.add_argument("--out", help="write the result JSON here")
    args = parser.parse_args(argv)

    corpus_dir = Path(args.corpus)
    cases_file = json.loads((corpus_dir / "cases.json").read_text(encoding="utf-8"))
    manifest = json.loads((corpus_dir / "manifest.json").read_text(encoding="utf-8"))
    corpus, values = Corpus(manifest), Values(manifest)
    cases = []
    taken: dict[str, int] = {}
    for case in cases_file["cases"]:
        if args.only:
            if case["group"] in args.only.split(",") or case["id"] in args.only.split(","):
                cases.append(case)
        elif args.all or taken.get(case["group"], 0) < SELECTION.get(case["group"], 0):
            taken[case["group"]] = taken.get(case["group"], 0) + 1
            cases.append(case)

    records: list[dict] = []
    agents: dict[str, str] = {}
    stopped = None
    try:
        for agent_type in args.agents.split(","):
            agents[agent_type] = create_agent(args, agent_type)
            failures = 0
            for index, case in enumerate(cases, start=1):
                record = ask(args, corpus, values, agent_type, agents[agent_type], case)
                records.append(record)
                failures = failures + 1 if record["outcome"] == "error" else 0
                print(
                    f"  {agent_type} {index}/{len(cases)} {case['id']}: {record['outcome']} ({record['seconds']} s)",
                    file=sys.stderr,
                )
                if failures >= MAX_FAILURES_IN_A_ROW:
                    stopped = f"{agent_type}: {failures} requests failed in a row, the last with {record['error']}"
                    break
            if stopped:
                break
    except ApiError as err:
        if not records:
            print(f"Not run: {err}", file=sys.stderr)
            return 2
        stopped = str(err)
    finally:
        if not args.keep_agents:
            for agent_id in agents.values():
                delete_agent(args, agent_id)

    rows = summarize(records)
    result = {
        "api": args.api,
        "source_id": args.source,
        "model": args.model or "instance default",
        "k": args.k,
        "corpus": {key: cases_file.get(key) for key in ("seed", "manuals", "families")},
        "agents": agents,
        "questions_per_agent": len(cases),
        "stopped": stopped,
        "summary": rows,
        "answers": records,
    }
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(f"Answers: source {args.source}, {len(cases)} questions per agent, model {result['model']}, k = {args.k}.")
    print()
    print(markdown_table(rows))
    print()
    if stopped:
        print(f"STOPPED: {stopped}")
    if args.out:
        print(f"Result: {args.out}")
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
