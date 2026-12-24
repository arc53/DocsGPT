"""Imported API inputs from the specification through the model and HTTP request."""

import json
from unittest.mock import patch

import pytest
import requests

from docsgpt.agents.tool_executor import ToolExecutor
from docsgpt.agents.tool_pins import resolve_arguments, sent_arguments
from docsgpt.agents.tools.api_tool import APITool
from docsgpt.agents.tools.spec_parser import parse_spec


def _import(schema: dict, *, swagger: bool = False) -> dict:
    """Import a single action, including a referenced record and typed HTTP parameters."""
    record = {
        "type": "object",
        "required": ["id"],
        "properties": {"id": {"type": "integer"}},
        "additionalProperties": False,
    }
    parameters = []
    for name, location, kind in [
        ("live", "path", "boolean"),
        ("min", "query", "number"),
        ("X-Test", "header", "boolean"),
    ]:
        field = {"type": kind}
        parameters.append(
            {"name": name, "in": location, "required": True, **(field if swagger else {"schema": field})}
        )
    operation = {"parameters": parameters, "responses": {"200": {"description": "OK"}}}
    if swagger:
        spec = {"swagger": "2.0", "host": "api.example.org", "definitions": {"Record": record}}
        parameters.append({"in": "body", "name": "payload", "schema": schema})
    else:
        spec = {
            "openapi": "3.1.0",
            "servers": [{"url": "https://api.example.org"}],
            "components": {"schemas": {"Record": record}},
        }
        operation["requestBody"] = {"content": {"application/json": {"schema": schema}}}
    spec["paths"] = {"/items/{live}": {"post": operation}}
    _, actions = parse_spec(json.dumps(spec))
    return json.loads(json.dumps(actions[0]))


@pytest.mark.parametrize("swagger", [False, True])
def test_import_to_request(swagger: bool) -> None:
    """Nested required names stay local, numbers keep fractions and false reaches the service."""
    ref = {"$ref": "#/definitions/Record" if swagger else "#/components/schemas/Record"}
    action = _import(
        {
            "type": "object",
            "properties": {
                "weight": {"type": "number"},
                "enabled": {"type": "boolean"},
                "rows": {"type": "array", "items": ref},
                "record": ref,
                "optional": ref,
            },
            "required": ["weight", "enabled", "rows", "record"],
        },
        swagger=swagger,
    )
    model = ToolExecutor()._build_tool_parameters(action)
    props = model["properties"]
    assert {key: prop["type"] for key, prop in props.items()} == {
        "live": "boolean",
        "min": "number",
        "X-Test": "boolean",
        "weight": "number",
        "enabled": "boolean",
        "rows": "array",
        "record": "object",
    }
    assert set(model["required"]) == set(props)
    assert props["record"]["required"] == props["rows"]["items"]["required"] == ["id"]
    assert props["record"]["properties"]["id"]["type"] == "integer"
    assert props["rows"]["items"]["additionalProperties"] is False
    assert action["body"]["properties"]["optional"]["filled_by_llm"] is False
    payload = {"weight": 1.5, "enabled": False, "rows": [{"id": 0}], "record": {"id": 7}}
    sections = resolve_arguments(action, {**payload, "live": False, "min": 0.25, "X-Test": True})
    tool = APITool({**action, "query_params": sections["query_params"], "headers": sections["headers"]})
    response = requests.Response()
    response.status_code, response._content = 200, b"{}"
    with patch("docsgpt.agents.tools.api_tool.pinned_request", return_value=response) as send:
        tool.execute_action(action["name"], **sections["body"])
    assert send.call_args.args[1] == "https://api.example.org/items/false?min=0.25"
    assert send.call_args.kwargs["headers"]["X-Test"] == "true"
    body = json.loads(send.call_args.kwargs["data"])
    assert body == payload
    assert body["enabled"] is False


def test_body_and_path_with_the_same_name_are_independent() -> None:
    """Keep the HTTP name in each section, even if an alias is also a declared input."""
    action = _import({
        "type": "object",
        "properties": {"live": {"type": "object"}, "body_live": {"type": "string"}},
        "required": ["live", "body_live"],
    })
    model = ToolExecutor()._build_tool_parameters(action)
    assert model["properties"]["live"]["type"] == "boolean"
    assert model["properties"]["body_live"]["type"] == "string"
    alias, = (k for k, v in model["properties"].items() if v["type"] == "object")
    assert alias in model["required"]
    args = {"live": False, "body_live": "separate", alias: {"x": 1}}
    sections = resolve_arguments(action, args)
    assert sections["query_params"]["live"] is False
    assert sections["body"] == {"live": {"x": 1}, "body_live": "separate"}
    assert sent_arguments(action, args) == args
    action["body"]["properties"]["live"].update(filled_by_llm=False, value={"fixed": True})
    assert resolve_arguments(action, args)["body"]["live"] == {"fixed": True}


def test_recursive_and_unspecified_inputs() -> None:
    """End a local cycle, give arrays an items schema and keep unknown types usable as text."""
    body_ref = "#/paths/~1items~1{live}/post/requestBody/content/application~1json/schema"
    action = _import(
        {
            "properties": {
                "nodes": {"type": "array", "items": {"$ref": body_ref}},
                "empty": {"type": "array"},
                "unknown": {"type": "file"},
            }
        }
    )
    props = action["body"]["properties"]
    assert props["nodes"]["items"]["type"] == "object"
    assert "$ref" not in json.dumps(props)
    assert props["empty"]["items"] == {}
    assert props["unknown"]["type"] == "string"


def test_nullable_and_inferred_fields() -> None:
    """A nullable field has one usable editor type. A mixed union has no single such type."""
    props = _import(
        {
            "type": ["object", "null"],
            "properties": {
                "flags": {"type": ["null", "array"], "items": {"type": "boolean"}},
                "profile": {"properties": {"score": {"type": "number"}}, "additionalProperties": False},
                "price": {"type": ["number", "null"]},
                "mixed": {"type": ["number", "boolean"]},
            },
        }
    )["body"]["properties"]
    assert props["flags"]["type"] == "array"
    assert props["flags"]["items"] == {"type": "boolean"}
    assert props["profile"]["type"] == "object"
    assert props["profile"]["additionalProperties"] is False
    assert props["price"]["type"] == "number"
    assert props["mixed"]["type"] == "string"


def test_nested_inputs_share_a_budget_without_consuming_response_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop expanding repeated inputs while keeping their types and the response schema."""
    monkeypatch.setattr("docsgpt.agents.tools.spec_parser.SPEC_SCHEMA_NODES", 2)
    array = {"type": "array", "items": {"type": "integer"}}
    body = {"type": "object", "properties": {"first": array, "second": array}}
    operation = {
        "requestBody": {"content": {"application/json": {"schema": body}}},
        "responses": {"200": {"content": {"application/json": {"schema": array}}}},
    }
    _, actions = parse_spec(json.dumps({"openapi": "3.0.3", "paths": {"/data": {"post": operation}}}))
    fields = actions[0]["body"]["properties"]
    assert fields["first"]["items"] == array["items"]
    assert fields["second"]["type"] == "array"
    assert fields["second"]["items"] == {}
    assert actions[0]["returns"] == array


def test_nested_object_rules_are_local_to_inputs() -> None:
    """Preserve open and closed objects through nested properties and local item references."""
    from docsgpt.agents.tools.action_contracts import bounded_schema

    nested = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "free": {"type": "object", "additionalProperties": True},
            "entry": {"$ref": "#/components/schemas/Record"},
        },
    }
    action = _import({"properties": {"options": nested}, "required": ["options"]})
    options = ToolExecutor()._build_tool_parameters(action)["properties"]["options"]
    assert options["additionalProperties"] is False
    assert options["properties"]["free"]["additionalProperties"] is True
    assert options["properties"]["entry"]["additionalProperties"] is False
    assert "additionalProperties" not in bounded_schema(nested)


@pytest.mark.parametrize("budget", [1, 2])
def test_truncated_objects_allow_omitted_required_fields(budget: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """The schema must not forbid an input just because the node allowance ran out."""
    monkeypatch.setattr("docsgpt.agents.tools.spec_parser.SPEC_SCHEMA_NODES", budget)
    closed = {
        "type": "object",
        "properties": {"first": {"type": "boolean"}, "last": {"type": "string"}},
        "required": ["last"],
        "additionalProperties": False,
    }
    action = _import({"properties": {"data": closed}, "required": ["data"]})
    data = ToolExecutor()._build_tool_parameters(action)["properties"]["data"]
    assert "last" not in data["properties"]
    assert "additionalProperties" not in data


def test_dropped_pattern_properties_do_not_close_an_array_item() -> None:
    """An allowed dynamic key must still fit the model schema after import."""
    item = {"type": "object", "patternProperties": {"^x-": {"type": "number"}}, "additionalProperties": False}
    action = _import({"properties": {"rows": {"type": "array", "items": item}}, "required": ["rows"]})
    model = ToolExecutor()._build_tool_parameters(action)
    assert "additionalProperties" not in model["properties"]["rows"]["items"]


@pytest.mark.parametrize("media", ["application/x-www-form-urlencoded", "multipart/form-data"])
def test_import_preserves_json_form_encoding(media: str) -> None:
    """Keep supported per-field media types and ignore untrusted multipart headers."""
    form = {
        "schema": {"type": "object", "properties": {"items": {"type": "array"}, "meta": {"type": "object"}}},
        "encoding": {
            "items": {"contentType": "application/json", "headers": {"X-Test": "ignored"}},
            "meta": {"contentType": "text/plain\r\nX-Other: invalid"},
        },
    }
    operation = {"requestBody": {"content": {media: form}}, "responses": {}}
    _, actions = parse_spec(json.dumps({"openapi": "3.0.0", "paths": {"/send": {"post": operation}}}))
    action = actions[0]
    assert action["body_encoding_rules"] == {"items": {"contentType": "application/json"}}
    response = requests.Response()
    response.status_code, response._content = 200, b"{}"
    with patch("docsgpt.agents.tools.api_tool.pinned_request", return_value=response) as send:
        APITool({**action, "url": "https://api.example.org/send", "headers": {}, "query_params": {}}).execute_action(
            action["name"], items=["one", False], meta={"enabled": False}
        )
    data = send.call_args.kwargs["data"]
    if media == "multipart/form-data":
        assert data.count(b"Content-Type: application/json") == 2
        assert b'["one",false]' in data and b'{"enabled":false}' in data
        assert b"X-Other" not in data
    else:
        from urllib.parse import parse_qs

        assert parse_qs(data) == {"items": ['["one",false]'], "enabled": ["false"]}


def test_nested_input_names_are_never_truncated() -> None:
    """Keep the complete wire names if they fit, and never advertise invented names."""
    shared = "x" * 100
    names = [shared + "a", shared + "b"]
    nested = {"type": "object", "properties": {k: {"type": "string"} for k in names}, "required": names}
    schema = {"properties": {"meta": nested}}
    meta = _import(schema)["body"]["properties"]["meta"]
    assert list(meta["properties"]) == names and meta["required"] == names
    nested["properties"]["y" * 9000] = {"type": "string"}
    meta = _import(schema)["body"]["properties"]["meta"]
    assert "y" * 100 not in meta["properties"]
    assert list(meta["properties"]) == names
