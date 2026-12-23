"""A full rebuild whose load explains why it holds nothing publishes an empty index, embedding nothing.

A site can rule out every page in its robots.txt, or answer 404 for all of them, in the very sync that must
rebuild the index (new chunking settings, say). The old pages must not stay searchable behind a failed sync, nor
may a load that does not say why it is empty remove any. The tracer's real ``remote_worker`` and loaders over a
fake web (``tests/worker/test_document_tracer.py``).
"""

# The fixtures are imported from the tracer tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

from pathlib import Path

import pytest
import requests
from sqlalchemy import text

from docsgpt import worker
from docsgpt.core.settings import settings
from docsgpt.parser.file.base_parser import DocumentParseError
from docsgpt.storage.db.repositories.sources import SourcesRepository
from tests.parser.remote.test_website_loader import page, urlset
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures taken by name
    OWNER,
    SOURCE_ID,
    _hand_chunk,
    _texts,
    fake_web,
    github_repo,
    remote_world,
)

SITE = "https://docs.example.com/"
A, B = f"{SITE}a", f"{SITE}b"
ROBOTS, SITEMAP = f"{SITE}robots.txt", f"{SITE}sitemap.xml"
RULED_OUT = ("text/plain", "User-agent: *\nDisallow: /\n")
REPOSITORY = "https://github.com/Acme/Handbook"
HAND = "A note added by hand to no page at all."
WHOLE_SITE = {"entries": [{"url": SITE, "mode": "site"}], "respect_robots": True}
TWO_PAGES = {"entries": [{"url": A, "mode": "page"}, {"url": B, "mode": "page"}]}


def _web() -> dict:
    return {SITEMAP: urlset(A, B), A: page("A"), B: page("B")}


def _row(world) -> dict:
    return SourcesRepository(world.pg).get(SOURCE_ID, OWNER)


def _ruled_out(sites) -> None:
    sites[ROBOTS] = RULED_OUT


def _ruled_out_and_the_sitemap_down(sites) -> None:
    sites.update({ROBOTS: RULED_OUT, SITEMAP: requests.Timeout("read timed out")})


def _gone(sites) -> None:
    sites.clear()


EXPLAINED = [
    pytest.param(WHOLE_SITE, _ruled_out, id="disallowed"),
    pytest.param(WHOLE_SITE, _ruled_out_and_the_sitemap_down, id="disallowed, not listed whole"),
    pytest.param(TWO_PAGES, _gone, id="gone"),
]


def _assert_empty(world, published) -> None:
    assert published[-1][0] == "source.ingest.completed"
    assert (published[-1][1]["tokens"], published[-1][1]["pages"]) == (0, 0)
    assert world.rows() == world.tree() == {}
    row = _row(world)
    assert row["metadata"]["website"]["pages"] == 0 and not row["metadata"].get("fetch_failures")


@pytest.fixture(autouse=True)
def _api_and_pipeline(remote_world, monkeypatch):
    """What the tracer's fakes leave out: the pipeline refuses an empty batch, the API stores the totals."""
    embed = worker.embed_and_store_documents

    def _embed(docs, *args, **kwargs):
        if not any(doc.page_content.strip() for doc in docs):
            raise DocumentParseError("No text could be extracted from this file.")
        return embed(docs, *args, **kwargs)

    monkeypatch.setattr(worker, "embed_and_store_documents", _embed)
    upload = worker.upload_index

    def _upload(full_path, file_data):
        answer = upload(full_path, file_data)
        if not file_data.get("staged"):
            SourcesRepository(remote_world.pg).update(
                file_data["id"], file_data["user"], {"chunk_count": int(file_data["chunk_count"])},
            )
        return answer

    monkeypatch.setattr(worker, "upload_index", _upload)


@pytest.mark.unit
class TestAnExplainedEmptyRebuild:
    @pytest.mark.parametrize("staged", [False, True])
    @pytest.mark.parametrize("config, change", EXPLAINED)
    def test_it_removes_the_pages_and_embeds_nothing(
        self, remote_world, fake_web, published, config, change, staged,
    ):
        sites = _web()
        fake_web(sites)
        remote_world.ingest("website", config)
        assert set(remote_world.rows()) == {A, B}
        remote_world.staged = staged
        remote_world.forget_manifest()
        change(sites)
        remote_world.embedded.clear()

        remote_world.sync("website", config)

        assert remote_world.store().get_chunks() == [] and remote_world.embedded == []
        _assert_empty(remote_world, published)
        # Rebuilt again while still empty (its settings changed once more), then filled.
        remote_world.forget_manifest()
        remote_world.sync("website", config)
        _assert_empty(remote_world, published)
        sites.pop(ROBOTS, None)
        sites.update(_web())
        remote_world.sync("website", config)
        assert set(remote_world.rows()) == {A, B}

    @pytest.mark.parametrize("staged", [False, True])
    @pytest.mark.parametrize("config, change", EXPLAINED)
    def test_it_keeps_the_chunks_added_by_hand(self, remote_world, fake_web, config, change, staged):
        sites = _web()
        fake_web(sites)
        remote_world.ingest("website", config)
        _hand_chunk(remote_world, HAND, None, "tracer")
        remote_world.staged = staged
        remote_world.forget_manifest()
        change(sites)

        remote_world.sync("website", config)

        assert _texts(remote_world) == [HAND]
        assert remote_world.tree() == {} and len(_row(remote_world)["metadata"]["manual_chunks"]) == 1

    def test_the_empty_faiss_index_opens_and_takes_pages_again(
        self, remote_world, fake_web, published, monkeypatch, tmp_path,
    ):
        """The real embedding pipeline and FAISS files: only an accepted upload replaces the live index."""
        from docsgpt.parser import embedding_pipeline
        from docsgpt.storage.local import LocalStorage
        from docsgpt.vectorstore.faiss import FaissStore
        from docsgpt.vectorstore.vector_creator import VectorCreator
        from tests.vectorstore.test_faiss import _FakeEmbeddings

        storage = LocalStorage(base_dir=str(tmp_path / "faiss"))
        embeddings = _FakeEmbeddings()
        monkeypatch.setattr(settings, "VECTOR_STORE", "faiss")
        monkeypatch.setattr("docsgpt.vectorstore.faiss.StorageCreator.get_storage", lambda: storage)
        monkeypatch.setattr("docsgpt.vectorstore.base.BaseVectorStore._get_embeddings", lambda *a, **k: embeddings)
        monkeypatch.setattr(VectorCreator, "create_vectorstore", lambda kind, *a, **k: FaissStore(*a, **k))
        monkeypatch.setattr(embedding_pipeline, "db_session", worker.db_session)
        monkeypatch.setattr(embedding_pipeline, "publish_user_event", lambda *a, **k: None)
        monkeypatch.setattr(worker, "embed_and_store_documents", embedding_pipeline.embed_and_store_documents)
        monkeypatch.setattr(worker, "assert_index_complete", embedding_pipeline.assert_index_complete)
        upload = worker.upload_index

        def _publish(directory, fields):
            payloads = {field: Path(path).read_bytes() for field, path in FaissStore.index_files(directory).items()}
            FaissStore.store_index_files(storage, SOURCE_ID, payloads)
            return upload(directory, fields)

        monkeypatch.setattr(worker, "upload_index", _publish)
        remote_world.task.request.id = None
        sites = _web()
        fake_web(sites)
        remote_world.ingest("website", WHOLE_SITE)
        assert len(FaissStore(SOURCE_ID, "key").get_chunks()) == 2
        remote_world.forget_manifest()
        _ruled_out_and_the_sitemap_down(sites)

        remote_world.sync("website", WHOLE_SITE)

        assert FaissStore(SOURCE_ID, "key").search("page") == []
        _assert_empty(remote_world, published)
        sites.pop(ROBOTS)
        sites.update(_web())
        remote_world.sync("website", WHOLE_SITE)
        assert len(FaissStore(SOURCE_ID, "key").get_chunks()) == 2

    def test_a_repository_emptied_before_a_rebuild_is_an_empty_source(self, remote_world, github_repo, published):
        github_repo["a.md"] = b"# A\n\nA file of the repository.\n"
        remote_world.ingest("github", REPOSITORY)
        assert remote_world.rows()
        remote_world.forget_manifest()
        github_repo.clear()

        remote_world.sync("github", REPOSITORY)

        assert published[-1][0] == "source.ingest.completed"
        assert remote_world.store().get_chunks() == [] and remote_world.rows() == remote_world.tree() == {}


@pytest.mark.unit
class TestAnUnexplainedEmptyRebuild:
    @pytest.mark.parametrize("staged", [False, True])
    @pytest.mark.parametrize("answers", [
        pytest.param({ROBOTS: requests.Timeout("read timed out")}, id="robots.txt out of reach"),
        pytest.param({SITEMAP: requests.Timeout("read timed out")}, id="sitemap out of reach"),
        pytest.param({A: ("text/html", ""), B: ("text/html", "")}, id="pages without text"),
    ])
    def test_it_keeps_every_page(self, remote_world, fake_web, answers, staged):
        sites = _web()
        fake_web(sites)
        remote_world.ingest("website", WHOLE_SITE)
        before = sorted(_texts(remote_world))
        remote_world.staged = staged
        remote_world.forget_manifest()
        sites.update(answers)

        remote_world.sync("website", WHOLE_SITE)

        assert sorted(_texts(remote_world)) == before and set(remote_world.rows()) == {A, B}

    @pytest.mark.parametrize("staged", [False, True])
    def test_a_source_already_empty_has_nothing_to_keep(self, remote_world, fake_web, published, staged):
        sites = _web()
        fake_web(sites)
        remote_world.staged = staged
        remote_world.ingest("website", WHOLE_SITE)
        sites[ROBOTS] = RULED_OUT
        remote_world.forget_manifest()
        remote_world.sync("website", WHOLE_SITE)
        assert remote_world.tree() == {}
        remote_world.forget_manifest()
        sites[ROBOTS] = requests.Timeout("read timed out")

        remote_world.sync("website", WHOLE_SITE)

        _assert_empty(remote_world, published)

    @pytest.mark.parametrize("tree", ["{}", '{"a.md": {"type": "text/markdown"}, "b.md": {"type": "text/markdown"}}'])
    def test_a_failed_page_no_leaf_can_be_matched_to_stops_it(self, remote_world, fake_web, tree):
        # A tree from before leaves kept their address: which of the two pages failed can't be told.
        sites = _web()
        fake_web(sites)
        remote_world.ingest("website", TWO_PAGES)
        before = _texts(remote_world)
        remote_world.pg.execute(
            text("UPDATE sources SET directory_structure = CAST(:tree AS jsonb) WHERE id = CAST(:id AS uuid)"),
            {"tree": tree, "id": SOURCE_ID},
        )
        remote_world.forget_manifest()
        del sites[A]
        sites[B] = requests.Timeout("read timed out")

        with pytest.raises(DocumentParseError):
            remote_world.sync("website", TWO_PAGES)

        assert _texts(remote_world) == before
