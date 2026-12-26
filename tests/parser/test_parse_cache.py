"""The parse cache: a user's identical file is parsed once, whatever source it is ingested into."""

from __future__ import annotations

import io
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Optional, Union

import pytest
from sqlalchemy import text

from docsgpt.core.settings import settings
from docsgpt.parser import parse_cache
from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError
from docsgpt.parser.file.bulk import SimpleDirectoryReader


class CountingParser(BaseParser):
    """Stands in for an OCR parser: counts its calls and returns what it is told to."""

    def __init__(self, output: Union[str, List[str]] = "scanned text", metadata: Optional[Dict] = None,
                 error: Optional[Exception] = None) -> None:
        super().__init__()
        self.output = output
        self.metadata = metadata if metadata is not None else {"parse_engine": "fake", "pdf_pages": 2}
        self.error = error
        self.calls = 0
        self.inits = 0

    def _init_parser(self) -> Dict:
        self.inits += 1
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.output

    def get_file_metadata(self, file: Path) -> Dict:
        return dict(self.metadata)


class MemoryStorage:
    def __init__(self) -> None:
        self.files: Dict[str, bytes] = {}

    def save_file(self, file_data, path: str, **kwargs) -> dict:
        self.files[path] = file_data.read()
        return {"path": path}

    def get_file(self, path: str):
        if path not in self.files:
            raise FileNotFoundError(path)
        return io.BytesIO(self.files[path])

    def delete_file(self, path: str) -> bool:
        return self.files.pop(path, None) is not None


@pytest.fixture
def storage(monkeypatch):
    store = MemoryStorage()
    monkeypatch.setattr(parse_cache, "_storage", lambda: store)
    return store


@pytest.fixture
def cache_db(pg_conn, monkeypatch, storage):
    """The cache on: its database is the test's transaction, its storage in memory."""

    @contextmanager
    def _use_pg_conn():
        yield pg_conn

    monkeypatch.setattr(parse_cache, "db_session", _use_pg_conn)
    monkeypatch.setattr(settings, "PARSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://stub", raising=False)
    return pg_conn


def _folder(root: Path, name: str, files: Dict[str, bytes]) -> Path:
    folder = root / name
    for rel, data in files.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return folder


def _read(folder: Path, parser: BaseParser, user: Optional[str] = "alice", suffix: str = ".pdf"):
    reader = SimpleDirectoryReader(
        input_dir=str(folder),
        file_extractor={suffix: parser},
        file_metadata=lambda name: {"title": name},
        parse_cache_user=user,
    )
    return reader, reader.load_data()


def _rows(conn) -> int:
    return conn.execute(text("SELECT count(*) FROM parsed_files")).scalar()


class TestReuse:
    def test_the_same_file_in_two_sources_is_parsed_once_with_identical_documents(self, tmp_path, cache_db):
        parser = CountingParser(output=["page one", "page two"])
        first, first_docs = _read(_folder(tmp_path, "one", {"scan.pdf": b"%PDF same bytes"}), parser)
        second, second_docs = _read(_folder(tmp_path, "two", {"nested/copy.pdf": b"%PDF same bytes"}), parser)

        assert parser.calls == 1
        assert (first.cache_hits, second.cache_hits) == (0, 1)
        assert [d.text for d in first_docs] == [d.text for d in second_docs] == ["page one", "page two"]
        # What depends on where the file is comes from this read, never the cache.
        assert {d.extra_info["source"] for d in second_docs} == {"nested/copy.pdf"}
        assert {d.extra_info["title"] for d in second_docs} == {"copy.pdf"}
        strip = ("source", "title")
        assert [{k: v for k, v in d.extra_info.items() if k not in strip} for d in first_docs] == [
            {k: v for k, v in d.extra_info.items() if k not in strip} for d in second_docs
        ]

    def test_a_scan_stored_as_its_pages_placeholders_is_parsed_again(self, tmp_path, cache_db, monkeypatch):
        """Stored before a parse told placeholders from text: reusing it would index them for good."""
        old = CountingParser(output="<!-- image -->\n\n<!-- image -->\n\n<!-- image -->\n\n<!-- image -->")
        with monkeypatch.context() as before:
            # As the cache stored it then: nothing told placeholders from text.
            before.setattr(parse_cache, "only_image_placeholders", lambda content: False)
            _read(_folder(tmp_path, "one", {"scan.pdf": b"%PDF four scanned pages"}), old)
        assert _rows(cache_db) == 1
        now = CountingParser(output=["page one, read at last"])

        reader, docs = _read(_folder(tmp_path, "two", {"scan.pdf": b"%PDF four scanned pages"}), now)

        assert (now.calls, reader.cache_hits) == (1, 0)
        assert [d.text for d in docs] == ["page one, read at last"]
        # What it read replaces the stored placeholders.
        again, _ = _read(_folder(tmp_path, "three", {"scan.pdf": b"%PDF four scanned pages"}), now)
        assert (now.calls, again.cache_hits) == (1, 1)

    def test_a_parse_that_is_only_placeholders_is_not_stored(self, tmp_path, cache_db):
        """A scan nothing read (OCR off): a lookup would never return it."""
        parser = CountingParser(output=["<!-- image -->", " <!--image-->\n"])
        _read(_folder(tmp_path, "one", {"scan.pdf": b"%PDF two scanned pages"}), parser)
        assert _rows(cache_db) == 0
        reader, _ = _read(_folder(tmp_path, "two", {"scan.pdf": b"%PDF two scanned pages"}), parser)
        assert (parser.calls, reader.cache_hits, _rows(cache_db)) == (2, 0, 0)

    def test_text_beside_a_placeholder_is_a_parse_like_any_other(self, tmp_path, cache_db):
        parser = CountingParser(output="<!-- image -->\n\nA caption under the picture.")
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        reader, _ = _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)
        assert (parser.calls, reader.cache_hits) == (1, 1)

    def test_a_hit_skips_the_parser_init_too(self, tmp_path, cache_db):
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), CountingParser())
        fresh = CountingParser()
        _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), fresh)
        assert (fresh.calls, fresh.inits) == (0, 0)

    def test_different_bytes_miss(self, tmp_path, cache_db):
        parser = CountingParser()
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        _read(_folder(tmp_path, "two", {"a.pdf": b"y"}), parser)
        assert parser.calls == 2

    def test_another_users_identical_file_is_not_reused(self, tmp_path, cache_db):
        parser = CountingParser()
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser, user="alice")
        reader, _ = _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser, user="bob")
        assert parser.calls == 2
        assert reader.cache_hits == 0

    @pytest.mark.parametrize(
        "setting, value",
        [("OCR_ENGINE", "deepseek"), ("OCR_DEEPSEEK_MODEL", "other-ocr-model"), ("OCR_RENDER_DPI", 300),
         ("OCR_LANGS", "eng+deu"), ("DOC_PARSER_ENGINE", "docling")],
    )
    def test_a_different_ocr_engine_model_or_dpi_misses(self, tmp_path, cache_db, monkeypatch, setting, value):
        monkeypatch.setattr(settings, "OCR_ENABLED", True)
        monkeypatch.setattr(settings, "OCR_BACKEND", "native")
        monkeypatch.setattr(settings, "OCR_ENGINE", "deepseek")
        monkeypatch.setattr(settings, "OCR_DEEPSEEK_PROVIDER", "vllm")
        parser = CountingParser()
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        if setting == "OCR_ENGINE":
            value = "tesseract"
        monkeypatch.setattr(settings, setting, value)
        _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)
        assert parser.calls == 2

    def test_a_different_parser_class_misses(self, tmp_path, cache_db):
        class OtherParser(CountingParser):
            pass

        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), CountingParser())
        other = OtherParser()
        _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), other)
        assert other.calls == 1


class TestTheEngineVersionOfAReusedParse:
    """A reused parse names the engine version that produced it, not the one installed now."""

    def _upgrade(self, monkeypatch, version: str) -> None:
        from docsgpt.parser import parse_record

        monkeypatch.setattr(parse_record, "engine_version", lambda engine: version)

    def test_a_hit_keeps_the_version_it_was_parsed_with(self, tmp_path, cache_db, monkeypatch):
        parser = CountingParser(metadata={"parse_engine": "pypdf", "pdf_pages": 2})
        self._upgrade(monkeypatch, "1.0")
        first, first_docs = _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        self._upgrade(monkeypatch, "2.0")
        second, second_docs = _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)

        assert second.cache_hits == 1
        assert first.parse_records["a.pdf"]["engine_version"] == "1.0"
        assert second.parse_records["a.pdf"]["engine_version"] == "1.0"
        # The version is the record's, not the documents'.
        assert [d.extra_info for d in first_docs] == [d.extra_info for d in second_docs]

    def test_an_entry_stored_without_a_version_names_none(self, tmp_path, cache_db, monkeypatch):
        parser = CountingParser(metadata={"parse_engine": "pypdf", "pdf_pages": 2})
        self._upgrade(monkeypatch, "1.0")
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        cache_db.execute(text("UPDATE parsed_files SET parser_metadata = parser_metadata - 'parse_engine_version'"))
        self._upgrade(monkeypatch, "2.0")
        second, _ = _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)

        assert second.cache_hits == 1
        assert "engine_version" not in second.parse_records["a.pdf"]

    def test_a_fresh_parse_names_the_installed_version(self, tmp_path, cache_db, monkeypatch):
        self._upgrade(monkeypatch, "2.0")
        reader, _ = _read(
            _folder(tmp_path, "one", {"a.pdf": b"x"}), CountingParser(metadata={"parse_engine": "pypdf"}),
        )

        assert reader.parse_records["a.pdf"]["engine_version"] == "2.0"


class TestWhatIsStored:
    def test_a_failed_parse_is_not_cached(self, tmp_path, cache_db):
        failing = CountingParser(error=DocumentParseError("OCR rate limited"))
        with pytest.raises(DocumentParseError):
            _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), failing)
        assert _rows(cache_db) == 0
        good = CountingParser()
        _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), good)
        assert good.calls == 1

    def test_a_partly_ocrd_file_is_not_cached(self, tmp_path, cache_db):
        partial = CountingParser(metadata={"ocr_pages": 3, "ocr_pages_failed": 1})
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), partial)
        assert _rows(cache_db) == 0
        _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), partial)
        assert partial.calls == 2

    @pytest.mark.parametrize(("second_scan_fails", "conversions"), [(False, 2), (True, 4)])
    def test_a_blank_page_does_not_make_a_mixed_pdf_ocr_again(
        self, tmp_path, cache_db, monkeypatch, second_scan_fails, conversions,
    ):
        """anydoc over docling: only a page that failed leaves the file partial, uncached and due for another read."""
        from docsgpt import worker
        from docsgpt.parser.file.anydoc_parser import AnydocParser
        from docsgpt.parser.file.docling_parser import DoclingPDFParser

        converted = []

        def convert(source, page_range=None):
            converted.append(page_range)
            if second_scan_fails and page_range == (3, 3):
                raise RuntimeError("boom")
            return SimpleNamespace(document=SimpleNamespace(texts=[], export_to_markdown=lambda: "<!-- image -->"))

        fallback = DoclingPDFParser(ocr_engine="auto")
        fallback._converter = SimpleNamespace(convert=convert)
        monkeypatch.setattr(fallback, "_init_parser", lambda: {})
        monkeypatch.setitem(sys.modules, "anydoc", SimpleNamespace(
            to_markdown=lambda path: "the text page", ResourceLimitError=OSError, ConvertError=ValueError,
        ))
        monkeypatch.setattr(settings, "PDF_TRUST_CHECK", False)
        monkeypatch.setattr("docsgpt.parser.file.ocr_parser.scanned_page_indices", lambda path: [1, 2])
        parser = AnydocParser(fallback_parser=fallback)

        for name in ("one", "two"):
            folder = _folder(tmp_path, name, {"a.pdf": b"x"})
            reader, docs = _read(folder, parser)
            assert docs[0].text.strip() == "the text page"
            assert bool(reader.parse_records["a.pdf"].get("partial")) is second_scan_fails
            # The sync downloads these files again next time (``failed_files``).
            assert bool(worker._incomplete_files(docs, str(folder))) is second_scan_fails

        assert len(converted) == conversions
        assert _rows(cache_db) == (0 if second_scan_fails else 1)

    def test_a_missing_language_never_masks_a_repaired_extraction(self, tmp_path, cache_db):
        partial = CountingParser(metadata={"ocr_pages": 2, "ocr_language_warning": {"unavailable": ["deu"]}})
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), partial)
        assert _rows(cache_db) == 0
        fixed = CountingParser(output="all the text")
        _, docs = _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), fixed)
        assert docs[0].text == "all the text"
        assert _rows(cache_db) == 1

    def test_a_cached_incomplete_row_is_not_reused(self, tmp_path, cache_db):
        parser = CountingParser()
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        cache_db.execute(text("""UPDATE parsed_files SET parser_metadata =
            '{"ocr_language_warning": {"unverified": ["eng"]}}'::jsonb"""))
        _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)
        assert parser.calls == 2

    def test_cheap_text_formats_are_not_cached(self, tmp_path, cache_db):
        parser = CountingParser()
        _read(_folder(tmp_path, "one", {"a.md": b"# hi"}), parser, suffix=".md")
        _read(_folder(tmp_path, "two", {"a.md": b"# hi"}), parser, suffix=".md")
        assert parser.calls == 2
        assert _rows(cache_db) == 0

    def test_nul_bytes_are_stripped_before_postgres(self, tmp_path, cache_db):
        parser = CountingParser(output="a\x00b", metadata={"note": "c\x00d"})
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        _, docs = _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)
        assert parser.calls == 1
        assert docs[0].text == "ab"
        assert docs[0].extra_info["note"] == "cd"

    def test_page_counts_are_recorded(self, tmp_path, cache_db):
        parser = CountingParser(metadata={"pdf_pages": 4, "ocr_pages": 3, "ocr_requests": 3})
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        row = cache_db.execute(text("SELECT page_count, billed_pages FROM parsed_files")).one()
        assert tuple(row) == (4, 3)

    def test_a_large_parse_goes_to_storage(self, tmp_path, cache_db, storage, monkeypatch):
        monkeypatch.setattr(parse_cache, "INLINE_MAX_BYTES", 10)
        parser = CountingParser(output=["x" * 50, "y" * 50])
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        content, path = cache_db.execute(text("SELECT content, storage_path FROM parsed_files")).one()
        assert content is None
        assert path in storage.files and path.startswith("parse_cache/")
        assert "alice" not in path

        _, docs = _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)
        assert parser.calls == 1
        assert [d.text for d in docs] == ["x" * 50, "y" * 50]

    def test_a_missing_storage_file_is_a_miss(self, tmp_path, cache_db, storage, monkeypatch):
        monkeypatch.setattr(parse_cache, "INLINE_MAX_BYTES", 10)
        parser = CountingParser(output="z" * 50)
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        storage.files.clear()
        _, docs = _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)
        assert parser.calls == 2
        assert docs[0].text == "z" * 50


class TestStorageFiles:
    def test_a_failed_row_write_removes_its_file(self, tmp_path, cache_db, storage, monkeypatch):
        from docsgpt.storage.db.repositories.parsed_files import ParsedFilesRepository

        monkeypatch.setattr(parse_cache, "INLINE_MAX_BYTES", 10)
        monkeypatch.setattr(
            ParsedFilesRepository, "store", lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError("commit failed")),
        )
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), CountingParser(output="z" * 50))
        assert storage.files == {}

    def test_a_replaced_parse_leaves_one_file(self, tmp_path, cache_db, storage, monkeypatch):
        monkeypatch.setattr(parse_cache, "INLINE_MAX_BYTES", 10)
        parser = CountingParser(output="z" * 50)
        cache = parse_cache.ParseCache("alice")
        cache.store("sha", parser, "z" * 50, {})
        cache.store("sha", parser, "w" * 50, {})
        [path] = storage.files
        assert cache_db.execute(text("SELECT storage_path FROM parsed_files")).scalar() == path


class TestOff:
    def test_disabled_never_reads_or_writes(self, tmp_path, cache_db, monkeypatch):
        monkeypatch.setattr(settings, "PARSE_CACHE_ENABLED", False)

        # Recorded, not raised: the cache catches its own errors, so a raise
        # would pass unseen.
        touched = []
        monkeypatch.setattr(parse_cache, "db_session", lambda: touched.append(1))
        parser = CountingParser()
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser)
        _read(_folder(tmp_path, "two", {"a.pdf": b"x"}), parser)
        assert parser.calls == 2
        assert touched == []

    def test_no_user_never_reads_or_writes(self, tmp_path, cache_db, monkeypatch):
        touched = []
        monkeypatch.setattr(parse_cache, "db_session", lambda: touched.append(1))
        parser = CountingParser()
        _read(_folder(tmp_path, "one", {"a.pdf": b"x"}), parser, user=None)
        assert parser.calls == 1
        assert touched == []

    def test_a_database_failure_parses_as_without_a_cache(self, tmp_path, cache_db, monkeypatch):
        calls = []

        @contextmanager
        def _down():
            calls.append(1)
            raise RuntimeError("database down")
            yield  # pragma: no cover

        monkeypatch.setattr(parse_cache, "db_session", _down)
        parser = CountingParser()
        _, docs = _read(_folder(tmp_path, "one", {"a.pdf": b"x", "b.pdf": b"y"}), parser)
        assert parser.calls == 2
        assert len(docs) == 2
        # One failure turns the cache off for the rest of the read.
        assert len(calls) == 1


class TestCleanup:
    def test_cleanup_deletes_stale_rows_and_their_files(self, tmp_path, cache_db, storage, monkeypatch):
        monkeypatch.setattr(parse_cache, "INLINE_MAX_BYTES", 10)
        _read(_folder(tmp_path, "one", {"old.pdf": b"old"}), CountingParser(output="o" * 50))
        cache_db.execute(text("UPDATE parsed_files SET last_used_at = now() - interval '100 days'"))
        _read(_folder(tmp_path, "two", {"new.pdf": b"new"}), CountingParser(output="n"))
        assert len(storage.files) == 1

        assert parse_cache.cleanup_stale_parses(90) == {"deleted": 1, "ttl_days": 90}
        assert storage.files == {}
        assert _rows(cache_db) == 1


SHA = "a" * 64


class TestRecognisedPagesOfAnUnfinishedParse:
    """A file whose OCR stopped part way keeps its recognised pages across runs, as a record that is never a hit."""

    def test_pages_round_trip_for_the_same_user_and_content(self, cache_db):
        cache = parse_cache.ParseCache("alice")
        assert cache.load_pages(SHA) == {}

        assert cache.store_pages(SHA, {0: "page one", 3: "page four"}) is True

        assert parse_cache.ParseCache("alice").load_pages(SHA) == {0: "page one", 3: "page four"}
        assert _rows(cache_db) == 1

    def test_a_later_store_replaces_the_record(self, cache_db):
        cache = parse_cache.ParseCache("alice")
        cache.store_pages(SHA, {0: "one"})
        cache.store_pages(SHA, {0: "one", 1: "two"})
        assert cache.load_pages(SHA) == {0: "one", 1: "two"} and _rows(cache_db) == 1

    def test_another_user_and_other_bytes_see_nothing(self, cache_db):
        parse_cache.ParseCache("alice").store_pages(SHA, {0: "one"})
        assert parse_cache.ParseCache("bob").load_pages(SHA) == {}
        assert parse_cache.ParseCache("alice").load_pages("b" * 64) == {}

    @pytest.mark.parametrize("setting,value", [
        ("OCR_ENGINE", "deepseek"), ("OCR_RENDER_DPI", 300), ("OCR_DEEPSEEK_PROMPT", "Other prompt."),
    ])
    def test_pages_recognised_under_other_ocr_settings_are_not_resumed_from(
        self, cache_db, monkeypatch, setting, value,
    ):
        parse_cache.ParseCache("alice").store_pages(SHA, {0: "one"})
        monkeypatch.setattr(settings, setting, value)
        assert parse_cache.ParseCache("alice").load_pages(SHA) == {}

    def test_it_is_never_returned_as_a_whole_parse(self, tmp_path, cache_db):
        folder = _folder(tmp_path, "a", {"scan.pdf": b"%PDF scan"})
        parser = CountingParser()
        sha = SimpleDirectoryReader(input_dir=str(folder), file_extractor={".pdf": parser})._file_hash(
            folder / "scan.pdf"
        )
        cache = parse_cache.ParseCache("alice")
        cache.store_pages(sha, {0: "page one"})

        assert cache.lookup(sha, parser) is None
        _read(folder, parser)
        assert parser.calls == 1

    def test_dropping_it_removes_the_row_and_its_file(self, cache_db, storage, monkeypatch):
        monkeypatch.setattr(parse_cache, "INLINE_MAX_BYTES", 10)
        cache = parse_cache.ParseCache("alice")
        cache.store_pages(SHA, {0: "a page long enough to go to storage"})
        assert len(storage.files) == 1 and cache.load_pages(SHA) == {0: "a page long enough to go to storage"}

        cache.drop_pages(SHA)

        assert _rows(cache_db) == 0 and storage.files == {} and cache.load_pages(SHA) == {}

    def test_a_replaced_record_leaves_one_file(self, cache_db, storage, monkeypatch):
        monkeypatch.setattr(parse_cache, "INLINE_MAX_BYTES", 10)
        cache = parse_cache.ParseCache("alice")
        cache.store_pages(SHA, {0: "a page long enough to go to storage"})
        cache.store_pages(SHA, {0: "a page long enough to go to storage", 1: "and another"})
        assert len(storage.files) == 1

    def test_nothing_to_keep_stores_nothing(self, cache_db):
        assert parse_cache.ParseCache("alice").store_pages(SHA, {}) is False and _rows(cache_db) == 0

    def test_a_database_failure_costs_only_the_resume(self, cache_db, monkeypatch):
        @contextmanager
        def _down():
            raise RuntimeError("database is down")
            yield  # pragma: no cover

        cache = parse_cache.ParseCache("alice")
        cache.store_pages(SHA, {0: "one"})
        monkeypatch.setattr(parse_cache, "db_session", _down)
        assert cache.load_pages(SHA) == {} and cache.store_pages(SHA, {1: "two"}) is False
        cache.drop_pages(SHA)

    def test_the_parse_in_progress_reaches_them_through_the_reader(self, cache_db):
        cache = parse_cache.ParseCache("alice")
        assert parse_cache.current_kept_pages() is None
        with parse_cache.keeping_pages(cache, SHA) as kept:
            assert parse_cache.current_kept_pages() is kept and kept.load() == {}
            kept.save({0: "one"})
            assert kept.load() == {0: "one"}
        assert parse_cache.current_kept_pages() is None
        assert parse_cache.ParseCache("alice").load_pages(SHA) == {0: "one"}
        with parse_cache.keeping_pages(parse_cache.ParseCache("alice"), SHA) as kept:
            assert kept.load() == {0: "one"}
            # The parse finished: nothing is left to resume from.
            kept.save({})
        assert _rows(cache_db) == 0

    def test_a_finished_parse_that_never_had_any_makes_no_query(self, cache_db, monkeypatch):
        with parse_cache.keeping_pages(parse_cache.ParseCache("alice"), SHA) as kept:
            kept.load()
            monkeypatch.setattr(parse_cache, "db_session", lambda: pytest.fail("a query for nothing"))
            kept.save({})


def test_read_only_checkpoint_never_replaces_or_deletes_progress():
    from unittest.mock import Mock

    cache = Mock()
    cache.load_pages.return_value = {0: "old"}
    with parse_cache.keeping_pages(cache, SHA, writable=False) as kept:
        assert kept.load() == {0: "old"}
        kept.save({0: "old", 1: "new"})
        kept.save({})
    cache.store_pages.assert_not_called()
    cache.drop_pages.assert_not_called()


@pytest.mark.parametrize("outcome", [
    "success", "absent", "database_failure", "commit_failure", "storage_failure", "storage_false", "broken",
])
def test_checkpoint_retirement_reports_database_deletion(outcome, monkeypatch, caplog):
    from unittest.mock import Mock

    from docsgpt.storage.db.repositories import parsed_files

    repo = Mock()
    repo.delete.return_value = (outcome != "absent", None if outcome == "absent" else "pages.json")
    storage = Mock()
    if outcome == "database_failure":
        repo.delete.side_effect = RuntimeError("delete failed")
    if outcome == "storage_failure":
        storage.delete_file.side_effect = OSError("file cleanup failed")
    if outcome == "storage_false":
        storage.delete_file.return_value = False

    @contextmanager
    def session():
        yield object()
        if outcome == "commit_failure":
            raise RuntimeError("commit failed")

    monkeypatch.setattr(parse_cache, "db_session", session)
    monkeypatch.setattr(parsed_files, "ParsedFilesRepository", lambda conn: repo)
    monkeypatch.setattr(parse_cache, "_storage", lambda: storage)
    cache = parse_cache.ParseCache("alice")
    cache._broken = outcome == "broken"
    with parse_cache.keeping_pages(cache, SHA) as kept:
        kept._pages = {0: "recognized"}
        saved = kept.save({})
        if outcome in ("database_failure", "commit_failure", "broken"):
            assert saved is False and kept.load() == {0: "recognized"}
        else:
            assert saved is True and kept.load() == {}
    if outcome in ("database_failure", "commit_failure", "broken", "absent"):
        storage.delete_file.assert_not_called()
    if outcome == "broken":
        repo.delete.assert_not_called()
    if outcome in ("storage_failure", "storage_false"):
        storage.delete_file.assert_called_once_with("pages.json")
    if outcome == "storage_failure":
        assert "file cleanup failed" in caplog.text


def test_checkpoint_writes_stop_when_lock_ownership_is_lost():
    from unittest.mock import Mock

    cache = Mock()
    lock = parse_cache.ParseLock("alice", SHA)
    redis = Mock()
    lock._redis = redis
    redis.get.return_value = lock._token.encode()
    assert lock.owned()
    with parse_cache.keeping_pages(cache, SHA, writable=lock.owned) as kept:
        kept.save({0: "one"})
        redis.get.return_value = b"another owner"
        kept.save({0: "one", 1: "two"})
        kept.save({})
    cache.store_pages.assert_called_once_with(SHA, {0: "one"})
    cache.drop_pages.assert_not_called()


def test_only_a_stored_complete_parse_retires_loaded_checkpoints():
    from unittest.mock import Mock

    cache = Mock()
    cache.load_pages.return_value = {1: "recognized"}
    with parse_cache.keeping_pages(cache, SHA) as kept:
        kept.retire()
        cache.drop_pages.assert_not_called()
        assert kept.load() == {1: "recognized"}
        kept.retire()
        kept.retire()
    cache.drop_pages.assert_called_once_with(SHA)


def test_parser_keys_include_language_overrides_through_delegates() -> None:
    """A per-parser language choice must survive a wrapper's fingerprint."""
    from docsgpt.parser.file.anydoc_parser import AnydocParser
    from docsgpt.parser.file.docling_parser import DoclingPDFParser
    from docsgpt.parser.file.ocr_parser import NativeOcrImageParser, NativeOcrPdfParser, TesseractEngine

    for build in (
        lambda lang: NativeOcrPdfParser(engine=TesseractEngine(languages=[lang])),
        lambda lang: NativeOcrImageParser(engine=TesseractEngine(languages=[lang])),
        lambda lang: DoclingPDFParser(ocr_languages=[lang]),
    ):
        de = AnydocParser(fallback_parser=build("deu"))
        fr = AnydocParser(fallback_parser=build("fra"))
        assert parse_cache.parser_key(de) != parse_cache.parser_key(fr)

    parser = NativeOcrPdfParser()
    key = parse_cache.parser_key(parser)
    parser.init_parser()
    assert parse_cache.parser_key(parser) == key


def test_same_reader_cannot_reuse_a_key_after_a_language_override_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """An in-place override or an updated OCR_LANGS affects the next file."""
    from docsgpt.parser.file.anydoc_parser import AnydocParser
    from docsgpt.parser.file.docling_parser import DoclingPDFParser

    cache = parse_cache.ParseCache("alice")
    parser = AnydocParser(fallback_parser=DoclingPDFParser(ocr_languages=["deu"]))
    initial = cache.key_for(parser)
    parser.fallback_parser.ocr_languages.append("eng")
    assert cache.key_for(parser) != initial
    parser.fallback_parser.ocr_languages = None
    monkeypatch.setattr(parse_cache.settings, "OCR_LANGS", "eng")
    english = cache.key_for(parser)
    monkeypatch.setattr(parse_cache.settings, "OCR_LANGS", "eng+chi_sim")
    assert cache.key_for(parser) != english
