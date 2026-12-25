import os
import shutil
import subprocess
from pathlib import Path

import pytest

URI = "mysql://user:pass@host:2881/docs"


@pytest.fixture(params=["bash", "pwsh"])
def store_menu(tmp_path: Path, request: pytest.FixtureRequest) -> list[str]:
    """Run just the vector store menu in a temporary directory, without starting Docker."""
    shell = request.param
    if not shutil.which(shell) or (shell == "bash" and os.name == "nt"):
        pytest.skip(f"Requires {shell} on a supported platform")
    root = Path(__file__).resolve().parents[2]
    if shell == "bash":
        functions, marker, _ = (root / "setup.sh").read_text().partition("# Main script execution")
        assert marker
        (tmp_path / "setup.sh").write_text(functions + "\nconfigure_vector_store\n")
        return ["bash", "setup.sh"]

    # Get-PreviousEnvValue is defined after the main script starts, so load all function definitions.
    shutil.copy(root / "setup.ps1", tmp_path)
    return [
        "pwsh",
        "-NoProfile",
        "-Command",
        """
            $ErrorActionPreference = 'Stop'
            $ENV_FILE = Join-Path $PWD '.env'
            $COMPOSE_FILE = $COMPOSE_FILE_LOCAL = 'local'
            foreach ($statement in (Get-Command ./setup.ps1).ScriptBlock.Ast.EndBlock.Statements) {
                if ($statement -is [System.Management.Automation.Language.FunctionDefinitionAst]) {
                    . ([scriptblock]::Create($statement.Extent.Text))
                }
            }
            Configure-VectorStore
        """,
    ]


@pytest.mark.parametrize(
    ("saved", "answers"),
    [
        ("", f"\n   \n{URI}"),
        ("OCEANBASE_URI=\n", f"\n{URI}"),
        ("OCEANBASE_URI='   '\n", f"\n{URI}"),
        (f"OCEANBASE_URI={URI}\n", ""),
    ],
)
def test_oceanbase_setup_requires_uri(tmp_path: Path, store_menu: list[str], saved: str, answers: str) -> None:
    """Repeat the prompt on blank input unless a URI is already saved."""
    env_file = tmp_path / ".env"
    env_file.write_text("VECTOR_STORE=pgvector\n" + saved)
    subprocess.run(
        store_menu,
        cwd=tmp_path,
        input=f"7\n{answers}\nnew_chunks\n",
        text=True,
        check=True,
        timeout=10,
        stdout=subprocess.DEVNULL,
    )
    lines = env_file.read_text(encoding="utf-8-sig").splitlines()
    assert [line for line in lines if line.startswith("VECTOR_STORE=")] == ["VECTOR_STORE=oceanbase"]
    assert [line for line in lines if line.startswith("OCEANBASE_URI=")] == [f"OCEANBASE_URI={URI}"]
    assert "OCEANBASE_TABLE_NAME=new_chunks" in lines


def test_oceanbase_setup_stops_without_uri(tmp_path: Path, store_menu: list[str]) -> None:
    """Ending input at the required prompt must not leave a broken OceanBase selection."""
    env_file = tmp_path / ".env"
    env_file.write_text("VECTOR_STORE=pgvector\n")
    result = subprocess.run(store_menu, cwd=tmp_path, input="7\n\n", text=True, capture_output=True, timeout=10)
    assert result.returncode == 1
    assert "input ended" in result.stdout + result.stderr
    assert env_file.read_text() == "VECTOR_STORE=pgvector\n"


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="Requires Bash and POSIX shell commands")
@pytest.mark.parametrize("new_uri", ["", "mysql://user:pass@new-host:2881/docs"])
@pytest.mark.parametrize("new_table", ["", "new_chunks"])
def test_oceanbase_setup_preserves_unedited_settings(tmp_path: Path, new_uri: str, new_table: str) -> None:
    """Keep a single entry for each setting and reuse its previous value on Enter."""
    setup = shutil.copy(Path(__file__).resolve().parents[2] / "setup.sh", tmp_path)
    original = "mysql://user:pass@old-host:2881/docs"
    env_file = tmp_path / ".env"
    env_file.write_text(f"VECTOR_STORE=oceanbase\nOCEANBASE_URI={original}\nOCEANBASE_TABLE_NAME=old_chunks\n")

    # Exercise the real menus without starting services or waiting for terminal animations.
    for name in ("docker", "sleep", "clear", "tput"):
        stub = tmp_path / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    subprocess.run(
        ["bash", setup],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        input=f"y\n5\nn\ny\n1\n7\n{new_uri}\n{new_table}\ns\n",
        text=True,
        check=True,
        timeout=10,
        stdout=subprocess.DEVNULL,
    )

    lines = env_file.read_text().splitlines()
    assert [line for line in lines if line.startswith("OCEANBASE_URI=")] == [f"OCEANBASE_URI={new_uri or original}"]
    assert [line for line in lines if line.startswith("OCEANBASE_TABLE_NAME=")] == [
        f"OCEANBASE_TABLE_NAME={new_table or 'old_chunks'}"
    ]
