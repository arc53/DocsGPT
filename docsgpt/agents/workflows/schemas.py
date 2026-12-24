from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, TypedDict, Union, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class NodeType(str, Enum):
    START = "start"
    END = "end"
    AGENT = "agent"
    NOTE = "note"
    STATE = "state"
    CONDITION = "condition"
    CODE = "code"
    LOOP = "loop"
    ASK_PERSON = "ask_person"


# Key in a node's config naming the loop whose body the node belongs to. Body
# nodes are stored as ordinary graph nodes so every per-node scan (tool and
# source checks, export, adoption) sees them; only the walk treats them apart.
PARENT_ID_KEY = "parent_id"

# Node types a loop body may hold. Not ``ask_person``: items run side by side, and a run waits on one request.
LOOP_BODY_NODE_TYPES = frozenset({"agent", "code", "state", "condition", "note"})

# Names a loop's item variable may not take: template namespaces and the
# run's own inputs, which the item would shadow.
LOOP_RESERVED_VARIABLES = frozenset(
    {"agent", "artifacts", "system", "source", "tools", "passthrough", "query", "chat_history", "input_documents"}
)


def parent_id_of(config: Any) -> Optional[str]:
    """The loop a node's config places it in, or None for a top-level node."""
    if not isinstance(config, dict):
        return None
    value = config.get(PARENT_ID_KEY)
    return value if isinstance(value, str) and value.strip() else None


StreamOutput = Literal["full", "summary", "none"]
STREAM_OUTPUT_VALUES = ("full", "summary", "none")


class AgentType(str, Enum):
    CLASSIC = "classic"
    REACT = "react"
    AGENTIC = "agentic"
    RESEARCH = "research"


class ExecutionStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    # Stopped at an Ask a Person step until someone answers; the run row's
    # ``checkpoint`` holds what the resume needs. Not finished, not failed.
    WAITING = "waiting"
    COMPLETED = "completed"
    FAILED = "failed"


class RunCheckpoint(TypedDict, total=False):
    """``workflow_runs.checkpoint``: what a ``waiting`` run is rebuilt from when its request is settled.

    Written by the engine when the run stops at an Ask a Person step, read by
    ``resume_workflow_run``; NULL for every other run. Every key is JSON.

    Keys:
        version: The shape's version, ``1``.
        node_id: The Ask a Person node the run stopped at.
        request_id: The ``person_requests`` row it waits on, decided before the run is saved waiting.
        state: The run's state at the stop (serialized as the run's ``result`` is).
        documents_published: ``state["documents"]`` is the engine's list of the run's documents, kept
            without their text; the resume drops it so the documents are read again on first use.
        step_count: Steps executed so far, so the per-run step cap carries over.
        payer: The person billed, fixed when the run started (``quotas.payer``); None for the owner's default.
        trigger: ``app``, ``schedule``, ``webhook`` or ``api`` (as ``person_requests.trigger``).
        starter_id: The person who started it (a schedule's: who set it), if any.
        workflow_owner_id: The workflow's owner (a person, or a team's principal).
        workflow_id: The workflow.
        agent_id: The agent that ran it, if any.
        conversation_id: The chat it was started from, if any.
        message_id: The chat message the run answers, if any.
        schedule_id: The schedule that started it, if any.
        query: The run's input.
        passthrough: The request's passthrough values, if any.
        paused_at: When it stopped (ISO 8601).
        graph: The graph the run walks, in the embedded shape (``{name, description, retry_defaults,
            nodes: [{id, type, title, description, position, data}], edges: [{id, source, target,
            sourceHandle, targetHandle}]}``): a resume walks the graph the run started on, even after the
            workflow is edited (saving drops older versions).
        run_user_id: The run row's owner (the person who started it; the agent's owner for outside access).
        run_kind: The billing's run kind (``chat``, ``schedule``, ``published``), as ``quotas.payer.RUN_KINDS``.
        team_id: The workspace the run's spend belongs to (the billing's), or None for Personal.
        model_id: The model the run's agent ran on.
        model_user_id: The account that resolved the run model, distinct from the owner of pinned step models.
        caller: The caller's rules for tools: ``{external_caller, public_link_caller, tool_allowlist}``.
        schedule_run_id: The ``schedule_runs`` row that started it, for a scheduled run.
        webhook_task_id: The webhook's Celery task id, for a webhook run.
        resumed_at: When the last resume claimed the run (ISO 8601); the stale sweep times a resumed run from it.
    """

    version: int
    node_id: str
    request_id: str
    state: Dict[str, Any]
    documents_published: bool
    step_count: int
    payer: Optional[str]
    trigger: str
    starter_id: Optional[str]
    workflow_owner_id: str
    workflow_id: str
    agent_id: Optional[str]
    conversation_id: Optional[str]
    message_id: Optional[str]
    schedule_id: Optional[str]
    query: str
    passthrough: Optional[Dict[str, Any]]
    paused_at: str
    graph: Dict[str, Any]
    run_user_id: str
    run_kind: Optional[str]
    team_id: Optional[str]
    model_id: Optional[str]
    model_user_id: Optional[str]
    caller: Dict[str, Any]
    schedule_run_id: Optional[str]
    webhook_task_id: Optional[str]
    resumed_at: str


class Position(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: float = 0.0
    y: float = 0.0


class AgentNodeConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    agent_type: AgentType = AgentType.CLASSIC
    llm_name: Optional[str] = None
    # The step's own prompt text; the default stays for graphs saved without the key.
    system_prompt: str = "You are a helpful assistant."
    # A saved prompt the step runs instead of ``system_prompt``: a preset name
    # (``default``, ``creative``, ``strict``) or a ``prompts`` row id. Empty
    # or None runs ``system_prompt``.
    prompt_id: Optional[str] = None
    prompt_template: str = ""
    output_variable: Optional[str] = None
    stream_to_user: bool = True
    tools: List[str] = Field(default_factory=list)
    sources: List[str] = Field(default_factory=list)
    # Source folders read live: their owner's filed sources at run time.
    folders: List[str] = Field(default_factory=list)
    chunks: str = "6"
    retriever: str = ""
    model_id: Optional[str] = None
    json_schema: Optional[Dict[str, Any]] = None
    # Run-scoped documents fed to this node's LLM. Entries are state-var names
    # holding artifact refs (single dict or a list of dicts), raw artifact ids,
    # short refs (``A1``), or the ``"*"``/``"input_documents"`` token meaning
    # "every ref in ``state['input_documents']``".
    input_documents: List[str] = Field(default_factory=list)
    # How selected documents reach the model: ``auto`` (native when the model
    # accepts the mime, else extract to text), ``native`` (force native; raise
    # on an unsupported mime), ``extract`` (always inline extracted text), or
    # ``lines`` (the whole text with ``[D#:L#]`` line references; never cut,
    # the node fails when it does not fit).
    file_passing: Literal["auto", "native", "extract", "lines"] = "auto"
    # How the step's output and state changes reach the stream: ``summary``
    # sends them while the event fits WORKFLOW_STREAM_MAX_EVENT_BYTES and a
    # preview past that, ``full`` always, ``none`` never (status only). Any
    # node type may set it; the saved run keeps the full values either way.
    stream_output: StreamOutput = "summary"


class CodeNodeConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    code: str = ""
    inputs: List[str] = Field(default_factory=list)
    output_variable: Optional[str] = None
    timeout: Optional[int] = None
    json_schema: Optional[Dict[str, Any]] = None
    stream_output: StreamOutput = "summary"


class LoopNodeConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    # State path to the list, e.g. ``extracted.items``.
    items: str = ""
    item_variable: str = "item"
    concurrency: int = Field(default=4, ge=1)
    max_items: int = Field(default=50, ge=1)
    on_item_error: Literal["fail", "skip", "collect"] = "fail"
    output_variable: Optional[str] = None
    # Item state key whose value is the item's result; unset takes the output
    # of the last body node that wrote one.
    result_variable: Optional[str] = None


class ConditionCase(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    name: Optional[str] = None
    expression: str = ""
    # What the decision model reads to recognize this branch, in ``ai`` mode.
    description: Optional[str] = None
    source_handle: str = Field(..., alias="sourceHandle")


class ConditionNodeConfig(BaseModel):
    model_config = ConfigDict(extra="allow")
    # ``ai``: the decision model (arc-decide) picks the branch whose name and description fit the input.
    mode: Literal["simple", "advanced", "ai"] = "simple"
    cases: List[ConditionCase] = Field(default_factory=list)
    # What the decision model classifies; empty means the user's query.
    prompt_template: str = ""
    # The question asked; empty asks which branch the input belongs on.
    instructions: str = ""
    # Below this probability the top branch is not trusted and ``else`` is taken.
    min_confidence: float = 0.0
    # Opt-in, for a model that gives each branch its own ``fits``: ``else`` is taken when the chosen branch's
    # ``fits`` is under ``fit_threshold``. No effect with a model that gives none.
    else_when_no_fit: bool = False
    fit_threshold: float = 0.5
    output_variable: Optional[str] = None

    @field_validator("min_confidence", mode="before")
    @classmethod
    def _null_confidence_is_no_floor(cls, value: Any) -> Any:
        """Read a saved ``null`` as 0, the threshold off."""
        return 0.0 if value is None else value

    @field_validator("else_when_no_fit", mode="before")
    @classmethod
    def _null_is_off(cls, value: Any) -> Any:
        """Read a saved ``null`` as off."""
        return False if value is None else value

    @field_validator("fit_threshold", mode="before")
    @classmethod
    def _null_fit_threshold_is_the_default(cls, value: Any) -> Any:
        """Read a saved ``null`` as 0.5, where a branch's ``fits`` is even odds."""
        return 0.5 if value is None else value

    @model_validator(mode="after")
    def _confidence_in_range_for_ai(self) -> "ConditionNodeConfig":
        """Hold ``min_confidence`` and ``fit_threshold`` to 0..1 in ``ai`` mode only; rule modes ignore leftovers."""
        if self.mode == "ai" and not 0.0 <= self.min_confidence <= 1.0:
            raise ValueError("min_confidence must be a number from 0 to 1")
        if self.mode == "ai" and not 0.0 <= self.fit_threshold <= 1.0:
            raise ValueError("fit_threshold must be a number from 0 to 1")
        return self


# The option a model without ``fits`` (v0.2, v0.1) picks when no branch fits; it takes ``else``. No branch may take
# the name, so a workflow keeps working when ``DECISION_MODEL`` names one of those models.
AI_DECISION_NO_MATCH = "other"
# Most branches an AI decision may have: v0.2 and v0.1 take 2 to 16 options, one of them ``other``.
AI_DECISION_MAX_BRANCHES = 15


def branch_key(name: str) -> str:
    """An AI decision branch name as compared for repeats; the builder's ``branchKey`` folds the same way.

    Plain lowercasing, which JavaScript's ``toLowerCase()`` matches, with final sigma made
    ``σ`` because JavaScript lowercases a word-final ``Σ`` to ``ς``.
    """
    return name.lower().replace("ς", "σ")


class StateOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expression: str = ""
    target_variable: str = ""


#: The handle of an Ask a Person step's way out when nobody answers in time; no answer may take it.
NO_ANSWER_HANDLE = "no_answer"

#: Most answers (buttons) an Ask a Person step offers.
ASK_PERSON_MAX_ANSWERS = 4

#: How long an Ask a Person step (or a tool approval) may wait.
WaitChoice = Literal["1h", "1d", "3d", "7d", "30d"]

#: How long an Ask a Person step may wait, by its ``wait`` choice. The one place a choice becomes seconds.
WAIT_SECONDS: Dict[str, int] = {
    "1h": 3600,
    "1d": 86400,
    "3d": 3 * 86400,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
}
DEFAULT_WAIT: WaitChoice = "3d"

#: Types of the fields an Ask a Person step asks for.
AskFieldType = Literal["text", "long_text", "choice", "number"]
ASK_FIELD_TYPES = get_args(AskFieldType)

#: Who an Ask a Person step (or a tool approval) asks: whoever started the run, team roles, or named people.
AskMode = Literal["starter", "roles", "people"]
ASK_MODES = get_args(AskMode)

#: The roles a ``roles`` ask names: ``admin`` (Admins) or ``editor`` (Editors and Admins).
AskRole = Literal["admin", "editor"]
ASK_ROLES = get_args(AskRole)

#: Keys the answer's state holds besides the fields, which no field key may take.
ASK_PERSON_RESERVED_KEYS = frozenset({"answer", "answer_id", "comment", "by", "by_id", "at", "expired"})


def wait_seconds(wait: Optional[str]) -> int:
    """How many seconds an Ask a Person ``wait`` choice allows.

    Args:
        wait: ``1h``, ``1d``, ``3d``, ``7d`` or ``30d``; None or empty is the default (``3d``).

    Returns:
        int: The seconds.

    Raises:
        ValueError: Any other value.
    """
    choice = wait or DEFAULT_WAIT
    if choice not in WAIT_SECONDS:
        raise ValueError(f"not a wait choice: {wait!r}")
    return WAIT_SECONDS[choice]


def _default_answers() -> List["AskPersonAnswer"]:
    return [
        AskPersonAnswer(label="Approve", sourceHandle="approve"),
        AskPersonAnswer(label="Reject", sourceHandle="reject"),
    ]


class AskPersonAnswer(BaseModel):
    """One answer: a button, and the node's way out with the same handle."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)
    label: str
    source_handle: str = Field(..., alias="sourceHandle")


class AskPersonField(BaseModel):
    """A detail the person fills in; kept under ``key`` in the answer's state."""

    model_config = ConfigDict(extra="allow")
    key: str
    label: str = ""
    type: AskFieldType = "text"
    # A template ("Starts as"), rendered with the run's state when the request is made.
    default: str = ""
    # Only for ``choice``.
    options: List[str] = Field(default_factory=list)

    @field_validator("default", mode="before")
    @classmethod
    def _default_as_text(cls, value: Any) -> Any:
        if value is None:
            return ""
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        return value


class AskPersonAsk(BaseModel):
    """Who is asked. ``role`` is read only for ``roles``, ``people`` only for ``people``; Personal is always
    ``starter``."""

    model_config = ConfigDict(extra="allow")
    mode: AskMode = "starter"
    role: AskRole = "admin"
    people: List[str] = Field(default_factory=list)


class AskPersonNodeConfig(BaseModel):
    """An Ask a Person step: stop the run until a person answers, or the wait runs out.

    Each answer is a way out of the node (its ``sourceHandle``); ``no_answer``
    is the way out when nobody answers in time. The answer lands under
    ``output_variable`` (and ``node_<id>_output``) as
    ``{answer, answer_id, comment, by, by_id, at, <field key>…}``.
    """

    model_config = ConfigDict(extra="allow")
    message: str = ""
    answers: List[AskPersonAnswer] = Field(default_factory=_default_answers)
    fields: List[AskPersonField] = Field(default_factory=list)
    ask: AskPersonAsk = Field(default_factory=AskPersonAsk)
    wait: WaitChoice = DEFAULT_WAIT
    output_variable: Optional[str] = None
    stream_output: StreamOutput = "summary"


class WorkflowEdgeCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id: str
    workflow_id: str
    source_id: str = Field(..., alias="source")
    target_id: str = Field(..., alias="target")
    source_handle: Optional[str] = Field(None, alias="sourceHandle")
    target_handle: Optional[str] = Field(None, alias="targetHandle")


class WorkflowEdge(WorkflowEdgeCreate):
    pass


class WorkflowNodeCreate(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    workflow_id: str
    type: NodeType
    title: str = "Node"
    description: Optional[str] = None
    position: Position = Field(default_factory=Position)
    config: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("position", mode="before")
    @classmethod
    def parse_position(cls, v: Union[Dict[str, float], Position]) -> Position:
        if isinstance(v, dict):
            return Position(**v)
        return v


class WorkflowNode(WorkflowNodeCreate):
    pass


class WorkflowCreate(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str = "New Workflow"
    description: Optional[str] = None
    user: Optional[str] = None


class Workflow(WorkflowCreate):
    id: Optional[str] = None
    # Retry settings every agent and code node inherits unless it sets its own.
    retry_defaults: Optional[Dict[str, Any]] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WorkflowGraph(BaseModel):
    workflow: Workflow
    nodes: List[WorkflowNode] = Field(default_factory=list)
    edges: List[WorkflowEdge] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> "WorkflowGraph":
        """Keep embedded graphs as unambiguous as saved graphs before preflight or execution."""
        for kind, items in (("node", self.nodes), ("edge", self.edges)):
            seen: set[str] = set()
            for item in items:
                if item.id in seen:
                    raise ValueError(f"Duplicate {kind} id: {item.id}")
                seen.add(item.id)
        return self

    def get_node_by_id(self, node_id: str) -> Optional[WorkflowNode]:
        for node in self.nodes:
            if node.id == node_id:
                return node
        return None

    def get_start_node(self) -> Optional[WorkflowNode]:
        for node in self.nodes:
            if node.type == NodeType.START:
                return node
        return None

    def get_outgoing_edges(self, node_id: str) -> List[WorkflowEdge]:
        return [edge for edge in self.edges if edge.source_id == node_id]

    def get_body_nodes(self, loop_id: str) -> List[WorkflowNode]:
        """The nodes inside a loop's body."""
        return [node for node in self.nodes if parent_id_of(node.config) == loop_id]

    def get_body_entry(self, loop_id: str) -> Optional[WorkflowNode]:
        """The body node an item starts at: the one no other body node leads to.

        Returns:
            The entry node, or None when the body is empty or has no single entry.
        """
        body = [node for node in self.get_body_nodes(loop_id) if node.type != NodeType.NOTE]
        body_ids = {node.id for node in body}
        targets = {edge.target_id for edge in self.edges if edge.source_id in body_ids}
        entries = [node for node in body if node.id not in targets]
        return entries[0] if len(entries) == 1 else None

    def linear_step_count(self, count_end: bool = True) -> Optional[int]:
        """How many steps a run takes when the graph has one path.

        Follows the path the engine takes from the start node (the first
        outgoing edge of each node). Start and note nodes are not steps.

        Args:
            count_end: Whether the end node counts as a step.

        Returns:
            The step count, or None when the path meets a condition or an
            Ask a Person step (the count depends on the way out taken), loops,
            or there is no start.
        """
        node = self.get_start_node()
        if node is None:
            return None
        seen: set = set()
        count = 0
        while node is not None:
            if node.id in seen or node.type in (NodeType.CONDITION, NodeType.ASK_PERSON):
                return None
            seen.add(node.id)
            if node.type not in (NodeType.START, NodeType.NOTE) and (count_end or node.type != NodeType.END):
                count += 1
            if node.type == NodeType.END:
                break
            edges = self.get_outgoing_edges(node.id)
            node = self.get_node_by_id(edges[0].target_id) if edges else None
        return count or None


class _ErrorDetailLog(BaseModel):
    """A saved step or loop item that can carry its error's detail for the workflow's author.

    ``error`` is what any reader of the run gets. ``error_detail`` is set only
    when the step's prompt failed to render: the step, the prompt line and the
    error, as the builder's Preview showed them. ``error_prompt_id`` names the
    saved prompt the detail describes, when the step rendered one, so a reader
    also needs that prompt's text to get the detail. Each is left out of the
    saved JSON when there is none, so other steps keep their shape.
    """

    error: Optional[str] = None
    error_detail: Optional[str] = Field(default=None, exclude_if=lambda value: value is None)
    error_prompt_id: Optional[str] = Field(default=None, exclude_if=lambda value: value is None)


class LoopItemLog(_ErrorDetailLog):
    model_config = ConfigDict(extra="forbid")
    item_index: int
    status: ExecutionStatus
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    duration_ms: Optional[int] = None
    steps: List["NodeExecutionLog"] = Field(default_factory=list)


class NodeAttemptLog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt: int
    status: ExecutionStatus
    started_at: datetime
    completed_at: Optional[datetime] = None
    duration_ms: Optional[int] = None
    error: Optional[str] = None
    # The ``retry.on`` reason that covered a failed attempt; None when it was not retryable.
    reason: Optional[str] = None


class NodeExecutionLog(_ErrorDetailLog):
    model_config = ConfigDict(extra="forbid")
    node_id: str
    node_type: str
    status: ExecutionStatus
    started_at: datetime
    completed_at: Optional[datetime] = None
    duration_ms: Optional[int] = None
    # The node's state DELTA (keys it added or changed), not the full state:
    # point-in-time state is the merge of deltas up to this step. Runs
    # persisted before the rename carry this as ``state_snapshot``.
    state_delta: Dict[str, Any] = Field(default_factory=dict)
    # Compact per-node tool-call summary: [{tool_name, action_name, status}].
    tool_calls: List[Dict[str, Any]] = Field(default_factory=list)
    # A loop node's per-item runs, in item order.
    items: List[LoopItemLog] = Field(default_factory=list)
    # Each attempt of a node that was retried; empty when it ran once.
    attempts: List[NodeAttemptLog] = Field(default_factory=list)


LoopItemLog.model_rebuild()


class WorkflowRunCreate(BaseModel):
    workflow_id: str
    inputs: Dict[str, str] = Field(default_factory=dict)


class WorkflowRun(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: Optional[str] = None
    workflow_id: str
    user: Optional[str] = None
    status: ExecutionStatus = ExecutionStatus.PENDING
    inputs: Dict[str, str] = Field(default_factory=dict)
    outputs: Dict[str, Any] = Field(default_factory=dict)
    steps: List[NodeExecutionLog] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: Optional[datetime] = None
