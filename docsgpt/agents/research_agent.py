import json
import logging
import os
import time
import uuid
from typing import Any, Dict, Generator, List, Optional

from docsgpt import tracing
from docsgpt.core.run_budget import is_budget_exhausted
from docsgpt.agents.attachment_budget import _attachment_id, assign_refs
from docsgpt.agents.attachment_context import sanitize_filename
from docsgpt.agents.base import BaseAgent
from docsgpt.agents.cannot_complete import cannot_complete_reason, drop_cannot_complete_marker
from docsgpt.agents.citations import document_key
from docsgpt.agents.tool_executor import ToolExecutor, record_refused_call, refusal_texts
from docsgpt.agents.tools.graph_search import add_graph_search_tool
from docsgpt.agents.tools.internal_search import add_internal_search_tool
from docsgpt.agents.tools.wiki import add_wiki_tool
from docsgpt.agents.tools.think import THINK_TOOL_ENTRY, THINK_TOOL_ID
from docsgpt.agents.tool_search import activate_called
from docsgpt.llm.handlers.base import (
    CUT_OFF_RESULT,
    ToolCall,
    bound_tool_result_for_llm,
    mark_cut_off_call,
    record_cut_off_call,
    take_tool_images,
)
from docsgpt.logging import LogContext
from docsgpt.retriever.base import quote_source_name
from docsgpt.retriever.labels import UNTITLED, prompt_fields, title_withheld

logger = logging.getLogger(__name__)

# Defaults of the RESEARCH_* settings (a constructor argument overrides the setting)
DEFAULT_MAX_STEPS = 6
DEFAULT_MAX_SUB_ITERATIONS = 5
DEFAULT_TIMEOUT_SECONDS = 300  # 5 minutes
DEFAULT_TOKEN_BUDGET = 100_000
DEFAULT_PARALLEL_WORKERS = 3

# Adaptive depth caps per complexity level at DEFAULT_MAX_STEPS; they scale with the agent's max_steps
COMPLEXITY_CAPS = {
    "simple": 2,
    "moderate": 4,
    "complex": 6,
}

_PROMPTS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "prompts",
    "research",
)


def _load_prompt(name: str) -> str:
    with open(os.path.join(_PROMPTS_DIR, name), "r", encoding="utf-8") as f:
        return f.read()


CLARIFICATION_PROMPT = _load_prompt("clarification.txt")
PLANNING_PROMPT = _load_prompt("planning.txt")
STEP_PROMPT = _load_prompt("step.txt")
SYNTHESIS_PROMPT = _load_prompt("synthesis.txt")

# The step ranges planning.txt gives per complexity at DEFAULT_MAX_STEPS; _planning_prompt rewrites them to the
# agent's scaled caps, so the default sends the file unchanged
_PLANNING_RANGES = {
    "simple": ("with 1-2 focused searches", "1-2"),
    "moderate": ("Needs 3-4 searches", "3-4"),
    "complex": ("Requires 5-6 searches", "5-6"),
}


def _phase_span(phase: str, **attributes: Any) -> Any:
    """Open a trace span for one research phase (clarify, plan, a step, synthesis)."""
    return tracing.start_span(
        tracing.KIND_STEP,
        f"research {phase}",
        attributes={"docsgpt.research.phase": phase.split(" ")[0], **attributes},
    )


# ---------------------------------------------------------------------------
# CitationManager
# ---------------------------------------------------------------------------


class CitationManager:
    """Tracks and deduplicates citations across research steps."""

    def __init__(self):
        self.citations: Dict[int, Dict] = {}
        self._counter = 0

    def add(self, doc: Dict) -> int:
        """Give each document one reference across research steps.

        Args:
            doc: A retrieved passage with its source and document identity.

        Returns:
            The number of the first passage from this document, preserving its link state.
        """
        key = document_key(doc)
        for num, existing in self.citations.items():
            if key.matches(document_key(existing)):
                return num
        self._counter += 1
        self.citations[self._counter] = doc
        return self._counter

    def add_docs(self, docs: List[Dict]) -> str:
        """Register multiple docs, return formatted citation mapping text."""
        mapping_lines = []
        for doc in docs:
            num = self.add(doc)
            title = UNTITLED if title_withheld(doc) else doc.get("title", UNTITLED)
            mapping_lines.append(f"[{num}] {title}")
        return "\n".join(mapping_lines)

    def format_references(self) -> str:
        """Generate the ``[N] "title" (path: …, url: …)`` lines for the report's references.

        The footer goes into the synthesis prompt and from there into the
        report, so it is built from the screened labels the model sees
        elsewhere (``prompt_fields``): the title (else the file name; a
        withheld one is ``"Untitled"``), the document's path and, only while
        its source shows links, its address. Never the chunk's raw
        ``source``: that is a stored path, a worker's temp path, a source id
        or an address the source may not show. Each value is JSON-quoted so it
        stays on its line.

        Returns:
            str: One line per citation, in number order, or ``"No sources found."``.
        """
        if not self.citations:
            return "No sources found."
        lines = []
        for num, doc in sorted(self.citations.items()):
            fields = prompt_fields(doc)
            title = next((value for name, value in fields if name == "source"), "")
            where = [f"{name}: {quote_source_name(value)}" for name, value in fields if name in ("path", "url")]
            line = f"[{num}] {quote_source_name(title) or UNTITLED}"
            lines.append(f"{line} ({', '.join(where)})" if where else line)
        return "\n".join(lines)

    def get_all_docs(self) -> List[Dict]:
        return list(self.citations.values())


# ---------------------------------------------------------------------------
# ResearchAgent
# ---------------------------------------------------------------------------


class ResearchAgent(BaseAgent):
    """Multi-step research agent with parallel execution and budget controls.

    Orchestrates: Plan -> Research (per step, optionally parallel) -> Synthesize.
    """

    def __init__(
        self,
        retriever_config: Optional[Dict] = None,
        wiki_config: Optional[Dict] = None,
        max_steps: Optional[int] = None,
        max_sub_iterations: Optional[int] = None,
        timeout_seconds: Optional[int] = None,
        token_budget: Optional[int] = None,
        parallel_workers: int = DEFAULT_PARALLEL_WORKERS,
        *args,
        **kwargs,
    ):
        """Build the agent; a budget left as None takes its instance setting.

        Args:
            retriever_config: The agent's retrieval settings.
            wiki_config: The agent's wiki settings.
            max_steps: Research steps for a complex question (``RESEARCH_MAX_STEPS``).
            max_sub_iterations: Tool-call rounds per step (``RESEARCH_MAX_STEP_ROUNDS``).
            timeout_seconds: Wall-clock seconds for the research (``RESEARCH_TIMEOUT_SECONDS``).
            token_budget: Tokens for the research (``RESEARCH_TOKEN_BUDGET``).
            parallel_workers: Steps researched at once.
            *args: Passed to :class:`BaseAgent`.
            **kwargs: Passed to :class:`BaseAgent`.
        """
        from docsgpt.core.settings import settings

        super().__init__(*args, **kwargs)
        self.retriever_config = retriever_config or {}
        self.wiki_config = wiki_config or {}
        self.max_steps = int(settings.RESEARCH_MAX_STEPS if max_steps is None else max_steps)
        self.max_sub_iterations = int(
            settings.RESEARCH_MAX_STEP_ROUNDS if max_sub_iterations is None else max_sub_iterations
        )
        self.timeout_seconds = int(settings.RESEARCH_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds)
        self.token_budget = int(settings.RESEARCH_TOKEN_BUDGET if token_budget is None else token_budget)
        self.parallel_workers = parallel_workers
        self.citations = CitationManager()
        self._start_time: float = 0
        self._tokens_used: int = 0
        self._last_token_snapshot: int = 0
        # Names of this turn's files an attachment control withheld, for the report to mention.
        self._withheld_names: List[str] = []

    # ------------------------------------------------------------------
    # Budget & timeout helpers
    # ------------------------------------------------------------------

    def _attach_citation_registry(self) -> None:
        """Keep the search tools' per-call labels.

        Research numbers its sources itself (:class:`CitationManager`), per
        step and in the final report, so a shared registry would only make
        the tools' labels disagree with it.
        """

    def _complexity_cap(self, complexity: str) -> int:
        """Return how many planned steps a question of ``complexity`` may run.

        ``COMPLEXITY_CAPS`` holds the caps at ``DEFAULT_MAX_STEPS``; they scale in proportion to ``max_steps``, so
        the default gives 2, 4 and 6 and a higher setting gives a complex question more steps. An unknown
        complexity gets ``max_steps``.

        Args:
            complexity: The planner's assessment: simple, moderate or complex.

        Returns:
            The cap, from 1 to ``max_steps``.
        """
        base = COMPLEXITY_CAPS.get(complexity)
        if base is None:
            return self.max_steps
        scaled = round(base * self.max_steps / DEFAULT_MAX_STEPS)
        return max(1, min(scaled, self.max_steps))

    def _planning_prompt(self) -> str:
        """Return the planning prompt with each complexity's step range taken from the scaled caps.

        A level's range runs from one above the previous level's cap to its own cap (simple starts at 1), so the
        default ``max_steps`` sends ``planning.txt`` unchanged (1-2, 3-4, 5-6) and a higher setting asks the
        planner for the steps it may now run. A range that collapses to one number is written as that number.

        Returns:
            The planning system prompt.
        """
        prompt = PLANNING_PROMPT
        low = 1
        for level in ("simple", "moderate", "complex"):
            cap = self._complexity_cap(level)
            low = min(low, cap)
            span = f"{low}-{cap}" if low < cap else str(cap)
            default_text, default_span = _PLANNING_RANGES[level]
            prompt = prompt.replace(default_text, default_text.replace(default_span, span), 1)
            low = cap + 1
        return prompt

    def _is_timed_out(self) -> bool:
        return (time.monotonic() - self._start_time) >= self.timeout_seconds

    def _elapsed(self) -> float:
        return round(time.monotonic() - self._start_time, 1)

    def _track_tokens(self, count: int):
        self._tokens_used += count

    def _budget_remaining(self) -> int:
        return max(self.token_budget - self._tokens_used, 0)

    def _is_over_budget(self) -> bool:
        return self._tokens_used >= self.token_budget

    def _snapshot_llm_tokens(self) -> int:
        """Read current token usage from LLM and return delta since last snapshot."""
        current = self.llm.token_usage.get("prompt_tokens", 0) + self.llm.token_usage.get("generated_tokens", 0)
        delta = current - self._last_token_snapshot
        self._last_token_snapshot = current
        return delta

    # ------------------------------------------------------------------
    # Main orchestration
    # ------------------------------------------------------------------

    def _gen_inner(
        self, query: str, log_context: LogContext
    ) -> Generator[Dict, None, None]:
        self._start_time = time.monotonic()
        tools_dict = self._setup_tools()

        # Phase 0: Clarification (skip if user is responding to a prior clarification).
        # A scheduled run has nobody to answer a question, so it goes straight on.
        if not self._is_follow_up() and self.endpoint != "schedule":
            with _phase_span("clarify"):
                clarification = self._clarification_phase(query)
            if clarification:
                yield {"metadata": {"is_clarification": True}}
                yield {"answer": clarification}
                yield {"sources": []}
                yield {"tool_calls": []}
                log_context.stacks.append(
                    {"component": "agent", "data": {"clarification": True}}
                )
                return

        # Phase 1: Planning (with adaptive depth)
        yield {"type": "research_progress", "data": {"status": "planning"}}
        with _phase_span("plan") as plan_span:
            plan, complexity = self._planning_phase(query)
            plan_span.set(
                **{"docsgpt.research.steps": len(plan or []), "docsgpt.research.complexity": complexity}
            )

        if not plan:
            logger.warning("ResearchAgent: Planning produced no steps, falling back")
            plan = [{"query": query, "rationale": "Direct investigation"}]
            complexity = "simple"

        yield {
            "type": "research_plan",
            "data": {"steps": plan, "complexity": complexity},
        }

        # Phase 2: Research each step (yields progress events in real-time)
        intermediate_reports = []
        for i, step in enumerate(plan):
            step_num = i + 1
            step_query = step.get("query", query)

            if self._is_timed_out():
                logger.warning(
                    f"ResearchAgent: Timeout at step {step_num}/{len(plan)} "
                    f"({self._elapsed()}s)"
                )
                break
            if self._is_over_budget():
                logger.warning(
                    f"ResearchAgent: Token budget exhausted at step {step_num}/{len(plan)}"
                )
                break

            yield {
                "type": "research_progress",
                "data": {
                    "step": step_num,
                    "total": len(plan),
                    "query": step_query,
                    "status": "researching",
                },
            }

            with _phase_span(f"step {step_num}", **{"docsgpt.research.step": step_num}) as step_span:
                step_span.preview("query", step_query)
                report = self._research_step(step_query, tools_dict)
            intermediate_reports.append({"step": step, "content": report})

            yield {
                "type": "research_progress",
                "data": {
                    "step": step_num,
                    "total": len(plan),
                    "query": step_query,
                    "status": "complete",
                },
            }

        # Phase 3: Synthesis (streaming)
        if self._is_timed_out():
            logger.warning(
                f"ResearchAgent: Timeout ({self._elapsed()}s) before synthesis, "
                f"synthesizing with {len(intermediate_reports)} reports"
            )
        yield {
            "type": "research_progress",
            "data": {
                "status": "synthesizing",
                "elapsed_seconds": self._elapsed(),
                "tokens_used": self._tokens_used,
            },
        }
        with _phase_span("synthesis"):
            yield from self._synthesis_phase(
                query, plan, intermediate_reports, tools_dict, log_context
            )

        # Sources and tool calls
        self.retrieved_docs = self.citations.get_all_docs()
        yield {"sources": self.retrieved_docs}
        yield {"tool_calls": self._get_truncated_tool_calls()}

        logger.info(
            f"ResearchAgent completed: {len(intermediate_reports)}/{len(plan)} steps, "
            f"{self._elapsed()}s, ~{self._tokens_used} tokens"
        )
        log_context.stacks.append(
            {"component": "agent", "data": {"tool_calls": self.tool_calls.copy()}}
        )

    # ------------------------------------------------------------------
    # Tool setup
    # ------------------------------------------------------------------

    def _setup_tools(self) -> Dict:
        """Build tools_dict with user tools + internal search + think."""
        tools_dict = self.tool_executor.get_tools()

        add_internal_search_tool(tools_dict, self.retriever_config)
        add_graph_search_tool(tools_dict, self.retriever_config)
        if self.wiki_config:
            add_wiki_tool(tools_dict, self.wiki_config)

        think_entry = dict(THINK_TOOL_ENTRY)
        think_entry["config"] = {}
        tools_dict[THINK_TOOL_ID] = think_entry

        self._add_attachments_tool(tools_dict)
        self._prepare_tools(tools_dict)
        # Not in a workflow's step: the run checked its files, which come here without their text.
        if self.attachment_planning:
            self._withhold_attachments()
        return tools_dict

    def _withhold_attachments(self) -> None:
        """Keep a file an attachment control blocks from the research steps and from the report.

        No plan is made of the files here: the steps open them with the attachments tool, and the report's
        request carries ``self.attachments``.
        """
        self._screen_attachments()
        withheld = self.withheld_attachments
        if self._attachments_tool_config:
            self._attachments_tool_config["withheld_refs"] = [
                file.ref for file in assign_refs(self.attachments, self.earlier_attachments)
                if withheld.intersection(file.attachment_ids)
            ]
        self._withheld_names = [
            sanitize_filename(a.get("filename")) for a in self.attachments if _attachment_id(a) in withheld
        ]
        self.attachments = [a for a in self.attachments if _attachment_id(a) not in withheld]

    # ------------------------------------------------------------------
    # Phase 0: Clarification
    # ------------------------------------------------------------------

    def _is_follow_up(self) -> bool:
        """Check if the user is responding to a prior clarification.

        Uses the metadata flag stored in the conversation DB — no string matching.
        Only skip clarification when the last query was explicitly flagged
        as a clarification by this agent.
        """
        if not self.chat_history:
            return False
        last = self.chat_history[-1]
        meta = last.get("metadata", {})
        return bool(meta.get("is_clarification"))

    def _clarification_phase(self, question: str) -> Optional[str]:
        """Ask the LLM whether the question needs clarification.

        Returns formatted clarification text if needed, or None to proceed.
        Uses response_format to force valid JSON output.
        """
        messages = [
            {"role": "system", "content": CLARIFICATION_PROMPT},
            {"role": "user", "content": question},
        ]

        try:
            from docsgpt.activity.flags import check_stream

            check_stream(getattr(self.tool_executor, "message_id", None))
            response = self.llm.gen(
                model=self.upstream_model_id,
                messages=messages,
                tools=None,
                response_format={"type": "json_object"},
            )
            text = self._extract_text(response)
            self._track_tokens(self._snapshot_llm_tokens())
            logger.info(f"ResearchAgent clarification response: {text[:300]}")

            data = self._parse_clarification_json(text)
            if not data or not data.get("needs_clarification"):
                return None

            questions = data.get("questions", [])
            if not questions:
                return None

            # Format as a friendly response
            lines = [
                "Before I begin researching, I'd like to clarify a few things:\n"
            ]
            for i, q in enumerate(questions[:3], 1):
                lines.append(f"{i}. {q}")
            lines.append(
                "\nPlease provide these details and I'll start the research."
            )
            return "\n".join(lines)

        except Exception as e:
            if is_budget_exhausted(e):
                raise
            logger.error(f"Clarification phase failed: {e}", exc_info=True)
            return None  # proceed with research on failure

    def _parse_clarification_json(self, text: str) -> Optional[Dict]:
        """Parse clarification JSON from LLM response."""
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Try extracting from code fences
        for marker in ["```json", "```"]:
            if marker in text:
                start = text.index(marker) + len(marker)
                end = text.index("```", start) if "```" in text[start:] else len(text)
                try:
                    return json.loads(text[start:end].strip())
                except (json.JSONDecodeError, ValueError):
                    pass

        # Try finding JSON object
        for i, ch in enumerate(text):
            if ch == "{":
                for j in range(len(text) - 1, i, -1):
                    if text[j] == "}":
                        try:
                            return json.loads(text[i : j + 1])
                        except json.JSONDecodeError:
                            continue
                break

        return None

    # ------------------------------------------------------------------
    # Phase 1: Planning (with adaptive depth)
    # ------------------------------------------------------------------

    def _planning_phase(self, question: str) -> tuple[List[Dict], str]:
        """Decompose the question into research steps via LLM.

        Returns (steps, complexity) where complexity is simple/moderate/complex.
        """
        messages = [
            {"role": "system", "content": self._planning_prompt()},
            {"role": "user", "content": question},
        ]

        try:
            from docsgpt.activity.flags import check_stream

            check_stream(getattr(self.tool_executor, "message_id", None))
            response = self.llm.gen(
                model=self.upstream_model_id,
                messages=messages,
                tools=None,
                response_format={"type": "json_object"},
            )
            text = self._extract_text(response)
            self._track_tokens(self._snapshot_llm_tokens())
            logger.info(f"ResearchAgent planning LLM response: {text[:500]}")

            plan_data = self._parse_plan_json(text)
            if isinstance(plan_data, dict):
                complexity = plan_data.get("complexity", "moderate")
                steps = plan_data.get("steps", [])
            else:
                complexity = "moderate"
                steps = plan_data

            # Adaptive depth: cap steps based on assessed complexity
            cap = self._complexity_cap(complexity)
            steps = steps[:cap]

            logger.info(
                f"ResearchAgent plan: complexity={complexity}, "
                f"steps={len(steps)} (cap={cap})"
            )
            return steps, complexity

        except Exception as e:
            if is_budget_exhausted(e):
                raise
            logger.error(f"Planning phase failed: {e}", exc_info=True)
            return (
                [{"query": question, "rationale": "Direct investigation (planning failed)"}],
                "simple",
            )

    def _parse_plan_json(self, text: str):
        """Extract JSON plan from LLM response. Returns dict or list."""
        # Try direct parse
        try:
            data = json.loads(text)
            if isinstance(data, dict) and "steps" in data:
                return data
            if isinstance(data, list):
                return data
        except json.JSONDecodeError:
            pass

        # Try extracting from markdown code fences
        for marker in ["```json", "```"]:
            if marker in text:
                start = text.index(marker) + len(marker)
                end = text.index("```", start) if "```" in text[start:] else len(text)
                try:
                    data = json.loads(text[start:end].strip())
                    if isinstance(data, dict) and "steps" in data:
                        return data
                    if isinstance(data, list):
                        return data
                except (json.JSONDecodeError, ValueError):
                    pass

        # Try finding JSON object in text
        for i, ch in enumerate(text):
            if ch == "{":
                for j in range(len(text) - 1, i, -1):
                    if text[j] == "}":
                        try:
                            data = json.loads(text[i : j + 1])
                            if isinstance(data, dict) and "steps" in data:
                                return data
                        except json.JSONDecodeError:
                            continue
                break

        logger.warning(f"Could not parse plan JSON from: {text[:200]}")
        return []

    # ------------------------------------------------------------------
    # Phase 2: Research step (core loop)
    # ------------------------------------------------------------------

    def _research_step(self, step_query: str, tools_dict: Dict) -> str:
        """Run a focused research loop for one sub-question (sequential path)."""
        report = self._research_step_with_executor(
            step_query, tools_dict, self.tool_executor
        )
        self._collect_step_sources()
        return report

    def _research_step_with_executor(
        self, step_query: str, tools_dict: Dict, executor: ToolExecutor
    ) -> str:
        """Core research loop. Works with any ToolExecutor instance."""
        system_prompt = STEP_PROMPT.replace("{step_query}", step_query)
        # The steps are what call tools, so they are what can find a step impossible.
        marks_answer = self.endpoint == "schedule" and not getattr(self, "reports_cannot_complete_by_tool", False)
        if getattr(self, "reports_cannot_complete_by_tool", False):
            system_prompt = f"{system_prompt}\n\n{self.CANNOT_COMPLETE_TOOL_NOTE}"
        elif marks_answer:
            system_prompt = f"{system_prompt}\n\n{self.CANNOT_COMPLETE_MARKER_NOTE}"
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": step_query},
        ]

        last_search_empty = False

        for iteration in range(self.max_sub_iterations):
            # Check timeout and budget
            if self._is_timed_out():
                logger.info(
                    f"Research step '{step_query[:50]}' timed out at iteration {iteration}"
                )
                break
            if self._is_over_budget():
                logger.info(
                    f"Research step '{step_query[:50]}' hit token budget at iteration {iteration}"
                )
                break

            try:
                from docsgpt.activity.flags import check_stream

                check_stream(getattr(self.tool_executor, "message_id", None))
                response = self.llm.gen(
                    model=self.upstream_model_id,
                    messages=messages,
                    tools=self.tools if self.tools else None,
                )
                self._track_tokens(self._snapshot_llm_tokens())
            except Exception as e:
                if is_budget_exhausted(e):
                    raise
                logger.error(
                    f"Research step LLM call failed (iteration {iteration}): {e}",
                    exc_info=True,
                )
                break

            # Read the reply with the parser of the model that answered: a
            # fallback to another provider returns that provider's shape.
            parsed = self.llm_handler._parse_for_response(self, response)

            if not parsed.requires_tool_call:
                report = parsed.content or "No findings for this step."
                return self._take_step_marker(report, executor) if marks_answer else report

            if parsed.finish_reason == "length":
                mark_cut_off_call(parsed.tool_calls, self.tools)

            # Execute tool calls
            messages, last_search_empty = self._execute_step_tools_with_refinement(
                parsed.tool_calls,
                tools_dict,
                messages,
                executor,
                last_search_empty,
                final_round=iteration >= self.max_sub_iterations - 1,
            )

        # Max iterations / timeout / budget — ask for summary
        messages.append(
            {
                "role": "user",
                "content": "Please summarize your findings so far based on the information gathered.",
            }
        )
        try:
            from docsgpt.activity.flags import check_stream

            check_stream(getattr(self.tool_executor, "message_id", None))
            response = self.llm.gen(
                model=self.upstream_model_id, messages=messages, tools=None
            )
            self._track_tokens(self._snapshot_llm_tokens())
            text = self._extract_text(response)
            report = text or "Research step completed."
            return self._take_step_marker(report, executor) if marks_answer else report
        except Exception as exc:
            if is_budget_exhausted(exc):
                raise
            return "Research step completed."

    @staticmethod
    def _take_step_marker(report: str, executor: ToolExecutor) -> str:
        """Note a marked step report on the executor, as the tool would, and return it unmarked."""
        reason = cannot_complete_reason(report)
        if reason is None:
            return report
        if not getattr(executor, "cannot_complete", None):
            executor.cannot_complete = reason
        return drop_cannot_complete_marker(report) or report

    def _execute_step_tools_with_refinement(
        self,
        tool_calls,
        tools_dict: Dict,
        messages: List[Dict],
        executor: ToolExecutor,
        last_search_empty: bool,
        final_round: bool = False,
    ) -> tuple[List[Dict], bool]:
        """Execute tool calls with query refinement on empty results.

        Returns (updated_messages, was_last_search_empty).
        """
        search_returned_empty = False

        # One assistant message carries the whole parallel batch, followed by
        # one tool message per call, as in the chat loop. Gemini 3 rejects the
        # interleaved "call, result, call, result" layout with a 400: only the
        # batch's first call carries a thought signature.
        batch_assistant: Dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": []}
        if tool_calls:
            messages.append(batch_assistant)

        for call in tool_calls:
            # A held-back action the model called is declared from now on, run or refused.
            activate_called(executor, call.name)
            # A step runs inside one turn and nobody can answer a pause here,
            # so a call that would pause (approval, a connection, the client,
            # an outside caller's write on the owner's account) is refused.
            if call.cut_off:
                call.id = call.id or str(uuid.uuid4())
                record_cut_off_call(self, tools_dict, call, CUT_OFF_RESULT)
                refusal = CUT_OFF_RESULT, call.id
            else:
                refusal = self._refuse_paused_call(tools_dict, call, executor)
            if refusal is not None:
                result, call_id = refusal
            else:
                result, call_id = self._run_step_tool(tools_dict, call, executor)

            # Detect empty search results for refinement
            is_search = "search" in (call.name or "").lower()
            result_str = str(result) if result else ""
            if is_search and "No documents found" in result_str:
                search_returned_empty = True
                if last_search_empty:
                    # Two consecutive empty searches — inject refinement hint
                    result_str += (
                        "\n\nHint: Previous search also returned no results. "
                        "Try a very different query with different keywords, "
                        "or broaden your search terms."
                    )
                    result = result_str

            import json as _json

            args_str = (
                _json.dumps(call.arguments)
                if isinstance(call.arguments, dict)
                else call.arguments
            )
            tool_call_obj = {
                "id": call_id,
                "type": "function",
                "function": {"name": call.name, "arguments": args_str},
            }
            # Gemini 3 rejects a function call sent back without its signature.
            if call.thought_signature:
                tool_call_obj["thought_signature"] = call.thought_signature
            batch_assistant["tool_calls"].append(tool_call_obj)
            # Answer the id declared above, not the raw ``call.id``, which a
            # provider may leave empty (the executor then mints one).
            resolved_call = ToolCall(id=call_id, name=call.name, arguments=call.arguments)
            # As in the chat loop: every later iteration re-sends this result,
            # so the model gets a bounded copy (the journal keeps it whole).
            # The step's last round is followed by a summary call without tools.
            result = bound_tool_result_for_llm(
                self, tools_dict, call_id, result, tool=call.name, executor=executor, final=final_round
            )
            tool_message = self.llm_handler.create_tool_message(resolved_call, result)
            messages.append(take_tool_images(executor, tool_message))
        return messages, search_returned_empty

    def _run_step_tool(self, tools_dict: Dict, call, executor: ToolExecutor) -> tuple[Any, str]:
        """Run one tool call for a research step, turning a raised error into its result.

        As in the chat handler, a failing tool answers its call with the error
        so the model can work around it, instead of ending the whole run.

        Args:
            tools_dict: The step's tools.
            call: The model's tool call.
            executor: The run's executor.

        Returns:
            ``(tool result, call id)``.
        """
        from docsgpt.activity.flags import check_stream

        check_stream(getattr(getattr(self, "tool_executor", None), "message_id", None))
        gen = executor.execute(tools_dict, call, self.llm.__class__.__name__)
        try:
            while True:
                try:
                    event = next(gen)
                except StopIteration as e:
                    return e.value
                # Log tool_call status events instead of discarding them
                if isinstance(event, dict) and event.get("type") == "tool_call":
                    logger.debug(
                        "Tool %s status: %s",
                        event.get("data", {}).get("action_name", ""),
                        event.get("data", {}).get("status", ""),
                    )
        except Exception as e:
            if is_budget_exhausted(e):
                raise
            logger.error(f"Research step tool {call.name} failed: {e}", exc_info=True)
            # As in the chat loop: images the call queued before it failed
            # must not ride on its error result.
            take_tool_images(executor, {})
            return f"Error executing tool: {e}", call.id or str(uuid.uuid4())

    def _refuse_paused_call(
        self, tools_dict: Dict, call, executor: ToolExecutor
    ) -> Optional[tuple[str, str]]:
        """Refuse a call ``check_pause`` would pause on, as a headless run does.

        Args:
            tools_dict: The step's tools.
            call: The model's tool call.
            executor: The run's executor.

        Returns:
            ``(tool result, call id)`` when the call is refused, else None.
        """
        pause_info = executor.check_pause(
            tools_dict, call, self.llm.__class__.__name__
        )
        if not pause_info:
            return None
        pause_type = pause_info.get("pause_type")
        if pause_type == "headless_denied":
            reason = pause_info.get("deny_reason") or "This tool can't run here."
            result = f"Tool denied: {reason}"
            _, journal_error = refusal_texts(executor, reason)
            if executor.headless:
                executor.headless_denials.append(pause_info)
        elif pause_info.get("connection_required"):
            reason = "Its service needs to be connected first, and a research step can't wait for that."
            result = (
                "Tool not run: its service needs to be connected first, and a "
                "research step can't wait for that."
            )
            journal_error = "research: connection required"
        elif pause_type == "requires_client_execution":
            reason = "It runs in the user's app, which a research step can't reach."
            result = (
                "Tool not run: it runs in the user's app, which a research step "
                "can't reach."
            )
            journal_error = "research: client-side tool"
        else:
            reason = "This action needs the user's approval, which a research step can't ask for."
            result = (
                "Tool not run: this action needs the user's approval, which a "
                "research step can't ask for. Tell the user it needs their "
                "approval in a regular chat."
            )
            journal_error = "research: approval required"
        logger.info(
            "research_step_tool_refused",
            extra={
                "action_name": pause_info.get("action_name"),
                "pause_type": pause_type,
            },
        )
        record_refused_call(
            executor, pause_info, reason=reason, model_text=result, journal_error=journal_error
        )
        return result, pause_info["call_id"]

    def _collect_step_sources(self):
        """Register the search tools' docs (internal search and graph pages) with CitationManager."""
        for doc in self._search_tool_docs():
            self.citations.add(doc)

    # ------------------------------------------------------------------
    # Phase 3: Synthesis
    # ------------------------------------------------------------------

    def _synthesis_phase(
        self,
        question: str,
        plan: List[Dict],
        intermediate_reports: List[Dict],
        tools_dict: Dict,
        log_context: LogContext,
    ) -> Generator[Dict, None, None]:
        """Compile all findings into a final cited report (streaming)."""
        plan_lines = []
        for i, step in enumerate(plan, 1):
            plan_lines.append(
                f"{i}. {step.get('query', 'Unknown')} — {step.get('rationale', '')}"
            )
        plan_summary = "\n".join(plan_lines)

        findings_parts = []
        for i, report in enumerate(intermediate_reports, 1):
            step_query = report["step"].get("query", "Unknown")
            content = report["content"]
            findings_parts.append(
                f"--- Step {i}: {step_query} ---\n{content}"
            )
        findings = "\n\n".join(findings_parts)

        references = self.citations.format_references()

        synthesis_prompt = SYNTHESIS_PROMPT.replace("{question}", question)
        synthesis_prompt = synthesis_prompt.replace("{plan_summary}", plan_summary)
        synthesis_prompt = synthesis_prompt.replace("{findings}", findings)
        synthesis_prompt = synthesis_prompt.replace("{references}", references)

        request = f"Please write the research report for: {question}"
        if self._withheld_names:
            request += (
                "\n\nThese attached files were withheld by a content policy; tell the user they could not be used: "
                f"{', '.join(self._withheld_names)}."
            )
        messages = [
            {"role": "system", "content": synthesis_prompt},
            {"role": "user", "content": request},
        ]

        from docsgpt.activity.flags import check_stream

        check_stream(getattr(self.tool_executor, "message_id", None))
        llm_response = self.llm.gen_stream(
            model=self.upstream_model_id, messages=messages, tools=None
        )

        if log_context:
            from docsgpt.logging import build_stack_data

            log_context.stacks.append(
                {"component": "synthesis_llm", "data": build_stack_data(self.llm)}
            )

        yield from self._handle_response(
            llm_response, tools_dict, messages, log_context
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _extract_text(self, response) -> str:
        """Extract the text of a non-streaming LLM reply.

        Reads it with the handler of the model that answered, as the chat
        loop does: a fallback to another provider returns that provider's
        shape. A provider that was asked for no tools may hand back the
        text itself.

        Args:
            response: The reply ``self.llm.gen`` returned.

        Returns:
            The reply's text, or an empty string when it has none.
        """
        if response is None:
            return ""
        if isinstance(response, str):
            return response
        content = self.llm_handler._parse_for_response(self, response).content
        return content if isinstance(content, str) else ""
