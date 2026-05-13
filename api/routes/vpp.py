"""
VPP Network API — /api/vpp
Manages VPP nodes and their VRF/VXLAN configurations.
"""
from __future__ import annotations

import asyncio
from typing import Optional
from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel, Field

from services import vpp_service as svc
from app.ipam import service as ipam_svc

router = APIRouter(prefix="/vpp", tags=["VPP Networks"])


# ── Schemas ────────────────────────────────────────────────────────────────────

class VPPNodeCreate(BaseModel):
    name: str
    host: str        # API host IP (e.g. 172.16.16.104)
    port: int = 8080 # API port


class VRFCreate(BaseModel):
    name: str
    vxlan_id: int        = Field(..., ge=1, le=16777215)
    ip_prefix: str       = Field(..., description="e.g. 192.168.110.0/24")
    gateway_ip: str      = Field(..., description="e.g. 192.168.110.254")


class CrossRouteRequest(BaseModel):
    vrf_id_a: str
    vrf_id_b: str


# ── Node endpoints ─────────────────────────────────────────────────────────────

@router.get("/nodes", summary="List VPP network nodes")
def list_nodes():
    return svc.list_vpp_nodes()


@router.post("/nodes", status_code=201, summary="Register a VPP network node")
async def create_node(body: VPPNodeCreate):
    try:
        node = svc.create_vpp_node(name=body.name, host=body.host, port=body.port)
        ok, msg = await svc.test_node_connection(node)
        svc.update_vpp_node_status(node["id"], "connected" if ok else "error")
        node["status"] = "connected" if ok else "error"
        node["vpp_version"] = msg if ok else None
        return node
    except Exception as exc:
        raise HTTPException(400, str(exc))


@router.delete("/nodes/{node_id}", summary="Remove a VPP node")
def delete_node(node_id: str):
    if not svc.delete_vpp_node(node_id):
        raise HTTPException(404, f"Node '{node_id}' not found")
    return {"ok": True}


@router.get("/nodes/{node_id}/test", summary="Test SSH + VPP connectivity")
async def test_node(node_id: str):
    node = svc.get_vpp_node(node_id)
    if not node:
        raise HTTPException(404, f"Node '{node_id}' not found")
    ok, msg = await svc.test_node_connection(node)
    svc.update_vpp_node_status(node_id, "connected" if ok else "error")
    return {"ok": ok, "message": msg}


# ── VRF endpoints ──────────────────────────────────────────────────────────────

@router.get("/nodes/{node_id}/vrfs", summary="List VRFs on a node")
def list_vrfs(node_id: str):
    node = svc.get_vpp_node(node_id)
    if not node:
        raise HTTPException(404, f"Node '{node_id}' not found")
    return svc.list_vrfs(node_id)


@router.post("/nodes/{node_id}/vrfs", status_code=202, summary="Create a VRF (async)")
async def create_vrf(node_id: str, body: VRFCreate, background_tasks: BackgroundTasks):
    node = svc.get_vpp_node(node_id)
    if not node:
        raise HTTPException(404, f"Node '{node_id}' not found")

    # Check duplicate vxlan_id
    existing = svc.list_vrfs(node_id)
    if any(v["vxlan_id"] == body.vxlan_id for v in existing):
        raise HTTPException(409, f"VXLAN ID {body.vxlan_id} already exists on this node")

    vrf = svc.create_vrf_record(
        node_id=node_id,
        name=body.name,
        vxlan_id=body.vxlan_id,
        ip_prefix=body.ip_prefix,
        gateway_ip=body.gateway_ip,
    )

    background_tasks.add_task(
        svc.provision_vrf,
        node=node,
        vrf_id=vrf["id"],
        vxlan_id=body.vxlan_id,
        ip_prefix=body.ip_prefix,
        gateway_ip=body.gateway_ip,
    )

    return vrf


@router.get("/nodes/{node_id}/vrfs/{vrf_id}", summary="Get VRF details")
def get_vrf(node_id: str, vrf_id: str):
    vrf = svc.get_vrf(vrf_id)
    if not vrf or vrf["node_id"] != node_id:
        raise HTTPException(404, "VRF not found")
    return vrf


@router.delete("/nodes/{node_id}/vrfs/{vrf_id}", summary="Delete a VRF")
async def delete_vrf(node_id: str, vrf_id: str):
    node = svc.get_vpp_node(node_id)
    if not node:
        raise HTTPException(404, f"Node '{node_id}' not found")
    vrf = svc.get_vrf(vrf_id)
    if not vrf or vrf["node_id"] != node_id:
        raise HTTPException(404, "VRF not found")

    errors = await svc.deprovision_vrf(node, vrf)
    svc.delete_vrf_record(vrf_id)
    return {"ok": True, "errors": errors}


# ── Cross-VRF routing ──────────────────────────────────────────────────────────

@router.post("/nodes/{node_id}/cross-routes", summary="Add bidirectional cross-VRF routes")
async def add_cross_route(node_id: str, body: CrossRouteRequest):
    node = svc.get_vpp_node(node_id)
    if not node:
        raise HTTPException(404, f"Node '{node_id}' not found")

    vrf_a = svc.get_vrf(body.vrf_id_a)
    vrf_b = svc.get_vrf(body.vrf_id_b)

    if not vrf_a or vrf_a["node_id"] != node_id:
        raise HTTPException(404, f"VRF '{body.vrf_id_a}' not found")
    if not vrf_b or vrf_b["node_id"] != node_id:
        raise HTTPException(404, f"VRF '{body.vrf_id_b}' not found")

    errors = await svc.add_cross_route(node, vrf_a, vrf_b)
    return {"ok": not errors, "errors": errors}


# ── Raw command execution (via VPP API) ────────────────────────────────────────

class RawCmdRequest(BaseModel):
    command: str
    target: str = "vpp"   # "vpp" | "shell"


@router.post("/nodes/{node_id}/exec", summary="Execute a raw command via VPP API")
async def exec_cmd(node_id: str, body: RawCmdRequest):
    node = svc.get_vpp_node(node_id)
    if not node:
        raise HTTPException(404, f"Node '{node_id}' not found")

    cmd_type = "vpp" if body.target == "vpp" else "shell"
    try:
        resp = await svc.vpp_exec([{"type": cmd_type, "cmd": body.command}])
        result = resp.get("results", [{}])[0]
        return {"stdout": result.get("output", ""), "ok": result.get("ok", False)}
    except Exception as exc:
        raise HTTPException(503, str(exc))


# ── VPC endpoints ──────────────────────────────────────────────────────────────

class VPCCreate(BaseModel):
    name: str          = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    datacenter_id: str = Field(..., description="Procia cluster/datacenter ID")
    tags: str          = ""


def _get_any_vpp_node() -> Optional[dict]:
    """Return the first registered VPP node (internal network fabric, not exposed to users)."""
    nodes = svc.list_vpp_nodes()
    return nodes[0] if nodes else None


# ── VPC endpoints — cluster-scoped (user-facing) ───────────────────────────────

@router.get("/datacenters/{dc_id}/vpcs", summary="List VPCs for a Procia cluster")
def list_vpcs_by_dc(dc_id: str):
    return svc.list_vpcs(datacenter_id=dc_id)


@router.post("/datacenters/{dc_id}/vpcs", status_code=202, summary="Create a VPC on a cluster")
async def create_vpc_for_dc(dc_id: str, body: VPCCreate, background_tasks: BackgroundTasks):
    node = _get_any_vpp_node()
    if not node:
        raise HTTPException(503, "No VPP network node registered. Ask your administrator to add one.")

    existing = svc.list_vpcs(datacenter_id=dc_id)
    if any(v["name"] == body.name for v in existing):
        raise HTTPException(409, f"A VPC named '{body.name}' already exists on this cluster")

    vpc = svc.create_vpc_record(
        node_id=node["id"],
        datacenter_id=dc_id,
        name=body.name,
        tags=body.tags,
    )
    background_tasks.add_task(
        svc.provision_vpc,
        node=node,
        vpc_id=vpc["id"],
        bridge_domain_id=vpc["bridge_domain_id"],
    )
    return vpc


@router.get("/datacenters/{dc_id}/vpcs/{vpc_id}", summary="Get VPC details")
def get_vpc_by_dc(dc_id: str, vpc_id: str):
    vpc = svc.get_vpc(vpc_id)
    if not vpc or vpc.get("datacenter_id") != dc_id:
        raise HTTPException(404, "VPC not found")
    return vpc


@router.delete("/datacenters/{dc_id}/vpcs/{vpc_id}", summary="Delete a VPC")
async def delete_vpc_by_dc(dc_id: str, vpc_id: str):
    vpc = svc.get_vpc(vpc_id)
    if not vpc or vpc.get("datacenter_id") != dc_id:
        raise HTTPException(404, "VPC not found")
    node = svc.get_vpp_node(vpc["node_id"])
    if not node:
        raise HTTPException(503, "VPP node not found")
    errors = await svc.deprovision_vpc(node, vpc)
    svc.delete_vpc_record(vpc_id)
    return {"ok": True, "errors": errors}


@router.get("/vpcs", summary="List all VPCs across all clusters")
def list_all_vpcs():
    return svc.list_vpcs()


# ── Legacy node-scoped endpoints (internal) ───────────────────────────────────

@router.get("/nodes/{node_id}/vpcs", include_in_schema=False)
def _list_vpcs_node(node_id: str):
    return svc.list_vpcs(node_id=node_id)


@router.delete("/nodes/{node_id}/vpcs/{vpc_id}", include_in_schema=False)
async def _delete_vpc_node(node_id: str, vpc_id: str):
    node = svc.get_vpp_node(node_id)
    vpc  = svc.get_vpc(vpc_id)
    if not node or not vpc:
        raise HTTPException(404, "Not found")
    errors = await svc.deprovision_vpc(node, vpc)
    svc.delete_vpc_record(vpc_id)
    return {"ok": True, "errors": errors}


# ── Private Networks (subnets inside a VPC) ────────────────────────────────────

class PrivateNetworkCreate(BaseModel):
    name: str         = Field(..., min_length=1, max_length=64)
    cidr: Optional[str] = None          # None = auto-generate
    gateway: Optional[str] = None
    tags: str         = ""
    description: str  = ""


@router.get("/datacenters/{dc_id}/vpcs/{vpc_id}/private-networks",
            summary="List private networks (subnets) inside a VPC")
def list_private_networks(dc_id: str, vpc_id: str):
    vpc = svc.get_vpc(vpc_id)
    if not vpc or vpc.get("datacenter_id") != dc_id:
        raise HTTPException(404, "VPC not found")
    return ipam_svc.list_subnets_by_vpc(vpc_id)


@router.get("/datacenters/{dc_id}/vpcs/{vpc_id}/suggest-cidr",
            summary="Suggest next available /24 CIDR for this VPC")
def suggest_cidr(dc_id: str, vpc_id: str):
    return {"cidr": ipam_svc.suggest_cidr(vpc_id)}


@router.post("/datacenters/{dc_id}/vpcs/{vpc_id}/private-networks",
             status_code=201,
             summary="Create a private network (subnet) inside a VPC — also registers in IPAM")
def create_private_network(dc_id: str, vpc_id: str, body: PrivateNetworkCreate, background_tasks: BackgroundTasks):
    vpc = svc.get_vpc(vpc_id)
    if not vpc or vpc.get("datacenter_id") != dc_id:
        raise HTTPException(404, "VPC not found")

    # Resolve or auto-generate CIDR
    cidr = body.cidr if body.cidr else ipam_svc.suggest_cidr(vpc_id)

    # Resolve / create VRF for this datacenter (so IPAM knows which cluster it belongs to)
    from services.proxmox_store import get as dc_get
    try:
        dc = dc_get(dc_id)
        vrf_id = ipam_svc.ensure_vrf_for_datacenter(dc_id, dc.name)
    except Exception:
        vrf_id = None

    # Derive gateway as LAST usable IP (e.g. .254)
    import ipaddress as _ip
    net     = _ip.IPv4Network(cidr, strict=False)
    gateway = body.gateway or str(list(net.hosts())[-1]) if net.num_addresses > 2 else None

    try:
        subnet = ipam_svc.create_subnet(
            name=body.name,
            cidr=cidr,
            gateway=gateway,
            vrf_id=vrf_id,
            vpc_id=vpc_id,
            description=body.description or f"Private network in VPC {vpc['name']}",
            auto_populate=True,
        )
    except Exception as exc:
        raise HTTPException(400, str(exc))

    node = svc.get_vpp_node(vpc["node_id"])
    if node:
        background_tasks.add_task(svc.provision_private_network, node=node, vpc=vpc, subnet=subnet)

    return subnet


@router.delete("/datacenters/{dc_id}/vpcs/{vpc_id}/private-networks/{subnet_id}",
               summary="Delete a private network (removes subnet + all IPs from IPAM)")
def delete_private_network(dc_id: str, vpc_id: str, subnet_id: str):
    vpc = svc.get_vpc(vpc_id)
    if not vpc or vpc.get("datacenter_id") != dc_id:
        raise HTTPException(404, "VPC not found")
    if not ipam_svc.delete_subnet(subnet_id):
        raise HTTPException(404, "Private network not found")
    return {"ok": True}


# ── External Gateways ─────────────────────────────────────────────────────────

class ExternalGatewayCreate(BaseModel):
    vpc_id: str
    zone_name: str


@router.get("/datacenters/{dc_id}/external-gateways", summary="List External Gateways in a cluster")
def list_external_gateways(dc_id: str):
    egws = svc.list_external_gateways()
    return [e for e in egws if e["datacenter_id"] == dc_id]


@router.post("/datacenters/{dc_id}/external-gateways", status_code=202, summary="Create an External Gateway")
def create_external_gateway(dc_id: str, body: ExternalGatewayCreate, background_tasks: BackgroundTasks):
    vpc = svc.get_vpc(body.vpc_id)
    if not vpc or vpc.get("datacenter_id") != dc_id:
        raise HTTPException(404, "VPC not found in this cluster")
    node = svc.get_vpp_node(vpc["node_id"])
    if not node:
        raise HTTPException(503, "VPP node not found")
    
    bd_id = vpc["bridge_domain_id"]
    p2p_cidr = f"169.254.{bd_id}.0/30"

    existing = svc.list_external_gateways()
    if any(e["vpc_id"] == body.vpc_id for e in existing):
        raise HTTPException(409, "External Gateway already exists for this VPC")

    egw = svc.create_external_gateway_record(
        vpc_id=body.vpc_id,
        datacenter_id=dc_id,
        zone_name=body.zone_name,
        p2p_cidr=p2p_cidr
    )
    background_tasks.add_task(svc.provision_external_gateway, node=node, vpc=vpc, egw=egw)
    return egw


@router.post("/datacenters/{dc_id}/external-gateways/{egw_id}/reprovision",
             summary="Retry provisioning a failed External Gateway")
async def reprovision_external_gateway(dc_id: str, egw_id: str, background_tasks: BackgroundTasks):
    egw = svc.get_external_gateway(egw_id)
    if not egw or egw.get("datacenter_id") != dc_id:
        raise HTTPException(404, "External Gateway not found")
    vpc = svc.get_vpc(egw["vpc_id"])
    if not vpc:
        raise HTTPException(404, "VPC not found")
    node = svc.get_vpp_node(vpc["node_id"])
    if not node:
        raise HTTPException(503, "VPP node not found")

    # Reset status so the UI shows it as re-provisioning
    svc.update_external_gateway(egw_id, status="creating", error_message=None)
    background_tasks.add_task(svc.provision_external_gateway, node=node, vpc=vpc, egw=egw)
    return {"ok": True, "message": "Re-provisioning started"}


@router.delete("/datacenters/{dc_id}/external-gateways/{egw_id}", summary="Delete an External Gateway")
async def delete_external_gateway(dc_id: str, egw_id: str):
    egw = svc.get_external_gateway(egw_id)
    if not egw or egw.get("datacenter_id") != dc_id:
        raise HTTPException(404, "External Gateway not found")
    
    vpc = svc.get_vpc(egw["vpc_id"])
    if vpc:
        node = svc.get_vpp_node(vpc["node_id"])
        if node:
            # Execute teardown
            await svc.deprovision_external_gateway(node, vpc, egw)
    
    # Remove from database
    with svc.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM infra.external_gateways WHERE id = %s", (egw_id,))
        conn.commit()
    
    return {"ok": True}


@router.get("/external-gateways", summary="List all External Gateways")
def list_all_external_gateways():
    return svc.list_external_gateways()
