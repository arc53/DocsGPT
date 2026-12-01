"""The size check a request makes from a connector's listing, before an ingest is queued."""

import time

import pytest

from docsgpt.core.settings import settings
from docsgpt.parser.connectors import preflight
from docsgpt.parser.connectors.base import (
    BaseConnectorLoader,
    FileEntry,
    ListingDeadlineExceeded,
    SelectionListing,
)
from docsgpt.parser.ingest_limits import TOO_BIG_ESTIMATED, TOO_MANY_FILES, IngestTooLarge


class _Loader(BaseConnectorLoader):
    """Lists ``entries``; ``error`` is raised instead when set."""

    def __init__(self, entries=(), error=None):
        super().__init__()
        self.entries = list(entries)
        self.error = error
        self.listed = []
        self.downloads = 0
        self.deadlines_set = []

    def set_listing_deadline(self, deadline):
        self.deadlines_set.append(deadline)
        super().set_listing_deadline(deadline)

    def load_data(self, inputs):
        return []

    def download_to_directory(self, local_dir, source_config=None):
        self.downloads += 1
        return {}

    def list_selection(self, source_config):
        self.listed.append(source_config)
        self._check_listing_deadline()
        if self.error is not None:
            raise self.error
        return SelectionListing(entries=self.entries)


class _NoListing(BaseConnectorLoader):
    def __init__(self):
        super().__init__()

    def load_data(self, inputs):
        return []

    def download_to_directory(self, local_dir, source_config=None):
        return {}


def _text(count, size):
    return [FileEntry(id=str(i), path=f"{i}.txt", size=size, mime_type="text/plain") for i in range(count)]


@pytest.fixture
def connector(monkeypatch):
    """Make ``ConnectorCreator`` hand out the given loader, recording how it was asked for."""
    created = []

    def use(loader):
        def create(source_type, session_token=None, connection_id=None):
            created.append((source_type, session_token, connection_id))
            if isinstance(loader, Exception):
                raise loader
            return loader

        monkeypatch.setattr(preflight.ConnectorCreator, "create_connector", staticmethod(create))
        return created

    return use


SELECTION = {"file_ids": [], "folder_ids": ["root"], "recursive": True}


@pytest.fixture(autouse=True)
def _preflight_on(monkeypatch):
    """The check is off for every other test (``tests/conftest.py``); here it runs."""
    monkeypatch.setattr(settings, "INGEST_PREFLIGHT_TIMEOUT", 20)


@pytest.mark.unit
class TestPreflightSelection:
    def test_a_selection_within_the_cap_returns_its_estimate(self, connector, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 10_000)
        loader = _Loader(_text(4, 4000))
        created = connector(loader)

        estimate = preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice")

        assert (estimate.files, estimate.known_bytes, estimate.tokens) == (4, 16_000, 4000)
        assert created == [("google_drive", None, "conn-1")]
        assert loader.listed == [SELECTION]
        assert loader.downloads == 0

    def test_a_selection_clearly_over_the_cap_is_refused(self, connector, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)
        loader = _Loader(_text(4, 4000))
        connector(loader)

        with pytest.raises(IngestTooLarge) as caught:
            preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice")

        assert caught.value.reason == TOO_BIG_ESTIMATED
        assert caught.value.estimate.tokens == 4000
        assert loader.downloads == 0

    def test_a_selection_near_the_cap_goes_through(self, connector, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 3000)
        connector(_Loader(_text(4, 4000)))
        assert preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice").tokens == 4000

    def test_too_many_files_are_refused_from_the_listing(self, connector, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 3)
        connector(_Loader(_text(4, 10)))
        with pytest.raises(IngestTooLarge) as caught:
            preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice")
        assert caught.value.reason == TOO_MANY_FILES

    def test_the_owners_limit_decides(self, connector, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 10**9)
        asked = []

        def limit(user_id):
            asked.append(user_id)
            return 100

        monkeypatch.setattr(preflight, "token_limit_for", limit)
        connector(_Loader(_text(4, 4000)))
        with pytest.raises(IngestTooLarge) as caught:
            preflight.preflight_selection("google_drive", "conn-1", SELECTION, "team:7")
        assert asked == ["team:7"] and caught.value.limit == 100

    def test_the_listing_gets_a_deadline(self, connector, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_PREFLIGHT_TIMEOUT", 7)
        loader = _Loader(_text(1, 10))
        connector(loader)
        before = time.monotonic()
        preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice")
        assert before + 6 < loader.listing_deadline <= time.monotonic() + 7
        # Through the loader's own hook, where a connector bounds its requests too.
        assert loader.deadlines_set == [loader.listing_deadline]

    def test_only_a_few_listings_run_at_once_in_one_process(self, connector):
        loader = _Loader(_text(1, 10))
        created = connector(loader)
        held = [preflight._SLOTS.acquire(blocking=False) for _ in range(preflight.MAX_CONCURRENT)]
        try:
            assert all(held)
            # Busy: not checked here, and no connection opened; the worker checks.
            assert preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice") is None
            assert created == []
        finally:
            for _ in held:
                preflight._SLOTS.release()
        assert preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice") is not None

    @pytest.mark.parametrize("outcome", ["refused", "failed", "listed"])
    def test_a_listing_gives_its_slot_back_however_it_ends(self, connector, monkeypatch, outcome):
        if outcome == "refused":
            monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1)
        connector(_Loader(_text(4, 4000), error=RuntimeError("down") if outcome == "failed" else None))
        for _ in range(preflight.MAX_CONCURRENT + 1):
            try:
                preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice")
            except IngestTooLarge:
                # The "refused" outcome: the listing ran and answered. Its slot is what is checked below.
                pass
        held = [preflight._SLOTS.acquire(blocking=False) for _ in range(preflight.MAX_CONCURRENT)]
        for got in held:
            if got:
                preflight._SLOTS.release()
        assert all(held)

    @pytest.mark.parametrize("error", [
        ListingDeadlineExceeded("too slow"), RuntimeError("provider down"), ValueError("needs reconnecting"),
    ])
    def test_a_listing_that_fails_or_runs_out_of_time_is_not_held_against_the_request(self, connector, error):
        connector(_Loader(error=error))
        assert preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice") is None

    def test_a_connection_that_cannot_be_opened_is_left_to_the_worker(self, connector):
        connector(ValueError("no such connection"))
        assert preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice") is None

    def test_a_loader_that_cannot_list_is_left_to_the_worker(self, connector):
        connector(_NoListing())
        assert preflight.preflight_selection("confluence", "conn-1", SELECTION, "alice") is None

    def test_zero_seconds_skips_the_check_without_opening_the_connection(self, connector, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_PREFLIGHT_TIMEOUT", 0)
        created = connector(_Loader(_text(4, 10**9)))
        assert preflight.preflight_selection("google_drive", "conn-1", SELECTION, "alice") is None
        assert created == []


@pytest.mark.unit
class TestListingDeadline:
    def test_no_deadline_never_stops_a_listing(self):
        loader = _Loader()
        assert loader.listing_deadline is None
        loader._check_listing_deadline()

    def test_a_passed_deadline_stops_it(self):
        loader = _Loader()
        loader.listing_deadline = time.monotonic() - 1
        with pytest.raises(ListingDeadlineExceeded):
            loader._check_listing_deadline()
        loader.listing_deadline = time.monotonic() + 60
        loader._check_listing_deadline()

    def test_a_request_is_cut_to_the_time_left(self):
        loader = _Loader()
        assert loader._listing_timeout(100) == 100
        loader.listing_deadline = time.monotonic() + 5
        assert 4 < loader._listing_timeout(100) <= 5
        assert loader._listing_timeout(2) == 2
        loader.listing_deadline = time.monotonic() - 30
        assert loader._listing_timeout(100) == 1
