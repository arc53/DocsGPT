"""Contract tests for ``docsgpt.core.settings``.

``Settings`` is composed from one ``SettingsGroup`` per domain; these tests pin
the properties that composition must keep (flat names, no duplicate fields,
validators from every group applied) and that the generated reference page
tracks the definitions.
"""

import logging
import os
import types
import typing
import warnings

import pytest
from pydantic import ValidationError

from docsgpt.core.settings import SETTINGS_GROUPS, Settings, settings
from docsgpt.core.docs_pages import read_last_updated
from docsgpt.core.settings.reference import render_reference, updated_reference

SECRET_FIELDS = (
    "API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GROQ_API_KEY",
    "NOVITA_API_KEY",
    "OPEN_ROUTER_API_KEY",
    "EMBEDDINGS_KEY",
    "FALLBACK_LLM_API_KEY",
    "QDRANT_API_KEY",
    "ELASTIC_PASSWORD",
    "ELEVENLABS_API_KEY",
    "INTERNAL_KEY",
    "SCIM_TOKEN",
    "OIDC_ISSUER",
    "GITHUB_ACCESS_TOKEN",
    "MICROSOFT_AUTHORITY",
    "MCP_OAUTH_REDIRECT_URI",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
    "SANDBOX_GATEWAY_AUTH_TOKEN",
    "DAYTONA_API_KEY",
)


@pytest.mark.unit
class TestComposition:
    def test_every_group_field_is_a_flat_settings_attribute(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # reading a deprecated field warns
            for _, group in SETTINGS_GROUPS:
                for name in group.model_fields:
                    assert name in Settings.model_fields, name
                    assert hasattr(settings, name), name

    def test_deprecated_fields_warn_on_read(self):
        with pytest.warns(DeprecationWarning, match="S3_REGION"):
            _ = Settings(_env_file=None).SAGEMAKER_REGION

    def test_no_field_is_defined_in_two_groups(self):
        owners: dict[str, str] = {}
        for title, group in SETTINGS_GROUPS:
            for name in group.model_fields:
                assert name not in owners, f"{name} is defined in both {owners[name]} and {title}"
                owners[name] = title
        assert len(owners) == len(Settings.model_fields)

    def test_every_field_has_a_description(self):
        missing = [name for name, field in Settings.model_fields.items() if not field.description]
        assert not missing, f"settings without a description: {missing}"

    def test_defaults_load_without_an_env_file(self, monkeypatch):
        for name in Settings.model_fields:
            monkeypatch.delenv(name, raising=False)
        fresh = Settings(_env_file=None)
        assert fresh.LLM_PROVIDER == "docsgpt"
        assert fresh.VECTOR_STORE == "faiss"
        assert fresh.OCEANBASE_TABLE_NAME == "docsgpt_oceanbase_chunks"


@pytest.mark.unit
class TestValidators:
    """Validators live on the group that owns the field; composition must keep all of them.

    Pydantic collects validators by method name across the MRO, so two groups
    defining one under the same name would silently keep only one; the checks
    below span every group.
    """

    def test_every_optional_string_treats_unset_spellings_as_none(self):
        names = [
            name
            for name, field in Settings.model_fields.items()
            if typing.get_origin(field.annotation) in (typing.Union, types.UnionType)
            and type(None) in typing.get_args(field.annotation)
            and all(a is str or typing.get_origin(a) is typing.Literal for a in typing.get_args(field.annotation) if a is not type(None))
        ]
        assert len(names) > 60
        assert {"EMBEDDINGS_POOLING", "AUTH_TYPE", "OIDC_ISSUER"} <= set(names)
        loaded = Settings.model_validate({name: " None " for name in names})
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            assert [name for name in names if getattr(loaded, name) is not None] == ["DECISION_MODE"]

    def test_none_is_a_value_where_the_choices_offer_it(self):
        assert Settings.model_validate({"DECISION_MODE": " None "}).DECISION_MODE == "none"
        assert Settings.model_validate({"DECISION_MODE": ""}).DECISION_MODE is None

    def test_plain_strings_keep_empty_values(self):
        assert Settings.model_validate({"MILVUS_TOKEN": "", "JWT_SECRET_KEY": ""}).MILVUS_TOKEN == ""

    def test_pgvector_accepts_empty_oceanbase_table_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unused OceanBase placeholder must not block startup with another store."""
        monkeypatch.setenv("VECTOR_STORE", "pgvector")
        monkeypatch.setenv("OCEANBASE_TABLE_NAME", "")
        assert Settings(_env_file=None).VECTOR_STORE == "pgvector"

    @pytest.mark.parametrize("name", SECRET_FIELDS)
    @pytest.mark.parametrize("raw", ["None", "none", "", "   "])
    def test_unset_secret_spellings_become_none(self, name, raw):
        assert getattr(Settings.model_validate({name: raw}), name) is None

    @pytest.mark.parametrize("name", SECRET_FIELDS)
    def test_secret_is_stripped(self, name):
        assert getattr(Settings.model_validate({name: "  k3y  "}), name) == "k3y"

    def test_normalize_api_key_classmethod_is_kept(self):
        assert Settings.normalize_api_key("None") is None
        assert Settings.normalize_api_key("  x ") == "x"
        assert Settings.normalize_api_key(42) == 42

    def test_postgres_uris_are_normalized(self):
        loaded = Settings.model_validate(
            {"POSTGRES_URI": "postgres://u:p@h/db", "PGVECTOR_CONNECTION_STRING": "postgresql+psycopg://u:p@h/v"}
        )
        assert loaded.POSTGRES_URI.startswith("postgresql+psycopg://")
        assert loaded.PGVECTOR_CONNECTION_STRING.startswith("postgresql://")

    def test_legacy_docling_ocr_aliases_are_read(self):
        loaded = Settings.model_validate({"DOCLING_OCR_ENABLED": "true", "DOCLING_OCR_MIN_CHARS_PER_PAGE": "7"})
        assert loaded.OCR_ENABLED is True
        assert loaded.OCR_MIN_CHARS_PER_PAGE == 7


DEFAULT_TOOLS = ["memory", "read_webpage", "scheduler", "monitor"]


def _list_fields() -> list[str]:
    """Every settings field whose type is a list (optional or not)."""

    def is_list(annotation) -> bool:
        if typing.get_origin(annotation) is list:
            return True
        return any(is_list(arg) for arg in typing.get_args(annotation))

    return [name for name, field in Settings.model_fields.items() if is_list(field.annotation)]


@pytest.mark.unit
class TestListSettings:
    """List settings accept a JSON list or comma-separated values, from the environment or a .env file."""

    def test_every_list_setting_takes_the_shared_parsing(self):
        from pydantic_settings import NoDecode

        from docsgpt.core.settings._shared import EnvList

        names = _list_fields()
        assert {"DEFAULT_CHAT_TOOLS", "GUARDRAILS_CHECKS_ENABLED", "QUOTA_UNPRICED_RATE_PER_MILLION"} <= set(names)
        for name in names:
            metadata = Settings.model_fields[name].metadata
            assert NoDecode in metadata, name
            assert any(isinstance(item, EnvList) for item in metadata), name

    @pytest.mark.parametrize(
        ("name", "raw", "expected"),
        [
            ("DEFAULT_CHAT_TOOLS", '["memory","code_executor"]', ["memory", "code_executor"]),
            ("DEFAULT_CHAT_TOOLS", '[ "memory" , "scheduler" ]', ["memory", "scheduler"]),
            ("DEFAULT_CHAT_TOOLS", "memory,read_webpage,scheduler", ["memory", "read_webpage", "scheduler"]),
            ("DEFAULT_CHAT_TOOLS", " memory , read_webpage ,", ["memory", "read_webpage"]),
            ("DEFAULT_CHAT_TOOLS", "memory", ["memory"]),
            ("GUARDRAILS_CHECKS_ENABLED", '["secrets","pii"]', ["secrets", "pii"]),
            ("GUARDRAILS_CHECKS_ENABLED", "secrets, pii", ["secrets", "pii"]),
            ("GUARDRAILS_CHECKS_ENABLED", "secrets", ["secrets"]),
            ("QUOTA_UNPRICED_RATE_PER_MILLION", "[0.5, 1.5]", [0.5, 1.5]),
            ("QUOTA_UNPRICED_RATE_PER_MILLION", "0.5,1.5", [0.5, 1.5]),
        ],
    )
    def test_environment_value(self, monkeypatch, name, raw, expected):
        monkeypatch.setenv(name, raw)
        assert getattr(Settings(_env_file=None), name) == expected

    @pytest.mark.parametrize(
        ("line", "name", "expected"),
        [
            ('DEFAULT_CHAT_TOOLS=["memory","scheduler"]', "DEFAULT_CHAT_TOOLS", ["memory", "scheduler"]),
            ("DEFAULT_CHAT_TOOLS=memory,read_webpage", "DEFAULT_CHAT_TOOLS", ["memory", "read_webpage"]),
            ("DEFAULT_CHAT_TOOLS=memory", "DEFAULT_CHAT_TOOLS", ["memory"]),
            ("DEFAULT_CHAT_TOOLS=", "DEFAULT_CHAT_TOOLS", DEFAULT_TOOLS),
            ("DEFAULT_CHAT_TOOLS=none", "DEFAULT_CHAT_TOOLS", []),
            ("GUARDRAILS_CHECKS_ENABLED=secrets,pii", "GUARDRAILS_CHECKS_ENABLED", ["secrets", "pii"]),
            ("QUOTA_UNPRICED_RATE_PER_MILLION=0.5,1.5", "QUOTA_UNPRICED_RATE_PER_MILLION", [0.5, 1.5]),
        ],
    )
    def test_env_file_value(self, monkeypatch, tmp_path, line, name, expected):
        monkeypatch.delenv(name, raising=False)
        env = tmp_path / ".env"
        env.write_text(line + "\n")
        assert getattr(Settings(_env_file=env), name) == expected

    @pytest.mark.parametrize(
        ("name", "default"),
        [
            ("DEFAULT_CHAT_TOOLS", DEFAULT_TOOLS),
            ("GUARDRAILS_CHECKS_ENABLED", []),
            ("QUOTA_UNPRICED_RATE_PER_MILLION", None),
        ],
    )
    @pytest.mark.parametrize("raw", ["", "   "])
    def test_empty_value_keeps_the_default(self, monkeypatch, name, default, raw):
        monkeypatch.setenv(name, raw)
        assert getattr(Settings(_env_file=None), name) == default

    @pytest.mark.parametrize("raw", ["none", "NONE", " None ", "[]"])
    def test_none_turns_the_default_chat_tools_off(self, monkeypatch, raw):
        monkeypatch.setenv("DEFAULT_CHAT_TOOLS", raw)
        assert Settings(_env_file=None).DEFAULT_CHAT_TOOLS == []

    def test_none_is_unset_for_an_optional_list(self, monkeypatch):
        monkeypatch.setenv("QUOTA_UNPRICED_RATE_PER_MILLION", "None")
        assert Settings(_env_file=None).QUOTA_UNPRICED_RATE_PER_MILLION is None

    def test_python_list_is_kept(self):
        assert Settings.model_validate({"DEFAULT_CHAT_TOOLS": ["memory"]}).DEFAULT_CHAT_TOOLS == ["memory"]

    def test_unset_keeps_the_default(self, monkeypatch):
        monkeypatch.delenv("DEFAULT_CHAT_TOOLS", raising=False)
        assert Settings(_env_file=None).DEFAULT_CHAT_TOOLS == DEFAULT_TOOLS

    @pytest.mark.parametrize("name", ["DEFAULT_CHAT_TOOLS", "GUARDRAILS_CHECKS_ENABLED"])
    def test_malformed_json_list_is_rejected(self, monkeypatch, name):
        monkeypatch.setenv(name, '["memory",')
        with pytest.raises(ValidationError):
            Settings(_env_file=None)

    def test_quota_rates_are_still_checked(self, monkeypatch):
        monkeypatch.setenv("QUOTA_UNPRICED_RATE_PER_MILLION", "0.5")
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


@pytest.mark.unit
class TestReference:
    def test_reference_lists_every_setting_once(self):
        page = render_reference("2026-10-01")
        for name in Settings.model_fields:
            assert page.count(f"### `{name}`") == 1, name

    def test_reference_carries_its_last_updated_date(self):
        assert read_last_updated(render_reference("2026-10-01")) == "2026-10-01"

    def test_unchanged_page_keeps_its_date(self, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.reference.today", lambda: "2026-12-31")
        current = render_reference("2026-10-01")
        assert updated_reference(current) == current

    def test_changed_page_gets_todays_date(self, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.reference.today", lambda: "2026-12-31")
        stale = render_reference("2026-10-01").replace("### `API_KEY`", "### `OLD_KEY`")
        assert updated_reference(stale) == render_reference("2026-12-31")

    def test_reference_has_its_sidebar_label(self):
        assert "\nsidebarTitle: 📖 Settings Reference\n" in render_reference("2026-10-01")

    def test_frontmatter_only_change_keeps_the_date(self, monkeypatch):
        """A new frontmatter field rewrites the page but leaves its date, as sync-dates does."""
        monkeypatch.setattr("docsgpt.core.settings.reference.today", lambda: "2026-12-31")
        older_header = render_reference("2026-10-01").replace("sidebarTitle: 📖 Settings Reference\n", "")
        assert updated_reference(older_header) == render_reference("2026-10-01")

    def test_whitespace_only_change_keeps_the_date(self, monkeypatch):
        """Whitespace in the body doesn't count, as in sync-dates; the page is rewritten canonically."""
        monkeypatch.setattr("docsgpt.core.settings.reference.today", lambda: "2026-12-31")
        reflowed = render_reference("2026-10-01").replace("\n## ", "\n\n\n## ", 1)
        assert updated_reference(reflowed) == render_reference("2026-10-01")

    def test_page_without_a_date_gets_todays_date(self, monkeypatch):
        monkeypatch.setattr("docsgpt.core.settings.reference.today", lambda: "2026-12-31")
        undated = render_reference("2026-10-01").replace("lastUpdated: 2026-10-01\n", "")
        assert updated_reference(undated) == render_reference("2026-12-31")

    def test_reference_prose_has_no_bare_angle_brackets_or_braces(self):
        """MDX parses ``<`` and ``{`` in prose as JSX; only code spans may carry them raw."""
        for lineno, line in enumerate(render_reference("2026-10-01").splitlines(), 1):
            if line.startswith(("{/*", "---")):
                continue
            prose = "".join(line.split("`")[::2])  # drop the inside of every code span
            prose = prose.replace("\\{", "").replace("\\}", "")  # escaped braces are fine
            assert "<" not in prose and "{" not in prose and "}" not in prose, f"line {lineno}: {line}"


@pytest.mark.unit
class TestReferencePath:
    def test_the_page_lives_in_the_docs_tree(self, tmp_path):
        from docsgpt.core.settings.reference import reference_path

        assert reference_path(tmp_path) == tmp_path / "docs" / "content" / "Deploying" / "Settings-Reference.mdx"

    def test_the_default_root_is_the_checkout(self):
        from pathlib import Path

        from docsgpt.core.settings.reference import reference_path

        root = Path(__file__).resolve().parents[2]
        assert reference_path() == root / "docs" / "content" / "Deploying" / "Settings-Reference.mdx"


@pytest.mark.unit
class TestCrossFieldRules:
    OIDC = {"OIDC_ISSUER": "https://idp.example/", "OIDC_CLIENT_ID": "docsgpt", "OIDC_FRONTEND_URL": "http://app"}

    def test_oidc_requires_issuer_client_and_frontend(self):
        with pytest.raises(ValidationError, match="AUTH_TYPE=oidc requires settings: OIDC_CLIENT_ID, OIDC_FRONTEND_URL"):
            Settings.model_validate({"AUTH_TYPE": "oidc", "OIDC_ISSUER": self.OIDC["OIDC_ISSUER"]})

    @pytest.mark.parametrize("raw", ["", "None", "  "])
    def test_oidc_unset_spellings_do_not_satisfy_the_requirement(self, raw):
        with pytest.raises(ValidationError, match="OIDC_CLIENT_ID"):
            Settings.model_validate({"AUTH_TYPE": "oidc", **self.OIDC, "OIDC_CLIENT_ID": raw})

    def test_oidc_with_required_settings_loads(self):
        assert Settings.model_validate({"AUTH_TYPE": "OIDC", **self.OIDC}).AUTH_TYPE == "oidc"

    def test_oidc_settings_are_not_required_for_other_modes(self):
        assert Settings.model_validate({"AUTH_TYPE": "session_jwt"}).OIDC_ISSUER is None

    @pytest.mark.parametrize("raw", [None, "", "None"])
    def test_scim_enabled_requires_a_token(self, raw):
        with pytest.raises(ValidationError, match="SCIM_ENABLED requires settings: SCIM_TOKEN"):
            Settings.model_validate({"SCIM_ENABLED": True, "SCIM_TOKEN": raw})

    def test_scim_disabled_needs_no_token(self):
        assert Settings.model_validate({"SCIM_ENABLED": False}).SCIM_TOKEN is None

    def test_analytics_backfill_past_retention_is_cut_to_it(self, caplog, monkeypatch):
        """Labels past retention are purged, so a longer backfill would relabel them; it must not stop startup."""
        monkeypatch.setattr("docsgpt.core.settings.analytics._WARNED_BACKFILL_CUTS", set())
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.settings.analytics"):
            loaded = Settings.model_validate({"ANALYTICS_BACKFILL_DAYS": 30, "ANALYTICS_RETENTION_DAYS": 14})
        assert loaded.ANALYTICS_BACKFILL_DAYS == 14
        assert "ANALYTICS_BACKFILL_DAYS (30) exceeds ANALYTICS_RETENTION_DAYS (14)" in caplog.text
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.settings.analytics"):
            fits = Settings.model_validate({"ANALYTICS_BACKFILL_DAYS": 14, "ANALYTICS_RETENTION_DAYS": 14})
        assert fits.ANALYTICS_BACKFILL_DAYS == 14
        assert caplog.text == ""

    def test_the_backfill_cut_is_logged_once_per_process(self, caplog, monkeypatch):
        """``docsgpt doctor`` builds Settings three times; the same mismatch is one warning, still cut each time."""
        monkeypatch.setattr("docsgpt.core.settings.analytics._WARNED_BACKFILL_CUTS", set())
        values = {"ANALYTICS_BACKFILL_DAYS": 30, "ANALYTICS_RETENTION_DAYS": 14}
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.settings.analytics"):
            first = Settings.model_validate(values)
            second = Settings(_env_file=None, **values)
        assert first.ANALYTICS_BACKFILL_DAYS == second.ANALYTICS_BACKFILL_DAYS == 14
        assert len(caplog.records) == 1
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.settings.analytics"):
            Settings.model_validate({**values, "ANALYTICS_BACKFILL_DAYS": 31})
        assert len(caplog.records) == 2, "a different mismatch is news"

    def test_trend_weeks_fit_in_retention(self, caplog, monkeypatch):
        """The week and its baseline must be kept to compare: a set value is cut with a warning, the default quietly."""
        monkeypatch.setattr("docsgpt.core.settings.analytics._WARNED_BACKFILL_CUTS", set())
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.settings.analytics"):
            quiet = Settings.model_validate({"ANALYTICS_RETENTION_DAYS": 42})
        assert quiet.ANALYTICS_TREND_WEEKS == 5 and caplog.text == ""
        with caplog.at_level(logging.WARNING, logger="docsgpt.core.settings.analytics"):
            cut = Settings.model_validate({"ANALYTICS_RETENTION_DAYS": 42, "ANALYTICS_TREND_WEEKS": 8})
        assert cut.ANALYTICS_TREND_WEEKS == 5
        assert "ANALYTICS_TREND_WEEKS (8) does not fit in ANALYTICS_RETENTION_DAYS (42)" in caplog.text
        assert Settings.model_validate({"ANALYTICS_RETENTION_DAYS": 7}).ANALYTICS_TREND_WEEKS == 2
        assert Settings.model_validate({}).ANALYTICS_TREND_WEEKS == 8

    def test_discovery_defaults_to_the_registrys_granite(self):
        from docsgpt.vectorstore.model_registry import GRANITE_311M

        assert Settings.model_validate({}).ANALYTICS_DISCOVERY_MODEL == GRANITE_311M.name

    def test_validation_errors_do_not_echo_the_value(self):
        """A secret in the environment must not land in a startup traceback or a log."""
        with pytest.raises(ValidationError) as exc:
            Settings.model_validate({"ANALYTICS_RETENTION_DAYS": "sk-secret-value-123"})
        assert "ANALYTICS_RETENTION_DAYS" in str(exc.value)
        assert "sk-secret-value-123" not in str(exc.value)


@pytest.mark.unit
class TestLinearSyncCaps:
    def test_linear_sync_caps_keep_their_defaults(self, monkeypatch):
        caps = {"LINEAR_MAX_ISSUES", "LINEAR_MAX_DOCUMENTS", "LINEAR_MAX_COMMENTS", "LINEAR_MAX_PAGES"}
        # Settings match environment names case-insensitively, so clear every spelling.
        for key in [key for key in os.environ if key.upper() in caps]:
            monkeypatch.delenv(key)
        defaults = Settings.model_validate({})
        assert (defaults.LINEAR_MAX_ISSUES, defaults.LINEAR_MAX_DOCUMENTS, defaults.LINEAR_MAX_COMMENTS) == (
            500, 100, 100,
        )
        assert defaults.LINEAR_MAX_PAGES == 250

    @pytest.mark.parametrize(
        "name", ["LINEAR_MAX_ISSUES", "LINEAR_MAX_DOCUMENTS", "LINEAR_MAX_COMMENTS", "LINEAR_MAX_PAGES"],
    )
    def test_linear_sync_caps_stay_bounded(self, name):
        """A sync is a full read, so a Linear cap cannot be switched off with 0."""
        with pytest.raises(ValidationError, match=name):
            Settings.model_validate({name: 0})
        assert getattr(Settings.model_validate({name: 7}), name) == 7


@pytest.mark.unit
class TestClosedChoices:
    """Enum-like settings are Literal types: a typo fails at startup instead of falling through."""

    @pytest.mark.parametrize("name", ["AUTH_TYPE", "EMBEDDINGS_POOLING"])
    @pytest.mark.parametrize("raw", ["None", "none", "", "  "])
    def test_optional_choice_unset_spellings(self, name, raw):
        assert getattr(Settings.model_validate({name: raw}), name) is None

    @pytest.mark.parametrize(
        ("name", "raw", "expected"),
        [
            ("AUTH_TYPE", " Session_JWT ", "session_jwt"),
            ("VECTOR_STORE", "PGVector", "pgvector"),
            ("STORAGE_TYPE", "S3", "s3"),
            ("URL_STRATEGY", "Backend", "backend"),
            ("OCR_BACKEND", "Native", "native"),
            ("OCR_ENGINE", "Tesseract ", "tesseract"),
            ("SANDBOX_BACKEND", "Daytona", "daytona"),
            ("DOC_PARSER_ENGINE", "Docling", "docling"),
            ("TTS_PROVIDER", "ElevenLabs", "elevenlabs"),
            ("STT_PROVIDER", "", "none"),
            ("TTS_PROVIDER", "NONE", "none"),
            ("EMBEDDINGS_POOLING", "CLS", "cls"),
        ],
    )
    def test_choices_are_case_insensitive(self, name, raw, expected):
        assert getattr(Settings.model_validate({name: raw}), name) == expected

    @pytest.mark.parametrize(
        ("name", "raw"),
        [
            ("AUTH_TYPE", "basic"),
            ("VECTOR_STORE", "lancedb"),
            ("STORAGE_TYPE", "gcs"),
            ("OCR_BACKEND", "paddle"),
            ("SANDBOX_BACKEND", "docker"),
            ("DOC_PARSER_ENGINE", "fast"),
            ("STT_PROVIDER", "whisper"),
            ("EMBEDDINGS_POOLING", "max"),
        ],
    )
    def test_unknown_choice_is_rejected(self, name, raw):
        with pytest.raises(ValidationError):
            Settings.model_validate({name: raw})

    def test_lancedb_is_not_a_vector_store(self):
        """VECTOR_STORE=lancedb was never accepted; its orphaned module and settings are gone too."""
        import importlib.util

        assert not [name for name in Settings.model_fields if name.startswith("LANCEDB_")]
        assert importlib.util.find_spec("docsgpt.vectorstore.lancedb") is None

    @pytest.mark.parametrize(
        ("name", "raw"),
        [
            ("EMBEDDINGS_BATCH_SIZE", 0),
            ("COMPRESSION_THRESHOLD_PERCENTAGE", 1.5),
            ("UPLOAD_MAX_FILE_BYTES", 0),
            ("MESSAGE_EVENTS_RETENTION_DAYS", 0),
            ("REMOTE_DEVICE_CMD_QUEUE_TTL_SECONDS", 605),
            ("GRAPHRAG_MAX_CHUNKS_FOR_EXTRACTION", -1),
        ],
    )
    def test_out_of_range_numbers_are_rejected(self, name, raw):
        with pytest.raises(ValidationError):
            Settings.model_validate({name: raw})
