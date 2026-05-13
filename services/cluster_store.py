"""
Cluster registry backed by PostgreSQL (schema: k8s, table: k8s.clusters).
Thread-safe singleton — same public interface as the old JSON store.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime
from typing import Dict, List, Optional

import psycopg2
from psycopg2.extras import RealDictCursor

from models.cluster import (
    AccessMethod,
    ClusterRecord,
    ClusterRegisterRequest,
    ClusterStatus,
    ClusterUpdateRequest,
    SSHProxyConfig,
)
from services.database import get_conn, json_dumps

logger = logging.getLogger(__name__)


# ── Row → ClusterRecord ────────────────────────────────────────────────────────

def _row_to_record(row: dict) -> ClusterRecord:
    ssh_raw = row.get("ssh_proxy")
    ssh_proxy = SSHProxyConfig(**ssh_raw) if isinstance(ssh_raw, dict) else None

    tags_raw = row.get("tags") or {}
    tags = tags_raw if isinstance(tags_raw, dict) else json.loads(tags_raw)

    return ClusterRecord(
        id=row["id"],
        name=row["name"],
        display_name=row.get("display_name"),
        provider=row.get("provider"),
        region=row.get("region"),
        access_method=AccessMethod(row["access_method"]),
        status=ClusterStatus(row.get("status", "unknown")),
        k8s_version=row.get("k8s_version"),
        node_count=row.get("node_count"),
        cluster_cidr=row.get("cluster_cidr"),
        service_cidr=row.get("service_cidr"),
        api_server=row.get("api_server"),
        prometheus_url=row.get("prometheus_url"),
        prometheus_skip_tls=bool(row.get("prometheus_skip_tls", False)),
        kubeconfig_path=row.get("kubeconfig_path"),
        kubeconfig_content=row.get("kubeconfig_content"),
        sa_token=row.get("sa_token"),
        ca_cert=row.get("ca_cert"),
        ssh_proxy=ssh_proxy,
        tags=tags,
        created_at=row.get("created_at") or datetime.utcnow(),
        last_seen=row.get("last_seen"),
    )


# ── Store ──────────────────────────────────────────────────────────────────────

class ClusterStore:
    _instance: Optional["ClusterStore"] = None
    _lock = threading.Lock()

    # ── Singleton ──────────────────────────────────────────────────────────────

    @classmethod
    def get_instance(cls) -> "ClusterStore":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
        return cls._instance

    # ── CRUD ───────────────────────────────────────────────────────────────────

    def register(self, req: ClusterRegisterRequest) -> ClusterRecord:
        cluster_id = str(uuid.uuid4())
        name = req.name.strip().lower().replace(" ", "-")

        ssh_json = json_dumps(req.ssh_proxy.model_dump()) if req.ssh_proxy else None
        tags_json = json_dumps(req.tags or {})

        try:
            with get_conn() as conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("""
                        INSERT INTO k8s.clusters (
                            id, name, display_name, provider, region,
                            access_method, status,
                            api_server, prometheus_url, prometheus_skip_tls,
                            kubeconfig_path, kubeconfig_content,
                            sa_token, ca_cert, ssh_proxy, tags
                        ) VALUES (
                            %(id)s, %(name)s, %(display_name)s, %(provider)s, %(region)s,
                            %(access_method)s, 'unknown',
                            %(api_server)s, %(prometheus_url)s, %(prometheus_skip_tls)s,
                            %(kubeconfig_path)s, %(kubeconfig_content)s,
                            %(sa_token)s, %(ca_cert)s, %(ssh_proxy)s, %(tags)s
                        )
                        RETURNING *
                    """, {
                        "id":                   cluster_id,
                        "name":                 name,
                        "display_name":         req.display_name or name,
                        "provider":             req.provider,
                        "region":               req.region,
                        "access_method":        req.access_method.value,
                        "api_server":           req.api_server,
                        "prometheus_url":       req.prometheus_url,
                        "prometheus_skip_tls":  req.prometheus_skip_tls,
                        "kubeconfig_path":      req.kubeconfig_path,
                        "kubeconfig_content":   req.kubeconfig_content,
                        "sa_token":             req.sa_token,
                        "ca_cert":              req.ca_cert,
                        "ssh_proxy":            ssh_json,
                        "tags":                 tags_json,
                    })
                    row = cur.fetchone()
            logger.info("Cluster registered: %s (%s)", name, cluster_id)
            return _row_to_record(dict(row))
        except psycopg2.errors.UniqueViolation:
            raise ValueError(f"Cluster with name '{name}' already exists")

    def get(self, cluster_id: str) -> ClusterRecord:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM k8s.clusters WHERE id = %s", (cluster_id,))
                row = cur.fetchone()
        if not row:
            raise KeyError(f"Cluster '{cluster_id}' not found")
        return _row_to_record(dict(row))

    def get_by_name(self, name: str) -> ClusterRecord:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM k8s.clusters WHERE name = %s", (name,))
                row = cur.fetchone()
        if not row:
            raise KeyError(f"Cluster '{name}' not found")
        return _row_to_record(dict(row))

    def list(self) -> List[ClusterRecord]:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM k8s.clusters ORDER BY created_at")
                rows = cur.fetchall()
        return [_row_to_record(dict(r)) for r in rows]

    def update(self, cluster_id: str, req: ClusterUpdateRequest) -> ClusterRecord:
        fields: Dict[str, object] = {}
        if req.display_name is not None:
            fields["display_name"] = req.display_name
        if req.provider is not None:
            fields["provider"] = req.provider
        if req.region is not None:
            fields["region"] = req.region
        if req.prometheus_url is not None:
            fields["prometheus_url"] = req.prometheus_url
        if req.tags is not None:
            fields["tags"] = json_dumps(req.tags)
        if req.kubeconfig_path is not None:
            fields["kubeconfig_path"] = req.kubeconfig_path
        if req.kubeconfig_content is not None:
            fields["kubeconfig_content"] = req.kubeconfig_content
        if req.api_server is not None:
            fields["api_server"] = req.api_server
        if req.sa_token is not None:
            fields["sa_token"] = req.sa_token
        if req.prometheus_skip_tls is not None:
            fields["prometheus_skip_tls"] = req.prometheus_skip_tls

        if not fields:
            return self.get(cluster_id)

        set_clause = ", ".join(f"{k} = %({k})s" for k in fields)
        fields["id"] = cluster_id

        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    f"UPDATE k8s.clusters SET {set_clause} WHERE id = %(id)s RETURNING *",
                    fields,
                )
                row = cur.fetchone()

        if not row:
            raise KeyError(f"Cluster '{cluster_id}' not found")
        return _row_to_record(dict(row))

    def delete(self, cluster_id: str) -> None:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM k8s.clusters WHERE id = %s RETURNING id",
                    (cluster_id,),
                )
                deleted = cur.fetchone()
        if not deleted:
            raise KeyError(f"Cluster '{cluster_id}' not found")
        logger.info("Cluster deleted: %s", cluster_id)

    def update_status(
        self,
        cluster_id: str,
        status: ClusterStatus,
        k8s_version: Optional[str] = None,
        node_count: Optional[int] = None,
        cluster_cidr: Optional[str] = None,
        service_cidr: Optional[str] = None,
    ) -> None:
        fields: Dict[str, object] = {
            "status":    status.value,
            "last_seen": datetime.utcnow(),
            "id":        cluster_id,
        }
        set_parts = ["status = %(status)s", "last_seen = %(last_seen)s"]

        if k8s_version  is not None:
            fields["k8s_version"]  = k8s_version
            set_parts.append("k8s_version = %(k8s_version)s")
        if node_count   is not None:
            fields["node_count"]   = node_count
            set_parts.append("node_count = %(node_count)s")
        if cluster_cidr is not None:
            fields["cluster_cidr"] = cluster_cidr
            set_parts.append("cluster_cidr = %(cluster_cidr)s")
        if service_cidr is not None:
            fields["service_cidr"] = service_cidr
            set_parts.append("service_cidr = %(service_cidr)s")

        sql = f"UPDATE k8s.clusters SET {', '.join(set_parts)} WHERE id = %(id)s"
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, fields)


# ── Module-level singleton accessor ───────────────────────────────────────────

def get_store() -> ClusterStore:
    return ClusterStore.get_instance()
