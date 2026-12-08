"""Tests for docsgpt/api/user/sources/chunks.py."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask


@pytest.fixture
def app():
    return Flask(__name__)


@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    # Writes too: an add writes the source's mark before its chunk, and stops when it can't.
    with patch(
        "docsgpt.api.user.sources.chunks.db_readonly", _yield
    ), patch("docsgpt.api.user.sources.chunks.db_session", _yield):
        yield


def _yield_conn(conn):
    @contextmanager
    def _yield():
        yield conn

    return _yield


def _seed_source(pg_conn, user="u", name="src"):
    from docsgpt.storage.db.repositories.sources import SourcesRepository
    return SourcesRepository(pg_conn).create(name, user_id=user)


class TestResolveSource:
    def test_missing_raises_404(self, pg_conn):
        from docsgpt.api.user.resource_access import AccessDenied
        from docsgpt.api.user.sources.chunks import _resolve_source
        with _patch_db(pg_conn), pytest.raises(AccessDenied) as exc:
            _resolve_source("00000000-0000-0000-0000-000000000000", "u")
        assert exc.value.status == 404

    def test_returns_source_when_found(self, pg_conn):
        from docsgpt.api.user.sources.chunks import _resolve_source

        src = _seed_source(pg_conn, user="u-resolve")
        with _patch_db(pg_conn):
            got = _resolve_source(str(src["id"]), "u-resolve")
        assert got is not None
        assert str(got["id"]) == str(src["id"])

    def test_team_viewer_can_read_not_edit(self, pg_conn):
        from docsgpt.api.user.resource_access import AccessDenied
        from docsgpt.api.user.sources.chunks import _resolve_source
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner, viewer = "u-resolve-owner", "u-resolve-viewer"
        src = _seed_source(pg_conn, user=owner)
        team = TeamsRepository(pg_conn).create("Acme", "acme-chunks", owner)
        TeamMembersRepository(pg_conn).add_member(team["id"], viewer, role="team_member")
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", str(src["id"]), owner_id=owner, granted_by=owner,
            access_level="viewer",
        )
        with _patch_db(pg_conn):
            got = _resolve_source(str(src["id"]), viewer)
            with pytest.raises(AccessDenied) as edit:
                _resolve_source(str(src["id"]), viewer, "edit")
            with pytest.raises(AccessDenied) as stranger:
                _resolve_source(str(src["id"]), "u-resolve-stranger")
        assert str(got["id"]) == str(src["id"])
        assert edit.value.status == 403
        assert stranger.value.status == 404


class TestChunkMatchesPath:
    @pytest.mark.parametrize("metadata, path", [
        ({"source": "/a/b/file.txt"}, "b/file.txt"),
        ({"source": "file.txt"}, "file.txt"),
        ({"source": "https://x.io/guides/setup", "file_path": "guides/setup.md"}, "guides/setup.md"),
        ({"source": "https://github.com/o/r/blob/main/web/app.py", "title": "web/app.py"}, "web/app.py"),
        ({"source": "s3://bkt/docs/a.pdf", "key": "docs/a.pdf", "title": "a.pdf"}, "docs/a.pdf"),
        # Web and Reddit chunks carry no file_path/key: the tree keys them by title.
        ({"source": "https://docs.docsgpt.cloud/", "title": "Home - DocsGPT"}, "Home - DocsGPT"),
        ({"source": "https://reddit.com/r/x/comments/1", "title": "A post"}, "A post"),
        # A hand-added chunk tied to a document by its id alone names it by the document's path.
        ({"path": "guide/a.md", "chunk_origin": "manual"}, "guide/a.md"),
        # Where an old upload was stored ends with its tree path, stamped with that storage path or not.
        ({"source": "inputs/local/u1/job/report.pdf", "path": "inputs/local/u1/job/report.pdf", "doc_id": "x"},
         "report.pdf"),
        ({"source": "/tmp/abc/report.pdf"}, "report.pdf"),
        ({"source": "/tmp/abc/report.pdf", "path": "tmp/abc/report.pdf", "doc_id": "x"}, "report.pdf"),
        # An older wiki chunk names its page with a leading slash.
        ({"source": "/guides/x.md", "file_path": "guides/x.md"}, "guides/x.md"),
    ])
    def test_matches(self, metadata, path):
        from docsgpt.api.user.sources.chunks import _chunk_matches_path
        assert _chunk_matches_path(metadata, path)

    @pytest.mark.parametrize("metadata, path", [
        ({"source": "/other.txt"}, "b/file.txt"),
        # Suffixes only match at a path boundary.
        ({"source": "docs/data.md"}, "a.md"),
        # Title only stands in for remote chunks the tree could not key by file_path/key.
        ({"source": "docs/readme.md", "title": "Readme"}, "Readme"),
        ({"source": "s3://bkt/docs/a.pdf", "key": "docs/a.pdf", "title": "Report"}, "Report"),
        ({"source": "https://x.io/a", "file_path": "a.md", "title": "A"}, "A"),
        ({"source": "/guides/x.md", "file_path": "guides/x.md"}, "x.md"),
        # A file with a relative path is that file only, never a same-named one at the root.
        ({"path": "guides/setup.md", "filename": "setup.md", "doc_id": "x", "chunk_origin": "manual"}, "setup.md"),
        ({"path": "guides/setup.md", "source": "guides/setup.md", "doc_id": "x"}, "setup.md"),
        # A GitHub repository's root README.md is not docs/README.md, whose address ends with it.
        ({"source": "https://github.com/o/r/blob/main/docs/README.md", "file_path": "docs/README.md",
          "path": "docs/README.md", "doc_id": "x"}, "README.md"),
        # An S3 bucket's root a.pdf is not docs/a.pdf.
        ({"source": "s3://bkt/docs/a.pdf", "key": "docs/a.pdf", "path": "docs/a.pdf"}, "a.pdf"),
        ({"source": "s3://bkt/docs/a.pdf", "key": "docs/a.pdf"}, "a.pdf"),
    ])
    def test_rejects(self, metadata, path):
        from docsgpt.api.user.sources.chunks import _chunk_matches_path
        assert not _chunk_matches_path(metadata, path)

    def test_a_wiki_page_under_a_folder_that_looks_like_old_storage_is_that_page_only(self):
        """A wiki page's tree path can have the old upload folder's layout; it is the page's path, not storage."""
        from docsgpt.api.user.sources.chunks import _chunk_matches_path

        page = "inputs/team/notes/plan.md"
        metadata = {"source": page, "file_path": page, "path": page, "doc_id": "x", "page_id": "p1"}
        assert _chunk_matches_path(metadata, page)
        assert not _chunk_matches_path(metadata, "plan.md")
        assert not _chunk_matches_path(metadata, "notes/plan.md")

    def test_a_hand_added_chunk_of_a_nested_file_is_not_attached_to_a_root_file_of_its_name(self):
        """The file tree's "Added by hand" group matches as the chunk listing does."""
        from docsgpt.api.user.sources.chunks import manual_chunk_counts, unattached_manual_chunks

        tree = {"README.md": {"type": "text/markdown"}, "a.pdf": {"type": "application/pdf"}}
        readme = {"source": "https://github.com/o/r/blob/main/docs/README.md", "file_path": "docs/README.md",
                  "path": "docs/README.md", "chunk_origin": "manual"}
        legacy = {"source": "inputs/local/u1/job/a.pdf", "path": "inputs/local/u1/job/a.pdf", "chunk_origin": "manual"}
        chunks = [{"text": "r", "metadata": readme}, {"text": "l", "metadata": legacy}]

        assert unattached_manual_chunks(chunks, tree) == [chunks[0]]
        assert manual_chunk_counts([readme, legacy], tree)["unattached"] == 1


def test_parent_text_is_cleared_from_siblings_after_chunk_change_or_delete():
    from docsgpt.api.user.sources.chunks import _drop_sibling_parent_text

    parent = "parent with public SECRET-4242 and sibling"
    chunks = [
        {"doc_id": "changed", "text": "public", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling", "text": "sibling", "metadata": {"parent_text": parent, "x": 1}},
        {"doc_id": "other", "text": "other", "metadata": {"parent_text": "other parent"}},
    ]
    store = MagicMock()

    _drop_sibling_parent_text(store, chunks, chunks[0], {"id": "source"}, exclude_id="changed")

    store.clear_parent_text.assert_called_once_with(["sibling"])


def test_parent_invalidation_remaps_fallback_store_chunk_ids():
    from docsgpt.api.user.sources.chunks import _drop_sibling_parent_text

    parent = "parent containing sibling"
    chunks = [
        {"doc_id": "changed", "text": "changed", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling", "text": "sibling", "metadata": {"parent_text": parent}},
    ]
    store = MagicMock()
    store.clear_parent_text.return_value = [("sibling", "sibling-new-id")]
    doc = {"id": "source", "config": {"retriever": "graphrag"}}

    with patch("docsgpt.api.user.sources.chunks._remap_graph_chunk") as remap:
        _drop_sibling_parent_text(store, chunks, chunks[0], doc, exclude_id="changed")

    store.clear_parent_text.assert_called_once_with(["sibling"])
    remap.assert_called_once_with(doc, "sibling", "sibling-new-id")


def test_parent_invalidation_applies_partial_remaps_before_reraising():
    from docsgpt.api.user.sources.chunks import _drop_sibling_parent_text
    from docsgpt.vectorstore.base import ParentClearError

    parent = "shared parent"
    chunks = [
        {"doc_id": "changed", "text": "changed", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling", "text": "child", "metadata": {"parent_text": parent}},
    ]
    store = MagicMock()
    store.clear_parent_text.side_effect = ParentClearError(
        [("sibling", "sibling-new")], RuntimeError("later sibling failed")
    )
    doc = {"id": "source", "config": {"retriever": "graphrag"}}

    with patch("docsgpt.api.user.sources.chunks._remap_graph_chunk") as remap:
        with pytest.raises(ParentClearError):
            _drop_sibling_parent_text(store, chunks, chunks[0], doc, exclude_id="changed")

    remap.assert_called_once_with(doc, "sibling", "sibling-new")


class _PartialParentClearStore:
    """Live-list store that re-ids one clear, then fails once and can be retried."""

    def __init__(self, chunks):
        self.chunks = chunks
        self.clear_calls = 0

    def get_chunks(self):
        return self.chunks

    def clear_parent_text(self, chunk_ids):
        from docsgpt.vectorstore.base import ParentClearError

        self.clear_calls += 1
        ids = list(chunk_ids)
        if self.clear_calls == 1:
            old_id = ids[0]
            chunk = next(chunk for chunk in self.chunks if chunk["doc_id"] == old_id)
            updated = {**chunk, "doc_id": f"{old_id}-new", "metadata": dict(chunk["metadata"])}
            updated["metadata"].pop("parent_text", None)
            self.chunks.remove(chunk)
            self.chunks.append(updated)
            raise ParentClearError([(old_id, updated["doc_id"])], RuntimeError("second sibling failed"))
        remaps = []
        for chunk_id in ids:
            chunk = next(chunk for chunk in self.chunks if chunk["doc_id"] == chunk_id)
            chunk["metadata"].pop("parent_text", None)
            remaps.append((chunk_id, chunk_id))
        return remaps

    def update_chunk(self, chunk_id, text, metadata):
        chunk = next(chunk for chunk in self.chunks if chunk["doc_id"] == chunk_id)
        chunk.update(text=text, metadata=metadata)
        return chunk_id

    def delete_chunk(self, chunk_id):
        before = len(self.chunks)
        self.chunks[:] = [chunk for chunk in self.chunks if chunk["doc_id"] != chunk_id]
        return len(self.chunks) < before


def _graph_source(pg_conn, user):
    from docsgpt.storage.db.repositories.sources import SourcesRepository
    from docsgpt.storage.db.source_config import SourceConfig

    return SourcesRepository(pg_conn).create(
        "g", user_id=user, config=SourceConfig.parse({}).graph_enabled()
    )


def _parent_group():
    parent = "public SECRET-4242 with sibling text"
    return [
        {"doc_id": "target", "text": "public SECRET-4242", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling-1", "text": "sibling one", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling-2", "text": "sibling two", "metadata": {"parent_text": parent}},
    ]


def test_edit_partial_clear_remaps_before_error_and_same_request_retries(app, pg_conn):
    from docsgpt.api.user.sources.chunks import UpdateChunk

    user = "u-parent-clear-retry-edit"
    src = _graph_source(pg_conn, user)
    store = _PartialParentClearStore(_parent_group())
    graph = MagicMock()
    payload = {"id": str(src["id"]), "chunk_id": "target", "text": "public"}

    def put():
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
        ), patch("docsgpt.graphrag.store.GraphStore", return_value=graph), app.test_request_context(
            "/api/update_chunk", method="PUT", json=payload
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            return UpdateChunk().put()

    first = put()
    assert first.status_code == 500
    graph.record_pending_chunk_remaps.assert_called_once_with(
        str(src["id"]), {"sibling-1": "sibling-1-new"}
    )
    assert next(c for c in store.chunks if c["doc_id"] == "target")["text"] == "public SECRET-4242"

    second = put()
    assert second.status_code == 200
    assert next(c for c in store.chunks if c["doc_id"] == "target")["text"] == "public"
    assert all("parent_text" not in c["metadata"] for c in store.chunks)
    assert "SECRET-4242" not in repr(store.chunks)


def test_delete_partial_clear_remaps_before_error_and_same_request_retries(app, pg_conn):
    from docsgpt.api.user.sources.chunks import DeleteChunk

    user = "u-parent-clear-retry-delete"
    src = _graph_source(pg_conn, user)
    store = _PartialParentClearStore(_parent_group())
    graph = MagicMock()

    def delete():
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
        ), patch("docsgpt.graphrag.store.GraphStore", return_value=graph), app.test_request_context(
            f"/api/delete_chunk?id={src['id']}&chunk_id=target", method="DELETE"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            return DeleteChunk().delete()

    first = delete()
    assert first.status_code == 500
    graph.record_pending_chunk_remaps.assert_called_once_with(
        str(src["id"]), {"sibling-1": "sibling-1-new"}
    )
    assert any(c["doc_id"] == "target" for c in store.chunks)

    second = delete()
    assert second.status_code == 200
    assert not any(c["doc_id"] == "target" for c in store.chunks)
    assert all("parent_text" not in c["metadata"] for c in store.chunks)
    graph.delete_chunks.assert_called_once_with(str(src["id"]), ["target"])


def test_edit_failure_at_final_save_keeps_retry_anchor(app):
    from docsgpt.api.user.sources.chunks import _update_chunk

    class FailsFirstSave(_PartialParentClearStore):
        def __init__(self, chunks):
            super().__init__(chunks)
            self.clear_calls = 1
            self.fail_save = True

        def update_chunk(self, chunk_id, text, metadata):
            if self.fail_save:
                self.fail_save = False
                raise RuntimeError("final edit failed")
            return super().update_chunk(chunk_id, text, metadata)

        def clear_parent_text(self, chunk_ids):
            self.clear_calls += 1
            for chunk_id in chunk_ids:
                chunk = next(c for c in self.chunks if c["doc_id"] == chunk_id)
                chunk["metadata"].pop("parent_text", None)
            return [(chunk_id, chunk_id) for chunk_id in chunk_ids]

    store = FailsFirstSave(_parent_group())
    with app.app_context(), patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store):
        failed = _update_chunk({"id": "source"}, "target", "public", None)
        target = next(c for c in store.chunks if c["doc_id"] == "target")
        assert failed.status_code == 500
        assert target["text"] == "public SECRET-4242"
        assert target["metadata"]["parent_text"] == "public SECRET-4242 with sibling text"

        retried = _update_chunk({"id": "source"}, "target", "public", None)

    assert retried.status_code == 200
    assert next(c for c in store.chunks if c["doc_id"] == "target")["text"] == "public"
    assert "SECRET-4242" not in repr(store.chunks)


def test_delete_failure_at_final_remove_keeps_retry_anchor(app):
    from docsgpt.api.user.sources.chunks import _drop_sibling_parent_text

    class FailsFirstDelete(_PartialParentClearStore):
        def __init__(self, chunks):
            super().__init__(chunks)
            self.clear_calls = 1
            self.fail_delete = True

        def clear_parent_text(self, chunk_ids):
            self.clear_calls += 1
            for chunk_id in chunk_ids:
                chunk = next(c for c in self.chunks if c["doc_id"] == chunk_id)
                chunk["metadata"].pop("parent_text", None)
            return [(chunk_id, chunk_id) for chunk_id in chunk_ids]

        def delete_chunk(self, chunk_id):
            if self.fail_delete:
                self.fail_delete = False
                raise RuntimeError("final delete failed")
            return super().delete_chunk(chunk_id)

    store = FailsFirstDelete(_parent_group())
    target = next(c for c in store.chunks if c["doc_id"] == "target")
    # Exercise the same clear-first/delete-last sequence used by the route.
    with pytest.raises(RuntimeError, match="final delete failed"):
        _drop_sibling_parent_text(store, store.get_chunks(), target, {"id": "source"})
        store.delete_chunk("target")

    assert target["metadata"]["parent_text"] == "public SECRET-4242 with sibling text"
    assert store.delete_chunk("target")
    assert not any("SECRET-4242" in c["text"] for c in store.chunks)


def test_text_edit_drops_parent_text_from_edited_chunk_and_siblings(app):
    from docsgpt.api.user.sources.chunks import _update_chunk

    parent = "public SECRET-4242 and sibling text"
    chunks = [
        {"doc_id": "edited", "text": "public SECRET-4242", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling", "text": "sibling text", "metadata": {"parent_text": parent}},
    ]
    store = MagicMock()
    store.get_chunks.return_value = chunks
    store.update_chunk.return_value = "edited"
    store.clear_parent_text.return_value = []
    with app.app_context(), patch(
        "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
    ):
        response = _update_chunk(
            {"id": "source"}, "edited", "public", {"parent_text": "replacement metadata"}
        )

    assert response.status_code == 200
    edited_metadata = store.update_chunk.call_args.args[2]
    assert "parent_text" not in edited_metadata
    store.clear_parent_text.assert_called_once_with(["sibling"])


@pytest.mark.parametrize("parent", ["", None, 42])
def test_non_expandable_parent_values_do_not_clear_siblings(parent):
    from docsgpt.api.user.sources.chunks import _drop_sibling_parent_text

    chunks = [
        {"doc_id": "changed", "text": "child", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling", "text": "sibling", "metadata": {}},
    ]
    store = MagicMock()

    _drop_sibling_parent_text(store, chunks, chunks[0], {"id": "source"})

    store.clear_parent_text.assert_not_called()


def test_metadata_only_and_unchanged_text_edits_preserve_parent_text(app):
    from docsgpt.api.user.sources.chunks import _update_chunk

    parent = "unicode parent 🧭 with child"
    original = {"doc_id": "chunk", "text": "child", "metadata": {"parent_text": parent}}
    store = MagicMock()
    store.get_chunks.return_value = [original]
    store.update_chunk.return_value = "chunk"
    with app.app_context(), patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store):
        metadata_response = _update_chunk({"id": "source"}, "chunk", None, {"injection": {"decision": "safe"}})
        unchanged_response = _update_chunk({"id": "source"}, "chunk", "child", None)

    assert metadata_response.status_code == unchanged_response.status_code == 200
    assert store.clear_parent_text.call_count == 0
    assert all(call.args[2]["parent_text"] == parent for call in store.update_chunk.call_args_list)


def test_an_edit_does_not_change_a_chunks_document_identity(app):
    """``doc_id``/``doc_key`` belong to the catalog; an edit's metadata can't rewrite them."""
    from docsgpt.api.user.sources.chunks import _update_chunk

    identity = {"doc_id": "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a", "doc_key": "guide.md"}
    original = {"doc_id": "chunk", "text": "child", "metadata": {**identity, "title": "Guide"}}
    store = MagicMock()
    store.get_chunks.return_value = [original]
    store.update_chunk.return_value = "chunk"
    with app.app_context(), patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store):
        response = _update_chunk(
            {"id": "source"}, "chunk", None, {"doc_id": ["x"], "doc_key": {"k": 1}, "title": "New"},
        )

    assert response.status_code == 200
    written = store.update_chunk.call_args.args[2]
    assert (written["doc_id"], written["doc_key"], written["title"]) == (identity["doc_id"], identity["doc_key"], "New")


def test_second_text_edit_does_not_clear_the_invalidated_parent_again(app):
    from docsgpt.api.user.sources.chunks import _update_chunk

    parent = "old parent with first and second text"
    chunks = [
        {"doc_id": "target", "text": "first", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling", "text": "sibling", "metadata": {"parent_text": parent}},
    ]
    store = MagicMock()
    store.get_chunks.side_effect = lambda: chunks

    def clear_parent_text(ids):
        for chunk in chunks:
            if chunk["doc_id"] in ids:
                chunk["metadata"].pop("parent_text", None)
        return []

    def update_chunk(chunk_id, text, metadata):
        chunk = next(chunk for chunk in chunks if chunk["doc_id"] == chunk_id)
        chunk.update(text=text, metadata=metadata)
        return chunk_id

    store.clear_parent_text.side_effect = clear_parent_text
    store.update_chunk.side_effect = update_chunk
    with app.app_context(), patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store):
        first = _update_chunk({"id": "source"}, "target", "second", None)
        second = _update_chunk({"id": "source"}, "target", "third", None)

    assert first.status_code == second.status_code == 200
    store.clear_parent_text.assert_called_once_with(["sibling"])
    assert "parent_text" not in chunks[0]["metadata"]
    assert "parent_text" not in chunks[1]["metadata"]


def test_deleting_last_parent_child_has_no_siblings_to_clear():
    from docsgpt.api.user.sources.chunks import _drop_sibling_parent_text

    target = {"doc_id": "last", "text": "child", "metadata": {"parent_text": "parent child"}}
    store = MagicMock()

    _drop_sibling_parent_text(store, [target], target, {"id": "source"})

    store.clear_parent_text.assert_called_once_with([])


def test_text_edit_is_not_applied_when_sibling_invalidation_fails(app):
    from docsgpt.api.user.sources.chunks import _update_chunk

    parent = "original parent"
    store = MagicMock()
    store.get_chunks.return_value = [
        {"doc_id": "edited", "text": "old child", "metadata": {"parent_text": parent}},
        {"doc_id": "sibling", "text": "sibling", "metadata": {"parent_text": parent}},
    ]
    store.clear_parent_text.side_effect = RuntimeError("metadata invalidation failed")
    with app.app_context(), patch(
        "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
    ):
        response = _update_chunk({"id": "source"}, "edited", "new child", None)

    assert response.status_code == 500
    store.clear_parent_text.assert_called_once_with(["sibling"])
    store.update_chunk.assert_not_called()


class TestGetChunks:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.chunks import GetChunks

        with app.test_request_context("/api/get_chunks?id=abc"):
            from flask import request
            request.decoded_token = None
            response = GetChunks().get()
        assert response.status_code == 401

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.sources.chunks import GetChunks

        with app.test_request_context("/api/get_chunks"):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = GetChunks().get()
        assert response.status_code == 400

    def test_returns_400_on_resolve_error(self, app):
        from docsgpt.api.user.sources.chunks import GetChunks

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.sources.chunks.db_readonly", _broken
        ), app.test_request_context("/api/get_chunks?id=abc"):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = GetChunks().get()
        assert response.status_code == 400

    def test_returns_404_when_source_missing(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import GetChunks

        with _patch_db(pg_conn), app.test_request_context(
            "/api/get_chunks?id=00000000-0000-0000-0000-000000000000"
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = GetChunks().get()
        assert response.status_code == 404

    def test_returns_paginated_chunks(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-chunks"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"text": f"chunk {i}", "metadata": {"title": f"T{i}"}}
            for i in range(5)
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            f"/api/get_chunks?id={src['id']}&per_page=2&page=1"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()
        assert response.status_code == 200
        data = response.json
        assert data["total"] == 5
        assert len(data["chunks"]) == 2

    def test_filters_by_path(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-path"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"text": "a", "metadata": {"source": "/a/b/file.txt"}},
            {"text": "b", "metadata": {"source": "/other.txt"}},
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            f"/api/get_chunks?id={src['id']}&path=b/file.txt"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()
        assert response.status_code == 200
        assert response.json["total"] == 1

    def test_filters_title_keyed_web_page(self, app, pg_conn):
        # Single-URL sources ingested before WebLoader set ``file_path`` key
        # their only tree file by the page title; opening it must still list
        # the page's chunks without a re-ingest.
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-path-web"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"text": "home", "metadata": {
                "source": "https://docs.docsgpt.cloud/",
                "title": "Home - DocsGPT Documentation",
            }},
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            f"/api/get_chunks?id={src['id']}&path=Home - DocsGPT Documentation"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()
        assert response.status_code == 200
        assert response.json["total"] == 1

    def test_filters_by_search(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-srch"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"text": "the cat", "metadata": {"title": ""}},
            {"text": "a dog", "metadata": {"title": ""}},
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            f"/api/get_chunks?id={src['id']}&search=cat"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()
        assert response.status_code == 200
        assert response.json["total"] == 1

    def test_search_reads_a_null_title_or_metadata_as_empty(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-srch-null"
        src = _seed_source(pg_conn, user=user)
        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"text": "the cat", "metadata": {"title": None}},
            {"text": "a dog", "metadata": None},
            {"text": None, "metadata": {"title": "Cat facts"}},
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), app.test_request_context(f"/api/get_chunks?id={src['id']}&search=cat"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()

        assert response.status_code == 200
        assert response.json["total"] == 2

    def test_backfills_missing_token_count(self, app, pg_conn):
        # Chunks indexed before token_count was recorded (and any ingest path
        # that dropped it) came back without the key, so the UI printed "-".
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-tokens"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"doc_id": "a", "text": "hello world", "metadata": {}},
            {"doc_id": "b", "text": "second chunk", "metadata": None},
            {"doc_id": "c", "text": "third chunk", "metadata": {"token_count": 42}},
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(f"/api/get_chunks?id={src['id']}"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()

        assert response.status_code == 200
        chunks = response.json["chunks"]
        assert all(c["metadata"]["token_count"] > 0 for c in chunks)
        # An already-recorded count is left alone, whatever tokenizer produced it.
        assert chunks[2]["metadata"]["token_count"] == 42

    @pytest.mark.parametrize(
        "stored",
        ["", 0, -1, "abc", None, {"n": 1}, "inf", "-inf", "nan", float("inf")],
    )
    def test_recomputes_unusable_token_count(self, app, pg_conn, stored):
        from docsgpt.api.user.sources.chunks import GetChunks

        user = f"u-tok-{str(stored)[:6]}"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"doc_id": "a", "text": "some text here", "metadata": {"token_count": stored}}
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(f"/api/get_chunks?id={src['id']}"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()

        assert response.status_code == 200
        assert response.json["chunks"][0]["metadata"]["token_count"] > 0

    def test_keeps_numeric_string_token_count(self, app, pg_conn):
        # Some stores round-trip metadata values as strings; a usable count
        # there is still a count and must not be recomputed.
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-tok-str"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"doc_id": "a", "text": "some text here", "metadata": {"token_count": "17"}}
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(f"/api/get_chunks?id={src['id']}"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()

        assert response.json["chunks"][0]["metadata"]["token_count"] == "17"

    def test_backfills_only_the_requested_page(self, app, pg_conn):
        # Counting is per-response work, so it must not run over chunks the
        # caller never sees.
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-tok-page"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"doc_id": str(i), "text": f"chunk number {i}", "metadata": {}}
            for i in range(10)
        ]

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), patch(
            "docsgpt.api.user.sources.chunks.num_tokens_from_string",
            return_value=7,
        ) as counter, app.test_request_context(
            f"/api/get_chunks?id={src['id']}&per_page=2&page=1"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()

        assert response.status_code == 200
        assert counter.call_count == 2
        assert [c["metadata"]["token_count"] for c in response.json["chunks"]] == [7, 7]

    def test_returns_500_on_vector_store_error(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-err"
        src = _seed_source(pg_conn, user=user)

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            side_effect=RuntimeError("boom"),
        ), app.test_request_context(f"/api/get_chunks?id={src['id']}"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()
        assert response.status_code == 500


class TestGetChunksAddedByHand:
    def test_the_hand_added_chunks_whose_document_is_gone_are_listed_on_their_own(self, app, pg_conn):
        """D23: the file tree's "Added by hand" group."""
        from docsgpt.api.user.sources.chunks import GetChunks

        user = "u-get-manual"
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        src = SourcesRepository(pg_conn).create("src", user_id=user, directory_structure={"a.md": {"type": "t"}})
        store = MagicMock()
        store.get_chunks.return_value = [
            {"doc_id": "m1", "text": "on a", "metadata": {"source": "a.md", "chunk_origin": "manual"}},
            {"doc_id": "m2", "text": "orphan", "metadata": {"source": "gone.md", "chunk_origin": "manual"}},
            {"doc_id": "f1", "text": "fetched", "metadata": {"source": "gone.md"}},
        ]
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
        ), app.test_request_context(f"/api/get_chunks?id={src['id']}&manual=unattached"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetChunks().get()

        assert response.status_code == 200
        assert [c["doc_id"] for c in response.json["chunks"]] == ["m2"]
        assert response.json["total"] == 1

    def test_a_chunk_tied_to_a_file_by_its_document_path_alone_is_listed_with_that_file(self, app, pg_conn):
        """A chunk added with only a document id carries the document's ``path``: it is that file's, not orphaned."""
        from docsgpt.api.user.sources.chunks import GetChunks
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-get-manual-path"
        src = SourcesRepository(pg_conn).create(
            "src", user_id=user, directory_structure={"guide": {"a.md": {"type": "t"}}},
        )
        store = MagicMock()
        store.get_chunks.return_value = [
            {"doc_id": "m1", "text": "by id", "metadata": {"path": "guide/a.md", "chunk_origin": "manual"}},
        ]

        def _listed(query):
            with _patch_db(pg_conn), patch(
                "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
            ), app.test_request_context(f"/api/get_chunks?id={src['id']}&{query}"):
                from flask import request
                request.decoded_token = {"sub": user}
                return [c["doc_id"] for c in GetChunks().get().json["chunks"]]

        assert _listed("path=guide/a.md") == ["m1"]
        assert _listed("manual=unattached") == []


def _list_chunks(app, pg_conn, src, user, chunks, query="&per_page=50"):
    """``GET /api/get_chunks`` on ``src`` over a store holding ``chunks``; the response's chunk list."""
    from docsgpt.api.user.sources.chunks import GetChunks

    store = MagicMock()
    store.get_chunks.return_value = chunks
    with _patch_db(pg_conn), patch(
        "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
    ), app.test_request_context(f"/api/get_chunks?id={src['id']}{query}"):
        from flask import request
        request.decoded_token = {"sub": user}
        response = GetChunks().get()
    assert response.status_code == 200
    return response.json["chunks"]


class TestGetChunksMetadataAllowlist:
    def test_only_the_allowlisted_metadata_comes_back(self, app, pg_conn):
        """The chunk inspector's facts and the chunk's origin; nothing else the store holds."""
        user = "u-get-allow"
        src = _seed_source(pg_conn, user=user)
        shown = {
            "doc_id": "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a",
            "path": "contracts/msa.pdf",
            "filename": "msa.pdf",
            "source": "contracts/msa.pdf",
            "title": "Halvorsen MSA",
            "url": "https://example.com/msa.pdf",
            "loc": {"page_start": 14, "heading_path": ["7 Liability", "7.2 Limitation"]},
            "ordinal": 22,
            "origin_modified_at": "2026-03-18T00:00:00+00:00",
            "origin_created_at": "2026-01-02T00:00:00+00:00",
            "author": "Halvorsen Logistik AS",
            "chunk_origin": "manual",
            "token_count": 286,
        }
        hidden = {
            "doc_key": "contracts/msa.pdf",
            "char_start": 100,
            "char_end": 900,
            "parent_id": "p-1",
            "parent_text": "the whole section",
            "origin": {"commit": "abc"},
            "remote_token": "secret",
            "injection": {"decision": "safe"},
        }
        chunks = _list_chunks(app, pg_conn, src, user, [{"doc_id": "c1", "text": "t", "metadata": {**shown, **hidden}}])

        assert chunks[0]["metadata"] == shown

    def test_a_legacy_chunk_keeps_its_file_and_gets_a_token_count(self, app, pg_conn):
        user = "u-get-allow-legacy"
        src = _seed_source(pg_conn, user=user)
        chunks = _list_chunks(
            app, pg_conn, src, user,
            [{"doc_id": "c1", "text": "four words of text", "metadata": {"file_path": "a.md", "store_only": 1}}],
        )

        metadata = chunks[0]["metadata"]
        assert metadata["file_path"] == "a.md" and metadata["token_count"] > 0
        assert "store_only" not in metadata

    def test_the_helper_reads_a_missing_or_odd_metadata_as_empty(self):
        from docsgpt.api.user.sources.chunks import allowlisted_chunk_metadata

        assert allowlisted_chunk_metadata(None) == {}
        assert allowlisted_chunk_metadata("x") == {}
        assert allowlisted_chunk_metadata({"title": "T", "secret": 1}) == {"title": "T"}
        # An S3 chunk's path is its object key: "Open in Files" needs it.
        assert allowlisted_chunk_metadata({"source": "s3://b/k.pdf", "key": "k.pdf"}) == {
            "source": "s3://b/k.pdf", "key": "k.pdf",
        }


class TestGetChunksOrder:
    DOC_A = "0c6f7d4e-6b1e-5b8e-9a51-6a3e0f1d2c3a"
    DOC_B = "1d7f8e5f-7c2f-6c9f-0b62-7b4f1e2d3c4b"

    def test_a_documents_chunks_come_in_ordinal_order(self, app, pg_conn):
        user = "u-get-order"
        src = _seed_source(pg_conn, user=user)
        stored = [
            {"doc_id": "a2", "text": "a2", "metadata": {"doc_id": self.DOC_A, "ordinal": 2}},
            {"doc_id": "a0", "text": "a0", "metadata": {"doc_id": self.DOC_A, "ordinal": "0"}},
            {"doc_id": "b1", "text": "b1", "metadata": {"doc_id": self.DOC_B, "ordinal": 1}},
            {"doc_id": "a-manual", "text": "m", "metadata": {"doc_id": self.DOC_A, "chunk_origin": "manual"}},
            {"doc_id": "a1", "text": "a1", "metadata": {"doc_id": self.DOC_A, "ordinal": 1}},
            {"doc_id": "b0", "text": "b0", "metadata": {"doc_id": self.DOC_B, "ordinal": 0}},
        ]

        chunks = _list_chunks(app, pg_conn, src, user, stored)

        # Documents in the order the store first lists them; a chunk without an ordinal (added by hand) last.
        assert [c["doc_id"] for c in chunks] == ["a0", "a1", "a2", "a-manual", "b0", "b1"]

    def test_legacy_chunks_keep_the_stores_order(self, app, pg_conn):
        user = "u-get-order-legacy"
        src = _seed_source(pg_conn, user=user)
        stored = [
            {"doc_id": f"c{i}", "text": f"t{i}", "metadata": {"source": "a.md" if i % 2 else "b.md"}}
            for i in (3, 1, 4, 0, 2)
        ]

        chunks = _list_chunks(app, pg_conn, src, user, stored)

        assert [c["doc_id"] for c in chunks] == ["c3", "c1", "c4", "c0", "c2"]

    def test_chunks_without_a_document_keep_the_stores_order_whatever_their_ordinals(self, app, pg_conn):
        """Ordinals restart per document, so the no-document group would interleave documents by them."""
        user = "u-get-order-nodoc"
        src = _seed_source(pg_conn, user=user)
        stored = [
            {"doc_id": "p1", "text": "p1", "metadata": {"source": "p.md", "ordinal": 1}},
            {"doc_id": "q0", "text": "q0", "metadata": {"source": "q.md", "ordinal": 0}},
            {"doc_id": "p0", "text": "p0", "metadata": {"source": "p.md", "ordinal": 0}},
        ]

        chunks = _list_chunks(app, pg_conn, src, user, stored)

        assert [c["doc_id"] for c in chunks] == ["p1", "q0", "p0"]

    def test_an_unreadable_ordinal_counts_as_none(self, app, pg_conn):
        user = "u-get-order-odd"
        src = _seed_source(pg_conn, user=user)
        stored = [
            {"doc_id": "x", "text": "x", "metadata": {"doc_id": self.DOC_A, "ordinal": "first"}},
            {"doc_id": "y", "text": "y", "metadata": {"doc_id": self.DOC_A, "ordinal": True}},
            {"doc_id": "z", "text": "z", "metadata": {"doc_id": self.DOC_A, "ordinal": 5}},
        ]

        chunks = _list_chunks(app, pg_conn, src, user, stored)

        assert [c["doc_id"] for c in chunks] == ["z", "x", "y"]

    def test_pages_follow_the_sorted_order(self, app, pg_conn):
        user = "u-get-order-page"
        src = _seed_source(pg_conn, user=user)
        stored = [
            {"doc_id": f"c{n}", "text": f"t{n}", "metadata": {"doc_id": self.DOC_A, "ordinal": n}}
            for n in (4, 2, 0, 3, 1)
        ]

        chunks = _list_chunks(app, pg_conn, src, user, stored, query="&per_page=2&page=2")

        assert [c["doc_id"] for c in chunks] == ["c2", "c3"]


class TestUpdateChunkWritableMetadata:
    def _put(self, app, pg_conn, user, held, body):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        src = _seed_source(pg_conn, user=user)
        store = MagicMock()
        store.get_chunks.return_value = [{"doc_id": "c1", "text": "old text", "metadata": dict(held)}]
        store.update_chunk.return_value = "c1"
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
        ), app.test_request_context(
            "/api/update_chunk", method="PUT", json={"id": str(src["id"]), "chunk_id": "c1", **body},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateChunk().put()
        return response, store

    HELD = {
        "title": "T",
        "loc": {"page_start": 3},
        "char_start": 10,
        "char_end": 40,
        "ordinal": 7,
        "author": "Upstream",
        "url": "https://example.com/a",
        "origin_modified_at": "2026-01-01",
    }

    def test_an_edit_changes_the_title_and_nothing_else(self, app, pg_conn):
        forged = {
            "title": "New",
            "loc": {"page_start": 99},
            "ordinal": 0,
            "author": "Someone",
            "url": "javascript:alert(1)",
            "origin_modified_at": "1999-01-01",
            "extra": "x",
        }
        response, store = self._put(app, pg_conn, "u-upd-title", self.HELD, {"metadata": forged})

        assert response.status_code == 200
        written = store.update_chunk.call_args.args[2]
        assert written == {**self.HELD, "title": "New"}

    def test_a_text_edit_drops_the_chunks_place_in_the_old_text(self, app, pg_conn):
        response, store = self._put(app, pg_conn, "u-upd-text", self.HELD, {"text": "new text"})

        assert response.status_code == 200
        written = store.update_chunk.call_args.args[2]
        assert not {"loc", "char_start", "char_end"} & set(written)
        assert written["ordinal"] == 7 and written["author"] == "Upstream" and written["title"] == "T"

    def test_the_same_text_keeps_its_place(self, app, pg_conn):
        response, store = self._put(
            app, pg_conn, "u-upd-same", self.HELD, {"text": "old text", "metadata": {"title": "New"}},
        )

        assert response.status_code == 200
        written = store.update_chunk.call_args.args[2]
        assert written["loc"] == {"page_start": 3} and (written["char_start"], written["char_end"]) == (10, 40)

    @pytest.mark.parametrize("title", [42, ["a"], {"x": 1}])
    def test_a_title_that_is_not_text_is_refused(self, app, pg_conn, title):
        response, store = self._put(app, pg_conn, "u-upd-bad-title", self.HELD, {"metadata": {"title": title}})

        assert response.status_code == 400
        store.update_chunk.assert_not_called()

    def test_metadata_that_is_not_an_object_is_refused(self, app, pg_conn):
        response, store = self._put(app, pg_conn, "u-upd-bad-meta", self.HELD, {"metadata": ["title"]})

        assert response.status_code == 400
        store.update_chunk.assert_not_called()


class TestAddChunk:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.chunks import AddChunk

        with app.test_request_context(
            "/api/add_chunk", method="POST",
            json={"id": "x", "text": "hello"},
        ):
            from flask import request
            request.decoded_token = None
            response = AddChunk().post()
        assert response.status_code == 401

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.sources.chunks import AddChunk

        with app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": "x"}
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = AddChunk().post()
        assert response.status_code == 400

    def test_returns_404_inaccessible_source(self, app, pg_conn):
        # No ownership and no team grant: the source isn't visible → 404
        # (403 is reserved for a visible source the role can't change).
        from docsgpt.api.user.sources.chunks import AddChunk

        with _patch_db(pg_conn), app.test_request_context(
            "/api/add_chunk", method="POST",
            json={
                "id": "00000000-0000-0000-0000-000000000000",
                "text": "content",
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = AddChunk().post()
        assert response.status_code == 404

    def test_adds_chunk(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import AddChunk

        user = "u-add"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.add_chunk.return_value = "chunk-id-1"

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            "/api/add_chunk", method="POST",
            json={
                "id": str(src["id"]),
                "text": "the text of the chunk",
                "metadata": {"title": "My Chunk"},
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()
        assert response.status_code == 201
        assert response.json["chunk_id"] == "chunk-id-1"

    @pytest.mark.parametrize(
        "fields",
        [{"type": "wiki"}, {"config": {"kind": "wiki"}}],
        ids=["wiki-type", "converted-wiki-config"],
    )
    def test_a_wiki_source_refuses_the_add_and_writes_nothing(self, app, pg_conn, fields):
        """A wiki's chunks are cut from its pages, and a page's next re-embed purges a chunk at its path."""
        from docsgpt.api.user.sources.chunks import AddChunk
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-add-wiki"
        repo = SourcesRepository(pg_conn)
        src = repo.create("wiki", user_id=user, **fields)
        fake_store = MagicMock()
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), app.test_request_context(
            "/api/add_chunk", method="POST",
            json={"id": str(src["id"]), "text": "by hand", "metadata": {"source": "index.md"}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()

        assert response.status_code == 409
        assert response.json["code"] == "wiki"
        assert "wiki page" in response.json["error"]
        fake_store.add_chunk.assert_not_called()
        assert "manual_chunks" not in (repo.get(str(src["id"]), user).get("metadata") or {})

    def test_null_metadata_is_read_as_empty(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import AddChunk

        user = "u-add-null"
        src = _seed_source(pg_conn, user=user)
        fake_store = MagicMock()
        fake_store.add_chunk.return_value = "chunk-id-2"

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": str(src["id"]), "text": "some text", "metadata": None},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()

        assert response.status_code == 201
        assert set(fake_store.add_chunk.call_args.args[1]) == {"token_count", "chunk_origin", "source_id"}

    def _add(self, app, pg_conn, src, user, metadata):
        from docsgpt.api.user.sources.chunks import AddChunk

        fake_store = MagicMock()
        fake_store.add_chunk.return_value = "chunk-id-3"
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), patch("docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn)), app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": str(src["id"]), "text": "by hand", "metadata": metadata},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()
        assert response.status_code == 201
        return fake_store.add_chunk.call_args.args[1]

    def test_a_chunk_added_to_a_document_is_marked_by_hand_and_tied_to_it(self, app, pg_conn):
        """D23: the chunk takes the document's identity, found by the path it was added under."""
        from docsgpt.storage.db.document_identity import DocumentRecord, document_id
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-add-doc"
        src = _seed_source(pg_conn, user=user)
        SourceDocumentsRepository(pg_conn).upsert(src["id"], [DocumentRecord(
            doc_key="guide/setup.md", path="guide/setup.md", filename="setup.md", title="Setup", url="https://x/s",
        )])

        meta = self._add(app, pg_conn, src, user, {"source": "guide/setup.md", "title": "My note"})

        assert meta["chunk_origin"] == "manual"
        assert meta["doc_id"] == str(document_id(src["id"], "guide/setup.md"))
        assert (meta["doc_key"], meta["path"], meta["filename"], meta["url"]) == (
            "guide/setup.md", "guide/setup.md", "setup.md", "https://x/s",
        )
        assert (meta["title"], meta["source"]) == ("My note", "guide/setup.md")
        # The source now knows it holds chunks added by hand, and what the file tree needs of this one.
        assert SourcesRepository(pg_conn).get(str(src["id"]), user)["metadata"]["manual_chunks"] == [
            {"path": "guide/setup.md", "source": "guide/setup.md", "tokens": meta["token_count"]},
        ]

    def test_a_chunk_added_after_a_removal_cleared_the_mark_marks_the_source_again(self, app, pg_conn):
        """The mark read before the edit lock may be stale: a removal can clear it before the add takes the lock."""
        from docsgpt.api.user.sources.chunks import AddChunk
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.utils import num_tokens_from_string

        user = "u-add-mark-race"
        src = _seed_source(pg_conn, user=user)
        repo = SourcesRepository(pg_conn)
        repo.set_metadata_key(str(src["id"]), user, "manual_chunks", True)

        @contextmanager
        def _removal_just_ran(source_id, **kwargs):
            # The add read the source with the mark; a removal cleared it before the add got the lock.
            repo.remove_metadata_key(str(src["id"]), user, "manual_chunks")
            yield

        fake_store = MagicMock()
        fake_store.add_chunk.return_value = "chunk-id-4"
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), patch("docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn)), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", _removal_just_ran,
        ), app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": str(src["id"]), "text": "by hand", "metadata": {}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()

        assert response.status_code == 201
        assert repo.get(str(src["id"]), user)["metadata"].get("manual_chunks") == [
            {"tokens": num_tokens_from_string("by hand")},
        ]

    def test_the_document_is_read_while_the_edit_lock_is_held(self, app, pg_conn):
        """A sync that replaced the file while the add waited for the lock: the chunk takes the new document."""
        from docsgpt.api.user.sources.chunks import AddChunk
        from docsgpt.storage.db.document_identity import DocumentRecord, document_id
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        user = "u-add-doc-lock"
        src = _seed_source(pg_conn, user=user)
        catalog = SourceDocumentsRepository(pg_conn)
        catalog.upsert(src["id"], [DocumentRecord(doc_key="old", path="a.md")])

        @contextmanager
        def _sync_just_ran(source_id, **kwargs):
            catalog.upsert(src["id"], [DocumentRecord(doc_key="new", path="a.md")])
            catalog.prune(src["id"], {"new"})
            yield

        fake_store = MagicMock()
        fake_store.add_chunk.return_value = "chunk-id-5"
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), patch("docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn)), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", _sync_just_ran,
        ), app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": str(src["id"]), "text": "by hand", "metadata": {"source": "a.md"}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()

        assert response.status_code == 201
        assert fake_store.add_chunk.call_args.args[1]["doc_id"] == str(document_id(src["id"], "new"))

    def test_a_removal_clears_the_mark_while_it_holds_the_edit_lock(self, app, pg_conn):
        """Cleared after the lock, the mark could drop a chunk an add stored in between."""
        from docsgpt.api.user.sources.chunks import remove_manual_chunks
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        user = "u-remove-mark-lock"
        src = _seed_source(pg_conn, user=user)
        repo = SourcesRepository(pg_conn)
        repo.set_metadata_key(str(src["id"]), user, "manual_chunks", True)
        store = MagicMock()
        store.get_chunks.return_value = [{"doc_id": "m1", "text": "x", "metadata": {"chunk_origin": "manual"}}]
        store.delete_chunks.return_value = 1
        held = {"now": False, "at_clear": None}

        @contextmanager
        def _lock(source_id, **kwargs):
            held["now"] = True
            try:
                yield
            finally:
                held["now"] = False

        real_remove = SourcesRepository.remove_metadata_key

        def _remove(self, *args, **kwargs):
            held["at_clear"] = held["now"]
            return real_remove(self, *args, **kwargs)

        with app.app_context(), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store,
        ), patch("docsgpt.api.user.sources.chunks.db_session", _yield_conn(pg_conn)), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", _lock,
        ), patch.object(SourcesRepository, "remove_metadata_key", _remove):
            assert remove_manual_chunks(repo.get(str(src["id"]), user)) == 1

        assert held["at_clear"] is True
        assert "manual_chunks" not in (repo.get(str(src["id"]), user)["metadata"] or {})

    def test_a_document_the_caller_names_by_id_is_used_when_it_is_the_sources(self, app, pg_conn):
        from docsgpt.storage.db.document_identity import DocumentRecord, document_id
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        user = "u-add-docid"
        src = _seed_source(pg_conn, user=user)
        SourceDocumentsRepository(pg_conn).upsert(src["id"], [DocumentRecord(doc_key="k", path="a.md", title="A")])
        doc = str(document_id(src["id"], "k"))

        meta = self._add(app, pg_conn, src, user, {"doc_id": doc, "source": "elsewhere.md", "title": ""})

        assert (meta["doc_id"], meta["path"], meta["title"]) == (doc, "a.md", "A")

    def test_without_a_document_the_chunk_is_unattached_and_a_forged_identity_dropped(self, app, pg_conn):
        user = "u-add-nodoc"
        src = _seed_source(pg_conn, user=user)

        meta = self._add(app, pg_conn, src, user, {
            "source": "notes.md", "title": "Mine", "doc_id": "6a1f2c3e-0b4d-4e5f-8a9b-0c1d2e3f4a5b", "doc_key": "x",
            "chunk_origin": "fetched",
        })

        assert meta["chunk_origin"] == "manual"
        assert "doc_id" not in meta and "doc_key" not in meta
        assert (meta["source"], meta["title"]) == ("notes.md", "Mine")

    def test_a_chunk_added_by_hand_takes_only_its_title_and_file_from_the_caller(self, app, pg_conn):
        """Its place, ordinal, dates, author and link are the ingest's; ``source_id`` is the source's own."""
        user = "u-add-allow"
        src = _seed_source(pg_conn, user=user)

        meta = self._add(app, pg_conn, src, user, {
            "title": "Mine", "source": "notes.md", "path": "notes.md", "filename": "notes.md",
            "file_path": "notes.md", "source_id": "another-source",
            "loc": {"page_start": 3}, "char_start": 1, "char_end": 9, "ordinal": 0, "parent_id": "p",
            "author": "Someone", "url": "javascript:alert(1)", "origin_modified_at": "2026-01-01",
            "created_at": "2026-01-01", "origin": {"x": 1}, "token_count": 1, "extra": "x",
        })

        assert meta == {
            "title": "Mine", "source": "notes.md", "path": "notes.md", "filename": "notes.md",
            "file_path": "notes.md", "source_id": str(src["id"]), "chunk_origin": "manual",
            "token_count": meta["token_count"],
        }
        assert meta["token_count"] > 1

    @pytest.mark.parametrize("metadata", [{"title": 42}, {"source": ["a.md"]}, {"path": {"p": 1}}])
    def test_a_title_or_file_that_is_not_text_is_refused(self, app, pg_conn, metadata):
        from docsgpt.api.user.sources.chunks import AddChunk

        user = "u-add-bad-field"
        src = _seed_source(pg_conn, user=user)
        fake_store = MagicMock()
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": str(src["id"]), "text": "t", "metadata": metadata},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()

        assert response.status_code == 400
        fake_store.add_chunk.assert_not_called()

    def test_metadata_that_is_not_an_object_is_refused(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import AddChunk

        with app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": "x", "text": "some text", "metadata": ["a"]},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = AddChunk().post()

        assert response.status_code == 400

    def test_returns_400_for_metadata_the_store_refuses(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import AddChunk
        from docsgpt.vectorstore.base import InvalidChunkMetadataError

        user = "u-add-bad-meta"
        src = _seed_source(pg_conn, user=user)
        fake_store = MagicMock()
        fake_store.add_chunk.side_effect = InvalidChunkMetadataError("Metadata key 'a.b' is not allowed")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            "/api/add_chunk", method="POST",
            json={"id": str(src["id"]), "text": "x", "metadata": {"a.b": 1}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()
        assert response.status_code == 400
        assert response.json == {"error": "Invalid metadata"}

    def test_returns_500_on_vector_error(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import AddChunk

        user = "u-adderr"
        src = _seed_source(pg_conn, user=user)

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            side_effect=RuntimeError("bad"),
        ), app.test_request_context(
            "/api/add_chunk", method="POST",
            json={"id": str(src["id"]), "text": "x"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()
        assert response.status_code == 500


class TestDeleteChunk:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        with app.test_request_context(
            "/api/delete_chunk?id=x&chunk_id=y", method="DELETE"
        ):
            from flask import request
            request.decoded_token = None
            response = DeleteChunk().delete()
        assert response.status_code == 401

    def test_deleting_parent_child_chunk_clears_sibling_parent_text(self, app):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        @contextmanager
        def unlocked(_source_id):
            yield

        parent = "parent contains deleted child and sibling"
        store = MagicMock()
        store.get_chunks.return_value = [
            {"doc_id": "deleted", "text": "deleted child", "metadata": {"parent_text": parent}},
            {"doc_id": "sibling", "text": "sibling", "metadata": {"parent_text": parent}},
        ]
        store.clear_parent_text.return_value = []
        store.delete_chunk.return_value = True
        with patch("docsgpt.api.user.sources.chunks._resolve_source", return_value={"id": "source"}), patch(
            "docsgpt.api.user.sources.chunks.edit_lock", side_effect=unlocked
        ), patch("docsgpt.api.user.sources.chunks.get_vector_store", return_value=store), app.test_request_context(
            "/api/delete_chunk?id=source&chunk_id=deleted", method="DELETE"
        ):
            from flask import request
            request.decoded_token = {"sub": "owner"}
            response = DeleteChunk().delete()

        assert response.status_code == 200
        store.delete_chunk.assert_called_once_with("deleted")
        store.clear_parent_text.assert_called_once_with(["sibling"])
        assert [name for name, *_ in store.method_calls] == [
            "get_chunks", "clear_parent_text", "delete_chunk"
        ]

    @pytest.mark.parametrize("failure", ["false", "raises"])
    def test_vector_delete_failure_preserves_graph_links_and_tombstone(
        self, app, pg_conn, failure
    ):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        user = f"u-graph-delete-{failure}"
        src = _graph_source(pg_conn, user)
        chunk = {"doc_id": "chunk-1", "text": "still present", "metadata": {}}
        store = MagicMock()
        store.get_chunks.return_value = [chunk]
        store._scan_chunks.return_value = [chunk]
        if failure == "false":
            store.delete_chunk.return_value = False
        else:
            store.delete_chunk.side_effect = RuntimeError("vector delete failed")
        graph = MagicMock()
        graph.apply_pending_chunk_remaps.return_value = {}

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
        ), patch("docsgpt.graphrag.store.GraphStore", return_value=graph), app.test_request_context(
            f"/api/delete_chunk?id={src['id']}&chunk_id=chunk-1", method="DELETE"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = DeleteChunk().delete()

        assert response.status_code == (404 if failure == "false" else 500)
        assert chunk["text"] == "still present"
        graph.delete_chunks.assert_not_called()

    def test_graph_delete_failure_is_retried_after_vector_delete_commits(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        user = "u-graph-delete-retry"
        src = _graph_source(pg_conn, user)
        remaining = [{"doc_id": "chunk-1", "text": "text", "metadata": {}}]
        store = MagicMock()
        store.get_chunks.side_effect = lambda: list(remaining)
        store._scan_chunks.side_effect = lambda: list(remaining)

        def delete_chunk(chunk_id):
            remaining[:] = [c for c in remaining if c["doc_id"] != chunk_id]
            return True

        store.delete_chunk.side_effect = delete_chunk
        graph = MagicMock()
        graph.apply_pending_chunk_remaps.return_value = {}
        graph.delete_chunks.side_effect = [RuntimeError("graph cleanup failed"), None]

        def delete():
            with _patch_db(pg_conn), patch(
                "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
            ), patch("docsgpt.graphrag.store.GraphStore", return_value=graph), app.test_request_context(
                f"/api/delete_chunk?id={src['id']}&chunk_id=chunk-1", method="DELETE"
            ):
                from flask import request

                request.decoded_token = {"sub": user}
                return DeleteChunk().delete()

        first = delete()
        assert first.status_code == 500
        assert remaining == []
        assert graph.delete_chunks.call_count == 1

        retry = delete()
        assert retry.status_code == 404
        assert graph.delete_chunks.call_count == 2
        assert graph.delete_chunks.call_args_list == [
            ((str(src["id"]), ["chunk-1"]),),
            ((str(src["id"]), ["chunk-1"]),),
        ]

    def test_graph_listing_failure_does_not_delete_chunk_or_graph_links(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        user = "u-graph-delete-listing-failure"
        src = _graph_source(pg_conn, user)
        store = MagicMock()
        # The public listing hides backend errors as an empty list; the strict
        # scan must raise before an empty result is treated as a missing chunk.
        store.get_chunks.return_value = []
        store._scan_chunks.side_effect = RuntimeError("vector listing failed")
        graph = MagicMock()
        graph.apply_pending_chunk_remaps.return_value = {}

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
        ), patch("docsgpt.graphrag.store.GraphStore", return_value=graph), app.test_request_context(
            f"/api/delete_chunk?id={src['id']}&chunk_id=chunk-1", method="DELETE"
        ):
            from flask import request

            request.decoded_token = {"sub": user}
            response = DeleteChunk().delete()

        assert response.status_code == 500
        store._scan_chunks.assert_called_once_with()
        store.delete_chunk.assert_not_called()
        graph.delete_chunks.assert_not_called()

    def test_returns_404_inaccessible_source(self, app, pg_conn):
        # No ownership and no team grant: the source isn't visible → 404
        # (403 is reserved for a visible source the role can't change).
        from docsgpt.api.user.sources.chunks import DeleteChunk

        with _patch_db(pg_conn), app.test_request_context(
            "/api/delete_chunk?id=00000000-0000-0000-0000-000000000000&chunk_id=c",
            method="DELETE",
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = DeleteChunk().delete()
        assert response.status_code == 404

    def test_deletes_chunk(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        user = "u-del"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [{"doc_id": "c", "text": "t", "metadata": {}}]
        fake_store.delete_chunk.return_value = True

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            f"/api/delete_chunk?id={src['id']}&chunk_id=c", method="DELETE"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteChunk().delete()
        assert response.status_code == 200
        fake_store.delete_chunk.assert_called_once_with("c")

    def test_returns_404_chunk_not_found(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import DeleteChunk

        user = "u-missing-chunk"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [{"doc_id": "c", "text": "t", "metadata": {}}]
        fake_store.delete_chunk.return_value = False

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            f"/api/delete_chunk?id={src['id']}&chunk_id=c", method="DELETE"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteChunk().delete()
        assert response.status_code == 404


class _SharedCollection:
    """Chunks of every source in one collection, as MongoDB, Qdrant and Milvus keep them.

    ``store(source_id)`` lists only that source's chunks, but its
    ``delete_chunk`` removes an id whichever source holds it: the store
    alone doesn't keep one source's delete off another's chunks.
    """

    def __init__(self):
        self.chunks = {}

    def add(self, source_id, chunk_id, text):
        self.chunks[chunk_id] = {"source_id": str(source_id), "text": text}

    def store(self, source_id):
        collection = self
        store = MagicMock()
        store.get_chunks.side_effect = lambda: [
            {"doc_id": cid, "text": c["text"], "metadata": {}}
            for cid, c in collection.chunks.items() if c["source_id"] == str(source_id)
        ]
        store.delete_chunk.side_effect = lambda chunk_id: collection.chunks.pop(chunk_id, None) is not None
        return store


class TestDeleteChunkAcrossSources:
    def test_a_chunk_of_another_source_is_not_deleted(self, app, pg_conn):
        """An editor of one source names a chunk id from a source they only view."""
        from docsgpt.api.user.sources.chunks import DeleteChunk
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        victim, attacker = "u-xsrc-victim", "u-xsrc-attacker"
        theirs = _seed_source(pg_conn, user=victim, name="victim-src")
        mine = _seed_source(pg_conn, user=attacker, name="attacker-src")
        team = TeamsRepository(pg_conn).create("Acme", "acme-xsrc", victim)
        TeamMembersRepository(pg_conn).add_member(team["id"], attacker, role="team_member")
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", str(theirs["id"]), owner_id=victim, granted_by=victim, access_level="viewer",
        )
        collection = _SharedCollection()
        collection.add(theirs["id"], "victim-chunk", "secret")
        collection.add(mine["id"], "own-chunk", "mine")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", side_effect=collection.store,
        ), app.test_request_context(
            f"/api/delete_chunk?id={mine['id']}&chunk_id=victim-chunk", method="DELETE"
        ):
            from flask import request
            request.decoded_token = {"sub": attacker}
            response = DeleteChunk().delete()

        assert response.status_code == 404
        assert "victim-chunk" in collection.chunks


class TestUpdateChunk:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        with app.test_request_context(
            "/api/update_chunk", method="PUT",
            json={"id": "x", "chunk_id": "c"},
        ):
            from flask import request
            request.decoded_token = None
            response = UpdateChunk().put()
        assert response.status_code == 401

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        with app.test_request_context(
            "/api/update_chunk", method="PUT", json={"id": "x"}
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = UpdateChunk().put()
        assert response.status_code == 400

    def test_returns_404_inaccessible_source(self, app, pg_conn):
        # No ownership and no team grant: the source isn't visible → 404
        # (403 is reserved for a visible source the role can't change).
        from docsgpt.api.user.sources.chunks import UpdateChunk

        with _patch_db(pg_conn), app.test_request_context(
            "/api/update_chunk", method="PUT",
            json={
                "id": "00000000-0000-0000-0000-000000000000",
                "chunk_id": "c",
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = UpdateChunk().put()
        assert response.status_code == 404

    def test_returns_404_chunk_not_found(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        user = "u-upd-missing"
        src = _seed_source(pg_conn, user=user)
        fake_store = MagicMock()
        fake_store.get_chunks.return_value = []

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            "/api/update_chunk", method="PUT",
            json={"id": str(src["id"]), "chunk_id": "missing"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateChunk().put()
        assert response.status_code == 404

    @pytest.mark.parametrize("held, sent, kept", [
        ({"title": "T"}, {"chunk_origin": "manual"}, None),
        ({"title": "T", "chunk_origin": "manual"}, {"chunk_origin": None}, "manual"),
    ])
    def test_an_edit_never_changes_whether_a_chunk_was_added_by_hand(self, app, pg_conn, held, sent, kept):
        """D23: only the add route marks a chunk manual; an edit can't mark or unmark one."""
        from docsgpt.api.user.sources.chunks import UpdateChunk

        user = "u-upd-origin"
        src = _seed_source(pg_conn, user=user)
        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [{"doc_id": "c1", "text": "old", "metadata": held}]
        fake_store.update_chunk.return_value = "c1"

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), app.test_request_context(
            "/api/update_chunk", method="PUT",
            json={"id": str(src["id"]), "chunk_id": "c1", "metadata": {**sent, "title": "New"}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateChunk().put()

        assert response.status_code == 200
        stored = fake_store.update_chunk.call_args.args[2]
        assert stored.get("chunk_origin") == kept and stored["title"] == "New"

    def test_updates_chunk(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        user = "u-upd"
        src = _seed_source(pg_conn, user=user)

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {
                "doc_id": "chunk-123",
                "text": "old",
                "metadata": {"title": "T"},
            }
        ]
        fake_store.update_chunk.return_value = "chunk-123"

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            "/api/update_chunk", method="PUT",
            json={
                "id": str(src["id"]),
                "chunk_id": "chunk-123",
                "text": "new text",
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateChunk().put()
        assert response.status_code == 200
        assert response.json == {
            "message": "Chunk updated successfully",
            "chunk_id": "chunk-123",
            "original_chunk_id": "chunk-123",
        }
        fake_store.update_chunk.assert_called_once()
        chunk_id, new_text, new_metadata = fake_store.update_chunk.call_args[0]
        assert (chunk_id, new_text) == ("chunk-123", "new text")
        assert new_metadata["title"] == "T"
        assert new_metadata["token_count"] > 0
        fake_store.add_chunk.assert_not_called()
        fake_store.delete_chunk.assert_not_called()

    def test_update_failure_returns_500(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        user = "u-upd-fail"
        src = _seed_source(pg_conn, user=user)
        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"doc_id": "chunk-123", "text": "old", "metadata": {}}
        ]
        fake_store.update_chunk.side_effect = RuntimeError("embed down")

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            "/api/update_chunk", method="PUT",
            json={"id": str(src["id"]), "chunk_id": "chunk-123", "text": "new"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateChunk().put()
        assert response.status_code == 500
        assert response.json == {"error": "Failed to update chunk - addition failed"}


    def test_invalid_metadata_keys_return_400(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import UpdateChunk
        from docsgpt.vectorstore.base import InvalidChunkMetadataError

        user = "u-upd-bad-meta"
        src = _seed_source(pg_conn, user=user)
        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [
            {"doc_id": "chunk-123", "text": "old", "metadata": {}}
        ]
        fake_store.update_chunk.side_effect = InvalidChunkMetadataError(
            "Metadata key 'a.b' is not allowed"
        )

        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), app.test_request_context(
            "/api/update_chunk", method="PUT",
            json={
                "id": str(src["id"]),
                "chunk_id": "chunk-123",
                "metadata": {"a.b": 1},
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateChunk().put()
        assert response.status_code == 400
        # Generic message; the offending key is only logged.
        assert response.json == {"error": "Invalid metadata"}


class TestUpdateChunkGraphLinks:
    """A store that re-ids an edited chunk must take the graph links with it."""

    def _put(self, app, pg_conn, src, user, graph_store, fake_store=None):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        if fake_store is None:
            fake_store = MagicMock()
            # The base fallback: the edit comes back under a new id.
            fake_store.update_chunk.return_value = "chunk-new"
        if hasattr(fake_store.get_chunks, "return_value"):
            fake_store.get_chunks.return_value = [
                {"doc_id": "chunk-old", "text": "old", "metadata": {}}
            ]
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store",
            return_value=fake_store,
        ), patch(
            "docsgpt.graphrag.store.GraphStore", return_value=graph_store
        ), app.test_request_context(
            "/api/update_chunk", method="PUT",
            json={"id": str(src["id"]), "chunk_id": "chunk-old", "text": "new"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            return UpdateChunk().put()

    def _graph_source(self, pg_conn, user):
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.source_config import SourceConfig

        return SourcesRepository(pg_conn).create(
            "g", user_id=user, config=SourceConfig.parse({}).graph_enabled()
        )

    def test_graphrag_source_remaps_links_to_the_new_chunk(self, app, pg_conn):
        user = "u-upd-graph"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()

        response = self._put(app, pg_conn, src, user, graph_store)

        assert response.status_code == 200
        graph_store.record_pending_chunk_remaps.assert_called_once_with(
            str(src["id"]), {"chunk-old": "chunk-new"}
        )
        assert graph_store.apply_pending_chunk_remaps.call_count == 2

    def test_classic_source_skips_the_graph(self, app, pg_conn):
        user = "u-upd-classic"
        src = _seed_source(pg_conn, user=user)
        graph_store = MagicMock()

        response = self._put(app, pg_conn, src, user, graph_store)

        assert response.status_code == 200
        graph_store.record_pending_chunk_remaps.assert_not_called()

    def test_remap_failure_reports_after_the_vector_edit_was_saved(self, app, pg_conn):
        user = "u-upd-graph-fail"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        graph_store.apply_pending_chunk_remaps.side_effect = [{}, RuntimeError("boom")]

        response = self._put(app, pg_conn, src, user, graph_store)

        assert response.status_code == 500
        graph_store.record_pending_chunk_remaps.assert_called_once_with(
            str(src["id"]), {"chunk-old": "chunk-new"}
        )

    def test_failed_graph_remap_is_durable_and_same_edit_retries(self, app, pg_conn):
        user = "u-upd-graph-retry"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        graph_store.apply_pending_chunk_remaps.side_effect = [
            {}, RuntimeError("transient graph failure"), {"chunk-old": "chunk-new"}
        ]

        class Store:
            def __init__(self):
                self.chunk = {"doc_id": "chunk-old", "text": "old", "metadata": {}}

            def get_chunks(self):
                return [self.chunk.copy()]

            def update_chunk(self, chunk_id, text, metadata):
                self.chunk = {"doc_id": "chunk-new", "text": text, "metadata": metadata}
                return "chunk-new"

        store = Store()
        failed = self._put(app, pg_conn, src, user, graph_store, store)
        retried = self._put(app, pg_conn, src, user, graph_store, store)

        assert failed.status_code == 500
        assert retried.status_code == 200
        assert retried.json["chunk_id"] == "chunk-new"
        assert retried.json["original_chunk_id"] == "chunk-old"
        assert store.chunk["text"] == "new"
        assert graph_store.record_pending_chunk_remaps.call_count == 1

    def test_in_place_update_skips_the_graph_remap(self, app, pg_conn):
        user = "u-upd-graph-inplace"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        fake_store = MagicMock()
        fake_store.update_chunk.return_value = "chunk-old"

        response = self._put(app, pg_conn, src, user, graph_store, fake_store)

        assert response.status_code == 200
        assert response.json["chunk_id"] == "chunk-old"
        assert response.json["original_chunk_id"] == "chunk-old"
        graph_store.record_pending_chunk_remaps.assert_not_called()

    def test_default_fallback_store_remaps_to_the_new_id(self, app, pg_conn):
        """A store without its own update (e.g. Milvus) re-adds and re-ids."""
        from docsgpt.vectorstore.base import BaseVectorStore

        class _FallbackStore(BaseVectorStore):
            def __init__(self):
                super().__init__()
                self.deleted = []

            def search(self, *args, **kwargs):
                return []

            def add_texts(self, texts, metadatas=None, *args, **kwargs):
                return []

            def get_chunks(self):
                return [{"doc_id": "chunk-old", "text": "old", "metadata": {}}]

            def add_chunk(self, text, metadata=None):
                return "chunk-new"

            def delete_chunk(self, chunk_id):
                self.deleted.append(chunk_id)
                return True

        user = "u-upd-graph-fallback"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        store = _FallbackStore()
        store_proxy = MagicMock(wraps=store)

        response = self._put(app, pg_conn, src, user, graph_store, store_proxy)

        assert response.status_code == 200
        assert response.json["chunk_id"] == "chunk-new"
        assert store.deleted == ["chunk-old"]
        graph_store.record_pending_chunk_remaps.assert_called_once_with(
            str(src["id"]), {"chunk-old": "chunk-new"}
        )

    def test_default_fallback_failed_delete_returns_500_without_duplicate(self, app, pg_conn):
        """A failed old-chunk delete rolls the new chunk back and fails the request."""
        from docsgpt.vectorstore.base import BaseVectorStore

        class _FallbackStore(BaseVectorStore):
            def __init__(self):
                super().__init__()
                self.deleted = []

            def search(self, *args, **kwargs):
                return []

            def add_texts(self, texts, metadatas=None, *args, **kwargs):
                return []

            def get_chunks(self):
                return [{"doc_id": "chunk-old", "text": "old", "metadata": {}}]

            def add_chunk(self, text, metadata=None):
                return "chunk-new"

            def delete_chunk(self, chunk_id):
                self.deleted.append(chunk_id)
                return chunk_id != "chunk-old"

        user = "u-upd-graph-fallback-fail"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        store = _FallbackStore()
        store_proxy = MagicMock(wraps=store)

        response = self._put(app, pg_conn, src, user, graph_store, store_proxy)

        assert response.status_code == 500
        assert store.deleted == ["chunk-old", "chunk-new"]
        graph_store.record_pending_chunk_remaps.assert_not_called()


class TestChunkTextReextractsTheGraph:
    """A graph source's edited or added chunk is extracted again, on its own."""

    @pytest.fixture(autouse=True)
    def _graphs_on(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "GRAPHRAG_ENABLED", True)
        monkeypatch.setattr(settings, "VECTOR_STORE", "pgvector")

    def _graph_source(self, pg_conn, user):
        from docsgpt.storage.db.repositories.sources import SourcesRepository
        from docsgpt.storage.db.source_config import SourceConfig

        return SourcesRepository(pg_conn).create(
            "g", user_id=user, config=SourceConfig.parse({}).graph_enabled()
        )

    def _put(self, app, pg_conn, src, user, graph_store, body, new_id="chunk-1"):
        from docsgpt.api.user.sources.chunks import UpdateChunk

        fake_store = MagicMock()
        fake_store.get_chunks.return_value = [{"doc_id": "chunk-1", "text": "old", "metadata": {}}]
        fake_store.update_chunk.return_value = new_id
        delay = MagicMock(name="extract_graph_delay")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), patch("docsgpt.graphrag.store.GraphStore", return_value=graph_store), patch(
            "docsgpt.api.user.tasks.extract_graph.delay", delay,
        ), app.test_request_context(
            "/api/update_chunk", method="PUT", json={"id": str(src["id"]), "chunk_id": "chunk-1", **body},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            return UpdateChunk().put(), delay

    def test_a_text_edit_resets_the_chunk_and_extracts_it(self, app, pg_conn):
        user = "u-reextract"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        graph_store.apply_pending_chunk_remaps.return_value = {}

        response, delay = self._put(app, pg_conn, src, user, graph_store, {"text": "new"})

        assert response.status_code == 200
        graph_store.reset_chunks.assert_called_once_with(str(src["id"]), ["chunk-1"])
        delay.assert_called_once()
        args, kwargs = delay.call_args
        assert args == (str(src["id"]), user)
        assert kwargs["chunk_ids"] == ["chunk-1"]
        assert kwargs["actor_id"] == user
        assert kwargs["idempotency_key"].startswith(f"extract-graph:{src['id']}:chunk:chunk-1:")

    def test_a_re_ided_edit_extracts_the_new_id(self, app, pg_conn):
        user = "u-reextract-reid"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        graph_store.apply_pending_chunk_remaps.return_value = {}

        response, delay = self._put(app, pg_conn, src, user, graph_store, {"text": "new"}, new_id="chunk-2")

        assert response.status_code == 200
        graph_store.reset_chunks.assert_called_once_with(str(src["id"]), ["chunk-2"])
        assert delay.call_args.kwargs["chunk_ids"] == ["chunk-2"]

    def test_a_metadata_edit_leaves_the_graph(self, app, pg_conn):
        user = "u-reextract-meta"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        graph_store.apply_pending_chunk_remaps.return_value = {}

        response, delay = self._put(app, pg_conn, src, user, graph_store, {"metadata": {"title": "t"}})

        assert response.status_code == 200
        graph_store.reset_chunks.assert_not_called()
        delay.assert_not_called()

    def test_a_classic_source_extracts_nothing(self, app, pg_conn):
        user = "u-reextract-classic"
        src = _seed_source(pg_conn, user=user)
        graph_store = MagicMock()

        response, delay = self._put(app, pg_conn, src, user, graph_store, {"text": "new"})

        assert response.status_code == 200
        graph_store.reset_chunks.assert_not_called()
        delay.assert_not_called()

    def test_a_failed_reset_does_not_fail_the_edit_and_still_queues_the_extraction(self, app, pg_conn):
        # The text is saved. The chunk's checkpoint is still done from the old
        # text, which the chunk's own run resets and extracts again
        # (``extraction._reset_stale_chunks``) -- skipped, it would be left stale.
        user = "u-reextract-fail"
        src = self._graph_source(pg_conn, user)
        graph_store = MagicMock()
        graph_store.apply_pending_chunk_remaps.return_value = {}
        graph_store.reset_chunks.side_effect = RuntimeError("graph down")

        response, delay = self._put(app, pg_conn, src, user, graph_store, {"text": "new"})

        assert response.status_code == 200
        delay.assert_called_once()
        assert delay.call_args.kwargs["chunk_ids"] == ["chunk-1"]

    def test_each_change_gets_its_own_extraction_key_even_back_to_earlier_text(self, app):
        # add A, edit to B, edit back to A: the revert resets the chunk's graph,
        # so its extraction must not be answered by the first run's cached key.
        from docsgpt.api.user.sources import chunks

        doc = {"id": "11111111-1111-1111-1111-111111111111", "user_id": "u", "config": {"kind": "graphrag"}}
        delay = MagicMock(name="extract_graph_delay")
        with app.app_context(), patch("docsgpt.graphrag.graphrag_available", return_value=True), patch(
            "docsgpt.graphrag.store.GraphStore",
        ), patch("docsgpt.api.user.tasks.extract_graph.delay", delay):
            chunks._reextract_graph_chunk(doc, "c1", "text A", "u", reset=False)
            chunks._reextract_graph_chunk(doc, "c1", "text B", "u")
            chunks._reextract_graph_chunk(doc, "c1", "text A", "u")

        keys = [c.kwargs["idempotency_key"] for c in delay.call_args_list]
        assert len(set(keys)) == 3
        assert all(key.startswith(f"extract-graph:{doc['id']}:chunk:c1:") for key in keys)

    def test_an_added_chunk_is_extracted(self, app, pg_conn):
        from docsgpt.api.user.sources.chunks import AddChunk

        user = "u-reextract-add"
        src = self._graph_source(pg_conn, user)
        fake_store = MagicMock()
        fake_store.add_chunk.return_value = "chunk-9"
        graph_store = MagicMock()
        delay = MagicMock(name="extract_graph_delay")
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=fake_store,
        ), patch("docsgpt.graphrag.store.GraphStore", return_value=graph_store), patch(
            "docsgpt.api.user.tasks.extract_graph.delay", delay,
        ), app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": str(src["id"]), "text": "fresh"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = AddChunk().post()

        assert response.status_code == 201
        graph_store.reset_chunks.assert_not_called()
        assert delay.call_args.kwargs["chunk_ids"] == ["chunk-9"]


KEY = "0123456789abcdef" * 2


def _get_by_key(app, pg_conn, source_id, user, key=KEY, store=None, excerpt=None, doc_id=None):
    from docsgpt.api.user.sources.chunks import ChunkByKey

    query = {"chunk_key": key}
    if excerpt is not None:
        query["excerpt"] = excerpt
    if doc_id is not None:
        query["doc_id"] = doc_id
    with _patch_db(pg_conn), patch(
        "docsgpt.api.user.sources.chunks.get_vector_store",
        return_value=store or MagicMock(),
    ) as get_store, app.test_request_context(
        f"/api/sources/{source_id}/chunk", query_string=query
    ):
        from flask import request
        request.decoded_token = {"sub": user} if user else None
        response = ChunkByKey().get(str(source_id))
    return response, get_store


class TestChunkByKey:
    """The chunk behind a citation, found again by its content key."""

    def test_returns_401_unauthenticated(self, app, pg_conn):
        response, _ = _get_by_key(app, pg_conn, "s", None)
        assert response.status_code == 401

    @pytest.mark.parametrize("key", ["", "nothex" * 6, "ABC", KEY + "0"])
    def test_rejects_a_malformed_key(self, app, pg_conn, key):
        response, get_store = _get_by_key(app, pg_conn, "s", "u", key=key)
        assert response.status_code == 400
        get_store.assert_not_called()

    def test_accepts_an_uppercase_key(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-key")
        store = MagicMock()
        store.get_chunk_by_key.return_value = {"doc_id": "7", "text": "t", "metadata": {}}
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-key", key=KEY.upper(), store=store)
        assert response.status_code == 200
        store.get_chunk_by_key.assert_called_once_with(KEY, excerpt=None, doc_id=None)

    def test_hands_the_store_the_excerpt_to_fall_back_on(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-key")
        store = MagicMock()
        store.get_chunk_by_key.return_value = {"doc_id": "7", "text": "t", "metadata": {}}
        _get_by_key(app, pg_conn, src["id"], "u-key", store=store, excerpt="  Late pickup ")
        store.get_chunk_by_key.assert_called_once_with(KEY, excerpt="Late pickup", doc_id=None)

    def test_hands_the_store_the_citations_document(self, app, pg_conn):
        # D26: the document id picks the cited file's copy of text other files share.
        src = _seed_source(pg_conn, user="u-key")
        store = MagicMock()
        store.get_chunk_by_key.return_value = {"doc_id": "7", "text": "t", "metadata": {}}
        doc_id = "0C6F7D4E-6B1E-5B8E-9A51-6A3E0F1D2C3A"
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-key", store=store, doc_id=doc_id)
        assert response.status_code == 200
        store.get_chunk_by_key.assert_called_once_with(KEY, excerpt=None, doc_id=doc_id.lower())

    @pytest.mark.parametrize("doc_id", ["nope", "1234", "x" * 36])
    def test_rejects_a_malformed_document_id(self, app, pg_conn, doc_id):
        response, get_store = _get_by_key(app, pg_conn, "s", "u", doc_id=doc_id)
        assert response.status_code == 400
        get_store.assert_not_called()

    def test_caps_the_excerpt(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-key")
        store = MagicMock()
        store.get_chunk_by_key.return_value = None
        _get_by_key(app, pg_conn, src["id"], "u-key", store=store, excerpt="x" * 5000)
        assert len(store.get_chunk_by_key.call_args.kwargs["excerpt"]) == 200

    def test_a_source_the_caller_cannot_see_is_404_and_never_queried(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-owner")
        response, get_store = _get_by_key(app, pg_conn, src["id"], "u-stranger")
        assert response.status_code == 404
        get_store.assert_not_called()

    def test_a_chunk_that_is_gone_is_404(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-key")
        store = MagicMock()
        store.get_chunk_by_key.return_value = None
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-key", store=store)
        assert response.status_code == 404
        assert response.json["message"] == "Chunk not found"
        # The reader tells this apart from a source out of reach by ``reason``.
        assert response.json["reason"] == "chunk_missing"

    def test_a_source_out_of_reach_carries_no_chunk_reason(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-owner")
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-stranger")
        assert response.status_code == 404
        assert response.json.get("reason") != "chunk_missing"

    def test_a_store_that_cannot_look_up_is_501(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-key")
        store = MagicMock()
        store.get_chunk_by_key.side_effect = NotImplementedError
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-key", store=store)
        assert response.status_code == 501
        assert response.json["reason"] == "unsupported"

    def test_a_store_failure_is_500_not_gone(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-key")
        store = MagicMock()
        store.get_chunk_by_key.side_effect = RuntimeError("down")
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-key", store=store)
        assert response.status_code == 500

    def test_returns_the_chunk_and_what_the_reader_needs_about_its_source(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-key", name="Occupancy survey")
        store = MagicMock()
        store.get_chunk_by_key.return_value = {
            "doc_id": "7", "text": "full passage", "metadata": {"source": "a.pdf"},
        }
        response, get_store = _get_by_key(app, pg_conn, src["id"], "u-key", store=store)

        assert response.status_code == 200
        body = response.json
        get_store.assert_called_once_with(str(src["id"]))
        assert body["chunk"]["doc_id"] == "7"
        assert body["chunk"]["text"] == "full passage"
        # Filled in for the reader's length row, as the chunk browser does.
        assert body["chunk"]["metadata"]["token_count"] > 0
        assert body["source"]["id"] == str(src["id"])
        assert body["source"]["name"] == "Occupancy survey"
        assert body["source"]["kind"] == "classic"
        assert body["source"]["isNested"] is False
        assert body["source"]["access"] == "owner"
        assert "edit" in body["source"]["allowed_actions"]
        assert body["page_path"] is None

    def test_wiki_chunks_carry_their_page_path(self, app, pg_conn):
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        src = SourcesRepository(pg_conn).create("Guide", user_id="u-wiki", type="wiki", config={"kind": "wiki"})
        store = MagicMock()
        store.get_chunk_by_key.return_value = {
            "doc_id": "7", "text": "p", "metadata": {"source": "/guide/levy.md"},
        }
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-wiki", store=store)
        assert response.json["source"]["kind"] == "wiki"
        assert response.json["page_path"] == "/guide/levy.md"

    def test_a_team_viewer_can_read_but_not_edit(self, app, pg_conn):
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner, viewer = "u-key-owner", "u-key-viewer"
        src = _seed_source(pg_conn, user=owner)
        team = TeamsRepository(pg_conn).create("Acme", "acme-cite", owner)
        TeamMembersRepository(pg_conn).add_member(team["id"], viewer, role="team_member")
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", str(src["id"]), owner_id=owner, granted_by=owner,
            access_level="viewer",
        )
        store = MagicMock()
        store.get_chunk_by_key.return_value = {"doc_id": "7", "text": "t", "metadata": {}}
        response, _ = _get_by_key(app, pg_conn, src["id"], viewer, store=store)
        assert response.status_code == 200
        assert response.json["source"]["access"] == "viewer"
        assert "edit" not in response.json["source"]["allowed_actions"]



def _seed_document(pg_conn, source_id, doc_key="file:contracts/msa.pdf", **facts):
    """Write one catalog row for ``source_id`` and return its id and ``indexed_at``."""
    from docsgpt.storage.db.document_identity import DocumentRecord
    from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

    repo = SourceDocumentsRepository(pg_conn)
    repo.upsert(source_id, [DocumentRecord(doc_key=doc_key, path="contracts/msa.pdf", content_hash="h1", **facts)])
    row = repo.get_by_key(source_id, doc_key)
    return row["id"], row["indexed_at"]


class TestChunkByKeyProvenance:
    """What the citation reader says about where a cited passage came from (D37)."""

    TEXT = "7.2 The Carrier's liability shall not exceed 8.33 SDR per kilogram."

    def _store(self, text, metadata=None):
        store = MagicMock()
        store.get_chunk_by_key.return_value = {"doc_id": "7", "text": text, "metadata": metadata or {}}
        return store

    def test_a_chunk_found_by_its_key_is_matched_by_key(self, app, pg_conn):
        from docsgpt.retriever.labels import chunk_key

        src = _seed_source(pg_conn, user="u-prov")
        response, _ = _get_by_key(
            app, pg_conn, src["id"], "u-prov", key=chunk_key(self.TEXT), store=self._store(self.TEXT),
        )
        assert response.status_code == 200
        assert response.json["matched"] == "key"

    def test_the_chunk_carries_only_allowlisted_metadata(self, app, pg_conn):
        from docsgpt.retriever.labels import chunk_key

        src = _seed_source(pg_conn, user="u-prov")
        metadata = {"source": "contracts/msa.pdf", "loc": {"page": 3}, "parent_text": "window", "origin": {"etag": "x"}}
        response, _ = _get_by_key(
            app, pg_conn, src["id"], "u-prov", key=chunk_key(self.TEXT), store=self._store(self.TEXT, metadata),
        )
        assert response.status_code == 200
        returned = response.json["chunk"]["metadata"]
        assert {key: returned[key] for key in returned if key != "token_count"} == {
            "source": "contracts/msa.pdf", "loc": {"page": 3},
        }

    def test_a_chunk_found_by_the_excerpt_is_matched_by_excerpt(self, app, pg_conn):
        # The key missed and the store finds no run of the document that hashes to it: only the
        # opening words are still there, so the passage's text changed after the answer.
        src = _seed_source(pg_conn, user="u-prov")
        store = self._store("7.2 ... shall not exceed 10 SDR")
        store.cited_text_intact.return_value = False
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-prov", store=store, excerpt="7.2")
        assert response.status_code == 200
        assert response.json["matched"] == "excerpt"
        store.cited_text_intact.assert_called_once_with(KEY, "7.2", store.get_chunk_by_key.return_value)

    def test_indexed_at_is_the_chunks_document_revision_time(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-prov")
        doc_id, indexed_at = _seed_document(pg_conn, src["id"])
        response, _ = _get_by_key(
            app, pg_conn, src["id"], "u-prov", store=self._store(self.TEXT, {"doc_id": str(doc_id)}),
        )
        assert indexed_at
        assert response.json["indexed_at"] == indexed_at

    def test_a_legacy_chunk_has_no_indexed_time(self, app, pg_conn):
        # Not the source's last sync: that is not when this passage was indexed.
        src = _seed_source(pg_conn, user="u-prov")
        _seed_document(pg_conn, src["id"])
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-prov", store=self._store(self.TEXT))
        assert response.json["indexed_at"] is None

    def test_a_catalog_that_cannot_be_read_gives_no_indexed_time_but_still_the_chunk(self, app, pg_conn):
        from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository

        src = _seed_source(pg_conn, user="u-prov")
        doc_id, _ = _seed_document(pg_conn, src["id"])
        with patch.object(SourceDocumentsRepository, "get", side_effect=RuntimeError("down")):
            response, _ = _get_by_key(
                app, pg_conn, src["id"], "u-prov", store=self._store(self.TEXT, {"doc_id": str(doc_id)}),
            )
        assert response.status_code == 200
        assert response.json["chunk"]["text"] == self.TEXT
        assert response.json["indexed_at"] is None

    def test_a_document_of_another_source_gives_no_indexed_time(self, app, pg_conn):
        # Chunk metadata is writable through the chunk API: a doc_id in it never reads another source's catalog.
        src = _seed_source(pg_conn, user="u-prov")
        other = _seed_source(pg_conn, user="u-other", name="other")
        foreign_id, _ = _seed_document(pg_conn, other["id"])
        response, _ = _get_by_key(
            app, pg_conn, src["id"], "u-prov", store=self._store(self.TEXT, {"doc_id": str(foreign_id)}),
        )
        assert response.json["indexed_at"] is None

    def test_labels_are_the_current_chunks_allowlisted_facts(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-prov")
        metadata = {
            "loc": {"page_start": 14, "heading_path": ["7 Liability", "7.2 Limitation of liability"]},
            "origin_modified_at": "2026-03-18T09:30:00Z",
            "author": "Halvorsen Logistik AS",
        }
        response, _ = _get_by_key(app, pg_conn, src["id"], "u-prov", store=self._store(self.TEXT, metadata))
        assert response.json["labels"] == {
            "location": "p. 14, § 7 Liability › 7.2 Limitation of liability",
            "loc": {"page_start": 14, "heading_path": ["7 Liability", "7.2 Limitation of liability"]},
            "date": "2026-03-18",
            "author": "Halvorsen Logistik AS",
        }

    def test_labels_leave_out_what_the_chunk_does_not_know(self, app, pg_conn):
        src = _seed_source(pg_conn, user="u-prov")
        response, _ = _get_by_key(
            app, pg_conn, src["id"], "u-prov", store=self._store(self.TEXT, {"secret": "x", "source": "a.pdf"}),
        )
        assert response.json["labels"] == {}

    def test_a_team_viewer_gets_the_provenance_too(self, app, pg_conn):
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner, viewer = "u-prov-owner", "u-prov-viewer"
        src = _seed_source(pg_conn, user=owner)
        doc_id, indexed_at = _seed_document(pg_conn, src["id"])
        team = TeamsRepository(pg_conn).create("Acme", "acme-prov", owner)
        TeamMembersRepository(pg_conn).add_member(team["id"], viewer, role="team_member")
        TeamResourceGrantsRepository(pg_conn).grant(
            team["id"], "source", str(src["id"]), owner_id=owner, granted_by=owner, access_level="viewer",
        )
        response, _ = _get_by_key(
            app, pg_conn, src["id"], viewer, store=self._store(self.TEXT, {"doc_id": str(doc_id)}),
        )
        assert response.status_code == 200
        assert response.json["indexed_at"] == indexed_at


def _chunk_edit(app, pg_conn, kind: str, source_id: str, user: str):
    """Run one chunk add, update or delete against ``source_id``."""
    from docsgpt.api.user.sources import chunks

    if kind == "add":
        ctx = app.test_request_context(
            "/api/add_chunk", method="POST", json={"id": source_id, "text": "a new chunk"}
        )
        call = lambda: chunks.AddChunk().post()  # noqa: E731
    elif kind == "update":
        ctx = app.test_request_context(
            "/api/update_chunk", method="PUT", json={"id": source_id, "chunk_id": "c1", "text": "edited"}
        )
        call = lambda: chunks.UpdateChunk().put()  # noqa: E731
    else:
        ctx = app.test_request_context(f"/api/delete_chunk?id={source_id}&chunk_id=c1", method="DELETE")
        call = lambda: chunks.DeleteChunk().delete()  # noqa: E731
    with ctx:
        from flask import request
        request.decoded_token = {"sub": user}
        return call()


class TestChunkEditsTakeTheIndexLock:
    """A page-change job loads a FAISS index once and saves all of it; an unlocked chunk edit would be lost."""

    def _store(self):
        store = MagicMock()
        store.add_chunk.return_value = "c2"
        store.delete_chunk.return_value = True
        store.get_chunks.return_value = [{"doc_id": "c1", "text": "old", "metadata": {}}]
        store.update_chunk.return_value = "c1"
        return store

    @pytest.mark.parametrize("kind", ["add", "update", "delete"])
    def test_the_edit_runs_holding_the_lock(self, app, pg_conn, kind):
        user = f"u-lock-{kind}"
        src = _seed_source(pg_conn, user=user)
        store = self._store()
        held = []

        @contextmanager
        def fake_lock(source_id, wait_seconds, **kwargs):
            held.append((source_id, wait_seconds))
            yield
            held.append("released")

        def load(_source_id):
            # The index is loaded under the lock, so it holds the job's last save.
            assert len(held) == 1
            return store

        with _patch_db(pg_conn), patch("docsgpt.api.user.sources.access.source_index_lock", fake_lock), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", side_effect=load
        ):
            response = _chunk_edit(app, pg_conn, kind, str(src["id"]), user)

        assert response.status_code in (200, 201)
        assert held[0][0] == str(src["id"])
        # A request waits seconds, not the worker's hour.
        assert 0 < held[0][1] <= 5
        assert held[-1] == "released"

    @pytest.mark.parametrize("kind", ["add", "update", "delete"])
    def test_a_busy_source_is_409(self, app, pg_conn, kind):
        from docsgpt.vectorstore.index_lock import SourceBusy

        user = f"u-busy-{kind}"
        src = _seed_source(pg_conn, user=user)
        store = self._store()

        @contextmanager
        def busy(*args, **kwargs):
            raise SourceBusy("busy")
            yield

        with _patch_db(pg_conn), patch("docsgpt.api.user.sources.access.source_index_lock", busy), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=store
        ) as get_store:
            response = _chunk_edit(app, pg_conn, kind, str(src["id"]), user)

        assert response.status_code == 409
        assert response.json["success"] is False
        assert response.json["code"] == "source_busy"
        assert response.json["error"]
        get_store.assert_not_called()

    def test_a_held_redis_lock_refuses_the_edit_and_a_free_one_is_released(self, app, pg_conn, monkeypatch):
        from docsgpt.vectorstore.index_lock import lock_key
        from tests.vectorstore.test_index_lock import LockRedis

        redis = LockRedis()
        monkeypatch.setattr("docsgpt.vectorstore.index_lock.get_redis_instance", lambda: redis)
        monkeypatch.setattr("docsgpt.api.user.sources.access.EDIT_LOCK_WAIT_SECONDS", 0.1)
        user = "u-lock-redis"
        src = _seed_source(pg_conn, user=user)
        with _patch_db(pg_conn), patch(
            "docsgpt.api.user.sources.chunks.get_vector_store", return_value=self._store()
        ):
            free = _chunk_edit(app, pg_conn, "add", str(src["id"]), user)
            released = redis.get(lock_key(str(src["id"]))) is None
            redis.set(lock_key(str(src["id"])), "a-sync")
            held = _chunk_edit(app, pg_conn, "add", str(src["id"]), user)

        assert free.status_code == 201 and released
        assert held.status_code == 409
        # The sync's lock is left alone.
        assert redis.get(lock_key(str(src["id"]))) == b"a-sync"


class TestManualChunkCounts:
    @pytest.mark.parametrize("stored, expected", [(41, 41), ("12", 12), ("12.0", 12), (12.6, 12)])
    def test_a_stored_numeric_token_count_is_used_whatever_its_spelling(self, stored, expected):
        """A store can hand ``token_count`` back as text; ``"12.0"`` passes the check, so it must convert too."""
        from docsgpt.api.user.sources.chunks import manual_chunk_counts, manual_chunk_entries

        chunk = {"text": "hand", "metadata": {"chunk_origin": "manual", "source": "gone.md", "token_count": stored}}

        entries = manual_chunk_entries([chunk])
        assert manual_chunk_counts(entries, {}) == {"total": 1, "unattached": 1, "unattached_tokens": expected}

    def test_a_chunk_without_a_token_count_is_counted_from_its_text(self):
        """A hand-added chunk stored before counts were kept still adds its tokens to the group."""
        from docsgpt.api.user.sources.chunks import manual_chunk_counts, manual_chunk_entries

        chunk = {"text": "three short words", "metadata": {"chunk_origin": "manual", "source": "gone.md"}}

        entries = manual_chunk_entries([chunk])
        assert entries[0]["tokens"] > 0
        assert manual_chunk_counts(entries, {})["unattached_tokens"] == entries[0]["tokens"]

    def test_an_entry_from_an_older_mark_without_tokens_still_counts(self):
        """A mark written before entries held tokens counts its chunks, with no tokens for them."""
        from docsgpt.api.user.sources.chunks import manual_chunk_counts

        assert manual_chunk_counts([{"source": "gone.md"}, {"source": "kept.md"}], {"kept.md": {"type": "text/markdown"}}) == {
            "total": 2, "unattached": 1, "unattached_tokens": 0,
        }
