#!/usr/bin/env python3
"""pal-guest: the lab's agent inside a Linux computer VM (docs/PLAN-AGENT-API.md 2.7).

Runs in the logged-in user's desktop session. It polls the lab console's guest channel and runs one job at a time:
  desktop  agent-desktop <argv...>   (the accessibility tree of the user's apps)
  shell    bash -lc <command>         (as this user)
It opens no port. It never logs the token, job text or output.
It talks only HTTPS to the one certificate whose SHA-256 the lab wrote into this VM (pinned), and never follows
a redirect: on a shared lab network another VM must not be able to pose as the console.

Where the settings come from (first match wins):
  console      PAL_GUEST_URL and PAL_GUEST_PIN, else SMBIOS family "pal-guest <https url> <sha256 pin>"
               (/sys/class/dmi/id/product_family)
  token        PAL_GUEST_TOKEN_FILE, else /run/pal-guest/token (written at boot by pal-guest-identity.service
               from the SMBIOS serial, readable only by the desktop user)
Test hooks: PAL_GUEST_AGENT_DESKTOP and PAL_GUEST_SHELL hold JSON lists that replace the two commands.
"""

import hashlib
import http.client
import json
import os
import platform
import re
import ssl
import subprocess
import sys
import time
from urllib.parse import urlsplit

AGENT = "pal-guest/1 linux"
DEFAULT_AGENT_DESKTOP = ["/opt/pal-guest/agent-desktop"]
DEFAULT_SHELL = ["bash", "-lc"]
FAMILY_FILE = "/sys/class/dmi/id/product_family"
TOKEN_FILE = "/run/pal-guest/token"
POLL_TIMEOUT = 40
MAX_OUTPUT = 1024 * 1024
DESKTOP_TIMEOUT = 90
MAX_BACKOFF = 30


PIN_RE = re.compile(r"^[0-9a-f]{64}$")
URL_RE = re.compile(r"^https://[A-Za-z0-9.\-]+(:[0-9]{1,5})?$")


class ConsoleError(Exception):
    """The console answered with an error status, or it is not the pinned console."""


def log(message):
    print("pal-guest: %s" % message, file=sys.stderr, flush=True)


def read_first_line(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.readline().strip()
    except OSError:
        return ""


def console():
    """(https url, certificate pin) of the lab console, or ("", "")."""
    url = os.environ.get("PAL_GUEST_URL", "").strip()
    pin = os.environ.get("PAL_GUEST_PIN", "").strip().lower()
    if not url:
        parts = read_first_line(FAMILY_FILE).split()
        if len(parts) == 3 and parts[0] == "pal-guest":
            url, pin = parts[1], parts[2].lower()
    if not URL_RE.match(url) or not PIN_RE.match(pin):
        return "", ""
    return url, pin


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


_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
_TLS.minimum_version = ssl.TLSVersion.TLSv1_2
_TLS.check_hostname = False
_TLS.verify_mode = ssl.CERT_NONE  # no CA in a lab: the certificate is checked against the pin below instead


def post(url, pin, secret, path, body, timeout):
    """One POST to the pinned console. The token is sent only after the certificate matched."""
    parts = urlsplit(url)
    conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout, context=_TLS)
    try:
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)
        if not der or hashlib.sha256(der).hexdigest() != pin:
            raise ConsoleError("the console certificate does not match the pin")
        conn.request("POST", path, body=json.dumps(body).encode("utf-8"),
                     headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json"})
        answer = conn.getresponse()
        data = answer.read()
        if answer.status != 200:
            raise ConsoleError("console answered HTTP %d" % answer.status)
        return json.loads(data or b"{}")
    finally:
        conn.close()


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
        (url, pin), secret = console(), token()
        if not url or not secret:
            log("no console address, pin or token yet (SMBIOS and %s); waiting" % TOKEN_FILE)
            time.sleep(min(backoff, MAX_BACKOFF))
            backoff = min(backoff * 2, MAX_BACKOFF)
            continue
        if hello is None:
            hello = {"agent": AGENT, "os": platform.platform()[:100], "agent_desktop": agent_desktop_version(agent_desktop)}
        try:
            answer = post(url, pin, secret, "/guest/v1/poll", hello, POLL_TIMEOUT)
            backoff = 1
            for job in answer.get("jobs", []) if isinstance(answer, dict) else []:
                if not isinstance(job, dict) or not isinstance(job.get("id"), str):
                    continue
                result = do_job(job, agent_desktop, shell)
                post(url, pin, secret, "/guest/v1/result", dict(result, id=job["id"]), 30)
        except ConsoleError as err:
            log(str(err))
            time.sleep(min(backoff, MAX_BACKOFF))
            backoff = min(backoff * 2, MAX_BACKOFF)
        except (OSError, ValueError, http.client.HTTPException) as err:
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
