"""
/api/access — Centralized Access Management API.

Users      GET/POST /access/users
           GET/PATCH/DELETE /access/users/{id}
           POST /access/users/{id}/reset-password
           GET/PUT  /access/users/{id}/roles
           GET/PUT  /access/users/{id}/groups

Roles      GET  /access/roles
           POST /access/roles
           GET  /access/roles/{role_name}
           DELETE /access/roles/{role_name}
           GET  /access/roles/{role_name}/users

Groups     GET  /access/groups
           POST /access/groups
           GET  /access/groups/{group_id}
           PATCH /access/groups/{group_id}
           DELETE /access/groups/{group_id}
           GET  /access/groups/{group_id}/members
           POST /access/groups/{group_id}/members
           DELETE /access/groups/{group_id}/members/{user_id}
           GET  /access/groups/{group_id}/roles
           PUT  /access/groups/{group_id}/roles

Infra      GET/POST/DELETE /access/cluster-assignments
           GET/POST/DELETE /access/vm-assignments
           GET/POST/DELETE /access/gitlab-assignments

Misc       GET /access/summary
           GET /access/keycloak/status
           GET /access/realms
           GET /access/audit-logs
"""
from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from api.deps import get_current_user
from core.config import settings
from models.access import (
    GITLAB_ACCESS_LEVELS,
    PLATFORM_ROLES,
    AccessSummary,
    AddGroupMembersRequest,
    AssignGroupRolesRequest,
    ClusterAccessRequest,
    CreateGroupRequest,
    CreateRoleRequest,
    CreateUserRequest,
    GitLabAccessRequest,
    PlatformRole,
    ResetPasswordRequest,
    UpdateGroupRequest,
    UpdateUserRequest,
    VMAccessRequest,
)
from models.auth import UserResponse
from services.access_control_service import (
    assign_cluster_access,
    assign_gitlab_access,
    assign_vm_access,
    count_assignments,
    list_cluster_assignments,
    list_gitlab_assignments,
    list_vm_assignments,
    revoke_cluster_access,
    revoke_gitlab_access,
    revoke_vm_access,
)
from services.audit_service import list_audit_logs, log_event
from services.gitlab_service import GitLabService
from services.keycloak_service import get_keycloak

router = APIRouter(prefix="/access", tags=["Access Management"])
logger = logging.getLogger(__name__)


def _ip(request: Request) -> str:
    for h in ("X-Forwarded-For", "X-Real-IP"):
        v = request.headers.get(h)
        if v:
            return v.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# ── Summary ───────────────────────────────────────────────────────────────────

@router.get("/summary", response_model=AccessSummary)
async def get_summary(me: UserResponse = Depends(get_current_user)):
    kc = get_keycloak()
    kc_status = await kc.health_check()
    counts = count_assignments()
    users = await kc.list_users() if kc.configured else []
    groups = await kc.list_groups() if kc.configured else []
    roles = await kc.list_realm_roles() if kc.configured else []
    active = sum(1 for u in users if u.get("enabled", True))
    return AccessSummary(
        total_users=len(users),
        active_users=active,
        disabled_users=len(users) - active,
        total_groups=len(groups),
        total_roles=len(roles),
        total_cluster_assignments=counts["clusters"],
        total_vm_assignments=counts["vms"],
        total_gitlab_assignments=counts["gitlab"],
        keycloak_connected=kc_status.get("connected", False),
        keycloak_url=settings.keycloak_url or None,
        teleport_connected=False,
        teleport_url=settings.teleport_proxy_url or None,
    )


# ── Keycloak status ───────────────────────────────────────────────────────────

@router.get("/keycloak/status")
async def keycloak_status(me: UserResponse = Depends(get_current_user)):
    return await get_keycloak().health_check()


# ── Realms ────────────────────────────────────────────────────────────────────

@router.get("/realms")
async def list_realms(me: UserResponse = Depends(get_current_user)):
    """List all Keycloak realms (requires admin credentials)."""
    return await get_keycloak().list_realms()


# ── Users ─────────────────────────────────────────────────────────────────────

@router.get("/users")
async def list_users(
    search: str = Query(""),
    role: Optional[str] = Query(None),
    group: Optional[str] = Query(None),
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    users = await kc.list_users(search=search, realm=realm)

    # Filter by role/group
    if role:
        users = [u for u in users if role in u.get("roles", [])]
    if group:
        users = [u for u in users if group in u.get("groups", [])]

    # Enrich with local access assignments
    cluster_map: dict = {}
    vm_map: dict = {}
    gitlab_map: dict = {}
    for ca in list_cluster_assignments():
        cluster_map.setdefault(ca["user_id"], []).append(ca)
    for va in list_vm_assignments():
        vm_map.setdefault(va["user_id"], []).append(va)
    for ga in list_gitlab_assignments():
        gitlab_map.setdefault(ga["user_id"], []).append(ga)

    result = []
    for u in users:
        uid = u["id"]
        result.append({
            **u,
            "cluster_assignments": cluster_map.get(uid, []),
            "vm_assignments": vm_map.get(uid, []),
            "gitlab_assignments": gitlab_map.get(uid, []),
        })
    return result


@router.post("/users", status_code=201)
async def create_user(
    body: CreateUserRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    if not kc.configured:
        raise HTTPException(400, "Keycloak is not configured")
    try:
        user_id = await kc.create_user(
            username=body.username,
            email=body.email,
            password=body.password,
            first_name=body.first_name or "",
            last_name=body.last_name or "",
            enabled=body.enabled,
            temporary_password=body.temporary_password,
            roles=body.roles,
            groups=body.groups,
            realm=realm,
        )
    except RuntimeError as exc:
        log_event(
            me.id, me.username, "create_user", "user",
            resource_name=body.username,
            details={"error": str(exc)},
            ip_address=_ip(request),
            success=False,
        )
        raise HTTPException(400, str(exc))

    log_event(
        me.id, me.username, "create_user", "user",
        resource_id=user_id, resource_name=body.username,
        details={"email": body.email, "roles": body.roles, "groups": body.groups},
        ip_address=_ip(request),
    )
    return {"id": user_id, "username": body.username, "message": "User created"}


@router.get("/users/{user_id}")
async def get_user(
    user_id: str,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    user = await kc.get_user(user_id, realm=realm)
    if not user:
        raise HTTPException(404, "User not found")
    user["cluster_assignments"] = list_cluster_assignments(user_id=user_id)
    user["vm_assignments"] = list_vm_assignments(user_id=user_id)
    user["gitlab_assignments"] = list_gitlab_assignments(user_id=user_id)
    return user


@router.patch("/users/{user_id}")
async def update_user(
    user_id: str,
    body: UpdateUserRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    fields = body.model_dump(exclude_none=True)
    roles = fields.pop("roles", None)
    groups = fields.pop("groups", None)

    ok = await kc.update_user(user_id, realm, **fields) if fields else True
    if roles is not None:
        await kc.set_user_roles(user_id, roles, realm=realm)
    if groups is not None:
        await kc.set_user_groups(user_id, groups, realm=realm)

    log_event(
        me.id, me.username, "update_user", "user",
        resource_id=user_id,
        details={**fields, "roles_updated": roles is not None, "groups_updated": groups is not None},
        ip_address=_ip(request),
        success=ok,
    )
    return {"updated": ok}


# Keep PUT for backward compat
@router.put("/users/{user_id}")
async def update_user_put(
    user_id: str,
    body: UpdateUserRequest,
    request: Request,
    me: UserResponse = Depends(get_current_user),
):
    return await update_user(user_id, body, request, me)


@router.post("/users/{user_id}/disable")
async def disable_user(
    user_id: str,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.disable_user(user_id, realm=realm)
    log_event(
        me.id, me.username, "disable_user", "user",
        resource_id=user_id, ip_address=_ip(request), success=ok,
    )
    return {"disabled": ok}


@router.post("/users/{user_id}/enable")
async def enable_user(
    user_id: str,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.enable_user(user_id, realm=realm)
    log_event(
        me.id, me.username, "enable_user", "user",
        resource_id=user_id, ip_address=_ip(request), success=ok,
    )
    return {"enabled": ok}


@router.post("/users/{user_id}/reset-password")
async def reset_password(
    user_id: str,
    body: ResetPasswordRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.reset_password(user_id, body.new_password, temporary=body.temporary, realm=realm)
    log_event(
        me.id, me.username, "reset_password", "user",
        resource_id=user_id,
        details={"temporary": body.temporary},
        ip_address=_ip(request),
        success=ok,
    )
    if not ok:
        raise HTTPException(400, "Password reset failed")
    return {"reset": True}


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.delete_user(user_id, realm=realm)
    log_event(
        me.id, me.username, "delete_user", "user",
        resource_id=user_id, ip_address=_ip(request), success=ok,
    )
    return {"deleted": ok}


@router.get("/users/{user_id}/roles")
async def get_user_roles(
    user_id: str,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return await get_keycloak().get_user_roles(user_id, realm=realm)


@router.put("/users/{user_id}/roles")
async def set_user_roles(
    user_id: str,
    body: AssignGroupRolesRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.set_user_roles(user_id, body.role_names, realm=realm)
    log_event(
        me.id, me.username, "set_user_roles", "user",
        resource_id=user_id, details={"roles": body.role_names},
        ip_address=_ip(request), success=ok,
    )
    return {"updated": ok}


@router.get("/users/{user_id}/groups")
async def get_user_groups(
    user_id: str,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return await get_keycloak().get_user_groups(user_id, realm=realm)


# ── Roles ─────────────────────────────────────────────────────────────────────

@router.get("/roles")
async def list_roles(
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    kc_roles = await kc.list_realm_roles(realm=realm)

    result = []
    platform_names = {pr.name for pr in PLATFORM_ROLES}

    for pr in PLATFORM_ROLES:
        result.append(pr)

    for kr in kc_roles:
        if kr["name"] not in platform_names:
            result.append(
                PlatformRole(
                    name=kr["name"],
                    display_name=kr["name"].replace("-", " ").title(),
                    description=kr.get("description", ""),
                    permissions=[],
                    color="gray",
                    is_system=False,
                )
            )
    return result


@router.post("/roles", status_code=201)
async def create_role(
    body: CreateRoleRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    if not kc.configured:
        raise HTTPException(400, "Keycloak is not configured")
    ok = await kc.create_realm_role(body.name, body.description or "", realm=realm)
    if not ok:
        raise HTTPException(400, f"Failed to create role '{body.name}'")
    log_event(
        me.id, me.username, "create_role", "role",
        resource_name=body.name,
        details={"description": body.description},
        ip_address=_ip(request),
    )
    return {"name": body.name, "created": True}


@router.get("/roles/{role_name}")
async def get_role(
    role_name: str,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    role = await get_keycloak().get_realm_role(unquote(role_name), realm=realm)
    if not role:
        raise HTTPException(404, "Role not found")
    return role


@router.delete("/roles/{role_name}")
async def delete_role(
    role_name: str,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.delete_realm_role(unquote(role_name), realm=realm)
    log_event(
        me.id, me.username, "delete_role", "role",
        resource_name=role_name, ip_address=_ip(request), success=ok,
    )
    return {"deleted": ok}


@router.get("/roles/{role_name}/users")
async def get_role_users(
    role_name: str,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return await get_keycloak().get_role_users(unquote(role_name), realm=realm)


# ── Groups ────────────────────────────────────────────────────────────────────

@router.get("/groups")
async def list_groups(
    search: str = Query(""),
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return await get_keycloak().list_groups(search=search, realm=realm)


@router.post("/groups", status_code=201)
async def create_group(
    body: CreateGroupRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    if not kc.configured:
        raise HTTPException(400, "Keycloak is not configured")

    attrs = {}
    if body.description:
        attrs["description"] = body.description

    try:
        group_id = await kc.create_group(body.name, attributes=attrs or None, realm=realm)
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))

    if body.roles:
        await kc.assign_roles_to_group(group_id, body.roles, realm=realm)

    log_event(
        me.id, me.username, "create_group", "group",
        resource_id=group_id, resource_name=body.name,
        details={"roles": body.roles},
        ip_address=_ip(request),
    )
    return {"id": group_id, "name": body.name, "created": True}


@router.get("/groups/{group_id}")
async def get_group(
    group_id: str,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    group = await get_keycloak().get_group(group_id, realm=realm)
    if not group:
        raise HTTPException(404, "Group not found")
    return group


@router.patch("/groups/{group_id}")
async def update_group(
    group_id: str,
    body: UpdateGroupRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    attrs = {}
    if body.description is not None:
        attrs["description"] = body.description

    ok = await kc.update_group(group_id, name=body.name, attributes=attrs or None, realm=realm)
    if body.roles is not None:
        await kc.set_group_roles(group_id, body.roles, realm=realm)

    log_event(
        me.id, me.username, "update_group", "group",
        resource_id=group_id,
        details={"name": body.name, "roles_updated": body.roles is not None},
        ip_address=_ip(request),
        success=ok,
    )
    return {"updated": ok}


@router.delete("/groups/{group_id}")
async def delete_group(
    group_id: str,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.delete_group(group_id, realm=realm)
    log_event(
        me.id, me.username, "delete_group", "group",
        resource_id=group_id, ip_address=_ip(request), success=ok,
    )
    return {"deleted": ok}


@router.get("/groups/{group_id}/members")
async def get_group_members(
    group_id: str,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return await get_keycloak().get_group_members(group_id, realm=realm)


@router.post("/groups/{group_id}/members")
async def add_group_members(
    group_id: str,
    body: AddGroupMembersRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    results = []
    for uid in body.user_ids:
        ok = await kc.add_user_to_group(uid, group_id, realm=realm)
        results.append({"user_id": uid, "added": ok})
        if ok:
            log_event(
                me.id, me.username, "add_user_to_group", "group",
                resource_id=group_id,
                details={"user_id": uid},
                ip_address=_ip(request),
            )
    return {"results": results}


@router.delete("/groups/{group_id}/members/{user_id}")
async def remove_group_member(
    group_id: str,
    user_id: str,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.remove_user_from_group(user_id, group_id, realm=realm)
    log_event(
        me.id, me.username, "remove_user_from_group", "group",
        resource_id=group_id,
        details={"user_id": user_id},
        ip_address=_ip(request),
        success=ok,
    )
    return {"removed": ok}


@router.get("/groups/{group_id}/roles")
async def get_group_roles(
    group_id: str,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return await get_keycloak().get_group_roles(group_id, realm=realm)


@router.put("/groups/{group_id}/roles")
async def set_group_roles(
    group_id: str,
    body: AssignGroupRolesRequest,
    request: Request,
    realm: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    kc = get_keycloak()
    ok = await kc.set_group_roles(group_id, body.role_names, realm=realm)
    log_event(
        me.id, me.username, "set_group_roles", "group",
        resource_id=group_id, details={"roles": body.role_names},
        ip_address=_ip(request), success=ok,
    )
    return {"updated": ok}


# ── Cluster Access ─────────────────────────────────────────────────────────────

@router.get("/cluster-assignments")
async def list_cluster_access(
    user_id: Optional[str] = Query(None),
    cluster_id: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return list_cluster_assignments(user_id=user_id, cluster_id=cluster_id)


@router.post("/cluster-assignments", status_code=201)
async def assign_cluster(
    body: ClusterAccessRequest,
    request: Request,
    me: UserResponse = Depends(get_current_user),
):
    try:
        from services.cluster_store import get_store
        store = get_store()
        cluster = store.get(body.cluster_id)
        cluster_name = cluster.name if cluster else body.cluster_id
    except Exception:
        cluster_name = body.cluster_id

    row = assign_cluster_access(
        user_id=body.user_id,
        username=body.user_id,
        cluster_id=body.cluster_id,
        cluster_name=cluster_name,
        allowed_namespaces=body.allowed_namespaces,
        k8s_role=body.k8s_role,
    )
    log_event(
        me.id, me.username, "assign_cluster_access", "cluster",
        resource_id=body.cluster_id, resource_name=cluster_name,
        details={"user_id": body.user_id, "k8s_role": body.k8s_role,
                 "namespaces": body.allowed_namespaces},
        ip_address=_ip(request),
    )
    return row


@router.delete("/cluster-assignments")
async def revoke_cluster(
    user_id: str,
    cluster_id: str,
    request: Request,
    me: UserResponse = Depends(get_current_user),
):
    ok = revoke_cluster_access(user_id, cluster_id)
    log_event(
        me.id, me.username, "revoke_cluster_access", "cluster",
        resource_id=cluster_id, details={"user_id": user_id},
        ip_address=_ip(request), success=ok,
    )
    return {"revoked": ok}


# ── VM Access ─────────────────────────────────────────────────────────────────

@router.get("/vm-assignments")
async def list_vm_access(
    user_id: Optional[str] = Query(None),
    environment: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return list_vm_assignments(user_id=user_id, environment=environment)


@router.post("/vm-assignments", status_code=201)
async def assign_vm(
    body: VMAccessRequest,
    request: Request,
    me: UserResponse = Depends(get_current_user),
):
    row = assign_vm_access(
        user_id=body.user_id,
        username=body.user_id,
        vm_name=body.vm_name,
        vm_host=body.vm_host,
        environment=body.environment,
        access_level=body.access_level,
        ssh_user=body.ssh_user,
        teleport_role=body.teleport_role,
    )
    log_event(
        me.id, me.username, "assign_vm_access", "vm",
        resource_name=body.vm_name,
        details={"user_id": body.user_id, "access_level": body.access_level,
                 "environment": body.environment},
        ip_address=_ip(request),
    )
    return row


@router.delete("/vm-assignments")
async def revoke_vm(
    user_id: str,
    vm_name: str,
    request: Request,
    me: UserResponse = Depends(get_current_user),
):
    ok = revoke_vm_access(user_id, vm_name)
    log_event(
        me.id, me.username, "revoke_vm_access", "vm",
        resource_name=vm_name, details={"user_id": user_id},
        ip_address=_ip(request), success=ok,
    )
    return {"revoked": ok}


# ── GitLab Access ─────────────────────────────────────────────────────────────

@router.get("/gitlab-assignments")
async def list_gitlab_access(
    user_id: Optional[str] = Query(None),
    project_id: Optional[int] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return list_gitlab_assignments(user_id=user_id, project_id=project_id)


@router.post("/gitlab-assignments", status_code=201)
async def assign_gitlab(
    body: GitLabAccessRequest,
    request: Request,
    me: UserResponse = Depends(get_current_user),
):
    access_int = GITLAB_ACCESS_LEVELS.get(body.access_level, 30)
    project_name = f"project-{body.project_id}"
    project_url = None
    gitlab_user_id = None

    try:
        gl = GitLabService(settings.gitlab_url, settings.gitlab_token)
        async with gl._client() as c:
            proj_r = await c.get(f"/projects/{body.project_id}")
            if proj_r.status_code == 200:
                proj = proj_r.json()
                project_name = proj.get("name", project_name)
                project_url = proj.get("web_url")
            user_r = await c.get("/users", params={"username": body.gitlab_username})
            if user_r.status_code == 200 and user_r.json():
                gitlab_user_id = user_r.json()[0]["id"]
                await c.post(
                    f"/projects/{body.project_id}/members",
                    json={"user_id": gitlab_user_id, "access_level": access_int},
                )
    except Exception as exc:
        logger.warning("GitLab member add warning: %s", exc)

    row = assign_gitlab_access(
        user_id=body.user_id,
        username=body.gitlab_username,
        gitlab_user_id=gitlab_user_id,
        project_id=body.project_id,
        project_name=project_name,
        project_url=project_url,
        access_level=body.access_level,
        access_level_int=access_int,
    )
    log_event(
        me.id, me.username, "assign_gitlab_access", "gitlab_project",
        resource_id=str(body.project_id), resource_name=project_name,
        details={"user_id": body.user_id, "gitlab_username": body.gitlab_username,
                 "access_level": body.access_level},
        ip_address=_ip(request),
    )
    return row


@router.delete("/gitlab-assignments")
async def revoke_gitlab(
    user_id: str,
    project_id: int,
    request: Request,
    me: UserResponse = Depends(get_current_user),
):
    ok = revoke_gitlab_access(user_id, project_id)
    log_event(
        me.id, me.username, "revoke_gitlab_access", "gitlab_project",
        resource_id=str(project_id), details={"user_id": user_id},
        ip_address=_ip(request), success=ok,
    )
    return {"revoked": ok}


# ── Audit Logs ────────────────────────────────────────────────────────────────

@router.get("/audit-logs")
async def get_audit_logs(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    resource_type: Optional[str] = Query(None),
    actor: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    me: UserResponse = Depends(get_current_user),
):
    return list_audit_logs(
        limit=limit,
        offset=offset,
        resource_type=resource_type,
        actor_username=actor,
        action=action,
    )
