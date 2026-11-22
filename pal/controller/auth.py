"""Request authentication and replay protection for the node controller.

Every request except GET /v1/health must come from the configured app VM IP
and carry a valid HMAC-SHA256 signature within the allowed clock skew window,
with replay rejection over the replay cache window.

Each request carries a random nonce (X-PAL-Nonce, 32 hex digits) inside the signed text. Without it, two equal
requests in the same second would have the same signature and the second one would be refused as a replay.
"""

import hashlib
import hmac
import ipaddress
import re
import threading
import time

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_INT_RE = re.compile(r"^\d{1,15}$")
_NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
_MAX_CACHE_ENTRIES = 100000


def sign_request(secret, method, path_with_query, timestamp, body=b"", nonce=""):
    """Compute hex HMAC-SHA256 for a controller request per plan 2.1."""
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if isinstance(body, str):
        body_bytes = body.encode("utf-8")
    else:
        body_bytes = bytes(body)
    body_hash = hashlib.sha256(body_bytes).hexdigest()
    payload = "%s\n%s\n%s\n%s\n%s" % (method.upper(), path_with_query, str(timestamp), nonce, body_hash)
    return hmac.new(secret_bytes, payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _get_header(headers, name):
    """Case-insensitive header lookup supporting both HTTPMessage and dict."""
    if headers is None:
        return None
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return val
    target = name.lower()
    if hasattr(headers, "items"):
        for key, value in headers.items():
            if key.lower() == target:
                return value
    return None


def _ip_matches(actual, expected):
    """Compare two IP address strings safely via ipaddress normalization."""
    if not actual or not expected:
        return False
    try:
        return ipaddress.ip_address(actual) == ipaddress.ip_address(expected)
    except ValueError:
        return False


class RequestAuthenticator:
    """Verifies client IP, timestamp freshness, HMAC signature, and replay cache."""

    def __init__(self, secret, app_vm_ip, time_window=60, replay_window=120, clock=time.time):
        secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
        if not secret_bytes:
            raise ValueError("Signing secret must not be empty")
        # Validate IP string upfront so misconfiguration fails fast.
        ipaddress.ip_address(app_vm_ip)
        self._secret = secret_bytes
        self.app_vm_ip = app_vm_ip
        self.time_window = int(time_window)
        self.replay_window = int(replay_window)
        self._clock = clock
        self._lock = threading.Lock()
        self._seen = {}

    def verify(self, client_ip, method, path_with_query, headers, body=b""):
        """Return True iff the request is from app_vm_ip and properly signed and fresh."""
        if not _ip_matches(client_ip, self.app_vm_ip):
            return False

        raw_time = _get_header(headers, "X-PAL-Time")
        raw_sig = _get_header(headers, "X-PAL-Signature")
        raw_nonce = _get_header(headers, "X-PAL-Nonce")
        if not isinstance(raw_time, str) or not isinstance(raw_sig, str) or not isinstance(raw_nonce, str):
            return False
        nonce = raw_nonce.strip()
        if not _NONCE_RE.match(nonce):
            return False

        time_str = raw_time.strip()
        sig_str = raw_sig.strip()
        if not _INT_RE.match(time_str) or not _HEX64_RE.match(sig_str):
            return False

        now = float(self._clock())
        ts = int(time_str)
        if abs(now - ts) > self.time_window:
            return False

        expected = sign_request(self._secret, method, path_with_query, time_str, body, nonce)
        sig_lower = sig_str.lower()
        if not hmac.compare_digest(expected, sig_lower):
            return False

        return self._record_non_replay(nonce, now)

    def _record_non_replay(self, sig_lower, now):
        """Record the nonce of a valid request in the replay cache; return False if already seen."""
        cutoff = now - self.replay_window
        with self._lock:
            expired = [k for k, seen_at in self._seen.items() if seen_at <= cutoff]
            for k in expired:
                del self._seen[k]
            if sig_lower in self._seen:
                return False
            if len(self._seen) >= _MAX_CACHE_ENTRIES:
                # Drop oldest entry to keep memory bounded under heavy traffic.
                oldest = min(self._seen, key=self._seen.get)
                del self._seen[oldest]
            self._seen[sig_lower] = now
            return True
