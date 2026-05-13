"""
/api/scenarios — one-shot cluster connectivity test (no persistence).

Users POST their credentials, get back a full verification report.
Useful for validating a kubeconfig before formally registering a cluster.
"""
from __future__ import annotations

import time
import uuid
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from models.cluster import (
    AccessMethod,
    ClusterRecord,
    ScenarioRequest,
    ScenarioResult,
)
from services.cluster_access import probe_cluster

router = APIRouter(prefix="/scenarios", tags=["Scenarios / Test"])


@router.post(
    "/test",
    response_model=ScenarioResult,
    summary="Test cluster connectivity without saving",
    description="""
Perform a full connectivity verification for any access method.

**What it checks:**
- Can we reach the Kubernetes API server?
- What is the cluster version?
- List namespaces, nodes, and count pods
- Return full results in JSON

**No cluster is saved** — this is a one-shot diagnostic endpoint.
""",
)
async def run_scenario(req: ScenarioRequest) -> ScenarioResult:
    # Build a temporary ClusterRecord (never persisted)
    tmp_record = ClusterRecord(
        id=str(uuid.uuid4()),
        name="_scenario_test_",
        access_method=req.access_method,
        kubeconfig_path=req.kubeconfig_path,
        kubeconfig_content=req.kubeconfig_content,
        api_server=req.api_server,
        sa_token=req.sa_token,
        ca_cert=req.ca_cert,
        ssh_proxy=req.ssh_proxy,
    )

    t0 = time.monotonic()
    try:
        info = await probe_cluster(tmp_record)
        elapsed = (time.monotonic() - t0) * 1000
        return ScenarioResult(
            success=True,
            access_method=req.access_method,
            k8s_version=info.get("version"),
            cluster_info={
                "platform": info.get("platform"),
                "version": info.get("version"),
            },
            namespaces=info.get("namespaces", []),
            nodes=info.get("nodes", []),
            pod_count=info.get("pod_count", 0),
            duration_ms=round(elapsed, 2),
        )
    except Exception as exc:
        elapsed = (time.monotonic() - t0) * 1000
        return ScenarioResult(
            success=False,
            access_method=req.access_method,
            error=str(exc),
            duration_ms=round(elapsed, 2),
        )


class _KubeconfigBody(BaseModel):
    kubeconfig_content: str


@router.post(
    "/validate-kubeconfig",
    response_model=ScenarioResult,
    summary="Validate a kubeconfig YAML string",
)
async def validate_kubeconfig(body: _KubeconfigBody) -> ScenarioResult:
    """Quick shortcut — POST JSON body with kubeconfig_content field."""
    return await run_scenario(
        ScenarioRequest(
            access_method=AccessMethod.KUBECONFIG_CONTENT,
            kubeconfig_content=body.kubeconfig_content,
        )
    )


@router.post(
    "/validate-token",
    response_model=ScenarioResult,
    summary="Validate service account token + API server",
)
async def validate_token(
    api_server: str,
    token: str,
    ca_cert: Optional[str] = None,
) -> ScenarioResult:
    return await run_scenario(
        ScenarioRequest(
            access_method=AccessMethod.SERVICE_ACCOUNT,
            api_server=api_server,
            sa_token=token,
            ca_cert=ca_cert,
        )
    )


@router.post(
    "/validate-incluster",
    response_model=ScenarioResult,
    summary="Validate in-cluster service account (only works when running inside a Pod)",
)
async def validate_incluster() -> ScenarioResult:
    return await run_scenario(
        ScenarioRequest(access_method=AccessMethod.IN_CLUSTER)
    )
