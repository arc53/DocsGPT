import base64
import datetime
import hashlib
import logging
import math
import mimetypes
import re
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import unquote

import requests
import urllib3

from docsgpt.core.settings import settings
from docsgpt.parser.incremental import origin_tag
from docsgpt.parser.ingest_limits import check_file_count
from docsgpt.parser.remote.base import BaseRemote, fetch_failure
from docsgpt.parser.remote.remote_documents import remote_identity
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.document_identity import ORIGIN_FIELD, REVISION_FIELD, document_facts, github_key

logger = logging.getLogger(__name__)

# A full git commit id, as ``git archive`` writes it in the tarball's pax header.
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
# The abbreviated commit id GitHub ends the tarball's top folder with (``owner-repo-1a2b3c4``).
_SHORT_SHA = re.compile(r"-([0-9a-f]{7,40})$")


def git_blob_sha(data: bytes) -> str:
    """The id git gives a file's bytes (``git hash-object``): sha1 of ``blob <size>\\0`` and the bytes."""
    return hashlib.sha1(b"blob %d\x00" % len(data) + data, usedforsecurity=False).hexdigest()


def _license_name(repository: Any) -> Optional[str]:
    """A repository's declared licence from its API record: the SPDX id, else the licence's name."""
    licence = repository.get("license") if isinstance(repository, dict) else None
    if not isinstance(licence, dict):
        return None
    spdx = licence.get("spdx_id")
    if isinstance(spdx, str) and spdx and spdx != "NOASSERTION":
        return spdx
    name = licence.get("name")
    return name if isinstance(name, str) and name else None

# Directory names that hold vendored or generated output. Anything under one
# of these is build product, not source: it bloats the index, costs an API
# call each, and answers no question a user would ask of the repo.
SKIP_DIRECTORIES = {
    ".git", ".github/workflows/generated", ".idea", ".vscode",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".tox", ".venv", "venv",
    "node_modules", "bower_components", "vendor", "third_party", "external",
    "dist", "build", "out", "target", "bin", "obj",
    "site-packages", "coverage", "htmlcov", ".next", ".nuxt", ".svelte-kit",
}

# Exact filenames that are machine-generated and semantically empty.
SKIP_FILENAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
    "composer.lock", "gemfile.lock", "cargo.lock", "poetry.lock",
    "pipfile.lock", "go.sum", "mix.lock", "podfile.lock",
}

# Suffixes that mark minified or map output even under a source directory.
SKIP_SUFFIXES = (
    ".min.js", ".min.css", ".map", ".lock",
    ".pyc", ".pyo", ".class", ".jar", ".war", ".o", ".so", ".dylib", ".dll",
    ".exe", ".wasm", ".bin", ".pdb",
)


class GitHubTokenRejected(PermissionError):
    """GitHub answered 401 to a user's own token (revoked or expired)."""


class PrivateRepositoryError(PermissionError):
    """A repository the instance-wide token may not read for a user."""


# A rate limit that clears within this many seconds (GitHub's secondary
# limits) is waited out; a longer one (the hourly primary limit) fails the
# request with its reset time.
RATE_LIMIT_MAX_WAIT_SECONDS = 60


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


class GitHubRateLimited(RuntimeError):
    """GitHub rate-limited the account the requests run as.

    The primary limit (5,000 requests an hour) belongs to the GitHub account,
    not to the token or to DocsGPT, so it also blocks the user's own use of
    the API until ``reset_at``.
    """

    def __init__(self, reset_at: datetime.datetime):
        self.reset_at = reset_at
        super().__init__(
            f"GitHub API rate limit exceeded for this account; it resets at {reset_at:%H:%M} UTC. "
            "Try again after that."
        )

    @property
    def retry_after_seconds(self) -> int:
        """Whole seconds until the limit resets, at least 1."""
        return max(1, math.ceil((self.reset_at - _utcnow()).total_seconds()))


def rate_limit_reset(response: Any, now: Optional[datetime.datetime] = None) -> Optional[datetime.datetime]:
    """When the rate limit that refused ``response`` clears, or None when it is no rate limit.

    GitHub refuses a rate-limited request with 403 or 429. A secondary limit
    sends ``Retry-After``; the primary limit sends ``X-RateLimit-Remaining: 0``
    and the reset as epoch seconds in ``X-RateLimit-Reset``. Without either
    header, a "rate limit" message waits a minute, as GitHub advises.

    Args:
        response: The refused ``requests`` response.
        now: The current time (for tests).

    Returns:
        The UTC time the limit clears, or None.
    """
    if response.status_code not in (403, 429):
        return None
    now = now or _utcnow()
    headers = getattr(response, "headers", None) or {}
    retry_after = str(headers.get("Retry-After") or "")
    if retry_after.isdigit():
        return now + datetime.timedelta(seconds=int(retry_after))
    if str(headers.get("X-RateLimit-Remaining")) == "0":
        reset = str(headers.get("X-RateLimit-Reset") or "")
        if reset.isdigit():
            return max(now, datetime.datetime.fromtimestamp(int(reset), tz=datetime.timezone.utc))
        return now + datetime.timedelta(seconds=60)
    if response.status_code == 429:
        return now + datetime.timedelta(seconds=60)
    try:
        message = str(response.json().get("message") or "")
    except Exception:  # noqa: BLE001 - not a JSON object: no rate-limit message either
        message = ""
    if "rate limit" in message.lower():
        return now + datetime.timedelta(seconds=60)
    return None


def _wait_out_short_limit(reset_at: datetime.datetime) -> bool:
    """Sleep until ``reset_at`` and return True when that is at most ``RATE_LIMIT_MAX_WAIT_SECONDS`` away."""
    wait = math.ceil((reset_at - _utcnow()).total_seconds())
    if wait > RATE_LIMIT_MAX_WAIT_SECONDS:
        return False
    wait = max(1, wait)
    logger.warning("GitHub rate limit hit, waiting %s seconds before retry...", wait)
    time.sleep(wait)
    return True


class _ArchiveTooLarge(Exception):
    """The repository tarball passed ``GITHUB_INGEST_MAX_ARCHIVE_BYTES``."""


class _CappedReader:
    """A read-only stream that stops after ``limit`` bytes."""

    def __init__(self, raw: Any, limit: int):
        self._raw = raw
        self._limit = limit
        self._read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        self._read += len(chunk)
        if self._read > self._limit:
            raise _ArchiveTooLarge(f"archive is over {self._limit} bytes")
        return chunk


class GitHubLoader(BaseRemote):
    """Load a GitHub repository's text files as ``Document`` objects.

    Reads the whole repository from its tarball, one API request whatever
    its size, and keeps the text files that pass the skip-list and the size
    cap. When the tarball can't be used (too large, unavailable) it falls
    back to the git *tree* API plus one ``/contents/`` request per file,
    filtered before fetching and fetched in parallel.

    Every request counts against the GitHub account's hourly rate limit, so
    a rate limit stops the load (:class:`GitHubRateLimited`) rather than
    skipping files.
    """

    def __init__(self, access_token: Optional[str] = None):
        """Create a loader.

        Args:
            access_token: A user's own GitHub token (from their GitHub
                connection). Without one the instance-wide
                ``GITHUB_ACCESS_TOKEN`` is used, and only for public
                repositories.
        """
        self._user_token = access_token
        self._use_token(access_token or settings.GITHUB_ACCESS_TOKEN)
        # ``{path: reason}`` of the files the last load could not fetch (not
        # those GitHub says are gone): a sync keeps their indexed chunks.
        self.fetch_failed: Dict[str, str] = {}
        # What the last load's responses said, kept for its documents (M04):
        # the repository's declared licence (the default-branch lookup), the
        # commit the tarball holds, and each file's git blob id (the tarball's
        # bytes, else the tree or contents listing).
        self.license: Optional[str] = None
        # Whether the last branch lookup could not read the repository's
        # record: its licence is then unknown, not removed.
        self._lookup_failed = False
        self.commit: Optional[str] = None
        self.blob_shas: Dict[str, str] = {}
        # ``(repo, branch, commit)`` :meth:`sync_fingerprint` saw: the next
        # load of that branch reads that commit, so the fingerprint a sync
        # stores is the commit its chunks came from, however the branch moves.
        self._pinned: Optional[Tuple[str, str, str]] = None
        # The commit the current load reads at, when pinned; ``None`` reads the branch.
        self._ref: Optional[str] = None
        # Whether the last load listed the whole repository: GitHub reports no
        # file as gone, so only a listing read whole shows a file was removed,
        # and a sync then removes every file even when the load is empty.
        self.listing_complete = False
        # The files the last load found in the repository but took no text from
        # (empty, not UTF-8, over the size cap; ``BaseRemote.undecided``).
        self.undecided: Set[str] = set()

    def _use_token(self, token: Optional[str]) -> None:
        """Send ``token`` (or nothing) on every following request."""
        self.access_token = token
        self.headers = {"Accept": "application/vnd.github.v3+json"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    @staticmethod
    def _parse_inputs(inputs: Union[str, Dict[str, Any]]) -> Tuple[str, Optional[str]]:
        """``(repo_url, token)`` from a URL string or a connection's loader input.

        A source synced from a GitHub connection gets a dict: the repository
        (``repo_url`` or ``url``) plus the connection's ``access_token``.
        """
        if isinstance(inputs, dict):
            repo = inputs.get("repo_url") or inputs.get("url") or ""
            token = inputs.get("access_token") or inputs.get("token")
            return str(repo), (str(token) if token else None)
        return str(inputs or ""), None

    def ensure_instance_token_allowed(self, repo_name: str) -> None:
        """Refuse a repository the instance-wide token must not read.

        ``GITHUB_ACCESS_TOKEN`` belongs to the server, not to the user asking,
        and may see private repositories. Without a user's own token it is
        used only for public ones (for their higher rate limit); anything
        else needs the user's GitHub connection.

        Raises:
            PrivateRepositoryError: The repository is private, internal, or
                not visible to the token.
        """
        if self._user_token or not self.access_token:
            # A user's own token, or anonymous requests (which only ever see
            # public repositories).
            return
        url = f"https://api.github.com/repos/{repo_name}"
        response = self._get_waiting_out_short_limit(url, timeout=30)
        if response.status_code == 401:
            # A stale instance token: public repositories still read anonymously.
            logger.warning("GitHub rejected GITHUB_ACCESS_TOKEN (401); reading %s anonymously", repo_name)
            self._use_token(None)
            return
        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                data = {}
            if isinstance(data, dict) and data.get("private") is False and (
                data.get("visibility") or "public"
            ) == "public":
                return
        raise PrivateRepositoryError(
            f"{repo_name} is private or could not be found. Connect your GitHub account "
            "under Connectors to sync private repositories."
        )

    def is_text_file(self, file_path: str) -> bool:
        """Determine if a file is a text file based on extension."""
        # Common text file extensions
        text_extensions = {
            '.txt', '.md', '.markdown', '.rst', '.adoc', '.org',
            '.json', '.jsonc', '.xml', '.yaml', '.yml', '.toml',
            '.py', '.pyi', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx',
            '.vue', '.svelte', '.astro',
            '.java', '.c', '.cc', '.cpp', '.h', '.hpp', '.hxx',
            '.cs', '.go', '.rs', '.rb', '.php', '.swift', '.kt', '.kts',
            '.scala', '.sc', '.clj', '.cljs', '.edn', '.ex', '.exs', '.erl',
            '.hs', '.ml', '.mli', '.fs', '.fsx', '.dart', '.lua', '.jl',
            '.zig', '.nim', '.v', '.pl', '.pm', '.groovy', '.gradle',
            '.html', '.htm', '.css', '.scss', '.sass', '.less',
            '.sh', '.bash', '.zsh', '.fish', '.ps1', '.bat',
            '.sql', '.graphql', '.gql', '.proto', '.thrift',
            '.tf', '.tfvars', '.hcl', '.dockerfile', '.cmake', '.mk',
            '.ini', '.cfg', '.conf', '.config', '.properties',
            '.gitignore', '.dockerignore', '.editorconfig', '.gitattributes',
            '.csv', '.tsv',
        }

        # Get file extension
        file_lower = file_path.lower()
        for ext in text_extensions:
            if file_lower.endswith(ext):
                return True

        # Extension-less files that are conventionally text.
        basename = file_lower.rsplit("/", 1)[-1]
        if basename in {
            "dockerfile", "makefile", "rakefile", "gemfile", "procfile",
            "license", "licence", "notice", "authors", "codeowners", "readme",
        }:
            return True

        # Also check MIME type
        mime_type, _ = mimetypes.guess_type(file_path)
        if mime_type and (mime_type.startswith("text") or mime_type in ["application/json", "application/xml"]):
            return True

        return False

    def should_skip_path(self, file_path: str) -> bool:
        """Return ``True`` for vendored, generated or binary-by-name paths.

        Applied to the tree listing before any content is fetched, so a
        skipped file costs nothing. Complements :meth:`is_text_file`, which
        only knows about extensions.

        Args:
            file_path: Repo-relative path, e.g. ``"web/dist/app.min.js"``.

        Returns:
            ``True`` when the path should not be ingested.
        """
        lowered = file_path.lower()
        parts = lowered.split("/")
        if any(part in SKIP_DIRECTORIES for part in parts[:-1]):
            return True
        if parts[-1] in SKIP_FILENAMES:
            return True
        if lowered.endswith(SKIP_SUFFIXES):
            return True
        # Dot-directories (.git, .cache, ...) never carry documentation.
        if any(part.startswith(".") and part not in {".github"} for part in parts[:-1]):
            return True
        return False

    def _max_file_bytes(self) -> int:
        """Resolve the per-blob size cap; ``0`` disables it."""
        raw = settings.GITHUB_INGEST_MAX_FILE_BYTES
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            return 1048576
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 1048576

    def _max_workers(self) -> int:
        """Resolve the parallel-fetch width, clamped to a sane range."""
        raw = settings.GITHUB_INGEST_MAX_WORKERS
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            return 8
        try:
            return max(1, min(32, int(raw)))
        except (TypeError, ValueError):
            return 8

    def _max_archive_bytes(self) -> int:
        """Resolve the tarball size cap; ``0`` turns the tarball off."""
        raw = settings.GITHUB_INGEST_MAX_ARCHIVE_BYTES
        if isinstance(raw, bool) or not isinstance(raw, (int, str)):
            return 536_870_912
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 536_870_912

    @staticmethod
    def normalize_repo(repo_url: str, *, for_import: bool = False) -> str:
        """Reduce a user-pasted repo URL to ``owner/name``.

        Drop the scheme, host, clone suffix, query and fragment. Older
        sources can include a path past the repository, so keep reading
        those at the default branch. New sources check the path separately.

        Args:
            repo_url: Anything from ``owner/name`` to
                ``https://github.com/owner/name.git/``.
            for_import: Require an unambiguous name when adding a new source.

        Returns:
            The ``owner/name`` segment.
        """
        parts = GitHubLoader._path_parts(repo_url)
        if len(parts) < 2:
            return ""
        # Decode each component once, after splitting. An encoded slash
        # cannot introduce another component or change the owner.
        owner, name = unquote(parts[0]), unquote(parts[1])
        if name.lower().endswith(".git.git"):
            # A connection normalizes before queuing and the loader normalizes
            # again. Refuse ambiguous new names. For saved roots, the old
            # loader stripped a suffix from both the URL and the name.
            if for_import:
                return ""
            if len(parts) == 2:
                name = name[: -len(".git")]
        if name.lower().endswith(".git"):
            name = name[: -len(".git")]
        if any(part in {".", ".."} or not re.fullmatch(r"[a-zA-Z0-9_.-]+", part) for part in (owner, name)):
            return ""
        return f"{owner}/{name}"

    @staticmethod
    def names_branch_or_path(repo_url: str) -> bool:
        """Check for any path a whole-repository import would silently discard.

        Args:
            repo_url: The address as pasted.

        Returns:
            True for any non-empty segment after a GitHub ``owner/name``.
        """
        return len(GitHubLoader._path_parts(repo_url)) > 2 and bool(GitHubLoader.normalize_repo(repo_url))

    @staticmethod
    def _path_parts(repo_url: str) -> List[str]:
        """Split a pasted GitHub address into its path segments after the host.

        Args:
            repo_url: Anything from ``owner/name`` to
                ``https://github.com/owner/name/tree/main/docs``.

        Returns:
            The non-empty path segments, or an empty list for another host.
        """
        # A query or fragment can itself contain slashes or even a full URL.
        repo = (repo_url or "").strip().partition("?")[0].partition("#")[0]
        if not repo:
            return []

        if repo.startswith("git@"):
            # git@github.com:owner/name.git
            host, _, path = repo[len("git@"):].partition(":")
            if host.lower() != "github.com":
                return []
            repo = path
        elif re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", repo):
            scheme, _, remainder = repo.partition("://")
            host, _, path = remainder.partition("/")
            if scheme.lower() == "ssh":
                host = host.removeprefix("git@")
            # Anything not hosted on github.com is not a repo. Previously such
            # a URL was pasted straight into the contents path and 404-looped.
            if host.lower() not in {"github.com", "www.github.com"}:
                return []
            repo = path
        elif repo.lower().startswith(("github.com/", "www.github.com/")):
            repo = repo.split("/", 1)[1]

        return [p for p in repo.split("/") if p]

    def get_default_branch(self, repo_name: str) -> str:
        """Return the repo's default branch, falling back to ``main``.

        The blob URL used for citations was hard-coded to ``main``, which
        produced dead source links for every ``master``-default repo.
        """
        self._lookup_failed = False
        try:
            response = self._make_request(f"https://api.github.com/repos/{repo_name}")
            repository = response.json()
            # The same response declares the licence: kept, no request of its own.
            self.license = _license_name(repository)
            branch = repository.get("default_branch")
            if branch:
                return str(branch)
        except (GitHubRateLimited, GitHubTokenRejected):
            raise
        except Exception as e:
            self._lookup_failed = True
            logger.warning(
                "Could not resolve default branch for %s (%s); assuming 'main'",
                repo_name, e,
            )
        return "main"

    def fetch_repo_tree(
        self, repo_name: str, branch: str
    ) -> Tuple[List[Tuple[str, int]], bool]:
        """List every blob in the repo with one recursive tree request.

        Replaces the per-directory ``/contents/`` walk, which cost one API
        call per directory (720 for a mid-size repo) before a single file
        was read.

        Args:
            repo_name: ``owner/name``.
            branch: Branch or ref to enumerate.

        Returns:
            ``(entries, truncated)`` where ``entries`` is a list of
            ``(path, size_bytes)`` and ``truncated`` flags a repo too large
            for the tree endpoint (caller should fall back to the walk).
        """
        url = (
            f"https://api.github.com/repos/{repo_name}/git/trees/"
            f"{branch}?recursive=1"
        )
        response = self._make_request(url)
        payload = response.json()
        if isinstance(payload, dict) and "tree" not in payload and "message" in payload:
            raise Exception(f"GitHub API error: {payload.get('message')}")
        if not isinstance(payload, dict) or not isinstance(payload.get("tree"), list):
            # Not an empty repository: that would read as every file removed.
            raise Exception("GitHub API error: the tree answer has no tree")
        self.blob_shas.update({
            item["path"]: item["sha"]
            for item in payload.get("tree", [])
            if item.get("type") == "blob" and isinstance(item.get("path"), str) and isinstance(item.get("sha"), str)
        })
        entries = [
            (item.get("path", ""), int(item.get("size") or 0))
            for item in payload.get("tree", [])
            if item.get("type") == "blob"
        ]
        return entries, bool(payload.get("truncated"))

    def select_files(self, entries: List[Tuple[str, int]]) -> List[str]:
        """Filter tree entries down to the paths worth fetching.

        Args:
            entries: ``(path, size_bytes)`` pairs from :meth:`fetch_repo_tree`.

        Returns:
            Repo-relative paths that pass the skip-list, the text-extension
            check and the size cap, in tree order.
        """
        max_bytes = self._max_file_bytes()
        selected: List[str] = []
        skipped_big = 0
        for path, size in entries:
            if not path or self.should_skip_path(path) or not self.is_text_file(path):
                continue
            if max_bytes and size > max_bytes:
                skipped_big += 1
                self.undecided.add(path)
                continue
            selected.append(path)
        if skipped_big:
            logger.info(
                "Skipped %d file(s) over the %d-byte cap", skipped_big, max_bytes
            )
        return selected

    def fetch_file_content(self, repo_url: str, file_path: str) -> Optional[str]:
        """Fetch file content. Returns None if file should be skipped (binary files or empty files)."""
        url = f"https://api.github.com/repos/{repo_url}/contents/{file_path}{self._ref_query()}"
        response = self._make_request(url)

        content = response.json()
        if isinstance(content.get("sha"), str):
            self.blob_shas[file_path] = content["sha"]

        if content.get("encoding") == "base64":
            if self.is_text_file(file_path):  # Handle only text files
                try:
                    decoded_content = base64.b64decode(content["content"]).decode("utf-8").strip()
                    # Skip empty files
                    if not decoded_content:
                        return None
                    return decoded_content
                except Exception:
                    # If decoding fails, it's probably a binary file
                    return None
            else:
                # Skip binary files by returning None
                return None
        else:
            file_content = content['content'].strip()
            # Skip empty files
            if not file_content:
                return None
            return file_content

    def _make_request(self, url: str, max_retries: int = 3) -> requests.Response:
        """GET ``url``, waiting out a short rate limit.

        Raises:
            GitHubRateLimited: A rate limit that lasts longer than
                ``RATE_LIMIT_MAX_WAIT_SECONDS``, or one still in place after
                the retries.
            GitHubTokenRejected: GitHub refused the connection's token.
        """
        for attempt in range(max_retries):
            response = requests.get(url, headers=self.headers, timeout=100)

            if response.status_code == 200:
                return response
            reset_at = rate_limit_reset(response)
            if reset_at is not None:
                if attempt < max_retries - 1 and _wait_out_short_limit(reset_at):
                    continue
                raise GitHubRateLimited(reset_at)
            if response.status_code == 403:
                raise Exception(self._forbidden_message(response))
            if response.status_code == 401 and self._user_token:
                # The user's own token: a retry without it could only read
                # public repositories, which is not what they asked for.
                raise GitHubTokenRejected("GitHub rejected the connection's token. Reconnect GitHub to continue.")
            if response.status_code == 401 and self.access_token:
                # An expired or revoked PAT makes even public repos 401, which
                # is strictly worse than not sending one. Retry unauthenticated
                # so a stale credential degrades instead of failing the ingest.
                logger.warning(
                    "GitHub rejected the configured token (401); "
                    "retrying %s unauthenticated", url,
                )
                anon = {"Accept": "application/vnd.github.v3+json"}
                anon_response = requests.get(url, headers=anon, timeout=100)
                if anon_response.status_code == 200:
                    return anon_response
                anon_response.raise_for_status()
                return anon_response
            response.raise_for_status()

        return response

    def _get_waiting_out_short_limit(self, url: str, timeout: int, stream: bool = False) -> requests.Response:
        """GET ``url`` once, or twice when a rate limit clears within ``RATE_LIMIT_MAX_WAIT_SECONDS``.

        Raises:
            GitHubRateLimited: The limit lasts longer, or is still in place
                after the wait.
        """
        response = requests.get(url, headers=self.headers, timeout=timeout, stream=stream)
        reset_at = rate_limit_reset(response)
        if reset_at is not None and _wait_out_short_limit(reset_at):
            response.close()
            response = requests.get(url, headers=self.headers, timeout=timeout, stream=stream)
            reset_at = rate_limit_reset(response)
        if reset_at is not None:
            response.close()
            raise GitHubRateLimited(reset_at)
        return response

    def _forbidden_message(self, response: requests.Response) -> str:
        """The error for a 403 that is not a rate limit."""
        try:
            message = str(response.json().get("message") or "")
        except Exception:  # noqa: BLE001 - not JSON: report the status instead
            message = ""
        text = f"GitHub API error: {message or 'access forbidden (403)'}."
        if not self._user_token:
            # Only the server's token is configured here; a connection's
            # token is the user's to fix, not an environment variable.
            text += " This may require authentication - set GITHUB_ACCESS_TOKEN environment variable."
        return text

    def fetch_repo_files(self, repo_url: str, path: str = "") -> List[str]:
        """Walk ``/contents/`` recursively and return the file paths.

        Args:
            repo_url: ``owner/name``.
            path: Directory to start from; the repo root by default.

        Returns:
            Repo-relative file paths, skipped directories excluded.
        """
        return [file_path for file_path, _ in self.fetch_repo_entries(repo_url, path)]

    def fetch_repo_entries(self, repo_url: str, path: str = "") -> List[Tuple[str, int]]:
        """Walk ``/contents/`` recursively (fallback for truncated trees).

        Directories that :meth:`should_skip_path` rejects are never
        requested, since every file under them would be dropped anyway and
        each directory costs one API call.

        Args:
            repo_url: ``owner/name``.
            path: Directory to start from; the repo root by default.

        Returns:
            ``(path, size_bytes)`` pairs, in the same shape as
            :meth:`fetch_repo_tree`, so :meth:`select_files` can apply the
            size cap.
        """
        url = f"https://api.github.com/repos/{repo_url}/contents/{path}{self._ref_query()}"
        response = self._make_request(url)

        contents = response.json()

        # Handle error responses from GitHub API
        if isinstance(contents, dict) and "message" in contents:
            raise Exception(f"GitHub API error: {contents.get('message')}")

        # Ensure contents is a list
        if not isinstance(contents, list):
            raise TypeError(f"Expected list from GitHub API, got {type(contents).__name__}: {contents}")

        entries: List[Tuple[str, int]] = []
        for item in contents:
            if item["type"] == "file":
                entries.append((item["path"], int(item.get("size") or 0)))
            elif item["type"] == "dir":
                # A trailing segment makes should_skip_path judge the
                # directory itself rather than its parents.
                if self.should_skip_path(f"{item['path']}/_"):
                    continue
                entries.extend(self.fetch_repo_entries(repo_url, item["path"]))
        return entries

    def _list_candidate_files(self, repo_name: str, branch: str) -> List[str]:
        """Enumerate ingestable paths, preferring the single tree request."""
        try:
            entries, truncated = self.fetch_repo_tree(repo_name, self._ref or branch)
            if not truncated:
                return self.select_files(entries)
            logger.warning(
                "Tree for %s is truncated; falling back to the directory walk",
                repo_name,
            )
        except (GitHubRateLimited, GitHubTokenRejected):
            raise
        except Exception as e:
            logger.warning(
                "Tree listing failed for %s (%s); falling back to the "
                "directory walk", repo_name, e,
            )
        return self.select_files(self.fetch_repo_entries(repo_name))

    def _repository(self, inputs: Union[str, Dict[str, Any]]) -> str:
        """``owner/name`` of the repository ``inputs`` names, the token it brings put to use.

        Raises:
            ValueError: ``inputs`` names no github.com repository.
            PrivateRepositoryError: Only the instance-wide token is available
                and the repository is not public.
        """
        repo_url, token = self._parse_inputs(inputs)
        if token:
            self._user_token = token
            self._use_token(token)
        repo_name = self.normalize_repo(repo_url)
        if not repo_name or "/" not in repo_name:
            raise ValueError(
                f"Not a valid GitHub repository: {repo_url!r}. "
                "Expected a github.com URL like https://github.com/owner/name."
            )
        self.ensure_instance_token_allowed(repo_name)
        return repo_name

    def sync_fingerprint(self, inputs: Union[str, Dict[str, Any]]) -> Optional[str]:
        """The commit the repository's default branch points at, in two small requests (D22).

        A sync whose stored fingerprint is this one downloads nothing: the
        files are the ones it indexed. The next :meth:`load_data` of the same
        branch reads this commit, not the branch's head then, so the
        fingerprint describes what was read. ``None`` when the commit can't be
        read, or when the repository lookup failed.

        Raises:
            GitHubRateLimited: GitHub rate-limited the account.
            GitHubTokenRejected: GitHub refused the connection's token.
        """
        repo_name = self._repository(inputs)
        branch = self.get_default_branch(repo_name)
        if self._lookup_failed:
            # The branch is a guess and the licence unknown: a fingerprint stored
            # now would make the next sync, the lookup back, skip a licence changed meanwhile.
            self._pinned = None
            return None
        try:
            response = self._make_request(f"https://api.github.com/repos/{repo_name}/branches/{branch}")
            commit = (response.json().get("commit") or {}).get("sha")
        except (GitHubRateLimited, GitHubTokenRejected):
            raise
        except Exception as e:
            logger.warning("Could not read the head commit of %s@%s (%s)", repo_name, branch, e)
            self._pinned = None
            return None
        if not isinstance(commit, str) or not _COMMIT_SHA.fullmatch(commit):
            self._pinned = None
            return None
        self._pinned = (repo_name, branch, commit)
        return f"{repo_name}@{branch}:{commit}"

    def _ref_query(self) -> str:
        """The ``?ref=`` a contents request needs to read the pinned commit; empty to read the default branch."""
        return f"?ref={self._ref}" if self._ref else ""

    def _without_held(self, repo_name: str, documents: List[Document]) -> List[Document]:
        """``documents`` less the files whose blob id is the one the index holds, named in ``not_modified``.

        For a load whose repository lookup failed: the licence is unknown, not
        removed, so a file whose bytes did not change keeps what the index has
        instead of having its metadata rewritten without it.

        Args:
            repo_name: ``owner/name``.
            documents: The files read from the archive.
        """
        owner, _, repo = repo_name.partition("/")
        kept = []
        for document in documents:
            file_path = document.extra_info.get("file_path", "")
            key = github_key(owner, repo, file_path)
            held = self.previous_validators(key).get("version")
            if held and self.blob_shas.get(file_path) == held:
                self.not_modified.add(key)
            else:
                kept.append(document)
        return kept

    def load_data(self, inputs: Union[str, Dict[str, Any]]) -> List[Document]:
        """Load every ingestable text file of a repository as a Document.

        On the per-file path, a file whose blob id in the tree listing is the
        one the index holds (``previous``, D22) is not fetched: it is named in
        ``not_modified`` and left out. When the repository lookup failed, so
        is such a file read from the archive: it keeps the licence the index has.

        Args:
            inputs: The repository URL, or ``{"repo_url", "access_token"}``
                for a source synced from a GitHub connection.

        Raises:
            ValueError: ``inputs`` names no github.com repository.
            PrivateRepositoryError: Only the instance-wide token is available
                and the repository is not public.
            GitHubTokenRejected: GitHub refused the connection's token.
        """
        self.fetch_failed = {}
        self.listing_complete = False
        self.undecided = set()
        self.not_modified = set()
        self.license = None
        self.commit = None
        self.blob_shas = {}
        repo_name = self._repository(inputs)
        branch = self.get_default_branch(repo_name)
        pinned, self._pinned = self._pinned, None
        self._ref = None
        if pinned is not None and pinned[0] == repo_name:
            # The branch and commit the fingerprint names, together: a default
            # branch changed since then would otherwise be read at its own head.
            branch, self._ref = pinned[1], pinned[2]
        documents = self._read_archive(repo_name, branch)
        if documents is not None:
            logger.info("Read %d file(s) from the %s@%s archive", len(documents), repo_name, branch)
            if self._lookup_failed:
                documents = self._without_held(repo_name, documents)
            self.listing_complete = True
            return documents

        # What an archive read part way left here is told again by the files themselves.
        self.undecided = set()
        files = self._list_candidate_files(repo_name, branch)
        check_file_count(len(files))
        # Read at the pinned commit: the links can point at it.
        self.commit = self._ref
        owner, _, repo = repo_name.partition("/")
        # The repository's own facts (branch, licence) are every file's: a file
        # indexed under others is read again, its text kept, its metadata rewritten.
        facts_now = origin_tag(self._facts(branch, "").get(ORIGIN_FIELD))
        unchanged = set()
        for file_path in files:
            key = github_key(owner, repo, file_path)
            validators = self.previous_validators(key)
            held = validators.get("version")
            # The listing's blob id is the one indexed: the same bytes, nothing to fetch. A record
            # from before origin tags were kept says nothing about the facts, and is not read again for them;
            # nor is one when the repository lookup failed: the licence is unknown, not removed.
            held_facts = validators.get("origin_tag")
            if held and self.blob_shas.get(file_path) == held and (
                held_facts is None or self._lookup_failed or held_facts == facts_now
            ):
                unchanged.add(file_path)
                self.not_modified.add(key)
        files = [file_path for file_path in files if file_path not in unchanged]
        logger.info(
            "Fetching %d file(s) from %s@%s (%d unchanged)", len(files), repo_name, branch, len(unchanged),
        )

        # Fetch in parallel: this phase is pure network latency, and it was
        # previously one blocking round-trip per file.
        contents: Dict[str, Optional[str]] = {}
        # A rate limit or a refused token fails every request after it, so
        # the first one stops the load instead of skipping the rest one by one.
        stopped: List[Exception] = []
        # Files listed that GitHub then said are gone.
        gone: Set[str] = set()

        def _fetch(file_path: str) -> Tuple[str, Optional[str]]:
            if stopped:
                return file_path, None
            try:
                return file_path, self.fetch_file_content(repo_name, file_path)
            except (GitHubRateLimited, GitHubTokenRejected) as e:
                stopped.append(e)
                return file_path, None
            except Exception as e:
                # One unreadable file must not sink the whole repo ingest.
                logger.warning("Skipping %s: %s", file_path, e)
                reason = fetch_failure(e)
                if reason:
                    self.fetch_failed[file_path] = reason
                else:
                    gone.add(file_path)
                return file_path, None

        max_workers = min(self._max_workers(), len(files)) or 1
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for file_path, content in pool.map(_fetch, files):
                contents[file_path] = content
        if stopped:
            raise stopped[0]

        documents = []
        for file_path in files:
            content = contents.get(file_path)
            # Skip binary files (content is None)
            if not content:
                if file_path not in gone and file_path not in self.fetch_failed:
                    self.undecided.add(file_path)
                continue
            documents.append(self._document(repo_name, branch, file_path, content, self._facts(branch, file_path)))
        # Set last: a listing or fetch that raised above leaves it False.
        self.listing_complete = True
        return documents

    def _facts(self, branch: str, file_path: str) -> Dict[str, Any]:
        """What the load's responses said about one file (M04): its blob id, branch, licence and the commit.

        The commit is the file's ``revision`` (``document_identity.REVISION_FIELD``):
        its link is pinned to it, and a new commit that leaves the file's blob
        alone changes nothing the sync compares, so the file keeps its older
        permalink (same content). Only what the load already read; nothing is
        requested per file (the last commit that touched a file would cost one
        request each, so it is not kept).
        """
        return document_facts(
            version=self.blob_shas.get(file_path),
            origin={"branch": branch, "license": self.license},
            revision=self.commit,
        )

    @staticmethod
    def _document(
        repo_name: str, branch: str, file_path: str, text: str, facts: Optional[Dict[str, Any]] = None,
    ) -> Document:
        """One file's document: in the tree at its repository path, keyed ``owner/repo:path``.

        No title: a file has none upstream, so it is titled by its file name
        when its identity is stamped (``stamp_remote_documents``). Its link
        points at the commit the load read (the facts' ``revision``), so it
        shows the indexed text however the branch moves on; at the branch when
        the commit is unknown (the per-file path).

        Args:
            repo_name: ``owner/name``.
            branch: The branch read.
            file_path: The file's repository path.
            text: Its text.
            facts: The file's ``document_facts`` (:meth:`_facts`).
        """
        facts = dict(facts or {})
        ref = facts.get(REVISION_FIELD) or branch
        url = f"https://github.com/{repo_name}/blob/{ref}/{file_path}"
        owner, _, repo = repo_name.partition("/")
        return Document(
            text=text,
            doc_id=file_path,
            extra_info={
                "file_path": file_path,
                "source": url,
                **remote_identity(github_key, owner, repo, file_path, url=url),
                **facts,
            },
        )

    def _read_archive(self, repo_name: str, branch: str) -> Optional[List[Document]]:
        """Read the repository's text files from its tarball, in one API request.

        The per-file path costs one request per file, and a few thousand
        files use up the account's hourly rate limit. The tarball is
        streamed and read in memory: nothing is written to disk, and only
        regular files are read (no links).

        Args:
            repo_name: ``owner/name``.
            branch: The branch read (its pinned commit's tarball when the load is pinned).

        Returns:
            The documents in path order, or None when the tarball can't be
            used (turned off, unavailable, over ``GITHUB_INGEST_MAX_ARCHIVE_BYTES``
            or unreadable), so the caller falls back to per-file requests.

        Raises:
            GitHubRateLimited: GitHub rate-limited the account.
            GitHubTokenRejected: GitHub refused the connection's token.
        """
        max_archive = self._max_archive_bytes()
        if not max_archive:
            return None
        url = f"https://api.github.com/repos/{repo_name}/tarball/{self._ref or branch}"
        try:
            response = self._get_waiting_out_short_limit(url, timeout=100, stream=True)
        except requests.RequestException as e:
            logger.warning("Could not download the %s archive (%s); fetching files one by one", repo_name, e)
            return None
        try:
            if response.status_code != 200:
                if response.status_code == 401 and self._user_token:
                    raise GitHubTokenRejected("GitHub rejected the connection's token. Reconnect GitHub to continue.")
                logger.warning(
                    "The %s archive is unavailable (%s); fetching files one by one",
                    repo_name, response.status_code,
                )
                return None
            try:
                texts = self._archive_texts(response.raw, max_archive)
            # ``raw.read`` raises urllib3's own errors (a reset connection, a
            # read timeout); ``requests`` wraps those only in ``iter_content``.
            except (_ArchiveTooLarge, tarfile.TarError, OSError, EOFError, urllib3.exceptions.HTTPError) as e:
                logger.warning("Could not read the %s archive (%s); fetching files one by one", repo_name, e)
                return None
        finally:
            response.close()
        return [
            self._document(repo_name, branch, path, texts[path], self._facts(branch, path)) for path in sorted(texts)
        ]

    def _archive_texts(self, raw: Any, max_archive: int) -> Dict[str, str]:
        """``{path: text}`` of the ingestable files in a gzipped tarball stream.

        GitHub puts every path under one ``owner-repo-sha/`` folder; it is
        dropped. Files that fail the skip-list, the text check or the size
        cap, are empty, or aren't UTF-8 are left out. The commit the tarball
        holds (its pax header's full id, else the folder's abbreviated one)
        goes to ``self.commit``, and each kept file's git blob id to
        ``self.blob_shas``.
        """
        if hasattr(raw, "decode_content"):
            raw.decode_content = True
        max_file = self._max_file_bytes()
        texts: Dict[str, str] = {}
        skipped_big = 0
        folder = None
        with tarfile.open(fileobj=_CappedReader(raw, max_archive), mode="r|gz") as tar:
            for member in tar:
                folder = folder or member.name.partition("/")[0]
                if not member.isfile():
                    continue
                _, _, path = member.name.partition("/")
                if not path or self.should_skip_path(path) or not self.is_text_file(path):
                    continue
                # Until its text is read.
                self.undecided.add(path)
                if max_file and member.size > max_file:
                    skipped_big += 1
                    continue
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                data = handle.read()
                try:
                    text = data.decode("utf-8").strip()
                except UnicodeDecodeError:
                    continue
                if text:
                    texts[path] = text
                    self.undecided.discard(path)
                    self.blob_shas[path] = git_blob_sha(data)
                    # Stops reading a repo over INGEST_MAX_FILES; not caught below, so it fails the load.
                    check_file_count(len(texts))
            comment = str(tar.pax_headers.get("comment") or "")
        short = _SHORT_SHA.search(folder or "")
        self.commit = comment if _COMMIT_SHA.fullmatch(comment) else (short.group(1) if short else None)
        if skipped_big:
            logger.info("Skipped %d file(s) over the %d-byte cap", skipped_big, max_file)
        return texts
