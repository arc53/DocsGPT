"""The packaged cl100k_base ranks file must never get end-of-line conversion."""

import subprocess

import pytest

from docsgpt.utils import _CL100K_BASE_FILE

_REPO_ROOT = _CL100K_BASE_FILE.parents[3]


def test_ranks_file_is_not_converted_on_checkout() -> None:
    """With ``core.autocrlf=true`` a text file gets CRLFs and fails its checksum."""
    if not (_REPO_ROOT / ".git").exists():
        pytest.skip("not a Git checkout")

    result = subprocess.run(
        ["git", "check-attr", "text", "--", str(_CL100K_BASE_FILE.relative_to(_REPO_ROOT))],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip().endswith(": text: unset"), result.stdout
