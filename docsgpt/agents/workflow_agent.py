import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Generator, Iterable, List, Optional, Tuple

from docsgpt.agents.attachment_budget import _attachment_id
from docsgpt.agents.base import BaseAgent
from docsgpt.agents.workflows.limits import overlong_path
from docsgpt.guardrails.config import (
    DEFAULT_BLOCK_MESSAGE as GUARDRAIL_DEFAULT_MESSAGE,
)
from docsgpt.agents.workflows.schemas import (
    AskPersonNodeConfig,
    ExecutionStatus,
    NodeType,
    Workflow,
    WorkflowEdge,
    WorkflowGraph,
    WorkflowNode,
    WorkflowRun,
)
from docsgpt.agents.workflows.workflow_engine import WorkflowAskPersonError, WorkflowEngine, add_token_usage
from docsgpt.core.settings import settings
from docsgpt.events.publisher import publish_user_event
from docsgpt.logging import LogContext, log_activity
from docsgpt.sandbox.artifacts_capture import QuotaExceeded
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.workflow_edges import WorkflowEdgesRepository
from docsgpt.storage.db.repositories.workflow_nodes import WorkflowNodesRepository
from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository
from docsgpt.storage.db.repositories.workflows import WorkflowsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.workspaces.principal import is_principal_id

logger = logging.getLogger(__name__)

# Nodes a run passes through that are not steps of its progress.
_NOT_STEPS = frozenset({NodeType.START.value, NodeType.NOTE.value})

# Per-run cap on attachments staged as run-scoped artifacts; the remainder is
# dropped (the per-user artifact quota is only a best-effort soft cap).
_MAX_INPUT_DOCUMENTS = 25


class WorkflowAgent(BaseAgent):
    """A specialized agent that executes predefined workflows."""

    # Set per instance in ``__init__``; class defaults for agents built without it.
    _resume: Optional[Dict[str, Any]] = None
    _prior_steps: Any = ()
    _ask_index: Optional[int] = None
    _pg_workflow_id: Optional[str] = None
    show_prompt_detail: bool = False

    def __init__(
        self,
        *args,
        workflow_id: Optional[str] = None,
        workflow: Optional[Dict[str, Any]] = None,
        workflow_owner: Optional[str] = None,
        passthrough: Optional[Dict[str, Any]] = None,
        resume: Optional[Dict[str, Any]] = None,
        show_prompt_detail: bool = False,
        **kwargs,
    ):
        """Bind the agent to its workflow and run settings.

        Args:
            *args: Passed to ``BaseAgent``.
            workflow_id: The saved workflow to load, or the id a Preview run saves under.
            workflow: An embedded graph (the builder's canvas, or a resumed run's own graph).
            workflow_owner: Who owns the workflow row.
            passthrough: The request's passthrough values.
            resume: The ``waiting`` run to carry on from its Ask a Person step.
            show_prompt_detail: The run is the builder's Preview, as the stream
                processor decided (``StreamProcessor.builder_preview``). Ignored
                on a resume.
            **kwargs: Passed to ``BaseAgent``.
        """
        super().__init__(*args, **kwargs)
        # Set to carry a ``waiting`` run on from its Ask a Person step instead
        # of starting one (``person_requests.resume``): ``{run_id, run_user_id,
        # pg_workflow_id, checkpoint, prior_steps, handle, output}``.
        self._resume = resume if isinstance(resume, dict) else None
        # Handed to the engine of a new run only: a resume binds its graph as
        # an embedded one too, but whoever resumes it is not the graph's author.
        self.show_prompt_detail = show_prompt_detail is True and self._resume is None
        # The saved steps of a resumed run before its resume, the ask step's entry settled.
        self._prior_steps: List[Dict[str, Any]] = []
        # Where in them the ask step the run resumed from is.
        self._ask_index: Optional[int] = None
        # The run row's workflow id, once known.
        self._pg_workflow_id: Optional[str] = None
        self.workflow_id = workflow_id
        # The request's passthrough values, seeded as ``state.passthrough`` so
        # node prompts can read ``{{ passthrough.* }}``.
        self.passthrough = passthrough if isinstance(passthrough, dict) else None
        self.workflow_row: Optional[Dict[str, Any]] = None
        self.workflow_owner = workflow_owner
        self._workflow_data = workflow
        self._engine: Optional[WorkflowEngine] = None
        self._run_persisted = False
        # Set to a message when the input-document bridge fails fatally (quota), so
        # the run is finalized FAILED instead of running with missing documents.
        self._bridge_error: Optional[str] = None
        # Set by the engine when an agent node of a scheduled run reports it cannot do its step.
        self.cannot_complete: Optional[str] = None
        # Whose rights to a wiki the steps have, set by the headless runner; None: the person chatting's.
        self.wiki_user_id: Optional[str] = None
        # Why the run ended, kept on its result (``failed_reason``, ``error``): set when its agent moved
        # workspace before an Ask a Person step could ask anyone, as a move ends a waiting run.
        self._ended_reason: Optional[Dict[str, str]] = None

    @property
    def token_usage(self) -> Dict[str, int]:
        """The run's tokens: its own LLM's plus every agent node's."""
        total = {"prompt_tokens": 0, "generated_tokens": 0}
        add_token_usage(total, getattr(getattr(self, "llm", None), "token_usage", None))
        engine = getattr(self, "_engine", None)
        if engine is not None:
            add_token_usage(total, engine.node_token_usage)
        return total

    @log_activity()
    def gen(self, query: str, log_context: LogContext = None) -> Generator[Dict[str, str], None, None]:
        # This override skips BaseAgent.gen, so the input stage has to be run
        # here or a workflow agent would accept guardrail config in the builder
        # and silently enforce none of it.
        self.bind_guardrail_log_context(log_context)
        if self._resume is not None:
            # The run's input passed the input stage when it started.
            yield from self._gen_resumed(query)
            return
        query, decision = self.apply_input_guardrails(query)
        if decision is not None and decision.blocked:
            yield self._guardrail_block_event(
                decision, decision.block_message or GUARDRAIL_DEFAULT_MESSAGE
            )
            self.flush_guardrail_audit()
            return
        yield from self._gen_inner(query, log_context)

    def _gen_inner(self, query: str, log_context: LogContext) -> Generator[Dict[str, str], None, None]:
        graph = self._load_workflow_graph()
        if not graph:
            yield {"type": "error", "error": "Failed to load workflow configuration."}
            return
        # Refuse a known overrun before even the first preview step has side
        # effects. Existing saved runs and resumes count the path actually taken.
        if self._workflow_data:
            path = overlong_path(
                self._workflow_data.get("nodes", []), self._workflow_data.get("edges", []), embedded=True
            )
            if path:
                yield {"type": "error", "error": path.message(), "user_facing": True}
                return
        self._engine = WorkflowEngine(graph, self)
        self._engine.show_prompt_detail = self.show_prompt_detail

        # Two distinct identities: the workflow *owner* (A) owns the workflow
        # definition and is used to resolve the workflow row; the *runner* (B,
        # the caller) owns the run and its artifacts. They are the same user
        # except for a shared agent, where B != A. Owning run artifacts by the
        # runner means quota is charged to the uploader and the caller can read
        # the outputs of the run they triggered (authz is run.user_id == caller).
        workflow_owner_id = self._resolve_owner_id()
        run_user_id = self._resolve_run_user_id(workflow_owner_id)
        pg_workflow_id = self._precreate_workflow_run(workflow_owner_id, run_user_id, query)
        self._run_persisted = pg_workflow_id is not None
        self._pg_workflow_id = pg_workflow_id

        try:
            input_documents, dropped = self._bridge_attachments(run_user_id, persisted=self._run_persisted)
        except QuotaExceeded as exc:
            # The run's input documents exceed the uploader's artifact quota. Surface
            # a clean error and finalize the pre-created RUNNING row as FAILED rather
            # than executing nodes with silently-missing documents.
            self._bridge_error = str(exc)
            yield {
                "type": "error",
                "user_facing": True,
                "error": (
                    "This run's input documents exceed your artifact storage quota. "
                    "Delete some artifacts and try again."
                ),
            }
            self._finalize_workflow_run(workflow_owner_id, run_user_id, pg_workflow_id, query)
            return

        # Non-fatal: some attachments were dropped (oversize / unreadable). Emit a
        # ``notice`` -- NOT an ``error`` -- so the client surfaces which were dropped
        # without marking the turn failed or ending the stream (an ``error`` event is
        # terminal client-side and disables reconnect). The run then still executes
        # with the documents that did bridge.
        if dropped:
            yield {"type": "notice", "notice": " ".join(dropped)}

        self._engine.run_persisted = self._run_persisted
        interrupted = True
        try:
            yield from self._with_progress(
                self._engine.execute(self._initial_inputs(input_documents), query), run_user_id
            )
            interrupted = False
        finally:
            self._finalize_workflow_run(
                workflow_owner_id,
                run_user_id,
                pg_workflow_id,
                query,
                interrupted=interrupted,
            )

    def _gen_resumed(self, query: str) -> Generator[Dict[str, Any], None, None]:
        """Carry a ``waiting`` run on from its Ask a Person step (``self._resume``), then finalize it.

        The graph is the one the run started on (``checkpoint.graph``, bound
        as the embedded workflow); the run keeps its id, owner and saved steps.
        The ask step's saved entry becomes completed, with how long it waited
        and the answer as its state delta; the steps the resume makes are
        appended after it.

        Args:
            query: The run's input (``checkpoint.query``).

        Yields:
            The engine's events.
        """
        resume = self._resume
        checkpoint = resume["checkpoint"]
        workflow_owner_id = self._resolve_owner_id()
        run_user_id = resume["run_user_id"]
        pg_workflow_id = resume["pg_workflow_id"]
        graph = self._load_workflow_graph()
        if not graph:
            self._fail_unloadable_resume(run_user_id)
            yield {"type": "error", "error": "Failed to load workflow configuration."}
            return
        self._engine = WorkflowEngine(graph, self, workflow_run_id=resume["run_id"])
        self._engine.run_persisted = True
        self._run_persisted = True
        self._pg_workflow_id = pg_workflow_id
        try:
            with db_readonly() as conn:
                # The workflow row: node folders and sources check it as their holder.
                self._resolve_owned_workflow_pg_id(conn, workflow_owner_id)
        except Exception:
            logger.exception("Resuming workflow run %s: reading its workflow failed", resume["run_id"])
        self._prior_steps, self._ask_index = settle_ask_step(resume.get("prior_steps") or [], checkpoint["node_id"])
        events = self._engine.resume(
            checkpoint.get("state") or {},
            node_id=checkpoint["node_id"],
            handle=resume["handle"],
            output=resume["output"],
            output_variable=resume.get("output_variable"),
            step_count=int(checkpoint.get("step_count") or 0),
            step_offset=len(self._prior_steps),
            reload_documents=bool(checkpoint.get("documents_published")),
        )
        interrupted = True
        try:
            yield from self._with_progress(events, run_user_id)
            interrupted = False
        finally:
            self._finalize_workflow_run(
                workflow_owner_id, run_user_id, pg_workflow_id, query, interrupted=interrupted
            )

    def _fail_unloadable_resume(self, run_user_id: str) -> None:
        """End a resumed run whose saved graph no longer loads: ``failed``, ``resume_failed``; never raises.

        No engine exists to finalize it, so the row is written here, while it
        is still ``running`` (a sweep's verdict is kept). The ask step's entry
        fails with the same sentence and the state at the stop becomes the
        result.

        Args:
            run_user_id: The run's owner.
        """
        from docsgpt.person_requests.resume import RESUME_FAILED

        resume = self._resume or {}
        checkpoint = resume.get("checkpoint") or {}
        run_id = resume.get("run_id")
        sentence = "The run could not go on after the answer: its workflow could not be loaded."
        steps, _index = settle_ask_step(
            resume.get("prior_steps") or [], checkpoint.get("node_id"), status="failed", error=sentence
        )
        try:
            with db_session() as conn:
                WorkflowRunsRepository(conn).finalize(
                    str(run_id),
                    str(run_user_id),
                    ExecutionStatus.FAILED.value,
                    result={**(checkpoint.get("state") or {}), "error": sentence, "failed_reason": RESUME_FAILED},
                    steps=steps,
                    ended_at=datetime.now(timezone.utc),
                    only_running=True,
                )
        except Exception:
            logger.exception("Failing resumed workflow run %s, whose graph did not load, failed", run_id)

    def pause_for_person(
        self,
        *,
        node: WorkflowNode,
        step_count: int,
        config: AskPersonNodeConfig,
        title: str,
        message: str,
        fields: List[Dict[str, Any]],
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Stop the run at an Ask a Person step: save it ``waiting``, then make the request.

        Called by the engine (``WorkflowEngine._stop_to_ask``), outside any
        open transaction. The request's id is decided first and the run row
        saved with it (status, steps so far, state, a checkpoint naming the
        request), so an answer can only ever reach a waiting run, and nothing
        writes the row again after the request exists (a late write could
        point a later stop back at this request); then ``create_request``
        makes the request under that id and tells the people asked. When the
        request can't be made the run goes back to ``running`` and the step
        fails.

        Args:
            node: The Ask a Person node.
            step_count: Steps the run made, this one included.
            config: The step's settings.
            title: The step's title.
            message: The message, rendered.
            fields: The fields, their defaults rendered.

        Returns:
            ``(event, request)``: the ``person_request`` stream event, and the request row.

        Raises:
            WorkflowAskPersonError: The run could not be saved waiting, or nobody could be asked.
        """
        engine = self._engine
        run_id = engine.workflow_run_id
        owner_id = self._resolve_owner_id()
        resumed = self._resume.get("checkpoint") if self._resume else None
        run_user_id = self._resume["run_user_id"] if self._resume else self._resolve_run_user_id(owner_id)
        if not owner_id or not run_user_id or not self._pg_workflow_id:
            raise WorkflowAskPersonError(
                f'"{title}" waits for a person, which needs the workflow saved: save it, then run it again.'
            )
        request_id = str(uuid.uuid4())
        checkpoint = self._checkpoint(node, step_count, owner_id, run_user_id, resumed, request_id)
        steps = self._steps_json()
        try:
            with db_session() as conn:
                saved = WorkflowRunsRepository(conn).mark_waiting(
                    run_id,
                    str(run_user_id),
                    steps=steps,
                    result=checkpoint["state"],
                    progress=self._waiting_progress(node, steps),
                    checkpoint=checkpoint,
                )
        except Exception as exc:
            logger.exception("Saving workflow run %s as waiting failed", run_id)
            raise WorkflowAskPersonError(f'"{title}" could not stop the run to wait for an answer.') from exc
        if not saved:
            raise WorkflowAskPersonError(f'"{title}" could not stop the run: the run is no longer running.')
        from docsgpt.person_requests.service import RequestOwnerMoved, create_request

        try:
            request = create_request(
                kind="step",
                owner_id=owner_id,
                title=title,
                message=message,
                answers=config.answers,
                ask=config.ask,
                wait=config.wait,
                trigger=checkpoint["trigger"],
                starter_id=checkpoint["starter_id"],
                fields=fields,
                workflow_run_id=run_id,
                node_id=node.id,
                conversation_id=checkpoint["conversation_id"],
                agent_id=checkpoint["agent_id"],
                request_id=request_id,
            )
        except Exception as exc:
            moved = isinstance(exc, RequestOwnerMoved)
            if moved:
                logger.info("The agent of workflow run %s moved workspace; the run ends at its step", run_id)
            else:
                logger.exception("Making the request of workflow run %s failed", run_id)
            try:
                with db_session() as conn:
                    WorkflowRunsRepository(conn).release_waiting(run_id)
            except Exception:
                logger.exception("Releasing workflow run %s from waiting failed", run_id)
            if moved:
                from docsgpt.person_requests.resume import AGENT_MOVED_BEFORE_ASKING, REQUEST_CANCELLED

                self._ended_reason = {"failed_reason": REQUEST_CANCELLED, "error": AGENT_MOVED_BEFORE_ASKING}
                raise WorkflowAskPersonError(AGENT_MOVED_BEFORE_ASKING) from exc
            raise WorkflowAskPersonError(f'"{title}" could not ask anyone, so the run stopped here.') from exc
        from docsgpt.person_requests.chat import request_event

        return request_event(request, trigger=checkpoint["trigger"], starter_id=checkpoint["starter_id"]), request

    def _checkpoint(
        self,
        node: WorkflowNode,
        step_count: int,
        owner_id: str,
        run_user_id: str,
        resumed: Optional[Dict[str, Any]],
        request_id: str,
    ) -> Dict[str, Any]:
        """The run's ``RunCheckpoint`` at a stop: what a resume rebuilds the run from.

        ``request_id`` is the request this stop makes, decided before it is made.

        A resumed run that stops again keeps what was fixed when it started
        (trigger, starter, payer, caller rules, graph); only where it stopped,
        its state and its step count change, and a chat run's message is now
        the one the resume wrote.
        """
        engine = self._engine
        now = datetime.now(timezone.utc).isoformat()
        per_stop: Dict[str, Any] = {
            "version": 1,
            "node_id": node.id,
            "request_id": request_id,
            "state": self._serialize_state(engine.snapshot_state()),
            # The state's ``documents`` is the engine's list without its text: a resume reads them again.
            "documents_published": engine.documents_published(),
            "step_count": int(step_count),
            "paused_at": now,
        }
        if resumed:
            checkpoint = {k: v for k, v in resumed.items() if k != "resumed_at"}
            checkpoint.update(per_stop)
            if checkpoint.get("trigger") == "app" and getattr(self, "started_by", None):
                checkpoint["message_id"] = str(self.started_by)
            return checkpoint
        from docsgpt.quotas.payer import current_run_billing

        billing = current_run_billing()
        trigger = self._run_trigger(billing)
        started_by = getattr(self, "started_by", None)
        executor = getattr(self, "tool_executor", None)
        agent_id = getattr(self, "agent_id", None)
        payer = getattr(billing, "payer", None)
        if trigger == "app":
            starter = payer or run_user_id
        elif trigger == "schedule":
            starter = payer
        else:
            starter = None
        return {
            **per_stop,
            "payer": payer,
            "run_kind": getattr(billing, "kind", None),
            "team_id": getattr(billing, "team_id", None),
            "trigger": trigger,
            "starter_id": starter if starter and not is_principal_id(starter) else None,
            "run_user_id": str(run_user_id),
            "workflow_owner_id": owner_id,
            "workflow_id": self._pg_workflow_id,
            "agent_id": str(agent_id) if agent_id and looks_like_uuid(str(agent_id)) else None,
            "conversation_id": (
                str(self.conversation_id) if trigger == "app" and getattr(self, "conversation_id", None) else None
            ),
            "message_id": str(started_by) if trigger == "app" and started_by else None,
            "schedule_run_id": str(started_by) if trigger == "schedule" and started_by else None,
            "schedule_id": self._schedule_of(started_by) if trigger == "schedule" else None,
            "webhook_task_id": str(started_by) if trigger == "webhook" and started_by else None,
            "query": engine.state.get("query"),
            "passthrough": self.passthrough,
            "model_id": getattr(self, "model_id", None),
            # Preview can use an editor's run model while pinned steps use the graph owner's.
            "model_user_id": getattr(self, "model_user_id", None),
            # The zone the run's steps read ``system.local_*`` in, so the rest reads the same one.
            "timezone": self.local_timezone,
            "caller": {
                "external_caller": getattr(executor, "external_caller", False) is True,
                "public_link_caller": getattr(executor, "public_link_caller", False) is True,
                "tool_allowlist": sorted(str(t) for t in (getattr(executor, "tool_allowlist", None) or ())),
            },
            "graph": graph_snapshot(engine.graph),
        }

    def _run_trigger(self, billing: Any) -> str:
        """What started the run, as ``person_requests.trigger`` names it.

        A schedule or a webhook by the endpoint; an agent key, widget, public
        link or ``/v1`` call (outside traffic) is ``api``; anything else is a
        person in the app (a chat, the builder's Preview, a continuation).
        """
        endpoint = getattr(self, "endpoint", None)
        if endpoint in ("schedule", "webhook"):
            return endpoint
        executor = getattr(self, "tool_executor", None)
        if (
            getattr(executor, "external_caller", False) is True
            or getattr(executor, "public_link_caller", False) is True
        ):
            return "api"
        if getattr(billing, "kind", None) == "published":
            return "api"
        return "app"

    @staticmethod
    def _schedule_of(schedule_run_id: Optional[str]) -> Optional[str]:
        """The schedule a scheduled run's ``schedule_runs`` row belongs to, or None."""
        if not schedule_run_id or not looks_like_uuid(str(schedule_run_id)):
            return None
        try:
            from docsgpt.storage.db.repositories.schedule_runs import ScheduleRunsRepository

            with db_readonly() as conn:
                row = ScheduleRunsRepository(conn).get_internal(str(schedule_run_id))
        except Exception:
            logger.exception("Reading schedule run %s failed", schedule_run_id)
            return None
        return str(row["schedule_id"]) if row and row.get("schedule_id") else None

    def _waiting_progress(self, node: WorkflowNode, steps: List[Dict[str, Any]]) -> Dict[str, Any]:
        """The run's ``progress`` while it waits: the ask step is the current one.

        Args:
            node: The Ask a Person node the run stopped at.
            steps: The run's steps as saved (``_steps_json``).

        Returns:
            The ``progress`` value.
        """
        done = sum(
            1
            for step in steps
            if step.get("status") == ExecutionStatus.COMPLETED.value and step.get("node_type") not in _NOT_STEPS
        )
        return {
            "done": done,
            "total": None,
            "current": {
                "node_id": node.id,
                "title": node.title,
                "type": node.type.value,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "waiting": True,
            },
        }

    def _initial_inputs(self, input_documents: Any) -> Dict[str, Any]:
        """The run's starting state: its documents, plus the request's passthrough values."""
        inputs: Dict[str, Any] = {"input_documents": input_documents}
        if self.passthrough:
            inputs["passthrough"] = dict(self.passthrough)
        return inputs

    def _with_progress(
        self, events: Iterable[Dict[str, Any]], run_user_id: Optional[str]
    ) -> Generator[Dict[str, Any], None, None]:
        """Pass the engine's events through, recording each step as it starts.

        A step's start is written to the run row (``progress``) and sent to
        the person who started the run as ``workflow.run.step``, so Activity
        can say which step a run is on. Only a run with a row records
        progress; a failed write never touches the run.

        Args:
            events: The engine's event stream.
            run_user_id: The run's owner.

        Yields:
            Every event, unchanged.
        """
        record = self._run_persisted and bool(run_user_id) and self._engine is not None
        # A resumed run counts on from the steps it made before its pause; its total depends on the answer.
        # The ask step it waited at is counted when the engine reports it completed, not here.
        total = self._engine.graph.linear_step_count() if record and not self._prior_steps else None
        done = sum(
            1
            for index, step in enumerate(self._prior_steps)
            if index != self._ask_index
            and step.get("status") == ExecutionStatus.COMPLETED.value
            and step.get("node_type") not in _NOT_STEPS
        )
        try:
            for event in events:
                # A loop item's own steps are progress within the loop's step.
                if (
                    record
                    and event.get("type") == "workflow_step"
                    and event.get("node_type") not in _NOT_STEPS
                    and not event.get("parent_node_id")
                ):
                    if event.get("status") == "running":
                        self._record_progress(
                            str(run_user_id),
                            {
                                "done": done,
                                "total": total,
                                "current": {
                                    "node_id": event.get("node_id"),
                                    "title": event.get("node_title"),
                                    "type": event.get("node_type"),
                                    "started_at": datetime.now(timezone.utc).isoformat(),
                                    # Set when the step is being retried.
                                    **({"attempt": event["attempt"]} if event.get("attempt") else {}),
                                },
                            },
                        )
                    elif event.get("status") == "completed":
                        done += 1
                yield event
        finally:
            # Closing the stream mid-run must reach the engine's own cleanup.
            close = getattr(events, "close", None)
            if close is not None:
                close()

    def _record_progress(self, run_user_id: str, progress: Dict[str, Any]) -> None:
        """Store a run's progress and tell its owner; best-effort.

        Args:
            run_user_id: The run's owner.
            progress: ``{done, total, current}``.
        """
        run_id = self._engine.workflow_run_id
        try:
            with db_session() as conn:
                if not WorkflowRunsRepository(conn).set_progress(run_id, run_user_id, progress):
                    return
        except Exception:
            logger.exception("Recording progress of workflow run %s failed", run_id)
            return
        publish_user_event(
            run_user_id,
            "workflow.run.step",
            {"workflow_run_id": run_id, "workflow_id": self.workflow_id, "progress": progress},
        )

    def _load_workflow_graph(self) -> Optional[WorkflowGraph]:
        if self._workflow_data:
            return self._parse_embedded_workflow()
        if self.workflow_id:
            return self._load_from_database()
        return None

    def _parse_embedded_workflow(self) -> Optional[WorkflowGraph]:
        try:
            nodes_data = self._workflow_data.get("nodes", [])
            edges_data = self._workflow_data.get("edges", [])

            retry_defaults = self._workflow_data.get("retry_defaults")
            workflow = Workflow(
                name=self._workflow_data.get("name", "Embedded Workflow"),
                description=self._workflow_data.get("description"),
                retry_defaults=retry_defaults if isinstance(retry_defaults, dict) else None,
            )

            nodes = []
            for n in nodes_data:
                node_config = n.get("data", {})
                nodes.append(
                    WorkflowNode(
                        id=n["id"],
                        workflow_id=self.workflow_id or "embedded",
                        type=n["type"],
                        title=n.get("title", "Node"),
                        description=n.get("description"),
                        position=n.get("position", {"x": 0, "y": 0}),
                        config=node_config,
                    )
                )
            edges = []
            for e in edges_data:
                edges.append(
                    WorkflowEdge(
                        id=e["id"],
                        workflow_id=self.workflow_id or "embedded",
                        source=e.get("source") or e.get("source_id"),
                        target=e.get("target") or e.get("target_id"),
                        sourceHandle=e.get("sourceHandle") or e.get("source_handle"),
                        targetHandle=e.get("targetHandle") or e.get("target_handle"),
                    )
                )
            return WorkflowGraph(workflow=workflow, nodes=nodes, edges=edges)
        except Exception as e:
            logger.error(f"Invalid embedded workflow: {e}")
            return None

    def _load_from_database(self) -> Optional[WorkflowGraph]:
        try:
            if not self.workflow_id:
                logger.error("Missing workflow ID for load")
                return None
            owner_id = self.workflow_owner
            if not owner_id and isinstance(self.decoded_token, dict):
                owner_id = self.decoded_token.get("sub")
            if not owner_id:
                logger.error(f"Workflow owner not available for workflow load: {self.workflow_id}")
                return None

            with db_readonly() as conn:
                wf_repo = WorkflowsRepository(conn)
                if looks_like_uuid(self.workflow_id):
                    workflow_row = wf_repo.get(self.workflow_id, owner_id)
                else:
                    workflow_row = wf_repo.get_by_legacy_id(self.workflow_id, owner_id)
                if workflow_row is None:
                    logger.error(f"Workflow {self.workflow_id} not found or inaccessible for user {owner_id}")
                    return None
                # Node tools/sources the owner can't use resolve through its
                # ``resource_sponsors`` (see WorkflowEngine).
                self.workflow_row = workflow_row
                pg_workflow_id = str(workflow_row["id"])
                graph_version = workflow_row.get("current_graph_version", 1)
                try:
                    graph_version = int(graph_version)
                    if graph_version <= 0:
                        graph_version = 1
                except (ValueError, TypeError):
                    graph_version = 1

                node_rows = WorkflowNodesRepository(conn).find_by_version(
                    pg_workflow_id,
                    graph_version,
                )
                edge_rows = WorkflowEdgesRepository(conn).find_by_version(
                    pg_workflow_id,
                    graph_version,
                )

            workflow = Workflow(
                name=workflow_row.get("name"),
                description=workflow_row.get("description"),
                retry_defaults=workflow_row.get("retry_defaults"),
            )
            nodes = [
                WorkflowNode(
                    id=n["node_id"],
                    workflow_id=pg_workflow_id,
                    type=n["node_type"],
                    title=n.get("title") or "Node",
                    description=n.get("description"),
                    position=n.get("position") or {"x": 0, "y": 0},
                    config=n.get("config") or {},
                )
                for n in node_rows
            ]
            edges = [
                WorkflowEdge(
                    id=e["edge_id"],
                    workflow_id=pg_workflow_id,
                    source=e.get("source_id"),
                    target=e.get("target_id"),
                    sourceHandle=e.get("source_handle"),
                    targetHandle=e.get("target_handle"),
                )
                for e in edge_rows
            ]

            return WorkflowGraph(workflow=workflow, nodes=nodes, edges=edges)
        except Exception as e:
            logger.error(f"Failed to load workflow from database: {e}")
            return None

    def _resolve_owner_id(self) -> Optional[str]:
        """Resolve the workflow *owner* (used to resolve the owned workflow row)."""
        owner_id = self.workflow_owner
        if not owner_id and isinstance(self.decoded_token, dict):
            owner_id = self.decoded_token.get("sub")
        return owner_id

    def _resolve_run_user_id(self, workflow_owner_id: Optional[str]) -> Optional[str]:
        """Resolve the *runner* (caller) who owns the run and its artifacts.

        Equals the owner for a user running their own workflow (and for external
        API-key calls, where the key owner is the caller); for a shared agent it
        is the calling user, so their uploads/outputs are owned by and readable
        to them rather than silently accruing under the agent owner's account.
        """
        return getattr(self, "initial_user_id", None) or getattr(self, "user", None) or workflow_owner_id

    def _resolve_owned_workflow_pg_id(self, conn: Any, owner_id: Optional[str]) -> Optional[str]:
        """Return the owned workflow's PG id, or None for an unowned/draft id.

        An embedded (Preview) graph has no row loaded yet, so the saved row found
        here becomes ``workflow_row``: node folders and sources check it as their holder.

        Args:
            conn: Open database connection.
            owner_id: The workflow's owner.

        Returns:
            The workflow's id, or None when ``owner_id`` owns no such workflow.
        """
        if not self.workflow_id or not owner_id:
            return None
        wf_repo = WorkflowsRepository(conn)
        if looks_like_uuid(self.workflow_id):
            workflow_row = wf_repo.get(self.workflow_id, owner_id)
        else:
            workflow_row = wf_repo.get_by_legacy_id(self.workflow_id, owner_id)
        if workflow_row is None:
            return None
        if getattr(self, "workflow_row", None) is None:
            self.workflow_row = workflow_row
        return str(workflow_row["id"])

    def _precreate_workflow_run(
        self,
        workflow_owner_id: Optional[str],
        run_user_id: Optional[str],
        query: str,
    ) -> Optional[str]:
        """Insert the run row up front so run-scoped artifacts are authz-reachable mid-run.

        The workflow row is resolved against its *owner*; the run is owned by the
        *runner* so artifact access (``run.user_id == caller``) tracks the caller.
        """
        if not self._engine or not self.workflow_id or not workflow_owner_id or not run_user_id:
            return None
        try:
            with db_session() as conn:
                pg_workflow_id = self._resolve_owned_workflow_pg_id(conn, workflow_owner_id)
                if pg_workflow_id is None:
                    return None
                WorkflowRunsRepository(conn).create(
                    pg_workflow_id,
                    run_user_id,
                    ExecutionStatus.RUNNING.value,
                    run_id=self._engine.workflow_run_id,
                    inputs=self._run_inputs(query),
                    started_at=datetime.now(timezone.utc),
                )
            return pg_workflow_id
        except Exception as e:
            logger.error(f"Failed to pre-create workflow run: {e}")
            return None

    def _run_inputs(self, query: str) -> Dict[str, Any]:
        """The run row's ``inputs``: the query and, when known, what started the run.

        Args:
            query: The run's input.

        Returns:
            ``{"query": ...}``, plus ``started_by`` (see ``BaseAgent``) and
            ``agent_id`` (the agent that ran it; several can share a
            workflow) when set.
        """
        inputs: Dict[str, Any] = {"query": query}
        started_by = getattr(self, "started_by", None)
        if started_by:
            inputs["started_by"] = str(started_by)
        agent_id = getattr(self, "agent_id", None)
        if agent_id:
            inputs["agent_id"] = str(agent_id)
        return inputs

    def _bridge_attachments(
        self, run_user_id: Optional[str], *, persisted: bool
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Stage uploaded attachments as run-scoped artifacts the nodes can read.

        Bytes are read server-side from each attachment's ``upload_path`` (bounded
        by ``ARTIFACT_MAX_BYTES``, handle always closed) and re-persisted through
        ``persist_new_artifact`` (size/sha256/storage key all derived server-side);
        only the resulting references enter the run state. Artifacts are owned by
        the *runner* (the uploader), not the workflow owner.

        Returns the bridged references and a list of user-facing notices for
        attachments that were dropped (withheld by an attachment control /
        oversize / unreadable / unstorable).
        ``QuotaExceeded`` is NOT swallowed: it propagates to the caller so the run
        fails cleanly instead of running with silently-missing documents.
        """
        if not self._engine or not self.attachments or not run_user_id:
            return [], []
        # Without a persisted run row the artifacts would be orphaned (no authz
        # parent), so skip the bridge for unowned/draft ids.
        if not persisted:
            return [], []
        from docsgpt.sandbox.artifacts_capture import persist_new_artifact
        from docsgpt.storage.db.repositories.artifacts import RUN_INPUT_SOURCE
        from docsgpt.storage.storage_creator import StorageCreator

        storage = StorageCreator.get_storage()
        max_bytes = int(settings.ARTIFACT_MAX_BYTES or 0)
        dropped: List[str] = []
        if len(self.attachments) > _MAX_INPUT_DOCUMENTS:
            over = len(self.attachments) - _MAX_INPUT_DOCUMENTS
            logger.warning(
                "Workflow run input documents exceed cap (%d); dropping %d attachment(s)",
                _MAX_INPUT_DOCUMENTS,
                over,
            )
            dropped.append(
                f"Only the first {_MAX_INPUT_DOCUMENTS} input document(s) were used; "
                f"{over} additional attachment(s) were dropped."
            )
        # Before any step has a file: a step may send its bytes, which no control reads.
        blocked = self._withheld_attachment_ids(self.attachments) or ()
        withheld = self._withheld_family(blocked, self.attachments, [])
        refs: List[Dict[str, Any]] = []
        for attachment in self.attachments[:_MAX_INPUT_DOCUMENTS]:
            upload_path = attachment.get("upload_path") or attachment.get("path")
            if not upload_path:
                continue
            filename = attachment.get("filename") or "attachment"
            if _attachment_id(attachment) in withheld:
                dropped.append(f'Document "{filename}" was withheld by a content policy.')
                continue
            mime_type = attachment.get("mime_type") or "application/octet-stream"
            # Reject oversize attachments via the authoritative ``size`` column
            # BEFORE buffering the bytes into worker memory (a memory-DoS guard);
            # the bounded read below backstops a missing/lying ``size``.
            declared_size = attachment.get("size")
            if max_bytes and isinstance(declared_size, (int, float)) and declared_size > max_bytes:
                dropped.append(f'Document "{filename}" exceeds the artifact size limit and was skipped.')
                continue
            data = self._read_attachment_bytes(storage, upload_path, max_bytes)
            if data is None:
                dropped.append(f'Document "{filename}" could not be read and was skipped.')
                continue
            if max_bytes and len(data) > max_bytes:
                dropped.append(f'Document "{filename}" exceeds the artifact size limit and was skipped.')
                continue
            # QuotaExceeded propagates (fatal); persist_new_artifact returns None on
            # any other error, which we report as a per-attachment drop.
            ref = persist_new_artifact(
                user_id=run_user_id,
                kind="file",
                data=data,
                filename=filename,
                mime_type=mime_type,
                title=filename,
                workflow_run_id=self._engine.workflow_run_id,
                produced_by={"source": RUN_INPUT_SOURCE},
            )
            if ref is None:
                dropped.append(f'Document "{filename}" could not be stored and was skipped.')
                continue
            refs.append(
                {
                    "artifact_id": ref["artifact_id"],
                    "ref": ref.get("ref"),
                    "filename": ref["filename"],
                    "mime_type": ref["mime_type"],
                }
            )
            self._record_preextracted_text(ref["artifact_id"], attachment)
        return refs, dropped

    def _record_preextracted_text(self, artifact_id: str, attachment: Dict[str, Any]) -> None:
        """Stage an attachment's upload-time text on the engine so nodes skip re-parsing it."""
        if self._engine is None:
            return
        text = self._usable_attachment_text(attachment)
        if text:
            self._engine.preextracted_text[str(artifact_id)] = text

    @staticmethod
    def _usable_attachment_text(attachment: Dict[str, Any]) -> Optional[str]:
        """Return an attachment's stored text when it is safe to reuse verbatim, else None.

        The attachment was already parsed (and possibly OCR'd) by ``store_attachment``;
        reusing that text is what keeps a scanned document from being OCR'd once per
        node. Reuse requires the stored text to be the WHOLE document: a truncated row
        was cut head-first at ``ATTACHMENT_MAX_TOKENS`` and would silently lose the tail
        that the workflow's own head+tail bounding keeps, so it falls back to a parse.
        A row with no ``extraction`` metadata at all (legacy, pre-dating that field) is
        trusted when its ``content`` is non-empty: nothing records otherwise, and the
        non-workflow chat path already feeds that same text to the model.
        """
        content = attachment.get("content")
        if not isinstance(content, str) or not content.strip():
            return None
        metadata = attachment.get("metadata")
        extraction = metadata.get("extraction") if isinstance(metadata, dict) else None
        if extraction is None:
            return content
        if not isinstance(extraction, dict):
            return None
        if extraction.get("status") != "ok" or extraction.get("truncated"):
            return None
        return content

    @staticmethod
    def _read_attachment_bytes(storage: Any, upload_path: str, max_bytes: int) -> Optional[bytes]:
        """Read an attachment with a bounded read and a guaranteed handle close; None on failure."""
        try:
            file_obj = storage.get_file(upload_path)
        except Exception as exc:
            logger.error("Failed to open attachment for workflow run: %s", type(exc).__name__)
            return None
        try:
            return file_obj.read(max_bytes + 1) if max_bytes else file_obj.read()
        except Exception as exc:
            logger.error("Failed to read attachment for workflow run: %s", type(exc).__name__)
            return None
        finally:
            close = getattr(file_obj, "close", None)
            if callable(close):
                close()

    def _finalize_workflow_run(
        self,
        workflow_owner_id: Optional[str],
        run_user_id: Optional[str],
        pg_workflow_id: Optional[str],
        query: str,
        interrupted: bool = False,
    ) -> None:
        """Write the run's terminal status/result; upsert the row if pre-creation was skipped.

        The run is owned by the *runner* (so it stays readable to the caller and
        matches the pre-created row); the workflow row is resolved by its *owner*.
        When ``interrupted`` is set (client disconnect / mid-run error), the run is
        recorded as FAILED regardless of the per-node log, so a partial run is never
        left looking complete.
        """
        if not self._engine:
            return
        if isinstance(getattr(self._engine, "paused", None), dict):
            # Saved ``waiting`` when it stopped (``pause_for_person``); a resume may
            # own the row already. A client leaving after the pause fails nothing.
            return
        try:
            status = ExecutionStatus.FAILED if interrupted else self._determine_run_status()
            run = WorkflowRun(
                workflow_id=self.workflow_id or "unknown",
                user=run_user_id,
                status=status,
                inputs=self._run_inputs(query),
                outputs={
                    **self._serialize_state(self._engine.snapshot_state()),
                    **(getattr(self, "_ended_reason", None) or {}),
                },
                steps=self._engine.get_execution_summary(),
                created_at=datetime.now(timezone.utc),
                completed_at=datetime.now(timezone.utc),
            )
            steps_json = self._steps_json(run.steps)

            if not self.workflow_id or not workflow_owner_id or not run_user_id:
                return
            with db_session() as conn:
                if pg_workflow_id is None:
                    pg_workflow_id = self._resolve_owned_workflow_pg_id(conn, workflow_owner_id)
                    if pg_workflow_id is None:
                        return
                runs_repo = WorkflowRunsRepository(conn)
                updated = False
                if self._run_persisted:
                    updated = runs_repo.finalize(
                        self._engine.workflow_run_id,
                        run_user_id,
                        run.status.value,
                        result=run.outputs,
                        steps=steps_json,
                        ended_at=run.completed_at,
                        # A resumed run a sweep already ended keeps that verdict.
                        only_running=self._resume is not None,
                    )
                    if not updated and self._resume is not None:
                        logger.warning(
                            "Resumed workflow run %s was ended meanwhile; its outcome is not written",
                            self._engine.workflow_run_id,
                        )
                        return
                    if not updated:
                        logger.warning(
                            "Workflow run %s finalize matched no row; "
                            "recovering via insert so terminal data is not lost",
                            self._engine.workflow_run_id,
                        )
                if not self._run_persisted or not updated:
                    runs_repo.create(
                        pg_workflow_id,
                        run_user_id,
                        run.status.value,
                        run_id=self._engine.workflow_run_id,
                        inputs=run.inputs,
                        result=run.outputs,
                        steps=steps_json,
                        started_at=run.created_at,
                        ended_at=run.completed_at,
                    )
        except Exception as e:
            logger.error(f"Failed to save workflow run: {e}")

    def _steps_json(self, steps: Optional[List[Any]] = None) -> List[Dict[str, Any]]:
        """The run's saved steps: a resumed run's steps from before the resume, then the engine's.

        Args:
            steps: The engine's steps as ``NodeExecutionLog``; read from the engine when None.

        Returns:
            The steps as JSON.
        """
        if steps is None:
            steps = self._engine.get_execution_summary() if self._engine is not None else []
        if self._ask_index is not None and self._engine is not None and self._prior_steps:
            # The answer joins the ask step's state delta (what the step changed before the stop stays), so
            # the steps alone still rebuild the state.
            ask = self._prior_steps[self._ask_index]
            ask["state_delta"] = {
                **(ask.get("state_delta") or {}),
                **self._serialize_state(self._engine.resumed_state_delta),
            }
        return list(self._prior_steps) + [step.model_dump(mode="json") for step in steps]

    def _determine_run_status(self) -> ExecutionStatus:
        # A fatal input-document bridge failure (quota) means the engine never ran;
        # the run is FAILED even though there is no per-node failure log entry.
        if self._bridge_error is not None:
            return ExecutionStatus.FAILED
        if not self._engine:
            return ExecutionStatus.COMPLETED
        # A run cut off by the step cap has no failed node log, only this flag
        # (a resumed run cut off at once has no new log at all).
        if self._engine.step_limit_reached is True:
            return ExecutionStatus.FAILED
        if not self._engine.execution_log:
            return ExecutionStatus.COMPLETED
        for log in self._engine.execution_log:
            if log.get("status") == ExecutionStatus.FAILED.value:
                return ExecutionStatus.FAILED
        return ExecutionStatus.COMPLETED

    def _serialize_state(self, state: Dict[str, Any]) -> Dict[str, Any]:
        return serialize_state(state)

    def _serialize_state_value(self, value: Any) -> Any:
        return _json_value(value)


def settle_ask_step(
    steps: List[Dict[str, Any]],
    node_id: str,
    *,
    status: str = ExecutionStatus.COMPLETED.value,
    error: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Tuple[List[Dict[str, Any]], Optional[int]]:
    """A waiting run's saved steps with its Ask a Person step's entry settled.

    The entry the run stopped at (the last ``waiting`` one of ``node_id``)
    becomes ``completed`` (the run goes on) or ``failed`` (it ends there),
    with ``completed_at`` and ``duration_ms``: how long the run waited.

    Args:
        steps: The run row's ``steps``.
        node_id: The Ask a Person node.
        status: ``completed`` or ``failed``.
        error: The sentence a ``failed`` entry carries.
        now: When it was settled; now when None.

    Returns:
        ``(steps, index)``: a copy of the steps, and where the entry is (None when none waits).
    """
    settled = [dict(step) for step in steps if isinstance(step, dict)]
    moment = now or datetime.now(timezone.utc)
    for index in range(len(settled) - 1, -1, -1):
        step = settled[index]
        if step.get("node_id") != node_id or step.get("status") != ExecutionStatus.WAITING.value:
            continue
        step["status"] = status
        step["completed_at"] = moment.isoformat()
        try:
            started = datetime.fromisoformat(str(step.get("started_at")))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            step["duration_ms"] = max(0, int((moment - started).total_seconds() * 1000))
        except (TypeError, ValueError):
            step["duration_ms"] = None
        if error is not None:
            step["error"] = error
        return settled, index
    return settled, None


def graph_snapshot(graph: WorkflowGraph) -> Dict[str, Any]:
    """A graph in the embedded shape ``WorkflowAgent(workflow=...)`` reads back (``checkpoint.graph``).

    Args:
        graph: The graph a run walks.

    Returns:
        ``{name, description, retry_defaults, nodes: [{id, type, title, description, position, data}],
        edges: [{id, source, target, sourceHandle, targetHandle}]}``.
    """
    workflow = graph.workflow
    return {
        "name": workflow.name,
        "description": workflow.description,
        "retry_defaults": workflow.retry_defaults,
        "nodes": [
            {
                "id": node.id,
                "type": node.type.value,
                "title": node.title,
                "description": node.description,
                "position": node.position.model_dump(),
                "data": node.config,
            }
            for node in graph.nodes
        ],
        "edges": [
            {
                "id": edge.id,
                "source": edge.source_id,
                "target": edge.target_id,
                "sourceHandle": edge.source_handle,
                "targetHandle": edge.target_handle,
            }
            for edge in graph.edges
        ],
    }


def serialize_state(state: Dict[str, Any]) -> Dict[str, Any]:
    """A run's state as JSON, the way its ``result`` and ``checkpoint.state`` keep it."""
    return {key: _json_value(value) for key, value in state.items()}


def _json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(dict_key): _json_value(dict_value) for dict_key, dict_value in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    return str(value)
