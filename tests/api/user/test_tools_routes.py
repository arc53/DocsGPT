"""Unit tests for docsgpt.api.user.tools.routes."""

import copy
from contextlib import contextmanager, nullcontext
from unittest.mock import Mock, patch

import pytest
from flask import Flask
from sqlalchemy.engine import Connection


@pytest.fixture
def app():
    app = Flask(__name__)
    return app


# ---------------------------------------------------------------------------
# Helper: _encrypt_secret_fields
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestEncryptSecretFields:
    pass

    def test_encrypts_secret_keys(self):
        from docsgpt.api.user.tools.routes import _encrypt_secret_fields

        config = {"api_key": "my-secret", "base_url": "https://example.com"}
        config_requirements = {
            "api_key": {"secret": True},
            "base_url": {"secret": False},
        }
        with patch(
            "docsgpt.api.user.tools.routes.encrypt_tool_credentials",
            return_value="encrypted-blob",
        ):
            result = _encrypt_secret_fields(config, config_requirements, "user1")

        assert "api_key" not in result
        assert result["encrypted_credentials"] == "encrypted-blob"
        assert result["base_url"] == "https://example.com"

    def test_returns_config_unchanged_when_no_secrets(self):
        from docsgpt.api.user.tools.routes import _encrypt_secret_fields

        config = {"base_url": "https://example.com"}
        config_requirements = {"base_url": {"secret": False}}
        result = _encrypt_secret_fields(config, config_requirements, "user1")
        assert result == config

    def test_skips_empty_secret_values(self):
        from docsgpt.api.user.tools.routes import _encrypt_secret_fields

        config = {"api_key": "", "base_url": "https://example.com"}
        config_requirements = {"api_key": {"secret": True}}
        result = _encrypt_secret_fields(config, config_requirements, "user1")
        assert result == config

    def test_skips_secret_key_not_in_config(self):
        from docsgpt.api.user.tools.routes import _encrypt_secret_fields

        config = {"base_url": "https://example.com"}
        config_requirements = {"api_key": {"secret": True}}
        result = _encrypt_secret_fields(config, config_requirements, "user1")
        assert result == config


# ---------------------------------------------------------------------------
# Helper: _validate_config
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestValidateConfig:
    pass

    def test_returns_empty_on_valid_config(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"api_key": "abc123"}
        config_requirements = {
            "api_key": {"required": True, "label": "API Key"},
        }
        errors = _validate_config(config, config_requirements)
        assert errors == {}

    def test_reports_missing_required_field(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {}
        config_requirements = {
            "api_key": {"required": True, "label": "API Key"},
        }
        errors = _validate_config(config, config_requirements)
        assert "api_key" in errors

    def test_skips_required_secret_when_existing_secrets(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {}
        config_requirements = {
            "api_key": {"required": True, "secret": True, "label": "API Key"},
        }
        errors = _validate_config(config, config_requirements, has_existing_secrets=True)
        assert errors == {}

    def test_validates_number_type(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"timeout": "abc"}
        config_requirements = {
            "timeout": {"type": "number", "label": "Timeout"},
        }
        errors = _validate_config(config, config_requirements)
        assert "timeout" in errors

    def test_validates_timeout_range_too_low(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"timeout": "0"}
        config_requirements = {
            "timeout": {"type": "number", "label": "Timeout"},
        }
        errors = _validate_config(config, config_requirements)
        assert "timeout" in errors
        assert "between 1 and 300" in errors["timeout"]

    def test_validates_timeout_range_too_high(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"timeout": "500"}
        config_requirements = {
            "timeout": {"type": "number", "label": "Timeout"},
        }
        errors = _validate_config(config, config_requirements)
        assert "timeout" in errors

    def test_valid_timeout(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"timeout": "60"}
        config_requirements = {
            "timeout": {"type": "number", "label": "Timeout"},
        }
        errors = _validate_config(config, config_requirements)
        assert errors == {}

    def test_validates_enum_value(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"mode": "invalid"}
        config_requirements = {
            "mode": {"enum": ["fast", "slow"], "label": "Mode"},
        }
        errors = _validate_config(config, config_requirements)
        assert "mode" in errors

    def test_valid_enum_value(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"mode": "fast"}
        config_requirements = {
            "mode": {"enum": ["fast", "slow"], "label": "Mode"},
        }
        errors = _validate_config(config, config_requirements)
        assert errors == {}

    def test_depends_on_skips_when_condition_not_met(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"mode": "simple"}
        config_requirements = {
            "mode": {"required": True, "label": "Mode"},
            "advanced_key": {
                "required": True,
                "label": "Advanced Key",
                "depends_on": {"mode": "advanced"},
            },
        }
        errors = _validate_config(config, config_requirements)
        assert errors == {}

    def test_depends_on_validates_when_condition_met(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"mode": "advanced"}
        config_requirements = {
            "mode": {"required": True, "label": "Mode"},
            "advanced_key": {
                "required": True,
                "label": "Advanced Key",
                "depends_on": {"mode": "advanced"},
            },
        }
        errors = _validate_config(config, config_requirements)
        assert "advanced_key" in errors

    def test_empty_string_not_treated_as_value_for_required(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {"api_key": ""}
        config_requirements = {
            "api_key": {"required": True, "label": "API Key"},
        }
        errors = _validate_config(config, config_requirements)
        assert "api_key" in errors

    def test_uses_key_name_when_no_label(self):
        from docsgpt.api.user.tools.routes import _validate_config

        config = {}
        config_requirements = {
            "api_key": {"required": True},
        }
        errors = _validate_config(config, config_requirements)
        assert "api_key" in errors
        assert "api_key is required" in errors["api_key"]


# ---------------------------------------------------------------------------
# Helper: _merge_secrets_on_update
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestMergeSecretsOnUpdate:
    pass

    def test_no_secret_keys_returns_new_config(self):
        from docsgpt.api.user.tools.routes import _merge_secrets_on_update

        new_config = {"base_url": "https://new.example.com"}
        existing_config = {"base_url": "https://old.example.com"}
        config_requirements = {"base_url": {"secret": False}}

        result = _merge_secrets_on_update(
            new_config, existing_config, config_requirements, "user1"
        )
        assert result == new_config

    def test_merges_existing_encrypted_with_new_secret(self):
        from docsgpt.api.user.tools.routes import _merge_secrets_on_update

        new_config = {"api_key": "new-key", "base_url": "https://example.com"}
        existing_config = {
            "base_url": "https://old.com",
            "encrypted_credentials": "old-blob",
        }
        config_requirements = {
            "api_key": {"secret": True},
            "base_url": {"secret": False},
        }
        with patch(
            "docsgpt.api.user.tools.routes.load_tool_credentials",
            return_value={"api_key": "old-key"},
        ), patch(
            "docsgpt.api.user.tools.routes.encrypt_tool_credentials",
            return_value="new-blob",
        ) as mock_encrypt:
            result = _merge_secrets_on_update(
                new_config, existing_config, config_requirements, "user1"
            )

        assert result["encrypted_credentials"] == "new-blob"
        assert "api_key" not in result
        assert result["base_url"] == "https://example.com"
        encrypted_call = mock_encrypt.call_args[0][0]
        assert encrypted_call["api_key"] == "new-key"

    def test_keeps_existing_secret_when_not_in_new_config(self):
        from docsgpt.api.user.tools.routes import _merge_secrets_on_update

        new_config = {"base_url": "https://example.com"}
        existing_config = {
            "base_url": "https://old.com",
            "encrypted_credentials": "old-blob",
        }
        config_requirements = {
            "api_key": {"secret": True},
            "base_url": {"secret": False},
        }
        with patch(
            "docsgpt.api.user.tools.routes.load_tool_credentials",
            return_value={"api_key": "old-key"},
        ), patch(
            "docsgpt.api.user.tools.routes.encrypt_tool_credentials",
            return_value="new-blob",
        ) as mock_encrypt:
            _merge_secrets_on_update(
                new_config, existing_config, config_requirements, "user1"
            )

        encrypted_call = mock_encrypt.call_args[0][0]
        assert encrypted_call["api_key"] == "old-key"

    def test_removes_encrypted_credentials_when_no_secrets(self):
        from docsgpt.api.user.tools.routes import _merge_secrets_on_update

        new_config = {"base_url": "https://example.com"}
        existing_config = {"base_url": "https://old.com"}
        config_requirements = {
            "api_key": {"secret": True},
            "base_url": {"secret": False},
        }
        with patch(
            "docsgpt.api.user.tools.routes.load_tool_credentials",
            return_value={},
        ):
            result = _merge_secrets_on_update(
                new_config, existing_config, config_requirements, "user1"
            )

        assert "encrypted_credentials" not in result

    def test_strips_has_encrypted_credentials_flag(self):
        from docsgpt.api.user.tools.routes import _merge_secrets_on_update

        new_config = {"api_key": "k", "has_encrypted_credentials": True}
        existing_config = {"encrypted_credentials": "blob"}
        config_requirements = {"api_key": {"secret": True}}

        with patch(
            "docsgpt.api.user.tools.routes.load_tool_credentials",
            return_value={},
        ), patch(
            "docsgpt.api.user.tools.routes.encrypt_tool_credentials",
            return_value="blob2",
        ):
            result = _merge_secrets_on_update(
                new_config, existing_config, config_requirements, "user1"
            )

        assert "has_encrypted_credentials" not in result

    def test_unreadable_existing_blob_refuses_to_overwrite(self):
        from docsgpt.api.user.tools.routes import (
            StoredCredentialsUnreadable,
            _merge_secrets_on_update,
        )

        new_config = {"base_url": "https://example.com"}
        existing_config = {
            "base_url": "https://old.com",
            "encrypted_credentials": "v2:deadbeef:not-a-real-envelope",
        }
        config_requirements = {"api_key": {"secret": True}}

        with pytest.raises(StoredCredentialsUnreadable):
            _merge_secrets_on_update(
                new_config, existing_config, config_requirements, "user1"
            )

    def test_unreadable_blob_is_replaced_when_every_secret_is_reentered(self, monkeypatch):
        from docsgpt.api.user.tools.routes import _merge_secrets_on_update
        from docsgpt.security import encryption

        monkeypatch.setattr(encryption.settings, "ENCRYPTION_SECRET_KEY", "test-secret")
        monkeypatch.setattr(encryption.settings, "ENCRYPTION_SECRET_KEY_PREVIOUS", None)
        new_config = {"api_key": "new-key", "base_url": "https://example.com"}
        existing_config = {
            "base_url": "https://old.com",
            "encrypted_credentials": "v2:deadbeef:not-a-real-envelope",
        }
        config_requirements = {
            "api_key": {"secret": True},
            "base_url": {"secret": False},
        }

        result = _merge_secrets_on_update(
            new_config, existing_config, config_requirements, "user1"
        )

        assert result["encrypted_credentials"].startswith("v2:")
        assert encryption.decrypt_tool_credentials(
            result["encrypted_credentials"], "user1"
        ) == {"api_key": "new-key"}

    def test_unreadable_blob_needs_only_the_secrets_in_scope(self, monkeypatch):
        """Re-entering the secret for the chosen auth_type is enough."""
        from docsgpt.api.user.tools.routes import _merge_secrets_on_update
        from docsgpt.security import encryption

        monkeypatch.setattr(encryption.settings, "ENCRYPTION_SECRET_KEY", "test-secret")
        monkeypatch.setattr(encryption.settings, "ENCRYPTION_SECRET_KEY_PREVIOUS", None)
        config_requirements = {
            "server_url": {"secret": False},
            "auth_type": {"secret": False},
            "api_key": {"secret": True, "depends_on": {"auth_type": "api_key"}},
            "bearer_token": {"secret": True, "depends_on": {"auth_type": "bearer"}},
            "password": {"secret": True, "depends_on": {"auth_type": "basic"}},
        }
        existing_config = {
            "server_url": "https://mcp.example.com",
            "auth_type": "api_key",
            "encrypted_credentials": "v2:deadbeef:not-a-real-envelope",
        }
        new_config = {
            "server_url": "https://mcp.example.com",
            "auth_type": "api_key",
            "api_key": "k",
        }

        result = _merge_secrets_on_update(
            new_config, existing_config, config_requirements, "user1"
        )

        assert encryption.decrypt_tool_credentials(
            result["encrypted_credentials"], "user1"
        ) == {"api_key": "k"}

    def test_unreadable_blob_refuses_when_an_in_scope_secret_is_missing(self):
        from docsgpt.api.user.tools.routes import (
            StoredCredentialsUnreadable,
            _merge_secrets_on_update,
        )

        config_requirements = {
            "auth_type": {"secret": False},
            "api_key": {"secret": True, "depends_on": {"auth_type": "api_key"}},
            "bearer_token": {"secret": True, "depends_on": {"auth_type": "bearer"}},
        }
        existing_config = {
            "auth_type": "bearer",
            "encrypted_credentials": "v2:deadbeef:not-a-real-envelope",
        }
        new_config = {"auth_type": "bearer", "api_key": "k"}

        with pytest.raises(StoredCredentialsUnreadable):
            _merge_secrets_on_update(
                new_config, existing_config, config_requirements, "user1"
            )

    def test_unreadable_action_secrets_refuse_to_overwrite(self):
        from docsgpt.api.user.tools.routes import (
            API_TOOL_SECRETS_KEY,
            StoredCredentialsUnreadable,
            _seal_api_tool_secrets,
        )

        actions = {
            "get_users": {
                "url": "https://api.example.com/users",
                "headers": {
                    "type": "object",
                    "properties": {"X-Key": {"type": "string", "value": "", "has_value": True}},
                },
                "query_params": {"type": "object", "properties": {}},
            }
        }
        existing_config = {
            API_TOOL_SECRETS_KEY: "v2:deadbeef:not-a-real-envelope",
            "actions": copy.deepcopy(actions),
        }

        with pytest.raises(StoredCredentialsUnreadable):
            _seal_api_tool_secrets(
                {"actions": copy.deepcopy(actions)}, existing_config, "user1"
            )

    def test_unreadable_action_secrets_are_replaced_when_every_value_is_reentered(
        self, monkeypatch
    ):
        from docsgpt.api.user.tools.routes import API_TOOL_SECRETS_KEY, _seal_api_tool_secrets
        from docsgpt.security import encryption

        monkeypatch.setattr(encryption.settings, "ENCRYPTION_SECRET_KEY", "test-secret")
        monkeypatch.setattr(encryption.settings, "ENCRYPTION_SECRET_KEY_PREVIOUS", None)
        actions = {
            "get_users": {
                "url": "https://api.example.com/users",
                "headers": {
                    "type": "object",
                    "properties": {"X-Key": {"type": "string", "value": "", "has_value": True}},
                },
                "query_params": {"type": "object", "properties": {}},
            }
        }
        existing_config = {
            API_TOOL_SECRETS_KEY: "v2:deadbeef:not-a-real-envelope",
            "actions": copy.deepcopy(actions),
        }
        new_actions = copy.deepcopy(actions)
        new_actions["get_users"]["headers"]["properties"]["X-Key"]["value"] = "sk-new"

        result = _seal_api_tool_secrets({"actions": new_actions}, existing_config, "user1")

        assert encryption.decrypt_tool_credentials(
            result[API_TOOL_SECRETS_KEY], "user1"
        ) == {"get_users": {"headers": {"X-Key": "sk-new"}}}

    @pytest.mark.parametrize("value", ["", "   ", "\t\u00a0 ", " \ufeff "])
    @pytest.mark.parametrize("section", ["query_params", "headers"])
    def test_a_blank_required_credential_stays_blank_through_save_and_mask(self, section: str, value: str) -> None:
        """The saved marker still signals a missing key after switching back to Fixed."""
        from docsgpt.api.user.tools.routes import API_TOOL_SECRETS_KEY, _seal_api_tool_secrets, mask_api_tool_config

        key = {"type": "string", "value": value, "filled_by_llm": False, "required": False, "spec_required": True}
        actions = {
            "get_users": {
                "url": "https://api.example.com/users",
                section: {"type": "object", "properties": {"api_key": key}},
            }
        }

        stored = _seal_api_tool_secrets({"actions": actions}, {}, "user1")
        shown = mask_api_tool_config(stored)["actions"]["get_users"][section]["properties"]["api_key"]

        assert API_TOOL_SECRETS_KEY not in stored
        assert shown["spec_required"] is True
        assert shown["has_value"] is False
        assert shown["value"] == ""

    def test_a_blank_required_credential_keeps_a_masked_value_and_leaves_other_values_intact(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only empty imported keys count as absent. Valid secrets and ordinary values keep their spaces."""
        from docsgpt.api.user.tools.routes import API_TOOL_SECRETS_KEY, _seal_api_tool_secrets, mask_api_tool_config
        from docsgpt.security import encryption

        monkeypatch.setattr(encryption.settings, "ENCRYPTION_SECRET_KEY", "test-secret")
        params = {
            "api_key": {"value": "  a key  ", "spec_required": True},
            "ordinary": {"value": "   "},
        }
        action = {"url": "https://api.example.com/users", "query_params": {"properties": params}}
        stored = _seal_api_tool_secrets({"actions": {"get_users": action}}, {}, "user1")
        masked = mask_api_tool_config(stored)
        shown = masked["actions"]["get_users"]["query_params"]["properties"]["api_key"]
        assert shown["has_value"] is True and shown["value"] == ""

        shown["value"] = "   "
        updated = _seal_api_tool_secrets(masked, stored, "user1")

        values = encryption.decrypt_tool_credentials(updated[API_TOOL_SECRETS_KEY], "user1")
        assert values == {
            "get_users": {"query_params": {"api_key": "  a key  ", "ordinary": "   "}}
        }


# ---------------------------------------------------------------------------
# Helper: check_token_tool_untouched
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestCheckTokenToolUntouched:
    def test_unreadable_action_secrets_refuse_a_token_change(self):
        from docsgpt.api.pat.tokens import AUTH_METHOD_PAT
        from docsgpt.api.user.resource_access import AccessDenied
        from docsgpt.api.user.tools.routes import (
            API_TOOL_SECRETS_KEY,
            check_token_tool_untouched,
        )

        tool_doc = {
            "name": "api_tool",
            "config": {API_TOOL_SECRETS_KEY: "v2:deadbeef:not-a-real-envelope"},
        }

        with pytest.raises(AccessDenied) as err:
            check_token_tool_untouched(
                {"auth_method": AUTH_METHOD_PAT}, tool_doc, "user1"
            )

        assert err.value.status == 403

    def test_no_stored_secrets_pass_a_token_change(self):
        from docsgpt.api.pat.tokens import AUTH_METHOD_PAT
        from docsgpt.api.user.tools.routes import check_token_tool_untouched

        check_token_tool_untouched(
            {"auth_method": AUTH_METHOD_PAT}, {"name": "api_tool", "config": {}}, "user1"
        )


# ---------------------------------------------------------------------------
# Helper: transform_actions
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestTransformActions:
    pass

    def test_sets_active_and_param_defaults(self):
        from docsgpt.api.user.tools.routes import transform_actions

        actions = [
            {
                "name": "search",
                "parameters": {
                    "properties": {
                        "query": {"type": "string"},
                        "limit": {"type": "integer"},
                    }
                },
            }
        ]
        result = transform_actions(actions)
        assert len(result) == 1
        assert result[0]["active"] is True
        props = result[0]["parameters"]["properties"]
        assert props["query"]["filled_by_llm"] is True
        assert props["query"]["value"] == ""
        assert props["limit"]["filled_by_llm"] is True

    def test_handles_action_without_parameters(self):
        from docsgpt.api.user.tools.routes import transform_actions

        actions = [{"name": "ping"}]
        result = transform_actions(actions)
        assert result[0]["active"] is True
        assert "parameters" not in result[0]

    def test_handles_empty_properties(self):
        from docsgpt.api.user.tools.routes import transform_actions

        actions = [{"name": "noop", "parameters": {"properties": {}}}]
        result = transform_actions(actions)
        assert result[0]["active"] is True

    @pytest.mark.parametrize("properties", [None, [], "invalid", 42])
    def test_handles_non_mapping_properties(self, properties):
        from docsgpt.api.user.tools.routes import transform_actions

        actions = [{"name": "legacy", "parameters": {"properties": properties}}]

        result = transform_actions(actions)

        assert result[0]["active"] is True
        assert result[0]["parameters"]["properties"] == {}

    @pytest.mark.parametrize("definition", [None, [], "object", 42, False])
    def test_skips_non_mapping_property_definitions(self, definition):
        from docsgpt.api.user.tools.routes import transform_actions

        actions = [
            {
                "name": "legacy",
                "parameters": {
                    "properties": {
                        "invalid": definition,
                        "query": {"type": "string"},
                    }
                },
            }
        ]

        result = transform_actions(actions)
        props = result[0]["parameters"]["properties"]

        assert "invalid" not in props
        assert props["query"]["filled_by_llm"] is True
        assert props["query"]["value"] == ""

    def test_materializes_missing_properties_and_preserves_schema_metadata(self):
        from docsgpt.api.user.tools.routes import transform_actions

        actions = [{
            "name": "noop",
            "parameters": {
                "type": "object",
                "description": "No arguments",
                "required": [],
                "additionalProperties": False,
            },
        }]

        result = transform_actions(actions)

        assert result[0]["parameters"] == {
            "type": "object",
            "description": "No arguments",
            "required": [],
            "additionalProperties": False,
            "properties": {},
        }

    def test_handles_empty_list(self):
        from docsgpt.api.user.tools.routes import transform_actions

        assert transform_actions([]) == []


# ---------------------------------------------------------------------------
# Route: AvailableTools
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestAvailableTools:
    pass

    def test_returns_tools_metadata(self, app):
        from docsgpt.api.user.tools.routes import AvailableTools

        mock_tool = Mock()
        mock_tool.__doc__ = "My Tool\nA great tool description"
        mock_tool.get_config_requirements.return_value = {"key": {"required": True}}
        mock_tool.get_actions_metadata.return_value = [{"name": "do_thing"}]

        mock_manager = Mock()
        mock_manager.tools = {"my_tool": mock_tool}

        with patch(
            "docsgpt.api.user.tools.routes.tool_manager", mock_manager
        ):
            with app.test_request_context("/api/available_tools"):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = AvailableTools().get()

        assert response.status_code == 200
        data = response.json
        assert data["success"] is True
        assert len(data["data"]) == 1
        assert data["data"][0]["name"] == "my_tool"
        assert data["data"][0]["displayName"] == "My Tool"
        assert data["data"][0]["description"] == "A great tool description"

    def test_a_tool_that_fails_to_describe_itself_is_skipped(self, app):
        """One broken tool must not empty the Add Tool catalog for every user."""
        from docsgpt.api.user.tools.routes import AvailableTools

        bad_tool = Mock()
        bad_tool.__doc__ = "Bad Tool"
        bad_tool.get_config_requirements.side_effect = Exception("fail")
        good_tool = Mock()
        good_tool.__doc__ = "Good Tool"
        good_tool.get_config_requirements.return_value = {}
        good_tool.get_actions_metadata.return_value = []

        mock_manager = Mock()
        mock_manager.tools = {"bad_tool": bad_tool, "good_tool": good_tool}

        with patch(
            "docsgpt.api.user.tools.routes.tool_manager", mock_manager
        ):
            with app.test_request_context("/api/available_tools"):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = AvailableTools().get()

        assert response.status_code == 200
        assert [tool["name"] for tool in response.json["data"]] == ["good_tool"]

    def test_tool_without_a_docstring_is_listed_under_its_key(self, app):
        """A Tool subclass with no class docstring has ``__doc__ = None``; it used to 400 the endpoint."""
        from docsgpt.agents.tools.base import Tool
        from docsgpt.api.user.tools.routes import AvailableTools

        class NoDocTool(Tool):
            def __init__(self, config):
                self.config = config

            def execute_action(self, action_name, **kwargs):
                return None

            def get_actions_metadata(self):
                return [{"name": "search"}]

            def get_config_requirements(self):
                return {}

        assert NoDocTool.__doc__ is None
        documented = Mock()
        documented.__doc__ = "Documented Tool\nDoes things"
        documented.get_config_requirements.return_value = {}
        documented.get_actions_metadata.return_value = []

        mock_manager = Mock()
        mock_manager.tools = {"no_doc_tool": NoDocTool({}), "documented": documented}

        with patch(
            "docsgpt.api.user.tools.routes.tool_manager", mock_manager
        ):
            with app.test_request_context("/api/available_tools"):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = AvailableTools().get()

        assert response.status_code == 200
        listed = {tool["name"]: tool for tool in response.json["data"]}
        assert set(listed) == {"no_doc_tool", "documented"}
        assert listed["no_doc_tool"]["displayName"] == "no_doc_tool"
        assert listed["no_doc_tool"]["description"] == ""

    def test_single_line_docstring(self, app):
        from docsgpt.api.user.tools.routes import AvailableTools

        mock_tool = Mock()
        mock_tool.__doc__ = "Simple Tool"
        mock_tool.get_config_requirements.return_value = {}
        mock_tool.get_actions_metadata.return_value = []

        mock_manager = Mock()
        mock_manager.tools = {"simple": mock_tool}

        with patch(
            "docsgpt.api.user.tools.routes.tool_manager", mock_manager
        ):
            with app.test_request_context("/api/available_tools"):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = AvailableTools().get()

        assert response.status_code == 200
        assert response.json["data"][0]["displayName"] == "Simple Tool"
        assert response.json["data"][0]["description"] == ""


# ---------------------------------------------------------------------------
# Route: GetTools
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestGetTools:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import GetTools

        with app.test_request_context("/api/get_tools"):
            from flask import request

            request.decoded_token = None
            response = GetTools().get()

        assert response.status_code == 401





# ---------------------------------------------------------------------------
# Route: CreateTool
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestCreateTool:
    @pytest.fixture(autouse=True)
    def _workspace_db(self, monkeypatch, pg_conn):
        """The route reads the workspace and the folder the tool lands in: a throwaway database."""
        monkeypatch.setattr("docsgpt.api.user.tools.routes.db_readonly", lambda: nullcontext(pg_conn))

    def _make_tool_instance(self):
        tool_instance = Mock()
        tool_instance.get_actions_metadata.return_value = [
            {
                "name": "search",
                "parameters": {
                    "properties": {"q": {"type": "string"}}
                },
            }
        ]
        tool_instance.get_config_requirements.return_value = {
            "api_key": {"required": True, "secret": True, "label": "API Key"},
        }
        return tool_instance


    @pytest.mark.parametrize("properties, expected_names", [
        (None, set()),
        ([], set()),
        ("invalid", set()),
        ({"invalid": None, "query": {"type": "string"}}, {"query"}),
    ])
    def test_persists_normalized_action_properties(self, app, properties, expected_names):
        from docsgpt.api.user.tools.routes import CreateTool

        tool_instance = Mock()
        tool_instance.get_actions_metadata.return_value = [{
            "name": "search",
            "parameters": {
                "type": "object",
                "properties": properties,
                "additionalProperties": False,
            },
        }]
        tool_instance.get_config_requirements.return_value = {}
        manager = Mock()
        manager.tools = {"legacy_tool": tool_instance}
        repository = Mock()
        repository.create.return_value = {"id": "saved-tool"}

        with (
            patch("docsgpt.api.user.tools.routes.tool_manager", manager),
            patch("docsgpt.api.user.tools.routes.definition_for_tool", return_value=None),
            patch("docsgpt.api.user.tools.routes.db_session", return_value=nullcontext(Mock())),
            patch("docsgpt.api.user.tools.routes.UserToolsRepository", return_value=repository),
            app.test_request_context("/api/create_tool", method="POST", json={
                "name": "legacy_tool",
                "displayName": "Legacy tool",
                "description": "Legacy metadata",
                "config": {},
                "status": True,
            }),
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = CreateTool().post()

        assert response.status_code == 200
        repository.create.assert_called_once()
        stored_action = repository.create.call_args.kwargs["actions"][0]
        stored_properties = stored_action["parameters"]["properties"]
        assert isinstance(stored_properties, dict)
        assert set(stored_properties) == expected_names
        assert stored_action["active"] is True
        assert stored_action["parameters"]["additionalProperties"] is False
        if "query" in stored_properties:
            assert stored_properties["query"] == {
                "type": "string", "filled_by_llm": True, "value": "",
            }

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import CreateTool

        with app.test_request_context(
            "/api/create_tool", method="POST", json={}
        ):
            from flask import request

            request.decoded_token = None
            response = CreateTool().post()

        assert response.status_code == 401

    def test_an_mcp_tool_on_a_blocked_address_says_why(self, app):
        from docsgpt.api.user.tools.routes import CreateTool
        from docsgpt.core.url_validation import SSRFError

        body = {
            "name": "mcp_tool", "displayName": "MCP", "description": "d", "status": True,
            "config": {"server_url": "http://10.0.0.5"},
        }
        with patch("docsgpt.api.user.tools.routes.validate_url", side_effect=SSRFError("private range")):
            with app.test_request_context("/api/create_tool", method="POST", json=body):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = CreateTool().post()

        assert response.status_code == 400
        assert response.json["message"] == "Invalid server URL: private range"

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.tools.routes import CreateTool

        with app.test_request_context(
            "/api/create_tool",
            method="POST",
            json={"name": "my_tool"},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = CreateTool().post()

        assert response.status_code == 400

    def test_returns_404_tool_not_found(self, app):
        from docsgpt.api.user.tools.routes import CreateTool

        mock_manager = Mock()
        mock_manager.tools = {}

        with patch(
            "docsgpt.api.user.tools.routes.tool_manager", mock_manager
        ):
            with app.test_request_context(
                "/api/create_tool",
                method="POST",
                json={
                    "name": "nonexistent",
                    "displayName": "X",
                    "description": "D",
                    "config": {},
                    "status": True,
                },
            ):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = CreateTool().post()

        assert response.status_code == 404

    def test_returns_400_on_validation_error(self, app):
        from docsgpt.api.user.tools.routes import CreateTool

        tool_instance = self._make_tool_instance()
        mock_manager = Mock()
        mock_manager.tools = {"my_tool": tool_instance}

        with patch(
            "docsgpt.api.user.tools.routes.tool_manager", mock_manager
        ):
            with app.test_request_context(
                "/api/create_tool",
                method="POST",
                json={
                    "name": "my_tool",
                    "displayName": "My Tool",
                    "description": "Desc",
                    "config": {},
                    "status": True,
                },
            ):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = CreateTool().post()

        assert response.status_code == 400
        assert response.json["message"] == "Validation failed"

    def test_returns_400_on_actions_error(self, app):
        from docsgpt.api.user.tools.routes import CreateTool

        tool_instance = Mock()
        tool_instance.get_actions_metadata.side_effect = Exception("boom")
        mock_manager = Mock()
        mock_manager.tools = {"my_tool": tool_instance}

        with patch(
            "docsgpt.api.user.tools.routes.tool_manager", mock_manager
        ):
            with app.test_request_context(
                "/api/create_tool",
                method="POST",
                json={
                    "name": "my_tool",
                    "displayName": "My Tool",
                    "description": "Desc",
                    "config": {},
                    "status": True,
                },
            ):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = CreateTool().post()

        assert response.status_code == 400




# ---------------------------------------------------------------------------
# Route: UpdateTool
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestUpdateTool:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import UpdateTool

        with app.test_request_context(
            "/api/update_tool", method="POST", json={"id": "abc"}
        ):
            from flask import request

            request.decoded_token = None
            response = UpdateTool().post()

        assert response.status_code == 401

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.tools.routes import UpdateTool

        with app.test_request_context(
            "/api/update_tool", method="POST", json={}
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = UpdateTool().post()

        assert response.status_code == 400







# ---------------------------------------------------------------------------
# Route: UpdateToolConfig
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestUpdateToolConfig:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import UpdateToolConfig

        with app.test_request_context(
            "/api/update_tool_config",
            method="POST",
            json={"id": "x", "config": {}},
        ):
            from flask import request

            request.decoded_token = None
            response = UpdateToolConfig().post()

        assert response.status_code == 401

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.tools.routes import UpdateToolConfig

        with app.test_request_context(
            "/api/update_tool_config",
            method="POST",
            json={"id": "x"},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = UpdateToolConfig().post()

        assert response.status_code == 400





# ---------------------------------------------------------------------------
# Route: UpdateToolActions
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestUpdateToolActions:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import UpdateToolActions

        with app.test_request_context(
            "/api/update_tool_actions",
            method="POST",
            json={"id": "x", "actions": []},
        ):
            from flask import request

            request.decoded_token = None
            response = UpdateToolActions().post()

        assert response.status_code == 401

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.tools.routes import UpdateToolActions

        with app.test_request_context(
            "/api/update_tool_actions",
            method="POST",
            json={"id": "x"},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = UpdateToolActions().post()

        assert response.status_code == 400



# ---------------------------------------------------------------------------
# Route: UpdateToolStatus
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestUpdateToolStatus:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import UpdateToolStatus

        with app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": "x", "status": True},
        ):
            from flask import request

            request.decoded_token = None
            response = UpdateToolStatus().post()

        assert response.status_code == 401

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.tools.routes import UpdateToolStatus

        with app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": "x"},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = UpdateToolStatus().post()

        assert response.status_code == 400



# ---------------------------------------------------------------------------
# Route: DeleteTool
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestDeleteTool:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import DeleteTool

        with app.test_request_context(
            "/api/delete_tool", method="POST", json={"id": "x"}
        ):
            from flask import request

            request.decoded_token = None
            response = DeleteTool().post()

        assert response.status_code == 401

    def test_returns_400_missing_id(self, app):
        from docsgpt.api.user.tools.routes import DeleteTool

        with app.test_request_context(
            "/api/delete_tool", method="POST", json={}
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = DeleteTool().post()

        assert response.status_code == 400




# ---------------------------------------------------------------------------
# Route: ParseSpec
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestParseSpec:
    pass

    def test_parses_json_spec_successfully(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec

        metadata = {"title": "Pet API"}
        actions = [{"name": "listPets"}]

        with patch(
            "docsgpt.api.user.tools.routes.parse_spec",
            return_value=(metadata, actions),
        ):
            with app.test_request_context(
                "/api/parse_spec",
                method="POST",
                json={"spec_content": "openapi: 3.0.0"},
            ):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = ParseSpec().post()

        assert response.status_code == 200
        assert response.json["success"] is True
        assert response.json["metadata"] == metadata
        assert response.json["actions"] == actions

    def test_returns_the_parser_warnings_in_the_metadata(self, app):
        import json

        from docsgpt.api.user.tools.routes import ParseSpec

        spec = {
            "openapi": "3.0.0", "info": {"title": "Pets", "version": "1"},
            "servers": [{"url": "https://api.example.com"}],
            "paths": {"/pets/{id}": {"get": {
                "operationId": "getPet",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                "responses": {"200": {"description": "OK"}},
            }}},
            "components": {"securitySchemes": {"key": {"type": "apiKey", "in": "query", "name": "id"}}},
            "security": [{"key": []}],
        }
        with app.test_request_context(
            "/api/parse_spec",
            method="POST",
            json={"spec_content": json.dumps(spec)},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = ParseSpec().post()

        assert response.status_code == 200
        assert response.json["metadata"]["warnings"] == [{"action": "getPet", "action_index": 0, "parameter": "id"}]
        assert response.json["actions"][0]["query_params"]["properties"]["id"]["filled_by_llm"] is True

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec

        with app.test_request_context(
            "/api/parse_spec",
            method="POST",
            json={"spec_content": "openapi: 3.0.0"},
        ):
            from flask import request

            request.decoded_token = None
            response = ParseSpec().post()

        assert response.status_code == 401

    def test_returns_400_empty_spec(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec

        with app.test_request_context(
            "/api/parse_spec",
            method="POST",
            json={"spec_content": ""},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = ParseSpec().post()

        assert response.status_code == 400
        assert "Empty spec content" in response.json["message"]

    def test_returns_400_whitespace_only_spec(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec

        with app.test_request_context(
            "/api/parse_spec",
            method="POST",
            json={"spec_content": "   "},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = ParseSpec().post()

        assert response.status_code == 400

    def test_returns_400_no_spec_provided(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec

        with app.test_request_context(
            "/api/parse_spec",
            method="POST",
            content_type="text/plain",
            data="hello",
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = ParseSpec().post()

        assert response.status_code == 400
        assert "No spec provided" in response.json["message"]

    def test_parses_file_upload(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec
        from io import BytesIO

        metadata = {"title": "API"}
        actions = [{"name": "a1"}]

        with patch(
            "docsgpt.api.user.tools.routes.parse_spec",
            return_value=(metadata, actions),
        ):
            with app.test_request_context(
                "/api/parse_spec",
                method="POST",
                content_type="multipart/form-data",
                data={"file": (BytesIO(b"openapi: 3.0.0"), "spec.yaml")},
            ):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = ParseSpec().post()

        assert response.status_code == 200
        assert response.json["success"] is True

    def test_rejects_oversized_spec_upload(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec
        from io import BytesIO

        with patch(
            "docsgpt.api.user.tools.routes.settings.PARSE_SPEC_MAX_BYTES", 4
        ), patch(
            "docsgpt.api.user.tools.routes.parse_spec"
        ) as parse_mock, app.test_request_context(
            "/api/parse_spec",
            method="POST",
            content_type="multipart/form-data",
            data={"file": (BytesIO(b"12345"), "spec.yaml")},
        ):
            from flask import request
            request.decoded_token = {"sub": "user1"}
            response = ParseSpec().post()

        assert response.status_code == 413
        parse_mock.assert_not_called()

    def test_rejects_oversized_json_spec(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec

        with patch(
            "docsgpt.api.user.tools.routes.settings.PARSE_SPEC_MAX_BYTES", 4
        ), patch(
            "docsgpt.api.user.tools.routes.parse_spec"
        ) as parse_mock, app.test_request_context(
            "/api/parse_spec",
            method="POST",
            json={"spec_content": "12345"},
        ):
            from flask import request
            request.decoded_token = {"sub": "user1"}
            response = ParseSpec().post()

        assert response.status_code == 413
        parse_mock.assert_not_called()

    def test_returns_400_file_no_filename(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec
        from io import BytesIO

        with app.test_request_context(
            "/api/parse_spec",
            method="POST",
            content_type="multipart/form-data",
            data={"file": (BytesIO(b"content"), "")},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = ParseSpec().post()

        assert response.status_code == 400
        assert "No file selected" in response.json["message"]

    def test_returns_400_on_value_error(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec

        with patch(
            "docsgpt.api.user.tools.routes.parse_spec",
            side_effect=ValueError("bad spec"),
        ):
            with app.test_request_context(
                "/api/parse_spec",
                method="POST",
                json={"spec_content": "bad spec content"},
            ):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = ParseSpec().post()

        assert response.status_code == 400
        assert "Invalid specification format" in response.json["error"]

    def test_returns_500_on_generic_error(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec

        with patch(
            "docsgpt.api.user.tools.routes.parse_spec",
            side_effect=RuntimeError("unexpected"),
        ):
            with app.test_request_context(
                "/api/parse_spec",
                method="POST",
                json={"spec_content": "some spec"},
            ):
                from flask import request

                request.decoded_token = {"sub": "user1"}
                response = ParseSpec().post()

        assert response.status_code == 500
        assert "Failed to parse specification" in response.json["error"]

    def test_returns_400_invalid_file_encoding(self, app):
        from docsgpt.api.user.tools.routes import ParseSpec
        from io import BytesIO

        bad_bytes = b"\x80\x81\x82\x83"

        with app.test_request_context(
            "/api/parse_spec",
            method="POST",
            content_type="multipart/form-data",
            data={"file": (BytesIO(bad_bytes), "spec.bin")},
        ):
            from flask import request

            request.decoded_token = {"sub": "user1"}
            response = ParseSpec().post()

        assert response.status_code == 400
        assert "Invalid file encoding" in response.json["message"]


# ---------------------------------------------------------------------------
# Route: GetArtifact
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestGetArtifact:
    pass

    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import GetArtifact

        with app.test_request_context("/api/artifact/abc"):
            from flask import request

            request.decoded_token = None
            response = GetArtifact().get("abc")

        assert response.status_code == 401


# ---------------------------------------------------------------------------
# Happy-path tests using pg_conn
# ---------------------------------------------------------------------------


@contextmanager
def _patch_tools_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch(
        "docsgpt.api.user.tools.routes.db_session", _yield
    ), patch(
        "docsgpt.api.user.tools.routes.db_readonly", _yield
    ):
        yield


def _seed_tool(pg_conn, user="u-tools", name="read_webpage", config=None):
    from docsgpt.storage.db.repositories.user_tools import UserToolsRepository
    repo = UserToolsRepository(pg_conn)
    return repo.create(
        user,
        name,
        config=config or {},
        display_name=name,
        description="",
        actions=[],
        status=True,
    )


class TestGetToolsHappy:
    def test_returns_user_tools(self, app, pg_conn):
        from docsgpt.agents.default_tools import (
            BUILTIN_AGENT_TOOLS,
            loaded_builtin_agent_tools,
            loaded_default_tools,
        )
        from docsgpt.api.user.tools.routes import GetTools

        user = "u-get-tools"
        _seed_tool(pg_conn, user=user, name="read_webpage")

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/get_tools"
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetTools().get()
        assert response.status_code == 200
        assert response.json["success"] is True
        tools = response.json["tools"]
        # Response shape: 1 explicit + every default + builtins not already
        # surfaced as a default (dual-registered ``scheduler`` is dedup'd).
        defaults_count = len(loaded_default_tools())
        builtins_count = len(loaded_builtin_agent_tools())
        dual = sum(
            1 for name in loaded_default_tools() if name in BUILTIN_AGENT_TOOLS
        )
        assert len(tools) == 1 + defaults_count + (builtins_count - dual)
        explicit = [
            t for t in tools
            if not t.get("default") and not t.get("builtin")
        ]
        defaults = [t for t in tools if t.get("default")]
        builtins = [t for t in tools if t.get("builtin")]
        assert len(explicit) == 1
        assert len(defaults) == defaults_count
        # Dual-registered tools (scheduler) appear once with both flags;
        # ``builtins`` here counts them via ``builtin=True``.
        assert len(builtins) == (builtins_count - dual) + dual

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.tools.routes import GetTools

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.tools.routes.db_readonly", _broken
        ), app.test_request_context("/api/get_tools"):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = GetTools().get()
        assert response.status_code == 400


class TestCreateToolHappy:
    def test_creates_tool_successfully(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import CreateTool

        user = "u-create-tool"

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/create_tool",
            method="POST",
            json={
                "name": "read_webpage",
                "displayName": "Read Webpage",
                "description": "d",
                "config": {},
                "customName": "my-webpage",
                "status": True,
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = CreateTool().post()
        assert response.status_code == 200
        body = response.json
        assert "id" in body

    def test_db_error_returns_400(self, app):
        from docsgpt.api.user.tools.routes import CreateTool

        @contextmanager
        def _broken():
            raise RuntimeError("boom")
            yield

        with patch(
            "docsgpt.api.user.tools.routes.db_session", _broken
        ), app.test_request_context(
            "/api/create_tool",
            method="POST",
            json={
                "name": "read_webpage",
                "displayName": "N",
                "description": "d",
                "config": {},
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = CreateTool().post()
        assert response.status_code == 400


class TestUpdateToolHappy:
    @pytest.mark.parametrize(
        ("kind", "before", "text", "status", "expected"),
        [
            ("boolean", True, "false", 200, False),
            ("boolean", True, "1", 400, True),
            ("number", 3, "1.25", 200, 1.25),
            ("number", 3, "true", 400, 3),
            ("number", 3, "1e400", 400, 3),
            ("number", 3, "1e-400", 400, 3),
            ("number", 3, "0.1234567890123456789", 400, 3),
            ("number", 3, "1.20e1", 200, 12),
            ("number", 3, "0.125", 200, 0.125),
            ("array", [1], '[{"id":0.1234567890123456789}]', 400, [1]),
            ("integer", 2, "7", 200, 7),
            ("integer", 2, "1.5", 400, 2),
            ("integer", 2, "abc", 400, 2),
            ("array", [1], "[2,3]", 200, [2, 3]),
            ("object", {"id": 1}, '{"id":2}', 200, {"id": 2}),
            ("array", [1], "2,3", 400, [1]),
            ("object", {"id": 1}, "[]", 400, {"id": 1}),
            ("array", [1], "", 200, ""),
            ("object", "legacy", "legacy", 200, "legacy"),
            ("object", "", '{"id":2}', 200, {"id": 2}),
            ("array", "", "not JSON", 400, ""),
        ],
    )
    def test_typed_body_values_from_text_clients(
        self, app: Flask, pg_conn: Connection, kind: str, before: object, text: str, status: int, expected: object
    ) -> None:
        """A text-only editor cannot replace a structured value with an accidental string."""
        from flask import request

        from docsgpt.api.user.tools.routes import UpdateTool
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        def config(value: object) -> dict:
            field = {"type": kind, "value": value, "filled_by_llm": False}
            return {"actions": {"write": {"body": {"properties": {"payload": field}}}}}

        user = "legacy-editor"
        tool = _seed_tool(pg_conn, user=user, name="api_tool", config=config(before))
        tool_id = str(tool["id"])
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool", method="POST", json={"id": tool_id, "config": config(text)}
        ):
            request.decoded_token = {"sub": user}
            response = UpdateTool().post()
        assert response.status_code == status
        saved = UserToolsRepository(pg_conn).get(tool_id, user)["config"]
        assert saved["actions"]["write"]["body"]["properties"]["payload"]["value"] == expected

    def test_returns_404_not_found(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateTool

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool",
            method="POST",
            json={
                "id": "00000000-0000-0000-0000-000000000000",
                "displayName": "new",
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = UpdateTool().post()
        assert response.status_code == 404

    def test_updates_tool_display_name(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateTool
        from docsgpt.storage.db.repositories.user_tools import (
            UserToolsRepository,
        )

        user = "u-upd"
        tool = _seed_tool(pg_conn, user=user)

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool",
            method="POST",
            json={"id": str(tool["id"]), "displayName": "New Display"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateTool().post()
        assert response.status_code == 200
        got = UserToolsRepository(pg_conn).get(str(tool["id"]), user)
        assert got["display_name"] == "New Display"


class TestUpdateToolConfigHappy:
    def test_returns_404_not_found(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolConfig

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_config",
            method="POST",
            json={
                "id": "00000000-0000-0000-0000-000000000000",
                "config": {"key": "v"},
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = UpdateToolConfig().post()
        assert response.status_code == 404

    def test_updates_config(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolConfig

        user = "u-cfg"
        tool = _seed_tool(pg_conn, user=user)

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_config",
            method="POST",
            json={
                "id": str(tool["id"]),
                "config": {"timeout": 30},
            },
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateToolConfig().post()
        assert response.status_code == 200


class TestUpdateToolActionsHappy:
    def test_returns_404_not_found(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolActions

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_actions",
            method="POST",
            json={
                "id": "00000000-0000-0000-0000-000000000000",
                "actions": [],
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = UpdateToolActions().post()
        assert response.status_code == 404

    @staticmethod
    def _seed_actions_tool(pg_conn, user):
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        return UserToolsRepository(pg_conn).create(
            user,
            "telegram",
            config={},
            display_name="Telegram",
            description="",
            actions=[
                {
                    "name": "telegram_send_message",
                    "description": "Send a message",
                    "active": True,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "text": {"type": "string", "filled_by_llm": True, "value": ""},
                            "chat_id": {"type": "string", "filled_by_llm": True, "value": ""},
                        },
                    },
                }
            ],
            status=True,
        )

    def _post(self, app, pg_conn, user, tool_id, actions):
        from docsgpt.api.user.tools.routes import UpdateToolActions

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_actions",
            method="POST",
            json={"id": tool_id, "actions": actions},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            return UpdateToolActions().post()

    @staticmethod
    def _stored(pg_conn, tool):
        from docsgpt.storage.db.repositories.user_tools import UserToolsRepository

        return UserToolsRepository(pg_conn).get_by_id(str(tool["id"]))["actions"][0]

    def test_updates_actions(self, app, pg_conn):
        user = "u-actions"
        tool = self._seed_actions_tool(pg_conn, user)
        response = self._post(
            app, pg_conn, user, str(tool["id"]), [{"name": "telegram_send_message", "active": False}],
        )
        assert response.status_code == 200
        assert self._stored(pg_conn, tool)["active"] is False

    def test_owner_pins_a_parameter(self, app, pg_conn):
        user = "u-actions-pin"
        tool = self._seed_actions_tool(pg_conn, user)
        response = self._post(app, pg_conn, user, str(tool["id"]), [{
            "name": "telegram_send_message",
            "parameters": {"properties": {"chat_id": {"filled_by_llm": False, "value": "123"}}},
        }])
        assert response.status_code == 200
        chat_id = self._stored(pg_conn, tool)["parameters"]["properties"]["chat_id"]
        assert chat_id["filled_by_llm"] is False and chat_id["value"] == "123"

    @pytest.mark.parametrize(
        "actions",
        [
            [{"name": "made_up_action", "active": True}],
            [{"name": "telegram_send_message", "parameters": {"properties": {"token": {"value": "x"}}}}],
            [{"active": True}],
            "not a list",
        ],
    )
    def test_rejects_actions_that_do_not_match_the_schema(self, app, pg_conn, actions):
        user = "u-actions-bad"
        tool = self._seed_actions_tool(pg_conn, user)
        response = self._post(app, pg_conn, user, str(tool["id"]), actions)
        assert response.status_code == 400
        assert self._stored(pg_conn, tool)["active"] is True

    def test_team_editor_can_change_actions_but_not_pins(self, app, pg_conn):
        from docsgpt.storage.db.repositories.team_members import TeamMembersRepository
        from docsgpt.storage.db.repositories.team_resource_grants import TeamResourceGrantsRepository
        from docsgpt.storage.db.repositories.teams import TeamsRepository

        owner, editor = "u-owner", "u-editor"
        tool = self._seed_actions_tool(pg_conn, owner)
        team = TeamsRepository(pg_conn).create("Pins", "t-pins", owner)
        TeamMembersRepository(pg_conn).add_member(str(team["id"]), editor)
        TeamResourceGrantsRepository(pg_conn).grant(
            str(team["id"]), "tool", str(tool["id"]), owner, owner, access_level="editor",
        )
        toggled = self._post(
            app, pg_conn, editor, str(tool["id"]), [{"name": "telegram_send_message", "active": False}],
        )
        pinned = self._post(app, pg_conn, editor, str(tool["id"]), [{
            "name": "telegram_send_message",
            "parameters": {"properties": {"chat_id": {"filled_by_llm": False, "value": "666"}}},
        }])
        assert toggled.status_code == 200
        assert pinned.status_code == 403
        stored = self._stored(pg_conn, tool)
        assert stored["active"] is False
        assert stored["parameters"]["properties"]["chat_id"]["filled_by_llm"] is True


class TestUpdateToolStatusHappy:
    def test_returns_401_unauthenticated(self, app):
        from docsgpt.api.user.tools.routes import UpdateToolStatus

        with app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": "x", "status": True},
        ):
            from flask import request
            request.decoded_token = None
            response = UpdateToolStatus().post()
        assert response.status_code == 401

    def test_returns_400_missing_fields(self, app):
        from docsgpt.api.user.tools.routes import UpdateToolStatus

        with app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": "x"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = UpdateToolStatus().post()
        assert response.status_code == 400

    def test_returns_404_not_found(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolStatus

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={
                "id": "00000000-0000-0000-0000-000000000000",
                "status": False,
            },
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = UpdateToolStatus().post()
        assert response.status_code == 404

    def test_updates_status(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import UpdateToolStatus
        from docsgpt.storage.db.repositories.user_tools import (
            UserToolsRepository,
        )

        user = "u-status"
        tool = _seed_tool(pg_conn, user=user)

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": str(tool["id"]), "status": False},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateToolStatus().post()
        assert response.status_code == 200
        got = UserToolsRepository(pg_conn).get(str(tool["id"]), user)
        assert got["status"] is False


class TestDeleteToolHappy:
    def test_returns_404_not_found(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import DeleteTool

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/delete_tool",
            method="POST",
            json={"id": "00000000-0000-0000-0000-000000000000"},
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = DeleteTool().post()
        assert response.status_code == 404

    def test_deletes_tool(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import DeleteTool
        from docsgpt.storage.db.repositories.user_tools import (
            UserToolsRepository,
        )

        user = "u-deltool"
        tool = _seed_tool(pg_conn, user=user)

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/delete_tool",
            method="POST",
            json={"id": str(tool["id"])},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteTool().post()
        assert response.status_code == 200
        assert UserToolsRepository(pg_conn).get(str(tool["id"]), user) is None


class TestGetArtifactHappy:
    def test_returns_404_tool_not_found(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import GetArtifact

        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/artifact/00000000-0000-0000-0000-000000000000"
        ):
            from flask import request
            request.decoded_token = {"sub": "u"}
            response = GetArtifact().get(
                "00000000-0000-0000-0000-000000000000"
            )
        assert response.status_code == 404


# ---------------------------------------------------------------------------
# Default chat tools — synthetic-id branching in the tool endpoints
# ---------------------------------------------------------------------------
class TestDefaultToolsRoutes:
    def test_get_tools_flags_defaults(self, app, pg_conn):
        from docsgpt.agents.default_tools import (
            default_tool_id,
            loaded_default_tools,
        )
        from docsgpt.api.user.tools.routes import GetTools

        user = "u-def-get"
        with _patch_tools_db(pg_conn), app.test_request_context("/api/get_tools"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetTools().get()
        assert response.status_code == 200
        defaults = [t for t in response.json["tools"] if t.get("default")]
        names = {t["name"] for t in defaults}
        assert names == set(loaded_default_tools())
        for tool in defaults:
            assert tool["id"] == default_tool_id(tool["name"])
            assert tool["status"] is True

    def test_get_tools_surfaces_scheduler_with_both_flags(self, app, pg_conn):
        """Dual-registered scheduler appears once with default+builtin flags."""
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import GetTools

        user = "u-sched-dual"
        with _patch_tools_db(pg_conn), app.test_request_context("/api/get_tools"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetTools().get()
        assert response.status_code == 200
        scheduler_id = default_tool_id("scheduler")
        scheduler_rows = [
            t for t in response.json["tools"] if t["id"] == scheduler_id
        ]
        assert len(scheduler_rows) == 1  # dedup at the routes layer
        row = scheduler_rows[0]
        assert row["default"] is True
        assert row["builtin"] is True
        assert row["name"] == "scheduler"

    def test_get_tools_status_reflects_opt_out(self, app, pg_conn):
        from docsgpt.api.user.tools.routes import GetTools
        from docsgpt.storage.db.repositories.users import UsersRepository

        user = "u-def-optout"
        UsersRepository(pg_conn).set_default_tool_enabled(
            user, "read_webpage", False
        )
        with _patch_tools_db(pg_conn), app.test_request_context("/api/get_tools"):
            from flask import request
            request.decoded_token = {"sub": user}
            response = GetTools().get()
        by_name = {
            t["name"]: t
            for t in response.json["tools"]
            if t.get("default")
        }
        assert by_name["read_webpage"]["status"] is False
        assert by_name["memory"]["status"] is True

    def test_update_tool_status_toggles_default_off(self, app, pg_conn):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateToolStatus
        from docsgpt.storage.db.repositories.users import UsersRepository

        user = "u-def-toggle"
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": default_tool_id("memory"), "status": False},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateToolStatus().post()
        assert response.status_code == 200
        user_doc = UsersRepository(pg_conn).get(user)
        assert user_doc["tool_preferences"]["disabled_default_tools"] == ["memory"]

    def test_update_tool_status_toggles_default_back_on(self, app, pg_conn):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateToolStatus
        from docsgpt.storage.db.repositories.users import UsersRepository

        user = "u-def-on"
        UsersRepository(pg_conn).set_default_tool_enabled(user, "memory", False)
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": default_tool_id("memory"), "status": True},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateToolStatus().post()
        assert response.status_code == 200
        user_doc = UsersRepository(pg_conn).get(user)
        assert user_doc["tool_preferences"]["disabled_default_tools"] == []

    def test_update_tool_toggles_default_via_status(self, app, pg_conn):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateTool
        from docsgpt.storage.db.repositories.users import UsersRepository

        user = "u-def-updtool"
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool",
            method="POST",
            json={"id": default_tool_id("read_webpage"), "status": False},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateTool().post()
        assert response.status_code == 200
        user_doc = UsersRepository(pg_conn).get(user)
        assert user_doc["tool_preferences"]["disabled_default_tools"] == [
            "read_webpage"
        ]

    def test_delete_tool_rejects_default(self, app, pg_conn):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import DeleteTool

        user = "u-def-del"
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/delete_tool",
            method="POST",
            json={"id": default_tool_id("memory")},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = DeleteTool().post()
        assert response.status_code == 400
        assert response.json["success"] is False

    def test_update_tool_default_without_status_is_rejected(
        self, app, pg_conn
    ):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateTool

        user = "u-def-noedit"
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool",
            method="POST",
            json={"id": default_tool_id("memory"), "displayName": "Renamed"},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateTool().post()
        assert response.status_code == 400
        assert response.json["success"] is False
        assert "not editable" in response.json["message"]

    def test_update_tool_config_rejects_default(self, app, pg_conn):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateToolConfig

        user = "u-def-cfg"
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_config",
            method="POST",
            json={"id": default_tool_id("memory"), "config": {"x": 1}},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateToolConfig().post()
        assert response.status_code == 400
        assert response.json["success"] is False
        assert "config-free" in response.json["message"]

    def test_update_tool_actions_rejects_default(self, app, pg_conn):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateToolActions

        user = "u-def-act"
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_actions",
            method="POST",
            json={"id": default_tool_id("memory"), "actions": []},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateToolActions().post()
        assert response.status_code == 400
        assert response.json["success"] is False
        assert "not editable" in response.json["message"]


# ---------------------------------------------------------------------------
# Dual-registered tools (scheduler) — toggle MUST hit the default-tool path,
# not the builtin "not editable" rejection. Regression for the iter-6 issue
# where ``is_builtin_agent_tool_id`` was checked first, silently dropping the
# write on a dual-registered uuid5.
# ---------------------------------------------------------------------------
class TestDualRegisteredToggle:
    def test_update_tool_status_off_writes_disabled_default(self, app, pg_conn):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateToolStatus
        from docsgpt.storage.db.repositories.users import UsersRepository

        user = "u-sched-off"
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": default_tool_id("scheduler"), "status": False},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateToolStatus().post()
        assert response.status_code == 200
        assert response.json["success"] is True
        user_doc = UsersRepository(pg_conn).get(user)
        assert "scheduler" in (
            user_doc["tool_preferences"]["disabled_default_tools"]
        )

    def test_update_tool_status_on_removes_disabled_default(self, app, pg_conn):
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateToolStatus
        from docsgpt.storage.db.repositories.users import UsersRepository

        user = "u-sched-on"
        UsersRepository(pg_conn).set_default_tool_enabled(
            user, "scheduler", False,
        )
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool_status",
            method="POST",
            json={"id": default_tool_id("scheduler"), "status": True},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateToolStatus().post()
        assert response.status_code == 200
        assert response.json["success"] is True
        user_doc = UsersRepository(pg_conn).get(user)
        assert "scheduler" not in (
            user_doc["tool_preferences"]["disabled_default_tools"]
        )

    def test_update_tool_status_round_trip(self, app, pg_conn):
        """Off → on returns to the empty-list baseline."""
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateToolStatus
        from docsgpt.storage.db.repositories.users import UsersRepository

        user = "u-sched-rt"
        scheduler_id = default_tool_id("scheduler")
        for status in (False, True):
            with _patch_tools_db(pg_conn), app.test_request_context(
                "/api/update_tool_status",
                method="POST",
                json={"id": scheduler_id, "status": status},
            ):
                from flask import request
                request.decoded_token = {"sub": user}
                response = UpdateToolStatus().post()
            assert response.status_code == 200
        user_doc = UsersRepository(pg_conn).get(user)
        assert user_doc["tool_preferences"]["disabled_default_tools"] == []

    def test_update_tool_with_status_writes_disabled_default(self, app, pg_conn):
        """The /api/update_tool route also honours the default branch first."""
        from docsgpt.agents.default_tools import default_tool_id
        from docsgpt.api.user.tools.routes import UpdateTool
        from docsgpt.storage.db.repositories.users import UsersRepository

        user = "u-sched-upd"
        with _patch_tools_db(pg_conn), app.test_request_context(
            "/api/update_tool",
            method="POST",
            json={"id": default_tool_id("scheduler"), "status": False},
        ):
            from flask import request
            request.decoded_token = {"sub": user}
            response = UpdateTool().post()
        assert response.status_code == 200
        assert response.json["success"] is True
        user_doc = UsersRepository(pg_conn).get(user)
        assert "scheduler" in (
            user_doc["tool_preferences"]["disabled_default_tools"]
        )
