"""
IPAM service — race-condition-safe IP allocation using SELECT FOR UPDATE SKIP LOCKED.

All mutations run inside explicit transactions.
"""
from __future__ import annotations

import ipaddress
import logging
from typing import Optional

from psycopg2.extras import RealDictCursor

from services.database import get_conn

logger = logging.getLogger(__name__)


# ── VRFs (= Datacenters) ───────────────────────────────────────────────────────

def ensure_vrf_for_datacenter(dc_id: str, dc_name: str) -> str:
    """
    Get or create a VRF that represents a Proxmox datacenter.
    Uses the datacenter's ID as the VRF ID so lookups are O(1).
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id FROM ipam.vrfs WHERE id = %s", (dc_id,))
            row = cur.fetchone()
            if row:
                return row["id"]
            cur.execute(
                "INSERT INTO ipam.vrfs (id, name, description) VALUES (%s, %s, %s) "
                "ON CONFLICT (name) DO UPDATE SET description = EXCLUDED.description "
                "RETURNING id",
                (dc_id, dc_name, f"Datacenter: {dc_name}"),
            )
            result = cur.fetchone()
        conn.commit()
    return result["id"]


def create_vrf(name: str, description: str = "") -> dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO ipam.vrfs (name, description) VALUES (%s, %s) RETURNING *",
                (name, description),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def list_vrfs() -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM ipam.vrfs ORDER BY name")
            return [dict(r) for r in cur.fetchall()]


def delete_vrf(vrf_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ipam.vrfs WHERE id = %s", (vrf_id,))
            deleted = cur.rowcount > 0
        conn.commit()
    return deleted


# ── Subnets ────────────────────────────────────────────────────────────────────

def create_subnet(
    name: str,
    cidr: str,
    gateway: Optional[str] = None,
    vrf_id: Optional[str] = None,
    vpc_id: Optional[str] = None,
    vlan_id: Optional[int] = None,
    description: str = "",
    auto_populate: bool = True,
) -> dict:
    """Create a subnet and optionally pre-populate all usable IPs as 'available'."""
    net = ipaddress.IPv4Network(cidr, strict=False)

    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO ipam.subnets (name, cidr, gateway, vrf_id, vpc_id, vlan_id, description)
                VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *
                """,
                (name, str(net), gateway, vrf_id, vpc_id, vlan_id, description),
            )
            subnet = dict(cur.fetchone())

            if auto_populate:
                # Skip network address and broadcast; skip gateway
                skip = {str(net.network_address), str(net.broadcast_address)}
                if gateway:
                    skip.add(gateway)
                rows = [
                    (str(ip), subnet["id"])
                    for ip in net.hosts()
                    if str(ip) not in skip
                ]
                if rows:
                    cur.executemany(
                        "INSERT INTO ipam.ip_addresses (ip, subnet_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        rows,
                    )
                    logger.info("IPAM: populated %d IPs for subnet %s", len(rows), cidr)
        conn.commit()
    return subnet


def list_subnets_by_vpc(vpc_id: str) -> list[dict]:
    """Return subnets (private networks) linked to a specific VPC."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT s.*,
                       COUNT(i.id) FILTER (WHERE i.status = 'available') AS available_count,
                       COUNT(i.id) FILTER (WHERE i.status = 'used')      AS used_count,
                       COUNT(i.id) FILTER (WHERE i.status = 'reserved')  AS reserved_count,
                       COUNT(i.id)                                        AS total_count
                FROM ipam.subnets s
                LEFT JOIN ipam.ip_addresses i ON i.subnet_id = s.id
                WHERE s.vpc_id = %s
                GROUP BY s.id
                ORDER BY s.created_at DESC
            """, (vpc_id,))
            return [dict(r) for r in cur.fetchall()]


def suggest_cidr(vpc_id: str) -> str:
    """Suggest the next available /24 CIDR for a new private network in a VPC."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT cidr FROM ipam.subnets WHERE vpc_id = %s", (vpc_id,))
            used = {row[0] for row in cur.fetchall()}

    for third_octet in range(0, 256):
        candidate = f"192.168.{third_octet}.0/24"
        if candidate not in used:
            return candidate
    return "10.0.0.0/24"


def list_subnets() -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("""
                SELECT s.*,
                       v.name                                             AS datacenter_name,
                       COUNT(i.id) FILTER (WHERE i.status = 'available') AS available_count,
                       COUNT(i.id) FILTER (WHERE i.status = 'used')      AS used_count,
                       COUNT(i.id) FILTER (WHERE i.status = 'reserved')  AS reserved_count,
                       COUNT(i.id)                                        AS total_count
                FROM ipam.subnets s
                LEFT JOIN ipam.vrfs v ON v.id = s.vrf_id
                LEFT JOIN ipam.ip_addresses i ON i.subnet_id = s.id
                GROUP BY s.id, v.name
                ORDER BY v.name NULLS LAST, s.cidr
            """)
            return [dict(r) for r in cur.fetchall()]


def get_subnet(subnet_id: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM ipam.subnets WHERE id = %s", (subnet_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def get_ip(ip_id: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM ipam.ip_addresses WHERE id = %s", (ip_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def delete_subnet(subnet_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ipam.subnets WHERE id = %s", (subnet_id,))
            deleted = cur.rowcount > 0
        conn.commit()
    return deleted


# ── IP addresses ───────────────────────────────────────────────────────────────

def list_ips(subnet_id: str, status: Optional[str] = None) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if status:
                cur.execute(
                    "SELECT * FROM ipam.ip_addresses WHERE subnet_id = %s AND status = %s ORDER BY ip",
                    (subnet_id, status),
                )
            else:
                cur.execute(
                    "SELECT * FROM ipam.ip_addresses WHERE subnet_id = %s ORDER BY ip",
                    (subnet_id,),
                )
            return [dict(r) for r in cur.fetchall()]


def get_available_ips(subnet_id: str, limit: int = 50) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, ip FROM ipam.ip_addresses
                WHERE subnet_id = %s AND status = 'available'
                ORDER BY ip LIMIT %s
                """,
                (subnet_id, limit),
            )
            return [dict(r) for r in cur.fetchall()]


def reserve_ip(ip_id: str, instance_id: str) -> dict:
    """
    Reserve a specific IP.
    Uses SELECT FOR UPDATE to lock the row and prevent concurrent reservation.
    Raises RuntimeError if IP is not available.
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # Lock the row
            cur.execute(
                "SELECT id, ip, status FROM ipam.ip_addresses WHERE id = %s FOR UPDATE",
                (ip_id,),
            )
            row = cur.fetchone()
            if not row:
                raise RuntimeError(f"IP record '{ip_id}' not found")
            if row["status"] != "available":
                raise RuntimeError(
                    f"IP {row['ip']} is not available (status={row['status']})"
                )
            cur.execute(
                """
                UPDATE ipam.ip_addresses
                SET status = 'reserved', instance_id = %s, reserved_at = NOW()
                WHERE id = %s
                RETURNING id, ip, status, instance_id, reserved_at
                """,
                (instance_id, ip_id),
            )
            updated = dict(cur.fetchone())
        conn.commit()
    logger.info("IPAM: reserved %s for instance %s", updated["ip"], instance_id)
    return updated


def reserve_next_available(subnet_id: str, instance_id: str) -> dict:
    """
    Auto-pick and reserve the first available IP in a subnet.
    Uses SELECT FOR UPDATE SKIP LOCKED to handle concurrent requests safely.
    """
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, ip FROM ipam.ip_addresses
                WHERE subnet_id = %s AND status = 'available'
                ORDER BY ip
                LIMIT 1
                FOR UPDATE SKIP LOCKED
                """,
                (subnet_id,),
            )
            row = cur.fetchone()
            if not row:
                raise RuntimeError(f"No available IPs in subnet '{subnet_id}'")

            cur.execute(
                """
                UPDATE ipam.ip_addresses
                SET status = 'reserved', instance_id = %s, reserved_at = NOW()
                WHERE id = %s
                RETURNING id, ip, status, instance_id, reserved_at
                """,
                (instance_id, row["id"]),
            )
            updated = dict(cur.fetchone())
        conn.commit()
    logger.info("IPAM: auto-reserved %s for instance %s", updated["ip"], instance_id)
    return updated


def allocate_ip(ip_id: str, instance_id: str) -> dict:
    """Mark a reserved IP as fully used (after VM is running)."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE ipam.ip_addresses
                SET status = 'used', instance_id = %s, allocated_at = NOW()
                WHERE id = %s AND status = 'reserved'
                RETURNING id, ip, status
                """,
                (instance_id, ip_id),
            )
            row = cur.fetchone()
            if not row:
                raise RuntimeError(f"IP '{ip_id}' is not in reserved state")
            updated = dict(row)
        conn.commit()
    logger.info("IPAM: allocated %s to instance %s", updated["ip"], instance_id)
    return updated


def release_ip_by_address(ip_address: str) -> None:
    """Release an IP back to available using its address (fallback when id is unknown)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ipam.ip_addresses
                SET status = 'available', instance_id = NULL,
                    reserved_at = NULL, allocated_at = NULL, hostname = NULL
                WHERE ip = %s AND status != 'available'
                """,
                (ip_address,),
            )
        conn.commit()
    logger.info("IPAM: released %s (by address)", ip_address)


def release_ip(ip_id: str) -> dict:
    """Release an IP back to available (called on VM creation failure or deletion)."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE ipam.ip_addresses
                SET status = 'available', instance_id = NULL,
                    reserved_at = NULL, allocated_at = NULL, hostname = NULL
                WHERE id = %s
                RETURNING id, ip, status
                """,
                (ip_id,),
            )
            row = cur.fetchone()
            if not row:
                raise RuntimeError(f"IP record '{ip_id}' not found")
            updated = dict(row)
        conn.commit()
    logger.info("IPAM: released %s", updated["ip"])
    return updated
