"""
api/routes/alerts.py — Alert scheduler config + events feed endpoints.

All config is persisted in k8s.alert_scheduler (singleton row) so that
a pod restart never loses settings.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from api.deps import get_current_user
from models.auth import UserResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/alerts", tags=["Alerts"])


# ── Pydantic models ────────────────────────────────────────────────────────────

class SchedulerConfig(BaseModel):
    enabled: bool
    interval_seconds: int = Field(ge=60, le=86400)   # 1 min … 24 h


class SchedulerStatus(BaseModel):
    enabled: bool
    interval_seconds: int
    last_run_at: Optional[datetime] = None
    running: bool


# ── Endpoints ──────────────────────────────────────────────────────────────────

@router.get("/scheduler", response_model=SchedulerStatus, summary="Get scheduler config + live status")
def get_scheduler():
    """
    Return the persisted scheduler config (from DB) plus whether the
    background job is currently running in this process.
    """
    from alerts.scheduler import get_status
    cfg = get_status()
    return {
        "enabled":          cfg.get("enabled", True),
        "interval_seconds": cfg.get("interval_seconds", 300),
        "last_run_at":      cfg.get("last_run_at"),
        "running":          cfg.get("running", False),
    }


@router.patch("/scheduler", response_model=SchedulerStatus, summary="Update scheduler config")
def patch_scheduler(body: SchedulerConfig):
    """
    Persist scheduler config to DB and apply it to the live scheduler
    immediately — no restart required.
    """
    from alerts.scheduler import reconfigure
    row = reconfigure(enabled=body.enabled, interval_seconds=body.interval_seconds)
    return {
        "enabled":          row.get("enabled", body.enabled),
        "interval_seconds": row.get("interval_seconds", body.interval_seconds),
        "last_run_at":      row.get("last_run_at"),
        "running":          row.get("running", False),
    }


@router.post("/check-now", summary="Trigger an immediate alert check")
async def check_now():
    """
    Manually run one full alert-check cycle across all clusters right now.
    Does not affect the scheduled interval.
    """
    from alerts.checker import run_all_checks
    from alerts.scheduler import mark_last_run
    await run_all_checks()
    mark_last_run()
    return {"ok": True}


# ── Alert events feed ──────────────────────────────────────────────────────────

class AlertEvent(BaseModel):
    id: str
    cluster_id: str
    cluster_name: str
    alert_type: str
    severity: str
    title: str
    namespace: Optional[str] = None
    resource_name: Optional[str] = None
    is_read: bool
    fired_at: Optional[datetime] = None


@router.get("/events", response_model=List[AlertEvent], summary="Recent alert events")
def get_alert_events(
    limit: int = Query(default=30, ge=1, le=100),
    unread_only: bool = Query(default=False),
    cluster_id: Optional[str] = Query(default=None),
    _: UserResponse = Depends(get_current_user),
):
    """Return the most recent alert events. Pass cluster_id to filter by cluster."""
    from psycopg2.extras import RealDictCursor

    from services.database import get_conn
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            conditions = []
            params: list = []
            if unread_only:
                conditions.append("is_read = FALSE")
            if cluster_id:
                conditions.append("cluster_id = %s")
                params.append(cluster_id)
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            params.append(limit)
            cur.execute(f"""
                SELECT * FROM k8s.alert_events
                {where}
                ORDER BY fired_at DESC LIMIT %s
            """, params)
            return [dict(r) for r in cur.fetchall()]


@router.get("/events/unread-count", summary="Unread alert count")
def get_unread_count(
    cluster_id: Optional[str] = Query(default=None),
    _: UserResponse = Depends(get_current_user),
):
    from services.database import get_conn
    with get_conn() as conn:
        with conn.cursor() as cur:
            if cluster_id:
                cur.execute(
                    "SELECT COUNT(*) FROM k8s.alert_events WHERE is_read = FALSE AND cluster_id = %s",
                    (cluster_id,),
                )
            else:
                cur.execute("SELECT COUNT(*) FROM k8s.alert_events WHERE is_read = FALSE")
            return {"count": cur.fetchone()[0]}


@router.post("/events/mark-all-read", summary="Mark all alerts as read")
def mark_all_read(_: UserResponse = Depends(get_current_user)):
    from services.database import get_conn
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE k8s.alert_events SET is_read = TRUE WHERE is_read = FALSE")
    return {"ok": True}


@router.post("/events/{event_id}/read", summary="Mark one alert as read")
def mark_event_read(event_id: str, _: UserResponse = Depends(get_current_user)):
    from services.database import get_conn
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE k8s.alert_events SET is_read = TRUE WHERE id = %s",
                (event_id,),
            )
    return {"ok": True}
