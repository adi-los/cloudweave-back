"""
alerts/checker.py — Runs all alert rules against every cluster and fires
                    Slack notifications for new findings (deduplication via DB).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import List

from psycopg2.extras import RealDictCursor

from alerts.rules import (
    AlertFinding,
    check_critical_events,
    check_deployment_failures,
    check_high_restarts,
    check_image_pull_errors,
    check_node_health,
    check_pod_crashes,
    check_pvc_issues,
)
from alerts.slack import send_alert
from services.database import get_conn

logger = logging.getLogger(__name__)


# ── Deduplication helpers ──────────────────────────────────────────────────────

def _fingerprint_with_channel(cluster_id: str, channel_id: str, finding: AlertFinding) -> str:
    key = f"{cluster_id}|{channel_id}|{finding.alert_type}|{finding.namespace}|{finding.resource_name}"
    return hashlib.sha256(key.encode()).hexdigest()


def _is_suppressed(fingerprint: str, cooldown_minutes: int) -> bool:
    """Returns True if this alert was already sent within the cooldown window."""
    sql = """
        SELECT fired_at FROM k8s.alert_dedup
        WHERE fingerprint = %s
          AND fired_at > NOW() - INTERVAL '%s minutes'
        LIMIT 1
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (fingerprint, cooldown_minutes))
                return cur.fetchone() is not None
    except Exception as exc:
        logger.warning("Dedup check failed: %s", exc)
        return False


def _mark_fired(fingerprint: str) -> None:
    sql = """
        INSERT INTO k8s.alert_dedup (fingerprint, fired_at)
        VALUES (%s, NOW())
        ON CONFLICT (fingerprint) DO UPDATE SET fired_at = NOW()
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, (fingerprint,))
    except Exception as exc:
        logger.warning("Dedup mark failed: %s", exc)


_EVENT_COOLDOWN_MINUTES = 60  # deduplicate bell events at 1-hour window


def _event_fingerprint(cluster_id: str, finding: AlertFinding) -> str:
    """Dedup key for the notification bell (channel-agnostic)."""
    key = f"event|{cluster_id}|{finding.alert_type}|{finding.namespace}|{finding.resource_name}"
    return hashlib.sha256(key.encode()).hexdigest()


def _save_event(cluster_id: str, cluster_name: str, finding: AlertFinding) -> None:
    """
    Persist a finding to alert_events (notification bell feed).
    Deduplicated with a 1-hour cooldown so the same issue doesn't spam the feed.
    """
    fp = _event_fingerprint(cluster_id, finding)
    if _is_suppressed(fp, _EVENT_COOLDOWN_MINUTES):
        return
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO k8s.alert_events
                        (cluster_id, cluster_name, alert_type, severity,
                         title, namespace, resource_name)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (
                    cluster_id, cluster_name, finding.alert_type, finding.severity,
                    finding.title, finding.namespace or None, finding.resource_name or None,
                ))
        # Reuse the dedup table so we don't insert duplicates next run
        _mark_fired(fp)
    except Exception as exc:
        logger.warning("Failed to save alert event: %s", exc)


# ── Per-cluster checker ────────────────────────────────────────────────────────

async def check_cluster(cluster_id: str, cluster_name: str) -> None:
    # Build K8s API clients (required for everything)
    try:
        from kubernetes import client as kc

        from services.cluster_access import get_api_client
        from services.cluster_store import get_store

        cluster = get_store().get(cluster_id)
        k8s_client = await asyncio.get_event_loop().run_in_executor(
            None, get_api_client, cluster
        )
        core_v1 = kc.CoreV1Api(k8s_client)
        apps_v1 = kc.AppsV1Api(k8s_client)
    except Exception as exc:
        logger.warning("Cannot build K8s client for cluster %s: %s", cluster_id, exc)
        return

    # Collect all findings
    findings: List[AlertFinding] = []

    def _run_rules():
        findings.extend(check_node_health(core_v1))
        findings.extend(check_pod_crashes(core_v1))
        findings.extend(check_deployment_failures(apps_v1))
        findings.extend(check_image_pull_errors(core_v1))
        findings.extend(check_pvc_issues(core_v1))
        findings.extend(check_high_restarts(core_v1))
        findings.extend(check_critical_events(core_v1))

    try:
        await asyncio.get_event_loop().run_in_executor(None, _run_rules)
    except Exception as exc:
        logger.error("Rule execution error for cluster %s: %s", cluster_id, exc)
        return

    logger.debug("Cluster %s: %d finding(s)", cluster_name, len(findings))

    # ── Always save new findings to the notification bell feed ────────────────
    for finding in findings:
        _save_event(cluster_id, cluster_name, finding)

    # ── Fire Slack alerts for configured channel bindings (if any) ────────────
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT b.id as binding_id, b.cooldown_minutes,
                           c.id as channel_id, c.type, c.webhook_url, c.name as channel_name
                    FROM k8s.cluster_notification_channels b
                    JOIN k8s.notification_channels c ON c.id = b.channel_id
                    WHERE b.cluster_id = %s AND b.enabled = TRUE AND c.enabled = TRUE
                """, (cluster_id,))
                bindings = [dict(r) for r in cur.fetchall()]
    except Exception as exc:
        logger.warning("Failed to load bindings for cluster %s: %s", cluster_id, exc)
        bindings = []

    for binding in bindings:
        if binding["type"] != "slack" or not binding.get("webhook_url"):
            continue
        cooldown = binding["cooldown_minutes"]
        for finding in findings:
            fp = _fingerprint_with_channel(cluster_id, binding["channel_id"], finding)
            if _is_suppressed(fp, cooldown):
                continue
            sent = await send_alert(
                binding["webhook_url"],
                severity=finding.severity,
                title=finding.title,
                cluster=cluster_name,
                fields=finding.fields,
            )
            if sent:
                _mark_fired(fp)
                logger.info(
                    "Alert fired [%s]: %s / %s / %s",
                    binding["channel_name"], cluster_name,
                    finding.alert_type, finding.resource_name,
                )


# ── Global checker (runs across all clusters) ─────────────────────────────────

async def run_all_checks() -> None:
    """Called by the scheduler on each tick."""
    try:
        from services.cluster_store import get_store
        clusters = get_store().list()
    except Exception as exc:
        logger.error("Failed to list clusters for alert check: %s", exc)
        return

    tasks = [check_cluster(c.id, c.display_name or c.name) for c in clusters]
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
