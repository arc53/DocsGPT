"""Static checks on the Kubernetes manifests under ``deployment/k8s``.

No cluster is needed: these read the YAML the way ``kubectl apply -k`` would
and pin the properties the guide relies on, so a manifest edit that makes the
stack public, unmigrated or unable to share uploads fails here first.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Iterator

import pytest
import yaml

from docsgpt.version import __version__

REPO_ROOT = Path(__file__).resolve().parents[1]
K8S = REPO_ROOT / "deployment" / "k8s"
DECIDER = K8S / "optional-decider"
DECIDER_URL = "http://docsgpt-decider-service:7095"


def _documents(path: Path) -> list[dict[str, Any]]:
    """Every non-empty YAML document in ``path``.

    Args:
        path: A manifest file.

    Returns:
        The parsed documents, skipping empty ones.
    """
    return [doc for doc in yaml.safe_load_all(path.read_text()) if doc]


def _kustomization() -> dict[str, Any]:
    """The default kustomization."""
    return yaml.safe_load((K8S / "kustomization.yaml").read_text())


def _default_resources() -> list[dict[str, Any]]:
    """Every object ``kubectl apply -k deployment/k8s/`` creates."""
    docs: list[dict[str, Any]] = []
    for resource in _kustomization()["resources"]:
        docs.extend(_documents(K8S / resource))
    return docs


def _by_kind(kind: str) -> list[dict[str, Any]]:
    """The default resources of one kind."""
    return [doc for doc in _default_resources() if doc["kind"] == kind]


def _named(kind: str, name: str) -> dict[str, Any]:
    """The default resource of ``kind`` called ``name``."""
    matches = [doc for doc in _by_kind(kind) if doc["metadata"]["name"] == name]
    assert matches, f"no {kind} named {name} in the default kustomization"
    return matches[0]


def _pod_spec(obj: dict[str, Any]) -> dict[str, Any]:
    """The pod spec of a Deployment or Job."""
    return obj["spec"]["template"]["spec"]


def _containers(obj: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Every container and init container of a Deployment or Job."""
    spec = _pod_spec(obj)
    yield from spec.get("initContainers", [])
    yield from spec["containers"]


def _secret_data() -> dict[str, str]:
    """The default ``docsgpt-secrets`` values as plain strings."""
    secret = _named("Secret", "docsgpt-secrets")
    assert "data" not in secret, "use stringData so operators edit plain values, not base64"
    return secret["stringData"]


def _main_container(name: str) -> dict[str, Any]:
    """The container named like its Deployment."""
    deployment = _named("Deployment", name)
    return next(c for c in _pod_spec(deployment)["containers"] if c["name"] == name)


def test_kustomization_resources_exist() -> None:
    for resource in _kustomization()["resources"]:
        assert (K8S / resource).is_file(), resource


def test_nothing_is_published_outside_the_cluster() -> None:
    for service in _by_kind("Service"):
        assert service["spec"].get("type", "ClusterIP") == "ClusterIP", service["metadata"]["name"]


def test_api_serves_the_ui_so_there_is_no_frontend_deployment() -> None:
    names = {doc["metadata"]["name"] for doc in _default_resources()}
    assert "docsgpt-frontend" not in names
    assert "docsgpt-frontend-service" not in names


def test_opt_in_manifests_stay_out_of_the_default_stack() -> None:
    resources = " ".join(_kustomization()["resources"])
    assert "sandbox" not in resources
    assert "qdrant" not in resources
    assert "ingress" not in resources
    assert "decider" not in resources and "components" not in _kustomization()
    assert "#   - optional-decider" in (K8S / "kustomization.yaml").read_text(), "one line to uncomment"


def test_secret_ships_no_usable_credentials() -> None:
    data = _secret_data()
    for key in (
        "INTERNAL_KEY",
        "JWT_SECRET_KEY",
        "ENCRYPTION_SECRET_KEY",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
        "POSTGRES_PASSWORD",
    ):
        assert data.get(key, "").startswith("REPLACE_ME"), key
    assert "REPLACE_ME" in data["POSTGRES_URI"]


@pytest.mark.parametrize("password,code", [("REPLACE_ME", 1), ("", 1), (None, 1), ("f" * 48, 0)])
def test_postgres_never_initializes_with_the_placeholder_password(password: str | None, code: int) -> None:
    init = {c["name"]: c for c in _pod_spec(_named("Deployment", "postgres"))["initContainers"]}
    check = init["check-password"]
    assert check["env"][0]["valueFrom"]["secretKeyRef"] == {"name": "docsgpt-secrets", "key": "POSTGRES_PASSWORD"}
    env = {"PATH": "/usr/bin:/bin"}
    if password is not None:
        env["POSTGRES_PASSWORD"] = password
    result = subprocess.run(check["command"], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == code, result.stderr


def test_postgres_reads_its_password_from_the_secret() -> None:
    env = {e["name"]: e for e in _main_container("postgres")["env"]}
    ref = env["POSTGRES_PASSWORD"]["valueFrom"]["secretKeyRef"]
    assert ref == {"name": "docsgpt-secrets", "key": "POSTGRES_PASSWORD"}


def test_secret_documents_the_public_url() -> None:
    text = (K8S / "docsgpt-secrets.yaml").read_text()
    assert re.search(r"^\s*# API_URL: https://", text, re.MULTILINE)


def test_secret_points_every_redis_client_at_the_redis_service() -> None:
    data = _secret_data()
    for key in ("CELERY_BROKER_URL", "CELERY_RESULT_BACKEND", "CACHE_REDIS_URL"):
        assert data[key].startswith("redis://redis-service:6379/"), key
    assert "QDRANT_URL" not in data
    assert "QDRANT_PORT" not in data


def test_uploads_and_vectors_are_shared_between_pods() -> None:
    data = _secret_data()
    assert data["STORAGE_TYPE"] == "s3"
    assert data["VECTOR_STORE"] == "pgvector"


def test_postgres_image_has_pgvector() -> None:
    """Our postgres:16-alpine build with pgvector (deployment/postgres), not the Debian upstream image."""
    image = _main_container("postgres")["image"]
    assert image.startswith("arc53/docsgpt-postgres:16-"), image


def test_postgres_never_runs_two_servers_on_one_volume() -> None:
    assert _named("Deployment", "postgres")["spec"]["strategy"] == {"type": "Recreate"}


_APP_PODS = (("Job", "postgres-init"), ("Deployment", "docsgpt-api"), ("Deployment", "docsgpt-worker"))

_GOOD_ENV = {
    "PATH": "/usr/bin:/bin",
    "INTERNAL_KEY": "a" * 64,
    "JWT_SECRET_KEY": "b" * 64,
    "ENCRYPTION_SECRET_KEY": "c" * 64,
    "POSTGRES_PASSWORD": "d" * 48,
    "POSTGRES_URI": "postgresql://docsgpt:" + "d" * 48 + "@postgres:5432/docsgpt",
    "STORAGE_TYPE": "s3",
    "S3_BUCKET_NAME": "bucket",
    "S3_ACCESS_KEY_ID": "key",
    "S3_SECRET_ACCESS_KEY": "secret",
}


def _check_secrets_command(kind: str, name: str) -> list[str]:
    """The ``check-secrets`` init container command of one DocsGPT pod."""
    init = {c["name"]: c for c in _pod_spec(_named(kind, name)).get("initContainers", [])}
    assert "check-secrets" in init, name
    return init["check-secrets"]["command"]


def _run_check(env: dict[str, str]) -> subprocess.CompletedProcess:
    """Run the check-secrets script under ``env``."""
    return subprocess.run(
        _check_secrets_command("Job", "postgres-init"), env=env, capture_output=True, text=True, check=False
    )


def test_every_app_pod_runs_the_same_secret_check() -> None:
    commands = [_check_secrets_command(kind, name) for kind, name in _APP_PODS]
    assert all(command == commands[0] for command in commands)


def test_secret_check_passes_a_filled_in_secret() -> None:
    result = _run_check(_GOOD_ENV)
    assert result.returncode == 0, result.stderr


def test_secret_check_passes_without_static_s3_keys() -> None:
    env = {k: v for k, v in _GOOD_ENV.items() if not k.startswith("S3_ACCESS") and not k.startswith("S3_SECRET")}
    assert _run_check(env).returncode == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"INTERNAL_KEY": "REPLACE_ME"},
        {"LLM_NAME": "REPLACE_ME"},
        {"API_KEY": "sk-REPLACE_ME"},
        {"POSTGRES_URI": "postgresql://docsgpt:REPLACE_ME@postgres:5432/docsgpt"},
        {"JWT_SECRET_KEY": ""},
        {"ENCRYPTION_SECRET_KEY": None},
        {"S3_BUCKET_NAME": ""},
        {"S3_BUCKET_NAME": None},
        {"STORAGE_TYPE": "S3", "S3_BUCKET_NAME": None},
        {"POSTGRES_PASSWORD": "e" * 48},
    ],
)
def test_secret_check_refuses(changes: dict[str, str | None]) -> None:
    env = dict(_GOOD_ENV)
    for key, value in changes.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    result = _run_check(env)
    assert result.returncode == 1
    assert "docsgpt-secrets" in result.stderr


def test_secret_check_allows_an_external_database() -> None:
    env = dict(_GOOD_ENV, POSTGRES_URI="postgresql://app:other@db.example.com:5432/docsgpt")
    env.pop("POSTGRES_PASSWORD")
    assert _run_check(env).returncode == 0


def test_secret_check_skips_the_bucket_for_local_storage() -> None:
    env = dict(_GOOD_ENV, STORAGE_TYPE="local")
    env.pop("S3_BUCKET_NAME")
    assert _run_check(env).returncode == 0


def test_init_containers_have_resources() -> None:
    for obj in _by_kind("Deployment") + _by_kind("Job"):
        for container in _pod_spec(obj).get("initContainers", []):
            resources = container.get("resources", {})
            assert resources.get("requests") and resources.get("limits"), container["name"]


def test_migration_job_runs_the_packaged_migrate_command() -> None:
    job = _named("Job", "postgres-init")
    container = next(c for c in _pod_spec(job)["containers"] if c["name"] == "postgres-init")
    assert container["command"] == ["python", "-m", "docsgpt", "migrate", "--no-create"]


@pytest.mark.parametrize("name", ["docsgpt-api", "docsgpt-worker"])
def test_app_pods_wait_for_the_schema_their_image_needs(name: str) -> None:
    init = {c["name"]: c for c in _pod_spec(_named("Deployment", name))["initContainers"]}
    waiter = init["wait-for-migrations"]
    assert waiter["image"] == _main_container(name)["image"]
    script = " ".join(waiter["command"])
    assert "get_current_head" in script and "get_current_revision" in script


@pytest.mark.parametrize("name", ["docsgpt-api", "docsgpt-worker"])
def test_schema_wait_retries_a_database_url_it_cannot_parse(name: str, tmp_path: Path) -> None:
    init = {c["name"]: c for c in _pod_spec(_named("Deployment", name))["initContainers"]}
    script = init["wait-for-migrations"]["command"][-1]
    env_file = tmp_path / ".env"
    env_file.write_text("")
    env = {"PATH": "/usr/bin:/bin", "POSTGRES_URI": "not a uri", "DOCSGPT_ENV_FILE": str(env_file)}
    # Skip the 5 s pause between checks so the test can watch the retry itself.
    no_pause = "import time\ntime.sleep = lambda seconds: print('slept %s' % seconds, flush=True)\n"
    waiter = subprocess.Popen(
        [sys.executable, "-u", "-c", no_pause + script],
        env=env,
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    give_up = threading.Timer(60, waiter.kill)
    give_up.start()
    try:
        output = ""
        while output.count("Waiting for") < 2:
            line = waiter.stdout.readline()
            if not line:
                break
            output += line
        assert "unreachable (ArgumentError)" in output
        # A second report means it slept and checked again rather than exiting.
        assert output.count("Waiting for") == 2, output
        assert "slept 5" in output
    finally:
        give_up.cancel()
        waiter.kill()
        waiter.wait()


def test_worker_runs_the_beat_scheduler() -> None:
    command = _main_container("docsgpt-worker")["command"]
    assert "-B" in command
    queues = command[command.index("-Q") + 1].split(",")
    assert "embeddings" in queues and "analytics" in queues


def test_worker_reaches_the_api_inside_the_cluster() -> None:
    env = {e["name"]: e.get("value") for e in _main_container("docsgpt-worker")["env"]}
    assert env["WORKER_API_URL"] == "http://docsgpt-api-service"


@pytest.mark.parametrize("name", ["docsgpt-api", "docsgpt-worker"])
def test_app_pods_preserve_the_public_api_url_from_the_secret(name: str) -> None:
    container = _main_container(name)
    assert {"secretRef": {"name": "docsgpt-secrets"}} in container["envFrom"]
    # Explicit env entries override envFrom. Publishing the app must keep the
    # browser-facing address on the worker too, where OAuth callbacks are built.
    secret = dict(_secret_data(), API_URL="https://docs.example.com")
    env = dict(secret)
    env.update({e["name"]: e.get("value") for e in container["env"]})
    assert env["API_URL"] == "https://docs.example.com"


def test_images_are_pinned() -> None:
    for obj in _by_kind("Deployment") + _by_kind("Job"):
        for container in _containers(obj):
            image = container["image"]
            assert re.search(r":[^/]+$", image), f"{image} has no tag"
            assert not image.endswith(":latest"), image


def test_docsgpt_image_matches_the_release_version() -> None:
    for obj in _by_kind("Deployment") + _by_kind("Job"):
        for container in _containers(obj):
            if container["image"].startswith("arc53/docsgpt:"):
                assert container["image"] == f"arc53/docsgpt:{__version__}", container["name"]


def test_sandbox_image_matches_the_release_version() -> None:
    sandbox = next(d for d in _documents(K8S / "deployments" / "sandbox-deploy.yaml") if d["kind"] == "Deployment")
    assert _pod_spec(sandbox)["containers"][0]["image"] == f"arc53/docsgpt-sandbox:{__version__}"


@pytest.mark.parametrize(
    "path",
    [
        "deployments/sandbox-deploy.yaml",
        "deployments/qdrant-deploy.yaml",
        "optional-mongo/deployments/mongo-deploy.yaml",
        "optional-decider/decider-deploy.yaml",
    ],
)
def test_opt_in_images_are_pinned(path: str) -> None:
    for obj in _documents(K8S / path):
        if obj["kind"] != "Deployment":
            continue
        for container in _containers(obj):
            assert not container["image"].endswith(":latest"), container["image"]
            assert re.search(r":[^/]+$", container["image"]), container["image"]


def test_sandbox_header_does_not_claim_the_kernel_is_preset() -> None:
    assert "already set in docsgpt-deploy.yaml" not in (K8S / "deployments" / "sandbox-deploy.yaml").read_text()


def test_ingress_example_targets_the_api_service() -> None:
    docs = _documents(K8S / "ingress-example.yaml")
    ingress = next(doc for doc in docs if doc["kind"] == "Ingress")
    backend = ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
    assert backend["name"] == "docsgpt-api-service"
    assert ingress["spec"]["tls"], "the example must terminate TLS"


def _decision_key_from_the_secret(container: dict[str, Any]) -> bool:
    env = {e["name"]: e for e in container.get("env", [])}
    ref = env.get("DECISION_KEY", {}).get("valueFrom", {}).get("secretKeyRef")
    return ref == {"name": "docsgpt-secrets", "key": "INTERNAL_KEY"}


def _component() -> dict[str, Any]:
    """The optional-decider kustomize component."""
    return yaml.safe_load((DECIDER / "kustomization.yaml").read_text())


def _decider_named(kind: str, name: str) -> dict[str, Any]:
    """The component's resource of ``kind`` called ``name``."""
    docs = [doc for resource in _component()["resources"] for doc in _documents(DECIDER / resource)]
    return next(doc for doc in docs if doc["kind"] == kind and doc["metadata"]["name"] == name)


def test_the_decider_is_a_component() -> None:
    component = _component()
    assert component["kind"] == "Component"
    for resource in component["resources"]:
        assert (DECIDER / resource).is_file(), resource


def test_the_decider_serves_the_model_from_its_own_volume() -> None:
    deployment = _decider_named("Deployment", "docsgpt-decider")
    decider = _pod_spec(deployment)["containers"][0]
    assert decider["image"] == f"arc53/docsgpt:{__version__}"
    assert decider["command"] == ["python", "-m", "docsgpt", "decide-server", "--host", "0.0.0.0", "--port", "7095",
                                  "--device", "cpu"]
    assert decider["readinessProbe"]["httpGet"] == {"path": "/health", "port": 7095}
    assert decider["resources"]["limits"]["memory"] == "2Gi"
    assert {"secretRef": {"name": "docsgpt-secrets"}} in decider["envFrom"]
    assert _decision_key_from_the_secret(decider)
    spec = _pod_spec(deployment)
    assert spec["securityContext"]["fsGroup"] == 999
    (volume,) = spec["volumes"]
    assert volume["persistentVolumeClaim"]["claimName"] == "docsgpt-decision-models"
    assert decider["volumeMounts"] == [{"name": volume["name"], "mountPath": "/app/models/decision"}]
    claim = _decider_named("PersistentVolumeClaim", "docsgpt-decision-models")
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}


def test_the_decider_service_targets_it() -> None:
    service = _decider_named("Service", "docsgpt-decider-service")
    assert service["spec"].get("type", "ClusterIP") == "ClusterIP"
    assert service["spec"]["selector"] == {"app": "docsgpt-decider"}
    assert service["spec"]["ports"][0]["port"] == service["spec"]["ports"][0]["targetPort"] == 7095


def test_the_component_points_the_api_and_the_worker_at_it() -> None:
    patched = {}
    for entry in _component()["patches"]:
        patch = yaml.safe_load(entry["patch"])
        (container,) = _pod_spec(patch)["containers"]
        assert container["name"] == patch["metadata"]["name"], "merged into the main container by name"
        patched[container["name"]] = {e["name"]: e.get("value") for e in container["env"]}
        assert _decision_key_from_the_secret(container), "the key the decider expects"
    assert patched == {name: {"DECISION_BASE_URL": DECIDER_URL, "DECISION_KEY": None}
                       for name in ("docsgpt-api", "docsgpt-worker")}


def test_the_image_user_id_is_the_fs_group() -> None:
    dockerfile = (REPO_ROOT / "docsgpt" / "Dockerfile").read_text()
    assert "groupadd -r -g 999 appuser" in dockerfile and "useradd -r -u 999 -g appuser" in dockerfile


@pytest.mark.parametrize("name, size", [("docsgpt-api", "1Gi"), ("docsgpt-worker", "64Mi")])
def test_by_default_the_api_holds_the_model_and_the_worker_only_its_tokenizer(name: str, size: str) -> None:
    container = _main_container(name)
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert "DECISION_BASE_URL" not in env and "DECISION_BASE_URL" not in _secret_data()
    assert "DECISION_KEY" not in env, "INTERNAL_KEY must not reach a server set in docsgpt-secrets"
    volumes = {v["name"]: v for v in _pod_spec(_named("Deployment", name))["volumes"]}
    (mount,) = [m for m in container["volumeMounts"] if m["mountPath"] == "/app/models/decision"]
    assert volumes[mount["name"]]["emptyDir"]["sizeLimit"] == size
    assert container["resources"]["limits"]["memory"] == "4Gi", "room for the API's model (~1 GB)"
    assert container.get("readinessProbe", {}).get("httpGet", {}).get("path") in (None, "/api/health")


@pytest.mark.skipif(shutil.which("kubectl") is None, reason="needs kubectl (no cluster)")
def test_uncommenting_the_component_adds_the_decider(tmp_path: Path) -> None:
    tree = tmp_path / "k8s"
    shutil.copytree(K8S, tree)
    kustomization = tree / "kustomization.yaml"
    text = kustomization.read_text().replace("# components:\n#   - optional-decider", "components:\n  - optional-decider")
    kustomization.write_text(text)
    built = subprocess.run(["kubectl", "kustomize", str(tree)], capture_output=True, text=True, timeout=60)
    assert built.returncode == 0, built.stderr
    docs = [doc for doc in yaml.safe_load_all(built.stdout) if doc]
    names = {(doc["kind"], doc["metadata"]["name"]) for doc in docs}
    assert {("Deployment", "docsgpt-decider"), ("Service", "docsgpt-decider-service")} <= names
    for doc in docs:
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] in ("docsgpt-api", "docsgpt-worker"):
            (container,) = _pod_spec(doc)["containers"]
            env = {e["name"]: e for e in container["env"]}
            assert env["DECISION_BASE_URL"]["value"] == DECIDER_URL
            assert _decision_key_from_the_secret(container)
