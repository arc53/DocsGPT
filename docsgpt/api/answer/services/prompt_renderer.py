import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from docsgpt.retriever.base import quote_source_name
from docsgpt.retriever.graph_relations import GRAPH_RELATIONS_KEY, format_graph_relations
from docsgpt.retriever.labels import is_file_list, prompt_fields
from docsgpt.templates.namespaces import NamespaceManager

from docsgpt.templates.template_engine import TemplateEngine, TemplateRenderError

logger = logging.getLogger(__name__)


# The two ways a prompt places the retrieved documents itself. Documents
# travel with the user turn, so a prompt that uses either keeps them where it
# put them and suppresses that block rather than receiving them twice.
# ``{summaries}`` is the marker from before templates, with single braces:
# ``{{summaries}}`` is an unknown variable, which renders empty.
_SUMMARIES = re.compile(r"(?<!\{)\{summaries\}")
# The document-bearing keys of ``SourceNamespace.build``. ``documents`` is the
# documented way to write a custom citation loop, so it must be here too. An
# alias (``{% set s = source %}``) is not seen: that degrades to sending the
# documents twice, never to sending them nowhere. A ``source`` key of another
# value (``agent.ticket.source.content``) doesn't count.
_DOCUMENT_VARIABLE = re.compile(r"(?<![\w.])source(?:\.|\[\s*['\"])(?:summaries|content|docs_together|documents)\b")


def _is_template(text: str) -> bool:
    """Whether ``text`` is rendered as a Jinja2 template; anything else only has ``{summaries}`` filled."""
    return "{{" in text and "}}" in text


def fill_legacy_marker(text: str) -> str:
    """Write ``{summaries}`` in a template as the variable it stands for.

    Args:
        text: The raw (unrendered) prompt or message.

    Returns:
        str: The template to render; text without template syntax is unchanged.
    """
    return _SUMMARIES.sub("{{ source.summaries }}", text) if _is_template(text) else text


def prompt_embeds_documents(prompt_content: Optional[str]) -> bool:
    """Return True when the prompt injects the retrieved documents itself.

    Args:
        prompt_content: The raw (unrendered) prompt template.

    Returns:
        bool: True if the prompt has ``{summaries}``, or is a template that
        names a document-bearing variable.
    """
    if not prompt_content:
        return False
    return bool(
        _SUMMARIES.search(prompt_content)
        or (_is_template(prompt_content) and _DOCUMENT_VARIABLE.search(prompt_content))
    )


# The variable that renders the Citations section. The built-in prompts carry
# it (``prompts/fragments/citations.txt``); a template prompt opts in by
# writing it, the same way it opts into memory or the platform block.
_CITATION_RULES_MARKER = "source.citation_rules"


def prompt_requests_citations(prompt_content: Optional[str]) -> bool:
    """Return True when the prompt asks for ``[n]`` citations itself.

    Such a prompt owns the citation instruction, so the rule after the
    documents stops asking for source titles; any other prompt keeps it.

    Args:
        prompt_content: The raw (unrendered) prompt template.

    Returns:
        bool: True if the template references ``source.citation_rules``.
    """
    return bool(prompt_content) and _CITATION_RULES_MARKER in prompt_content


def format_docs_for_prompt(docs: Optional[list]) -> Optional[str]:
    """Format retrieved chunks as XML-tagged documents for prompt injection.

    Each chunk is wrapped in a ``<document index="n">`` block with a
    ``<knowledge>`` subtag naming the source it belongs to (so a question
    that names a source can be matched to its chunks), then the fixed
    allowlist of what is known about its document (D27, ``prompt_fields``):
    ``<source>`` (its title, else its file name, so the model can tell chunks
    apart and cite them by name), ``<url>`` while its source shows links,
    ``<date>`` (origin date), ``<author>`` and ``<location>`` (page, section
    or time range). Nothing else of a chunk's metadata reaches the model. All
    of it is text someone else chose (a source name, an uploaded filename, a
    page's ``<meta>``, a chunk title editable through the chunk API), so each
    is quoted (``quote_source_name``) and cannot close a tag; the title,
    author and location are also scored by the retrieval guardrail first (``_screen_docs``).
    A chunk GraphRAG returned adds a ``<relations>`` subtag with the graph
    relationships it supports, quoted the same way (``format_graph_relations``).

    A file list the hybrid retriever adds for a question asking for one
    (``kind: catalogue``) is no passage to cite: it follows the documents as a
    ``<file_list>`` block without an index, so the documents keep the numbers
    their citations use.
    """
    if not docs:
        return None
    return _DOCUMENT_SEPARATOR.join(
        "\n".join(_entry_parts(index, doc)) for index, doc in ((index, docs[pos]) for pos, index in _layout(docs))
    )


_DOCUMENT_SEPARATOR = "\n\n"


def _layout(docs: list) -> List[Tuple[int, Optional[int]]]:
    """The order ``format_docs_for_prompt`` renders ``docs`` in: the documents, numbered, then the file lists.

    Args:
        docs: The retrieved entries.

    Returns:
        list: ``(position, index)`` per entry, ``position`` in ``docs`` and
        ``index`` the document's 1-based number, ``None`` for a file list.
    """
    numbered: List[Tuple[int, Optional[int]]] = []
    lists: List[Tuple[int, Optional[int]]] = []
    for position, doc in enumerate(docs):
        if is_file_list(doc):
            lists.append((position, None))
        else:
            numbered.append((position, len(numbered) + 1))
    return numbered + lists


def _entry_parts(index: Optional[int], doc: Dict[str, Any]) -> Tuple[str, str]:
    """One entry's block in ``format_docs_for_prompt``, split before ``<content>``, without the line break there.

    Args:
        index: The document's 1-based number, ``None`` for a file list.
        doc: The retrieved entry.

    Returns:
        tuple: ``(head, body)``: the opening tag and the labels, then the
        content, the relations and the closing tag.
    """
    knowledge = quote_source_name(doc.get("source_name"))
    content = f"<content>\n{doc.get('text', '')}\n</content>"
    if index is None:
        head = ["<file_list>"]
        if knowledge:
            head.append(f"<knowledge>{knowledge}</knowledge>")
        return "\n".join(head), f"{content}\n</file_list>"
    head = [f'<document index="{index}">']
    if knowledge:
        head.append(f"<knowledge>{knowledge}</knowledge>")
    for name, value in prompt_fields(doc):
        head.append(f"<{name}>{quote_source_name(value)}</{name}>")
    body = [content]
    relations = format_graph_relations(doc.get(GRAPH_RELATIONS_KEY))
    if relations:
        body.append(f"<relations>\n{relations}\n</relations>")
    body.append("</document>")
    return "\n".join(head), "\n".join(body)


def relabeled_heads(scanned: Optional[list], docs: Optional[list]) -> Optional[List[Tuple[int, int, str]]]:
    """Where ``docs`` label their documents otherwise than ``scanned`` did, in ``format_docs_for_prompt(scanned)``.

    For the documents a retrieval verdict was given on (``scanned``) and the
    same documents once their labels were masked (``docs``): each entry's
    head (its opening tag and labels) as ``docs`` render it, at the offsets
    the head of ``scanned`` holds in their prompt text, file lists included.
    Only the heads are compared; the content, relations and closing tag are
    left to the text the verdict masked.

    Args:
        scanned: The documents as they were rendered for the scan.
        docs: The same documents, in the same order, after the verdict.

    Returns:
        list: ``(start, end, head)`` per entry whose head changed, in prompt
        order; ``None`` when the two are not the same number of documents.
    """
    scanned, docs = list(scanned or ()), list(docs or ())
    if len(scanned) != len(docs):
        return None
    swaps: List[Tuple[int, int, str]] = []
    offset = 0
    for position, index in _layout(scanned):
        before, after = scanned[position], docs[position]
        head, body = _entry_parts(index, before)
        new_head = _entry_parts(index, after)[0] if after is not before else head
        if new_head != head:
            swaps.append((offset, offset + len(head), new_head))
        offset += len(head) + 1 + len(body) + len(_DOCUMENT_SEPARATOR)
    return swaps


def resolve_prompt_skeleton(
    content: Optional[str], prompt_id: str, agent_type: Optional[str] = None
) -> tuple[Optional[str], Optional[str]]:
    """Split a resolved prompt into a template and an optional persona value.

    A custom prompt with no template syntax used to take a legacy path that
    substituted ``{summaries}`` and nothing else — so it silently shipped
    without the Boundaries rule (the prompt-injection guard), the platform
    block, the memory section or the attachment list. Staging it as a *value*
    inside the composed skeleton keeps all of those, and braces in the
    operator's text stay literal instead of being evaluated.

    Templated custom prompts are left alone: their authors opted into the
    namespaces and rely on them.

    Args:
        content: The raw prompt text resolved for this agent.
        prompt_id: The id it was resolved from.
        agent_type: Selects the classic or agentic skeleton.

    Returns:
        tuple: ``(template, persona)`` — ``persona`` is None when ``content``
        is already a usable template.
    """
    from docsgpt.prompts.composer import compose_preset, is_composed_preset

    if not content or is_composed_preset(prompt_id) or prompt_id == "reduce":
        return content, None
    if _is_template(content):
        return content, None
    # A legacy prompt whose only marker is ``{summaries}`` still needs the
    # legacy substitution; as a persona value it would ship verbatim.
    if prompt_embeds_documents(content):
        return content, None
    skeleton = (
        "agentic_default" if agent_type in ("agentic", "research") else "default"
    )
    return compose_preset(skeleton), content


class PromptRenderer:
    """Service for rendering prompts with dynamic context using namespaces"""

    def __init__(self):
        self.template_engine = TemplateEngine()
        self.namespace_manager = NamespaceManager()

    def render_prompt(
        self,
        prompt_content: str,
        user_id: Optional[str] = None,
        request_id: Optional[str] = None,
        passthrough_data: Optional[Dict[str, Any]] = None,
        docs: Optional[list] = None,
        docs_together: Optional[str] = None,
        tools_data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> str:
        """
        Render prompt with full context from all namespaces.

        Args:
            prompt_content: Raw prompt template string
            user_id: Current user identifier
            request_id: Unique request identifier
            passthrough_data: Parameters from web request
            docs: RAG retrieved documents
            docs_together: Concatenated document content
            tools_data: Pre-fetched tool results organized by tool name
            **kwargs: Additional parameters for namespace builders

        Returns:
            Rendered prompt string with all variables substituted

        Raises:
            TemplateRenderError: If template rendering fails
        """
        if not prompt_content:
            return ""

        uses_template = self._uses_template_syntax(prompt_content)

        if not uses_template:
            return self._apply_legacy_substitutions(prompt_content, docs_together)

        try:
            context = self.namespace_manager.build_context(
                user_id=user_id,
                request_id=request_id,
                passthrough_data=passthrough_data,
                docs=docs,
                docs_together=docs_together,
                tools_data=tools_data,
                **kwargs,
            )

            return self.template_engine.render(fill_legacy_marker(prompt_content), context)
        except TemplateRenderError:
            raise
        except Exception as e:
            error_msg = f"Prompt rendering failed: {str(e)}"
            logger.error(error_msg)
            raise TemplateRenderError(error_msg) from e

    def _uses_template_syntax(self, prompt_content: str) -> bool:
        """Check if prompt uses Jinja2 template syntax"""
        return _is_template(prompt_content)

    def _apply_legacy_substitutions(
        self, prompt_content: str, docs_together: Optional[str] = None
    ) -> str:
        """
        Apply backward-compatible substitutions for old prompt format.

        Handles the legacy {summaries} placeholder. When no documents were
        retrieved the placeholder is removed so the model never sees the
        raw template artifact.
        """
        return prompt_content.replace("{summaries}", docs_together or "")

    def validate_template(self, prompt_content: str) -> bool:
        """Validate prompt template syntax"""
        return self.template_engine.validate_template(prompt_content)

    def extract_variables(self, prompt_content: str) -> set[str]:
        """Extract all variable names from prompt template"""
        return self.template_engine.extract_variables(prompt_content)
