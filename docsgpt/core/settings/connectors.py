"""OAuth credentials for external source connectors."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import Field

from docsgpt.core.settings._shared import SettingsGroup


class ConnectorSettings(SettingsGroup):
    """Credentials and callback URLs for Google Drive, Microsoft, Confluence, GitHub and MCP; Linear's sync caps."""

    # Google Drive integration.
    GOOGLE_CLIENT_ID: Optional[str] = Field(default=None, description="Google OAuth client id.")
    GOOGLE_CLIENT_SECRET: Optional[str] = Field(default=None, description="Google OAuth client secret.")
    GOOGLE_DRIVE_ACCESS: Literal["file", "readonly"] = Field(
        default="file",
        description=(
            "What the Google Drive sign-in asks for. `file`: only the files and folders a user picks in Google's "
            "picker (`drive.file`, which Google does not restrict); a folder's contents are read through "
            "`GOOGLE_SERVICE_ACCOUNT_KEY`. `readonly`: the whole Drive (`drive.readonly`, a restricted scope that "
            "needs Google's verification for an External app), so folders need no service account."
        ),
    )
    GOOGLE_SERVICE_ACCOUNT_KEY: Optional[str] = Field(
        default=None,
        description=(
            "JSON key of a Google service account, or the path to the key file. With `GOOGLE_DRIVE_ACCESS=file`, "
            "users share a folder with the account's email to sync the whole folder."
        ),
    )
    CONNECTOR_REDIRECT_BASE_URI: str = Field(
        default="http://127.0.0.1:7091/api/connectors/callback",
        description=(
            "OAuth callback URL; register it as-is in your provider's console (e.g. GCP). Either the API's "
            "/api/connectors/callback, which forwards to the app, or the app's own <app origin>/connectors/callback."
        ),
    )
    CONNECTOR_ALLOWED_ORIGINS: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated frontend origins connector sign-ins may start from and return to, e.g. "
            "https://docsgpt.example.com. The origin of CONNECTOR_REDIRECT_BASE_URI and OIDC_FRONTEND_URL are "
            "always allowed; a loopback callback also allows localhost:5173. The request's Host never is."
        ),
    )

    # Microsoft Entra ID (Azure AD) integration.
    MICROSOFT_CLIENT_ID: Optional[str] = Field(default=None, description="Azure AD application (client) id.")
    MICROSOFT_CLIENT_SECRET: Optional[str] = Field(default=None, description="Azure AD application client secret.")
    MICROSOFT_TENANT_ID: str = Field(
        default="common", description="Azure AD tenant id, or 'common' for multi-tenant."
    )
    MICROSOFT_AUTHORITY: Optional[str] = Field(
        default=None,
        description="Authority URL override; unset derives https://login.microsoftonline.com/<MICROSOFT_TENANT_ID>.",
    )

    # Confluence Cloud integration.
    CONFLUENCE_CLIENT_ID: Optional[str] = Field(default=None, description="Confluence Cloud OAuth client id.")
    CONFLUENCE_CLIENT_SECRET: Optional[str] = Field(default=None, description="Confluence Cloud OAuth client secret.")

    # GitHub source.
    GITHUB_ACCESS_TOKEN: Optional[str] = Field(
        default=None,
        description=(
            "Instance-wide GitHub token for the public-repository upload. It raises GitHub's rate limit and is never "
            "used to read a private repository; users connect their own GitHub account for those."
        ),
    )
    # GitHub App behind "Sign in with GitHub" on the GitHub connector.
    GITHUB_CLIENT_ID: Optional[str] = Field(
        default=None,
        description="GitHub App client id. With the secret and slug, offers Sign in with GitHub next to tokens.",
    )
    GITHUB_CLIENT_SECRET: Optional[str] = Field(default=None, description="GitHub App client secret.")
    GITHUB_APP_SLUG: Optional[str] = Field(
        default=None,
        description="GitHub App URL name (github.com/apps/<slug>), for the link where users choose repositories.",
    )

    # Linear ranks each kind across all selections before indexing the newest items.
    LINEAR_MAX_ISSUES: int = Field(
        default=500,
        ge=1,
        description=(
            "Maximum distinct issues indexed per Linear source, newest updates first across all selected "
            "teams and projects."
        ),
    )
    LINEAR_MAX_DOCUMENTS: int = Field(
        default=100,
        ge=1,
        description=(
            "Maximum readable project documents indexed per Linear source, newest updates first across all "
            "selected projects."
        ),
    )
    LINEAR_MAX_COMMENTS: int = Field(
        default=100,
        ge=1,
        description="Maximum comments indexed per selected Linear issue when comments are included.",
    )
    # 25,000 items: years of unarchived issues for one team, at 5% of the 5,000 requests an hour
    # Linear documents for an OAuth app's user (its MCP server states no limit of its own).
    LINEAR_MAX_PAGES: int = Field(
        default=250,
        ge=1,
        description=(
            "Maximum pages, of up to 100 items, one sync reads from each listing of a Linear team or project. "
            "A listing that needs more fails the sync and keeps the index. Raising it lets larger teams sync, "
            "with more requests to Linear and longer syncs."
        ),
    )

    MCP_OAUTH_REDIRECT_URI: Optional[str] = Field(
        default=None, description="Public callback URL for MCP OAuth; unset derives it from CONNECTOR_REDIRECT_BASE_URI."
    )
    MCP_APPS_ENABLED: bool = Field(
        default=True,
        description=(
            "Render MCP Apps (interactive views an MCP server ships with its tools, such as Excalidraw's canvas) "
            "inline in chat. Needs a sandbox origin (MCP_APPS_SANDBOX_URL); without one the chat shows the "
            "ordinary tool step and app-only tools stay offered to the model, as with this off."
        ),
    )
    MCP_APPS_SANDBOX_URL: Optional[str] = Field(
        default=None,
        description=(
            "Address of the MCP Apps sandbox page, <origin>/api/mcp_apps/sandbox, on an origin other than the app's, "
            "e.g. a sandbox. subdomain pointed at this API. Unset on a loopback API_URL uses the other loopback "
            "name (localhost and 127.0.0.1 are different origins); unset elsewhere turns MCP Apps off."
        ),
    )
