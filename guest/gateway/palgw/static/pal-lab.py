#!/usr/bin/env python3
"""pal-lab: use the computers of a Proxmox agent lab from a terminal (docs/PLAN-AGENT-API.md 2.8).

One file, Python 3.8+, standard library only. It talks to the lab console's fleet API with a fleet key made in
the dashboard (section "Chiavi API").

Settings:  PAL_LAB_URL   console address, for example http://localhost:18080
           PAL_LAB_KEY   fleet key (palf_...), or --key-file FILE (first line), so the key stays out of history

  pal-lab types                                  computer types and quota
  pal-lab list                                   this key's computers
  pal-lab create ID --type TYPE [--label TEXT]   create, wait, print the computer's agent key once
  pal-lab start|stop ID
  pal-lab reset|delete ID --yes                  recreate from the template / delete with its disk
  pal-lab tools ID                               tools of one computer
  pal-lab screenshot ID [-o FILE.png]            the screen (frame of at most 1280x800)
  pal-lab click ID X Y [--right] [--double]      coordinates of the screenshot
  pal-lab type ID TEXT | key ID COMBO            keyboard, for example: key win-1 ctrl+alt+t
  pal-lab app ID [--stdin T] COMMAND [ARGS...]   agent-desktop in the VM: app win-1 snapshot --app Notepad -i
                                                 (options of pal-lab come before COMMAND; the rest goes to agent-desktop)
  pal-lab shell ID COMMAND [--timeout S]         one shell command as the VM's user
  pal-lab call ID TOOL JSON                      any tool with JSON arguments

Output is JSON; --pretty indents it. Exit code 0 = done, 1 = the lab refused or the tool failed, 2 = bad usage.
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A request that carries a credential is never sent on to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class LabError(Exception):
    """The lab refused, or a tool failed (exit code 1)."""


class UsageError(Exception):
    """The command line is incomplete or wrong (exit code 2)."""


class Lab:
    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.key = key

    def request(self, method, path, body=None, timeout=120):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        try:
            with _OPENER.open(request, timeout=timeout) as answer:
                raw = answer.read()
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                message = json.loads(raw).get("error") or raw.decode("utf-8", "replace")
            except (ValueError, AttributeError):
                message = raw.decode("utf-8", "replace")[:200]
            raise LabError("HTTP %d: %s" % (err.code, message)) from None
        except urllib.error.URLError as err:
            raise LabError("cannot reach %s (%s)" % (self.url, err.reason)) from None
        return json.loads(raw) if raw else {}

    def wait(self, job, seconds=900):
        deadline = time.time() + seconds
        while job.get("state") == "running" and time.time() < deadline:
            time.sleep(2)
            job = self.request("GET", "/fleet/v1/jobs/" + job["id"])
        return job

    def tool(self, computer, name, arguments):
        return self.request("POST", "/fleet/v1/computers/%s/tools/%s" % (computer, name), arguments, timeout=180)


def tool_output(result, out_file=None, text=False):
    """Turn an MCP tool result into printable data; save a screenshot when asked. Raises LabError on a tool error."""
    content = result.get("content", [])
    texts = [c.get("text", "") for c in content if c.get("type") == "text"]
    if result.get("isError"):
        raise LabError("; ".join(texts) or "the tool failed")
    images = [c for c in content if c.get("type") == "image"]
    if images:
        target = out_file or "screenshot.png"
        with open(target, "wb") as fh:
            fh.write(base64.b64decode(images[0]["data"]))
        info = json.loads(texts[0]) if texts else {}
        return dict(info, saved=os.path.abspath(target))
    joined = "\n".join(texts)
    if text:
        return {"stdout": joined}
    try:
        return json.loads(joined)
    except ValueError:
        return {"text": joined}


def parse(argv):
    parser = argparse.ArgumentParser(prog="pal-lab", description="Use the computers of a Proxmox agent lab.")
    parser.add_argument("--url", default=os.environ.get("PAL_LAB_URL", ""))
    parser.add_argument("--key-file", help="file whose first line is the fleet key")
    parser.add_argument("--pretty", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("types")
    sub.add_parser("list")
    p = sub.add_parser("create")
    p.add_argument("id")
    p.add_argument("--type", required=True)
    p.add_argument("--label", default="")
    p.add_argument("--no-wait", action="store_true")
    for name in ("start", "stop", "tools"):
        sub.add_parser(name).add_argument("id")
    for name in ("reset", "delete"):
        p = sub.add_parser(name)
        p.add_argument("id")
        p.add_argument("--yes", action="store_true", help="confirm: the computer's data is lost")
    p = sub.add_parser("screenshot")
    p.add_argument("id")
    p.add_argument("-o", "--output")
    p = sub.add_parser("click")
    p.add_argument("id")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--right", action="store_true")
    p.add_argument("--double", action="store_true")
    p = sub.add_parser("type")
    p.add_argument("id")
    p.add_argument("text")
    p = sub.add_parser("key")
    p.add_argument("id")
    p.add_argument("combo")
    p = sub.add_parser("app")
    p.add_argument("id")
    p.add_argument("command")
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.add_argument("--stdin", dest="stdin_text")
    p = sub.add_parser("shell")
    p.add_argument("id")
    p.add_argument("command")
    p.add_argument("--timeout", type=int, default=60)
    p = sub.add_parser("call")
    p.add_argument("id")
    p.add_argument("tool")
    p.add_argument("arguments", nargs="?", default="{}")
    return parser.parse_args(argv)


def key_from(args):
    if args.key_file:
        with open(args.key_file, encoding="utf-8") as fh:
            return fh.readline().strip()
    return os.environ.get("PAL_LAB_KEY", "").strip()


def run(args, lab):
    cmd = args.cmd
    if cmd == "types":
        return lab.request("GET", "/fleet/v1/types")
    if cmd == "list":
        return lab.request("GET", "/fleet/v1/computers")
    if cmd == "create":
        job = lab.request("POST", "/fleet/v1/computers", {"id": args.id, "type": args.type, "label": args.label})
        if args.no_wait:
            return job
        job = lab.wait(job)
        if job.get("state") != "done":
            raise LabError("create %s: %s" % (job.get("state"), job.get("error") or "not finished"))
        return job
    if cmd in ("start", "stop"):
        return lab.request("POST", "/fleet/v1/computers/%s/%s" % (args.id, cmd), {})
    if cmd in ("reset", "delete"):
        if not args.yes:
            raise UsageError("%s deletes the computer's data; add --yes to confirm" % cmd)
        if cmd == "reset":
            job = lab.request("POST", "/fleet/v1/computers/%s/reset" % args.id, {"confirm": args.id})
        else:
            job = lab.request("DELETE", "/fleet/v1/computers/%s" % args.id, {"confirm": args.id})
        return lab.wait(job)
    if cmd == "tools":
        return lab.request("GET", "/fleet/v1/computers/%s/tools" % args.id)
    if cmd == "screenshot":
        return tool_output(lab.tool(args.id, "screenshot", {}), args.output)
    if cmd == "click":
        arguments = {"x": args.x, "y": args.y, "button": "right" if args.right else "left", "double": args.double}
        return tool_output(lab.tool(args.id, "click", arguments))
    if cmd == "type":
        return tool_output(lab.tool(args.id, "type", {"text": args.text}))
    if cmd == "key":
        return tool_output(lab.tool(args.id, "key", {"keys": args.combo}))
    if cmd == "app":
        arguments = {"command": args.command, "args": list(args.args)}
        if args.stdin_text is not None:
            arguments["stdin"] = args.stdin_text
        return tool_output(lab.tool(args.id, "desktop", arguments))
    if cmd == "shell":
        return tool_output(lab.tool(args.id, "shell", {"command": args.command, "timeout_s": args.timeout}), text=True)
    if cmd == "call":
        try:
            arguments = json.loads(args.arguments)
        except ValueError:
            raise UsageError("the arguments must be JSON") from None
        return tool_output(lab.tool(args.id, args.tool, arguments))
    raise UsageError("unknown command")


def main(argv=None):
    # UTF-8 output everywhere: on Windows a pipe defaulted to the ANSI code page and garbled "capacità".
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parse(sys.argv[1:] if argv is None else argv)
    key = key_from(args)
    if not args.url or not key:
        print("pal-lab: set PAL_LAB_URL and PAL_LAB_KEY (or --url and --key-file)", file=sys.stderr)
        return 2
    try:
        result = run(args, Lab(args.url, key))
    except UsageError as err:
        print("pal-lab: %s" % err, file=sys.stderr)
        return 2
    except LabError as err:
        print("pal-lab: %s" % err, file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2 if args.pretty else None, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
