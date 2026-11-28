"""Administration and health commands, run inside the gateway container by the guest scripts.

Health checks go through the real HTTP listener of the gateway, so they test
what an operator and an agent would reach, not an internal shortcut.
"""

import argparse
import base64
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request

from .app import COOKIE, Config
from .store import Store

BASE = "http://127.0.0.1:%d" % int(os.environ.get("PAL_LISTEN_PORT", "8080"))
HEALTH_KEY_FILE = os.path.join(os.environ.get("PAL_DATA", "/data/pal"), "health-agent.key")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def http(method, path, body=None, headers=None, timeout=60):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method=method)
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as err:
        return err.code, err.read(), dict(err.headers)
    except Exception as err:  # noqa: BLE001
        return 0, str(err).encode(), {}


def store():
    return Store(os.path.join(os.environ.get("PAL_DATA", "/data/pal"), "gateway.db"))


class Internal:
    """A short-lived operator session used by setup and health checks."""

    def __init__(self):
        self.db = store()
        operator = self.db.operator()
        if operator is None:
            raise SystemExit("PAL_ERROR operator account missing: run ensure-operator first")
        self.token = self.db.new_session(operator["username"], internal=True)
        self.csrf = self.db.session(self.token)["csrf"]

    def call(self, method, path, body=None, timeout=60):
        headers = {"Cookie": "%s=%s" % (COOKIE, self.token), "X-CSRF-Token": self.csrf}
        status, raw, _ = http(method, path, body, headers, timeout)
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, {"raw": raw[:200].decode("utf-8", "replace")}

    def close(self):
        self.db.end_session(self.token)

    def wait_job(self, job, seconds=600):
        deadline = time.time() + seconds
        while time.time() < deadline:
            status, data = self.call("GET", "/lab/api/jobs/%s" % job["id"])
            if status == 200 and data.get("state") != "running":
                return data
            time.sleep(2)
        return {"state": "failed", "error": "timeout"}


def cmd_ensure_operator(args):
    db = store()
    if db.operator() is not None and not args.reset:
        print("PAL_OPERATOR kept")
        return 0
    with open(args.password_file, encoding="utf-8") as fh:
        password = fh.read().strip()
    if len(password) < 12:
        raise SystemExit("PAL_ERROR initial password too short")
    db.set_password(args.username, password, must_change=True)
    db.end_all_sessions()
    print("PAL_OPERATOR %s" % ("reset" if args.reset else "created"))
    return 0


def cmd_operator_status(_args):
    operator = store().operator()
    if operator is None:
        print("state=missing")
    else:
        print("username=%s" % operator["username"])
        print("state=%s" % ("initial-password" if operator["must_change"] else "password-changed"))
    return 0


def cmd_ensure_desktop(args):
    internal = Internal()
    try:
        status, data = internal.call("GET", "/lab/api/overview")
        if status != 200:
            raise SystemExit("PAL_ERROR overview HTTP %s" % status)
        existing = {d["id"]: d for d in data["desktops"]}
        key = None
        if args.id in existing and existing[args.id]["state"] != "assente":
            if existing[args.id]["state"] == "stopped":
                internal.call("POST", "/lab/api/desktops/%s/start" % args.id, {})
            print("PAL_DESKTOP %s kept" % args.id)
        else:
            status, job = internal.call("POST", "/lab/api/desktops", {"id": args.id, "label": "Desktop di prova"})
            if status != 202:
                raise SystemExit("PAL_ERROR create HTTP %s %s" % (status, job.get("error", "")))
            done = internal.wait_job(job)
            if done.get("state") != "done":
                raise SystemExit("PAL_ERROR create failed: %s" % done.get("error", ""))
            key = done.get("result", {}).get("agent_key")
            print("PAL_DESKTOP %s created" % args.id)
        if key is None and not os.path.isfile(HEALTH_KEY_FILE):
            status, data = internal.call("POST", "/lab/api/desktops/%s/rotate-key" % args.id, {})
            key = data.get("agent_key")
        if key:
            fd = os.open(HEALTH_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps({"desktop": args.id, "key": key}))
    finally:
        internal.close()
    return 0


def _rpc_message(raw):
    """The last JSON-RPC message of an answer (plain JSON or server-sent events)."""
    text = raw.decode("utf-8", "replace")
    message = None
    for line in text.splitlines():
        candidate = line[5:].strip() if line.startswith("data:") else line.strip()
        if candidate.startswith("{"):
            try:
                message = json.loads(candidate)
            except ValueError:
                continue
    return message


def _mcp(method, params, key, timeout=90):
    """One MCP request as a real client sends it: initialize, take the session id, notifications/initialized,
    then the request. The backend answers 400 to a request outside a session (first CI run on real services).
    An answer other than 200 to initialize (for example 401 for a wrong key) is returned as it is."""
    headers = {"Accept": "application/json, text/event-stream"}
    if key:
        headers["X-API-Key"] = key
    init = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "pal-health", "version": "1"}}}
    status, raw, hdrs = http("POST", "/mcp", init, headers, timeout)
    if status != 200:
        return status, _rpc_message(raw), hdrs
    session = next((v for k, v in hdrs.items() if k.lower() == "mcp-session-id"), None)
    if session:
        headers["Mcp-Session-Id"] = session
    http("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, headers, timeout)
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    status, raw, hdrs = http("POST", "/mcp", body, headers, timeout)
    if session:
        http("DELETE", "/mcp", None, headers, 15)
    text = raw.decode("utf-8", "replace")
    message = None
    for line in text.splitlines():
        candidate = line[5:].strip() if line.startswith("data:") else line.strip()
        if candidate.startswith("{"):
            try:
                message = json.loads(candidate)
            except ValueError:
                continue
    return status, message, hdrs


def _health_key():
    with open(HEALTH_KEY_FILE, encoding="utf-8") as fh:
        data = json.load(fh)
    return data["desktop"], data["key"]


def check_backend():
    internal = Internal()
    try:
        status, data = internal.call("GET", "/lab/api/overview")
    finally:
        internal.close()
    if status != 200 or not data.get("backend_ok"):
        return False, "backend_error=%s" % data.get("backend_error", "HTTP %s" % status)
    return True, "desktops=%d" % len(data["desktops"])


def check_agent():
    desktop, key = _health_key()
    status, message, _ = _mcp("tools/list", None, key)
    names = [t["name"] for t in ((message or {}).get("result") or {}).get("tools", [])]
    if status != 200 or "desktop_screenshot" not in names:
        return False, "tools/list HTTP %s" % status
    if "screenbox_info" in names:
        return False, "operator-only tool visible to a scoped agent"
    status, _, _ = _mcp("tools/list", None, "wrong-key-" + "0" * 32)
    if status != 401:
        return False, "wrong key was not refused (HTTP %s)" % status
    status, _, _ = _mcp("tools/list", None, None)
    if status != 401:
        return False, "missing key was not refused (HTTP %s)" % status
    status, message, _ = _mcp("tools/call", {"name": "desktop_shell", "arguments": {"desktop_id": "another-desktop", "command": "id"}}, key)
    if status != 403:
        return False, "out-of-scope call was not refused (HTTP %s)" % status
    return True, "scoped key accepted for %s, wrong key refused, other desktop refused" % desktop


def check_frontend():
    status, raw, _ = http("GET", "/lab/login")
    if status != 200 or b'id="login-form"' not in raw:
        return False, "login page HTTP %s" % status
    status, _, _ = http("GET", "/lab/api/overview")
    if status != 401:
        return False, "overview without a session was not refused (HTTP %s)" % status
    status, _, _ = http("POST", "/lab/api/login", {"username": "nobody", "password": "wrong-password"})
    if status != 401:
        return False, "wrong password was not refused (HTTP %s)" % status
    internal = Internal()
    try:
        status, data = internal.call("GET", "/lab/api/session")
    finally:
        internal.close()
    if status != 200 or not data.get("csrf"):
        return False, "session HTTP %s" % status
    return True, "login page served, anonymous refused, session works"


def check_desktop():
    desktop, key = _health_key()
    internal = Internal()
    try:
        status, raw, hdrs = http("GET", "/lab/api/desktops/%s/screenshot" % desktop,
                                 headers={"Cookie": "%s=%s" % (COOKIE, internal.token)})
    finally:
        internal.close()
    if status != 200 or len(raw) < 2000:
        return False, "screenshot HTTP %s bytes=%d" % (status, len(raw))
    status, message, _ = _mcp("tools/call", {"name": "desktop_shell", "arguments": {"desktop_id": desktop, "command": "echo pal-health-ok"}}, key)
    text = json.dumps(message or {})
    if status != 200 or "pal-health-ok" not in text:
        return False, "agent shell HTTP %s" % status
    return True, "screen %d bytes, agent command executed" % len(raw)


def _first_ws_frame(path, cookie, timeout=15):
    """Open a WebSocket on the gateway and return the payload of the first frame (standard library only)."""
    host, port = BASE.split("//", 1)[1].split(":")
    key = base64.b64encode(os.urandom(16)).decode()
    with socket.create_connection((host, int(port)), timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(("GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nCookie: %s\r\n\r\n" % (path, host, port, key, cookie)).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status:
            return status, b""
        while len(rest) < 2:
            rest += sock.recv(4096)
        length = rest[1] & 0x7F
        offset = 2
        if length == 126:
            while len(rest) < 4:
                rest += sock.recv(4096)
            length, offset = int.from_bytes(rest[2:4], "big"), 4
        elif length == 127:
            while len(rest) < 10:
                rest += sock.recv(4096)
            length, offset = int.from_bytes(rest[2:10], "big"), 10
        while len(rest) < offset + length:
            rest += sock.recv(4096)
        return status, rest[offset:offset + length]


def check_viewer():
    """The human view: gateway -> upstream dashboard -> desktop screen stream.

    A frame must arrive on the stream. This fails when the firewall does not let
    the dashboard reach the desktop, even if every page still loads.
    """
    desktop, _ = _health_key()
    internal = Internal()
    cookie = "%s=%s" % (COOKIE, internal.token)
    try:
        status, raw, _ = http("GET", "/view?id=%s" % desktop, headers={"Cookie": cookie})
        if status != 200:
            return False, "viewer page HTTP %s" % status
        try:
            ws_status, frame = _first_ws_frame("/vnc/%s" % desktop, cookie)
        except OSError as err:
            return False, "screen stream: %s" % err
    finally:
        internal.close()
    if not frame:
        return False, "screen stream gave no data (%s)" % ws_status
    return True, "viewer page served, screen stream delivers data (%d bytes in the first frame)" % len(frame)


CHECKS = {"backend": check_backend, "agent": check_agent, "frontend": check_frontend, "desktop": check_desktop, "viewer": check_viewer}


def cmd_health(args):
    if args.check == "inventory":
        internal = Internal()
        try:
            status, data = internal.call("GET", "/lab/api/overview")
        finally:
            internal.close()
        if status != 200:
            print("PAL_HEALTH inventory fail HTTP %s" % status)
            return 1
        for desk in data["desktops"]:
            print("%-20s %-10s %s nella VM %s, agente %s" % (desk["id"], desk["state"], desk["resource_type_label"], desk["host_vm"],
                                                           "assegnato" if desk["scoped"] else "NON ASSEGNATO"))
        print("PAL_HEALTH inventory ok")
        return 0
    names = list(CHECKS) if args.check == "all" else [args.check]
    failed = 0
    for name in names:
        try:
            ok, detail = CHECKS[name]()
        except SystemExit as err:
            ok, detail = False, str(err)
        except Exception as err:  # noqa: BLE001
            ok, detail = False, repr(err)[:200]
        print("PAL_HEALTH %s %s %s" % (name, "ok" if ok else "fail", detail))
        failed += 0 if ok else 1
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="palgw.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    op = sub.add_parser("ensure-operator")
    op.add_argument("--username", default=Config().operator)
    op.add_argument("--password-file", required=True)
    op.add_argument("--reset", action="store_true")
    sub.add_parser("operator-status")
    desk = sub.add_parser("ensure-desktop")
    desk.add_argument("id")
    health = sub.add_parser("health")
    health.add_argument("check", choices=list(CHECKS) + ["inventory", "all"])
    args = parser.parse_args(argv)
    return {"ensure-operator": cmd_ensure_operator, "operator-status": cmd_operator_status,
            "ensure-desktop": cmd_ensure_desktop, "health": cmd_health}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
