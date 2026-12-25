"""Who decides whether visuals are on: ``INLINE_VISUALS`` and the admin's stored choice."""

from __future__ import annotations

from contextlib import contextmanager

import pytest
from pydantic import ValidationError

from docsgpt.core.settings import Settings, settings
from docsgpt.storage.db.repositories.app_metadata import AppMetadataRepository
from docsgpt.visuals import mode


@pytest.fixture
def db(pg_conn, monkeypatch):
    """The module reads the test database, through a cache that starts empty."""
    reads = []

    @contextmanager
    def readonly():
        reads.append(1)
        yield pg_conn

    monkeypatch.setattr(mode, "db_readonly", readonly)
    monkeypatch.setattr(settings, "INLINE_VISUALS", "off")
    mode.invalidate()
    pg_conn.reads = reads
    return pg_conn


@pytest.mark.unit
class TestSetting:
    def test_visuals_ship_switched_off(self):
        assert Settings.model_fields["INLINE_VISUALS"].default == "off"

    @pytest.mark.parametrize("value", ["on", "no_scripts", "off"])
    def test_the_three_values(self, value):
        assert Settings(INLINE_VISUALS=value).INLINE_VISUALS == value

    def test_any_other_value_stops_the_start(self):
        with pytest.raises(ValidationError):
            Settings(INLINE_VISUALS="yes")


@pytest.mark.unit
class TestMode:
    def test_the_setting_decides_until_an_admin_chose(self, db, monkeypatch):
        monkeypatch.setattr(settings, "INLINE_VISUALS", "on")
        assert mode.read(db) == mode.current() == "on"

    def test_the_admins_choice_wins(self, db):
        mode.save(db, "no_scripts")
        assert mode.read(db) == mode.current() == "no_scripts"

    def test_a_stored_value_this_version_does_not_know_falls_back(self, db):
        AppMetadataRepository(db).set(mode.KEY, "sparkles")
        assert mode.current() == "off"

    def test_a_process_reads_once_per_ttl(self, db, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(mode.time, "monotonic", lambda: now[0])
        assert mode.current() == "off"
        mode.save(db, "on")
        assert mode.current() == "off" and len(db.reads) == 1
        now[0] += mode.TTL_SECONDS
        assert mode.current() == "on" and len(db.reads) == 2

    def test_a_read_failure_keeps_the_last_choice(self, db, monkeypatch):
        mode.save(db, "on")
        assert mode.current() == "on"

        def down():
            raise RuntimeError("no database")

        monkeypatch.setattr(mode, "db_readonly", down)
        mode.invalidate()
        assert mode.current() == "on"


@pytest.mark.unit
def test_the_web_app_reads_the_mode_from_the_config(monkeypatch):
    from docsgpt.app import app

    monkeypatch.setattr("docsgpt.visuals.mode._mode", "no_scripts")
    assert app.test_client().get("/api/config").get_json()["visuals"] == "no_scripts"
