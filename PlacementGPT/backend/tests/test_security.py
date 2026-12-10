import os
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import patch

os.environ.setdefault("HF_HUB_OFFLINE", "1")

import pytest
from fastapi.testclient import TestClient

import app as app_module
import auth as auth_module


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """Provide an isolated TestClient using a temporary SQLite DB and uploads dir."""
    test_db = tmp_path / "test_users.db"
    test_uploads = tmp_path / "uploads"
    test_uploads.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(auth_module, "AUTH_DB_PATH", test_db)
    monkeypatch.setattr(auth_module, "ADMIN_EMAILS", {"admin@example.com"})
    monkeypatch.setattr(app_module, "UPLOADS_DIR", test_uploads)

    auth_module.init_auth_db()

    with TestClient(app_module.app) as test_client:
        yield test_client


def _register_and_login(client: TestClient, name: str, email: str, password: str) -> str:
    reg = client.post("/auth/register", json={"name": name, "email": email, "password": password})
    assert reg.status_code == 200
    return reg.json()["token"]


def test_unauthenticated_requests_rejected(client: TestClient):
    assert client.get("/auth/me").status_code == 401
    assert client.post("/chat", json={"question": "What is binary search?"}).status_code == 401
    assert client.get("/documents").status_code == 401
    assert client.post("/ingest").status_code == 401
    assert client.post(
        "/upload",
        files={"file": ("notes.pdf", BytesIO(b"%PDF-1.4\ntest"), "application/pdf")},
    ).status_code == 401


def test_valid_local_login_and_me(client: TestClient):
    _register_and_login(client, "Student User", "student@example.com", "secret123")

    login = client.post("/auth/login", json={"email": "student@example.com", "password": "secret123"})
    assert login.status_code == 200
    data = login.json()
    assert data["token"]
    assert data["user"]["email"] == "student@example.com"
    assert data["user"]["role"] == "user"

    me = client.get("/auth/me", headers={"Authorization": f"Bearer {data['token']}"})
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "student@example.com"


def test_invalid_login_rejected(client: TestClient):
    _register_and_login(client, "Student User", "student@example.com", "secret123")

    bad_pw = client.post("/auth/login", json={"email": "student@example.com", "password": "wrong"})
    assert bad_pw.status_code == 401

    unknown = client.post("/auth/login", json={"email": "nobody@example.com", "password": "secret123"})
    assert unknown.status_code == 401


def test_valid_firebase_login(client: TestClient):
    decoded = {"sub": "fb-uid-1", "email": "googleuser@example.com", "name": "Google User"}
    with patch.object(
        auth_module.google_id_token, "verify_firebase_token", return_value=decoded
    ):
        me = client.get("/auth/me", headers={"Authorization": "Bearer fake-firebase-id-token"})
        assert me.status_code == 200
        user = me.json()["user"]
        assert user["id"] == "fb-uid-1"
        assert user["email"] == "googleuser@example.com"
        assert user["provider"] == "google"
        assert user["role"] == "user"


def test_unauthorized_upload_and_invalid_pdf_rejected(client: TestClient):
    # Unauthenticated upload -> 401
    unauth = client.post(
        "/upload",
        files={"file": ("notes.pdf", BytesIO(b"%PDF-1.4\ntest"), "application/pdf")},
    )
    assert unauth.status_code == 401

    # Authenticated non-PDF content -> 400
    token = _register_and_login(client, "Student", "student@example.com", "secret123")
    bad_file = client.post(
        "/upload",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("malware.pdf", BytesIO(b"not a pdf"), "application/pdf")},
    )
    assert bad_file.status_code == 400

    # Authenticated path traversal filename -> sanitized safely inside uploads dir
    with patch.object(app_module, "process_pdf", return_value=(["chunk1"], [{"source": "evil.pdf", "category": "Uploads", "page": 1, "chunk_id": 0}], ["id1"])), patch.object(
        app_module.rag_service, "add_chunks", return_value=1
    ):
        res = client.post(
            "/upload",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": ("../../evil.pdf", BytesIO(b"%PDF-1.4\nhello"), "application/pdf")},
        )
        assert res.status_code == 200
        assert res.json()["filename"] == "evil.pdf"
        assert (app_module.UPLOADS_DIR / "evil.pdf").exists()


def test_unauthorized_ingestion_and_admin_ingestion(client: TestClient):
    # Unauthenticated -> 401
    assert client.post("/ingest").status_code == 401

    # Regular authenticated user -> 403 Forbidden
    user_token = _register_and_login(client, "Student", "student@example.com", "secret123")
    res_user = client.post("/ingest", headers={"Authorization": f"Bearer {user_token}"})
    assert res_user.status_code == 403

    # Admin user -> 200 OK
    admin_token = _register_and_login(client, "Admin", "admin@example.com", "adminpass123")
    with patch.object(app_module, "ingest_all_pdfs", return_value=5):
        res_admin = client.post("/ingest", headers={"Authorization": f"Bearer {admin_token}"})
        assert res_admin.status_code == 200
        assert res_admin.json()["chunks_added"] == 5


def test_authorized_chat(client: TestClient):
    token = _register_and_login(client, "Student", "student@example.com", "secret123")
    mock_reply = {"answer": "Binary search runs in O(log n).", "sources": [], "model": "llama3.2:3b"}
    with patch.object(app_module.chatbot_service, "ask", return_value=mock_reply):
        res = client.post(
            "/chat",
            headers={"Authorization": f"Bearer {token}"},
            json={"question": "Explain binary search"},
        )
        assert res.status_code == 200
        assert res.json()["answer"] == "Binary search runs in O(log n)."


def test_logout_and_expired_sessions(client: TestClient):
    token = _register_and_login(client, "Student", "student@example.com", "secret123")

    # Logout invalidates token
    out = client.post("/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert out.status_code == 200
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    # Expired session is rejected
    token2 = _register_and_login(client, "Student 2", "student2@example.com", "secret123")
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with auth_module._get_connection() as conn:
        conn.execute("UPDATE sessions SET expires_at = ? WHERE token = ?", (past, token2))

    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token2}"}).status_code == 401
