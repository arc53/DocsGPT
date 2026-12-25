"""Artifact metadata, restore and delete routes (parent-derived authz), and the visuals in answers.

Downloads are served by the native-async route in ``download.py``. A visual is
read only through ``/api/visuals``; the artifact routes don't know it.
"""

from __future__ import annotations

from flask import (
    current_app,
    jsonify,
    make_response,
    request,
)
from flask_restx import Namespace, Resource
from sqlalchemy import text

from docsgpt.activity.common import in_workspace_sql, owner_team_sql, workspace_params
from docsgpt.api import api
from docsgpt.api.pat.rules import allowed_ids
from docsgpt.api.user.artifacts.authz import (
    _shared_row_for,
    agent_key_reads_conversation,
    authorize_artifact,
    authorize_artifact_write,
    resolve_principal,
    user_can_access_conversation,
)
from docsgpt.api.user.workflow_runs.access import visible_run
from docsgpt.storage.db.base_repository import looks_like_uuid
from docsgpt.storage.db.repositories.artifacts import ArtifactsRepository
from docsgpt.storage.db.repositories.conversations import ConversationsRepository
from docsgpt.storage.db.session import db_readonly, db_session
from docsgpt.storage.storage_creator import StorageCreator
from docsgpt.visuals import mode as visuals_mode
from docsgpt.visuals.text import visual_blocks
from docsgpt.workspaces.context import WorkspaceError, current_workspace

artifacts_ns = Namespace("artifacts", description="Artifact operations", path="/api")


def _artifact_summary(artifact: dict, *, with_parents: bool = True) -> dict:
    """Project an artifact identity row to its API metadata shape (owner id withheld).

    Args:
        artifact: The artifact's row.
        with_parents: Whether to name the chat, message and run it belongs to.
            Not to someone reading through a share link: a promptable link's
            page has the agent's key, which can go on with a chat it can name.
    """
    def parent(key: str) -> str | None:
        return str(artifact[key]) if with_parents and artifact.get(key) is not None else None

    return {
        "id": str(artifact.get("id")),
        "conversation_id": parent("conversation_id"),
        "workflow_run_id": parent("workflow_run_id"),
        "message_id": parent("message_id"),
        "kind": artifact.get("kind"),
        "title": artifact.get("title"),
        "metadata": artifact.get("metadata"),
        "current_version": artifact.get("current_version"),
        # The current version's file, when the row was listed with it (list_artifacts).
        "filename": artifact.get("current_filename"),
        "mime_type": artifact.get("current_mime_type"),
        "created_at": _iso(artifact.get("created_at")),
        "updated_at": _iso(artifact.get("updated_at")),
    }


def _version_summary(version: dict, *, include_spec: bool = False) -> dict:
    """Project a version row to its API metadata shape (storage_path withheld)."""
    out = {
        "version": version.get("version"),
        "mime_type": version.get("mime_type"),
        "filename": version.get("filename"),
        "size": version.get("size"),
        "sha256": version.get("sha256"),
        "preview_text": version.get("preview_text"),
        "produced_by": version.get("produced_by"),
        "created_at": _iso(version.get("created_at")),
    }
    if include_spec:
        out["spec"] = version.get("spec")
    return out


def _in_workspace(conn, rows: list, team_id) -> list:
    """The artifact rows of one workspace: their chat's, else their workflow run's workflow's.

    Args:
        conn: Open connection.
        rows: Artifact rows.
        team_id: The workspace's team, None for Personal (which shows no team's).

    Returns:
        list: The rows that belong there, in order.
    """
    ids = [str(r["id"]) for r in rows if r.get("id")]
    if not ids:
        return []
    team = (
        "CASE WHEN c.id IS NOT NULL THEN c.team_id::text "
        f"WHEN w.id IS NOT NULL THEN {owner_team_sql('w.user_id')} END"
    )
    kept = {
        str(r[0])
        for r in conn.execute(
            text(
                "SELECT a.id FROM artifacts a "
                "LEFT JOIN conversations c ON c.id = a.conversation_id "
                "LEFT JOIN workflow_runs r ON r.id = a.workflow_run_id "
                "LEFT JOIN workflows w ON w.id = r.workflow_id "
                f"WHERE a.id = ANY(CAST(:ids AS uuid[])) AND {in_workspace_sql(team)}"
            ),
            {"ids": ids, **workspace_params(team_id)},
        ).fetchall()
    }
    return [r for r in rows if str(r.get("id")) in kept]


def _iso(value):
    """ISO-format a datetime, passing through other values unchanged."""
    return value.isoformat() if hasattr(value, "isoformat") else value


@artifacts_ns.route("/artifacts")
class ListArtifacts(Resource):
    @api.doc(
        description=(
            "List artifacts for a conversation, workflow run, or the caller. The caller's own list is "
            "per workspace (the X-DocsGPT-Workspace header; Personal without it)."
        )
    )
    def get(self):
        principal = resolve_principal()
        user_id = principal.user_id
        conversation_id = request.args.get("conversation_id")
        workflow_run_id = request.args.get("workflow_run_id")
        share_token = request.args.get("share_token")

        if not user_id and not share_token:
            return make_response(jsonify({"success": False, "message": "Authentication required"}), 401)

        # Gate UUID-shape before any CAST(:id AS uuid) reaches the repo, so a
        # malformed id is rejected cleanly instead of poisoning the transaction.
        if conversation_id and not looks_like_uuid(conversation_id):
            return make_response(jsonify({"success": False, "message": "Invalid conversation_id"}), 400)
        if workflow_run_id and not looks_like_uuid(workflow_run_id):
            return make_response(jsonify({"success": False, "message": "Invalid workflow_run_id"}), 400)

        try:
            with db_readonly() as conn:
                repo = ArtifactsRepository(conn)
                if principal.is_agent_scoped:
                    # A low-trust agent api_key is embedded in public widget JS and
                    # shared by every anonymous visitor, so it may NOT enumerate the
                    # agent's artifacts. The unguessable conversation_id (UUIDv4) is
                    # the only per-visitor secret: require it as a bearer capability
                    # and scope the query to it. Workflow runs are not agent-scoped,
                    # so reject that filter.
                    if workflow_run_id:
                        return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                    if not conversation_id:
                        return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                    rows = (
                        repo.list_artifacts_for_agent(principal.agent_id, user_id, conversation_id=conversation_id)
                        if agent_key_reads_conversation(conn, conversation_id, principal)
                        else []
                    )
                elif conversation_id:
                    if not user_can_access_conversation(conn, conversation_id, user_id, share_token):
                        return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                    rows = repo.list_artifacts(conversation_id=conversation_id)
                    # Owner / shared_with collaborator sees every artifact; a
                    # share-token caller is confined to the shared first_n_queries
                    # snapshot (drop artifacts whose message is outside it or NULL).
                    conv_repo = ConversationsRepository(conn)
                    is_owner = bool(user_id and conv_repo.get(conversation_id, user_id) is not None)
                    if not is_owner:
                        shared = _shared_row_for(conn, conversation_id, share_token)
                        first_n = int(shared.get("first_n_queries") or 0) if shared else 0
                        snapshot_ids = conv_repo.first_n_message_ids(conversation_id, first_n)
                        rows = [
                            r
                            for r in rows
                            if r.get("message_id") is not None and str(r.get("message_id")) in snapshot_ids
                        ]
                elif workflow_run_id:
                    # As the run itself reads: the runner's own, and not once they left the team it ran in.
                    if visible_run(conn, workflow_run_id, user_id, allowed_ids(request, "agents")) is None:
                        return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                    # The run's attached documents are the caller's own uploads; list only what it produced.
                    rows = repo.list_artifacts(workflow_run_id=workflow_run_id, include_run_inputs=False)
                else:
                    if not user_id:
                        return make_response(
                            jsonify({"success": False, "message": "Authentication required"}),
                            401,
                        )
                    try:
                        workspace = current_workspace(conn)
                    except WorkspaceError as err:
                        return err.response()
                    rows = _in_workspace(conn, repo.list_artifacts(user_id=user_id), workspace.team_id)

            return make_response(
                jsonify({"success": True, "artifacts": [_artifact_summary(r) for r in rows]}),
                200,
            )
        except Exception as err:
            current_app.logger.error(f"Error listing artifacts: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)


@artifacts_ns.route("/artifacts/<artifact_id>")
class GetArtifact(Resource):
    @api.doc(description="Get an artifact's metadata, version list, and current spec")
    def get(self, artifact_id: str):
        if not looks_like_uuid(artifact_id):
            return make_response(jsonify({"success": False, "message": "Artifact not found"}), 404)
        principal = resolve_principal()
        try:
            with db_readonly() as conn:
                repo = ArtifactsRepository(conn)
                artifact = repo.get_artifact(artifact_id)
                if artifact is None:
                    return make_response(jsonify({"success": False, "message": "Artifact not found"}), 404)
                if not authorize_artifact(conn, artifact, principal):
                    return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                versions = repo.list_versions(artifact_id)
                current = repo.get_version(artifact_id, artifact.get("current_version"))

            payload = _artifact_summary(artifact, with_parents=not request.args.get("share_token"))
            payload["versions"] = [_version_summary(v) for v in versions]
            payload["spec"] = current.get("spec") if current else None
            return make_response(jsonify({"success": True, "artifact": payload}), 200)
        except Exception as err:
            current_app.logger.error(f"Error retrieving artifact: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)

    @api.doc(description="Delete an artifact and all its versions (owner only)")
    def delete(self, artifact_id: str):
        if not looks_like_uuid(artifact_id):
            return make_response(jsonify({"success": False, "message": "Artifact not found"}), 404)
        principal = resolve_principal()
        try:
            with db_session() as conn:
                repo = ArtifactsRepository(conn)
                artifact = repo.get_artifact(artifact_id)
                if artifact is None:
                    return make_response(jsonify({"success": False, "message": "Artifact not found"}), 404)
                # Delete is a WRITE: only the parent owner may delete; share
                # links / read-only collaborators are denied (read access only).
                if not authorize_artifact_write(conn, artifact, principal):
                    return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                storage_paths = repo.delete_artifact(artifact_id)
            # Reap the bytes best-effort AFTER the row delete commits.
            _reap_storage(storage_paths)
            return make_response(jsonify({"success": True}), 200)
        except Exception as err:
            current_app.logger.error(f"Error deleting artifact: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 500)


def _reap_storage(paths: list) -> None:
    """Best-effort delete artifact bytes after the DB rows are gone; never raises."""
    if not paths:
        return
    try:
        storage = StorageCreator.get_storage()
    except Exception:
        current_app.logger.warning("artifact delete: storage unavailable", exc_info=True)
        return
    for path in paths:
        try:
            storage.delete_file(path)
        except Exception:
            current_app.logger.warning("artifact delete: failed to delete bytes %s", path, exc_info=True)


@artifacts_ns.route("/artifacts/<artifact_id>/versions/<int:version>")
class GetArtifactVersion(Resource):
    @api.doc(description="Get a single artifact version's metadata and spec")
    def get(self, artifact_id: str, version: int):
        if not looks_like_uuid(artifact_id):
            return make_response(jsonify({"success": False, "message": "Artifact not found"}), 404)
        principal = resolve_principal()
        try:
            with db_readonly() as conn:
                repo = ArtifactsRepository(conn)
                artifact = repo.get_artifact(artifact_id)
                if artifact is None:
                    return make_response(jsonify({"success": False, "message": "Artifact not found"}), 404)
                if not authorize_artifact(conn, artifact, principal):
                    return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                version_row = repo.get_version(artifact_id, version)
            if version_row is None:
                return make_response(jsonify({"success": False, "message": "Version not found"}), 404)
            return make_response(
                jsonify({"success": True, "version": _version_summary(version_row, include_spec=True)}),
                200,
            )
        except Exception as err:
            current_app.logger.error(f"Error retrieving artifact version: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)


@artifacts_ns.route("/artifacts/<artifact_id>/restore")
class RestoreArtifact(Resource):
    @api.doc(description="Restore a prior version by appending it as the new current version")
    def post(self, artifact_id: str):
        if not looks_like_uuid(artifact_id):
            return make_response(jsonify({"success": False, "message": "Artifact not found"}), 404)
        principal = resolve_principal()
        data = request.get_json(silent=True) or {}
        target_version = data.get("version")
        if target_version is None:
            return make_response(jsonify({"success": False, "message": "Missing version"}), 400)
        try:
            target_version = int(target_version)
        except (ValueError, TypeError):
            return make_response(jsonify({"success": False, "message": "Invalid version"}), 400)

        try:
            with db_session() as conn:
                repo = ArtifactsRepository(conn)
                artifact = repo.get_artifact(artifact_id)
                if artifact is None:
                    return make_response(jsonify({"success": False, "message": "Artifact not found"}), 404)
                # Restore is a WRITE (it appends a new current version); share
                # links / shared_with collaborators inherit read access only, so
                # gate on the stricter owner-required write check.
                if not authorize_artifact_write(conn, artifact, principal):
                    return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                source = repo.get_version(artifact_id, target_version)
                if source is None:
                    return make_response(jsonify({"success": False, "message": "Version not found"}), 404)
                new_version = repo.append_version(
                    artifact_id,
                    mime_type=source.get("mime_type"),
                    filename=source.get("filename"),
                    storage_path=source.get("storage_path"),
                    size=source.get("size"),
                    sha256=source.get("sha256"),
                    spec=source.get("spec"),
                    preview_text=source.get("preview_text"),
                    produced_by=source.get("produced_by"),
                )
            return make_response(
                jsonify({"success": True, "version": _version_summary(new_version, include_spec=True)}),
                200,
            )
        except Exception as err:
            current_app.logger.error(f"Error restoring artifact: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)


@artifacts_ns.route("/visuals/<visual_id>")
class GetVisual(Resource):
    @api.doc(
        description=(
            "Get a visual shown in an answer, for whoever may read that answer. ``mode`` is the instance's setting "
            "now: with ``off``, ``html`` is null and ``blocks`` has the page's text and tables."
        ),
        params={"share_token": "A share link's token, for a visual in the answers it shares."},
    )
    def get(self, visual_id: str):
        principal = resolve_principal()
        try:
            with db_readonly() as conn:
                visual = ArtifactsRepository(conn).get_visual(visual_id) if looks_like_uuid(visual_id) else None
                if visual is None:
                    return make_response(jsonify({"success": False, "message": "Visual not found"}), 404)
                if not authorize_artifact(conn, visual, principal):
                    return make_response(jsonify({"success": False, "message": "Forbidden"}), 403)
                mode = visuals_mode.read(conn)
            off = mode == visuals_mode.OFF
            payload = {
                "id": visual_id,
                "title": visual["title"],
                "mode": mode,
                "html": None if off else visual["html"],
                "blocks": visual_blocks(visual["html"]) if off else None,
            }
            return make_response(jsonify({"success": True, "visual": payload}), 200)
        except Exception as err:
            current_app.logger.error(f"Error retrieving visual: {err}", exc_info=True)
            return make_response(jsonify({"success": False}), 400)
