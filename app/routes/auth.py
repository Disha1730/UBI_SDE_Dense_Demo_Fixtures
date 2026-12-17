import re
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from psycopg import errors
from pydantic import BaseModel, Field

from .. import auth, db

router = APIRouter(prefix="/api")
_failures: dict[str, list[float]] = {}


class Signup(BaseModel):
    firm_name: str = Field(min_length=2, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(max_length=200)
    password: str = Field(min_length=8, max_length=200)


class Login(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


class AcceptInvite(BaseModel):
    token: str = Field(max_length=200)
    name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=8, max_length=200)


def _email(raw: str) -> str:
    email = raw.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(422, "Enter a valid email address")
    return email


@router.post("/signup")
def signup(body: Signup, response: Response):
    """Signing up always creates a new firm. Joining an existing one needs an invite."""
    try:
        with db.tx() as conn:
            firm = conn.execute("INSERT INTO firms (name) VALUES (%s) RETURNING id", (body.firm_name.strip(),)).fetchone()
            user = conn.execute(
                "INSERT INTO users (firm_id, email, name, password_hash, role) VALUES (%s,%s,%s,%s,'owner') RETURNING id",
                (firm["id"], _email(body.email), body.name.strip(), auth.hash_password(body.password))).fetchone()
    except errors.UniqueViolation:
        raise HTTPException(409, "That email is already registered")
    auth.start_session(response, user["id"])
    return {"ok": True}


@router.post("/login")
def login(body: Login, response: Response):
    email = body.email.strip().lower()
    recent = [t for t in _failures.get(email, []) if time.monotonic() - t < 300]
    if len(recent) >= 10:
        raise HTTPException(429, "Too many failed attempts; try again in a few minutes")
    user = db.one("SELECT id, password_hash FROM users WHERE email = %s", email)
    if not user or not auth.check_password(body.password, user["password_hash"]):
        _failures[email] = recent + [time.monotonic()]
        raise HTTPException(401, "Wrong email or password")
    auth.start_session(response, user["id"])
    return {"ok": True}


@router.post("/logout")
def logout(request: Request, response: Response):
    auth.end_session(request, response)
    return {"ok": True}


@router.get("/me")
def me(user: dict = Depends(auth.current_user)):
    return user


@router.get("/invites/{token}")
def invite_info(token: str):
    invite = db.one("""SELECT i.email, i.role, f.name AS firm_name FROM invites i JOIN firms f ON f.id = i.firm_id
                       WHERE i.token_hash = %s AND i.used_at IS NULL AND i.expires_at > now()""",
                    auth.token_hash(token))
    if not invite:
        raise HTTPException(404, "This invite link is invalid or has been used")
    return invite


@router.post("/invites/accept")
def accept_invite(body: AcceptInvite, response: Response):
    try:
        with db.tx() as conn:
            invite = conn.execute(
                """UPDATE invites SET used_at = now() WHERE token_hash = %s AND used_at IS NULL AND expires_at > now()
                   RETURNING firm_id, email, role, workspace_id""", (auth.token_hash(body.token),)).fetchone()
            if not invite:
                raise HTTPException(404, "This invite link is invalid or has been used")
            user = conn.execute(
                "INSERT INTO users (firm_id, email, name, password_hash, role) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (invite["firm_id"], invite["email"], body.name.strip(), auth.hash_password(body.password),
                 invite["role"])).fetchone()
            if invite["workspace_id"]:
                conn.execute("INSERT INTO assignments (workspace_id, user_id) VALUES (%s, %s)",
                             (invite["workspace_id"], user["id"]))
    except errors.UniqueViolation:
        raise HTTPException(409, "That email is already registered")
    auth.start_session(response, user["id"])
    return {"ok": True}


def new_invite(conn, firm_id, email: str, role: str, workspace_id) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute("""INSERT INTO invites (token_hash, firm_id, email, role, workspace_id, expires_at)
                    VALUES (%s,%s,%s,%s,%s, now() + interval '7 days')""",
                 (auth.token_hash(token), firm_id, _email(email), role, workspace_id))
    return token
