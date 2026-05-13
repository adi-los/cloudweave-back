"""
/api/clusters/{cluster_id}/pods  — list, get, delete, logs, metrics, exec (WS)
"""
from __future__ import annotations

import asyncio
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse

from api.deps import get_cluster
from models.cluster import ClusterRecord
from models.resources import ActionResponse, PodMetrics, PodResponse
from services.cluster_access import get_api_client
from services.kubernetes_service import k8s_service
from services.metrics_service import metrics_service

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/clusters/{cluster_id}/pods",
    tags=["Pods"],
)


@router.get("", response_model=List[PodResponse], summary="List pods")
async def list_pods(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None, description="Filter by namespace"),
):
    return await k8s_service.list_pods(record, namespace)


@router.get("/metrics", response_model=List[PodMetrics], summary="Pod resource metrics")
async def pod_metrics(
    record: ClusterRecord = Depends(get_cluster),
    namespace: Optional[str] = Query(None),
):
    return await metrics_service.pod_metrics(record, namespace)


@router.get("/{namespace}/{name}", response_model=PodResponse, summary="Get pod detail")
async def get_pod(
    namespace: str,
    name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.get_pod(record, namespace, name)


@router.get("/{namespace}/{name}/describe", summary="Describe pod (structured)")
async def describe_pod(
    namespace: str,
    name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.describe_pod(record, namespace, name)


@router.delete("/{namespace}/{name}", response_model=ActionResponse, summary="Delete pod")
async def delete_pod(
    namespace: str,
    name: str,
    record: ClusterRecord = Depends(get_cluster),
):
    return await k8s_service.delete_pod(record, namespace, name)


@router.get(
    "/{namespace}/{name}/logs",
    response_class=PlainTextResponse,
    summary="Get pod logs (HTTP)",
)
async def pod_logs(
    namespace: str,
    name: str,
    record: ClusterRecord = Depends(get_cluster),
    container: Optional[str] = Query(None),
    tail_lines: int = Query(100, ge=1, le=10000),
    since_seconds: Optional[int] = Query(None),
    timestamps: bool = Query(True),
):
    return await k8s_service.get_pod_logs(
        record, namespace, name,
        container=container,
        tail_lines=tail_lines,
        since_seconds=since_seconds,
        timestamps=timestamps,
    )


# ── WebSocket: streaming logs ──────────────────────────────────────────────────

@router.websocket("/{namespace}/{name}/logs/stream")
async def pod_logs_stream(
    websocket: WebSocket,
    namespace: str,
    name: str,
    cluster_id: str,
    container: Optional[str] = Query(None),
    tail_lines: int = Query(50),
):
    """
    Stream pod logs over WebSocket.
    Connect with: ws://host/api/clusters/{id}/pods/{ns}/{name}/logs/stream
    """
    await websocket.accept()
    try:
        from services.cluster_store import get_store
        record = get_store().get(cluster_id)
        api_client = get_api_client(record)

        from kubernetes import client as kc
        core_api = kc.CoreV1Api(api_client)
        kwargs = {"follow": True, "tail_lines": tail_lines, "_preload_content": False}
        if container:
            kwargs["container"] = container

        loop = asyncio.get_event_loop()

        def _stream():
            return core_api.read_namespaced_pod_log(name, namespace, **kwargs)

        response = await loop.run_in_executor(None, _stream)

        # Read chunks from the response in a thread
        async def _read():
            while True:
                chunk = await loop.run_in_executor(None, response.read, 1024)
                if not chunk:
                    break
                await websocket.send_text(chunk.decode(errors="replace"))

        await _read()
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.exception("Log stream error: %s", exc)
        try:
            await websocket.send_text(f"\n[ERROR] {exc}\n")
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# ── WebSocket: exec terminal ───────────────────────────────────────────────────

@router.websocket("/{namespace}/{name}/exec")
async def pod_exec(
    websocket: WebSocket,
    namespace: str,
    name: str,
    cluster_id: str,
    container: Optional[str] = Query(None),
    command: str = Query("/bin/sh"),
):
    """
    Interactive exec shell over WebSocket.
    Frames: client sends stdin text, server sends stdout/stderr text.
    """
    await websocket.accept()
    try:
        from kubernetes import client as k8s_client
        from kubernetes.stream import stream as k8s_stream

        from services.cluster_store import get_store

        record = get_store().get(cluster_id)
        api_client = get_api_client(record)
        core_api = k8s_client.CoreV1Api(api_client)

        exec_kwargs = {
            "command": command.split(),
            "stdin": True, "stdout": True, "stderr": True,
            "tty": True, "_preload_content": False,
        }
        if container:
            exec_kwargs["container"] = container

        loop = asyncio.get_event_loop()
        ws_client = await loop.run_in_executor(
            None,
            lambda: k8s_stream(core_api.connect_get_namespaced_pod_exec,
                                name, namespace, **exec_kwargs),
        )

        async def _read_output():
            while ws_client.is_open():
                if ws_client.peek_stdout():
                    data = ws_client.read_stdout()
                    if data:
                        await websocket.send_text(data)
                if ws_client.peek_stderr():
                    data = ws_client.read_stderr()
                    if data:
                        await websocket.send_text(data)
                await asyncio.sleep(0.05)

        async def _write_input():
            while True:
                data = await websocket.receive_text()
                ws_client.write_stdin(data)

        await asyncio.gather(_read_output(), _write_input())

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.exception("Exec stream error: %s", exc)
        try:
            await websocket.send_text(f"\r\n[ERROR] {exc}\r\n")
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
