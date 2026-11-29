"""Computers on demand: Proxmox VMs made by the node controller (docs/PLAN-COMPUTERS.md).

The console keeps only what the operator and the agents need: the computer id, its type, a label and the hash
of its agent key. Everything about the VM itself (VMID, size, power state) comes from the controller, which is
the only part of the lab allowed to create or remove VMs.
"""

import asyncio
import hashlib
import json
import os
import secrets
import ssl
import time

import aiohttp
from aiohttp import WSMsgType, web

from . import policy, vmagent
from .controller import Controller, ControllerError
from .guest import GuestHub
from .keys import COMPUTERS_KEY, SESSION_KEY
from .png import downscale_rgb, encode_rgb
from .rfb import RfbClient, RfbError
from .vmagent import VmAgent

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
SHOT_CACHE_SECONDS = 8
MAX_WS_MESSAGE = 64 * 1024 * 1024
JOB_KEEP_SECONDS = 1800
MAX_RUNNING_CREATES = 2
COMPUTER_LIFECYCLE = {
    "stop": "Spegne subito la VM, come togliere la corrente. Il disco resta. I programmi aperti si chiudono senza salvare.",
    "start": "Accende la VM con lo stesso disco di prima.",
    "reset": "Cancella la VM e la ricrea dal template pulito, con lo stesso nome. Tutti i dati della VM vanno persi. La chiave agente resta valida.",
    "destroy": "Cancella la VM, il suo disco e la sua chiave agente.",
}
OS_LABEL = {"linux": "Linux", "windows": "Windows", "android": "Android", "macos": "macOS"}
RESIZE_KEYS = ("cores", "memory_mb", "disk_gb")
# What a Linux guest must do after a change made while it runs. Run through the lab's guest agent, as the desktop user
# with sudo and no password prompt. Without the agent or without that sudo the answer says what is left to do by hand.
GUEST_AFTER_RESIZE = {
    "cores": ('for c in /sys/devices/system/cpu/cpu[0-9]*/online; do [ "$(cat "$c")" = 1 ] || '
              'echo 1 | sudo -n tee "$c" >/dev/null || exit 1; done'),
    "disk_gb": ('R=$(findmnt -no SOURCE /) && N=$(basename "$R") && D=$(lsblk -no PKNAME "$R") && '
                'P=$(cat "/sys/class/block/$N/partition") && { sudo -n growpart "/dev/$D" "$P" || true; } && '
                'case $(findmnt -no FSTYPE /) in ext*) sudo -n resize2fs "$R";; xfs) sudo -n xfs_growfs /;; '
                'btrfs) sudo -n btrfs filesystem resize max /;; *) exit 1;; esac'),
}


def certificate_pin(path):
    """SHA-256 (hex) of a PEM certificate's DER bytes, or "" when there is none."""
    if not path or not os.path.isfile(path):
        return ""
    with open(path, encoding="ascii") as fh:
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(fh.read())).hexdigest()


def guest_tls_context(cert, key):
    """Server TLS for the guest listener: TLS 1.2 or later, the lab's own certificate."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


def _thumbnail(width, height, rgb, scale):
    """Card thumbnail: the screen scaled down by an integer factor, as PNG. Runs in a worker thread."""
    width, height, rgb = downscale_rgb(width, height, rgb, scale)
    return encode_rgb(width, height, rgb)


def json_error(status, message):
    return web.json_response({"error": message}, status=status)


class WsTransport:
    """Byte stream over a WebSocket: what the RFB client needs (recv exactly n bytes, send, close)."""

    def __init__(self, ws, timeout=20):
        self.ws = ws
        self.timeout = timeout
        self._buffer = bytearray()

    async def recv(self, n):
        while len(self._buffer) < n:
            msg = await asyncio.wait_for(self.ws.receive(), self.timeout)
            if msg.type == WSMsgType.BINARY:
                self._buffer.extend(msg.data)
            elif msg.type == WSMsgType.TEXT:
                self._buffer.extend(msg.data.encode("latin-1"))
            else:
                raise ConnectionError("screen connection closed")
        data = bytes(self._buffer[:n])
        del self._buffer[:n]
        return data

    async def send(self, data):
        await self.ws.send_bytes(bytes(data))

    async def close(self):
        await self.ws.close()


class ComputerService:
    def __init__(self, gateway, url, secret, guest_url="", guest_cert="", controller_pin=""):
        self.g = gateway
        self.ctl = Controller(url, secret, pin=controller_pin)
        # The guest channel runs only over TLS with a pinned certificate: no certificate, no guest channel.
        self.guest_pin = certificate_pin(guest_cert) if guest_url.startswith("https://") else ""
        self.shots = {}
        # The agent chat of the workspace (chat.setup). A reset or deleted computer loses its conversation.
        self.chat = None
        self.hub = GuestHub(gateway.store)
        # Where the guest agents in the VMs reach the console (its second listener). Empty = no guest channel.
        self.guest_url = guest_url

    def _new_guest(self, computer_id):
        """A fresh guest token for a computer, recorded before the VM receives it. None without a guest channel."""
        if not self.guest_url or not self.guest_pin:
            return None
        # The jobs of the old token go first; then the new token replaces it (one generation per token).
        self.hub.forget(computer_id)
        token = self.g.store.new_guest_token()
        self.g.store.set_guest_token(computer_id, token)
        return {"token": token, "url": self.guest_url, "pin": self.guest_pin}

    @property
    def enabled(self):
        return self.ctl.enabled

    async def close(self):
        await self.ctl.close()

    # ------------------------------------------------------------------ views
    async def overview(self):
        """Catalog, quota and computers for the dashboard. A controller failure is shown, never hidden."""
        if not self.enabled:
            return {"enabled": False}
        try:
            catalog, quota, live = await asyncio.gather(self.ctl.catalog(), self.ctl.quota(), self.ctl.computers())
        except ControllerError as err:
            return {"enabled": True, "ok": False, "error": str(err), "catalog": [], "quota": {}, "items": self._rows_only()}
        types = {t["id"]: t for t in catalog}
        known = self.g.store.computers()
        live_by_id = {c["id"]: c for c in live}
        items = []
        for computer_id in sorted(set(known) | set(live_by_id)):
            row, vm = known.get(computer_id, {}), live_by_id.get(computer_id, {})
            kind = types.get(vm.get("type") or row.get("type"), {})
            items.append({
                "id": computer_id, "label": row.get("label", ""), "type": vm.get("type") or row.get("type", ""),
                "type_label": kind.get("label") or vm.get("type") or row.get("type", ""),
                "os": kind.get("os", ""), "os_label": OS_LABEL.get(kind.get("os", ""), kind.get("os", "")),
                "vmid": vm.get("vmid"), "name": vm.get("name", ""), "state": vm.get("status") or "assente",
                "ip": vm.get("ip", ""), "cores": vm.get("cores"), "memory_mb": vm.get("memory_mb"), "disk_gb": vm.get("disk_gb"),
                "template_vmid": kind.get("template_vmid"), "has_agent_key": bool(row.get("key_hash")),
                "known": bool(row), "created_at": vm.get("created") or row.get("created"),
                "app_tools": self.hub.online(computer_id), "guest": self.hub.info.get(computer_id, {}),
                "owner_key": row.get("owner_key"),
            })
        return {"enabled": True, "ok": True, "error": "", "catalog": catalog, "quota": quota, "items": items,
                "lifecycle": COMPUTER_LIFECYCLE}

    def _rows_only(self):
        return [{"id": cid, "label": r["label"], "type": r["type"], "type_label": r["type"], "state": "sconosciuto",
                 "has_agent_key": bool(r["key_hash"]), "known": True} for cid, r in self.g.store.computers().items()]

    # ------------------------------------------------------------------- jobs
    def _job(self, kind, computer_id, stages, runner, actor, owner=None):
        """Same job record as the desktop jobs, so the dashboard shows both the same way.
        owner: the fleet key id that started it (the fleet API shows a job only to its owner)."""
        now = time.time()
        self.prune_jobs(now)
        if any(v["state"] == "running" and v.get("desktop") == computer_id for v in self.g.jobs.values()):
            raise ControllerError("Un'altra operazione su %s è in corso. Attendere che finisca." % computer_id, 409)
        # Each create holds a console task and a node thread until the controller's own capacity check: only a few
        # at a time, whatever their names (review round 2, round 1 #13).
        if kind == "create" and sum(1 for v in self.g.jobs.values() if v["state"] == "running" and v["kind"] == "create") >= MAX_RUNNING_CREATES:
            raise ControllerError("Già %d computer in creazione: attendere che uno finisca." % MAX_RUNNING_CREATES, 429)
        job_id = secrets.token_hex(8)
        job = {"id": job_id, "kind": kind, "desktop": computer_id, "state": "running", "stage": 0, "stages": list(stages),
               "error": "", "result": {}, "started": now, "owner": owner}
        self.g.jobs[job_id] = job

        async def run():
            try:
                async with self.g.lock_for("computer:" + computer_id):
                    if owner is not None and not self.g.store.fleet_key_active(owner):
                        raise ControllerError("La chiave API che ha chiesto l'operazione è stata revocata.", 401)
                    if kind != "create":
                        row = self.g.store.computer(computer_id)
                        if row is None or (owner is not None and row.get("owner_key") != owner):
                            raise ControllerError("Il computer %s non è più quello della richiesta." % computer_id, 409)
                    job["result"] = await runner(job) or {}
                job["stage"], job["state"], job["finished"] = len(job["stages"]), "done", time.time()
                self.g.store.audit(actor, "computer-" + kind, computer_id, "ok")
            except ControllerError as err:
                job["state"], job["error"], job["finished"] = "failed", str(err), time.time()
                self.g.store.audit(actor, "computer-" + kind, computer_id, "failed: %s" % err)
            except Exception as err:  # noqa: BLE001 - the job reports the failure to the operator
                job["state"], job["error"], job["finished"] = "failed", "errore interno: %s" % type(err).__name__, time.time()
                self.g.store.audit(actor, "computer-" + kind, computer_id, "failed: %r" % err)
        job["task"] = asyncio.get_event_loop().create_task(run())
        return job

    def prune_jobs(self, now=None):
        """Finished jobs are kept JOB_KEEP_SECONDS after they END, and dropped on any read after that, so an unread
        agent key never outlives that time on an idle console (review round 2, round 1 #13)."""
        self.g.prune_jobs(now)

    async def _follow(self, job, controller_job_id, extra_stages=()):
        """Mirror the controller's job into the console job until it ends."""
        while True:
            remote = await self.ctl.job(controller_job_id)
            if remote.get("stages"):
                job["stages"] = list(remote["stages"]) + list(extra_stages)
            job["stage"] = int(remote.get("stage") or 0)
            if remote.get("state") == "failed":
                job["remote_failed"] = True
                raise ControllerError(remote.get("error") or "Operazione non riuscita sul nodo.")
            if remote.get("state") == "done":
                return remote.get("result") or {}
            await asyncio.sleep(2)

    def create(self, computer_id, type_id, label, actor, owner=None):
        async def runner(job):
            self.g.store.add_computer(computer_id, type_id, label, owner_key=owner)
            try:
                controller_job = await self.ctl.create(computer_id, type_id, guest=self._new_guest(computer_id))
                result = await self._follow(job, controller_job, ["Chiave dell'agente"])
            except BaseException as err:
                # Stage 0 is the controller's check: nothing was cloned yet, so a VM with this name, if any, is not
                # this create's (review round 2, round 1 #1). That holds only for a definite answer: the controller's
                # own failed job, or a refusal (4xx). A lost answer or poll is uncertain: the VM may be this create's,
                # so the record stays if a VM of that name exists (review round 3, #2).
                status = getattr(err, "status", None) or 0
                definite = isinstance(err, ControllerError) and (job.get("remote_failed") or 400 <= status < 500)
                await self._release_failed_create(computer_id, cloned=(not definite) or job["stage"] >= 1)
                raise
            job["stage"] = len(job["stages"]) - 1
            key = self.g.store.new_computer_key(computer_id)
            return {"agent_key": key, "vmid": result.get("vmid")}
        stages = ["Controllo capacità", "Clonazione del template", "Controllo della rete", "Accensione", "Chiave dell'agente"]
        return self._job("create", computer_id, stages, runner, actor, owner)

    async def _release_failed_create(self, computer_id, cloned=True):
        """A create that failed leaves no record behind, unless it got as far as cloning and a VM of that name really
        exists: then the record stays, so the operator can see and delete it. A create that failed before cloning
        never keeps a record, so a fleet key never inherits a VM it did not make."""
        if not cloned:
            exists = False
        else:
            try:
                exists = any(c.get("id") == computer_id for c in await self.ctl.computers())
            except ControllerError:
                exists = True  # cannot tell: keep the record rather than lose track of a VM
        if not exists:
            self.hub.forget(computer_id)
            self.g.store.remove_computer(computer_id)

    async def resize(self, computer_id, sizes, os_kind):
        """Ask the controller for the new size, then let a Linux guest take a live change into use. The answer carries
        "guest": for cores and disk, "done", "manual" (the guest did not do it) or absent (nothing for the guest to do)."""
        async with self.g.lock_for("computer:" + computer_id):
            answer = await self.ctl.action(computer_id, "resize", sizes)
        self.shots.pop(computer_id, None)
        guest = {}
        for key, command in GUEST_AFTER_RESIZE.items():
            if answer.get("applied", {}).get(key) != "live" or not answer.get("running") or os_kind != "linux":
                continue
            if key == "cores" and sizes["cores"] <= answer.get("was", {}).get("cores", 0):
                continue  # fewer CPUs: nothing to switch on
            guest[key] = "manual"
            if self.hub.online(computer_id):
                try:
                    done = await self.hub.run(computer_id, "shell", {"command": command, "timeout_s": 60}, 75)
                    if done.get("exit") == 0:
                        guest[key] = "done"
                except Exception:  # noqa: BLE001 - the size is changed; the guest step is reported as left to do
                    pass
        answer["guest"] = guest
        return answer

    def _forget_chat(self, computer_id):
        if self.chat is not None:
            self.chat.forget(computer_id)

    def reset(self, computer_id, actor, owner=None):
        self._forget_chat(computer_id)

        async def runner(job):
            answer = await self.ctl.action(computer_id, "reset", {"guest": self._new_guest(computer_id)})
            await self._follow(job, answer["job"])
            self.shots.pop(computer_id, None)
            return {}
        return self._job("reset", computer_id, ["Cancellazione della VM", "Clonazione del template", "Controllo della rete", "Accensione"],
                         runner, actor, owner)

    def destroy(self, computer_id, actor, owner=None):
        self._forget_chat(computer_id)

        async def runner(job):
            await self._follow(job, await self.ctl.destroy(computer_id))
            self.hub.forget(computer_id)
            self.g.store.remove_computer(computer_id)
            self.shots.pop(computer_id, None)
            return {}
        return self._job("destroy", computer_id, ["Spegnimento", "Cancellazione della VM e del disco"], runner, actor, owner)

    # ---------------------------------------------------------------- screen
    async def open_rfb(self, computer_id):
        """Connected RFB client for one computer (agent control and thumbnails)."""
        grant = await self.ctl.vnc(computer_id)
        ws = await self.ctl.vnc_socket(computer_id, grant["session"])
        transport = WsTransport(ws)
        client = RfbClient(transport, password=grant.get("password", ""), timeout=20.0)
        try:
            await client.connect()
        except BaseException:
            await transport.close()
            raise
        return client

    async def screenshot_png(self, computer_id, scale=1):
        cached = self.shots.get(computer_id)
        if cached and time.time() - cached[0] < SHOT_CACHE_SECONDS and scale == cached[2]:
            return cached[1]
        client = await self.open_rfb(computer_id)
        try:
            width, height, rgb = await client.screenshot()
        finally:
            await client.close()
        png = await asyncio.get_running_loop().run_in_executor(None, _thumbnail, width, height, rgb, scale)
        self.shots[computer_id] = (time.time(), png, scale)
        return png

    # ----------------------------------------------------------------- agents
    def agent_for(self, computer_id, valid=None):
        """valid: callable that says whether the caller may still act on this computer. It is checked before every
        message of a batch and again inside the computer's lock for power (review round 3, #1)."""
        async def power(action):
            if action not in ("start", "stop"):
                raise ValueError("action must be start or stop")
            async with self.g.lock_for("computer:" + computer_id):
                if valid is not None and not valid():
                    raise ControllerError("The key no longer belongs to this computer.", 401)
                await self.ctl.action(computer_id, action)
            self.shots.pop(computer_id, None)
            return {"ok": True}

        async def status():
            for item in await self.ctl.computers():
                if item.get("id") == computer_id:
                    return {"state": item.get("status"), "type": item.get("type"), "cores": item.get("cores"),
                            "memory_mb": item.get("memory_mb")}
            return {"state": "absent"}
        return VmAgent(lambda: self.open_rfb(computer_id), power=power, status=status, guest=self.hub.bind(computer_id),
                       still_valid=valid)


# ================================================================== handlers
def svc(request):
    return request.app[COMPUTERS_KEY]


def computer_id_of(request):
    computer_id = request.match_info["id"]
    if not policy.DESKTOP_ID_RE.match(computer_id):
        raise web.HTTPBadRequest(text=json.dumps({"error": "Identificativo del computer non valido."}), content_type="application/json")
    return computer_id


def known_or_404(request):
    computer_id = computer_id_of(request)
    if svc(request).g.store.computer(computer_id) is None:
        raise web.HTTPNotFound(text=json.dumps({"error": "Computer non trovato."}), content_type="application/json")
    return computer_id


def job_view(job):
    return {k: v for k, v in job.items() if k != "task"}


def deliver_job(job, hidden=("task",)):
    """The job as the caller sees it. A finished job carries the new agent key only the first time it is
    read: the key is then removed from the record, so it is shown once."""
    view = {k: v for k, v in job.items() if k not in hidden}
    if job.get("state") == "done" and isinstance(job.get("result"), dict) and "agent_key" in job["result"]:
        view["result"] = dict(job["result"])
        job["result"] = {k: v for k, v in job["result"].items() if k != "agent_key"}
        job["result"]["agent_key_delivered"] = True
    return view


async def check_create(s, body):
    """Validate a create request (dashboard and fleet API). Returns (error_response, None) or (None, values)."""
    if not s.enabled:
        return json_error(404, "I computer su richiesta non sono attivi in questa installazione."), None
    if not isinstance(body, dict):
        return json_error(400, "Richiesta non valida."), None
    computer_id = str(body.get("id", "")).strip().lower()
    type_id, label = str(body.get("type", "")).strip(), str(body.get("label", "")).strip()[:60]
    if not policy.DESKTOP_ID_RE.match(computer_id):
        return json_error(400, "Nome non valido: usare lettere minuscole, cifre e trattini (massimo 31 caratteri)."), None
    if s.g.store.computer(computer_id) or s.g.store.desktop(computer_id):
        return json_error(409, "Esiste già un desktop o un computer con questo nome."), None
    try:
        types = {t["id"]: t for t in await s.ctl.catalog()}
        live = {c.get("id") for c in await s.ctl.computers()}
    except ControllerError as err:
        return json_error(502, str(err)), None
    if computer_id in live:
        return json_error(409, "Sul nodo esiste già un computer con questo nome."), None
    kind = types.get(type_id)
    if kind is None:
        return json_error(400, "Tipo di computer sconosciuto."), None
    if not kind.get("available"):
        return json_error(409, kind.get("reason") or "Questo tipo di computer non è disponibile."), None
    return None, (computer_id, type_id, label)


async def api_create(request):
    s = svc(request)
    try:
        body = await request.json()
    except ValueError:
        return json_error(400, "Richiesta non valida.")
    error, values = await check_create(s, body)
    if error is not None:
        return error
    try:
        job = s.create(*values, request[SESSION_KEY]["username"])
    except ControllerError as err:
        return json_error(err.status or 409, str(err))
    return web.json_response(job_view(job), status=202)


async def api_action(request):
    s = svc(request)
    computer_id, action = known_or_404(request), request.match_info["action"]
    actor = request[SESSION_KEY]["username"]
    try:
        body = await request.json() if request.can_read_body else {}
    except ValueError:
        body = {}
    if action in ("start", "stop"):
        try:
            async with s.g.lock_for("computer:" + computer_id):
                await s.ctl.action(computer_id, action)
        except ControllerError as err:
            return json_error(502, str(err))
        s.shots.pop(computer_id, None)
        s.g.store.audit(actor, "computer-" + action, computer_id)
        return web.json_response({"ok": True, "meaning": COMPUTER_LIFECYCLE[action]})
    if action == "resize":
        sizes = {key: body[key] for key in RESIZE_KEYS if isinstance(body, dict) and body.get(key) is not None}
        if not sizes or any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in sizes.values()):
            return json_error(400, "Indicare almeno una dimensione, con numeri interi positivi.")
        try:
            row = next((c for c in (await s.overview()).get("items", []) if c["id"] == computer_id), {})
            answer = await s.resize(computer_id, sizes, row.get("os", ""))
        except ControllerError as err:
            return json_error(err.status if err.status in (400, 404, 409) else 502, str(err))
        s.g.store.audit(actor, "computer-resize", computer_id,
                        ", ".join("%s=%s (%s)" % (k, sizes[k], answer.get("applied", {}).get(k, "?")) for k in sizes))
        return web.json_response(answer)
    if action == "rotate-key":
        key = s.g.store.new_computer_key(computer_id)
        s.g.store.audit(actor, "computer-rotate-key", computer_id)
        return web.json_response({"ok": True, "agent_key": key})
    if action in ("reset", "destroy"):
        if body.get("confirm") != computer_id:
            return json_error(400, "Per confermare digitare il nome del computer.")
        try:
            job = (s.reset if action == "reset" else s.destroy)(computer_id, actor)
        except ControllerError as err:
            return json_error(err.status or 409, str(err))
        return web.json_response(job_view(job), status=202)
    return json_error(404, "Azione sconosciuta.")


async def api_screenshot(request):
    s = svc(request)
    computer_id = known_or_404(request)
    try:
        png = await s.screenshot_png(computer_id, scale=2)
    except (ControllerError, ConnectionError, OSError, asyncio.TimeoutError, RfbError):
        return web.Response(status=503, text="schermo non disponibile")
    return web.Response(body=png, content_type="image/png", headers={"Cache-Control": "no-store"})


async def api_vnc(request):
    """Open a screen session for the operator's browser. The password is single use and only for this session."""
    s = svc(request)
    computer_id = known_or_404(request)
    try:
        grant = await s.ctl.vnc(computer_id)
    except ControllerError as err:
        return json_error(502, str(err))
    s.g.store.audit(request[SESSION_KEY]["username"], "computer-view", computer_id)
    return web.json_response({"socket": "/lab/ws/computer/%s/%s" % (computer_id, grant["session"]),
                              "password": grant.get("password", "")})


async def ws_screen(request):
    """Relay between the operator's browser (noVNC) and the controller. Operator session and same origin are
    checked by the guard middleware before this handler runs."""
    s = svc(request)
    computer_id = known_or_404(request)
    session_id = request.match_info["session"]
    if request.get(SESSION_KEY) is None:
        return json_error(401, "Accesso richiesto.")
    try:
        upstream = await s.ctl.vnc_socket(computer_id, session_id)
    except ControllerError as err:
        return json_error(502, str(err))
    browser = web.WebSocketResponse(protocols=("binary",), max_msg_size=MAX_WS_MESSAGE)
    await browser.prepare(request)

    async def pump(src, dst):
        async for msg in src:
            if msg.type == WSMsgType.BINARY:
                await dst.send_bytes(msg.data)
            elif msg.type == WSMsgType.TEXT:
                await dst.send_str(msg.data)
            else:
                break
    tasks = [asyncio.ensure_future(pump(browser, upstream)), asyncio.ensure_future(pump(upstream, browser))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await upstream.close()
        await browser.close()
    return browser


async def page(request):
    known_or_404(request)
    return web.FileResponse(os.path.join(STATIC, "computer.html"), headers={"Cache-Control": "no-store"})


async def until_disconnect(request, coro):
    """Run an agent call; cancel it when the caller hangs up, so a guest job it queued is never delivered.
    Only agent calls are cancelled this way: the console's other handlers always finish what they started (review
    round 3, #13 and #14, which a server-wide handler_cancellation caused)."""
    task = asyncio.ensure_future(coro)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=1.0)
            if done:
                return task.result()
            transport = request.transport
            if transport is None or transport.is_closing():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                raise ConnectionResetError("the caller hung up")
    finally:
        if not task.done():
            task.cancel()


def key_of(request):
    """The agent key of a request, read the same way as the console's /mcp route does."""
    key = request.headers.get("X-API-Key", "")
    if not key and request.headers.get("Authorization", "").startswith("Bearer "):
        key = request.headers["Authorization"][7:]
    return key


async def handle_mcp(request, computer_id):
    """Agent endpoint for a key that belongs to a computer. The key decides the computer: no tool takes an id."""
    s = svc(request)
    if request.method == "GET":
        return web.Response(status=405, text="This endpoint answers POST with JSON only.")
    if request.method == "DELETE":
        return web.Response(status=204)
    if request.method != "POST":
        return json_error(405, "Method not allowed.")
    try:
        payload = json.loads(await request.read(), object_pairs_hook=policy.no_duplicate_keys)
    except ValueError:
        return json_error(400, "Body must be JSON-RPC without duplicate keys.")
    if isinstance(payload, list) and len(payload) > vmagent.MAX_BATCH:
        return json_error(400, "At most %d messages per batch." % vmagent.MAX_BATCH)
    # The computer may have been deleted and its name reused while the body was read (review round 2, round 1 #2),
    # or between two messages of a batch (review round 3, #1): the key is checked before each one.
    key = key_of(request)

    def valid():
        return s.g.store.computer_for_key(key) == computer_id
    if not valid():
        return json_error(401, "Unknown or missing agent key.")
    agent = s.agent_for(computer_id, valid=valid)
    try:
        status, answer = await until_disconnect(request, agent.handle(payload))
    except (ControllerError, ConnectionError, aiohttp.ClientError, asyncio.TimeoutError) as err:
        return json_error(502, "Computer backend unreachable: %s" % err)
    finally:
        await agent.close()
    if answer is None:
        return web.Response(status=status)
    return web.json_response(answer, status=status)


def setup(app, gateway, url, secret, guest_url="", guest_cert="", controller_pin=""):
    service = ComputerService(gateway, url, secret, guest_url, guest_cert, controller_pin)
    app[COMPUTERS_KEY] = service
    r = app.router
    r.add_get("/lab/computer/{id}", page)
    r.add_post("/lab/api/computers", api_create)
    r.add_get("/lab/api/computers/{id}/screenshot", api_screenshot)
    r.add_post("/lab/api/computers/{id}/vnc", api_vnc)
    r.add_post("/lab/api/computers/{id}/{action}", api_action)
    r.add_get("/lab/ws/computer/{id}/{session}", ws_screen)

    async def on_cleanup(_app):
        await service.close()
    app.on_cleanup.append(on_cleanup)
    return service
