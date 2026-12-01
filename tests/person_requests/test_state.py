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

    @pytest.mark.parametrize(
        ("typed", "number"),
        [("1,5", 1.5), ("-2,25", -2.25), (",5", 0.5), ("0,125", 0.125), ("0.125", 0.125), ("1.5", 1.5),
         ("2.3750", 2.375), ("2,3750", 2.375), ("1000", 1000), (" +7 ", 7), ("12,0", 12), (550, 550), (2.5, 2.5)],
    )
    def test_a_number_takes_a_decimal_comma_or_point(self, typed, number):
        values, errors = clean_field_values(FIELDS, {"amount": typed})
        assert errors == []
        assert values["amount"] == number

    @pytest.mark.parametrize(
        "typed",
        ["1,000", "12,500", "-1,000", "1,000,000", "1.000,50", "1,000.50", "1.000", "12.500", "-1.000", "2.375",
         "١,٠٠٠", "１,０００", "١٢,٥٠٠,٠٠٠"],
    )
    def test_a_thousands_separator_is_refused_not_read_as_a_decimal(self, typed):
        _, errors = clean_field_values(FIELDS, {"amount": typed})
        assert errors == ["Refund amount must be a number without thousands separators"]

    @pytest.mark.parametrize("typed", ["0x10", "Infinity", "-inf", "NaN", "1e3", "1_000", "1.2.3", "1,", "."])
    def test_anything_else_is_not_a_number(self, typed):
        _, errors = clean_field_values(FIELDS, {"amount": typed})
        assert errors == ["Refund amount must be a number"]

    # The answer form shows what a number is read as (`numberReadAs` in answerForm.tsx): its tests repeat these.
    @pytest.mark.parametrize(
        ("typed", "number"),
        [("1.0000", 1), ("1.10", 1.1), ("007", 7), ("-0", 0), (".5", 0.5), ("+7", 7),
         ("١٢", 12), ("１２", 12), ("٠,١٢٥", 0.125), ("１,５", 1.5), (" 1,5 ", 1.5), ("\x1c5\x1f", 5),
         ("1" * 30, 111111111111111105501764517888)],
    )
    def test_what_a_number_is_read_as(self, typed, number):
        values, errors = clean_field_values(FIELDS, {"amount": typed})
        assert errors == []
        assert values["amount"] == number and type(values["amount"]) is type(number)

    @pytest.mark.parametrize("typed", ["﻿5", "1" * 400, "۱٫۵"])
    def test_what_is_not_read_as_a_number(self, typed):
        _, errors = clean_field_values(FIELDS, {"amount": typed})
        assert errors == ["Refund amount must be a number"]

    def test_a_rendered_default_follows_the_same_rule(self):
        fields = [{**FIELDS[0], "default": "1,000"}]
        _, errors = clean_field_values(fields, {})
        assert errors == ["Refund amount must be a number without thousands separators"]

