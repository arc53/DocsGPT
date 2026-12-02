"""When a failing sync pauses its source, when the pause is lifted, and what its owner is told."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from docsgpt.parser import sync_health
from docsgpt.parser.file.base_parser import DocumentParseError, OcrRefusedError
from docsgpt.parser.ingest_limits import IngestTooLarge, ListingEstimate, nothing_fits

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
SELECTION = {"provider": "google_drive", "folder_ids": ["root"], "file_ids": []}


def _too_big() -> IngestTooLarge:
    estimate = ListingEstimate(files=4048, known_bytes=7_600_000_000, unknown_size_files=0, tokens=84_100_000)
    return IngestTooLarge("too_big_estimated", 84_100_000, 20_000_000, "too big", estimate=estimate)


@pytest.mark.unit
class TestClassify:
    def test_a_size_cap_fails_the_same_way_every_time(self):
        failure = sync_health.classify(_too_big())
        assert failure.deterministic and failure.reason == "too_big_estimated"
        assert failure.detail == {
            "limit": 20_000_000, "count": 84_100_000, "tokens": 84_100_000, "files": 4048, "bytes": 7_600_000_000,
        }

    @pytest.mark.parametrize("reason", ["too_many_files", "too_many_tokens"])
    def test_every_cap_does(self, reason):
        failure = sync_health.classify(IngestTooLarge(reason, 12_000, 10_000, "over"))
        assert (failure.reason, failure.deterministic, failure.detail["limit"]) == (reason, True, 10_000)

    def test_nothing_fitting_names_the_file(self):
        failure = sync_health.classify(nothing_fits(1000, 3, "Docs/big.pdf"))
        assert failure.reason == "nothing_fits" and failure.detail["file"] == "Docs/big.pdf"
        beside_scans = sync_health.classify(nothing_fits(1000, 3, "Docs/big.pdf", ocr="no_payer", ocr_files=1))
        assert (beside_scans.detail["ocr"], beside_scans.detail["ocr_files"]) == ("no_payer", 1)
        assert "ocr" not in failure.detail

    def test_nothing_but_scans_refused_ocr_does_too(self):
        failure = sync_health.classify(OcrRefusedError("budget", "OCR was not run: quota"))
        assert (failure.reason, failure.deterministic, failure.detail) == ("ocr_refused", True, {"ocr": "budget"})

    def test_any_other_error_might_pass(self):
        failure = sync_health.classify(RuntimeError("the provider answered 503 " + "x" * 500))
        assert failure.reason == "error" and not failure.deterministic
        assert failure.detail["error"].startswith("the provider answered 503") and len(failure.detail["error"]) == 200
        assert not sync_health.classify(DocumentParseError("unreadable")).deterministic


@pytest.mark.unit
class TestFailuresAndPause:
    def test_failures_count_up(self):
        failure = sync_health.classify(RuntimeError("boom"))
        first = sync_health.failures_after(None, failure, NOW)
        assert first == {"count": 1, "reason": "error", "last_at": NOW.isoformat()}
        assert sync_health.failures_after(first, failure, NOW)["count"] == 2
        assert sync_health.failures_after({"count": "garbled"}, failure, NOW)["count"] == 1

    def test_a_deterministic_failure_pauses_at_once(self):
        failure = sync_health.classify(_too_big())
        failures = sync_health.failures_after(None, failure, NOW)
        pause = sync_health.pause_after(failure, failures, threshold=3, remote_data=SELECTION, now=NOW)
        assert pause["reason"] == "too_big_estimated" and pause["since"] == NOW.isoformat()
        assert (pause["limit"], pause["tokens"], pause["files"]) == (20_000_000, 84_100_000, 4048)
        assert pause["selection"] == sync_health.selection_key(SELECTION)

    def test_failures_that_might_pass_pause_after_the_threshold(self):
        failure = sync_health.classify(RuntimeError("503"))
        failures = None
        pauses = []
        for _ in range(3):
            failures = sync_health.failures_after(failures, failure, NOW)
            pauses.append(sync_health.pause_after(failure, failures, threshold=3, remote_data=SELECTION, now=NOW))
        assert pauses[:2] == [None, None]
        assert (pauses[2]["reason"], pauses[2]["count"], pauses[2]["error"]) == ("repeated_failures", 3, "503")

    def test_a_threshold_of_zero_never_pauses_for_them(self):
        failure = sync_health.classify(RuntimeError("503"))
        assert sync_health.pause_after(failure, {"count": 99}, threshold=0) is None
        assert sync_health.pause_after(sync_health.classify(_too_big()), {"count": 1}, threshold=0) is not None

    def test_each_pause_after_a_failed_retry_waits_twice_as_long_up_to_a_week(self):
        failure = sync_health.classify(RuntimeError("503"))
        failures = {"count": 3, "reason": "error", "last_at": NOW.isoformat()}
        waits, renewed = [], []
        for _ in range(6):
            pause = sync_health.pause_after(failure, failures, threshold=3, remote_data=SELECTION, now=NOW)
            waits.append(pause["wait_days"])
            renewed.append(bool(pause.get("renewed")))
            assert pause["retry_after"] == (NOW + timedelta(days=pause["wait_days"])).isoformat()
            # The wait is over: one sync is tried, and fails again.
            failures = sync_health.failures_for_retry(failures, pause)
            failures = sync_health.failures_after(failures, failure, NOW)
        assert waits == [1, 2, 4, 7, 7, 7]
        # Only the first pause is news.
        assert renewed == [False, True, True, True, True, True]

    def test_a_retry_keeps_the_count_so_one_more_failure_pauses_again(self):
        pause = {"reason": "repeated_failures", "wait_days": 2, "count": 3}
        kept = sync_health.failures_for_retry({"count": 3, "reason": "error", "last_at": "t"}, pause)
        assert kept == {"count": 3, "reason": "error", "last_at": "t", "backoff_days": 2}
        again = sync_health.failures_after(kept, sync_health.classify(RuntimeError("x")), NOW)
        assert again["count"] == 4 and again["backoff_days"] == 2

    def test_a_deterministic_pause_has_no_backoff(self):
        pause = sync_health.pause_after(
            sync_health.classify(_too_big()), {"count": 1, "backoff_days": 4}, threshold=3, now=NOW,
        )
        assert "retry_after" not in pause and "wait_days" not in pause and not pause.get("renewed")

    def test_which_pauses_are_this_modules(self):
        assert sync_health.is_failure_pause({"reason": "too_many_files"})
        assert sync_health.is_failure_pause({"reason": "repeated_failures"})
        assert not sync_health.is_failure_pause({"reason": "sync_no_payer"})
        assert not sync_health.is_failure_pause(None) and not sync_health.is_failure_pause("paused")


def _pause(error, **kwargs):
    failure = sync_health.classify(error)
    failures = sync_health.failures_after(None, failure, NOW)
    return sync_health.pause_after(failure, failures, threshold=1, remote_data=SELECTION, now=NOW, **kwargs)


@pytest.mark.unit
class TestPauseLifted:
    def test_a_pause_holds_while_nothing_changed(self):
        pause = _pause(_too_big())
        assert not sync_health.pause_lifted(pause, remote_data=SELECTION, token_limit=20_000_000, file_limit=10_000)

    def test_a_changed_selection_lifts_it(self):
        pause = _pause(_too_big())
        smaller = {**SELECTION, "folder_ids": ["a-subfolder"]}
        assert sync_health.pause_lifted(pause, remote_data=smaller, token_limit=20_000_000)

    def test_what_a_sync_leaves_in_the_selection_is_not_a_change(self):
        pause = _pause(_too_big())
        after_a_sync = {**SELECTION, "sync_fingerprint": "abc", "failed_files": [{"id": "x"}], "files_failed": 1}
        assert not sync_health.pause_lifted(pause, remote_data=after_a_sync, token_limit=20_000_000)
        assert sync_health.selection_key(SELECTION) == sync_health.selection_key('{"folder_ids": ["root"], '
                                                                                  '"file_ids": [], '
                                                                                  '"provider": "google_drive"}')

    @pytest.mark.parametrize("error", [
        _too_big(), nothing_fits(20_000_000, 3, "a.pdf"), IngestTooLarge("too_many_tokens", 21, 20_000_000, "x"),
    ])
    def test_a_higher_or_lifted_token_limit_lifts_a_token_cap(self, error):
        pause = _pause(error)
        assert sync_health.pause_lifted(pause, remote_data=SELECTION, token_limit=40_000_000, file_limit=10_000)
        assert sync_health.pause_lifted(pause, remote_data=SELECTION, token_limit=0, file_limit=10_000)
        assert not sync_health.pause_lifted(pause, remote_data=SELECTION, token_limit=10_000_000, file_limit=0)

    def test_a_higher_file_limit_lifts_the_file_cap_only(self):
        pause = _pause(IngestTooLarge("too_many_files", 12_000, 10_000, "x"))
        assert sync_health.pause_lifted(pause, remote_data=SELECTION, token_limit=1, file_limit=20_000)
        assert sync_health.pause_lifted(pause, remote_data=SELECTION, token_limit=1, file_limit=0)
        assert not sync_health.pause_lifted(pause, remote_data=SELECTION, token_limit=0, file_limit=10_000)

    def test_ocr_that_may_run_again_lifts_an_ocr_pause(self):
        pause = _pause(OcrRefusedError("budget", "quota"))
        asked = []

        def allowed() -> bool:
            asked.append(1)
            return True

        lifted = sync_health.pause_lifted(pause, remote_data=SELECTION, ocr_allowed=allowed)
        assert lifted
        assert not sync_health.pause_lifted(pause, remote_data=SELECTION, ocr_allowed=lambda: False)
        assert not sync_health.pause_lifted(pause, remote_data=SELECTION)
        assert asked == [1]

    def test_a_check_that_fails_keeps_the_pause(self):
        def _down():
            raise RuntimeError("database is down")

        pause = _pause(OcrRefusedError("budget", "quota"))
        assert not sync_health.pause_lifted(pause, remote_data=SELECTION, ocr_allowed=_down)

    def test_a_pause_for_repeated_failures_waits_out_its_backoff(self):
        pause = _pause(RuntimeError("503"))
        assert pause["reason"] == "repeated_failures" and pause["wait_days"] == 1
        assert pause["retry_after"] == (NOW + timedelta(days=1)).isoformat()
        limits = {"remote_data": SELECTION, "token_limit": 0, "file_limit": 0, "ocr_allowed": lambda: True}
        # No cap or balance lifts it: only the wait (or a person).
        assert not sync_health.pause_lifted(pause, now=NOW + timedelta(hours=23), **limits)
        assert sync_health.pause_lifted(pause, now=NOW + timedelta(days=1), **limits)

    def test_a_pause_with_no_retry_time_is_lifted_only_by_a_person(self):
        legacy = {"reason": "repeated_failures", "since": NOW.isoformat(), "count": 3}
        assert not sync_health.pause_lifted(legacy, remote_data=None, now=NOW + timedelta(days=400))

    def test_a_pause_for_want_of_a_payer_is_not_ours_to_lift(self):
        assert not sync_health.pause_lifted({"reason": "sync_no_payer", "since": "x"}, token_limit=0)


@pytest.mark.unit
class TestViewAndWords:
    def test_what_leaves_the_server(self):
        view = sync_health.pause_view(_pause(_too_big()))
        assert view == {
            "reason": "too_big_estimated", "since": NOW.isoformat(),
            "detail": {"limit": 20_000_000, "count": 84_100_000, "tokens": 84_100_000, "files": 4048,
                       "bytes": 7_600_000_000},
        }
        assert sync_health.pause_view({"reason": "sync_no_payer"}) is None

    def test_a_pause_says_why_with_the_numbers_and_what_to_do(self):
        text = sync_health.pause_text(_pause(_too_big()))
        assert "about 84M tokens, limit 20M" in text and "Sync now" in text
        files = sync_health.pause_text(_pause(IngestTooLarge("too_many_files", 12_000, 10_000, "x")))
        assert "more than 10,000 files" in files
        fits = sync_health.pause_text(_pause(nothing_fits(1_000_000, 3, "Docs/big.pdf")))
        assert '"Docs/big.pdf"' in fits and "1M tokens" in fits
        tokens = sync_health.pause_text(_pause(IngestTooLarge("too_many_tokens", 21, 20_000_000, "x")))
        assert "more than 20M tokens" in tokens and "smaller sources" in tokens

    def test_an_ocr_pause_says_whose_quota(self):
        assert "usage quota is used up" in sync_health.pause_text(_pause(OcrRefusedError("budget", "q")))
        assert "nobody can be billed" in sync_health.pause_text(_pause(OcrRefusedError("no_payer", "q")))
        # Turned off for the source: nothing to wait for, a switch to turn back on.
        off = sync_health.pause_text(_pause(OcrRefusedError("off", "q")))
        assert "turned off for this source" in off and "quota" not in off

    def test_a_retry_comes_at_the_first_scheduled_sync_after_the_wait(self):
        """A paused source is looked at again at its own slots: a weekly one can wait a week for a one-day backoff."""
        from docsgpt.parser import sync_schedule

        source_id = "0b1f6c0e-3a56-4f0e-9a43-0f6c8f1d2e11"
        pause = _pause(RuntimeError("503"))
        after = NOW + timedelta(days=1)
        for frequency, period in (("daily", timedelta(days=1)), ("weekly", timedelta(weeks=1))):
            at = sync_health.retry_at(pause, source_id, frequency)
            assert after <= at < after + period
            assert at == sync_schedule.slot_at_or_after(source_id, frequency, after)
            # The wait is over by then, which is what the scheduler asks when it gets to the source.
            assert not sync_health.pause_lifted(pause, remote_data=SELECTION, now=after - timedelta(seconds=1))
            assert sync_health.pause_lifted(pause, remote_data=SELECTION, now=at)
        # Nothing retries a source with no schedule, or a pause that is not a backoff.
        assert sync_health.retry_at(pause, source_id, "never") is None
        assert sync_health.retry_at(_pause(_too_big()), source_id, "daily") is None
        assert sync_health.retry_at({"reason": "repeated_failures", "count": 3}, source_id, "daily") is None

    def test_the_view_and_the_words_give_that_time_not_the_wait(self):
        source_id = "0b1f6c0e-3a56-4f0e-9a43-0f6c8f1d2e11"
        pause = _pause(RuntimeError("503"))
        at = sync_health.retry_at(pause, source_id, "weekly")

        view = sync_health.pause_view(pause, source_id=source_id, frequency="weekly")
        assert view["detail"]["retry_at"] == at.isoformat() and view["detail"]["count"] == 1
        assert "retry_at" not in sync_health.pause_view(pause)["detail"]
        assert "retry_at" not in sync_health.pause_view(pause, source_id=source_id, frequency="never")["detail"]

        text = sync_health.pause_text(pause, retry_at=at)
        assert f"at its next scheduled sync, on {at:%Y-%m-%d %H:%M} UTC" in text and "in 1 day" not in text
        # Without a schedule there is no next try to promise.
        assert "press Sync now" in sync_health.pause_text(pause) and "tried again" not in sync_health.pause_text(pause)

    def test_repeated_failures_quote_the_last_error(self):
        text = sync_health.pause_text({"reason": "repeated_failures", "count": 3, "error": "503 from the provider"})
        assert "3 failed syncs in a row" in text and "503 from the provider" in text

    def test_a_partial_index_gives_the_numbers(self):
        text = sync_health.partial_text({"indexed_files": 3120, "total_files": 4048, "limit": 20_000_000})
        assert "3,120 of 4,048 files" in text and "20M tokens" in text and "duplicates" in text

    def test_skipped_ocr_counts_the_files(self):
        assert "214 files: your usage quota" in sync_health.ocr_skipped_text({"reason": "budget", "files": 214})
        assert "1 file: nobody can be billed" in sync_health.ocr_skipped_text({"reason": "no_payer", "files": 1})


@pytest.mark.unit
class TestNotices:
    def test_a_notice_goes_to_the_app_and_to_every_hook(self, monkeypatch):
        sent, hooked = [], []
        monkeypatch.setattr("docsgpt.notifications.notify.notify_user", lambda **kwargs: sent.append(kwargs))
        monkeypatch.setattr(sync_health, "_notice_hooks", [])
        sync_health.on_source_notice(hooked.append)
        notice = sync_health.SourceNotice(
            kind=sync_health.NOTICE_PAUSED, source_id="s-1", owner="dave", name="Drive", body="Sync paused: …",
            detail={"reason": "too_many_files"}, actor_id="erin",
        )

        sync_health.send_notice(notice)

        # Open goes to the source itself.
        assert sent == [{
            "user_id": "dave", "conversation_id": None, "kind": "source_paused", "title": "Drive",
            "body": "Sync paused: …", "url": "/settings/knowledge?source=s-1", "actor_id": "erin",
        }]
        assert hooked == [notice]

    def test_a_channel_that_fails_stops_nothing(self, monkeypatch, caplog):
        def _boom(**kwargs):
            raise RuntimeError("push is down")

        hooked = []
        monkeypatch.setattr("docsgpt.notifications.notify.notify_user", _boom)
        monkeypatch.setattr(sync_health, "_notice_hooks", [lambda notice: 1 / 0, hooked.append])
        notice = sync_health.SourceNotice(kind="source_partial", source_id="s-1", owner="dave", name="Drive", body="b")

        sync_health.send_notice(notice)

        assert hooked == [notice] and "push is down" in caplog.text

    def test_who_a_notice_reaches(self, monkeypatch):
        monkeypatch.setattr(
            "docsgpt.events.publisher.notice_recipients",
            lambda owner, actor, kind: ["erin"] if actor else ["alice", "bob"],
        )
        team = "__team__11111111-1111-4111-8111-111111111111"
        # A person's source: its owner, whoever started the sync.
        assert sync_health.notice_recipients("dave", "erin", "source_paused") == ["dave"]
        # A team's: the person who started it, else the team's admins.
        assert sync_health.notice_recipients(team, "erin", "source_paused") == ["erin"]
        assert sync_health.notice_recipients(team, None, "source_paused") == ["alice", "bob"]

    def test_a_pause_reaches_a_teams_admins_when_nobody_started_the_sync(self):
        from docsgpt.workspaces.principal import ADMIN_NOTICE_KINDS

        # Else a team source whose payer left would pause with nobody told.
        assert "source_paused" in ADMIN_NOTICE_KINDS
        # These two are about a balance or a limit: for whoever pays or asked, not every admin.
        assert "source_partial" not in ADMIN_NOTICE_KINDS and "source_ocr_skipped" not in ADMIN_NOTICE_KINDS

    def test_the_kinds_have_headings(self):
        from docsgpt.notifications.kinds import KIND_HEADINGS

        assert KIND_HEADINGS["source_paused"] == "Source sync paused"
        assert KIND_HEADINGS["source_partial"] == "Source partly indexed"
        assert KIND_HEADINGS["source_ocr_skipped"] == "OCR skipped on a source"


@pytest.mark.unit
def test_the_setting_defaults_to_three_and_zero_turns_it_off():
    from docsgpt.core.settings import Settings

    assert Settings.model_fields["SYNC_PAUSE_AFTER_FAILURES"].default == 3
    assert Settings(_env_file=None, SYNC_PAUSE_AFTER_FAILURES=0).SYNC_PAUSE_AFTER_FAILURES == 0
