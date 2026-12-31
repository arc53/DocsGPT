"""Agent runtime: default tools, context management, workflows and artifacts."""

from __future__ import annotations

from typing import Annotated, Literal, Optional

from pydantic import Field
from pydantic_settings import NoDecode

from docsgpt.core.settings._shared import EnvList, SettingsGroup

# A run and each Loop item have their own fixed visit budget. Only the size
# of a portable graph can be overridden, including for older agent files.
WORKFLOW_MAX_VISITS = 50


class AgentSettings(SettingsGroup):
    """What an agent may do per turn and how its context is kept within budget."""

    AGENT_NAME: str = Field(default="classic", description="Default agent type for agentless chats.")
    DEFAULT_AGENT_LIMITS: dict[str, int] = Field(
        default={"token_limit": 50000, "request_limit": 500},
        description="Per-agent default quotas: tokens and requests.",
    )
    DEFAULT_CHAT_TOOLS: Annotated[list[str], NoDecode, EnvList(none_is_empty=True)] = Field(
        default=["memory", "read_webpage", "scheduler", "monitor"],
        description=(
            'Config-free tools on by default in agentless chats, as a JSON list of tool names (["memory","scheduler"]) '
            "or comma-separated names. none (or []) turns them all off; an empty value keeps the default. scheduler is "
            "dual-registered in BUILTIN_AGENT_TOOLS so one synthetic id resolves via defaults or the agent picker. Add "
            "code_executor and artifact_generator once a sandbox runner is configured; both execute through "
            "it and would fail on every call without one. check_job is never listed or toggled (an entry is ignored): "
            "every turn that can hand calls off to a background job gets it; nor is ask_user, which every "
            "interactive chat turn from a client that draws question forms gets. monitor is offered only while "
            "MONITORS_ENABLED is on. show_visual follows INLINE_VISUALS and not this list, except that an empty "
            "list turns it off too."
        ),
    )
    INLINE_VISUALS: Literal["on", "no_scripts", "off"] = Field(
        default="on",
        description=(
            "Whether an answer can hold visuals: small charts and calculators the model writes as HTML, shown in a "
            "frame of their own. on shows them, no_scripts shows them without running their scripts, off takes the "
            "show_visual tool away and shows the visuals of older answers as text and tables. An admin's choice in "
            "the app wins over this value."
        ),
    )
    WEBHOOK_RUN_TIMEOUT: int = Field(
        default=600,
        gt=0,
        description=(
            "Wall-clock cap on one agent webhook run, in seconds (at least 30). Past it the run stops and its task "
            'ends with a "timeout" result; the worker kills it 60 seconds later if it has not stopped by then.'
        ),
    )
    AGENT_TRUSTED_ORIGINS: Annotated[list[str], NoDecode, EnvList(none_is_empty=True)] = Field(
        default=["https://app.docsgpt.cloud", "https://ent.docsgpt.cloud"],
        description=(
            "Browser origins every agent that restricts its origins accepts besides its own list, as a JSON "
            "list or comma-separated origins. This instance's own frontend is always accepted too: API_URL, "
            "OIDC_FRONTEND_URL, and localhost:5173 when API_URL is on loopback. none (or []) trusts no extra "
            "origin; an empty value keeps the default."
        ),
    )
    ENABLE_TOOL_PREFETCH: bool = Field(
        default=True,
        description=(
            "Run the read-only tool actions a prompt template names before the agent's first turn, in chats and "
            "in scheduled, webhook and follow-up runs, so its tools variables render with their results. Actions "
            "that write, are off or ask first, and tools on a connected account, never run this way. Does not "
            "affect document retrieval."
        ),
    )
    TOOL_RESULT_MAX_TOKENS: int = Field(
        default=20000,
        ge=0,
        description="Cap on one tool result entering the LLM context (0 disables); journal and DB keep it whole.",
    )
    MAX_TOOL_ITERATIONS: int = Field(
        default=25,
        ge=1,
        le=200,
        description=(
            "Tool-call rounds one turn may run before the model must answer without tools. A turn repeating the "
            "same calls is warned once and then wrapped up early, whatever this cap. An agent's "
            "config.max_tool_rounds overrides this."
        ),
    )
    AGENT_TURN_DEADLINE_SECONDS: int = Field(
        default=0,
        ge=0,
        description=(
            "Wall-clock seconds an agent's tool loop may run before the model must answer without tools, counted "
            "from the turn's first model response (or from the resume after an approval). Checked between tool "
            "rounds, so a running tool is never cut. 0 sets no deadline. An agent's config.turn_deadline_seconds "
            "overrides this."
        ),
    )
    RESEARCH_MAX_STEPS: int = Field(
        default=6,
        ge=1,
        description=(
            "Research steps a Research agent's plan may run for a complex question. Simple and moderate questions "
            "get a third and two thirds of it (2 and 4 at the default), at least 1."
        ),
    )
    RESEARCH_MAX_STEP_ROUNDS: int = Field(
        default=5,
        ge=1,
        description="Tool-call rounds one Research agent step may run before it writes its findings.",
    )
    RESEARCH_TIMEOUT_SECONDS: int = Field(
        default=300,
        ge=1,
        description=(
            "Wall-clock seconds a Research agent's research may take. Checked before each step and each round, "
            "so a running call is never cut; past it the agent writes its report from what it found."
        ),
    )
    RESEARCH_TOKEN_BUDGET: int = Field(
        default=100_000,
        ge=1,
        description=(
            "Tokens a Research agent may use before its report (clarifying, planning and the research steps). "
            "Checked before each step and each round; past it the agent writes its report from what it found."
        ),
    )
    INTERNAL_SEARCH_TIMEOUT_SECONDS: int = Field(
        default=60,
        ge=0,
        description=(
            "Seconds one internal_search call (search, list or read of the agent's sources) may take before it "
            "returns an error result to the model instead. 0 sets no limit."
        ),
    )
    INTERNAL_SEARCH_MAX_CALLS: int = Field(
        default=20,
        ge=0,
        description=(
            "internal_search calls one agent turn may run. A search past it is not run, and the model answers "
            "without tools from the results it has. A repeated call answered from an earlier identical one does "
            "not count. 0 sets no limit. An agent's config.max_search_calls overrides this."
        ),
    )
    SEARCH_MODEL_TIMEOUT_SECONDS: int = Field(
        default=15,
        ge=1,
        description=(
            "Seconds an agent's search model (config.search_model) may look for passages before the agent answers "
            "from what was found so far."
        ),
    )
    TOOL_RESULT_REFS_ENABLED: bool = Field(
        default=True,
        description=(
            "Store a tool result over TOOL_RESULT_MAX_TOKENS whole and give the model its shape, a preview and a "
            "reference it reads with the query_tool_result tool. Off, the result is cut to its start and end."
        ),
    )
    TOOL_RESULT_PREVIEW_TOKENS: int = Field(
        default=1500,
        ge=100,
        description="Tokens of a stored tool result's preview the model gets with its reference.",
    )
    TOOL_RESULT_REF_MAX_BYTES: int = Field(
        default=8_000_000,
        gt=0,
        description="Largest tool result stored for query_tool_result, in bytes; a bigger one is cut instead.",
    )
    TOOL_RESULT_REF_RETENTION_DAYS: int = Field(
        default=30,
        gt=0,
        description="Days a stored tool result stays readable with query_tool_result before a daily sweep deletes it.",
    )
    TOOL_SEARCH_ENABLED: bool = Field(
        default=True,
        description=(
            "Past TOOL_SEARCH_THRESHOLD tool actions, send the model only the turn's core actions (server tools, "
            "retrieval tools, client tools, actions called earlier in the conversation) and let it find the rest with "
            "the search_tools tool. An agent's config.tool_search overrides this and the threshold."
        ),
    )
    TOOL_SEARCH_THRESHOLD: int = Field(
        default=30,
        ge=1,
        description="Tool actions an agent's own tools may show the model before the rest wait for search_tools.",
    )
    TOOL_SCRIPT_ENABLED: bool = Field(
        default=True,
        description=(
            "Offer the run_tool_script tool: the model writes a short Python script that calls the turn's read-only "
            "tool actions as functions, loops and aggregates over their results, and gets back only the script's "
            "final value. Scripts run in the Monty sandbox (no files, network or host access). An agent's "
            "config.tool_script overrides this."
        ),
    )
    TOOL_SCRIPT_MIN_ACTIONS: int = Field(
        default=3,
        ge=1,
        description=(
            "Read-only tool actions a turn needs, listed or held back for tool search, before it is offered "
            "run_tool_script; the tool is added once one of them is listed. The default chat tools an agentless chat "
            "gets without adding them (DEFAULT_CHAT_TOOLS) don't count, though a script can call them."
        ),
    )
    TOOL_SCRIPT_MAX_CALLS: int = Field(
        default=50,
        ge=1,
        description=(
            "Tool calls one script may make; the call past it stops the script. Each call runs, is checked and is "
            "journaled like a direct one, so billed tools (Brave search) are billed per call."
        ),
    )
    TOOL_SCRIPT_MAX_CALLS_PER_TURN: int = Field(
        default=200,
        ge=1,
        description="Tool calls all of one turn's scripts may make together; the call past it stops its script.",
    )
    TOOL_SCRIPT_TIMEOUT_SECONDS: float = Field(
        default=30.0,
        gt=0,
        description="Seconds a script may compute, not counting the time its tool calls take.",
    )
    TOOL_SCRIPT_MAX_MEMORY_MB: int = Field(
        default=128,
        ge=16,
        description="Memory one script's sandbox may use, in megabytes, tool results it holds included.",
    )
    API_TOOL_TIMEOUT_SECONDS: float = Field(
        default=90,
        gt=0,
        description=(
            "Seconds an API Tool request may take, from the connect to the last byte of the response. A request "
            "past it fails with a timeout error."
        ),
    )
    API_TOOL_MAX_RESPONSE_BYTES: int = Field(
        default=8_000_000,
        gt=0,
        description=(
            "Largest response body the API Tool reads, in bytes, counted after decompression. A successful response "
            "over it fails the action with an error; an error response's body is cut at it."
        ),
    )

    # Chat attachments.
    ATTACHMENT_BUDGET_SHARE: float = Field(
        default=0.5,
        gt=0,
        le=1,
        description=(
            "Largest fraction of the model's context window a turn's attached files may take. Files that do not "
            "fit are listed in the turn's manifest and, past the first partial one, left to tools."
        ),
    )
    ATTACHMENT_MAX_NATIVE_PARTS: int = Field(
        default=40,
        ge=0,
        description=(
            "Native file parts (images, PDFs, PDF page images) sent per turn; past the cap files go as extracted "
            "text or are left out. Keep it below the provider's per-request image limit."
        ),
    )

    # Conversation compression.
    ENABLE_CONVERSATION_COMPRESSION: bool = Field(
        default=True, description="Compress long conversations once they approach the context window."
    )
    COMPRESSION_THRESHOLD_PERCENTAGE: float = Field(
        default=0.8, gt=0, le=1, description="Fraction of the context window at which compression triggers."
    )
    COMPRESSION_MODEL_OVERRIDE: Optional[str] = Field(
        default=None, description="Use a different model for compression; unset reuses the answer model."
    )
    COMPRESSION_PROMPT_VERSION: str = Field(default="v1.0", description="Tracks compression prompt iterations.")
    COMPRESSION_MAX_HISTORY_POINTS: int = Field(
        default=3, description="Keep only the last N compression points to prevent DB bloat."
    )
    COMPRESSION_RECENT_FIELD_MAX_TOKENS: int = Field(
        default=8000, ge=0, description="Per-field cap on the verbatim tail kept after a compression point (0 disables)."
    )

    # Workflows.
    WORKFLOW_NODE_NATIVE_MAX_FILES: int = Field(
        default=5,
        description=(
            "Files per node passed natively to the LLM; past the cap they are extracted to text or dropped, to "
            "bound context and cost. Re-uses SANDBOX_MAX_INPUT_BYTES per file."
        ),
    )
    WORKFLOW_NODE_EXTRACT_MAX_FILES: int = Field(
        default=5,
        description=(
            "Documents per node extracted via the parsing worker. Each issues a separate blocking parse; past "
            "the cap they are skipped with a truncation note."
        ),
    )
    WORKFLOW_NODE_EXTRACT_BUDGET_SECONDS: int = Field(
        default=900,
        description=(
            "Wall clock one node may spend on blocking parses, shared across all of them. Without it a node "
            "could serialize WORKFLOW_NODE_EXTRACT_MAX_FILES full windows on a web threadpool slot."
        ),
    )
    WORKFLOW_STREAM_MAX_EVENT_BYTES: int = Field(
        default=32 * 1024,
        ge=1024,
        description=(
            "Largest workflow step event a run streams, in bytes of JSON. A finished step whose output and state "
            "changes are larger is streamed as a summary (an output preview and the changed keys); the full values "
            "stay in the run's saved steps. A node set to stream_output: full is exempt."
        ),
    )
    WORKFLOW_DOCUMENT_LINES_CACHE_TTL: int = Field(
        default=86400,
        description=(
            "Seconds the line-numbered text of a workflow input document (file_passing: lines) stays cached in "
            "Redis, keyed by the file's content hash, so a later run over the same file skips the parse. 0 "
            "disables the cache; a run still reads each document only once."
        ),
    )
    WORKFLOW_LOOP_MAX_CONCURRENCY: int = Field(
        default=4,
        ge=1,
        description=(
            "Most items a loop node runs at once, whatever its own concurrency says. Each running item holds a "
            "thread and usually an LLM call."
        ),
    )
    WORKFLOW_LOOP_MAX_ITEMS: int = Field(
        default=100,
        ge=1,
        description="Most items one loop node accepts, whatever its own max_items says; a longer list fails the node.",
    )
    WORKFLOW_RETRY_MAX_ATTEMPTS: int = Field(
        default=5,
        ge=1,
        description="Most attempts a workflow node's retry policy may ask for; 1 turns node retries off.",
    )
    WORKFLOW_RETRY_MAX_DELAY_SECONDS: float = Field(
        default=300,
        ge=0,
        description=(
            "Longest wait before one retry of a workflow node. A Retry-After longer than this fails the node "
            "instead of retrying early."
        ),
    )
    WORKFLOW_RUN_STALE_SECONDS: int = Field(
        default=3600,
        description=(
            "A run row is pre-created as running; a disconnect or crash can strand it there. The beat reaper "
            "fails runs still running past this, or past the longest run time limit plus a margin when that is "
            "longer. Generous so a long run is never cut off."
        ),
    )

    # Per-user artifact quotas, enforced at persistence time. 0 or negative disables a quota.
    ARTIFACT_MAX_BYTES: int = Field(
        default=50 * 1024 * 1024, description="Cap on a single stored artifact version's bytes (0 disables)."
    )
    ARTIFACT_MAX_COUNT_PER_USER: int = Field(default=5000, description="Cap on artifacts a user may own (0 disables).")
    ARTIFACT_MAX_TOTAL_BYTES_PER_USER: int = Field(
        default=5 * 1024 * 1024 * 1024, description="Cap on a user's total stored artifact bytes (0 disables)."
    )

    # Agent export and import (YAML files). Import refuses a file over these bounds, and export refuses to write one.
    AGENT_IMPORT_MAX_BYTES: int = Field(
        default=512 * 1024,
        ge=1,
        description=(
            "Largest agent YAML file an import accepts, in bytes of UTF-8. Export refuses an agent whose file "
            "would be larger. Keep AGENT_IMPORT_MAX_REQUEST_BYTES at least twice this."
        ),
    )
    AGENT_IMPORT_MAX_REQUEST_BYTES: int = Field(
        default=2 * 1024 * 1024,
        ge=1,
        description=(
            "Largest agent import request body, in bytes. The web app sends the YAML inside JSON with the "
            "resolution (ids, tool secrets, model keys), and JSON escaping can double a YAML file, so this is "
            "kept apart from AGENT_IMPORT_MAX_BYTES; a value below that counts as AGENT_IMPORT_MAX_BYTES."
        ),
    )
    AGENT_IMPORT_MAX_REFERENCES: int = Field(
        default=100,
        ge=1,
        description=(
            "Most sources (Knowledge folders included), tools, models or workflow step prompts one agent file "
            "may list, each counted on its own. Export refuses an agent over it."
        ),
    )
    AGENT_IMPORT_MAX_API_ACTIONS: int = Field(
        default=100,
        ge=1,
        description=(
            "Most actions one API tool in an agent file may carry. Import refuses the file when it would create "
            "that tool; export refuses an agent that has one."
        ),
    )
    AGENT_IMPORT_MAX_WORKFLOW_NODES: int = Field(
        default=WORKFLOW_MAX_VISITS,
        ge=1,
        description=(
            "Most nodes in an imported or exported workflow, counting all branches and Loop bodies. "
            "Set to 200 to accept older files of up to 200 nodes. Does not change the visit limit per path."
        ),
    )
    AGENT_IMPORT_MAX_WORKFLOW_EDGES: int = Field(
        default=400,
        ge=1,
        description="Most workflow edges an agent file may hold. Export refuses a workflow agent over it.",
    )

    # Draft with DocsGPT (the drafter): fills the agent form from a description; saves only a prompt it wrote.
    DRAFTER_ENABLED: bool = Field(
        default=True,
        description=(
            'Offer "Draft with DocsGPT", which fills the agent form from a description. It never publishes or '
            'deletes anything and saves only a prompt it wrote, when the user picks "Use this prompt"; the agent '
            "is saved only by the user. It runs on the task model; with no model to run on it is hidden even "
            "while this is on."
        ),
    )
    DRAFTER_RATE_LIMIT_PER_MINUTE: int = Field(
        default=10,
        ge=0,
        description=(
            "Drafts one user may start per minute (0 disables the limit). Counted in Redis; without Redis nothing "
            "is limited. Drafter calls also count against the user's usage quota."
        ),
    )
    DRAFTER_MAX_RUNNING_TURNS: int = Field(
        default=4,
        ge=0,
        description=(
            "Draft turns one user may have running at once (0 disables the limit); a turn past it is refused as "
            "rate-limited. Counted in Redis; without Redis nothing is limited. A turn that never ended (a crashed "
            "worker) stops counting once its turn deadline has passed."
        ),
    )
    DRAFTER_CALL_TIMEOUT_SECONDS: float = Field(
        default=0.0,
        ge=0,
        description=(
            "Longest one drafter model call may take, retries included, before the turn ends with a retryable "
            "error the panel offers to try again (0, the default: no limit of its own, so only the turn deadline "
            "applies). Off by default because a slow model's single call can take several minutes. A Stop ends "
            "a waiting call at once either way."
        ),
    )
    DRAFTER_TURN_TIMEOUT_SECONDS: float = Field(
        default=300.0,
        ge=0,
        description=(
            "Longest one draft turn may take across all its model calls (reading included) before it ends with "
            "a retryable error the panel offers to try again (0: no limit)."
        ),
    )
    DRAFTER_MODEL_RETRIES: int = Field(
        default=1,
        ge=0,
        description=(
            "Retries of one drafter model call that failed before it answered with an error another try may fix "
            "(a 5xx, 429, timeout or dropped connection). A retry waits what the provider's Retry-After asks, up "
            "to 10 seconds, and starts only with at least 30 seconds of the deadline left; otherwise the turn "
            "ends at once with an error the panel offers to try again. A call that failed partway is never "
            "retried, and the provider SDK makes no retries of its own."
        ),
    )

    # Requests a run puts to people (Ask a Person steps, tool approvals with nobody in the chat).
    PERSON_REQUESTS_RETENTION_DAYS: int = Field(
        default=90,
        gt=0,
        description=(
            "Days a request that was answered, expired or cancelled is kept, with its answer, comment, field "
            "values and a tool call's arguments; then the minute sweep deletes it and Activity's History no "
            "longer lists it. Open requests are never deleted."
        ),
    )
