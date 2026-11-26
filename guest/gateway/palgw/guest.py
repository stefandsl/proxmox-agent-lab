"""Guest channel: the console side of the agent that runs inside each computer VM (docs/PLAN-AGENT-API.md 2.3).

The guest agent polls this channel; the console never connects into a VM. A second listener (port 8091) serves only
the two routes below, so nothing else of the console is reachable from the lab network.

  POST /guest/v1/poll    {"agent", "os", "agent_desktop"} -> {"jobs": [job]} after at most POLL_SECONDS
  POST /guest/v1/result  {"id", "exit", "stdout", "stderr"} -> {"ok": true}

Each computer has its own guest token (header `Authorization: Bearer <token>`). The console keeps only its hash.
A token reaches only the jobs of its own computer.
"""

import asyncio
import json
import secrets
import time

from aiohttp import web

POLL_SECONDS = 25
ONLINE_SECONDS = 40
MAX_RESULT_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_CHARS = 1024 * 1024
FAIL_WINDOW = 300
FAIL_LIMIT = 30


class GuestOffline(Exception):
    """The guest agent of the computer is not connected."""


class GuestHub:
    def __init__(self, store, clock=time.monotonic):
        self.store = store
        self.clock = clock
        self.seen = {}        # computer id -> monotonic time of the last poll
        self.info = {}        # computer id -> what the agent reported (os, versions)
        self.queues = {}      # computer id -> asyncio.Queue of jobs
        self.pending = {}     # job id -> (computer id, future)
        self.failures = {}    # source address -> recent failure times

    # ---- used by the console ------------------------------------------------------------------
    def online(self, computer_id):
        last = self.seen.get(computer_id)
        return last is not None and self.clock() - last <= ONLINE_SECONDS

    def forget(self, computer_id):
        """Drop everything about a computer (deleted, or its token replaced)."""
        self.seen.pop(computer_id, None)
        self.info.pop(computer_id, None)
        self.queues.pop(computer_id, None)
        for job_id, (owner, future) in list(self.pending.items()):
            if owner == computer_id:
                self.pending.pop(job_id, None)
                if not future.done():
                    future.set_exception(GuestOffline("the computer was reset or deleted"))

    async def run(self, computer_id, kind, payload, timeout):
        """Give one job to the computer's guest agent and wait for its answer {"exit", "stdout", "stderr"}."""
        if not self.online(computer_id):
            raise GuestOffline("the guest agent of this computer is offline")
        job_id = secrets.token_hex(12)
        future = asyncio.get_running_loop().create_future()
        self.pending[job_id] = (computer_id, future)
        job = dict(payload, id=job_id, kind=kind)
        await self.queues.setdefault(computer_id, asyncio.Queue()).put(job)
        try:
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            raise TimeoutError("no answer from the guest agent within %d s" % timeout) from None
        finally:
            self.pending.pop(job_id, None)

    def bind(self, computer_id):
        """The small object VmAgent uses for one computer: online() and run()."""
        hub = self

        class _Bound:
            def online(self):
                return hub.online(computer_id)

            async def run(self, kind, payload, timeout):
                return await hub.run(computer_id, kind, payload, timeout)
        return _Bound()

    # ---- HTTP side -----------------------------------------------------------------------------
    def _blocked(self, address):
        now = self.clock()
        recent = [t for t in self.failures.get(address, []) if now - t < FAIL_WINDOW]
        self.failures[address] = recent
        return len(recent) >= FAIL_LIMIT

    def _authenticate(self, request):
        """Computer id for the bearer token, or None. Failures are counted per source address."""
        address = request.remote or "?"
        if self._blocked(address):
            return None
        header = request.headers.get("Authorization", "")
        if len(request.headers.getall("Authorization", [])) != 1 or not header.startswith("Bearer "):
            self.failures.setdefault(address, []).append(self.clock())
            return None
        computer_id = self.store.computer_for_guest_token(header[7:].strip())
        if computer_id is None:
            self.failures.setdefault(address, []).append(self.clock())
        return computer_id

    async def handle_poll(self, request):
        computer_id = self._authenticate(request)
        if computer_id is None:
            await asyncio.sleep(0.5)
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = json.loads(await request.read() or b"{}")
        except ValueError:
            body = {}
        if isinstance(body, dict):
            self.info[computer_id] = {k: str(body.get(k, ""))[:120] for k in ("agent", "os", "agent_desktop")}
        self.seen[computer_id] = self.clock()
        queue = self.queues.setdefault(computer_id, asyncio.Queue())
        try:
            job = await asyncio.wait_for(queue.get(), POLL_SECONDS)
        except asyncio.TimeoutError:
            self.seen[computer_id] = self.clock()
            return web.json_response({"jobs": []})
        self.seen[computer_id] = self.clock()
        return web.json_response({"jobs": [job]})

    async def handle_result(self, request):
        computer_id = self._authenticate(request)
        if computer_id is None:
            await asyncio.sleep(0.5)
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = json.loads(await request.read())
        except ValueError:
            return web.json_response({"error": "body must be JSON"}, status=400)
        if not isinstance(body, dict) or not isinstance(body.get("id"), str):
            return web.json_response({"error": "missing job id"}, status=400)
        entry = self.pending.get(body["id"])
        if entry is None or entry[0] != computer_id:
            # Unknown, expired, or a job of another computer: the same answer for all three.
            return web.json_response({"error": "unknown job"}, status=404)
        exit_code = body.get("exit")
        answer = {
            "exit": exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else -1,
            "stdout": str(body.get("stdout") or "")[:MAX_OUTPUT_CHARS],
            "stderr": str(body.get("stderr") or "")[:8192],
        }
        self.seen[computer_id] = self.clock()
        if not entry[1].done():
            entry[1].set_result(answer)
        return web.json_response({"ok": True})


def create_guest_app(hub):
    """The second listener of the console: the guest channel and nothing else."""
    app = web.Application(client_max_size=MAX_RESULT_BYTES)

    @web.middleware
    async def only_post(request, handler):
        if request.method != "POST":
            return web.json_response({"error": "method not allowed"}, status=405)
        return await handler(request)
    app.middlewares.append(only_post)
    app.router.add_post("/guest/v1/poll", hub.handle_poll)
    app.router.add_post("/guest/v1/result", hub.handle_result)
    return app
