"""A document's own properties: title, author, created and modified dates (EPUB, Office, OpenDocument).

Read straight from the package's metadata part, whatever engine reads the
text: ``docProps/core.xml`` (Word, Excel, PowerPoint), ``meta.xml``
(OpenDocument) and the OPF package document (EPUB). The title goes to the
document's title (chunks and catalog row); author and dates go only to the
catalog row (``author``, ``origin_created_at``, ``origin_modified_at``).
"""

from __future__ import annotations

import datetime
import logging
import posixpath
import zipfile
from pathlib import Path
from typing import Dict, Optional

import defusedxml.ElementTree as ET

logger = logging.getLogger(__name__)

OOXML_SUFFIXES = frozenset({".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm", ".ppsx", ".ppsm"})
ODF_SUFFIXES = frozenset({".odt", ".ods", ".odp"})
EPUB_SUFFIXES = frozenset({".epub"})

#: Metadata parts larger than this are not read (a real one is a few KB).
_MAX_PART_BYTES = 1024 * 1024

_DC = "{http://purl.org/dc/elements/1.1/}"
_DCTERMS = "{http://purl.org/dc/terms/}"
_ODF_META = "{urn:oasis:names:tc:opendocument:xmlns:meta:1.0}"
_ODF_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_OPF = "{http://www.idpf.org/2007/opf}"
_CONTAINER = "{urn:oasis:names:tc:opendocument:xmlns:container}"


def _read_part(archive: zipfile.ZipFile, name: str) -> Optional[bytes]:
    try:
        info = archive.getinfo(name)
    except KeyError:
        return None
    if info.file_size > _MAX_PART_BYTES:
        return None
    return archive.read(info)


def _text(element) -> Optional[str]:
    if element is None or element.text is None:
        return None
    value = " ".join(element.text.split())
    return value or None


def _iso(value: Optional[str]) -> Optional[str]:
    """An ISO 8601 timestamp, UTC when it names no zone; None when it is no date."""
    parsed = parse_timestamp(value)
    return parsed.isoformat() if parsed else None


def parse_timestamp(value: Optional[str]) -> Optional[datetime.datetime]:
    """A property's date as an aware datetime (naive ones are UTC); None when it is not a date.

    The whole value must be an ISO 8601 date or timestamp: a timestamp with an
    impossible time is no date, rather than its day at midnight.
    """
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def _clean(found: Dict[str, Optional[str]]) -> Dict[str, str]:
    return {key: value for key, value in found.items() if value}


#: Values python-docx, python-pptx and openpyxl write into every file they make
#: unless the program sets its own (their default templates and core-properties
#: parts): the library's name as author, a fixed template date, a stock title.
#: Such a value says nothing about the document, so it is left out.
_GENERATOR_PLACEHOLDERS = {
    "title": frozenset({"Word Document", "PowerPoint Presentation"}),
    "author": frozenset({"python-docx", "openpyxl"}),
    "created": frozenset({
        "2013-12-23T23:15:00+00:00", "2013-01-27T09:14:16+00:00",
    }),
    "modified": frozenset({
        "2013-12-23T23:15:00+00:00", "2013-01-27T09:15:58+00:00",
    }),
}


def _ooxml(archive: zipfile.ZipFile) -> Dict[str, str]:
    raw = _read_part(archive, "docProps/core.xml")
    if raw is None:
        return {}
    root = ET.fromstring(raw)
    found = _clean({
        "title": _text(root.find(f"{_DC}title")),
        "author": _text(root.find(f"{_DC}creator")),
        "created": _iso(_text(root.find(f"{_DCTERMS}created"))),
        "modified": _iso(_text(root.find(f"{_DCTERMS}modified"))),
    })
    return {key: value for key, value in found.items() if value not in _GENERATOR_PLACEHOLDERS[key]}


def _odf(archive: zipfile.ZipFile) -> Dict[str, str]:
    raw = _read_part(archive, "meta.xml")
    if raw is None:
        return {}
    meta = ET.fromstring(raw).find(f"{_ODF_OFFICE}meta")
    if meta is None:
        return {}
    return _clean({
        "title": _text(meta.find(f"{_DC}title")),
        "author": _text(meta.find(f"{_ODF_META}initial-creator")) or _text(meta.find(f"{_DC}creator")),
        "created": _iso(_text(meta.find(f"{_ODF_META}creation-date"))),
        "modified": _iso(_text(meta.find(f"{_DC}date"))),
    })


def _epub(archive: zipfile.ZipFile) -> Dict[str, str]:
    container = _read_part(archive, "META-INF/container.xml")
    if container is None:
        return {}
    rootfile = ET.fromstring(container).find(f".//{_CONTAINER}rootfile")
    opf_path = rootfile.get("full-path") if rootfile is not None else None
    raw = _read_part(archive, posixpath.normpath(opf_path)) if opf_path else None
    if raw is None:
        return {}
    metadata = ET.fromstring(raw).find(f"{_OPF}metadata")
    if metadata is None:
        return {}
    modified = None
    for meta in metadata.findall(f"{_OPF}meta"):
        if meta.get("property") == "dcterms:modified":
            modified = _iso(_text(meta))
    created = None
    for date in metadata.findall(f"{_DC}date"):
        event = date.get(f"{_OPF}event")
        if event in (None, "publication", "creation"):
            created = created or _iso(_text(date))
    return _clean({
        "title": _text(metadata.find(f"{_DC}title")),
        "author": _text(metadata.find(f"{_DC}creator")),
        "created": created,
        "modified": modified,
    })


def document_properties(path: Path) -> Dict[str, str]:
    """A document's own title, author and dates, as strings (dates ISO 8601).

    Args:
        path: The file; only EPUB, Office Open XML and OpenDocument files are read.

    Returns:
        ``{"title", "author", "created", "modified"}``, each present only when
        the file names it; ``{}`` for any other format or a file that can't be read.
    """
    suffix = Path(path).suffix.lower()
    if suffix in OOXML_SUFFIXES:
        read = _ooxml
    elif suffix in ODF_SUFFIXES:
        read = _odf
    elif suffix in EPUB_SUFFIXES:
        read = _epub
    else:
        return {}
    try:
        with zipfile.ZipFile(path) as archive:
            return read(archive)
    except Exception:  # noqa: BLE001 - properties are a nicety; the parse decides whether the file is good
        logger.debug("Could not read the document properties of %s", Path(path).name, exc_info=True)
        return {}
