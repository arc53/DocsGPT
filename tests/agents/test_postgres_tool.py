"""Tests for docsgpt/agents/tools/postgres.py"""

import ipaddress
import os
from unittest.mock import MagicMock, patch

import psycopg
import pytest

from docsgpt.agents.tools.postgres import PostgresTool
from docsgpt.core.settings import settings
from docsgpt.security.safe_url import UnsafeUserUrlError, validate_user_base_url


@pytest.fixture
def tool():
    return PostgresTool(config={"token": "postgresql://user:pass@93.184.216.34/testdb"})


@pytest.mark.unit
class TestPostgresConnection:
    """Both actions apply the same connection settings to saved tools."""

    @pytest.mark.parametrize("token", [
        None, "", "invalid", "postgresql:///sample", "postgresql://reader@localhost/db",
        "postgresql://reader@93.184.216.34:65536/db", "postgresql://reader@93.184.216.34/db?sslmode=unknown",
        "postgresql://reader@93.184.216.34/db?channel_binding=unknown",
        "postgresql://reader@10.0.0.1/db", "postgresql://reader@[::1]/db",
        "postgresql://reader@%2Ftmp/db", "postgresql://reader@93.184.216.34,10.0.0.1/db",
        "postgresql://reader@93.184.216.34/db?hostaddr=127.0.0.1",
        "postgresql://reader@93.184.216.34/db?sslkey=example",
        "postgresql://reader@93.184.216.34/db?service=example",
        "postgresql://reader@93.184.216.34/db?passfile=example",
        "postgresql://reader@93.184.216.34/db?connect_timeout=0",
        "host=93.184.216.34 user=reader dbname=db passfile=example",
    ])
    @pytest.mark.parametrize("action, args", [
        ("postgres_execute_sql", {"sql_query": "SELECT 1"}), ("postgres_get_schema", {}),
    ])
    def test_invalid_settings_stop_before_connect(self, token, action, args, monkeypatch):
        monkeypatch.setattr(settings, "POSTGRES_TOOL_ALLOWED_HOSTS", [])
        with patch("psycopg.connect") as connect:
            result = PostgresTool({"token": token}).execute_action(action, **args)
        connect.assert_not_called()
        assert result["status_code"] == 400
        assert "reader" not in str(result)

    def test_resolves_again_for_every_call(self, monkeypatch):
        monkeypatch.setattr(settings, "POSTGRES_TOOL_ALLOWED_HOSTS", [])
        public = ipaddress.ip_address("93.184.216.34")
        private = ipaddress.ip_address("10.0.0.1")
        tool = PostgresTool({"token": "postgres://reader:p%40ss@db.example:5433/testdb?sslmode=verify-full"})
        with patch("docsgpt.security.safe_url._resolve", side_effect=[[public], [public, private]]), \
                patch("psycopg.connect") as connect:
            assert tool.execute_action("postgres_get_schema")["status_code"] == 200
            assert tool.execute_action("postgres_get_schema")["status_code"] == 400
        connect.assert_called_once()
        assert not connect.call_args.args
        params = connect.call_args.kwargs
        assert params["host"] == "db.example" and params["hostaddr"] == str(public)
        assert params["user"] == "reader" and params["password"] == "p@ss"
        assert str(params["port"]) == "5433" and params["dbname"] == "testdb"
        assert params["sslmode"] == "verify-full" and params["passfile"] == os.devnull
        assert params["sslcertmode"] == "disable"

    @pytest.mark.parametrize("variable, value", [
        ("PGSERVICE", "local"), ("PGHOSTADDR", "93.184.216.35"), ("PGGSSENCMODE", "require"),
        ("PGSSLCERTMODE", "require"), ("PGREQUIREAUTH", "gss"), ("PGREQUIREAUTH", "password,!md5"),
    ])
    def test_incompatible_worker_settings_stop_before_connect(self, tool, variable, value, monkeypatch):
        monkeypatch.setenv(variable, value)
        with patch("psycopg.connect") as connect:
            assert tool.execute_action("postgres_get_schema")["status_code"] == 400
        connect.assert_not_called()

    @pytest.mark.parametrize("policy, expected", [
        ("scram-sha-256", "scram-sha-256"),
        ("!none,!md5", "password,scram-sha-256"),
        ("gss,scram-sha-256", "scram-sha-256"),
    ])
    def test_worker_sign_in_methods_are_respected(self, tool, policy, expected, monkeypatch):
        monkeypatch.setenv("PGREQUIREAUTH", policy)
        with patch("psycopg.connect") as connect:
            assert tool.execute_action("postgres_get_schema")["status_code"] == 200
            assert connect.call_args.kwargs["require_auth"] == expected

    @pytest.mark.parametrize("variable, value", [("PGDATABASE", "reports"), ("PGPORT", "6543")])
    def test_explicit_destination_required_for_worker_overrides(self, variable, value, monkeypatch):
        monkeypatch.setenv(variable, value)
        with patch("psycopg.connect") as connect:
            implicit = PostgresTool({"token": "postgresql://reader@93.184.216.34"})
            result = implicit.execute_action("postgres_execute_sql", sql_query="SELECT 1")
            assert result["status_code"] == 400
            assert value not in str(result)
            connect.assert_not_called()
            explicit = PostgresTool({"token": "postgresql://reader@93.184.216.34:5433/testdb"})
            assert explicit.execute_action("postgres_get_schema")["status_code"] == 200
            assert connect.call_args.kwargs["dbname"] == "testdb"
            assert connect.call_args.kwargs["port"] == "5433"

    def test_operator_selected_network(self, monkeypatch):
        monkeypatch.setattr(settings, "SAFE_URL_ALLOWED_HOSTS", ["10.0.1.0/24"])
        monkeypatch.setattr(settings, "POSTGRES_TOOL_ALLOWED_HOSTS", ["10.0.0.0/24"])
        tool = PostgresTool({"token": "postgresql://reader@10.0.0.5/db"})
        other = PostgresTool({"token": "postgresql://reader@10.0.1.5/db"})
        with patch("psycopg.connect") as connect:
            assert tool.execute_action("postgres_get_schema")["status_code"] == 200
            assert other.execute_action("postgres_get_schema")["status_code"] == 400
        connect.assert_called_once()
        assert connect.call_args.kwargs["hostaddr"] == "10.0.0.5"
        with pytest.raises(UnsafeUserUrlError):
            validate_user_base_url("https://10.0.0.5")

    @pytest.mark.parametrize("mode, expected", [(None, "require"), ("prefer", "require"),
                                                 ("verify-ca", "verify-ca"), ("verify-full", "verify-full")])
    def test_transport_keeps_stronger_client_settings(self, tool, mode, expected, monkeypatch):
        monkeypatch.setenv("PGGSSENCMODE", "prefer")
        monkeypatch.delenv("PGSSLMODE", raising=False)
        if mode:
            monkeypatch.setenv("PGSSLMODE", mode)
        with patch("psycopg.connect") as connect:
            assert tool.execute_action("postgres_get_schema")["status_code"] == 200
            assert connect.call_args.kwargs["sslmode"] == expected

    def test_plaintext_needs_operator_opt_in(self, monkeypatch):
        monkeypatch.delenv("PGSSLMODE", raising=False)
        tool = PostgresTool({"token": "postgresql://reader@93.184.216.34/db?sslmode=disable"})
        with patch("psycopg.connect") as connect:
            assert tool.execute_action("postgres_get_schema")["status_code"] == 400
            connect.assert_not_called()
            monkeypatch.setattr(settings, "POSTGRES_TOOL_REQUIRE_TLS", False)
            assert tool.execute_action("postgres_get_schema")["status_code"] == 200
            assert connect.call_args.kwargs["sslmode"] == "disable"
            monkeypatch.setenv("PGSSLMODE", "verify-full")
            assert tool.execute_action("postgres_get_schema")["status_code"] == 400
            connect.assert_called_once()

    def test_driver_can_try_each_address_without_repeating_the_query(self):
        addresses = [ipaddress.ip_address(ip) for ip in ("2606:4700:4700::1111", "93.184.216.34")]
        tool = PostgresTool({"token": "postgres://reader@db.example/testdb?sslmode=verify-full"})
        with patch("docsgpt.security.safe_url._resolve", return_value=addresses * 2), \
                patch("psycopg.connect") as connect:
            tool.execute_action("postgres_execute_sql", sql_query="SELECT 1")
        connect.assert_called_once()
        assert connect.call_args.kwargs["host"] == "db.example,db.example"
        assert connect.call_args.kwargs["hostaddr"] == "2606:4700:4700::1111,93.184.216.34"
        connect.return_value.cursor.return_value.execute.assert_called_once_with("SELECT 1")

    def test_unavailable_client_options_are_reported_before_connect(self, tool):
        with patch("psycopg.pq.version", return_value=150000), patch("psycopg.connect") as connect:
            result = tool.execute_action("postgres_get_schema")
        assert "libpq" in result["error"]
        connect.assert_not_called()

    def test_driver_details_stay_out_of_results_and_logs(self, tool, caplog):
        with patch("psycopg.connect", side_effect=psycopg.Error("driver detail")):
            for action, args in [("postgres_execute_sql", {"sql_query": "SELECT 1"}), ("postgres_get_schema", {})]:
                result = tool.execute_action(action, **args)
                assert result["status_code"] == 500
                assert "driver detail" not in str(result)
        assert "driver detail" not in caplog.text


@pytest.mark.unit
class TestPostgresExecuteAction:
    def test_unknown_action_raises(self, tool):
        with pytest.raises(ValueError, match="Unknown action"):
            tool.execute_action("invalid")

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_select_query(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.description = [("id",), ("name",)]
        mock_cur.fetchall.return_value = [(1, "Alice"), (2, "Bob")]
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        result = tool.execute_action(
            "postgres_execute_sql", sql_query="SELECT id, name FROM users"
        )

        assert result["status_code"] == 200
        assert result["response_data"]["column_names"] == ["id", "name"]
        assert len(result["response_data"]["data"]) == 2
        assert result["response_data"]["data"][0] == {"id": 1, "name": "Alice"}
        mock_conn.close.assert_called_once()

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_insert_query(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.description = None
        mock_cur.rowcount = 1
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        result = tool.execute_action(
            "postgres_execute_sql",
            sql_query="INSERT INTO users (name) VALUES ('Alice')",
        )

        assert result["status_code"] == 200
        assert "1 rows affected" in result["response_data"]["message"]
        mock_conn.commit.assert_called_once()
        mock_conn.close.assert_called_once()

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_cte_query(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.description = [("id",), ("name",)]
        mock_cur.fetchall.return_value = [(1, "Alice")]
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        result = tool.execute_action(
            "postgres_execute_sql",
            sql_query="WITH active AS (SELECT id, name FROM users) SELECT * FROM active",
        )

        assert result["status_code"] == 200
        assert result["response_data"]["column_names"] == ["id", "name"]
        assert result["response_data"]["data"] == [{"id": 1, "name": "Alice"}]
        mock_conn.close.assert_called_once()

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_commented_query(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.description = [("id",)]
        mock_cur.fetchall.return_value = [(1,)]
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        result = tool.execute_action(
            "postgres_execute_sql",
            sql_query="-- fetch id\nSELECT id FROM users",
        )

        assert result["status_code"] == 200
        assert result["response_data"]["column_names"] == ["id"]
        assert result["response_data"]["data"] == [{"id": 1}]
        mock_conn.close.assert_called_once()

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_returning_query(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.description = [("id",)]
        mock_cur.fetchall.return_value = [(42,)]
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        result = tool.execute_action(
            "postgres_execute_sql",
            sql_query="INSERT INTO users (name) VALUES ('Bob') RETURNING id",
        )

        assert result["status_code"] == 200
        assert result["response_data"]["column_names"] == ["id"]
        assert result["response_data"]["data"] == [{"id": 42}]
        mock_conn.close.assert_called_once()

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_db_error(self, mock_connect, tool):
        mock_connect.side_effect = psycopg.Error("connection refused")

        result = tool.execute_action(
            "postgres_execute_sql", sql_query="SELECT 1"
        )

        assert result["status_code"] == 500
        assert "Database error" in result["error"]

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_get_schema(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = [
            ("users", "id", "integer", "nextval(...)", "NO"),
            ("users", "name", "varchar", None, "YES"),
            ("posts", "id", "integer", "nextval(...)", "NO"),
        ]
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        result = tool.execute_action("postgres_get_schema", db_name="testdb")

        assert result["status_code"] == 200
        assert "users" in result["schema"]
        assert "posts" in result["schema"]
        assert len(result["schema"]["users"]) == 2
        assert result["schema"]["users"][0]["column_name"] == "id"
        mock_conn.close.assert_called_once()

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_get_schema_without_db_name(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchall.return_value = [("users", "id", "integer", None, "NO")]
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        result = tool.execute_action("postgres_get_schema")

        assert result["status_code"] == 200
        assert "users" in result["schema"]

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_get_schema_db_error(self, mock_connect, tool):
        mock_connect.side_effect = psycopg.Error("auth failed")

        result = tool.execute_action("postgres_get_schema", db_name="testdb")

        assert result["status_code"] == 500
        assert "Database error" in result["error"]

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_connection_closed_on_error(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.execute.side_effect = psycopg.Error("syntax error")
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        tool.execute_action("postgres_execute_sql", sql_query="BAD SQL")

        mock_conn.close.assert_called_once()

    @patch("docsgpt.agents.tools.postgres.psycopg.connect")
    def test_select_with_no_description(self, mock_connect, tool):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.description = None
        mock_cur.fetchall.return_value = []
        mock_conn.cursor.return_value = mock_cur
        mock_connect.return_value = mock_conn

        result = tool.execute_action(
            "postgres_execute_sql", sql_query="SELECT 1 WHERE false"
        )

        assert result["status_code"] == 200
        assert result["response_data"]["column_names"] == []


def test_postgres_actions_with_configured_host(postgresql, monkeypatch):
    """Run both connector actions against the test suite's temporary database."""
    info = postgresql.info
    monkeypatch.setattr(settings, "POSTGRES_TOOL_ALLOWED_HOSTS", [info.host])
    monkeypatch.setattr(settings, "POSTGRES_TOOL_REQUIRE_TLS", False)
    token = psycopg.conninfo.make_conninfo(
        host=info.host, port=info.port, dbname=info.dbname, user=info.user, password=info.password,
    )
    tool = PostgresTool({"token": token})
    result = tool.execute_action("postgres_execute_sql", sql_query="SELECT 42 AS sample")
    assert result["response_data"]["data"] == [{"sample": 42}]
    assert tool.execute_action("postgres_get_schema")["status_code"] == 200


@pytest.mark.unit
class TestPostgresMetadata:
    def test_actions_metadata(self, tool):
        meta = tool.get_actions_metadata()
        assert len(meta) == 2
        names = {a["name"] for a in meta}
        assert "postgres_execute_sql" in names
        assert "postgres_get_schema" in names

    def test_get_schema_takes_no_required_arguments(self, tool):
        action = next(a for a in tool.get_actions_metadata() if a["name"] == "postgres_get_schema")
        assert action["parameters"].get("required", []) == []

    def test_config_requirements(self, tool):
        reqs = tool.get_config_requirements()
        assert "token" in reqs
        assert reqs["token"]["secret"] is True
