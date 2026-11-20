"""Digest helpers shared by the installer, the release builder and the tests."""

import hashlib
import tarfile


def file_digest(path, algo="sha256"):
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_sha256(archive_path):
    """Hash the content of a source archive, independent of tar and gzip encoding.

    The first path component (the archive's top folder) is ignored. Returns
    (hex digest, file count).
    """
    entries = []
    with tarfile.open(archive_path, mode="r:*") as tar:
        for member in tar:
            parts = member.name.split("/", 1)
            if len(parts) < 2 or not parts[1]:
                continue
            rel = parts[1]
            if member.isfile():
                data = tar.extractfile(member).read()
                entries.append((rel, "f", "x" if member.mode & 0o100 else "-", hashlib.sha256(data).hexdigest()))
            elif member.issym():
                entries.append((rel, "l", "-", hashlib.sha256(member.linkname.encode()).hexdigest()))
    h = hashlib.sha256()
    for rel, kind, xbit, digest in sorted(entries):
        h.update(("%s\0%s\0%s\0%s\n" % (rel, kind, xbit, digest)).encode())
    return h.hexdigest(), len(entries)
