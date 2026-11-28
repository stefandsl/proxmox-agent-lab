"""Client for the upstream Screenbox server (admin side).

The admin token stays inside the gateway. It is sent only to the upstream
containers on the control network and never to a browser or an agent.
"""

import asyncio
import base64
import json

import aiohttp

from . import nofollow


class UpstreamError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def parse_sse(text):
    out, buf = [], []
    for line in text.splitlines():
        if line.startswith("data:"):
            buf.append(line[5:].lstrip())
        elif not line.strip() and buf:
            out.append("\n".join(buf))
            buf = []
    if buf:
        out.append("\n".join(buf))
    parsed = []
    for chunk in out:
        try:
            parsed.append(json.loads(chunk))
        except ValueError:
            continue
    return parsed


class Upstream:
    def __init__(self, api_url, dash_url, token):
        self.api = api_url.rstrip("/")
        self.dash = dash_url.rstrip("/")
        self.token = token
        self._http = None
        self._mcp_session = None
        self._mcp_id = 0
        self._mcp_lock = asyncio.Lock()

    @property
    def http(self):
        if self._http is None or self._http.closed:
            self._http = nofollow.session(timeout=aiohttp.ClientTimeout(total=None, sock_connect=10))
        return self._http

    async def close(self):
        if self._http and not self._http.closed:
            await self._http.close()

    def auth(self):
        return {"Authorization": "Bearer " + self.token}

    async def _json(self, method, path, body=None, params=None, timeout=60):
        try:
            async with self.http.request(method, self.api + path, json=body, params=params, headers=self.auth(),
                                         timeout=aiohttp.ClientTimeout(total=timeout), allow_redirects=False) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else {}
                except ValueError:
                    data = {"error": text[:300]}
                return resp.status, data
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise UpstreamError("backend non raggiungibile: %s" % (type(err).__name__))

    async def _ok(self, method, path, body=None, params=None, timeout=60):
        status, data = await self._json(method, path, body, params, timeout)
        if status != 200 or (isinstance(data, dict) and data.get("error")):
            detail = data.get("error") if isinstance(data, dict) else str(data)[:200]
            raise UpstreamError(str(detail or "HTTP %d" % status), status)
        return data

    # ---- desktops -----------------------------------------------------------
    async def health(self):
        status, data = await self._json("GET", "/api/health", timeout=10)
        return status == 200 and bool(data.get("ok")), data

    async def list(self):
        data = await self._ok("GET", "/api/desktop/list", timeout=20)
        return data if isinstance(data, list) else []

    async def create(self, desktop_id, label):
        return await self._ok("POST", "/api/desktop/create", {"id": desktop_id, "label": label}, timeout=300)

    async def destroy(self, desktop_id):
        return await self._ok("POST", "/api/desktop/destroy", {"id": desktop_id, "auto_snapshot": False}, timeout=120)

    async def delete_data(self, desktop_id):
        return await self._ok("POST", "/api/desktop/delete-data", {"id": desktop_id}, timeout=120)

    async def control(self, desktop_id, action):
        return await self._ok("POST", "/api/desktop/control", {"id": desktop_id, "action": action}, timeout=120)

    async def screenshot(self, desktop_id):
        try:
            async with self.http.get(self.api + "/api/desktop/screenshot", params={"id": desktop_id}, headers=self.auth(),
                                     timeout=aiohttp.ClientTimeout(total=20), allow_redirects=False) as resp:
                if resp.status != 200 or not resp.headers.get("Content-Type", "").startswith("image/"):
                    return None
                return await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    # ---- agents -------------------------------------------------------------
    async def register_agent(self, agent_id, name):
        """Create the agent and return a fresh key. An existing agent gets a new key."""
        status, data = await self._json("POST", "/api/agent/register", {"agent_id": agent_id, "display_name": name})
        if status == 200 and data.get("api_key"):
            return data["api_key"]
        if status == 409:
            return await self.reset_key(agent_id)
        raise UpstreamError(str(data.get("error", "registrazione agente fallita")), status)

    async def reset_key(self, agent_id):
        data = await self._ok("POST", "/api/agent/reset-key", {"agent_id": agent_id})
        return data["api_key"]

    async def delete_agent(self, agent_id):
        await self._json("POST", "/api/agent/delete", {"agent_id": agent_id})

    async def assignments(self):
        data = await self._ok("GET", "/api/desktop/assignments", timeout=20)
        return {a["desktop_id"]: a.get("agent_id") for a in data} if isinstance(data, list) else {}

    async def assign(self, desktop_id, agent_id):
        status, data = await self._json("POST", "/api/desktop/assign", {"desktop_id": desktop_id, "agent_id": agent_id})
        if status == 409:
            await self._json("POST", "/api/desktop/unassign", {"desktop_id": desktop_id})
            status, data = await self._json("POST", "/api/desktop/assign", {"desktop_id": desktop_id, "agent_id": agent_id})
        if status != 200:
            raise UpstreamError(str(data.get("error", "assegnazione fallita")), status)

    # ---- admin MCP calls ------------------------------------------------------
    async def _mcp_post(self, payload, timeout):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "X-API-Key": self.token}
        if self._mcp_session:
            headers["Mcp-Session-Id"] = self._mcp_session
        async with self.http.post(self.api + "/mcp", json=payload, headers=headers,
                                  timeout=aiohttp.ClientTimeout(total=timeout), allow_redirects=False) as resp:
            text = await resp.text()
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self._mcp_session = sid
            if resp.status >= 400:
                raise UpstreamError("MCP HTTP %d" % resp.status, resp.status)
            if not text.strip():
                return None
            messages = parse_sse(text) if resp.headers.get("Content-Type", "").startswith("text/event-stream") else [json.loads(text)]
            for msg in messages:
                if isinstance(msg, dict) and msg.get("id") == payload.get("id"):
                    return msg
            return messages[-1] if messages else None

    async def mcp_call(self, tool, arguments, timeout=120):
        """Call an upstream tool as admin. Return (is_error, text)."""
        async with self._mcp_lock:
            for attempt in (1, 2):
                try:
                    if self._mcp_session is None:
                        self._mcp_id += 1
                        await self._mcp_post({"jsonrpc": "2.0", "id": self._mcp_id, "method": "initialize",
                                              "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                                         "clientInfo": {"name": "pal-gateway", "version": "1"}}}, 30)
                        try:
                            await self._mcp_post({"jsonrpc": "2.0", "method": "notifications/initialized"}, 15)
                        except (UpstreamError, aiohttp.ClientError, asyncio.TimeoutError):
                            pass
                        if self._mcp_session is None:
                            self._mcp_session = ""
                    self._mcp_id += 1
                    msg = await self._mcp_post({"jsonrpc": "2.0", "id": self._mcp_id, "method": "tools/call",
                                                "params": {"name": tool, "arguments": arguments}}, timeout)
                    break
                except UpstreamError as err:
                    self._mcp_session = None
                    if attempt == 2 or err.status not in (400, 404):
                        raise
                except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                    self._mcp_session = None
                    raise UpstreamError("MCP non raggiungibile: %s" % type(err).__name__)
        if msg is None:
            raise UpstreamError("risposta MCP vuota")
        if "error" in msg:
            raise UpstreamError("errore MCP: %s" % json.dumps(msg["error"])[:200])
        result = msg.get("result") or {}
        text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        return bool(result.get("isError")), text

    async def shell(self, desktop_id, command, timeout=60):
        """Standard output of a command in a desktop. The backend answers with a JSON envelope
        {"exit_code", "stdout", "stderr"} (seen on real Docker); a plain text answer is returned as it is."""
        is_error, text = await self.mcp_call("desktop_shell", {"desktop_id": desktop_id, "command": command, "timeout": timeout}, timeout + 30)
        if is_error:
            raise UpstreamError(text[:300] or "comando fallito")
        try:
            envelope = json.loads(text)
        except ValueError:
            return text
        if isinstance(envelope, dict) and "stdout" in envelope:
            return str(envelope.get("stdout") or "")
        return text

    async def download(self, desktop_id, path):
        is_error, text = await self.mcp_call("desktop_file", {"desktop_id": desktop_id, "action": "download", "path": path}, 300)
        try:
            data = json.loads(text)
        except ValueError:
            raise UpstreamError("risposta non valida al download")
        if is_error or data.get("error") or "content_base64" not in data:
            raise UpstreamError(str(data.get("error", "download fallito"))[:200])
        return base64.b64decode(data["content_base64"])
