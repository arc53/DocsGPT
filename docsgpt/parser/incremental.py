"""Incremental source syncs: what changed since the last ingest, and the index edits that follow.

A sync that can list its files without downloading them (a connector's
``list_selection``) or that already holds every file's content (a remote
loader) compares them with the record of what the index was built from, and
changes the chunks of the files that differ instead of rebuilding the index:

* **added** files are embedded,
* **changed** files have their chunks replaced,
* **moved or renamed** files (same id, same version, new path) keep their
  chunks with the new path written into their metadata,
* **removed** files lose their chunks,
* unchanged files are left alone.

The record is a manifest kept in ``sources.remote_files``. A connector
manifest is keyed by the provider's file id (``kind: "connector"``); a remote
loader's by the file's path, with a hash of its chunks' text and one of their
stable metadata (``kind: "content"``, :func:`file_hashes`): a file whose
metadata alone changed has its chunks' metadata rewritten, not embedded again.
Both carry the settings key they were built under, so a change of chunking
settings, or of the ingest version, makes the next sync a full one; a change
of retrieval settings doesn't (:func:`settings_key`).

The chunk edits here are shared by the upload re-ingest
(``reingest_source_worker``) and the connector and remote syncs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

from docsgpt.parser.connectors.base import FileEntry, SelectionListing
from docsgpt.parser.file.tesseract import LanguageWarning, public_warning
from docsgpt.storage.db.document_identity import is_manual_chunk

#: Format of the manifests below; a manifest of another format is ignored, so the sync is a full one.
MANIFEST_FORMAT = 1
#: Syncs that retry a file failed for a passing reason (rate limit, outage) before it waits for its next change.
MAX_TRANSIENT_ATTEMPTS = 3
#: Failed files kept on a source; a selection with more keeps the first ones and counts the rest.
MAX_FAILED_FILES = 1000
#: The ``kind`` of ``sources.remote_files`` while a rebuild in place runs: not
#: a manifest, but the chunks it carries (``{"paths": {path: [chunk, ...]},
#: "manual": [chunk, ...]}``), kept until its index is stored. The chunk API
#: takes a chunk added by hand out of it when it removes, edits or deletes one.
REBUILD_CARRY_KIND = "rebuild_carry"

TRANSIENT = "transient"
PERMANENT = "permanent"

#: Why a listed file was left out on purpose (a :class:`SkippedFile`): reading
#: it would take the source over its token limit.
OVER_LIMIT = "over_limit"
#: ... or it needs OCR, which may not run: its payer's allowance is used up,
#: nobody can be billed for it, or OCR is turned off for the source
#: (``SourceConfig.parsing.ocr``). The file is indexed from the text it has
#: without OCR, if any, and read again once OCR may run.
OCR_BUDGET = "ocr_budget"
NO_PAYER = "no_payer"
OCR_OFF = "ocr_off"
OCR_REASONS = (OCR_BUDGET, NO_PAYER, OCR_OFF)
#: ... or it is an image in an S3 bucket and OCR is off, for the server or the source. Skipped at listing, so
#: not one of ``OCR_REASONS``: like a size or type skip, it keeps the older indexed copy.
IMAGE_OCR_OFF = "image_ocr_off"
#: ... or an S3 object was read whole and holds no text, or is not UTF-8 although its extension says it
#: is text. Unlike an object skipped by size or type, nothing older of it is kept.
NO_TEXT = "no_text"
UNDECODABLE = "undecodable"
#: ... or it is zero bytes or only whitespace. Kept as a record of the revision, never reported (``s3_sync.reported``).
EMPTY = "empty"
UNREADABLE_REASONS = (NO_TEXT, UNDECODABLE, EMPTY)


def ocr_skip_reason(refusal: str) -> str:
    """The skip reason a manifest records for an OCR refusal (``ocr_usage.REFUSED_REASONS``)."""
    return {NO_PAYER: NO_PAYER, "off": OCR_OFF}.get(refusal, OCR_BUDGET)


def _config_object(config: Any) -> Any:
    """A source's config as stored (a dict), its JSON read; text that isn't JSON is returned as it is."""
    if isinstance(config, str):
        try:
            return json.loads(config)
        except ValueError:
            pass
    return config


def ingest_settings(config: Any) -> Any:
    """The parts of a source's config that decide what an ingest writes to its index.

    Only ``kind`` and ``chunking``, read the way ingest reads them
    (``SourceConfig.parse``), so a config that spells out the defaults and an
    empty one agree. ``retrieval`` is left out: it only decides what a search
    returns and takes effect live. So is ``graph``: a graph is carried over by
    chunk content after every sync, full or incremental, so its extraction
    settings never change what a sync stores. Add a field here when an ingest
    starts reading it.

    Args:
        config: The source's ``SourceConfig`` dict (or its JSON), or ``None``.

    Returns:
        ``{"kind", "chunking"}``; text that isn't JSON is returned as it is,
        so it still keys apart from any other.
    """
    from docsgpt.storage.db.source_config import SourceConfig

    config = _config_object(config)
    if isinstance(config, str):
        return config
    parsed = SourceConfig.parse(config if isinstance(config, dict) else None)
    return {"kind": parsed.kind, "chunking": parsed.chunking.model_dump()}


def settings_key(config: Any, ingest_version: int, embeddings: Optional[str] = None) -> str:
    """A key that changes whenever what a source's ingest writes, or the ingest version, does.

    It hashes :func:`ingest_settings`, so editing retrieval settings (which
    take effect live) keeps a source's manifest and its next sync incremental.

    Args:
        config: The source's ``SourceConfig`` dict (or its JSON), or ``None``.
        ingest_version: The loader family's ingest version.
        embeddings: The embedding model the index is built with; another
            model's vectors can't share it.

    Returns:
        A hex digest.
    """
    payload = json.dumps(
        {"ingest": ingest_settings(config), "version": ingest_version, "embeddings": embeddings},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def legacy_settings_key(config: Any, ingest_version: int, embeddings: Optional[str] = None) -> str:
    """The key manifests were stored under before :func:`settings_key` left retrieval out.

    It hashed the whole config less ``retrieval.show_links``. A manifest under
    it still matches while the config is the one it was built with, so the
    change of key doesn't make every source's next sync a full one; that sync
    stores the manifest again under the current key.

    Args:
        config: The source's ``SourceConfig`` dict (or its JSON), or ``None``.
        ingest_version: The loader family's ingest version.
        embeddings: The embedding model the index is built with.

    Returns:
        A hex digest.
    """
    config = _config_object(config)
    if isinstance(config, dict) and isinstance(config.get("retrieval"), dict):
        retrieval = {k: v for k, v in config["retrieval"].items() if k != "show_links"}
        config = {**config, "retrieval": retrieval}
    payload = json.dumps(
        {"config": config or {}, "version": ingest_version, "embeddings": embeddings}, sort_keys=True, default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def settings_keys(config: Any, ingest_version: int, embeddings: Optional[str] = None) -> Tuple[str, str]:
    """The keys a stored manifest may carry for this config: the current one, then the legacy one.

    Args:
        config: The source's ``SourceConfig`` dict (or its JSON), or ``None``.
        ingest_version: The loader family's ingest version.
        embeddings: The embedding model the index is built with.

    Returns:
        ``(settings_key, legacy_settings_key)``; a new manifest is built under the first.
    """
    return (
        settings_key(config, ingest_version, embeddings),
        legacy_settings_key(config, ingest_version, embeddings),
    )


# ---------------------------------------------------------------------------
# Failed files
# ---------------------------------------------------------------------------


@dataclass
class FailedFile:
    """A file left out of the index because it could not be downloaded or parsed.

    Attributes:
        id: The connector's file id.
        path: Its path in the source.
        version: The version that failed (Drive ``modifiedTime``...).
        kind: ``transient`` (may pass on a later try) or ``permanent`` (only
            changes with the file).
        attempts: Syncs that tried this version and failed.
        error: What went wrong, shortened.
        parse_key: The parse settings it failed under (``parse_cache.settings_key``):
            a file that failed for good is tried again once they change (an OCR
            engine configured, a parser installed).
        language_warning: Packs that left the file incomplete, retained across unrelated syncs.
    """

    id: str
    path: str
    version: Optional[str]
    kind: str = TRANSIENT
    attempts: int = 1
    error: str = ""
    parse_key: Optional[str] = None
    language_warning: Optional[LanguageWarning] = None

    def retryable(self, parse_key: Optional[str] = None) -> bool:
        """Whether a sync that finds the file unchanged tries it again.

        Args:
            parse_key: The parse settings now; a failure recorded under other
                ones is tried again whatever its kind.
        """
        if parse_key is not None and self.parse_key is not None and parse_key != self.parse_key:
            return True
        return self.kind == TRANSIENT and self.attempts < MAX_TRANSIENT_ATTEMPTS

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "path": self.path,
            "version": self.version,
            "kind": self.kind,
            "attempts": self.attempts,
            "error": self.error[:300],
            "parse_key": self.parse_key,
            **({"language_warning": self.language_warning} if self.language_warning else {}),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["FailedFile"]:
        if not isinstance(raw, dict) or not raw.get("id"):
            return None
        kind = raw.get("kind") if raw.get("kind") in (TRANSIENT, PERMANENT) else TRANSIENT
        try:
            attempts = max(1, int(raw.get("attempts") or 1))
        except (TypeError, ValueError):
            attempts = 1
        version = raw.get("version")
        return cls(
            id=str(raw["id"]),
            path=str(raw.get("path") or ""),
            version=str(version) if version is not None else None,
            kind=kind,
            attempts=attempts,
            error=str(raw.get("error") or ""),
            parse_key=str(raw["parse_key"]) if raw.get("parse_key") else None,
            language_warning=public_warning(raw.get("language_warning")) or None,
        )


def load_failed_files(raw: Any) -> Dict[str, FailedFile]:
    """``remote_data.failed_files`` as ``{id: FailedFile}``; anything unreadable is dropped."""
    out: Dict[str, FailedFile] = {}
    if isinstance(raw, list):
        for item in raw:
            failed = FailedFile.from_dict(item)
            if failed is not None:
                out[failed.id] = failed
    return out


def dump_failed_files(failed: Dict[str, FailedFile]) -> List[Dict[str, Any]]:
    """The failed files as shown from ``remote_data``, by path, capped at ``MAX_FAILED_FILES``.

    The manifest keeps them all (``build_manifest``); this copy only feeds the
    source listing, which also gets the full count (``files_failed``).
    """
    return [f.to_dict() for f in sorted(failed.values(), key=lambda f: (f.path, f.id))][:MAX_FAILED_FILES]


def record_failures(
    previous: Dict[str, FailedFile],
    attempted: Iterable[FileEntry],
    failures: Dict[str, Tuple[str, str]],
    listing: Optional[SelectionListing] = None,
    parse_key: Optional[str] = None,
    language_warnings: Optional[Dict[str, LanguageWarning]] = None,
) -> Dict[str, FailedFile]:
    """The failed files after a sync: this run's outcomes over what was recorded before.

    A file this run tried and read is dropped; one it tried and failed is
    recorded with one more attempt when the same version failed for a passing
    reason before, else with its first. A file it didn't try keeps its record
    while it is still listed (or the listing was incomplete).

    Args:
        previous: The failed files recorded before this run.
        attempted: The files this run downloaded or tried to.
        failures: ``{id: (kind, error)}`` for the attempted files that failed.
        listing: The selection as listed now; ``None`` keeps every untried record.
        parse_key: The parse settings this run used, recorded on each new failure.
        language_warnings: The file reader's pack issues by path, including omitted scans.

    Returns:
        ``{id: FailedFile}``.
    """
    attempted = list(attempted)
    attempted_ids = {entry.id for entry in attempted}
    listed = listing.by_id() if listing is not None else None
    out: Dict[str, FailedFile] = {}
    for file_id, failed in previous.items():
        if file_id in attempted_ids:
            continue
        if listed is None or not listing.complete or file_id in listed:
            current = listed.get(file_id) if listed else None
            if current is not None:
                failed = replace(failed, path=current.path)
            out[file_id] = failed
    for entry in attempted:
        if entry.id not in failures:
            continue
        kind, error = failures[entry.id]
        before = previous.get(entry.id)
        attempts = 1
        if (
            before is not None and before.version == entry.version and before.kind == kind == TRANSIENT
            and before.parse_key == parse_key
        ):
            attempts = before.attempts + 1
        out[entry.id] = FailedFile(
            id=entry.id, path=entry.path, version=entry.version, kind=kind, attempts=attempts, error=error,
            parse_key=parse_key, language_warning=(language_warnings or {}).get(entry.path),
        )
    return out


# ---------------------------------------------------------------------------
# Skipped files
# ---------------------------------------------------------------------------


@dataclass
class SkippedFile:
    """A listed file a sync left out, or read only in part, on purpose rather than for a failure.

    A skip is a decision about one version of a file under the conditions of
    the time (the source's token limit, say). Unlike a failed file it is
    never retried on a schedule: a sync leaves the file alone until the
    conditions its ``reason`` names change, or the file does.

    Attributes:
        id: The connector's file id.
        path: Its path in the source.
        version: The version that was skipped.
        reason: Why (``over_limit``...).
        limit: For ``over_limit``, the token limit it did not fit under.
        tokens: The tokens its text came to, when it was read before being
            left out; ``None`` when it never was (not even downloaded).
        room: For ``over_limit``, the tokens that were free under the limit
            when it was last left out. A file that was never read has no
            size to compare with the room, so it waits for more room than this.
        estimate: For ``over_limit``, the tokens its listed size estimated to
            when that alone was clearly over the limit and it was left out
            unread. More room does not make such a file due: only a new
            version or a higher limit does.
        read_with: For ``no_text``, the parse settings the file was read whole
            with (S3). Under the same ones this version has no text still.
    """

    id: str
    path: str
    version: Optional[str]
    reason: str
    limit: Optional[int] = None
    tokens: Optional[int] = None
    room: Optional[int] = None
    estimate: Optional[int] = None
    read_with: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"id": self.id, "path": self.path, "version": self.version, "reason": self.reason}
        for key in ("limit", "tokens", "room", "estimate", "read_with"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        return out

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["SkippedFile"]:
        if not isinstance(raw, dict) or not raw.get("id") or not raw.get("reason"):
            return None
        version = raw.get("version")

        def number(key: str) -> Optional[int]:
            value = raw.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            return int(value)

        return cls(
            id=str(raw["id"]),
            path=str(raw.get("path") or ""),
            version=str(version) if version is not None else None,
            reason=str(raw["reason"]),
            limit=number("limit"),
            tokens=number("tokens"),
            room=number("room"),
            estimate=number("estimate"),
            read_with=str(raw["read_with"]) if raw.get("read_with") else None,
        )


def load_skipped_files(raw: Any) -> Dict[str, SkippedFile]:
    """A manifest's ``skipped`` list as ``{id: SkippedFile}``; anything unreadable is dropped."""
    out: Dict[str, SkippedFile] = {}
    if isinstance(raw, list):
        for item in raw:
            skipped = SkippedFile.from_dict(item)
            if skipped is not None:
                out[skipped.id] = skipped
    return out


def stored_skipped_files(manifest: Any) -> Dict[str, SkippedFile]:
    """The skipped files a source's manifest records (``sources.remote_files``); ``{}`` when it has none."""
    manifest = _manifest_object(manifest)
    return load_skipped_files(manifest.get("skipped")) if manifest is not None else {}


def skipped_for(skipped: Dict[str, SkippedFile], reason: str) -> Dict[str, SkippedFile]:
    """The skipped files recorded for one reason."""
    return {file_id: record for file_id, record in skipped.items() if record.reason == reason}


# ---------------------------------------------------------------------------
# Connector manifests and plans
# ---------------------------------------------------------------------------


def _manifest_object(raw: Any) -> Optional[Dict[str, Any]]:
    """A stored manifest as a dict, its JSON read; ``None`` for anything else."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


def manifest_settings(raw: Any) -> Optional[str]:
    """The settings key a stored manifest was built under, or ``None`` when it names none.

    Args:
        raw: ``sources.remote_files`` (a dict, its JSON, or ``None``).
    """
    raw = _manifest_object(raw)
    key = raw.get("settings") if raw is not None else None
    return key if isinstance(key, str) else None


def load_manifest(raw: Any, kind: str, key: Any) -> Optional[Dict[str, Dict[str, Any]]]:
    """The files of a stored manifest, or ``None`` when it can't be used.

    Args:
        raw: ``sources.remote_files`` (a dict, its JSON, or ``None``).
        kind: ``connector`` or ``content``.
        key: The source's current :func:`settings_key`, or several keys any of
            which is accepted (:func:`settings_keys`); a manifest built under
            another one is not used, so the sync rebuilds the index.

    Returns:
        ``{file key: record}``, or ``None``.
    """
    raw = _manifest_object(raw)
    if raw is None:
        return None
    accepted = {key} if isinstance(key, str) else set(key)
    settings = raw.get("settings")
    if raw.get("format") != MANIFEST_FORMAT or raw.get("kind") != kind or not isinstance(settings, str):
        return None
    if settings not in accepted:
        return None
    files = raw.get("files")
    if not isinstance(files, dict):
        return None
    return {str(k): v for k, v in files.items() if isinstance(v, dict)}


def build_manifest(
    kind: str,
    key: str,
    files: Dict[str, Dict[str, Any]],
    failed: Optional[Dict[str, "FailedFile"]] = None,
    skipped: Optional[Dict[str, "SkippedFile"]] = None,
    fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    """A manifest to store in ``sources.remote_files``.

    A content manifest also names the stable metadata keys its ``meta_sha``
    were taken over (``meta_keys``, :func:`stable_keys_tag`), and, after a
    complete sync, the source fingerprint it was read at (``fingerprint``,
    M06b): a later sync whose fingerprint matches keeps the index without
    loading. Each of its file records may keep ``fetch``, the validators of
    the file's last fetch (:func:`fetch_validators`).

    Args:
        kind: ``connector`` or ``content``.
        key: The :func:`settings_key` it was built under.
        files: The indexed files' records.
        failed: Every failed file, uncapped: what decides retries. ``remote_data``
            keeps only the first ``MAX_FAILED_FILES`` of them, for display.
        skipped: Every file left out on purpose (:class:`SkippedFile`), which
            a sync leaves alone until its reason no longer holds.
        fingerprint: A content manifest's source fingerprint; ``None`` for none.
    """
    manifest = {"format": MANIFEST_FORMAT, "kind": kind, "settings": key, "files": files}
    if kind == "content":
        manifest["meta_keys"] = stable_keys_tag()
        if fingerprint:
            manifest["fingerprint"] = fingerprint
    if failed:
        manifest["failed"] = [f.to_dict() for f in sorted(failed.values(), key=lambda f: (f.path, f.id))]
    if skipped:
        manifest["skipped"] = [f.to_dict() for f in sorted(skipped.values(), key=lambda f: (f.path, f.id))]
    return manifest


def stored_failed_files(remote_data: Any, manifest: Any) -> Dict[str, "FailedFile"]:
    """The failed files a source recorded: the manifest's full list, else ``remote_data``'s capped one."""
    if isinstance(manifest, str):
        try:
            manifest = json.loads(manifest)
        except ValueError:
            manifest = None
    if isinstance(manifest, dict) and isinstance(manifest.get("failed"), list):
        return load_failed_files(manifest["failed"])
    return load_failed_files(remote_data.get("failed_files") if isinstance(remote_data, dict) else None)


def _facts_hash(facts: Dict[str, Any]) -> str:
    payload = json.dumps(facts, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def connector_facts_tag(entry: FileEntry) -> str:
    """A 16-hex hash of the facts a listing gives about a file (``connector_facts``, M04).

    Kept on the file's manifest record (``facts``): a later listing whose
    facts hash differently, the file's version unchanged, has its chunks'
    metadata and its row refreshed from the listing alone (M06b). A record
    from before the hash counts as holding none (:data:`NO_FACTS_TAG`), so a
    file listed with facts gains them once. The id and the version, which
    the record keeps already, are left out.
    """
    from docsgpt.parser.connector_documents import connector_facts

    facts = {k: v for k, v in connector_facts(entry).items() if k not in ("upstream_id", "version")}
    return _facts_hash(facts)


#: The facts tag of a file listed with no facts beyond its id and version.
NO_FACTS_TAG = _facts_hash({})


def connector_record(entry: FileEntry, tokens: int = 0) -> Dict[str, Any]:
    """A connector manifest's record of one indexed file.

    A file whose document key is not its id (``FileEntry.key``) keeps the key,
    so a file no longer listed can still be named in the document catalog.
    ``facts`` is :func:`connector_facts_tag`.
    """
    record = {
        "path": entry.path, "version": entry.version, "url": entry.url, "tokens": int(tokens or 0),
        "facts": connector_facts_tag(entry),
    }
    if entry.key:
        record["key"] = entry.key
    return record


def record_paths(record: Dict[str, Any]) -> Set[str]:
    """Every path a manifest record's file may have chunks at.

    Its path, and while it is pending (``version`` ``None``) the paths a sync
    that died part way may have left them at (``pending_paths``: a move's
    destination, an added file's path).
    """
    paths = {record.get("path")} | set(record.get("pending_paths") or [])
    return {path for path in paths if isinstance(path, str) and path}


def pending_record(record: Optional[Dict[str, Any]], entry: FileEntry) -> Dict[str, Any]:
    """A record marked pending before a sync changes its file's chunks.

    It has no version, so the next sync redoes the file, and it names both the
    old and the new path, so whatever this sync leaves at either is found.
    """
    base = dict(record) if record else {"path": entry.path, "url": entry.url, "tokens": 0}
    paths = record_paths(base) | {entry.path}
    return {**base, "version": None, "pending_paths": sorted(paths)}


def manifest_from_listing(
    listing: SelectionListing, tokens_by_path: Dict[str, int], left_out: Iterable[str] = (),
) -> Dict[str, Dict[str, Any]]:
    """A connector manifest's files for a listing the index was just built from.

    Args:
        listing: The selection as listed before the download.
        tokens_by_path: Tokens each read file added.
        left_out: Ids not in the index (they failed); they are recorded only
            in the failed files, so the next sync sees them as new.

    Returns:
        ``{id: record}``.
    """
    skip = set(left_out)
    return {
        entry.id: connector_record(entry, tokens_by_path.get(entry.path, 0))
        for entry in listing.entries
        if entry.id not in skip
    }


@dataclass
class ConnectorPlan:
    """What a connector sync must do to bring the index to the listed selection.

    Attributes:
        added: Files the index doesn't hold (new ones, and failed ones being retried).
        changed: ``(old record, entry)`` for files whose version moved on.
        moved: ``(old record, entry)`` for files at a new path, or with a new
            link or new listed facts, at the same version: their chunks'
            metadata is rewritten, nothing is downloaded or embedded.
        removed: ``(id, old record)`` for files no longer in the selection.
        unchanged: How many files need nothing.
        retrying: Ids in ``added`` that failed before.
        deferred: Listed files left for a later sync (a path an unseen indexed file holds).
        skipped: The skipped files that stay skipped (their reason still
            holds), by id, each at its listed path. A skipped file that is
            due again is in ``added`` or ``changed`` instead.
    """

    added: List[FileEntry] = field(default_factory=list)
    changed: List[Tuple[Dict[str, Any], FileEntry]] = field(default_factory=list)
    moved: List[Tuple[Dict[str, Any], FileEntry]] = field(default_factory=list)
    removed: List[Tuple[str, Dict[str, Any]]] = field(default_factory=list)
    unchanged: int = 0
    retrying: Set[str] = field(default_factory=set)
    #: Listed files left for a later sync: their path belongs to an indexed file the listing couldn't see.
    deferred: int = 0
    skipped: Dict[str, "SkippedFile"] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not (self.added or self.changed or self.moved or self.removed)

    def to_download(self) -> List[FileEntry]:
        """The files to download: added, retried and changed ones."""
        return [*self.added, *(entry for _, entry in self.changed)]


def _retry_due(
    listing: SelectionListing, skipped: Dict[str, "SkippedFile"], retry_reasons: Iterable[str],
) -> Set[str]:
    """The files skipped for a reason other than the token limit that a sync should now read again.

    One is due when its version moved on (a connector that lists no versions
    cannot say it did not), or when the caller says its reason no longer
    holds: ``retry_reasons`` names the reasons to try again, as a sync does
    for the files waiting for OCR once OCR may run for it.

    Args:
        listing: The selection now.
        skipped: The skipped files recorded so far.
        retry_reasons: The reasons that no longer hold.

    Returns:
        The ids to read again.
    """
    retry = set(retry_reasons or ())
    due: Set[str] = set()
    for entry in listing.entries:
        skip = skipped.get(entry.id)
        if skip is None or skip.reason == OVER_LIMIT:
            continue
        if skip.reason in retry or entry.version is None or skip.version != entry.version:
            due.add(entry.id)
    return due


def _over_limit_due(
    manifest: Dict[str, Dict[str, Any]],
    listing: SelectionListing,
    skipped: Dict[str, "SkippedFile"],
    token_limit: int,
) -> Set[str]:
    """The files skipped as over the token limit that a sync should now read again.

    One is due when its version moved on, when the limit is off or higher
    than the one it was skipped under, or when the index has room for it:
    the limit less what the files that stay indexed hold (so removing files
    lets skipped ones in). A file that was read before it was left out is
    compared by the tokens it came to (less its indexed version's, for a
    changed file), so one that is over the whole limit on its own is never
    due for room. One that was never read has only a listed size, which says
    too little to read it on: it is due once there is more room than when it
    was last left out, and never again for the same room; and one left out
    because its listed size alone was clearly over the limit is not due for
    room at all. Room is given out in listing order.

    A connector that lists no versions cannot say a file is the same one, so
    its skipped files are always due, as its indexed files are always read
    again: a partial source on such a connector reads up to the limit on
    every sync.

    Args:
        manifest: ``{id: record}`` of the indexed files.
        listing: The selection now.
        skipped: The skipped files recorded so far.
        token_limit: The source's token limit now; ``0`` is none.

    Returns:
        The ids to read again.
    """
    over_limit = skipped_for(skipped, OVER_LIMIT)
    if not over_limit:
        return set()
    from docsgpt.parser.ingest_limits import estimate_file_tokens

    listed = listing.by_id()
    staying = sum(
        int(record.get("tokens") or 0)
        for file_id, record in manifest.items()
        if file_id in listed or not listing.complete
    )
    room = token_limit - staying
    due: Set[str] = set()
    for entry in listing.entries:
        skip = over_limit.get(entry.id)
        if skip is None:
            continue
        if entry.version is None or skip.version != entry.version:
            due.add(entry.id)
        elif token_limit <= 0 or (skip.limit is not None and token_limit > skip.limit):
            due.add(entry.id)
        elif skip.tokens is None and skip.estimate is not None:
            continue
        elif skip.tokens is not None:
            need = skip.tokens - int((manifest.get(entry.id) or {}).get("tokens") or 0)
            if need <= room:
                due.add(entry.id)
                room -= max(0, need)
        elif room > 0 and (skip.room is None or room > skip.room):
            due.add(entry.id)
            room -= estimate_file_tokens(entry.size, entry.mime_type, entry.path)
    return due


def _relocated(record: Dict[str, Any], entry: FileEntry, facts: bool = True) -> bool:
    """Whether a file the index holds at this version is now listed at another path, link or facts.

    New facts alone (``connector_facts_tag``; a record without one predates
    them) take the same metadata-only path as a move (M06b). Not with
    ``facts`` off: a listing of a newer version the index doesn't hold
    describes that version, not the indexed one.
    """
    return (
        record.get("path") != entry.path or record.get("url") != entry.url
        or (facts and record.get("facts", NO_FACTS_TAG) != connector_facts_tag(entry))
    )


def holds_listed_version(record: Dict[str, Any], entry: FileEntry) -> bool:
    """Whether the index holds the version a file is listed at, so the listing's facts describe what it holds.

    A file whose newer version failed for good (left at the version it was
    indexed at) can still be moved: its listing then describes the newer one.
    """
    return record.get("version") == entry.version


def moved_record(record: Dict[str, Any], entry: FileEntry) -> Dict[str, Any]:
    """A moved file's manifest record: its new path, link and key, and its listed facts' tag.

    The tag (``connector_facts_tag``) is the listing's only when the index
    holds the listed version (:func:`holds_listed_version`); otherwise the
    record keeps the one of the version it holds, as it keeps that version.
    """
    moved = {**record, "path": entry.path, "url": entry.url, **({"key": entry.key} if entry.key else {})}
    if holds_listed_version(record, entry):
        moved["facts"] = connector_facts_tag(entry)
    return moved


def facts_only(record: Dict[str, Any], entry: FileEntry) -> bool:
    """Whether a planned move changes only the file's listed facts, not where it is nor its link."""
    return record.get("path") == entry.path and record.get("url") == entry.url


def plan_connector_sync(
    manifest: Dict[str, Dict[str, Any]],
    listing: SelectionListing,
    failed: Dict[str, FailedFile],
    *,
    parse_key: Optional[str] = None,
    retry_failed: bool = False,
    skipped: Optional[Dict[str, "SkippedFile"]] = None,
    token_limit: int = 0,
    retry_reasons: Iterable[str] = (),
) -> ConnectorPlan:
    """Diff the manifest of the indexed files against the selection as listed now.

    A file whose current version already failed, and isn't due a retry
    (a ``permanent`` failure, or a ``transient`` one tried
    ``MAX_TRANSIENT_ATTEMPTS`` times, both under the same parse settings), is
    left as the index holds it until its version changes. A file the manifest
    marks pending (no version, as a sync that died part way leaves it) counts
    as changed.

    Chunks are found by path, so two files may never trade paths in one
    sync: every file on a path that another file had or takes (a swap, or a
    file moving onto a removed one's path) is downloaded again, and the
    chunks on those paths rebuilt.

    Args:
        manifest: ``{id: record}`` of the indexed files.
        listing: The selection now.
        failed: The failed files recorded so far.
        parse_key: The parse settings now (``parse_cache.settings_key``).
        retry_failed: Try every failed file again, whatever its kind and attempts
            (someone asked for a sync).
        skipped: The files left out on purpose so far (:class:`SkippedFile`).
            One whose reason still holds is neither downloaded nor read: it
            stays as the index has it (absent, or at its last indexed version)
            and is carried in ``plan.skipped``. One that is due again
            (:func:`_over_limit_due`, :func:`_retry_due`) is planned like any
            other file, and read again even when the index holds this very
            version of it (indexed without its scanned pages).
        token_limit: The source's token limit now, for the files skipped as over it.
        retry_reasons: The skip reasons that no longer hold (``OCR_REASONS``
            once OCR may run for this sync): every file skipped for one is due.

    Returns:
        The plan.
    """
    plan = ConnectorPlan()
    removable = listing.complete
    listed = listing.by_id()
    skipped = skipped or {}
    reread = _retry_due(listing, skipped, retry_reasons)
    due_again = _over_limit_due(manifest, listing, skipped, int(token_limit or 0)) | reread
    if not removable:
        # A file the listing couldn't see may still be there: its skip is kept.
        plan.skipped.update({file_id: skip for file_id, skip in skipped.items() if file_id not in listed})
    # An incomplete listing leaves some indexed files unseen: their paths stay
    # theirs, and a listed file wanting one waits for a listing that settles it.
    reserved = (
        set()
        if removable
        else {
            path
            for file_id, record in manifest.items()
            if file_id not in listed
            for path in record_paths(record)
        }
    )
    # Paths held by more than one file across the manifest and the listing.
    holders: Dict[str, Set[str]] = {}
    for file_id, record in manifest.items():
        if file_id in listed or removable:
            # Every path it may have chunks at: a pending record's destinations too.
            for path in record_paths(record):
                holders.setdefault(path, set()).add(file_id)
    for entry in listing.entries:
        holders.setdefault(entry.path, set()).add(entry.id)
    contested = {file_id for ids in holders.values() if len(ids) > 1 for file_id in ids}

    for entry in listing.entries:
        record = manifest.get(entry.id)
        if entry.path in reserved:
            plan.deferred += 1
            if entry.id in skipped:
                # Not looked at this time: its skip is kept, or the next sync
                # would read a file whose reason for being left out still holds.
                plan.skipped[entry.id] = replace(skipped[entry.id], path=entry.path)
            continue
        failure = failed.get(entry.id)
        due = failure is not None and failure.version == entry.version and (
            retry_failed or failure.retryable(parse_key)
        )
        # A pending record (a sync died part way) is always redone: where its
        # chunks are is only known by its paths, which the redo clears.
        stuck = (
            failure is not None and entry.version is not None and failure.version == entry.version and not due
            and entry.id not in contested and (record is None or record.get("version") is not None)
        )
        skip = skipped.get(entry.id)
        if (
            skip is not None and entry.id not in due_again and entry.id not in contested
            and (record is None or record.get("version") is not None)
        ):
            # Left out on purpose, and the reason still holds: not downloaded,
            # not read. The index keeps what it has of the file.
            plan.skipped[entry.id] = replace(skip, path=entry.path)
            # Its listed facts are the index's only when the index holds this version.
            if record is not None and _relocated(record, entry, facts=holds_listed_version(record, entry)):
                plan.moved.append((record, entry))
            else:
                plan.unchanged += 1
            continue
        if record is None:
            if stuck:
                plan.unchanged += 1
                continue
            plan.added.append(entry)
            if failure is not None:
                plan.retrying.add(entry.id)
            continue
        version = record.get("version")
        if entry.id in contested or version is None or version != entry.version or entry.version is None:
            if stuck:
                # The new version failed for good; the index keeps the old one (and its facts).
                if _relocated(record, entry, facts=False) and version is not None:
                    plan.moved.append((record, entry))
                else:
                    plan.unchanged += 1
                continue
            plan.changed.append((record, entry))
            if failure is not None:
                plan.retrying.add(entry.id)
            continue
        if due or entry.id in reread:
            # Indexed, but not whole (a page OCR left out): read again.
            plan.changed.append((record, entry))
            if due:
                plan.retrying.add(entry.id)
        elif _relocated(record, entry):
            plan.moved.append((record, entry))
        else:
            plan.unchanged += 1
    if removable:
        plan.removed = [(file_id, record) for file_id, record in manifest.items() if file_id not in listed]
    return plan


# ---------------------------------------------------------------------------
# Content manifests (remote loaders)
# ---------------------------------------------------------------------------


#: Chunk metadata keys a remote file's ``meta_sha`` is taken over (D21): what
#: the file is called, where it is and links to, its identity, and its upstream
#: version and dates. A change of one rewrites the file's chunks' metadata in
#: place. Every other key (a score, a count, a fetch time) is stored on the
#: chunks but in neither hash, so a change of it alone changes nothing. A later
#: step that adds a stable key adds it here; the next sync of each source takes
#: the stored chunks' hashes under the new list from the store (``meta_keys``
#: in the manifest), so only the files whose value differs are rewritten.
STABLE_METADATA_KEYS: Tuple[str, ...] = (
    # Name and place
    "title", "filename", "source", "url", "file_path", "path", "key",
    # Identity (M03)
    "doc_id", "doc_key",
    # Upstream version and dates
    "version", "etag", "created_at", "updated_at", "published_at", "last_modified",
    # Upstream facts (M04, ``document_identity.document_facts``); ``origin`` holds stable facts only
    "upstream_id", "media_type", "origin_created_at", "origin_modified_at", "author", "origin",
)


def stable_keys_tag() -> str:
    """A short hash of :data:`STABLE_METADATA_KEYS`, stored as a content manifest's ``meta_keys``."""
    return hashlib.sha256(json.dumps(sorted(STABLE_METADATA_KEYS)).encode("utf-8")).hexdigest()[:16]


#: Volatile on purpose (M04): a value that moves while the document does not must never rewrite
#: it. Web pages keep their ``ETag`` / ``Last-Modified`` as ``http_etag`` / ``http_last_modified``
#: (a deploy changes them for every page), Reddit its ``post_score`` / ``post_num_comments``.
#: A document whose stable values embed an upstream revision that moves on its own (a GitHub commit in
#: its permalink) names it in ``revision`` (``document_identity.REVISION_FIELD``, itself volatile):
#: :func:`stable_metadata` reads those values with the revision replaced by :data:`REVISION_MARK`.
REVISION_MARK = "{revision}"
_MIN_REVISION_CHARS = 7


def _without_revision(value: Any, revision: str) -> Any:
    """``value`` with every occurrence of ``revision`` in its strings replaced by :data:`REVISION_MARK`."""
    if isinstance(value, str):
        return value.replace(revision, REVISION_MARK)
    if isinstance(value, dict):
        return {key: _without_revision(item, revision) for key, item in value.items()}
    if isinstance(value, list):
        return [_without_revision(item, revision) for item in value]
    return value


def stable_metadata(metadata: Any) -> Dict[str, Any]:
    """The stable keys of a chunk's metadata (:data:`STABLE_METADATA_KEYS`), as the change hash reads them.

    A null value reads as absent. When the chunk names the revision its links
    are pinned to (``revision``, at least 7 characters), every occurrence of
    it reads as :data:`REVISION_MARK`, so a new revision alone changes nothing.
    """
    from docsgpt.storage.db.document_identity import REVISION_FIELD

    if not isinstance(metadata, dict):
        return {}
    stable = {key: metadata[key] for key in STABLE_METADATA_KEYS if metadata.get(key) is not None}
    revision = metadata.get(REVISION_FIELD)
    if isinstance(revision, str) and len(revision) >= _MIN_REVISION_CHARS:
        stable = _without_revision(stable, revision)
    return stable


def _stored_text(text: Any) -> str:
    """A chunk's text as the index stores it: without NUL characters (``sanitize_content``)."""
    return str(text or "").replace("\x00", "")


def file_hashes(texts: Sequence[Any], metadata: Sequence[Any]) -> Dict[str, str]:
    """The two hashes a content manifest keeps per file (D21).

    Covers the chunks the index stores: blank ones are left out, and NUL
    characters dropped, as ``add_chunks`` does. Stores don't keep chunk order,
    so each hash is over the file's sorted per-chunk values.

    Args:
        texts: The file's chunk texts.
        metadata: Their metadata.

    Returns:
        ``{"text_sha": ..., "meta_sha": ...}``: the text alone, and the
        stable metadata (:func:`stable_metadata`) alone.
    """
    from docsgpt.utils import strip_null_bytes

    text_digests: List[str] = []
    meta_rows: List[str] = []
    for text, meta in zip(texts, metadata):
        text = _stored_text(text)
        if not text.strip():
            continue
        text_digests.append(hashlib.sha256(text.encode("utf-8")).hexdigest())
        meta_rows.append(json.dumps(strip_null_bytes(stable_metadata(meta)), sort_keys=True, default=str))

    def digest(values: List[str]) -> str:
        return hashlib.sha256("\x00".join(sorted(values)).encode("utf-8")).hexdigest()

    return {"text_sha": digest(text_digests), "meta_sha": digest(meta_rows)}


def manifest_meta_keys(raw: Any) -> Optional[str]:
    """The :func:`stable_keys_tag` a stored content manifest's ``meta_sha`` were taken under, or ``None``."""
    raw = _manifest_object(raw)
    tag = raw.get("meta_keys") if raw is not None else None
    return tag if isinstance(tag, str) else None


def manifest_fingerprint(raw: Any) -> Optional[str]:
    """The source fingerprint a stored content manifest was read at (M06b), or ``None``."""
    raw = _manifest_object(raw)
    found = raw.get("fingerprint") if raw is not None else None
    return found if isinstance(found, str) and found else None


#: The chunk metadata keys a remote file's next fetch can be made conditional on (D22): a GitHub blob sha
#: or an S3 ETag (``version``), a web page's ``ETag`` and ``Last-Modified``, and when upstream says it last
#: changed (``origin_modified_at``: an S3 object's ``LastModified``, which moves when only its metadata does).
FETCH_VALIDATOR_KEYS: Tuple[str, ...] = ("version", "http_etag", "http_last_modified", "origin_modified_at")


def origin_tag(origin: Any) -> Optional[str]:
    """A 16-hex hash of a document's origin facts (``document_identity.ORIGIN_FIELD``), or ``None`` without any.

    Kept beside a file's validators (:func:`fetch_validators`): a loader whose
    origin facts are the source's own (a GitHub repository's licence and
    branch) compares it to tell a file whose bytes are unchanged but whose
    facts moved on, and reads it again.
    """
    return _facts_hash(origin) if isinstance(origin, dict) and origin else None


def fetch_validators(metadata: Any) -> Optional[Dict[str, Any]]:
    """A file's ``fetch`` record: its ``doc_key`` and the validators its chunk carries, or ``None``.

    ``None`` when the chunk names no document or holds no validator: such a
    file is always fetched again. With a validator, the record also keeps
    the chunk's :func:`origin_tag` (``origin_tag``).
    """
    if not isinstance(metadata, dict) or not isinstance(metadata.get("doc_key"), str):
        return None
    found = {name: metadata[name] for name in FETCH_VALIDATOR_KEYS if isinstance(metadata.get(name), str)}
    if not found:
        return None
    tag = origin_tag(metadata.get("origin"))
    return {"doc_key": metadata["doc_key"], **found, **({"origin_tag": tag} if tag else {})}


def pending_content_record(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """A content record marked pending before a sync changes its file's chunks: no text hash, so it is redone."""
    base = {k: v for k, v in (record or {}).items() if k != "sha256"}
    return {**base, "text_sha": None}


def rehash_paths(manifest: Dict[str, Dict[str, Any]], loaded: Iterable[str], same_keys: bool) -> List[str]:
    """The loaded files whose records a sync must hash again from the chunks the store holds.

    A record written before D21 keeps one hash of text and every metadata key
    (``sha256``), which says nothing either way now; a record hashed under
    another stable-key list has a ``meta_sha`` that no longer compares. A
    pending record (no hash) is not one of them: it is redone whatever the
    store holds.

    Args:
        manifest: ``{path: record}`` of the indexed files.
        loaded: The paths the load read.
        same_keys: Whether the manifest's ``meta_keys`` is :func:`stable_keys_tag`.

    Returns:
        The paths, in ``loaded`` order.
    """
    out = []
    for path in loaded:
        record = manifest.get(path)
        if record is None:
            continue
        if "text_sha" not in record:
            if record.get("sha256"):
                out.append(path)
        elif record.get("text_sha") and not same_keys:
            out.append(path)
    return out


def chunks_by_path(store: Any, key: Optional[Callable[[dict], str]] = None) -> Dict[str, List[Any]]:
    """Every chunk of the store but the manual ones (D23), grouped by the path ``key`` reads, from one listing.

    Args:
        store: The source's vector store.
        key: Reads a chunk's path from its metadata; :func:`source_path_key` when unset.

    Raises:
        NotImplementedError: The store cannot list its chunks.
        Exception: Whatever listing the store raised.
    """
    key = key or source_path_key
    found: Dict[str, List[Any]] = {}
    for chunk in _list_chunks(store):
        metadata = _metadata_of(chunk)
        if is_manual_chunk(metadata):
            # Added by hand (D23): no file's chunk.
            continue
        found.setdefault(key(metadata), []).append(chunk)
    return found


def carried_chunks(
    store: Any, paths: Iterable[str], key: Callable[[dict], str],
) -> Tuple[Dict[str, List[Any]], List[Any]]:
    """What a full rebuild carries over from the index it replaces, from one listing of the store.

    Args:
        store: The source's vector store.
        paths: The paths whose chunks are kept as they are (their fetch failed, say).
        key: Reads a chunk's path from its metadata.

    Returns:
        ``({path: [chunk, ...]}, [manual chunk, ...])``: the chunks at
        ``paths`` (manual ones left out), and every chunk added by hand (D23),
        each once: a copy of a chunk already listed (:func:`chunk_identity`;
        a Qdrant promote that could not delete the old points leaves two) is
        left out, so the rebuild stores one.

    Raises:
        NotImplementedError: The store cannot list its chunks.
        Exception: Whatever listing the store raised.
    """
    wanted = set(paths)
    by_path: Dict[str, List[Any]] = {}
    manual: List[Any] = []
    seen: Set[str] = set()
    for chunk in _list_chunks(store):
        metadata = _metadata_of(chunk)
        if is_manual_chunk(metadata) or (wanted and key(metadata) in wanted):
            identity = chunk_identity(chunk)
            if identity in seen:
                continue
            seen.add(identity)
        if is_manual_chunk(metadata):
            manual.append(chunk)
        elif wanted:
            path = key(metadata)
            if path in wanted:
                by_path.setdefault(path, []).append(chunk)
    return by_path, manual


def chunk_identity(chunk: Any) -> str:
    """What makes a stored chunk itself, whatever id the store gave it: its text and metadata, less ``source_id``.

    Two chunks with the same identity are copies of one chunk (a rebuild that
    stored it twice), never two chunks a reader could tell apart.
    """
    metadata = {k: v for k, v in (_metadata_of(chunk) or {}).items() if k != "source_id"}
    return json.dumps([_chunk_text(chunk), metadata], sort_keys=True, default=str)


def manual_chunks(store: Any) -> List[Any]:
    """The chunks someone added by hand (D23), from one listing of the store.

    Raises:
        NotImplementedError: The store cannot list its chunks.
        Exception: Whatever listing the store raised.
    """
    return [chunk for chunk in _list_chunks(store) if is_manual_chunk(_metadata_of(chunk))]


def _chunk_text(chunk: Any) -> str:
    text = chunk.get("text") if isinstance(chunk, dict) else getattr(chunk, "text", "")
    return text or ""


def rehashed(
    manifest: Dict[str, Dict[str, Any]], paths: Iterable[str], held: Dict[str, List[Any]],
) -> Dict[str, Dict[str, Any]]:
    """The manifest with the records at ``paths`` hashed from the chunks the store holds (no embedding).

    So the first sync after D21 re-embeds nothing that did not change. A path
    with no chunks keeps its record, which then counts as changed.

    Args:
        manifest: ``{path: record}``; not changed.
        paths: :func:`rehash_paths`.
        held: :func:`chunks_by_path` of the source's store.

    Returns:
        A new ``{path: record}``.
    """
    out = dict(manifest)
    for path in paths:
        chunks = held.get(path)
        if not chunks:
            continue
        record = {k: v for k, v in manifest[path].items() if k != "sha256"}
        out[path] = {**record, **file_hashes([_chunk_text(c) for c in chunks], [_metadata_of(c) for c in chunks])}
    return out


@dataclass
class ContentPlan:
    """What a remote sync must change, by file path.

    Attributes:
        added: Files the index doesn't hold.
        changed: Files whose text changed (or that can't be compared): re-embedded.
        removed: Files no longer loaded.
        metadata_changed: Files whose stable metadata alone changed: their
            chunks' metadata is rewritten in place.
        unchanged: How many files need nothing.
    """

    added: List[str] = field(default_factory=list)
    changed: List[str] = field(default_factory=list)
    removed: List[str] = field(default_factory=list)
    metadata_changed: List[str] = field(default_factory=list)
    unchanged: int = 0

    @property
    def reembeds(self) -> bool:
        """Whether any file's chunks are added, replaced or deleted."""
        return bool(self.added or self.changed or self.removed)

    @property
    def empty(self) -> bool:
        return not (self.reembeds or self.metadata_changed)


def plan_content_sync(manifest: Dict[str, Dict[str, Any]], hashes: Dict[str, Dict[str, Any]]) -> ContentPlan:
    """Diff a content manifest against the files as loaded now.

    Args:
        manifest: ``{path: {"text_sha": ..., "meta_sha": ...}}`` of the indexed files.
        hashes: ``{path: {"text_sha": ..., "meta_sha": ...}}`` of the files now (:func:`file_hashes`).

    Returns:
        The plan; a file recorded without a text hash counts as changed.
    """
    plan = ContentPlan()
    for path, digests in hashes.items():
        record = manifest.get(path)
        if record is None:
            plan.added.append(path)
        elif not record.get("text_sha") or record.get("text_sha") != digests.get("text_sha"):
            plan.changed.append(path)
        elif record.get("meta_sha") != digests.get("meta_sha"):
            plan.metadata_changed.append(path)
        else:
            plan.unchanged += 1
    plan.removed = [path for path in manifest if path not in hashes]
    return plan


def metadata_updates(
    held: Dict[str, List[Any]],
    files: Dict[str, Sequence[Tuple[str, dict]]],
    source_id: Optional[str] = None,
) -> Tuple[Dict[str, dict], Set[str]]:
    """The metadata to write on each stored chunk of the files whose metadata alone changed.

    Each stored chunk takes the metadata of a new chunk with the same text,
    stamped with ``source_id`` as :func:`add_chunks` stamps it: what a re-embed
    would have written. A chunk that already has it is left alone.

    Args:
        held: :func:`chunks_by_path` of the source's store.
        files: ``{path: [(text, metadata), ...]}`` of the files as loaded now.
        source_id: The source, stamped on each chunk's metadata.

    Returns:
        ``({chunk id: complete new metadata}, unmatched paths)``. A path is
        unmatched when its stored chunks don't pair up one to one with its new
        ones by text (a store that keeps a long text in several rows); the
        caller re-embeds it instead.
    """
    from docsgpt.utils import strip_null_bytes

    updates: Dict[str, dict] = {}
    unmatched: Set[str] = set()
    for path, chunks in files.items():
        pool: Dict[str, List[dict]] = {}
        for text, meta in chunks:
            text = _stored_text(text)
            if text.strip():
                pool.setdefault(text, []).append(meta)
        stored = held.get(path) or []
        if not stored or len(stored) != sum(len(metas) for metas in pool.values()):
            unmatched.add(path)
            continue
        found: Dict[str, dict] = {}
        for chunk in stored:
            metas = pool.get(_stored_text(_chunk_text(chunk)))
            cid = _chunk_id(chunk)
            if not metas or cid is None:
                break
            meta = strip_null_bytes(dict(metas.pop(0)))
            if source_id:
                meta["source_id"] = str(source_id)
            if meta != _metadata_of(chunk):
                found[cid] = meta
        else:
            updates.update(found)
            continue
        unmatched.add(path)
    return updates, unmatched


# ---------------------------------------------------------------------------
# Directory structures
# ---------------------------------------------------------------------------


def _is_file_entry(node: Any) -> bool:
    return isinstance(node, dict) and "type" in node and "size_bytes" in node


def structure_files(structure: Any, prefix: str = "") -> Dict[str, dict]:
    """Every file entry of a ``directory_structure``, keyed by its path relative to the source.

    Args:
        structure: A ``directory_structure`` mapping, or a subtree of one.
        prefix: The path of ``structure`` itself.

    Returns:
        ``{"guide/a.md": {"type": ..., "size_bytes": ..., "sha256": ...}}``.
    """
    files: Dict[str, dict] = {}
    if not isinstance(structure, dict):
        return files
    for name, node in structure.items():
        path = os.path.join(prefix, name) if prefix else name
        if _is_file_entry(node):
            files[path] = node
        elif isinstance(node, dict):
            files.update(structure_files(node, path))
    return files


def structure_from_files(files: Dict[str, dict]) -> dict:
    """A nested ``directory_structure`` from ``{path: entry}``; the inverse of :func:`structure_files`.

    A path that runs through a file (``a`` a file, ``a/b`` wanted too) is left out.
    """
    root: dict = {}
    for path in sorted(files):
        parts = [part for part in path.split(os.sep) if part]
        if not parts:
            continue
        node: Optional[dict] = root
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict) or _is_file_entry(child):
                node = None
                break
            node = child
        if node is not None and parts[-1] not in node:
            node[parts[-1]] = dict(files[path])
    return root


# ---------------------------------------------------------------------------
# Chunk edits
# ---------------------------------------------------------------------------


def _metadata_of(chunk: Any) -> dict:
    meta = chunk.get("metadata") if isinstance(chunk, dict) else getattr(chunk, "metadata", None)
    return meta if isinstance(meta, dict) else {}


def _chunk_id(chunk: Any) -> Optional[str]:
    cid = chunk.get("doc_id") if isinstance(chunk, dict) else getattr(chunk, "doc_id", None)
    return str(cid) if cid is not None else None


def source_path_key(metadata: dict) -> str:
    """The path a chunk belongs to: its ``source`` (uploads and connectors)."""
    raw = metadata.get("source")
    return str(raw) if raw else ""


def _list_chunks(store: Any) -> List[Any]:
    """Every chunk of the store, raising when it can't list them.

    A real store is read with ``_scan_chunks``: several stores' ``get_chunks``
    log a failed query and answer ``[]``, which would read as "no chunks" and
    leave old ones beside new ones.
    """
    if _is_store(store):
        return store._scan_chunks()
    chunks = store.get_chunks()
    if chunks is None:
        raise NotImplementedError(f"{type(store).__name__} cannot list its chunks")
    return chunks


def chunk_ids_by_path(
    store: Any, paths: Iterable[str], key: Callable[[dict], str] = source_path_key,
) -> Dict[str, List[str]]:
    """The ids of the chunks at each of ``paths``, from one listing of the store; never a manual chunk (D23).

    Args:
        store: The source's vector store.
        paths: The paths to look up.
        key: Reads a chunk's path from its metadata.

    Returns:
        ``{path: [chunk id, ...]}`` for the paths that have chunks.

    Raises:
        NotImplementedError: The store cannot list its chunks.
        Exception: Whatever listing the store raised.
    """
    wanted = {p for p in paths if p}
    if not wanted:
        return {}
    found: Dict[str, List[str]] = {}
    for chunk in _list_chunks(store):
        metadata = _metadata_of(chunk)
        if is_manual_chunk(metadata):
            # Added by hand (D23): deleting a file's chunks leaves it.
            continue
        path = key(metadata)
        cid = _chunk_id(chunk)
        if path in wanted and cid:
            found.setdefault(path, []).append(cid)
    return found


def _is_store(store: Any) -> bool:
    """Whether ``store`` is a real vector store (with batched writes), not a stand-in."""
    from docsgpt.vectorstore.base import BaseVectorStore

    return isinstance(store, BaseVectorStore)


def delete_chunk_ids(
    store: Any, ids_by_path: Dict[str, List[str]], key: Callable[[dict], str] = source_path_key,
) -> Tuple[int, Set[str]]:
    """Delete the given chunks, in one batched delete on a real store.

    A store that saves its whole index on every write (FAISS) is written once.

    Args:
        store: The source's vector store.
        ids_by_path: ``{path: [chunk id, ...]}``.
        key: Reads a chunk's path from its metadata, to find what a short delete left.

    Returns:
        ``(deleted, paths with a chunk that could not be deleted)``.
    """
    ids_by_path = {path: ids for path, ids in ids_by_path.items() if ids}
    if not ids_by_path:
        return 0, set()
    if _is_store(store):
        wanted = [cid for ids in ids_by_path.values() for cid in ids]
        try:
            deleted = int(store.delete_chunks(wanted) or 0)
        except Exception as err:  # noqa: BLE001 - what is left is found below
            logging.error(f"Failed deleting {len(wanted)} chunks: {err}")
            deleted = 0
        if deleted >= len(wanted):
            return deleted, set()
        try:
            left = chunk_ids_by_path(store, ids_by_path, key)
        except Exception:  # noqa: BLE001 - can't tell which: count them all
            return deleted, set(ids_by_path)
        remaining = {path for path, ids in left.items() if set(ids) & set(ids_by_path[path])}
        return deleted, remaining
    deleted = 0
    undeleted: Set[str] = set()
    for path, ids in ids_by_path.items():
        for cid in ids:
            try:
                store.delete_chunk(cid)
                deleted += 1
            except Exception as err:  # noqa: BLE001 - reported per path
                logging.error(f"Failed deleting chunk {cid}: {err}")
                undeleted.add(path)
    return deleted, undeleted


#: Tries per batch write, and the wait before the second (doubled after it); a test patches ``_sleep``.
ADD_TRIES = 3
ADD_RETRY_SECONDS = 5.0


def _sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)


def _with_retries(write: Callable[[], Any], before_retry: Optional[Callable[[], None]] = None) -> Any:
    """Run a batch write, retrying a failure (an embeddings rate limit, an outage) with backoff.

    Args:
        write: The write.
        before_retry: Run before each retry, to undo whatever the failed try
            may have written (a commit that landed with its reply lost).
    """
    wait = ADD_RETRY_SECONDS
    for attempt in range(1, ADD_TRIES + 1):
        try:
            return write()
        except Exception as err:  # noqa: BLE001 - re-raised on the last try
            if attempt == ADD_TRIES:
                raise
            logging.warning(f"Adding chunks failed ({err}); retrying in {wait:.0f}s")
            _sleep(wait)
            wait *= 2
            if before_retry is not None:
                before_retry()
    return None


def add_chunks(
    store: Any,
    chunks: Sequence[Tuple[str, dict]],
    source_id: Optional[str] = None,
    batch: Optional[int] = None,
    key: Callable[[dict], str] = source_path_key,
) -> int:
    """Add ``(text, metadata)`` chunks in batches, each retried with backoff.

    A store with its own ``add_chunks`` (FAISS, which saves its whole index
    on every write) gets every chunk in one call, so it is saved once. Other
    stores get ``add_texts`` per ``EMBEDDINGS_BATCH_SIZE`` chunks: one
    embeddings request and one write each. Each batch lands whole or not at all.

    Args:
        store: The source's vector store.
        chunks: The chunks.
        source_id: Stamped on each chunk's metadata as ``source_id``.
        batch: Chunks per write; ``EMBEDDINGS_BATCH_SIZE`` when unset.
        key: Reads a chunk's file path from its metadata. A batch is retried
            only after the chunks at its files' paths that no earlier batch
            returned are deleted: the caller cleared those paths first, so
            they can only be what a failed try wrote.

    Returns:
        How many were added.

    Raises:
        Exception: Whatever adding raised after the retries; batches before it stay added.
    """
    from docsgpt.parser.embedding_pipeline import _resolve_batch_size, sanitize_content
    from docsgpt.utils import strip_null_bytes
    from docsgpt.vectorstore.base import BaseVectorStore

    prepared = []
    for text, meta in chunks:
        meta = strip_null_bytes(dict(meta))
        if source_id:
            meta["source_id"] = str(source_id)
        prepared.append((sanitize_content(text), meta))
    if not prepared:
        return 0
    if not _is_store(store):
        for text, meta in prepared:
            store.add_chunk(text, metadata=meta)
        return len(prepared)
    texts = [text for text, _ in prepared]
    metas = [meta for _, meta in prepared]
    confirmed: Set[str] = set()

    def undo_strays(part_metas: List[dict]) -> Callable[[], None]:
        def undo() -> None:
            found = chunk_ids_by_path(store, {key(meta) for meta in part_metas}, key)
            strays = [cid for ids in found.values() for cid in ids if cid not in confirmed]
            if strays:
                logging.warning(f"Deleting {len(strays)} chunk(s) a failed write may have left, before retrying it")
                if int(store.delete_chunks(strays) or 0) < len(strays):
                    left = chunk_ids_by_path(store, {key(meta) for meta in part_metas}, key)
                    if set(strays) & {cid for ids in left.values() for cid in ids}:
                        # A retry now would add them twice: stop, and let the
                        # pending manifest make the next sync redo these files.
                        raise RuntimeError("Could not delete what a failed write left; not retrying it")

        return undo

    def check(ids: Any, part_texts: List[str], part_metas: List[dict]) -> None:
        # A short write is not retried (some of it may be in); what it left at
        # its paths goes, so the batch is not in at all.
        try:
            _check_added(ids, store.rows_for(part_texts))
        except RuntimeError:
            try:
                undo_strays(part_metas)()
            except Exception:  # noqa: BLE001 - the short write is the error to report
                logging.error("Could not delete what a short write left", exc_info=True)
            raise

    if type(store).add_chunks is not BaseVectorStore.add_chunks:
        check(_with_retries(lambda: store.add_chunks(texts, metas), undo_strays(metas)), texts, metas)
        return len(texts)
    size = max(1, int(batch or _resolve_batch_size()))
    for start in range(0, len(texts), size):
        part_texts, part_metas = texts[start:start + size], metas[start:start + size]
        ids = _with_retries(lambda: store.add_texts(part_texts, metadatas=part_metas), undo_strays(part_metas))
        check(ids, part_texts, part_metas)
        confirmed.update(str(cid) for cid in (ids or []))
    return len(texts)


def _check_added(ids: Any, expected: int) -> None:
    """Raise when a store returns other than one id per row it should have written.

    ``expected`` is :meth:`BaseVectorStore.rows_for`: one per chunk, more on
    a store that writes a long text as several rows. A store that returns no
    list says nothing either way.
    """
    if isinstance(ids, (list, tuple)) and len(ids) != expected:
        raise RuntimeError(f"The vector store added {len(ids)} of {expected} chunks")


def rewrite_chunk_paths(
    store: Any,
    moves: Dict[str, Tuple[List[str], Union[Dict[str, Any], Callable[[Dict[str, Any]], Dict[str, Any]]]]],
) -> int:
    """Point moved files' chunks at their new paths, without embedding them again where the store allows.

    Args:
        store: The source's vector store.
        moves: ``{old path: ([chunk id, ...], metadata changes)}``; ``None`` in the
            changes removes that key. The changes may be a function of each
            chunk's current metadata that returns them.

    Returns:
        How many chunks were rewritten.

    Raises:
        RuntimeError: Fewer chunks were rewritten than asked for; their paths are wrong.
    """
    wanted = {cid: changes for ids, changes in moves.values() for cid in ids}
    if not wanted:
        return 0
    updates: Dict[str, Tuple[str, dict]] = {}
    for chunk in _list_chunks(store):
        cid = _chunk_id(chunk)
        if cid not in wanted:
            continue
        meta = dict(_metadata_of(chunk))
        changes = wanted[cid]
        if callable(changes):
            changes = changes(dict(meta))
        for k, v in changes.items():
            if v is None:
                meta.pop(k, None)
            else:
                meta[k] = v
        text = chunk.get("text") if isinstance(chunk, dict) else getattr(chunk, "text", "")
        updates[cid] = (text or "", meta)
    count = _write_metadata(store, updates)
    if count < len(wanted):
        raise RuntimeError(f"Rewrote the paths of {count} of {len(wanted)} moved chunks")
    return count


def _write_metadata(store: Any, updates: Dict[str, Tuple[str, dict]]) -> int:
    """Write ``{chunk id: (text, complete metadata)}``, with the store's own rewrite where it has one.

    A real store goes through ``update_chunks_metadata``: no embedding on a
    store with the ``metadata_rewrite`` capability, the base class's fallback
    (which embeds each chunk again) on the others.
    """
    rewrite = getattr(store, "update_chunks_metadata", None)
    if _is_store(store) and callable(rewrite):
        return int(rewrite({cid: meta for cid, (_, meta) in updates.items()}) or 0)
    count = 0
    for cid, (text, meta) in updates.items():
        store.update_chunk(cid, text, meta)
        count += 1
    return count


def rewrite_chunks_metadata(store: Any, updates: Dict[str, dict]) -> int:
    """Replace the metadata of the given chunks, keeping their text and, where the store allows, their vectors.

    Args:
        store: The source's vector store.
        updates: ``{chunk id: complete new metadata}`` (:func:`metadata_updates`).

    Returns:
        How many chunks were rewritten.

    Raises:
        RuntimeError: Fewer chunks were rewritten than asked for.
    """
    if not updates:
        return 0
    if _is_store(store):
        count = _write_metadata(store, {cid: ("", meta) for cid, meta in updates.items()})
    else:
        texts = {_chunk_id(chunk): _chunk_text(chunk) for chunk in _list_chunks(store)}
        count = _write_metadata(
            store, {cid: (texts[cid], meta) for cid, meta in updates.items() if cid in texts},
        )
    if count < len(updates):
        raise RuntimeError(f"Rewrote the metadata of {count} of {len(updates)} chunks")
    return count
