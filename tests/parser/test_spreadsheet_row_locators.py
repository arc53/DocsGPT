"""Row locators of spreadsheets and CSVs read by anydoc: the sheet's own row numbers, or none."""

from pathlib import Path
from typing import Dict, List, Optional

import pytest

from docsgpt.parser.chunk_locators import markdown_table_row_spans
from docsgpt.parser.chunking import Chunker
from docsgpt.parser.file.anydoc_parser import AnydocParser, anydoc_available
from docsgpt.parser.file.bulk import SimpleDirectoryReader

needs_anydoc = pytest.mark.skipif(not anydoc_available(), reason="anydoc not installed")


def _book(path: Path, sheets: Dict[str, List[list]], hidden_rows=()) -> Path:
    """A workbook of ``sheets``; ``hidden_rows`` are hidden in the first sheet."""
    import openpyxl

    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        sheet = workbook.create_sheet(name)
        for row in rows:
            sheet.append(row)
        for number in hidden_rows if len(workbook.sheetnames) == 1 else ():
            sheet.row_dimensions[number].hidden = True
    workbook.save(path)
    return path


def _locs(path: Path) -> Dict[str, Optional[dict]]:
    """The locator of each table line, by its first cell, read the way an ingest reads the file."""
    parser = AnydocParser()
    reader = SimpleDirectoryReader(
        input_files=[str(path)], file_extractor={path.suffix.lower(): parser}, file_metadata=lambda name: {},
    )
    docs = reader.load_data()
    assert len(docs) == 1 and docs[0].parse["engine"] == "anydoc"
    found: Dict[str, Optional[dict]] = {}
    offset = 0
    for line in docs[0].text.split("\n"):
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if line.startswith("|") and cells[0] and set(cells[0]) != {"-"}:
            found.setdefault(cells[0], docs[0].layout.loc(offset, offset + len(line)))
        offset += len(line) + 1
    return found


def test_a_one_line_chunk_carries_its_row(tmp_path):
    pytest.importorskip("anydoc")
    path = _book(tmp_path / "b.xlsx", {"S": [[None], ["id", None, "x"], ["alpha", 2, 3]]})
    docs = SimpleDirectoryReader(
        input_files=[str(path)], file_extractor={".xlsx": AnydocParser()}, file_metadata=lambda name: {},
    ).load_data()

    chunks = Chunker(max_tokens=200, min_tokens=0).chunk(docs)

    assert chunks[0].extra_info["loc"] == {"sheet": "S", "row_start": 2, "row_end": 3}


@needs_anydoc
@pytest.mark.unit
class TestAnydocWorkbookRows:
    def test_a_header_with_a_blank_cell_keeps_the_sheet_numbers(self, tmp_path):
        # anydoc writes a blank header line of its own above the sheet's first row.
        locs = _locs(_book(tmp_path / "b.xlsx", {"S": [["id", None, "x"], ["alpha", 2, 3], ["beta", 5, 6]]}))

        assert locs["id"]["row_start"] == 1
        assert locs["alpha"]["row_start"] == 2
        assert locs["beta"]["row_start"] == 3

    def test_leading_blank_rows_keep_the_sheet_numbers(self, tmp_path):
        # anydoc leaves the blank rows above the first filled one out.
        locs = _locs(_book(tmp_path / "b.xlsx", {"S": [[None, None], [None, None], ["id", "v"], ["alpha", 2]]}))

        assert locs["id"]["row_start"] == 3
        assert locs["alpha"]["row_start"] == 4

    def test_blank_rows_inside_a_sheet_are_counted(self, tmp_path):
        locs = _locs(_book(tmp_path / "b.xlsx", {"S": [["id", "v"], ["alpha", 2], [None, None], ["beta", 3]]}))

        assert locs["beta"]["row_start"] == 4

    def test_sheets_are_named_and_numbered_apart(self, tmp_path):
        locs = _locs(_book(tmp_path / "b.xlsx", {
            "Alpha": [["name", "qty"], ["apple", 1]],
            "Beta <2>": [[None], ["k", "v"], ["pear", 2]],
        }))

        assert locs["apple"] == {"sheet": "Alpha", "row_start": 2, "row_end": 2}
        # The heading anydoc writes escapes the name; the locator names the sheet as the workbook does.
        assert locs["pear"] == {"sheet": "Beta <2>", "row_start": 3, "row_end": 3}

    def test_hidden_rows_leave_the_rows_unnumbered(self, tmp_path):
        # anydoc leaves a hidden row out, so the lines no longer follow the sheet's rows.
        locs = _locs(_book(
            tmp_path / "b.xlsx", {"S": [["id", "v"], ["a", 1], ["b", 2], ["c", 3]]}, hidden_rows=(3,),
        ))

        assert all("row_start" not in (loc or {}) for loc in locs.values()), locs

    def test_hidden_rows_in_one_sheet_keep_the_sheet_named(self, tmp_path):
        path = tmp_path / "b.xlsx"
        _book(path, {"A": [["id", "v"], ["a", 1], ["b", 2]], "B": [["k"], ["c"]]}, hidden_rows=(2,))

        locs = _locs(path)

        assert locs["b"] == {"sheet": "A"}
        assert locs["c"] == {"sheet": "B", "row_start": 2, "row_end": 2}


@needs_anydoc
@pytest.mark.unit
class TestAnydocCsvRows:
    def test_a_header_with_a_blank_cell_keeps_the_line_numbers(self, tmp_path):
        path = tmp_path / "d.csv"
        path.write_text("id,,x\nalpha,2,3\nbeta,5,6\n")

        locs = _locs(path)

        assert locs["alpha"] == {"row_start": 2, "row_end": 2}
        assert locs["beta"] == {"row_start": 3, "row_end": 3}

    def test_empty_lines_are_counted_as_rows(self, tmp_path):
        # anydoc drops empty lines; a spreadsheet opening the file shows each as a row.
        path = tmp_path / "d.csv"
        path.write_text("\nid,v\nalpha,2\n\nbeta,3\n")

        locs = _locs(path)

        assert locs["id"]["row_start"] == 2
        assert locs["alpha"]["row_start"] == 3
        assert locs["beta"]["row_start"] == 5

    def test_a_quoted_line_break_stays_in_its_row(self, tmp_path):
        path = tmp_path / "d.csv"
        path.write_text('id,v\n"x\n\ny",1\nbeta,2\n')

        assert _locs(path)["beta"]["row_start"] == 3


@pytest.mark.unit
class TestRowsMatchedToTheSource:
    TEXT = "| id | v |\n| --- | --- |\n| alpha | 2 |\n| beta | 3 |\n"

    def test_rows_take_the_numbers_of_the_source(self):
        spans = markdown_table_row_spans(self.TEXT, [(None, iter([(4, ["id", "v"]), (5, ["alpha", 2.0]), (7, ["beta", 3.0])]))])

        assert [value for _, _, value in spans] == [[None, 4], [None, 5], [None, 7]]

    def test_no_source_numbers_no_row(self):
        assert markdown_table_row_spans(self.TEXT) == []

    def test_a_source_with_another_row_count_numbers_no_row(self):
        spans = markdown_table_row_spans(self.TEXT, [(None, iter([(1, ["id", "v"]), (2, ["alpha", 2.0])]))])

        assert spans == []

    def test_a_source_whose_text_differs_numbers_no_row(self):
        rows = [(1, ["id", "v"]), (2, ["beta", 3.0]), (3, ["alpha", 2.0])]

        assert markdown_table_row_spans(self.TEXT, [(None, iter(rows))]) == []

    def test_two_tables_under_one_sheet_name_the_sheet_and_no_row(self):
        text = "## S\n\n| a |\n| --- |\n| 1 |\n\n## S\n\n| b |\n| --- |\n| 2 |\n"
        rows = [(1, ["a"]), (2, ["1"]), (3, ["b"]), (4, ["2"])]

        spans = markdown_table_row_spans(text, [("S", iter(rows))])

        assert [value for _, _, value in spans] == [["S", None]] * 4
