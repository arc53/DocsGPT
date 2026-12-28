"""The periodic tasks beat sends: Celery's ``beat_schedule`` setting, read by ``docsgpt/celeryconfig.py``.

The schedule is configuration, so every process that builds the app from that module has it. An
``on_after_configure`` handler calling ``add_periodic_task`` only reaches the app object of the process
that imported the handler. Where multiprocessing starts children with ``spawn`` (macOS since billiard
4.3), the beat embedded in a worker (``-B``) gets an app rebuilt from its configuration alone, and with
the schedule registered by a handler it had nothing to send.

Entries name their task by its registered name. This module is imported while the app configures
itself, which can be in the middle of importing the task modules, so it must not import them.
"""

from datetime import timedelta
from typing import Any

from docsgpt.core.settings import settings
from docsgpt.parser.sync_schedule import TICK_SECONDS as SYNC_TICK_SECONDS  # standard library only

_TASKS = "docsgpt.api.user.tasks."
_ANALYTICS_TASKS = "docsgpt.analytics.tasks."

#: How often the person-request expiry sweep runs.
PERSON_REQUEST_SWEEP_SECONDS = 60
#: How often memory updates left behind are queued again.
MEMORY_SWEEP_SECONDS = 60
#: How often the stamp pass takes its next few sources (``stamp-documents``).
STAMP_TICK_SECONDS = 600
#: How often the keyword index backfill takes its next few sources (``index-lexical``).
LEXICAL_TICK_SECONDS = 900


def _entry(task: str, every: timedelta, *args: Any, **options: Any) -> dict[str, Any]:
    """One ``beat_schedule`` entry.

    Args:
        task: The registered name of the task to send.
        every: The interval between two sends.
        *args: Positional arguments of the task.
        **options: ``apply_async`` options, such as ``expires``.

    Returns:
        The entry, with the keys ``add_periodic_task`` stores.
    """
    return {"schedule": every, "task": task, "args": args, "kwargs": {}, "options": options}


def beat_schedule() -> dict[str, dict[str, Any]]:
    """Build the schedule from the current settings.

    Every entry is keyed by a stable name: RedBeat stores an entry under its key, and cannot update one in
    place once the key changes.

    Returns:
        The periodic tasks by name, as Celery's ``beat_schedule`` setting.
    """
    schedule = {
        # Queues the scheduled sources whose sync is due. ``expires`` drops a backlog of stale ticks.
        "schedule-due-syncs": _entry(
            _TASKS + "schedule_due_syncs", timedelta(seconds=SYNC_TICK_SECONDS), expires=SYNC_TICK_SECONDS
        ),
        # Replaces Mongo's TTL index on pending_tool_state.expires_at.
        "cleanup-pending-tool-state": _entry(_TASKS + "cleanup_pending_tool_state", timedelta(seconds=60)),
        # Pure housekeeping for ``task_dedup`` / ``webhook_dedup`` — the
        # upsert paths already handle stale rows, so cadence only bounds
        # table size. Hourly is plenty for typical traffic.
        "cleanup-idempotency-dedup": _entry(_TASKS + "cleanup_idempotency_dedup", timedelta(hours=1)),
        "reconciliation": _entry(_TASKS + "reconciliation_task", timedelta(seconds=30)),
        "version-check": _entry(_TASKS + "version_check_task", timedelta(hours=7)),
        # Bound ``message_events`` growth — every streamed SSE chunk writes
        # one row, so retained chats accumulate hundreds of rows per
        # message. Reconnect-replay is only meaningful for streams the user
        # could plausibly still be waiting on, so 14 days is generous.
        "cleanup-message-events": _entry(_TASKS + "cleanup_message_events", timedelta(hours=24)),
        "cleanup-guardrail-events": _entry(_TASKS + "cleanup_guardrail_events", timedelta(hours=24)),
        "cleanup-decision-usage": _entry(_TASKS + "cleanup_decision_usage", timedelta(hours=24)),
        "cleanup-content-scores": _entry(_TASKS + "cleanup_content_scores", timedelta(hours=24)),
        "cleanup-traces": _entry(_TASKS + "cleanup_traces", timedelta(hours=24)),
        # Request logs (user_logs, stack_logs) past REQUEST_LOGS_RETENTION_DAYS; does nothing at 0, the default.
        "cleanup-request-logs": _entry(_TASKS + "cleanup_request_logs", timedelta(hours=24)),
        "cleanup-orphan-memories": _entry(_TASKS + "cleanup_orphan_memories", timedelta(hours=24)),
        # Automatic memory updates (``docsgpt/memory``): one whose task was lost, whose worker died or whose
        # retry is due is queued again; finished ones past their retention are deleted.
        "sweep-memory-updates": _entry(
            _TASKS + "sweep_memory_updates",
            timedelta(seconds=MEMORY_SWEEP_SECONDS),
            expires=MEMORY_SWEEP_SECONDS,
        ),
        "cleanup-memory-updates": _entry(_TASKS + "cleanup_memory_updates", timedelta(hours=24)),
        # Scheduler dispatcher and run-log trim.
        "dispatch-scheduled-runs": _entry(
            _TASKS + "dispatch_scheduled_runs", timedelta(seconds=max(15, settings.SCHEDULE_DISPATCHER_INTERVAL))
        ),
        "cleanup-schedule-runs": _entry(_TASKS + "cleanup_schedule_runs", timedelta(hours=24)),
        # Open SSE connections and Celery queue depth, wait and in-flight, once a
        # minute; the sweep is a few SCAN / pipelined round-trips.
        "sse-connections-gauge": _entry(_TASKS + "sse_connections_gauge_task", timedelta(seconds=60)),
        # Close idle-past-TTL sandbox sessions roughly every minute. The on-open
        # opportunistic reap still runs in the API processes; this covers worker
        # processes (and quiet periods where no new session is opened).
        "reap-sandbox-sessions": _entry(_TASKS + "reap_sandbox_sessions", timedelta(seconds=60)),
        # Fail workflow runs stranded in ``running`` (client disconnect / crash) so
        # they don't linger forever. Every few minutes is plenty; the cutoff is hours.
        "reap-stale-workflow-runs": _entry(_TASKS + "reap_stale_workflow_runs", timedelta(seconds=300)),
        # Background jobs: lost leases and blown deadlines every
        # BACKGROUND_RECONCILE_INTERVAL_SECONDS, retention once a day.
        "sweep-background-jobs": _entry(
            _TASKS + "sweep_background_jobs",
            timedelta(seconds=max(10, int(settings.BACKGROUND_RECONCILE_INTERVAL_SECONDS))),
        ),
        "cleanup-background-jobs": _entry(_TASKS + "cleanup_background_jobs", timedelta(hours=24)),
        "cleanup-trigger-hits": _entry(_TASKS + "cleanup_trigger_hits", timedelta(hours=24)),
        # Vectors of ingests that ended without a source, once they are
        # INGEST_ORPHAN_TTL_HOURS old.
        "cleanup-orphaned-ingests": _entry(_TASKS + "cleanup_orphaned_ingests", timedelta(hours=1)),
        # Graph rows of deleted sources, and chunk tombstones past 30 days (GraphRAG only).
        "cleanup-orphaned-graphs": _entry(_TASKS + "cleanup_orphaned_graphs", timedelta(hours=24)),
        # Stored parses of source files unused for PARSE_CACHE_TTL_DAYS.
        "cleanup-parsed-files": _entry(_TASKS + "cleanup_parsed_files", timedelta(hours=24)),
        # Large tool results stored for query_tool_result, past TOOL_RESULT_REF_RETENTION_DAYS.
        "cleanup-tool-results": _entry(_TASKS + "cleanup_tool_results", timedelta(hours=24)),
        # Document identity onto chunks indexed before it, a few sources a tick until every one is
        # stamped (``docsgpt stamp-documents`` runs it at once). ``expires`` drops a backlog of stale ticks.
        "stamp-documents": _entry(
            _TASKS + "stamp_documents", timedelta(seconds=STAMP_TICK_SECONDS), expires=STAMP_TICK_SECONDS
        ),
        # The word-rarity keyword index of chunks written before it, a few sources a tick until every
        # one is indexed (``docsgpt lexical-index`` runs it at once). Nothing on a store without one.
        "index-lexical": _entry(
            _TASKS + "index_lexical", timedelta(seconds=LEXICAL_TICK_SECONDS), expires=LEXICAL_TICK_SECONDS
        ),
        # Person requests past their deadline: expired, and their runs go on down No answer. A request's
        # shortest wait is an hour, so a minute late is fine; ``expires`` drops a backlog of stale ticks.
        "expire-person-requests": _entry(
            _TASKS + "expire_person_requests",
            timedelta(seconds=PERSON_REQUEST_SWEEP_SECONDS),
            expires=PERSON_REQUEST_SWEEP_SECONDS,
        ),
    }
    # Conversation analytics (``docsgpt.analytics.tasks``). The sweep and the
    # digest run on ANALYTICS_QUEUE and are only scheduled while
    # DECISION_ANALYTICS_ENABLED is on (beat reads it when it starts; RedBeat
    # drops entries no longer registered). ``expires`` only drops a message a
    # worker receives too late, so a backlog does not run sweeps back to back
    # or send a digest per stale message: the Redis broker checks it on
    # receipt, and an unconsumed queue keeps every message. Label retention
    # runs on ``docsgpt`` regardless, so labels made while analytics was on are
    # still purged after it goes off.
    analytics_on = bool(settings.DECISION_ANALYTICS_ENABLED)
    if analytics_on:
        sweep_every = max(60, settings.ANALYTICS_SWEEP_SECONDS)
        schedule["analytics-sweep"] = _entry(
            _ANALYTICS_TASKS + "analytics_sweep", timedelta(seconds=sweep_every), expires=sweep_every
        )
    schedule["cleanup-conversation-labels"] = _entry(
        _ANALYTICS_TASKS + "cleanup_conversation_labels", timedelta(hours=24), expires=24 * 3600
    )
    if analytics_on:
        schedule["analytics-gap-digest"] = _entry(
            _ANALYTICS_TASKS + "analytics_gap_digest", timedelta(weeks=1), expires=6 * 3600
        )
    # Topic discovery: embeds what the sweep labelled and regroups the agents due. It needs pgvector in the
    # DocsGPT database, which the run checks itself (no tables, nothing to do).
    if analytics_on and settings.ANALYTICS_DISCOVERY_ENABLED:
        discover_every = max(300, settings.ANALYTICS_DISCOVERY_SECONDS)
        schedule["analytics-discover-topics"] = _entry(
            _ANALYTICS_TASKS + "analytics_discover_topics", timedelta(seconds=discover_every),
            expires=discover_every,
        )
    return schedule
