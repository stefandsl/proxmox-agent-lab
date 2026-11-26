"""The three parts of computers on demand together, each one real: installer, node controller, console.

- The config file that the installer writes on the simulated node loads in the real controller.
- The real console talks to the real controller, which talks to the fake Proxmox API over pinned TLS.
Evidence level: PASS (fixture). The Proxmox API itself is a fake (tests/fake_pve.py).
"""

import json
import os
import sys
import threading
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tests"))

import test_gateway as tg  # noqa: E402  (skips when aiohttp is missing)
from fake_pve import FakePveServer, FakePveState, cert_sha256  # noqa: E402
from pal.controller.server import create_server, load_config  # noqa: E402
from palgw.app import Config  # noqa: E402
from test_computers import ComputersLab  # noqa: E402


class InstallerWritesWhatTheControllerReads(unittest.TestCase):
    def test_config_written_by_the_installer_loads_in_the_controller(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        code, text = lab.install()
        self.assertEqual(code, 0, text)
        path = os.path.join(lab.sim.controller_etc_dir, "lab", "config.json")
        config = load_config(path)
        self.assertEqual(config["pool"], "pal-lab")
        self.assertEqual(config["vmid_range"], [9300, 9399])
        self.assertEqual(config["app_vm_ip"], "10.77.0.10")
        self.assertEqual([t["id"] for t in config["types"]], ["windows"])
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        with open(config["secret_file"], encoding="utf-8") as fh:
            secret = fh.read().strip()
        self.assertGreaterEqual(len(secret), 32)
        self.assertNotIn(secret, text, "the config names the secret file but does not hold the secret")


def _write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, 0o600)


class ChainStack(tg.Stack):
    """Console (real) -> controller (real) -> fake Proxmox API (HTTPS, pinned certificate)."""

    def config(self):
        if not hasattr(self, "ctl_server"):
            self._start_controller()
        upstream = "http://127.0.0.1:%d" % self.fake_port
        return Config({"PAL_DATA": os.path.join(self.dir, "pal"), "PAL_UPSTREAM_API": upstream, "PAL_UPSTREAM_DASH": upstream,
                       "SCREENBOX_API_TOKEN": tg.TOKEN, "PAL_INVENTORY": os.path.join(self.dir, "inventory.json"),
                       "PAL_UPSTREAM_DATA": os.path.join(self.dir, "screenbox"), "PAL_MAX_DESKTOPS": str(self.max),
                       "PAL_RELEASE": "test", "PAL_CONTROLLER_URL": "https://127.0.0.1:%d" % self.ctl_port,
                       "PAL_CONTROLLER_SECRET": self.secret, "PAL_CONTROLLER_TLS_SHA256": self.ctl_pin})

    def _start_controller(self):
        self.secret = "chain-secret-0123456789abcdef0123"
        self.pve = FakePveState(node="pve-lab-01", pool="pal-lab", token_id="pal-ctl-lab@pve!lab", token_secret="tok")
        self.pve.add_vm(9001, "tmpl-win11", template=1, cores=4, memory_mb=8192, disk_gb=80, net0="virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0")
        self.pve_server = FakePveServer(self.pve).start()
        etc = os.path.join(self.dir, "ctl")
        os.makedirs(etc)
        # The controller refuses files that others may read: on POSIX every secret here is 0600, as on the node
        # (review round 2, finding 10: with umask 022 the fixture failed before any check ran).
        with open(os.path.join(REPO, "tests", "data", "fake-pve-key.pem"), encoding="ascii") as fh:
            tls_key = fh.read()
        files = {"secret": self.secret + "\n", "token": "tok\n", "tls.key": tls_key}
        for name, text in files.items():
            _write_private(os.path.join(etc, name), text)
        config = {
            "deployment": "lab", "deployment_id": "dep-chain", "node": "pve-lab-01", "pool": "pal-lab", "bridge": "vmbr1",
            "storage": "local-lvm", "vmid_range": [9300, 9309],
            "quota": {"computers": 2, "cores": 8, "memory_mb": 16384, "disk_gb": 200}, "reserve_memory_mb": 1024,
            "types": [{"id": "windows", "label": "Windows 11", "os": "windows", "template_vmid": 9001, "cores": 4, "memory_mb": 8192, "disk_gb": 80}],
            "listen": {"host": "127.0.0.1", "port": 0}, "app_vm_ip": "127.0.0.1",
            "api": {"url": self.pve_server.url, "token_id": "pal-ctl-lab@pve!lab", "token_file": os.path.join(etc, "token"),
                    "tls_sha256": cert_sha256()},
            "secret_file": os.path.join(etc, "secret"), "version": "chain",
            # The controller serves HTTPS with the test-only pair; the console pins its certificate.
            "tls": {"cert": os.path.join(REPO, "tests", "data", "fake-pve-cert.pem"),
                    "key": os.path.join(etc, "tls.key")},
        }
        self.ctl_pin = getattr(self, "pin_override", None) or cert_sha256()
        path = os.path.join(etc, "config.json")
        _write_private(path, json.dumps(config))
        self.ctl_server = create_server(load_config(path), poll_interval=0.02)
        self.ctl_port = self.ctl_server.server_address[1]
        self.ctl_thread = threading.Thread(target=self.ctl_server.serve_forever, daemon=True)
        self.ctl_thread.start()

    def close(self):
        try:
            tg.Stack.close(self)
        finally:
            self.ctl_server.controller.wait_all_jobs(timeout=5.0)
            self.ctl_server.shutdown()
            self.ctl_thread.join(5)
            self.ctl_server.server_close()
            self.pve_server.close()


class ConsoleControllerProxmox(unittest.TestCase):
    def setUp(self):
        self.stack = ChainStack()
        self.addCleanup(self.stack.close)
        self.browser = self.stack.operator()

    def test_create_through_every_real_part(self):
        machines = self.browser.json("GET", "/lab/api/overview")[1]["computers"]
        self.assertTrue(machines["ok"], machines)
        self.assertEqual([(t["id"], t["available"]) for t in machines["catalog"]], [("windows", True)])
        status, job = self.browser.json("POST", "/lab/api/computers", {"id": "win-1", "type": "windows"})
        self.assertEqual(status, 202, job)
        done = self.browser.wait_job(job, seconds=60)
        self.assertEqual(done["state"], "done", done)
        self.assertTrue(done["result"]["agent_key"].startswith("pal_"))
        vm = self.stack.pve.vms[done["result"]["vmid"]]
        self.assertEqual(vm["pool"], "pal-lab")
        self.assertIn("bridge=vmbr1", vm["config"]["net0"], "the clone was moved off the template's bridge")
        self.assertIn("pal-computer win-1", vm["config"]["description"])
        items = self.browser.json("GET", "/lab/api/overview")[1]["computers"]["items"]
        self.assertEqual([(c["id"], c["state"]) for c in items], [("win-1", "running")])
        self.assertEqual(self.browser.json("POST", "/lab/api/computers/win-1/stop", {})[0], 200)
        status, job = self.browser.json("POST", "/lab/api/computers/win-1/destroy", {"confirm": "win-1"})
        self.assertEqual(self.browser.wait_job(job, seconds=60)["state"], "done")
        self.assertNotIn(done["result"]["vmid"], self.stack.pve.vms)

    def test_a_controller_with_another_certificate_is_refused(self):
        self.stack.stop_gateway()
        self.stack.ctl_pin = "0" * 64
        self.stack.start_gateway()
        self.browser.base = self.stack.base
        machines = self.browser.json("GET", "/lab/api/overview")[1]["computers"]
        self.assertFalse(machines["ok"], machines)
        self.assertEqual(self.stack.pve.cloned_vmids, [])

    def test_equal_requests_in_the_same_second_are_not_replays(self):
        for _ in range(4):
            machines = self.browser.json("GET", "/lab/api/overview")[1]["computers"]
            self.assertTrue(machines["ok"], machines)

    def test_screen_relay_reaches_proxmox(self):
        import aiohttp
        status, job = self.browser.json("POST", "/lab/api/computers", {"id": "win-1", "type": "windows"})
        self.assertEqual(self.browser.wait_job(job, seconds=60)["state"], "done")
        status, grant = self.browser.json("POST", "/lab/api/computers/win-1/vnc", {})
        self.assertEqual(status, 200, grant)
        cookie = "; ".join("%s=%s" % kv for kv in self.browser.cookies.items())

        async def talk():
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(self.stack.base.replace("http", "ws", 1) + grant["socket"], protocols=("binary",),
                                           headers={"Cookie": cookie, "Origin": self.stack.base}) as ws:
                    await ws.send_bytes(b"hello proxmox")
                    msg = await ws.receive(timeout=10)
                    return msg.data
        self.assertEqual(self.stack._run(talk()), b"hello proxmox", "fake Proxmox echoes the bytes back through both relays")


if __name__ == "__main__":
    unittest.main()
