"""
Access control service — manages cluster, VM, and GitLab access assignments
in the platform's own PostgreSQL database. Acts as the source of truth for
access mapping regardless of whether Keycloak / Teleport are available.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from psycopg2.extras import RealDictCursor

from services.database import get_conn

logger = logging.getLogger(__name__)


# ── Cluster Access ─────────────────────────────────────────────────────────────

def assign_cluster_access(
    user_id: str,
    username: str,
    cluster_id: str,
    cluster_name: str,
    allowed_namespaces: List[str],
    k8s_role: str,
) -> Dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO k8s.access_cluster_assignments
                    (user_id, username, cluster_id, cluster_name,
                     allowed_namespaces, k8s_role)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, cluster_id) DO UPDATE SET
                    username          = EXCLUDED.username,
                    cluster_name      = EXCLUDED.cluster_name,
                    allowed_namespaces = EXCLUDED.allowed_namespaces,
                    k8s_role          = EXCLUDED.k8s_role,
                    updated_at        = NOW()
                RETURNING *
                """,
                (
                    user_id,
                    username,
                    cluster_id,
                    cluster_name,
                    json.dumps(allowed_namespaces),
                    k8s_role,
                ),
            )
            row = dict(cur.fetchone())
    return _parse_cluster_row(row)


def list_cluster_assignments(
    user_id: Optional[str] = None,
    cluster_id: Optional[str] = None,
) -> List[Dict]:
    filters = []
    params: List[Any] = []
    if user_id:
        filters.append("user_id = %s")
        params.append(user_id)
    if cluster_id:
        filters.append("cluster_id = %s")
        params.append(cluster_id)
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"SELECT * FROM k8s.access_cluster_assignments {where} ORDER BY created_at DESC",
                params,
            )
            return [_parse_cluster_row(dict(r)) for r in cur.fetchall()]


def revoke_cluster_access(user_id: str, cluster_id: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM k8s.access_cluster_assignments WHERE user_id=%s AND cluster_id=%s",
                (user_id, cluster_id),
            )
            return cur.rowcount > 0


def _parse_cluster_row(row: Dict) -> Dict:
    ns = row.get("allowed_namespaces", "[]")
    if isinstance(ns, str):
        try:
            row["allowed_namespaces"] = json.loads(ns)
        except Exception:
            row["allowed_namespaces"] = []
    if row.get("created_at"):
        row["created_at"] = str(row["created_at"])
    if row.get("updated_at"):
        row["updated_at"] = str(row["updated_at"])
    return row


# ── VM Access ─────────────────────────────────────────────────────────────────

def assign_vm_access(
    user_id: str,
    username: str,
    vm_name: str,
    vm_host: str,
    environment: str,
    access_level: str,
    ssh_user: Optional[str] = "ubuntu",
    teleport_role: Optional[str] = None,
) -> Dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO k8s.access_vm_assignments
                    (user_id, username, vm_name, vm_host, environment,
                     access_level, ssh_user, teleport_role)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, vm_name) DO UPDATE SET
                    username      = EXCLUDED.username,
                    vm_host       = EXCLUDED.vm_host,
                    environment   = EXCLUDED.environment,
                    access_level  = EXCLUDED.access_level,
                    ssh_user      = EXCLUDED.ssh_user,
                    teleport_role = EXCLUDED.teleport_role,
                    updated_at    = NOW()
                RETURNING *
                """,
                (
                    user_id, username, vm_name, vm_host,
                    environment, access_level, ssh_user, teleport_role,
                ),
            )
            row = dict(cur.fetchone())
    return _parse_ts(row)


def list_vm_assignments(
    user_id: Optional[str] = None,
    environment: Optional[str] = None,
) -> List[Dict]:
    filters = []
    params: List[Any] = []
    if user_id:
        filters.append("user_id = %s")
        params.append(user_id)
    if environment:
        filters.append("environment = %s")
        params.append(environment)
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"SELECT * FROM k8s.access_vm_assignments {where} ORDER BY created_at DESC",
                params,
            )
            return [_parse_ts(dict(r)) for r in cur.fetchall()]


def revoke_vm_access(user_id: str, vm_name: str) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM k8s.access_vm_assignments WHERE user_id=%s AND vm_name=%s",
                (user_id, vm_name),
            )
            return cur.rowcount > 0


# ── GitLab Access ─────────────────────────────────────────────────────────────

def assign_gitlab_access(
    user_id: str,
    username: str,
    gitlab_user_id: Optional[int],
    project_id: int,
    project_name: str,
    project_url: Optional[str],
    access_level: str,
    access_level_int: int,
) -> Dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO k8s.access_gitlab_assignments
                    (user_id, username, gitlab_user_id, project_id, project_name,
                     project_url, access_level, access_level_int)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, project_id) DO UPDATE SET
                    username         = EXCLUDED.username,
                    gitlab_user_id   = EXCLUDED.gitlab_user_id,
                    project_name     = EXCLUDED.project_name,
                    project_url      = EXCLUDED.project_url,
                    access_level     = EXCLUDED.access_level,
                    access_level_int = EXCLUDED.access_level_int,
                    updated_at       = NOW()
                RETURNING *
                """,
                (
                    user_id, username, gitlab_user_id, project_id,
                    project_name, project_url, access_level, access_level_int,
                ),
            )
            row = dict(cur.fetchone())
    return _parse_ts(row)


def list_gitlab_assignments(
    user_id: Optional[str] = None,
    project_id: Optional[int] = None,
) -> List[Dict]:
    filters = []
    params: List[Any] = []
    if user_id:
        filters.append("user_id = %s")
        params.append(user_id)
    if project_id:
        filters.append("project_id = %s")
        params.append(project_id)
    where = f"WHERE {' AND '.join(filters)}" if filters else ""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"SELECT * FROM k8s.access_gitlab_assignments {where} ORDER BY created_at DESC",
                params,
            )
            return [_parse_ts(dict(r)) for r in cur.fetchall()]


def revoke_gitlab_access(user_id: str, project_id: int) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM k8s.access_gitlab_assignments WHERE user_id=%s AND project_id=%s",
                (user_id, project_id),
            )
            return cur.rowcount > 0


# ── Counters ──────────────────────────────────────────────────────────────────

def count_assignments() -> Dict[str, int]:
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM k8s.access_cluster_assignments")
                clusters = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM k8s.access_vm_assignments")
                vms = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM k8s.access_gitlab_assignments")
                gitlab = cur.fetchone()[0]
        return {"clusters": clusters, "vms": vms, "gitlab": gitlab}
    except Exception:
        return {"clusters": 0, "vms": 0, "gitlab": 0}


# ── Helpers ────────────────────────────────────────────────────────────────────

def _parse_ts(row: Dict) -> Dict:
    for k in ("created_at", "updated_at"):
        if row.get(k):
            row[k] = str(row[k])
    return row
