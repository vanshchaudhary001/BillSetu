import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import _auth_service
from app.api.routes import auth as auth_routes
from app.core.config import Settings, settings
from app.core.rate_limit import SlidingWindowRateLimiter
from app.core.security import hash_password, hash_session_token, verify_password
from app.main import app
from app.services.auth_service import (
    AuthService,
    AuthStore,
    BusinessRecord,
    MembershipRecord,
    UserRecord,
)


AUTH_COOKIE = "billsetu_session"
FRONTEND_ORIGIN = "http://localhost:4173"


@pytest.fixture
def client(monkeypatch, tmp_path) -> TestClient:
    database_path = str(tmp_path / "auth.sqlite3")
    monkeypatch.setattr(settings, "auth_database_path", database_path)
    monkeypatch.setattr(settings, "auth_session_ttl_seconds", 3600)
    monkeypatch.setattr(settings, "auth_cookie_secure", False)
    _auth_service.cache_clear()
    with TestClient(app) as test_client:
        yield test_client
    _auth_service.cache_clear()


def register(client: TestClient, email: str = "person@example.com") -> dict:
    response = client.post(
        "/api/auth/register",
        json={"email": email, "password": "correct horse battery"},
    )
    assert response.status_code == 201
    return response.json()


def test_registration_normalizes_email_and_returns_no_secrets(client, tmp_path):
    response = client.post(
        "/api/auth/register",
        json={"email": " Person@Example.COM ", "password": "correct horse battery"},
    )

    assert response.status_code == 201
    payload = response.json()
    assert payload["email"] == "person@example.com"
    assert set(payload) == {"id", "email", "created_at", "updated_at", "is_active"}
    assert client.cookies.get(AUTH_COOKIE)
    assert client.cookies.get(AUTH_COOKIE) not in response.text

    database_path = tmp_path / "auth.sqlite3"
    with sqlite3.connect(database_path) as connection:
        stored_email, password_hash = connection.execute(
            "SELECT email, password_hash FROM users WHERE id = ?",
            (payload["id"],),
        ).fetchone()
        stored_session_hash = connection.execute(
            "SELECT session_id_hash FROM sessions WHERE user_id = ?",
            (payload["id"],),
        ).fetchone()[0]

    assert stored_email == "person@example.com"
    assert password_hash != "correct horse battery"
    assert verify_password("correct horse battery", password_hash)
    assert client.cookies.get(AUTH_COOKIE) not in stored_session_hash
    database_contents = database_path.read_bytes()
    assert b"correct horse battery" not in database_contents
    assert client.cookies.get(AUTH_COOKIE).encode() not in database_contents


def test_duplicate_registration_is_case_insensitive(client):
    register(client)

    response = client.post(
        "/api/auth/register",
        json={"email": "PERSON@EXAMPLE.COM", "password": "correct horse battery"},
    )

    assert response.status_code == 409


def test_registration_rejects_invalid_email_and_short_password(client):
    invalid_email = client.post(
        "/api/auth/register",
        json={"email": "not-an-email", "password": "correct horse battery"},
    )
    short_password = client.post(
        "/api/auth/register",
        json={"email": "person@example.com", "password": "short"},
    )

    assert invalid_email.status_code == 422
    assert short_password.status_code == 422


def test_scrypt_uses_unique_salts_and_malformed_hashes_fail_safely():
    first_hash = hash_password("correct horse battery")
    second_hash = hash_password("correct horse battery")

    assert first_hash != second_hash
    assert verify_password("correct horse battery", first_hash)
    assert not verify_password("wrong password", first_hash)
    assert not verify_password("correct horse battery", "malformed")
    assert not verify_password("correct horse battery", None)


def test_login_creates_fresh_cookie_session_and_rejects_bad_credentials(client):
    user = register(client)
    first_token = client.cookies.get(AUTH_COOKIE)

    response = client.post(
        "/api/auth/login",
        json={"email": "PERSON@example.com", "password": "correct horse battery"},
    )
    second_token = client.cookies.get(AUTH_COOKIE)

    assert response.status_code == 200
    assert response.json()["id"] == user["id"]
    assert first_token != second_token
    assert second_token not in response.text
    assert client.get("/api/auth/me").status_code == 200

    wrong_password = client.post(
        "/api/auth/login",
        json={"email": "person@example.com", "password": "incorrect password"},
    )
    unknown_user = client.post(
        "/api/auth/login",
        json={"email": "missing@example.com", "password": "incorrect password"},
    )
    assert wrong_password.status_code == unknown_user.status_code == 401
    assert wrong_password.json() == unknown_user.json()


def test_me_rejects_missing_and_invalid_sessions(client):
    assert client.get("/api/auth/me").status_code == 401

    client.cookies.set(AUTH_COOKIE, "invalid-session-token")
    assert client.get("/api/auth/me").status_code == 401


def test_me_rejects_expired_and_revoked_sessions(client, tmp_path):
    register(client)
    token = client.cookies.get(AUTH_COOKIE)
    database_path = tmp_path / "auth.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "UPDATE sessions SET expires_at = ? WHERE session_id_hash = ?",
            ("2000-01-01T00:00:00+00:00", hash_session_token(token)),
        )
    assert client.get("/api/auth/me").status_code == 401

    client.post("/api/auth/logout")
    register(client, "second@example.com")
    token = client.cookies.get(AUTH_COOKIE)
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "UPDATE sessions SET revoked_at = ? WHERE session_id_hash = ?",
            (datetime.now(timezone.utc).isoformat(), hash_session_token(token)),
        )
    assert client.get("/api/auth/me").status_code == 401


def test_me_rejects_inactive_users(client, tmp_path):
    register(client)
    database_path = tmp_path / "auth.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute("UPDATE users SET is_active = 0")

    assert client.get("/api/auth/me").status_code == 401


def test_logout_revokes_session_and_persists_auth_across_store_instances(client, tmp_path):
    user = register(client)
    token = client.cookies.get(AUTH_COOKIE)

    persistent_service = AuthService(AuthStore(str(tmp_path / "auth.sqlite3")), 3600)
    assert persistent_service.current_user(token).id == user["id"]

    response = client.post("/api/auth/logout")

    assert response.status_code == 200
    assert response.json() == {"status": "logged_out"}
    assert client.get("/api/auth/me").status_code == 401
    assert persistent_service.current_user(token) is None


def test_cookie_attributes_follow_secure_setting(client, monkeypatch):
    response = client.post(
        "/api/auth/register",
        json={"email": "person@example.com", "password": "correct horse battery"},
    )
    cookie = response.headers["set-cookie"].lower()

    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "max-age=3600" in cookie
    assert "secure" not in cookie

    monkeypatch.setattr(settings, "auth_cookie_secure", True)
    secure_response = client.post(
        "/api/auth/register",
        json={"email": "secure@example.com", "password": "correct horse battery"},
    )
    assert "secure" in secure_response.headers["set-cookie"].lower()


def test_auth_cookie_flow_is_credentialed_for_configured_frontend_origin(client):
    registration = client.post(
        "/api/auth/register",
        json={"email": "person@example.com", "password": "correct horse battery"},
        headers={"Origin": FRONTEND_ORIGIN},
    )
    current_user = client.get(
        "/api/auth/me",
        headers={"Origin": FRONTEND_ORIGIN},
    )

    assert registration.status_code == 201
    assert registration.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert registration.headers["access-control-allow-credentials"] == "true"
    assert "httponly" in registration.headers["set-cookie"].lower()
    assert current_user.status_code == 200
    assert current_user.headers["access-control-allow-origin"] == FRONTEND_ORIGIN
    assert current_user.headers["access-control-allow-credentials"] == "true"


def test_cookie_secure_default_is_environment_aware(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.delenv("AUTH_COOKIE_SECURE", raising=False)
    assert Settings().auth_cookie_secure is False

    monkeypatch.setenv("APP_ENV", "production")
    assert Settings().auth_cookie_secure is True

    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    assert Settings().auth_cookie_secure is False


def test_credentialed_cors_rejects_wildcard_origins():
    with pytest.raises(ValueError, match="explicit origins"):
        Settings(cors_allowed_origins=["*"])


def test_existing_invoice_and_document_routes_require_authentication(client):
    # Phase 8B-6: the request-body-only validation endpoint stays open because it
    # touches no persistent record; document records now require a session.
    invoice_response = client.post(
        "/api/invoices/validate",
        json={"invoice": {"invoice_number": "invalid"}},
    )
    document_response = client.get("/api/documents/unknown-document")

    assert invoice_response.status_code != 401
    assert document_response.status_code == 401


def test_auth_store_enables_wal_and_busy_timeout_on_every_connection(tmp_path):
    db_path = tmp_path / "auth.sqlite3"
    store = AuthStore(str(db_path))

    with store._connection() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        busy_timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]

    assert str(journal_mode).lower() == "wal"
    assert int(busy_timeout) == 30000
    assert int(foreign_keys) == 1


def test_auth_store_prunes_only_expired_sessions_and_is_idempotent(tmp_path):
    db_path = tmp_path / "auth.sqlite3"
    store = AuthStore(str(db_path))
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
    now_iso = now.isoformat(timespec="microseconds")
    expired_iso = (now - timedelta(seconds=1)).isoformat(timespec="microseconds")
    active_iso = (now + timedelta(seconds=3600)).isoformat(timespec="microseconds")

    user = UserRecord(
        id="u1",
        email="owner@example.com",
        password_hash=hash_password("correct horse battery"),
        created_at=now_iso,
        updated_at=now_iso,
        is_active=True,
    )
    biz = BusinessRecord(
        id="b1",
        name="My Business",
        created_at=now_iso,
        updated_at=now_iso,
        is_active=True,
    )
    mem = MembershipRecord(
        id="m1",
        user_id="u1",
        business_id="b1",
        role="owner",
        created_at=now_iso,
    )
    store.create_user_business_and_session(
        user,
        biz,
        mem,
        hash_session_token("expired-token"),
        expired_iso,
        None,
        "b1",
    )
    store.create_session(
        "u1",
        hash_session_token("active-token"),
        now_iso,
        active_iso,
        None,
        "b1",
    )

    assert store.prune_expired_sessions(now_iso) == 1
    assert store.prune_expired_sessions(now_iso) == 0

    assert store.get_user_for_session(hash_session_token("expired-token"), now_iso) is None
    assert store.get_user_for_session(hash_session_token("active-token"), now_iso) is not None
    assert store.get_business("b1") is not None


def test_legacy_auth_db_migrates_safely_with_wal(tmp_path):
    db_path = tmp_path / "legacy_auth.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            is_active INTEGER NOT NULL CHECK (is_active IN (0, 1))
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE sessions (
            session_id_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()

    store = AuthStore(str(db_path))
    with store._connection() as c:
        cols = {row["name"] for row in c.execute("PRAGMA table_info(sessions)").fetchall()}
        mode = c.execute("PRAGMA journal_mode").fetchone()[0]
    assert "active_business_id" in cols
    assert str(mode).lower() == "wal"


def test_sliding_window_rate_limiter_window_expiry_and_bounded_eviction():
    clock_now = [100.0]
    limiter = SlidingWindowRateLimiter(clock=lambda: clock_now[0], max_keys=2)

    assert limiter.check_and_record(("k1",), limit=2, window_seconds=60) == (True, 0)
    assert limiter.check_and_record(("k1",), limit=2, window_seconds=60) == (True, 0)
    allowed, retry_after = limiter.check_and_record(("k1",), limit=2, window_seconds=60)
    assert allowed is False
    assert retry_after == 60

    clock_now[0] = 161.0
    assert limiter.check_and_record(("k1",), limit=2, window_seconds=60) == (True, 0)

    assert limiter.check_and_record(("k2",), limit=2, window_seconds=60) == (True, 0)
    assert limiter.check_and_record(("k3",), limit=2, window_seconds=60) == (True, 0)
    assert len(limiter._buckets) <= 2


@pytest.fixture
def rate_limited_client(monkeypatch, tmp_path):
    clock_now = [1000.0]
    limiter = SlidingWindowRateLimiter(clock=lambda: clock_now[0])
    monkeypatch.setattr(auth_routes, "auth_rate_limiter", limiter)
    monkeypatch.setattr(settings, "auth_database_path", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setattr(settings, "auth_session_ttl_seconds", 3600)
    monkeypatch.setattr(settings, "auth_cookie_secure", False)
    monkeypatch.setattr(settings, "auth_rate_limit_window_seconds", 120)
    monkeypatch.setattr(settings, "auth_login_rate_limit_max_attempts", 3)
    monkeypatch.setattr(settings, "auth_register_rate_limit_max_attempts", 2)
    _auth_service.cache_clear()
    with TestClient(app) as test_client:
        yield test_client, clock_now
    _auth_service.cache_clear()


def test_login_rate_limiting_normalizes_email_prevents_enumeration_and_recovers(
    rate_limited_client,
):
    test_client, clock_now = rate_limited_client

    reg = test_client.post(
        "/api/auth/register",
        json={"email": "real@example.com", "password": "correct horse battery"},
    )
    assert reg.status_code == 201

    for variant in ("real@example.com", " REAL@EXAMPLE.COM ", "Real@Example.com"):
        r = test_client.post(
            "/api/auth/login",
            json={"email": variant, "password": "wrong password"},
        )
        assert r.status_code == 401

    blocked_real = test_client.post(
        "/api/auth/login",
        json={"email": "real@example.com", "password": "correct horse battery"},
    )
    assert blocked_real.status_code == 429
    assert int(blocked_real.headers["Retry-After"]) >= 1

    blocked_unknown = test_client.post(
        "/api/auth/login",
        json={"email": "unknown@example.com", "password": "wrong password"},
    )
    assert blocked_unknown.status_code == 429
    assert blocked_unknown.json() == blocked_real.json()

    clock_now[0] += 121.0
    ok = test_client.post(
        "/api/auth/login",
        json={"email": "real@example.com", "password": "correct horse battery"},
    )
    assert ok.status_code == 200
    assert test_client.cookies.get("billsetu_session")


def test_registration_rate_limiting_enforces_429_and_recovers(rate_limited_client):
    test_client, clock_now = rate_limited_client

    for idx in range(2):
        res = test_client.post(
            "/api/auth/register",
            json={"email": f"user{idx}@example.com", "password": "correct horse battery"},
        )
        assert res.status_code == 201

    blocked = test_client.post(
        "/api/auth/register",
        json={"email": "user2@example.com", "password": "correct horse battery"},
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1

    clock_now[0] += 121.0
    ok = test_client.post(
        "/api/auth/register",
        json={"email": "user2@example.com", "password": "correct horse battery"},
    )
    assert ok.status_code == 201
    assert test_client.cookies.get("billsetu_session")


def test_rate_limit_settings_reject_non_positive_values():
    with pytest.raises(ValueError):
        Settings(auth_rate_limit_window_seconds=0)
    with pytest.raises(ValueError):
        Settings(auth_login_rate_limit_max_attempts=0)
    with pytest.raises(ValueError):
        Settings(auth_register_rate_limit_max_attempts=-1)
