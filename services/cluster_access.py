"""
Cluster access layer — builds a kubernetes ApiClient from any credential type.

Supported methods:
  1. kubeconfig_path    — path to a kubeconfig file on disk
  2. kubeconfig_content — raw kubeconfig YAML text
  3. service_account    — bearer token + API server + optional CA cert
  4. in_cluster         — running inside a Pod with a mounted ServiceAccount
  5. ssh_proxy          — SSH tunnel to reach the K8s API through a jump host

NOTE: Methods 1 & 2 can ALSO have ssh_proxy set.  When they do, the backend
opens a persistent SSH tunnel first, then loads the kubeconfig (which is
expected to point at localhost:<local_bind_port>).
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import tempfile
import threading
import warnings
from typing import Dict, Optional

from kubernetes import client as k8s_client
from kubernetes import config as k8s_config

from models.cluster import AccessMethod, ClusterRecord, SSHProxyConfig

# Suppress TripleDES deprecation noise from paramiko/cryptography version mismatch
warnings.filterwarnings("ignore", category=DeprecationWarning, module="paramiko")
warnings.filterwarnings("ignore", message=".*TripleDES.*")

logger = logging.getLogger(__name__)


# ── Base64 decode helper ───────────────────────────────────────────────────────

def _b64decode_str(value: str) -> str:
    """
    Try to base64-decode a string. Returns the decoded UTF-8 string if the
    input is valid base64, otherwise returns the original string unchanged
    (backward compatibility for values stored as plain text).
    """
    try:
        # Add padding if needed
        padded = value + "=" * ((-len(value)) % 4)
        decoded = base64.b64decode(padded).decode("utf-8")
        # Sanity check: decoded result should be printable text
        if decoded.isprintable() or "\n" in decoded:
            return decoded
    except Exception:
        pass
    return value


# ── Persistent SSH Tunnel Manager ─────────────────────────────────────────────

class _TunnelManager:
    """
    Singleton that keeps one SSHTunnelForwarder alive per unique tunnel key.
    Thread-safe; tunnels are reused across requests.
    """
    _instance: Optional["_TunnelManager"] = None
    _class_lock = threading.Lock()

    def __init__(self) -> None:
        self._tunnels: Dict[str, object] = {}   # key → SSHTunnelForwarder
        self._lock = threading.Lock()

    @classmethod
    def get(cls) -> "_TunnelManager":
        with cls._class_lock:
            if cls._instance is None:
                cls._instance = cls()
        return cls._instance

    def _key(self, cfg: SSHProxyConfig) -> str:
        return f"{cfg.host}:{cfg.port}:{cfg.k8s_api_host}:{cfg.k8s_api_port}:{cfg.local_bind_port}"

    def ensure_open(self, cfg: SSHProxyConfig) -> int:
        """
        Open the tunnel if not already running.
        Returns the local bind port.
        Raises RuntimeError if sshtunnel is not installed or connection fails.
        """
        try:
            from sshtunnel import SSHTunnelForwarder  # type: ignore
        except ImportError:
            raise RuntimeError(
                "sshtunnel is required for SSH proxy access: pip install sshtunnel"
            )

        key = self._key(cfg)
        with self._lock:
            existing = self._tunnels.get(key)
            if existing is not None:
                try:
                    if existing.is_active:  # type: ignore[union-attr]
                        logger.debug("Reusing SSH tunnel: %s", key)
                        return cfg.local_bind_port
                except Exception:
                    pass
                try:
                    existing.stop()  # type: ignore[union-attr]
                except Exception:
                    pass
                del self._tunnels[key]

            # Build kwargs
            connect_kwargs: dict = {
                "ssh_address_or_host": (cfg.host, cfg.port),
                "ssh_username": cfg.username,
                "remote_bind_address": (cfg.k8s_api_host, cfg.k8s_api_port),
                "local_bind_address": ("127.0.0.1", cfg.local_bind_port),
                "set_keepalive": 30.0,
            }

            # Auth priority: explicit private_key content > password > default ~/.ssh keys
            if cfg.private_key:
                tmp_key = tempfile.NamedTemporaryFile(
                    mode="w", suffix=".pem", delete=False, prefix="cw_key_"
                )
                tmp_key.write(cfg.private_key)
                tmp_key.close()
                connect_kwargs["ssh_pkey"] = tmp_key.name
                if cfg.private_key_passphrase:
                    connect_kwargs["ssh_private_key_password"] = cfg.private_key_passphrase
            elif cfg.password:
                connect_kwargs["ssh_password"] = cfg.password
            else:
                # Try default SSH keys in order
                for name in ("id_rsa", "id_ed25519", "id_ecdsa"):
                    path = os.path.expanduser(f"~/.ssh/{name}")
                    if os.path.exists(path):
                        connect_kwargs["ssh_pkey"] = path
                        logger.debug("Using SSH key: %s", path)
                        break

            server = SSHTunnelForwarder(**connect_kwargs)
            server.start()
            self._tunnels[key] = server
            logger.info(
                "SSH tunnel open: 127.0.0.1:%d → %s:%d  (via %s@%s:%d)",
                cfg.local_bind_port,
                cfg.k8s_api_host,
                cfg.k8s_api_port,
                cfg.username,
                cfg.host,
                cfg.port,
            )
            return cfg.local_bind_port

    def close(self, cfg: SSHProxyConfig) -> None:
        key = self._key(cfg)
        with self._lock:
            server = self._tunnels.pop(key, None)
            if server:
                try:
                    server.stop()  # type: ignore[union-attr]
                    logger.info("SSH tunnel closed: %s", key)
                except Exception as exc:
                    logger.warning("Error closing SSH tunnel %s: %s", key, exc)

    def close_all(self) -> None:
        with self._lock:
            for server in self._tunnels.values():
                try:
                    server.stop()  # type: ignore[union-attr]
                except Exception:
                    pass
            self._tunnels.clear()
            logger.info("All SSH tunnels closed")


tunnel_manager = _TunnelManager.get()


# ── Helpers ────────────────────────────────────────────────────────────────────

def _write_temp(content: str, suffix: str = ".yaml", prefix: str = "cw_") -> str:
    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False, prefix=prefix)
    tmp.write(content)
    tmp.flush()
    tmp.close()
    return tmp.name


# ── Configuration factory ──────────────────────────────────────────────────────

def _build_configuration_from_record(record: ClusterRecord) -> k8s_client.Configuration:
    """
    Build a kubernetes.client.Configuration from a ClusterRecord.

    Rule: if ssh_proxy is set on ANY access_method, open the tunnel FIRST,
    then build the config (kubeconfig server URL must point at the tunnel).
    """

    # Step 1 — open SSH tunnel if needed (idempotent, reuses if already open)
    if record.ssh_proxy:
        tunnel_manager.ensure_open(record.ssh_proxy)

    method = record.access_method

    # Step 2 — build the Configuration

    if method == AccessMethod.IN_CLUSTER:
        k8s_config.load_incluster_config()
        return k8s_client.Configuration.get_default_copy()

    if method in (AccessMethod.KUBECONFIG_PATH, AccessMethod.KUBECONFIG_CONTENT):
        if method == AccessMethod.KUBECONFIG_CONTENT and record.kubeconfig_content:
            kc_path = _write_temp(_b64decode_str(record.kubeconfig_content), prefix="cw_kube_")
        elif record.kubeconfig_path:
            kc_path = os.path.expanduser(record.kubeconfig_path)
        else:
            kc_path = os.path.expanduser("~/.kube/config")

        cfg = k8s_client.Configuration()
        k8s_config.load_kube_config(config_file=kc_path, client_configuration=cfg)

        # When the API server is reachable via SSH tunnel, disable SSL verification
        # for the local loopback connection (the real TLS check happens at the far end)
        if record.ssh_proxy:
            cfg.verify_ssl = False

        return cfg

    if method == AccessMethod.SERVICE_ACCOUNT:
        cfg = k8s_client.Configuration()
        cfg.host = record.api_server

        if record.ca_cert:
            ca_bytes = base64.b64decode(record.ca_cert)
            tmp_ca = tempfile.NamedTemporaryFile(
                mode="wb", suffix=".crt", delete=False, prefix="cw_ca_"
            )
            tmp_ca.write(ca_bytes)
            tmp_ca.close()
            cfg.ssl_ca_cert = tmp_ca.name
            cfg.verify_ssl = True
        else:
            cfg.verify_ssl = False

        if record.sa_token:
            cfg.api_key["authorization"] = f"Bearer {_b64decode_str(record.sa_token)}"

        return cfg

    if method == AccessMethod.SSH_PROXY:
        # Tunnel already opened in Step 1 above
        proxy = record.ssh_proxy
        cfg = k8s_client.Configuration()
        cfg.host = f"https://127.0.0.1:{proxy.local_bind_port}"
        cfg.verify_ssl = False

        # If a kubeconfig is also provided, use it for auth credentials
        if record.kubeconfig_content or record.kubeconfig_path:
            if record.kubeconfig_content:
                kc_path = _write_temp(_b64decode_str(record.kubeconfig_content), prefix="cw_kube_")
            else:
                kc_path = os.path.expanduser(record.kubeconfig_path)
            k8s_config.load_kube_config(config_file=kc_path, client_configuration=cfg)
            # Override host back to tunnel — kubeconfig server URL is irrelevant here
            cfg.host = f"https://127.0.0.1:{proxy.local_bind_port}"
            cfg.verify_ssl = False
        elif record.sa_token:
            cfg.api_key["authorization"] = f"Bearer {_b64decode_str(record.sa_token)}"

        return cfg

    raise ValueError(f"Unsupported access method: {method}")


def get_api_client(record: ClusterRecord) -> k8s_client.ApiClient:
    """
    Synchronous factory.
    Opens SSH tunnel if needed (fast after first call — tunnel is reused).
    Caller must close the returned ApiClient.
    """
    configuration = _build_configuration_from_record(record)
    return k8s_client.ApiClient(configuration=configuration)


async def get_api_client_async(record: ClusterRecord) -> k8s_client.ApiClient:
    """Async wrapper — runs blocking tunnel setup in thread pool."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, get_api_client, record)


# ── Connectivity probe ─────────────────────────────────────────────────────────

async def probe_cluster(record: ClusterRecord) -> dict:
    """
    Quick connectivity check.
    Returns version, namespaces, nodes, pod_count.
    Raises on any connectivity error.
    """
    api_client = await get_api_client_async(record)
    try:
        loop = asyncio.get_event_loop()

        def _sync_probe():
            version_api = k8s_client.VersionApi(api_client)
            core_api    = k8s_client.CoreV1Api(api_client)

            version    = version_api.get_code()
            namespaces = core_api.list_namespace()
            nodes      = core_api.list_node()
            pods       = core_api.list_pod_for_all_namespaces()

            # Try to fetch cluster CIDR from node spec.podCIDR
            cluster_cidr = None
            for n in nodes.items:
                if n.spec and n.spec.pod_cidr:
                    # Trim the host bits to get the network CIDR
                    cluster_cidr = n.spec.pod_cidr
                    break

            # Try to get service CIDR from kube-apiserver manifest or kubeadm configmap
            service_cidr = None
            try:
                cm = core_api.read_namespaced_config_map("kubeadm-config", "kube-system")
                import yaml as _yaml
                cfg_data = cm.data or {}
                cluster_cfg = _yaml.safe_load(cfg_data.get("ClusterConfiguration", "") or "")
                if isinstance(cluster_cfg, dict):
                    networking = cluster_cfg.get("networking", {}) or {}
                    service_cidr = networking.get("serviceSubnet")
                    if not cluster_cidr:
                        cluster_cidr = networking.get("podSubnet")
            except Exception:
                pass  # kubeadm configmap may not exist on all clusters

            return {
                "version":      version.git_version,
                "platform":     version.platform,
                "namespaces":   [ns.metadata.name for ns in namespaces.items],
                "cluster_cidr": cluster_cidr,
                "service_cidr": service_cidr,
                "nodes": [
                    {
                        "name": n.metadata.name,
                        "status": next(
                            (c.status for c in (n.status.conditions or []) if c.type == "Ready"),
                            "Unknown",
                        ),
                        "kubelet_version": (
                            n.status.node_info.kubelet_version
                            if n.status and n.status.node_info else None
                        ),
                    }
                    for n in nodes.items
                ],
                "pod_count": len(pods.items),
            }

        return await loop.run_in_executor(None, _sync_probe)
    finally:
        api_client.close()
