"""What anyone but the chat's owner reads of a request a turn stopped at (``person_requests/chat.py``)."""

import pytest

from docsgpt.person_requests.chat import is_request_turn, outside_card, outside_metadata


@pytest.mark.unit
class TestOutsideMetadata:
    def test_keeps_the_cards_status_title_and_deadline(self):
        card = {
            "id": "r1",
            "status": "open",
            "title": "Approve refund",
            "deadline": "2026-12-02T13:02:00+00:00",
            "asked": [{"user_id": "ann", "label": "ann@meridian.example"}],
        }

        assert outside_card(card) == {"status": "open", "title": "Approve refund", "deadline": card["deadline"]}
        assert outside_metadata({"person_request": card, "workflow_run_id": "run-1"}) == {
            "person_request": {"status": "open", "title": "Approve refund", "deadline": card["deadline"]},
            "workflow_run_id": "run-1",
        }

    def test_drops_a_requests_event_detail_and_record_but_not_other_events(self):
        metadata = {
            "continuation": True,
            "wake": {"source": "job", "label": "Export", "detail": "3 rows"},
            "wakes": [
                {"source": "job", "label": "Export", "detail": "3 rows"},
                {"source": "person_request", "label": "Approve refund", "detail": "Approve · ann@meridian.example"},
            ],
            "resumed_from": {"comment": "Checked"},
        }

        redacted = outside_metadata(metadata)

        assert redacted["wake"] == {"source": "job", "label": "Export", "detail": "3 rows"}
        assert redacted["wakes"] == [
            {"source": "job", "label": "Export", "detail": "3 rows"},
            {"source": "person_request", "label": "Approve refund"},
        ]
        assert "resumed_from" not in redacted
        # The stored metadata is untouched.
        assert metadata["wakes"][1]["detail"] == "Approve · ann@meridian.example"
        assert is_request_turn(metadata)

    def test_other_turns_pass_through(self):
        metadata = {"wake": {"source": "job", "detail": "done"}, "segments": []}

        assert outside_metadata(metadata) == metadata
        assert not is_request_turn(metadata)
        assert outside_metadata(None) is None
        assert not is_request_turn(None)
