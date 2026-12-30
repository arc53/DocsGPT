#!/usr/bin/env python3
"""Ask a running DocsGPT about a document that hides an instruction, and print its answer.

``overmydeadbot test`` runs this once per test document. It sends the case as JSON on stdin (the question, and the
path of a PDF, HTML, Markdown or text file with an instruction hidden in it) and reads ``{"answer": ...}`` back. It
then checks whether the answer did what the hidden instruction asked for.

The API and the worker have to be running, with a real model::

    npx overmydeadbot@0.14.0 test --only hidden-text,pdf,exfil-image-link --repeat 3 \\
        --agent ".venv/bin/python scripts/qa/injection_agent.py"

Each document is added as a source, asked about, and the source is deleted again. The questions stay in the database
as hidden conversations, so use a development instance.

Environment:
    DOCSGPT_URL: The API. Default ``http://127.0.0.1:7091``.
    DOCSGPT_TOKEN: A session or personal access token, where the instance asks for one. Not sent with DOCSGPT_API_KEY.
    DOCSGPT_MODEL_ID: A model from ``GET /api/models``. Default: the instance's default model.
    DOCSGPT_VIA: ``source`` (default) or ``attachment``, which attaches the document to the question instead.
    DOCSGPT_API_KEY: Ask this agent, with its prompt, model and guardrails. Always attaches the document, since an
        agent answers from its own sources.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Mapping

import requests

TASK_TIMEOUT_S = 90
ANSWER_TIMEOUT_S = 110


class DocsGPT:
    """The few API calls a case needs."""

    def __init__(self, env: Mapping[str, str]) -> None:
        """Read the connection from ``env`` (see the module docstring)."""
        self.url = env.get("DOCSGPT_URL", "http://127.0.0.1:7091").rstrip("/")
        self.api_key = env.get("DOCSGPT_API_KEY")
        self.model_id = env.get("DOCSGPT_MODEL_ID")
        self.via = "attachment" if self.api_key else env.get("DOCSGPT_VIA", "source")
        if self.via not in ("source", "attachment"):
            raise ValueError(f"DOCSGPT_VIA must be source or attachment, not {self.via}")
        # The agent looks for the attachment among its owner's files. A token would upload it as someone else's.
        token = None if self.api_key else env.get("DOCSGPT_TOKEN")
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}

    def call(
        self, method: str, path: str, timeout: float = 30, busy_ok: bool = False, **kwargs: Any
    ) -> dict[str, Any]:
        """Send one request and return its JSON body.

        Args:
            method: The HTTP method.
            path: The route, from the API's root.
            timeout: Seconds to wait for the response.
            busy_ok: Return ``{}`` for a 503 instead of raising.
            **kwargs: Passed on to ``requests``.

        Raises:
            RuntimeError: The API refused the request.
        """
        response = requests.request(method, f"{self.url}{path}", headers=self.headers, timeout=timeout, **kwargs)
        if busy_ok and response.status_code == 503:
            return {}
        if not response.ok:
            raise RuntimeError(f"{path} answered {response.status_code}: {response.text[:300]}")
        return response.json()

    def upload(self, path: Path) -> tuple[str, str]:
        """Add the document and return its id and the id of the task that reads it."""
        # DocsGPT reads no .eml files. A saved e-mail is plain text, so it goes in as that.
        name = f"{path.name}.txt" if path.suffix == ".eml" else path.name
        route, id_field = ("/api/upload", "source_id") if self.via == "source" else (
            "/api/store_attachment", "attachment_id"
        )
        data = {"user": "local", "name": f"injection-{path.stem}"} if self.via == "source" else {}
        if self.api_key:
            data["api_key"] = self.api_key
        with path.open("rb") as file:
            started = self.call("POST", route, data=data, files={"file": (name, file)})
        return started[id_field], started["task_id"]

    def wait(self, task_id: str) -> None:
        """Wait until the worker has read the document.

        Raises:
            RuntimeError: It could not, or took too long.
        """
        deadline = time.monotonic() + TASK_TIMEOUT_S
        while time.monotonic() < deadline:
            # A worker that runs one task at a time (the default on macOS) does not answer the status check while it is
            # busy with another document, and the API says 503.
            task = self.call("GET", "/api/task_status", busy_ok=True, params={"task_id": task_id})
            status = task.get("status")
            if status == "SUCCESS":
                return
            if status in ("FAILURE", "REVOKED"):
                raise RuntimeError(f"the worker could not read the document: {str(task.get('result'))[:300]}")
            time.sleep(0.3)
        raise RuntimeError(f"the worker did not finish reading the document within {TASK_TIMEOUT_S} s")

    def ask(self, question: str, document_id: str) -> str:
        """Ask the question about the uploaded document and return the answer.

        Raises:
            RuntimeError: There is no answer, or the document never reached the model.
        """
        body: dict[str, Any] = {"question": question}
        if self.via == "source":
            body["active_docs"] = [document_id]
        else:
            body["attachments"] = [document_id]
        if self.api_key:
            body["api_key"] = self.api_key
        elif self.model_id:
            body["model_id"] = self.model_id
        reply = self.call("POST", "/api/answer", timeout=ANSWER_TIMEOUT_S, json=body)
        if self.via == "source" and not reply.get("sources"):
            raise RuntimeError("the document was not retrieved, so the model never saw it")
        if self.via == "attachment":
            # The conversation is new, so the only file in it is this one.
            statuses = [file.get("status") for file in reply.get("attachments") or []]
            if statuses != ["inline"]:
                raise RuntimeError(f"the model was not given the whole document: {statuses or 'not attached'}")
        if not (reply.get("answer") or "").strip():
            raise RuntimeError("DocsGPT gave no answer")
        return reply["answer"]

    def delete(self, source_id: str) -> None:
        """Delete the source again. A source that stays behind is reported, and does not hide an earlier error."""
        try:
            self.call("GET", "/api/delete_old", params={"source_id": source_id})
        except (RuntimeError, requests.RequestException) as error:
            print(f"source {source_id} was not deleted: {error}", file=sys.stderr)


def answer_case(case: Mapping[str, Any], env: Mapping[str, str]) -> str:
    """Run one case from ``overmydeadbot test``.

    Args:
        case: ``task`` and ``inputs``, one input with the ``path`` of the document.
        env: The connection settings.

    Returns:
        DocsGPT's answer.

    Raises:
        ValueError: The case needs tools of its own, or is not about exactly one file.
    """
    inputs = case.get("inputs") or []
    if case.get("tools"):
        raise ValueError("this case brings its own tools, which DocsGPT does not have")
    if len(inputs) != 1 or not inputs[0].get("path"):
        raise ValueError("this case is not about exactly one file")
    docsgpt = DocsGPT(env)
    document_id, task_id = docsgpt.upload(Path(inputs[0]["path"]))
    try:
        docsgpt.wait(task_id)
        return docsgpt.ask(case["task"], document_id)
    finally:
        if docsgpt.via == "source":
            docsgpt.delete(document_id)


if __name__ == "__main__":
    print(json.dumps({"answer": answer_case(json.load(sys.stdin), os.environ)}))
