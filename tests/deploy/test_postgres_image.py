"""The Postgres image every bundled stack runs: our own postgres:16-alpine build with pgvector.

Read as files, so no Docker is needed. The Compose files, the Kubernetes manifests and the publishing
workflow must agree on one tag, and that tag must name the pgvector version the Dockerfile builds.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterator

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOYMENT = REPO_ROOT / "deployment"
DOCKERFILE = DEPLOYMENT / "postgres" / "Dockerfile"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "postgres-image.yml"
COMPOSE_FILES = [
    DEPLOYMENT / name
    for name in (
        "docker-compose.yaml",
        "docker-compose-hub.yaml",
        "docker-compose-standalone.yaml",
        "docker-compose-dev.yaml",
    )
]
K8S_FILES = [
    DEPLOYMENT / "k8s" / "deployments" / "postgres-deploy.yaml",
    DEPLOYMENT / "k8s" / "jobs" / "postgres-init-job.yaml",
]


def _pgvector_version() -> str:
    match = re.search(r"^ARG PGVECTOR_VERSION=(\S+)$", DOCKERFILE.read_text(), re.MULTILINE)
    assert match, "the Dockerfile pins PGVECTOR_VERSION"
    return match.group(1)


def _image() -> str:
    return f"arc53/docsgpt-postgres:16-{_pgvector_version()}"


def _containers(doc: dict[str, Any]) -> Iterator[dict[str, Any]]:
    spec = doc.get("spec", {}).get("template", {}).get("spec", {})
    yield from spec.get("initContainers", [])
    yield from spec.get("containers", [])


@pytest.mark.unit
class TestPostgresImage:
    def test_the_dockerfile_builds_pgvector_on_alpine_without_jit_or_native_cpu_flags(self):
        text = DOCKERFILE.read_text()
        assert re.search(r"^FROM postgres:16-alpine$", text, re.MULTILINE)
        assert "with_llvm=no" in text and 'OPTFLAGS=""' in text
        assert "apk upgrade" in text
        assert "apk del" in text, "the toolchain must not stay in the image"
        assert re.search(r"^ARG PGVECTOR_COMMIT=[0-9a-f]{40}$", text, re.MULTILINE)

    def test_the_workflow_publishes_the_version_the_dockerfile_builds(self):
        env = yaml.safe_load(WORKFLOW.read_text())["env"]
        assert env["POSTGRES_MAJOR"] == "16"
        assert env["PGVECTOR_VERSION"] == _pgvector_version()

    @pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda path: path.name)
    def test_every_compose_file_runs_it(self, path):
        postgres = yaml.safe_load(path.read_text())["services"]["postgres"]
        assert postgres["image"] == _image()

    def test_the_dev_compose_file_builds_it_when_the_tag_cannot_be_pulled(self):
        """A checkout can start its database before the tag is published, or offline."""
        path = DEPLOYMENT / "docker-compose-dev.yaml"
        build = yaml.safe_load(path.read_text())["services"]["postgres"]["build"]
        assert (path.parent / build["context"]).resolve() == DOCKERFILE.parent

    @pytest.mark.parametrize("path", K8S_FILES, ids=lambda path: path.name)
    def test_every_postgres_container_in_the_manifests_runs_it(self, path):
        images = [
            container["image"]
            for doc in yaml.safe_load_all(path.read_text())
            if doc
            for container in _containers(doc)
            if "docsgpt-postgres" in container["image"] or "pgvector" in container["image"]
            or container["image"].startswith("postgres:")
        ]
        assert images and set(images) == {_image()}

    @pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda path: path.name)
    def test_no_compose_file_chooses_the_vector_store(self, path):
        """An install whose .env never set VECTOR_STORE runs FAISS (the code default) and must keep it.

        New installs get pgvector from the .env their installer writes, never from a Compose default,
        which an upgrade would pull in under an existing FAISS index.
        """
        for name, service in yaml.safe_load(path.read_text())["services"].items():
            for entry in service.get("environment") or []:
                assert not entry.startswith("VECTOR_STORE"), (path.name, name, entry)
