import codecs
import json
import re
from typing import Any, Dict, List, Union
from pathlib import Path

from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError

# With ensure_ascii=False a lone surrogate (from a "\ud800" escape in the file)
# comes out raw and the text can't be encoded as UTF-8, so it is written back
# as its \uXXXX escape, the way ensure_ascii=True does.
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")


def _escape_lone_surrogates(text: str) -> str:
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def _row_text(item: Any) -> str:
    """Return the text indexed for one JSON row.

    Objects and arrays are written as JSON, so ``true``/``false``/``null`` and
    double quotes match the source file. ``str()`` would give their Python repr
    (``True``, ``None``, ``Decimal('1.25')``). Scalars keep ``str()``.

    Args:
        item: One row of the parsed JSON document.

    Returns:
        The row as text. Values ``json`` cannot encode, such as a ``Decimal``
        from a custom ``parse_float``, are written as JSON strings via ``str()``.
        Lone surrogates stay escaped, so the text always encodes as UTF-8.
    """
    if isinstance(item, (dict, list)):
        return _escape_lone_surrogates(json.dumps(item, ensure_ascii=False, default=str))
    return str(item)


class JSONParser(BaseParser):
    r"""JSON (.json) parser.

    Parses JSON files into a list of strings or a concatenated document.
    It handles JSON objects (dictionaries), arrays (lists), and scalar values.
    Objects and scalars are treated as one row; arrays retain their items as rows.

    Args:
        concat_rows (bool): Whether to concatenate all rows into one document.
            If set to False, a Document will be created for each item in the JSON.
            True by default.

        row_joiner (str): Separator to use for joining each row.
            Only used when `concat_rows=True`.
            Set to "\n" by default.

        json_config (dict): Options for parsing JSON. Can be used to specify options like
        custom decoding or formatting. Set to empty dict by default.

    """

    def __init__(
            self,
            *args: Any,
            concat_rows: bool = True,
            row_joiner: str = "\n",
            json_config: dict | None = None,
            **kwargs: Any
    ) -> None:
        """Init params."""
        super().__init__(*args, **kwargs)
        self._concat_rows = concat_rows
        self._row_joiner = row_joiner
        self._json_config = {} if json_config is None else json_config

    def _init_parser(self) -> Dict:
        """Init parser."""
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse JSON file.

        Args:
            file (Path): Path to the .json file.
            errors (str): Error handling policy. Unused because JSON uses strict UTF-8 decoding
                unless a byte order mark selects UTF-16 or UTF-32.

        Returns:
            Union[str, List[str]]: Concatenated rows if ``concat_rows`` is
            True, otherwise the parsed rows.

        Raises:
            DocumentParseError: When the file is not readable JSON. The raw
                ``JSONDecodeError``/``UnicodeDecodeError`` used to escape
                ``SimpleDirectoryReader.load_data``, which skips only
                ``DocumentParseError``, so one malformed file aborted the
                whole multi-file ingest; the attachment tasks autoretry every
                exception except ``DocumentParseError``, so a poison file
                also re-failed on every retry instead of failing once.
        """
        try:
            raw = Path(file).read_bytes()
            if raw.startswith((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE)):
                encoding = "utf-32"
            elif raw.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE)):
                encoding = "utf-16"
            else:
                encoding = "utf-8-sig"
            data = json.loads(raw.decode(encoding), **self._json_config)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise DocumentParseError(
                f"Failed to parse {Path(file).name}: not valid JSON ({exc})."
            ) from exc

        if not isinstance(data, list):
            data = [data]

        if self._concat_rows:
            try:
                return self._row_joiner.join([_row_text(item) for item in data])
            except (TypeError, ValueError, RecursionError) as exc:
                # e.g. an object_hook/object_pairs_hook in json_config that returns
                # tuple keys: skip this file instead of stopping the whole ingest.
                raise DocumentParseError(
                    f"Failed to parse {Path(file).name}: rows can't be written as JSON ({exc})."
                ) from exc
        else:
            return data
