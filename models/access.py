"""
Access Management models — users, roles, groups, cluster/VM/GitLab access, audit logs.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel

# ── Keycloak User ──────────────────────────────────────────────────────────────

class KeycloakUser(BaseModel):
    id: str
    username: str
    email: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    enabled: bool = True
    roles: List[str] = []
    groups: List[str] = []
    created_timestamp: Optional[int] = None


class CreateUserRequest(BaseModel):
    username: str
    email: str
    first_name: Optional[str] = ""
    last_name: Optional[str] = ""
    password: str
    temporary_password: bool = False
    enabled: bool = True
    roles: List[str] = []
    groups: List[str] = []          # group IDs to join on creation


class UpdateUserRequest(BaseModel):
    email: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    enabled: Optional[bool] = None
    roles: Optional[List[str]] = None   # replaces current roles if provided
    groups: Optional[List[str]] = None  # replaces current group memberships if provided


class ResetPasswordRequest(BaseModel):
    new_password: str
    temporary: bool = False


# ── Keycloak Group ─────────────────────────────────────────────────────────────

class KeycloakGroup(BaseModel):
    id: str
    name: str
    path: str = ""
    member_count: int = 0
    attributes: Dict[str, Any] = {}
    roles: List[str] = []
    sub_groups: List[Any] = []


class CreateGroupRequest(BaseModel):
    name: str
    description: Optional[str] = None
    roles: List[str] = []           # role names to assign to group on creation


class UpdateGroupRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    roles: Optional[List[str]] = None   # replaces current group roles if provided


class AddGroupMembersRequest(BaseModel):
    user_ids: List[str]


class AssignGroupRolesRequest(BaseModel):
    role_names: List[str]


# ── Realm Role ────────────────────────────────────────────────────────────────

class CreateRoleRequest(BaseModel):
    name: str
    description: Optional[str] = ""


# ── Cluster Access ─────────────────────────────────────────────────────────────

class ClusterAccessAssignment(BaseModel):
    id: Optional[str] = None
    user_id: str
    username: str
    cluster_id: str
    cluster_name: str
    allowed_namespaces: List[str] = []
    k8s_role: str = "viewer"
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class ClusterAccessRequest(BaseModel):
    user_id: str
    cluster_id: str
    allowed_namespaces: List[str] = []
    k8s_role: str = "viewer"


# ── VM Access ─────────────────────────────────────────────────────────────────

class VMAccessAssignment(BaseModel):
    id: Optional[str] = None
    user_id: str
    username: str
    vm_name: str
    vm_host: str
    environment: str = "dev"
    access_level: str = "standard"
    ssh_user: Optional[str] = "ubuntu"
    teleport_role: Optional[str] = None
    teleport_node_id: Optional[str] = None
    created_at: Optional[str] = None


class VMAccessRequest(BaseModel):
    user_id: str
    vm_name: str
    vm_host: str
    environment: str = "dev"
    access_level: str = "standard"
    ssh_user: Optional[str] = "ubuntu"
    teleport_role: Optional[str] = None


# ── GitLab Access ─────────────────────────────────────────────────────────────

class GitLabAccessAssignment(BaseModel):
    id: Optional[str] = None
    user_id: str
    username: str
    gitlab_user_id: Optional[int] = None
    project_id: int
    project_name: str
    project_url: Optional[str] = None
    access_level: str = "developer"
    access_level_int: int = 30
    created_at: Optional[str] = None


class GitLabAccessRequest(BaseModel):
    user_id: str
    gitlab_username: str
    project_id: int
    access_level: str = "developer"


# ── Platform Roles ─────────────────────────────────────────────────────────────

class PlatformRole(BaseModel):
    name: str
    display_name: str
    description: str
    permissions: List[str]
    color: str
    is_system: bool = True
    user_count: int = 0


PLATFORM_ROLES: List[PlatformRole] = [
    PlatformRole(
        name="platform-admin",
        display_name="Platform Administrator",
        description="Full access to all platform features and infrastructure management",
        permissions=["*"],
        color="red",
    ),
    PlatformRole(
        name="devops-engineer",
        display_name="DevOps Engineer",
        description="Manage clusters, pipelines, deployments and infrastructure",
        permissions=[
            "clusters:read", "clusters:write",
            "gitlab:read", "gitlab:write",
            "vms:read", "vms:write",
            "kubernetes:read", "kubernetes:write",
            "observability:read",
        ],
        color="orange",
    ),
    PlatformRole(
        name="developer",
        display_name="Developer",
        description="Deploy and monitor applications, manage CI/CD pipelines",
        permissions=[
            "clusters:read", "gitlab:read", "gitlab:write",
            "kubernetes:read", "observability:read",
        ],
        color="blue",
    ),
    PlatformRole(
        name="viewer",
        display_name="Viewer",
        description="Read-only access to all platform resources",
        permissions=[
            "clusters:read", "gitlab:read", "vms:read",
            "kubernetes:read", "observability:read",
        ],
        color="green",
    ),
    PlatformRole(
        name="security-auditor",
        display_name="Security Auditor",
        description="Read-only access with full audit log visibility",
        permissions=[
            "clusters:read", "gitlab:read", "vms:read",
            "kubernetes:read", "audit:read",
        ],
        color="purple",
    ),
]

GITLAB_ACCESS_LEVELS: Dict[str, int] = {
    "guest": 10,
    "reporter": 20,
    "developer": 30,
    "maintainer": 40,
    "owner": 50,
}

K8S_ROLES = ["viewer", "developer", "admin"]
VM_ACCESS_LEVELS = ["read-only", "standard", "admin"]


# ── Audit Logs ────────────────────────────────────────────────────────────────

class AuditLog(BaseModel):
    id: str
    actor_id: str
    actor_username: str
    action: str
    resource_type: str
    resource_id: Optional[str] = None
    resource_name: Optional[str] = None
    details: Optional[Dict[str, Any]] = None
    ip_address: Optional[str] = None
    success: bool = True
    created_at: str


# ── Summary ────────────────────────────────────────────────────────────────────

class AccessSummary(BaseModel):
    total_users: int = 0
    active_users: int = 0
    disabled_users: int = 0
    total_groups: int = 0
    total_roles: int = 0
    total_cluster_assignments: int = 0
    total_vm_assignments: int = 0
    total_gitlab_assignments: int = 0
    keycloak_connected: bool = False
    keycloak_url: Optional[str] = None
    teleport_connected: bool = False
    teleport_url: Optional[str] = None
