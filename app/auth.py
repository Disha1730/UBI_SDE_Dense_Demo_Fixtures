import base64
import hashlib
import hmac
import secrets

from fastapi import HTTPException, Request, Response

from . import config, db

COOKIE = "pd_session"
SESSION_DAYS = 7


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def check_password(password: str, stored: str) -> bool:
    salt_b64, digest_b64 = stored.split("$", 1)
    digest = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), n=2**14, r=8, p=1)
    return hmac.compare_digest(digest, base64.b64decode(digest_b64))


def token_hash(token: str) -> str:
    """Only hashes of session and invite tokens are stored."""
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(response: Response, user_id) -> None:
    token = secrets.token_urlsafe(32)
    db.run(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, now() + make_interval(days => %s))",
        token_hash(token), user_id, SESSION_DAYS,
    )
    response.set_cookie(
        COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True,
        samesite="lax", secure=config.COOKIE_SECURE, path="/",
    )


def end_session(request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE)
    if token:
        db.run("DELETE FROM sessions WHERE token_hash = %s", token_hash(token))
    response.delete_cookie(COOKIE, path="/")


def current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    user = token and db.one(
        """SELECT u.id, u.email, u.name, u.role, u.firm_id, f.name AS firm_name
           FROM sessions s JOIN users u ON u.id = s.user_id JOIN firms f ON f.id = u.firm_id
           WHERE s.token_hash = %s AND s.expires_at > now()""",
        token_hash(token),
    )
    if not user:
        raise HTTPException(401, "Sign in required")
    return user
