"""Tests for docsgpt/agents/tools/api_tool.py"""

import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from docsgpt.agents.tools.api_tool import APITool


@pytest.fixture
def tool():
    return APITool(
        config={
            "url": "https://api.example.com/data",
            "method": "GET",
            "headers": {"Accept": "application/json"},
            "query_params": {},
        }
    )


@pytest.fixture
def post_tool():
    return APITool(
        config={
            "url": "https://api.example.com/items",
            "method": "POST",
            "headers": {},
            "query_params": {},
        }
    )


@pytest.mark.unit
class TestAPIToolInit:
    def test_default_values(self):
        tool = APITool(config={})
        assert tool.url == ""
        assert tool.method == "GET"
        assert tool.headers == {}
        assert tool.query_params == {}


@pytest.mark.unit
class TestMakeApiCall:
    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_successful_get(self, mock_pinned, tool):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"Content-Type": "application/json"}
        mock_resp.json.return_value = {"result": "ok"}
        mock_resp.content = b'{"result":"ok"}'
        mock_pinned.return_value = mock_resp

        result = tool.execute_action("any_action")

        assert result["status_code"] == 200
        assert result["data"] == {"result": "ok"}
        assert result["message"] == "API call successful."

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_successful_post(self, mock_pinned, post_tool):
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_resp.headers = {"Content-Type": "application/json"}
        mock_resp.json.return_value = {"id": 1}
        mock_resp.content = b'{"id":1}'
        mock_pinned.return_value = mock_resp

        result = post_tool.execute_action("create", name="test")

        assert result["status_code"] == 201

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_ssrf_blocked(self, mock_pinned, tool):
        from docsgpt.security.safe_url import UnsafeUserUrlError

        mock_pinned.side_effect = UnsafeUserUrlError("blocked")

        result = tool.execute_action("any")

        assert result["status_code"] is None
        assert "URL validation error" in result["message"]

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_timeout_error(self, mock_pinned, tool):
        mock_pinned.side_effect = requests.exceptions.Timeout()

        result = tool.execute_action("any")

        assert result["status_code"] is None
        assert "timeout" in result["message"].lower()

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_connection_error(self, mock_pinned, tool):
        mock_pinned.side_effect = requests.exceptions.ConnectionError("refused")

        result = tool.execute_action("any")

        assert result["status_code"] is None
        assert "Connection error" in result["message"]

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_http_error(self, mock_pinned, tool):
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_resp.text = "Not Found"
        mock_resp.json.side_effect = json.JSONDecodeError("", "", 0)
        mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
            response=mock_resp
        )
        mock_pinned.return_value = mock_resp

        result = tool.execute_action("any")

        assert result["status_code"] == 404
        assert "HTTP Error" in result["message"]

    def test_unsupported_method(self):
        tool = APITool(
            config={"url": "https://example.com", "method": "CUSTOM"}
        )
        result = tool.execute_action("any")
        assert result["status_code"] is None
        assert "Unsupported" in result["message"]

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_put_method(self, mock_pinned):
        tool = APITool(config={"url": "https://example.com/item/1", "method": "PUT"})
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"Content-Type": "application/json"}
        mock_resp.json.return_value = {}
        mock_resp.content = b'{}'
        mock_pinned.return_value = mock_resp

        result = tool.execute_action("update", name="new")
        assert result["status_code"] == 200

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_delete_method(self, mock_pinned):
        tool = APITool(config={"url": "https://example.com/item/1", "method": "DELETE"})
        mock_resp = MagicMock()
        mock_resp.status_code = 204
        mock_resp.headers = {"Content-Type": "text/plain"}
        mock_resp.content = b''
        mock_pinned.return_value = mock_resp

        result = tool.execute_action("delete")
        assert result["status_code"] == 204

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_patch_method(self, mock_pinned):
        tool = APITool(config={"url": "https://example.com/item/1", "method": "PATCH"})
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"Content-Type": "application/json"}
        mock_resp.json.return_value = {"patched": True}
        mock_resp.content = b'{"patched":true}'
        mock_pinned.return_value = mock_resp

        result = tool.execute_action("patch", field="val")
        assert result["status_code"] == 200

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_head_method(self, mock_pinned):
        tool = APITool(config={"url": "https://example.com", "method": "HEAD"})
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"Content-Type": "text/html"}
        mock_resp.content = b''
        mock_pinned.return_value = mock_resp

        result = tool.execute_action("check")
        assert result["status_code"] == 200

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_options_method(self, mock_pinned):
        tool = APITool(config={"url": "https://example.com", "method": "OPTIONS"})
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"Content-Type": "text/plain"}
        mock_resp.content = b''
        mock_pinned.return_value = mock_resp

        result = tool.execute_action("options")
        assert result["status_code"] == 200


@pytest.mark.unit
class TestPathParamSubstitution:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://{region}.example.com/{id}/{id}", ["region", "id", "id"]),
            ("/users/{first}{second}/{}?from={from}", ["first", "second", "from"]),
            ("/users/}{}/{outer{inner}/unfinished{", ["outer{inner"]),
            ("/users/42", []),
        ],
    )
    def test_placeholder_names_in_request_order(self, url: str, expected: list[str]) -> None:
        """Imports reserve exactly the placeholder names used to build requests."""
        from docsgpt.agents.tools.api_url import iter_url_placeholders

        assert list(iter_url_placeholders(url)) == expected

    @patch("docsgpt.agents.tools.api_tool.pinned_request")
    def test_path_params_substituted(self, mock_pinned):
        tool = APITool(
            config={
                "url": "https://api.example.com/users/{user_id}/posts/{post_id}",
                "method": "GET",
                "query_params": {"user_id": "42", "post_id": "7"},
            }
        )
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"Content-Type": "application/json"}
        mock_resp.json.return_value = []
        mock_resp.content = b'[]'
        mock_pinned.return_value = mock_resp

        tool.execute_action("get")

        called_url = mock_pinned.call_args[0][1]
        assert "/users/42/posts/7" in called_url
        assert "{user_id}" not in called_url


@pytest.mark.unit
class TestParseResponse:
    def test_json_response(self, tool):
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "application/json"}
        mock_resp.json.return_value = {"key": "val"}
        mock_resp.content = b'{"key":"val"}'

        result = tool._parse_response(mock_resp)
        assert result == {"key": "val"}

    def test_text_response(self, tool):
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "text/plain"}
        mock_resp.text = "plain text"
        mock_resp.content = b"plain text"

        result = tool._parse_response(mock_resp)
        assert result == "plain text"

    def test_xml_response(self, tool):
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "application/xml"}
        mock_resp.text = "<root><item>1</item></root>"
        mock_resp.content = b"<root><item>1</item></root>"

        result = tool._parse_response(mock_resp)
        assert "<root>" in result

    def test_empty_content(self, tool):
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "application/json"}
        mock_resp.content = b""

        result = tool._parse_response(mock_resp)
        assert result is None

    def test_html_response(self, tool):
        mock_resp = MagicMock()
        mock_resp.headers = {"Content-Type": "text/html"}
        mock_resp.text = "<html><body>Hi</body></html>"
        mock_resp.content = b"<html><body>Hi</body></html>"

        result = tool._parse_response(mock_resp)
        assert "<html>" in result


@pytest.mark.unit
class TestAPIToolMetadata:
    def test_actions_metadata_empty(self, tool):
        assert tool.get_actions_metadata() == []

    def test_config_requirements_empty(self, tool):
        assert tool.get_config_requirements() == {}
