"""
proxmox_sync.py — Background scheduler that continuously syncs all Proxmox
                  infrastructure data into the infra.* PostgreSQL tables.

Sync interval: 30 seconds (configurable via PROXMOX_SYNC_INTERVAL env var).

Data synced per datacenter:
  • Nodes       → infra.nodes
  • PCEs (VMs)  → infra.vms
  • Bridges     → infra.bridges
  • Storage     → infra.storage_pools
  • Ceph pools  → infra.ceph_pools (if Ceph is enabled)
"""
from __future__ import annotations

import logging
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from core.config import settings

logger = logging.getLogger(__name__)

_scheduler: Optional[AsyncIOScheduler] = None
SYNC_INTERVAL = getattr(settings, "proxmox_sync_interval", 30)

_BYTES_PER_GB = 1024 ** 3
_SKIP_IFACE_TYPES = {"loopback", "OVSBridge", "OVSBond", "OVSPort", "OVSIntPort"}


# ── Per-datacenter sync ────────────────────────────────────────────────────────

async def sync_datacenter(dc_id: str) -> None:
    """Full sync for one datacenter: nodes, VMs, bridges, storage, ceph."""
    from services.proxmox_store import get as dc_get, get_password
    from services.proxmox_client import create_client
    from services import infra_store

    try:
        dc = dc_get(dc_id)
        password = get_password(dc_id)
    except Exception as exc:
        logger.warning("Sync: cannot load datacenter %s — %s", dc_id, exc)
        return

    try:
        client = await create_client(
            dc.host, dc.username, password,
            port=dc.port, verify_ssl=dc.verify_ssl,
        )
    except Exception as exc:
        logger.warning("Sync: cannot connect to %s (%s) — %s", dc.name, dc.host, exc)
        infra_store.update_sync_status(dc_id, "unreachable")
        return

    logger.debug("Sync: starting for datacenter '%s'", dc.name)
    try:
        raw_nodes = await client.nodes() or []
        all_vmids: list[int] = []

        for n in raw_nodes:
            node_name = n.get("node", "unknown")

            # ── Node ──────────────────────────────────────────────────────────
            ip = await _get_node_ip(client, node_name)
            version_info = await _get_node_version(client, node_name)
            infra_store.upsert_node(dc_id, {
                "node_name":       node_name,
                "status":          n.get("status", "unknown"),
                "cpu_usage":       round(float(n.get("cpu", 0)) * 100, 2),
                "maxcpu":          int(n.get("maxcpu", 0)),
                "mem_used_bytes":  int(n.get("mem", 0)),
                "maxmem_bytes":    int(n.get("maxmem", 0)),
                "disk_used_bytes": int(n.get("disk", 0)),
                "maxdisk_bytes":   int(n.get("maxdisk", 0)),
                "uptime_seconds":  int(n.get("uptime", 0)),
                "ip_address":      ip,
                "pve_version":     version_info.get("version"),
                "kernel_version":  version_info.get("kernel_version"),
            })

            # ── PCEs (QEMU VMs) ───────────────────────────────────────────────
            try:
                qemu_list = await client.get(f"/nodes/{node_name}/qemu") or []
                for vm in qemu_list:
                    vmid = int(vm.get("vmid", 0))
                    ip_vm = await _get_vm_ip(client, node_name, vmid)
                    infra_store.upsert_vm(dc_id, {
                        "node_name":      node_name,
                        "vmid":           vmid,
                        "name":           vm.get("name", f"vm-{vmid}"),
                        "type":           "qemu",
                        "status":         vm.get("status", "unknown"),
                        "cpus":           int(vm.get("cpus", 0)),
                        "cpu_usage":      round(float(vm.get("cpu", 0)) * 100, 2),
                        "mem_used_bytes": int(vm.get("mem", 0)),
                        "maxmem_bytes":   int(vm.get("maxmem", 0)),
                        "maxdisk_bytes":  int(vm.get("maxdisk", 0)),
                        "disk_used_bytes": int(vm.get("disk", 0)),
                        "uptime_seconds": int(vm.get("uptime", 0)),
                        "ip_address":     ip_vm,
                        "os_type":        vm.get("ostype"),
                        "template":       bool(vm.get("template", 0)),
                        "tags":           vm.get("tags") or None,
                        "ha_state":       vm.get("hastate") or None,
                    })
                    all_vmids.append(vmid)
            except Exception as exc:
                logger.debug("Sync: QEMU list failed for %s: %s", node_name, exc)

            # ── PCEs (LXC containers) ─────────────────────────────────────────
            try:
                lxc_list = await client.get(f"/nodes/{node_name}/lxc") or []
                for ct in lxc_list:
                    vmid = int(ct.get("vmid", 0))
                    infra_store.upsert_vm(dc_id, {
                        "node_name":      node_name,
                        "vmid":           vmid,
                        "name":           ct.get("name", f"ct-{vmid}"),
                        "type":           "lxc",
                        "status":         ct.get("status", "unknown"),
                        "cpus":           int(ct.get("cpus", 0)),
                        "cpu_usage":      round(float(ct.get("cpu", 0)) * 100, 2),
                        "mem_used_bytes": int(ct.get("mem", 0)),
                        "maxmem_bytes":   int(ct.get("maxmem", 0)),
                        "maxdisk_bytes":  int(ct.get("maxdisk", 0)),
                        "disk_used_bytes": int(ct.get("disk", 0)),
                        "uptime_seconds": int(ct.get("uptime", 0)),
                        "ip_address":     None,
                        "os_type":        ct.get("ostype"),
                        "template":       bool(ct.get("template", 0)),
                        "tags":           ct.get("tags") or None,
                        "ha_state":       None,
                    })
                    all_vmids.append(vmid)
            except Exception as exc:
                logger.debug("Sync: LXC list failed for %s: %s", node_name, exc)

            # ── Bridges ───────────────────────────────────────────────────────
            try:
                ifaces = await client.get(f"/nodes/{node_name}/network") or []
                seen_ifaces: list[str] = []
                for iface in ifaces:
                    if iface.get("type") in _SKIP_IFACE_TYPES:
                        continue
                    iface_name = iface.get("iface", "")
                    seen_ifaces.append(iface_name)
                    cidr = iface.get("cidr")
                    address = iface.get("address")
                    netmask = iface.get("netmask")
                    if not cidr and address and netmask:
                        cidr = f"{address}/{netmask}"
                    infra_store.upsert_bridge(dc_id, {
                        "node_name":    node_name,
                        "iface":        iface_name,
                        "type":         iface.get("type", "bridge"),
                        "address":      cidr or address,
                        "gateway":      iface.get("gateway"),
                        "vlan_aware":   bool(iface.get("bridge_vlan_aware", 0)),
                        "bridge_ports": iface.get("bridge_ports"),
                        "autostart":    bool(iface.get("autostart", 0)),
                        "active":       bool(iface.get("active", 0)),
                        "comments":     iface.get("comments"),
                    })
                infra_store.delete_stale_bridges(dc_id, node_name, seen_ifaces)
            except Exception as exc:
                logger.debug("Sync: network list failed for %s: %s", node_name, exc)

            # ── Storage pools ─────────────────────────────────────────────────
            try:
                pools = await client.get(f"/nodes/{node_name}/storage") or []
                for pool in pools:
                    infra_store.upsert_storage_pool(dc_id, {
                        "storage_name": pool.get("storage", ""),
                        "type":         pool.get("type", ""),
                        "content":      pool.get("content"),
                        "total_bytes":  int(pool.get("total", 0)),
                        "used_bytes":   int(pool.get("used", 0)),
                        "avail_bytes":  int(pool.get("avail", 0)),
                        "enabled":      pool.get("enabled", 1) != 0,
                        "shared":       bool(pool.get("shared", 0)),
                        "nodes":        None,
                    })
            except Exception as exc:
                logger.debug("Sync: storage list failed for %s: %s", node_name, exc)

        # Remove VMs that no longer exist on this datacenter
        if all_vmids:
            infra_store.delete_stale_vms(dc_id, all_vmids)

        # ── Ceph pools (cluster-level) ─────────────────────────────────────────
        if raw_nodes:
            first_node = raw_nodes[0].get("node", "")
            try:
                ceph_pools = await client.get(f"/nodes/{first_node}/ceph/pools") or []
                for pool in ceph_pools:
                    infra_store.upsert_ceph_pool(dc_id, {
                        "pool_name":          pool.get("pool_name", pool.get("name", "")),
                        "pool_id":            pool.get("pool"),
                        "size":               int(pool.get("size", 3)),
                        "min_size":           int(pool.get("min_size", 2)),
                        "crush_rule":         pool.get("crush_rule"),
                        "pg_num":             pool.get("pg_num"),
                        "pg_autoscale_mode":  pool.get("pg_autoscale_mode"),
                        "total_bytes":        int(pool.get("bytes_used", 0)),
                        "used_bytes":         int(pool.get("bytes_used", 0)),
                        "percent_used":       float(pool.get("percent_used", 0.0)),
                    })
            except Exception:
                pass  # Ceph not available on all clusters

        # ── OS Images / ISOs (cluster-level, scan all storage with iso/vztmpl content) ──
        await _sync_os_images(client, dc_id, raw_nodes)

        infra_store.update_sync_status(dc_id, "connected")
        logger.info("Sync: datacenter '%s' completed", dc.name)

    except Exception as exc:
        logger.error("Sync: datacenter '%s' failed — %s", dc.name, exc, exc_info=True)
        infra_store.update_sync_status(dc_id, "unreachable")


async def _sync_os_images(client, dc_id: str, raw_nodes: list) -> None:
    """
    Scan every storage pool that holds iso/vztmpl content and upsert
    the OS image catalog into infra.os_images.
    Only metadata is stored — no ISO data is transferred.
    """
    from services import infra_store
    from services.os_image_parser import parse as parse_os
    from datetime import datetime, timezone

    if not raw_nodes:
        return

    # Use first online node to query cluster-wide storage
    node_name = raw_nodes[0].get("node", "")
    seen_volids: list[str] = []

    try:
        storage_list = await client.get(f"/nodes/{node_name}/storage") or []
    except Exception as exc:
        logger.debug("Sync OS images: storage list failed for %s: %s", node_name, exc)
        return

    for pool in storage_list:
        pool_content = pool.get("content", "")
        has_iso   = "iso"     in pool_content
        has_tmpl  = "vztmpl"  in pool_content
        if not (has_iso or has_tmpl):
            continue

        storage_name = pool.get("storage", "")
        for ct_filter in (["iso"] if has_iso else []) + (["vztmpl"] if has_tmpl else []):
            try:
                items = await client.get(
                    f"/nodes/{node_name}/storage/{storage_name}/content",
                    content=ct_filter,
                ) or []
            except Exception as exc:
                logger.debug("Sync OS images: content list failed %s/%s: %s", node_name, storage_name, exc)
                continue

            for item in items:
                volid    = item.get("volid", "")
                filename = volid.rsplit("/", 1)[-1] if "/" in volid else volid
                if not filename:
                    continue

                parsed = parse_os(filename)
                ctime_raw = item.get("ctime")
                ctime = datetime.fromtimestamp(ctime_raw, tz=timezone.utc) if ctime_raw else None

                infra_store.upsert_os_image(dc_id, {
                    "storage_name": storage_name,
                    "volid":        volid,
                    "filename":     filename,
                    "content_type": ct_filter,
                    "format":       item.get("format"),
                    "size_bytes":   int(item.get("size", 0)),
                    "os_name":      parsed["os_name"],
                    "os_version":   parsed["os_version"],
                    "os_family":    parsed["os_family"],
                    "arch":         parsed["arch"],
                    "ctime":        ctime,
                })
                seen_volids.append(volid)
                logger.debug("Sync OS: %s → %s %s", filename, parsed["os_name"], parsed["os_version"])

    if seen_volids:
        infra_store.delete_stale_os_images(dc_id, seen_volids)
        logger.info("Sync: OS images synced — %d images for datacenter %s", len(seen_volids), dc_id)


async def sync_all() -> None:
    """Sync all registered datacenters."""
    from services.proxmox_store import list_all
    datacenters = list_all()
    if not datacenters:
        return
    logger.debug("Sync: running for %d datacenter(s)", len(datacenters))
    import asyncio
    await asyncio.gather(*[sync_datacenter(dc.id) for dc in datacenters])


# ── Node helpers ───────────────────────────────────────────────────────────────

async def _get_node_ip(client, node: str):
    try:
        ifaces = await client.get(f"/nodes/{node}/network") or []
        bridges = [i for i in ifaces if i.get("type") == "bridge" and i.get("address")]
        ethers  = [i for i in ifaces if i.get("type") in ("eth", "ens", "ether") and i.get("address")]
        any_ip  = [i for i in ifaces if i.get("address")]
        candidates = bridges or ethers or any_ip
        return candidates[0]["address"] if candidates else None
    except Exception:
        return None


async def _get_node_version(client, node: str) -> dict:
    try:
        return await client.get(f"/nodes/{node}/version") or {}
    except Exception:
        return {}


async def _get_vm_ip(client, node: str, vmid: int):
    try:
        data = await client.get(f"/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces")
        interfaces = (data or {}).get("result", []) if isinstance(data, dict) else (data or [])
        for iface in interfaces:
            if (iface.get("name") or "").startswith("lo"):
                continue
            for addr in iface.get("ip-addresses", []):
                if addr.get("ip-address-type") == "ipv4":
                    ip = addr.get("ip-address", "")
                    if ip and not ip.startswith("127."):
                        return ip
    except Exception:
        pass
    return None


# ── Scheduler lifecycle ────────────────────────────────────────────────────────

def start_sync_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        return

    _scheduler = AsyncIOScheduler()
    _scheduler.add_job(
        sync_all,
        trigger=IntervalTrigger(seconds=SYNC_INTERVAL),
        id="proxmox_sync",
        name="Proxmox Infrastructure Sync",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    _scheduler.start()
    logger.info("Proxmox sync scheduler started — interval=%ds", SYNC_INTERVAL)


def stop_sync_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Proxmox sync scheduler stopped")
