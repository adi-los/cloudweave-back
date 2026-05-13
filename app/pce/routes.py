"""
PCE (Procia Compute Engine) API routes — /api/pce
"""
from __future__ import annotations

from typing import Optional
from fastapi import APIRouter, HTTPException, Query, status as http_status
from pydantic import BaseModel, Field

from app.pce import service
from api.deps import get_current_user
from fastapi import Depends

router = APIRouter(prefix="/api/pce", tags=["PCE"])


# ── Schemas ────────────────────────────────────────────────────────────────────

class ExtraDisk(BaseModel):
    name: str       = ""
    size_gb: int    = Field(50, ge=1)
    storage: str    = "local"


class PCELaunchRequest(BaseModel):
    name: str                        = Field(..., min_length=1, max_length=64)
    datacenter_id: str
    node_name: str
    cpu_cores: int                   = Field(1, ge=1, le=128)
    memory_mb: int                   = Field(2048, ge=512)
    disk_gb: int                     = Field(40, ge=10)
    bridge: str                      = "vmbr0"
    storage: str                     = "local"
    cpu_type: str                    = "host"
    # ── ISO-based creation ───────────────────────────────────────────────────
    os_image_id: Optional[str]       = None
    os_volid: Optional[str]          = None
    # ── Cloud-init template cloning ──────────────────────────────────────────
    use_cloud_init: bool             = False   # True → clone from template
    template_vmid: Optional[int]     = None    # defaults to datacenter setting or 9000
    ci_user: str                     = "rocky"
    ci_password: Optional[str]       = None
    ci_ssh_keys: Optional[str]       = None    # SSH public key(s), newline-separated
    # ── Networking ───────────────────────────────────────────────────────────
    subnet_id: Optional[str]         = None
    ip_id: Optional[str]             = None
    # ── Extra ────────────────────────────────────────────────────────────────
    extra_disks: list[ExtraDisk]     = []
    tags: str                        = ""
    ssh_key: Optional[str]           = None    # legacy alias for ci_ssh_keys
    cloud_init: Optional[str]        = None    # custom cloud-init YAML user-data


class PCEActionRequest(BaseModel):
    action: str  # start | stop | shutdown


# ── Launch ─────────────────────────────────────────────────────────────────────

@router.post("/instances", status_code=http_status.HTTP_202_ACCEPTED, summary="Launch a new PCE")
async def launch(req: PCELaunchRequest, current_user=Depends(get_current_user)):
    # Cloud-init mode: template clone — no ISO required
    if not req.use_cloud_init and not req.os_image_id and not req.os_volid:
        raise HTTPException(400, "Provide use_cloud_init=true (template clone) or os_image_id/os_volid (ISO install)")

    # Resolve os_volid from os_image_id for ISO mode
    os_volid = req.os_volid
    if not req.use_cloud_init and req.os_image_id and not os_volid:
        from services.infra_store import list_os_images
        imgs = list_os_images(req.datacenter_id)
        img = next((i for i in imgs if i["id"] == req.os_image_id), None)
        if img:
            os_volid = img["volid"]

    # ci_ssh_keys accepts both the new field and legacy ssh_key alias
    ci_ssh_keys = req.ci_ssh_keys or req.ssh_key

    try:
        instance = await service.launch_pce(
            name=req.name,
            datacenter_id=req.datacenter_id,
            node_name=req.node_name,
            cpu_cores=req.cpu_cores,
            memory_mb=req.memory_mb,
            disk_gb=req.disk_gb,
            bridge=req.bridge,
            storage=req.storage,
            cpu_type=req.cpu_type,
            os_image_id=req.os_image_id,
            os_volid=os_volid,
            subnet_id=req.subnet_id,
            ip_id=req.ip_id,
            extra_disks=[d.model_dump() for d in req.extra_disks],
            tags=req.tags,
            ssh_key=ci_ssh_keys,
            cloud_init=req.cloud_init,
            created_by=getattr(current_user, "username", None),
            # Cloud-init template params
            use_cloud_init=req.use_cloud_init,
            template_vmid=req.template_vmid,
            ci_user=req.ci_user,
            ci_password=req.ci_password,
            ci_ssh_keys=ci_ssh_keys,
        )
        return instance
    except RuntimeError as exc:
        raise HTTPException(http_status.HTTP_409_CONFLICT, str(exc))
    except Exception as exc:
        raise HTTPException(500, str(exc))


# ── List & detail ──────────────────────────────────────────────────────────────

@router.get("/instances", summary="List all PCE instances")
def list_instances(
    datacenter_id: Optional[str] = Query(None),
    current_user=Depends(get_current_user),
):
    return service.list_instances(datacenter_id)


@router.get("/instances/{instance_id}", summary="Get PCE instance details")
async def get_instance(instance_id: str, current_user=Depends(get_current_user)):
    instance = service.get_instance(instance_id)
    if not instance:
        raise HTTPException(404, f"Instance '{instance_id}' not found")
    return instance


@router.get("/instances/{instance_id}/status", summary="Poll PCE status (for waiting page)")
async def poll_status(instance_id: str):
    """
    Lightweight polling endpoint — no auth required so frontend can poll freely.
    Returns: id, name, status, vmid, ip_address, error_message, started_at
    """
    instance = service.get_instance(instance_id)
    if not instance:
        raise HTTPException(404, f"Instance '{instance_id}' not found")

    # If creating, try to sync from Proxmox
    if instance["status"] in ("creating", "running"):
        instance = await service.sync_pce_status(instance_id)

    return {
        "id":            instance["id"],
        "name":          instance["name"],
        "status":        instance["status"],
        "vmid":          instance.get("vmid"),
        "ip_address":    instance.get("ip_address"),
        "node_name":     instance.get("node_name"),
        "error_message": instance.get("error_message"),
        "started_at":    instance.get("started_at"),
        "created_at":    instance.get("created_at"),
    }


# ── Actions ────────────────────────────────────────────────────────────────────

@router.post("/instances/{instance_id}/action", summary="Start / stop / shutdown a PCE")
async def instance_action(
    instance_id: str,
    req: PCEActionRequest,
    current_user=Depends(get_current_user),
):
    instance = service.get_instance(instance_id)
    if not instance or not instance.get("vmid"):
        raise HTTPException(404, "Instance not found or has no VMID")

    from services.proxmox_store import get as dc_get, get_password
    from services.proxmox_client import create_client
    from services import pce_provisioner as prov

    dc = dc_get(instance["datacenter_id"])
    password = get_password(instance["datacenter_id"])
    client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)

    try:
        vmid   = instance["vmid"]
        node   = instance["node_name"]
        if req.action == "start":
            await prov.start_vm(client, node, vmid)
            service.update_instance(instance_id, status="running")
        elif req.action == "stop":
            await prov.stop_vm(client, node, vmid)
            service.update_instance(instance_id, status="stopped")
        elif req.action == "shutdown":
            await prov.shutdown_vm(client, node, vmid)
            service.update_instance(instance_id, status="stopped")
        elif req.action == "reboot":
            await prov.reboot_vm(client, node, vmid)
        elif req.action == "reset":
            await prov.reset_vm(client, node, vmid)
        else:
            raise HTTPException(400, f"Unknown action '{req.action}'")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, str(exc))

    return service.get_instance(instance_id)


# ── Delete ─────────────────────────────────────────────────────────────────────

@router.delete("/instances/{instance_id}", summary="Delete a PCE (removes from DB + Proxmox)")
async def delete_instance(
    instance_id: str,
    purge_disks: bool = Query(True, description="Destroy all disk images on delete"),
    current_user=Depends(get_current_user),
):
    try:
        return await service.delete_pce(instance_id, purge_disks=purge_disks)
    except RuntimeError as exc:
        raise HTTPException(404, str(exc))
