"""Comprehensive tests for docsgpt/agents/tools/api_body_serializer.py

Covers: ContentType enum, RequestBodySerializer (JSON, form-urlencoded,
multipart, text/plain, XML, octet-stream, unknown types), encoding rules,
helper methods (_percent_encode, _escape_xml, _dict_to_xml).
"""

import json
from urllib.parse import parse_qs

import pytest

from docsgpt.agents.tools.api_body_serializer import (
    ContentType,
    RequestBodySerializer,
)


# =====================================================================
# ContentType Enum
# =====================================================================


@pytest.mark.unit
class TestContentTypeEnum:

    def test_json_value(self):
        assert ContentType.JSON == "application/json"

    def test_form_urlencoded_value(self):
        assert ContentType.FORM_URLENCODED == "application/x-www-form-urlencoded"

    def test_multipart_value(self):
        assert ContentType.MULTIPART_FORM_DATA == "multipart/form-data"

    def test_text_plain_value(self):
        assert ContentType.TEXT_PLAIN == "text/plain"

    def test_xml_value(self):
        assert ContentType.XML == "application/xml"

    def test_octet_stream_value(self):
        assert ContentType.OCTET_STREAM == "application/octet-stream"

    def test_str_enum(self):
        assert isinstance(ContentType.JSON, str)


# =====================================================================
# JSON Serialization
# =====================================================================


@pytest.mark.unit
class TestSerializeJson:

    def test_basic_json(self):
        body, headers = RequestBodySerializer.serialize(
            {"key": "value"}, ContentType.JSON
        )
        assert json.loads(body) == {"key": "value"}
        assert headers["Content-Type"] == "application/json"

    def test_nested_json(self):
        data = {"user": {"name": "Alice", "age": 30}}
        body, headers = RequestBodySerializer.serialize(data, ContentType.JSON)
        assert json.loads(body) == data

    def test_empty_body_returns_none(self):
        body, headers = RequestBodySerializer.serialize({}, ContentType.JSON)
        assert body is None
        assert headers == {}

    def test_none_body(self):
        body, headers = RequestBodySerializer.serialize(None, ContentType.JSON)
        assert body is None

    def test_unknown_content_type_falls_back_to_json(self):
        body, headers = RequestBodySerializer.serialize(
            {"k": "v"}, "application/vnd.custom+json"
        )
        assert json.loads(body) == {"k": "v"}

    def test_content_type_with_charset_suffix(self):
        body, headers = RequestBodySerializer.serialize(
            {"k": "v"}, "application/json; charset=utf-8"
        )
        assert json.loads(body) == {"k": "v"}

    def test_compact_json_format(self):
        body, _ = RequestBodySerializer.serialize(
            {"a": 1, "b": 2}, ContentType.JSON
        )
        # Should use compact separators
        assert " " not in body

    def test_unicode_json(self):
        body, _ = RequestBodySerializer.serialize(
            {"name": "Heisenberg"}, ContentType.JSON
        )
        parsed = json.loads(body)
        assert parsed["name"] == "Heisenberg"


# =====================================================================
# Form URL-Encoded Serialization
# =====================================================================


@pytest.mark.unit
class TestSerializeFormUrlencoded:
    @pytest.mark.parametrize("media", ["application/json", "application/json; charset=UTF-8"])
    def test_json_array_is_a_single_form_field(self, media: str) -> None:
        """Only ordinary form arrays repeat the key."""
        body, _ = RequestBodySerializer.serialize(
            {"items": ["one", False], "tags": ["a", "b"]},
            ContentType.FORM_URLENCODED,
            {"items": {"contentType": media}},
        )
        assert parse_qs(body) == {"items": ['["one",false]'], "tags": ["a", "b"]}

    def test_nested_form_values_retain_their_json_representation(self) -> None:
        """Nested containers have no portable explode representation."""
        data = {"options": {"nested": {"a": False}}, "items": [{"id": 1}]}
        body, _ = RequestBodySerializer.serialize(data, ContentType.FORM_URLENCODED)
        assert {k: json.loads(v[0]) for k, v in parse_qs(body).items()} == data

    @pytest.mark.parametrize("reverse", [True, False])
    def test_rejects_exploded_keys_that_collide_with_a_sibling(self, reverse: bool) -> None:
        """An object may not supply a second value for a fixed form field."""
        fields = {"options": {"enabled": True}, "enabled": False}
        if reverse:
            fields = dict(reversed(fields.items()))
        with pytest.raises(ValueError, match="conflicting form fields"):
            RequestBodySerializer.serialize(fields, ContentType.FORM_URLENCODED)

    def test_rejects_collisions_across_objects_but_allows_repeated_array_entries(self) -> None:
        """Reject ambiguous ownership, preserving a single array's repeated key."""
        with pytest.raises(ValueError, match="conflicting form fields"):
            RequestBodySerializer.serialize({"a": {"x": 1}, "b": {"x": 2}}, ContentType.FORM_URLENCODED)
        data, _ = RequestBodySerializer.serialize({"a": [1, 2], "b": {"x": 2}}, ContentType.FORM_URLENCODED)
        assert parse_qs(data) == {"a": ["1", "2"], "x": ["2"]}

    def test_booleans_use_json_spelling_for_form_fields(self) -> None:
        """Encode native booleans consistently in scalar, list and object fields."""
        data, _ = RequestBodySerializer.serialize(
            {"off": False, "flags": [True, False], "filter": {"live": True}, "literal": "False"},
            ContentType.FORM_URLENCODED,
            {"filter": {"style": "deepObject", "explode": True}},
        )
        assert parse_qs(data) == {
            "off": ["false"], "flags": ["true", "false"], "filter[live]": ["true"], "literal": ["False"]
        }

    def test_basic_form(self):
        body, headers = RequestBodySerializer.serialize(
            {"name": "Alice", "age": "30"}, ContentType.FORM_URLENCODED
        )
        assert "name=Alice" in body
        assert "age=30" in body
        assert headers["Content-Type"] == "application/x-www-form-urlencoded"

    def test_none_values_skipped(self):
        body, headers = RequestBodySerializer.serialize(
            {"name": "Alice", "skip": None}, ContentType.FORM_URLENCODED
        )
        assert "name=Alice" in body
        assert "skip" not in body

    def test_list_explode_true(self):
        body, headers = RequestBodySerializer.serialize(
            {"tags": ["a", "b"]},
            ContentType.FORM_URLENCODED,
            encoding_rules={"tags": {"style": "form", "explode": True}},
        )
        assert "tags=a" in body
        assert "tags=b" in body

    def test_list_explode_false(self):
        body, headers = RequestBodySerializer.serialize(
            {"tags": ["a", "b"]},
            ContentType.FORM_URLENCODED,
            encoding_rules={"tags": {"style": "form", "explode": False}},
        )
        assert "tags=" in body
        assert "a" in body and "b" in body

    def test_dict_value_json_content_type(self):
        body, headers = RequestBodySerializer.serialize(
            {"metadata": {"key": "val"}},
            ContentType.FORM_URLENCODED,
            encoding_rules={"metadata": {"contentType": "application/json"}},
        )
        assert "metadata" in body

    def test_dict_value_xml_content_type(self):
        body, headers = RequestBodySerializer.serialize(
            {"data": {"name": "test"}},
            ContentType.FORM_URLENCODED,
            encoding_rules={"data": {"contentType": "application/xml"}},
        )
        assert "data" in body

    def test_special_chars_encoded_once(self):
        """Values must survive exactly one server-side decode (no %25 double-encoding)."""
        original = "hello world & stuff=yes 100%"
        body, _ = RequestBodySerializer.serialize(
            {"msg": original, "email": "a+b@example.com"},
            ContentType.FORM_URLENCODED,
        )
        assert "%2520" not in body and "%2525" not in body
        decoded = parse_qs(body)
        assert decoded["msg"] == [original]
        assert decoded["email"] == ["a+b@example.com"]

    def test_list_values_with_special_chars_round_trip(self):
        body, _ = RequestBodySerializer.serialize(
            {"tags": ["a b", "c&d"]},
            ContentType.FORM_URLENCODED,
            encoding_rules={"tags": {"style": "form", "explode": True}},
        )
        assert parse_qs(body)["tags"] == ["a b", "c&d"]

    def test_deep_object_keeps_subkeys(self):
        body, _ = RequestBodySerializer.serialize(
            {"filter": {"color": "red", "size": "L"}},
            ContentType.FORM_URLENCODED,
            encoding_rules={"filter": {"style": "deepObject", "explode": True}},
        )
        decoded = parse_qs(body)
        assert decoded["filter[color]"] == ["red"]
        assert decoded["filter[size]"] == ["L"]

    def test_exploded_dict_uses_subkeys_as_param_names(self):
        body, _ = RequestBodySerializer.serialize(
            {"obj": {"color": "red", "size": "L"}},
            ContentType.FORM_URLENCODED,
            encoding_rules={"obj": {"style": "form", "explode": True}},
        )
        decoded = parse_qs(body)
        assert decoded["color"] == ["red"]
        assert decoded["size"] == ["L"]

    def test_dict_value_deep_object_explode(self):
        body, headers = RequestBodySerializer.serialize(
            {"filter": {"status": "active", "type": "doc"}},
            ContentType.FORM_URLENCODED,
            encoding_rules={
                "filter": {"style": "deepObject", "explode": True}
            },
        )
        assert "filter" in body

    def test_dict_value_non_exploded(self):
        body, headers = RequestBodySerializer.serialize(
            {"obj": {"a": "1", "b": "2"}},
            ContentType.FORM_URLENCODED,
            encoding_rules={"obj": {"style": "form", "explode": False}},
        )
        assert "obj" in body

    def test_default_explode_for_form_style(self):
        """Default explode should be True when style is 'form'."""
        body, headers = RequestBodySerializer.serialize(
            {"items": ["x", "y"]},
            ContentType.FORM_URLENCODED,
            encoding_rules={"items": {"style": "form"}},
        )
        # explode defaults to True for form style => separate params
        assert "items=x" in body
        assert "items=y" in body

    def test_special_characters_encoded(self):
        body, _ = RequestBodySerializer.serialize(
            {"q": "hello world&more"}, ContentType.FORM_URLENCODED
        )
        assert "hello" in body
        assert "q=" in body


# =====================================================================
# Text Plain Serialization
# =====================================================================


@pytest.mark.unit
class TestSerializeTextPlain:

    def test_single_value(self):
        body, headers = RequestBodySerializer.serialize(
            {"message": "hello"}, ContentType.TEXT_PLAIN
        )
        assert body == "hello"
        assert headers["Content-Type"] == "text/plain"

    def test_multiple_values(self):
        body, headers = RequestBodySerializer.serialize(
            {"name": "Alice", "age": 30}, ContentType.TEXT_PLAIN
        )
        assert "name: Alice" in body
        assert "age: 30" in body


# =====================================================================
# XML Serialization
# =====================================================================


@pytest.mark.unit
class TestSerializeXml:

    @pytest.mark.parametrize("media", [ContentType.FORM_URLENCODED, ContentType.MULTIPART_FORM_DATA])
    def test_xml_with_charset_uses_the_xml_encoder(self, media: str) -> None:
        """Media parameters belong in the part header, not the encoder selection."""
        xml_type = "application/xml; charset=utf-8"
        data, _ = RequestBodySerializer.serialize(
            {"meta": {"enabled": False}}, media, {"meta": {"contentType": xml_type}}
        )
        if media == ContentType.MULTIPART_FORM_DATA:
            assert f"Content-Type: {xml_type}".encode() in data
            xml = data.decode()
        else:
            xml, = parse_qs(data)["meta"]
        assert "<root><enabled>false</enabled></root>" in xml

    @pytest.mark.parametrize("name", ["bad key", "bad<tag", "start/end", "1invalid"])
    def test_xml_declines_invalid_nested_names(self, name: str) -> None:
        """An object key must be a single XML name."""
        with pytest.raises(ValueError, match="XML"):
            RequestBodySerializer.serialize({"records": [{name: "data"}]}, ContentType.XML)

    def test_basic_xml(self):
        body, headers = RequestBodySerializer.serialize(
            {"name": "Alice"}, ContentType.XML
        )
        assert '<?xml version="1.0"' in body
        assert "<name>Alice</name>" in body
        assert headers["Content-Type"] == "application/xml"

    def test_nested_xml(self):
        body, headers = RequestBodySerializer.serialize(
            {"user": {"name": "Alice"}}, ContentType.XML
        )
        assert "<user>" in body
        assert "<name>Alice</name>" in body

    def test_xml_escapes_special_chars(self):
        body, headers = RequestBodySerializer.serialize(
            {"data": "<script>alert('xss')</script>"}, ContentType.XML
        )
        assert "&lt;script&gt;" in body

    def test_xml_with_list(self):
        body, _ = RequestBodySerializer.serialize(
            {"items": [1, 2, 3]}, ContentType.XML
        )
        assert "<item>1</item>" in body
        assert "<item>2</item>" in body
        assert "<item>3</item>" in body


# =====================================================================
# Octet Stream Serialization
# =====================================================================


@pytest.mark.unit
class TestSerializeOctetStream:

    def test_dict_body(self):
        body, headers = RequestBodySerializer.serialize(
            {"key": "val"}, ContentType.OCTET_STREAM
        )
        assert isinstance(body, bytes)
        assert headers["Content-Type"] == "application/octet-stream"

    def test_bytes_body(self):
        body, headers = RequestBodySerializer._serialize_octet_stream(b"\x00\x01")
        assert body == b"\x00\x01"
        assert headers["Content-Type"] == "application/octet-stream"

    def test_string_body(self):
        body, headers = RequestBodySerializer._serialize_octet_stream("hello")
        assert body == b"hello"


# =====================================================================
# Multipart Form Data Serialization
# =====================================================================


@pytest.mark.unit
class TestSerializeMultipartFormData:
    def test_default_object_part_is_json(self) -> None:
        """A saved native object requires a JSON part even without encoding rules."""
        data, _ = RequestBodySerializer.serialize({"options": {"enabled": False}}, ContentType.MULTIPART_FORM_DATA)
        assert b'Content-Type: application/json\r\n\r\n{"enabled":false}\r\n' in data

    @pytest.mark.parametrize("media_type", ["application/json", "application/json; charset=utf-8"])
    def test_array_is_valid_json_in_a_json_part(self, media_type: str) -> None:
        """Native arrays with strings and booleans require JSON encoding."""
        values = ["one", False, {"count": 2}]
        data, _ = RequestBodySerializer.serialize(
            {"items": values}, ContentType.MULTIPART_FORM_DATA, {"items": {"contentType": media_type}}
        )
        assert json.loads(data.split(b"\r\n\r\n")[1].split(b"\r\n")[0]) == values

    def test_native_boolean_parts_have_lowercase_tokens(self) -> None:
        """Keep boolean wire values consistent across form encoders."""
        data, _ = RequestBodySerializer.serialize({"off": False, "on": True}, ContentType.MULTIPART_FORM_DATA)
        assert b'name="off"\r\n\r\nfalse\r\n' in data
        assert b'name="on"\r\n\r\ntrue\r\n' in data

    def test_basic_multipart(self):
        body, headers = RequestBodySerializer.serialize(
            {"field": "value"}, ContentType.MULTIPART_FORM_DATA
        )
        assert isinstance(body, bytes)
        assert "multipart/form-data" in headers["Content-Type"]
        assert "boundary=" in headers["Content-Type"]

    def test_none_values_skipped(self):
        body, headers = RequestBodySerializer.serialize(
            {"field": "value", "empty": None}, ContentType.MULTIPART_FORM_DATA
        )
        body_str = body.decode("utf-8", errors="replace")
        assert "field" in body_str
        assert "empty" not in body_str

    def test_multipart_with_bytes(self):
        body, headers = RequestBodySerializer.serialize(
            {"file": b"\x00\x01\x02"}, ContentType.MULTIPART_FORM_DATA
        )
        assert isinstance(body, bytes)

    def test_multipart_with_dict_json(self):
        body, headers = RequestBodySerializer.serialize(
            {"meta": {"key": "val"}},
            ContentType.MULTIPART_FORM_DATA,
            encoding_rules={"meta": {"contentType": "application/json"}},
        )
        body_str = body.decode("utf-8", errors="replace")
        assert "meta" in body_str
        assert "application/json" in body_str

    def test_multipart_with_dict_xml(self):
        body, headers = RequestBodySerializer.serialize(
            {"data": {"name": "test"}},
            ContentType.MULTIPART_FORM_DATA,
            encoding_rules={"data": {"contentType": "application/xml"}},
        )
        body_str = body.decode("utf-8", errors="replace")
        assert "data" in body_str

    def test_multipart_octet_stream_bytes(self):
        body, headers = RequestBodySerializer.serialize(
            {"bin": b"\xff\xfe"},
            ContentType.MULTIPART_FORM_DATA,
            encoding_rules={"bin": {"contentType": "application/octet-stream"}},
        )
        body_str = body.decode("utf-8", errors="replace")
        assert "bin" in body_str
        assert "Content-Transfer-Encoding: base64" in body_str

    def test_multipart_string_with_json_content_type(self):
        body, headers = RequestBodySerializer.serialize(
            {"json_str": '{"a": 1}'},
            ContentType.MULTIPART_FORM_DATA,
            encoding_rules={"json_str": {"contentType": "application/json"}},
        )
        body_str = body.decode("utf-8", errors="replace")
        assert "json_str" in body_str

    def test_multipart_string_with_non_text_content_type(self):
        body, headers = RequestBodySerializer.serialize(
            {"custom": "data"},
            ContentType.MULTIPART_FORM_DATA,
            encoding_rules={"custom": {"contentType": "application/custom"}},
        )
        body_str = body.decode("utf-8", errors="replace")
        assert "custom" in body_str


# =====================================================================
# Helper Methods
# =====================================================================


@pytest.mark.unit
class TestHelpers:

    def test_percent_encode_space(self):
        assert RequestBodySerializer._percent_encode("hello world") == "hello%20world"

    def test_percent_encode_slash(self):
        assert RequestBodySerializer._percent_encode("a/b") == "a%2Fb"

    def test_percent_encode_safe_chars(self):
        assert RequestBodySerializer._percent_encode("a/b", safe_chars="/") == "a/b"

    def test_escape_xml_ampersand(self):
        assert "&amp;" in RequestBodySerializer._escape_xml("&")

    def test_escape_xml_lt(self):
        assert "&lt;" in RequestBodySerializer._escape_xml("<")

    def test_escape_xml_gt(self):
        assert "&gt;" in RequestBodySerializer._escape_xml(">")

    def test_escape_xml_quote(self):
        assert "&quot;" in RequestBodySerializer._escape_xml('"')

    def test_escape_xml_apos(self):
        assert "&apos;" in RequestBodySerializer._escape_xml("'")

    def test_dict_to_xml_list(self):
        xml = RequestBodySerializer._dict_to_xml({"items": [1, 2, 3]})
        assert "<item>1</item>" in xml
        assert "<item>2</item>" in xml

    def test_dict_to_xml_custom_root(self):
        xml = RequestBodySerializer._dict_to_xml({"key": "val"}, root_name="data")
        assert "<data>" in xml
        assert "<key>val</key>" in xml

    def test_dict_to_xml_deeply_nested(self):
        xml = RequestBodySerializer._dict_to_xml({"a": {"b": {"c": "deep"}}})
        assert "<c>deep</c>" in xml


# =====================================================================
# Error Handling
# =====================================================================


@pytest.mark.unit
class TestSerializationErrors:

    def test_serialize_raises_on_internal_error(self):
        """Test that serialization errors are wrapped in ValueError."""
        # Patch _serialize_json to raise
        with pytest.raises(ValueError, match="Failed to serialize"):
            RequestBodySerializer.serialize(
                {"key": object()},  # object() is not JSON-serializable
                ContentType.JSON,
            )


# =====================================================================
# Coverage gap tests  (lines 145, 155, 159, 162, 166, 271)
# =====================================================================


@pytest.mark.unit
class TestSerializeFormValueGaps:

    def test_dict_explode_without_deep_object(self):
        """Cover line 145: dict with explode=True but style != deepObject."""
        result = RequestBodySerializer._serialize_form_value(
            value={"a": "1", "b": "2"},
            style="form",
            explode=True,
            content_type="application/x-www-form-urlencoded",
            key="data",
        )
        assert isinstance(result, list)
        assert len(result) == 2

    def test_list_explode_true(self):
        """Cover line 155: list with explode=True."""
        result = RequestBodySerializer._serialize_form_value(
            value=["x", "y", "z"],
            style="form",
            explode=True,
            content_type="application/x-www-form-urlencoded",
            key="items",
        )
        assert isinstance(result, list)
        assert len(result) == 3

    def test_list_explode_false(self):
        """Cover line 159: list with explode=False."""
        result = RequestBodySerializer._serialize_form_value(
            value=["x", "y"],
            style="form",
            explode=False,
            content_type="application/x-www-form-urlencoded",
            key="items",
        )
        assert isinstance(result, str)
        # comma-joined and percent-encoded
        assert "x" in result
        assert "y" in result

    def test_primitive_value(self):
        """Cover line 162: primitive string value."""
        result = RequestBodySerializer._serialize_form_value(
            value="hello world",
            style="form",
            explode=False,
            content_type="application/x-www-form-urlencoded",
            key="name",
        )
        assert isinstance(result, str)
        assert "hello" in result

    def test_dict_no_explode(self):
        """Cover line 166 area: dict with explode=False returns comma-joined."""
        result = RequestBodySerializer._serialize_form_value(
            value={"k1": "v1", "k2": "v2"},
            style="form",
            explode=False,
            content_type="application/x-www-form-urlencoded",
            key="data",
        )
        assert isinstance(result, str)
        assert "k1" in result

    def test_octet_stream_string_input(self):
        """Cover line 271: _serialize_octet_stream with string input."""
        body, headers = RequestBodySerializer._serialize_octet_stream("hello bytes")
        assert body == b"hello bytes"
        assert headers["Content-Type"] == ContentType.OCTET_STREAM.value

    def test_octet_stream_dict_input(self):
        """Cover: _serialize_octet_stream with dict input (fallback to JSON)."""
        body, headers = RequestBodySerializer._serialize_octet_stream({"key": "val"})
        assert isinstance(body, bytes)
        import json

        parsed = json.loads(body.decode("utf-8"))
        assert parsed == {"key": "val"}


# ---------------------------------------------------------------------------
# Coverage — additional uncovered lines: 226, 229, 271, 275, 279
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestApiBodySerializerMultipartParts:

    def test_multipart_field_name_not_percent_encoded(self):
        """RFC 7578: names are a quoted string, so 'file name' stays literal."""
        from docsgpt.agents.tools.api_body_serializer import (
            RequestBodySerializer,
        )

        result = RequestBodySerializer._create_multipart_part(
            name="file name",
            value="contents",
            content_type="text/plain",
            headers_rule={},
        )
        assert 'name="file name"' in result
        assert "file%20name" not in result

    def test_multipart_field_name_escapes_quotes_and_newlines(self):
        from docsgpt.agents.tools.api_body_serializer import (
            RequestBodySerializer,
        )

        result = RequestBodySerializer._create_multipart_part(
            name='a"b\r\nc',
            value="v",
            content_type="text/plain",
            headers_rule={},
        )
        assert 'name="a\\"b%0D%0Ac"' in result

    def test_multipart_dict_unknown_content_type(self):
        """Cover line 226: dict with unknown content type uses str()."""
        from docsgpt.agents.tools.api_body_serializer import (
            RequestBodySerializer,
        )

        result = RequestBodySerializer._create_multipart_part(
            name="field",
            value={"key": "val"},
            content_type="text/csv",
            headers_rule={},
        )
        assert "text/csv" in result
        assert "key" in result

    def test_multipart_string_json_content_type(self):
        """Cover line 229: string value with application/json content type."""
        from docsgpt.agents.tools.api_body_serializer import (
            RequestBodySerializer,
        )

        result = RequestBodySerializer._create_multipart_part(
            name="data",
            value='{"a": 1}',
            content_type="application/json",
            headers_rule={},
        )
        assert "application/json" in result
        assert '{"a": 1}' in result

    def test_multipart_string_xml_content_type(self):
        """Cover line 229: string value with application/xml content type."""
        from docsgpt.agents.tools.api_body_serializer import (
            RequestBodySerializer,
        )

        result = RequestBodySerializer._create_multipart_part(
            name="data",
            value="<root/>",
            content_type="application/xml",
            headers_rule={},
        )
        assert "application/xml" in result
        assert "<root/>" in result

    def test_multipart_string_unknown_content_type(self):
        """Cover line 229: string with unknown content type falls through."""
        from docsgpt.agents.tools.api_body_serializer import (
            RequestBodySerializer,
        )

        result = RequestBodySerializer._create_multipart_part(
            name="data",
            value="some text",
            content_type="application/custom",
            headers_rule={},
        )
        assert "application/custom" in result
        assert "some text" in result


@pytest.mark.unit
class TestApiBodySerializerOctetStreamCoverage:

    def test_octet_stream_bytes_input(self):
        """Cover line 271: _serialize_octet_stream with bytes input."""
        from docsgpt.agents.tools.api_body_serializer import (
            ContentType,
            RequestBodySerializer,
        )

        body, headers = RequestBodySerializer._serialize_octet_stream(b"raw bytes")
        assert body == b"raw bytes"
        assert headers["Content-Type"] == ContentType.OCTET_STREAM.value

    def test_octet_stream_string_input(self):
        """Cover line 275: _serialize_octet_stream with string input."""
        from docsgpt.agents.tools.api_body_serializer import (
            ContentType,
            RequestBodySerializer,
        )

        body, headers = RequestBodySerializer._serialize_octet_stream("text data")
        assert body == b"text data"
        assert headers["Content-Type"] == ContentType.OCTET_STREAM.value

    def test_octet_stream_dict_input(self):
        """Cover line 279: _serialize_octet_stream with dict input (fallback to JSON)."""
        import json

        from docsgpt.agents.tools.api_body_serializer import (
            ContentType,
            RequestBodySerializer,
        )

        body, headers = RequestBodySerializer._serialize_octet_stream({"k": "v"})
        assert isinstance(body, bytes)
        parsed = json.loads(body.decode("utf-8"))
        assert parsed == {"k": "v"}
        assert headers["Content-Type"] == ContentType.OCTET_STREAM.value
