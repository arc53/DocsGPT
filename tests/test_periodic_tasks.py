"""The beat schedule is configuration: every process that builds the app from its config has it.

Celery's embedded beat (``worker -B``) holds the app in a child process. Forked, the child has the
parent's app. Spawned (macOS since billiard 4.3), the app is pickled and rebuilt from its configuration
alone, so a schedule registered on the parent's app object never reaches it.
"""

import json
import multiprocessing
import os
import pickle
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from docsgpt import celeryconfig, periodic_tasks
from docsgpt.core.settings import settings

REPO_ROOT = Path(__file__).resolve().parent.parent

# What a spawned child does with the app it is handed: unpickle it, read the schedule. Queues come from the
# rebuilt app's router, the one beat publishes through.
CHILD = """
import json, pickle, sys
app = pickle.loads(sys.stdin.buffer.read())
schedule = app.conf.beat_schedule
print(json.dumps({
    "names": list(schedule),
    "queues": {name: app.amqp.router.route({}, entry["task"])["queue"].name for name, entry in schedule.items()},
    "imported_app": "docsgpt.app" in sys.modules,
    "imported_tasks": "docsgpt.api.user.tasks" in sys.modules,
}))
"""

ANALYTICS_ONLY = {"analytics-sweep", "analytics-gap-digest", "analytics-discover-topics"}
# The keyword index backfill reads and writes up to 50k chunks a run, so it goes with the ingests.
INGEST_LANE = {"index-lexical"}


def _celery():
    from docsgpt.celery_init import celery

    return celery


def _in_fresh_interpreter(tmp_path: Path, analytics: bool) -> dict:
    """Unpickle the app in a new interpreter, as a spawned beat child does, and report its schedule."""
    env = {
        **os.environ,
        "DOCSGPT_HOME": str(tmp_path),  # no .env there: the child reads its settings from this environment
        "DECISION_ANALYTICS_ENABLED": "true" if analytics else "false",
        # The discovery entry's own switch and interval, whatever the developer's environment says.
        "ANALYTICS_DISCOVERY_ENABLED": "true",
        "ANALYTICS_DISCOVERY_SECONDS": "3600",
    }
    done = subprocess.run(
        [sys.executable, "-c", CHILD],
        input=pickle.dumps(_celery()),
        capture_output=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode()
    return json.loads(done.stdout.decode().strip().splitlines()[-1])


def _send_schedule_names(app, conn) -> None:
    """Child side of the fork test."""
    conn.send(sorted(app.conf.beat_schedule))
    conn.close()


def _names_in_forked_child(app) -> list[str]:
    """The schedule a forked child of this process reads from ``app``."""
    context = multiprocessing.get_context("fork")
    receiver, sender = context.Pipe(duplex=False)
    child = context.Process(target=_send_schedule_names, args=(app, sender))
    child.start()
    sender.close()
    try:
        assert receiver.poll(60), "the forked child sent nothing"
        return receiver.recv()
    finally:
        child.join(10)
        if child.is_alive():
            child.kill()


@pytest.fixture
def configured_app():
    """An app of its own, configured from the config module, and the names a test adds to its schedule.

    ``add_periodic_task`` stores an entry in the dict the config module holds, so the names are removed again.
    """
    from docsgpt.celery_publish import Celery

    app = Celery("periodic-tasks-test", config_source="docsgpt.celeryconfig", set_as_current=False)
    assert app.conf.beat_schedule and app.configured
    added: list[str] = []
    yield app, added
    for name in added:
        celeryconfig.beat_schedule.pop(name, None)


needs_fork = pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(), reason="no fork on this platform"
)


@pytest.mark.unit
class TestBeatSchedule:
    def test_every_entry_has_a_stable_name(self):
        """Entries are keyed by name: redbeat cannot update one in place once its key changes."""
        names = list(periodic_tasks.beat_schedule())

        assert all(names), names
        assert names[0] == "schedule-due-syncs"
        assert not [name for name in names if name.startswith("schedule-syncs-")], "the per-frequency ticks are gone"

    def test_entries_and_intervals(self, monkeypatch):
        monkeypatch.setattr(settings, "DECISION_ANALYTICS_ENABLED", True)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_ENABLED", True)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_SECONDS", 3600)
        monkeypatch.setattr(settings, "ANALYTICS_SWEEP_SECONDS", 300)
        monkeypatch.setattr(settings, "SCHEDULE_DISPATCHER_INTERVAL", 30)
        monkeypatch.setattr(settings, "BACKGROUND_RECONCILE_INTERVAL_SECONDS", 60)

        schedule = periodic_tasks.beat_schedule()

        tasks = "docsgpt.api.user.tasks."
        analytics = "docsgpt.analytics.tasks."
        expected = {
            "schedule-due-syncs": (tasks + "schedule_due_syncs", timedelta(seconds=300), (), {"expires": 300}),
            "cleanup-pending-tool-state": (tasks + "cleanup_pending_tool_state", timedelta(seconds=60), (), {}),
            "cleanup-idempotency-dedup": (tasks + "cleanup_idempotency_dedup", timedelta(hours=1), (), {}),
            "reconciliation": (tasks + "reconciliation_task", timedelta(seconds=30), (), {}),
            "version-check": (tasks + "version_check_task", timedelta(hours=7), (), {}),
            "cleanup-message-events": (tasks + "cleanup_message_events", timedelta(hours=24), (), {}),
            "cleanup-guardrail-events": (tasks + "cleanup_guardrail_events", timedelta(hours=24), (), {}),
            "cleanup-decision-usage": (tasks + "cleanup_decision_usage", timedelta(hours=24), (), {}),
            "cleanup-content-scores": (tasks + "cleanup_content_scores", timedelta(hours=24), (), {}),
            "cleanup-traces": (tasks + "cleanup_traces", timedelta(hours=24), (), {}),
            "cleanup-request-logs": (tasks + "cleanup_request_logs", timedelta(hours=24), (), {}),
            "cleanup-orphan-memories": (tasks + "cleanup_orphan_memories", timedelta(hours=24), (), {}),
            "sweep-memory-updates": (tasks + "sweep_memory_updates", timedelta(seconds=60), (), {"expires": 60}),
            "cleanup-memory-updates": (tasks + "cleanup_memory_updates", timedelta(hours=24), (), {}),
            "dispatch-scheduled-runs": (tasks + "dispatch_scheduled_runs", timedelta(seconds=30), (), {}),
            "cleanup-schedule-runs": (tasks + "cleanup_schedule_runs", timedelta(hours=24), (), {}),
            "sse-connections-gauge": (tasks + "sse_connections_gauge_task", timedelta(seconds=60), (), {}),
            "reap-sandbox-sessions": (tasks + "reap_sandbox_sessions", timedelta(seconds=60), (), {}),
            "reap-stale-workflow-runs": (tasks + "reap_stale_workflow_runs", timedelta(seconds=300), (), {}),
            "sweep-background-jobs": (tasks + "sweep_background_jobs", timedelta(seconds=60), (), {}),
            "cleanup-background-jobs": (tasks + "cleanup_background_jobs", timedelta(hours=24), (), {}),
            "cleanup-trigger-hits": (tasks + "cleanup_trigger_hits", timedelta(hours=24), (), {}),
            "cleanup-orphaned-ingests": (tasks + "cleanup_orphaned_ingests", timedelta(hours=1), (), {}),
            "cleanup-orphaned-graphs": (tasks + "cleanup_orphaned_graphs", timedelta(hours=24), (), {}),
            "cleanup-parsed-files": (tasks + "cleanup_parsed_files", timedelta(hours=24), (), {}),
            "cleanup-tool-results": (tasks + "cleanup_tool_results", timedelta(hours=24), (), {}),
            "stamp-documents": (tasks + "stamp_documents", timedelta(seconds=600), (), {"expires": 600}),
            "index-lexical": (tasks + "index_lexical", timedelta(seconds=900), (), {"expires": 900}),
            "expire-person-requests": (
                tasks + "expire_person_requests",
                timedelta(seconds=60),
                (),
                {"expires": 60},
            ),
            # A sweep or digest a worker receives after its interval is dropped rather than run late, back to back.
            "analytics-sweep": (analytics + "analytics_sweep", timedelta(seconds=300), (), {"expires": 300}),
            "cleanup-conversation-labels": (
                analytics + "cleanup_conversation_labels",
                timedelta(hours=24),
                (),
                {"expires": 24 * 3600},
            ),
            "analytics-gap-digest": (analytics + "analytics_gap_digest", timedelta(weeks=1), (), {"expires": 6 * 3600}),
            "analytics-discover-topics": (
                analytics + "analytics_discover_topics",
                timedelta(seconds=3600),
                (),
                {"expires": 3600},
            ),
        }
        assert list(schedule) == list(expected)
        for name, (task, every, args, options) in expected.items():
            assert schedule[name] == {"task": task, "schedule": every, "args": args, "kwargs": {}, "options": options}

    def test_short_intervals_have_a_floor(self, monkeypatch):
        monkeypatch.setattr(settings, "SCHEDULE_DISPATCHER_INTERVAL", 1)
        monkeypatch.setattr(settings, "BACKGROUND_RECONCILE_INTERVAL_SECONDS", 1)
        monkeypatch.setattr(settings, "DECISION_ANALYTICS_ENABLED", True)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_ENABLED", True)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_SECONDS", 3600)
        monkeypatch.setattr(settings, "ANALYTICS_SWEEP_SECONDS", 1)

        schedule = periodic_tasks.beat_schedule()

        assert schedule["dispatch-scheduled-runs"]["schedule"] == timedelta(seconds=15)
        assert schedule["sweep-background-jobs"]["schedule"] == timedelta(seconds=10)
        assert schedule["analytics-sweep"]["schedule"] == timedelta(seconds=60)
        assert schedule["analytics-sweep"]["options"] == {"expires": 60}

    def test_the_analytics_queue_gets_nothing_while_analytics_is_off(self, monkeypatch):
        """Redis keeps an expired message until a worker takes it, so a worker without the queue would pile them up.

        Retention still runs: labels made while analytics was on must still be purged after it goes off.
        """
        monkeypatch.setattr(settings, "DECISION_ANALYTICS_ENABLED", False)

        schedule = periodic_tasks.beat_schedule()

        assert not ANALYTICS_ONLY & set(schedule)
        assert "cleanup-conversation-labels" in schedule
        assert len(schedule) == 30

    def test_every_entry_names_a_registered_task(self, monkeypatch):
        """Entries name tasks as strings, so a renamed task would otherwise only fail when beat sends it."""
        import docsgpt.analytics.tasks  # noqa: F401
        import docsgpt.api.user.tasks  # noqa: F401

        monkeypatch.setattr(settings, "DECISION_ANALYTICS_ENABLED", True)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_ENABLED", True)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_SECONDS", 3600)
        registered = _celery().tasks

        unknown = {entry["task"] for entry in periodic_tasks.beat_schedule().values()} - set(registered)

        assert not unknown

    def test_only_analytics_and_ingest_entries_leave_the_default_queue(self, monkeypatch):
        monkeypatch.setattr(settings, "DECISION_ANALYTICS_ENABLED", True)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_ENABLED", True)
        monkeypatch.setattr(settings, "ANALYTICS_DISCOVERY_SECONDS", 3600)
        router = _celery().amqp.router

        queues = {
            name: router.route(dict(entry["options"]), entry["task"])["queue"].name
            for name, entry in periodic_tasks.beat_schedule().items()
        }

        assert {name for name, queue in queues.items() if queue != "docsgpt"} == ANALYTICS_ONLY | INGEST_LANE
        assert {queues[name] for name in ANALYTICS_ONLY} == {settings.ANALYTICS_QUEUE}
        assert {queues[name] for name in INGEST_LANE} == {settings.INGEST_QUEUE}


@pytest.mark.unit
class TestScheduleReachesEveryProcess:
    def test_the_config_module_sets_it(self):
        """Every entry is there. A module imported earlier may have added its own with ``add_periodic_task``."""
        expected = periodic_tasks.beat_schedule()

        assert len(expected) >= 27
        assert {name: celeryconfig.beat_schedule.get(name) for name in expected} == expected

    def test_an_app_rebuilt_from_its_pickle_has_it(self):
        """Pickling keeps the app's configuration and nothing registered on the object at run time."""
        app = _celery()

        rebuilt = pickle.loads(pickle.dumps(app))

        assert rebuilt is not app
        assert dict(rebuilt.conf.beat_schedule) == celeryconfig.beat_schedule
        assert rebuilt.conf.beat_scheduler == celeryconfig.beat_scheduler

    @pytest.mark.parametrize("analytics", [False, True])
    def test_a_spawned_process_has_it(self, tmp_path, analytics):
        """A spawned child is a new interpreter that unpickles the app. It imports no task module.

        The analytics entries depend on a setting, which the child reads for itself.
        """
        seen = _in_fresh_interpreter(tmp_path, analytics)

        assert seen["imported_app"] is False
        assert seen["imported_tasks"] is False
        assert len(seen["names"]) == (33 if analytics else 30)
        assert ANALYTICS_ONLY <= set(seen["names"]) if analytics else not ANALYTICS_ONLY & set(seen["names"])
        assert {name for name, queue in seen["queues"].items() if queue != "docsgpt"} == (
            (ANALYTICS_ONLY if analytics else set()) | INGEST_LANE
        )

    @needs_fork
    def test_a_forked_process_has_it(self):
        """The Linux path: the child keeps the parent's app."""
        assert _names_in_forked_child(_celery()) == sorted(celeryconfig.beat_schedule)


@pytest.mark.unit
class TestAddPeriodicTaskStillWorks:
    """A downstream module can add an entry of its own with ``add_periodic_task`` when it is imported.

    The worker and beat import such a module from ``imports``, after the app is configured. The entry reaches
    every beat that shares that app: a standalone one, and one forked from the worker. A spawned beat has
    only what is in the config module.
    """

    def _add(self, configured_app) -> tuple:
        app, added = configured_app
        added.append("added-by-a-downstream-module")
        app.add_periodic_task(
            timedelta(days=1), app.signature("docsgpt.api.user.tasks.version_check_task"), name=added[0]
        )
        return app, added[0]

    def test_an_entry_added_after_configure_is_kept_with_the_config_entries(self, configured_app):
        configured = set(periodic_tasks.beat_schedule())

        app, name = self._add(configured_app)

        assert set(app.conf.beat_schedule) == configured | {name}
        assert app.conf.beat_schedule[name]["task"] == "docsgpt.api.user.tasks.version_check_task"
        assert app.conf.beat_schedule[name]["schedule"] == timedelta(days=1)

    def test_it_survives_the_config_being_read_again(self, configured_app):
        """``docsgpt.app`` calls ``config_from_object`` on the configured app, which reads the module again."""
        app, name = self._add(configured_app)

        app.config_from_object("docsgpt.celeryconfig")

        assert name in app.conf.beat_schedule
        assert set(periodic_tasks.beat_schedule()) < set(app.conf.beat_schedule)

    @needs_fork
    def test_a_forked_process_has_it(self, configured_app):
        app, name = self._add(configured_app)

        names = _names_in_forked_child(app)

        assert name in names
        assert set(periodic_tasks.beat_schedule()) < set(names)
