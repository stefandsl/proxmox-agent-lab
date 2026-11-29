"""Fake of the upstream Screenbox server and dashboard, for fixture tests only.

It follows the contract read from the pinned upstream source (http_api.py,
access.py, tools/*.py, dashboard/server.py): admin Bearer token on /api, agent
keys on /mcp with the assignment rule, SSE answers on /mcp, a viewer page that
opens a WebSocket on /vnc/<id>. Results obtained with it are PASS (fixture).
"""

import asyncio
import base64
import hashlib
import json
import re
import secrets
import struct
import time
import zlib

from aiohttp import WSMsgType, web

FAKE_KEY = web.AppKey("fake")

TOOLS = ["desktop_screenshot", "desktop_look", "desktop_click", "desktop_type", "desktop_key", "desktop_shell", "desktop_batch",
         "desktop_help", "desktop_chrome", "desktop_window", "desktop_file", "desktop_manage", "desktop_debug",
         "desktop_add_knowledge", "desktop_knowledge_search", "desktop_compile_knowledge", "desktop_merge_knowledge",
         "screenbox_info", "screenbox_logs"]
HOME = "/home/screenbox"


def png(color, width=480, height=300):
    """A small PNG with a vertical gradient of the given colour (big enough to look like a real screen)."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    rows = b""
    for y in range(height):
        k = 0.55 + 0.45 * y / height
        px = bytes((int(r * k), int(g * k), int(b * k)))
        noise = bytes(((y * 7 + x * 13) % 9 for x in range(width)))
        rows += b"\x00" + b"".join(bytes((min(255, px[0] + n), min(255, px[1] + n), min(255, px[2] + n))) for n in noise)

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b"")


class Fake:
    def __init__(self, token, max_desktops=3):
        self.token = token
        self.max = max_desktops
        self.desktops = {}      # id -> dict(state, label, created_at, container, home{path: bytes}, page, typed)
        self.agents = {}        # agent_id -> key hash
        self.assign = {}        # desktop -> agent
        self.calls = []
        self.create_delay = 0.3
        self.mcp_bodies = []
        self.session_count = 0
        self.open_targets = set()
        self.sockets = set()

    # ---- auth ---------------------------------------------------------------
    def admin(self, request):
        return request.headers.get("Authorization", "") == "Bearer " + self.token

    def identity(self, request):
        key = request.headers.get("X-API-Key", "")
        if not key and request.headers.get("Authorization", "").startswith("Bearer "):
            key = request.headers["Authorization"][7:]
        if not key:
            key = request.query.get("token", "")
        if key == self.token:
            return "admin", "admin"
        digest = hashlib.sha256(key.encode()).hexdigest()
        for agent, stored in self.agents.items():
            if stored == digest:
                return agent, "agent"
        return None, "anonymous"

    def fresh_container(self):
        return {"tmp": {}, "page": {"url": "about:blank", "title": "", "text": "", "bg": "#1b2b44"}, "typed": ""}

    # ---- HTTP API -------------------------------------------------------------
    async def health(self, request):
        return web.json_response({"ok": True, "desktops": len(self.desktops), "issues": [], "ts": time.time()})

    def _listing(self):
        return [{"id": did, "name": "screenbox-" + did, "state": d["state"], "label": d["label"], "created_at": d["created_at"],
                 "resolution": "1280x800", "image": None, "assigned_to": self.assign.get(did), "rdp_port": 0, "vnc_port": 0}
                for did, d in self.desktops.items()]

    async def api(self, request):
        if not self.admin(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        path = request.path
        body = await request.json() if request.can_read_body else {}
        self.calls.append((request.method, path, body))
        if path == "/api/desktop/list":
            return web.json_response(self._listing())
        if path == "/api/desktop/status":
            d = self.desktops.get(request.query.get("id", ""))
            return web.json_response({"state": d["state"]} if d else {"error": "Not found"}, status=200 if d else 404)
        if path == "/api/desktop/create":
            did = body.get("id", "").strip()
            if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$", did):
                return web.json_response({"error": "Invalid desktop id"}, status=500)
            active = [d for d in self.desktops.values() if d["state"] in ("running", "paused")]
            existing = self.desktops.get(did)
            if existing and existing["state"] == "running":
                return web.json_response({"ok": True, "desktop_id": did, "state": "running"})
            if len(active) >= self.max:
                return web.json_response({"error": "Maximum desktops (%d) reached. Destroy or pause existing desktops first." % self.max}, status=500)
            await asyncio.sleep(self.create_delay)
            home = existing["home"] if existing else {}
            self.desktops[did] = dict({"state": "running", "label": body.get("label", ""), "created_at": time.time(), "home": home},
                                      **self.fresh_container())
            return web.json_response({"ok": True, "desktop_id": did, "state": "running"})
        if path == "/api/desktop/destroy":
            d = self.desktops.get(body.get("id", ""))
            if d:
                d.update(self.fresh_container(), state="saved")
            return web.json_response({"ok": True, "destroyed": True})
        if path == "/api/desktop/delete-data":
            did = body.get("id", "")
            deleted = self.desktops.pop(did, None) is not None
            return web.json_response({"ok": True, "desktop_id": did, "deleted": deleted})
        if path == "/api/desktop/control":
            d = self.desktops.get(body.get("id", ""))
            action = body.get("action")
            if action not in ("pause", "resume", "unpause", "stop", "start"):
                return web.json_response({"error": "Invalid action: %s" % action}, status=400)
            if d and action == "stop" and d["state"] in ("running", "paused"):
                kept = d["tmp"]                                   # the container file system stays
                d.update(self.fresh_container(), state="stopped")   # running programs (RAM) are lost
                d["tmp"] = kept
            elif d and action == "start" and d["state"] == "stopped":
                d["state"] = "running"
            return web.json_response({"ok": True, "action": action})
        if path == "/api/desktop/screenshot":
            d = self.desktops.get(request.query.get("id", ""))
            if not d:
                return web.Response(status=404, text="Desktop not found")
            if d["state"] != "running":
                return web.Response(status=503, text="Screenshot unavailable")
            return web.Response(body=png(d["page"]["bg"]), content_type="image/jpeg")
        if path == "/api/desktop/ip":
            did = request.query.get("id", "")
            if did not in self.desktops:
                return web.json_response({"error": "Not found"}, status=404)
            n = sorted(self.desktops).index(did)
            return web.json_response({"id": did, "ip": "172.30.0.%d" % (130 + n),
                                      "networks": {"pal_desktops": "172.30.0.%d" % (130 + n), "bridge": "172.17.0.%d" % (2 + n)}})
        if path == "/api/agent/register":
            agent = body.get("agent_id", "").strip()
            if not agent:
                return web.json_response({"error": "agent_id required"}, status=400)
            if agent in self.agents:
                return web.json_response({"error": "Agent '%s' already exists" % agent}, status=409)
            return web.json_response({"agent_id": agent, "api_key": self._new_key(agent)})
        if path == "/api/agent/reset-key":
            agent = body.get("agent_id", "")
            if agent not in self.agents:
                return web.json_response({"error": "Agent not found"}, status=404)
            return web.json_response({"agent_id": agent, "api_key": self._new_key(agent)})
        if path == "/api/agent/delete":
            agent = body.get("agent_id", "")
            self.assign = {d: a for d, a in self.assign.items() if a != agent}
            return web.json_response({"ok": True} if self.agents.pop(agent, None) else {"error": "Agent not found"})
        if path == "/api/desktop/assignments":
            return web.json_response([{"desktop_id": d, "agent_id": a, "display_name": a} for d, a in self.assign.items()])
        if path == "/api/desktop/assign":
            did, agent = body.get("desktop_id", ""), body.get("agent_id", "")
            if self.assign.get(did) not in (None, agent):
                return web.json_response({"error": "Desktop '%s' already assigned to '%s'" % (did, self.assign[did])}, status=409)
            self.assign[did] = agent
            return web.json_response({"ok": True})
        if path == "/api/desktop/unassign":
            return web.json_response({"ok": True} if self.assign.pop(body.get("desktop_id", ""), None) else {"error": "Desktop not assigned"})
        return web.json_response({"error": "not implemented in the fake: %s" % path}, status=404)

    def _new_key(self, agent):
        key = "sbk_" + secrets.token_hex(24)
        self.agents[agent] = hashlib.sha256(key.encode()).hexdigest()
        return key

    # ---- MCP ----------------------------------------------------------------
    async def mcp(self, request):
        if request.method != "POST":
            return web.Response(status=405)
        agent, role = self.identity(request)
        message = await request.json()
        if "id" not in message:
            return web.Response(status=202)
        method = message.get("method")
        self.mcp_bodies.append(await request.text())
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "screenbox-fake", "version": "0.16.1"}}
            self.session_count += 1
            body = {"jsonrpc": "2.0", "id": message["id"], "result": result}
            return web.Response(text="event: message\ndata: %s\n\n" % json.dumps(body), content_type="text/event-stream",
                                headers={"Mcp-Session-Id": "sess-%s-%d" % (agent, self.session_count)})
        elif method == "tools/list":
            result = {"tools": [{"name": n, "inputSchema": {"type": "object", "properties": {"desktop_id": {"type": "string"}}}} for n in TOOLS]}
        elif method == "tools/call":
            params = message.get("params") or {}
            text, is_error, extra = self._tool(agent, role, params.get("name"), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}] + extra, "isError": is_error}
        else:
            body = {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Method not found"}}
            return web.Response(text="event: message\ndata: %s\n\n" % json.dumps(body), content_type="text/event-stream")
        body = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        return web.Response(text="event: message\ndata: %s\n\n" % json.dumps(body), content_type="text/event-stream")

    def _tool(self, agent, role, name, args):
        did = args.get("desktop_id")
        self.calls.append(("MCP", name, dict(args, _agent=agent)))
        if role == "anonymous":
            return "Authentication required. Register: desktop_manage(action='register', ...)", True, []
        if name == "screenbox_info":
            return "desktops: " + ", ".join(sorted(self.desktops)), False, []
        if name == "desktop_help":
            return "screenshot -> look -> click", False, []
        if name == "desktop_manage" and args.get("action") == "list":
            mine = [d for d in self.desktops if role == "admin" or self.assign.get(d) in (None, agent)]
            return json.dumps(mine), False, []
        d = self.desktops.get(did)
        if d is None:
            return "Desktop '%s' not found" % did, True, []
        owner = self.assign.get(did)
        if getattr(self, "assign_enforced", True) and role != "admin" and owner and owner != agent:
            return "Desktop '%s' is assigned to agent '%s'. Only admin can reassign." % (did, owner), True, []
        if d["state"] != "running":
            return "Desktop '%s' is not running (state: %s)" % (did, d["state"]), True, []
        if name == "desktop_shell":
            # Same envelope as the real backend (first real CI run): JSON with exit_code, stdout, stderr.
            out = self._shell(d, args.get("command", ""), did)
            return json.dumps({"exit_code": 0, "stdout": out + "\n" if out else "", "stderr": ""}), False, []
        if name == "desktop_file":
            return self._file(d, args), False, []
        if name == "desktop_screenshot":
            return "screenshot", False, [{"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(png(d["page"]["bg"])).decode()}]
        if name == "desktop_chrome":
            action = args.get("action")
            if action == "navigate":
                url = args.get("url", "")
                d["typed"] = ""
                # A page served by a local HTTP server in the workspace (as the acceptance test does) or a file URL.
                local = "/home/screenbox/workspace/" + url.split("/", 3)[3] if url.startswith("http://127.0.0.1:8099/") else None
                if url.startswith("file://") or local:
                    exists = self._read(d, local or url[7:]) is not None
                    d["page"] = {"url": url, "title": "Demo" if exists else "File not found", "text": "before" if exists else "ERR_FILE_NOT_FOUND",
                                 "bg": "#ffffff" if exists else "#444444", "doc_title": "pal demo" if exists else ""}
                else:
                    d["page"] = {"url": url, "title": url, "text": "", "bg": "#dddddd"}
                return json.dumps({"navigated": True, "url": url}), False, []
            if action == "eval":
                # The real desktop browser refuses script evaluation (its policy), as seen in the first real CI run.
                return json.dumps({"error": "Evaluating a string as JavaScript violates the following Content Security Policy"}), False, []
            if action == "page_read":
                # Shape of the real answer: the document title, the page text, the address.
                return json.dumps({"chars": len(d["page"]["text"]), "selector": "body", "text": d["page"]["text"],
                                   "title": d["page"].get("doc_title", ""), "url": d["page"]["url"]}), False, []
            if action in ("page_map", "page_info"):
                return json.dumps({"u": d["page"]["url"], "t": d["page"]["title"], "text": d["page"]["text"]}), False, []
            return json.dumps({"ok": True}), False, []
        if name == "desktop_type":
            d["typed"] += args.get("text", "")
            return json.dumps({"typed": True}), False, []
        if name == "desktop_key":
            if args.get("keys", "").lower() in ("return", "enter") and d["page"]["title"] == "Demo":
                d["page"].update(text="RECEIVED " + d["typed"], bg="#00c853", doc_title="done")
            return json.dumps({"pressed": args.get("keys")}), False, []
        if name == "desktop_click":
            return json.dumps({"clicked": [args.get("x"), args.get("y")]}), False, []
        return json.dumps({"ok": True, "tool": name}), False, []

    @staticmethod
    def _norm(path):
        return path.replace("~", HOME, 1) if path.startswith("~") else path

    def _read(self, d, path):
        path = self._norm(path)
        if path.startswith(HOME + "/"):
            return d["home"].get(path)
        return d["tmp"].get(path)

    def _write(self, d, path, data):
        path = self._norm(path)
        (d["home"] if path.startswith(HOME + "/") else d["tmp"])[path] = data

    def _file(self, d, args):
        action, path = args.get("action"), args.get("path", "")
        if action == "upload":
            data = base64.b64decode(args.get("content_base64", ""))
            self._write(d, path, data)
            return json.dumps({"uploaded": True, "path": path, "size": len(data)})
        if action == "download":
            data = self._read(d, path)
            if data is None:
                return json.dumps({"error": "File not found: %s" % path})
            return json.dumps({"path": path, "size": len(data), "content_base64": base64.b64encode(data).decode()})
        if action == "list":
            prefix = self._norm(path or HOME).rstrip("/") + "/"
            return json.dumps({"output": "\n".join(sorted(p for p in list(d["home"]) + list(d["tmp"]) if p.startswith(prefix)))})
        return json.dumps({"error": "Unknown file action: %s" % action})

    def _shell(self, d, command, did=""):
        """A tiny interpreter for the commands the console and the tests send."""
        out = []
        if command.startswith("for t in "):          # the network probe of the acceptance test
            targets = command[len("for t in "):].split(";", 1)[0].split()
            opened = self.open_targets
            return "\n".join(("OPEN " if t in opened else "closed ") + t for t in targets)
        if "/dev/tcp/1.1.1.1/443" in command:
            return "up"
        if command.startswith("ls /data/screenbox"):
            return "desktops\n---\n%s\n---\ndb-hidden" % did
        if command == "echo $DESKTOP_ID":
            return did
        m = re.match(r"test -s (\S+) && echo yes$", command)
        if m:
            return "yes" if self._read(d, m.group(1)) else ""
        command = command.replace(" 2>&1", "")
        for part in [p.strip() for p in re.split(r"&&|;", command) if p.strip()]:
            m = re.match(r"mkdir -p (\S+)$", part)
            if m:
                self._write(d, m.group(1).rstrip("/") + "/.keep", b"")
                continue
            m = re.match(r"echo (.+?) > (\S+)$", part)
            if m:
                self._write(d, m.group(2), (m.group(1).strip("'\"") + "\n").encode())
                continue
            m = re.match(r"cat (\S+)", part)
            if m:
                data = self._read(d, m.group(1))
                out.append(data.decode().rstrip("\n") if data is not None else "cat: %s: No such file or directory" % m.group(1))
                continue
            m = re.match(r"du -sm (\S+)", part)
            if m:
                prefix = self._norm(m.group(1)).rstrip("/") + "/"
                if any(p.startswith(prefix) for p in d["home"]):
                    out.append("1")
                continue
            m = re.match(r"tar -czf (\S+) -C (\S+) (\S+)$", part)
            if m:
                import io
                import tarfile
                prefix = self._norm(m.group(2)).rstrip("/") + "/" + m.group(3) + "/"
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                    for path, data in sorted(d["home"].items()):
                        if path.startswith(prefix):
                            info = tarfile.TarInfo(path[len(self._norm(m.group(2)).rstrip("/")) + 1:])
                            info.size = len(data)
                            tar.addfile(info, io.BytesIO(data))
                self._write(d, m.group(1), buf.getvalue())
                continue
            m = re.match(r"rm -f (\S+)$", part)
            if m:
                d["home"].pop(self._norm(m.group(1)), None)
                d["tmp"].pop(self._norm(m.group(1)), None)
                continue
            m = re.match(r"echo (.+)$", part)
            if m:
                out.append(m.group(1).strip("'\""))
                continue
            if part in ("id", "id -un"):
                out.append("screenbox")
                continue
            out.append("sh: %s: not simulated" % part.split()[0])
        return "\n".join(out)

    # ---- dashboard ------------------------------------------------------------
    def dash_ok(self, request):
        return self.admin(request) or request.cookies.get("sb_token") == self.token

    async def view(self, request):
        if not self.dash_ok(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        did = request.query.get("id", "")
        page = """<!doctype html><html><head><meta charset="utf-8"><title>view %s</title>
<style>html,body{margin:0;height:100%%;background:#0d1217}canvas{width:100%%;height:100%%;display:block}</style></head>
<body><canvas id="screen" width="320" height="200" data-color=""></canvas><script>
const c=document.getElementById('screen'),x=c.getContext('2d');
const ws=new WebSocket((location.protocol==='https:'?'wss:':'ws:')+'//'+location.host+'/vnc/%s');
ws.onmessage=e=>{const m=String(e.data);if(m.startsWith('color:')){const v=m.slice(6);c.dataset.color=v;x.fillStyle=v;x.fillRect(0,0,320,200);}};
c.addEventListener('click',()=>ws.send('click'));
</script></body></html>""" % (did, did)
        response = web.Response(text=page, content_type="text/html")
        response.set_cookie("sb_token", self.token)   # the real dashboard can set this cookie: the gateway must strip it
        return response

    async def vnc(self, request):
        if not self.dash_ok(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        did = request.match_info["id"]
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.add(ws)

        async def push():
            last = None
            while not ws.closed:
                d = self.desktops.get(did)
                color = d["page"]["bg"] if d and d["state"] == "running" else "#000000"
                if color != last:
                    await ws.send_str("color:" + color)
                    last = color
                await asyncio.sleep(0.2)
        task = asyncio.ensure_future(push())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data == "click" and did in self.desktops:
                    self.desktops[did]["page"]["bg"] = "#ff6d00"    # a human click changes the same session
        finally:
            task.cancel()
            self.sockets.discard(ws)
        return ws

    async def dash_api(self, request):
        if not self.dash_ok(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        if request.path == "/api/desktops":
            return web.json_response(self._listing())
        if request.path == "/api/input" and request.method == "POST":
            body = await request.json()
            d = self.desktops.get(body.get("id", ""))
            if d is None or body.get("action") not in ("click", "mousemove", "type", "key", "mousedown", "mouseup", "scroll"):
                return web.json_response({"error": "Invalid action"}, status=400)
            if body["action"] == "type" and not getattr(self, "swallow_input", False):
                d["typed"] += body.get("text", "")   # the human types into the same session
            return web.json_response({"ok": True, "action": body["action"]})
        if request.path == "/api/create" and request.method == "POST":
            body = await request.json()
            did = body.get("id", "")
            self.desktops[did] = dict({"state": "running", "label": "", "created_at": time.time(), "home": {}}, **self.fresh_container())
            return web.json_response({"ok": True})
        return web.json_response({"error": "not implemented in the fake dashboard"}, status=404)

    async def index(self, request):
        if not self.dash_ok(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        return web.Response(text="<html><body><h1>Screenbox dashboard (fake)</h1></body></html>", content_type="text/html")

    async def share(self, request):
        return web.Response(text="PUBLIC SHARE PAGE", content_type="text/html")


def create_app(token, max_desktops=3):
    fake = Fake(token, max_desktops)
    app = web.Application()
    app[FAKE_KEY] = fake
    r = app.router
    r.add_get("/api/health", fake.health)
    r.add_route("*", "/mcp", fake.mcp)
    r.add_get("/view", fake.view)
    r.add_get("/index.html", fake.index)
    r.add_get("/vnc/{id}", fake.vnc)
    r.add_get("/s/{token}", fake.share)
    for path in ("/api/desktops", "/api/create", "/api/input"):
        r.add_route("*", path, fake.dash_api)
    r.add_route("*", "/api/{tail:.*}", fake.api)
    return app


if __name__ == "__main__":
    import sys
    web.run_app(create_app(sys.argv[2] if len(sys.argv) > 2 else "fake-admin-token"), host="127.0.0.1",
                port=int(sys.argv[1]) if len(sys.argv) > 1 else 18081, access_log=None)
