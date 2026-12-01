"""
Main user API routes - registers all namespace modules.
"""

from flask import Blueprint

from docsgpt.api import api
from .activity import activity_ns
from .agents import (
    agents_folders_ns,
    agents_guardrails_ns,
    agents_ns,
    agents_portability_ns,
    agents_sharing_ns,
    agents_webhooks_ns,
)
from .analytics import analytics_ns
from .artifacts import artifacts_ns
from .attachments import attachments_ns
from .background_jobs import background_jobs_ns
from .conversations import conversations_ns
from .folders import folders_ns
from .drafter import drafter_ns
from .mcp_apps import mcp_apps_ns
from .me import me_ns
from .models import models_ns
from .monitors import approvals_ns, monitors_ns, triggers_ns
from .notifications import notifications_ns
from .person_requests import person_requests_ns
from .prompts import prompts_ns
from .schedules import schedules_ns
from .sharing import sharing_ns
from .sources import (
    sources_chunks_ns,
    sources_ns,
    sources_search_ns,
    sources_upload_ns,
)
from .teams import teams_ns
from .tools import tools_mcp_ns, tools_ns
from .workflow_runs import workflow_runs_ns
from .workflows import workflows_ns
from .workspaces import workspaces_ns


user = Blueprint("user", __name__)

# Activity (the Now page, stopping a running answer)
api.add_namespace(activity_ns)

# Analytics
api.add_namespace(analytics_ns)

# Artifacts
api.add_namespace(artifacts_ns)

# Attachments
api.add_namespace(attachments_ns)

# Background jobs (the chat's job card)
api.add_namespace(background_jobs_ns)

# Conversations
api.add_namespace(conversations_ns)

# Folders (agents and knowledge; /api/agents/folders/* are agent-only aliases)
api.add_namespace(folders_ns)
# Draft with DocsGPT (fills a form from a description; session-only)
api.add_namespace(drafter_ns)

# Current user (identity + roles)
api.add_namespace(me_ns)

# MCP Apps (interactive tool views in chat)
api.add_namespace(mcp_apps_ns)

# Models
api.add_namespace(models_ns)

# Notifications (presence, Web Push subscriptions, unread marks)
api.add_namespace(notifications_ns)

# Agents (main, sharing, webhooks, folders, import/export)
api.add_namespace(agents_ns)
api.add_namespace(agents_sharing_ns)
api.add_namespace(agents_webhooks_ns)
api.add_namespace(agents_folders_ns)
api.add_namespace(agents_portability_ns)
api.add_namespace(agents_guardrails_ns)

# Monitors: public trigger and approval links, and the Monitors page
api.add_namespace(triggers_ns)
api.add_namespace(approvals_ns)
api.add_namespace(monitors_ns)

# Person requests (Ask a Person: read, answer, cancel)
api.add_namespace(person_requests_ns)

# Prompts
api.add_namespace(prompts_ns)

# Schedules
api.add_namespace(schedules_ns)

# Sharing
api.add_namespace(sharing_ns)

# Sources (main, chunks, retrieval test, upload)
api.add_namespace(sources_ns)
api.add_namespace(sources_chunks_ns)
api.add_namespace(sources_search_ns)
api.add_namespace(sources_upload_ns)

# Teams (CRUD, membership, resource-sharing grants)
api.add_namespace(teams_ns)

# Tools (main, MCP)
api.add_namespace(tools_ns)
api.add_namespace(tools_mcp_ns)

# Workflows, and the runs they leave behind
api.add_namespace(workflows_ns)
api.add_namespace(workflow_runs_ns)

# Workspaces (the switcher's list, moving items into and out of a team)
api.add_namespace(workspaces_ns)
