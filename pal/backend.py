"""Command runner and Proxmox VE operations.

Every action on the node goes through a Runner. The live runner starts real
processes. The simulator is selected only by an explicit option and is never a
fallback.
"""

import json
import os
import re
import subprocess
import urllib.error
import urllib.request

from .errors import ProvisionFailed, Unsupported

SUPPORTED_MAJOR = (8, 9)
MIN_VERSION = (8, 1)


class Result:
    def __init__(self, rc, out="", err=""):
        self.rc = rc
        self.out = out
        self.err = err

    @property
    def ok(self):
        return self.rc == 0


class LiveRunner:
    simulated = False
    interfaces_path = "/etc/network/interfaces"
    sbin_dir = "/usr/local/sbin"
    systemd_dir = "/etc/systemd/system"
    controller_etc_dir = "/etc/pal-controller"
    # Outside the launcher's install root /opt/proxmox-agent-lab, which only root may enter (mode 700): the controller
    # runs as pal-ctl and could not reach its code there (first real node: systemd status 200/CHDIR).
    controller_opt_dir = "/usr/local/lib/proxmox-agent-lab/controller"
    legacy_controller_opt_dirs = ("/opt/proxmox-agent-lab/controller",)
    pve_cert_path = "/etc/pve/local/pve-ssl.pem"

    @staticmethod
    def node_path(path):
        """A path on the node, as this runner reaches it. On a real node: the path itself. (Release 0.1.11 put this
        on Pve instead, so every real install stopped at the image step; found by the first run on a real node.)"""
        return path

    def run(self, argv, input_text=None, timeout=120):
        env = dict(os.environ, LC_ALL="C", LANG="C")
        try:
            res = subprocess.run(argv, input=input_text, capture_output=True, text=True, timeout=timeout, env=env)
            return Result(res.returncode, res.stdout, res.stderr)
        except FileNotFoundError:
            return Result(127, "", "%s: comando non trovato" % argv[0])
        except subprocess.TimeoutExpired:
            return Result(124, "", "%s: tempo scaduto dopo %ss" % (argv[0], timeout))

    def http(self, method, url, headers=None, body=None, timeout=10, pin=None):
        """One HTTP request. With pin, an https server must present exactly that certificate (SHA-256)."""
        if pin:
            return _pinned_https(method, url, headers, body, timeout, pin)
        req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode("utf-8", "replace")
        except Exception as err:  # noqa: BLE001 - any transport failure means "not ready"
            return 0, str(err)


def _pinned_https(method, url, headers, body, timeout, pin):
    import hashlib
    import http.client
    import ssl
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if parts.scheme != "https":
        return 0, "a pinned request needs https"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # checked against the pin instead
    conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout, context=context)
    try:
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)
        if not der or hashlib.sha256(der).hexdigest() != pin:
            return 0, "certificate does not match the pin"
        conn.request(method, parts.path + ("?" + parts.query if parts.query else ""), body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", "replace")
    except Exception as err:  # noqa: BLE001 - any transport failure means "not ready"
        return 0, str(err)
    finally:
        conn.close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _json(result, what):
    if not result.ok:
        raise ProvisionFailed("Lettura fallita (%s): %s" % (what, (result.err or result.out).strip()[:300]))
    try:
        return json.loads(result.out)
    except ValueError:
        raise ProvisionFailed("Risposta non JSON da %s" % what)


class Pve:
    """Read and write operations on one Proxmox VE node."""

    def __init__(self, runner):
        self.r = runner

    # ---- read only -------------------------------------------------------
    def version(self):
        res = self.r.run(["pveversion"])
        if not res.ok:
            raise Unsupported("Questo host non sembra un nodo Proxmox VE (pveversion non disponibile).")
        match = re.search(r"pve-manager/(\d+)\.(\d+)", res.out)
        if not match:
            raise Unsupported("Versione Proxmox VE non riconosciuta: %s" % res.out.strip()[:80])
        ver = (int(match.group(1)), int(match.group(2)))
        if ver[0] not in SUPPORTED_MAJOR or ver < MIN_VERSION:
            raise Unsupported("Proxmox VE %d.%d non è supportato. Versioni supportate: 8.1+ e 9.x." % ver)
        return ver, res.out.strip()

    def hostname(self):
        return self.r.run(["hostname"]).out.strip()

    def pvesh(self, path, *args):
        return _json(self.r.run(["pvesh", "get", path, "--output-format", "json", *args]), path)

    def cluster(self):
        name, nodes = "", []
        for item in self.pvesh("/cluster/status"):
            if item.get("type") == "cluster":
                name = item.get("name", "")
            elif item.get("type") == "node":
                nodes.append(item.get("name"))
        return name, nodes

    def node_status(self, node):
        return self.pvesh("/nodes/%s/status" % node)

    def storages(self, node):
        return self.pvesh("/nodes/%s/storage" % node)

    def networks(self, node):
        return self.pvesh("/nodes/%s/network" % node)

    def guests(self):
        return self.pvesh("/cluster/resources", "--type", "vm")

    def vm_config(self, node, vmid):
        res = self.r.run(["pvesh", "get", "/nodes/%s/qemu/%d/config" % (node, vmid), "--output-format", "json"])
        if not res.ok:
            return None
        try:
            return json.loads(res.out)
        except ValueError:
            return None

    def vm_status(self, node, vmid):
        res = self.r.run(["pvesh", "get", "/nodes/%s/qemu/%d/status/current" % (node, vmid), "--output-format", "json"])
        if not res.ok:
            return None
        try:
            return json.loads(res.out).get("status")
        except ValueError:
            return None

    def default_route_devices(self):
        res = self.r.run(["ip", "-j", "route", "show", "default"])
        try:
            return sorted({r.get("dev") for r in json.loads(res.out or "[]") if r.get("dev")})
        except ValueError:
            return []

    def answers_ping(self, ip):
        return self.r.run(["ping", "-c", "1", "-W", "1", ip], timeout=5).ok

    def storage_path(self, volid):
        res = self.r.run(["pvesm", "path", volid])
        if not res.ok:
            raise ProvisionFailed("pvesm path %s: %s" % (volid, res.err.strip()[:200]))
        return res.out.strip()

    # ---- writes ----------------------------------------------------------
    def qm(self, *args, timeout=600):
        res = self.r.run(["qm", *[str(a) for a in args]], timeout=timeout)
        if not res.ok:
            raise ProvisionFailed("qm %s: %s" % (" ".join(str(a) for a in args[:2]), (res.err or res.out).strip()[:400]))
        return res
