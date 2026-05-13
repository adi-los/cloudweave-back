"""
XKS orchestration service.

Full flow:
  1. Validate inputs (datacenter, subnet, IPs)
  2. Reserve IPs from IPAM
  3. Create cluster DB record (status=provisioning)
  4. Fire-and-forget: talos_bootstrap.provision(...)
  5. On success → status=running, store kubeconfig
  6. On failure → status=failed, release IPs
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from psycopg2.extras import RealDictCursor

from services.database import get_conn
from app.ipam import service as ipam
from services import proxmox_store
from services.infra_store import list_storage_pools
from app.xks import talos_bootstrap

logger = logging.getLogger(__name__)


# ── CRUD ───────────────────────────────────────────────────────────────────────

def _now():
    return datetime.now(timezone.utc)


def create_cluster_record(
    name: str,
    datacenter_id: str,
    node_name: str,
    subnet_id: Optional[str],
    mgmt_ip: Optional[str],
    mgmt_ip_id: Optional[str],
    master_ip: Optional[str],
    master_ip_id: Optional[str],
    worker_count: int,
    bridge: str,
    talos_version: str,
    k8s_version: str,
    created_by: Optional[str],
) -> dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO infra.xks_clusters
                    (name, datacenter_id, node_name, subnet_id,
                     mgmt_ip, mgmt_ip_id, master_ip, master_ip_id,
                     worker_count, bridge, talos_version, k8s_version,
                     status, created_by, updated_at)
                VALUES (%s,%s,%s,%s, %s,%s,%s,%s, %s,%s,%s,%s,
                        'provisioning',%s,NOW())
                RETURNING *
                """,
                (name, datacenter_id, node_name, subnet_id,
                 mgmt_ip, mgmt_ip_id, master_ip, master_ip_id,
                 worker_count, bridge, talos_version, k8s_version,
                 created_by),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def update_cluster(cluster_id: str, **fields) -> dict:
    if not fields:
        return get_cluster(cluster_id)
    set_clauses = ", ".join(f"{k} = %({k})s" for k in fields)
    fields["id"] = cluster_id
    fields["updated_at"] = _now()
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"UPDATE infra.xks_clusters SET {set_clauses}, updated_at = %(updated_at)s "
                f"WHERE id = %(id)s RETURNING *",
                fields,
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else {}


def get_cluster(cluster_id: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM infra.xks_clusters WHERE id = %s",
                (cluster_id,),
            )
            row = cur.fetchone()
    return dict(row) if row else None


def list_clusters() -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM infra.xks_clusters WHERE status != 'deleted' "
                "ORDER BY created_at DESC"
            )
            return [dict(r) for r in cur.fetchall()]


def create_node_record(
    cluster_id: str,
    role: str,
    ip_address: Optional[str],
    ip_id: Optional[str],
    vmid: Optional[int] = None,
) -> dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO infra.xks_nodes
                    (cluster_id, role, ip_address, ip_id, vmid, status)
                VALUES (%s, %s, %s, %s, %s, 'provisioning')
                RETURNING *
                """,
                (cluster_id, role, ip_address, ip_id, vmid),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def list_cluster_nodes(cluster_id: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM infra.xks_nodes WHERE cluster_id = %s ORDER BY created_at",
                (cluster_id,),
            )
            return [dict(r) for r in cur.fetchall()]


def update_node(node_id: str, **fields) -> None:
    if not fields:
        return
    set_clauses = ", ".join(f"{k} = %({k})s" for k in fields)
    fields["id"] = node_id
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE infra.xks_nodes SET {set_clauses} WHERE id = %(id)s",
                fields,
            )
        conn.commit()


# ── Provisioning orchestration ─────────────────────────────────────────────────

async def create_cluster(req, created_by: Optional[str] = None) -> dict:
    """
    Validate → reserve IPs → create DB record → kick off background provisioning.
    Returns cluster record immediately with status=provisioning.
    """
    # Validate datacenter
    dc = proxmox_store.get(req.datacenter_id)

    # Resolve subnet info (gateway + prefix length)
    subnet = ipam.get_subnet(req.subnet_id)
    if not subnet:
        raise ValueError(f"Subnet '{req.subnet_id}' not found")
    gateway = subnet.get("gateway") or ""
    cidr = subnet.get("cidr") or "0.0.0.0/24"
    prefix_len = int(cidr.split("/")[1]) if "/" in cidr else 24

    # Reserve mgmt IP
    mgmt_reserved = ipam.reserve_ip(req.mgmt_ip_id, "pending")
    mgmt_ip = mgmt_reserved["ip"]

    # Reserve master IP
    master_reserved = ipam.reserve_ip(req.master_ip_id, "pending")
    master_ip = master_reserved["ip"]

    # Reserve worker IPs — use provided IDs or auto-allocate
    worker_ip_ids = list(req.worker_ip_ids)
    while len(worker_ip_ids) < req.worker_count:
        auto = ipam.reserve_next_available(req.subnet_id, "pending")
        worker_ip_ids.append(auto["id"])
    # Resolve IPs from IDs
    worker_ips = [ipam.get_ip(wid)["ip"] for wid in worker_ip_ids[:req.worker_count]]

    # Resolve storage
    storage_pools = list_storage_pools(req.datacenter_id)
    storage = (
        dc.default_vm_storage
        or next(
            (p["storage_name"] for p in storage_pools
             if "images" in (p.get("content") or "") and p["type"] == "rbd"),
            None,
        )
        or next(
            (p["storage_name"] for p in storage_pools
             if "images" in (p.get("content") or "")),
            "ceph-vm",
        )
    )

    # Create cluster record
    cluster = create_cluster_record(
        name=req.name,
        datacenter_id=req.datacenter_id,
        node_name=req.node_name,
        subnet_id=req.subnet_id,
        mgmt_ip=mgmt_ip,
        mgmt_ip_id=req.mgmt_ip_id,
        master_ip=master_ip,
        master_ip_id=req.master_ip_id,
        worker_count=req.worker_count,
        bridge=req.bridge,
        talos_version=req.talos_version,
        k8s_version=req.k8s_version,
        created_by=created_by,
    )
    cluster_id = cluster["id"]

    # Update IPs with real cluster ID
    for ip_id in [req.mgmt_ip_id, req.master_ip_id] + worker_ip_ids[:req.worker_count]:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ipam.ip_addresses SET instance_id = %s WHERE id = %s",
                    (cluster_id, ip_id),
                )
            conn.commit()

    # Create node records
    create_node_record(cluster_id, "mgmt", mgmt_ip, req.mgmt_ip_id)
    create_node_record(cluster_id, "master", master_ip, req.master_ip_id)
    for i, (wip, wid) in enumerate(zip(worker_ips, worker_ip_ids)):
        create_node_record(cluster_id, f"worker-{i + 1}", wip, wid)

    # Fire-and-forget provisioning
    asyncio.ensure_future(
        _provision(
            cluster_id=cluster_id,
            cluster_name=req.name,
            datacenter_id=req.datacenter_id,
            node_name=req.node_name,
            bridge=req.bridge,
            mgmt_ip=mgmt_ip,
            mgmt_ip_id=req.mgmt_ip_id,
            master_ip=master_ip,
            master_ip_id=req.master_ip_id,
            worker_ips=worker_ips,
            worker_ip_ids=worker_ip_ids[:req.worker_count],
            prefix_len=prefix_len,
            gateway=gateway,
            ssh_public_key=req.ssh_public_key,
            master_cpu=req.master_cpu,
            master_memory_mb=req.master_memory_mb,
            master_disk_gb=req.master_disk_gb,
            worker_cpu=req.worker_cpu,
            worker_memory_mb=req.worker_memory_mb,
            worker_disk_gb=req.worker_disk_gb,
            mgmt_memory_mb=req.mgmt_memory_mb,
            mgmt_disk_gb=req.mgmt_disk_gb,
            storage=storage,
            talos_version=req.talos_version,
            k8s_version=req.k8s_version,
        )
    )

    return get_cluster(cluster_id)


async def _provision(
    cluster_id: str,
    cluster_name: str,
    datacenter_id: str,
    node_name: str,
    bridge: str,
    mgmt_ip: str,
    mgmt_ip_id: str,
    master_ip: str,
    master_ip_id: str,
    worker_ips: list[str],
    worker_ip_ids: list[str],
    prefix_len: int,
    gateway: str,
    ssh_public_key: str,
    master_cpu: int,
    master_memory_mb: int,
    master_disk_gb: int,
    worker_cpu: int,
    worker_memory_mb: int,
    worker_disk_gb: int,
    mgmt_memory_mb: int,
    mgmt_disk_gb: int,
    storage: str,
    talos_version: str,
    k8s_version: str,
) -> None:
    update_cluster(cluster_id, status="creating")

    async def on_progress(msg: str):
        logger.info("[XKS %s] %s", cluster_id, msg)
        update_cluster(cluster_id, progress_message=msg)

    try:
        kubeconfig_b64, talosconfig_b64, worker_template_b64 = await talos_bootstrap.provision(
            cluster_id=cluster_id,
            cluster_name=cluster_name,
            datacenter_id=datacenter_id,
            node_name=node_name,
            bridge=bridge,
            mgmt_ip=mgmt_ip,
            master_ip=master_ip,
            worker_ips=worker_ips,
            prefix_len=prefix_len,
            gateway=gateway,
            ssh_public_key=ssh_public_key,
            master_cpu=master_cpu,
            master_memory_mb=master_memory_mb,
            master_disk_gb=master_disk_gb,
            worker_cpu=worker_cpu,
            worker_memory_mb=worker_memory_mb,
            worker_disk_gb=worker_disk_gb,
            mgmt_memory_mb=mgmt_memory_mb,
            mgmt_disk_gb=mgmt_disk_gb,
            storage=storage,
            talos_version=talos_version,
            k8s_version=k8s_version,
            on_progress=on_progress,
        )

        update_cluster(
            cluster_id,
            status="running",
            kubeconfig=kubeconfig_b64,
            talosconfig=talosconfig_b64,
            worker_template=worker_template_b64,
            started_at=_now(),
            progress_message="Cluster is running",
        )
        # Allocate all reserved IPs
        for ip_id in [mgmt_ip_id, master_ip_id] + worker_ip_ids:
            try:
                ipam.allocate_ip(ip_id, cluster_id)
            except Exception:
                pass
        logger.info("XKS cluster %s (%s) is running", cluster_name, cluster_id)

    except Exception as exc:
        logger.error("XKS provisioning failed for %s: %s", cluster_id, exc, exc_info=True)
        update_cluster(cluster_id, status="failed", error_message=str(exc))
        for ip_id in [mgmt_ip_id, master_ip_id] + worker_ip_ids:
            try:
                ipam.release_ip(ip_id)
            except Exception as e:
                logger.warning("IP rollback failed: %s", e)


async def add_worker(
    cluster_id: str,
    subnet_id: str,
    ip_id: str,
    node_name: Optional[str] = None,
    cpu: int = 2,
    memory_mb: int = 4096,
    disk_gb: int = 32,
) -> dict:
    """
    Add a new worker node to an existing running cluster.
    Provisions the VM, waits for Talos API, updates node count.
    Returns the new xks_nodes record immediately (status=provisioning).
    """
    cluster = get_cluster(cluster_id)
    if not cluster:
        raise ValueError(f"Cluster '{cluster_id}' not found")
    if cluster["status"] not in ("running", "degraded"):
        raise ValueError(f"Cluster must be running to add a worker (current: {cluster['status']})")
    if not cluster.get("worker_template"):
        raise ValueError(
            "No worker template stored for this cluster. "
            "This cluster was provisioned before worker-add was supported."
        )

    # Resolve subnet info
    subnet = ipam.get_subnet(subnet_id)
    if not subnet:
        raise ValueError(f"Subnet '{subnet_id}' not found")
    gateway = subnet.get("gateway") or ""
    cidr = subnet.get("cidr") or "0.0.0.0/24"
    prefix_len = int(cidr.split("/")[1]) if "/" in cidr else 24

    # Reserve IP
    reserved = ipam.reserve_ip(ip_id, cluster_id)
    worker_ip = reserved["ip"]

    # Determine worker index (next after existing workers)
    existing_nodes = list_cluster_nodes(cluster_id)
    worker_nodes = [n for n in existing_nodes if n["role"].startswith("worker")]
    worker_index = len(worker_nodes) + 1

    # Resolve storage
    from services.infra_store import list_storage_pools
    storage_pools = list_storage_pools(cluster["datacenter_id"])
    dc = proxmox_store.get(cluster["datacenter_id"])
    storage = (
        dc.default_vm_storage
        or next((p["storage_name"] for p in storage_pools
                 if "images" in (p.get("content") or "") and p["type"] == "rbd"), None)
        or "ceph-vm"
    )

    # Create node record immediately so UI can show it
    node_rec = create_node_record(cluster_id, f"worker-{worker_index}", worker_ip, ip_id)

    # Update IP with cluster ID
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ipam.ip_addresses SET instance_id = %s WHERE id = %s",
                (cluster_id, ip_id),
            )
        conn.commit()

    # Fire-and-forget provisioning
    asyncio.ensure_future(
        _provision_worker(
            cluster_id=cluster_id,
            node_id=node_rec["id"],
            worker_index=worker_index,
            worker_ip=worker_ip,
            ip_id=ip_id,
            prefix_len=prefix_len,
            gateway=gateway,
            cpu=cpu,
            memory_mb=memory_mb,
            disk_gb=disk_gb,
            storage=storage,
            node_name=node_name or cluster["node_name"],
        )
    )

    return node_rec


async def _provision_worker(
    cluster_id: str,
    node_id: str,
    worker_index: int,
    worker_ip: str,
    ip_id: str,
    prefix_len: int,
    gateway: str,
    cpu: int,
    memory_mb: int,
    disk_gb: int,
    storage: str,
    node_name: Optional[str] = None,
) -> None:
    cluster = get_cluster(cluster_id)

    async def on_progress(msg: str):
        logger.info("[XKS worker %s] %s", cluster_id, msg)
        update_node(node_id, status=msg[:64])

    try:
        vmid = await talos_bootstrap.provision_worker(
            cluster_id=cluster_id,
            cluster_name=cluster["name"],
            worker_index=worker_index,
            datacenter_id=cluster["datacenter_id"],
            node_name=node_name or cluster["node_name"],
            bridge=cluster["bridge"],
            worker_ip=worker_ip,
            prefix_len=prefix_len,
            gateway=gateway,
            cpu=cpu,
            memory_mb=memory_mb,
            disk_gb=disk_gb,
            storage=storage,
            talos_version=cluster["talos_version"],
            worker_template_b64=cluster["worker_template"],
            on_progress=on_progress,
        )

        update_node(node_id, vmid=vmid, status="running")
        # Update cluster worker_count
        update_cluster(cluster_id, worker_count=cluster["worker_count"] + 1)
        # Allocate IP
        try:
            ipam.allocate_ip(ip_id, cluster_id)
        except Exception:
            pass
        logger.info("Worker %d added to cluster %s (VMID=%d)", worker_index, cluster_id, vmid)

    except Exception as exc:
        logger.error("Add worker failed for cluster %s: %s", cluster_id, exc, exc_info=True)
        update_node(node_id, status="failed")
        try:
            ipam.release_ip(ip_id)
        except Exception:
            pass


async def delete_cluster(
    cluster_id: str,
    delete_vms: bool = False,
    vmid_list: Optional[list] = None,
) -> dict:
    cluster = get_cluster(cluster_id)
    if not cluster:
        raise RuntimeError(f"Cluster '{cluster_id}' not found")

    update_cluster(cluster_id, status="deleting", progress_message="Deleting cluster…")

    nodes = list_cluster_nodes(cluster_id)

    # Release IPs — try by id first, fall back to address
    for node in nodes:
        ip_addr = node.get("ip_address")
        ip_id   = node.get("ip_id")
        try:
            if ip_id:
                ipam.release_ip(ip_id)
            elif ip_addr:
                ipam.release_ip_by_address(ip_addr)
        except Exception as exc:
            # Best-effort: try by address even if id release failed
            if ip_addr:
                try:
                    ipam.release_ip_by_address(ip_addr)
                except Exception:
                    pass
            logger.warning("IP release failed for %s: %s", ip_addr, exc)

    # Also release cluster-level IPs (mgmt + master stored on cluster row)
    for ip_addr in [cluster.get("mgmt_ip"), cluster.get("master_ip")]:
        if ip_addr:
            try:
                ipam.release_ip_by_address(ip_addr)
            except Exception:
                pass

    # Destroy VMs on Proxmox (background) or hard-delete immediately
    if delete_vms or vmid_list:
        target_vmids = (
            vmid_list if vmid_list
            else [n["vmid"] for n in nodes if n.get("vmid")]
        )
        if target_vmids:
            asyncio.ensure_future(
                _destroy_vms(cluster_id, cluster, nodes, target_vmids)
            )
            return get_cluster(cluster_id)  # still "deleting", will hard-delete after VMs gone

    # Hard-delete the cluster record so the name can be reused
    _hard_delete_cluster(cluster_id)
    return {"id": cluster_id, "status": "deleted", "name": cluster["name"]}


def _hard_delete_cluster(cluster_id: str) -> None:
    """Permanently remove the cluster row so the name can be reused."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM infra.xks_nodes    WHERE cluster_id = %s", (cluster_id,))
            cur.execute("DELETE FROM infra.xks_clusters WHERE id         = %s", (cluster_id,))
        conn.commit()
    logger.info("XKS cluster %s hard-deleted from DB", cluster_id)


async def _destroy_vms(
    cluster_id: str,
    cluster: dict,
    nodes: list,
    target_vmids: list,
) -> None:
    """Background task: stop + purge selected VMs on Proxmox, then hard-delete from DB."""
    try:
        dc = proxmox_store.get(cluster["datacenter_id"])
        password = proxmox_store.get_password(cluster["datacenter_id"])
        from services.proxmox_client import create_client
        from services import pce_provisioner
        client = await create_client(
            dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl
        )
        node_name = cluster["node_name"]

        for vmid in target_vmids:
            try:
                update_cluster(cluster_id, progress_message=f"Destroying VM {vmid}…")
                await pce_provisioner.destroy_vm(client, node_name, vmid, purge_disks=True)
                logger.info("XKS: destroyed VM %d for cluster %s", vmid, cluster_id)
            except Exception as exc:
                logger.warning("XKS: could not destroy VM %d: %s", vmid, exc)

        logger.info("XKS cluster %s VMs destroyed", cluster_id)

    except Exception as exc:
        logger.error("XKS _destroy_vms failed: %s", exc)

    # Always hard-delete the DB record after VM cleanup (success or partial)
    try:
        _hard_delete_cluster(cluster_id)
    except Exception as exc:
        logger.error("XKS hard-delete failed for %s: %s", cluster_id, exc)
