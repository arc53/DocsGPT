import json
import logging
from typing import Any, Dict, Iterable, Optional
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

import requests

from docsgpt.agents.tools.api_body_serializer import (
    ContentType,
    RequestBodySerializer,
)
from docsgpt.agents.tools.api_url import iter_url_placeholders
from docsgpt.agents.tools.base import Tool
from docsgpt.core.settings import settings
from docsgpt.security.safe_url import ResponseTooLargeError, UnsafeUserUrlError, pinned_request

logger = logging.getLogger(__name__)

_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})


def _display_url(url: str, secrets: Optional[Iterable[str]] = None) -> str:
    """Reduce a URL to scheme://host[:port]/path for messages and logs.

    Query strings and fragments are dropped because redirects commonly echo the
    request query and the configured query parameters often hold credentials
    (for example ``Location: /v1/orders/?api_key=...``). Values substituted from
    ``query_params`` are masked in the path, since they can also appear there
    (``/bot{token}/sendMessage``). Userinfo is never printed.

    Args:
        url: Absolute or relative URL to reduce.
        secrets: Values to mask wherever they appear in the path.

    Returns:
        URL without userinfo, query or fragment, with secret values masked.
    """
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host
    try:
        port = parsed.port
    except ValueError:
        # A malformed Location port must not turn a redirect into a generic error.
        port = None
    if port:
        netloc = f"{netloc}:{port}"

    # Decode first so a token escaped with either case (%3A or %3a) still matches,
    # and mask the longest values first so a short value cannot chew into a longer
    # one that contains it.
    path = unquote(parsed.path)
    values = sorted((str(secret) for secret in secrets or ()), key=len, reverse=True)
    for value in values:
        if value and value in path:
            path = path.replace(value, "***")

    return urlunsplit((parsed.scheme, netloc, path, "", ""))


def _http_scalar(value: Any) -> Any:
    """Use JSON spelling for booleans and text for numeric HTTP fields."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value) if isinstance(value, (int, float)) else value


class APITool(Tool):
    """
    API Tool
    A flexible tool for performing various API actions (e.g., sending messages, retrieving data) via custom user-specified APIs.
    """

    def __init__(self, config):
        self.config = config
        self.url = config.get("url", "")
        self.method = config.get("method", "GET")
        self.headers = config.get("headers", {})
        self.query_params = config.get("query_params", {})
        self.body_content_type = config.get("body_content_type", ContentType.JSON)
        self.body_encoding_rules = config.get("body_encoding_rules", {})

    def execute_action(self, action_name, **kwargs):
        """Execute an API action with the given arguments."""
        return self._make_api_call(
            self.url,
            self.method,
            self.headers,
            self.query_params,
            kwargs,
            self.body_content_type,
            self.body_encoding_rules,
        )

    def _make_api_call(
        self,
        url: str,
        method: str,
        headers: Dict[str, str],
        query_params: Dict[str, Any],
        body: Dict[str, Any],
        content_type: str = ContentType.JSON,
        encoding_rules: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Make an API call with proper body serialization and error handling.

        Args:
            url: API endpoint URL
            method: HTTP method (GET, POST, PUT, DELETE, PATCH, HEAD, OPTIONS)
            headers: Request headers dict
            query_params: URL query parameters
            body: Request body as dict
            content_type: Content-Type for serialization
            encoding_rules: OpenAPI encoding rules

        Returns:
            Dict with status, status_code, data, and message
        """
        _VALID_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}

        request_url = url
        request_headers = {name: _http_scalar(value) for name, value in (headers or {}).items()}
        query_params = {name: _http_scalar(value) for name, value in (query_params or {}).items()}
        response = None
        # One timeout for the connect, each read, and the request as a whole.
        timeout = settings.API_TOOL_TIMEOUT_SECONDS
        max_bytes = settings.API_TOOL_MAX_RESPONSE_BYTES

        if method.upper() not in _VALID_METHODS:
            return {
                "status": "error",
                "status_code": None,
                "message": f"Unsupported HTTP method: {method}",
                "data": None,
            }

        try:
            path_params_used = set()
            if query_params:
                for param_name in iter_url_placeholders(request_url):
                    if param_name in query_params:
                        safe_value = quote(str(query_params[param_name]), safe="")
                        request_url = request_url.replace(
                            f"{{{param_name}}}", safe_value
                        )
                        path_params_used.add(param_name)
            remaining_params = {
                k: v for k, v in query_params.items() if k not in path_params_used
            }
            if remaining_params:
                query_string = urlencode(remaining_params)
                separator = "&" if "?" in request_url else "?"
                request_url = f"{request_url}{separator}{query_string}"

            if body and body != {}:
                try:
                    serialized_body, body_headers = RequestBodySerializer.serialize(
                        body, content_type, encoding_rules
                    )
                    request_headers.update(body_headers)
                except ValueError as e:
                    logger.error(f"Body serialization failed: {str(e)}")
                    return {
                        "status": "error",
                        "status_code": None,
                        "message": f"Body serialization error: {str(e)}",
                        "data": None,
                    }
            else:
                serialized_body = None
            if "Content-Type" not in request_headers and method not in [
                "GET",
                "HEAD",
                "DELETE",
            ]:
                request_headers["Content-Type"] = ContentType.JSON
            logger.debug(
                f"API Call: {method} {request_url} | Content-Type: {request_headers.get('Content-Type', 'N/A')}"
            )

            response = pinned_request(
                method,
                request_url,
                data=serialized_body,
                headers=request_headers,
                timeout=timeout,
                max_bytes=max_bytes,
                total_timeout=timeout,
            )

            if response.status_code in _REDIRECT_STATUS_CODES:
                raw_location = response.headers.get("Location", "")
                if raw_location:
                    target_url = _display_url(
                        urljoin(request_url, raw_location),
                        secrets=[str(query_params[name]) for name in path_params_used],
                    )
                    msg = (
                        f"The API redirects to '{target_url}'. "
                        "The tool's URL needs updating in its settings."
                    )
                else:
                    target_url = ""
                    msg = "URL responded with a redirect but no target location."
                logger.warning(
                    f"API call redirect (not followed): {response.status_code} -> {target_url}"
                )
                return {
                    "status": "error",
                    "status_code": response.status_code,
                    "message": msg,
                    "data": None,
                }

            response.raise_for_status()

            data = self._parse_response(response)

            return {
                "status_code": response.status_code,
                "data": data,
                "message": "API call successful.",
            }
        except UnsafeUserUrlError as e:
            logger.error(f"URL validation failed: {e}")
            return {
                "status": "error",
                "status_code": None,
                "message": f"URL validation error: {e}",
                "data": None,
            }
        except ResponseTooLargeError as e:
            logger.warning(f"API response too large: {e}")
            return {
                "status": "error",
                "status_code": None,
                "message": (
                    f"Response too large: the API's response is over the {max_bytes}-byte limit "
                    "(API_TOOL_MAX_RESPONSE_BYTES)."
                ),
                "data": None,
            }
        except requests.exceptions.Timeout:
            logger.error(
                f"Request timeout for {_display_url(request_url, secrets=[str(query_params[name]) for name in path_params_used])}"
            )
            return {
                "status": "error",
                "status_code": None,
                "message": f"Request timeout ({timeout:g}s exceeded)",
                "data": None,
            }
        except requests.exceptions.ConnectionError as e:
            logger.error(f"Connection error while calling the API: {type(e).__name__}")
            return {
                "status": "error",
                "status_code": None,
                "message": "Connection error: could not reach the API.",
                "data": None,
            }
        except requests.exceptions.HTTPError as e:
            logger.error(f"HTTP error {response.status_code}: {str(e)}")
            try:
                error_data = response.json()
            except (json.JSONDecodeError, ValueError):
                error_data = response.text
            return {
                "status": "error",
                "status_code": response.status_code,
                "message": f"HTTP Error {response.status_code}",
                "data": error_data,
            }
        except requests.exceptions.RequestException as e:
            logger.error(f"Request failed: {type(e).__name__}")
            return {
                "status": "error",
                "status_code": response.status_code if response else None,
                "message": "API call failed.",
                "data": None,
            }
        except Exception as e:
            logger.error(f"Unexpected error in API call: {str(e)}", exc_info=True)
            return {
                "status": "error",
                "status_code": None,
                "message": f"Unexpected error: {str(e)}",
                "data": None,
            }

    def _parse_response(self, response: requests.Response) -> Any:
        """
        Parse response based on Content-Type header.

        JSON is parsed; anything else, binary data included, is returned as text.
        """
        content_type = response.headers.get("Content-Type", "").lower()

        if not response.content:
            return None
        # JSON response

        if "application/json" in content_type:
            try:
                return response.json()
            except json.JSONDecodeError as e:
                logger.warning(f"Failed to parse JSON response: {str(e)}")
                return response.text
        # XML response

        elif "application/xml" in content_type or "text/xml" in content_type:
            return response.text
        # Plain text response

        elif "text/plain" in content_type or "text/html" in content_type:
            return response.text
        # Binary/unknown response: decoded as text, bytes that don't decode
        # becoming replacement characters (``Response.text`` never raises).

        else:
            return response.text

    def get_actions_metadata(self):
        """Return metadata for available actions (none for API Tool - actions are user-defined)."""
        return []

    def get_config_requirements(self):
        """Return configuration requirements for the tool."""
        return {}
