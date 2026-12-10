import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

import firebase_admin
from firebase_admin import auth as firebase_auth, credentials as firebase_credentials
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from fastapi import Depends, Header, HTTPException

from config import (
    ADMIN_EMAILS,
    BASE_DIR,
    FIREBASE_CREDENTIALS_PATH,
    FIREBASE_PROJECT_ID,
    SESSION_TTL_HOURS,
)

logger = logging.getLogger("placementgpt.auth")

AUTH_DB_PATH = BASE_DIR / "users.db"
_firebase_app = None
_google_request = google_requests.Request()


def _get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(AUTH_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _init_firebase_app() -> None:
    """Initialize Firebase Admin SDK once without requiring a committed key file."""
    global _firebase_app
    if _firebase_app is not None:
        return
    if firebase_admin._apps:
        _firebase_app = firebase_admin.get_app()
        return

    options = {"projectId": FIREBASE_PROJECT_ID} if FIREBASE_PROJECT_ID else None
    if FIREBASE_CREDENTIALS_PATH and os.path.exists(FIREBASE_CREDENTIALS_PATH):
        cred = firebase_credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
        _firebase_app = firebase_admin.initialize_app(cred, options=options)
        logger.info("Firebase Admin SDK initialized with service account credentials")
    else:
        _firebase_app = firebase_admin.initialize_app(options=options)
        logger.info("Firebase Admin SDK initialized for projectId=%s", FIREBASE_PROJECT_ID)


def init_auth_db() -> None:
    """Initialize users and sessions tables and apply non-destructive schema migrations."""
    with _get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
            )
            """
        )

        # Non-destructive migrations for existing databases
        user_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "role" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")

        session_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "expires_at" not in session_cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN expires_at TEXT")


def _hash_password(password: str, salt: bytes | None = None) -> str:
    if salt is None:
        salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    return f"{salt.hex()}:{digest.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, digest_hex = stored_hash.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        expected = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000).hex()
        return hmac.compare_digest(expected, digest_hex)
    except ValueError:
        return False


def _resolve_role(email: str, stored_role: str | None = None, claims: dict | None = None) -> str:
    """Determine effective role from server-side state (never from client input)."""
    if email.lower() in ADMIN_EMAILS:
        return "admin"
    if claims and claims.get("admin") is True:
        return "admin"
    if stored_role == "admin":
        return "admin"
    return "user"


def _create_session(conn: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=SESSION_TTL_HOURS)
    conn.execute(
        "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (token, user_id, now.isoformat(), expires_at.isoformat()),
    )
    return token


def register_user(name: str, email: str, password: str) -> dict:
    """Create a new local user account (always non-admin unless in ADMIN_EMAILS)."""
    clean_name = name.strip()
    clean_email = email.strip().lower()

    if not clean_name:
        raise HTTPException(status_code=400, detail="Name is required")
    if not clean_email or "@" not in clean_email:
        raise HTTPException(status_code=400, detail="Valid email is required")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")

    password_hash = _hash_password(password)
    now = datetime.now(timezone.utc).isoformat()
    role = _resolve_role(clean_email)

    with _get_connection() as conn:
        existing = conn.execute("SELECT id FROM users WHERE email = ?", (clean_email,)).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail="An account with this email already exists")

        cursor = conn.execute(
            "INSERT INTO users (name, email, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
            (clean_name, clean_email, password_hash, role, now),
        )
        user_id = cursor.lastrowid
        token = _create_session(conn, user_id)

    return {
        "token": token,
        "user": {
            "id": user_id,
            "name": clean_name,
            "email": clean_email,
            "role": role,
            "provider": "local",
        },
    }


def login_user(email: str, password: str) -> dict:
    """Authenticate an existing local user and return a new session token."""
    clean_email = email.strip().lower()
    if not clean_email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required")

    with _get_connection() as conn:
        row = conn.execute(
            "SELECT id, name, email, password_hash, role FROM users WHERE email = ?",
            (clean_email,),
        ).fetchone()

        if not row or not _verify_password(password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email or password")

        token = _create_session(conn, row["id"])
        role = _resolve_role(row["email"], stored_role=row["role"])

    return {
        "token": token,
        "user": {
            "id": row["id"],
            "name": row["name"],
            "email": row["email"],
            "role": role,
            "provider": "local",
        },
    }


def get_user_by_token(token: str) -> dict | None:
    """Look up a local user by session token, rejecting expired sessions."""
    if not token:
        return None

    with _get_connection() as conn:
        row = conn.execute(
            """
            SELECT u.id, u.name, u.email, u.role, s.expires_at
            FROM sessions s
            JOIN users u ON s.user_id = u.id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()

        if not row:
            return None

        if row["expires_at"]:
            try:
                expires_at = datetime.fromisoformat(row["expires_at"])
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) >= expires_at:
                    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                    return None
            except ValueError:
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                return None

    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
        "role": _resolve_role(row["email"], stored_role=row["role"]),
        "provider": "local",
    }


def verify_firebase_token(token: str) -> dict | None:
    """Verify a Firebase ID token using Firebase Admin SDK or Google public certificates."""
    if not token:
        return None
    try:
        if FIREBASE_CREDENTIALS_PATH and os.path.exists(FIREBASE_CREDENTIALS_PATH):
            _init_firebase_app()
            decoded = firebase_auth.verify_id_token(token, clock_skew_seconds=10)
        else:
            decoded = google_id_token.verify_firebase_token(
                token,
                _google_request,
                audience=FIREBASE_PROJECT_ID,
                clock_skew_in_seconds=10,
            )
    except Exception as exc:
        logger.warning("Firebase token verification failed: %s", exc)
        return None

    uid = decoded.get("uid") or decoded.get("sub") or decoded.get("user_id")
    email = (decoded.get("email") or "").strip().lower()
    name = decoded.get("name") or email or uid
    role = _resolve_role(email, claims=decoded)
    return {
        "id": uid,
        "name": name,
        "email": email,
        "role": role,
        "provider": "google",
    }


def extract_bearer_token(authorization: str | None) -> str | None:
    """Extract bearer token from Authorization header."""
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def authenticate_token(token: str | None) -> dict | None:
    """Authenticate either a local SQLite session token or a Firebase ID token."""
    if not token:
        return None
    local_user = get_user_by_token(token)
    if local_user:
        return local_user
    return verify_firebase_token(token)


def get_current_user(authorization: str | None = Header(default=None)) -> dict:
    """FastAPI dependency that enforces authentication on protected routes."""
    token = extract_bearer_token(authorization)
    user = authenticate_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def require_admin(current_user: dict = Depends(get_current_user)) -> dict:
    """FastAPI dependency that restricts access to administrator accounts."""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Administrator privileges required")
    return current_user


def check_auth_db() -> bool:
    """Verify the SQLite authentication database is reachable."""
    try:
        with _get_connection() as conn:
            conn.execute("SELECT 1")
        return True
    except sqlite3.Error:
        return False


def logout_token(token: str | None) -> None:
    """Invalidate a local session token."""
    if not token:
        return
    with _get_connection() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
