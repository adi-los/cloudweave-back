"""
Keycloak Admin REST API service.
Manages users, roles, and groups in a Keycloak realm.

All configuration comes from environment variables:
  KEYCLOAK_URL, KEYCLOAK_REALM, KEYCLOAK_ADMIN_USERNAME, KEYCLOAK_ADMIN_PASSWORD

Every public method accepts an optional `realm` parameter.
If omitted, defaults to KEYCLOAK_REALM from env.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import httpx

from core.config import settings

logger = logging.getLogger(__name__)


class KeycloakService:
    """Async wrapper around Keycloak Admin REST API."""

    def __init__(self) -> None:
        self._base = settings.keycloak_url.rstrip("/")
        self._default_realm = settings.keycloak_realm
        self._admin_user = settings.keycloak_admin_username
        self._admin_pass = settings.keycloak_admin_password
        self._token: Optional[str] = None

    # ── Availability ──────────────────────────────────────────────────────────

    @property
    def configured(self) -> bool:
        return bool(
            self._base
            and self._base not in ("", "http://localhost:8080")
            and self._admin_user
            and self._admin_pass
        )

    def _r(self, realm: Optional[str]) -> str:
        """Resolve realm: explicit override or env default."""
        return realm or self._default_realm

    # ── Token management ──────────────────────────────────────────────────────

    async def _refresh_token(self) -> str:
        async with httpx.AsyncClient(timeout=10, verify=False) as c:
            r = await c.post(
                f"{self._base}/realms/master/protocol/openid-connect/token",
                data={
                    "client_id": "admin-cli",
                    "username": self._admin_user,
                    "password": self._admin_pass,
                    "grant_type": "password",
                },
            )
            r.raise_for_status()
            self._token = r.json()["access_token"]
            return self._token

    def _auth_header(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    async def _headers(self) -> Dict[str, str]:
        if not self._token:
            await self._refresh_token()
        return self._auth_header()

    def _url(self, path: str, realm: Optional[str] = None) -> str:
        return f"{self._base}/admin/realms/{self._r(realm)}{path}"

    async def _req(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: Optional[Dict] = None,
        realm: Optional[str] = None,
    ) -> httpx.Response:
        headers = await self._headers()
        url = self._url(path, realm)
        async with httpx.AsyncClient(timeout=15, verify=False) as c:
            r = await c.request(method, url, headers=headers, json=body, params=params)
            if r.status_code == 401:
                # Token expired — force refresh and retry once
                self._token = None
                await self._refresh_token()
                headers = self._auth_header()
                r = await c.request(method, url, headers=headers, json=body, params=params)
            return r

    async def _get(self, path: str, realm: Optional[str] = None, **params: Any) -> Any:
        r = await self._req("GET", path, params=params or None, realm=realm)
        r.raise_for_status()
        return r.json()

    async def _post(self, path: str, body: Any, realm: Optional[str] = None) -> httpx.Response:
        return await self._req("POST", path, body=body, realm=realm)

    async def _put(self, path: str, body: Any, realm: Optional[str] = None) -> httpx.Response:
        return await self._req("PUT", path, body=body, realm=realm)

    async def _delete(self, path: str, body: Any = None, realm: Optional[str] = None) -> httpx.Response:
        return await self._req("DELETE", path, body=body, realm=realm)

    # ── Realms ────────────────────────────────────────────────────────────────

    async def list_realms(self) -> List[Dict]:
        """List all realms available in this Keycloak instance (master admin required)."""
        if not self.configured:
            return []
        try:
            headers = await self._headers()
            async with httpx.AsyncClient(timeout=15, verify=False) as c:
                r = await c.get(f"{self._base}/admin/realms", headers=headers)
                if r.status_code == 401:
                    await self._refresh_token()
                    headers = await self._headers()
                    r = await c.get(f"{self._base}/admin/realms", headers=headers)
                r.raise_for_status()
                return [
                    {
                        "id": realm["id"],
                        "realm": realm["realm"],
                        "display_name": realm.get("displayName") or realm["realm"],
                        "enabled": realm.get("enabled", True),
                        "user_count": realm.get("usersCount", 0),
                    }
                    for realm in r.json()
                ]
        except Exception as exc:
            logger.error("list_realms error: %s", exc)
            return []

    # ── Health ────────────────────────────────────────────────────────────────

    async def health_check(self, realm: Optional[str] = None) -> Dict[str, Any]:
        target = self._r(realm)
        if not self.configured:
            return {"connected": False, "reason": "not_configured"}
        try:
            async with httpx.AsyncClient(timeout=5, verify=False) as c:
                r = await c.get(f"{self._base}/realms/{target}")
            if r.status_code == 200:
                data = r.json()
                return {
                    "connected": True,
                    "realm": data.get("realm"),
                    "display_name": data.get("displayName", target),
                    "url": self._base,
                }
        except Exception as exc:
            logger.warning("Keycloak health check failed: %s", exc)
        return {"connected": False, "reason": "unreachable", "url": self._base}

    # ── Users ─────────────────────────────────────────────────────────────────

    async def list_users(
        self,
        search: str = "",
        max_results: int = 200,
        realm: Optional[str] = None,
    ) -> List[Dict]:
        if not self.configured:
            return []
        try:
            kw: Dict[str, Any] = {"max": max_results, "briefRepresentation": False}
            if search:
                kw["search"] = search
            users = await self._get("/users", realm, **kw)
            result = []
            for u in users:
                roles = await self._user_realm_roles(u["id"], realm)
                groups = await self._user_groups(u["id"], realm)
                result.append(_normalise_user(u, roles, groups))
            return result
        except Exception as exc:
            logger.error("list_users error: %s", exc)
            return []

    async def get_user(self, user_id: str, realm: Optional[str] = None) -> Optional[Dict]:
        if not self.configured:
            return None
        try:
            u = await self._get(f"/users/{user_id}", realm)
            roles = await self._user_realm_roles(user_id, realm)
            groups = await self._user_groups(user_id, realm)
            return _normalise_user(u, roles, groups)
        except Exception as exc:
            logger.error("get_user %s error: %s", user_id, exc)
            return None

    async def create_user(
        self,
        username: str,
        email: str,
        password: str,
        first_name: str = "",
        last_name: str = "",
        enabled: bool = True,
        temporary_password: bool = False,
        roles: Optional[List[str]] = None,
        groups: Optional[List[str]] = None,
        realm: Optional[str] = None,
    ) -> str:
        if not self.configured:
            raise RuntimeError("Keycloak is not configured")
        payload: Dict[str, Any] = {
            "username": username,
            "email": email,
            "firstName": first_name,
            "lastName": last_name,
            "enabled": enabled,
            "credentials": [
                {"type": "password", "value": password, "temporary": temporary_password}
            ],
        }
        r = await self._post("/users", payload, realm)
        if r.status_code not in (200, 201):
            detail = r.text
            try:
                detail = r.json().get("errorMessage", detail)
            except Exception:
                pass
            raise RuntimeError(f"Keycloak create user failed: {detail}")

        location = r.headers.get("Location", "")
        user_id = location.rstrip("/").split("/")[-1]
        if not user_id:
            raise RuntimeError("Keycloak did not return user ID in Location header")

        if roles:
            await self.assign_roles(user_id, roles, realm)
        if groups:
            for gid in groups:
                await self.add_user_to_group(user_id, gid, realm)
        return user_id

    async def update_user(self, user_id: str, realm: Optional[str] = None, **fields: Any) -> bool:
        if not self.configured:
            return False
        mapping = {
            "email": "email",
            "first_name": "firstName",
            "last_name": "lastName",
            "enabled": "enabled",
        }
        payload = {
            mapping[k]: v
            for k, v in fields.items()
            if k in mapping and v is not None
        }
        if not payload:
            return True
        r = await self._put(f"/users/{user_id}", payload, realm)
        return r.status_code in (200, 204)

    async def disable_user(self, user_id: str, realm: Optional[str] = None) -> bool:
        return await self.update_user(user_id, realm, enabled=False)

    async def enable_user(self, user_id: str, realm: Optional[str] = None) -> bool:
        return await self.update_user(user_id, realm, enabled=True)

    async def delete_user(self, user_id: str, realm: Optional[str] = None) -> bool:
        if not self.configured:
            return False
        try:
            r = await self._delete(f"/users/{user_id}", realm=realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("delete_user %s error: %s", user_id, exc)
            return False

    async def reset_password(
        self,
        user_id: str,
        new_password: str,
        temporary: bool = False,
        realm: Optional[str] = None,
    ) -> bool:
        if not self.configured:
            return False
        try:
            r = await self._put(
                f"/users/{user_id}/reset-password",
                {"type": "password", "value": new_password, "temporary": temporary},
                realm,
            )
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("reset_password %s error: %s", user_id, exc)
            return False

    # ── User roles ────────────────────────────────────────────────────────────

    async def _user_realm_roles(self, user_id: str, realm: Optional[str] = None) -> List[str]:
        try:
            data = await self._get(f"/users/{user_id}/role-mappings/realm", realm)
            return [r["name"] for r in data]
        except Exception:
            return []

    async def get_user_roles(self, user_id: str, realm: Optional[str] = None) -> List[Dict]:
        if not self.configured:
            return []
        try:
            return await self._get(f"/users/{user_id}/role-mappings/realm", realm)
        except Exception as exc:
            logger.error("get_user_roles %s error: %s", user_id, exc)
            return []

    async def assign_roles(
        self, user_id: str, role_names: List[str], realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            all_roles = await self._get("/roles", realm)
            to_assign = [r for r in all_roles if r["name"] in role_names]
            if not to_assign:
                return True
            r = await self._post(f"/users/{user_id}/role-mappings/realm", to_assign, realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("assign_roles %s error: %s", user_id, exc)
            return False

    async def set_user_roles(
        self, user_id: str, role_names: List[str], realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            current = await self._get(f"/users/{user_id}/role-mappings/realm", realm)
            if current:
                r = await self._delete(f"/users/{user_id}/role-mappings/realm", current, realm)
                if r.status_code not in (200, 204):
                    return False
            if not role_names:
                return True
            return await self.assign_roles(user_id, role_names, realm)
        except Exception as exc:
            logger.error("set_user_roles %s error: %s", user_id, exc)
            return False

    async def remove_roles(
        self, user_id: str, role_names: List[str], realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            all_roles = await self._get("/roles", realm)
            to_remove = [r for r in all_roles if r["name"] in role_names]
            if not to_remove:
                return True
            r = await self._delete(f"/users/{user_id}/role-mappings/realm", to_remove, realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("remove_roles %s error: %s", user_id, exc)
            return False

    # ── User groups ───────────────────────────────────────────────────────────

    async def _user_groups(self, user_id: str, realm: Optional[str] = None) -> List[str]:
        try:
            data = await self._get(f"/users/{user_id}/groups", realm)
            return [g["name"] for g in data]
        except Exception:
            return []

    async def get_user_groups(self, user_id: str, realm: Optional[str] = None) -> List[Dict]:
        if not self.configured:
            return []
        try:
            return await self._get(f"/users/{user_id}/groups", realm)
        except Exception as exc:
            logger.error("get_user_groups %s error: %s", user_id, exc)
            return []

    # ── Realm Roles ───────────────────────────────────────────────────────────

    async def list_realm_roles(self, realm: Optional[str] = None) -> List[Dict]:
        if not self.configured:
            return []
        try:
            roles = await self._get("/roles", realm)
            return [
                r for r in roles
                if not r["name"].startswith("default-roles")
                and r["name"] not in ("uma_authorization", "offline_access")
            ]
        except Exception as exc:
            logger.error("list_realm_roles error: %s", exc)
            return []

    async def get_realm_role(self, role_name: str, realm: Optional[str] = None) -> Optional[Dict]:
        if not self.configured:
            return None
        try:
            from urllib.parse import quote
            return await self._get(f"/roles/{quote(role_name)}", realm)
        except Exception as exc:
            logger.error("get_realm_role %s error: %s", role_name, exc)
            return None

    async def create_realm_role(
        self, name: str, description: str = "", realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            r = await self._post("/roles", {"name": name, "description": description}, realm)
            return r.status_code in (200, 201, 204)
        except Exception as exc:
            logger.error("create_realm_role %s error: %s", name, exc)
            return False

    async def delete_realm_role(self, role_name: str, realm: Optional[str] = None) -> bool:
        if not self.configured:
            return False
        try:
            from urllib.parse import quote
            r = await self._delete(f"/roles/{quote(role_name)}", realm=realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("delete_realm_role %s error: %s", role_name, exc)
            return False

    async def get_role_users(self, role_name: str, realm: Optional[str] = None) -> List[Dict]:
        if not self.configured:
            return []
        try:
            from urllib.parse import quote
            users = await self._get(f"/roles/{quote(role_name)}/users", realm)
            return [
                {
                    "id": u["id"],
                    "username": u.get("username", ""),
                    "email": u.get("email", ""),
                    "enabled": u.get("enabled", True),
                }
                for u in users
            ]
        except Exception as exc:
            logger.error("get_role_users %s error: %s", role_name, exc)
            return []

    # ── Groups ────────────────────────────────────────────────────────────────

    async def list_groups(self, search: str = "", realm: Optional[str] = None) -> List[Dict]:
        if not self.configured:
            return []
        try:
            kw: Dict[str, Any] = {"briefRepresentation": False}
            if search:
                kw["search"] = search
            groups = await self._get("/groups", realm, **kw)
            result = []
            for g in groups:
                members_count = await self._group_member_count(g["id"], realm)
                result.append(_normalise_group(g, members_count))
            return result
        except Exception as exc:
            logger.error("list_groups error: %s", exc)
            return []

    async def get_group(self, group_id: str, realm: Optional[str] = None) -> Optional[Dict]:
        if not self.configured:
            return None
        try:
            g = await self._get(f"/groups/{group_id}", realm)
            members_count = await self._group_member_count(group_id, realm)
            roles = await self._group_roles(group_id, realm)
            return {**_normalise_group(g, members_count), "roles": roles}
        except Exception as exc:
            logger.error("get_group %s error: %s", group_id, exc)
            return None

    async def create_group(
        self,
        name: str,
        attributes: Optional[Dict] = None,
        realm: Optional[str] = None,
    ) -> str:
        if not self.configured:
            raise RuntimeError("Keycloak is not configured")
        payload: Dict[str, Any] = {"name": name}
        if attributes:
            payload["attributes"] = {k: [v] for k, v in attributes.items()}
        r = await self._post("/groups", payload, realm)
        if r.status_code not in (200, 201, 204):
            detail = r.text
            try:
                detail = r.json().get("errorMessage", detail)
            except Exception:
                pass
            raise RuntimeError(f"Keycloak create group failed: {detail}")
        location = r.headers.get("Location", "")
        group_id = location.rstrip("/").split("/")[-1]
        return group_id

    async def update_group(
        self,
        group_id: str,
        name: Optional[str] = None,
        attributes: Optional[Dict] = None,
        realm: Optional[str] = None,
    ) -> bool:
        if not self.configured:
            return False
        try:
            payload: Dict[str, Any] = {}
            if name is not None:
                payload["name"] = name
            if attributes is not None:
                payload["attributes"] = {k: [v] for k, v in attributes.items()}
            if not payload:
                return True
            r = await self._put(f"/groups/{group_id}", payload, realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("update_group %s error: %s", group_id, exc)
            return False

    async def delete_group(self, group_id: str, realm: Optional[str] = None) -> bool:
        if not self.configured:
            return False
        try:
            r = await self._delete(f"/groups/{group_id}", realm=realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("delete_group %s error: %s", group_id, exc)
            return False

    async def get_group_members(self, group_id: str, realm: Optional[str] = None) -> List[Dict]:
        if not self.configured:
            return []
        try:
            users = await self._get(f"/groups/{group_id}/members", realm)
            return [
                {
                    "id": u["id"],
                    "username": u.get("username", ""),
                    "email": u.get("email", ""),
                    "first_name": u.get("firstName", ""),
                    "last_name": u.get("lastName", ""),
                    "enabled": u.get("enabled", True),
                }
                for u in users
            ]
        except Exception as exc:
            logger.error("get_group_members %s error: %s", group_id, exc)
            return []

    async def add_user_to_group(
        self, user_id: str, group_id: str, realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            r = await self._put(f"/users/{user_id}/groups/{group_id}", {}, realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("add_user_to_group %s→%s error: %s", user_id, group_id, exc)
            return False

    async def remove_user_from_group(
        self, user_id: str, group_id: str, realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            r = await self._delete(f"/users/{user_id}/groups/{group_id}", realm=realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("remove_user_from_group %s→%s error: %s", user_id, group_id, exc)
            return False

    async def set_user_groups(
        self, user_id: str, group_ids: List[str], realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            current = await self._get(f"/users/{user_id}/groups", realm)
            current_ids = {g["id"] for g in current}
            target_ids = set(group_ids)
            for gid in current_ids - target_ids:
                await self.remove_user_from_group(user_id, gid, realm)
            for gid in target_ids - current_ids:
                await self.add_user_to_group(user_id, gid, realm)
            return True
        except Exception as exc:
            logger.error("set_user_groups %s error: %s", user_id, exc)
            return False

    # ── Group roles ───────────────────────────────────────────────────────────

    async def _group_roles(self, group_id: str, realm: Optional[str] = None) -> List[str]:
        try:
            data = await self._get(f"/groups/{group_id}/role-mappings/realm", realm)
            return [r["name"] for r in data]
        except Exception:
            return []

    async def get_group_roles(self, group_id: str, realm: Optional[str] = None) -> List[Dict]:
        if not self.configured:
            return []
        try:
            return await self._get(f"/groups/{group_id}/role-mappings/realm", realm)
        except Exception as exc:
            logger.error("get_group_roles %s error: %s", group_id, exc)
            return []

    async def assign_roles_to_group(
        self, group_id: str, role_names: List[str], realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            all_roles = await self._get("/roles", realm)
            to_assign = [r for r in all_roles if r["name"] in role_names]
            if not to_assign:
                return True
            r = await self._post(f"/groups/{group_id}/role-mappings/realm", to_assign, realm)
            return r.status_code in (200, 204)
        except Exception as exc:
            logger.error("assign_roles_to_group %s error: %s", group_id, exc)
            return False

    async def set_group_roles(
        self, group_id: str, role_names: List[str], realm: Optional[str] = None
    ) -> bool:
        if not self.configured:
            return False
        try:
            current = await self._get(f"/groups/{group_id}/role-mappings/realm", realm)
            if current:
                r = await self._delete(f"/groups/{group_id}/role-mappings/realm", current, realm)
                if r.status_code not in (200, 204):
                    return False
            if not role_names:
                return True
            return await self.assign_roles_to_group(group_id, role_names, realm)
        except Exception as exc:
            logger.error("set_group_roles %s error: %s", group_id, exc)
            return False

    # ── Internal helpers ──────────────────────────────────────────────────────

    async def _group_member_count(self, group_id: str, realm: Optional[str] = None) -> int:
        try:
            data = await self._get(f"/groups/{group_id}/members", realm, max=0, briefRepresentation=True)
            return len(data)
        except Exception:
            return 0


# ── Normalisation ──────────────────────────────────────────────────────────────

def _normalise_user(u: Dict, roles: List[str], groups: List[str]) -> Dict:
    return {
        "id": u["id"],
        "username": u.get("username", ""),
        "email": u.get("email", ""),
        "first_name": u.get("firstName", ""),
        "last_name": u.get("lastName", ""),
        "enabled": u.get("enabled", True),
        "roles": roles,
        "groups": groups,
        "created_timestamp": u.get("createdTimestamp"),
    }


def _normalise_group(g: Dict, member_count: int = 0) -> Dict:
    raw_attrs = g.get("attributes", {})
    attrs = {k: (v[0] if isinstance(v, list) and v else v) for k, v in raw_attrs.items()}
    return {
        "id": g["id"],
        "name": g.get("name", ""),
        "path": g.get("path", ""),
        "member_count": member_count,
        "attributes": attrs,
        "sub_groups": g.get("subGroups", []),
    }


# ── Singleton ──────────────────────────────────────────────────────────────────

_svc: Optional[KeycloakService] = None


def get_keycloak() -> KeycloakService:
    global _svc
    if _svc is None:
        _svc = KeycloakService()
    return _svc
