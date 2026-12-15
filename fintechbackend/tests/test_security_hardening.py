import os
import tempfile
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect

TEST_DATABASE = Path(tempfile.gettempdir()) / f"vaultic-hardening-{os.getpid()}.sqlite3"
TEST_WEBHOOK_SECRET = "test-webhook-secret-with-more-than-32-characters"
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_DATABASE.as_posix()}"
os.environ["ENVIRONMENT"] = "development"
os.environ["SECRET_KEY"] = "test-signing-secret-with-more-than-32-characters"
os.environ["VAULTIC_WEBHOOK_SECRET"] = TEST_WEBHOOK_SECRET
os.environ["CORS_ORIGINS"] = "http://testserver"

import main
from auth import create_access_token
from auth import hash_password
from config import Settings
from database_new import engine
from models import Transaction, User
from rate_limit import ProcessRateLimiter


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as test_client:
        yield test_client
    engine.dispose()
    TEST_DATABASE.unlink(missing_ok=True)


@pytest.fixture
def test_user(client):
    with Session(engine) as session:
        user = User(
            username="hardening-test-user",
            email="hardening-test@example.invalid",
            hashed_password="not-used",
            current_bank_balance=500.0,
        )
        session.add(user)
        session.commit()
        session.refresh(user)
        yield user
        session.delete(user)
        session.commit()


def test_protected_endpoint_rejects_missing_and_invalid_tokens(client):
    assert client.get("/dashboard/summary").status_code == 401
    assert client.get(
        "/dashboard/summary", headers={"Authorization": "Bearer invalid"}
    ).status_code == 401


def test_production_settings_reject_sqlite_and_wildcard_cors():
    settings = Settings(
        ENVIRONMENT="production",
        DEBUG_MODE=False,
        DATABASE_URL="sqlite:///./vaultic.db",
        SECRET_KEY="test-signing-secret-with-more-than-32-characters",
        CORS_ORIGINS="https://vaultic.example",
        FRONTEND_BASE_URL="https://vaultic.example",
    )
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        settings.validate_production_configuration()

    wildcard_settings = Settings(
        ENVIRONMENT="production",
        DEBUG_MODE=False,
        DATABASE_URL="postgresql://user:pass@db.example/vaultic",
        SECRET_KEY="test-signing-secret-with-more-than-32-characters",
        CORS_ORIGINS="*",
        FRONTEND_BASE_URL="https://vaultic.example",
    )
    with pytest.raises(ValueError, match="Wildcard"):
        _ = wildcard_settings.cors_origins


def test_google_oauth_exchange_error_details():
    from main import google_oauth_exchange_detail

    assert "redirect URI mismatch" in google_oauth_exchange_detail(
        400,
        {"error": "redirect_uri_mismatch"},
    )
    assert "Start sign-in again" in google_oauth_exchange_detail(
        400,
        {"error": "invalid_grant"},
    )
    assert "client credentials" in google_oauth_exchange_detail(
        401,
        {"error": "invalid_client"},
    )


def test_google_redirect_uri_trims_surrounding_whitespace():
    settings = Settings(
        GOOGLE_REDIRECT_URI=" \nhttps://vaultic.example/auth/google/callback\n "
    )

    assert settings.GOOGLE_REDIRECT_URI == (
        "https://vaultic.example/auth/google/callback"
    )


def test_google_oauth_start_uses_callback_host(client, monkeypatch):
    monkeypatch.setattr(main.settings, "GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(main.settings, "GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr(
        main.settings,
        "GOOGLE_REDIRECT_URI",
        "https://api.example.com/auth/google/callback",
    )

    response = client.get(
        "/auth/google/login",
        headers={"host": "api-alias.example.com"},
        follow_redirects=False,
    )

    assert response.status_code == 307
    assert response.headers["location"] == "https://api.example.com/auth/google/login"
    assert "vaultic_oauth_state" not in response.cookies

    canonical_response = client.get(
        "/auth/google/login",
        headers={"host": "api.example.com"},
        follow_redirects=False,
    )

    assert canonical_response.status_code == 307
    assert "vaultic_oauth_state" in canonical_response.cookies
    assert "vaultic_oauth_verifier" in canonical_response.cookies


def test_short_existing_passwords_remain_usable_for_login(client):
    with Session(engine) as session:
        user = User(
            username="legacy-short-password",
            email="legacy-short-password@example.invalid",
            hashed_password=hash_password("shortpass"),
        )
        session.add(user)
        session.commit()

    response = client.post(
        "/auth/login",
        json={"username": "legacy-short-password", "password": "shortpass"},
    )
    assert response.status_code == 200


def test_signup_and_login_round_trip(client):
    signup_response = client.post(
        "/auth/signup",
        json={
            "username": "signup-round-trip",
            "email": "signup-round-trip@example.invalid",
            "password": "LongEnoughPassword123",
        },
    )
    assert signup_response.status_code == 200

    login_response = client.post(
        "/auth/login",
        json={
            "username": "signup-round-trip",
            "password": "LongEnoughPassword123",
        },
    )
    assert login_response.status_code == 200
    assert "access_token" in login_response.json()


def test_signup_rejects_short_new_passwords(client):
    response = client.post(
        "/auth/signup",
        json={
            "username": "short-password-user",
            "email": "short-password@example.invalid",
            "password": "shortpass",
        },
    )
    assert response.status_code == 422


def test_sms_webhook_requires_exact_secret(client, test_user):
    payload = {"user_id": test_user.id, "text": "debit Rs 45 at test shop"}
    assert client.post("/api/v1/telemetry/sms-webhook", json=payload).status_code == 403
    assert (
        client.post(
            "/api/v1/telemetry/sms-webhook",
            json=payload,
            headers={"X-Vaultic-Token": "incorrect"},
        ).status_code
        == 403
    )


def test_sms_webhook_persists_only_for_requested_user_and_does_not_guess_balance(
    client, test_user, monkeypatch
):
    monkeypatch.setattr(
        main,
        "extract_sms_metadata",
        lambda text: (45.0, "Test Shop", "Shopping"),
    )
    response = client.post(
        "/api/v1/telemetry/sms-webhook",
        json={"user_id": test_user.id, "text": "valid test transaction"},
        headers={"X-Vaultic-Token": TEST_WEBHOOK_SECRET},
    )
    assert response.status_code == 200
    assert response.json()["broadcast_status"] == "no_active_clients"

    with Session(engine) as session:
        transaction = session.exec(
            select(Transaction).where(Transaction.user_id == test_user.id)
        ).one()
        user = session.get(User, test_user.id)
        assert transaction.amount == 45.0
        assert transaction.merchant == "Test Shop"
        assert user is not None
        assert user.current_bank_balance == 500.0


def test_websocket_authenticates_identity_without_url_token(client, test_user):
    token = create_access_token(
        {"sub": test_user.username, "user_id": test_user.id, "role": test_user.role}
    )
    with client.websocket_connect(
        "/api/v1/ws/telemetry",
        subprotocols=["vaultic.telemetry", f"vaultic.auth.{token}"],
    ) as websocket:
        assert websocket.accepted_subprotocol == "vaultic.telemetry"
        assert websocket.receive_json()["type"] == "system_alert"
        websocket.send_text("ping")
        assert websocket.receive_json()["type"] == "ack"

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/v1/ws/telemetry"):
            pass


def test_sensitive_route_rate_limiter_returns_retry_after():
    limiter = ProcessRateLimiter()
    request = Request({"type": "http", "client": ("127.0.0.1", 12345)})
    limiter.check(request, "login", limit=1, window_seconds=60)
    with pytest.raises(Exception) as error:
        limiter.check(request, "login", limit=1, window_seconds=60)
    assert getattr(error.value, "status_code", None) == 429
    assert error.value.headers["Retry-After"] == "60"


def test_sms_import_rejects_oversized_batches(client, test_user):
    token = create_access_token(
        {"sub": test_user.username, "user_id": test_user.id, "role": test_user.role}
    )
    response = client.post(
        "/api/import-sms-transactions",
        json={"transactions": [{"merchant": "shop", "amount": 10, "category": "food", "date": "today"}] * 501},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 422
