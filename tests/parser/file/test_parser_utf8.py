"""The text parsers must read files as UTF-8, whatever the platform default is."""
import builtins
from pathlib import Path
from typing import Any

import pytest

from docsgpt import utils
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.file.markdown_parser import MarkdownParser
from docsgpt.parser.file.rst_parser import RstParser
from docsgpt.parser.file.tabular_parser import CSVParser, PandasCSVParser

TEXT = "Caf\u00e9 \u2014 \u65e5\u672c\u8a9e \u201csmart quotes\u201d"


class _Enc:
    """Tokenizer stub that treats every character as one token."""

    def encode(self, s: str) -> list[str]:
        """Encode a string into one token per character.

        Args:
            s: The text to encode.

        Returns:
            A list with one entry per character.
        """
        return list(s)

    def encode_ordinary(self, s: str) -> list[str]:
        """Encode a string the same way as ``encode``.

        Args:
            s: The text to encode.

        Returns:
            A list with one entry per character.
        """
        return list(s)


@pytest.fixture(autouse=True)
def _legacy_default_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make open() default to cp1252, as it does on Windows, and stub the tokenizer.

    Args:
        monkeypatch: The pytest monkeypatch fixture.
    """
    monkeypatch.setattr(utils, "get_encoding", lambda: _Enc())
    real_open = builtins.open

    def fake_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        """Open a file, defaulting text mode to cp1252 when no encoding is given.

        Args:
            file: The path or descriptor to open.
            mode: The open mode.
            *args: Extra positional arguments for ``open``.
            **kwargs: Extra keyword arguments for ``open``.

        Returns:
            The opened file object.
        """
        if "b" not in mode and "encoding" not in kwargs and not args[1:2]:
            kwargs["encoding"] = "cp1252"
            kwargs.setdefault("errors", "replace")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)


def _joined(result: str | list[str]) -> str:
    """Join a parser result into one string.

    Args:
        result: A string or a list of strings returned by a parser.

    Returns:
        The result as a single string.
    """
    return " ".join(result) if isinstance(result, list) else result


def test_markdown_parser_reads_utf_8(tmp_path: Path) -> None:
    """MarkdownParser keeps UTF-8 text intact under a cp1252 default."""
    path = tmp_path / "doc.md"
    path.write_text(f"# Title\n\n{TEXT}\n", encoding="utf-8")
    assert TEXT in _joined(MarkdownParser().parse_file(path))


def test_rst_parser_reads_utf_8(tmp_path: Path) -> None:
    """RstParser keeps UTF-8 text intact under a cp1252 default."""
    path = tmp_path / "doc.rst"
    path.write_text(f"Title\n=====\n\n{TEXT}\n", encoding="utf-8")
    assert TEXT in _joined(RstParser().parse_file(path))


def test_csv_parser_reads_utf_8(tmp_path: Path) -> None:
    """CSVParser keeps UTF-8 text intact under a cp1252 default."""
    path = tmp_path / "data.csv"
    path.write_text(f"name,note\nx,{TEXT}\n", encoding="utf-8")
    assert TEXT in _joined(CSVParser().parse_file(path))


def test_plain_text_reads_utf_8(tmp_path: Path) -> None:
    """A .txt file, which has no parser of its own, keeps UTF-8 text intact under a cp1252 default."""
    path = tmp_path / "notes.txt"
    path.write_text(f"{TEXT}\n", encoding="utf-8")
    docs = SimpleDirectoryReader(input_files=[str(path)]).load_data()
    assert TEXT in docs[0].text


_MALFORMED_CASES = [
    pytest.param(".md", b"# Title\n\ncaf\xe9 end\n", MarkdownParser, id="markdown"),
    pytest.param(".rst", b"Title\n=====\n\ncaf\xe9 end\n", RstParser, id="rst"),
    pytest.param(".csv", b"name,note\nx,caf\xe9 end\n", CSVParser, id="csv"),
]


@pytest.mark.parametrize(("suffix", "raw", "parser_cls"), _MALFORMED_CASES)
def test_ignore_drops_malformed_utf_8(
    tmp_path: Path, suffix: str, raw: bytes, parser_cls: type
) -> None:
    """errors="ignore" drops the bytes that are not valid UTF-8 and keeps the rest."""
    path = tmp_path / f"doc{suffix}"
    path.write_bytes(raw)
    text = _joined(parser_cls().parse_file(path, errors="ignore"))
    assert "caf end" in text
    assert "�" not in text


@pytest.mark.parametrize(("suffix", "raw", "parser_cls"), _MALFORMED_CASES)
def test_replace_substitutes_malformed_utf_8(
    tmp_path: Path, suffix: str, raw: bytes, parser_cls: type
) -> None:
    """errors="replace" swaps the bytes that are not valid UTF-8 for U+FFFD."""
    path = tmp_path / f"doc{suffix}"
    path.write_bytes(raw)
    text = _joined(parser_cls().parse_file(path, errors="replace"))
    assert "caf� end" in text


@pytest.mark.parametrize(("suffix", "raw", "parser_cls"), _MALFORMED_CASES)
def test_strict_raises_on_malformed_utf_8(
    tmp_path: Path, suffix: str, raw: bytes, parser_cls: type
) -> None:
    """errors="strict" raises UnicodeDecodeError instead of reading the file."""
    path = tmp_path / f"doc{suffix}"
    path.write_bytes(raw)
    with pytest.raises(UnicodeDecodeError):
        parser_cls().parse_file(path, errors="strict")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
@pytest.mark.parametrize(
    ("name", "source", "expected"),
    [
        pytest.param("notes.txt", f"{TEXT}\r\nend\r\n", f"{TEXT}\nend\n", id="plain-text"),
        pytest.param("doc.md", f"# Title\n\n{TEXT}\n", f"\n\nTitle\n\n{TEXT}\n\n", id="markdown"),
        pytest.param("doc.rst", f"Title\n=====\n\n{TEXT}\n", f"\n\nTitle - Chunk 1\n{TEXT}", id="rst"),
    ],
)
def test_byte_order_mark_picks_the_encoding(
    tmp_path: Path, name: str, source: str, expected: str, encoding: str
) -> None:
    """A file saved with a byte order mark reads like the same file without one."""
    path = tmp_path / name
    path.write_bytes(f"\ufeff{source}".encode(encoding))
    docs = SimpleDirectoryReader(input_files=[str(path)]).load_data()
    assert [doc.text for doc in docs] == [expected]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("parser_cls", [CSVParser, PandasCSVParser])
def test_byte_order_mark_picks_the_csv_encoding(tmp_path: Path, parser_cls: type, encoding: str) -> None:
    """The separator and the cells of a CSV file are read in the encoding its byte order mark names."""
    path = tmp_path / "data.csv"
    path.write_bytes(f"\ufeffname;note\r\nx;{TEXT}\r\n".encode(encoding))
    lines = _joined(parser_cls().parse_file(path)).splitlines()
    assert [line.removeprefix("HEADERS: ") for line in lines] == ["name, note", f"x, {TEXT}"]
