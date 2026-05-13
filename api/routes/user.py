"""
/api/user — User profile, preferences, password, API keys, sessions.
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from api.deps import get_current_user, get_current_user_with_jti
from models.auth import UserResponse
from models.user import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyResponse,
    PasswordChangeRequest,
    UserPreferences,
    UserPreferencesUpdate,
    UserProfileResponse,
    UserProfileUpdate,
)
from services.auth_service import hash_password, verify_password
from services.user_service import (
    create_api_key,
    get_preferences,
    get_profile,
    list_api_keys,
    revoke_api_key,
    update_profile,
    upsert_preferences,
)
from services.user_store import get_by_username

router = APIRouter(prefix="/user", tags=["User"])


# ── Session models ─────────────────────────────────────────────────────────────

class SessionResponse(BaseModel):
    id: str
    jti: str
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    device_type: Optional[str] = None
    browser: Optional[str] = None
    os: Optional[str] = None
    city: Optional[str] = None
    country: Optional[str] = None
    country_code: Optional[str] = None
    created_at: Optional[datetime] = None
    last_active_at: Optional[datetime] = None
    current: bool = False


# ── Profile ───────────────────────────────────────────────────────────────────

@router.get("/profile", response_model=UserProfileResponse)
async def get_my_profile(me: UserResponse = Depends(get_current_user)):
    profile = get_profile(me.id)
    if not profile:
        raise HTTPException(status_code=404, detail="User not found")
    return profile


@router.put("/profile", response_model=UserProfileResponse)
async def update_my_profile(
    body: UserProfileUpdate,
    me: UserResponse = Depends(get_current_user),
):
    updated = update_profile(me.id, **body.model_dump(exclude_none=True))
    if not updated:
        raise HTTPException(status_code=404, detail="User not found")
    return updated


# ── Password ──────────────────────────────────────────────────────────────────

@router.put("/password", summary="Change password")
async def change_password(
    body: PasswordChangeRequest,
    me: UserResponse = Depends(get_current_user),
):
    if body.new_password != body.confirm_password:
        raise HTTPException(status_code=400, detail="Passwords do not match")
    if len(body.new_password) < 8:
        raise HTTPException(
            status_code=400, detail="Password must be at least 8 characters"
        )

    user_row = get_by_username(me.username)
    if not user_row or not verify_password(body.current_password, user_row["hashed_password"]):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    new_hash = hash_password(body.new_password)
    from services.database import get_conn
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE k8s.users SET hashed_password = %s WHERE id = %s",
                (new_hash, me.id),
            )
    return {"success": True, "message": "Password updated successfully"}


# ── Preferences ───────────────────────────────────────────────────────────────

@router.get("/preferences", response_model=UserPreferences)
async def get_my_preferences(me: UserResponse = Depends(get_current_user)):
    return get_preferences(me.id)


@router.put("/preferences", response_model=UserPreferences)
async def update_my_preferences(
    body: UserPreferencesUpdate,
    me: UserResponse = Depends(get_current_user),
):
    return upsert_preferences(me.id, **body.model_dump(exclude_none=True))


class LanguageUpdate(BaseModel):
    language: str


@router.patch("/preferences/language", response_model=UserPreferences)
async def update_language(
    body: LanguageUpdate,
    me: UserResponse = Depends(get_current_user),
):
    if body.language not in ("en", "fr", "ar", "es", "de"):
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Unsupported language")
    return upsert_preferences(me.id, language=body.language)


# ── API Keys ──────────────────────────────────────────────────────────────────

@router.get("/api-keys", response_model=List[ApiKeyResponse])
async def list_my_api_keys(me: UserResponse = Depends(get_current_user)):
    return list_api_keys(me.id)


@router.post("/api-keys", response_model=ApiKeyCreated, status_code=201)
async def create_my_api_key(
    body: ApiKeyCreate,
    me: UserResponse = Depends(get_current_user),
):
    return create_api_key(me.id, body.name, body.environment)


@router.delete("/api-keys/{key_id}", summary="Revoke API key")
async def revoke_my_api_key(
    key_id: str,
    me: UserResponse = Depends(get_current_user),
):
    if not revoke_api_key(me.id, key_id):
        raise HTTPException(status_code=404, detail="API key not found")
    return {"success": True}


# ── Sessions ───────────────────────────────────────────────────────────────────

def _client_ip(request: Request) -> str:
    for header in ("X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP"):
        val = request.headers.get(header)
        if val:
            return val.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@router.get("/sessions", response_model=List[SessionResponse], summary="List active sessions")
async def list_my_sessions(
    request: Request,
    auth: tuple = Depends(get_current_user_with_jti),
):
    me, current_jti = auth
    from services.session_service import create_session, list_sessions
    rows = list_sessions(me.id)

    # Session may not exist if user logged in before session tracking was enabled —
    # register it now so the current session always appears in the list.
    if not any(r["jti"] == current_jti for r in rows):
        ip = _client_ip(request)
        ua = request.headers.get("User-Agent", "")
        try:
            await create_session(me.id, current_jti, ip, ua)
            rows = list_sessions(me.id)
        except Exception:
            pass

    return [
        SessionResponse(**{k: v for k, v in row.items()}, current=(row["jti"] == current_jti))
        for row in rows
    ]


@router.delete("/sessions/others", summary="Revoke all sessions except current")
async def revoke_other_sessions(
    auth: tuple = Depends(get_current_user_with_jti),
):
    me, current_jti = auth
    from services.session_service import revoke_all_except
    count = revoke_all_except(me.id, current_jti)
    return {"success": True, "revoked": count}


@router.delete("/sessions/{session_id}", summary="Revoke a specific session")
async def revoke_my_session(
    session_id: str,
    auth: tuple = Depends(get_current_user_with_jti),
):
    me, current_jti = auth
    from services.session_service import list_sessions, revoke_session
    # Prevent revoking current session via this endpoint
    rows = list_sessions(me.id)
    target = next((r for r in rows if r["id"] == session_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Session not found")
    if target["jti"] == current_jti:
        raise HTTPException(status_code=400, detail="Cannot revoke your current session here — use sign out instead")
    if not revoke_session(session_id, me.id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"success": True}
