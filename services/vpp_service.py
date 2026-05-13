"""
VPP network automation service.

Communicates with the VPP REST API (Go service) via HTTP.
No SSH — all VPP and host commands are sent through the API.

API base: settings.vpp_api_url  (e.g. http://172.16.16.104:8080)
Auth:     X-API-Key header       (settings.vpp_api_key)
"""
from __future__ import annotations

import logging
from typing import Optional

import httpx

from services.database import get_conn
from psycopg2.extras import RealDictCursor

logger = logging.getLogger(__name__)


# ── HTTP client ────────────────────────────────────────────────────────────────

def _api_url() -> str:
    from core.config import settings
    return settings.vpp_api_url.rstrip("/")


def _headers() -> dict:
    from core.config import settings
    return {"X-API-Key": settings.vpp_api_key, "Content-Type": "application/json"}


async def _get(path: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(f"{_api_url()}{path}", headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def _post(path: str, body: dict) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(f"{_api_url()}{path}", headers=_headers(), json=body)
        resp.raise_for_status()
        return resp.json()


async def _delete(path: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.delete(f"{_api_url()}{path}", headers=_headers())
        resp.raise_for_status()
        return resp.json()


async def vpp_exec(commands: list[dict]) -> dict:
    """
    Execute an ordered list of VPP or shell commands.
    Each command: {"type": "vpp"|"shell", "cmd": "..."}
    """
    return await _post("/api/vpp/exec", {"commands": commands})


# ── VPP node store (kept for backward compat — host is now the API host) ───────

def list_vpp_nodes() -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM infra.vpp_nodes ORDER BY name")
            return [dict(r) for r in cur.fetchall()]


def get_vpp_node(node_id: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM infra.vpp_nodes WHERE id = %s", (node_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def create_vpp_node(name: str, host: str, password: str = "", container: str = "", port: int = 8080, username: str = "") -> dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO infra.vpp_nodes (name, host, port, username, password, vpp_container)
                VALUES (%s, %s, %s, %s, %s, %s) RETURNING *
                """,
                (name, host, port, username, password, container),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def seed_vpp_node():
    """Ensure a VPP node record exists for the configured API endpoint."""
    from core.config import settings
    if not settings.vpp_api_url:
        return

    import urllib.parse
    host = urllib.parse.urlparse(settings.vpp_api_url).hostname or "172.16.16.104"

    nodes = list_vpp_nodes()
    existing = next((n for n in nodes if n.get("host") == host), None)
    if existing:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE infra.vpp_nodes SET password = %s, updated_at = NOW() WHERE id = %s",
                    (settings.vpp_api_key, existing["id"]),
                )
            conn.commit()
    else:
        create_vpp_node(
            name="VPP Hub",
            host=host,
            password=settings.vpp_api_key,
        )


def delete_vpp_node(node_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM infra.vpp_nodes WHERE id = %s", (node_id,))
            ok = cur.rowcount > 0
        conn.commit()
    return ok


def update_vpp_node_status(node_id: str, status: str) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE infra.vpp_nodes SET status = %s, updated_at = NOW() WHERE id = %s",
                (status, node_id),
            )
        conn.commit()


async def test_node_connection(node: dict) -> tuple[bool, str]:
    """Health-check the VPP API."""
    try:
        data = await _get("/api/health")
        if data.get("status") == "ok":
            return True, data.get("version", "ok")
        return False, data.get("status", "unknown")
    except Exception as exc:
        return False, str(exc)


# ── VRF store ──────────────────────────────────────────────────────────────────

def list_vrfs(node_id: str) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM infra.vpp_vrfs WHERE node_id = %s ORDER BY vxlan_id",
                (node_id,),
            )
            return [dict(r) for r in cur.fetchall()]


def get_vrf(vrf_id: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM infra.vpp_vrfs WHERE id = %s", (vrf_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def create_vrf_record(node_id: str, name: str, vxlan_id: int, ip_prefix: str, gateway_ip: str) -> dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO infra.vpp_vrfs
                    (node_id, name, vxlan_id, ip_prefix, gateway_ip, status)
                VALUES (%s, %s, %s, %s, %s, 'creating')
                RETURNING *
                """,
                (node_id, name, vxlan_id, ip_prefix, gateway_ip),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def update_vrf(vrf_id: str, **fields) -> dict:
    if not fields:
        return get_vrf(vrf_id)
    clauses = ", ".join(f"{k} = %({k})s" for k in fields)
    fields["id"] = vrf_id
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"UPDATE infra.vpp_vrfs SET {clauses}, updated_at = NOW() WHERE id = %(id)s RETURNING *",
                fields,
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else {}


def delete_vrf_record(vrf_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM infra.vpp_vrfs WHERE id = %s", (vrf_id,))
            ok = cur.rowcount > 0
        conn.commit()
    return ok


# ── VRF provisioning ───────────────────────────────────────────────────────────

async def provision_vrf(node: dict, vrf_id: str, vxlan_id: int, ip_prefix: str, gateway_ip: str) -> dict:
    """Create a full VRF via the VPP API."""
    import ipaddress
    try:
        prefix_len = ipaddress.IPv4Network(ip_prefix, strict=False).prefixlen
    except ValueError:
        prefix_len = 24

    try:
        resp = await _post("/api/vpp/vrf", {
            "vrf_id":           vxlan_id,
            "tap_host_if_name": f"tap{vxlan_id}",
            "bvi_ip":           f"{gateway_ip}/{prefix_len}",
        })
        vrf_data = resp.get("vrf", {})
        errors   = [r["output"] for r in resp.get("results", []) if not r.get("ok")]
        status   = "active" if resp.get("success") else "error"

        update_vrf(
            vrf_id,
            vpp_tap_iface=vrf_data.get("tap_vpp_iface"),
            vpp_bvi_iface=vrf_data.get("bvi_iface"),
            host_tap_name=vrf_data.get("tap_host_if_name"),
            status=status,
            error_message="; ".join(errors) if errors else None,
        )
        logger.info("VRF vxlan_id=%d status=%s", vxlan_id, status)
        return {"vrf": vrf_data, "errors": errors}

    except Exception as exc:
        logger.error("VRF provision failed vxlan_id=%d: %s", vxlan_id, exc)
        update_vrf(vrf_id, status="error", error_message=str(exc))
        raise


async def deprovision_vrf(node: dict, vrf: dict) -> list[str]:
    """Delete a VRF via the VPP API."""
    try:
        resp = await _delete(f"/api/vpp/vrf/{vrf['vxlan_id']}")
        errors = [r["output"] for r in resp.get("results", []) if not r.get("ok")]
        return errors
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return []   # already gone
        return [str(exc)]
    except Exception as exc:
        return [str(exc)]


async def add_cross_route(node: dict, vrf_from: dict, vrf_to: dict) -> list[str]:
    """Add bidirectional IP routes between two VRFs."""
    import ipaddress
    errors = []
    try:
        net_from = str(ipaddress.IPv4Network(vrf_from["ip_prefix"], strict=False))
        net_to   = str(ipaddress.IPv4Network(vrf_to["ip_prefix"],   strict=False))
    except ValueError:
        net_from = vrf_from["ip_prefix"]
        net_to   = vrf_to["ip_prefix"]

    bvi_from = vrf_from.get("vpp_bvi_iface", "")
    bvi_to   = vrf_to.get("vpp_bvi_iface", "")

    if not bvi_from or not bvi_to:
        return ["BVI interfaces not provisioned yet"]

    cmds = [
        {"type": "vpp", "cmd": f"ip route add {net_to} table {vrf_from['vxlan_id']} via {vrf_to['gateway_ip']}"},
        {"type": "vpp", "cmd": f"ip route add {net_from} table {vrf_to['vxlan_id']} via {vrf_from['gateway_ip']}"},
        {"type": "vpp", "cmd": f"set interface promiscuous on {bvi_from}"},
        {"type": "vpp", "cmd": f"set interface promiscuous on {bvi_to}"},
    ]
    try:
        resp = await vpp_exec(cmds)
        errors = [r["output"] for r in resp.get("results", []) if not r.get("ok")]
    except Exception as exc:
        errors.append(str(exc))

    return errors


# ── VPC store ──────────────────────────────────────────────────────────────────

def list_vpcs(datacenter_id: Optional[str] = None, node_id: Optional[str] = None) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if datacenter_id:
                cur.execute(
                    "SELECT v.*, d.name AS datacenter_name FROM infra.vpcs v "
                    "LEFT JOIN infra.proxmox_datacenters d ON d.id = v.datacenter_id "
                    "WHERE v.datacenter_id = %s ORDER BY v.created_at DESC",
                    (datacenter_id,),
                )
            elif node_id:
                cur.execute(
                    "SELECT v.*, d.name AS datacenter_name FROM infra.vpcs v "
                    "LEFT JOIN infra.proxmox_datacenters d ON d.id = v.datacenter_id "
                    "WHERE v.node_id = %s ORDER BY v.created_at DESC",
                    (node_id,),
                )
            else:
                cur.execute(
                    "SELECT v.*, d.name AS datacenter_name FROM infra.vpcs v "
                    "LEFT JOIN infra.proxmox_datacenters d ON d.id = v.datacenter_id "
                    "ORDER BY v.created_at DESC"
                )
            return [dict(r) for r in cur.fetchall()]


def get_vpc(vpc_id: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM infra.vpcs WHERE id = %s", (vpc_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def _next_bridge_domain_id(node_id: str) -> int:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(MAX(bridge_domain_id), 9) + 1 FROM infra.vpcs WHERE node_id = %s",
                (node_id,),
            )
            return cur.fetchone()[0]


def create_vpc_record(node_id: str, name: str, datacenter_id: Optional[str] = None, tags: str = "") -> dict:
    bd_id = _next_bridge_domain_id(node_id)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO infra.vpcs (node_id, datacenter_id, name, bridge_domain_id, tags, status)
                VALUES (%s, %s, %s, %s, %s, 'creating') RETURNING *
                """,
                (node_id, datacenter_id, name, bd_id, tags),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def update_vpc(vpc_id: str, **fields) -> dict:
    if not fields:
        return get_vpc(vpc_id)
    clauses = ", ".join(f"{k} = %({k})s" for k in fields)
    fields["id"] = vpc_id
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"UPDATE infra.vpcs SET {clauses}, updated_at = NOW() WHERE id = %(id)s RETURNING *",
                fields,
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else {}


def delete_vpc_record(vpc_id: str) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM infra.vpcs WHERE id = %s", (vpc_id,))
        conn.commit()


# ── VPC provisioning ───────────────────────────────────────────────────────────

async def provision_vpc(node: dict, vpc_id: str, bridge_domain_id: int) -> dict:
    """
    Create a VPC bridge domain via the VPP API.
    POST /api/vpp/vrf with vrf_id = bridge_domain_id.
    """
    try:
        resp = await _post("/api/vpp/vrf", {
            "vrf_id":           bridge_domain_id,
            "tap_host_if_name": f"tap{bridge_domain_id}",
        })
        vrf_data = resp.get("vrf", {})
        errors   = [r["output"] for r in resp.get("results", []) if not r.get("ok")]
        status   = "active" if resp.get("success") else "error"

        update_vpc(
            vpc_id,
            vpp_tap_iface=vrf_data.get("tap_vpp_iface"),
            vpp_bvi_iface=vrf_data.get("bvi_iface"),
            host_tap_name=vrf_data.get("tap_host_if_name"),
            status=status,
            error_message="; ".join(errors) if errors else None,
        )
        logger.info("VPC bd=%d tap=%s bvi=%s status=%s",
                    bridge_domain_id,
                    vrf_data.get("tap_vpp_iface"),
                    vrf_data.get("bvi_iface"),
                    status)
        return {"vrf": vrf_data, "errors": errors}

    except Exception as exc:
        logger.error("VPC provision failed bd=%d: %s", bridge_domain_id, exc)
        update_vpc(vpc_id, status="error", error_message=str(exc))
        raise


async def deprovision_vpc(node: dict, vpc: dict) -> list[str]:
    """Delete the VPC bridge domain via the VPP API."""
    bd_id = vpc["bridge_domain_id"]
    try:
        resp = await _delete(f"/api/vpp/vrf/{bd_id}")
        return [r["output"] for r in resp.get("results", []) if not r.get("ok")]
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return []
        return [str(exc)]
    except Exception as exc:
        return [str(exc)]


async def provision_private_network(node: dict, vpc: dict, subnet: dict) -> dict:
    """
    Assign the BVI IP in VPP for a new private network subnet.
    Shell commands (vxlan/bridge) are best-effort — they may fail if the VPP API
    runs in a separate network namespace from VPP (containerised setup).
    The VPP IP assignment is the critical operation.
    """
    bd_id    = vpc["bridge_domain_id"]
    bvi      = vpc.get("vpp_bvi_iface")
    host_tap = vpc.get("host_tap_name") or f"tap{bd_id}"
    gateway  = subnet.get("gateway")
    cidr     = subnet.get("cidr")
    errors: list[str] = []

    cmds: list[dict] = []

    # Critical: assign gateway IP to the BVI in VPP
    if gateway and cidr and bvi:
        prefix_len = cidr.split("/")[1]
        cmds.append({"type": "vpp", "cmd": f"set interface ip address {bvi} {gateway}/{prefix_len}"})

    # Best-effort: host-side VXLAN + bridge (may not work in containerised setups)
    cmds += [
        {"type": "shell", "cmd": f"ip link add vxlan{bd_id} type vxlan id {bd_id} 2>/dev/null || true"},
        {"type": "shell", "cmd": f"ip link set vxlan{bd_id} up 2>/dev/null || true"},
        {"type": "shell", "cmd": f"ip link add br{bd_id} type bridge 2>/dev/null || true"},
        {"type": "shell", "cmd": f"ip link set br{bd_id} up 2>/dev/null || true"},
        {"type": "shell", "cmd": f"ip link set vxlan{bd_id} master br{bd_id} 2>/dev/null || true"},
        {"type": "shell", "cmd": f"ip link set {host_tap} master br{bd_id} 2>/dev/null || true"},
        {"type": "shell", "cmd": f"ip link set {host_tap} up 2>/dev/null || true"},
    ]

    try:
        resp = await vpp_exec(cmds)
        for r in resp.get("results", []):
            if not r.get("ok"):
                if r.get("type") == "vpp":
                    errors.append(f"VPP: {r.get('command','?')}: {r.get('output','')}")
                else:
                    logger.warning("Private network shell cmd failed (non-fatal — namespace issue?): %s → %s",
                                   r.get("command"), r.get("output"))
    except Exception as exc:
        errors.append(str(exc))

    return {"errors": errors}


# ── External Gateways ─────────────────────────────────────────────────────────

def list_external_gateways() -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT e.*, v.name AS vpc_name FROM infra.external_gateways e "
                "LEFT JOIN infra.vpcs v ON v.id = e.vpc_id ORDER BY e.created_at DESC"
            )
            return [dict(r) for r in cur.fetchall()]


def get_external_gateway(egw_id: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM infra.external_gateways WHERE id = %s", (egw_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def create_external_gateway_record(vpc_id: str, datacenter_id: str, zone_name: str, p2p_cidr: str) -> dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO infra.external_gateways (vpc_id, datacenter_id, zone_name, p2p_cidr, status)
                VALUES (%s, %s, %s, %s, 'creating') RETURNING *
                """,
                (vpc_id, datacenter_id, zone_name, p2p_cidr),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def update_external_gateway(egw_id: str, **fields) -> dict:
    if not fields:
        return get_external_gateway(egw_id)
    clauses = ", ".join(f"{k} = %({k})s" for k in fields)
    fields["id"] = egw_id
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"UPDATE infra.external_gateways SET {clauses}, updated_at = NOW() WHERE id = %(id)s RETURNING *",
                fields,
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else {}


async def provision_external_gateway(node: dict, vpc: dict, egw: dict) -> dict:
    """
    Internet Gateway: delegates entirely to POST /api/vpp/egw/{vrf_id}.

    The Go API handles all VPP commands + host-side config in one atomic call
    (runs with network_mode: host so shell commands reach the host namespace).
    """
    bd_id = vpc["bridge_domain_id"]
    errors: list[str] = []
    vpp_tap: str | None = None
    host_intf = f"egw{bd_id}"

    try:
        resp = await _post(f"/api/vpp/egw/{bd_id}", {})
        vpp_tap = resp.get("egw_tap_vpp")
        if not resp.get("success"):
            failed = [r for r in resp.get("results", []) if not r.get("ok")]
            for r in failed:
                errors.append(f"{r.get('command')}: {r.get('output')}")
            logger.warning("EGW bd=%d completed with %d command failure(s)", bd_id, len(failed))
        else:
            logger.info("EGW bd=%d provisioned — VPP tap: %s", bd_id, vpp_tap)
    except Exception as exc:
        logger.error("EGW provision failed bd=%d: %s", bd_id, exc, exc_info=True)
        errors.append(str(exc))

    status = "error" if errors else "active"
    update_external_gateway(
        egw["id"],
        host_interface=host_intf,
        vpp_tap_interface=vpp_tap,
        status=status,
        error_message="; ".join(errors) if errors else None,
    )
    logger.info("EGW %s bd=%d vpp_tap=%s status=%s", egw["id"], bd_id, vpp_tap, status)
    return {"errors": errors}


async def deprovision_external_gateway(node: dict, vpc: dict, egw: dict) -> dict:
    """Tear down P2P TAP + NAT — delegates to DELETE /api/vpp/egw/{vrf_id}."""
    bd_id = vpc["bridge_domain_id"]
    errors: list[str] = []
    try:
        await _delete(f"/api/vpp/egw/{bd_id}")
        logger.info("EGW bd=%d deprovisioned", bd_id)
    except Exception as exc:
        logger.error("EGW deprovision failed bd=%d: %s", bd_id, exc, exc_info=True)
        errors.append(str(exc))
    return {"errors": errors}
