"""The diffs and bookkeeping behind incremental syncs (docsgpt/parser/incremental.py)."""

import json
import os
from unittest.mock import MagicMock

import pytest

from docsgpt.parser import incremental
from docsgpt.parser.connectors.base import FileEntry, SelectionListing


def _entry(fid, path, version="v1", url=None):
    return FileEntry(id=fid, path=path, version=version, url=url)


def _record(path, version="v1", tokens=5):
    return {"path": path, "version": version, "url": None, "tokens": tokens}


@pytest.mark.unit
class TestSettingsKey:
    def test_show_links_does_not_change_it(self):
        base = {"chunking": {"max_tokens": 1000}, "retrieval": {"chunks": 2, "show_links": True}}
        other = {"chunking": {"max_tokens": 1000}, "retrieval": {"chunks": 2, "show_links": False}}
        assert incremental.settings_key(base, 1) == incremental.settings_key(other, 1)

    def test_chunking_and_version_change_it(self):
        key = incremental.settings_key({"chunking": {"max_tokens": 1000}}, 1)
        assert key != incremental.settings_key({"chunking": {"max_tokens": 900}}, 1)
        assert key != incremental.settings_key({"chunking": {"max_tokens": 1000}}, 2)

    def test_json_text_is_read(self):
        assert incremental.settings_key('{"a": 1}', 1) == incremental.settings_key({"a": 1}, 1)

    @pytest.mark.parametrize(
        "retrieval",
        [
            {"chunks": 12},
            {"exposure": "agentic_tool"},
            {"retriever": "hybrid"},
            {"rephrase_query": False},
            {"score_threshold": 0.4},
            {"reranker": {"type": "decision", "min_relevance": 0.5}},
            {"prescreen": {"candidate_k": 40}},
            {"graph": {"seed_strategy": "relationships", "blend_vector": False}},
        ],
    )
    def test_a_retrieval_edit_does_not_change_it(self, retrieval):
        # Retrieval settings take effect live: they don't change what a sync ingests.
        base = {"chunking": {"max_tokens": 1000}}
        assert incremental.settings_key(base, 1) == incremental.settings_key({**base, "retrieval": retrieval}, 1)

    def test_graph_extraction_settings_do_not_change_it(self):
        # A graph is carried over by chunk content after any sync, full or not.
        base = {"kind": "graphrag", "chunking": {"max_tokens": 1000}}
        edited = {**base, "graph": {"extraction_model": "other", "max_chunks": 10}}
        assert incremental.settings_key(base, 1) == incremental.settings_key(edited, 1)

    def test_kind_and_embeddings_change_it(self):
        key = incremental.settings_key({"kind": "classic"}, 1, "model-a")
        assert key != incremental.settings_key({"kind": "graphrag"}, 1, "model-a")
        assert key != incremental.settings_key({"kind": "classic"}, 1, "model-b")

    def test_defaults_written_out_match_an_empty_config(self):
        # Ingest reads both as the defaults, so both index the same.
        from docsgpt.storage.db.source_config import SourceConfig

        written = SourceConfig().model_dump()
        assert incremental.settings_key(written, 1) == incremental.settings_key({}, 1)
        assert incremental.settings_key(None, 1) == incremental.settings_key({}, 1)


@pytest.mark.unit
class TestLegacySettingsKey:
    """The key stored before retrieval was left out, still accepted for the same config."""

    def test_it_is_the_old_whole_config_hash(self):
        import hashlib

        config = {"chunking": {"max_tokens": 1000}, "retrieval": {"chunks": 2, "show_links": False}}
        payload = json.dumps(
            {"config": {"chunking": {"max_tokens": 1000}, "retrieval": {"chunks": 2}}, "version": 1, "embeddings": "m"},
            sort_keys=True, default=str,
        )
        assert incremental.legacy_settings_key(config, 1, "m") == hashlib.sha256(payload.encode()).hexdigest()
        assert incremental.legacy_settings_key(json.dumps(config), 1, "m") == incremental.legacy_settings_key(
            config, 1, "m",
        )

    def test_settings_keys_gives_the_current_then_the_legacy_key(self):
        config = {"retrieval": {"chunks": 3}}
        assert incremental.settings_keys(config, 1, "m") == (
            incremental.settings_key(config, 1, "m"), incremental.legacy_settings_key(config, 1, "m"),
        )

    def test_a_manifest_under_the_legacy_key_is_accepted(self):
        config = {"retrieval": {"chunks": 3}}
        current, legacy = incremental.settings_keys(config, 1, "m")
        manifest = incremental.build_manifest("connector", legacy, {"a": _record("a")})
        assert incremental.load_manifest(manifest, "connector", (current, legacy)) == {"a": _record("a")}
        assert incremental.manifest_settings(manifest) == legacy
        assert incremental.manifest_settings(json.dumps(manifest)) == legacy
        assert incremental.manifest_settings("not json") is None
        assert incremental.manifest_settings(None) is None


@pytest.mark.unit
class TestLoadManifest:
    def test_one_built_under_other_settings_is_not_used(self):
        manifest = incremental.build_manifest("connector", "k1", {"a": _record("a")})
        assert incremental.load_manifest(manifest, "connector", "k1") == {"a": _record("a")}
        assert incremental.load_manifest(manifest, "connector", "k2") is None
        assert incremental.load_manifest(manifest, "content", "k1") is None

    @pytest.mark.parametrize("settings", [[], {}, 7, None])
    def test_settings_that_are_not_a_key_are_not_used(self, settings):
        manifest = {**incremental.build_manifest("connector", "k1", {}), "settings": settings}
        assert incremental.load_manifest(manifest, "connector", ("k1", "k2")) is None
        assert incremental.manifest_settings(manifest) is None

    @pytest.mark.parametrize("raw", [None, "", "not json", [], {"format": 99}])
    def test_anything_unreadable_is_not_used(self, raw):
        assert incremental.load_manifest(raw, "connector", "k") is None


@pytest.mark.unit
class TestPlanConnectorSync:
    def test_classifies_every_kind_of_change(self):
        manifest = {
            "same": _record("a.md"),
            "edit": _record("b.md"),
            "move": _record("c.md"),
            "gone": _record("d.md"),
        }
        listing = SelectionListing([
            _entry("same", "a.md"),
            _entry("edit", "b.md", "v2"),
            _entry("move", os.path.join("sub", "c.md")),
            _entry("new", "e.md"),
        ])
        plan = incremental.plan_connector_sync(manifest, listing, {})
        assert [e.id for e in plan.added] == ["new"]
        assert [e.id for _, e in plan.changed] == ["edit"]
        assert [(r["path"], e.path) for r, e in plan.moved] == [("c.md", os.path.join("sub", "c.md"))]
        assert [fid for fid, _ in plan.removed] == ["gone"]
        assert plan.unchanged == 1
        assert [e.id for e in plan.to_download()] == ["new", "edit"]

    def test_an_incomplete_listing_removes_nothing(self):
        plan = incremental.plan_connector_sync(
            {"gone": _record("d.md")}, SelectionListing([], complete=False), {},
        )
        assert plan.removed == [] and plan.empty

    def test_a_pending_file_counts_as_changed(self):
        plan = incremental.plan_connector_sync(
            {"a": _record("a.md", version=None)}, SelectionListing([_entry("a", "a.md")]), {},
        )
        assert [e.id for _, e in plan.changed] == ["a"]

    def test_a_new_link_alone_rewrites_metadata_without_a_download(self):
        """Finding 5: a link that changed while the version did not is not left stale."""
        manifest = {"a": {**_record("a.md"), "url": "https://old/a"}, "b": {**_record("b.md"), "url": "https://b"}}
        listing = SelectionListing([_entry("a", "a.md", url="https://new/a"), _entry("b", "b.md", url="https://b")])
        plan = incremental.plan_connector_sync(manifest, listing, {})
        assert [(r["url"], e.url) for r, e in plan.moved] == [("https://old/a", "https://new/a")]
        assert plan.to_download() == [] and plan.unchanged == 1

    def test_a_new_link_on_a_skipped_file_is_rewritten_too(self):
        manifest = {"a": {**_record("a.md"), "url": "https://old/a"}}
        skipped = {"a": incremental.SkippedFile(id="a", path="a.md", version="v1", reason=incremental.OVER_LIMIT)}
        listing = SelectionListing([_entry("a", "a.md", url="https://new/a")])
        plan = incremental.plan_connector_sync(manifest, listing, {}, skipped=skipped, token_limit=1)
        assert [e.url for _, e in plan.moved] == ["https://new/a"] and plan.to_download() == []

    def test_a_failed_file_due_a_retry_is_added_again(self):
        failed = {"a": incremental.FailedFile(id="a", path="a.md", version="v1", attempts=1)}
        plan = incremental.plan_connector_sync({}, SelectionListing([_entry("a", "a.md")]), failed)
        assert [e.id for e in plan.added] == ["a"] and plan.retrying == {"a"}

    @pytest.mark.parametrize("failure", [
        incremental.FailedFile(id="a", path="a.md", version="v1", kind="permanent"),
        incremental.FailedFile(id="a", path="a.md", version="v1", attempts=incremental.MAX_TRANSIENT_ATTEMPTS),
    ], ids=["permanent", "out-of-attempts"])
    def test_a_failed_file_not_due_a_retry_waits_for_a_new_version(self, failure):
        listing = SelectionListing([_entry("a", "a.md")])
        assert incremental.plan_connector_sync({}, listing, {"a": failure}).empty
        changed = SelectionListing([_entry("a", "a.md", "v2")])
        assert [e.id for e in incremental.plan_connector_sync({}, changed, {"a": failure}).added] == ["a"]


@pytest.mark.unit
class TestRecordFailures:
    def test_attempts_count_up_for_the_same_transient_version(self):
        entry = _entry("a", "a.md")
        first = incremental.record_failures({}, [entry], {"a": ("transient", "429")})
        second = incremental.record_failures(first, [entry], {"a": ("transient", "429")})
        assert second["a"].attempts == 2

    def test_a_new_version_or_kind_starts_again(self):
        prior = {"a": incremental.FailedFile(id="a", path="a.md", version="v1", attempts=2)}
        assert incremental.record_failures(prior, [_entry("a", "a.md", "v2")], {"a": ("transient", "x")})["a"].attempts == 1
        assert incremental.record_failures(prior, [_entry("a", "a.md")], {"a": ("permanent", "x")})["a"].attempts == 1

    def test_a_read_file_is_dropped_and_untried_ones_kept_while_listed(self):
        prior = {
            "read": incremental.FailedFile(id="read", path="r.md", version="v1"),
            "kept": incremental.FailedFile(id="kept", path="k.md", version="v1"),
            "gone": incremental.FailedFile(id="gone", path="g.md", version="v1"),
        }
        listing = SelectionListing([_entry("read", "r.md"), _entry("kept", "moved/k.md")])
        out = incremental.record_failures(prior, [_entry("read", "r.md")], {}, listing)
        assert set(out) == {"kept"} and out["kept"].path == "moved/k.md"

    def test_round_trip_and_cap(self, monkeypatch):
        monkeypatch.setattr(incremental, "MAX_FAILED_FILES", 2)
        failed = {f"f{i}": incremental.FailedFile(id=f"f{i}", path=f"{i}.md", version=None) for i in range(3)}
        dumped = incremental.dump_failed_files(failed)
        assert len(dumped) == 2
        assert incremental.load_failed_files(dumped)["f0"].path == "0.md"
        assert incremental.load_failed_files([{"no": "id"}, "junk"]) == {}


def _hashes(text, meta="m"):
    return {"text_sha": text, "meta_sha": meta}


@pytest.mark.unit
class TestPlanContentSync:
    def test_classifies_by_hash(self):
        plan = incremental.plan_content_sync(
            {
                "a": _hashes("1"), "b": _hashes("2"), "c": _hashes("3"), "p": {"text_sha": None},
                "m": _hashes("6", "old"),
            },
            {"a": _hashes("1"), "b": _hashes("changed"), "d": _hashes("4"), "p": _hashes("5"), "m": _hashes("6", "new")},
        )
        assert (plan.added, sorted(plan.changed), plan.removed, plan.unchanged) == (["d"], ["b", "p"], ["c"], 1)
        assert plan.metadata_changed == ["m"] and not plan.empty and plan.reembeds

    def test_a_metadata_only_change_embeds_nothing(self):
        plan = incremental.plan_content_sync({"m": _hashes("6", "old")}, {"m": _hashes("6", "new")})
        assert plan.metadata_changed == ["m"] and not plan.reembeds and not plan.empty

    def test_a_record_with_only_the_old_combined_hash_counts_as_changed(self):
        """Until its hashes are taken from the store (``rehash_paths``), it can't be compared."""
        plan = incremental.plan_content_sync({"a": {"sha256": "x"}}, {"a": _hashes("1")})
        assert plan.changed == ["a"]


@pytest.mark.unit
class TestFileHashes:
    def test_text_hash_follows_the_text_not_the_order(self):
        base = incremental.file_hashes(["x", "y"], [{}, {}])
        assert base["text_sha"] == incremental.file_hashes(["y", "x"], [{}, {}])["text_sha"]
        assert base["text_sha"] != incremental.file_hashes(["x", "z"], [{}, {}])["text_sha"]

    def test_blank_chunks_and_nul_are_left_out_as_the_store_leaves_them(self):
        assert incremental.file_hashes(["x", "  "], [{}, {}]) == incremental.file_hashes(["x\x00"], [{}])

    def test_volatile_fields_are_in_neither_hash(self):
        """Reddit's score, a fetch time: stored on the chunk, but a change of them changes nothing."""
        meta = {"title": "Post", "source": "https://r/1", "post_score": 3}
        base = incremental.file_hashes(["x"], [meta])
        assert base == incremental.file_hashes(["x"], [{**meta, "post_score": 99, "fetched_at": "now"}])

    def test_chunk_positions_are_in_neither_hash(self):
        """A chunk's place (M05) follows its file's text: a source synced before it existed re-embeds nothing.

        Chunks stored without ``ordinal``/``char_start``/``char_end``/``parent_id``/``loc`` hash the
        same as the same text chunked now, so the next sync finds the file unchanged (no embedding, no
        metadata rewrite); the chunks gain their places when their file's text or stable metadata changes.
        """
        from docsgpt.parser.chunk_locators import CHUNK_POSITION_FIELDS

        old = {"title": "Guide", "source": "guide.md", "doc_id": "d", "doc_key": "guide.md"}
        new = {**old, "ordinal": 0, "char_start": 0, "char_end": 1, "parent_id": "p",
               "loc": {"heading_path": ["Guide"], "page_start": 1, "page_end": 1}}
        assert set(CHUNK_POSITION_FIELDS).isdisjoint(incremental.STABLE_METADATA_KEYS)
        assert incremental.file_hashes(["x"], [old]) == incremental.file_hashes(["x"], [new])

    @pytest.mark.parametrize("key", incremental.STABLE_METADATA_KEYS)
    def test_each_stable_field_is_in_the_metadata_hash_only(self, key):
        base = incremental.file_hashes(["x"], [{}])
        changed = incremental.file_hashes(["x"], [{key: "v"}])
        assert changed["text_sha"] == base["text_sha"] and changed["meta_sha"] != base["meta_sha"]

    def test_the_allowlist_covers_identity_location_and_upstream_dates(self):
        for key in ("title", "url", "source", "file_path", "filename", "doc_id", "doc_key", "updated_at", "version"):
            assert key in incremental.STABLE_METADATA_KEYS

    def test_the_upstream_facts_are_stable_and_scores_are_not(self):
        """M04: every ``document_facts`` key is stable; a Reddit score or comment count stays volatile."""
        from docsgpt.storage.db.document_identity import FACT_FIELDS, ORIGIN_FIELD

        assert set(FACT_FIELDS) | {ORIGIN_FIELD} <= set(incremental.STABLE_METADATA_KEYS)
        for key in ("post_score", "post_num_comments", "fetched_at"):
            assert key not in incremental.STABLE_METADATA_KEYS

    def test_a_new_revision_alone_changes_neither_hash(self):
        """A GitHub file whose blob is unchanged keeps its hashes when only the pinned commit moved."""
        def meta(commit):
            url = f"https://github.com/o/r/blob/{commit}/a.md"
            return {"url": url, "source": url, "version": "blob1", "revision": commit}

        assert incremental.file_hashes(["x"], [meta("a" * 40)]) == incremental.file_hashes(["x"], [meta("b" * 40)])
        changed = {**meta("b" * 40), "version": "blob2"}
        assert incremental.file_hashes(["x"], [meta("a" * 40)])["meta_sha"] != incremental.file_hashes(
            ["x"], [changed])["meta_sha"]

    def test_a_short_revision_is_not_taken_out(self):
        assert incremental.stable_metadata({"title": "abc", "revision": "abc"}) == {"title": "abc"}

    def test_web_validators_are_volatile(self):
        meta = {"title": "Page", "url": "https://x/p", "http_etag": '"1"', "http_last_modified": "Mon"}
        assert incremental.file_hashes(["x"], [meta]) == incremental.file_hashes(
            ["x"], [{**meta, "http_etag": '"2"', "http_last_modified": "Tue"}])

    def test_a_null_value_reads_as_absent(self):
        assert incremental.file_hashes(["x"], [{"title": None}]) == incremental.file_hashes(["x"], [{}])

    def test_the_tag_follows_the_allowlist(self, monkeypatch):
        tag = incremental.stable_keys_tag()
        monkeypatch.setattr(incremental, "STABLE_METADATA_KEYS", (*incremental.STABLE_METADATA_KEYS, "language"))
        assert incremental.stable_keys_tag() != tag

    def test_a_content_manifest_names_the_allowlist_it_was_hashed_under(self):
        manifest = incremental.build_manifest("content", "k", {})
        assert incremental.manifest_meta_keys(manifest) == incremental.stable_keys_tag()
        assert incremental.manifest_meta_keys(json.dumps(manifest)) == incremental.stable_keys_tag()
        assert "meta_keys" not in incremental.build_manifest("connector", "k", {})


@pytest.mark.unit
class TestRehash:
    """Records a sync can't compare as they are get their hashes from the chunks the store holds."""

    def test_which_records_are_rehashed(self):
        manifest = {
            "legacy": {"sha256": "x", "tokens": 1},
            "pending_legacy": {"sha256": None},
            "pending": {"text_sha": None, "meta_sha": "m"},
            "current": _hashes("1"),
            "gone": {"sha256": "x"},
        }
        loaded = ["legacy", "pending_legacy", "pending", "current", "new"]
        assert incremental.rehash_paths(manifest, loaded, same_keys=True) == ["legacy"]
        assert incremental.rehash_paths(manifest, loaded, same_keys=False) == ["legacy", "current"]

    def test_hashes_come_from_the_chunks_grouped_by_path(self):
        store = MagicMock(spec=["get_chunks"])
        store.get_chunks.return_value = [
            {"doc_id": "1", "text": "b", "metadata": {"source": "a", "title": "A", "source_id": "s"}},
            {"doc_id": "2", "text": "a", "metadata": {"source": "a", "title": "A", "source_id": "s"}},
            {"doc_id": "3", "text": "c", "metadata": {"source": "z"}},
        ]
        held = incremental.chunks_by_path(store)
        manifest = {"a": {"sha256": "x", "tokens": 4}, "missing": {"sha256": "y"}}

        out = incremental.rehashed(manifest, ["a", "missing"], held)

        assert out["a"] == {"tokens": 4, **incremental.file_hashes(["a", "b"], [{"source": "a", "title": "A"}] * 2)}
        # No chunks to go by: left as it was, so it counts as changed.
        assert out["missing"] == {"sha256": "y"}
        assert manifest["a"] == {"sha256": "x", "tokens": 4}

    def test_a_pending_record_drops_the_old_hash(self):
        assert incremental.pending_content_record({"sha256": "x", "tokens": 3}) == {"text_sha": None, "tokens": 3}


@pytest.mark.unit
class TestMetadataUpdates:
    def _held(self, *chunks):
        return {"a": [{"doc_id": cid, "text": text, "metadata": meta} for cid, text, meta in chunks]}

    def test_each_chunk_takes_the_metadata_of_the_new_chunk_with_its_text(self):
        held = self._held(("1", "one", {"source": "a", "title": "Old"}), ("2", "two", {"source": "a", "title": "Old"}))
        updates, unmatched = incremental.metadata_updates(
            held, {"a": [("two", {"source": "a", "title": "New", "n": 2}), ("one", {"source": "a", "title": "New"})]},
            source_id="s",
        )
        assert unmatched == set()
        assert updates == {
            "1": {"source": "a", "title": "New", "source_id": "s"},
            "2": {"source": "a", "title": "New", "n": 2, "source_id": "s"},
        }

    def test_a_chunk_whose_metadata_is_already_right_is_not_written(self):
        held = self._held(("1", "one", {"source": "a", "source_id": "s"}))
        updates, unmatched = incremental.metadata_updates(held, {"a": [("one", {"source": "a"})]}, source_id="s")
        assert (updates, unmatched) == ({}, set())

    @pytest.mark.parametrize("new", [
        [("one", {}), ("other", {})],
        [("other", {})],
        [],
    ], ids=["more-chunks", "other-text", "none"])
    def test_a_file_whose_chunks_do_not_pair_up_is_unmatched(self, new):
        """Its text hash matched, but the store keeps it in other rows (a store that splits long texts)."""
        held = self._held(("1", "one", {}))
        updates, unmatched = incremental.metadata_updates(held, {"a": new})
        assert (updates, unmatched) == ({}, {"a"})

    def test_a_rewrite_goes_through_the_stores_own_rewrite_and_checks_the_count(self):
        store = _Store.make()
        store.add_texts(["t"], [{"source": "a"}])
        with pytest.raises(RuntimeError, match="0 of 1"):
            incremental.rewrite_chunks_metadata(store, {"1": {"source": "a", "title": "x"}})

    def test_a_stand_in_store_goes_through_update_chunk(self):
        store = MagicMock(spec=["get_chunks", "update_chunk"])
        store.get_chunks.return_value = [{"doc_id": "1", "text": "t", "metadata": {"source": "a"}}]
        assert incremental.rewrite_chunks_metadata(store, {"1": {"source": "a", "title": "x"}}) == 1
        store.update_chunk.assert_called_once_with("1", "t", {"source": "a", "title": "x"})


@pytest.mark.unit
class TestStructures:
    def test_round_trip(self):
        structure = {
            "a.md": {"type": "text/markdown", "size_bytes": 1},
            "dir": {"sub": {"b.md": {"type": "text/markdown", "size_bytes": 2}}},
        }
        assert incremental.structure_from_files(incremental.structure_files(structure)) == structure

    def test_a_path_through_a_file_is_left_out(self):
        files = {"a": {"type": "t", "size_bytes": 1}, os.path.join("a", "b"): {"type": "t", "size_bytes": 2}}
        assert incremental.structure_from_files(files) == {"a": {"type": "t", "size_bytes": 1}}


@pytest.mark.unit
class TestChunkEdits:
    def _store(self, chunks):
        store = MagicMock(spec=["get_chunks", "delete_chunk", "add_chunk", "update_chunk"])
        store.get_chunks.return_value = chunks
        return store

    def test_ids_by_path_come_from_one_listing(self):
        store = self._store([
            {"doc_id": "1", "metadata": {"source": "a"}},
            {"doc_id": "2", "metadata": {"source": "b"}},
            {"doc_id": "3", "metadata": {"source": "a"}},
        ])
        assert incremental.chunk_ids_by_path(store, ["a", "x"]) == {"a": ["1", "3"]}
        store.get_chunks.assert_called_once()

    def test_a_chunk_added_by_hand_is_never_one_of_its_files_chunks(self):
        """D23: a sync or re-ingest deletes a file's chunks by path; one added by hand stays."""
        hand = {"source": "a", "file_path": "a", "chunk_origin": "manual"}
        store = self._store([
            {"doc_id": "1", "metadata": {"source": "a", "file_path": "a"}},
            {"doc_id": "2", "metadata": hand},
        ])
        assert incremental.chunk_ids_by_path(store, ["a"]) == {"a": ["1"]}
        assert [c["doc_id"] for c in incremental.chunks_by_path(store)["a"]] == ["1"]
        assert incremental.manual_chunks(store) == [{"doc_id": "2", "metadata": hand}]

    def test_a_store_that_cannot_list_raises(self):
        with pytest.raises(NotImplementedError):
            incremental.chunk_ids_by_path(self._store(None), ["a"])

    def test_undeleted_chunks_are_reported_by_path(self):
        store = self._store([])
        store.delete_chunk.side_effect = [True, RuntimeError("down")]
        deleted, undeleted = incremental.delete_chunk_ids(store, {"a": ["1"], "b": ["2"]})
        assert (deleted, undeleted) == (1, {"b"})

    def test_a_store_without_metadata_rewrites_goes_through_update_chunk(self):
        store = self._store([{"doc_id": "1", "text": "t", "metadata": {"source": "a", "x": 1}}])
        count = incremental.rewrite_chunk_paths(store, {"a": (["1"], {"source": "b", "url": None})})
        assert count == 1
        store.update_chunk.assert_called_once_with("1", "t", {"source": "b", "x": 1})

    def test_changes_can_be_worked_out_from_each_chunks_metadata(self):
        store = self._store([
            {"doc_id": "1", "text": "t", "metadata": {"source": "a", "title": "Own"}},
            {"doc_id": "2", "text": "u", "metadata": {"source": "a", "title": "a"}},
        ])
        seen = []

        def changes(meta):
            seen.append(dict(meta))
            return {"source": "b", "title": meta["title"] if meta["title"] != "a" else "b"}

        assert incremental.rewrite_chunk_paths(store, {"a": (["1", "2"], changes)}) == 2
        assert [call.args for call in store.update_chunk.call_args_list] == [
            ("1", "t", {"source": "b", "title": "Own"}), ("2", "u", {"source": "b", "title": "b"}),
        ]
        assert [meta["source"] for meta in seen] == ["a", "a"]


class TestConnectorRecord:
    def test_a_file_with_a_key_of_its_own_keeps_it_in_its_record(self):
        from docsgpt.parser.connectors.base import FileEntry

        assert incremental.connector_record(FileEntry(id="page:1", path="P.html", key="c:S:1"), 3) == {
            "path": "P.html", "version": None, "url": None, "tokens": 3, "key": "c:S:1",
            "facts": incremental.NO_FACTS_TAG,
        }
        assert "key" not in incremental.connector_record(FileEntry(id="f1", path="a.md"))


@pytest.mark.unit
class TestListedFacts:
    """Step 9a's note (M06b): an unchanged file whose listed facts differ from its record's is refreshed."""

    def test_new_facts_at_the_same_version_are_a_metadata_only_move(self):
        entry = FileEntry(id="a", path="a.md", version="v1", author="Ada", mime_type="text/markdown")
        plan = incremental.plan_connector_sync({"a": _record("a.md")}, SelectionListing([entry]), {})
        assert [(r["path"], e.path) for r, e in plan.moved] == [("a.md", "a.md")]
        assert incremental.facts_only(*plan.moved[0]) and plan.to_download() == []

    def test_a_record_with_the_listed_facts_is_unchanged(self):
        entry = FileEntry(id="a", path="a.md", version="v1", author="Ada")
        plan = incremental.plan_connector_sync(
            {"a": incremental.connector_record(entry, 5)}, SelectionListing([entry]), {},
        )
        assert plan.empty and plan.unchanged == 1

    def test_a_file_listed_with_no_facts_needs_no_refresh_from_an_old_record(self):
        plan = incremental.plan_connector_sync({"a": _record("a.md")}, SelectionListing([_entry("a", "a.md")]), {})
        assert plan.empty


class _Store:
    """A real ``BaseVectorStore`` subclass held in a dict, built lazily so the import stays local."""

    @staticmethod
    def make(add_failures=0, overrides_add_chunks=False, split_over=None):
        """A store; with ``split_over``, a text longer than that is written as two rows, as Milvus does."""
        from docsgpt.vectorstore.base import BaseVectorStore

        class Store(BaseVectorStore):
            def __init__(self):
                super().__init__()
                self.chunks = {}
                self.writes = []
                self.failures_left = add_failures

            def search(self, *a, **k):
                return []

            def add_texts(self, texts, metadatas=None, *a, **k):
                if self.failures_left:
                    self.failures_left -= 1
                    raise RuntimeError("429")
                self.writes.append(len(texts))
                ids = []
                for text, meta in zip(texts, metadatas):
                    halves = [text[: split_over], text[split_over:]] if split_over and len(text) > split_over else [text]
                    for half in halves:
                        cid = str(len(self.chunks) + 1)
                        self.chunks[cid] = {"doc_id": cid, "text": half, "metadata": dict(meta)}
                        ids.append(cid)
                return ids

            def get_chunks(self, *a, **k):
                return list(self.chunks.values())

            def delete_chunk(self, cid, *a, **k):
                return self.chunks.pop(cid, None) is not None

            def update_chunks_metadata(self, updates):
                return 0

        if overrides_add_chunks:
            Store.add_chunks = lambda self, texts, metadatas=None: self.add_texts(texts, metadatas)
        if split_over:
            Store.rows_for = lambda self, texts: sum(2 if len(t) > split_over else 1 for t in texts)
        return Store()


@pytest.mark.unit
class TestBatchedWrites:
    def test_adds_go_in_embedding_batches_with_the_source_stamped(self, monkeypatch):
        store = _Store.make()
        count = incremental.add_chunks(store, [(f"t{i}", {"source": "a"}) for i in range(5)], source_id="s1", batch=2)
        assert count == 5 and store.writes == [2, 2, 1]
        assert all(c["metadata"]["source_id"] == "s1" for c in store.chunks.values())

    def test_a_store_with_its_own_add_chunks_is_written_once(self):
        store = _Store.make(overrides_add_chunks=True)
        incremental.add_chunks(store, [(f"t{i}", {}) for i in range(5)], batch=2)
        assert store.writes == [5]

    def test_a_failed_batch_is_retried_with_backoff(self, monkeypatch):
        waits = []
        monkeypatch.setattr(incremental, "_sleep", waits.append)
        store = _Store.make(add_failures=2)
        assert incremental.add_chunks(store, [("t", {})]) == 1
        assert waits == [incremental.ADD_RETRY_SECONDS, incremental.ADD_RETRY_SECONDS * 2]

    def test_a_batch_that_keeps_failing_raises(self, monkeypatch):
        monkeypatch.setattr(incremental, "_sleep", lambda s: None)
        with pytest.raises(RuntimeError):
            incremental.add_chunks(_Store.make(add_failures=incremental.ADD_TRIES), [("t", {})])

    def test_a_text_the_store_splits_into_rows_is_a_complete_write(self, monkeypatch):
        monkeypatch.setattr(incremental, "_sleep", lambda s: None)
        store = _Store.make(split_over=5)
        chunks = [("long text", {"source": "a"}), ("short", {"source": "b"}), ("tiny", {"source": "c"})]

        assert incremental.add_chunks(store, chunks, batch=2) == 3

        assert store.writes == [2, 1]
        assert sorted(c["text"] for c in store.chunks.values()) == ["long ", "short", "text", "tiny"]

    def test_a_write_short_of_its_rows_raises_and_removes_what_it_left(self, monkeypatch):
        monkeypatch.setattr(incremental, "_sleep", lambda s: None)
        store = _Store.make(split_over=5)
        store.add_texts(["kept"], [{"source": "z"}])
        real = store.add_texts

        def short(texts, metadatas=None, *a, **k):
            return real(texts, metadatas)[:-1]  # one row's id missing from the reply

        monkeypatch.setattr(store, "add_texts", short)
        with pytest.raises(RuntimeError, match="added 1 of 2"):
            incremental.add_chunks(store, [("long text", {"source": "a"})])

        assert [c["text"] for c in store.chunks.values()] == ["kept"]

    def test_a_short_delete_names_the_paths_left(self, monkeypatch):
        store = _Store.make()
        store.add_texts(["a", "b"], [{"source": "a"}, {"source": "b"}])
        monkeypatch.setattr(store, "delete_chunks", lambda ids: (store.chunks.pop("1"), 1)[1])
        deleted, left = incremental.delete_chunk_ids(store, {"a": ["1"], "b": ["2"]})
        assert (deleted, left) == (1, {"b"})

    def test_a_short_rewrite_raises(self):
        store = _Store.make()
        store.add_texts(["a"], [{"source": "a"}])
        with pytest.raises(RuntimeError):
            incremental.rewrite_chunk_paths(store, {"a": (["1"], {"source": "b"})})


@pytest.mark.unit
class TestRetryRules:
    def test_a_failure_under_other_parse_settings_is_due_a_retry(self):
        failed = incremental.FailedFile(id="a", path="a", version="v1", kind="permanent", parse_key="old")
        assert not failed.retryable("old")
        assert failed.retryable("new")

    def test_files_trading_paths_are_both_downloaded_again(self):
        manifest = {"A": _record("a.md"), "B": _record("b.md")}
        listing = SelectionListing([_entry("A", "b.md"), _entry("B", "a.md")])
        plan = incremental.plan_connector_sync(manifest, listing, {})
        assert sorted(e.id for _, e in plan.changed) == ["A", "B"] and plan.moved == []

    def test_a_file_moving_onto_a_removed_ones_path_is_downloaded_again(self):
        manifest = {"A": _record("a.md"), "B": _record("b.md")}
        plan = incremental.plan_connector_sync(manifest, SelectionListing([_entry("A", "b.md")]), {})
        assert [e.id for _, e in plan.changed] == ["A"] and [fid for fid, _ in plan.removed] == ["B"]

    def test_retry_failed_tries_every_failed_file(self):
        failed = {"a": incremental.FailedFile(id="a", path="a.md", version="v1", kind="permanent")}
        listing = SelectionListing([_entry("a", "a.md")])
        assert incremental.plan_connector_sync({}, listing, failed).empty
        assert [e.id for e in incremental.plan_connector_sync({}, listing, failed, retry_failed=True).added] == ["a"]


@pytest.mark.unit
class TestEdges:
    def test_settings_key_hashes_text_that_is_not_json(self):
        assert incremental.settings_key("not json", 1) != incremental.settings_key("other", 1)

    def test_a_garbled_attempt_count_reads_as_one(self):
        assert incremental.FailedFile.from_dict({"id": "a", "attempts": "many"}).attempts == 1

    def test_stored_failed_files_read_the_manifest_then_remote_data(self):
        listed = [{"id": "a", "path": "a.md"}]
        assert set(incremental.stored_failed_files({}, {"failed": listed})) == {"a"}
        assert set(incremental.stored_failed_files({}, json.dumps({"failed": listed}))) == {"a"}
        assert set(incremental.stored_failed_files({"failed_files": listed}, "not json")) == {"a"}
        assert incremental.stored_failed_files(None, None) == {}

    def test_a_manifest_whose_files_are_not_a_mapping_is_not_used(self):
        raw = {"format": incremental.MANIFEST_FORMAT, "kind": "connector", "settings": "k", "files": []}
        assert incremental.load_manifest(raw, "connector", "k") is None

    def test_a_stuck_file_at_a_new_path_keeps_its_chunks_moving(self):
        failure = incremental.FailedFile(id="a", path="a.md", version="v2", kind="permanent")
        listing = SelectionListing([_entry("a", "moved/a.md", "v2")])
        plan = incremental.plan_connector_sync({"a": _record("a.md", "v1")}, listing, {"a": failure})
        assert [e.path for _, e in plan.moved] == ["moved/a.md"] and not plan.changed

    def test_a_stuck_file_in_place_is_left_alone(self):
        failure = incremental.FailedFile(id="a", path="a.md", version="v2", kind="permanent")
        listing = SelectionListing([_entry("a", "a.md", "v2")])
        plan = incremental.plan_connector_sync({"a": _record("a.md", "v1")}, listing, {"a": failure})
        assert plan.empty and plan.unchanged == 1

    def test_structure_files_of_something_else_is_empty(self):
        assert incremental.structure_files(["not", "a", "dict"]) == {}

    def test_structure_from_files_skips_an_empty_path(self):
        assert incremental.structure_from_files({"": {"type": "t", "size_bytes": 1}}) == {}

    def test_a_delete_that_raises_lists_what_is_left(self, monkeypatch):
        store = _Store.make()
        store.add_texts(["a"], [{"source": "a"}])
        monkeypatch.setattr(store, "delete_chunks", lambda ids: (_ for _ in ()).throw(RuntimeError("down")))
        assert incremental.delete_chunk_ids(store, {"a": ["1"]}) == (0, {"a"})

    def test_a_delete_whose_relisting_fails_counts_every_path(self, monkeypatch):
        store = _Store.make()
        monkeypatch.setattr(store, "delete_chunks", lambda ids: 0)
        monkeypatch.setattr(store, "get_chunks", lambda: (_ for _ in ()).throw(RuntimeError("down")))
        assert incremental.delete_chunk_ids(store, {"a": ["1"], "b": ["2"]}) == (0, {"a", "b"})

    def test_the_retry_sleep_waits(self, monkeypatch):
        import time

        slept = []
        monkeypatch.setattr(time, "sleep", slept.append)
        incremental._sleep(1.5)
        assert slept == [1.5]


@pytest.mark.unit
class TestAmbiguousCommit:
    def test_a_batch_that_landed_with_its_reply_lost_is_not_added_twice(self, monkeypatch):
        monkeypatch.setattr(incremental, "_sleep", lambda s: None)
        store = _Store.make()
        real = store.add_texts
        state = {"lost": True}

        def add_texts(texts, metadatas=None, *a, **k):
            ids = real(texts, metadatas)
            if state["lost"] and any(m.get("source") == "b" for m in metadatas):
                state["lost"] = False
                raise RuntimeError("commit reply lost")
            return ids

        monkeypatch.setattr(store, "add_texts", add_texts)
        incremental.add_chunks(store, [("one", {"source": "a"}), ("two", {"source": "b"}), ("three", {"source": "b"})],
                               batch=1)
        texts = sorted(c["text"] for c in store.chunks.values())
        assert texts == ["one", "three", "two"]


    def test_a_cleanup_that_leaves_strays_stops_the_retry(self, monkeypatch):
        monkeypatch.setattr(incremental, "_sleep", lambda s: None)
        store = _Store.make()
        real = store.add_texts
        calls = {"n": 0}

        def add_texts(texts, metadatas=None, *a, **k):
            calls["n"] += 1
            real(texts, metadatas)
            raise RuntimeError("commit reply lost")

        monkeypatch.setattr(store, "add_texts", add_texts)
        monkeypatch.setattr(store, "delete_chunks", lambda ids: 0)  # reports nothing deleted, deletes nothing
        with pytest.raises(RuntimeError, match="not retrying"):
            incremental.add_chunks(store, [("one", {"source": "a"})])
        assert calls["n"] == 1 and len(store.chunks) == 1


def _sized(fid, path, version="v1", size=None):
    return FileEntry(id=fid, path=path, version=version, size=size, mime_type="text/plain")


def _over(fid, path, version="v1", limit=100, tokens=None, room=10, estimate=None):
    return incremental.SkippedFile(
        id=fid, path=path, version=version, reason=incremental.OVER_LIMIT, limit=limit, tokens=tokens, room=room,
        estimate=estimate,
    )


@pytest.mark.unit
class TestSkippedFiles:
    def test_a_record_round_trips_through_the_manifest(self):
        skipped = {"b": _over("b", "b.pdf", limit=100, tokens=140), "a": _over("a", "a.pdf", limit=100)}
        manifest = incremental.build_manifest("connector", "k", {}, skipped=skipped)
        assert manifest["skipped"] == [
            {"id": "a", "path": "a.pdf", "version": "v1", "reason": "over_limit", "limit": 100, "room": 10},
            {
                "id": "b", "path": "b.pdf", "version": "v1", "reason": "over_limit", "limit": 100, "tokens": 140,
                "room": 10,
            },
        ]
        assert incremental.stored_skipped_files(manifest) == skipped
        assert incremental.stored_skipped_files(json.dumps(manifest)) == skipped

    def test_a_manifest_without_skips_has_no_such_key(self):
        assert "skipped" not in incremental.build_manifest("connector", "k", {}, skipped={})
        assert incremental.stored_skipped_files({"files": {}}) == {}
        assert incremental.stored_skipped_files(None) == {}

    def test_unreadable_records_are_dropped(self):
        raw = [{"id": "a", "reason": "over_limit", "limit": True, "tokens": "many", "room": []}, {"id": "b"}, "x", None]
        (only,) = incremental.load_skipped_files(raw).values()
        assert (only.id, only.limit, only.tokens, only.room, only.version) == ("a", None, None, None, None)

    def test_records_of_one_reason(self):
        other = incremental.SkippedFile(id="o", path="o.pdf", version="v1", reason="ocr_budget")
        skipped = {"a": _over("a", "a.pdf"), "o": other}
        assert incremental.skipped_for(skipped, incremental.OVER_LIMIT) == {"a": skipped["a"]}


@pytest.mark.unit
class TestPlanWithSkippedFiles:
    """A file left out as over the token limit is not planned again until something changes."""

    # Recorded as listed (``connector_record``): the facts a listing gives match, so nothing is refreshed.
    MANIFEST = {
        "a": incremental.connector_record(_sized("a", "a.txt"), 60),
        "b": incremental.connector_record(_sized("b", "b.txt"), 30),
    }

    def _plan(self, entries, skipped, limit=100, manifest=None, complete=True, failed=None, retry_reasons=()):
        listing = SelectionListing(entries=entries, complete=complete)
        return incremental.plan_connector_sync(
            self.MANIFEST if manifest is None else manifest, listing, failed or {},
            skipped=skipped, token_limit=limit, retry_reasons=retry_reasons,
        )

    def _entries(self, *extra):
        return [_sized("a", "a.txt"), _sized("b", "b.txt"), *extra]

    def test_a_skipped_file_is_neither_added_nor_downloaded(self):
        plan = self._plan(self._entries(_sized("big", "big.pdf", size=4000)), {"big": _over("big", "big.pdf")})
        assert plan.empty and plan.to_download() == []
        assert plan.unchanged == 3
        assert plan.skipped == {"big": _over("big", "big.pdf")}

    def test_a_new_version_is_read_again(self):
        plan = self._plan(
            self._entries(_sized("big", "big.pdf", version="v2", size=4000)), {"big": _over("big", "big.pdf")},
        )
        assert [e.id for e in plan.added] == ["big"] and plan.skipped == {}

    def test_a_file_without_a_version_is_read_again(self):
        plan = self._plan(
            self._entries(_sized("big", "big.pdf", version=None, size=4000)), {"big": _over("big", "big.pdf")},
        )
        assert [e.id for e in plan.added] == ["big"]

    @pytest.mark.parametrize("limit", [101, 0])
    def test_a_raised_or_lifted_limit_readmits_every_skipped_file(self, limit):
        skipped = {"big": _over("big", "big.pdf", limit=100), "huge": _over("huge", "huge.pdf", limit=100)}
        plan = self._plan(
            self._entries(_sized("big", "big.pdf", size=4000), _sized("huge", "huge.pdf", size=9000)),
            skipped, limit=limit,
        )
        assert sorted(e.id for e in plan.added) == ["big", "huge"] and plan.skipped == {}

    def test_a_lowered_limit_readmits_nothing(self):
        plan = self._plan(
            self._entries(_sized("big", "big.pdf", size=4000)), {"big": _over("big", "big.pdf", limit=100)}, limit=95,
        )
        assert plan.empty and "big" in plan.skipped

    def test_removing_files_makes_room_for_a_skipped_one(self):
        # ``a`` (60 tokens) left the selection: 70 of the 100 are free, and the skipped file took 65.
        plan = self._plan(
            [_sized("b", "b.txt"), _sized("big", "big.pdf", size=4000)],
            {"big": _over("big", "big.pdf", tokens=65)},
        )
        assert [fid for fid, _ in plan.removed] == ["a"]
        assert [e.id for e in plan.added] == ["big"]

    def test_room_is_given_out_in_listing_order_until_it_runs_out(self):
        skipped = {fid: _over(fid, f"{fid}.pdf", tokens=40) for fid in ("s1", "s2")}
        plan = self._plan(
            [_sized("b", "b.txt"), _sized("s1", "s1.pdf"), _sized("s2", "s2.pdf")], skipped,
        )
        # 70 free: the first 40-token file fits, the second does not.
        assert [e.id for e in plan.added] == ["s1"] and set(plan.skipped) == {"s2"}

    def test_a_file_never_read_is_not_read_on_its_listed_size(self):
        # 10 tokens are free, as when it was left out. Its 20 listed bytes
        # estimate to 5 tokens, but an estimate is not grounds to download it
        # on every sync.
        entries = self._entries(_sized("small", "small.txt", size=20))
        plan = self._plan(entries, {"small": _over("small", "small.txt", room=10)})
        assert plan.empty and set(plan.skipped) == {"small"}

    def test_a_file_never_read_is_due_once_there_is_more_room(self):
        # ``b`` (30 tokens) left the selection: 40 tokens are free where 10 were.
        skipped = {"s1": _over("s1", "s1.txt", room=10), "s2": _over("s2", "s2.txt", room=10)}
        plan = self._plan(
            [_sized("a", "a.txt"), _sized("s1", "s1.txt", size=20), _sized("s2", "s2.txt", size=20)], skipped,
        )
        assert [e.id for e in plan.added] == ["s1", "s2"] and plan.skipped == {}

    def test_a_file_never_read_with_no_room_recorded_is_tried_once(self):
        plan = self._plan(
            self._entries(_sized("small", "small.txt", size=20)), {"small": _over("small", "small.txt", room=None)},
        )
        assert [e.id for e in plan.added] == ["small"]

    def test_a_file_bigger_than_the_whole_limit_is_never_due_for_room(self):
        # Everything else left the selection: the whole limit is free, and it still cannot fit.
        plan = self._plan([_sized("big", "big.pdf")], {"big": _over("big", "big.pdf", tokens=140)})
        assert plan.added == [] and set(plan.skipped) == {"big"}
        assert sorted(fid for fid, _ in plan.removed) == ["a", "b"]

    def test_a_file_skipped_on_its_listed_size_is_not_read_when_room_grows(self):
        skipped = {"big": _over("big", "big.pdf", estimate=900, room=10)}
        plan = self._plan([_sized("big", "big.pdf", size=4000)], skipped)
        assert plan.added == [] and plan.skipped == skipped

    @pytest.mark.parametrize("change", ["limit", "version"])
    def test_a_file_skipped_on_its_listed_size_is_looked_at_again_when_it_or_the_limit_changes(self, change):
        skipped = {"big": _over("big", "big.pdf", estimate=900)}
        entry = _sized("big", "big.pdf", version="v2" if change == "version" else "v1", size=4000)
        plan = self._plan(self._entries(entry), skipped, limit=1000 if change == "limit" else 100)
        assert [e.id for e in plan.added] == ["big"]

    def test_the_estimate_round_trips(self):
        skipped = {"big": _over("big", "big.pdf", estimate=900)}
        manifest = incremental.build_manifest("connector", "k", {}, skipped=skipped)
        assert manifest["skipped"][0]["estimate"] == 900
        assert incremental.stored_skipped_files(manifest) == skipped

    def test_no_room_at_all_reads_nothing(self):
        manifest = {
            "a": incremental.connector_record(_sized("a", "a.txt"), 60),
            "b": incremental.connector_record(_sized("b", "b.txt"), 40),
        }
        plan = self._plan(
            self._entries(_sized("small", "small.txt", size=20)), {"small": _over("small", "small.txt")},
            manifest=manifest,
        )
        assert plan.empty

    def test_a_changed_file_is_due_by_what_its_new_version_adds(self):
        # 10 tokens free; the new version came to 65 where the indexed one holds 60.
        entries = self._entries()
        entries[0] = _sized("a", "a.txt", version="v2")
        plan = self._plan(entries, {"a": _over("a", "a.txt", version="v2", tokens=65)})
        assert [e.id for _, e in plan.changed] == ["a"]

    def test_a_changed_file_whose_new_version_did_not_fit_keeps_its_old_one(self):
        manifest = {**self.MANIFEST, "c": _record("c.txt", version="v1", tokens=10)}
        entries = self._entries(_sized("c", "c.txt", version="v2", size=4000))
        plan = self._plan(entries, {"c": _over("c", "c.txt", version="v2", tokens=500)}, manifest=manifest)
        assert plan.empty and plan.unchanged == 3 and "c" in plan.skipped

    def test_a_skipped_file_that_moved_keeps_its_skip_at_the_new_path(self):
        plan = self._plan(
            self._entries(_sized("big", "Archive/big.pdf", size=4000)), {"big": _over("big", "big.pdf")},
        )
        assert plan.empty and plan.skipped["big"].path == os.path.join("Archive", "big.pdf")

    def test_a_skipped_file_no_longer_listed_is_forgotten(self):
        plan = self._plan(self._entries(), {"big": _over("big", "big.pdf")})
        assert plan.empty and plan.skipped == {}

    def test_an_incomplete_listing_keeps_the_skips_it_could_not_see(self):
        plan = self._plan(self._entries(), {"big": _over("big", "big.pdf")}, complete=False)
        assert plan.skipped == {"big": _over("big", "big.pdf")}

    def test_a_skipped_file_put_off_by_an_incomplete_listing_keeps_its_skip(self):
        """It moved to a path an unseen indexed file may still hold: not looked at now, and not forgotten."""
        manifest = {**self.MANIFEST, "unseen": _record("Archive/big.pdf", tokens=5)}
        plan = self._plan(
            self._entries(_sized("big", "Archive/big.pdf", size=4000)), {"big": _over("big", "big.pdf")},
            manifest=manifest, complete=False,
        )
        assert plan.deferred == 1 and not plan.added
        assert plan.skipped["big"] == _over("big", "Archive/big.pdf")

    def test_a_skip_for_another_reason_is_held_until_its_file_changes(self):
        other = incremental.SkippedFile(id="o", path="o.pdf", version="v1", reason="ocr_budget")
        held = self._plan(self._entries(_sized("o", "o.pdf")), {"o": other}, limit=0)
        assert held.empty and held.skipped == {"o": other}

    def test_a_file_waiting_for_ocr_is_read_once_ocr_may_run_again(self):
        waiting = {
            "scan": incremental.SkippedFile(id="scan", path="scan.pdf", version="v1", reason=incremental.OCR_BUDGET),
            "team": incremental.SkippedFile(id="team", path="team.pdf", version="v1", reason=incremental.NO_PAYER),
        }
        entries = self._entries(_sized("scan", "scan.pdf"), _sized("team", "team.pdf"))

        held = self._plan(entries, waiting, limit=0)
        assert held.empty and held.skipped == waiting

        plan = self._plan(entries, waiting, limit=0, retry_reasons=incremental.OCR_REASONS)
        assert sorted(e.id for e in plan.added) == ["scan", "team"] and plan.skipped == {}

        only_budget = self._plan(entries, waiting, limit=0, retry_reasons=[incremental.OCR_BUDGET])
        assert [e.id for e in only_budget.added] == ["scan"] and set(only_budget.skipped) == {"team"}

    def test_a_file_indexed_without_its_scanned_pages_is_read_again_in_place(self):
        # ``a`` is indexed from its text layer; its scanned pages wait for OCR.
        waiting = {"a": incremental.SkippedFile(id="a", path="a.txt", version="v1", reason=incremental.OCR_BUDGET)}

        held = self._plan(self._entries(), waiting)
        assert held.empty and held.unchanged == 2

        plan = self._plan(self._entries(), waiting, retry_reasons=incremental.OCR_REASONS)
        assert [e.id for _, e in plan.changed] == ["a"] and plan.added == [] and plan.skipped == {}

    def test_a_new_version_of_a_file_waiting_for_ocr_is_read_whatever_the_balance(self):
        waiting = {"scan": incremental.SkippedFile(id="scan", path="scan.pdf", version="v1", reason="ocr_budget")}
        plan = self._plan(self._entries(_sized("scan", "scan.pdf", version="v2")), waiting)
        assert [e.id for e in plan.added] == ["scan"]

    def test_the_manifest_reasons_of_a_refusal(self):
        assert incremental.ocr_skip_reason("budget") == incremental.OCR_BUDGET == "ocr_budget"
        assert incremental.ocr_skip_reason("no_payer") == incremental.NO_PAYER == "no_payer"
        assert incremental.ocr_skip_reason("off") == incremental.OCR_OFF == "ocr_off"
        assert incremental.OCR_REASONS == ("ocr_budget", "no_payer", "ocr_off")
        waiting = {"s": incremental.SkippedFile(id="s", path="s.pdf", version="v1", reason="ocr_budget")}
        assert incremental.build_manifest("connector", "k", {}, skipped=waiting)["skipped"] == [
            {"id": "s", "path": "s.pdf", "version": "v1", "reason": "ocr_budget"},
        ]

    def test_without_skips_the_plan_is_as_before(self):
        entries = self._entries(_sized("new", "new.txt"))
        listing = SelectionListing(entries=entries)
        assert incremental.plan_connector_sync(self.MANIFEST, listing, {}) == self._plan(entries, {})
