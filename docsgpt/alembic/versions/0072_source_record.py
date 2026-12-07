"""0072 source record — each field of a source row means one thing.

* ``sources.tokens`` becomes ``BIGINT``: it was text, so sorting by it was
  lexical ("999" above "1200"). A stored whole number (or one with a decimal
  part, rounded) converts; anything else, empty text included, becomes NULL,
  which reads as "not counted yet" until the next ingest, sync or reingest.
* ``sources.chunk_count`` and ``sources.byte_size``: how many chunks the
  index holds and the UTF-8 bytes of their text. NULL for an existing row
  until its next ingest, sync or reingest counts them; chunk edits adjust
  them from then on.
* ``sources.description``: a note the owner writes about the source.
* ``sources.retriever`` goes: it copied ``config.retrieval.retriever``, went
  stale when GraphRAG was turned on (which writes only the config), and the
  answer path read the stale copy. The config is the only record now; a
  retriever other than ``classic`` that only the column held (a connector
  upload could set one) is copied into ``config.retrieval.retriever`` first.
* ``sources.credential_mode`` goes: nothing ever set it on a source (only
  tools have a per-share mode), so every row held the default.
* ``sources.language`` stays for later use but is cleared: it held the
  source's name at creation, not a language.
* The ``updated_at`` trigger of ``sources`` stops moving the date for
  operational writes: a change only to ``metadata`` (sync slots, failure
  counters, OCR tallies), ``date`` (the last sync), ``sync_manifest`` or
  ``remote_files`` keeps it. A writer that sets ``updated_at`` itself now
  wins (before, the trigger overwrote it).
* ``app_metadata.key`` compares bytes (the ``C`` collation): the boot check of
  the server's C library reads and writes its marker through
  ``app_metadata_pkey`` before it rebuilds any index, so that index's order
  must not depend on the libc. Changing the collation rebuilds the index; the
  table is not rewritten.

Idempotent both ways. Downgrade puts the columns back (``retriever`` filled
from the config, ``language`` from the name, ``tokens`` as text), drops the
new ones and restores the generic trigger.

Revision ID: 0072_source_record
Revises: 0071_cost_limit_precision
"""

import sqlalchemy as sa
from alembic import op

revision = "0072_source_record"
down_revision = "0071_cost_limit_precision"
branch_labels = None
depends_on = None

#: Columns whose change alone leaves ``sources.updated_at`` where it was.
OPERATIONAL_COLUMNS = ("updated_at", "date", "metadata", "sync_manifest", "remote_files")

# A whole number, optionally with a decimal part, of at most 18 digits (it fits a BIGINT).
_NUMBER = "^[0-9]{1,18}([.][0-9]*)?$"


def _column_type(column: str):
    """Return the data type of ``sources.<column>``, or None when it doesn't exist."""
    return op.get_bind().execute(
        sa.text(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'sources' AND column_name = :column"
        ),
        {"column": column},
    ).scalar()


def _app_metadata_key_collation() -> str:
    """Return the collation of ``app_metadata.key`` (``default`` when it uses the database's)."""
    return op.get_bind().execute(
        sa.text(
            "SELECT c.collname FROM pg_attribute a JOIN pg_collation c ON c.oid = a.attcollation "
            "WHERE a.attrelid = 'app_metadata'::regclass AND a.attname = 'key'"
        )
    ).scalar()


def upgrade() -> None:
    """Make ``sources`` honest: typed counts, a description, no duplicate fields, operational writes undated."""
    if _column_type("tokens") == "text":
        op.execute(
            "ALTER TABLE sources ALTER COLUMN tokens TYPE BIGINT USING CASE "
            f"WHEN btrim(tokens) ~ '{_NUMBER}' THEN round(CAST(btrim(tokens) AS numeric))::bigint "
            "ELSE NULL END"
        )
    op.execute(
        "ALTER TABLE sources "
        "ADD COLUMN IF NOT EXISTS description TEXT, "
        "ADD COLUMN IF NOT EXISTS chunk_count INTEGER, "
        "ADD COLUMN IF NOT EXISTS byte_size BIGINT"
    )
    op.execute("ALTER TABLE sources DROP CONSTRAINT IF EXISTS sources_credential_mode_chk")
    op.execute("ALTER TABLE sources DROP COLUMN IF EXISTS credential_mode")

    skipped = ", ".join(f"'{column}'" for column in OPERATIONAL_COLUMNS)
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION sources_set_updated_at() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.updated_at IS DISTINCT FROM OLD.updated_at THEN
                RETURN NEW;
            END IF;
            IF (to_jsonb(NEW) - ARRAY[{skipped}]) IS DISTINCT FROM (to_jsonb(OLD) - ARRAY[{skipped}]) THEN
                NEW.updated_at = now();
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS sources_set_updated_at ON sources")
    op.execute(
        "CREATE TRIGGER sources_set_updated_at BEFORE UPDATE ON sources "
        "FOR EACH ROW EXECUTE FUNCTION sources_set_updated_at()"
    )
    # A cleanup, not a change anyone made: the date stays where it was.
    op.execute("ALTER TABLE sources DISABLE TRIGGER sources_set_updated_at")
    op.execute("UPDATE sources SET language = NULL WHERE language IS NOT NULL")
    if _column_type("retriever") is not None:
        # The config wins where it names one; a ``retrieval`` that is no object is replaced.
        op.execute(
            """
            UPDATE sources SET config = jsonb_set(
                CASE WHEN jsonb_typeof(config) = 'object' THEN config ELSE '{}'::jsonb END,
                '{retrieval}',
                CASE WHEN jsonb_typeof(config -> 'retrieval') = 'object' THEN config -> 'retrieval'
                     ELSE '{}'::jsonb END || jsonb_build_object('retriever', btrim(retriever))
            )
            WHERE btrim(COALESCE(retriever, '')) NOT IN ('', 'classic')
              AND COALESCE(config -> 'retrieval' ->> 'retriever', '') = ''
            """
        )
        op.execute("ALTER TABLE sources DROP COLUMN retriever")
    op.execute("ALTER TABLE sources ENABLE TRIGGER sources_set_updated_at")
    if _app_metadata_key_collation() != "C":
        op.execute('ALTER TABLE app_metadata ALTER COLUMN key TYPE text COLLATE "C"')


def downgrade() -> None:
    """Put back ``retriever``, ``credential_mode``, text ``tokens``, the generic trigger and libc-ordered keys."""
    if _app_metadata_key_collation() != "default":
        op.execute('ALTER TABLE app_metadata ALTER COLUMN key TYPE text COLLATE "default"')
    op.execute("DROP TRIGGER IF EXISTS sources_set_updated_at ON sources")
    op.execute("DROP FUNCTION IF EXISTS sources_set_updated_at()")
    op.execute(
        "ALTER TABLE sources ADD COLUMN IF NOT EXISTS credential_mode TEXT NOT NULL DEFAULT 'owner' "
        "CONSTRAINT sources_credential_mode_chk CHECK (credential_mode IN ('owner', 'member'))"
    )
    if _column_type("retriever") is None:
        op.execute("ALTER TABLE sources ADD COLUMN retriever TEXT")
        op.execute("UPDATE sources SET retriever = COALESCE(config -> 'retrieval' ->> 'retriever', 'classic')")
    op.execute("UPDATE sources SET language = name WHERE language IS NULL")
    op.execute(
        "ALTER TABLE sources "
        "DROP COLUMN IF EXISTS description, "
        "DROP COLUMN IF EXISTS chunk_count, "
        "DROP COLUMN IF EXISTS byte_size"
    )
    if _column_type("tokens") == "bigint":
        op.execute("ALTER TABLE sources ALTER COLUMN tokens TYPE TEXT USING CAST(tokens AS text)")
    op.execute(
        "CREATE TRIGGER sources_set_updated_at BEFORE UPDATE ON sources "
        "FOR EACH ROW WHEN (OLD.* IS DISTINCT FROM NEW.*) EXECUTE FUNCTION set_updated_at()"
    )
