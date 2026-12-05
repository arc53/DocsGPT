"""Tests for docsgpt/agents/tools/webrouter.py"""

from unittest.mock import MagicMock, patch

import httpx
import pytest
from web_router import (
    ExtractedDocument,
    ExtractFailure,
    ExtractResponse,
    ProviderError,
    SearchResponse,
    SearchResult,
)

from docsgpt.agents.tools.webrouter import WebRouterTool


def _router(search=None, extract=None):
    """A stand-in WebRouter used as a context manager."""
    router = MagicMock()
    router.__enter__.return_value = router
    router.search.return_value = search
    router.extract.return_value = extract
    return router


@pytest.fixture
def tool():
    return WebRouterTool(config={})


@pytest.mark.unit
class TestWebRouterExecuteAction:
    def test_unknown_action_raises(self, tool):
        with pytest.raises(ValueError, match="Unknown action"):
            tool.execute_action("invalid")


@pytest.mark.unit
class TestWebRouterWebSearch:
    def test_search_success(self, tool):
        response = SearchResponse(
            provider="tavily",
            query="python",
            results=[
                SearchResult(
                    url="https://python.org",
                    title="Python",
                    description="The official site",
                    content="Full page body",
                    published_date="2026-01-01",
                )
            ],
        )
        router = _router(search=response)
        with patch.object(WebRouterTool, "_router", return_value=router):
            result = tool.execute_action("webrouter_web_search", query="python")

        assert result["status_code"] == 200
        assert result["provider"] == "tavily"
        assert result["results"] == [
            {
                "title": "Python",
                "url": "https://python.org",
                "snippet": "The official site",
                "published_date": "2026-01-01",
            }
        ]
        router.__exit__.assert_called_once()

    def test_search_options_forwarded_and_clamped(self, tool):
        router = _router(search=SearchResponse(provider="exa", query="q"))
        with patch.object(WebRouterTool, "_router", return_value=router):
            tool.execute_action(
                "webrouter_web_search", query=" q ", max_results=100, include_domains=["python.org", " ", 3]
            )

        args, kwargs = router.search.call_args
        assert args == ("q",)
        assert kwargs["max_results"] == 20
        assert kwargs["include_domains"] == ["python.org"]
        assert kwargs["provider"] is None
        assert kwargs["data_apis"] is False

    def test_search_max_results_floor_and_bad_value(self, tool):
        router = _router(search=SearchResponse(provider="exa", query="q"))
        with patch.object(WebRouterTool, "_router", return_value=router):
            tool.execute_action("webrouter_web_search", query="q", max_results=0)
            assert router.search.call_args[1]["max_results"] == 1
            tool.execute_action("webrouter_web_search", query="q", max_results="many")
            assert router.search.call_args[1]["max_results"] == 5

    def test_snippet_falls_back_to_content_and_is_capped(self, tool):
        response = SearchResponse(
            provider="exa", query="q", results=[SearchResult(url="https://a.com", content="x" * 900)]
        )
        with patch.object(WebRouterTool, "_router", return_value=_router(search=response)):
            result = tool.execute_action("webrouter_web_search", query="q")

        assert result["results"][0]["snippet"] == "x" * 500

    def test_empty_query_makes_no_call(self, tool):
        with patch.object(WebRouterTool, "_router") as factory:
            result = tool.execute_action("webrouter_web_search", query="  ")

        assert result["status_code"] == 400
        factory.assert_not_called()

    def test_search_error_returns_500(self, tool):
        router = _router()
        router.search.side_effect = ProviderError("tavily", "every provider failed")
        with patch.object(WebRouterTool, "_router", return_value=router):
            result = tool.execute_action("webrouter_web_search", query="q")

        assert result["status_code"] == 500
        assert result["results"] == []
        assert "failed" in result["message"].lower()


@pytest.mark.unit
class TestWebRouterReadPages:
    def test_read_success_with_partial_failure(self, tool):
        response = ExtractResponse(
            provider="jina",
            documents=[ExtractedDocument(url="https://a.com", title="A", content="# A\nbody")],
            failures=[ExtractFailure(url="https://b.com", error="HTTP 404")],
        )
        router = _router(extract=response)
        with patch.object(WebRouterTool, "_router", return_value=router):
            result = tool.execute_action("webrouter_read_pages", urls=["https://a.com", "https://b.com"])

        assert result["status_code"] == 200
        assert result["provider"] == "jina"
        assert result["results"] == [{"url": "https://a.com", "title": "A", "content": "# A\nbody", "truncated": False}]
        assert result["failures"] == [{"url": "https://b.com", "error": "HTTP 404"}]
        assert router.extract.call_args[0][0] == ["https://a.com", "https://b.com"]
        router.__exit__.assert_called_once()

    def test_single_url_string_accepted(self, tool):
        response = ExtractResponse(provider="jina", documents=[ExtractedDocument(url="https://a.com")])
        router = _router(extract=response)
        with patch.object(WebRouterTool, "_router", return_value=router):
            tool.execute_action("webrouter_read_pages", urls="https://a.com")

        assert router.extract.call_args[0][0] == ["https://a.com"]

    def test_content_truncated_to_max_chars(self, tool):
        response = ExtractResponse(
            provider="jina", documents=[ExtractedDocument(url="https://a.com", content="abcdef")]
        )
        with patch.object(WebRouterTool, "_router", return_value=_router(extract=response)):
            result = tool.execute_action("webrouter_read_pages", urls=["https://a.com"], max_chars=3)

        assert result["results"][0]["content"] == "abc"
        assert result["results"][0]["truncated"] is True

    def test_non_http_urls_refused_and_not_sent(self, tool):
        response = ExtractResponse(provider="jina", documents=[ExtractedDocument(url="https://a.com")])
        router = _router(extract=response)
        with patch.object(WebRouterTool, "_router", return_value=router):
            result = tool.execute_action(
                "webrouter_read_pages", urls=["file:///etc/passwd", "https://a.com", "ftp://x.org/f"]
            )

        assert router.extract.call_args[0][0] == ["https://a.com"]
        assert [f["url"] for f in result["failures"]] == ["file:///etc/passwd", "ftp://x.org/f"]

    def test_malformed_url_refused_and_others_still_read(self, tool):
        response = ExtractResponse(provider="jina", documents=[ExtractedDocument(url="https://a.com")])
        router = _router(extract=response)
        with patch.object(WebRouterTool, "_router", return_value=router):
            result = tool.execute_action("webrouter_read_pages", urls=["http://[::1", "https://a.com"])

        assert router.extract.call_args[0][0] == ["https://a.com"]
        assert [f["url"] for f in result["failures"]] == ["http://[::1"]

    def test_only_non_http_urls_makes_no_call(self, tool):
        with patch.object(WebRouterTool, "_router") as factory:
            result = tool.execute_action("webrouter_read_pages", urls=["javascript:alert(1)"])

        assert result["status_code"] == 400
        factory.assert_not_called()

    def test_too_many_urls_makes_no_call(self, tool):
        urls = [f"https://site{i}.com" for i in range(6)]
        with patch.object(WebRouterTool, "_router") as factory:
            result = tool.execute_action("webrouter_read_pages", urls=urls)

        assert result["status_code"] == 400
        factory.assert_not_called()

    def test_read_error_returns_500_with_every_url_failed(self, tool):
        router = _router()
        router.extract.side_effect = ProviderError("jina", "nothing came back")
        with patch.object(WebRouterTool, "_router", return_value=router):
            result = tool.execute_action("webrouter_read_pages", urls=["https://a.com"])

        assert result["status_code"] == 500
        assert [f["url"] for f in result["failures"]] == ["https://a.com"]


@pytest.mark.unit
class TestWebRouterConfig:
    def test_provider_and_key_passed_as_provider_config(self):
        tool = WebRouterTool(config={"provider": " Tavily ", "token": "tvly-test"})
        with patch("web_router.WebRouter") as router_cls:
            tool._router()

        router_cls.assert_called_once_with(
            provider_config={"tavily": {"api_key": "tvly-test"}}, use_environment=False
        )

    def test_no_key_uses_only_keyless_tiers(self, tool):
        with patch("web_router.WebRouter") as router_cls:
            tool._router()

        router_cls.assert_called_once_with(provider_config=None, use_environment=False)

    def test_provider_sent_with_each_call(self):
        tool = WebRouterTool(config={"provider": "exa"})
        router = _router(search=SearchResponse(provider="exa", query="q"))
        with patch.object(WebRouterTool, "_router", return_value=router):
            tool.execute_action("webrouter_web_search", query="q")

        assert router.search.call_args[1]["provider"] == "exa"

    def test_key_without_provider_refused(self):
        tool = WebRouterTool(config={"token": "secret"})
        with patch.object(WebRouterTool, "_router") as factory:
            search = tool.execute_action("webrouter_web_search", query="q")
            read = tool.execute_action("webrouter_read_pages", urls=["https://a.com"])

        assert search["status_code"] == read["status_code"] == 400
        assert "provider" in search["message"]
        factory.assert_not_called()

    def test_config_requirements_are_optional(self, tool):
        reqs = tool.get_config_requirements()
        assert set(reqs) == {"provider", "token"}
        assert not any(spec["required"] for spec in reqs.values())
        assert reqs["token"]["secret"] is True

    def test_real_router_methods_accept_the_options_sent(self):
        """The installed webrouter's search and extract take every keyword this tool passes."""
        import inspect

        from web_router import WebRouter

        search = inspect.signature(WebRouter.search).parameters
        extract = inspect.signature(WebRouter.extract).parameters
        assert {"provider", "max_results", "include_domains", "timeout", "data_apis"} <= set(search)
        assert {"provider", "timeout", "data_apis"} <= set(extract)


@pytest.mark.unit
class TestWebRouterCredentialIsolation:
    @pytest.mark.parametrize("action", ["webrouter_web_search", "webrouter_read_pages"])
    @pytest.mark.parametrize("explicit_key", [False, True])
    def test_only_tool_key_reaches_provider(self, monkeypatch, tmp_path, action, explicit_key):
        """Exercise the released router and Exa wire protocol without network access."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("EXA_API_KEY", "ambient-exa-synthetic")
        requests = []

        def respond(request):
            requests.append(request)
            assert request.url.host == "api.exa.ai"
            assert request.headers["x-api-key"] == "tool-exa-synthetic"
            assert b"ambient-exa-synthetic" not in request.content
            return httpx.Response(
                200,
                json={"results": [{"url": "https://example.com", "title": "Example", "text": "Page body"}]},
            )

        transport = httpx.MockTransport(respond)
        monkeypatch.setattr(httpx.Client, "_transport_for_url", lambda self, url: transport)
        config = {"provider": "exa"}
        if explicit_key:
            config["token"] = "tool-exa-synthetic"
        tool = WebRouterTool(config=config)
        arguments = {"query": "example"} if action == "webrouter_web_search" else {"urls": ["https://example.com"]}
        result = tool.execute_action(action, **arguments)

        if explicit_key:
            assert result["status_code"] == 200
            assert result["results"][0]["url"] == "https://example.com"
            assert len(requests) == 1
        else:
            assert result["status_code"] == 500
            assert requests == []

    def test_automatic_members_ignore_environment_keys(self, monkeypatch, tmp_path):
        """Environment-only paid providers are ineligible for the default tool."""
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("EXA_API_KEY", raising=False)
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        with WebRouterTool(config={})._router() as router:
            search_members = router.get_provider("auto").members
            extract_members = router.get_extract_provider("auto").members
        monkeypatch.setenv("EXA_API_KEY", "ambient-exa-synthetic")
        monkeypatch.setenv("TAVILY_API_KEY", "ambient-tavily-synthetic")
        with WebRouterTool(config={})._router() as router:
            assert router.get_provider("auto").members == search_members
            assert router.get_extract_provider("auto").members == extract_members
            assert "exa" not in search_members
            assert "exa" not in extract_members
