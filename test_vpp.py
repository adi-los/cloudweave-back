import asyncio
from core.config import settings
from services.database import init_db
from services import vpp_service as svc

async def main():
    await init_db(settings.DATABASE_URL)
    nodes = svc.list_vpp_nodes()
    node = nodes[0]
    out, err, rc = await svc.vppctl(node["host"], node["password"], node["vpp_container"], "help delete")
    print("HELP DELETE:", out)
    out, err, rc = await svc.vppctl(node["host"], node["password"], node["vpp_container"], "delete tap tap1")
    print("DELETE TAP TAP1:", out, err)

asyncio.run(main())
