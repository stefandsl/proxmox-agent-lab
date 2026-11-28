#!/usr/bin/env python3
"""Apply the recorded upstream patches. Exact, verified, and safe to run twice.

Usage: apply.py <upstream source dir>
Exit 0 when every file ends at its expected digest. Any surprise is an error:
a tree that is neither the pinned original nor the expected result is refused.
"""

import hashlib
import json
import os
import sys


def digest(data):
    return hashlib.sha256(data).hexdigest()


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: apply.py <upstream source dir>")
    root = sys.argv[1]
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "patches.json"), encoding="utf-8") as fh:
        patches = json.load(fh)["patches"]
    for index, patch in enumerate(patches):
        path = os.path.join(root, patch["file"])
        with open(path, "rb") as fh:
            data = fh.read()
        now = digest(data)
        # Several patches may change one file, in order. A file already at the result of this patch, or of a later
        # patch of the same file, has this one applied (a second setup run sees the final digest).
        done = {p["sha256_after"] for p in patches[index:] if p["file"] == patch["file"]}
        if now in done:
            print("PATCH %s already applied" % patch["id"])
            continue
        if now != patch["sha256_before"]:
            sys.exit("PATCH %s: %s is not the pinned upstream file (sha256 %s). Refusing to build." % (patch["id"], patch["file"], now))
        old, new = patch["old"].encode(), patch["new"].encode()
        if data.count(old) != 1:
            sys.exit("PATCH %s: expected exactly one match in %s." % (patch["id"], patch["file"]))
        data = data.replace(old, new)
        if digest(data) != patch["sha256_after"]:
            sys.exit("PATCH %s: result digest mismatch." % patch["id"])
        with open(path, "wb") as fh:
            fh.write(data)
        print("PATCH %s applied" % patch["id"])


if __name__ == "__main__":
    main()
