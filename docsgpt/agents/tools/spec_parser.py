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
from docsgpt.agents.tools.api_url import iter_url_placeholders

logger = logging.getLogger(__name__)

# Schema nodes the response schemas of one spec may take together; past it, actions get no ``returns``.
SPEC_SCHEMA_NODES = 250_000
# Response codes and media types looked at per operation.
MAX_RESPONSE_CODES = 50
# ``$ref`` hops followed from one node before it counts as unresolvable.
MAX_REF_HOPS = 16
# Security alternatives and schemes mapped per operation. Anonymous access is checked separately.
MAX_SECURITY_ALTERNATIVES = 20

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
        Tuple of (metadata dict, list of action dicts). The metadata's ``warnings`` lists
        the action, zero-based action index and parameter for each required authentication conflict. The reason
        ``duplicate_credential`` distinguishes two credentials sharing one destination
        from a query API key sharing a path parameter or URL placeholder.

    Raises:
        ValueError: If the spec is invalid or uses an unsupported format
    """
    spec = _load_spec(spec_content)
    _validate_spec(spec)

    is_swagger = "swagger" in spec
    metadata = _extract_metadata(spec, is_swagger)
    warnings: List[Dict[str, Any]] = []
    actions = _extract_actions(spec, is_swagger, warnings)
    metadata["warnings"] = warnings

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
    openapi_version = spec.get("openapi", "")
    swagger_version = spec.get("swagger", "")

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
    """Extract base URL from spec (handles both OpenAPI 3.x and Swagger 2.0)."""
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
        return servers[0]["url"].rstrip("/")
    return ""


def _extract_actions(
    spec: Dict[str, Any], is_swagger: bool, warnings: Optional[List[Dict[str, Any]]] = None
) -> List[Dict[str, Any]]:
    """Extract all API operations as action definitions.

    Args:
        spec: The whole specification.
        is_swagger: Whether the spec is Swagger 2.0.
        warnings: Receives the import warnings of the actions kept, if given.

    Returns:
        The action definitions.
    """
    actions = []
    paths = spec.get("paths", {})
    base_url = _get_base_url(spec, is_swagger)
    schema_budget = [SPEC_SCHEMA_NODES]
    # Bound nested input expansion separately so importing inputs cannot starve response schemas.
    input_budget = [SPEC_SCHEMA_NODES]
    anonymous_by_list: Dict[int, bool] = {}

    for path, path_item in paths.items():
        if not isinstance(path_item, dict):
            continue
        path_params = path_item.get("parameters", [])

        for method in SUPPORTED_METHODS:
            operation = path_item.get(method)
            if not isinstance(operation, dict):
                continue
            try:
                action, collision = _build_action(
                    path=path,
                    method=method,
                    operation=operation,
                    path_params=path_params,
                    base_url=base_url,
                    spec=spec,
                    is_swagger=is_swagger,
                    anonymous_by_list=anonymous_by_list,
                    input_budget=input_budget,
                )
                returns = _response_schema(operation, spec, is_swagger, schema_budget)
                if returns:
                    action[RETURNS] = returns
                # Normalizing and truncating operation IDs can give two actions
                # the same name. Only index operations that actually survived parsing.
                if collision is not None and warnings is not None:
                    warnings.append({"action": action["name"], "action_index": len(actions), **collision})
                actions.append(action)
            except Exception as e:
                logger.warning(
                    f"Failed to parse operation {method.upper()} {path}: {e}"
                )
                continue
    return actions


def _build_action(
    path: str,
    method: str,
    operation: Dict[str, Any],
    path_params: List[Dict],
    base_url: str,
    spec: Dict[str, Any],
    is_swagger: bool,
    anonymous_by_list: Dict[int, bool],
    input_budget: List[int],
) -> Tuple[Dict[str, Any], Optional[Dict[str, str]]]:
    """Build a single action from an API operation.

    Path and query parameters share the action's ``query_params``; the tool fills each
    ``{name}`` in the URL from the entry of that name. A query API key named like a path
    parameter or a URL placeholder would replace it, so such a key is never imported (see
    :func:`_security_entries`).

    Args:
        path: The operation's path template.
        method: The HTTP method, lower-case.
        operation: The operation object.
        path_params: The parameters declared on the path item.
        base_url: The spec's server URL, without a trailing slash.
        spec: The whole specification.
        is_swagger: Whether the spec is Swagger 2.0.
        anonymous_by_list: Anonymous access by security list identity for this parse.
        input_budget: Remaining nodes for nested request schemas across this import.

    Returns:
        The action definition and any conflict that prevented importing required credentials.
    """
    action_name = _generate_action_name(operation, method, path)
    full_url = f"{base_url}{path}" if base_url else path

    all_params = path_params + operation.get("parameters", [])
    query_params, headers = _categorize_parameters(all_params, spec)
    reserved = set(iter_url_placeholders(full_url)) | _path_parameter_names(all_params, spec)
    auth_query, auth_headers, collision = _security_entries(operation, spec, is_swagger, reserved, anonymous_by_list)
    # An auth entry replaces a parameter of the same name, which the model might be asked to fill.
    auth_names = {name.lower() for name in auth_headers}
    headers = {name: prop for name, prop in headers.items() if name.lower() not in auth_names}
    headers.update(auth_headers)
    query_params.update({name: entry for name, entry in auth_query.items() if name not in reserved})

    body, body_content_type, encoding = _extract_request_body(operation, spec, is_swagger, input_budget)

    description = operation.get("summary", "") or operation.get("description", "")

    action = {
        "name": action_name,
        "url": full_url,
        "method": method.upper(),
        "description": (description or "")[:500],
        "query_params": {"type": "object", "properties": query_params},
        "headers": {"type": "object", "properties": headers},
        "body": body,
        "body_content_type": body_content_type,
        "active": True,
    }
    if encoding:
        action["body_encoding_rules"] = encoding
    return action, collision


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
        response = _resolve_ref(response, spec)
        if response is not None:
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


def _categorize_parameters(parameters: List[Dict], spec: Dict[str, Any]) -> Tuple[Dict, Dict]:
    """Categorize parameters into query params and headers."""
    query_params = {}
    headers = {}

    for param in parameters:
        resolved = _resolve_ref(param, spec)
        if not resolved or "name" not in resolved:
            continue
        location = resolved.get("in", "query")
        prop = _param_to_property(resolved, spec)

        if location in ("query", "path"):
            query_params[resolved["name"]] = prop
        elif location == "header":
            headers[resolved["name"]] = prop
    return query_params, headers


def _path_parameter_names(parameters: List[Dict], spec: Dict[str, Any]) -> Set[str]:
    """Names of the ``in: path`` parameters among ``parameters``, refs resolved.

    Args:
        parameters: The path item's and the operation's parameters.
        spec: The whole specification.

    Returns:
        The path parameter names.
    """
    names: Set[str] = set()
    for param in parameters:
        resolved = _resolve_ref(param, spec)
        if resolved and resolved.get("in") == "path" and isinstance(resolved.get("name"), str):
            names.add(resolved["name"])
    return names


def _input_type(schema: dict, *, structured: bool = False) -> str:
    """Keep a single non-null type. Complex HTTP parameters still need pre-encoded text."""
    kind = schema.get("type")
    if isinstance(kind, list):
        kinds = [item for item in kind if item != "null"]
        kind = kinds[0] if len(kinds) == 1 else None
    if structured:
        if kind in ("object", "array"):
            return kind
        if "type" not in schema:
            if "properties" in schema:
                return "object"
            if "items" in schema:
                return "array"
    return kind if kind in ("boolean", "integer", "number") else "string"


def _param_to_property(param: Dict, spec: Optional[dict] = None) -> Dict[str, Any]:
    """Convert an API parameter to an action property definition."""
    schema = _resolve_ref(param.get("schema"), spec or {}) or param

    return {
        "type": _input_type(schema),
        "description": (param.get("description", "") or "")[:200],
        "value": "",
        "filled_by_llm": param.get("required", False),
        "required": param.get("required", False),
    }


def _security_entries(
    operation: Dict[str, Any],
    spec: Dict[str, Any],
    is_swagger: bool,
    reserved: Set[str],
    anonymous_by_list: Dict[int, bool],
) -> Tuple[Dict[str, Any], Dict[str, Any], Optional[Dict[str, str]]]:
    """Empty query and header entries for the credentials an operation's security asks for.

    The operation's own ``security`` wins over the spec's, an empty list included (no auth).
    Of its alternatives the first whose schemes can all be mapped is used: ``apiKey`` in a
    header or the query, and HTTP ``bearer`` or ``basic`` as an ``Authorization`` header.
    OAuth, OpenID Connect, cookie keys, external refs, a query key named in ``reserved``
    and two credentials targeting the same slot can't be mapped. Each entry has an empty
    value for the person to fill in and is never filled by the model. An empty alternative
    (``{}``) allows anonymous calls wherever it is listed, since any one alternative is
    enough: the entries are then still added but not required. A required entry also
    carries ``spec_required``: ``required`` follows who fills the field once the person
    switches it, while ``spec_required`` keeps what the spec asked for, so the settings
    page can still say the key needs a value. It never reaches the model's schema.

    Args:
        operation: The operation object.
        spec: The whole specification.
        is_swagger: Whether the spec is Swagger 2.0 (``securityDefinitions``).
        reserved: Names a query key must not take: the URL's ``{placeholders}`` and the
            path parameters, which share the query entries.
        anonymous_by_list: Anonymous access by security list identity for this parse.

    Returns:
        ``(query entries, header entries, collision)``, entries keyed by parameter name.
        ``collision`` names the first conflicting parameter when authentication is
        required and no complete alternative was available, else None.
    """
    requirements = operation["security"] if "security" in operation else spec.get("security")
    if is_swagger:
        schemes = spec.get("securityDefinitions")
    else:
        components = spec.get("components")
        schemes = components.get("securitySchemes") if isinstance(components, dict) else None
    if not isinstance(requirements, list) or not isinstance(schemes, dict):
        return {}, {}, None
    # Global requirements and YAML aliases can serve many operations. Check the
    # entire list once while keeping scheme resolution bounded per operation.
    key = id(requirements)
    if key not in anonymous_by_list:
        anonymous_by_list[key] = any(isinstance(item, dict) and not item for item in requirements)
    optional = anonymous_by_list[key]
    collision: Optional[Dict[str, str]] = None
    for requirement in islice(requirements, MAX_SECURITY_ALTERNATIVES):
        if not isinstance(requirement, dict) or not requirement:
            continue
        names = list(islice(requirement, MAX_SECURITY_ALTERNATIVES + 1))
        if len(names) > MAX_SECURITY_ALTERNATIVES:
            continue
        mapped = [_scheme_entry(str(name), _resolve_ref(schemes.get(name), spec)) for name in names]
        if not all(mapped):
            continue
        clashing = [param for location, param, _entry in mapped if location == "query" and param in reserved]
        if clashing:
            collision = collision or {"parameter": clashing[0]}
            continue
        query: Dict[str, Any] = {}
        headers: Dict[str, Any] = {}
        destinations = set()
        for location, param, entry in mapped:
            destination = (location, param.lower() if location == "header" else param)
            if destination in destinations:
                collision = collision or {"parameter": param, "reason": "duplicate_credential"}
                break
            destinations.add(destination)
            entry["required"] = not optional
            if not optional:
                entry["spec_required"] = True
            (query if location == "query" else headers)[param] = entry
        else:
            return query, headers, None
    return {}, {}, None if optional else collision


def _scheme_entry(name: str, scheme: Optional[Dict[str, Any]]) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """Where a security scheme's credential goes and its empty entry, or None if it can't be mapped.

    Args:
        name: The scheme's name in the spec.
        scheme: The resolved security scheme object.

    Returns:
        ``(location, parameter name, entry)`` with location ``"query"`` or ``"header"``.
    """
    if not isinstance(scheme, dict):
        return None
    kind = scheme.get("type")
    http = str(scheme.get("scheme") or "").lower() if kind == "http" else ""
    key_name = scheme.get("name")
    if kind == "apiKey" and scheme.get("in") in ("header", "query") and isinstance(key_name, str) and key_name:
        location, param, hint = scheme["in"], key_name, f"API key ({name})."
    elif kind == "basic" or http == "basic":
        location, param = "header", "Authorization"
        hint = f"HTTP basic credentials ({name}). Enter: Basic <base64 of user:password>"
    elif http == "bearer":
        location, param, hint = "header", "Authorization", f"HTTP bearer token ({name}). Enter: Bearer <token>"
    else:
        return None
    description = scheme.get("description") if isinstance(scheme.get("description"), str) else ""
    entry = {
        "type": "string",
        "description": (description.strip() or hint)[:200],
        "value": "",
        "filled_by_llm": False,
        "required": True,
    }
    return location, param, entry


def _extract_request_body(
    operation: Dict[str, Any],
    spec: Dict[str, Any],
    is_swagger: bool,
    input_budget: List[int],
) -> Tuple[Dict, str, Dict]:
    """Extract the body, media type and supported per-field form encodings."""
    encoding = {}
    empty = {"type": "object", "properties": {}}
    content_types = [
        "application/json",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
        "text/plain",
        "application/xml",
    ]

    if is_swagger:
        consumes = operation.get("consumes", [])
        params = (_resolve_ref(p, spec) for p in operation.get("parameters", []))
        body_param = next((p for p in params if p and p.get("in") == "body"), None)
        if not body_param:
            return empty, "application/json", {}
        selected_type = consumes[0] if consumes else "application/json"
        schema = body_param.get("schema", {})
    else:
        request_body = operation.get("requestBody", {})
        if not request_body:
            return empty, "application/json", {}
        request_body = _resolve_ref(request_body, spec) or {}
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
        if selected_type in ("multipart/form-data", "application/x-www-form-urlencoded"):
            encoding = content[selected_type].get("encoding")
    body = _body_parameters(schema, spec, input_budget)
    rules = {}
    if isinstance(encoding, dict):
        for name in body["properties"]:
            rule = encoding.get(name)
            if not isinstance(rule, dict):
                continue
            # Only copy supported tokens. Raw spec values and headers must
            # never become multipart headers.
            media = rule.get("contentType")
            fields = {}
            if isinstance(media, str) and re.fullmatch(
                r"(?:application/(?:json|xml|octet-stream)|text/plain)(?:; *charset=utf-8)?", media, re.I | re.ASCII
            ):
                fields["contentType"] = media.lower()
            if rule.get("style") in ("form", "deepObject"):
                fields["style"] = rule["style"]
            if isinstance(rule.get("explode"), bool):
                fields["explode"] = rule["explode"]
            if fields:
                rules[name] = fields
    return body, selected_type, rules


def _body_parameters(schema: dict, spec: dict, budget: list[int]) -> dict:
    """Keep an object's own required children separate from its presence in the request.

    Args:
        schema: The body schema, possibly a local reference.
        spec: The document containing referenced definitions.
        budget: Shared node allowance for expanding structured fields.

    Returns:
        The action's body section. A nested required list belongs to the object,
        so its own required flag goes on the enclosing section instead.
    """
    schema = _resolve_ref(schema, spec) or {}
    body: dict = {"type": "object", "properties": {}}
    if _input_type(schema, structured=True) != "object":
        return body
    required = set(schema.get("required", []))
    for name, raw in schema.get("properties", {}).items():
        field = _resolve_ref(raw, spec)
        if field is None:
            continue
        prop = {
            "type": _input_type(field, structured=True),
            "description": (field.get("description") or "")[:200],
            "value": "",
            "filled_by_llm": name in required,
            "required": name in required,
        }
        kind = prop["type"]
        if kind in ("array", "object"):
            nested = bounded_schema(field, root=spec, budget=budget, input_schema=True) or {}
            if kind == "array":
                prop["items"] = nested.get("items", {})
            else:
                prop["properties"] = nested.get("properties", {})
                if "additionalProperties" in nested:
                    prop["additionalProperties"] = nested["additionalProperties"]
                if nested.get("required"):
                    prop["required"] = nested["required"]
                    if name in required:
                        body.setdefault("required", []).append(name)
        body["properties"][name] = prop
    return body


def _resolve_ref(obj: Any, spec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Follow ``obj``'s local ``$ref`` chain in ``spec`` to the object it names.

    Every place the parser meets a ``$ref`` goes through here. JSON-pointer escapes
    (``~1`` for ``/``, ``~0`` for ``~``) are decoded, a ref to a ref is followed, and a
    cycle or a chain longer than ``MAX_REF_HOPS`` counts as unresolvable. External refs
    (another file or a URL) are never fetched.

    Args:
        obj: A spec node, possibly ``{"$ref": "#/..."}``.
        spec: The whole specification, the root local pointers are read from.

    Returns:
        The dict the chain ends at, or None when it ends at no dict.
    """
    seen = set()
    while isinstance(obj, dict) and "$ref" in obj:
        ref = obj["$ref"]
        if not isinstance(ref, str) or ref in seen or len(seen) >= MAX_REF_HOPS:
            logger.debug(f"Unresolvable ref chain at: {ref!r}"[:300])
            return None
        seen.add(ref)
        obj = resolve_pointer(spec, ref)
        if obj is None:
            logger.debug(f"Unsupported ref path: {ref}"[:300])
    return obj if isinstance(obj, dict) else None
