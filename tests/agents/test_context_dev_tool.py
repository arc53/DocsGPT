"""Context.dev's native search tool and its credential boundary."""

import json
import traceback
from unittest.mock import Mock, patch

import pytest
import requests

from docsgpt.agents.tools.context_dev import ContextDevSearchTool


KEY = "context-test-'raw-\\escaped"
QUERY = "PostgreSQL CREATE INDEX documentation"


def response(payload, status=200):
    """Build an HTTP response whose body must never become an error message."""
    value = Mock(status_code=status)
    value.json.return_value = payload
    value.text = KEY
    return value


def hit(**overrides):
    """A result with separate description and query-relevant passages."""
    return {
        "title": "CREATE INDEX",
        "url": "https://www.postgresql.org/docs/current/sql-createindex.html",
        "description": "Search description",
        "highlights": {"code": "SUCCESS", "highlights": ["First passage", "Second passage"]},
        **overrides,
    }


@pytest.fixture
def tool():
    """Use the same per-connection credential field as native keyed tools."""
    return ContextDevSearchTool({"token": KEY})


def search(tool):
    """Invoke the advertised action rather than a private parser helper."""
    return tool.execute_action("context_web_search", query=QUERY)


def assert_private(value):
    """Check raw and escaped canaries across the caller-visible result."""
    text = json.dumps(value)
    assert KEY not in text
    assert json.dumps(KEY)[1:-1] not in text
    assert repr(KEY)[1:-1] not in text


def test_native_request_and_passages(tool):
    with patch("docsgpt.agents.tools.context_dev.requests.post", return_value=response({"results": [hit()]})) as post:
        result = search(tool)
    args, kwargs = post.call_args
    assert args == ("https://api.context.dev/v1/web/search",)
    assert kwargs["headers"]["Authorization"] == f"Bearer {KEY}"
    assert kwargs["json"]["query"] == QUERY
    assert kwargs["json"]["numResults"] == 10
    assert kwargs["json"]["highlightsOptions"]["enabled"] is True
    assert kwargs["timeout"] > 0
    assert kwargs["allow_redirects"] is False
    assert result["status_code"] == 200
    assert result["partial"] is False
    assert result["results"][0]["url"] == hit()["url"]
    assert result["results"][0]["snippet"] == "First passage\nSecond passage"
    assert result["results"][0]["snippet_source"] == "highlights"


@pytest.mark.parametrize("highlights", [None, {}, {"code": "TIMEOUT"}, {"code": "WEBSITE_NOT_FOUND"},
                                        {"code": "FUTURE_STATUS"}, {"code": "SUCCESS", "highlights": []}])
def test_unavailable_highlights_are_description_only(tool, highlights):
    with patch("docsgpt.agents.tools.context_dev.requests.post",
               return_value=response({"results": [hit(highlights=highlights)]})):
        result = search(tool)
    assert result["results"][0]["snippet"] == "Search description"
    assert result["results"][0]["snippet_source"] == "description"


def test_partial_results_stay_partial(tool):
    with patch("docsgpt.agents.tools.context_dev.requests.post",
               return_value=response({"results": [hit()], "partial": True})):
        result = search(tool)
    assert result["status_code"] == 200
    assert result["partial"] is True
    assert "partial" in result["message"].lower()


def test_empty_success_is_distinct_from_empty_partial(tool):
    with patch("docsgpt.agents.tools.context_dev.requests.post", return_value=response({"results": []})):
        assert search(tool)["results"] == []
    with patch("docsgpt.agents.tools.context_dev.requests.post",
               return_value=response({"results": [], "partial": True})):
        assert search(tool)["status_code"] >= 400


@pytest.mark.parametrize("payload", [None, [], {}, {"results": None}, {"results": {}},
                                    {"results": [None]}, {"results": [hit(title={})]},
                                    {"results": [hit(highlights={"code": "SUCCESS", "highlights": KEY})]},
                                    {"results": [hit(url="javascript:alert(1)")]},
                                    {"results": [hit(url="https://user:password@example.com/")]},
                                    {"results": [hit()], "partial": "yes"}])
def test_malformed_success_fails_safely(tool, payload):
    with patch("docsgpt.agents.tools.context_dev.requests.post", return_value=response(payload)):
        result = search(tool)
    assert result["status_code"] >= 400
    assert_private(result)


def test_invalid_json_fails_without_the_validation_text(tool):
    value = response(None)
    value.json.side_effect = ValueError(KEY)
    with patch("docsgpt.agents.tools.context_dev.requests.post", return_value=value):
        result = search(tool)
    assert result["status_code"] >= 400
    assert_private(result)


@pytest.mark.parametrize("status", [401, 402, 403, 408, 429, 500, 503, 504])
def test_http_failure_keeps_status_but_not_provider_body(tool, status):
    with patch("docsgpt.agents.tools.context_dev.requests.post", return_value=response({"error": KEY}, status)):
        result = search(tool)
    assert result["status_code"] == status
    assert_private(result)


@pytest.mark.parametrize("error", [requests.Timeout(KEY), requests.ConnectionError(KEY)])
def test_transport_failure_does_not_escape_into_executor_trace(tool, error):
    with patch("docsgpt.agents.tools.context_dev.requests.post", side_effect=error):
        result = search(tool)
    assert result["status_code"] >= 400
    assert_private(result)
    assert traceback.format_exc() == "NoneType: None\n"


def test_api_redirect_is_an_error(tool):
    with patch("docsgpt.agents.tools.context_dev.requests.post", return_value=response({"results": []}, 307)):
        result = search(tool)
    assert result["status_code"] >= 400


@pytest.mark.parametrize("token", [None, "", "   ", 42])
def test_missing_own_key_never_dispatches_or_uses_environment(token, monkeypatch):
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", "unrelated-server-key")
    tool = ContextDevSearchTool({"token": token})
    with patch("docsgpt.agents.tools.context_dev.requests.post") as post:
        result = search(tool)
    assert result["status_code"] >= 400
    post.assert_not_called()


@pytest.mark.parametrize("query", [None, 42, "", "   ", "x" * 501])
def test_invalid_query_does_not_dispatch(tool, query):
    with patch("docsgpt.agents.tools.context_dev.requests.post") as post:
        result = tool.execute_action("context_web_search", query=query)
    assert result["status_code"] == 400
    post.assert_not_called()


def test_unknown_action_is_a_safe_error(tool):
    with patch("docsgpt.agents.tools.context_dev.requests.post") as post:
        result = tool.execute_action(KEY, query=QUERY)
    assert result["status_code"] == 400
    assert_private(result)
    post.assert_not_called()


def test_metadata_and_secret_are_compatible_with_native_discovery():
    tool = ContextDevSearchTool({})
    actions = tool.get_actions_metadata()
    assert len(actions) == 1
    assert actions[0]["name"] == "context_web_search"
    assert actions[0]["access"] == "read"
    assert actions[0]["parameters"]["required"] == ["query"]
    requirements = tool.get_config_requirements()
    assert requirements["token"]["required"] is True
    assert requirements["token"]["secret"] is True


def test_connector_catalog_is_opt_in_and_uses_the_native_secret_field():
    from docsgpt.connectors.catalog import definition_for_tool

    definition = definition_for_tool("context_dev")
    assert definition is not None
    assert definition.name == "Context.dev"
    assert definition.auth_kind == "api_key"
    assert definition.category == "search"
    assert definition.capabilities == ("read",)
    assert definition.tool_templates == ("context_dev",)
    assert definition.credential_fields[0].key == "token"
    assert definition.credential_fields[0].secret is True
