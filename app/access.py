"""The only place tenant and client boundaries are decided.

Every workspace-scoped route depends on `require_workspace`. Missing and forbidden
resources both answer 404 so IDs from other firms cannot be probed.
"""
from uuid import UUID

from fastapi import Depends, HTTPException

from . import db
from .auth import current_user

ADMIN_ROLES = ("owner", "admin")


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user["role"] not in ADMIN_ROLES:
        raise HTTPException(403, "Only a firm owner or admin can do this")
    return user


def find_workspace(user: dict, workspace_id) -> dict | None:
    return db.one(
        """SELECT w.id, w.firm_id, w.name, w.index_version FROM workspaces w
           WHERE w.id = %s AND w.firm_id = %s
             AND (%s OR EXISTS (SELECT 1 FROM assignments a
                                WHERE a.workspace_id = w.id AND a.user_id = %s))""",
        workspace_id, user["firm_id"], user["role"] in ADMIN_ROLES, user["id"],
    )


def require_workspace(workspace_id: UUID, user: dict = Depends(current_user)) -> dict:
    workspace = find_workspace(user, workspace_id)
    if not workspace:
        raise HTTPException(404, "Client workspace not found")
    return {**workspace, "user": user}


def require_document(workspace: dict, document_id: UUID) -> dict:
    doc = db.one(
        "SELECT * FROM documents WHERE id = %s AND workspace_id = %s AND firm_id = %s",
        document_id, workspace["id"], workspace["firm_id"],
    )
    if not doc:
        raise HTTPException(404, "Document not found")
    return doc
