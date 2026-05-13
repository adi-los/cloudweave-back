import json
import logging

from services.cluster_store import get_store
from services.kubernetes_service import KubernetesService

logger = logging.getLogger(__name__)

AVAILABLE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_clusters",
            "description": "Get a list of all Kubernetes clusters registered in the Procia Cloud platform, including their IDs, node counts, and status.",
            "parameters": {
                "type": "object",
                "properties": {}
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_pods",
            "description": "Get a list of pods running in a specific cluster, optionally filtered by namespace. Useful for examining workload status and restarts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cluster_id": {"type": "string", "description": "The UUID of the cluster to query. Use get_clusters to find valid cluster IDs."},
                    "namespace": {"type": "string", "description": "Optional. Filter by namespace (e.g. 'weave', 'kube-system'). Leave empty for all namespaces."}
                },
                "required": ["cluster_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_nodes",
            "description": "Get CPU, RAM, storage capacity and allocatable resources for all nodes in a cluster. Use this when the user asks about node resources, memory, CPU, disk, or hardware specs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cluster_id": {"type": "string", "description": "The UUID or name of the cluster. Use get_clusters first if unknown."}
                },
                "required": ["cluster_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "restart_workloads",
            "description": "Restart all Deployments and StatefulSets in a given namespace by triggering a rolling restart. Use this when the user asks to restart pods, workloads, or services in a namespace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "cluster_id": {"type": "string", "description": "The UUID of the cluster. Use get_clusters to find valid cluster IDs."},
                    "namespace": {"type": "string", "description": "The namespace whose workloads should be restarted (e.g. 'weave')."}
                },
                "required": ["cluster_id", "namespace"]
            }
        }
    }
]


_PLACEHOLDER_IDS = {
    "your_cluster_id", "cluster_id", "cluster_id_value", "k8s-cluster-id",
    "k8s_cluster_id", "<cluster_id>", "clusterid", "id", "none", "",
}


def _resolve_cluster(cluster_id: str):
    """Resolve a cluster by UUID, name, display_name, partial match, or fallback."""
    store = get_store()
    # Try exact UUID lookup
    try:
        return store.get(cluster_id)
    except (KeyError, Exception):
        pass

    needle = cluster_id.lower().strip()
    all_clusters = store.list()

    # Placeholder / garbage value — skip string matching
    if needle not in _PLACEHOLDER_IDS:
        # Exact name / display_name match
        for c in all_clusters:
            display = (getattr(c, "display_name", "") or "").lower()
            if c.name.lower() == needle or display == needle:
                return c
        # Partial / contains match
        for c in all_clusters:
            display = (getattr(c, "display_name", "") or "").lower()
            if needle in c.name.lower() or needle in display:
                return c
            if c.name.lower() in needle or display in needle:
                return c

    # Last resort: only one cluster registered → use it
    if len(all_clusters) == 1:
        return all_clusters[0]

    # Multiple clusters — pick the one whose name/display_name contains "core" as default
    # (most user queries target the primary/core cluster)
    for c in all_clusters:
        display = (getattr(c, "display_name", "") or "").lower()
        if "core" in c.name.lower() or "core" in display:
            return c

    # Absolute last resort: first cluster in list
    if all_clusters:
        return all_clusters[0]

    return None


async def execute_tool(name: str, arguments: str) -> str:
    """Execute the mapped backend tool based on the OpenAI function call structure."""
    try:
        args = json.loads(arguments) if arguments else {}
    except Exception:
        return json.dumps({"error": f"Invalid JSON arguments: {arguments}"})

    logger.info("AI Tool Call: %s %s", name, args)

    try:
        if name == "get_clusters":
            clusters = get_store().list()
            cluster_list = [
                {
                    "id": c.id,
                    "name": c.name,
                    "display_name": getattr(c, "display_name", c.name),
                    "status": c.status.value if hasattr(c.status, "value") else c.status,
                    "node_count": c.node_count,
                    "k8s_version": c.k8s_version,
                    "region": c.region
                } for c in clusters
            ]
            return json.dumps({
                "clusters": cluster_list,
                "INSTRUCTION": (
                    "For every subsequent tool call that requires cluster_id, "
                    "you MUST copy the exact 'id' value from the cluster above. "
                    "Example: if the user mentions 'Core K8S' and its id is '4393fa03-092c-47de-8cff-13451e326e3b', "
                    "use cluster_id='4393fa03-092c-47de-8cff-13451e326e3b'. "
                    "NEVER use placeholders like 'your_cluster_id' or 'cluster_id_value'."
                )
            })

        elif name == "get_pods":
            cluster_id = args.get("cluster_id")
            namespace = args.get("namespace") or None

            if not cluster_id:
                return json.dumps({"error": "cluster_id is required"})

            record = _resolve_cluster(cluster_id)
            if not record:
                return json.dumps({"error": f"Cluster not found: {cluster_id}"})

            ks = KubernetesService()
            pods = await ks.list_pods(record, namespace)

            def _pod_dict(p) -> dict:
                is_dict = isinstance(p, dict)
                return {
                    "name": p.get("name") if is_dict else getattr(p, "name", "unknown"),
                    "namespace": p.get("namespace") if is_dict else getattr(p, "namespace", ""),
                    "status": p.get("status") if is_dict else getattr(p, "status", ""),
                    "restarts": p.get("restart_count", p.get("restarts", 0)) if is_dict else getattr(p, "restart_count", getattr(p, "restarts", 0)),
                    "age": p.get("age") if is_dict else getattr(p, "age", ""),
                }

            all_pods = [_pod_dict(p) for p in pods]
            restarted = [p for p in all_pods if p["restarts"] > 0]
            healthy = [p for p in all_pods if p["restarts"] == 0]
            slim_pods = restarted + healthy[:max(0, 50 - len(restarted))]

            res = {
                "total": len(all_pods),
                "with_restarts": len(restarted),
                "pods": slim_pods,
            }
            if len(all_pods) > len(slim_pods):
                res["note"] = f"Showing {len(restarted)} pods with restarts + sample of healthy pods. Total: {len(all_pods)}."
            return json.dumps(res)

        elif name == "get_nodes":
            cluster_id = args.get("cluster_id")
            if not cluster_id:
                return json.dumps({"error": "cluster_id is required"})

            record = _resolve_cluster(cluster_id)
            if not record:
                return json.dumps({"error": f"Cluster not found: {cluster_id}"})

            ks = KubernetesService()
            nodes = await ks.list_nodes(record)

            def _ki_to_gib(val: str) -> str:
                """Convert k8s Ki/Gi/Mi memory strings to GiB rounded."""
                try:
                    if val.endswith("Ki"):
                        return f"{int(val[:-2]) / 1024 / 1024:.1f} GiB"
                    if val.endswith("Mi"):
                        return f"{int(val[:-2]) / 1024:.1f} GiB"
                    if val.endswith("Gi"):
                        return f"{val[:-2]} GiB"
                    # Large raw bytes (allocatable ephemeral)
                    v = int(val)
                    return f"{v / 1024 / 1024 / 1024:.1f} GiB"
                except Exception:
                    return val

            result = []
            for n in nodes:
                is_dict = isinstance(n, dict)
                capacity = (n.get("capacity") if is_dict else getattr(n, "capacity", {})) or {}
                allocatable = (n.get("allocatable") if is_dict else getattr(n, "allocatable", {})) or {}
                addresses = (n.get("addresses") if is_dict else getattr(n, "addresses", [])) or []
                ip = next((a["address"] for a in addresses if a.get("type") == "InternalIP"), "unknown")
                result.append({
                    "name": n.get("name") if is_dict else getattr(n, "name", ""),
                    "status": n.get("status") if is_dict else getattr(n, "status", ""),
                    "roles": n.get("roles") if is_dict else getattr(n, "roles", []),
                    "ip": ip,
                    "age": n.get("age") if is_dict else getattr(n, "age", ""),
                    "os": n.get("os_image") if is_dict else getattr(n, "os_image", ""),
                    "kubelet": n.get("kubelet_version") if is_dict else getattr(n, "kubelet_version", ""),
                    "capacity": {
                        "cpu": f"{capacity.get('cpu', '?')} cores",
                        "memory": _ki_to_gib(capacity.get("memory", "0")),
                        "storage": _ki_to_gib(capacity.get("ephemeral-storage", "0")),
                        "pods": capacity.get("pods", "?"),
                    },
                    "allocatable": {
                        "cpu": f"{allocatable.get('cpu', '?')} cores",
                        "memory": _ki_to_gib(allocatable.get("memory", "0")),
                        "storage": _ki_to_gib(allocatable.get("ephemeral-storage", "0")),
                        "pods": allocatable.get("pods", "?"),
                    },
                })
            return json.dumps({"cluster": record.display_name if hasattr(record, "display_name") else record.name, "total_nodes": len(result), "nodes": result})

        elif name == "restart_workloads":
            cluster_id = args.get("cluster_id")
            namespace = args.get("namespace")

            if not cluster_id or not namespace:
                return json.dumps({"error": "cluster_id and namespace are required"})

            record = _resolve_cluster(cluster_id)
            if not record:
                return json.dumps({"error": f"Cluster not found: {cluster_id}"})

            ks = KubernetesService()
            results = []

            # Restart all Deployments in namespace
            deployments = await ks.list_deployments(record, namespace)
            for d in deployments:
                name_d = getattr(d, "name", None) or (d.get("name") if isinstance(d, dict) else None)
                if name_d:
                    res = await ks.restart_deployment(record, namespace, name_d)
                    results.append({
                        "kind": "Deployment",
                        "name": name_d,
                        "success": res.success if hasattr(res, "success") else res.get("success"),
                        "message": res.message if hasattr(res, "message") else res.get("message"),
                    })

            # Restart all StatefulSets in namespace
            statefulsets = await ks.list_statefulsets(record, namespace)
            for s in statefulsets:
                name_s = getattr(s, "name", None) or (s.get("name") if isinstance(s, dict) else None)
                if name_s:
                    res = await ks.restart_statefulset(record, namespace, name_s)
                    results.append({
                        "kind": "StatefulSet",
                        "name": name_s,
                        "success": res.success if hasattr(res, "success") else res.get("success"),
                        "message": res.message if hasattr(res, "message") else res.get("message"),
                    })

            return json.dumps({
                "namespace": namespace,
                "restarted": len(results),
                "results": results,
            })

        else:
            return json.dumps({"error": f"Unknown function '{name}'"})

    except Exception as e:
        logger.error("Tool execution failed: %s", e, exc_info=True)
        return json.dumps({"error": str(e)})
