"""
infra_store.py — DB read/write layer for the infra schema.

All Proxmox live data is persisted here by the sync scheduler.
Frontend-facing API routes read from here instead of hitting Proxmox directly.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from psycopg2.extras import RealDictCursor

from services.database import get_conn

logger = logging.getLogger(__name__)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Nodes ──────────────────────────────────────────────────────────────────────

def upsert_node(dc_id: str, node: dict) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO infra.nodes
                    (id, datacenter_id, node_name, status, cpu_usage, maxcpu,
                     mem_used_bytes, maxmem_bytes, disk_used_bytes, maxdisk_bytes,
                     uptime_seconds, ip_address, pve_version, kernel_version, last_seen)
                VALUES (gen_random_uuid()::text, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (datacenter_id, node_name) DO UPDATE SET
                    status          = EXCLUDED.status,
                    cpu_usage       = EXCLUDED.cpu_usage,
                    maxcpu          = EXCLUDED.maxcpu,
                    mem_used_bytes  = EXCLUDED.mem_used_bytes,
                    maxmem_bytes    = EXCLUDED.maxmem_bytes,
                    disk_used_bytes = EXCLUDED.disk_used_bytes,
                    maxdisk_bytes   = EXCLUDED.maxdisk_bytes,
                    uptime_seconds  = EXCLUDED.uptime_seconds,
                    ip_address      = EXCLUDED.ip_address,
                    pve_version     = EXCLUDED.pve_version,
                    kernel_version  = EXCLUDED.kernel_version,
                    last_seen       = NOW()
                """,
                (
                    dc_id,
                    node["node_name"],
                    node.get("status", "unknown"),
                    node.get("cpu_usage", 0.0),
                    node.get("maxcpu", 0),
                    node.get("mem_used_bytes", 0),
                    node.get("maxmem_bytes", 0),
                    node.get("disk_used_bytes", 0),
                    node.get("maxdisk_bytes", 0),
                    node.get("uptime_seconds", 0),
                    node.get("ip_address"),
                    node.get("pve_version"),
                    node.get("kernel_version"),
                ),
            )
        conn.commit()


def list_nodes(dc_id: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM infra.nodes WHERE datacenter_id = %s ORDER BY node_name",
                (dc_id,),
            )
            return [dict(r) for r in cur.fetchall()]


# ── VMs / PCEs ─────────────────────────────────────────────────────────────────

def upsert_vm(dc_id: str, vm: dict) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO infra.vms
                    (id, datacenter_id, node_name, vmid, name, type, status, cpus,
                     maxmem_bytes, maxdisk_bytes, mem_used_bytes, cpu_usage,
                     uptime_seconds, ip_address, os_type, template, tags, ha_state, last_seen)
                VALUES (gen_random_uuid()::text, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (datacenter_id, vmid) DO UPDATE SET
                    node_name      = EXCLUDED.node_name,
                    name           = EXCLUDED.name,
                    type           = EXCLUDED.type,
                    status         = EXCLUDED.status,
                    cpus           = EXCLUDED.cpus,
                    maxmem_bytes   = EXCLUDED.maxmem_bytes,
                    maxdisk_bytes  = EXCLUDED.maxdisk_bytes,
                    mem_used_bytes = EXCLUDED.mem_used_bytes,
                    cpu_usage      = EXCLUDED.cpu_usage,
                    uptime_seconds = EXCLUDED.uptime_seconds,
                    ip_address     = EXCLUDED.ip_address,
                    os_type        = EXCLUDED.os_type,
                    template       = EXCLUDED.template,
                    tags           = EXCLUDED.tags,
                    ha_state       = EXCLUDED.ha_state,
                    last_seen      = NOW()
                """,
                (
                    dc_id,
                    vm["node_name"],
                    vm["vmid"],
                    vm.get("name", f"vm-{vm['vmid']}"),
                    vm.get("type", "qemu"),
                    vm.get("status", "unknown"),
                    vm.get("cpus", 0),
                    vm.get("maxmem_bytes", 0),
                    vm.get("maxdisk_bytes", 0),
                    vm.get("mem_used_bytes", 0),
                    vm.get("cpu_usage", 0.0),
                    vm.get("uptime_seconds", 0),
                    vm.get("ip_address"),
                    vm.get("os_type"),
                    vm.get("template", False),
                    vm.get("tags"),
                    vm.get("ha_state"),
                ),
            )
        conn.commit()


def delete_stale_vms(dc_id: str, seen_vmids: list[int]) -> int:
    """Remove VMs that no longer exist on Proxmox."""
    if not seen_vmids:
        return 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM infra.vms WHERE datacenter_id = %s AND vmid != ALL(%s)",
                (dc_id, seen_vmids),
            )
            deleted = cur.rowcount
        conn.commit()
    return deleted


def list_vms(dc_id: str, node_name: Optional[str] = None) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if node_name:
                cur.execute(
                    "SELECT * FROM infra.vms WHERE datacenter_id = %s AND node_name = %s ORDER BY vmid",
                    (dc_id, node_name),
                )
            else:
                cur.execute(
                    "SELECT * FROM infra.vms WHERE datacenter_id = %s ORDER BY node_name, vmid",
                    (dc_id,),
                )
            return [dict(r) for r in cur.fetchall()]


# ── Bridges ────────────────────────────────────────────────────────────────────

def upsert_bridge(dc_id: str, bridge: dict) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO infra.bridges
                    (id, datacenter_id, node_name, iface, type, address, gateway,
                     vlan_aware, bridge_ports, autostart, active, comments, last_seen)
                VALUES (gen_random_uuid()::text, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (datacenter_id, node_name, iface) DO UPDATE SET
                    type         = EXCLUDED.type,
                    address      = EXCLUDED.address,
                    gateway      = EXCLUDED.gateway,
                    vlan_aware   = EXCLUDED.vlan_aware,
                    bridge_ports = EXCLUDED.bridge_ports,
                    autostart    = EXCLUDED.autostart,
                    active       = EXCLUDED.active,
                    comments     = EXCLUDED.comments,
                    last_seen    = NOW()
                """,
                (
                    dc_id,
                    bridge["node_name"],
                    bridge["iface"],
                    bridge.get("type", "bridge"),
                    bridge.get("address"),
                    bridge.get("gateway"),
                    bridge.get("vlan_aware", False),
                    bridge.get("bridge_ports"),
                    bridge.get("autostart", False),
                    bridge.get("active", False),
                    bridge.get("comments"),
                ),
            )
        conn.commit()


def delete_stale_bridges(dc_id: str, node_name: str, seen_ifaces: list[str]) -> int:
    """Remove bridges that no longer exist on a node."""
    if not seen_ifaces:
        return 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM infra.bridges WHERE datacenter_id = %s AND node_name = %s AND iface != ALL(%s)",
                (dc_id, node_name, seen_ifaces),
            )
            deleted = cur.rowcount
        conn.commit()
    return deleted


def list_bridges(dc_id: str, node_name: Optional[str] = None) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if node_name:
                cur.execute(
                    "SELECT * FROM infra.bridges WHERE datacenter_id = %s AND node_name = %s ORDER BY iface",
                    (dc_id, node_name),
                )
            else:
                cur.execute(
                    "SELECT * FROM infra.bridges WHERE datacenter_id = %s ORDER BY node_name, iface",
                    (dc_id,),
                )
            return [dict(r) for r in cur.fetchall()]


def get_bridge(dc_id: str, node_name: str, iface: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM infra.bridges WHERE datacenter_id = %s AND node_name = %s AND iface = %s",
                (dc_id, node_name, iface),
            )
            row = cur.fetchone()
    return dict(row) if row else None


# ── Storage pools ──────────────────────────────────────────────────────────────

def upsert_storage_pool(dc_id: str, pool: dict) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO infra.storage_pools
                    (id, datacenter_id, storage_name, type, content,
                     total_bytes, used_bytes, avail_bytes, enabled, shared, nodes, last_seen)
                VALUES (gen_random_uuid()::text, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (datacenter_id, storage_name) DO UPDATE SET
                    type        = EXCLUDED.type,
                    content     = EXCLUDED.content,
                    total_bytes = EXCLUDED.total_bytes,
                    used_bytes  = EXCLUDED.used_bytes,
                    avail_bytes = EXCLUDED.avail_bytes,
                    enabled     = EXCLUDED.enabled,
                    shared      = EXCLUDED.shared,
                    nodes       = EXCLUDED.nodes,
                    last_seen   = NOW()
                """,
                (
                    dc_id,
                    pool["storage_name"],
                    pool.get("type", ""),
                    pool.get("content"),
                    pool.get("total_bytes", 0),
                    pool.get("used_bytes", 0),
                    pool.get("avail_bytes", 0),
                    pool.get("enabled", True),
                    pool.get("shared", False),
                    pool.get("nodes"),
                ),
            )
        conn.commit()


def list_storage_pools(dc_id: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM infra.storage_pools WHERE datacenter_id = %s ORDER BY storage_name",
                (dc_id,),
            )
            return [dict(r) for r in cur.fetchall()]


# ── Ceph pools ─────────────────────────────────────────────────────────────────

def upsert_ceph_pool(dc_id: str, pool: dict) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO infra.ceph_pools
                    (id, datacenter_id, pool_name, pool_id, size, min_size, crush_rule,
                     pg_num, pg_autoscale_mode, total_bytes, used_bytes, percent_used, last_seen)
                VALUES (gen_random_uuid()::text, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (datacenter_id, pool_name) DO UPDATE SET
                    pool_id           = EXCLUDED.pool_id,
                    size              = EXCLUDED.size,
                    min_size          = EXCLUDED.min_size,
                    crush_rule        = EXCLUDED.crush_rule,
                    pg_num            = EXCLUDED.pg_num,
                    pg_autoscale_mode = EXCLUDED.pg_autoscale_mode,
                    total_bytes       = EXCLUDED.total_bytes,
                    used_bytes        = EXCLUDED.used_bytes,
                    percent_used      = EXCLUDED.percent_used,
                    last_seen         = NOW()
                """,
                (
                    dc_id,
                    pool["pool_name"],
                    pool.get("pool_id"),
                    pool.get("size", 3),
                    pool.get("min_size", 2),
                    pool.get("crush_rule"),
                    pool.get("pg_num"),
                    pool.get("pg_autoscale_mode"),
                    pool.get("total_bytes", 0),
                    pool.get("used_bytes", 0),
                    pool.get("percent_used", 0.0),
                ),
            )
        conn.commit()


def list_ceph_pools(dc_id: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM infra.ceph_pools WHERE datacenter_id = %s ORDER BY pool_name",
                (dc_id,),
            )
            return [dict(r) for r in cur.fetchall()]


# ── Datacenter sync metadata ───────────────────────────────────────────────────

def update_sync_status(dc_id: str, status: str, error: Optional[str] = None) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE infra.proxmox_datacenters
                SET status = %s, last_synced_at = NOW(), updated_at = NOW()
                WHERE id = %s
                """,
                (status, dc_id),
            )
        conn.commit()


def get_sync_summary(dc_id: str) -> dict:
    """Return counts from DB for dashboard display."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT COUNT(*) AS c FROM infra.nodes WHERE datacenter_id = %s", (dc_id,))
            node_count = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM infra.nodes WHERE datacenter_id = %s AND status = 'online'", (dc_id,))
            online_nodes = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM infra.vms WHERE datacenter_id = %s", (dc_id,))
            total_vms = cur.fetchone()["c"]
            cur.execute("SELECT COUNT(*) AS c FROM infra.vms WHERE datacenter_id = %s AND status = 'running'", (dc_id,))
            running_vms = cur.fetchone()["c"]
            cur.execute("SELECT last_synced_at, status, cluster_name FROM infra.proxmox_datacenters WHERE id = %s", (dc_id,))
            dc_row = cur.fetchone()
    return {
        "node_count": node_count,
        "online_nodes": online_nodes,
        "total_vms": total_vms,
        "running_vms": running_vms,
        "last_synced_at": dc_row["last_synced_at"] if dc_row else None,
        "status": dc_row["status"] if dc_row else "unknown",
        "cluster_name": dc_row["cluster_name"] if dc_row else None,
    }


# ── OS Images / ISO catalog ────────────────────────────────────────────────────

def upsert_os_image(dc_id: str, img: dict) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO infra.os_images
                    (id, datacenter_id, storage_name, volid, filename, content_type,
                     format, size_bytes, os_name, os_version, os_family, arch, ctime, last_seen)
                VALUES (gen_random_uuid()::text, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (datacenter_id, volid) DO UPDATE SET
                    filename     = EXCLUDED.filename,
                    content_type = EXCLUDED.content_type,
                    format       = EXCLUDED.format,
                    size_bytes   = EXCLUDED.size_bytes,
                    os_name      = EXCLUDED.os_name,
                    os_version   = EXCLUDED.os_version,
                    os_family    = EXCLUDED.os_family,
                    arch         = EXCLUDED.arch,
                    ctime        = EXCLUDED.ctime,
                    last_seen    = NOW()
                """,
                (
                    dc_id,
                    img["storage_name"],
                    img["volid"],
                    img["filename"],
                    img.get("content_type", "iso"),
                    img.get("format"),
                    img.get("size_bytes", 0),
                    img.get("os_name"),
                    img.get("os_version"),
                    img.get("os_family"),
                    img.get("arch"),
                    img.get("ctime"),
                ),
            )
        conn.commit()


def delete_stale_os_images(dc_id: str, seen_volids: list[str]) -> int:
    """Remove ISOs that no longer exist on Proxmox storage."""
    if not seen_volids:
        return 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM infra.os_images WHERE datacenter_id = %s AND volid != ALL(%s)",
                (dc_id, seen_volids),
            )
            deleted = cur.rowcount
        conn.commit()
    return deleted


def list_os_images(dc_id: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT * FROM infra.os_images
                WHERE datacenter_id = %s
                ORDER BY os_family NULLS LAST, os_name, os_version
                """,
                (dc_id,),
            )
            return [dict(r) for r in cur.fetchall()]
