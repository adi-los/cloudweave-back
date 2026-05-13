"""
/api/clusters/{cluster_id}/metrics — node & pod metrics, optional Prometheus
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, Query

from api.deps import get_cluster
from models.cluster import ClusterRecord
from models.resources import NodeMetrics, PodMetrics
from services.metrics_service import metrics_service

router = APIRouter(
    prefix="/clusters/{cluster_id}/metrics",
    tags=["Metrics"],
)


@router.get("/summary", summary="Cluster-wide summary from Prometheus (CPU, RAM, Storage)")
async def cluster_summary(record: ClusterRecord = Depends(get_cluster)):
    return await metrics_service.cluster_summary(record)


@router.get("/cpu-history", summary="Cluster CPU % history from Prometheus")
async def cpu_history(
    record: ClusterRecord = Depends(get_cluster),
    minutes: int = Query(60, ge=5, le=1440),
    step: str = Query("60s"),
):
    data = await metrics_service.cpu_history_range(record, minutes, step)
    return {"values": data}


@router.get("/ram-history", summary="Cluster RAM % history from Prometheus")
async def ram_history(
    record: ClusterRecord = Depends(get_cluster),
    minutes: int = Query(60, ge=5, le=1440),
    step: str = Query("60s"),
):
    data = await metrics_service.ram_history_range(record, minutes, step)
    return {"values": data}


@router.get("/nodes", response_model=List[NodeMetrics], summary="Node CPU & memory usage")
async def get_node_metrics(record: ClusterRecord = Depends(get_cluster)):
    return await metrics_service.node_metrics(record)


@router.get("/pods", response_model=List[PodMetrics], summary="Pod CPU & memory usage")
async def get_pod_metrics(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await metrics_service.pod_metrics(record, namespace)


@router.get("/nodes/{node_name}/cpu-history",
            summary="Node CPU history from Prometheus (uses cluster's prometheus_url)")
async def node_cpu_history(
    node_name: str,
    record: ClusterRecord = Depends(get_cluster),
    duration: str = Query("1h"),
):
    result = await metrics_service.node_cpu_history(node_name, duration, record)
    if result is None:
        return {"error": "Prometheus not configured", "tip": "Set prometheus_url on the cluster"}
    return result


@router.get("/nodes/{node_name}/memory-history",
            summary="Node memory history from Prometheus")
async def node_memory_history(
    node_name: str,
    record: ClusterRecord = Depends(get_cluster),
    duration: str = Query("1h"),
):
    result = await metrics_service.node_memory_history(node_name, duration, record)
    if result is None:
        return {"error": "Prometheus not configured"}
    return result


@router.get("/prometheus",
            summary="Raw Prometheus query (pass ?query=PromQL)")
async def prometheus_query(
    query: str = Query(..., description="PromQL expression"),
    record: ClusterRecord = Depends(get_cluster),
):
    result = await metrics_service.prometheus_query(query, record)
    if result is None:
        return {"error": "Prometheus not configured", "tip": "Set prometheus_url on the cluster"}
    return result
