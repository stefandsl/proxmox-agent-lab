"""Guest channel: console <- pal-guest agent in the VM -> agent-desktop / shell. Evidence level: PASS (fixture),
and on Windows hosts PASS (real tool) for the PowerShell agent with the real agent-desktop 1.3.1."""

import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tests"))

import test_computers_console as tcc  # noqa: E402  (skips when aiohttp is missing)
import test_gateway as tg  # noqa: E402
from palgw.guest import create_guest_app  # noqa: E402
from palgw.keys import COMPUTERS_KEY  # noqa: E402

LINUX_AGENT = os.path.join(REPO, "guest-tools", "linux", "pal-guest.py")
WINDOWS_AGENT = os.path.join(REPO, "guest-tools", "windows", "pal-guest.ps1")
FAKE_AD = os.path.join(REPO, "tests", "fake_agent_desktop.py")
REAL_AD = os.path.join(REPO, "tmp", "agent-desktop", "agent-desktop.exe")
TLS_CERT = os.path.join(REPO, "tests", "data", "fake-pve-cert.pem")  # test-only pair, CN and SAN 127.0.0.1
TLS_KEY = os.path.join(REPO, "tests", "data", "fake-pve-key.pem")
_UNVERIFIED = ssl._create_unverified_context()  # the tests talk to the guest port like a client without the pin


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class GuestStack(tcc.ComputerStack):
    def config(self):
        if not hasattr(self, "guest_port"):
            self.guest_port = free_port()
        config = tcc.ComputerStack.config(self)
        config.guest_url = "https://127.0.0.1:%d" % self.guest_port
        config.guest_tls_cert, config.guest_tls_key = TLS_CERT, TLS_KEY
        return config

    def start_gateway(self):
        tcc.ComputerStack.start_gateway(self)
        hub = self.gw_app[COMPUTERS_KEY].hub
        self.guest_app = create_guest_app(hub)

        async def go():
            from aiohttp import web
            runner = web.AppRunner(self.guest_app, access_log=None)
            await runner.setup()
            from palgw.computers import guest_tls_context
            await web.TCPSite(runner, "127.0.0.1", self.guest_port, ssl_context=guest_tls_context(TLS_CERT, TLS_KEY)).start()
            return runner
        self.guest_runner = self._run(go())

    def stop_gateway(self):
        self._run(self.guest_runner.cleanup())
        tcc.ComputerStack.stop_gateway(self)

    def close(self):
        try:
            self._run(self.guest_runner.cleanup())
        finally:
            tcc.ComputerStack.close(self)


def guest_post(port, path, body, token=None, method="POST"):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request("https://127.0.0.1:%d%s" % (port, path), data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=40, context=_UNVERIFIED) as answer:
            return answer.status, json.loads(answer.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, {}


class Base(unittest.TestCase):
    def setUp(self):
        self.stack = GuestStack()
        self.addCleanup(self.stack.close)
        self.browser = self.stack.operator()
        self.ctl = self.stack.ctl
        self.hub = self.stack.gw_app[COMPUTERS_KEY].hub
        self.procs = []
        self.addCleanup(self._stop_agents)

    def _stop_agents(self):
        for proc in self.procs:
            proc.kill()
            proc.wait(10)
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()

    def create(self, computer_id="win-1"):
        status, job = self.browser.json("POST", "/lab/api/computers", {"id": computer_id, "type": "windows"})
        self.assertEqual(status, 202, job)
        done = self.browser.wait_job(job)
        self.assertEqual(done["state"], "done", done)
        return done["result"]["agent_key"]

    def token_file(self, computer_id):
        path = os.path.join(self.stack.dir, "token-%s" % computer_id)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(self.ctl.guests[computer_id]["token"] + "\n")
        return path

    def start_linux_agent(self, computer_id):
        env = dict(os.environ, PAL_GUEST_URL=self.ctl.guests[computer_id]["url"], PAL_GUEST_TOKEN_FILE=self.token_file(computer_id),
                   PAL_GUEST_PIN=self.ctl.guests[computer_id]["pin"],
                   PAL_GUEST_AGENT_DESKTOP=json.dumps([sys.executable, FAKE_AD]),
                   PAL_GUEST_SHELL=json.dumps([sys.executable, "-c"]))
        proc = subprocess.Popen([sys.executable, LINUX_AGENT], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(proc)
        self.wait_online(computer_id)
        return proc

    def wait_online(self, computer_id, seconds=30):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.hub.online(computer_id):
                return
            time.sleep(0.2)
        raise AssertionError("the guest agent of %s never came online" % computer_id)

    def mcp(self, key, method, params=None):
        body = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            body["params"] = params
        status, _, raw = tg.Browser(self.stack.base).request("POST", "/mcp", body, headers={"X-API-Key": key})
        return status, json.loads(raw)

    def tool(self, key, name, arguments):
        return self.mcp(key, "tools/call", {"name": name, "arguments": arguments})[1]


class Pinning(Base):
    def test_the_pin_reaches_the_controller(self):
        self.create("win-1")
        import hashlib
        with open(TLS_CERT, encoding="ascii") as fh:
            pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(fh.read())).hexdigest()
        self.assertEqual(self.ctl.guests["win-1"]["pin"], pin)
        self.assertTrue(self.ctl.guests["win-1"]["url"].startswith("https://"))

    def test_an_agent_with_another_pin_or_plain_http_never_connects(self):
        self.create("win-1")
        for url, pin in ((self.ctl.guests["win-1"]["url"], "0" * 64),
                         (self.ctl.guests["win-1"]["url"].replace("https://", "http://"), self.ctl.guests["win-1"]["pin"])):
            env = dict(os.environ, PAL_GUEST_URL=url, PAL_GUEST_PIN=pin, PAL_GUEST_TOKEN_FILE=self.token_file("win-1"),
                       PAL_GUEST_AGENT_DESKTOP=json.dumps([sys.executable, FAKE_AD]))
            proc = subprocess.Popen([sys.executable, LINUX_AGENT], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            self.procs.append(proc)
            time.sleep(4)
            self.assertFalse(self.hub.online("win-1"), (url, pin))
            proc.kill()
            proc.wait(10)
            if "0" * 64 == pin:
                self.assertIn(b"does not match the pin", proc.stderr.read())


class Tokens(Base):
    def test_each_computer_gets_its_own_token_and_only_its_hash_is_stored(self):
        self.create("win-1")
        self.create("win-2")
        one, two = self.ctl.guests["win-1"], self.ctl.guests["win-2"]
        self.assertTrue(one["token"].startswith("pg_") and two["token"].startswith("pg_"))
        self.assertNotEqual(one["token"], two["token"])
        self.assertEqual(one["url"], "https://127.0.0.1:%d" % self.stack.guest_port)
        with open(os.path.join(self.stack.dir, "pal", "gateway.db"), "rb") as fh:
            database = fh.read()
        self.assertNotIn(one["token"].encode(), database, "only the hash of the guest token is kept")

    def test_reset_replaces_the_token(self):
        self.create("win-1")
        old = self.ctl.guests["win-1"]["token"]
        status, job = self.browser.json("POST", "/lab/api/computers/win-1/reset", {"confirm": "win-1"})
        self.assertEqual(self.browser.wait_job(job)["state"], "done")
        new = self.ctl.guests["win-1"]["token"]
        self.assertNotEqual(old, new)
        self.assertEqual(guest_post(self.stack.guest_port, "/guest/v1/result", {"id": "x"}, old)[0], 401)
        self.assertEqual(guest_post(self.stack.guest_port, "/guest/v1/result", {"id": "x"}, new)[0], 404, "new token is accepted")

    def test_the_guest_port_serves_only_the_guest_channel(self):
        self.create("win-1")
        port = self.stack.guest_port
        self.assertEqual(guest_post(port, "/guest/v1/poll", {}, None)[0], 401)
        self.assertEqual(guest_post(port, "/guest/v1/poll", {}, "pg_not-a-real-token")[0], 401)
        self.assertEqual(guest_post(port, "/lab/api/login", {"username": "operator", "password": "x"})[0], 404)
        self.assertEqual(guest_post(port, "/mcp", {})[0], 404)
        self.assertEqual(guest_post(port, "/guest/v1/poll", None, None, method="GET")[0], 405)
        agent_key = self.stack.gateway.store.computers()["win-1"]
        self.assertTrue(agent_key, "the computer exists")


class LinuxAgent(Base):
    def test_desktop_and_shell_jobs_run_in_the_guest(self):
        key = self.create("win-1")
        status, listing = self.mcp(key, "tools/list")
        self.assertNotIn("desktop", [t["name"] for t in listing["result"]["tools"]], "offline guest: screen tools only")
        self.start_linux_agent("win-1")
        status, listing = self.mcp(key, "tools/list")
        self.assertIn("desktop", [t["name"] for t in listing["result"]["tools"]])
        self.assertIn("shell", [t["name"] for t in listing["result"]["tools"]])

        answer = self.tool(key, "desktop", {"command": "type", "args": ["@s1:e2"], "stdin": "ciao è \"quoted\""})
        self.assertFalse(answer["result"].get("isError"), answer)
        envelope = json.loads(answer["result"]["content"][0]["text"])
        self.assertEqual(envelope["data"]["argv"], ["type", "@s1:e2", "--stdin"])
        self.assertEqual(envelope["data"]["stdin"], "ciao è \"quoted\"")

        answer = self.tool(key, "desktop", {"command": "snapshot", "args": ["--app", "Text Editor", "-i", "--compact"]})
        self.assertEqual(json.loads(answer["result"]["content"][0]["text"])["data"]["argv"],
                         ["snapshot", "--app", "Text Editor", "-i", "--compact"], "an argument with a space stays one argument")

        answer = self.tool(key, "shell", {"command": "print(6 * 7)", "timeout_s": 20})
        self.assertEqual(answer["result"]["content"][0]["text"].strip(), "42")
        answer = self.tool(key, "shell", {"command": "import sys; print('bad', file=sys.stderr); sys.exit(4)"})
        self.assertTrue(answer["result"]["isError"])
        self.assertIn("exit 4", answer["result"]["content"][0]["text"])

        overview = self.browser.json("GET", "/lab/api/overview")[1]["computers"]["items"][0]
        self.assertTrue(overview["app_tools"])
        self.assertEqual(overview["guest"]["agent_desktop"], "agent-desktop 9.9.9-fake")

    def test_refused_before_reaching_the_guest(self):
        key = self.create("win-1")
        self.start_linux_agent("win-1")
        for arguments in ({"command": "sandbox", "args": ["list"]}, {"command": "screenshot"},
                          {"command": "snapshot", "args": ["--trace", "/tmp/x"]}, {"command": "snapshot", "args": ["--screenshot=/tmp/x.html"]},
                          {"command": "snapshot", "stdin": "x"}, {"command": "type", "args": ["@s1:e1", "--stdin"]},
                          {"command": "snapshot", "args": [1]}, {"command": "click", "args": ["@s1:e1"], "computer_id": "other"},
                          {"command": "batch", "args": ["[]"]}, {"command": "type", "args": ["@s1:e1"]},
                          {"command": "type", "args": ["@s1:e1", "secret text"], "stdin": "x"},
                          {"command": "clipboard-set", "args": ["secret"], "stdin": "x"},
                          {"command": "set-value", "args": ["@s1:e1", "--app", "x"], "stdin": "x"},
                          {"command": "type", "args": ["secret text"], "stdin": "x"},
                          {"command": "set-value", "args": ["@s1:e1 and more"], "stdin": "x"},
                          {"command": "type", "args": ["@s1:e1", "--session", "secret text"], "stdin": "x"},
                          {"command": "type", "args": ["@s1:e1", "--timeout-ms=soon"], "stdin": "x"},
                          {"command": "type", "args": ["@s1:e1", "--headed=secret"], "stdin": "x"},
                          {"command": "type", "args": ["@s1:e1\n"], "stdin": "x"},
                          {"command": "type", "args": ["@s1:e1", "--timeout-ms=5\n"], "stdin": "x"},
                          {"command": "type", "args": ["@s1:e1", "--session", "s1\n"], "stdin": "x"}):
            answer = self.tool(key, "desktop", arguments)
            self.assertEqual(answer.get("error", {}).get("code"), -32602, (arguments, answer))

    def test_a_failed_command_is_a_tool_error(self):
        key = self.create("win-1")
        proc = self.start_linux_agent("win-1")
        answer = self.tool(key, "desktop", {"command": "get", "args": ["@stale:e1", "text"]})
        self.assertTrue(answer["result"]["isError"], answer)
        self.assertIn("exit 3", answer["result"]["content"][0]["text"])
        self.assertIn("STALE_REF", answer["result"]["content"][0]["text"])
        answer = self.tool(key, "desktop", {"command": "status"})
        self.assertFalse(answer["result"].get("isError"))
        proc.kill()
        proc.wait(10)
        self.hub.seen["win-1"] = 0  # the agent is gone and missed its polls
        answer = self.tool(key, "desktop", {"command": "status"})
        self.assertTrue(answer["result"]["isError"])
        self.assertIn("offline", answer["result"]["content"][0]["text"])

    def test_one_computer_cannot_answer_for_another(self):
        self.create("win-1")
        self.create("win-2")
        token_one, token_two = self.ctl.guests["win-1"]["token"], self.ctl.guests["win-2"]["token"]
        import asyncio
        self.hub.seen["win-2"] = self.hub.clock()  # win-2 counts as online; no agent answers, the test does

        async def start_job():
            return asyncio.ensure_future(self.hub.run("win-2", "desktop", {"argv": ["status"], "stdin": None}, 20))
        task = self.stack._run(start_job())
        deadline = time.time() + 5
        while not self.hub.pending and time.time() < deadline:
            time.sleep(0.05)
        import hashlib
        generation_two = hashlib.sha256(token_two.encode()).hexdigest()
        (job_id, (owner, _)), = self.hub.pending.items()
        self.assertEqual(owner, generation_two, "the job belongs to win-2's current token")
        self.assertEqual(self.hub.queues[generation_two].qsize(), 1)
        self.assertEqual(list(self.hub.queues), [generation_two], "the job sits only in win-2's queue")
        answer = {"id": job_id, "exit": 0, "stdout": "forged", "stderr": ""}
        self.assertEqual(guest_post(self.stack.guest_port, "/guest/v1/result", answer, token_one)[0], 404)
        self.assertFalse(task.done(), "win-1's answer was not taken")
        answer["stdout"] = "real"
        self.assertEqual(guest_post(self.stack.guest_port, "/guest/v1/result", answer, token_two)[0], 200)

        async def result():
            return await task
        self.assertEqual(self.stack._run(result())["stdout"], "real")


class Generations(Base):
    def test_an_old_token_gets_nothing_after_a_reset(self):
        self.create("win-1")
        old = self.ctl.guests["win-1"]["token"]
        status, job = self.browser.json("POST", "/lab/api/computers/win-1/reset", {"confirm": "win-1"})
        self.assertEqual(self.browser.wait_job(job)["state"], "done")
        self.assertEqual(guest_post(self.stack.guest_port, "/guest/v1/poll", {}, old)[0], 401)
        self.assertEqual(guest_post(self.stack.guest_port, "/guest/v1/result", {"id": "x" * 24}, old)[0], 401)

    def test_expired_jobs_are_never_delivered_and_the_queue_is_bounded(self):
        import asyncio
        self.create("win-1")
        token = self.ctl.guests["win-1"]["token"]
        self.hub.seen["win-1"] = self.hub.clock()

        async def give_up_early():
            try:
                await self.hub.run("win-1", "shell", {"command": "late", "timeout_s": 1}, 0.2)
            except TimeoutError:
                return "timed out"
        self.assertEqual(self.stack._run(give_up_early()), "timed out")
        self.hub.seen["win-1"] = self.hub.clock()

        async def fill():
            tasks = [asyncio.ensure_future(self.hub.run("win-1", "shell", {"command": "n", "timeout_s": 1}, 30)) for _ in range(8)]
            await asyncio.sleep(0.1)
            try:
                await self.hub.run("win-1", "shell", {"command": "one too many", "timeout_s": 1}, 30)
            except Exception as err:  # noqa: BLE001
                busy = type(err).__name__
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            return busy
        self.assertEqual(self.stack._run(fill()), "GuestBusy")
        status, answer = guest_post(self.stack.guest_port, "/guest/v1/poll", {}, token)
        self.assertEqual(status, 200)
        self.assertEqual(answer["jobs"], [], "the timed-out and cancelled jobs are skipped, none is delivered late")


class FailedCreate(Base):
    def test_a_failed_create_leaves_no_record_and_no_token(self):
        self.ctl.fail_next_create = "clone failed"
        status, job = self.browser.json("POST", "/lab/api/computers", {"id": "win-1", "type": "windows"})
        self.assertEqual(self.browser.wait_job(job)["state"], "failed")
        self.assertIsNone(self.stack.gateway.store.computer("win-1"))
        token = self.ctl.guests["win-1"]["token"]
        self.assertEqual(guest_post(self.stack.guest_port, "/guest/v1/poll", {}, token)[0], 401)

    def test_a_create_that_fails_before_cloning_never_keeps_a_vm_that_exists(self):
        # Review round 2, round 1 #1: the VM existed already; this create never cloned, so no record may claim it.
        self.ctl.hidden_vm_appears = True
        status, job = self.browser.json("POST", "/lab/api/computers", {"id": "win-1", "type": "windows"})
        self.assertEqual(status, 202, job)
        self.assertEqual(self.browser.wait_job(job)["state"], "failed")
        self.assertIn("win-1", self.ctl.computers, "the VM is still on the node")
        self.assertIsNone(self.stack.gateway.store.computer("win-1"), "the console does not claim it")

    def test_a_lost_answer_keeps_the_record_of_a_vm_that_exists(self):
        # Review round 3, #2: the node made the VM but its answer was lost; the console must not drop its record.
        self.ctl.lose_create_answer = True
        status, job = self.browser.json("POST", "/lab/api/computers", {"id": "win-1", "type": "windows"})
        self.assertEqual(status, 202, job)
        self.assertEqual(self.browser.wait_job(job)["state"], "failed")
        self.assertIn("win-1", self.ctl.computers)
        self.assertIsNotNone(self.stack.gateway.store.computer("win-1"), "the record stays: the VM may be this create's")

    def test_a_name_the_node_already_has_is_refused(self):
        self.create("win-1")
        self.stack.gateway.store.remove_computer("win-1")  # the console lost its record; the VM is still on the node
        status, data = self.browser.json("POST", "/lab/api/computers", {"id": "win-1", "type": "windows"})
        self.assertEqual(status, 409, data)
        self.assertIsNone(self.stack.gateway.store.computer("win-1"))


@unittest.skipUnless(os.name == "nt" and os.path.isfile(REAL_AD) and shutil.which("powershell"),
                     "needs Windows, PowerShell and tmp/agent-desktop/agent-desktop.exe (agent-desktop 1.3.1)")
class WindowsAgentWithRealAgentDesktop(Base):
    def test_powershell_agent_runs_the_real_agent_desktop(self):
        key = self.create("win-1")
        env = dict(os.environ, PAL_GUEST_URL=self.ctl.guests["win-1"]["url"], PAL_GUEST_TOKEN_FILE=self.token_file("win-1"),
                   PAL_GUEST_PIN=self.ctl.guests["win-1"]["pin"], PAL_GUEST_AGENT_DESKTOP=REAL_AD)
        proc = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", WINDOWS_AGENT],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.procs.append(proc)
        self.wait_online("win-1", seconds=60)
        answer = self.tool(key, "desktop", {"command": "status"})
        self.assertFalse(answer["result"].get("isError"), answer)
        envelope = json.loads(answer["result"]["content"][0]["text"])
        self.assertEqual((envelope["ok"], envelope["data"]["platform"], envelope["data"]["version"]), (True, "windows", "1.3.1"))
        answer = self.tool(key, "desktop", {"command": "list-apps"})
        self.assertTrue(json.loads(answer["result"]["content"][0]["text"])["ok"], answer)
        answer = self.tool(key, "shell", {"command": "Write-Output (6*7); Write-Output 'a \"b\" c'", "timeout_s": 60})
        self.assertEqual(answer["result"]["content"][0]["text"].split(), ["42", "a", "\"b\"", "c"])
        self.assertEqual(self.hub.info["win-1"]["agent_desktop"], "agent-desktop 1.3.1")


if __name__ == "__main__":
    unittest.main()
