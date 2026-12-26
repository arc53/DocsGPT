"""Every place the worker parses files bills the OCR it makes: to the right person, as the right kind of run."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from docsgpt import worker
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_settings import AvailableModel, ModelCapabilities, ModelProvider
from docsgpt.parser.file import ocr_usage
from docsgpt.parser.schema.base import Document
from docsgpt.quotas.payer import billed_to, billing_to_carry, carried_billing, current_run_billing
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.source_config import SourceConfig
from docsgpt.workspaces.principal import principal_id

TEAM = "22222222-2222-4222-8222-222222222222"
AGENT = "77777777-7777-4777-8777-777777777777"
OCR_OFF = {"parsing": {"ocr": "off"}}


@pytest.fixture
def per_page_model(monkeypatch):
    """An OCR model billed at $0.004 a page."""
    model = AvailableModel(
        id="per-page", provider=ModelProvider.OCR, display_name="Per page", kind="ocr",
        capabilities=ModelCapabilities(cost_per_page=0.004),
    )
    monkeypatch.setitem(ModelRegistry.get_instance().ocr_models, "per-page", model)
    return model


@pytest.fixture
def usage_rows(pg_conn, monkeypatch):
    """Usage rows land in the test's transaction; returns a reader of them."""

    @contextmanager
    def _use_pg_conn():
        yield pg_conn

    monkeypatch.setattr(ocr_usage, "db_session", _use_pg_conn)

    def rows() -> List[dict]:
        result = pg_conn.execute(text(
            "SELECT user_id, source, model_id, cost, billed_pages, run_kind, team_id::text AS team_id "
            "FROM token_usage ORDER BY id"
        ))
        return [dict(row._mapping) for row in result]

    return rows


def _billing_seen(seen: List[Any], result: Any):
    """A stand-in for a parse that notes the billing it runs under and bills one two-page request."""

    def _parse(*args, **kwargs):
        seen.append(current_run_billing())
        ocr_usage.record_ocr_request("per-page", pages=2)
        return result

    return _parse


@pytest.mark.unit
class TestIngestPayer:
    def test_a_persons_source_bills_its_owner(self):
        assert worker._ingest_payer("alice", None) == "alice"

    def test_whoever_started_the_work_pays(self):
        assert worker._ingest_payer("alice", "bob") == "bob"
        assert worker._ingest_payer(principal_id(TEAM), "bob") == "bob"

    def test_a_teams_source_nobody_asked_for_bills_who_added_it(self, patch_worker_db, monkeypatch):
        seen = {}

        def _payer(conn, owner, actor_id, created_by, connection_id):
            seen.update(owner=owner, created_by=created_by, connection_id=connection_id)
            return "carol"

        class _Sources:
            def __init__(self, conn) -> None:
                pass

            def get_any(self, source_id, user_id):
                seen.update(read=(source_id, user_id))
                return {"id": source_id, "created_by": "carol", "connection_id": None}

        monkeypatch.setattr(worker, "_knowledge_payer", _payer)
        monkeypatch.setattr(worker, "SourcesRepository", _Sources)

        assert worker._ingest_payer(principal_id(TEAM), None, "s-1", "conn-9") == "carol"
        assert seen == {
            "read": ("s-1", principal_id(TEAM)), "owner": principal_id(TEAM), "created_by": "carol",
            # A new source has no row to name its connection; the request's does.
            "connection_id": "conn-9",
        }

    def test_a_principal_is_never_the_payer_when_the_lookup_fails(self, monkeypatch):
        @contextmanager
        def _down():
            raise RuntimeError("database is down")
            yield  # pragma: no cover

        monkeypatch.setattr(worker, "db_readonly", _down)
        assert worker._ingest_payer(principal_id(TEAM), None, "s-1") is None


@pytest.mark.unit
class TestOcrBilled:
    def test_the_block_is_a_knowledge_run_in_the_owners_workspace(self):
        with worker._ocr_billed(principal_id(TEAM), "bob", "source-1") as tally:
            run = current_run_billing()
            assert (run.payer, run.kind, run.team_id) == ("bob", "knowledge", TEAM)
            assert ocr_usage.current_tally() is tally and tally.source_id == "source-1"
        assert current_run_billing() is None and ocr_usage.current_tally() is None

    def test_a_personal_source_is_personal_spend(self):
        with worker._ocr_billed("alice", None, "source-1"):
            run = current_run_billing()
            assert (run.payer, run.kind, run.team_id) == ("alice", "knowledge", None)

    @pytest.mark.parametrize("config", [OCR_OFF, SourceConfig.model_validate(OCR_OFF)])
    def test_a_source_with_ocr_off_is_read_without_it(self, config):
        with worker._ocr_billed("alice", None, "source-1", config=config) as tally:
            assert ocr_usage.ocr_is_off() is True
            # Still a billed block with its tally: the files left out are counted on it.
            assert current_run_billing().payer == "alice" and ocr_usage.current_tally() is tally
        assert ocr_usage.ocr_is_off() is False

    @pytest.mark.parametrize("config", [None, {}, {"parsing": {"ocr": "auto"}}, SourceConfig(), "off"])
    def test_any_other_source_is_read_with_it(self, config):
        with worker._ocr_billed("alice", None, "source-1", config=config):
            assert ocr_usage.ocr_is_off() is False

    def test_off_holds_for_a_stored_config_whose_other_sections_no_longer_validate(self):
        """Reading such a row falls back to the defaults; the owner's "no OCR" must not fall back to OCR."""
        stale = {**OCR_OFF, "retrieval": {"a_field_since_removed": 1}}
        assert SourceConfig.parse(stale).parsing.ocr == "auto"
        assert worker._ocr_off(stale) is True


@pytest.mark.unit
class TestSaveSourceOcr:
    def test_a_runs_ocr_is_added_to_the_sources_totals(self, pg_conn, patch_worker_db):
        src = SourcesRepository(pg_conn).create("scans", user_id="alice", metadata={"estimate": {"tokens": 5}})
        tally = ocr_usage.OcrTally()
        tally.add(pages=30, prompt_tokens=0, generated_tokens=0, cost_usd=0.12)

        worker._save_source_ocr(str(src["id"]), "alice", tally)
        worker._save_source_ocr(str(src["id"]), "alice", tally)

        metadata = SourcesRepository(pg_conn).get(str(src["id"]), "alice")["metadata"]
        assert (metadata["ocr"]["pages"], metadata["ocr"]["period_pages"]) == (30, 60)
        assert metadata["ocr"]["period_cost_usd"] == pytest.approx(0.24)
        # The other keys of the metadata are left alone.
        assert metadata["estimate"] == {"tokens": 5}

    def test_the_totals_are_read_and_written_holding_the_rows_lock(self, pg_conn, patch_worker_db, monkeypatch):
        """A sync and a re-ingest ending together must each add to the total, not overwrite the other's."""
        src = SourcesRepository(pg_conn).create("scans", user_id="alice")
        locked = []
        real = SourcesRepository.get_for_update

        def _locking(repo, source_id, user_id=None):
            locked.append((str(source_id), user_id))
            return real(repo, source_id, user_id)

        monkeypatch.setattr(SourcesRepository, "get_for_update", _locking)
        tally = ocr_usage.OcrTally()
        tally.add(pages=3, prompt_tokens=0, generated_tokens=0, cost_usd=0.012)

        worker._save_source_ocr(str(src["id"]), "alice", tally)

        assert locked == [(str(src["id"]), "alice")]
        assert SourcesRepository(pg_conn).get(str(src["id"]), "alice")["metadata"]["ocr"]["period_pages"] == 3

    def test_another_owners_source_is_left_alone(self, pg_conn, patch_worker_db):
        src = SourcesRepository(pg_conn).create("scans", user_id="alice")
        tally = ocr_usage.OcrTally()
        tally.add(pages=3, prompt_tokens=0, generated_tokens=0, cost_usd=0.012)

        worker._save_source_ocr(str(src["id"]), "mallory", tally)

        assert "ocr" not in SourcesRepository(pg_conn).get(str(src["id"]), "alice")["metadata"]

    def test_a_run_that_billed_nothing_changes_nothing(self, pg_conn, patch_worker_db):
        src = SourcesRepository(pg_conn).create("text only", user_id="alice")
        worker._save_source_ocr(str(src["id"]), "alice", ocr_usage.OcrTally())
        worker._save_source_ocr(str(src["id"]), "alice", None)
        assert "ocr" not in SourcesRepository(pg_conn).get(str(src["id"]), "alice")["metadata"]

    def test_a_source_that_is_gone_is_no_error(self, patch_worker_db):
        tally = ocr_usage.OcrTally()
        tally.add(pages=1, prompt_tokens=0, generated_tokens=0, cost_usd=0.004)
        worker._save_source_ocr("33333333-3333-4333-8333-333333333333", "alice", tally)


@pytest.mark.unit
class TestUploadIngest:
    @pytest.fixture
    def reader(self, monkeypatch):
        storage = MagicMock(name="storage")
        storage.is_directory.return_value = False
        storage.get_file.return_value = MagicMock(read=lambda: b"x")
        monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
        reader = MagicMock(name="reader")
        reader.input_files = ["a.pdf"]
        reader.directory_structure = {}
        monkeypatch.setattr(worker, "SimpleDirectoryReader", lambda *a, **k: reader)
        monkeypatch.setattr(worker, "embed_and_store_documents", lambda *a, **k: None)
        monkeypatch.setattr(worker, "assert_index_complete", lambda *a, **k: None)
        return reader

    def test_an_uploads_ocr_bills_the_uploader_and_lands_on_the_new_source(
        self, pg_conn, patch_worker_db, task_self, reader, per_page_model, usage_rows, monkeypatch,
    ):
        seen: List[Any] = []
        docs = [Document(text="scanned", extra_info={"file_path": "a.pdf"}, doc_id="d1")]
        reader.load_data.side_effect = _billing_seen(seen, docs)

        def _create(full_path, file_data):
            SourcesRepository(pg_conn).create(file_data["name"], source_id=file_data["id"], user_id="bob")

        monkeypatch.setattr(worker, "upload_index", _create)
        source_id = "44444444-4444-4444-8444-444444444444"

        worker.ingest_worker(
            task_self, "inputs", [".pdf"], "job", "inputs/bob/job/a.pdf", "a.pdf", "bob", source_id=source_id,
        )

        (run,) = seen
        assert (run.payer, run.kind, run.team_id) == ("bob", "knowledge", None)
        (row,) = usage_rows()
        assert (row["user_id"], row["source"], row["billed_pages"], row["run_kind"]) == ("bob", "ocr", 2, "knowledge")
        ocr = SourcesRepository(pg_conn).get(source_id, "bob")["metadata"]["ocr"]
        assert (ocr["pages"], ocr["cost_usd"]) == (2, 0.008)


    def test_a_file_whose_ocr_was_refused_is_marked_and_read_again_by_a_reingest(
        self, pg_conn, patch_worker_db, task_self, reader, monkeypatch,
    ):
        """An uploader out of allowance: the scan is left out, the mixed file keeps its text layer, both wait."""
        docs = [Document(
            text="its text layer", doc_id="d1",
            extra_info={
                "source": "mixed.pdf", "file_path": "mixed.pdf", "ocr_refused": "budget", "ocr_pages_refused": 2,
            },
        )]
        stored = {}

        def _load(*args, **kwargs):
            # As the reader does for each file it reads without the OCR it needs.
            ocr_usage.note_refused_file("budget")
            ocr_usage.note_refused_file("budget")
            return docs

        reader.load_data.side_effect = _load
        reader.failed_files = []
        # What the read left out and what it kept (``_ocr_refused_files`` has its own tests).
        monkeypatch.setattr(
            worker, "_ocr_refused_files",
            lambda reader, docs, base_dir: ({"scan.pdf": "budget"}, {"mixed.pdf": "budget"}),
        )
        reader.directory_structure = {
            "scan.pdf": {"type": "application/pdf", "size_bytes": 9, "sha256": "aa"},
            "mixed.pdf": {"type": "application/pdf", "size_bytes": 9, "sha256": "bb"},
            "plain.pdf": {"type": "application/pdf", "size_bytes": 9, "sha256": "cc"},
        }

        def _create(full_path, file_data):
            import json

            stored["structure"] = json.loads(file_data["directory_structure"])
            SourcesRepository(pg_conn).create(file_data["name"], source_id=file_data["id"], user_id="bob")

        monkeypatch.setattr(worker, "upload_index", _create)
        source_id = "44444444-4444-4444-8444-444444444445"

        worker.ingest_worker(
            task_self, "inputs", [".pdf"], "job", "inputs/bob/job/a.pdf", "a.pdf", "bob", source_id=source_id,
        )

        # Stored without a hash, a reingest counts them as edited and reads them again.
        assert "sha256" not in stored["structure"]["scan.pdf"] and "sha256" not in stored["structure"]["mixed.pdf"]
        assert stored["structure"]["plain.pdf"]["sha256"] == "cc"
        skipped = SourcesRepository(pg_conn).get(source_id, "bob")["metadata"]["ocr_skipped"]
        assert (skipped["reason"], skipped["files"]) == ("budget", 2) and skipped["since"]

    def test_an_upload_with_ocr_off_is_read_without_it_and_its_scans_wait_for_it(
        self, pg_conn, patch_worker_db, task_self, reader, monkeypatch,
    ):
        """The upload form's switch: no OCR, the scans counted on the source, nobody notified of their own choice."""
        from docsgpt.parser import sync_health

        notices: List[Any] = []
        monkeypatch.setattr(sync_health, "send_notice", notices.append)
        seen: List[bool] = []
        stored = {}

        def _load(*args, **kwargs):
            seen.append(ocr_usage.ocr_is_off())
            # As the reader does for an image it leaves out with OCR off.
            ocr_usage.note_refused_file("off")
            return [Document(text="typed text", extra_info={"source": "plain.pdf"}, doc_id="d1")]

        reader.load_data.side_effect = _load
        reader.failed_files = []
        monkeypatch.setattr(worker, "_ocr_refused_files", lambda reader, docs, base_dir: ({"scan.png": "off"}, {}))
        reader.directory_structure = {
            "scan.png": {"type": "image/png", "size_bytes": 9, "sha256": "aa"},
            "plain.pdf": {"type": "application/pdf", "size_bytes": 9, "sha256": "cc"},
        }

        def _create(full_path, file_data):
            import json

            stored["structure"] = json.loads(file_data["directory_structure"])
            stored["config"] = json.loads(file_data["config"])
            SourcesRepository(pg_conn).create(file_data["name"], source_id=file_data["id"], user_id="bob")

        monkeypatch.setattr(worker, "upload_index", _create)
        source_id = "44444444-4444-4444-8444-444444444446"

        worker.ingest_worker(
            task_self, "inputs", [".pdf"], "job", "inputs/bob/job/a.pdf", "a.pdf", "bob", source_id=source_id,
            config=OCR_OFF,
        )

        assert seen == [True] and stored["config"] == OCR_OFF
        # Without a hash, the reingest that follows turning OCR back on reads it, and only it.
        assert "sha256" not in stored["structure"]["scan.png"] and stored["structure"]["plain.pdf"]["sha256"] == "cc"
        skipped = SourcesRepository(pg_conn).get(source_id, "bob")["metadata"]["ocr_skipped"]
        assert (skipped["reason"], skipped["files"]) == ("off", 1)
        assert notices == []


@pytest.mark.unit
class TestOcrSkippedOnTheSource:
    def _skips(self, **reasons):
        from docsgpt.parser import incremental

        return {
            file_id: incremental.SkippedFile(id=file_id, path=f"{file_id}.pdf", version="v1", reason=reason)
            for file_id, reason in reasons.items()
        }

    def test_the_state_counts_the_files_waiting_for_ocr(self):
        skips = self._skips(a="ocr_budget", b="no_payer", c="over_limit")
        assert worker._ocr_skipped_state(skips) == {"reason": "budget", "files": 2}
        assert worker._ocr_skipped_state(self._skips(b="no_payer")) == {"reason": "no_payer", "files": 1}
        assert worker._ocr_skipped_state(self._skips(c="over_limit")) is None
        assert worker._ocr_skipped_fields({"reason": "budget", "files": 2, "since": "x"}) == {
            "ocr_skipped": {"reason": "budget", "files": 2},
        }
        assert worker._ocr_skipped_fields(None) == {}

    def test_it_is_written_kept_since_and_cleared(self, pg_conn, patch_worker_db):
        src = SourcesRepository(pg_conn).create("scans", user_id="alice", metadata={"estimate": {"tokens": 5}})
        source_id = str(src["id"])

        worker._save_ocr_skipped(source_id, "alice", {"reason": "budget", "files": 3})
        first = SourcesRepository(pg_conn).get(source_id, "alice")["metadata"]["ocr_skipped"]
        assert (first["reason"], first["files"]) == ("budget", 3) and first["since"]

        # It goes on, with fewer files: since when it started is kept.
        worker._save_ocr_skipped(source_id, "alice", {"reason": "budget", "files": 1})
        second = SourcesRepository(pg_conn).get(source_id, "alice")["metadata"]["ocr_skipped"]
        assert second["files"] == 1 and second["since"] == first["since"]

        # Another reason is another state.
        pg_conn.execute(text(
            "UPDATE sources SET metadata = jsonb_set(metadata, '{ocr_skipped,since}', '\"2020-01-01\"') "
            "WHERE id = CAST(:id AS uuid)"
        ), {"id": source_id})
        worker._save_ocr_skipped(source_id, "alice", {"reason": "no_payer", "files": 1})
        third = SourcesRepository(pg_conn).get(source_id, "alice")["metadata"]["ocr_skipped"]
        assert third["reason"] == "no_payer" and third["since"] != "2020-01-01"

        worker._save_ocr_skipped(source_id, "alice", None)
        metadata = SourcesRepository(pg_conn).get(source_id, "alice")["metadata"]
        assert "ocr_skipped" not in metadata and metadata["estimate"] == {"tokens": 5}

    @pytest.mark.parametrize("save, state", [
        (worker._save_ocr_skipped, {"reason": "budget", "files": 3}),
        (worker._save_ingest_limit, {"state": "partial", "indexed_files": 1, "total_files": 2, "limit": 10}),
    ])
    def test_a_state_that_did_not_commit_is_not_announced(self, pg_conn, monkeypatch, save, state):
        """The notice is built inside the transaction; a commit that fails must not leave it to be sent."""
        from contextlib import contextmanager

        from docsgpt.parser import sync_health

        src = SourcesRepository(pg_conn).create("scans", user_id="alice")
        sent: List[Any] = []
        monkeypatch.setattr(sync_health, "send_notice", sent.append)

        @contextmanager
        def _commit_fails():
            yield pg_conn
            raise RuntimeError("the connection dropped at commit")

        monkeypatch.setattr(worker, "db_session", _commit_fails)

        save(str(src["id"]), "alice", state)

        assert sent == []

    def test_another_owners_source_and_a_missing_one_are_left_alone(self, pg_conn, patch_worker_db):
        src = SourcesRepository(pg_conn).create("scans", user_id="alice")
        worker._save_ocr_skipped(str(src["id"]), "mallory", {"reason": "budget", "files": 3})
        worker._save_ocr_skipped("33333333-3333-4333-8333-333333333333", "alice", {"reason": "budget", "files": 3})
        assert "ocr_skipped" not in SourcesRepository(pg_conn).get(str(src["id"]), "alice")["metadata"]

    def test_the_files_a_read_handled_without_ocr(self, tmp_path):
        reader = SimpleNamespace(ocr_refused={str((tmp_path / "Docs" / "scan.pdf").resolve()): "budget"})
        docs = [
            Document(text="t", extra_info={"source": "Docs/mixed.pdf", "ocr_refused": "no_payer"}),
            Document(text="t", extra_info={"source": "Docs/whole.pdf"}),
        ]
        left_out, kept = worker._ocr_refused_files(reader, docs, str(tmp_path))
        assert left_out == {"Docs/scan.pdf": "budget"} and kept == {"Docs/mixed.pdf": "no_payer"}
        assert worker._ocr_refused_files(None, [], str(tmp_path)) == ({}, {})
        assert worker._ocr_refused_files(MagicMock(), [], str(tmp_path)) == ({}, {})

    def test_a_tally_counts_the_files_and_prefers_the_allowance_as_the_reason(self):
        with ocr_usage.tallied("source-1") as tally:
            assert tally.refused() is None
            ocr_usage.note_refused_file("no_payer")
            ocr_usage.note_refused_file("budget")
            ocr_usage.note_refused_file("no_payer")
            ocr_usage.note_refused_file(None)
        assert tally.refused() == {"reason": "budget", "files": 3}
        # Nothing to count outside a run.
        ocr_usage.note_refused_file("budget")


@pytest.mark.unit
class TestOcrRun:
    def test_an_ingests_ocr_is_held_to_its_payers_limits(self, monkeypatch):
        started = []
        limits = object()

        def _start(payer, **kwargs):
            started.append((payer, kwargs))
            return limits

        monkeypatch.setattr(worker.RunLimits, "start", staticmethod(_start))

        with worker._ocr_billed(principal_id(TEAM), "bob", "source-1"):
            run = current_run_billing()

        assert started == [("bob", {"bucket": "direct", "kind": "knowledge"})]
        assert run.limits is limits and run.payer == "bob"

    def test_limits_resolved_already_are_not_resolved_again(self, monkeypatch):
        monkeypatch.setattr(
            worker.RunLimits, "start", staticmethod(lambda *a, **k: pytest.fail("resolved a second time")),
        )
        resolved = worker._OcrRun(payer="bob", limits="the limits")

        with worker._ocr_billed("alice", None, "source-1", run=resolved):
            run = current_run_billing()

        assert (run.payer, run.limits, run.kind) == ("bob", "the limits", "knowledge")

    def test_a_source_nobody_pays_for_has_billing_without_a_payer(self, monkeypatch):
        monkeypatch.setattr(worker, "_ingest_payer", lambda *args, **kwargs: None)
        with worker._ocr_billed(principal_id(TEAM), None, "source-1"):
            run = current_run_billing()
        # Billing with no payer, not no billing: a hosted OCR engine is refused for it.
        assert run is not None and run.payer is None and run.limits is None

    def test_asking_whether_ocr_may_run_sends_nothing(self, monkeypatch):
        monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: False)
        assert worker._ocr_refused_now("alice", worker._OcrRun(payer="alice", limits=None)) is None
        refusal = worker._ocr_refused_now(principal_id(TEAM), worker._OcrRun(payer=None, limits=None))
        assert refusal.reason == "no_payer"


@pytest.mark.unit
class TestRemoteIngest:
    def test_a_loader_that_parses_files_is_billed_to_the_owner(
        self, tmp_path, task_self, remote_pipeline, per_page_model, usage_rows,
    ):
        seen: List[Any] = []
        docs = remote_pipeline.loader.load_data.return_value
        remote_pipeline.loader.load_data.side_effect = _billing_seen(seen, docs)

        worker.remote_worker(
            task_self, {"bucket": "scans"}, "bucket", "bob", "s3",
            directory=str(tmp_path / "temp"), operation_mode="upload",
        )

        (run,) = seen
        assert (run.payer, run.kind) == ("bob", "knowledge")
        assert [(row["user_id"], row["billed_pages"]) for row in usage_rows()] == [("bob", 2)]

    @pytest.mark.parametrize("config, off", [(OCR_OFF, True), (None, False)])
    def test_a_loader_that_parses_files_reads_them_as_the_source_says(
        self, tmp_path, task_self, remote_pipeline, config, off,
    ):
        seen: List[bool] = []
        docs = remote_pipeline.loader.load_data.return_value

        def _load(*args, **kwargs):
            seen.append(ocr_usage.ocr_is_off())
            return docs

        remote_pipeline.loader.load_data.side_effect = _load

        worker.remote_worker(
            task_self, {"bucket": "scans"}, "bucket", "bob", "s3",
            directory=str(tmp_path / "temp"), operation_mode="upload", config=config,
        )

        assert seen == [off]

    def test_a_sync_adds_to_the_sources_totals(
        self, pg_conn, patch_worker_db, tmp_path, task_self, remote_pipeline, per_page_model, usage_rows,
    ):
        src = SourcesRepository(pg_conn).create("bucket", user_id="bob", type="s3", sync_frequency="daily")
        docs = remote_pipeline.loader.load_data.return_value
        remote_pipeline.loader.load_data.side_effect = _billing_seen([], docs)

        worker.remote_worker(
            task_self, {"bucket": "scans"}, "bucket", "bob", "s3",
            directory=str(tmp_path / "temp"), operation_mode="sync", doc_id=str(src["id"]),
        )

        assert SourcesRepository(pg_conn).get(str(src["id"]), "bob")["metadata"]["ocr"]["period_pages"] == 2


    def test_a_sync_that_fails_while_loading_still_adds_what_it_spent(
        self, pg_conn, patch_worker_db, tmp_path, task_self, remote_pipeline, per_page_model, usage_rows,
    ):
        src = SourcesRepository(pg_conn).create("bucket", user_id="bob", type="s3", sync_frequency="daily")

        def _load_then_fail(loader_input):
            ocr_usage.record_ocr_request("per-page", pages=2)
            raise RuntimeError("the bucket stopped answering")

        remote_pipeline.loader.load_data.side_effect = _load_then_fail

        with pytest.raises(RuntimeError, match="stopped answering"):
            worker.remote_worker(
                task_self, {"bucket": "scans"}, "bucket", "bob", "s3",
                directory=str(tmp_path / "temp"), operation_mode="sync", doc_id=str(src["id"]),
            )

        assert [row["billed_pages"] for row in usage_rows()] == [2]
        assert SourcesRepository(pg_conn).get(str(src["id"]), "bob")["metadata"]["ocr"]["period_pages"] == 2


@pytest.mark.unit
class TestAttachment:
    def test_a_scanned_attachment_is_billed_to_its_uploader_as_chat(
        self, pg_conn, patch_worker_db, task_self, monkeypatch, per_page_model, usage_rows,
    ):
        seen: List[Any] = []
        document = Document(text="scanned text", extra_info={"ocr_pages": 2})
        storage = MagicMock(name="storage")
        storage.process_file.side_effect = _billing_seen(seen, document)
        monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
        monkeypatch.setattr(
            worker, "get_default_file_extractor", lambda ocr_enabled=False, pdf_text_fast_path=False: {},
        )

        worker.attachment_worker(
            task_self,
            {"filename": "scan.pdf", "attachment_id": "507f1f77bcf86cd799439011", "path": "uploads/u/scan.pdf"},
            "user1",
        )

        (run,) = seen
        assert (run.payer, run.kind, run.team_id) == ("user1", "chat", None)
        (row,) = usage_rows()
        assert (row["user_id"], row["run_kind"], row["billed_pages"]) == ("user1", "chat", 2)
        assert current_run_billing() is None

    def test_a_sources_ocr_switch_is_not_an_attachments(self):
        """An attachment (and ``read_document``) belongs to a chat, not a source: nothing turns its OCR off."""
        with worker._chat_ocr_billed("user1"):
            assert ocr_usage.ocr_is_off() is False and ocr_usage.ocr_refusal() is None


@pytest.fixture
def chat_limits(monkeypatch):
    """Records the limits each chat-side parse resolves; ``spent`` makes them refuse."""
    seen: List[Any] = []

    class _Limits:
        reached = None

        def __init__(self, payer, kwargs) -> None:
            self.payer, self.kwargs = payer, kwargs

        def check_call(self) -> None:
            if seen_state["spent"]:
                from docsgpt.quotas.run_limits import RunLimitReached

                self.reached = self.reached or RunLimitReached(MagicMock(message="Usage quota reached."))
                raise self.reached

    seen_state = {"spent": False}

    def _start(payer, **kwargs):
        seen.append((payer, kwargs))
        return _Limits(payer, kwargs) if payer else None

    monkeypatch.setattr(worker.RunLimits, "start", staticmethod(_start))
    # A hosted engine, whose requests somebody pays for (the default engine is local, and free).
    monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: False)
    return SimpleNamespace(started=seen, state=seen_state)


@pytest.mark.unit
class TestAttachmentAllowance:
    def _worker(self, monkeypatch, parse) -> MagicMock:
        storage = MagicMock(name="storage")
        storage.process_file.side_effect = parse
        monkeypatch.setattr(worker.StorageCreator, "get_storage", lambda: storage)
        monkeypatch.setattr(
            worker, "get_default_file_extractor", lambda ocr_enabled=False, pdf_text_fast_path=False: {},
        )
        return storage

    def _run(self, task_self, **file_info):
        return worker.attachment_worker(
            task_self,
            {"filename": "scan.pdf", "attachment_id": "507f1f77bcf86cd799439011", "path": "uploads/u/scan.pdf",
             **file_info},
            "user1",
        )

    def test_the_parse_is_held_to_the_uploaders_limits(self, pg_conn, patch_worker_db, task_self, monkeypatch,
                                                       chat_limits):
        seen: List[Any] = []

        def _parse(*args, **kwargs):
            seen.append(current_run_billing())
            return Document(text="text", extra_info={})

        self._worker(monkeypatch, _parse)

        events = []
        monkeypatch.setattr(
            worker, "publish_user_event", lambda user, kind, payload, **kwargs: events.append((kind, payload)),
        )

        self._run(task_self)

        assert chat_limits.started == [("user1", {"bucket": "direct", "outside": False, "kind": "chat"})]
        (run,) = seen
        assert (run.payer, run.kind) == ("user1", "chat") and run.limits is not None
        # A file read whole says nothing of OCR.
        (completed,) = [payload for kind, payload in events if kind == "attachment.completed"]
        assert "ocr_refused" not in completed

    def test_a_scan_whose_ocr_is_refused_is_kept_for_native_reading(self, pg_conn, patch_worker_db, task_self,
                                                                    monkeypatch, chat_limits):
        chat_limits.state["spent"] = True

        def _parse(*args, **kwargs):
            ocr_usage.check_ocr_allowed()
            raise AssertionError("OCR ran for a payer at the limit")

        self._worker(monkeypatch, _parse)
        stored = {}
        monkeypatch.setattr(worker, "_upsert_attachment_row", lambda *args, **kwargs: stored.update(kwargs))
        events = []
        monkeypatch.setattr(
            worker, "publish_user_event", lambda user, kind, payload, **kwargs: events.append((kind, payload)),
        )

        result = self._run(task_self)

        assert stored["content"] == "" and stored["metadata"]["ocr_refused"] == "budget"
        extraction = stored["metadata"]["extraction"]
        assert extraction["status"] == "no_text" and "OCR was not run" in extraction["reason"]
        # The chip is told why, in the event and in the task's result.
        (completed,) = [payload for kind, payload in events if kind == "attachment.completed"]
        assert completed["ocr_refused"] == "budget" and completed["extraction_status"] == "no_text"
        assert result["metadata"]["ocr_refused"] == "budget"

    def test_a_file_that_kept_its_text_layer_is_stored_and_marked(self, pg_conn, patch_worker_db, task_self,
                                                                  monkeypatch, chat_limits):
        document = Document(text="the text layer", extra_info={"ocr_refused": "budget", "ocr_pages_refused": 3})
        self._worker(monkeypatch, lambda *args, **kwargs: document)
        stored = {}
        monkeypatch.setattr(worker, "_upsert_attachment_row", lambda *args, **kwargs: stored.update(kwargs))

        self._run(task_self)

        assert stored["content"] == "the text layer"
        assert (stored["metadata"]["ocr_refused"], stored["metadata"]["ocr_pages_refused"]) == ("budget", 3)

    def test_an_attachment_bills_as_the_stream_it_came_with(self, pg_conn, patch_worker_db, task_self,
                                                            monkeypatch, chat_limits):
        """``/v1`` sends the billing its stream will open: same payer, same kind, same workspace."""
        seen: List[Any] = []
        monkeypatch.setattr(worker, "payer_for", lambda *a, **k: pytest.fail("the uploader was asked instead"))
        self._worker(monkeypatch, lambda *a, **k: seen.append(current_run_billing()) or Document(text="t"))

        self._run(
            task_self, agent_id="agent-7", billing={"payer": "publisher", "kind": "published", "team_id": TEAM},
        )

        assert (seen[0].payer, seen[0].kind, seen[0].team_id) == ("publisher", "published", TEAM)
        assert chat_limits.started == [("publisher", {"bucket": "direct", "outside": True, "kind": "published"})]

    def test_an_attachment_sent_through_an_agent_is_held_to_its_token_limit(
        self, pg_conn, patch_worker_db, task_self, monkeypatch, chat_limits,
    ):
        self._worker(monkeypatch, lambda *a, **k: Document(text="t"))

        self._run(task_self, agent_id=AGENT, billing={"payer": "publisher", "kind": "published", "team_id": TEAM})

        assert chat_limits.started == [
            ("publisher", {"bucket": "direct", "outside": True, "kind": "published", "agent_id": AGENT}),
        ]

    def test_an_attachment_keeps_the_request_id_its_stream_carried(self, pg_conn, patch_worker_db, task_self,
                                                                    monkeypatch, chat_limits):
        """Its OCR rows are then found by the request that sent the file; without one it gets an id of its own."""
        seen: List[Any] = []
        self._worker(monkeypatch, lambda *a, **k: seen.append(current_run_billing()) or Document(text="t"))

        self._run(task_self, billing={"payer": "alice", "kind": "chat", "team_id": None, "request_id": "req-42"})
        self._run(task_self, billing={"payer": "alice", "kind": "chat", "team_id": None})

        assert seen[0].request_id == "req-42"
        assert seen[1].request_id and seen[1].request_id != "req-42"

    def test_a_carried_kind_is_used_as_it_is(self, pg_conn, patch_worker_db, task_self, monkeypatch, chat_limits):
        seen: List[Any] = []
        self._worker(monkeypatch, lambda *a, **k: seen.append(current_run_billing()) or Document(text="t"))

        self._run(task_self, billing={"payer": "alice", "kind": "chat", "team_id": None})

        assert (seen[0].payer, seen[0].kind) == ("alice", "chat")
        assert chat_limits.started == [("alice", {"bucket": "direct", "outside": False, "kind": "chat"})]

    def test_an_agent_alone_names_its_published_access_payer(self, pg_conn, patch_worker_db, task_self,
                                                             monkeypatch, chat_limits):
        """A task queued with the agent but no billing: outside traffic on that agent, as its stream is."""
        seen: List[Any] = []
        asked = []

        def _payer_and_team(agent_id=None, api_key=None):
            asked.append(agent_id)
            return "publisher", TEAM

        monkeypatch.setattr(worker, "agent_payer_and_team", _payer_and_team)
        self._worker(monkeypatch, lambda *a, **k: seen.append(current_run_billing()) or Document(text="t"))

        self._run(task_self, agent_id="agent-7")

        assert asked == ["agent-7"]
        assert (seen[0].payer, seen[0].kind, seen[0].team_id) == ("publisher", "published", TEAM)

    def test_an_agent_with_nobody_to_pay_gets_no_hosted_ocr(self, pg_conn, patch_worker_db, task_self, monkeypatch,
                                                            chat_limits):
        monkeypatch.setattr(worker, "agent_payer_and_team", lambda agent_id=None, api_key=None: (None, TEAM))
        monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: False)
        refusals = []

        def _parse(*args, **kwargs):
            refusals.append(ocr_usage.ocr_refusal())
            raise refusals[-1].error()

        self._worker(monkeypatch, _parse)
        stored = {}
        monkeypatch.setattr(worker, "_upsert_attachment_row", lambda *args, **kwargs: stored.update(kwargs))

        self._run(task_self, agent_id="agent-7")

        assert refusals[0].reason == "no_payer" and stored["metadata"]["ocr_refused"] == "no_payer"

    def test_an_earlier_parse_made_without_ocr_is_not_reused(self, monkeypatch):
        class _Repo:
            def __init__(self, conn) -> None:
                pass

            def find_by_hash(self, user, content_hash, **kwargs):
                return {"id": "row-1", "content": "text layer", "metadata": {"ocr_refused": "budget"}}

        @contextmanager
        def _conn():
            yield object()

        monkeypatch.setattr(worker, "db_readonly", _conn)
        monkeypatch.setattr(worker, "AttachmentsRepository", _Repo)

        assert worker._find_reusable_parse("user1", "abc", "att-2") is None


@pytest.mark.unit
class TestCarriedBilling:
    def test_a_runs_billing_round_trips_as_plain_values(self):
        with billed_to("alice", "req-1", kind="schedule", team_id=TEAM, limits=object()):
            carried = billing_to_carry()
        assert carried == {"payer": "alice", "kind": "schedule", "team_id": TEAM, "request_id": "req-1"}
        restored = carried_billing(carried)
        assert (restored.payer, restored.kind, restored.team_id, restored.request_id) == (
            "alice", "schedule", TEAM, "req-1",
        )
        assert restored.limits is None

    def test_the_agent_whose_token_limit_holds_the_run_is_carried(self):
        """A queued parse is held to that limit as the run's own model calls are."""
        from docsgpt.quotas.payer import carried_agent_id
        from docsgpt.quotas.run_limits import RunLimits, _AgentTokenLimit

        limits = RunLimits("alice", agent=_AgentTokenLimit(AGENT, "a-secret-key", 1000))
        with billed_to("alice", "req-1", kind="chat", limits=limits):
            carried = billing_to_carry()
        assert carried["agent_id"] == AGENT and "a-secret-key" not in str(carried)
        assert carried_agent_id(carried) == AGENT
        # Only an agent id is ever read back, never something else in its place.
        assert carried_agent_id({**carried, "agent_id": "not-an-id"}) is None
        assert carried_agent_id(None) is None
        # A limit known only by its key carries nothing: the key is a secret.
        with billed_to("alice", kind="chat", limits=RunLimits("alice", agent=_AgentTokenLimit(None, "k", 10))):
            assert "agent_id" not in billing_to_carry()

    def test_outside_a_run_nothing_is_carried(self):
        assert billing_to_carry() is None and carried_billing(None) is None and carried_billing({}) is None

    def test_a_run_nobody_pays_for_stays_one(self):
        with billed_to(None, kind="published"):
            carried = billing_to_carry()
        restored = carried_billing(carried)
        assert restored is not None and restored.payer is None and restored.kind == "published"

    def test_a_principal_is_never_restored_as_a_payer(self):
        restored = carried_billing({"payer": principal_id(TEAM), "kind": "chat", "request_id": "r"})
        assert restored.payer is None

    def test_an_unknown_kind_is_dropped(self):
        assert carried_billing({"payer": "alice", "kind": "made-up"}).kind is None


@pytest.mark.unit
class TestParseDocument:
    @pytest.fixture
    def artifact(self, monkeypatch):
        class _Repo:
            def __init__(self, conn) -> None:
                pass

            def get_artifact_in_parent(self, artifact_id, **parent):
                return {"id": artifact_id, "current_version": 1, "title": "scan.pdf"}

            def get_version(self, artifact_id, version):
                return {"filename": "scan.pdf", "storage_path": "inputs/u/artifacts/x.pdf"}

        @contextmanager
        def _conn():
            yield object()

        monkeypatch.setattr(worker, "db_readonly", _conn)
        monkeypatch.setattr(worker, "ArtifactsRepository", _Repo)
        monkeypatch.setattr(
            worker.StorageCreator, "get_storage",
            staticmethod(lambda: MagicMock(get_file=lambda path: MagicMock(read=lambda: b"%PDF"))),
        )
        monkeypatch.setattr(
            "docsgpt.agents.tools.artifact_ref.resolve_artifact_id", lambda repo, artifact_id, **parent: artifact_id,
        )
        return "55555555-5555-4555-8555-555555555555"

    def _parse(self, monkeypatch, seen: List[Any]) -> None:
        import docsgpt.parser.document_reader as reader

        result = {"output": "markdown", "content": "# Scan", "truncated": False}
        monkeypatch.setattr(reader, "parse_document_bytes", _billing_seen(seen, result))

    def test_numbered_lines_report_producer_identity(self, artifact, monkeypatch):
        from docsgpt.parser import document_lines

        monkeypatch.setattr(document_lines, "extract_document_lines", lambda *a, **kw: {
            "lines": ["(p.1) text"], "tables": [], "ocr_skipped": {"reason": "failed", "pages": 1},
        })
        result = worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "user1", {"output": "lines"})
        assert result["format_version"] == document_lines.FORMAT_VERSION
        assert result["parser_fingerprint"] == document_lines.parser_fingerprint()
        assert result["ocr_skipped"] == {"reason": "failed", "pages": 1}

    def test_read_without_the_ingest_lock_cannot_write_checkpoints(self, monkeypatch):
        from unittest.mock import Mock

        from docsgpt.parser import parse_cache

        lock = Mock()
        lock.acquire.return_value = False
        lock.owned.return_value = False
        cache = Mock()
        cache.load_pages.return_value = {0: "previous"}
        monkeypatch.setattr(parse_cache, "cache_enabled", lambda: True)
        monkeypatch.setattr(parse_cache, "ParseLock", lambda *a: lock)
        monkeypatch.setattr(parse_cache, "ParseCache", lambda *a: cache)
        with worker._resuming_ocr("user1", b"%PDF"):
            kept = parse_cache.current_kept_pages()
            assert kept.load() == {0: "previous"}
            kept.save({0: "previous", 1: "new"})
            kept.save({})
        cache.store_pages.assert_not_called()
        cache.drop_pages.assert_not_called()
        lock.release.assert_called_once()

    def test_its_ocr_resumes_from_the_pages_kept_for_the_file_and_keeps_its_own(self, artifact, monkeypatch):
        """``read_document`` on a scan whose OCR an ingest or an earlier call left unfinished pays for the rest only."""
        import hashlib

        import docsgpt.parser.document_reader as reader
        from docsgpt.parser import parse_cache

        monkeypatch.setattr(parse_cache, "cache_enabled", lambda: True)
        seen: List[Any] = []

        def _parse(*args, **kwargs):
            seen.append(parse_cache.current_kept_pages())
            return {"output": "markdown", "content": "# Scan", "truncated": False}

        monkeypatch.setattr(reader, "parse_document_bytes", _parse)

        out = worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "user1", {"persist": False})

        assert out["status"] == "ok"
        (kept,) = seen
        # The same record an ingest of these bytes by this user reads and writes.
        assert kept.cache.user_id == "user1" and kept.content_sha256 == hashlib.sha256(b"%PDF").hexdigest()
        assert parse_cache.current_kept_pages() is None

    def test_without_a_parse_cache_it_parses_as_before(self, artifact, monkeypatch):
        import docsgpt.parser.document_reader as reader
        from docsgpt.core.settings import settings
        from docsgpt.parser import parse_cache

        monkeypatch.setattr(settings, "PARSE_CACHE_ENABLED", False)
        seen: List[Any] = []
        monkeypatch.setattr(
            reader, "parse_document_bytes",
            lambda *a, **k: seen.append(parse_cache.current_kept_pages()) or {"output": "markdown", "content": "x"},
        )
        assert worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "user1", {})["status"] == "ok"
        assert seen == [None]

    def test_it_parses_holding_the_files_lock_but_never_waits_for_it(self, artifact, monkeypatch):
        """A chat's tool call does not queue behind an ingest of the same file: it takes the lock only if it is free."""
        import hashlib

        import docsgpt.parser.document_reader as reader
        from docsgpt.parser import parse_cache
        from tests.vectorstore.test_index_lock import LockRedis

        monkeypatch.setattr(parse_cache, "cache_enabled", lambda: True)
        redis = LockRedis()
        monkeypatch.setattr(parse_cache, "get_redis_instance", lambda: redis)
        key = parse_cache.lock_key("user1", hashlib.sha256(b"%PDF").hexdigest())
        held: List[Any] = []
        monkeypatch.setattr(
            reader, "parse_document_bytes",
            lambda *a, **k: held.append(redis.get(key)) or {"output": "markdown", "content": "x"},
        )

        assert worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "user1", {})["status"] == "ok"
        assert held[0] is not None and redis.get(key) is None

        # An ingest is on the file: the call goes ahead at once, and leaves the ingest's lock alone.
        redis.set(key, "an ingest", nx=True, ex=120)
        assert worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "user1", {})["status"] == "ok"
        assert held[1] == b"an ingest" and redis.get(key) == b"an ingest"

    def test_on_the_parsing_queue_it_bills_the_user_it_runs_for(
        self, artifact, monkeypatch, per_page_model, usage_rows,
    ):
        seen: List[Any] = []
        self._parse(monkeypatch, seen)

        out = worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "user1", {"persist": False})

        assert out["status"] == "ok"
        (run,) = seen
        assert (run.payer, run.kind) == ("user1", "chat")
        assert [(row["user_id"], row["run_kind"]) for row in usage_rows()] == [("user1", "chat")]

    def test_on_the_parsing_queue_it_bills_the_run_that_queued_it(
        self, artifact, monkeypatch, per_page_model, usage_rows, chat_limits,
    ):
        seen: List[Any] = []
        self._parse(monkeypatch, seen)
        carried = {"payer": "payer-of-the-run", "kind": "published", "team_id": TEAM, "request_id": "req-9"}

        out = worker.run_parse_document(
            artifact, {"conversation_id": "c-1"}, principal_id(TEAM), {"persist": False, "billing": carried},
        )

        assert out["status"] == "ok"
        (run,) = seen
        assert (run.payer, run.kind, run.team_id, run.request_id) == ("payer-of-the-run", "published", TEAM, "req-9")
        assert run.limits is not None
        assert chat_limits.started == [
            ("payer-of-the-run", {"bucket": "direct", "outside": True, "kind": "published"}),
        ]
        (row,) = usage_rows()
        assert (row["user_id"], row["run_kind"], row["team_id"]) == ("payer-of-the-run", "published", TEAM)

    def test_a_queued_parse_is_held_to_the_agent_limit_of_the_run_that_queued_it(
        self, artifact, monkeypatch, chat_limits,
    ):
        """Inline, the run's own limits refuse OCR once the agent's token limit is spent: queued, so must they."""
        self._parse(monkeypatch, [])
        carried = {"payer": "alice", "kind": "chat", "team_id": None, "request_id": "req-9", "agent_id": AGENT}

        worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "alice", {"persist": False, "billing": carried})

        assert chat_limits.started == [
            ("alice", {"bucket": "direct", "outside": False, "kind": "chat", "agent_id": AGENT}),
        ]

    def test_a_queued_parse_of_a_run_nobody_pays_for_bills_nobody(
        self, artifact, monkeypatch, per_page_model, usage_rows, chat_limits,
    ):
        """Never the user the tool runs as (a team's principal), and never a hosted OCR request."""
        monkeypatch.setattr("docsgpt.core.ocr_models.ocr_is_free", lambda config=None: False)
        import docsgpt.parser.document_reader as reader

        refusals = []

        def _parse(*args, **kwargs):
            refusals.append(ocr_usage.ocr_refusal())
            return {"output": "markdown", "content": "", "truncated": False}

        monkeypatch.setattr(reader, "parse_document_bytes", _parse)
        carried = {"payer": None, "kind": "published", "team_id": TEAM, "request_id": "req-9"}

        worker.run_parse_document(
            artifact, {"conversation_id": "c-1"}, principal_id(TEAM), {"persist": False, "billing": carried},
        )

        assert refusals[0].reason == "no_payer" and usage_rows() == []

    def test_a_queued_parse_is_held_to_the_payers_limits(self, artifact, monkeypatch, chat_limits):
        import docsgpt.parser.document_reader as reader

        chat_limits.state["spent"] = True
        refusals = []
        monkeypatch.setattr(
            reader, "parse_document_bytes",
            lambda *a, **k: refusals.append(ocr_usage.ocr_refusal()) or {"error": "x", "code": "ocr_budget"},
        )

        out = worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "user1", {"persist": False})

        assert refusals[0].reason == "budget"
        assert out == {"status": "error", "error": "x", "code": "ocr_budget"}

    def test_a_workflows_numbered_lines_are_billed_to_the_run_too(self, artifact, monkeypatch, chat_limits):
        from docsgpt.parser import document_lines

        seen: List[Any] = []

        def _lines(data, name, mime_type=None):
            seen.append(current_run_billing())
            return {"lines": ["1: text"], "tables": []}

        monkeypatch.setattr(document_lines, "extract_document_lines", _lines)
        carried = {"payer": "payer-of-the-run", "kind": "schedule", "team_id": TEAM, "request_id": "req-9"}

        out = worker.run_parse_document(
            artifact, {"workflow_run_id": "run-1"}, principal_id(TEAM), {"output": "lines", "billing": carried},
        )

        assert out == {
            "status": "ok", "lines": ["1: text"], "tables": [],
            "format_version": document_lines.FORMAT_VERSION,
            "parser_fingerprint": document_lines.parser_fingerprint(),
        }
        assert (seen[0].payer, seen[0].kind, seen[0].limits is not None) == ("payer-of-the-run", "schedule", True)

    def test_inline_off_the_main_thread_it_still_bills_the_run_that_called_it(
        self, artifact, monkeypatch, per_page_model, usage_rows,
    ):
        """read_document parses on a helper thread when it cannot arm a timer (a scheduled or published run)."""
        from docsgpt.agents.tools.read_document import ReadDocumentTool

        seen: List[Any] = []
        self._parse(monkeypatch, seen)

        with billed_to("payer-of-the-run", kind="schedule", team_id=TEAM) as outer:
            out = ReadDocumentTool._run_in_thread(
                lambda: worker.run_parse_document(
                    artifact, {"workflow_run_id": "run-1"}, principal_id(TEAM), {"persist": False},
                ),
                5.0,
            )

        assert out["status"] == "ok"
        assert seen == [outer]
        (row,) = usage_rows()
        assert (row["user_id"], row["run_kind"], row["team_id"]) == ("payer-of-the-run", "schedule", TEAM)

    def test_inline_it_stays_in_the_run_that_called_it(self, artifact, monkeypatch, per_page_model, usage_rows):
        seen: List[Any] = []
        self._parse(monkeypatch, seen)

        with billed_to("payer-of-the-run", kind="schedule", team_id=TEAM) as outer:
            worker.run_parse_document(artifact, {"conversation_id": "c-1"}, "user1", {"persist": False})

        assert seen == [outer]
        (row,) = usage_rows()
        assert (row["user_id"], row["run_kind"], row["team_id"]) == ("payer-of-the-run", "schedule", TEAM)
