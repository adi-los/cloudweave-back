"""
/api/proxmox — Proxmox datacenter registration, node management, and PCE (compute) endpoints.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from models.proxmox import (
    ClusterCreateRequest,
    ClusterJoinRequest,
    ClusterRemoveRequest,
    ProxmoxBridgeCreate,
    ProxmoxBridgeOut,
    ProxmoxBridgeUpdate,
    ProxmoxClusterSummary,
    ProxmoxDatacenterCreate,
    ProxmoxDatacenterOut,
    ProxmoxNodeOut,
    ProxmoxPCEOut,
)
import services.proxmox_store as store
import services.proxmox_service as service
import services.infra_store as infra_store

router = APIRouter(prefix="/proxmox", tags=["Proxmox"])


# ── Datacenter list + register ─────────────────────────────────────────────────

@router.get(
    "/datacenters",
    response_model=List[ProxmoxDatacenterOut],
    summary="List all registered Proxmox datacenters",
)
async def list_datacenters():
    return store.list_all()


@router.post(
    "/datacenters",
    response_model=ProxmoxDatacenterOut,
    status_code=status.HTTP_201_CREATED,
    summary="Register a Proxmox datacenter (tests connection first)",
)
async def create_datacenter(req: ProxmoxDatacenterCreate):
    # Test connection before persisting
    result = await service.test_connection(
        host=req.host,
        port=req.port,
        username=req.username,
        password=req.password,
        verify_ssl=req.verify_ssl,
    )
    if not result["ok"]:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Cannot connect to Proxmox at {req.host}:{req.port} — {result['error']}",
        )

    # Persist
    dc = store.create(req)

    # Update status/cluster info from the test result
    store.update_status(
        dc.id,
        status="connected",
        cluster_name=result.get("cluster_name"),
        node_count=result.get("node_count", 0),
    )

    return store.get(dc.id)


# ── Single datacenter ──────────────────────────────────────────────────────────

@router.get(
    "/datacenters/{dc_id}",
    response_model=ProxmoxDatacenterOut,
    summary="Get a single Proxmox datacenter by ID",
)
async def get_datacenter(dc_id: str):
    try:
        return store.get(dc_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Datacenter '{dc_id}' not found")


@router.delete(
    "/datacenters/{dc_id}",
    summary="Remove a Proxmox datacenter",
)
async def delete_datacenter(dc_id: str):
    deleted = store.delete(dc_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Datacenter '{dc_id}' not found")
    return {"ok": True, "message": f"Datacenter '{dc_id}' removed"}


# ── Nodes — served from DB (synced every 30s) ──────────────────────────────────

@router.get(
    "/datacenters/{dc_id}/nodes",
    summary="List nodes (from DB cache, synced every 30s)",
)
async def get_nodes(dc_id: str):
    _dc_or_404(dc_id)
    rows = infra_store.list_nodes(dc_id)
    # Map DB rows to API shape
    return [
        {
            "node":         r["node_name"],
            "status":       r["status"],
            "cpu_percent":  round(r["cpu_usage"], 1),
            "maxcpu":       r["maxcpu"],
            "mem_gb":       round(r["mem_used_bytes"] / 1024**3, 2),
            "maxmem_gb":    round(r["maxmem_bytes"] / 1024**3, 2),
            "disk_gb":      round(r["disk_used_bytes"] / 1024**3, 2),
            "maxdisk_gb":   round(r["maxdisk_bytes"] / 1024**3, 2),
            "uptime_hours": round(r["uptime_seconds"] / 3600, 1),
            "ip":           r["ip_address"],
            "last_seen":    r["last_seen"].isoformat() if r.get("last_seen") else None,
        }
        for r in rows
    ]


# ── PCEs — served from DB ──────────────────────────────────────────────────────

@router.get(
    "/datacenters/{dc_id}/pces",
    summary="List PCEs / VMs (from DB cache, synced every 30s)",
)
async def get_pces(
    dc_id: str,
    node: Optional[str] = Query(None, description="Filter to a specific node name"),
):
    dc = _dc_or_404(dc_id)
    rows = infra_store.list_vms(dc_id, node_name=node)

    # Fallback IPs from our IPAM/PCE records when Proxmox agent isn't running
    from psycopg2.extras import RealDictCursor
    from services.database import get_conn
    ipam_ips: dict = {}
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT vmid, ip_address FROM infra.pce_instances "
                    "WHERE datacenter_id = %s AND vmid IS NOT NULL AND ip_address IS NOT NULL",
                    (dc_id,),
                )
                ipam_ips = {r["vmid"]: r["ip_address"] for r in cur.fetchall()}
    except Exception:
        pass

    # Fetch bridge + VPC mapping from pce_instances and vpcs
    bridge_map: dict = {}   # vmid → bridge name
    vpc_map: dict = {}      # bridge name → vpc name
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT vmid, bridge FROM infra.pce_instances "
                    "WHERE datacenter_id = %s AND vmid IS NOT NULL AND bridge IS NOT NULL",
                    (dc_id,),
                )
                bridge_map = {r["vmid"]: r["bridge"] for r in cur.fetchall()}
                # Build bridge → VPC name mapping
                cur.execute(
                    "SELECT name, host_tap_name, bridge_domain_id "
                    "FROM infra.vpcs WHERE datacenter_id = %s",
                    (dc_id,),
                )
                for v in cur.fetchall():
                    # Map by VPC name directly (e.g. bridge "procia" → vpc "procia")
                    vpc_map[v["name"]] = v["name"]
                    # Map by br{bridge_domain_id} (e.g. "br11" → vpc "xks-1")
                    if v.get("bridge_domain_id"):
                        vpc_map[f"br{v['bridge_domain_id']}"] = v["name"]
    except Exception:
        pass

    return [
        {
            "vmid":            r["vmid"],
            "name":            r["name"],
            "node":            r["node_name"],
            "type":            r["type"],
            "status":          r["status"],
            "cpus":            r["cpus"],
            "cpu_percent":     round(r["cpu_usage"], 1),
            "mem_gb":          round(r["mem_used_bytes"] / 1024**3, 2),
            "maxmem_gb":       round(r["maxmem_bytes"] / 1024**3, 2),
            "disk_gb":         round(r["maxdisk_bytes"] / 1024**3, 2) if r["maxdisk_bytes"] else 0,
            "maxdisk_gb":      round(r["maxdisk_bytes"] / 1024**3, 2),
            "uptime_hours":    round(r["uptime_seconds"] / 3600, 1),
            "ip":              r["ip_address"] or ipam_ips.get(r["vmid"]),
            "ip_source":       "agent" if r["ip_address"] else ("ipam" if ipam_ips.get(r["vmid"]) else None),
            "os_type":         r["os_type"],
            "tags":            r["tags"],
            "template":        r["template"],
            "datacenter_id":   dc_id,
            "datacenter_name": dc.name,
            "bridge":          bridge_map.get(r["vmid"]),
            "vpc_name":        vpc_map.get(bridge_map.get(r["vmid"], ""), bridge_map.get(r["vmid"])),
            "last_seen":       r["last_seen"].isoformat() if r.get("last_seen") else None,
        }
        for r in rows
    ]


# ── Cluster summary — from DB ──────────────────────────────────────────────────

@router.get(
    "/datacenters/{dc_id}/status",
    response_model=ProxmoxClusterSummary,
    summary="Cluster summary from DB cache",
)
async def get_cluster_summary(dc_id: str):
    dc = _dc_or_404(dc_id)
    summary = infra_store.get_sync_summary(dc_id)
    return ProxmoxClusterSummary(
        cluster_name=summary.get("cluster_name") or dc.cluster_name,
        node_count=summary["node_count"],
        online_nodes=summary["online_nodes"],
        total_pces=summary["total_vms"],
        running_pces=summary["running_vms"],
        status=summary["status"],
    )


# ── Refresh / re-probe ─────────────────────────────────────────────────────────

@router.post(
    "/datacenters/{dc_id}/refresh",
    response_model=ProxmoxDatacenterOut,
    summary="Re-test connection and update datacenter status",
)
async def refresh_datacenter(dc_id: str):
    try:
        dc = store.get(dc_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Datacenter '{dc_id}' not found")

    password = store.get_password(dc_id)
    result = await service.test_connection(
        host=dc.host,
        port=dc.port,
        username=dc.username,
        password=password,
        verify_ssl=dc.verify_ssl,
    )

    new_status = "connected" if result["ok"] else "unreachable"
    store.update_status(
        dc_id,
        status=new_status,
        cluster_name=result.get("cluster_name"),
        node_count=result.get("node_count", 0),
    )

    updated = store.get(dc_id)
    if not result["ok"]:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Proxmox unreachable: {result['error']}",
        )
    return updated


# ── PCN — Bridge / Interface management ───────────────────────────────────────

def _dc_or_404(dc_id: str):
    try:
        return store.get(dc_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Datacenter '{dc_id}' not found")


def _proxmox_503(dc, exc):
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=f"Failed to reach Proxmox at {dc.host}:{dc.port} — {exc}",
    )


@router.get(
    "/datacenters/{dc_id}/bridges",
    summary="List all network interfaces / bridges (from DB cache)",
)
async def list_bridges(
    dc_id: str,
    node: Optional[str] = Query(None, description="Filter to a specific node"),
):
    _dc_or_404(dc_id)
    rows = infra_store.list_bridges(dc_id, node_name=node)
    return [_bridge_row_to_out(r, dc_id) for r in rows]


@router.get(
    "/datacenters/{dc_id}/bridges/{node}/{iface}",
    summary="Get details of one bridge/interface (from DB cache)",
)
async def get_bridge_route(dc_id: str, node: str, iface: str):
    _dc_or_404(dc_id)
    row = infra_store.get_bridge(dc_id, node, iface)
    if not row:
        raise HTTPException(status_code=404, detail=f"Interface '{iface}' not found on node '{node}'")
    return _bridge_row_to_out(row, dc_id)


def _bridge_row_to_out(r: dict, dc_id: str) -> dict:
    addr = r.get("address") or ""
    cidr = addr if "/" in addr else None
    bare = addr.split("/")[0] if "/" in addr else addr or None
    return {
        "node":          r["node_name"],
        "iface":         r["iface"],
        "type":          r["type"],
        "active":        r["active"],
        "autostart":     r["autostart"],
        "cidr":          cidr or addr or None,
        "address":       bare,
        "netmask":       addr.split("/")[1] if "/" in addr else None,
        "gateway":       r.get("gateway"),
        "bridge_ports":  r.get("bridge_ports"),
        "vlan_aware":    r["vlan_aware"],
        "comments":      r.get("comments"),
        "datacenter_id": dc_id,
        "last_seen":     r["last_seen"].isoformat() if r.get("last_seen") else None,
    }


@router.post(
    "/datacenters/{dc_id}/bridges",
    summary="Create a new bridge/interface on a Proxmox node",
)
async def create_bridge(dc_id: str, payload: ProxmoxBridgeCreate):
    dc = _dc_or_404(dc_id)
    try:
        password = store.get_password(dc_id)
        result = await service.create_bridge(dc, password, payload)
        _trigger_sync(dc_id)
        return result
    except Exception as exc:
        _proxmox_503(dc, exc)


@router.put(
    "/datacenters/{dc_id}/bridges/{node}/{iface}",
    summary="Update an existing bridge/interface",
)
async def update_bridge(dc_id: str, node: str, iface: str, payload: ProxmoxBridgeUpdate):
    dc = _dc_or_404(dc_id)
    try:
        password = store.get_password(dc_id)
        result = await service.update_bridge(dc, password, node, iface, payload)
        _trigger_sync(dc_id)
        return result
    except Exception as exc:
        _proxmox_503(dc, exc)


@router.delete(
    "/datacenters/{dc_id}/bridges/{node}/{iface}",
    summary="Delete a bridge/interface from a Proxmox node",
)
async def delete_bridge(
    dc_id: str,
    node: str,
    iface: str,
    apply: bool = Query(True, description="Apply network config after deletion"),
):
    dc = _dc_or_404(dc_id)
    try:
        password = store.get_password(dc_id)
        result = await service.delete_bridge(dc, password, node, iface, apply=apply)
        _trigger_sync(dc_id)
        return result
    except Exception as exc:
        _proxmox_503(dc, exc)


@router.post(
    "/datacenters/{dc_id}/bridges/{node}/apply",
    summary="Apply pending network configuration on a node",
)
async def apply_network(dc_id: str, node: str):
    dc = _dc_or_404(dc_id)
    try:
        password = store.get_password(dc_id)
        result = await service.apply_network(dc, password, node)
        _trigger_sync(dc_id)
        return result
    except Exception as exc:
        _proxmox_503(dc, exc)


@router.post(
    "/datacenters/{dc_id}/bridges/{node}/revert",
    summary="Revert pending network configuration on a node",
)
async def revert_network(dc_id: str, node: str):
    dc = _dc_or_404(dc_id)
    try:
        password = store.get_password(dc_id)
        result = await service.revert_network(dc, password, node)
        _trigger_sync(dc_id)
        return result
    except Exception as exc:
        _proxmox_503(dc, exc)


# ── Storage pools — from DB ────────────────────────────────────────────────────

@router.get(
    "/datacenters/{dc_id}/storage",
    summary="List storage pools (from DB cache)",
)
async def list_storage(dc_id: str):
    _dc_or_404(dc_id)
    return infra_store.list_storage_pools(dc_id)


# ── Ceph pools — from DB ───────────────────────────────────────────────────────

@router.get(
    "/datacenters/{dc_id}/ceph/pools",
    summary="List Ceph pools (from DB cache)",
)
async def list_ceph_pools(dc_id: str):
    _dc_or_404(dc_id)
    return infra_store.list_ceph_pools(dc_id)


# ── Manual sync trigger ────────────────────────────────────────────────────────

@router.post(
    "/datacenters/{dc_id}/sync",
    summary="Trigger an immediate sync for this datacenter",
)
async def trigger_sync(dc_id: str):
    _dc_or_404(dc_id)
    from services.proxmox_sync import sync_datacenter
    import asyncio
    asyncio.ensure_future(sync_datacenter(dc_id))
    return {"ok": True, "message": "Sync triggered"}


def _trigger_sync(dc_id: str) -> None:
    """Fire-and-forget sync after a write operation."""
    import asyncio
    from services.proxmox_sync import sync_datacenter
    asyncio.ensure_future(sync_datacenter(dc_id))


# ── Cluster management ─────────────────────────────────────────────────────────

import services.proxmox_cluster_service as cluster_svc


@router.post(
    "/datacenters/{dc_id}/cluster/create",
    summary="Create a new Proxmox cluster on a standalone node",
)
async def cluster_create(dc_id: str, req: ClusterCreateRequest):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    try:
        result = await cluster_svc.create_cluster(
            host=dc.host,
            password=password,
            cluster_name=req.cluster_name,
            link0=req.link0,
            link1=req.link1,
        )
        # Refresh datacenter info after cluster creation
        store.update_status(dc_id, status="connected",
                            cluster_name=result["cluster"].get("name"),
                            node_count=result["cluster"].get("nodes", 1))
        _trigger_sync(dc_id)
        return result
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


@router.post(
    "/datacenters/{dc_id}/cluster/join",
    summary="Join a standalone Proxmox node to the existing cluster",
)
async def cluster_join(dc_id: str, req: ClusterJoinRequest):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    try:
        result = await cluster_svc.join_node(
            cluster_ip=dc.host,
            cluster_password=password,
            new_node_ip=req.new_node_ip,
            new_node_password=req.new_node_password,
            link0=req.link0,
            link1=req.link1,
        )
        # Update node count after join
        node_count = result["cluster"].get("nodes", dc.node_count)
        store.update_status(dc_id, status="connected",
                            cluster_name=result["cluster"].get("name"),
                            node_count=node_count)
        _trigger_sync(dc_id)
        return result
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


@router.delete(
    "/datacenters/{dc_id}/cluster/nodes/{node_name}",
    summary="Remove an offline node from the cluster",
)
async def cluster_remove_node(dc_id: str, node_name: str):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    try:
        result = await cluster_svc.remove_node(
            cluster_ip=dc.host,
            cluster_password=password,
            node_name=node_name,
        )
        _trigger_sync(dc_id)
        return result
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


@router.get(
    "/datacenters/{dc_id}/cluster/status",
    summary="Get live Proxmox cluster topology status",
)
async def cluster_topology(dc_id: str):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    try:
        return await cluster_svc.get_cluster_status(dc.host, password)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


# ── OS Images / ISO catalog ────────────────────────────────────────────────────

@router.get(
    "/datacenters/{dc_id}/os-images",
    summary="List OS images/ISOs from DB catalog (auto-synced)",
)
async def list_os_images(dc_id: str):
    _dc_or_404(dc_id)
    return infra_store.list_os_images(dc_id)


class StorageConfigUpdate(BaseModel):
    default_vm_storage:  Optional[str] = None
    default_iso_storage: Optional[str] = None
    template_vmid:       Optional[int] = None   # cloud-init template VMID (e.g. 9000)


@router.get(
    "/datacenters/{dc_id}/storage-config",
    summary="Get configured storage pools and template VMID for this datacenter",
)
async def get_storage_config(dc_id: str):
    dc = _dc_or_404(dc_id)
    pools = infra_store.list_storage_pools(dc_id)
    img_pools  = [p for p in pools if p.get("content") and "images"  in p["content"]]
    iso_pools  = [p for p in pools if p.get("content") and "iso"     in p["content"]]
    return {
        "default_vm_storage":  dc.default_vm_storage,
        "default_iso_storage": dc.default_iso_storage,
        "template_vmid":       dc.template_vmid or 9000,
        "available_vm_pools":  img_pools,
        "available_iso_pools": iso_pools,
    }


@router.put(
    "/datacenters/{dc_id}/storage-config",
    summary="Set the preferred VM/ISO storage pools and cloud-init template VMID",
)
async def set_storage_config(dc_id: str, body: StorageConfigUpdate):
    _dc_or_404(dc_id)
    updated = store.update_storage_config(
        dc_id,
        default_vm_storage=body.default_vm_storage,
        default_iso_storage=body.default_iso_storage,
        template_vmid=body.template_vmid,
    )
    return {
        "ok": True,
        "default_vm_storage":  updated.default_vm_storage,
        "default_iso_storage": updated.default_iso_storage,
        "template_vmid":       updated.template_vmid or 9000,
    }


@router.post(
    "/datacenters/{dc_id}/os-images/sync",
    summary="Force immediate re-sync of OS images from Proxmox storage",
)
async def resync_os_images(dc_id: str):
    """Re-fetches ISO/image catalog from all storage pools on this datacenter.
    Useful after a Ceph cluster change where stored volids may be stale."""
    _dc_or_404(dc_id)
    import asyncio
    from services.proxmox_sync import sync_datacenter
    asyncio.ensure_future(sync_datacenter(dc_id))
    return {"ok": True, "message": "OS image re-sync started in background"}


# ── VM power actions ────────────────────────────────────────────────────────────

class VMActionRequest(BaseModel):
    action: str   # start | stop | shutdown | reboot | reset
    node: str


@router.post(
    "/datacenters/{dc_id}/vms/{vmid}/action",
    summary="Send a power action to a VM (start / stop / shutdown / reboot / reset)",
)
async def vm_action(dc_id: str, vmid: int, req: VMActionRequest):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    from services.proxmox_client import create_client
    from services import pce_provisioner as prov

    try:
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
    except Exception as exc:
        raise _proxmox_503(dc, exc)

    action_map = {
        "start":    prov.start_vm,
        "stop":     prov.stop_vm,
        "shutdown": prov.shutdown_vm,
        "reboot":   prov.reboot_vm,
        "reset":    prov.reset_vm,
    }
    fn = action_map.get(req.action)
    if not fn:
        raise HTTPException(400, f"Unknown action '{req.action}'")

    try:
        await fn(client, req.node, vmid)
    except Exception as exc:
        raise HTTPException(503, str(exc))

    return {"ok": True, "action": req.action, "vmid": vmid}


@router.delete(
    "/datacenters/{dc_id}/vms/{vmid}",
    summary="Delete a VM from Proxmox (purge_disks=true destroys disk images too)",
)
async def delete_vm(
    dc_id: str,
    vmid: int,
    node: str = Query(..., description="Proxmox node name"),
    purge_disks: bool = Query(True, description="Also destroy disk images"),
):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    from services.proxmox_client import create_client
    from services import pce_provisioner as prov

    try:
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
    except Exception as exc:
        raise _proxmox_503(dc, exc)

    try:
        await prov.destroy_vm(client, node, vmid, purge_disks=purge_disks)
    except Exception as exc:
        raise HTTPException(503, str(exc))

    # If this VM is in our pce_instances table, mark it deleted
    try:
        from services.database import get_conn
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE infra.pce_instances SET status='deleted', deleted_at=NOW() "
                    "WHERE datacenter_id=%s AND vmid=%s AND status != 'deleted'",
                    (dc_id, vmid),
                )
            conn.commit()
    except Exception:
        pass

    return {"ok": True, "vmid": vmid, "purge_disks": purge_disks}


# ── VM hardware config (disks, CPU, RAM) ───────────────────────────────────────

_DISK_PREFIXES = ("scsi", "virtio", "sata", "ide")


def _parse_disks(config: dict) -> list:
    """Extract disk entries from a raw Proxmox VM config dict."""
    disks = []
    for key, val in config.items():
        if not isinstance(val, str):
            continue
        for prefix in _DISK_PREFIXES:
            if key.startswith(prefix) and key[len(prefix):].isdigit():
                parts = val.split(",")
                # Skip CD-ROM drives
                if any("media=cdrom" in p for p in parts):
                    break
                size = next((p.split("=")[1] for p in parts if p.startswith("size=")), None)
                fmt  = next((p.split("=")[1] for p in parts if p.startswith("format=")), "raw")
                storage_vol = parts[0]
                storage = storage_vol.split(":")[0] if ":" in storage_vol else storage_vol
                disks.append({
                    "key":         key,
                    "storage":     storage,
                    "storage_vol": storage_vol,
                    "size":        size,
                    "format":      fmt,
                })
                break
    disks.sort(key=lambda d: d["key"])
    return disks


def _next_free_scsi(config: dict) -> str:
    for i in range(30):
        if f"scsi{i}" not in config:
            return f"scsi{i}"
    return "scsi30"


def _build_disk_str_simple(size_gb: int, storage: str, storage_type: str = "dir") -> str:
    if storage_type in ("rbd", "cephfs"):
        return f"{storage}:{size_gb},format=raw"
    return f"{storage}:{size_gb},format=qcow2,cache=writeback"


@router.get(
    "/datacenters/{dc_id}/vms/{vmid}/config",
    summary="Get VM hardware config (CPU, RAM, disks)",
)
async def get_vm_config(
    dc_id: str,
    vmid: int,
    node: str = Query(...),
):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    from services.proxmox_client import create_client

    try:
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
        raw = await client.get(f"/nodes/{node}/qemu/{vmid}/config")
    except Exception as exc:
        raise HTTPException(503, str(exc))

    return {
        "cores":    raw.get("cores", 1),
        "sockets":  raw.get("sockets", 1),
        "memory":   raw.get("memory", 512),   # MB
        "cpu":      raw.get("cpu", "host"),
        "disks":    _parse_disks(raw),
        "raw":      raw,
    }


class VMConfigUpdate(BaseModel):
    cores:   Optional[int] = None   # vCPU count
    memory:  Optional[int] = None   # MB


@router.put(
    "/datacenters/{dc_id}/vms/{vmid}/config",
    summary="Update VM CPU / RAM (applies immediately; running VMs may need reboot)",
)
async def update_vm_config(
    dc_id: str,
    vmid: int,
    node: str = Query(...),
    body: VMConfigUpdate = ...,
):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    from services.proxmox_client import create_client

    payload = {}
    if body.cores  is not None: payload["cores"]  = body.cores
    if body.memory is not None: payload["memory"] = body.memory
    if not payload:
        raise HTTPException(400, "Nothing to update")

    try:
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
        await client.put(f"/nodes/{node}/qemu/{vmid}/config", **payload)
    except Exception as exc:
        raise HTTPException(503, str(exc))

    # Sync our DB record if present
    try:
        from services.database import get_conn
        sets, vals = [], []
        if body.cores  is not None: sets.append("cpu_cores = %s");  vals.append(body.cores)
        if body.memory is not None: sets.append("memory_mb = %s");  vals.append(body.memory)
        if sets:
            vals += [dc_id, vmid]
            with get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE infra.pce_instances SET {', '.join(sets)} "
                        "WHERE datacenter_id=%s AND vmid=%s",
                        vals,
                    )
                conn.commit()
    except Exception:
        pass

    return {"ok": True, "vmid": vmid, **payload}


class DiskResize(BaseModel):
    disk:    str          # e.g. "scsi0"
    size_gb: int = Field(..., ge=1, description="GB to ADD on top of current size")


@router.put(
    "/datacenters/{dc_id}/vms/{vmid}/resize",
    summary="Resize (grow) an existing VM disk",
)
async def resize_vm_disk(
    dc_id: str,
    vmid: int,
    node: str = Query(...),
    body: DiskResize = ...,
):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    from services.proxmox_client import create_client

    try:
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
        await client.put(
            f"/nodes/{node}/qemu/{vmid}/resize",
            disk=body.disk,
            size=f"+{body.size_gb}G",
        )
    except Exception as exc:
        raise HTTPException(503, str(exc))

    return {"ok": True, "disk": body.disk, "added_gb": body.size_gb}


class DiskAdd(BaseModel):
    size_gb:  int  = Field(..., ge=1)
    storage:  str


@router.post(
    "/datacenters/{dc_id}/vms/{vmid}/disk",
    status_code=201,
    summary="Attach a new disk to an existing VM",
)
async def add_vm_disk(
    dc_id: str,
    vmid: int,
    node: str = Query(...),
    body: DiskAdd = ...,
):
    dc = _dc_or_404(dc_id)
    password = store.get_password(dc_id)
    from services.proxmox_client import create_client

    try:
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
        raw = await client.get(f"/nodes/{node}/qemu/{vmid}/config")
    except Exception as exc:
        raise HTTPException(503, str(exc))

    disk_key = _next_free_scsi(raw)

    # Validate storage supports images; determine format
    pools = infra_store.list_storage_pools(dc_id)
    pool_map = {p["storage_name"]: p for p in pools}
    from core.config import settings as _cfg
    chosen = _cfg.vm_storage_pool.strip() or body.storage
    pool = pool_map.get(chosen)
    if pool and "images" not in (pool.get("content") or ""):
        # Auto-correct to first RBD/images pool
        fallback = next(
            (p for p in pools if "images" in (p.get("content") or "") and p["type"] == "rbd"),
            next((p for p in pools if "images" in (p.get("content") or "")), None),
        )
        if not fallback:
            raise HTTPException(400, f"Storage '{chosen}' does not support VM images and no fallback found")
        chosen = fallback["storage_name"]
        pool = fallback
    storage_type = pool["type"] if pool else "dir"

    disk_str = _build_disk_str_simple(body.size_gb, chosen, storage_type)

    try:
        await client.put(f"/nodes/{node}/qemu/{vmid}/config", **{disk_key: disk_str})
    except Exception as exc:
        raise HTTPException(503, str(exc))

    return {"ok": True, "disk": disk_key, "size_gb": body.size_gb, "storage": chosen}
