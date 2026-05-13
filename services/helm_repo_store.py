from __future__ import annotations

import logging
import uuid
from typing import List, Optional

from psycopg2.extras import RealDictCursor

from models.helm_repo import HelmRepoResponse
from services.database import get_conn

logger = logging.getLogger(__name__)

def _row_to_response(row: dict) -> HelmRepoResponse:
    return HelmRepoResponse(
        id=row["id"],
        name=row["name"],
        url=row["url"],
        username=row.get("username"),
        has_password=bool(row.get("password")),
        created_at=str(row["created_at"]),
    )

def list_repos() -> List[HelmRepoResponse]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM k8s.helm_repos ORDER BY name")
            return [_row_to_response(r) for r in cur.fetchall()]

def get_repo(name: str) -> Optional[dict]:
    """Return full row including password."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM k8s.helm_repos WHERE name = %s", (name,))
            return dict(cur.fetchone()) if cur.rowcount else None

def add_repo(name: str, url: str, username: Optional[str] = None, password: Optional[str] = None) -> HelmRepoResponse:
    rid = str(uuid.uuid4())
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO k8s.helm_repos (id, name, url, username, password)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (name) DO UPDATE SET url=EXCLUDED.url, username=EXCLUDED.username, password=EXCLUDED.password
                RETURNING *
                """,
                (rid, name, url, username, password),
            )
            return _row_to_response(dict(cur.fetchone()))

def delete_repo(name: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM k8s.helm_repos WHERE name = %s", (name,))
            return cur.rowcount > 0
