"""Authentication endpoints: password login and current-user lookup.

Stage 1 ships a thin local username/password flow that mints a JWT.
Stage 4 will graft OAuth2 / multi-tenant onto the same surface.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from datetime import timedelta
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.api.session_cookie import (
    clear_session_cookie,
    extract_access_token,
    set_session_cookie,
)
from app.bootstrap.dependencies import get_hub
from app.core.config import settings
from app.core.ratelimit import rate_limit
from app.core.security import oauth2_scheme, require_user
from app.db.models import Printer, PrintJob, User
from app.db.scopes import live
from app.db.session import get_session, get_session_factory
from app.modules.identity import oidc
from app.modules.identity.auth import (
    authenticate_api_key,
    authenticate_user,
    create_access_token,
    create_api_key,
    create_refresh_token,
    invalidate_user_sessions,
    list_active_api_keys,
    revoke_access_token,
    revoke_api_key,
    rotate_refresh_token,
    verify_access_token,
)
from app.modules.printing import viu_interlock
from app.modules.printing.printer_hub import PrinterHub
from app.runtime.maintenance import (
    begin_mutating_operation,
    end_mutating_operation,
)
from app.schemas.auth import (
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyRead,
    AuthProvidersRead,
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    TokenResponse,
    UserRead,
)

# Drops this origin's HTTP cache (immutable thumbnails) at sign-in and sign-out.
CLEAR_BROWSER_CACHE = '"cache"'

router = APIRouter(prefix="/auth", tags=["auth"])

# Separate limiters: a login flood must not lock out clients that only need
# to refresh an existing session.
_login_rate_limit = rate_limit(10, 60.0)
_refresh_rate_limit = rate_limit(10, 60.0)

_OIDC_COOKIE_PATH = "/api/v1/auth/oidc"
_OIDC_STATE_COOKIE = "printstash_oidc_state"
_OIDC_NONCE_COOKIE = "printstash_oidc_nonce"
_OIDC_VERIFIER_COOKIE = "printstash_oidc_verifier"


def _provision_oidc_user(claims: dict) -> User:
    """Provision an OIDC identity without blocking the async callback loop."""
    with get_session_factory().scoped_session() as session:
        return oidc.provision_user(session, claims)


def _oidc_cookie(
    response: Response, name: str, value: str, *, secure: bool = False
) -> None:
    response.set_cookie(
        name,
        value,
        httponly=True,
        secure=secure,
        samesite="lax",
        path=_OIDC_COOKIE_PATH,
        max_age=600,
    )


def _clear_oidc_cookies(response: Response) -> None:
    for name in (_OIDC_STATE_COOKIE, _OIDC_NONCE_COOKIE, _OIDC_VERIFIER_COOKIE):
        response.delete_cookie(
            name,
            httponly=True,
            secure=bool(settings.session_cookie_secure),
            samesite="lax",
            path=_OIDC_COOKIE_PATH,
        )


@router.get("/providers", response_model=AuthProvidersRead)
def auth_providers() -> AuthProvidersRead:
    provider = oidc.provider_status()
    return AuthProvidersRead(
        oidc_enabled=bool(provider["enabled"]),
        oidc_display_name=str(provider["display_name"]),
    )


@router.get("/oidc/login", dependencies=[Depends(_login_rate_limit)])
async def oidc_login(request: Request) -> RedirectResponse:
    redirect_uri = oidc.callback_uri(str(request.url_for("oidc_callback")))
    try:
        login = await oidc.begin_login(redirect_uri)
    except oidc.OIDCError as exc:
        raise HTTPException(status_code=503, detail=exc.code) from exc
    response = RedirectResponse(login.authorization_url, status_code=302)
    secure = bool(
        settings.session_cookie_secure or urlparse(redirect_uri).scheme == "https"
    )
    _oidc_cookie(response, _OIDC_STATE_COOKIE, login.state, secure=secure)
    _oidc_cookie(response, _OIDC_NONCE_COOKIE, login.nonce, secure=secure)
    _oidc_cookie(response, _OIDC_VERIFIER_COOKIE, login.code_verifier, secure=secure)
    return response


@router.get("/oidc/callback", name="oidc_callback")
async def oidc_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    response = RedirectResponse("/login?oidc=success", status_code=302)
    expected_state = request.cookies.get(_OIDC_STATE_COOKIE, "")
    nonce = request.cookies.get(_OIDC_NONCE_COOKIE, "")
    verifier = request.cookies.get(_OIDC_VERIFIER_COOKIE, "")
    if error:
        response = RedirectResponse(
            "/login?oidc_error=provider_rejected", status_code=302
        )
    elif (
        not code
        or not state
        or not expected_state
        or not secrets.compare_digest(state, expected_state)
    ):
        response = RedirectResponse("/login?oidc_error=invalid_state", status_code=302)
    elif not nonce or not verifier:
        response = RedirectResponse("/login?oidc_error=expired", status_code=302)
    else:
        redirect_uri = oidc.callback_uri(str(request.url_for("oidc_callback")))
        try:
            claims = await oidc.exchange_code(code, redirect_uri, verifier, nonce)
            if not begin_mutating_operation():
                raise oidc.OIDCError("restore_in_progress")
            try:
                user = await asyncio.to_thread(_provision_oidc_user, claims)
                scope = "admin" if user.is_superuser else "write"
                access_token = create_access_token(
                    user.id,
                    user.username,
                    scope=scope,
                    expires_delta=timedelta(days=settings.remember_me_days),
                    auth_version=user.auth_version,
                )
                set_session_cookie(
                    response,
                    access_token,
                    max_age=int(
                        timedelta(days=settings.remember_me_days).total_seconds()
                    ),
                    secure=bool(
                        settings.session_cookie_secure
                        or urlparse(redirect_uri).scheme == "https"
                    ),
                )
            finally:
                end_mutating_operation()
        except oidc.OIDCError as exc:
            response = RedirectResponse(
                f"/login?oidc_error={exc.code}", status_code=302
            )
    _clear_oidc_cookies(response)
    return response


@router.post(
    "/login", response_model=TokenResponse, dependencies=[Depends(_login_rate_limit)]
)
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> TokenResponse:
    """Authenticate and receive a JWT access token.

    Programmatic clients can exchange username + API key for the same Bearer
    JWT used by the UI, so protected endpoints keep one Authorization header.
    """
    if bool(body.password) == bool(body.api_key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="provide_password_or_api_key",
        )
    recovery_login = bool(getattr(request.state, "restore_recovery_login", False))
    user = (
        authenticate_user(
            session,
            body.username,
            body.password,
            persist_password_upgrade=not recovery_login,
        )
        if body.password
        else authenticate_api_key(
            session,
            body.username,
            body.api_key or "",
            persist_usage=not recovery_login,
        )
    )
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_credentials",
        )
    scope = "admin" if user.is_superuser else "write"
    expires_delta = (
        timedelta(days=settings.remember_me_days) if body.remember_me else None
    )
    access_token = create_access_token(
        user.id,
        user.username,
        scope=scope,
        expires_delta=expires_delta,
        auth_version=user.auth_version,
    )
    refresh_token = (
        None if recovery_login else create_refresh_token(session, user_id=user.id)
    )
    max_age = (
        int(timedelta(days=settings.remember_me_days).total_seconds())
        if body.remember_me
        else None
    )
    set_session_cookie(response, access_token, max_age=max_age)
    # Versioned thumbnails are cached as immutable; a new sign-in on a shared
    # browser must not see the previous account's cached pictures.
    response.headers["Clear-Site-Data"] = CLEAR_BROWSER_CACHE
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        scope=scope,
    )


@router.post(
    "/refresh",
    response_model=TokenResponse,
    dependencies=[Depends(_refresh_rate_limit)],
)
def refresh(
    body: RefreshRequest,
    response: Response,
    session: Session = Depends(get_session),
) -> TokenResponse:
    """Exchange a valid refresh token for a new access+refresh token pair."""
    user_id = rotate_refresh_token(session, body.refresh_token, commit=False)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_refresh_token",
        )
    user = session.get(User, user_id)
    if user is None or not user.is_active or user.deleted_at is not None:
        # Keep the presented token consumed even if its account can no longer
        # authenticate; reactivation must not resurrect an old credential.
        session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_refresh_token",
        )
    scope = "admin" if user.is_superuser else "write"
    access_token = create_access_token(
        user.id, user.username, scope=scope, auth_version=user.auth_version
    )
    refresh_token = create_refresh_token(session, user_id=user.id, commit=False)
    session.commit()
    set_session_cookie(response, access_token)
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        scope=scope,
    )


@router.post("/logout")
def logout(
    response: Response,
    body: LogoutRequest | None = None,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
    token: str | None = Depends(oauth2_scheme),
) -> dict:
    """Invalidate access token and optionally revoke refresh token."""
    if token:
        revoke_access_token(token)
    invalidate_user_sessions(session, current_user)
    session.commit()
    _automation_end("logout", user_id=current_user.id)
    clear_session_cookie(response)
    response.headers["Clear-Site-Data"] = CLEAR_BROWSER_CACHE
    return {"ok": True}


@router.get("/me", response_model=UserRead)
def get_me(current_user=Depends(require_user)) -> UserRead:
    """Return the currently logged-in user's profile."""
    return UserRead.model_validate(current_user)


@router.get("/api-keys", response_model=list[ApiKeyRead])
def get_api_keys(
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> list[ApiKeyRead]:
    return [
        ApiKeyRead.model_validate(key)
        for key in list_active_api_keys(session, current_user.id)
    ]


@router.post("/api-keys", response_model=ApiKeyCreateResponse)
def post_api_key(
    body: ApiKeyCreateRequest,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> ApiKeyCreateResponse:
    record, raw_key = create_api_key(session, current_user.id, body.name)
    return ApiKeyCreateResponse(
        id=record.id,
        name=record.name,
        prefix=record.prefix,
        created_at=record.created_at,
        last_used_at=record.last_used_at,
        api_key=raw_key,
    )


@router.delete("/api-keys/{key_id}", status_code=204)
def delete_api_key(
    key_id: int,
    current_user: User = Depends(require_user),
    session: Session = Depends(get_session),
) -> None:
    if not revoke_api_key(session, current_user.id, key_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="api_key_not_found",
        )


# VIU RFID kiosk: one trusted reader and one local browser per deployment.
# Disabled unless both independent credentials are configured.
# Private kiosk transport, intentionally excluded from the public OpenAPI contract.
_rfid_lock = threading.Lock()
_rfid_pending: tuple[str, int, float, str] | None = None
_rfid_log = logging.getLogger(__name__)

# Read-only automation feed. This state is intentionally process-local, like
# the single-kiosk RFID ticket. An API restart must not restore unlock authority.
_automation_lock = threading.RLock()
_automation_epoch = secrets.token_hex(16)
_automation_sequence = 0
_automation_events: deque[dict] = deque(maxlen=128)
_automation_session: tuple[str, int, str, float] | None = None


def _automation_event(kind: str, **data) -> None:
    global _automation_sequence
    with _automation_lock:
        _automation_sequence += 1
        _automation_events.append(
            {"seq": _automation_sequence, "kind": kind, "at": time.time(), **data}
        )


def _automation_end(
    reason: str, *, token: str | None = None, user_id: int | None = None
) -> None:
    global _automation_session
    with _automation_lock:
        active = _automation_session
        if active is None:
            return
        if token != active[0] and user_id != active[1]:
            return
        _automation_session = None
        _automation_event("session_end", reason=reason, user_id=active[1])


def _automation_start(token: str, user: User) -> None:
    global _automation_session
    with _automation_lock:
        if _automation_session is not None:
            _automation_end("replaced", token=_automation_session[0])
        claims = verify_access_token(token)
        if claims is None:
            return
        _automation_session = (
            token, int(user.id), user.username, float(claims["exp"])
        )
        _automation_event("auth_success", user_id=user.id)


def _automation_renew(previous: str | None, token: str, user: User) -> None:
    global _automation_session
    with _automation_lock:
        if _automation_session is None or _automation_session[0] != previous:
            return
        claims = verify_access_token(token)
        if claims is None:
            return
        _automation_session = (
            token, int(user.id), user.username, float(claims["exp"])
        )


@router.get("/rfid/automation", include_in_schema=False)
def rfid_automation(
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
    hub: PrinterHub = Depends(get_hub),
) -> dict:
    """Dedicated read-only credential; never return browser or reader secrets."""
    expected = os.environ.get("VIU_AUTOMATION_SECRET", "")
    supplied = request.headers.get("X-VIU-Automation-Secret", "")
    if (
        len(expected) < 32
        or expected in {
            os.environ.get("VIU_RFID_READER_SECRET", ""),
            os.environ.get("VIU_RFID_BROWSER_SECRET", ""),
        }
        or not secrets.compare_digest(expected, supplied)
    ):
        raise HTTPException(status_code=403, detail="automation_not_authorized")
    response.headers["Cache-Control"] = "no-store"
    with _automation_lock:
        active = _automation_session
        if active is not None:
            token, uid, username, expiry = active
            claims = verify_access_token(token)
            user = session.get(User, uid)
            if time.time() >= expiry:
                _automation_end("timeout", token=token)
            elif (
                claims is None
                or user is None
                or not user.is_active
                or user.deleted_at is not None
                or user.is_superuser
                or user.auth_version != claims.get("auth_version")
                or _rfid_mapping().get(claims.get("rfid_card")) != username
            ):
                _automation_end("invalid", token=token)
        active = _automation_session
        state = {
            "active": active is not None,
            "user_id": active[1] if active else None,
            "expires_at": active[3] if active else None,
        }
        events = list(_automation_events)
        sequence = _automation_sequence
    printers = []
    for printer in session.exec(select(Printer).where(live(Printer))):
        snapshot = hub.snapshots.get(printer.id)
        latest = session.exec(
            select(PrintJob)
            .where(PrintJob.printer_id == printer.id)
            .order_by(PrintJob.id.desc())
            .limit(1)
        ).first()
        printers.append(
            {
                "id": printer.id,
                "name": printer.name,
                "status": printer.status.value,
                "snapshot_present": snapshot is not None,
                "print_progress": viu_interlock.normalized_progress(snapshot),
                "interlock": viu_interlock.status(int(printer.id)),
                "provider_job_state": (
                    snapshot.get("print_stats", {}).get("state")
                    if snapshot is not None else None
                ),
                "latest_job": (
                    {"id": latest.id, "state": latest.state.value}
                    if latest is not None else None
                ),
            }
        )
    return {
        "epoch": _automation_epoch,
        "sequence": sequence,
        "session": state,
        "events": events,
        "printers": printers,
        "observed_at": time.time(),
    }



class InterlockReport(BaseModel):
    server_epoch: str = Field(min_length=32, max_length=64)
    controller_epoch: str = Field(min_length=16, max_length=128)
    sequence: int = Field(ge=0, le=2**53 - 1)
    door_open: bool
    unlock_requested: bool = False
    access_id: str | None = Field(default=None, min_length=16, max_length=128)


@router.post("/rfid/automation/interlock/{printer_id}", include_in_schema=False)
def report_interlock(
    printer_id: int,
    body: InterlockReport,
    request: Request,
    session: Session = Depends(get_session),
    hub: PrinterHub = Depends(get_hub),
) -> dict:
    expected = os.environ.get("VIU_INTERLOCK_SECRET", "")
    supplied = request.headers.get("X-VIU-Interlock-Secret", "")
    if (
        len(expected) < 32
        or expected in {
            os.environ.get("VIU_AUTOMATION_SECRET", ""),
            os.environ.get("VIU_RFID_READER_SECRET", ""),
            os.environ.get("VIU_RFID_BROWSER_SECRET", ""),
        }
        or not secrets.compare_digest(expected, supplied)
    ):
        raise HTTPException(status_code=403, detail="interlock_not_authorized")
    if body.server_epoch != _automation_epoch:
        raise HTTPException(status_code=409, detail="viu_controller_epoch_invalid")
    printer = session.get(Printer, printer_id)
    if printer is None or printer.deleted_at is not None:
        raise HTTPException(status_code=404, detail="printer_not_found")
    try:
        released = viu_interlock.report(
            printer_id,
            epoch=body.controller_epoch,
            seq=body.sequence,
            door_open=body.door_open,
            access_id=body.access_id,
            unlock_requested=body.unlock_requested,
            ready=(
                printer.status.value == "ready"
                and hub.snapshot_status(printer_id).value
                == "ready"
            ),
        )
    except viu_interlock.InterlockBlocked as exc:
        raise HTTPException(status_code=409, detail=exc.code) from exc
    if released:
        from app.modules.printing.jobs import wake_dispatch

        wake_dispatch()
    return viu_interlock.status(printer_id)


class RFIDScan(BaseModel):
    uid: str = Field(pattern=r"^[0-9]{1,20}$")


class RFIDExchange(BaseModel):
    ticket: str = Field(min_length=32, max_length=128)


def _rfid_mapping() -> dict[str, str]:
    try:
        with open(
            os.environ.get("VIU_RFID_MAP", "/data/rfid-users.json"), encoding="utf-8"
        ) as source:
            mapping = json.load(source)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="rfid_mapping_unavailable") from exc
    if not isinstance(mapping, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in mapping.items()
    ):
        raise HTTPException(status_code=503, detail="rfid_mapping_invalid")
    return mapping


def _rfid_authorize(request: Request, role: str) -> None:
    expected = os.environ.get(f"VIU_RFID_{role}_SECRET", "")
    supplied = request.headers.get("X-RFID-Secret", "")
    other = os.environ.get(
        "VIU_RFID_BROWSER_SECRET" if role == "READER" else "VIU_RFID_READER_SECRET", ""
    )
    if (
        len(expected) < 32
        or len(other) < 32
        or secrets.compare_digest(expected, other)
        or not secrets.compare_digest(expected, supplied)
    ):
        raise HTTPException(status_code=403, detail="rfid_not_authorized")


@router.post(
    "/rfid/scan", dependencies=[Depends(rate_limit(30, 60.0))], include_in_schema=False
)
def rfid_scan(
    body: RFIDScan, request: Request, session: Session = Depends(get_session)
) -> dict:
    global _rfid_pending
    _rfid_authorize(request, "READER")
    with _rfid_lock:
        _rfid_pending = None
        mapping = _rfid_mapping()
        digest = hashlib.sha256(str(int(body.uid)).encode()).hexdigest()
        username = mapping.get(digest)
        user = (
            session.exec(select(User).where(User.username == username)).first()
            if isinstance(username, str)
            else None
        )
        if (
            user is None
            or not user.is_active
            or user.deleted_at is not None
            or user.is_superuser
        ):
            _rfid_log.info("RFID scan rejected")
            _automation_event("auth_failure", reason="unknown_card")
            raise HTTPException(status_code=401, detail="rfid_unknown_card")
        _rfid_pending = (
            secrets.token_urlsafe(32), int(user.id), time.monotonic() + 15, digest
        )
        _rfid_log.info("RFID scan accepted for user %s", user.id)
    return {"ok": True}


@router.get("/rfid/pending", include_in_schema=False)
def rfid_pending(request: Request, response: Response) -> dict:
    _rfid_authorize(request, "BROWSER")
    response.headers["Cache-Control"] = "no-store"
    with _rfid_lock:
        pending = _rfid_pending
        return {
            "ticket": pending[0] if pending and pending[2] > time.monotonic() else None
        }


@router.post("/rfid/exchange", include_in_schema=False)
def rfid_exchange(
    body: RFIDExchange,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict:
    global _rfid_pending
    _rfid_authorize(request, "BROWSER")
    with _rfid_lock:
        pending = _rfid_pending
        if (
            pending is None
            or pending[2] <= time.monotonic()
            or not secrets.compare_digest(pending[0], body.ticket)
        ):
            raise HTTPException(status_code=401, detail="rfid_ticket_invalid")
        _rfid_pending = None
    user = session.get(User, pending[1])
    if (
        user is None
        or not user.is_active
        or user.deleted_at is not None
        or user.is_superuser
        or _rfid_mapping().get(pending[3]) != user.username
    ):
        raise HTTPException(status_code=401, detail="rfid_unknown_card")
    # Revoke the previous browser's access token without invalidating every
    # other session belonging to that student.
    previous = extract_access_token(request)
    if previous:
        revoke_access_token(previous)
    token = create_access_token(
        int(user.id),
        user.username,
        scope="write",
        expires_delta=timedelta(minutes=3),
        auth_version=user.auth_version,
        rfid_card=pending[3],
    )
    set_session_cookie(response, token)
    response.headers["Clear-Site-Data"] = CLEAR_BROWSER_CACHE
    response.headers["Cache-Control"] = "no-store"
    _automation_start(token, user)
    _rfid_log.info("RFID login for user %s", user.id)
    return {"user": UserRead.model_validate(user).model_dump(mode="json")}


@router.post("/rfid/keepalive", include_in_schema=False)
def rfid_keepalive(
    request: Request,
    response: Response,
    current_user: User = Depends(require_user),
) -> dict:
    _rfid_authorize(request, "BROWSER")
    previous = extract_access_token(request)
    claims = verify_access_token(previous) if previous else None
    card = claims.get("rfid_card") if claims else None
    if (
        current_user.is_superuser
        or not claims
        or claims.get("scope") != "write"
        or not isinstance(card, str)
        or _rfid_mapping().get(card) != current_user.username
    ):
        if previous and card:
            revoke_access_token(previous)
        raise HTTPException(status_code=401, detail="rfid_session_invalid")
    with _automation_lock:
        if previous:
            revoke_access_token(previous)
        token = create_access_token(
            int(current_user.id),
            current_user.username,
            scope="write",
            expires_delta=timedelta(minutes=3),
            auth_version=current_user.auth_version,
            rfid_card=card,
        )
        _automation_renew(previous, token, current_user)
    set_session_cookie(response, token)
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@router.post("/rfid/logout", include_in_schema=False)
def rfid_logout(
    request: Request, response: Response, reason: str = "logout"
) -> dict:
    """Clear this kiosk's cookie even when its access token has expired."""
    _rfid_authorize(request, "BROWSER")
    previous = extract_access_token(request)
    if previous:
        revoke_access_token(previous)
        _automation_end(
            reason if reason in {"timeout", "invalid"} else "logout", token=previous
        )
    clear_session_cookie(response)
    response.headers["Clear-Site-Data"] = CLEAR_BROWSER_CACHE
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}
