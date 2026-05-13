"""
alerts/scheduler.py — DB-backed APScheduler that persists all config in
                      k8s.alert_scheduler so restarts don't lose settings.
"""
from __future__ import annotations

import logging
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)

_scheduler: Optional[AsyncIOScheduler] = None

DEFAULT_INTERVAL = 300  # seconds


# ── DB helpers ─────────────────────────────────────────────────────────────────

def load_config() -> dict:
    """
    Read the singleton scheduler config row from the DB.
    Returns safe defaults if the table isn't available yet.
    """
    try:
        from services.database import get_conn
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT enabled, interval_seconds, last_run_at "
                    "FROM k8s.alert_scheduler WHERE id = 'singleton'"
                )
                row = cur.fetchone()
        if row:
            return dict(row)
    except Exception as exc:
        logger.warning("Could not load scheduler config from DB: %s", exc)
    return {"enabled": True, "interval_seconds": DEFAULT_INTERVAL, "last_run_at": None}


def save_config(enabled: bool, interval_seconds: int) -> dict:
    """Upsert the scheduler config and return the updated row."""
    from services.database import get_conn
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                INSERT INTO k8s.alert_scheduler (id, enabled, interval_seconds, updated_at)
                VALUES ('singleton', %(enabled)s, %(interval_seconds)s, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    enabled          = EXCLUDED.enabled,
                    interval_seconds = EXCLUDED.interval_seconds,
                    updated_at       = NOW()
                RETURNING *
            """, {"enabled": enabled, "interval_seconds": interval_seconds})
            return dict(cur.fetchone())


def mark_last_run() -> None:
    """Stamp the last_run_at timestamp after every successful check cycle."""
    try:
        from services.database import get_conn
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE k8s.alert_scheduler SET last_run_at = NOW() WHERE id = 'singleton'"
                )
    except Exception as exc:
        logger.warning("Could not update last_run_at: %s", exc)


def get_status() -> dict:
    """Return current DB config + live scheduler state."""
    cfg = load_config()
    cfg["running"] = _scheduler is not None and _scheduler.running
    return cfg


# ── Job wrapper ────────────────────────────────────────────────────────────────

async def _job() -> None:
    from alerts.checker import run_all_checks
    try:
        await run_all_checks()
        mark_last_run()
    except Exception as exc:
        logger.error("Alert check job error: %s", exc)


# ── Public interface ───────────────────────────────────────────────────────────

def start_scheduler() -> None:
    """
    Start the scheduler using config from the DB.
    If DB says disabled=True, the scheduler won't start.
    Safe to call multiple times.
    """
    global _scheduler

    if _scheduler and _scheduler.running:
        return

    cfg = load_config()

    if not cfg["enabled"]:
        logger.info("Alert scheduler disabled in DB — not starting")
        return

    interval = cfg["interval_seconds"]
    _scheduler = AsyncIOScheduler()
    _scheduler.add_job(
        _job,
        trigger=IntervalTrigger(seconds=interval),
        id="alert_checker",
        name="Kubernetes Alert Checker",
        replace_existing=True,
        misfire_grace_time=60,
    )
    _scheduler.start()
    logger.info("Alert scheduler started — interval=%ds", interval)


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Alert scheduler stopped")
    _scheduler = None


def reconfigure(enabled: bool, interval_seconds: int) -> dict:
    """
    Persist new config to DB and apply it to the live scheduler immediately.
    Called by the API — no restart required.
    """
    global _scheduler

    row = save_config(enabled, interval_seconds)

    if not enabled:
        # Disable: stop the scheduler if running
        if _scheduler and _scheduler.running:
            _scheduler.shutdown(wait=False)
            _scheduler = None
            logger.info("Alert scheduler disabled via API")
    else:
        # Enable / reconfigure interval
        if _scheduler and _scheduler.running:
            # Reschedule with new interval
            _scheduler.reschedule_job(
                "alert_checker",
                trigger=IntervalTrigger(seconds=interval_seconds),
            )
            logger.info("Alert scheduler interval updated to %ds via API", interval_seconds)
        else:
            # Wasn't running — start fresh
            _scheduler = AsyncIOScheduler()
            _scheduler.add_job(
                _job,
                trigger=IntervalTrigger(seconds=interval_seconds),
                id="alert_checker",
                name="Kubernetes Alert Checker",
                replace_existing=True,
                misfire_grace_time=60,
            )
            _scheduler.start()
            logger.info("Alert scheduler enabled via API — interval=%ds", interval_seconds)

    row["running"] = _scheduler is not None and _scheduler.running
    return row
