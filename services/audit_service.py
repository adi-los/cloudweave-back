"""
Audit log service — persist and query access management audit events.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor

from services.database import get_conn

logger = logging.getLogger(__name__)


def log_event(
    actor_id: str,
    actor_username: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str] = None,
    resource_name: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    ip_address: Optional[str] = None,
    success: bool = True,
) -> None:
    """Write an audit event to the database (fire-and-forget; never raises)."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO k8s.audit_logs
                        (actor_id, actor_username, action, resource_type,
                         resource_id, resource_name, details, ip_address, success)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        actor_id,
                        actor_username,
                        action,
                        resource_type,
                        resource_id,
                        resource_name,
                        json.dumps(details) if details else None,
                        ip_address,
                        success,
                    ),
                )
    except Exception as e:
        logger.error("Failed to write audit log: %s", e)


def list_audit_logs(
    limit: int = 100,
    offset: int = 0,
    resource_type: Optional[str] = None,
    actor_username: Optional[str] = None,
    action: Optional[str] = None,
) -> List[Dict]:
    filters = []
    params: List[Any] = []

    if resource_type:
        filters.append("resource_type = %s")
        params.append(resource_type)
    if actor_username:
        filters.append("actor_username ILIKE %s")
        params.append(f"%{actor_username}%")
    if action:
        filters.append("action ILIKE %s")
        params.append(f"%{action}%")

    where = f"WHERE {' AND '.join(filters)}" if filters else ""

    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"""
                    SELECT * FROM k8s.audit_logs
                    {where}
                    ORDER BY created_at DESC
                    LIMIT %s OFFSET %s
                    """,
                    params + [limit, offset],
                )
                rows = [dict(r) for r in cur.fetchall()]
        # Parse JSON details
        for r in rows:
            if r.get("details") and isinstance(r["details"], str):
                try:
                    r["details"] = json.loads(r["details"])
                except Exception:
                    pass
            if r.get("created_at"):
                r["created_at"] = str(r["created_at"])
        return rows
    except Exception as e:
        logger.error("Failed to list audit logs: %s", e)
        return []


def count_audit_logs(
    resource_type: Optional[str] = None,
    actor_username: Optional[str] = None,
) -> int:
    filters = []
    params: List[Any] = []
    if resource_type:
        filters.append("resource_type = %s")
        params.append(resource_type)
    if actor_username:
        filters.append("actor_username ILIKE %s")
        params.append(f"%{actor_username}%")
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM k8s.audit_logs {where}", params)
                return cur.fetchone()[0]
    except Exception:
        return 0
