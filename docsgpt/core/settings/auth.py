"""Authentication, SSO and provisioning."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import Field, field_validator, model_validator

from docsgpt.core.settings._shared import SettingsGroup, normalize_choice


#: Settings an OIDC deployment cannot run without; checked when AUTH_TYPE=oidc.
OIDC_REQUIRED = ("OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_FRONTEND_URL")


class AuthSettings(SettingsGroup):
    """How users authenticate: none, a shared token, per-session JWTs, or OIDC SSO."""

    AUTH_TYPE: Optional[Literal["simple_jwt", "session_jwt", "oidc"]] = Field(
        default=None,
        description="Authentication mode: simple_jwt, session_jwt, oidc, or unset (None) for no authentication.",
    )
    JWT_SECRET_KEY: str = Field(
        default="",
        description=(
            "Signing key for session tokens and other signed capabilities. Required on every replica in "
            "production; local development may fall back to a key generated on disk."
        ),
    )
    ENCRYPTION_SECRET_KEY: str = Field(
        default="default-docsgpt-encryption-key",
        description=(
            "Key used to encrypt stored credentials such as tool and connector secrets. Set your own value before "
            "connecting services on a multi-user install; the default is public."
        ),
    )
    ENCRYPTION_SECRET_KEY_PREVIOUS: Optional[str] = Field(
        default=None,
        description=(
            "Previous ENCRYPTION_SECRET_KEY, tried when a stored credential (a connection, a tool or custom-model "
            "secret) was encrypted with it. Set it while rotating the key, run `docsgpt connectors reencrypt`, and "
            "remove it once the command reports nothing unreadable."
        ),
    )
    INTERNAL_KEY: Optional[str] = Field(
        default=None,
        description=(
            "Required: shared secret the worker uses to hand finished indexes and files to the API. Set the same "
            "value on the API and the worker; without it the API rejects the worker's uploads and every ingest fails."
        ),
    )

    # OIDC SSO (AUTH_TYPE=oidc): any OpenID Connect IdP with discovery (Authentik, Keycloak, ...).
    OIDC_ISSUER: Optional[str] = Field(
        default=None,
        description="OIDC issuer URL with discovery, e.g. https://auth.example.com/application/o/docsgpt/.",
    )
    OIDC_CLIENT_ID: Optional[str] = Field(default=None, description="OIDC client id.")
    OIDC_CLIENT_SECRET: Optional[str] = Field(
        default=None, description="OIDC client secret. Optional; PKCE is always used."
    )
    OIDC_SCOPES: str = Field(default="openid profile email", description="Scopes requested from the IdP.")
    OIDC_USER_ID_CLAIM: str = Field(
        default="sub", description="ID-token claim mapped to the DocsGPT user id."
    )
    OIDC_FRONTEND_URL: Optional[str] = Field(
        default=None, description="Browser-facing app origin, e.g. http://localhost:5173."
    )
    OIDC_REDIRECT_URI: Optional[str] = Field(
        default=None, description="Override for the callback URL; default is <request host>/api/auth/oidc/callback."
    )
    OIDC_SESSION_LIFETIME_SECONDS: int = Field(
        default=28800, gt=0, description="Lifetime of the minted session JWT in seconds (8h)."
    )
    OIDC_PROVIDER_NAME: Optional[str] = Field(
        default=None, description='Sign-in button label, e.g. "Acme SSO".'
    )
    OIDC_ALLOWED_GROUPS: Optional[str] = Field(
        default=None, description="Comma-separated group allowlist; unset admits any authenticated user."
    )
    OIDC_GROUPS_CLAIM: str = Field(
        default="groups", description="ID-token/userinfo claim carrying group membership."
    )
    OIDC_ADMIN_GROUPS: Optional[str] = Field(
        default=None, description="Comma-separated groups granted admin; unset means no OIDC admin mapping."
    )
    OIDC_GROUPS_REUSE_MAX_AGE_SECONDS: int = Field(
        default=86400,
        ge=0,
        description=(
            "How long after its last explicit group list a session may keep renewing under OIDC_ALLOWED_GROUPS while "
            "the provider omits the groups (24h). After that the renewal is refused and the user must sign in again. "
            "A removal the provider doesn't report can be missed for this long plus one "
            "OIDC_SESSION_LIFETIME_SECONDS. 0 turns the reuse off, so every renewal needs an explicit list."
        ),
    )

    LOCAL_MODE_ADMIN: bool = Field(
        default=False,
        description=(
            "Grant admin without a database role. Persisted admin grants live in user_roles (AUTH_TYPE=oidc "
            "only); this is the only non-DB admin path, for AUTH_TYPE=None self-host. MUST stay False if "
            "networked."
        ),
    )

    # SCIM 2.0 provisioning (IdP-driven user create/deactivate at /scim/v2).
    SCIM_ENABLED: bool = Field(default=False, description="Enable SCIM 2.0 provisioning at /scim/v2.")
    SCIM_TOKEN: Optional[str] = Field(
        default=None, description="Bearer token for IdP SCIM clients (required when SCIM is enabled)."
    )

    # Personal access tokens: scoped user-level API credentials for CLI and CI/CD use.
    PAT_ENABLED: bool = Field(
        default=True,
        description=(
            "Master switch for personal access tokens. When false, no token can be created AND every existing "
            "token stops authenticating immediately (pipelines using them get 401); tokens are kept and work "
            "again when re-enabled. Tokens are only available under AUTH_TYPE=oidc or unset (None); switching "
            "to simple_jwt or session_jwt disables them the same way."
        ),
    )
    PAT_DEFAULT_LIFETIME_DAYS: int = Field(
        default=90, gt=0, description="Lifetime of a personal access token created without an explicit expiry."
    )
    PAT_MAX_LIFETIME_DAYS: int = Field(
        default=365, gt=0, description="Longest lifetime a user may request for a personal access token."
    )
    PAT_ALLOW_NON_EXPIRING: bool = Field(
        default=False,
        description="Let users create personal access tokens that never expire. Off by default.",
    )
    PAT_MAX_PER_USER: int = Field(
        default=25, gt=0, description="Maximum number of live personal access tokens per user."
    )
    TEAM_CHAT_EXPORT_ENABLED: bool = Field(
        default=False,
        description=(
            "Lets a team's owner and admins export every chat of their team workspace as one file. "
            "Personal chats are never included."
        ),
    )

    @field_validator("AUTH_TYPE", mode="before")
    @classmethod
    def _normalize_auth_type(cls, v):
        # Unset spellings ("None", "") became None on the group base; this only case-folds a value.
        return normalize_choice(v)

    @model_validator(mode="after")
    def _require_dependent_settings(self):
        if self.AUTH_TYPE == "oidc":
            missing = [name for name in OIDC_REQUIRED if not getattr(self, name)]
            if missing:
                raise ValueError(f"AUTH_TYPE=oidc requires settings: {', '.join(missing)}")
        if self.SCIM_ENABLED and not self.SCIM_TOKEN:
            raise ValueError("SCIM_ENABLED requires settings: SCIM_TOKEN")
        if self.PAT_DEFAULT_LIFETIME_DAYS > self.PAT_MAX_LIFETIME_DAYS:
            raise ValueError("PAT_DEFAULT_LIFETIME_DAYS must not exceed PAT_MAX_LIFETIME_DAYS")
        return self
