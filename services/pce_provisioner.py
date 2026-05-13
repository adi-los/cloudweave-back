"""
pce_provisioner.py — Async wrapper around the Proxmox VM creation API.

Mirrors vm.py (API-Proxmox/VMs/vm.py) but runs in async context
using the existing ProxmoxClient.

Lifecycle:
  1. reserve_ip()          → IPAM: status = reserved
  2. create_pce()          → Proxmox: creates + starts VM
  3. On success: allocate_ip() → IPAM: status = used
  4. On failure: release_ip()  → IPAM: status = available (rollback)
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from services.proxmox_client import ProxmoxClient, create_client

logger = logging.getLogger(__name__)

_USER = "root@pam"


def _build_disk_str(disk_gb: int, storage: str, storage_type: str = "dir") -> str:
    """
    Build a Proxmox scsi disk string for virtio-scsi-single controller.
    - RBD/Ceph: no format= (always raw), add discard+iothread+writeback
    - dir/lvm: qcow2 format + same performance flags
    """
    opts = "discard=on,iothread=on,cache=writeback"
    if storage_type in ("rbd", "cephfs"):
        return f"{storage}:{disk_gb},{opts}"
    return f"{storage}:{disk_gb},format=qcow2,{opts}"


async def get_next_vmid(client: ProxmoxClient) -> int:
    return int(await client.get("/cluster/nextid"))


async def verify_iso_exists(client: ProxmoxClient, node: str, iso_volid: str) -> bool:
    """
    Confirm an ISO volid actually exists on its storage pool.
    Returns True if found or if the check cannot be performed (optimistic).
    Raises RuntimeError with a clear message if the ISO is definitively missing.
    """
    if not iso_volid or ":" not in iso_volid:
        return True
    storage_name = iso_volid.split(":", 1)[0]
    try:
        items = await client.get(f"/nodes/{node}/storage/{storage_name}/content") or []
        volids = {item.get("volid") for item in items}
        if volids and iso_volid not in volids:
            # List was returned but ISO not in it → definitively missing
            raise RuntimeError(
                f"ISO '{iso_volid}' was not found on storage '{storage_name}'. "
                "The Ceph cluster may have changed — please re-sync OS images or re-upload the ISO."
            )
        return True
    except RuntimeError:
        raise
    except Exception:
        # Can't reach storage API — proceed optimistically
        logger.warning("Could not verify ISO '%s' on '%s'; proceeding anyway.", iso_volid, storage_name)
        return True


async def create_vm(
    client: ProxmoxClient,
    node: str,
    name: str,
    cpu_cores: int,
    memory_mb: int,
    disk_gb: int,
    storage: str,
    bridge: str,
    iso_volid: Optional[str],
    ip_address: Optional[str],
    subnet_gateway: Optional[str],
    cpu_type: str = "host",
    storage_type: str = "dir",
    extra_disks: Optional[list] = None,
    ssh_key: Optional[str] = None,
    cloud_init: Optional[str] = None,
    vmid: Optional[int] = None,
) -> int:
    """
    Create a VM on Proxmox. Returns the VMID.

    Notes:
    - cloud-init ipconfig0 is only injected when there is NO ISO (cloud image flow)
    - disk format is auto-selected based on storage type (raw for Ceph, qcow2 for dir/lvm)
    """
    if vmid is None:
        vmid = await get_next_vmid(client)

    # Verify ISO exists before creating the VM — avoids unbootable machines
    if iso_volid:
        await verify_iso_exists(client, node, iso_volid)

    payload: dict = {
        "vmid":    vmid,
        "name":    name,
        "memory":  memory_mb,
        "cores":   cpu_cores,
        "sockets": 1,
        "cpu":     cpu_type,
        "ostype":  "l26",
        "machine": "q35",
        "scsihw":  "virtio-scsi-single",
        "agent":   "1",
        "scsi0":   _build_disk_str(disk_gb, storage, storage_type),
        "net0":    f"virtio,bridge={bridge},firewall=1",
        "boot":    "order=scsi0",
        "start":   1,
    }

    # Attach extra data disks as scsi1, scsi2, …
    for i, disk in enumerate(extra_disks or [], start=1):
        key = f"scsi{i}"
        payload[key] = _build_disk_str(disk["size_gb"], disk["storage"], disk.get("storage_type", "dir"))

    if iso_volid:
        # ide2 works reliably with q35 machine type (same as Proxmox UI default)
        payload["ide2"] = f"{iso_volid},media=cdrom"
        payload["boot"] = "order=ide2;scsi0"

    # Cloud-init only applies to cloud images (no ISO attached).
    if not iso_volid and ip_address and subnet_gateway:
        payload["ide0"] = f"{storage}:cloudinit"
        payload["ipconfig0"] = f"ip={ip_address}/24,gw={subnet_gateway}"
        payload["nameserver"] = "8.8.8.8 8.8.4.4"
        if ssh_key:
            payload["sshkeys"] = ssh_key.replace("\n", "%0a").replace("+", "%2B").replace(" ", "%20")

    logger.info(
        "PCE provisioner: creating VMID=%d name=%s node=%s cpu=%d ram=%dMB disk=%dGB storage=%s",
        vmid, name, node, cpu_cores, memory_mb, disk_gb, storage,
    )
    await _post_vm(client, node, payload)
    return vmid


async def _post_vm(client: ProxmoxClient, node: str, payload: dict) -> None:
    """Post VM creation; re-raise with Proxmox error body for easier debugging."""
    import httpx as _httpx
    try:
        await client.post(f"/nodes/{node}/qemu", **payload)
    except _httpx.HTTPStatusError as exc:
        body = ""
        try:
            body = exc.response.json().get("errors") or exc.response.text
        except Exception:
            body = exc.response.text
        raise RuntimeError(
            f"Proxmox rejected VM creation (HTTP {exc.response.status_code}): {body}"
        ) from exc


async def clone_vm_from_template(
    client: ProxmoxClient,
    node: str,
    template_vmid: int,
    name: str,
    storage: str,
    cpu_cores: int,
    memory_mb: int,
    disk_gb: int,
    bridge: str,
    ip_address: Optional[str],
    prefix_len: int,
    gateway: Optional[str],
    dns: str = "8.8.8.8 8.8.4.4",
    ci_user: str = "rocky",
    ci_password: Optional[str] = None,
    ci_ssh_keys: Optional[str] = None,
    vmid: Optional[int] = None,
) -> int:
    """
    Clone a cloud-init template and configure it — replaces the ISO-based flow.

    Flow:
      1. Clone template (full clone to ceph-vms)
      2. Wait for clone task
      3. Configure: CPU, RAM, cloud-init (user/pass/SSH, IP, DNS)
      4. Resize disk if > template disk
      5. Regenerate cloud-init ISO
      6. Start VM
    Returns the VMID.
    """
    if vmid is None:
        vmid = await get_next_vmid(client)

    # 1. Find the best template to clone from.
    #    Strategy:
    #      a) Prefer a template on the SAME node as the target (enables fast linked clone).
    #      b) Fall back to any template whose VMID matches template_vmid on any node.
    #    This handles multi-node clusters where each node has its own local template
    #    (e.g. VMID 9000 on node-a, VMID 9001 on node-b).
    actual_vmid = template_vmid
    template_node = node  # fallback

    try:
        resources = await client.get("/cluster/resources", type="vm") or []
        templates = [r for r in resources if r.get("template") == 1]

        # a) Template on the target node (any VMID)
        same_node_tpl = next((r for r in templates if r["node"] == node), None)
        if same_node_tpl:
            template_node = same_node_tpl["node"]
            actual_vmid   = int(same_node_tpl["vmid"])
        else:
            # b) Fall back to the requested template_vmid on whatever node has it
            any_tpl = next(
                (r for r in templates if int(r.get("vmid", 0)) == template_vmid), None
            )
            if any_tpl:
                template_node = any_tpl["node"]
                actual_vmid   = template_vmid
    except Exception:
        pass

    cross_node = template_node != node
    # Linked clone (full=0) is instant on same node; cross-node requires full=1 + storage.
    clone_full = 1 if cross_node else 0
    clone_kwargs: dict = dict(newid=vmid, name=name, target=node, full=clone_full)
    if cross_node:
        clone_kwargs["storage"] = storage

    logger.info(
        "Clone: template=%d node=%s → target=%s (full=%d%s)",
        actual_vmid, template_node, node, clone_full,
        f" storage={storage}" if cross_node else "",
    )
    upid = await client.post(
        f"/nodes/{template_node}/qemu/{actual_vmid}/clone",
        **clone_kwargs,
    )
    if upid:
        clone_timeout = 1800 if cross_node else 120
        await _wait_task(client, template_node, upid, timeout=clone_timeout)

    # Wait for Proxmox to release the VM lock (set during clone)
    await _wait_for_unlock(client, node, vmid, timeout=120)

    # 2. Configure CPU / RAM + network + cloud-init
    config: dict = {
        "cores":      cpu_cores,
        "memory":     memory_mb,
        "ciuser":     ci_user,
        "nameserver": dns,
        # Override the template's bridge with the user-selected one
        "net0":       f"virtio,bridge={bridge},firewall=1",
    }

    if ip_address:
        ipconfig = f"ip={ip_address}/{prefix_len}"
        if gateway:
            ipconfig += f",gw={gateway}"
        config["ipconfig0"] = ipconfig
    else:
        config["ipconfig0"] = "ip=dhcp"

    if ci_password:
        config["cipassword"] = ci_password

    if ci_ssh_keys:
        import urllib.parse
        config["sshkeys"] = urllib.parse.quote(ci_ssh_keys, safe="")

    # When password auth is used (no SSH key), inject vendor-data that enables
    # SSH password authentication — Rocky/Ubuntu GenericCloud images disable it by default.
    # Requires /var/lib/vz/snippets/enable-pwauth.yaml to exist on the target node.
    if ci_password and not ci_ssh_keys:
        config["cicustom"] = "vendor=local:snippets/enable-pwauth.yaml"

    await client.put(f"/nodes/{node}/qemu/{vmid}/config", **config)

    # 3. Resize disk if requested larger than template default
    current = await client.get(f"/nodes/{node}/qemu/{vmid}/config") or {}
    scsi0 = current.get("scsi0", "")
    import re as _re
    m = _re.search(r"size=(\d+)G", scsi0)
    if m and disk_gb > int(m.group(1)):
        await client.put(
            f"/nodes/{node}/qemu/{vmid}/resize",
            disk="scsi0",
            size=f"{disk_gb}G",
        )

    # 4. Regenerate cloud-init ISO so all settings take effect
    try:
        await client.put(f"/nodes/{node}/qemu/{vmid}/cloudinit")
    except Exception:
        pass

    # 5. Start VM
    await client.post(f"/nodes/{node}/qemu/{vmid}/status/start")

    logger.info(
        "Cloud-init clone: VMID=%d name=%s node=%s template=%d storage=%s",
        vmid, name, node, template_vmid, storage,
    )
    return vmid


async def _wait_for_unlock(client: ProxmoxClient, node: str, vmid: int, timeout: int = 120) -> None:
    """Wait until Proxmox releases the VM lock (set during clone/migrate operations)."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        try:
            config = await client.get(f"/nodes/{node}/qemu/{vmid}/config") or {}
            if "lock" not in config:
                return
        except Exception:
            pass
        await asyncio.sleep(3)
    logger.warning("VM %d still locked after %ds — proceeding anyway", vmid, timeout)


async def _wait_task(client: ProxmoxClient, node: str, upid: str, timeout: int = 300) -> None:
    """Poll a Proxmox task UPID until it finishes. UPID is URL-encoded (contains : and @)."""
    from urllib.parse import quote as _quote
    encoded = _quote(upid, safe="")
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        status = await client.get(f"/nodes/{node}/tasks/{encoded}/status")
        if status and status.get("status") == "stopped":
            if status.get("exitstatus") != "OK":
                raise RuntimeError(f"Proxmox task failed: {status.get('exitstatus')} — {upid}")
            return
        await asyncio.sleep(2)
    raise RuntimeError(f"Proxmox task timed out after {timeout}s — {upid}")


async def wait_for_vm_running(
    client: ProxmoxClient,
    node: str,
    vmid: int,
    timeout: int = 120,
) -> bool:
    """Poll VM status until it reaches 'running' or timeout."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        try:
            data = await client.get(f"/nodes/{node}/qemu/{vmid}/status/current")
            if data and data.get("status") == "running":
                return True
        except Exception:
            pass
        await asyncio.sleep(3)
    return False


async def delete_vm(client: ProxmoxClient, node: str, vmid: int) -> None:
    """Destroy a VM and purge all disks."""
    try:
        # Stop first if running
        data = await client.get(f"/nodes/{node}/qemu/{vmid}/status/current")
        if data and data.get("status") == "running":
            await client.post(f"/nodes/{node}/qemu/{vmid}/status/stop")
            await asyncio.sleep(5)
    except Exception:
        pass
    await client.delete(f"/nodes/{node}/qemu/{vmid}?purge=1&destroy-unreferenced-disks=1")


async def get_vm_status(client: ProxmoxClient, node: str, vmid: int) -> dict:
    """Get current VM status from Proxmox."""
    return await client.get(f"/nodes/{node}/qemu/{vmid}/status/current") or {}


async def start_vm(client: ProxmoxClient, node: str, vmid: int) -> None:
    await client.post(f"/nodes/{node}/qemu/{vmid}/status/start")


async def stop_vm(client: ProxmoxClient, node: str, vmid: int) -> None:
    await client.post(f"/nodes/{node}/qemu/{vmid}/status/stop")


async def shutdown_vm(client: ProxmoxClient, node: str, vmid: int) -> None:
    await client.post(f"/nodes/{node}/qemu/{vmid}/status/shutdown")


async def reboot_vm(client: ProxmoxClient, node: str, vmid: int) -> None:
    """ACPI reboot — graceful OS restart."""
    await client.post(f"/nodes/{node}/qemu/{vmid}/status/reboot")


async def reset_vm(client: ProxmoxClient, node: str, vmid: int) -> None:
    """Hard reset — equivalent to power cycle."""
    await client.post(f"/nodes/{node}/qemu/{vmid}/status/reset")


async def destroy_vm(
    client: ProxmoxClient,
    node: str,
    vmid: int,
    purge_disks: bool = True,
) -> None:
    """
    Delete a VM from Proxmox.
    purge_disks=True  → destroy all associated disk images (full cleanup)
    purge_disks=False → remove VM config only, disks stay in storage pool
    """
    try:
        data = await client.get(f"/nodes/{node}/qemu/{vmid}/status/current")
        if data and data.get("status") == "running":
            await client.post(f"/nodes/{node}/qemu/{vmid}/status/stop")
            await asyncio.sleep(5)
    except Exception:
        pass

    params = "purge=1"
    if purge_disks:
        params += "&destroy-unreferenced-disks=1"
    await client.delete(f"/nodes/{node}/qemu/{vmid}?{params}")
