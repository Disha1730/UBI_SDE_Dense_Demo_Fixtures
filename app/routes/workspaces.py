"""Client workspaces, members, assignments and invites. Writes are owner/admin only."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from psycopg import errors
from pydantic import BaseModel, Field

from .. import access, db
from ..auth import current_user
from .auth import new_invite

router = APIRouter(prefix="/api")


class NewWorkspace(BaseModel):
    name: str = Field(min_length=2, max_length=100)


class NewInvite(BaseModel):
    email: str = Field(max_length=200)
    role: str = Field(pattern="^(admin|accountant|client)$")
    workspace_id: UUID | None = None


@router.get("/workspaces")
def list_workspaces(user: dict = Depends(current_user)):
    return db.many(
        """SELECT w.id, w.name FROM workspaces w
           WHERE w.firm_id = %s AND (%s OR EXISTS
                 (SELECT 1 FROM assignments a WHERE a.workspace_id = w.id AND a.user_id = %s))
           ORDER BY w.name""",
        user["firm_id"], user["role"] in access.ADMIN_ROLES, user["id"])


@router.post("/workspaces")
def create_workspace(body: NewWorkspace, user: dict = Depends(access.require_admin)):
    try:
        return db.one("INSERT INTO workspaces (firm_id, name) VALUES (%s, %s) RETURNING id, name",
                      user["firm_id"], body.name.strip())
    except errors.UniqueViolation:
        raise HTTPException(409, "A client workspace with that name already exists")


@router.get("/members")
def members(user: dict = Depends(access.require_admin)):
    return db.many(
        """SELECT u.id, u.name, u.email, u.role,
                  COALESCE(array_agg(a.workspace_id) FILTER (WHERE a.workspace_id IS NOT NULL), '{}') AS workspace_ids
           FROM users u LEFT JOIN assignments a ON a.user_id = u.id
           WHERE u.firm_id = %s GROUP BY u.id ORDER BY u.created_at""", user["firm_id"])


@router.post("/invites")
def invite(body: NewInvite, user: dict = Depends(access.require_admin)):
    if body.role == "client" and not body.workspace_id:
        raise HTTPException(422, "A client user must be invited to one client workspace")
    if body.role == "admin" and user["role"] != "owner":
        raise HTTPException(403, "Only the owner can invite admins")
    if body.workspace_id and not access.find_workspace(user, body.workspace_id):
        raise HTTPException(404, "Client workspace not found")
    if db.one("SELECT 1 FROM users WHERE email = %s", body.email.strip().lower()):
        raise HTTPException(409, "That email already has an account")
    with db.tx() as conn:
        token = new_invite(conn, user["firm_id"], body.email, body.role, body.workspace_id)
    return {"invite_path": f"/#/invite/{token}"}


def _assignable(user: dict, workspace_id: UUID, member_id: UUID) -> None:
    member = db.one("SELECT role FROM users WHERE id = %s AND firm_id = %s", member_id, user["firm_id"])
    if not member or not access.find_workspace(user, workspace_id):
        raise HTTPException(404, "Workspace or member not found")
    if member["role"] == "client":
        other = db.one("SELECT 1 FROM assignments WHERE user_id = %s AND workspace_id <> %s", member_id, workspace_id)
        if other:
            raise HTTPException(409, "A client user can belong to only one client workspace")


@router.put("/workspaces/{workspace_id}/assignments/{member_id}")
def assign(workspace_id: UUID, member_id: UUID, user: dict = Depends(access.require_admin)):
    _assignable(user, workspace_id, member_id)
    db.run("INSERT INTO assignments (workspace_id, user_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
           workspace_id, member_id)
    return {"ok": True}


@router.delete("/workspaces/{workspace_id}/assignments/{member_id}")
def unassign(workspace_id: UUID, member_id: UUID, user: dict = Depends(access.require_admin)):
    if not access.find_workspace(user, workspace_id):
        raise HTTPException(404, "Client workspace not found")
    db.run("DELETE FROM assignments WHERE workspace_id = %s AND user_id = %s", workspace_id, member_id)
    return {"ok": True}


@router.get("/ops")
def operations(user: dict = Depends(access.require_admin)):
    """Backlog signals for this firm only."""
    return db.one(
        """SELECT count(*) FILTER (WHERE state = 'queued') AS queued,
                  count(*) FILTER (WHERE state = 'running') AS running,
                  count(*) FILTER (WHERE state = 'failed') AS failed,
                  COALESCE(EXTRACT(epoch FROM now() - min(created_at) FILTER (WHERE state = 'queued')), 0)::int
                      AS oldest_queued_seconds
           FROM jobs WHERE firm_id = %s""", user["firm_id"])
