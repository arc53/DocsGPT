"""0076 discovered topics — Insights groups an agent's questions into topics nobody had to name first.

The analytics discovery task (``docsgpt/analytics/discover.py``) embeds each real user question of an agent with
analytics on, groups similar ones every few days and keeps each group's id from one grouping to the next:

* ``discovered_questions``: one row per embedded user message (``embedding``, a pgvector ``vector``, and
  ``prompt_hash``, the md5 of the text it was made from, so a question rewritten in place is embedded again), with
  the topic it was put in (``topic_id``, NULL for none) and how close it was (``similarity``). ``occurred_at`` is the
  message's time; the weekly counts and the retention cleanup read it. Deleting the message, its conversation or the
  agent deletes the row; deleting a topic leaves its questions without one.
* ``discovered_topics``: one row per group: its centre (``centroid``), the name and description the drafting model
  gave it (NULL until named), when it was first and last seen, and, once someone promoted it into the agent's own
  topics, the id it got there.
* ``discovery_runs``: per agent, when its questions were last grouped and with which model.

Every vector column is the plain ``vector`` type, without a dimension: the model is a setting, and a row of another
model is never compared (each row names its ``model``). The similarity maths runs in numpy, a few thousand rows per
agent, so no vector index is needed.

The tables need the ``vector`` extension. The migration creates it unless it is there (as 0074 does ``pg_trgm``);
an extension kept in another schema (a managed service's ``extensions``) is used where it is. When it cannot be
created (the server has no pgvector, or the role may not), the upgrade goes on without the tables and logs a warning:
discovered topics stay off, and the rest of Insights works. To add them later, install pgvector, then
``alembic downgrade 0075_device_settings_revision`` and ``upgrade head`` (the downgrade only drops these tables).

Idempotent both ways; downgrade drops the tables and leaves the extension, which the pgvector store may use.

Revision ID: 0076_discovered_topics
Revises: 0075_device_settings_revision
"""

import logging

from alembic import op

revision = "0076_discovered_topics"
down_revision = "0075_device_settings_revision"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

EXTENSION = "vector"


def _scalar(sql: str, **params):
    """One value of ``sql``."""
    from sqlalchemy import text

    return op.get_bind().execute(text(sql), params).scalar()


def _extension_schema():
    """The schema the extension is installed in; None when it is not installed in this database."""
    return _scalar(
        "SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = :name",
        name=EXTENSION,
    )


def _skip(reason: str) -> None:
    """Warn that the tables are left out, and say how to add them."""
    logger.warning(
        "Not creating the discovered topics tables: %s. Insights works without them, but does not group an "
        "agent's questions into discovered topics. To add them, install pgvector on the PostgreSQL server, then "
        "run: alembic downgrade 0075_device_settings_revision; alembic upgrade head.",
        reason,
    )


def upgrade() -> None:
    schema = _extension_schema()
    if schema is None:
        available = _scalar("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = :name)",
                            name=EXTENSION)
        if not available:
            _skip(f"the {EXTENSION} extension (pgvector) is not installed on the PostgreSQL server")
            return
        # A failure here (no CREATE on the database, a managed service that does not allow it) must not stop the
        # upgrade: the savepoint keeps the migration's transaction usable, and the check after it decides.
        op.execute(
            f"""
            DO $$ BEGIN
                CREATE EXTENSION IF NOT EXISTS {EXTENSION};
            EXCEPTION WHEN OTHERS THEN
                RAISE WARNING 'could not create the {EXTENSION} extension: %', SQLERRM;
            END $$
            """
        )
        schema = _extension_schema()
        if schema is None:
            _skip(f"this role may not create the {EXTENSION} extension")
            return
    vector = _scalar("SELECT quote_ident(:schema) || '.vector'", schema=schema)
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS discovered_topics (
            id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            agent_id          uuid NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
            model             text NOT NULL,
            centroid          {vector} NOT NULL,
            name              text,
            description       text,
            questions         integer NOT NULL DEFAULT 0,
            conversations     integer NOT NULL DEFAULT 0,
            name_attempts     integer NOT NULL DEFAULT 0,
            first_seen        timestamptz NOT NULL DEFAULT now(),
            last_seen         timestamptz NOT NULL DEFAULT now(),
            named_at          timestamptz,
            promoted_topic_id text,
            promoted_at       timestamptz,
            created_at        timestamptz NOT NULL DEFAULT now(),
            updated_at        timestamptz NOT NULL DEFAULT now()
        );
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS discovered_topics_agent_idx ON discovered_topics (agent_id);")
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS discovered_questions (
            message_id      uuid PRIMARY KEY REFERENCES conversation_messages(id) ON DELETE CASCADE,
            conversation_id uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            agent_id        uuid NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
            model           text NOT NULL,
            embedding       {vector} NOT NULL,
            prompt_hash     text NOT NULL,
            topic_id        uuid REFERENCES discovered_topics(id) ON DELETE SET NULL,
            similarity      real,
            occurred_at     timestamptz NOT NULL,
            created_at      timestamptz NOT NULL DEFAULT now()
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS discovered_questions_agent_time_idx "
        "ON discovered_questions (agent_id, occurred_at);"
    )
    op.execute("CREATE INDEX IF NOT EXISTS discovered_questions_topic_idx ON discovered_questions (topic_id);")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS discovery_runs (
            agent_id   uuid PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
            model      text NOT NULL,
            grouped_at timestamptz NOT NULL,
            questions  integer NOT NULL DEFAULT 0
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS discovery_runs;")
    op.execute("DROP TABLE IF EXISTS discovered_questions;")
    op.execute("DROP TABLE IF EXISTS discovered_topics;")
