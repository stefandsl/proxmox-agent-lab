"""Root-readable deployment state: manifest, step journal, keys and the install lock.

The manifest is replaced atomically. The journal is append-only and flushed to
disk after each record, so a crash leaves a readable history.
"""

import contextlib
import json
import os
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
                    raise Locked("Un'altra installazione usa gia %s. Attendere che termini." % self.root)
            except ImportError:  # Windows development hosts only
                import msvcrt
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise Locked("Un'altra installazione usa gia %s. Attendere che termini." % self.root)
            handle.seek(0)
            handle.truncate()
            handle.write("%d %s\n" % (os.getpid(), _now()))
            handle.flush()
            yield
        finally:
            handle.close()
