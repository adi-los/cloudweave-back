"""
Pydantic models for every Kubernetes resource — request & response shapes.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

# ── Shared helpers ─────────────────────────────────────────────────────────────

class ResourceMeta(BaseModel):
    name: str
    namespace: Optional[str]   = None
    labels: Dict[str, str]     = Field(default_factory=dict)
    annotations: Dict[str, str] = Field(default_factory=dict)
    uid: Optional[str]         = None
    resource_version: Optional[str] = None
    creation_timestamp: Optional[datetime] = None


class ResourceRef(BaseModel):
    cluster_id: str
    namespace: Optional[str]  = None
    name: str


# ── Namespace ──────────────────────────────────────────────────────────────────

class NamespaceResponse(BaseModel):
    name: str
    status: str
    labels: Dict[str, str]     = Field(default_factory=dict)
    age: Optional[str]         = None


class NamespaceCreateRequest(BaseModel):
    name: str                  = Field(..., min_length=1)
    labels: Dict[str, str]     = Field(default_factory=dict)


# ── Node ──────────────────────────────────────────────────────────────────────

class NodeCondition(BaseModel):
    type: str
    status: str
    message: Optional[str]    = None
    reason: Optional[str]     = None


class NodeResponse(BaseModel):
    name: str
    status: str                # Ready / NotReady
    roles: List[str]           = Field(default_factory=list)
    labels: Dict[str, str]     = Field(default_factory=dict)
    taints: List[Dict[str, Any]] = Field(default_factory=list)
    capacity: Dict[str, str]   = Field(default_factory=dict)
    allocatable: Dict[str, str] = Field(default_factory=dict)
    conditions: List[NodeCondition] = Field(default_factory=list)
    addresses: List[Dict[str, str]] = Field(default_factory=list)
    kubelet_version: Optional[str] = None
    os_image: Optional[str]   = None
    container_runtime: Optional[str] = None
    architecture: Optional[str] = None
    age: Optional[str]        = None
    pod_count: Optional[int]  = None


# ── Pod ───────────────────────────────────────────────────────────────────────

class ContainerStatus(BaseModel):
    name: str
    ready: bool
    restart_count: int         = 0
    state: str                 = "unknown"
    image: str                 = ""


class PodResponse(BaseModel):
    name: str
    namespace: str
    node_name: Optional[str]  = None
    status: str
    phase: str
    ready: str                 = "0/0"
    restart_count: int         = 0
    containers: List[ContainerStatus] = Field(default_factory=list)
    labels: Dict[str, str]     = Field(default_factory=dict)
    ip: Optional[str]         = None
    host_ip: Optional[str]    = None
    age: Optional[str]        = None
    image: Optional[str]      = None


class PodLogsRequest(BaseModel):
    container: Optional[str]  = None
    tail_lines: int            = 100
    since_seconds: Optional[int] = None
    follow: bool               = False
    timestamps: bool           = True


# ── Deployment ────────────────────────────────────────────────────────────────

class DeploymentResponse(BaseModel):
    name: str
    namespace: str
    replicas: int              = 0
    ready_replicas: int        = 0
    available_replicas: int    = 0
    updated_replicas: int      = 0
    strategy: str              = "RollingUpdate"
    labels: Dict[str, str]     = Field(default_factory=dict)
    selector: Dict[str, str]   = Field(default_factory=dict)
    images: List[str]          = Field(default_factory=list)
    age: Optional[str]        = None
    conditions: List[Dict[str, Any]] = Field(default_factory=list)


class DeploymentScaleRequest(BaseModel):
    replicas: int              = Field(..., ge=0, le=1000)


class DeploymentCreateRequest(BaseModel):
    name: str
    namespace: str             = "default"
    image: str
    replicas: int              = 1
    labels: Dict[str, str]     = Field(default_factory=dict)
    env: Dict[str, str]        = Field(default_factory=dict)
    cpu_request: str           = "100m"
    memory_request: str        = "128Mi"
    cpu_limit: str             = "500m"
    memory_limit: str          = "512Mi"
    port: Optional[int]        = None
    command: Optional[List[str]] = None


class YAMLApplyRequest(BaseModel):
    yaml_content: str          = Field(..., description="Raw Kubernetes YAML manifest")
    namespace: Optional[str]  = None


# ── StatefulSet ───────────────────────────────────────────────────────────────

class StatefulSetResponse(BaseModel):
    name: str
    namespace: str
    replicas: int              = 0
    ready_replicas: int        = 0
    service_name: str          = ""
    images: List[str]          = Field(default_factory=list)
    labels: Dict[str, str]     = Field(default_factory=dict)
    age: Optional[str]        = None


# ── DaemonSet ─────────────────────────────────────────────────────────────────

class DaemonSetResponse(BaseModel):
    name: str
    namespace: str
    desired: int               = 0
    current: int               = 0
    ready: int                 = 0
    available: int             = 0
    images: List[str]          = Field(default_factory=list)
    labels: Dict[str, str]     = Field(default_factory=dict)
    age: Optional[str]        = None


# ── Job / CronJob ─────────────────────────────────────────────────────────────

class JobResponse(BaseModel):
    name: str
    namespace: str
    completions: Optional[int] = None
    succeeded: int             = 0
    failed: int                = 0
    active: int                = 0
    status: str                = "unknown"
    images: List[str]          = Field(default_factory=list)
    age: Optional[str]        = None
    start_time: Optional[datetime] = None
    completion_time: Optional[datetime] = None


class CronJobResponse(BaseModel):
    name: str
    namespace: str
    schedule: str
    suspend: bool              = False
    active_jobs: int           = 0
    last_schedule_time: Optional[datetime] = None
    images: List[str]          = Field(default_factory=list)
    age: Optional[str]        = None


# ── Service ───────────────────────────────────────────────────────────────────

class ServicePort(BaseModel):
    name: Optional[str]       = None
    protocol: str             = "TCP"
    port: int
    target_port: Any          = None
    node_port: Optional[int]  = None


class ServiceResponse(BaseModel):
    name: str
    namespace: str
    type: str                  = "ClusterIP"
    cluster_ip: Optional[str] = None
    external_ips: List[str]    = Field(default_factory=list)
    load_balancer_ip: Optional[str] = None
    external_ip: Optional[str] = None   # resolved: LB ingress IP > spec.externalIPs[0]
    ports: List[ServicePort]   = Field(default_factory=list)
    selector: Dict[str, str]   = Field(default_factory=dict)
    labels: Dict[str, str]     = Field(default_factory=dict)
    age: Optional[str]        = None


# ── ConfigMap ─────────────────────────────────────────────────────────────────

class ConfigMapResponse(BaseModel):
    name: str
    namespace: str
    data: Dict[str, str]       = Field(default_factory=dict)
    binary_data: Dict[str, str] = Field(default_factory=dict)
    labels: Dict[str, str]     = Field(default_factory=dict)
    age: Optional[str]        = None
    key_count: int             = 0


class ConfigMapCreateRequest(BaseModel):
    name: str
    namespace: str             = "default"
    data: Dict[str, str]       = Field(default_factory=dict)
    labels: Dict[str, str]     = Field(default_factory=dict)


# ── Secret ────────────────────────────────────────────────────────────────────

class SecretResponse(BaseModel):
    name: str
    namespace: str
    type: str                  = "Opaque"
    labels: Dict[str, str]     = Field(default_factory=dict)
    age: Optional[str]        = None
    key_count: int             = 0
    # Data is never returned for security


class SecretCreateRequest(BaseModel):
    name: str
    namespace: str             = "default"
    type: str                  = "Opaque"
    string_data: Dict[str, str] = Field(default_factory=dict)
    labels: Dict[str, str]     = Field(default_factory=dict)


# ── PVC ───────────────────────────────────────────────────────────────────────

class PVCResponse(BaseModel):
    name: str
    namespace: str
    status: str                = "Pending"
    volume_name: Optional[str] = None
    capacity: Optional[str]   = None
    access_modes: List[str]    = Field(default_factory=list)
    storage_class: Optional[str] = None
    labels: Dict[str, str]     = Field(default_factory=dict)
    age: Optional[str]        = None


class PVCCreateRequest(BaseModel):
    name: str
    namespace: str             = "default"
    storage: str               = "1Gi"
    access_modes: List[str]    = Field(default_factory=lambda: ["ReadWriteOnce"])
    storage_class: Optional[str] = None
    labels: Dict[str, str]     = Field(default_factory=dict)


# ── StorageClass ──────────────────────────────────────────────────────────────

class StorageClassResponse(BaseModel):
    name: str
    provisioner: str
    reclaim_policy: str        = "Delete"
    volume_binding_mode: str   = "Immediate"
    allow_volume_expansion: bool = False
    is_default: bool           = False
    parameters: Dict[str, str] = Field(default_factory=dict)
    age: Optional[str]        = None


# ── Metrics ───────────────────────────────────────────────────────────────────

class NodeMetrics(BaseModel):
    node_name: str
    cpu_usage: str             = "0"
    cpu_usage_percent: float   = 0.0
    memory_usage: str          = "0"
    memory_usage_percent: float = 0.0
    timestamp: Optional[datetime] = None


class PodMetrics(BaseModel):
    pod_name: str
    namespace: str
    containers: List[Dict[str, str]] = Field(default_factory=list)
    cpu_usage: str             = "0"
    memory_usage: str          = "0"
    timestamp: Optional[datetime] = None


# ── Helm ──────────────────────────────────────────────────────────────────────

class HelmReleaseResponse(BaseModel):
    name: str
    namespace: str
    chart: str
    chart_version: Optional[str] = None
    app_version: Optional[str]   = None
    status: str
    revision: int              = 1
    updated: Optional[str]    = None
    description: Optional[str] = None


class HelmInstallRequest(BaseModel):
    release_name: str
    chart: str                 = Field(..., description="repo/chart-name or local path")
    namespace: str             = "default"
    version: Optional[str]    = None
    values: Dict[str, Any]     = Field(default_factory=dict)
    values_yaml: Optional[str] = None
    create_namespace: bool     = True
    wait: bool                 = False
    timeout: str               = "5m0s"
    atomic: bool               = False


class HelmUpgradeRequest(BaseModel):
    chart: Optional[str]      = None
    version: Optional[str]    = None
    values: Dict[str, Any]     = Field(default_factory=dict)
    values_yaml: Optional[str] = None
    wait: bool                 = False
    timeout: str               = "5m0s"
    atomic: bool               = False
    reset_values: bool         = False
    force: bool                = False  # delete+recreate immutable resources (e.g. Jobs)


class HelmRollbackRequest(BaseModel):
    revision: Optional[int]   = None   # None = previous revision
    wait: bool                 = False
    force: bool                = False  # delete+recreate immutable resources (e.g. Jobs)


# ── Generic responses ─────────────────────────────────────────────────────────

class ActionResponse(BaseModel):
    success: bool
    message: str
    details: Optional[Dict[str, Any]] = None


class ListMeta(BaseModel):
    total: int
    cluster_id: str
    namespace: Optional[str]  = None
