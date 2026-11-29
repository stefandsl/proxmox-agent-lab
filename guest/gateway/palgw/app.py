"""Lab console: the only published entry point of the application VM.

- Operator login and session (separate from every agent identity).
- Desktop lifecycle with one fixed meaning per action (see LIFECYCLE).
- Scoped agent endpoint at /mcp (policy.py).
- Authenticated proxy to the upstream dashboard for the live view.
"""

import asyncio
import json
import os
import re
import secrets
import shutil
import time
from urllib.parse import urlsplit

import aiohttp
from aiohttp import WSMsgType, web

from . import chat, computers, fleet, policy
from .keys import COMPUTERS_KEY, GATEWAY_KEY, SESSION_KEY
from .store import Store
from .upstream import Upstream, UpstreamError

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
COOKIE = "pal_session"
MAX_BODY = 64 * 1024 * 1024
EXPORT_LIMIT_MB = 200
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")

LIFECYCLE = {
    "stop": "Arresta il desktop. I file su disco restano. La memoria RAM NON viene conservata: i programmi aperti si chiudono.",
    "start": "Riavvia un desktop arrestato, con gli stessi file su disco.",
    "reset": "Riporta il desktop allo stato pulito di partenza. Tutti i file del desktop vengono cancellati. I file esportati restano.",
    "export": "Salva la cartella ~/workspace del desktop tra i file esportati, fuori dal desktop. Restano anche dopo reset o eliminazione.",
    "destroy": "Elimina il desktop, i suoi file e la sua chiave agente. I file esportati restano.",
}
RESOURCE_TYPES = {
    "proxmox-vm": "VM Proxmox (QEMU)",
    "desktop-container": "Desktop in container Docker",
}
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
               "transfer-encoding", "upgrade", "host", "content-length", "cookie", "authorization", "x-api-key"}
BLOCKED_PREFIXES = ("/s/", "/share-vnc/", "/api/share", "/api/shares", "/api/desktop/share")
UPSTREAM_WS = ("/vnc/", "/rdp/", "/ws/")
PUBLIC_EXACT = frozenset({"/lab/healthz", "/lab/login", "/lab/api/login"})
PUBLIC_PREFIX = "/lab/static/"
AGENT_PATHS = frozenset({"/mcp", "/mcp/"})
# Fleet API and fleet MCP: bearer fleet key, no session (docs/PLAN-AGENT-API.md 2.2). Unknown /fleet paths are 404.
FLEET_PREFIX = "/fleet/"
# The same JSON-RPC batch limit for every key type on /mcp (fleet, computer and desktop keys).
MAX_RPC_BATCH = 16
WHILE_MUST_CHANGE = ("/lab/api/session", "/lab/api/password", "/lab/api/logout", "/lab/", "/lab")


class Config:
    def __init__(self, env=None):
        env = env or os.environ
        self.data_dir = env.get("PAL_DATA", "/data/pal")
        self.api_url = env.get("PAL_UPSTREAM_API", "http://mcp-control:8080")
        self.dash_url = env.get("PAL_UPSTREAM_DASH", "http://dashboard:16000")
        self.token = env.get("SCREENBOX_API_TOKEN", "")
        self.inventory_path = env.get("PAL_INVENTORY", "/etc/pal/inventory.json")
        self.upstream_data = env.get("PAL_UPSTREAM_DATA", "/data/screenbox")
        self.max_desktops = int(env.get("PAL_MAX_DESKTOPS", "3"))
        self.desktop_memory_mb = int(env.get("PAL_DESKTOP_MEMORY_MB", "2048"))
        self.release = env.get("PAL_RELEASE", "dev")
        self.host_vm = env.get("PAL_HOST_VM", "pal-app")
        self.listen_port = int(env.get("PAL_LISTEN_PORT", "8080"))
        self.operator = env.get("PAL_OPERATOR_USERNAME", "operator")
        # Computers on demand (docs/PLAN-COMPUTERS.md). Both empty = feature off.
        self.controller_url = env.get("PAL_CONTROLLER_URL", "")
        self.controller_secret = env.get("PAL_CONTROLLER_SECRET", "")
        # SHA-256 of the controller's certificate: the console talks only to that certificate (pinned TLS).
        self.controller_tls_sha256 = env.get("PAL_CONTROLLER_TLS_SHA256", "")
        # Guest channel (docs/PLAN-AGENT-API.md 2.3): the address the VMs use, and the port of the second listener.
        self.guest_url = env.get("PAL_GUEST_URL", "")
        self.guest_port = int(env.get("PAL_GUEST_LISTEN_PORT", "8091"))
        # Certificate of the guest listener; its SHA-256 travels to every VM, which accepts nothing else.
        self.guest_tls_cert = env.get("PAL_GUEST_TLS_CERT", "")
        self.guest_tls_key = env.get("PAL_GUEST_TLS_KEY", "")


def json_error(status, message, **extra):
    return web.json_response(dict({"error": message}, **extra), status=status)


class Gateway:
    def __init__(self, config):
        self.cfg = config
        self.store = Store(os.path.join(config.data_dir, "gateway.db"))
        self.up = Upstream(config.api_url, config.dash_url, config.token)
        self.exports_dir = os.path.join(config.data_dir, "exports")
        os.makedirs(self.exports_dir, exist_ok=True)
        self.jobs = {}
        self.mcp_sessions = {}
        self._config_ok = False
        self.failures = {}
        self.locks = {}
        self._reconcile_task = None

    # ------------------------------------------------------------------ helpers
    def session_of(self, request):
        return self.store.session(request.cookies.get(COOKIE, ""))

    def lock_for(self, desktop_id):
        return self.locks.setdefault(desktop_id, asyncio.Lock())

    def inventory(self):
        try:
            with open(self.cfg.inventory_path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"deployment": "", "node": "", "vms": []}

    def ensure_upstream_config(self):
        """Fixed lab settings for the upstream server. Idle pause is off so 'stop' has one meaning."""
        path = os.path.join(self.cfg.upstream_data, "config.json")
        want = {"max_desktops": self.cfg.max_desktops, "memory_per_desktop": "%dm" % self.cfg.desktop_memory_mb,
                "idle_pause_minutes": 0, "default_viewport": "1280x800", "port_bind_address": "127.0.0.1"}
        try:
            current = {}
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    current = json.load(fh)
            merged = dict(current, **want)
            if merged != current:
                tmp = path + ".pal-tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(merged, fh, indent=2)
                os.replace(tmp, path)
            self._config_ok = True
        except (OSError, ValueError):
            # The data volume may not be writable yet on a cold start. The reconcile loop tries again.
            self._config_ok = False

    # ---------------------------------------------------------------- lifecycle
    async def ensure_identity(self, desktop_id, label="", new_key=False):
        """Every desktop is assigned to exactly one agent identity. Return a key when one was created."""
        agent_id = "d-" + desktop_id
        row = self.store.desktop(desktop_id)
        key = None
        if row is None or not row.get("key_hash") or new_key:
            key = await self.up.register_agent(agent_id, "Agente del desktop %s" % desktop_id)
            self.store.upsert_desktop(desktop_id, label, agent_id)
            self.store.set_key(desktop_id, key)
        assigned = (await self.up.assignments()).get(desktop_id)
        if assigned != agent_id:
            await self.up.assign(desktop_id, agent_id)
        return key

    async def reconcile(self):
        """Adopt desktops created outside the console and repair missing assignments."""
        desktops = {d["id"]: d for d in await self.up.list()}
        known = self.store.desktops()
        for desktop_id, info in desktops.items():
            if not policy.DESKTOP_ID_RE.match(desktop_id):
                continue
            wanted = "d-" + desktop_id
            if desktop_id not in known or info.get("assigned_to") != wanted:
                async with self.lock_for(desktop_id):
                    try:
                        await self.ensure_identity(desktop_id, info.get("label") or "")
                    except UpstreamError:
                        continue
        return desktops

    async def _reconcile_loop(self):
        while True:
            if not self._config_ok:
                self.ensure_upstream_config()
            try:
                await self.reconcile()
            except (UpstreamError, aiohttp.ClientError, asyncio.TimeoutError):
                pass
            await asyncio.sleep(10)

    async def wait_ready(self, desktop_id, seconds=120):
        deadline = time.time() + seconds
        while time.time() < deadline:
            shot = await self.up.screenshot(desktop_id)
            if shot and len(shot) > 2000:
                return True
            await asyncio.sleep(3)
        return False

    def remove_snapshots(self, desktop_id):
        path = os.path.join(self.cfg.upstream_data, "snapshots", desktop_id)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)

    def prune_jobs(self, now=None):
        """Every job (desktop or computer) is kept JOB_KEEP_SECONDS after it ENDS; a running job is never dropped
        (review round 3, #15). A new agent key in a finished job lives exactly that long."""
        now = time.time() if now is None else now
        for old in [k for k, v in self.jobs.items() if v["state"] != "running" and now - v.get("finished", v["started"]) > computers.JOB_KEEP_SECONDS]:
            self.jobs.pop(old, None)

    def start_job(self, kind, desktop_id, stages, coro_factory, actor):
        job_id = secrets.token_hex(8)
        job = {"id": job_id, "kind": kind, "desktop": desktop_id, "state": "running", "stage": 0, "stages": stages,
               "error": "", "result": {}, "started": time.time()}
        self.jobs[job_id] = job
        self.prune_jobs()

        async def runner():
            def stage(index):
                job["stage"] = index
            try:
                async with self.lock_for(desktop_id):
                    job["result"] = await coro_factory(stage) or {}
                job["stage"] = len(stages)
                job["state"], job["finished"] = "done", time.time()
                self.store.audit(actor, kind, desktop_id, "ok")
            except UpstreamError as err:
                job["state"], job["error"], job["finished"] = "failed", str(err), time.time()
                self.store.audit(actor, kind, desktop_id, "failed: %s" % err)
            except Exception as err:  # noqa: BLE001 - the job reports the failure to the operator
                job["state"], job["error"], job["finished"] = "failed", "errore interno: %s" % type(err).__name__, time.time()
                self.store.audit(actor, kind, desktop_id, "failed: %r" % err)
        job["task"] = asyncio.get_event_loop().create_task(runner())
        return job

    async def job_create(self, desktop_id, label, stage):
        stage(0)
        running = [d for d in await self.up.list() if d.get("state") in ("running", "paused", "starting")]
        if len(running) >= self.cfg.max_desktops and desktop_id not in {d["id"] for d in running}:
            raise UpstreamError("Limite raggiunto: %d desktop attivi su %d. Arrestarne o eliminarne uno." % (len(running), self.cfg.max_desktops))
        stage(1)
        await self.up.create(desktop_id, label)
        stage(2)
        key = await self.ensure_identity(desktop_id, label)
        stage(3)
        result = {"agent_key": key} if key else {}
        # The desktop exists and agents can use it: a screen that is still slow (busy host) is a warning, not a
        # failed create. A failed create here used to hide the agent key (first CI browser run).
        if not await self.wait_ready(desktop_id, seconds=300):
            result["warning"] = "Lo schermo del desktop non risponde ancora: riprovare ad aprirlo tra un minuto."
        try:
            await self.up.shell(desktop_id, "mkdir -p /home/screenbox/workspace", 20)
        except UpstreamError:
            pass
        self.store.mark_baseline(desktop_id)
        return result

    async def do_export(self, desktop_id, note=""):
        size = await self.up.shell(desktop_id, "du -sm /home/screenbox/workspace 2>/dev/null | cut -f1", 30)
        match = re.search(r"(\d+)", size or "")
        if not match:
            raise UpstreamError("La cartella ~/workspace non esiste in questo desktop.")
        if int(match.group(1)) > EXPORT_LIMIT_MB:
            raise UpstreamError("~/workspace supera %d MB: troppo grande per l'esportazione dalla dashboard." % EXPORT_LIMIT_MB)
        await self.up.shell(desktop_id, "tar -czf /tmp/pal-export.tgz -C /home/screenbox workspace", 180)
        data = await self.up.download(desktop_id, "/tmp/pal-export.tgz")
        await self.up.shell(desktop_id, "rm -f /tmp/pal-export.tgz", 20)
        name = "%s-%s.tar.gz" % (desktop_id, time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
        path = os.path.join(self.exports_dir, name)
        with open(path, "wb") as fh:
            fh.write(data)
        os.chmod(path, 0o600)
        self.store.add_export(name, desktop_id, len(data), note)
        return name

    async def job_reset(self, desktop_id, export_first, stage):
        row = self.store.desktop(desktop_id) or {}
        result = {}
        stage(0)
        if export_first:
            result["export"] = await self.do_export(desktop_id, "prima del reset")
        stage(1)
        await self.up.destroy(desktop_id)
        await self.up.delete_data(desktop_id)
        self.remove_snapshots(desktop_id)
        stage(2)
        await self.up.create(desktop_id, row.get("label", ""))
        await self.ensure_identity(desktop_id, row.get("label", ""))
        stage(3)
        if not await self.wait_ready(desktop_id):
            raise UpstreamError("Desktop ricreato ma lo schermo non risponde ancora.")
        try:
            await self.up.shell(desktop_id, "mkdir -p /home/screenbox/workspace", 20)
        except UpstreamError:
            pass
        self.store.mark_baseline(desktop_id)
        return result

    async def job_destroy(self, desktop_id, stage):
        stage(0)
        try:
            await self.up.destroy(desktop_id)
        except UpstreamError as err:
            if err.status not in (404, 500):
                raise
        stage(1)
        await self.up.delete_data(desktop_id)
        self.remove_snapshots(desktop_id)
        await self.up.delete_agent("d-" + desktop_id)
        self.store.remove_desktop(desktop_id)
        return {}

    # ------------------------------------------------------------------- views
    async def overview(self):
        try:
            upstream = await self.reconcile()
            backend_ok, backend_error = True, ""
        except (UpstreamError, aiohttp.ClientError, asyncio.TimeoutError) as err:
            upstream, backend_ok, backend_error = {}, False, str(err)
        known = self.store.desktops()
        desktops = []
        for desktop_id in sorted(set(upstream) | set(known)):
            info, row = upstream.get(desktop_id, {}), known.get(desktop_id, {})
            desktops.append({
                "id": desktop_id, "label": row.get("label") or info.get("label") or "",
                "state": info.get("state", "assente"), "created_at": info.get("created_at") or row.get("created"),
                "resolution": info.get("resolution", ""), "resource_type": "desktop-container",
                "resource_type_label": RESOURCE_TYPES["desktop-container"], "host_vm": self.cfg.host_vm,
                "agent_id": row.get("agent_id", ""), "has_agent_key": bool(row.get("key_hash")),
                "assigned_to": info.get("assigned_to"), "scoped": info.get("assigned_to") == "d-" + desktop_id,
                "baseline_at": row.get("baseline_at"),
            })
        inv = self.inventory()
        vms = [dict(vm, resource_type_label=RESOURCE_TYPES["proxmox-vm"]) for vm in inv.get("vms", [])]
        service = getattr(self, "computers", None)
        machines = await service.overview() if service is not None else {"enabled": False}
        return {"release": self.cfg.release, "backend_ok": backend_ok, "backend_error": backend_error, "computers": machines,
                "node": inv.get("node", ""), "deployment": inv.get("deployment", ""), "vms": vms, "desktops": desktops,
                "limits": {"max_desktops": self.cfg.max_desktops, "desktop_memory_mb": self.cfg.desktop_memory_mb},
                "lifecycle": LIFECYCLE, "exports": self.store.exports(), "host_vm": self.cfg.host_vm}


# ============================================================== HTTP handlers
def gw(request):
    return request.app[GATEWAY_KEY]


def client_ip(request):
    return request.remote or "?"


def same_origin(request):
    origin = request.headers.get("Origin")
    if not origin:
        return True
    return urlsplit(origin).netloc == request.host


@web.middleware
async def guard(request, handler):
    g = gw(request)
    path = request.path
    # One spelling per path. Dot segments, doubled slashes, backslashes and encoded separators are refused,
    # so a public or agent prefix can never be bent into another route on the way to the backend.
    raw = request.raw_path.split("?", 1)[0]
    lowered = raw.lower()
    if (".." in raw or "//" in raw or "\\" in raw or "/./" in raw or raw.endswith("/.")
            or "%2e" in lowered or "%2f" in lowered or "%5c" in lowered or "%00" in lowered or raw != path):
        return json_error(400, "Percorso non valido.")
    if path == "/":
        raise web.HTTPFound("/lab/")
    if path.startswith(BLOCKED_PREFIXES):
        return json_error(403, "I link di condivisione pubblici sono disattivati nel lab.")
    if path in AGENT_PATHS:
        return await handler(request)
    if path.startswith(FLEET_PREFIX):
        if request.match_info.route.resource is None or request.match_info.route.handler is proxy_http:
            return json_error(404, "Not found.")
        return await handler(request)
    if path.startswith("/mcp"):
        return json_error(404, "Percorso non disponibile.")
    if path in PUBLIC_EXACT or (path.startswith(PUBLIC_PREFIX) and request.method in ("GET", "HEAD")):
        return await handler(request)
    session = g.session_of(request)
    if session is None:
        wants_page = request.method == "GET" and "text/html" in request.headers.get("Accept", "") and not path.startswith(("/lab/api/", "/api/"))
        if wants_page:
            raise web.HTTPFound("/lab/login")
        return json_error(401, "Accesso richiesto.")
    request[SESSION_KEY] = session
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if not same_origin(request):
            return json_error(403, "Origine della richiesta non valida.")
        if path.startswith("/lab/api/") and not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), session["csrf"]):
            return json_error(403, "Token CSRF mancante o non valido.")
    elif request.headers.get("Upgrade", "").lower() == "websocket" and not same_origin(request):
        return json_error(403, "Origine della richiesta non valida.")
    operator = g.store.operator()
    if operator and operator["must_change"] and not session["internal"] and path not in WHILE_MUST_CHANGE:
        return json_error(403, "Cambiare prima la password iniziale.", must_change=True)
    return await handler(request)


@web.middleware
async def headers(request, handler):
    response = await handler(request)
    if request.path.startswith("/lab"):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; frame-src 'self'; "
            "connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'")
    return response


def static_page(name):
    async def handler(request):
        return web.FileResponse(os.path.join(STATIC, name), headers={"Cache-Control": "no-store"})
    return handler


async def healthz(request):
    return web.json_response({"gateway": "ok", "release": gw(request).cfg.release})


async def login_page(request):
    if gw(request).session_of(request):
        raise web.HTTPFound("/lab/")
    return web.FileResponse(os.path.join(STATIC, "login.html"))


async def api_login(request):
    g = gw(request)
    if not same_origin(request):
        return json_error(403, "Origine della richiesta non valida.")
    ip, now = client_ip(request), time.time()
    recent = g.failures.setdefault(ip, [])
    recent[:] = [t for t in recent if now - t < 300]
    if len(recent) >= 5:
        return json_error(429, "Troppi tentativi. Riprovare tra qualche minuto.")
    recent.append(now)  # counted before the check, so parallel guesses cannot slip under the limit
    try:
        body = await request.json()
    except ValueError:
        return json_error(400, "Richiesta non valida.")
    username, password = str(body.get("username", "")), str(body.get("password", ""))
    ok = await asyncio.get_event_loop().run_in_executor(None, g.store.check_password, username, password)
    if not ok:
        g.store.audit(username[:40] or "?", "login-failed", ip)
        await asyncio.sleep(0.6)
        return json_error(401, "Nome utente o password non corretti.")
    g.failures.pop(ip, None)
    token = g.store.new_session(username)
    g.store.audit(username, "login", ip)
    response = web.json_response({"ok": True, "must_change": bool(g.store.operator()["must_change"])})
    response.set_cookie(COOKIE, token, httponly=True, samesite="Strict", path="/", max_age=7 * 86400,
                        secure=request.scheme == "https")
    return response


async def api_logout(request):
    g = gw(request)
    g.store.end_session(request.cookies.get(COOKIE, ""))
    response = web.json_response({"ok": True})
    response.del_cookie(COOKIE, path="/")
    return response


async def api_session(request):
    g = gw(request)
    operator = g.store.operator() or {}
    return web.json_response({"username": request[SESSION_KEY]["username"], "csrf": request[SESSION_KEY]["csrf"],
                              "must_change": bool(operator.get("must_change")), "release": g.cfg.release})


async def api_password(request):
    g = gw(request)
    body = await request.json()
    current, new = str(body.get("current", "")), str(body.get("new", ""))
    username = request[SESSION_KEY]["username"]
    if len(new) < 12:
        return json_error(400, "La nuova password deve avere almeno 12 caratteri.")
    if new == current:
        return json_error(400, "La nuova password deve essere diversa da quella attuale.")
    ok = await asyncio.get_event_loop().run_in_executor(None, g.store.check_password, username, current)
    if not ok:
        return json_error(401, "La password attuale non è corretta.")
    await asyncio.get_event_loop().run_in_executor(None, g.store.set_password, username, new, False)
    g.store.end_all_sessions()
    token = g.store.new_session(username)
    g.store.audit(username, "password-changed")
    response = web.json_response({"ok": True})
    response.set_cookie(COOKIE, token, httponly=True, samesite="Strict", path="/", max_age=7 * 86400, secure=request.scheme == "https")
    return response


async def api_overview(request):
    return web.json_response(await gw(request).overview())


def desktop_id_of(request):
    desktop_id = request.match_info["id"]
    if not policy.DESKTOP_ID_RE.match(desktop_id):
        raise web.HTTPBadRequest(text=json.dumps({"error": "Identificativo desktop non valido."}), content_type="application/json")
    return desktop_id


def job_view(job):
    return {k: v for k, v in job.items() if k != "task"}


async def api_create(request):
    g = gw(request)
    body = await request.json()
    desktop_id, label = str(body.get("id", "")).strip().lower(), str(body.get("label", "")).strip()[:60]
    if not policy.DESKTOP_ID_RE.match(desktop_id):
        return json_error(400, "Nome non valido: usare lettere minuscole, cifre e trattini (massimo 31 caratteri).")
    if g.store.computer(desktop_id) is not None:
        return json_error(409, "Esiste già un computer con questo nome.")
    if any(d["id"] == desktop_id for d in await g.up.list()):
        return json_error(409, "Esiste già un desktop con questo nome.")
    stages = ["Controllo capacità", "Creazione del container", "Identità dell'agente", "Avvio dello schermo"]
    job = g.start_job("create", desktop_id, stages, lambda stage: g.job_create(desktop_id, label, stage), request[SESSION_KEY]["username"])
    return web.json_response(job_view(job), status=202)


async def api_job(request):
    if request.app.get("computers") is not None:
        request.app[COMPUTERS_KEY].prune_jobs()
    job = gw(request).jobs.get(request.match_info["job"])
    if job is None:
        return json_error(404, "Operazione non trovata.")
    return web.json_response(computers.deliver_job(job))


async def api_action(request):
    g = gw(request)
    desktop_id, action = desktop_id_of(request), request.match_info["action"]
    actor = request[SESSION_KEY]["username"]
    try:
        body = await request.json() if request.can_read_body else {}
    except ValueError:
        body = {}
    if action in ("stop", "start"):
        async with g.lock_for(desktop_id):
            try:
                await g.up.control(desktop_id, action)
            except UpstreamError as err:
                return json_error(502, str(err))
        g.store.audit(actor, action, desktop_id)
        return web.json_response({"ok": True, "meaning": LIFECYCLE[action]})
    if action == "export":
        async with g.lock_for(desktop_id):
            try:
                name = await g.do_export(desktop_id, str(body.get("note", ""))[:120])
            except UpstreamError as err:
                return json_error(502, str(err))
        g.store.audit(actor, "export", desktop_id, name)
        return web.json_response({"ok": True, "export": name})
    if action == "rotate-key":
        async with g.lock_for(desktop_id):
            try:
                key = await g.ensure_identity(desktop_id, new_key=True)
            except UpstreamError as err:
                return json_error(502, str(err))
        g.store.audit(actor, "rotate-key", desktop_id)
        return web.json_response({"ok": True, "agent_key": key})
    if action == "reset":
        if body.get("confirm") != desktop_id:
            return json_error(400, "Per confermare il reset digitare il nome del desktop.")
        stages = ["Esportazione di ~/workspace" if body.get("export_first") else "Preparazione", "Cancellazione dei dati del desktop",
                  "Ricreazione dallo stato pulito", "Avvio dello schermo"]
        job = g.start_job("reset", desktop_id, stages, lambda stage: g.job_reset(desktop_id, bool(body.get("export_first")), stage), actor)
        return web.json_response(job_view(job), status=202)
    if action == "destroy":
        if body.get("confirm") != desktop_id:
            return json_error(400, "Per confermare l'eliminazione digitare il nome del desktop.")
        job = g.start_job("destroy", desktop_id, ["Arresto", "Cancellazione di dati e chiave"], lambda stage: g.job_destroy(desktop_id, stage), actor)
        return web.json_response(job_view(job), status=202)
    return json_error(404, "Azione sconosciuta.")


async def api_screenshot(request):
    shot = await gw(request).up.screenshot(desktop_id_of(request))
    if not shot:
        return web.Response(status=503, text="schermo non disponibile")
    return web.Response(body=shot, content_type="image/jpeg", headers={"Cache-Control": "no-store"})


async def api_export_download(request):
    g = gw(request)
    name = request.match_info["name"]
    if not NAME_RE.match(name) or not any(e["name"] == name for e in g.store.exports()):
        return json_error(404, "File esportato non trovato.")
    path = os.path.join(g.exports_dir, name)
    if not os.path.isfile(path):
        return json_error(404, "File esportato non trovato.")
    return web.FileResponse(path, headers={"Content-Disposition": 'attachment; filename="%s"' % name})


async def api_export_delete(request):
    g = gw(request)
    name = request.match_info["name"]
    if not NAME_RE.match(name) or not any(e["name"] == name for e in g.store.exports()):
        return json_error(404, "File esportato non trovato.")
    try:
        os.unlink(os.path.join(g.exports_dir, name))
    except OSError:
        pass
    g.store.remove_export(name)
    g.store.audit(request[SESSION_KEY]["username"], "export-deleted", name)
    return web.json_response({"ok": True})


# ------------------------------------------------------------ upstream proxy
def forward_headers(request):
    return {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS and not k.lower().startswith("sec-websocket")}


async def proxy_http(request):
    g = gw(request)
    if request.get(SESSION_KEY) is None:
        # Second lock: nothing is ever forwarded with the admin token unless an operator is signed in.
        return json_error(401, "Accesso richiesto.")
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return await proxy_ws(request)
    hdrs = forward_headers(request)
    hdrs.update(g.up.auth())
    body = await request.read() if request.can_read_body else None
    try:
        async with g.up.http.request(request.method, g.cfg.dash_url + request.path_qs, headers=hdrs, data=body,
                                     allow_redirects=False, timeout=aiohttp.ClientTimeout(total=None, sock_read=300)) as resp:
            out = web.StreamResponse(status=resp.status)
            for key, value in resp.headers.items():
                if key.lower() not in HOP_HEADERS and key.lower() not in ("set-cookie", "content-encoding"):
                    out.headers[key] = value
            await out.prepare(request)
            async for chunk in resp.content.iter_chunked(65536):
                await out.write(chunk)
            await out.write_eof()
            if request.method == "POST" and request.path in ("/api/create", "/api/destroy", "/api/delete-data"):
                asyncio.get_event_loop().create_task(_quiet(g.reconcile()))
            return out
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return json_error(502, "Dashboard interna non raggiungibile.")


async def _quiet(coro):
    try:
        await coro
    except Exception:  # noqa: BLE001 - background repair, retried by the loop
        pass


async def proxy_ws(request):
    g = gw(request)
    if request.get(SESSION_KEY) is None:
        return json_error(401, "Accesso richiesto.")
    if not request.path.startswith(UPSTREAM_WS):
        return json_error(404, "Percorso non disponibile.")
    protocols = [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
    target = g.cfg.dash_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + request.path_qs
    try:
        upstream = await g.up.http.ws_connect(target, headers=g.up.auth(), protocols=protocols, max_msg_size=64 * 1024 * 1024, heartbeat=None,
                                              timeout=aiohttp.ClientWSTimeout(ws_close=10))
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return json_error(502, "Flusso del desktop non raggiungibile.")
    server = web.WebSocketResponse(protocols=[upstream.protocol] if upstream.protocol else (), max_msg_size=64 * 1024 * 1024)
    await server.prepare(request)

    async def pump(src, dst):
        async for msg in src:
            if msg.type == WSMsgType.BINARY:
                await dst.send_bytes(msg.data)
            elif msg.type == WSMsgType.TEXT:
                await dst.send_str(msg.data)
            else:
                break
    tasks = [asyncio.ensure_future(pump(server, upstream)), asyncio.ensure_future(pump(upstream, server))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await upstream.close()
        await server.close()
    return server


def rpc_denied(payload, denials):
    errors = [{"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32001, "message": "forbidden: %s" % reason}} for msg_id, reason in denials]
    return web.json_response(errors if isinstance(payload, list) else errors[0], status=403)


async def proxy_mcp(request):
    """Scoped agent endpoint. One key, one desktop."""
    g = gw(request)
    if "token" in request.query or "api_key" in request.query:
        return json_error(400, "Credentials in the URL are not accepted. Send the key in the X-API-Key header.")
    key = request.headers.get("X-API-Key", "")
    if not key and request.headers.get("Authorization", "").startswith("Bearer "):
        key = request.headers["Authorization"][7:]
    for name in ("X-API-Key", "Authorization", "Mcp-Session-Id"):
        if len(request.headers.getall(name, [])) > 1:
            return json_error(400, "Repeated header: %s." % name)
    computer_id = g.store.computer_for_key(key) if key else None
    if computer_id is not None:
        return await computers.handle_mcp(request, computer_id)
    desktop_id = g.store.desktop_for_key(key) if key else None
    if desktop_id is None:
        await asyncio.sleep(0.3)
        return json_error(401, "Unknown or missing agent key.")
    # Each header that goes to the backend is read once and must be single. A repeated header could carry one
    # value for the check and another for the backend.
    hdrs = {"X-API-Key": key}
    for name in ("X-API-Key", "Authorization", "Mcp-Session-Id", "Accept", "Mcp-Protocol-Version", "Last-Event-ID"):
        if len(request.headers.getall(name, [])) > 1:
            return json_error(400, "Repeated header: %s." % name)
    for name in ("Accept", "Mcp-Protocol-Version", "Last-Event-ID"):
        if name in request.headers:
            hdrs[name] = request.headers[name]
    owner = (desktop_id, policy_key_id(key))
    # A session id belongs to the key that opened it. An id this console did not hand to this desktop is
    # answered like an expired session (404): the client starts a new one. It is never forwarded.
    session_id = request.headers.get("Mcp-Session-Id")
    if session_id is not None:
        if g.mcp_sessions.get(session_id) != owner:
            return json_error(404, "Unknown session. Initialize again.")
        hdrs["Mcp-Session-Id"] = session_id
    body = None
    listing = False
    if request.method == "POST":
        try:
            payload = json.loads(await request.read(), object_pairs_hook=_no_duplicate_keys)
        except ValueError:
            return json_error(400, "Body must be JSON-RPC without duplicate keys.")
        if isinstance(payload, list) and len(payload) > MAX_RPC_BATCH:
            return json_error(400, "At most %d messages per batch." % MAX_RPC_BATCH)
        # The backend receives exactly the bytes that were checked, never the caller's original text.
        body = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
        allowed, denials = policy.check_payload(desktop_id, payload)
        if not allowed:
            g.store.audit("agent:" + desktop_id, "mcp-denied", desktop_id, "; ".join(r for _, r in denials))
            return rpc_denied(payload, denials)
        listing = isinstance(payload, dict) and payload.get("method") == "tools/list"
        payload = policy.canonical(payload)
        body = json.dumps(payload).encode("utf-8")
    elif request.method not in ("GET", "DELETE"):
        return json_error(405, "Method not allowed.")
    try:
        async with g.up.http.request(request.method, g.cfg.api_url + "/mcp", headers=hdrs, data=body, allow_redirects=False,
                                     timeout=aiohttp.ClientTimeout(total=None, sock_read=600)) as resp:
            passthrough = {k: v for k, v in resp.headers.items() if k.lower() in ("content-type", "mcp-session-id", "cache-control")}
            issued = resp.headers.get("Mcp-Session-Id")
            if issued:
                if len(g.mcp_sessions) > 4000:
                    for stale in list(g.mcp_sessions)[:2000]:
                        g.mcp_sessions.pop(stale, None)
                g.mcp_sessions[issued] = owner
            if request.method == "DELETE" and session_id:
                g.mcp_sessions.pop(session_id, None)
            if listing and resp.status == 200:
                return web.Response(status=200, body=_filter_listing(await resp.read(), resp.headers.get("Content-Type", "")), headers=passthrough)
            out = web.StreamResponse(status=resp.status, headers=passthrough)
            await out.prepare(request)
            async for chunk in resp.content.iter_any():
                await out.write(chunk)
            await out.write_eof()
            return out
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return json_error(502, "Agent backend unreachable.")


_no_duplicate_keys = policy.no_duplicate_keys


def policy_key_id(key):
    """Fingerprint of an agent key, so that a session stays tied to the key that opened it."""
    import hashlib
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _filter_listing(raw, content_type):
    """Remove operator-only tools from a tools/list answer (plain JSON or SSE)."""
    def trim(message):
        tools = (message.get("result") or {}).get("tools") if isinstance(message, dict) else None
        if isinstance(tools, list):
            message["result"]["tools"] = policy.filter_tools(tools)
        return message
    text = raw.decode("utf-8", "replace")
    try:
        if content_type.startswith("text/event-stream"):
            lines = []
            for line in text.split("\n"):
                if line.startswith("data:"):
                    try:
                        line = "data: " + json.dumps(trim(json.loads(line[5:].strip())))
                    except ValueError:
                        pass
                lines.append(line)
            return "\n".join(lines).encode("utf-8")
        return json.dumps(trim(json.loads(text))).encode("utf-8")
    except ValueError:
        return raw


# ------------------------------------------------------------------- wiring
async def on_startup(app):
    g = app[GATEWAY_KEY]
    g.ensure_upstream_config()
    g._reconcile_task = asyncio.get_event_loop().create_task(g._reconcile_loop())


async def on_cleanup(app):
    g = app[GATEWAY_KEY]
    if g._reconcile_task:
        g._reconcile_task.cancel()
    await g.up.close()


def create_app(config=None):
    config = config or Config()
    app = web.Application(middlewares=[headers, guard], client_max_size=MAX_BODY)
    app[GATEWAY_KEY] = Gateway(config)
    app[GATEWAY_KEY].computers = computers.setup(app, app[GATEWAY_KEY], config.controller_url, config.controller_secret,
                                               config.guest_url, guest_cert=config.guest_tls_cert,
                                               controller_pin=config.controller_tls_sha256)
    chat.setup(app)
    fleet.setup(app)
    r = app.router
    r.add_get("/lab/healthz", healthz)
    r.add_get("/lab/login", login_page)
    r.add_get("/lab", static_page("console.html"))
    r.add_get("/lab/", static_page("console.html"))
    r.add_get("/lab/view/{id}", static_page("view.html"))
    r.add_get("/lab/workspace", static_page("workspace.html"))
    r.add_static("/lab/static/", STATIC, append_version=False)
    r.add_post("/lab/api/login", api_login)
    r.add_post("/lab/api/logout", api_logout)
    r.add_get("/lab/api/session", api_session)
    r.add_post("/lab/api/password", api_password)
    r.add_get("/lab/api/overview", api_overview)
    r.add_post("/lab/api/desktops", api_create)
    r.add_get("/lab/api/jobs/{job}", api_job)
    r.add_get("/lab/api/desktops/{id}/screenshot", api_screenshot)
    r.add_post("/lab/api/desktops/{id}/{action}", api_action)
    r.add_get("/lab/api/exports/{name}", api_export_download)
    r.add_delete("/lab/api/exports/{name}", api_export_delete)
    r.add_route("*", "/mcp", proxy_mcp)
    r.add_route("*", "/mcp/", proxy_mcp)
    r.add_route("*", "/{tail:.*}", proxy_http)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


async def serve(config):
    """The console on its port, and the guest channel on a second port when it is configured."""
    from .guest import create_guest_app
    app = create_app(config)
    # No handler_cancellation: a caller that hangs up must not stop a password change or a key rotation halfway
    # (review round 3, #13 and #14). Agent calls stop on hang-up through computers.until_disconnect.
    sites = [(web.AppRunner(app, access_log=None), config.listen_port, None)]
    if config.guest_url and app[COMPUTERS_KEY].enabled and app[COMPUTERS_KEY].guest_pin:
        sites.append((web.AppRunner(create_guest_app(app[COMPUTERS_KEY].hub), access_log=None), config.guest_port,
                      computers.guest_tls_context(config.guest_tls_cert, config.guest_tls_key)))
    runners = [runner for runner, _, _ in sites]
    try:
        for runner, port, tls in sites:
            await runner.setup()
            await web.TCPSite(runner, "0.0.0.0", port, ssl_context=tls).start()
        await asyncio.Event().wait()
    finally:
        for runner in reversed(runners):
            await runner.cleanup()


def main():
    config = Config()
    if not config.token:
        raise SystemExit("SCREENBOX_API_TOKEN is not set")
    asyncio.run(serve(config))


if __name__ == "__main__":
    main()
