"""Reuse the text parsed from a source file when the same user ingests the same bytes again.

A scanned PDF costs OCR every time it is parsed. A source ingest parses the
same bytes again when a user adds the same (or an overlapping) folder twice,
when a sync falls back to a full re-ingest, when a file is moved or copied in
its provider and gets a new id, when a failed ingest is retried, and when only
the chunking settings changed. ``SimpleDirectoryReader`` (given a
``parse_cache_user``) looks each file up here first, by the SHA-256 of its
bytes and :func:`parser_key`, and stores what it parsed.

Rules:

* Only a complete parse is stored: never one the parser raised on, and never
  one whose metadata says languages or pages were left out (``ocr_language_warning``, ``ocr_pages_failed``, or
  ``ocr_pages_refused`` when OCR was refused for the run).
* Rows belong to one user and are never read for another: reusing across
  users would tell one user that someone else holds the same file.
* Metadata that depends on where the file came from (``source``, ``url``,
  ``title``, the token count) is set by the reader after the lookup, so it
  is never cached.
* Nothing here raises into an ingest: a database or storage failure is
  logged, and the reader parses as if there were no cache.

A file whose OCR stopped part way (its payer ran out of allowance, the
endpoint kept rate limiting) is not a complete parse, but the pages it did
recognise were paid for. They are kept as a record of their own, beside the
whole parses and under the same rules (one user's, by content hash and OCR
settings), and the next parse of the same bytes resumes from them instead
of sending page 1 again: :meth:`ParseCache.store_pages`,
:meth:`ParseCache.load_pages`, and :func:`keeping_pages`, which hands them
to the parser at work. Such a record is never returned as a whole parse: it
is stored under :func:`pages_key`, which no parser's key equals. It is read
and written inside the reader's parse of that one file (``_parse_one``), so
whatever serialises two parses of the same file serialises it too.

A parse is only here once it has finished, so two parses of the same bytes
that run at the same time (two sources sharing files, a sync running into a
reingest) would both miss and both pay for the OCR. :class:`ParseLock`
lets one of them parse: a lock in Redis on the user and the content hash,
held and renewed for as long as the parse runs. The reader that finds it
held reads its other files first, then waits for the stored parse
(``SimpleDirectoryReader._parse_one``), up to ``PARSE_CACHE_LOCK_WAIT``.
The lock is not per parser: the pages kept from an unfinished OCR parse are
one record for every parser of the file, and the lock is what serialises it.
Without Redis there is no lock, and both parse, as before.

The table is ``parsed_files`` (migration 0067). Rows unused for
``PARSE_CACHE_TTL_DAYS`` are deleted by the ``cleanup_parsed_files`` beat task.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from docsgpt.cache import LOCK_RELEASE_LUA, LOCK_RENEW_LUA, get_redis_instance
from docsgpt.core.settings import settings
from docsgpt.parser.file.base_parser import only_image_placeholders
from docsgpt.parser.parse_record import incomplete_ocr
from docsgpt.storage.db.session import db_session
from docsgpt.utils import strip_null_bytes

logger = logging.getLogger(__name__)

#: Bump when a parser changes what it returns for the same bytes, so every
#: stored parse misses once and is parsed again.
PARSER_VERSION = 1

#: Parser outputs larger than this (UTF-8 JSON) go to the storage backend
#: instead of the row, as attachments keep their full text beside the file.
INLINE_MAX_BYTES = 256 * 1024

#: Formats whose parse costs about as much as a cache lookup; they are not stored.
CHEAP_SUFFIXES = frozenset(
    {
        ".md", ".mdx", ".rst", ".txt", ".json", ".csv", ".html", ".xhtml", ".htm",
        ".xml", ".adoc", ".asciidoc", ".vtt",
    }
)

#: Settings that change what some parser returns for the same bytes.
_KEY_SETTINGS = (
    "DOC_PARSER_ENGINE",
    "OCR_ENABLED",
    "OCR_BACKEND",
    "OCR_ENGINE",
    "OCR_LANGS",
    "OCR_RENDER_DPI",
    "OCR_MIN_CHARS_PER_PAGE",
    "OCR_DEEPSEEK_PROMPT",
    "PARSE_PDF_AS_IMAGE",
    "PARSE_IMAGE_REMOTE",
    "STT_PROVIDER",
    "OPENAI_STT_MODEL",
    "STT_LANGUAGE",
    "STT_ENABLE_TIMESTAMPS",
    "STT_ENABLE_DIARIZATION",
    "ANYDOC_TABLEIZE",
    "PDF_TRUST_CHECK",
    "DOCLING_TABULAR_MAX_BYTES",
    "DOCLING_MARKUP_MAX_BYTES",
)

#: Parser attributes holding a parser it hands files to.
_DELEGATE_ATTRS = ("fallback_parser", "text_parser")


def cache_enabled() -> bool:
    """Whether ``PARSE_CACHE_ENABLED`` is on (and there is a database to keep the cache in)."""
    return getattr(settings, "PARSE_CACHE_ENABLED", True) is True and bool(getattr(settings, "POSTGRES_URI", None))


def worth_caching(path: Path) -> bool:
    """Whether a file's parse is worth storing: not one of the cheap text formats."""
    return Path(path).suffix.lower() not in CHEAP_SUFFIXES


def _parser_chain(parser: Any, depth: int = 0) -> List[Dict[str, Any]]:
    """The parser and the parsers it delegates to, as what in each of them shapes the output."""
    if parser is None or depth > 4:
        return []
    entry: Dict[str, Any] = {"class": f"{type(parser).__module__}.{type(parser).__qualname__}"}
    # ``parse_version``: a parser bumps its own when its output changes, so
    # only its stored parses miss (not every OCR'd file's, as ``PARSER_VERSION`` would).
    for attr in ("ocr_enabled", "ocr_engine", "min_text_chars", "min_median_chars", "parse_version"):
        value = getattr(parser, attr, None)
        if isinstance(value, (bool, int, float, str)):
            entry[attr] = value
    # Explicit languages may live on Docling or a supplied native engine.
    # A lazily built engine leaves them unset, so init never changes the key.
    languages = getattr(parser, "ocr_languages", None)
    if languages is None:
        languages = getattr(getattr(parser, "engine", None), "languages", None)
    if isinstance(languages, (list, tuple)):
        entry["ocr_languages"] = list(languages)
    if getattr(parser, "force_full_page_ocr", False) is True:
        entry["force_full_page_ocr"] = True
    # A parser's engine object is left out: it is built on first use, so it
    # would key a parser differently before and after its first parse. The
    # engine the settings resolve to is in the key instead (``_resolved_ocr``).
    chain = [entry]
    for attr in _DELEGATE_ATTRS:
        chain.extend(_parser_chain(getattr(parser, attr, None), depth + 1))
    return chain


def _resolved_ocr() -> Dict[str, Any]:
    """The OCR stack the settings resolve to (backend, engine, DeepSeek endpoint), without contacting it."""
    resolved: Dict[str, Any] = {}
    try:
        from docsgpt.parser.file.ocr_parser import (
            resolve_deepseek_endpoint,
            resolve_native_ocr_engine,
            resolve_ocr_backend,
        )

        resolved["backend"] = resolve_ocr_backend()
        resolved["engine"] = resolve_native_ocr_engine()
        if resolved["engine"] == "deepseek":
            endpoint = resolve_deepseek_endpoint()
            resolved["deepseek"] = [endpoint.provider, endpoint.model, endpoint.prompt]
    except Exception:  # noqa: BLE001 - the raw settings are in the key too
        logger.debug("Could not resolve the OCR stack for the parse cache key", exc_info=True)
    return resolved


def settings_key(ocr: Optional[str] = None) -> str:
    """Hash the parse settings every parser shares: the OCR stack, the parser engine, speech-to-text.

    A sync records it on each file it could not parse, and tries such a file
    again once it changes (an OCR engine configured, a parser installed, OCR
    turned on or off for the source) instead of waiting for the file to be
    edited.

    Args:
        ocr: The source's own OCR choice (``SourceConfig.parsing.ocr``).
            ``off`` gives a key of its own; ``auto`` and ``None`` the
            deployment's.

    Returns:
        A hex SHA-256.
    """
    payload = {
        "version": PARSER_VERSION,
        "settings": {name: getattr(settings, name, None) for name in _KEY_SETTINGS},
        "ocr": _resolved_ocr(),
    }
    if ocr == "off":
        payload["source_ocr"] = "off"
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def parser_key(parser: Any) -> str:
    """Hash everything that changes what ``parser`` returns for a file.

    The parser's class and the classes it delegates to (a fallback parser, a
    text-layer parser) with their OCR switches, the OCR backend,
    engine, model, prompt, render DPI and languages the settings resolve to,
    the other parse settings (``DOC_PARSER_ENGINE``, speech-to-text) and
    :data:`PARSER_VERSION`. A change to any of them misses the cache.

    Args:
        parser: The ``BaseParser`` that would read the file.

    Returns:
        A hex SHA-256.
    """
    payload = {
        "version": PARSER_VERSION,
        "parsers": _parser_chain(parser),
        "settings": {name: getattr(settings, name, None) for name in _KEY_SETTINGS},
        "ocr": _resolved_ocr(),
    }
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def pages_key() -> str:
    """The key the recognised pages of an unfinished OCR parse are stored under.

    A hash of the OCR stack and the other parse settings
    (:func:`settings_key`), in a namespace of its own: a change of engine,
    model, prompt or render DPI starts the file again, and no parser's
    :func:`parser_key` can equal it.

    Returns:
        A hex SHA-256.
    """
    return hashlib.sha256(f"ocr-pages:{settings_key()}".encode("utf-8")).hexdigest()


def _storage():
    from docsgpt.storage.storage_creator import StorageCreator

    return StorageCreator.get_storage()


def storage_path_for(user_id: str, content_sha256: str, key: str) -> str:
    """Where one write of a large parse of ``content_sha256`` under ``key`` is kept.

    The user's id is hashed into it, and each write gets a path of its own, so
    a write that fails can remove its file without touching one a row refers to.
    """
    user_dir = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:32]
    return f"parse_cache/{user_dir}/{content_sha256}/{key}-{uuid.uuid4().hex[:12]}.json"


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _page_counts(metadata: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    """``(page_count, billed_pages)`` from what a parser reported."""
    page_count = _as_int(metadata.get("pdf_pages", metadata.get("page_count")))
    billed = _as_int(metadata.get("billed_pages"))
    if billed is None and metadata.get("ocr_requests"):
        # A hosted OCR engine reported requests: its OCR'd pages are the billed ones.
        billed = _as_int(metadata.get("ocr_pages"))
    return page_count, billed


class ParseCache:
    """One reader's view of a user's stored parses.

    Attributes:
        user_id: The user whose parses are read and written.
        hits: Files answered from the cache.
        stored: Parses written.
    """

    def __init__(self, user_id: str) -> None:
        self.user_id = str(user_id)
        self.hits = 0
        self.stored = 0
        # Set on the first database or storage failure, so a cache that is
        # down costs one warning, not one per file.
        self._broken = False

    def key_for(self, parser: Any) -> str:
        """Resolve the current settings and overrides, including on a reused parser."""
        return parser_key(parser)

    def _fail(self, what: str, exc: BaseException) -> None:
        logger.warning("Parse cache %s failed; parsing without it: %s", what, exc, exc_info=True)
        self._broken = True

    def lookup(self, content_sha256: str, parser: Any) -> Optional[Tuple[Any, Dict[str, Any]]]:
        """The stored ``(parser output, parser metadata)`` for this content and parser, or ``None``.

        Args:
            content_sha256: SHA-256 of the file's bytes.
            parser: The parser that would read it.
        """
        if self._broken:
            return None
        try:
            from docsgpt.storage.db.repositories.parsed_files import ParsedFilesRepository

            key = self.key_for(parser)
            with db_session() as conn:
                row = ParsedFilesRepository(conn).find(self.user_id, content_sha256, key)
        except Exception as exc:  # noqa: BLE001 - the ingest parses without the cache
            self._fail("lookup", exc)
            return None
        if row is None:
            return None
        content = row.get("content")
        if row.get("storage_path"):
            content = self._read_stored(row["storage_path"])
        if not isinstance(content, (str, list)):
            # Unreadable side file or a malformed row: parse again, and the store replaces it.
            return None
        if only_image_placeholders(content):
            # A scan stored as the placeholders of its pages, before a parse
            # told those from text: read again, so it is reported as needing
            # OCR (or OCR'd) rather than indexed as placeholders for as long
            # as the entry keeps being used.
            return None
        metadata = row.get("parser_metadata")
        if isinstance(metadata, dict) and incomplete_ocr(metadata):
            return None
        self.hits += 1
        return content, dict(metadata) if isinstance(metadata, dict) else {}

    def _read_stored(self, path: str) -> Any:
        try:
            handle = _storage().get_file(path)
            try:
                raw = handle.read()
            finally:
                close = getattr(handle, "close", None)
                if callable(close):
                    close()
            return json.loads(raw)
        except Exception as exc:  # noqa: BLE001 - a miss, not a failure of the ingest
            logger.info("Stored parse %s unavailable; parsing again: %s", path, exc)
            return None

    def store(self, content_sha256: str, parser: Any, content: Any, metadata: Optional[Dict[str, Any]]) -> bool:
        """Keep a complete parse.

        Refused: a partly OCR'd one (missing languages or pages),
        and one that is image placeholders and nothing else.

        Args:
            content_sha256: SHA-256 of the file's bytes.
            parser: The parser that read it.
            content: What ``parse_file`` returned.
            metadata: What ``get_file_metadata`` returned.

        Returns:
            Whether the parse was stored.
        """
        metadata = dict(metadata or {})
        if self._broken or incomplete_ocr(metadata):
            return False
        if isinstance(content, list):
            content = [str(part) for part in content]
        elif not isinstance(content, str):
            return False
        if only_image_placeholders(content):
            # A scan nothing read (OCR off): ``lookup`` would not return it, so it is not kept.
            return False
        # Postgres refuses a NUL in text and JSONB alike.
        content = strip_null_bytes(content)
        metadata = strip_null_bytes(json.loads(json.dumps(metadata, default=str)))
        page_count, billed = _page_counts(metadata)
        try:
            from docsgpt.storage.db.repositories.parsed_files import ParsedFilesRepository

            key = self.key_for(parser)
            encoded = json.dumps(content).encode("utf-8")
            storage_path = None
            inline: Any = content
            if len(encoded) > INLINE_MAX_BYTES:
                storage_path = storage_path_for(self.user_id, content_sha256, key)
                _storage().save_file(io.BytesIO(encoded), storage_path)
                inline = None
            try:
                with db_session() as conn:
                    replaced = ParsedFilesRepository(conn).store(
                        self.user_id,
                        content_sha256,
                        key,
                        content=inline,
                        parser_metadata=metadata,
                        storage_path=storage_path,
                        page_count=page_count,
                        billed_pages=billed,
                    )
            except Exception:
                # No row refers to this write's file: it goes too.
                remove_stored_files([storage_path])
                raise
            remove_stored_files([replaced])
        except Exception as exc:  # noqa: BLE001 - the parse itself succeeded
            self._fail("store", exc)
            return False
        self.stored += 1
        return True

    def load_pages(self, content_sha256: str) -> Dict[int, str]:
        """The pages an unfinished OCR parse of this content recognised, under the OCR settings of now.

        Args:
            content_sha256: SHA-256 of the file's bytes.

        Returns:
            Page index -> recognised text; empty when there is no such
            record, or it cannot be read (the file is then parsed from page 1).
        """
        if self._broken:
            return {}
        try:
            from docsgpt.storage.db.repositories.parsed_files import ParsedFilesRepository

            with db_session() as conn:
                row = ParsedFilesRepository(conn).find(self.user_id, content_sha256, pages_key())
        except Exception as exc:  # noqa: BLE001 - the parse starts from page 1
            self._fail("page lookup", exc)
            return {}
        if row is None:
            return {}
        content = row.get("content")
        if row.get("storage_path"):
            content = self._read_stored(row["storage_path"])
        pages = content.get("pages") if isinstance(content, dict) else None
        if not isinstance(pages, dict):
            return {}
        out: Dict[int, str] = {}
        for index, page_text in pages.items():
            try:
                out[int(index)] = str(page_text)
            except (TypeError, ValueError):
                continue
        return out

    def store_pages(self, content_sha256: str, pages: Dict[int, str]) -> bool:
        """Keep the pages an unfinished OCR parse recognised, replacing what was kept for this content.

        Args:
            content_sha256: SHA-256 of the file's bytes.
            pages: Page index -> recognised text; every page recognised so far.

        Returns:
            Whether they were stored.
        """
        if self._broken or not pages:
            return False
        # A dict, which ``lookup`` never returns: this is not a whole parse.
        content = strip_null_bytes({"pages": {str(int(index)): str(page) for index, page in pages.items()}})
        try:
            from docsgpt.storage.db.repositories.parsed_files import ParsedFilesRepository

            key = pages_key()
            encoded = json.dumps(content).encode("utf-8")
            storage_path = None
            inline: Any = content
            if len(encoded) > INLINE_MAX_BYTES:
                storage_path = storage_path_for(self.user_id, content_sha256, key)
                _storage().save_file(io.BytesIO(encoded), storage_path)
                inline = None
            try:
                with db_session() as conn:
                    replaced = ParsedFilesRepository(conn).store(
                        self.user_id, content_sha256, key, content=inline,
                        parser_metadata={"partial": "ocr_pages", "ocr_pages": len(pages)},
                        storage_path=storage_path,
                    )
            except Exception:
                remove_stored_files([storage_path])
                raise
            remove_stored_files([replaced])
        except Exception as exc:  # noqa: BLE001 - only the resume is lost
            self._fail("page store", exc)
            return False
        return True

    def drop_pages(self, content_sha256: str) -> bool:
        """Forget the pages kept for this content: its parse finished, and is stored whole.

        Args:
            content_sha256: SHA-256 of the file's bytes.

        Returns:
            Whether the database no longer contains the checkpoint. File cleanup
            is best effort after the deletion commits.
        """
        if self._broken:
            return False
        try:
            from docsgpt.storage.db.repositories.parsed_files import ParsedFilesRepository

            with db_session() as conn:
                _, storage_path = ParsedFilesRepository(conn).delete(self.user_id, content_sha256, pages_key())
        except Exception as exc:  # noqa: BLE001 - a record nothing reads again expires on its own
            self._fail("page cleanup", exc)
            return False
        remove_stored_files([storage_path])
        return True


class KeptPages:
    """The recognised pages of the file a reader is parsing, kept across runs.

    Attributes:
        cache: The user's parse cache.
        content_sha256: SHA-256 of the file's bytes.
    """

    def __init__(self, cache: "ParseCache", content_sha256: str, writable: bool | Callable[[], bool] = True) -> None:
        self.cache = cache
        self.content_sha256 = content_sha256
        self.writable = writable
        self._pages: Optional[Dict[int, str]] = None

    def load(self) -> Dict[int, str]:
        """The pages an earlier, unfinished parse of these bytes recognised; read once."""
        if self._pages is None:
            self._pages = self.cache.load_pages(self.content_sha256)
        return dict(self._pages)

    def save(self, pages: Dict[int, str]) -> bool:
        """Keep the pages recognised so far, or, with none, forget the record: the parse finished.

        Args:
            pages: Page index -> recognised text.

        Returns:
            Whether the write was permitted and completed.
        """
        if _read_only_pages.get() or not (self.writable() if callable(self.writable) else self.writable):
            return False
        if pages:
            if self.cache.store_pages(self.content_sha256, pages):
                self._pages = dict(pages)
                return True
            return False
        elif self._pages is None or self._pages:
            # Nothing was ever stored when ``load`` found nothing: no query for that.
            if not self.cache.drop_pages(self.content_sha256):
                return False
            self._pages = {}
        return True

    def retire(self) -> None:
        """Discard a loaded checkpoint after a complete parse has been stored."""
        if self._pages:
            self.save({})


# Not carried into other threads: a parser reads and writes it on the reader's own.
_kept_pages: ContextVar[Optional[KeptPages]] = ContextVar("docsgpt_kept_ocr_pages", default=None)
_read_only_pages: ContextVar[bool] = ContextVar("docsgpt_read_only_ocr_pages", default=False)


@contextmanager
def reading_pages_only() -> Iterator[None]:
    """Allow checkpoint reuse without changing an ingestion's shared progress."""
    token = _read_only_pages.set(True)
    try:
        yield
    finally:
        _read_only_pages.reset(token)


def current_kept_pages() -> Optional[KeptPages]:
    """The kept pages of the file being parsed, or None outside :func:`keeping_pages`."""
    return _kept_pages.get()


@contextmanager
def keeping_pages(
    cache: "ParseCache", content_sha256: str, *, writable: bool | Callable[[], bool] = True,
) -> Iterator[KeptPages]:
    """Let the parser at work resume from, and add to, the recognised pages of this file.

    Args:
        cache: The user's parse cache.
        content_sha256: SHA-256 of the file's bytes.
        writable: Whether this reader still owns the checkpoint, or a predicate to check it.

    Yields:
        The file's :class:`KeptPages`.
    """
    kept = KeptPages(cache, content_sha256, writable)
    token = _kept_pages.set(kept)
    try:
        yield kept
    finally:
        _kept_pages.reset(token)


#: A parse lock's expiry, pushed forward every ``LOCK_RENEW_SECONDS`` while
#: its parse runs: a worker that dies frees the file within this long.
LOCK_TTL_SECONDS = 120
LOCK_RENEW_SECONDS = 30
#: How often a parse waiting for another looks for its result.
LOCK_POLL_SECONDS = 2.0


class ParseInProgress(Exception):
    """Another parse of the same file, for the same user, is running: its result is worth waiting for."""


def lock_key(user_id: str, content_sha256: str) -> str:
    """The Redis key of the lock on one user's parse of one file's bytes (the user's id hashed into it)."""
    user = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:32]
    return f"docsgpt:parse_lock:{user}:{content_sha256}"


class ParseLock:
    """The one parse at a time of a user's file, by its content.

    Not per parser: every parser of the file reads and writes the same record
    of its recognised pages (:func:`pages_key`), so they take turns.

    Attributes:
        key: The lock's Redis key.
    """

    def __init__(self, user_id: str, content_sha256: str) -> None:
        self.key = lock_key(user_id, content_sha256)
        self._token = uuid.uuid4().hex
        self._redis: Any = None
        self._stop: Optional[threading.Event] = None
        self._renewer: Optional[threading.Thread] = None

    def acquire(self) -> Optional[bool]:
        """Take the lock if it is free; never waits.

        Returns:
            True when held (and renewed from now on); False when another
            parse holds it; None when there is no lock to take (no Redis, a
            Redis that fails, or ``PARSE_CACHE_LOCK_WAIT`` at 0): the caller
            then parses as if there were none.
        """
        if float(getattr(settings, "PARSE_CACHE_LOCK_WAIT", 0) or 0) <= 0:
            return None
        redis = get_redis_instance()
        if redis is None:
            return None
        try:
            if not redis.set(self.key, self._token, nx=True, ex=LOCK_TTL_SECONDS):
                return False
        except Exception as exc:  # noqa: BLE001 - parse unlocked rather than fail the file
            logger.warning("Parse lock %s unavailable; parsing without it: %s", self.key, exc)
            return None
        self._redis = redis
        self._stop = threading.Event()
        self._renewer = threading.Thread(target=self._renew, args=(self._stop, redis), daemon=True)
        self._renewer.start()
        return True

    def _renew(self, stop: threading.Event, redis: Any) -> None:
        while not stop.wait(LOCK_RENEW_SECONDS):
            try:
                if not redis.eval(LOCK_RENEW_LUA, 1, self.key, self._token, int(LOCK_TTL_SECONDS)):
                    logger.warning("Lost the parse lock %s", self.key)
                    return
            except Exception as exc:  # noqa: BLE001 - the expiry still frees it
                logger.warning("Could not renew the parse lock %s: %s", self.key, exc)

    def owned(self) -> bool:
        """Check ownership before changing shared checkpoint state."""
        if self._redis is None:
            return False
        try:
            token = self._redis.get(self.key)
            return token in (self._token, self._token.encode("utf-8"))
        except Exception:
            return False

    def release(self) -> None:
        """Let go of the lock if this parse holds it; another parse's lock is left alone. Never raises."""
        redis, self._redis = self._redis, None
        if redis is None:
            return
        if self._stop is not None:
            self._stop.set()
        if self._renewer is not None:
            self._renewer.join(timeout=5)
        try:
            redis.eval(LOCK_RELEASE_LUA, 1, self.key, self._token)
        except Exception as exc:  # noqa: BLE001 - the expiry frees it
            logger.warning("Could not release the parse lock %s: %s", self.key, exc)


def remove_stored_files(paths: List[Optional[str]]) -> None:
    """Delete the storage files of deleted rows; best effort, never raises."""
    paths = [path for path in paths if path]
    if not paths:
        return
    try:
        storage = _storage()
    except Exception:  # noqa: BLE001
        logger.warning("Parse cache cleanup: storage unavailable", exc_info=True)
        return
    for path in paths:
        try:
            storage.delete_file(path)
        except Exception:  # noqa: BLE001
            logger.warning("Parse cache cleanup: could not delete %s", path, exc_info=True)


def cleanup_stale_parses(days: Optional[int] = None) -> Dict[str, Any]:
    """Delete parses unused for ``days`` (``PARSE_CACHE_TTL_DAYS``), with their storage files.

    Returns:
        ``{"deleted": n, "ttl_days": days}``.
    """
    ttl_days = int(days if days is not None else getattr(settings, "PARSE_CACHE_TTL_DAYS", 90))
    from docsgpt.storage.db.repositories.parsed_files import ParsedFilesRepository

    with db_session() as conn:
        paths = ParsedFilesRepository(conn).delete_stale(ttl_days)
    remove_stored_files(paths)
    return {"deleted": len(paths), "ttl_days": ttl_days}
