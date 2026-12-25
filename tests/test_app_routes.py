"""Tests for docsgpt/app.py route handlers."""

import json
from unittest.mock import patch

import pytest
from flask.testing import FlaskClient


@pytest.fixture
def app():
    """Import the Flask app with auth mocked to avoid JWT setup issues."""
    with patch("docsgpt.app.handle_auth", return_value={"sub": "test_user"}):
        from docsgpt.app import app as flask_app
        flask_app.config["TESTING"] = True
        yield flask_app


@pytest.fixture
def client(app):
    return app.test_client()


class TestHomeRoute:

    @pytest.mark.unit
    def test_root_redirects_to_the_swagger_ui(self, client):
        """On the bare API, root sends the caller to the Swagger UI."""
        response = client.get("/")
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/api/docs")


class TestSwaggerDocs:

    @pytest.mark.unit
    def test_swagger_ui_lives_under_the_api_prefix(self, client):
        response = client.get("/api/docs")
        assert response.status_code == 200
        assert "text/html" in response.headers["Content-Type"]
        assert b"swagger.json" in response.data

    @pytest.mark.unit
    def test_spec_stays_at_swagger_json(self, client):
        response = client.get("/swagger.json")
        assert response.status_code == 200
        assert json.loads(response.data)["info"]["title"] == "DocsGPT API"

    @pytest.mark.unit
    def test_swagger_ui_survives_the_bundled_web_ui(self, app, tmp_path):
        """With the web UI served at /, the Swagger UI is still reachable."""
        from a2wsgi import WSGIMiddleware
        from starlette.testclient import TestClient

        from docsgpt.ui import StaticUI

        (tmp_path / "index.html").write_text("<html><body>web ui</body></html>")
        wrapped = StaticUI.wrap(WSGIMiddleware(app), app.url_map, static_dir=tmp_path)
        assert isinstance(wrapped, StaticUI)
        with TestClient(wrapped) as ui_client:
            assert "web ui" in ui_client.get("/").text
            docs = ui_client.get("/api/docs")
            assert docs.status_code == 200
            assert "swagger.json" in docs.text and "web ui" not in docs.text
            assert ui_client.get("/swagger.json").status_code == 200


class TestHealthRoute:

    @pytest.mark.unit
    def test_returns_ok(self, client):
        response = client.get("/api/health")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["status"] == "ok"


class TestConfigRoute:

    @pytest.mark.unit
    def test_returns_auth_config(self, client):
        # Pin AUTH_TYPE so the assertion doesn't depend on the dev .env.
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            response = client.get("/api/config")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert "auth_type" in data
        assert "requires_auth" in data
        assert "oidc" not in data

    @pytest.mark.unit
    def test_exposes_the_website_page_limits(self, client):
        # The Website form shows the default and the admin's cap.
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.WEB_DEFAULT_PAGES = 120
            mock_settings.WEB_MAX_PAGES = 800
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["web_default_pages"] == 120
        assert data["web_max_pages"] == 800

    @pytest.mark.unit
    def test_workflow_file_override_does_not_raise_the_execution_limit(
        self, client: FlaskClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The builder gets the actual file allowance and the fixed visit limit separately."""
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "AGENT_IMPORT_MAX_WORKFLOW_NODES", 200)
        data = client.get("/api/config").get_json()
        assert data["workflow_max_visits"] == 50
        assert data["agent_import_max_workflow_nodes"] == 200

    @pytest.mark.unit
    def test_exposes_the_upload_file_cap(self, client):
        # The upload dialog refuses a file over the cap the server enforces.
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.UPLOAD_MAX_FILE_BYTES = 20 * 1024 * 1024
            mock_settings.UPLOAD_MAX_REQUEST_BYTES = 256 * 1024 * 1024
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["upload_max_file_bytes"] == 20 * 1024 * 1024

    @pytest.mark.unit
    def test_upload_file_cap_never_passes_the_request_cap(self, client):
        # Every file goes in one request, with its form fields and multipart
        # framing, so no file can be larger than the request cap less that
        # allowance, whatever UPLOAD_MAX_FILE_BYTES says.
        from docsgpt.app import UPLOAD_FORM_ALLOWANCE_BYTES

        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.UPLOAD_MAX_FILE_BYTES = 500 * 1024 * 1024
            mock_settings.UPLOAD_MAX_REQUEST_BYTES = 256 * 1024 * 1024
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["upload_max_file_bytes"] == 256 * 1024 * 1024 - UPLOAD_FORM_ALLOWANCE_BYTES

    @pytest.mark.unit
    def test_a_file_at_the_reported_cap_fits_a_request_at_the_same_cap(self, client):
        # A file cap equal to the request cap would let a file at the cap
        # overrun the request by its multipart framing and get a 413.
        mb = 1024 * 1024
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.STT_MAX_FILE_SIZE_MB = 0
            mock_settings.UPLOAD_MAX_FILE_BYTES = 30 * mb
            mock_settings.UPLOAD_MAX_REQUEST_BYTES = 30 * mb
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert 0 < data["upload_max_file_bytes"] < 30 * mb
        assert 0 < data["upload_max_audio_bytes"] <= data["upload_max_file_bytes"]

    @pytest.mark.unit
    def test_a_request_cap_under_the_allowance_still_reports_a_cap(self, client):
        # The cap is never zero or negative, which the dialog reads as "no cap sent".
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.STT_MAX_FILE_SIZE_MB = 0
            mock_settings.UPLOAD_MAX_FILE_BYTES = 1024
            mock_settings.UPLOAD_MAX_REQUEST_BYTES = 1024
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["upload_max_file_bytes"] == 1
        assert data["upload_max_audio_bytes"] == 1

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("stt_mb", "file_mb", "expected_mb"),
        [
            # The transcription cap, under the file cap.
            (50, 100, 50),
            # The file cap still bounds an audio file.
            (200, 100, 100),
            # STT_MAX_FILE_SIZE_MB at 0 turns the audio cap off.
            (0, 100, 100),
        ],
    )
    def test_exposes_the_upload_audio_cap(self, client, stt_mb, file_mb, expected_mb):
        # The server refuses the whole upload over one audio file past
        # STT_MAX_FILE_SIZE_MB, so the dialog turns that file away first.
        mb = 1024 * 1024
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.STT_MAX_FILE_SIZE_MB = stt_mb
            mock_settings.UPLOAD_MAX_FILE_BYTES = file_mb * mb
            mock_settings.UPLOAD_MAX_REQUEST_BYTES = 256 * mb
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["upload_max_audio_bytes"] == expected_mb * mb

    @pytest.mark.unit
    def test_exposes_graphrag_available(self, client):
        with patch("docsgpt.app.settings") as mock_settings, patch(
            "docsgpt.graphrag.graphrag_available", return_value=True
        ):
            mock_settings.AUTH_TYPE = None
            response = client.get("/api/config")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["graphrag_available"] is True

    @pytest.mark.unit
    @pytest.mark.parametrize("enabled, free, mode", [
        (False, True, "off"), (False, False, "off"), (True, True, "free"), (True, False, "paid"),
    ])
    def test_says_what_ocr_a_source_can_switch(self, client, enabled, free, mode):
        """off: nothing to switch; free: a local engine; paid: its pages are billed to the user's usage."""
        with patch("docsgpt.app.settings") as mock_settings, patch(
            "docsgpt.core.ocr_models.ocr_is_free", return_value=free
        ):
            mock_settings.AUTH_TYPE = None
            mock_settings.OCR_ENABLED = enabled
            response = client.get("/api/config")
        assert json.loads(response.data)["source_ocr"] == mode

    @pytest.mark.unit
    def test_an_engine_that_cannot_be_resolved_is_not_called_free(self, client):
        with patch("docsgpt.app.settings") as mock_settings, patch(
            "docsgpt.core.ocr_models.ocr_is_free", side_effect=RuntimeError("no such engine")
        ):
            mock_settings.AUTH_TYPE = None
            mock_settings.OCR_ENABLED = True
            response = client.get("/api/config")
        assert json.loads(response.data)["source_ocr"] == "paid"

    @pytest.mark.unit
    def test_graphrag_unavailable_when_flag_off(self, client):
        with patch("docsgpt.app.settings") as mock_settings, patch(
            "docsgpt.graphrag.graphrag_available", return_value=False
        ):
            mock_settings.AUTH_TYPE = None
            response = client.get("/api/config")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["graphrag_available"] is False

    @pytest.mark.unit
    def test_hybrid_available_when_pgvector(self, client):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.VECTOR_STORE = "pgvector"
            response = client.get("/api/config")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["hybrid_available"] is True

    @pytest.mark.unit
    def test_hybrid_unavailable_when_not_pgvector(self, client):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.VECTOR_STORE = "faiss"
            response = client.get("/api/config")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["hybrid_available"] is False

    @pytest.mark.unit
    @pytest.mark.parametrize("store, tier, capabilities", [
        ("pgvector", "full", [
            "filtered_search", "graphrag", "keyed_lookup", "keyword_search", "lexical_index", "metadata_rewrite",
            "ops_tooling", "score_threshold", "stable_chunk_ids", "staged_rebuild",
        ]),
        ("faiss", "standard", [
            "filtered_search", "keyed_lookup", "metadata_rewrite", "ops_tooling", "stable_chunk_ids", "staged_rebuild",
        ]),
        ("elasticsearch", "basic", []),
    ])
    def test_says_which_vector_store_and_what_it_can_do(self, client, store, tier, capabilities):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.VECTOR_STORE = store
            response = client.get("/api/config")
        assert json.loads(response.data)["vector_store"] == {
            "name": store, "tier": tier, "capabilities": capabilities,
        }

    @pytest.mark.unit
    def test_hybrid_follows_keyword_search(self, client):
        with patch("docsgpt.app.settings") as mock_settings, patch(
            "docsgpt.vectorstore.vector_creator.VectorCreator.capabilities",
            return_value=frozenset({"keyword_search"}),
        ):
            mock_settings.AUTH_TYPE = None
            mock_settings.VECTOR_STORE = "qdrant"
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["hybrid_available"] is True
        assert data["vector_store"]["capabilities"] == ["keyword_search"]

    @pytest.mark.unit
    def test_speech_features_available_by_default(self, client):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.TTS_PROVIDER = "google_tts"
            mock_settings.STT_PROVIDER = "openai"
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["tts_available"] is True
        assert data["stt_available"] is True

    @pytest.mark.unit
    def test_speech_features_unavailable_when_disabled(self, client):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.TTS_PROVIDER = "none"
            mock_settings.STT_PROVIDER = "none"
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["tts_available"] is False
        assert data["stt_available"] is False

    @pytest.mark.unit
    def test_exposes_attachment_budget_share(self, client):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = None
            mock_settings.ATTACHMENT_BUDGET_SHARE = 0.4
            response = client.get("/api/config")
        data = json.loads(response.data)
        assert data["attachment_budget_share"] == 0.4

    @pytest.mark.unit
    def test_exposes_the_analytics_list_limits(self, client, monkeypatch):
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "ANALYTICS_MAX_TOPICS", 8)
        monkeypatch.setattr(settings, "ANALYTICS_MAX_OVERLAPPING_TOPICS", 5)
        data = json.loads(client.get("/api/config").data)
        assert (data["analytics_max_topics"], data["analytics_max_overlapping_topics"]) == (8, 5)

    @pytest.mark.unit
    def test_exposes_the_agent_turn_limits(self, client, monkeypatch):
        # The agent form's Tool rounds, Tool time limit and Knowledge searches
        # rows switch on at this instance's values, not the shipped defaults.
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "MAX_TOOL_ITERATIONS", 40)
        monkeypatch.setattr(settings, "AGENT_TURN_DEADLINE_SECONDS", 300)
        monkeypatch.setattr(settings, "INTERNAL_SEARCH_MAX_CALLS", 0)
        data = json.loads(client.get("/api/config").data)
        assert data["max_tool_iterations"] == 40
        assert data["agent_turn_deadline_seconds"] == 300
        assert data["internal_search_max_calls"] == 0

    @pytest.mark.unit
    def test_decision_model_is_reported_off(self, client):
        data = json.loads(client.get("/api/config").data)
        assert data["decision_available"] is False

    @pytest.mark.unit
    def test_only_booleans_about_the_decision_model_are_public(self, client, monkeypatch):
        from docsgpt import decisions
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "DECISION_MODE", None)
        monkeypatch.setattr(settings, "DECISION_MODEL", None)
        data = json.loads(client.get("/api/config").data)
        assert {key: value for key, value in data.items() if key.startswith("decision_")} == {
            "decision_available": True,
            "decision_relevance_enabled": False,
            "decision_injection_enabled": False,
            "decision_analytics_enabled": False,
        }
        assert decisions.get_decider()._backend is None

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "enabled, mode, expected",
        [(True, None, True), (False, None, False), (True, "none", False)],
    )
    @pytest.mark.parametrize(
        "switch", ["DECISION_RELEVANCE_ENABLED", "DECISION_INJECTION_ENABLED", "DECISION_ANALYTICS_ENABLED"]
    )
    def test_the_operator_switches(self, client, monkeypatch, enabled, mode, expected, switch):
        from docsgpt import decisions
        from docsgpt.core.settings import settings

        monkeypatch.setattr(settings, "DECISION_MODE", mode)
        monkeypatch.setattr(settings, "DECISION_MODEL", None)
        monkeypatch.setattr(settings, switch, enabled)

        def refuse(*args, **kwargs):
            raise AssertionError("/api/config must not measure the model")

        monkeypatch.setattr(decisions, "auto_on", refuse)
        monkeypatch.setattr(decisions, "warm", refuse)
        data = json.loads(client.get("/api/config").data)
        assert data[switch.lower()] is expected
        # Nothing is created, warmed or timed for the call.
        assert decisions.get_decider()._backend is None

    @pytest.mark.unit
    def test_oidc_config_exposes_login_paths(self, client):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = "oidc"
            mock_settings.OIDC_PROVIDER_NAME = "Test SSO"
            response = client.get("/api/config")
        assert response.status_code == 200
        data = json.loads(response.data)
        assert data["auth_type"] == "oidc"
        assert data["requires_auth"] is True
        assert data["oidc"] == {
            "login_path": "/api/auth/oidc/login",
            "logout_path": "/api/auth/oidc/logout",
            "provider_name": "Test SSO",
        }


class TestGenerateTokenRoute:

    @pytest.mark.unit
    def test_session_jwt_generates_token(self, client, app):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = "session_jwt"
            mock_settings.JWT_SECRET_KEY = "test_secret"
            response = client.get("/api/generate_token")
            assert response.status_code == 200
            data = json.loads(response.data)
            assert "token" in data

    @pytest.mark.unit
    def test_non_session_jwt_returns_error(self, client, app):
        with patch("docsgpt.app.settings") as mock_settings:
            mock_settings.AUTH_TYPE = "none"
            response = client.get("/api/generate_token")
            assert response.status_code == 400


class TestSttRequestSizeLimits:

    @pytest.mark.unit
    def test_non_stt_request_passes(self, client):
        response = client.get("/api/health")
        assert response.status_code == 200

    @pytest.mark.unit
    def test_oversized_stt_request_rejected(self, client):
        with patch("docsgpt.app.should_reject_stt_request", return_value=True), \
             patch("docsgpt.app.build_stt_file_size_limit_message", return_value="Too large"):
            response = client.post("/api/stt/upload", data=b"x" * 100)
            assert response.status_code == 413


class TestDocumentUploadRequestSizeLimits:

    @pytest.mark.unit
    def test_oversized_upload_rejected_before_multipart_parsing(self, client):
        with patch(
            "docsgpt.app.settings.UPLOAD_MAX_REQUEST_BYTES",
            32,
        ):
            response = client.post(
                "/api/upload",
                data=b"x" * 100,
                content_type="multipart/form-data",
            )

        assert response.status_code == 413
        assert response.get_json() == {
            "success": False,
            "message": "Request exceeds the 32-byte upload limit",
        }

    @pytest.mark.unit
    def test_internal_worker_upload_is_not_subject_to_user_limit(self, client):
        with patch(
            "docsgpt.app.settings.UPLOAD_MAX_REQUEST_BYTES",
            32,
        ):
            response = client.post(
                "/api/upload_index",
                data=b"x" * 100,
                content_type="application/octet-stream",
            )

        assert response.status_code != 413

    @pytest.mark.unit
    def test_json_spec_uses_dedicated_request_limit(self, client):
        with patch(
            "docsgpt.app.settings.PARSE_SPEC_MAX_BYTES",
            32,
        ):
            response = client.post(
                "/api/parse_spec",
                json={"spec_content": "x" * 100},
            )

        assert response.status_code == 413
        assert response.get_json() == {
            "success": False,
            "message": "Request exceeds the 32-byte upload limit",
        }


class TestAuthenticateRequest:

    @pytest.mark.unit
    def test_options_returns_200(self, client):
        response = client.options("/api/health")
        assert response.status_code == 200

    @pytest.mark.unit
    def test_auth_error_returns_401(self, client, app):
        with patch("docsgpt.app.handle_auth", return_value={"error": "Invalid token"}):
            response = client.get("/api/health")
            assert response.status_code == 401

    @pytest.mark.unit
    def test_no_token_sets_none(self, client, app):
        with patch("docsgpt.app.handle_auth", return_value=None):
            response = client.get("/api/health")
            assert response.status_code == 200

    @pytest.mark.unit
    def test_oidc_auth_paths_exempt_from_jwt_check(self, client, app):
        # A stale/expired Bearer header must never 401 the oidc login
        # endpoints — they are the only path back to a fresh session. The oidc
        # routes are only live under AUTH_TYPE=oidc, so pin it here.
        from docsgpt.core.settings import settings as _settings

        with patch(
            "docsgpt.app.handle_auth", return_value={"error": "invalid_token"}
        ), patch(
            "docsgpt.api.oidc.routes.get_redis_instance", return_value=None
        ), patch.object(_settings, "AUTH_TYPE", "oidc"):
            response = client.get(
                "/api/auth/oidc/login", headers={"Authorization": "Bearer garbage"}
            )
        assert response.status_code == 503  # redis guard, not a 401


class TestFlaskCors:

    @pytest.mark.unit
    def test_cors_headers_on_flask_route(self, client):
        response = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert response.headers["Access-Control-Allow-Headers"] == (
            "Content-Type, Authorization, Idempotency-Key, X-DocsGPT-Workspace"
        )
        assert response.headers["Access-Control-Allow-Methods"] == "GET, POST, PUT, PATCH, DELETE, OPTIONS"

    @pytest.mark.unit
    def test_cors_headers_on_flask_preflight(self, client):
        response = client.options(
            "/api/health",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Content-Type",
            },
        )
        assert response.status_code == 200
        assert response.headers["Access-Control-Allow-Origin"] == "*"
        assert response.headers["Access-Control-Allow-Headers"] == (
            "Content-Type, Authorization, Idempotency-Key, X-DocsGPT-Workspace"
        )
        assert response.headers["Access-Control-Allow-Methods"] == "GET, POST, PUT, PATCH, DELETE, OPTIONS"


class TestDefaultEncryptionKeyWarning:
    """The startup warning must say what the public default key actually blocks."""

    def _warning(self, monkeypatch, caplog, auth_type):
        import logging

        from docsgpt import app as app_module
        from docsgpt.security import encryption

        monkeypatch.setattr(app_module.settings, "AUTH_TYPE", auth_type)
        monkeypatch.setattr(encryption.settings, "ENCRYPTION_SECRET_KEY", encryption.DEFAULT_ENCRYPTION_KEY)
        with caplog.at_level(logging.WARNING):
            app_module._warn_default_encryption_key()
        return " ".join(r.getMessage() for r in caplog.records)

    def test_with_auth_it_names_the_refused_connections_and_the_rotation(self, monkeypatch, caplog):
        message = self._warning(monkeypatch, caplog, "oidc")
        assert "new connections are refused" in message
        assert "ENCRYPTION_SECRET_KEY_PREVIOUS" in message
        assert "docsgpt connectors reencrypt" in message

    def test_without_auth_it_names_the_rotation(self, monkeypatch, caplog):
        message = self._warning(monkeypatch, caplog, None)
        assert "ENCRYPTION_SECRET_KEY_PREVIOUS" in message
