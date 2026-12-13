"""
API Specification Parser

Parses OpenAPI 3.x and Swagger 2.0 specifications and converts them
to API Tool action definitions for use in DocsGPT.
"""

import json
import logging
import re
from itertools import islice
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from docsgpt.agents.tools.action_contracts import RETURNS, bounded_schema, resolve_pointer

logger = logging.getLogger(__name__)

# Schema nodes the response schemas of one spec may take together; past it, actions get no ``returns``.
SPEC_SCHEMA_NODES = 250_000
# Response codes and media types looked at per operation.
MAX_RESPONSE_CODES = 50

# Content types a Swagger 2.0 ``formData`` field can be sent as, the default first.
FORM_CONTENT_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")

# Longest base URL that filling in a server's variables may produce.
MAX_BASE_URL_LENGTH = 2048

SUPPORTED_METHODS = frozenset(
    {"get", "post", "put", "delete", "patch", "head", "options"}
)


def parse_spec(spec_content: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    Parse an API specification and convert operations to action definitions.

    Supports OpenAPI 3.x and Swagger 2.0 formats in JSON or YAML.

    Args:
        spec_content: Raw specification content as string

    Returns:
        Tuple of (metadata dict, list of action dicts)

    Raises:
        ValueError: If the spec is invalid or uses an unsupported format
    """
    spec = _load_spec(spec_content)
    _validate_spec(spec)

    is_swagger = "swagger" in spec
    metadata = _extract_metadata(spec, is_swagger)
    actions = _extract_actions(spec, is_swagger)

    return metadata, actions


def _load_spec(content: str) -> Dict[str, Any]:
    """Parse spec content from JSON or YAML string."""
    content = content.strip()
    if not content:
        raise ValueError("Empty specification content")
    try:
        if content.startswith("{"):
            return json.loads(content)
        return yaml.safe_load(content)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON format: {e.msg}")
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML format: {e}")


def _validate_spec(spec: Dict[str, Any]) -> None:
    """Validate spec version and required fields."""
    if not isinstance(spec, dict):
        raise ValueError("Specification must be a valid object")
    # An unquoted YAML version (``openapi: 3.0``) loads as a number.
    openapi_version = str(spec.get("openapi", ""))
    swagger_version = str(spec.get("swagger", ""))

    if not (openapi_version.startswith("3.") or swagger_version == "2.0"):
        raise ValueError(
            "Unsupported specification version. Expected OpenAPI 3.x or Swagger 2.0"
        )
    if "paths" not in spec or not spec["paths"]:
        raise ValueError("No API paths defined in the specification")


def _extract_metadata(spec: Dict[str, Any], is_swagger: bool) -> Dict[str, Any]:
    """Extract API metadata from specification."""
    info = spec.get("info", {})
    base_url = _get_base_url(spec, is_swagger)

    return {
        "title": info.get("title", "Untitled API"),
        "description": (info.get("description", "") or "")[:500],
        "version": info.get("version", ""),
        "base_url": base_url,
    }


def _get_base_url(spec: Dict[str, Any], is_swagger: bool) -> str:
    """Extract base URL from spec (handles both OpenAPI 3.x and Swagger 2.0).

    An OpenAPI server's ``{variables}`` are filled with their defaults (see :func:`_fill_server_variables`).
    """
    if is_swagger:
        schemes = spec.get("schemes", ["https"])
        host = spec.get("host", "")
        base_path = spec.get("basePath", "")
        if host:
            scheme = schemes[0] if schemes else "https"
            return f"{scheme}://{host}{base_path}".rstrip("/")
        return ""
    servers = spec.get("servers", [])
    if servers and isinstance(servers, list) and servers[0].get("url"):
        return _fill_server_variables(servers[0]["url"], servers[0].get("variables") or {}).rstrip("/")
    return ""


def _fill_server_variables(url: str, variables: Dict[str, Any]) -> str:
    """Replace each ``{name}`` in a server URL with that variable's default.

    A variable without a default is left in place, and defaults are not searched for further variables. The URL is
    returned unchanged when filling it would exceed ``MAX_BASE_URL_LENGTH``, so a small spec can't build a huge one.
    """
    defaults = {
        str(name): str(variable["default"])
        for name, variable in variables.items()
        if isinstance(variable, dict) and isinstance(variable.get("default"), (str, int, float))
    }
    placeholder = re.compile(r"\{([^{}]+)\}")
    filled_length = len(url) + sum(
        len(defaults[match[1]]) - len(match[0]) for match in placeholder.finditer(url) if match[1] in defaults
    )
    if filled_length > MAX_BASE_URL_LENGTH:
        return url
    return placeholder.sub(lambda match: defaults.get(match[1], match[0]), url)


def _extract_actions(spec: Dict[str, Any], is_swagger: bool) -> List[Dict[str, Any]]:
    """Extract all API operations as action definitions."""
    actions = []
    paths = spec.get("paths", {})
    base_url = _get_base_url(spec, is_swagger)

    components = spec.get("components", {})
    definitions = spec.get("definitions", {})
    schema_budget = [SPEC_SCHEMA_NODES]

    for path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        path_params = path_item.get("parameters") or []

        for method in SUPPORTED_METHODS:
            operation = path_item.get(method)
            if not isinstance(operation, dict):
                continue
            try:
                action = _build_action(
                    path=path,
                    method=method,
                    operation=operation,
                    parameters=_merge_parameters(path_params, operation.get("parameters") or [], spec),
                    consumes=operation.get("consumes", spec.get("consumes")) or [],
                    base_url=base_url,
                    components=components,
                    definitions=definitions,
                    is_swagger=is_swagger,
                )
                returns = _response_schema(operation, spec, is_swagger, schema_budget)
                if returns:
                    action[RETURNS] = returns
                actions.append(action)
            except Exception as e:
                logger.warning(
                    f"Failed to parse operation {method.upper()} {path}: {e}"
                )
                continue
    return actions


def _merge_parameters(path_params: List[Any], operation_params: List[Any], spec: Dict[str, Any]) -> List[Dict]:
    """The parameters that apply to an operation, with references resolved against the whole spec.

    Args:
        path_params: Parameters declared on the path, shared by its operations.
        operation_params: The operation's own parameters; one with the same name and location as a path
            parameter replaces it, and so does a Swagger 2.0 body, which is unique whatever its name.
        spec: The specification, for references such as Swagger 2.0's ``#/parameters/Limit``.

    Returns:
        The parameter objects; one that does not resolve is left out.
    """
    merged: Dict[Tuple[Any, Any], Dict] = {}
    for param in [*path_params, *operation_params]:
        if isinstance(param, dict) and "$ref" in param:
            param = resolve_pointer(spec, param["$ref"])
        if not isinstance(param, dict):
            continue
        location = param.get("in")
        merged[(location, None if location == "body" else param.get("name"))] = param
    return list(merged.values())


def _build_action(
    path: str,
    method: str,
    operation: Dict[str, Any],
    parameters: List[Dict],
    consumes: List[str],
    base_url: str,
    components: Dict[str, Any],
    definitions: Dict[str, Any],
    is_swagger: bool,
) -> Dict[str, Any]:
    """Build a single action from an API operation.

    Args:
        path: The operation's path, appended to ``base_url``.
        method: The HTTP method, in any case.
        operation: The operation object.
        parameters: The resolved parameters that apply to it (see :func:`_merge_parameters`).
        consumes: The Swagger 2.0 request content types that apply to it.
        base_url: The API's base URL, or an empty string.
        components: The OpenAPI 3.x ``components`` section.
        definitions: The Swagger 2.0 ``definitions`` section.
        is_swagger: Whether the spec is Swagger 2.0.

    Returns:
        The action definition.
    """
    action_name = _generate_action_name(operation, method, path)
    full_url = f"{base_url}{path}" if base_url else path

    query_params, headers = _categorize_parameters(parameters, components, definitions)

    if is_swagger:
        body, body_content_type = _extract_swagger_body(parameters, consumes, components, definitions)
    else:
        body, body_content_type = _extract_request_body(operation, components, definitions)

    description = operation.get("summary", "") or operation.get("description", "")

    return {
        "name": action_name,
        "url": full_url,
        "method": method.upper(),
        "description": (description or "")[:500],
        "query_params": {"type": "object", "properties": query_params},
        "headers": {"type": "object", "properties": headers},
        "body": {"type": "object", "properties": body},
        "body_content_type": body_content_type,
        "active": True,
    }


def _success_response(responses: Any, spec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The operation's success response: 200, else the lowest other 2xx, else ``2XX``; refs resolved."""
    if not isinstance(responses, dict):
        return None
    codes = sorted(
        str(code) for code in islice(responses, MAX_RESPONSE_CODES) if re.fullmatch(r"2\d\d", str(code))
    )
    for code in ([c for c in codes if c == "200"] + [c for c in codes if c != "200"] + ["2XX", "2xx"]):
        response = responses.get(code)
        if response is None:
            response = responses.get(int(code)) if code.isdigit() else None
        for _ in range(5):
            if not (isinstance(response, dict) and isinstance(response.get("$ref"), str)):
                break
            response = resolve_pointer(spec, response["$ref"])
        if isinstance(response, dict):
            return response
    return None


def _response_schema(
    operation: Dict[str, Any], spec: Dict[str, Any], is_swagger: bool, budget: List[int]
) -> Optional[Dict[str, Any]]:
    """JSON Schema of the operation's 2xx JSON response body, bounded and charged to ``budget``; None without one."""
    if budget[0] <= 0:
        return None
    try:
        return _json_response_schema(operation, spec, is_swagger, budget)
    except Exception as e:  # noqa: BLE001 - a malformed response section must not drop the action
        logger.debug(f"Skipping the response schema of {operation.get('operationId')}: {e}")
        return None


def _json_response_schema(
    operation: Dict[str, Any], spec: Dict[str, Any], is_swagger: bool, budget: List[int]
) -> Optional[Dict[str, Any]]:
    """The body of :func:`_response_schema`, which may raise on a malformed spec."""
    response = _success_response(operation.get("responses"), spec)
    if response is None:
        return None
    if is_swagger:
        schema = response.get("schema")
    else:
        content = response.get("content")
        if not isinstance(content, dict):
            return None
        types = list(islice(content, MAX_RESPONSE_CODES))
        media = next((content[t] for t in types if str(t).split(";")[0].strip() == "application/json"), None)
        if media is None:
            media = next((content[t] for t in types if "json" in str(t).split(";")[0]), None)
        if media is None:
            media = content.get("*/*")
        schema = media.get("schema") if isinstance(media, dict) else None
    return bounded_schema(schema, root=spec, budget=budget)


def _generate_action_name(operation: Dict[str, Any], method: str, path: str) -> str:
    """Generate a valid action name from operationId or method+path."""
    if operation.get("operationId"):
        name = operation["operationId"]
    else:
        path_slug = re.sub(r"[{}]", "", path)
        path_slug = re.sub(r"[^a-zA-Z0-9]", "_", path_slug)
        path_slug = re.sub(r"_+", "_", path_slug).strip("_")
        name = f"{method}_{path_slug}"
    name = re.sub(r"[^a-zA-Z0-9_-]", "_", name)
    return name[:64]


def _categorize_parameters(
    parameters: List[Dict],
    components: Dict[str, Any],
    definitions: Dict[str, Any],
) -> Tuple[Dict, Dict]:
    """Categorize parameters into query params and headers."""
    query_params = {}
    headers = {}

    for param in parameters:
        resolved = _resolve_ref(param, components, definitions)
        if not resolved or "name" not in resolved:
            continue
        location = resolved.get("in", "query")
        prop = _param_to_property(resolved)

        if location in ("query", "path"):
            query_params[resolved["name"]] = prop
        elif location == "header":
            headers[resolved["name"]] = prop
    return query_params, headers


def _param_to_property(param: Dict) -> Dict[str, Any]:
    """Convert an API parameter to an action property definition."""
    schema = param.get("schema", {})
    param_type = schema.get("type", param.get("type", "string"))

    mapped_type = "integer" if param_type in ("integer", "number") else "string"

    return {
        "type": mapped_type,
        "description": (param.get("description", "") or "")[:200],
        "value": "",
        "filled_by_llm": param.get("required", False),
        "required": param.get("required", False),
    }


def _extract_swagger_body(
    parameters: List[Dict],
    consumes: List[str],
    components: Dict[str, Any],
    definitions: Dict[str, Any],
) -> Tuple[Dict, str]:
    """Extract a Swagger 2.0 request body, declared as one ``body`` parameter or as ``formData`` fields.

    Args:
        parameters: The operation's resolved parameters.
        consumes: The request content types that apply to it, in the spec's order.
        components: Passed on to resolve references.
        definitions: The spec's schemas.

    Returns:
        Tuple of (body properties, content type). A JSON body is preferred when the operation takes one, as it
        is for OpenAPI 3.x; form fields are always sent as a form, multipart when one of them is a file.
    """
    media_types = [str(content_type).split(";")[0].strip().lower() for content_type in consumes]
    body_param = next((p for p in parameters if p.get("in") == "body"), None)
    if body_param:
        selected_type = "application/json"
        if consumes and selected_type not in media_types:
            selected_type = consumes[0]
        return _schema_to_properties(body_param.get("schema", {}), components, definitions), selected_type

    fields = {p["name"]: p for p in parameters if p.get("in") == "formData" and "name" in p}
    if not fields:
        return {}, "application/json"
    if any(field.get("type") == "file" for field in fields.values()):
        selected_type = "multipart/form-data"
    else:
        selected_type = next((ct for ct in media_types if ct in FORM_CONTENT_TYPES), FORM_CONTENT_TYPES[0])
    return {name: _param_to_property(field) for name, field in fields.items()}, selected_type


def _extract_request_body(
    operation: Dict[str, Any],
    components: Dict[str, Any],
    definitions: Dict[str, Any],
) -> Tuple[Dict, str]:
    """Extract an OpenAPI 3.x request body's properties and content type."""
    content_types = [
        "application/json",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
        "text/plain",
        "application/xml",
    ]

    request_body = operation.get("requestBody", {})
    if not request_body:
        return {}, "application/json"
    request_body = _resolve_ref(request_body, components, definitions)
    content = request_body.get("content", {})

    selected_type = "application/json"
    schema = {}

    for ct in content_types:
        if ct in content:
            selected_type = ct
            schema = content[ct].get("schema", {})
            break
    if not schema and content:
        first_type = next(iter(content))
        selected_type = first_type
        schema = content[first_type].get("schema", {})
    properties = _schema_to_properties(schema, components, definitions)
    return properties, selected_type


def _schema_to_properties(
    schema: Dict,
    components: Dict[str, Any],
    definitions: Dict[str, Any],
) -> Dict[str, Any]:
    """Convert an object schema, with the parts its ``allOf`` combines, to action body properties."""
    fields: Dict[str, Any] = {}
    required: Set[str] = set()
    _collect_fields(schema, components, definitions, fields, required)

    properties = {}
    for prop_name, prop_schema in fields.items():
        resolved = _resolve_ref(prop_schema, components, definitions)
        if not isinstance(resolved, dict):
            continue
        prop_type = resolved.get("type", "string")
        mapped_type = "integer" if prop_type in ("integer", "number") else "string"

        properties[prop_name] = {
            "type": mapped_type,
            "description": (resolved.get("description", "") or "")[:200],
            "value": "",
            "filled_by_llm": prop_name in required,
            "required": prop_name in required,
        }
    return properties


def _collect_fields(
    schema: Any,
    components: Dict[str, Any],
    definitions: Dict[str, Any],
    fields: Dict[str, Any],
    required: Set[str],
) -> None:
    """Add an object schema's property schemas and required names to ``fields`` and ``required``.

    ``allOf`` parts are read first, so the schema's own properties win over the ones it extends. Each schema is
    read once, which also ends one that includes itself. The walk keeps its own stack because a spec can chain
    more ``allOf`` references than Python can recurse into.
    """
    seen: Set[int] = set()
    stack = [(schema, False)]
    while stack:
        current, parts_read = stack.pop()
        if parts_read:
            if current.get("type", "object") == "object":
                fields.update(current.get("properties") or {})
                required.update(current.get("required") or [])
            continue
        current = _resolve_ref(current, components, definitions)
        if not current or id(current) in seen:
            continue
        seen.add(id(current))
        stack.append((current, True))
        stack.extend((part, False) for part in reversed(current.get("allOf") or []))


def _resolve_ref(
    obj: Any,
    components: Dict[str, Any],
    definitions: Dict[str, Any],
) -> Optional[Dict]:
    """Resolve $ref references in the specification."""
    if not isinstance(obj, dict):
        return obj if isinstance(obj, dict) else None
    if "$ref" not in obj:
        return obj
    ref_path = obj["$ref"]

    if ref_path.startswith("#/components/"):
        parts = ref_path.replace("#/components/", "").split("/")
        return _traverse_path(components, parts)
    elif ref_path.startswith("#/definitions/"):
        parts = ref_path.replace("#/definitions/", "").split("/")
        return _traverse_path(definitions, parts)
    logger.debug(f"Unsupported ref path: {ref_path}")
    return None


def _traverse_path(obj: Dict, parts: List[str]) -> Optional[Dict]:
    """Traverse a nested dictionary using path parts."""
    try:
        for part in parts:
            obj = obj[part]
        return obj if isinstance(obj, dict) else None
    except (KeyError, TypeError):
        return None
