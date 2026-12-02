import logging
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from celery import Celery
from celery.signals import beat_embedded_init, beat_init
from celery.utils.imports import symbol_by_name
from redbeat.schedulers import RedBeatScheduler
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.exceptions import LockError, LockNotOwnedError, MasterDownError, ReadOnlyError

from docsgpt import beat_scheduler
from docsgpt.beat_scheduler import DocsGPTScheduler, standby_seconds


# What Redis answers while it is down, failing over, or a replica has lost its primary.
REDIS_OUTAGES = [
    RedisConnectionError("Connection refused"),
    RedisTimeoutError("Timeout reading from socket"),
    ReadOnlyError("You can't write against a read only replica."),
    MasterDownError("MASTERDOWN Link with MASTER is down and replica-serve-stale-data is set to 'no'."),
]


class FakeRedis:
    """The one lock key, with an expiry on a clock the test moves."""

    def __init__(self):
        self.now = 0.0
        self.token = None
        self.expires_at = 0.0

    def holder(self):
        return self.token if self.now < self.expires_at else None


class FakeLock:
    """redis-py's Lock with RedBeat's extend script: extend sets the expiry, and fails once the lock is gone."""

    def __init__(self, redis, timeout):
        self.redis = redis
        self.timeout = timeout
        self.token = None

    def acquire(self, blocking=True):
        assert blocking is False, "beat must not wait for the lock"
        if self.redis.holder() is not None:
            return False
        self.token = object()
        self.redis.token = self.token
        self.redis.expires_at = self.redis.now + self.timeout
        return True

    def extend(self, seconds):
        if self.token is None:
            raise LockError("Cannot extend an unlocked lock")
        if self.redis.holder() is not self.token:
            raise LockNotOwnedError("Cannot extend a lock that's no longer owned")
        self.redis.expires_at = self.redis.now + seconds
        return True


@pytest.fixture
def redis():
    return FakeRedis()


class FakeSchedule:
    """RedBeat's sorted set of entries, as whole-second due times, for the one read the scheduler makes."""

    def __init__(self):
        self.due_at = []
        self.error = None

    def zrangebyscore(self, key, min, max, start=None, num=None, withscores=False):
        assert key == "redbeat:test::schedule" and (start, num, withscores) == (0, 1, True)
        if self.error:
            raise self.error
        after = float(min.removeprefix("("))
        later = sorted(score for score in self.due_at if score > after)
        return [("redbeat:test:entry", later[0])] if later else []


@pytest.fixture
def schedule(monkeypatch):
    fake = FakeSchedule()
    monkeypatch.setattr(beat_scheduler, "get_redis", lambda app: fake)
    return fake


@pytest.fixture
def scheduler(monkeypatch, redis, schedule):
    app = Celery("beat-test", set_as_current=False)
    app.conf.redbeat_key_prefix = "redbeat:test:"
    sched = DocsGPTScheduler(app, lazy=True, lock_timeout=90)
    monkeypatch.setattr(sched, "_new_lock", lambda: FakeLock(redis, sched.lock_timeout))
    # No entries: RedBeat's own tick then just extends the lock and returns max_interval.
    monkeypatch.setattr(RedBeatScheduler, "schedule", property(lambda self: {}))
    return sched


def _schedule_must_not_be_read(monkeypatch):
    def fail(self):
        raise AssertionError("a beat without the lock sent tasks")

    monkeypatch.setattr(RedBeatScheduler, "schedule", property(fail))


@pytest.mark.unit
def test_the_first_tick_takes_the_lock(scheduler, redis):
    assert scheduler.tick() == scheduler.max_interval
    assert scheduler.holding_lock
    assert redis.holder() is scheduler.lock.token


@pytest.mark.unit
def test_a_beat_paused_past_its_lock_timeout_takes_the_lock_back(scheduler, redis, caplog):
    scheduler.tick()
    redis.now += 600  # the Mac slept for ten minutes; the lock expired

    assert scheduler.tick() == scheduler.max_interval

    assert scheduler.holding_lock
    assert redis.holder() is scheduler.lock.token
    assert "Lost the scheduler lock" in caplog.text


@pytest.mark.unit
def test_a_beat_whose_lock_another_took_stands_by(scheduler, redis, monkeypatch):
    scheduler.tick()
    redis.now += 600
    other = FakeLock(redis, 90)
    assert other.acquire(blocking=False)
    _schedule_must_not_be_read(monkeypatch)

    assert scheduler.tick() == standby_seconds(90, scheduler.max_interval) == 15

    assert not scheduler.holding_lock
    assert redis.holder() is other.token


@pytest.mark.unit
def test_a_lock_left_by_a_dead_beat_is_taken_once_it_expires(scheduler, redis, monkeypatch):
    dead = FakeLock(redis, 90)
    dead.acquire(blocking=False)
    redis.now += 80

    _schedule_must_not_be_read(monkeypatch)
    assert scheduler.tick() == 15
    assert not scheduler.holding_lock

    redis.now += 15
    monkeypatch.setattr(RedBeatScheduler, "schedule", property(lambda self: {}))
    assert scheduler.tick() == scheduler.max_interval
    assert scheduler.holding_lock


@pytest.mark.unit
@pytest.mark.parametrize("outage", REDIS_OUTAGES, ids=lambda exc: type(exc).__name__)
def test_redis_going_away_during_a_tick_stands_by(scheduler, monkeypatch, outage):
    scheduler.tick()

    def down(seconds):
        raise outage

    monkeypatch.setattr(scheduler.lock, "extend", down)
    _schedule_must_not_be_read(monkeypatch)

    assert scheduler.tick() == 15
    assert scheduler.holding_lock  # kept: the next tick extends it, or finds it lost and takes it back


@pytest.mark.unit
@pytest.mark.parametrize("outage", REDIS_OUTAGES, ids=lambda exc: type(exc).__name__)
def test_redis_going_away_while_reading_the_schedule_stands_by(scheduler, monkeypatch, outage):
    scheduler.tick()
    reads = []

    def down(self):
        reads.append(1)
        raise outage

    monkeypatch.setattr(RedBeatScheduler, "schedule", property(down))

    assert scheduler.tick() == 15
    assert reads == [1]
    assert scheduler.holding_lock

    # Redis is back: the next tick schedules again.
    monkeypatch.setattr(RedBeatScheduler, "schedule", property(lambda self: {}))
    assert scheduler.tick() == scheduler.max_interval


@pytest.mark.unit
def test_a_read_only_replica_during_failover_stands_by(scheduler, redis, monkeypatch):
    def read_only(blocking=True):
        raise ReadOnlyError("You can't write against a read only replica.")

    lock = FakeLock(redis, 90)
    monkeypatch.setattr(lock, "acquire", read_only)
    monkeypatch.setattr(scheduler, "_new_lock", lambda: lock)

    assert scheduler.tick() == 15
    assert not scheduler.holding_lock


@pytest.mark.unit
@pytest.mark.parametrize("outage", REDIS_OUTAGES, ids=lambda exc: type(exc).__name__)
def test_setup_schedule_waits_for_redis(scheduler, monkeypatch, outage):
    calls = []

    def setup(self):
        calls.append(1)
        if len(calls) < 8:
            raise outage

    sleeps = []
    monkeypatch.setattr(RedBeatScheduler, "setup_schedule", setup)
    monkeypatch.setattr(scheduler, "sleep", sleeps.append)

    scheduler.setup_schedule()

    assert len(calls) == 8
    assert sleeps == [1, 2, 4, 8, 16, 30, 30]  # doubling, capped at STARTUP_RETRY_MAX_SECONDS


# 2026-11-16 07:37:13.25 UTC: prod's beat sent its two 5-minute tasks, slept 300 s past a task due 3 s later,
# and lost its 90 s lock (error-review ledger #91).
NOW = datetime(2026, 11, 16, 7, 37, 13, 250000, tzinfo=timezone.utc)


@pytest.mark.unit
def test_a_tick_never_sleeps_past_the_next_entry(scheduler, schedule, monkeypatch):
    # RedBeat looks one entry ahead. When that entry is itself due it is sent, and the only intervals left are
    # the sent entries' own: here max_interval, as with no entries.
    monkeypatch.setattr(scheduler.app, "now", lambda: NOW)
    schedule.due_at = [NOW.timestamp() + 600, int(NOW.timestamp()) + 3]

    assert scheduler.tick() == pytest.approx(2.75)


@pytest.mark.unit
def test_a_tick_keeps_redbeats_interval_when_nothing_is_due_sooner(scheduler, schedule, monkeypatch):
    monkeypatch.setattr(scheduler.app, "now", lambda: NOW)
    schedule.due_at = [NOW.timestamp() + 600]

    assert scheduler.tick() == scheduler.max_interval


@pytest.mark.unit
def test_an_entry_due_this_second_is_left_to_redbeat(scheduler, schedule, monkeypatch):
    # Scores are whole seconds. RedBeat already read everything up to this second, so only later ones count.
    monkeypatch.setattr(scheduler.app, "now", lambda: NOW)
    schedule.due_at = [int(NOW.timestamp()), int(NOW.timestamp()) - 3600]

    assert scheduler.tick() == scheduler.max_interval


@pytest.mark.unit
def test_an_entry_due_in_a_second_the_tick_crossed_is_not_slept_past(scheduler, schedule, monkeypatch):
    # RedBeat read the schedule at 13.25 s, so it saw neither this entry nor (it peeks at one) the one after.
    # Sending took until 14.75 s, past the entry's whole second.
    clock = {"now": NOW}
    monkeypatch.setattr(scheduler.app, "now", lambda: clock["now"])

    def read_schedule(self):
        clock["now"] = NOW + timedelta(seconds=1.5)
        return {}

    monkeypatch.setattr(RedBeatScheduler, "schedule", property(read_schedule))
    schedule.due_at = [NOW.timestamp() + 600, int(NOW.timestamp()) + 1]

    # Overdue already: tick again at once, which reads it as due.
    assert scheduler.tick() == 0.0
    # That tick started in the entry's second, so it does not count the entry again, even one RedBeat
    # found not quite due by its exact time (left in place here): no spinning on 0.
    assert scheduler.tick() == scheduler.max_interval


@pytest.mark.unit
@pytest.mark.parametrize("outage", REDIS_OUTAGES, ids=lambda exc: type(exc).__name__)
def test_redis_going_away_while_reading_the_next_entry_stands_by(scheduler, schedule, outage):
    scheduler.tick()
    schedule.error = outage

    assert scheduler.tick() == 15
    assert scheduler.holding_lock


@pytest.mark.unit
def test_beat_init_no_longer_waits_for_the_lock(monkeypatch):
    get_redis = MagicMock()
    monkeypatch.setattr("redbeat.schedulers.get_redis", get_redis)
    service = MagicMock()
    service.scheduler.lock_key = "redbeat:test::lock"

    beat_init.send(sender=service)

    get_redis.assert_not_called()


@pytest.mark.unit
def test_celery_runs_this_scheduler():
    from docsgpt import celeryconfig

    assert symbol_by_name(celeryconfig.beat_scheduler) is beat_scheduler.DocsGPTScheduler


# An embedded beat (``worker -B``) that is forked inherits the worker's logging. One that is spawned (macOS)
# starts as a new interpreter with none, and Celery sets logging up only in the worker and in a standalone beat.


@pytest.fixture
def root_logger():
    """The root logger, put back as it was."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield root
    root.handlers = handlers
    root.setLevel(level)


@pytest.mark.unit
def test_an_embedded_beat_without_logging_gets_it_set_up(root_logger, monkeypatch):
    """The setup itself runs in the new-interpreter test below: run here, it would close pytest's own handlers."""
    setup_logging = MagicMock()
    monkeypatch.setattr("docsgpt.core.logging_config.setup_logging", setup_logging)
    root_logger.handlers = []

    beat_embedded_init.send(sender=MagicMock())

    setup_logging.assert_called_once_with()


@pytest.mark.unit
def test_an_embedded_beat_that_inherited_logging_keeps_it(root_logger, monkeypatch):
    """The forked beat on Linux: its handlers are the worker's, and are not replaced."""
    setup_logging = MagicMock()
    monkeypatch.setattr("docsgpt.core.logging_config.setup_logging", setup_logging)
    inherited = logging.NullHandler()
    root_logger.handlers = [inherited]

    beat_embedded_init.send(sender=MagicMock())

    setup_logging.assert_not_called()
    assert root_logger.handlers == [inherited]


@pytest.mark.unit
def test_beat_starting_on_its_own_does_not_touch_logging(root_logger, monkeypatch):
    """``beat_init`` fires in every beat, the standalone one included; only an embedded process gets the setup."""
    monkeypatch.setattr("redbeat.schedulers.get_redis", MagicMock())
    root_logger.handlers = []

    beat_init.send(sender=MagicMock())

    assert root_logger.handlers == []


@pytest.mark.unit
@pytest.mark.parametrize("embedded", [True, False])
def test_a_new_interpreter_logs_beat_lines_once_it_starts_as_an_embedded_beat(embedded):
    """What a spawned beat child has: the scheduler module, imported while its service starts, and nothing else."""
    script = (
        "import logging\n"
        "from celery.signals import beat_embedded_init\n"
        "import docsgpt.beat_scheduler\n"
        f"embedded = {embedded}\n"
        "if embedded:\n"
        "    beat_embedded_init.send(sender=None)\n"
        "logging.getLogger('celery.beat').info('beat: Acquired lock')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parent.parent,
        timeout=120,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    if embedded:
        assert "INFO in <string>: beat: Acquired lock" in done.stdout
    else:
        assert "Acquired lock" not in done.stdout + done.stderr


@pytest.mark.unit
def test_celery_makes_the_scheduler_before_it_announces_an_embedded_beat(monkeypatch):
    """The logging setup lives in the scheduler's module, which a spawned beat imports by making the scheduler.

    It is connected in time only because ``Service.start`` touches the scheduler before it sends
    ``beat_embedded_init``. Should Celery turn the two around, the spawned beat would go silent again; this
    fails instead.
    """
    from celery import beat

    events = []

    class RecordingService(beat.Service):
        @property
        def scheduler(self):
            events.append("scheduler")
            return MagicMock(max_interval=1)

    def announced(**kwargs):
        events.append("signal")

    monkeypatch.setattr(beat.platforms, "set_process_title", lambda *args, **kwargs: None)
    service = RecordingService(Celery("beat-order", set_as_current=False), remote_control=False)
    service._is_shutdown.set()  # start() returns before its first tick
    beat_embedded_init.connect(announced, weak=False)
    try:
        service.start(embedded_process=True)
    finally:
        beat_embedded_init.disconnect(announced)

    assert "signal" in events
    assert events.index("scheduler") < events.index("signal")


# An upgrade that replaces beat entries: the three per-frequency sync ticks became one (``schedule-due-syncs``).


class DictRedis:
    """Redis as RedBeat's ``setup_schedule`` uses it: hashes, one sorted set and one set, in dicts."""

    def __init__(self):
        self.hashes, self.zset, self.sets = {}, {}, {}

    def smembers(self, key):
        return set(self.sets.get(key, set()))

    def sadd(self, key, *members):
        self.sets.setdefault(key, set()).update(members)

    def srem(self, key, *members):
        self.sets.get(key, set()).difference_update(members)

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    def hsetnx(self, key, field, value):
        self.hashes.setdefault(key, {}).setdefault(field, value)

    def zadd(self, key, scores):
        self.zset.update(scores)

    def zrem(self, key, member):
        self.zset.pop(member, None)

    def delete(self, key):
        self.hashes.pop(key, None)

    def pipeline(self):
        return _Pipeline(self)


class _Pipeline:
    """Runs each command as it is given, and hands the results back from ``execute``."""

    def __init__(self, redis):
        self.redis, self.results = redis, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __getattr__(self, name):
        command = getattr(self.redis, name)
        return lambda *args, **kwargs: self.results.append(command(*args, **kwargs))

    def execute(self):
        results, self.results = self.results, []
        return results


def _beat(schedule, redis, monkeypatch):
    """A beat starting with ``schedule`` registered, on ``redis``."""
    import redbeat.schedulers

    app = Celery("beat-upgrade", set_as_current=False)
    app.conf.redbeat_key_prefix = "redbeat:test:"
    app.conf.redbeat_redis_url = "redis://unused"
    app.conf.beat_schedule = schedule
    monkeypatch.setattr(redbeat.schedulers, "get_redis", lambda app=None: redis)
    DocsGPTScheduler(app, lazy=True, lock_timeout=90).setup_schedule()


@pytest.mark.unit
def test_entries_a_release_no_longer_registers_are_dropped_from_redis_when_beat_starts(monkeypatch):
    """The three per-frequency sync ticks must not go on firing beside the one entry that replaced them."""
    from docsgpt import periodic_tasks

    redis = DictRedis()
    before = {
        f"schedule-syncs-{frequency}": {
            "task": "docsgpt.api.user.tasks.schedule_syncs", "schedule": every, "args": (frequency,),
        }
        for frequency, every in (("daily", timedelta(days=1)), ("weekly", timedelta(weeks=1)),
                                 ("monthly", timedelta(days=30)))
    }
    before["reconciliation"] = {"task": "docsgpt.api.user.tasks.reconciliation_task", "schedule": timedelta(seconds=30)}
    _beat(before, redis, monkeypatch)
    old_keys = {f"redbeat:test:schedule-syncs-{frequency}" for frequency in ("daily", "weekly", "monthly")}
    assert old_keys <= set(redis.hashes) and old_keys <= set(redis.zset)

    # This release's entries, as the config module's ``beat_schedule`` holds them.
    now = periodic_tasks.beat_schedule()
    _beat(now, redis, monkeypatch)

    # Gone from the entries, from the set beat reads what is due from, and from the names it tracks.
    assert not old_keys & set(redis.hashes) and not old_keys & set(redis.zset)
    assert not {name for name in redis.sets["redbeat:test::statics"] if name.startswith("schedule-syncs-")}
    assert "redbeat:test:schedule-due-syncs" in redis.hashes and "redbeat:test:schedule-due-syncs" in redis.zset
    # An entry both releases register is kept.
    assert "redbeat:test:reconciliation" in redis.hashes
