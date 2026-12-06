"""The seeder loads the env file the app names, not whichever ``.env`` is nearest."""

import importlib.util
from pathlib import Path
from unittest.mock import patch

import docsgpt.seed.seeder


def _exec_seeder_copy() -> None:
    """Run the seeder module's top level again in a throwaway module.

    The copy is never put in ``sys.modules``, so the real
    ``docsgpt.seed.seeder`` that other tests patch is left alone.
    """
    spec = importlib.util.spec_from_file_location("_seeder_env_probe", docsgpt.seed.seeder.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


def test_seeder_loads_the_file_env_file_names(tmp_path, monkeypatch):
    env = tmp_path / "custom.env"
    env.write_text("")
    monkeypatch.setenv("DOCSGPT_ENV_FILE", str(env))

    # Patched so no file is read and nothing reaches os.environ.
    with patch("dotenv.load_dotenv") as load:
        _exec_seeder_copy()

    load.assert_called_once()
    args, kwargs = load.call_args
    path = args[0] if args else kwargs.get("dotenv_path")
    assert path is not None, "load_dotenv() with no path walks up to any .env"
    assert Path(path) == env


def test_seeder_uses_the_home_env_when_no_file_is_named(tmp_path, monkeypatch):
    monkeypatch.delenv("DOCSGPT_ENV_FILE", raising=False)
    monkeypatch.setenv("DOCSGPT_HOME", str(tmp_path))

    with patch("dotenv.load_dotenv") as load:
        _exec_seeder_copy()

    args, kwargs = load.call_args
    path = args[0] if args else kwargs.get("dotenv_path")
    assert path is not None
    assert Path(path) == tmp_path.resolve() / ".env"
