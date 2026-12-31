#!/usr/bin/env python3
"""office-convert: convert an office document with headless LibreOffice.

Installed as /usr/local/bin/office-convert in the sandbox image::

    office-convert report.docx                    # -> ./report.pdf
    office-convert inputs/data.xlsx --to pdf --outdir out
    office-convert slides.pptx --to png           # first slide as an image

Each call runs soffice with its own throwaway profile. Two soffice processes
sharing one profile make the second exit 0 having written nothing, which code
in a sandbox session easily hits. The helper exits non-zero with a message
when no output file appears, prints the output path on success, and stops
soffice (and the soffice.bin it forks) after --timeout seconds.

LibreOffice draws the negative bars of many PowerPoint and Excel charts upward
and without their minus sign. To pdf, png and html, a file with such a chart is
converted from a corrected temporary copy (see _keep_negative_bars_down). The
input is never changed.

Exit codes: 0 converted, 1 conversion failed, 2 bad arguments or input,
124 timed out, 127 LibreOffice not installed.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

# --to value -> soffice --convert-to argument. The explicit filters pick the
# OOXML export whatever the source format is; txt is written as UTF-8.
FORMATS = {
    "pdf": "pdf",
    "docx": "docx:MS Word 2007 XML",
    "xlsx": "xlsx:Calc MS Excel 2007 XML",
    "pptx": "pptx:Impress MS PowerPoint 2007 XML",
    "odt": "odt",
    "ods": "ods",
    "odp": "odp",
    "png": "png",
    "html": "html",
    "txt": "txt:Text (encoded):UTF8",
    "csv": "csv",
}

# Below the sandbox's 60 s per-call cap, so the caller sees this helper's
# message rather than a killed run.
DEFAULT_TIMEOUT = 45.0

_STDERR_TAIL = 1500

# Formats where LibreOffice draws the charts. The others keep the values, and
# links relative to the document would break when converted from a copy.
_DRAWN_FORMATS = ("pdf", "png", "html")


def _positive_float(value: str) -> float:
    """argparse type for a timeout: a number above zero."""
    try:
        parsed = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return parsed


def parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        prog="office-convert",
        description="Convert a document with headless LibreOffice and print the output path.",
    )
    parser.add_argument("input", help="document to convert (docx, doc, odt, rtf, xlsx, csv, pptx, html, ...)")
    parser.add_argument("--to", choices=sorted(FORMATS), default="pdf", help="output format (default: pdf)")
    parser.add_argument("--outdir", default=".", help="directory for the output file (default: current directory)")
    parser.add_argument(
        "--timeout", type=_positive_float, default=DEFAULT_TIMEOUT, help="seconds before giving up (default: 45)"
    )
    return parser.parse_args(argv)


def find_soffice() -> Optional[str]:
    """Return the LibreOffice executable on PATH, or None."""
    return shutil.which("soffice") or shutil.which("libreoffice")


def run(cmd: List[str], timeout: float) -> subprocess.CompletedProcess:
    """Run ``cmd`` in its own process group, killing the whole group on timeout.

    Args:
        cmd: The command.
        timeout: Seconds to wait.

    Returns:
        The finished process with captured text output.

    Raises:
        subprocess.TimeoutExpired: When the command outlives ``timeout``.
    """
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # The group may already be gone if soffice exited at the deadline.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def build_command(soffice: str, source: Path, fmt: str, outdir: Path, profile: Path) -> List[str]:
    """Return the soffice command converting ``source`` into ``outdir``.

    Args:
        soffice: LibreOffice executable.
        source: Absolute input path.
        fmt: A key of ``FORMATS``.
        outdir: Absolute output directory.
        profile: Empty directory for this call's LibreOffice profile.

    Returns:
        The argument list.
    """
    return [
        soffice,
        f"-env:UserInstallation={profile.as_uri()}",
        "--headless",
        "--norestore",
        "--nolockcheck",
        "--convert-to",
        FORMATS[fmt],
        "--outdir",
        str(outdir),
        str(source),
    ]


def _keep_negative_bars_down(xml: bytes) -> Optional[bytes]:
    """Turn "invert if negative" off in the bar charts of one chart part.

    The setting only recolours negative bars, but in PowerPoint and Excel files
    LibreOffice (25.2 and 26.8) drops their minus sign when it is on, and takes
    a missing one as on. python-pptx and openpyxl leave it out. A point with
    formatting of its own has its own setting, so it is set along with its series.

    Args:
        xml: The chart part.

    Returns:
        The corrected part, or None when it needs no change.
    """
    # Imported here so that a broken lxml costs the correction, not the conversion.
    from lxml import etree

    root = etree.fromstring(xml, etree.XMLParser(resolve_entities=False))
    changed = False
    for chart in root.iter("{*}barChart", "{*}bar3DChart"):
        for series in chart.iterchildren("{*}ser"):
            for node in (series, *series.iterchildren("{*}dPt")):
                setting = node.find("{*}invertIfNegative")
                if setting is None:
                    # Last, not where the schema wants it: only LibreOffice reads this, and it takes any order.
                    setting = etree.SubElement(node, etree.QName(etree.QName(node).namespace, "invertIfNegative"))
                if setting.get("val") not in ("0", "false"):
                    setting.set("val", "0")
                    changed = True
    if not changed:
        return None
    return etree.tostring(root.getroottree(), xml_declaration=True, encoding="UTF-8", standalone=True)


def _absolute_links(xml: bytes, base: str, keep_hyperlinks: bool) -> Optional[bytes]:
    """Make the relative links of one relationships part absolute, so that they work from a copy.

    Args:
        xml: The relationships part.
        base: URL of the document the links are relative to.
        keep_hyperlinks: Leave hyperlinks as they are.

    Returns:
        The changed part, or None when it has no such link.
    """
    from lxml import etree

    root = etree.fromstring(xml, etree.XMLParser(resolve_entities=False))
    changed = False
    for link in root.iter("{*}Relationship"):
        is_hyperlink = link.get("Type", "").endswith("/hyperlink")
        if link.get("TargetMode") != "External" or (is_hyperlink and keep_hyperlinks):
            continue
        target = link.get("Target", "").replace("\\", "/")  # as LibreOffice reads it
        with contextlib.suppress(ValueError):  # a link that is no URL, such as https://[your-company].com
            if not urlsplit(target).scheme:
                link.set("Target", urljoin(base, target))
                changed = True
    if not changed:
        return None
    return etree.tostring(root.getroottree(), xml_declaration=True, encoding="UTF-8", standalone=True)


def correct_charts(source: Path, workdir: Path, fmt: str) -> Path:
    """Return the file LibreOffice should read: ``source``, or a copy with corrected bar charts.

    The correction is best effort: when it fails, ``source`` is converted as it is.
    A workbook that prints its own directory (``&Z``, ``CELL("filename")``) prints that of the copy.

    Args:
        source: Absolute path of the document.
        workdir: Existing directory for the copy, which keeps the name of ``source``.
        fmt: The output format.

    Returns:
        ``source`` when no chart needs a change, else the copy.
    """
    corrected = workdir / source.name
    try:
        # Not zipfile.is_zipfile: it also accepts a PDF or .doc that ends with an embedded workbook.
        with source.open("rb") as document:
            if document.read(4) != b"PK\x03\x04":
                return source
        # Like LibreOffice, take names without the UTF-8 flag for UTF-8 too: the zip command of macOS writes them so.
        with zipfile.ZipFile(source, metadata_encoding="utf-8") as package:
            changes = {}
            for part in package.infolist():
                name = part.filename.lower()
                # LibreOffice draws the charts of a Word document right.
                if "chart" in name and name.endswith(".xml") and not name.startswith("word/"):
                    xml = _keep_negative_bars_down(package.read(part))
                    if xml is not None:
                        changes[part.filename] = xml
            if not changes:
                return source
            for part in package.infolist():
                if part.filename.lower().endswith(".rels"):
                    # To html LibreOffice makes hyperlinks absolute itself, to pdf it keeps them relative.
                    xml = _absolute_links(package.read(part), source.as_uri(), keep_hyperlinks=fmt != "html")
                    if xml is not None:
                        changes[part.filename] = xml
            with zipfile.ZipFile(corrected, "w") as out:
                for part in package.infolist():
                    info = copy.copy(part)
                    info.extra = b""  # may hold the sizes and offset of the original entry (Zip64)
                    with package.open(part) as original, out.open(info, "w") as target:
                        xml = changes.get(part.filename)
                        shutil.copyfileobj(original if xml is None else io.BytesIO(xml), target)
        return corrected
    except Exception as exc:  # noqa: BLE001 - LibreOffice can still convert the original
        corrected.unlink(missing_ok=True)
        print(f"office-convert: could not check the charts, negative bars may point up: {exc}", file=sys.stderr)
        return source


def _mtime(path: Path) -> Optional[int]:
    """Return ``path``'s modification time in ns, or None when it does not exist."""
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def _tail(text: str) -> str:
    """Return the end of a converter's output, enough to show its error."""
    text = (text or "").strip()
    return text[-_STDERR_TAIL:]


def main(argv: Optional[List[str]] = None) -> int:
    """Convert one document; see the module docstring for usage and exit codes.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        The process exit code.
    """
    args = parse_args(argv)
    source = Path(args.input).expanduser().resolve()
    if not source.is_file():
        print(f"office-convert: input not found: {args.input}", file=sys.stderr)
        return 2
    outdir = Path(args.outdir).expanduser().resolve()
    output = outdir / f"{source.stem}.{args.to}"
    if output == source:
        print(
            f"office-convert: converting {source.name} to {args.to} in its own directory would overwrite it; "
            "pass --outdir",
            file=sys.stderr,
        )
        return 2
    soffice = find_soffice()
    if soffice is None:
        print("office-convert: LibreOffice (soffice) is not installed", file=sys.stderr)
        return 127
    outdir.mkdir(parents=True, exist_ok=True)

    before = _mtime(output)
    workdir = Path(tempfile.mkdtemp(prefix="lo-"))
    try:
        profile, copies = workdir / "profile", workdir / "source"
        profile.mkdir()
        copies.mkdir()
        document = correct_charts(source, copies, args.to) if args.to in _DRAWN_FORMATS else source
        try:
            result = run(build_command(soffice, document, args.to, outdir, profile), args.timeout)
        except subprocess.TimeoutExpired:
            print(f"office-convert: LibreOffice timed out after {args.timeout:g}s on {source.name}", file=sys.stderr)
            return 124
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    if result.returncode != 0:
        print(f"office-convert: soffice exited with {result.returncode}", file=sys.stderr)
        detail = _tail(result.stderr) or _tail(result.stdout)
        if detail:
            print(detail, file=sys.stderr)
        return 1
    after = _mtime(output)
    if after is None or after == before or output.stat().st_size == 0:
        print(
            f"office-convert: no output: LibreOffice did not write {output} "
            f"(is {source.name} a document it can open as {args.to}?)",
            file=sys.stderr,
        )
        detail = _tail(result.stderr) or _tail(result.stdout)
        if detail:
            print(detail, file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
