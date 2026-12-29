"""Real-PG tests for internal_search directory-structure loading."""

from contextlib import contextmanager
from unittest.mock import patch



@contextmanager
def _patch_db(conn):
    @contextmanager
    def _yield():
        yield conn

    with patch(
        "docsgpt.storage.db.session.db_readonly", _yield
    ):
        yield


class TestGetDirectoryStructureFromDb:
    def test_returns_none_for_empty_active_docs(self):
        from docsgpt.agents.tools.internal_search import InternalSearchTool

        tool = InternalSearchTool({"source": {}})
        assert tool._get_directory_structure() is None

    def test_loads_single_source_structure(self, pg_conn):
        from docsgpt.agents.tools.internal_search import InternalSearchTool
        from docsgpt.storage.db.repositories.sources import (
            SourcesRepository,
        )

        user = "u-ds"
        src = SourcesRepository(pg_conn).create(
            "hello",
            user_id=user,
            directory_structure={"file.txt": {"type": "file", "size_bytes": 10}},
        )
        tool = InternalSearchTool({
            "source": {"active_docs": str(src["id"])},
            "decoded_token": {"sub": user},
        })

        with _patch_db(pg_conn):
            got = tool._get_directory_structure()
        assert got is not None
        assert "file.txt" in got

    def test_loads_multiple_sources_merges(self, pg_conn):
        from docsgpt.agents.tools.internal_search import InternalSearchTool
        from docsgpt.storage.db.repositories.sources import (
            SourcesRepository,
        )

        user = "u-ds-multi"
        repo = SourcesRepository(pg_conn)
        src1 = repo.create(
            "src1", user_id=user,
            directory_structure={"a.txt": {"type": "file", "size_bytes": 5}},
        )
        src2 = repo.create(
            "src2", user_id=user,
            directory_structure={"b.txt": {"type": "file", "size_bytes": 5}},
        )
        tool = InternalSearchTool({
            "source": {"active_docs": [str(src1["id"]), str(src2["id"])]},
            "decoded_token": {"sub": user},
        })

        with _patch_db(pg_conn):
            got = tool._get_directory_structure()
        assert got is not None
        # Multi-source merging uses source name as key
        assert "src1" in got or "a.txt" in got

    def test_skips_missing_source(self, pg_conn):
        from docsgpt.agents.tools.internal_search import InternalSearchTool

        tool = InternalSearchTool({
            "source": {"active_docs": "00000000-0000-0000-0000-000000000000"},
            "decoded_token": {"sub": "u"},
        })
        with _patch_db(pg_conn):
            got = tool._get_directory_structure()
        assert got is None


class TestSourcesHaveDirectoryStructureDb:
    def test_false_no_active_docs(self):
        from docsgpt.agents.tools.internal_search import (
            sources_have_directory_structure,
        )
        assert sources_have_directory_structure({}) is False

    def test_true_when_source_has_structure(self, pg_conn):
        from docsgpt.agents.tools.internal_search import (
            sources_have_directory_structure,
        )
        from docsgpt.storage.db.repositories.sources import (
            SourcesRepository,
        )

        src = SourcesRepository(pg_conn).create(
            "s", user_id="u",
            directory_structure={"a.txt": {"type": "file", "size_bytes": 5}},
        )
        with _patch_db(pg_conn):
            got = sources_have_directory_structure(
                {"active_docs": str(src["id"])}, user_id="u"
            )
        assert got is True

    def test_false_when_source_has_no_structure(self, pg_conn):
        from docsgpt.agents.tools.internal_search import (
            sources_have_directory_structure,
        )
        from docsgpt.storage.db.repositories.sources import (
            SourcesRepository,
        )

        src = SourcesRepository(pg_conn).create("s", user_id="u")
        with _patch_db(pg_conn):
            got = sources_have_directory_structure(
                {"active_docs": str(src["id"])}, user_id="u"
            )
        assert got is False

    def test_false_when_missing_owner_context(self, pg_conn):
        from docsgpt.agents.tools.internal_search import (
            sources_have_directory_structure,
        )
        from docsgpt.storage.db.repositories.sources import (
            SourcesRepository,
        )

        src = SourcesRepository(pg_conn).create(
            "s", user_id="u",
            directory_structure={"a.txt": {"type": "file", "size_bytes": 5}},
        )
        with _patch_db(pg_conn):
            assert sources_have_directory_structure({"active_docs": str(src["id"])}) is False
            assert sources_have_directory_structure({"active_docs": str(src["id"])}, user_id=None) is False

    def test_false_when_uuid_owner_mismatch(self, pg_conn):
        from docsgpt.agents.tools.internal_search import (
            sources_have_directory_structure,
        )
        from docsgpt.storage.db.repositories.sources import (
            SourcesRepository,
        )

        src = SourcesRepository(pg_conn).create(
            "s", user_id="owner-a",
            directory_structure={"a.txt": {"type": "file", "size_bytes": 5}},
        )
        with _patch_db(pg_conn):
            got = sources_have_directory_structure(
                {"active_docs": str(src["id"])}, user_id="owner-b"
            )
        assert got is False

    def test_legacy_id_lookup(self, pg_conn):
        from docsgpt.agents.tools.internal_search import (
            sources_have_directory_structure,
        )
        from docsgpt.storage.db.repositories.sources import (
            SourcesRepository,
        )

        SourcesRepository(pg_conn).create(
            "s", user_id="u",
            legacy_mongo_id="507f1f77bcf86cd799439011",
            directory_structure={"x.txt": {"type": "file", "size_bytes": 5}},
        )
        with _patch_db(pg_conn):
            got = sources_have_directory_structure(
                {"active_docs": "507f1f77bcf86cd799439011"}, user_id="u"
            )
        assert got is True

    def test_false_when_legacy_id_owner_mismatch(self, pg_conn):
        from docsgpt.agents.tools.internal_search import (
            sources_have_directory_structure,
        )
        from docsgpt.storage.db.repositories.sources import (
            SourcesRepository,
        )

        SourcesRepository(pg_conn).create(
            "s", user_id="owner-a",
            legacy_mongo_id="507f1f77bcf86cd799439012",
            directory_structure={"x.txt": {"type": "file", "size_bytes": 5}},
        )
        with _patch_db(pg_conn):
            got = sources_have_directory_structure(
                {"active_docs": "507f1f77bcf86cd799439012"}, user_id="owner-b"
            )
        assert got is False

    def test_add_internal_search_tool_owner_precedence(self, monkeypatch):
        from docsgpt.agents.tools import internal_search

        seen_user_ids = []

        def fake_has_dir(source, user_id=None):
            seen_user_ids.append(user_id)
            return False

        monkeypatch.setattr(internal_search, "sources_have_directory_structure", fake_has_dir)

        base_config = {
            "source": {"active_docs": ["src-1"]},
            "decoded_token": {"sub": "token-user"},
        }
        internal_search.add_internal_search_tool({}, dict(base_config))
        internal_search.add_internal_search_tool({}, {**base_config, "model_user_id": "model-user"})
        internal_search.add_internal_search_tool(
            {},
            {**base_config, "model_user_id": "model-user", "source_owner_id": "source-owner"},
        )

        assert seen_user_ids == ["token-user", "model-user", "source-owner"]
