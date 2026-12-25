from __future__ import annotations

from typing import Optional

from docsgpt.llm.docsgpt_provider import DocsGPTAPILLM
from docsgpt.llm.providers.base import Provider


class DocsGPTProvider(Provider):
    name = "docsgpt"
    llm_class = DocsGPTAPILLM

    def get_api_key(self, settings) -> Optional[str]:
        # DocsGPTAPILLM supplies its own public credential.
        return None

    def is_enabled(self, settings) -> bool:
        """Offer the stock hosted model, or an alternative the operator has opted into."""
        if getattr(settings, "ENABLE_HOSTED_DOCSGPT", False) is True:
            return True
        return (
            settings.LLM_PROVIDER == self.name
            and not settings.OPENAI_BASE_URL
            and settings.LLM_NAME in (None, "", "docsgpt", "docsgpt-local")
        )
