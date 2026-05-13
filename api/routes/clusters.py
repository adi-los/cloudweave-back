"""
/api/clusters — cluster registration, listing, status, health check.
"""
from __future__ import annotations

import time
from typing import List

from fastapi import APIRouter, Depends, HTTPException, status

from api.deps import get_cluster
from models.cluster import (
    ClusterRecord,
    ClusterRegisterRequest,
    ClusterResponse,
    ClusterStatus,
    ClusterUpdateRequest,
)
from models.resources import ActionResponse
from services.cluster_access import probe_cluster
from services.cluster_store import get_store

router = APIRouter(prefix="/clusters", tags=["Clusters"])


def _to_response(record: ClusterRecord) -> ClusterResponse:
    return ClusterResponse(
        id=record.id,
        name=record.name,
        display_name=record.display_name,
        provider=record.provider,
        region=record.region,
        access_method=record.access_method,
        status=record.status,
        k8s_version=record.k8s_version,
        node_count=record.node_count,
        cluster_cidr=record.cluster_cidr,
        service_cidr=record.service_cidr,
        tags=record.tags,
        created_at=record.created_at,
        last_seen=record.last_seen,
        api_server=record.api_server,
        prometheus_url=record.prometheus_url,
        prometheus_skip_tls=record.prometheus_skip_tls,
    )


@router.get("", response_model=List[ClusterResponse], summary="List all clusters")
async def list_clusters():
    return [_to_response(r) for r in get_store().list()]


@router.post("", response_model=ClusterResponse, status_code=status.HTTP_201_CREATED,
             summary="Register a new cluster")
async def register_cluster(req: ClusterRegisterRequest):
    try:
        record = get_store().register(req)
        return _to_response(record)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/{cluster_id}", response_model=ClusterResponse, summary="Get cluster by ID")
async def get_cluster_detail(record: ClusterRecord = Depends(get_cluster)):
    return _to_response(record)


@router.patch("/{cluster_id}", response_model=ClusterResponse, summary="Update cluster metadata")
async def update_cluster(
    req: ClusterUpdateRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    updated = get_store().update(record.id, req)
    return _to_response(updated)


@router.delete("/{cluster_id}", response_model=ActionResponse, summary="Remove cluster")
async def delete_cluster(record: ClusterRecord = Depends(get_cluster)):
    get_store().delete(record.id)
    return ActionResponse(success=True, message=f"Cluster '{record.name}' removed")


@router.post("/{cluster_id}/healthcheck", response_model=ClusterResponse,
             summary="Probe cluster connectivity and update status")
async def healthcheck_cluster(record: ClusterRecord = Depends(get_cluster)):
    t0 = time.monotonic()
    try:
        info = await probe_cluster(record)
        (time.monotonic() - t0) * 1000
        get_store().update_status(
            record.id,
            status=ClusterStatus.CONNECTED,
            k8s_version=info.get("version"),
            node_count=len(info.get("nodes", [])),
            cluster_cidr=info.get("cluster_cidr"),
            service_cidr=info.get("service_cidr"),
        )
    except Exception as exc:
        get_store().update_status(record.id, status=ClusterStatus.UNREACHABLE)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Cluster unreachable: {exc}",
        )
    return _to_response(get_store().get(record.id))


@router.get("/{cluster_id}/version", summary="Get Kubernetes version")
async def cluster_version(record: ClusterRecord = Depends(get_cluster)):
    from services.kubernetes_service import k8s_service
    return await k8s_service.get_version(record)
