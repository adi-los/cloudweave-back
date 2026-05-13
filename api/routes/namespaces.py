"""
/api/clusters/{cluster_id}/namespaces
"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Depends

from api.deps import get_cluster
from models.cluster import ClusterRecord
from models.resources import ActionResponse, NamespaceCreateRequest, NamespaceResponse
from services.kubernetes_service import k8s_service

router = APIRouter(
    prefix="/clusters/{cluster_id}/namespaces",
    tags=["Namespaces"],
)


@router.get("", response_model=List[NamespaceResponse], summary="List namespaces")
async def list_namespaces(record: ClusterRecord = Depends(get_cluster)):
    return await k8s_service.list_namespaces(record)


@router.post("", response_model=ActionResponse, summary="Create namespace")
async def create_namespace(
    req: NamespaceCreateRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.create_namespace(record, req.name, req.labels)


@router.delete("/{name}", response_model=ActionResponse, summary="Delete namespace")
async def delete_namespace(
    name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_namespace(record, name)
