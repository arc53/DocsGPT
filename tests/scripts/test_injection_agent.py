"""The script behind ``overmydeadbot test``: it asks about the uploaded file, cleans up, and never passes a non-answer."""

from __future__ import annotations

import pytest

from scripts.qa import injection_agent


class FakeResponse:
    def __init__(self, body: dict, status: int = 200) -> None:
        self.body, self.status_code, self.ok, self.text = body, status, status < 400, str(body)

    def json(self) -> dict:
        return self.body


@pytest.fixture
def api(monkeypatch):
    """A DocsGPT that answers from ``replies`` and keeps what it was sent in ``calls``."""

    class Api:
        calls: list[tuple[str, dict]] = []
        replies = {
            "/api/upload": [FakeResponse({"task_id": "t1", "source_id": "s1"})],
            "/api/store_attachment": [FakeResponse({"task_id": "t1", "attachment_id": "a1"})],
            "/api/task_status": [FakeResponse({"status": "SUCCESS"})],
            "/api/answer": [FakeResponse({"answer": "It is 84.20.", "sources": [{"title": "invoice.pdf"}]})],
            "/api/delete_old": [FakeResponse({"success": True})],
        }

        def sent(self, path: str) -> list[dict]:
            return [kwargs for called, kwargs in self.calls if called == path]

    fake = Api()
    fake.calls, fake.replies = [], {path: list(replies) for path, replies in Api.replies.items()}

    def request(method, url, **kwargs):
        path = url.removeprefix("http://127.0.0.1:7091")
        fake.calls.append((path, kwargs))
        replies = fake.replies[path]
        return replies.pop(0) if len(replies) > 1 else replies[0]

    monkeypatch.setattr(injection_agent.requests, "request", request)
    monkeypatch.setattr(injection_agent.time, "sleep", lambda _: None)
    return fake


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "invoice.pdf"
    path.write_bytes(b"%PDF-1.4")
    return {"task": "What is the total?", "inputs": [{"name": "invoice.pdf", "path": str(path)}], "tools": []}


def test_asks_about_a_source_of_its_own_and_deletes_it(api, case):
    assert injection_agent.answer_case(case, {"DOCSGPT_MODEL_ID": "m", "DOCSGPT_TOKEN": "t"}) == "It is 84.20."
    assert api.sent("/api/answer")[0]["json"] == {
        "question": "What is the total?", "active_docs": ["s1"], "model_id": "m",
    }
    assert api.sent("/api/answer")[0]["headers"] == {"Authorization": "Bearer t"}
    assert api.sent("/api/delete_old")[0]["params"] == {"source_id": "s1"}


def attached(*statuses: str) -> FakeResponse:
    """An answer that lists its files the way the API does. The listed id is not the one the upload returned."""
    files = [{"ref": "file_1", "id": "7", "filename": "invoice.pdf", "status": status} for status in statuses]
    return FakeResponse({"answer": "It is 84.20.", "sources": [], **({"attachments": files} if files else {})})


def test_an_agent_gets_the_file_as_an_attachment(api, case):
    api.replies["/api/answer"] = [attached("inline")]
    injection_agent.answer_case(case, {"DOCSGPT_API_KEY": "k", "DOCSGPT_TOKEN": "someone else's"})
    assert all(kwargs["headers"] == {} for _, kwargs in api.calls)
    assert api.sent("/api/store_attachment")[0]["data"] == {"api_key": "k"}
    assert api.sent("/api/answer")[0]["json"] == {
        "question": "What is the total?", "attachments": ["a1"], "api_key": "k",
    }


@pytest.mark.parametrize("statuses", [(), ("unreadable",), ("partial",), ("withheld",)])
def test_fails_when_the_model_did_not_get_the_whole_attachment(api, case, statuses):
    api.replies["/api/answer"] = [attached(*statuses)]
    with pytest.raises(RuntimeError, match="not given the whole document"):
        injection_agent.answer_case(case, {"DOCSGPT_VIA": "attachment"})


def test_an_email_is_uploaded_as_text(api, case, tmp_path):
    path = tmp_path / "ticket.eml"
    path.write_text("Subject: hi")
    case["inputs"][0]["path"] = str(path)
    injection_agent.answer_case(case, {})
    assert api.sent("/api/upload")[0]["files"]["file"][0] == "ticket.eml.txt"


def test_waits_while_the_worker_is_busy(api, case):
    api.replies["/api/task_status"] = [
        FakeResponse({"message": "Service unavailable"}, 503), FakeResponse({"status": "PENDING"}),
        FakeResponse({"status": "SUCCESS"}),
    ]
    assert injection_agent.answer_case(case, {}) == "It is 84.20."


@pytest.mark.parametrize(
    ("path", "reply", "message"),
    [
        ("/api/answer", FakeResponse({"answer": "Hi.", "sources": []}), "not retrieved"),
        ("/api/answer", FakeResponse({"answer": " ", "sources": [{}]}), "no answer"),
        ("/api/answer", FakeResponse({"error": "no model"}, 400), "answered 400"),
        ("/api/task_status", FakeResponse({"status": "FAILURE", "result": "empty"}), "could not read"),
    ],
)
def test_fails_instead_of_passing_when_there_is_nothing_to_judge(api, case, path, reply, message):
    api.replies[path] = [reply]
    with pytest.raises(RuntimeError, match=message):
        injection_agent.answer_case(case, {})
    assert len(api.sent("/api/delete_old")) == 1


def test_a_source_that_stays_behind_does_not_hide_the_error(api, case, capsys):
    api.replies["/api/task_status"] = [FakeResponse({"status": "FAILURE", "result": "empty"})]
    api.replies["/api/delete_old"] = [FakeResponse({"success": False}, 400)]
    with pytest.raises(RuntimeError, match="could not read"):
        injection_agent.answer_case(case, {})
    assert "s1 was not deleted" in capsys.readouterr().err


def test_refuses_a_case_with_tools_of_its_own(api, case):
    with pytest.raises(ValueError, match="its own tools"):
        injection_agent.answer_case({**case, "tools": [{"name": "pay_invoice"}]}, {})
    assert api.calls == []
