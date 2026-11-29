"""Lab console tests against the fake upstream. Evidence level: PASS (fixture).

The console, its store, the scope policy and the proxies are the real code.
Only Screenbox itself is replaced by tests/fake_screenbox.py.
"""

import asyncio
import http.client
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for extra in (os.path.join(REPO, "tmp", "pydeps"), os.path.join(REPO, "guest", "gateway"), os.path.join(REPO, "guest", "acceptance"), os.path.join(REPO, "tests")):
    if os.path.isdir(extra):
        sys.path.insert(0, extra)

try:
    import aiohttp
    from aiohttp import web
except ImportError:  # pragma: no cover
    raise unittest.SkipTest("aiohttp is not installed (pip install --target tmp/pydeps aiohttp)")

import fake_screenbox  # noqa: E402
from mcpclient import McpClient, McpError  # noqa: E402
from palgw import acceptance, admin, policy  # noqa: E402
from palgw.keys import GATEWAY_KEY  # noqa: E402
from palgw.app import COOKIE, Config, create_app  # noqa: E402
from palgw.store import Store  # noqa: E402

TOKEN = "fake-admin-token-0123456789abcdef"
PASSWORD_INITIAL = "initial-password-0001"
PASSWORD_NEW = "a-much-better-password"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Browser:
    """A tiny HTTP client with a cookie jar. It does not follow redirects."""

    def __init__(self, base):
        self.base = base
        self.cookies = {}
        self.csrf = ""
        self.opener = urllib.request.build_opener(_NoRedirect)

    def request(self, method, path, body=None, headers=None, html=False):
        hdrs = dict(headers or {})
        if self.cookies:
            hdrs["Cookie"] = "; ".join("%s=%s" % kv for kv in self.cookies.items())
        if html:
            hdrs["Accept"] = "text/html"
        if method != "GET" and self.csrf and "X-CSRF-Token" not in hdrs:
            hdrs["X-CSRF-Token"] = self.csrf
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            resp = self.opener.open(req, timeout=30)
        except urllib.error.HTTPError as err:
            resp = err
        raw = resp.read()
        for header in resp.headers.get_all("Set-Cookie") or []:
            name, _, rest = header.partition("=")
            value = rest.split(";", 1)[0]
            if value in ("", '""'):
                self.cookies.pop(name, None)
            else:
                self.cookies[name] = value
        return resp.status if hasattr(resp, "status") else resp.code, resp.headers, raw

    def json(self, method, path, body=None, headers=None):
        status, _, raw = self.request(method, path, body, headers)
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {"raw": raw[:200]}

    def login(self, password, username="operator"):
        status, data = self.json("POST", "/lab/api/login", {"username": username, "password": password})
        if status == 200:
            self.csrf = self.json("GET", "/lab/api/session")[1].get("csrf", "")
        return status, data

    def wait_job(self, job, seconds=30):
        deadline = time.time() + seconds
        while time.time() < deadline:
            status, data = self.json("GET", "/lab/api/jobs/" + job["id"])
            if data.get("state") != "running":
                return data
            time.sleep(0.1)
        raise AssertionError("job did not finish: %r" % data)


def stdout_of(text):
    """Standard output from a desktop_shell answer: the backend sends a JSON envelope {exit_code, stdout, stderr}."""
    return json.loads(text)["stdout"].rstrip("\n")


class Stack:
    def __init__(self, max_desktops=3):
        os.makedirs(os.path.join(REPO, "tmp"), exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="gw-", dir=os.path.join(REPO, "tmp"))
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.fake_app = fake_screenbox.create_app(TOKEN, max_desktops)
        self.fake = self.fake_app[fake_screenbox.FAKE_KEY]
        self.fake.create_delay = 0.05
        self.fake_runner, self.fake_port = self._serve(self.fake_app)
        with open(os.path.join(self.dir, "inventory.json"), "w") as fh:
            json.dump({"deployment": "lab", "node": "pve-lab-01",
                       "vms": [{"vmid": 9100, "name": "pal-app", "role": "app", "ip": "10.77.0.10", "resource_type": "proxmox-vm"}]}, fh)
        os.makedirs(os.path.join(self.dir, "screenbox"), exist_ok=True)
        Store(os.path.join(self.dir, "pal", "gateway.db")).set_password("operator", PASSWORD_INITIAL, must_change=True)
        self.max = max_desktops
        self.gw_runner = None
        self.start_gateway()

    def config(self):
        upstream = "http://127.0.0.1:%d" % self.fake_port
        return Config({"PAL_DATA": os.path.join(self.dir, "pal"), "PAL_UPSTREAM_API": upstream, "PAL_UPSTREAM_DASH": upstream,
                       "SCREENBOX_API_TOKEN": TOKEN, "PAL_INVENTORY": os.path.join(self.dir, "inventory.json"),
                       "PAL_UPSTREAM_DATA": os.path.join(self.dir, "screenbox"), "PAL_MAX_DESKTOPS": str(self.max), "PAL_RELEASE": "test"})

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(30)

    def _serve(self, app):
        async def go():
            runner = web.AppRunner(app, access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            return runner, site._server.sockets[0].getsockname()[1]
        return self._run(go())

    def start_gateway(self):
        self.gw_app = create_app(self.config())
        self.gw_runner, self.gw_port = self._serve(self.gw_app)
        self.base = "http://127.0.0.1:%d" % self.gw_port
        self.gateway = self.gw_app[GATEWAY_KEY]

    def stop_gateway(self):
        self._run(self.gw_runner.cleanup())

    def close(self):
        async def stop():
            for ws in list(self.fake.sockets):
                await ws.close()
            await self.gw_runner.cleanup()
            await self.fake_runner.cleanup()
        try:
            self._run(stop())
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)
            shutil.rmtree(self.dir, ignore_errors=True)

    def operator(self):
        """A signed-in operator who already changed the initial password."""
        browser = Browser(self.base)
        assert browser.login(PASSWORD_INITIAL)[0] == 200
        status, _ = browser.json("POST", "/lab/api/password", {"current": PASSWORD_INITIAL, "new": PASSWORD_NEW})
        assert status == 200, status
        browser.csrf = browser.json("GET", "/lab/api/session")[1]["csrf"]
        return browser

    def create(self, browser, desktop_id, label=""):
        status, job = browser.json("POST", "/lab/api/desktops", {"id": desktop_id, "label": label})
        assert status == 202, (status, job)
        done = browser.wait_job(job)
        assert done["state"] == "done", done
        return done["result"].get("agent_key")

    def agent(self, key):
        client = McpClient(self.base + "/mcp", api_key=key, timeout=20)
        client.initialize()
        return client


class Base(unittest.TestCase):
    max_desktops = 3

    def setUp(self):
        self.stack = Stack(self.max_desktops)
        self.addCleanup(self.stack.close)


class AccessControl(Base):
    def test_anonymous_gets_nothing(self):
        anon = Browser(self.stack.base)
        self.assertEqual(anon.request("GET", "/")[0], 302)
        status, headers, _ = anon.request("GET", "/lab/", html=True)
        self.assertEqual((status, headers.get("Location")), (302, "/lab/login"))
        self.assertEqual(anon.request("GET", "/lab/login")[0], 200)
        self.assertEqual(anon.request("GET", "/lab/healthz")[0], 200)
        for path in ("/lab/api/overview", "/lab/api/session", "/api/desktops", "/index.html", "/view?id=desk-1", "/lab/api/exports/x.tar.gz",
                     "/lab/api/desktops/desk-1/screenshot", "/vnc/desk-1"):
            self.assertEqual(anon.request("GET", path)[0], 401, path)
        self.assertEqual(anon.json("POST", "/lab/api/desktops", {"id": "x"})[0], 401)

    def test_login_password_change_and_session_rules(self):
        browser = Browser(self.stack.base)
        self.assertEqual(browser.login("wrong-password-here")[0], 401)
        status, data = browser.login(PASSWORD_INITIAL)
        self.assertEqual((status, data["must_change"]), (200, True))
        status, data = browser.json("GET", "/lab/api/overview")
        self.assertEqual((status, data.get("must_change")), (403, True), "the initial password must be changed first")
        self.assertEqual(browser.json("POST", "/lab/api/password", {"current": PASSWORD_INITIAL, "new": "short"})[0], 400)
        self.assertEqual(browser.json("POST", "/lab/api/password", {"current": "not-the-password", "new": PASSWORD_NEW})[0], 401)
        old_cookie = dict(browser.cookies)
        self.assertEqual(browser.json("POST", "/lab/api/password", {"current": PASSWORD_INITIAL, "new": PASSWORD_NEW})[0], 200)
        stale = Browser(self.stack.base)
        stale.cookies = old_cookie
        self.assertEqual(stale.json("GET", "/lab/api/session")[0], 401, "old sessions end when the password changes")
        self.assertEqual(browser.json("GET", "/lab/api/overview")[0], 200)
        self.assertEqual(browser.json("POST", "/lab/api/logout", {})[0], 403, "the CSRF token of the old session is no longer valid")
        browser.csrf = browser.json("GET", "/lab/api/session")[1]["csrf"]
        self.assertEqual(Browser(self.stack.base).login(PASSWORD_INITIAL)[0], 401, "the initial password no longer works")
        self.assertEqual(browser.json("POST", "/lab/api/logout", {})[0], 200)
        self.assertEqual(browser.json("GET", "/lab/api/session")[0], 401)

    def test_login_is_rate_limited(self):
        browser = Browser(self.stack.base)
        codes = [browser.login("wrong-password-%d" % i)[0] for i in range(7)]
        self.assertEqual(codes[:5], [401] * 5)
        self.assertEqual(codes[5:], [429, 429])
        self.assertEqual(browser.login(PASSWORD_INITIAL)[0], 429, "a correct password is also refused while limited")

    def test_csrf_and_origin_are_enforced(self):
        browser = self.stack.operator()
        self.assertEqual(browser.json("POST", "/lab/api/desktops", {"id": "desk-1"}, headers={"X-CSRF-Token": "wrong"})[0], 403)
        self.assertEqual(browser.json("POST", "/lab/api/desktops", {"id": "desk-1"}, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(browser.json("POST", "/api/create", {"id": "sneaky"}, headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.stack.fake.desktops, {})

    def test_session_cookie_flags_and_security_headers(self):
        browser = Browser(self.stack.base)
        req = urllib.request.Request(self.stack.base + "/lab/api/login", method="POST", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"username": "operator", "password": PASSWORD_INITIAL}).encode())
        with urllib.request.urlopen(req) as resp:
            cookie = resp.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        _, headers, _ = browser.request("GET", "/lab/login")
        self.assertIn("frame-ancestors 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def raw(self, method, path, headers=None, body=None):
        """Send the path exactly as written. urllib would tidy it first."""
        conn = http.client.HTTPConnection("127.0.0.1", self.stack.gw_port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_no_path_reaches_the_backend_without_an_operator_session(self):
        """Found by the outside review: a public or agent prefix must not be bent into another route."""
        browser = self.stack.operator()
        self.stack.create(browser, "desk-1")
        before = len(self.stack.fake.calls)
        tricks = ["/mcp/../api/desktops", "/mcp/../index.html", "/mcp/x", "/mcp/../view?id=desk-1", "/lab/login/../../api/desktops",
                  "/lab/login/x", "/lab/healthz/../../api/desktops", "/lab/static/../../api/desktops", "/lab/static/..%2f..%2fapi/desktops",
                  "//api/desktops", "/lab/api/login/../overview", "/favicon.ico/../api/desktops", "/api/./desktops", "/lab/static/%2e%2e/%2e%2e/index.html",
                  "/mcp%2f..%2fapi/desktops", "/lab/login\\..\\..\\api\\desktops"]
        for path in tricks:
            for method in ("GET", "POST"):
                status, raw = self.raw(method, path, body=b"{}" if method == "POST" else None,
                                       headers={"Content-Type": "application/json"} if method == "POST" else None)
                self.assertIn(status, (400, 401, 403, 404, 405), "%s %s -> %s" % (method, path, status))
                self.assertNotIn(b"desk-1", raw, "%s %s leaked backend data" % (method, path))
                self.assertNotIn(b"Screenbox dashboard", raw, "%s %s reached the upstream dashboard" % (method, path))
        status, _ = self.raw("POST", "/mcp/../api/create", headers={"Content-Type": "application/json"}, body=b'{"id": "pwned"}')
        self.assertIn(status, (400, 401, 404))
        self.assertNotIn("pwned", self.stack.fake.desktops)
        self.assertEqual(len(self.stack.fake.calls), before, "nothing was forwarded")

    def test_parallel_wrong_logins_cannot_exceed_the_limit(self):
        codes = []

        def guess(i):
            codes.append(Browser(self.stack.base).login("parallel-wrong-password-%d" % i)[0])
        threads = [threading.Thread(target=guess, args=(i,)) for i in range(14)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(codes.count(401), 5, codes)
        self.assertGreaterEqual(codes.count(429), 9, codes)

    def test_public_share_links_are_blocked(self):
        browser = self.stack.operator()
        for path in ("/s/abc", "/share-vnc/abc", "/api/share", "/api/desktop/share/validate?token=x"):
            status, _, raw = browser.request("GET", path)
            self.assertEqual(status, 403, path)
            self.assertNotIn(b"PUBLIC SHARE PAGE", raw)


class Lifecycle(Base):
    def test_create_shows_progress_and_gives_a_scoped_agent_key_once(self):
        browser = self.stack.operator()
        status, job = browser.json("POST", "/lab/api/desktops", {"id": "desk-1", "label": "Primo desktop"})
        self.assertEqual(status, 202)
        self.assertEqual(len(job["stages"]), 4)
        done = browser.wait_job(job)
        self.assertEqual(done["state"], "done", done)
        key = done["result"]["agent_key"]
        self.assertTrue(key)
        status, overview = browser.json("GET", "/lab/api/overview")
        desk = overview["desktops"][0]
        self.assertEqual((desk["id"], desk["state"], desk["scoped"], desk["label"]), ("desk-1", "running", True, "Primo desktop"))
        self.assertEqual(desk["resource_type_label"], "Desktop in container Docker")
        self.assertEqual(overview["vms"][0]["resource_type_label"], "VM Proxmox (QEMU)")
        self.assertEqual(self.stack.fake.assign, {"desk-1": "d-desk-1"})
        self.assertNotIn(key, json.dumps(overview), "the key is never listed again")
        with open(os.path.join(self.stack.dir, "pal", "gateway.db"), "rb") as fh:
            self.assertNotIn(key.encode(), fh.read(), "only a hash of the key is stored")
        self.assertEqual(browser.json("POST", "/lab/api/desktops", {"id": "desk-1"})[0], 409)
        self.assertEqual(browser.json("POST", "/lab/api/desktops", {"id": "Bad Name!"})[0], 400)

    def test_stop_keeps_disk_and_drops_memory_then_start(self):
        browser = self.stack.operator()
        agent = self.stack.agent(self.stack.create(browser, "desk-1"))
        self.assertFalse(agent.call("desktop_shell", {"desktop_id": "desk-1", "command": "echo marker-42 > ~/workspace/m.txt"})[0])
        self.assertFalse(agent.call("desktop_shell", {"desktop_id": "desk-1", "command": "echo ram-only > /tmp/scratch.txt"})[0])
        status, data = browser.json("POST", "/lab/api/desktops/desk-1/stop", {})
        self.assertEqual(status, 200)
        self.assertIn("RAM NON viene conservata", data["meaning"])
        self.assertEqual(browser.json("GET", "/lab/api/overview")[1]["desktops"][0]["state"], "stopped")
        self.assertTrue(agent.call("desktop_shell", {"desktop_id": "desk-1", "command": "cat ~/workspace/m.txt"})[0], "a stopped desktop takes no commands")
        self.assertEqual(browser.json("POST", "/lab/api/desktops/desk-1/start", {})[0], 200)
        self.assertEqual(stdout_of(agent.call("desktop_shell", {"desktop_id": "desk-1", "command": "cat ~/workspace/m.txt"})[1]), "marker-42")
        self.assertEqual(stdout_of(agent.call("desktop_shell", {"desktop_id": "desk-1", "command": "cat /tmp/scratch.txt"})[1]), "ram-only",
                         "the container file system is disk too: it survives a stop")

    def test_export_then_reset_to_clean_baseline_keeps_the_export_and_the_key(self):
        browser = self.stack.operator()
        key = self.stack.create(browser, "desk-1")
        agent = self.stack.agent(key)
        agent.call("desktop_shell", {"desktop_id": "desk-1", "command": "echo keep-me > ~/workspace/report.txt"})
        self.assertEqual(browser.json("POST", "/lab/api/desktops/desk-1/reset", {"confirm": "wrong"})[0], 400)
        status, job = browser.json("POST", "/lab/api/desktops/desk-1/reset", {"confirm": "desk-1", "export_first": True})
        self.assertEqual(status, 202)
        done = browser.wait_job(job)
        self.assertEqual(done["state"], "done", done)
        self.assertIn("No such file", agent.call("desktop_shell", {"desktop_id": "desk-1", "command": "cat ~/workspace/report.txt"})[1], "the desktop is clean")
        exports = browser.json("GET", "/lab/api/overview")[1]["exports"]
        self.assertEqual(len(exports), 1)
        self.assertEqual(exports[0]["note"], "prima del reset")
        status, _, raw = browser.request("GET", "/lab/api/exports/" + exports[0]["name"])
        self.assertEqual(status, 200)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            self.assertEqual(tar.extractfile("workspace/report.txt").read().decode().strip(), "keep-me")
        self.assertEqual(self.stack.fake.assign, {"desk-1": "d-desk-1"}, "the desktop is still assigned to its own agent")
        self.assertFalse(agent.call("desktop_shell", {"desktop_id": "desk-1", "command": "echo still-works"})[0], "same key after reset")
        self.assertEqual(browser.request("DELETE", "/lab/api/exports/" + exports[0]["name"])[0], 200)
        self.assertEqual(browser.request("GET", "/lab/api/exports/" + exports[0]["name"])[0], 404)
        status, _, raw = browser.request("GET", "/lab/api/exports/..%2f..%2fgateway.db")
        self.assertEqual(status, 400, "an encoded path separator is refused outright")
        self.assertNotIn(b"SQLite", raw)

    def test_destroy_removes_desktop_data_and_key(self):
        browser = self.stack.operator()
        key = self.stack.create(browser, "desk-1")
        status, job = browser.json("POST", "/lab/api/desktops/desk-1/destroy", {"confirm": "desk-1"})
        self.assertEqual(browser.wait_job(job)["state"], "done")
        self.assertEqual(self.stack.fake.desktops, {})
        self.assertEqual(self.stack.fake.agents, {})
        with self.assertRaises(McpError) as ctx:
            self.stack.agent(key)
        self.assertEqual(ctx.exception.status, 401)

    def test_rotate_key_invalidates_the_old_one(self):
        browser = self.stack.operator()
        old = self.stack.create(browser, "desk-1")
        status, data = browser.json("POST", "/lab/api/desktops/desk-1/rotate-key", {})
        self.assertEqual(status, 200)
        self.assertNotEqual(data["agent_key"], old)
        with self.assertRaises(McpError):
            self.stack.agent(old)
        self.assertFalse(self.stack.agent(data["agent_key"]).call("desktop_shell", {"desktop_id": "desk-1", "command": "echo ok"})[0])


class Capacity(Base):
    max_desktops = 2

    def test_two_desktops_run_at_once_and_the_limit_is_clear(self):
        browser = self.stack.operator()
        self.stack.create(browser, "desk-a")
        self.stack.create(browser, "desk-b")
        states = {d["id"]: d["state"] for d in browser.json("GET", "/lab/api/overview")[1]["desktops"]}
        self.assertEqual(states, {"desk-a": "running", "desk-b": "running"})
        status, job = browser.json("POST", "/lab/api/desktops", {"id": "desk-c"})
        done = browser.wait_job(job)
        self.assertEqual(done["state"], "failed")
        self.assertIn("Limite raggiunto: 2 desktop attivi su 2", done["error"])


class AgentScope(Base):
    def setUp(self):
        super().setUp()
        self.browser = self.stack.operator()
        self.key_a = self.stack.create(self.browser, "desk-a")
        self.key_b = self.stack.create(self.browser, "desk-b")
        self.a = self.stack.agent(self.key_a)
        self.b = self.stack.agent(self.key_b)

    def forbidden(self, client, tool, args):
        with self.assertRaises(McpError) as ctx:
            client.call(tool, args)
        self.assertEqual(ctx.exception.status, 403, ctx.exception)
        self.assertIn("forbidden", ctx.exception.body)

    def test_agent_controls_its_own_desktop(self):
        self.assertEqual(stdout_of(self.a.call("desktop_shell", {"desktop_id": "desk-a", "command": "id -un"})[1]), "screenbox")
        self.assertEqual(self.a.call("desktop_screenshot", {"desktop_id": "desk-a"})[2][1]["type"], "image")

    def test_agent_cannot_reach_another_desktop_by_any_tool(self):
        self.a.call("desktop_shell", {"desktop_id": "desk-a", "command": "echo secret-of-a > ~/workspace/a.txt"})
        before = len(self.stack.fake.calls)
        for tool, args in (("desktop_shell", {"desktop_id": "desk-a", "command": "cat ~/workspace/a.txt"}),
                           ("desktop_file", {"desktop_id": "desk-a", "action": "download", "path": "/home/screenbox/workspace/a.txt"}),
                           ("desktop_screenshot", {"desktop_id": "desk-a"}), ("desktop_type", {"desktop_id": "desk-a", "text": "x"}),
                           ("desktop_click", {"desktop_id": "desk-a", "x": 1, "y": 1}), ("screenbox_logs", {"desktop_id": "desk-a"}),
                           ("desktop_manage", {"action": "status", "desktop_id": "desk-a"}), ("desktop_shell", {"command": "id"}),
                           ("desktop_batch", {"desktop_id": "desk-a", "actions": "[]"})):
            self.forbidden(self.b, tool, args)
        self.assertEqual(len(self.stack.fake.calls), before, "refused calls never reach the backend")
        denied = [a for a in self.stack.gateway.store.audit_tail() if a["action"] == "mcp-denied"]
        self.assertEqual(len(denied), 9, "every refusal is recorded")

    def test_lifecycle_identity_and_overview_tools_are_operator_only(self):
        for tool, args in (("desktop_manage", {"action": "create", "desktop_id": "desk-z"}), ("desktop_manage", {"action": "destroy", "desktop_id": "desk-a"}),
                           ("desktop_manage", {"action": "register", "agent_id": "x"}), ("desktop_manage", {"action": "list"}),
                           ("desktop_manage", {"action": "snapshot_restore", "desktop_id": "desk-a"}), ("screenbox_info", {}),
                           ("desktop_compile_knowledge", {"desktop_id": "desk-a"}), ("made_up_tool", {})):
            self.forbidden(self.a, tool, args)
        names = [t["name"] for t in self.a.list_tools()]
        self.assertIn("desktop_screenshot", names)
        self.assertNotIn("screenbox_info", names)

    def test_every_known_tool_is_refused_on_another_desktop(self):
        """Every tool name the upstream server lists, plus the ones the policy knows, called on the other desktop."""
        names = sorted(set(fake_screenbox.TOOLS) | set(policy.DESKTOP_TOOLS) | {"desktop_manage", "desktop_wait_stable", "desktop_wait_change"})
        before = len(self.stack.fake.calls)
        for name in names:
            if name in policy.GLOBAL_TOOLS:
                continue
            self.forbidden(self.b, name, {"desktop_id": "desk-a", "action": "status"})
        self.assertEqual(len(self.stack.fake.calls), before)
        self.assertGreaterEqual(len(names), 20)

    def post_mcp(self, key, body, session=None):
        headers = {"Content-Type": "application/json", "X-API-Key": key, "Accept": "application/json, text/event-stream"}
        if session:
            headers["Mcp-Session-Id"] = session
        req = urllib.request.Request(self.stack.base + "/mcp", method="POST", data=body if isinstance(body, bytes) else json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode()

    def test_a_session_belongs_to_the_key_that_opened_it(self):
        self.assertTrue(self.a.session_id and self.b.session_id, "the backend hands out session ids")
        call = {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}
        self.assertEqual(self.post_mcp(self.key_a, call, self.a.session_id)[0], 200)
        before = len(self.stack.fake.mcp_bodies)
        self.assertEqual(self.post_mcp(self.key_b, call, self.a.session_id)[0], 404, "B cannot ride on A's session")
        self.assertEqual(self.post_mcp(self.key_a, call, "sess-made-up")[0], 404)
        for method in ("GET", "DELETE"):
            req = urllib.request.Request(self.stack.base + "/mcp", method=method, headers={"X-API-Key": self.key_b, "Mcp-Session-Id": self.a.session_id})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=20)
            self.assertEqual(ctx.exception.code, 404, method)
        self.assertEqual(len(self.stack.fake.mcp_bodies), before, "nothing with a foreign session reached the backend")

    def test_repeated_headers_and_rotated_keys_do_not_carry_a_session(self):
        before = len(self.stack.fake.mcp_bodies)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        for repeated in ("Mcp-Session-Id", "X-API-Key", "Accept"):
            conn = http.client.HTTPConnection("127.0.0.1", self.stack.gw_port, timeout=10)
            conn.putrequest("POST", "/mcp")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
            values = {"Mcp-Session-Id": (self.b.session_id, self.a.session_id), "X-API-Key": (self.key_b, self.key_a),
                      "Accept": ("application/json", "text/event-stream")}[repeated]
            if repeated != "X-API-Key":
                conn.putheader("X-API-Key", self.key_b)
            conn.putheader(repeated, values[0])
            conn.putheader(repeated, values[1])
            conn.endheaders(body.encode())
            self.assertEqual(conn.getresponse().status, 400, "a repeated %s header is refused" % repeated)
            conn.close()
        self.assertEqual(len(self.stack.fake.mcp_bodies), before, "nothing reached the backend")
        old_session = self.a.session_id
        status, data = self.browser.json("POST", "/lab/api/desktops/desk-a/rotate-key", {})
        self.assertEqual(status, 200)
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        self.assertEqual(self.post_mcp(data["agent_key"], call, old_session)[0], 404, "a session does not survive a key change")
        self.assertEqual(self.post_mcp(data["agent_key"], call)[0], 200)

    def test_odd_types_and_nested_batches_are_refused_or_normalized(self):
        before = len(self.stack.fake.mcp_bodies)
        for params in ({"name": ["desktop_shell"], "arguments": {"desktop_id": "desk-b"}},
                       {"name": {"x": 1}, "arguments": {}},
                       {"name": "desktop_manage", "arguments": {"action": ["status"], "desktop_id": "desk-b"}},
                       {"name": "desktop_manage", "arguments": {"action": {"a": 1}, "desktop_id": "desk-b"}},
                       {"name": "desktop_batch", "arguments": {"desktop_id": "desk-b", "actions": '[{"action": "x", "desktop_id": "desk-b", "desktop_id": "desk-a"}]'}}):
            status, raw = self.post_mcp(self.key_b, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
            self.assertEqual(status, 403, "%r -> %s %s" % (params, status, raw[:80]))
        self.assertEqual(len(self.stack.fake.mcp_bodies), before)
        loose = '[ {"action":"click",   "x":1, "y":2} ]'
        status, _ = self.post_mcp(self.key_b, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                              "params": {"name": "desktop_batch", "arguments": {"desktop_id": "desk-b", "actions": loose}}})
        self.assertEqual(status, 200)
        sent = json.loads(self.stack.fake.mcp_bodies[-1])["params"]["arguments"]["actions"]
        self.assertEqual(sent, '[{"action": "click", "x": 1, "y": 2}]', "the batch text is re-encoded before it is forwarded")

    def test_malformed_and_ambiguous_requests_are_refused_before_the_backend(self):
        before = len(self.stack.fake.mcp_bodies)
        duplicate = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "desktop_shell", ' \
                    b'"arguments": {"desktop_id": "desk-b", "command": "id", "desktop_id": "desk-a"}}}'
        self.assertEqual(self.post_mcp(self.key_b, duplicate)[0], 400, "a repeated key is refused: parsers disagree on which copy wins")
        for params in ("text", ["a"], 5, {"name": 7}, {"name": "desktop_shell", "arguments": "desk-a"}, {"name": "desktop_shell", "arguments": ["desk-a"]}):
            status, raw = self.post_mcp(self.key_b, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
            self.assertEqual(status, 403, "params %r -> %s %s" % (params, status, raw[:80]))
        self.assertEqual(self.post_mcp(self.key_b, b"not json")[0], 400)
        self.assertEqual(len(self.stack.fake.mcp_bodies), before)
        spaced = b'{ "jsonrpc":"2.0",  "id":3, "method":"tools/call", "params":{"name":"desktop_shell","arguments":{"desktop_id":"desk-b","command":"echo ok"}} }'
        self.assertEqual(self.post_mcp(self.key_b, spaced)[0], 200)
        self.assertEqual(json.loads(self.stack.fake.mcp_bodies[-1])["params"]["arguments"]["desktop_id"], "desk-b")
        self.assertNotIn("  ", self.stack.fake.mcp_bodies[-1], "the backend gets the checked encoding, not the caller's bytes")

    def test_only_agent_keys_open_the_agent_endpoint(self):
        for key in (None, "not-a-key", TOKEN):
            with self.assertRaises(McpError) as ctx:
                self.stack.agent(key)
            self.assertEqual(ctx.exception.status, 401, "key %r" % (key and key[:6]))
        req = urllib.request.Request(self.stack.base + "/mcp?token=" + self.key_a, method="POST", data=b"{}", headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 400, "a key in the URL is refused")

    def test_agent_key_is_not_an_operator_session(self):
        browser = Browser(self.stack.base)
        for path in ("/lab/api/overview", "/view?id=desk-a", "/vnc/desk-a", "/lab/api/desktops/desk-b/screenshot"):
            status, _, _ = browser.request("GET", path, headers={"X-API-Key": self.key_a, "Authorization": "Bearer " + self.key_a})
            self.assertEqual(status, 401, path)

    def test_batch_with_one_forbidden_call_is_refused_whole(self):
        payload = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "desktop_shell", "arguments": {"desktop_id": "desk-b", "command": "id"}}},
                   {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "desktop_file", "arguments": {"desktop_id": "desk-b", "action": "list"}}},
                   {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "desktop_screenshot", "arguments": {"desktop_id": "desk-a"}}},
                   {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}]
        req = urllib.request.Request(self.stack.base + "/mcp", method="POST", data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json", "X-API-Key": self.key_b})
        before = len(self.stack.fake.calls)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req)
        self.assertEqual(ctx.exception.code, 403)
        self.assertEqual(len(self.stack.fake.calls), before)

    def test_deterministic_agent_demo_is_visible_to_the_human_viewer(self):
        marker = "marker-%d" % int(time.time())
        page = "<html><body><h1 id=t>before</h1><form><input id=i autofocus></form></body></html>"
        import base64
        self.a.call("desktop_file", {"desktop_id": "desk-a", "action": "upload", "path": "/home/screenbox/workspace/demo.html",
                                     "content_base64": base64.b64encode(page.encode()).decode()})
        self.a.call("desktop_chrome", {"desktop_id": "desk-a", "action": "navigate", "url": "file:///home/screenbox/workspace/demo.html"})
        status, _, before = self.browser.request("GET", "/lab/api/desktops/desk-a/screenshot")
        self.a.call("desktop_type", {"desktop_id": "desk-a", "text": marker})
        self.a.call("desktop_key", {"desktop_id": "desk-a", "keys": "Return"})
        self.assertIn("RECEIVED " + marker, self.a.call("desktop_chrome", {"desktop_id": "desk-a", "action": "page_read"})[1])
        status, _, after = self.browser.request("GET", "/lab/api/desktops/desk-a/screenshot")
        self.assertNotEqual(before, after, "the operator's view of the screen changed")
        _, _, other = self.browser.request("GET", "/lab/api/desktops/desk-b/screenshot")
        self.assertNotEqual(after, other, "desk-b is a different session")


class ViewerProxy(Base):
    def test_operator_sees_the_stream_and_upstream_cookie_is_stripped(self):
        browser = self.stack.operator()
        self.stack.create(browser, "desk-1")
        status, headers, raw = browser.request("GET", "/view?id=desk-1")
        self.assertEqual(status, 200)
        self.assertIn(b"/vnc/desk-1", raw)
        self.assertNotIn("sb_token", browser.cookies, "the admin token cookie of the upstream dashboard never reaches the browser")
        self.assertNotIn(TOKEN.encode(), raw)
        self.assertEqual(browser.request("GET", "/lab/view/desk-1", html=True)[0], 200)

        async def watch(cookie, origin=None):
            headers = {"Cookie": cookie}
            if origin:
                headers["Origin"] = origin
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(self.stack.base.replace("http", "ws") + "/vnc/desk-1", headers=headers) as ws:
                    first = (await ws.receive(timeout=5)).data
                    await ws.send_str("click")
                    second = (await ws.receive(timeout=5)).data
                    return first, second
        cookie = "%s=%s" % (COOKIE, browser.cookies[COOKIE])
        first, second = self.stack._run(watch(cookie))
        self.assertEqual(first, "color:#1b2b44")
        self.assertEqual(second, "color:#ff6d00", "input from the human viewer reaches the same desktop session")
        with self.assertRaises(aiohttp.WSServerHandshakeError) as ctx:
            self.stack._run(watch("%s=%s" % (COOKIE, "forged-session")))
        self.assertEqual(ctx.exception.status, 401)
        with self.assertRaises(aiohttp.WSServerHandshakeError) as ctx:
            self.stack._run(watch(cookie, origin="http://evil.example"))
        self.assertEqual(ctx.exception.status, 403, "another website cannot open the stream with the operator's cookie")

    def test_desktop_created_outside_the_console_is_adopted_and_scoped(self):
        browser = self.stack.operator()
        self.assertEqual(browser.json("POST", "/api/create", {"id": "outside"})[0], 200)
        deadline = time.time() + 5
        while time.time() < deadline and self.stack.fake.assign.get("outside") != "d-outside":
            time.sleep(0.1)
        self.assertEqual(self.stack.fake.assign.get("outside"), "d-outside", "no desktop stays shared between agents")
        desk = [d for d in browser.json("GET", "/lab/api/overview")[1]["desktops"] if d["id"] == "outside"][0]
        self.assertTrue(desk["scoped"])


class RestartKeepsStateAndAccess(Base):
    def test_gateway_restart(self):
        browser = self.stack.operator()
        key = self.stack.create(browser, "desk-1")
        self.stack.agent(key).call("desktop_shell", {"desktop_id": "desk-1", "command": "echo persisted > ~/workspace/p.txt"})
        self.stack.stop_gateway()
        self.stack.start_gateway()
        browser.base = self.stack.base
        status, overview = browser.json("GET", "/lab/api/overview")
        self.assertEqual(status, 200, "the operator session survives a restart")
        self.assertEqual([(d["id"], d["scoped"], d["has_agent_key"]) for d in overview["desktops"]], [("desk-1", True, True)])
        self.assertEqual(stdout_of(self.stack.agent(key).call("desktop_shell", {"desktop_id": "desk-1", "command": "cat ~/workspace/p.txt"})[1]), "persisted")
        self.assertEqual(Browser(self.stack.base).login(PASSWORD_NEW)[0], 200)

    def test_backend_down_is_reported_not_hidden(self):
        browser = self.stack.operator()
        self.stack._run(self.stack.fake_runner.cleanup())
        status, overview = browser.json("GET", "/lab/api/overview")
        self.assertEqual(status, 200)
        self.assertFalse(overview["backend_ok"])
        self.stack.fake_runner, _ = self.stack._serve(fake_screenbox.create_app(TOKEN))


class HealthCommands(Base):
    def test_health_checks_use_the_real_listener(self):
        os.environ["PAL_DATA"] = os.path.join(self.stack.dir, "pal")
        self.addCleanup(os.environ.pop, "PAL_DATA", None)
        admin.BASE = self.stack.base
        admin.HEALTH_KEY_FILE = os.path.join(self.stack.dir, "pal", "health-agent.key")
        out = io.StringIO()
        real, sys.stdout = sys.stdout, out
        try:
            self.assertEqual(admin.main(["ensure-desktop", "desk-1"]), 0)
            self.assertEqual(admin.main(["ensure-desktop", "desk-1"]), 0)
            code = admin.main(["health", "all"])
            admin.main(["health", "inventory"])
            admin.main(["operator-status"])
        finally:
            sys.stdout = real
        text = out.getvalue()
        self.assertEqual(code, 0, text)
        for name in ("backend", "agent", "frontend", "desktop", "viewer"):
            self.assertIn("PAL_HEALTH %s ok" % name, text)
        self.assertIn("PAL_DESKTOP desk-1 created", text)
        self.assertIn("PAL_DESKTOP desk-1 kept", text)
        self.assertIn("Desktop in container Docker nella VM pal-app, agente assegnato", text)
        self.assertIn("state=initial-password", text)
        self.assertEqual(len(self.stack.fake.desktops), 1)


class AcceptanceScript(Base):
    """The acceptance test itself, run against the fake. It must pass here and must be able to fail."""

    def run_acceptance(self, lab_gateway="10.77.0.1"):
        os.environ.update({"PAL_DATA": os.path.join(self.stack.dir, "pal"), "PAL_UPSTREAM_API": "http://127.0.0.1:%d" % self.stack.fake_port,
                           "SCREENBOX_API_TOKEN": TOKEN})
        if lab_gateway:
            os.environ["PAL_LAB_GATEWAY"] = lab_gateway
        for name in ("PAL_DATA", "PAL_UPSTREAM_API", "SCREENBOX_API_TOKEN", "PAL_LAB_GATEWAY"):
            self.addCleanup(os.environ.pop, name, None)
        admin.BASE = self.stack.base
        acceptance.RESULTS.clear()
        # In the fixture there is no Docker network to resolve names on. The addresses are supplied instead.
        original = acceptance.control_plane_targets
        acceptance.control_plane_targets = lambda: [("172.31.0.2", 2375, "Docker API proxy"), ("172.31.0.3", 8080, "backend on the control network")]
        self.addCleanup(setattr, acceptance, "control_plane_targets", original)
        out = io.StringIO()
        real, sys.stdout = sys.stdout, out
        try:
            code = acceptance.main()
        finally:
            sys.stdout = real
        return code, out.getvalue()

    def test_all_checks_pass_and_disposable_desktops_are_removed(self):
        code, text = self.run_acceptance()
        self.assertEqual(code, 0, text)
        for name in ("agent.control", "viewer.takeover", "viewer.same_session", "concurrency", "persistence.stop", "isolation.scope",
                     "isolation.network", "isolation.volume", "reset.clean"):
            self.assertIn("PAL_ACCEPT %s PASS" % name, text)
        self.assertIn("PAL_ACCEPT_RESULT pass=10 fail=0", text)
        self.assertEqual(self.stack.fake.desktops, {}, "no leftover desktop")
        self.assertEqual(self.stack.gateway.store.exports(), [], "no leftover export")

    def test_too_few_free_slots_stops_before_creating_anything(self):
        for name in ("busy-1", "busy-2"):
            self.stack.fake.desktops[name] = dict({"state": "running", "label": "", "created_at": 0, "home": {}},
                                                  **self.stack.fake.fresh_container())
        code, text = self.run_acceptance()
        self.assertEqual(code, 1, text)
        self.assertIn("PAL_ACCEPT setup.capacity FAIL the test needs 2 free desktop slots; 2 of 3 are running", text)
        self.assertNotIn("setup.create", text)
        self.assertEqual(sorted(self.stack.fake.desktops), ["busy-1", "busy-2"], "nothing created")

    def test_scope_check_fails_when_the_policy_is_removed(self):
        original = policy.check_payload
        policy.check_payload = lambda desktop_id, payload: (True, [])
        self.stack.fake.assign_enforced = False
        try:
            code, text = self.run_acceptance()
        finally:
            policy.check_payload = original
        self.assertEqual(code, 1, text)
        self.assertIn("PAL_ACCEPT isolation.scope FAIL", text)

    def test_network_check_fails_when_the_docker_api_is_reachable(self):
        self.stack.fake.open_targets = {"172.31.0.2:2375"}
        code, text = self.run_acceptance()
        self.assertEqual(code, 1, text)
        self.assertIn("PAL_ACCEPT isolation.network FAIL", text)
        self.assertIn("OPEN 172.31.0.2:2375", text)

    def test_network_check_fails_when_it_cannot_probe_the_lab(self):
        os.environ.pop("PAL_LAB_GATEWAY", None)
        code, text = self.run_acceptance(lab_gateway=None)
        self.assertEqual(code, 1, text)
        self.assertIn("PAL_ACCEPT isolation.network FAIL", text)
        self.assertIn("PAL_LAB_GATEWAY is not set", text)

    def test_network_check_fails_when_egress_is_not_as_configured(self):
        os.environ["PAL_DESKTOP_EGRESS"] = "none"
        self.addCleanup(os.environ.pop, "PAL_DESKTOP_EGRESS", None)
        code, text = self.run_acceptance()
        self.assertEqual(code, 1, text)
        self.assertIn("outbound Internet up, expected down", text)

    def test_takeover_check_fails_when_operator_input_does_not_arrive(self):
        async def swallow(request):
            from aiohttp import web as _web
            return _web.json_response({"ok": True})
        original = self.stack.fake.dash_api

        async def dash_api(request):
            if request.path == "/api/input":
                return await swallow(request)
            return await original(request)
        self.stack.fake.swallow_input = True
        code, text = self.run_acceptance()
        self.assertEqual(code, 1, text)
        self.assertIn("PAL_ACCEPT viewer.takeover FAIL", text)


class PolicyUnit(unittest.TestCase):
    def test_default_is_deny(self):
        self.assertIsNone(policy.check_call("a", "desktop_shell", {"desktop_id": "a", "command": "id"}))
        self.assertIsNotNone(policy.check_call("a", "desktop_shell", {"desktop_id": "b"}))
        self.assertIsNotNone(policy.check_call("a", "desktop_shell", {}))
        self.assertIsNotNone(policy.check_call("a", "desktop_shell", None))
        self.assertIsNotNone(policy.check_call("a", "desktop_manage", {"action": "create", "desktop_id": "a"}))
        self.assertIsNone(policy.check_call("a", "desktop_manage", {"action": "status", "desktop_id": "a"}))
        self.assertIsNotNone(policy.check_call("a", "brand_new_upstream_tool", {"desktop_id": "a"}))
        self.assertIsNotNone(policy.check_message("a", {"method": "resources/read", "id": 1}))
        self.assertIsNone(policy.check_message("a", {"method": "notifications/initialized"}))
        self.assertEqual(policy.check_payload("a", [])[0], False)
        self.assertEqual(policy.check_payload("a", "junk")[0], False)

    def test_a_batch_cannot_name_another_desktop_at_any_depth(self):
        def batch(actions):
            return policy.check_call("a", "desktop_batch", {"desktop_id": "a", "actions": actions})
        self.assertIsNone(batch('[{"action": "click", "x": 1, "y": 2}, {"action": "type", "text": "hi"}]'))
        self.assertIsNone(batch([{"action": "key", "keys": "Return"}]))
        self.assertIsNone(batch(""))
        self.assertIsNotNone(batch('[{"action": "shell", "desktop_id": "b", "command": "id"}]'))
        self.assertIsNotNone(batch([{"action": "x", "params": {"desktop_id": "b"}}]))
        self.assertIsNotNone(batch([{"action": "batch", "actions": json.dumps([{"desktop_id": "b"}])}]))
        self.assertIsNotNone(batch("not json at all"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
