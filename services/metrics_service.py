"""
Metrics service — fetches resource usage from:
  1. Kubernetes Metrics Server (metrics.k8s.io)
  2. Prometheus (if configured)
"""
from __future__ import annotations

import asyncio
import logging
import warnings
from datetime import datetime, timezone
from typing import Dict, List, Optional

from kubernetes import client as kc

from models.cluster import ClusterRecord
from models.resources import NodeMetrics, PodMetrics
from services.cluster_access import get_api_client

# Suppress InsecureRequestWarning — expected when prometheus_skip_tls=True
warnings.filterwarnings("ignore", message="Unverified HTTPS request")

logger = logging.getLogger(__name__)


def _parse_cpu(cpu_str: str) -> float:
    """Convert K8s CPU quantity to fractional cores.
    Examples: '500m' → 0.5, '7u' → 0.000007, '2000n' → 0.000002, '2' → 2.0
    """
    if not cpu_str:
        return 0.0
    if cpu_str.endswith("n"):
        return float(cpu_str[:-1]) / 1e9
    if cpu_str.endswith("u"):
        return float(cpu_str[:-1]) / 1e6
    if cpu_str.endswith("m"):
        return float(cpu_str[:-1]) / 1000
    return float(cpu_str)


def _parse_mem_bytes(mem_str: str) -> int:
    """Convert Ki/Mi/Gi memory strings to bytes."""
    if not mem_str:
        return 0
    units = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4,
             "K": 1000, "M": 1000**2, "G": 1000**3}
    for suffix, multiplier in units.items():
        if mem_str.endswith(suffix):
            return int(float(mem_str[:-len(suffix)]) * multiplier)
    return int(mem_str)


def _bytes_to_human(b: int) -> str:
    for unit in ["B", "Ki", "Mi", "Gi", "Ti"]:
        if b < 1024:
            return f"{b:.1f}{unit}"
        b //= 1024
    return f"{b}Pi"


class MetricsService:

    def _run(self, record: ClusterRecord, fn):
        loop = asyncio.get_event_loop()
        return loop.run_in_executor(None, lambda: self._sync(record, fn))

    @staticmethod
    def _sync(record: ClusterRecord, fn):
        api_client = get_api_client(record)
        try:
            return fn(api_client)
        finally:
            api_client.close()

    # ── Node metrics ───────────────────────────────────────────────────────────

    async def node_metrics(self, record: ClusterRecord) -> List[NodeMetrics]:
        """Fetch node metrics from metrics.k8s.io."""
        def _fn(ac):
            custom_api = kc.CustomObjectsApi(ac)
            core_api   = kc.CoreV1Api(ac)

            try:
                metrics_list = custom_api.list_cluster_custom_object(
                    group="metrics.k8s.io", version="v1beta1", plural="nodes"
                )
            except Exception as exc:
                logger.warning("Metrics API unavailable: %s", exc)
                return []

            nodes = {n.metadata.name: n for n in core_api.list_node().items}
            result = []

            for item in metrics_list.get("items", []):
                name = item["metadata"]["name"]
                node = nodes.get(name)
                cpu_usage_raw  = item["usage"].get("cpu", "0")
                mem_usage_raw  = item["usage"].get("memory", "0")
                cpu_usage      = _parse_cpu(cpu_usage_raw)
                mem_usage_b    = _parse_mem_bytes(mem_usage_raw)

                cpu_pct = 0.0
                mem_pct = 0.0
                if node and node.status:
                    cap = node.status.capacity or {}
                    alloc = node.status.allocatable or {}
                    cpu_cap = _parse_cpu(alloc.get("cpu", cap.get("cpu", "0")))
                    mem_cap = _parse_mem_bytes(alloc.get("memory", cap.get("memory", "0")))
                    cpu_pct = round(cpu_usage / cpu_cap * 100, 1) if cpu_cap else 0
                    mem_pct = round(mem_usage_b / mem_cap * 100, 1) if mem_cap else 0

                result.append(NodeMetrics(
                    node_name=name,
                    cpu_usage=cpu_usage_raw,
                    cpu_usage_percent=cpu_pct,
                    memory_usage=_bytes_to_human(mem_usage_b),
                    memory_usage_percent=mem_pct,
                    timestamp=datetime.now(tz=timezone.utc),
                ))

            return result

        return await self._run(record, _fn)

    # ── Pod metrics ────────────────────────────────────────────────────────────

    async def pod_metrics(
        self,
        record: ClusterRecord,
        namespace: Optional[str] = None,
    ) -> List[PodMetrics]:
        def _fn(ac):
            custom_api = kc.CustomObjectsApi(ac)
            try:
                if namespace:
                    metrics_list = custom_api.list_namespaced_custom_object(
                        group="metrics.k8s.io", version="v1beta1",
                        namespace=namespace, plural="pods",
                    )
                else:
                    metrics_list = custom_api.list_cluster_custom_object(
                        group="metrics.k8s.io", version="v1beta1", plural="pods"
                    )
            except Exception as exc:
                logger.warning("Pod Metrics API unavailable: %s", exc)
                return []

            result = []
            for item in metrics_list.get("items", []):
                containers = []
                total_cpu_m = 0
                total_mem_b = 0
                for c in item.get("containers", []):
                    cpu_raw = c["usage"].get("cpu", "0")
                    mem_raw = c["usage"].get("memory", "0")
                    cpu_m   = int(_parse_cpu(cpu_raw) * 1000)
                    mem_b   = _parse_mem_bytes(mem_raw)
                    total_cpu_m += cpu_m
                    total_mem_b += mem_b
                    containers.append({
                        "name": c["name"],
                        "cpu": f"{cpu_m}m",
                        "memory": _bytes_to_human(mem_b),
                    })
                result.append(PodMetrics(
                    pod_name=item["metadata"]["name"],
                    namespace=item["metadata"]["namespace"],
                    containers=containers,
                    cpu_usage=f"{total_cpu_m}m",
                    memory_usage=_bytes_to_human(total_mem_b),
                    timestamp=datetime.now(tz=timezone.utc),
                ))
            return result

        return await self._run(record, _fn)

    # ── Prometheus (optional, per-cluster URL) ─────────────────────────────────

    def _prometheus_url(self, record: Optional[ClusterRecord]) -> Optional[str]:
        """Return Prometheus URL: cluster-level first, then global config fallback."""
        if record and record.prometheus_url:
            return record.prometheus_url.rstrip("/")
        from core.config import settings
        url = getattr(settings, "prometheus_url", None)
        return url.rstrip("/") if url else None

    async def prometheus_query(
        self,
        query: str,
        record: Optional[ClusterRecord] = None,
    ) -> Optional[Dict]:
        """Query Prometheus. Uses cluster's prometheus_url if set."""
        base_url = self._prometheus_url(record)
        if not base_url:
            return None
        skip_tls = bool(record and getattr(record, "prometheus_skip_tls", False))
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10.0, verify=not skip_tls) as client:
                resp = await client.get(
                    f"{base_url}/api/v1/query",
                    params={"query": query},
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            logger.warning("Prometheus query failed: %s", exc)
            return None

    async def prometheus_query_range(
        self,
        query: str,
        record: Optional[ClusterRecord] = None,
        start: Optional[str] = None,
        end: Optional[str] = None,
        step: str = "60s",
    ) -> Optional[Dict]:
        """Query Prometheus range API for time-series data."""
        base_url = self._prometheus_url(record)
        if not base_url:
            return None
        skip_tls = bool(record and getattr(record, "prometheus_skip_tls", False))
        try:
            import httpx
            async with httpx.AsyncClient(timeout=15.0, verify=not skip_tls) as client:
                resp = await client.get(
                    f"{base_url}/api/v1/query_range",
                    params={"query": query, "start": start, "end": end, "step": step},
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            logger.warning("Prometheus range query failed: %s", exc)
            return None

    async def node_cpu_history(
        self, node_name: str, duration: str = "1h",
        record: Optional[ClusterRecord] = None,
    ) -> Optional[Dict]:
        query = (
            f'100 - (avg by (instance) (rate(node_cpu_seconds_total'
            f'{{mode="idle",node="{node_name}"}}[5m])) * 100)'
        )
        return await self.prometheus_query(query, record)

    async def node_memory_history(
        self, node_name: str, duration: str = "1h",
        record: Optional[ClusterRecord] = None,
    ) -> Optional[Dict]:
        query = (
            f'(1 - node_memory_MemAvailable_bytes{{node="{node_name}"}}'
            f' / node_memory_MemTotal_bytes{{node="{node_name}"}}) * 100'
        )
        return await self.prometheus_query(query, record)


    async def cluster_summary(self, record: "ClusterRecord") -> Dict:
        """
        Fetch cluster-wide summary from Prometheus (node_exporter metrics).
        Returns dict with cpu_pct, ram_used_pct, ram_used_bytes, ram_total_bytes,
        storage_used_pct, has_prometheus.
        """
        result: Dict = {"has_prometheus": False}
        if not self._prometheus_url(record):
            return result

        result["has_prometheus"] = True

        queries = {
            "cpu_pct": (
                '100 - (avg(irate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)'
            ),
            "ram_used_pct": (
                "(1 - (sum(node_memory_MemAvailable_bytes) /"
                " sum(node_memory_MemTotal_bytes))) * 100"
            ),
            "ram_used_bytes": (
                "sum(node_memory_MemTotal_bytes) - sum(node_memory_MemAvailable_bytes)"
            ),
            "ram_total_bytes": "sum(node_memory_MemTotal_bytes)",
            "storage_used_pct": (
                "(sum(node_filesystem_size_bytes{mountpoint='/',fstype!~'tmpfs|overlay'})"
                " - sum(node_filesystem_free_bytes{mountpoint='/',fstype!~'tmpfs|overlay'}))"
                " / sum(node_filesystem_size_bytes{mountpoint='/',fstype!~'tmpfs|overlay'})"
                " * 100"
            ),
        }

        for key, query in queries.items():
            try:
                raw = await self.prometheus_query(query, record)
                if raw and raw.get("status") == "success":
                    items = raw["data"]["result"]
                    if items:
                        result[key] = float(items[0]["value"][1])
            except Exception as exc:
                logger.debug("Prometheus summary query '%s' failed: %s", key, exc)

        return result

    async def cpu_history_range(
        self,
        record: "ClusterRecord",
        duration_minutes: int = 60,
        step: str = "60s",
    ) -> list:
        """Return [(ts, value), ...] of cluster-wide CPU% over the last N minutes."""
        import time as _time
        end   = int(_time.time())
        start = end - duration_minutes * 60
        query = '100 - (avg(irate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)'
        raw = await self.prometheus_query_range(
            query, record, str(start), str(end), step
        )
        if not raw or raw.get("status") != "success":
            return []
        try:
            return [(float(v[0]), float(v[1])) for v in raw["data"]["result"][0]["values"]]
        except (KeyError, IndexError):
            return []

    async def ram_history_range(
        self,
        record: "ClusterRecord",
        duration_minutes: int = 60,
        step: str = "60s",
    ) -> list:
        """Return [(ts, value), ...] of cluster-wide RAM% over the last N minutes."""
        import time as _time
        end   = int(_time.time())
        start = end - duration_minutes * 60
        query = (
            "(1 - (sum(node_memory_MemAvailable_bytes) /"
            " sum(node_memory_MemTotal_bytes))) * 100"
        )
        raw = await self.prometheus_query_range(
            query, record, str(start), str(end), step
        )
        if not raw or raw.get("status") != "success":
            return []
        try:
            return [(float(v[0]), float(v[1])) for v in raw["data"]["result"][0]["values"]]
        except (KeyError, IndexError):
            return []


metrics_service = MetricsService()
