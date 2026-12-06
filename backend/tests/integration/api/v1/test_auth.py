"""Signing in, staying in, and getting out — the credential surface.

Four properties decide whether a self-hosted vault is safe to expose, and each one is a
group below. A **refresh token is single-use**: presenting it returns a new one and
burns the old, so a stolen copy is worth one race at most. A **logout survives a
restart**: the process-local deny list disappears, so revocation has to live in
persisted state or a stolen access token comes back to life with the container. An
**API key is not a bearer token** — it buys a session through `/auth/login` and is
refused in an `Authorization` header, so a key leaked into a log cannot be replayed
directly. And **failed logins are rate-limited**, per limiter, so exhausting one does
not lock out the other.

OIDC's own protocol work lives in `integration/modules/identity/test_oidc.py` and
`e2e/test_oidc.py`; what is here is the router's handling of a callback that never gets
that far.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

import app.runtime.maintenance as backup_maintenance
from app.api.v1 import auth
from app.db.models import ApiKey, RefreshToken, User
from app.modules.identity import oidc
from app.modules.identity.auth import (
    ACCESS_BLOCKLIST,
    create_api_key,
    verify_access_token,
)
from tests.factories import build_user

PASSWORD = "Password123"


@pytest.fixture
def account(db_session: Session):
    """Create a user and return them with a freshly logged-in session."""

    def build(username: str, *, is_superuser: bool = False) -> User:
        user = build_user(
            db_session,
            username=username,
            password=PASSWORD,
            superuser=is_superuser,
            active=True,
        )
        return user

    return build


@pytest.fixture
def sign_in(client: TestClient):
    def login(username: str, **body: Any) -> dict:
        payload = {"username": username, "password": PASSWORD}
        payload.update(body)
        response = client.post("/api/v1/auth/login", json=payload)
        assert response.status_code == 200, response.text
        return response.json()

    return login


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class TestAuthProviders:
    def test_reports_oidc_as_disabled_by_default(self, client: TestClient) -> None:
        body = client.get("/api/v1/auth/providers").json()

        assert body["oidc_enabled"] is False

    def test_needs_no_authentication(self, client: TestClient) -> None:
        # The login page reads this before anyone has signed in.
        assert client.get("/api/v1/auth/providers").status_code == 200


class TestLogin:
    def test_returns_an_access_only_session_during_restore_recovery(
        self, client: TestClient, db_session: Session, account
    ) -> None:
        account("recovery-owner", is_superuser=True)
        backup_maintenance._restore_gate.set()
        try:
            response = client.post(
                "/api/v1/auth/login",
                json={"username": "recovery-owner", "password": PASSWORD},
            )
            me = client.get("/api/v1/auth/me")
        finally:
            backup_maintenance._restore_gate.clear()

        assert response.status_code == 200, response.text
        assert response.json()["refresh_token"] is None
        assert me.status_code == 200, me.text
        assert db_session.exec(select(RefreshToken)).all() == []

    def test_keeps_api_key_login_read_only_during_restore_recovery(
        self, client: TestClient, db_session: Session, account
    ) -> None:
        user = account("recovery-script", is_superuser=True)
        key, raw_key = create_api_key(db_session, user.id, "Recovery key")
        backup_maintenance._restore_gate.set()
        try:
            response = client.post(
                "/api/v1/auth/login",
                json={"username": "recovery-script", "api_key": raw_key},
            )
        finally:
            backup_maintenance._restore_gate.clear()

        db_session.expire_all()
        stored_key = db_session.get(ApiKey, key.id)
        assert response.status_code == 200, response.text
        assert response.json()["refresh_token"] is None
        assert stored_key is not None
        assert stored_key.last_used_at is None

    def test_returns_an_access_token(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("alice")

        body = sign_in("alice")

        assert body["token_type"] == "bearer"
        assert body["access_token"]

    def test_returns_a_refresh_token(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("alice")

        assert sign_in("alice")["refresh_token"]

    def test_scopes_a_plain_user_to_write(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("alice")

        assert sign_in("alice")["scope"] == "write"

    def test_scopes_a_superuser_to_admin(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("root", is_superuser=True)

        assert sign_in("root")["scope"] == "admin"

    def test_sets_an_httponly_session_cookie(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("cookie-user")

        client.post(
            "/api/v1/auth/login",
            json={"username": "cookie-user", "password": PASSWORD},
        )

        cookie = client.cookies.get("printstash_session")
        assert cookie, "the browser session rides in a cookie, not in JS-readable state"

    def test_authenticates_the_browser_by_cookie_alone(
        self, client: TestClient, account
    ) -> None:
        account("cookie-user")
        client.post(
            "/api/v1/auth/login",
            json={"username": "cookie-user", "password": PASSWORD},
        )

        assert client.get("/api/v1/auth/me").status_code == 200

    def test_accepts_an_api_key_instead_of_a_password(
        self, client: TestClient, db_session: Session, account
    ) -> None:
        user = account("script-user")
        _, raw_key = create_api_key(db_session, user.id, "Orca uploader")

        response = client.post(
            "/api/v1/auth/login",
            json={"username": "script-user", "api_key": raw_key},
        )

        assert response.status_code == 200, response.text
        assert response.json()["access_token"]

    def test_rejects_a_request_carrying_two_credentials(
        self, client: TestClient, db_session: Session, account
    ) -> None:
        user = account("dual-user")
        _, raw_key = create_api_key(db_session, user.id, "Bad client")

        response = client.post(
            "/api/v1/auth/login",
            json={"username": "dual-user", "password": PASSWORD, "api_key": raw_key},
        )

        assert response.status_code == 400, response.text
        assert response.json()["detail"] == "provide_password_or_api_key"

    def test_rejects_a_wrong_password(self, client: TestClient, account) -> None:
        account("alice")

        response = client.post(
            "/api/v1/auth/login",
            json={"username": "alice", "password": "not-the-password"},
        )

        assert response.status_code == 401, response.text

    def test_rejects_an_unknown_user(self, client: TestClient) -> None:
        response = client.post(
            "/api/v1/auth/login",
            json={"username": "nobody", "password": PASSWORD},
        )

        assert response.status_code == 401, response.text


class TestApiKeys:
    def test_returns_the_new_key_once(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("key-owner")
        headers = _bearer(sign_in("key-owner")["access_token"])

        created = client.post(
            "/api/v1/auth/api-keys", json={"name": "Uploader"}, headers=headers
        )

        assert created.status_code == 200, created.text
        assert created.json()["name"] == "Uploader"
        assert created.json()["api_key"].startswith("psk_")

    def test_lists_the_callers_keys(self, client: TestClient, account, sign_in) -> None:
        account("key-owner")
        headers = _bearer(sign_in("key-owner")["access_token"])
        created = client.post(
            "/api/v1/auth/api-keys", json={"name": "Uploader"}, headers=headers
        ).json()

        listed = client.get("/api/v1/auth/api-keys", headers=headers).json()

        assert [row["id"] for row in listed] == [created["id"]]

    def test_never_lists_the_secret(self, client: TestClient, account, sign_in) -> None:
        account("key-owner")
        headers = _bearer(sign_in("key-owner")["access_token"])
        created = client.post(
            "/api/v1/auth/api-keys", json={"name": "Uploader"}, headers=headers
        ).json()

        listed = client.get("/api/v1/auth/api-keys", headers=headers).text

        assert created["api_key"] not in listed

    def test_revokes_a_key(self, client: TestClient, account, sign_in) -> None:
        account("key-owner")
        headers = _bearer(sign_in("key-owner")["access_token"])
        created = client.post(
            "/api/v1/auth/api-keys", json={"name": "Uploader"}, headers=headers
        ).json()

        deleted = client.delete(
            f"/api/v1/auth/api-keys/{created['id']}", headers=headers
        )

        assert deleted.status_code == 204, deleted.text

    def test_a_revoked_key_no_longer_signs_in(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("key-owner")
        headers = _bearer(sign_in("key-owner")["access_token"])
        created = client.post(
            "/api/v1/auth/api-keys", json={"name": "Uploader"}, headers=headers
        ).json()
        client.delete(f"/api/v1/auth/api-keys/{created['id']}", headers=headers)

        relogin = client.post(
            "/api/v1/auth/login",
            json={"username": "key-owner", "api_key": created["api_key"]},
        )

        assert relogin.status_code == 401, relogin.text

    def test_refuses_to_revoke_someone_elses_key(
        self, client: TestClient, db_session: Session, account, sign_in
    ) -> None:
        owner = account("key-owner")
        stranger = account("key-stranger")
        key, _ = create_api_key(db_session, owner.id, "Not yours")
        headers = _bearer(sign_in("key-stranger")["access_token"])

        response = client.delete(f"/api/v1/auth/api-keys/{key.id}", headers=headers)

        assert response.status_code == 404, "another user's key is not even visible"
        assert db_session.get(ApiKey, key.id) is not None
        assert stranger.id != owner.id

    def test_reports_an_unknown_key_as_not_found(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("key-owner")
        headers = _bearer(sign_in("key-owner")["access_token"])

        response = client.delete("/api/v1/auth/api-keys/9999", headers=headers)

        assert response.status_code == 404, response.text
        assert response.json()["detail"] == "api_key_not_found"

    def test_an_api_key_is_not_a_bearer_token(
        self, client: TestClient, db_session: Session, account
    ) -> None:
        user = account("direct-key")
        _, raw_key = create_api_key(db_session, user.id, "Direct header")

        response = client.get("/api/v1/auth/me", headers=_bearer(raw_key))

        # A key leaked into a log must not be replayable as a session.
        assert response.status_code == 401, response.text
        assert response.json()["detail"] == "not_authenticated"


class TestRefresh:
    def test_issues_a_new_refresh_token(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("bob")
        login = sign_in("bob")

        refreshed = client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
        )

        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()["refresh_token"] != login["refresh_token"]

    def test_burns_the_presented_token(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("bob")
        login = sign_in("bob")
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
        )

        replay = client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
        )

        assert replay.status_code == 401, "a stolen refresh token is worth one race"
        assert replay.json()["detail"] == "invalid_refresh_token"

    def test_rejects_a_token_that_was_never_real(self, client: TestClient) -> None:
        response = client.post(
            "/api/v1/auth/refresh", json={"refresh_token": "not-a-token"}
        )

        assert response.status_code == 401, response.text

    def test_rejects_a_disabled_users_token(
        self, client: TestClient, db_session: Session, account, sign_in
    ) -> None:
        user = account("suspended")
        login = sign_in("suspended")
        user.is_active = False
        db_session.add(user)
        db_session.commit()

        response = client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
        )

        assert response.status_code == 401, response.text

    def test_burns_a_disabled_users_token_anyway(
        self, client: TestClient, db_session: Session, account, sign_in
    ) -> None:
        user = account("suspended")
        login = sign_in("suspended")
        user.is_active = False
        db_session.add(user)
        db_session.commit()
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
        )

        user.is_active = True
        db_session.add(user)
        db_session.commit()

        replay = client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
        )
        assert replay.status_code == 401, (
            "reactivating an account must not resurrect its old credentials"
        )


class TestLogout:
    def test_revokes_the_access_token(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("carol")
        login = sign_in("carol")

        client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": login["refresh_token"]},
            headers=_bearer(login["access_token"]),
        )

        me = client.get("/api/v1/auth/me", headers=_bearer(login["access_token"]))
        assert me.status_code == 401
        assert me.json()["detail"] == "not_authenticated"

    def test_revokes_the_refresh_token(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("carol")
        login = sign_in("carol")

        client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": login["refresh_token"]},
            headers=_bearer(login["access_token"]),
        )

        refreshed = client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
        )
        assert refreshed.status_code == 401
        assert refreshed.json()["detail"] == "invalid_refresh_token"

    def test_clears_the_session_cookie(self, client: TestClient, account) -> None:
        account("cookie-user")
        client.post(
            "/api/v1/auth/login",
            json={"username": "cookie-user", "password": PASSWORD},
        )

        client.post("/api/v1/auth/logout")

        assert client.get("/api/v1/auth/me").status_code == 401

    def test_survives_a_restart(self, client: TestClient, account, sign_in) -> None:
        account("durable-logout")
        login = sign_in("durable-logout")
        client.post("/api/v1/auth/logout", headers=_bearer(login["access_token"]))

        # A process-local deny list disappears on restart; revocation must not.
        ACCESS_BLOCKLIST.clear()

        me = client.get("/api/v1/auth/me", headers=_bearer(login["access_token"]))
        assert me.status_code == 401

    def test_ends_every_session_when_no_token_is_named(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("durable-logout")
        first = sign_in("durable-logout")
        second = sign_in("durable-logout")

        client.post("/api/v1/auth/logout", headers=_bearer(first["access_token"]))

        for token in (first["refresh_token"], second["refresh_token"]):
            refreshed = client.post(
                "/api/v1/auth/refresh", json={"refresh_token": token}
            )
            assert refreshed.status_code == 401, "a bare logout ends all sessions"


class TestGetMe:
    def test_returns_the_signed_in_user(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("alice")
        headers = _bearer(sign_in("alice")["access_token"])

        response = client.get("/api/v1/auth/me", headers=headers)

        assert response.status_code == 200, response.text
        assert response.json()["username"] == "alice"

    def test_rejects_an_unauthenticated_caller(self, client: TestClient) -> None:
        assert client.get("/api/v1/auth/me").status_code == 401


class TestOidcRouter:
    def test_reports_a_provider_that_will_not_start_a_login(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def unreachable(_redirect_uri: str):
            raise oidc.OIDCError("provider_unreachable")

        monkeypatch.setattr(oidc, "begin_login", unreachable)

        response = client.get("/api/v1/auth/oidc/login", follow_redirects=False)

        assert response.status_code == 503, response.text
        assert response.json()["detail"] == "provider_unreachable"

    def test_sends_a_rejected_callback_back_to_the_login_page(
        self, client: TestClient
    ) -> None:
        response = client.get(
            "/api/v1/auth/oidc/callback?error=access_denied", follow_redirects=False
        )

        assert response.status_code == 302
        assert "oidc_error=provider_rejected" in response.headers["location"]

    def test_rejects_a_callback_whose_state_does_not_match(
        self, client: TestClient
    ) -> None:
        response = client.get(
            "/api/v1/auth/oidc/callback?code=abc&state=mismatched",
            follow_redirects=False,
        )

        assert response.status_code == 302
        assert "oidc_error=invalid_state" in response.headers["location"]

    def test_reports_an_expired_callback(self, client: TestClient) -> None:
        client.cookies.set("printstash_oidc_state", "matching-state")

        response = client.get(
            "/api/v1/auth/oidc/callback?code=abc&state=matching-state",
            follow_redirects=False,
        )

        # State matched but the nonce/verifier cookies are gone: the login went
        # stale rather than being tampered with.
        assert response.status_code == 302
        assert "oidc_error=expired" in response.headers["location"]
        client.cookies.clear()


class TestRateLimits:
    def test_blocks_repeated_failed_logins(self, client: TestClient, account) -> None:
        account("bob")

        for _ in range(10):
            attempt = client.post(
                "/api/v1/auth/login",
                json={"username": "bob", "password": "wrong-password"},
            )
            assert attempt.status_code == 401

        blocked = client.post(
            "/api/v1/auth/login",
            json={"username": "bob", "password": "wrong-password"},
        )
        assert blocked.status_code == 429

    def test_keeps_refresh_working_when_login_is_blocked(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("carol")
        login = sign_in("carol")
        for _ in range(11):
            client.post(
                "/api/v1/auth/login",
                json={"username": "carol", "password": "wrong-password"},
            )

        refreshed = client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
        )

        assert refreshed.status_code == 200, (
            "one exhausted limiter must not lock out the other"
        )


class TestBrowserCacheBoundary:
    """Immutable thumbnails stay in the browser cache; an account boundary on a
    shared browser clears it so nobody sees the previous account's pictures."""

    def test_sign_in_clears_the_browser_cache(
        self, client: TestClient, account
    ) -> None:
        account("cache-boundary-in")

        response = client.post(
            "/api/v1/auth/login",
            json={"username": "cache-boundary-in", "password": PASSWORD},
        )

        assert response.status_code == 200, response.text
        assert response.headers["clear-site-data"] == '"cache"'

    def test_sign_out_clears_the_browser_cache(
        self, client: TestClient, account, sign_in
    ) -> None:
        account("cache-boundary-out")
        token = sign_in("cache-boundary-out")["access_token"]

        response = client.post("/api/v1/auth/logout", headers=_bearer(token))

        assert response.status_code == 200, response.text
        assert response.headers["clear-site-data"] == '"cache"'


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
    monkeypatch.setattr(auth, "_automation_session", None)
    monkeypatch.setattr(auth, "_automation_sequence", 0)
    monkeypatch.setattr(auth, "_automation_events", auth.deque(maxlen=128))
    monkeypatch.setenv("VIU_AUTOMATION_SECRET", "a" * 48)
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


class TestRfid:
    def test_rejects_invalid_credentials(self, client, cards):
        assert client.post(BASE + "/rfid/scan", json={"uid": "123"}).status_code == 403
        assert client.post(BASE + "/rfid/scan", json={"uid": "123"}, headers=BROWSER).status_code == 403
        assert client.get(BASE + "/rfid/pending", headers=READER).status_code == 403
        assert client.get(BASE + "/rfid/pending").status_code == 403


    def test_rfid_disabled_without_configuration(self, client, cards, monkeypatch):
        monkeypatch.delenv("VIU_RFID_READER_SECRET")
        assert client.get(BASE + "/rfid/pending", headers=BROWSER).status_code == 403


    def test_single_use_ticket(self, client, cards):
        ticket = scan(client, 123)
        result = exchange(client, ticket)
        assert result.status_code == 200, result.text
        assert "httponly" in result.headers["set-cookie"].lower()
        assert client.get(BASE + "/me").json()["username"] == "00123"
        assert exchange(client, ticket).status_code == 401


    def test_disallowed_cards_rejected(self, client, cards):
        for uid in ("999", "789"):
            result = client.post(BASE + "/rfid/scan", json={"uid": uid}, headers=READER)
            assert result.status_code == 401
        assert client.get(BASE + "/rfid/pending", headers=BROWSER).json()["ticket"] is None


    def test_card_revoked_after_scan(self, client, cards):
        ticket = scan(client, 123)
        cards.write_text("{}")
        assert exchange(client, ticket).status_code == 401


    def test_expired_ticket(self, client, cards, monkeypatch):
        ticket = scan(client, 123)
        pending = auth._rfid_pending
        monkeypatch.setattr(auth, "_rfid_pending", (pending[0], pending[1], time.monotonic() - 1, pending[3]))
        assert exchange(client, ticket).status_code == 401


    def test_account_switch_retires_old_token(self, client, cards):
        assert exchange(client, scan(client, 123)).status_code == 200
        previous = client.cookies.get("printstash_session")
        assert exchange(client, scan(client, 456)).status_code == 200
        assert client.get(BASE + "/me").json()["username"] == "00456"
        assert verify_access_token(previous) is None


    def test_activity_renews_short_session(self, client, cards):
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


    def test_automation_requires_separate_credential(self, client, cards):
        url = BASE + "/rfid/automation"
        assert client.get(url).status_code == 403
        assert client.get(url, headers=READER).status_code == 403
        assert client.get(url, headers=BROWSER).status_code == 403
        response = client.get(url, headers={"X-VIU-Automation-Secret": "a" * 48})
        assert response.status_code == 200, response.text
        assert response.json()["session"]["active"] is False

    def test_automation_session_events(self, client, cards):
        url = BASE + "/rfid/automation"
        headers = {"X-VIU-Automation-Secret": "a" * 48}
        rejected = client.post(BASE + "/rfid/scan", json={"uid": "999"}, headers=READER)
        assert rejected.status_code == 401
        assert exchange(client, scan(client, 123)).status_code == 200
        result = client.get(url, headers=headers).json()
        assert result["session"]["active"] is True
        assert [event["kind"] for event in result["events"]] == [
            "auth_failure", "auth_success"
        ]
        assert client.post(BASE + "/rfid/keepalive", headers=BROWSER).status_code == 200
        assert client.get(url, headers=headers).json()["session"]["active"] is True
        assert client.post(
            BASE + "/rfid/logout?reason=timeout", headers=BROWSER
        ).status_code == 200
        result = client.get(url, headers=headers).json()
        assert result["session"]["active"] is False
        assert result["events"][-1]["reason"] == "timeout"



class TestViUInterlock:
    def test_authorized_cycle(self, client, cards, monkeypatch, tmp_path, make_printer):
        from app.db.models import PrinterStatus
        from app.modules.printing import jobs as printing_jobs
        from app.modules.printing import viu_interlock

        monkeypatch.setenv("VIU_INTERLOCK_ENABLED", "1")
        monkeypatch.setenv("VIU_INTERLOCK_DB", str(tmp_path / "interlock.sqlite3"))
        monkeypatch.setenv("VIU_INTERLOCK_SECRET", "i" * 48)
        monkeypatch.setattr(printing_jobs, "wake_dispatch", lambda: None)
        printer = make_printer(status=PrinterStatus.READY)
        monkeypatch.setitem(
            client.app.state.printer_hub.snapshots,
            printer.id,
            {"print_stats": {"state": "ready"}, "virtual_sdcard": {"progress": 0.5}},
        )
        url = BASE + f"/rfid/automation/interlock/{printer.id}"
        headers = {"X-VIU-Interlock-Secret": "i" * 48}
        body = {
            "server_epoch": auth._automation_epoch,
            "controller_epoch": "controller-test-epoch",
            "sequence": 0,
            "door_open": False,
            "access_id": None,
        }
        assert client.post(url, json=body).status_code == 403
        assert client.post(url, json=body, headers={"X-VIU-Interlock-Secret": "a" * 48}).status_code == 403
        result = client.post(url, json=body, headers=headers)
        assert result.status_code == 200, result.text
        assert result.json()["print_enabled"] is False
        body.update(sequence=1, unlock_requested=True, access_id="authorized-cycle-one")
        assert client.post(url, json=body, headers=headers).json()["unlock_allowed"]
        body.update(sequence=2, door_open=True, unlock_requested=False)
        assert client.post(url, json=body, headers=headers).status_code == 200
        body.update(sequence=3, door_open=False)
        result = client.post(url, json=body, headers=headers)
        assert result.status_code == 200, result.text
        assert result.json()["print_enabled"] is True
        viu_interlock.consume(printer.id)
        body.update(sequence=4)
        assert client.post(url, json=body, headers=headers).json()["print_enabled"] is False
        feed = client.get(BASE + "/rfid/automation", headers={"X-VIU-Automation-Secret": "a" * 48})
        assert feed.status_code == 200, feed.text
        state = next(p for p in feed.json()["printers"] if p["id"] == printer.id)
        assert state["print_progress"] == 0.5
        assert state["interlock"]["print_enabled"] is False
