"""A Research agent keeps a file an attachment control blocks from its steps and from its report.

It doesn't plan the files as the other agents do: a step opens them with the attachments tool, and the
report's request carries what was sent this turn. Everything but the model is real.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import Mock, patch

import pytest

from docsgpt.agents.research_agent import ResearchAgent
from docsgpt.llm.openai import OpenAILLM
from docsgpt.storage.db.repositories.agents import AgentsRepository
from docsgpt.storage.db.repositories.attachments import AttachmentsRepository
from docsgpt.storage.db.session import db_session
from tests.agents.test_workflow_step_wiki import OWNER, _calls, model  # noqa: F401  (fixture)

SECRET = "Project Nimbus ships in May."
CLEAN = "The office opens at nine."
WITHHELD = "withheld by a content policy"
RULES = {"enabled": True, "mode": "scan_all", "controls": [
    {"check": "denylist", "stage": "attachment", "action": "block", "settings": {"terms": ["Nimbus"]}},
]}


def _research(fake: Any, *reads: str) -> List[List[Dict[str, Any]]]:
    """Script a one-step research that opens ``reads``; returns the messages of every call, filled as it runs."""
    sent: List[List[Dict[str, Any]]] = []
    steps = [_calls("attachments_read", ref=ref) for ref in reads]

    def script(messages: List[dict], tools: List[str]) -> list:
        sent.append([dict(message) for message in messages])
        if tools:
            return steps.pop(0) if steps else ["found"]
        if '"complexity"' in str(messages[0]["content"]):
            return ['{"complexity": "simple", "steps": [{"query": "q", "rationale": "r"}]}']
        return ['{"needs_clarification": false}' if len(sent) == 1 else "report"]

    fake.script = script
    return sent


@pytest.mark.integration
@pytest.mark.fresh_db
class TestAChat:
    def _run(self, *now: tuple, earlier: tuple = ()) -> ResearchAgent:
        """A chat turn with the files ``now`` (name, type, text), after a turn that had ``earlier``."""
        from docsgpt.api.answer.services.stream_processor import StreamProcessor

        with db_session() as conn:
            agent_id = str(AgentsRepository(conn).create(
                OWNER, "Researcher", "published", key="k", agent_type="research", default_model_id="m",
                config={"guardrails": RULES},
            )["id"])
            files = AttachmentsRepository(conn)
            ids = [str(files.create(
                OWNER, name, f"/uploads/{name}", mime_type=mime, size=len(content), content=content, token_count=8,
                metadata={"extraction": {"status": "ok"}},
            )["id"]) for name, mime, content in (*earlier, *now)]
            before = files.list_for_planning(ids[:len(earlier)], OWNER)
        request = {"question": "q", "agent_id": agent_id, "attachments": ids[len(earlier):]}
        agent = StreamProcessor(request, {"sub": OWNER}).build_agent("q")
        agent.earlier_attachments = before
        assert {"answer": "report"} in list(agent.gen("q"))
        return agent

    def test_a_blocked_file_reaches_no_step_and_not_the_report(self, pg_engine, model):  # noqa: F811
        sent = _research(model, "F1", "F2", "F3")

        self._run(
            ("plan.txt", "text/plain", SECRET), ("hours.txt", "text/plain", CLEAN),
            earlier=(("old.txt", "text/plain", SECRET),),
        )

        assert "Nimbus" not in str(sent)
        read = [str(message["content"]) for message in sent[-2] if message["role"] == "tool"]
        assert [WITHHELD in result for result in read] == [True, True, False]
        assert CLEAN in read[2] and CLEAN in str(sent[-1])
        # No step has to open the file for the person to hear of it; the earlier one was named on its own turn.
        assert f"{WITHHELD}; tell the user they could not be used: plan.txt" in str(sent[-1])

    def test_a_blocked_photo_is_not_sent_with_the_report(self, pg_engine, model, monkeypatch):  # noqa: F811
        monkeypatch.setattr(OpenAILLM, "get_supported_attachment_types", lambda self: ["image/png"])
        monkeypatch.setattr(OpenAILLM, "_get_base64_image", lambda self, attachment: attachment["filename"])
        sent = _research(model)

        self._run(("plan.png", "image/png", SECRET), ("door.png", "image/png", CLEAN))

        assert "base64,door.png" in str(sent[-1])
        assert "base64,plan.png" not in str(sent[-1])


@pytest.mark.unit
def test_a_workflow_step_keeps_the_files_its_run_already_checked():
    """They come without their text, which a control that fails closed would withhold."""
    llm = Mock(get_supported_attachment_types=Mock(return_value=["application/pdf"]), model_id="m")
    file = {"id": "a1", "mime_type": "application/pdf", "path": "/uploads/hours.pdf"}
    agent = ResearchAgent(
        endpoint="stream", llm_name="openai", model_id="m", api_key="k", llm=llm, llm_handler=SimpleNamespace(),
        decoded_token={"sub": OWNER}, agent_config={"guardrails": {**RULES, "fail_open": False}}, attachments=[file],
    )
    with patch.object(agent.tool_executor, "get_tools", return_value={}):
        agent._setup_tools()
    assert agent.attachments == [file]
