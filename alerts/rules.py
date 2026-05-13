"""
alerts/rules.py — Alert detection rules for Kubernetes cluster monitoring.

Each rule is a function that takes a kubernetes_client API objects and
returns a list of AlertFinding dicts.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


# ── AlertFinding ───────────────────────────────────────────────────────────────

@dataclass
class AlertFinding:
    alert_type: str        # e.g. "node_not_ready"
    severity: str          # critical | warning | info
    title: str
    namespace: str         # "" for cluster-scoped
    resource_name: str
    fields: List[tuple]    # [(label, value), ...] for Slack message
    extra: Dict[str, Any] = field(default_factory=dict)


# ── Rule 1: Node health ────────────────────────────────────────────────────────

def check_node_health(core_v1) -> List[AlertFinding]:
    findings = []
    try:
        nodes = core_v1.list_node().items
    except Exception as exc:
        logger.warning("check_node_health: %s", exc)
        return findings

    for node in nodes:
        name = node.metadata.name
        conditions = node.status.conditions or []

        for cond in conditions:
            if cond.type == "Ready" and cond.status != "True":
                findings.append(AlertFinding(
                    alert_type="node_not_ready",
                    severity="critical",
                    title="Node Not Ready",
                    namespace="",
                    resource_name=name,
                    fields=[
                        ("Node", name),
                        ("Reason", cond.reason or "Unknown"),
                        ("Message", (cond.message or "")[:120]),
                    ],
                ))
            elif cond.type == "MemoryPressure" and cond.status == "True":
                findings.append(AlertFinding(
                    alert_type="node_memory_pressure",
                    severity="warning",
                    title="Node Memory Pressure",
                    namespace="",
                    resource_name=name,
                    fields=[
                        ("Node", name),
                        ("Reason", cond.reason or "MemoryPressure"),
                    ],
                ))
            elif cond.type == "DiskPressure" and cond.status == "True":
                findings.append(AlertFinding(
                    alert_type="node_disk_pressure",
                    severity="warning",
                    title="Node Disk Pressure",
                    namespace="",
                    resource_name=name,
                    fields=[
                        ("Node", name),
                        ("Reason", cond.reason or "DiskPressure"),
                    ],
                ))

    return findings


# ── Rule 2: Pod crashes ────────────────────────────────────────────────────────

_CRASH_REASONS = {"CrashLoopBackOff", "OOMKilled", "Error", "Evicted"}

def check_pod_crashes(core_v1, namespace: str = "") -> List[AlertFinding]:
    findings = []
    try:
        if namespace:
            pods = core_v1.list_namespaced_pod(namespace).items
        else:
            pods = core_v1.list_pod_for_all_namespaces().items
    except Exception as exc:
        logger.warning("check_pod_crashes: %s", exc)
        return findings

    for pod in pods:
        pod_ns = pod.metadata.namespace
        pod_name = pod.metadata.name

        for cs in (pod.status.container_statuses or []):
            if cs.state and cs.state.waiting:
                reason = cs.state.waiting.reason or ""
                if reason in _CRASH_REASONS:
                    restarts = cs.restart_count or 0
                    findings.append(AlertFinding(
                        alert_type="pod_crash_loop",
                        severity="critical" if reason == "CrashLoopBackOff" else "warning",
                        title=f"Pod {reason}",
                        namespace=pod_ns,
                        resource_name=pod_name,
                        fields=[
                            ("Pod", pod_name),
                            ("Namespace", pod_ns),
                            ("Container", cs.name),
                            ("Reason", reason),
                            ("Restarts", str(restarts)),
                        ],
                    ))

    return findings


# ── Rule 3: Deployment failures ────────────────────────────────────────────────

def check_deployment_failures(apps_v1, namespace: str = "") -> List[AlertFinding]:
    findings = []
    try:
        if namespace:
            deployments = apps_v1.list_namespaced_deployment(namespace).items
        else:
            deployments = apps_v1.list_deployment_for_all_namespaces().items
    except Exception as exc:
        logger.warning("check_deployment_failures: %s", exc)
        return findings

    for dep in deployments:
        dep_ns = dep.metadata.namespace
        dep_name = dep.metadata.name
        spec_replicas = dep.spec.replicas or 0
        status = dep.status
        ready = status.ready_replicas or 0
        desired = status.replicas or 0

        if spec_replicas > 0 and ready == 0 and desired > 0:
            findings.append(AlertFinding(
                alert_type="deployment_unavailable",
                severity="critical",
                title="Deployment Unavailable",
                namespace=dep_ns,
                resource_name=dep_name,
                fields=[
                    ("Deployment", dep_name),
                    ("Namespace", dep_ns),
                    ("Ready / Desired", f"{ready} / {desired}"),
                ],
            ))
        elif spec_replicas > 0 and 0 < ready < desired:
            findings.append(AlertFinding(
                alert_type="deployment_degraded",
                severity="warning",
                title="Deployment Degraded",
                namespace=dep_ns,
                resource_name=dep_name,
                fields=[
                    ("Deployment", dep_name),
                    ("Namespace", dep_ns),
                    ("Ready / Desired", f"{ready} / {desired}"),
                ],
            ))

    return findings


# ── Rule 4: Image pull errors ──────────────────────────────────────────────────

_IMAGE_PULL_REASONS = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName"}

def check_image_pull_errors(core_v1, namespace: str = "") -> List[AlertFinding]:
    findings = []
    try:
        if namespace:
            pods = core_v1.list_namespaced_pod(namespace).items
        else:
            pods = core_v1.list_pod_for_all_namespaces().items
    except Exception as exc:
        logger.warning("check_image_pull_errors: %s", exc)
        return findings

    for pod in pods:
        pod_ns = pod.metadata.namespace
        pod_name = pod.metadata.name

        for cs in (pod.status.container_statuses or []) + (pod.status.init_container_statuses or []):
            if cs.state and cs.state.waiting:
                reason = cs.state.waiting.reason or ""
                if reason in _IMAGE_PULL_REASONS:
                    findings.append(AlertFinding(
                        alert_type="image_pull_error",
                        severity="warning",
                        title="Image Pull Error",
                        namespace=pod_ns,
                        resource_name=pod_name,
                        fields=[
                            ("Pod", pod_name),
                            ("Namespace", pod_ns),
                            ("Container", cs.name),
                            ("Image", cs.image or "unknown"),
                            ("Reason", reason),
                        ],
                    ))

    return findings


# ── Rule 5: PVC issues ─────────────────────────────────────────────────────────

def check_pvc_issues(core_v1, namespace: str = "") -> List[AlertFinding]:
    findings = []
    try:
        if namespace:
            pvcs = core_v1.list_namespaced_persistent_volume_claim(namespace).items
        else:
            pvcs = core_v1.list_persistent_volume_claim_for_all_namespaces().items
    except Exception as exc:
        logger.warning("check_pvc_issues: %s", exc)
        return findings

    for pvc in pvcs:
        pvc_ns = pvc.metadata.namespace
        pvc_name = pvc.metadata.name
        phase = pvc.status.phase or "Unknown"

        if phase == "Pending":
            findings.append(AlertFinding(
                alert_type="pvc_pending",
                severity="warning",
                title="PVC Stuck Pending",
                namespace=pvc_ns,
                resource_name=pvc_name,
                fields=[
                    ("PVC", pvc_name),
                    ("Namespace", pvc_ns),
                    ("Phase", phase),
                    ("Storage Class", pvc.spec.storage_class_name or "default"),
                ],
            ))
        elif phase == "Lost":
            findings.append(AlertFinding(
                alert_type="pvc_lost",
                severity="critical",
                title="PVC Lost",
                namespace=pvc_ns,
                resource_name=pvc_name,
                fields=[
                    ("PVC", pvc_name),
                    ("Namespace", pvc_ns),
                ],
            ))

    return findings


# ── Rule 6: High restart count ─────────────────────────────────────────────────

_HIGH_RESTART_THRESHOLD = 10

def check_high_restarts(core_v1, namespace: str = "") -> List[AlertFinding]:
    findings = []
    try:
        if namespace:
            pods = core_v1.list_namespaced_pod(namespace).items
        else:
            pods = core_v1.list_pod_for_all_namespaces().items
    except Exception as exc:
        logger.warning("check_high_restarts: %s", exc)
        return findings

    for pod in pods:
        pod_ns = pod.metadata.namespace
        pod_name = pod.metadata.name

        for cs in (pod.status.container_statuses or []):
            restarts = cs.restart_count or 0
            if restarts >= _HIGH_RESTART_THRESHOLD:
                findings.append(AlertFinding(
                    alert_type="high_restart_count",
                    severity="warning",
                    title="High Container Restart Count",
                    namespace=pod_ns,
                    resource_name=pod_name,
                    fields=[
                        ("Pod", pod_name),
                        ("Namespace", pod_ns),
                        ("Container", cs.name),
                        ("Restarts", str(restarts)),
                    ],
                ))

    return findings


# ── Rule 7: Critical Kubernetes events ────────────────────────────────────────

_WARNING_REASONS = {
    "BackOff", "Failed", "FailedMount", "FailedScheduling",
    "FailedCreate", "Evicted", "OOMKilling", "NodeNotReady",
}

def check_critical_events(core_v1, namespace: str = "") -> List[AlertFinding]:
    findings = []
    try:
        if namespace:
            events = core_v1.list_namespaced_event(namespace).items
        else:
            events = core_v1.list_event_for_all_namespaces().items
    except Exception as exc:
        logger.warning("check_critical_events: %s", exc)
        return findings

    for ev in events:
        if ev.type != "Warning":
            continue
        reason = ev.reason or ""
        if reason not in _WARNING_REASONS:
            continue

        ev_ns = ev.metadata.namespace or ""
        involved = ev.involved_object
        resource_name = involved.name if involved else "unknown"

        findings.append(AlertFinding(
            alert_type=f"k8s_event_{reason.lower()}",
            severity="warning",
            title=f"Kubernetes Warning: {reason}",
            namespace=ev_ns,
            resource_name=resource_name,
            fields=[
                ("Resource", f"{getattr(involved, 'kind', '')} / {resource_name}"),
                ("Namespace", ev_ns or "cluster"),
                ("Reason", reason),
                ("Message", (ev.message or "")[:150]),
                ("Count", str(ev.count or 1)),
            ],
        ))

    return findings
