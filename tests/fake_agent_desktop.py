"""Fake agent-desktop for the guest agent tests: prints one JSON envelope that echoes what it received.

Usage as the guest agent's command: [sys.executable, "tests/fake_agent_desktop.py"].
"""

import json
import sys


def main(argv):
    if argv == ["--version"]:
        print("agent-desktop 9.9.9-fake")
        return 0
    # agent-desktop reads UTF-8 from stdin whatever the console code page is; so does this fake.
    stdin = sys.stdin.buffer.read().decode("utf-8") if "--stdin" in argv else None
    command = argv[0] if argv else ""
    if command == "get" and "@stale:e1" in argv:
        print(json.dumps({"version": "2.6", "ok": False, "command": command, "error": {"code": "STALE_REF"}}))
        print("ref is stale", file=sys.stderr)
        return 3
    print(json.dumps({"version": "2.6", "ok": True, "command": command, "data": {"argv": argv, "stdin": stdin}}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
