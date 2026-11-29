"""Persistent state of the gateway: operator account, sessions, desktop to agent mapping.

SQLite in the pal-data volume. Secrets are stored as hashes only: the operator
password with scrypt, session tokens and agent keys with SHA-256.
"""

import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS operator (
  username TEXT PRIMARY KEY, salt BLOB NOT NULL, hash BLOB NOT NULL,
  must_change INTEGER NOT NULL DEFAULT 1, changed_at REAL
);
CREATE TABLE IF NOT EXISTS session (
  token_hash TEXT PRIMARY KEY, username TEXT NOT NULL, csrf TEXT NOT NULL,
  created REAL NOT NULL, seen REAL NOT NULL, internal INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS desktop (
  id TEXT PRIMARY KEY, label TEXT NOT NULL DEFAULT '', agent_id TEXT NOT NULL,
  key_hash TEXT, key_created REAL, created REAL NOT NULL, baseline_at REAL
);
CREATE TABLE IF NOT EXISTS computer (
  id TEXT PRIMARY KEY, type TEXT NOT NULL, label TEXT NOT NULL DEFAULT '',
  key_hash TEXT, key_created REAL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS fleet_key (
  id TEXT PRIMARY KEY, label TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
  created REAL NOT NULL, last_used REAL, revoked REAL
);
CREATE TABLE IF NOT EXISTS export (
  name TEXT PRIMARY KEY, desktop_id TEXT NOT NULL, created REAL NOT NULL, bytes INTEGER NOT NULL, note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS setting (
  name TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT ''
);
"""

SESSION_IDLE = 12 * 3600
SESSION_MAX = 7 * 86400
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}


def sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _scrypt(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, **SCRYPT)


class Store:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._migrate()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def _migrate(self):
        """Columns added after 0.1.5. An existing database gets them once; new ones have them already."""
        have = {r["name"] for r in self._conn.execute("PRAGMA table_info(computer)").fetchall()}
        for column in ("owner_key TEXT", "guest_hash TEXT"):
            if column.split()[0] not in have:
                self._conn.execute("ALTER TABLE computer ADD COLUMN %s" % column)

    def _x(self, sql, args=()):
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    # ---- operator -----------------------------------------------------------
    def operator(self):
        rows = self._x("SELECT username, must_change, changed_at FROM operator LIMIT 1")
        return dict(rows[0]) if rows else None

    def set_password(self, username, password, must_change):
        salt = secrets.token_bytes(16)
        self._x("DELETE FROM operator")
        self._x("INSERT INTO operator(username, salt, hash, must_change, changed_at) VALUES(?,?,?,?,?)",
                (username, salt, _scrypt(password, salt), 1 if must_change else 0, None if must_change else time.time()))

    def check_password(self, username, password):
        rows = self._x("SELECT salt, hash FROM operator WHERE username=?", (username,))
        if not rows:
            _scrypt(password, b"0" * 16)  # same work for an unknown user
            return False
        return hmac.compare_digest(_scrypt(password, rows[0]["salt"]), rows[0]["hash"])

    # ---- sessions -----------------------------------------------------------
    def new_session(self, username, internal=False):
        token = secrets.token_urlsafe(32)
        now = time.time()
        self._x("INSERT INTO session(token_hash, username, csrf, created, seen, internal) VALUES(?,?,?,?,?,?)",
                (sha256(token), username, secrets.token_urlsafe(24), now, now, 1 if internal else 0))
        return token

    def session(self, token):
        if not token:
            return None
        rows = self._x("SELECT * FROM session WHERE token_hash=?", (sha256(token),))
        if not rows:
            return None
        row, now = dict(rows[0]), time.time()
        limit = 300 if row["internal"] else SESSION_IDLE
        if now - row["seen"] > limit or now - row["created"] > SESSION_MAX:
            self.end_session(token)
            return None
        if now - row["seen"] > 60:
            self._x("UPDATE session SET seen=? WHERE token_hash=?", (now, row["token_hash"]))
        return row

    def end_session(self, token):
        self._x("DELETE FROM session WHERE token_hash=?", (sha256(token),))

    def end_all_sessions(self):
        self._x("DELETE FROM session")

    # ---- desktops -----------------------------------------------------------
    def desktops(self):
        return {r["id"]: dict(r) for r in self._x("SELECT * FROM desktop ORDER BY created")}

    def desktop(self, desktop_id):
        rows = self._x("SELECT * FROM desktop WHERE id=?", (desktop_id,))
        return dict(rows[0]) if rows else None

    def upsert_desktop(self, desktop_id, label, agent_id):
        if self.desktop(desktop_id):
            self._x("UPDATE desktop SET agent_id=? WHERE id=?", (agent_id, desktop_id))
            if label:
                self._x("UPDATE desktop SET label=? WHERE id=?", (label, desktop_id))
        else:
            now = time.time()
            self._x("INSERT INTO desktop(id, label, agent_id, created, baseline_at) VALUES(?,?,?,?,?)", (desktop_id, label or "", agent_id, now, now))

    def set_key(self, desktop_id, key):
        self._x("UPDATE desktop SET key_hash=?, key_created=? WHERE id=?", (sha256(key), time.time(), desktop_id))

    def mark_baseline(self, desktop_id):
        self._x("UPDATE desktop SET baseline_at=? WHERE id=?", (time.time(), desktop_id))

    def remove_desktop(self, desktop_id):
        self._x("DELETE FROM desktop WHERE id=?", (desktop_id,))

    def desktop_for_key(self, key):
        rows = self._x("SELECT id FROM desktop WHERE key_hash=?", (sha256(key),))
        return rows[0]["id"] if rows else None

    # ---- computers (Proxmox VMs made by the node controller) ------------------
    def computers(self):
        return {r["id"]: dict(r) for r in self._x("SELECT * FROM computer ORDER BY created")}

    def computer(self, computer_id):
        rows = self._x("SELECT * FROM computer WHERE id=?", (computer_id,))
        return dict(rows[0]) if rows else None

    def add_computer(self, computer_id, type_id, label="", owner_key=None):
        if self.computer(computer_id) is None:
            self._x("INSERT INTO computer(id, type, label, created, owner_key) VALUES(?,?,?,?,?)",
                    (computer_id, type_id, label or "", time.time(), owner_key))

    @staticmethod
    def new_guest_token():
        """A token for the guest agent of one computer. It travels to the VM in its SMBIOS serial number."""
        return "pg_" + secrets.token_urlsafe(32)

    def set_guest_token(self, computer_id, token):
        self._x("UPDATE computer SET guest_hash=? WHERE id=?", (sha256(token), computer_id))

    def computer_for_guest_token(self, token):
        if not token or not token.startswith("pg_"):
            return None
        rows = self._x("SELECT id FROM computer WHERE guest_hash=?", (sha256(token),))
        return rows[0]["id"] if rows else None

    def new_computer_key(self, computer_id):
        """Create the agent key of a computer. Only its hash is kept. The old key stops working at once."""
        key = "pal_" + secrets.token_urlsafe(32)
        self._x("UPDATE computer SET key_hash=?, key_created=? WHERE id=?", (sha256(key), time.time(), computer_id))
        return key

    def remove_computer(self, computer_id):
        self._x("DELETE FROM computer WHERE id=?", (computer_id,))

    def computer_for_key(self, key):
        rows = self._x("SELECT id FROM computer WHERE key_hash=?", (sha256(key),))
        return rows[0]["id"] if rows else None

    # ---- fleet keys (docs/PLAN-AGENT-API.md 2.2) ------------------------------
    def new_fleet_key(self, label):
        """Create a fleet key. Returns (id, key); only the hash of the key is kept."""
        key_id = secrets.token_hex(6)
        key = "palf_" + secrets.token_urlsafe(32)
        self._x("INSERT INTO fleet_key(id, label, key_hash, created) VALUES(?,?,?,?)", (key_id, label, sha256(key), time.time()))
        return key_id, key

    def fleet_keys(self):
        rows = self._x("SELECT id, label, created, last_used, revoked FROM fleet_key ORDER BY created")
        counts = {r["owner_key"]: r["n"] for r in self._x("SELECT owner_key, COUNT(*) AS n FROM computer GROUP BY owner_key")}
        return [dict(r, computers=counts.get(r["id"], 0)) for r in rows]

    def fleet_key_for(self, key):
        """The active key record for a presented key, or None. Marks it used (at most once a minute)."""
        if not key or not key.startswith("palf_"):
            return None
        rows = self._x("SELECT * FROM fleet_key WHERE key_hash=? AND revoked IS NULL", (sha256(key),))
        if not rows:
            return None
        row = dict(rows[0])
        now = time.time()
        if not row["last_used"] or now - row["last_used"] > 60:
            self._x("UPDATE fleet_key SET last_used=? WHERE id=?", (now, row["id"]))
        return row

    def fleet_key_active(self, key_id):
        """True while the key exists and is not revoked (checked again before each operation)."""
        return bool(self._x("SELECT 1 FROM fleet_key WHERE id=? AND revoked IS NULL", (key_id,)))

    def revoke_fleet_key(self, key_id):
        self._x("UPDATE fleet_key SET revoked=? WHERE id=? AND revoked IS NULL", (time.time(), key_id))

    # ---- exports and audit --------------------------------------------------
    def add_export(self, name, desktop_id, size, note=""):
        self._x("INSERT OR REPLACE INTO export(name, desktop_id, created, bytes, note) VALUES(?,?,?,?,?)", (name, desktop_id, time.time(), size, note))

    def exports(self):
        return [dict(r) for r in self._x("SELECT * FROM export ORDER BY created DESC")]

    def remove_export(self, name):
        self._x("DELETE FROM export WHERE name=?", (name,))

    # ---- settings ---------------------------------------------------------
    def setting(self, name, default=""):
        rows = self._x("SELECT value FROM setting WHERE name = ?", (name,))
        return rows[0]["value"] if rows else default

    def set_setting(self, name, value):
        if value == "":
            self._x("DELETE FROM setting WHERE name = ?", (name,))
        else:
            self._x("INSERT INTO setting (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                    (name, value))

    def audit(self, actor, action, target="", detail=""):
        self._x("INSERT INTO audit(ts, actor, action, target, detail) VALUES(?,?,?,?,?)", (time.time(), actor, action, target, str(detail)[:500]))

    def audit_tail(self, limit=50):
        return [dict(r) for r in self._x("SELECT * FROM audit ORDER BY ts DESC LIMIT ?", (limit,))]
