"""GitHub files whose blob did not change still take the repository's current facts (its licence, its branch).

On the per-file path a file whose blob id is the one indexed is not fetched.
When the repository's own facts moved since it was indexed, it is read again:
its text is unchanged, so its chunks' metadata is rewritten, nothing embedded.
"""

# The fixtures are imported from the tracer tests and taken by name (F811).
# ruff: noqa: F811

from __future__ import annotations

import pytest

from docsgpt.core.settings import settings
from docsgpt.parser.remote.github_loader import GitHubLoader
from tests.worker.test_document_tracer import (  # noqa: F401 - fixtures taken by name
    CHAPTER,
    GITHUB_REPO,
    NOTES,
    NOTES_EDITED,
    github_repo,
    remote_world,
)

# Taken before the tracer's fixture stands in for it.
_REAL_DEFAULT_BRANCH = GitHubLoader.get_default_branch


def _licence(monkeypatch, name):
    from docsgpt.parser.remote.github_loader import GitHubLoader

    def _branch(self, repo):
        self.license = name
        return "main"

    monkeypatch.setattr(GitHubLoader, "get_default_branch", _branch)


def _repository_lookup(monkeypatch, files, licence):
    """Serve ``/repos/{name}`` with ``licence`` (``state["licence"]`` after) through the real branch lookup.

    It fails while ``down`` is set.
    """
    from types import SimpleNamespace

    import requests

    state = {"down": False, "licence": licence}

    def get(url, *args, **kwargs):
        if url == "https://api.github.com/repos/Acme/Handbook":
            if state["down"]:
                raise requests.ConnectionError("GitHub is unreachable")
            record = {"default_branch": "main", "license": {"spdx_id": state["licence"]}}
            return SimpleNamespace(status_code=200, headers={}, json=lambda: record)
        return files.get(url, *args, **kwargs)

    monkeypatch.setattr(GitHubLoader, "get_default_branch", _REAL_DEFAULT_BRANCH)
    monkeypatch.setattr("docsgpt.parser.remote.github_loader.requests.get", get)
    return state


def _origins(world, path):
    return [chunk["metadata"].get("origin") for chunk in world.store().get_chunks() if chunk["metadata"]["path"] == path]


@pytest.mark.unit
class TestRepositoryFactsOnHeldFiles:
    def test_a_new_licence_reaches_a_file_whose_blob_did_not_change_without_embedding_it(
        self, remote_world, github_repo, monkeypatch,
    ):
        monkeypatch.setattr(settings, "GITHUB_INGEST_MAX_ARCHIVE_BYTES", 0)
        _licence(monkeypatch, "MIT")
        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        remote_world.ingest("github", GITHUB_REPO)
        assert all(origin.get("license") == "MIT" for origin in _origins(remote_world, "README.md"))
        remote_world.embedded.clear()

        # The commit changes the licence and the guide; the README's blob is the one indexed.
        _licence(monkeypatch, "Apache-2.0")
        github_repo["docs/guide.md"] = NOTES_EDITED
        result = remote_world.sync("github", GITHUB_REPO)

        assert result["files_changed"] == 1
        origins = _origins(remote_world, "README.md")
        assert origins and all(origin.get("license") == "Apache-2.0" for origin in origins)
        # Only the guide's new text was embedded.
        assert len(remote_world.embedded) == 1

    @pytest.mark.parametrize("archive", [False, True], ids=["per-file", "archive"])
    def test_a_failed_repository_lookup_keeps_the_licence_the_index_has(
        self, remote_world, github_repo, monkeypatch, archive,
    ):
        """The licence is then unknown, not removed: a file whose blob did not change is neither read nor rewritten."""
        monkeypatch.setattr(settings, "GITHUB_INGEST_MAX_ARCHIVE_BYTES", 1 << 20 if archive else 0)
        lookup = _repository_lookup(monkeypatch, github_repo, "MIT")
        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        remote_world.ingest("github", GITHUB_REPO)
        assert all(origin.get("license") == "MIT" for origin in _origins(remote_world, "README.md"))
        github_repo.requests.clear()

        lookup["down"] = True
        github_repo["docs/guide.md"] = NOTES_EDITED
        result = remote_world.sync("github", GITHUB_REPO)

        assert result["files_changed"] == 1 and not result.get("files_metadata_updated")
        origins = _origins(remote_world, "README.md")
        assert origins and all(origin.get("license") == "MIT" for origin in origins)
        if not archive:
            assert [url.rsplit("/contents/", 1)[1].split("?")[0] for url in github_repo.downloads()] == [
                "docs/guide.md",
            ]
        else:
            downloads = github_repo.downloads()
            assert downloads and all("/tarball/" in url for url in downloads)

    @pytest.mark.parametrize("archive", [False, True], ids=["per-file", "archive"])
    def test_a_licence_changed_during_a_lookup_outage_arrives_once_github_is_back(
        self, remote_world, github_repo, monkeypatch, archive,
    ):
        """A sync whose lookup failed stores no fingerprint, so the next one reads the repository again."""
        if not archive:
            monkeypatch.setattr(settings, "GITHUB_INGEST_MAX_ARCHIVE_BYTES", 0)
        lookup = _repository_lookup(monkeypatch, github_repo, "MIT")
        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        remote_world.ingest("github", GITHUB_REPO)

        # One commit changes the licence and the guide while the repository lookup is down.
        lookup["down"] = True
        lookup["licence"] = "Apache-2.0"
        github_repo["docs/guide.md"] = NOTES_EDITED
        remote_world.sync("github", GITHUB_REPO)
        assert all(origin.get("license") == "MIT" for origin in _origins(remote_world, "README.md"))

        # GitHub is back, with no new commit.
        lookup["down"] = False
        remote_world.sync("github", GITHUB_REPO)

        origins = _origins(remote_world, "README.md")
        assert origins and all(origin.get("license") == "Apache-2.0" for origin in origins)

    def test_an_unchanged_licence_leaves_a_held_file_unfetched(self, remote_world, github_repo, monkeypatch):
        monkeypatch.setattr(settings, "GITHUB_INGEST_MAX_ARCHIVE_BYTES", 0)
        _licence(monkeypatch, "MIT")
        github_repo.update({"README.md": NOTES, "docs/guide.md": CHAPTER})
        remote_world.ingest("github", GITHUB_REPO)
        github_repo.requests.clear()

        github_repo["docs/guide.md"] = NOTES_EDITED
        remote_world.sync("github", GITHUB_REPO)

        assert [url.rsplit("/contents/", 1)[1].split("?")[0] for url in github_repo.downloads()] == ["docs/guide.md"]
