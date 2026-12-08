"""The size estimate made from a connector listing, and the check that refuses a selection clearly over the cap."""

import pytest

from docsgpt.core.settings import settings
from docsgpt.parser import ingest_limits
from docsgpt.parser.connectors.base import FileEntry

TOO_BIG_ESTIMATED = ingest_limits.TOO_BIG_ESTIMATED
IngestTooLarge = ingest_limits.IngestTooLarge
ListingEstimate = ingest_limits.ListingEstimate
check_listing = ingest_limits.check_listing
estimate_listing = ingest_limits.estimate_listing
failure_fields = ingest_limits.failure_fields
refusal_body = ingest_limits.refusal_body
token_limit_for = ingest_limits.token_limit_for

MB = 1024 * 1024


def _entry(path, size, mime_type=None):
    return FileEntry(id=path, path=path, size=size, mime_type=mime_type)


def _tokens(path, size, mime_type=None):
    return estimate_listing([_entry(path, size, mime_type)]).tokens


@pytest.mark.unit
class TestEstimateFactors:
    @pytest.mark.parametrize("path, mime", [
        ("notes.txt", "text/plain"),
        ("README.md", "text/markdown"),
        ("data.csv", "text/csv"),
        ("data.json", "application/json"),
        ("script.py", None),
        ("unnamed", "text/x-rst"),
    ])
    def test_text_is_a_token_per_four_bytes(self, path, mime):
        assert _tokens(path, 4000, mime) == 1000

    @pytest.mark.parametrize("path, mime", [
        ("page.html", "text/html"), ("page.htm", None), ("page.xhtml", "application/xhtml+xml"),
    ])
    def test_html_is_half_markup(self, path, mime):
        assert _tokens(path, 4000, mime) == 4000 // ingest_limits.BYTES_PER_TOKEN["html"] == 500

    def test_office_files_weigh_less_per_byte_than_text(self):
        text = _tokens("a.txt", 400_000)
        word = _tokens("a.docx", 400_000)
        sheet = _tokens("a.xlsx", 400_000)
        slides = _tokens("a.pptx", 400_000)
        assert text > sheet > word > slides > 0
        assert word == 400_000 // ingest_limits.BYTES_PER_TOKEN["word"]
        assert slides == 400_000 // ingest_limits.BYTES_PER_TOKEN["slides"]

    def test_a_word_file_is_mostly_pictures_and_markup(self):
        # Measured on 384 real DOCX files: 30 bytes a token on average, 76 at the median.
        estimate = _tokens("report.docx", 1_000_000)
        assert 1_000_000 // 76 <= estimate <= 1_000_000 // 30

    def test_a_deck_is_almost_all_pictures(self):
        # Measured on real PPTX files: 175 to 689 bytes a token, 273 at the median.
        estimate = _tokens("deck.pptx", 1_000_000)
        assert 1_000_000 // 689 <= estimate <= 1_000_000 // 175

    @pytest.mark.parametrize("path, count, size", [
        # Folders of these sizes really hold 4-10M and about 6M tokens.
        ("{}.docx", 1000, 300_000),
        ("{}.pptx", 400, 3_000_000),
    ])
    def test_a_real_office_folder_is_not_refused(self, path, count, size):
        entries = [_entry(path.format(i), size) for i in range(count)]
        estimate = estimate_listing(entries)
        assert estimate.tokens < 20_000_000
        check_listing(estimate, 20_000_000)

    @pytest.mark.parametrize("path, kind", [("big.docx", "word"), ("big.pptx", "slides"), ("big.pdf", "pdf")])
    def test_one_file_never_counts_for_more_than_its_kinds_cap(self, path, kind):
        cap = ingest_limits.MAX_FILE_TOKENS[kind]
        assert _tokens(path, 10**12) == cap
        assert _tokens(path, cap * ingest_limits.BYTES_PER_TOKEN[kind] // 2) == cap // 2

    def test_office_files_are_told_by_mime_type_too(self):
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        assert _tokens("no-extension", 400_000, mime) == _tokens("a.docx", 400_000)

    def test_a_pdf_takes_a_small_share_of_its_bytes(self):
        # Calibrated on scans: 7.6 GB of mostly scanned PDFs came to 21.7M tokens.
        assert _tokens("scan.pdf", 3_500_000, "application/pdf") == 3_500_000 // ingest_limits.BYTES_PER_TOKEN["pdf"]
        assert _tokens("scan.pdf", 3_500_000) < _tokens("a.docx", 3_500_000)

    def test_a_pdf_is_capped_by_a_page_count_guess(self):
        cap = ingest_limits.PDF_MAX_PAGES_GUESS * ingest_limits.PDF_TOKENS_PER_PAGE
        assert ingest_limits.MAX_FILE_TOKENS["pdf"] == cap
        assert _tokens("huge.pdf", 5000 * MB, "application/pdf") == cap
        assert _tokens("big.pdf", 40 * MB, "application/pdf") < cap

    def test_an_image_is_at_most_one_page(self):
        assert _tokens("photo.png", 20 * MB, "image/png") == ingest_limits.PDF_TOKENS_PER_PAGE
        assert _tokens("icon.png", 3500, "image/png") == 3500 // ingest_limits.BYTES_PER_TOKEN["pdf"]

    def test_the_calibration_source_lands_near_what_it_parsed_to(self):
        # 4,048 PDFs, 7.6 GB, 21.7M tokens once parsed (2026-11-27).
        entries = [_entry(f"{i}.pdf", int(7.6e9 / 4048), "application/pdf") for i in range(4048)]
        estimate = estimate_listing(entries)
        assert 15_000_000 < estimate.tokens < 30_000_000


@pytest.mark.unit
class TestEstimateListing:
    def test_counts_files_bytes_and_unknown_sizes(self):
        estimate = estimate_listing([
            _entry("a.txt", 4000),
            _entry("b.txt", 8000),
            _entry("Native doc.docx", None, "application/vnd.google-apps.document"),
            _entry("Page.html", None),
        ])
        assert estimate.files == 4
        assert estimate.known_bytes == 12_000
        assert estimate.unknown_size_files == 2
        assert estimate.tokens == 1000 + 2000 + 2 * ingest_limits.UNKNOWN_SIZE_TOKENS

    def test_an_empty_listing_is_nothing(self):
        assert estimate_listing([]) == ListingEstimate(files=0, known_bytes=0, unknown_size_files=0, tokens=0)

    def test_the_most_files_of_unknown_size_never_reach_the_cap_alone(self):
        entries = [_entry(f"{i}", None) for i in range(settings.INGEST_MAX_FILES)]
        check_listing(estimate_listing(entries), settings.INGEST_MAX_TOKENS)

    def test_as_stored_on_the_source(self):
        estimate = ListingEstimate(files=3, known_bytes=10, unknown_size_files=1, tokens=7)
        assert estimate.to_dict() == {"files": 3, "bytes": 10, "unknown_size_files": 1, "tokens": 7}


@pytest.mark.unit
class TestCheckListing:
    def _estimate(self, tokens):
        return ListingEstimate(files=4048, known_bytes=int(7.6e9), unknown_size_files=0, tokens=tokens)

    def test_the_margin_is_the_boundary(self, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_PREFLIGHT_MARGIN", 1.5)
        check_listing(self._estimate(1500), 1000)
        with pytest.raises(IngestTooLarge) as caught:
            check_listing(self._estimate(1501), 1000)
        assert caught.value.reason == TOO_BIG_ESTIMATED
        assert (caught.value.count, caught.value.limit) == (1501, 1000)
        assert caught.value.estimate.tokens == 1501

    def test_a_source_near_the_limit_goes_through(self):
        assert settings.INGEST_PREFLIGHT_MARGIN == 1.5
        check_listing(self._estimate(21_700_000), 20_000_000)

    def test_the_message_names_the_numbers(self):
        with pytest.raises(IngestTooLarge) as caught:
            check_listing(self._estimate(84_100_000), 20_000_000)
        message = str(caught.value)
        assert "about 84M tokens" in message
        assert "limit 20M" in message
        assert "4,048 files" in message and "7.6 GB" in message

    def test_zero_disables_the_check(self):
        check_listing(self._estimate(10**12), 0)

    def test_the_limit_defaults_to_the_setting(self, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 100)
        with pytest.raises(IngestTooLarge) as caught:
            check_listing(self._estimate(151))
        assert caught.value.limit == 100

    def test_the_per_user_limit_is_the_setting(self, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 123)
        assert token_limit_for("alice") == 123
        assert token_limit_for(None) == 123


@pytest.mark.unit
class TestRefusalFields:
    def _error(self):
        with pytest.raises(IngestTooLarge) as caught:
            check_listing(ListingEstimate(files=2, known_bytes=900, unknown_size_files=1, tokens=500), 100)
        return caught.value

    def test_a_failed_event_carries_the_estimate(self):
        assert failure_fields(self._error()) == {
            "reason": TOO_BIG_ESTIMATED, "limit": 100,
            "estimate": {"files": 2, "bytes": 900, "unknown_size_files": 1, "tokens": 500},
        }

    def test_a_refused_request_carries_the_message_the_code_and_the_estimate(self):
        error = self._error()
        assert refusal_body(error) == {
            "error": str(error), "code": TOO_BIG_ESTIMATED, "limit": 100,
            "estimate": {"files": 2, "bytes": 900, "unknown_size_files": 1, "tokens": 500},
        }

    def test_other_caps_keep_their_fields(self):
        with pytest.raises(IngestTooLarge) as caught:
            ingest_limits.check_file_count(settings.INGEST_MAX_FILES + 1)
        assert failure_fields(caught.value) == {"reason": "too_many_files", "limit": settings.INGEST_MAX_FILES}
        assert refusal_body(caught.value)["code"] == "too_many_files"
        assert failure_fields(ValueError("x")) == {}

    @pytest.mark.parametrize("count, text", [
        (999, "999"), (1500, "1.5K"), (20_000, "20K"), (950_000, "950K"), (20_000_000, "20M"),
        (21_700_000, "22M"), (1_500_000, "1.5M"), (2_000_000_000, "2B"), (999_600, "1M"), (9_960_000, "10M"),
        (999_400, "999K"),
    ])
    def test_counts_are_worded_compactly(self, count, text):
        assert ingest_limits.compact_count(count) == text


@pytest.mark.unit
class TestTokenBudget:
    def test_files_are_admitted_until_one_does_not_fit(self):
        budget = ingest_limits.TokenBudget(100)
        assert budget.admit(60) and budget.admit(40)
        assert (budget.used, budget.left, budget.reached) == (100, 0, False)
        assert not budget.admit(1)
        assert budget.reached and budget.used == 100

    def test_nothing_is_admitted_once_it_is_reached(self):
        budget = ingest_limits.TokenBudget(100)
        assert budget.admit(60)
        # It would fit an empty budget, not what is left: the budget is reached.
        assert not budget.admit(50) and budget.reached
        # A smaller file after the one that did not fit is not let in.
        assert not budget.admit(10)
        assert budget.used == 60

    def test_a_file_over_the_whole_limit_is_left_out_without_ending_the_read(self):
        budget = ingest_limits.TokenBudget(100)
        # No budget could hold it: one such file must not keep the others out.
        assert not budget.admit(150) and not budget.reached
        assert budget.admit(60) and budget.admit(40)
        assert not budget.admit(101) and not budget.reached
        assert budget.used == 100

    def test_the_whole_limit_can_be_more_than_the_room(self):
        # A sync has 40 tokens of room under a limit of 100.
        budget = ingest_limits.TokenBudget(40, ceiling=100)
        assert not budget.admit(150) and not budget.reached
        assert not budget.admit(60) and budget.reached
        assert budget.used == 0

    def test_no_limit_admits_everything(self):
        budget = ingest_limits.TokenBudget(0)
        assert budget.admit(10**12) and budget.left is None and not budget.reached


@pytest.mark.unit
class TestBudgetOrder:
    ENTRIES = [
        _entry("scan.pdf", 7_000_000, "application/pdf"),
        _entry("notes.txt", 400, "text/plain"),
        _entry("Native doc", None, "application/vnd.google-apps.document"),
        _entry("report.txt", 4000, "text/plain"),
    ]

    def test_the_listing_order_while_everything_is_estimated_to_fit(self):
        assert ingest_limits.budget_order(self.ENTRIES, 10**9) == self.ENTRIES
        assert ingest_limits.budget_order(self.ENTRIES, None) == self.ENTRIES

    def test_smallest_first_when_they_are_not(self):
        ordered = ingest_limits.budget_order(self.ENTRIES, 1000)
        assert [entry.path for entry in ordered] == ["Native doc", "notes.txt", "report.txt", "scan.pdf"]


@pytest.mark.unit
class TestTooBigByEstimate:
    """A file whose listed size alone is clearly over the limit is left out unread."""

    LIMIT = 1000

    def _bytes_for(self, tokens: int) -> int:
        return tokens * ingest_limits.BYTES_PER_TOKEN["text"]

    def test_a_file_clearly_over_the_limit_is_named_with_its_estimate(self, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_PREFLIGHT_MARGIN", 1.5)
        entries = [_entry("small.txt", self._bytes_for(100)), _entry("huge.txt", self._bytes_for(9000))]
        assert ingest_limits.too_big_by_estimate(entries, self.LIMIT) == {"huge.txt": 9000}

    def test_the_margin_is_the_boundary(self, monkeypatch):
        # An estimate overcounts some text files: only one over the limit by the margin is skipped unread.
        monkeypatch.setattr(settings, "INGEST_PREFLIGHT_MARGIN", 1.5)
        at, over = _entry("at.txt", self._bytes_for(1500)), _entry("over.txt", self._bytes_for(1501))
        assert _tokens("at.txt", at.size) == 1500 and _tokens("over.txt", over.size) == 1501
        assert ingest_limits.too_big_by_estimate([at, over], self.LIMIT) == {"over.txt": 1501}
        monkeypatch.setattr(settings, "INGEST_PREFLIGHT_MARGIN", 3.0)
        assert ingest_limits.too_big_by_estimate([at, over], self.LIMIT) == {}

    def test_a_file_of_unknown_size_is_never_skipped_on_a_guess(self):
        entry = _entry("Native doc", None, "application/vnd.google-apps.document")
        assert ingest_limits.too_big_by_estimate([entry], 10) == {}

    def test_no_limit_skips_nothing(self):
        assert ingest_limits.too_big_by_estimate([_entry("huge.txt", 10**9)], 0) == {}


@pytest.mark.unit
def test_the_token_cap_message_says_the_count_includes_the_chunk_overlap():
    """An overlap repeats text in the next chunk, so the count can be up to twice the text the owner sees."""
    with pytest.raises(IngestTooLarge) as caught:
        ingest_limits.check_token_count(30_000_000, 20_000_000)
    assert caught.value.reason == "too_many_tokens"
    assert "30,000,000 tokens" in str(caught.value) and "chunk overlap" in str(caught.value)


@pytest.mark.unit
def test_nothing_fits_names_the_limit_and_the_file_in_the_way():
    error = ingest_limits.nothing_fits(20_000_000, 3, "Docs/all-years.pdf")
    assert (error.reason, error.limit, error.count) == ("nothing_fits", 20_000_000, 3)
    assert "20M" in str(error) and "Docs/all-years.pdf" in str(error)
    assert failure_fields(error) == {"reason": "nothing_fits", "limit": 20_000_000, "file": "Docs/all-years.pdf"}


@pytest.mark.unit
def test_nothing_fits_beside_files_waiting_for_ocr_says_both():
    error = ingest_limits.nothing_fits(20_000_000, 5, "Docs/all-years.pdf", ocr="budget", ocr_files=2)
    assert (error.ocr, error.ocr_files) == ("budget", 2)
    assert "2 need OCR" in str(error) and "20M" in str(error) and "Docs/all-years.pdf" in str(error)
    assert "each has more than" not in str(error)
    assert failure_fields(error) == {
        "reason": "nothing_fits", "limit": 20_000_000, "file": "Docs/all-years.pdf", "ocr": "budget", "ocr_files": 2,
    }


@pytest.mark.unit
def test_nothing_fits_without_a_file_to_name():
    error = ingest_limits.nothing_fits(20_000_000, 3)
    assert "20M" in str(error)
    assert failure_fields(error) == {"reason": "nothing_fits", "limit": 20_000_000}
