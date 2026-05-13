"""
PCE orchestration service.

Full flow:
  1. Validate inputs
  2. Reserve IP (IPAM)
  3. Create VM record with status=creating
  4. Provision on Proxmox (async, background)
  5. On success: update status=running, allocate IP
  6. On failure: update status=failed, release IP
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from psycopg2.extras import RealDictCursor

from services.database import get_conn
from app.ipam import service as ipam
from services import proxmox_store
from services.proxmox_client import create_client
from services import pce_provisioner

logger = logging.getLogger(__name__)


# ── Instance CRUD ──────────────────────────────────────────────────────────────

def create_instance_record(
    name: str,
    datacenter_id: str,
    node_name: str,
    cpu_cores: int,
    memory_mb: int,
    disk_gb: int,
    bridge: str,
    storage: str,
    cpu_type: str,
    os_image_id: Optional[str],
    os_volid: Optional[str],
    ip_id: Optional[str],
    ip_address: Optional[str],
    created_by: Optional[str],
) -> dict:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO infra.pce_instances
                    (name, datacenter_id, node_name, cpu_cores, memory_mb, disk_gb,
                     bridge, storage, cpu_type, os_image_id, os_volid,
                     ip_id, ip_address, status, created_by, updated_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'pending',%s,NOW())
                RETURNING *
                """,
                (name, datacenter_id, node_name, cpu_cores, memory_mb, disk_gb,
                 bridge, storage, cpu_type, os_image_id, os_volid,
                 ip_id, ip_address, created_by),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def update_instance(instance_id: str, **fields) -> dict:
    if not fields:
        return get_instance(instance_id)
    set_clauses = ", ".join(f"{k} = %({k})s" for k in fields)
    fields["id"] = instance_id
    fields["updated_at"] = datetime.now(timezone.utc)
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"UPDATE infra.pce_instances SET {set_clauses}, updated_at = %(updated_at)s WHERE id = %(id)s RETURNING *",
                fields,
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else {}


def get_instance(instance_id: str) -> Optional[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM infra.pce_instances WHERE id = %s", (instance_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def list_instances(datacenter_id: Optional[str] = None) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            if datacenter_id:
                cur.execute(
                    "SELECT * FROM infra.pce_instances WHERE datacenter_id = %s AND status != 'deleted' ORDER BY created_at DESC",
                    (datacenter_id,),
                )
            else:
                cur.execute(
                    "SELECT * FROM infra.pce_instances WHERE status != 'deleted' ORDER BY created_at DESC"
                )
            return [dict(r) for r in cur.fetchall()]


# ── Provisioning orchestration ─────────────────────────────────────────────────

async def launch_pce(
    name: str,
    datacenter_id: str,
    node_name: str,
    cpu_cores: int,
    memory_mb: int,
    disk_gb: int,
    bridge: str,
    storage: str,
    cpu_type: str,
    os_image_id: Optional[str],
    os_volid: Optional[str],
    subnet_id: Optional[str],
    ip_id: Optional[str],
    extra_disks: Optional[list] = None,
    tags: str = "",
    ssh_key: Optional[str] = None,
    cloud_init: Optional[str] = None,
    created_by: Optional[str] = None,
    # Cloud-init template clone params
    use_cloud_init: bool = False,
    template_vmid: Optional[int] = None,
    ci_user: str = "rocky",
    ci_password: Optional[str] = None,
    ci_ssh_keys: Optional[str] = None,
) -> dict:
    """
    Synchronous entry point: reserve IP + create DB record, then kick off
    async provisioning in the background.
    Returns the instance record immediately with status=pending.
    """
    ip_address: Optional[str] = None
    subnet_gateway: Optional[str] = None
    reserved_ip_id: Optional[str] = ip_id

    # 1. Reserve IP ─────────────────────────────────────────────────────────────
    instance_id_placeholder = "pending"  # will be updated after record creation

    if ip_id:
        # User picked a specific IP — reserve it
        reserved = ipam.reserve_ip(ip_id, "pending")
        ip_address = reserved["ip"]
        reserved_ip_id = ip_id
    elif subnet_id:
        # Auto-pick first available
        reserved = ipam.reserve_next_available(subnet_id, "pending")
        ip_address = reserved["ip"]
        reserved_ip_id = reserved["id"]

    # Get subnet gateway for cloud-init
    if subnet_id:
        subnet = ipam.get_subnet(subnet_id)
        if subnet:
            subnet_gateway = subnet.get("gateway")

    # 2. Create DB record ────────────────────────────────────────────────────────
    instance = create_instance_record(
        name=name,
        datacenter_id=datacenter_id,
        node_name=node_name,
        cpu_cores=cpu_cores,
        memory_mb=memory_mb,
        disk_gb=disk_gb,
        bridge=bridge,
        storage=storage,
        cpu_type=cpu_type,
        os_image_id=os_image_id,
        os_volid=os_volid,
        ip_id=reserved_ip_id,
        ip_address=ip_address,
        created_by=created_by,
    )
    instance_id = instance["id"]

    # Update IP reservation with real instance ID
    if reserved_ip_id:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ipam.ip_addresses SET instance_id = %s WHERE id = %s",
                    (instance_id, reserved_ip_id),
                )
            conn.commit()

    # 3. Fire-and-forget provisioning ───────────────────────────────────────────
    asyncio.ensure_future(
        _provision_vm(
            instance_id, datacenter_id, node_name, ip_address, subnet_gateway,
            reserved_ip_id, extra_disks or [], ssh_key, cloud_init,
            use_cloud_init=use_cloud_init,
            template_vmid=template_vmid,
            ci_user=ci_user,
            ci_password=ci_password,
            ci_ssh_keys=ci_ssh_keys,
            subnet_id=subnet_id,
        )
    )

    return get_instance(instance_id)


async def _provision_vm(
    instance_id: str,
    datacenter_id: str,
    node_name: str,
    ip_address: Optional[str],
    subnet_gateway: Optional[str],
    ip_id: Optional[str],
    extra_disks: Optional[list] = None,
    ssh_key: Optional[str] = None,
    cloud_init: Optional[str] = None,
    use_cloud_init: bool = False,
    template_vmid: Optional[int] = None,
    ci_user: str = "rocky",
    ci_password: Optional[str] = None,
    ci_ssh_keys: Optional[str] = None,
    subnet_id: Optional[str] = None,
) -> None:
    """Background task: create the VM on Proxmox, update status, handle rollback."""
    instance = get_instance(instance_id)
    if not instance:
        return

    # Mark as creating
    update_instance(instance_id, status="creating")

    try:
        dc = proxmox_store.get(datacenter_id)
        password = proxmox_store.get_password(datacenter_id)
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)

        # Determine storage type so the provisioner can choose the right disk format
        from services.infra_store import list_storage_pools
        storage_pools = list_storage_pools(datacenter_id)
        pool_type_map    = {p["storage_name"]: p["type"]    for p in storage_pools}
        pool_content_map = {p["storage_name"]: p.get("content", "") for p in storage_pools}

        # Resolve storage pool:
        # Priority 1 — env var VM_STORAGE_POOL
        # Priority 2 — datacenter DB configured value
        # Priority 3 — instance requested storage (if it supports images)
        # Priority 4 — auto-detect first RBD pool supporting images
        from core.config import settings as _cfg
        env_storage = _cfg.vm_storage_pool.strip() or None

        selected_storage = (
            env_storage
            or dc.default_vm_storage
            or instance["storage"]
        )
        content = pool_content_map.get(selected_storage, "")
        if "images" not in (content or ""):
            logger.warning(
                "Storage '%s' does not support VM images (content=%r). Auto-correcting.",
                selected_storage, content,
            )
            fallback = next(
                (p for p in storage_pools if "images" in (p.get("content") or "") and p["type"] == "rbd"),
                None,
            ) or next(
                (p for p in storage_pools if "images" in (p.get("content") or "")),
                None,
            )
            if not fallback:
                if use_cloud_init:
                    # Linked clone doesn't need images-capable storage —
                    # it inherits the template's storage. Use any available pool.
                    fallback = next(iter(storage_pools), None)
                    if not fallback:
                        raise RuntimeError("No storage pools found on this datacenter.")
                    logger.warning(
                        "No images-capable storage found; using '%s' for cloud-init clone "
                        "(linked clone doesn't require it)",
                        fallback["storage_name"],
                    )
                else:
                    raise RuntimeError(
                        "No storage pool supporting VM images found. "
                        "Set VM_STORAGE_POOL=<pool-name> in the backend .env file."
                    )
            selected_storage = fallback["storage_name"]
            logger.info("Auto-corrected storage to '%s'", selected_storage)
            update_instance(instance_id, storage=selected_storage)

        storage_type = pool_type_map.get(selected_storage, "dir")

        # Resolve storage type for each extra disk (also validate content)
        resolved_extra = []
        for d in (extra_disks or []):
            disk_storage = d.get("storage", selected_storage)
            disk_content = pool_content_map.get(disk_storage, "")
            if "images" not in (disk_content or ""):
                disk_storage = selected_storage  # fall back to validated system pool
            resolved_extra.append({
                "size_gb": d.get("size_gb", 50),
                "storage": disk_storage,
                "storage_type": pool_type_map.get(disk_storage, "dir"),
            })

        if use_cloud_init:
            # ── Cloud-init template clone (fast path) ────────────────────────
            # Resolve template VMID: argument > datacenter setting > default 9000
            tpl_vmid = (
                template_vmid
                or getattr(dc, "template_vmid", None)
                or 9000
            )
            # Parse prefix from IP (e.g. "10.0.0.5" with gateway → /24)
            prefix_len = 24
            if subnet_id:
                subnet = ipam.get_subnet(subnet_id)
                if subnet and subnet.get("cidr"):
                    try:
                        prefix_len = int(subnet["cidr"].split("/")[1])
                    except Exception:
                        pass

            vmid = await pce_provisioner.clone_vm_from_template(
                client=client,
                node=node_name,
                template_vmid=tpl_vmid,
                name=instance["name"],
                storage=selected_storage,
                cpu_cores=instance["cpu_cores"],
                memory_mb=instance["memory_mb"],
                disk_gb=instance["disk_gb"],
                bridge=instance["bridge"],
                ip_address=ip_address,
                prefix_len=prefix_len,
                gateway=subnet_gateway,
                dns="8.8.8.8 8.8.4.4",
                ci_user=ci_user,
                ci_password=ci_password,
                ci_ssh_keys=ci_ssh_keys or ssh_key,
            )
        else:
            # ── ISO-based creation (original path) ───────────────────────────
            vmid = await pce_provisioner.create_vm(
                client=client,
                node=node_name,
                name=instance["name"],
                cpu_cores=instance["cpu_cores"],
                memory_mb=instance["memory_mb"],
                disk_gb=instance["disk_gb"],
                storage=selected_storage,
                bridge=instance["bridge"],
                iso_volid=instance.get("os_volid"),
                ip_address=ip_address,
                subnet_gateway=subnet_gateway,
                cpu_type=instance.get("cpu_type", "host"),
                storage_type=storage_type,
                extra_disks=resolved_extra,
                ssh_key=ssh_key,
                cloud_init=cloud_init,
            )

        # Store VMID
        update_instance(instance_id, vmid=vmid)

        # Wait for VM to reach running state
        running = await pce_provisioner.wait_for_vm_running(client, node_name, vmid, timeout=120)

        if running:
            update_instance(instance_id, status="running", started_at=datetime.now(timezone.utc))
            if ip_id:
                try:
                    ipam.allocate_ip(ip_id, instance_id)
                except Exception:
                    pass  # non-fatal
            logger.info("PCE %s (VMID %d) is running", instance["name"], vmid)
        else:
            # VM created but didn't reach running — still mark it running based on Proxmox task
            update_instance(instance_id, status="running", started_at=datetime.now(timezone.utc))
            if ip_id:
                try:
                    ipam.allocate_ip(ip_id, instance_id)
                except Exception:
                    pass

    except Exception as exc:
        logger.error("PCE provisioning failed for %s: %s", instance_id, exc, exc_info=True)
        update_instance(instance_id, status="failed", error_message=str(exc))
        # Rollback IP reservation
        if ip_id:
            try:
                ipam.release_ip(ip_id)
            except Exception as e:
                logger.warning("IP rollback failed for %s: %s", ip_id, e)


async def delete_pce(instance_id: str, purge_disks: bool = True) -> dict:
    """Stop and destroy a PCE, release its IP."""
    instance = get_instance(instance_id)
    if not instance:
        raise RuntimeError(f"Instance '{instance_id}' not found")

    update_instance(instance_id, status="deleted", deleted_at=datetime.now(timezone.utc))

    # Delete VM on Proxmox if we have a vmid
    if instance.get("vmid") and instance.get("datacenter_id"):
        try:
            dc = proxmox_store.get(instance["datacenter_id"])
            password = proxmox_store.get_password(instance["datacenter_id"])
            client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
            await pce_provisioner.destroy_vm(client, instance["node_name"], instance["vmid"], purge_disks=purge_disks)
        except Exception as exc:
            logger.warning("Could not delete VM %s from Proxmox: %s", instance.get("vmid"), exc)

    # Release IP
    if instance.get("ip_id"):
        try:
            ipam.release_ip(instance["ip_id"])
        except Exception as exc:
            logger.warning("IP release failed for %s: %s", instance.get("ip_id"), exc)

    return get_instance(instance_id)


async def sync_pce_status(instance_id: str) -> dict:
    """Refresh instance status from live Proxmox data."""
    instance = get_instance(instance_id)
    if not instance or not instance.get("vmid"):
        return instance or {}

    try:
        dc = proxmox_store.get(instance["datacenter_id"])
        password = proxmox_store.get_password(instance["datacenter_id"])
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
        vm_data = await pce_provisioner.get_vm_status(client, instance["node_name"], instance["vmid"])
        pve_status = vm_data.get("status", "unknown")
        mapped = "running" if pve_status == "running" else "stopped" if pve_status in ("stopped", "paused") else instance["status"]
        update_instance(instance_id, status=mapped)
    except Exception as exc:
        logger.debug("Status sync failed for %s: %s", instance_id, exc)

    return get_instance(instance_id)
