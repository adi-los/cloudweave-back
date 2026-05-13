"""
Cluster registration models — access method variants + stored state.
"""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

# ── Access method enum ─────────────────────────────────────────────────────────

class AccessMethod(str, Enum):
    KUBECONFIG_PATH    = "kubeconfig_path"
    KUBECONFIG_CONTENT = "kubeconfig_content"
    SERVICE_ACCOUNT    = "service_account"
    IN_CLUSTER         = "in_cluster"
    SSH_PROXY          = "ssh_proxy"


class ClusterStatus(str, Enum):
    CONNECTED  = "connected"
    DEGRADED   = "degraded"
    UNREACHABLE = "unreachable"
    UNKNOWN    = "unknown"


# ── SSH Proxy config ───────────────────────────────────────────────────────────

class SSHProxyConfig(BaseModel):
    host: str                          = Field(..., description="SSH jump-host IP or hostname")
    port: int                          = Field(22, description="SSH port")
    username: str                      = Field(..., description="SSH username")
    password: Optional[str]            = Field(None, description="SSH password (prefer key auth)")
    private_key: Optional[str]         = Field(None, description="PEM private key content")
    private_key_passphrase: Optional[str] = Field(None)
    k8s_api_host: str                  = Field(..., description="K8s API host reachable from SSH host")
    k8s_api_port: int                  = Field(6443)
    local_bind_port: int               = Field(16443, description="Local port for the tunnel")


# ── Register / update request ──────────────────────────────────────────────────

class ClusterRegisterRequest(BaseModel):
    name: str                          = Field(..., min_length=1, max_length=128)
    display_name: Optional[str]        = None
    provider: Optional[str]            = Field(None, description="EKS / GKE / AKS / k3s / other")
    region: Optional[str]              = None
    access_method: AccessMethod

    # kubeconfig_path
    kubeconfig_path: Optional[str]     = None

    # kubeconfig_content (raw YAML text)
    kubeconfig_content: Optional[str]  = None

    # service_account
    api_server: Optional[str]          = Field(None, description="https://hostname:6443")
    sa_token: Optional[str]            = None
    ca_cert: Optional[str]             = Field(None, description="Base64-encoded CA cert")

    # ssh_proxy
    ssh_proxy: Optional[SSHProxyConfig] = None

    # Observability
    prometheus_url: Optional[str]      = Field(None, description="Prometheus base URL e.g. http://prometheus:9090")
    prometheus_skip_tls: bool          = Field(False, description="Skip TLS certificate verification for Prometheus")

    # Extra labels/tags
    tags: Dict[str, str]               = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def slugify_name(cls, v: str) -> str:
        return v.strip().lower().replace(" ", "-")

    @model_validator(mode="after")
    def check_required_credentials(self) -> "ClusterRegisterRequest":
        m = self.access_method
        if m == AccessMethod.KUBECONFIG_PATH and not self.kubeconfig_path:
            raise ValueError("kubeconfig_path is required for access_method=kubeconfig_path")
        if m == AccessMethod.KUBECONFIG_CONTENT and not self.kubeconfig_content:
            raise ValueError("kubeconfig_content is required for access_method=kubeconfig_content")
        if m == AccessMethod.SERVICE_ACCOUNT:
            if not self.api_server:
                raise ValueError("api_server is required for access_method=service_account")
            if not self.sa_token:
                raise ValueError("sa_token is required for access_method=service_account")
        if m == AccessMethod.SSH_PROXY and not self.ssh_proxy:
            raise ValueError("ssh_proxy config is required for access_method=ssh_proxy")
        return self


class ClusterUpdateRequest(BaseModel):
    display_name: Optional[str]        = None
    provider: Optional[str]            = None
    region: Optional[str]              = None
    prometheus_url: Optional[str]      = None
    prometheus_skip_tls: Optional[bool] = None
    tags: Optional[Dict[str, str]]     = None
    # Credential updates
    kubeconfig_path: Optional[str]     = None
    kubeconfig_content: Optional[str]  = None
    api_server: Optional[str]          = None
    sa_token: Optional[str]            = None


# ── Stored cluster (persisted) ─────────────────────────────────────────────────

class ClusterRecord(BaseModel):
    id: str
    name: str
    display_name: Optional[str]        = None
    provider: Optional[str]            = None
    region: Optional[str]              = None
    access_method: AccessMethod
    status: ClusterStatus              = ClusterStatus.UNKNOWN
    k8s_version: Optional[str]        = None
    node_count: Optional[int]         = None
    cluster_cidr: Optional[str]       = None
    service_cidr: Optional[str]       = None
    tags: Dict[str, str]               = Field(default_factory=dict)
    created_at: datetime               = Field(default_factory=datetime.utcnow)
    last_seen: Optional[datetime]      = None
    # Observability
    prometheus_url: Optional[str]      = None
    prometheus_skip_tls: bool          = False

    # Sensitive fields — stored but excluded from most responses
    kubeconfig_path: Optional[str]     = None
    kubeconfig_content: Optional[str]  = Field(None, exclude=True)
    api_server: Optional[str]          = None
    sa_token: Optional[str]            = Field(None, exclude=True)
    ca_cert: Optional[str]             = Field(None, exclude=True)
    ssh_proxy: Optional[SSHProxyConfig] = Field(None, exclude=True)


class ClusterResponse(BaseModel):
    """Public-safe cluster response (no secrets)."""
    id: str
    name: str
    display_name: Optional[str]
    provider: Optional[str]
    region: Optional[str]
    access_method: AccessMethod
    status: ClusterStatus
    k8s_version: Optional[str]
    node_count: Optional[int]
    cluster_cidr: Optional[str]       = None
    service_cidr: Optional[str]       = None
    tags: Dict[str, str]
    created_at: datetime
    last_seen: Optional[datetime]
    api_server: Optional[str]          = None
    prometheus_url: Optional[str]      = None
    prometheus_skip_tls: bool          = False


# ── Scenario / connectivity test ───────────────────────────────────────────────

class ScenarioRequest(BaseModel):
    """One-shot connectivity test — does not persist the cluster."""
    access_method: AccessMethod
    kubeconfig_path: Optional[str]     = None
    kubeconfig_content: Optional[str]  = None
    api_server: Optional[str]          = None
    sa_token: Optional[str]            = None
    ca_cert: Optional[str]             = None
    ssh_proxy: Optional[SSHProxyConfig] = None


class ScenarioResult(BaseModel):
    success: bool
    access_method: AccessMethod
    k8s_version: Optional[str]        = None
    cluster_info: Optional[Dict[str, Any]] = None
    namespaces: List[str]              = Field(default_factory=list)
    nodes: List[Dict[str, Any]]        = Field(default_factory=list)
    pod_count: int                     = 0
    error: Optional[str]              = None
    duration_ms: Optional[float]      = None
