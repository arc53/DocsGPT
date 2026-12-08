"""A connector file whose newer version failed for good, moved upstream: the index keeps the version it holds.

The move rewrites where its chunks are and what they link to, without
embedding. The listing describes the newer version, so its facts (version,
dates, author, size) wait until that version is stored.
"""

# The harness fixture is imported from the incremental sync tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

import os

import pytest

from docsgpt.parser import incremental
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from tests.worker.test_incremental_sync import harness  # noqa: F401 - the fixture is taken by name


def _chunk_metadata(harness, path):
    return [harness.store.chunks[c]["metadata"] for c in harness.store.by_source()[path]]


@pytest.mark.unit
class TestStuckFileMoves:
    def test_a_stuck_file_moved_upstream_keeps_the_facts_of_the_version_the_index_holds(self, harness):
        harness.loader.files["id1"]["size"] = 100
        harness.sync()
        record_v1 = harness.row()["remote_files"]["files"]["id1"]
        harness.loader.files["id1"].update(version="v2", size=200, text="# Doc 1\n\nnew " * 20)
        harness.parser.broken["doc1.md"] = "permanent"
        harness.sync()
        assert [f["id"] for f in harness.row()["remote_data"]["failed_files"]] == ["id1"]

        harness.loader.files["id1"].update(path=os.path.join("Docs", "moved.md"), url="https://drive/id1?moved")
        harness.reset()
        result = harness.sync()

        assert result["files_moved"] == 1
        chunks = _chunk_metadata(harness, os.path.join("Docs", "moved.md"))
        assert chunks and all(meta["url"] == "https://drive/id1?moved" for meta in chunks)
        assert all(meta.get("version") == "v1" for meta in chunks)
        assert all((meta.get("origin") or {}).get("size") == 100 for meta in chunks)
        assert harness.store.embedded == []
        record = harness.row()["remote_files"]["files"]["id1"]
        assert (record["path"], record["version"]) == (os.path.join("Docs", "moved.md"), "v1")
        # The facts tag still describes v1, the version the index holds.
        assert record.get("facts", incremental.NO_FACTS_TAG) == record_v1.get("facts", incremental.NO_FACTS_TAG)
        row = SourceDocumentsRepository(harness.pg).get_by_key(harness.source_id, "id1")
        assert (row["path"], row["url"], row["version"]) == ("Docs/moved.md", "https://drive/id1?moved", "v1")
