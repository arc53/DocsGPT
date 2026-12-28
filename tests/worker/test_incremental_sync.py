"""Connector and remote syncs change only what changed: added, changed, moved and removed files.

The loader, the vector store and the internal upload API are in-memory stand-ins;
the reader, the chunker and the ``sources`` row are real.
"""

from __future__ import annotations

import datetime
import functools
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from docsgpt import worker
from docsgpt.parser import incremental, sync_health
from docsgpt.parser.connectors.base import BaseConnectorLoader, FileEntry, SelectionListing
from docsgpt.parser.file import ocr_usage
from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError, TransientParseError
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.vectorstore.base import BaseVectorStore


# ---------------------------------------------------------------------------
# Stand-ins
# ---------------------------------------------------------------------------


class MemoryStore(BaseVectorStore):
    """A vector store held in a dict; counts what it embeds and how often it writes."""

    def __init__(self) -> None:
        super().__init__()
        self.chunks: Dict[str, Dict[str, Any]] = {}
        self.embedded: List[str] = []
        self.next_id = 0
        self.fail_adds = False
        self.listing_broken = False
        self.delete_calls = 0

    def search(self, *args, **kwargs):
        return []

    def _put(self, text: str, metadata: Optional[dict]) -> str:
        self.next_id += 1
        cid = str(self.next_id)
        self.chunks[cid] = {"doc_id": cid, "text": text, "metadata": dict(metadata or {})}
        self.embedded.append(text)
        return cid

    def add_texts(self, texts, metadatas=None, *args, **kwargs):
        metadatas = metadatas or [{} for _ in texts]
        return [self._put(t, m) for t, m in zip(texts, metadatas)]

    def add_chunk(self, text, metadata=None, *args, **kwargs):
        return self._put(text, metadata)

    def add_chunks(self, texts, metadatas=None):
        if self.fail_adds == "after_write":
            # The chunks land, then the store answers with an error.
            self.add_texts(texts, metadatas)
            raise RuntimeError("connection reset after the write")
        if self.fail_adds:
            raise RuntimeError("embedding service down")
        return self.add_texts(texts, metadatas)

    def get_chunks(self, *args, **kwargs):
        # Like pgvector, Qdrant, Milvus and MongoDB: a failed query reads as no chunks.
        if self.listing_broken:
            return []
        return [dict(c, metadata=dict(c["metadata"])) for c in self.chunks.values()]

    def _scan_chunks(self):
        if self.listing_broken:
            raise RuntimeError("statement timeout")
        return self.get_chunks()

    def delete_chunk(self, chunk_id, *args, **kwargs):
        return self.chunks.pop(str(chunk_id), None) is not None

    def delete_chunks(self, chunk_ids):
        self.delete_calls += 1
        return sum(1 for cid in chunk_ids if self.chunks.pop(str(cid), None) is not None)

    def delete_index(self, *args, **kwargs):
        self.chunks.clear()

    def update_chunks_metadata(self, updates):
        count = 0
        for cid, meta in updates.items():
            if cid in self.chunks:
                self.chunks[cid]["metadata"] = dict(meta)
                count += 1
        return count

    def by_source(self) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        for cid, chunk in self.chunks.items():
            out.setdefault(chunk["metadata"].get("file_path") or chunk["metadata"].get("source"), []).append(cid)
        return out


class FakeDriveLoader(BaseConnectorLoader):
    """A connector whose files live in a dict; records every download."""

    def __init__(self, files: Dict[str, Dict[str, Any]]):
        self.connection_id = None
        self.files = files
        self.full_downloads = 0
        self.single_downloads: List[List[str]] = []
        self.download_failures: Dict[str, str] = {}
        self.listed = True

    def load_data(self, inputs):
        return []

    def list_selection(self, source_config):
        hidden = getattr(self, "hidden", set())
        return SelectionListing(
            entries=[
                FileEntry(
                    id=fid, path=f["path"], version=f["version"], url=f.get("url", f"https://drive/{fid}"),
                    size=f.get("size"),
                )
                for fid, f in self.files.items()
                if fid not in hidden
            ],
            complete=not hidden,
            unread=len(hidden),
            skipped=dict(getattr(self, "skipped", {})),
        )

    def sync_fingerprint(self, source_config):
        payload = sorted((f["path"], fid, f["version"]) for fid, f in self.files.items())
        return json.dumps(payload)

    def _write(self, local_dir: str, fid: str) -> None:
        target = Path(local_dir, self.files[fid]["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.files[fid]["text"])

    def download_to_directory(self, local_dir, source_config=None):
        self.full_downloads += 1
        failures = {}
        for fid in self.files:
            if fid in self.download_failures:
                failures[fid] = {"kind": self.download_failures[fid], "error": "refused"}
                continue
            self._write(local_dir, fid)
        downloaded = len(self.files) - len(failures)
        return {
            "files_downloaded": downloaded,
            "files_failed": len(failures),
            "empty_result": downloaded == 0,
            "sync_fingerprint": self.sync_fingerprint(source_config),
            "file_urls": {f["path"]: f"https://drive/{fid}" for fid, f in self.files.items()},
            "failures": failures,
        }

    def download_files(self, local_dir, file_ids):
        file_ids = list(file_ids)
        self.single_downloads.append(sorted(file_ids))
        failures = {}
        paths = {}
        for fid in file_ids:
            if fid in self.download_failures:
                failures[fid] = {"kind": self.download_failures[fid], "error": "refused"}
                continue
            self._write(local_dir, fid)
            paths[self.files[fid]["path"]] = fid
        return {
            "files_downloaded": len(paths),
            "files_failed": len(failures),
            "file_ids": paths,
            "file_urls": {p: f"https://drive/{fid}" for p, fid in paths.items()},
            "failures": failures,
        }


class FlakyParser(BaseParser):
    """Reads text files, failing the names in ``broken`` (``name -> "transient" | "permanent"``)."""

    def __init__(self) -> None:
        super().__init__()
        self.broken: Dict[str, str] = {}
        self.partial: set = set()
        self.parsed: List[str] = []
        #: Files that are scans: reading one bills this many pages of remote OCR.
        self.ocr_pages: Dict[str, int] = {}
        #: Scans that also have a text layer: readable, in part, without OCR.
        self.text_layers: set = set()
        self._refused: Dict[str, str] = {}

    def get_file_metadata(self, file):
        name = Path(file).name
        if name in self._refused:
            return {"ocr_refused": self._refused[name], "ocr_pages_refused": self.ocr_pages[name]}
        return {"ocr_pages_failed": 1} if name in self.partial else {}

    def _init_parser(self):
        return {}

    def parse_file(self, file, errors="ignore"):
        name = Path(file).name
        self.parsed.append(name)
        self._refused.pop(name, None)
        if name in self.ocr_pages:
            # As an OCR engine does: ask before the request, and send none when refused.
            refusal = ocr_usage.ocr_refusal()
            if refusal is not None:
                if name not in self.text_layers:
                    raise refusal.error()
                self._refused[name] = refusal.reason
                return f"the text layer of {name} " * 10
            ocr_usage.record_ocr_request("per-page", pages=self.ocr_pages[name])
        if name in self.broken:
            error = TransientParseError if self.broken[name] == "transient" else DocumentParseError
            raise error(f"cannot read {name}")
        return Path(file).read_text()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _files(n: int = 5) -> Dict[str, Dict[str, Any]]:
    return {
        f"id{i}": {"path": os.path.join("Docs", f"doc{i}.md"), "version": "v1", "text": f"# Doc {i}\n\nbody {i} " * 20}
        for i in range(n)
    }


@pytest.fixture
def harness(pg_conn, patch_worker_db, task_self, published, monkeypatch):
    """A Drive-like source of five files, synced through the real worker with in-memory stand-ins."""
    store = MemoryStore()
    loader = FakeDriveLoader(_files())
    parser = FlakyParser()
    monkeypatch.setattr(incremental, "_sleep", lambda seconds: None)
    monkeypatch.setattr(worker.ConnectorCreator, "is_supported", staticmethod(lambda s: True))
    monkeypatch.setattr(
        worker.ConnectorCreator, "create_connector",
        staticmethod(lambda source_type, session_token=None, connection_id=None: loader),
    )
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **kw: store,
    )
    monkeypatch.setattr(
        worker, "SimpleDirectoryReader",
        functools.partial(worker.SimpleDirectoryReader, file_extractor={".md": parser}),
    )

    def _embed(docs, folder, source_id, task, **kwargs):
        store.delete_index()
        store.add_texts([d.page_content for d in docs], [dict(d.metadata) for d in docs])

    monkeypatch.setattr(worker, "embed_and_store_documents", _embed)
    monkeypatch.setattr(worker, "assert_index_complete", lambda source_id: None)

    def _upload(full_path, file_data):
        # What the internal API stores for a sync (see docsgpt/api/internal/routes.py).
        repo = SourcesRepository(pg_conn)
        row = repo.get_for_update(file_data["id"])
        remote = dict(row.get("remote_data") or {})
        remote.pop("sync_fingerprint", None)
        if file_data.get("sync_fingerprint"):
            remote["sync_fingerprint"] = file_data["sync_fingerprint"]
        repo.update(file_data["id"], row["user_id"], {
            "directory_structure": json.loads(file_data["directory_structure"]),
            "tokens": file_data["tokens"],
            "remote_data": remote,
        })
        return {"status": "ok"}

    monkeypatch.setattr(worker, "upload_index", _upload)
    src = SourcesRepository(pg_conn).create(
        "drive", user_id="dave", type="connector:file", sync_frequency="daily",
        remote_data={"provider": "google_drive", "folder_ids": ["root"], "file_ids": [], "recursive": True},
    )

    class H:
        pass

    h = H()
    h.store, h.loader, h.parser, h.events, h.pg = store, loader, parser, published, pg_conn
    h.source_id = str(src["id"])

    def sync(config=None, retry_failed=False, scheduled=False):
        """A sync someone asked for; ``scheduled`` for the one the schedule runs, which nobody waits on."""
        return worker.ingest_connector(
            task_self, "drive", "dave", "google_drive", session_token="tok", folder_ids=["root"],
            operation_mode="sync", doc_id=h.source_id, sync_frequency="daily", config=config,
            retry_failed=retry_failed, **({"notify_skip": False, "lock_wait_seconds": 0} if scheduled else {}),
        )

    def row():
        repo = SourcesRepository(pg_conn)
        return {**repo.get(h.source_id, "dave"), "remote_files": repo.get_remote_files(h.source_id)}

    def reset():
        loader.full_downloads = 0
        loader.single_downloads.clear()
        store.embedded.clear()
        parser.parsed.clear()

    h.sync, h.row, h.reset = sync, row, reset
    return h


def _set_config(h, config):
    SourcesRepository(h.pg).update(h.source_id, "dave", {"config": config})


# ---------------------------------------------------------------------------
# The size check made from the listing, before any download
# ---------------------------------------------------------------------------


def _sized(h, size: int) -> None:
    """Give every listed file a size: Markdown estimates to a token per four bytes."""
    for f in h.loader.files.values():
        f["size"] = size


@pytest.mark.unit
class TestConnectorListingPreflight:

    def test_a_full_sync_clearly_over_the_cap_fails_before_any_download(self, harness, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _sized(harness, 40_000)
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)

        with pytest.raises(IngestTooLarge) as caught:
            harness.sync()

        assert caught.value.reason == "too_big_estimated"
        assert harness.loader.full_downloads == 0 and harness.loader.single_downloads == []
        assert harness.parser.parsed == [] and harness.store.embedded == []
        kind, payload = harness.events[-1]
        assert kind == "source.ingest.failed"
        assert payload["reason"] == "too_big_estimated" and payload["limit"] == 1000
        assert payload["estimate"] == {"files": 5, "bytes": 200_000, "unknown_size_files": 0, "tokens": 50_000}
        assert "about 50K tokens" in payload["error"]
        # The event carries it; the source keeps no copy nothing reads.
        assert "estimate" not in harness.row()["metadata"]

    def test_an_estimate_near_the_cap_is_left_to_the_exact_count(self, harness, monkeypatch):
        from docsgpt.core.settings import settings

        _sized(harness, 40_000)
        # Estimated at 50,000 tokens, within 1.5 times the cap; the files really hold far fewer.
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 40_000)

        result = harness.sync()

        # Estimated over the cap, so the files are fetched as they are read
        # rather than all up front; they all fit, and the source is whole.
        assert result["status"] == "complete" and "ingest_limit" not in result
        assert harness.loader.full_downloads == 0
        assert harness.loader.single_downloads == [[f"id{i}" for i in range(5)]]
        assert "ingest_limit" not in harness.row()["metadata"]

    def test_too_many_listed_files_fail_before_any_download(self, harness, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.parser.ingest_limits import IngestTooLarge

        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 4)

        with pytest.raises(IngestTooLarge) as caught:
            harness.sync()

        assert caught.value.reason == "too_many_files"
        assert harness.loader.full_downloads == 0
        assert harness.events[-1][1]["reason"] == "too_many_files"

    def test_an_incremental_sync_is_not_refused_on_the_estimate(self, harness, monkeypatch):
        from docsgpt.core.settings import settings

        harness.sync()
        _sized(harness, 40_000)
        # The estimate is now clearly over the cap, but only one file changed:
        # what the index holds is counted exactly, and it fits.
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 20_000)
        harness.loader.files["id2"].update(version="v2", text="# Doc 2\n\nrewritten " * 20)
        harness.reset()

        changed = harness.sync()
        assert changed["incremental"] is True and changed["files_changed"] == 1
        assert harness.loader.full_downloads == 0

        unchanged = harness.sync()
        assert unchanged["status"] == "unchanged"

    def test_a_cap_of_zero_never_refuses(self, harness, monkeypatch):
        from docsgpt.core.settings import settings

        _sized(harness, 10**9)
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 0)
        monkeypatch.setattr(settings, "INGEST_MAX_FILE_BYTES", 0)

        assert harness.sync()["status"] == "complete"

    def _rebuild_with_another_model(self, harness, monkeypatch, limit: int):
        """Index the source, then make its next sync a full rebuild whose estimate is clearly over ``limit``."""
        from docsgpt.core.settings import settings

        harness.sync()
        assert 0 < int(harness.row()["tokens"]) < limit
        # Built with another embedding model: the next sync rebuilds the whole index.
        SourcesRepository(harness.pg).update(harness.source_id, "dave", {"model": "an-older-model"})
        _sized(harness, 40_000)
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", limit)
        harness.reset()

    def test_a_rebuild_of_a_source_that_measured_within_the_cap_is_not_refused_on_the_estimate(
        self, harness, monkeypatch,
    ):
        # Estimated at 50,000 tokens against a cap of 20,000, but the index
        # this source already has was counted, and it fits.
        self._rebuild_with_another_model(harness, monkeypatch, limit=20_000)

        result = harness.sync()

        assert result["status"] == "complete" and "incremental" not in result
        assert harness.loader.single_downloads == [[f"id{i}" for i in range(5)]]

    def test_a_rebuild_of_a_source_that_measured_over_the_cap_is_refused_on_the_estimate(
        self, harness, monkeypatch,
    ):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        self._rebuild_with_another_model(harness, monkeypatch, limit=20_000)
        SourcesRepository(harness.pg).update(harness.source_id, "dave", {"tokens": "25000"})

        with pytest.raises(IngestTooLarge) as caught:
            harness.sync()

        assert caught.value.reason == "too_big_estimated"
        assert harness.loader.full_downloads == 0

    @pytest.mark.parametrize("tokens", [None, "", "0", "not a number"])
    def test_a_source_never_measured_is_decided_by_the_estimate(self, harness, monkeypatch, tokens):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        self._rebuild_with_another_model(harness, monkeypatch, limit=20_000)
        SourcesRepository(harness.pg).update(harness.source_id, "dave", {"tokens": tokens})

        with pytest.raises(IngestTooLarge):
            harness.sync()

        assert harness.loader.full_downloads == 0

    def test_a_first_ingest_clearly_over_the_cap_fails_before_any_download(
        self, harness, task_self, monkeypatch,
    ):
        from docsgpt.core.settings import settings
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _sized(harness, 40_000)
        monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", 1000)

        with pytest.raises(IngestTooLarge):
            worker.ingest_connector(
                task_self, "drive", "dave", "google_drive", session_token="tok", folder_ids=["root"],
                operation_mode="upload",
            )

        assert harness.loader.full_downloads == 0
        kind, payload = harness.events[-1]
        assert kind == "source.ingest.failed" and payload["reason"] == "too_big_estimated"
        assert payload["estimate"]["tokens"] == 50_000


# ---------------------------------------------------------------------------
# A sync that fails the same way pauses its source; its owner is told once
# ---------------------------------------------------------------------------


@pytest.fixture
def notices(monkeypatch):
    """Every notice a source's owner is sent, instead of the notification itself."""
    from docsgpt.parser import sync_health

    sent: List[Any] = []
    monkeypatch.setattr(sync_health, "send_notice", sent.append)
    return sent


def _metadata(h) -> Dict[str, Any]:
    return h.row()["metadata"] or {}


def _too_many_files(monkeypatch, limit: int = 4) -> None:
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "INGEST_MAX_FILES", limit)


@pytest.mark.unit
class TestSyncPausesItself:

    def test_a_failure_that_would_repeat_pauses_at_once(self, harness, notices, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)

        with pytest.raises(IngestTooLarge):
            harness.sync(scheduled=True)

        metadata = _metadata(harness)
        pause = metadata["sync_paused"]
        assert (pause["reason"], pause["limit"], pause["count"]) == ("too_many_files", 4, 5)
        assert pause["since"] and pause["selection"]
        assert metadata["sync_failures"]["count"] == 1 and metadata["sync_failures"]["reason"] == "too_many_files"
        (notice,) = notices
        assert (notice.kind, notice.owner, notice.name, notice.source_id) == (
            "source_paused", "dave", "drive", harness.source_id,
        )
        assert "more than 4 files" in notice.body and "Sync now" in notice.body

    def test_a_selection_estimated_far_too_big_pauses_with_its_numbers(self, harness, notices, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _limit(monkeypatch, 1000)
        _sized(harness, 40_000)

        with pytest.raises(IngestTooLarge):
            harness.sync(scheduled=True)

        pause = _metadata(harness)["sync_paused"]
        assert (pause["reason"], pause["limit"], pause["tokens"], pause["files"]) == (
            "too_big_estimated", 1000, 50_000, 5,
        )
        assert "about 50K tokens, limit 1K" in notices[0].body

    def test_nothing_fitting_pauses_and_names_the_file(self, harness, notices, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        each = _file_tokens(harness)
        _rebuild_next(harness)
        _sized(harness, 4)
        _limit(monkeypatch, each // 2)

        with pytest.raises(IngestTooLarge):
            harness.sync(scheduled=True)

        pause = _metadata(harness)["sync_paused"]
        assert pause["reason"] == "nothing_fits" and pause["file"] == os.path.join("Docs", "doc0.md")
        assert len(notices) == 1

    def test_a_rebuild_of_nothing_but_scans_refused_ocr_pauses(self, harness, allowance, notices):
        from docsgpt.parser.file.base_parser import OcrRefusedError

        harness.parser.ocr_pages = {f"doc{i}.md": 2 for i in range(5)}
        allowance.set(0.01)
        allowance.spend(0.01)

        with pytest.raises(OcrRefusedError):
            harness.sync(scheduled=True)

        pause = _metadata(harness)["sync_paused"]
        assert (pause["reason"], pause["ocr"]) == ("ocr_refused", "budget")
        (notice,) = notices
        assert notice.kind == "source_paused" and "usage quota is used up" in notice.body

    def test_failures_that_might_pass_pause_after_three_in_a_row(self, harness, notices, monkeypatch):
        def _down(source_config):
            raise RuntimeError("the provider answered 503")

        monkeypatch.setattr(harness.loader, "list_selection", _down)

        for expected in (1, 2):
            with pytest.raises(RuntimeError):
                harness.sync(scheduled=True)
            metadata = _metadata(harness)
            assert metadata["sync_failures"]["count"] == expected and "sync_paused" not in metadata
        assert notices == []
        with pytest.raises(RuntimeError):
            harness.sync(scheduled=True)

        pause = _metadata(harness)["sync_paused"]
        assert (pause["reason"], pause["count"]) == ("repeated_failures", 3)
        assert "503" in pause["error"] and len(notices) == 1
        assert "3 failed syncs in a row" in notices[0].body
        # When it is tried again: its first daily slot once the day's wait is over, not "in 1 day".
        again = sync_health.retry_at(pause, harness.source_id, "daily")
        assert f"at its next scheduled sync, on {again:%Y-%m-%d %H:%M} UTC" in notices[0].body
        assert again >= datetime.datetime.fromisoformat(pause["retry_after"])

    def test_the_setting_moves_the_threshold_and_zero_turns_it_off(self, harness, notices, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(harness.loader, "list_selection", lambda config: (_ for _ in ()).throw(RuntimeError("x")))
        monkeypatch.setattr(settings, "SYNC_PAUSE_AFTER_FAILURES", 0)
        for _ in range(5):
            with pytest.raises(RuntimeError):
                harness.sync(scheduled=True)
        assert "sync_paused" not in _metadata(harness) and _metadata(harness)["sync_failures"]["count"] == 5
        monkeypatch.setattr(settings, "SYNC_PAUSE_AFTER_FAILURES", 6)
        with pytest.raises(RuntimeError):
            harness.sync(scheduled=True)
        assert _metadata(harness)["sync_paused"]["reason"] == "repeated_failures"

    def test_an_attempt_celery_will_retry_is_not_counted(self, harness, notices, task_self, monkeypatch):
        monkeypatch.setattr(harness.loader, "list_selection", lambda config: (_ for _ in ()).throw(RuntimeError("x")))
        task_self.max_retries = 3
        task_self.dont_autoretry_for = ()
        task_self.request.retries = 1

        with pytest.raises(RuntimeError):
            harness.sync(scheduled=True)
        assert "sync_failures" not in _metadata(harness)

        task_self.request.retries = 3
        with pytest.raises(RuntimeError):
            harness.sync(scheduled=True)
        assert _metadata(harness)["sync_failures"]["count"] == 1

    def test_a_sync_that_runs_through_forgets_the_failures(self, harness, notices, monkeypatch):
        real = harness.loader.list_selection
        monkeypatch.setattr(harness.loader, "list_selection", lambda config: (_ for _ in ()).throw(RuntimeError("x")))
        for _ in range(2):
            with pytest.raises(RuntimeError):
                harness.sync(scheduled=True)
        monkeypatch.setattr(harness.loader, "list_selection", real)

        assert harness.sync(scheduled=True)["status"] == "complete"

        assert "sync_failures" not in _metadata(harness)
        # The count starts again: two more failures do not pause.
        monkeypatch.setattr(harness.loader, "list_selection", lambda config: (_ for _ in ()).throw(RuntimeError("x")))
        for _ in range(2):
            with pytest.raises(RuntimeError):
                harness.sync(scheduled=True)
        assert "sync_paused" not in _metadata(harness)

    def test_a_sync_someone_asked_for_that_runs_through_lifts_the_pause(self, harness, notices, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)
        with pytest.raises(IngestTooLarge):
            harness.sync(scheduled=True)
        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 10_000)

        assert harness.sync(scheduled=True)["status"] == "complete"

        metadata = _metadata(harness)
        assert "sync_paused" not in metadata and "sync_failures" not in metadata

    def test_a_connection_that_needs_signing_in_again_is_not_counted(self, harness, notices, monkeypatch):
        def _signed_out(source_config):
            raise worker.ConnectorAuthError("sign in again")

        monkeypatch.setattr(harness.loader, "list_selection", _signed_out)
        for _ in range(4):
            with pytest.raises(Exception):
                harness.sync(scheduled=True)
        assert "sync_failures" not in _metadata(harness) and notices == []

    def test_a_pause_for_want_of_a_payer_is_left_alone(self, harness, notices, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        no_payer = {"reason": "sync_no_payer", "since": "2026-11-01T00:00:00+00:00"}
        SourcesRepository(harness.pg).set_metadata_key(harness.source_id, "dave", "sync_paused", no_payer)
        # Only the file cap is put back afterwards: the fixtures' own patches stay.
        with monkeypatch.context() as capped:
            _too_many_files(capped)
            with pytest.raises(IngestTooLarge):
                harness.sync(scheduled=True)

        assert _metadata(harness)["sync_paused"] == no_payer and notices == []
        result = harness.sync(scheduled=True)
        assert result["status"] in ("complete", "unchanged")
        assert _metadata(harness)["sync_paused"] == no_payer


def _paused_row(h) -> Dict[str, Any]:
    return SourcesRepository(h.pg).get(h.source_id, "dave")


@pytest.mark.unit
class TestPausedSourceAndTheSchedule:

    @pytest.fixture
    def paused(self, harness, notices, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)
        with pytest.raises(IngestTooLarge):
            harness.sync()
        harness.reset()
        return harness

    def test_the_pause_holds_while_nothing_changed(self, paused):
        row = _paused_row(paused)
        assert worker._sync_pause_holds(row, row["metadata"]) is True
        assert "sync_paused" in _metadata(paused)

    def test_a_raised_cap_resumes_it(self, paused, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 5000)
        row = _paused_row(paused)

        assert worker._sync_pause_holds(row, row["metadata"]) is False

        metadata = _metadata(paused)
        assert "sync_paused" not in metadata and "sync_failures" not in metadata

    def test_a_changed_selection_resumes_it(self, paused):
        SourcesRepository(paused.pg).update(paused.source_id, "dave", {
            "remote_data": {"provider": "google_drive", "folder_ids": ["a-subfolder"], "file_ids": []},
        })
        row = _paused_row(paused)
        assert worker._sync_pause_holds(row, row["metadata"]) is False
        assert "sync_paused" not in _metadata(paused)

    def test_what_a_sync_writes_into_the_selection_does_not(self, paused):
        row = _paused_row(paused)
        row["remote_data"] = {**row["remote_data"], "sync_fingerprint": "abc", "failed_files": []}
        assert worker._sync_pause_holds(row, row["metadata"]) is True

    def test_a_source_that_is_not_paused_runs(self, harness):
        row = _paused_row(harness)
        assert worker._sync_pause_holds(row, row["metadata"]) is False
        assert worker._sync_pause_holds(row, {"sync_paused": {"reason": "sync_no_payer"}}) is False

    def test_an_ocr_pause_lifts_once_ocr_may_run(self, harness, allowance, notices):
        from docsgpt.parser.file.base_parser import OcrRefusedError

        harness.parser.ocr_pages = {f"doc{i}.md": 2 for i in range(5)}
        allowance.set(0.01)
        allowance.spend(0.01)
        with pytest.raises(OcrRefusedError):
            harness.sync()
        row = _paused_row(harness)
        assert worker._sync_pause_holds(row, row["metadata"]) is True

        allowance.reset()

        row = _paused_row(harness)
        assert worker._sync_pause_holds(row, row["metadata"]) is False
        assert "sync_paused" not in _metadata(harness)

    def test_the_scheduled_connector_sync_does_not_run_a_paused_source(self, paused, task_self, monkeypatch):
        from docsgpt.connectors import service
        from docsgpt.storage.db.repositories.connector_sessions import ConnectorSessionsRepository

        # The source syncs through a connected account of its owner's.
        connection = {"id": "11111111-1111-4111-8111-111111111111", "user_id": "dave", "provider": "google_drive"}
        monkeypatch.setattr(ConnectorSessionsRepository, "get", lambda self, connection_id: connection)
        monkeypatch.setattr(service, "connector_enabled", lambda conn, row: True)
        monkeypatch.setattr(service, "normalize_status", lambda row: "connected")
        ran = []
        monkeypatch.setattr(worker, "ingest_connector", lambda *args, **kwargs: ran.append(kwargs) or {})
        row = {**_paused_row(paused), "connection_id": connection["id"]}
        monkeypatch.setattr(worker, "db_readonly", _reading(row, paused.pg))

        # A sync queued before the source paused finds the pause and stops.
        assert worker.sync_connector_source(task_self, paused.source_id) == {"status": "paused"}
        assert ran == []

        # Once the pause is lifted the same task runs it.
        monkeypatch.setattr(worker, "db_readonly", _reading({**row, "metadata": {}}, paused.pg))
        assert worker.sync_connector_source(task_self, paused.source_id)["status"] == "success"
        assert len(ran) == 1


def _reading(source_row, pg):
    """A ``db_readonly`` whose first query answers with ``source_row`` (a source that has a connection)."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    class _Conn:
        def execute(self, statement, params=None):
            if "FROM sources WHERE id" in str(statement):
                return SimpleNamespace(fetchone=lambda: SimpleNamespace(_mapping=source_row))
            return pg.execute(statement, params)

        def __getattr__(self, name):
            return getattr(pg, name)

    @contextmanager
    def _readonly():
        yield _Conn()

    return _readonly


def _scheduled_remote_sync(source_id: str, **kwargs) -> Dict[str, Any]:
    """The remote sync as the schedule queues it: nobody waits on it."""
    return worker.sync(
        MagicMock(), "https://x", "crawl", "dave", "crawler", "daily", "classic", doc_id=source_id,
        **{"notify_skip": False, "lock_wait_seconds": 0, **kwargs},
    )


@pytest.mark.unit
@pytest.mark.usefixtures("syncs_due")
class TestScheduleSkipsPausedRemoteSources:

    def _tick(self, remote, task_self, monkeypatch, days_later: int = 0) -> List[str]:
        """One tick of the scheduler; ``days_later`` puts it at a later slot of the (daily) source."""
        dispatched: List[str] = []
        monkeypatch.setattr(
            worker, "_dispatch_scheduled_sync",
            lambda key, **kwargs: dispatched.append(kwargs["doc_id"]) or "dispatched",
        )
        monkeypatch.setattr(worker, "_scheduled_sync_key", lambda doc_id, slot: f"key-{doc_id}")
        now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days_later)
        self.result = worker.sync_worker(task_self, now=now)
        return dispatched

    def test_a_source_over_the_token_cap_pauses_on_its_first_failed_sync(self, remote, notices, monkeypatch):
        _limit(monkeypatch, 5)

        with pytest.raises(Exception):
            remote.sync()

        assert "sync_paused" not in (remote.row()["metadata"] or {})
        # The scheduled path: the sync task reports the error, and the source pauses at once.
        result = _scheduled_remote_sync(str(remote.row()["id"]))

        assert result["status"] == "error"
        pause = remote.row()["metadata"]["sync_paused"]
        assert pause["reason"] == "too_many_tokens" and pause["limit"] == 5
        (notice,) = notices
        assert notice.kind == "source_paused" and "smaller sources" in notice.body

    def test_the_tick_does_not_dispatch_it_again(self, remote, notices, task_self, monkeypatch):
        source_id = str(remote.row()["id"])
        assert self._tick(remote, task_self, monkeypatch) == [source_id]
        _limit(monkeypatch, 5)
        _scheduled_remote_sync(source_id)

        assert self._tick(remote, task_self, monkeypatch, days_later=1) == []
        assert self.result["sync_skipped"] == 1 and self.result["sync_dispatched"] == 0

    def test_a_raised_limit_lets_the_next_tick_dispatch_it(self, remote, notices, task_self, monkeypatch):
        source_id = str(remote.row()["id"])
        _limit(monkeypatch, 5)
        _scheduled_remote_sync(source_id)
        _limit(monkeypatch, 10_000_000)

        assert self._tick(remote, task_self, monkeypatch) == [source_id]
        assert "sync_paused" not in (remote.row()["metadata"] or {})

    def test_a_remote_sync_that_keeps_failing_pauses_after_three(self, remote, notices, monkeypatch):
        source_id = str(remote.row()["id"])
        monkeypatch.setattr(remote.loader, "load_data", lambda inputs: (_ for _ in ()).throw(RuntimeError("timeout")))
        for _ in range(3):
            _scheduled_remote_sync(source_id)
        pause = remote.row()["metadata"]["sync_paused"]
        assert (pause["reason"], pause["count"]) == ("repeated_failures", 3) and len(notices) == 1


@pytest.mark.unit
class TestOneNoticePerStateChange:

    def test_a_source_that_stays_partial_is_announced_once(self, harness, notices, monkeypatch):
        each = _file_tokens(harness)
        _rebuild_next(harness)
        _sized(harness, 4)
        _limit(monkeypatch, each * 3 + each // 2)

        harness.sync()
        _rebuilt(harness)
        for _ in range(3):
            harness.sync()
        harness.loader.files["id0"].update(version="v2", text="# Doc 0\n\nedited 0 " * 20)
        harness.sync()

        (notice,) = notices
        assert notice.kind == "source_partial" and "3 of 5 files" in notice.body
        assert notice.detail["state"] == "partial"

    def test_partial_again_after_fitting_is_a_new_state(self, harness, notices, monkeypatch):
        each = _file_tokens(harness)
        _rebuild_next(harness)
        _sized(harness, 4)
        _limit(monkeypatch, each * 3 + each // 2)
        harness.sync()
        _rebuilt(harness)
        _limit(monkeypatch, each * 10)
        harness.sync()
        assert "ingest_limit" not in _metadata(harness)
        _limit(monkeypatch, each * 5 + each // 2)
        harness.loader.files["new"] = {
            "path": os.path.join("Docs", "new.md"), "version": "v1", "text": "# New\n\nbody " * 60,
        }

        harness.sync()

        assert [notice.kind for notice in notices] == ["source_partial", "source_partial"]

    def test_skipped_ocr_is_announced_once_a_period(self, harness, allowance, notices, monkeypatch):
        from datetime import datetime, timezone

        _scans(harness)
        allowance.set(0.01)
        allowance.spend(0.01)
        # Both periods are fixed, so the test does not depend on the month it runs in.
        monkeypatch.setattr(ocr_usage, "_period_start", lambda now=None: datetime(2026, 12, 1, tzinfo=timezone.utc))

        harness.sync()
        for _ in range(3):
            harness.sync()

        (notice,) = notices
        assert notice.kind == "source_ocr_skipped" and "2 files" in notice.body
        # A new period, and the files still wait: the owner is told again, once.
        monkeypatch.setattr(ocr_usage, "_period_start", lambda now=None: datetime(2027, 1, 1, tzinfo=timezone.utc))
        harness.loader.files["id0"].update(version="v2")
        harness.sync()
        harness.sync()
        assert [n.kind for n in notices] == ["source_ocr_skipped", "source_ocr_skipped"]

    def test_skipped_ocr_is_announced_in_a_new_period_with_nothing_changed(
        self, harness, allowance, notices, monkeypatch,
    ):
        """An unchanged selection whose scans still wait is announced again once a new period begins."""
        from datetime import datetime, timezone

        _scans(harness)
        allowance.set(0.01)
        allowance.spend(0.01)
        monkeypatch.setattr(ocr_usage, "_period_start", lambda now=None: datetime(2026, 12, 1, tzinfo=timezone.utc))
        harness.sync()
        harness.sync()
        assert [n.kind for n in notices] == ["source_ocr_skipped"]

        monkeypatch.setattr(ocr_usage, "_period_start", lambda now=None: datetime(2027, 1, 1, tzinfo=timezone.utc))
        harness.sync()
        harness.sync()

        assert [n.kind for n in notices] == ["source_ocr_skipped", "source_ocr_skipped"]
        assert _metadata(harness)["ocr_skipped"]["period_start"].startswith("2027-01-01")

    def test_a_paused_source_is_announced_once_however_often_it_is_tried(self, harness, notices, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)
        for _ in range(3):
            with pytest.raises(IngestTooLarge):
                harness.sync(scheduled=True)
        assert [notice.kind for notice in notices] == ["source_paused"]
        assert _metadata(harness)["sync_failures"]["count"] == 3

    def test_the_person_who_asked_is_named_for_a_teams_source(self, harness, notices, task_self, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)
        with pytest.raises(IngestTooLarge):
            worker.ingest_connector(
                task_self, "drive", "dave", "google_drive", session_token="tok", folder_ids=["root"],
                operation_mode="sync", doc_id=harness.source_id, actor_id="erin",
            )
        assert notices[0].actor_id == "erin"


@pytest.mark.unit
class TestWhoHearsOfAPause:

    def test_the_person_who_pressed_sync_now_gets_no_notice_of_their_own_failure(self, harness, notices, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)

        with pytest.raises(IngestTooLarge):
            harness.sync()

        # The source still pauses; the failure is on their screen already.
        assert _metadata(harness)["sync_paused"]["reason"] == "too_many_files" and notices == []

    def test_the_owner_hears_when_someone_else_asked_for_the_sync(self, harness, notices, task_self, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)
        with pytest.raises(IngestTooLarge):
            worker.ingest_connector(
                task_self, "drive", "dave", "google_drive", session_token="tok", folder_ids=["root"],
                operation_mode="sync", doc_id=harness.source_id, actor_id="erin",
            )
        # A team editor of dave's source pressed Sync now: dave, the owner, is told.
        (notice,) = notices
        assert (notice.owner, notice.actor_id) == ("dave", "erin")

    def test_a_scheduled_failure_tells_the_owner(self, harness, notices, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)
        with pytest.raises(IngestTooLarge):
            harness.sync(scheduled=True)
        assert [notice.owner for notice in notices] == ["dave"]

    @pytest.mark.parametrize("recipients, told", [(["erin"], False), (["alice", "erin"], True), (["alice"], True)])
    def test_a_teams_source_tells_everyone_but_only_the_starter(self, monkeypatch, recipients, told):
        """A team member's Sync now: no notice when it would reach them alone, one when the admins get it."""
        from docsgpt.parser import sync_health
        from docsgpt.parser.ingest_limits import IngestTooLarge
        from docsgpt.workspaces.principal import principal_id

        team = principal_id("11111111-1111-4111-8111-111111111111")
        sent = []
        monkeypatch.setattr(sync_health, "send_notice", sent.append)
        monkeypatch.setattr(sync_health, "notice_recipients", lambda owner, actor, kind: recipients)
        stored = {}

        class _Repo:
            def __init__(self, conn) -> None:
                pass

            def get_for_update(self, source_id, owner):
                return {"id": source_id, "name": "Team drive", "metadata": {}, "remote_data": {}}

            def set_metadata_key(self, source_id, owner, key, value):
                stored[key] = value

        from contextlib import contextmanager

        @contextmanager
        def _conn():
            yield object()

        monkeypatch.setattr(worker, "SourcesRepository", _Repo)
        monkeypatch.setattr(worker, "db_session", _conn)

        worker._record_sync_failure(
            MagicMock(), {"id": "s-1"}, team, IngestTooLarge("too_many_files", 5, 4, "x"), "erin",
            final=True, manual=True,
        )

        assert stored["sync_paused"]["reason"] == "too_many_files"
        assert bool(sent) is told


@pytest.mark.unit
class TestRepeatedFailuresBackOff:
    """A pause for failures that might pass lifts itself after 1 day, then 2, 4 and 7, for one sync each."""

    @pytest.fixture
    def clock(self, monkeypatch):
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace

        from docsgpt.parser import sync_health

        state = SimpleNamespace(now=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc))
        state.advance = lambda **kwargs: setattr(state, "now", state.now + timedelta(**kwargs))
        monkeypatch.setattr(sync_health, "utcnow", lambda: state.now)
        return state

    @pytest.fixture
    def failing(self, harness, monkeypatch):
        """A source whose provider is down, and a switch to bring it back."""
        real = harness.loader.list_selection

        def _down(source_config):
            raise RuntimeError("the provider answered 503")

        monkeypatch.setattr(harness.loader, "list_selection", _down)
        harness.recover = lambda: monkeypatch.setattr(harness.loader, "list_selection", real)
        return harness

    def _tick(self, h) -> bool:
        """What the schedule does: skip a paused source, else run its sync. Returns whether it ran."""
        row = _paused_row(h)
        if worker._sync_pause_holds(row, row["metadata"]):
            return False
        try:
            h.sync(scheduled=True)
        except RuntimeError:
            pass
        return True

    def test_it_is_tried_again_after_a_day_then_two_four_and_seven(self, failing, notices, clock):
        h = failing
        for _ in range(3):
            assert self._tick(h)
        assert _metadata(h)["sync_paused"]["wait_days"] == 1 and len(notices) == 1

        waits = []
        for _ in range(5):
            wait = _metadata(h)["sync_paused"]["wait_days"]
            waits.append(wait)
            # Until the wait is over nothing runs, however often the schedule ticks.
            clock.advance(days=wait, minutes=-1)
            assert not self._tick(h) and not self._tick(h)
            clock.advance(minutes=1)
            # Then one sync: it fails, and the source is paused again at once.
            assert self._tick(h)
            assert not self._tick(h)

        assert waits == [1, 2, 4, 7, 7]
        # One notice, for the first pause: the renewals are not news.
        assert len(notices) == 1
        pause = _metadata(h)["sync_paused"]
        assert pause["reason"] == "repeated_failures" and pause["renewed"] is True

    def test_a_retry_that_runs_through_ends_it(self, failing, notices, clock):
        h = failing
        for _ in range(3):
            self._tick(h)
        clock.advance(days=1)
        h.recover()

        assert self._tick(h)

        metadata = _metadata(h)
        assert "sync_paused" not in metadata and "sync_failures" not in metadata
        # A later outage starts over: three failures, a one-day wait, and a notice.
        failing_again = h.loader.list_selection

        def _down(source_config):
            raise RuntimeError("down again")

        h.loader.list_selection = _down
        for _ in range(3):
            assert self._tick(h)
        assert _metadata(h)["sync_paused"]["wait_days"] == 1 and len(notices) == 2
        h.loader.list_selection = failing_again

    def test_sync_now_starts_over(self, failing, notices, clock, pg_conn):
        from docsgpt.parser import sync_health

        h = failing
        for _ in range(3):
            self._tick(h)
        clock.advance(days=1)
        self._tick(h)
        assert _metadata(h)["sync_paused"]["wait_days"] == 2

        # What the Sync now routes do before queueing.
        sync_health.clear_failure_pause(pg_conn, h.source_id, "dave")

        assert "sync_failures" not in _metadata(h)
        for expected in (1, 2):
            with pytest.raises(RuntimeError):
                h.sync(scheduled=True)
            assert _metadata(h)["sync_failures"]["count"] == expected and "sync_paused" not in _metadata(h)

    def test_a_changed_selection_starts_over_not_a_retry(self, failing, notices, clock):
        """Re-picking the folder is a fresh start: the old count and backoff must not pause it at its first failure."""
        h = failing
        for _ in range(3):
            self._tick(h)
        clock.advance(days=1)
        self._tick(h)
        assert _metadata(h)["sync_paused"]["wait_days"] == 2
        SourcesRepository(h.pg).update(h.source_id, "dave", {
            "remote_data": {"provider": "google_drive", "folder_ids": ["another-folder"], "file_ids": []},
        })

        # The pause lifts at once (no wait), and the failures are forgotten with it.
        row = _paused_row(h)
        assert worker._sync_pause_holds(row, row["metadata"]) is False
        metadata = _metadata(h)
        assert "sync_paused" not in metadata and "sync_failures" not in metadata

        # It takes three failures to pause again, for one day, and that is news.
        for expected in (1, 2):
            assert self._tick(h)
            assert _metadata(h)["sync_failures"]["count"] == expected and "sync_paused" not in _metadata(h)
        assert self._tick(h)
        pause = _metadata(h)["sync_paused"]
        assert pause["wait_days"] == 1 and not pause.get("renewed") and len(notices) == 2

    def test_a_deterministic_pause_does_not_wait_out_anything(self, harness, notices, clock, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        _too_many_files(monkeypatch)
        with pytest.raises(IngestTooLarge):
            harness.sync(scheduled=True)
        clock.advance(days=400)
        row = _paused_row(harness)
        assert worker._sync_pause_holds(row, row["metadata"]) is True


@pytest.mark.unit
class TestPartialListingReportsWhatWasSkipped:
    def test_the_filters_counts_are_in_the_result_and_the_event(self, harness):
        harness.sync()
        harness.reset()
        harness.loader.hidden = {"id4"}
        harness.loader.skipped = {"excluded_dir": 2, "file_too_big": 1}

        result = harness.sync()

        assert result["status"] == "partial"
        assert result["skipped"] == {"excluded_dir": 2, "file_too_big": 1}
        kind, payload = harness.events[-1]
        assert payload["skipped"] == {"excluded_dir": 2, "file_too_big": 1}


# ---------------------------------------------------------------------------
# No balance, no OCR: the files that need it wait, the rest are indexed
# ---------------------------------------------------------------------------


@pytest.fixture
def allowance(harness, billed, monkeypatch):
    """Dave's spending limit, checked for real: scans cost $0.004 a page and usage rows land in the test's database."""
    from contextlib import contextmanager

    from sqlalchemy import text

    from docsgpt.storage.db.repositories.quota_policies import QuotaPoliciesRepository

    reads: List[str] = []

    @contextmanager
    def _readonly():
        reads.append("read")
        yield harness.pg

    monkeypatch.setattr("docsgpt.quotas.run_limits.db_readonly", _readonly)
    monkeypatch.setattr("docsgpt.quotas.run_limits.settings.QUOTA_PERIOD", "month")
    # A hosted engine, whose requests somebody pays for (the default engine is local, and free).
    monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: False)

    class Allowance:
        rows = staticmethod(billed)
        limit_reads = reads

        def set(self, usd: float) -> None:
            QuotaPoliciesRepository(harness.pg).upsert(
                scope="user", subject_id="dave", bucket="all", cost_limit_usd=usd,
            )

        def spend(self, usd: float) -> None:
            from docsgpt.storage.db.repositories.token_usage import TokenUsageRepository

            TokenUsageRepository(harness.pg).insert(user_id="dave", prompt_tokens=1, cost=usd)

        def reset(self) -> None:
            """A new period: nothing spent yet."""
            harness.pg.execute(text("DELETE FROM token_usage WHERE user_id = 'dave'"))

    return Allowance()


def _scans(h) -> None:
    """Two of the five files are scans: ``doc1`` is image-only, ``doc3`` also has a text layer."""
    h.parser.ocr_pages = {"doc1.md": 3, "doc3.md": 2}
    h.parser.text_layers = {"doc3.md"}


@pytest.fixture
def out_of_allowance(harness, allowance):
    """A first sync by an owner whose allowance is already used up."""
    _scans(harness)
    harness.sync()
    harness.reset()
    allowance.set(0.05)
    allowance.spend(0.05)
    # The scans change, so the sync has them to read.
    harness.loader.files["id1"].update(version="v2")
    harness.loader.files["id3"].update(version="v2")
    allowance.limit_reads.clear()
    harness.before = len(allowance.rows())
    harness.result = harness.sync()
    return harness


@pytest.mark.unit
class TestOcrAllowance:

    def test_a_payer_at_the_limit_gets_no_ocr_request(self, out_of_allowance, allowance):
        h = out_of_allowance
        assert len(allowance.rows()) == h.before
        assert h.parser.parsed == ["doc1.md", "doc3.md"]
        # Resolved once, checked once: the second file was refused without another query.
        assert allowance.limit_reads == ["read", "read"]

    def test_the_sync_is_not_failed_and_says_what_waits(self, out_of_allowance):
        h = out_of_allowance
        assert h.result["status"] == "complete" and h.result["files_failed"] == 0
        assert h.result["ocr_skipped"] == {"reason": "budget", "files": 2}
        kind, payload = h.events[-1]
        assert kind == "source.ingest.completed" and payload["ocr_skipped"] == {"reason": "budget", "files": 2}
        stored = h.row()["metadata"]["ocr_skipped"]
        assert (stored["reason"], stored["files"]) == ("budget", 2) and stored["since"]

    def test_a_file_with_a_text_layer_is_indexed_from_it(self, out_of_allowance):
        h = out_of_allowance
        path = os.path.join("Docs", "doc3.md")
        texts = [h.store.chunks[cid]["text"] for cid in h.store.by_source()[path]]
        assert all("the text layer of doc3.md" in text for text in texts)
        assert h.row()["remote_files"]["files"]["id3"]["version"] == "v2"
        assert h.result["files_changed"] == 1

    def test_an_image_only_file_keeps_what_the_index_had(self, out_of_allowance):
        h = out_of_allowance
        # Its new version could not be read: the old one stays, and stays recorded.
        assert h.row()["remote_files"]["files"]["id1"]["version"] == "v1"
        assert os.path.join("Docs", "doc1.md") in h.store.by_source()

    def test_both_are_marked_pending_in_the_manifest(self, out_of_allowance):
        h = out_of_allowance
        skipped = _skipped(h)
        assert {fid: record["reason"] for fid, record in skipped.items()} == {"id1": "ocr_budget", "id3": "ocr_budget"}
        assert all(record["version"] == "v2" for record in skipped.values())
        row = h.row()
        assert "failed" not in row["remote_files"] and "failed_files" not in row["remote_data"]
        assert "sync_fingerprint" not in row["remote_data"] and "ingest_limit" not in row["metadata"]

    def test_while_the_allowance_is_out_they_are_not_downloaded_again(self, out_of_allowance, allowance):
        h = out_of_allowance
        since = h.row()["metadata"]["ocr_skipped"]["since"]
        h.reset()
        allowance.limit_reads.clear()

        for _ in range(2):
            assert h.sync()["status"] == "unchanged"

        assert h.loader.single_downloads == [] and h.parser.parsed == []
        # One resolution and one check per sync, and no request.
        assert allowance.limit_reads == ["read"] * 4 and len(allowance.rows()) == h.before
        assert h.row()["metadata"]["ocr_skipped"]["since"] == since

    def test_a_reset_allowance_ocrs_them_on_the_next_sync_without_a_rebuild(self, out_of_allowance, allowance):
        h = out_of_allowance
        h.reset()
        allowance.reset()

        result = h.sync()

        assert result["incremental"] is True and result["status"] == "complete" and "ocr_skipped" not in result
        assert h.loader.full_downloads == 0 and h.loader.single_downloads == [["id1", "id3"]]
        # Only the two that waited are read, and only their pages are billed.
        assert sorted(h.parser.parsed) == ["doc1.md", "doc3.md"]
        assert sorted(row["billed_pages"] for row in allowance.rows()) == [2, 3]
        row = h.row()
        assert "skipped" not in row["remote_files"] and "ocr_skipped" not in row["metadata"]
        assert row["remote_files"]["files"]["id1"]["version"] == "v2"
        texts = [h.store.chunks[cid]["text"] for cid in h.store.by_source()[os.path.join("Docs", "doc3.md")]]
        assert not any("the text layer of" in text for text in texts)
        assert row["remote_data"]["sync_fingerprint"]
        h.reset()
        assert h.sync()["status"] == "unchanged" and h.parser.parsed == []

    def test_a_payer_under_the_limit_is_unaffected(self, harness, allowance):
        _scans(harness)
        allowance.set(100.0)

        result = harness.sync()

        assert result["status"] == "complete" and "ocr_skipped" not in result
        assert sorted(row["billed_pages"] for row in allowance.rows()) == [2, 3]
        row = harness.row()
        assert "skipped" not in row["remote_files"] and "ocr_skipped" not in row["metadata"]

    def test_the_request_that_crosses_the_limit_is_the_last(self, harness, allowance):
        _scans(harness)
        allowance.set(0.01)

        result = harness.sync()

        # ``doc1`` (3 pages, $0.012) crosses the $0.01 limit; ``doc3`` gets no OCR.
        assert [row["billed_pages"] for row in allowance.rows()] == [3]
        assert result["ocr_skipped"] == {"reason": "budget", "files": 1}
        assert _skipped(harness)["id3"]["reason"] == "ocr_budget" and "id1" not in _skipped(harness)
        assert "id3" in harness.row()["remote_files"]["files"]

    def test_the_limits_are_resolved_once_per_ingest(self, harness, allowance, monkeypatch):
        _scans(harness)
        allowance.set(100.0)
        started = []
        real = worker.RunLimits.start

        def _start(*args, **kwargs):
            started.append(kwargs)
            return real(*args, **kwargs)

        monkeypatch.setattr(worker.RunLimits, "start", staticmethod(_start))

        harness.sync()

        assert started == [{"bucket": "direct", "kind": "knowledge"}]

    def test_a_first_ingest_of_nothing_but_scans_fails_with_the_reason(self, harness, allowance):
        from docsgpt.parser.file.base_parser import OcrRefusedError

        harness.parser.ocr_pages = {f"doc{i}.md": 2 for i in range(5)}
        allowance.set(0.01)
        allowance.spend(0.01)

        with pytest.raises(OcrRefusedError, match="Usage quota reached"):
            harness.sync()

        assert harness.store.embedded == [] and allowance.rows()[1:] == []
        assert "OCR was not run" in harness.events[-1][1]["error"]

    def test_a_full_rebuild_leaves_them_out_and_records_them(self, harness, allowance):
        _scans(harness)
        allowance.set(0.01)
        allowance.spend(0.01)

        result = harness.sync()

        assert result["status"] == "complete" and result["ocr_skipped"] == {"reason": "budget", "files": 2}
        row = harness.row()
        assert sorted(row["remote_files"]["files"]) == ["id0", "id2", "id3", "id4"]
        assert {fid: r["reason"] for fid, r in _skipped(harness).items()} == {"id1": "ocr_budget", "id3": "ocr_budget"}
        assert os.path.join("Docs", "doc1.md") not in incremental.structure_files(row["directory_structure"])
        assert "files_failed" not in result and "sync_fingerprint" not in row["remote_data"]
        assert row["metadata"]["ocr_skipped"]["files"] == 2


@pytest.mark.unit
class TestOcrWithNobodyToPay:

    @pytest.fixture
    def unpaid(self, harness, billed, monkeypatch):
        """A source whose OCR nobody can be billed for (a team's, with no payer left)."""
        _scans(harness)
        monkeypatch.setattr(worker, "_ingest_payer", lambda *args, **kwargs: None)
        return harness

    def test_a_hosted_engine_is_not_used(self, unpaid, billed, monkeypatch):
        monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: False)

        result = unpaid.sync()

        assert billed() == [] and result["ocr_skipped"] == {"reason": "no_payer", "files": 2}
        assert {r["reason"] for r in _skipped(unpaid).values()} == {"no_payer"}
        assert unpaid.row()["metadata"]["ocr_skipped"]["reason"] == "no_payer"

    def test_the_operators_own_hardware_still_ocrs(self, unpaid, monkeypatch):
        monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: True)

        result = unpaid.sync()

        assert "ocr_skipped" not in result and "skipped" not in unpaid.row()["remote_files"]

    def test_a_payer_turning_up_ocrs_what_waited(self, unpaid, billed, monkeypatch):
        monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: False)
        unpaid.sync()
        unpaid.reset()
        monkeypatch.setattr(worker, "_ingest_payer", lambda *args, **kwargs: "dave")

        result = unpaid.sync()

        assert result["incremental"] is True and "ocr_skipped" not in result
        assert sorted(unpaid.parser.parsed) == ["doc1.md", "doc3.md"]
        assert sorted(row["billed_pages"] for row in billed()) == [2, 3]


# ---------------------------------------------------------------------------
# OCR turned off for a source: text layers only, and only those files are read again when it is turned back on
# ---------------------------------------------------------------------------

OCR_OFF = {"parsing": {"ocr": "off"}}


@pytest.fixture
def ocr_off(harness, billed):
    """A source with two scans (``doc1`` image-only, ``doc3`` with a text layer) and OCR turned off, synced once."""
    _scans(harness)
    _set_config(harness, OCR_OFF)
    harness.result = harness.sync(config=OCR_OFF)
    harness.rows = billed
    return harness


@pytest.mark.unit
class TestSourceWithOcrOff:

    def test_no_ocr_is_sent_or_billed(self, ocr_off):
        assert ocr_off.rows() == []
        assert "ocr" not in _metadata(ocr_off)

    def test_text_layers_are_indexed_and_scans_left_out(self, ocr_off):
        h = ocr_off
        assert h.result["status"] == "complete" and "files_failed" not in h.result
        row = h.row()
        assert sorted(row["remote_files"]["files"]) == ["id0", "id2", "id3", "id4"]
        texts = [h.store.chunks[cid]["text"] for cid in h.store.by_source()[os.path.join("Docs", "doc3.md")]]
        assert all("the text layer of doc3.md" in text for text in texts)
        assert os.path.join("Docs", "doc1.md") not in h.store.by_source()

    def test_the_files_are_counted_as_ocr_off(self, ocr_off):
        h = ocr_off
        assert {fid: record["reason"] for fid, record in _skipped(h).items()} == {"id1": "ocr_off", "id3": "ocr_off"}
        assert h.result["ocr_skipped"] == {"reason": "off", "files": 2}
        stored = _metadata(h)["ocr_skipped"]
        assert (stored["reason"], stored["files"]) == ("off", 2)

    def test_nobody_is_notified_of_their_own_choice(self, harness, billed, notices):
        _scans(harness)
        _set_config(harness, OCR_OFF)
        harness.sync(config=OCR_OFF, scheduled=True)
        assert notices == [] and _metadata(harness)["ocr_skipped"]["reason"] == "off"

    def test_later_syncs_read_nothing_again(self, ocr_off):
        h = ocr_off
        h.reset()
        for _ in range(2):
            assert h.sync(config=OCR_OFF)["status"] == "unchanged"
        assert h.loader.single_downloads == [] and h.parser.parsed == [] and h.rows() == []

    def test_turning_it_back_on_reads_only_those_files(self, ocr_off):
        h = ocr_off
        h.reset()
        _set_config(h, {})

        result = h.sync()

        assert result["incremental"] is True and "ocr_skipped" not in result
        # Not the three files that needed no OCR: only the scan and the mixed file.
        assert h.loader.single_downloads == [["id1", "id3"]] and h.loader.full_downloads == 0
        assert sorted(h.parser.parsed) == ["doc1.md", "doc3.md"]
        assert sorted(row["billed_pages"] for row in h.rows()) == [2, 3]
        row = h.row()
        assert "skipped" not in row["remote_files"] and "ocr_skipped" not in row["metadata"]
        assert sorted(row["remote_files"]["files"]) == [f"id{i}" for i in range(5)]
        texts = [h.store.chunks[cid]["text"] for cid in h.store.by_source()[os.path.join("Docs", "doc3.md")]]
        assert not any("the text layer of" in text for text in texts)

    def test_turning_it_off_reads_nothing_again_and_keeps_the_text(self, harness, billed):
        _scans(harness)
        harness.sync()
        before = {path: list(ids) for path, ids in harness.store.by_source().items()}
        harness.reset()
        _set_config(harness, OCR_OFF)

        result = harness.sync(config=OCR_OFF)

        # The OCR'd text stays in the index; nothing is downloaded or parsed for the switch.
        assert result["status"] == "unchanged"
        assert harness.loader.single_downloads == [] and harness.parser.parsed == []
        assert harness.store.by_source() == before and len(billed()) == 2
        assert "skipped" not in harness.row()["remote_files"]

    def test_files_waiting_for_a_balance_are_not_retried_while_it_is_off(self, out_of_allowance, allowance):
        h = out_of_allowance
        h.reset()
        allowance.reset()
        _set_config(h, OCR_OFF)

        assert h.sync(config=OCR_OFF)["status"] == "unchanged"
        assert h.loader.single_downloads == [] and set(_skipped(h)) == {"id1", "id3"}

    def test_a_changed_scan_is_read_from_its_text_layer_while_it_is_off(self, ocr_off):
        h = ocr_off
        h.reset()
        h.loader.files["id3"].update(version="v2")

        result = h.sync(config=OCR_OFF)

        assert result["files_changed"] == 1 and h.parser.parsed == ["doc3.md"] and h.rows() == []
        assert _skipped(h)["id3"]["version"] == "v2" and _skipped(h)["id3"]["reason"] == "ocr_off"

    def test_a_rebuild_of_nothing_but_scans_pauses_until_it_is_turned_on(self, harness, billed, notices):
        from docsgpt.parser.file.base_parser import OcrRefusedError

        harness.parser.ocr_pages = {f"doc{i}.md": 2 for i in range(5)}
        _set_config(harness, OCR_OFF)

        with pytest.raises(OcrRefusedError, match="turned off for this source"):
            harness.sync(config=OCR_OFF, scheduled=True)

        pause = _metadata(harness)["sync_paused"]
        assert (pause["reason"], pause["ocr"]) == ("ocr_refused", "off")
        assert "turned off for this source" in notices[0].body
        # A balance does not lift it: only turning OCR back on does.
        row = _paused_row(harness)
        assert worker._sync_pause_holds(row, row["metadata"]) is True
        _set_config(harness, {})
        row = _paused_row(harness)
        assert worker._sync_pause_holds(row, row["metadata"]) is False

    def test_the_parse_settings_recorded_on_failed_files_follow_the_choice(self):
        assert worker._parse_settings_key(OCR_OFF) != worker._parse_settings_key(None)
        assert worker._parse_settings_key({}) == worker._parse_settings_key(None)
        assert worker._ocr_off(OCR_OFF) is True
        assert worker._ocr_off(None) is False and worker._ocr_off({"parsing": {"ocr": "bogus"}}) is False


# ---------------------------------------------------------------------------
# The token limit: files are read until it is reached, and what fits is indexed
# ---------------------------------------------------------------------------


def _file_tokens(h) -> int:
    """Index the five files without a limit and return what one of them holds (they are all alike)."""
    h.sync()
    tokens = {record["tokens"] for record in h.row()["remote_files"]["files"].values()}
    assert len(tokens) == 1
    h.reset()
    return tokens.pop()


def _rebuild_next(h) -> None:
    """Make the next sync rebuild the whole index (it was built with another embedding model)."""
    SourcesRepository(h.pg).update(h.source_id, "dave", {"model": "an-older-model"})


def _rebuilt(h) -> None:
    """What the upload stores once a rebuild is in: the index is of the current embedding model."""
    SourcesRepository(h.pg).update(h.source_id, "dave", {"model": worker.settings.EMBEDDINGS_NAME})


def _limit(monkeypatch, tokens: int) -> None:
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "INGEST_MAX_TOKENS", int(tokens))


def _skipped(h) -> Dict[str, Dict[str, Any]]:
    return {record["id"]: record for record in h.row()["remote_files"].get("skipped", [])}


def _indexed_paths(h) -> List[str]:
    return sorted(path for path in h.store.by_source() if path)


@pytest.fixture
def over_limit(harness, monkeypatch):
    """A source of five like files rebuilt under a limit that three and a half of them fill."""
    each = _file_tokens(harness)
    _rebuild_next(harness)
    # Small listed sizes: the estimate says everything fits, and the count made while reading says otherwise.
    _sized(harness, 4)
    _limit(monkeypatch, each * 3 + each // 2)
    harness.each = each
    harness.limit = each * 3 + each // 2
    harness.result = harness.sync()
    _rebuilt(harness)
    return harness


@pytest.mark.unit
class TestConnectorTokenBudget:

    def test_a_rebuild_over_the_limit_keeps_what_fits(self, over_limit):
        h = over_limit
        state = {
            "state": "partial", "indexed_files": 3, "total_files": 5, "skipped_files": 2,
            "indexed_tokens": h.each * 3, "limit": h.limit,
        }
        assert h.result["status"] == "partial" and h.result["ingest_limit"] == state
        assert h.result["tokens"] == h.each * 3
        assert _indexed_paths(h) == [os.path.join("Docs", f"doc{i}.md") for i in range(3)]
        row = h.row()
        assert sorted(row["remote_files"]["files"]) == ["id0", "id1", "id2"]
        assert incremental.structure_files(row["directory_structure"]).keys() == set(_indexed_paths(h))
        assert int(row["tokens"]) == h.each * 3
        stored = row["metadata"]["ingest_limit"]
        assert {k: v for k, v in stored.items() if k != "at"} == state and stored["at"]
        kind, payload = h.events[-1]
        assert kind == "source.ingest.completed" and payload["ingest_limit"] == state

    def test_reading_stops_at_the_file_that_does_not_fit(self, over_limit):
        # The fourth file was read to learn it does not fit; the fifth was never opened, so nothing OCR'd it.
        assert over_limit.parser.parsed == ["doc0.md", "doc1.md", "doc2.md", "doc3.md"]

    def test_the_files_left_out_are_recorded_not_failed(self, over_limit):
        h = over_limit
        skipped = _skipped(h)
        assert set(skipped) == {"id3", "id4"}
        assert all(record["reason"] == "over_limit" and record["limit"] == h.limit for record in skipped.values())
        assert all(record["version"] == "v1" for record in skipped.values())
        # What the file that was read came to is kept; the other was never read.
        assert skipped["id3"]["tokens"] >= h.each // 2 and "tokens" not in skipped["id4"]
        row = h.row()
        assert "failed" not in row["remote_files"] and "failed_files" not in row["remote_data"]
        assert "files_failed" not in h.result
        # No fingerprint: it would vouch for an index of the whole selection.
        assert "sync_fingerprint" not in row["remote_data"]

    def test_the_next_sync_neither_downloads_nor_reads_them(self, over_limit):
        h = over_limit
        h.reset()

        for _ in range(2):
            assert h.sync()["status"] == "unchanged"

        assert h.loader.full_downloads == 0 and h.loader.single_downloads == []
        assert h.parser.parsed == [] and h.store.embedded == []
        assert set(_skipped(h)) == {"id3", "id4"}
        assert h.row()["metadata"]["ingest_limit"]["state"] == "partial"

    def test_a_raised_limit_readmits_them(self, over_limit, monkeypatch):
        h = over_limit
        h.reset()
        _limit(monkeypatch, h.each * 10)

        result = h.sync()

        assert result["status"] == "complete" and result["incremental"] is True
        assert result["files_added"] == 2 and "ingest_limit" not in result
        assert h.loader.single_downloads == [["id3", "id4"]] and h.loader.full_downloads == 0
        row = h.row()
        assert len(row["remote_files"]["files"]) == 5 and "skipped" not in row["remote_files"]
        assert "ingest_limit" not in row["metadata"]
        assert len(_indexed_paths(h)) == 5

    def test_a_limit_raised_a_little_takes_in_what_now_fits(self, over_limit, monkeypatch):
        h = over_limit
        h.reset()
        _limit(monkeypatch, h.each * 4 + h.each // 2)

        result = h.sync()

        assert result["status"] == "partial" and result["files_added"] == 1
        assert result["ingest_limit"]["indexed_files"] == 4 and result["ingest_limit"]["skipped_files"] == 1
        assert len(h.row()["remote_files"]["files"]) == 4 and len(_skipped(h)) == 1

    def test_a_new_version_of_a_skipped_file_is_read_again(self, over_limit):
        h = over_limit
        h.loader.files["id4"].update(version="v2")
        h.reset()

        result = h.sync()

        # Read, and still too big: left out again, under its new version.
        assert h.loader.single_downloads == [["id4"]] and h.parser.parsed == ["doc4.md"]
        assert result["status"] == "partial" and result["files_added"] == 0
        skipped = _skipped(h)
        assert skipped["id4"]["version"] == "v2" and skipped["id4"]["tokens"] >= h.each // 2
        assert skipped["id3"]["version"] == "v1"
        assert h.sync()["status"] == "unchanged"

    def test_removing_a_file_lets_a_skipped_one_in(self, over_limit):
        h = over_limit
        del h.loader.files["id0"]
        h.reset()

        result = h.sync()

        assert result["files_removed"] == 1 and result["files_added"] >= 1
        assert "id3" in h.row()["remote_files"]["files"]
        assert os.path.join("Docs", "doc0.md") not in h.store.by_source()
        assert int(h.row()["tokens"]) <= h.limit

    def test_a_skipped_file_that_leaves_the_selection_is_forgotten(self, over_limit):
        h = over_limit
        del h.loader.files["id3"]
        del h.loader.files["id4"]
        h.reset()

        assert h.sync()["status"] == "unchanged"

        assert _skipped(h) == {} and "ingest_limit" not in h.row()["metadata"]
        assert h.loader.single_downloads == []

    def test_the_owners_limit_decides_not_the_setting(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _rebuild_next(harness)
        _sized(harness, 4)
        seen = []

        def _limit_for(user_id):
            seen.append(user_id)
            return each * 2 + each // 2

        monkeypatch.setattr(worker, "token_limit_for", _limit_for)

        result = harness.sync()

        assert result["status"] == "partial" and result["ingest_limit"]["indexed_files"] == 2
        assert result["ingest_limit"]["limit"] == each * 2 + each // 2
        assert set(seen) == {"dave"}

    def test_nothing_fitting_beside_a_scan_ocr_may_not_read_says_both(self, harness, allowance, monkeypatch):
        """The scan is not over the limit: splitting the files would not get it read."""
        from docsgpt.parser.ingest_limits import IngestTooLarge

        each = _file_tokens(harness)
        _rebuild_next(harness)
        _sized(harness, 4)
        _limit(monkeypatch, each // 2)
        harness.parser.ocr_pages = {"doc1.md": 3}
        allowance.set(0.01)
        allowance.spend(0.01)

        with pytest.raises(IngestTooLarge) as caught:
            harness.sync()

        error = caught.value
        assert error.reason == "nothing_fits" and (error.ocr, error.ocr_files) == ("budget", 1)
        assert "1 needs OCR" in str(error) and "each has more than" not in str(error)
        event = harness.events[-1][1]
        assert (event["reason"], event["ocr"]) == ("nothing_fits", "budget")

    def test_not_one_file_fitting_fails_the_sync(self, harness, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        each = _file_tokens(harness)
        _rebuild_next(harness)
        # Tiny listed sizes: the estimate lets the sync start, and the first file read is already too big.
        _sized(harness, 4)
        _limit(monkeypatch, each // 2)
        before = _indexed_paths(harness)

        with pytest.raises(IngestTooLarge) as caught:
            harness.sync()

        assert caught.value.reason == "nothing_fits" and caught.value.limit == each // 2
        first = os.path.join("Docs", "doc0.md")
        assert first in str(caught.value)
        assert harness.events[-1][1]["reason"] == "nothing_fits" and harness.events[-1][1]["file"] == first
        # Each file is over the limit on its own, and each was read to learn it.
        assert harness.parser.parsed == [f"doc{i}.md" for i in range(5)]
        assert harness.store.embedded == [] and _indexed_paths(harness) == before

    def test_one_file_over_the_whole_limit_does_not_keep_the_others_out(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _rebuild_next(harness)
        _sized(harness, 4)
        limit = each * 2 + each // 2
        _limit(monkeypatch, limit)
        # The first file read is far more than the source could ever hold.
        harness.loader.files["id0"]["text"] = "# Doc 0\n\nbody 0 " * 400

        result = harness.sync()

        assert result["status"] == "partial"
        assert result["ingest_limit"]["indexed_files"] == 2 and result["ingest_limit"]["skipped_files"] == 3
        assert _indexed_paths(harness) == [os.path.join("Docs", f"doc{i}.md") for i in (1, 2)]
        # Reading went on past it, and stopped at the first file that only lacked room.
        assert harness.parser.parsed == ["doc0.md", "doc1.md", "doc2.md", "doc3.md"]
        skipped = _skipped(harness)
        assert set(skipped) == {"id0", "id3", "id4"}
        assert skipped["id0"]["tokens"] > limit and skipped["id3"]["tokens"] <= limit
        assert "tokens" not in skipped["id4"]

    def test_a_file_over_the_whole_limit_is_not_read_again(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _rebuild_next(harness)
        _sized(harness, 4)
        _limit(monkeypatch, each * 2 + each // 2)
        harness.loader.files["id0"]["text"] = "# Doc 0\n\nbody 0 " * 400
        harness.sync()
        _rebuilt(harness)
        harness.reset()

        for _ in range(2):
            assert harness.sync()["status"] == "unchanged"

        assert harness.loader.single_downloads == [] and harness.loader.full_downloads == 0
        assert harness.parser.parsed == []
        # Not even when files are removed: the whole limit could not hold it.
        del harness.loader.files["id1"]
        del harness.loader.files["id2"]
        harness.sync()
        assert "id0" not in [fid for batch in harness.loader.single_downloads for fid in batch]
        assert "doc0.md" not in harness.parser.parsed and "id0" in _skipped(harness)

    def test_a_rebuild_leaves_a_file_clearly_too_big_by_its_listed_size_unread(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _rebuild_next(harness)
        limit = each * 10
        _limit(monkeypatch, limit)
        _sized(harness, 4)
        # Listed at twice the limit (a token per four bytes), where the margin is one and a half times.
        harness.loader.files["id0"]["size"] = limit * 2 * 4

        result = harness.sync()

        assert result["status"] == "partial" and result["ingest_limit"]["indexed_files"] == 4
        assert harness.loader.full_downloads == 0
        assert "id0" not in [fid for batch in harness.loader.single_downloads for fid in batch]
        assert "doc0.md" not in harness.parser.parsed
        record = _skipped(harness)["id0"]
        assert record["estimate"] == limit * 2 and "tokens" not in record and record["limit"] == limit

    def test_everything_fitting_leaves_no_mark(self, harness):
        result = harness.sync()
        assert result["status"] == "complete" and "ingest_limit" not in result
        row = harness.row()
        assert "skipped" not in row["remote_files"] and "ingest_limit" not in row["metadata"]
        assert row["remote_data"]["sync_fingerprint"]

    def test_estimated_not_to_fit_the_files_are_fetched_as_they_are_read(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _rebuild_next(harness)
        limit = each * 3 + each // 2
        _limit(monkeypatch, limit)
        # Listed sizes that estimate just over the limit (and under the preflight margin).
        _sized(harness, 4 * (limit * 6 // 5) // 5)
        monkeypatch.setattr(worker, "_BUDGET_FETCH_BATCH", 1)

        result = harness.sync()

        assert result["status"] == "partial" and result["ingest_limit"]["indexed_files"] == 3
        # Nothing is downloaded up front, and the file past the one that reached the limit never is.
        assert harness.loader.full_downloads == 0
        assert harness.loader.single_downloads == [["id0"], ["id1"], ["id2"], ["id3"]]
        assert _skipped(harness)["id3"]["tokens"] and "tokens" not in _skipped(harness)["id4"]

    def test_smaller_files_get_in_first_when_the_estimate_says_they_will_not_all_fit(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _rebuild_next(harness)
        limit = each * 3 + each // 2
        _limit(monkeypatch, limit)
        size = 4 * (limit * 6 // 5) // 5
        for index, (file_id, entry) in enumerate(harness.loader.files.items()):
            # Listed largest first.
            entry["size"] = size + (5 - index)

        harness.sync()

        assert sorted(harness.row()["remote_files"]["files"]) == ["id2", "id3", "id4"]
        assert set(_skipped(harness)) == {"id0", "id1"}


@pytest.mark.unit
class TestIncrementalSyncOverTheBudget:

    def _grow(self, h, count: int) -> List[str]:
        added = []
        for index in range(count):
            file_id = f"new{index}"
            h.loader.files[file_id] = {
                "path": os.path.join("Docs", f"new{index}.md"), "version": "v1",
                "text": f"# Doc {index}\n\nbody {index} " * 20,
            }
            added.append(file_id)
        return added

    def test_changes_are_applied_up_to_the_limit(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _limit(monkeypatch, each * 6 + each // 2)
        self._grow(harness, 3)

        result = harness.sync()

        assert result["incremental"] is True and result["status"] == "partial"
        assert result["files_added"] == 1 and result["files_failed"] == 0
        assert result["ingest_limit"] == {
            "state": "partial", "indexed_files": 6, "total_files": 8, "skipped_files": 2,
            "indexed_tokens": each * 6, "limit": each * 6 + each // 2,
        }
        assert len(harness.row()["remote_files"]["files"]) == 6 and len(_skipped(harness)) == 2
        assert harness.row()["metadata"]["ingest_limit"]["skipped_files"] == 2
        assert "sync_fingerprint" not in harness.row()["remote_data"]

    def test_downloads_stop_with_the_budget(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _limit(monkeypatch, each * 6 + each // 2)
        self._grow(harness, 4)
        monkeypatch.setattr(worker, "_BUDGET_FETCH_BATCH", 1)

        harness.sync()

        # One fits, the next is read and turned away, and the last two are never fetched.
        assert len(harness.loader.single_downloads) == 2
        assert len(harness.parser.parsed) == 2
        unread = [record for record in _skipped(harness).values() if "tokens" not in record]
        assert len(_skipped(harness)) == 3 and len(unread) == 2

    def test_a_new_file_over_the_whole_limit_does_not_keep_later_ones_out(self, harness, monkeypatch):
        each = _file_tokens(harness)
        limit = each * 7
        _limit(monkeypatch, limit)
        new = self._grow(harness, 2)
        harness.loader.files[new[0]]["text"] = "# Huge\n\nbody " * 2000

        result = harness.sync()

        assert result["status"] == "partial" and result["files_added"] == 1 and result["files_failed"] == 0
        assert new[1] in harness.row()["remote_files"]["files"]
        skipped = _skipped(harness)
        assert set(skipped) == {new[0]} and skipped[new[0]]["tokens"] > limit
        harness.reset()
        for _ in range(2):
            assert harness.sync()["status"] == "unchanged"
        assert harness.loader.single_downloads == [] and harness.parser.parsed == []

    def test_a_changed_file_now_over_the_whole_limit_keeps_its_old_version(self, harness, monkeypatch):
        each = _file_tokens(harness)
        limit = each * 7
        _limit(monkeypatch, limit)
        old_path = os.path.join("Docs", "doc2.md")
        before = harness.store.by_source()[old_path]
        harness.loader.files["id2"].update(version="v2", text="# Doc 2\n\nbody " * 2000)
        new = self._grow(harness, 1)

        result = harness.sync()

        assert result["status"] == "partial" and result["files_changed"] == 0 and result["files_added"] == 1
        assert harness.store.by_source()[old_path] == before
        assert _skipped(harness)["id2"]["tokens"] > limit and new[0] in harness.row()["remote_files"]["files"]

    def test_a_deferred_change_takes_back_the_room_it_was_credited_with(self, harness, monkeypatch):
        """Admission counts a shrinking file's credit; deferred, it keeps its old chunks, so what used it must go.

        Without that the last guard refused the whole sync, removals included.
        """
        loader = harness.loader
        loader.files.clear()
        big, small = "# A\n\nalpha " * 300, "# A\n\nalpha2 " * 30
        loader.files.update({
            "A": {"path": "a.md", "version": "v1", "text": big},
            "H": {"path": "h.md", "version": "v1", "text": "# H\n\nhotel " * 40},
            "C": {"path": "c.md", "version": "v1", "text": "# C\n\ncharlie " * 10},
            # Probes, to learn what the new versions come to; removed by the sync under test.
            "PA": {"path": "pa.md", "version": "v1", "text": small},
            "PN": {"path": "pn.md", "version": "v1", "text": "# N\n\nnovel " * 300},
        })
        harness.sync()
        tokens = {file_id: record["tokens"] for file_id, record in harness.row()["remote_files"]["files"].items()}
        harness.reset()
        # A shrinks and takes H's name; H moves on, but its new version can't be downloaded: A waits for it.
        loader.files["A"].update(version="v2", path="h.md", text=small)
        loader.files["H"].update(version="v2", path="z.md", text="# H\n\nhotel2 " * 40)
        loader.download_failures["H"] = "transient"
        loader.files["N"] = {"path": "n.md", "version": "v1", "text": loader.files["PN"]["text"]}
        for gone in ("C", "PA", "PN"):
            del loader.files[gone]
        # Room for N only with A's shrink counted.
        _limit(monkeypatch, tokens["H"] + tokens["PA"] + tokens["PN"])

        result = harness.sync()

        assert result["files_deferred"] == 1 and result["files_removed"] == 3 and result["status"] == "partial"
        by_path = harness.store.by_source()
        assert "c.md" not in by_path and "n.md" not in by_path
        assert all("alpha " in harness.store.chunks[c]["text"] for c in by_path["a.md"])
        assert "N" in _skipped(harness)
        assert sum(record["tokens"] for record in harness.row()["remote_files"]["files"].values()) <= (
            tokens["H"] + tokens["PA"] + tokens["PN"]
        )

    def test_a_file_left_out_for_the_limit_gives_up_a_path_another_file_takes(self, harness, monkeypatch):
        """Nothing waits on a file that may never fit: it is listed as left out, like one that failed for good."""
        each = _file_tokens(harness)
        limit = each * 7
        _limit(monkeypatch, limit)
        old_path = os.path.join("Docs", "doc2.md")
        # Renamed and grown past the whole limit; a new file now has its old name.
        harness.loader.files["id2"].update(
            version="v2", path=os.path.join("Docs", "doc2-2025.md"), text="# Doc 2\n\nbody " * 2000,
        )
        harness.loader.files["new"] = {"path": old_path, "version": "v1", "text": "# Doc 2\n\nfresh words " * 20}

        result = harness.sync()

        assert result["status"] == "partial" and result["files_added"] == 1 and result["files_failed"] == 0
        assert result.get("files_deferred", 0) == 0
        by_path = harness.store.by_source()
        assert all("fresh words" in harness.store.chunks[c]["text"] for c in by_path[old_path])
        files = harness.row()["remote_files"]["files"]
        assert "new" in files and "id2" not in files
        assert _skipped(harness)["id2"]["tokens"] > limit
        assert "failed_files" not in harness.row()["remote_data"]
        # Left out until it changes or the limit is raised, not read on every sync.
        harness.reset()
        assert harness.sync()["status"] == "unchanged"
        assert harness.loader.single_downloads == []

    def test_a_new_file_clearly_too_big_by_its_listed_size_is_not_downloaded(self, harness, monkeypatch):
        each = _file_tokens(harness)
        limit = each * 10
        _limit(monkeypatch, limit)
        monkeypatch.setattr(worker.settings, "INGEST_PREFLIGHT_MARGIN", 1.5)
        at, over, small = self._grow(harness, 3)
        # A token per four bytes: one file is listed at exactly the margin, one just past it.
        harness.loader.files[at]["size"] = limit * 6
        harness.loader.files[over]["size"] = limit * 6 + 4
        harness.loader.files[small]["size"] = 4

        result = harness.sync()

        fetched = [fid for batch in harness.loader.single_downloads for fid in batch]
        # At the margin the file is read and counted (its listing overstated it); past it, it is left unread.
        assert over not in fetched and at in fetched and small in fetched
        assert result["status"] == "partial" and result["files_added"] == 2 and result["files_failed"] == 0
        record = _skipped(harness)[over]
        assert record["estimate"] == limit * 3 // 2 + 1 and "tokens" not in record

        # Room growing does not make it due: only a new version or a higher limit would.
        del harness.loader.files["id0"]
        harness.reset()
        harness.sync()
        assert over not in [fid for batch in harness.loader.single_downloads for fid in batch]
        assert over in _skipped(harness)

    def test_removals_apply_even_when_nothing_new_fits(self, harness, monkeypatch):
        each = _file_tokens(harness)
        # Lowered below what the index already holds.
        _limit(monkeypatch, each * 4 + each // 5)
        self._grow(harness, 1)
        del harness.loader.files["id0"]

        result = harness.sync()

        assert result["files_removed"] == 1 and result["files_added"] == 0 and result["status"] == "partial"
        assert os.path.join("Docs", "doc0.md") not in harness.store.by_source()
        assert set(_skipped(harness)) == {"new0"}

    def test_an_index_already_over_a_lowered_limit_is_kept_and_takes_nothing_in(self, harness, monkeypatch):
        each = _file_tokens(harness)
        before = _indexed_paths(harness)
        _limit(monkeypatch, each * 2)
        self._grow(harness, 1)

        result = harness.sync()

        assert result["status"] == "partial" and result["files_added"] == 0
        # No room at all: the new file was not even downloaded.
        assert harness.loader.single_downloads == [] and harness.parser.parsed == []
        assert _indexed_paths(harness) == before and int(harness.row()["tokens"]) == each * 5
        assert harness.row()["chunk_count"] == len(harness.store.get_chunks())

    def test_a_changed_file_that_no_longer_fits_keeps_its_old_version(self, harness, monkeypatch):
        each = _file_tokens(harness)
        _limit(monkeypatch, each * 5 + each // 2)
        old_path = os.path.join("Docs", "doc2.md")
        before = harness.store.by_source()[old_path]
        harness.loader.files["id2"].update(version="v2", text="# Doc 2\n\nmuch longer now " * 400)

        result = harness.sync()

        assert result["status"] == "partial" and result["files_changed"] == 0
        assert harness.store.by_source()[old_path] == before
        assert harness.row()["remote_files"]["files"]["id2"]["version"] == "v1"
        assert _skipped(harness)["id2"]["version"] == "v2"
        harness.reset()
        assert harness.sync()["status"] == "unchanged" and harness.loader.single_downloads == []

    def test_a_changed_file_is_counted_by_what_it_adds(self, harness, monkeypatch):
        each = _file_tokens(harness)
        # No room for a sixth file, but replacing one with a like-sized version adds nothing.
        _limit(monkeypatch, each * 5 + each // 4)
        harness.loader.files["id2"].update(version="v2", text="# Doc 9\n\nbody 9 " * 20)

        result = harness.sync()

        assert result["status"] == "complete" and result["files_changed"] == 1
        assert harness.row()["remote_files"]["files"]["id2"]["version"] == "v2"


@pytest.mark.unit
class TestListingSkipsOnTheSource:

    def test_what_the_filter_skipped_is_reported_and_not_kept_on_the_source(self, harness):
        harness.loader.skipped = {"excluded_dir": 2, "excluded_type": 40}

        result = harness.sync()

        # The result and its event say it; the source keeps no copy nothing reads.
        assert result["skipped"] == {"excluded_dir": 2, "excluded_type": 40}
        assert "listing_skipped" not in harness.row()["metadata"]


# ---------------------------------------------------------------------------
# Remote OCR is billed as it is sent, and totalled on the source
# ---------------------------------------------------------------------------


@pytest.fixture
def billed(harness, monkeypatch):
    """Scans cost $0.004 a page; returns a reader of the usage rows written."""
    from contextlib import contextmanager

    from sqlalchemy import text

    from docsgpt.core.model_registry import ModelRegistry
    from docsgpt.core.model_settings import AvailableModel, ModelCapabilities, ModelProvider

    model = AvailableModel(
        id="per-page", provider=ModelProvider.OCR, display_name="Per page", kind="ocr",
        capabilities=ModelCapabilities(cost_per_page=0.004),
    )
    monkeypatch.setitem(ModelRegistry.get_instance().ocr_models, "per-page", model)

    @contextmanager
    def _use_pg_conn():
        yield harness.pg

    monkeypatch.setattr(ocr_usage, "db_session", _use_pg_conn)

    def rows() -> List[Dict[str, Any]]:
        result = harness.pg.execute(text(
            "SELECT user_id, source, model_id, cost, billed_pages, run_kind FROM token_usage ORDER BY id"
        ))
        return [dict(row._mapping) for row in result]

    return rows


@pytest.mark.unit
class TestConnectorOcrBilling:

    def test_a_syncs_ocr_bills_the_owner_and_is_totalled_on_the_source(self, harness, billed):
        harness.parser.ocr_pages = {"doc1.md": 3, "doc3.md": 2}

        harness.sync()

        rows = billed()
        assert [(r["user_id"], r["source"], r["run_kind"], r["model_id"]) for r in rows] == [
            ("dave", "ocr", "knowledge", "per-page")
        ] * 2
        assert sorted(r["billed_pages"] for r in rows) == [2, 3]
        ocr = harness.row()["metadata"]["ocr"]
        assert (ocr["pages"], ocr["cost_usd"]) == (5, 0.02)
        assert (ocr["period_pages"], ocr["period_cost_usd"]) == (5, 0.02)

    def test_an_incremental_sync_bills_only_what_it_reads_and_adds_to_the_period(self, harness, billed):
        harness.parser.ocr_pages = {"doc1.md": 3, "doc3.md": 2}
        harness.sync()
        harness.loader.files["id1"].update(version="v2", text="# Doc 1\n\nrescanned " * 20)
        harness.reset()

        result = harness.sync()

        assert result["incremental"] is True and harness.parser.parsed == ["doc1.md"]
        assert [r["billed_pages"] for r in billed()][2:] == [3]
        ocr = harness.row()["metadata"]["ocr"]
        # The last run alone, and the period's running total.
        assert (ocr["pages"], ocr["cost_usd"]) == (3, 0.012)
        assert (ocr["period_pages"], ocr["period_cost_usd"]) == (8, 0.032)

    def test_a_sync_that_reads_nothing_keeps_the_totals(self, harness, billed):
        harness.parser.ocr_pages = {"doc1.md": 3}
        harness.sync()
        before = harness.row()["metadata"]["ocr"]

        assert harness.sync()["status"] == "unchanged"

        assert harness.row()["metadata"]["ocr"] == before
        assert len(billed()) == 1

    def test_a_source_without_scans_has_no_ocr_totals(self, harness, billed):
        harness.sync()
        assert billed() == []
        assert "ocr" not in harness.row()["metadata"]

    def test_whoever_asked_for_the_sync_pays(self, harness, billed, task_self):
        harness.parser.ocr_pages = {"doc1.md": 3}

        worker.ingest_connector(
            task_self, "drive", "dave", "google_drive", session_token="tok", folder_ids=["root"],
            operation_mode="sync", doc_id=harness.source_id, sync_frequency="daily", actor_id="erin",
        )

        assert [r["user_id"] for r in billed()] == ["erin"]

    def test_a_first_ingest_stores_its_totals_on_the_new_source(self, harness, billed, task_self, monkeypatch):
        import uuid

        harness.parser.ocr_pages = {"doc2.md": 4}
        new_id = str(uuid.uuid4())

        def _create(full_path, file_data):
            SourcesRepository(harness.pg).create(
                file_data["name"], source_id=file_data["id"], user_id=file_data["user"], type="connector:file",
            )
            return {"status": "ok"}

        monkeypatch.setattr(worker, "upload_index", _create)

        worker.ingest_connector(
            task_self, "drive", "dave", "google_drive", session_token="tok", folder_ids=["root"],
            operation_mode="upload", source_id=new_id,
        )

        assert [(r["user_id"], r["billed_pages"], r["run_kind"]) for r in billed()] == [("dave", 4, "knowledge")]
        assert SourcesRepository(harness.pg).get(new_id, "dave")["metadata"]["ocr"]["pages"] == 4


# ---------------------------------------------------------------------------
# Part 3: only what changed
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestConnectorIncrementalSync:

    def test_a_source_without_a_manifest_syncs_in_full_once_and_stores_one(self, harness):
        harness.sync()
        assert harness.loader.full_downloads == 1
        manifest = harness.row()["remote_files"]
        assert manifest["kind"] == "connector"
        assert set(manifest["files"]) == {f"id{i}" for i in range(5)}

        harness.reset()
        result = harness.sync()

        assert result["status"] == "unchanged"
        assert harness.loader.full_downloads == 0 and harness.loader.single_downloads == []
        assert harness.store.embedded == []
        assert harness.events[-1][1]["no_changes"] is True

    def test_what_the_listing_filter_skipped_is_reported_by_every_kind_of_sync(self, harness):
        skipped = {"excluded_dir": 2, "excluded_type": 40, "file_too_big": 3}
        harness.loader.skipped = skipped

        full = harness.sync()
        assert full["status"] == "complete" and full["skipped"] == skipped
        assert harness.events[-1][1]["skipped"] == skipped
        # Skipped files are neither indexed nor recorded as failed: no sync retries them.
        row = harness.row()
        assert set(row["remote_files"]["files"]) == {f"id{i}" for i in range(5)}
        assert "failed" not in row["remote_files"]
        assert "failed_files" not in row["remote_data"]

        unchanged = harness.sync()
        assert unchanged["status"] == "unchanged" and unchanged["skipped"] == skipped
        assert harness.events[-1][1]["skipped"] == skipped

        harness.loader.files["id2"].update(version="v2", text="# Doc 2\n\nrewritten " * 20)
        harness.reset()
        incremental_sync = harness.sync()
        assert incremental_sync["incremental"] is True and incremental_sync["skipped"] == skipped
        assert harness.events[-1][1]["skipped"] == skipped
        assert harness.loader.single_downloads == [["id2"]]

    def test_a_file_the_filter_starts_to_skip_leaves_the_index(self, harness):
        harness.sync()
        gone = os.path.join("Docs", "doc4.md")
        assert gone in harness.store.by_source()
        # It grew past the size cap: the listing no longer names it.
        del harness.loader.files["id4"]
        harness.loader.skipped = {"file_too_big": 1}
        harness.reset()

        result = harness.sync()

        assert result["files_removed"] == 1 and result["files_failed"] == 0
        assert gone not in harness.store.by_source()
        assert harness.loader.single_downloads == []

    def test_one_changed_file_downloads_and_replaces_only_its_chunks(self, harness):
        harness.sync()
        before = harness.store.by_source()
        changed = os.path.join("Docs", "doc2.md")
        harness.loader.files["id2"].update(version="v2", text="# Doc 2\n\nrewritten " * 20)
        harness.reset()

        result = harness.sync()

        assert result["incremental"] is True and result["files_changed"] == 1
        assert harness.loader.full_downloads == 0
        assert harness.loader.single_downloads == [["id2"]]
        assert harness.parser.parsed == ["doc2.md"]
        after = harness.store.by_source()
        for path, ids in before.items():
            if path != changed:
                assert after[path] == ids
        assert not set(after[changed]) & set(before[changed])
        assert all("rewritten" in harness.store.chunks[cid]["text"] for cid in after[changed])
        assert harness.row()["remote_files"]["files"]["id2"]["version"] == "v2"

    def test_added_removed_and_renamed_files(self, harness):
        harness.sync()
        before = harness.store.by_source()
        loader = harness.loader
        loader.files["new"] = {"path": os.path.join("Docs", "new.md"), "version": "v1", "text": "# New\n\nfresh " * 20}
        del loader.files["id0"]
        loader.files["id1"]["path"] = os.path.join("Docs", "Renamed", "one.md")
        harness.reset()

        result = harness.sync()

        assert (result["files_added"], result["files_removed"], result["files_moved"]) == (1, 1, 1)
        assert loader.single_downloads == [["new"]]
        after = harness.store.by_source()
        assert os.path.join("Docs", "doc0.md") not in after
        assert os.path.join("Docs", "new.md") in after
        renamed = os.path.join("Docs", "Renamed", "one.md")
        # The renamed file keeps its chunks: same ids, new path and title, nothing embedded for it.
        assert after[renamed] == before[os.path.join("Docs", "doc1.md")]
        meta = harness.store.chunks[after[renamed][0]]["metadata"]
        assert meta["source"] == renamed and meta["title"] == "one.md" and meta["url"] == "https://drive/id1"
        assert all("fresh" in text for text in harness.store.embedded)
        structure = incremental.structure_files(harness.row()["directory_structure"])
        assert renamed in structure and os.path.join("Docs", "doc0.md") not in structure

    def test_a_new_link_alone_updates_the_chunks_without_a_download(self, harness):
        """Finding 5: same id, path and version, a new link: the chunks' link follows, nothing is embedded."""
        harness.sync()
        path = os.path.join("Docs", "doc1.md")
        before = harness.store.by_source()
        for cid in before[path]:
            harness.store.chunks[cid]["metadata"]["title"] = "A title the parser found"
        harness.loader.files["id1"]["url"] = "https://drive/id1/new"
        harness.reset()

        result = harness.sync()

        assert harness.loader.single_downloads == [] and harness.loader.full_downloads == 0
        assert harness.store.embedded == [] and harness.store.by_source() == before
        for cid in before[path]:
            meta = harness.store.chunks[cid]["metadata"]
            assert meta["url"] == "https://drive/id1/new"
            assert (meta["source"], meta["title"]) == (path, "A title the parser found")
        assert harness.row()["remote_files"]["files"]["id1"]["url"] == "https://drive/id1/new"
        assert (result["files_changed"], result["files_moved"]) == (0, 1)
        # Recorded: the next sync has nothing to change.
        assert harness.sync()["status"] == "unchanged"

    def test_a_settings_change_syncs_in_full_once_then_incrementally_again(self, harness):
        harness.sync()
        _set_config(harness, {"chunking": {"strategy": "classic_chunk", "max_tokens": 600, "min_tokens": 50}})
        harness.reset()

        harness.sync(config={"chunking": {"strategy": "classic_chunk", "max_tokens": 600, "min_tokens": 50}})
        assert harness.loader.full_downloads == 1

        harness.reset()
        harness.loader.files["id3"]["version"] = "v2"
        harness.sync(config={"chunking": {"strategy": "classic_chunk", "max_tokens": 600, "min_tokens": 50}})
        assert harness.loader.full_downloads == 0
        assert harness.loader.single_downloads == [["id3"]]

    def test_a_retrieval_edit_keeps_the_manifest_and_the_sync_incremental(self, harness):
        harness.sync()
        # Retrieval fields take effect live (PATCH /api/sources/<id>/config).
        config = {"retrieval": {"chunks": 12, "exposure": "agentic_tool", "retriever": "hybrid"}}
        _set_config(harness, config)
        harness.reset()

        result = harness.sync(config=config)

        assert result["status"] == "unchanged"
        assert harness.loader.full_downloads == 0 and harness.store.embedded == []

    def test_a_manifest_under_the_legacy_key_is_used_and_stored_again_under_the_current_one(self, harness):
        config = {"retrieval": {"chunks": 3}}
        _set_config(harness, config)
        harness.sync(config=config)
        current, legacy = incremental.settings_keys(
            config, worker._CONNECTOR_INGEST_VERSION, worker.settings.EMBEDDINGS_NAME,
        )
        repo = SourcesRepository(harness.pg)
        stored = repo.get_remote_files(harness.source_id)
        repo.update(harness.source_id, "dave", {"remote_files": {**stored, "settings": legacy}})
        harness.reset()

        result = harness.sync(config=config)

        assert result["status"] == "unchanged"
        assert harness.loader.full_downloads == 0 and harness.store.embedded == []
        assert harness.row()["remote_files"]["settings"] == current
        assert harness.row()["remote_files"]["files"] == stored["files"]

    def test_a_legacy_fingerprint_records_a_manifest_without_rebuilding(self, harness):
        config = {"retrieval": {"chunks": 3}}
        _set_config(harness, config)
        harness.sync(config=config)
        repo = SourcesRepository(harness.pg)
        remote = dict(harness.row()["remote_data"])
        remote["sync_fingerprint"] = worker._connector_sync_fingerprint(
            harness.loader.sync_fingerprint({}), config, legacy=True,
        )
        repo.update(harness.source_id, "dave", {"remote_files": None, "remote_data": remote})
        harness.reset()

        result = harness.sync(config=config)

        assert result["status"] == "unchanged"
        assert harness.loader.full_downloads == 0
        row = harness.row()
        assert row["remote_files"]["settings"] == incremental.settings_key(
            config, worker._CONNECTOR_INGEST_VERSION, worker.settings.EMBEDDINGS_NAME,
        )
        assert row["remote_data"]["sync_fingerprint"] == worker._connector_sync_fingerprint(
            harness.loader.sync_fingerprint({}), config,
        )

    def test_a_fingerprint_that_cannot_be_read_without_a_manifest_syncs_in_full(self, harness, monkeypatch):
        harness.sync()
        SourcesRepository(harness.pg).update(harness.source_id, "dave", {"remote_files": None})
        real = harness.loader.sync_fingerprint
        calls = []

        def _fails_once(selection):
            calls.append(selection)
            if len(calls) == 1:
                raise RuntimeError("drive down")
            return real(selection)

        monkeypatch.setattr(harness.loader, "sync_fingerprint", _fails_once)
        harness.reset()

        harness.sync()

        assert harness.loader.full_downloads == 1

    def test_a_loader_that_cannot_list_keeps_the_full_sync(self, harness, monkeypatch):
        plain = MagicMock(name="connector")
        plain.connection_id = None
        plain.download_to_directory.side_effect = harness.loader.download_to_directory
        plain.sync_fingerprint.return_value = None
        monkeypatch.setattr(
            worker.ConnectorCreator, "create_connector",
            staticmethod(lambda source_type, session_token=None, connection_id=None: plain),
        )
        harness.sync()
        harness.sync()
        assert plain.download_to_directory.call_count == 2
        assert harness.row()["remote_files"] is None

    def test_an_old_fingerprinted_source_records_a_manifest_without_rebuilding(self, harness):
        harness.sync()
        repo = SourcesRepository(harness.pg)
        repo.update(harness.source_id, "dave", {"remote_files": None})
        harness.reset()

        result = harness.sync()

        assert result["status"] == "unchanged"
        assert harness.loader.full_downloads == 0 and harness.store.embedded == []
        assert set(harness.row()["remote_files"]["files"]) == {f"id{i}" for i in range(5)}

    def test_a_sync_that_dies_part_way_is_redone_by_the_next(self, harness):
        harness.sync()
        harness.loader.files["id4"].update(version="v2", text="# Doc 4\n\nnew words " * 20)
        harness.store.fail_adds = True
        with pytest.raises(RuntimeError):
            harness.sync()
        # The changed file is pending: no version, so the next sync redoes it.
        assert harness.row()["remote_files"]["files"]["id4"]["version"] is None

        harness.store.fail_adds = False
        harness.reset()
        harness.sync()

        assert harness.loader.single_downloads == [["id4"]]
        path = os.path.join("Docs", "doc4.md")
        assert all("new words" in harness.store.chunks[cid]["text"] for cid in harness.store.by_source()[path])
        assert harness.row()["remote_files"]["files"]["id4"]["version"] == "v2"


# ---------------------------------------------------------------------------
# Part 1: failed files keep the fingerprint and are retried alone
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestConnectorFailedFiles:

    def test_an_unparsed_file_keeps_the_fingerprint_and_is_recorded(self, harness):
        harness.parser.broken["doc3.md"] = "transient"

        result = harness.sync()

        row = harness.row()
        assert row["remote_data"]["sync_fingerprint"]
        [failed] = row["remote_data"]["failed_files"]
        assert (failed["id"], failed["kind"], failed["attempts"]) == ("id3", "transient", 1)
        assert failed["path"] == os.path.join("Docs", "doc3.md")
        assert "id3" not in row["remote_files"]["files"]
        assert result["files_failed"] == 1
        assert harness.events[-1][1]["files_failed"] == 1

    def test_the_next_sync_retries_only_the_failed_file(self, harness):
        harness.parser.broken["doc3.md"] = "transient"
        harness.sync()
        before = harness.store.by_source()
        harness.parser.broken.clear()
        harness.reset()

        harness.sync()

        assert harness.loader.full_downloads == 0
        assert harness.loader.single_downloads == [["id3"]]
        after = harness.store.by_source()
        assert os.path.join("Docs", "doc3.md") in after
        for path, ids in before.items():
            assert after[path] == ids
        assert "failed_files" not in harness.row()["remote_data"]

        harness.reset()
        harness.sync()
        assert harness.store.by_source() == after
        assert harness.loader.single_downloads == []

    def test_a_download_failure_is_retried_alone(self, harness):
        harness.loader.download_failures["id1"] = "transient"
        harness.sync()
        assert [f["id"] for f in harness.row()["remote_data"]["failed_files"]] == ["id1"]
        harness.loader.download_failures.clear()
        harness.reset()

        harness.sync()

        assert harness.loader.single_downloads == [["id1"]]
        assert "failed_files" not in harness.row()["remote_data"]

    def test_a_transient_failure_stops_after_three_attempts(self, harness):
        harness.parser.broken["doc2.md"] = "transient"
        harness.sync()
        for _ in range(4):
            harness.reset()
            harness.sync()
        [failed] = harness.row()["remote_data"]["failed_files"]
        assert failed["attempts"] == incremental.MAX_TRANSIENT_ATTEMPTS
        assert harness.loader.single_downloads == []

        # A new version is tried again, from its first attempt.
        harness.loader.files["id2"]["version"] = "v2"
        harness.reset()
        harness.sync()
        assert harness.loader.single_downloads == [["id2"]]
        [failed] = harness.row()["remote_data"]["failed_files"]
        assert failed["attempts"] == 1 and failed["version"] == "v2"

    def test_a_permanent_failure_waits_for_the_file_to_change(self, harness):
        harness.parser.broken["doc2.md"] = "permanent"
        harness.sync()
        harness.reset()
        harness.sync()
        assert harness.loader.single_downloads == []

        harness.parser.broken.clear()
        harness.loader.files["id2"]["version"] = "v2"
        harness.reset()
        harness.sync()
        assert harness.loader.single_downloads == [["id2"]]
        assert "failed_files" not in harness.row()["remote_data"]

    def test_a_changed_file_that_fails_keeps_its_old_chunks(self, harness):
        harness.sync()
        path = os.path.join("Docs", "doc1.md")
        old = harness.store.by_source()[path]
        harness.loader.files["id1"].update(version="v2", text="broken now")
        harness.parser.broken["doc1.md"] = "transient"

        harness.sync()

        assert harness.store.by_source()[path] == old
        assert harness.row()["remote_files"]["files"]["id1"]["version"] == "v1"
        assert [f["id"] for f in harness.row()["remote_data"]["failed_files"]] == ["id1"]


# ---------------------------------------------------------------------------
# What the review found
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestIncrementalSafety:

    def test_a_failed_chunk_listing_changes_nothing_and_the_next_sync_redoes_it(self, harness):
        harness.sync()
        path = os.path.join("Docs", "doc2.md")
        old = harness.store.by_source()[path]
        harness.loader.files["id2"].update(version="v2", text="# Doc 2\n\nrewritten " * 20)
        harness.store.listing_broken = True

        with pytest.raises(RuntimeError):
            harness.sync()
        harness.store.listing_broken = False
        assert harness.store.by_source()[path] == old
        assert harness.row()["remote_files"]["files"]["id2"]["version"] is None

        harness.sync()
        texts = [harness.store.chunks[c]["text"] for c in harness.store.by_source()[path]]
        assert texts and all("rewritten" in t for t in texts)

    def test_files_trading_paths_never_lose_an_unchanged_files_chunks(self, harness):
        loader = harness.loader
        loader.files.clear()
        loader.files["A"] = {"path": "a.md", "version": "v1", "text": "# A\n\nalpha " * 20}
        loader.files["B"] = {"path": "b.md", "version": "v1", "text": "# B\n\nbravo " * 20}
        harness.sync()
        # A is edited and the two swap names; A's download fails.
        loader.files["A"].update(version="v2", path="b.md", text="# A\n\nalpha2 " * 20)
        loader.files["B"].update(path="a.md")
        loader.download_failures["A"] = "transient"

        result = harness.sync()
        by_path = harness.store.by_source()
        # B waits for A's path: both keep their old chunks until A can be read.
        assert all("alpha" in harness.store.chunks[c]["text"] for c in by_path["a.md"])
        assert all("bravo" in harness.store.chunks[c]["text"] for c in by_path["b.md"])
        assert result["files_deferred"] == 1
        assert harness.row()["remote_files"]["files"]["A"]["path"] == "a.md"

        loader.download_failures.clear()
        harness.sync()
        by_path = harness.store.by_source()
        assert all("bravo" in harness.store.chunks[c]["text"] for c in by_path["a.md"])
        assert all("alpha2" in harness.store.chunks[c]["text"] for c in by_path["b.md"])

    def test_another_embedding_model_rebuilds_the_index(self, harness, monkeypatch):
        harness.sync()
        SourcesRepository(harness.pg).update(harness.source_id, "dave", {"model": "old-model"})
        monkeypatch.setattr(worker.settings, "EMBEDDINGS_NAME", "new-model")
        harness.reset()

        harness.sync()

        assert harness.loader.full_downloads == 1

    def test_no_recorded_model_reads_as_the_legacy_model(self, monkeypatch):
        """A row without a model pre-dates the column, so the legacy model (mpnet) built it."""
        monkeypatch.setattr(worker.settings, "EMBEDDINGS_NAME", "ibm-granite/granite-embedding-311m-multilingual-r2")
        assert not worker._can_edit_index_in_place({"model": None})

        monkeypatch.setattr(worker.settings, "EMBEDDINGS_NAME", "huggingface_sentence-transformers/all-mpnet-base-v2")
        assert worker._can_edit_index_in_place({"model": None})

    def test_an_alias_of_the_configured_model_edits_in_place(self, monkeypatch):
        monkeypatch.setattr(worker.settings, "EMBEDDINGS_NAME", "huggingface_sentence-transformers/all-mpnet-base-v2")
        assert worker._can_edit_index_in_place({"model": "all-mpnet-base-v2"})
        assert not worker._can_edit_index_in_place({"model": "granite-311m"})

    def test_a_connector_source_without_a_model_rebuilds_on_another_install_model(self, harness, monkeypatch):
        harness.sync()
        SourcesRepository(harness.pg).update(harness.source_id, "dave", {"model": None})
        monkeypatch.setattr(worker.settings, "EMBEDDINGS_NAME", "new-model")
        harness.reset()

        harness.sync()

        assert harness.loader.full_downloads == 1

    def test_a_permanent_failure_is_tried_again_once_the_parse_settings_change(self, harness, monkeypatch):
        harness.parser.broken["doc3.md"] = "permanent"
        harness.sync()
        harness.parser.broken.clear()
        harness.reset()
        harness.sync()
        assert harness.loader.single_downloads == []

        monkeypatch.setattr(worker, "_parse_settings_key", lambda config=None: "ocr-now-configured")
        harness.sync()
        assert harness.loader.single_downloads == [["id3"]]
        assert os.path.join("Docs", "doc3.md") in harness.store.by_source()

    def test_a_sync_someone_asked_for_retries_every_failed_file(self, harness):
        harness.parser.broken["doc3.md"] = "permanent"
        harness.sync()
        harness.parser.broken.clear()
        harness.reset()

        harness.sync(retry_failed=True)

        assert harness.loader.single_downloads == [["id3"]]
        assert "failed_files" not in harness.row()["remote_data"]

    def test_a_file_never_waits_on_one_that_failed_for_good(self, harness):
        loader = harness.loader
        loader.files.clear()
        loader.files["A"] = {"path": "a.md", "version": "v1", "text": "# A\n\nalpha " * 20}
        harness.sync()
        # A is renamed and its new version can't be parsed; a new file takes its old name.
        loader.files["A"].update(version="v2", path="x.md", text="# A\n\nbroken " * 20)
        loader.files["E"] = {"path": "a.md", "version": "v1", "text": "# E\n\nepsilon " * 20}
        harness.parser.broken["x.md"] = "permanent"

        harness.sync()
        harness.reset()
        harness.sync()

        by_path = harness.store.by_source()
        assert all("epsilon" in harness.store.chunks[c]["text"] for c in by_path["a.md"])
        assert harness.row()["remote_files"]["files"]["E"]["path"] == "a.md"
        # Settled: the next sync downloads nothing.
        assert harness.loader.single_downloads == []

    def test_after_a_sync_dies_a_path_both_records_claim_stays_with_the_failing_one(self, harness, monkeypatch):
        loader = harness.loader
        loader.files.clear()
        loader.files["A"] = {"path": "a.md", "version": "v1", "text": "# A\n\nalpha " * 20}
        harness.sync()
        loader.files["A"].update(version="v2", path="b.md", text="# A\n\nalpha two " * 20)
        loader.files["B"] = {"path": "a.md", "version": "v1", "text": "# B\n\nbravo " * 20}
        real = incremental.chunk_ids_by_path
        state = {"die": True}

        def listing(*args, **kwargs):
            if state["die"]:
                state["die"] = False
                raise RuntimeError("worker killed after the pending save")
            return real(*args, **kwargs)

        monkeypatch.setattr(incremental, "chunk_ids_by_path", listing)
        with pytest.raises(RuntimeError):
            harness.sync()
        files = harness.row()["remote_files"]["files"]
        assert files["A"]["version"] is None and files["B"]["version"] is None

        loader.download_failures["A"] = "transient"
        harness.sync()

        by_path = harness.store.by_source()
        assert all("alpha" in harness.store.chunks[c]["text"] for c in by_path["a.md"])

    def test_a_file_waits_when_an_old_path_it_would_clear_is_held(self, harness):
        harness.sync()
        repo = SourcesRepository(harness.pg)
        manifest = repo.get_remote_files(harness.source_id)
        held = os.path.join("Docs", "doc2.md")
        # id1 died part way, its record naming doc2.md too; id2 holds doc2.md and fails now.
        manifest["files"]["id1"] = {**manifest["files"]["id1"], "version": None,
                                    "pending_paths": [os.path.join("Docs", "doc1.md"), held]}
        repo.update(harness.source_id, "dave", {"remote_files": manifest})
        harness.loader.files["id2"]["version"] = "v2"
        harness.loader.download_failures["id2"] = "transient"
        before = harness.store.by_source()[held]

        harness.sync()

        assert harness.store.by_source()[held] == before

    def test_a_waiting_file_is_shown_with_the_failed_files(self, harness):
        loader = harness.loader
        loader.files.clear()
        loader.files["A"] = {"path": "a.md", "version": "v1", "text": "# A\n\nalpha " * 20}
        loader.files["B"] = {"path": "b.md", "version": "v1", "text": "# B\n\nbravo " * 20}
        harness.sync()
        loader.files["A"].update(version="v2", path="b.md")
        loader.files["B"].update(path="a.md")
        loader.download_failures["A"] = "transient"
        harness.sync()
        failed = {f["id"]: f for f in harness.row()["remote_data"]["failed_files"]}
        assert set(failed) == {"A", "B"} and failed["B"]["kind"] == "transient"

    def test_a_pending_files_other_path_is_not_handed_to_another_file(self, harness):
        harness.sync()
        repo = SourcesRepository(harness.pg)
        manifest = repo.get_remote_files(harness.source_id)
        q = os.path.join("Docs", "q.md")
        # id0 died part way through a move to q; id1 is moving there now, and id0 fails.
        manifest["files"]["id0"] = {**manifest["files"]["id0"], "version": None,
                                    "pending_paths": [os.path.join("Docs", "doc0.md"), q]}
        repo.update(harness.source_id, "dave", {"remote_files": manifest})
        harness.loader.files["id1"]["path"] = q
        harness.loader.download_failures["id0"] = "transient"
        harness.sync()
        harness.loader.download_failures.clear()
        harness.sync()
        texts = [harness.store.chunks[c]["text"] for c in harness.store.by_source()[q]]
        assert texts and all("body 1" in t for t in texts)

    def test_deletes_go_to_the_store_in_one_call(self, harness):
        harness.sync()
        for fid in ("id0", "id1", "id2"):
            harness.loader.files[fid]["version"] = "v2"
        harness.store.delete_calls = 0

        harness.sync()

        assert harness.store.delete_calls == 1


@pytest.mark.unit
class TestCodeRabbitFixes:

    def test_chunks_written_before_the_final_save_failed_go_once_the_file_does(self, harness, monkeypatch):
        harness.sync()
        harness.loader.files["tmp"] = {"path": "Docs/tmp.md", "version": "v1", "text": "# Tmp\n\ntemporary " * 20}
        real = worker._save_source_sync_state
        calls = []

        def save(source_id, **kwargs):
            calls.append(kwargs)
            if len(calls) == 2:  # the final save, after the chunks are in
                raise RuntimeError("database gone")
            return real(source_id, **kwargs)

        monkeypatch.setattr(worker, "_save_source_sync_state", save)
        with pytest.raises(RuntimeError):
            harness.sync()
        monkeypatch.setattr(worker, "_save_source_sync_state", real)
        assert "Docs/tmp.md" in harness.store.by_source()
        del harness.loader.files["tmp"]

        harness.sync()

        assert "Docs/tmp.md" not in harness.store.by_source()

    def test_a_file_added_by_a_sync_that_died_is_removed_once_gone(self, harness):
        harness.sync()
        harness.loader.files["tmp"] = {"path": "Docs/tmp.md", "version": "v1", "text": "# Tmp\n\ntemporary " * 20}
        harness.store.fail_adds = "after_write"
        with pytest.raises(RuntimeError):
            harness.sync()
        harness.store.fail_adds = False
        assert "Docs/tmp.md" in harness.store.by_source()
        del harness.loader.files["tmp"]

        harness.sync()

        assert "Docs/tmp.md" not in harness.store.by_source()
        assert "tmp" not in harness.row()["remote_files"]["files"]

    def test_a_move_cut_short_leaves_nothing_behind_when_the_file_goes(self, harness):
        harness.sync()
        harness.loader.files["id1"]["path"] = "Docs/Moved/one.md"
        harness.loader.files["new"] = {"path": "Docs/new.md", "version": "v1", "text": "# N\n\nnew " * 20}
        harness.store.fail_adds = True  # dies after the move's rewrite, adding the new file
        with pytest.raises(RuntimeError):
            harness.sync()
        harness.store.fail_adds = False
        del harness.loader.files["id1"]

        harness.sync()

        paths = harness.store.by_source()
        assert "Docs/Moved/one.md" not in paths and os.path.join("Docs", "doc1.md") not in paths

    def test_an_incomplete_listing_is_not_reported_as_unchanged(self, harness):
        harness.sync()
        harness.loader.hidden = {"id4"}

        result = harness.sync()

        assert result["status"] == "partial"
        payload = harness.events[-1][1]
        assert "no_changes" not in payload and payload["partial"] is True and payload["folders_failed"] == 1
        # Nothing it couldn't see was removed.
        assert os.path.join("Docs", "doc4.md") in harness.store.by_source()

    def test_a_listing_that_read_nothing_fails_the_sync(self, harness):
        harness.sync()
        harness.loader.hidden = set(harness.loader.files)
        with pytest.raises(worker.ConnectorDownloadError):
            harness.sync()
        assert len(harness.store.by_source()) == 5

    def test_failed_files_past_the_display_cap_keep_their_state(self, harness, monkeypatch):
        monkeypatch.setattr(incremental, "MAX_FAILED_FILES", 1)
        harness.parser.broken.update({"doc1.md": "permanent", "doc2.md": "permanent"})
        harness.sync()
        row = harness.row()
        assert len(row["remote_data"]["failed_files"]) == 1 and row["remote_data"]["files_failed"] == 2
        harness.parser.broken.clear()
        harness.reset()

        harness.sync()

        assert harness.loader.single_downloads == []

    def test_a_full_rebuild_drops_the_fingerprint_until_it_is_stored(self, harness, monkeypatch):
        harness.sync()
        seen = {}

        def _embed(docs, folder, source_id, task, **kwargs):
            seen["remote_data"] = SourcesRepository(harness.pg).get(harness.source_id, "dave")["remote_data"]
            raise RuntimeError("embedding down")

        monkeypatch.setattr(worker, "embed_and_store_documents", _embed)
        _set_config(harness, {"chunking": {"strategy": "classic_chunk", "max_tokens": 600, "min_tokens": 50}})
        with pytest.raises(RuntimeError):
            harness.sync(config={"chunking": {"strategy": "classic_chunk", "max_tokens": 600, "min_tokens": 50}})
        assert "sync_fingerprint" not in seen["remote_data"]

    def test_a_partly_ocrd_file_is_indexed_and_read_again(self, harness):
        harness.parser.partial.add("doc3.md")
        harness.sync()
        path = os.path.join("Docs", "doc3.md")
        assert path in harness.store.by_source()
        [failed] = harness.row()["remote_data"]["failed_files"]
        assert (failed["id"], failed["kind"]) == ("id3", "transient")
        harness.parser.partial.clear()
        harness.reset()

        harness.sync()

        assert harness.loader.single_downloads == [["id3"]]
        assert "failed_files" not in harness.row()["remote_data"]
        assert len(harness.store.by_source()[path]) >= 1

    def test_a_full_ingest_keeps_files_an_incomplete_listing_missed(self, harness):
        harness.loader.hidden = {"id3"}

        result = harness.sync()

        assert os.path.join("Docs", "doc3.md") in harness.store.by_source()
        assert result["partial"] is True and harness.events[-1][1]["partial"] is True
        # No manifest and no fingerprint from an incomplete listing: the next sync is a full one.
        assert harness.row()["remote_files"] is None
        assert "sync_fingerprint" not in harness.row()["remote_data"]
        harness.loader.hidden = set()
        harness.reset()
        harness.sync()
        assert harness.loader.full_downloads == 1
        assert "id3" in harness.row()["remote_files"]["files"]

    def test_a_full_ingest_indexes_only_what_the_listing_names(self, harness, monkeypatch):
        original = harness.loader.download_to_directory

        def download(local_dir, source_config=None):
            result = original(local_dir, source_config)
            Path(local_dir, "stray.md").write_text("# Stray\n\n" + "a second copy " * 20)
            return result

        monkeypatch.setattr(harness.loader, "download_to_directory", download)
        harness.sync()
        assert "stray.md" not in harness.store.by_source()


@pytest.mark.unit
class TestSecondReview:

    def test_a_file_the_reader_passes_over_is_recorded_not_indexed(self, harness):
        harness.loader.files["hid"] = {"path": "Docs/.hidden.md", "version": "v1", "text": "# H\n\nhidden " * 20}
        harness.sync()
        row = harness.row()
        assert "hid" not in row["remote_files"]["files"]
        assert [f["id"] for f in row["remote_data"]["failed_files"]] == ["hid"]

        harness.loader.files["hid2"] = {"path": "Docs/.other.md", "version": "v1", "text": "# O\n\nother " * 20}
        harness.sync()
        assert "hid2" not in harness.row()["remote_files"]["files"]

    def test_a_path_an_unseen_indexed_file_holds_is_left_alone(self, harness):
        harness.sync()
        # id4 can't be seen, and a new file wants its path.
        harness.loader.hidden = {"id4"}
        harness.loader.files["new"] = {"path": os.path.join("Docs", "doc4.md"), "version": "v1",
                                       "text": "# New\n\nnewcomer " * 20}
        before = harness.store.by_source()[os.path.join("Docs", "doc4.md")]

        harness.sync()

        assert harness.store.by_source()[os.path.join("Docs", "doc4.md")] == before
        assert "new" not in harness.row()["remote_files"]["files"]

    def test_the_fingerprint_is_written_with_the_manifest(self, harness, monkeypatch):
        uploads = []
        real = worker.upload_index
        monkeypatch.setattr(worker, "upload_index", lambda path, data: (uploads.append(data), real(path, data))[1])
        harness.sync()
        assert uploads[0]["sync_fingerprint"] == ""
        assert "sync_fingerprint" not in json.loads(uploads[0]["remote_data"])
        row = harness.row()
        assert row["remote_data"]["sync_fingerprint"] and row["remote_files"]["files"]

    def test_a_store_that_adds_fewer_chunks_than_asked_fails_the_sync(self, harness, monkeypatch):
        harness.sync()
        harness.loader.files["id1"]["version"] = "v2"
        monkeypatch.setattr(harness.store, "add_chunks", lambda texts, metadatas=None: [])
        with pytest.raises(RuntimeError, match="added 0 of"):
            harness.sync()
        assert harness.row()["remote_files"]["files"]["id1"]["version"] is None


# ---------------------------------------------------------------------------
# Remote sources (GitHub, crawlers, S3...)
# ---------------------------------------------------------------------------


class FakeRemoteLoader:
    def __init__(self, pages: Dict[str, str]):
        self.pages = pages
        self.report = {}
        # Extra metadata per path, on top of what every page carries.
        self.extra: Dict[str, Dict[str, Any]] = {}

    def load_data(self, inputs):
        return [
            Document(text=text, extra_info={
                "file_path": path, "title": path, "source": f"https://x/{path}", **self.extra.get(path, {}),
            })
            for path, text in self.pages.items()
        ]


@pytest.fixture
def remote(pg_conn, patch_worker_db, task_self, published, monkeypatch, tmp_path):
    store = MemoryStore()
    monkeypatch.setattr(incremental, "_sleep", lambda seconds: None)
    loader = FakeRemoteLoader({f"guide/p{i}.md": f"page {i} text " * 30 for i in range(4)})
    monkeypatch.setattr(worker.RemoteCreator, "create_loader", staticmethod(lambda kind: loader))
    monkeypatch.setattr(
        "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **kw: store,
    )
    full_embeds: List[int] = []

    def _embed(docs, folder, source_id, task, **kwargs):
        full_embeds.append(len(docs))
        store.delete_index()
        store.add_texts([d.page_content for d in docs], [dict(d.metadata) for d in docs])

    monkeypatch.setattr(worker, "embed_and_store_documents", _embed)
    monkeypatch.setattr(worker, "assert_index_complete", lambda source_id: None)
    monkeypatch.setattr(worker, "upload_index", lambda full_path, file_data: {"status": "ok"})
    src = SourcesRepository(pg_conn).create(
        "crawl", user_id="dave", type="crawler", sync_frequency="daily",
        remote_data="https://x",
    )
    source_id = str(src["id"])

    def sync(config=None):
        return worker.remote_worker(
            task_self, "https://x", "crawl", "dave", "crawler", directory=str(tmp_path),
            operation_mode="sync", doc_id=source_id, config=config,
        )

    def row():
        repo = SourcesRepository(pg_conn)
        return {**repo.get(source_id, "dave"), "remote_files": repo.get_remote_files(source_id)}

    return MagicMock(
        store=store, loader=loader, sync=sync, full_embeds=full_embeds, events=published, row=row, pg=pg_conn,
    )


@pytest.mark.unit
class TestRemoteIncrementalSync:

    def test_first_sync_rebuilds_and_records_a_manifest(self, remote):
        remote.sync()
        assert remote.full_embeds == [4]
        manifest = remote.row()["remote_files"]
        assert manifest["kind"] == "content" and len(manifest["files"]) == 4

    def test_unchanged_pages_are_not_embedded_again(self, remote):
        remote.sync()
        before = remote.store.by_source()
        remote.store.embedded.clear()

        result = remote.sync()

        assert remote.full_embeds == [4]
        assert remote.store.embedded == []
        assert remote.store.by_source() == before
        assert result["files_changed"] == 0
        assert remote.events[-1][1]["no_changes"] is True

    def test_an_incremental_sync_keeps_the_ocr_state_of_the_source_current(self, remote, monkeypatch):
        """A loader that parses files reads them all on every sync: what it counted is what waits for OCR."""
        monkeypatch.setattr(sync_health, "send_notice", lambda notice: None)
        remote.sync()
        load = remote.loader.load_data

        def _refused(inputs):
            ocr_usage.note_refused_file("budget")
            ocr_usage.note_refused_file("budget")
            return load(inputs)

        remote.loader.load_data = _refused
        result = remote.sync()

        assert result["incremental"] is True
        waiting = remote.row()["metadata"]["ocr_skipped"]
        assert (waiting["reason"], waiting["files"]) == ("budget", 2)
        # OCR ran for the next sync: nothing waits any more.
        remote.loader.load_data = load
        assert remote.sync()["incremental"] is True
        assert "ocr_skipped" not in remote.row()["metadata"]

    def test_a_scan_whose_ocr_is_refused_keeps_its_chunks_and_record(self, remote, monkeypatch):
        """Left out of this load for OCR, not gone from the bucket: removing it would lose its text until OCR runs."""
        monkeypatch.setattr(sync_health, "send_notice", lambda notice: None)
        remote.sync()
        # An incremental sync, which stores the tree (the harness's full one does not).
        remote.sync()
        before = remote.store.by_source()
        record = remote.row()["remote_files"]["files"]["guide/p2.md"]
        scan = remote.loader.pages.pop("guide/p2.md")
        remote.loader.ocr_refused = {"guide/p2.md": "budget"}
        del remote.loader.pages["guide/p3.md"]

        result = remote.sync()

        assert result["incremental"] is True and result["files_removed"] == 1
        after = remote.store.by_source()
        assert after["guide/p2.md"] == before["guide/p2.md"] and "guide/p3.md" not in after
        files = remote.row()["remote_files"]["files"]
        assert files["guide/p2.md"] == record and "guide/p3.md" not in files
        assert "p2.md" in remote.row()["directory_structure"]["guide"]
        # Its chunks are still indexed, so the source's total still counts them.
        assert int(remote.row()["tokens"]) == sum(entry["tokens"] for entry in files.values())
        # And its chunk totals are what the index holds now.
        chunks = remote.store.get_chunks()
        assert remote.row()["chunk_count"] == len(chunks)
        assert remote.row()["byte_size"] == sum(len(c["text"].encode()) for c in chunks)
        # OCR runs on the next sync: the scan is read again, and unchanged.
        remote.loader.pages["guide/p2.md"] = scan
        remote.loader.ocr_refused = {}
        assert remote.sync()["files_changed"] == 0

    def test_a_page_whose_fetch_failed_keeps_its_chunks_and_is_reported(self, remote):
        """D1: a failed fetch is not a removal; only a later sync that finds the page gone removes it."""
        remote.sync()
        # An incremental sync, which stores the tree (the harness's full one does not).
        remote.sync()
        before = remote.store.by_source()
        record = remote.row()["remote_files"]["files"]["guide/p2.md"]
        page = remote.loader.pages.pop("guide/p2.md")
        remote.loader.fetch_failed = {"https://x/guide/p2.md": "503 Server Error"}
        del remote.loader.pages["guide/p3.md"]

        result = remote.sync()

        assert result["incremental"] is True
        assert (result["files_removed"], result["files_failed"]) == (1, 1)
        assert remote.events[-1][1]["files_failed"] == 1
        after = remote.store.by_source()
        assert after["guide/p2.md"] == before["guide/p2.md"] and "guide/p3.md" not in after
        assert remote.row()["remote_files"]["files"]["guide/p2.md"] == record
        assert "p2.md" in remote.row()["directory_structure"]["guide"]
        failures = remote.row()["metadata"]["fetch_failures"]
        assert list(failures) == ["guide/p2.md"]
        assert (failures["guide/p2.md"]["failures"], failures["guide/p2.md"]["error"]) == (1, "503 Server Error")

        # Failing again counts a second sync in a row.
        assert remote.sync()["files_failed"] == 1
        assert remote.row()["metadata"]["fetch_failures"]["guide/p2.md"]["failures"] == 2

        # Fetched again: nothing changed, and the count is gone.
        remote.loader.pages["guide/p2.md"] = page
        remote.loader.fetch_failed = {}
        result = remote.sync()
        assert result["files_changed"] == 0 and "files_failed" not in result
        assert "fetch_failures" not in remote.row()["metadata"]

    def test_a_file_failed_by_path_is_kept_and_removed_once_confirmed_gone(self, remote):
        # GitHub reports a failed file by its path, as the tree names it.
        remote.sync()
        remote.loader.pages.pop("guide/p1.md")
        remote.loader.fetch_failed = {"guide/p1.md": "connection reset"}

        assert remote.sync()["files_removed"] == 0
        assert "guide/p1.md" in remote.store.by_source()

        remote.loader.fetch_failed = {}
        result = remote.sync()

        assert result["files_removed"] == 1 and "guide/p1.md" not in remote.store.by_source()
        assert "fetch_failures" not in remote.row()["metadata"]

    def test_pages_of_a_site_that_could_not_be_listed_whole_are_kept(self, remote):
        remote.sync()
        remote.sync()
        for path in ("guide/p2.md", "guide/p3.md"):
            remote.loader.pages.pop(path)
        remote.loader.incomplete_scopes = [lambda url: url.startswith("https://x/guide/p3")]

        result = remote.sync()

        assert (result["files_removed"], result["files_failed"]) == (1, 1)
        after = remote.store.by_source()
        assert "guide/p3.md" in after and "guide/p2.md" not in after

    @staticmethod
    def _robots_site(monkeypatch, robots, answers=None, entries=None) -> List[str]:
        """Sync the source with the real Website loader, from a site whose robots.txt answers ``robots``.

        ``answers`` gives other addresses' bodies (or errors), over the site's sitemap and pages. Returns
        the list of the addresses fetched, filled as they are.
        """
        import requests

        from docsgpt.parser.remote import page_content
        from docsgpt.parser.remote.website_loader import WebsiteLoader

        listed = "".join(f"<url><loc>https://x/guide/p{i}.md</loc></url>" for i in range(4))

        given = {"https://x/robots.txt": robots, **(answers or {})}
        fetched: List[str] = []

        def fetch(url, **kwargs):
            fetched.append(url)
            response = requests.Response()
            response.status_code = 200
            if url in given:
                body = given[url]
                if isinstance(body, Exception):
                    raise body
                if body.startswith("<"):
                    response.headers["Content-Type"] = "application/xml" if url.endswith(".xml") else "text/html"
            elif url == "https://x/sitemap.xml":
                body, response.headers["Content-Type"] = f"<urlset>{listed}</urlset>", "application/xml"
            else:
                body, response.headers["Content-Type"] = f"The text of {url} " * 30, "text/plain"
            return body.encode(), response

        monkeypatch.setattr(page_content, "pinned_fetch_bytes", fetch)
        monkeypatch.setattr("docsgpt.core.url_validation.resolve_hostname", lambda host: "93.184.216.34")
        loader = WebsiteLoader()
        load = loader.load_data
        config = {"entries": entries or [{"url": "https://x/", "mode": "site"}], "respect_robots": True}
        monkeypatch.setattr(loader, "load_data", lambda inputs: load(config))
        monkeypatch.setattr(worker.RemoteCreator, "create_loader", staticmethod(lambda kind: loader))
        return fetched

    def test_a_site_whose_robots_txt_could_not_be_read_keeps_its_pages_and_says_why(self, remote, monkeypatch):
        import requests

        remote.sync()
        remote.sync()
        before = remote.store.by_source()
        self._robots_site(monkeypatch, requests.Timeout("read timed out"))

        result = remote.sync()

        assert (result["files_removed"], result["files_failed"]) == (0, 4)
        assert remote.store.by_source() == before
        failures = remote.row()["metadata"]["fetch_failures"]
        assert {failure["error"] for failure in failures.values()} == {"robots.txt could not be read"}

    def test_a_site_that_disallows_everything_has_its_pages_removed(self, remote, monkeypatch):
        remote.sync()
        remote.sync()
        self._robots_site(monkeypatch, "User-agent: *\nDisallow: /\n")

        result = remote.sync()

        assert result["files_removed"] == 4 and "files_failed" not in result
        assert remote.store.by_source() == {}

    def test_a_site_that_disallows_a_page_has_only_that_page_removed(self, remote, monkeypatch):
        remote.sync()
        remote.sync()
        self._robots_site(monkeypatch, "User-agent: *\nDisallow: /guide/p2\n")

        assert remote.sync()["files_removed"] == 1
        assert set(remote.store.by_source()) == {f"guide/p{i}.md" for i in (0, 1, 3)}

    @pytest.mark.parametrize("rebuild", [False, True])
    def test_a_disallowed_page_goes_though_the_load_could_not_read_the_sitemap(self, remote, monkeypatch, rebuild):
        import requests

        remote.sync()
        remote.sync()
        self._robots_site(
            monkeypatch, "User-agent: *\nDisallow: /guide/p2\nDisallow: /guide/p3\nDisallow: /$\n",
            {"https://x/sitemap.xml": requests.Timeout("read timed out")},
        )

        if rebuild:
            loader = worker.RemoteCreator.create_loader("website")
            loader.load_data(None)
            kept = set(worker._kept_on_rebuild(loader, remote.row()["directory_structure"], []))
        else:
            remote.sync()
            kept = set(remote.store.by_source())

        assert kept == {"guide/p0.md", "guide/p1.md"}

    @pytest.mark.parametrize("rebuild", [False, True])
    def test_a_site_that_disallows_everything_loses_its_pages_when_its_sitemap_times_out(
        self, remote, monkeypatch, rebuild,
    ):
        import requests

        remote.sync()
        remote.sync()
        self._robots_site(
            monkeypatch, "User-agent: *\nDisallow: /\n",
            {"https://x/sitemap.xml": requests.Timeout("read timed out")},
        )

        if rebuild:
            loader = worker.RemoteCreator.create_loader("website")
            loader.load_data(None)
            assert worker._kept_on_rebuild(loader, remote.row()["directory_structure"], []) == {}
        else:
            result = remote.sync()
            assert result["files_removed"] == 4 and "files_failed" not in result
            assert remote.store.by_source() == {}

    NO_SITEMAP = "<html><body>none</body></html>"

    HOME = '<html><body><p>Home</p><a href="/hub">hub</a></body></html>'
    BARE_HOME = '<html><body><nav><a href="/hub">hub</a></nav></body></html>'
    HUB_ONLY = "<urlset><url><loc>https://x/hub</loc></url></urlset>"
    HOME_AND_HUB = "<urlset><url><loc>https://x/</loc></url><url><loc>https://x/hub</loc></url></urlset>"
    HUB_RULE = "User-agent: *\nDisallow: /hub\nDisallow: /guide/p2\n"
    START_RULE = HUB_RULE + "Disallow: /$\n"

    @pytest.mark.parametrize("robots, sitemap, home, discovery, stays", [
        # Nothing can be found from a disallowed start page: the pages the site allows stay.
        (START_RULE, NO_SITEMAP, HOME, "auto", True),
        (START_RULE, NO_SITEMAP, HOME, "links", True),
        (START_RULE, HUB_ONLY, HOME, "links", True),
        # There is no sitemap to go by.
        (START_RULE, NO_SITEMAP, HOME, "sitemap", True),
        # A sitemap that lists only disallowed pages is a whole listing, of none.
        (START_RULE, HUB_ONLY, HOME, "auto", False),
        (START_RULE, HUB_ONLY, HOME, "sitemap", False),
        # A disallowed page in a sitemap hides no other.
        (HUB_RULE, HOME_AND_HUB, HOME, "auto", False),
        (HUB_RULE, HOME_AND_HUB, HOME, "sitemap", False),
        # What a crawl from a start page it may read no longer finds is gone, though nothing was loaded.
        (HUB_RULE, NO_SITEMAP, HOME, "auto", False),
        (HUB_RULE, NO_SITEMAP, HOME, "links", False),
        (HUB_RULE, NO_SITEMAP, BARE_HOME, "links", False),
    ])
    @pytest.mark.parametrize("rebuild", [False, True])
    def test_only_a_disallowed_start_page_keeps_the_pages_a_sync_no_longer_finds(
        self, remote, monkeypatch, robots, sitemap, home, discovery, stays, rebuild,
    ):
        remote.sync()
        remote.sync()
        self._robots_site(
            monkeypatch, robots, {"https://x/sitemap.xml": sitemap, "https://x/": home},
            [{"url": "https://x/", "mode": "site", "discovery": discovery}],
        )

        if rebuild:
            loader = worker.RemoteCreator.create_loader("website")
            docs = loader.load_data(None)
            kept = set(worker._kept_on_rebuild(
                loader, remote.row()["directory_structure"], [doc.extra_info["file_path"] for doc in docs],
            ))
        else:
            result = remote.sync()
            kept = set(remote.store.by_source()) - {"index.md"}
            assert result.get("files_failed", 0) == (3 if stays else 0)

        assert kept == ({"guide/p0.md", "guide/p1.md", "guide/p3.md"} if stays else set())

    @pytest.mark.parametrize("answers, entries", [
        # The allowed page the sitemap lists and the start page both answer no text and no link.
        (
            {
                "https://x/sitemap.xml": "<urlset><url><loc>https://x/a</loc></url></urlset>",
                "https://x/a": "<html><body></body></html>", "https://x/": "<html><body></body></html>",
            },
            [{"url": "https://x/", "mode": "site"}],
        ),
        # The site is explained, the page listed beside it isn't.
        (
            {"https://x/sitemap.xml": HUB_ONLY, "https://x/": BARE_HOME, "https://y/a": "<html><body></body></html>"},
            [{"url": "https://x/", "mode": "site"}, {"url": "https://y/a", "mode": "page"}],
        ),
    ])
    def test_a_load_of_nothing_robots_txt_does_not_wholly_explain_keeps_every_allowed_page(
        self, remote, monkeypatch, answers, entries,
    ):
        remote.sync()
        remote.sync()
        self._robots_site(monkeypatch, self.HUB_RULE, answers, entries)

        assert remote.sync()["files_removed"] == 1
        assert set(remote.store.by_source()) == {"guide/p0.md", "guide/p1.md", "guide/p3.md"}

    @pytest.mark.parametrize("robots", [
        "", "Disallow: /elsewhere\n", "Disallow: /$\n", "Disallow: /guide/p2\n",
    ])
    def test_a_page_the_sitemap_no_longer_lists_goes_whatever_robots_txt_says(self, remote, monkeypatch, robots):
        remote.sync()
        remote.sync()
        listed = ["p0", "p2"] if "p2" in robots else ["p0"]
        entries = "".join(f"<url><loc>https://x/guide/{name}.md</loc></url>" for name in listed)
        self._robots_site(
            monkeypatch, "User-agent: *\n" + robots, {"https://x/sitemap.xml": f"<urlset>{entries}</urlset>"},
        )

        assert remote.sync()["files_removed"] == 3
        assert set(remote.store.by_source()) == {"guide/p0.md"}

    def _moved_page(self, remote) -> None:
        """Index p2 as the page the old address ``https://x/old`` leads to."""
        remote.loader.extra["guide/p2.md"] = {"requested_urls": ["https://x/old"]}
        remote.sync()
        remote.sync()
        assert remote.row()["directory_structure"]["guide"]["p2.md"]["requested_urls"] == ["https://x/old"]

    @pytest.mark.parametrize("old_address_fails", [False, True])
    def test_an_old_address_does_not_keep_a_page_the_site_disallows(self, remote, monkeypatch, old_address_fails):
        import requests

        self._moved_page(remote)
        down = "https://x/old" if old_address_fails else "https://x/down"
        self._robots_site(
            monkeypatch, "User-agent: *\nDisallow: /guide/p2\n",
            {
                "https://x/sitemap.xml": "<html><body>none</body></html>",
                "https://x/": f'<html><body><p>Home</p><a href="{down}">next</a></body></html>',
                down: requests.Timeout("read timed out"),
            },
        )

        remote.sync()

        kept = set(remote.store.by_source())
        assert "guide/p2.md" not in kept and {"guide/p0.md", "guide/p1.md", "guide/p3.md"} <= kept

    @pytest.mark.parametrize("page_url", ["https://x/old", "https://x/guide/p2.md"])
    def test_a_page_added_by_its_address_is_kept_when_its_fetch_fails_though_disallowed(
        self, remote, monkeypatch, page_url,
    ):
        import requests

        self._moved_page(remote)
        self._robots_site(
            monkeypatch, "User-agent: *\nDisallow: /\n", {page_url: requests.Timeout("read timed out")},
            [{"url": page_url, "mode": "page"}, {"url": "https://x/", "mode": "site"}],
        )

        remote.sync()

        assert set(remote.store.by_source()) == {"guide/p2.md"}

    def test_a_page_whose_added_address_now_leads_elsewhere_is_not_kept_for_it(self, remote, monkeypatch):
        import requests

        self._moved_page(remote)
        self._robots_site(
            monkeypatch, "User-agent: *\nDisallow: /\n",
            {"https://x/sitemap.xml": requests.Timeout("read timed out")},
            [{"url": "https://x/old", "mode": "page"}, {"url": "https://x/", "mode": "site"}],
        )

        remote.sync()

        assert not {f"guide/p{i}.md" for i in range(4)} & set(remote.store.by_source())

    @pytest.mark.parametrize("answer, kept", [("User-agent: *\nDisallow: /\n", False), (None, True)])
    def test_the_rules_of_a_host_the_load_never_reached_are_read_before_its_pages_are_kept(
        self, remote, monkeypatch, answer, kept,
    ):
        import requests

        remote.loader.extra["guide/p2.md"] = {"source": "https://blog.x.io/p2"}
        remote.sync()
        remote.sync()
        fetched = self._robots_site(
            monkeypatch, "", {
                "https://x.io/robots.txt": "User-agent: *\nDisallow: /$\n",
                "https://x.io/sitemap.xml": requests.Timeout("read timed out"),
                "https://blog.x.io/robots.txt": answer or requests.Timeout("read timed out"),
            },
            [{"url": "https://x.io/", "mode": "site", "include_subdomains": True}],
        )

        remote.sync()

        assert ("guide/p2.md" in remote.store.by_source()) is kept
        assert fetched.count("https://blog.x.io/robots.txt") == 1

    def test_a_load_that_returns_nothing_and_reports_no_failure_keeps_every_page(self, remote):
        remote.sync()
        remote.sync()
        before = remote.store.by_source()
        remote.loader.pages.clear()

        result = remote.sync()

        assert (result["files_removed"], result["files_failed"]) == (0, 4)
        assert remote.store.by_source() == before
        assert set(remote.row()["remote_files"]["files"]) == set(before)

    def test_a_load_of_nothing_whose_pages_answered_404_removes_them(self, remote):
        remote.sync()
        remote.sync()
        remote.loader.gone = {f"https://x/{path}" for path in remote.loader.pages}
        remote.loader.pages.clear()

        assert remote.sync()["files_removed"] == 4
        assert remote.store.by_source() == {}

    def test_a_complete_listing_of_nothing_removes_every_file(self, remote):
        # GitHub and S3 report no file as gone: a listing they read whole is the proof.
        remote.sync()
        remote.sync()
        remote.loader.listing_complete = True
        remote.loader.pages.clear()

        result = remote.sync()

        assert (result["files_removed"], result.get("files_failed")) == (4, None)
        assert remote.store.by_source() == {}

    @staticmethod
    def _two_file_tree() -> Dict[str, Any]:
        return {"guide": {
            "a.md": {"type": "md", "size_bytes": 1}, "b.md": {"type": "md", "size_bytes": 1},
        }}

    def test_a_rebuild_from_a_load_of_nothing_keeps_every_file(self):
        out = worker._kept_on_rebuild(FakeRemoteLoader({}), self._two_file_tree(), [])

        assert set(out) == {"guide/a.md", "guide/b.md"}

    def test_a_rebuild_from_a_load_whose_one_chunk_names_no_file_is_no_load_of_nothing(self):
        # Two documents: a.md, and one that names no file. b.md was not loaded, nor did its fetch fail.
        out = worker._kept_on_rebuild(FakeRemoteLoader({}), self._two_file_tree(), ["guide/a.md"], documents=2)

        assert out == {}

    def test_a_rebuild_from_a_load_whose_only_chunk_names_no_file_is_no_load_of_nothing(self):
        assert worker._kept_on_rebuild(FakeRemoteLoader({}), self._two_file_tree(), [], documents=1) == {}

    def test_a_rebuild_from_a_complete_listing_of_nothing_keeps_no_file(self):
        # The full rebuild takes the same proof as a file-by-file sync: a listing read whole.
        loader = FakeRemoteLoader({})
        loader.listing_complete = True

        assert worker._kept_on_rebuild(loader, self._two_file_tree(), []) == {}

    def test_a_rebuild_from_a_complete_listing_still_keeps_a_file_whose_fetch_failed(self):
        loader = FakeRemoteLoader({})
        loader.listing_complete = True
        loader.fetch_failed = {"guide/a.md": "503 Server Error"}

        assert worker._kept_on_rebuild(loader, self._two_file_tree(), []) == {"guide/a.md": "503 Server Error"}

    def test_a_pending_page_whose_fetch_fails_keeps_its_chunks_and_no_hash(self, remote):
        remote.sync()
        remote.sync()
        before = remote.store.by_source()
        # A sync that died after marking p2 pending (no hash), before touching the index.
        remote.loader.pages["guide/p2.md"] = "edited page two " * 30
        remote.store.listing_broken = True
        with pytest.raises(Exception):
            remote.sync()
        remote.store.listing_broken = False
        assert remote.row()["remote_files"]["files"]["guide/p2.md"]["text_sha"] is None
        page = remote.loader.pages.pop("guide/p2.md")
        remote.loader.fetch_failed = {"https://x/guide/p2.md": "503 Server Error"}

        result = remote.sync()

        assert (result["files_removed"], result["files_failed"]) == (0, 1)
        assert remote.store.by_source()["guide/p2.md"] == before["guide/p2.md"]
        assert remote.row()["remote_files"]["files"]["guide/p2.md"]["text_sha"] is None
        # Read again: its new text replaces the old.
        remote.loader.pages["guide/p2.md"] = page
        remote.loader.fetch_failed = {}
        assert remote.sync()["files_changed"] == 1
        assert remote.row()["remote_files"]["files"]["guide/p2.md"]["text_sha"]

    def test_a_sync_with_nothing_to_change_fills_in_missing_totals(self, remote):
        from sqlalchemy import text

        remote.sync()
        remote.sync()
        remote.pg.execute(
            text("UPDATE sources SET chunk_count = NULL, byte_size = NULL WHERE id = :id"),
            {"id": str(remote.row()["id"])},
        )

        assert remote.sync()["files_changed"] == 0

        row = remote.row()
        assert row["chunk_count"] == len(remote.store.chunks)
        assert row["byte_size"] == sum(len(c["text"].encode()) for c in remote.store.chunks.values())

    def test_legacy_text_metadata_does_not_fail_a_saved_sync(self, remote):
        from sqlalchemy import text

        remote.sync()
        remote.sync()
        remote.pg.execute(
            text("UPDATE sources SET metadata = to_jsonb(CAST(:m AS text)) WHERE id = :id"),
            {"m": json.dumps({"x": 1}), "id": str(remote.row()["id"])},
        )
        remote.loader.pages["guide/p1.md"] = "changed " * 30

        assert remote.sync()["files_changed"] == 1
        assert remote.row()["remote_files"]["files"]["guide/p1.md"]["text_sha"]
        assert remote.row()["metadata"]["x"] == 1
        assert remote.row()["metadata"]["vector_store"] == worker.settings.VECTOR_STORE

    def test_a_page_confirmed_gone_is_removed_though_its_site_could_not_be_listed_whole(self, remote):
        remote.sync()
        remote.sync()
        remote.loader.pages.pop("guide/p2.md")
        remote.loader.pages.pop("guide/p3.md")
        remote.loader.gone = {"https://x/guide/p2.md"}
        remote.loader.fetch_failed = {"https://x/guide/p3.md": "503 Server Error"}
        remote.loader.incomplete_scopes = [lambda url: url.startswith("https://x/")]

        result = remote.sync()

        assert (result["files_removed"], result["files_failed"]) == (1, 1)
        after = remote.store.by_source()
        assert "guide/p2.md" not in after and "guide/p3.md" in after

    @staticmethod
    def _redirected_guide_tree() -> Dict[str, Any]:
        leaf = {"type": "md", "size_bytes": 1, "url": "https://x/guide", "requested_urls": ["https://x/old-guide"]}
        return {"guide.md": leaf, "other.md": {"type": "md", "size_bytes": 1, "url": "https://x/other"}}

    def test_a_404_on_an_old_address_keeps_a_page_its_unfinished_site_did_not_reach(self):
        loader = FakeRemoteLoader({})
        loader.gone = {"https://x/old-guide"}
        loader.incomplete_scopes = [lambda url: url.startswith("https://x/")]

        out = worker._fetch_failed_paths(loader, ["guide.md", "other.md"], self._redirected_guide_tree())

        assert set(out) == {"guide.md", "other.md"}

    def test_a_404_on_a_page_s_own_address_still_removes_it_from_an_unfinished_site(self):
        loader = FakeRemoteLoader({})
        loader.gone = {"https://x/guide"}
        loader.incomplete_scopes = [lambda url: url.startswith("https://x/")]

        out = worker._fetch_failed_paths(loader, ["guide.md", "other.md"], self._redirected_guide_tree())

        assert set(out) == {"other.md"}

    def test_a_failed_old_address_does_not_keep_a_page_whose_own_address_is_gone(self):
        loader = FakeRemoteLoader({})
        loader.gone = {"https://x/guide"}
        loader.fetch_failed = {"https://x/old-guide": "503 Server Error"}

        out = worker._fetch_failed_paths(loader, ["guide.md", "other.md"], self._redirected_guide_tree())

        assert out == {}

    def test_a_page_outside_every_unfinished_site_is_not_kept_for_it(self):
        loader = FakeRemoteLoader({})
        loader.gone = {"https://x/old-guide"}
        loader.incomplete_scopes = [lambda url: url.startswith("https://x/other")]

        out = worker._fetch_failed_paths(loader, ["guide.md", "other.md"], self._redirected_guide_tree())

        assert set(out) == {"other.md"}

    def test_a_retrieval_edit_keeps_the_sync_incremental(self, remote):
        remote.sync()
        remote.store.embedded.clear()

        result = remote.sync(config={"retrieval": {"chunks": 9, "rephrase_query": False}})

        assert remote.full_embeds == [4] and remote.store.embedded == []
        assert result["files_changed"] == 0

    def test_a_manifest_under_the_legacy_key_is_used_and_stored_again(self, remote):
        config = {"retrieval": {"chunks": 3}}
        remote.sync(config=config)
        current, legacy = incremental.settings_keys(
            config, worker._REMOTE_INGEST_VERSION, worker.settings.EMBEDDINGS_NAME,
        )
        source_id = str(remote.row()["id"])
        repo = SourcesRepository(remote.pg)
        repo.update(source_id, "dave", {"remote_files": {**repo.get_remote_files(source_id), "settings": legacy}})
        remote.store.embedded.clear()

        result = remote.sync(config=config)

        assert remote.full_embeds == [4] and remote.store.embedded == []
        assert result["files_changed"] == 0
        assert remote.row()["remote_files"]["settings"] == current

    def test_only_changed_added_and_removed_pages_are_touched(self, remote):
        remote.sync()
        before = remote.store.by_source()
        remote.store.embedded.clear()
        remote.loader.pages["guide/p1.md"] = "rewritten page " * 30
        remote.loader.pages["guide/new.md"] = "brand new page " * 30
        del remote.loader.pages["guide/p3.md"]

        result = remote.sync()

        assert (result["files_changed"], result["files_added"], result["files_removed"]) == (1, 1, 1)
        after = remote.store.by_source()
        assert after["guide/p0.md"] == before["guide/p0.md"]
        assert after["guide/p2.md"] == before["guide/p2.md"]
        assert "guide/p3.md" not in after
        assert all("rewritten" in t or "brand new" in t for t in remote.store.embedded)
        assert remote.full_embeds == [4]

    def test_a_page_written_before_the_final_save_failed_goes_once_gone(self, remote, monkeypatch):
        remote.sync()
        remote.loader.pages["guide/tmp.md"] = "temporary page " * 30
        real = worker._save_source_sync_state
        calls = []

        def save(source_id, **kwargs):
            calls.append(kwargs)
            if len(calls) == 2:
                raise RuntimeError("database gone")
            return real(source_id, **kwargs)

        monkeypatch.setattr(worker, "_save_source_sync_state", save)
        with pytest.raises(RuntimeError):
            remote.sync()
        monkeypatch.setattr(worker, "_save_source_sync_state", real)
        assert "guide/tmp.md" in remote.store.by_source()
        del remote.loader.pages["guide/tmp.md"]

        remote.sync()

        assert "guide/tmp.md" not in remote.store.by_source()

    def test_a_page_added_by_a_sync_that_died_is_removed_once_gone(self, remote):
        remote.sync()
        remote.loader.pages["guide/tmp.md"] = "temporary page " * 30
        remote.store.fail_adds = "after_write"
        with pytest.raises(RuntimeError):
            remote.sync()
        remote.store.fail_adds = False
        assert "guide/tmp.md" in remote.store.by_source()
        del remote.loader.pages["guide/tmp.md"]

        remote.sync()

        assert "guide/tmp.md" not in remote.store.by_source()

    def test_a_settings_change_rebuilds(self, remote):
        remote.sync()
        remote.sync(config={"chunking": {"strategy": "classic_chunk", "max_tokens": 500, "min_tokens": 20}})
        assert len(remote.full_embeds) == 2


# ---------------------------------------------------------------------------
# Upload re-ingest parses only what changed
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestReingestParsesOnlyChangedFiles:

    def test_unchanged_files_are_neither_parsed_nor_embedded(
        self, pg_conn, patch_worker_db, task_self, published, monkeypatch, tmp_path,
    ):
        from io import BytesIO

        store = MemoryStore()
        parser = FlakyParser()
        files = {"a.md": b"alpha " * 50, "b.md": b"bravo " * 50}
        storage = MagicMock(name="storage")
        storage.is_directory.side_effect = lambda p: p == "inputs/dave/docs"
        storage.list_files.side_effect = lambda p: [f"inputs/dave/docs/{n}" for n in files]
        storage.get_file.side_effect = lambda p: BytesIO(files[os.path.basename(p)])
        monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
        monkeypatch.setattr(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **kw: store,
        )
        monkeypatch.setattr(
            worker, "SimpleDirectoryReader",
            functools.partial(worker.SimpleDirectoryReader, file_extractor={".md": parser}),
        )
        import hashlib

        src = SourcesRepository(pg_conn).create(
            "docs", user_id="dave", type="local", file_path="inputs/dave/docs",
            directory_structure={
                "a.md": {"type": "text/markdown", "size_bytes": 300, "token_count": 51,
                         "sha256": hashlib.sha256(files["a.md"]).hexdigest()},
                "b.md": {"type": "text/markdown", "size_bytes": 300, "token_count": 52, "sha256": "old"},
            },
        )

        result = worker.reingest_source_worker(task_self, str(src["id"]), "dave")

        assert result["modified_files"] == ["b.md"]
        assert parser.parsed == ["b.md"]
        structure = SourcesRepository(pg_conn).get(str(src["id"]), "dave")["directory_structure"]
        assert structure["a.md"]["token_count"] == 51
        assert all("bravo" in text for text in store.embedded)

    def test_an_edited_nested_file_keeps_its_path_so_the_next_edit_replaces_it(
        self, pg_conn, patch_worker_db, task_self, published, monkeypatch,
    ):
        from io import BytesIO
        import hashlib

        store = MemoryStore()
        files = {"docs/notes.md": b"version one " * 50}
        storage = MagicMock(name="storage")
        storage.is_directory.side_effect = lambda p: p == "inputs/dave/src"
        storage.list_files.side_effect = lambda p: [f"inputs/dave/src/{n}" for n in files]
        storage.get_file.side_effect = lambda p: BytesIO(files[p[len("inputs/dave/src/"):]])
        monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
        monkeypatch.setattr(
            "docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", lambda *a, **kw: store,
        )
        monkeypatch.setattr(
            worker, "SimpleDirectoryReader",
            functools.partial(worker.SimpleDirectoryReader, file_extractor={".md": FlakyParser()}),
        )
        store.add_texts(["version one"], [{"source": "docs/notes.md", "file_path": "docs/notes.md"}])
        src = SourcesRepository(pg_conn).create(
            "docs", user_id="dave", type="local", file_path="inputs/dave/src",
            directory_structure={"docs": {"notes.md": {
                "type": "text/markdown", "size_bytes": 1, "token_count": 1,
                "sha256": hashlib.sha256(files["docs/notes.md"]).hexdigest(),
            }}},
        )

        for version in (b"version two ", b"version three "):
            files["docs/notes.md"] = version * 50
            worker.reingest_source_worker(task_self, str(src["id"]), "dave")

        assert set(store.by_source()) == {"docs/notes.md"}
        assert all("three" in chunk["text"] for chunk in store.chunks.values())


# ---------------------------------------------------------------------------
# The edges: a source deleted mid-sync, failed deletes, unreadable state
# ---------------------------------------------------------------------------


def _gone_after(n, real):
    """A ``_save_source_sync_state`` that finds the row gone from its ``n``-th call on."""
    calls = []

    def save(source_id, **kwargs):
        calls.append(kwargs)
        return False if len(calls) >= n else real(source_id, **kwargs)

    return save


@pytest.mark.unit
class TestConnectorEdges:

    @pytest.mark.parametrize("gone_at", [1, 2], ids=["before-the-edits", "after-the-edits"])
    def test_a_source_deleted_mid_sync_is_skipped(self, harness, monkeypatch, gone_at):
        harness.sync()
        harness.loader.files["id1"]["version"] = "v2"
        monkeypatch.setattr(worker, "_save_source_sync_state", _gone_after(gone_at, worker._save_source_sync_state))
        discarded = []
        monkeypatch.setattr(worker, "_discard_orphan_index", discarded.append)
        result = harness.sync()
        assert result == {"id": harness.source_id, "status": "skipped", "reason": "gone"}
        assert discarded == ([harness.source_id] if gone_at == 2 else [])

    def test_chunks_that_cannot_be_deleted_fail_the_sync(self, harness, monkeypatch):
        harness.sync()
        harness.loader.files["id1"]["version"] = "v2"
        monkeypatch.setattr(harness.store, "delete_chunks", lambda ids: 0)
        with pytest.raises(RuntimeError, match="Could not delete"):
            harness.sync()

    def test_a_fingerprint_that_fails_is_not_stored(self, harness, monkeypatch):
        harness.sync()
        harness.loader.files["id1"]["version"] = "v2"
        monkeypatch.setattr(harness.loader, "sync_fingerprint", lambda config: (_ for _ in ()).throw(OSError("x")))
        harness.sync()
        assert "sync_fingerprint" not in harness.row()["remote_data"]

    def test_a_download_that_claims_a_file_it_never_wrote_records_it(self, harness, monkeypatch):
        harness.sync()
        harness.loader.files["id1"]["version"] = "v2"
        monkeypatch.setattr(harness.loader, "_write", lambda local_dir, fid: None)
        harness.sync()
        failed = {f["id"]: f for f in harness.row()["remote_data"]["failed_files"]}
        assert failed["id1"]["error"] == "not downloaded"

    def test_unreadable_parse_settings_only_cost_the_retry_rule(self, harness, monkeypatch):
        import docsgpt.parser.parse_cache as parse_cache

        monkeypatch.setattr(parse_cache, "settings_key", lambda: (_ for _ in ()).throw(RuntimeError("x")))
        assert worker._parse_settings_key() is None
        harness.parser.broken["doc1.md"] = "transient"
        harness.sync()
        assert harness.row()["remote_data"]["failed_files"][0]["parse_key"] is None

    def test_an_unreadable_source_gives_no_failed_files(self, monkeypatch):
        monkeypatch.setattr(worker, "db_readonly", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
        assert worker._source_failed_files("s", "u") == {}

    def test_a_wait_passes_along_a_chain(self, harness):
        loader = harness.loader
        loader.files.clear()
        for fid, path in (("A", "a.md"), ("B", "b.md"), ("C", "c.md")):
            loader.files[fid] = {"path": path, "version": "v1", "text": f"# {fid}\n\n{fid} text " * 20}
        harness.sync()
        # A fails and keeps a.md; B wants a.md (waits), C wants b.md (waits behind B).
        loader.files["A"].update(version="v2", path="z.md")
        loader.files["B"]["path"] = "a.md"
        loader.files["C"]["path"] = "b.md"
        loader.download_failures["A"] = "transient"
        result = harness.sync()
        assert result["files_deferred"] == 2
        by_path = harness.store.by_source()
        # Nobody moved: each path still holds its old file.
        for path, name in (("a.md", "A"), ("b.md", "B"), ("c.md", "C")):
            assert all(f"{name} text" in harness.store.chunks[c]["text"] for c in by_path[path])


class FakeRedditLoader:
    """Posts as ``RedditPostsLoaderRemote`` emits them: named by title, with a score that moves every sync."""

    def __init__(self) -> None:
        self.report = {}
        self.posts = {
            f"p{i}": {"title": f"Post {i}", "text": f"post {i} body " * 30, "score": i} for i in range(3)
        }

    def load_data(self, inputs):
        return [
            Document(text=post["text"], extra_info={
                "post_subreddit": "r/docs", "post_category": "hot", "title": post["title"],
                "post_score": post["score"], "post_id": pid, "source": f"https://reddit/{pid}", "post_author": "a",
            })
            for pid, post in self.posts.items()
        ]


def _rewrites(store) -> List[Dict[str, Any]]:
    """Record every metadata rewrite the store is asked for."""
    calls: List[Dict[str, Any]] = []
    rewrite = store.update_chunks_metadata

    def recording(updates):
        calls.append(dict(updates))
        return rewrite(updates)

    store.update_chunks_metadata = recording
    return calls


@pytest.mark.unit
class TestRemoteChangeHashes:
    """D21: a text hash and a stable-metadata hash per file; three outcomes per file."""

    def test_a_reddit_score_change_alone_embeds_and_writes_nothing(self, remote, monkeypatch):
        reddit = FakeRedditLoader()
        monkeypatch.setattr(worker.RemoteCreator, "create_loader", staticmethod(lambda kind: reddit))
        remote.sync()
        remote.sync()
        before = {cid: dict(chunk["metadata"]) for cid, chunk in remote.store.chunks.items()}
        remote.store.embedded.clear()
        rewrites = _rewrites(remote.store)
        deletes = remote.store.delete_calls
        for post in reddit.posts.values():
            post["score"] += 10

        result = remote.sync()

        assert remote.store.embedded == [] and rewrites == [] and remote.store.delete_calls == deletes
        assert {cid: chunk["metadata"] for cid, chunk in remote.store.chunks.items()} == before
        assert result["files_changed"] == 0 and remote.events[-1][1]["no_changes"] is True

    def test_a_new_stable_key_rewrites_metadata_without_embedding(self, remote):
        remote.sync()
        remote.sync()
        ids = remote.store.by_source()
        remote.store.embedded.clear()
        rewrites = _rewrites(remote.store)
        for path in remote.loader.pages:
            remote.loader.extra[path] = {"updated_at": "2026-12-01T00:00:00Z"}

        result = remote.sync()

        assert remote.store.embedded == [] and len(rewrites) == 1
        assert remote.store.by_source() == ids
        assert all(c["metadata"]["updated_at"] == "2026-12-01T00:00:00Z" for c in remote.store.chunks.values())
        assert (result["files_changed"], result["files_metadata_updated"]) == (0, 4)
        assert remote.events[-1][1]["files_metadata_updated"] == 4 and "no_changes" not in remote.events[-1][1]
        # Recorded: the next sync has nothing to do.
        assert remote.sync().get("files_metadata_updated") is None and remote.events[-1][1]["no_changes"] is True

    def test_text_and_metadata_changes_in_one_sync_each_take_their_path(self, remote):
        remote.sync()
        remote.sync()
        remote.store.embedded.clear()
        remote.loader.pages["guide/p1.md"] = "rewritten page one " * 30
        remote.loader.extra["guide/p2.md"] = {"title": "Page two"}
        kept = remote.store.by_source()["guide/p2.md"]

        result = remote.sync()

        assert (result["files_changed"], result["files_metadata_updated"]) == (1, 1)
        assert remote.store.embedded and all("rewritten" in text for text in remote.store.embedded)
        stored = [remote.store.chunks[cid]["text"] for cid in remote.store.by_source()["guide/p1.md"]]
        assert stored and any("rewritten page one" in text for text in stored)
        assert not any("page 1 text" in text for text in stored)
        assert remote.store.by_source()["guide/p2.md"] == kept
        assert remote.store.chunks[kept[0]]["metadata"]["title"] == "Page two"

    def test_a_volatile_key_changing_alongside_a_stable_one_is_written_too(self, remote):
        """A rewrite writes what a re-embed would have: the file's whole new metadata."""
        remote.loader.extra = {path: {"fetched_at": "t1"} for path in remote.loader.pages}
        remote.sync()
        remote.sync()
        remote.loader.extra["guide/p0.md"] = {"fetched_at": "t2", "title": "Zero"}

        remote.sync()

        [cid] = remote.store.by_source()["guide/p0.md"][:1]
        assert remote.store.chunks[cid]["metadata"]["fetched_at"] == "t2"

    def _legacy(self, remote, pending=()) -> None:
        """Store the manifest as written before D21: one combined hash per file, no ``meta_keys``."""
        from sqlalchemy import text

        manifest = remote.row()["remote_files"]
        manifest.pop("meta_keys", None)
        manifest["files"] = {
            path: {"sha256": None if path in pending else "combined", "tokens": record["tokens"]}
            for path, record in manifest["files"].items()
        }
        remote.pg.execute(
            text("UPDATE sources SET remote_files = CAST(:m AS jsonb) WHERE id = :id"),
            {"m": json.dumps(manifest), "id": str(remote.row()["id"])},
        )

    def test_an_old_single_hash_manifest_switches_without_embedding(self, remote):
        remote.sync()
        remote.sync()
        self._legacy(remote)
        remote.store.embedded.clear()
        rewrites = _rewrites(remote.store)

        result = remote.sync()

        assert result["incremental"] is True and remote.store.embedded == [] and rewrites == []
        assert result["files_changed"] == 0 and remote.full_embeds == [4]
        manifest = remote.row()["remote_files"]
        assert manifest["meta_keys"] == incremental.stable_keys_tag()
        assert all("sha256" not in r and r["text_sha"] and r["meta_sha"] for r in manifest["files"].values())

    def test_an_old_manifest_still_finds_what_changed(self, remote):
        remote.sync()
        remote.sync()
        self._legacy(remote, pending={"guide/p3.md"})
        remote.store.embedded.clear()
        remote.loader.pages["guide/p1.md"] = "rewritten page one " * 30
        remote.loader.extra["guide/p2.md"] = {"title": "Page two"}

        result = remote.sync()

        # p1's text changed; p3 was pending when the old sync died, so it is redone; p2 only relabelled.
        assert (result["files_changed"], result["files_metadata_updated"]) == (2, 1)
        assert {t.split(" ")[0] for t in remote.store.embedded} == {"rewritten", "page"}

    def test_an_old_manifest_on_a_store_that_cannot_list_embeds_as_before(self, remote):
        remote.sync()
        remote.sync()
        self._legacy(remote)
        remote.store.embedded.clear()
        listing = remote.store._scan_chunks
        calls = []

        def _first_listing_fails():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("statement timeout")
            return listing()

        remote.store._scan_chunks = _first_listing_fails

        result = remote.sync()

        assert result["files_changed"] == 4 and len(remote.store.embedded) == 4

    def test_a_longer_allowlist_rewrites_only_files_whose_value_differs(self, remote, monkeypatch):
        """A later step adds a key loaders already emit: the stored chunks already carry it, so nothing is written."""
        remote.loader.extra = {path: {"language": "en"} for path in remote.loader.pages}
        remote.sync()
        remote.sync()
        rewrites = _rewrites(remote.store)
        remote.store.embedded.clear()
        monkeypatch.setattr(incremental, "STABLE_METADATA_KEYS", (*incremental.STABLE_METADATA_KEYS, "language"))

        result = remote.sync()

        assert rewrites == [] and remote.store.embedded == []
        assert result["files_changed"] == 0 and result.get("files_metadata_updated") is None
        assert remote.row()["remote_files"]["meta_keys"] == incremental.stable_keys_tag()

    def test_a_file_whose_chunks_do_not_pair_up_is_re_embedded(self, remote):
        """Its text hash matched, but the store holds it in other rows (a store that splits long texts)."""
        remote.sync()
        remote.sync()
        remote.store._put("a second row of page zero", {"file_path": "guide/p0.md"})
        remote.loader.extra["guide/p0.md"] = {"title": "Zero"}
        remote.store.embedded.clear()

        result = remote.sync()

        assert (result["files_changed"], result.get("files_metadata_updated")) == (1, None)
        assert len(remote.store.embedded) == 1 and len(remote.store.by_source()["guide/p0.md"]) == 1


@pytest.mark.unit
class TestRemoteEdges:

    @pytest.mark.parametrize("gone_at", [1, 2], ids=["before-the-edits", "after-the-edits"])
    def test_a_source_deleted_mid_sync_is_skipped(self, remote, monkeypatch, gone_at):
        remote.sync()
        remote.loader.pages["guide/p1.md"] = "rewritten " * 30
        monkeypatch.setattr(worker, "_save_source_sync_state", _gone_after(gone_at, worker._save_source_sync_state))
        discarded = []
        monkeypatch.setattr(worker, "_discard_orphan_index", discarded.append)
        result = remote.sync()
        assert result["status"] == "skipped" and result["reason"] == "gone"
        assert len(discarded) == (1 if gone_at == 2 else 0)

    def test_chunks_that_cannot_be_deleted_fail_the_sync(self, remote, monkeypatch):
        remote.sync()
        remote.loader.pages["guide/p1.md"] = "rewritten " * 30
        monkeypatch.setattr(remote.store, "delete_chunks", lambda ids: 0)
        with pytest.raises(RuntimeError, match="Could not delete"):
            remote.sync()

    def test_a_chunk_that_names_no_file_rebuilds_the_index(self, remote, monkeypatch):
        remote.sync()
        remote.loader.load_data = lambda inputs: [Document(text="untitled page " * 30, extra_info={})]
        remote.sync()
        assert len(remote.full_embeds) == 2

    def test_a_website_keeps_its_report_and_a_connection_its_link(self, remote, monkeypatch):
        remote.sync()
        linked, reported = [], []
        monkeypatch.setattr(worker, "_link_source_to_connection", lambda sid, cid: linked.append(cid))
        monkeypatch.setattr(worker, "_record_website_report", lambda *a: reported.append(a) or {"pages": 4})
        source_id = remote.row()["id"]
        key = incremental.settings_key(None, worker._REMOTE_INGEST_VERSION, worker.settings.EMBEDDINGS_NAME)
        manifest = remote.row()["remote_files"]["files"]
        unchanged = {
            path: {"docs": [], "text_sha": record["text_sha"], "meta_sha": record["meta_sha"], "tokens": 0}
            for path, record in manifest.items()
        }
        result = worker._sync_remote_changes(
            MagicMock(), user="dave", actor_id=None, name_job="crawl", loader="website", source_id=str(source_id),
            docs=[], content_files=unchanged, key=key, cfg=MagicMock(), tokens=0, directory_structure={},
            connection_id="conn-1", remote_loader=remote.loader, fetched_at="now",
        )
        assert result["incremental"] is True and result["files_changed"] == 0
        assert linked == ["conn-1"] and len(reported) == 1


@pytest.mark.unit
def test_an_orphaned_faiss_index_is_removed(monkeypatch):
    removed = []
    monkeypatch.setattr(worker.settings, "VECTOR_STORE", "faiss")
    monkeypatch.setattr("docsgpt.vectorstore.faiss.delete_stored_index", lambda storage, path: removed.append(path))
    monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: object())
    worker._discard_orphan_index("s1")
    assert removed == ["indexes/s1"]
    monkeypatch.setattr(worker.settings, "VECTOR_STORE", "pgvector")
    worker._discard_orphan_index("s2")
    assert removed == ["indexes/s1"]


# ---------------------------------------------------------------------------
# Full rebuilds embed under a staging id and swap it in
# ---------------------------------------------------------------------------


class SharedTable:
    """One vectors table shared by every source id, like pgvector's ``documents``."""

    def __init__(self) -> None:
        self.rows: Dict[int, Dict[str, Any]] = {}
        self.next_id = 0

    def texts(self, source_id: str) -> List[str]:
        return [row["text"] for _, row in sorted(self.rows.items()) if row["source_id"] == str(source_id)]

    def view(self, source_id: str) -> "TableView":
        return TableView(self, str(source_id))


class TableView(MemoryStore):
    """A store for one source id over a :class:`SharedTable`, with pgvector's one-step swap."""

    def __init__(self, table: SharedTable, source_id: str) -> None:
        super().__init__()
        self.table, self.source_id = table, source_id

    def add_texts(self, texts, metadatas=None, *args, **kwargs):
        ids = []
        for text, metadata in zip(texts, metadatas or [{} for _ in texts]):
            self.table.next_id += 1
            self.table.rows[self.table.next_id] = {"source_id": self.source_id, "text": text, "metadata": metadata}
            ids.append(str(self.table.next_id))
        return ids

    def delete_index(self, *args, **kwargs):
        for cid in [cid for cid, row in self.table.rows.items() if row["source_id"] == self.source_id]:
            del self.table.rows[cid]

    def purge_index(self, batch_size=1000):
        self.delete_index()

    def promote_staged(self, staging_id, expected=None):
        staged = [cid for cid, row in self.table.rows.items() if row["source_id"] == staging_id]
        if expected is not None and len(staged) != expected:
            from docsgpt.vectorstore.base import StagedIndexIncomplete

            raise StagedIndexIncomplete(f"{len(staged)} of {expected}")
        self.delete_index()
        for cid in staged:
            self.table.rows[cid]["source_id"] = self.source_id
        return len(staged)


def _upload_through_the_api(pg_conn, monkeypatch) -> None:
    """Send the worker's uploads to the real ``/api/upload_index`` route, on the test's database."""
    from contextlib import contextmanager

    from flask import Flask

    from docsgpt.api.internal import routes

    @contextmanager
    def _session():
        yield pg_conn

    app = Flask(__name__)
    app.register_blueprint(routes.internal)
    monkeypatch.setattr(routes, "db_session", _session)
    monkeypatch.setattr(routes.StorageCreator, "get_storage", staticmethod(lambda: MagicMock()))
    monkeypatch.setattr(worker.settings, "INTERNAL_KEY", "k")

    def _upload(full_path, file_data):
        form = {key: str(value) for key, value in file_data.items() if value is not None}
        with app.test_client() as client:
            response = client.post("/api/upload_index", headers={"X-Internal-Key": "k"}, data=form)
        # The worker reads anything but a "skipped" answer as stored; some refusals answer 200.
        assert response.status_code == 200 and response.json == {"status": "ok"}, (response.status_code, response.json)
        return response.json

    monkeypatch.setattr(worker, "upload_index", _upload)


def _an_index_of_another_model(pg_conn, source_id: str, live: int) -> Dict[str, Any]:
    """Mark a source's live index as embedded with an old model, with its totals; returns them."""
    fields = {
        "model": "old-model", "tokens": 7, "chunk_count": live, "byte_size": 9,
        "directory_structure": {"old.md": {"type": "md", "size_bytes": 9, "token_count": 7}},
    }
    SourcesRepository(pg_conn).update(source_id, "dave", fields)
    return fields


def _described(row: Dict[str, Any]) -> Dict[str, Any]:
    return {key: row[key] for key in ("model", "tokens", "chunk_count", "byte_size", "directory_structure")}


def _promote_fails(monkeypatch) -> None:
    def _fails(source_id, staged_id, expected, documents=None, legacy=None):
        raise RuntimeError("deadlock")

    monkeypatch.setattr(worker, "promote_staged_index", _fails)


def _publish_fails_once(monkeypatch) -> Dict[str, int]:
    """Fail the first write of a swapped-in index's model and totals; returns the failure count."""
    real = worker._save_source_sync_state
    failed = {"count": 0}

    def _save(source_id, *args, fields=None, **kwargs):
        if fields and "model" in fields and not failed["count"]:
            failed["count"] += 1
            raise RuntimeError("connection reset")
        return real(source_id, *args, fields=fields, **kwargs)

    monkeypatch.setattr(worker, "_save_source_sync_state", _save)
    return failed


@pytest.fixture
def staged(harness, monkeypatch):
    """The connector harness on a store that stages full rebuilds (pgvector), with the live index seeded."""
    table = SharedTable()
    monkeypatch.setattr(worker.settings, "VECTOR_STORE", "pgvector")

    def _create(store_type, *args, source_id=None, **kwargs):
        return table.view(source_id if source_id is not None else args[0])

    monkeypatch.setattr("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", _create)
    seen: Dict[str, Any] = {"index_ids": []}

    def _embed(docs, folder, source_id, task, index_id=None, **kwargs):
        seen["index_ids"].append(index_id)
        seen["live_during_embed"] = table.texts(source_id)
        target = table.view(index_id or source_id)
        target.delete_index()
        target.add_texts([d.page_content for d in docs], [dict(d.metadata, source_id=str(source_id)) for d in docs])
        return len(docs)

    monkeypatch.setattr(worker, "embed_and_store_documents", _embed)
    upload = worker.upload_index

    def _upload(full_path, file_data):
        seen["live_at_upload"] = table.texts(harness.source_id)
        if seen.get("refuse"):
            return {"status": "skipped", "reason": seen["refuse"]}
        return upload(full_path, file_data)

    monkeypatch.setattr(worker, "upload_index", _upload)
    # The swap writes the catalog through its own session: keep it in the test's transaction.
    monkeypatch.setattr("docsgpt.vectorstore.staged_rebuild.db_session", worker.db_session)
    table.view(harness.source_id).add_texts(["old chunk"], [{"source_id": harness.source_id}])
    harness.table, harness.seen = table, seen
    harness.staging = f"{harness.source_id}:staging"
    return harness


@pytest.mark.unit
class TestStagedFullRebuild:

    def test_the_old_index_answers_until_the_new_one_is_swapped_in(self, staged):
        result = staged.sync()

        assert result["status"] == "complete"
        assert staged.seen["index_ids"] == [staged.staging]
        assert staged.seen["live_during_embed"] == ["old chunk"]
        assert staged.seen["live_at_upload"] == ["old chunk"]
        live = staged.table.texts(staged.source_id)
        assert "old chunk" not in live and len(live) >= 5
        assert staged.table.texts(staged.staging) == []
        assert {row["metadata"]["source_id"] for row in staged.table.rows.values()} == {staged.source_id}

    def test_a_swapped_in_rebuild_writes_its_catalog_rows(self, staged, pg_conn):
        """The swap makes the rebuild's documents the source's catalog (D39)."""
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        result = staged.sync()

        assert result["status"] == "complete"
        rows = SourceDocumentsRepository(pg_conn).list_for_source(staged.source_id)
        assert {row["upstream_id"] for row in rows} == {f"id{i}" for i in range(5)}

    def test_a_rebuild_cut_at_the_token_limit_is_swapped_in_whole(self, staged, monkeypatch):
        each = _file_tokens(staged)
        staged.seen["index_ids"].clear()
        _rebuild_next(staged)
        _sized(staged, 4)
        _limit(monkeypatch, each * 3 + each // 2)
        before = staged.table.texts(staged.source_id)

        result = staged.sync()

        assert result["status"] == "partial" and result["ingest_limit"]["indexed_files"] == 3
        # Built beside the live index, which answered whole until the swap.
        assert staged.seen["index_ids"] == [staged.staging]
        assert staged.seen["live_during_embed"] == before and staged.seen["live_at_upload"] == before
        live = staged.table.texts(staged.source_id)
        assert live and "old chunk" not in live and len(live) < len(before)
        assert not any("Doc 3" in text or "Doc 4" in text for text in live)
        assert staged.table.texts(staged.staging) == []
        assert set(_skipped(staged)) == {"id3", "id4"}

    def test_a_rebuild_that_fits_nothing_leaves_the_live_index(self, staged, monkeypatch):
        from docsgpt.parser.ingest_limits import IngestTooLarge

        each = _file_tokens(staged)
        staged.seen["index_ids"].clear()
        _rebuild_next(staged)
        _sized(staged, 4)
        _limit(monkeypatch, each // 2)
        before = staged.table.texts(staged.source_id)
        manifest = staged.row()["remote_files"]

        with pytest.raises(IngestTooLarge):
            staged.sync()

        assert staged.seen["index_ids"] == []
        assert staged.table.texts(staged.source_id) == before
        assert staged.row()["remote_files"] == manifest and "ingest_limit" not in staged.row()["metadata"]

    def test_a_refused_upload_leaves_no_limit_mark(self, staged, monkeypatch):
        each = _file_tokens(staged)
        _rebuild_next(staged)
        _sized(staged, 4)
        _limit(monkeypatch, each * 3 + each // 2)
        staged.seen["refuse"] = "gone"

        assert staged.sync()["status"] == "skipped"

        assert "ingest_limit" not in staged.row()["metadata"]
        assert "skipped" not in (staged.row()["remote_files"] or {})

    def test_a_settings_change_rebuilds_without_emptying_the_index(self, staged):
        staged.sync()
        before = staged.table.texts(staged.source_id)
        config = {"chunking": {"strategy": "classic_chunk", "max_tokens": 600, "min_tokens": 50}}
        _set_config(staged, config)

        staged.sync(config=config)

        assert staged.seen["index_ids"][-1] == staged.staging
        assert staged.seen["live_during_embed"] == before
        assert staged.table.texts(staged.staging) == []
        assert staged.table.texts(staged.source_id)

    @pytest.mark.parametrize("reason", ["wiki", "gone"])
    def test_a_refused_upload_drops_the_staged_chunks(self, staged, reason):
        staged.seen["refuse"] = reason

        result = staged.sync()

        assert result == {"id": staged.source_id, "status": "skipped", "reason": reason}
        assert staged.table.texts(staged.staging) == []
        if reason == "wiki":
            # The wiki's own pages stay.
            assert staged.table.texts(staged.source_id) == ["old chunk"]

    def test_a_failed_embed_leaves_the_live_index_alone(self, staged, monkeypatch):
        def _embed(docs, folder, source_id, task, index_id=None, **kwargs):
            staged.table.view(index_id).add_texts(["half"], [{}])
            raise RuntimeError("embeddings down")

        monkeypatch.setattr(worker, "embed_and_store_documents", _embed)

        with pytest.raises(RuntimeError, match="embeddings down"):
            staged.sync()

        assert staged.table.texts(staged.source_id) == ["old chunk"]
        # Kept for the next rebuild of the same chunks to resume from.
        assert staged.table.texts(staged.staging) == ["half"]

    def test_a_staging_set_short_of_the_embed_count_is_not_swapped_in(self, staged, monkeypatch, pg_conn):
        from docsgpt.storage.db.repositories.ingest_chunk_progress import IngestChunkProgressRepository
        from docsgpt.vectorstore.base import StagedIndexIncomplete

        def _embed(docs, folder, source_id, task, index_id=None, **kwargs):
            IngestChunkProgressRepository(pg_conn).init_progress(source_id, len(docs) + 1, "att")
            staged.table.view(index_id).add_texts([d.page_content for d in docs], [{} for _ in docs])
            return len(docs) + 1

        monkeypatch.setattr(worker, "embed_and_store_documents", _embed)

        with pytest.raises(StagedIndexIncomplete):
            staged.sync()

        assert staged.table.texts(staged.source_id) == ["old chunk"]
        assert staged.table.texts(staged.staging) == []
        # Nothing resumes from the dropped staging set.
        assert IngestChunkProgressRepository(pg_conn).get_progress(staged.source_id) is None

    @pytest.fixture
    def unlisted(self, staged, monkeypatch):
        """A loader that can't list its selection: only a fingerprint vouches for the index."""
        plain = MagicMock(name="connector")
        plain.connection_id = None
        plain.download_to_directory.side_effect = staged.loader.download_to_directory
        plain.sync_fingerprint.return_value = staged.loader.sync_fingerprint({})
        monkeypatch.setattr(
            worker.ConnectorCreator, "create_connector",
            staticmethod(lambda source_type, session_token=None, connection_id=None: plain),
        )
        return plain

    def test_a_fingerprint_is_stored_only_once_the_new_index_is_swapped_in(self, staged, unlisted, monkeypatch):
        seen = {}

        def _fails(source_id, staged_id, expected, documents=None, legacy=None):
            seen["remote_data"] = SourcesRepository(staged.pg).get(staged.source_id, "dave")["remote_data"]
            raise RuntimeError("deadlock")

        monkeypatch.setattr(worker, "promote_staged_index", _fails)

        with pytest.raises(RuntimeError, match="deadlock"):
            staged.sync()

        # Neither during the swap nor after it failed: the next sync must rebuild.
        assert "sync_fingerprint" not in seen["remote_data"]
        assert "sync_fingerprint" not in staged.row()["remote_data"]
        assert staged.table.texts(staged.source_id) == ["old chunk"]

    def test_a_swapped_in_index_gets_its_fingerprint(self, staged, unlisted):
        staged.sync()

        assert staged.row()["remote_data"]["sync_fingerprint"] == worker._connector_sync_fingerprint(
            unlisted.sync_fingerprint.return_value, None,
        )
        unlisted.download_to_directory.reset_mock()
        assert staged.sync()["status"] == "unchanged"
        unlisted.download_to_directory.assert_not_called()

    @pytest.mark.parametrize("drop", ["tokens", "user"])
    def test_the_api_upload_fails_the_test_when_the_route_rejects_it(self, staged, monkeypatch, drop):
        """A rejected upload changes nothing, which the failed-swap tests would read as the row kept."""
        _upload_through_the_api(staged.pg, monkeypatch)
        form = {"user": "dave", "name": "drive", "tokens": "1", "id": staged.source_id, "type": "connector:file"}
        del form[drop]

        with pytest.raises(AssertionError):
            worker.upload_index("", form)

    def test_a_failed_swap_leaves_the_row_describing_the_live_index(self, staged, monkeypatch):
        _upload_through_the_api(staged.pg, monkeypatch)
        before = _an_index_of_another_model(staged.pg, staged.source_id, live=1)
        _promote_fails(monkeypatch)

        with pytest.raises(RuntimeError, match="deadlock"):
            staged.sync()

        row = staged.row()
        assert staged.table.texts(staged.source_id) == ["old chunk"]
        assert _described(row) == before
        # So a page edit still rebuilds rather than add new-model vectors beside the old ones.
        assert not worker._can_edit_index_in_place(row)

    def test_a_swapped_in_index_gets_its_model_and_totals(self, staged, monkeypatch):
        _upload_through_the_api(staged.pg, monkeypatch)
        _an_index_of_another_model(staged.pg, staged.source_id, live=1)

        assert staged.sync()["status"] == "complete"

        row = staged.row()
        live = staged.table.texts(staged.source_id)
        assert row["model"] == worker.settings.EMBEDDINGS_NAME and worker._can_edit_index_in_place(row)
        assert (row["chunk_count"], row["byte_size"]) == (len(live), sum(len(t.encode()) for t in live))
        assert row["tokens"] > 7 and "old.md" not in row["directory_structure"]

    def test_a_swapped_in_index_left_unrecorded_is_rebuilt_by_the_next_sync(self, staged, monkeypatch):
        """With the old totals on the row and a fingerprint saved, the next sync would find nothing changed."""
        _upload_through_the_api(staged.pg, monkeypatch)
        stale = _an_index_of_another_model(staged.pg, staged.source_id, live=1)
        SourcesRepository(staged.pg).update(staged.source_id, "dave", {"model": worker.settings.EMBEDDINGS_NAME})
        failed = _publish_fails_once(monkeypatch)

        assert staged.sync()["status"] == "complete"

        assert failed["count"] == 1
        assert staged.row()["remote_files"] is None
        assert staged.sync()["status"] == "complete"
        row = staged.row()
        live = staged.table.texts(staged.source_id)
        assert (row["chunk_count"], row["tokens"]) != (stale["chunk_count"], stale["tokens"])
        assert row["chunk_count"] == len(live) and "old.md" not in row["directory_structure"]

    def test_a_store_that_cannot_swap_rebuilds_in_place(self, staged, monkeypatch):
        monkeypatch.setattr(worker.settings, "VECTOR_STORE", "milvus")

        staged.sync()

        assert staged.seen["index_ids"] == [None]
        assert staged.seen["live_during_embed"] == ["old chunk"]
        assert "old chunk" not in staged.table.texts(staged.source_id)


@pytest.fixture
def staged_remote(remote, monkeypatch):
    """The remote harness on a store that stages full rebuilds, with the live index seeded."""
    table = SharedTable()
    monkeypatch.setattr(worker.settings, "VECTOR_STORE", "pgvector")

    def _create(store_type, *args, source_id=None, **kwargs):
        return table.view(source_id if source_id is not None else args[0])

    monkeypatch.setattr("docsgpt.vectorstore.vector_creator.VectorCreator.create_vectorstore", _create)
    seen: Dict[str, Any] = {"index_ids": []}

    def _embed(docs, folder, source_id, task, index_id=None, **kwargs):
        seen["index_ids"].append(index_id)
        seen["live_during_embed"] = table.texts(source_id)
        target = table.view(index_id or source_id)
        target.delete_index()
        target.add_texts([d.page_content for d in docs], [dict(d.metadata) for d in docs])
        return len(docs)

    monkeypatch.setattr(worker, "embed_and_store_documents", _embed)

    def _upload(full_path, file_data):
        seen["live_at_upload"] = table.texts(file_data["id"])
        if seen.get("refuse"):
            return {"status": "skipped", "reason": seen["refuse"]}
        return {"status": "ok"}

    monkeypatch.setattr(worker, "upload_index", _upload)
    source_id = str(remote.row()["id"])
    table.view(source_id).add_texts(["old page"], [{}])
    remote.table, remote.seen, remote.source_id = table, seen, source_id
    remote.staging = f"{source_id}:staging"
    return remote


@pytest.mark.unit
class TestStagedRemoteRebuild:

    def test_the_old_index_answers_until_the_new_one_is_swapped_in(self, staged_remote):
        staged_remote.sync()

        assert staged_remote.seen["index_ids"] == [staged_remote.staging]
        assert staged_remote.seen["live_during_embed"] == ["old page"]
        assert staged_remote.seen["live_at_upload"] == ["old page"]
        live = staged_remote.table.texts(staged_remote.source_id)
        assert "old page" not in live and len(live) == 4
        assert staged_remote.table.texts(staged_remote.staging) == []
        assert staged_remote.row()["remote_files"]["kind"] == "content"

    def test_a_refused_upload_drops_the_staged_chunks(self, staged_remote):
        staged_remote.seen["refuse"] = "wiki"

        staged_remote.sync()

        assert staged_remote.table.texts(staged_remote.source_id) == ["old page"]
        assert staged_remote.table.texts(staged_remote.staging) == []

    def test_a_failed_swap_leaves_the_row_describing_the_live_index(self, staged_remote, monkeypatch):
        _upload_through_the_api(staged_remote.pg, monkeypatch)
        before = _an_index_of_another_model(staged_remote.pg, staged_remote.source_id, live=1)
        _promote_fails(monkeypatch)

        with pytest.raises(RuntimeError, match="deadlock"):
            staged_remote.sync()

        row = staged_remote.row()
        assert staged_remote.table.texts(staged_remote.source_id) == ["old page"]
        assert _described(row) == before
        assert not worker._can_edit_index_in_place(row)

    def test_a_swapped_in_index_gets_its_model_and_totals(self, staged_remote, monkeypatch):
        _upload_through_the_api(staged_remote.pg, monkeypatch)
        _an_index_of_another_model(staged_remote.pg, staged_remote.source_id, live=1)

        staged_remote.sync()

        row = staged_remote.row()
        live = staged_remote.table.texts(staged_remote.source_id)
        assert row["model"] == worker.settings.EMBEDDINGS_NAME and worker._can_edit_index_in_place(row)
        assert (row["chunk_count"], row["byte_size"]) == (len(live), sum(len(t.encode()) for t in live))
        assert row["tokens"] > 7 and set(row["directory_structure"]) == {"guide"}

    def test_a_swapped_in_index_left_unrecorded_gets_no_manifest(self, staged_remote, monkeypatch):
        """A manifest would let the next sync find nothing changed and keep the old chunk count."""
        _upload_through_the_api(staged_remote.pg, monkeypatch)
        _an_index_of_another_model(staged_remote.pg, staged_remote.source_id, live=1)
        SourcesRepository(staged_remote.pg).update(
            staged_remote.source_id, "dave", {"model": worker.settings.EMBEDDINGS_NAME},
        )
        failed = _publish_fails_once(monkeypatch)

        staged_remote.sync()

        assert failed["count"] == 1
        assert staged_remote.row()["remote_files"] is None
        staged_remote.sync()
        row = staged_remote.row()
        assert staged_remote.seen["index_ids"] == [staged_remote.staging, staged_remote.staging]
        assert row["chunk_count"] == len(staged_remote.table.texts(staged_remote.source_id))
        assert row["remote_files"]["kind"] == "content"

    def test_a_first_ingest_is_never_staged(self, staged_remote, task_self, tmp_path):
        worker.remote_worker(
            task_self, "https://x", "crawl", "dave", "crawler", directory=str(tmp_path), operation_mode="upload",
        )
        assert staged_remote.seen["index_ids"] == [None]
