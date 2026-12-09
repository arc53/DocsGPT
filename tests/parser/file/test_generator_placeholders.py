"""Office properties a generator library writes for every file it makes are not the document's own."""

import datetime
import zipfile
from pathlib import Path

import pytest

from docsgpt.parser.file.properties import document_properties

_CORE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
    ' xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/"'
    ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    "<dc:title>{title}</dc:title><dc:creator>Jane Roe</dc:creator>"
    '<dcterms:created xsi:type="dcterms:W3CDTF">2024-05-01T10:00:00Z</dcterms:created>'
    "</cp:coreProperties>"
)


def _package(path: Path, title: str) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("docProps/core.xml", _CORE.format(title=title))
    return path


@pytest.mark.unit
class TestGeneratorPlaceholders:
    def test_a_python_docx_file_has_no_author_or_dates(self, tmp_path):
        import docx

        document = docx.Document()
        document.add_paragraph("body")
        document.save(tmp_path / "a.docx")

        assert document_properties(tmp_path / "a.docx") == {}

    def test_a_python_docx_file_keeps_what_its_maker_set(self, tmp_path):
        import docx

        document = docx.Document()
        document.core_properties.author = "Jane Roe"
        document.core_properties.title = "Quarterly report"
        document.core_properties.created = datetime.datetime(2024, 5, 1, 10, 0)
        document.save(tmp_path / "a.docx")

        properties = document_properties(tmp_path / "a.docx")

        assert properties["author"] == "Jane Roe"
        assert properties["title"] == "Quarterly report"
        assert properties["created"] == "2024-05-01T10:00:00+00:00"
        # Not set: still python-docx's template date, so left out.
        assert "modified" not in properties

    def test_a_python_pptx_file_has_no_dates(self, tmp_path):
        import pptx

        pptx.Presentation().save(tmp_path / "a.pptx")

        assert document_properties(tmp_path / "a.pptx") == {}

    def test_an_openpyxl_file_has_no_author_and_keeps_its_dates(self, tmp_path):
        import openpyxl

        openpyxl.Workbook().save(tmp_path / "a.xlsx")

        properties = document_properties(tmp_path / "a.xlsx")

        assert "author" not in properties
        assert {"created", "modified"} <= set(properties)

    @pytest.mark.parametrize("title", ["Word Document", "PowerPoint Presentation"])
    def test_a_generator_title_is_not_the_document_title(self, tmp_path, title):
        properties = document_properties(_package(tmp_path / "a.docx", title))

        assert "title" not in properties
        assert properties["author"] == "Jane Roe"
