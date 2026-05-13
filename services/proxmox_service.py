"""
Async service layer — talks to the Proxmox API and returns typed models.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

from models.proxmox import (
    ProxmoxBridgeCreate, ProxmoxBridgeOut, ProxmoxBridgeUpdate,
    ProxmoxClusterSummary, ProxmoxDatacenterOut, ProxmoxNodeOut, ProxmoxPCEOut,
)
from services.proxmox_client import ProxmoxClient, create_client

logger = logging.getLogger(__name__)

_BYTES_PER_GB = 1024 ** 3


# ── Helpers ────────────────────────────────────────────────────────────────────

def _bytes_to_gb(b: Any) -> float:
    try:
        return round(int(b) / _BYTES_PER_GB, 2)
    except (TypeError, ValueError):
        return 0.0


def _cpu_to_pct(val: Any) -> float:
    """Convert Proxmox CPU load (0.0–1.0 fraction) to percent."""
    try:
        return round(float(val) * 100, 1)
    except (TypeError, ValueError):
        return 0.0


def _uptime_to_hours(seconds: Any) -> float:
    try:
        return round(int(seconds) / 3600, 1)
    except (TypeError, ValueError):
        return 0.0


async def _get_node_ip(client: ProxmoxClient, node: str) -> Optional[str]:
    """
    Try to find the primary IP of a node from its network interfaces.
    Prefers bridge (vmbr0) → eth/ens type → first address found.
    """
    try:
        ifaces = await client.get(f"/nodes/{node}/network")
        if not ifaces:
            return None
        # Collect candidates: prefer bridge, then ether, then any with an address
        bridges = [i for i in ifaces if i.get("type") in ("bridge",) and i.get("address")]
        ethers  = [i for i in ifaces if i.get("type") in ("eth", "ens", "ether") and i.get("address")]
        any_ip  = [i for i in ifaces if i.get("address")]
        candidates = bridges or ethers or any_ip
        if candidates:
            return candidates[0]["address"]
    except Exception as exc:
        logger.debug("Could not fetch network for node %s: %s", node, exc)
    return None


# ── Public API ─────────────────────────────────────────────────────────────────

async def test_connection(
    host: str,
    port: int,
    username: str,
    password: str,
    verify_ssl: bool = False,
) -> Dict[str, Any]:
    """
    Probe a Proxmox host: authenticate, list nodes, and return a summary.
    Returns {"ok": bool, "cluster_name": str|None, "node_count": int, "error": str|None}.
    """
    try:
        client = await create_client(host, username, password, port=port, verify_ssl=verify_ssl)
        nodes = await client.nodes()
        node_count = len(nodes) if nodes else 0

        cluster_name: Optional[str] = None
        try:
            cluster_info = await client.get("/cluster/status")
            if cluster_info:
                for item in cluster_info:
                    if item.get("type") == "cluster":
                        cluster_name = item.get("name")
                        break
        except Exception:
            pass  # standalone node — no cluster endpoint

        return {"ok": True, "cluster_name": cluster_name, "node_count": node_count, "error": None}
    except Exception as exc:
        logger.warning("Proxmox connection test failed for %s:%d — %s", host, port, exc)
        return {"ok": False, "cluster_name": None, "node_count": 0, "error": str(exc)}


async def get_nodes(
    dc: ProxmoxDatacenterOut,
    password: str,
) -> List[ProxmoxNodeOut]:
    """
    Fetch live node data from the Proxmox datacenter and convert to ProxmoxNodeOut.
    """
    client = await create_client(
        host=dc.host,
        user=dc.username,
        password=password,
        port=dc.port,
        verify_ssl=dc.verify_ssl,
    )

    raw_nodes = await client.nodes()
    if not raw_nodes:
        return []

    result: List[ProxmoxNodeOut] = []
    for n in raw_nodes:
        node_name = n.get("node", "unknown")
        ip = await _get_node_ip(client, node_name)
        result.append(
            ProxmoxNodeOut(
                node=node_name,
                status=n.get("status", "unknown"),
                cpu_percent=_cpu_to_pct(n.get("cpu", 0)),
                maxcpu=int(n.get("maxcpu", 1)),
                mem_gb=_bytes_to_gb(n.get("mem", 0)),
                maxmem_gb=_bytes_to_gb(n.get("maxmem", 0)),
                disk_gb=_bytes_to_gb(n.get("disk", 0)),
                maxdisk_gb=_bytes_to_gb(n.get("maxdisk", 0)),
                uptime_hours=_uptime_to_hours(n.get("uptime", 0)),
                ip=ip,
            )
        )
    return result


async def get_cluster_status(
    dc: ProxmoxDatacenterOut,
    password: str,
) -> Dict[str, Any]:
    """Return raw cluster/status data from Proxmox."""
    client = await create_client(
        host=dc.host,
        user=dc.username,
        password=password,
        port=dc.port,
        verify_ssl=dc.verify_ssl,
    )
    try:
        return {"data": await client.get("/cluster/status")}
    except Exception:
        return {"data": []}


async def _get_pce_ip(client: ProxmoxClient, node: str, vmid: int) -> Optional[str]:
    """
    Try to get the primary IPv4 address of a QEMU VM via the guest agent.
    Returns None if the agent is not running or the call fails.
    """
    try:
        data = await client.get(f"/nodes/{node}/qemu/{vmid}/agent/network-get-interfaces")
        if not data:
            return None
        interfaces = data.get("result", []) if isinstance(data, dict) else data
        for iface in interfaces:
            name = iface.get("name", "")
            if name == "lo" or name.startswith("lo"):
                continue
            for addr_info in iface.get("ip-addresses", []):
                if addr_info.get("ip-address-type") == "ipv4":
                    ip = addr_info.get("ip-address", "")
                    if ip and not ip.startswith("127."):
                        return ip
    except Exception as exc:
        logger.debug("QEMU agent not available for %s/%d: %s", node, vmid, exc)
    return None


async def _fetch_pces_for_node(
    client: ProxmoxClient,
    node: str,
    dc: ProxmoxDatacenterOut,
) -> List[ProxmoxPCEOut]:
    """Fetch all QEMU VMs and LXC containers for a single node."""
    pces: List[ProxmoxPCEOut] = []

    # ── QEMU VMs ────────────────────────────────────────────────────────────────
    try:
        qemu_list = await client.get(f"/nodes/{node}/qemu")
        for vm in (qemu_list or []):
            vmid = int(vm.get("vmid", 0))
            ip = await _get_pce_ip(client, node, vmid)
            pces.append(
                ProxmoxPCEOut(
                    vmid=vmid,
                    name=vm.get("name", f"vm-{vmid}"),
                    node=node,
                    type="qemu",
                    status=vm.get("status", "unknown"),
                    cpus=int(vm.get("cpus", 0)),
                    cpu_percent=_cpu_to_pct(vm.get("cpu", 0)),
                    mem_gb=_bytes_to_gb(vm.get("mem", 0)),
                    maxmem_gb=_bytes_to_gb(vm.get("maxmem", 0)),
                    disk_gb=_bytes_to_gb(vm.get("disk", 0)),
                    maxdisk_gb=_bytes_to_gb(vm.get("maxdisk", 0)),
                    uptime_hours=_uptime_to_hours(vm.get("uptime", 0)),
                    ip=ip,
                    os_type=vm.get("ostype"),
                    tags=vm.get("tags") or None,
                    template=bool(vm.get("template", 0)),
                    datacenter_id=dc.id,
                    datacenter_name=dc.name,
                )
            )
    except Exception as exc:
        logger.warning("Failed to fetch QEMU list for node %s: %s", node, exc)

    # ── LXC containers ──────────────────────────────────────────────────────────
    try:
        lxc_list = await client.get(f"/nodes/{node}/lxc")
        for ct in (lxc_list or []):
            vmid = int(ct.get("vmid", 0))
            pces.append(
                ProxmoxPCEOut(
                    vmid=vmid,
                    name=ct.get("name", f"ct-{vmid}"),
                    node=node,
                    type="lxc",
                    status=ct.get("status", "unknown"),
                    cpus=int(ct.get("cpus", 0)),
                    cpu_percent=_cpu_to_pct(ct.get("cpu", 0)),
                    mem_gb=_bytes_to_gb(ct.get("mem", 0)),
                    maxmem_gb=_bytes_to_gb(ct.get("maxmem", 0)),
                    disk_gb=_bytes_to_gb(ct.get("disk", 0)),
                    maxdisk_gb=_bytes_to_gb(ct.get("maxdisk", 0)),
                    uptime_hours=_uptime_to_hours(ct.get("uptime", 0)),
                    ip=None,  # LXC: no QEMU agent
                    os_type=ct.get("ostype"),
                    tags=ct.get("tags") or None,
                    template=bool(ct.get("template", 0)),
                    datacenter_id=dc.id,
                    datacenter_name=dc.name,
                )
            )
    except Exception as exc:
        logger.warning("Failed to fetch LXC list for node %s: %s", node, exc)

    return pces


async def get_pces(
    dc: ProxmoxDatacenterOut,
    password: str,
    node_name: Optional[str] = None,
) -> List[ProxmoxPCEOut]:
    """
    Fetch all PCEs (QEMU VMs + LXC containers) from the datacenter.
    If node_name is given, only fetch from that node.
    """
    client = await create_client(
        host=dc.host,
        user=dc.username,
        password=password,
        port=dc.port,
        verify_ssl=dc.verify_ssl,
    )

    if node_name:
        nodes_to_query = [node_name]
    else:
        raw_nodes = await client.nodes()
        nodes_to_query = [n.get("node") for n in (raw_nodes or []) if n.get("node")]

    # Fetch PCEs for all nodes concurrently
    tasks = [_fetch_pces_for_node(client, n, dc) for n in nodes_to_query]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    pces: List[ProxmoxPCEOut] = []
    for r in results:
        if isinstance(r, Exception):
            logger.warning("Error fetching PCEs for a node: %s", r)
        else:
            pces.extend(r)

    return pces


async def get_cluster_summary(
    dc: ProxmoxDatacenterOut,
    password: str,
) -> ProxmoxClusterSummary:
    """Return a high-level cluster summary: node counts and PCE counts."""
    client = await create_client(
        host=dc.host,
        user=dc.username,
        password=password,
        port=dc.port,
        verify_ssl=dc.verify_ssl,
    )

    # Node data
    raw_nodes = await client.nodes() or []
    node_count = len(raw_nodes)
    online_nodes = sum(1 for n in raw_nodes if n.get("status") == "online")

    # Cluster name
    cluster_name: Optional[str] = dc.cluster_name
    try:
        cluster_info = await client.get("/cluster/status")
        for item in (cluster_info or []):
            if item.get("type") == "cluster":
                cluster_name = item.get("name")
                break
    except Exception:
        pass

    # PCE counts — fetch lightweight lists (no agent calls needed for counts)
    total_pces = 0
    running_pces = 0
    for node in raw_nodes:
        node_name = node.get("node", "")
        if not node_name:
            continue
        for pce_type in ("qemu", "lxc"):
            try:
                items = await client.get(f"/nodes/{node_name}/{pce_type}") or []
                total_pces += len(items)
                running_pces += sum(1 for i in items if i.get("status") == "running")
            except Exception:
                pass

    overall_status = "online" if online_nodes == node_count and node_count > 0 else (
        "degraded" if online_nodes > 0 else "offline"
    )

    return ProxmoxClusterSummary(
        cluster_name=cluster_name,
        node_count=node_count,
        online_nodes=online_nodes,
        total_pces=total_pces,
        running_pces=running_pces,
        status=overall_status,
    )


# ── PCN — Bridge / Interface management ───────────────────────────────────────

_SKIP_TYPES = {"loopback", "OVSBridge", "OVSBond", "OVSPort", "OVSIntPort"}


def _raw_to_bridge(raw: dict, node: str, dc_id: str) -> ProxmoxBridgeOut:
    cidr = raw.get("cidr")
    address = raw.get("address")
    netmask = raw.get("netmask")
    if not cidr and address and netmask:
        import ipaddress
        try:
            cidr = str(ipaddress.IPv4Interface(f"{address}/{netmask}").with_prefixlen)
        except Exception:
            cidr = f"{address}/{netmask}"
    return ProxmoxBridgeOut(
        node=node,
        iface=raw.get("iface", ""),
        type=raw.get("type", "bridge"),
        active=bool(raw.get("active", 0)),
        autostart=bool(raw.get("autostart", 0)),
        cidr=cidr,
        address=address,
        netmask=netmask,
        gateway=raw.get("gateway") or None,
        bridge_ports=raw.get("bridge_ports") or None,
        vlan_aware=bool(raw.get("bridge_vlan_aware", 0)),
        comments=raw.get("comments") or None,
        datacenter_id=dc_id,
    )


async def get_bridges(
    dc: ProxmoxDatacenterOut,
    password: str,
    node_name: str | None = None,
) -> list[ProxmoxBridgeOut]:
    client = await create_client(dc.host, dc.username, password, port=dc.port, verify_ssl=dc.verify_ssl)
    raw_nodes = await client.nodes()
    targets = [n["node"] for n in (raw_nodes or [])]
    if node_name:
        targets = [n for n in targets if n == node_name]

    result: list[ProxmoxBridgeOut] = []
    for node in targets:
        try:
            ifaces = await client.get(f"/nodes/{node}/network")
            for raw in (ifaces or []):
                if raw.get("type") in _SKIP_TYPES:
                    continue
                result.append(_raw_to_bridge(raw, node, dc.id))
        except Exception as exc:
            logger.warning("Could not fetch network for node %s: %s", node, exc)
    return result


async def get_bridge(
    dc: ProxmoxDatacenterOut,
    password: str,
    node: str,
    iface: str,
) -> ProxmoxBridgeOut:
    client = await create_client(dc.host, dc.username, password, port=dc.port, verify_ssl=dc.verify_ssl)
    raw = await client.get(f"/nodes/{node}/network/{iface}")
    raw["iface"] = iface
    return _raw_to_bridge(raw, node, dc.id)


async def create_bridge(
    dc: ProxmoxDatacenterOut,
    password: str,
    payload: ProxmoxBridgeCreate,
) -> dict:
    client = await create_client(dc.host, dc.username, password, port=dc.port, verify_ssl=dc.verify_ssl)
    data: dict = {"iface": payload.iface, "type": payload.type, "autostart": 1}
    if payload.cidr:          data["cidr"]             = payload.cidr
    if payload.gateway:       data["gateway"]          = payload.gateway
    if payload.bridge_ports:  data["bridge_ports"]     = payload.bridge_ports
    if payload.vlan_aware:    data["bridge_vlan_aware"] = 1
    if payload.comments:      data["comments"]         = payload.comments

    result = await client.post(f"/nodes/{payload.node}/network", **data)
    if payload.apply:
        apply_result = await client.put(f"/nodes/{payload.node}/network")
        return {"created": result, "applied": apply_result}
    return {"created": result, "applied": None}


async def update_bridge(
    dc: ProxmoxDatacenterOut,
    password: str,
    node: str,
    iface: str,
    payload: ProxmoxBridgeUpdate,
) -> dict:
    client = await create_client(dc.host, dc.username, password, port=dc.port, verify_ssl=dc.verify_ssl)

    # Fetch current interface to know its type — only send params valid for that type
    current = await client.get(f"/nodes/{node}/network/{iface}")
    iface_type = (current or {}).get("type", "")
    is_bridge = iface_type in ("bridge", "OVSBridge")

    data: dict = {}
    to_delete: list[str] = []  # fields to clear via Proxmox 'delete' param

    if payload.autostart is not None:
        data["autostart"] = 1 if payload.autostart else 0

    if payload.comments is not None:
        if payload.comments.strip():
            data["comments"] = payload.comments.strip()
        else:
            to_delete.append("comments")

    # IP / routing — valid for bridge and eth types
    if payload.cidr is not None:
        if payload.cidr.strip():
            data["cidr"] = payload.cidr.strip()
        else:
            to_delete.append("cidr")

    if payload.gateway is not None:
        if payload.gateway.strip():
            data["gateway"] = payload.gateway.strip()
        else:
            to_delete.append("gateway")

    # Bridge-specific params — only send when the interface is actually a bridge
    if is_bridge:
        if payload.bridge_ports is not None:
            if payload.bridge_ports.strip():
                data["bridge_ports"] = payload.bridge_ports.strip()
            else:
                to_delete.append("bridge_ports")

        if payload.vlan_aware is not None:
            if payload.vlan_aware:
                data["bridge_vlan_aware"] = 1
            else:
                to_delete.append("bridge_vlan_aware")

    if to_delete:
        data["delete"] = ",".join(to_delete)

    if not data:
        return {"updated": None, "applied": None, "note": "Nothing to update"}

    result = await client.put(f"/nodes/{node}/network/{iface}", **data)
    if payload.apply:
        apply_result = await client.put(f"/nodes/{node}/network")
        return {"updated": result, "applied": apply_result}
    return {"updated": result, "applied": None}


async def delete_bridge(
    dc: ProxmoxDatacenterOut,
    password: str,
    node: str,
    iface: str,
    apply: bool = True,
) -> dict:
    client = await create_client(dc.host, dc.username, password, port=dc.port, verify_ssl=dc.verify_ssl)
    result = await client.delete(f"/nodes/{node}/network/{iface}")
    if apply:
        apply_result = await client.put(f"/nodes/{node}/network")
        return {"deleted": result, "applied": apply_result}
    return {"deleted": result, "applied": None}


async def apply_network(dc: ProxmoxDatacenterOut, password: str, node: str) -> dict:
    client = await create_client(dc.host, dc.username, password, port=dc.port, verify_ssl=dc.verify_ssl)
    result = await client.put(f"/nodes/{node}/network")
    return {"applied": result}


async def revert_network(dc: ProxmoxDatacenterOut, password: str, node: str) -> dict:
    client = await create_client(dc.host, dc.username, password, port=dc.port, verify_ssl=dc.verify_ssl)
    result = await client.delete(f"/nodes/{node}/network")
    return {"reverted": result}
