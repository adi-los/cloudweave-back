import asyncio
from services import vpp_service as svc

def check_db():
    print(svc.list_external_gateways())

check_db()
