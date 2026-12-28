"""S3 skips and the indexed copies a sync must preserve.

A manifest's files describe the live index. Its separate skipped list describes
objects in the bucket, including keys that never had an indexed copy. Only the
intersection is potentially stale.

A policy skip (size, type) keeps the older copy. An object read whole with no
text to index (``incremental.UNREADABLE_REASONS``) keeps none: its old chunks go.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import Connection

from docsgpt.parser import incremental
from docsgpt.parser.connectors.listing_filter import EXCLUDED_TYPE
from docsgpt.parser.file.constants import SUPPORTED_SOURCE_IMAGE_EXTENSIONS
from docsgpt.parser.file.tesseract import LanguageWarning, public_warning, summarize_warnings
from docsgpt.parser.incremental import SkippedFile
from docsgpt.parser.tokenization import count_tokens_windowed
from docsgpt.storage.db.repositories.source_documents import SourceDocumentsRepository
from docsgpt.storage.db.repositories.sources import SourcesRepository
from docsgpt.storage.db.source_record import SourceOperationalState


def keeps_copy(skipped: Mapping[str, SkippedFile]) -> set[str]:
    """The skipped keys whose older indexed copy stays: the new revision was never read."""
    return {path for path, record in skipped.items() if record.reason not in incremental.UNREADABLE_REASONS}


def _previous_files(conn: Connection, row: dict) -> dict | None:
    """Recover indexed paths from the catalog if a legacy source lacks both a manifest and a tree.

    Bare paths can establish that a copy needs protection. They cannot
    vouch for the integrity of a read or authorize an incremental sync.
    """
    source_id = str(row["id"])
    previous = incremental._manifest_object(SourcesRepository(conn).get_remote_files(source_id)) or {}
    if not previous and not incremental.structure_files(row.get("directory_structure")):
        records = SourceDocumentsRepository(conn).list_for_source(source_id)
        previous = {"files": {record["path"]: {} for record in records if record.get("path")}}
        if not previous["files"] and row.get("chunk_count") != 0:
            # No inventory, and no evidence that the old index was empty either.
            return None
    return previous


def previous_manifest(conn: Connection, row: dict, loader: Any) -> dict:
    """Require an inventory when a rebuild could discard unexamined or excluded objects."""
    previous = _previous_files(conn, row)
    if previous is not None:
        return previous
    skipped = keeps_copy(skipped_revisions(loader))
    if skipped or getattr(loader, "listing_complete", None) is False:
        reason = f"Skipped {min(skipped)}." if skipped else "The bucket listing was incomplete."
        raise RuntimeError(
            f"{reason} Cannot verify which S3 files were indexed. Restore the source's file records "
            "or retry with a complete listing and no skipped files."
        )
    return {}


def missing_records(loader: Any, tree: Any, indexed: Mapping[str, dict]) -> bool:
    """Require a verified rebuild if a skipped or unreached tree entry has no indexed record."""
    cut = getattr(loader, "listing_complete", None) is False
    skipped = getattr(loader, "skipped", None) or {}
    if not cut and not skipped:
        return False
    missing = incremental.structure_files(tree).keys() - indexed.keys()
    return bool(missing and (cut or missing.intersection(skipped)))


def skipped_revisions(loader: Any, previous: Any = None) -> dict[str, SkippedFile]:
    """Keep a previous skip until the key is read, skipped again or confirmed gone.

    A failed read or an incomplete listing says nothing about eligibility. In
    particular, a skipped key outside the listing may never have been indexed.
    An image this load tried to read is the exception: it is no longer skipped
    for its type or for OCR being off, and the failed read is reported by itself.
    """
    current = getattr(loader, "skipped", None)
    skipped = dict(current) if isinstance(current, dict) else {}
    for path, record in incremental.stored_skipped_files(previous).items():
        tried = path in loader.fetch_failed or path in loader.ocr_refused
        if tried and _image_not_read(record):
            continue
        if tried or (not loader.listing_complete and path not in loader.listed):
            skipped.setdefault(path, record)
    return skipped


def _image_not_read(record: SkippedFile) -> bool:
    """Whether a skip says only that images were not read: OCR was off, or S3 images were not supported yet."""
    return record.reason == incremental.IMAGE_OCR_OFF or (
        record.reason == EXCLUDED_TYPE and record.path.lower().endswith(SUPPORTED_SOURCE_IMAGE_EXTENSIONS)
    )


def without_failed_validators(files: Mapping[str, dict], loader: Any) -> dict[str, dict]:
    """The indexed files' records, less the fetch validators of the objects this load tried and could not read.

    An object is read only when its validators did not vouch for it. An unchanged one (an image left out
    while OCR was off) would match them at the next sync, which would then keep the older copy without the
    read it still needs, and call the failure over.
    """
    failed = {*loader.fetch_failed, *loader.ocr_refused}
    return {
        path: {key: value for key, value in record.items() if key != "fetch"} if path in failed else record
        for path, record in files.items()
    }


def reported(skipped: Mapping[str, SkippedFile]) -> dict[str, SkippedFile]:
    """The skips to tell a user about: an empty file has nothing to index, so the source misses nothing."""
    return {path: record for path, record in skipped.items() if record.reason != incremental.EMPTY}


def report(skipped: Mapping[str, SkippedFile], indexed: Iterable[str]) -> dict[str, Any]:
    """Return event counts and a compact source status, keeping the names in the manifest."""
    skipped = reported(skipped)
    if not skipped:
        return {}
    return {
        "skipped": dict(Counter(record.reason for record in skipped.values())),
        "s3_skipped": {"files": len(skipped), "retained": len(skipped.keys() & set(indexed))},
    }


def manifest_report(manifest: dict[str, Any]) -> dict[str, Any]:
    """Summarize the policy exclusions stored alongside the indexed revisions."""
    return report(incremental.stored_skipped_files(manifest), manifest.get("files") or {})


def stored_language_warning(value: Any, indexed: Mapping[str, dict]) -> LanguageWarning:
    """Return public pack codes and current object keys for an unchanged listing."""
    issues = public_warning(value)
    if not issues or not isinstance(value.get("files"), list):
        return {}
    paths = [path for path in value["files"] if isinstance(path, str) and path in indexed]
    return {**issues, "files": paths} if paths else {}


def language_warning(
    current: Mapping[str, LanguageWarning], retained: Iterable[tuple[str | None, Any]],
) -> LanguageWarning:
    """Combine this read's pack issues with the parse records of copies still in the index.

    The previous source summary has lost which pack belongs to which file.
    Rebuild it by path so a deletion or repair drops just that file's packs.
    A failed read of a replacement can report a different missing pack too.

    Args:
        current: Issues by key from this read, including scans with no text.
        retained: Key and catalog parse record of each copy kept without a fresh parse.
    """
    by_file = dict(current)
    for path, record in retained:
        ocr = record.get("ocr") if isinstance(record, dict) else None
        issue = public_warning(ocr.get("language_warning")) if isinstance(ocr, dict) else {}
        if path and issue:
            prior = public_warning(by_file.get(path))
            by_file[path] = {key: [*prior.get(key, []), *issue.get(key, [])] for key in prior.keys() | issue.keys()}
    return summarize_warnings(dict(sorted(by_file.items())))


def retained_parses(conn: Connection, source_id: str, paths: set[str]) -> Iterable[tuple[str, Any]]:
    """Yield the catalog parses of retained keys that may still have an OCR warning."""
    if not paths:
        return
    repo = SourceDocumentsRepository(conn)
    rows = repo.rows_at_path(source_id, next(iter(paths))) if len(paths) == 1 else repo.list_for_source(source_id)
    for row in rows:
        if row.get("path") in paths:
            yield row["path"], row.get("parse")


def record_unread_languages(manifest: dict, loader: Any) -> None:
    """Keep pack issues for failed reads separately from the indexed copies' catalog parses.

    These reads produced no text, so there is no new catalog row for an
    explicit removal of another file to recover their pack codes from.
    """
    issues = getattr(loader, "ocr_language_warnings", None)
    if not isinstance(issues, dict):
        return
    unread = {path: public_warning(issue) for path, issue in issues.items() if path in loader.fetch_failed}
    if unread:
        manifest["unread_ocr_languages"] = unread


def forget_language_warning(conn: Connection, source_id: str, path: str, manifest: dict, metadata: dict) -> None:
    """Remove just the confirmed copy's OCR warning, preserving issues on other keys."""
    unread = manifest.get("unread_ocr_languages")
    if not isinstance(unread, dict):
        unread = {}
    unread.pop(path, None)
    if not unread:
        manifest.pop("unread_ocr_languages", None)
    previous = metadata.get("ocr_language_warning")
    files = previous.get("files") if isinstance(previous, dict) else None
    if not isinstance(files, list) or path not in files:
        return
    remaining = {name for name in files if isinstance(name, str) and name != path}
    updated = language_warning(unread, retained_parses(conn, source_id, remaining))
    if updated:
        metadata["ocr_language_warning"] = updated
    else:
        metadata.pop("ocr_language_warning", None)


def warning_fields(row: dict, manifest: dict) -> dict:
    """Patch the source list's counts with the manifest, preserving other operational metadata."""
    metadata = SourceOperationalState.parse(row.get("metadata")).as_dict()
    summary = manifest_report(manifest).get("s3_skipped")
    if summary == metadata.get("s3_skipped"):
        return {}
    metadata.pop("s3_skipped", None)
    if summary:
        metadata["s3_skipped"] = summary
    return {"metadata": metadata}


def interrupted_manifest(previous: Any, tree: Any, skipped: dict[str, SkippedFile]) -> dict[str, Any]:
    """Record observed skips without vouching for a complete sync or discarding the indexed versions.

    A source predating manifests may have only a file tree. Its paths still
    identify retained copies for the warning, but cannot validate a fetch.
    """
    manifest = dict(previous or {})
    manifest.pop("fingerprint", None)
    if "files" not in manifest:
        manifest["files"] = {path: {} for path in incremental.structure_files(tree)}
    observed = {**incremental.stored_skipped_files(previous), **skipped}
    unrecorded = observed.keys() - manifest["files"].keys()
    if unrecorded:
        missing = unrecorded.intersection(incremental.structure_files(tree))
        if missing:
            manifest.pop("format", None)
            manifest["files"] = {**manifest["files"], **{path: {} for path in missing}}
    manifest["skipped"] = [observed[path].to_dict() for path in sorted(observed)]
    return manifest


def record_interruption(conn: Connection, source_id: str, user: str, skipped: dict[str, SkippedFile]) -> None:
    """Keep the warning when a sync fails before it can store its final manifest."""
    repo = SourcesRepository(conn)
    row = repo.get_for_update(source_id, user)
    if row and row.get("type") == "s3":
        previous = _previous_files(conn, row)
        if previous is None:
            # Don't assert that every skip is new when we can't identify the indexed files.
            return
        manifest = interrupted_manifest(previous, row.get("directory_structure"), skipped)
        repo.update(source_id, user, {"remote_files": manifest, **warning_fields(row, manifest)})


def deletions_only(previous: Any, tree: Any, loader: Any) -> dict[str, dict] | None:
    """Supply just the paths to remove if a rebuild would embed an empty batch.

    Only a complete listing and no read failures can establish that every
    previously indexed file is gone or no longer holds text. Leave rebuilds with anything to carry
    to the usual verification and embedding path.
    """
    if getattr(loader, "listing_complete", None) is not True or loader.fetch_failed or loader.ocr_refused:
        return None
    if (previous or {}).get("kind") == incremental.REBUILD_CARRY_KIND:
        return None
    indexed = set(incremental.structure_files(tree)) | set((previous or {}).get("files") or {})
    unreadable = loader.skipped.keys() - keeps_copy(loader.skipped)
    if indexed & (set(loader.listed) - loader.gone - unreadable):
        return None
    return {path: {} for path in indexed}


def verify_preserved(
    keep: Iterable[str], chunks: Mapping[str, list[Any]], manifest: Any, tree: Any,
) -> dict[str, int]:
    """Verify that each file to carry is readable and complete, then count its actual tokens.

    Compare the text hash with the indexed one. Older sources may have only
    the tree's summed byte count for the chunks. Missing or partial reads
    must stop the sync before it writes to the live store.

    Returns:
        The token count of each preserved file.

    Raises:
        RuntimeError: A file's previous chunks cannot be verified.
    """
    files = (manifest or {}).get("files") or {}
    leaves = incremental.structure_files(tree)
    totals = {}
    for path in keep:
        held = chunks.get(path) or []
        texts = [str((c.get("text") if isinstance(c, dict) else getattr(c, "text", "")) or "") for c in held]
        expected = (files.get(path) or {}).get("text_sha")
        size = (leaves.get(path) or {}).get("size_bytes")
        if expected:
            complete = incremental.file_hashes(texts, [{}] * len(texts))["text_sha"] == expected
        else:
            complete = size is not None and sum(len(text.encode()) for text in texts) == size
        if not complete or not any(text.strip() for text in texts):
            raise RuntimeError(f"Cannot preserve the indexed copy of {path}. Check the vector store and retry.")
        totals[path] = sum(count_tokens_windowed(text) for text in texts)
    return totals
