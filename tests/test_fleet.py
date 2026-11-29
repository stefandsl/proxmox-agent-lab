"""Fleet keys, fleet API and fleet MCP against the fake controller and fake screen. Evidence level: PASS (fixture)."""

import json
import os
import sys
import unittest
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tests"))

import test_gateway as tg  # noqa: E402  (skips when aiohttp is missing)
import test_guest_channel as tgc  # noqa: E402
from palgw.keys import COMPUTERS_KEY  # noqa: E402


class Base(tgc.Base):
    def setUp(self):
        super().setUp()
        import fake_rfb
        self.rfb = fake_rfb.FakeRfbServer(password="fakepass", width=40, height=30)
        self.stack._run(self.rfb.start())
        self.addCleanup(lambda: self.stack._run(self.rfb.close()))
        self.ctl.rfb_port = self.rfb.port

    def new_key(self, label="agent-a"):
        status, data = self.browser.json("POST", "/lab/api/fleet-keys", {"label": label})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["key"].startswith("palf_"))
        return data

    def api(self, method, path, key, body=None):
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.stack.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=60) as answer:
                raw = answer.read()
                return answer.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                return err.code, json.loads(raw)
            except ValueError:
                return err.code, {"raw": raw[:100]}

    def fleet_create(self, key, computer_id, wait=True):
        status, job = self.api("POST", "/fleet/v1/computers", key, {"id": computer_id, "type": "windows"})
        self.assertEqual(status, 202, job)
        self.assertNotIn("owner", job)
        if not wait:
            return job
        import time
        deadline = time.time() + 30
        while time.time() < deadline:
            status, job = self.api("GET", "/fleet/v1/jobs/" + job["id"], key)
            if job.get("state") != "running":
                return job
            time.sleep(0.1)
        raise AssertionError(job)

    def rpc(self, key, method, params=None):
        body = {"jsonrpc": "2.0", "id": 7, "method": method}
        if params is not None:
            body["params"] = params
        return self.api("POST", "/fleet/mcp", key, body)


class Keys(Base):
    def test_operator_manages_keys_and_revoke_works_at_once(self):
        data = self.new_key("research bot")
        listing = self.browser.json("GET", "/lab/api/fleet-keys")[1]["keys"]
        self.assertEqual([(k["label"], k["revoked"], k["computers"]) for k in listing], [("research bot", None, 0)])
        self.assertNotIn(data["key"], json.dumps(listing), "the key is shown once and never listed")
        self.assertEqual(self.api("GET", "/fleet/v1/computers", data["key"])[0], 200)
        self.assertEqual(self.browser.json("POST", "/lab/api/fleet-keys/%s/revoke" % data["id"], {})[0], 200)
        self.assertEqual(self.api("GET", "/fleet/v1/computers", data["key"])[0], 401)
        self.assertEqual(self.browser.json("POST", "/lab/api/fleet-keys", {"label": ""})[0], 400)
        # A real case: the API key of another service pasted as the name. A name is stored and shown in clear.
        for secret in ("sk-ant-" + "api03-" + "A1b2C3d4" * 6, "ghp_" + "a1B2" * 9, "x" * 40):
            status, data = self.browser.json("POST", "/lab/api/fleet-keys", {"label": secret})
            self.assertEqual(status, 400, secret[:12])
            self.assertIn("Impostazioni agente", data["error"])
        self.assertNotIn("A1b2C3d4", json.dumps(self.stack.gateway.store.audit_tail()), "the refused name is not kept anywhere")
        self.assertEqual(self.browser.json("POST", "/lab/api/fleet-keys", {"label": "agente di prova 2 (staging)"})[0], 200)

    def test_key_management_needs_the_operator(self):
        anon = tg.Browser(self.stack.base)
        self.assertEqual(anon.json("GET", "/lab/api/fleet-keys")[0], 401)
        self.assertEqual(anon.json("POST", "/lab/api/fleet-keys", {"label": "x"})[0], 401)
        status, _ = self.browser.json("POST", "/lab/api/fleet-keys", {"label": "x"}, headers={"X-CSRF-Token": "wrong"})
        self.assertEqual(status, 403)
        key = self.new_key()["key"]
        self.assertEqual(self.api("GET", "/lab/api/fleet-keys", key)[0], 401, "a fleet key is not an operator")

    def test_wrong_keys_and_unknown_paths(self):
        for key in (None, "palf_not-a-key", "pal_computer-key-format", "garbage"):
            self.assertEqual(self.api("GET", "/fleet/v1/computers", key)[0], 401, key)
        key = self.new_key()["key"]
        self.assertEqual(self.api("GET", "/fleet/v1/nothing-here", key)[0], 404)
        self.assertEqual(self.api("GET", "/fleet/index.html", key)[0], 404, "never forwarded to the upstream dashboard")
        status, _, _ = self.browser.request("GET", "/fleet/v1/computers")
        self.assertEqual(status, 401, "an operator cookie is not a fleet key")

    def test_too_many_failures_are_slowed_down(self):
        for _ in range(20):
            self.api("GET", "/fleet/v1/computers", "palf_wrong")
        key = self.new_key()["key"]
        self.assertEqual(self.api("GET", "/fleet/v1/computers", key)[0], 429)


class Api(Base):
    def test_create_list_use_and_delete_own_computers_only(self):
        a, b = self.new_key("a")["key"], self.new_key("b")["key"]
        done = self.fleet_create(a, "a-1")
        self.assertEqual(done["state"], "done", done)
        self.assertTrue(done["result"]["agent_key"].startswith("pal_"))
        self.create("op-1")  # made by the operator in the dashboard
        self.assertEqual([c["id"] for c in self.api("GET", "/fleet/v1/computers", a)[1]["computers"]], ["a-1"])
        self.assertEqual(self.api("GET", "/fleet/v1/computers", b)[1]["computers"], [])
        for method, path in (("POST", "/fleet/v1/computers/a-1/stop"), ("GET", "/fleet/v1/computers/a-1/tools"),
                             ("POST", "/fleet/v1/computers/a-1/tools/screenshot"), ("POST", "/fleet/v1/computers/op-1/stop")):
            self.assertEqual(self.api(method, path, b, {} if method == "POST" else None)[0], 404, (method, path))
        self.assertEqual(self.api("GET", "/fleet/v1/jobs/" + done["id"], b)[0], 404, "jobs are private to their key")

        status, shot = self.api("POST", "/fleet/v1/computers/a-1/tools/screenshot", a, {})
        self.assertEqual(status, 200, shot)
        self.assertEqual(shot["content"][0]["mimeType"], "image/png")
        self.assertEqual(self.api("POST", "/fleet/v1/computers/a-1/tools/click", a, {"x": 3, "y": 4})[0], 200)
        self.assertEqual(self.api("POST", "/fleet/v1/computers/a-1/tools/click", a, {"x": "3"})[0], 400)
        self.assertEqual(self.api("POST", "/fleet/v1/computers/a-1/tools/nope", a, {})[0], 400)

        self.assertEqual(self.api("POST", "/fleet/v1/computers/a-1/stop", a, {})[0], 200)
        self.assertEqual(self.ctl.computers["a-1"]["status"], "stopped")
        self.assertEqual(self.api("DELETE", "/fleet/v1/computers/a-1", a, {})[0], 400, "delete needs the confirm field")
        status, job = self.api("DELETE", "/fleet/v1/computers/a-1", a, {"confirm": "a-1"})
        self.assertEqual(status, 202)
        audit = self.stack.gateway.store.audit_tail()
        self.assertIn(("fleet:a", "computer-stop", "a-1"), [(e["actor"], e["action"], e["target"]) for e in audit])

    def test_app_tools_through_the_fleet_api(self):
        a = self.new_key()["key"]
        self.fleet_create(a, "a-1")
        self.start_linux_agent("a-1")
        tools = [t["name"] for t in self.api("GET", "/fleet/v1/computers/a-1/tools", a)[1]["tools"]]
        self.assertIn("desktop", tools)
        status, answer = self.api("POST", "/fleet/v1/computers/a-1/tools/desktop", a, {"command": "list-apps"})
        self.assertEqual(status, 200, answer)
        self.assertEqual(json.loads(answer["content"][0]["text"])["data"]["argv"], ["list-apps"])
        self.assertTrue(self.api("GET", "/fleet/v1/computers", a)[1]["computers"][0]["app_tools"])


class Limits(Base):
    """Review round 2: bounded creates, expiry from the end of a job, revocation while queued, batch limit for every key."""

    def test_only_a_few_creates_run_at_once(self):
        from palgw import computers
        key = self.new_key()["key"]
        self.ctl.create_delay = 3.0
        jobs = [self.fleet_create(key, "c-%d" % n, wait=False) for n in range(computers.MAX_RUNNING_CREATES)]
        status, data = self.api("POST", "/fleet/v1/computers", key, {"id": "c-extra", "type": "windows"})
        self.assertEqual(status, 429, data)
        self.assertEqual(len(jobs), computers.MAX_RUNNING_CREATES)

    def test_an_unread_agent_key_expires_after_the_job_ends(self):
        from palgw import computers
        key = self.new_key()["key"]
        job = self.fleet_create(key, "win-1", wait=False)
        import time
        deadline = time.time() + 30
        while time.time() < deadline and self.stack.gateway.jobs[job["id"]]["state"] == "running":
            time.sleep(0.05)
        record = self.stack.gateway.jobs[job["id"]]
        record["finished"] = time.time() - computers.JOB_KEEP_SECONDS - 1
        record["started"] = time.time()  # started recently: the old rule (start time) would have kept it
        status, data = self.api("GET", "/fleet/v1/jobs/" + job["id"], key)
        self.assertEqual(status, 404, data)
        self.assertNotIn(job["id"], self.stack.gateway.jobs)

    def test_a_create_queued_behind_a_lock_stops_when_its_key_is_revoked(self):
        key = self.new_key()
        lock = self.stack.gateway.lock_for("computer:win-1")
        self.stack._run(lock.acquire())
        job = self.fleet_create(key["key"], "win-1", wait=False)
        self.assertEqual(self.browser.json("POST", "/lab/api/fleet-keys/%s/revoke" % key["id"], {})[0], 200)
        lock.release()
        import time
        deadline = time.time() + 30
        while time.time() < deadline and self.stack.gateway.jobs[job["id"]]["state"] == "running":
            time.sleep(0.05)
        record = self.stack.gateway.jobs[job["id"]]
        self.assertEqual(record["state"], "failed", record)
        self.assertIn("revocata", record["error"])
        self.assertNotIn("win-1", self.ctl.computers, "nothing reached the node")

    def test_a_new_desktop_job_never_drops_a_running_or_fresh_computer_job(self):
        # Review round 3, #15: one cleanup rule (by end time) for every job.
        import time
        g = self.stack.gateway
        g.jobs["old-running"] = {"id": "old-running", "kind": "create", "state": "running", "started": time.time() - 4000}
        g.jobs["fresh-done"] = {"id": "fresh-done", "kind": "create", "state": "done", "started": time.time() - 4000,
                                "finished": time.time() - 10}
        g.jobs["old-done"] = {"id": "old-done", "kind": "create", "state": "done", "started": time.time() - 4000,
                              "finished": time.time() - 4000}
        g.prune_jobs()
        self.assertIn("old-running", g.jobs)
        self.assertIn("fresh-done", g.jobs)
        self.assertNotIn("old-done", g.jobs)
        for k in ("old-running", "fresh-done"):
            g.jobs.pop(k)

    def test_desktop_keys_have_the_same_batch_limit(self):
        store = self.stack.gateway.store
        store.upsert_desktop("desk-9", "", "agent-9")
        store.set_key("desk-9", "desk-key-0123456789")
        batch = [{"jsonrpc": "2.0", "id": n, "method": "tools/list"} for n in range(17)]
        request = urllib.request.Request(self.stack.base + "/mcp", data=json.dumps(batch).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "X-API-Key": "desk-key-0123456789"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=30)
        self.assertEqual(caught.exception.code, 400)
        self.assertIn(b"At most 16", caught.exception.read())


class Mcp(Base):
    def test_an_agent_creates_and_uses_a_computer_through_the_fleet_mcp(self):
        key = self.new_key("claude")["key"]
        status, init = self.rpc(key, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "pal-fleet")
        names = [t["name"] for t in self.rpc(key, "tools/list")[1]["result"]["tools"]]
        self.assertEqual(names, ["computer_types", "computers_list", "computer_create", "computer_job", "computer_power",
                                 "computer_reset", "computer_delete", "computer_tools", "computer_use"])
        status, created = self.rpc(key, "tools/call", {"name": "computer_create", "arguments": {"id": "m-1", "type": "windows"}})
        job = json.loads(created["result"]["content"][0]["text"])
        self.assertEqual(job["state"], "done", job)
        self.assertTrue(job["result"]["agent_key"].startswith("pal_"))
        listed = json.loads(self.rpc(key, "tools/call", {"name": "computers_list"})[1]["result"]["content"][0]["text"])
        self.assertEqual([c["id"] for c in listed["computers"]], ["m-1"])
        status, used = self.rpc(key, "tools/call", {"name": "computer_use",
                                                    "arguments": {"computer": "m-1", "tool": "click", "arguments": {"x": 5, "y": 6}}})
        self.assertFalse(used["result"].get("isError"), used)
        self.assertIn((5, 6, 1), self.rfb.pointer_events)
        status, wrong = self.rpc(key, "tools/call", {"name": "computer_delete", "arguments": {"computer": "m-1", "confirm": "x"}})
        self.assertTrue(wrong["result"]["isError"])
        status, gone = self.rpc(key, "tools/call", {"name": "computer_delete", "arguments": {"computer": "m-1", "confirm": "m-1"}})
        self.assertFalse(gone["result"].get("isError"), gone)

    def test_batches_are_bounded_and_the_key_is_checked_per_call(self):
        key = self.new_key("a")
        batch = [{"jsonrpc": "2.0", "id": n, "method": "ping"} for n in range(17)]
        self.assertEqual(self.api("POST", "/fleet/mcp", key["key"], batch)[0], 400)
        self.assertEqual(self.api("POST", "/fleet/mcp", key["key"], batch[:16])[0], 200)
        store = self.stack.gateway.store
        record = store.fleet_key_for(key["key"])
        store.revoke_fleet_key(key["id"])
        from palgw import fleet

        async def call_after_revoke():
            return await fleet._fleet_tool(self.stack.gw_app[COMPUTERS_KEY], record, "computers_list", {})
        answer = self.stack._run(call_after_revoke())
        self.assertTrue(answer["isError"])
        self.assertIn("revoked", answer["content"][0]["text"])

    def test_other_keys_computers_do_not_exist_for_the_fleet_mcp(self):
        a, b = self.new_key("a")["key"], self.new_key("b")["key"]
        self.fleet_create(a, "a-1")
        for name, args in (("computer_use", {"computer": "a-1", "tool": "screenshot"}), ("computer_power", {"computer": "a-1", "action": "stop"}),
                           ("computer_tools", {"computer": "a-1"}), ("computer_reset", {"computer": "a-1", "confirm": "a-1"})):
            status, answer = self.rpc(b, "tools/call", {"name": name, "arguments": args})
            self.assertTrue(answer["result"]["isError"], (name, answer))
            self.assertIn("not found", answer["result"]["content"][0]["text"])
        self.assertEqual(self.ctl.computers["a-1"]["status"], "running")
        status, answer = self.rpc(a, "tools/call", {"name": "computer_power", "arguments": {"computer": "a-1", "action": "stop", "x": 1}})
        self.assertEqual(answer["error"]["code"], -32602)


class Cli(Base):
    CLI = os.path.join(REPO, "guest", "gateway", "palgw", "static", "pal-lab.py")

    def cli(self, key, *args):
        import subprocess
        env = dict(os.environ, PAL_LAB_URL=self.stack.base, PAL_LAB_KEY=key or "")
        done = subprocess.run([sys.executable, self.CLI, *args], env=env, capture_output=True, text=True, timeout=120,
                              cwd=self.stack.dir)
        return done.returncode, done.stdout, done.stderr

    def test_the_cli_drives_a_computer_end_to_end(self):
        key = self.new_key("terminal")["key"]
        code, out, err = self.cli(key, "types")
        self.assertEqual(code, 0, err)
        self.assertEqual([t["id"] for t in json.loads(out)["types"]], ["windows", "android"])
        code, out, err = self.cli(key, "create", "c-1", "--type", "windows")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["result"]["agent_key"].startswith("pal_"))
        self.assertEqual([c["id"] for c in json.loads(self.cli(key, "list")[1])["computers"]], ["c-1"])
        code, out, err = self.cli(key, "screenshot", "c-1", "-o", "shot.png")
        self.assertEqual(code, 0, err)
        info = json.loads(out)
        self.assertEqual((info["width"], info["height"]), (40, 30))
        with open(os.path.join(self.stack.dir, "shot.png"), "rb") as fh:
            self.assertEqual(fh.read(8), b"\x89PNG\r\n\x1a\n")
        self.assertEqual(self.cli(key, "click", "c-1", "7", "8")[0], 0)
        self.assertIn((7, 8, 1), self.rfb.pointer_events)
        self.start_linux_agent("c-1")
        code, out, err = self.cli(key, "app", "c-1", "--stdin", "hello", "type", "@s1:e1")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["data"], {"argv": ["type", "@s1:e1", "--stdin"], "stdin": "hello"})
        code, out, err = self.cli(key, "app", "c-1", "snapshot", "--app", "Text Editor", "-i")
        self.assertEqual(json.loads(out)["data"]["argv"], ["snapshot", "--app", "Text Editor", "-i"])
        code, out, err = self.cli(key, "shell", "c-1", "print(2 + 3)")
        self.assertEqual((code, json.loads(out)["stdout"].strip()), (0, "5"))
        self.assertEqual(self.cli(key, "delete", "c-1")[0], 2, "delete without --yes stops")
        code, out, err = self.cli(key, "delete", "c-1", "--yes")
        self.assertEqual((code, json.loads(out)["state"]), (0, "done"), err)

    def test_errors_have_exit_codes_and_no_key_in_output(self):
        key = self.new_key()["key"]
        code, out, err = self.cli(key, "stop", "nobody")
        self.assertEqual(code, 1)
        self.assertIn("HTTP 404", err)
        self.assertEqual(self.cli("", "list")[0], 2)
        code, out, err = self.cli("palf_wrong", "list")
        self.assertEqual(code, 1)
        self.assertNotIn("palf_wrong", out + err)


if __name__ == "__main__":
    unittest.main()
