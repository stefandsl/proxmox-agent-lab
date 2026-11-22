"""Single-use VNC session store and end-to-end WebSocket byte relay to Proxmox.

The controller never parses WebSocket frames: after forwarding the upgrade
request and returning Proxmox's 101 Switching Protocols response unchanged,
raw bytes are copied bidirectionally until either side closes.
"""

import contextlib
import secrets
import socket
import threading
import time
from urllib.parse import quote

from .pve import PveError

_MAX_HEADER_BYTES = 32768
_COPY_CHUNK = 16384
_SOCKET_POLL_TIMEOUT = 0.25


class VncSessionStore:
    """In-memory store of single-use, short-lived VNC proxy sessions."""

    def __init__(self, ttl=30.0, clock=time.monotonic):
        self.ttl = float(ttl)
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions = {}

    def _prune_locked(self, now):
        expired = [sid for sid, item in self._sessions.items() if now >= item["expires_at"]]
        for sid in expired:
            del self._sessions[sid]

    def create(self, computer_id, vmid, port, ticket):
        """Store a single-use session and return its opaque session identifier."""
        now = float(self._clock())
        session_id = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_locked(now)
            self._sessions[session_id] = {
                "computer_id": computer_id,
                "vmid": int(vmid),
                "port": str(port),
                "ticket": str(ticket),
                "expires_at": now + self.ttl,
            }
        return session_id

    def consume(self, computer_id, session_id):
        """Atomically fetch and remove a valid session for computer_id, or return None."""
        now = float(self._clock())
        with self._lock:
            self._prune_locked(now)
            entry = self._sessions.get(session_id)
            if entry is None or entry["computer_id"] != computer_id:
                return None
            del self._sessions[session_id]
            if now >= entry["expires_at"]:
                return None
            return entry


def _clean_header_value(value):
    """Reject CR/LF in forwarded headers to prevent header injection."""
    if value is None:
        return None
    text = str(value).strip()
    if "\r" in text or "\n" in text:
        raise ValueError("Intestazione WebSocket non valida.")
    return text


def _read_http_head(sock):
    """Read raw HTTP response headers until CRLFCRLF; return (head_bytes, leftover_bytes)."""
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise PveError("Connessione chiusa da Proxmox durante l'handshake WebSocket.")
        buf.extend(chunk)
        if len(buf) > _MAX_HEADER_BYTES:
            raise PveError("Risposta handshake WebSocket da Proxmox troppo grande.")
    head, leftover = bytes(buf).split(b"\r\n\r\n", 1)
    return head, leftover


def _parse_status_code(head_bytes):
    """Extract numeric HTTP status code from the response status line."""
    first_line = head_bytes.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
    parts = first_line.split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/"):
        return 0
    try:
        return int(parts[1])
    except ValueError:
        return 0


def _pump(src, dst, stop_event):
    """Copy raw bytes from src to dst until EOF, error, or stop_event."""
    try:
        while not stop_event.is_set():
            try:
                data = src.recv(_COPY_CHUNK)
            except TimeoutError:
                continue
            except OSError:
                break
            if not data:
                break
            try:
                dst.sendall(data)
            except OSError:
                break
    finally:
        stop_event.set()
        with contextlib.suppress(OSError):
            dst.shutdown(socket.SHUT_WR)


def relay_websocket(client_sock, client_headers, pve, node, session):
    """Upgrade to Proxmox vncwebsocket, forward 101 unchanged, and relay bytes both ways.

    Returns (True, "") on completed relay (101 was already sent on client_sock),
    or (False, italian_error_message) if upstream setup failed before sending
    anything to client_sock.
    """
    try:
        ws_key = _clean_header_value(client_headers.get("Sec-WebSocket-Key"))
        ws_version = _clean_header_value(client_headers.get("Sec-WebSocket-Version") or "13")
        ws_proto = _clean_header_value(client_headers.get("Sec-WebSocket-Protocol"))
    except ValueError as err:
        return False, str(err)

    if not ws_key:
        return False, "Intestazione Sec-WebSocket-Key mancante."

    qs = "port=%s&vncticket=%s" % (
        quote(str(session["port"]), safe=""),
        quote(str(session["ticket"]), safe=""),
    )
    path = "%s/nodes/%s/qemu/%d/vncwebsocket?%s" % (
        pve.base_path,
        quote(node, safe=""),
        int(session["vmid"]),
        qs,
    )
    lines = [
        "GET %s HTTP/1.1" % path,
        "Host: %s:%d" % (pve.host, pve.port),
        "Authorization: %s" % pve.auth_header(),
        "Upgrade: websocket",
        "Connection: Upgrade",
        "Sec-WebSocket-Key: %s" % ws_key,
        "Sec-WebSocket-Version: %s" % ws_version,
    ]
    if ws_proto:
        lines.append("Sec-WebSocket-Protocol: %s" % ws_proto)
    req_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

    try:
        upstream = pve.open_tls_socket(timeout=15.0)
    except (PveError, OSError):
        return False, "Impossibile collegarsi al server Proxmox per la sessione VNC."

    upgraded = False
    try:
        upstream.sendall(req_bytes)
        head, leftover = _read_http_head(upstream)
        if _parse_status_code(head) != 101:
            return False, "Proxmox ha rifiutato l'apertura del canale WebSocket VNC."

        upgraded = True
        client_sock.sendall(head + b"\r\n\r\n")
        if leftover:
            client_sock.sendall(leftover)

        client_sock.settimeout(_SOCKET_POLL_TIMEOUT)
        upstream.settimeout(_SOCKET_POLL_TIMEOUT)
        stop_event = threading.Event()
        back = threading.Thread(
            target=_pump,
            args=(upstream, client_sock, stop_event),
            name="vnc-relay-back",
            daemon=True,
        )
        back.start()
        try:
            _pump(client_sock, upstream, stop_event)
        finally:
            stop_event.set()
            back.join(timeout=2.0)
        return True, ""
    except (PveError, OSError):
        if upgraded:
            return True, ""
        return False, "Errore durante l'apertura del canale WebSocket VNC."
    finally:
        with contextlib.suppress(OSError):
            upstream.close()
