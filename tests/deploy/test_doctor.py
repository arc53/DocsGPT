"""`docsgpt doctor`, `restart`, following native logs, and settings that apply themselves."""

import argparse
import re
import socket
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from docsgpt.deploy import commands, envfile
from docsgpt.deploy.docker import DeployError

from .test_commands import FakeDocker, _context, _run
from .test_native import FakeServices, _names, _native_context


def _installed_native(tmp_path, services):
    argv = ["up", "--native", "--dir", str(tmp_path), "--yes", "--postgres-uri", "postgresql://localhost/d"]
    assert _run(argv, _native_context(services)) == 0


class TestDevCommand:
    @pytest.fixture(autouse=True)
    def _never_leave(self, monkeypatch):
        """``leave`` flushes the real stdout and can ``os._exit``, which would end pytest itself with status 0."""
        from docsgpt.deploy import dev as dev_module

        monkeypatch.setattr(dev_module, "leave", lambda *args, **kwargs: pytest.fail("reached dev.leave"))
        monkeypatch.setattr(dev_module.os, "_exit", lambda code: pytest.fail("reached os._exit"))

    def _checkout(self, monkeypatch, tmp_path):
        from docsgpt.core import paths

        monkeypatch.setattr(paths, "checkout_root", lambda: tmp_path)

    def _free_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    def test_an_installed_package_is_pointed_at_native_mode(self, monkeypatch):
        """`dev` runs the code you are editing; there is none to edit outside a checkout."""
        from docsgpt.core import paths

        monkeypatch.setattr(paths, "checkout_root", lambda: None)
        with pytest.raises(DeployError, match="source checkout"):
            _run(["dev"], _context())

    def test_a_busy_port_is_refused_before_anything_starts(self, monkeypatch, tmp_path):
        from docsgpt.deploy import dev as dev_module

        self._checkout(monkeypatch, tmp_path)
        started = []
        monkeypatch.setattr(dev_module, "session", lambda children, **kwargs: started.append(children) or 0)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
            held.bind(("127.0.0.1", 0))
            held.listen(1)
            port = held.getsockname()[1]
            with pytest.raises(DeployError, match="already in use"):
                _run(["dev", "--port", str(port)], _context())
        assert started == [], "nothing is spawned when the port is taken"

    @pytest.mark.parametrize("port", ["0", "-1", "70000"])
    def test_a_port_argparse_accepts_but_a_socket_cannot_use(self, monkeypatch, tmp_path, port):
        """argparse takes any integer: 0 would serve on an ephemeral port while printing 0."""
        from docsgpt.deploy import dev as dev_module

        self._checkout(monkeypatch, tmp_path)
        started = []
        monkeypatch.setattr(dev_module, "session", lambda children, **kwargs: started.append(children) or 0)
        with pytest.raises(DeployError, match="not a port number"):
            _run(["dev", "--port", port], _context())
        assert started == []

    def test_a_busy_mock_llm_port_is_refused_before_anything_starts(self, monkeypatch, tmp_path):
        """It starts first and the rest are pointed at it, so a clash cannot wait until spawn time."""
        from docsgpt.deploy import dev as dev_module

        self._checkout(monkeypatch, tmp_path)
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "mock_llm.py").write_text("", encoding="utf-8")
        started = []
        monkeypatch.setattr(dev_module, "session", lambda children, **kwargs: started.append(children) or 0)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
            held.bind(("127.0.0.1", 0))
            held.listen(1)
            monkeypatch.setattr(dev_module, "MOCK_LLM_PORT", held.getsockname()[1])
            with pytest.raises(DeployError, match="mock LLM cannot bind"):
                _run(["dev", "--mock-llm", "--port", str(self._free_port())], _context())
        assert started == [], "nothing is spawned when the mock LLM has nowhere to listen"

    def test_the_api_cannot_be_given_the_mock_llm_port(self, monkeypatch, tmp_path):
        """Both free-port checks pass here: the port is free, and then two children want it."""
        from docsgpt.deploy import dev as dev_module

        self._checkout(monkeypatch, tmp_path)
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "mock_llm.py").write_text("", encoding="utf-8")
        started = []
        monkeypatch.setattr(dev_module, "session", lambda children, **kwargs: started.append(children) or 0)
        monkeypatch.setattr(dev_module, "MOCK_LLM_PORT", self._free_port())
        with pytest.raises(DeployError, match="mock LLM listens"):
            _run(["dev", "--mock-llm", "--port", str(dev_module.MOCK_LLM_PORT)], _context())
        assert started == [], "nothing is spawned when the two would collide"

    def test_it_runs_the_children_it_planned_and_says_where(self, monkeypatch, tmp_path, capsys):
        from docsgpt.deploy import dev as dev_module

        self._checkout(monkeypatch, tmp_path)
        monkeypatch.setattr("docsgpt.cli.needs_analytics_worker", lambda platform=None: False)
        started = []
        monkeypatch.setattr(dev_module, "session", lambda children, **kwargs: started.append(children) or 0)
        port = self._free_port()
        assert _run(["dev", "--port", str(port)], _context()) == 0
        assert [child.name for child in started[0]] == ["api", "worker"]
        printed = capsys.readouterr().out
        assert f"http://127.0.0.1:{port}" in printed
        assert "Ctrl-C" in printed


class TestRestart:
    def test_it_stops_and_starts_both_without_touching_settings(self, tmp_path):
        services = FakeServices()
        _installed_native(tmp_path, services)
        before = (tmp_path / ".env").read_text(encoding="utf-8")
        services.started.clear()
        services.stopped.clear()

        assert _run(["restart", "--dir", str(tmp_path)], _native_context(services)) == 0
        assert services.stopped == list(reversed(_names(tmp_path))), "the worker goes down first"
        assert services.started == list(_names(tmp_path))
        assert (tmp_path / ".env").read_text(encoding="utf-8") == before

    def test_one_service_by_its_short_name(self, tmp_path):
        services = FakeServices()
        _installed_native(tmp_path, services)
        services.started.clear()
        assert _run(["restart", "api", "--dir", str(tmp_path)], _native_context(services)) == 0
        assert services.started == [_names(tmp_path)[0]]

    def test_a_name_this_install_does_not_have(self, tmp_path):
        services = FakeServices()
        _installed_native(tmp_path, services)
        with pytest.raises(DeployError, match="not a service"):
            _run(["restart", "frontend", "--dir", str(tmp_path)], _native_context(services))

    def test_a_docker_install_restarts_its_containers(self, tmp_path):
        assert _run(["up", "--yes", "--dir", str(tmp_path)], _context()) == 0
        docker = FakeDocker()
        assert _run(["restart", "--dir", str(tmp_path)], _context(docker)) == 0
        assert ["restart"] in [args for _, args in docker.calls]


class TestEnvApplies:
    def test_a_running_native_install_restarts_itself(self, tmp_path, capsys):
        """The old advice was to run `docsgpt up` again, which reruns migrations to change one value."""
        services = FakeServices()
        _installed_native(tmp_path, services)
        services.started.clear()

        argv = ["env", "--dir", str(tmp_path), "set", "LLM_NAME=gpt-4o"]
        assert _run(argv, _native_context(services)) == 0
        assert envfile.read(tmp_path / ".env")["LLM_NAME"] == "gpt-4o"
        assert services.started == list(_names(tmp_path))
        assert "Restarted" in capsys.readouterr().out

    def test_no_restart_leaves_the_services_alone(self, tmp_path, capsys):
        services = FakeServices()
        _installed_native(tmp_path, services)
        services.started.clear()

        argv = ["env", "--dir", str(tmp_path), "set", "LLM_NAME=gpt-4o", "--no-restart"]
        assert _run(argv, _native_context(services)) == 0
        assert services.started == []
        assert "docsgpt up" in capsys.readouterr().out

    def test_a_stopped_install_is_not_started_by_a_settings_change(self, tmp_path):
        services = FakeServices()
        _installed_native(tmp_path, services)
        for name in _names(tmp_path):
            services.stop(name)
        services.started.clear()

        argv = ["env", "--dir", str(tmp_path), "set", "LLM_NAME=gpt-4o"]
        assert _run(argv, _native_context(services)) == 0
        assert services.started == [], "changing a setting does not start a stopped install"


class TestFollowLogs:
    def test_it_prints_lines_written_after_it_started(self, tmp_path, capsys, monkeypatch):
        logs = tmp_path / "logs"
        logs.mkdir()
        (logs / "api.log").write_text("old line\n", encoding="utf-8")

        rounds = {"n": 0}

        def sleep(_):
            rounds["n"] += 1
            if rounds["n"] == 1:
                (logs / "api.log").open("a", encoding="utf-8").write("new line\n")
                return
            raise KeyboardInterrupt

        monkeypatch.setattr(commands.time, "sleep", sleep)
        assert commands._follow(logs, ["api"]) == 0
        printed = capsys.readouterr().out
        assert "api    | new line" in printed
        assert "old line" not in printed, "it starts at the end, like tail -f"


class TestLogsTransition:
    def test_a_line_written_between_the_read_and_the_follow_is_not_lost(self, tmp_path, capsys, monkeypatch):
        """The read and the follow used to open the file twice, and whatever landed between was gone."""
        services = FakeServices()
        argv = ["up", "--native", "--dir", str(tmp_path), "--yes", "--postgres-uri", "postgresql://localhost/d"]
        assert _run(argv, _native_context(services)) == 0
        logs = tmp_path / "logs"
        (logs / "api.log").write_text("first\n", encoding="utf-8")

        def sleep(_):
            raise KeyboardInterrupt

        original = commands._follow

        def follow(logs_dir, wanted, handles=None):
            # Written after the read, before following starts.
            (logs / "api.log").open("a", encoding="utf-8").write("during\n")
            monkeypatch.setattr(commands.time, "sleep", sleep)
            return original(logs_dir, wanted, handles)

        monkeypatch.setattr(commands, "_follow", follow)
        assert _run(["logs", "-f", "api", "--dir", str(tmp_path)], _native_context(services)) == 0
        printed = capsys.readouterr().out
        assert "first" in printed
        assert "during" in printed, "the line written during the handover has to appear"


class TestChecks:
    def test_the_public_api_needs_no_key(self):
        check = commands._check_provider({"LLM_PROVIDER": "docsgpt"})
        assert check.level == "ok"

    def test_a_provider_without_a_key_is_a_problem(self):
        check = commands._check_provider({"LLM_PROVIDER": "openai"})
        assert check.level == "fail"
        assert "API_KEY" in check.detail

    @pytest.mark.parametrize("key", ["  ", "None", " none "])
    @pytest.mark.parametrize(
        ("provider", "name"), [("anthropic", "API_KEY"), ("openai_compatible", "DEEPSEEK_API_KEY")]
    )
    def test_unset_key_is_not_a_working_provider(self, key, provider, name):
        env = {"LLM_PROVIDER": provider, name: key}
        assert commands._check_provider(env).level == commands._check_model(env).level == "fail"

    def test_unrelated_provider_key_does_not_pass_the_check(self):
        check = commands._check_provider({"LLM_PROVIDER": "anthropic", "OPENAI_API_KEY": "sk"})
        assert check.level == "fail"

    def test_unknown_provider_with_generic_key_does_not_pass(self):
        check = commands._check_provider({"LLM_PROVIDER": "opeani", "API_KEY": "sk"})
        assert check.level == "fail"

    def test_a_keyless_local_server_needs_a_name_and_endpoint(self):
        env = {"LLM_PROVIDER": "openai", "OPENAI_BASE_URL": "http://localhost:11434/v1", "LLM_NAME": "local"}
        assert commands._check_provider(env).level == commands._check_model(env).level == "ok"
        env["OPENAI_BASE_URL"] = "https://"
        assert commands._check_provider(env).level == commands._check_model(env).level == "fail"

    @pytest.mark.parametrize("url", ["None", " nOnE ", "  ", ""])
    def test_unset_endpoint_uses_native_openai(self, url: str) -> None:
        """The provider and default model checks agree when the settings file has an unset URL."""
        env = {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "sk-test", "OPENAI_BASE_URL": url}
        provider = commands._check_provider(env)
        model = commands._check_model(env)
        assert provider.level == model.level == "ok"
        assert provider.detail == "openai" and "(openai)" in model.detail

    def test_local_endpoint_and_name_follow_optional_string_settings(self) -> None:
        """Strip a configured URL and treat the placeholder name as missing."""
        env = {"LLM_PROVIDER": "openai", "OPENAI_BASE_URL": "  http://localhost:8090/v1  ", "LLM_NAME": "local"}
        assert commands._check_provider(env).level == commands._check_model(env).level == "ok"
        env["LLM_NAME"] = " None "
        assert commands._check_provider(env).level == commands._check_model(env).level == "fail"

    @pytest.mark.parametrize(
        ("provider", "key_name"),
        [("openai", "API_KEY"), ("openai_compatible", "OPENAI_API_KEY"), ("docsgpt", "API_KEY")],
    )
    def test_keyed_http_endpoint_uses_the_service_plaintext_policy(
        self, monkeypatch: pytest.MonkeyPatch, provider: str, key_name: str
    ) -> None:
        """A shell or process override cannot authorize the service's configured key."""
        from docsgpt.core.settings import settings

        env = {
            "LLM_PROVIDER": provider, "LLM_NAME": "served", key_name: "service-key",
            "OPENAI_BASE_URL": "http://account:secret@llm.example.com/v1",
        }
        monkeypatch.setenv("LLM_ALLOW_PLAINTEXT_ENDPOINTS", "true")
        monkeypatch.setattr(settings, "LLM_ALLOW_PLAINTEXT_ENDPOINTS", True)
        for check in (commands._check_provider(env), commands._check_model(env)):
            assert check.level == "fail"
            assert "HTTPS" in check.detail and "LLM_ALLOW_PLAINTEXT_ENDPOINTS" in check.detail
            assert all(value not in check.detail for value in ("service-key", "account", "secret"))

        monkeypatch.setenv("LLM_ALLOW_PLAINTEXT_ENDPOINTS", "false")
        monkeypatch.setattr(settings, "LLM_ALLOW_PLAINTEXT_ENDPOINTS", False)
        env["LLM_ALLOW_PLAINTEXT_ENDPOINTS"] = "on"
        assert commands._check_provider(env).level == commands._check_model(env).level == "ok"

    def test_invalid_plaintext_override_is_reported(self) -> None:
        """An invalid exception cannot authorize a key or make doctor raise."""
        env = {
            "LLM_PROVIDER": "openai", "LLM_NAME": "served", "API_KEY": "service-key",
            "OPENAI_BASE_URL": "http://llm.example.com/v1", "LLM_ALLOW_PLAINTEXT_ENDPOINTS": "invalid",
        }
        for check in (commands._check_provider(env), commands._check_model(env)):
            assert check.level == "fail" and "LLM_ALLOW_PLAINTEXT_ENDPOINTS" in check.detail

    @pytest.mark.parametrize(
        ("url", "key"), [("http://ollama:11434/v1", "sk-local"), ("http://llm.example.com/v1", " None ")]
    )
    def test_local_or_keyless_http_endpoint_is_allowed(self, url: str, key: str) -> None:
        """The HTTP rule only restricts sending deployment keys to nonlocal hosts."""
        env = {"LLM_PROVIDER": "openai", "API_KEY": key, "OPENAI_BASE_URL": url, "LLM_NAME": "served"}
        assert commands._check_provider(env).level == commands._check_model(env).level == "ok"

    def test_model_proxy_checks_the_provider_key_and_selected_url(self, tmp_path: Path) -> None:
        """A per-model proxy uses the provider key even when the catalog row has no key of its own."""
        (tmp_path / "google.yaml").write_text(
            "provider: google\nmodels:\n  - id: proxied\n    base_url: http://llm.example.com/gemini\n"
        )
        env = {
            "LLM_PROVIDER": "google", "GOOGLE_API_KEY": "g", "MODELS_CONFIG_DIR": str(tmp_path), "LLM_NAME": "proxied"
        }
        check = commands._check_model(env)
        assert check.level == "fail" and "LLM_ALLOW_PLAINTEXT_ENDPOINTS" in check.detail
        env["LLM_ALLOW_PLAINTEXT_ENDPOINTS"] = "true"
        assert commands._check_model(env).level == "ok"

    def test_a_provider_with_a_key_and_a_base_url(self):
        check = commands._check_provider(
            {"LLM_PROVIDER": "openai", "API_KEY": "x", "OPENAI_BASE_URL": "http://localhost:8090/v1"}
        )
        assert check.level == "ok"
        assert "8090" in check.detail

    def test_a_provider_base_url_is_printed_without_its_credentials(self):
        """An OpenAI-compatible endpoint can carry userinfo, and doctor prints its detail."""
        url = "https://someone:sEcReTtOkEn@models.example.com/v1"
        check = commands._check_provider({"LLM_PROVIDER": "openai", "API_KEY": "x", "OPENAI_BASE_URL": url})
        assert check.level == "ok"
        assert "sEcReTtOkEn" not in check.detail
        assert "someone" not in check.detail
        # Compared with what the sanitiser produced rather than a host substring, which is both the
        # real contract and the pattern CodeQL warns about.
        assert check.detail == f"openai at {commands._endpoint(url)}"

    def test_a_provider_specific_key_counts_as_a_key(self):
        check = commands._check_provider({"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "ak"})
        assert check.level == "ok"

    def test_the_hosted_default_model_is_fine_when_chosen(self):
        check = commands._check_model({"LLM_PROVIDER": "docsgpt"})
        assert check.level == "ok"
        assert "docsgpt-local" in check.detail

    def test_the_default_model_is_the_chosen_providers(self):
        check = commands._check_model({"LLM_PROVIDER": "openai", "API_KEY": "sk-test"})
        assert check.level == "ok"
        assert "gpt-5.5" in check.detail and "openai" in check.detail

    def test_a_provider_without_a_default_fails_even_with_a_populated_catalog(self):
        check = commands._check_model({"LLM_PROVIDER": "anthropic", "OPENAI_API_KEY": "sk"})
        assert check.level == "fail"
        assert "no default model" in check.detail
        assert "ANTHROPIC_API_KEY" in check.detail

    def test_ambiguous_compatible_endpoints_need_a_name(self):
        check = commands._check_model(
            {"LLM_PROVIDER": "openai_compatible", "DEEPSEEK_API_KEY": "a", "ZAI_API_KEY": "b"}
        )
        assert check.level == "fail" and "LLM_NAME" in check.detail

    def test_a_shell_only_compatible_key_does_not_make_the_service_usable(self, monkeypatch):
        monkeypatch.setenv("DEEPSEEK_API_KEY", "shell-only")
        check = commands._check_model({"LLM_PROVIDER": "openai_compatible", "LLM_NAME": "deepseek-v4-flash"})
        assert check.level == "fail"

    def test_unavailable_llm_name_fails(self):
        check = commands._check_model({"LLM_PROVIDER": "openai", "API_KEY": "sk", "LLM_NAME": "gpt-4o"})
        assert check.level == "fail"
        assert "gpt-4o" in check.detail

    def test_a_hosted_ocr_endpoint_without_a_rate_is_a_warning(self):
        ocr = {"OCR_ENABLED": "true", "OCR_ENGINE": "deepseek", "OCR_DEEPSEEK_API_KEY": "k"}
        unpriced = commands._check_model({
            "LLM_PROVIDER": "docsgpt", **ocr, "OCR_DEEPSEEK_PROVIDER": "deepinfra",
            "OCR_DEEPSEEK_MODEL": "deepseek-ai/DeepSeek-OCR-9",
        })
        assert unpriced.level == "warn"
        assert "deepinfra/deepseek-ai/DeepSeek-OCR-9" in unpriced.detail and "cost 0" in unpriced.detail
        for provider in ("novita", "deepinfra"):
            priced = commands._check_model({"LLM_PROVIDER": "docsgpt", **ocr, "OCR_DEEPSEEK_PROVIDER": provider})
            assert priced.level == "ok"

    def test_no_model_at_all_fails(self):
        check = commands._check_model({"LLM_PROVIDER": "openai", "OPENAI_BASE_URL": "http://localhost:11434/v1"})
        assert check.level == "fail"
        assert "LLM_NAME" in check.detail

    def test_only_the_settings_file_counts(self, monkeypatch):
        """A key in the shell running doctor is not a key the service has."""
        import os

        monkeypatch.setenv("ANTHROPIC_API_KEY", "from-the-shell")
        check = commands._check_model({"LLM_PROVIDER": "anthropic"})
        assert check.level == "fail"
        assert os.environ["ANTHROPIC_API_KEY"] == "from-the-shell"

    def test_invalid_settings_are_reported_not_raised(self):
        check = commands._check_model({"VECTOR_STORE": "not-a-store"})
        assert check.level == "fail"

    def test_a_catalog_key_counts_for_openai_compatible(self):
        """DEEPSEEK_API_KEY is the key an openai_compatible catalog names in api_key_env."""
        check = commands._check_provider({"LLM_PROVIDER": "openai_compatible", "DEEPSEEK_API_KEY": "dk"})
        assert check.level == "ok"

    def test_openai_compatible_without_any_catalog_key_is_a_problem(self):
        check = commands._check_provider({"LLM_PROVIDER": "openai_compatible"})
        assert check.level == "fail"

    def test_openai_compatible_with_a_keyless_catalog_needs_no_key(self, tmp_path):
        """A model YAML without api_key_env describes a server that takes no key; its models always load."""
        (tmp_path / "local.yaml").write_text(
            "provider: openai_compatible\n"
            "display_provider: local\n"
            "base_url: http://localhost:8000/v1\n"
            "models:\n"
            "  - id: local-model\n"
            "    display_name: Local model\n"
        )
        env = {"LLM_PROVIDER": "openai_compatible", "MODELS_CONFIG_DIR": str(tmp_path)}
        check = commands._check_provider(env)
        assert check.level == "ok"

    def test_openai_compatible_with_a_local_endpoint_needs_no_catalog_key(self):
        """OPENAI_BASE_URL plus LLM_NAME registers the server's models without any model YAML."""
        env = {"LLM_PROVIDER": "openai_compatible", "OPENAI_BASE_URL": "http://localhost:11434/v1", "LLM_NAME": "llama3"}
        check = commands._check_provider(env)
        assert check.level == "ok"
        assert "localhost:11434" in check.detail

    def test_openai_compatible_with_a_base_url_but_no_model_name_is_still_a_problem(self):
        check = commands._check_provider({"LLM_PROVIDER": "openai_compatible", "OPENAI_BASE_URL": "http://h:1/v1"})
        assert check.level == "fail"

    def test_the_provider_check_survives_settings_that_do_not_load(self):
        check = commands._check_provider({"LLM_PROVIDER": "openai", "API_KEY": "x", "VECTOR_STORE": "lancedb"})
        assert check.level == "ok"

    def test_services_are_named_for_the_install(self, tmp_path):
        names = _names(tmp_path)
        assert commands._chosen_services(names, []) == list(names)
        assert commands._chosen_services(names, ["worker"]) == [names[1]]
        assert commands._chosen_services(names, [names[0]]) == [names[0]]


class FakeCursor:
    """Answers doctor's queries in order: server version, whether the table is there, then what is in it.

    ``revision`` is one revision, several (a list), or None for an empty table.
    """

    def __init__(self, version, table, revision, schema=("public", True, True, False)):
        revisions = list(revision) if isinstance(revision, list) else [revision] if revision else []
        # With no revision, the last query asks where alembic would create its tables, and whether the role may.
        self.answers = [(version,), (table,)] + ([[(name,) for name in revisions]] if table else [])
        self.answers += [] if revisions else [schema]
        self.given = 0
        self.statements = []

    def execute(self, statement):
        self.statements.append(statement)

    def fetchone(self):
        answer = self.answers[self.given]
        self.given += 1
        return answer

    fetchall = fetchone

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False


def _postgres_answering(
    monkeypatch, version="16.2", table="alembic_version", revision="0031_x", head="0031_x", known=("0031_x",),
    schema=("public", True, True, False),
):
    import psycopg

    cursor = FakeCursor(version, table, revision, schema)
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: FakeConnection(cursor))
    monkeypatch.setattr(commands, "_migration_head", lambda: head)
    monkeypatch.setattr(commands, "_revision_known", lambda name: name in known)
    return cursor


class TestPostgresCheck:
    def test_at_head(self, monkeypatch):
        _postgres_answering(monkeypatch)
        check = commands._check_postgres("postgresql://localhost/d")
        assert check.level == "ok"
        assert "16.2" in check.detail and "0031_x" in check.detail

    def test_both_queries_resolve_the_same_table(self, monkeypatch):
        """Alembic sets no version_table_schema, so the table follows search_path; asserting a
        schema in one query and not the other is how doctor called a migrated database empty."""
        cursor = _postgres_answering(monkeypatch)
        commands._check_postgres("postgresql://localhost/d")
        looked_up = [statement for statement in cursor.statements if "to_regclass" in statement]
        read = [statement for statement in cursor.statements if "version_num" in statement]
        assert looked_up and read
        assert all("public." not in statement for statement in looked_up + read), (
            "neither query may pin a schema alembic never promised"
        )

    @pytest.mark.parametrize("env", [{}, {"AUTO_MIGRATE": "true"}, {"AUTO_MIGRATE": "1"}])
    def test_an_empty_database_is_migrated_on_start(self, monkeypatch, env):
        """The commonest first-run state: the database exists, nothing has been migrated into it yet, and the
        backend migrates it when it starts (``AUTO_MIGRATE`` is on unless the settings file turns it off)."""
        _postgres_answering(monkeypatch, table=None, revision=None)
        check = commands._check_postgres("postgresql://localhost/d", env)
        assert check.level == "warn"
        assert "no schema yet" in check.detail
        assert "migrates it on start" in check.detail and "docsgpt migrate" in check.detail

    @pytest.mark.parametrize("off", ["false", "0", "off", "No"])
    def test_an_empty_database_fails_while_auto_migrate_is_off(self, monkeypatch, off):
        """Nothing will migrate it: production runs this way, and runs ``docsgpt migrate`` itself."""
        _postgres_answering(monkeypatch, table=None, revision=None)
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": off})
        assert check.level == "fail"
        assert "no schema yet" in check.detail
        assert "AUTO_MIGRATE is off" in check.detail and "docsgpt migrate" in check.detail

    @pytest.mark.parametrize("value", ["", "disabled", " false ", "2"])
    def test_an_auto_migrate_the_backend_cannot_read_fails(self, monkeypatch, value):
        """The backend's settings reject these and it does not start, so nothing will migrate the database."""
        _postgres_answering(monkeypatch, table=None, revision=None)
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": value})
        assert check.level == "fail"
        assert f"AUTO_MIGRATE is not a boolean: {value!r}" in check.detail

    @pytest.mark.parametrize("value", ["", "disabled", " false ", "2"])
    def test_a_behind_schema_with_an_unreadable_auto_migrate_fails(self, monkeypatch, value):
        _postgres_answering(monkeypatch, revision="0029_old", head="0031_x", known=("0029_old", "0031_x"))
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": value})
        assert check.level == "fail"
        assert f"AUTO_MIGRATE is not a boolean: {value!r}" in check.detail

    @pytest.mark.parametrize("setting", ["AUTO_CREATE_DB", "AUTO_MIGRATE"])
    @pytest.mark.parametrize("value", ["", "disabled", " false ", "2"])
    def test_a_database_at_head_still_fails_a_setting_the_backend_cannot_read(self, monkeypatch, setting, value):
        """The schema is current, but the backend's settings reject the value, so it does not start."""
        _postgres_answering(monkeypatch)
        check = commands._check_postgres("postgresql://localhost/d", {setting: value})
        assert check.level == "fail"
        assert f"{setting} is not a boolean: {value!r}" in check.detail

    def test_an_empty_schema_fails_when_this_install_cannot_read_its_migrations(self, monkeypatch):
        """Startup migrates with the same migration scripts; without them it cannot, whatever AUTO_MIGRATE says."""
        _postgres_answering(monkeypatch, table=None, revision=None, head=None)
        check = commands._check_postgres("postgresql://localhost/d", {})
        assert check.level == "fail"
        assert "no schema yet" in check.detail and "migrates it on start" not in check.detail

    @pytest.mark.parametrize("key", ["auto_migrate", "Auto_Migrate"])
    def test_the_setting_is_found_whatever_the_case_of_its_name(self, monkeypatch, key):
        """The backend's settings match names case-insensitively, so ``auto_migrate=false`` turns it off."""
        _postgres_answering(monkeypatch, table=None, revision=None)
        check = commands._check_postgres("postgresql://localhost/d", {key: "false"})
        assert check.level == "fail"
        assert "AUTO_MIGRATE is off" in check.detail

    @pytest.mark.parametrize("value", ["yes", "on", "TRUE", "1"])
    def test_every_spelling_the_backend_reads_as_on_is_on(self, monkeypatch, value):
        _postgres_answering(monkeypatch, table=None, revision=None)
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": value})
        assert check.level == "warn"

    def test_an_empty_alembic_table_counts_as_no_schema(self, monkeypatch):
        _postgres_answering(monkeypatch, revision=None)
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "false"})
        assert check.level == "fail"
        assert "no schema yet" in check.detail

    def test_a_schema_behind_this_version_is_migrated_on_start(self, monkeypatch):
        _postgres_answering(monkeypatch, revision="0029_old", head="0031_x", known=("0029_old", "0031_x"))
        check = commands._check_postgres("postgresql://localhost/d", {})
        assert check.level == "warn"
        assert "0029_old" in check.detail and "0031_x" in check.detail and "behind" in check.detail
        assert "migrates it on start" in check.detail and "docsgpt migrate" in check.detail

    def test_a_schema_behind_this_version_fails_while_auto_migrate_is_off(self, monkeypatch):
        _postgres_answering(monkeypatch, revision="0029_old", head="0031_x", known=("0029_old", "0031_x"))
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "false"})
        assert check.level == "fail"
        assert "0029_old" in check.detail and "0031_x" in check.detail and "behind" in check.detail
        assert "AUTO_MIGRATE is off" in check.detail and "docsgpt migrate" in check.detail

    @pytest.mark.parametrize("auto_migrate", ["true", "false"])
    def test_an_empty_schema_the_role_may_not_create_tables_in_fails(self, monkeypatch, auto_migrate):
        """PostgreSQL 15 and later no longer let every role create tables in ``public``; migrating would fail."""
        _postgres_answering(monkeypatch, table=None, revision=None, schema=("public", False, True, False))
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": auto_migrate})
        assert check.level == "fail"
        assert 'may not create tables in schema "public"' in check.detail
        assert "migrates it on start" not in check.detail

    def test_an_empty_alembic_table_the_role_may_not_create_tables_beside_fails(self, monkeypatch):
        """The first migration still creates every other table there."""
        _postgres_answering(monkeypatch, revision=None, schema=("public", False, True, False))
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "true"})
        assert check.level == "fail"
        assert 'may not create tables in schema "public"' in check.detail

    def test_an_empty_schema_the_role_may_not_create_the_extensions_for_fails(self, monkeypatch):
        """The first migration creates pgcrypto and citext, which takes CREATE on the database itself."""
        _postgres_answering(monkeypatch, table=None, revision=None, schema=("public", True, False, False))
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "true"})
        assert check.level == "fail"
        assert "pgcrypto" in check.detail and "CREATE on the database" in check.detail

    def test_a_citext_the_search_path_does_not_reach_fails(self, monkeypatch):
        """The first migration skips an installed extension, then names the CITEXT type unqualified."""
        _postgres_answering(monkeypatch, table=None, revision=None, schema=("public", True, True, True))
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "true"})
        assert check.level == "fail"
        assert "citext" in check.detail and "search_path" in check.detail

    def test_an_empty_schema_with_no_schema_on_the_search_path_fails(self, monkeypatch):
        _postgres_answering(monkeypatch, table=None, revision=None, schema=(None, None, True, False))
        check = commands._check_postgres("postgresql://localhost/d", {})
        assert check.level == "fail"
        assert "search_path" in check.detail

    def test_an_unknown_revision_among_several_fails(self, monkeypatch):
        """``alembic_version`` holds a row per branch; one this version does not know stops the migration."""
        _postgres_answering(monkeypatch, revision=["0029_old", "0040_newer"], head="0031_x",
                            known=("0029_old", "0031_x"))
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "true"})
        assert check.level == "fail"
        assert "0040_newer" in check.detail and "does not know" in check.detail

    @pytest.mark.parametrize("auto_migrate", ["true", "false"])
    def test_a_revision_this_version_does_not_know_fails(self, monkeypatch, auto_migrate):
        """Migrated by a newer version, or by another branch: migrating on start cannot fix it."""
        _postgres_answering(monkeypatch, revision="0040_newer", head="0031_x", known=("0029_old", "0031_x"))
        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": auto_migrate})
        assert check.level == "fail"
        assert "0040_newer" in check.detail and "0031_x" in check.detail
        assert "does not know" in check.detail
        assert "migrates it on start" not in check.detail

    def test_a_database_that_does_not_answer(self, monkeypatch):
        import psycopg

        def refuse(*args, **kwargs):
            raise psycopg.OperationalError("connection refused")

        monkeypatch.setattr(psycopg, "connect", refuse)
        check = commands._check_postgres("postgresql://localhost/d")
        assert check.level == "fail"
        assert "connection refused" in check.detail

    def test_a_database_password_is_never_printed(self, monkeypatch):
        """psycopg quotes the connection string it was given, which carries the password."""
        import psycopg

        uri = "postgresql://docsgpt:hunter2@db.example.com:5432/docsgpt"

        def refuse(*args, **kwargs):
            raise psycopg.OperationalError(f'connection to "{uri}" failed: timeout expired')

        monkeypatch.setattr(psycopg, "connect", refuse)
        check = commands._check_postgres(uri)
        assert check.level == "fail"
        assert "hunter2" not in check.detail
        # Compared against what the sanitiser produced, not a host substring: asking whether a URL
        # contains a host is the check CodeQL warns about, and it is not what this test means.
        assert check.detail.startswith(f"cannot connect to {commands._endpoint(uri)}")
        assert "timeout expired" in check.detail, "and the reason has to survive the scrubbing"

    def test_without_a_uri_at_all(self):
        check = commands._check_postgres(None)
        assert check.level == "fail"
        assert "POSTGRES_URI" in check.detail


MISSING = (
    'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
    'FATAL:  database "docsgpt" does not exist'
)


class MaintenanceCursor:
    """The ``postgres`` database of a server whose role may, or may not, create databases."""

    def __init__(self, may_create, version="17.2"):
        self.rows = [(version, may_create)]

    def execute(self, statement):
        self.statement = statement

    def fetchone(self):
        return self.rows.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False


def _database_missing(monkeypatch, may_create=True, maintenance_error=None):
    """A server that answers, without the database POSTGRES_URI names. Returns the conninfos it was asked for."""
    import psycopg

    asked = []

    def connect(conninfo, **kwargs):
        asked.append(conninfo)
        if len(asked) == 1:
            raise psycopg.OperationalError(MISSING)
        if maintenance_error:
            raise psycopg.OperationalError(maintenance_error)
        return FakeConnection(MaintenanceCursor(may_create))

    monkeypatch.setattr(psycopg, "connect", connect)
    return asked


class TestPostgresCheckBeforeTheDatabaseExists:
    """A first run against a server that has no such database yet: the backend creates it when it starts."""

    URI = "postgresql://docsgpt:hunter2@localhost:5432/docsgpt"

    def test_a_uri_that_names_no_database_says_so_rather_than_promising_one(self, monkeypatch):
        """libpq then tries the role's name, and startup refuses to create a database it was not named."""
        _database_missing(monkeypatch)

        check = commands._check_postgres("postgresql://docsgpt:hunter2@localhost:5432/", {})

        assert check.level == "fail"
        assert "names no database" in check.detail
        assert "None" not in check.detail and "creates it" not in check.detail and "hunter2" not in check.detail

    def test_it_is_not_a_failure_when_the_backend_will_create_it(self, monkeypatch):
        asked = _database_missing(monkeypatch)

        check = commands._check_postgres(self.URI, {})

        assert check.level == "warn"
        assert 'database "docsgpt" does not exist yet' in check.detail
        assert "creates it on first start" in check.detail
        assert "17.2" in check.detail
        assert "hunter2" not in check.detail
        # Asked the server's own database, with the same credentials.
        assert "dbname=postgres" in asked[1] and "user=docsgpt" in asked[1] and "host=localhost" in asked[1]

    def test_a_role_that_may_not_create_databases_fails(self, monkeypatch):
        _database_missing(monkeypatch, may_create=False)

        check = commands._check_postgres(self.URI, {})

        assert check.level == "fail"
        assert "may not create" in check.detail and "CREATEDB" in check.detail

    @pytest.mark.parametrize("setting", ["AUTO_CREATE_DB", "AUTO_MIGRATE"])
    @pytest.mark.parametrize("off", ["false", "0", "off", "No"])
    def test_it_fails_when_the_backend_is_told_not_to_set_the_database_up(self, monkeypatch, setting, off):
        _database_missing(monkeypatch)

        check = commands._check_postgres(self.URI, {setting: off})

        assert check.level == "fail"
        assert setting in check.detail and "docsgpt migrate" in check.detail

    @pytest.mark.parametrize("setting", ["AUTO_CREATE_DB", "AUTO_MIGRATE"])
    @pytest.mark.parametrize("value", ["", "disabled", " false ", "2"])
    def test_a_setting_the_backend_cannot_read_fails(self, monkeypatch, setting, value):
        _database_missing(monkeypatch)

        check = commands._check_postgres(self.URI, {setting: value})

        assert check.level == "fail"
        assert f"{setting} is not a boolean: {value!r}" in check.detail

    @pytest.mark.parametrize("setting", ["AUTO_CREATE_DB", "AUTO_MIGRATE"])
    def test_a_setting_that_is_off_does_not_hide_a_role_that_may_not_create_it(self, monkeypatch, setting):
        """``docsgpt migrate`` creates the database with the same role, so it is no remedy for that."""
        _database_missing(monkeypatch, may_create=False)

        check = commands._check_postgres(self.URI, {setting: "false"})

        assert check.level == "fail"
        assert "may not create" in check.detail and "run `docsgpt migrate`" not in check.detail

    def test_a_setting_that_is_off_does_not_hide_migrations_that_cannot_be_read(self, monkeypatch):
        _database_missing(monkeypatch)
        monkeypatch.setattr(commands, "_migration_head", lambda: None)

        check = commands._check_postgres(self.URI, {"AUTO_CREATE_DB": "false"})

        assert check.level == "fail"
        assert "cannot read its migrations" in check.detail

    def test_it_fails_when_this_install_cannot_read_its_migrations(self, monkeypatch):
        """Startup would create the database and then fail to migrate it."""
        _database_missing(monkeypatch)
        monkeypatch.setattr(commands, "_migration_head", lambda: None)

        check = commands._check_postgres(self.URI, {})

        assert check.level == "fail"
        assert "cannot read its migrations" in check.detail

    def test_it_fails_when_the_server_cannot_be_asked(self, monkeypatch):
        """No ``postgres`` database to ask, or no access to it: nothing says the database can be created."""
        _database_missing(monkeypatch, maintenance_error="FATAL:  no pg_hba.conf entry for database postgres")

        check = commands._check_postgres(self.URI, {})

        assert check.level == "fail"
        assert check.detail.startswith(f"cannot connect to {commands._endpoint(self.URI)}")
        assert "does not exist" in check.detail and "hunter2" not in check.detail

    @pytest.mark.parametrize(
        "error",
        [
            'connection to server at "127.0.0.1", port 5432 failed: Connection refused',
            'FATAL:  password authentication failed for user "docsgpt"',
            'FATAL:  role "docsgpt" does not exist',
            "could not translate host name \"db.internal\" to address: nodename nor servname provided",
        ],
    )
    def test_a_wrong_host_password_or_role_still_fails_without_asking_further(self, monkeypatch, error):
        import psycopg

        asked = []

        def refuse(conninfo, **kwargs):
            asked.append(conninfo)
            raise psycopg.OperationalError(error)

        monkeypatch.setattr(psycopg, "connect", refuse)

        check = commands._check_postgres(self.URI, {})

        assert check.level == "fail"
        assert check.detail.startswith("cannot connect to")
        assert len(asked) == 1


class TestPostgresCheckAgainstAServer:
    """The same, asked of a real server."""

    def _uri(self, proc, database, user=None):
        return f"postgresql://{user or proc.user}:{proc.password or ''}@{proc.host}:{proc.port}/{database}"

    def test_a_missing_database_the_role_can_create(self, postgresql_proc):
        check = commands._check_postgres(self._uri(postgresql_proc, "doctor_not_created_yet"), {})

        assert check.level == "warn", check.detail
        assert 'database "doctor_not_created_yet" does not exist yet' in check.detail

    def test_a_missing_database_the_role_cannot_create(self, postgresql_proc):
        import psycopg

        proc = postgresql_proc
        admin = dict(host=proc.host, port=proc.port, user=proc.user, password=proc.password, dbname="postgres")
        with psycopg.connect(**admin, autocommit=True) as conn:
            conn.execute("DROP ROLE IF EXISTS doctor_plain_role")
            conn.execute("CREATE ROLE doctor_plain_role LOGIN NOCREATEDB")
        try:
            check = commands._check_postgres(self._uri(proc, "doctor_not_created_yet", "doctor_plain_role"), {})
        finally:
            with psycopg.connect(**admin, autocommit=True) as conn:
                conn.execute("DROP ROLE IF EXISTS doctor_plain_role")

        assert check.level == "fail", check.detail
        assert "may not create" in check.detail

    def _admin(self, proc):
        return dict(host=proc.host, port=proc.port, user=proc.user, password=proc.password, dbname="postgres")

    def _database(self, proc, name, revision=None):
        """A database of that name, empty or with ``alembic_version`` stamped at ``revision``."""
        import psycopg

        with psycopg.connect(**self._admin(proc), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
            conn.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
        if revision:
            with psycopg.connect(**{**self._admin(proc), "dbname": name}, autocommit=True) as conn:
                conn.execute("CREATE TABLE alembic_version (version_num varchar(64) PRIMARY KEY)")
                conn.execute("INSERT INTO alembic_version VALUES (%s)", (revision,))
        return self._uri(proc, name)

    def _drop(self, proc, name):
        import psycopg

        with psycopg.connect(**self._admin(proc), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}"')

    def test_an_empty_database_the_role_may_not_create_tables_in(self, postgresql_proc):
        """A database the administrator owns: since PostgreSQL 15 other roles may not create tables in public."""
        import psycopg

        self._database(postgresql_proc, "doctor_not_ours")
        admin = self._admin(postgresql_proc)
        with psycopg.connect(**admin, autocommit=True) as conn:
            conn.execute("DROP ROLE IF EXISTS doctor_tenant_role")
            conn.execute("CREATE ROLE doctor_tenant_role LOGIN")
        try:
            with psycopg.connect(**{**admin, "dbname": "doctor_not_ours"}, autocommit=True) as conn:
                conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")  # the default from 15 on
            check = commands._check_postgres(self._uri(postgresql_proc, "doctor_not_ours", "doctor_tenant_role"),
                                             {"AUTO_MIGRATE": "true"})
        finally:
            self._drop(postgresql_proc, "doctor_not_ours")
            with psycopg.connect(**admin, autocommit=True) as conn:
                conn.execute("DROP ROLE IF EXISTS doctor_tenant_role")

        assert check.level == "fail", check.detail
        assert 'may not create tables in schema "public"' in check.detail

    @pytest.mark.parametrize("extensions_there", [False, True])
    def test_an_empty_database_the_role_may_not_create_extensions_in(self, postgresql_proc, extensions_there):
        """CREATE on public is not enough: ``CREATE EXTENSION`` takes CREATE on the database, unless they exist."""
        import psycopg

        self._database(postgresql_proc, "doctor_no_extensions")
        admin = self._admin(postgresql_proc)
        with psycopg.connect(**admin, autocommit=True) as conn:
            conn.execute("DROP ROLE IF EXISTS doctor_schema_role")
            conn.execute("CREATE ROLE doctor_schema_role LOGIN")
        try:
            with psycopg.connect(**{**admin, "dbname": "doctor_no_extensions"}, autocommit=True) as conn:
                conn.execute("GRANT CREATE ON SCHEMA public TO doctor_schema_role")
                conn.execute("REVOKE CREATE ON DATABASE doctor_no_extensions FROM PUBLIC")
                if extensions_there:
                    conn.execute('CREATE EXTENSION IF NOT EXISTS "pgcrypto"')
                    conn.execute('CREATE EXTENSION IF NOT EXISTS "citext"')
            uri = self._uri(postgresql_proc, "doctor_no_extensions", "doctor_schema_role")
            check = commands._check_postgres(uri, {"AUTO_MIGRATE": "true"})
        finally:
            self._drop(postgresql_proc, "doctor_no_extensions")
            with psycopg.connect(**admin, autocommit=True) as conn:
                conn.execute("DROP ROLE IF EXISTS doctor_schema_role")

        if extensions_there:
            assert check.level == "warn", check.detail
        else:
            assert check.level == "fail", check.detail
            assert "pgcrypto" in check.detail and "CREATE on the database" in check.detail

    def test_an_empty_database_with_citext_outside_the_search_path(self, postgresql_proc):
        import psycopg

        self._database(postgresql_proc, "doctor_hidden_citext")
        admin = self._admin(postgresql_proc)
        try:
            with psycopg.connect(**{**admin, "dbname": "doctor_hidden_citext"}, autocommit=True) as conn:
                conn.execute("CREATE SCHEMA extensions")
                conn.execute('CREATE EXTENSION "citext" SCHEMA extensions')
                conn.execute('CREATE EXTENSION "pgcrypto" SCHEMA extensions')
            check = commands._check_postgres(self._uri(postgresql_proc, "doctor_hidden_citext"),
                                             {"AUTO_MIGRATE": "true"})
        finally:
            self._drop(postgresql_proc, "doctor_hidden_citext")

        assert check.level == "fail", check.detail
        assert "citext" in check.detail and "search_path" in check.detail

    @pytest.mark.parametrize("auto_migrate, level", [("true", "warn"), ("false", "fail")])
    def test_an_empty_database(self, postgresql_proc, auto_migrate, level):
        uri = self._database(postgresql_proc, "doctor_empty")
        try:
            check = commands._check_postgres(uri, {"AUTO_MIGRATE": auto_migrate})
        finally:
            self._drop(postgresql_proc, "doctor_empty")

        assert check.level == level, check.detail
        assert "no schema yet" in check.detail

    @pytest.mark.parametrize("auto_migrate, level", [("true", "warn"), ("false", "fail")])
    def test_a_database_at_an_older_revision(self, postgresql_proc, auto_migrate, level):
        """Against this package's own migrations: the revision before head is known, and behind."""
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        head = commands._migration_head()
        ini = commands._alembic_ini()
        config = Config(str(ini))
        config.set_main_option("script_location", str(ini.parent / "alembic"))
        older = ScriptDirectory.from_config(config).get_revision(head).down_revision
        uri = self._database(postgresql_proc, "doctor_behind", older)
        try:
            check = commands._check_postgres(uri, {"AUTO_MIGRATE": auto_migrate})
        finally:
            self._drop(postgresql_proc, "doctor_behind")

        assert check.level == level, check.detail
        assert older in check.detail and head in check.detail and "behind" in check.detail

    def test_a_database_at_a_revision_this_version_does_not_know(self, postgresql_proc):
        uri = self._database(postgresql_proc, "doctor_unknown", "9999_from_another_branch")
        try:
            check = commands._check_postgres(uri, {"AUTO_MIGRATE": "true"})
        finally:
            self._drop(postgresql_proc, "doctor_unknown")

        assert check.level == "fail", check.detail
        assert "9999_from_another_branch" in check.detail and "does not know" in check.detail

    def test_a_server_that_is_not_there(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        check = commands._check_postgres(f"postgresql://docsgpt@127.0.0.1:{port}/docsgpt", {})

        assert check.level == "fail"
        assert check.detail.startswith("cannot connect to")


class TestRedisCheck:
    def test_every_database_answering(self, monkeypatch):
        import redis

        monkeypatch.setattr(redis.Redis, "from_url", classmethod(lambda cls, url, **k: type("R", (), {"ping": lambda self: True})()))
        check = commands._check_redis({"broker": "redis://localhost:6379/0", "cache": "redis://localhost:6379/2"})
        assert check.level == "ok"
        assert "2" in check.detail

    def test_the_one_that_does_not_answer_is_named(self, monkeypatch):
        """Three URLs usually differ only by database number, so the message has to say which."""
        import redis

        def from_url(cls, url, **kwargs):
            class Client:
                def ping(self):
                    raise ConnectionError(f"no route to {url}")

            return Client()

        monkeypatch.setattr(redis.Redis, "from_url", classmethod(from_url))
        url = "redis://localhost:6379/2"
        check = commands._check_redis({"cache": url})
        assert check.level == "fail"
        assert check.detail.startswith(f"cache ({commands._endpoint(url)}) does not answer")

    def test_a_password_in_the_url_is_never_printed(self, monkeypatch):
        """doctor output goes into terminals, CI logs and pasted issue reports."""
        import redis

        def from_url(cls, url, **kwargs):
            class Client:
                def ping(self):
                    # redis-py quotes the URL it was handed, which is how the credentials got out.
                    raise ConnectionError(f"no route to {url}")

            return Client()

        monkeypatch.setattr(redis.Redis, "from_url", classmethod(from_url))
        url = "rediss://default:sUpErSeCrEt@redis.example.com:6380/0"
        check = commands._check_redis({"broker": url})
        assert check.level == "fail"
        assert "sUpErSeCrEt" not in check.detail
        assert "default" not in check.detail
        assert check.detail.startswith(f"broker ({commands._endpoint(url)}) does not answer")

    @pytest.mark.parametrize("url", ["redis://[::1", "redis://localhost:not-a-port/0"])
    def test_a_malformed_url_is_not_echoed_either(self, url):
        """urlsplit raises on the first; on the second it succeeds and .port raises on access."""
        assert commands._endpoint(url) == "the configured URL"

    def test_a_failure_on_a_url_with_an_unparsable_port_is_still_a_check(self, monkeypatch):
        """The check catches the client error and then formats it, which is where this raised."""
        import redis

        def from_url(cls, url, **kwargs):
            class Client:
                def ping(self):
                    raise ConnectionError(f"no route to {url}")

            return Client()

        monkeypatch.setattr(redis.Redis, "from_url", classmethod(from_url))
        check = commands._check_redis({"broker": "redis://localhost:not-a-port/0"})
        assert check.level == "fail", "a bad port is a finding, not a traceback"
        assert "the configured URL" in check.detail

    def test_without_any_redis_configured(self):
        assert commands._check_redis({}).level == "fail"


class TestMigrationHead:
    def test_it_finds_the_revision_this_package_ships(self):
        """No database needed: this is the alembic.ini path resolution, which breaks silently."""
        head = commands._migration_head()
        assert head, "the packaged alembic.ini should resolve to a revision"
        assert head[0].isdigit(), head


def _two_heads(tmp_path, monkeypatch):
    """Point doctor at a migrations directory with two heads, as two branches each adding the same number leave.

    Returns:
        The two head revisions.
    """
    versions = tmp_path / "alembic" / "versions"
    versions.mkdir(parents=True)
    (tmp_path / "alembic.ini").write_text("[alembic]\n")
    for revision, down in (("0001_base", None), ("0002_ours", "0001_base"), ("0002_theirs", "0001_base")):
        (versions / f"{revision}.py").write_text(
            f"revision = {revision!r}\ndown_revision = {down!r}\nbranch_labels = None\ndepends_on = None\n"
        )
    monkeypatch.setattr(commands, "_alembic_ini", lambda: tmp_path / "alembic.ini")
    return "0002_ours", "0002_theirs"


class TestUnreadableMigrations:
    def test_an_alembic_ini_that_does_not_parse_is_a_finding_not_a_crash(self, tmp_path, monkeypatch):
        (tmp_path / "alembic").mkdir()
        (tmp_path / "alembic.ini").write_text("[alembic\nscript_location = alembic\n")
        monkeypatch.setattr(commands, "_alembic_ini", lambda: tmp_path / "alembic.ini")
        _database_missing(monkeypatch)

        check = commands._check_postgres("postgresql://docsgpt@localhost:5432/docsgpt", {})

        assert check.level == "fail"
        assert "cannot read its migrations" in check.detail


def _branched_and_merged(tmp_path, monkeypatch):
    """Point doctor at migrations that branch from 0001 into 0002a and 0002b and merge again in 0003."""
    versions = tmp_path / "alembic" / "versions"
    versions.mkdir(parents=True)
    (tmp_path / "alembic.ini").write_text("[alembic]\n")
    for revision, down in (("0001_base", None), ("0002a", "0001_base"), ("0002b", "0001_base"),
                           ("0003_merge", ("0002a", "0002b"))):
        (versions / f"{revision}.py").write_text(
            f"revision = {revision!r}\ndown_revision = {down!r}\nbranch_labels = None\ndepends_on = None\n"
        )
    monkeypatch.setattr(commands, "_alembic_ini", lambda: tmp_path / "alembic.ini")


class TestSeveralStoredRevisions:
    """``alembic_version`` holds a row per branch; doctor judges the set as alembic does."""

    def _answering(self, monkeypatch, revisions):
        import psycopg

        cursor = FakeCursor("16.2", "alembic_version", revisions)
        monkeypatch.setattr(psycopg, "connect", lambda *a, **k: FakeConnection(cursor))

    def test_two_branches_that_merge_ahead_are_behind(self, tmp_path, monkeypatch):
        _branched_and_merged(tmp_path, monkeypatch)
        self._answering(monkeypatch, ["0002a", "0002b"])

        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "true"})

        assert check.level == "warn", check.detail
        assert "behind" in check.detail and "0003_merge" in check.detail

    def test_a_revision_beside_its_own_ancestor_fails(self, tmp_path, monkeypatch):
        """Alembic refuses to migrate from such a set, so startup could not do what a warning would promise."""
        _branched_and_merged(tmp_path, monkeypatch)
        self._answering(monkeypatch, ["0001_base", "0002a"])

        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "true"})

        assert check.level == "fail", check.detail
        assert "0001_base" in check.detail and "0002a" in check.detail and "ancestor" in check.detail


class TestSeveralMigrationHeads:
    """A checkout with two migrations of the same number (before one is rebased) has no single head.

    Startup cannot migrate it either, but the installation is not broken: reinstalling would not help.
    """

    def test_there_is_no_head(self, tmp_path, monkeypatch):
        _two_heads(tmp_path, monkeypatch)

        assert commands._migration_head() is None

    def test_a_missing_database_names_the_heads(self, tmp_path, monkeypatch):
        ours, theirs = _two_heads(tmp_path, monkeypatch)
        _database_missing(monkeypatch)

        check = commands._check_postgres("postgresql://docsgpt@localhost:5432/docsgpt", {})

        assert check.level == "fail"
        assert ours in check.detail and theirs in check.detail and "several migration heads" in check.detail
        assert "reinstall" not in check.detail
        # A new revision id alone leaves both heads; one must follow the other, or a merge join them.
        assert "renumber" not in check.detail and "alembic merge heads" in check.detail
        # Moving a released revision would rewrite history other databases are already stamped with.
        assert "not released yet" in check.detail

    def test_an_empty_schema_names_the_heads(self, tmp_path, monkeypatch):
        ours, theirs = _two_heads(tmp_path, monkeypatch)
        _postgres_answering(monkeypatch, table=None, revision=None, head=None)

        check = commands._check_postgres("postgresql://localhost/d", {})

        assert check.level == "fail"
        assert "no schema yet" in check.detail and "several migration heads" in check.detail
        assert ours in check.detail and theirs in check.detail
        assert "reinstall" not in check.detail

    def test_a_schema_at_one_of_the_heads_fails_rather_than_counting_as_behind(self, tmp_path, monkeypatch):
        """Migrating cannot pick a head either, so nothing the backend does on start would bring it up."""
        ours, theirs = _two_heads(tmp_path, monkeypatch)
        _postgres_answering(monkeypatch, revision=ours, head=None, known=(ours, theirs))

        check = commands._check_postgres("postgresql://localhost/d", {"AUTO_MIGRATE": "true"})

        assert check.level == "fail", check.detail
        assert f"at {ours}" in check.detail and "several migration heads" in check.detail
        assert "behind" not in check.detail


class TestRedisSelection:
    def test_redis_url_replaces_every_endpoint(self):
        """Overriding only the broker would still ping a stale backend, and one failure fails all."""
        args = argparse.Namespace(redis_url="redis://given:6379/5")
        stale = {
            "CELERY_BROKER_URL": "redis://old:6379/0",
            "CELERY_RESULT_BACKEND": "redis://old:6379/1",
            "CACHE_REDIS_URL": "redis://old:6379/2",
        }
        chosen = commands._redis_to_check(args, stale)
        assert set(chosen) == {"broker", "results", "cache"}
        assert all("old" not in url for url in chosen.values()), chosen
        assert chosen["broker"].endswith("/5") and chosen["cache"].endswith("/7")

    def test_without_the_flag_the_settings_are_used(self):
        args = argparse.Namespace(redis_url=None)
        chosen = commands._redis_to_check(args, {"CELERY_BROKER_URL": "redis://localhost:6379/0"})
        assert chosen == {"broker": "redis://localhost:6379/0"}


class TestRedisUrlErrors:
    """The validator raises before any check runs, and cli.main prints what it raises."""

    SECRET = "sUpErSeCrEt"

    @pytest.mark.parametrize("url", [
        "redis://user:sUpErSeCrEt@host:not-a-port/0",
        "redis://user:sUpErSeCrEt@host:0/0",
        "redis://user:sUpErSeCrEt@host:6379/queue",
        "postgres://user:sUpErSeCrEt@host:6379/0",
        "redis://user:sUpErSeCrEt@host:6379/" + "1" * 5000,
    ])
    def test_a_rejected_url_never_carries_its_password_into_the_error(self, tmp_path, url):
        (tmp_path / ".env").write_text("LLM_PROVIDER=docsgpt\n", encoding="utf-8")
        with pytest.raises(DeployError) as raised:
            _run(["doctor", "--dir", str(tmp_path), "--redis-url", url], _context())
        message = str(raised.value)
        assert self.SECRET not in message
        assert "user" not in message
        assert len(message) < 400, "an over-long database number must not come back in the message"


class TestDoctor:
    def _only(self, monkeypatch, postgres, redis):
        monkeypatch.setattr(commands, "_check_postgres", lambda uri, env=None: postgres)
        monkeypatch.setattr(commands, "_check_redis", lambda urls: redis)

    def test_it_reports_every_check_and_succeeds_when_they_pass(self, tmp_path, capsys, monkeypatch):
        self._only(
            monkeypatch,
            commands.Check("postgres", "ok", "PostgreSQL 16.2, schema at 0031"),
            commands.Check("redis", "ok", "answering on 3 database(s)"),
        )
        (tmp_path / ".env").write_text("LLM_PROVIDER=docsgpt\n", encoding="utf-8")
        assert _run(["doctor", "--dir", str(tmp_path)], _context()) == 0
        out = capsys.readouterr().out
        assert "postgres" in out and "redis" in out and "provider" in out

    def test_a_failing_check_makes_it_exit_one(self, tmp_path, capsys, monkeypatch):
        self._only(
            monkeypatch,
            commands.Check("postgres", "fail", "cannot connect: refused"),
            commands.Check("redis", "ok", "answering"),
        )
        (tmp_path / ".env").write_text("LLM_PROVIDER=docsgpt\n", encoding="utf-8")
        assert _run(["doctor", "--dir", str(tmp_path)], _context()) == 1
        captured = capsys.readouterr()
        assert "FAIL" in captured.out
        assert "1 problem" in captured.err

    def test_advice_to_migrate_another_database_says_to_point_the_settings_at_it(self, tmp_path, capsys, monkeypatch):
        """``docsgpt migrate`` and startup use POSTGRES_URI from the settings, not doctor's --postgres-uri."""
        self._only(
            monkeypatch,
            commands.Check("postgres", "warn", 'database "other" does not exist yet; run `docsgpt migrate` now'),
            commands.Check("redis", "ok", "fine"),
        )
        (tmp_path / ".env").write_text("POSTGRES_URI=postgresql://u:pw@localhost/configured\n", encoding="utf-8")
        _run(["doctor", "--dir", str(tmp_path), "--postgres-uri", "postgresql://u:secret@localhost/other"],
             _context())
        out = capsys.readouterr().out
        assert "first set POSTGRES_URI to it" in out
        assert "secret" not in out and "postgresql://" not in out
        # The URIs differ as strings, which a query parameter alone can make; that is no proof of another database.
        assert "it is not the one" not in out

    def test_advice_to_migrate_with_another_settings_file_names_it(self, tmp_path, capsys, monkeypatch):
        """``docsgpt migrate`` reads the default settings file, not the one ``--dir`` pointed doctor at."""
        from docsgpt.core import paths

        self._only(
            monkeypatch,
            commands.Check("postgres", "warn", 'database "preview" does not exist yet; run `docsgpt migrate` now'),
            commands.Check("redis", "ok", "fine"),
        )
        monkeypatch.setattr(paths, "env_file", lambda: tmp_path / "default" / ".env")
        (tmp_path / ".env").write_text("POSTGRES_URI=postgresql://u:pw@localhost/preview\n", encoding="utf-8")
        _run(["doctor", "--dir", str(tmp_path)], _context())
        out = capsys.readouterr().out
        assert f"DOCSGPT_ENV_FILE={tmp_path / '.env'}" in out

    def test_advice_with_both_another_settings_file_and_a_given_uri_says_both(self, tmp_path, capsys, monkeypatch):
        from docsgpt.core import paths

        self._only(
            monkeypatch,
            commands.Check("postgres", "warn", 'database "preview" does not exist yet; run `docsgpt migrate` now'),
            commands.Check("redis", "ok", "fine"),
        )
        monkeypatch.setattr(paths, "env_file", lambda: tmp_path / "default" / ".env")
        (tmp_path / ".env").write_text("POSTGRES_URI=postgresql://u:pw@localhost/preview\n", encoding="utf-8")
        _run(["doctor", "--dir", str(tmp_path), "--postgres-uri",
              "postgresql://u:pw@localhost/preview?application_name=doctor"], _context())
        out = capsys.readouterr().out
        assert f"DOCSGPT_ENV_FILE={tmp_path / '.env'}" in out and "first set POSTGRES_URI to it" in out

    @pytest.mark.parametrize("flag", [[], ["--postgres-uri", "postgresql://u:pw@localhost/configured"]])
    def test_advice_for_the_configured_database_is_left_as_it_is(self, tmp_path, capsys, monkeypatch, flag):
        from docsgpt.core import paths

        monkeypatch.setattr(paths, "env_file", lambda: tmp_path / ".env")
        self._only(
            monkeypatch,
            commands.Check("postgres", "warn", 'database "configured" does not exist yet; run `docsgpt migrate` now'),
            commands.Check("redis", "ok", "fine"),
        )
        (tmp_path / ".env").write_text("POSTGRES_URI=postgresql://u:pw@localhost/configured\n", encoding="utf-8")
        _run(["doctor", "--dir", str(tmp_path), *flag], _context())
        assert "set POSTGRES_URI" not in capsys.readouterr().out

    def test_a_hand_edited_port_is_reported_not_raised(self, tmp_path, monkeypatch):
        """Doctor exists to explain a broken setup, so it must not traceback on one."""
        self._only(
            monkeypatch,
            commands.Check("postgres", "ok", "fine"),
            commands.Check("redis", "ok", "fine"),
        )
        (tmp_path / ".env").write_text("DOCSGPT_PORT=seven thousand\n", encoding="utf-8")
        with pytest.raises(DeployError, match="not a port number"):
            _run(["doctor", "--dir", str(tmp_path)], _context())

    def test_it_says_which_settings_file_it_read(self, tmp_path, capsys, monkeypatch):
        self._only(
            monkeypatch,
            commands.Check("postgres", "ok", "fine"),
            commands.Check("redis", "ok", "fine"),
        )
        (tmp_path / ".env").write_text("LLM_PROVIDER=docsgpt\n", encoding="utf-8")
        _run(["doctor", "--dir", str(tmp_path)], _context())
        assert str(tmp_path / ".env") in capsys.readouterr().out


def _doctor_subprocess(tmp_path, stack_env: str, **environ: str):
    """Run ``python -m docsgpt doctor --dir`` as a user would, in a clean environment."""
    import os
    import subprocess
    import sys

    stack = tmp_path / "stack"
    home = tmp_path / "home"
    stack.mkdir(parents=True)
    home.mkdir(parents=True, exist_ok=True)
    (stack / ".env").write_text(stack_env, encoding="utf-8")
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", ""), "DOCSGPT_HOME": str(home)}
    env.update(environ)
    return subprocess.run(
        [sys.executable, "-m", "docsgpt", "doctor", "--dir", str(stack)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    ), home


class TestDoctorEndToEnd:
    """Doctor exists to explain a broken setup, so no settings file may make it trace back."""

    def test_a_settings_file_that_fails_validation_is_a_model_failure(self, tmp_path):
        result, _ = _doctor_subprocess(tmp_path, "LLM_PROVIDER=openai\nAPI_KEY=sk\nVECTOR_STORE=lancedb\n")
        assert "Traceback" not in result.stderr, result.stderr
        lines = result.stdout.splitlines()
        model = [line for line in lines if " model " in line]
        assert model and "FAIL" in model[0] and "VECTOR_STORE" in model[0]
        assert any(" provider " in line and "ok" in line for line in lines)

    def test_the_default_settings_file_failing_validation_is_reported(self, tmp_path):
        """Without --dir doctor checks the data home's .env, the same file the app imports settings from."""
        import os
        import subprocess
        import sys

        (tmp_path / ".env").write_text("LLM_PROVIDER=openai\nAPI_KEY=sk\nVECTOR_STORE=lancedb\n", encoding="utf-8")
        env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", ""), "DOCSGPT_HOME": str(tmp_path)}
        result = subprocess.run(
            [sys.executable, "-m", "docsgpt", "doctor"], env=env, capture_output=True, text=True, timeout=120
        )
        assert "Traceback" not in result.stderr, result.stderr
        model = [line for line in result.stdout.splitlines() if " model " in line]
        assert model and "FAIL" in model[0] and "VECTOR_STORE" in model[0]

    def test_a_broken_checkout_settings_file_does_not_matter_with_dir(self, tmp_path):
        home = tmp_path / "home"
        home.mkdir()
        (home / ".env").write_text("VECTOR_STORE=lancedb\n", encoding="utf-8")
        result, _ = _doctor_subprocess(tmp_path / "run", "LLM_PROVIDER=openai\nAPI_KEY=sk\n", DOCSGPT_HOME=str(home))
        assert "Traceback" not in result.stderr, result.stderr
        assert any(" model " in line and "gpt-5.5" in line for line in result.stdout.splitlines())

    def test_a_missing_env_file_variable_does_not_matter_with_dir(self, tmp_path):
        result, _ = _doctor_subprocess(
            tmp_path, "LLM_PROVIDER=openai\nAPI_KEY=sk\n", DOCSGPT_ENV_FILE=str(tmp_path / "missing.env")
        )
        assert "Traceback" not in result.stderr, result.stderr
        assert any(" model " in line and "gpt-5.5" in line for line in result.stdout.splitlines())

    def test_registry_logging_stays_out_of_the_report(self, tmp_path):
        result, _ = _doctor_subprocess(tmp_path, "LLM_PROVIDER=openai\nAPI_KEY=sk\n")
        assert "skipped: env var" not in result.stdout + result.stderr


class TestDoctorDecisions:
    """The decisions row: where the model runs, what it reports, and each feature's mode; never a failure."""

    @pytest.fixture
    def server(self, monkeypatch):
        """Route doctor's probe to a fake server; returns the requests it saw and lets a test set the reply."""
        import httpx2

        seen, reply = [], {"status": 200, "json": None, "error": None}
        real = httpx2.Client

        def handle(request):
            seen.append(request)
            if reply["error"]:
                raise reply["error"]
            return httpx2.Response(reply["status"], json=reply["json"])

        monkeypatch.setattr(httpx2, "Client", lambda **kwargs: real(transport=httpx2.MockTransport(handle), **kwargs))
        return seen, reply

    def test_by_default_it_is_in_the_api_process_and_every_feature_is_off(self, tmp_path):
        env = {"DECISION_CACHE_DIR": str(tmp_path)}
        check = commands._check_decisions(env, docker=False)
        assert check.level == "ok"
        assert "in the API process" in check.detail and "not downloaded yet" in check.detail
        assert "injection_input off" in check.detail

    def test_downloaded_files_are_named(self, tmp_path):
        from docsgpt.decisions import files
        from docsgpt.decisions.models import V03

        folder = tmp_path / V03.id / V03.revision / "onnx"
        folder.mkdir(parents=True)
        for name in files.ONNX_FILES:
            (folder / name).write_bytes(b"x")
        check = commands._check_decisions({"DECISION_CACHE_DIR": str(tmp_path)}, docker=False)
        assert str(folder) in check.detail

    def test_relevance_is_listed_as_rag_rerank_and_counts_as_a_feature_on(self, monkeypatch, tmp_path):
        monkeypatch.setattr(commands.sys, "platform", "darwin")
        check = commands._check_decisions({"DECISION_CACHE_DIR": str(tmp_path)}, docker=True)
        assert check.level == "ok" and "rag_rerank off" in check.detail
        check = commands._check_decisions({"DECISION_RELEVANCE_ENABLED": "true"}, docker=True)
        assert "rag_rerank on" in check.detail
        assert check.level == "warn" and "--device mps" in check.detail

    def test_mode_none(self):
        assert commands._check_decisions({"DECISION_MODE": "none"}, docker=False).detail == "off (DECISION_MODE=none)"

    def test_a_docker_stack_holds_the_model_in_its_backend(self, monkeypatch):
        monkeypatch.setattr(commands.sys, "platform", "linux")
        check = commands._check_decisions({"DECISION_INJECTION_ENABLED": "true"}, docker=True)
        assert check.level == "ok" and "backend container" in check.detail
        assert "injection_input on" in check.detail

    def test_a_docker_stack_with_the_decider_points_at_it(self, monkeypatch):
        monkeypatch.setattr(commands.sys, "platform", "linux")
        env = {"COMPOSE_PROFILES": "decider", "DECISION_BASE_URL": "http://decider:7095", "DECISION_KEY": "d",
               "DECISION_INJECTION_ENABLED": "true"}
        check = commands._check_decisions(env, docker=True)
        assert check.level == "ok" and "decider container" in check.detail

    @pytest.mark.parametrize("env", [{"COMPOSE_PROFILES": "decider", "DECISION_BASE_URL": "http://decider:7095"},
                                     {"COMPOSE_PROFILES": "https,decider"},
                                     {"DECISION_BASE_URL": "http://decider:7095"}])
    def test_the_decider_without_a_key_is_a_warning_even_with_every_feature_off(self, monkeypatch, env):
        monkeypatch.setattr(commands.sys, "platform", "linux")
        check = commands._check_decisions({**env, "INTERNAL_KEY": "i"}, docker=True)
        assert check.level == "warn" and "without DECISION_KEY: set one in .env" in check.detail

    def test_a_decider_url_without_its_profile_is_a_warning(self, monkeypatch):
        monkeypatch.setattr(commands.sys, "platform", "linux")
        env = {"DECISION_BASE_URL": "http://decider:7095", "DECISION_INJECTION_ENABLED": "true"}
        check = commands._check_decisions(env, docker=True)
        assert check.level == "warn" and "docsgpt up --decider" in check.detail

    def test_on_a_mac_a_feature_in_docker_gets_the_mps_hint(self, monkeypatch):
        monkeypatch.setattr(commands.sys, "platform", "darwin")
        check = commands._check_decisions({"DECISION_INJECTION_ENABLED": "true"}, docker=True)
        assert check.level == "warn" and "--device mps" in check.detail
        assert commands._check_decisions({}, docker=True).level == "ok", "no hint while every feature is off"

    def test_a_server_reports_its_model_and_each_feature_against_its_budget(self, server):
        from docsgpt.decisions.latency import SpeedProfile

        seen, reply = server
        speed = SpeedProfile(0.05, 0.0005, 0.0, overhead=60, threads=0, plan="torch").wire()
        reply["json"] = {"models": [{"name": "arc53/arc-decide-0.4b-v0.2", "prompt_hash": "78cfb276f93a",
                                     "calibration": "c3bc72ff6907", "runtime": "torch-mps-fp16",
                                     "status": "ready", "speed": speed}]}
        env = {"DECISION_BASE_URL": "http://host.docker.internal:7095", "DECISION_KEY": "k",
               "DECISION_INJECTION_ENABLED": "true"}
        check = commands._check_decisions(env, docker=True)
        assert check.level == "ok"
        assert "torch-mps-fp16" in check.detail and "arc53/arc-decide-0.4b-v0.2/p78cfb276f93a/cc3bc72ff6907" in check.detail
        assert re.search(r"injection_input on at \d+\.\d\ds of 2s", check.detail)
        assert "rag_rerank off" in check.detail
        (request,) = seen
        assert str(request.url) == "http://127.0.0.1:7095/v1/models"
        assert request.headers["authorization"] == "Bearer k"

    @pytest.mark.parametrize("plan, tokens, timeout", [("onnx", 320, "30s"), ("torch", 1220, "2s")])
    def test_relevance_on_shows_its_call_against_the_timeout(self, server, monkeypatch, plan, tokens, timeout):
        from docsgpt.decisions.latency import SpeedProfile

        _, reply = server
        speed = SpeedProfile(0.05, 0.0005, 0.0, overhead=60, threads=0, plan=plan).wire()
        reply["json"] = {"models": [{"name": "arc53/arc-decide-0.4b-v0.2", "prompt_hash": "78cfb276f93a",
                                     "calibration": "c3bc72ff6907", "runtime": "onnx-int8", "status": "ready",
                                     "speed": speed}]}
        shapes = []
        real = SpeedProfile.predict_s

        def predict(self, shape):
            shapes.append(shape)
            return real(self, shape)

        monkeypatch.setattr(SpeedProfile, "predict_s", predict)
        env = {"DECISION_BASE_URL": "http://127.0.0.1:7095", "DECISION_KEY": "k", "DECISION_RELEVANCE_ENABLED": "true"}
        check = commands._check_decisions(env, docker=False)
        assert re.search(rf"rag_rerank on at \d+\.\d\ds of {timeout}", check.detail)
        # A CPU (ONNX) server scores best-window passages against the CPU deadline; a GPU one whole chunks.
        (shape,) = shapes
        assert shape.states == 20 and shape.state_tokens == tokens

    @pytest.mark.parametrize("models", [{"name": "x"}, "arc53/arc-decide-0.4b-v0.2", [], ["x"]])
    def test_a_wrong_shaped_model_list_is_reported_not_raised(self, server, models):
        _, reply = server
        reply["json"] = {"models": models}
        check = commands._check_decisions({"DECISION_BASE_URL": "http://127.0.0.1:7095", "DECISION_KEY": "k"},
                                          docker=False)
        assert "an unnamed model" in check.detail

    @pytest.mark.parametrize("docker", [True, False])
    def test_internal_key_is_never_sent(self, server, docker):
        seen, reply = server
        reply["json"] = {"models": [{"name": "arc53/arc-decide-0.4b-v0.2"}]}
        commands._check_decisions({"DECISION_BASE_URL": "http://127.0.0.1:7095", "INTERNAL_KEY": "i"}, docker=docker)
        assert "authorization" not in seen[0].headers

    @pytest.mark.parametrize("status, error, said", [(401, None, "refused DECISION_KEY"),
                                                     (500, None, "HTTP 500"),
                                                     (200, "connect", "does not answer")])
    def test_a_server_that_does_not_serve_is_a_warning_when_a_feature_is_on(self, server, status, error, said):
        import httpx2

        _, reply = server
        reply["status"] = status
        reply["error"] = httpx2.ConnectError("refused") if error else None
        env = {"DECISION_BASE_URL": "http://127.0.0.1:7095", "DECISION_INJECTION_ENABLED": "true"}
        check = commands._check_decisions(env, docker=False)
        assert check.level == "warn" and said in check.detail
        env["DECISION_INJECTION_ENABLED"] = "false"
        assert commands._check_decisions(env, docker=False).level == "ok"

    def test_vllm(self, server):
        _, reply = server
        reply["json"] = {"object": "list", "data": [{"id": "arc53/arc-decide-0.6b-v0.1"}]}
        env = {"DECISION_BASE_URL": "http://127.0.0.1:8000", "DECISION_PROTOCOL": "vllm"}
        assert "vLLM at http://127.0.0.1:8000 serving arc53/arc-decide-0.6b-v0.1" in \
            commands._check_decisions(env, docker=False).detail

    def test_credentials_in_the_url_stay_out_of_the_report(self, server):
        seen, reply = server
        reply["status"] = 401
        check = commands._check_decisions({"DECISION_BASE_URL": "http://user:secret@127.0.0.1:7095"}, docker=False)
        assert "secret" not in check.detail
        assert "authorization" in seen[0].headers

    def test_it_is_a_row_of_the_report(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(commands, "_check_postgres", lambda uri, env=None: commands.Check("postgres", "ok", "fine"))
        monkeypatch.setattr(commands, "_check_redis", lambda urls: commands.Check("redis", "ok", "fine"))
        (tmp_path / ".env").write_text("LLM_PROVIDER=docsgpt\n", encoding="utf-8")
        _run(["doctor", "--dir", str(tmp_path)], _context())
        assert any(" decisions " in line for line in capsys.readouterr().out.splitlines())


class FakeBroker:
    """A Redis client with lists in a dict; ``down`` makes every call fail as an unreachable server does."""

    def __init__(self, lists=None, down=False):
        self.lists = lists or {}
        self.down = down
        self.read = []

    def llen(self, key):
        if self.down:
            raise ConnectionError("Error 61 connecting to localhost:6379. Connection refused.")
        self.read.append(key)
        return self.lists.get(key, 0)


class TestDoctorAnalytics:
    """The analytics row: whether anything takes the queue the sweep is sent to; a warning at most."""

    ON = {"DECISION_ANALYTICS_ENABLED": "true"}
    BROKER = "redis://localhost:6379/0"
    PRIORITY = "\x06\x16"

    @pytest.fixture
    def broker(self, monkeypatch):
        """Route doctor's Redis client to a FakeBroker; no worker answers unless a test says otherwise."""
        import redis

        fake = FakeBroker()
        urls = []

        def from_url(cls, url, **kwargs):
            urls.append(url)
            return fake

        monkeypatch.setattr(redis.Redis, "from_url", classmethod(from_url))
        monkeypatch.setattr(commands, "_analytics_consumers", lambda url, queue, timeout=1.0: None)
        fake.urls = urls
        return fake

    def test_off_is_reported_and_nothing_is_read(self, broker):
        check = commands._check_analytics({}, self.BROKER)
        assert check.level == "ok"
        assert check.detail == "off (DECISION_ANALYTICS_ENABLED=false)"
        assert broker.urls == [], "the broker is not touched while analytics is off"

    def test_an_empty_queue_is_fine_with_no_worker_answering(self, broker):
        """doctor runs before the workers do: a queue that has not filled up says nothing yet."""
        check = commands._check_analytics(self.ON, self.BROKER)
        assert check.level == "ok"
        assert check.detail.startswith("on; 0 messages waiting on the `analytics` queue")
        assert "analytics" in broker.read

    def test_every_priority_list_of_the_queue_is_counted(self, broker):
        """kombu keeps a Redis queue as one list per priority step: the name, then name + sep + 3, 6 and 9."""
        broker.lists = {"analytics": 1, f"analytics{self.PRIORITY}3": 1, f"analytics{self.PRIORITY}9": 1}
        check = commands._check_analytics(self.ON, self.BROKER)
        assert check.level == "warn"
        assert check.detail.startswith("3 messages waiting on the `analytics` queue")

    def test_a_small_backlog_is_not_a_warning(self, broker):
        broker.lists = {"analytics": commands.ANALYTICS_BACKLOG_WARN - 1}
        assert commands._check_analytics(self.ON, self.BROKER).level == "ok"

    def test_a_backlog_is_a_warning_that_names_the_fix(self, broker):
        broker.lists = {"analytics": 12}
        check = commands._check_analytics({**self.ON, "ANALYTICS_SWEEP_SECONDS": "300"}, self.BROKER)
        assert check.level == "warn"
        assert "12 messages waiting on the `analytics` queue (about 60 min of sweeps)" in check.detail
        assert "`docsgpt worker --analytics`" in check.detail
        assert "-Q" in check.detail

    def test_the_queue_setting_is_the_key_read(self, broker):
        broker.lists = {"labels": 5}
        check = commands._check_analytics({**self.ON, "ANALYTICS_QUEUE": "labels"}, self.BROKER)
        assert check.level == "warn" and "`labels` queue" in check.detail
        assert set(broker.read) == {"labels", *(f"labels{self.PRIORITY}{step}" for step in (3, 6, 9))}

    def test_the_broker_url_is_the_one_given(self, broker):
        commands._check_analytics({**self.ON, "CELERY_BROKER_URL": "redis://stale:6379/0"}, "redis://given:6379/4")
        assert broker.urls == ["redis://given:6379/4"]

    def test_without_a_broker_url_the_settings_default_is_read(self, broker):
        commands._check_analytics(self.ON, None)
        assert broker.urls == ["redis://localhost:6379/0"]

    def test_a_broker_that_does_not_answer_is_not_a_second_failure(self, broker):
        """The redis row already fails on it; this one says it could not look, and keeps the password out."""
        broker.down = True
        check = commands._check_analytics(self.ON, "redis://user:sUpErSeCrEt@localhost:6379/0")
        assert check.level == "warn"
        assert "cannot be read" in check.detail
        assert "sUpErSeCrEt" not in check.detail

    def test_a_worker_that_consumes_the_queue_is_named(self, broker, monkeypatch):
        monkeypatch.setattr(commands, "_analytics_consumers", lambda url, queue, timeout=1.0: ["analytics@mac"])
        check = commands._check_analytics(self.ON, self.BROKER)
        assert check.level == "ok" and "consumed by analytics@mac" in check.detail

    def test_workers_that_answer_without_the_queue_are_not_a_warning(self, broker, monkeypatch):
        """A solo worker in the middle of a sweep cannot answer, so the ones that do are not the whole story."""
        monkeypatch.setattr(commands, "_analytics_consumers", lambda url, queue, timeout=1.0: [])
        check = commands._check_analytics(self.ON, self.BROKER)
        assert check.level == "ok" and "no worker that answered consumes it" in check.detail

    def test_a_backlog_with_a_consumer_says_it_is_behind(self, broker, monkeypatch):
        broker.lists = {"analytics": 4}
        monkeypatch.setattr(commands, "_analytics_consumers", lambda url, queue, timeout=1.0: ["celery@box"])
        check = commands._check_analytics(self.ON, self.BROKER)
        assert check.level == "warn" and "celery@box" in check.detail and "behind" in check.detail

    def test_a_backlog_with_workers_answering_without_the_queue_says_so(self, broker, monkeypatch):
        """The solo-pool `docsgpt worker` answers, and lists every queue but this one."""
        broker.lists = {"analytics": 31}
        monkeypatch.setattr(commands, "_analytics_consumers", lambda url, queue, timeout=1.0: [])
        check = commands._check_analytics(self.ON, self.BROKER)
        assert check.level == "warn"
        assert "none of the workers that answered consumes it" in check.detail
        assert "`docsgpt worker --analytics`" in check.detail

    def test_settings_that_do_not_load_are_left_to_the_model_row(self):
        check = commands._check_analytics({**self.ON, "ANALYTICS_SWEEP_SECONDS": "often"}, self.BROKER)
        assert check.level == "warn" and "the settings do not load" in check.detail

    def test_it_is_a_row_of_the_report(self, tmp_path, capsys, monkeypatch, broker):
        monkeypatch.setattr(commands, "_check_postgres", lambda uri, env=None: commands.Check("postgres", "ok", "fine"))
        monkeypatch.setattr(commands, "_check_redis", lambda urls: commands.Check("redis", "ok", "fine"))
        broker.lists = {"analytics": 9}
        (tmp_path / ".env").write_text(
            "LLM_PROVIDER=docsgpt\nDECISION_ANALYTICS_ENABLED=true\nCELERY_BROKER_URL=redis://localhost:6379/3\n",
            encoding="utf-8",
        )
        assert _run(["doctor", "--dir", str(tmp_path)], _context()) == 0, "a backlog is a warning, not a failure"
        lines = capsys.readouterr().out.splitlines()
        assert any(line.startswith("[warn] analytics 9 messages") for line in lines), lines
        assert set(broker.urls) == {"redis://localhost:6379/3"}


class FakeBeatRedis:
    """A Redis client holding RedBeat's lock key and schedule set; ``down`` fails every call."""

    def __init__(self, lock=False, entries=0, down=False):
        self.lock = lock
        self.entries = entries
        self.down = down
        self.read = []

    def _reachable(self):
        if self.down:
            raise ConnectionError("Error 61 connecting to localhost:6379. Connection refused.")

    def exists(self, key):
        self._reachable()
        self.read.append(key)
        return 1 if self.lock and key == commands.BEAT_LOCK_KEY else 0

    def zcard(self, key):
        self._reachable()
        self.read.append(key)
        return self.entries if key == commands.BEAT_SCHEDULE_KEY else 0


class TestDoctorBeat:
    """The beat row: the RedBeat lock says a scheduler lives, the schedule set says it has entries; a warning at most."""

    BROKER = "redis://localhost:6379/0"

    @pytest.fixture
    def beat_redis(self, monkeypatch):
        """Route doctor's Redis client to a FakeBeatRedis."""
        import redis

        fake = FakeBeatRedis()
        fake.urls = []

        def from_url(cls, url, **kwargs):
            fake.urls.append(url)
            return fake

        monkeypatch.setattr(redis.Redis, "from_url", classmethod(from_url))
        return fake

    def test_the_keys_are_the_ones_redbeat_uses_for_this_app(self):
        from redbeat.schedulers import RedBeatConfig

        from docsgpt.celery_init import celery

        conf = RedBeatConfig(celery)
        assert commands.BEAT_LOCK_KEY == conf.lock_key
        assert commands.BEAT_SCHEDULE_KEY == conf.schedule_key

    def test_no_lock_means_no_scheduler_runs(self, beat_redis):
        """Entries stay in Redis after beat dies, so a filled set without the lock is still no scheduler."""
        beat_redis.entries = 12
        check = commands._check_beat(self.BROKER)
        assert check.level == "warn"
        assert "no beat scheduler is running" in check.detail
        assert "scheduled agents" in check.detail
        assert "`docsgpt beat`" in check.detail

    def test_a_lock_with_an_empty_schedule_is_a_beat_with_no_entries(self, beat_redis):
        """A live beat with nothing to fire; the message names the condition, not a platform as its cause."""
        beat_redis.lock = True
        check = commands._check_beat(self.BROKER)
        assert check.level == "warn"
        assert "holds the lock but has no schedule entries" in check.detail
        assert "macOS" not in check.detail and "-B" not in check.detail
        assert "restart" in check.detail
        assert "`docsgpt beat`" in check.detail
        assert "no beat scheduler is running" not in check.detail

    def test_a_lock_and_entries_is_ok(self, beat_redis):
        beat_redis.lock = True
        beat_redis.entries = 12
        check = commands._check_beat(self.BROKER)
        assert check.level == "ok"
        assert "12" in check.detail
        assert set(beat_redis.read) == {commands.BEAT_LOCK_KEY, commands.BEAT_SCHEDULE_KEY}

    def test_the_broker_url_is_the_one_given(self, beat_redis):
        commands._check_beat("redis://given:6379/4")
        assert beat_redis.urls == ["redis://given:6379/4"]

    def test_without_a_broker_nothing_is_read(self, beat_redis):
        """The redis row already fails when no Redis is configured."""
        check = commands._check_beat(None)
        assert check.level == "warn"
        assert beat_redis.urls == []

    def test_a_broker_that_does_not_answer_is_not_a_second_failure(self, beat_redis):
        beat_redis.down = True
        check = commands._check_beat("redis://user:sUpErSeCrEt@localhost:6379/0")
        assert check.level == "warn"
        assert "cannot be read" in check.detail
        assert "sUpErSeCrEt" not in check.detail

    def test_it_is_a_row_of_the_report(self, tmp_path, capsys, monkeypatch, beat_redis):
        monkeypatch.setattr(commands, "_check_postgres", lambda uri, env=None: commands.Check("postgres", "ok", "fine"))
        monkeypatch.setattr(commands, "_check_redis", lambda urls: commands.Check("redis", "ok", "fine"))
        (tmp_path / ".env").write_text(
            "LLM_PROVIDER=docsgpt\nCELERY_BROKER_URL=redis://localhost:6379/3\n", encoding="utf-8"
        )
        assert _run(["doctor", "--dir", str(tmp_path)], _context()) == 0, "no beat is a warning, not a failure"
        lines = capsys.readouterr().out.splitlines()
        assert any(line.startswith("[warn] beat ") for line in lines), lines
        assert beat_redis.urls == ["redis://localhost:6379/3"]


class TestAnalyticsConsumers:
    """The optional ``inspect`` ping: a short wait, and silence or an error is no answer rather than a finding."""

    def test_no_reply_within_the_timeout_is_none(self, monkeypatch):
        from celery.app.control import Inspect

        seen = {}

        def active_queues(self):
            seen["timeout"] = self.timeout
            return None  # what Celery returns when no worker replies in time

        monkeypatch.setattr(Inspect, "active_queues", active_queues)
        assert commands._analytics_consumers("redis://localhost:6379/0", "analytics", timeout=1.0) is None
        assert seen["timeout"] == 1.0

    def test_an_error_is_none(self, monkeypatch):
        from celery.app.control import Inspect

        def active_queues(self):
            raise OSError("connection refused")

        monkeypatch.setattr(Inspect, "active_queues", active_queues)
        assert commands._analytics_consumers("redis://localhost:6379/0", "analytics") is None

    def test_the_nodes_that_list_the_queue(self, monkeypatch):
        from celery.app.control import Inspect

        replies = {
            "celery@mac": [{"name": "docsgpt"}, {"name": "embeddings"}],
            "analytics@mac": [{"name": "analytics"}],
        }
        monkeypatch.setattr(Inspect, "active_queues", lambda self: replies)
        assert commands._analytics_consumers("redis://localhost:6379/0", "analytics") == ["analytics@mac"]
        monkeypatch.setattr(Inspect, "active_queues", lambda self: {"celery@mac": [{"name": "docsgpt"}]})
        assert commands._analytics_consumers("redis://localhost:6379/0", "analytics") == []


class TestVectorStoreCheck:
    """The store, its tier, and what the settings ask of it that it can't do."""

    def test_the_default_store_and_its_tier(self):
        check = commands._check_vector_store({})
        assert check.level == "ok"
        assert check.detail == "faiss (standard tier)"

    def test_pgvector_with_graphrag_on_is_fine(self):
        check = commands._check_vector_store({"VECTOR_STORE": "pgvector", "GRAPHRAG_ENABLED": "true"})
        assert check.level == "ok"
        assert check.detail == "pgvector (full tier)"

    @pytest.mark.parametrize("store, tier", [("faiss", "standard"), ("qdrant", "standard"), ("milvus", "basic")])
    def test_graphrag_on_a_store_without_it_warns(self, store, tier):
        check = commands._check_vector_store({"VECTOR_STORE": store, "GRAPHRAG_ENABLED": "true"})
        assert check.level == "warn"
        assert check.detail.startswith(f"{store} ({tier} tier)")
        assert "GRAPHRAG_ENABLED" in check.detail
        assert "graphrag" in check.detail

    def test_only_the_settings_file_counts(self, monkeypatch):
        monkeypatch.setenv("VECTOR_STORE", "pgvector")
        assert commands._check_vector_store({}).detail == "faiss (standard tier)"

    @pytest.mark.parametrize("store, extra, module", [
        ("milvus", "milvus", "pymilvus"), ("elasticsearch", "elasticsearch", "elasticsearch"),
        ("mongodb", "mongodb", "pymongo"),
    ])
    def test_a_store_whose_client_is_not_installed_warns_with_the_install_command(
        self, monkeypatch, store, extra, module
    ):
        """Importing the store class needs no client, so loading it proves nothing."""
        monkeypatch.setattr("docsgpt.core.optional_deps.is_available", lambda name: name != module)
        check = commands._check_vector_store({"VECTOR_STORE": store})
        assert check.level == "warn"
        assert f"{module} is not installed" in check.detail
        assert f"uv sync --extra {extra}" in check.detail and f"requirements-{extra}.txt" in check.detail

    def test_a_store_whose_client_is_installed_is_fine(self, monkeypatch):
        monkeypatch.setattr("docsgpt.core.optional_deps.is_available", lambda name: True)
        check = commands._check_vector_store({"VECTOR_STORE": "mongodb"})
        assert check.level == "ok"
        assert check.detail == "mongodb (basic tier)"

    def test_in_docker_the_published_images_have_no_store_client(self, monkeypatch):
        """The containers, not this process, run the store: the host's packages say nothing about them."""
        monkeypatch.setattr("docsgpt.core.optional_deps.is_available", lambda name: True)
        check = commands._check_vector_store({"VECTOR_STORE": "mongodb"}, docker=True)
        assert check.level == "warn"
        assert "unless DOCSGPT_IMAGE_TAG names an image built with --build-arg EXTRAS=mongodb" in check.detail

    def test_in_docker_extras_in_the_settings_say_nothing_about_the_image(self, monkeypatch):
        """The stack runs the image DOCSGPT_IMAGE_TAG names and never builds one, so EXTRAS there changes nothing."""
        monkeypatch.setattr("docsgpt.core.optional_deps.is_available", lambda name: False)
        check = commands._check_vector_store({"VECTOR_STORE": "milvus", "EXTRAS": "docling, milvus"}, docker=True)
        assert check.level == "warn"
        assert "--build-arg EXTRAS=milvus" in check.detail

    def test_settings_that_do_not_load_are_a_warning(self):
        check = commands._check_vector_store({"VECTOR_STORE": "not-a-store"})
        assert check.level == "warn"
        assert "do not load" in check.detail


class TestStoreBaselineCheck:
    """The saved store of unmarked sources, next to VECTOR_STORE."""

    @pytest.fixture
    def database(self, pg_conn, monkeypatch):
        """Doctor's own engine, answering from the test's transaction."""
        from contextlib import nullcontext

        import sqlalchemy

        engine = MagicMock()
        engine.connect.side_effect = lambda: nullcontext(pg_conn)
        monkeypatch.setattr(sqlalchemy, "create_engine", lambda *args, **kwargs: engine)
        return pg_conn

    def _check(self, store="qdrant"):
        return commands._check_store_baseline("postgresql://u:secret@db/docsgpt", {"VECTOR_STORE": store})

    def test_a_difference_names_both_stores_the_count_and_the_command(self, database):
        from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
        from docsgpt.storage.db.repositories.sources import SourcesRepository

        assert (self._check().level, "no vector store saved yet" in self._check().detail) == ("ok", True)
        AppMetadataRepository(database).set("vector_store_baseline", "faiss")
        # Every source has its store on record: the old baseline pauses none.
        assert self._check().level == "ok"
        assert self._check().detail == "saved vector store faiss, VECTOR_STORE qdrant"
        SourcesRepository(database).create("Docs", user_id="alice", type="local")
        check = self._check()
        assert check.level == "warn"
        assert "saved vector store faiss, VECTOR_STORE qdrant; 1 source(s)" in check.detail
        assert "docsgpt vector-store-baseline --set qdrant" in check.detail
        assert self._check("faiss").level == "ok"

    def test_it_reads_the_database_the_uri_names(self, pg_conn):
        uri = pg_conn.engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
        check = commands._check_store_baseline(uri, {"VECTOR_STORE": "qdrant"})
        assert check.level == "ok" and "no vector store saved yet" in check.detail

    def test_a_baseline_that_cannot_be_read_is_unknown(self):
        check = commands._check_store_baseline("postgresql://u:secret@127.0.0.1:1/docsgpt", {"VECTOR_STORE": "qdrant"})
        assert check.level == "warn" and check.detail.startswith("unknown: ")
        assert "secret" not in check.detail

    def test_other_checks_say_what_is_missing(self):
        assert commands._check_store_baseline(None, {}) is None
        assert self._check("not-a-store") is None

    def test_doctor_prints_it(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(commands, "_check_postgres", lambda uri, env=None: commands.Check("postgres", "ok", "fine"))
        monkeypatch.setattr(commands, "_check_redis", lambda urls: commands.Check("redis", "ok", "fine"))
        monkeypatch.setattr(
            commands, "_check_store_baseline", lambda uri, env: commands.Check("baseline", "warn", f"asked {uri}"),
        )
        (tmp_path / ".env").write_text("LLM_PROVIDER=docsgpt\n", encoding="utf-8")
        assert _run(["doctor", "--dir", str(tmp_path), "--postgres-uri", "postgresql://other"], _context()) == 0
        assert "[warn] baseline  asked postgresql://other" in capsys.readouterr().out


class _VectorCursor:
    """Answers the vector search check: pgvector's version, then its settings."""

    def __init__(self, version="0.8.0", ef="40", iterative="off", has_hnsw=True):
        self.answers = [(version,) if version else None, None, (ef, iterative, "vectors", has_hnsw)]
        self.statements = []

    def execute(self, statement):
        self.statements.append(statement)

    def fetchone(self):
        return self.answers.pop(0) if self.statements[-1].startswith("select extversion") else self.answers.pop()

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False


class TestVectorSearchCheck:
    """pgvector's HNSW settings: a per-source index needs ef_search at the search's k and iterative scan."""

    PG = {"VECTOR_STORE": "pgvector", "POSTGRES_URI": "postgresql://u:p@localhost/vectors"}

    def _check(self, monkeypatch, env=None, **answers):
        import psycopg

        cursor = _VectorCursor(**answers)
        monkeypatch.setattr(psycopg, "connect", lambda *a, **k: FakeConnection(cursor))
        return commands._check_vector_search({**self.PG, **(env or {})}), cursor

    def test_a_low_ef_search_and_no_iterative_scan_are_a_warning_with_the_fix(self, monkeypatch):
        check, _ = self._check(monkeypatch)
        assert check.name == "vectors" and check.level == "warn"
        assert "hnsw.ef_search is 40, below the 80 rows" in check.detail
        assert 'run ALTER DATABASE "vectors" SET hnsw.iterative_scan = strict_order' in check.detail

    def test_it_agrees_with_the_sweep(self, monkeypatch):
        """Iterative scan off with ef_search at the search's rows: the sweep builds, so no warning."""
        check, _ = self._check(monkeypatch, ef="80", iterative="off")
        assert check.level == "ok"

    def test_good_settings_are_ok(self, monkeypatch):
        check, _ = self._check(monkeypatch, ef="200", iterative="strict_order")
        assert check.level == "ok" and "hnsw.ef_search 200" in check.detail

    def test_relaxed_order_is_not_taken_as_right(self, monkeypatch):
        check, _ = self._check(monkeypatch, ef="200", iterative="relaxed_order")
        assert check.level == "warn" and "relaxed_order, which may return rows out of order" in check.detail
        assert "hnsw.iterative_scan = strict_order" in check.detail

    def test_an_old_pgvector_says_it_has_no_iterative_scan(self, monkeypatch):
        check, _ = self._check(monkeypatch, version="0.7.4", ef="40", iterative=None)
        assert check.level == "warn" and "0.7.4 has no iterative scan" in check.detail
        assert "iterative_scan = strict_order" not in check.detail
        assert 'run ALTER DATABASE "vectors" SET hnsw.ef_search = 200' in check.detail
        check, _ = self._check(monkeypatch, version="0.7.4", ef="200", iterative=None)
        assert check.level == "ok"

    def test_nothing_to_say_without_indexes_or_the_threshold(self, monkeypatch):
        check, _ = self._check(monkeypatch, {"PGVECTOR_SOURCE_INDEX_MIN_ROWS": "0"}, has_hnsw=False)
        assert check is None

    def test_nothing_on_another_store_without_pgvector_or_without_a_database(self, monkeypatch):
        assert commands._check_vector_search({"VECTOR_STORE": "faiss"}) is None
        check, _ = self._check(monkeypatch, version=None)
        assert check is None
        import psycopg

        monkeypatch.setattr(psycopg, "connect", lambda *a, **k: (_ for _ in ()).throw(OSError("refused")))
        assert commands._check_vector_search(self.PG) is None
