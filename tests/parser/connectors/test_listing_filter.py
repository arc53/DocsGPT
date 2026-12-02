"""The filter every connector listing applies before anything is downloaded."""

import pytest

from docsgpt.core.settings import settings
from docsgpt.parser.connectors.listing_filter import (
    EXCLUDED_DIR,
    EXCLUDED_TYPE,
    FILE_TOO_BIG,
    ListingFilter,
    skip_counts,
)


def _filter(**kwargs):
    defaults = {
        "exclude_dirs": ["node_modules", ".git", "Pods"],
        "exclude_types": ["video/*", "audio/*", "application/zip", ".exe", "dmg"],
        "max_file_bytes": 1000,
    }
    return ListingFilter(**{**defaults, **kwargs})


@pytest.mark.unit
class TestExcludedDirs:
    def test_a_matching_folder_name_is_pruned_and_counted(self):
        flt = _filter()
        assert flt.prunes_dir("node_modules")
        assert flt.prunes_dir(".git")
        assert flt.counts() == {EXCLUDED_DIR: 2}

    def test_other_folders_are_walked(self):
        flt = _filter()
        assert not flt.prunes_dir("Docs")
        assert not flt.prunes_dir("node_modules_backup")
        assert flt.counts() == {}

    def test_names_match_exactly_as_listed(self):
        flt = _filter()
        # "Vendor contracts" style folders of a business drive are not code folders.
        assert not flt.prunes_dir("Node_Modules")
        assert not flt.prunes_dir("pods")
        assert flt.prunes_dir("Pods")

    def test_no_dirs_listed_prunes_nothing(self):
        flt = _filter(exclude_dirs=[])
        assert not flt.prunes_dir("node_modules")


@pytest.mark.unit
class TestExcludedTypes:
    @pytest.mark.parametrize("name, mime", [
        ("clip.bin", "video/mp4"),
        ("song", "audio/mpeg"),
        ("song", "AUDIO/MPEG"),
        ("bundle", "application/zip"),
        ("setup.exe", "application/octet-stream"),
        ("SETUP.EXE", None),
        ("disk.dmg", None),
    ])
    def test_a_mime_family_an_exact_mime_or_an_extension_is_skipped(self, name, mime):
        flt = _filter()
        assert flt.skip_reason(name, mime, 10) == EXCLUDED_TYPE

    @pytest.mark.parametrize("name, mime", [
        ("report.pdf", "application/pdf"),
        ("notes.txt", "text/plain"),
        ("video-notes.md", "text/markdown"),
        ("archive", "application/zipped-thing"),
        ("no-extension", None),
    ])
    def test_other_files_pass(self, name, mime):
        assert _filter().skip_reason(name, mime, 10) is None

    def test_skips_are_counted_by_reason(self):
        flt = _filter()
        assert flt.skips_file("a.mp4", "video/mp4", 5)
        assert flt.skips_file("b.exe", None, None)
        assert not flt.skips_file("c.pdf", "application/pdf", 5)
        assert flt.counts() == {EXCLUDED_TYPE: 2}


@pytest.mark.unit
class TestMaxFileBytes:
    def test_a_file_over_the_cap_is_skipped(self):
        flt = _filter()
        assert flt.skip_reason("big.pdf", "application/pdf", 1001) == FILE_TOO_BIG
        assert flt.skip_reason("fits.pdf", "application/pdf", 1000) is None

    def test_an_unknown_size_is_never_skipped_by_size(self):
        flt = _filter()
        # A native Google Doc lists no size.
        assert flt.skip_reason("doc", "application/vnd.google-apps.document", None) is None

    def test_zero_disables_the_cap(self):
        flt = _filter(max_file_bytes=0)
        assert flt.skip_reason("huge.pdf", "application/pdf", 10**12) is None

    def test_a_size_given_as_text_is_read(self):
        # Drive lists ``size`` as a string.
        flt = _filter()
        assert flt.skip_reason("big.pdf", "application/pdf", "5000") == FILE_TOO_BIG
        assert flt.skip_reason("odd.pdf", "application/pdf", "n/a") is None

    def test_the_type_is_checked_before_the_size(self):
        flt = _filter()
        assert flt.skip_reason("movie.mp4", "video/mp4", 10**9) == EXCLUDED_TYPE

    def test_every_reason_is_counted_apart(self):
        flt = _filter()
        flt.prunes_dir("node_modules")
        flt.skips_file("movie.mp4", "video/mp4", 10)
        flt.skips_file("big.pdf", "application/pdf", 5000)
        flt.skips_file("big2.pdf", "application/pdf", 5000)
        assert flt.counts() == {EXCLUDED_DIR: 1, EXCLUDED_TYPE: 1, FILE_TOO_BIG: 2}
        assert flt.total == 4


@pytest.mark.unit
class TestFromSettings:
    def test_the_defaults_skip_code_folders_media_and_binaries(self):
        flt = ListingFilter.from_settings()
        for name in ("node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next", "vendor",
                     "Pods", ".cache"):
            assert flt.prunes_dir(name), name
        for name, mime in [
            ("a.mp4", "video/mp4"), ("a.3gp", None), ("a.mp3", "audio/mpeg"), ("a.zip", "application/zip"),
            ("a.tar.gz", None), ("a.exe", None), ("a.iso", None), ("a.dmg", "application/x-apple-diskimage"),
        ]:
            assert flt.skip_reason(name, mime, 1) == EXCLUDED_TYPE, name
        for name, mime in [
            ("a.pdf", "application/pdf"), ("a.docx", None), ("a.md", "text/markdown"), ("a.png", "image/png"),
            ("a.json", "application/json"), ("a.epub", "application/epub+zip"),
        ]:
            assert flt.skip_reason(name, mime, 1) is None, name

    def test_the_default_cap_is_50_mb(self):
        flt = ListingFilter.from_settings()
        assert settings.INGEST_MAX_FILE_BYTES == 50 * 1024 * 1024
        assert flt.skip_reason("a.pdf", "application/pdf", 50 * 1024 * 1024 + 1) == FILE_TOO_BIG
        assert flt.skip_reason("a.pdf", "application/pdf", 50 * 1024 * 1024) is None

    def test_settings_are_read_when_the_filter_is_built(self, monkeypatch):
        monkeypatch.setattr(settings, "INGEST_EXCLUDE_DIRS", ["drafts"])
        monkeypatch.setattr(settings, "INGEST_EXCLUDE_TYPES", [".pdf"])
        monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)
        flt = ListingFilter.from_settings()
        assert flt.prunes_dir("drafts") and not flt.prunes_dir("node_modules")
        assert flt.skip_reason("a.pdf", "application/pdf", 1) == EXCLUDED_TYPE
        assert flt.skip_reason("a.mp4", "video/mp4", 10**12) is None


@pytest.mark.unit
class TestSettingsParsing:
    def test_lists_read_comma_separated_values_and_none(self):
        from docsgpt.core.settings import Settings

        parsed = Settings(
            _env_file=None, INGEST_EXCLUDE_DIRS="tmp, node_modules", INGEST_EXCLUDE_TYPES="none",
        )
        assert parsed.INGEST_EXCLUDE_DIRS == ["tmp", "node_modules"]
        assert parsed.INGEST_EXCLUDE_TYPES == []

    def test_a_negative_cap_is_refused(self):
        from pydantic import ValidationError

        from docsgpt.core.settings import Settings

        with pytest.raises(ValidationError):
            Settings(_env_file=None, INGEST_MAX_FILE_BYTES=-1)


@pytest.mark.unit
class TestSkipCounts:
    def test_only_known_positive_counts_are_kept(self):
        assert skip_counts({EXCLUDED_DIR: 2, EXCLUDED_TYPE: 0, "other": 4, FILE_TOO_BIG: "3"}) == {
            EXCLUDED_DIR: 2, FILE_TOO_BIG: 3,
        }

    @pytest.mark.parametrize("raw", [None, 7, "x", [], object()])
    def test_anything_else_is_no_counts(self, raw):
        assert skip_counts(raw) == {}
