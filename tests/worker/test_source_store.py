"""A source follows its last published index, including an upgrade with existing unmarked rows."""

import json
from collections.abc import Callable
from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from sqlalchemy import Connection

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.source_record import record_fields
from docsgpt.storage.db.source_store import record_baseline
from tests.api.test_internal_routes import _AUTH, _TEST_KEY, _make_app, _patch_db

OWNER = "alice"


def test_every_boot_keeps_the_first_store_even_after_a_switch(pg_conn, monkeypatch):
    from docsgpt.storage.db import source_store

    monkeypatch.setattr(source_store, "db_session", lambda: nullcontext(pg_conn))
    monkeypatch.setattr(source_store, "_baseline", None)
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    record_baseline()
    row = SourcesRepository(pg_conn).create("Legacy", user_id=OWNER, type="local")
    assert "vector_store_mismatch" not in record_fields(row)
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    record_baseline()
    assert AppMetadataRepository(pg_conn).get("vector_store_baseline") == "qdrant"
    assert record_fields(row)["vector_store_mismatch"] == {"indexed": "qdrant", "configured": "faiss"}
    assert "vector_store_mismatch" not in record_fields({**row, "config": {"kind": "wiki"}})
    marked = {**row, "metadata": {"vector_store": "faiss"}}
    assert "vector_store_mismatch" not in record_fields(marked)
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    record_baseline()
    assert "vector_store_mismatch" not in record_fields(row)
    assert record_fields(marked)["vector_store_mismatch"] == {"indexed": "faiss", "configured": "qdrant"}


def test_a_failed_boot_does_not_assume_unmarked_sources_are_safe_to_overwrite(monkeypatch):
    from docsgpt.storage.db import source_store

    monkeypatch.setattr(source_store, "db_session", MagicMock(side_effect=OSError("database offline")))
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    record_baseline()
    assert not source_store.can_write({"metadata": None})
    assert source_store.can_write({"metadata": {"vector_store": "qdrant"}})


def test_a_failed_boot_heals_with_one_try_per_interval_and_the_value_sticks(
    pg_conn: Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A database outage at boot must not pause unmarked sources until someone restarts the process."""
    from docsgpt.storage.db import source_store

    clock = MagicMock(return_value=1000.0)
    monkeypatch.setattr(source_store, "time", MagicMock(monotonic=clock))
    monkeypatch.setattr(source_store, "record_baseline", record_baseline)
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    session = MagicMock(side_effect=OSError("database offline"))
    monkeypatch.setattr(source_store, "db_session", session)
    record_baseline()
    assert session.call_count == 1

    clock.return_value += source_store.RETRY_SECONDS - 0.1
    assert source_store.baseline() == "unknown"
    assert session.call_count == 1

    clock.return_value += 0.1
    assert [source_store.baseline(), source_store.baseline()] == ["unknown", "unknown"]
    assert session.call_count == 2

    session.side_effect = lambda: nullcontext(pg_conn)
    clock.return_value += source_store.RETRY_SECONDS
    assert source_store.baseline() == "qdrant"
    assert source_store.can_write({"metadata": None})
    clock.return_value += 10 * source_store.RETRY_SECONDS
    assert source_store.baseline() == "qdrant"
    assert session.call_count == 3


def test_no_confirmation_counts_and_none_is_offered_while_the_store_is_unknown(
    pg_conn: Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docsgpt.storage.db import source_store

    monkeypatch.setattr(source_store, "_baseline", "unknown")
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    pending = {"indexed": "unknown", "configured": "faiss", "token": "issued-earlier"}
    repo = SourcesRepository(pg_conn)
    row = repo.create("Docs", user_id=OWNER, type="local", metadata={"store_rebuild": pending})
    assert not source_store.can_write(row, {"token": "issued-earlier"})
    assert source_store.refusal_reason(row) == "vector_store_unchecked"
    with pytest.raises(ValueError, match="confirmation"):
        source_store.mark_published(repo, row, "faiss", confirmation={"token": "issued-earlier"})
    assert source_store.offer_rebuild(repo, row) == {}
    assert repo.get(str(row["id"]), OWNER)["metadata"] == {}
    # A recorded store needs no baseline, so its rebuild still goes ahead.
    known = {**pending, "indexed": "qdrant"}
    marked = {"metadata": {"vector_store": "qdrant", "store_rebuild": known}}
    assert source_store.can_write(marked, {"token": "issued-earlier"})
    assert source_store.refusal_reason(marked) == "vector_store_mismatch"


@pytest.fixture
def callback(pg_conn, monkeypatch):
    """The real callback while the API and worker deliberately run different settings."""
    monkeypatch.setattr(settings, "INTERNAL_KEY", _TEST_KEY)
    monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
    with _patch_db(pg_conn), _make_app().test_client() as client:
        def post(source_id, **options):
            return client.post("/api/upload_index", headers=_AUTH, data={
                "user": OWNER, "name": "Docs", "tokens": "10", "id": source_id, "type": "local", **options,
            })

        yield post


def test_non_staged_publication_records_worker_backend_even_on_mixed_deploy(pg_conn, callback):
    result = callback("legacy-source", vector_store="pgvector")
    assert result.json == {"status": "ok"}
    row = SourcesRepository(pg_conn).get_by_legacy_id("legacy-source", OWNER)
    assert row["metadata"]["vector_store"] == "pgvector"
    assert record_fields(row)["vector_store_mismatch"] == {"indexed": "pgvector", "configured": "faiss"}


def test_failed_upload_and_staged_callback_keep_last_good_marker(pg_conn, callback, patch_worker_db, monkeypatch):
    repo = SourcesRepository(pg_conn)
    meta = {
        "vector_store": "pgvector", "other": 42,
        "store_rebuild": {"indexed": "pgvector", "configured": "qdrant", "token": "confirmed"},
    }
    source_id = str(repo.create(
        "Docs", user_id=OWNER, metadata=meta, remote_data={"sync_fingerprint": "previous", "folder": "docs"},
    )["id"])
    assert callback(source_id, vector_store="faiss", operation="sync").json["status"] != "ok"
    assert repo.get(source_id, OWNER)["metadata"] == meta
    options = {"operation": "sync", "vector_store": "qdrant", "staged": "1"}
    assert callback(source_id, **options).json == {"status": "skipped", "reason": "vector_store_mismatch"}
    assert callback(source_id, **options, store_rebuild=json.dumps({"token": "confirmed"})).json == {"status": "ok"}
    assert repo.get(source_id, OWNER)["metadata"] == meta
    assert repo.get(source_id, OWNER)["remote_data"]["sync_fingerprint"] == "previous"
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    assert worker._publish_swapped_index(source_id, {
        "tokens": 42, "directory_structure": "{}", "store_rebuild": json.dumps({"token": "confirmed"}),
    })
    assert repo.get(source_id, OWNER)["metadata"] == {"other": 42, "vector_store": "qdrant"}
    # A later failure writing the new manifest must never vouch for the previous one.
    assert repo.get(source_id, OWNER)["remote_data"] == {"folder": "docs"}


def test_the_callback_refuses_a_confirmed_rebuild_while_the_store_is_unknown(
    pg_conn: Connection, callback: Callable, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from docsgpt.storage.db import source_store

    monkeypatch.setattr(source_store, "_baseline", "unknown")
    pending = {"indexed": "unknown", "configured": "qdrant", "token": "confirmed"}
    repo = SourcesRepository(pg_conn)
    source_id = str(repo.create("Docs", user_id=OWNER, metadata={"store_rebuild": pending})["id"])
    answer = callback(
        source_id, vector_store="qdrant", operation="sync", staged="1", store_rebuild=json.dumps({"token": "confirmed"}),
    )
    assert answer.json == {"status": "skipped", "reason": "vector_store_unchecked"}
    assert repo.get(source_id, OWNER)["metadata"] == {"store_rebuild": pending}


def test_pending_or_unchanged_sync_state_does_not_publish(pg_conn, patch_worker_db, monkeypatch):
    repo = SourcesRepository(pg_conn)
    source_id = str(repo.create("Docs", user_id=OWNER, metadata={"other": 42})["id"])
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    assert worker._save_source_sync_state(source_id, remote_files={"pending": True}, fingerprint=None)
    assert repo.get(source_id, OWNER)["metadata"] == {"other": 42}
    assert worker._save_source_sync_state(source_id, fields={"tokens": 123}, published=True)
    assert repo.get(source_id, OWNER)["metadata"] == {"other": 42, "vector_store": "qdrant"}


@pytest.mark.parametrize("worker_fields", [{"vector_store": "pgvector"}, {}])
@pytest.mark.parametrize("pending", ["chunking", "store", "both", "neither"])
def test_an_upload_applies_its_config_unless_a_settings_change_is_pending(
    pg_conn: Connection, callback: Callable, monkeypatch: pytest.MonkeyPatch, worker_fields: dict, pending: str,
) -> None:
    """Both older and current workers can redeliver an upload after a settings change."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    repo = SourcesRepository(pg_conn)
    metadata: dict = {"vector_store": "pgvector"}
    if pending in {"chunking", "both"}:
        metadata["rechunk_pending"] = True
    if pending in {"store", "both"}:
        metadata["store_rebuild"] = {"indexed": "pgvector", "configured": "faiss", "token": "newer"}
    row = repo.create(
        "Docs", user_id=OWNER, type="local", file_path="files", metadata=metadata,
        config={"chunking": {"max_tokens": 830}},
    )
    source_id = str(row["id"])
    supplied = {"chunking": {"max_tokens": 810}}
    response = callback(source_id, file_path="files", config=json.dumps(supplied), **worker_fields)
    assert response.json == {"status": "ok"}
    current = repo.get(source_id, OWNER)
    assert current["config"] == (supplied if pending == "neither" else row["config"])
    assert current["metadata"] == metadata


def test_a_stale_swap_cannot_record_the_new_store_or_retire_the_current_offer(
    pg_conn, patch_worker_db, monkeypatch,
):
    """Reject a stale confirmation even if the index metadata write itself is retried."""
    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    repo = SourcesRepository(pg_conn)
    row = repo.create(
        "Docs", user_id=OWNER, tokens=10, remote_data={"sync_fingerprint": "previous"},
        metadata={
            "vector_store": "faiss", "rechunk_pending": True, "manual_chunks": True,
            "store_rebuild": {"indexed": "faiss", "configured": "pgvector", "token": "newer"},
        },
    )
    source_id = str(row["id"])
    assert not worker._publish_swapped_index(source_id, {
        "tokens": 42, "directory_structure": "{}", "store_rebuild": json.dumps({"token": "old", "remove_manual": True}),
    })
    current = repo.get(source_id, OWNER)
    assert current["tokens"] == 10 and current["metadata"] == row["metadata"]
    assert current["remote_data"] == row["remote_data"]


def test_an_ordinary_publication_cannot_claim_a_different_store_from_an_old_snapshot(pg_conn, monkeypatch):
    """The snapshot an ordinary reingest read can predate a publication in another deployment."""
    from docsgpt.storage.db import source_store

    monkeypatch.setattr(source_store, "_baseline", "faiss")
    repo = SourcesRepository(pg_conn)
    row = repo.create("Docs", user_id=OWNER)
    source_id = str(row["id"])
    newer = {
        "vector_store": "pgvector", "rechunk_pending": True,
        "store_rebuild": {"indexed": "pgvector", "configured": "faiss", "token": "newer"},
    }
    repo.update(source_id, OWNER, {"metadata": newer})

    with pytest.raises(ValueError, match="confirmation"):
        source_store.mark_published(repo, row, "faiss")
    assert repo.get(source_id, OWNER)["metadata"] == newer


@pytest.mark.fresh_db
def test_the_confirmed_swap_serializes_settings_saves_on_just_its_source(pg_engine, monkeypatch):
    """An independent settings transaction cannot slip between confirmation and promotion."""
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")
    monkeypatch.setattr(worker, "db_session", pg_engine.begin)
    with pg_engine.begin() as conn:
        repo = SourcesRepository(conn)
        row = repo.create("Docs", user_id=OWNER, metadata={
            "vector_store": "faiss", "rechunk_pending": True,
            "store_rebuild": {"indexed": "faiss", "configured": "pgvector", "token": "confirmed"},
        })
        source_id = str(row["id"])
        other = str(repo.create("Other", user_id=OWNER)["id"])
    lock = text("SELECT 1 FROM sources WHERE id = CAST(:id AS uuid) FOR UPDATE NOWAIT")

    def promote(source: str, staged: str, expected: int) -> int:
        with pg_engine.begin() as editing:
            assert editing.scalar(lock, {"id": other}) == 1
            with pytest.raises(OperationalError) as busy:
                editing.scalar(lock, {"id": source})
            assert busy.value.orig.sqlstate == "55P03"
        return expected

    monkeypatch.setattr(worker, "promote_staged_index", promote)
    form = {"tokens": 42, "directory_structure": "{}", "store_rebuild": json.dumps({"token": "confirmed"})}
    assert worker._publish_staged_index(source_id, f"{source_id}:staging", 1, form, [], 0)
    with pg_engine.begin() as editing:
        assert editing.scalar(lock, {"id": source_id}) == 1
        current = SourcesRepository(editing).get(source_id, OWNER)
        assert current["metadata"]["vector_store"] == "pgvector" and current["tokens"] == 42


def test_callback_names_the_worker_store_and_rejects_unsaved_indexes(monkeypatch):
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    post = MagicMock()
    post.return_value.json.return_value = {"status": "no file"}
    monkeypatch.setattr(worker.requests, "post", post)
    with pytest.raises(RuntimeError, match="no file"):
        worker.upload_index("unused", {"id": "test"})
    assert post.call_args.kwargs["data"]["vector_store"] == "qdrant"


@pytest.mark.parametrize("response", [None, {}, [], {"other": True}])
def test_confirmed_rebuild_needs_a_positive_publication_answer(monkeypatch, response):
    monkeypatch.setattr(settings, "VECTOR_STORE", "qdrant")
    post = MagicMock()
    if response is None:
        post.return_value.json.side_effect = ValueError("invalid response")
    else:
        post.return_value.json.return_value = response
    monkeypatch.setattr(worker.requests, "post", post)
    with pytest.raises(RuntimeError, match="confirm"):
        worker.upload_index("unused", {"id": "test", "store_rebuild": "confirmed"})
