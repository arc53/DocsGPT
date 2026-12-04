import logging

import requests

from docsgpt.agents.tools.action_contracts import arr, contract, obj, scalar, with_contracts
from docsgpt.agents.tools.base import Tool

logger = logging.getLogger(__name__)


class BraveSearchTool(Tool):
    """
    Brave Search
    A tool for performing web and image searches using the Brave Search API.
    Requires an API key for authentication.
    """

    def __init__(self, config):
        self.config = config
        self.token = config.get("token", "")
        self.base_url = "https://api.search.brave.com/res/v1"

    def execute_action(self, action_name, **kwargs):
        actions = {
            "brave_web_search": self._web_search,
            "brave_image_search": self._image_search,
        }

        if action_name in actions:
            return actions[action_name](**kwargs)
        else:
            raise ValueError(f"Unknown action: {action_name}")

    def _web_search(
        self,
        query,
        country="ALL",
        search_lang="en",
        count=10,
        offset=0,
        safesearch="off",
        freshness=None,
        result_filter=None,
        extra_snippets=False,
        summary=False,
    ):
        """
        Performs a web search using the Brave Search API.
        """
        logger.debug("Performing Brave web search for: %s", query)

        url = f"{self.base_url}/web/search"

        params = {
            "q": query,
            "country": country,
            "search_lang": search_lang,
            "count": min(count, 20),
            "offset": min(offset, 9),
            "safesearch": safesearch,
        }

        if freshness:
            params["freshness"] = freshness
        if result_filter:
            params["result_filter"] = result_filter
        if extra_snippets:
            params["extra_snippets"] = 1
        if summary:
            params["summary"] = 1
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "X-Subscription-Token": self.token,
        }

        response = requests.get(url, params=params, headers=headers, timeout=100)

        if response.status_code == 200:
            return {
                "status_code": response.status_code,
                "results": response.json(),
                "message": "Search completed successfully.",
            }
        else:
            return {
                "status_code": response.status_code,
                "message": f"Search failed with status code: {response.status_code}.",
            }

    def _image_search(
        self,
        query,
        country="ALL",
        search_lang="en",
        count=5,
        safesearch="off",
        spellcheck=False,
    ):
        """
        Performs an image search using the Brave Search API.
        """
        logger.debug("Performing Brave image search for: %s", query)

        url = f"{self.base_url}/images/search"

        params = {
            "q": query,
            "country": country,
            "search_lang": search_lang,
            "count": min(count, 100),  # API max is 100
            "safesearch": safesearch,
            "spellcheck": 1 if spellcheck else 0,
        }

        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "X-Subscription-Token": self.token,
        }

        response = requests.get(url, params=params, headers=headers, timeout=100)

        if response.status_code == 200:
            return {
                "status_code": response.status_code,
                "results": response.json(),
                "message": "Image search completed successfully.",
            }
        else:
            return {
                "status_code": response.status_code,
                "message": f"Image search failed with status code: {response.status_code}.",
            }

    action_contracts = {
        "brave_web_search": contract(
            obj(
                {
                    "status_code": scalar("integer", "HTTP status of the Brave API call."),
                    "results": obj(
                        {
                            "web": obj(
                                {
                                    "results": arr(
                                        obj(
                                            {
                                                "title": scalar("string"),
                                                "url": scalar("string"),
                                                "description": scalar("string", "Snippet."),
                                            }
                                        )
                                    )
                                }
                            )
                        },
                        description="Brave's web search response as its API returns it; only on success.",
                    ),
                    "message": scalar("string"),
                },
                required=["status_code", "message"],
            ),
            read_only=True,
        ),
        "brave_image_search": contract(
            obj(
                {
                    "status_code": scalar("integer", "HTTP status of the Brave API call."),
                    "results": obj(
                        {
                            "results": arr(
                                obj(
                                    {
                                        "title": scalar("string"),
                                        "url": scalar("string", "The page the image is on."),
                                        "source": scalar("string"),
                                        "thumbnail": obj({"src": scalar("string")}),
                                        "properties": obj({"url": scalar("string", "The image itself.")}),
                                    }
                                )
                            )
                        },
                        description="Brave's image search response as its API returns it; only on success.",
                    ),
                    "message": scalar("string"),
                },
                required=["status_code", "message"],
            ),
            read_only=True,
        ),
    }

    def get_actions_metadata(self):
        actions = [
            {
                "name": "brave_web_search",
                "access": "read",
                "description": (
                    "Search the web with Brave Search. Returns result titles, "
                    "URLs, and snippets. Use it for current events or "
                    "information not found in the user's documents."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "The search query (max 400 characters, 50 words)",
                        },
                        "search_lang": {
                            "type": "string",
                            "description": "The search language preference (default: en)",
                        },
                        "freshness": {
                            "type": "string",
                            "description": "Time filter for results (pd: last 24h, pw: last week, pm: last month, py: last year)",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "brave_image_search",
                "access": "read",
                "description": (
                    "Search for images with Brave Search. Returns image "
                    "titles, page URLs, and thumbnail URLs."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "The search query (max 400 characters, 50 words)",
                        },
                        "count": {
                            "type": "integer",
                            "description": "Number of results to return (max 100, default: 5)",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
        ]
        return with_contracts(actions, self.action_contracts)

    def get_config_requirements(self):
        return {
            "token": {
                "type": "string",
                "label": "API Key",
                "description": "Brave Search API key for authentication",
                "required": True,
                "secret": True,
                "order": 1,
            },
        }
