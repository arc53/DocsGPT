from kombu import Queue

from docsgpt import periodic_tasks
from docsgpt.core.settings import settings

# Pydantic loads .env into ``settings`` but does not inject values into
# ``os.environ`` — read directly from settings so beat startup (which
# imports this module before any explicit env load) sees a real URL.
broker_url = settings.CELERY_BROKER_URL
result_backend = settings.CELERY_RESULT_BACKEND

task_serializer = 'json'
result_serializer = 'json'
accept_content = ['json']

# Autodiscover tasks
imports = (
    'docsgpt.api.user.tasks',
    'docsgpt.vectorstore.embeddings_tasks',
    'docsgpt.notifications.tasks',
    'docsgpt.analytics.tasks',
)

# Project-scoped queue so a stray sibling worker on the same broker
# (other repo, same default ``celery`` queue) can't grab DocsGPT tasks.
task_default_queue = "docsgpt"
task_default_exchange = "docsgpt"
task_default_routing_key = "docsgpt"

# Route document parsing to a dedicated queue so a parse enqueued from inside a
# Celery worker (headless/scheduled agent) is served by a separate parsing worker
# and never self-deadlocks the awaiting worker. The tool also passes the queue at
# apply_async time, so this routing is the default for any other enqueuer.
# Query embedding gets its own queue for the same reason parsing does: a query
# waiting behind a multi-minute ingest is a query that has timed out. A bare
# worker still consumes it, but its concurrency is shared -- run a separate
# ``-Q embeddings`` worker to actually isolate query latency from ingest.
task_routes = {
    "docsgpt.api.user.tasks.parse_document": {"queue": settings.DOCUMENT_PARSE_QUEUE},
    "docsgpt.vectorstore.embeddings_tasks.embed_texts": {"queue": settings.EMBEDDINGS_QUEUE},
    # The analytics sweep waits on decision-model calls for minutes. A bare
    # prefork worker still consumes this queue, giving up one process to it
    # during a backlog; a solo pool must not (``docsgpt worker`` excludes it
    # there and ``docsgpt worker --analytics`` takes it), and a dedicated
    # ``-Q analytics -c 1`` worker isolates it.
    "docsgpt.analytics.tasks.analytics_sweep": {"queue": settings.ANALYTICS_QUEUE},
    "docsgpt.analytics.tasks.analytics_gap_digest": {"queue": settings.ANALYTICS_QUEUE},
    "docsgpt.analytics.tasks.analytics_discover_topics": {"queue": settings.ANALYTICS_QUEUE},
}

# Whole-source jobs can hold a worker slot for hours. On a shared worker two of
# them fill a ``-c 2`` pool and every beat task (reconciler, schedule dispatch,
# job sweeps) waits until they finish. Routed here, a separate ``-Q ingest``
# worker takes them and the default queue stays free. Attachments and single
# wiki-page re-embeds stay on the default queue: a user is waiting on those.
INGEST_TASKS = (
    "docsgpt.api.user.tasks.ingest",
    "docsgpt.api.user.tasks.ingest_remote",
    "docsgpt.api.user.tasks.ingest_connector_task",
    "docsgpt.api.user.tasks.reingest_source_task",
    "docsgpt.api.user.tasks.sync_source",
    "docsgpt.api.user.tasks.sync_connector_source",
    "docsgpt.api.user.tasks.extract_graph",
    "docsgpt.api.user.tasks.convert_source_to_wiki",
    # Adding Website pages fetches up to WEB_MAX_PAGES of them, 30 seconds each.
    "docsgpt.api.user.tasks.website_pages",
    # The keyword index backfill reads and writes up to 50k chunks a tick.
    "docsgpt.api.user.tasks.index_lexical",
)
task_routes.update({name: {"queue": settings.INGEST_QUEUE} for name in INGEST_TASKS})

# Declare every queue so a bare ``celery worker`` (no -Q) consumes ALL of them —
# the default worker does the whole job, parsing and ingest included. Operators
# who want heavy OCR isolated run one worker with ``-Q docsgpt`` and another with
# ``-Q parsing``; the same goes for ``-Q ingest``. (dict.fromkeys dedupes when a
# queue setting is "docsgpt".)
task_queues = tuple(
    Queue(name)
    for name in dict.fromkeys(
        [
            "docsgpt",
            settings.DOCUMENT_PARSE_QUEUE,
            settings.EMBEDDINGS_QUEUE,
            settings.INGEST_QUEUE,
            settings.ANALYTICS_QUEUE,
        ]
    )
)

# RedBeat, made to survive losing its lock (a sleeping Mac) or Redis; see docsgpt/beat_scheduler.py.
beat_scheduler = "docsgpt.beat_scheduler:DocsGPTScheduler"
# The periodic tasks are configuration, not entries registered on one app object: the beat embedded in a
# worker (-B) runs in a child process that, where children are spawned (macOS), rebuilds the app from
# this module alone.
beat_schedule = periodic_tasks.beat_schedule()
redbeat_redis_url = broker_url
redbeat_key_prefix = "redbeat:docsgpt:"
redbeat_lock_timeout = 90

# Survive worker SIGKILL/OOM without silently dropping in-flight tasks.
task_acks_late = True
task_reject_on_worker_lost = True
worker_prefetch_multiplier = settings.CELERY_WORKER_PREFETCH_MULTIPLIER
broker_transport_options = {"visibility_timeout": settings.CELERY_VISIBILITY_TIMEOUT}
result_expires = 86400 * 7
task_track_started = True

# Recycle the prefork worker child to bound native-heap growth from
# docling/torch parsing. Left unset (Celery's unlimited default) when 0.
if settings.CELERY_WORKER_MAX_MEMORY_PER_CHILD > 0:
    worker_max_memory_per_child = settings.CELERY_WORKER_MAX_MEMORY_PER_CHILD
if settings.CELERY_WORKER_MAX_TASKS_PER_CHILD > 0:
    worker_max_tasks_per_child = settings.CELERY_WORKER_MAX_TASKS_PER_CHILD
