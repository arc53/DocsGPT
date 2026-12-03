"""What a connector listing leaves out before anything is downloaded.

Every connector applies one filter while it lists a selection: code and cache
folders (``INGEST_EXCLUDE_DIRS``) are not walked into, and media, archives,
binaries (``INGEST_EXCLUDE_TYPES``) and files over ``INGEST_MAX_FILE_BYTES``
are left out of the listing. What is left out is never downloaded, and never
reaches the source's manifest or its failed files, so no sync retries it. It
is counted by reason instead, and the ingest reports the counts.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Iterable, Optional

from docsgpt.core.settings import settings

#: A folder whose name is in ``INGEST_EXCLUDE_DIRS``; counted once per folder, its files unseen.
EXCLUDED_DIR = "excluded_dir"
#: A file whose MIME type or extension is in ``INGEST_EXCLUDE_TYPES``.
EXCLUDED_TYPE = "excluded_type"
#: A file listed as larger than ``INGEST_MAX_FILE_BYTES``.
FILE_TOO_BIG = "file_too_big"

SKIP_REASONS = (EXCLUDED_DIR, EXCLUDED_TYPE, FILE_TOO_BIG)


def listed_size(size: Any) -> Optional[int]:
    """A provider's listed size as ``FileEntry.size`` holds it: whole bytes, or ``None`` when unknown.

    Args:
        size: The provider's value (Drive sends a string, Graph a number).
    """
    if size is None or isinstance(size, bool):
        return None
    try:
        return int(size)
    except (TypeError, ValueError):
        return None


class ListingFilter:
    """Decides what one listing skips, and counts each skip by its reason.

    One instance serves one walk of a selection: its counts are that walk's.

    Attributes:
        skipped: ``{reason: count}`` for what this filter has skipped so far.
    """

    def __init__(
        self,
        exclude_dirs: Iterable[str] = (),
        exclude_types: Iterable[str] = (),
        max_file_bytes: int = 0,
    ) -> None:
        """Build a filter.

        Args:
            exclude_dirs: Folder names to prune, matched exactly.
            exclude_types: MIME families (``video/*``), MIME types (``application/zip``)
                and extensions (``.exe`` or ``exe``), matched without regard to case.
            max_file_bytes: Largest listed size to keep; ``0`` keeps any size.
        """
        self._dirs = frozenset(str(name) for name in exclude_dirs if str(name))
        families = []
        types = set()
        extensions = set()
        for raw in exclude_types:
            entry = str(raw).strip().lower()
            if not entry:
                continue
            if "/" in entry:
                if entry.endswith("/*"):
                    families.append(entry[:-1])
                else:
                    types.add(entry)
            else:
                extensions.add(entry if entry.startswith(".") else f".{entry}")
        self._mime_families = tuple(families)
        self._mime_types = frozenset(types)
        self._extensions = frozenset(extensions)
        self._max_file_bytes = max(0, int(max_file_bytes or 0))
        self.skipped: Dict[str, int] = {}

    @classmethod
    def from_settings(cls) -> "ListingFilter":
        """A filter with the deployment's ``INGEST_EXCLUDE_*`` and ``INGEST_MAX_FILE_BYTES`` settings."""
        return cls(
            exclude_dirs=settings.INGEST_EXCLUDE_DIRS,
            exclude_types=settings.INGEST_EXCLUDE_TYPES,
            max_file_bytes=settings.INGEST_MAX_FILE_BYTES,
        )

    def prunes_dir(self, name: Optional[str]) -> bool:
        """Whether a folder found inside a selection is left unread; counts it when it is.

        Args:
            name: The folder's own name (one path segment), as the provider lists it.

        Returns:
            True when the walk must not list the folder's contents.
        """
        if name is not None and str(name) in self._dirs:
            self._count(EXCLUDED_DIR)
            return True
        return False

    def skip_reason(self, name: Optional[str], mime_type: Optional[str] = None, size: Any = None) -> Optional[str]:
        """Why a listed file is left out, without counting it.

        Args:
            name: The file's name, for its extension.
            mime_type: The MIME type the provider lists, if any.
            size: The size the provider lists, in bytes; ``None`` (or unreadable)
                is never skipped by size.

        Returns:
            ``excluded_type``, ``file_too_big`` or ``None`` when the file is kept.
        """
        mime = str(mime_type).strip().lower() if mime_type else ""
        if mime and (mime in self._mime_types or mime.startswith(self._mime_families)):
            return EXCLUDED_TYPE
        if self._extensions and os.path.splitext(str(name or ""))[1].lower() in self._extensions:
            return EXCLUDED_TYPE
        listed = listed_size(size)
        if self._max_file_bytes and listed is not None and listed > self._max_file_bytes:
            return FILE_TOO_BIG
        return None

    def skips_file(self, name: Optional[str], mime_type: Optional[str] = None, size: Any = None) -> bool:
        """Whether a listed file is left out; counts it by reason when it is.

        Args:
            name: The file's name.
            mime_type: The MIME type the provider lists, if any.
            size: The size the provider lists, in bytes, if any.
        """
        reason = self.skip_reason(name, mime_type, size)
        if reason is None:
            return False
        self._count(reason)
        return True

    def counts(self) -> Dict[str, int]:
        """A copy of ``{reason: count}`` for what was skipped; empty when nothing was."""
        return dict(self.skipped)

    @property
    def total(self) -> int:
        """Everything skipped so far: files, and each pruned folder once."""
        return sum(self.skipped.values())

    def _count(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


def skip_counts(raw: Any) -> Dict[str, int]:
    """The filter's ``{reason: count}`` out of a listing or a download summary, cleaned for reporting.

    Args:
        raw: ``SelectionListing.skipped`` or a download summary's ``skipped``; anything else reads as none.

    Returns:
        The known reasons with a count above zero, in a fixed order.
    """
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, int] = {}
    for reason in SKIP_REASONS:
        try:
            count = int(raw.get(reason) or 0)
        except (TypeError, ValueError):
            continue
        if count > 0:
            out[reason] = count
    return out
