"""
XKS cluster status sync — runs every 60 seconds.

For each non-deleted cluster:
  1. SSH to the Proxmox host (via datacenter credentials)
  2. Check Talos API (port 50000) on master_ip
  3. Check Kubernetes API (port 6443) on master_ip
  4. Count members via talosctl
  5. Write updated status + last_synced_at to DB

Status transitions:
  - Both APIs up → "running"
  - Talos up, K8s down → "degraded"
  - Talos down (VM off / network issue) → "stopped"
  - SSH to Proxmox fails → keep current status, log warning
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

logger = logging.getLogger(__name__)

_scheduler: Optional[AsyncIOScheduler] = None
SYNC_INTERVAL = 60  # seconds


# ── Core sync logic ────────────────────────────────────────────────────────────

async def sync_one(cluster: dict) -> None:
    """Update DB status for a single cluster by querying Proxmox via SSH."""
    from services import proxmox_store
    import asyncssh

    cluster_id = cluster["id"]
    master_ip = cluster.get("master_ip")
    datacenter_id = cluster.get("datacenter_id")

    if not master_ip or not datacenter_id:
        return

    try:
        dc = proxmox_store.get(datacenter_id)
        password = proxmox_store.get_password(datacenter_id)
    except Exception:
        return

    try:
        async with asyncssh.connect(
            dc.host, username="root", password=password,
            known_hosts=None, connect_timeout=10,
        ) as conn:

            # ── Check Talos API ────────────────────────────────────────────────
            r = await conn.run(f"nc -zv {master_ip} 50000 2>&1 || true")
            talos_up = any(kw in r.stdout for kw in ("Connected", "succeeded", "open"))

            # ── Check Kubernetes API ───────────────────────────────────────────
            r = await conn.run(f"nc -zv {master_ip} 6443 2>&1 || true")
            k8s_up = any(kw in r.stdout for kw in ("Connected", "succeeded", "open"))

            # ── Count Talos members (only if API is up) ────────────────────────
            # Note: --no-headers is not supported on talosctl v1.13 — use grep instead.
            node_count = 0
            if talos_up:
                tc = f"/tmp/xks-{cluster_id}/talosconfig"
                r = await conn.run(
                    f"talosctl --nodes {master_ip} --endpoints {master_ip} "
                    f"--talosconfig {tc} get members 2>/dev/null | grep -c 'Member' || echo 0"
                )
                try:
                    node_count = int(r.stdout.strip())
                except ValueError:
                    node_count = 0

            # ── Map to status ──────────────────────────────────────────────────
            if k8s_up and talos_up:
                new_status = "running"
                error_message = None
            elif talos_up:
                new_status = "degraded"
                error_message = "Talos API up but Kubernetes API (6443) not reachable"
            else:
                new_status = "stopped"
                error_message = f"Talos API on {master_ip}:50000 is not reachable"

            # Don't overwrite a provisioning/creating cluster's status
            skip_statuses = {"provisioning", "creating", "deleting", "deleted"}
            if cluster["status"] in skip_statuses:
                _stamp(cluster_id, node_count=node_count, k8s_api_up=k8s_up)
                return

            _update_status(
                cluster_id,
                status=new_status,
                node_count=node_count,
                k8s_api_up=k8s_up,
                error_message=error_message,
            )
            logger.debug(
                "XKS sync [%s]: status=%s nodes=%d k8s=%s",
                cluster["name"], new_status, node_count, k8s_up,
            )

    except Exception as exc:
        logger.warning("XKS sync failed for %s (%s): %s", cluster["name"], cluster_id, exc)
        _stamp(cluster_id)  # still update last_synced_at


async def sync_all() -> None:
    """Sync all non-deleted clusters."""
    from app.xks.service import list_clusters
    clusters = [
        c for c in list_clusters()
        if c["status"] not in ("deleted", "provisioning", "creating")
    ]
    if not clusters:
        return
    await asyncio.gather(*(sync_one(c) for c in clusters), return_exceptions=True)


# ── DB helpers ─────────────────────────────────────────────────────────────────

def _update_status(
    cluster_id: str,
    status: str,
    node_count: int,
    k8s_api_up: bool,
    error_message: Optional[str],
) -> None:
    from app.xks.service import update_cluster
    update_cluster(
        cluster_id,
        status=status,
        node_count=node_count,
        k8s_api_up=k8s_api_up,
        error_message=error_message,
        last_synced_at=datetime.now(timezone.utc),
    )


def _stamp(cluster_id: str, **extra) -> None:
    from app.xks.service import update_cluster
    update_cluster(
        cluster_id,
        last_synced_at=datetime.now(timezone.utc),
        **extra,
    )


# ── Scheduler ─────────────────────────────────────────────────────────────────

async def _job() -> None:
    try:
        await sync_all()
    except Exception as exc:
        logger.error("XKS sync job error: %s", exc)


def start_sync_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        return
    _scheduler = AsyncIOScheduler()
    _scheduler.add_job(
        _job,
        trigger=IntervalTrigger(seconds=SYNC_INTERVAL),
        id="xks_status_sync",
        name="XKS Cluster Status Sync",
        replace_existing=True,
        misfire_grace_time=30,
    )
    _scheduler.start()
    logger.info("XKS status sync scheduler started — interval=%ds", SYNC_INTERVAL)


def stop_sync_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
    _scheduler = None
