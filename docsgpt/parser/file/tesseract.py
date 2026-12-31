"""Tesseract language selection shared by native OCR and Docling."""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

# --list-langs includes corrupt files. Reading a tiny white PGM makes
# Tesseract initialise the model, without sending any document to the probe.
_PROBE = b"P5\n32 32\n255\n" + b"\xff" * 1024
_CODE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*(?:/[A-Za-z0-9_][A-Za-z0-9_-]*)?")
LANGUAGE_ERROR = re.compile(r"Error opening data file|Failed loading language|couldn't load any languages", re.I)
LanguageWarning = dict[str, list[str]]


def requested_languages(languages: Sequence[str] | None = None) -> tuple[str, ...]:
    """Resolve an explicit selection or OCR_LANGS, keeping the requested order."""
    from docsgpt.core.settings import settings

    values = [settings.OCR_LANGS] if languages is None else languages
    codes = (part.strip() for value in values if value for part in value.split("+"))
    return tuple(dict.fromkeys(code for code in codes if code))


def public_warning(value: Any) -> LanguageWarning:
    """Allow only language codes from a stored warning into public responses and prompts."""
    warning: LanguageWarning = {}
    if isinstance(value, dict):
        for key in ("unavailable", "unverified"):
            raw = value.get(key)
            if isinstance(raw, list):
                codes = [code for code in raw if isinstance(code, str) and _CODE.fullmatch(code)]
                if codes:
                    warning[key] = list(dict.fromkeys(codes))
    return warning


def summarize_warnings(by_file: Mapping[str, LanguageWarning]) -> LanguageWarning:
    """Name the affected files and packs once in an upload's completion event."""
    result: LanguageWarning = {}
    for name, raw in by_file.items():
        warning = public_warning(raw)
        if warning:
            result.setdefault("files", []).append(name)
            for key, codes in warning.items():
                result[key] = list(dict.fromkeys([*result.get(key, []), *codes]))
    return result


def warning_text(warning: LanguageWarning) -> str:
    """Describe a partial installation without exposing subprocess output or paths."""
    reasons = []
    if warning.get("unavailable"):
        reasons.append(f"Tesseract could not load {', '.join(warning['unavailable'])}.")
    if warning.get("unverified"):
        reasons.append(f"Could not verify Tesseract for {', '.join(warning['unverified'])}.")
    return " ".join(
        [
            *reasons,
            "Install or repair Tesseract and these language packs on the worker "
            "(Docker builds use INSTALL_TESSERACT=true and TESSERACT_LANGS), then retry.",
        ]
    )


@dataclass(frozen=True)
class LanguageSelection:
    """The requested packs that loaded and any problems to report for this file."""

    usable: tuple[str, ...]
    warning: LanguageWarning

    def after_load_error(self, stderr: str) -> LanguageSelection:
        """Record a pack lost between verification and a real OCR call, even on exit 0."""
        _load_pack.cache_clear()
        failures = [lang for lang in self.usable if f"'{lang}'" in stderr or f"/{lang}.traineddata" in stderr]
        warning = dict(self.warning)
        if failures:
            warning["unavailable"] = [*warning.get("unavailable", []), *failures]
        else:
            # A build with unfamiliar diagnostics: no evidence which pack
            # failed. Keep the output, but don't certify any of the packs.
            warning["unverified"] = list(dict.fromkeys([*warning.get("unverified", []), *self.usable]))
        return LanguageSelection(tuple(lang for lang in self.usable if lang not in failures), warning)


class _PackUnavailable(Exception):
    """Tesseract explicitly reported a model loading error."""


@functools.lru_cache(maxsize=128)
def _load_pack(binary: str, lang: str, prefix: str | None, modified: int | None) -> None:
    """Cache only successful loads, by binary, pack and effective tessdata installation.

    Raises:
        _PackUnavailable: The model failed to load.
        OSError, subprocess.SubprocessError: The installation could not be verified.
    """
    result = subprocess.run(
        [binary, "stdin", "stdout", "-l", lang, "--psm", "6"],
        input=_PROBE,
        capture_output=True,
        timeout=10,
        check=False,
    )
    if LANGUAGE_ERROR.search(result.stderr.decode("utf-8", "replace")):
        raise _PackUnavailable
    result.check_returncode()


def check_languages(languages: Sequence[str] | None = None) -> LanguageSelection:
    """Check requested packs individually so one failure cannot hide the others.

    A timeout or missing executable is distinct from evidence of a bad pack.
    Neither failure is cached, so repairing the installation takes effect on
    the next file in the same worker.
    """
    binary = shutil.which("tesseract")
    prefix = os.environ.get("TESSDATA_PREFIX")
    usable: list[str] = []
    warning: LanguageWarning = {}
    for code in requested_languages(languages) or ("",):
        if not _CODE.fullmatch(code):
            # Never pass an invalid option/path or expose it in a public warning.
            if "OCR_LANGS" not in warning.setdefault("unverified", []):
                warning["unverified"].append("OCR_LANGS")
            continue
        if not binary:
            warning.setdefault("unverified", []).append(code)
            continue
        modified = None
        if prefix:
            try:
                modified = (Path(prefix) / f"{code}.traineddata").stat().st_ctime_ns
            except OSError:
                pass  # The binary decides whether it can resolve the pack.
        try:
            _load_pack(binary, code, prefix, modified)
        except _PackUnavailable:
            warning.setdefault("unavailable", []).append(code)
        except (OSError, subprocess.SubprocessError):
            warning.setdefault("unverified", []).append(code)
        else:
            usable.append(code)
    return LanguageSelection(tuple(usable), warning)
