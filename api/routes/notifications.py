"""
api/routes/notifications.py — CRUD for notification channels (Slack, Email, WhatsApp).
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel

from services.database import get_conn

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/notifications", tags=["Notifications"])


# ── Pydantic models ────────────────────────────────────────────────────────────

class ChannelIn(BaseModel):
    name: str
    type: str           # slack | email | whatsapp
    webhook_url: Optional[str] = None
    email: Optional[str] = None
    enabled: bool = True


class ChannelOut(ChannelIn):
    id: str
    created_at: Optional[datetime] = None


class ChannelUpdate(BaseModel):
    name: Optional[str] = None
    webhook_url: Optional[str] = None
    email: Optional[str] = None
    enabled: Optional[bool] = None


# ── Channel CRUD ──────────────────────────────────────────────────────────────

@router.get("/channels", response_model=List[ChannelOut])
def list_channels(type: Optional[str] = None):
    sql = "SELECT * FROM k8s.notification_channels"
    params = []
    if type:
        sql += " WHERE type = %s"
        params.append(type)
    sql += " ORDER BY created_at DESC"
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/channels", response_model=ChannelOut, status_code=201)
def create_channel(body: ChannelIn):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                INSERT INTO k8s.notification_channels (name, type, webhook_url, email, enabled)
                VALUES (%(name)s, %(type)s, %(webhook_url)s, %(email)s, %(enabled)s)
                RETURNING *
            """, body.model_dump())
            row = cur.fetchone()
    return dict(row)


@router.put("/channels/{channel_id}", response_model=ChannelOut)
def update_channel(channel_id: str, body: ChannelUpdate):
    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise ValueError("No fields to update")
    set_clause = ", ".join(f"{k} = %({k})s" for k in updates)
    updates["id"] = channel_id
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"UPDATE k8s.notification_channels SET {set_clause} WHERE id = %(id)s RETURNING *",
                updates,
            )
            row = cur.fetchone()
    if not row:
        raise KeyError(f"Channel '{channel_id}' not found")
    return dict(row)


@router.delete("/channels/{channel_id}", status_code=204)
def delete_channel(channel_id: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM k8s.notification_channels WHERE id = %s RETURNING id",
                (channel_id,),
            )
            deleted = cur.fetchone()
    if not deleted:
        raise KeyError(f"Channel '{channel_id}' not found")


@router.post("/channels/{channel_id}/test")
async def test_channel(channel_id: str):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM k8s.notification_channels WHERE id = %s", (channel_id,))
            row = cur.fetchone()
    if not row:
        raise KeyError(f"Channel '{channel_id}' not found")
    ch = dict(row)

    if ch["type"] == "slack":
        if not ch.get("webhook_url"):
            raise ValueError("No webhook URL configured")
        from alerts.slack import send_alert
        sent = await send_alert(
            ch["webhook_url"],
            severity="info",
            title="Procia Cloud Test Notification",
            cluster="test",
            fields=[
                ("Channel", ch["name"]),
                ("Status", "Connection successful"),
                ("Source", "Procia Cloud Alerting"),
            ],
        )
        return {"ok": sent, "type": "slack"}

    raise ValueError(f"Test not supported for type '{ch['type']}'")


# ── Cluster ↔ Channel bindings ────────────────────────────────────────────────

class BindingIn(BaseModel):
    channel_id: str
    cooldown_minutes: int = 60
    enabled: bool = True


class BindingOut(BindingIn):
    id: str
    cluster_id: str
    channel_name: Optional[str] = None
    channel_type: Optional[str] = None


@router.get("/clusters/{cluster_id}/bindings", response_model=List[BindingOut])
def list_bindings(cluster_id: str):
    sql = """
        SELECT b.*, c.name as channel_name, c.type as channel_type
        FROM k8s.cluster_notification_channels b
        JOIN k8s.notification_channels c ON c.id = b.channel_id
        WHERE b.cluster_id = %s
        ORDER BY c.type, c.name
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (cluster_id,))
            rows = cur.fetchall()
    return [dict(r) for r in rows]


@router.post("/clusters/{cluster_id}/bindings", response_model=BindingOut, status_code=201)
def create_binding(cluster_id: str, body: BindingIn):
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                INSERT INTO k8s.cluster_notification_channels
                    (cluster_id, channel_id, cooldown_minutes, enabled)
                VALUES (%(cluster_id)s, %(channel_id)s, %(cooldown_minutes)s, %(enabled)s)
                ON CONFLICT (cluster_id, channel_id) DO UPDATE SET
                    cooldown_minutes = EXCLUDED.cooldown_minutes,
                    enabled          = EXCLUDED.enabled
                RETURNING *
            """, {"cluster_id": cluster_id, **body.model_dump()})
            row = cur.fetchone()
        # Get channel details
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT name, type FROM k8s.notification_channels WHERE id = %s", (body.channel_id,))
            ch = cur.fetchone()
    result = dict(row)
    if ch:
        result["channel_name"] = ch["name"]
        result["channel_type"] = ch["type"]
    return result


@router.delete("/clusters/{cluster_id}/bindings/{binding_id}", status_code=204)
def delete_binding(cluster_id: str, binding_id: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM k8s.cluster_notification_channels WHERE id = %s AND cluster_id = %s RETURNING id",
                (binding_id, cluster_id),
            )
            deleted = cur.fetchone()
    if not deleted:
        raise KeyError(f"Binding '{binding_id}' not found")
