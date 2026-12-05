from urllib.parse import urlsplit

import requests

from docsgpt.agents.tools.base import Tool


class ContextDevSearchTool(Tool):
    """Context.dev

    Search the public web with query-relevant Highlights.
    """

    def __init__(self, config: dict) -> None:
        """Initialize without network access or requiring a configured key.

        Args:
            config: Native connection configuration containing the secret token.
        """
        self.token = config.get("token", "")

    def execute_action(self, action_name: str, **kwargs: object) -> dict:
        """Run the advertised search action using this connection's API key.

        Args:
            action_name: The native action name, context_web_search.
            **kwargs: Search arguments; query must contain 1–500 characters.

        Returns:
            HTTP-style status and labelled search results, or a fixed error message.
        """
        if action_name != "context_web_search":
            return {"status_code": 400, "message": "Unknown Context.dev action."}
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            return {"status_code": 400, "message": "Search query must contain 1–500 characters."}
        if not isinstance(self.token, str) or not self.token.strip():
            return {"status_code": 401, "message": "A Context.dev API key is required."}
        try:
            response = requests.post(
                "https://api.context.dev/v1/web/search",
                headers={"Authorization": f"Bearer {self.token}"},
                json={"query": query, "numResults": 10, "highlightsOptions": {"enabled": True}},
                timeout=30,
                allow_redirects=False,
            )
        except requests.Timeout:
            return {"status_code": 504, "message": "Context.dev search timed out."}
        except (requests.RequestException, UnicodeError):
            # The executor records exceptions; transport validation can include credentials.
            return {"status_code": 502, "message": "Could not reach Context.dev search."}
        if response.status_code != 200:
            status = response.status_code if response.status_code >= 400 else 502
            return {"status_code": status, "message": "Context.dev search failed."}
        try:
            data = response.json()
        except ValueError:
            return self._invalid_response()
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            return self._invalid_response()
        partial = data.get("partial", False)
        if not isinstance(partial, bool) or (partial and not data["results"]):
            return self._invalid_response()
        results = []
        for item in data["results"]:
            if not isinstance(item, dict):
                return self._invalid_response()
            title, url = item.get("title"), item.get("url")
            description = item.get("description")
            if description is None:
                description = ""
            if not isinstance(title, str) or not isinstance(url, str) or not isinstance(description, str):
                return self._invalid_response()
            try:
                parsed = urlsplit(url)
                if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
                    return self._invalid_response()
            except ValueError:
                return self._invalid_response()
            highlights = item.get("highlights")
            passages = []
            if isinstance(highlights, dict) and highlights.get("code") == "SUCCESS":
                passages = highlights.get("highlights")
                if passages is None:
                    passages = []
                if not isinstance(passages, list) or any(not isinstance(passage, str) for passage in passages):
                    return self._invalid_response()
                passages = [passage for passage in passages if passage.strip()]
            snippet = "\n".join(passages) if passages else description
            results.append(
                {
                    "title": title,
                    "url": url,
                    "snippet": snippet,
                    "snippet_source": "highlights" if passages else "description" if description else "none",
                }
            )
        return {
            "status_code": 200,
            "results": results,
            "partial": partial,
            "message": "Search returned partial results." if partial else "Search completed successfully.",
        }

    @staticmethod
    def _invalid_response() -> dict:
        """Return an error without exposing transport or provider validation data.

        Returns:
            A fixed failure message with status code 502.
        """
        return {"status_code": 502, "message": "Context.dev returned an incomplete or invalid search response."}

    def get_actions_metadata(self) -> list:
        """Describe the read-only action for native agent tool discovery.

        Returns:
            One search action schema with its required query parameter.
        """
        return [
            {
                "name": "context_web_search",
                "description": "Search the public web. Returns original URLs and Highlights when available; "
                "description-only snippets are labelled. Partial results are marked partial.",
                "access": "read",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 500,
                            "description": "The web search query.",
                        }
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            }
        ]

    def get_config_requirements(self) -> dict:
        """Use the native per-connection secret credential field.

        Returns:
            The required secret token field for the connection's API key.
        """
        return {
            "token": {
                "type": "string",
                "label": "API key",
                "description": "Context.dev API key",
                "required": True,
                "secret": True,
                "order": 1,
            }
        }
