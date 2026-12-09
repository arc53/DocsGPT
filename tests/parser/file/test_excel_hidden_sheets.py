"""The Excel parser reads the sheets a person sees, as anydoc does: hidden and very hidden ones stay out."""

from pathlib import Path

import pytest

from docsgpt.parser.file.tabular_parser import ExcelParser


def _book(path: Path) -> Path:
    import openpyxl

    workbook = openpyxl.Workbook()
    visible = workbook.active
    visible.title = "Visible"
    visible.append(["id", "v"])
    visible.append([1, "public"])
    hidden = workbook.create_sheet("Hidden")
    hidden.append(["salary"])
    hidden.append(["secret-123456"])
    hidden.sheet_state = "hidden"
    very = workbook.create_sheet("VeryHidden")
    very.append(["token"])
    very.append(["very-secret"])
    very.sheet_state = "veryHidden"
    last = workbook.create_sheet("Last")
    last.append(["k"])
    last.append(["shown-too"])
    workbook.save(path)
    return path


def _parse(path: Path, **kwargs) -> str:
    parser = ExcelParser(**kwargs)
    parser.init_parser()
    result = parser.parse_file(path)
    return result if isinstance(result, str) else "\n".join(result)


@pytest.mark.unit
class TestHiddenSheets:
    def test_hidden_and_very_hidden_sheets_are_left_out(self, tmp_path):
        text = _parse(_book(tmp_path / "b.xlsx"))

        assert "public" in text and "shown-too" in text
        assert "secret-123456" not in text and "very-secret" not in text

    def test_the_rows_name_only_the_visible_sheets(self, tmp_path):
        path = _book(tmp_path / "b.xlsx")
        parser = ExcelParser()
        parser.init_parser()
        parser.parse_file(path)

        spans = parser.get_file_metadata(path)["layout"]["rows"]

        assert {sheet for _, _, (sheet, _) in spans} == {"Visible", "Last"}

    def test_a_row_per_document_leaves_them_out_too(self, tmp_path):
        text = _parse(_book(tmp_path / "b.xlsx"), concat_rows=False)

        assert "public" in text
        assert "secret-123456" not in text and "very-secret" not in text

    def test_a_sheet_named_in_the_options_is_read_even_when_hidden(self, tmp_path):
        text = _parse(_book(tmp_path / "b.xlsx"), pandas_config={"sheet_name": "Hidden"})

        assert "secret-123456" in text
