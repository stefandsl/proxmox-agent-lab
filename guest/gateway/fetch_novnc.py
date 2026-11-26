"""Fetch noVNC at image build time: check the archive's SHA-256, keep only core/, vendor/ and LICENSE.txt.

Usage: python -I fetch_novnc.py <url> <sha256> <destination folder>
The url may be file:// (tests). Nothing is unpacked when the digest does not match.
"""
import hashlib
import io
import sys
import tarfile
import urllib.request


def fetch(url, want, dest):
    data = urllib.request.urlopen(url, timeout=120).read()
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise SystemExit("noVNC digest mismatch: " + got)
    tar = tarfile.open(fileobj=io.BytesIO(data))
    root = tar.getnames()[0].split("/")[0]
    keep = []
    for member in tar.getmembers():
        parts = member.name.split("/")
        if not member.isfile() or parts[0] != root:
            continue
        if parts[1:2] in (["core"], ["vendor"]) or member.name == root + "/LICENSE.txt":
            member.name = member.name[len(root) + 1:]
            keep.append(member)
    tar.extractall(dest, members=keep, filter="data")
    return [m.name for m in keep]


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("usage: fetch_novnc.py <url> <sha256> <destination>")
    fetch(sys.argv[1], sys.argv[2], sys.argv[3])
