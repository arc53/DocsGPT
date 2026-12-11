import os
import shutil
import subprocess
from pathlib import Path

import pytest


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
