"""
/api/clusters/{cluster_id}/resources — services, configmaps, secrets, pvcs, storage classes
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from api.deps import get_cluster
from models.cluster import ClusterRecord
from models.resources import (
    ActionResponse,
    ConfigMapCreateRequest,
    ConfigMapResponse,
    PVCCreateRequest,
    PVCResponse,
    SecretCreateRequest,
    SecretResponse,
    ServiceResponse,
    StorageClassResponse,
    YAMLApplyRequest,
)
from services.kubernetes_service import k8s_service


class ResourceYAMLResponse(BaseModel):
    yaml_content: str

class ResourceYAMLPatch(BaseModel):
    yaml_content: str

router = APIRouter(
    prefix="/clusters/{cluster_id}",
    tags=["Resources"],
)


# ── Services ───────────────────────────────────────────────────────────────────

@router.get("/services", response_model=List[ServiceResponse], summary="List services")
async def list_services(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_services(record, namespace)


# ── ConfigMaps ─────────────────────────────────────────────────────────────────

@router.get("/configmaps", response_model=List[ConfigMapResponse], summary="List ConfigMaps")
async def list_configmaps(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_configmaps(record, namespace)


@router.post("/configmaps", response_model=ActionResponse,
             status_code=status.HTTP_201_CREATED, summary="Create ConfigMap")
async def create_configmap(
    req: ConfigMapCreateRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.create_configmap(record, req)


@router.delete("/configmaps/{namespace}/{name}",
               response_model=ActionResponse, summary="Delete ConfigMap")
async def delete_configmap(
    namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_configmap(record, namespace, name)


# ── Secrets ────────────────────────────────────────────────────────────────────

@router.get("/secrets", response_model=List[SecretResponse], summary="List secrets (keys only, no values)")
async def list_secrets(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_secrets(record, namespace)


@router.post("/secrets", response_model=ActionResponse,
             status_code=status.HTTP_201_CREATED, summary="Create secret")
async def create_secret(
    req: SecretCreateRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.create_secret(record, req)


@router.delete("/secrets/{namespace}/{name}",
               response_model=ActionResponse, summary="Delete secret")
async def delete_secret(
    namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_secret(record, namespace, name)


# ── PVCs ───────────────────────────────────────────────────────────────────────

@router.get("/pvcs", response_model=List[PVCResponse], summary="List PersistentVolumeClaims")
async def list_pvcs(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await k8s_service.list_pvcs(record, namespace)


@router.post("/pvcs", response_model=ActionResponse,
             status_code=status.HTTP_201_CREATED, summary="Create PVC")
async def create_pvc(
    req: PVCCreateRequest,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.create_pvc(record, req)


@router.delete("/pvcs/{namespace}/{name}",
               response_model=ActionResponse, summary="Delete PVC")
async def delete_pvc(
    namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_pvc(record, namespace, name)


# ── StorageClasses ─────────────────────────────────────────────────────────────

@router.get("/storageclasses", response_model=List[StorageClassResponse],
            summary="List StorageClasses")
async def list_storage_classes(record: ClusterRecord = Depends(get_cluster)):
    return await k8s_service.list_storage_classes(record)


# ── Generic resource YAML get/patch ────────────────────────────────────────────
# Supports: services | configmaps | secrets | pvcs | deployments | statefulsets
#           | daemonsets | pods

@router.get("/raw/{resource_type}/{namespace}/{name}",
            response_model=ResourceYAMLResponse, summary="Get resource as YAML")
async def get_resource_yaml(
    resource_type: str, namespace: str, name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    try:
        content = await k8s_service.get_resource_yaml(record, resource_type, namespace, name)
        return ResourceYAMLResponse(yaml_content=content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/raw/{resource_type}/{namespace}/{name}",
            response_model=ActionResponse, summary="Apply edited YAML to cluster")
async def patch_resource_yaml(
    resource_type: str, namespace: str, name: str,
    body: ResourceYAMLPatch,
    record: ClusterRecord = Depends(get_cluster),
):
    try:
        return await k8s_service.apply_yaml(
            record,
            YAMLApplyRequest(yaml_content=body.yaml_content, namespace=namespace),
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
