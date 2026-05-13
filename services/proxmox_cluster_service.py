"""
proxmox_cluster_service.py — Create Proxmox clusters and join nodes via API.

Mirrors the logic in API-Proxmox/Cluster/cluster.py but runs async.

Key operations:
  create_cluster  POST /cluster/config           → create a new cluster
  join_node       GET+POST /cluster/config/join  → join a standalone node
  remove_node     DELETE /cluster/config/nodes/{node}
  cluster_status  GET /cluster/status
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from services.proxmox_client import ProxmoxClient, create_client

logger = logging.getLogger(__name__)

USER = "root@pam"


# ── Task polling ───────────────────────────────────────────────────────────────

async def wait_for_task(
    client: ProxmoxClient,
    node: str,
    upid: str,
    timeout: int = 300,
) -> str:
    """
    Poll a Proxmox task until it stops.
    Handles connection drops (pveproxy restarts during cluster join).
    Returns the exitstatus string: 'OK' on success, anything else on failure.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    reconnects = 0

    while asyncio.get_event_loop().time() < deadline:
        try:
            s = await client.get(f"/nodes/{node}/tasks/{upid}/status")
            if s and s.get("status") == "stopped":
                return s.get("exitstatus", "unknown")
        except Exception as exc:
            reconnects += 1
            logger.debug("Task poll: connection lost (%s), reconnecting #%d ...", exc, reconnects)
            await asyncio.sleep(5)
            try:
                await client.authenticate()
            except Exception:
                pass  # still booting — retry next iteration
            continue

        await asyncio.sleep(3)

    return "timeout"


# ── Cluster create ─────────────────────────────────────────────────────────────

async def create_cluster(
    host: str,
    password: str,
    cluster_name: str,
    link0: Optional[str] = None,
    link1: Optional[str] = None,
) -> dict[str, Any]:
    """
    Create a new Proxmox cluster on a standalone node.

    POST /cluster/config with clustername (+ optional Corosync links).
    Waits for the task to complete.
    """
    client = await create_client(host, USER, password)

    payload: dict = {"clustername": cluster_name}
    if link0:
        payload["link0"] = link0
    if link1:
        payload["link1"] = link1

    logger.info("Cluster create: '%s' on %s", cluster_name, host)
    upid = await client.post("/cluster/config", **payload)
    if not upid:
        raise RuntimeError("Proxmox returned no task ID for cluster creation")

    # Resolve node name to poll the task
    nodes = await client.nodes()
    node = nodes[0]["node"]
    logger.info("Cluster create: task %s on node %s", upid, node)

    result = await wait_for_task(client, node, upid, timeout=180)
    if result != "OK":
        raise RuntimeError(f"Cluster creation task finished with: {result}")

    # Return updated cluster status
    status = await get_cluster_status(host, password)
    return {
        "ok": True,
        "message": f"Cluster '{cluster_name}' created successfully",
        "cluster": status,
    }


# ── Node join ──────────────────────────────────────────────────────────────────

async def join_node(
    cluster_ip: str,
    cluster_password: str,
    new_node_ip: str,
    new_node_password: str,
    link0: Optional[str] = None,
    link1: Optional[str] = None,
) -> dict[str, Any]:
    """
    Join a standalone Proxmox node to an existing cluster.

    Steps:
      1. Connect to any existing cluster node → GET /cluster/config/join
         (retrieves fingerprint + totem info)
      2. Connect to the NEW node → POST /cluster/config/join
         (triggers the join process on the new node)
      3. Wait for join task — handles pveproxy restarts during the process
    """
    # ── Step 1: fetch join info from the cluster ───────────────────────────────
    logger.info("Cluster join: fetching join info from %s", cluster_ip)
    c_cluster = await create_client(cluster_ip, USER, cluster_password)
    join_info = await c_cluster.get("/cluster/config/join")

    if not join_info or "nodelist" not in join_info:
        raise RuntimeError("Could not fetch cluster join info — is this node part of a cluster?")

    # Find the fingerprint of the cluster node we're joining through
    fp: Optional[str] = None
    for n in join_info.get("nodelist", []):
        if n.get("pve_addr") == cluster_ip or n.get("ring1_addr") == cluster_ip:
            fp = n.get("pve_fp")
            break
    if not fp:
        fp = join_info["nodelist"][0].get("pve_fp")
    if not fp:
        raise RuntimeError("Could not determine cluster node fingerprint")

    cluster_name = join_info.get("totem", {}).get("cluster_name", "unknown")
    logger.info("Cluster join: cluster='%s', fp=%s...", cluster_name, fp[:20])

    # ── Step 2: send join request to the new node ──────────────────────────────
    logger.info("Cluster join: sending join request to new node %s", new_node_ip)
    c_new = await create_client(new_node_ip, USER, new_node_password)

    payload: dict = {
        "hostname":    cluster_ip,
        "password":    cluster_password,
        "fingerprint": fp,
    }
    if link0:
        payload["link0"] = link0
    if link1:
        payload["link1"] = link1

    upid = await c_new.post("/cluster/config/join", **payload)
    if not upid:
        raise RuntimeError("Proxmox returned no task ID for join operation")

    # Resolve new node's name
    new_nodes = await c_new.nodes()
    new_node_name = new_nodes[0]["node"]
    logger.info("Cluster join: task %s on %s (%s)", upid, new_node_name, new_node_ip)

    # ── Step 3: wait for the join task (handles pveproxy restarts) ────────────
    result = await wait_for_task(c_new, new_node_name, upid, timeout=300)
    if result != "OK":
        raise RuntimeError(f"Node join task finished with: {result}")

    # Return updated cluster status
    status = await get_cluster_status(cluster_ip, cluster_password)
    return {
        "ok": True,
        "message": f"Node {new_node_name} ({new_node_ip}) joined cluster '{cluster_name}'",
        "cluster": status,
    }


# ── Remove node ────────────────────────────────────────────────────────────────

async def remove_node(
    cluster_ip: str,
    cluster_password: str,
    node_name: str,
) -> dict[str, Any]:
    """
    Remove an offline node from the cluster.
    DELETE /cluster/config/nodes/{node}
    """
    client = await create_client(cluster_ip, USER, cluster_password)
    logger.info("Cluster remove: node '%s' from %s", node_name, cluster_ip)
    result = await client.delete(f"/cluster/config/nodes/{node_name}")
    return {
        "ok": True,
        "message": f"Node '{node_name}' removed from cluster",
        "result": result,
    }


# ── Cluster status ─────────────────────────────────────────────────────────────

async def get_cluster_status(host: str, password: str) -> dict[str, Any]:
    """GET /cluster/status — returns cluster info + node list."""
    client = await create_client(host, USER, password)
    items = await client.get("/cluster/status") or []

    cluster = next((i for i in items if i.get("type") == "cluster"), {})
    nodes = [i for i in items if i.get("type") == "node"]

    return {
        "name":    cluster.get("name"),
        "quorate": bool(cluster.get("quorate")),
        "nodes":   cluster.get("nodes", 0),
        "version": cluster.get("version"),
        "node_list": [
            {
                "name":     n.get("name"),
                "id":       n.get("nodeid"),
                "ip":       n.get("ip"),
                "online":   bool(n.get("online")),
                "local":    bool(n.get("local")),
            }
            for n in sorted(nodes, key=lambda x: x.get("nodeid", 0))
        ],
    }
