"""
IPAM API routes — /api/ipam
"""
from __future__ import annotations

from typing import Optional
from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.ipam import service

router = APIRouter(prefix="/api/ipam", tags=["IPAM"])


# ── Schemas ────────────────────────────────────────────────────────────────────

class VRFCreate(BaseModel):
    name: str
    description: str = ""


class SubnetCreate(BaseModel):
    name: str
    cidr: str                         = Field(..., description="e.g. 192.168.10.0/24")
    gateway: Optional[str]            = None
    vrf_id: Optional[str]             = None
    datacenter_id: Optional[str]      = None   # maps to VRF (preferred over vrf_id)
    vlan_id: Optional[int]            = None
    description: str                  = ""
    auto_populate: bool               = Field(True, description="Pre-fill all usable IPs")


class IPReserveRequest(BaseModel):
    ip_id: str
    instance_id: str


class IPAutoReserveRequest(BaseModel):
    subnet_id: str
    instance_id: str


class IPAllocateRequest(BaseModel):
    ip_id: str
    instance_id: str


class IPReleaseRequest(BaseModel):
    ip_id: str


# ── VRFs ───────────────────────────────────────────────────────────────────────

@router.get("/vrfs", summary="List all VRFs")
def list_vrfs():
    return service.list_vrfs()


@router.post("/vrfs", status_code=201, summary="Create a VRF")
def create_vrf(body: VRFCreate):
    try:
        return service.create_vrf(body.name, body.description)
    except Exception as exc:
        raise HTTPException(400, str(exc))


@router.delete("/vrfs/{vrf_id}", summary="Delete a VRF")
def delete_vrf(vrf_id: str):
    if not service.delete_vrf(vrf_id):
        raise HTTPException(404, f"VRF '{vrf_id}' not found")
    return {"ok": True}


# ── Subnets ────────────────────────────────────────────────────────────────────

@router.get("/subnets", summary="List all subnets with IP counts")
def list_subnets():
    return service.list_subnets()


@router.post("/subnets", status_code=201, summary="Create a subnet")
def create_subnet(body: SubnetCreate):
    try:
        # Resolve datacenter_id → vrf_id (auto-creates VRF if needed)
        vrf_id = body.vrf_id
        if body.datacenter_id and not vrf_id:
            from services.proxmox_store import get as dc_get
            try:
                dc = dc_get(body.datacenter_id)
                vrf_id = service.ensure_vrf_for_datacenter(dc.id, dc.name)
            except KeyError:
                pass

        return service.create_subnet(
            name=body.name,
            cidr=body.cidr,
            gateway=body.gateway,
            vrf_id=vrf_id,
            vlan_id=body.vlan_id,
            description=body.description,
            auto_populate=body.auto_populate,
        )
    except Exception as exc:
        raise HTTPException(400, str(exc))


@router.get("/subnets/{subnet_id}", summary="Get subnet details")
def get_subnet(subnet_id: str):
    subnet = service.get_subnet(subnet_id)
    if not subnet:
        raise HTTPException(404, f"Subnet '{subnet_id}' not found")
    return subnet


@router.delete("/subnets/{subnet_id}", summary="Delete a subnet and all its IPs")
def delete_subnet(subnet_id: str):
    if not service.delete_subnet(subnet_id):
        raise HTTPException(404, f"Subnet '{subnet_id}' not found")
    return {"ok": True}


# ── IP addresses ───────────────────────────────────────────────────────────────

@router.get("/subnets/{subnet_id}/ips", summary="List IPs in a subnet")
def list_ips(
    subnet_id: str,
    status: Optional[str] = Query(None, description="Filter: available | reserved | used"),
):
    return service.list_ips(subnet_id, status)


@router.get("/available-ips", summary="Get available IPs for a subnet (for dropdown)")
def available_ips(
    subnet_id: str = Query(...),
    limit: int = Query(50, le=200),
):
    return service.get_available_ips(subnet_id, limit)


@router.post("/reserve-ip", summary="Reserve a specific IP (before VM creation)")
def reserve_ip(body: IPReserveRequest):
    try:
        return service.reserve_ip(body.ip_id, body.instance_id)
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))


@router.post("/reserve-next", summary="Auto-reserve next available IP in a subnet")
def reserve_next(body: IPAutoReserveRequest):
    try:
        return service.reserve_next_available(body.subnet_id, body.instance_id)
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))


@router.post("/allocate-ip", summary="Mark reserved IP as used (VM running)")
def allocate_ip(body: IPAllocateRequest):
    try:
        return service.allocate_ip(body.ip_id, body.instance_id)
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))


@router.post("/release-ip", summary="Release IP back to available")
def release_ip(body: IPReleaseRequest):
    try:
        return service.release_ip(body.ip_id)
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))
