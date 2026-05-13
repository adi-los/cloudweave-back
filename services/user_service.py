"""
User profile, preferences, and API key management.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from typing import Optional

from psycopg2.extras import RealDictCursor

from models.user import (
    ApiKeyCreated,
    ApiKeyResponse,
    UserPreferences,
    UserProfileResponse,
)
from services.database import get_conn

logger = logging.getLogger(__name__)


# ── Profile ───────────────────────────────────────────────────────────────────

def get_profile(user_id: str) -> Optional[UserProfileResponse]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM k8s.users WHERE id = %s", (user_id,))
            row = cur.fetchone()
    if not row:
        return None
    row = dict(row)
    return UserProfileResponse(
        id=row["id"],
        username=row["username"],
        email=row["email"],
        full_name=row.get("full_name"),
        role=row["role"],
        is_active=bool(row["is_active"]),
        timezone=row.get("timezone"),
        organization=row.get("organization"),
        job_title=row.get("job_title"),
        created_at=str(row["created_at"]) if row.get("created_at") else None,
    )


def update_profile(user_id: str, **fields) -> Optional[UserProfileResponse]:
    valid = {k: v for k, v in fields.items() if v is not None}
    if not valid:
        return get_profile(user_id)
    sets = ", ".join(f"{k} = %s" for k in valid)
    vals = list(valid.values()) + [user_id]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE k8s.users SET {sets} WHERE id = %s", vals)
    return get_profile(user_id)


# ── Preferences ───────────────────────────────────────────────────────────────

def get_preferences(user_id: str) -> UserPreferences:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM k8s.user_preferences WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
    if not row:
        return UserPreferences()
    row = dict(row)
    return UserPreferences(
        theme=row.get("theme", "dark"),
        compact_mode=bool(row.get("compact_mode", False)),
        accent_color=row.get("accent_color", "#06B6D4"),
        auto_refresh=bool(row.get("auto_refresh", True)),
        auto_refresh_interval=int(row.get("auto_refresh_interval", 30)),
        default_cluster_id=row.get("default_cluster_id"),
        default_namespace=row.get("default_namespace", "default"),
        default_time_range=row.get("default_time_range", "1h"),
        critical_alerts=bool(row.get("critical_alerts", True)),
        warning_alerts=bool(row.get("warning_alerts", True)),
        deployment_updates=bool(row.get("deployment_updates", True)),
        email_notifications=bool(row.get("email_notifications", False)),
        slack_notifications=bool(row.get("slack_notifications", False)),
        session_timeout=row.get("session_timeout", "1h"),
        two_factor_enabled=bool(row.get("two_factor_enabled", False)),
        language=row.get("language", "en"),
    )


def upsert_preferences(user_id: str, **fields) -> UserPreferences:
    valid = {k: v for k, v in fields.items() if v is not None}  # caller passes exclude_none
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id FROM k8s.user_preferences WHERE user_id = %s",
                (user_id,),
            )
            existing = cur.fetchone()
            if existing:
                if valid:
                    sets = ", ".join(f"{k} = %s" for k in valid)
                    vals = list(valid.values()) + [user_id]
                    cur.execute(
                        f"UPDATE k8s.user_preferences SET {sets} WHERE user_id = %s",
                        vals,
                    )
            else:
                defaults = UserPreferences().model_dump()
                defaults.update(valid)
                cols = ["user_id"] + list(defaults.keys())
                placeholders = ", ".join(["%s"] * len(cols))
                col_str = ", ".join(cols)
                vals = [user_id] + list(defaults.values())
                cur.execute(
                    f"INSERT INTO k8s.user_preferences ({col_str}) VALUES ({placeholders})",
                    vals,
                )
    return get_preferences(user_id)


# ── API Keys ──────────────────────────────────────────────────────────────────

def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def list_api_keys(user_id: str) -> list[ApiKeyResponse]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """SELECT * FROM k8s.api_keys
                   WHERE user_id = %s AND revoked_at IS NULL
                   ORDER BY created_at DESC""",
                (user_id,),
            )
            rows = [dict(r) for r in cur.fetchall()]
    return [
        ApiKeyResponse(
            id=r["id"],
            name=r["name"],
            key_preview=r["key_preview"],
            environment=r["environment"],
            created_at=str(r["created_at"]),
            last_used_at=str(r["last_used_at"]) if r.get("last_used_at") else None,
            revoked=False,
        )
        for r in rows
    ]


def create_api_key(user_id: str, name: str, environment: str) -> ApiKeyCreated:
    raw_key = f"cw_{environment[:4]}_{secrets.token_hex(24)}"
    key_hash = _hash_key(raw_key)
    preview = f"cw_{environment[:4]}_****{raw_key[-6:]}"

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """INSERT INTO k8s.api_keys (user_id, name, key_hash, key_preview, environment)
                   VALUES (%s, %s, %s, %s, %s) RETURNING *""",
                (user_id, name, key_hash, preview, environment),
            )
            row = dict(cur.fetchone())

    return ApiKeyCreated(
        id=row["id"],
        name=row["name"],
        key=raw_key,
        key_preview=preview,
        environment=row["environment"],
        created_at=str(row["created_at"]),
    )


def revoke_api_key(user_id: str, key_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE k8s.api_keys SET revoked_at = NOW()
                   WHERE id = %s AND user_id = %s AND revoked_at IS NULL""",
                (key_id, user_id),
            )
            return cur.rowcount > 0
