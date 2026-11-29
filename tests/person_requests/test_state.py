"""What an answer puts in the run's state, and the checks on filled-in values."""

from __future__ import annotations

import pytest

from docsgpt.person_requests.state import (
    TEXT_MAX_CHARS,
    answer_output,
    answer_ref,
    clean_field_values,
    no_answer_output,
)

FIELDS = [
    {"key": "amount", "label": "Refund amount", "type": "number", "default": "600", "options": []},
    {"key": "method", "label": "Method", "type": "choice", "default": "", "options": ["Card", "Bank"]},
    {"key": "note", "label": "Note", "type": "long_text", "default": "", "options": []},
]


@pytest.mark.unit
class TestOutput:
    def test_an_answer(self):
        request = {
            "answers": [{"label": "Approve", "sourceHandle": "approve"}],
            "answer": "approve",
            "answered_by": "ann",
            "answered_at": "2026-11-29T10:30:00+00:00",
            "comment": "ok",
            "fields": FIELDS,
            "field_values": {"amount": 550, "method": "Card"},
        }
        assert answer_output(request, "ann@example.com") == {
            "answer": "Approve",
            "answer_id": "approve",
            "comment": "ok",
            "by": "ann@example.com",
            "by_id": "ann",
            "at": "2026-11-29T10:30:00+00:00",
            "amount": 550,
            "method": "Card",
            "note": None,
        }

    def test_no_answer(self):
        assert no_answer_output() == {"answer": None, "answer_id": "no_answer", "expired": True}


@pytest.mark.unit
class TestAnswerRef:
    ANSWERS = [{"label": "Approve", "sourceHandle": "approve"}, {"label": "Reject", "sourceHandle": "reject"}]

    def test_the_first_answer_says_so(self):
        request = {"answers": self.ANSWERS}
        assert answer_ref(request, "approve") == {"id": "approve", "label": "Approve", "is_first": True}
        assert answer_ref(request, "reject") == {"id": "reject", "label": "Reject", "is_first": False}

    def test_no_answer_is_none(self):
        assert answer_ref({"answers": self.ANSWERS}, None) is None
        assert answer_ref({"answers": []}, "approve") == {"id": "approve", "label": None, "is_first": False}


@pytest.mark.unit
class TestCleanFieldValues:
    def test_parses_and_fills_defaults(self):
        values, errors = clean_field_values(FIELDS, {"amount": "550.0", "method": "Bank", "note": "  fine "})
        assert errors == []
        assert values == {"amount": 550, "method": "Bank", "note": "fine"}
        values, errors = clean_field_values(FIELDS, None)
        assert errors == [] and values == {"amount": 600, "method": None, "note": None}

    def test_refuses_what_does_not_fit(self):
        _, errors = clean_field_values(FIELDS, {"amount": "lots", "method": "Cash", "extra": 1})
        assert "Unknown field: extra" in errors
        assert "Refund amount must be a number" in errors
        assert "Method must be one of: Card, Bank" in errors
        _, errors = clean_field_values([{"key": "t", "label": "T", "type": "text"}], {"t": "x" * (TEXT_MAX_CHARS + 1)})
        assert errors
        assert clean_field_values(FIELDS, ["not", "an", "object"])[1] == ["field_values must be an object"]

