"""One parse at a time of one user's file: a second parse of the same bytes waits for the first and reuses it.

Two ingests of an overlapping folder used to OCR every shared file twice,
since a parse is only in the cache once it has finished.
"""

from __future__ import annotations

import hashlib
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List

import pytest

from docsgpt.core.settings import settings
from docsgpt.parser import parse_cache
from docsgpt.parser.file import bulk
from docsgpt.parser.file.base_parser import BaseParser
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from tests.parser.test_parse_cache import MemoryStorage
from tests.vectorstore.test_index_lock import LockRedis

SHA = "a" * 64


class _Ocr(BaseParser):
    """A parser that "OCRs": counts the files it is given, and can be held inside one."""

    def __init__(self, calls: List[str], gate: threading.Event = None, entered: threading.Event = None):
        super().__init__()
        self.calls, self.gate, self.entered = calls, gate, entered

    def _init_parser(self) -> Dict:
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> str:
        self.calls.append(Path(file).name)
        if self.entered is not None:
            self.entered.set()
        if self.gate is not None:
            assert self.gate.wait(10), "the test never let the parse finish"
        return f"recognised text of {Path(file).name}"


@pytest.fixture
def redis(monkeypatch):
    fake = LockRedis()
    monkeypatch.setattr(parse_cache, "get_redis_instance", lambda: fake)
    return fake


@pytest.fixture
def cache_db(pg_conn, monkeypatch):
    """The parse cache on, in the test's database; one statement at a time, for the tests with two threads."""
    turn = threading.Lock()

    @contextmanager
    def _use_pg_conn():
        with turn:
            yield pg_conn

    storage = MemoryStorage()
    monkeypatch.setattr(parse_cache, "db_session", _use_pg_conn)
    monkeypatch.setattr(parse_cache, "_storage", lambda: storage)
    monkeypatch.setattr(settings, "PARSE_CACHE_ENABLED", True)
    monkeypatch.setattr(settings, "POSTGRES_URI", "postgresql://test")
    return pg_conn


def _folder(tmp_path: Path, name: str, files: Dict[str, bytes]) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    for file_name, data in files.items():
        (folder / file_name).write_bytes(data)
    return folder


def _reader(folder: Path, parser: BaseParser, user: str = "alice") -> SimpleDirectoryReader:
    return SimpleDirectoryReader(
        input_dir=str(folder), file_extractor={".pdf": parser}, file_metadata=lambda name: {}, parse_cache_user=user,
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# The lock
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestParseLock:
    def test_one_holder_at_a_time_per_user_and_content(self, redis):
        first, second = parse_cache.ParseLock("alice", SHA), parse_cache.ParseLock("alice", SHA)
        assert first.acquire() is True and second.acquire() is False
        # Another user's identical file, and another file of the same user, are theirs to parse.
        assert parse_cache.ParseLock("bob", SHA).acquire() is True
        assert parse_cache.ParseLock("alice", "b" * 64).acquire() is True
        first.release()
        assert second.acquire() is True
        second.release()

    def test_it_is_not_one_per_parser(self, redis):
        """Every parser of a file reads and writes the same record of its recognised pages (``pages_key``)."""
        assert parse_cache.lock_key("alice", SHA) == parse_cache.lock_key("alice", SHA)
        assert "alice" not in parse_cache.lock_key("alice", SHA)
        assert parse_cache.lock_key("alice", SHA) != parse_cache.lock_key("bob", SHA)

    def test_releasing_leaves_another_holders_lock_alone(self, redis):
        first = parse_cache.ParseLock("alice", SHA)
        assert first.acquire() is True
        # It expired (a stalled worker), and another parse took it.
        redis.expiry[parse_cache.lock_key("alice", SHA)] = time.time() - 1
        second = parse_cache.ParseLock("alice", SHA)
        assert second.acquire() is True
        first.release()
        assert parse_cache.ParseLock("alice", SHA).acquire() is False
        second.release()

    def test_it_is_renewed_while_held(self, redis, monkeypatch):
        monkeypatch.setattr(parse_cache, "LOCK_RENEW_SECONDS", 0.01)
        lock = parse_cache.ParseLock("alice", SHA)
        assert lock.acquire() is True
        key = parse_cache.lock_key("alice", SHA)
        # About to lapse: the holder's renewal pushes it out again.
        redis.expiry[key] = time.time() + 0.5
        deadline = time.time() + 5
        while redis.expiry[key] < time.time() + 10 and time.time() < deadline:
            time.sleep(0.01)
        assert redis.expiry[key] > time.time() + 10
        lock.release()
        assert redis.get(key) is None

    def test_without_redis_there_is_no_lock(self, monkeypatch):
        monkeypatch.setattr(parse_cache, "get_redis_instance", lambda: None)
        lock = parse_cache.ParseLock("alice", SHA)
        assert lock.acquire() is None
        lock.release()

    def test_a_redis_that_fails_is_no_lock_either(self, monkeypatch):
        class _Down:
            def set(self, *args, **kwargs):
                raise ConnectionError("redis down")

        monkeypatch.setattr(parse_cache, "get_redis_instance", lambda: _Down())
        assert parse_cache.ParseLock("alice", SHA).acquire() is None

    def test_a_wait_of_zero_turns_it_off(self, redis, monkeypatch):
        monkeypatch.setattr(settings, "PARSE_CACHE_LOCK_WAIT", 0)
        assert parse_cache.ParseLock("alice", SHA).acquire() is None
        assert redis.kv == {}


# ---------------------------------------------------------------------------
# Two parses of one file
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTwoParsesOfOneFile:
    def test_the_second_waits_for_the_first_and_reads_what_it_stored(self, redis, cache_db, tmp_path, monkeypatch):
        """Two ingests reach the same scan at the same time: one set of OCR requests."""
        scan = b"%PDF the same scan in two sources"
        calls: List[str] = []
        first_in, let_first_finish, second_waiting = threading.Event(), threading.Event(), threading.Event()

        def _sleep(seconds):
            second_waiting.set()
            time.sleep(0.01)

        monkeypatch.setattr(bulk, "_sleep", _sleep)
        first = _reader(_folder(tmp_path, "one", {"scan.pdf": scan}), _Ocr(calls, let_first_finish, first_in))
        second = _reader(_folder(tmp_path, "two", {"scan.pdf": scan}), _Ocr(calls))
        results: Dict[str, list] = {}

        def run(name, reader):
            results[name] = reader.load_data()

        a = threading.Thread(target=run, args=("first", first))
        a.start()
        assert first_in.wait(10)
        b = threading.Thread(target=run, args=("second", second))
        b.start()
        # The second found the file being parsed, and waits: it has not parsed it itself.
        assert second_waiting.wait(10) and calls == ["scan.pdf"]
        let_first_finish.set()
        a.join(10)
        b.join(10)

        assert calls == ["scan.pdf"]
        assert results["first"][0].text == results["second"][0].text == "recognised text of scan.pdf"
        assert (first.cache_hits, second.cache_hits) == (0, 1)
        assert redis.get(parse_cache.lock_key("alice", _sha(scan))) is None

    def test_the_second_goes_on_with_its_other_files_and_comes_back(self, redis, cache_db, tmp_path, monkeypatch):
        """A reader that finds a file being parsed is not idle: it reads what nobody else is reading first."""
        monkeypatch.setattr(bulk, "_sleep", lambda seconds: None)
        shared, own = b"%PDF shared scan", b"%PDF only in this source"
        other = parse_cache.ParseLock("alice", _sha(shared))
        assert other.acquire() is True
        calls: List[str] = []
        parser = _Ocr(calls)
        real_parse = parser.parse_file

        def parse(file, errors="ignore"):
            # While this reader parses its own file, the other parse finishes and stores its result.
            if Path(file).name == "b-own.pdf":
                parse_cache.ParseCache("alice").store(_sha(shared), parser, "recognised by the other ingest", {})
                other.release()
            return real_parse(file, errors)

        parser.parse_file = parse
        reader = _reader(_folder(tmp_path, "two", {"a-shared.pdf": shared, "b-own.pdf": own}), parser)

        docs = reader.load_data()

        assert calls == ["b-own.pdf"]
        assert sorted(doc.text for doc in docs) == ["recognised by the other ingest", "recognised text of b-own.pdf"]
        assert reader.cache_hits == 1 and reader.failed_files == []

    def test_a_holder_that_died_stops_renewing_and_the_waiter_parses(self, redis, cache_db, tmp_path, monkeypatch):
        scan = b"%PDF a scan whose first parse died"
        key = parse_cache.lock_key("alice", _sha(scan))
        redis.set(key, "a worker that was killed", nx=True, ex=parse_cache.LOCK_TTL_SECONDS)
        waits: List[float] = []

        def _sleep(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                # Nobody renewed it: it lapses.
                redis.expiry[key] = time.time() - 1

        monkeypatch.setattr(bulk, "_sleep", _sleep)
        calls: List[str] = []
        reader = _reader(_folder(tmp_path, "two", {"scan.pdf": scan}), _Ocr(calls))

        (doc,) = reader.load_data()

        assert calls == ["scan.pdf"] and doc.text == "recognised text of scan.pdf" and reader.cache_hits == 0
        assert len(waits) == 3 and set(waits) == {parse_cache.LOCK_POLL_SECONDS}
        # It parsed holding the lock itself, stored the parse, and let go.
        assert redis.get(key) is None
        assert parse_cache.ParseCache("alice").lookup(_sha(scan), reader.file_extractor[".pdf"]) is not None

    def test_a_holder_that_stores_nothing_hands_the_file_over(self, redis, cache_db, tmp_path, monkeypatch):
        """The first parse failed, or stopped part way (its pages are kept): the waiter parses, under the lock."""
        scan = b"%PDF a scan whose first parse stopped part way"
        other = parse_cache.ParseLock("alice", _sha(scan))
        assert other.acquire() is True
        monkeypatch.setattr(bulk, "_sleep", lambda seconds: other.release())
        calls: List[str] = []
        held: List[bool] = []
        parser = _Ocr(calls)
        real_parse = parser.parse_file

        def parse(file, errors="ignore"):
            held.append(parse_cache.ParseLock("alice", _sha(scan)).acquire())
            return real_parse(file, errors)

        parser.parse_file = parse

        docs = _reader(_folder(tmp_path, "two", {"scan.pdf": scan}), parser).load_data()

        assert len(docs) == 1 and calls == ["scan.pdf"] and held == [False]

    def test_a_wait_past_the_limit_parses_anyway(self, redis, cache_db, tmp_path, monkeypatch):
        scan = b"%PDF a scan another parse never finishes"
        other = parse_cache.ParseLock("alice", _sha(scan))
        assert other.acquire() is True
        monkeypatch.setattr(settings, "PARSE_CACHE_LOCK_WAIT", 900)
        clock = [1000.0]
        monkeypatch.setattr(bulk, "_monotonic", lambda: clock[0])
        waits: List[float] = []

        def _sleep(seconds):
            waits.append(seconds)
            clock[0] += seconds

        monkeypatch.setattr(bulk, "_sleep", _sleep)
        calls: List[str] = []
        reader = _reader(_folder(tmp_path, "two", {"scan.pdf": scan}), _Ocr(calls))

        (doc,) = reader.load_data()

        assert calls == ["scan.pdf"] and doc.text == "recognised text of scan.pdf"
        assert sum(waits) == 900
        # The other parse still has its lock.
        assert redis.get(parse_cache.lock_key("alice", _sha(scan))) is not None
        other.release()

    def test_another_users_identical_file_is_not_waited_for(self, redis, cache_db, tmp_path, monkeypatch):
        scan = b"%PDF the same scan, two users"
        assert parse_cache.ParseLock("bob", _sha(scan)).acquire() is True
        monkeypatch.setattr(bulk, "_sleep", lambda seconds: pytest.fail("it waited for another user's parse"))
        calls: List[str] = []
        _reader(_folder(tmp_path, "two", {"scan.pdf": scan}), _Ocr(calls)).load_data()
        assert calls == ["scan.pdf"]

    def test_a_file_nobody_else_parses_takes_and_frees_the_lock(self, redis, cache_db, tmp_path):
        scan = b"%PDF a scan"
        seen: List[bool] = []
        parser = _Ocr([])
        real_parse = parser.parse_file

        def parse(file, errors="ignore"):
            seen.append(redis.get(parse_cache.lock_key("alice", _sha(scan))) is not None)
            return real_parse(file, errors)

        parser.parse_file = parse
        _reader(_folder(tmp_path, "one", {"scan.pdf": scan}), parser).load_data()
        assert seen == [True] and redis.kv == {}

    def test_a_parse_that_fails_frees_the_lock(self, redis, cache_db, tmp_path):
        from docsgpt.parser.file.base_parser import DocumentParseError

        class _Broken(_Ocr):
            def parse_file(self, file: Path, errors: str = "ignore") -> str:
                raise DocumentParseError("not a PDF at all")

        with pytest.raises(DocumentParseError):
            _reader(_folder(tmp_path, "one", {"scan.pdf": b"%PDF broken"}), _Broken([])).load_data()
        assert redis.kv == {}

    def test_a_cache_hit_takes_no_lock(self, redis, cache_db, tmp_path, monkeypatch):
        scan = b"%PDF parsed before"
        calls: List[str] = []
        _reader(_folder(tmp_path, "one", {"scan.pdf": scan}), _Ocr(calls)).load_data()
        monkeypatch.setattr(redis, "set", lambda *args, **kwargs: pytest.fail("a cache hit asked for the lock"))
        reader = _reader(_folder(tmp_path, "two", {"scan.pdf": scan}), _Ocr(calls))
        reader.load_data()
        assert calls == ["scan.pdf"] and reader.cache_hits == 1

    def test_without_redis_both_parse_as_before(self, cache_db, tmp_path):
        scan = b"%PDF no redis"
        calls: List[str] = []
        _reader(_folder(tmp_path, "one", {"scan.pdf": scan}), _Ocr(calls)).load_data()
        assert calls == ["scan.pdf"]

    def test_a_reader_without_a_cache_takes_no_lock(self, redis, tmp_path):
        folder = _folder(tmp_path, "one", {"scan.pdf": b"%PDF no cache"})
        calls: List[str] = []
        reader = SimpleDirectoryReader(
            input_dir=str(folder), file_extractor={".pdf": _Ocr(calls)}, file_metadata=lambda name: {},
        )
        reader.load_data()
        assert calls == ["scan.pdf"] and redis.kv == {}
