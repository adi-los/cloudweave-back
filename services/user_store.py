"""
User CRUD — backed by k8s.users PostgreSQL table.
"""
from __future__ import annotations

import logging
from typing import Optional

from psycopg2.extras import RealDictCursor

from models.auth import UserResponse
from services.auth_service import hash_password
from services.database import get_conn

logger = logging.getLogger(__name__)


def _row_to_user(row: dict) -> UserResponse:
    return UserResponse(
        id=row["id"],
        username=row["username"],
        email=row["email"],
        full_name=row.get("full_name"),
        role=row["role"],
        is_active=bool(row["is_active"]),
    )


def get_by_username(username: str) -> Optional[dict]:
    """Return raw row (including hashed_password) or None."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM k8s.users WHERE username = %s AND is_active = TRUE",
                (username,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def get_by_id(user_id: str) -> Optional[UserResponse]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM k8s.users WHERE id = %s", (user_id,))
            row = cur.fetchone()
            return _row_to_user(dict(row)) if row else None


def list_users() -> list[UserResponse]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM k8s.users ORDER BY created_at")
            return [_row_to_user(dict(r)) for r in cur.fetchall()]


def create_user(username: str, email: str, password: str,
                full_name: Optional[str] = None, role: str = "viewer") -> UserResponse:
    hashed = hash_password(password)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO k8s.users (username, email, full_name, hashed_password, role)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *
                """,
                (username, email, full_name, hashed, role),
            )
            row = cur.fetchone()
            return _row_to_user(dict(row))


def update_last_login(user_id: str) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE k8s.users SET last_login = NOW() WHERE id = %s",
                (user_id,),
            )


def seed_admin() -> None:
    """Create the default admin user if it doesn't exist yet."""
    existing = get_by_username("admin")
    if existing:
        return
    try:
        create_user(
            username="admin",
            email="admin@procia-cloud.io",
            password="admin",
            full_name="Administrator",
            role="admin",
        )
        logger.info("Default admin user created (admin / admin)")
    except Exception as exc:
        logger.warning("Could not seed admin user: %s", exc)
