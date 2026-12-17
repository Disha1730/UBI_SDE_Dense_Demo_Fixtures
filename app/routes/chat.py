"""Questions and history. History is per client workspace and user; no earlier turn is sent to the model."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from .. import access, answer, db

router = APIRouter(prefix="/api/workspaces/{workspace_id}")


class Ask(BaseModel):
    question: str = Field(min_length=3, max_length=600)
    document_id: UUID | None = None


@router.post("/ask")
def ask(body: Ask, workspace: dict = Depends(access.require_workspace)):
    if body.document_id:
        doc = access.require_document(workspace, body.document_id)
        if doc["status"] != "ready":
            raise HTTPException(409, "That document is not ready yet")
    response = answer.answer(workspace, body.question.strip(), body.document_id)
    pending = db.one("SELECT count(*) AS n FROM documents WHERE workspace_id = %s AND status IN ('queued','processing')",
                     workspace["id"])["n"]
    response["documents_still_processing"] = pending  # the answer does not cover these yet
    db.run("INSERT INTO chat_messages (firm_id, workspace_id, user_id, question, response) VALUES (%s,%s,%s,%s,%s)",
           workspace["firm_id"], workspace["id"], workspace["user"]["id"], body.question.strip(), Jsonb(response))
    return response


@router.get("/chat")
def history(workspace: dict = Depends(access.require_workspace)):
    rows = db.many("""SELECT response, created_at FROM chat_messages
                      WHERE workspace_id = %s AND firm_id = %s AND user_id = %s ORDER BY id DESC LIMIT 30""",
                   workspace["id"], workspace["firm_id"], workspace["user"]["id"])
    return list(reversed(rows))
