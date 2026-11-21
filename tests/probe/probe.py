#!/usr/bin/env python3
"""Probe a running upstream Screenbox stack and record observed behaviour.

Runs in CI against the pinned upstream revision. Prints one JSON report.
It never prints a token or an agent key.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "guest", "acceptance"))
from mcpclient import McpClient, McpError  # noqa: E402

API = os.environ.get("SB_API", "http://127.0.0.1:8080")
DASH = os.environ.get("SB_DASH", "http://127.0.0.1:16000")
TOKEN = os.environ["SCREENBOX_API_TOKEN"]
REPORT = {}


def http(method, url, body=None, bearer=None, headers=None, timeout=120):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    if bearer:
        hdrs["Authorization"] = "Bearer " + bearer
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, dict(resp.headers), raw
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()
    except Exception as err:  # noqa: BLE001
        return 0, {}, str(err).encode()


def jbody(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return {"_raw": raw[:300].decode("utf-8", "replace")}


def mask(obj):
    """Replace secret-looking values so the report can be published."""
    if isinstance(obj, dict):
        out = {}
        for key, val in obj.items():
            if any(s in key.lower() for s in ("key", "token", "secret", "password")) and isinstance(val, str):
                out[key] = "<redacted len=%d>" % len(val)
            else:
                out[key] = mask(val)
        return out
    if isinstance(obj, list):
        return [mask(v) for v in obj]
    return obj


def sh(cmd, timeout=60):
    try:
        res = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return (res.stdout + res.stderr).strip()[:4000]
    except Exception as err:  # noqa: BLE001
        return "ERR %s" % err


def step(name):
    def wrap(fn):
        try:
            REPORT[name] = fn()
        except Exception as err:  # noqa: BLE001
            REPORT[name] = {"exception": repr(err)[:500]}
        print("[probe] %s done" % name, flush=True)
        return fn
    return wrap


def create(did):
    status, _, raw = http("POST", API + "/api/desktop/create", {"id": did, "label": did}, bearer=TOKEN, timeout=240)
    return {"status": status, "body": mask(jbody(raw))}


def tool(client, name, args):
    try:
        is_err, text, content = client.call(name, args)
        kinds = [c.get("type") for c in content]
        return {"isError": is_err, "text": text[:700], "content_types": kinds}
    except McpError as err:
        return {"mcp_error": str(err)[:300], "status": err.status}


@step("health")
def _health():
    status, _, raw = http("GET", API + "/api/health")
    return {"status": status, "body": mask(jbody(raw))}


@step("auth_matrix")
def _auth():
    out = {}
    out["list_no_auth"] = http("GET", API + "/api/desktop/list")[0]
    out["list_bearer"] = http("GET", API + "/api/desktop/list", bearer=TOKEN)[0]
    out["list_query_token"] = http("GET", API + "/api/desktop/list?token=" + TOKEN)[0]
    out["dash_root_no_auth"] = http("GET", DASH + "/")[0]
    status, hdrs, _ = http("GET", DASH + "/")
    out["dash_root_sets_cookie"] = "sb_token" in (hdrs.get("Set-Cookie") or "")
    out["dash_api_no_auth"] = http("GET", DASH + "/api/desktops")[0]
    return out


@step("create")
def _create():
    return {"a": create("probe-a"), "b": create("probe-b")}


@step("list")
def _list():
    status, _, raw = http("GET", API + "/api/desktop/list", bearer=TOKEN)
    return {"status": status, "body": mask(jbody(raw))}


AGENT_KEYS = {}


@step("agents")
def _agents():
    out = {}
    for name, did in (("agent-a", "probe-a"), ("agent-b", "probe-b")):
        status, _, raw = http("POST", API + "/api/agent/register",
                              {"agent_id": name, "display_name": name}, bearer=TOKEN)
        body = jbody(raw)
        for key, val in body.items():
            if "key" in key.lower() and isinstance(val, str):
                AGENT_KEYS[name] = val
        out[name] = {"status": status, "body": mask(body)}
        status, _, raw = http("POST", API + "/api/desktop/assign",
                              {"desktop_id": did, "agent_id": name}, bearer=TOKEN)
        out[name + "_assign"] = {"status": status, "body": mask(jbody(raw))}
    status, _, raw = http("GET", API + "/api/desktop/assignments", bearer=TOKEN)
    out["assignments"] = {"status": status, "body": mask(jbody(raw))}
    out["agent_key_on_http_list"] = http("GET", API + "/api/desktop/list", bearer=AGENT_KEYS.get("agent-a", "x"))[0]
    return out


ADMIN = McpClient(API + "/mcp", api_key=TOKEN, timeout=120)


@step("mcp_admin")
def _mcp_admin():
    out = {}
    init = ADMIN.initialize()
    out["server"] = (init or {}).get("serverInfo")
    out["protocol"] = (init or {}).get("protocolVersion")
    out["session_header"] = bool(ADMIN.session_id)
    tools = ADMIN.list_tools()
    out["tool_names"] = [t["name"] for t in tools]
    schemas = {}
    for t in tools:
        if t["name"] in ("desktop_file", "desktop_chrome", "desktop_shell", "desktop_type", "desktop_click",
                         "desktop_screenshot", "desktop_manage", "desktop_key"):
            props = (t.get("inputSchema") or {}).get("properties", {})
            schemas[t["name"]] = {
                "required": (t.get("inputSchema") or {}).get("required", []),
                "props": {k: (v.get("type") or v.get("anyOf")) for k, v in props.items()},
            }
    out["schemas"] = schemas
    return out


@step("mcp_no_key")
def _mcp_no_key():
    client = McpClient(API + "/mcp", api_key=None, timeout=30)
    out = {}
    try:
        client.initialize()
        out["initialize"] = "ok"
        out["shell_a"] = tool(client, "desktop_shell", {"desktop_id": "probe-a", "command": "id"})
    except McpError as err:
        out["error"] = str(err)[:200]
        out["status"] = err.status
    return out


@step("mcp_agent_scope")
def _scope():
    out = {}
    key = AGENT_KEYS.get("agent-a")
    if not key:
        return {"skipped": "no agent key returned"}
    client = McpClient(API + "/mcp", api_key=key, timeout=120)
    client.initialize()
    out["own_shell"] = tool(client, "desktop_shell", {"desktop_id": "probe-a", "command": "echo own-ok; id -un"})
    out["other_shell"] = tool(client, "desktop_shell", {"desktop_id": "probe-b", "command": "echo LEAK"})
    out["other_screenshot"] = tool(client, "desktop_screenshot", {"desktop_id": "probe-b"})
    out["other_file_list"] = tool(client, "desktop_file", {"desktop_id": "probe-b", "action": "list"})
    out["manage_list"] = tool(client, "desktop_manage", {"action": "list"})
    out["info"] = tool(client, "screenbox_info", {})
    out["other_logs"] = tool(client, "screenbox_logs", {"desktop_id": "probe-b"})
    out["other_stop"] = tool(client, "desktop_manage", {"action": "pause", "desktop_id": "probe-b"})
    out["create_new"] = tool(client, "desktop_manage", {"action": "create", "desktop_id": "probe-c"})
    return out


@step("network_isolation")
def _net():
    out = {}
    status, _, raw = http("GET", API + "/api/desktop/ip?id=probe-b", bearer=TOKEN)
    body = jbody(raw)
    out["ip_b"] = body
    out["inspect_a"] = sh("docker inspect screenbox-probe-a --format '{{json .NetworkSettings.Networks}}' | "
                          "python3 -c 'import json,sys; d=json.load(sys.stdin); print({k:v[\"IPAddress\"] for k,v in d.items()})'")
    out["inspect_b"] = sh("docker inspect screenbox-probe-b --format '{{json .NetworkSettings.Networks}}' | "
                          "python3 -c 'import json,sys; d=json.load(sys.stdin); print({k:v[\"IPAddress\"] for k,v in d.items()})'")
    ips = []
    for pair in body.get("networks", []) if isinstance(body, dict) else []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            ips.append(pair[1])
        elif isinstance(pair, dict):
            ips.extend(v for v in pair.values() if isinstance(v, str) and v.count(".") == 3)
    if isinstance(body, dict) and body.get("ip"):
        ips.append(body["ip"])
    out["reach"] = {}
    for ip in sorted(set(ips)):
        for port in (5900, 3389, 8765, 9222):
            cmd = "timeout 3 bash -c 'exec 3<>/dev/tcp/%s/%d && echo OPEN' 2>/dev/null || echo CLOSED" % (ip, port)
            out["reach"]["%s:%d" % (ip, port)] = tool(ADMIN, "desktop_shell", {"desktop_id": "probe-a", "command": cmd}).get("text", "")[:80]
    gw = "ip route | awk '/default/ {print $3; exit}'"
    out["a_default_gw"] = tool(ADMIN, "desktop_shell", {"desktop_id": "probe-a", "command": gw}).get("text", "")[:80]
    cmd = ("for p in 22 8080 16000 2375; do timeout 2 bash -c \"exec 3<>/dev/tcp/$(ip route | awk '/default/ {print $3; exit}')/$p\" "
           "2>/dev/null && echo $p:OPEN || echo $p:CLOSED; done")
    out["a_to_host_ports"] = tool(ADMIN, "desktop_shell", {"desktop_id": "probe-a", "command": cmd}).get("text", "")[:200]
    cmd = "for h in screenbox-mcp screenbox-socket-proxy screenbox-dashboard; do getent hosts $h || echo $h:NXDOMAIN; done"
    out["a_resolves_infra"] = tool(ADMIN, "desktop_shell", {"desktop_id": "probe-a", "command": cmd}).get("text", "")[:300]
    cmd = "timeout 3 bash -c 'exec 3<>/dev/tcp/screenbox-socket-proxy/2375 && echo PROXY-OPEN' 2>/dev/null || echo PROXY-CLOSED"
    out["a_to_docker_proxy"] = tool(ADMIN, "desktop_shell", {"desktop_id": "probe-a", "command": cmd}).get("text", "")[:80]
    out["a_user"] = tool(ADMIN, "desktop_shell", {"desktop_id": "probe-a", "command": "id; sudo -n true 2>&1 | head -1"}).get("text", "")[:200]
    return out


def control(did, action):
    status, _, raw = http("POST", API + "/api/desktop/control", {"id": did, "action": action}, bearer=TOKEN, timeout=120)
    return {"status": status, "body": mask(jbody(raw))}


def state_of(did):
    status, _, raw = http("GET", API + "/api/desktop/status?id=" + did, bearer=TOKEN)
    return jbody(raw).get("state", status)


def wait_shell(did, tries=30):
    for _ in range(tries):
        res = tool(ADMIN, "desktop_shell", {"desktop_id": did, "command": "echo up"})
        if "up" in res.get("text", ""):
            return True
        time.sleep(2)
    return False


@step("persistence")
def _persist():
    out = {}
    marker = "marker-%d" % int(time.time())
    out["write"] = tool(ADMIN, "desktop_shell", {
        "desktop_id": "probe-a",
        "command": "mkdir -p ~/workspace && echo %s > ~/workspace/m.txt && echo %s > /tmp/outside-home.txt && cat ~/workspace/m.txt" % (marker, marker)})
    out["file_upload"] = tool(ADMIN, "desktop_file", {"desktop_id": "probe-a", "action": "upload",
                                                      "path": "/home/screenbox/workspace/u.txt", "content_base64": "aGVsbG8tdXBsb2Fk"})
    out["file_download"] = tool(ADMIN, "desktop_file", {"desktop_id": "probe-a", "action": "download",
                                                        "path": "/home/screenbox/workspace/m.txt"})
    out["stop"] = control("probe-a", "stop")
    time.sleep(2)
    out["state_after_stop"] = state_of("probe-a")
    out["docker_state_after_stop"] = sh("docker inspect screenbox-probe-a --format '{{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}}'")
    out["start"] = control("probe-a", "start")
    out["shell_up_after_start"] = wait_shell("probe-a")
    out["state_after_start"] = state_of("probe-a")
    out["read_after_restart"] = tool(ADMIN, "desktop_shell", {
        "desktop_id": "probe-a", "command": "cat ~/workspace/m.txt; cat /tmp/outside-home.txt 2>&1 | head -1"}).get("text", "")
    status, _, raw = http("POST", API + "/api/desktop/destroy", {"id": "probe-a", "auto_snapshot": False}, bearer=TOKEN, timeout=120)
    out["destroy"] = {"status": status, "body": mask(jbody(raw))}
    out["state_after_destroy"] = state_of("probe-a")
    out["volumes_after_destroy"] = sh("docker volume ls --format '{{.Name}}' | grep -i screenbox")
    out["recreate"] = create("probe-a")
    wait_shell("probe-a")
    out["read_after_recreate"] = tool(ADMIN, "desktop_shell", {
        "desktop_id": "probe-a", "command": "cat ~/workspace/m.txt 2>&1 | head -1"}).get("text", "")
    status, _, raw = http("GET", API + "/api/desktop/assignments", bearer=TOKEN)
    out["assignments_after_recreate"] = mask(jbody(raw))
    http("POST", API + "/api/desktop/destroy", {"id": "probe-a", "auto_snapshot": False}, bearer=TOKEN, timeout=120)
    status, _, raw = http("POST", API + "/api/desktop/delete-data", {"id": "probe-a"}, bearer=TOKEN, timeout=120)
    out["delete_data"] = {"status": status, "body": mask(jbody(raw))}
    out["recreate_clean"] = create("probe-a")
    wait_shell("probe-a")
    out["read_after_reset"] = tool(ADMIN, "desktop_shell", {
        "desktop_id": "probe-a", "command": "cat ~/workspace/m.txt 2>&1 | head -1"}).get("text", "")
    status, _, raw = http("GET", API + "/api/desktop/assignments", bearer=TOKEN)
    out["assignments_after_reset"] = mask(jbody(raw))
    out["data_tree"] = sh("docker exec $(docker ps -qf name=screenbox-mcp | head -1) sh -c 'ls /data/screenbox; ls /data/screenbox/snapshots 2>/dev/null | head'")
    return out


@step("chrome")
def _chrome():
    out = {}
    page = ("<html><body style='background:#fff'><h1 id=t>before</h1>"
            "<form onsubmit=\"document.body.style.background='#00c853';"
            "document.getElementById('t').textContent='RECEIVED '+document.getElementById('i').value;return false\">"
            "<input id=i autofocus><button id=b>Send</button></form></body></html>")
    out["write_page"] = tool(ADMIN, "desktop_file", {"desktop_id": "probe-b", "action": "upload",
                                                     "path": "/home/screenbox/workspace/demo.html",
                                                     "content_base64": __import__("base64").b64encode(page.encode()).decode()})
    out["ls"] = tool(ADMIN, "desktop_shell", {"desktop_id": "probe-b", "command": "ls -la ~/workspace 2>&1 | head"}).get("text", "")
    out["navigate"] = tool(ADMIN, "desktop_chrome", {"desktop_id": "probe-b", "action": "navigate",
                                                     "url": "file:///home/screenbox/workspace/demo.html"})
    time.sleep(3)
    out["page_map"] = tool(ADMIN, "desktop_chrome", {"desktop_id": "probe-b", "action": "page_map"})
    out["shot"] = tool(ADMIN, "desktop_screenshot", {"desktop_id": "probe-b"})
    status, hdrs, raw = http("GET", API + "/api/desktop/screenshot?id=probe-b", bearer=TOKEN)
    out["http_screenshot"] = {"status": status, "type": hdrs.get("Content-Type"), "bytes": len(raw)}
    return out


@step("docker_view")
def _docker():
    return {
        "ps": sh("docker ps -a --format '{{.Names}} | {{.Image}} | {{.Status}} | {{.Ports}}'"),
        "networks": sh("docker network ls --format '{{.Name}} {{.Driver}}'"),
        "images": sh("docker images --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' | head -12"),
        "version": sh("docker version --format '{{.Server.Version}}'; docker compose version --short"),
        "br_netfilter": sh("lsmod | grep -c br_netfilter; sysctl net.bridge.bridge-nf-call-iptables 2>&1"),
        "config_json": sh("docker exec $(docker ps -qf name=screenbox-mcp | head -1) sh -c 'cat /data/screenbox/config.json 2>&1 | head -30'"),
        "dash_routes": sh("docker exec screenbox-dashboard sh -c \"grep -hoE 'add_(get|post|delete)\\(\\\"[^\\\"]+' server.py routes/*.py | sort -u\""),
    }


print(json.dumps(REPORT, indent=1, sort_keys=True))
with open(os.environ.get("PROBE_OUT", "probe-report.json"), "w") as fh:
    json.dump(REPORT, fh, indent=1, sort_keys=True)
