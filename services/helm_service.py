"""
Helm service — wraps the Helm CLI binary via asyncio subprocess.

All commands are run with KUBECONFIG pointing to a temp file built from
the cluster record so no cluster state leaks between calls.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from core.config import settings
from models.cluster import AccessMethod, ClusterRecord
from models.resources import (
    ActionResponse,
    HelmInstallRequest,
    HelmReleaseResponse,
    HelmRollbackRequest,
    HelmUpgradeRequest,
)
from services.cluster_access import _b64decode_str

logger = logging.getLogger(__name__)


class HelmNotFoundError(RuntimeError):
    pass


def _check_helm() -> str:
    path = shutil.which(settings.helm_bin)
    if not path:
        raise HelmNotFoundError(
            f"Helm binary '{settings.helm_bin}' not found in PATH. "
            "Install Helm: https://helm.sh/docs/intro/install/"
        )
    return path


_HELM_HOME = os.path.join(os.environ.get("DATA_DIR", "/app/data"), "helm")


async def _run_helm(args: List[str], kubeconfig_path: str, timeout: int = 300) -> str:
    """Execute a helm command and return stdout. Raises on non-zero exit."""
    helm = _check_helm()
    env = {
        **os.environ,
        "KUBECONFIG": kubeconfig_path,
        "HELM_DEBUG": "0",
        # Store repos/plugins in PVC so they survive pod restarts
        "HELM_DATA_HOME": _HELM_HOME,
        "HELM_CONFIG_HOME": _HELM_HOME,
        "HELM_CACHE_HOME": os.path.join(_HELM_HOME, "cache"),
    }
    cmd = [helm] + args
    logger.debug("helm cmd: %s", " ".join(cmd))

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise TimeoutError(f"helm command timed out after {timeout}s")

    out = stdout.decode().strip()
    err = stderr.decode().strip()

    if proc.returncode != 0:
        raise RuntimeError(f"helm error (exit {proc.returncode}): {err or out}")

    return out


def _kubeconfig_from_record(record: ClusterRecord) -> str:
    """
    Return a path to a kubeconfig for this record.
    Creates a temp file if the content is embedded.
    """
    if record.access_method == AccessMethod.KUBECONFIG_PATH and record.kubeconfig_path:
        return os.path.expanduser(record.kubeconfig_path)

    if record.access_method == AccessMethod.KUBECONFIG_CONTENT and record.kubeconfig_content:
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False, prefix="helm_kube_")
        tmp.write(_b64decode_str(record.kubeconfig_content))
        tmp.flush()
        tmp.close()
        return tmp.name

    if record.access_method == AccessMethod.SERVICE_ACCOUNT and record.sa_token and record.api_server:
        # Build a minimal kubeconfig for the SA token
        kubeconfig: Dict[str, Any] = {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [{"name": "cluster", "cluster": {
                "server": record.api_server,
                "insecure-skip-tls-verify": not bool(record.ca_cert),
            }}],
            "users": [{"name": "sa", "user": {"token": _b64decode_str(record.sa_token)}}],
            "contexts": [{"name": "ctx", "context": {"cluster": "cluster", "user": "sa"}}],
            "current-context": "ctx",
        }
        if record.ca_cert:
            kubeconfig["clusters"][0]["cluster"]["certificate-authority-data"] = record.ca_cert
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False, prefix="helm_kube_sa_")
        yaml.dump(kubeconfig, tmp)
        tmp.flush()
        tmp.close()
        return tmp.name

    if record.access_method == AccessMethod.SSH_PROXY and record.ssh_proxy:
        # Tunnel should already be open; point to localhost:local_bind_port
        proxy = record.ssh_proxy
        kubeconfig = {
            "apiVersion": "v1", "kind": "Config",
            "clusters": [{"name": "cluster", "cluster": {
                "server": f"https://127.0.0.1:{proxy.local_bind_port}",
                "insecure-skip-tls-verify": True,
            }}],
            "users": [{"name": "sa", "user": {"token": _b64decode_str(record.sa_token) if record.sa_token else ""}}],
            "contexts": [{"name": "ctx", "context": {"cluster": "cluster", "user": "sa"}}],
            "current-context": "ctx",
        }
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False, prefix="helm_kube_ssh_")
        yaml.dump(kubeconfig, tmp)
        tmp.flush()
        tmp.close()
        return tmp.name

    # in-cluster or fallback
    return os.path.expanduser("~/.kube/config")


# ── HelmService ────────────────────────────────────────────────────────────────

class HelmService:

    async def list_releases(
        self,
        record: ClusterRecord,
        namespace: Optional[str] = None,
        all_namespaces: bool = True,
    ) -> List[HelmReleaseResponse]:
        kc_path = _kubeconfig_from_record(record)
        args = ["list", "--output", "json"]
        if all_namespaces:
            args.append("--all-namespaces")
        elif namespace:
            args += ["--namespace", namespace]

        out = await _run_helm(args, kc_path)
        releases = json.loads(out) if out else []
        return [
            HelmReleaseResponse(
                name=r["name"],
                namespace=r["namespace"],
                chart=r["chart"],
                chart_version=r.get("chart", "").rsplit("-", 1)[-1],
                app_version=r.get("app_version"),
                status=r["status"],
                revision=int(r.get("revision", 1)),
                updated=r.get("updated"),
                description=r.get("description"),
            )
            for r in releases
        ]

    async def get_release(
        self, record: ClusterRecord, release_name: str, namespace: str
    ) -> HelmReleaseResponse:
        releases = await self.list_releases(record, namespace=namespace, all_namespaces=False)
        for r in releases:
            if r.name == release_name:
                return r
        raise KeyError(f"Helm release '{release_name}' not found in '{namespace}'")

    async def install(
        self, record: ClusterRecord, req: HelmInstallRequest
    ) -> ActionResponse:
        kc_path = _kubeconfig_from_record(record)
        args = [
            "install", req.release_name, req.chart,
            "--namespace", req.namespace,
            "--output", "json",
        ]
        if req.version:
            args += ["--version", req.version]
        if req.create_namespace:
            args.append("--create-namespace")
        if req.wait:
            args += ["--wait", "--timeout", req.timeout]
        if req.atomic:
            args.append("--atomic")

        # Auto-update repo if chart is repo/chart-name format
        if "/" in req.chart and not req.chart.startswith("oci://") and not req.chart.startswith("./") and not req.chart.startswith("/"):
            repo_name = req.chart.split("/")[0]
            try:
                await _run_helm(["repo", "update", repo_name], kc_path)
            except RuntimeError:
                pass  # Ignore if repo not found, helm will fail with a clear error

        # Write values to temp file
        values_file = await self._write_values(req.values, req.values_yaml)
        if values_file:
            args += ["--values", values_file]

        try:
            out = await _run_helm(args, kc_path)
            result = json.loads(out) if out else {}
            return ActionResponse(
                success=True,
                message=f"Release '{req.release_name}' installed",
                details=result,
            )
        finally:
            if values_file and values_file.startswith(tempfile.gettempdir()):
                Path(values_file).unlink(missing_ok=True)

    async def upgrade(
        self,
        record: ClusterRecord,
        release_name: str,
        namespace: str,
        req: HelmUpgradeRequest,
    ) -> ActionResponse:
        kc_path = _kubeconfig_from_record(record)
        chart = req.chart or release_name   # re-use same chart if not specified
        args = [
            "upgrade", release_name, chart,
            "--namespace", namespace,
            "--install",
            "--output", "json",
        ]
        if req.version:
            args += ["--version", req.version]
        if req.wait:
            args += ["--wait", "--timeout", req.timeout]
        if req.atomic:
            args.append("--atomic")
        if req.reset_values:
            args.append("--reset-values")
        if req.force:
            args.append("--force")

        values_file = await self._write_values(req.values, req.values_yaml)
        if values_file:
            args += ["--values", values_file]

        try:
            out = await _run_helm(args, kc_path)
            result = json.loads(out) if out else {}
            return ActionResponse(
                success=True,
                message=f"Release '{release_name}' upgraded",
                details=result,
            )
        finally:
            if values_file and values_file.startswith(tempfile.gettempdir()):
                Path(values_file).unlink(missing_ok=True)

    async def rollback(
        self,
        record: ClusterRecord,
        release_name: str,
        namespace: str,
        req: HelmRollbackRequest,
    ) -> ActionResponse:
        kc_path = _kubeconfig_from_record(record)
        args = ["rollback", release_name, "--namespace", namespace]
        if req.revision is not None:
            args.append(str(req.revision))
        if req.wait:
            args += ["--wait"]
        if req.force:
            args.append("--force")

        await _run_helm(args, kc_path)
        return ActionResponse(success=True, message=f"Release '{release_name}' rolled back")

    async def uninstall(
        self, record: ClusterRecord, release_name: str, namespace: str
    ) -> ActionResponse:
        kc_path = _kubeconfig_from_record(record)
        args = ["uninstall", release_name, "--namespace", namespace]
        await _run_helm(args, kc_path)
        return ActionResponse(success=True, message=f"Release '{release_name}' uninstalled")

    async def get_values(
        self, record: ClusterRecord, release_name: str, namespace: str
    ) -> Dict[str, Any]:
        kc_path = _kubeconfig_from_record(record)
        out = await _run_helm(
            ["get", "values", release_name, "--namespace", namespace, "--output", "json"],
            kc_path,
        )
        return json.loads(out) if out else {}

    async def get_history(
        self, record: ClusterRecord, release_name: str, namespace: str
    ) -> List[Dict[str, Any]]:
        kc_path = _kubeconfig_from_record(record)
        out = await _run_helm(
            ["history", release_name, "--namespace", namespace, "--output", "json"],
            kc_path,
        )
        return json.loads(out) if out else []

    async def search_repo(self, keyword: str, update: bool = False) -> List[Dict[str, Any]]:
        kc = os.path.expanduser("~/.kube/config")
        if update:
            try:
                await _run_helm(["repo", "update"], kc)
            except Exception:
                pass  # continue even if update fails
        out = await _run_helm(
            ["search", "repo", keyword, "--versions", "--output", "json"],
            kc,
        )
        return json.loads(out) if out else []

    async def repo_add(self, name: str, url: str, username: Optional[str] = None, password: Optional[str] = None) -> ActionResponse:
        is_oci = url.startswith("oci://")
        kc = os.path.expanduser("~/.kube/config")
        if is_oci:
            # Login to OCI registry
            registry = url.replace("oci://", "").split("/")[0]
            login_args = ["registry", "login", registry]
            if username:
                login_args += ["--username", username]
            if password:
                login_args += ["--password-stdin"]
                # Pass password via stdin
                await self._run_helm_stdin(login_args, kc, stdin=password)
            else:
                await _run_helm(login_args, kc)
        else:
            args = ["repo", "add", name, url, "--force-update"]
            if username:
                args += ["--username", username]
            if password:
                args += ["--password", password]
            await _run_helm(args, kc)
            await _run_helm(["repo", "update", name], kc)
        return ActionResponse(success=True, message=f"Helm repo '{name}' added and updated")

    async def repo_remove(self, name: str) -> ActionResponse:
        try:
            await _run_helm(["repo", "remove", name], os.path.expanduser("~/.kube/config"))
        except RuntimeError:
            pass  # Already removed
        return ActionResponse(success=True, message=f"Helm repo '{name}' removed")

    async def repo_update(self, name: str) -> ActionResponse:
        await _run_helm(["repo", "update", name], os.path.expanduser("~/.kube/config"))
        return ActionResponse(success=True, message=f"Repo '{name}' updated")

    async def _run_helm_stdin(self, args: List[str], kubeconfig_path: str, stdin: str, timeout: int = 60) -> str:
        helm = _check_helm()
        env = {
            **os.environ,
            "KUBECONFIG": kubeconfig_path,
            "HELM_DEBUG": "0",
            "HELM_DATA_HOME": _HELM_HOME,
            "HELM_CONFIG_HOME": _HELM_HOME,
            "HELM_CACHE_HOME": os.path.join(_HELM_HOME, "cache"),
        }
        proc = await asyncio.create_subprocess_exec(
            *([helm] + args),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=stdin.encode()), timeout=timeout
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise TimeoutError("helm registry login timed out")
        if proc.returncode != 0:
            raise RuntimeError(f"helm error (exit {proc.returncode}): {stderr.decode().strip()}")
        return stdout.decode().strip()

    async def repo_list(self) -> List[Dict[str, Any]]:
        try:
            out = await _run_helm(
                ["repo", "list", "--output", "json"],
                os.path.expanduser("~/.kube/config"),
            )
            return json.loads(out) if out else []
        except RuntimeError:
            return []   # no repos configured yet

    # ── Helpers ────────────────────────────────────────────────────────────────

    async def _write_values(
        self,
        values: Dict[str, Any],
        values_yaml: Optional[str],
    ) -> Optional[str]:
        """Write merged values to a temp YAML file, return its path or None."""
        merged: Dict[str, Any] = {}
        if values_yaml:
            merged.update(yaml.safe_load(values_yaml) or {})
        if values:
            merged.update(values)
        if not merged:
            return None
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False, prefix="helm_vals_"
        )
        yaml.dump(merged, tmp)
        tmp.flush()
        tmp.close()
        return tmp.name


helm_service = HelmService()
