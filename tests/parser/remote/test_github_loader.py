import base64
import datetime
import pytest
from unittest.mock import patch, MagicMock
import requests

from docsgpt.parser.remote.github_loader import GitHubLoader


@pytest.fixture(autouse=True)
def _no_instance_token(monkeypatch):
    """No ``GITHUB_ACCESS_TOKEN`` from the environment: with one, ``load_data``
    checks the repository's visibility against the real GitHub API. Tests that
    need the instance token set it themselves."""
    from docsgpt.core.settings import settings

    monkeypatch.setattr(settings, "GITHUB_ACCESS_TOKEN", None)


@pytest.fixture(autouse=True)
def _per_file_fetches(monkeypatch):
    """These tests cover the tree + per-file path, which ``load_data`` falls back
    to when the repository archive can't be read; the archive itself is
    covered in ``test_github_archive.py``."""
    monkeypatch.setattr(GitHubLoader, "_read_archive", lambda self, repo, branch: None)


def make_response(json_data=None, status_code=200, raise_error=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    if raise_error is not None:
        resp.raise_for_status.side_effect = raise_error
    else:
        resp.raise_for_status.return_value = None
    return resp


class TestGitHubLoaderFetchFileContent:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_text_file_base64_decoded(self, mock_get):
        loader = GitHubLoader()
        content_str = "Hello from README"
        b64 = base64.b64encode(content_str.encode("utf-8")).decode("utf-8")
        mock_get.return_value = make_response({"encoding": "base64", "content": b64})

        result = loader.fetch_file_content("owner/repo", "README.md")

        assert result == content_str
        mock_get.assert_called_once_with(
            "https://api.github.com/repos/owner/repo/contents/README.md",
            headers=loader.headers,
            timeout=100,
        )

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_binary_file_skipped(self, mock_get):
        loader = GitHubLoader()
        mock_get.return_value = make_response({"encoding": "base64", "content": "AAAA"})

        result = loader.fetch_file_content("owner/repo", "image.png")

        assert result is None

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_non_base64_plain_content(self, mock_get):
        loader = GitHubLoader()
        mock_get.return_value = make_response({"encoding": "", "content": "Plain text"})

        result = loader.fetch_file_content("owner/repo", "file.txt")

        assert result == "Plain text"

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_http_error_raises(self, mock_get):
        loader = GitHubLoader()
        http_err = requests.HTTPError("Not found")
        mock_get.return_value = make_response(status_code=404, raise_error=http_err)

        with pytest.raises(requests.HTTPError):
            loader.fetch_file_content("owner/repo", "missing.txt")


class TestGitHubLoaderFetchRepoFiles:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_recurses_directories(self, mock_get):
        loader = GitHubLoader()

        def side_effect(url, headers=None, timeout=None):
            if url.endswith("/contents/"):
                return make_response([
                    {"type": "file", "path": "README.md"},
                    {"type": "dir", "path": "src"},
                ])
            elif url.endswith("/contents/src"):
                return make_response([
                    {"type": "file", "path": "src/main.py"},
                    {"type": "file", "path": "src/util.py"},
                ])
            raise AssertionError(f"Unexpected URL: {url}")

        mock_get.side_effect = side_effect

        files = loader.fetch_repo_files("owner/repo", path="")
        assert set(files) == {"README.md", "src/main.py", "src/util.py"}


class TestGitHubLoaderLoadData:
    def test_load_data_builds_documents_from_files(self, monkeypatch):
        loader = GitHubLoader()

        # Stub out network-dependent methods
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        monkeypatch.setattr(
            loader, "fetch_repo_tree",
            lambda repo, branch: ([("README.md", 10), ("src/main.py", 10)], False),
        )

        def fake_fetch_content(repo, file_path):
            return f"content for {file_path}"

        monkeypatch.setattr(loader, "fetch_file_content", fake_fetch_content)

        docs = loader.load_data("https://github.com/owner/repo")

        assert len(docs) == 2
        assert docs[0].text == "content for README.md"
        # Keyed by repository and path; titled by the file name when its identity is stamped.
        assert docs[0].extra_info == {
            "file_path": "README.md",
            "source": "https://github.com/owner/repo/blob/main/README.md",
            "doc_key": "owner/repo:README.md",
            "url": "https://github.com/owner/repo/blob/main/README.md",
            # No tarball, so no commit: the link stays on the branch.
            "origin": {"branch": "main"},
        }
        assert docs[1].text == "content for src/main.py"
        assert docs[1].extra_info == {
            "file_path": "src/main.py",
            "source": "https://github.com/owner/repo/blob/main/src/main.py",
            "doc_key": "owner/repo:src/main.py",
            "url": "https://github.com/owner/repo/blob/main/src/main.py",
            "origin": {"branch": "main"},
        }




class TestGitHubLoaderIsTextFile:
    def test_known_extension(self):
        loader = GitHubLoader()
        assert loader.is_text_file("app.py") is True
        assert loader.is_text_file("data.json") is True

    def test_unknown_extension_with_text_mime(self):
        loader = GitHubLoader()
        assert loader.is_text_file("file.xml") is True

    def test_binary_file(self):
        loader = GitHubLoader()
        assert loader.is_text_file("image.png") is False

    @patch("docsgpt.parser.remote.github_loader.mimetypes.guess_type")
    def test_mime_fallback_text(self, mock_mime):
        mock_mime.return_value = ("text/plain", None)
        loader = GitHubLoader()
        assert loader.is_text_file("unknownfile.xyz") is True


class TestGitHubLoaderMakeRequest:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_success(self, mock_get):
        loader = GitHubLoader()
        mock_get.return_value = make_response({"ok": True}, 200)
        resp = loader._make_request("http://example.com")
        assert resp.status_code == 200

    @patch("docsgpt.parser.remote.github_loader.time.sleep")
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_rate_limit_retry(self, mock_get, mock_sleep):
        loader = GitHubLoader()
        rate_resp = MagicMock()
        rate_resp.status_code = 403
        rate_resp.json.return_value = {"message": "API rate limit exceeded"}
        rate_resp.headers = {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "9999999",
        }
        ok_resp = make_response({"ok": True}, 200)
        mock_get.side_effect = [rate_resp, ok_resp]

        resp = loader._make_request("http://example.com", max_retries=2)
        assert resp.status_code == 200
        mock_sleep.assert_called_once()

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_rate_limit_exhausted(self, mock_get):
        loader = GitHubLoader()
        rate_resp = MagicMock()
        rate_resp.status_code = 403
        rate_resp.json.return_value = {"message": "API rate limit exceeded"}
        rate_resp.headers = {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "9999",
        }
        mock_get.return_value = rate_resp

        with pytest.raises(Exception, match="rate limit exceeded"):
            loader._make_request("http://example.com", max_retries=1)

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_403_non_rate_limit(self, mock_get):
        loader = GitHubLoader()
        resp = MagicMock()
        resp.status_code = 403
        resp.json.return_value = {"message": "Forbidden - need auth"}
        resp.headers = {"X-RateLimit-Remaining": "50", "X-RateLimit-Reset": "9999"}
        mock_get.return_value = resp

        with pytest.raises(Exception, match="GitHub API error"):
            loader._make_request("http://example.com", max_retries=1)

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_other_error_raises(self, mock_get):
        loader = GitHubLoader()
        resp = make_response(
            status_code=500,
            raise_error=requests.HTTPError("Server Error"),
        )
        mock_get.return_value = resp

        with pytest.raises(requests.HTTPError):
            loader._make_request("http://example.com", max_retries=1)


class TestGitHubLoaderFetchRepoFilesErrors:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_api_error_message_in_dict(self, mock_get):
        loader = GitHubLoader()
        mock_get.return_value = make_response(
            {"message": "Not Found"}, 200
        )

        with pytest.raises(Exception, match="GitHub API error"):
            loader.fetch_repo_files("owner/repo")

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_non_list_response(self, mock_get):
        loader = GitHubLoader()
        mock_get.return_value = make_response("not a list", 200)

        with pytest.raises(TypeError, match="Expected list"):
            loader.fetch_repo_files("owner/repo")


class TestGitHubLoaderFetchFileContentEdgeCases:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_empty_base64_text_returns_none(self, mock_get):
        loader = GitHubLoader()
        b64 = base64.b64encode(b"").decode("utf-8")
        mock_get.return_value = make_response(
            {"encoding": "base64", "content": b64}
        )
        result = loader.fetch_file_content("owner/repo", "empty.py")
        assert result is None

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_empty_non_base64_returns_none(self, mock_get):
        loader = GitHubLoader()
        mock_get.return_value = make_response(
            {"encoding": "none", "content": "   "}
        )
        result = loader.fetch_file_content("owner/repo", "empty.txt")
        assert result is None

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_decode_failure_returns_none(self, mock_get):
        loader = GitHubLoader()
        mock_get.return_value = make_response(
            {"encoding": "base64", "content": "invalid!!base64"}
        )
        result = loader.fetch_file_content("owner/repo", "broken.py")
        assert result is None


class TestGitHubLoaderLoadDataSkipsNone:
    def test_skips_binary_files(self, monkeypatch):
        loader = GitHubLoader()
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        monkeypatch.setattr(
            loader, "fetch_repo_tree",
            lambda repo, branch: ([("a.py", 10), ("b.png", 10)], False),
        )

        def fake_content(repo, fp):
            return "code" if fp == "a.py" else None

        monkeypatch.setattr(loader, "fetch_file_content", fake_content)
        docs = loader.load_data("https://github.com/o/r")
        assert len(docs) == 1
        assert docs[0].doc_id == "a.py"


class TestGitHubLoaderFetchFailures:
    def test_a_file_whose_fetch_fails_is_reported_and_a_gone_one_is_not(self, monkeypatch):
        import requests

        loader = GitHubLoader()
        monkeypatch.setattr(loader, "_read_archive", lambda repo, branch: None)
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        monkeypatch.setattr(
            loader, "fetch_repo_tree", lambda repo, branch: ([("a.py", 5), ("down.py", 5), ("gone.py", 5)], False),
        )

        def fetch(repo, path):
            if path == "down.py":
                raise requests.ConnectionError("connection reset")
            if path == "gone.py":
                response = requests.Response()
                response.status_code = 404
                raise requests.HTTPError("404 Not Found", response=response)
            return "code"

        monkeypatch.setattr(loader, "fetch_file_content", fetch)

        docs = loader.load_data("https://github.com/o/r")

        assert [d.doc_id for d in docs] == ["a.py"]
        assert loader.fetch_failed == {"down.py": "connection reset"}


class TestGitHubLoaderListingComplete:
    """``listing_complete`` lets a sync read an empty load as a repository emptied of its files."""

    def test_a_repository_listed_whole_is_complete_even_when_empty(self, monkeypatch):
        loader = GitHubLoader()
        assert loader.listing_complete is False
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        monkeypatch.setattr(loader, "fetch_repo_tree", lambda repo, branch: ([("logo.png", 5)], False))

        assert loader.load_data("owner/repo") == []
        assert loader.listing_complete is True

    def test_a_load_stopped_by_a_rate_limit_is_not_complete(self, monkeypatch):
        from docsgpt.parser.remote.github_loader import GitHubRateLimited

        loader = GitHubLoader()
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        monkeypatch.setattr(loader, "fetch_repo_tree", lambda repo, branch: ([("a.py", 5)], False))
        monkeypatch.setattr(loader, "fetch_file_content", lambda repo, path: "code")
        loader.load_data("owner/repo")
        assert loader.listing_complete is True

        def limited(repo, path):
            raise GitHubRateLimited(datetime.datetime(2099, 1, 1, tzinfo=datetime.timezone.utc))

        monkeypatch.setattr(loader, "fetch_file_content", limited)
        with pytest.raises(GitHubRateLimited):
            loader.load_data("owner/repo")
        assert loader.listing_complete is False

    def test_a_walk_that_fails_part_way_is_not_complete(self, monkeypatch):
        loader = GitHubLoader()
        loader.listing_complete = True
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        monkeypatch.setattr(loader, "fetch_repo_tree", lambda repo, branch: ([], True))

        def walk(repo, path=""):
            raise requests.ConnectionError("connection reset")

        monkeypatch.setattr(loader, "fetch_repo_entries", walk)
        with pytest.raises(requests.ConnectionError):
            loader.load_data("owner/repo")
        assert loader.listing_complete is False

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_a_tree_answer_without_a_tree_is_not_read_as_an_empty_repository(self, mock_get):
        mock_get.return_value = make_response({"sha": "abc"})

        with pytest.raises(Exception, match="no tree"):
            GitHubLoader().fetch_repo_tree("owner/repo", "main")


class TestGitHubLoaderRobustness:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_fetch_repo_files_non_json_raises(self, mock_get):
        resp = MagicMock()
        resp.json.side_effect = ValueError("No JSON")
        mock_get.return_value = resp
        with pytest.raises(ValueError):
            GitHubLoader().fetch_repo_files("owner/repo")

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_fetch_repo_files_unexpected_shape_missing_type_raises(self, mock_get):
        # Missing 'type' in items should raise KeyError when accessed
        mock_get.return_value = make_response([{"path": "README.md"}])
        with pytest.raises(KeyError):
            GitHubLoader().fetch_repo_files("owner/repo")

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_fetch_file_content_non_json_raises(self, mock_get):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.side_effect = ValueError("No JSON")
        mock_get.return_value = resp
        with pytest.raises(ValueError):
            GitHubLoader().fetch_file_content("owner/repo", "README.md")

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_fetch_file_content_unexpected_shape_missing_content_returns_none(self, mock_get):
        # encoding indicates base64 text, but 'content' key is missing
        # With the new code, the exception is caught and returns None (treated as binary/skipped)
        resp = make_response({"encoding": "base64"})
        mock_get.return_value = resp
        result = GitHubLoader().fetch_file_content("owner/repo", "file.txt")
        assert result is None

    @patch("docsgpt.parser.remote.github_loader.base64.b64decode")
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_large_binary_skip_does_not_decode(self, mock_get, mock_b64decode):
        # Ensure we don't attempt to decode large binary content for non-text files
        mock_b64decode.side_effect = AssertionError("b64decode should not be called for binary files")
        mock_get.return_value = make_response({"encoding": "base64", "content": "AAA"})
        result = GitHubLoader().fetch_file_content("owner/repo", "bigfile.bin")
        assert result is None


class TestGitHubLoaderNormalizeRepo:
    @pytest.mark.parametrize("raw,expected", [
        ("https://github.com/owner/repo", "owner/repo"),
        ("https://github.com/owner/repo.git", "owner/repo"),
        ("https://github.com/owner/repo/", "owner/repo"),
        ("http://github.com/owner/repo.git/", "owner/repo"),
        ("owner/repo", "owner/repo"),
        ("https://github.com/owner/repo?tab=readme-ov-file", "owner/repo"),
        ("https://github.com/owner/repo#readme", "owner/repo"),
        ("https://github.com/my%2Dorg/Docs%2EGPT", "my-org/Docs.GPT"),
        ("https://github.com/my%2dorg/Docs%2eGPT%2Egit/wiki", "my-org/Docs.GPT"),
        ("github.com/owner/repo.git/?tab=files#readme", "owner/repo"),
        ("owner/repo?next=https://example.com/file", "owner/repo"),
        ("owner/repo#links/to/examples", "owner/repo"),
        # Saved sources with extra path segments still read the whole repository.
        ("https://github.com/owner/repo/tree/main/sub", "owner/repo"),
        ("https://github.com/owner/repo/wiki/Home", "owner/repo"),
        ("https://github.com/owner/repo.git.git", "owner/repo"),
        # A clone URL's ".git" before a branch path is not the end of the
        # address, so the name segment drops it itself.
        ("https://github.com/owner/repo.git/tree/main", "owner/repo"),
        ("git@github.com:owner/repo.git", "owner/repo"),
        ("ssh://git@github.com/owner/repo.git", "owner/repo"),
        # An SSH address on another host is not a GitHub repository.
        ("git@gitlab.com:owner/repo.git", ""),
        ("https://gitlab.com/owner/repo", ""),
        # A bare host with a port has no owner segment.
        ("localhost:3000/owner", ""),
        ("owner", ""),
        ("", ""),
    ])
    def test_normalizes(self, raw, expected):
        assert GitHubLoader.normalize_repo(raw) == expected

    @pytest.mark.parametrize("raw,expected", [
        ("https://github.com/owner/repo/tree/main/sub", True),
        ("https://github.com/owner/repo/tree/dev", True),
        ("https://github.com/owner/repo/blob/main/README.md", True),
        ("www.github.com/owner/repo/TREE/main", True),
        ("owner/repo/blob/main/a.md", True),
        ("https://github.com/owner/repo.git/tree/main", True),
        # GitHub serves a percent-encoded route name as the route itself.
        ("https://github.com/owner/repo/%74ree/main", True),
        ("https://github.com/owner/repo/%62lob/main/a.md", True),
        ("https://github.com/owner/repo/%54REE/main", True),
        # The other routes that name a ref.
        ("https://github.com/owner/repo/blame/main/a.md", True),
        ("https://github.com/owner/repo/raw/main/a.md", True),
        ("https://github.com/owner/repo/commits/main", True),
        ("https://github.com/owner/repo/edit/main/a.md", True),
        # A tag, a commit, two refs, an archive of a ref, or a file action at a ref.
        ("https://github.com/owner/repo/releases/tag/v1", True),
        ("https://github.com/owner/repo/%72eleases/tag/v1", True),
        ("https://github.com/owner/repo/commit/1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b", True),
        ("https://github.com/owner/repo/compare/a...b", True),
        ("https://github.com/owner/repo/archive/refs/heads/main.zip", True),
        ("https://github.com/owner/repo/zipball/main", True),
        ("https://github.com/owner/repo/find/main", True),
        ("https://github.com/owner/repo/new/main/docs", True),
        # Every path past the root, regardless of route spelling or encoding.
        ("https://github.com/owner/repo/%2574ree/main", True),
        ("https://github.com/owner/repo/issues/1", True),
        ("https://github.com/owner/repo/wiki", True),
        ("https://github.com/owner/repo/wiki/Home#top", True),
        ("https://github.com/owner/repo/pull/12?diff=split", True),
        ("https://github.com/owner/repo/tags", True),
        ("https://github.com/owner/repo/unknown", True),
        ("https://github.com/owner/repo/.git/", True),
        ("git@github.com:owner/repo.git/wiki", True),
        ("ssh://git@github.com/owner/repo.git/wiki", True),
        ("git@github.com:owner/repo.git", False),
        ("git@gitlab.com:owner/repo/tree/main", False),
        ("https://github.com/owner/repo", False),
        ("https://github.com/owner/repo.git/", False),
        ("https://github.com/owner/repo?next=/tree/main", False),
        ("https://github.com/owner/repo.git/#readme/heading", False),
        ("owner/repo?tab=files/wiki#top", False),
        ("owner/repo", False),
        # A repository called "tree" or "blob" names nothing more.
        ("https://github.com/owner/tree", False),
        ("https://gitlab.com/owner/repo/tree/main", False),
        ("", False),
    ])
    def test_names_branch_or_path(self, raw, expected):
        """``normalize_repo`` keeps reducing such an address; the add route refuses it on this answer."""
        assert GitHubLoader.names_branch_or_path(raw) is expected

    def test_rejects_non_repo_url(self):
        """Regression: a pasted website URL used to be concatenated straight
        into the contents path and 404-loop."""
        loader = GitHubLoader()
        with pytest.raises(ValueError, match="Not a valid GitHub repository"):
            loader.load_data("https://suat-handbook.netlify.app/")


class TestGitHubLoaderSkipPaths:
    @pytest.mark.parametrize("path", [
        "node_modules/left-pad/index.js",
        "web/dist/app.js",
        "target/scala-2.13/Foo.class",
        "vendor/github.com/pkg/errors/errors.go",
        "package-lock.json",
        "assets/app.min.js",
        "build/output.map",
        ".venv/lib/thing.py",
        "src/__pycache__/mod.pyc",
    ])
    def test_skipped(self, path):
        assert GitHubLoader().should_skip_path(path) is True

    @pytest.mark.parametrize("path", [
        "README.md",
        "src/main/scala/zio/ZIO.scala",
        ".github/workflows/ci.yml",
        "docs/guide/setup.md",
        "Cargo.toml",
    ])
    def test_kept(self, path):
        assert GitHubLoader().should_skip_path(path) is False


class TestGitHubLoaderIsTextFileAdditions:
    @pytest.mark.parametrize("path", [
        "Cargo.toml", "main.go", "app.vue", "schema.proto",
        "infra.tf", "Dockerfile", "Makefile", "build.gradle",
    ])
    def test_newly_recognised_text(self, path):
        assert GitHubLoader().is_text_file(path) is True

    def test_env_files_are_not_ingested(self):
        """.env was in the allowlist, so a committed secrets file would be
        embedded verbatim into the vector index."""
        loader = GitHubLoader()
        assert loader.is_text_file("config/.env") is False
        assert loader.is_text_file(".env") is False


class TestGitHubLoaderSelectFiles:
    def test_applies_size_cap(self, monkeypatch):
        loader = GitHubLoader()
        monkeypatch.setattr(
            "docsgpt.parser.remote.github_loader.settings.GITHUB_INGEST_MAX_FILE_BYTES",
            100, raising=False,
        )
        entries = [("small.py", 50), ("huge.py", 5000), ("ok.md", 99)]
        assert loader.select_files(entries) == ["small.py", "ok.md"]

    def test_zero_cap_disables_limit(self, monkeypatch):
        loader = GitHubLoader()
        monkeypatch.setattr(
            "docsgpt.parser.remote.github_loader.settings.GITHUB_INGEST_MAX_FILE_BYTES",
            0, raising=False,
        )
        assert loader.select_files([("huge.py", 10**9)]) == ["huge.py"]

    def test_filters_binaries_and_vendored(self):
        entries = [
            ("README.md", 10), ("logo.png", 10),
            ("node_modules/x/i.js", 10), ("src/a.py", 10),
        ]
        assert GitHubLoader().select_files(entries) == ["README.md", "src/a.py"]


class TestGitHubLoaderTree:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_single_request_lists_all_blobs(self, mock_get):
        mock_get.return_value = make_response({
            "tree": [
                {"path": "README.md", "type": "blob", "size": 12},
                {"path": "src", "type": "tree"},
                {"path": "src/a.py", "type": "blob", "size": 34},
            ],
            "truncated": False,
        })
        entries, truncated = GitHubLoader().fetch_repo_tree("owner/repo", "main")

        assert entries == [("README.md", 12), ("src/a.py", 34)]
        assert truncated is False
        # One call for the whole repo, versus one per directory before.
        assert mock_get.call_count == 1

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_truncated_tree_falls_back_to_walk(self, mock_get, monkeypatch):
        loader = GitHubLoader()
        mock_get.return_value = make_response({"tree": [], "truncated": True})
        monkeypatch.setattr(
            loader, "fetch_repo_entries", lambda repo, path="": [("README.md", 10)]
        )
        assert loader._list_candidate_files("owner/repo", "main") == ["README.md"]


class TestGitHubLoaderTruncatedTreeWalk:
    """The ``/contents/`` walk used when the tree listing is truncated must
    apply the same skip-list and size cap as the tree path."""

    LISTINGS = {
        "": [
            {"type": "file", "path": "README.md", "size": 100},
            {"type": "dir", "path": "docs"},
            {"type": "dir", "path": "node_modules"},
            {"type": "dir", "path": ".cache"},
            {"type": "dir", "path": "data"},
        ],
        "docs": [{"type": "file", "path": "docs/guide.md", "size": 200}],
        "node_modules": [{"type": "dir", "path": "node_modules/lodash"}],
        "node_modules/lodash": [{"type": "file", "path": "node_modules/lodash/README.md", "size": 10}],
        ".cache": [{"type": "file", "path": ".cache/notes.md", "size": 10}],
        "data": [{"type": "file", "path": "data/dump.json", "size": 5 * 1024 * 1024}],
    }

    def _fake_get(self, requested):
        def side_effect(url, headers=None, timeout=None):
            path = url.split("/contents/", 1)[1]
            requested.append(path)
            if path not in self.LISTINGS:
                raise AssertionError(f"Unexpected URL: {url}")
            return make_response(self.LISTINGS[path])

        return side_effect

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_walk_does_not_request_skipped_directories(self, mock_get):
        requested = []
        mock_get.side_effect = self._fake_get(requested)

        GitHubLoader().fetch_repo_entries("owner/repo")

        assert requested == ["", "docs", "data"]

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_walk_returns_sizes_from_the_listing(self, mock_get):
        mock_get.side_effect = self._fake_get([])

        entries = GitHubLoader().fetch_repo_entries("owner/repo")

        assert entries == [
            ("README.md", 100), ("docs/guide.md", 200), ("data/dump.json", 5 * 1024 * 1024),
        ]

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_fetch_repo_files_still_returns_paths(self, mock_get):
        mock_get.side_effect = self._fake_get([])

        assert GitHubLoader().fetch_repo_files("owner/repo") == [
            "README.md", "docs/guide.md", "data/dump.json",
        ]

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_fallback_applies_the_size_cap(self, mock_get, monkeypatch):
        """Regression: the fallback passed a size of 0 for every file, so
        ``GITHUB_INGEST_MAX_FILE_BYTES`` never applied to it."""
        monkeypatch.setattr(
            "docsgpt.parser.remote.github_loader.settings.GITHUB_INGEST_MAX_FILE_BYTES",
            1024 * 1024, raising=False,
        )
        listing = self._fake_get([])

        def side_effect(url, headers=None, timeout=None):
            if "/git/trees/" in url:
                return make_response({"tree": [], "truncated": True})
            return listing(url, headers=headers, timeout=timeout)

        mock_get.side_effect = side_effect

        files = GitHubLoader()._list_candidate_files("owner/repo", "main")

        assert files == ["README.md", "docs/guide.md"]


class TestGitHubLoaderDefaultBranch:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_uses_repo_default_branch(self, mock_get):
        mock_get.return_value = make_response({"default_branch": "master"})
        assert GitHubLoader().get_default_branch("owner/repo") == "master"

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_falls_back_to_main(self, mock_get):
        mock_get.side_effect = requests.ConnectionError("boom")
        assert GitHubLoader().get_default_branch("owner/repo") == "main"

    def test_citation_url_uses_real_branch(self, monkeypatch):
        """Regression: blob/main was hard-coded, so every master-default
        repo produced dead source links."""
        loader = GitHubLoader()
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "master")
        monkeypatch.setattr(
            loader, "fetch_repo_tree", lambda repo, branch: ([("a.py", 5)], False)
        )
        monkeypatch.setattr(loader, "fetch_file_content", lambda r, p: "code")

        docs = loader.load_data("https://github.com/owner/repo")
        assert docs[0].extra_info["source"] == (
            "https://github.com/owner/repo/blob/master/a.py"
        )


class TestGitHubLoaderParallelFetch:
    def test_fetches_in_parallel_and_preserves_order(self, monkeypatch):
        loader = GitHubLoader()
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        paths = [f"f{i}.py" for i in range(10)]
        monkeypatch.setattr(
            loader, "fetch_repo_tree",
            lambda repo, branch: ([(p, 5) for p in paths], False),
        )
        monkeypatch.setattr(
            loader, "fetch_file_content", lambda r, p: f"body {p}"
        )

        docs = loader.load_data("https://github.com/owner/repo")
        assert [d.doc_id for d in docs] == paths

    def test_one_bad_file_does_not_sink_the_ingest(self, monkeypatch):
        loader = GitHubLoader()
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        monkeypatch.setattr(
            loader, "fetch_repo_tree",
            lambda repo, branch: ([("good.py", 5), ("bad.py", 5)], False),
        )

        def flaky(repo, path):
            if path == "bad.py":
                raise requests.HTTPError("500")
            return "code"
        monkeypatch.setattr(loader, "fetch_file_content", flaky)

        docs = loader.load_data("https://github.com/owner/repo")
        assert [d.doc_id for d in docs] == ["good.py"]


class TestGitHubLoaderStaleTokenFallback:
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_401_retries_unauthenticated(self, mock_get):
        """An expired PAT 401s even public repos; fall back to anonymous
        rather than failing the ingest outright."""
        loader = GitHubLoader()
        loader.access_token = "stale-token"
        unauthorized = MagicMock(status_code=401)
        ok = make_response({"ok": True}, 200)
        mock_get.side_effect = [unauthorized, ok]

        resp = loader._make_request("https://api.github.com/repos/o/r")

        assert resp.status_code == 200
        assert mock_get.call_count == 2
        # Second attempt carried no Authorization header.
        assert "Authorization" not in mock_get.call_args.kwargs["headers"]


def _stub_repo(loader, monkeypatch):
    monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
    monkeypatch.setattr(loader, "fetch_repo_tree", lambda repo, branch: ([("README.md", 5)], False))
    monkeypatch.setattr(loader, "fetch_file_content", lambda repo, path: "readme")


class TestGitHubLoaderConnectionToken:
    def test_uses_the_connections_token(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "GITHUB_ACCESS_TOKEN", "instance-token")
        loader = GitHubLoader()
        _stub_repo(loader, monkeypatch)
        with patch("docsgpt.parser.remote.github_loader.requests.get") as get:
            docs = loader.load_data({"repo_url": "owner/private-repo", "access_token": "user-token"})
        # A user's own token reads their private repos: no public check.
        get.assert_not_called()
        assert loader.headers["Authorization"] == "Bearer user-token"
        assert [d.doc_id for d in docs] == ["README.md"]

    def test_accepts_a_url_key_and_a_plain_string(self, monkeypatch):
        loader = GitHubLoader()
        _stub_repo(loader, monkeypatch)
        assert loader.load_data({"url": "https://github.com/owner/repo"})[0].extra_info["source"].startswith(
            "https://github.com/owner/repo/"
        )
        assert loader.load_data("owner/repo")

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_rejected_connection_token_is_not_retried_anonymously(self, mock_get):
        from docsgpt.parser.remote.github_loader import GitHubTokenRejected

        loader = GitHubLoader(access_token="revoked")
        mock_get.return_value = MagicMock(status_code=401)
        with pytest.raises(GitHubTokenRejected):
            loader._make_request("https://api.github.com/repos/o/r")
        assert mock_get.call_count == 1


class TestGitHubLoaderInstanceTokenIsPublicOnly:
    """GITHUB_ACCESS_TOKEN is shared by every user: it must never read a private repo."""

    @pytest.fixture(autouse=True)
    def _instance_token(self, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "GITHUB_ACCESS_TOKEN", "instance-token")

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_private_repo_is_refused(self, mock_get, monkeypatch):
        from docsgpt.parser.remote.github_loader import PrivateRepositoryError

        loader = GitHubLoader()
        _stub_repo(loader, monkeypatch)
        fetched = MagicMock()
        monkeypatch.setattr(loader, "fetch_file_content", fetched)
        mock_get.return_value = make_response({"private": True, "visibility": "private"})

        with pytest.raises(PrivateRepositoryError, match="Connect"):
            loader.load_data("https://github.com/acme/secret")
        fetched.assert_not_called()

    @pytest.mark.parametrize("status", [404, 403])
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_unreadable_repo_is_refused(self, mock_get, status, monkeypatch):
        from docsgpt.parser.remote.github_loader import PrivateRepositoryError

        loader = GitHubLoader()
        _stub_repo(loader, monkeypatch)
        mock_get.return_value = make_response({"message": "Not Found"}, status_code=status)
        with pytest.raises(PrivateRepositoryError):
            loader.load_data("acme/secret")

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_internal_repo_is_refused(self, mock_get, monkeypatch):
        from docsgpt.parser.remote.github_loader import PrivateRepositoryError

        loader = GitHubLoader()
        _stub_repo(loader, monkeypatch)
        mock_get.return_value = make_response({"private": False, "visibility": "internal"})
        with pytest.raises(PrivateRepositoryError):
            loader.load_data("acme/internal")

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_public_repo_uses_the_instance_token(self, mock_get, monkeypatch):
        loader = GitHubLoader()
        _stub_repo(loader, monkeypatch)
        mock_get.return_value = make_response({"private": False, "visibility": "public"})

        docs = loader.load_data("owner/repo")

        assert [d.doc_id for d in docs] == ["README.md"]
        assert mock_get.call_args.kwargs["headers"]["Authorization"] == "Bearer instance-token"

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_stale_instance_token_reads_public_repos_anonymously(self, mock_get, monkeypatch):
        loader = GitHubLoader()
        _stub_repo(loader, monkeypatch)
        mock_get.side_effect = [MagicMock(status_code=401), make_response({"private": False})]

        assert loader.load_data("owner/repo")
        assert "Authorization" not in loader.headers


def _rate_limited(reset_in_seconds=None, retry_after=None, status=403):
    import time as _time

    headers = {}
    if reset_in_seconds is not None:
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(_time.time()) + reset_in_seconds)}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    resp = MagicMock(status_code=status, headers=headers)
    resp.json.return_value = {"message": "API rate limit exceeded for user ID 1."}
    return resp


@pytest.mark.unit
class TestGitHubLoaderRateLimit:
    """A rate limit stops the ingest with the reset time; it never skips files."""

    @patch("docsgpt.parser.remote.github_loader.time.sleep")
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_a_long_reset_is_not_waited_out(self, mock_get, mock_sleep):
        from docsgpt.parser.remote.github_loader import GitHubRateLimited

        mock_get.return_value = _rate_limited(reset_in_seconds=2800)
        loader = GitHubLoader(access_token="github_pat_x")
        with pytest.raises(GitHubRateLimited) as caught:
            loader._make_request("https://api.github.com/repos/o/r")
        mock_sleep.assert_not_called()
        assert mock_get.call_count == 1
        assert "UTC" in str(caught.value)
        assert "GITHUB_ACCESS_TOKEN" not in str(caught.value)

    @patch("docsgpt.parser.remote.github_loader.time.sleep")
    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_a_short_secondary_limit_is_waited_out(self, mock_get, mock_sleep):
        mock_get.side_effect = [_rate_limited(retry_after=5, status=429), make_response({"ok": True}, 200)]
        loader = GitHubLoader(access_token="github_pat_x")
        assert loader._make_request("https://api.github.com/repos/o/r").status_code == 200
        mock_sleep.assert_called_once_with(5)

    def test_a_rate_limited_file_stops_the_ingest_instead_of_skipping(self, monkeypatch):
        from docsgpt.parser.remote.github_loader import GitHubRateLimited

        loader = GitHubLoader()
        monkeypatch.setattr(loader, "_max_workers", lambda: 1)
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        paths = [f"f{i}.py" for i in range(20)]
        monkeypatch.setattr(loader, "fetch_repo_tree", lambda repo, branch: ([(p, 5) for p in paths], False))
        fetched = []

        def fetch(repo, path):
            fetched.append(path)
            if path == "f2.py":
                raise GitHubRateLimited(datetime.datetime(2099, 1, 1, 12, 55, tzinfo=datetime.timezone.utc))
            return "code"

        monkeypatch.setattr(loader, "fetch_file_content", fetch)
        with pytest.raises(GitHubRateLimited):
            loader.load_data("owner/repo")
        # The files after the limit are not requested only to fail too.
        assert fetched == ["f0.py", "f1.py", "f2.py"]

    @patch("docsgpt.parser.remote.github_loader.requests.get")
    def test_a_connection_token_error_does_not_mention_the_server_token(self, mock_get):
        resp = MagicMock(status_code=403, headers={"X-RateLimit-Remaining": "50"})
        resp.json.return_value = {"message": "Resource not accessible by personal access token"}
        mock_get.return_value = resp
        loader = GitHubLoader(access_token="github_pat_x")
        with pytest.raises(Exception, match="GitHub API error") as caught:
            loader._make_request("https://api.github.com/repos/o/r")
        assert "GITHUB_ACCESS_TOKEN" not in str(caught.value)


class TestGitHubLoaderFileCap:
    def test_a_tree_over_ingest_max_files_fails_before_any_file_is_fetched(self, monkeypatch):
        from docsgpt.core.settings import settings
        from docsgpt.parser.ingest_limits import IngestTooLarge

        monkeypatch.setattr(settings, "INGEST_MAX_FILES", 2)
        loader = GitHubLoader()
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        monkeypatch.setattr(
            loader, "fetch_repo_tree", lambda repo, branch: ([("a.py", 5), ("b.py", 5), ("c.py", 5)], False),
        )
        fetch = MagicMock(return_value="code")
        monkeypatch.setattr(loader, "fetch_file_content", fetch)

        with pytest.raises(IngestTooLarge):
            loader.load_data("https://github.com/owner/repo")
        fetch.assert_not_called()


@pytest.mark.unit
class TestGitHubLoaderFacts:
    def test_the_per_file_path_keeps_each_files_blob_id_from_the_tree_and_contents(self, monkeypatch):
        """M04: the tree and contents responses name each blob; no request is made for it."""
        loader = GitHubLoader()
        monkeypatch.setattr(loader, "get_default_branch", lambda repo: "main")
        tree = MagicMock(status_code=200)
        tree.json.return_value = {"tree": [
            {"type": "blob", "path": "a.md", "size": 3, "sha": "a" * 40},
            {"type": "blob", "path": "b.md", "size": 3, "sha": "b" * 40},
        ]}
        contents = {
            "a.md": {"encoding": "base64", "content": "YWFh", "sha": "a" * 40},
            "b.md": {"encoding": "base64", "content": "YmJi", "sha": "c" * 40},
        }

        def request(url, max_retries=3):
            if "/git/trees/" in url:
                return tree
            response = MagicMock(status_code=200)
            response.json.return_value = contents[url.rsplit("/", 1)[-1]]
            return response

        monkeypatch.setattr(loader, "_make_request", request)
        monkeypatch.setattr(loader, "_read_archive", lambda repo, branch: None)

        docs = loader.load_data("owner/repo")

        # The contents response read last wins: it names the bytes that were indexed.
        assert [d.extra_info.get("version") for d in docs] == ["a" * 40, "c" * 40]

    def test_a_default_branch_changed_after_the_fingerprint_still_reads_the_pinned_branch_and_commit(
        self, monkeypatch,
    ):
        """The fingerprint names ``branch@commit``: the load reads that pair, not the new branch's head."""
        sha = "d" * 40
        loader = GitHubLoader()
        repository = {"default_branch": "master"}
        tree = MagicMock(status_code=200)
        tree.json.return_value = {"tree": [{"type": "blob", "path": "a.md", "size": 3, "sha": "a" * 40}]}
        asked = []

        def request(url, max_retries=3):
            asked.append(url)
            response = MagicMock(status_code=200)
            if url.endswith("/repos/owner/repo"):
                response.json.return_value = dict(repository)
            elif "/branches/" in url:
                response.json.return_value = {"commit": {"sha": sha}}
            elif "/git/trees/" in url:
                return tree
            else:
                response.json.return_value = {"encoding": "base64", "content": "YWFh", "sha": "a" * 40}
            return response

        monkeypatch.setattr(loader, "_make_request", request)
        assert loader.sync_fingerprint("owner/repo") == f"owner/repo@master:{sha}"
        repository["default_branch"] = "main"

        (doc,) = loader.load_data("owner/repo")

        assert any(f"/git/trees/{sha}" in url for url in asked)
        assert all(url.endswith(f"?ref={sha}") for url in asked if "/contents/" in url)
        assert doc.extra_info["origin"]["branch"] == "master"
        assert doc.extra_info["source"] == f"https://github.com/owner/repo/blob/{sha}/a.md"
