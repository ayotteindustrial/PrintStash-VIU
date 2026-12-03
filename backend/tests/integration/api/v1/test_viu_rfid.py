"""RFID kiosk authentication integration checks."""
import hashlib
import json
import time

import pytest

from app.api.v1 import auth
from app.modules.identity.auth import verify_access_token
from tests.factories import build_user

BASE = "/api/v1/auth"
READER = {"X-RFID-Secret": "r" * 48}
BROWSER = {"X-RFID-Secret": "b" * 48}


def digest(uid):
    return hashlib.sha256(str(uid).encode()).hexdigest()


@pytest.fixture
def cards(client, db_session, monkeypatch, tmp_path):
    monkeypatch.setenv("VIU_RFID_READER_SECRET", READER["X-RFID-Secret"])
    monkeypatch.setenv("VIU_RFID_BROWSER_SECRET", BROWSER["X-RFID-Secret"])
    path = tmp_path / "cards.json"
    monkeypatch.setenv("VIU_RFID_MAP", str(path))
    monkeypatch.setattr(auth, "_rfid_pending", None)
    for username in ("00123", "00456"):
        build_user(db_session, username=username, password="Password123",
                   superuser=False, active=True)
    build_user(db_session, username="admin-card", password="Password123",
               superuser=True, active=True)
    path.write_text(json.dumps({
        digest(123): "00123", digest(456): "00456", digest(789): "admin-card"
    }))
    return path


def scan(client, uid):
    response = client.post(BASE + "/rfid/scan", json={"uid": str(uid)}, headers=READER)
    assert response.status_code == 200, response.text
    response = client.get(BASE + "/rfid/pending", headers=BROWSER)
    assert response.status_code == 200, response.text
    ticket = response.json()["ticket"]
    assert ticket
    return ticket


def exchange(client, ticket):
    return client.post(BASE + "/rfid/exchange", json={"ticket": ticket}, headers=BROWSER)


def test_rejects_missing_or_wrong_reader_and_browser_secrets(client, cards):
    assert client.post(BASE + "/rfid/scan", json={"uid": "123"}).status_code == 403
    assert client.post(BASE + "/rfid/scan", json={"uid": "123"}, headers=BROWSER).status_code == 403
    assert client.get(BASE + "/rfid/pending", headers=READER).status_code == 403
    assert client.get(BASE + "/rfid/pending").status_code == 403


def test_rfid_disabled_without_configuration(client, cards, monkeypatch):
    monkeypatch.delenv("VIU_RFID_READER_SECRET")
    assert client.get(BASE + "/rfid/pending", headers=BROWSER).status_code == 403


def test_single_use_ticket_and_browser_cookie(client, cards):
    ticket = scan(client, 123)
    result = exchange(client, ticket)
    assert result.status_code == 200, result.text
    assert "httponly" in result.headers["set-cookie"].lower()
    assert client.get(BASE + "/me").json()["username"] == "00123"
    assert exchange(client, ticket).status_code == 401


def test_unknown_and_admin_cards_rejected(client, cards):
    for uid in ("999", "789"):
        result = client.post(BASE + "/rfid/scan", json={"uid": uid}, headers=READER)
        assert result.status_code == 401
    assert client.get(BASE + "/rfid/pending", headers=BROWSER).json()["ticket"] is None


def test_card_revoked_after_scan(client, cards):
    ticket = scan(client, 123)
    cards.write_text("{}")
    assert exchange(client, ticket).status_code == 401


def test_expired_ticket(client, cards, monkeypatch):
    ticket = scan(client, 123)
    pending = auth._rfid_pending
    monkeypatch.setattr(auth, "_rfid_pending", (pending[0], pending[1], time.monotonic() - 1, pending[3]))
    assert exchange(client, ticket).status_code == 401


def test_account_switch_retires_old_token(client, cards):
    assert exchange(client, scan(client, 123)).status_code == 200
    previous = client.cookies.get("printstash_session")
    assert exchange(client, scan(client, 456)).status_code == 200
    assert client.get(BASE + "/me").json()["username"] == "00456"
    assert verify_access_token(previous) is None


def test_idle_expiry_and_activity_renewal(client, cards):
    assert exchange(client, scan(client, 123)).status_code == 200
    previous = client.cookies.get("printstash_session")
    claims = verify_access_token(previous)
    assert 0 < claims["exp"] - time.time() <= 180
    response = client.post(BASE + "/rfid/keepalive", json={}, headers=BROWSER)
    assert response.status_code == 200, response.text
    renewed = client.cookies.get("printstash_session")
    assert renewed != previous
    assert verify_access_token(previous) is None
    assert 0 < verify_access_token(renewed)["exp"] - time.time() <= 180
