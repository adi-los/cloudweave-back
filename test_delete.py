import asyncio
from services import vpp_service as svc
from core.config import settings

async def main():
    nodes = svc.list_vpp_nodes()
    if not nodes:
        print("No nodes found.")
        return
    
    node = nodes[0]
    print(f"Testing cleanup on Node: {node['host']}")

    cmd_list = [
        "vppctl ip route del table 12 0.0.0.0/0 via 169.254.12.1 tap7",
        "vppctl set interface nat44 out tap7 del",
        "vppctl set interface state tap7 down",
        "vppctl delete tap tap7"
    ]

    for cmd in cmd_list:
        real_cmd = f"nerdctl exec {node['vpp_container']} {cmd}"
        out, err, rc = await svc.ssh_exec(node["host"], node["password"], real_cmd)
        print(f"CMD: {cmd}")
        print(f"RC: {rc}")
        if out: print(f"OUT: {out}")
        if err: print(f"ERR: {err}")
        print("-" * 40)

asyncio.run(main())
