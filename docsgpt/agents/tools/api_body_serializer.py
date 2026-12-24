import base64
import json
import logging
import re
from enum import Enum
from typing import Any, Dict, Optional, Union
from urllib.parse import quote, urlencode
from xml.etree import ElementTree

logger = logging.getLogger(__name__)


def _media_type(content_type: str) -> str:
    """Select the encoder independently of media type parameters."""
    return content_type.partition(";")[0].strip().lower()


def _form_text(value: Any) -> str:
    """Use lowercase form tokens for booleans without changing literal strings."""
    return json.dumps(value) if isinstance(value, bool) else str(value)


class ContentType(str, Enum):
    """Supported content types for request bodies."""

    JSON = "application/json"
    FORM_URLENCODED = "application/x-www-form-urlencoded"
    MULTIPART_FORM_DATA = "multipart/form-data"
    TEXT_PLAIN = "text/plain"
    XML = "application/xml"
    OCTET_STREAM = "application/octet-stream"


class RequestBodySerializer:
    """Serializes request bodies according to content-type and OpenAPI 3.1 spec."""

    @staticmethod
    def serialize(
        body_data: Dict[str, Any],
        content_type: str = ContentType.JSON,
        encoding_rules: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> tuple[Union[str, bytes], Dict[str, str]]:
        """
        Serialize body data to appropriate format.

        Args:
            body_data: Dictionary of body parameters
            content_type: Content-Type header value
            encoding_rules: OpenAPI Encoding Object rules per field

        Returns:
            Tuple of (serialized_body, updated_headers_dict)

        Raises:
            ValueError: If serialization fails
        """
        if not body_data:
            return None, {}

        try:
            content_type_lower = _media_type(content_type)

            if content_type_lower == ContentType.JSON:
                return RequestBodySerializer._serialize_json(body_data)

            elif content_type_lower == ContentType.FORM_URLENCODED:
                return RequestBodySerializer._serialize_form_urlencoded(
                    body_data, encoding_rules
                )

            elif content_type_lower == ContentType.MULTIPART_FORM_DATA:
                return RequestBodySerializer._serialize_multipart_form_data(
                    body_data, encoding_rules
                )

            elif content_type_lower == ContentType.TEXT_PLAIN:
                return RequestBodySerializer._serialize_text_plain(body_data)

            elif content_type_lower == ContentType.XML:
                return RequestBodySerializer._serialize_xml(body_data)

            elif content_type_lower == ContentType.OCTET_STREAM:
                return RequestBodySerializer._serialize_octet_stream(body_data)

            else:
                logger.warning(
                    f"Unknown content type: {content_type}, treating as JSON"
                )
                return RequestBodySerializer._serialize_json(body_data)

        except Exception as e:
            logger.error(f"Error serializing body: {str(e)}", exc_info=True)
            raise ValueError(f"Failed to serialize request body: {str(e)}")

    @staticmethod
    def _serialize_json(body_data: Dict[str, Any]) -> tuple[str, Dict[str, str]]:
        """Serialize body as JSON per OpenAPI spec."""
        try:
            serialized = json.dumps(
                body_data, separators=(",", ":"), ensure_ascii=False
            )
            headers = {"Content-Type": ContentType.JSON.value}
            return serialized, headers
        except (TypeError, ValueError) as e:
            raise ValueError(f"Failed to serialize JSON body: {str(e)}")

    @staticmethod
    def _serialize_form_urlencoded(
        body_data: Dict[str, Any],
        encoding_rules: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> tuple[str, Dict[str, str]]:
        """Serialize body as application/x-www-form-urlencoded per RFC1866/RFC3986."""
        encoding_rules = encoding_rules or {}
        params = []
        field_owners: Dict[str, str] = {}

        for key, value in body_data.items():
            if value is None:
                continue

            rule = encoding_rules.get(key, {})
            style = rule.get("style", "form")
            explode = rule.get("explode", style == "form")
            content_type = rule.get("contentType", "text/plain")

            serialized_value = RequestBodySerializer._serialize_form_value(
                value, style, explode, content_type, key
            )

            # Exploded objects can shadow a fixed sibling. Repeated names are
            # valid for an array, but must all come from the same parameter.
            pairs = serialized_value if isinstance(serialized_value, list) else [(key, serialized_value)]
            for name, item in pairs:
                if field_owners.setdefault(name, key) != key:
                    raise ValueError("Cannot encode conflicting form fields")
                params.append((name, item))

        # Values are raw here; urlencode does the single percent-encoding
        # pass (space becomes +), matching what servers decode once.
        serialized = urlencode(params, safe="")
        headers = {"Content-Type": ContentType.FORM_URLENCODED.value}
        return serialized, headers

    @staticmethod
    def _serialize_form_value(
        value: Any, style: str, explode: bool, content_type: str, key: str
    ) -> Union[str, list[tuple[str, str]]]:
        """Serialize individual form value with encoding rules.

        Returns a raw (unencoded) string, or a list of raw (name, value)
        pairs for exploded dicts/lists; the caller percent-encodes once.
        """
        if isinstance(value, (dict, list, tuple)):
            if _media_type(content_type) == ContentType.JSON:
                return json.dumps(value, separators=(",", ":"))
            # OpenAPI does not define how to explode nested containers. Keep
            # their original single JSON field instead of sending Python repr.
            children = value.values() if isinstance(value, dict) else value
            if _media_type(content_type) != ContentType.XML and any(
                isinstance(v, (dict, list, tuple)) for v in children
            ):
                return json.dumps(value, separators=(",", ":"))

        if isinstance(value, dict):
            if _media_type(content_type) == ContentType.XML:
                return RequestBodySerializer._dict_to_xml(value)
            else:
                if style == "deepObject" and explode:
                    return [(f"{key}[{k}]", _form_text(v)) for k, v in value.items()]
                elif explode:
                    return [(str(k), _form_text(v)) for k, v in value.items()]
                else:
                    return ",".join(f"{k},{_form_text(v)}" for k, v in value.items())

        elif isinstance(value, (list, tuple)):
            if explode:
                return [(key, _form_text(item)) for item in value]
            else:
                return ",".join(_form_text(v) for v in value)

        else:
            return _form_text(value)

    @staticmethod
    def _serialize_multipart_form_data(
        body_data: Dict[str, Any],
        encoding_rules: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> tuple[bytes, Dict[str, str]]:
        """
        Serialize body as multipart/form-data per RFC7578.

        Supports file uploads and encoding rules.
        """
        import secrets

        encoding_rules = encoding_rules or {}
        boundary = f"----DocsGPT{secrets.token_hex(16)}"
        parts = []

        for key, value in body_data.items():
            if value is None:
                continue

            rule = encoding_rules.get(key, {})
            # OpenAPI multipart defaults object parts to JSON. Native values
            # carry their type even for older actions without a field schema.
            default_type = "application/json" if isinstance(value, dict) else "text/plain"
            content_type = rule.get("contentType", default_type)
            headers_rule = rule.get("headers", {})

            part = RequestBodySerializer._create_multipart_part(
                key, value, content_type, headers_rule
            )
            parts.append(part)

        body_bytes = f"--{boundary}\r\n".encode("utf-8")
        body_bytes += f"--{boundary}\r\n".join(parts).encode("utf-8")
        body_bytes += f"\r\n--{boundary}--\r\n".encode("utf-8")

        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        }
        return body_bytes, headers

    @staticmethod
    def _create_multipart_part(
        name: str, value: Any, content_type: str, headers_rule: Dict[str, Any]
    ) -> str:
        """Create a single multipart/form-data part."""
        # RFC 7578: field names go in a quoted string, not percent-encoded;
        # only CR/LF (header injection) and the quoting chars need escaping.
        safe_name = (
            name.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\r", "%0D")
            .replace("\n", "%0A")
        )
        headers = [f'Content-Disposition: form-data; name="{safe_name}"']

        if isinstance(value, bytes):
            if content_type == "application/octet-stream":
                value_encoded = base64.b64encode(value).decode("utf-8")
            else:
                value_encoded = value.decode("utf-8", errors="replace")
            headers.append(f"Content-Type: {content_type}")
            headers.append("Content-Transfer-Encoding: base64")
        elif isinstance(value, (dict, list)):
            if isinstance(value, dict) and _media_type(content_type) == ContentType.XML:
                value_encoded = RequestBodySerializer._dict_to_xml(value)
            else:
                value_encoded = json.dumps(value, separators=(",", ":"))
            headers.append(f"Content-Type: {content_type}")
        elif isinstance(value, str) and content_type != "text/plain":
            try:
                if _media_type(content_type) == ContentType.JSON:
                    json.loads(value)
                    value_encoded = value
                elif _media_type(content_type) == ContentType.XML:
                    value_encoded = value
                else:
                    value_encoded = str(value)
            except json.JSONDecodeError:
                value_encoded = str(value)
            headers.append(f"Content-Type: {content_type}")
        else:
            value_encoded = _form_text(value)
            if content_type != "text/plain":
                headers.append(f"Content-Type: {content_type}")

        part = "\r\n".join(headers) + "\r\n\r\n" + value_encoded + "\r\n"
        return part

    @staticmethod
    def _serialize_text_plain(body_data: Dict[str, Any]) -> tuple[str, Dict[str, str]]:
        """Serialize body as plain text."""
        if len(body_data) == 1:
            value = list(body_data.values())[0]
            return str(value), {"Content-Type": ContentType.TEXT_PLAIN.value}
        else:
            text = "\n".join(f"{k}: {v}" for k, v in body_data.items())
            return text, {"Content-Type": ContentType.TEXT_PLAIN.value}

    @staticmethod
    def _serialize_xml(body_data: Dict[str, Any]) -> tuple[str, Dict[str, str]]:
        """Serialize body as XML."""
        xml_str = RequestBodySerializer._dict_to_xml(body_data)
        return xml_str, {"Content-Type": ContentType.XML.value}

    @staticmethod
    def _serialize_octet_stream(
        body_data: Dict[str, Any],
    ) -> tuple[bytes, Dict[str, str]]:
        """Serialize body as binary octet stream."""
        if isinstance(body_data, bytes):
            return body_data, {"Content-Type": ContentType.OCTET_STREAM.value}
        elif isinstance(body_data, str):
            return body_data.encode("utf-8"), {
                "Content-Type": ContentType.OCTET_STREAM.value
            }
        else:
            serialized = json.dumps(body_data)
            return serialized.encode("utf-8"), {
                "Content-Type": ContentType.OCTET_STREAM.value
            }

    @staticmethod
    def _percent_encode(value: str, safe_chars: str = "") -> str:
        """
        Percent-encode per RFC3986.

        Args:
            value: String to encode
            safe_chars: Additional characters to not encode
        """
        return quote(value, safe=safe_chars)

    @staticmethod
    def _dict_to_xml(data: Dict[str, Any], root_name: str = "root") -> str:
        """
        Convert dict to simple XML format.
        """

        def element(name: str) -> ElementTree.Element:
            # ElementTree escapes text but treats tag names as trusted markup.
            if not isinstance(name, str) or not re.fullmatch(r"[^\W\d][\w.-]*", name):
                raise ValueError("Invalid XML element name")
            return ElementTree.Element(name)

        def append(parent: ElementTree.Element, name: str, value: Any) -> None:
            if isinstance(value, (list, tuple)):
                for item in value:
                    append(parent, name[:-1] if len(name) > 1 and name.endswith("s") else name, item)
                return
            child = element(name)
            parent.append(child)
            if isinstance(value, dict):
                for key, item in value.items():
                    append(child, key, item)
            else:
                child.text = _form_text(value)
                if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", child.text):
                    raise ValueError("Invalid XML character")

        root = element(root_name)
        for key, value in data.items():
            append(root, key, value)
        return '<?xml version="1.0" encoding="UTF-8"?>' + ElementTree.tostring(root, encoding="unicode")

    @staticmethod
    def _escape_xml(value: str) -> str:
        """Escape XML special characters."""
        return (
            value.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&apos;")
        )
