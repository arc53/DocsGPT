"""Tests for docsgpt/agents/tools/spec_parser.py"""

import json
import sys

import pytest

from docsgpt.agents.tools.spec_parser import (
    MAX_BASE_URL_LENGTH,
    _extract_metadata,
    _extract_swagger_body,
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
        assert _resolve_ref(obj, {}, {}) == obj

    def test_components_ref(self):
        components = {"schemas": {"User": {"type": "object", "properties": {"name": {"type": "string"}}}}}
        obj = {"$ref": "#/components/schemas/User"}
        result = _resolve_ref(obj, components, {})
        assert result["type"] == "object"

    def test_definitions_ref(self):
        definitions = {"Pet": {"type": "object"}}
        obj = {"$ref": "#/definitions/Pet"}
        result = _resolve_ref(obj, {}, definitions)
        assert result["type"] == "object"

    def test_unsupported_ref(self):
        obj = {"$ref": "#/external/something"}
        assert _resolve_ref(obj, {}, {}) is None

    def test_non_dict_returns_none(self):
        assert _resolve_ref("string", {}, {}) is None
        assert _resolve_ref(42, {}, {}) is None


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

    def test_traverse_path_key_error(self):
        """Cover lines 173-176: _traverse_path returns None on KeyError."""
        from docsgpt.agents.tools.spec_parser import _traverse_path

        result = _traverse_path({"a": {"b": 1}}, ["a", "c"])
        assert result is None

    def test_traverse_path_non_dict_result(self):
        """Cover line 175-176: _traverse_path returns None for non-dict result."""
        from docsgpt.agents.tools.spec_parser import _traverse_path

        result = _traverse_path({"a": "string_value"}, ["a"])
        assert result is None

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
        query_params, headers = _categorize_parameters(parameters, {}, {})
        assert "q" in query_params
        assert "X-Auth" in headers
        assert "id" in query_params  # path params go to query_params

    def test_categorize_params_skips_no_name(self):
        """Cover line 205: parameters without name are skipped."""
        from docsgpt.agents.tools.spec_parser import _categorize_parameters

        parameters = [
            {"in": "query"},  # no name
        ]
        query_params, headers = _categorize_parameters(parameters, {}, {})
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
        _, content_type = _extract_swagger_body([parameter], consumes, {}, {})
        assert content_type == expected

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

        properties = _schema_to_properties(schemas["S0"], {"schemas": schemas}, {})

        assert properties["deepest"]["required"] is True
        assert properties["own"]["type"] == "integer"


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


@pytest.mark.unit
@pytest.mark.parametrize("version", ["openapi: 3.0", "openapi: 3.1", "swagger: 2.0"])
def test_unquoted_yaml_version_is_accepted(version):
    _, actions = parse_spec(f"{version}\npaths:\n  /items:\n    get: {{}}\n")
    assert len(actions) == 1
