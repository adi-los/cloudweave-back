"""
FastAPI dependency injection helpers.
"""
from __future__ import annotations

from fastapi import Depends, HTTPException, Path, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from models.auth import UserResponse
from models.cluster import ClusterRecord
from services.auth_service import decode_token
from services.cluster_store import get_store
from services.user_store import get_by_id

_bearer = HTTPBearer(auto_error=False)


def get_cluster(
    cluster_id: str = Path(..., description="Cluster UUID"),
) -> ClusterRecord:
    """Resolve cluster_id → ClusterRecord or raise 404."""
    try:
        return get_store().get(cluster_id)
    except KeyError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Cluster '{cluster_id}' not found",
        )


def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(_bearer),
) -> UserResponse:
    """Validate Bearer JWT, check revocation, update last_active, return user."""
    if not creds:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = decode_token(creds.credentials)
        user_id: str = payload.get("sub")
        jti: str = payload.get("jti", "")
        if not user_id:
            raise ValueError("Missing sub")
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check if this specific session was revoked
    if jti:
        try:
            from services.session_service import is_revoked, touch_session
            if is_revoked(jti):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Session has been revoked",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            # Non-blocking last_active update (ignore failures)
            touch_session(jti)
        except HTTPException:
            raise
        except Exception:
            pass

    user = get_by_id(user_id)
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
        )
    return user


def get_current_user_with_jti(
    creds: HTTPAuthorizationCredentials = Depends(_bearer),
) -> tuple[UserResponse, str]:
    """Like get_current_user but also returns the jti for session-aware endpoints."""
    get_current_user.__wrapped__ if hasattr(get_current_user, "__wrapped__") else None
    if not creds:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    try:
        payload = decode_token(creds.credentials)
        user_id = payload.get("sub")
        jti = payload.get("jti", "")
        if not user_id:
            raise ValueError()
    except Exception:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    from services.session_service import is_revoked, touch_session
    if jti and is_revoked(jti):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session revoked")
    if jti:
        touch_session(jti)
    u = get_by_id(user_id)
    if not u or not u.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return u, jti
