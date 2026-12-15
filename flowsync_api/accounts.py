"""FlowSync identities, invitations, and bearer sessions."""

import hashlib
import logging
import re
import secrets
from contextlib import contextmanager
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth import exceptions as google_errors
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from pydantic import BaseModel, Field
from psycopg.rows import dict_row

from settings import read_options

router = APIRouter(prefix="/api/v1", tags=["Accounts"])
logger = logging.getLogger("uvicorn.error")
bearer = HTTPBearer(auto_error=False)
Email = Annotated[str, Field(min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+$")]
Role = Literal["admin", "member"]
UserColumns = "id, email, role, active"
SessionCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


@contextmanager
def database():
    options = read_options()
    try:
        with psycopg.connect(
            host=options["db_host"],
            port=options["db_port"],
            dbname=options["db_name"],
            user=options["db_user"],
            password=options["db_password"],
            connect_timeout=3,
            options="-c statement_timeout=3000 -c lock_timeout=2000",
            row_factory=dict_row,
        ) as connection:
            yield connection
    except (KeyError, psycopg.Error) as error:
        logger.warning("FlowSync database operation failed (%s)", type(error).__name__)
        raise HTTPException(503, "FlowSync database unavailable or migration missing") from None


class GoogleLogin(BaseModel):
    id_token: str = Field(min_length=1, max_length=8192)


class Invitation(BaseModel):
    email: Email
    role: Role = "member"


class AccountUpdate(BaseModel):
    role: Role
    active: bool


class GoogleRequest(Request):
    def __call__(self, *args, **kwargs):
        kwargs["timeout"] = 5
        return super().__call__(*args, **kwargs)


def google_identity(token, client_id):
    try:
        claims = id_token.verify_oauth2_token(token, GoogleRequest(), client_id)
    except google_errors.TransportError:
        raise HTTPException(502, "Google identity verification unavailable") from None
    except (ValueError, google_errors.GoogleAuthError):
        raise HTTPException(401, "Invalid Google ID token") from None
    email = str(claims.get("email", "")).strip().lower()
    subject = claims.get("sub")
    if (
        not isinstance(subject, str)
        or not subject
        or claims.get("email_verified") is not True
        or not re.fullmatch(r"[^\s@]+@[^\s@]+", email)
        or not (email.endswith("@gmail.com") or claims.get("hd"))
    ):
        raise HTTPException(403, "A verified Gmail or Google Workspace account is required")
    return subject, email


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(credentials: SessionCredentials):
    if not credentials or len(credentials.credentials) > 128:
        raise HTTPException(401, "FlowSync bearer token required", headers={"WWW-Authenticate": "Bearer"})
    with database() as connection:
        user = connection.execute(
            f"""SELECT u.id, u.email, u.role, u.active
                FROM flowsync_app.sessions s JOIN flowsync_app.users u ON u.id = s.user_id
                WHERE s.token_hash = %s AND s.expires_at > now() AND u.active""",
            (token_hash(credentials.credentials),),
        ).fetchone()
    if user is None:
        raise HTTPException(401, "Invalid or expired FlowSync session", headers={"WWW-Authenticate": "Bearer"})
    return user


SignedIn = Annotated[dict, Depends(current_user)]


def require_admin(user: SignedIn):
    if user["role"] != "admin":
        raise HTTPException(403, "Administrator access required")
    return user


Admin = Annotated[dict, Depends(require_admin)]


@router.post("/auth/google")
def google_login(body: GoogleLogin, response: Response):
    options = read_options()
    client_id = options.get("google_client_id", "").strip()
    bootstrap_email = options.get("bootstrap_admin_email", "").strip().lower()
    if not client_id:
        raise HTTPException(503, "Google Login is not configured")
    subject, email = google_identity(body.id_token, client_id)
    session = secrets.token_urlsafe(32)
    with database() as connection:
        # Serialize identity binding and the first-admin bootstrap.
        connection.execute("SELECT pg_advisory_xact_lock(60415001)")
        user = connection.execute(
            f"SELECT {UserColumns}, google_sub FROM flowsync_app.users WHERE google_sub = %s",
            (subject,),
        ).fetchone()
        if user is None:
            user = connection.execute(
                f"SELECT {UserColumns}, google_sub FROM flowsync_app.users WHERE email = %s",
                (email,),
            ).fetchone()
            if user is None and email == bootstrap_email:
                user = connection.execute(
                    f"""INSERT INTO flowsync_app.users (email, role, google_sub)
                        SELECT %s, 'admin', %s
                        WHERE NOT EXISTS (SELECT 1 FROM flowsync_app.users)
                        RETURNING {UserColumns}, google_sub""",
                    (email, subject),
                ).fetchone()
            if user is None or not user["active"] or user["google_sub"] not in (None, subject):
                raise HTTPException(403, "This account is not invited")
            if user["google_sub"] is None:
                connection.execute(
                    "UPDATE flowsync_app.users SET google_sub = %s WHERE id = %s",
                    (subject, user["id"]),
                )
        if not user["active"]:
            raise HTTPException(403, "This account is disabled")
        connection.execute("DELETE FROM flowsync_app.sessions WHERE expires_at <= now()")
        connection.execute(
            """INSERT INTO flowsync_app.sessions (token_hash, user_id, expires_at)
               VALUES (%s, %s, now() + interval '8 hours')""",
            (token_hash(session), user["id"]),
        )
    response.headers["Cache-Control"] = "no-store"
    user.pop("google_sub")
    return {"access_token": session, "token_type": "Bearer", "expires_in": 28800, "user": user}


@router.post("/auth/logout", status_code=204)
def logout(user: SignedIn, credentials: SessionCredentials):
    with database() as connection:
        connection.execute(
            "DELETE FROM flowsync_app.sessions WHERE token_hash = %s AND user_id = %s",
            (token_hash(credentials.credentials), user["id"]),
        )


@router.get("/me")
def me(user: SignedIn):
    return user


@router.get("/admin/users")
def users(admin: Admin):
    with database() as connection:
        return connection.execute(
            f"SELECT {UserColumns} FROM flowsync_app.users ORDER BY id LIMIT 200"
        ).fetchall()


@router.post("/admin/invitations", status_code=201)
def invite(body: Invitation, admin: Admin):
    with database() as connection:
        user = connection.execute(
            f"""INSERT INTO flowsync_app.users (email, role)
                VALUES (%s, %s) ON CONFLICT (email) DO NOTHING
                RETURNING {UserColumns}""",
            (body.email.strip().lower(), body.role),
        ).fetchone()
    if user is None:
        raise HTTPException(409, "This email already has an invitation or account")
    return user


@router.put("/admin/users/{user_id}")
def update_user(user_id: int, update: AccountUpdate, admin: Admin):
    with database() as connection:
        connection.execute("SELECT pg_advisory_xact_lock(60415001)")
        actor = connection.execute(
            "SELECT role, active FROM flowsync_app.users WHERE id = %s", (admin["id"],)
        ).fetchone()
        if not actor or not actor["active"] or actor["role"] != "admin":
            raise HTTPException(403, "Administrator access required")
        if user_id == admin["id"] and (not update.active or update.role != "admin"):
            raise HTTPException(409, "Ask another administrator to change your own access")
        user = connection.execute(
            f"""UPDATE flowsync_app.users SET role = %s, active = %s
                WHERE id = %s RETURNING {UserColumns}""",
            (update.role, update.active, user_id),
        ).fetchone()
        if user is None:
            raise HTTPException(404, "Account not found")
        if not update.active:
            connection.execute("DELETE FROM flowsync_app.sessions WHERE user_id = %s", (user_id,))
    return user
