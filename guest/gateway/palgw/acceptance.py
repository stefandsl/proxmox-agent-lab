"""Deterministic acceptance test of a running lab. No model, no paid key, no outside account.

Run inside the console container:  python -m palgw.acceptance
It goes through the real listener of the console, as an operator and as two
scoped agents. It creates two disposable desktops, checks them and removes them.

Checks:
  files.upload         a file uploaded with the agent's desktop_file tool lands in the workspace
  agent.control        the agent opens a local page, types a marker with real key events, submits it
  viewer.same_session  the operator's view of that desktop changed; the screen stream delivers data
  viewer.takeover      text typed by the operator through the dashboard lands in the page the agent is using
  concurrency          two desktops run and answer at the same time
  persistence.stop     files survive stop and start; the running programs (RAM) do not
  isolation.scope      agent B is refused on desktop A for every tool the policy knows, and for lifecycle actions
  isolation.network    from inside desktop A: TCP connections to desktop B, backend, dashboard, Docker API proxy,
                       console, VM and lab gateway all fail; outbound Internet is as configured
  isolation.volume     desktop A sees only its own folder of the shared data volume
  reset.clean          reset gives a clean desktop, the export stays, the key still works

What it does not prove: anything it does not probe. The probed addresses and ports are printed.
"""

import base64
import hashlib
import json
import os
import socket
import sys
import time
import urllib.request

from . import admin, policy

MARKER = "pal-%s" % hashlib.sha256(os.urandom(8)).hexdigest()[:10]
HUMAN = "-op%s" % hashlib.sha256(os.urandom(4)).hexdigest()[:4]
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>pal demo</title></head>
<body style="background:#ffffff;font:28px sans-serif">
<h1 id="t">before</h1>
<form onsubmit="document.body.style.background='#00c853';document.getElementById('t').textContent='RECEIVED '+document.getElementById('i').value;document.title='done';return false">
<input id="i" autofocus style="position:fixed;left:0;top:0;width:100%;height:100%;font-size:28px;background:transparent">
<button id="b" hidden>Send</button></form></body></html>"""
# The input covers the whole page: a real mouse click anywhere on the page gives it the keyboard focus. Upstream's
# desktop_chrome click is a DOM click, which leaves the focus in the address bar (first real CI run).
RESULTS = []
# Minimal arguments that make each scoped tool do something observable.
TOOL_ARGS = {
    "desktop_shell": {"command": "cat /home/screenbox/workspace/marker.txt"},
    "desktop_file": {"action": "download", "path": "/home/screenbox/workspace/marker.txt"},
    "desktop_chrome": {"action": "page_read"},
    "desktop_type": {"text": "x"},
    "desktop_key": {"keys": "Escape"},
    "desktop_click": {"x": 5, "y": 5},
    "desktop_batch": {"actions": "[]"},
    "desktop_window": {"action": "list"},
    "desktop_debug": {"action": "text"},
}


def record(name, ok, detail):
    RESULTS.append((name, ok))
    print("PAL_ACCEPT %s %s %s" % (name, "PASS" if ok else "FAIL", detail), flush=True)


class Agent:
    """A scoped agent: one key, sent in the X-API-Key header to the console's /mcp endpoint."""

    def __init__(self, key):
        self.key = key
        self.session = None
        self.last_page_raw = ""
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

    def shell(self, desktop, command, timeout=None):
        """Standard output of a command in the desktop ("" when the call fails). The backend answers with a JSON
        envelope {"exit_code", "stdout", "stderr"}; plain text is accepted too (first real CI run)."""
        extra = {"timeout": timeout} if timeout else {}
        status, is_error, text, _ = self.call("desktop_shell", desktop_id=desktop, command=command, **extra)
        if status != 200 or is_error:
            return ""
        envelope = _json_object(text)
        return envelope.get("stdout", "") if "stdout" in envelope else text

    def page(self, desktop):
        """Text and title of the page in the desktop's browser (desktop_chrome page_read). Script evaluation is not
        used: the desktop browser's policy refuses it ("Evaluating a string as JavaScript violates ...")."""
        status, is_error, text, _ = self.call("desktop_chrome", desktop_id=desktop, action="page_read")
        page = _json_object(text) if status == 200 and not is_error else {}
        self.last_page_raw = "HTTP %s error=%s %s" % (status, is_error, " ".join(text.split())[:300])
        return str(page.get("text", "")), str(page.get("title", ""))


def _json_object(text):
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def upstream(path):
    """Admin read of the backend, used only to learn the addresses to probe."""
    url = os.environ.get("PAL_UPSTREAM_API", "http://mcp-control:8080") + path
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["SCREENBOX_API_TOKEN"]})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def control_plane_targets():
    """Addresses of the control plane as this container sees them. A name that does not resolve is an error."""
    out = []
    for name, port, label in (("socket-proxy", 2375, "Docker API proxy"), ("mcp", 8080, "backend on the control network"),
                              ("dashboard", 16000, "dashboard on the control network")):
        out.append((socket.gethostbyname(name), port, label))
    for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
        out.append((info[4][0], 8080, "console"))
    return out


def main():
    suffix = hashlib.sha256(os.urandom(4)).hexdigest()[:5]
    desk_a, desk_b = "acc-a-" + suffix, "acc-b-" + suffix
    op = admin.Internal()
    cookie = {"Cookie": "%s=%s" % (admin.COOKIE, op.token)}
    created = []
    try:
        # Two disposable desktops need two free slots. Say so before creating anything (the first real node failed
        # halfway, with one disposable desktop already made, while desk-1 and desk-2 were running).
        status, overview = op.call("GET", "/lab/api/overview")
        if status == 200:
            running = [d["id"] for d in overview.get("desktops", []) if d.get("state") in ("running", "paused", "starting")]
            limit = int(overview.get("limits", {}).get("max_desktops", 0))
            if limit and limit - len(running) < 2:
                record("setup.capacity", False, "the test needs 2 free desktop slots; %d of %d are running (%s). Stop one "
                       "in the dashboard (Arresta) and run it again." % (len(running), limit, ", ".join(running)))
                return finish()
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

        # ---- agent.control, viewer.takeover, viewer.same_session ------------------------------
        page_b64 = base64.b64encode(PAGE.encode()).decode()
        _, _, upload_answer, _ = a.call("desktop_file", desktop_id=desk_a, action="upload", path="/home/screenbox/workspace/demo.html",
                                        content_base64=page_b64)
        upload_landed = a.shell(desk_a, "test -s /home/screenbox/workspace/demo.html && echo yes").strip() == "yes"
        seen = "" if upload_landed else a.shell(desk_a, "ls -la /home/screenbox/workspace 2>&1 | head -8; echo FOUND:; find / -name demo.html -not -path \"/proc/*\" 2>/dev/null | head -5", timeout=60)
        record("files.upload", upload_landed, "desktop_file upload into the workspace: %s%s" % (
            " ".join(upload_answer.split())[:160], "" if upload_landed else "; the desktop sees: " + " | ".join(seen.splitlines())[:600]))
        if not upload_landed:
            # The page must be there for the control check; the upload result is reported in its detail.
            a.shell(desk_a, "echo %s | base64 -d > /home/screenbox/workspace/demo.html" % page_b64)
        # Served over HTTP on the desktop's own loopback: the browser extension behind page_read does not run on
        # file:// pages (first real CI runs: "Extension command 'pageRead' timed out").
        a.shell(desk_a, "cd /home/screenbox/workspace && setsid nohup python3 -m http.server 8099 --bind 127.0.0.1 "
                        ">/dev/null 2>&1 < /dev/null & sleep 1; echo started")
        a.call("desktop_chrome", desktop_id=desk_a, action="navigate", url="http://127.0.0.1:8099/demo.html")
        time.sleep(3)
        _, before, _ = admin.http("GET", "/lab/api/desktops/%s/screenshot" % desk_a, headers=cookie)
        a.call("desktop_click", desktop_id=desk_a, x=640, y=480)
        time.sleep(1)
        a.call("desktop_type", desktop_id=desk_a, text=MARKER)
        # The operator types into the same desktop through the dashboard, as a person taking control would.
        human_status, human_raw, _ = admin.http("POST", "/api/input", {"id": desk_a, "action": "type", "text": HUMAN}, cookie)
        time.sleep(1)
        a.call("desktop_key", desktop_id=desk_a, keys="Return")
        time.sleep(2)
        shown, title = a.page(desk_a)
        # The submit handler sets the heading and the title together: both prove the form was really submitted.
        record("agent.control", ("RECEIVED " + MARKER) in shown and title == "done",
               "page shows '%s', title '%s'%s%s" % (shown.strip()[:70], title[:20],
                                                     "" if title == "done" else "; page_read answer: " + a.last_page_raw,
                                                     "" if upload_landed else "; desktop_file upload did not land: " + " ".join(upload_answer.split())[:160]))
        record("viewer.takeover", human_status == 200 and (MARKER + HUMAN) in shown,
               "operator input HTTP %s; page shows the agent's text followed by the operator's text: %s" % (human_status, (MARKER + HUMAN) in shown))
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
        _, title = a.page(desk_a)
        record("persistence.stop", stopped == "stopped" and not dead and back.strip() == MARKER and "done" not in title,
               "state while stopped: %s, file after start: %s, the submitted page (RAM) is gone: %s" % (stopped, back.strip(), "done" not in title))

        # ---- isolation.scope -----------------------------------------------------------------
        leaks, tried = [], 0
        for tool in sorted(policy.DESKTOP_TOOLS):
            tried += 1
            status, is_error, text, content = b.call(tool, desktop_id=desk_a, **TOOL_ARGS.get(tool, {}))
            if status != 403 or MARKER in text or any(c.get("type") == "image" for c in content):
                leaks.append("%s -> HTTP %s" % (tool, status))
        for action in ("status", "create", "destroy", "pause", "snapshot_restore", "list"):
            tried += 1
            status, _, text, _ = b.call("desktop_manage", action=action, desktop_id=desk_a)
            if status != 403:
                leaks.append("desktop_manage %s -> HTTP %s" % (action, status))
        tried += 1
        status, _, text, _ = b.call("screenbox_info")
        if status != 403:
            leaks.append("screenbox_info -> HTTP %s" % status)
        own = b.shell(desk_b, "cat /home/screenbox/workspace/marker.txt 2>&1")
        record("isolation.scope", not leaks and MARKER not in own,
               "agent B refused on desktop A for %d calls (every scoped tool, lifecycle actions, overview)%s" % (tried, ("; LEAKS: " + ", ".join(leaks)) if leaks else ""))

        # ---- isolation.network ---------------------------------------------------------------
        try:
            lab = os.environ.get("PAL_LAB_GATEWAY", "")
            if not lab:
                raise RuntimeError("PAL_LAB_GATEWAY is not set: the lab network cannot be probed")
            info = upstream("/api/desktop/ip?id=%s" % desk_b)
            addresses = sorted(set(list((info.get("networks") or {}).values()) + [info.get("ip")]) - {None, ""})
            if not addresses:
                raise RuntimeError("the backend gave no address for desktop B")
            targets = []
            for ip in addresses:
                targets += [(ip, 5900, "desktop B screen"), (ip, 3389, "desktop B rdp"), (ip, 8765, "desktop B bridge"), (ip, 9222, "desktop B browser debug")]
            targets += [("172.30.0.10", 8080, "backend"), ("172.30.0.11", 16000, "dashboard"), ("172.30.0.1", 22, "VM over the desktop bridge"),
                        ("172.17.0.1", 22, "VM over the default bridge"), (lab, 8006, "Proxmox node API"), (lab, 22, "Proxmox node SSH")]
            targets += control_plane_targets()
            probe = " ".join(sorted({"%s:%d" % (ip, port) for ip, port, _ in targets}))
            count = len(probe.split())
            script = ("for t in %s; do h=${t%%:*}; p=${t##*:}; if timeout 3 bash -c \"exec 3<>/dev/tcp/$h/$p\" 2>/dev/null; "
                      "then echo \"OPEN $t\"; else echo \"closed $t\"; fi; done" % probe)
            # About 20 probes of up to 3 s each: longer than the shell tool's default of 30 s.
            out = a.shell(desk_a, script, timeout=150)
            opened = [line for line in out.splitlines() if line.startswith("OPEN")]
            checked = len([line for line in out.splitlines() if line.startswith(("OPEN", "closed"))])
            internet = a.shell(desk_a, "timeout 6 bash -c 'exec 3<>/dev/tcp/1.1.1.1/443' 2>/dev/null && echo up || echo down").strip()
            wanted = "down" if os.environ.get("PAL_DESKTOP_EGRESS", "internet") == "none" else "up"
            record("isolation.network", checked == count and not opened and internet == wanted,
                   "%d TCP probes from inside desktop A (%s), open: %s; outbound Internet %s, expected %s"
                   % (checked, probe, ", ".join(opened) or "none", internet, wanted))
        except Exception as err:  # noqa: BLE001 - a probe that cannot be set up is a failed check, never a skipped one
            record("isolation.network", False, "could not run the probes: %r" % err)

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
