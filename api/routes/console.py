"""
Proxmox console WebSocket endpoints.

Node shell  → SSH to Proxmox node via paramiko, bridged over WebSocket.
VM console  → Proxmox termproxy ticket, bridged from backend WebSocket relay.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Optional

import paramiko
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException, Query
from psycopg2.extras import RealDictCursor

from services.database import get_conn
from services.proxmox_store import get as dc_get, get_password
from services.proxmox_client import create_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/console", tags=["Console"])


# ── Helpers ────────────────────────────────────────────────────────────────────

def _get_node_ip(dc_id: str, node_name: str) -> Optional[str]:
    with get_conn() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT ip_address FROM infra.nodes WHERE datacenter_id = %s AND node_name = %s",
                (dc_id, node_name),
            )
            row = cur.fetchone()
    return row["ip_address"] if row else None


# ── Node SSH terminal ──────────────────────────────────────────────────────────

@router.websocket("/node/{dc_id}/{node_name}")
async def node_shell(
    websocket: WebSocket,
    dc_id: str,
    node_name: str,
    cols: int = Query(220),
    rows: int = Query(50),
):
    """
    WebSocket SSH shell for a Proxmox node.
    Protocol: plain text frames — client sends keystrokes, server sends output.
    """
    await websocket.accept()

    async def _send(text: str) -> None:
        try:
            await websocket.send_text(text)
        except Exception:
            pass

    try:
        dc = dc_get(dc_id)
        password = get_password(dc_id)

        # Prefer the node's dedicated IP; fall back to the datacenter host
        node_ip = _get_node_ip(dc_id, node_name) or dc.host

        await _send(f"\r\n\033[32mConnecting to {node_name} ({node_ip})…\033[0m\r\n")

        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            None,
            lambda: ssh.connect(
                hostname=node_ip,
                port=22,
                username="root",
                password=password,
                timeout=10,
                allow_agent=False,
                look_for_keys=False,
            ),
        )

        channel = ssh.invoke_shell(term="xterm-256color", width=cols, height=rows)
        channel.settimeout(0.05)

        await _send(f"\r\n\033[32mConnected to {node_name}\033[0m\r\n")

        # ── Read SSH → WebSocket ─────────────────────────────────────────────
        async def _read_ssh():
            while True:
                try:
                    data = await loop.run_in_executor(None, channel.recv, 4096)
                    if not data:
                        await _send("\r\n\033[31m[Connection closed]\033[0m\r\n")
                        break
                    await websocket.send_bytes(data)
                except paramiko.ssh_exception.SSHException:
                    break
                except Exception:
                    await asyncio.sleep(0.05)

        # ── Write WebSocket → SSH ─────────────────────────────────────────────
        import json as _json

        async def _write_ws():
            while True:
                try:
                    msg = await websocket.receive()
                    data = msg.get("text") or msg.get("bytes")
                    if data is None:
                        continue
                    # Intercept resize control messages — never forward to SSH
                    if isinstance(data, str):
                        try:
                            parsed = _json.loads(data)
                            if parsed.get("type") == "resize":
                                w = max(1, int(parsed.get("cols", 80)))
                                h = max(1, int(parsed.get("rows", 24)))
                                channel.resize_pty(width=w, height=h)
                                continue
                        except (ValueError, TypeError, KeyError):
                            pass
                        channel.send(data)
                    else:
                        channel.send(data)
                except WebSocketDisconnect:
                    break
                except Exception:
                    break

        done, pending = await asyncio.wait(
            [asyncio.ensure_future(_read_ssh()), asyncio.ensure_future(_write_ws())],
            return_when=asyncio.FIRST_COMPLETED,
        )
        for t in pending:
            t.cancel()

    except WebSocketDisconnect:
        pass
    except KeyError:
        await _send(f"\r\n\033[31m[ERROR] Datacenter '{dc_id}' not found\033[0m\r\n")
    except paramiko.AuthenticationException:
        await _send("\r\n\033[31m[ERROR] SSH authentication failed (wrong password?)\033[0m\r\n")
    except Exception as exc:
        logger.error("Node shell error %s/%s: %s", dc_id, node_name, exc)
        await _send(f"\r\n\033[31m[ERROR] {exc}\033[0m\r\n")
    finally:
        try:
            await websocket.close()
        except Exception:
            pass
        try:
            ssh.close()
        except Exception:
            pass


# ── VM console via Proxmox termproxy ──────────────────────────────────────────

@router.get("/vm-ticket/{dc_id}/{node_name}/{vmid}")
async def get_vm_ticket(dc_id: str, node_name: str, vmid: int):
    """
    Request a Proxmox termproxy ticket for a VM.
    Returns: { ticket, port, host } — frontend connects WebSocket to /api/console/vm-ws/{...}
    """
    try:
        dc = dc_get(dc_id)
        password = get_password(dc_id)
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)
        result = await client.post(f"/nodes/{node_name}/qemu/{vmid}/termproxy")
        return {
            "ticket": result.get("ticket"),
            "port":   result.get("port"),
            "host":   dc.host,
            "dc_port": dc.port,
        }
    except KeyError:
        raise HTTPException(404, f"Datacenter '{dc_id}' not found")
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.websocket("/vm/{dc_id}/{node_name}/{vmid}")
async def vm_console(
    websocket: WebSocket,
    dc_id: str,
    node_name: str,
    vmid: int,
    cols: int = Query(220),
    rows: int = Query(50),
):
    """
    WebSocket terminal relay for a Proxmox VM.

    Strategy:
    1. Request a vncproxy ticket from Proxmox (goes through port 8006 — always reachable).
    2. Relay the Proxmox vncwebsocket through our backend (avoids firewall on random termproxy ports).
    3. The client side uses xterm.js to render the terminal stream.
    """
    await websocket.accept()
    import json as _json
    import ssl as _ssl
    import websockets as _ws

    async def _send(text: str) -> None:
        try:
            await websocket.send_text(text)
        except Exception:
            pass

    try:
        dc = dc_get(dc_id)
        password = get_password(dc_id)
        client = await create_client(dc.host, "root@pam", password, port=dc.port, verify_ssl=dc.verify_ssl)

        await _send(f"\r\n\033[36mRequesting VM {vmid} console ticket…\033[0m\r\n")

        # Use vncproxy with websocket=1 — returns ticket+port, accessed through port 8006
        result = await client.post(f"/nodes/{node_name}/qemu/{vmid}/vncproxy", websocket=1)
        ticket = result.get("ticket")
        port   = result.get("port")

        if not ticket or not port:
            await _send("\r\n\033[31m[ERROR] Proxmox did not return a VNC ticket\033[0m\r\n")
            return

        # Extract the PVEAuthCookie value from the client's auth headers
        cookie_header = client._headers.get("Cookie", "")
        pve_cookie = cookie_header.replace("PVEAuthCookie=", "").strip()

        ssl_ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = _ssl.CERT_NONE

        # vncwebsocket goes through port 8006 — no random port, always reachable
        pve_url = (
            f"wss://{dc.host}:{dc.port}/api2/json/nodes/{node_name}/qemu/{vmid}"
            f"/vncwebsocket?port={port}&vncticket={ticket}"
        )

        await _send(f"\r\n\033[36mConnecting to VM {vmid} via VNC relay…\033[0m\r\n")

        async with _ws.connect(
            pve_url,
            ssl=ssl_ctx,
            extra_headers={"Cookie": f"PVEAuthCookie={pve_cookie}"},
            max_size=None,
        ) as pve_ws:
            await _send(f"\r\n\033[32mConsole connected\033[0m\r\n")

            import json as _j

            async def _read_pve():
                async for data in pve_ws:
                    if isinstance(data, bytes):
                        await websocket.send_bytes(data)
                    else:
                        await websocket.send_text(data)

            async def _write_pve():
                while True:
                    msg = await websocket.receive()
                    data = msg.get("text") or msg.get("bytes")
                    if data is None:
                        continue
                    # Intercept resize control messages
                    if isinstance(data, str):
                        try:
                            parsed = _j.loads(data)
                            if parsed.get("type") == "resize":
                                await pve_ws.send(_j.dumps({
                                    "type": "resize",
                                    "cols": parsed.get("cols", 80),
                                    "rows": parsed.get("rows", 24),
                                }))
                                continue
                        except (ValueError, TypeError):
                            pass
                    await pve_ws.send(data)

            done, pending = await asyncio.wait(
                [asyncio.ensure_future(_read_pve()), asyncio.ensure_future(_write_pve())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()

    except WebSocketDisconnect:
        pass
    except KeyError:
        await _send(f"\r\n\033[31m[ERROR] Datacenter '{dc_id}' not found\033[0m\r\n")
    except Exception as exc:
        logger.error("VM console error %s/%s/%s: %s", dc_id, node_name, vmid, exc)
        await _send(f"\r\n\033[31m[ERROR] {exc}\033[0m\r\n")
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# ── Node info endpoint (for console page) ─────────────────────────────────────

@router.get("/node-info/{dc_id}/{node_name}")
async def node_info(dc_id: str, node_name: str):
    """Return node connection info for the console page."""
    try:
        dc = dc_get(dc_id)
        ip = _get_node_ip(dc_id, node_name) or dc.host
        return {"node_name": node_name, "ip": ip, "datacenter": dc.name}
    except KeyError:
        raise HTTPException(404, f"Datacenter '{dc_id}' not found")


# ── VM info endpoint ───────────────────────────────────────────────────────────

@router.get("/vm-info/{dc_id}/{vmid}")
async def vm_info(dc_id: str, vmid: int):
    """Return VM connection info for the console page."""
    try:
        dc = dc_get(dc_id)
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT name, node_name, status FROM infra.vms WHERE datacenter_id = %s AND vmid = %s",
                    (dc_id, vmid),
                )
                row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"VM {vmid} not found")
        return {
            "vmid": vmid,
            "name": row["name"],
            "node_name": row["node_name"],
            "status": row["status"],
            "datacenter": dc.name,
        }
    except KeyError:
        raise HTTPException(404, f"Datacenter '{dc_id}' not found")
