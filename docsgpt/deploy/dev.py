"""``docsgpt dev``: this checkout's API, worker and UI as children of one terminal.

``docsgpt up --native`` installs services meant to outlive the shell. Development wants the
opposite: processes rooted in the checkout, restarting when a file is saved, logging into one
terminal, and gone when Ctrl-C lands, the terminal closes (SIGHUP) or something asks it to stop
(SIGTERM). This module decides which processes to run and supervises them; nothing here imports
the app itself.
"""

from __future__ import annotations

import ipaddress
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TextIO

from docsgpt.deploy.docker import DeployError

MOCK_LLM_PORT = 8090
UI_PORT = 5173
STOP_GRACE = 10.0
#: Signals that end the session the way Ctrl-C does: the terminal closing, and a polite kill.
STOP_SIGNALS = ("SIGHUP", "SIGTERM")
#: What ends a child's group for good; Windows has no SIGKILL, and ``_signal`` terminates there whatever it gets.
KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
#: Seconds the supervisor waits for the output lock to print a notice of its own before skipping it.
SAY_TIMEOUT = 1.0


class Terminated(KeyboardInterrupt):
    """A stop signal other than Ctrl-C reached the supervisor; handled wherever an interrupt is.

    Args:
        number: The signal that arrived.
    """

    def __init__(self, number: int) -> None:
        super().__init__(number)
        self.number = number


class _Flag:
    """Set from a signal handler and polled by the shutdown: a plain attribute, with no lock.

    A handler runs on the main thread between two bytecodes, so it can interrupt another handler. A lock taken
    while setting the flag (``threading.Event.set`` takes one) would then be held by the handler interrupted,
    and the nested one would wait on it for ever.
    """

    def __init__(self) -> None:
        self._set = False

    def set(self) -> None:
        self._set = True

    def is_set(self) -> bool:
        return self._set


class _StopRequests:
    """The handler for every stop signal: the first stops the session, later ones only hurry its shutdown.

    The first Ctrl-C, SIGHUP or SIGTERM raises (:class:`KeyboardInterrupt`, or :class:`Terminated`) so the
    session unwinds. From then on nothing raises: a signal raised into the cleanup would skip it and leave the
    children running. A later Ctrl-C or SIGTERM sets ``hurry``, which ends the grace period. A later SIGHUP
    does not: a closing terminal sends it twice, from the shell and from the kernel, and that is still one
    request to stop politely.
    """

    def __init__(self) -> None:
        self.stopping = False
        self.hurry = _Flag()
        self._deferring = False
        self._deferred: Optional[int] = None

    def __call__(self, number: int, frame: object) -> None:
        if not self.stopping:
            # A held signal keeps later ones behind it until it is acted on, after the hold too: it came first.
            if self._deferring or self._deferred is not None:
                if self._deferred is None:
                    self._deferred = number
                elif number != getattr(signal, "SIGHUP", None):
                    self.hurry.set()  # a second request behind the held one: hurry, by the same rule
                return
            self._stop_on(number)
        if number != getattr(signal, "SIGHUP", None):
            self.hurry.set()

    def _stop_on(self, number: int) -> None:
        """Stop the session on ``number``: from here on, signals only hurry it."""
        self.stopping = True
        if number == signal.SIGINT:
            raise KeyboardInterrupt
        raise Terminated(number)

    @contextmanager
    def deferred(self) -> Iterator[None]:
        """Hold a first stop signal until the block ends, then act on it.

        Around starting a child and recording it: a signal raised in between would leave a child running that
        the cleanup does not know about.
        """
        self._deferring = True
        try:
            yield
        finally:
            self._deferring = False
        number = self._deferred
        if number is not None and not self.stopping:
            self.stopping = True  # before the held signal is let go, so one arriving now only hurries
            self._deferred = None
            self._stop_on(number)
        self._deferred = None


# One colour per child so a glance at the terminal says who is talking.
COLOURS = {"api": "\033[36m", "worker": "\033[35m", "analytics": "\033[34m", "ui": "\033[32m", "llm": "\033[33m"}
RESET = "\033[0m"
WIDTH = max(len(name) for name in COLOURS)


@dataclass
class Child:
    """One process ``docsgpt dev`` runs."""

    name: str
    command: list[str]
    cwd: Path
    env: dict[str, str] = field(default_factory=dict)


def watchfiles_available() -> bool:
    """Whether the worker can be restarted on save; it arrives with uvicorn's standard extras."""
    try:
        import watchfiles  # noqa: F401
    except ImportError:
        return False
    return True


def analytics_enabled(home: Path) -> bool:
    """Whether the children will start with ``DECISION_ANALYTICS_ENABLED`` on, read the way they read it.

    They inherit this environment, ``DOCSGPT_ENV_FILE`` included, and ``home`` as their ``DOCSGPT_HOME``, so
    the settings built here from the same file are theirs. The switch is read once, at start, by every process
    (beat schedules the sweep only while it is on), so turning it on means restarting ``docsgpt dev``.

    Args:
        home: The children's data home.

    Returns:
        The switch; True when the settings do not load, so the analytics worker starts as it always did and the
        children report the broken settings themselves.
    """
    from docsgpt.core import paths

    try:
        from docsgpt.core.settings import Settings

        env_file = paths.env_file() if os.environ.get(paths.ENV_FILE_ENV) else home.expanduser().resolve() / ".env"
        return bool(Settings(_env_file=env_file, _env_file_encoding="utf-8").DECISION_ANALYTICS_ENABLED)
    except Exception:  # noqa: BLE001 - a broken setup is the children's to report, not a reason to drop one
        return True


def api_address(host: str, port: int) -> str:
    """Where the other children reach an API bound to ``host:port``; a wildcard bind answers on loopback.

    An IPv6 wildcard maps to ``::1``: Windows IPv6 sockets refuse IPv4 connections by default.
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None  # a host name, or empty
    if not host or (ip is not None and ip.is_unspecified):
        host = "::1" if ip is not None and ip.version == 6 else "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _reloading_command(launcher: list[str], cli_args: list[str], watched: Path, platform: Optional[str]) -> list[str]:
    """The CLI under watchfiles, restarted when a Python file under ``watched`` changes.

    Args:
        launcher: Command prefix that starts the DocsGPT CLI.
        cli_args: Arguments for the CLI.
        watched: Directory to watch.
        platform: A ``sys.platform`` value; this machine's when None.

    Returns:
        The watchfiles command. On Windows it calls ``docsgpt.cli.main`` instead of running ``launcher``:
        watchfiles splits a command line there without removing quotes and reads backslashes literally,
        so a ``shlex``-quoted interpreter path cannot be started.
    """
    watch = [sys.executable, "-m", "watchfiles", "--filter", "python"]
    if (platform or sys.platform) == "win32":
        function = ["--target-type", "function", "--args", shlex.join(cli_args), "docsgpt.cli.main"]
        return [*watch, *function, str(watched)]
    return [*watch, shlex.join([*launcher, *cli_args]), str(watched)]


def plan(
    args,
    checkout: Path,
    *,
    watching: Optional[bool] = None,
    launcher: Optional[list[str]] = None,
    platform: Optional[str] = None,
) -> list[Child]:
    """The children to run, in the order they should start.

    Where the worker runs Celery's solo pool (macOS, Windows) it leaves the analytics queue alone, so an
    ``analytics`` child, ``docsgpt worker --analytics``, runs next to it while ``DECISION_ANALYTICS_ENABLED``
    is on; while it is off nothing is queued there, and the child would only idle.

    Args:
        args: The parsed ``docsgpt dev`` options.
        checkout: The repository checkout the children run from.
        watching: Whether watchfiles can restart the workers on save; detected when omitted.
        launcher: How to start ``docsgpt``; this interpreter's ``-m docsgpt`` when omitted.
        platform: A ``sys.platform`` value; this machine's when omitted.

    Returns:
        The children, in start order.
    """
    from docsgpt.cli import needs_analytics_worker
    from docsgpt.deploy import stack

    launcher = launcher or [sys.executable, "-m", "docsgpt"]
    watching = watchfiles_available() if watching is None else watching
    package = checkout / "docsgpt"
    environment = {"DOCSGPT_HOME": os.environ.get("DOCSGPT_HOME") or str(checkout)}
    # The worker posts indexes back to the API and the UI calls it; both default to port 7091, so a
    # --port elsewhere left them talking to nothing. A value exported in the shell still wins.
    address = api_address(args.host, args.port)
    for key in ("WORKER_API_URL", "VITE_API_HOST"):
        if not os.environ.get(key):
            environment[key] = address
    children: list[Child] = []

    if getattr(args, "mock_llm", False):
        script = checkout / "scripts" / "mock_llm.py"
        if not script.is_file():
            raise DeployError(f"{script} is missing, so there is no mock LLM to run.")
        children.append(
            Child(
                name="llm",
                command=[sys.executable, str(script), "--port", str(MOCK_LLM_PORT)],
                cwd=checkout,
                env=dict(environment),
            )
        )
        # The children read these from the environment, so the checkout's .env is left alone.
        chosen = stack.provider_settings(
            "openai-compatible", model="mock", base_url=f"http://127.0.0.1:{MOCK_LLM_PORT}/v1"
        )
        environment.update({key: value for key, value in chosen.items() if value is not None})

    api = [*launcher, "api", "--host", args.host, "--port", str(args.port)]
    if getattr(args, "reload", True):
        api.append("--reload")
    children.append(Child(name="api", command=api, cwd=checkout, env=dict(environment)))

    if getattr(args, "worker", True):
        worker_args = ["worker", "-l", getattr(args, "loglevel", "INFO")]
        worker = [*launcher, *worker_args]
        if getattr(args, "reload", True) and watching:
            worker = _reloading_command(launcher, worker_args, package, platform)
        children.append(Child(name="worker", command=worker, cwd=checkout, env=dict(environment)))
        if needs_analytics_worker(platform) and analytics_enabled(Path(environment["DOCSGPT_HOME"])):
            analytics_args = ["worker", "--analytics", "-l", getattr(args, "loglevel", "INFO")]
            analytics = [*launcher, *analytics_args]
            if getattr(args, "reload", True) and watching:
                analytics = _reloading_command(launcher, analytics_args, package, platform)
            children.append(Child(name="analytics", command=analytics, cwd=checkout, env=dict(environment)))

    if getattr(args, "ui", False):
        frontend = checkout / "frontend"
        if not (frontend / "node_modules").is_dir():
            raise DeployError(
                f"the frontend has no node_modules yet. Run `npm install --include=dev` in {frontend} "
                "and try again, or leave --ui off."
            )
        npm = shutil.which("npm")
        if npm is None:
            raise DeployError("npm is not on PATH, so the frontend dev server cannot start.")
        # On Windows npm is npm.CMD, which Popen cannot start by the bare name.
        # Absolute, because the child starts in frontend/, where a relative PATH entry would not resolve.
        npm = str(Path(npm).absolute())
        children.append(Child(name="ui", command=[npm, "run", "dev"], cwd=frontend, env=dict(environment)))

    return children


def _line(name: str, text: str, colour: bool) -> str:
    """One output line, prefixed with the child that wrote it."""
    label = name.ljust(WIDTH)
    if colour:
        return f"{COLOURS.get(name, '')}{label}{RESET} | {text}"
    return f"{label} | {text}"


def _write(out: TextIO, text: str) -> bool:
    """Write and flush ``text``; False when ``out`` cannot take it, as a terminal that has closed cannot."""
    try:
        out.write(text)
        out.flush()
    except (OSError, ValueError):
        return False
    return True


def _say(out: TextIO, lock: threading.Lock, text: str, timeout: float = SAY_TIMEOUT) -> threading.Thread:
    """Print a notice of the supervisor's own, waiting at most ``timeout`` seconds for the output to take it.

    A pump blocked on a paused terminal (Ctrl-S) holds the lock, and a full stdout pipe blocks the write
    itself; waiting for either would hold up the shutdown. The write happens on a thread of its own, and the
    supervisor goes on without it once ``timeout`` passes.

    A notice given up on before its write began is never written: the writer can get the lock just after the
    supervisor stopped waiting, and a "Stopping" or "exited" line written then would land after the lines that
    followed it. One whose write had begun (blocked on a full pipe) cannot be taken back.

    Returns:
        The writer thread, still alive when the output did not take the notice in time.
    """
    decided = threading.Lock()
    abandoned = threading.Event()
    writing = threading.Event()

    def say() -> None:
        if not lock.acquire(timeout=timeout):
            return
        try:
            with decided:
                if abandoned.is_set():
                    return
                writing.set()
            _write(out, text)
        finally:
            lock.release()

    writer = threading.Thread(target=say, name="docsgpt-dev-notice", daemon=True)
    writer.start()
    writer.join(timeout)
    if writer.is_alive():
        with decided:
            if not writing.is_set():
                abandoned.set()
    return writer


def _pump(child: Child, process, out: TextIO, lock: threading.Lock, colour: bool) -> None:
    """Copy one child's output to ``out``, a line at a time, prefixed.

    Once ``out`` stops taking writes (the terminal has gone) the lines are still read and dropped: a child
    whose pipe fills blocks on its next write and cannot shut down.
    """
    stream = process.stdout
    if stream is None:
        return
    printing = True
    for text in stream:
        if printing:
            with lock:
                printing = _write(out, _line(child.name, text.rstrip("\n"), colour) + "\n")


def _signal(process, number: int) -> None:
    """Signal a child and, on POSIX, everything it started, even once the child itself has exited.

    Each child leads its own process group (``start_new_session``), so its pid is the group's id. A reloader
    that exited can leave its server running in that group, so the group is signalled whether or not the
    child is alive; its id cannot be reused while any member lives, and a group that is gone answers ESRCH.
    Windows terminates the child alone.
    """
    try:
        if os.name == "nt":
            if process.poll() is None:
                process.terminate()
            return
        if process.pid <= 1:
            return  # a group id of 0 or 1 would be this process's own group, or init's
        os.killpg(process.pid, number)
    except (ProcessLookupError, PermissionError, OSError):
        # The child has already gone, or its group is no longer ours to signal. Either way there is
        # nothing left to stop, and shutdown must not fail on the thing it is trying to clean up.
        pass


def _nothing_to_undo() -> None:
    """What undoing a change does when the change was not made yet."""


def _group_alive(process) -> bool:
    """Whether anything is left in a child's process group once the child itself has exited (POSIX only).

    A reloader leads its group and can exit on the interrupt while the server it started there is still
    finishing. A group that is gone answers ESRCH; one this process may no longer signal counts as gone, since
    the kill could not reach it either. Windows has no groups to ask about.
    """
    if os.name == "nt" or process.pid <= 1:
        return False
    try:
        os.killpg(process.pid, 0)
    except OSError:
        return False
    return True


def _on_stop_signals(
    handler: Callable[[int, object], None],
    *,
    names: tuple[str, ...] = STOP_SIGNALS,
    platform: Optional[str] = None,
) -> Callable[[], None]:
    """Route the stop signals to ``handler`` until the returned function puts the old handlers back.

    A signal that is ignored stays ignored: ``nohup docsgpt dev`` asks to outlive the terminal. Nothing is
    installed on Windows, which has no SIGHUP and stops a console's processes together, or off the main
    thread, where Python cannot install a handler.

    Args:
        handler: Called with the signal number and frame.
        names: The signals, by name; one this platform lacks is skipped.
        platform: A ``sys.platform`` value; this machine's when omitted.

    Returns:
        A function that restores the handlers that were there before.
    """
    if (platform or sys.platform) == "win32" or threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous: dict[int, object] = {}

    def restore() -> None:
        for number, old in previous.items():
            if old is not None:  # a handler installed outside Python, which signal.signal cannot put back
                signal.signal(number, old)

    try:
        for name in names:
            number = getattr(signal, name, None)
            if number is None:
                continue
            old = signal.getsignal(number)
            if old is signal.SIG_IGN:
                continue
            # Recorded first: a signal handled just after the new handler goes in must still find it here.
            previous[number] = old
            signal.signal(number, handler)
    except BaseException:
        restore()
        raise
    return restore


def _children_take_interrupts(handler: Callable[[int, object], None]) -> Callable[[], None]:
    """Let the children about to start be interrupted, even if this process was started ignoring SIGINT.

    A process put in the background by a script starts with SIGINT ignored, and an ignored signal stays
    ignored across ``exec``. SIGINT is how :func:`_stop` asks the children to finish, so a child that
    inherited the ignore would only go on the kill. A handled signal is reset to its default by ``exec``,
    so SIGINT is handled here while the children start. Nothing changes on Windows or off the main thread.

    Args:
        handler: What handles SIGINT meanwhile; the session's stop handler.

    Returns:
        A function that ignores SIGINT again, as it was; a no-op when nothing changed.
    """
    if (
        sys.platform == "win32"
        or threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGINT) is not signal.SIG_IGN
    ):
        return lambda: None
    try:
        signal.signal(signal.SIGINT, handler)
    except BaseException:  # handled just after it went in: ignore it again before going on
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        raise
    return lambda: signal.signal(signal.SIGINT, signal.SIG_IGN)


def _stop(
    running: list[tuple[Child, object]],
    grace: float,
    sleep: Callable[[float], None],
    hurry: Optional[_Flag] = None,
) -> None:
    """Interrupt every child's group, wait up to ``grace`` for the groups to empty, then kill what is left.

    Args:
        running: The children started, with their processes.
        grace: Seconds the children have to exit after the interrupt.
        sleep: Waits between checks.
        hurry: Set by another Ctrl-C or SIGTERM while this runs: the wait ends and the groups are killed.
    """
    hurry = hurry if hurry is not None else _Flag()
    for _, process in running:
        _signal(process, signal.SIGINT)
    deadline = time.monotonic() + grace
    # A group is waited on while its leader runs, and after it while anything it started there does: the
    # leader is polled first, so a leader that has exited is reaped and no longer counts as a member.
    while (
        not hurry.is_set()
        and time.monotonic() < deadline
        and any(process.poll() is None or _group_alive(process) for _, process in running)
    ):
        try:
            sleep(0.1)
        except KeyboardInterrupt:
            break
    # Every group, not only those whose leader is still there: what a child started can outlive it.
    for _, process in running:
        _signal(process, KILL)


def run(
    children: list[Child],
    *,
    out: TextIO = sys.stdout,
    spawn: Callable[..., object] = subprocess.Popen,
    sleep: Callable[[float], None] = time.sleep,
    grace: float = STOP_GRACE,
    colour: Optional[bool] = None,
    writers: Optional[list[threading.Thread]] = None,
) -> int:
    """Start the children and keep them running until one exits or the session is stopped.

    Ctrl-C, the terminal closing (SIGHUP) and SIGTERM all stop it the same way: every child, and what each
    started, is interrupted, given ``grace`` seconds and then killed. The children run in sessions of their
    own, so this process is the only one the terminal or a ``kill`` reaches; it must not die before them.

    Args:
        children: What to run, in start order.
        out: Where their prefixed output goes.
        spawn: Starts a child; ``subprocess.Popen`` unless a test replaces it.
        sleep: Waits between checks; ``time.sleep`` unless a test replaces it.
        grace: Seconds the children have to exit after the interrupt.
        colour: Whether to colour the prefixes; on when ``out`` is a terminal.
        writers: Given, every thread that writes to ``out`` (the readers and the notices) is added to it, so
            the caller can tell whether one is still blocked on the output (:func:`leave`).

    Returns:
        0 when stopped, or the code of the child whose exit ended the session (1 for a clean exit).
    """
    colour = out.isatty() if colour is None else colour
    lock = threading.Lock()
    running: list[tuple[Child, object]] = []
    pumps: list[threading.Thread] = []
    writers = writers if writers is not None else []
    requests = _StopRequests()
    restore: Callable[[], None] = _nothing_to_undo
    ignore_interrupts_again: Callable[[], None] = _nothing_to_undo
    try:
        # Inside the cleanup's scope: a signal handled while the handlers go in still has them put back.
        restore = _on_stop_signals(requests, names=("SIGINT", *STOP_SIGNALS))
        ignore_interrupts_again = _children_take_interrupts(requests)
        for child in children:
            # A stop signal waits until the child is recorded, so the cleanup knows to stop it, and until its
            # output is being read, so a child that logs on its way out does not block on a full pipe.
            with requests.deferred():
                process = spawn(
                    child.command,
                    cwd=str(child.cwd),
                    env={**os.environ, **child.env},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    # Its own session, so Ctrl-C reaches this process and the children are stopped in order.
                    start_new_session=os.name != "nt",
                )
                running.append((child, process))
                pump = threading.Thread(
                    target=_pump, args=(child, process, out, lock, colour), name="docsgpt-dev-output", daemon=True
                )
                pump.start()
                pumps.append(pump)
                writers.append(pump)
        ignore_interrupts_again()

        while True:
            for child, process in running:
                code = process.poll()
                if code is not None:
                    requests.stopping = True
                    writers.append(_say(out, lock, _line(child.name, f"exited with {code}", colour) + "\n"))
                    return code or 1
            sleep(0.2)
    except KeyboardInterrupt as exc:
        requests.stopping = True
        reason = f" on {signal.Signals(exc.number).name}" if isinstance(exc, Terminated) else ""
        writers.append(_say(out, lock, f"\nStopping{reason} ...\n"))
        return 0
    finally:
        # From here on a stop signal only hurries the shutdown; one that raised would skip it.
        requests.stopping = True
        try:
            _stop(running, grace, sleep, requests.hurry)
            # Join the readers: a child's last lines are still in flight when it exits, and dropping
            # them loses exactly the output that says why it stopped. One deadline for all of them, so
            # several readers blocked on pipes a grandchild holds open cost one grace period, not one each.
            deadline = time.monotonic() + grace
            for pump in pumps:
                pump.join(timeout=max(0.0, deadline - time.monotonic()))
        finally:
            ignore_interrupts_again()
            restore()


def _flushed(error: str = "") -> bool:
    """Write ``error`` to stderr, then flush stdout and stderr, giving up after ``SAY_TIMEOUT`` as a notice does.

    stderr may share a blocked pipe (``2>&1``), so this runs on a thread of its own.

    Returns:
        True when both streams took everything; False when one failed (its reader is gone) or is still blocked.
    """
    failed: list[BaseException] = []

    def flush() -> None:
        if error and not _write(sys.stderr, error):
            failed.append(OSError("stderr did not take the error"))
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except (OSError, ValueError) as exc:  # kept: the caller leaves without the flush that would repeat it
                failed.append(exc)

    flusher = threading.Thread(target=flush, name="docsgpt-dev-flush", daemon=True)
    flusher.start()
    flusher.join(SAY_TIMEOUT)
    return not flusher.is_alive() and not failed


def leave(code: int, writers: list[threading.Thread], error: str = "") -> int:
    """The code to exit with; or exit now, when the interpreter's own last flush of stdout would go wrong.

    A thread blocked writing to a full or paused stdout holds the lock of its buffer. The interpreter flushes
    stdout as it shuts down, cannot get that lock, and aborts (``Fatal Python error: _enter_buffered_busy``,
    exit 134). A stdout whose reader has gone (the terminal closed) keeps what it could not write, and the
    interpreter's flush of it fails again and turns the exit status into 120. The children are stopped by
    then, so in either case this process leaves through ``os._exit``, without that flush, once stdout and
    stderr have been flushed where they still take writes.

    A reader can also still be alive because a grandchild that daemonised keeps the child's pipe open. That
    reader holds no lock on stdout, so leaving through ``os._exit`` is not needed for it, and harmless: what
    is skipped is the exit-time flush, done above where the streams take writes, and ``atexit`` handlers.

    Args:
        code: What ``run`` returned.
        writers: The threads ``run`` wrote to the output with.
        error: Written to stderr first, as the interpreter would report what ended the session; given, this
            leaves now whatever else holds, since the error is reported here rather than raised.

    Returns:
        ``code``, when the streams are flushed and no writer is left; otherwise it does not return.
    """
    blocked = any(writer.is_alive() for writer in writers)
    if not _flushed(error) or blocked or error:
        os._exit(code)
    return code


def session(children: list[Child], **options: Any) -> int:
    """Run the children for ``docsgpt dev`` and leave through :func:`leave`, whether :func:`run` returns or raises.

    A child that cannot start raises out of ``run`` after the others are stopped, and their readers can still be
    blocked on stdout then, as on any other way out.

    Args:
        children: What to run, in start order.
        **options: Passed on to ``run``, such as ``grace``.

    Returns:
        What ``run`` returned. Raises what it raised, when no reader is left blocked; otherwise the error is
        reported on stderr and the process exits 1, as an uncaught exception does.
    """
    writers: list[threading.Thread] = []
    try:
        code = run(children, writers=writers, **options)
    except Exception:
        if any(writer.is_alive() for writer in writers):
            leave(1, writers, error=traceback.format_exc())
        raise
    return leave(code, writers)
