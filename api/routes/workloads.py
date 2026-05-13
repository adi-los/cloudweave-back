"""
/api/clusters/{cluster_id}/workloads — deployments, statefulsets, daemonsets, jobs, cronjobs
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, Query, status

from api.deps import get_cluster
from models.cluster import ClusterRecord
from models.resources import (
    ActionResponse,
    CronJobResponse,
    DaemonSetResponse,
    DeploymentCreateRequest,
    DeploymentResponse,
    DeploymentScaleRequest,
    JobResponse,
    StatefulSetResponse,
    YAMLApplyRequest,
)
from services.kubernetes_service import k8s_service

router = APIRouter(
    prefix="/clusters/{cluster_id}",
    tags=["Workloads"],
)


# ── Deployments ────────────────────────────────────────────────────────────────

@router.get("/deployments", response_model=List[DeploymentResponse], summary="List deployments")
async def list_deployments(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_deployments(record, namespace)


@router.post("/deployments", response_model=ActionResponse,
             status_code=status.HTTP_201_CREATED, summary="Create deployment")
async def create_deployment(
    req: DeploymentCreateRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.create_deployment(record, req)


@router.put("/deployments/{namespace}/{name}/scale",
            response_model=ActionResponse, summary="Scale deployment")
async def scale_deployment(
    namespace: str,
    name: str,
    req: DeploymentScaleRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.scale_deployment(record, namespace, name, req.replicas)


@router.delete("/deployments/{namespace}/{name}",
               response_model=ActionResponse, summary="Delete deployment")
async def delete_deployment(
    namespace: str,
    name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_deployment(record, namespace, name)


@router.post("/deployments/{namespace}/{name}/restart",
             response_model=ActionResponse, summary="Restart deployment (rollout)")
async def restart_deployment(
    namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.restart_deployment(record, namespace, name)


@router.post("/apply", response_model=ActionResponse,
             summary="Apply raw YAML manifest (create or patch)")
async def apply_yaml(
    req: YAMLApplyRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.apply_yaml(record, req)


# ── StatefulSets ───────────────────────────────────────────────────────────────

@router.get("/statefulsets", response_model=List[StatefulSetResponse], summary="List StatefulSets")
async def list_statefulsets(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_statefulsets(record, namespace)


@router.post("/statefulsets/{namespace}/{name}/restart",
             response_model=ActionResponse, summary="Restart StatefulSet (rollout)")
async def restart_statefulset(
    namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.restart_statefulset(record, namespace, name)


@router.delete("/statefulsets/{namespace}/{name}",
               response_model=ActionResponse, summary="Delete StatefulSet")
async def delete_statefulset(
    namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_statefulset(record, namespace, name)


# ── DaemonSets ─────────────────────────────────────────────────────────────────

@router.get("/daemonsets", response_model=List[DaemonSetResponse], summary="List DaemonSets")
async def list_daemonsets(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_daemonsets(record, namespace)


@router.delete("/daemonsets/{namespace}/{name}",
               response_model=ActionResponse, summary="Delete DaemonSet")
async def delete_daemonset(
    namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_daemonset(record, namespace, name)


# ── Jobs ───────────────────────────────────────────────────────────────────────

@router.get("/jobs", response_model=List[JobResponse], summary="List Jobs")
async def list_jobs(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_jobs(record, namespace)


@router.delete("/jobs/{namespace}/{name}",
               response_model=ActionResponse, summary="Delete Job")
async def delete_job(
    namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_job(record, namespace, name)


# ── CronJobs ───────────────────────────────────────────────────────────────────

@router.get("/cronjobs", response_model=List[CronJobResponse], summary="List CronJobs")
async def list_cronjobs(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_cronjobs(record, namespace)
