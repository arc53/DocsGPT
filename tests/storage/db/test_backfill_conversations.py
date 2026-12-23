"""``_backfill_conversations`` in ``scripts/db/backfill.py``: legacy chats and their agent's link token."""

from __future__ import annotations

import secrets
import sys
from pathlib import Path

from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from scripts.db.backfill import _backfill_conversations  # noqa: E402


class _Cursor(list):
    def batch_size(self, _n):
        return self

    def close(self):
        pass


class _Collection:
    def __init__(self, docs):
        self._docs = docs

    def find(self, *_args, **_kwargs):
        return _Cursor(self._docs)


def _oid() -> str:
    return secrets.token_hex(12)


def _run(conn, conversations):
    return _backfill_conversations(
        conn=conn, mongo_db={"conversations": _Collection(conversations)}, batch_size=10, dry_run=False
    )


def _chat(oid, name="Chat"):
    return {
        "_id": oid,
        "user": "eve",
        "name": name,
        "is_shared_usage": True,
        "shared_token": "link-token",
        "queries": [{"prompt": "q", "response": "a"}],
    }


def _stored(conn):
    rows = conn.execute(text("SELECT legacy_mongo_id, name, shared_token FROM conversations")).fetchall()
    return {oid: (name, token) for oid, name, token in rows}


def test_every_chat_on_an_agent_imports_without_its_link_copy(pg_conn):
    first, second = _oid(), _oid()
    _run(pg_conn, [_chat(first), _chat(second)])
    assert _stored(pg_conn) == {first: ("Chat", None), second: ("Chat", None)}


def test_a_rerun_keeps_a_copy_an_earlier_import_stored(pg_conn):
    oid = _oid()
    _run(pg_conn, [_chat(oid)])
    # An import by an earlier release kept the chat's copy of the link.
    pg_conn.execute(
        text("UPDATE conversations SET shared_token = 'link-token' WHERE legacy_mongo_id = :oid"), {"oid": oid}
    )
    _run(pg_conn, [_chat(oid, name="Renamed")])
    assert _stored(pg_conn) == {oid: ("Renamed", "link-token")}
