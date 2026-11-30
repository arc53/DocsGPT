"""The reader stops opening files once its token budget is reached."""

from pathlib import Path
from typing import Dict, List

import pytest

from docsgpt.parser.file.base_parser import BaseParser, DocumentParseError
from docsgpt.parser.file.bulk import SimpleDirectoryReader
from docsgpt.parser.ingest_limits import TokenBudget
from docsgpt.parser.tokenization import count_tokens_windowed


class _Parser(BaseParser):
    """Returns each file's text, recording which files it was asked to open."""

    def __init__(self) -> None:
        super().__init__()
        self.opened: List[str] = []
        self.broken: set = set()

    def _init_parser(self) -> Dict:
        return {}

    def parse_file(self, file: Path, errors: str = "ignore") -> str:
        self.opened.append(Path(file).name)
        if Path(file).name in self.broken:
            raise DocumentParseError("unreadable")
        return Path(file).read_text()


def _text(words: int) -> str:
    return "word " * words


def _folder(tmp_path: Path, sizes: Dict[str, int]) -> Path:
    for name, words in sizes.items():
        (tmp_path / name).write_text(_text(words))
    return tmp_path


def _reader(folder: Path, parser: _Parser, **kwargs) -> SimpleDirectoryReader:
    return SimpleDirectoryReader(
        input_dir=str(folder), file_extractor={".md": parser}, file_metadata=lambda name: {}, **kwargs,
    )


@pytest.mark.unit
class TestReaderBudget:
    def test_later_files_are_never_opened_once_the_budget_is_reached(self, tmp_path):
        folder = _folder(tmp_path, {"a.md": 40, "b.md": 40, "c.md": 40, "d.md": 40})
        each = count_tokens_windowed(_text(40))
        parser = _Parser()
        reader = _reader(folder, parser)
        budget = TokenBudget(each * 2 + 1)

        docs = reader.load_data(budget=budget)

        # ``c`` was read to learn it does not fit; ``d`` was never opened, so nothing OCR'd it.
        assert parser.opened == ["a.md", "b.md", "c.md"]
        assert [doc.extra_info["source"] for doc in docs] == ["a.md", "b.md"]
        assert [path.name for path in reader.over_budget] == ["c.md", "d.md"]
        assert reader.over_budget_tokens == {str((folder / "c.md").resolve()): each}
        assert budget.reached and budget.used == each * 2
        assert reader.failed_files == []

    def test_a_smaller_file_after_the_one_that_did_not_fit_stays_out(self, tmp_path):
        folder = _folder(tmp_path, {"a.md": 40, "b.md": 30, "c.md": 2})
        parser = _Parser()
        reader = _reader(folder, parser)

        # ``b`` would fit an empty budget, not what ``a`` left: reading stops there.
        reader.load_data(budget=TokenBudget(count_tokens_windowed(_text(40)) + 10))

        assert parser.opened == ["a.md", "b.md"]
        assert [path.name for path in reader.over_budget] == ["b.md", "c.md"]

    def test_a_file_over_the_whole_budget_does_not_keep_the_others_out(self, tmp_path):
        folder = _folder(tmp_path, {"a.md": 400, "b.md": 40, "c.md": 2})
        parser = _Parser()
        reader = _reader(folder, parser)
        budget = TokenBudget(count_tokens_windowed(_text(40)) + 10)

        docs = reader.load_data(budget=budget)

        # ``a`` alone is more than the budget could ever hold: it is left out and reading goes on.
        assert parser.opened == ["a.md", "b.md", "c.md"]
        assert [doc.extra_info["source"] for doc in docs] == ["b.md", "c.md"]
        assert [path.name for path in reader.over_budget] == ["a.md"]
        assert reader.over_budget_tokens == {str((folder / "a.md").resolve()): count_tokens_windowed(_text(400))}
        assert not budget.reached

    def test_everything_that_fits_is_read_as_without_a_budget(self, tmp_path):
        folder = _folder(tmp_path, {"a.md": 40, "b.md": 40})
        with_budget = _reader(folder, _Parser())
        docs = with_budget.load_data(budget=TokenBudget(10**6))
        plain = _reader(folder, _Parser()).load_data()
        assert [(d.text, d.extra_info) for d in docs] == [(d.text, d.extra_info) for d in plain]
        assert with_budget.over_budget == []

    def test_no_file_fitting_is_not_a_parse_failure(self, tmp_path):
        folder = _folder(tmp_path, {"a.md": 400, "b.md": 400})
        parser = _Parser()
        reader = _reader(folder, parser)
        assert reader.load_data(budget=TokenBudget(5)) == []
        # Each is too big on its own, so each was read to learn it.
        assert parser.opened == ["a.md", "b.md"]
        assert [path.name for path in reader.over_budget] == ["a.md", "b.md"]
        assert len(reader.over_budget_tokens) == 2

    def test_a_file_that_fails_takes_nothing_from_the_budget(self, tmp_path):
        folder = _folder(tmp_path, {"a.md": 40, "b.md": 40, "c.md": 40})
        parser = _Parser()
        parser.broken = {"a.md"}
        reader = _reader(folder, parser)
        budget = TokenBudget(count_tokens_windowed(_text(40)) * 2)

        docs = reader.load_data(budget=budget)

        assert [doc.extra_info["source"] for doc in docs] == ["b.md", "c.md"]
        assert [path.name for path, _ in reader.failed_files] == ["a.md"] and reader.over_budget == []


@pytest.mark.unit
class TestBeforeFile:
    def test_files_are_fetched_as_they_are_needed_and_not_past_the_budget(self, tmp_path):
        names = ["a.md", "b.md", "c.md", "d.md"]
        fetched: List[str] = []
        parser = _Parser()
        reader = SimpleDirectoryReader(
            input_files=[str(tmp_path / name) for name in names], file_extractor={".md": parser},
        )

        def fetch(path: Path) -> bool:
            fetched.append(path.name)
            path.write_text(_text(40))
            return True

        reader.load_data(budget=TokenBudget(count_tokens_windowed(_text(40)) * 2), before_file=fetch)

        assert fetched == ["a.md", "b.md", "c.md"] and parser.opened == ["a.md", "b.md", "c.md"]
        assert not (tmp_path / "d.md").exists()

    def test_a_file_that_could_not_be_fetched_is_passed_over(self, tmp_path):
        (tmp_path / "a.md").write_text("first")
        (tmp_path / "c.md").write_text("third")
        parser = _Parser()
        reader = SimpleDirectoryReader(
            input_files=[str(tmp_path / name) for name in ("a.md", "b.md", "c.md")], file_extractor={".md": parser},
        )

        docs = reader.load_data(before_file=lambda path: path.exists())

        assert parser.opened == ["a.md", "c.md"] and len(docs) == 2
        assert reader.failed_files == [] and reader.over_budget == []
