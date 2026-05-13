"""
DB CRUD for Proxmox datacenters (table: infra.proxmox_datacenters).
Follows the same psycopg2 / get_conn() pattern as cluster_store.py.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import List, Optional

from psycopg2.extras import RealDictCursor

from models.proxmox import ProxmoxDatacenterCreate, ProxmoxDatacenterOut
from services.database import get_conn

logger = logging.getLogger(__name__)


# ── Row → model ────────────────────────────────────────────────────────────────

_SELECT = """
    id, name, host, port, username, verify_ssl, status, cluster_name,
    node_count, default_vm_storage, default_iso_storage, template_vmid,
    created_at, updated_at
"""

def _row_to_out(row: dict) -> ProxmoxDatacenterOut:
    return ProxmoxDatacenterOut(
        id=row["id"],
        name=row["name"],
        host=row["host"],
        port=row["port"],
        username=row["username"],
        verify_ssl=bool(row["verify_ssl"]),
        status=row["status"],
        cluster_name=row.get("cluster_name"),
        node_count=row.get("node_count") or 0,
        default_vm_storage=row.get("default_vm_storage"),
        default_iso_storage=row.get("default_iso_storage"),
        template_vmid=row.get("template_vmid"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ── CRUD ───────────────────────────────────────────────────────────────────────

def create(req: ProxmoxDatacenterCreate) -> ProxmoxDatacenterOut:
    """Insert a new datacenter record and return it (without the password)."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO infra.proxmox_datacenters
                    (name, host, port, username, password, verify_ssl)
                VALUES
                    (%(name)s, %(host)s, %(port)s, %(username)s, %(password)s, %(verify_ssl)s)
                RETURNING id, name, host, port, username, verify_ssl, status, cluster_name,
                          node_count, created_at, updated_at
                """,
                {
                    "name":       req.name,
                    "host":       req.host,
                    "port":       req.port,
                    "username":   req.username,
                    "password":   req.password,
                    "verify_ssl": req.verify_ssl,
                },
            )
            row = cur.fetchone()
    logger.info("Proxmox datacenter registered: %s (%s)", req.name, row["id"])
    return _row_to_out(dict(row))


def list_all() -> List[ProxmoxDatacenterOut]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(f"SELECT {_SELECT} FROM infra.proxmox_datacenters ORDER BY created_at")
            rows = cur.fetchall()
    return [_row_to_out(dict(r)) for r in rows]


def get(dc_id: str) -> ProxmoxDatacenterOut:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"SELECT {_SELECT} FROM infra.proxmox_datacenters WHERE id = %s",
                (dc_id,),
            )
            row = cur.fetchone()
    if not row:
        raise KeyError(f"Proxmox datacenter '{dc_id}' not found")
    return _row_to_out(dict(row))


def update_storage_config(
    dc_id: str,
    default_vm_storage: Optional[str],
    default_iso_storage: Optional[str],
    template_vmid: Optional[int] = None,
) -> ProxmoxDatacenterOut:
    """Persist storage pool names and optional cloud-init template VMID."""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"""
                UPDATE infra.proxmox_datacenters
                SET default_vm_storage  = %s,
                    default_iso_storage = %s,
                    template_vmid       = COALESCE(%s, template_vmid),
                    updated_at          = NOW()
                WHERE id = %s
                RETURNING {_SELECT}
                """,
                (default_vm_storage, default_iso_storage, template_vmid, dc_id),
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        raise KeyError(f"Proxmox datacenter '{dc_id}' not found")
    logger.info("Storage config updated for datacenter %s: vm=%s iso=%s template=%s",
                dc_id, default_vm_storage, default_iso_storage, template_vmid)
    return _row_to_out(dict(row))


def get_password(dc_id: str) -> str:
    """Fetch the stored password for reconnection — NOT exposed via API."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT password FROM infra.proxmox_datacenters WHERE id = %s",
                (dc_id,),
            )
            row = cur.fetchone()
    if not row:
        raise KeyError(f"Proxmox datacenter '{dc_id}' not found")
    return row[0]


def delete(dc_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM infra.proxmox_datacenters WHERE id = %s RETURNING id",
                (dc_id,),
            )
            deleted = cur.fetchone()
    if not deleted:
        return False
    logger.info("Proxmox datacenter deleted: %s", dc_id)
    return True


def update_status(
    dc_id: str,
    status: str,
    cluster_name: Optional[str] = None,
    node_count: Optional[int] = None,
) -> None:
    fields = {
        "status":     status,
        "updated_at": datetime.utcnow(),
        "id":         dc_id,
    }
    set_parts = ["status = %(status)s", "updated_at = %(updated_at)s"]

    if cluster_name is not None:
        fields["cluster_name"] = cluster_name
        set_parts.append("cluster_name = %(cluster_name)s")
    if node_count is not None:
        fields["node_count"] = node_count
        set_parts.append("node_count = %(node_count)s")

    sql = f"UPDATE infra.proxmox_datacenters SET {', '.join(set_parts)} WHERE id = %(id)s"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, fields)
