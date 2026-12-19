"""The REST API reference snapshot the docs site renders (docsgpt/api/reference.py)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from docsgpt.api.reference import build_spec, main, reference_page_path, render_spec, snapshot_path
from docsgpt.core.docs_pages import read_last_updated

METHODS = ("get", "put", "post", "delete", "patch", "head", "options")


def _operations(spec):
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method in METHODS:
                yield path, method, operation


@pytest.mark.unit
class TestSnapshot:
    def test_is_the_swagger_document(self):
        spec = build_spec()
        assert spec["swagger"] == "2.0"
        assert spec["info"]["title"] == "DocsGPT API"
        assert "/api/create_agent" in spec["paths"]

    def test_steering_operation_matches_the_http_contract(self):
        """The generated route lists authentication, schemas, and actual statuses."""
        spec = build_spec()
        path = spec["paths"]["/api/messages/{message_id}/steer"]
        operation = path["post"]
        parameters = path.get("parameters", []) + operation.get("parameters", [])
        assert {parameter["in"] for parameter in parameters if parameter["name"] == "message_id"} == {"path"}
        assert any(parameter["in"] == "header" and parameter["name"] == "Authorization" for parameter in parameters)
        assert any(
            parameter["in"] == "body" and parameter["schema"]["$ref"] == "#/definitions/SteeringRequest"
            for parameter in parameters
        )
        assert spec["definitions"]["SteeringRequest"]["required"] == ["instruction"]
        assert operation["x-pat-denied"] is True
        assert set(operation["responses"]) == {"202", "400", "401", "404", "409", "429", "503"}
        assert operation["responses"]["202"]["schema"]["$ref"] == "#/definitions/SteeringAccepted"

    def test_has_no_host_specific_values(self):
        spec = build_spec()
        assert "host" not in spec
        assert spec["basePath"] == "/"

    def test_rendering_is_deterministic(self):
        first = render_spec()
        assert first == render_spec()
        assert first.endswith("\n")
        assert json.loads(first) == build_spec()

    def test_every_operation_says_how_a_token_may_call_it(self):
        missing = [
            f"{method.upper()} {path}"
            for path, method, operation in _operations(build_spec())
            if "x-pat-scopes" not in operation and not operation.get("x-pat-denied")
        ]
        assert not missing

    def test_scoped_operation_names_its_scope(self):
        operation = build_spec()["paths"]["/api/create_agent"]["post"]
        assert operation["x-pat-scopes"] == ["agents:write"]
        assert "x-pat-denied" not in operation

    def test_path_parameters_are_matched_to_the_rule_table(self):
        operation = build_spec()["paths"]["/api/teams/{team_id}"]["get"]
        assert operation["x-pat-scopes"] == ["teams:read"]

    def test_token_management_is_denied(self):
        paths = build_spec()["paths"]
        assert paths["/api/user/tokens"]["get"]["x-pat-denied"] is True
        assert "x-pat-scopes" not in paths["/api/user/tokens"]["get"]
        assert paths["/api/admin/users"]["get"]["x-pat-denied"] is True


@pytest.mark.unit
class TestCli:
    def test_check_fails_on_a_stale_snapshot(self, tmp_path, monkeypatch, capsys):
        stale = tmp_path / "swagger.json"
        stale.write_text("{}\n", encoding="utf-8")
        monkeypatch.setattr("docsgpt.api.reference.snapshot_path", lambda: stale)
        assert main(["--check"]) == 1
        assert "--write" in capsys.readouterr().err

    def test_write_dates_the_reference_page_when_the_snapshot_changes(self, tmp_path, monkeypatch):
        target = tmp_path / "swagger.json"
        target.write_text("{}\n", encoding="utf-8")
        page = tmp_path / "reference.mdx"
        page.write_text("---\ntitle: REST API Reference\nlastUpdated: 2026-01-01\n---\n", encoding="utf-8")
        monkeypatch.setattr("docsgpt.api.reference.snapshot_path", lambda: target)
        monkeypatch.setattr("docsgpt.api.reference.reference_page_path", lambda: page)
        monkeypatch.setattr("docsgpt.api.reference.today", lambda: "2026-12-31")
        assert main(["--write"]) == 0
        assert read_last_updated(page.read_text(encoding="utf-8")) == "2026-12-31"

    def test_write_keeps_the_reference_page_date_when_the_snapshot_is_unchanged(self, tmp_path, monkeypatch):
        target = tmp_path / "swagger.json"
        target.write_text(render_spec(), encoding="utf-8")
        page = tmp_path / "reference.mdx"
        page.write_text("---\ntitle: REST API Reference\nlastUpdated: 2026-01-01\n---\n", encoding="utf-8")
        monkeypatch.setattr("docsgpt.api.reference.snapshot_path", lambda: target)
        monkeypatch.setattr("docsgpt.api.reference.reference_page_path", lambda: page)
        monkeypatch.setattr("docsgpt.api.reference.today", lambda: "2026-12-31")
        assert main(["--write"]) == 0
        assert read_last_updated(page.read_text(encoding="utf-8")) == "2026-01-01"

    def test_write_then_check_passes(self, tmp_path, monkeypatch):
        target = tmp_path / "swagger.json"
        monkeypatch.setattr("docsgpt.api.reference.snapshot_path", lambda: target)
        monkeypatch.setattr("docsgpt.api.reference.reference_page_path", lambda: tmp_path / "missing.mdx")
        assert main(["--write"]) == 0
        assert main(["--check"]) == 0
        assert target.read_text(encoding="utf-8") == render_spec()


@pytest.mark.unit
class TestPaths:
    def test_snapshot_and_page_live_in_the_docs_tree(self, tmp_path):
        assert snapshot_path(tmp_path) == tmp_path / "docs" / "data" / "swagger.json"
        assert reference_page_path(tmp_path) == tmp_path / "docs" / "content" / "API" / "reference.mdx"

    def test_the_default_root_is_the_checkout(self):
        root = Path(__file__).resolve().parents[2]
        assert snapshot_path() == root / "docs" / "data" / "swagger.json"
        assert reference_page_path() == root / "docs" / "content" / "API" / "reference.mdx"
