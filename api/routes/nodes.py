"""
/api/clusters/{cluster_id}/nodes
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends

from api.deps import get_cluster
from models.cluster import ClusterRecord
from models.resources import ActionResponse, NodeMetrics, NodeResponse
from services.kubernetes_service import k8s_service
from services.metrics_service import metrics_service

router = APIRouter(
    prefix="/clusters/{cluster_id}/nodes",
    tags=["Nodes"],
)


@router.get("", response_model=List[NodeResponse], summary="List all nodes")
async def list_nodes(record: ClusterRecord = Depends(get_cluster)):
    return await k8s_service.list_nodes(record)


@router.get("/metrics", response_model=List[NodeMetrics], summary="Node resource usage")
async def node_metrics(record: ClusterRecord = Depends(get_cluster)):
    return await metrics_service.node_metrics(record)


@router.get("/{name}", response_model=NodeResponse, summary="Get node details")
async def get_node(name: str, record: ClusterRecord = Depends(get_cluster)):
    return await k8s_service.get_node(record, name)


@router.post("/{name}/cordon", response_model=ActionResponse, summary="Cordon node")
async def cordon_node(name: str, record: ClusterRecord = Depends(get_cluster)):
    return await k8s_service.cordon_node(record, name, cordon=True)


@router.post("/{name}/uncordon", response_model=ActionResponse, summary="Uncordon node")
async def uncordon_node(name: str, record: ClusterRecord = Depends(get_cluster)):
    return await k8s_service.cordon_node(record, name, cordon=False)
