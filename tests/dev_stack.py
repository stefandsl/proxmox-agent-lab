#!/usr/bin/env python3
"""Run the lab console against the fake upstream for local UI work.

Usage: dev_stack.py [port]    console on http://127.0.0.1:<port>/ (default 18080)

Development seed only. These values exist nowhere else:
  user "operator", initial password "dev-initial-password-1"
"""

import asyncio
import json
import os
import shutil
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for extra in (os.path.join(REPO, "tmp", "pydeps"), os.path.join(REPO, "guest", "gateway"), os.path.join(REPO, "tests")):
    sys.path.insert(0, extra)

from aiohttp import web  # noqa: E402

import fake_screenbox  # noqa: E402
from palgw.app import Config, create_app  # noqa: E402
from palgw.store import Store  # noqa: E402

DEV_USER = "operator"
DEV_INITIAL_PASSWORD = "dev-initial-password-1"
TOKEN = "dev-fake-admin-token"


async def main(port):
    data = os.path.join(REPO, "tmp", "dev-stack")
    shutil.rmtree(data, ignore_errors=True)
    os.makedirs(os.path.join(data, "screenbox"))
    with open(os.path.join(data, "inventory.json"), "w") as fh:
        json.dump({"deployment": "lab", "node": "pve-lab-01", "vms": [
            {"vmid": 9100, "name": "pal-app", "role": "app", "ip": "10.77.0.10", "resource_type": "proxmox-vm"},
            {"vmid": 9190, "name": "pal-diag", "role": "diagnostic", "ip": "10.77.0.90", "resource_type": "proxmox-vm"}]}, fh)
    Store(os.path.join(data, "pal", "gateway.db")).set_password(DEV_USER, DEV_INITIAL_PASSWORD, must_change=True)
    fake_app = fake_screenbox.create_app(TOKEN, 3)
    fake_app["fake"].create_delay = 2.5
    upstream = "http://127.0.0.1:%d" % (port + 1)
    gateway = create_app(Config({"PAL_DATA": os.path.join(data, "pal"), "PAL_UPSTREAM_API": upstream, "PAL_UPSTREAM_DASH": upstream,
                                 "SCREENBOX_API_TOKEN": TOKEN, "PAL_INVENTORY": os.path.join(data, "inventory.json"),
                                 "PAL_UPSTREAM_DATA": os.path.join(data, "screenbox"), "PAL_RELEASE": "dev (backend finto)"}))
    for app, listen in ((fake_app, port + 1), (gateway, port)):
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", listen).start()
    print("console: http://127.0.0.1:%d/   (fake upstream on %d)" % (port, port + 1), flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 18080))
