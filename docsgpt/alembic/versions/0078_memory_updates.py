"""0078 memory updates — what an agent's automatic memory writers still have to read, and what they saved.

``memory_updates`` is both the queue and the record of the background memory writers (``docsgpt/memory``). A row is
inserted in the transaction that saves a finished answer (``trigger`` ``turn``), or before a compression summarizes
messages (``compression``), and holds the original text to read in ``source``, so nothing depends on the Celery
message or on the summary:

* ``source``: the text, in parts read one model call at a time; ``next_part`` counts the parts already saved from.
  Emptied once the row is finished. Deleting the conversation or the agent deletes the row, and its text with it.
* ``dedupe_key``: one row per turn, and per set of compressed messages; ``message_ids`` are the messages it holds.
* ``status``, ``attempts``, ``run_after``, ``lease_until`` and ``lease_token``: the bounded retries, and the lease a
  worker holds while it reads. The beat sweep queues a pending row, or one whose lease ran out, again.
* ``changes``: the memory files it created or updated and the start of what it saved, for Activity.
* ``payer_id``, ``run_kind`` and ``team_id``: the billing of the turn it came from.

It also adds the ``memory_search`` action to the Memory tools already saved: a tool's row keeps the actions it was
created with, so without this only new Memory tools would offer it. A row that has the action is left as it is.

Idempotent both ways. The downgrade removes the action again, drops the table, and takes the ``memory`` block out of
the agents' config: an older version refuses to save an agent that has it.

Revision ID: 0078_memory_updates
Revises: 0077_discovered_topics
"""

import json

from alembic import op
from sqlalchemy import text

revision = "0078_memory_updates"
down_revision = "0077_discovered_topics"
branch_labels = None
depends_on = None

#: The action as ``transform_actions`` stores it (``MemoryTool.get_actions_metadata``), frozen here.
SEARCH_ACTION = {
    "name": "memory_search",
    "description": (
        "Search the saved memory files with a plain-language query and get the best matching snippets with their "
        "paths. Use it when you don't know which file holds something; open a file with memory_view."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "What to look for, in plain words (e.g., preferred programming language).",
                "filled_by_llm": True,
                "value": "",
            },
            "limit": {
                "type": "integer",
                "description": "Most files to return, 1 to 20 (default 5).",
                "filled_by_llm": True,
                "value": "",
            },
        },
        "required": ["query"],
    },
    "active": True,
}


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS memory_updates (
            id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id         text NOT NULL,
            agent_id        uuid NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
            tool_id         uuid NOT NULL,
            conversation_id uuid REFERENCES conversations(id) ON DELETE CASCADE,
            message_ids     text[] NOT NULL DEFAULT '{}',
            trigger         text NOT NULL,
            dedupe_key      text NOT NULL,
            source          jsonb NOT NULL DEFAULT '[]'::jsonb,
            next_part       integer NOT NULL DEFAULT 0,
            status          text NOT NULL DEFAULT 'pending',
            attempts        integer NOT NULL DEFAULT 0,
            run_after       timestamptz NOT NULL DEFAULT now(),
            lease_token     uuid,
            lease_until     timestamptz,
            changes         jsonb NOT NULL DEFAULT '[]'::jsonb,
            error           text,
            payer_id        text,
            run_kind        text,
            team_id         uuid,
            created_at      timestamptz NOT NULL DEFAULT now(),
            started_at      timestamptz,
            finished_at     timestamptz,
            CONSTRAINT memory_updates_dedupe_uidx UNIQUE (dedupe_key),
            CONSTRAINT memory_updates_trigger_chk CHECK (trigger IN ('turn', 'compression')),
            CONSTRAINT memory_updates_status_chk CHECK (status IN ('pending', 'processing', 'completed', 'failed'))
        );
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS memory_updates_open_idx ON memory_updates (run_after) "
        "WHERE status IN ('pending', 'processing');"
    )
    op.execute("CREATE INDEX IF NOT EXISTS memory_updates_scope_idx ON memory_updates (user_id, tool_id, created_at);")
    op.execute("CREATE INDEX IF NOT EXISTS memory_updates_conversation_idx ON memory_updates (conversation_id);")
    op.execute("CREATE INDEX IF NOT EXISTS memory_updates_agent_idx ON memory_updates (agent_id);")
    op.get_bind().execute(
        text(
            """
            UPDATE user_tools
            SET actions = actions || jsonb_build_array(CAST(:action AS jsonb))
            WHERE name = 'memory' AND jsonb_typeof(actions) = 'array' AND jsonb_array_length(actions) > 0
              AND NOT EXISTS (
                  SELECT 1 FROM jsonb_array_elements(actions) a WHERE a ->> 'name' = 'memory_search'
              )
            """
        ),
        {"action": json.dumps(SEARCH_ACTION)},
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE user_tools
        SET actions = COALESCE(
            (SELECT jsonb_agg(a ORDER BY position)
             FROM jsonb_array_elements(actions) WITH ORDINALITY AS t(a, position)
             WHERE a ->> 'name' IS DISTINCT FROM 'memory_search'),
            '[]'::jsonb
        )
        WHERE name = 'memory' AND jsonb_typeof(actions) = 'array'
          AND EXISTS (SELECT 1 FROM jsonb_array_elements(actions) a WHERE a ->> 'name' = 'memory_search');
        """
    )
    op.execute("UPDATE agents SET config = config - 'memory' WHERE config ? 'memory';")
    op.execute("DROP TABLE IF EXISTS memory_updates;")
