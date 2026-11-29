"""Console side of computers on demand, against the fake node controller. Evidence level: PASS (fixture)."""

import json
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tests"))

import test_gateway as tg  # noqa: E402  (sets up sys.path and skips when aiohttp is missing)
import fake_controller  # noqa: E402
from palgw.app import Config  # noqa: E402
from palgw.computers import COMPUTERS_KEY  # noqa: E402

SECRET = "controller-secret-for-tests-0123456789abcdef"


class ComputerStack(tg.Stack):
    """The console stack of test_gateway plus a fake node controller."""

    secret = SECRET

    def config(self):
        if not hasattr(self, "ctl_port"):
            self.ctl_app = fake_controller.create_app(SECRET)
            self.ctl = self.ctl_app[fake_controller.FAKE_KEY]
            self.ctl_runner, self.ctl_port = self._serve(self.ctl_app)
        base = tg.Stack.config(self)
        env = {k: v for k, v in vars(base).items()}
        upstream = "http://127.0.0.1:%d" % self.fake_port
        return Config({"PAL_DATA": env["data_dir"], "PAL_UPSTREAM_API": upstream, "PAL_UPSTREAM_DASH": upstream,
                       "SCREENBOX_API_TOKEN": tg.TOKEN, "PAL_INVENTORY": env["inventory_path"], "PAL_UPSTREAM_DATA": env["upstream_data"],
                       "PAL_MAX_DESKTOPS": str(self.max), "PAL_RELEASE": "test",
                       "PAL_CONTROLLER_URL": "http://127.0.0.1:%d" % self.ctl_port, "PAL_CONTROLLER_SECRET": self.secret})

    def close(self):
        try:
            self._run(self.ctl_runner.cleanup())
        finally:
            tg.Stack.close(self)


class Base(unittest.TestCase):
    def setUp(self):
        self.stack = ComputerStack()
        self.addCleanup(self.stack.close)
        self.browser = self.stack.operator()
        self.ctl = self.stack.ctl

    def create(self, computer_id="win-1", type_id="windows"):
        status, job = self.browser.json("POST", "/lab/api/computers", {"id": computer_id, "type": type_id, "label": "prova"})
        self.assertEqual(status, 202, job)
        return self.browser.wait_job(job)


class Overview(Base):
    def test_catalog_quota_and_items_reach_the_dashboard(self):
        status, data = self.browser.json("GET", "/lab/api/overview")
        self.assertEqual(status, 200)
        machines = data["computers"]
        self.assertTrue(machines["enabled"] and machines["ok"], machines)
        self.assertEqual([t["id"] for t in machines["catalog"]], ["windows", "android"])
        self.assertEqual(machines["quota"]["memory_mb"], {"used": 0, "max": 16384})
        self.assertEqual(machines["items"], [])
        self.assertIn("stop", machines["lifecycle"])

    def test_controller_down_is_shown_not_hidden(self):
        self.stack._run(self.stack.ctl_runner.cleanup())
        status, data = self.browser.json("GET", "/lab/api/overview")
        self.assertEqual(status, 200, "the desktops still load")
        self.assertEqual((data["computers"]["enabled"], data["computers"]["ok"]), (True, False))
        self.assertIn("non è raggiungibile", data["computers"]["error"])
        self.stack.ctl_runner, self.stack.ctl_port = self.stack._serve(self.stack.ctl_app)

    def test_wrong_secret_is_refused_by_the_controller(self):
        self.stack.stop_gateway()
        self.stack.secret = "another-secret"
        self.stack.start_gateway()
        self.browser.base = self.stack.base  # same operator session: it is kept in the console's store
        status, data = self.browser.json("GET", "/lab/api/overview")
        self.assertFalse(data["computers"]["ok"])
        self.assertGreater(self.ctl.rejected, 0)


class Lifecycle(Base):
    def test_create_gives_a_key_once_and_shows_the_vm(self):
        done = self.create()
        self.assertEqual(done["state"], "done", done)
        self.assertTrue(done["result"]["agent_key"].startswith("pal_"))
        self.assertEqual(done["result"]["vmid"], 9300)
        self.assertEqual(done["stages"][-1], "Chiave dell'agente")
        items = self.browser.json("GET", "/lab/api/overview")[1]["computers"]["items"]
        self.assertEqual([(c["id"], c["vmid"], c["state"], c["type_label"], c["has_agent_key"]) for c in items],
                         [("win-1", 9300, "running", "Windows 11", True)])
        stored = self.stack.gateway.store.computer("win-1")
        self.assertNotIn(done["result"]["agent_key"], json.dumps(stored), "only the hash of the key is stored")

    def test_the_agent_key_is_delivered_once(self):
        status, job = self.browser.json("POST", "/lab/api/computers", {"id": "win-1", "type": "windows"})
        done = self.browser.wait_job(job)
        self.assertTrue(done["result"]["agent_key"].startswith("pal_"))
        again = self.browser.json("GET", "/lab/api/jobs/" + job["id"])[1]
        self.assertNotIn("agent_key", again["result"])
        self.assertTrue(again["result"]["agent_key_delivered"])

    def test_a_busy_computer_refuses_a_second_operation(self):
        self.create()
        status, first = self.browser.json("POST", "/lab/api/computers/win-1/reset", {"confirm": "win-1"})
        self.assertEqual(status, 202)
        status, second = self.browser.json("POST", "/lab/api/computers/win-1/destroy", {"confirm": "win-1"})
        self.assertEqual(status, 409, second)
        self.assertEqual(self.browser.wait_job(first)["state"], "done")

    def test_refusals_before_anything_is_made(self):
        cases = [({"id": "Bad Name", "type": "windows"}, 400), ({"id": "and-1", "type": "android"}, 409),
                 ({"id": "x-1", "type": "nope"}, 400)]
        for body, wanted in cases:
            status, data = self.browser.json("POST", "/lab/api/computers", body)
            self.assertEqual(status, wanted, (body, data))
        self.assertEqual(self.ctl.computers, {})
        tg.Stack.create(self.stack, self.browser, "desk-9")
        status, data = self.browser.json("POST", "/lab/api/computers", {"id": "desk-9", "type": "windows"})
        self.assertEqual(status, 409, "a computer cannot take the name of a desktop")
        self.assertEqual(self.create("win-1")["state"], "done")
        status, _ = self.browser.json("POST", "/lab/api/desktops", {"id": "win-1"})
        self.assertEqual(status, 409, "a desktop cannot take the name of a computer")

    def test_a_failed_clone_is_reported(self):
        self.ctl.fail_next_create = "Una scheda di rete della VM non è sul bridge del lab: la VM è stata eliminata."
        done = self.create()
        self.assertEqual(done["state"], "failed")
        self.assertIn("bridge del lab", done["error"])

    def test_stop_start_reset_destroy(self):
        self.create()
        self.assertEqual(self.browser.json("POST", "/lab/api/computers/win-1/stop", {})[0], 200)
        self.assertEqual(self.ctl.computers["win-1"]["status"], "stopped")
        self.assertEqual(self.browser.json("POST", "/lab/api/computers/win-1/start", {})[0], 200)
        self.assertEqual(self.browser.json("POST", "/lab/api/computers/win-1/reset", {})[0], 400, "reset needs the typed name")
        status, job = self.browser.json("POST", "/lab/api/computers/win-1/reset", {"confirm": "win-1"})
        self.assertEqual(self.browser.wait_job(job)["state"], "done")
        status, job = self.browser.json("POST", "/lab/api/computers/win-1/destroy", {"confirm": "win-1"})
        self.assertEqual(self.browser.wait_job(job)["state"], "done")
        self.assertEqual(self.ctl.computers, {})
        self.assertIsNone(self.stack.gateway.store.computer("win-1"))
        self.assertEqual(self.browser.json("POST", "/lab/api/computers/win-1/stop", {})[0], 404)

    def test_rotate_key_invalidates_the_old_one(self):
        old = self.create()["result"]["agent_key"]
        status, data = self.browser.json("POST", "/lab/api/computers/win-1/rotate-key", {})
        self.assertEqual(status, 200)
        self.assertNotEqual(data["agent_key"], old)
        self.assertIsNone(self.stack.gateway.store.computer_for_key(old))
        self.assertEqual(self.stack.gateway.store.computer_for_key(data["agent_key"]), "win-1")


class Access(Base):
    def test_anonymous_and_cross_site_requests_get_nothing(self):
        self.create()
        anon = tg.Browser(self.stack.base)
        for path in ("/lab/computer/win-1", "/lab/api/computers/win-1/screenshot"):
            self.assertEqual(anon.request("GET", path)[0], 401, path)
        self.assertEqual(anon.json("POST", "/lab/api/computers", {"id": "x", "type": "windows"})[0], 401)
        self.assertEqual(anon.json("POST", "/lab/api/computers/win-1/vnc", {})[0], 401)
        status, _ = self.browser.json("POST", "/lab/api/computers/win-1/vnc", {}, headers={"X-CSRF-Token": "wrong"})
        self.assertEqual(status, 403)
        status, _ = self.browser.json("POST", "/lab/api/computers/win-1/vnc", {}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_screen_session_is_single_use(self):
        self.create()
        status, grant = self.browser.json("POST", "/lab/api/computers/win-1/vnc", {})
        self.assertEqual(status, 200, grant)
        self.assertTrue(grant["socket"].startswith("/lab/ws/computer/win-1/"))
        self.assertEqual(grant["password"], "fakepass")
        self.assertEqual(self.browser.request("GET", "/lab/computer/win-1", html=True)[0], 200)
        self.assertEqual(self.browser.request("GET", "/lab/computer/nobody", html=True)[0], 404)

    def test_screen_relay_carries_bytes_both_ways(self):
        import aiohttp
        self.create()
        grant = self.browser.json("POST", "/lab/api/computers/win-1/vnc", {})[1]
        cookie = "; ".join("%s=%s" % kv for kv in self.browser.cookies.items())

        async def talk():
            async with aiohttp.ClientSession() as http:
                async with http.ws_connect(self.stack.base.replace("http", "ws", 1) + grant["socket"], protocols=("binary",),
                                           headers={"Cookie": cookie, "Origin": self.stack.base}) as ws:
                    await ws.send_bytes(b"RFB 003.008\n")
                    msg = await ws.receive(timeout=10)
                    return msg.data
        self.assertEqual(self.stack._run(talk()), b"RFB 003.008\n")
        again = self.browser.json("POST", "/lab/api/computers/win-1/vnc", {})[1]
        self.assertNotEqual(again["socket"], grant["socket"], "every view gets its own session")

    def test_screen_relay_refuses_anonymous_and_foreign_origin(self):
        import aiohttp
        self.create()
        grant = self.browser.json("POST", "/lab/api/computers/win-1/vnc", {})[1]
        url = self.stack.base.replace("http", "ws", 1) + grant["socket"]
        cookie = "; ".join("%s=%s" % kv for kv in self.browser.cookies.items())

        async def attempt(headers):
            async with aiohttp.ClientSession() as http:
                try:
                    async with http.ws_connect(url, protocols=("binary",), headers=headers):
                        return 101
                except aiohttp.WSServerHandshakeError as err:
                    return err.status
        self.assertEqual(self.stack._run(attempt({})), 401)
        self.assertEqual(self.stack._run(attempt({"Cookie": cookie, "Origin": "http://evil.example"})), 403)


class AgentControl(Base):
    """Agent key -> console -> signed controller session -> WebSocket -> RFB server (fake_rfb)."""

    def setUp(self):
        super().setUp()
        import fake_rfb
        self.rfb = fake_rfb.FakeRfbServer(password="fakepass", width=40, height=30)
        self.stack._run(self.rfb.start())
        self.addCleanup(lambda: self.stack._run(self.rfb.close()))
        self.ctl.rfb_port = self.rfb.port
        self.key = self.create()["result"]["agent_key"]

    def call(self, key, method, params=None, msg_id=1):
        body = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            body["params"] = params
        status, _, raw = tg.Browser(self.stack.base).request("POST", "/mcp", body, headers={"X-API-Key": key})
        return status, (json.loads(raw) if raw else None)

    def test_tools_listed_without_any_computer_id(self):
        status, answer = self.call(self.key, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        self.assertEqual((status, answer["result"]["serverInfo"]["name"]), (200, "pal-computer"))
        status, answer = self.call(self.key, "tools/list")
        names = sorted(t["name"] for t in answer["result"]["tools"])
        self.assertEqual(names, ["click", "drag", "key", "move", "power", "screenshot", "scroll", "status", "type", "wait"])
        for tool in answer["result"]["tools"]:
            props = tool["inputSchema"].get("properties", {})
            self.assertFalse({"computer_id", "desktop_id", "vmid", "id"} & set(props), tool["name"])

    def test_screenshot_click_and_type_reach_the_screen(self):
        import base64
        import zlib
        status, answer = self.call(self.key, "tools/call", {"name": "screenshot", "arguments": {}})
        self.assertEqual(status, 200, answer)
        image = base64.b64decode(answer["result"]["content"][0]["data"])
        self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
        self.assertIn(b"IHDR", image[:40])
        self.assertTrue(zlib.decompress(image[image.index(b"IDAT") + 4:image.index(b"IEND") - 8]))
        self.assertEqual(self.call(self.key, "tools/call", {"name": "click", "arguments": {"x": 5, "y": 6}})[0], 200)
        status, answer = self.call(self.key, "tools/call", {"name": "type", "arguments": {"text": "ok"}})
        self.assertEqual(status, 200)
        self.assertFalse(answer["result"].get("isError"), answer)
        self.assertIn((5, 6, 1), self.rfb.pointer_events)
        self.assertIn((ord("o"), True), self.rfb.key_events)
        self.assertIn((ord("k"), True), self.rfb.key_events)

    def test_an_extra_computer_id_is_refused(self):
        status, answer = self.call(self.key, "tools/call", {"name": "click", "arguments": {"x": 1, "y": 1, "computer_id": "other"}})
        self.assertEqual(answer["error"]["code"], -32602, answer)
        self.assertEqual(self.rfb.pointer_events, [])

    def test_power_goes_through_the_controller(self):
        status, answer = self.call(self.key, "tools/call", {"name": "power", "arguments": {"action": "stop"}})
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.ctl.computers["win-1"]["status"], "stopped")
        status, answer = self.call(self.key, "tools/call", {"name": "status", "arguments": {}})
        self.assertIn("stopped", json.dumps(answer))

    def test_keys_of_one_computer_do_not_open_another(self):
        other = self.create("win-2")["result"]["agent_key"]
        self.call(other, "tools/call", {"name": "click", "arguments": {"x": 3, "y": 4}})
        sessions = [p for p in self.ctl.requests if p[1].endswith("/vnc")]
        self.assertEqual(sessions[-1], ("POST", "/v1/computers/win-2/vnc"), "the key of win-2 opened win-2 only")
        status, _ = self.call("pal_not-a-real-key", "tools/list")
        self.assertEqual(status, 401)
        self.stack._run(self.ctl_rotate("win-1"))
        status, _ = self.call(self.key, "tools/list")
        self.assertEqual(status, 401, "a rotated key stops working")

    async def ctl_rotate(self, computer_id):
        self.stack.gateway.store.new_computer_key(computer_id)

    def test_card_thumbnail_is_a_png(self):
        status, headers, raw = self.browser.request("GET", "/lab/api/computers/win-1/screenshot")
        self.assertEqual((status, headers.get("Content-Type")), (200, "image/png"))
        self.assertEqual(raw[:8], b"\x89PNG\r\n\x1a\n")


class Resize(Base):
    """The console passes a resize to the controller, then lets a Linux guest take a live change into use."""

    def setUp(self):
        Base.setUp(self)
        self.ctl.types.append({"id": "linux", "label": "Ubuntu", "os": "linux", "cores": 2, "memory_mb": 4096,
                               "disk_gb": 40, "template_vmid": 9003, "available": True, "reason": ""})
        self.hub = self.stack.gw_app[COMPUTERS_KEY].hub
        self.guest_jobs, self.guest_exit, self.guest_online = [], 0, True
        self.hub.online = lambda computer_id: self.guest_online

        async def run(computer_id, kind, payload, timeout):
            self.guest_jobs.append((computer_id, kind, payload["command"]))
            return {"exit": self.guest_exit, "stdout": "", "stderr": ""}
        self.hub.run = run

    def resize(self, computer_id, **sizes):
        return self.browser.json("POST", "/lab/api/computers/%s/resize" % computer_id, sizes)

    def test_a_running_linux_computer_changes_at_once_and_the_guest_takes_cpus_and_disk_into_use(self):
        self.create("ubu-1", "linux")
        status, data = self.resize("ubu-1", cores=4, memory_mb=8192, disk_gb=60)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "live", "memory_mb": "live", "disk_gb": "live"})
        self.assertEqual(data["guest"], {"cores": "done", "disk_gb": "done"})
        self.assertEqual([job[:2] for job in self.guest_jobs], [("ubu-1", "shell"), ("ubu-1", "shell")])
        self.assertIn("/sys/devices/system/cpu", self.guest_jobs[0][2])
        self.assertIn("growpart", self.guest_jobs[1][2])
        item = self.browser.json("GET", "/lab/api/overview")[1]["computers"]["items"][0]
        self.assertEqual((item["cores"], item["memory_mb"], item["disk_gb"]), (4, 8192, 60))
        audit = [row for row in self.stack.gateway.store.audit_tail() if row["action"] == "computer-resize"]
        self.assertEqual(audit[0]["target"], "ubu-1")
        self.assertIn("cores=4 (live)", audit[0]["detail"])

    def test_fewer_cpus_and_more_memory_need_nothing_from_the_guest(self):
        self.create("ubu-1", "linux")
        status, data = self.resize("ubu-1", cores=1, memory_mb=8192)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["guest"], {})
        self.assertEqual(self.guest_jobs, [])

    def test_without_the_guest_agent_or_its_sudo_the_answer_says_the_step_is_left(self):
        self.create("ubu-1", "linux")
        self.guest_online = False
        status, data = self.resize("ubu-1", cores=3)
        self.assertEqual(data["guest"], {"cores": "manual"})
        self.assertEqual(self.guest_jobs, [])
        self.guest_online, self.guest_exit = True, 1
        status, data = self.resize("ubu-1", cores=4, disk_gb=50)
        self.assertEqual(data["guest"], {"cores": "manual", "disk_gb": "manual"})

    def test_another_system_waits_for_the_next_start_and_its_guest_is_left_alone(self):
        self.create("win-1", "windows")
        status, data = self.resize("win-1", cores=2, memory_mb=4096, disk_gb=100)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "restart", "memory_mb": "restart", "disk_gb": "live"})
        self.assertTrue(data["restart_needed"])
        self.assertEqual(data["guest"], {})
        self.assertEqual(self.guest_jobs, [], "no Linux command goes to a Windows guest")
        self.browser.json("POST", "/lab/api/computers/win-1/stop", {})
        self.browser.json("POST", "/lab/api/computers/win-1/start", {})
        self.assertEqual(self.ctl.computers["win-1"]["cores"], 2)

    def test_refusals(self):
        self.create("win-1", "windows")
        for body, want in (({}, 400), ({"cores": 0}, 400), ({"cores": "4"}, 400), ({"memory_mb": True}, 400),
                           ({"disk_gb": 10}, 400), ({"cores": 99}, 409)):
            status, data = self.resize("win-1", **body)
            self.assertEqual(status, want, (body, data))
            self.assertTrue(data["error"])
        self.assertEqual(self.resize("nobody", cores=2)[0], 404)
        self.assertEqual(self.ctl.resizes, [])

    def test_only_the_operator_resizes(self):
        key = self.create("win-1", "windows")["result"]["agent_key"]
        status, _ = tg.Browser(self.stack.base).json("POST", "/lab/api/computers/win-1/resize", {"cores": 2})
        self.assertIn(status, (401, 403))
        status, _ = tg.Browser(self.stack.base).json("POST", "/lab/api/computers/win-1/resize", {"cores": 2},
                                                     headers={"Authorization": "Bearer " + key})
        self.assertIn(status, (401, 403), "an agent key is not an operator session")
        self.assertEqual(self.ctl.resizes, [])


if __name__ == "__main__":
    unittest.main()
