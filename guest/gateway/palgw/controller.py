"""Signed client for the node controller (docs/PLAN-COMPUTERS.md, section 2.1).

The controller runs on the Proxmox node and is the only part of the lab that can create or remove VMs.
The console never holds a Proxmox credential: it signs each request with a shared secret, and the
controller checks the signature, the time and the client address.
"""

import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import quote

import aiohttp

from . import nofollow


class ControllerError(Exception):
    """A request to the controller failed. The text is safe to show to the operator."""

    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def sign(secret, method, path_qs, body, now=None, nonce=None):
    """Return the headers that authenticate one request. The random nonce makes every signature unique,
    so the controller can refuse a replayed request without refusing two equal ones."""
    stamp = str(int(now if now is not None else time.time()))
    nonce = nonce or secrets.token_hex(16)
    digest = hashlib.sha256(body or b"").hexdigest()
    message = "\n".join([method.upper(), path_qs, stamp, nonce, digest]).encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return {"X-PAL-Time": stamp, "X-PAL-Nonce": nonce, "X-PAL-Signature": signature}


class Controller:
    def __init__(self, url, secret, session=None, pin=""):
        self.url = (url or "").rstrip("/")
        self.secret = secret or ""
        # https: the controller's certificate must have exactly this SHA-256 (no CA, no host name: a pin).
        self.ssl = aiohttp.Fingerprint(bytes.fromhex(pin)) if pin else None
        self._http = session
        self._own_http = session is None

    @property
    def enabled(self):
        """An https controller needs its pin; a plain http one is accepted only on the loopback (tests)."""
        if not (self.url and self.secret):
            return False
        if self.url.startswith("https://"):
            return self.ssl is not None
        return self.url.startswith(("http://127.0.0.1:", "http://localhost:"))

    @property
    def http(self):
        if self._http is None:
            self._http = nofollow.session(timeout=aiohttp.ClientTimeout(total=60))
        return self._http

    async def close(self):
        if self._own_http and self._http is not None:
            await self._http.close()

    async def request(self, method, path, payload=None, timeout=60):
        """Send one signed JSON request and return the decoded answer."""
        if not self.enabled:
            raise ControllerError("I computer su richiesta non sono attivi in questa installazione.", 404)
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        headers = sign(self.secret, method, path, body)
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            async with self.http.request(method, self.url + path, data=body or None, headers=headers, allow_redirects=False,
                                         ssl=self.ssl if self.ssl is not None else True,
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                raw = await resp.read()
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    data = {}
                if resp.status >= 400:
                    message = data.get("error") if isinstance(data, dict) else None
                    raise ControllerError(message or "Il controller del nodo ha risposto con errore %d." % resp.status, resp.status)
                return data
        except aiohttp.ClientError:
            raise ControllerError("Il controller del nodo non è raggiungibile.", 502) from None
        except TimeoutError:
            raise ControllerError("Il controller del nodo non ha risposto in tempo.", 504) from None

    # ---- API of plan section 2.1 ----------------------------------------------------------------
    async def catalog(self):
        return (await self.request("GET", "/v1/catalog")).get("types", [])

    async def quota(self):
        return await self.request("GET", "/v1/quota")

    async def computers(self):
        return (await self.request("GET", "/v1/computers")).get("computers", [])

    async def create(self, computer_id, type_id, guest=None):
        """guest: {"token", "url"} for the VM's SMBIOS (docs/PLAN-AGENT-API.md 2.4), or None."""
        body = {"id": computer_id, "type": type_id}
        if guest:
            body["guest"] = guest
        return (await self.request("POST", "/v1/computers", body))["job"]

    async def job(self, job_id):
        return await self.request("GET", "/v1/jobs/%s" % quote(job_id, safe=""))

    async def action(self, computer_id, action, body=None):
        """start and stop answer at once; reset answers with a job id (body may carry the new guest token)."""
        payload = {k: v for k, v in (body or {}).items() if v is not None}
        return await self.request("POST", "/v1/computers/%s/%s" % (computer_id, action), payload, timeout=300)

    async def destroy(self, computer_id):
        return (await self.request("DELETE", "/v1/computers/%s" % computer_id))["job"]

    async def vnc(self, computer_id):
        """Open a single-use screen session. Returns {"session", "password"}."""
        return await self.request("POST", "/v1/computers/%s/vnc" % computer_id, {})

    async def vnc_socket(self, computer_id, session_id):
        """Open the WebSocket that carries the screen of one session (RFB bytes, end to end with Proxmox)."""
        path = "/v1/computers/%s/vnc/%s" % (computer_id, quote(session_id, safe=""))
        url = self.url.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + path
        try:
            return await self.http.ws_connect(url, headers=sign(self.secret, "GET", path, b""), protocols=("binary",),
                                              ssl=self.ssl if self.ssl is not None else True,
                                              max_msg_size=64 * 1024 * 1024, heartbeat=None, autoping=True,
                                              timeout=aiohttp.ClientWSTimeout(ws_close=10))
        except (aiohttp.ClientError, TimeoutError):
            raise ControllerError("Lo schermo del computer non è raggiungibile.", 502) from None
