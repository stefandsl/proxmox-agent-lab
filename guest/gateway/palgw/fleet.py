"""Fleet keys, the fleet API and the fleet MCP (docs/PLAN-AGENT-API.md 2.2).

A fleet key (`palf_...`) is made by the operator in the dashboard. It may create computers and use them, within the
controller's quota, and it sees and changes only the computers it created. It is sent as `Authorization: Bearer`.
No cookie is involved, so there is no cross-site request to guard against; the dashboard routes that manage keys
need the operator session and its CSRF token like every other dashboard route.
"""

import asyncio
import json
import re
import time

from aiohttp import web

from . import computers, policy
from .controller import ControllerError
from .keys import COMPUTERS_KEY, SESSION_KEY

PROTOCOL_VERSION = "2025-06-18"
FAIL_WINDOW = 300
FAIL_LIMIT = 20
CREATE_WAIT_SECONDS = 600
LABEL_MAX = 60
# A name that is the secret of some service: the usual key prefixes, or one long run of key characters.
SECRET_LIKE = re.compile(r"^(sk|pk|rk|ghp|gho|github_pat|xox[abps]|AKIA|AIza)[-_A-Za-z0-9]{12,}|[A-Za-z0-9_\-]{40,}")
MAX_BATCH = 16


def json_error(status, message):
    return web.json_response({"error": message}, status=status)


def svc(request):
    return request.app[COMPUTERS_KEY]


def _job_view(job):
    """The job for its fleet key. A new agent key in it is delivered once (computers.deliver_job)."""
    return computers.deliver_job(job, hidden=("task", "owner"))


def still_active(s, record):
    """A key revoked while a request was waiting (body, batch, long create) stops here."""
    return s.g.store.fleet_key_active(record["id"])


# ------------------------------------------------------------------ authentication
async def authenticate(request):
    """The active key record for the request, or an error response. Failures are counted per source address."""
    failures = request.app.setdefault("fleet_failures", {})
    address = request.remote or "?"
    now = time.time()
    recent = [t for t in failures.get(address, []) if now - t < FAIL_WINDOW]
    failures[address] = recent
    if len(recent) >= FAIL_LIMIT:
        return None, json_error(429, "Too many failed attempts. Try again in a few minutes.")
    headers = request.headers.getall("Authorization", [])
    key = headers[0][7:].strip() if len(headers) == 1 and headers[0].startswith("Bearer ") else ""
    record = svc(request).g.store.fleet_key_for(key)
    if record is None:
        recent.append(now)
        await asyncio.sleep(0.3)
        return None, json_error(401, "Unknown, revoked or missing fleet key.")
    return record, None


def own_computer(request, record):
    """The computer id of the path when this key created it; otherwise a 404 that says nothing more."""
    computer_id = request.match_info["id"]
    row = svc(request).g.store.computer(computer_id) if policy.DESKTOP_ID_RE.match(computer_id) else None
    if row is None or row.get("owner_key") != record["id"]:
        return None
    return computer_id


def actor(record):
    return "fleet:%s" % record["label"]


# ------------------------------------------------------------------ shared operations
async def list_own(s, record):
    machines = await s.overview()
    if not machines.get("enabled"):
        raise ControllerError("I computer su richiesta non sono attivi in questa installazione.", 404)
    if not machines.get("ok"):
        raise ControllerError(machines.get("error") or "Il controller del nodo non risponde.", 502)
    keep = ("id", "label", "type", "type_label", "os", "vmid", "state", "cores", "memory_mb", "disk_gb", "app_tools", "created_at")
    return [{k: item.get(k) for k in keep} for item in machines["items"] if item.get("owner_key") == record["id"]]


async def types_and_quota(s):
    catalog, quota = await asyncio.gather(s.ctl.catalog(), s.ctl.quota())
    return {"types": catalog, "quota": quota}


async def run_tool(s, computer_id, name, arguments, record, request=None):
    """One tool of an owned computer. The owner and the key are checked again inside power (under the lock)."""
    agent = s.agent_for(computer_id, valid=lambda: _owned(s, record, computer_id) and still_active(s, record))
    try:
        call = agent.call_tool(name, arguments if arguments is not None else {})
        return await (computers.until_disconnect(request, call) if request is not None else call)
    finally:
        await agent.close()


async def wait_job(s, job, seconds):
    deadline = time.time() + seconds
    while job["state"] == "running" and time.time() < deadline:
        await asyncio.sleep(1)
    return job


# ------------------------------------------------------------------ REST API
async def api_types(request):
    record, error = await authenticate(request)
    if error:
        return error
    try:
        return web.json_response(await types_and_quota(svc(request)))
    except ControllerError as err:
        return json_error(err.status or 502, str(err))


async def api_list(request):
    record, error = await authenticate(request)
    if error:
        return error
    try:
        return web.json_response({"computers": await list_own(svc(request), record)})
    except ControllerError as err:
        return json_error(err.status or 502, str(err))


async def api_create(request):
    record, error = await authenticate(request)
    if error:
        return error
    s = svc(request)
    try:
        body = await request.json()
    except ValueError:
        return json_error(400, "Body must be JSON.")
    error, values = await computers.check_create(s, body)
    if error is not None:
        return error
    if not still_active(s, record):
        return json_error(401, "Unknown, revoked or missing fleet key.")
    try:
        job = s.create(*values, actor(record), owner=record["id"])
    except ControllerError as err:
        return json_error(err.status or 409, str(err))
    return web.json_response(_job_view(job), status=202)


async def api_job(request):
    record, error = await authenticate(request)
    if error:
        return error
    svc(request).prune_jobs()
    job = svc(request).g.jobs.get(request.match_info["job"])
    if job is None or job.get("owner") != record["id"]:
        return json_error(404, "Job not found.")
    return web.json_response(_job_view(job))


async def _confirm(request, computer_id):
    try:
        body = await request.json() if request.can_read_body else {}
    except ValueError:
        body = {}
    return isinstance(body, dict) and body.get("confirm") == computer_id


async def api_action(request):
    record, error = await authenticate(request)
    if error:
        return error
    s = svc(request)
    computer_id = own_computer(request, record)
    if computer_id is None:
        return json_error(404, "Computer not found.")
    action = request.match_info["action"]
    if action in ("start", "stop"):
        try:
            async with s.g.lock_for("computer:" + computer_id):
                if own_computer(request, record) != computer_id or not still_active(s, record):
                    return json_error(404, "Computer not found.")
                await s.ctl.action(computer_id, action)
        except ControllerError as err:
            return json_error(502, str(err))
        s.shots.pop(computer_id, None)
        s.g.store.audit(actor(record), "computer-" + action, computer_id)
        return web.json_response({"ok": True})
    if action == "reset":
        if not await _confirm(request, computer_id):
            return json_error(400, "Reset needs {\"confirm\": \"<computer id>\"}.")
        if own_computer(request, record) != computer_id or not still_active(s, record):
            return json_error(404, "Computer not found.")
        try:
            job = s.reset(computer_id, actor(record), owner=record["id"])
        except ControllerError as err:
            return json_error(err.status or 409, str(err))
        return web.json_response(_job_view(job), status=202)
    return json_error(404, "Unknown action.")


async def api_delete(request):
    record, error = await authenticate(request)
    if error:
        return error
    s = svc(request)
    computer_id = own_computer(request, record)
    if computer_id is None:
        return json_error(404, "Computer not found.")
    if not await _confirm(request, computer_id):
        return json_error(400, "Delete needs {\"confirm\": \"<computer id>\"}.")
    if own_computer(request, record) != computer_id or not still_active(s, record):
        return json_error(404, "Computer not found.")
    try:
        job = s.destroy(computer_id, actor(record), owner=record["id"])
    except ControllerError as err:
        return json_error(err.status or 409, str(err))
    return web.json_response(_job_view(job), status=202)


async def api_tools(request):
    record, error = await authenticate(request)
    if error:
        return error
    computer_id = own_computer(request, record)
    if computer_id is None:
        return json_error(404, "Computer not found.")
    return web.json_response({"tools": svc(request).agent_for(computer_id).tool_list()})


async def api_tool_call(request):
    record, error = await authenticate(request)
    if error:
        return error
    computer_id = own_computer(request, record)
    if computer_id is None:
        return json_error(404, "Computer not found.")
    try:
        arguments = json.loads(await request.read() or b"{}", object_pairs_hook=policy.no_duplicate_keys)
    except ValueError:
        return json_error(400, "Body must be a JSON object without duplicate keys.")
    if own_computer(request, record) != computer_id or not still_active(svc(request), record):
        return json_error(404, "Computer not found.")
    try:
        result = await run_tool(svc(request), computer_id, request.match_info["name"], arguments, record, request)
    except ValueError as err:
        return json_error(400, str(err))
    except (ControllerError, ConnectionError, OSError, asyncio.TimeoutError) as err:
        return json_error(502, "Computer unreachable: %s" % err)
    return web.json_response(result)


# ------------------------------------------------------------------ fleet MCP
def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


_ID = {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,30}$"}
FLEET_TOOLS = (
    {"name": "computer_types", "description": "Computer types this lab offers and the quota in use.", "inputSchema": _schema({})},
    {"name": "computers_list", "description": "The computers this key created, with state and whether app tools are online.",
     "inputSchema": _schema({})},
    {"name": "computer_create", "description": ("Create a computer (a Proxmox VM cloned from the type's template). Waits up to "
                                                "10 minutes; returns the computer's own agent key once, or a job id to follow."),
     "inputSchema": _schema({"id": _ID, "type": {"type": "string"}, "label": {"type": "string", "maxLength": LABEL_MAX}}, ("id", "type"))},
    {"name": "computer_job", "description": "State of a create, reset or delete job started with this key.",
     "inputSchema": _schema({"job": {"type": "string"}}, ("job",))},
    {"name": "computer_power", "description": "Start or stop one of this key's computers.",
     "inputSchema": _schema({"computer": _ID, "action": {"type": "string", "enum": ["start", "stop"]}}, ("computer", "action"))},
    {"name": "computer_reset", "description": "Recreate a computer from its clean template. Its data is lost. Returns a job.",
     "inputSchema": _schema({"computer": _ID, "confirm": _ID}, ("computer", "confirm"))},
    {"name": "computer_delete", "description": "Delete a computer and its disk. Returns a job.",
     "inputSchema": _schema({"computer": _ID, "confirm": _ID}, ("computer", "confirm"))},
    {"name": "computer_tools", "description": "The tools of one computer (screen tools; app and shell tools when its guest agent is online).",
     "inputSchema": _schema({"computer": _ID}, ("computer",))},
    {"name": "computer_use", "description": "Run one tool of one of this key's computers, for example screenshot, click, desktop, shell.",
     "inputSchema": _schema({"computer": _ID, "tool": {"type": "string"}, "arguments": {"type": "object"}}, ("computer", "tool"))},
)


def _text(value, is_error=False):
    result = {"content": [{"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}]}
    if is_error:
        result["isError"] = True
    return result


def _owned(s, record, computer_id):
    row = s.g.store.computer(computer_id) if isinstance(computer_id, str) and policy.DESKTOP_ID_RE.match(computer_id) else None
    return row is not None and row.get("owner_key") == record["id"]


async def _fleet_tool(s, record, name, args):
    """Run one fleet tool. Returns an MCP tool result; raises ValueError for bad arguments."""
    if not still_active(s, record):
        return _text("the fleet key was revoked", True)
    def need(*keys):
        allowed = {p for t in FLEET_TOOLS if t["name"] == name for p in t["inputSchema"]["properties"]}
        extra = sorted(set(args) - allowed)
        if extra:
            raise ValueError("unexpected arguments: %s" % ", ".join(extra))
        missing = [k for k in keys if k not in args]
        if missing:
            raise ValueError("missing arguments: %s" % ", ".join(missing))
    if name == "computer_types":
        need()
        return _text(await types_and_quota(s))
    if name == "computers_list":
        need()
        return _text({"computers": await list_own(s, record)})
    if name == "computer_job":
        need("job")
        s.prune_jobs()
        job = s.g.jobs.get(args["job"]) if isinstance(args["job"], str) else None
        if job is None or job.get("owner") != record["id"]:
            return _text("job not found", True)
        return _text(_job_view(job))
    if name == "computer_create":
        need("id", "type")
        error, values = await computers.check_create(s, args)
        if error is not None:
            return _text(json.loads(error.body)["error"], True)
        if not still_active(s, record):
            return _text("the fleet key was revoked", True)
        try:
            job = s.create(*values, actor(record), owner=record["id"])
        except ControllerError as err:
            return _text(str(err), True)
        await wait_job(s, job, CREATE_WAIT_SECONDS)
        if job["state"] == "failed":
            return _text("create failed: %s" % job["error"], True)
        if not still_active(s, record):
            return _text("the fleet key was revoked while the computer was being created", True)
        return _text(_job_view(job))
    computer_id = args.get("computer")
    if not _owned(s, record, computer_id):
        need("computer")
        return _text("computer not found", True)
    if name == "computer_power":
        need("computer", "action")
        if args["action"] not in ("start", "stop"):
            raise ValueError("action must be start or stop")
        async with s.g.lock_for("computer:" + computer_id):
            if not _owned(s, record, computer_id) or not still_active(s, record):
                return _text("computer not found", True)
            await s.ctl.action(computer_id, args["action"])
        s.shots.pop(computer_id, None)
        s.g.store.audit(actor(record), "computer-" + args["action"], computer_id)
        return _text({"ok": True})
    if name in ("computer_reset", "computer_delete"):
        need("computer", "confirm")
        if args["confirm"] != computer_id:
            return _text("confirm must repeat the computer id", True)
        try:
            job = (s.reset if name == "computer_reset" else s.destroy)(computer_id, actor(record), owner=record["id"])
        except ControllerError as err:
            return _text(str(err), True)
        return _text(_job_view(job))
    if name == "computer_tools":
        need("computer")
        return _text({"tools": s.agent_for(computer_id).tool_list()})
    if name == "computer_use":
        need("computer", "tool")
        return await run_tool(s, computer_id, args["tool"], args.get("arguments"), record)
    raise ValueError("unknown tool: %s" % name)


async def _rpc_one(s, record, msg):
    if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid JSON-RPC message"}}
    msg_id, method = msg.get("id"), msg["method"]
    if method.startswith("notifications/"):
        return None
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "params must be an object"}}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                                                           "serverInfo": {"name": "pal-fleet", "version": "1.0.0"}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [dict(t) for t in FLEET_TOOLS]}}
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        if not isinstance(name, str) or name not in {t["name"] for t in FLEET_TOOLS} or not isinstance(args, dict):
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": "unknown tool or bad arguments"}}
        try:
            result = await _fleet_tool(s, record, name, args)
        except ValueError as err:
            return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32602, "message": str(err)}}
        except (ControllerError, ConnectionError, OSError, asyncio.TimeoutError) as err:
            result = _text("%s failed: %s" % (name, err), True)
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "unknown method: %s" % method}}


async def mcp(request):
    record, error = await authenticate(request)
    if error:
        return error
    if request.method == "DELETE":
        return web.Response(status=204)
    if request.method != "POST":
        return json_error(405, "This endpoint answers POST with JSON only.")
    try:
        payload = json.loads(await request.read(), object_pairs_hook=policy.no_duplicate_keys)
    except ValueError:
        return json_error(400, "Body must be JSON-RPC without duplicate keys.")
    s = svc(request)
    if isinstance(payload, list):
        if not payload or len(payload) > MAX_BATCH:
            return json_error(400, "A batch holds 1 to %d messages." % MAX_BATCH)
        replies = [r for r in [await _rpc_one(s, record, m) for m in payload] if r is not None]
        return web.json_response(replies) if replies else web.Response(status=202)
    reply = await _rpc_one(s, record, payload)
    return web.json_response(reply) if reply is not None else web.Response(status=202)


# ------------------------------------------------------------------ dashboard: manage keys (operator session)
async def keys_list(request):
    return web.json_response({"keys": svc(request).g.store.fleet_keys()})


async def keys_create(request):
    try:
        body = await request.json()
    except ValueError:
        body = {}
    label = str(body.get("label", "") if isinstance(body, dict) else "").strip()[:LABEL_MAX]
    if SECRET_LIKE.search(label):
        # A real case: an API key of another service pasted here as the name. A name is stored and shown in clear.
        return json_error(400, "Il nome sembra una chiave segreta. Qui serve solo un nome, per esempio: agente di prova. "
                                         "La chiave API di Anthropic si imposta nel Workspace, in Impostazioni agente.")
    if not label:
        return json_error(400, "Dare un nome alla chiave, per esempio il nome dell'agente che la userà.")
    store = svc(request).g.store
    key_id, key = store.new_fleet_key(label)
    store.audit(request[SESSION_KEY]["username"], "fleet-key-created", key_id, label)
    return web.json_response({"id": key_id, "key": key, "label": label})


async def keys_revoke(request):
    store = svc(request).g.store
    key_id = request.match_info["id"]
    if not any(k["id"] == key_id for k in store.fleet_keys()):
        return json_error(404, "Chiave non trovata.")
    store.revoke_fleet_key(key_id)
    store.audit(request[SESSION_KEY]["username"], "fleet-key-revoked", key_id)
    return web.json_response({"ok": True})


def setup(app):
    r = app.router
    r.add_get("/fleet/v1/types", api_types)
    r.add_get("/fleet/v1/computers", api_list)
    r.add_post("/fleet/v1/computers", api_create)
    r.add_get("/fleet/v1/jobs/{job}", api_job)
    r.add_get("/fleet/v1/computers/{id}/tools", api_tools)
    r.add_post("/fleet/v1/computers/{id}/tools/{name}", api_tool_call)
    r.add_post("/fleet/v1/computers/{id}/{action}", api_action)
    r.add_delete("/fleet/v1/computers/{id}", api_delete)
    r.add_route("*", "/fleet/mcp", mcp)
    r.add_get("/lab/api/fleet-keys", keys_list)
    r.add_post("/lab/api/fleet-keys", keys_create)
    r.add_post("/lab/api/fleet-keys/{id}/revoke", keys_revoke)
