"""The stamp pass (``docsgpt.worker.stamp_source_documents``) against what a sync leaves behind.

The pass reads the source under its index lock, works through busy sources
to the ones it can stamp, and repairs a catalog a sync could not write.
"""

from __future__ import annotations

import pytest

from docsgpt import worker
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_stamp_documents import (  # noqa: F401 - the fixture is used by name
    CONNECTOR_CHUNKS,
    CONNECTOR_MANIFEST,
    _connector_source,
    _stamped_by_source,
    faiss_store,
)


@pytest.mark.unit
class TestStampReadsUnderTheLock:
    def test_a_manifest_a_sync_wrote_while_the_pass_waited_is_the_one_stamped_from(
        self, faiss_store, pg_conn, patch_worker_db, held_lock,  # noqa: F811
    ):
        source_id = _connector_source(pg_conn)
        index = faiss_store(source_id, CONNECTOR_CHUNKS)
        replaced = {
            **CONNECTOR_MANIFEST,
            "files": {
                "drive-9": {"path": "Team/plan.docx", "version": "v1", "url": "https://drive/9", "tokens": 3},
                "drive-2": CONNECTOR_MANIFEST["files"]["drive-2"],
            },
        }
        held_lock.while_waiting.append(
            lambda: SourcesRepository(pg_conn).update(source_id, "alice", {"remote_files": replaced})
        )

        report = worker.stamp_source_documents(source_id)

        assert report["status"] == "stamped", report
        assert held_lock[0] == source_id
        assert _stamped_by_source(index.open())["Team/plan.docx"]["doc_key"] == "drive-9"

    def test_a_source_deleted_while_the_pass_waited_is_not_found(self, pg_conn, patch_worker_db, held_lock):
        source_id = _connector_source(pg_conn)
        held_lock.while_waiting.append(lambda: SourcesRepository(pg_conn).delete(source_id, "alice"))

        report = worker.stamp_source_documents(source_id)

        assert (report["status"], report["reason"]) == ("skipped", "not_found")
