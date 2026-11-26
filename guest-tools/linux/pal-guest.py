#!/usr/bin/env python3
"""pal-guest: the lab's agent inside a Linux computer VM (docs/PLAN-AGENT-API.md 2.7).

Runs in the logged-in user's desktop session. It polls the lab console's guest channel and runs one job at a time:
  desktop  agent-desktop <argv...>   (the accessibility tree of the user's apps)
  shell    bash -lc <command>         (as this user)
It opens no port. It never logs the token, job text or output.

Where the settings come from (first match wins):
  console URL  PAL_GUEST_URL, else SMBIOS family "pal-guest <url>" (/sys/class/dmi/id/product_family)
  token        PAL_GUEST_TOKEN_FILE, else /run/pal-guest/token (written at boot by pal-guest-identity.service
               from the SMBIOS serial, readable only by the desktop user)
Test hooks: PAL_GUEST_AGENT_DESKTOP and PAL_GUEST_SHELL hold JSON lists that replace the two commands.
"""

import json
import os
import platform
import subprocess
import sys
import time
import urllib.error
import urllib.request

AGENT = "pal-guest/1 linux"
DEFAULT_AGENT_DESKTOP = ["/opt/pal-guest/agent-desktop"]
DEFAULT_SHELL = ["bash", "-lc"]
FAMILY_FILE = "/sys/class/dmi/id/product_family"
TOKEN_FILE = "/run/pal-guest/token"
POLL_TIMEOUT = 40
MAX_OUTPUT = 1024 * 1024
DESKTOP_TIMEOUT = 90
MAX_BACKOFF = 30


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A request that carries a credential is never sent on to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def log(message):
    print("pal-guest: %s" % message, file=sys.stderr, flush=True)


def read_first_line(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.readline().strip()
    except OSError:
        return ""


def console_url():
    url = os.environ.get("PAL_GUEST_URL", "").strip()
    if not url:
        family = read_first_line(FAMILY_FILE)
        if family.startswith("pal-guest "):
            url = family[len("pal-guest "):].strip()
    if not url.startswith(("http://", "https://")) or any(c in url for c in " \r\n\t"):
        return ""
    return url.rstrip("/")


def token():
    value = read_first_line(os.environ.get("PAL_GUEST_TOKEN_FILE", TOKEN_FILE))
    return value if value.startswith("pg_") and len(value) < 200 else ""


def command_list(variable, default):
    raw = os.environ.get(variable)
    if not raw:
        return list(default)
    value = json.loads(raw)
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        raise SystemExit("%s must be a JSON list of strings" % variable)
    return value


def cap(data):
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else (data or "")
    if len(text) > MAX_OUTPUT:
        return text[:MAX_OUTPUT] + "\n[pal-guest: output cut at 1 MB]"
    return text


def run(argv, stdin_text, timeout):
    """Run one command from an argument list (no shell). Returns the result record."""
    try:
        done = subprocess.run(argv, input=(stdin_text or "").encode("utf-8") if stdin_text is not None else None,
                              stdin=None if stdin_text is not None else subprocess.DEVNULL,
                              capture_output=True, timeout=timeout, check=False)
        return {"exit": done.returncode, "stdout": cap(done.stdout), "stderr": cap(done.stderr)[:8000]}
    except subprocess.TimeoutExpired:
        return {"exit": 124, "stdout": "", "stderr": "timed out after %d s" % timeout}
    except OSError as err:
        return {"exit": 127, "stdout": "", "stderr": "cannot start %s: %s" % (os.path.basename(argv[0]), err.strerror)}


def do_job(job, agent_desktop, shell):
    kind = job.get("kind")
    if kind == "desktop":
        argv = job.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            return {"exit": 2, "stdout": "", "stderr": "bad job"}
        return run(agent_desktop + argv, job.get("stdin"), DESKTOP_TIMEOUT)
    if kind == "shell":
        command = job.get("command")
        timeout = job.get("timeout_s", 60)
        if not isinstance(command, str) or not isinstance(timeout, int) or not 1 <= timeout <= 120:
            return {"exit": 2, "stdout": "", "stderr": "bad job"}
        return run(shell + [command], None, timeout)
    return {"exit": 2, "stdout": "", "stderr": "unknown job kind"}


def post(url, secret, path, body, timeout):
    request = urllib.request.Request(url + path, data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json"})
    with _OPENER.open(request, timeout=timeout) as answer:
        return json.loads(answer.read() or b"{}")


def agent_desktop_version(agent_desktop):
    done = run(agent_desktop + ["--version"], None, 15)
    return done["stdout"].strip()[:60] if done["exit"] == 0 else "missing"


def main():
    agent_desktop = command_list("PAL_GUEST_AGENT_DESKTOP", DEFAULT_AGENT_DESKTOP)
    shell = command_list("PAL_GUEST_SHELL", DEFAULT_SHELL)
    once = "--once" in sys.argv
    backoff = 1
    hello = None
    while True:
        url, secret = console_url(), token()
        if not url or not secret:
            log("no console address or token yet (SMBIOS and %s); waiting" % TOKEN_FILE)
            time.sleep(min(backoff, MAX_BACKOFF))
            backoff = min(backoff * 2, MAX_BACKOFF)
            continue
        if hello is None:
            hello = {"agent": AGENT, "os": platform.platform()[:100], "agent_desktop": agent_desktop_version(agent_desktop)}
        try:
            answer = post(url, secret, "/guest/v1/poll", hello, POLL_TIMEOUT)
            backoff = 1
            for job in answer.get("jobs", []) if isinstance(answer, dict) else []:
                if not isinstance(job, dict) or not isinstance(job.get("id"), str):
                    continue
                result = do_job(job, agent_desktop, shell)
                post(url, secret, "/guest/v1/result", dict(result, id=job["id"]), 30)
        except urllib.error.HTTPError as err:
            log("console answered HTTP %d" % err.code)
            time.sleep(min(backoff, MAX_BACKOFF))
            backoff = min(backoff * 2, MAX_BACKOFF)
        except (urllib.error.URLError, OSError, ValueError) as err:
            log("console not reachable (%s)" % type(err).__name__)
            time.sleep(min(backoff, MAX_BACKOFF))
            backoff = min(backoff * 2, MAX_BACKOFF)
        if once:
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
