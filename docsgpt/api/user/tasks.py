import logging
from contextlib import ExitStack
from datetime import timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy.exc import DataError

from docsgpt.api.user.idempotency import with_idempotency
from docsgpt.api.user.ingest_slots import with_ingest_slot
from docsgpt.celery_init import celery
from docsgpt.parser.connectors.base import ConnectorAuthError
from docsgpt.parser.file.base_parser import DocumentParseError, TransientParseError
from docsgpt.parser.ingest_limits import IngestTooLarge
from docsgpt.parser.remote.github_loader import GitHubRateLimited
from docsgpt.parser.remote.s3_loader import S3EndpointRefused
from docsgpt.worker import (
    AttachmentRejectedError,
    agent_webhook_worker,
    archive_member_worker,
    attachment_worker,
    ingest_worker,
    mcp_oauth,
    parse_document_worker,
    reembed_wiki_page_worker,
    remote_worker,
    sync,
    sync_worker,
)

logger = logging.getLogger(__name__)


# Shared decorator config for long-running, side-effecting tasks. ``acks_late``
# is also the celeryconfig default but stays explicit here so each task's
# durability story is grep-able next to the body. Combined with
# ``autoretry_for=(Exception,)`` and a bounded ``max_retries`` so a poison
# message can't loop forever.
#
# ``retry_backoff`` is the factor, NOT a boolean toggle: celery's
# ``add_autoretry_behaviour`` OVERWRITES ``retry_kwargs["countdown"]`` whenever
# it is truthy (celery/app/autoretry.py). With the old ``retry_backoff=True``
# the factor was ``int(max(1.0, True)) == 1``, so the three waits were jittered
# 0-1 s, 0-2 s and 0-4 s — a whole retry envelope of at most 7 seconds. A
# 3.5-minute network blip (2026-08-21) therefore exhausted every attempt and
# published a terminal ``source.ingest.failed`` / ``attachment.failed``.
#
# celery applies FULL JITTER (``retry_jitter`` defaults to True), so each wait
# is drawn uniformly from ``[0, factor * 2**retries]`` — the ceilings are NOT
# the waits, and the envelope is a distribution, not a guarantee. Factor 60
# gives ceilings 60/120/240 s: a median envelope of ~210 s, which covers a
# 60 s blip ~98% of the time and a 120 s blip ~85%. Factor 30 would have
# covered the 210 s incident 0% of the time, because its 210 s nominal
# maximum was reachable only by drawing all three waits at their ceiling.
# Raising ``max_retries`` would buy more headroom but is deliberately not
# done here: attempt 6 would newly reach the ``MAX_TASK_ATTEMPTS=5``
# poison-loop guard in ``idempotency.py``, which is a separate behaviour
# change from widening the waits.
#
# Jitter is deliberately left ON. These nine task types share their
# dependencies (Postgres, object storage, the embedding provider), so an
# outage fails them all at once; ``retry_jitter=False`` would wake every
# in-flight task at the same instant and stampede the service that just
# recovered.
#
# ``max_retries`` is passed at the top level rather than inside
# ``retry_kwargs``: celery captures that dict BY REFERENCE and writes
# ``retry_kwargs["countdown"]`` into it on every retry, so one shared dict
# spread across all the decorators below would let concurrent retries race
# and would permanently mutate this module constant.
#
# ``dont_autoretry_for`` is the necessary counterweight to that widened
# envelope. ``autoretry_for=(Exception,)`` retries EVERYTHING, but a
# ``DocumentParseError`` (unparseable, empty, or image-only file) fails
# identically on every attempt — with factor 60 it now burns a median 3.5 min
# and up to ~7 before reaching a terminal state, during which anything polling
# ``/api/task_status`` (the wiki-convert and GraphRAG-enable modals) just keeps
# reporting "pending". It is the DEFAULT here so a new durable task cannot
# forget it; tasks needing a wider set pass their own via ``durable_task()``.
# A source over ``INGEST_MAX_FILES`` / ``INGEST_MAX_TOKENS`` (``IngestTooLarge``)
# is the same on every attempt too.
#
# ``TransientParseError`` (rate limit, timeout, refused connection, 5xx) is a
# ``DocumentParseError`` subclass but must still retry. Because the base class is
# in ``dont_autoretry_for``, celery's autoretry wrapper raises the transient case
# before it can retry; ``_DurableTask`` re-issues that retry in ``__call__``.
class _DurableTask(celery.Task):
    """Celery base that retries a transient parse failure but not a permanent one."""

    _retries_transient_parse_error = True

    def _retry_transient(self, exc: TransientParseError):
        countdown = None
        if getattr(self, "retry_backoff", None):
            from celery.utils.time import get_exponential_backoff_interval

            countdown = get_exponential_backoff_interval(
                factor=int(max(1.0, float(self.retry_backoff))),
                retries=self.request.retries,
                maximum=int(getattr(self, "retry_backoff_max", 600)),
                full_jitter=getattr(self, "retry_jitter", True),
            )
        return self.retry(exc=exc, countdown=countdown)

    def __call__(self, *args, **kwargs):
        try:
            return super().__call__(*args, **kwargs)
        except TransientParseError as exc:
            return self._retry_transient(exc)


NO_RETRY = (DocumentParseError, IngestTooLarge)
DURABLE_TASK = dict(
    bind=True,
    acks_late=True,
    base=_DurableTask,
    autoretry_for=(Exception,),
    dont_autoretry_for=NO_RETRY,
    max_retries=3,
    retry_backoff=60,
)


def _connection_unavailable():
    from docsgpt.connectors.service import ConnectionUnavailable

    return ConnectionUnavailable


def durable_task(**overrides) -> Dict:
    """Return ``DURABLE_TASK`` with per-task overrides applied.

    Needed because ``@celery.task(**DURABLE_TASK, dont_autoretry_for=...)``
    would be a duplicate keyword argument.

    Args:
        **overrides: Task options replacing the shared defaults.

    Returns:
        The merged options dict, for ``@celery.task(**durable_task(...))``.
    """
    return {**DURABLE_TASK, **overrides}


# operation tag for the poison-path source.ingest.failed event, per task.
_INGEST_POISON_OPERATION = {
    "ingest": "upload",
    "ingest_remote": "upload",
    "ingest_connector_task": "upload",
    "reingest_source_task": "reingest",
}


def _emit_ingest_poison_event(task_name, bound):
    """Publish a terminal ``source.ingest.failed`` when the poison-guard trips.

    The guard returns before the worker runs, so the worker's own failed
    event never fires — without this the upload toast spins on "training".
    It goes out the way the worker's own event would: for a team's source, to
    the person who started it while they are still in the team, else to the
    team's admins, and never to the team's principal.
    """
    user = bound.get("user")
    source_id = bound.get("source_id")
    if not user or not source_id:
        return
    from docsgpt.worker import _publish_source_event, close_failed_ingest_progress

    close_failed_ingest_progress(source_id)
    _publish_source_event(
        user,
        bound.get("actor_id"),
        "source.ingest.failed",
        {
            "source_id": str(source_id),
            "filename": bound.get("filename") or "",
            "operation": _INGEST_POISON_OPERATION.get(task_name, "upload"),
            "error": "Ingestion stopped after repeated failures.",
        },
        scope={"kind": "source", "id": str(source_id)},
    )


# ``dont_autoretry_for=(DocumentParseError,)`` now comes from ``DURABLE_TASK``:
# a file that cannot be converted to text fails identically on every attempt,
# so retrying only multiplies the log noise before the same failure — go
# straight to the poison/failure path.
# ``with_ingest_slot`` goes outside ``with_idempotency``: a task waiting for one
# of its user's ingest slots claims no lease and spends no attempt.
@celery.task(**DURABLE_TASK)
@with_ingest_slot
@with_idempotency(task_name="ingest", on_poison=_emit_ingest_poison_event)
def ingest(
    self,
    directory,
    formats,
    job_name,
    user,
    file_path,
    filename,
    file_name_map=None,
    config=None,
    idempotency_key=None,
    source_id=None,
    copy_files=None,
    folder_id=None,
    actor_id=None,
    sync_manifest=None,
):
    """Ingest an upload; ``actor_id`` is the uploader when ``user`` is a team's principal (the owner).

    ``sync_manifest`` is the record of the uploaded files the new source starts with.
    """
    resp = ingest_worker(
        self,
        directory,
        formats,
        job_name,
        file_path,
        filename,
        user,
        file_name_map=file_name_map,
        config=config,
        idempotency_key=idempotency_key,
        source_id=source_id,
        # Only when given, so the worker's call shape is unchanged otherwise.
        **({"copy_files": copy_files} if copy_files else {}),
        **({"folder_id": folder_id} if folder_id else {}),
        **({"sync_manifest": sync_manifest} if sync_manifest else {}),
        **({"actor_id": actor_id} if actor_id else {}),
    )
    return resp


# A GitHub rate limit lasts up to an hour: retrying after 60/120/240 s
# cannot help, so the failed event tells the user when to try again instead.
# Nor can it help an S3 endpoint at an address that isn't allowed.
@celery.task(**durable_task(dont_autoretry_for=(*NO_RETRY, GitHubRateLimited, S3EndpointRefused)))
@with_ingest_slot
@with_idempotency(task_name="ingest_remote", on_poison=_emit_ingest_poison_event)
def ingest_remote(
    self, source_data, job_name, user, loader,
    config=None, idempotency_key=None, source_id=None, connection_id=None,
    sync_frequency="never", folder_id=None, actor_id=None,
):
    """Ingest a remote source; ``actor_id`` is who added it when ``user`` is a team's principal (the owner)."""
    resp = remote_worker(
        self, source_data, job_name, user, loader,
        sync_frequency=sync_frequency,
        config=config,
        idempotency_key=idempotency_key,
        source_id=source_id,
        connection_id=connection_id,
        **({"folder_id": folder_id} if folder_id else {}),
        **({"actor_id": actor_id} if actor_id else {}),
    )
    return resp


@celery.task(**DURABLE_TASK)
@with_ingest_slot
@with_idempotency(
    task_name="reingest_source_task", on_poison=_emit_ingest_poison_event,
)
def reingest_source_task(self, source_id, user, idempotency_key=None, actor_id=None, store_rebuild=None):
    """Re-ingest a source's stored files; ``actor_id`` (a team editor who asked) hears its events too."""
    from docsgpt.worker import reingest_source_worker

    return reingest_source_worker(
        self, source_id, user, actor_id=actor_id, **({"store_rebuild": store_rebuild} if store_rebuild else {}),
    )


@celery.task(**DURABLE_TASK)
@with_idempotency(task_name="reembed_wiki_page")
def reembed_wiki_page(
    self, source_id, path, content_hash, user, idempotency_key=None,
):
    resp = reembed_wiki_page_worker(self, source_id, path, content_hash, user, idempotency_key=idempotency_key)
    return resp


@celery.task(**DURABLE_TASK)
@with_idempotency(task_name="convert_source_to_wiki")
def convert_source_to_wiki(
    self, source_id, user, idempotency_key=None, actor_id=None, copy_id=None, move_agents=False,
):
    """Copy a source into a new wiki source (``convert_source_to_wiki_worker``)."""
    from docsgpt.worker import convert_source_to_wiki_worker

    resp = convert_source_to_wiki_worker(
        self, source_id, user, actor_id=actor_id, copy_id=copy_id, move_agents=bool(move_agents),
    )
    return resp


@celery.task(**DURABLE_TASK)
def finish_wiki_agent_move(self, copy_id, user):
    """Retry a converted wiki's agent move that failed (``finish_wiki_agent_move_worker``).

    No idempotency key: a move already made is a no-op.
    """
    from docsgpt.worker import finish_wiki_agent_move_worker

    return finish_wiki_agent_move_worker(copy_id, user)


def _emit_graph_poison_event(task_name, bound):
    """Publish a terminal ``graph.extract.failed`` when the poison-guard trips.

    The guard returns before the worker runs, so the worker's own failed event
    never fires — without this the build UI spins forever. For a team's source
    it reaches the person who started the build while they are still in the
    team, never the team's principal.
    """
    user = bound.get("user")
    source_id = bound.get("source_id")
    if not user or not source_id:
        return
    from docsgpt.worker import _publish_source_event

    _publish_source_event(
        user,
        bound.get("actor_id"),
        "graph.extract.failed",
        {
            "source_id": str(source_id),
            "error": "Graph extraction stopped after repeated failures.",
        },
        scope={"kind": "source", "id": str(source_id)},
    )


@celery.task(**DURABLE_TASK)
@with_idempotency(task_name="extract_graph", on_poison=_emit_graph_poison_event)
def extract_graph(self, source_id, user, idempotency_key=None, chunk_ids=None, sync=False, actor_id=None):
    """Build a source's graph; with ``chunk_ids`` (a page change), extract only those chunks.

    ``sync`` (after a sync re-embedded the source) carries the graph over by
    chunk content and extracts only new text. ``actor_id`` (who added the
    knowledge) pays for the extraction's model calls and hears its events.
    """
    from docsgpt.worker import extract_graph_worker

    return extract_graph_worker(
        self, source_id, user, chunk_ids=chunk_ids, sync=sync, **({"actor_id": actor_id} if actor_id else {}),
    )


# Beat-driven dispatch tasks default to ``acks_late=False``: a SIGKILL
# of a beat tick is harmless to redeliver only if the dispatch itself is
# idempotent. We keep these early-ACK so the broker doesn't replay a
# dispatch that already enqueued downstream work.
@celery.task(bind=True, acks_late=False)
def schedule_due_syncs(self):
    """Queue the scheduled sources whose sync is due (``sync_worker``); beat runs it every five minutes."""
    return sync_worker(self)


@celery.task(bind=True, acks_late=False)
def schedule_syncs(self, frequency):
    """The per-frequency tick of releases before ``schedule_due_syncs``, kept for their beat.

    While an upgrade is rolling out, a beat of the release before still sends
    this, once per frequency. It runs the same pass over the due sources, so
    such a message neither fails as an unknown task nor queues every source
    of a frequency at once. Nothing in this release schedules it.
    """
    return sync_worker(self)


# Each attempt walks the whole selection again, so what fails the same way every time is not retried.
@celery.task(bind=True, acks_late=True, autoretry_for=(Exception,), max_retries=3, retry_backoff=60,
             dont_autoretry_for=(*NO_RETRY, _connection_unavailable(), ConnectorAuthError))
def sync_connector_source(self, source_id):
    """Re-sync one connector source from its connection, with no browser involved."""
    from docsgpt.worker import sync_connector_source as run

    return run(self, source_id)


@celery.task(bind=True)
def website_pages(
    self: Any,
    source_id: str,
    user: str,
    operation: str,
    urls: Optional[List[str]] = None,
    file_path: Optional[str] = None,
    pages: Optional[List[Dict[str, str]]] = None,
    url: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Add pages to a Website source, refresh one, or remove some (``website_pages_worker``).

    Not retried: a page that can't be fetched fails the same way again, and
    the worker has already reported it. A failed removal changes nothing, so
    it can be asked for again. ``actor_id`` is the user who asked, when not
    the owner (a team editor): the ``source.ingest.*`` events go to them too.
    """
    from docsgpt.worker import website_pages_worker

    return website_pages_worker(
        self, source_id, user, operation, urls=urls, file_path=file_path, pages=pages, url=url, actor_id=actor_id,
    )


@celery.task(bind=True)
@with_ingest_slot
@with_idempotency(task_name="sync_source")
def sync_source(
    self,
    source_data,
    job_name,
    user,
    loader,
    sync_frequency,
    # Unused: a source has no retriever. Senders still pass it so a worker on the previous
    # release, which requires it, binds the message; they can stop a release after this one.
    retriever="classic",
    doc_id=None,
    connection_id=None,
    actor_id=None,
    idempotency_key=None,
    lock_wait_seconds=None,
    notify_skip=True,
    store_rebuild=None,
):
    """Sync one source; ``actor_id`` (a team editor who asked) hears its events too.

    A scheduled sync passes ``lock_wait_seconds=0`` and ``notify_skip=False``:
    a source busy with another job is left to the next schedule, quietly.
    """
    resp = sync(
        self,
        source_data,
        job_name,
        user,
        loader,
        sync_frequency,
        retriever,
        doc_id,
        connection_id=connection_id,
        actor_id=actor_id,
        notify_skip=notify_skip,
        **({"store_rebuild": store_rebuild} if store_rebuild else {}),
        **({"lock_wait_seconds": lock_wait_seconds} if lock_wait_seconds is not None else {}),
    )
    return resp


def _emit_attachment_poison_event(task_name, bound):
    """Publish a terminal ``attachment.failed`` when the poison-guard trips.

    Mirrors ``_emit_ingest_poison_event``: the guard returns before the
    worker runs, so ``attachment_worker``'s own events never fire and the
    upload toast would otherwise spin on "processing" forever. Also writes
    the failure row the worker never got to write, so the poisoned upload
    stays visible to a DB scan and not just to whoever saw the toast.
    """
    user = bound.get("user")
    file_info = bound.get("file_info") or {}
    attachment_id = file_info.get("attachment_id")
    if not user or not attachment_id:
        return
    from docsgpt.events.publisher import publish_user_event
    from docsgpt.parser.file.constants import is_attachment_archive
    from docsgpt.worker import (
        ATTACHMENT_FAILURE_MESSAGES,
        record_archive_task_failure,
        record_attachment_failure,
    )

    error = ATTACHMENT_FAILURE_MESSAGES["repeated_failures"]
    if is_attachment_archive(file_info.get("filename")):
        # Keeps the zip's member bookkeeping, which a plain failure row
        # would overwrite.
        record_archive_task_failure(user, file_info, error)
    else:
        record_attachment_failure(user, file_info, error)
    publish_user_event(
        user,
        "attachment.failed",
        {
            "attachment_id": str(attachment_id),
            "filename": file_info.get("filename") or "",
            "code": "repeated_failures",
            "error": error,
        },
        scope={"kind": "attachment", "id": str(attachment_id)},
    )


# ``dont_autoretry_for``: a DataError (poison payload, e.g. NUL bytes or an
# over-long value), an AttachmentRejectedError (zip bomb) or a
# DocumentParseError (the file cannot be converted to text at all) is
# deterministic — retrying re-fails identically and multiplies log noise, so it
# goes straight to the failure path.
@celery.task(
    **durable_task(
        dont_autoretry_for=(DataError, AttachmentRejectedError, DocumentParseError),
    )
)
@with_idempotency(
    task_name="store_attachment", on_poison=_emit_attachment_poison_event,
)
def store_attachment(self, file_info, user, idempotency_key=None):
    resp = attachment_worker(self, file_info, user)
    return resp


def _emit_archive_member_poison_event(task_name, bound):
    """Fail a zip member whose task keeps dying, so the zip still completes.

    The poison guard returns before the worker runs; without this the member
    never gets an outcome and its zip never reports ``attachment.completed``.
    The zip, not the member, reports to the browser.
    """
    user = bound.get("user")
    member_info = bound.get("member_info") or {}
    if not user or not member_info.get("attachment_id"):
        return
    from docsgpt.worker import record_archive_member_failure

    record_archive_member_failure(user, member_info, "Processing stopped after repeated failures.")


# One member of a zip attachment, dispatched by the zip's own task (at most
# ATTACHMENT_ARCHIVE_PARALLELISM at a time per zip). Same deterministic
# failures as store_attachment skip the retries; a member's final failure is
# recorded on its zip rather than raised, so the zip still completes.
@celery.task(
    **durable_task(
        dont_autoretry_for=(DataError, AttachmentRejectedError, DocumentParseError),
    )
)
@with_idempotency(
    task_name="store_archive_member", on_poison=_emit_archive_member_poison_event,
)
def store_archive_member(self, member_info, user, idempotency_key=None):
    return archive_member_worker(self, member_info, user)


@celery.task(
    bind=True,
    acks_late=True,
    # Not DURABLE_TASK: agent runs have side effects; blind retry would double them.
    autoretry_for=(),
    max_retries=0,
)
@with_idempotency(task_name="process_agent_webhook")
def process_agent_webhook(self, agent_id, payload, idempotency_key=None):
    resp = agent_webhook_worker(self, agent_id, payload)
    return resp


# Soft limit ends the run with a "timeout" result; the hard limit is the backstop.
from docsgpt.core.settings import settings as _webhook_settings  # noqa: E402

process_agent_webhook.soft_time_limit = max(30, int(_webhook_settings.WEBHOOK_RUN_TIMEOUT))
process_agent_webhook.time_limit = process_agent_webhook.soft_time_limit + 60


# Seconds the hard (SIGKILL) limit trails the soft limit, giving the soft handler
# room to unwind and return a terminal result before the worker is killed.
_PARSE_HARD_LIMIT_GRACE = 30


def parse_timeout_for_size(size_bytes: Optional[int]) -> float:
    """Seconds to allow one ``parse_document``: floored at the base timeout, scaled by size, capped.

    Args:
        size_bytes: Byte size of the document, or None when unknown (base timeout).

    Returns:
        The parse window in seconds.
    """
    from docsgpt.core.settings import settings

    base = float(settings.DOCUMENT_PARSE_TIMEOUT or 120)
    per_mib = float(settings.DOCUMENT_PARSE_TIMEOUT_PER_MB or 0)
    ceiling = float(settings.DOCUMENT_PARSE_TIMEOUT_MAX or base)
    size = float(size_bytes) if isinstance(size_bytes, (int, float)) else 0.0
    scaled = base + per_mib * max(size, 0.0) / (1024 * 1024)
    return min(ceiling, max(base, scaled))


def parse_task_time_limits(timeout: float) -> Dict[str, int]:
    """Per-call Celery limits for a ``parse_document`` the caller awaits for ``timeout`` seconds.

    The task's import-time ``soft_time_limit`` is bound to the BASE timeout, so a caller
    awaiting a longer, size-scaled window must raise the per-call limits to match or the
    worker self-terminates the parse first.

    Args:
        timeout: The awaited parse window in seconds.

    Returns:
        ``apply_async`` kwargs carrying the soft and hard time limits.
    """
    soft = max(1, int(timeout))
    return {"soft_time_limit": soft, "time_limit": soft + _PARSE_HARD_LIMIT_GRACE}


# Not DURABLE: the read_document tool awaits this synchronously with a timeout, so a
# blind autoretry would double-parse and the caller would already have degraded. The
# task is routed to the dedicated ``parsing`` queue (celeryconfig task_routes) so a
# parse enqueued from inside a Celery worker (headless/scheduled agent) is served by a
# separate parsing worker and never self-deadlocks the awaiting worker.
@celery.task(bind=True, acks_late=False, autoretry_for=())
def parse_document(self, artifact_id, parent, user_id, options=None):
    """Parse an input artifact on the parsing queue; self-terminate at the soft time limit."""
    from celery.exceptions import SoftTimeLimitExceeded

    try:
        return parse_document_worker(self, artifact_id, parent, user_id, options or {})
    except SoftTimeLimitExceeded:
        # A pathological/malicious document must not pin a parsing-worker slot past the
        # window the caller already abandoned. Return the worker's clean error shape so
        # the slot frees and the Redis result backend still gets a terminal result.
        # ``request.timelimit`` is (hard, soft) and carries the caller's PER-CALL limit,
        # so prefer it over the import-time default when reporting the window.
        limit = (getattr(self.request, "timelimit", None) or (None, None))[1]
        if limit is None:
            limit = getattr(self, "soft_time_limit", None)
        suffix = f" after {int(limit)}s" if limit else ""
        return {"status": "error", "error": f"document parsing timed out{suffix}."}


# Bind the soft limit to DOCUMENT_PARSE_TIMEOUT (the floor of the window callers await) so
# the prefork worker self-terminates a runaway parse instead of pinning the slot; the hard
# limit is the SIGKILL backstop if the soft handler can't unwind in time. Callers awaiting a
# size-scaled window override both per call via ``parse_task_time_limits``.
try:
    from docsgpt.core.settings import settings as _parse_settings
    parse_document.soft_time_limit = int(_parse_settings.DOCUMENT_PARSE_TIMEOUT)
    parse_document.time_limit = parse_document.soft_time_limit + _PARSE_HARD_LIMIT_GRACE
except Exception:
    pass


# A revoked or disconnected connection will not heal by retrying; the
# service has already paused the source and told its owner to reconnect.
# Neither will a sign-in the provider rejects after a refresh.
@celery.task(**durable_task(dont_autoretry_for=(*NO_RETRY, _connection_unavailable(), ConnectorAuthError)))
@with_ingest_slot
@with_idempotency(
    task_name="ingest_connector_task", on_poison=_emit_ingest_poison_event,
)
def ingest_connector_task(
    self,
    job_name,
    user,
    source_type,
    session_token=None,
    file_ids=None,
    folder_ids=None,
    recursive=True,
    retriever="classic",
    operation_mode="upload",
    doc_id=None,
    sync_frequency="never",
    config=None,
    idempotency_key=None,
    source_id=None,
    connection_id=None,
    actor_id=None,
    folder_id=None,
    retry_failed=None,
    store_rebuild=None,
):
    """Ingest or sync a connector source; a new source keeps ``sync_frequency`` (``None`` is "never").

    ``actor_id`` is the user who asked, when not the owner (a team editor's
    re-ingest or Sync now): the ``source.ingest.*`` events go to them too.
    This task runs the syncs someone asks for (scheduled ones run
    ``sync_connector_source``), so a sync retries every file the last one
    could not read unless ``retry_failed`` says otherwise.
    """
    from docsgpt.worker import ingest_connector

    resp = ingest_connector(
        self,
        job_name,
        user,
        source_type,
        session_token=session_token,
        connection_id=connection_id,
        file_ids=file_ids,
        folder_ids=folder_ids,
        recursive=recursive,
        retriever=retriever,
        operation_mode=operation_mode,
        doc_id=doc_id,
        sync_frequency=sync_frequency,
        config=config,
        idempotency_key=idempotency_key,
        source_id=source_id,
        actor_id=actor_id,
        **({"store_rebuild": store_rebuild} if store_rebuild else {}),
        **(
            {"retry_failed": True if retry_failed is None else bool(retry_failed)}
            if operation_mode == "sync" else {}
        ),
        **({"folder_id": folder_id} if folder_id else {}),
    )
    return resp


@celery.task(bind=True, acks_late=False)
def dispatch_scheduled_runs(self):
    """Beat-driven scheduler poller (body in scheduler_dispatcher); monitors tick on the same beat."""
    from docsgpt.api.user.scheduler_dispatcher import dispatch_due_runs
    from docsgpt.monitors.tasks import dispatch_monitors_safely

    counts = dispatch_due_runs()
    return {**counts, "monitors": dispatch_monitors_safely()}


@celery.task(
    bind=True,
    acks_late=True,
    # Not DURABLE_TASK: agent runs have side effects; blind retry would double them.
    autoretry_for=(),
    max_retries=0,
)
def execute_scheduled_run(self, run_id):
    """Execute one scheduled run; soft-time-limit honors SCHEDULE_RUN_TIMEOUT."""
    from docsgpt.api.user.scheduler_worker import execute_scheduled_run_body

    return execute_scheduled_run_body(run_id, getattr(self.request, "id", None))


# Bind runtime soft-time-limit so the prefork worker can raise mid-agent.
try:
    from docsgpt.core.settings import settings as _scheduler_settings
    execute_scheduled_run.soft_time_limit = max(
        30, int(_scheduler_settings.SCHEDULE_RUN_TIMEOUT),
    )
    execute_scheduled_run.time_limit = (
        execute_scheduled_run.soft_time_limit + 60
    )
except Exception:
    pass


@celery.task(bind=True, acks_late=False)
def cleanup_schedule_runs(self):
    """Trim ``schedule_runs`` per ``SCHEDULE_RUN_OUTPUT_RETENTION_DAYS``."""
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.schedule_runs import (
        ScheduleRunsRepository,
    )

    ttl_days = settings.SCHEDULE_RUN_OUTPUT_RETENTION_DAYS
    engine = get_engine()
    with engine.begin() as conn:
        deleted = ScheduleRunsRepository(conn).cleanup_older_than(ttl_days)
    return {"deleted": deleted, "ttl_days": ttl_days}


@celery.task(bind=True, acks_late=False)
def sse_connections_gauge_task(self):
    """Log a point-in-time gauge of open SSE connections and Celery queues.

    Counts the live leases in the per-user ``user:*:sse_leases`` sorted
    sets that SSE streams hold and emits a structured ``sse_gauge`` event
    with ``connected_users`` / ``connections`` attributes. An idle fleet
    still logs a zero so a chart has continuous data.

    The same event carries the Celery queue gauge
    (``queue_<name>_depth`` / ``_wait_s`` / ``_in_flight`` for every
    declared queue, see ``docsgpt/events/queue_gauge.py``). The two are
    read independently: a cache Redis error drops only the connection
    counts, a broker error only the queue fields, and the event is
    skipped only when neither could be read.
    """
    from docsgpt.cache import get_redis_instance
    from docsgpt.events.gauge import measure_sse_connections
    from docsgpt.events import queue_gauge

    snapshot = None
    skipped = "redis unavailable"
    redis_client = get_redis_instance()
    if redis_client is not None:
        try:
            snapshot = measure_sse_connections(redis_client)
        except Exception:
            # Transient Redis hiccup — the next minute's sweep will cover it.
            logging.warning("sse_gauge sweep failed", exc_info=True)
            skipped = "redis error"
    queues = None
    try:
        broker = queue_gauge.broker_redis()
        if broker is not None:
            from docsgpt.celeryconfig import task_queues

            queues = queue_gauge.measure_celery_queues(broker, [q.name for q in task_queues])
    except Exception:
        logging.warning("queue gauge sweep failed", exc_info=True)
        queues = None
    if snapshot is None and not queues:
        return {"skipped": skipped}
    logging.info(
        "sse_gauge",
        extra={
            **(snapshot or {}),
            **(queue_gauge.queue_log_fields(queues) if queues else {}),
        },
    )
    if queues:
        return {**(snapshot or {}), "queues": queues}
    return snapshot


@celery.task(bind=True, acks_late=False)
def reap_sandbox_sessions(self):
    """Let go of sandbox sessions idle past their TTL in this worker process.

    The SandboxManager registry is per-process, so this reaps only sessions
    bound in THIS worker; the API processes reap their own opportunistically on
    ``open``. A Daytona sandbox another process may still use is only released
    here, and deleted once no process has used it for ``SANDBOX_MAX_TTL``.
    Artifacts are persisted eagerly, so reaping never loses a user-facing artifact.
    """
    try:
        from docsgpt.sandbox.sandbox_creator import SandboxCreator

        reaped = SandboxCreator.get_manager().reap_expired()
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        logging.getLogger(__name__).exception("reap_sandbox_sessions failed")
        return {"reaped": 0, "error": True}
    return {"reaped": len(reaped)}


@celery.task(bind=True, acks_late=False)
def reap_stale_workflow_runs(self):
    """Fail workflow runs stranded in ``running`` past the stale deadline.

    A run row is pre-created as ``running`` and finalized when its generator
    finishes; a client disconnect or worker crash can leave it ``running``
    forever. This closes those rows out so the UI/API stop showing a run that
    will never complete. The deadline is ``WORKFLOW_RUN_STALE_SECONDS``, or the
    longest run time limit plus a margin when that is longer, so a run its
    time limit still lets run is never failed.
    """
    from datetime import datetime, timezone

    from docsgpt.core.settings import settings
    from docsgpt.person_requests.tool_resume import longest_run_seconds
    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.workflow_runs import WorkflowRunsRepository

    try:
        stale_seconds = max(60, int(settings.WORKFLOW_RUN_STALE_SECONDS), longest_run_seconds())
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_seconds)
        engine = get_engine()
        with engine.begin() as conn:
            reaped = WorkflowRunsRepository(conn).mark_stale_running_failed(cutoff)
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        logging.getLogger(__name__).exception("reap_stale_workflow_runs failed")
        return {"reaped": 0, "error": True}
    return {"reaped": reaped}


def resume_time_limits(trigger: Optional[str]) -> Dict[str, int]:
    """The soft and hard time limits of a resume, by what started the run.

    A resumed run is held to the limit its trigger holds a run to: a schedule's
    ``SCHEDULE_RUN_TIMEOUT``, a webhook's or outside access's
    ``WEBHOOK_RUN_TIMEOUT``, and a chat's ``CONTINUATION_RUN_TIMEOUT`` (its
    rest arrives in the background, as a continuation does). Past the soft
    limit the resume ends the run as ``timeout``; the hard limit kills the
    worker 60 seconds later if it has not stopped.

    Args:
        trigger: ``app``, ``schedule``, ``webhook`` or ``api`` (the request's).

    Returns:
        ``{soft_time_limit, time_limit}`` for ``apply_async``.
    """
    from docsgpt.core.settings import settings

    seconds = {
        "schedule": settings.SCHEDULE_RUN_TIMEOUT,
        "webhook": settings.WEBHOOK_RUN_TIMEOUT,
        "api": settings.WEBHOOK_RUN_TIMEOUT,
    }.get(str(trigger), settings.CONTINUATION_RUN_TIMEOUT)
    soft = max(30, int(seconds))
    return {"soft_time_limit": soft, "time_limit": soft + 60}


@celery.task(
    bind=True,
    acks_late=True,
    # Not retried: a resumed run has side effects, and the request it reads is settled only once.
    autoretry_for=(),
    max_retries=0,
)
def resume_workflow_run(self, run_id: str, request_id: str, attempt: int = 0):
    """Carry a ``waiting`` workflow run on once the request it waits on is settled.

    The one seam between the answer side, which enqueues it after an answer,
    an expiry or a cancel commits, and the engine, which rebuilds the run from
    its row (``workflow_runs.checkpoint``) and walks on. The request row picks
    the way out: ``answered`` follows the answer's handle, ``expired`` follows
    ``no_answer`` (or ends the run when that is not connected), ``cancelled``
    ends the run. Runs on the default queue, as a scheduled run does.

    Args:
        run_id: The waiting run.
        request_id: The settled ``person_requests`` row it waited on.
        attempt: Times the resume put itself off while the chat turn that
            showed the request was still saving (it re-enqueues itself).

    Returns:
        dict: What the resume did (``person_requests.resume.resume_run``).
    """
    from docsgpt.person_requests.resume import resume_run

    return resume_run(run_id, request_id, attempt=attempt)


@celery.task(
    bind=True,
    acks_late=True,
    # Not retried: an approved tool call has side effects, and the claim makes the resume at most once.
    autoretry_for=(),
    max_retries=0,
)
def resume_tool_request(self, request_id: str):
    """Carry a paused unattended agent run on once the tool request about one of its calls is settled.

    The answer side enqueues it after an answer, a cancel or an expiry of a
    ``tool`` request commits (``person_requests.service._resume``). The request
    picks the decision (``approve`` runs the call, anything else denies it),
    the next gated call of the same turn is asked about, or the run goes on
    through ``run_agent_headless`` and its trigger's bookkeeping. Default queue.

    Args:
        request_id: The settled ``tool`` request.

    Returns:
        dict: What the resume did (``person_requests.tool_resume.resume_tool_run``).
    """
    from docsgpt.person_requests.tool_resume import resume_tool_run

    return resume_tool_run(request_id)


# A resume is enqueued with its trigger's limits (``resume_time_limits``); these hold one enqueued without them.
_RESUME_BACKSTOP = max(resume_time_limits(t)["soft_time_limit"] for t in ("app", "schedule", "webhook", "api"))
for _resume_task in (resume_workflow_run, resume_tool_request):
    _resume_task.soft_time_limit = _RESUME_BACKSTOP
    _resume_task.time_limit = _RESUME_BACKSTOP + 60


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0)
def expire_person_requests(self):
    """Expire the person requests nobody answered in time, then carry their runs on.

    Every ``PERSON_REQUEST_SWEEP_SECONDS`` (``docsgpt/periodic_tasks.py``); at most ``EXPIRE_BATCH`` per run,
    the next tick takes the rest.
    Two beats or two workers racing are safe: each overdue request is expired, announced and resumed by
    exactly one of them (``PersonRequestsRepository.expire_overdue`` skips rows another one holds).
    Without beat, requests never expire.

    Then the reconcile: a run still waiting behind a request settled minutes
    ago, whose resume was never enqueued (the broker was down), is enqueued
    again (``reenqueue_missed_resumes``); the resume claims a run once, so a
    repeat is harmless. Then paused agent runs a dead resume or a broken
    pause left behind are deleted (``tool_resume.reap_pauses``), and workflow
    runs saved waiting whose request was never made are ended
    (``resume.end_runs_without_request``). Last, the retention purge: requests
    closed more than ``PERSON_REQUESTS_RETENTION_DAYS`` ago that no waiting
    run still needs are deleted, ``PURGE_BATCH`` a tick
    (``service.purge_closed_requests``). Each part fails on its own.
    """
    from docsgpt.person_requests import service

    log = logging.getLogger(__name__)
    result: dict = {"expired": 0, "reenqueued": 0}
    try:
        result["expired"] = len(service.expire_overdue_requests())
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        log.exception("expire_person_requests failed; the next beat retries")
        result["error"] = True
    try:
        result["reenqueued"] = len(service.reenqueue_missed_resumes())
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        log.exception("re-enqueuing missed resumes failed; the next beat retries")
        result["error"] = True
    try:
        from docsgpt.person_requests.tool_resume import reap_pauses

        reaped = len(reap_pauses())
        if reaped:
            result["reaped_pauses"] = reaped
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        log.exception("reaping paused agent runs failed; the next beat retries")
        result["error"] = True
    try:
        from docsgpt.person_requests.resume import end_runs_without_request

        orphans = len(end_runs_without_request())
        if orphans:
            result["ended_without_request"] = orphans
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        log.exception("ending runs that wait on no request failed; the next beat retries")
        result["error"] = True
    try:
        purged = service.purge_closed_requests()
        if purged:
            result["purged"] = purged
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        log.exception("purging closed person requests failed; the next beat retries")
        result["error"] = True
    return result


@celery.task(bind=True, acks_late=False)
def sweep_background_jobs(self):
    """Mark background jobs whose process died ``lost`` and fail the ones past their deadline.

    On a ``BACKGROUND_RECONCILE_INTERVAL_SECONDS`` beat; the next tick is the retry.
    """
    from docsgpt.background.reconciler import sweep

    try:
        return sweep()
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        logger.exception("sweep_background_jobs failed; the next beat retries")
        return {"error": True}


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0)
def poll_background_sandbox_job(self, job_id):
    """One poll of a background job's detached sandbox run; re-queues itself until the run ends.

    Never retried by Celery: a failed poll re-queues itself with a backoff,
    and the background sweep restarts a chain that broke.
    """
    from docsgpt.background.sandbox_runner import poll_job

    return poll_job(job_id)


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0)
def poll_background_device_job(self, job_id):
    """One poll of a background job's command on a paired device; re-queues itself until it reports.

    Never retried by Celery: a failed poll re-queues itself with a backoff,
    and the background sweep restarts a chain that broke.
    """
    from docsgpt.background.device_runner import poll_job

    return poll_job(job_id)


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0)
def run_background_tool_call(self, job_id, payload):
    """Run an explicit ``background=true`` tool call in this worker and finish its job.

    At most once (``acks_late=False``, no retries): a tool call may have side
    effects, so a worker that dies mid-call leaves the job to be reported
    lost, never re-run.
    """
    from docsgpt.background.celery_runner import run_job

    return run_job(job_id, payload)


# The background call gets the job lifetime, plus a margin to record the timeout.
from docsgpt.core.settings import settings as _background_settings  # noqa: E402

run_background_tool_call.soft_time_limit = int(_background_settings.BACKGROUND_JOB_MAX_SECONDS) + 30
run_background_tool_call.time_limit = run_background_tool_call.soft_time_limit + 60


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0)
def continue_conversation(self, conversation_id, attempt=0):
    """Run a continuation turn for a conversation's queued wake events.

    Not retried by Celery: an agent turn has side effects. A turn that must
    wait (a generation is running) re-queues itself with a backoff, and the
    background sweep picks up events left queued.
    """
    from docsgpt.background.continuation import continue_conversation_body

    return continue_conversation_body(conversation_id, attempt)


# A continuation is an agent turn: the same time limit as a scheduled run.
continue_conversation.soft_time_limit = max(30, int(_background_settings.CONTINUATION_RUN_TIMEOUT))
continue_conversation.time_limit = continue_conversation.soft_time_limit + 60


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0)
def run_monitor_tick(self, monitor_id):
    """Check one polled monitor (body in docsgpt.monitors.tick); at most once, the next slot is the retry."""
    from docsgpt.monitors.tick import run_tick

    return run_tick(monitor_id)


# A tick may replay a remote command (up to 10 minutes) or wait on a slow page.
run_monitor_tick.soft_time_limit = 720
run_monitor_tick.time_limit = 780


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0, soft_time_limit=180, time_limit=240)
def process_trigger_hit(self, hit_id, attempt=0):
    """Run one accepted webhook delivery through its monitor's check, judge and wake."""
    from docsgpt.monitors.tick import process_hit

    return process_hit(hit_id, attempt)


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0, soft_time_limit=180, time_limit=240)
def process_monitor_event(self, monitor_id, event, attempt=0):
    """Run an ingest event through the monitor watching that source."""
    from docsgpt.monitors.tick import process_event

    return process_event(monitor_id, event, attempt)


@celery.task(bind=True, acks_late=False)
def cleanup_trigger_hits(self):
    """Delete settled webhook deliveries past ``BACKGROUND_RESULT_RETENTION_DAYS``."""
    from docsgpt.monitors.tasks import cleanup_hits

    return cleanup_hits()


@celery.task(bind=True, acks_late=False)
def cleanup_background_jobs(self):
    """Delete finished background jobs and settled wakes past ``BACKGROUND_RESULT_RETENTION_DAYS``."""
    from docsgpt.background.reconciler import cleanup

    return cleanup()


# The periodic tasks are scheduled in ``docsgpt/periodic_tasks.py``, by task name: a schedule registered
# from here reaches only the app object of the process that imported this module.


# Bound time limits so a hung OAuth discovery (user never finishes the
# consent flow, upstream never redirects) self-terminates instead of
# stranding the ``mcp.oauth.awaiting_redirect`` envelope forever. The
# soft limit raises inside ``mcp_oauth``'s ``try`` so it publishes a
# terminal ``mcp.oauth.failed``; the hard limit is the prefork backstop.
# Generous so a human actively clicking through OAuth isn't cut off.
@celery.task(bind=True, soft_time_limit=600, time_limit=660)
def mcp_oauth_task(self, config, user, actor=None):
    """Sign in to an MCP server; ``user`` owns the sign-in, ``actor`` is the Admin signing in for a team.

    Args:
        self: The bound task.
        config: The MCP server config.
        user: The person, or a team's principal.
        actor: For a team's sign-in, the Admin who follows it (its events and status are theirs).

    Returns:
        What :func:`docsgpt.worker.mcp_oauth` returns.
    """
    resp = mcp_oauth(self, config, user, actor)
    return resp


@celery.task(bind=True, acks_late=False)
def cleanup_pending_tool_state(self):
    """Revert stale ``resuming`` rows, then delete TTL-expired rows."""
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "reverted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.pending_tool_state import (
        PendingToolStateRepository,
    )

    from docsgpt.api.answer.services import continuation_service
    from docsgpt.background.wake import schedule_pending

    retired = []
    with get_engine().begin() as conn:
        repo = PendingToolStateRepository(conn)
        reverted = repo.revert_stale_resuming(grace_seconds=600)
        for row in repo.lock_for_retirement():
            reason = "interrupted" if row["status"] == "resuming" else continuation_service.RETIRED_EXPIRED
            conversation_id, user = str(row["conversation_id"]), str(row["user_id"])
            # Keep the only surviving copy of a partial answer if retirement
            # fails. An unrelated pause can still settle on this sweep.
            try:
                with conn.begin_nested():
                    continuation_service.retire_paused_message(conn, row, reason)
                    repo.delete_state(conversation_id, user)
            except Exception:
                logger.exception("Failed to retire pause for conversation %s", conversation_id)
                continue
            message_id = (row["agent_config"] or {}).get("reserved_message_id")
            retired.append((user, conversation_id, message_id, reason))

    for user, conversation_id, message_id, reason in retired:
        continuation_service.publish_pause_retired(user, conversation_id, message_id, reason)
        schedule_pending(conversation_id)
    return {"deleted": len(retired), "reverted": reverted}


@celery.task(bind=True, acks_late=False)
def cleanup_idempotency_dedup(self):
    """Delete TTL-expired rows from ``task_dedup`` and ``webhook_dedup``.

    Pure housekeeping — the upsert paths already ignore stale rows
    (TTL-aware ``ON CONFLICT DO UPDATE``), so this only bounds table
    growth and keeps SELECT planning tight on large deployments.
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {
            "task_dedup_deleted": 0,
            "webhook_dedup_deleted": 0,
            "skipped": "POSTGRES_URI not set",
        }

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.idempotency import (
        IdempotencyRepository,
    )

    engine = get_engine()
    with engine.begin() as conn:
        return IdempotencyRepository(conn).cleanup_expired()


@celery.task(bind=True, acks_late=False)
def cleanup_orphaned_ingests(self):
    """Delete the vectors of ingests that ended without a source, past ``INGEST_ORPHAN_TTL_HOURS``."""
    from docsgpt.api.user.ingest_orphans import sweep_orphaned_ingests

    return sweep_orphaned_ingests()


@celery.task(bind=True, acks_late=False)
def cleanup_orphaned_graphs(self):
    """Delete the graph rows of deleted sources and chunk tombstones older than 30 days."""
    from docsgpt.graphrag.sweep import sweep_orphaned_graphs

    return sweep_orphaned_graphs()


@celery.task(bind=True, acks_late=False)
def reconciliation_task(self):
    """Sweep stuck durability rows and escalate them to terminal status + alert.

    Never retries: the task is on a 30 s beat, so the next tick IS the retry,
    and ``acks_late=False`` keeps a failing run from being redelivered. It only
    guards itself so a transient connectivity error emits one WARNING instead
    of a full traceback on the same ERROR channel ``_emit_alert`` uses for real
    reconciler findings — at 30 s cadence a multi-minute outage would otherwise
    bury genuine alerts under dozens of identical stack traces.
    """
    from docsgpt.api.user.reconciliation import run_reconciliation, zero_summary

    try:
        return run_reconciliation()
    except Exception:  # noqa: BLE001 - housekeeping must never crash the beat loop
        # ``exception`` not ``warning``: without the traceback a programming
        # error in a sweep logs one context-free line every 30 s forever and
        # there is no way to locate it. Celery still records the tick as
        # SUCCESS because the exception is swallowed here, so this log is the
        # only channel that carries the stack.
        logger.exception("reconciliation_task failed; the next beat retries")
        # Keys come from ``zero_summary`` so a failed tick reports the same
        # shape as a successful one; hand-writing them drifted immediately.
        return {**zero_summary(), "error": True}


@celery.task(bind=True, acks_late=False)
def cleanup_message_events(self):
    """Delete ``message_events`` rows older than the retention window.

    Streamed answer responses write one journal row per SSE yield,
    so unbounded growth would dominate Postgres for any retained-
    conversations deployment. The reconnect-replay path only needs
    rows for in-flight streams; 14 days covers paused/tool-action
    flows comfortably.
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.message_events import (
        MessageEventsRepository,
    )

    from docsgpt.storage.db.repositories.conversations import (
        ConversationsRepository,
    )

    ttl_days = settings.MESSAGE_EVENTS_RETENTION_DAYS
    engine = get_engine()
    with engine.begin() as conn:
        deleted = MessageEventsRepository(conn).cleanup_older_than(ttl_days)
        # Supersede tombstones ride the same beat: both are per-stream
        # bookkeeping with the same retention story.
        tombstones = ConversationsRepository(conn).cleanup_superseded_older_than(
            ttl_days
        )
    return {"deleted": deleted, "superseded_deleted": tombstones, "ttl_days": ttl_days}


@celery.task(bind=True, acks_late=False)
def cleanup_guardrail_events(self):
    """Delete ``guardrail_events`` rows older than the retention window.

    The journal has no natural bound: every triggered control on every turn
    writes a row, and the table carries scanned text when the operator opted
    into storing it, so it should not be kept indefinitely.
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.guardrail_events import (
        GuardrailEventsRepository,
    )

    ttl_days = settings.GUARDRAILS_EVENTS_RETENTION_DAYS
    engine = get_engine()
    with engine.begin() as conn:
        deleted = GuardrailEventsRepository(conn).purge_older_than(ttl_days)
    return {"deleted": deleted, "ttl_days": ttl_days}


@celery.task(bind=True, acks_late=False)
def cleanup_decision_usage(self):
    """Delete ``decision_usage`` days older than ``DECISION_USAGE_RETENTION_DAYS``.

    The rows are small counters, one per day, feature, mode, model version
    and status, but they are written for as long as a feature is on.
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.decision_usage import (
        DecisionUsageRepository,
    )

    ttl_days = settings.DECISION_USAGE_RETENTION_DAYS
    engine = get_engine()
    with engine.begin() as conn:
        deleted = DecisionUsageRepository(conn).purge_older_than(ttl_days)
    return {"deleted": deleted, "ttl_days": ttl_days}


@celery.task(bind=True, acks_late=False)
def cleanup_content_scores(self):
    """Delete cached prompt-injection scores unseen for ``GUARDRAILS_CONTENT_SCORES_RETENTION_DAYS``.

    A row is written for every text scored and kept while it is seen again,
    so text that left every index and conversation is eventually forgotten.
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.content_scores import (
        ContentScoresRepository,
    )

    ttl_days = settings.GUARDRAILS_CONTENT_SCORES_RETENTION_DAYS
    engine = get_engine()
    with engine.begin() as conn:
        deleted = ContentScoresRepository(conn).purge_unseen_for(ttl_days)
    return {"deleted": deleted, "ttl_days": ttl_days}


@celery.task(bind=True, acks_late=False)
def cleanup_parsed_files(self):
    """Delete stored parses of source files unused for ``PARSE_CACHE_TTL_DAYS``, with their storage files."""
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.parser.parse_cache import cleanup_stale_parses

    return cleanup_stale_parses(settings.PARSE_CACHE_TTL_DAYS)


@celery.task(bind=True, acks_late=False)
def stamp_documents(self):
    """Stamp document identity on a few sources indexed before it (``worker.stamp_pending_sources``, D12).

    Low priority and bounded: ``STAMP_SOURCES_PER_TICK`` sources a tick, never
    waiting for a source a sync holds, and nothing at all on a store that
    would embed again to rewrite metadata.
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"sources": [], "skipped": "POSTGRES_URI not set"}

    from docsgpt.worker import stamp_pending_sources

    return stamp_pending_sources()


@celery.task(bind=True, acks_late=False)
def index_lexical(self):
    """Write the word-rarity index of a few sources' older chunks (``lexical_backfill.index_pending_sources``).

    Bounded: ``SOURCES_PER_TICK`` sources and ``CHUNKS_PER_TICK`` chunks a
    tick (the side tables' phase by rows, chunk ids and ``SIDE_SECONDS_PER_TICK``
    seconds), nothing at all on a store that keeps no such index. Routed to the
    ingest queue with the other whole-source jobs. First builds the index that
    reads a document's chunks by key, concurrently, if it is missing. Then
    writes the side rows the index rows lack (``backfill_side_tables``) and
    builds or drops one per-source vector index (``reconcile_vector_indexes``);
    a phase that fails (the keyword index's included) is logged, reported
    under ``error`` (its own) or its name, and the next one runs. One sweep
    runs at a time (``lexical_sweep_lock``): a tick that finds another still
    running returns ``{"skipped": "another sweep running"}`` at once.
    """
    from docsgpt.vectorstore.index_lock import SourceBusy, lexical_sweep_lock

    with ExitStack() as held:
        try:
            held.enter_context(lexical_sweep_lock())
        except SourceBusy:
            logger.info("index-lexical: another sweep is still running; this tick gives way")
            return {"skipped": "another sweep running"}
        return _index_lexical_phases()


def _index_lexical_phases() -> Dict[str, Any]:
    """:func:`index_lexical`'s phases, run under its lock."""
    from docsgpt.vectorstore.lexical_backfill import (
        backfill_side_tables,
        chunk_counts_for_sweep,
        ensure_lookup_index,
        index_pending_sources,
        reconcile_vector_indexes,
    )

    ensure_lookup_index()
    # Read once for every phase (with the vectors when the per-source index phase is on); a phase counts on
    # its own when this fails.
    chunks = vectors = None
    try:
        counts = chunk_counts_for_sweep()
        if counts is not None:
            chunks = {source_id: total for source_id, (total, _) in counts.items()}
            vectors = {source_id: with_vector for source_id, (_, with_vector) in counts.items()}
    except Exception:
        logger.warning("index-lexical: counting the chunks failed", exc_info=True)
    try:
        report = index_pending_sources(chunk_counts=chunks) if chunks is not None else index_pending_sources()
    except Exception as exc:
        logger.warning("index-lexical: the keyword index phase failed", exc_info=True)
        report = {"sources": [], "error": type(exc).__name__}
    phases = (
        ("side_tables", lambda: backfill_side_tables(chunk_counts=chunks)),
        ("source_indexes", lambda: reconcile_vector_indexes(chunk_counts=vectors)),
    )
    for name, phase in phases:
        try:
            outcome = phase()
        except Exception as exc:
            logger.warning("index-lexical: the %s phase failed", name, exc_info=True)
            outcome = {"error": type(exc).__name__}
        if outcome is not None:
            report[name] = outcome
    return report


@celery.task(bind=True, acks_late=False)
def cleanup_tool_results(self):
    """Delete large tool results stored for ``query_tool_result`` past ``TOOL_RESULT_REF_RETENTION_DAYS``."""
    from docsgpt.agents.tool_result_refs import sweep_expired

    return sweep_expired()


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0)
def score_injection_texts(self, texts):
    """Score for prompt injection the texts a turn could not score in time, so the next one finds them cached.

    The model is called over HTTP (the decider, or the API's internal route),
    never loaded here. Nothing is retried: a text left unscored is queued
    again by the next turn that uses it.
    """
    from docsgpt.guardrails import injection_scoring

    return injection_scoring.score_lazy(list(texts or []))


@celery.task(bind=True, acks_late=False, autoretry_for=(), max_retries=0)
def touch_content_scores(self, hashes, scorer):
    """Mark cached prompt-injection scores a chat turn read as seen today, so retention keeps them.

    Queued by the turn rather than written in it; at most once per row and
    day (``ContentScoresRepository.touch``).
    """
    from docsgpt.guardrails import injection_scoring

    injection_scoring._touch(list(hashes or []), scorer)
    return {"hashes": len(hashes or [])}


@celery.task(bind=True, acks_late=False)
def cleanup_traces(self):
    """Delete ``request_traces`` rows older than ``TRACES_RETENTION_DAYS``.

    Every chat turn, scheduled run and search writes a trace, and each one
    carries content previews, so the table is bounded by a retention window
    like the other per-request journals.
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.request_traces import (
        RequestTracesRepository,
    )

    ttl_days = settings.TRACES_RETENTION_DAYS
    engine = get_engine()
    with engine.begin() as conn:
        deleted = RequestTracesRepository(conn).purge_older_than(ttl_days)
    return {"deleted": deleted, "ttl_days": ttl_days}


#: Rows one request-log purge statement deletes. ``user_logs`` has no index on
#: ``timestamp`` alone and its rows carry large JSONB, so one unbatched DELETE
#: of a backlog runs into the engine's 30 s ``statement_timeout``.
_REQUEST_LOGS_PURGE_BATCH = 2_000

#: Batches per table per run, so turning retention on over a years-long
#: backlog cannot hold a worker for hours; the next daily run carries on.
_REQUEST_LOGS_PURGE_MAX_BATCHES = 250


@celery.task(bind=True, acks_late=False)
def cleanup_request_logs(self) -> dict:
    """Delete ``user_logs`` and ``stack_logs`` rows older than ``REQUEST_LOGS_RETENTION_DAYS``.

    Off by default (0 keeps every row). ``token_usage`` and ``tool_call_attempts`` are left alone: quotas, admin
    reports, stored MCP App views and resumed tool calls read them.

    Each table is purged in batches of ``_REQUEST_LOGS_PURGE_BATCH`` rows, one transaction per batch, up to
    ``_REQUEST_LOGS_PURGE_MAX_BATCHES`` a run. A failed batch keeps the batches before it and does not stop the
    other table.

    Returns:
        The rows deleted per table and the window (with ``failed`` naming any table that raised), or why nothing
        ran.
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}
    ttl_days = int(settings.REQUEST_LOGS_RETENTION_DAYS)
    if ttl_days <= 0:
        return {"deleted": 0, "skipped": "REQUEST_LOGS_RETENTION_DAYS is 0 (keep)"}

    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.stack_logs import StackLogsRepository
    from docsgpt.storage.db.repositories.user_logs import UserLogsRepository

    engine = get_engine()
    batch = _REQUEST_LOGS_PURGE_BATCH
    deleted: Dict[str, int] = {}
    failed: List[str] = []
    capped: List[str] = []
    for table, repo_cls in (("user_logs", UserLogsRepository), ("stack_logs", StackLogsRepository)):
        deleted[table] = 0
        try:
            for _ in range(_REQUEST_LOGS_PURGE_MAX_BATCHES):
                with engine.begin() as conn:
                    count = repo_cls(conn).purge_older_than(ttl_days, limit=batch)
                deleted[table] += count
                if count < batch:
                    break
            else:
                capped.append(table)
        except Exception:
            logger.warning(
                "request-logs retention: purging %s failed after %d rows", table, deleted[table], exc_info=True
            )
            failed.append(table)
    logger.info(
        "request-logs retention: deleted %d user_logs and %d stack_logs rows older than %d days%s",
        deleted["user_logs"],
        deleted["stack_logs"],
        ttl_days,
        f"; the run cap stopped {', '.join(capped)}, the next run continues" if capped else "",
    )
    result: Dict[str, Any] = {"deleted": deleted, "ttl_days": ttl_days}
    if failed:
        result["failed"] = failed
    return result


@celery.task(bind=True, acks_late=False)
def cleanup_orphan_memories(self):
    """Sweep orphan memories left by the 0009 FK-to-trigger orphan window.

    A ``memories`` INSERT for a real ``tool_id`` racing a ``user_tools``
    DELETE leaves a permanent orphan the dropped FK would have rejected.
    Default-tool synthetic ids are preserved (legitimate built-in data).
    """
    from docsgpt.core.settings import settings
    if not settings.POSTGRES_URI:
        return {"deleted": 0, "skipped": "POSTGRES_URI not set"}

    from docsgpt.agents.default_tools import default_tool_ids
    from docsgpt.storage.db.engine import get_engine
    from docsgpt.storage.db.repositories.memories import MemoriesRepository

    keep_tool_ids = list(default_tool_ids().values())
    engine = get_engine()
    with engine.begin() as conn:
        deleted = MemoriesRepository(conn).delete_orphans(keep_tool_ids)
    return {"deleted": deleted}


@celery.task(bind=True, acks_late=False)
def version_check_task(self):
    """Periodic anonymous version check.

    Complements the ``worker_ready`` boot trigger so long-running
    deployments (>6h cache TTL) still refresh advisories. ``run_check``
    is fail-silent and coordinates across replicas via Redis lock +
    cache (see ``docsgpt.updates.version_check``).
    """
    from docsgpt.updates.version_check import run_check
    run_check()
