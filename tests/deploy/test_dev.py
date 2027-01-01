"""`docsgpt dev`: the checkout's processes as children of one terminal."""

import argparse
import contextlib
import io
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from docsgpt.deploy import dev
from docsgpt.deploy.docker import DeployError


def _args(**overrides):
    values = {"host": "127.0.0.1", "port": 7091, "ui": False, "mock_llm": False,
              "worker": True, "reload": True, "loglevel": "INFO"}
    values.update(overrides)
    return argparse.Namespace(**values)


def _named(children):
    return [child.name for child in children]


class FakeProcess:
    """A child that produces the given lines and is done."""

    def __init__(self, lines=(), code=None):
        self.stdout = iter(list(lines))
        self.code = code
        self.pid = -1

    def poll(self):
        return self.code

    def terminate(self):
        self.code = self.code if self.code is not None else -15


class HeldLock:
    """An output lock a pump holds until the test lets the notice writer have it, after ``_say`` gave up.

    The writer's wait ends as if the pump had let go of the lock at that moment, however long that took.
    """

    def __init__(self) -> None:
        self._handed_over = threading.Event()
        self._released = threading.Event()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        assert self._handed_over.wait(30), "the test never let the writer have the lock"
        return True

    def release(self) -> None:
        self._released.set()

    def release_to_the_writer(self) -> None:
        """Let the writer have the lock, and wait until it has let go of it again."""
        self._handed_over.set()
        assert self._released.wait(30), "the notice writer never let go of the lock"


class TestPlan:
    def test_the_api_and_worker_run_from_the_checkout(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DOCSGPT_HOME", raising=False)
        children = dev.plan(_args(), tmp_path, watching=False, platform="linux")
        assert _named(children) == ["api", "worker"]
        api, worker = children
        assert api.command[-6:-1] == ["api", "--host", "127.0.0.1", "--port", "7091"]
        assert api.command[-1] == "--reload"
        assert worker.command[-2:] == ["-l", "INFO"]
        for child in children:
            assert child.cwd == tmp_path
            assert child.env["DOCSGPT_HOME"] == str(tmp_path), "the checkout is the data home, not ~/.docsgpt"

    def test_a_data_home_set_in_the_shell_reaches_the_children(self, tmp_path, monkeypatch):
        """``DOCSGPT_HOME`` moves the data home; the checkout is only the fallback."""
        home = tmp_path / "elsewhere"
        monkeypatch.setenv("DOCSGPT_HOME", str(home))
        children = dev.plan(_args(), tmp_path, watching=False)
        for child in children:
            assert child.env["DOCSGPT_HOME"] == str(home)

    def test_the_children_reach_the_api_on_the_port_it_was_given(self, tmp_path, monkeypatch):
        """The worker posts FAISS indexes back to the API, and the UI talks to it, on the chosen port."""
        monkeypatch.delenv("WORKER_API_URL", raising=False)
        monkeypatch.delenv("VITE_API_HOST", raising=False)
        (tmp_path / "frontend" / "node_modules").mkdir(parents=True)
        monkeypatch.setattr(dev.shutil, "which", lambda name: f"/usr/bin/{name}")
        children = dev.plan(_args(port=7291, ui=True), tmp_path, watching=False, platform="linux")
        assert _named(children) == ["api", "worker", "ui"]
        for child in children:
            assert child.env["WORKER_API_URL"] == "http://127.0.0.1:7291"
            assert child.env["VITE_API_HOST"] == "http://127.0.0.1:7291"

    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("0.0.0.0", "http://127.0.0.1:7091"),
            ("", "http://127.0.0.1:7091"),
            ("::", "http://[::1]:7091"),
            ("0:0::0", "http://[::1]:7091"),
            ("localhost", "http://localhost:7091"),
            ("192.168.1.5", "http://192.168.1.5:7091"),
            ("::1", "http://[::1]:7091"),
        ],
    )
    def test_the_api_address_follows_the_host_it_binds(self, tmp_path, monkeypatch, host, expected):
        """A wildcard bind is reached on loopback; a specific interface only on that interface."""
        monkeypatch.delenv("WORKER_API_URL", raising=False)
        api = dev.plan(_args(host=host), tmp_path, watching=False)[0]
        assert api.env["WORKER_API_URL"] == expected

    def test_an_address_set_in_the_shell_is_kept(self, tmp_path, monkeypatch):
        """The children inherit the shell; an explicit choice there is not overridden."""
        monkeypatch.setenv("WORKER_API_URL", "http://api.internal:9000")
        monkeypatch.setenv("VITE_API_HOST", "https://example.test")
        for child in dev.plan(_args(port=7291), tmp_path, watching=False):
            assert "WORKER_API_URL" not in child.env
            assert "VITE_API_HOST" not in child.env

    def test_the_worker_restarts_on_save_when_watchfiles_is_there(self, tmp_path):
        """Celery has no reloader of its own, so it is wrapped in one."""
        worker = dev.plan(_args(), tmp_path, watching=True, platform="linux")[1]
        assert "watchfiles" in worker.command
        assert str(tmp_path / "docsgpt") in worker.command, "it watches the package, not the whole checkout"
        assert "docsgpt worker" in " ".join(worker.command)

    def test_without_watchfiles_the_worker_still_runs(self, tmp_path):
        worker = dev.plan(_args(), tmp_path, watching=False)[1]
        assert "watchfiles" not in " ".join(worker.command)

    def test_no_reload_leaves_both_alone(self, tmp_path):
        children = dev.plan(_args(reload=False), tmp_path, watching=True)
        assert "--reload" not in children[0].command
        assert "watchfiles" not in " ".join(children[1].command)

    def test_no_worker(self, tmp_path):
        assert _named(dev.plan(_args(worker=False), tmp_path, watching=False)) == ["api"]

    @pytest.fixture
    def analytics_on(self, monkeypatch):
        monkeypatch.setattr(dev, "analytics_enabled", lambda home: True)

    @pytest.fixture
    def analytics_off(self, monkeypatch):
        monkeypatch.setattr(dev, "analytics_enabled", lambda home: False)

    def test_a_solo_pool_worker_gets_an_analytics_worker_next_to_it(self, tmp_path, analytics_on):
        """macOS and Windows run the solo pool, which a minutes-long sweep would hold while searches time out."""
        children = dev.plan(_args(), tmp_path, watching=False, platform="darwin")
        assert _named(children) == ["api", "worker", "analytics"]
        analytics = children[2]
        assert analytics.command[-4:] == ["worker", "--analytics", "-l", "INFO"]
        assert analytics.cwd == tmp_path
        assert analytics.env == children[1].env

    def test_the_analytics_worker_restarts_on_save_like_the_worker(self, tmp_path, analytics_on):
        analytics = dev.plan(_args(), tmp_path, watching=True, platform="win32")[2]
        assert "watchfiles" in analytics.command
        assert analytics.command[analytics.command.index("--args") + 1] == "worker --analytics -l INFO"

    @pytest.mark.parametrize("platform", ["darwin", "win32"])
    def test_with_analytics_off_no_analytics_worker_idles(self, tmp_path, analytics_off, platform):
        """Beat schedules no sweep while it is off, and turning it on means restarting ``docsgpt dev``."""
        children = dev.plan(_args(), tmp_path, watching=False, platform=platform)
        assert _named(children) == ["api", "worker"]

    def test_the_switch_is_read_from_the_children_s_data_home(self, tmp_path, monkeypatch):
        """Their DOCSGPT_HOME is the checkout unless the shell sets one, so its .env is theirs."""
        monkeypatch.delenv("DOCSGPT_HOME", raising=False)
        seen = []
        monkeypatch.setattr(dev, "analytics_enabled", lambda home: seen.append(home) or True)
        dev.plan(_args(), tmp_path, watching=False, platform="darwin")
        assert seen == [tmp_path]

    def test_the_switch_is_read_from_the_home_s_env_file(self, tmp_path, monkeypatch):
        monkeypatch.delenv("DOCSGPT_ENV_FILE", raising=False)
        monkeypatch.delenv("DECISION_ANALYTICS_ENABLED", raising=False)
        (tmp_path / ".env").write_text("DECISION_ANALYTICS_ENABLED=true\n")
        assert dev.analytics_enabled(tmp_path) is True
        (tmp_path / ".env").write_text("DECISION_ANALYTICS_ENABLED=false\n")
        assert dev.analytics_enabled(tmp_path) is False

    def test_the_switch_follows_an_env_file_and_the_shell_like_the_children(self, tmp_path, monkeypatch):
        """They inherit DOCSGPT_ENV_FILE and every exported variable, which wins over the file."""
        monkeypatch.delenv("DECISION_ANALYTICS_ENABLED", raising=False)
        env_file = tmp_path / "custom.env"
        env_file.write_text("DECISION_ANALYTICS_ENABLED=true\n")
        monkeypatch.setenv("DOCSGPT_ENV_FILE", str(env_file))
        assert dev.analytics_enabled(tmp_path / "home") is True
        monkeypatch.setenv("DECISION_ANALYTICS_ENABLED", "false")
        assert dev.analytics_enabled(tmp_path / "home") is False

    def test_settings_that_do_not_load_still_start_the_analytics_worker(self, tmp_path, monkeypatch):
        """As before the switch was read: the children report the broken settings themselves."""
        monkeypatch.setenv("DOCSGPT_ENV_FILE", str(tmp_path / "missing.env"))
        assert dev.analytics_enabled(tmp_path) is True

    @pytest.mark.parametrize("enabled", [True, False])
    def test_a_prefork_worker_keeps_the_analytics_queue(self, tmp_path, monkeypatch, enabled):
        monkeypatch.setattr(dev, "analytics_enabled", lambda home: enabled)
        assert _named(dev.plan(_args(), tmp_path, watching=False, platform="linux")) == ["api", "worker"]

    def test_no_worker_means_no_analytics_worker(self, tmp_path, analytics_on):
        assert _named(dev.plan(_args(worker=False), tmp_path, watching=False, platform="darwin")) == ["api"]

    def test_every_label_lines_up(self):
        lines = [dev._line(name, "x", colour=False) for name in ("api", "worker", "analytics", "ui", "llm")]
        assert len({line.index("|") for line in lines}) == 1, lines

    def test_the_mock_llm_starts_first_and_the_others_are_pointed_at_it(self, tmp_path):
        """A dev loop that needs no API key: the mock has to be up before the API asks it anything."""
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "mock_llm.py").write_text("", encoding="utf-8")
        children = dev.plan(_args(mock_llm=True), tmp_path, watching=False, platform="linux")
        assert _named(children) == ["llm", "api", "worker"]
        api = children[1]
        assert api.env["LLM_PROVIDER"] == "openai"
        assert api.env["OPENAI_BASE_URL"] == f"http://127.0.0.1:{dev.MOCK_LLM_PORT}/v1"
        assert api.env["API_KEY"], "the client wants some key, even a placeholder"
        assert "OPENAI_BASE_URL" not in children[0].env, "the mock itself does not need pointing at itself"

    def test_a_missing_mock_llm_script_is_reported(self, tmp_path):
        with pytest.raises(DeployError, match="mock LLM"):
            dev.plan(_args(mock_llm=True), tmp_path, watching=False)

    def test_the_ui_needs_its_dependencies(self, tmp_path):
        (tmp_path / "frontend").mkdir()
        with pytest.raises(DeployError, match="node_modules"):
            dev.plan(_args(ui=True), tmp_path, watching=False)

    def test_the_ui_needs_npm_on_path(self, tmp_path, monkeypatch):
        (tmp_path / "frontend" / "node_modules").mkdir(parents=True)
        monkeypatch.setattr(dev.shutil, "which", lambda name: None)
        with pytest.raises(DeployError, match="npm"):
            dev.plan(_args(ui=True), tmp_path, watching=False)

    @pytest.mark.parametrize(
        "npm",
        ["/usr/local/bin/npm", r"C:\nodejs\npm.CMD", r"C:\Program Files\nodejs\npm.CMD", "bin/npm", "link/../bin/npm"],
    )
    def test_the_ui_runs_in_the_frontend_directory(self, tmp_path, monkeypatch, npm):
        (tmp_path / "frontend" / "node_modules").mkdir(parents=True)
        monkeypatch.setattr(dev.shutil, "which", lambda name: npm)
        children = dev.plan(_args(ui=True), tmp_path, watching=False)
        ui = children[-1]
        assert ui.name == "ui"
        assert ui.command == [str(Path(npm).absolute()), "run", "dev"]
        assert ui.cwd == tmp_path / "frontend"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX follows a symlink before the .. after it")
    def test_the_ui_runs_the_npm_found_through_a_symlink(self, tmp_path, monkeypatch):
        (tmp_path / "frontend" / "node_modules").mkdir(parents=True)
        (tmp_path / "real" / "nested").mkdir(parents=True)
        npm = tmp_path / "real" / "bin" / "npm"
        npm.parent.mkdir()
        npm.write_text("#!/bin/sh\n", encoding="utf-8")
        npm.chmod(0o755)
        (tmp_path / "link").symlink_to(tmp_path / "real" / "nested")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PATH", "link/../bin")
        ui = dev.plan(_args(ui=True), tmp_path, watching=False)[-1]
        assert os.path.isabs(ui.command[0])
        assert os.path.samefile(ui.command[0], npm)


class TestRun:
    def _spawn(self, processes):
        made = iter(processes)

        def spawn(command, **kwargs):
            return next(made)

        return spawn

    def test_output_is_prefixed_with_the_child_that_wrote_it(self, tmp_path):
        out = io.StringIO()
        children = [dev.Child(name="api", command=["true"], cwd=tmp_path)]
        code = dev.run(children, out=out, spawn=self._spawn([FakeProcess(["hello\n"], code=0)]),
                       sleep=lambda _: None, colour=False)
        assert f"{'api'.ljust(dev.WIDTH)} | hello" in out.getvalue()
        assert code == 1, "a child that ends by itself ends the session, however it exited"

    def test_output_in_flight_is_not_lost_when_run_returns(self, tmp_path):
        """The reader is a thread: without joining it, a child's last lines can never be printed."""
        out = io.StringIO()
        lines = [f"line {number}\n" for number in range(200)]
        children = [dev.Child(name="api", command=["x"], cwd=tmp_path)]
        code = dev.run(children, out=out, spawn=self._spawn([FakeProcess(lines, code=0)]),
                       sleep=lambda _: None, colour=False)
        assert code == 1
        printed = out.getvalue()
        assert "line 0" in printed and "line 199" in printed, "every line the child wrote is printed"

    def test_a_failing_child_returns_its_code(self, tmp_path):
        out = io.StringIO()
        children = [dev.Child(name="api", command=["false"], cwd=tmp_path)]
        code = dev.run(children, out=out, spawn=self._spawn([FakeProcess(code=2)]),
                       sleep=lambda _: None, colour=False)
        assert code == 2
        assert "exited with 2" in out.getvalue()

    def test_an_interrupt_stops_quietly(self, tmp_path):
        out = io.StringIO()

        def sleep(_):
            raise KeyboardInterrupt

        children = [dev.Child(name="api", command=["sleep"], cwd=tmp_path)]
        code = dev.run(children, out=out, spawn=self._spawn([FakeProcess()]), sleep=sleep, colour=False)
        assert code == 0
        assert "Stopping" in out.getvalue()

    def test_a_second_interrupt_during_shutdown_still_kills(self, tmp_path, monkeypatch):
        """Ctrl-C twice is what you press when it did not die; it must not leave children behind."""
        sent = []
        monkeypatch.setattr(dev, "_signal", lambda process, number: sent.append(number))

        def sleep(_):
            raise KeyboardInterrupt

        children = [dev.Child(name="api", command=["sleep"], cwd=tmp_path)]
        code = dev.run(children, out=io.StringIO(), spawn=self._spawn([FakeProcess()]),
                       sleep=sleep, colour=False, grace=5)
        assert code == 0
        assert signal.SIGINT in sent
        assert dev.KILL in sent, "the second interrupt escalates instead of escaping"

    def test_children_get_the_checkout_environment(self, tmp_path, monkeypatch):
        seen = {}

        def spawn(command, **kwargs):
            seen.update(kwargs)
            return FakeProcess(code=0)

        monkeypatch.setenv("SOMETHING_ELSE", "kept")
        children = [dev.Child(name="api", command=["x"], cwd=tmp_path, env={"DOCSGPT_HOME": str(tmp_path)})]
        dev.run(children, out=io.StringIO(), spawn=spawn, sleep=lambda _: None, colour=False)
        assert seen["env"]["DOCSGPT_HOME"] == str(tmp_path)
        assert seen["env"]["SOMETHING_ELSE"] == "kept", "the shell's environment is kept, not replaced"
        assert seen["cwd"] == str(tmp_path)
        assert seen["start_new_session"] is (sys.platform != "win32")


class TestReloadingCommand:
    def test_an_interpreter_path_with_spaces_survives(self):
        launcher = ["/opt/my venv/bin/python", "-m", "docsgpt"]
        command = dev._reloading_command(launcher, ["worker"], Path("/srv/pkg"), "linux")
        assert "'/opt/my venv/bin/python' -m docsgpt worker" in command
        assert command[-1] == str(Path("/srv/pkg"))

    @pytest.mark.skipif(not dev.watchfiles_available(), reason="runs the command through the watchfiles CLI")
    def test_on_windows_the_worker_args_reach_the_cli_through_watchfiles(self, tmp_path, monkeypatch):
        from watchfiles import cli as watchfiles_cli
        from watchfiles.run import run_function

        (tmp_path / "docsgpt").mkdir()
        python = r"D:\My Projects\DocsGPT\.venv\Scripts\python.exe"
        launcher = [python, "-m", "docsgpt"]
        worker = dev.plan(_args(), tmp_path, watching=True, platform="win32", launcher=launcher)[1]
        delivered = []

        def run_process(*paths, target, target_type, **kwargs):
            assert target_type == "function"
            run_function(target, None, (), {})

        monkeypatch.setattr("docsgpt.cli.main", lambda argv=None: delivered.append(sys.argv[1:]))
        monkeypatch.setattr(watchfiles_cli, "run_process", run_process)
        monkeypatch.setattr(sys, "argv", list(sys.argv))
        watchfiles_cli.cli(*worker.command[3:])

        assert delivered == [["worker", "-l", "INFO"]]


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="SIGHUP, process groups and kill(2) are POSIX")


#: POSIX-only signals, None where the platform lacks them (Windows), so this module still imports there.
SIGHUP = getattr(signal, "SIGHUP", None)
SIGKILL = getattr(signal, "SIGKILL", None)


def _stop_signals():
    return [SIGHUP, signal.SIGTERM] if SIGHUP is not None and sys.platform != "win32" else []


@posix_only
class TestStopSignals:
    """Closing the terminal (SIGHUP) or a polite kill (SIGTERM) must stop the children, as Ctrl-C does.

    The children run in their own sessions, so nothing else reaches them: a supervisor that dies of the
    signal leaves the API, the worker and its beat running with ppid 1, holding the port and the beat lock.
    """

    @pytest.fixture(autouse=True)
    def _a_stray_signal_fails_the_test_instead_of_killing_pytest(self):
        """Also a terminal session's Ctrl-C: an xdist worker starts with SIGINT ignored, which run() keeps."""

        def fail(number, frame):
            raise AssertionError(f"signal {number} reached the test instead of the supervisor")

        saved = {number: signal.signal(number, fail) for number in _stop_signals()}
        saved[signal.SIGINT] = signal.signal(signal.SIGINT, signal.default_int_handler)
        yield
        for number, handler in saved.items():
            signal.signal(number, handler)

    def _record(self, monkeypatch, *, exits_on=(signal.SIGINT, SIGKILL)):
        sent = []

        def fake_signal(process, number):
            sent.append(number)
            if number in exits_on and process.code is None:
                process.code = -number

        monkeypatch.setattr(dev, "_signal", fake_signal)
        return sent

    def _spawn(self, processes):
        made = iter(processes)
        return lambda command, **kwargs: next(made)

    @pytest.mark.parametrize("number", _stop_signals())
    def test_the_signal_stops_every_child_like_an_interrupt(self, tmp_path, monkeypatch, number):
        sent = self._record(monkeypatch)
        out = io.StringIO()
        waits = []

        def sleep(_):
            waits.append(1)
            if len(waits) == 1:
                os.kill(os.getpid(), number)

        children = [dev.Child(name=name, command=["x"], cwd=tmp_path) for name in ("llm", "api", "worker")]
        processes = [FakeProcess() for _ in children]
        code = dev.run(children, out=out, spawn=self._spawn(processes), sleep=sleep, colour=False, grace=5)
        assert code == 0
        assert sent == [signal.SIGINT] * 3 + [SIGKILL] * 3, (
            "each child's group is interrupted, and what is left of it once the child is gone is killed"
        )
        assert len(waits) == 1, "the children went on the interrupt, so nothing was waited for"
        assert "Stopping on" in out.getvalue()

    @pytest.mark.parametrize("number", _stop_signals())
    def test_the_previous_handlers_are_put_back(self, tmp_path, monkeypatch, number):
        self._record(monkeypatch)
        before = signal.getsignal(number)
        dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=io.StringIO(),
                spawn=self._spawn([FakeProcess(code=0)]), sleep=lambda _: None, colour=False)
        assert signal.getsignal(number) is before

    def test_a_hangup_ignored_by_nohup_stays_ignored(self, tmp_path, monkeypatch):
        """``nohup docsgpt dev`` asks to outlive the terminal; that choice is not overridden."""
        sent = self._record(monkeypatch)
        previous = signal.signal(SIGHUP, signal.SIG_IGN)
        try:
            calls = []
            seen = []

            def sleep(_):
                calls.append(1)
                seen.append(signal.getsignal(SIGHUP))
                if len(calls) == 1:
                    os.kill(os.getpid(), SIGHUP)
                elif len(calls) == 3:
                    raise KeyboardInterrupt

            dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=io.StringIO(),
                    spawn=self._spawn([FakeProcess()]), sleep=sleep, colour=False)
            assert len(calls) >= 3, "the hangup did not stop the session"
            assert set(seen) == {signal.SIG_IGN}, "SIGHUP stays ignored while the session runs"
            assert sent == [signal.SIGINT, SIGKILL]
        finally:
            signal.signal(SIGHUP, previous)

    def test_children_can_be_interrupted_even_when_this_process_ignores_it(self, tmp_path):
        """Started in the background by a script, a process begins with SIGINT ignored, and its children
        inherit that. SIGINT is how the children are asked to stop, so they must start without it ignored."""
        seen = []

        def spawn(command, **kwargs):
            seen.append(signal.getsignal(signal.SIGINT))
            return FakeProcess(code=0)

        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=io.StringIO(), spawn=spawn,
                    sleep=lambda _: None, colour=False)
            after = signal.getsignal(signal.SIGINT)
        finally:
            signal.signal(signal.SIGINT, previous)
        assert seen and signal.SIG_IGN not in seen, "a handled signal is reset to its default in the child"
        assert after is signal.SIG_IGN, "and this process ignores it again afterwards"

    @pytest.mark.parametrize("second", [signal.SIGTERM, signal.SIGINT])
    def test_a_second_signal_during_shutdown_kills_without_waiting(self, tmp_path, monkeypatch, second):
        """A second SIGTERM or Ctrl-C means hurry."""
        sent = self._record(monkeypatch, exits_on=(SIGKILL,))
        waits = []

        def sleep(_):
            waits.append(1)
            os.kill(os.getpid(), signal.SIGTERM if len(waits) == 1 else second)

        code = dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=io.StringIO(),
                       spawn=self._spawn([FakeProcess()]), sleep=sleep, colour=False, grace=30)
        assert code == 0
        assert sent == [signal.SIGINT, SIGKILL]
        assert len(waits) <= 3, "the second signal ends the grace period instead of waiting it out"

    def test_a_hangup_delivered_twice_still_gets_the_grace_period(self, tmp_path, monkeypatch):
        """A closing terminal sends SIGHUP from the shell and again from the kernel. That is one event: the
        children still get their grace period, so the beat releases its lock."""
        sent = self._record(monkeypatch, exits_on=(SIGKILL,))
        waits = []

        def sleep(_):
            waits.append(1)
            if len(waits) <= 2:
                os.kill(os.getpid(), SIGHUP)

        code = dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=io.StringIO(),
                       spawn=self._spawn([FakeProcess()]), sleep=sleep, colour=False, grace=0.3)
        assert code == 0
        assert sent == [signal.SIGINT, SIGKILL]
        assert len(waits) > 3, "the repeated hangup did not cut the grace period short"

    def test_a_signal_while_the_children_are_being_stopped_does_not_strand_the_rest(self, tmp_path, monkeypatch):
        """A closing terminal can deliver SIGHUP more than once; every child still gets its interrupt."""
        sent = []

        def fake_signal(process, number):
            sent.append(number)
            if number == signal.SIGINT and len(sent) == 1:
                os.kill(os.getpid(), SIGHUP)
            process.code = -number

        monkeypatch.setattr(dev, "_signal", fake_signal)
        delivered = []

        def sleep(_):
            if not delivered:
                delivered.append(1)
                os.kill(os.getpid(), signal.SIGTERM)

        children = [dev.Child(name=name, command=["x"], cwd=tmp_path) for name in ("api", "worker", "ui")]
        code = dev.run(children, out=io.StringIO(), spawn=self._spawn([FakeProcess() for _ in children]),
                       sleep=sleep, colour=False, grace=5)
        assert code == 0
        assert sent.count(signal.SIGINT) == 3

    def test_a_signal_while_stopping_is_announced_cannot_skip_the_shutdown(self, tmp_path, monkeypatch):
        """The window the review found: the second SIGHUP of a closing terminal lands while "Stopping" is
        written. It must not escape the cleanup and leave the children running."""
        sent = self._record(monkeypatch)

        class Announcing(io.StringIO):
            def write(self, text):
                if "Stopping" in text:
                    os.kill(os.getpid(), SIGHUP)
                    os.kill(os.getpid(), signal.SIGTERM)
                return super().write(text)

        def sleep(_):
            os.kill(os.getpid(), SIGHUP)

        code = dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=Announcing(),
                       spawn=self._spawn([FakeProcess()]), sleep=sleep, colour=False, grace=5)
        assert code == 0
        assert signal.SIGINT in sent and SIGKILL in sent

    def test_a_terminal_that_is_gone_does_not_stop_the_shutdown(self, tmp_path, monkeypatch):
        """After a hangup the terminal answers writes with EIO; the children are stopped anyway."""
        sent = self._record(monkeypatch)

        class Gone(io.StringIO):
            def write(self, text):
                raise OSError(5, "Input/output error")

        def sleep(_):
            os.kill(os.getpid(), SIGHUP)

        code = dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=Gone(),
                       spawn=self._spawn([FakeProcess()]), sleep=sleep, colour=False, grace=5)
        assert code == 0
        assert sent == [signal.SIGINT, SIGKILL]

    def test_a_terminal_held_by_a_child_s_output_does_not_hold_up_the_shutdown(self):
        """A pump blocked on a paused terminal (Ctrl-S) holds the output lock; the notice is skipped."""
        held = HeldLock()
        out = io.StringIO()
        started = time.monotonic()
        dev._say(out, held, "Stopping ...", timeout=0.05)
        waited = time.monotonic() - started
        held.release_to_the_writer()
        assert waited < 1
        assert out.getvalue() == ""
        dev._say(out, threading.Lock(), "Stopping ...", timeout=0.05)
        assert out.getvalue() == "Stopping ..."

    def test_a_notice_skipped_is_never_written_late(self):
        """The writer can get the lock just after the supervisor gave up on it. Written then, a skipped
        "Stopping" or "exited" line would land after the lines that followed it."""
        held = HeldLock()
        out = io.StringIO()
        dev._say(out, held, "child | exited with 1\n", timeout=0.05)
        held.release_to_the_writer()
        out.write("Stopping ...\n")
        assert out.getvalue() == "Stopping ...\n"

    def test_a_signal_as_a_child_starts_still_stops_that_child(self, tmp_path, monkeypatch):
        """A stop arriving after ``spawn`` returns, before the child is recorded, must not lose that child."""
        sent = self._record(monkeypatch)
        made = iter([FakeProcess(), FakeProcess()])

        def spawn(command, **kwargs):
            process = next(made)
            os.kill(os.getpid(), signal.SIGTERM)  # handled before spawn's caller gets the process back
            return process

        children = [dev.Child(name=name, command=["x"], cwd=tmp_path) for name in ("api", "worker")]
        code = dev.run(children, out=io.StringIO(), spawn=spawn, sleep=lambda _: None, colour=False, grace=5)
        assert code == 0
        assert sent == [signal.SIGINT, SIGKILL], "the child that was starting is stopped, and no other starts"

    def test_a_signal_as_a_child_starts_still_reads_that_child_s_output(self, tmp_path, monkeypatch):
        """The held signal is acted on as the child is recorded; its output must already be read by then.

        A child that logs on its way out would otherwise block on a full pipe until it is killed, and the
        lines that say why it stopped are lost.
        """
        self._record(monkeypatch)

        def spawn(command, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)  # held until the child is recorded
            return FakeProcess(lines=["shutting down cleanly\n"])

        out = io.StringIO()
        code = dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=out, spawn=spawn,
                       sleep=lambda _: None, colour=False, grace=5)
        assert code == 0
        assert "api       | shutting down cleanly" in out.getvalue()

    def test_a_stop_notice_does_not_wait_on_a_blocked_output(self):
        """A full stdout pipe (``docsgpt dev | less``, paused) must not hold the supervisor before it stops."""
        release = threading.Event()

        class Blocked(io.StringIO):
            def write(self, text):
                release.wait(30)
                return 0

        finished = threading.Event()
        caller = threading.Thread(
            target=lambda: (dev._say(Blocked(), threading.Lock(), "Stopping ...", timeout=0.2), finished.set()),
            daemon=True,
        )
        caller.start()
        try:
            assert finished.wait(2), "the notice held the supervisor while the output was blocked"
        finally:
            release.set()

    def test_a_child_that_cannot_start_still_stops_the_ones_that_did(self, tmp_path, monkeypatch):
        """A spawn that raises reaches the cleanup as no interrupt does; a signal there must not replace it."""
        sent = []

        def fake_signal(process, number):
            sent.append(number)
            if len(sent) == 1:
                os.kill(os.getpid(), signal.SIGTERM)

        monkeypatch.setattr(dev, "_signal", fake_signal)
        made = iter([FakeProcess()])

        def spawn(command, **kwargs):
            process = next(made, None)
            if process is None:
                raise FileNotFoundError("npm")
            return process

        children = [dev.Child(name=name, command=["x"], cwd=tmp_path) for name in ("api", "ui")]
        with pytest.raises(FileNotFoundError):
            dev.run(children, out=io.StringIO(), spawn=spawn, sleep=lambda _: None, colour=False, grace=5)
        assert sent == [signal.SIGINT, SIGKILL], "the started child was stopped, and the signal only hurried"

    def test_readers_share_one_deadline(self, tmp_path):
        """Each pump blocked on a child's pipe used to get the whole grace period, one after another."""
        release = threading.Event()

        def blocked():
            release.wait(30)
            return
            yield  # pragma: no cover - a generator that never yields

        processes = []
        for _ in range(3):
            process = FakeProcess(code=0)
            process.stdout = blocked()
            processes.append(process)
        children = [dev.Child(name=name, command=["x"], cwd=tmp_path) for name in ("llm", "api", "worker")]
        started = time.monotonic()
        try:
            dev.run(children, out=io.StringIO(), spawn=self._spawn(processes), sleep=lambda _: None,
                    colour=False, grace=0.4)
            took = time.monotonic() - started
        finally:
            release.set()
        assert took < 0.8, f"three blocked readers took {took:.2f}s against a 0.4s grace period"

    def test_output_that_cannot_be_printed_is_still_drained(self, tmp_path):
        """A child blocks on a full pipe if nobody reads it, and a blocked child cannot shut down."""

        class Gone(io.StringIO):
            def write(self, text):
                raise OSError(5, "Input/output error")

        lines = iter([f"line {number}\n" for number in range(500)])
        process = FakeProcess()
        process.stdout = lines
        dev._pump(dev.Child(name="api", command=["x"], cwd=tmp_path), process, Gone(), threading.Lock(), False)
        assert next(lines, None) is None, "every line was read"


@posix_only
class TestStopRequests:
    """The handler every stop signal reaches: the first one stops the session, the rest only hurry it."""

    @pytest.mark.parametrize("number", [SIGHUP, signal.SIGTERM])
    def test_the_first_signal_stops_and_a_repeat_does_not_raise(self, number):
        requests = dev._StopRequests()
        with pytest.raises(dev.Terminated) as raised:
            requests(number, None)
        assert raised.value.number == number
        requests(number, None)  # no exception: the shutdown it would interrupt is the one under way
        requests(signal.SIGINT, None)

    def test_a_signal_as_the_hold_ends_does_not_take_over_from_the_held_one(self):
        """SIGTERM lands just after the hold ends and before the held SIGHUP is acted on.

        The held SIGHUP was first, so it stops the session; the SIGTERM behind it hurries, by the usual rule.
        """

        class LateSigterm(dev._StopRequests):
            def __setattr__(self, name, value):
                super().__setattr__(name, value)
                if name == "_deferring" and value is False and self.__dict__.pop("armed", False):
                    self(signal.SIGTERM, None)

        requests = LateSigterm()
        requests.armed = True
        with pytest.raises(dev.Terminated) as raised:
            with requests.deferred():
                requests(SIGHUP, None)
        assert raised.value.number == SIGHUP
        assert requests.hurry.is_set()

    def test_ctrl_c_stops_as_an_interrupt(self):
        requests = dev._StopRequests()
        with pytest.raises(KeyboardInterrupt) as raised:
            requests(signal.SIGINT, None)
        assert not isinstance(raised.value, dev.Terminated)
        assert requests.stopping

    @pytest.mark.parametrize("second, hurries", [
        (signal.SIGINT, True), (signal.SIGTERM, True), (SIGHUP, False),
    ])
    def test_which_repeats_hurry(self, second, hurries):
        requests = dev._StopRequests()
        requests.stopping = True
        requests(second, None)
        assert requests.hurry.is_set() is hurries

    def test_a_sigterm_after_a_held_hangup_still_hurries(self):
        """While a child starts, the first signal is held; a SIGTERM behind it must not be dropped."""
        requests = dev._StopRequests()
        with pytest.raises(dev.Terminated) as raised:
            with requests.deferred():
                requests(SIGHUP, None)
                requests(signal.SIGTERM, None)
        assert raised.value.number == SIGHUP
        assert requests.hurry.is_set()

    def test_a_held_hangup_delivered_twice_keeps_the_grace_period(self):
        requests = dev._StopRequests()
        with pytest.raises(dev.Terminated):
            with requests.deferred():
                requests(SIGHUP, None)
                requests(SIGHUP, None)
        assert not requests.hurry.is_set()

    def test_a_signal_handled_inside_another_s_hurry_does_not_wait_on_it(self):
        """A second signal can be handled while the first handler is inside ``hurry.set()``, on the same thread.

        A lock taken there would be held by the handler it interrupted, and the supervisor would hang.
        """
        requests = dev._StopRequests()
        requests.stopping = True
        inside_set = getattr(requests.hurry, "_cond", contextlib.nullcontext())

        def nested():
            with inside_set:
                requests(signal.SIGINT, None)

        handler = threading.Thread(target=nested, daemon=True)
        handler.start()
        handler.join(2)
        assert not handler.is_alive(), "the nested handler waited on a lock its own thread holds"
        assert requests.hurry.is_set()

    def test_a_session_ended_by_a_child_takes_signals_as_hurry(self):
        """Once ``run`` is stopping for any reason, no signal raises into its cleanup."""
        requests = dev._StopRequests()
        requests.stopping = True
        requests(signal.SIGTERM, None)
        assert requests.hurry.is_set()


@posix_only
class TestSignalGroups:
    def test_a_group_is_signalled_after_its_leader_has_exited(self, monkeypatch):
        """A reloader that exited can leave its server behind in its group; the group is still signalled."""
        sent = []
        monkeypatch.setattr(dev.os, "killpg", lambda group, number: sent.append((group, number)))
        leader = FakeProcess(code=0)
        leader.pid = 4242
        dev._signal(leader, signal.SIGINT)
        assert sent == [(4242, signal.SIGINT)]

    @pytest.mark.parametrize("pid", [-1, 0, 1])
    def test_never_this_group_or_init(self, monkeypatch, pid):
        sent = []
        monkeypatch.setattr(dev.os, "killpg", lambda group, number: sent.append((group, number)))
        process = FakeProcess()
        process.pid = pid
        dev._signal(process, SIGKILL)
        assert sent == []

    def test_a_group_that_is_gone_is_not_an_error(self, monkeypatch):
        asked = []

        def gone(group, number):
            asked.append((group, number))
            raise ProcessLookupError(3, "No such process")

        monkeypatch.setattr(dev.os, "killpg", gone)
        process = FakeProcess(code=0)
        process.pid = 4242
        dev._signal(process, signal.SIGINT)
        assert asked == [(4242, signal.SIGINT)]

    def test_stop_signals_every_group_whatever_its_leader_did(self, monkeypatch):
        sent = []
        monkeypatch.setattr(dev, "_signal", lambda process, number: sent.append((process.pid, number)))
        # The ids are made up: a real group with one of them must not hold the wait open.
        monkeypatch.setattr(dev, "_group_alive", lambda process: False)
        running, exited = FakeProcess(), FakeProcess(code=0)
        running.pid, exited.pid = 101, 102
        running.code = None

        def sleep(_):
            running.code = 0

        dev._stop([(None, running), (None, exited)], 5, sleep)
        assert sent == [(101, signal.SIGINT), (102, signal.SIGINT), (101, SIGKILL), (102, SIGKILL)]


class TestStopSignalsElsewhere:
    def test_this_module_collects_where_there_is_no_sighup_or_sigkill(self):
        """Windows has neither; a module that names them at import fails to collect there, Windows tests and all."""
        script = (
            "import signal, sys\n"
            "for name in ('SIGHUP', 'SIGKILL'):\n"
            "    if hasattr(signal, name):\n"
            "        delattr(signal, name)\n"
            "import pytest\n"
            "sys.exit(pytest.main(['--collect-only', '-q', '-p', 'no:cacheprovider', sys.argv[1]]))\n"
        )
        result = subprocess.run([sys.executable, "-c", script, __file__], capture_output=True, text=True,
                                cwd=Path(__file__).resolve().parents[2], timeout=120)
        assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]

    @posix_only
    def test_an_interrupt_as_the_handlers_go_in_puts_back_the_ones_installed(self, monkeypatch):
        """A signal can be handled between installing one handler and recording what it replaced."""
        current = {number: object() for number in (signal.SIGINT, SIGHUP, signal.SIGTERM)}
        before = dict(current)

        def fake_signal(number, handler):
            old, current[number] = current[number], handler
            if handler is not before[number] and number == SIGHUP:
                raise KeyboardInterrupt  # handled just after this one went in
            return old

        monkeypatch.setattr(dev.signal, "signal", fake_signal)
        monkeypatch.setattr(dev.signal, "getsignal", lambda number: current[number])
        with pytest.raises(KeyboardInterrupt):
            dev._on_stop_signals(lambda *args: None, names=("SIGINT", "SIGHUP", "SIGTERM"))
        assert current == before

    def test_an_interrupt_before_the_session_starts_leaves_no_handler_behind(self, tmp_path, monkeypatch):
        before = signal.getsignal(signal.SIGTERM)

        def interrupted(handler):
            raise KeyboardInterrupt

        monkeypatch.setattr(dev, "_children_take_interrupts", interrupted)
        with contextlib.suppress(KeyboardInterrupt):
            dev.run([dev.Child(name="api", command=["x"], cwd=tmp_path)], out=io.StringIO(),
                    spawn=lambda *a, **k: pytest.fail("started a child"), sleep=lambda _: None, colour=False)
        assert signal.getsignal(signal.SIGTERM) is before

    def test_windows_keeps_its_own_console_handling(self, monkeypatch):
        """Windows has no SIGHUP and no process groups to signal; nothing is installed there."""
        installed = []
        monkeypatch.setattr(dev.signal, "signal", lambda *args: installed.append(args))
        restore = dev._on_stop_signals(lambda *args: None, platform="win32")
        restore()
        assert installed == []

    def test_off_the_main_thread_nothing_is_installed(self):
        """``signal.signal`` raises off the main thread; run() is still usable from one."""
        results = []

        def body():
            restore = dev._on_stop_signals(lambda *args: None)
            restore()
            results.append("ok")

        thread = threading.Thread(target=body)
        thread.start()
        thread.join()
        assert results == ["ok"]

    @posix_only
    def test_a_handler_installed_outside_python_is_left_alone(self, monkeypatch):
        """``signal.signal`` returns None for a handler Python did not install; it cannot be put back."""
        calls = []

        def fake_signal(number, handler):
            calls.append((number, handler))
            return None

        monkeypatch.setattr(dev.signal, "signal", fake_signal)
        monkeypatch.setattr(dev.signal, "getsignal", lambda number: None)
        restore = dev._on_stop_signals(lambda *args: None)
        installed = len(calls)
        restore()
        assert installed == 2
        assert len(calls) == installed, "nothing is restored, and None is never passed to signal.signal"


_SUPERVISOR = '''
import sys
from pathlib import Path

from docsgpt.deploy import dev

child = """
import os, signal, subprocess, sys, time
if sys.argv[1] == "stubborn":
    signal.signal(signal.SIGINT, signal.SIG_IGN)
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
try:
    # Inside the try: the test signals once it reads this, and the interrupt must find the handler.
    print(f"pids {os.getpid()} {grandchild.pid}", flush=True)
    time.sleep(600)
except KeyboardInterrupt:
    print("child stopped politely", flush=True)
"""
command = [sys.executable, "-c", child, sys.argv[2]]
import signal
import subprocess


def spawn(*args, **kwargs):
    """Start the child and record its group, so the test can clean up even if the child never reports."""
    process = subprocess.Popen(*args, **kwargs)
    with open(sys.argv[4], "a") as record:
        record.write(f"{process.pid}\\n")
    return process


# Start as a terminal session would, whatever ran the tests: nohup ignores SIGHUP, an xdist worker SIGINT.
signal.signal(signal.SIGHUP, signal.SIG_DFL)
signal.signal(signal.SIGINT, signal.default_int_handler)
if sys.argv[3] == "launched-in-background":
    # What `docsgpt dev &` in a non-interactive script starts with.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
elif sys.argv[3] == "nohup":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
# As the dev command ends, so the way out is checked as well as the children.
sys.exit(dev.session([dev.Child("api", command, Path.cwd())], grace=float(sys.argv[1]), colour=False,
                     spawn=spawn))
'''


def _read_until(stream, seen: bytearray, done, within: float) -> bool:
    """Read stream into seen until done(seen), the end of it, or within seconds; a hang fails."""
    deadline = time.monotonic() + within
    while not done(seen):
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        ready, _, _ = select.select([stream], [], [], left)
        if ready:
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                return False
            seen += chunk
    return True


_PIDS = re.compile(rb"pids (\d+) (\d+)\n")


def _alive(pid: int) -> bool:
    """Whether ``pid`` runs; a zombie does not (in a container pytest may be PID 1, and reap nothing)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _kill_what_is_left(pids: list[int]) -> None:
    """Kill the process groups of ``pids``, so a failing test leaves nothing running."""
    for pid in pids:
        # A group that is already gone (ESRCH) is what a passing test leaves; nothing to clean up.
        with contextlib.suppress(OSError):
            os.killpg(os.getpgid(pid), SIGKILL)


def _kill_recorded_groups(record: Path) -> None:
    """Kill every process group the supervisor recorded starting, whatever the child reported."""
    if not record.exists():
        return
    for line in record.read_text().split():
        # A group that is already gone (ESRCH) is what a passing test leaves; nothing to clean up.
        with contextlib.suppress(OSError):
            os.killpg(int(line), SIGKILL)


def _gone(pid: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


_CHATTY_SUPERVISOR = '''
import signal, sys
from pathlib import Path

from docsgpt.deploy import dev

signal.signal(signal.SIGINT, signal.default_int_handler)
child = "import sys\\nwhile True:\\n    sys.stdout.write('x' * 200 + '\\\\n')\\n"
writers = []
code = dev.run([dev.Child("api", [sys.executable, "-c", child], Path.cwd())], grace=1.0, colour=False,
               writers=writers)
sys.exit(dev.leave(code, writers))
'''


class TestLeave:
    def test_with_every_writer_done_it_returns_the_code(self, monkeypatch):
        monkeypatch.setattr(dev.os, "_exit", lambda code: pytest.fail("left early"))
        done = threading.Thread(target=lambda: None)
        done.start()
        done.join()
        assert dev.leave(3, [done]) == 3

    def test_a_writer_still_blocked_leaves_without_the_exit_flush(self, monkeypatch):
        left = []

        class Left(Exception):
            pass

        def fake_exit(code):
            left.append(code)
            raise Left

        monkeypatch.setattr(dev.os, "_exit", fake_exit)
        release = threading.Event()
        blocked = threading.Thread(target=release.wait, args=(30,), daemon=True)
        blocked.start()
        try:
            with pytest.raises(Left):
                dev.leave(0, [blocked])
        finally:
            release.set()
        assert left == [0]

    def test_a_stdout_whose_reader_has_gone_leaves_without_the_exit_flush(self, monkeypatch):
        """The interpreter would flush it again at exit, fail, and exit 120 after a clean stop."""
        left = []

        class Gone(io.StringIO):
            def flush(self):
                raise BrokenPipeError(32, "Broken pipe")

        def fake_exit(code):
            left.append(code)

        monkeypatch.setattr(dev.os, "_exit", fake_exit)
        monkeypatch.setattr(dev.sys, "stdout", Gone())
        dev.leave(0, [])
        assert left == [0]

    def test_a_child_that_cannot_start_still_leaves_early_with_the_error_reported(self, monkeypatch, capsys):
        """``run`` raises after stopping the children it started; their readers can still be blocked on stdout."""
        left = []

        class Left(Exception):
            pass

        def fake_exit(code):
            left.append(code)
            raise Left

        release = threading.Event()

        def fake_run(children, writers):
            blocked = threading.Thread(target=release.wait, args=(30,), daemon=True)
            blocked.start()
            writers.append(blocked)
            raise FileNotFoundError("npm")

        monkeypatch.setattr(dev.os, "_exit", fake_exit)
        monkeypatch.setattr(dev, "run", fake_run)
        try:
            with pytest.raises(Left):
                dev.session([])
        finally:
            release.set()
        assert left == [1]
        assert "FileNotFoundError: npm" in capsys.readouterr().err

    def test_an_error_with_no_writer_left_is_raised_as_it_was(self, monkeypatch):
        def fake_run(children, writers):
            raise FileNotFoundError("npm")

        monkeypatch.setattr(dev.os, "_exit", lambda code: pytest.fail("left early"))
        monkeypatch.setattr(dev, "run", fake_run)
        with pytest.raises(FileNotFoundError):
            dev.session([])

    def test_run_reports_every_thread_it_wrote_with(self, tmp_path):
        writers = []
        children = [dev.Child(name=name, command=["x"], cwd=tmp_path) for name in ("api", "worker")]
        made = iter([FakeProcess(["a\n"]), FakeProcess(["b\n"], code=1)])
        dev.run(children, out=io.StringIO(), spawn=lambda command, **kwargs: next(made), sleep=lambda _: None,
                colour=False, grace=5, writers=writers)
        names = [writer.name for writer in writers]
        assert names == ["docsgpt-dev-output", "docsgpt-dev-output", "docsgpt-dev-notice"]


_RELOADER_SUPERVISOR = '''
import signal, subprocess, sys
from pathlib import Path

from docsgpt.deploy import dev

signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGHUP, signal.SIG_DFL)
# The server finishes its work on the interrupt; the reloader that started it, in its group, exits at once.
server = (
    "import sys, time\\n"
    "try:\\n"
    "    print('server up', flush=True)\\n"
    "    time.sleep(600)\\n"
    "except KeyboardInterrupt:\\n"
    "    time.sleep(0.5)\\n"
    "    open(sys.argv[1], 'w').write('stopped politely')\\n"
)
reloader = (
    "import subprocess, sys, time\\n"
    "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])\\n"
    "try:\\n"
    "    time.sleep(600)\\n"
    "except KeyboardInterrupt:\\n"
    "    pass\\n"
)
command = [sys.executable, "-c", reloader, server, sys.argv[1]]


def spawn(*args, **kwargs):
    """Start the reloader and record its group, so the test can clean up whatever happens."""
    process = subprocess.Popen(*args, **kwargs)
    with open(sys.argv[2], "a") as record:
        record.write(f"{process.pid}\\n")
    return process


sys.exit(dev.run([dev.Child("api", command, Path.cwd())], grace=30, colour=False, spawn=spawn))
'''


@posix_only
class TestRealProcesses:
    """The supervisor as a real process, with a child that has a child of its own (a reloader, a beat)."""

    @pytest.mark.parametrize(
        "numbers, behaviour, terminal_gone, launched",
        [
            ((SIGHUP,), "polite", False, "terminal"),
            ((SIGHUP,), "polite", True, "terminal"),
            ((signal.SIGTERM,), "polite", False, "terminal"),
            ((signal.SIGTERM,), "stubborn", False, "terminal"),
            ((signal.SIGTERM,), "polite", False, "launched-in-background"),
            ((SIGHUP, SIGHUP), "polite", False, "terminal"),
            ((SIGHUP, signal.SIGTERM), "polite", False, "terminal"),
        ],
        ids=["hangup", "hangup-terminal-gone", "terminate", "terminate-child-ignores-interrupt",
             "terminate-launched-in-background", "hangup-twice", "hangup-then-terminate"],
    )
    def test_the_whole_tree_is_gone(self, numbers, behaviour, terminal_gone, launched, tmp_path):
        root = Path(dev.__file__).resolve().parents[2]
        # A polite child must go on the interrupt, well inside the grace period, not on the kill after it.
        grace = 1.0 if behaviour == "stubborn" else 30.0
        supervisor = subprocess.Popen(
            [sys.executable, "-c", _SUPERVISOR, str(grace), behaviour, launched, str(tmp_path / "groups")], cwd=root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        pids = []
        output = bytearray()
        try:
            reported = _read_until(supervisor.stdout, output, lambda data: _PIDS.search(data) is not None, 30)
            assert reported, f"the child never reported itself: {bytes(output)!r}"
            pids = [int(pid) for pid in _PIDS.search(output).groups()]
            assert len(pids) == 2, "the child reported itself and its own child"
            if terminal_gone:
                supervisor.stdout.close()
            for number in numbers:  # back to back, as a closing terminal delivers them
                os.kill(supervisor.pid, number)
            supervisor.wait(timeout=10)
            assert _gone(pids[0], 5), "the child outlived the supervisor"
            assert _gone(pids[1], 5), "the child's own child outlived the supervisor"
            assert supervisor.returncode == 0, bytes(output)
            if not terminal_gone:
                _read_until(supervisor.stdout, output, lambda data: False, 5)  # the rest, to its end
                if behaviour == "polite" and numbers != (SIGHUP, signal.SIGTERM):
                    assert b"child stopped politely" in output, "the child had its grace period"
        finally:
            _kill_what_is_left(pids)
            _kill_recorded_groups(tmp_path / "groups")
            if supervisor.poll() is None:
                supervisor.kill()
                supervisor.wait()
            if not terminal_gone and supervisor.stdout and not supervisor.stdout.closed:
                supervisor.stdout.close()

    def test_a_full_stdout_pipe_does_not_abort_the_exit(self):
        """Nobody reads the output (``docsgpt dev | less``, paused): a reader blocks on stdout holding its lock.

        The interpreter's flush of stdout at shutdown then aborts with SIGABRT (exit 134) unless the
        supervisor leaves without it.
        """
        root = Path(dev.__file__).resolve().parents[2]
        supervisor = subprocess.Popen(
            [sys.executable, "-c", _CHATTY_SUPERVISOR], cwd=root,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        try:
            time.sleep(1.5)  # the chatty child fills the pipe long before this
            os.kill(supervisor.pid, signal.SIGTERM)
            supervisor.wait(timeout=20)
            errors = supervisor.stderr.read().decode(errors="replace")
            assert supervisor.returncode == 0, errors[-2000:]
            assert "Fatal Python error" not in errors
        finally:
            _kill_what_is_left([supervisor.pid])
            if supervisor.poll() is None:
                supervisor.kill()
                supervisor.wait()
            supervisor.stdout.close()
            supervisor.stderr.close()

    def test_a_server_left_by_its_reloader_still_gets_the_grace_period(self, tmp_path):
        """The reloader leads the group and exits on the interrupt; the server in its group is still finishing."""
        root = Path(dev.__file__).resolve().parents[2]
        marker = tmp_path / "server"
        supervisor = subprocess.Popen(
            [sys.executable, "-c", _RELOADER_SUPERVISOR, str(marker), str(tmp_path / "groups")], cwd=root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        output = bytearray()
        try:
            assert _read_until(supervisor.stdout, output, lambda data: b"server up" in data, 30), bytes(output)
            os.kill(supervisor.pid, signal.SIGTERM)
            supervisor.wait(timeout=20)
            assert marker.exists() and marker.read_text() == "stopped politely", "the server was killed mid-stop"
            assert (tmp_path / "groups").read_text().strip(), "the supervisor recorded the group it started"
        finally:
            _kill_what_is_left([supervisor.pid])
            _kill_recorded_groups(tmp_path / "groups")
            if supervisor.poll() is None:
                supervisor.kill()
                supervisor.wait()
            supervisor.stdout.close()

    def test_nohup_outlives_the_hangup_and_stops_on_sigterm(self, tmp_path):
        root = Path(dev.__file__).resolve().parents[2]
        supervisor = subprocess.Popen(
            [sys.executable, "-c", _SUPERVISOR, "30", "polite", "nohup", str(tmp_path / "groups")], cwd=root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
        )
        pids = []
        output = bytearray()
        try:
            reported = _read_until(supervisor.stdout, output, lambda data: _PIDS.search(data) is not None, 30)
            assert reported, f"the child never reported itself: {bytes(output)!r}"
            pids = [int(pid) for pid in _PIDS.search(output).groups()]
            os.kill(supervisor.pid, SIGHUP)
            with pytest.raises(subprocess.TimeoutExpired):
                supervisor.wait(timeout=1)
            assert _alive(pids[0]) and _alive(pids[1]), "the hangup stopped nothing"
            os.kill(supervisor.pid, signal.SIGTERM)
            supervisor.wait(timeout=10)
            assert supervisor.returncode == 0
            assert _gone(pids[0], 5) and _gone(pids[1], 5)
        finally:
            _kill_what_is_left(pids)
            _kill_recorded_groups(tmp_path / "groups")
            if supervisor.poll() is None:
                supervisor.kill()
                supervisor.wait()
            supervisor.stdout.close()
