"""Deterministic acceptance test of a running lab. No model, no paid key, no outside account.

Run inside the console container:  python -m palgw.acceptance
It goes through the real listener of the console, as an operator and as two
scoped agents. It creates two disposable desktops, checks them and removes them.

Checks:
  agent.control        the agent opens a local page, types a marker with real key events, submits it
  viewer.same_session  the operator's view of that desktop changed; the screen stream delivers data
  concurrency          two desktops run and answer at the same time
  persistence.stop     files survive stop and start; the running programs (RAM) do not
  isolation.scope      agent B cannot use desktop A through the endpoint, by any tool
  isolation.network    from inside desktop A: no route to desktop B, backend, dashboard, Docker API, VM, lab
  isolation.volume     desktop A sees only its own folder of the shared data volume
  reset.clean          reset gives a clean desktop, the export stays, the key still works
"""

import base64
import hashlib
import json
import os
import sys
import time
import urllib.request

from . import admin

MARKER = "pal-%s" % hashlib.sha256(os.urandom(8)).hexdigest()[:10]
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>pal demo</title></head>
<body style="background:#ffffff;font:28px sans-serif">
<h1 id="t">before</h1>
<form onsubmit="document.body.style.background='#00c853';document.getElementById('t').textContent='RECEIVED '+document.getElementById('i').value;document.title='done';return false">
<input id="i" autofocus style="font-size:28px"><button id="b">Send</button></form></body></html>"""
RESULTS = []


def record(name, ok, detail):
    RESULTS.append((name, ok))
    print("PAL_ACCEPT %s %s %s" % (name, "PASS" if ok else "FAIL", detail), flush=True)


class Agent:
    """A scoped agent: one key, sent in the X-API-Key header to the console's /mcp endpoint."""

    def __init__(self, key):
        self.key = key
        self.session = None
        self._post("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "pal-acceptance", "version": "1"}})
        self._post("notifications/initialized", None, notify=True)

    def _post(self, method, params, notify=False, timeout=120):
        body = {"jsonrpc": "2.0", "method": method}
        if not notify:
            body["id"] = 1
        if params is not None:
            body["params"] = params
        headers = {"Accept": "application/json, text/event-stream", "X-API-Key": self.key}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        status, raw, hdrs = admin.http("POST", "/mcp", body, headers, timeout)
        for name, value in hdrs.items():
            if name.lower() == "mcp-session-id":
                self.session = value
        message = None
        for line in raw.decode("utf-8", "replace").splitlines():
            candidate = line[5:].strip() if line.startswith("data:") else line.strip()
            if candidate.startswith("{"):
                try:
                    message = json.loads(candidate)
                except ValueError:
                    continue
        return status, message or {}

    def call(self, tool, **arguments):
        """Return (http status, is_error, text, content list)."""
        status, message = self._post("tools/call", {"name": tool, "arguments": arguments})
        result = message.get("result") or {}
        content = result.get("content", [])
        text = "\n".join(c.get("text", "") for c in content if c.get("type") == "text")
        if "error" in message:
            return status, True, json.dumps(message["error"]), content
        return status, bool(result.get("isError")), text, content

    def shell(self, desktop, command):
        status, is_error, text, _ = self.call("desktop_shell", desktop_id=desktop, command=command)
        return "" if (status != 200 or is_error) else text


def upstream(path):
    """Admin read of the backend, used only to learn the addresses to probe."""
    url = os.environ.get("PAL_UPSTREAM_API", "http://mcp:8080") + path
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["SCREENBOX_API_TOKEN"]})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def main():
    suffix = hashlib.sha256(os.urandom(4)).hexdigest()[:5]
    desk_a, desk_b = "acc-a-" + suffix, "acc-b-" + suffix
    op = admin.Internal()
    cookie = {"Cookie": "%s=%s" % (admin.COOKIE, op.token)}
    created = []
    try:
        keys = {}
        for desk in (desk_a, desk_b):
            status, job = op.call("POST", "/lab/api/desktops", {"id": desk, "label": "acceptance, disposable"})
            done = op.wait_job(job, 900) if status == 202 else {"state": "failed", "error": "HTTP %s %s" % (status, job.get("error"))}
            if done.get("state") != "done":
                record("setup.create", False, "%s: %s" % (desk, done.get("error")))
                return finish()
            created.append(desk)
            keys[desk] = done["result"]["agent_key"]
        a, b = Agent(keys[desk_a]), Agent(keys[desk_b])

        # ---- agent.control and viewer.same_session ------------------------------------------
        a.call("desktop_file", desktop_id=desk_a, action="upload", path="/home/screenbox/workspace/demo.html",
               content_base64=base64.b64encode(PAGE.encode()).decode())
        a.call("desktop_chrome", desktop_id=desk_a, action="navigate", url="file:///home/screenbox/workspace/demo.html")
        time.sleep(3)
        _, before, _ = admin.http("GET", "/lab/api/desktops/%s/screenshot" % desk_a, headers=cookie)
        a.call("desktop_chrome", desktop_id=desk_a, action="click", selector="#i")
        a.call("desktop_type", desktop_id=desk_a, text=MARKER)
        a.call("desktop_key", desktop_id=desk_a, keys="Return")
        time.sleep(2)
        _, _, shown, _ = a.call("desktop_chrome", desktop_id=desk_a, action="eval", script="document.getElementById('t').textContent")
        _, _, colour, _ = a.call("desktop_chrome", desktop_id=desk_a, action="eval", script="getComputedStyle(document.body).backgroundColor")
        record("agent.control", ("RECEIVED " + MARKER) in shown and "200, 83" in colour, "page shows '%s', background %s" % (shown.strip()[:60], colour.strip()[:40]))
        _, after, _ = admin.http("GET", "/lab/api/desktops/%s/screenshot" % desk_a, headers=cookie)
        _, other, _ = admin.http("GET", "/lab/api/desktops/%s/screenshot" % desk_b, headers=cookie)
        ws_status, frame = admin._first_ws_frame("/vnc/%s" % desk_a, cookie["Cookie"])
        record("viewer.same_session", len(before) > 2000 and before != after and after != other and bool(frame),
               "operator view changed (%d -> %d bytes), differs from the other desktop, stream frame %d bytes (%s)"
               % (len(before), len(after), len(frame), ws_status[:20]))

        # ---- concurrency ---------------------------------------------------------------------
        who_a, who_b = a.shell(desk_a, "echo $DESKTOP_ID"), b.shell(desk_b, "echo $DESKTOP_ID")
        states = {d["id"]: d["state"] for d in op.call("GET", "/lab/api/overview")[1]["desktops"]}
        record("concurrency", who_a.strip() == desk_a and who_b.strip() == desk_b and states.get(desk_a) == states.get(desk_b) == "running",
               "both desktops run and answer: %s, %s" % (who_a.strip(), who_b.strip()))

        # ---- persistence.stop ----------------------------------------------------------------
        a.shell(desk_a, "echo %s > /home/screenbox/workspace/marker.txt" % MARKER)
        op.call("POST", "/lab/api/desktops/%s/stop" % desk_a, {})
        stopped = {d["id"]: d["state"] for d in op.call("GET", "/lab/api/overview")[1]["desktops"]}.get(desk_a)
        dead = a.shell(desk_a, "echo alive")
        op.call("POST", "/lab/api/desktops/%s/start" % desk_a, {})
        back = ""
        for _ in range(40):
            back = a.shell(desk_a, "cat /home/screenbox/workspace/marker.txt")
            if back.strip():
                break
            time.sleep(3)
        _, _, title, _ = a.call("desktop_chrome", desktop_id=desk_a, action="eval", script="document.title")
        record("persistence.stop", stopped == "stopped" and not dead and back.strip() == MARKER and "done" not in title,
               "state while stopped: %s, file after start: %s, the submitted page (RAM) is gone: %s" % (stopped, back.strip(), "done" not in title))

        # ---- isolation.scope -----------------------------------------------------------------
        leaks = []
        for tool, args in (("desktop_shell", {"command": "cat /home/screenbox/workspace/marker.txt"}),
                           ("desktop_file", {"action": "download", "path": "/home/screenbox/workspace/marker.txt"}),
                           ("desktop_screenshot", {}), ("desktop_type", {"text": "x"}), ("desktop_chrome", {"action": "page_read"}),
                           ("desktop_manage", {"action": "status"}), ("screenbox_logs", {})):
            status, is_error, text, content = b.call(tool, desktop_id=desk_a, **args)
            if status != 403 or MARKER in text or any(c.get("type") == "image" for c in content):
                leaks.append("%s -> HTTP %s" % (tool, status))
        status, _, text, _ = b.call("desktop_manage", action="create", desktop_id="acc-x-" + suffix)
        if status != 403:
            leaks.append("create -> HTTP %s" % status)
        own = b.shell(desk_b, "cat /home/screenbox/workspace/marker.txt 2>&1")
        record("isolation.scope", not leaks and MARKER not in own, "agent B refused on desktop A for 7 tools and for create%s" % ("; LEAKS: " + ", ".join(leaks) if leaks else ""))

        # ---- isolation.network ---------------------------------------------------------------
        targets = []
        try:
            info = upstream("/api/desktop/ip?id=%s" % desk_b)
            for ip in set(list((info.get("networks") or {}).values()) + [info.get("ip")]):
                if ip:
                    targets += [(ip, 5900, "desktop B screen"), (ip, 3389, "desktop B rdp"), (ip, 8765, "desktop B bridge")]
        except Exception as err:  # noqa: BLE001
            record("isolation.network", False, "cannot learn the address of desktop B: %r" % err)
            targets = None
        if targets is not None:
            lab = os.environ.get("PAL_LAB_GATEWAY", "")
            targets += [("172.30.0.10", 8080, "backend"), ("172.30.0.11", 16000, "dashboard"), ("172.30.0.1", 22, "VM over the desktop bridge"),
                        ("172.17.0.1", 22, "VM over the default bridge")]
            if lab:
                targets += [(lab, 8006, "Proxmox node API"), (lab, 22, "Proxmox node SSH")]
            probe = " ".join("%s:%d" % (ip, port) for ip, port, _ in targets)
            script = ("for t in %s; do h=${t%%:*}; p=${t##*:}; if timeout 3 bash -c \"exec 3<>/dev/tcp/$h/$p\" 2>/dev/null; "
                      "then echo \"OPEN $t\"; else echo \"closed $t\"; fi; done; getent hosts socket-proxy >/dev/null && echo 'OPEN dns-socket-proxy' || echo 'closed dns-socket-proxy'" % probe)
            out = a.shell(desk_a, script)
            opened = [line for line in out.splitlines() if line.startswith("OPEN")]
            checked = len([line for line in out.splitlines() if line.startswith(("OPEN", "closed"))])
            internet = a.shell(desk_a, "timeout 6 bash -c 'exec 3<>/dev/tcp/1.1.1.1/443' 2>/dev/null && echo up || echo down").strip()
            record("isolation.network", checked == len(targets) + 1 and not opened,
                   "%d probes from inside desktop A, open: %s; outbound Internet: %s" % (checked, ", ".join(opened) or "none", internet))

        # ---- isolation.volume ----------------------------------------------------------------
        listing = a.shell(desk_a, "ls /data/screenbox 2>&1; echo ---; ls /data/screenbox/desktops 2>&1; echo ---; "
                                  "test -e /data/screenbox/screenbox.db && echo DB-VISIBLE || echo db-hidden")
        parts = [p.strip().split() for p in listing.split("---")]
        record("isolation.volume", len(parts) == 3 and parts[0] == ["desktops"] and parts[1] == [desk_a] and parts[2] == ["db-hidden"],
               "inside desktop A the data volume shows: %s" % listing.replace("\n", " ")[:120])

        # ---- reset.clean ---------------------------------------------------------------------
        status, job = op.call("POST", "/lab/api/desktops/%s/reset" % desk_a, {"confirm": desk_a, "export_first": True})
        done = op.wait_job(job, 900) if status == 202 else {"state": "failed", "error": "HTTP %s" % status}
        gone = a.shell(desk_a, "cat /home/screenbox/workspace/marker.txt 2>&1")
        exports = [e for e in op.call("GET", "/lab/api/overview")[1]["exports"] if e["desktop_id"] == desk_a]
        still = a.shell(desk_a, "echo key-still-valid").strip()
        record("reset.clean", done.get("state") == "done" and MARKER not in gone and len(exports) == 1 and still == "key-still-valid",
               "job %s, marker after reset: %s, exports kept: %d, same key works: %s" % (done.get("state"), "absent" if MARKER not in gone else "PRESENT", len(exports), still == "key-still-valid"))
        for item in exports:
            admin.http("DELETE", "/lab/api/exports/%s" % item["name"], headers=dict(cookie, **{"X-CSRF-Token": op.csrf}))
    finally:
        for desk in created:
            status, job = op.call("POST", "/lab/api/desktops/%s/destroy" % desk, {"confirm": desk})
            if status == 202:
                op.wait_job(job, 300)
        op.close()
    return finish()


def finish():
    failed = [name for name, ok in RESULTS if not ok]
    print("PAL_ACCEPT_RESULT pass=%d fail=%d" % (len(RESULTS) - len(failed), len(failed)), flush=True)
    return 1 if failed or not RESULTS else 0


if __name__ == "__main__":
    sys.exit(main())
