"""
/api/auth — Authentication endpoints.
"""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from core.config import settings
from models.auth import LoginRequest, TokenResponse, UserResponse
from services.auth_service import create_access_token, decode_token, verify_password
from services.user_store import get_by_id, get_by_username, update_last_login

router = APIRouter(prefix="/auth", tags=["Auth"])

_bearer = HTTPBearer(auto_error=False)


def _current_user(creds: HTTPAuthorizationCredentials = Depends(_bearer)) -> UserResponse:
    if not creds:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        payload = decode_token(creds.credentials)
        user_id: str = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    user = get_by_id(user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return user


def _client_ip(request: Request) -> str:
    for header in ("X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP"):
        val = request.headers.get(header)
        if val:
            return val.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@router.post("/login", response_model=TokenResponse, summary="Obtain access token")
async def login(req: LoginRequest, request: Request):
    user = get_by_username(req.username)
    if not user or not verify_password(req.password, user["hashed_password"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    expires = timedelta(minutes=settings.access_token_expire_minutes)
    token, jti = create_access_token(
        data={"sub": user["id"], "username": user["username"], "role": user["role"]},
        expires_delta=expires,
    )
    update_last_login(user["id"])

    # Record session in background (don't block login on geolocation)
    ip = _client_ip(request)
    ua = request.headers.get("User-Agent", "")
    try:
        import asyncio

        from services.session_service import create_session
        asyncio.create_task(create_session(user["id"], jti, ip, ua))
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Session record failed: %s", exc)

    return TokenResponse(
        access_token=token,
        token_type="bearer",
        expires_in=int(expires.total_seconds()),
    )


@router.get("/me", response_model=UserResponse, summary="Get current user info")
async def me(current_user: UserResponse = Depends(_current_user)):
    return current_user
