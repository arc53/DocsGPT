"""Alembic reads ``alembic.ini`` with the locale's encoding, so it has to stay ASCII."""

from pathlib import Path


def test_alembic_ini_is_ascii():
    (Path(__file__).resolve().parents[3] / "docsgpt" / "alembic.ini").read_bytes().decode("ascii")
