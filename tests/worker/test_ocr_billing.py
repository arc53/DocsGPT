"""Every place the worker parses files bills the OCR it makes: to the right person, as the right kind of run."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, List
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from docsgpt import worker
from docsgpt.core.model_registry import ModelRegistry
from docsgpt.core.model_settings import AvailableModel, ModelCapabilities, ModelProvider
from docsgpt.parser.file import ocr_usage
from docsgpt.parser.schema.base import Document
from docsgpt.quotas.payer import billed_to, current_run_billing
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.workspaces.principal import principal_id

TEAM = "22222222-2222-4222-8222-222222222222"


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
