"""
Async Proxmox API client using httpx.AsyncClient.
Mirrors the original synchronous ProxmoxClient but runs in an async context.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger(__name__)


class ProxmoxClient:
    """Async Proxmox VE REST API client."""

    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        port: int = 8006,
        verify_ssl: bool = False,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = f"https://{host}:{port}/api2/json"
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self._user = user
        self._password = password
        # Headers are populated after authenticate()
        self._headers: Dict[str, str] = {}

    # ── Authentication ─────────────────────────────────────────────────────────

    async def authenticate(self) -> None:
        """Obtain a PVE ticket and CSRF token."""
        async with httpx.AsyncClient(verify=self.verify_ssl, timeout=self.timeout) as client:
            resp = await client.post(
                f"{self.base_url}/access/ticket",
                data={"username": self._user, "password": self._password},
            )
            resp.raise_for_status()
            data = resp.json()["data"]
            self._headers = {
                "CSRFPreventionToken": data["CSRFPreventionToken"],
                "Cookie": f"PVEAuthCookie={data['ticket']}",
            }

    # ── HTTP helpers ───────────────────────────────────────────────────────────

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            verify=self.verify_ssl,
            timeout=self.timeout,
            headers=self._headers,
        )

    async def get(self, endpoint: str, **params: Any) -> Any:
        async with self._client() as client:
            resp = await client.get(
                f"{self.base_url}{endpoint}",
                params=params or None,
            )
            resp.raise_for_status()
            return resp.json().get("data")

    async def post(self, endpoint: str, **data: Any) -> Any:
        async with self._client() as client:
            resp = await client.post(
                f"{self.base_url}{endpoint}",
                data=data,
            )
            resp.raise_for_status()
            return resp.json().get("data")

    async def put(self, endpoint: str, **data: Any) -> Any:
        async with self._client() as client:
            resp = await client.put(
                f"{self.base_url}{endpoint}",
                data=data,
            )
            resp.raise_for_status()
            return resp.json().get("data")

    async def delete(self, endpoint: str) -> Any:
        async with self._client() as client:
            resp = await client.delete(f"{self.base_url}{endpoint}")
            resp.raise_for_status()
            return resp.json().get("data")

    async def nodes(self) -> list:
        return await self.get("/nodes")


async def create_client(
    host: str,
    user: str,
    password: str,
    port: int = 8006,
    verify_ssl: bool = False,
) -> ProxmoxClient:
    """Factory: create and authenticate a ProxmoxClient in one call."""
    client = ProxmoxClient(host=host, user=user, password=password, port=port, verify_ssl=verify_ssl)
    await client.authenticate()
    return client
