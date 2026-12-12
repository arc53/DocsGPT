"""``_source_ocr``: what a source's OCR was billed, for the listing."""

from datetime import datetime, timezone

import pytest

from docsgpt.api.user.sources.routes import _source_ocr
from docsgpt.parser.file.ocr_usage import merge_source_ocr


def _totals() -> dict:
    return merge_source_ocr(None, {"pages": 1240, "cost_usd": 4.96}, datetime.now(timezone.utc))


@pytest.mark.unit
class TestSourceOcr:
    def test_a_source_whose_ocr_was_billed_shows_its_totals(self):
        totals = _totals()
        assert _source_ocr({"metadata": {"ocr": totals, "estimate": {"tokens": 1}}}) == totals

    def test_metadata_stored_as_json_text_is_read(self):
        import json

        totals = _totals()
        assert _source_ocr({"metadata": json.dumps({"ocr": totals})})["period_pages"] == 1240

    def test_an_earlier_periods_total_reads_zero(self):
        stale = merge_source_ocr(None, {"pages": 9, "cost_usd": 0.04}, datetime(2020, 1, 15, tzinfo=timezone.utc))
        shown = _source_ocr({"metadata": {"ocr": stale}})
        assert (shown["pages"], shown["period_pages"], shown["period_cost_usd"]) == (9, 0, 0.0)

    @pytest.mark.parametrize("metadata", [None, {}, "not json", ["x"], {"ocr": None}, {"ocr": {"pages": 3}}])
    def test_a_source_never_billed_shows_none(self, metadata):
        assert _source_ocr({"metadata": metadata}) is None
