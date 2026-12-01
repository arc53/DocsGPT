"""A failed lookup of the secrets an owner chose to show the assistant is never read as "nothing shown".

``exposed_values`` stays lenient for the callers that only redact what they
can; the strict lookup raises, so a call is refused, its arguments withheld,
rather than run or recorded with a raw secret in them.
"""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import patch

import pytest

from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.monitors import secret_refs

SECRET = "whsec_" + "s" * 32
LIST_EXPOSED = "docsgpt.storage.db.repositories.trigger_links.TriggerLinksRepository.list_exposed"


def _rows(*rows):
    return patch(LIST_EXPOSED, return_value=list(rows))


def _broken():
    return patch(LIST_EXPOSED, side_effect=RuntimeError("db down"))


@pytest.fixture(autouse=True)
def _no_db():
    with patch("docsgpt.storage.db.session.db_readonly", lambda: nullcontext(None)):
        yield


def _open(sealed, user_id):
    if sealed == "broken":
        raise ValueError("unknown key")
    return sealed


@pytest.mark.unit
class TestTheLookup:
    def test_a_failed_read_raises_from_the_strict_lookup(self):
        with _broken(), pytest.raises(secret_refs.RedactionUnavailable):
            secret_refs.exposed_values_strict("alice")

    def test_a_failed_read_is_empty_for_the_lenient_lookup(self):
        with _broken():
            assert secret_refs.exposed_values("alice") == {}

    def test_one_unreadable_link_is_skipped_and_the_others_kept(self):
        rows = ({"ref": "AAAAAA", "secret_encrypted": "broken"}, {"ref": "BBBBBB", "secret_encrypted": SECRET})
        with _rows(*rows), patch("docsgpt.monitors.links.open_secret", _open):
            assert secret_refs.exposed_values_strict("alice") == {SECRET: secret_refs.reference("BBBBBB")}


@pytest.mark.unit
class TestTheExecutor:
    def test_the_call_is_refused_when_the_lookup_fails(self):
        executor = ToolExecutor(user="alice")
        with _broken():
            for arguments in ({"token": SECRET}, [SECRET], SECRET, {}):
                with pytest.raises(secret_refs.RedactionUnavailable):
                    executor._sealed(arguments)
            # What only redacts a result reads the failure as nothing shown, as before.
            assert executor.exposed_secrets() == {}

    def test_a_failure_is_not_kept_for_the_rest_of_the_turn(self):
        executor = ToolExecutor(user="alice")
        with _broken(), pytest.raises(secret_refs.RedactionUnavailable):
            executor._sealed({"token": SECRET})
        with _rows({"ref": "BBBBBB", "secret_encrypted": SECRET}), patch("docsgpt.monitors.links.open_secret", _open):
            assert executor._sealed({"token": SECRET}) == {"token": secret_refs.reference("BBBBBB")}

    def test_arguments_with_nothing_shown_pass_through(self):
        executor = ToolExecutor(user="alice")
        with _rows():
            assert executor._sealed({"title": "Bug"}) == {"title": "Bug"}
            assert executor._sealed({}) == {}
