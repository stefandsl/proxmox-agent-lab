"""Root-readable deployment state: manifest, step journal, keys and the install lock.

The manifest is replaced atomically. The journal is append-only and flushed to
disk after each record, so a crash leaves a readable history.
"""

import contextlib
import hashlib
import json
import os
import stat
import time
import uuid

from .errors import Locked

SCHEMA = 1


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_private(path, text):
    """Write a file readable by root only, atomically."""
    tmp = "%s.tmp-%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    os.replace(tmp, path)


# ---- files on the node that the installer shares with administrators -------------------------
# A cloud-init snippet and the network helper live in folders that other people use too. The installer
# creates such a file only when the name is free, replaces it only when the content on disk is content
# that this installation wrote, and removes it only under the same condition. A symbolic link is never
# followed. Where the platform allows it the file is reached through an open handle of its folder, so a
# folder swapped during the operation cannot redirect it.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)
_AT_DIR = hasattr(os, "O_DIRECTORY") and all(f in os.supports_dir_fd for f in (os.open, os.unlink, os.lstat, os.rename))


@contextlib.contextmanager
def _folder(path):
    """Yield (dir_fd, name) for a path. dir_fd is None where the platform has no folder handles."""
    parent, name = os.path.split(os.path.abspath(path))
    if not _AT_DIR:
        yield None, path
        return
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW)
    try:
        yield fd, name
    finally:
        os.close(fd)


def _read_identity(name, dir_fd):
    """Return (sha256, (device, inode)) of a regular file opened without following a link.
    Return None when the name is free. Raise OSError for a link or for anything that is not a file."""
    try:
        fd = os.open(name, os.O_RDONLY | _NOFOLLOW | _BINARY, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file: %s" % name)
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest(), (info.st_dev, info.st_ino)
    finally:
        os.close(fd)


def _same_file(name, dir_fd, identity):
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) == identity


def _create_exclusive(name, dir_fd, data, mode):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY, mode, dir_fd=dir_fd)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


def write_owned(path, text, accepted=(), mode=0o600):
    """Write a file that this installation owns, without ever destroying one that it does not own.

    Return "created" (the name was free), "unchanged" (the content is already there), "replaced" (the old
    content was written by this installation: its digest is in `accepted`) or "foreign" (something else is
    there: nothing was written).
    """
    data = text.encode("utf-8")
    wanted = hashlib.sha256(data).hexdigest()
    with _folder(path) as (dir_fd, name):
        try:
            _create_exclusive(name, dir_fd, data, mode)
            return "created"
        except FileExistsError:
            pass
        except PermissionError:
            # Some platforms answer this way when the name is taken by a folder.
            if not os.path.lexists(path):
                raise
            return "foreign"
        try:
            found = _read_identity(name, dir_fd)
        except OSError:
            return "foreign"
        if found is None:
            # It was there a moment ago and is gone now: someone else works on this name.
            return "foreign"
        digest, identity = found
        if digest == wanted:
            return "unchanged"
        if digest not in {d for d in accepted if d}:
            return "foreign"
        tmp = "%s.pal-tmp-%s" % (name, uuid.uuid4().hex)
        _create_exclusive(tmp, dir_fd, data, mode)
        try:
            # The file that is replaced must still be the file that was read.
            if not _same_file(name, dir_fd, identity):
                raise OSError("changed during the write")
            if dir_fd is not None:
                os.rename(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            else:
                os.replace(tmp, name)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=dir_fd)
            return "foreign"
        return "replaced"


def owned_state(path, accepted):
    """Return "absent", "same" (content written by this installation) or "changed". Read only."""
    with _folder(path) as (dir_fd, name):
        try:
            found = _read_identity(name, dir_fd)
        except OSError:
            return "changed"
    if found is None:
        return "absent"
    return "same" if found[0] in {d for d in accepted if d} else "changed"


def unlink_owned(path, accepted):
    """Remove a file only when its content is content that this installation wrote.
    Return "absent", "removed" or "changed" (left in place)."""
    with _folder(path) as (dir_fd, name):
        try:
            found = _read_identity(name, dir_fd)
        except OSError:
            return "changed"
        if found is None:
            return "absent"
        digest, identity = found
        if digest not in {d for d in accepted if d} or not _same_file(name, dir_fd, identity):
            return "changed"
        os.unlink(name, dir_fd=dir_fd)
        return "removed"


class State:
    def __init__(self, root, deployment):
        self.root = root
        self.deployment = deployment
        self.dir = os.path.join(root, deployment)
        self.manifest_path = os.path.join(self.dir, "manifest.json")
        self.journal_path = os.path.join(self.dir, "journal.jsonl")
        self.keys_dir = os.path.join(self.dir, "keys")
        self.logs_dir = os.path.join(self.dir, "logs")
        self.known_hosts = os.path.join(self.dir, "known_hosts")
        self._lock_handle = None

    def exists(self):
        return os.path.isfile(self.manifest_path)

    def ensure_dirs(self):
        _private_dir(self.root)
        _private_dir(self.dir)
        _private_dir(self.keys_dir)
        _private_dir(self.logs_dir)

    # ---- manifest ----------------------------------------------------------
    def load(self):
        if not self.exists():
            return None
        with open(self.manifest_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def new_manifest(self, node, backend, release):
        return {
            "schema": SCHEMA,
            "deployment": self.deployment,
            "deployment_id": uuid.uuid4().hex,
            "backend": backend,
            "node": node,
            "release": release,
            "created_at": _now(),
            "vms": {},
            "files": [],
            "runs": [],
        }

    def save(self, manifest):
        manifest["updated_at"] = _now()
        write_private(self.manifest_path, json.dumps(manifest, indent=1, sort_keys=True) + "\n")

    # ---- journal -----------------------------------------------------------
    def journal(self, run_id, step, phase, **data):
        record = {"ts": _now(), "run": run_id, "step": step, "phase": phase}
        record.update(data)
        fd = os.open(self.journal_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def entries(self):
        if not os.path.isfile(self.journal_path):
            return []
        out = []
        with open(self.journal_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    out.append({"step": "?", "phase": "corrupt-line"})
        return out

    def open_intents(self):
        """Steps that were started and never finished. Keyed by (step, target)."""
        pending = {}
        for rec in self.entries():
            key = (rec.get("step"), rec.get("target"))
            if rec.get("phase") == "intent":
                pending[key] = rec
            elif rec.get("phase") in ("done", "failed", "abandoned"):
                pending.pop(key, None)
        return pending

    # ---- lock --------------------------------------------------------------
    @contextlib.contextmanager
    def lock(self):
        """One installer at a time per state root. Fails at once if held."""
        _private_dir(self.root)
        path = os.path.join(self.root, ".install.lock")
        handle = open(path, "a+")
        try:
            try:
                import fcntl
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise Locked("Un'altra installazione usa già %s. Attendere che termini." % self.root)
            except ImportError:  # Windows development hosts only
                import msvcrt
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise Locked("Un'altra installazione usa già %s. Attendere che termini." % self.root)
            handle.seek(0)
            handle.truncate()
            handle.write("%d %s\n" % (os.getpid(), _now()))
            handle.flush()
            yield
        finally:
            handle.close()
