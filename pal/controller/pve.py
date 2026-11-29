"""Minimal Proxmox VE API2 client with TLS certificate pinning.

Uses only the Python standard library. The peer certificate's DER SHA-256
digest is verified right after the TLS handshake, before any HTTP bytes
(including the API token) are written to the socket.
"""

import hashlib
import hmac
import http.client
import json
import socket
import ssl
import time
from urllib.parse import quote, urlencode, urlsplit


class PveError(Exception):
    """Error returned by or while talking to the Proxmox API."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class PveTlsError(PveError):
    """TLS certificate pinning verification failed."""


class PveTaskError(PveError):
    """A Proxmox asynchronous task finished with a non-OK exit status or timed out."""


def normalize_fingerprint(fingerprint):
    """Normalize a hex SHA-256 fingerprint (colons and spaces allowed)."""
    if not isinstance(fingerprint, str):
        raise ValueError("Impronta TLS non valida.")
    cleaned = fingerprint.replace(":", "").replace(" ", "").strip().lower()
    if len(cleaned) != 64 or any(c not in "0123456789abcdef" for c in cleaned):
        raise ValueError("Impronta TLS SHA-256 non valida (attesi 64 caratteri esadecimali).")
    return cleaned


def make_pinned_ssl_context():
    """Create a TLS client context without CA verification (pinning replaces CA checks)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def verify_peer_cert(tls_sock, expected_sha256):
    """Verify peer DER certificate SHA-256 against the pinned fingerprint."""
    der = tls_sock.getpeercert(binary_form=True)
    if not der:
        raise PveTlsError("Certificato TLS del nodo Proxmox mancante.")
    actual = hashlib.sha256(der).hexdigest().lower()
    if not hmac.compare_digest(actual, expected_sha256):
        raise PveTlsError("Impronta TLS del nodo Proxmox non corrispondente.")


def open_pinned_tls_socket(host, port, expected_sha256, timeout=30):
    """Open a TCP+TLS socket to (host, port) and verify the pinned certificate."""
    ctx = make_pinned_ssl_context()
    raw = socket.create_connection((host, port), timeout=timeout)
    try:
        tls_sock = ctx.wrap_socket(raw, server_hostname=host)
    except Exception:
        raw.close()
        raise
    try:
        verify_peer_cert(tls_sock, expected_sha256)
    except Exception:
        tls_sock.close()
        raise
    return tls_sock


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that verifies the peer certificate pin before sending requests."""

    def __init__(self, host, port, expected_sha256, timeout=30):
        super().__init__(host, port=port, timeout=timeout, context=make_pinned_ssl_context())
        self._expected_sha256 = expected_sha256

    def connect(self):
        super().connect()
        try:
            verify_peer_cert(self.sock, self._expected_sha256)
        except Exception:
            self.close()
            raise


class PveClient:
    """Thread-safe Proxmox VE API2 JSON client using certificate-pinned HTTPS."""

    def __init__(self, url, token_id, token_secret, tls_sha256, timeout=30, poll_interval=0.5):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("L'URL API Proxmox deve usare HTTPS con un host valido.")
        if not token_id or not token_secret:
            raise ValueError("Credenziali token API Proxmox mancanti.")
        self.host = parsed.hostname
        self.port = parsed.port or 8006
        path = parsed.path.rstrip("/")
        self.base_path = path if path.endswith("/api2/json") else (path + "/api2/json")
        self.token_id = token_id
        self._token_secret = token_secret
        self.tls_sha256 = normalize_fingerprint(tls_sha256)
        self.timeout = float(timeout)
        self.poll_interval = float(poll_interval)

    def __repr__(self):
        return "<PveClient https://%s:%d%s token=%s>" % (self.host, self.port, self.base_path, self.token_id)

    def auth_header(self):
        """Build the Proxmox API token Authorization header value."""
        return "PVEAPIToken=%s=%s" % (self.token_id, self._token_secret)

    def open_tls_socket(self, timeout=None):
        """Open a pinned TLS socket to the Proxmox API endpoint (used by VNC relay)."""
        return open_pinned_tls_socket(self.host, self.port, self.tls_sha256, timeout=timeout or self.timeout)

    def _request(self, method, api_path, params=None, form=None):
        full_path = self.base_path + api_path
        if params:
            full_path = full_path + "?" + urlencode(params)
        headers = {
            "Authorization": self.auth_header(),
            "Accept": "application/json",
        }
        body = None
        if form is not None:
            encoded = {}
            for key, value in form.items():
                if value is not None:
                    encoded[key] = value
            body = urlencode(encoded).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        conn = PinnedHTTPSConnection(self.host, self.port, self.tls_sha256, timeout=self.timeout)
        try:
            conn.request(method, full_path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except PveError:
            raise
        except (OSError, http.client.HTTPException) as err:
            raise PveError("Errore di comunicazione con Proxmox: %s" % type(err).__name__) from None
        finally:
            conn.close()

        text = raw.decode("utf-8", errors="replace") if raw else ""
        data = None
        if text:
            try:
                data = json.loads(text)
            except ValueError:
                data = None

        if status >= 400:
            detail = ""
            if isinstance(data, dict):
                detail = str(data.get("message") or data.get("errors") or "").strip()
            msg = "Errore Proxmox (HTTP %d)%s" % (status, (": " + detail) if detail else ".")
            raise PveError(msg, status=status)

        if isinstance(data, dict) and "data" in data:
            return data["data"]
        return data

    def cluster_resources(self, resource_type="vm"):
        """GET /cluster/resources?type=vm."""
        result = self._request("GET", "/cluster/resources", params={"type": resource_type})
        return result if isinstance(result, list) else []

    def node_status(self, node):
        """GET /nodes/{node}/status."""
        result = self._request("GET", "/nodes/%s/status" % quote(node, safe=""))
        return result if isinstance(result, dict) else {}

    def get_vm_config(self, node, vmid):
        """GET /nodes/{node}/qemu/{vmid}/config."""
        result = self._request("GET", "/nodes/%s/qemu/%d/config" % (quote(node, safe=""), int(vmid)))
        return result if isinstance(result, dict) else {}

    def set_vm_config(self, node, vmid, **params):
        """PUT /nodes/{node}/qemu/{vmid}/config (synchronous update)."""
        return self._request("PUT", "/nodes/%s/qemu/%d/config" % (quote(node, safe=""), int(vmid)), form=params)

    def pending(self, node, vmid):
        """GET /nodes/{node}/qemu/{vmid}/pending: every option, with the value that waits for the next start."""
        result = self._request("GET", "/nodes/%s/qemu/%d/pending" % (quote(node, safe=""), int(vmid)))
        return result if isinstance(result, list) else []

    def resize_disk(self, node, vmid, disk, size_gb):
        """PUT /nodes/{node}/qemu/{vmid}/resize -> UPID. Proxmox only grows a disk."""
        return self._request(
            "PUT",
            "/nodes/%s/qemu/%d/resize" % (quote(node, safe=""), int(vmid)),
            form={"disk": disk, "size": "%dG" % int(size_gb)},
        )

    def clone_vm(self, node, template_vmid, newid, name, pool, storage, description, full=1):
        """POST /nodes/{node}/qemu/{tmpl}/clone -> UPID."""
        form = {
            "newid": int(newid),
            "name": name,
            "full": int(full),
            "pool": pool,
            "storage": storage,
            "description": description,
        }
        return self._request("POST", "/nodes/%s/qemu/%d/clone" % (quote(node, safe=""), int(template_vmid)), form=form)

    def get_task_status(self, node, upid):
        """GET /nodes/{node}/tasks/{upid}/status."""
        result = self._request(
            "GET",
            "/nodes/%s/tasks/%s/status" % (quote(node, safe=""), quote(str(upid), safe="")),
        )
        return result if isinstance(result, dict) else {}

    def wait_task(self, node, upid, timeout=300.0):
        """Poll a Proxmox task until stopped; raise PveTaskError on failure or timeout."""
        if not upid:
            return {"status": "stopped", "exitstatus": "OK"}
        deadline = time.monotonic() + float(timeout)
        while True:
            info = self.get_task_status(node, upid)
            if info.get("status") == "stopped":
                exitstatus = info.get("exitstatus")
                if exitstatus == "OK":
                    return info
                raise PveTaskError("Operazione Proxmox fallita: %s" % (exitstatus or "esito sconosciuto"))
            if time.monotonic() >= deadline:
                raise PveTaskError("Tempo scaduto in attesa del completamento dell'operazione Proxmox.")
            time.sleep(self.poll_interval)

    def start_vm(self, node, vmid):
        """POST /nodes/{node}/qemu/{vmid}/status/start -> UPID."""
        return self._request("POST", "/nodes/%s/qemu/%d/status/start" % (quote(node, safe=""), int(vmid)), form={})

    def stop_vm(self, node, vmid):
        """POST /nodes/{node}/qemu/{vmid}/status/stop -> UPID."""
        return self._request("POST", "/nodes/%s/qemu/%d/status/stop" % (quote(node, safe=""), int(vmid)), form={})

    def vm_status(self, node, vmid):
        """GET /nodes/{node}/qemu/{vmid}/status/current."""
        result = self._request("GET", "/nodes/%s/qemu/%d/status/current" % (quote(node, safe=""), int(vmid)))
        return result if isinstance(result, dict) else {}

    def delete_vm(self, node, vmid):
        """DELETE /nodes/{node}/qemu/{vmid}?purge=1&destroy-unreferenced-disks=0 -> UPID."""
        return self._request(
            "DELETE",
            "/nodes/%s/qemu/%d" % (quote(node, safe=""), int(vmid)),
            params={"purge": "1", "destroy-unreferenced-disks": "0"},
        )

    def vncproxy(self, node, vmid):
        """POST /nodes/{node}/qemu/{vmid}/vncproxy -> dict with port, ticket, password."""
        result = self._request(
            "POST",
            "/nodes/%s/qemu/%d/vncproxy" % (quote(node, safe=""), int(vmid)),
            form={"websocket": 1, "generate-password": 1},
        )
        return result if isinstance(result, dict) else {}
