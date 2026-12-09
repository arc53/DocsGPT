"""On a store that would embed to rewrite metadata (Milvus, Elasticsearch, MongoDB), a sync never rewrites chunks
whose file only changed its metadata: the catalog and the manifest take the change, the chunks at their next embed.
"""

from __future__ import annotations

import os

import pytest

from docsgpt import worker
from docsgpt.parser import incremental
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.worker.test_basic_store_contract import (  # noqa: F401 - fixtures
    _by_path,
    client,
    drive_sync,
    use_basic_store,
)
from tests.worker.test_incremental_sync import _rewrites, remote  # noqa: F401 - fixture


@pytest.mark.unit
def test_a_connector_record_without_facts_gains_them_in_the_manifest_without_embedding(
    drive_sync, client, pg_conn,  # noqa: F811
):
    loader, store, sync = drive_sync
    for f in loader.files.values():
        f["size"] = 1234
    sync()
    before = _by_path(store)
    changed = os.path.join("Docs", "doc2.md")

    # Records as a release before facts stored them.
    source_id = store.source_id
    raw = dict(SourcesRepository(pg_conn).get_remote_files(source_id))
    raw["files"] = {fid: {k: v for k, v in rec.items() if k != "facts"} for fid, rec in raw["files"].items()}
    assert worker._save_source_sync_state(source_id, remote_files=raw)
    loader.files["id2"].update(version="v2", text="# Doc 2\n\nrewritten " * 20)
    client.embedded.clear()

    result = sync()

    assert client.embedded and all("rewritten" in text for text in client.embedded)
    after = _by_path(store)
    assert {p: ids for p, ids in after.items() if p != changed} == {p: ids for p, ids in before.items() if p != changed}
    assert result.get("files_metadata_updated") == 4
    files = SourcesRepository(pg_conn).get_remote_files(source_id)["files"]
    assert all(rec.get("facts") not in (None, incremental.NO_FACTS_TAG) for rec in files.values())

    # Recorded: the next sync plans nothing for them.
    client.embedded.clear()
    again = sync()
    assert client.embedded == [] and not again.get("files_metadata_updated")


@pytest.mark.unit
def test_a_remote_metadata_change_waits_for_the_files_next_embed(remote, monkeypatch):  # noqa: F811
    monkeypatch.setattr(worker, "_stamp_rewrites_in_place", lambda: False)
    remote.sync()
    remote.sync()
    ids = remote.store.by_source()
    remote.store.embedded.clear()
    rewrites = _rewrites(remote.store)
    for path in remote.loader.pages:
        remote.loader.extra[path] = {"updated_at": "2026-12-01T00:00:00Z"}

    result = remote.sync()

    assert remote.store.embedded == [] and rewrites == []
    assert remote.store.by_source() == ids
    assert not any("updated_at" in c["metadata"] for c in remote.store.chunks.values())
    assert (result["files_changed"], result["files_metadata_updated"]) == (0, 4)
    # Recorded in the manifest: the next sync has nothing to do.
    assert remote.sync().get("files_metadata_updated") is None and remote.events[-1][1]["no_changes"] is True

    # The file's next embed writes it.
    remote.loader.pages["guide/p1.md"] = "rewritten page one " * 30
    remote.sync()
    stored = [remote.store.chunks[cid] for cid in remote.store.by_source()["guide/p1.md"]]
    assert stored and all(c["metadata"]["updated_at"] == "2026-12-01T00:00:00Z" for c in stored)
