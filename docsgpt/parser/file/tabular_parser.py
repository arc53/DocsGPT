"""Tabular parser.

Contains parsers for tabular data files.

"""
import csv
import datetime
import io
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from docsgpt.parser.chunk_locators import LAYOUT_KEY
from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError, file_text_encoding

logger = logging.getLogger(__name__)

# The separators a spreadsheet actually writes into a file named ".csv". Excel
# writes the list separator of the machine's locale, which is a semicolon across
# most of Europe, and a tab separated export is routinely saved as .csv.
CANDIDATE_SEPARATORS = (",", ";", "\t", "|")

# How much of the file the detection looks at. A separator that holds for the
# first rows holds for the file.
CSV_SAMPLE_CHARS = 64 * 1024
_SAMPLE_ROWS = 20

# The read_csv options that change where a field ends. They mean the same to
# csv.reader, so detection splits the sample the way pandas will split the file.
_DIALECT_OPTIONS = ("quotechar", "escapechar", "doublequote", "skipinitialspace", "quoting")


# QUOTE_NONNUMERIC (and Python 3.12's QUOTE_STRINGS and QUOTE_NOTNULL) change what csv.reader
# returns for an unquoted field, not where the field ends. Detection splits with QUOTE_MINIMAL
# under them, or an unquoted text header fails the float conversion for every candidate.
_CONVERTING_QUOTING = {csv.QUOTE_NONNUMERIC, getattr(csv, "QUOTE_STRINGS", -1), getattr(csv, "QUOTE_NOTNULL", -1)}


def _consistent_column_count(
    sample: str, separator: str, truncated: bool, dialect: Mapping[str, Any] | None = None
) -> int:
    """Columns per row under ``separator``, or 0 when the rows disagree.

    A separator the file was not written with either does not occur at all (one
    column) or occurs by accident, and then the rows do not line up. Requiring
    the same count on every row is what keeps a comma inside a sentence, or a
    semicolon inside a quoted field, from being read as a separator.

    When ``truncated`` is set, the sample is a prefix of a longer file, so the
    row it ends in stops wherever the read did, between two fields or inside a
    quoted one. That row is left out rather than counted as having fewer columns.

    ``dialect`` holds the quoting options the file will be read with. Options
    csv.reader cannot apply make every separator fail, which leaves the comma.
    """
    rows: List[List[str]] = []
    try:
        options = dict(dialect or {})
        if options.get("quoting") in _CONVERTING_QUOTING:
            options["quoting"] = csv.QUOTE_MINIMAL
        reader = csv.reader(io.StringIO(sample, newline=""), delimiter=separator, **options)
        for row in reader:
            # A blank or whitespace-only line says nothing. QUOTE_NONNUMERIC turns an
            # unquoted cell into a float, which is never blank.
            if not any(not isinstance(cell, str) or cell.strip() for cell in row):
                continue
            if len(rows) == _SAMPLE_ROWS:
                break
            rows.append(row)
        else:
            if truncated and len(rows) > 1:
                rows.pop()
    except (csv.Error, TypeError, ValueError):
        return 0
    count = 0
    for row in rows:
        if count and len(row) != count:
            return 0
        count = len(row)
    return count if count > 1 else 0


def detect_separator(
    sample: str, truncated: bool = False, dialect: Mapping[str, Any] | None = None
) -> str:
    """The separator ``sample`` was written with, defaulting to a comma.

    ``pandas.read_csv`` defaults to a comma, and its own sniffing
    (``sep=None, engine="python"``) is not a safe substitute: on a single column
    file it happily splits ``Note`` into ``No`` and ``e``. Choosing among a fixed
    set of separators, and only when the column counts line up, cannot do that.
    The first candidate whose counts line up wins, so a comma file that also holds
    semicolons stays a comma file, as it was read before detection existed.

    Args:
        sample: The first rows of the file, as text.
        truncated: Whether the file goes on past ``sample``, so that its last
            row may be cut short.
        dialect: The quoting options the file will be read with (see
            ``_DIALECT_OPTIONS``); csv's defaults when omitted.

    Returns:
        str: One of :data:`CANDIDATE_SEPARATORS`; ``","`` when none of them fits.
    """
    for separator in CANDIDATE_SEPARATORS:
        if _consistent_column_count(sample, separator, truncated, dialect):
            return separator
    return ","


def detect_file_separator(
    file: Path, encoding: str | None = None, dialect: Mapping[str, Any] | None = None
) -> str:
    """The separator ``file`` was written with, defaulting to a comma.

    A file that cannot be read here is left to the caller's own reader, which
    reports the error properly; detection never raises.
    """
    try:
        with open(file, "r", encoding=encoding or "utf-8", errors="replace", newline="") as handle:
            sample = handle.read(CSV_SAMPLE_CHARS + 1)
    except OSError:
        return ","
    return detect_separator(sample[:CSV_SAMPLE_CHARS], truncated=len(sample) > CSV_SAMPLE_CHARS, dialect=dialect)


# pandas reads the literal strings ``N/A``, ``NA``, ``n/a``, ``NULL``, ``None``,
# ``NaN`` and ``nan`` as missing values, so a cell that says any of them arrives
# as a blank and the text loses it. ``N/A`` is how a person writes "not
# applicable" and ``NULL`` is what a database export writes, so the cell usually
# means something. A genuinely empty cell is still empty, and ``pandas_config``
# can turn the default list back on.
_KEEP_LITERAL_NA = {"keep_default_na": False}

# A CSV cell is already text. Letting pandas infer numbers rewrites it: ``00123``
# becomes ``123``, and a long id next to a decimal column is rounded as a float.
_CSV_DEFAULTS = {**_KEEP_LITERAL_NA, "dtype": str}

# Workbook formats pandas would read with xlrd (.xls), pyxlsb (.xlsb) or odfpy
# (.ods), none of which is installed. calamine reads all three. .xlsx and .xlsm
# stay on pandas' default (openpyxl), so their output does not change; legacy
# bytes under one of those names still reach calamine, which pandas falls back
# to when xlrd or pyxlsb is missing.
_CALAMINE_SUFFIXES = frozenset({".xls", ".xlsb", ".ods"})


def cell_to_text(value: Any) -> str:
    """Render one spreadsheet/CSV cell as text that is always safe to join.

    ``Series.astype(str)`` cannot be trusted for this. Up to pandas 2.x it
    rendered missing values as the string ``"nan"``; pandas 3.0 *preserves*
    them, so ``.tolist()`` hands back Python ``float`` NaNs and ``str.join``
    raises ``TypeError: sequence item N: expected str instance, float found``.
    A single blank cell anywhere in a sheet was therefore enough to destroy
    an entire upload.

    Missing values (blank cells, ``NaT``, Excel error values, and formulas
    with no cached result) become the empty string. Dates and times are
    rendered ISO-8601 rather than pandas' repr. Integral floats drop the
    ``.0`` that pandas adds when a blank upcasts an integer column — an ID
    column with one gap otherwise turns every id into ``1001.0``. NUL bytes
    are stripped here because they crash the downstream Postgres text write.

    Args:
        value: A single cell value, of any type pandas or openpyxl may yield.

    Returns:
        str: The cell rendered as text; ``""`` for missing values.
    """
    if value is None:
        return ""
    # Handled before the pandas lookup below: it is by far the common case
    # (every blank cell) and needs no import.
    if isinstance(value, float) and math.isnan(value):
        return ""
    try:
        import pandas as pd
    except ImportError:
        # pandas is optional here — plain float NaN is already covered above,
        # and pd.NA/NaT can only reach us via pandas in the first place.
        pd = None
    if pd is not None:
        try:
            if pd.isna(value):
                return ""
        except (TypeError, ValueError):
            # pd.isna raises on array-like cells (lists, ndarrays). Those are
            # real values rather than missing data, so fall through and
            # stringify them below.
            pass
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value)
    return text.replace("\x00", "") if "\x00" in text else text


def _row_to_texts(row: Any) -> List[str]:
    """Render a pandas row as a list of join-safe strings."""
    return [cell_to_text(v) for v in row.tolist()]


#: One line of a table's text, and the spreadsheet row it is (None for a repeated header line).
_Line = Tuple[str, Optional[int]]


#: Where the default read finds the header row and the first data row of a sheet.
_DEFAULT_ROWS: Tuple[Optional[int], Optional[int]] = (1, 2)


def _source_rows(options: Mapping[str, Any], header_default: Any = 0) -> Tuple[Optional[int], Optional[int]]:
    """Which rows of the sheet a read took its header and first data row from (1-based).

    Args:
        options: The ``read_excel`` / ``read_csv`` options.
        header_default: The reader's default ``header`` (``"infer"`` for ``read_csv``).

    Returns:
        ``(header_row, first_row)``; ``header_row`` None when the read takes no
        header row. Both None when the options hide which rows were read (rows
        skipped by a list or a callable, a header of several rows, comment
        lines): no row is numbered rather than one numbered wrongly.
    """
    skip = options.get("skiprows")
    if skip is None:
        skip = 0
    elif not _is_position(skip) or skip < 0:
        return None, None
    if options.get("comment") is not None:
        return None, None
    header = options.get("header", header_default)
    if header == "infer":
        header = None if options.get("names") is not None else 0
    if header is None:
        return None, skip + 1
    if not _is_position(header) or header < 0:
        return None, None
    return skip + header + 1, skip + header + 2


def _last_line(file: Path, encoding: Optional[str]) -> Optional[int]:
    """The number of a text file's last line that is not empty (1-based); ``None`` when it can't be read.

    A line ends at a line feed, a carriage return or the two together, as ``pandas.read_csv`` reads them.

    Args:
        file: The file.
        encoding: Its encoding (UTF-8 when ``None``).
    """
    last = 0
    try:
        with open(file, "r", encoding=encoding or "utf-8", errors="replace") as fp:
            for number, line in enumerate(fp, 1):
                if line.strip("\r\n"):
                    last = number
    except (OSError, LookupError):
        return None
    return last


def _table_lines(
    df: Any,
    col_joiner: str,
    header_period: int,
    header_prefix: str,
    rows: Tuple[Optional[int], Optional[int]] = _DEFAULT_ROWS,
) -> List[_Line]:
    """A DataFrame as text lines: the header line, then each data row.

    ``header_period`` repeats the header: 0 only at the top, 1 after every
    row, N > 1 before every N-th row.

    Args:
        df: The table.
        col_joiner: Joins a row's cells.
        header_period: How often the header line repeats.
        header_prefix: Starts a header line.
        rows: The sheet's rows the header and the first data row were read
            from (:func:`_source_rows`); a None leaves those lines unnumbered.

    Returns:
        ``(line, sheet row or None)`` per line.
    """
    header_number, first_number = rows
    headers = [cell_to_text(h) for h in df.columns.tolist()]
    header_row = f"{header_prefix}{col_joiner.join(headers)}"
    lines: List[_Line] = []
    if header_period != 1:
        lines.append((header_row, header_number))
    # ``df.iterrows()`` yields the DataFrame's index *label*, which is a row
    # number only under the default ``RangeIndex``. With ``index_col`` (a
    # documented ``pandas_config`` option) the label is a data value, so
    # ``label % header_period`` either raises on a string index or repeats
    # the headers beside whichever rows carry a divisible value. Enumerate
    # for the row's position and ignore the label.
    for position, (_, row) in enumerate(df.iterrows()):
        if header_period > 1 and position > 0 and position % header_period == 0:
            lines.append((header_row, None))
        number = None if first_number is None else first_number + position
        lines.append((col_joiner.join(_row_to_texts(row)), number))
        if header_period == 1 and position < len(df) - 1:
            lines.append((header_row, None))
    return lines


def _joined_with_rows(
    sheets: Sequence[Tuple[Optional[str], List[_Line]]], row_joiner: str, sheet_joiner: str = "\n\n",
) -> Tuple[str, List[list]]:
    """The text of one or more sheets' lines, and the row span of each line that is a row.

    With more than one sheet, each sheet's lines follow a ``## <name>`` line.

    Returns:
        ``(text, [[start, end, [sheet, row]], ...])`` (``chunk_locators`` rows).
    """
    parts: List[str] = []
    spans: List[list] = []
    cursor = 0
    named = len(sheets) > 1
    for index, (name, lines) in enumerate(sheets):
        if index:
            parts.append(sheet_joiner)
            cursor += len(sheet_joiner)
        if named:
            title = f"## {name}\n"
            parts.append(title)
            cursor += len(title)
        for line_index, (line, row) in enumerate(lines):
            if line_index:
                parts.append(row_joiner)
                cursor += len(row_joiner)
            if row is not None and line:
                spans.append([cursor, cursor + len(line), [name, row]])
            parts.append(line)
            cursor += len(line)
    return "".join(parts), spans


def _is_position(selector: Any) -> bool:
    """Whether a ``sheet_name`` selector is a sheet's position rather than its name."""
    return isinstance(selector, int) and not isinstance(selector, bool)


def _sheet_names(file: Path, options: Mapping[str, Any]) -> List[str]:
    """The workbook's sheet names, in order; ``[]`` when they cannot be read.

    Args:
        file: The workbook.
        options: The ``read_excel`` options it was read with (their ``engine``).

    Returns:
        The names, so a sheet selected by position is named by its name.
    """
    import pandas as pd

    try:
        with pd.ExcelFile(file, engine=options.get("engine"), engine_kwargs=options.get("engine_kwargs")) as book:
            return [str(name) for name in book.sheet_names]
    except Exception:  # noqa: BLE001 - the rows stand without their sheet's name
        logger.debug("Could not read the sheet names of %s", Path(file).name, exc_info=True)
        return []


def _hidden_sheets(file: Path) -> List[str]:
    """The names of the workbook's hidden and very hidden sheets; ``[]`` when they cannot be read.

    Args:
        file: The workbook.

    Returns:
        The names, so a read of every sheet can leave them out, as anydoc does.
    """
    try:
        from python_calamine import CalamineWorkbook, SheetVisibleEnum

        book = CalamineWorkbook.from_path(str(file))
        return [meta.name for meta in book.sheets_metadata if meta.visible != SheetVisibleEnum.Visible]
    except Exception:  # noqa: BLE001 - every sheet is read, as before visibility was checked
        logger.debug("Could not read which sheets of %s are hidden", Path(file).name, exc_info=True)
        return []


class CSVParser(BaseParser):
    """CSV parser.

    Args:
        concat_rows (bool): whether to concatenate all rows into one document.
            If set to False, a Document will be created for each row.
            True by default.

    """

    def __init__(self, *args: Any, concat_rows: bool = True, **kwargs: Any) -> None:
        """Init params."""
        super().__init__(*args, **kwargs)
        self._concat_rows = concat_rows

    def _init_parser(self) -> Dict:
        """Init parser."""
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse file.

        Returns:
            Union[str, List[str]]: a string or a List of strings.

        """
        try:
            import csv
        except ImportError:
            raise ValueError("csv module is required to read CSV files.")
        text_list = []
        encoding = file_text_encoding(file)
        separator = detect_file_separator(file, encoding)
        with open(file, "r", encoding=encoding, errors=errors) as fp:
            csv_reader = csv.reader(fp, delimiter=separator)
            for row in csv_reader:
                text_list.append(", ".join(row))
        if self._concat_rows:
            text, spans = _joined_with_rows([(None, [(line, index + 1) for index, line in enumerate(text_list)])], "\n")
            self._last_layout = (Path(file), {"rows": spans})
            return text
        else:
            return text_list

    def get_file_metadata(self, file: Path) -> Dict:
        """The row layout of the file just parsed (row 1 is its first line)."""
        last = getattr(self, "_last_layout", None)
        return {LAYOUT_KEY: last[1]} if last is not None and last[0] == Path(file) else {}


class PandasCSVParser(BaseParser):
    r"""Pandas-based CSV parser.

    The separator is detected from the file itself (see `detect_separator`),
    because `pandas.read_csv` defaults to a comma and a `.csv` file is often
    written with a semicolon or a tab. If special parameters are required, use
    the `pandas_config` dict; a `sep` or `delimiter` given there is used as is.

    Args:
        concat_rows (bool): whether to concatenate all rows into one document.
            If set to False, a Document will be created for each row.
            True by default.

        col_joiner (str): Separator to use for joining cols per row.
            Set to ", " by default.

        row_joiner (str): Separator to use for joining each row.
            Only used when `concat_rows=True`.
            Set to "\n" by default.

        pandas_config (dict): Options for the `pandas.read_csv` function call.
            Refer to https://pandas.pydata.org/docs/reference/api/pandas.read_csv.html
            for more information.
            Set to empty dict by default: the separator is then detected from
            the file, pandas infers the table head, and every cell keeps the
            text it has in the file (pass a `dtype` to convert columns).
            
        header_period (int): Controls how headers are included in output:
            - 0: Headers only at the beginning
            - 1: Headers in every row
            - N > 1: Headers every N rows
            
        header_prefix (str): Prefix for header rows. Default is "HEADERS: ".
    """

    def __init__(
            self,
            *args: Any,
            concat_rows: bool = True,
            col_joiner: str = ", ",
            row_joiner: str = "\n",
            pandas_config: dict = {},
            header_period: int = 20,
            header_prefix: str = "HEADERS: ",
            **kwargs: Any
    ) -> None:
        """Init params."""
        super().__init__(*args, **kwargs)
        self._concat_rows = concat_rows
        self._col_joiner = col_joiner
        self._row_joiner = row_joiner
        self._pandas_config = pandas_config
        self._header_period = header_period
        self._header_prefix = header_prefix

    def _init_parser(self) -> Dict:
        """Init parser."""
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse file."""
        try:
            import pandas as pd
        except ImportError:
            raise ValueError("pandas module is required to read CSV files.")

        pandas_config = {**_CSV_DEFAULTS, "encoding": file_text_encoding(file), **self._pandas_config}
        if "sep" not in pandas_config and "delimiter" not in pandas_config:
            dialect = {key: pandas_config[key] for key in _DIALECT_OPTIONS if key in pandas_config}
            pandas_config["sep"] = detect_file_separator(file, pandas_config.get("encoding"), dialect)

        df = pd.read_csv(file, **pandas_config)
        self._last_layout = None

        if not self._concat_rows:
            return df.apply(
                lambda row: (self._col_joiner).join(_row_to_texts(row)), axis=1
            ).tolist()

        rows = _source_rows(pandas_config, header_default="infer")
        # A record's position is its line only when every record is one line and
        # no line was skipped (pandas drops blank lines and reads a quoted record
        # across lines). Each takes at least one line, so the file's last line is
        # then exactly the last row's number; otherwise no row is numbered.
        if rows[1] is not None and (
            "lineterminator" in pandas_config
            or _last_line(file, pandas_config.get("encoding")) != rows[1] + len(df) - 1
        ):
            rows = (None, None)
        lines = _table_lines(df, self._col_joiner, self._header_period, self._header_prefix, rows)
        text, spans = _joined_with_rows([(None, lines)], self._row_joiner)
        self._last_layout = (Path(file), {"rows": spans})
        return text

    def get_file_metadata(self, file: Path) -> Dict:
        """The row layout of the file just parsed: each line's row in the file (none where the options hide it)."""
        last = getattr(self, "_last_layout", None)
        return {LAYOUT_KEY: last[1]} if last is not None and last[0] == Path(file) else {}


class ExcelParser(BaseParser):
    r"""Excel parser for .xlsx, .xlsm, .xlsb, .xls and OpenDocument .ods files.

    Parses workbooks using Pandas `read_excel` function: .xls, .xlsb and .ods
    through calamine, the others through pandas' default engine (openpyxl).
    If special parameters are required, use the `pandas_config` dict; an
    `engine` given there is used as is.

    Every sheet is read; with more than one, each sheet's rows follow a
    ``## <sheet name>`` line. A ``sheet_name`` in ``pandas_config`` reads that
    sheet only.

    Args:
        concat_rows (bool): whether to concatenate all rows into one document.
            If set to False, a Document will be created for each row.
            True by default.

        col_joiner (str): Separator to use for joining cols per row.
            Set to ", " by default.

        row_joiner (str): Separator to use for joining each row.
            Only used when `concat_rows=True`.
            Set to "\n" by default.

        pandas_config (dict): Options for the `pandas.read_excel` function call.
            Refer to https://pandas.pydata.org/docs/reference/api/pandas.read_excel.html
            for more information.
            Set to empty dict by default, this means pandas will try to figure
            out the table structure on its own.
            
        header_period (int): Controls how headers are included in output:
            - 0: Headers only at the beginning (default)
            - 1: Headers in every row
            - N > 1: Headers every N rows
            
        header_prefix (str): Prefix for header rows. Default is "HEADERS: ".
    """

    #: Its output for the same bytes changed (every sheet, not the first): the parse cache reads it again.
    parse_version = 2

    def __init__(
            self,
            *args: Any,
            concat_rows: bool = True,
            col_joiner: str = ", ",
            row_joiner: str = "\n",
            pandas_config: dict = {},
            header_period: int = 20,
            header_prefix: str = "HEADERS: ",
            **kwargs: Any
    ) -> None:
        """Init params."""
        super().__init__(*args, **kwargs)
        self._concat_rows = concat_rows
        self._col_joiner = col_joiner
        self._row_joiner = row_joiner
        self._pandas_config = pandas_config
        self._header_period = header_period
        self._header_prefix = header_prefix

    def _init_parser(self) -> Dict:
        """Init parser."""
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> Union[str, List[str]]:
        """Parse file.

        Raises:
            DocumentParseError: When the reader the workbook's format needs is
                not installed. That is the same on every attempt, so ingest
                skips the file and Celery does not retry it.
        """
        try:
            import pandas as pd
        except ImportError:
            raise ValueError("pandas module is required to read Excel files.")

        options = {**_KEEP_LITERAL_NA, "sheet_name": None, **self._pandas_config}
        if "engine" not in options and Path(file).suffix.lower() in _CALAMINE_SUFFIXES:
            options["engine"] = "calamine"
        self._last_layout = None
        try:
            read = pd.read_excel(file, **options)
        except ImportError as exc:
            # pandas imports the reader for the file's format only now, so this
            # is that reader missing, not pandas: the same on every attempt.
            logger.warning(f"No reader installed for workbook {Path(file).name}: {exc}")
            raise DocumentParseError(
                f"Failed to parse {Path(file).name}: the reader for this workbook format is not installed ({exc})"
            ) from exc
        # Every sheet (``sheet_name=None`` gives them by name); a ``sheet_name``
        # in ``pandas_config`` that names one gives a single DataFrame, and a
        # position (or a list holding one) is resolved to the sheet's name.
        sheets = list(read.items()) if isinstance(read, dict) else [(options.get("sheet_name"), read)]
        if options.get("sheet_name") is None:
            # Every sheet a person sees: hidden and very hidden ones stay out, as
            # anydoc leaves them out. A sheet named in ``pandas_config`` is read.
            hidden = set(_hidden_sheets(file))
            sheets = [(name, df) for name, df in sheets if str(name) not in hidden]
        if any(_is_position(name) for name, _ in sheets):
            names = _sheet_names(file, options)
            sheets = [
                ((names[name] if 0 <= name < len(names) else None) if _is_position(name) else name, df)
                for name, df in sheets
            ]

        if not self._concat_rows:
            return [
                text
                for _, df in sheets
                for text in df.apply(lambda row: (self._col_joiner).join(_row_to_texts(row)), axis=1).tolist()
            ]

        rows = _source_rows(options)
        text, spans = _joined_with_rows(
            [
                (None if name is None else str(name),
                 _table_lines(df, self._col_joiner, self._header_period, self._header_prefix, rows))
                for name, df in sheets
            ],
            self._row_joiner,
        )
        self._last_layout = (Path(file), {"rows": spans})
        return text

    def get_file_metadata(self, file: Path) -> Dict:
        """The row layout of the workbook just parsed: each row's sheet and its number there (see ``_source_rows``)."""
        last = getattr(self, "_last_layout", None)
        return {LAYOUT_KEY: last[1]} if last is not None and last[0] == Path(file) else {}
