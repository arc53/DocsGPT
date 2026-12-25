"""Tests for docsgpt/agents/tools/spec_parser.py"""

import json
import sys

import pytest

from docsgpt.agents.tools import spec_parser
from docsgpt.agents.tools.spec_parser import (
    MAX_BASE_URL_LENGTH,
    MAX_SECURITY_ALTERNATIVES,
    SPEC_SCHEMA_NODES,
    _extract_metadata,
    _generate_action_name,
    _get_base_url,
    _load_spec,
    _param_to_property,
    _resolve_ref,
    _schema_to_properties,
    _validate_spec,
    parse_spec,
)


MINIMAL_OPENAPI = json.dumps(
    {
        "openapi": "3.0.0",
        "info": {"title": "Test API", "version": "1.0.0"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {
            "/users": {
                "get": {
                    "operationId": "listUsers",
                    "summary": "List all users",
                    "parameters": [
                        {
                            "name": "limit",
                            "in": "query",
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }
)

MINIMAL_SWAGGER = json.dumps(
    {
        "swagger": "2.0",
        "info": {"title": "Swagger API", "version": "2.0.0"},
        "host": "api.example.com",
        "basePath": "/v1",
        "schemes": ["https"],
        "paths": {
            "/pets": {
                "get": {
                    "operationId": "listPets",
                    "summary": "List pets",
                    "parameters": [],
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }
)


@pytest.mark.unit
class TestLoadSpec:
    def test_load_json(self):
        spec = _load_spec('{"openapi": "3.0.0"}')
        assert spec["openapi"] == "3.0.0"

    def test_load_yaml(self):
        spec = _load_spec("openapi: '3.0.0'\ninfo:\n  title: Test")
        assert spec["openapi"] == "3.0.0"

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="Empty"):
            _load_spec("")

    def test_whitespace_only_raises(self):
        with pytest.raises(ValueError, match="Empty"):
            _load_spec("   \n  ")

    def test_invalid_json_raises(self):
        with pytest.raises(ValueError, match="Invalid"):
            _load_spec("{invalid json}")


@pytest.mark.unit
class TestValidateSpec:
    def test_valid_openapi(self):
        spec = json.loads(MINIMAL_OPENAPI)
        _validate_spec(spec)  # should not raise

    def test_valid_swagger(self):
        spec = json.loads(MINIMAL_SWAGGER)
        _validate_spec(spec)

    def test_missing_version_raises(self):
        with pytest.raises(ValueError, match="Unsupported"):
            _validate_spec({"paths": {"/a": {}}})

    def test_no_paths_raises(self):
        with pytest.raises(ValueError, match="No API paths"):
            _validate_spec({"openapi": "3.0.0"})

    def test_empty_paths_raises(self):
        with pytest.raises(ValueError, match="No API paths"):
            _validate_spec({"openapi": "3.0.0", "paths": {}})

    def test_non_dict_raises(self):
        with pytest.raises(ValueError, match="valid object"):
            _validate_spec("not a dict")


@pytest.mark.unit
class TestExtractMetadata:
    def test_openapi_metadata(self):
        spec = json.loads(MINIMAL_OPENAPI)
        meta = _extract_metadata(spec, is_swagger=False)
        assert meta["title"] == "Test API"
        assert meta["version"] == "1.0.0"
        assert meta["base_url"] == "https://api.example.com"

    def test_swagger_metadata(self):
        spec = json.loads(MINIMAL_SWAGGER)
        meta = _extract_metadata(spec, is_swagger=True)
        assert meta["title"] == "Swagger API"
        assert meta["base_url"] == "https://api.example.com/v1"

    def test_missing_info(self):
        spec = {"openapi": "3.0.0", "paths": {"/a": {}}}
        meta = _extract_metadata(spec, is_swagger=False)
        assert meta["title"] == "Untitled API"

    def test_description_truncated(self):
        spec = {
            "openapi": "3.0.0",
            "info": {"title": "T", "description": "x" * 1000},
            "paths": {"/a": {}},
        }
        meta = _extract_metadata(spec, is_swagger=False)
        assert len(meta["description"]) <= 500


@pytest.mark.unit
class TestGetBaseUrl:
    def test_openapi_servers(self):
        spec = {"servers": [{"url": "https://api.example.com/v2/"}]}
        assert _get_base_url(spec, is_swagger=False) == "https://api.example.com/v2"

    def test_openapi_no_servers(self):
        assert _get_base_url({}, is_swagger=False) == ""

    def test_swagger_with_host(self):
        spec = {"host": "api.test.com", "basePath": "/v1", "schemes": ["https"]}
        assert _get_base_url(spec, is_swagger=True) == "https://api.test.com/v1"

    def test_swagger_no_host(self):
        assert _get_base_url({}, is_swagger=True) == ""

    def test_swagger_default_scheme(self):
        spec = {"host": "api.test.com", "basePath": ""}
        assert _get_base_url(spec, is_swagger=True) == "https://api.test.com"


@pytest.mark.unit
class TestGenerateActionName:
    def test_uses_operation_id(self):
        assert _generate_action_name({"operationId": "getUser"}, "get", "/users") == "getUser"

    def test_fallback_to_method_path(self):
        name = _generate_action_name({}, "get", "/users/{id}")
        assert name.startswith("get_")
        assert "users" in name

    def test_truncates_long_names(self):
        name = _generate_action_name({}, "get", "/" + "a" * 200)
        assert len(name) <= 64

    def test_sanitizes_special_chars(self):
        name = _generate_action_name({"operationId": "get.user@v2"}, "get", "/")
        assert "." not in name
        assert "@" not in name


@pytest.mark.unit
class TestParamToProperty:
    def test_string_param(self):
        param = {"name": "q", "in": "query", "schema": {"type": "string"}}
        prop = _param_to_property(param)
        assert prop["type"] == "string"
        assert prop["required"] is False

    def test_integer_param(self):
        param = {
            "name": "limit",
            "in": "query",
            "required": True,
            "schema": {"type": "integer"},
        }
        prop = _param_to_property(param)
        assert prop["type"] == "integer"
        assert prop["required"] is True
        assert prop["filled_by_llm"] is True

    def test_number_maps_to_integer(self):
        param = {"name": "score", "in": "query", "schema": {"type": "number"}}
        prop = _param_to_property(param)
        assert prop["type"] == "integer"


@pytest.mark.unit
class TestResolveRef:
    def test_no_ref(self):
        obj = {"type": "string"}
        assert _resolve_ref(obj, {}) == obj

    def test_components_ref(self):
        spec = {"components": {"schemas": {"User": {"type": "object", "properties": {"name": {"type": "string"}}}}}}
        obj = {"$ref": "#/components/schemas/User"}
        result = _resolve_ref(obj, spec)
        assert result["type"] == "object"

    def test_definitions_ref(self):
        spec = {"definitions": {"Pet": {"type": "object"}}}
        obj = {"$ref": "#/definitions/Pet"}
        result = _resolve_ref(obj, spec)
        assert result["type"] == "object"

    def test_unsupported_ref(self):
        obj = {"$ref": "#/external/something"}
        assert _resolve_ref(obj, {}) is None

    def test_non_dict_returns_none(self):
        assert _resolve_ref("string", {}) is None
        assert _resolve_ref(42, {}) is None

    def test_a_ref_to_a_non_dict_returns_none(self):
        assert _resolve_ref({"$ref": "#/a"}, {"a": "string_value"}) is None

    def test_a_ref_chain_and_escapes_are_followed(self):
        spec = {"x": {"$ref": "#/a~1b/c~0d"}, "a/b": {"c~d": {"type": "string"}}}
        assert _resolve_ref({"$ref": "#/x"}, spec) == {"type": "string"}

    def test_a_self_ref_returns_none(self):
        spec = {"x": {"$ref": "#/x"}}
        assert _resolve_ref({"$ref": "#/x"}, spec) is None


@pytest.mark.unit
class TestParseSpec:
    def test_openapi_full_parse(self):
        metadata, actions = parse_spec(MINIMAL_OPENAPI)
        assert metadata["title"] == "Test API"
        assert len(actions) == 1
        assert actions[0]["name"] == "listUsers"
        assert actions[0]["method"] == "GET"
        assert actions[0]["url"] == "https://api.example.com/users"
        assert "limit" in actions[0]["query_params"]["properties"]

    def test_swagger_full_parse(self):
        metadata, actions = parse_spec(MINIMAL_SWAGGER)
        assert metadata["title"] == "Swagger API"
        assert len(actions) == 1
        assert actions[0]["name"] == "listPets"
        assert actions[0]["method"] == "GET"

    def test_multiple_methods(self):
        spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "T", "version": "1"},
                "paths": {
                    "/items": {
                        "get": {"operationId": "listItems", "responses": {}},
                        "post": {
                            "operationId": "createItem",
                            "requestBody": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "name": {"type": "string"}
                                            },
                                            "required": ["name"],
                                        }
                                    }
                                }
                            },
                            "responses": {},
                        },
                    }
                },
            }
        )
        metadata, actions = parse_spec(spec)
        assert len(actions) == 2
        names = {a["name"] for a in actions}
        assert "listItems" in names
        assert "createItem" in names

        create = next(a for a in actions if a["name"] == "createItem")
        assert "name" in create["body"]["properties"]

    def test_header_params(self):
        spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "T", "version": "1"},
                "paths": {
                    "/data": {
                        "get": {
                            "operationId": "getData",
                            "parameters": [
                                {"name": "X-API-Key", "in": "header", "schema": {"type": "string"}}
                            ],
                            "responses": {},
                        }
                    }
                },
            }
        )
        _, actions = parse_spec(spec)
        assert "X-API-Key" in actions[0]["headers"]["properties"]

    def test_invalid_spec_raises(self):
        with pytest.raises(ValueError):
            parse_spec("")

    def test_yaml_spec(self):
        yaml_spec = """
openapi: "3.0.0"
info:
  title: YAML API
  version: "1.0"
paths:
  /health:
    get:
      operationId: healthCheck
      responses:
        "200":
          description: OK
"""
        metadata, actions = parse_spec(yaml_spec)
        assert metadata["title"] == "YAML API"
        assert actions[0]["name"] == "healthCheck"

    def test_non_dict_path_item_skipped(self):
        """Cover line 117: non-dict path item is skipped."""
        spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "T", "version": "1"},
                "paths": {
                    "/valid": {
                        "get": {
                            "operationId": "validOp",
                            "responses": {"200": {"description": "OK"}},
                        }
                    },
                    "/invalid": "not_a_dict",
                },
            }
        )
        _, actions = parse_spec(spec)
        assert len(actions) == 1
        assert actions[0]["name"] == "validOp"

    def test_non_dict_operation_skipped(self):
        """Cover line 122: non-dict operation for a method is skipped."""
        spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "T", "version": "1"},
                "paths": {
                    "/items": {
                        "get": "not_a_dict",
                        "post": {
                            "operationId": "createItem",
                            "responses": {},
                        },
                    }
                },
            }
        )
        _, actions = parse_spec(spec)
        assert len(actions) == 1
        assert actions[0]["name"] == "createItem"

    def test_operation_parse_failure_logged(self):
        """Cover lines 137: exception parsing operation is caught."""
        spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "T", "version": "1"},
                "paths": {
                    "/items": {
                        "get": {
                            "operationId": "getItems",
                            "responses": {},
                        },
                        "post": {
                            "operationId": "createItem",
                            "requestBody": {
                                "$ref": "#/components/schemas/Missing"
                            },
                            "responses": {},
                        },
                    }
                },
            }
        )
        _, actions = parse_spec(spec)
        # At least the GET should succeed
        assert any(a["name"] == "getItems" for a in actions)

    def test_path_level_params_merged(self):
        """Cover lines 129-130, 148, 159: path-level parameters merged."""
        spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "T", "version": "1"},
                "paths": {
                    "/items/{id}": {
                        "parameters": [
                            {
                                "name": "id",
                                "in": "path",
                                "required": True,
                                "schema": {"type": "string"},
                            }
                        ],
                        "get": {
                            "operationId": "getItem",
                            "responses": {},
                        },
                    }
                },
            }
        )
        _, actions = parse_spec(spec)
        assert "id" in actions[0]["query_params"]["properties"]

    def test_swagger_body_param_extraction(self):
        """Cover lines 145, 148, 152-153: Swagger 2.0 body parameter extraction."""
        spec = json.dumps(
            {
                "swagger": "2.0",
                "info": {"title": "T", "version": "1"},
                "host": "api.test.com",
                "basePath": "/v1",
                "schemes": ["https"],
                "paths": {
                    "/items": {
                        "post": {
                            "operationId": "createItem",
                            "consumes": ["application/json"],
                            "parameters": [
                                {
                                    "name": "body",
                                    "in": "body",
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "name": {
                                                "type": "string",
                                                "description": "Item name",
                                            }
                                        },
                                        "required": ["name"],
                                    },
                                }
                            ],
                            "responses": {"201": {"description": "Created"}},
                        }
                    }
                },
            }
        )
        _, actions = parse_spec(spec)
        assert len(actions) == 1
        assert "name" in actions[0]["body"]["properties"]
        assert actions[0]["body_content_type"] == "application/json"

    def test_openapi_request_body_form_urlencoded(self):
        """Cover lines 152-153: OpenAPI 3.x request body with form-urlencoded."""
        spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "T", "version": "1"},
                "paths": {
                    "/login": {
                        "post": {
                            "operationId": "login",
                            "requestBody": {
                                "content": {
                                    "application/x-www-form-urlencoded": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "username": {"type": "string"},
                                                "password": {"type": "string"},
                                            },
                                        }
                                    }
                                }
                            },
                            "responses": {},
                        }
                    }
                },
            }
        )
        _, actions = parse_spec(spec)
        assert actions[0]["body_content_type"] == "application/x-www-form-urlencoded"
        assert "username" in actions[0]["body"]["properties"]

    def test_ref_to_an_empty_property_name_resolves_to_that_property(self):
        spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "T", "version": "1"},
                "components": {"schemas": {"X": {"properties": {"": {"type": "integer"}}}}},
                "paths": {
                    "/items": {
                        "post": {
                            "operationId": "createItem",
                            "requestBody": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "properties": {
                                                "count": {"$ref": "#/components/schemas/X/properties/"},
                                            },
                                        }
                                    }
                                }
                            },
                            "responses": {},
                        }
                    }
                },
            }
        )
        _, actions = parse_spec(spec)
        assert actions[0]["body"]["properties"]["count"]["type"] == "integer"


# ---------------------------------------------------------------------------
# Coverage — additional uncovered lines: 205, 209, 213, 216-217, 222, 228
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestSpecParserAdditionalCoverage:

    def test_categorize_params_query_and_header(self):
        """Cover lines 205, 209, 213: parameters categorized into query and header."""
        from docsgpt.agents.tools.spec_parser import _categorize_parameters

        parameters = [
            {"name": "q", "in": "query", "required": True, "description": "Query param"},
            {"name": "X-Auth", "in": "header", "required": False, "description": "Auth header"},
            {"name": "id", "in": "path", "required": True, "description": "Path param"},
        ]
        query_params, headers = _categorize_parameters(parameters, {})
        assert "q" in query_params
        assert "X-Auth" in headers
        assert "id" in query_params  # path params go to query_params

    def test_categorize_params_skips_no_name(self):
        """Cover line 205: parameters without name are skipped."""
        from docsgpt.agents.tools.spec_parser import _categorize_parameters

        parameters = [
            {"in": "query"},  # no name
        ]
        query_params, headers = _categorize_parameters(parameters, {})
        assert len(query_params) == 0
        assert len(headers) == 0

    def test_param_to_property_integer_type(self):
        """Cover lines 216-217, 222, 228: _param_to_property with integer type."""
        from docsgpt.agents.tools.spec_parser import _param_to_property

        param = {
            "name": "count",
            "schema": {"type": "integer"},
            "description": "Count of items",
            "required": True,
        }
        prop = _param_to_property(param)
        assert prop["type"] == "integer"
        assert prop["required"] is True
        assert prop["filled_by_llm"] is True

    def test_param_to_property_number_type(self):
        """Cover line 222: number type mapped to integer."""
        from docsgpt.agents.tools.spec_parser import _param_to_property

        param = {
            "schema": {"type": "number"},
            "description": "A number",
            "required": False,
        }
        prop = _param_to_property(param)
        assert prop["type"] == "integer"

    def test_param_to_property_string_default(self):
        """Cover line 222: unknown type defaults to string."""
        from docsgpt.agents.tools.spec_parser import _param_to_property

        param = {"description": "Desc", "required": False}
        prop = _param_to_property(param)
        assert prop["type"] == "string"

    def test_param_to_property_description_truncated(self):
        """Cover line 228: description truncated to 200 chars."""
        from docsgpt.agents.tools.spec_parser import _param_to_property

        param = {"description": "x" * 300, "required": False}
        prop = _param_to_property(param)
        assert len(prop["description"]) == 200


# ---------------------------------------------------------------------------
# Additional coverage for spec_parser.py
# Lines: 57-59 (YAML error), 116-117 (non-dict path_item), 136-140
# (action parse exception), 156 (full_url with no base_url),
# 184-190 (generate_action_name from path), 99 (swagger base URL)
# ---------------------------------------------------------------------------

from docsgpt.agents.tools.spec_parser import _extract_actions  # noqa: E402


@pytest.mark.unit
class TestLoadSpecYAMLError:
    """Cover lines 58-59: YAML parse error."""

    def test_invalid_yaml_raises(self):
        with pytest.raises(ValueError, match="Invalid YAML"):
            _load_spec("  \ttabs: [invalid: yaml: {{")


@pytest.mark.unit
class TestExtractActionsNonDictPathItem:
    """Cover lines 116-117: non-dict path_item is skipped."""

    def test_non_dict_path_skipped(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/valid": {"get": {"operationId": "getValid"}},
                "/invalid": "not-a-dict",
            },
        }
        actions = _extract_actions(spec, False)
        assert len(actions) == 1
        assert actions[0]["name"] == "getValid"


@pytest.mark.unit
class TestExtractActionsParseException:
    """Cover lines 136-140: exception in _build_action is caught."""

    def test_bad_operation_skipped(self):
        spec = {
            "openapi": "3.0.0",
            "paths": {
                "/test": {
                    "get": {
                        "operationId": "good",
                    },
                    "post": {
                        "operationId": "bad",
                        "parameters": [{"$ref": "#/invalid/ref"}],
                    },
                },
            },
        }
        # Should not raise, bad operation is skipped
        actions = _extract_actions(spec, False)
        assert len(actions) >= 1


@pytest.mark.unit
class TestGenerateActionNameFromPath:
    """Cover lines 184-190: operationId missing, generate from path."""

    def test_name_from_path(self):
        name = _generate_action_name({}, "get", "/users/{id}/posts")
        assert name.startswith("get_")
        assert "users" in name
        assert "{" not in name

    def test_name_truncated(self):
        long_path = "/a" * 100
        name = _generate_action_name({}, "post", long_path)
        assert len(name) <= 64


@pytest.mark.unit
class TestGetBaseUrlSwagger:
    """Cover line 99: swagger base URL with host and scheme."""

    def test_swagger_base_url(self):
        spec = {
            "swagger": "2.0",
            "host": "api.example.com",
            "basePath": "/v2",
            "schemes": ["https"],
        }
        url = _get_base_url(spec, True)
        assert url == "https://api.example.com/v2"

    def test_swagger_no_host(self):
        spec = {"swagger": "2.0"}
        url = _get_base_url(spec, True)
        assert url == ""


def _spec_with(operation, components=None, swagger=False):
    spec = {
        "info": {"title": "Pets", "version": "1"},
        "paths": {"/pets": {"get": operation}},
    }
    if swagger:
        spec.update({"swagger": "2.0", "host": "api.example.com", "definitions": components or {}})
    else:
        spec.update({"openapi": "3.0.0", "servers": [{"url": "https://api.example.com"}],
                     "components": components or {}})
    return json.dumps(spec)


PET = {"type": "object", "required": ["id"], "properties": {
    "id": {"type": "integer"}, "name": {"type": "string", "description": "The pet's name."},
}}


@pytest.mark.unit
class TestResponseSchemas:
    def test_a_2xx_json_response_becomes_returns_with_refs_inlined(self):
        op = {"operationId": "listPets", "responses": {"200": {"description": "OK", "content": {
            "application/json": {"schema": {"type": "array", "items": {"$ref": "#/components/schemas/Pet"}}},
        }}}}
        _meta, actions = parse_spec(_spec_with(op, {"schemas": {"Pet": PET}}))

        assert actions[0]["returns"] == {"type": "array", "items": PET}

    def test_a_response_ref_is_followed(self):
        op = {"operationId": "getPet", "responses": {"200": {"$ref": "#/components/responses/PetOk"}}}
        components = {
            "schemas": {"Pet": PET},
            "responses": {"PetOk": {"description": "OK", "content": {
                "application/json; charset=utf-8": {"schema": {"$ref": "#/components/schemas/Pet"}}}}},
        }
        _meta, actions = parse_spec(_spec_with(op, components))

        assert actions[0]["returns"]["properties"]["id"] == {"type": "integer"}

    def test_200_is_preferred_then_the_lowest_2xx(self):
        # Listed out of order, so picking the first 2xx would pick 202.
        responses = {
            "400": {"content": {"application/json": {"schema": {"type": "integer"}}}},
            "202": {"content": {"application/json": {"schema": {"type": "string"}}}},
            "201": {"content": {"application/json": {"schema": {"type": "object", "description": "created"}}}},
        }
        _meta, actions = parse_spec(_spec_with({"operationId": "createPet", "responses": responses}))
        assert actions[0]["returns"] == {"type": "object", "description": "created"}

        with_ok = {**responses, "200": {"content": {"application/json": {"schema": {"type": "array"}}}}}
        _meta, actions = parse_spec(_spec_with({"operationId": "createPet", "responses": with_ok}))
        assert actions[0]["returns"] == {"type": "array"}

    def test_yaml_integer_status_codes_work(self):
        yaml_spec = """
openapi: "3.0.0"
info: {title: Pets, version: "1"}
paths:
  /pets:
    get:
      operationId: listPets
      responses:
        200:
          description: OK
          content:
            application/json:
              schema: {type: array, items: {type: string}}
"""
        _meta, actions = parse_spec(yaml_spec)

        assert actions[0]["returns"] == {"type": "array", "items": {"type": "string"}}

    def test_a_vendor_json_type_counts(self):
        op = {"operationId": "listPets", "responses": {"200": {"content": {
            "application/vnd.api+json": {"schema": {"type": "object", "properties": {"data": {"type": "array"}}}},
        }}}}
        _meta, actions = parse_spec(_spec_with(op))

        assert actions[0]["returns"]["properties"]["data"] == {"type": "array"}

    def test_swagger_2_response_schema(self):
        op = {"operationId": "listPets", "responses": {"200": {"description": "OK", "schema": {
            "type": "array", "items": {"$ref": "#/definitions/Pet"}}}}}
        _meta, actions = parse_spec(_spec_with(op, {"Pet": PET}, swagger=True))

        assert actions[0]["returns"]["items"]["required"] == ["id"]

    def test_no_returns_without_a_json_success_response(self):
        text_only = {"operationId": "a", "responses": {"200": {"content": {"text/plain": {"schema": {
            "type": "string"}}}}}}
        no_body = {"operationId": "b", "responses": {"204": {"description": "No content"}}}
        errors_only = {"operationId": "c", "responses": {"default": {"content": {"application/json": {
            "schema": {"type": "object"}}}}}}
        for op in (text_only, no_body, errors_only):
            _meta, actions = parse_spec(_spec_with(op))
            assert "returns" not in actions[0], op["operationId"]

    def test_a_recursive_schema_is_cut(self):
        node = {"type": "object", "properties": {
            "name": {"type": "string"},
            "children": {"type": "array", "items": {"$ref": "#/components/schemas/Node"}},
        }}
        op = {"operationId": "tree", "responses": {"200": {"content": {"application/json": {"schema": {
            "$ref": "#/components/schemas/Node"}}}}}}
        _meta, actions = parse_spec(_spec_with(op, {"schemas": {"Node": node}}))

        children = actions[0]["returns"]["properties"]["children"]["items"]
        assert "Recursive" in children["description"]

    def test_a_huge_schema_is_capped(self):
        big = {"type": "object", "properties": {
            f"field_{i}": {"type": "object", "properties": {
                f"sub_{j}": {"type": "string", "description": "d" * 180} for j in range(40)}}
            for i in range(40)
        }}
        op = {"operationId": "big", "responses": {"200": {"content": {"application/json": {"schema": big}}}}}
        _meta, actions = parse_spec(_spec_with(op))

        assert len(json.dumps(actions[0]["returns"])) <= 8_000

    @staticmethod
    def _pathological_spec(operations):
        """A 50k-value enum behind 60x60 refs, the response of every operation."""
        inner = {"type": "object", "properties": {f"q{j}": {"$ref": "#/components/schemas/E"} for j in range(60)}}
        outer = {"type": "object", "properties": {f"p{i}": {"$ref": "#/components/schemas/I"} for i in range(60)}}
        paths = {
            f"/r{k}": {"get": {"operationId": f"op{k}", "responses": {"200": {"content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/O"}}}}}}}
            for k in range(operations)
        }
        return json.dumps({
            "openapi": "3.0.0", "info": {"title": "x", "version": "1"}, "paths": paths,
            "components": {"schemas": {"E": {"type": "string", "enum": [f"v{i}" for i in range(50_000)]},
                                       "I": inner, "O": outer}},
        })

    def test_a_pathological_spec_stays_fast(self):
        import time

        spec = self._pathological_spec(200)

        started = time.monotonic()
        _meta, actions = parse_spec(spec)
        elapsed = time.monotonic() - started

        assert len(actions) == 200
        assert elapsed < 10
        assert all(len(json.dumps(a["returns"])) <= 8_000 for a in actions)
        assert set(actions[0]["returns"]["properties"]) == {f"p{i}" for i in range(60)}

    def test_a_spent_spec_budget_stops_attaching_returns(self, monkeypatch):
        from docsgpt.agents.tools import spec_parser
        from docsgpt.agents.tools.action_contracts import MAX_SCHEMA_NODES

        monkeypatch.setattr(spec_parser, "SPEC_SCHEMA_NODES", MAX_SCHEMA_NODES * 3)
        _meta, actions = parse_spec(self._pathological_spec(20))

        with_returns = [a for a in actions if "returns" in a]
        assert len(actions) == 20
        assert "returns" in actions[0] and "returns" not in actions[-1]
        assert len(with_returns) < 10

    def test_a_large_ordinary_spec_gets_returns_on_every_operation(self):
        import time

        # Stripe-like: 120 resources of 40 fields that expand into one another, behind 500 operations.
        schemas = {}
        for r in range(120):
            props = {}
            for f in range(40):
                if f % 10 == 3:
                    props[f"f{f}"] = {"$ref": f"#/components/schemas/R{(r + f) % 120}", "description": "Expandable."}
                elif f % 10 == 7:
                    props[f"f{f}"] = {"type": "array", "items": {"type": "string"}, "description": "Ids."}
                else:
                    props[f"f{f}"] = {"type": "string", "description": f"Field {f} of resource {r}."}
            schemas[f"R{r}"] = {"type": "object", "properties": props, "required": ["f0"]}
        paths = {
            f"/v1/r{op % 120}/{op}": {"get": {"operationId": f"op{op}", "responses": {"200": {"content": {
                "application/json": {"schema": {"$ref": f"#/components/schemas/R{op % 120}"}}}}}}}
            for op in range(500)
        }
        spec = json.dumps({"openapi": "3.0.0", "info": {"title": "s", "version": "1"}, "paths": paths,
                           "components": {"schemas": schemas}})

        started = time.monotonic()
        _meta, actions = parse_spec(spec)
        elapsed = time.monotonic() - started

        assert len(actions) == 500
        assert all("returns" in a for a in actions)
        assert all(len(json.dumps(a["returns"])) <= 8_000 for a in actions)
        assert actions[0]["returns"]["required"] == ["f0"]
        assert elapsed < 10

    def test_a_failing_response_schema_keeps_the_action(self):
        from unittest.mock import patch

        op = {"operationId": "listPets", "responses": {"200": {"content": {"application/json": {"schema": {
            "type": "object"}}}}}}
        with patch("docsgpt.agents.tools.spec_parser.bounded_schema", side_effect=ValueError("bad")):
            _meta, actions = parse_spec(_spec_with(op))

        assert [a["name"] for a in actions] == ["listPets"]
        assert "returns" not in actions[0]

    def test_the_minimal_specs_still_parse_without_returns(self):
        _meta, actions = parse_spec(MINIMAL_OPENAPI)
        assert "returns" not in actions[0]
        _meta, actions = parse_spec(MINIMAL_SWAGGER)
        assert "returns" not in actions[0]

    def test_get_actions_read_and_post_actions_write(self):
        from docsgpt.agents.tools.action_contracts import is_read_only

        spec = json.dumps({
            "openapi": "3.0.0",
            "info": {"title": "Pets", "version": "1"},
            "paths": {"/pets": {"get": {"operationId": "listPets", "responses": {}},
                                "post": {"operationId": "addPet", "responses": {}}}},
        })
        _meta, actions = parse_spec(spec)
        by_name = {a["name"]: a for a in actions}

        assert is_read_only("api_tool", by_name["listPets"]) is True
        assert is_read_only("api_tool", by_name["addPet"]) is False


def _params_spec(parameters, components, paths_extra=None):
    paths = {"/pets": {"get": {"operationId": "listPets", "parameters": parameters,
                               "responses": {"200": {"description": "OK"}}}}}
    paths.update(paths_extra or {})
    return json.dumps({
        "openapi": "3.0.0", "info": {"title": "Pets", "version": "1"},
        "servers": [{"url": "https://api.example.com"}], "paths": paths, "components": components,
    })


@pytest.mark.unit
class TestRefResolution:
    def test_a_parameter_behind_a_ref_to_a_ref_is_imported(self):
        components = {"parameters": {
            "Limit": {"$ref": "#/components/parameters/PageLimit"},
            "PageLimit": {"name": "limit", "in": "query", "schema": {"type": "integer"}},
        }}
        _meta, actions = parse_spec(_params_spec([{"$ref": "#/components/parameters/Limit"}], components))

        assert actions[0]["query_params"]["properties"]["limit"]["type"] == "integer"

    def test_an_escaped_pointer_is_decoded(self):
        shared = {"get": {"operationId": "other", "parameters": [
            {"name": "X-Trace", "in": "header", "schema": {"type": "string"}},
        ], "responses": {"200": {"description": "OK"}}}}
        parameters = [{"$ref": "#/paths/~1shared~0v1/get/parameters/0"}]
        _meta, actions = parse_spec(_params_spec(parameters, {}, {"/shared~v1": shared}))

        pets = next(a for a in actions if a["name"] == "listPets")
        assert "X-Trace" in pets["headers"]["properties"]

    def test_a_ref_cycle_drops_only_that_parameter(self):
        components = {"parameters": {
            "A": {"$ref": "#/components/parameters/B"},
            "B": {"$ref": "#/components/parameters/A"},
        }}
        parameters = [
            {"$ref": "#/components/parameters/A"},
            {"name": "q", "in": "query", "schema": {"type": "string"}},
        ]
        _meta, actions = parse_spec(_params_spec(parameters, components))

        assert list(actions[0]["query_params"]["properties"]) == ["q"]

    def test_an_external_ref_stays_unresolved(self):
        parameters = [{"$ref": "https://example.com/common.yaml#/parameters/Limit"}]
        _meta, actions = parse_spec(_params_spec(parameters, {}))

        assert actions[0]["query_params"]["properties"] == {}

    def test_a_request_body_schema_behind_a_ref_chain_is_imported(self):
        components = {"schemas": {
            "NewPet": {"$ref": "#/components/schemas/Pet"},
            "Pet": {"type": "object", "properties": {"name": {"type": "string"}}},
        }}
        spec = json.loads(_params_spec([], components))
        spec["paths"]["/pets"]["post"] = {"operationId": "addPet", "requestBody": {"content": {
            "application/json": {"schema": {"$ref": "#/components/schemas/NewPet"}}}},
            "responses": {"200": {"description": "OK"}}}
        _meta, actions = parse_spec(json.dumps(spec))

        add = next(a for a in actions if a["name"] == "addPet")
        assert "name" in add["body"]["properties"]

    def test_a_swagger_body_parameter_behind_a_ref_is_imported(self):
        spec = {
            "swagger": "2.0", "info": {"title": "Pets", "version": "1"}, "host": "api.example.com",
            "parameters": {"PetBody": {"name": "body", "in": "body", "schema": {"$ref": "#/definitions/Pet"}}},
            "definitions": {"Pet": {"type": "object", "properties": {"name": {"type": "string"}}}},
            "paths": {"/pets": {"post": {"operationId": "addPet", "parameters": [{"$ref": "#/parameters/PetBody"}],
                                         "responses": {"200": {"description": "OK"}}}}},
        }
        _meta, actions = parse_spec(json.dumps(spec))

        assert "name" in actions[0]["body"]["properties"]


SCHEMES = {
    "bearerAuth": {"type": "http", "scheme": "bearer"},
    "basicAuth": {"type": "http", "scheme": "basic", "description": "Your account email and password."},
    "headerKey": {"type": "apiKey", "in": "header", "name": "X-Api-Key"},
    "queryKey": {"type": "apiKey", "in": "query", "name": "api_key"},
    "cookieKey": {"type": "apiKey", "in": "cookie", "name": "session"},
    "oauth": {"type": "oauth2", "flows": {"clientCredentials": {"tokenUrl": "https://a.example/t", "scopes": {}}}},
    "oidc": {"type": "openIdConnect", "openIdConnectUrl": "https://a.example/.well-known/openid-configuration"},
}


def _secured_spec(security=None, op_security=None, parameters=None):
    operation = {"operationId": "getPet", "responses": {"200": {"description": "OK"}}}
    if op_security is not None:
        operation["security"] = op_security
    if parameters is not None:
        operation["parameters"] = parameters
    spec = {
        "openapi": "3.0.0", "info": {"title": "Pets", "version": "1"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {"/pets": {"get": operation}},
        "components": {"securitySchemes": SCHEMES},
    }
    if security is not None:
        spec["security"] = security
    return json.dumps(spec)


def _only_action(spec):
    _meta, actions = parse_spec(spec)
    assert len(actions) == 1
    return actions[0]


@pytest.mark.unit
class TestSecuritySchemes:
    def test_bearer_becomes_an_empty_authorization_header(self):
        action = _only_action(_secured_spec(security=[{"bearerAuth": []}]))

        entry = action["headers"]["properties"]["Authorization"]
        assert entry["value"] == ""
        assert entry["filled_by_llm"] is False
        assert entry["required"] is True
        assert entry["description"] == "HTTP bearer token (bearerAuth). Enter: Bearer <token>"

    def test_basic_becomes_an_authorization_header_with_the_scheme_description(self):
        action = _only_action(_secured_spec(security=[{"basicAuth": []}]))

        entry = action["headers"]["properties"]["Authorization"]
        assert entry["filled_by_llm"] is False
        assert entry["description"] == "Your account email and password."

    def test_an_api_key_in_a_header_is_named_after_the_header(self):
        action = _only_action(_secured_spec(security=[{"headerKey": []}]))

        assert action["headers"]["properties"]["X-Api-Key"]["filled_by_llm"] is False
        assert "Authorization" not in action["headers"]["properties"]

    def test_an_api_key_in_the_query_becomes_a_query_parameter(self):
        action = _only_action(_secured_spec(security=[{"queryKey": []}]))

        entry = action["query_params"]["properties"]["api_key"]
        assert entry == {"type": "string", "description": "API key (queryKey).", "value": "",
                         "filled_by_llm": False, "required": True, "spec_required": True}

    def test_a_required_credential_is_marked_as_the_spec_requires_it(self):
        # ``required`` follows who fills the field once the person switches it;
        # ``spec_required`` keeps what the spec said, for the "Needs a value" tag.
        action = _only_action(_secured_spec(security=[{"headerKey": [], "queryKey": []}]))

        assert action["headers"]["properties"]["X-Api-Key"]["spec_required"] is True
        assert action["query_params"]["properties"]["api_key"]["spec_required"] is True

    def test_an_operation_security_overrides_the_global_one(self):
        action = _only_action(_secured_spec(security=[{"bearerAuth": []}], op_security=[{"queryKey": []}]))

        assert "Authorization" not in action["headers"]["properties"]
        assert "api_key" in action["query_params"]["properties"]

    def test_an_empty_operation_security_means_no_auth(self):
        action = _only_action(_secured_spec(security=[{"bearerAuth": []}], op_security=[]))

        assert action["headers"]["properties"] == {}
        assert action["query_params"]["properties"] == {}

    def test_schemes_required_together_are_all_added(self):
        action = _only_action(_secured_spec(security=[{"headerKey": [], "queryKey": []}]))

        assert "X-Api-Key" in action["headers"]["properties"]
        assert "api_key" in action["query_params"]["properties"]

    @pytest.mark.parametrize(
        ("schemes", "parameter"),
        [
            ({"bearerAuth": SCHEMES["bearerAuth"], "basicAuth": SCHEMES["basicAuth"]}, "Authorization"),
            ({"first": SCHEMES["headerKey"], "second": {**SCHEMES["headerKey"], "name": "x-api-key"}}, "x-api-key"),
            ({"first": SCHEMES["queryKey"], "second": SCHEMES["queryKey"]}, "api_key"),
        ],
    )
    def test_two_required_credentials_cannot_share_a_destination(self, schemes: dict, parameter: str) -> None:
        """An unusable combination never imports a partial set of credentials."""
        spec = json.loads(_secured_spec(security=[{name: [] for name in schemes}]))
        spec["components"]["securitySchemes"] = schemes

        metadata, actions = parse_spec(json.dumps(spec))

        assert actions[0]["headers"]["properties"] == {}
        assert actions[0]["query_params"]["properties"] == {}
        assert metadata["warnings"] == [
            {"action": "getPet", "action_index": 0, "parameter": parameter, "reason": "duplicate_credential"}
        ]

    @pytest.mark.parametrize("fallback", [{"queryKey": []}, {}])
    def test_a_duplicate_credential_uses_the_next_alternative(self, fallback: dict) -> None:
        """An available fallback or anonymous access needs no warning."""
        conflict = {"headerKey": [], "bearerAuth": [], "basicAuth": []}
        metadata, actions = parse_spec(_secured_spec(security=[conflict, fallback]))

        assert actions[0]["headers"]["properties"] == {}
        assert list(actions[0]["query_params"]["properties"]) == (["api_key"] if fallback else [])
        assert metadata["warnings"] == []

    def test_distinct_destinations_can_share_a_spelling(self) -> None:
        """Header names are case insensitive, query names are case sensitive and separate."""
        spec = json.loads(_secured_spec(security=[{"header": [], "queryKey": [], "upper": []}]))
        spec["components"]["securitySchemes"].update({
            "header": {**SCHEMES["headerKey"], "name": "api_key"},
            "upper": {**SCHEMES["queryKey"], "name": "API_KEY"},
        })
        metadata, actions = parse_spec(json.dumps(spec))

        assert list(actions[0]["headers"]["properties"]) == ["api_key"]
        assert set(actions[0]["query_params"]["properties"]) == {"api_key", "API_KEY"}
        assert metadata["warnings"] == []

    def test_oauth_and_openid_connect_are_skipped(self):
        for name in ("oauth", "oidc", "cookieKey"):
            action = _only_action(_secured_spec(security=[{name: []}]))

            assert action["headers"]["properties"] == {}, name
            assert action["query_params"]["properties"] == {}, name

    def test_the_first_alternative_that_can_be_mapped_is_used(self):
        action = _only_action(_secured_spec(security=[{"oauth": ["read"]}, {"bearerAuth": []}, {"queryKey": []}]))

        assert "Authorization" in action["headers"]["properties"]
        assert action["query_params"]["properties"] == {}

    @pytest.mark.parametrize(
        "security",
        [
            [{}, {"bearerAuth": []}],
            [{"bearerAuth": []}, {}],
            [{"oauth": ["read"]}, {"bearerAuth": []}, {}],
        ],
        ids=["listed-first", "listed-last", "after-an-unmapped-one"],
    )
    def test_optional_auth_adds_the_entry_as_not_required(self, security):
        # {} lets anonymous calls through wherever it is listed: the row is there
        # to fill in, but the action doesn't need a value to work.
        action = _only_action(_secured_spec(security=security))

        entry = action["headers"]["properties"]["Authorization"]
        assert entry["value"] == ""
        assert entry["filled_by_llm"] is False
        assert entry["required"] is False
        assert "spec_required" not in entry

    def test_only_optional_auth_adds_nothing(self):
        action = _only_action(_secured_spec(security=[{}]))

        assert action["headers"]["properties"] == {}
        assert action["query_params"]["properties"] == {}

    def test_anonymous_access_after_the_mapping_limit_applies_to_all_inheriting_operations(self) -> None:
        """A global anonymous alternative makes earlier credentials optional unless overridden."""
        security = [{"bearerAuth": []}] * MAX_SECURITY_ALTERNATIVES + [{}]
        spec = json.loads(_secured_spec(security=security))
        spec["paths"]["/users"] = {"get": {"operationId": "getUser"}}
        spec["paths"]["/private"] = {"get": {"operationId": "private", "security": [{"bearerAuth": []}]}}

        _, actions = parse_spec(json.dumps(spec))

        keys = {a["name"]: a["headers"]["properties"]["Authorization"] for a in actions}
        for name in ("getPet", "getUser"):
            assert keys[name]["required"] is False
            assert "spec_required" not in keys[name]
        assert keys["private"]["spec_required"] is True

    def test_schemes_past_the_mapping_limit_are_still_skipped(self) -> None:
        """Only the anonymous access check reaches the whole list."""
        requirements = [{"oauth": []}] * MAX_SECURITY_ALTERNATIVES + [{"bearerAuth": []}]
        action = _only_action(_secured_spec(op_security=requirements))
        assert action["headers"]["properties"] == {}

    def test_optional_auth_with_nothing_mappable_adds_nothing(self):
        action = _only_action(_secured_spec(security=[{"oauth": ["read"]}, {}]))

        assert action["headers"]["properties"] == {}
        assert action["query_params"]["properties"] == {}

    def test_an_auth_header_replaces_a_parameter_the_llm_would_fill(self):
        parameters = [{"name": "authorization", "in": "header", "required": True, "schema": {"type": "string"}}]
        action = _only_action(_secured_spec(security=[{"bearerAuth": []}], parameters=parameters))

        headers = action["headers"]["properties"]
        assert list(headers) == ["Authorization"]
        assert headers["Authorization"]["filled_by_llm"] is False

    def test_a_scheme_behind_a_ref_is_resolved_and_an_external_one_skipped(self):
        spec = json.loads(_secured_spec(security=[{"local": []}]))
        spec["components"]["securitySchemes"]["local"] = {"$ref": "#/components/securitySchemes/bearerAuth"}
        spec["components"]["securitySchemes"]["remote"] = {"$ref": "https://example.com/auth.yaml#/Bearer"}
        assert "Authorization" in _only_action(json.dumps(spec))["headers"]["properties"]

        spec["security"] = [{"remote": []}]
        assert _only_action(json.dumps(spec))["headers"]["properties"] == {}

    def test_swagger_security_definitions_are_imported(self):
        spec = {
            "swagger": "2.0", "info": {"title": "Pets", "version": "1"}, "host": "api.example.com",
            "securityDefinitions": {"basic": {"type": "basic"},
                                    "key": {"type": "apiKey", "in": "header", "name": "X-Key"}},
            "security": [{"basic": []}],
            "paths": {
                "/pets": {"get": {"operationId": "list", "responses": {"200": {"description": "OK"}}}},
                "/keys": {"get": {"operationId": "keys", "security": [{"key": []}],
                                  "responses": {"200": {"description": "OK"}}}},
            },
        }
        _meta, actions = parse_spec(json.dumps(spec))
        by_name = {a["name"]: a for a in actions}

        assert by_name["list"]["headers"]["properties"]["Authorization"]["filled_by_llm"] is False
        assert list(by_name["keys"]["headers"]["properties"]) == ["X-Key"]

    def test_no_security_adds_nothing(self):
        action = _only_action(_secured_spec())

        assert action["headers"]["properties"] == {}

    def test_a_spec_without_collisions_has_no_warnings(self):
        metadata, _actions = parse_spec(_secured_spec(security=[{"queryKey": []}]))

        assert metadata["warnings"] == []


def _colliding_spec(security):
    """A ``GET /pets/{id}`` spec whose query API key ``key`` is also named ``id``."""
    spec = {
        "openapi": "3.0.0", "info": {"title": "Pets", "version": "1"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {"/pets/{id}": {"get": {
            "operationId": "getPet",
            "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "OK"}},
        }}},
        "components": {"securitySchemes": {
            "key": {"type": "apiKey", "in": "query", "name": "id"},
            "bearer": {"type": "http", "scheme": "bearer"},
        }},
        "security": security,
    }
    return json.dumps(spec)


@pytest.mark.unit
class TestQueryKeyNamedLikeAPathParameter:
    """A query API key named like a URL placeholder never replaces the path parameter."""

    def test_warning_identifies_the_action_after_name_normalization(self) -> None:
        """The warning targets its operation even when names coincide and a bad operation was skipped."""
        spec = json.loads(_colliding_spec([{"key": []}]))
        spec["paths"] = {
            "/pets": {"get": {"operationId": "get_pet", "security": []}},
            "/bad/{id}": {"get": {"operationId": "bad", "description": 1}},
            "/pets/{id}": {"get": {"operationId": "get.pet"}},
        }

        metadata, actions = parse_spec(json.dumps(spec))

        assert [action["name"] for action in actions] == ["get_pet", "get_pet"]
        assert metadata["warnings"] == [{"action": "get_pet", "action_index": 1, "parameter": "id"}]

    @staticmethod
    def _assert_id_is_the_path_parameter(action):
        assert action["query_params"]["properties"]["id"] == {
            "type": "string", "description": "", "value": "", "filled_by_llm": True, "required": True,
        }

    def test_the_collision_alone_keeps_the_path_parameter_and_warns(self):
        metadata, actions = parse_spec(_colliding_spec([{"key": []}]))

        self._assert_id_is_the_path_parameter(actions[0])
        assert actions[0]["headers"]["properties"] == {}
        assert metadata["warnings"] == [{"action": "getPet", "action_index": 0, "parameter": "id"}]

    def test_a_later_usable_alternative_is_imported_without_a_warning(self):
        metadata, actions = parse_spec(_colliding_spec([{"key": []}, {"bearer": []}]))

        self._assert_id_is_the_path_parameter(actions[0])
        authorization = actions[0]["headers"]["properties"]["Authorization"]
        assert authorization["filled_by_llm"] is False
        assert authorization["required"] is True
        assert metadata["warnings"] == []

    def test_a_multi_credential_requirement_adds_neither_credential_and_warns(self):
        metadata, actions = parse_spec(_colliding_spec([{"key": [], "bearer": []}]))

        self._assert_id_is_the_path_parameter(actions[0])
        assert actions[0]["headers"]["properties"] == {}
        assert metadata["warnings"] == [{"action": "getPet", "action_index": 0, "parameter": "id"}]

    def test_optional_auth_adds_nothing_and_does_not_warn(self):
        metadata, actions = parse_spec(_colliding_spec([{"key": []}, {}]))

        self._assert_id_is_the_path_parameter(actions[0])
        assert actions[0]["headers"]["properties"] == {}
        assert metadata["warnings"] == []

    def test_a_placeholder_in_the_server_url_is_reserved_too(self):
        spec = json.loads(_colliding_spec([{"key": []}]))
        spec["servers"] = [{"url": "https://{id}.example.com"}]
        spec["paths"] = {"/pets": {"get": {"operationId": "listPets", "responses": {"200": {"description": "OK"}}}}}
        metadata, actions = parse_spec(json.dumps(spec))

        assert actions[0]["query_params"]["properties"] == {}
        assert metadata["warnings"] == [{"action": "listPets", "action_index": 0, "parameter": "id"}]

    def test_a_late_operation_anonymous_alternative_suppresses_the_collision_warning(self) -> None:
        """Operation-level anonymous access holds even after the mapping limit."""
        spec = json.loads(_colliding_spec([{"bearer": []}]))
        operation = spec["paths"]["/pets/{id}"]["get"]
        operation["security"] = [{"key": []}] * MAX_SECURITY_ALTERNATIVES + [{}]

        metadata, actions = parse_spec(json.dumps(spec))

        self._assert_id_is_the_path_parameter(actions[0])
        assert actions[0]["headers"]["properties"] == {}
        assert metadata["warnings"] == []

    def test_an_unmappable_alternative_with_a_collision_does_not_warn(self):
        spec = json.loads(_colliding_spec([{"key": [], "oauth": []}]))
        spec["components"]["securitySchemes"]["oauth"] = SCHEMES["oauth"]
        metadata, actions = parse_spec(json.dumps(spec))

        self._assert_id_is_the_path_parameter(actions[0])
        assert metadata["warnings"] == []

    def test_a_query_key_named_like_a_plain_query_parameter_still_replaces_it(self):
        spec = json.loads(_colliding_spec([{"key": []}]))
        spec["paths"] = {"/pets": {"get": {
            "operationId": "listPets",
            "parameters": [{"name": "id", "in": "query", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "OK"}},
        }}}
        metadata, actions = parse_spec(json.dumps(spec))

        assert actions[0]["query_params"]["properties"]["id"]["filled_by_llm"] is False
        assert metadata["warnings"] == []


def _swagger(path_item, **top_level):
    """A Swagger 2.0 spec with one path, ``/items``, and any extra top-level sections."""
    return json.dumps({"swagger": "2.0", "host": "api.test", "paths": {"/items": path_item}, **top_level})


def _openapi_body(schema, schemas=None):
    """An OpenAPI 3 spec whose one operation takes ``schema`` as its JSON body."""
    return json.dumps(
        {
            "openapi": "3.0.0",
            "paths": {"/items": {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}},
            "components": {"schemas": schemas or {}},
        }
    )


def _only_action(spec):
    """The single action ``spec`` parses to."""
    _, actions = parse_spec(spec)
    assert len(actions) == 1
    return actions[0]


BODY_PARAM = {"name": "b", "in": "body", "schema": {"type": "object", "properties": {"title": {"type": "string"}}}}


@pytest.mark.unit
class TestSwaggerParameters:
    def test_form_data_becomes_the_request_body(self):
        action = _only_action(_swagger({"post": {
            "consumes": ["application/x-www-form-urlencoded"],
            "parameters": [
                {"name": "user", "in": "formData", "type": "string", "required": True},
                {"name": "age", "in": "formData", "type": "integer"},
            ],
        }}))
        fields = action["body"]["properties"]
        assert set(fields) == {"user", "age"}
        assert fields["user"]["required"] is True and fields["user"]["filled_by_llm"] is True
        assert fields["age"]["type"] == "integer" and fields["age"]["required"] is False
        assert action["body_content_type"] == "application/x-www-form-urlencoded"

    @pytest.mark.parametrize(
        "consumes, field_type, expected",
        [
            (["multipart/form-data"], "string", "multipart/form-data"),
            (["application/json"], "string", "application/x-www-form-urlencoded"),
            ([], "string", "application/x-www-form-urlencoded"),
            ([], "file", "multipart/form-data"),
        ],
    )
    def test_form_data_is_sent_as_a_form(self, consumes, field_type, expected):
        action = _only_action(_swagger({"post": {
            "consumes": consumes, "parameters": [{"name": "f", "in": "formData", "type": field_type}],
        }}))
        assert action["body_content_type"] == expected

    def test_shared_query_parameter_is_resolved(self):
        action = _only_action(_swagger(
            {"get": {"parameters": [{"$ref": "#/parameters/Limit"}]}},
            parameters={"Limit": {"name": "limit", "in": "query", "type": "integer", "required": True}},
        ))
        assert action["query_params"]["properties"]["limit"]["required"] is True

    def test_chained_shared_parameter_is_resolved(self):
        action = _only_action(_swagger(
            {"get": {"parameters": [{"$ref": "#/parameters/Alias"}]}},
            parameters={"Alias": {"$ref": "#/parameters/Limit"}, "Limit": {"name": "limit", "in": "query"}},
        ))
        assert set(action["query_params"]["properties"]) == {"limit"}

    def test_shared_body_parameter_is_resolved(self):
        action = _only_action(_swagger(
            {"post": {"parameters": [{"$ref": "#/parameters/Item"}]}}, parameters={"Item": BODY_PARAM},
        ))
        assert set(action["body"]["properties"]) == {"title"}

    def test_path_level_body_parameter_is_used(self):
        action = _only_action(_swagger({"parameters": [BODY_PARAM], "post": {}}))
        assert set(action["body"]["properties"]) == {"title"}

    def test_operation_body_replaces_the_path_level_one(self):
        own = {"name": "b", "in": "body", "schema": {"type": "object", "properties": {"own": {"type": "string"}}}}
        action = _only_action(_swagger({"parameters": [BODY_PARAM], "post": {"parameters": [own]}}))
        assert set(action["body"]["properties"]) == {"own"}

    @pytest.mark.parametrize(
        "parameter, consumes, expected",
        [
            ({"name": "f", "in": "formData", "type": "string"}, ["Multipart/Form-Data"], "multipart/form-data"),
            (
                {"name": "b", "in": "body", "schema": {"type": "object"}},
                ["application/xml", "Application/JSON; charset=utf-8"],
                "application/json",
            ),
        ],
    )
    def test_consumes_is_matched_as_a_media_type(self, parameter, consumes, expected):
        action = _only_action(_swagger({"post": {"consumes": consumes, "parameters": [parameter]}}))
        assert action["body_content_type"] == expected

    def test_spec_wide_consumes_is_inherited(self):
        action = _only_action(_swagger({"post": {"parameters": [BODY_PARAM]}}, consumes=["application/xml"]))
        assert action["body_content_type"] == "application/xml"

    def test_operation_consumes_overrides_the_spec_wide_one(self):
        action = _only_action(_swagger(
            {"post": {"consumes": ["text/plain"], "parameters": [BODY_PARAM]}}, consumes=["application/xml"],
        ))
        assert action["body_content_type"] == "text/plain"

    def test_json_is_preferred_among_the_spec_wide_consumes(self):
        action = _only_action(_swagger(
            {"post": {"parameters": [BODY_PARAM]}}, consumes=["application/xml", "application/json"],
        ))
        assert action["body_content_type"] == "application/json"


@pytest.mark.unit
class TestAllOfBody:
    BASE = {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}}

    def test_fields_of_every_part_are_merged(self):
        own = {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}
        action = _only_action(_openapi_body(
            {"allOf": [{"$ref": "#/components/schemas/Base"}, own]}, {"Base": self.BASE},
        ))
        fields = action["body"]["properties"]
        assert {name: field["required"] for name, field in fields.items()} == {"id": True, "name": True}

    def test_own_properties_are_kept_beside_all_of(self):
        action = _only_action(_openapi_body({"allOf": [self.BASE], "properties": {"note": {"type": "string"}}}))
        assert set(action["body"]["properties"]) == {"id", "note"}

    def test_required_can_name_a_field_of_another_part(self):
        base = {"type": "object", "properties": {"id": {"type": "integer"}}}
        action = _only_action(_openapi_body({"allOf": [base, {"required": ["id"]}]}))
        assert action["body"]["properties"]["id"]["required"] is True

    @pytest.mark.parametrize(
        "inherited, own, expected",
        [
            ({"type": "integer"}, {"description": "count"}, ("integer", "count")),
            ({"$ref": "#/components/schemas/Int"}, {"description": "count"}, ("integer", "count")),
            ({"type": "integer", "description": "base"}, {"$ref": "#/components/schemas/Str"}, ("string", "base")),
            ({"$ref": "#/components/schemas/Int"}, {"type": "string"}, ("string", "")),
        ],
    )
    def test_redeclared_property_keeps_what_it_does_not_override(self, inherited, own, expected):
        action = _only_action(_openapi_body(
            {"allOf": [{"properties": {"n": inherited}}], "properties": {"n": own}},
            {"Int": {"type": "integer"}, "Str": {"type": "string"}},
        ))
        field = action["body"]["properties"]["n"]
        assert (field["type"], field["description"]) == expected

    def test_schema_that_includes_itself_ends(self):
        node = {"allOf": [{"$ref": "#/components/schemas/Node"}], "properties": {"id": {"type": "integer"}}}
        action = _only_action(_openapi_body({"$ref": "#/components/schemas/Node"}, {"Node": node}))
        assert set(action["body"]["properties"]) == {"id"}


@pytest.mark.unit
class TestAllOfChain:
    def test_chain_deeper_than_the_recursion_limit(self):
        depth = sys.getrecursionlimit() + 100
        schemas = {
            f"S{i}": {"allOf": [{"$ref": f"#/components/schemas/S{i + 1}"}], "properties": {"own": {"type": "string"}}}
            for i in range(depth)
        }
        schemas["S0"]["properties"] = {"own": {"type": "integer"}}
        schemas[f"S{depth}"] = {"properties": {"deepest": {"type": "string"}}, "required": ["deepest"]}

        properties = _schema_to_properties(schemas["S0"], {"components": {"schemas": schemas}}, [SPEC_SCHEMA_NODES])

        assert properties["deepest"]["required"] is True
        assert properties["own"]["type"] == "integer"


    def test_parts_draw_from_the_budget_of_the_whole_spec(self, monkeypatch, caplog):
        """Operations sharing an ``allOf`` chain stop reading it once the budget is spent, and keep their own fields."""
        depth, operations = 20, 10
        monkeypatch.setattr(spec_parser, "SPEC_SCHEMA_NODES", depth * 3)
        schemas = {f"S{i}": {"allOf": [{"$ref": f"#/components/schemas/S{i + 1}"}]} for i in range(depth)}
        schemas[f"S{depth}"] = {"properties": {"deepest": {"type": "string"}}}
        body = {"allOf": [{"$ref": "#/components/schemas/S0"}], "properties": {"own": {"type": "string"}}}
        operation = {"requestBody": {"content": {"application/json": {"schema": body}}}}
        _, actions = parse_spec(json.dumps({
            "openapi": "3.0.0",
            "paths": {f"/{i}": {"post": operation} for i in range(operations)},
            "components": {"schemas": schemas},
        }))

        fields = [set(action["body"]["properties"]) for action in actions]
        assert fields[0] == {"own", "deepest"}
        assert fields[-1] == {"own"}
        assert len(fields) == operations
        assert caplog.text.count("used up its") == 1

    def test_an_ordinary_spec_does_not_warn_about_the_budget(self, caplog):
        _only_action(_openapi_body({"allOf": [{"properties": {"id": {"type": "integer"}}}]}))
        assert "used up its" not in caplog.text

    @pytest.mark.parametrize(
        "part", [None, "x", {"properties": ["x"]}, {"required": True}, {"required": [{}]}, {"allOf": {"a": 1}}]
    )
    def test_malformed_part_does_not_drop_the_action(self, part):
        action = _only_action(_openapi_body({"allOf": [part], "properties": {"own": {"type": "string"}}}))
        assert set(action["body"]["properties"]) == {"own"}


@pytest.mark.unit
class TestServerVariables:
    def test_defaults_fill_the_server_url(self):
        server = {
            "url": "https://{region}.api.test/{version}",
            "variables": {"region": {"default": "eu"}, "version": {"default": "v1"}},
        }
        assert _get_base_url({"openapi": "3.0.0", "servers": [server]}, False) == "https://eu.api.test/v1"

    def test_defaults_are_not_expanded_again(self):
        server = {
            "url": "https://{a}.example.com",
            "variables": {"a": {"default": "{b}{b}"}, "b": {"default": "{a}{a}"}},
        }
        assert _get_base_url({"servers": [server]}, False) == "https://{b}{b}.example.com"

    def test_oversized_expansion_is_left_unfilled(self):
        url = "https://example.com/" + "{a}" * 100
        server = {"url": url, "variables": {"a": {"default": "x" * 1000}}}
        assert _get_base_url({"servers": [server]}, False) == url

    def test_expansion_up_to_the_length_limit_is_filled(self):
        default = "x" * (MAX_BASE_URL_LENGTH - len("https://x/"))
        server = {"url": "https://x/{a}", "variables": {"a": {"default": default}}}
        assert _get_base_url({"servers": [server]}, False) == f"https://x/{default}"

    def test_variable_without_a_default_is_left_in_place(self):
        server = {"url": "https://{region}.api.test", "variables": {"region": {}}}
        assert _get_base_url({"openapi": "3.0.0", "servers": [server]}, False) == "https://{region}.api.test"

    @pytest.mark.parametrize("variables", [None, [], [{"default": "eu"}], "eu"])
    def test_variables_that_are_not_an_object_count_as_none(self, variables):
        server = {"url": "https://{region}.api.test", "variables": variables}
        assert _get_base_url({"openapi": "3.0.0", "servers": [server]}, False) == "https://{region}.api.test"


def _urls_by_action(paths):
    """{action name: url} for an OpenAPI 3 spec served from api.example.com with ``paths``."""
    spec = {"openapi": "3.0.0", "servers": [{"url": "https://api.example.com"}], "paths": paths}
    _, actions = parse_spec(json.dumps(spec))
    return {action["name"]: action["url"] for action in actions}


@pytest.mark.unit
class TestOperationServers:
    def test_path_item_servers_replace_the_spec_servers(self):
        urls = _urls_by_action(
            {
                "/files": {
                    "servers": [{"url": "https://uploads.example.com/"}],
                    "get": {"operationId": "listFiles"},
                    "post": {"operationId": "uploadFile"},
                },
                "/users": {"get": {"operationId": "listUsers"}},
            }
        )
        assert urls == {
            "listFiles": "https://uploads.example.com/files",
            "uploadFile": "https://uploads.example.com/files",
            "listUsers": "https://api.example.com/users",
        }

    def test_operation_servers_replace_the_path_item_servers(self):
        urls = _urls_by_action(
            {
                "/files": {
                    "servers": [{"url": "https://uploads.example.com"}],
                    "get": {"operationId": "listFiles"},
                    "post": {"operationId": "uploadFile", "servers": [{"url": "https://bulk.example.com"}]},
                }
            }
        )
        assert urls == {
            "listFiles": "https://uploads.example.com/files",
            "uploadFile": "https://bulk.example.com/files",
        }

    def test_operation_server_variables_are_filled(self):
        server = {"url": "https://{region}.uploads.example.com", "variables": {"region": {"default": "eu"}}}
        urls = _urls_by_action({"/files": {"post": {"operationId": "uploadFile", "servers": [server]}}})
        assert urls == {"uploadFile": "https://eu.uploads.example.com/files"}

    @pytest.mark.parametrize("servers", [[], None, "https://x.example.com", ["https://x.example.com"], [{"url": ""}]])
    def test_unusable_servers_keep_the_spec_servers(self, servers):
        urls = _urls_by_action({"/files": {"servers": servers, "get": {"operationId": "listFiles"}}})
        assert urls == {"listFiles": "https://api.example.com/files"}

    def test_relative_path_item_servers_keep_the_spec_servers(self):
        urls = _urls_by_action({"/files": {"servers": [{"url": "/v2"}], "get": {"operationId": "listFiles"}}})
        assert urls == {"listFiles": "https://api.example.com/files"}

    def test_relative_operation_servers_fall_back_to_the_path_item_servers(self):
        urls = _urls_by_action(
            {
                "/files": {
                    "servers": [{"url": "https://uploads.example.com"}],
                    "post": {"operationId": "uploadFile", "servers": [{"url": "/v2"}]},
                }
            }
        )
        assert urls == {"uploadFile": "https://uploads.example.com/files"}

    def test_github_release_asset_upload_uses_the_uploads_host(self):
        # The shape of repos/upload-release-asset in GitHub's REST API description.
        spec = {
            "openapi": "3.0.3",
            "info": {"title": "GitHub v3 REST API", "version": "1.1.4"},
            "servers": [{"url": "https://api.github.com"}],
            "paths": {
                "/repos/{owner}/{repo}/releases/{release_id}/assets": {
                    "post": {
                        "operationId": "repos/upload-release-asset",
                        "servers": [{"url": "https://uploads.github.com"}],
                    }
                }
            },
        }
        _, actions = parse_spec(json.dumps(spec))
        assert [action["url"] for action in actions] == [
            "https://uploads.github.com/repos/{owner}/{repo}/releases/{release_id}/assets"
        ]

    @pytest.mark.parametrize(
        "server",
        [
            {"url": "https://?bad"},
            {"url": "https:///files"},
            {"url": "https://[::1/v1"},
            {"url": "https://up.example.com:abc"},
            {"url": "https://up.example.com:99999"},
            {"url": "https://{region}.uploads.example.com", "variables": {"region": {}}},
            {"url": "https://up.example.com/" + "{a}" * 100, "variables": {"a": {"default": "x" * 1000}}},
        ],
    )
    def test_unusable_operation_servers_fall_back_to_the_path_item_servers(self, server):
        urls = _urls_by_action(
            {
                "/files": {
                    "servers": [{"url": "https://uploads.example.com"}],
                    "post": {"operationId": "uploadFile", "servers": [server]},
                }
            }
        )
        assert urls == {"uploadFile": "https://uploads.example.com/files"}

    @pytest.mark.parametrize(
        "server",
        [
            {"url": "https://?bad"},
            {"url": "https://up.example.com:abc"},
            {"url": "https://up.example.com:99999"},
            {"url": "https://{region}.uploads.example.com", "variables": {"region": {}}},
            {"url": "https://up.example.com/" + "{a}" * 100, "variables": {"a": {"default": "x" * 1000}}},
        ],
    )
    def test_unusable_path_item_servers_fall_back_to_the_spec_servers(self, server):
        urls = _urls_by_action({"/files": {"servers": [server], "get": {"operationId": "listFiles"}}})
        assert urls == {"listFiles": "https://api.example.com/files"}

    def test_a_valid_port_is_kept(self):
        server = {"url": "https://uploads.example.com:8443"}
        urls = _urls_by_action({"/files": {"get": {"operationId": "listFiles", "servers": [server]}}})
        assert urls == {"listFiles": "https://uploads.example.com:8443/files"}

    def test_padded_override_is_stripped_when_the_spec_has_no_server(self):
        upload = {"operationId": "uploadFile", "servers": [{"url": "  https://uploads.example.com/ "}]}
        spec = {
            "openapi": "3.0.0",
            "paths": {"/files": {"post": upload}, "/users": {"get": {"operationId": "listUsers"}}},
        }
        _, actions = parse_spec(json.dumps(spec))
        assert {action["name"]: action["url"] for action in actions} == {
            "uploadFile": "https://uploads.example.com/files",
            "listUsers": "/users",
        }

    @pytest.mark.parametrize("url", ["https://api.example.com\\@other.com", "https://up.example .com"])
    def test_ambiguous_operation_servers_fall_back_to_the_path_item_servers(self, url):
        urls = _urls_by_action(
            {
                "/files": {
                    "servers": [{"url": "https://uploads.example.com"}],
                    "post": {"operationId": "uploadFile", "servers": [{"url": url}]},
                }
            }
        )
        assert urls == {"uploadFile": "https://uploads.example.com/files"}

    @pytest.mark.parametrize("url", ["https://api.example.com\\@other.com", "https://up.example .com"])
    def test_ambiguous_path_item_servers_fall_back_to_the_spec_servers(self, url):
        urls = _urls_by_action({"/files": {"servers": [{"url": url}], "get": {"operationId": "listFiles"}}})
        assert urls == {"listFiles": "https://api.example.com/files"}

    def test_expanded_variables_and_endpoint_placeholders_are_kept(self):
        server = {
            "url": "https://{region}.uploads.example.com/{version}",
            "variables": {"region": {"default": "eu"}, "version": {"default": "v1"}},
        }
        urls = _urls_by_action({"/repos/{owner}/files": {"post": {"operationId": "uploadFile", "servers": [server]}}})
        assert urls == {"uploadFile": "https://eu.uploads.example.com/v1/repos/{owner}/files"}

    def test_expansion_up_to_the_length_limit_is_used(self):
        default = "x" * (MAX_BASE_URL_LENGTH - len("https://up.example.com/"))
        server = {"url": "https://up.example.com/{a}", "variables": {"a": {"default": default}}}
        urls = _urls_by_action({"/files": {"get": {"operationId": "listFiles", "servers": [server]}}})
        assert urls == {"listFiles": f"https://up.example.com/{default}/files"}

    def test_top_level_server_with_a_placeholder_left_is_unchanged(self):
        spec = {
            "openapi": "3.0.0",
            "servers": [{"url": "https://{region}.api.example.com", "variables": {"region": {}}}],
            "paths": {"/files": {"get": {"operationId": "listFiles"}}},
        }
        _, actions = parse_spec(json.dumps(spec))
        assert [action["url"] for action in actions] == ["https://{region}.api.example.com/files"]

    @pytest.mark.parametrize(
        "url", ["https://uploads.example.com/v1?x=1", "https://uploads.example.com/v1#frag", "https://uploads.example.com/v1?"]
    )
    def test_operation_servers_with_a_query_or_fragment_fall_back_to_the_path_item_servers(self, url):
        urls = _urls_by_action(
            {
                "/users": {
                    "servers": [{"url": "https://uploads.example.com"}],
                    "get": {"operationId": "listUsers", "servers": [{"url": url}]},
                }
            }
        )
        assert urls == {"listUsers": "https://uploads.example.com/users"}

    @pytest.mark.parametrize(
        "url", ["https://uploads.example.com/v1?x=1", "https://uploads.example.com/v1#frag", "https://uploads.example.com/v1?"]
    )
    def test_path_item_servers_with_a_query_or_fragment_fall_back_to_the_spec_servers(self, url):
        urls = _urls_by_action({"/users": {"servers": [{"url": url}], "get": {"operationId": "listUsers"}}})
        assert urls == {"listUsers": "https://api.example.com/users"}


def _authenticated_actions(top_level_server, paths):
    """{action name: (url, header names)} for a bearer-authenticated spec with ``paths``."""
    spec = {
        "openapi": "3.0.0",
        "paths": paths,
        "components": {"securitySchemes": SCHEMES},
        "security": [{"bearerAuth": []}],
    }
    if top_level_server:
        spec["servers"] = [{"url": top_level_server}]
    _, actions = parse_spec(json.dumps(spec))
    return {action["name"]: (action["url"], set(action["headers"]["properties"])) for action in actions}


@pytest.mark.unit
class TestOverrideScheme:
    def test_http_path_item_server_does_not_replace_an_https_spec_server(self):
        paths = {"/files": {"servers": [{"url": "http://uploads.example.com"}], "get": {"operationId": "listFiles"}}}
        assert _authenticated_actions("https://api.example.com", paths) == {
            "listFiles": ("https://api.example.com/files", {"Authorization"}),
        }

    def test_http_operation_server_falls_back_to_the_https_path_item_server(self):
        paths = {
            "/files": {
                "servers": [{"url": "https://uploads.example.com"}],
                "post": {"operationId": "uploadFile", "servers": [{"url": "HTTP://bulk.example.com"}]},
            }
        }
        assert _authenticated_actions("https://api.example.com", paths) == {
            "uploadFile": ("https://uploads.example.com/files", {"Authorization"}),
        }

    def test_http_override_is_used_when_the_spec_server_is_http(self):
        paths = {"/files": {"servers": [{"url": "http://uploads.example.com"}], "get": {"operationId": "listFiles"}}}
        assert _authenticated_actions("http://api.example.com", paths) == {
            "listFiles": ("http://uploads.example.com/files", {"Authorization"}),
        }

    def test_http_override_is_used_when_the_spec_has_no_server(self):
        paths = {"/files": {"servers": [{"url": "http://uploads.example.com"}], "get": {"operationId": "listFiles"}}}
        assert _authenticated_actions(None, paths) == {
            "listFiles": ("http://uploads.example.com/files", {"Authorization"}),
        }

    def test_https_override_is_used_for_an_https_spec_server(self):
        paths = {"/files": {"servers": [{"url": "https://uploads.example.com"}], "get": {"operationId": "listFiles"}}}
        assert _authenticated_actions("https://api.example.com", paths) == {
            "listFiles": ("https://uploads.example.com/files", {"Authorization"}),
        }

    def test_http_path_item_server_does_not_replace_a_padded_https_spec_server(self):
        paths = {"/files": {"servers": [{"url": "http://uploads.example.com"}], "get": {"operationId": "listFiles"}}}
        assert _authenticated_actions(" https://api.example.com/v1", paths) == {
            "listFiles": (" https://api.example.com/v1/files", {"Authorization"}),
        }

    def test_http_operation_server_does_not_replace_a_padded_https_spec_server(self):
        paths = {"/files": {"post": {"operationId": "uploadFile", "servers": [{"url": "http://uploads.example.com"}]}}}
        assert _authenticated_actions(" https://api.example.com/v1", paths) == {
            "uploadFile": (" https://api.example.com/v1/files", {"Authorization"}),
        }

    def test_padded_spec_server_is_returned_unchanged(self):
        path_item = {"servers": [{"url": "http://uploads.example.com"}], "get": {"operationId": "listFiles"}}
        spec = {"openapi": "3.0.0", "servers": [{"url": " https://api.example.com/v1"}], "paths": {"/files": path_item}}
        metadata, _ = parse_spec(json.dumps(spec))
        assert metadata["base_url"] == " https://api.example.com/v1"

    def test_http_override_is_used_when_the_padded_spec_server_is_http(self):
        paths = {"/files": {"servers": [{"url": "http://uploads.example.com"}], "get": {"operationId": "listFiles"}}}
        assert _authenticated_actions(" http://api.example.com", paths) == {
            "listFiles": ("http://uploads.example.com/files", {"Authorization"}),
        }


@pytest.mark.unit
class TestOwnServerActionIndexes:
    def test_lists_the_actions_that_use_their_own_server(self):
        own = [{"url": "https://uploads.example.com"}]
        spec = {
            "openapi": "3.0.0",
            "servers": [{"url": "https://api.example.com/v1"}],
            "paths": {
                "/skipped": "not a path item",
                "/also-skipped": {"get": "not an operation"},
                "/uploads": {"servers": own, "post": {"operationId": "upload"}},
                "/users": {"get": {"operationId": "listUsers"}},
                "/shared": {"get": {"operationId": "shared", "servers": [{"url": "https://api.example.com/v1/up"}]}},
                "/relative": {"get": {"operationId": "relative", "servers": [{"url": "/v2"}]}},
            },
        }
        metadata, actions = parse_spec(json.dumps(spec))
        assert [action["name"] for action in actions] == ["upload", "listUsers", "shared", "relative"]
        assert metadata["own_server_action_indexes"] == [0, 2]

    def test_a_spec_without_overrides_lists_none(self):
        metadata, _ = parse_spec(MINIMAL_OPENAPI)
        assert metadata["own_server_action_indexes"] == []


@pytest.mark.unit
@pytest.mark.parametrize("version", ["openapi: 3.0", "openapi: 3.1", "swagger: 2.0"])
def test_unquoted_yaml_version_is_accepted(version):
    _, actions = parse_spec(f"{version}\npaths:\n  /items:\n    get: {{}}\n")
    assert len(actions) == 1
