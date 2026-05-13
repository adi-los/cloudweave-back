"""
Core Kubernetes service — wraps the official Python client with async helpers.

All public methods are async and run synchronous K8s SDK calls in a thread pool
to avoid blocking the FastAPI event loop.
"""
from __future__ import annotations

import asyncio
import logging
import warnings
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import yaml
from kubernetes import client as kc
from kubernetes.client.rest import ApiException

from models.cluster import ClusterRecord
from models.resources import (
    ActionResponse,
    ConfigMapCreateRequest,
    ConfigMapResponse,
    ContainerStatus,
    CronJobResponse,
    DaemonSetResponse,
    DeploymentCreateRequest,
    DeploymentResponse,
    JobResponse,
    NamespaceResponse,
    NodeCondition,
    NodeResponse,
    PodResponse,
    PVCCreateRequest,
    PVCResponse,
    SecretCreateRequest,
    SecretResponse,
    ServicePort,
    ServiceResponse,
    StatefulSetResponse,
    StorageClassResponse,
    YAMLApplyRequest,
)
from services.cluster_access import get_api_client

# Suppress InsecureRequestWarning from urllib3 (expected for self-signed k8s certs)
warnings.filterwarnings("ignore", message="Unverified HTTPS request")

logger = logging.getLogger(__name__)


# ── Utility helpers ────────────────────────────────────────────────────────────

def _pod_real_status(p) -> str:
    """
    Compute the real pod status string exactly as kubectl does:
    Terminating > init container issues > container waiting reasons
    (CrashLoopBackOff, ImagePullBackOff, …) > phase.
    """
    if p.metadata.deletion_timestamp:
        return "Terminating"

    phase = p.status.phase or "Unknown"

    if phase in ("Failed", "Succeeded"):
        return phase

    # Init container errors take priority
    for cs in (p.status.init_container_statuses or []):
        if cs.state and cs.state.waiting and cs.state.waiting.reason:
            return f"Init:{cs.state.waiting.reason}"
        if cs.state and cs.state.terminated and cs.state.terminated.exit_code != 0:
            return f"Init:{cs.state.terminated.reason or 'Error'}"

    # Main container waiting/terminated states
    for cs in (p.status.container_statuses or []):
        if cs.state:
            if cs.state.waiting and cs.state.waiting.reason:
                return cs.state.waiting.reason   # CrashLoopBackOff, ImagePullBackOff, etc.
            if cs.state.terminated and cs.state.terminated.exit_code != 0:
                return cs.state.terminated.reason or "Error"

    return phase


def _age(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(tz=timezone.utc) - dt
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def _node_status(node: kc.V1Node) -> str:
    if not node.status or not node.status.conditions:
        return "Unknown"
    for cond in node.status.conditions:
        if cond.type == "Ready":
            return "Ready" if cond.status == "True" else "NotReady"
    return "Unknown"


def _pod_restart_count(pod: kc.V1Pod) -> int:
    if not pod.status or not pod.status.container_statuses:
        return 0
    return sum(c.restart_count or 0 for c in pod.status.container_statuses)


def _pod_ready(pod: kc.V1Pod) -> str:
    if not pod.status or not pod.status.container_statuses:
        return "0/0"
    total = len(pod.status.container_statuses)
    ready = sum(1 for c in pod.status.container_statuses if c.ready)
    return f"{ready}/{total}"


def _extract_images(template) -> List[str]:
    try:
        return [c.image for c in template.spec.containers]
    except Exception:
        return []


# ── Base service ───────────────────────────────────────────────────────────────

class KubernetesService:
    """
    Stateless service — each method opens its own ApiClient using the cluster record.
    """

    def _run(self, record: ClusterRecord, fn, *args, **kwargs):
        """Run a synchronous K8s call in a thread pool, returns awaitable."""
        loop = asyncio.get_event_loop()
        return loop.run_in_executor(None, lambda: self._sync_call(record, fn, *args, **kwargs))

    @staticmethod
    def _sync_call(record: ClusterRecord, fn, *args, **kwargs):
        api_client = get_api_client(record)
        try:
            return fn(api_client, *args, **kwargs)
        finally:
            api_client.close()

    # ── Namespaces ─────────────────────────────────────────────────────────────

    async def list_namespaces(self, record: ClusterRecord) -> List[NamespaceResponse]:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            ns_list = api.list_namespace()
            return [
                NamespaceResponse(
                    name=ns.metadata.name,
                    status=ns.status.phase or "Unknown",
                    labels=ns.metadata.labels or {},
                    age=_age(ns.metadata.creation_timestamp),
                )
                for ns in ns_list.items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def create_namespace(self, record: ClusterRecord, name: str, labels: Dict[str, str] = {}) -> ActionResponse:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            body = kc.V1Namespace(
                metadata=kc.V1ObjectMeta(name=name, labels=labels)
            )
            api.create_namespace(body)
            return ActionResponse(success=True, message=f"Namespace '{name}' created")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def delete_namespace(self, record: ClusterRecord, name: str) -> ActionResponse:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            api.delete_namespace(name)
            return ActionResponse(success=True, message=f"Namespace '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── Nodes ──────────────────────────────────────────────────────────────────

    async def list_nodes(self, record: ClusterRecord) -> List[NodeResponse]:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            nodes = api.list_node()
            result = []
            for n in nodes.items:
                roles = [
                    k.replace("node-role.kubernetes.io/", "")
                    for k in (n.metadata.labels or {})
                    if k.startswith("node-role.kubernetes.io/")
                ]
                conds = []
                for c in (n.status.conditions or []):
                    conds.append(NodeCondition(
                        type=c.type, status=c.status,
                        message=c.message, reason=c.reason,
                    ))
                result.append(NodeResponse(
                    name=n.metadata.name,
                    status=_node_status(n),
                    roles=roles or ["worker"],
                    labels=n.metadata.labels or {},
                    taints=[{"key": t.key, "effect": t.effect, "value": t.value or ""} for t in (n.spec.taints or [])],
                    capacity=n.status.capacity or {},
                    allocatable=n.status.allocatable or {},
                    conditions=conds,
                    addresses=[{"type": a.type, "address": a.address} for a in (n.status.addresses or [])],
                    kubelet_version=n.status.node_info.kubelet_version if n.status.node_info else None,
                    os_image=n.status.node_info.os_image if n.status.node_info else None,
                    container_runtime=n.status.node_info.container_runtime_version if n.status.node_info else None,
                    architecture=n.status.node_info.architecture if n.status.node_info else None,
                    age=_age(n.metadata.creation_timestamp),
                ))
            return result
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def get_node(self, record: ClusterRecord, name: str) -> NodeResponse:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            n = api.read_node(name)
            roles = [
                k.replace("node-role.kubernetes.io/", "")
                for k in (n.metadata.labels or {})
                if k.startswith("node-role.kubernetes.io/")
            ]
            pods = api.list_pod_for_all_namespaces(field_selector=f"spec.nodeName={name}")
            conds = [NodeCondition(type=c.type, status=c.status, message=c.message, reason=c.reason)
                     for c in (n.status.conditions or [])]
            return NodeResponse(
                name=n.metadata.name,
                status=_node_status(n),
                roles=roles or ["worker"],
                labels=n.metadata.labels or {},
                taints=[{"key": t.key, "effect": t.effect, "value": t.value or ""} for t in (n.spec.taints or [])],
                capacity=n.status.capacity or {},
                allocatable=n.status.allocatable or {},
                conditions=conds,
                addresses=[{"type": a.type, "address": a.address} for a in (n.status.addresses or [])],
                kubelet_version=n.status.node_info.kubelet_version if n.status.node_info else None,
                os_image=n.status.node_info.os_image if n.status.node_info else None,
                container_runtime=n.status.node_info.container_runtime_version if n.status.node_info else None,
                architecture=n.status.node_info.architecture if n.status.node_info else None,
                age=_age(n.metadata.creation_timestamp),
                pod_count=len(pods.items),
            )
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def cordon_node(self, record: ClusterRecord, name: str, cordon: bool) -> ActionResponse:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            body = {"spec": {"unschedulable": cordon}}
            api.patch_node(name, body)
            action = "cordoned" if cordon else "uncordoned"
            return ActionResponse(success=True, message=f"Node '{name}' {action}")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── Pods ───────────────────────────────────────────────────────────────────

    async def list_pods(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[PodResponse]:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            if namespace:
                items = api.list_namespaced_pod(namespace).items
            else:
                items = api.list_pod_for_all_namespaces().items

            result = []
            for p in items:
                cs_list = []
                for cs in (p.status.container_statuses or []):
                    state = "unknown"
                    if cs.state:
                        if cs.state.running:
                            state = "running"
                        elif cs.state.waiting:
                            state = f"waiting:{cs.state.waiting.reason}"
                        elif cs.state.terminated:
                            state = f"terminated:{cs.state.terminated.reason}"
                    cs_list.append(ContainerStatus(
                        name=cs.name, ready=cs.ready,
                        restart_count=cs.restart_count or 0,
                        state=state, image=cs.image or "",
                    ))
                images = [c.image for c in (p.spec.containers or [])]
                result.append(PodResponse(
                    name=p.metadata.name,
                    namespace=p.metadata.namespace,
                    node_name=p.spec.node_name,
                    status=_pod_real_status(p),
                    phase=p.status.phase or "Unknown",
                    ready=_pod_ready(p),
                    restart_count=_pod_restart_count(p),
                    containers=cs_list,
                    labels=p.metadata.labels or {},
                    ip=p.status.pod_ip,
                    host_ip=p.status.host_ip,
                    age=_age(p.metadata.creation_timestamp),
                    image=images[0] if images else None,
                ))
            return result
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def get_pod(self, record: ClusterRecord, namespace: str, name: str) -> PodResponse:
        pods = await self.list_pods(record, namespace)
        for p in pods:
            if p.name == name:
                return p
        raise KeyError(f"Pod '{name}' not found in namespace '{namespace}'")

    async def delete_pod(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            api.delete_namespaced_pod(name, namespace)
            return ActionResponse(success=True, message=f"Pod '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def describe_pod(self, record: ClusterRecord, namespace: str, name: str) -> dict:
        """Return structured pod describe info (mirrors kubectl describe pod)."""
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            p = api.read_namespaced_pod(name, namespace)

            # Conditions
            conditions = [
                {"type": c.type, "status": c.status, "reason": c.reason or "", "message": c.message or ""}
                for c in (p.status.conditions or [])
            ]

            # Containers
            containers = []
            cs_map = {cs.name: cs for cs in (p.status.container_statuses or [])}
            for c in (p.spec.containers or []):
                cs = cs_map.get(c.name)
                state_str = "unknown"
                state_detail = {}
                if cs and cs.state:
                    if cs.state.running:
                        state_str = "Running"
                        state_detail = {"started_at": str(cs.state.running.started_at or "")}
                    elif cs.state.waiting:
                        state_str = cs.state.waiting.reason or "Waiting"
                        state_detail = {"message": cs.state.waiting.message or ""}
                    elif cs.state.terminated:
                        state_str = cs.state.terminated.reason or "Terminated"
                        state_detail = {
                            "exit_code": cs.state.terminated.exit_code,
                            "message": cs.state.terminated.message or "",
                        }
                containers.append({
                    "name": c.name,
                    "image": c.image,
                    "ready": cs.ready if cs else False,
                    "restart_count": cs.restart_count if cs else 0,
                    "state": state_str,
                    "state_detail": state_detail,
                    "resources": {
                        "requests": {k: v for k, v in (c.resources.requests or {}).items()} if c.resources else {},
                        "limits":   {k: v for k, v in (c.resources.limits   or {}).items()} if c.resources else {},
                    },
                    "ports": [{"port": port.container_port, "protocol": port.protocol} for port in (c.ports or [])],
                    "env": [{"name": e.name, "value": e.value or ""} for e in (c.env or []) if e.value],
                })

            # Events (last 10)
            events_raw = api.list_namespaced_event(
                namespace,
                field_selector=f"involvedObject.name={name},involvedObject.kind=Pod",
            )
            events = [
                {
                    "type": ev.type,
                    "reason": ev.reason,
                    "message": ev.message,
                    "count": ev.count,
                    "last_time": str(ev.last_timestamp or ev.event_time or ""),
                }
                for ev in sorted(
                    events_raw.items,
                    key=lambda e: (e.last_timestamp or e.event_time or ""),
                    reverse=True,
                )[:15]
            ]

            return {
                "name": p.metadata.name,
                "namespace": p.metadata.namespace,
                "node": p.spec.node_name,
                "status": _pod_real_status(p),
                "phase": p.status.phase,
                "ip": p.status.pod_ip,
                "host_ip": p.status.host_ip,
                "created_at": str(p.metadata.creation_timestamp or ""),
                "age": _age(p.metadata.creation_timestamp),
                "labels": dict(p.metadata.labels or {}),
                "annotations": {k: v for k, v in (p.metadata.annotations or {}).items() if not k.startswith("kubectl.kubernetes.io")},
                "conditions": conditions,
                "containers": containers,
                "events": events,
            }
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def get_pod_logs(
        self,
        record: ClusterRecord,
        namespace: str,
        name: str,
        container: Optional[str] = None,
        tail_lines: int = 100,
        since_seconds: Optional[int] = None,
        timestamps: bool = True,
    ) -> str:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            kwargs: Dict[str, Any] = {
                "tail_lines": tail_lines,
                "timestamps": timestamps,
            }
            if container:
                kwargs["container"] = container
            if since_seconds:
                kwargs["since_seconds"] = since_seconds
            return api.read_namespaced_pod_log(name, namespace, **kwargs)
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── Deployments ────────────────────────────────────────────────────────────

    async def list_deployments(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[DeploymentResponse]:
        def _fn(ac):
            api = kc.AppsV1Api(ac)
            if namespace:
                items = api.list_namespaced_deployment(namespace).items
            else:
                items = api.list_deployment_for_all_namespaces().items

            return [
                DeploymentResponse(
                    name=d.metadata.name,
                    namespace=d.metadata.namespace,
                    replicas=d.spec.replicas or 0,
                    ready_replicas=d.status.ready_replicas or 0,
                    available_replicas=d.status.available_replicas or 0,
                    updated_replicas=d.status.updated_replicas or 0,
                    strategy=d.spec.strategy.type if d.spec.strategy else "RollingUpdate",
                    labels=d.metadata.labels or {},
                    selector=d.spec.selector.match_labels or {},
                    images=_extract_images(d.spec.template),
                    age=_age(d.metadata.creation_timestamp),
                    conditions=[
                        {"type": c.type, "status": c.status, "reason": c.reason, "message": c.message}
                        for c in (d.status.conditions or [])
                    ],
                )
                for d in items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def create_deployment(self, record: ClusterRecord, req: DeploymentCreateRequest) -> ActionResponse:
        def _fn(ac):
            api = kc.AppsV1Api(ac)
            env_vars = [kc.V1EnvVar(name=k, value=v) for k, v in req.env.items()]
            container = kc.V1Container(
                name=req.name,
                image=req.image,
                env=env_vars,
                command=req.command,
                ports=[kc.V1ContainerPort(container_port=req.port)] if req.port else None,
                resources=kc.V1ResourceRequirements(
                    requests={"cpu": req.cpu_request, "memory": req.memory_request},
                    limits={"cpu": req.cpu_limit, "memory": req.memory_limit},
                ),
            )
            labels = req.labels or {"app": req.name}
            deployment = kc.V1Deployment(
                metadata=kc.V1ObjectMeta(name=req.name, namespace=req.namespace, labels=labels),
                spec=kc.V1DeploymentSpec(
                    replicas=req.replicas,
                    selector=kc.V1LabelSelector(match_labels={"app": req.name}),
                    template=kc.V1PodTemplateSpec(
                        metadata=kc.V1ObjectMeta(labels={"app": req.name}),
                        spec=kc.V1PodSpec(containers=[container]),
                    ),
                ),
            )
            api.create_namespaced_deployment(req.namespace, deployment)
            return ActionResponse(success=True, message=f"Deployment '{req.name}' created in '{req.namespace}'")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def scale_deployment(self, record: ClusterRecord, namespace: str, name: str, replicas: int) -> ActionResponse:
        def _fn(ac):
            api = kc.AppsV1Api(ac)
            try:
                body = {"spec": {"replicas": replicas}}
                api.patch_namespaced_deployment_scale(name, namespace, body)
                return ActionResponse(success=True, message=f"Deployment '{name}' scaled to {replicas}")
            except ApiException as e:
                if e.status == 404:
                    raise KeyError(f"Deployment '{namespace}/{name}' not found")
                raise
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def delete_deployment(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        def _fn(ac):
            api = kc.AppsV1Api(ac)
            api.delete_namespaced_deployment(name, namespace)
            return ActionResponse(success=True, message=f"Deployment '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def restart_deployment(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        """Trigger a rollout restart by patching pod template annotation."""
        from datetime import datetime, timezone
        def _fn(ac):
            api  = kc.AppsV1Api(ac)
            patch = {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "kubectl.kubernetes.io/restartedAt": datetime.now(tz=timezone.utc).isoformat()
                            }
                        }
                    }
                }
            }
            try:
                api.patch_namespaced_deployment(name, namespace, patch)
            except ApiException as e:
                if e.status == 404:
                    raise KeyError(f"Deployment '{namespace}/{name}' not found")
                raise
            return ActionResponse(success=True, message=f"Deployment '{name}' rollout restart triggered")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def delete_statefulset(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        def _fn(ac):
            api = kc.AppsV1Api(ac)
            api.delete_namespaced_stateful_set(name, namespace)
            return ActionResponse(success=True, message=f"StatefulSet '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def restart_statefulset(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        from datetime import datetime, timezone
        def _fn(ac):
            api   = kc.AppsV1Api(ac)
            patch = {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "kubectl.kubernetes.io/restartedAt": datetime.now(tz=timezone.utc).isoformat()
                            }
                        }
                    }
                }
            }
            api.patch_namespaced_stateful_set(name, namespace, patch)
            return ActionResponse(success=True, message=f"StatefulSet '{name}' rollout restart triggered")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def delete_daemonset(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        def _fn(ac):
            api = kc.AppsV1Api(ac)
            api.delete_namespaced_daemon_set(name, namespace)
            return ActionResponse(success=True, message=f"DaemonSet '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def delete_job(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        def _fn(ac):
            api = kc.BatchV1Api(ac)
            api.delete_namespaced_job(name, namespace, propagation_policy="Background")
            return ActionResponse(success=True, message=f"Job '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def get_resource_yaml(
        self, record: ClusterRecord, resource_type: str, namespace: str, name: str
    ) -> str:
        """Fetch a resource and return its YAML representation."""
        _type_map = {
            "services":     lambda api, apps, batch: api.read_namespaced_service(name, namespace),
            "configmaps":   lambda api, apps, batch: api.read_namespaced_config_map(name, namespace),
            "secrets":      lambda api, apps, batch: api.read_namespaced_secret(name, namespace),
            "pvcs":         lambda api, apps, batch: api.read_namespaced_persistent_volume_claim(name, namespace),
            "deployments":  lambda api, apps, batch: apps.read_namespaced_deployment(name, namespace),
            "statefulsets": lambda api, apps, batch: apps.read_namespaced_stateful_set(name, namespace),
            "daemonsets":   lambda api, apps, batch: apps.read_namespaced_daemon_set(name, namespace),
            "pods":         lambda api, apps, batch: api.read_namespaced_pod(name, namespace),
        }

        def _fn(ac):
            fn = _type_map.get(resource_type)
            if not fn:
                raise ValueError(f"Unsupported resource type: {resource_type}")
            obj = fn(kc.CoreV1Api(ac), kc.AppsV1Api(ac), kc.BatchV1Api(ac))
            sanitized = kc.ApiClient().sanitize_for_serialization(obj)
            # Strip noisy server-side fields
            meta = sanitized.get("metadata", {})
            for field in ("managedFields", "annotations"):
                meta.pop(field, None)
            return yaml.dump(sanitized, default_flow_style=False, allow_unicode=True)

        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def apply_yaml(self, record: ClusterRecord, req: YAMLApplyRequest) -> ActionResponse:
        """Apply a raw YAML manifest using dynamic client."""
        def _fn(ac):
            from kubernetes import dynamic
            from kubernetes.dynamic.exceptions import DynamicApiError
            dyn_client = dynamic.DynamicClient(ac)
            docs = list(yaml.safe_load_all(req.yaml_content))
            results = []
            for doc in docs:
                if not doc:
                    continue
                api_version = doc.get("apiVersion", "v1")
                kind = doc.get("kind", "")
                ns = (req.namespace or
                      doc.get("metadata", {}).get("namespace", "default"))
                try:
                    resource = dyn_client.resources.get(
                        api_version=api_version, kind=kind
                    )
                    name = doc["metadata"]["name"]
                    try:
                        resource.get(name=name, namespace=ns)
                        resource.patch(
                            body=doc, name=name, namespace=ns,
                            content_type="application/merge-patch+json",
                        )
                        results.append(f"{kind}/{name} patched")
                    except Exception:
                        resource.create(body=doc, namespace=ns)
                        results.append(f"{kind}/{name} created")
                except DynamicApiError as e:
                    results.append(f"Error applying {kind}: {e.summary()}")
            return ActionResponse(
                success=True,
                message="; ".join(results) or "No documents applied",
            )
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── StatefulSets ───────────────────────────────────────────────────────────

    async def list_statefulsets(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[StatefulSetResponse]:
        def _fn(ac):
            api = kc.AppsV1Api(ac)
            items = (api.list_namespaced_stateful_set(namespace) if namespace
                     else api.list_stateful_set_for_all_namespaces()).items
            return [
                StatefulSetResponse(
                    name=s.metadata.name,
                    namespace=s.metadata.namespace,
                    replicas=s.spec.replicas or 0,
                    ready_replicas=s.status.ready_replicas or 0,
                    service_name=s.spec.service_name or "",
                    images=_extract_images(s.spec.template),
                    labels=s.metadata.labels or {},
                    age=_age(s.metadata.creation_timestamp),
                )
                for s in items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── DaemonSets ─────────────────────────────────────────────────────────────

    async def list_daemonsets(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[DaemonSetResponse]:
        def _fn(ac):
            api = kc.AppsV1Api(ac)
            items = (api.list_namespaced_daemon_set(namespace) if namespace
                     else api.list_daemon_set_for_all_namespaces()).items
            return [
                DaemonSetResponse(
                    name=d.metadata.name,
                    namespace=d.metadata.namespace,
                    desired=d.status.desired_number_scheduled or 0,
                    current=d.status.current_number_scheduled or 0,
                    ready=d.status.number_ready or 0,
                    available=d.status.number_available or 0,
                    images=_extract_images(d.spec.template),
                    labels=d.metadata.labels or {},
                    age=_age(d.metadata.creation_timestamp),
                )
                for d in items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── Jobs & CronJobs ────────────────────────────────────────────────────────

    async def list_jobs(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[JobResponse]:
        def _fn(ac):
            api = kc.BatchV1Api(ac)
            items = (api.list_namespaced_job(namespace) if namespace
                     else api.list_job_for_all_namespaces()).items
            result = []
            for j in items:
                conds = j.status.conditions or []
                if any(c.type == "Complete" and c.status == "True" for c in conds):
                    status = "Complete"
                elif any(c.type == "Failed" and c.status == "True" for c in conds):
                    status = "Failed"
                elif (j.status.active or 0) > 0:
                    status = "Running"
                else:
                    status = "Pending"
                result.append(JobResponse(
                    name=j.metadata.name,
                    namespace=j.metadata.namespace,
                    completions=j.spec.completions,
                    succeeded=j.status.succeeded or 0,
                    failed=j.status.failed or 0,
                    active=j.status.active or 0,
                    status=status,
                    images=_extract_images(j.spec.template),
                    age=_age(j.metadata.creation_timestamp),
                    start_time=j.status.start_time,
                    completion_time=j.status.completion_time,
                ))
            return result
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def list_cronjobs(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[CronJobResponse]:
        def _fn(ac):
            api = kc.BatchV1Api(ac)
            items = (api.list_namespaced_cron_job(namespace) if namespace
                     else api.list_cron_job_for_all_namespaces()).items
            return [
                CronJobResponse(
                    name=c.metadata.name,
                    namespace=c.metadata.namespace,
                    schedule=c.spec.schedule,
                    suspend=c.spec.suspend or False,
                    active_jobs=len(c.status.active or []),
                    last_schedule_time=c.status.last_schedule_time,
                    images=_extract_images(c.spec.job_template.spec.template),
                    age=_age(c.metadata.creation_timestamp),
                )
                for c in items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── Services ───────────────────────────────────────────────────────────────

    async def list_services(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[ServiceResponse]:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            items = (api.list_namespaced_service(namespace) if namespace
                     else api.list_service_for_all_namespaces()).items
            result = []
            for s in items:
                ports = [
                    ServicePort(
                        name=p.name, protocol=p.protocol, port=p.port,
                        target_port=p.target_port, node_port=p.node_port,
                    )
                    for p in (s.spec.ports or [])
                ]
                lb_ip = None
                if s.status.load_balancer and s.status.load_balancer.ingress:
                    lb_ip = s.status.load_balancer.ingress[0].ip or s.status.load_balancer.ingress[0].hostname
                spec_ext_ips = s.spec.external_i_ps or []
                # Resolve the "canonical" external IP shown in the UI
                # Priority: LB ingress IP > spec.externalIPs[0]
                resolved_ext = lb_ip or (spec_ext_ips[0] if spec_ext_ips else None)
                result.append(ServiceResponse(
                    name=s.metadata.name,
                    namespace=s.metadata.namespace,
                    type=s.spec.type or "ClusterIP",
                    cluster_ip=s.spec.cluster_ip,
                    external_ips=spec_ext_ips,
                    load_balancer_ip=lb_ip,
                    external_ip=resolved_ext,
                    ports=ports,
                    selector=s.spec.selector or {},
                    labels=s.metadata.labels or {},
                    age=_age(s.metadata.creation_timestamp),
                ))
            return result
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── ConfigMaps ─────────────────────────────────────────────────────────────

    async def list_configmaps(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[ConfigMapResponse]:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            items = (api.list_namespaced_config_map(namespace) if namespace
                     else api.list_config_map_for_all_namespaces()).items
            return [
                ConfigMapResponse(
                    name=cm.metadata.name,
                    namespace=cm.metadata.namespace,
                    data=cm.data or {},
                    binary_data={},
                    labels=cm.metadata.labels or {},
                    age=_age(cm.metadata.creation_timestamp),
                    key_count=len(cm.data or {}),
                )
                for cm in items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def create_configmap(self, record: ClusterRecord, req: ConfigMapCreateRequest) -> ActionResponse:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            body = kc.V1ConfigMap(
                metadata=kc.V1ObjectMeta(name=req.name, namespace=req.namespace, labels=req.labels),
                data=req.data,
            )
            api.create_namespaced_config_map(req.namespace, body)
            return ActionResponse(success=True, message=f"ConfigMap '{req.name}' created")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def delete_configmap(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        def _fn(ac):
            kc.CoreV1Api(ac).delete_namespaced_config_map(name, namespace)
            return ActionResponse(success=True, message=f"ConfigMap '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── Secrets ────────────────────────────────────────────────────────────────

    async def list_secrets(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[SecretResponse]:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            items = (api.list_namespaced_secret(namespace) if namespace
                     else api.list_secret_for_all_namespaces()).items
            return [
                SecretResponse(
                    name=s.metadata.name,
                    namespace=s.metadata.namespace,
                    type=s.type or "Opaque",
                    labels=s.metadata.labels or {},
                    age=_age(s.metadata.creation_timestamp),
                    key_count=len(s.data or {}),
                )
                for s in items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def create_secret(self, record: ClusterRecord, req: SecretCreateRequest) -> ActionResponse:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            body = kc.V1Secret(
                metadata=kc.V1ObjectMeta(name=req.name, namespace=req.namespace, labels=req.labels),
                type=req.type,
                string_data=req.string_data,
            )
            api.create_namespaced_secret(req.namespace, body)
            return ActionResponse(success=True, message=f"Secret '{req.name}' created")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def delete_secret(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        def _fn(ac):
            kc.CoreV1Api(ac).delete_namespaced_secret(name, namespace)
            return ActionResponse(success=True, message=f"Secret '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── PVCs ───────────────────────────────────────────────────────────────────

    async def list_pvcs(self, record: ClusterRecord, namespace: Optional[str] = None) -> List[PVCResponse]:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            items = (api.list_namespaced_persistent_volume_claim(namespace) if namespace
                     else api.list_persistent_volume_claim_for_all_namespaces()).items
            return [
                PVCResponse(
                    name=p.metadata.name,
                    namespace=p.metadata.namespace,
                    status=p.status.phase or "Pending",
                    volume_name=p.spec.volume_name,
                    capacity=p.status.capacity.get("storage") if p.status.capacity else None,
                    access_modes=p.spec.access_modes or [],
                    storage_class=p.spec.storage_class_name,
                    labels=p.metadata.labels or {},
                    age=_age(p.metadata.creation_timestamp),
                )
                for p in items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def create_pvc(self, record: ClusterRecord, req: PVCCreateRequest) -> ActionResponse:
        def _fn(ac):
            api = kc.CoreV1Api(ac)
            body = kc.V1PersistentVolumeClaim(
                metadata=kc.V1ObjectMeta(name=req.name, namespace=req.namespace, labels=req.labels),
                spec=kc.V1PersistentVolumeClaimSpec(
                    access_modes=req.access_modes,
                    storage_class_name=req.storage_class,
                    resources=kc.V1VolumeResourceRequirements(
                        requests={"storage": req.storage}
                    ),
                ),
            )
            api.create_namespaced_persistent_volume_claim(req.namespace, body)
            return ActionResponse(success=True, message=f"PVC '{req.name}' created")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    async def delete_pvc(self, record: ClusterRecord, namespace: str, name: str) -> ActionResponse:
        def _fn(ac):
            kc.CoreV1Api(ac).delete_namespaced_persistent_volume_claim(name, namespace)
            return ActionResponse(success=True, message=f"PVC '{name}' deleted")
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── StorageClasses ─────────────────────────────────────────────────────────

    async def list_storage_classes(self, record: ClusterRecord) -> List[StorageClassResponse]:
        def _fn(ac):
            api = kc.StorageV1Api(ac)
            items = api.list_storage_class().items
            return [
                StorageClassResponse(
                    name=sc.metadata.name,
                    provisioner=sc.provisioner,
                    reclaim_policy=sc.reclaim_policy or "Delete",
                    volume_binding_mode=sc.volume_binding_mode or "Immediate",
                    allow_volume_expansion=sc.allow_volume_expansion or False,
                    is_default=(
                        (sc.metadata.annotations or {}).get(
                            "storageclass.kubernetes.io/is-default-class", "false"
                        ) == "true"
                    ),
                    parameters=sc.parameters or {},
                    age=_age(sc.metadata.creation_timestamp),
                )
                for sc in items
            ]
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))

    # ── Cluster version ────────────────────────────────────────────────────────

    async def get_version(self, record: ClusterRecord) -> Dict[str, str]:
        def _fn(ac):
            v = kc.VersionApi(ac).get_code()
            return {
                "git_version": v.git_version,
                "major": v.major,
                "minor": v.minor,
                "platform": v.platform,
                "build_date": v.build_date,
            }
        return await self._run(record, lambda ac, *a, **kw: _fn(ac))


# ── Module-level singleton ─────────────────────────────────────────────────────

k8s_service = KubernetesService()
