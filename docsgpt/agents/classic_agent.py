import logging
from typing import Dict, Generator, Optional

from docsgpt.agents.base import BaseAgent
from docsgpt.agents.tools.graph_search import add_graph_search_tool
from docsgpt.agents.tools.internal_search import add_internal_search_tool
from docsgpt.agents.tools.wiki import add_wiki_tool
from docsgpt.logging import LogContext

logger = logging.getLogger(__name__)


class ClassicAgent(BaseAgent):
    """A simplified agent with clear execution flow.

    Pre-fetches ``prefetch`` sources into the prompt and, when a
    ``retriever_config`` is supplied, also exposes ``agentic_tool`` sources
    via the internal_search tool. A ``prefetch_and_tool`` source is both
    pre-fetched and searchable. With no ``retriever_config`` (every source
    at the default ``prefetch`` exposure) no search tool is added and behavior
    is identical to plain pre-fetch.
    """

    def __init__(
        self,
        retriever_config: Optional[Dict] = None,
        wiki_config: Optional[Dict] = None,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.retriever_config = retriever_config or {}
        self.wiki_config = wiki_config or {}

    def _gen_inner(
        self, query: str, log_context: LogContext
    ) -> Generator[Dict, None, None]:
        """Core generator function for ClassicAgent execution flow"""

        tools_dict = self.tool_executor.get_tools()
        if self.retriever_config:
            add_internal_search_tool(tools_dict, self.retriever_config)
            add_graph_search_tool(tools_dict, self.retriever_config)
        if self.wiki_config:
            add_wiki_tool(tools_dict, self.wiki_config)
        self._add_attachments_tool(tools_dict)
        self._prepare_tools(tools_dict)

        messages = self._build_messages(self.prompt, query)
        self._attach_citation_registry()
        llm_response = self._llm_gen(messages, log_context)

        yield from self._handle_response(
            llm_response, tools_dict, messages, log_context
        )

        if self.retriever_config:
            self._collect_internal_sources()

        yield {"sources": self.retrieved_docs}
        yield {"tool_calls": self._get_truncated_tool_calls()}

        log_context.stacks.append(
            {"component": "agent", "data": {"tool_calls": self.tool_calls.copy()}}
        )
