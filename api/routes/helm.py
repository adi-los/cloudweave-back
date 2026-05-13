"""
/api/clusters/{cluster_id}/helm — Helm release management
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, status

from api.deps import get_cluster
from models.cluster import ClusterRecord
from models.resources import (
    ActionResponse,
    HelmInstallRequest,
    HelmReleaseResponse,
    HelmRollbackRequest,
    HelmUpgradeRequest,
)
from services.helm_service import helm_service

router = APIRouter(
    prefix="/clusters/{cluster_id}/helm",
    tags=["Helm"],
)


@router.get("/releases", response_model=List[HelmReleaseResponse], summary="List all Helm releases")
async def list_releases(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await helm_service.list_releases(
        record,
        namespace=namespace,
        all_namespaces=(namespace is None),
    )


@router.post("/releases", response_model=ActionResponse,
             status_code=status.HTTP_201_CREATED, summary="Install Helm chart")
async def install_chart(
    req: HelmInstallRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await helm_service.install(record, req)


@router.get("/releases/{namespace}/{release_name}", response_model=HelmReleaseResponse,
            summary="Get Helm release details")
async def get_release(
    namespace: str,
    release_name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await helm_service.get_release(record, release_name, namespace)


@router.put("/releases/{namespace}/{release_name}", response_model=ActionResponse,
            summary="Upgrade Helm release")
async def upgrade_release(
    namespace: str,
    release_name: str,
    req: HelmUpgradeRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await helm_service.upgrade(record, release_name, namespace, req)


@router.post("/releases/{namespace}/{release_name}/rollback",
             response_model=ActionResponse, summary="Rollback Helm release")
async def rollback_release(
    namespace: str,
    release_name: str,
    req: HelmRollbackRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await helm_service.rollback(record, release_name, namespace, req)


@router.delete("/releases/{namespace}/{release_name}",
               response_model=ActionResponse, summary="Uninstall Helm release")
async def uninstall_release(
    namespace: str,
    release_name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await helm_service.uninstall(record, release_name, namespace)


@router.get("/releases/{namespace}/{release_name}/values",
            summary="Get current Helm values")
async def get_values(
    namespace: str,
    release_name: str,
    record: ClusterRecord = Depends(get_cluster),
) -> Dict[str, Any]:
    return await helm_service.get_values(record, release_name, namespace)


@router.get("/releases/{namespace}/{release_name}/history",
            summary="Get Helm release revision history")
async def get_history(
    namespace: str,
    release_name: str,
    record: ClusterRecord = Depends(get_cluster),
) -> List[Dict[str, Any]]:
    return await helm_service.get_history(record, release_name, namespace)


# ── Helm repo management ───────────────────────────────────────────────────────

@router.get("/repos", summary="List Helm repositories")
async def list_repos(record: ClusterRecord = Depends(get_cluster)):
    return await helm_service.repo_list()


@router.post("/repos", response_model=ActionResponse, summary="Add Helm repository")
async def add_repo(
    name: str = Query(...),
    url: str = Query(...),
    record: ClusterRecord = Depends(get_cluster),
):
    return await helm_service.repo_add(name, url)


@router.get("/search", summary="Search Helm chart in repos")
async def search_chart(
    keyword: str = Query(..., min_length=1),
    update: bool = Query(default=False),
    record: ClusterRecord = Depends(get_cluster),
):
    return await helm_service.search_repo(keyword, update=update)
