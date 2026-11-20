"""Minimal MCP client over streamable HTTP. Python standard library only.

Used by the acceptance tests and by the health checks. It never puts a
credential in a URL and never follows a redirect to another host.
"""

import json
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL_VERSION = "2025-03-26"


class McpError(Exception):
    """Transport or protocol failure."""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _same_origin(a, b):
    pa, pb = urllib.parse.urlsplit(a), urllib.parse.urlsplit(b)
    return (pa.scheme, pa.hostname, pa.port) == (pb.scheme, pb.hostname, pb.port)


def _parse_sse(text):
    """Return the JSON objects carried by the data lines of an SSE body."""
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


class McpClient:
    def __init__(self, url, api_key=None, timeout=60):
        self.url = url
        self.api_key = api_key
        self.timeout = timeout
        self.session_id = None
        self._id = 0
        self._opener = urllib.request.build_opener(_NoRedirect)

    def _post(self, payload, url=None, hops=0):
        url = url or self.url
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            resp = self._opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as err:
            if err.code in (301, 302, 307, 308) and hops < 3:
                target = urllib.parse.urljoin(url, err.headers.get("Location", ""))
                if not _same_origin(url, target):
                    raise McpError("redirect to another origin refused", err.code)
                return self._post(payload, url=target, hops=hops + 1)
            body = err.read().decode("utf-8", "replace")
            raise McpError("HTTP %d" % err.code, err.code, body)
        except urllib.error.URLError as err:
            raise McpError("connection failed: %s" % err.reason)
        with resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            ctype = resp.headers.get("Content-Type", "")
            raw = resp.read().decode("utf-8", "replace")
        if resp.status == 202 or not raw.strip():
            return None
        if ctype.startswith("text/event-stream"):
            messages = _parse_sse(raw)
        else:
            try:
                messages = [json.loads(raw)]
            except ValueError:
                raise McpError("response is not JSON", resp.status, raw[:300])
        want = payload.get("id") if isinstance(payload, dict) else None
        for msg in messages:
            if isinstance(msg, dict) and msg.get("id") == want:
                return msg
        return messages[-1] if messages else None

    def _rpc(self, method, params=None):
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            payload["params"] = params
        msg = self._post(payload)
        if msg is None:
            raise McpError("empty response to %s" % method)
        if "error" in msg:
            raise McpError("rpc error: %s" % json.dumps(msg["error"])[:400], body=msg)
        return msg.get("result")

    def initialize(self):
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pal-acceptance", "version": "1"},
            },
        )
        try:
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except McpError:
            pass
        return result

    def list_tools(self):
        return (self._rpc("tools/list") or {}).get("tools", [])

    def call(self, name, arguments=None):
        """Call a tool. Return (is_error, text, raw_content)."""
        result = self._rpc("tools/call", {"name": name, "arguments": arguments or {}}) or {}
        content = result.get("content", [])
        text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
        return bool(result.get("isError")), text, content
