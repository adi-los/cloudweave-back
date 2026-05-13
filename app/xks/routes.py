"""
XKS — Procia Kubernetes Service
REST API: /api/xks
"""
from __future__ import annotations

from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.xks import service
from api.deps import get_current_user

router = APIRouter(prefix="/api/xks", tags=["XKS"])


# ── Request / Response schemas ─────────────────────────────────────────────────

class XKSCreateRequest(BaseModel):
    # Location
    datacenter_id: str
    node_name: str
    bridge: str                         = "mgmt"
    # Networking (VPC/Subnet context)
    subnet_id: str
    # IPs — picked from subnet's available pool in the UI
    mgmt_ip_id: str
    master_ip_id: str
    worker_ip_ids: list[str]            = []   # auto-allocated if empty
    # Cluster identity
    name: str                           = Field(..., min_length=1, max_length=64)
    worker_count: int                   = Field(1, ge=1, le=10)
    # Access
    ssh_public_key: str                 # injected into mgmt VM
    # Sizing — master
    master_cpu: int                     = Field(4, ge=1, le=64)
    master_memory_mb: int               = Field(4096, ge=1024)
    master_disk_gb: int                 = Field(40, ge=20)
    # Sizing — workers
    worker_cpu: int                     = Field(2, ge=1, le=64)
    worker_memory_mb: int               = Field(4096, ge=1024)
    worker_disk_gb: int                 = Field(32, ge=20)
    # Sizing — mgmt VM (Rocky Linux)
    mgmt_memory_mb: int                 = Field(2048, ge=1024)
    mgmt_disk_gb: int                   = Field(20, ge=10)
    # Versions
    talos_version: str                  = "v1.13.0"
    k8s_version: str                    = "v1.32.0"


# ── Endpoints ──────────────────────────────────────────────────────────────────

@router.get("/clusters", summary="List all XKS clusters")
def list_clusters(current_user=Depends(get_current_user)):
    return service.list_clusters()


@router.post("/clusters", status_code=202, summary="Create a new XKS cluster")
async def create_cluster(
    req: XKSCreateRequest,
    current_user=Depends(get_current_user),
):
    created_by = getattr(current_user, "username", None)
    try:
        return await service.create_cluster(req, created_by=created_by)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except KeyError as exc:
        raise HTTPException(404, str(exc))


@router.get("/clusters/{cluster_id}", summary="Get a single XKS cluster")
def get_cluster(cluster_id: str, current_user=Depends(get_current_user)):
    c = service.get_cluster(cluster_id)
    if not c:
        raise HTTPException(404, "Cluster not found")
    return c


@router.delete("/clusters/{cluster_id}", status_code=202, summary="Delete an XKS cluster")
async def delete_cluster(
    cluster_id: str,
    delete_vms: bool = Query(False, description="Stop and destroy all cluster VMs on Proxmox"),
    vmids: Optional[str] = Query(None, description="Comma-separated VMID list to destroy (overrides delete_vms)"),
    current_user=Depends(get_current_user),
):
    c = service.get_cluster(cluster_id)
    if not c:
        raise HTTPException(404, "Cluster not found")
    vmid_list: Optional[list[int]] = None
    if vmids:
        try:
            vmid_list = [int(v.strip()) for v in vmids.split(",") if v.strip()]
        except ValueError:
            raise HTTPException(400, "vmids must be comma-separated integers")
    return await service.delete_cluster(cluster_id, delete_vms=delete_vms, vmid_list=vmid_list)


@router.get("/clusters/{cluster_id}/nodes", summary="List nodes of an XKS cluster")
def list_cluster_nodes(cluster_id: str, current_user=Depends(get_current_user)):
    return service.list_cluster_nodes(cluster_id)


class XKSAddWorkerRequest(BaseModel):
    subnet_id: str
    ip_id: str
    node_name: Optional[str]    = None   # Proxmox node; defaults to cluster's original node
    cpu: int                    = Field(2, ge=1, le=64)
    memory_mb: int              = Field(4096, ge=1024)
    disk_gb: int                = Field(32, ge=20)


@router.post("/clusters/{cluster_id}/workers", status_code=202, summary="Add a worker node")
async def add_worker(
    cluster_id: str,
    req: XKSAddWorkerRequest,
    current_user=Depends(get_current_user),
):
    c = service.get_cluster(cluster_id)
    if not c:
        raise HTTPException(404, "Cluster not found")
    try:
        return await service.add_worker(
            cluster_id=cluster_id,
            subnet_id=req.subnet_id,
            ip_id=req.ip_id,
            node_name=req.node_name,
            cpu=req.cpu,
            memory_mb=req.memory_mb,
            disk_gb=req.disk_gb,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/clusters/{cluster_id}/recover-template", summary="Re-read worker.yaml from Proxmox and store it")
async def recover_worker_template(cluster_id: str, current_user=Depends(get_current_user)):
    """
    Re-reads /tmp/xks-{id}/worker.yaml from the Proxmox host and stores it as worker_template.
    Use this when a cluster was provisioned before worker-add support was added,
    or when provisioning partially failed before saving the template.
    """
    c = service.get_cluster(cluster_id)
    if not c:
        raise HTTPException(404, "Cluster not found")
    try:
        import asyncssh, base64
        from services import proxmox_store
        dc = proxmox_store.get(c["datacenter_id"])
        password = proxmox_store.get_password(c["datacenter_id"])
        # Prefer the kvm node (has talosctl + generated configs)
        try:
            kvm = next((d for d in proxmox_store.list_all() if d.host == "172.16.16.254"), None)
            host = kvm.host if kvm else dc.host
            pwd  = proxmox_store.get_password(kvm.id) if kvm else password
        except Exception:
            host, pwd = dc.host, password

        async with asyncssh.connect(host, username="root", password=pwd,
                                    known_hosts=None, connect_timeout=10) as conn:
            result = await conn.run(
                f"base64 -w0 /tmp/xks-{cluster_id}/worker.yaml 2>/dev/null || echo MISSING"
            )
        b64 = result.stdout.strip()
        if b64 == "MISSING" or not b64:
            raise HTTPException(404, (
                f"worker.yaml not found on {host} at /tmp/xks-{cluster_id}/worker.yaml. "
                "The Proxmox host may have been rebooted since the cluster was created — "
                "you will need to re-provision the cluster to add workers."
            ))
        service.update_cluster(cluster_id, worker_template=b64)
        return {"status": "ok", "template_len": len(b64)}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.post("/clusters/{cluster_id}/sync", summary="Manually trigger a cluster status sync")
async def sync_cluster(cluster_id: str, current_user=Depends(get_current_user)):
    c = service.get_cluster(cluster_id)
    if not c:
        raise HTTPException(404, "Cluster not found")
    from app.xks.sync import sync_one
    await sync_one(c)
    return service.get_cluster(cluster_id)


@router.post("/sync", summary="Manually trigger sync for all clusters")
async def sync_all_clusters(current_user=Depends(get_current_user)):
    from app.xks.sync import sync_all
    await sync_all()
    return service.list_clusters()
