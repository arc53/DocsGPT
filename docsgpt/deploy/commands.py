"""``docsgpt up`` and the commands that manage the stack it starts."""

from __future__ import annotations

import getpass
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import webbrowser
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, Optional
from urllib.parse import urlsplit, urlunsplit

from docsgpt.deploy import backup as backup_format
from docsgpt.deploy import envfile, native, stack
from docsgpt.deploy.docker import DeployError, Docker, lan_ip, wait_healthy

PROJECT = "docsgpt"
DATABASE_VOLUME = f"{PROJECT}_postgres_data"
_MOVING_TAGS = ("latest", "develop")
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Commands that stop or remove services name every profile, so Caddy and the
# decider go too even when COMPOSE_PROFILES no longer enables them.
_EVERY_PROFILE = ("--profile", "https", "--profile", stack.DECIDER_PROFILE)

EXPOSURE_CHOICES = [
    ("local", "Only this computer"),
    ("network", "Other machines on the network (plain HTTP, access token)"),
    ("domain", "A domain name with HTTPS (Caddy certificate, access token)"),
]


class Prompter:
    """Questions on the terminal. The installer hands its terminal to ``docsgpt up``."""

    def choose(self, question: str, options: list[tuple[str, str]], default: str) -> str:
        keys = [key for key, _ in options]
        print(question)
        for number, (key, label) in enumerate(options, 1):
            print(f"  {number}) {label}{' (default)' if key == default else ''}")
        while True:
            answer = input(f"Choose 1-{len(options)} [{keys.index(default) + 1}]: ").strip()
            if not answer:
                return default
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return keys[int(answer) - 1]
            if answer in keys:
                return answer
            print("Enter one of the numbers above.")

    def text(self, question: str, default: Optional[str] = None, secret: bool = False) -> str:
        ask = getpass.getpass if secret else input
        while True:
            answer = ask(f"{question}{f' [{default}]' if default else ''}: ").strip()
            if answer:
                return answer
            if default:
                return default

    def confirm(self, question: str, default: bool = False) -> bool:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
        return default if not answer else answer in ("y", "yes")


def detect_installer() -> str:
    """How this ``docsgpt`` was installed: ``uv`` (uv tool), ``pipx`` or ``pip``."""
    prefix = Path(sys.prefix)
    if (prefix / "uv-receipt.toml").is_file():
        return "uv"
    if "pipx" in prefix.parts:
        return "pipx"
    return "pip"


def _run_command(args: list[str], env: Optional[Mapping[str, str]] = None) -> int:
    """Run ``args``; ``env`` adds to this process's environment rather than replacing it."""
    try:
        return subprocess.call(args, env={**os.environ, **env} if env else None)
    except FileNotFoundError as exc:
        raise DeployError(f"{args[0]} is not on PATH") from exc


def _exec_command(argv: list[str]) -> int:
    """Replace this process with ``argv`` (the upgraded ``docsgpt``); Windows runs it and waits."""
    executable = shutil.which(argv[0]) or argv[0]
    if sys.platform == "win32":
        return subprocess.call([executable, *argv[1:]])
    os.execv(executable, [executable, *argv[1:]])
    return 0  # not reached


@dataclass
class Context:
    """What the commands talk to; tests replace the parts that touch Docker, the terminal or the network."""

    docker: Any
    prompter: Any
    interactive: bool
    version: str
    lan_ip: Callable[[], str] = lan_ip
    wait: Callable[[str, float], bool] = wait_healthy
    open_browser: Callable[[str], Any] = webbrowser.open
    installer: Callable[[], str] = detect_installer
    run: Callable[..., int] = _run_command
    exec_up: Callable[[list[str]], int] = _exec_command
    services: Any = None

    @classmethod
    def default(cls, args) -> "Context":
        from docsgpt.version import __version__

        interactive = sys.stdin.isatty() and not getattr(args, "yes", False)
        return cls(docker=Docker(), prompter=Prompter(), interactive=interactive, version=__version__)

    def service_manager(self):
        """The launchd or systemd wrapper, made on first use so Docker installs never touch it."""
        if self.services is None:
            self.services = native.services_for_platform()
        return self.services


def _record(directory: Path) -> dict:
    """What ``install.json`` says about this install (empty when there is none)."""
    path = directory / stack.RECORD_FILE
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def _mode(directory: Path) -> str:
    """``native`` or ``docker``, from the install record."""
    return "native" if _record(directory).get("mode") == "native" else "docker"


def _installed(directory: Path) -> Optional[dict[str, str]]:
    """The stack's settings, or None (with a message) when there is no install in ``directory``."""
    installed = (directory / stack.COMPOSE_FILE).is_file() or _mode(directory) == "native"
    if not installed:
        print(f"No DocsGPT install in {directory}. Run `docsgpt up` first, or pass --dir.", file=sys.stderr)
        return None
    return envfile.read(directory / ".env")


def _current_provider(env: Mapping[str, str]) -> str:
    name = env.get("LLM_PROVIDER", "docsgpt")
    if name == "openai" and env.get("OPENAI_BASE_URL"):
        return "openai-compatible"
    return name if name in stack.PROVIDERS else "docsgpt"


def _check_other_stacks(args, context: Context, directory: Path) -> bool:
    """True when containers of the project were started from another folder and ``up`` takes them over."""
    others = {path for path in context.docker.project_dirs(PROJECT) if path.resolve() != directory.resolve()}
    if not others:
        return False
    if args.adopt:
        return True
    where = ", ".join(sorted(str(path) for path in others))
    question = (
        f"Docker already runs a DocsGPT stack started from {where}; it uses the same data volumes. "
        f"Manage it from {directory} instead?"
    )
    if context.interactive and context.prompter.confirm(question, default=False):
        return True
    raise DeployError(
        f"Docker already runs a DocsGPT stack started from {where}. Stop it with `docker compose down` "
        f"in that folder, or run again with --adopt to manage it from {directory}."
    )


def _choose_provider(args, context: Context, existing: Mapping[str, str], ask: bool):
    name = args.provider
    if name is None and ask:
        name = context.prompter.choose("Which model provider?", list(stack.PROVIDERS.items()), _current_provider(existing))
    if name is None:
        return None
    api_key = args.api_key or os.environ.get("DOCSGPT_API_KEY")
    model, base_url = args.model, args.base_url
    if context.interactive:
        if name == "openai-compatible":
            base_url = base_url or context.prompter.text(
                "Server base URL (Ollama on this machine: http://host.docker.internal:11434/v1)"
            )
            model = model or context.prompter.text("Model name")
        elif name != "docsgpt" and not api_key:
            api_key = context.prompter.text(f"{stack.PROVIDERS[name]} API key", secret=True)
    try:
        return stack.provider_settings(name, api_key=api_key, model=model, base_url=base_url)
    except ValueError as exc:
        raise DeployError(str(exc)) from exc


def _redis_urls(base: str) -> dict[str, str]:
    """Celery's broker and result backend, and the cache, on three consecutive databases of one Redis.

    They start at database 0, or at the one the URL names: ``redis://host:6379/5`` puts them on 5, 6
    and 7, which is how one Redis is shared with something that already uses the first databases.
    Everything else in the URL is kept — TLS, credentials, and query parameters such as the
    ``ssl_cert_reqs`` that a rediss:// endpoint usually needs.
    """
    try:
        parts = urlsplit(base)
    except ValueError as exc:
        # urlsplit raises on things like redis://[::1 ; that is a typo, not a crash.
        raise DeployError(f"the Redis URL could not be read: {_scrub(str(exc), base)}") from exc
    try:
        port = parts.port  # a non-numeric or out-of-range port raises here, not when the URL is split
    except ValueError as exc:
        raise DeployError(
            f"the Redis URL ({_endpoint(base)}) has an unusable port: {_scrub(str(exc), base)}. "
            "Pass a URL like "
            "redis://host:6379 or redis://host:6379/5."
        ) from exc
    if port == 0:
        # urlsplit is happy with it, since 0 is inside the range, but nothing can connect to it.
        raise DeployError(
            f"the Redis URL ({_endpoint(base)}) has an unusable port: 0. Pass a URL like "
            "redis://host:6379 or redis://host:6379/5."
        )
    if parts.scheme not in ("redis", "rediss"):
        raise DeployError(
            f"the Redis URL ({_endpoint(base)}) should start with redis:// or rediss://, with any options as "
            "query parameters, so the broker, the result backend and the cache can be given a "
            "database each."
        )
    path = parts.path.rstrip("/").lstrip("/")
    if path and not (path.isascii() and path.isdigit()):
        raise DeployError(
            f"the Redis URL ({_endpoint(base)}) has {path[:20]!r} where a database number would go. "
            "Pass a URL like "
            "redis://host:6379 or redis://host:6379/5."
        )
    try:
        first = int(path) if path else 0
    except ValueError as exc:
        # Python refuses to convert a digit string past its conversion limit, and that is a typo
        # rather than a crash.
        raise DeployError(
            f"the Redis URL ({_endpoint(base)}) has a database number too long to read. Pass a URL like "
            "redis://host:6379 or redis://host:6379/5."
        ) from exc
    return {
        key: urlunsplit((parts.scheme, parts.netloc, f"/{first + offset}", parts.query, parts.fragment))
        for key, offset in (("CELERY_BROKER_URL", 0), ("CELERY_RESULT_BACKEND", 1), ("CACHE_REDIS_URL", 2))
    }


def _docsgpt_launcher() -> list[str]:
    """How to start DocsGPT from another process: the command on PATH, or this interpreter and the module.

    A unit has to name something that can be executed, and ``sys.argv[0]`` often cannot be: under
    ``python -m docsgpt``, or pytest, it is a module file. Falling back to the running interpreter
    works wherever the package is importable, which it must be to have got here.
    """
    found = shutil.which("docsgpt")
    if found:
        # Absolute: PATH can hold relative entries, and a unit file needs a program it can exec.
        return [str(Path(found).resolve())]
    candidate = Path(sys.argv[0]).resolve()
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return [str(candidate)]
    if sys.executable:
        return [sys.executable, "-m", "docsgpt"]
    raise DeployError(
        "could not work out how to start docsgpt for the services. "
        "Install it with `uv tool install docsgpt` (or `pip install docsgpt`) and run this again."
    )


def _refuse_docker_only_options(args) -> None:
    """Options that only mean something to the Docker stack, refused rather than quietly ignored."""
    if getattr(args, "domain", None) or getattr(args, "expose", None) in ("network", "domain"):
        raise DeployError(
            "a native install serves on 127.0.0.1 only, so --domain, --expose network and "
            "--expose domain have nothing to act on here. Put a reverse proxy in front of it, or run "
            "the Docker stack with `docsgpt up --expose ...`, which brings its own Caddy for a domain."
        )
    if getattr(args, "docling", None):
        raise DeployError(
            "--docling selects a Docker image variant, which a native install does not use. Install the "
            'parser engine into this environment instead, with `uv tool install "docsgpt[docling]"` or '
            '`pip install "docsgpt[docling]"`, then run `docsgpt up --native` again.'
        )
    if getattr(args, "decider", None):
        raise DeployError(
            "--decider starts a container, which a native install does not run: its API process holds the "
            "decision model. To serve it separately, run `docsgpt decide-server` and set "
            "DECISION_BASE_URL=http://127.0.0.1:7095 in the settings."
        )


def _port_number(value: object, source: str) -> int:
    """A port from the command line or a hand-edited .env, or a DeployError naming where it came from."""
    text = str(value)
    if not (text.isascii() and text.isdigit() and 0 < int(text) < 65536):
        raise DeployError(f"{source} is {value!r}, which is not a port number between 1 and 65535.")
    return int(text)


def _service_names(directory: Path) -> tuple[str, ...]:
    """This install's service names; an install elsewhere gets its own, so the two cannot collide."""
    return native.service_names(directory, stack.stack_dir(None))


def _installed_names(services, names: tuple[str, ...], report: bool = True) -> tuple[str, ...]:
    """The services in ``names`` whose unit is installed.

    A newer version can add a service (the analytics worker) that an install made by an older one has
    no unit for until ``up`` writes it. Starting or stopping that one would fail, so the lifecycle
    commands work on the installed ones and say what is missing.

    Args:
        services: The service manager.
        names: This install's service names, in order.
        report: Whether to print a note to stderr for each service that is not installed.

    Returns:
        The installed services, in the order of ``names``.
    """
    installed = tuple(name for name in names if services.is_installed(name))
    if report:
        for name in names:
            if name not in installed:
                print(native.not_installed(name), file=sys.stderr)
    return installed


def _port_is_free(port: int) -> bool:
    """Whether the loopback port can still be bound."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _refuse_busy_port(directory: Path, port: int, services, names: tuple[str, ...]) -> None:
    """Whatever holds the port would answer the health check while these services failed to bind.

    The one exception is this install's own API holding the port it is recorded on. Ownership is not
    inferred from the install having some service running: asking for a different port that something
    else holds is how a move to a new port would look, and the API would fail to bind it.
    """
    if _port_is_free(port):
        return
    record = _record(directory)
    api_service = names[0]
    owns_the_port = (
        record.get("mode") == "native"
        and str(record.get("port") or "") == str(port)
        and services.is_running(api_service)
    )
    if owns_the_port:
        return
    raise DeployError(
        f"port {port} is already in use by something other than this install's API. It would fail to "
        f"bind while the health check answered from whatever holds the port, so the install would "
        f"look healthy and be dead. Free the port, stop this install first with `docsgpt down` if it "
        f"is the one holding it on another port, or choose another port with --port."
    )


def _refuse_other_docker_stack(context: Context, directory: Path, port: int) -> None:
    """A Docker stack elsewhere on this port would answer the health check the native API failed."""
    try:
        others = {path for path in context.docker.project_dirs(PROJECT) if path.resolve() != directory.resolve()}
    except DeployError:
        return  # No Docker on this machine to ask, which is a fair reason to run natively.
    for other in sorted(others):
        other_port = envfile.read(other / ".env").get("DOCSGPT_PORT") or str(stack.DEFAULT_PORT)
        if str(other_port) == str(port):
            raise DeployError(
                f"Docker already runs a DocsGPT stack from {other} on port {port}, which a native "
                f"install would try to bind as well: the health check here could answer from that "
                f"stack while these services failed to start. Stop it with `docsgpt down --dir "
                f"{other}`, or give this install another port with --port."
            )


def _native_port(env: Mapping[str, str]) -> str:
    """The port a native install listens on."""
    return str(env.get("DOCSGPT_PORT") or stack.DEFAULT_PORT)


def _native_address(env: Mapping[str, str]) -> str:
    """Where a native install answers: its units bind 127.0.0.1, whatever DOCSGPT_BIND says."""
    return f"http://localhost:{_native_port(env)}"


def _native_up(args, context: Context, directory: Path) -> int:
    """Run the API and the worker as services on this machine, against an existing Postgres and Redis."""
    _refuse_docker_only_options(args)
    services = context.service_manager()
    env_path = directory / ".env"
    existing = envfile.read(env_path)
    record = _record(directory)
    configured = bool(record)

    postgres = args.postgres_uri or existing.get("POSTGRES_URI")
    redis = args.redis_url or ""
    ask = context.interactive and (not configured or args.reconfigure)
    if not postgres and ask:
        postgres = context.prompter.text("PostgreSQL URL (postgresql://user:password@host:5432/docsgpt)")
    if not redis and ask:
        redis = context.prompter.text("Redis URL", default="redis://localhost:6379")
    if not postgres:
        raise DeployError(
            "native mode needs a database: pass --postgres-uri postgresql://user:password@host:5432/docsgpt "
            "(Redis defaults to redis://localhost:6379)."
        )

    # An install keeps the port it was given: a later `up` with no --port must not move it back to the default.
    if args.port:
        port = _port_number(args.port, "--port")
    elif existing.get("DOCSGPT_PORT"):
        port = _port_number(existing["DOCSGPT_PORT"], f"DOCSGPT_PORT in {env_path}")
    else:
        port = stack.DEFAULT_PORT

    names = _service_names(directory)
    _refuse_other_docker_stack(context, directory, port)
    _refuse_busy_port(directory, port, services, names)

    updates: dict[str, Optional[str]] = {
        "POSTGRES_URI": postgres,
        "DOCSGPT_PORT": str(port),
    }
    # The units bind 127.0.0.1. An API_URL the operator pointed elsewhere (a reverse proxy's public
    # address) stays; one this command wrote follows the port.
    # WORKER_API_URL keeps the worker's own calls on loopback when API_URL is a public address.
    written = f"http://127.0.0.1:{existing.get('DOCSGPT_PORT') or stack.DEFAULT_PORT}"
    for key in ("API_URL", "WORKER_API_URL"):
        if existing.get(key) in (None, "", written):
            updates[key] = f"http://127.0.0.1:{port}"
    if redis or "CELERY_BROKER_URL" not in existing:
        updates.update(_redis_urls(redis or "redis://localhost:6379"))
    for key in ("INTERNAL_KEY", "JWT_SECRET_KEY"):
        if not existing.get(key):
            updates[key] = secrets.token_hex(32)
    # Only a first install gets its own encryption key: credentials a configured one already
    # stored are sealed with the key it ran with, and a new key would make them unreadable.
    # The database is not ours, though, and may hold credentials sealed with the public
    # default, so that stays readable as the previous key.
    generated_encryption_key = not configured and not existing.get("ENCRYPTION_SECRET_KEY")
    if generated_encryption_key:
        updates["ENCRYPTION_SECRET_KEY"] = secrets.token_hex(32)
        if not existing.get("ENCRYPTION_SECRET_KEY_PREVIOUS"):
            updates["ENCRYPTION_SECRET_KEY_PREVIOUS"] = stack.DEFAULT_ENCRYPTION_KEY
    if "VITE_API_STREAMING" not in existing:
        updates["VITE_API_STREAMING"] = "true"
    provider = _choose_provider(args, context, existing, ask)
    if provider:
        updates.update(provider)
    elif "LLM_PROVIDER" not in existing:
        updates.update(stack.provider_settings("docsgpt"))

    directory.mkdir(parents=True, exist_ok=True)
    (directory / "logs").mkdir(exist_ok=True)
    envfile.update(env_path, updates)

    launcher = _docsgpt_launcher()
    # Services an earlier `up` installed still run the previous release: they would serve it against
    # the schema the migration changes, and wait on (or hold) the tables it locks. The worker goes
    # first, as in `down`; the loop below starts them again.
    stopped = _installed_names(services, names, report=False)
    if stopped:
        print("Stopping the services for the migration ...")
        for name in reversed(stopped):
            services.stop(name)
    print("Applying database migrations ...")
    # The child reads the stack's settings, not a .env in whatever directory this was run from.
    stack_env = {"DOCSGPT_HOME": str(directory), "DOCSGPT_ENV_FILE": str(env_path)}
    if context.run([*launcher, "migrate"], stack_env) != 0:
        raise DeployError(
            "`docsgpt migrate` failed; check the database URL and that the server is reachable."
            + (" The services are stopped; run `docsgpt up` again once it migrates." if stopped else "")
        )

    # The record goes in before the services: if one fails to start, this is still a native install
    # that status, down and uninstall can see and clean up, rather than orphaned units.
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record = record or {"installed_at": now}
    record.update(version=context.version, mode="native", port=port, updated_at=now)
    (directory / stack.RECORD_FILE).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")

    for unit in native.units_for(directory, launcher, port, directory, names):
        services.install(unit)
    for name in names:
        print(f"Starting {name} ...")
        services.start(name)

    health = f"http://127.0.0.1:{port}/api/health"
    print("Waiting for DocsGPT to answer ...")
    if not context.wait(health, args.timeout):
        print(
            f"DocsGPT did not answer at {health} within {args.timeout} seconds. "
            "See what happened with `docsgpt logs`.",
            file=sys.stderr,
        )
        return 1

    print(f"\nDocsGPT is running at http://localhost:{port}")
    if generated_encryption_key:
        print(
            "Generated ENCRYPTION_SECRET_KEY. ENCRYPTION_SECRET_KEY_PREVIOUS keeps credentials this database "
            "already stored under the public default readable; reseal them with "
            f"`DOCSGPT_HOME={directory} docsgpt connectors reencrypt`, then remove ENCRYPTION_SECRET_KEY_PREVIOUS "
            "once it reports nothing unreadable."
        )
    print(f"Services: {', '.join(names)} under {services.name}")
    print(f"Settings: {env_path}")
    print("Manage it with: docsgpt status | logs | down | uninstall")
    return 0


def up(args, context: Optional[Context] = None) -> int:
    """Install or update the stack in its directory and start it."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    if getattr(args, "native", False) or _mode(directory) == "native":
        if _mode(directory) != "native" and (directory / stack.COMPOSE_FILE).is_file():
            raise DeployError(
                f"{directory} holds a Docker install. Native services would run beside its containers "
                "on the same port, and down, status and uninstall would stop seeing them. Stop it "
                "first with `docsgpt down` (and `docsgpt uninstall` to remove it), or pass --dir to "
                "put the native install somewhere else."
            )
        return _native_up(args, context, directory)
    env_path = directory / ".env"
    record_path = directory / stack.RECORD_FILE
    existing = envfile.read(env_path)
    configured = record_path.is_file()

    context.docker.preflight(context.interactive)
    # Compose keeps containers whose configuration did not change, and with them the other
    # folder's working-directory label; recreating them all makes the takeover complete.
    recreate = ["--force-recreate"] if _check_other_stacks(args, context, directory) else []

    ask = context.interactive and (not configured or args.reconfigure)
    expose, domain = args.expose, args.domain
    if ask and expose is None and domain is None:
        expose = context.prompter.choose("Who should reach DocsGPT?", EXPOSURE_CHOICES, stack.exposure(existing))
    if expose == "domain" and not domain:
        if not context.interactive:
            raise DeployError("--expose domain needs --domain")
        domain = context.prompter.text("Domain name (its DNS must point at this machine)", existing.get("DOCSGPT_DOMAIN"))
    provider = _choose_provider(args, context, existing, ask)

    image_tag = args.image_tag or context.version
    lan_address = context.lan_ip()
    owned_api_url = stack.owns_api_url(existing, _record(directory).get("api_url"), lan_address)
    try:
        updates = stack.plan(
            existing,
            image_tag=image_tag,
            fresh_database=not context.docker.volume_exists(DATABASE_VOLUME),
            expose=expose,
            domain=domain,
            port=args.port,
            provider=provider,
            docling=args.docling,
            decider=args.decider,
            lan_ip=lan_address,
            written_api_url=_record(directory).get("api_url"),
        )
    except ValueError as exc:
        raise DeployError(str(exc)) from exc

    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(stack.compose_source(), directory / stack.COMPOSE_FILE)
    envfile.update(env_path, updates)
    env = envfile.read(env_path)

    if stack.exposure(existing) == "domain" and stack.exposure(env) != "domain":
        # With the https profile off, `up --remove-orphans` would leave Caddy running on ports 80 and 443.
        context.docker.compose(directory, *_EVERY_PROFILE, "rm", "--stop", "--force", "caddy", check=False)
    if stack.runs_decider(existing) and not stack.runs_decider(env):
        # The same for the decider: the backend and worker go back to the model in the API process.
        context.docker.compose(directory, *_EVERY_PROFILE, "rm", "--stop", "--force", "decider", check=False)
    if stack.exposure(env) == "network":
        print(
            "DocsGPT will listen on every interface over plain HTTP: its access token travels as "
            "readable text. Use `docsgpt up --domain <name>` for HTTPS outside a trusted network.",
            file=sys.stderr,
        )
    if env.get("AUTH_TYPE") and not env.get("ENCRYPTION_SECRET_KEY"):
        # Only a fresh database gets a generated key (stack.plan); this one may hold credentials
        # sealed with the public default, so the operator has to rotate onto a key of their own.
        compose_file = directory / stack.COMPOSE_FILE
        print(
            "ENCRYPTION_SECRET_KEY is not set: DocsGPT refuses to create connections on the Connectors page, "
            "and tools, MCP servers and custom models store their secrets under the public default key. "
            "To set it on this existing database, put a new key in ENCRYPTION_SECRET_KEY and "
            "`default-docsgpt-encryption-key` in ENCRYPTION_SECRET_KEY_PREVIOUS, run `docsgpt up`, then "
            f"`docker compose -f {compose_file} exec backend python -m docsgpt connectors reencrypt`, "
            "then remove ENCRYPTION_SECRET_KEY_PREVIOUS once it reports nothing unreadable: "
            "https://docs.docsgpt.cloud/Deploying/Security#secrets",
            file=sys.stderr,
        )
    up_args = ["up", "-d", "--remove-orphans", *recreate]
    if image_tag in _MOVING_TAGS:
        up_args += ["--pull", "always"]
    print(f"Starting DocsGPT {image_tag} from {directory} ...")
    context.docker.compose(directory, *up_args)

    health = stack.health_url(env)
    print("Waiting for DocsGPT to answer (the first start also sets up the database) ...")
    if not context.wait(health, args.timeout):
        print(
            f"DocsGPT did not answer at {health} within {args.timeout} seconds. "
            "See what happened with `docsgpt logs backend`.",
            file=sys.stderr,
        )
        return 1

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record = json.loads(record_path.read_text(encoding="utf-8")) if configured else {"installed_at": now}
    record.update(version=context.version, image_tag=image_tag, updated_at=now)
    if owned_api_url:
        # What this `up` left in API_URL, so the next one knows the value is its own to change.
        record["api_url"] = env.get("API_URL")
    record_path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")

    address = stack.url(env, context.lan_ip())
    mode = stack.exposure(env)
    print(f"\nDocsGPT is running at {address}")
    if env.get("AUTH_TYPE") == "simple_jwt" and env.get("JWT_SECRET_KEY"):
        print("Access token (the page asks for it; `docsgpt token` prints it again):")
        print(f"  {stack.simple_jwt_token(env['JWT_SECRET_KEY'])}")
    if mode == "domain":
        print("Caddy gets the certificate when it starts: DNS must point at this machine and ports 80 and 443 be open.")
    print(f"Settings: {env_path}  (change the model provider or access with `docsgpt up --reconfigure`)")
    print("Manage it with: docsgpt status | logs | upgrade | down | uninstall")
    if context.interactive and not configured and not args.no_open and mode == "local":
        context.open_browser(address)
    return 0


def down(args, context: Optional[Context] = None) -> int:
    """Stop the stack; data and settings stay."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    if _installed(directory) is None:
        return 1
    if _mode(directory) == "native":
        services = context.service_manager()
        # The worker goes first: it talks to the API, not the other way round.
        for name in reversed(_installed_names(services, _service_names(directory))):
            services.stop(name)
        return 0
    context.docker.compose(directory, *_EVERY_PROFILE, "down")
    return 0


def status(args, context: Optional[Context] = None) -> int:
    """Version, address, containers and whether the API answers (exit 1 when it does not)."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    env = _installed(directory)
    if env is None:
        return 1
    if _mode(directory) == "native":
        services = context.service_manager()
        # Against a LAN bind, stack.url and stack.health_url would advertise and poll an address
        # nothing listens on, and status would call a healthy install dead.
        port = _native_port(env)
        print(f"DocsGPT {_record(directory).get('version', 'unknown')} in {directory} (native, {services.name})")
        print(f"Address: {_native_address(env)}")
        installed = _installed_names(services, _service_names(directory), report=False)
        for name in _service_names(directory):
            if name not in installed:
                print(f"  {name}: not installed yet; {native.INSTALL_HINT}")
                continue
            print(f"  {name}: {'running' if services.is_running(name) else 'stopped'}")
        healthy = context.wait(f"http://127.0.0.1:{port}/api/health", 0)
        print("API: answering" if healthy else "API: not answering (see `docsgpt logs`)")
        return 0 if healthy else 1

    tag = env.get("DOCSGPT_IMAGE_TAG", "unknown") + env.get("DOCSGPT_IMAGE_VARIANT", "")
    print(f"DocsGPT {tag} in {directory}")
    print(f"Address: {stack.url(env, context.lan_ip())} ({stack.exposure(env)})")
    context.docker.compose(directory, "ps", check=False)
    healthy = context.wait(stack.health_url(env), 0)
    print("API: answering" if healthy else "API: not answering (see `docsgpt logs backend`)")
    return 0 if healthy else 1


def logs(args, context: Optional[Context] = None) -> int:
    """``docker compose logs`` for the stack."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    if _installed(directory) is None:
        return 1
    if _mode(directory) == "native":
        logs_dir = directory / "logs"
        wanted = args.services or [native.log_name(name) for name in _service_names(directory)]
        # Opened before the first read and kept: a line written between printing what is there and
        # starting to follow would otherwise appear in neither.
        handles = {}
        for service in wanted:
            path = logs_dir / f"{service}.log"
            print(f"=== {path}")
            if not path.is_file():
                print("(nothing logged yet)")
                continue
            handle = path.open("r", encoding="utf-8", errors="replace")
            lines = handle.read().splitlines()
            print("\n".join(lines[-args.tail:] if args.tail else lines))
            handles[service] = handle
        if args.follow:
            return _follow(logs_dir, wanted, handles)
        for handle in handles.values():
            handle.close()
        return 0
    options = (["--follow"] if args.follow else []) + (["--tail", str(args.tail)] if args.tail else [])
    return context.docker.compose(directory, "logs", *options, *args.services, check=False).returncode


def _follow(logs_dir: Path, services: list, handles: Optional[dict] = None) -> int:
    """Print new lines from each service's log until the terminal interrupts, prefixed by service.

    ``handles`` are the files already read, positioned where that read left off, so nothing written
    in between is skipped. Files that did not exist yet are opened as they appear.
    """
    handles = dict(handles or {})
    try:
        while True:
            for service in services:
                if service not in handles:
                    path = logs_dir / f"{service}.log"
                    if not path.is_file():
                        continue
                    handle = path.open("r", encoding="utf-8", errors="replace")
                    handle.seek(0, os.SEEK_END)
                    handles[service] = handle
                for line in handles[service].readlines():
                    print(f"{service:<6} | {line.rstrip()}")
            sys.stdout.flush()
            time.sleep(0.3)
    except KeyboardInterrupt:
        return 0
    finally:
        for handle in handles.values():
            handle.close()


def token(args, context: Optional[Context] = None) -> int:
    """Print the access token of a ``simple_jwt`` install."""
    directory = stack.stack_dir(args.dir)
    env = _installed(directory)
    if env is None:
        return 1
    if env.get("AUTH_TYPE") != "simple_jwt" or not env.get("JWT_SECRET_KEY"):
        print(f"This install has no access token (AUTH_TYPE={env.get('AUTH_TYPE') or 'none'}).", file=sys.stderr)
        return 1
    print(stack.simple_jwt_token(env["JWT_SECRET_KEY"]))
    return 0


def open_ui(args, context: Optional[Context] = None) -> int:
    """Open DocsGPT in the browser."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    env = _installed(directory)
    if env is None:
        return 1
    # A native install answers on loopback only, so stack.url would hand the browser a LAN address
    # or a domain that nothing behind this command is serving.
    native_install = _mode(directory) == "native"
    address = _native_address(env) if native_install else stack.url(env, context.lan_ip())
    print(address)
    context.open_browser(address)
    return 0


def env(args, context: Optional[Context] = None) -> int:
    """Show where the settings are, or get and set them."""
    env_path = stack.stack_dir(args.dir) / ".env"
    if args.env_action is None:
        print(env_path)
        return 0
    if args.env_action == "get":
        values = envfile.read(env_path)
        if args.key not in values:
            print(f"{args.key} is not set in {env_path}", file=sys.stderr)
            return 1
        print(values[args.key])
        return 0
    updates = {}
    for pair in args.pairs:
        key, separator, value = pair.partition("=")
        if not separator or not _KEY.match(key):
            raise DeployError(f"expected KEY=VALUE, got {pair!r}")
        updates[key] = value
    try:
        envfile.update(env_path, updates)
    except ValueError as exc:
        raise DeployError(str(exc)) from exc
    print(f"Saved to {env_path}.")
    directory = stack.stack_dir(args.dir)
    if _mode(directory) == "native" and getattr(args, "restart", True):
        context = context or Context.default(args)
        services = context.service_manager()
        names = _installed_names(services, _service_names(directory))
        if any(services.is_running(name) for name in names):
            for name in reversed(names):
                services.stop(name)
            for name in names:
                services.start(name)
            print("Restarted the services, so the change is live.")
            return 0
    print("Run `docsgpt up` to apply.")
    return 0


def dev(args, context: Optional[Context] = None) -> int:
    """Run this checkout's API, worker and UI as children of this terminal."""
    from docsgpt.core import paths
    from docsgpt.deploy import dev as dev_module

    checkout = paths.checkout_root()
    if checkout is None:
        raise DeployError(
            "`docsgpt dev` runs the code in a source checkout, and this is an installed package. "
            "Clone the repository and run it from there, or use `docsgpt up --native` to run this copy."
        )
    port = _port_number(args.port, "--port")
    if not _port_is_free(port):
        raise DeployError(
            f"port {args.port} is already in use, so the API cannot bind it. Stop what is on it "
            f"(a previous `docsgpt dev`, or `docsgpt down` for an install), or pass --port."
        )
    if getattr(args, "mock_llm", False) and args.port == dev_module.MOCK_LLM_PORT:
        # Both checks below would pass: the port really is free, and then two children want it.
        raise DeployError(
            f"port {args.port} is where the mock LLM listens, so the API cannot have it too. "
            "Give the API another port with --port."
        )
    if getattr(args, "mock_llm", False) and not _port_is_free(dev_module.MOCK_LLM_PORT):
        # It starts first and the others are pointed at it, so a busy port here would surface as the
        # API talking to someone else's server, or as a child exiting once everything else is up.
        raise DeployError(
            f"port {dev_module.MOCK_LLM_PORT} is already in use, so the mock LLM cannot bind it. "
            "Stop what is on it, or leave --mock-llm off and point DocsGPT at a real provider."
        )
    children = dev_module.plan(args, checkout)
    print(f"DocsGPT from {checkout}")
    for child in children:
        print(f"  {child.name:<{dev_module.WIDTH}} {' '.join(child.command)}")
    print(f"\nAPI     http://{args.host}:{args.port}")
    if getattr(args, "ui", False):
        print(f"UI      http://localhost:{dev_module.UI_PORT}")
    print("Ctrl-C, or closing this terminal, stops everything.\n")
    return dev_module.session(children)


@dataclass
class Check:
    """One line of ``docsgpt doctor``: what was looked at and what came back."""

    name: str
    level: str
    detail: str


MARKS = {"ok": "ok  ", "warn": "warn", "fail": "FAIL"}


def _alembic_ini() -> Path:
    """The ``alembic.ini`` shipped with this package."""
    return Path(__file__).resolve().parents[1] / "alembic.ini"


def _migration_script() -> Optional[Any]:
    """This package's alembic script directory, or None when alembic is missing or cannot read it."""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
    except ImportError:
        return None
    ini = _alembic_ini()
    if not ini.is_file():
        return None
    try:
        # Setting an option parses the file, so an alembic.ini that does not parse fails here.
        config = Config(str(ini))
        config.set_main_option("script_location", str(ini.parent / "alembic"))
        return ScriptDirectory.from_config(config)
    except Exception:  # noqa: BLE001 - a broken alembic.ini or script directory is a doctor finding, not a crash
        return None


def _migration_head() -> Optional[str]:
    """The newest revision shipped with this package, or None when alembic cannot say.

    It cannot when the migrations are unreadable, or when they have several heads (two branches that each
    added a migration of the same number); :func:`_no_single_head` says which.
    """
    script = _migration_script()
    if script is None:
        return None
    try:
        return script.get_current_head()
    except Exception:  # noqa: BLE001 - a broken script directory is a doctor finding, not a crash
        return None


def _no_single_head() -> str:
    """Why :func:`_migration_head` has no answer, and what to do about it, for a doctor finding.

    Startup migrates to that head with the same scripts, so it cannot migrate either.

    Returns:
        The reason and its remedy, such as "this installation cannot read its migrations; reinstall ...".
    """
    script = _migration_script()
    heads: list[str] = []
    if script is not None:
        try:
            heads = sorted(script.get_heads())
        except Exception:  # noqa: BLE001 - a broken script directory is a doctor finding, not a crash
            heads = []
    if len(heads) > 1:
        return (f"this checkout's migrations have several migration heads ({', '.join(heads)}); add a merge "
                "revision (`alembic merge heads`), or, for one not released yet, point its down_revision at "
                "the other; then run `docsgpt migrate`")
    return "this installation cannot read its migrations; reinstall DocsGPT, then run `docsgpt migrate`"


def _revision_known(revision: str) -> bool:
    """Whether ``revision`` is one of this package's migrations, so migrating from it reaches head.

    A database stamped by a newer version, or by another branch, is not: ``alembic upgrade`` cannot start from
    it, and the backend fails to start rather than migrating it.

    Args:
        revision: The ``version_num`` the database holds.

    Returns:
        True when this package ships that revision; False when it does not, or alembic cannot say.
    """
    script = _migration_script()
    if script is None:
        return False
    try:
        return script.get_revision(revision) is not None
    except Exception:  # noqa: BLE001 - alembic raises CommandError for an unknown revision, and more
        return False


def _overlapping(revisions: list[str]) -> Optional[tuple[str, str]]:
    """A stored revision beside one of its own ancestors, which alembic refuses to migrate from.

    ``alembic_version`` holds one row per branch. Rows on branches that merge later are fine; a row that is an
    ancestor of another is not, and the backend's migration at startup stops on it.

    Args:
        revisions: The rows of ``alembic_version``, each a revision this package ships.

    Returns:
        ``(revision, ancestor)`` for the first such pair, or None when there is none or alembic cannot say.
    """
    script = _migration_script()
    if script is None or len(revisions) < 2:
        return None
    try:
        for revision in revisions:
            ancestors = {step.revision for step in script.iterate_revisions(revision, "base")} - {revision}
            for other in revisions:
                if other in ancestors:
                    return revision, other
    except Exception:  # noqa: BLE001 - a broken script directory is a doctor finding, not a crash
        return None
    return None


#: The settings that say what the backend does to its database on start.
_SETUP_SETTINGS = ("AUTO_CREATE_DB", "AUTO_MIGRATE")


class _NotABoolean(ValueError):
    """A boolean setting the backend cannot read, so it does not start."""

    def __init__(self, name: str, value: str) -> None:
        super().__init__(f"{name} is not a boolean: {value!r}")


def _setting_off(env: Mapping[str, str], name: str, *, default: bool = True) -> bool:
    """Whether the service would load a boolean setting as false.

    The value is read by pydantic's own bool rules, and the name matched without regard to case, as the
    backend's settings read and match them.

    Args:
        env: The stack's settings file.
        name: The setting, such as ``AUTO_MIGRATE``.
        default: The value the service uses when the file leaves the setting unset.

    Returns:
        True when the setting is off, including when it defaults to off.

    Raises:
        _NotABoolean: The file sets it to something pydantic rejects (empty, ``disabled``, `` false ``), so the
            backend fails at startup.
    """
    from pydantic import TypeAdapter, ValidationError

    # The last one wins where the file spells the name more than one way, as a later line does in dotenv.
    value = next((env[key] for key in reversed(list(env)) if key.upper() == name.upper()), None)
    if value is None:
        return not default
    try:
        return not TypeAdapter(bool).validate_python(value)
    except ValidationError:
        raise _NotABoolean(name, value) from None


def _database_not_created_yet(uri: str, env: Mapping[str, str]) -> Optional[Check]:
    """What to say when the server answers but has no database of that name yet.

    The backend creates and migrates its database when it starts (``AUTO_CREATE_DB``, ``AUTO_MIGRATE``), so
    on a first run this is not a fault. It is one when a setting stops the backend from doing that, or when
    the role may not create databases. Asked of the server's own ``postgres`` database, with the same
    credentials.

    Args:
        uri: The ``POSTGRES_URI`` whose database is missing.
        env: The stack's settings file, its AUTO_CREATE_DB and AUTO_MIGRATE already checked by ``_check_postgres``.

    Returns:
        The check, or None when the server could not be asked and the connection error should stand.
    """
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    try:
        name = conninfo_to_dict(uri).get("dbname")
        with psycopg.connect(make_conninfo(uri, dbname="postgres", connect_timeout=5)) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "select current_setting('server_version'), rolcreatedb or rolsuper "
                    "from pg_roles where rolname = current_user"
                )
                version, may_create = cursor.fetchone()
    except (psycopg.Error, OSError, ValueError, TypeError):
        return None
    if not name:
        # libpq fell back to the role's name; startup creates only the database POSTGRES_URI names.
        return Check("postgres", "fail", f"PostgreSQL {version}, and POSTGRES_URI names no database; add one, "
                                         "as in postgresql://user:password@host:5432/docsgpt")
    missing = f'PostgreSQL {version}, database "{name}" does not exist'
    # What neither startup nor ``docsgpt migrate`` gets past comes first: both create the database with this
    # role, then migrate it with the same scripts.
    if not may_create:
        return Check("postgres", "fail", f"{missing} and the role may not create it; create the database "
                                         "or grant the role CREATEDB")
    if _migration_head() is None:
        return Check("postgres", "fail", f"{missing}, and {_no_single_head()}")
    for setting in _SETUP_SETTINGS:
        if _setting_off(env, setting):
            return Check("postgres", "fail", f"{missing} and {setting} is off; run `docsgpt migrate`")
    return Check("postgres", "warn", f"{missing} yet; DocsGPT creates it on first start, or run "
                                     "`docsgpt migrate` now")


def _schema_not_at_head(version: str, current: Optional[str], head: str, env: Mapping[str, str]) -> Check:
    """What to say about a database whose schema is empty or behind this version, or from elsewhere.

    The backend migrates its database when it starts (``AUTO_MIGRATE``), so an empty schema or one at an
    older revision of this package is not a fault while that is on. It is one while it is off, as in
    production, where ``docsgpt migrate`` is run by hand. A revision this package does not ship (a newer
    version's, or another branch's) fails either way: migrating cannot start from it.

    Args:
        version: The server's version.
        current: The revision the database is at; None when nothing has been migrated into it.
        head: The revision this version wants.
        env: The stack's settings file, its AUTO_MIGRATE already checked by ``_check_postgres``.

    Returns:
        The ``postgres`` line of the report.
    """
    if current is None:
        state = f"PostgreSQL {version}, no schema yet"
    elif _revision_known(current):
        state = f"PostgreSQL {version} at {current}, behind this version's {head}"
    else:
        return Check("postgres", "fail", f"PostgreSQL {version} at {current}, which this version does not know "
                                         f"(a newer version or another branch migrated it) and cannot migrate to "
                                         f"{head}; run the version that migrated it")
    if not _setting_off(env, "AUTO_MIGRATE"):
        return Check("postgres", "warn", f"{state}; DocsGPT migrates it on start, or run `docsgpt migrate` now")
    return Check("postgres", "fail", f"{state}, and AUTO_MIGRATE is off; run `docsgpt migrate`")


def _check_postgres(uri: Optional[str], env: Optional[Mapping[str, str]] = None) -> Check:
    """Connect, and say whether the schema is the one this version expects.

    Args:
        uri: The database to check.
        env: The stack's settings file; what it says about creating a missing database and migrating it.

    Returns:
        The ``postgres`` line of the report.
    """
    if not uri:
        return Check("postgres", "fail", "POSTGRES_URI is not set")
    env = env or {}
    for setting in _SETUP_SETTINGS:
        # Whatever state the database is in: the backend's settings reject the value, so it does not start.
        try:
            _setting_off(env, setting)
        except _NotABoolean as exc:
            return Check("postgres", "fail", f"{exc}, so the backend does not start; set it to true or false")
    try:
        import psycopg
    except ImportError:
        return Check("postgres", "fail", "the psycopg driver is not installed")
    try:
        with psycopg.connect(uri, connect_timeout=5) as connection, connection.cursor() as cursor:
            cursor.execute("select current_setting('server_version')")
            version = cursor.fetchone()[0]
            # Unqualified, like alembic itself: env.py sets no version_table_schema, so the table
            # lives wherever search_path puts it. Asserting public would call a migrated database empty.
            cursor.execute("select to_regclass('alembic_version')")
            applied = cursor.fetchone()[0] is not None
            if applied:
                # The same relation the check above resolved, by the same rules. A row per branch: all of them.
                cursor.execute("select version_num from alembic_version")
                revisions: list[str] = sorted(row[0] for row in cursor.fetchall())
            else:
                revisions = []
            if revisions:
                # Migrated before: the tables and extensions are there already.
                schema, may_create_tables, may_create_extensions, citext_hidden = None, True, True, False
            else:
                # Where the first migration would create its tables, and whether this role may: since
                # PostgreSQL 15 only the database owner may create in public unless granted. It also creates
                # the pgcrypto and citext extensions, which takes CREATE on the database, unless they exist;
                # an existing citext is skipped, and its type must then resolve unqualified, as the tables
                # name it.
                cursor.execute(
                    "select current_schema(), has_schema_privilege(current_schema(), 'CREATE'), "
                    "has_database_privilege(current_database(), 'CREATE') or (select count(*) = 2 "
                    "from pg_extension where extname in ('pgcrypto', 'citext')), "
                    "exists (select 1 from pg_extension where extname = 'citext') "
                    "and to_regtype('citext') is null"
                )
                schema, may_create_tables, may_create_extensions, citext_hidden = cursor.fetchone()
    except (psycopg.Error, OSError, ValueError) as exc:
        from docsgpt.storage.db.bootstrap import _is_missing_database

        not_created = _database_not_created_yet(uri, env) if _is_missing_database(exc) else None
        if not_created:
            return not_created
        return Check("postgres", "fail", f"cannot connect to {_endpoint(uri)}: {_scrub(str(exc).strip(), uri)}")
    head = _migration_head()
    if not head:
        # Startup migrates with the same scripts, so it cannot either, whatever revision the database is at.
        state = f"at {', '.join(revisions)}" if revisions else "no schema yet"
        return Check("postgres", "fail", f"PostgreSQL {version}, {state}, and {_no_single_head()}")
    if revisions == [head]:
        return Check("postgres", "ok", f"PostgreSQL {version}, schema at {head}")
    if not may_create_tables:
        # Migrating starts by creating alembic_version, so neither startup nor ``docsgpt migrate`` gets anywhere.
        where = (f'may not create tables in schema "{schema}"; grant it CREATE on that schema, or make it the '
                 "database's owner" if schema else "has no schema on its search_path to create tables in")
        return Check("postgres", "fail", f"PostgreSQL {version}, no schema yet, and the role {where}")
    if citext_hidden:
        return Check("postgres", "fail", f"PostgreSQL {version}, no schema yet, and the citext extension is "
                                         "installed in a schema outside the role's search_path, so the first "
                                         "migration cannot find its type; add that schema to the role's "
                                         "search_path")
    if not may_create_extensions:
        return Check("postgres", "fail", f"PostgreSQL {version}, no schema yet, and the role may not create the "
                                         "pgcrypto and citext extensions the first migration needs; grant it "
                                         "CREATE on the database, or create both extensions as a superuser")
    # One revision this version does not know stops the migration, wherever it is among several; otherwise
    # the database is behind, at any revision that is not the head.
    unknown = [revision for revision in revisions if not _revision_known(revision)]
    overlap = None if unknown else _overlapping(revisions)
    if overlap:
        return Check("postgres", "fail", f"PostgreSQL {version} at {', '.join(revisions)}: {overlap[1]} is an "
                                         f"ancestor of {overlap[0]}, a set of revisions alembic cannot migrate from; "
                                         f"delete the {overlap[1]} row from alembic_version")
    behind = [revision for revision in revisions if revision != head]
    return _schema_not_at_head(version, (unknown or behind or [None])[0], head, env)


def _for_the_database_checked(check: Check, elsewhere: bool, settings_file: Optional[Path] = None) -> Check:
    """The ``postgres`` line, saying where advice to migrate applies when doctor checked another database.

    ``docsgpt migrate`` and the backend's startup use POSTGRES_URI from the default settings file, so for a
    database given with ``--postgres-uri``, or found in the settings file of another ``--dir``, they would
    migrate a different one. The URI is not repeated: it can hold a password. The file's path is.

    Args:
        check: What ``_check_postgres`` said.
        elsewhere: Whether ``--postgres-uri`` differs from the configured URI. As strings: a query parameter
            alone can differ, so the reminder is conditional.
        settings_file: The settings file doctor read, when it is not the one ``docsgpt migrate`` reads.

    Returns:
        The check, with that said when it advises migrating.
    """
    if "docsgpt migrate" not in check.detail:
        return check
    notes = []
    if settings_file is not None:
        notes.append(f"run it with DOCSGPT_ENV_FILE={settings_file}: it reads another settings file otherwise")
    if elsewhere:
        notes.append("if the database checked here is not the one in the settings, first set POSTGRES_URI to it")
    return Check(check.name, check.level, f"{check.detail} ({'; '.join(notes)})") if notes else check


def _endpoint(url: str) -> str:
    """A URL without its credentials: this ends up on a terminal, in CI logs and in issues."""
    try:
        parts = urlsplit(url)
        # .port is a property that parses on access, so it raises separately from the split itself.
        host, port, scheme, path = parts.hostname or "", parts.port, parts.scheme, parts.path
    except ValueError:
        return "the configured URL"
    if port:
        host = f"{host}:{port}"
    # The path is capped: this string is for a person to read, and it goes into terminals, CI logs
    # and error messages. A 5000-digit database number would otherwise flood all three.
    if len(path) > 40:
        path = f"{path[:40]}..."
    return f"{scheme}://{host}{path}" if host else "the configured URL"


def _scrub(text: str, url: Optional[str]) -> str:
    """Client errors quote the URL they were handed, credentials and all, so take them back out."""
    if not url:
        return text
    text = text.replace(url, _endpoint(url))
    try:
        parts = urlsplit(url)
    except ValueError:
        return text
    for secret in (parts.password, parts.username):
        if secret:
            text = text.replace(secret, "...")
    return text


def _check_redis(urls: Mapping[str, str]) -> Check:
    """Ping every Redis the settings name; they are usually one server, three databases."""
    if not urls:
        return Check("redis", "fail", "no Redis is configured (CELERY_BROKER_URL)")
    try:
        import redis
    except ImportError:
        return Check("redis", "fail", "the redis client is not installed")
    for label, url in sorted(urls.items()):
        try:
            redis.Redis.from_url(url, socket_connect_timeout=3).ping()
        except Exception as exc:  # noqa: BLE001 - every client error here is the same finding
            return Check(
                "redis", "fail", f"{label} ({_endpoint(url)}) does not answer: {_scrub(str(exc).strip(), url)}"
            )
    return Check("redis", "ok", f"answering on {len(urls)} database(s)")


@contextmanager
def _service_environment(env: Mapping[str, str]) -> Iterator[None]:
    """Make the process look like the service for the duration: its settings file alone, and quiet.

    ``DOCSGPT_ENV_FILE`` points at an empty file, so importing the app's settings reads neither the checkout's
    ``.env`` (which may be broken, or not the file being checked) nor a ``DOCSGPT_ENV_FILE`` that does not
    exist. The file's values go into the environment, as the app's ``load_dotenv`` puts them, because the
    ``openai_compatible`` catalogs read their ``api_key_env`` from there. INFO logging from the model catalog is
    held back so it does not interleave with the report. Everything is restored on exit.
    """
    from docsgpt.core.paths import ENV_FILE_ENV

    saved = dict(os.environ)
    logging_disabled = logging.root.manager.disable
    handle, empty_env_file = tempfile.mkstemp(prefix="docsgpt-doctor-", suffix=".env")
    os.close(handle)
    try:
        os.environ[ENV_FILE_ENV] = empty_env_file
        os.environ.update({key: value for key, value in env.items() if value is not None})
        logging.disable(max(logging.INFO, logging_disabled))
        yield
    finally:
        logging.disable(logging_disabled)
        os.environ.clear()
        os.environ.update(saved)
        Path(empty_env_file).unlink(missing_ok=True)


def _forget_shell_settings(env: Mapping[str, str]) -> None:
    """Drop settings the shell running doctor exports but the settings file does not set.

    A key exported in that shell is not a key the service has. Call inside :func:`_service_environment`,
    which puts the environment back afterwards.
    """
    from docsgpt.core.settings import Settings

    for name in Settings.model_fields:
        if name not in env:
            os.environ.pop(name, None)


def _catalog_keys(env: Mapping[str, str]) -> tuple[list[str], bool]:
    """The keys the ``openai_compatible`` model YAMLs need, built-in and operator ones.

    Args:
        env: The settings file's values.

    Returns:
        The ``api_key_env`` variables the YAMLs name, sorted, and whether any YAML names none: such a YAML
        describes a server that takes no key, so its models load without one.
    """
    from docsgpt.core.model_yaml import BUILTIN_MODELS_DIR, load_model_yamls

    directories = [BUILTIN_MODELS_DIR]
    if env.get("MODELS_CONFIG_DIR") and Path(env["MODELS_CONFIG_DIR"]).is_dir():
        directories.append(Path(env["MODELS_CONFIG_DIR"]))
    try:
        catalogs = load_model_yamls(directories)
    except Exception:  # noqa: BLE001 - the model check reports a catalog that does not load
        return [], False
    compatible = [c for c in catalogs if c.provider == "openai_compatible"]
    keys = sorted({c.api_key_env for c in compatible if c.api_key_env})
    return keys, any(not c.api_key_env for c in compatible)


def _check_provider(env: Mapping[str, str]) -> Check:
    """Whether a model provider is set up well enough to answer a question."""
    from docsgpt.llm.credential_scope import PLAINTEXT_ENDPOINT_ERROR, plaintext_allowed, valid_model_endpoint

    def optional(name: str) -> Optional[str]:
        """Match Settings' optional strings even when unrelated settings prevent importing the service."""
        value = (env.get(name) or "").strip()
        return value if value and value.lower() != "none" else None

    provider = env.get("LLM_PROVIDER", "docsgpt")
    url = optional("OPENAI_BASE_URL")
    if url and provider in ("openai", "openai_compatible", "docsgpt"):
        if not valid_model_endpoint(url):
            return Check("provider", "fail", "Set OPENAI_BASE_URL to a complete HTTP(S) endpoint.")
        key = optional("OPENAI_API_KEY") or optional("API_KEY")
        if key:
            try:
                allow_plaintext = not _setting_off(env, "LLM_ALLOW_PLAINTEXT_ENDPOINTS", default=False)
            except _NotABoolean:
                return Check("provider", "fail", "Set LLM_ALLOW_PLAINTEXT_ENDPOINTS to true or false.")
            if not plaintext_allowed(url, allow_plaintext=allow_plaintext):
                return Check("provider", "fail", PLAINTEXT_ENDPOINT_ERROR)
        if optional("LLM_NAME") or (provider == "openai" and key):
            # The model check reports a missing name. A local server may legitimately take no key.
            return Check("provider", "ok", f"{provider} at {_endpoint(url)}")
        return Check("provider", "fail", "Set LLM_NAME to a model served at OPENAI_BASE_URL.")
    if provider == "docsgpt":
        return Check("provider", "ok", "the DocsGPT public API (no key needed)")
    if provider == "openai_compatible":
        # Otherwise its models carry their own keys, named by each model YAML's api_key_env; a YAML naming none
        # describes a keyless server, whose models load without a key.
        keys, keyless = _catalog_keys(env)
        if not keyless and not any(optional(key) for key in keys):
            example = f" such as {keys[0]}" if keys else ""
            return Check("provider", "fail", f"openai_compatible is configured but no model YAML's key{example} is set")
        return Check("provider", "ok", provider)
    keys = ["API_KEY"]
    try:
        with _service_environment(env):
            from docsgpt.llm.providers import PROVIDERS_BY_NAME

            plugin = PROVIDERS_BY_NAME.get(provider)
            if plugin is None:
                return Check("provider", "fail", f"Unknown LLM_PROVIDER {provider!r}.")
    except Exception:  # noqa: BLE001 - settings that do not load are the model check's finding
        plugin = None
    if plugin is not None and plugin.api_key_setting:
        keys.append(plugin.api_key_setting)
    if not any(optional(key) for key in keys):
        return Check("provider", "fail", f"{provider} is configured but no API_KEY is set")
    return Check("provider", "ok", provider)


def _first_error(exc: Exception) -> str:
    """One line for a settings or catalog error; a validation error is named by its field."""
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            first = errors()[0]
            field = ".".join(str(part) for part in first.get("loc", ())) or "settings"
            return f"{field}: {first.get('msg', '').strip()}"
        except Exception:  # noqa: BLE001 - fall back to the message
            pass
    lines = str(exc).strip().splitlines()
    return lines[0] if lines else type(exc).__name__


def _check_model(env: Mapping[str, str]) -> Check:
    """Which model answers by default, and whether that is the provider the settings name.

    Fails when the settings do not load or no usable default was selected, even with available alternatives.
    Warns when a hosted OCR endpoint's requests would be recorded at cost 0 (no rate in the model catalogs).
    """
    try:
        with _service_environment(env):
            from docsgpt.core.model_registry import (
                diagnose_model_setup,
                diagnose_ocr_setup,
                load_catalog_models,
                load_ocr_models,
                resolve_default_model_id,
            )
            from docsgpt.core.settings import Settings

            _forget_shell_settings(env)
            # A catalog's api_key_env can be any variable, including one outside Settings.
            for name in _catalog_keys(env)[0]:
                if name not in env:
                    os.environ.pop(name, None)
            settings = Settings(_env_file=None)
            models = load_catalog_models(settings)
            default = resolve_default_model_id(settings, models)
            problems = diagnose_model_setup(settings, models, default)
            problems += diagnose_ocr_setup(settings, load_ocr_models(settings))
    except Exception as exc:  # noqa: BLE001 - doctor reports a broken setup rather than tracing back on it
        return Check("model", "fail", f"the settings do not load: {_first_error(exc)}")
    failing = [p for p in problems if p.level >= logging.ERROR]
    if failing:
        return Check("model", "fail", failing[0].message)
    if problems:
        return Check("model", "warn", problems[0].message)
    return Check("model", "ok", f"default {default} ({models[default].provider.value})")


def _redis_to_check(args, env: Mapping[str, str]) -> dict:
    """The Redis endpoints to ping: all three from --redis-url when given, else what .env holds.

    Overriding only the broker would still ping a stale result backend or cache, and the check
    fails on the first endpoint that does not answer -- so --redis-url would appear not to work.
    """
    if args.redis_url:
        names = {"CELERY_BROKER_URL": "broker", "CELERY_RESULT_BACKEND": "results", "CACHE_REDIS_URL": "cache"}
        return {names[key]: value for key, value in _redis_urls(args.redis_url).items()}
    pairs = (
        ("broker", env.get("CELERY_BROKER_URL")),
        ("results", env.get("CELERY_RESULT_BACKEND")),
        ("cache", env.get("CACHE_REDIS_URL")),
    )
    return {key: value for key, value in pairs if value}


def _decision_settings(env: Mapping[str, str]):
    """The settings the services would load from ``env``, and each decision feature's ``(mode, budget, spec)``."""
    with _service_environment(env):
        from docsgpt.core.settings import Settings
        from docsgpt.decisions import features

        _forget_shell_settings(env)
        settings = Settings(_env_file=None)
        registered = {
            spec.name: (features.configured(spec, settings), features.budget(spec, settings), spec)
            for spec in features.specs()
        }
    return settings, registered


def _probe_decider(url: str, key: Optional[str], protocol: str) -> tuple[str, str, Any]:
    """``GET /v1/models`` on a decision server: ``(level, what it said, its SpeedProfile or None)``.

    ``host.docker.internal`` is the host itself here, which is where doctor runs.
    """
    import httpx2

    from docsgpt.decisions.backends.http import without_userinfo
    from docsgpt.decisions.latency import SpeedProfile
    from docsgpt.decisions.models import lookup, version

    base, auth = without_userinfo(url.rstrip("/").removesuffix("/v1"))
    parts = urlsplit(base)
    if parts.hostname == "host.docker.internal":
        base = urlunsplit(parts._replace(netloc=parts.netloc.replace("host.docker.internal", "127.0.0.1")))
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        with httpx2.Client(timeout=3.0) as client:
            response = client.get(f"{base}/v1/models", headers=headers, auth=auth)
    except httpx2.HTTPError as exc:
        return "warn", f"{_endpoint(base)} does not answer ({type(exc).__name__})", None
    if response.status_code in (401, 403):
        return "warn", f"{_endpoint(base)} refused DECISION_KEY", None
    try:
        data = response.json()
    except ValueError:
        data = None
    if response.status_code != 200 or not isinstance(data, dict):
        return "warn", f"{_endpoint(base)} answered HTTP {response.status_code}", None
    if protocol == "vllm":
        served = [str(m.get("id")) for m in data.get("data") or [] if isinstance(m, dict)]
        return "ok", f"vLLM at {_endpoint(base)} serving {', '.join(served) or 'nothing'}", None
    entries = data.get("models")
    entry = entries[0] if isinstance(entries, list) and entries and isinstance(entries[0], dict) else {}
    spec = lookup(str(entry.get("name") or ""))
    if spec is None or "prompt_hash" not in entry:
        return "ok", f"{_endpoint(base)} serving {entry.get('name') or 'an unnamed model'}", None
    status = entry.get("status") or "unknown"
    detail = (f"{_endpoint(base)} {status}{' (' + entry['reason'] + ')' if entry.get('reason') else ''}, "
              f"{entry.get('runtime')}, {version(spec, entry.get('calibration'))}")
    try:
        profile = SpeedProfile.from_wire(entry["speed"]) if isinstance(entry.get("speed"), dict) else None
    except (KeyError, TypeError, ValueError):
        profile = None
    return ("warn" if status == "unavailable" else "ok"), detail, profile


def _check_decisions(env: Mapping[str, str], docker: bool) -> Check:
    """The decision model: where it runs, what that reports, and every feature's mode and ``auto`` verdict.

    Relevance in retrieval (``DECISION_RELEVANCE_ENABLED``) is the ``rag_rerank`` feature and injection scanning
    (``DECISION_INJECTION_ENABLED``) is ``injection_input``; a server's measured speed adds each feature's predicted
    call against its budget (for ``rag_rerank``, DECISION_RELEVANCE_CPU_TIMEOUT on a CPU server and
    DECISION_RELEVANCE_TIMEOUT elsewhere; for ``injection_input``, the default guardrail stage deadline).

    Decisions fail open, so this is never a failure: a feature that is on with no model behind it is a warning.

    Args:
        env: The stack's settings file.
        docker: Whether the services run in this stack's containers: the model is then in the backend
            container, or in the decider sidecar when ``docsgpt up --decider`` started one.
    """
    from docsgpt.decisions import features

    try:
        settings, registered = _decision_settings(env)
    except Exception as exc:  # noqa: BLE001 - the model check reports settings that do not load
        return Check("decisions", "warn", f"the settings do not load: {_first_error(exc)}")
    if settings.DECISION_MODE == "none":
        return Check("decisions", "ok", "off (DECISION_MODE=none)")
    on = [name for name, (mode, _, _) in registered.items() if mode != "off"]
    url = settings.DECISION_BASE_URL if settings.DECISION_MODE != "local" else None
    profile, level = None, "ok"
    if settings.DECISION_MODE == "api" and not url:
        level, where = "warn", "DECISION_MODE=api without DECISION_BASE_URL"
    elif docker and url in (None, stack.DECIDER_URL):
        if url is None:
            where = "in the backend container (`docsgpt logs backend`), which the worker calls"
        elif stack.runs_decider(env):
            where = "the stack's decider container (`docsgpt logs decider`)"
        else:
            level, where = "warn", f"{url}, but no decider runs: start it with `docsgpt up --decider`"
        if sys.platform == "darwin" and on and level == "ok":
            level = "warn"
            where += ("; Docker on a Mac has no GPU, so run `docsgpt decide-server --device mps` on the host and "
                      "set DECISION_BASE_URL=http://host.docker.internal:7095")
    elif url:
        level, where, profile = _probe_decider(url, settings.DECISION_KEY, settings.DECISION_PROTOCOL)
    else:
        where = _local_decisions(settings)
    verdicts = []
    # A server timed on the ONNX plan runs on a CPU, where relevance scores best-window passages.
    runtime = "onnx" if profile is not None and profile.plan == "onnx" else None
    for name, (mode, _, spec) in registered.items():
        if mode != "off" and profile is not None:
            budget = features.budget(spec, settings, runtime)
            predicted = profile.predict_s(features.shape_of(spec, settings, runtime))
            if mode == "auto":
                mode = f"auto, {'on' if predicted <= budget else 'off'}"
            mode = f"{mode} at {predicted:.2f}s of {budget:g}s"
        verdicts.append(f"{name} {mode}")
    if not on:
        level = "ok"
    sidecar = stack.runs_decider(env) or settings.DECISION_BASE_URL == stack.DECIDER_URL
    if docker and sidecar and not settings.DECISION_KEY:
        # Whatever the features, the decider container does not start without it.
        level = "warn"
        where += ("; the decider refuses to start without DECISION_KEY: set one in .env "
                  "(`docsgpt up --decider` writes one)")
    return Check("decisions", level, f"{where}; {', '.join(verdicts) or 'no features'}")


def _local_decisions(settings: Any) -> str:
    """The in-process model: whether its files are here and the memory a load would have."""
    from docsgpt.decisions import files, memory
    from docsgpt.decisions.models import DEFAULT_FOR_RUNTIME, lookup

    spec = lookup(settings.DECISION_MODEL or DEFAULT_FOR_RUNTIME["onnx"])
    if spec is None:
        return f"DECISION_MODEL ({settings.DECISION_MODEL}) is not a known decision model"
    if settings.DECISION_MODEL_PATH:
        folder = Path(settings.DECISION_MODEL_PATH).expanduser()
    else:
        folder = Path(settings.DECISION_CACHE_DIR) / spec.id / (settings.DECISION_MODEL_REVISION or spec.revision)
    found = files.onnx_folder(folder)
    text = f"in the API process, {spec.id} {'in ' + str(found) if found else 'not downloaded yet'}"
    free = memory.headroom_mb()
    if free is not None:
        need = settings.DECISION_MIN_FREE_MB if settings.DECISION_MIN_FREE_MB is not None else spec.min_free_mb
        text += f", {free:.0f} MB free (a load needs {need})"
    return text


# Beat sends one sweep per ANALYTICS_SWEEP_SECONDS; a worker on the queue takes each within seconds. This many
# waiting means several intervals went by with nothing taking them, whereas doctor run before the workers start
# sees one or two at most.
ANALYTICS_BACKLOG_WARN = 3


def _queue_backlog(client: Any, queue: str) -> int:
    """Messages waiting on a Celery queue in Redis: kombu keeps one list per priority step, the name and its twins.

    Args:
        client: A redis-py client on the broker's database.
        queue: The Celery queue name.

    Returns:
        The total length of the queue's lists; reserved (unacked) messages are not in them.
    """
    from kombu.transport.redis import PRIORITY_STEPS, Channel

    keys = [f"{queue}{Channel.sep}{step}" if step else queue for step in PRIORITY_STEPS]
    return sum(int(client.llen(key) or 0) for key in keys)


def _analytics_consumers(url: str, queue: str, timeout: float = 1.0) -> Optional[list[str]]:
    """The worker nodes that answer a short ``inspect`` and list ``queue``, or None when none answers.

    A solo-pool worker answers only between tasks, so one in the middle of a sweep is silent: an empty answer or
    none is not evidence that nothing consumes the queue.

    Args:
        url: The Celery broker URL.
        queue: The queue to look for.
        timeout: Seconds to wait for replies.

    Returns:
        Sorted node names consuming ``queue``, an empty list when workers answered without it, or None.
    """
    from celery import Celery

    app = Celery("docsgpt-doctor", broker=url, set_as_current=False)
    try:
        replies = app.control.inspect(timeout=timeout).active_queues()
    except Exception:  # noqa: BLE001 - this is extra detail; the redis row reports a broker that does not answer
        return None
    finally:
        app.close()
    if not replies:
        return None
    return sorted(node for node, queues in replies.items()
                  if any(isinstance(q, dict) and q.get("name") == queue for q in queues or []))


def _check_analytics(env: Mapping[str, str], broker_url: Optional[str]) -> Check:
    """Whether anything takes the analytics queue, judged by its backlog on the broker; never a failure.

    With ``DECISION_ANALYTICS_ENABLED`` on, beat sends the sweep to ``ANALYTICS_QUEUE``. A worker whose ``-Q``
    leaves it out, or a solo-pool ``docsgpt worker`` with no ``docsgpt worker --analytics`` beside it, lets the
    messages pile up in Redis and the Insights pages never fill. Workers are often not running when doctor is, so
    only a backlog of several intervals warns; a short ``inspect`` adds which workers consume the queue.

    Args:
        env: The stack's settings file.
        broker_url: The broker the redis row pinged (``--redis-url`` or ``CELERY_BROKER_URL``); the settings'
            default when None.
    """
    try:
        with _service_environment(env):
            from docsgpt.core.settings import Settings

            _forget_shell_settings(env)
            settings = Settings(_env_file=None)
    except Exception as exc:  # noqa: BLE001 - the model check reports settings that do not load
        return Check("analytics", "warn", f"the settings do not load: {_first_error(exc)}")
    if not settings.DECISION_ANALYTICS_ENABLED:
        return Check("analytics", "ok", "off (DECISION_ANALYTICS_ENABLED=false)")
    queue = settings.ANALYTICS_QUEUE
    url = broker_url or settings.CELERY_BROKER_URL
    try:
        import redis

        client = redis.Redis.from_url(url, socket_connect_timeout=3, socket_timeout=3)
        waiting = _queue_backlog(client, queue)
    except Exception as exc:  # noqa: BLE001 - the redis row reports a broker that does not answer
        return Check("analytics", "warn", f"on, but the `{queue}` queue cannot be read on {_endpoint(url)}: "
                                          f"{_scrub(str(exc).strip(), url)}")
    consumers = _analytics_consumers(url, queue)
    held = f"{waiting} message{'' if waiting == 1 else 's'} waiting on the `{queue}` queue"
    if waiting >= ANALYTICS_BACKLOG_WARN:
        minutes = waiting * max(60, settings.ANALYTICS_SWEEP_SECONDS) // 60
        held += f" (about {minutes} min of sweeps)"
        if consumers:
            verb = "consumes" if len(consumers) == 1 else "consume"
            return Check("analytics", "warn", f"{held} although {', '.join(consumers)} {verb} it, so it is behind")
        nobody = "none of the workers that answered consumes it" if consumers == [] else "no worker takes them"
        return Check("analytics", "warn", f"{held} and {nobody}, so Insights stay empty: run "
                                          f"`docsgpt worker --analytics` next to the worker, or add {queue} to its -Q")
    if consumers:
        held += f"; consumed by {', '.join(consumers)}"
    elif consumers == []:
        held += "; no worker that answered consumes it"
    return Check("analytics", "ok", f"on; {held}")


#: RedBeat's keys for this app: ``celeryconfig.redbeat_key_prefix`` plus the ``:lock`` and ``:schedule`` RedBeat
#: adds. The lock lives ``redbeat_lock_timeout`` (90 s) and each beat tick extends it, so it is the heartbeat.
BEAT_LOCK_KEY = "redbeat:docsgpt::lock"
BEAT_SCHEDULE_KEY = "redbeat:docsgpt::schedule"


def _check_beat(broker_url: Optional[str]) -> Check:
    """Whether a beat scheduler runs, and with entries, read from RedBeat's keys on the broker; never a failure.

    Beat fires scheduled agent runs, source syncs, background-job sweeps and retention cleanups; without it they
    silently never happen. The lock key exists only while a beat holds it (it expires 90 s after the last tick), so
    a missing lock means no scheduler runs; the schedule set outlives a dead beat, so it alone proves nothing. A
    lock over an empty set is a live beat with nothing to fire.

    Args:
        broker_url: The broker the redis row pinged; RedBeat keeps its keys there.

    Returns:
        The ``beat`` row: ok with the entry count, or a warning that says which case it is.
    """
    if not broker_url:
        return Check("beat", "warn", "not checked: no Redis is configured (CELERY_BROKER_URL)")
    try:
        import redis

        client = redis.Redis.from_url(broker_url, socket_connect_timeout=3, socket_timeout=3)
        locked = bool(client.exists(BEAT_LOCK_KEY))
        entries = int(client.zcard(BEAT_SCHEDULE_KEY) or 0)
    except Exception as exc:  # noqa: BLE001 - the redis row reports a broker that does not answer
        return Check("beat", "warn", f"the scheduler's keys cannot be read on {_endpoint(broker_url)}: "
                                     f"{_scrub(str(exc).strip(), broker_url)}")
    if not locked:
        return Check("beat", "warn", "no beat scheduler is running, so scheduled agents, source syncs and sweeps "
                                     "don't run: start `docsgpt beat`, or a worker with -B")
    if not entries:
        return Check("beat", "warn", "a beat holds the lock but has no schedule entries, so nothing is scheduled: "
                                     "restart it, or run `docsgpt beat`")
    return Check("beat", "ok", f"running, {entries} schedule entr{'y' if entries == 1 else 'ies'}")


# Settings that ask the vector store for a capability (vectorstore/base.py CAPABILITIES): name -> capability.
STORE_CAPABILITY_SETTINGS = {"GRAPHRAG_ENABLED": "graphrag"}


def _store_client_missing(name: str, docker: bool) -> Optional[str]:
    """Why the services can't reach the store's client library, or None when they can (or it needs none).

    Importing a store class never imports its client (the store asks for it on first use), so a store that loads
    proves nothing. Natively the services run in this Python, so the client is looked for here; in Docker they
    run the image ``DOCSGPT_IMAGE_TAG`` names, which this cannot look inside. The published images carry no store
    client, and ``EXTRAS`` in the settings changes nothing there (only a build reads it), so it is not consulted.

    Args:
        name: The ``VECTOR_STORE`` name.
        docker: Whether the services run in this stack's containers.

    Returns:
        What is missing and how to add it, or None.
    """
    from docsgpt.core import optional_deps
    from docsgpt.vectorstore.vector_creator import VectorCreator

    extra = VectorCreator.extras.get(name)
    if not extra:
        return None
    if docker:
        return (f"the published DocsGPT images leave out its client ({', '.join(optional_deps.EXTRAS[extra])}), "
                f"so the services can't reach it unless DOCSGPT_IMAGE_TAG names an image built with "
                f"--build-arg EXTRAS={extra}")
    missing = [module for module in optional_deps.EXTRAS[extra] if not optional_deps.is_available(module)]
    return optional_deps.missing_message(missing[0]) if missing else None


def _check_vector_store(env: Mapping[str, str], docker: bool = False) -> Check:
    """The vector store, its tier, and any capability the settings ask for that the store lacks; never a failure.

    ``GRAPHRAG_ENABLED`` on FAISS or Qdrant, for example: GraphRAG needs a store with the ``graphrag`` capability
    (pgvector), so it stays off whatever the setting says. A store whose client library is missing (pymongo,
    pymilvus or elasticsearch, each an optional extra) is a warning too, with the command that installs it.

    Args:
        env: The stack's settings file.
        docker: Whether the services run in this stack's containers rather than this Python.
    """
    try:
        with _service_environment(env):
            from docsgpt.core.settings import Settings

            _forget_shell_settings(env)
            settings = Settings(_env_file=None)
    except Exception as exc:  # noqa: BLE001 - the model check reports settings that do not load
        return Check("store", "warn", f"the settings do not load: {_first_error(exc)}")
    name = settings.VECTOR_STORE
    try:
        from docsgpt.vectorstore.vector_creator import VectorCreator

        store_class = VectorCreator.store_class(name)
        capabilities = store_class.capabilities(settings)
    except Exception as exc:  # noqa: BLE001 - a store whose package is missing is reported, not raised
        return Check("store", "warn", f"{name} cannot be loaded: {_first_error(exc)}")
    detail = f"{name} ({store_class.tier} tier)"
    client = _store_client_missing(name, docker)
    if client:
        detail = f"{detail}; {client}"
    missing = [
        f"{setting} is on, but {name} has no {capability}"
        for setting, capability in STORE_CAPABILITY_SETTINGS.items()
        if getattr(settings, setting, False) and capability not in capabilities
    ]
    if missing:
        return Check("store", "warn", f"{detail}; {'; '.join(missing)}, so it stays off (needs pgvector)")
    return Check("store", "warn" if client else "ok", detail)


def _check_store_baseline(uri: Optional[str], env: Mapping[str, str]) -> Optional[Check]:
    """The saved store of sources with none on record, next to ``VECTOR_STORE``; never a failure.

    While the two differ those sources are paused, whether the store changed or the first upgraded
    start saved the wrong name.

    Args:
        uri: The database to check.
        env: The stack's settings file.

    Returns:
        The ``baseline`` line; None without a database, or when the settings don't load (the ``store`` line says so).
    """
    if not uri:
        return None
    try:
        with _service_environment(env):
            from sqlalchemy import create_engine
            from sqlalchemy.pool import NullPool

            from docsgpt.core.db_uri import normalize_postgres_uri
            from docsgpt.core.settings import Settings
            from docsgpt.storage.db import source_store
            from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository

            _forget_shell_settings(env)
            current = Settings(_env_file=None).VECTOR_STORE
    except Exception:  # noqa: BLE001 - the store check reports settings that do not load
        return None
    try:
        engine = create_engine(
            normalize_postgres_uri(uri), poolclass=NullPool, connect_args={"connect_timeout": 5},
        )
        with engine.connect() as conn:
            saved = AppMetadataRepository(conn).get(source_store.BASELINE_KEY)
            unmarked = source_store.count_unmarked(conn) if saved and saved != current else 0
    except Exception:  # noqa: BLE001 - the postgres check says why the database can't be read
        return Check("baseline", "warn", "unknown: the saved vector store could not be read, so sources with no store "
                                         "on record stay paused and can't be rebuilt until it can")
    if not saved:
        return Check("baseline", "ok", f"no vector store saved yet; the first start saves VECTOR_STORE ({current})")
    detail = f"saved vector store {saved}, VECTOR_STORE {current}"
    if not unmarked:
        return Check("baseline", "ok", detail)
    return Check("baseline", "warn", f"{detail}; {unmarked} source(s) with no store on record count as indexed in "
                                     f"{saved} and are paused. If {saved} was never their store, run `docsgpt "
                                     f"vector-store-baseline --set {current}`; if it was, rebuild them or restore it")


def _check_vector_search(env: Mapping[str, str]) -> Optional[Check]:
    """pgvector's HNSW search settings, as a search session of the vectors database reads them.

    A source with an HNSW index of its own (built from ``PGVECTOR_SOURCE_INDEX_MIN_ROWS`` chunks) is
    searched through it. With ``hnsw.ef_search`` below the rows a hybrid search asks for and iterative scan
    off, the index returns fewer rows than asked, and the search runs again without it, reading the whole
    source: correct, but slow. With ``relaxed_order`` it may return rows out of distance order. The rule
    is the sweep's (``source_index.search_settings_problem``), which builds no index while it fails: so
    ``strict_order``, or iterative scan off with ``hnsw.ef_search`` at least the search's rows. Said as a
    warning, with the statement that fixes it.

    Args:
        env: The stack's settings file.

    Returns:
        The ``vectors`` line; None on a store other than pgvector, with per-source indexes off and none
        on the table, or when the database can't be read (the ``postgres`` line says why).
    """
    try:
        with _service_environment(env):
            from docsgpt.core.settings import Settings

            _forget_shell_settings(env)
            settings = Settings(_env_file=None)
    except Exception:  # noqa: BLE001 - the model check reports settings that do not load
        return None
    try:
        from docsgpt.vectorstore.pgvector import PGVectorStore
        from docsgpt.vectorstore.vector_creator import VectorCreator

        if not issubclass(VectorCreator.store_class(settings.VECTOR_STORE), PGVectorStore):
            return None
    except Exception:  # noqa: BLE001 - the store check reports a store that can't be loaded
        return None
    from docsgpt.core.db_uri import normalize_pgvector_connection_string

    dsn = settings.PGVECTOR_CONNECTION_STRING or (
        normalize_pgvector_connection_string(settings.POSTGRES_URI) if settings.POSTGRES_URI else None
    )
    if not dsn:
        return None
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as connection, connection.cursor() as cursor:
            cursor.execute("select extversion from pg_extension where extname = 'vector'")
            row = cursor.fetchone()
            if not row:
                return None
            version = row[0]
            # Its settings are defined once the extension's library is loaded, as in a search session.
            cursor.execute("select '[1]'::vector")
            cursor.execute(
                "select current_setting('hnsw.ef_search', true), current_setting('hnsw.iterative_scan', true), "
                "current_database(), exists (select 1 from pg_index i join pg_class c on c.oid = i.indexrelid "
                "join pg_am am on am.oid = c.relam where i.indrelid = to_regclass('documents') and am.amname = 'hnsw')"
            )
            ef_search, iterative, database, has_hnsw = cursor.fetchone()
    except Exception:  # noqa: BLE001 - the postgres check reports a database that can't be reached
        return None
    if not has_hnsw and not settings.PGVECTOR_SOURCE_INDEX_MIN_ROWS:
        return None
    from docsgpt.vectorstore.source_index import search_settings_problem

    try:
        ef = int(ef_search)
    except (TypeError, ValueError):
        ef = 40
    iterative = (iterative or "").strip() or "off"
    # The sweep's own rule (it builds no index while there is a problem), so the two never disagree.
    problem = search_settings_problem(ef_search, iterative)
    if problem is None:
        return Check("vectors", "ok", f"pgvector {version}, hnsw.ef_search {ef}, hnsw.iterative_scan {iterative}")
    if not _iterative_scan_known(version):
        problem += f" (pgvector {version} has no iterative scan; 0.8 does)"
        fix = f'ALTER DATABASE "{database}" SET hnsw.ef_search = 200'
    else:
        fix = f'ALTER DATABASE "{database}" SET hnsw.iterative_scan = strict_order'
    return Check("vectors", "warn", f"pgvector {version}: {problem}, so a source with its own HNSW index would "
                                    f"return too few rows (searched again without it, slowly) or rows out of "
                                    f"order; run {fix}")


def _iterative_scan_known(version: str) -> bool:
    """Whether a pgvector version has ``hnsw.iterative_scan`` (0.8 and later)."""
    try:
        major, minor = (int(part) for part in str(version).split(".")[:2])
    except ValueError:
        return False
    return (major, minor) >= (0, 8)


def doctor(args, context: Optional[Context] = None) -> int:
    """Check what DocsGPT needs on this machine, and say what is missing."""
    from docsgpt.core import paths

    if args.dir:
        env_path = stack.stack_dir(args.dir) / ".env"
    else:
        try:
            env_path = paths.env_file()
        except FileNotFoundError as exc:
            raise DeployError(str(exc)) from exc
    env = envfile.read(env_path)
    try:
        default_settings: Optional[Path] = paths.env_file()
    except FileNotFoundError:
        default_settings = None
    # ``docsgpt migrate`` reads the default settings file; one ``--dir`` points elsewhere needs naming.
    other_settings = env_path if args.dir and (
        default_settings is None or env_path.resolve() != default_settings.resolve()
    ) else None
    directory = stack.stack_dir(args.dir)
    docker = _mode(directory) == "docker" and (directory / stack.COMPOSE_FILE).is_file()
    redis_urls = _redis_to_check(args, env)
    checks = [
        Check("settings", "ok" if env_path.is_file() else "warn",
              f"{env_path}" if env_path.is_file() else f"{env_path} does not exist yet; defaults are in use"),
        _for_the_database_checked(
            _check_postgres(args.postgres_uri or env.get("POSTGRES_URI"), env),
            elsewhere=bool(args.postgres_uri) and args.postgres_uri != env.get("POSTGRES_URI"),
            settings_file=other_settings,
        ),
        _check_redis(redis_urls),
        _check_beat(redis_urls.get("broker")),
        _check_provider(env),
        _check_model(env),
        _check_decisions(env, docker),
        _check_analytics(env, redis_urls.get("broker")),
        _check_vector_store(env, docker),
    ]
    baseline = _check_store_baseline(args.postgres_uri or env.get("POSTGRES_URI"), env)
    if baseline is not None:
        checks.append(baseline)
    vector_search = _check_vector_search(env)
    if vector_search is not None:
        checks.append(vector_search)

    # The one command that exists to explain a broken setup must not fall over on one.
    port = _port_number(env["DOCSGPT_PORT"], f"DOCSGPT_PORT in {env_path}") if env.get("DOCSGPT_PORT") \
        else stack.DEFAULT_PORT
    if _port_is_free(port):
        checks.append(Check("port", "ok", f"{port} is free"))
    else:
        checks.append(Check("port", "warn", f"{port} is in use, which is expected if DocsGPT is running"))

    if _mode(directory) == "native":
        services = context.service_manager() if context else native.services_for_platform()
        every = _service_names(directory)
        names = _installed_names(services, every, report=False)
        running = [name for name in names if services.is_running(name)]
        level = "ok" if len(running) == len(names) else "warn"
        detail = f"{len(running)} of {len(names)} running ({', '.join(names)})"
        # A service only a newer version runs is a hint, not a fault: the rest work without it.
        detail += "".join(f"; {native.not_installed(name)}" for name in every if name not in names)
        checks.append(Check("services", level, detail))

    for check in checks:
        print(f"[{MARKS[check.level]}] {check.name:<9} {check.detail}")
    failed = [check for check in checks if check.level == "fail"]
    if failed:
        print(f"\n{len(failed)} problem(s) to fix before DocsGPT will work.", file=sys.stderr)
    return 1 if failed else 0


def _chosen_services(names: tuple[str, ...], wanted: list) -> list:
    """The services the user asked for, given either short names (api) or full ones."""
    if not wanted:
        return list(names)
    chosen = []
    for ask in wanted:
        match = [name for name in names if name == ask or name.removeprefix("docsgpt-").startswith(ask)]
        if not match:
            raise DeployError(f"{ask!r} is not a service of this install; it has {', '.join(names)}.")
        chosen.extend(match)
    return chosen


def restart(args, context: Optional[Context] = None) -> int:
    """Restart the services, changing nothing else."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    if _installed(directory) is None:
        return 1
    if _mode(directory) == "native":
        services = context.service_manager()
        names = _service_names(directory)
        if args.services:
            chosen = _chosen_services(names, list(args.services))
            missing = [name for name in chosen if not services.is_installed(name)]
            if missing:
                raise DeployError(" ".join(native.not_installed(name) for name in missing))
        else:
            chosen = list(_installed_names(services, names))
        for name in reversed(chosen):
            services.stop(name)
        for name in chosen:
            services.start(name)
        print(f"Restarted {', '.join(chosen)}.")
        return 0
    return context.docker.compose(directory, "restart", *args.services, check=False).returncode


def _stack_image(env: Mapping[str, str]) -> str:
    """The image this install runs; the volume tars go through it, so nothing extra is pulled."""
    tag = env.get("DOCSGPT_IMAGE_TAG") or "latest"
    return f"arc53/docsgpt:{tag}{env.get('DOCSGPT_IMAGE_VARIANT', '')}"


def backup(args, context: Optional[Context] = None) -> int:
    """Write a dump of the database and a tar of each data volume into one archive."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    env = _installed(directory)
    if env is None:
        return 1
    if _mode(directory) == "native":
        raise DeployError(
            f"{directory} is a native install: its database and its files are not in Docker volumes, so there is nothing here to archive. Back up the PostgreSQL that POSTGRES_URI points at with pg_dump, and copy the indexes, inputs and vectors folders from the data home."
        )

    out_dir = Path(args.out).expanduser() if args.out else directory / "backups"
    taken_at = datetime.now(timezone.utc)
    target = out_dir / backup_format.archive_name(taken_at)
    image = _stack_image(env)

    try:
        print("Pausing the backend and the worker so the database and the files match ...")
        context.docker.compose(directory, "stop", "backend", "worker")
        _write_backup(args, context, directory, env, target, image, taken_at)
    finally:
        print("Starting the backend and the worker again ...")
        context.docker.compose(directory, "up", "-d", "backend", "worker")

    size = target.stat().st_size / 1_000_000
    print(f"\nBackup written to {target} ({size:.1f} MB)")
    if args.with_settings:
        print("It contains .env, so it holds this install's secrets: keep it somewhere private.")
    else:
        print("Settings are not in it; `docsgpt backup --with-settings` includes .env, secrets and all.")
    print(f"Restore it with: docsgpt restore {target}")
    return 0


def _write_backup(args, context: Context, directory: Path, env, target: Path, image: str, taken_at) -> None:
    """Dump the database and the data volumes into ``target``, with the writers stopped."""
    with tempfile.TemporaryDirectory() as workspace:
        work = Path(workspace)
        dump = work / backup_format.DUMP
        print("Dumping the database ...")
        with dump.open("w", encoding="utf-8") as handle:
            context.docker.compose(
                directory, "exec", "-T", "postgres",
                "pg_dump", "--clean", "--if-exists", "-U", "docsgpt", "-d", "docsgpt",
                stdout=handle,
            )
        volume_tars = {}
        for name in backup_format.DATA_VOLUMES:
            print(f"Archiving the {name} volume ...")
            tar_path = work / f"{name}.tar"
            context.docker.export_volume(f"{PROJECT}_{name}", tar_path, image)
            volume_tars[name] = tar_path
        manifest = {
            "format": backup_format.FORMAT,
            "created_at": taken_at.isoformat(timespec="seconds"),
            "version": context.version,
            "image_tag": env.get("DOCSGPT_IMAGE_TAG", ""),
            "volumes": list(backup_format.DATA_VOLUMES),
            "settings_included": bool(args.with_settings),
        }
        settings = directory / ".env" if args.with_settings else None
        backup_format.write_archive(target, dump=dump, volume_tars=volume_tars, manifest=manifest, settings=settings)


def _restore_data(context: Context, directory: Path, archive: Path, volumes: list, image: str) -> None:
    """Put the archive's volumes and database back, with the stack stopped."""
    with tempfile.TemporaryDirectory() as workspace:
        work = Path(workspace)
        backup_format.extract(archive, work)
        # Read every volume tar through before replacing any of them: a damaged third tar must not
        # be discovered with the first two already swapped in.
        tars = {}
        for name in volumes:
            tar_path = work / backup_format.volume_member(name)
            if not tar_path.is_file():
                raise DeployError(f"{archive} is missing the {name} volume it says it contains")
            backup_format.check_volume_tar(name, tar_path)
            tars[name] = tar_path
        for name, tar_path in tars.items():
            print(f"Restoring the {name} volume ...")
            context.docker.import_volume(f"{PROJECT}_{name}", tar_path, image)

        dump = work / backup_format.DUMP
        if not dump.is_file():
            raise DeployError(f"{archive} is missing its database dump")
        print("Starting the database ...")
        context.docker.compose(directory, "up", "-d", "--wait", "postgres")

        def run(database: str, statements: list) -> None:
            _stack_psql(context, directory, database, statements)

        def load() -> None:
            with dump.open("r", encoding="utf-8") as handle:
                _stack_psql(context, directory, STACK_DATABASE, [], stdin=handle)

        replace_database(run, load, STACK_DATABASE, STACK_DATABASE_OWNER)


STACK_DATABASE = "docsgpt"
STACK_DATABASE_OWNER = "docsgpt"
_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]*$")


def _stack_psql(
    context: Context, directory: Path, database: str, statements: list, stdin: Optional[IO[str]] = None
) -> None:
    """Run ``statements`` (each its own ``-c``, so each its own transaction), or ``stdin``, in the stack's Postgres."""
    command = ["psql", "--quiet", "--set", "ON_ERROR_STOP=on", "-U", STACK_DATABASE_OWNER, "-d", database]
    for statement in statements:
        command += ["-c", statement]
    context.docker.compose(directory, "exec", "-T", "postgres", *command, stdin=stdin)


def replace_database(
    run: Callable[[str, list], None], load: Callable[[], None], database: str, owner: str
) -> None:
    """Load a dump into an empty ``database``, keeping the current one until the load succeeds.

    The dump comes from ``pg_dump --clean --if-exists``, which drops only the objects it knows. Loaded
    over a database a newer DocsGPT migrated, the newer tables stay, and their foreign keys stop the
    older tables from being dropped. So the current database is renamed aside, an empty one takes its
    name, and the dump goes into that. On success the old copy is dropped; on failure it is put back.

    Args:
        run: Runs SQL statements, each on its own, connected to the named database.
        load: Loads the dump into ``database``.
        database: The database to replace.
        owner: The role that owns the new, empty database.

    Raises:
        DeployError: When a copy from an unfinished restore is in the way, or the load fails (after the
            previous database has been put back).
    """
    for name in (database, owner):
        if not _IDENTIFIER.match(name):
            raise ValueError(f"not a plain SQL identifier: {name!r}")
    previous = f"{database}_before_restore"
    # On its own, so refusing here never reaches the undo below, which would drop the live database.
    run("postgres", [
        f"DO $$ BEGIN IF EXISTS (SELECT FROM pg_database WHERE datname = '{previous}') THEN "
        f"RAISE EXCEPTION 'database {previous} is left from a restore that did not finish; "
        f"check it, then drop it or rename it back to {database}'; END IF; END $$"
    ])
    print(
        f"Replacing the {database} database with the backup's, including any tables a newer DocsGPT added "
        f"(the current one is kept as {previous} until the backup has loaded) ..."
    )
    run("postgres", [f"ALTER DATABASE {database} RENAME TO {previous}"])
    try:
        run("postgres", [f"CREATE DATABASE {database} OWNER {owner}"])
        print("Restoring the database ...")
        load()
    except BaseException:
        print("The database did not restore. Putting the previous database back ...", file=sys.stderr)
        try:
            run("postgres", [
                f"DROP DATABASE IF EXISTS {database} WITH (FORCE)",
                f"ALTER DATABASE {previous} RENAME TO {database}",
            ])
        except DeployError:
            print(
                f"Could not put it back: the data is in the database {previous}. Rename it to {database} "
                f"(ALTER DATABASE {previous} RENAME TO {database}) before starting DocsGPT.",
                file=sys.stderr,
            )
        raise
    try:
        run("postgres", [f"DROP DATABASE {previous}"])
    except DeployError:
        print(
            f"The backup is restored, but the previous database is still there as {previous}. "
            f"Drop it once you no longer need it (DROP DATABASE {previous}).",
            file=sys.stderr,
        )


def restore(args, context: Optional[Context] = None) -> int:
    """Put a backup's database and data volumes back over this install."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    if _mode(directory) == "native":
        raise DeployError(
            f"{directory} is a native install: its database and its files are not in Docker volumes, so there is nothing here to archive. Back up the PostgreSQL that POSTGRES_URI points at with pg_dump, and copy the indexes, inputs and vectors folders from the data home. `docsgpt restore` puts back what `docsgpt backup` wrote for a Docker install."
        )
    archive = Path(args.archive).expanduser()
    manifest = backup_format.read_manifest(archive)
    backup_format.check_version(manifest, context.version, args.force)
    # Everything the archive declares is checked here, while DocsGPT is still up.
    volumes = backup_format.validate(archive, manifest)

    env = _installed(directory)
    if env is None:
        return 1

    taken_at = manifest.get("created_at", "an unknown time")
    if not args.yes:
        if not context.interactive:
            raise DeployError("restore needs --yes when there is no terminal to confirm on")
        question = f"Replace the data in {directory} with the backup from {taken_at}? This cannot be undone."
        if not context.prompter.confirm(question, default=False):
            print("Nothing restored.")
            return 1

    image = _stack_image(env)
    try:
        print("Stopping the stack ...")
        context.docker.compose(directory, *_EVERY_PROFILE, "down")
        _restore_data(context, directory, archive, volumes, image)
    except BaseException:
        # The stack is down by now. A corrupt payload inside an otherwise well-formed archive, or a
        # statement psql refuses, must not leave DocsGPT stopped: start it again, then report.
        print("The restore failed. Starting DocsGPT again ...", file=sys.stderr)
        context.docker.compose(directory, "up", "-d", "--remove-orphans", check=False)
        raise

    print("Starting DocsGPT ...")
    context.docker.compose(directory, "up", "-d", "--remove-orphans")
    if not context.wait(stack.health_url(env), args.timeout):
        print("DocsGPT did not answer after the restore. See `docsgpt logs backend`.", file=sys.stderr)
        return 1
    print(f"\nRestored the backup from {taken_at}. DocsGPT is running at {stack.url(env, context.lan_ip())}")
    return 0


def _uninstall_hint(installer: str) -> str:
    return {"uv": "uv tool uninstall docsgpt", "pipx": "pipx uninstall docsgpt"}.get(installer, "pip uninstall docsgpt")


def upgrade(args, context: Optional[Context] = None) -> int:
    """Upgrade the package, then run the new version's ``docsgpt up``."""
    context = context or Context.default(args)
    spec = f"docsgpt=={args.version}" if args.version else "docsgpt"
    installer = context.installer()
    if installer == "uv":
        if context.run(["uv", "tool", "install", "--force", spec]) != 0:
            raise DeployError(f"uv could not install {spec}")
        # The same launcher the service units get: a bare name is not always on PATH to exec.
        return context.exec_up([*_docsgpt_launcher(), "up", "--dir", str(stack.stack_dir(args.dir))])
    command = f"pipx install --force {spec}" if installer == "pipx" else f"pip install -U {spec}"
    print(f"Upgrade the package with `{command}`, then run `docsgpt up` to move the stack to it.", file=sys.stderr)
    return 1


def uninstall(args, context: Optional[Context] = None) -> int:
    """Remove the containers and the stack files; ``--purge`` also deletes settings and data."""
    context = context or Context.default(args)
    directory = stack.stack_dir(args.dir)
    if _installed(directory) is None:
        return 1
    if args.purge:
        what = "containers, settings and data (documents, conversations, the database)"
    else:
        what = "containers (the settings in .env and the data volumes are kept)"
    if not args.yes:
        if not context.interactive:
            raise DeployError("uninstall needs --yes when there is no terminal to confirm on")
        if not context.prompter.confirm(f"Remove the DocsGPT {what} in {directory}?", default=False):
            print("Nothing removed.")
            return 1
    if _mode(directory) == "native":
        services = context.service_manager()
        for name in reversed(_service_names(directory)):
            services.remove(name)
        print(f"Removed the {', '.join(_service_names(directory))} services.")
        if args.purge:
            shutil.rmtree(directory)
            print(f"Removed {directory}. The database and Redis it used are untouched.")
        else:
            (directory / stack.RECORD_FILE).unlink(missing_ok=True)
            print(f"Settings stay in {directory / '.env'}; the database and Redis are untouched.")
        print(f"To remove the docsgpt command too: {_uninstall_hint(context.installer())}")
        return 0

    context.docker.compose(directory, *_EVERY_PROFILE, "down", "--remove-orphans", *(["-v"] if args.purge else []))
    if args.purge:
        shutil.rmtree(directory)
        print(f"Removed DocsGPT and its data from {directory}.")
    else:
        for name in (stack.COMPOSE_FILE, stack.RECORD_FILE):
            (directory / name).unlink(missing_ok=True)
        print(f"Removed the containers. Settings stay in {directory / '.env'} and data in the Docker volumes.")
    print(f"To remove the docsgpt command too: {_uninstall_hint(context.installer())}")
    return 0
