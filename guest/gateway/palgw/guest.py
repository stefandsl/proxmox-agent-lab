"""Guest channel: the console side of the agent that runs inside each computer VM (docs/PLAN-AGENT-API.md 2.3).

The guest agent polls this channel; the console never connects into a VM. A second listener (port 8091) serves only
the two routes below, so nothing else of the console is reachable from the lab network.

  POST /guest/v1/poll    {"agent", "os", "agent_desktop"} -> {"jobs": [job]} after at most POLL_SECONDS
  POST /guest/v1/result  {"id", "exit", "stdout", "stderr"} -> {"ok": true}

Each computer has its own guest token (header `Authorization: Bearer <token>`). The console keeps only its hash.
A token reaches only the jobs of its own computer.
"""

import asyncio
import hashlib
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
MAX_QUEUED = 8


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class GuestOffline(Exception):
    """The guest agent of the computer is not connected."""


class GuestBusy(Exception):
    """Too many jobs are already waiting for this computer's guest agent."""


class GuestHub:
    """Jobs are bound to a token generation: the hash of the guest token the computer had when the job was made.
    A reset gives the computer a new token, so an agent that still holds the old one can neither receive the new
    jobs nor answer them, even if its request was already on the way."""

    def __init__(self, store, clock=time.monotonic):
        self.store = store
        self.clock = clock
        self.seen = {}        # computer id -> monotonic time of the last poll with the current token
        self.info = {}        # computer id -> what the agent reported (os, versions)
        self.queues = {}      # generation -> asyncio.Queue of jobs
        self.pending = {}     # job id -> (generation, future)
        self.failures = {}    # source address -> recent failure times

    def _generation(self, computer_id):
        row = self.store.computer(computer_id)
        return row.get("guest_hash") if row else None

    # ---- used by the console ------------------------------------------------------------------
    def online(self, computer_id):
        last = self.seen.get(computer_id)
        return last is not None and self.clock() - last <= ONLINE_SECONDS and self._generation(computer_id) is not None

    def forget(self, computer_id, generation=None):
        """Drop what belongs to a computer's current (or given) token: it was reset or deleted."""
        generation = generation or self._generation(computer_id)
        self.seen.pop(computer_id, None)
        self.info.pop(computer_id, None)
        if generation:
            self.queues.pop(generation, None)
            for job_id, (owner, future) in list(self.pending.items()):
                if owner == generation:
                    self.pending.pop(job_id, None)
                    if not future.done():
                        future.set_exception(GuestOffline("the computer was reset or deleted"))

    async def run(self, computer_id, kind, payload, timeout):
        """Give one job to the computer's guest agent and wait for its answer {"exit", "stdout", "stderr"}."""
        generation = self._generation(computer_id)
        if generation is None or not self.online(computer_id):
            raise GuestOffline("the guest agent of this computer is offline")
        queue = self.queues.setdefault(generation, asyncio.Queue())
        if queue.qsize() >= MAX_QUEUED:
            raise GuestBusy("%d jobs are already waiting for this computer" % MAX_QUEUED)
        job_id = secrets.token_hex(12)
        future = asyncio.get_running_loop().create_future()
        self.pending[job_id] = (generation, future)
        job = dict(payload, id=job_id, kind=kind)
        queue.put_nowait((self.clock() + timeout, job))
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
        """(computer id, generation) for the bearer token, or (None, None). Failures are counted per address."""
        address = request.remote or "?"
        if self._blocked(address):
            return None, None
        header = request.headers.get("Authorization", "")
        if len(request.headers.getall("Authorization", [])) != 1 or not header.startswith("Bearer "):
            self.failures.setdefault(address, []).append(self.clock())
            return None, None
        token = header[7:].strip()
        computer_id = self.store.computer_for_guest_token(token)
        if computer_id is None:
            self.failures.setdefault(address, []).append(self.clock())
            return None, None
        return computer_id, sha256(token)

    def _current(self, computer_id, generation):
        """Still the computer's token? Checked again after every wait."""
        return self._generation(computer_id) == generation

    async def handle_poll(self, request):
        computer_id, generation = self._authenticate(request)
        if computer_id is None:
            await asyncio.sleep(0.5)
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = json.loads(await request.read() or b"{}")
        except ValueError:
            body = {}
        if not self._current(computer_id, generation):
            return web.json_response({"error": "unauthorized"}, status=401)
        if isinstance(body, dict):
            self.info[computer_id] = {k: str(body.get(k, ""))[:120] for k in ("agent", "os", "agent_desktop")}
        self.seen[computer_id] = self.clock()
        queue = self.queues.setdefault(generation, asyncio.Queue())
        deadline = self.clock() + POLL_SECONDS
        while True:
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            try:
                expires, job = await asyncio.wait_for(queue.get(), remaining)
            except asyncio.TimeoutError:
                break
            entry = self.pending.get(job["id"])
            if expires <= self.clock() or entry is None or entry[1].done():
                continue  # its caller gave up: an expired job is never delivered
            if not self._current(computer_id, generation):
                break     # the token changed while this request waited
            self.seen[computer_id] = self.clock()
            return web.json_response({"jobs": [job]})
        if self._current(computer_id, generation):
            self.seen[computer_id] = self.clock()
        return web.json_response({"jobs": []})

    async def handle_result(self, request):
        computer_id, generation = self._authenticate(request)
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
        if entry is None or entry[0] != generation or not self._current(computer_id, generation):
            # Unknown, expired, of another computer or of an older token: the same answer for all.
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
