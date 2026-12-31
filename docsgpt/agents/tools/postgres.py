import logging

import psycopg

from docsgpt.agents.tools.action_contracts import arr, contract, obj, scalar
from docsgpt.agents.tools.base import Tool
from docsgpt.connectors.postgres import InvalidPostgresConnection, connection_params

logger = logging.getLogger(__name__)


class PostgresTool(Tool):
    """
    PostgreSQL Database Tool
    A tool for connecting to a PostgreSQL database using a connection string,
    executing SQL queries, and retrieving schema information.
    """

    def __init__(self, config):
        self.config = config
        self.connection_string = config.get("token", "")

    def execute_action(self, action_name: str, **kwargs: object) -> dict:
        """Run an action with the current connection settings and return a tool result."""
        actions = {
            "postgres_execute_sql": self._execute_sql,
            "postgres_get_schema": self._get_schema,
        }
        if action_name not in actions:
            raise ValueError(f"Unknown action: {action_name}")
        try:
            return actions[action_name](**kwargs)
        except InvalidPostgresConnection as exc:
            return {"status_code": 400, "message": str(exc), "error": str(exc)}

    def _execute_sql(self, sql_query: str) -> dict:
        """
        Executes an SQL query against the PostgreSQL database using a connection string.
        """
        conn = None
        try:
            conn = psycopg.connect(**connection_params(self.connection_string))
            cur = conn.cursor()
            cur.execute(sql_query)
            conn.commit()

            if cur.description is not None or sql_query.strip().lower().startswith("select"):
                column_names = (
                    [desc[0] for desc in cur.description] if cur.description else []
                )
                results = []
                rows = cur.fetchall()
                for row in rows:
                    results.append(dict(zip(column_names, row)))
                response_data = {"data": results, "column_names": column_names}
            else:
                row_count = cur.rowcount
                response_data = {
                    "message": f"Query executed successfully, {row_count} rows affected."
                }

            cur.close()
            return {
                "status_code": 200,
                "message": "SQL query executed successfully.",
                "response_data": response_data,
            }

        except psycopg.Error as exc:
            logger.error("PostgreSQL execute_sql failed (%s)", type(exc).__name__)
            return {
                "status_code": 500,
                "message": "Failed to execute SQL query.",
                "error": "Database error. Check the connection and query.",
            }
        finally:
            if conn:
                conn.close()

    def _get_schema(self, db_name: str | None = None) -> dict:
        """
        Retrieves the schema of the PostgreSQL database using a connection string.

        The database is the one the connection string names. ``db_name`` is
        accepted and ignored: tools saved before it was dropped from the
        schema still ask the model for it.
        """
        conn = None
        try:
            conn = psycopg.connect(**connection_params(self.connection_string))
            cur = conn.cursor()

            cur.execute(
                """
                SELECT
                    table_name,
                    column_name,
                    data_type,
                    column_default,
                    is_nullable
                FROM
                    information_schema.columns
                WHERE
                    table_schema = 'public'
                ORDER BY
                    table_name,
                    ordinal_position;
            """
            )

            schema_data = {}
            for row in cur.fetchall():
                table_name, column_name, data_type, column_default, is_nullable = row
                if table_name not in schema_data:
                    schema_data[table_name] = []
                schema_data[table_name].append(
                    {
                        "column_name": column_name,
                        "data_type": data_type,
                        "column_default": column_default,
                        "is_nullable": is_nullable,
                    }
                )

            cur.close()
            return {
                "status_code": 200,
                "message": "Database schema retrieved successfully.",
                "schema": schema_data,
            }

        except psycopg.Error as exc:
            logger.error("PostgreSQL get_schema failed (%s)", type(exc).__name__)
            return {
                "status_code": 500,
                "message": "Failed to retrieve database schema.",
                "error": "Database error. Check the connection and schema permissions.",
            }
        finally:
            if conn:
                conn.close()

    action_contracts = {
        "postgres_execute_sql": contract(
            obj(
                {
                    "status_code": scalar("integer", "200 on success, 400 for invalid settings, 500 on DB error."),
                    "message": scalar("string"),
                    "response_data": obj(
                        {
                            "data": arr(scalar("object", "One row: column name to value."), "Rows of a SELECT."),
                            "column_names": arr(scalar("string"), "Columns of a SELECT."),
                            "message": scalar("string", "Rows affected, for any other statement."),
                        },
                        description="Only on success.",
                    ),
                    "error": scalar("string", "Only on a settings or database error."),
                },
                required=["status_code", "message"],
            ),
            read_only=False,
        ),
        "postgres_get_schema": contract(
            obj(
                {
                    "status_code": scalar("integer", "200 on success, 400 for invalid settings, 500 on DB error."),
                    "message": scalar("string"),
                    "schema": {
                        "type": "object",
                        "description": "Table name to its columns, for the public schema; only on success.",
                        "additionalProperties": arr(
                            obj(
                                {
                                    "column_name": scalar("string"),
                                    "data_type": scalar("string"),
                                    "column_default": scalar(["string", "null"]),
                                    "is_nullable": scalar("string", "YES or NO."),
                                }
                            )
                        ),
                    },
                    "error": scalar("string", "Only on a settings or database error."),
                },
                required=["status_code", "message"],
            ),
            read_only=True,
        ),
    }

    def get_actions_metadata(self):
        return [
            {
                "name": "postgres_execute_sql",
                "access": "write",
                "description": (
                    "Execute an SQL query against the PostgreSQL database and return the results. "
                    "Use this tool to interact with the database, e.g., retrieve specific data or perform updates. "
                    "Only SELECT queries will return data, other queries will return execution status."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "sql_query": {
                            "type": "string",
                            "description": "The SQL query to execute.",
                        },
                    },
                    "required": ["sql_query"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "postgres_get_schema",
                "access": "read",
                "description": (
                    "Retrieve the schema of the PostgreSQL database, including tables and their columns. "
                    "Use this to understand the database structure before executing queries."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
        ]

    def get_config_requirements(self):
        return {
            "token": {
                "type": "string",
                "label": "Connection String",
                "description": "PostgreSQL database connection string",
                "required": True,
                "secret": True,
                "order": 1,
            },
        }

