"""
Talos cluster provisioning via Proxmox SSH.

Flow per cluster:
  1.  Ensure nocloud ISO exists on CephFS (downloads from factory if missing)
  2.  Read Proxmox root public key  (for mgmt-VM access later)
  3.  Generate Talos secrets + machine configs via talosctl
  4.  Patch each config with its static IP  → write to CephFS snippets (shared)
  5.  Write mgmt VM cloud-init snippet     → CephFS snippets
  6.  Clone mgmt-xks template → mgmt VM   (kubectl + talosctl pre-installed)
  7.  Create Talos control-plane VM        (nocloud ISO + cidata cloud-init)
  8.  Wait for CP Talos API (port 50000)
  9.  Bootstrap cluster (start etcd)
  10. Create N Talos worker VMs
  11. Wait for workers (port 50000 each)
  12. Pull kubeconfig + talosconfig via talosctl
  13. SCP kubeconfig / talosconfig to mgmt VM

Snippets are stored on CephFS (/mnt/pve/cephfs/snippets) which is shared
across all Proxmox nodes — no per-node copy needed.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import textwrap
from typing import Optional

import asyncssh

from services import proxmox_store

logger = logging.getLogger(__name__)


def _get_node_host(datacenter_id: str, node_name: str, fallback: str) -> str:
    """
    Resolve a Proxmox node name to its IP address using the synced node inventory.
    Falls back to `fallback` (the DC host) if the node can't be found.
    """
    try:
        from services.infra_store import list_nodes
        for n in list_nodes(datacenter_id):
            if n.get("node_name") == node_name and n.get("ip_address"):
                return n["ip_address"]
    except Exception as exc:
        logger.warning("Could not resolve host for node %s: %s", node_name, exc)
    return fallback

# ── Storage constants ──────────────────────────────────────────────────────────

# Talos nocloud ISO — stored on CephFS (shared across all nodes)
_NOCLOUD_ISO_PATH  = "/mnt/pve/cephfs/template/iso/talos-nocloud-{version}.iso"
_NOCLOUD_ISO_VOLID = "cephfs:iso/talos-nocloud-{version}.iso"

# Snippets — stored on CephFS so all nodes see the same files without copying
_SNIPPETS_DIR   = "/mnt/pve/cephfs/snippets"
_SNIPPETS_VOLID = "cephfs:snippets"

# ── Template VMIDs ─────────────────────────────────────────────────────────────

# Rocky 9 GenericCloud template (normal PCE VMs)
_ROCKY_TEMPLATE = {
    "lab-proxm-kvm":  9000,
    "lab-proxm-srv1": 9001,
}
_DEFAULT_ROCKY_TEMPLATE = 9000

# XKS mgmt template — Rocky 9 with kubectl + talosctl pre-installed
# Create once per node:  see proxmox-automation/README-INFRA-K8S.md § "mgmt-xks template"
_MGMT_TEMPLATE = {
    "lab-proxm-kvm":  9002,
    "lab-proxm-srv1": 9003,
}
_DEFAULT_MGMT_TEMPLATE = 9002


# ── SSH helpers ────────────────────────────────────────────────────────────────

async def _run(conn: asyncssh.SSHClientConnection, cmd: str, timeout: int = 120) -> str:
    result = await asyncio.wait_for(conn.run(cmd), timeout=timeout)
    if result.exit_status != 0:
        raise RuntimeError(
            f"Command failed (exit {result.exit_status}):\n"
            f"  cmd: {cmd}\n"
            f"  stderr: {result.stderr.strip()}"
        )
    return result.stdout.strip()


async def _ssh(host: str, password: str, cmd: str, timeout: int = 120) -> str:
    async with asyncssh.connect(
        host, username="root", password=password,
        known_hosts=None, connect_timeout=15,
    ) as conn:
        return await _run(conn, cmd, timeout=timeout)


# ── Nocloud ISO ────────────────────────────────────────────────────────────────

async def ensure_nocloud_iso(conn: asyncssh.SSHClientConnection, talos_version: str) -> str:
    """Ensure the nocloud-enabled Talos ISO is present on CephFS. Returns the Proxmox volid."""
    iso_path = _NOCLOUD_ISO_PATH.format(version=talos_version)
    volid    = _NOCLOUD_ISO_VOLID.format(version=talos_version)

    check = await conn.run(f"test -f {iso_path} && echo ok || echo missing")
    if "missing" in check.stdout:
        logger.info("Nocloud ISO not found — downloading Talos %s from factory", talos_version)
        schematic_id = await _run(conn, (
            f"curl -sf -X POST https://factory.talos.dev/schematics "
            f"-H 'Content-Type: application/yaml' "
            f"--data-binary $'customization:\\n  extraKernelArgs:\\n    - talos.platform=nocloud\\n' "
            f"| python3 -c \"import sys,json; print(json.load(sys.stdin)['id'])\""
        ), timeout=30)
        url = f"https://factory.talos.dev/image/{schematic_id}/{talos_version}/metal-amd64.iso"
        await _run(conn, f"wget -q -O {iso_path} '{url}'", timeout=600)
        logger.info("Nocloud ISO downloaded to %s", iso_path)

    return volid


# ── Talos config generation ────────────────────────────────────────────────────

async def generate_talos_config(
    conn: asyncssh.SSHClientConnection,
    cluster_id: str,
    cluster_name: str,
    master_ip: str,
) -> None:
    """Run talosctl gen config and store output in /tmp/xks-{cluster_id}/."""
    work_dir = f"/tmp/xks-{cluster_id}"
    await _run(conn, f"mkdir -p {work_dir}")
    endpoint = f"https://{master_ip}:6443"
    await _run(conn, (
        f"talosctl gen config {cluster_name} {endpoint} "
        f"--output {work_dir}/ --force"
    ), timeout=30)

    # Strip the auto-generated hostname from base configs (e.g. "talos-abc-123").
    # talosctl gen config always injects one; patching hostname on top of an existing
    # value causes a validation error in Talos v1.13. We strip it here so
    # patch_talos_config() can set a clean, role-based name per node.
    import base64 as _b64
    strip_script = (
        f"import re\n"
        f"for f in ['{work_dir}/controlplane.yaml', '{work_dir}/worker.yaml']:\n"
        f"    txt = open(f).read()\n"
        f"    txt = re.sub(r'^\\s+hostname:.*$\\n?', '', txt, flags=re.MULTILINE)\n"
        f"    open(f, 'w').write(txt)\n"
    )
    script_b64 = _b64.b64encode(strip_script.encode()).decode()
    await _run(conn, f"echo '{script_b64}' | base64 -d | python3")
    logger.info("Talos config generated for cluster %s (auto-hostname stripped)", cluster_name)


async def patch_talos_config(
    conn: asyncssh.SSHClientConnection,
    cluster_id: str,
    role: str,          # "controlplane" | "worker"
    ip_cidr: str,       # e.g. "172.16.16.6/24"
    gateway: str,
    hostname: str,
) -> str:
    """
    Patch a Talos config with a static IP and write it to CephFS snippets.
    Returns snippet filename.
    """
    work_dir     = f"/tmp/xks-{cluster_id}"
    src          = "controlplane.yaml" if role == "controlplane" else "worker.yaml"
    snippet_name = f"xks-{cluster_id}-{hostname}.yaml"
    dst          = f"{_SNIPPETS_DIR}/{snippet_name}"

    patch_file = f"{work_dir}/patch-{hostname}.yaml"
    # Do NOT set hostname in the machineconfig.
    # Talos v1.13 raises "static hostname is already set in v1alpha1 config" when
    # machine.network.hostname is set AND Proxmox auto-generated meta-data also
    # provides local-hostname (which it always does from the VM name).
    # The VM is named "{cluster_name}-cp" / "{cluster_name}-worker-N" so
    # Proxmox meta-data will set local-hostname to those correct names automatically.
    patch_content = textwrap.dedent(f"""\
        machine:
          network:
            interfaces:
              - deviceSelector:
                    busPath: "0*"
                addresses:
                    - {ip_cidr}
                routes:
                    - network: 0.0.0.0/0
                      gateway: {gateway}
                dhcp: false
            nameservers:
                - 1.1.1.1
                - 8.8.8.8
    """)
    import base64 as _b64
    patch_b64 = _b64.b64encode(patch_content.encode()).decode()
    await _run(conn, f"echo '{patch_b64}' | base64 -d > {patch_file}")
    await _run(conn, (
        f"talosctl machineconfig patch {work_dir}/{src} "
        f"--patch @{patch_file} -o {dst}"
    ), timeout=30)
    logger.info("Patched Talos config written to %s", dst)
    return snippet_name


# ── Mgmt VM cloud-init snippet ─────────────────────────────────────────────────

async def write_mgmt_snippet(
    conn: asyncssh.SSHClientConnection,
    cluster_id: str,
    cluster_name: str,
    user_ssh_key: str,
    proxmox_root_key: str,
    talos_version: str = "v1.13.0",
    k8s_version: str = "v1.32.0",
) -> str:
    """
    Write the mgmt VM cloud-init user-data snippet to CephFS snippets.
    Returns snippet filename.

    Tool installation is conditional: if kubectl/talosctl are already present
    (mgmt-xks template was used) the install steps are skipped automatically.
    If the Rocky template was used as a fallback, tools are installed from scratch.
    """
    snippet_name = f"xks-mgmt-{cluster_id}.yaml"
    dst = f"{_SNIPPETS_DIR}/{snippet_name}"
    mgmt_hostname = f"{cluster_name}-mgmt"

    def _key_entries(raw: str, indent: str = "      ") -> str:
        keys = [
            k.strip() for k in raw.strip().splitlines()
            if k.strip() and not k.strip().startswith("#")
        ]
        return "\n".join(f"{indent}- {k}" for k in keys)

    user_entries = _key_entries(user_ssh_key)
    prox_entries = _key_entries(proxmox_root_key)

    content = (
        "#cloud-config\n"
        f"hostname: {mgmt_hostname}\n"
        "manage_etc_hosts: true\n"
        "disable_root: false\n"
        "ssh_pwauth: false\n"
        "users:\n"
        "  - name: rocky\n"
        "    groups: wheel\n"
        "    sudo: ALL=(ALL) NOPASSWD:ALL\n"
        "    shell: /bin/bash\n"
        "    ssh_authorized_keys:\n"
        f"{user_entries}\n"
        f"{prox_entries}\n"
        "  - name: root\n"
        "    ssh_authorized_keys:\n"
        f"{user_entries}\n"
        f"{prox_entries}\n"
        "runcmd:\n"
        "  - |\n"
        f"    hostnamectl set-hostname {mgmt_hostname}\n"
        "    # Install tools only if not already present (no-op on mgmt-xks template)\n"
        f"    if [ ! -f /usr/local/bin/kubectl ]; then\n"
        f"      curl -sL https://dl.k8s.io/release/{k8s_version}/bin/linux/amd64/kubectl"
        f" -o /usr/local/bin/kubectl && chmod +x /usr/local/bin/kubectl\n"
        f"    fi\n"
        f"    if [ ! -f /usr/local/bin/talosctl ]; then\n"
        f"      curl -sL https://github.com/siderolabs/talos/releases/download/{talos_version}"
        f"/talosctl-linux-amd64 -o /usr/local/bin/talosctl && chmod +x /usr/local/bin/talosctl\n"
        f"    fi\n"
        "    ln -sf /usr/local/bin/kubectl  /usr/bin/kubectl\n"
        "    ln -sf /usr/local/bin/talosctl /usr/bin/talosctl\n"
        "    echo 'export PATH=/usr/local/bin:$PATH' > /etc/profile.d/local-bin.sh\n"
        "    mkdir -p /home/rocky/.kube /home/rocky/.talos /root/.kube /root/.talos\n"
        "    chown -R rocky:rocky /home/rocky/.kube /home/rocky/.talos\n"
        "    restorecon -Rv /root/.ssh /home/rocky/.ssh 2>/dev/null || true\n"
    )

    # base64-encode to avoid all shell escaping issues (SSH keys, YAML backticks)
    import base64 as _b64
    content_b64 = _b64.b64encode(content.encode()).decode()
    await _run(conn, f"echo '{content_b64}' | base64 -d > {dst}")
    logger.info("Mgmt cloud-init snippet written: %s", dst)
    return snippet_name


# ── VM creation helpers ────────────────────────────────────────────────────────

async def _next_vmid(conn: asyncssh.SSHClientConnection) -> int:
    return int(await _run(conn, "pvesh get /cluster/nextid"))


async def create_mgmt_vm(
    conn: asyncssh.SSHClientConnection,
    cluster_id: str,
    cluster_name: str,
    node_name: str,
    mgmt_ip: str,
    prefix_len: int,
    gateway: str,
    bridge: str,
    memory_mb: int,
    disk_gb: int,
    snippet_name: str,
    storage: str = "ceph-vm",
    template_vmid: Optional[int] = None,
) -> int:
    """
    Clone the mgmt-xks template → mgmt VM.
    Falls back to the Rocky template automatically if the mgmt-xks template
    (VMID 9002/9003) has not been created yet on this Proxmox cluster.
    Returns new VMID.
    """
    vmid      = await _next_vmid(conn)
    preferred = template_vmid or _DEFAULT_MGMT_TEMPLATE
    name      = f"{cluster_name}-mgmt"

    # Check if preferred template exists; fall back to Rocky template if not
    check = await conn.run(f"qm config {preferred} 2>/dev/null && echo found || echo missing")
    if "found" in check.stdout:
        tmpl_vmid = preferred
        logger.info("Using mgmt-xks template VMID=%d for %s", tmpl_vmid, name)
    else:
        tmpl_vmid = _ROCKY_TEMPLATE.get(node_name, _DEFAULT_ROCKY_TEMPLATE)
        logger.warning(
            "mgmt-xks template VMID=%d not found — falling back to Rocky template VMID=%d. "
            "Create the mgmt-xks template (see README § 7.3) to skip tool downloads at boot.",
            preferred, tmpl_vmid,
        )

    await _run(conn, (
        f"qm clone {tmpl_vmid} {vmid} "
        f"--name {name} --full 1 --storage {storage} --target {node_name}"
    ), timeout=300)

    # Wait for clone lock to clear
    for _ in range(30):
        out = await conn.run(f"qm config {vmid} | grep -c '^lock:' || true")
        if out.stdout.strip() == "0":
            break
        await asyncio.sleep(3)

    await _run(conn, (
        f"qm set {vmid} "
        f"--memory {memory_mb} "
        f"--net0 virtio,bridge={bridge},firewall=1 "
        f"--cicustom 'user={_SNIPPETS_VOLID}/{snippet_name}' "
        f"--ipconfig0 ip={mgmt_ip}/{prefix_len},gw={gateway}"
    ))
    await _run(conn, f"qm cloudinit update {vmid}")
    await _run(conn, f"qm start {vmid}")
    logger.info("Mgmt VM VMID=%d started", vmid)
    return vmid


async def create_talos_vm(
    conn: asyncssh.SSHClientConnection,
    cluster_id: str,
    hostname: str,
    node_name: str,
    ip: str,
    prefix_len: int,
    gateway: str,
    bridge: str,
    cpu: int,
    memory_mb: int,
    disk_gb: int,
    snippet_name: str,
    storage: str = "ceph-vm",
    talos_version: str = "v1.13.0",
) -> int:
    """Create a Talos VM (nocloud ISO + cloud-init config from CephFS). Returns VMID."""
    vmid        = await _next_vmid(conn)
    nocloud_iso = _NOCLOUD_ISO_VOLID.format(version=talos_version)

    await _run(conn, (
        f"qm create {vmid} "
        f"--name {hostname} "
        f"--memory {memory_mb} "
        f"--cores {cpu} "
        f"--cpu x86-64-v2-AES "
        f"--machine q35 "
        f"--ostype l26 "
        f"--scsihw virtio-scsi-single "
        f"--agent 1 "
        f"--net0 virtio,bridge={bridge},firewall=1"
    ))
    await _run(conn, (
        f"qm set {vmid} "
        f"--scsi0 {storage}:{disk_gb},format=raw,cache=writeback,discard=on,iothread=1"
    ))
    await _run(conn, f"qm set {vmid} --ide2 {nocloud_iso},media=cdrom")
    await _run(conn, f"qm set {vmid} --ide0 local:cloudinit")
    await _run(conn, f"qm set {vmid} --boot order='scsi0;ide2;net0'")
    await _run(conn, (
        f"qm set {vmid} "
        f"--cicustom 'user={_SNIPPETS_VOLID}/{snippet_name}' "
        f"--ipconfig0 ip={ip}/{prefix_len},gw={gateway}"
    ))
    await _run(conn, f"qm cloudinit update {vmid}")

    # Verify the machineconfig snippet was actually included in the cloud-init ISO.
    # An empty dump means cicustom was not applied — helps diagnose storage issues.
    ci_check = await conn.run(
        f"qm cloudinit dump {vmid} user 2>/dev/null | head -c 30 || echo EMPTY"
    )
    ci_preview = ci_check.stdout.strip()
    if ci_preview and ci_preview != "EMPTY":
        logger.info("VMID=%d cloud-init user-data preview: %s…", vmid, ci_preview[:30])
    else:
        logger.warning(
            "VMID=%d cloud-init user-data is EMPTY — snippet '%s' may not be readable. "
            "Check: pvesm status | grep cephfs; ls %s/",
            vmid, snippet_name, _SNIPPETS_DIR,
        )

    await _run(conn, f"qm start {vmid}")
    logger.info("Talos VM VMID=%d (%s) started", vmid, hostname)
    return vmid


# ── Wait helpers ───────────────────────────────────────────────────────────────

async def wait_for_talos_api(
    conn: asyncssh.SSHClientConnection,
    ip: str,
    timeout: int = 600,
) -> None:
    """
    Poll until Talos API port 50000 opens (via Proxmox SSH).
    Uses bash /dev/tcp which works on all Proxmox versions regardless of nc variant.
    Talos needs to: boot ISO → read config → install to Ceph disk → reboot → start API.
    On Ceph RBD this typically takes 5–8 minutes, so default timeout is 600s.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    elapsed  = 0
    while asyncio.get_event_loop().time() < deadline:
        # bash /dev/tcp is universal and unambiguous — no nc variant issues
        result = await conn.run(
            f"(timeout 3 bash -c 'echo >/dev/tcp/{ip}/50000' 2>/dev/null && echo open) || echo closed"
        )
        if "open" in result.stdout:
            logger.info("Talos API up on %s:50000 (after ~%ds)", ip, elapsed)
            return
        await asyncio.sleep(10)
        elapsed += 10
    raise RuntimeError(
        f"Talos API on {ip} did not come up within {timeout}s.\n"
        f"To diagnose, SSH to the Proxmox host and run:\n"
        f"  qm list | grep -i talos          # find the CP VM ID\n"
        f"  qm cloudinit dump <vmid> user | head -5   # verify machineconfig was applied\n"
        f"  bash -c 'echo >/dev/tcp/{ip}/50000' && echo up || echo down  # test port\n"
        f"Then open the VM console in the Proxmox UI to see the Talos boot log."
    )


async def wait_for_ssh(
    conn: asyncssh.SSHClientConnection,
    ip: str,
    timeout: int = 180,
) -> None:
    """Poll until SSH port 22 opens on ip."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        result = await conn.run(
            f"(timeout 3 bash -c 'echo >/dev/tcp/{ip}/22' 2>/dev/null && echo open) || echo closed"
        )
        if "open" in result.stdout:
            return
        await asyncio.sleep(5)
    raise RuntimeError(f"SSH on {ip} did not come up within {timeout}s")


# ── Kubeconfig retrieval ───────────────────────────────────────────────────────

async def get_kubeconfig(
    conn: asyncssh.SSHClientConnection,
    cluster_id: str,
    master_ip: str,
) -> tuple[str, str]:
    """Return (kubeconfig_b64, talosconfig_b64)."""
    work_dir    = f"/tmp/xks-{cluster_id}"
    talosconfig = f"{work_dir}/talosconfig"
    kubeconfig  = f"{work_dir}/kubeconfig"

    await _run(conn, (
        f"talosctl kubeconfig "
        f"--nodes {master_ip} --endpoints {master_ip} "
        f"--talosconfig {talosconfig} "
        f"{kubeconfig}"
    ), timeout=60)

    kube_b64  = await _run(conn, f"base64 -w0 {kubeconfig}")
    talos_b64 = await _run(conn, f"base64 -w0 {talosconfig}")
    return kube_b64, talos_b64


async def deploy_kubeconfig_to_mgmt(
    conn: asyncssh.SSHClientConnection,
    cluster_id: str,
    mgmt_ip: str,
) -> None:
    """SCP kubeconfig + talosconfig to the mgmt VM (uses Proxmox root key)."""
    work_dir = f"/tmp/xks-{cluster_id}"
    scp_opts = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"

    await _run(conn, (
        f"ssh {scp_opts} rocky@{mgmt_ip} 'mkdir -p ~/.kube ~/.talos'"
    ), timeout=30)
    await _run(conn, (
        f"scp {scp_opts} {work_dir}/kubeconfig rocky@{mgmt_ip}:~/.kube/config"
    ), timeout=30)
    await _run(conn, (
        f"scp {scp_opts} {work_dir}/talosconfig rocky@{mgmt_ip}:~/.talos/config"
    ), timeout=30)
    logger.info("kubeconfig/talosconfig deployed to mgmt VM %s", mgmt_ip)


# ── Main entry point ───────────────────────────────────────────────────────────

async def provision(
    cluster_id: str,
    cluster_name: str,
    datacenter_id: str,
    node_name: str,
    bridge: str,
    mgmt_ip: str,
    master_ip: str,
    worker_ips: list[str],
    prefix_len: int,
    gateway: str,
    ssh_public_key: str,
    master_cpu: int,
    master_memory_mb: int,
    master_disk_gb: int,
    worker_cpu: int,
    worker_memory_mb: int,
    worker_disk_gb: int,
    mgmt_memory_mb: int,
    mgmt_disk_gb: int,
    storage: str,
    talos_version: str,
    k8s_version: str,
    on_progress,   # async callable(msg: str)
) -> tuple[str, str, str]:
    """
    Full cluster provisioning. Returns (kubeconfig_b64, talosconfig_b64, worker_template_b64).
    Calls on_progress(msg) at each major step for live status updates.
    """
    dc           = proxmox_store.get(datacenter_id)
    password     = proxmox_store.get_password(datacenter_id)
    proxmox_host = dc.host

    # Prefer kvm node (has talosctl + internet access) for SSH operations.
    try:
        kvm_dc       = next((d for d in proxmox_store.list_all() if d.host == "172.16.16.254"), None)
        talos_host   = kvm_dc.host if kvm_dc else proxmox_host
        talos_password = proxmox_store.get_password(kvm_dc.id) if kvm_dc else password
    except Exception:
        talos_host   = proxmox_host
        talos_password = password

    # Resolve the IP of the specific Proxmox node the user selected.
    # proxmox_host is the DC's registered host (typically kvm), but node_name
    # may point to a different cluster member (e.g. srv1 at 172.16.16.253).
    target_node_host = _get_node_host(datacenter_id, node_name, proxmox_host)

    async with asyncssh.connect(
        talos_host, username="root", password=talos_password,
        known_hosts=None, connect_timeout=15,
    ) as kvm_conn:

        # ── Step 1: Nocloud ISO ────────────────────────────────────────────────
        await on_progress("Ensuring nocloud Talos ISO…")
        await ensure_nocloud_iso(kvm_conn, talos_version)

        # ── Step 2: Proxmox root public key ───────────────────────────────────
        proxmox_pub_key = await _run(
            kvm_conn,
            "cat /root/.ssh/id_rsa.pub 2>/dev/null || "
            "(ssh-keygen -t rsa -N '' -f /root/.ssh/id_rsa -q && cat /root/.ssh/id_rsa.pub)"
        )

        # ── Step 3: Talos config generation ───────────────────────────────────
        await on_progress("Generating Talos cluster secrets…")
        await generate_talos_config(kvm_conn, cluster_id, cluster_name, master_ip)

        # Save worker template immediately — available even if later steps fail
        work_dir = f"/tmp/xks-{cluster_id}"
        _early_template = await _run(kvm_conn, f"base64 -w0 {work_dir}/worker.yaml")
        if _early_template:
            from app.xks.service import update_cluster as _uc
            _uc(cluster_id, worker_template=_early_template)

        # ── Ensure CephFS snippets dir exists and is enabled ──────────────────
        await _run(kvm_conn, "pvesm set cephfs --content iso,vztmpl,backup,snippets")
        await _run(kvm_conn, f"mkdir -p {_SNIPPETS_DIR}")

        # ── Step 4: Write mgmt VM cloud-init snippet ───────────────────────────
        await on_progress("Writing mgmt VM cloud-init snippet…")
        mgmt_snippet = await write_mgmt_snippet(
            kvm_conn, cluster_id, cluster_name, ssh_public_key, proxmox_pub_key,
            talos_version=talos_version, k8s_version=k8s_version,
        )

        # ── Step 5: Patch Talos configs → CephFS snippets ─────────────────────
        await on_progress("Patching Talos machine configs with static IPs…")
        cp_snippet = await patch_talos_config(
            kvm_conn, cluster_id, "controlplane",
            f"{master_ip}/{prefix_len}", gateway,
            f"{cluster_name}-cp",
        )
        worker_snippets = []
        for i, wip in enumerate(worker_ips):
            ws = await patch_talos_config(
                kvm_conn, cluster_id, "worker",
                f"{wip}/{prefix_len}", gateway,
                f"{cluster_name}-worker-{i + 1}",
            )
            worker_snippets.append(ws)

        # ── Open node_conn for VM operations ──────────────────────────────────
        # qm clone/create/set/start must run on the Proxmox node that owns the
        # templates and where the new VMs will live. kvm_conn is for talosctl only.
        # When cluster is on the same node as kvm: node_conn = kvm_conn (no overhead).
        # When cluster is on srv1: open a second SSH connection to srv1.
        async with contextlib.AsyncExitStack() as _stack:
            if target_node_host != talos_host:
                node_conn = await _stack.enter_async_context(
                    asyncssh.connect(
                        target_node_host, username="root", password=password,
                        known_hosts=None, connect_timeout=15,
                    )
                )
                logger.info("Opened separate node_conn to %s for VM operations", target_node_host)
            else:
                node_conn = kvm_conn

            # ── Step 6: Create mgmt VM ─────────────────────────────────────────
            await on_progress("Creating management VM (from mgmt-xks template)…")
            mgmt_tmpl_vmid = _MGMT_TEMPLATE.get(node_name, _DEFAULT_MGMT_TEMPLATE)
            mgmt_vmid = await create_mgmt_vm(
                node_conn, cluster_id, cluster_name, node_name,
                mgmt_ip, prefix_len, gateway, bridge,
                mgmt_memory_mb, mgmt_disk_gb,
                mgmt_snippet, storage,
                template_vmid=mgmt_tmpl_vmid,
            )

            # ── Step 7: Create master VM ───────────────────────────────────────
            await on_progress("Creating Talos control-plane VM…")
            master_vmid = await create_talos_vm(
                node_conn, cluster_id, f"{cluster_name}-cp",
                node_name, master_ip, prefix_len, gateway, bridge,
                master_cpu, master_memory_mb, master_disk_gb,
                cp_snippet, storage, talos_version,
            )

            # ── Step 8: Wait for Talos CP ──────────────────────────────────────
            await on_progress(f"Waiting for control-plane Talos API ({master_ip}:50000) — up to 10 min…")
            await wait_for_talos_api(kvm_conn, master_ip, timeout=600)

            # ── Step 9: Bootstrap cluster (start etcd) ────────────────────────
            await on_progress("Bootstrapping cluster (starting etcd)…")
            talosconfig_path = f"{work_dir}/talosconfig"
            bootstrap_result = await kvm_conn.run(
                f"talosctl --nodes {master_ip} --endpoints {master_ip} "
                f"--talosconfig {talosconfig_path} bootstrap 2>&1"
            )
            if bootstrap_result.exit_status != 0 and "AlreadyExists" not in bootstrap_result.stdout:
                logger.warning("Bootstrap returned: %s", bootstrap_result.stdout.strip())

            for _ in range(30):
                svc = await kvm_conn.run(
                    f"talosctl --nodes {master_ip} --endpoints {master_ip} "
                    f"--talosconfig {talosconfig_path} service etcd 2>/dev/null | grep '^STATE'"
                )
                if "Running" in svc.stdout:
                    break
                await asyncio.sleep(10)

            # ── Step 10: Create worker VMs ─────────────────────────────────────
            worker_vmids = []
            for i, (wip, ws) in enumerate(zip(worker_ips, worker_snippets)):
                await on_progress(f"Creating worker {i + 1}/{len(worker_ips)} ({wip})…")
                w_vmid = await create_talos_vm(
                    node_conn, cluster_id, f"{cluster_name}-worker-{i + 1}",
                    node_name, wip, prefix_len, gateway, bridge,
                    worker_cpu, worker_memory_mb, worker_disk_gb,
                    ws, storage, talos_version,
                )
                worker_vmids.append(w_vmid)

            # ── Step 11: Wait for workers ──────────────────────────────────────
            for i, wip in enumerate(worker_ips):
                await on_progress(f"Waiting for worker {i + 1} Talos API ({wip}:50000)…")
                await wait_for_talos_api(kvm_conn, wip, timeout=600)

            # ── Step 12: Wait for mgmt VM SSH ──────────────────────────────────
            await on_progress("Waiting for mgmt VM SSH…")
            await wait_for_ssh(kvm_conn, mgmt_ip, timeout=180)

            # ── Step 13: Get kubeconfig ────────────────────────────────────────
            await on_progress("Pulling kubeconfig from control-plane…")
            kubeconfig_b64, talosconfig_b64 = await get_kubeconfig(
                kvm_conn, cluster_id, master_ip)

            # ── Step 14: Deploy to mgmt VM ─────────────────────────────────────
            await on_progress("Deploying kubeconfig / talosconfig to mgmt VM…")
            await deploy_kubeconfig_to_mgmt(kvm_conn, cluster_id, mgmt_ip)

            # Re-read worker template (should already be saved at step 3)
            worker_template_b64 = await _run(kvm_conn, f"base64 -w0 {work_dir}/worker.yaml")

            return kubeconfig_b64, talosconfig_b64, worker_template_b64


# ── Add a worker to an existing cluster ───────────────────────────────────────

async def provision_worker(
    cluster_id: str,
    cluster_name: str,
    worker_index: int,
    datacenter_id: str,
    node_name: str,
    bridge: str,
    worker_ip: str,
    prefix_len: int,
    gateway: str,
    cpu: int,
    memory_mb: int,
    disk_gb: int,
    storage: str,
    talos_version: str,
    worker_template_b64: str,
    on_progress,
) -> int:
    """
    Add a single new worker to an existing cluster.
    Returns the new VMID.
    """
    dc           = proxmox_store.get(datacenter_id)
    password     = proxmox_store.get_password(datacenter_id)
    proxmox_host = dc.host

    try:
        kvm_dc       = next((d for d in proxmox_store.list_all() if d.host == "172.16.16.254"), None)
        talos_host   = kvm_dc.host if kvm_dc else proxmox_host
        talos_password = proxmox_store.get_password(kvm_dc.id) if kvm_dc else password
    except Exception:
        talos_host   = proxmox_host
        talos_password = password

    # Resolve the specific node's IP — the user may have selected srv1 while
    # the DC host is kvm. Without this, all worker VMs land on kvm regardless.
    target_node_host = _get_node_host(datacenter_id, node_name, proxmox_host)

    async with asyncssh.connect(
        talos_host, username="root", password=talos_password,
        known_hosts=None, connect_timeout=15,
    ) as kvm_conn:

        work_dir = f"/tmp/xks-{cluster_id}"
        await _run(kvm_conn, f"mkdir -p {work_dir}")

        # Ensure CephFS snippets dir exists (runs from kvm, cluster-wide config)
        await _run(kvm_conn, "pvesm set cephfs --content iso,vztmpl,backup,snippets")
        await _run(kvm_conn, f"mkdir -p {_SNIPPETS_DIR}")

        # Restore worker.yaml and patch with static IP (kvm has talosctl)
        await on_progress("Preparing worker config…")
        await _run(kvm_conn, f"echo '{worker_template_b64}' | base64 -d > {work_dir}/worker.yaml")

        await on_progress(f"Patching worker config with IP {worker_ip}…")
        hostname     = f"{cluster_name}-worker-{worker_index}"
        snippet_name = await patch_talos_config(
            kvm_conn, cluster_id, "worker",
            f"{worker_ip}/{prefix_len}", gateway, hostname,
        )

        # VM creation must run on the node the user selected (may differ from kvm)
        async with contextlib.AsyncExitStack() as _stack:
            if target_node_host != talos_host:
                node_conn = await _stack.enter_async_context(
                    asyncssh.connect(
                        target_node_host, username="root", password=password,
                        known_hosts=None, connect_timeout=15,
                    )
                )
                logger.info("Worker VM will be created on %s (%s)", node_name, target_node_host)
            else:
                node_conn = kvm_conn

            await on_progress(f"Creating worker VM ({worker_ip})…")
            vmid = await create_talos_vm(
                node_conn, cluster_id, hostname,
                node_name, worker_ip, prefix_len, gateway, bridge,
                cpu, memory_mb, disk_gb,
                snippet_name, storage, talos_version,
            )

            await on_progress(f"Waiting for worker Talos API ({worker_ip}:50000)…")
            await wait_for_talos_api(kvm_conn, worker_ip, timeout=600)

            return vmid


