"""HTTP server, lifecycle operations, quota, ownership rules, and config loader.

Exposes the /v1 JSON + WebSocket API of plan 2.1 on a ThreadingHTTPServer
using only the Python standard library.
"""

import base64
import http.server
import ipaddress
import json
import os
import re
import secrets
import ssl
import stat
import threading
import time

from .auth import RequestAuthenticator
from .pve import PveClient, PveError, normalize_fingerprint
from .relay import VncSessionStore, relay_websocket

COMPUTER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
DEPLOYMENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,40}$")
NET_KEY_RE = re.compile(r"^net\d+$")
JOB_PATH_RE = re.compile(r"^/v1/jobs/([a-f0-9]{16,64})$")
COMP_ACTION_RE = re.compile(r"^/v1/computers/([^/]+)/(start|stop|reset|vnc|resize)$")
COMP_VNC_WS_RE = re.compile(r"^/v1/computers/([^/]+)/vnc/([A-Za-z0-9_-]{16,128})$")
COMP_ITEM_RE = re.compile(r"^/v1/computers/([^/]+)$")

ALLOWED_OS = frozenset({"linux", "windows", "android", "macos"})
COMPUTER_TAG = "pal-computer"
MAX_BODY_BYTES = 1024 * 1024
JOB_RETENTION_SECONDS = 1800.0
# Resize while the computer runs (measured on Proxmox VE 9.3 with an Ubuntu 24.04 guest): Proxmox changes the number
# of virtual CPUs ("vcpus") up to the "cores" the VM was started with, and adds or removes memory, only when the VM
# was started with these hotplug classes and with NUMA. A Linux guest follows; other systems get the plain values and
# a change waits for the next start.
LIVE_HOTPLUG = ("network", "disk", "usb", "cpu", "memory")
DEFAULT_HOTPLUG = ("network", "disk", "usb")
MEMORY_STEP_MB = 1024
DISK_KEY_RE = re.compile(r"^(scsi|virtio|sata|ide)\d+$")

CREATE_STAGES = [
    "Verifica capacità",
    "Clonazione template",
    "Verifica rete",
    "Avvio VM",
]
DESTROY_STAGES = [
    "Arresto VM",
    "Eliminazione VM",
]
RESET_STAGES = [
    "Verifica computer",
    "Rimozione VM esistente",
    "Clonazione template",
    "Verifica rete",
    "Avvio VM",
]


class ConfigError(Exception):
    """Invalid or insecure controller configuration."""


class ControllerError(Exception):
    """Operational error with an Italian message safe to show to the operator."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _check_private_file(path, label):
    """Ensure path is a regular file and, on POSIX, not accessible by others."""
    try:
        info = os.stat(path)
    except OSError as err:
        raise ConfigError("Impossibile leggere %s (%s): %s" % (label, path, err.strerror or err)) from None
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError("%s non è un file regolare: %s" % (label, path))
    if os.name == "posix" and (info.st_mode & 0o007):
        raise ConfigError(
            "Permessi non sicuri per %s (%s): il file è accessibile ad altri utenti." % (label, path)
        )


def _read_secret_file(path, label):
    _check_private_file(path, label)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            secret = fh.read().strip()
    except OSError as err:
        raise ConfigError("Impossibile leggere %s: %s" % (label, err.strerror or err)) from None
    if not secret:
        raise ConfigError("%s è vuoto." % label)
    return secret


def _require_nonempty_str(mapping, key, parent="config"):
    if key not in mapping:
        raise ConfigError("Chiave obbligatoria mancante in %s: %s" % (parent, key))
    val = mapping[key]
    if not isinstance(val, str) or not val.strip():
        raise ConfigError("Valore non valido per %s.%s: attesa stringa non vuota." % (parent, key))
    return val.strip()


def _require_quota_value(quota_raw, short_key, max_key):
    if short_key in quota_raw:
        val = quota_raw[short_key]
    elif max_key in quota_raw:
        val = quota_raw[max_key]
    else:
        raise ConfigError("Chiave obbligatoria mancante in config.quota: %s" % short_key)
    if not _is_int(val) or val < 0:
        raise ConfigError("Valore non valido per config.quota.%s." % short_key)
    return val


def load_config(path):
    """Load, validate, and permission-check the controller config.json and secret files."""
    _check_private_file(path, "file di configurazione")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as err:
        raise ConfigError("Configurazione JSON non valida: %s" % err) from None

    if not isinstance(raw, dict):
        raise ConfigError("La configurazione deve essere un oggetto JSON.")

    required_top = (
        "deployment", "deployment_id", "node", "pool", "bridge", "storage",
        "vmid_range", "quota", "reserve_memory_mb", "types", "listen",
        "app_vm_ip", "api", "secret_file", "version",
    )
    for key in required_top:
        if key not in raw:
            raise ConfigError("Chiave obbligatoria mancante nella configurazione: %s" % key)

    deployment = _require_nonempty_str(raw, "deployment")
    if not DEPLOYMENT_RE.match(deployment):
        raise ConfigError("Nome deployment non valido: %s" % deployment)
    deployment_id = _require_nonempty_str(raw, "deployment_id")
    node = _require_nonempty_str(raw, "node")
    pool = _require_nonempty_str(raw, "pool")
    bridge = _require_nonempty_str(raw, "bridge")
    storage = _require_nonempty_str(raw, "storage")
    app_vm_ip = _require_nonempty_str(raw, "app_vm_ip")
    try:
        ipaddress.ip_address(app_vm_ip)
    except ValueError:
        raise ConfigError("Indirizzo IP app_vm_ip non valido: %s" % app_vm_ip) from None
    secret_file = _require_nonempty_str(raw, "secret_file")
    version = _require_nonempty_str(raw, "version")

    vmid_range = raw["vmid_range"]
    if (
        not isinstance(vmid_range, list)
        or len(vmid_range) != 2
        or not _is_int(vmid_range[0])
        or not _is_int(vmid_range[1])
        or vmid_range[0] < 1
        or vmid_range[0] > vmid_range[1]
    ):
        raise ConfigError("vmid_range deve essere [min, max] con interi positivi e min <= max.")

    reserve_memory_mb = raw["reserve_memory_mb"]
    if not _is_int(reserve_memory_mb) or reserve_memory_mb < 0:
        raise ConfigError("reserve_memory_mb deve essere un intero >= 0.")

    quota_raw = raw["quota"]
    if not isinstance(quota_raw, dict):
        raise ConfigError("quota deve essere un oggetto JSON.")
    quota = {
        "computers": _require_quota_value(quota_raw, "computers", "max_computers"),
        "cores": _require_quota_value(quota_raw, "cores", "max_cores"),
        "memory_mb": _require_quota_value(quota_raw, "memory_mb", "max_memory_mb"),
        "disk_gb": _require_quota_value(quota_raw, "disk_gb", "max_disk_gb"),
    }

    listen_raw = raw["listen"]
    if not isinstance(listen_raw, dict):
        raise ConfigError("listen deve essere un oggetto JSON.")
    listen_host = _require_nonempty_str(listen_raw, "host", "listen")
    listen_port = listen_raw.get("port")
    if not _is_int(listen_port) or not (0 <= listen_port <= 65535):
        raise ConfigError("listen.port deve essere un intero compreso tra 0 e 65535.")

    api_raw = raw["api"]
    if not isinstance(api_raw, dict):
        raise ConfigError("api deve essere un oggetto JSON.")
    api_url = _require_nonempty_str(api_raw, "url", "api")
    if not api_url.startswith("https://"):
        raise ConfigError("api.url deve usare HTTPS.")
    token_id = _require_nonempty_str(api_raw, "token_id", "api")
    token_file = _require_nonempty_str(api_raw, "token_file", "api")
    tls_raw = _require_nonempty_str(api_raw, "tls_sha256", "api")
    try:
        tls_sha256 = normalize_fingerprint(tls_raw)
    except ValueError as err:
        raise ConfigError(str(err)) from None

    types_raw = raw["types"]
    if not isinstance(types_raw, list):
        raise ConfigError("types deve essere una lista JSON.")
    types = []
    seen_type_ids = set()
    for idx, item in enumerate(types_raw):
        if not isinstance(item, dict):
            raise ConfigError("types[%d] deve essere un oggetto JSON." % idx)
        tid = _require_nonempty_str(item, "id", "types[%d]" % idx)
        if not COMPUTER_ID_RE.match(tid):
            raise ConfigError("Identificativo tipo non valido: %s" % tid)
        if tid in seen_type_ids:
            raise ConfigError("Tipo duplicato nella configurazione: %s" % tid)
        seen_type_ids.add(tid)
        label = _require_nonempty_str(item, "label", "types[%d]" % idx)
        os_kind = _require_nonempty_str(item, "os", "types[%d]" % idx)
        if os_kind not in ALLOWED_OS:
            raise ConfigError("Sistema operativo non supportato per tipo %s: %s" % (tid, os_kind))
        for field in ("template_vmid", "cores", "memory_mb", "disk_gb"):
            val = item.get(field)
            if not _is_int(val) or val <= 0:
                raise ConfigError("Valore non valido per types[%d].%s." % (idx, field))
        types.append({
            "id": tid,
            "label": label,
            "os": os_kind,
            "template_vmid": item["template_vmid"],
            "cores": item["cores"],
            "memory_mb": item["memory_mb"],
            "disk_gb": item["disk_gb"],
        })

    secret = _read_secret_file(secret_file, "file segreto HMAC")
    token_secret = _read_secret_file(token_file, "file token Proxmox")

    return {
        "deployment": deployment,
        "deployment_id": deployment_id,
        "node": node,
        "pool": pool,
        "bridge": bridge,
        "storage": storage,
        "vmid_range": [vmid_range[0], vmid_range[1]],
        "quota": quota,
        "reserve_memory_mb": reserve_memory_mb,
        "types": types,
        "listen": {"host": listen_host, "port": listen_port},
        "app_vm_ip": app_vm_ip,
        "api": {
            "url": api_url,
            "token_id": token_id,
            "token_file": token_file,
            "tls_sha256": tls_sha256,
        },
        "secret_file": secret_file,
        "version": version,
        "network": _network_config(raw.get("network")),
        "tls": _tls_config(raw.get("tls"), listen_host),
        "_secret": secret,
        "_token_secret": token_secret,
    }


def _is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _tls_config(raw, listen_host):
    """{"cert", "key"}: the controller serves HTTPS. The key must be private like the secrets. Plain HTTP only on a
    loopback address: on the lab network the computer VMs could pose as the console (review round 2, round 1 #6)."""
    if raw is None:
        if not _is_loopback(listen_host):
            raise ConfigError("Blocco tls mancante: il controller ascolta su %s e senza TLS non parte." % listen_host)
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("cert"), str) or not isinstance(raw.get("key"), str):
        raise ConfigError("Blocco tls non valido: servono cert e key.")
    for path in (raw["cert"], raw["key"]):
        if not os.path.isfile(path):
            raise ConfigError("File TLS mancante: %s" % path)
    _check_private_file(raw["key"], "chiave TLS")
    return {"cert": raw["cert"], "key": raw["key"]}


def _network_config(raw):
    """Optional {"ip_range": [first, last], "gateway", "prefix", "dns": [...]} for addresses of the computers."""
    if raw is None:
        return None
    try:
        first, last = (ipaddress.ip_address(a) for a in raw["ip_range"])
        gateway = ipaddress.ip_address(raw["gateway"])
        prefix = int(raw["prefix"])
        dns = [str(ipaddress.ip_address(d)) for d in raw.get("dns", [])]
    except (KeyError, TypeError, ValueError):
        raise ConfigError("Blocco network non valido: servono ip_range, gateway, prefix e dns.") from None
    if first.version != 4 or int(first) > int(last) or not 8 <= prefix <= 30:
        raise ConfigError("Blocco network non valido: intervallo o prefisso fuori dai limiti.")
    return {"ip_range": [str(first), str(last)], "gateway": str(gateway), "prefix": prefix, "dns": dns}


def _parse_tags(raw):
    if not raw:
        return set()
    return {t.strip() for t in re.split(r"[;,]", str(raw)) if t.strip()}


def _parse_description(text):
    """Extract pal-* metadata lines from a Proxmox VM description."""
    meta = {}
    if not text:
        return meta
    for raw_line in str(text).splitlines():
        line = raw_line.strip()
        if line.startswith("pal-deployment-id "):
            meta["deployment_id"] = line[len("pal-deployment-id "):].strip()
        elif line.startswith("pal-computer "):
            meta["computer_id"] = line[len("pal-computer "):].strip()
        elif line.startswith("pal-type "):
            meta["type"] = line[len("pal-type "):].strip()
        elif line.startswith("pal-created "):
            meta["created"] = line[len("pal-created "):].strip()
        elif line.startswith("pal-ip "):
            meta["ip"] = line[len("pal-ip "):].strip()
    return meta


# ------------------------------------------------------------------ guest identity and addresses
GUEST_TOKEN_RE = re.compile(r"^pg_[A-Za-z0-9_-]{20,100}$")
GUEST_URL_RE = re.compile(r"^https://[A-Za-z0-9.\-]+(:[0-9]{1,5})?$")
GUEST_PIN_RE = re.compile(r"^[0-9a-f]{64}$")
SMBIOS_TEXT_FIELDS = ("manufacturer", "product", "version", "serial", "sku", "family")
# Proxmox limits the whole smbios1 value to 512 characters (qemu-server, smbios1 format, maxLength 512).
SMBIOS_MAX = 512
UUID_PLACEHOLDER = "uuid=00000000-0000-0000-0000-000000000000"


def check_guest(guest):
    """The guest record the console sends ({"token", "url"}), validated, or None."""
    if guest is None:
        return None
    if (not isinstance(guest, dict) or set(guest) != {"token", "url", "pin"}
            or not all(isinstance(guest[k], str) for k in ("token", "url", "pin"))
            or not GUEST_TOKEN_RE.match(guest["token"]) or not GUEST_URL_RE.match(guest["url"])
            or not GUEST_PIN_RE.match(guest["pin"])):
        raise ControllerError("Dati dell'agente ospite non validi.", 400)
    return guest


def smbios_with_guest(existing, guest):
    """smbios1 value with the guest token as serial and "pal-guest <url> <pin>" as family. Other fields, such as the UUID
    that Proxmox gave the clone, are kept. Text fields are written in base64 form (base64=1), as Proxmox requires
    for values that are not plain words."""
    fields = []
    encoded = False
    for part in str(existing or "").split(","):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        if key == "base64":
            encoded = value.strip() == "1"
            continue
        fields.append((key, value.strip()))
    out = []
    for key, value in fields:
        if key in ("serial", "family"):
            continue
        if key in SMBIOS_TEXT_FIELDS and not encoded:
            value = base64.b64encode(value.encode("utf-8")).decode("ascii")
        out.append("%s=%s" % (key, value))
    out.append("serial=%s" % base64.b64encode(guest["token"].encode("ascii")).decode("ascii"))
    family = "pal-guest %s %s" % (guest["url"], guest["pin"])
    out.append("family=%s" % base64.b64encode(family.encode("ascii")).decode("ascii"))
    out.append("base64=1")
    return ",".join(out)


def check_smbios_room(template_smbios, guest):
    """Refuse before cloning when the guest identity would not fit the template's smbios1 (review round 2, finding 7).
    The clone gets a new UUID of the same length; a template without one is counted with one."""
    value = str(template_smbios or "")
    if not any(part.strip().startswith("uuid=") for part in value.split(",")):
        value = (value + "," if value else "") + UUID_PLACEHOLDER
    size = len(smbios_with_guest(value, guest))
    if size > SMBIOS_MAX:
        raise ControllerError("Il template ha campi SMBIOS troppo lunghi: con l'identità dell'agente ospite il valore smbios1 "
                              "sarebbe di %d caratteri (massimo %d di Proxmox). Accorciare produttore, prodotto, versione o "
                              "SKU del template." % (size, SMBIOS_MAX))
    return size


def has_cloudinit_drive(cfg):
    return any(re.match(r"^(ide|sata|scsi)\d+$", key) and "cloudinit" in str(value) for key, value in cfg.items())


def _net_bridge(value):
    """Return the bridge name from a Proxmox netN config string, or None if missing/ambiguous."""
    parts = [p.strip() for p in str(value).split(",") if p.strip()]
    bridges = [p.split("=", 1)[1] for p in parts if p.startswith("bridge=")]
    if len(bridges) == 1 and bridges[0]:
        return bridges[0]
    return None


def _rewrite_net_bridge(value, bridge):
    """Set bridge=<bridge> on a Proxmox netN config string while preserving other options."""
    parts = [p.strip() for p in str(value).split(",") if p.strip()]
    out = []
    replaced = False
    for part in parts:
        if part.startswith("bridge="):
            if not replaced:
                out.append("bridge=" + bridge)
                replaced = True
        else:
            out.append(part)
    if not replaced:
        out.append("bridge=" + bridge)
    return ",".join(out)


def _hotplug_set(value):
    """The hotplug classes of a VM config value. Proxmox: no value or 1 is the default set, 0 is none."""
    text = str(value).strip() if value is not None else "1"
    if text == "1":
        return set(DEFAULT_HOTPLUG)
    if text == "0":
        return set()
    return {part.strip() for part in text.split(",") if part.strip()}


def _boot_disk(cfg):
    """The config key of the disk the VM starts from (never a CD drive), or None."""
    order = str(cfg.get("boot") or "")
    names = order.split("order=", 1)[1].split(";") if "order=" in order else []
    if cfg.get("bootdisk"):
        names.append(str(cfg["bootdisk"]))
    for name in names:
        name = name.strip()
        if DISK_KEY_RE.match(name) and name in cfg and "media=cdrom" not in str(cfg[name]):
            return name
    return None


def _node_cpus(node_status):
    info = node_status.get("cpuinfo") if isinstance(node_status, dict) else None
    cpus = info.get("cpus") if isinstance(info, dict) else None
    return int(cpus) if _is_int(cpus) and cpus > 0 else 0


def _extract_free_memory_mb(node_status):
    mem = node_status.get("memory") if isinstance(node_status, dict) else None
    if not isinstance(mem, dict):
        return 0
    if mem.get("free") is not None:
        free_bytes = int(mem["free"])
    elif mem.get("available") is not None:
        free_bytes = int(mem["available"])
    elif mem.get("total") is not None and mem.get("used") is not None:
        free_bytes = max(0, int(mem["total"]) - int(mem["used"]))
    else:
        free_bytes = 0
    return max(0, free_bytes // (1024 * 1024))


class Controller:
    """Core logic for VM lifecycle, ownership verification, quota, jobs, and VNC sessions."""

    def __init__(self, config, auth_clock=time.time, vnc_clock=time.monotonic, poll_interval=0.5, vnc_ttl=30.0):
        self.config = config
        self.deployment = config["deployment"]
        self.deployment_id = config["deployment_id"]
        self.node = config["node"]
        self.pool = config["pool"]
        self.bridge = config["bridge"]
        self.storage = config["storage"]
        self.vmid_min, self.vmid_max = config["vmid_range"]
        self.quota_limits = dict(config["quota"])
        self.reserve_memory_mb = int(config["reserve_memory_mb"])
        # Optional addresses for the computers (docs/PLAN-AGENT-API.md 2.5); None = templates bring their own network.
        self.network = config.get("network")
        self.ip_range = self.network["ip_range"] if self.network else None
        self.types = list(config["types"])
        self.types_by_id = {t["id"]: t for t in self.types}
        self.version = config["version"]
        self.deployment_tag = "pal-" + self.deployment

        api = config["api"]
        self.pve = PveClient(
            url=api["url"],
            token_id=api["token_id"],
            token_secret=config["_token_secret"],
            tls_sha256=api["tls_sha256"],
            poll_interval=poll_interval,
        )
        self.auth = RequestAuthenticator(
            secret=config["_secret"],
            app_vm_ip=config["app_vm_ip"],
            time_window=60,
            replay_window=120,
            clock=auth_clock,
        )
        self.vnc_sessions = VncSessionStore(ttl=vnc_ttl, clock=vnc_clock)

        self._create_lock = threading.Lock()
        self._locks_guard = threading.Lock()
        self._computer_locks = {}
        self._jobs_lock = threading.Lock()
        self._jobs = {}
        self._job_threads = []

    def _computer_lock(self, computer_id):
        with self._locks_guard:
            lock = self._computer_locks.get(computer_id)
            if lock is None:
                lock = threading.Lock()
                self._computer_locks[computer_id] = lock
            return lock

    def _vm_name(self, computer_id):
        return "pal-%s-%s" % (self.deployment, computer_id)

    def _vm_in_range(self, vmid):
        return self.vmid_min <= int(vmid) <= self.vmid_max

    def _build_description(self, computer_id, type_id, created, ip=None):
        lines = [
            "pal-deployment-id %s" % self.deployment_id,
            "pal-computer %s" % computer_id,
            "pal-type %s" % type_id,
            "pal-created %s" % created,
        ]
        if ip:
            lines.append("pal-ip %s" % ip)
        return "\n".join(lines)

    def _pick_ip(self, computers, preferred=None):
        """A free address of the configured range, or None when the templates bring their own network."""
        if not self.ip_range:
            return None
        first, last = (int(ipaddress.ip_address(a)) for a in self.ip_range)
        used = {c.get("ip") for c in computers if c.get("ip")}
        if preferred and preferred not in used and first <= int(ipaddress.ip_address(preferred)) <= last:
            return preferred
        for value in range(first, last + 1):
            address = str(ipaddress.ip_address(value))
            if address not in used:
                return address
        raise ControllerError("Nessun indirizzo libero nell'intervallo dei computer (%s - %s)." % tuple(self.ip_range))

    # -------------------------------------------------------------- ownership
    def _resource_owned_candidate(self, res):
        if not isinstance(res, dict) or "vmid" not in res:
            return False
        if res.get("type", "qemu") != "qemu":
            return False
        if int(res.get("template", 0) or 0):
            return False
        if res.get("node") and res.get("node") != self.node:
            return False
        if not self._vm_in_range(res["vmid"]):
            return False
        if res.get("pool") != self.pool:
            return False
        tags = _parse_tags(res.get("tags", ""))
        return self.deployment_tag in tags and COMPUTER_TAG in tags

    def _config_owned_id(self, cfg, expected_computer_id=None):
        if not isinstance(cfg, dict):
            return None
        if "tags" in cfg and cfg["tags"] is not None:
            tags = _parse_tags(cfg["tags"])
            if self.deployment_tag not in tags or COMPUTER_TAG not in tags:
                return None
        meta = _parse_description(cfg.get("description", ""))
        if meta.get("deployment_id") != self.deployment_id:
            return None
        cid = meta.get("computer_id")
        if not cid or not COMPUTER_ID_RE.match(cid):
            return None
        if expected_computer_id is not None and cid != expected_computer_id:
            return None
        return cid

    def verify_ownership(self, vmid, expected_computer_id=None):
        """Freshly verify every ownership criterion against Proxmox."""
        resources = self.pve.cluster_resources("vm")
        res = next((r for r in resources if "vmid" in r and int(r["vmid"]) == int(vmid)), None)
        if res is None or not self._resource_owned_candidate(res):
            return False, None, None
        try:
            cfg = self.pve.get_vm_config(self.node, int(vmid))
        except PveError:
            return False, None, None
        cid = self._config_owned_id(cfg, expected_computer_id=expected_computer_id)
        if cid is None:
            return False, None, None
        return True, res, cfg

    def _computer_from_pve(self, res, cfg, cid):
        meta = _parse_description(cfg.get("description", ""))
        type_id = meta.get("type", "")
        type_def = self.types_by_id.get(type_id, {})
        cores = int(res.get("maxcpu") or cfg.get("vcpus") or cfg.get("cores") or type_def.get("cores") or 0)
        maxmem = int(res.get("maxmem") or 0)
        memory_mb = (maxmem // (1024 * 1024)) if maxmem > 0 else int(cfg.get("memory") or type_def.get("memory_mb") or 0)
        maxdisk = int(res.get("maxdisk") or 0)
        disk_gb = (maxdisk // (1024 ** 3)) if maxdisk > 0 else int(type_def.get("disk_gb") or 0)
        return {
            "id": cid,
            "type": type_id,
            "vmid": int(res["vmid"]),
            "name": str(res.get("name") or cfg.get("name") or self._vm_name(cid)),
            "status": str(res.get("status") or "unknown"),
            "cores": cores,
            "memory_mb": memory_mb,
            "disk_gb": disk_gb,
            "created": meta.get("created", ""),
            "ip": meta.get("ip", ""),
        }

    def list_computers(self, resources=None):
        """Return all VMs belonging to this deployment under the strict ownership rule."""
        if resources is None:
            resources = self.pve.cluster_resources("vm")
        computers = []
        for res in resources:
            if not self._resource_owned_candidate(res):
                continue
            vmid = int(res["vmid"])
            try:
                cfg = self.pve.get_vm_config(self.node, vmid)
            except PveError as err:
                # A VM that may be ours and cannot be read: the list would be incomplete, and a create could then
                # take the name of a VM that already exists (review round 2, round 1 #1). Fail closed.
                raise ControllerError("Configurazione della VM %d non leggibile: elenco dei computer incompleto (%s)." % (vmid, err))
            cid = self._config_owned_id(cfg)
            if cid is None:
                continue
            computers.append(self._computer_from_pve(res, cfg, cid))
        computers.sort(key=lambda c: c["id"])
        return computers

    def find_computer(self, computer_id):
        """Return our owned computer with the given id, or None."""
        for comp in self.list_computers():
            if comp["id"] == computer_id:
                return comp
        return None

    # ------------------------------------------------------------------ views
    def health(self):
        return {"ok": True, "node": self.node, "version": self.version}

    def _template_availability(self, type_def, by_vmid):
        tmpl_id = int(type_def["template_vmid"])
        res = by_vmid.get(tmpl_id)
        if res is None:
            return False, "Template %d non trovato su Proxmox." % tmpl_id
        if res.get("node") and res.get("node") != self.node:
            return False, "Template %d non presente sul nodo '%s'." % (tmpl_id, self.node)
        if res.get("type", "qemu") != "qemu" or not int(res.get("template", 0) or 0):
            return False, "Il VMID %d esiste ma non è un template QEMU." % tmpl_id
        # Proxmox checks the bridges of the template at clone time (SDN.Use). The token may use only the lab bridge, on
        # purpose, so a template on any other bridge cannot be cloned (first real node: HTTP 403 on vmbr0).
        try:
            cfg = self.pve.get_vm_config(self.node, tmpl_id)
        except Exception as err:  # noqa: BLE001 - shown to the operator as the reason
            return False, "Configurazione del template %d non leggibile: %s" % (tmpl_id, err)
        wrong = sorted("%s su '%s'" % (k, _net_bridge(v)) for k, v in cfg.items()
                       if NET_KEY_RE.match(k) and _net_bridge(v) != self.bridge)
        if wrong:
            return False, ("Scheda di rete del template %d non sul bridge del lab (%s). Spostarla su '%s' "
                           "(qm set %d --net0 virtio,bridge=%s), poi riprovare." % (tmpl_id, ", ".join(wrong), self.bridge, tmpl_id, self.bridge))
        return True, ""

    def catalog(self):
        resources = self.pve.cluster_resources("vm")
        by_vmid = {int(r["vmid"]): r for r in resources if "vmid" in r}
        items = []
        for t in self.types:
            available, reason = self._template_availability(t, by_vmid)
            items.append({
                "id": t["id"],
                "label": t["label"],
                "os": t["os"],
                "cores": t["cores"],
                "memory_mb": t["memory_mb"],
                "disk_gb": t["disk_gb"],
                "template_vmid": t["template_vmid"],
                "available": available,
                "reason": reason,
            })
        return {"types": items}

    def quota(self, resources=None):
        computers = self.list_computers(resources=resources)
        status = self.pve.node_status(self.node)
        node_free_mb = _extract_free_memory_mb(status)
        return {
            "max_cores_per_computer": self._max_cores(status),
            "memory_step_mb": MEMORY_STEP_MB,
            "computers": {"used": len(computers), "max": self.quota_limits["computers"]},
            "cores": {"used": sum(c["cores"] for c in computers), "max": self.quota_limits["cores"]},
            "memory_mb": {"used": sum(c["memory_mb"] for c in computers), "max": self.quota_limits["memory_mb"]},
            "disk_gb": {"used": sum(c["disk_gb"] for c in computers), "max": self.quota_limits["disk_gb"]},
            "node_free_memory_mb": node_free_mb,
            "reserve_memory_mb": self.reserve_memory_mb,
        }

    # ------------------------------------------------------------ operations
    def _max_cores(self, node_status):
        """The most cores one computer can have: the quota, and never more than the CPUs of the node."""
        cpus = _node_cpus(node_status)
        limit = int(self.quota_limits["cores"])
        return max(1, min(limit, cpus) if cpus else limit)

    def _live_sizes(self, type_def, cfg, cores, memory_mb, top):
        """The config values for a size. A Linux computer gets the layout that Proxmox can change while it runs."""
        if type_def.get("os") != "linux":
            return {"cores": cores, "memory": memory_mb}
        hotplug = _hotplug_set(cfg.get("hotplug")) | {"cpu"}
        if memory_mb % MEMORY_STEP_MB == 0:
            hotplug.add("memory")
        ordered = [name for name in LIVE_HOTPLUG if name in hotplug] + sorted(hotplug - set(LIVE_HOTPLUG))
        return {
            "hotplug": ",".join(ordered),
            "numa": 1,
            "cores": max(top, cores),
            "vcpus": cores,
            "memory": memory_mb,
        }

    def resize(self, computer_id, cores=None, memory_mb=None, disk_gb=None):
        """Change CPU, memory and disk of a computer. Says for each one whether it is in effect now or waits for a restart."""
        if not isinstance(computer_id, str) or not COMPUTER_ID_RE.match(computer_id):
            raise ControllerError("Identificativo computer non valido.", 400)
        wanted = {}
        for key, val in (("cores", cores), ("memory_mb", memory_mb), ("disk_gb", disk_gb)):
            if val is None:
                continue
            if not _is_int(val) or val <= 0:
                raise ControllerError("Valore non valido per %s: serve un numero intero positivo." % key, 400)
            wanted[key] = val
        if not wanted:
            raise ControllerError("Nessuna dimensione indicata.", 400)
        # The quota is read and then used: no create or reset may run in between.
        if not self._create_lock.acquire(blocking=False):
            raise ControllerError("Una creazione o un reset è in corso: riprovare tra poco.", 409)
        try:
            with self._computer_lock(computer_id):
                return self._resize_locked(computer_id, wanted)
        finally:
            self._create_lock.release()

    def _resize_locked(self, computer_id, wanted):
        computers = self.list_computers()
        comp = next((c for c in computers if c["id"] == computer_id), None)
        if comp is None:
            raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
        vmid = comp["vmid"]
        ok, _, _ = self.verify_ownership(vmid, expected_computer_id=computer_id)
        if not ok:
            raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
        cfg = self.pve.get_vm_config(self.node, vmid)
        running = self.pve.vm_status(self.node, vmid).get("status") == "running"
        node_status = self.pve.node_status(self.node)
        top = self._max_cores(node_status)
        new = {key: wanted.get(key, comp[key]) for key in ("cores", "memory_mb", "disk_gb")}

        if "cores" in wanted and new["cores"] > top:
            raise ControllerError("Troppi core: il massimo per un computer su questo nodo è %d." % top, 400)
        if "memory_mb" in wanted and new["memory_mb"] % MEMORY_STEP_MB:
            raise ControllerError("La RAM si indica in GB interi (multipli di %d MB)." % MEMORY_STEP_MB, 400)
        if "disk_gb" in wanted and new["disk_gb"] < comp["disk_gb"]:
            raise ControllerError(
                "Il disco si può solo allargare (ora %d GB): ridurlo cancellerebbe dati." % comp["disk_gb"], 400
            )
        others = [c for c in computers if c["id"] != computer_id]
        for key, what, unit in (("cores", "CPU", "core"), ("memory_mb", "memoria RAM", "MB"), ("disk_gb", "disco", "GB")):
            if key in wanted and new[key] > comp[key]:
                free = self.quota_limits[key] - sum(c[key] for c in others)
                if new[key] > free:
                    raise ControllerError(
                        "Quota %s insufficiente: richiesti %d %s, disponibili per questo computer %d su %d."
                        % (what, new[key], unit, max(0, free), self.quota_limits[key]), 409
                    )
        grow_mb = new["memory_mb"] - comp["memory_mb"]
        if running and grow_mb > 0:
            usable = _extract_free_memory_mb(node_status) - self.reserve_memory_mb
            if grow_mb > usable:
                raise ControllerError(
                    "Memoria libera insufficiente sul nodo: servono altri %d MB, disponibili %d MB (riserva nodo %d MB)."
                    % (grow_mb, max(0, usable), self.reserve_memory_mb), 409
                )

        applied = {}
        if "disk_gb" in wanted:
            if new["disk_gb"] > comp["disk_gb"]:
                disk = _boot_disk(cfg)
                if disk is None:
                    raise ControllerError("Disco di avvio del computer non riconosciuto: nessuna modifica fatta.", 409)
                try:
                    upid = self.pve.resize_disk(self.node, vmid, disk, new["disk_gb"])
                    if isinstance(upid, str) and upid.startswith("UPID:"):
                        self.pve.wait_task(self.node, upid)
                except PveError as err:
                    raise ControllerError("Proxmox ha rifiutato il nuovo disco: %s" % err, 502) from None
                applied["disk_gb"] = "live"
            else:
                applied["disk_gb"] = "same"

        if "cores" in wanted or "memory_mb" in wanted:
            type_def = self.types_by_id.get(comp["type"], {})
            sizes = self._live_sizes(type_def, cfg, new["cores"], new["memory_mb"], top)
            live_layout = "vcpus" in sizes
            if not live_layout and cfg.get("vcpus") is not None:
                sizes["delete"] = "vcpus"
            if "cores" not in wanted and not live_layout:
                sizes.pop("cores")
            if "memory_mb" not in wanted:
                sizes.pop("memory")
            refused = None
            try:
                # Every value is sent, also one equal to the running value: Proxmox then drops an older waiting change.
                self.pve.set_vm_config(self.node, vmid, **sizes)
            except PveError as err:
                refused = err
            waiting = {}
            if running:
                waiting = {
                    str(item.get("key")): item for item in self.pve.pending(self.node, vmid)
                    if isinstance(item, dict) and ("pending" in item or item.get("delete"))
                }
            # Proxmox answers with an error when a change cannot go in while the VM runs, and keeps it for the next
            # start. That is a result to report. An error that left nothing waiting is a refusal.
            if refused is not None and not waiting:
                done = " Il disco è già stato allargato." if applied.get("disk_gb") == "live" else ""
                raise ControllerError("Proxmox ha rifiutato la modifica: %s.%s" % (refused, done), 502)
            if "cores" in wanted:
                held = "vcpus" in waiting if live_layout else ("cores" in waiting or "vcpus" in waiting)
                applied["cores"] = "restart" if held else ("same" if new["cores"] == comp["cores"] else "live")
            if "memory_mb" in wanted:
                applied["memory_mb"] = "restart" if "memory" in waiting else (
                    "same" if new["memory_mb"] == comp["memory_mb"] else "live")

        return {
            "ok": True, "id": computer_id, "vmid": vmid, "running": running,
            "was": {key: comp[key] for key in ("cores", "memory_mb", "disk_gb")},
            "cores": new["cores"], "memory_mb": new["memory_mb"], "disk_gb": new["disk_gb"],
            "applied": applied, "restart_needed": "restart" in applied.values(),
        }

    def _check_capacity(self, type_def, computers, node_free_mb):
        used_computers = len(computers)
        used_cores = sum(c["cores"] for c in computers)
        used_mem = sum(c["memory_mb"] for c in computers)
        used_disk = sum(c["disk_gb"] for c in computers)

        if used_computers + 1 > self.quota_limits["computers"]:
            raise ControllerError(
                "Quota raggiunta: limite massimo di %d computer (%d già in uso)."
                % (self.quota_limits["computers"], used_computers)
            )
        if used_cores + type_def["cores"] > self.quota_limits["cores"]:
            avail = max(0, self.quota_limits["cores"] - used_cores)
            raise ControllerError(
                "Quota CPU insufficiente: richiesti %d core, disponibili %d su %d."
                % (type_def["cores"], avail, self.quota_limits["cores"])
            )
        if used_mem + type_def["memory_mb"] > self.quota_limits["memory_mb"]:
            avail = max(0, self.quota_limits["memory_mb"] - used_mem)
            raise ControllerError(
                "Quota memoria RAM insufficiente: richiesti %d MB, disponibili %d su %d MB."
                % (type_def["memory_mb"], avail, self.quota_limits["memory_mb"])
            )
        if used_disk + type_def["disk_gb"] > self.quota_limits["disk_gb"]:
            avail = max(0, self.quota_limits["disk_gb"] - used_disk)
            raise ControllerError(
                "Quota disco insufficiente: richiesti %d GB, disponibili %d su %d GB."
                % (type_def["disk_gb"], avail, self.quota_limits["disk_gb"])
            )
        usable_node_mb = node_free_mb - self.reserve_memory_mb
        if usable_node_mb < type_def["memory_mb"]:
            raise ControllerError(
                "Memoria libera insufficiente sul nodo: richiesti %d MB, disponibili %d MB (riserva nodo %d MB)."
                % (type_def["memory_mb"], max(0, usable_node_mb), self.reserve_memory_mb)
            )

    def _pick_vmid(self, resources, preferred_vmid=None):
        used = {int(r["vmid"]) for r in resources if "vmid" in r}
        if preferred_vmid is not None and self._vm_in_range(preferred_vmid) and int(preferred_vmid) not in used:
            return int(preferred_vmid)
        for candidate in range(self.vmid_min, self.vmid_max + 1):
            if candidate not in used:
                return candidate
        raise ControllerError(
            "Nessun VMID libero nell'intervallo configurato (%d-%d)." % (self.vmid_min, self.vmid_max)
        )

    def _enforce_network_bridge(self, vmid, computer_id):
        cfg = self.pve.get_vm_config(self.node, vmid)
        updates = {}
        for key, value in cfg.items():
            if NET_KEY_RE.match(key) and _net_bridge(value) != self.bridge:
                updates[key] = _rewrite_net_bridge(value, self.bridge)
        if updates:
            self.pve.set_vm_config(self.node, vmid, **updates)

        cfg_after = self.pve.get_vm_config(self.node, vmid)
        bad = [
            key
            for key, value in cfg_after.items()
            if NET_KEY_RE.match(key) and _net_bridge(value) != self.bridge
        ]
        if bad:
            ok, _, _ = self.verify_ownership(vmid, expected_computer_id=computer_id)
            if ok:
                upid = self.pve.delete_vm(self.node, vmid)
                self.pve.wait_task(self.node, upid)
            raise ControllerError(
                "Configurazione di rete non sicura (%s non sul bridge '%s'): clone eliminato."
                % (", ".join(sorted(bad)), self.bridge)
            )

    def _safe_destroy(self, vmid, computer_id, on_delete_stage=None):
        ok, res, _ = self.verify_ownership(vmid, expected_computer_id=computer_id)
        if not ok:
            raise ControllerError(
                "Identità della VM %d non verificata: eliminazione annullata per sicurezza." % vmid
            )
        if res.get("status") == "running":
            upid = self.pve.stop_vm(self.node, vmid)
            self.pve.wait_task(self.node, upid)

        if on_delete_stage is not None:
            on_delete_stage()

        # Re-verify identity right before calling delete.
        ok2, _, _ = self.verify_ownership(vmid, expected_computer_id=computer_id)
        if not ok2:
            raise ControllerError(
                "Identità della VM %d modificata prima dell'eliminazione: operazione annullata." % vmid
            )
        upid = self.pve.delete_vm(self.node, vmid)
        self.pve.wait_task(self.node, upid)

    def _clone_configure_start(self, computer_id, type_def, preferred_vmid, stage_cb, stage_offset, guest=None, ip=None):
        if guest is not None:
            # Before the clone stage: a stage at or past the clone means a clone was really attempted (review round 3, #2).
            check_smbios_room(self.pve.get_vm_config(self.node, type_def["template_vmid"]).get("smbios1"), guest)
        stage_cb(stage_offset)
        resources = self.pve.cluster_resources("vm")
        vmid = self._pick_vmid(resources, preferred_vmid=preferred_vmid)
        vm_name = self._vm_name(computer_id)
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        description = self._build_description(computer_id, type_def["id"], created, ip)
        tags = "%s;%s" % (self.deployment_tag, COMPUTER_TAG)

        upid = self.pve.clone_vm(
            self.node,
            type_def["template_vmid"],
            newid=vmid,
            name=vm_name,
            pool=self.pool,
            storage=self.storage,
            description=description,
            full=1,
        )
        self.pve.wait_task(self.node, upid)

        extra = {}
        if guest is not None or ip:
            cloned = self.pve.get_vm_config(self.node, vmid)
            if guest is not None:
                extra["smbios1"] = smbios_with_guest(cloned.get("smbios1"), guest)
            if ip:
                network = self.network
                extra["ipconfig0"] = "ip=%s/%d,gw=%s" % (ip, network["prefix"], network["gateway"])
                extra["nameserver"] = " ".join(network["dns"])
                if not has_cloudinit_drive(cloned):
                    extra["ide2"] = "%s:cloudinit" % self.storage
        if guest is None and not ip:
            cloned = self.pve.get_vm_config(self.node, vmid)
        top = max(self._max_cores(self.pve.node_status(self.node)), type_def["cores"])
        self.pve.set_vm_config(
            self.node,
            vmid,
            name=vm_name,
            tags=tags,
            description=description,
            **self._live_sizes(type_def, cloned, type_def["cores"], type_def["memory_mb"], top),
            **extra,
        )

        stage_cb(stage_offset + 1)
        self._enforce_network_bridge(vmid, computer_id)

        stage_cb(stage_offset + 2)
        upid = self.pve.start_vm(self.node, vmid)
        self.pve.wait_task(self.node, upid)

        return {
            "id": computer_id,
            "type": type_def["id"],
            "vmid": vmid,
            "name": vm_name,
            "status": "running",
            "cores": type_def["cores"],
            "memory_mb": type_def["memory_mb"],
            "disk_gb": type_def["disk_gb"],
            "created": created,
        }

    # ------------------------------------------------------------------- jobs
    def _start_job(self, kind, computer_id, stages, fn, hold_create_lock=False):
        job_id = secrets.token_hex(12)
        now = time.monotonic()
        record = {
            "id": job_id,
            "kind": kind,
            "computer": computer_id,
            "state": "running",
            "stage": 0,
            "stages": list(stages),
            "error": "",
            "result": {},
            "started": now,
        }
        with self._jobs_lock:
            expired = [
                jid for jid, item in self._jobs.items()
                if item["state"] != "running" and (now - item["started"]) > JOB_RETENTION_SECONDS
            ]
            for jid in expired:
                del self._jobs[jid]
            self._jobs[job_id] = record

        def set_stage(index):
            with self._jobs_lock:
                record["stage"] = index

        def runner():
            def execute():
                return fn(set_stage) or {}

            try:
                if hold_create_lock:
                    with self._create_lock:
                        with self._computer_lock(computer_id):
                            result = execute()
                else:
                    with self._computer_lock(computer_id):
                        result = execute()
                with self._jobs_lock:
                    record["result"] = result
                    record["stage"] = len(stages)
                    record["state"] = "done"
            except (ControllerError, PveError) as err:
                with self._jobs_lock:
                    record["state"] = "failed"
                    record["error"] = str(err)
            except Exception as err:  # noqa: BLE001 - report internal failure cleanly
                with self._jobs_lock:
                    record["state"] = "failed"
                    record["error"] = "Errore interno del controller: %s." % type(err).__name__

        thread = threading.Thread(target=runner, name="pal-job-%s" % job_id[:8], daemon=True)
        with self._jobs_lock:
            self._job_threads = [t for t in self._job_threads if t.is_alive()]
            self._job_threads.append(thread)
        thread.start()
        return job_id

    def get_job(self, job_id):
        with self._jobs_lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return None
            return {
                "state": rec["state"],
                "stage": rec["stage"],
                "stages": list(rec["stages"]),
                "error": rec["error"],
                "result": dict(rec["result"]),
            }

    def wait_all_jobs(self, timeout=5.0):
        """Wait for all active background job threads to finish (used on shutdown and tests)."""
        deadline = time.monotonic() + float(timeout)
        while True:
            with self._jobs_lock:
                alive = [t for t in self._job_threads if t.is_alive()]
            if not alive:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            alive[0].join(timeout=min(0.2, remaining))

    # ------------------------------------------------------------ API actions
    def start_create(self, computer_id, type_id, guest=None):
        guest = check_guest(guest)
        if not isinstance(computer_id, str) or not COMPUTER_ID_RE.match(computer_id):
            raise ControllerError("Identificativo computer non valido (ammessi a-z, 0-9 e '-', max 31 caratteri).", 400)
        if not isinstance(type_id, str) or type_id not in self.types_by_id:
            raise ControllerError("Tipo di computer sconosciuto.", 400)
        type_def = self.types_by_id[type_id]

        def work(stage):
            stage(0)
            resources = self.pve.cluster_resources("vm")
            by_vmid = {int(r["vmid"]): r for r in resources if "vmid" in r}
            available, reason = self._template_availability(type_def, by_vmid)
            if not available:
                raise ControllerError(reason)

            computers = self.list_computers(resources=resources)
            if any(c["id"] == computer_id for c in computers):
                raise ControllerError("Esiste già un computer con identificativo '%s'." % computer_id)

            node_free_mb = _extract_free_memory_mb(self.pve.node_status(self.node))
            self._check_capacity(type_def, computers, node_free_mb)
            # Confirm at least one free VMID exists before advancing to clone stage.
            self._pick_vmid(resources)

            ip = self._pick_ip(computers)
            return self._clone_configure_start(computer_id, type_def, None, stage, stage_offset=1, guest=guest, ip=ip)

        return self._start_job("create", computer_id, CREATE_STAGES, work, hold_create_lock=True)

    def start_destroy(self, computer_id):
        if not COMPUTER_ID_RE.match(computer_id):
            raise ControllerError("Identificativo computer non valido.", 400)
        comp = self.find_computer(computer_id)
        if comp is None:
            raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
        vmid = comp["vmid"]

        def work(stage):
            stage(0)
            self._safe_destroy(vmid, computer_id, on_delete_stage=lambda: stage(1))
            return {"id": computer_id, "vmid": vmid, "deleted": True}

        return self._start_job("destroy", computer_id, DESTROY_STAGES, work, hold_create_lock=False)

    def start_reset(self, computer_id, guest=None):
        guest = check_guest(guest)
        if not COMPUTER_ID_RE.match(computer_id):
            raise ControllerError("Identificativo computer non valido.", 400)
        comp = self.find_computer(computer_id)
        if comp is None:
            raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
        type_id = comp["type"]
        if type_id not in self.types_by_id:
            raise ControllerError("Tipo di computer '%s' non presente nel catalogo." % type_id, 400)

        def work(stage):
            stage(0)
            current = self.find_computer(computer_id)
            if current is None:
                raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
            old_vmid = current["vmid"]
            old_ip = current.get("ip") or None
            type_def = self.types_by_id.get(current["type"])
            if type_def is None:
                raise ControllerError("Tipo di computer '%s' non presente nel catalogo." % current["type"])

            resources = self.pve.cluster_resources("vm")
            by_vmid = {int(r["vmid"]): r for r in resources if "vmid" in r}
            available, reason = self._template_availability(type_def, by_vmid)
            if not available:
                raise ControllerError(reason)

            if guest is not None:
                # The replacement must fit before the old VM is destroyed (review round 3, #12).
                check_smbios_room(self.pve.get_vm_config(self.node, type_def["template_vmid"]).get("smbios1"), guest)
            stage(1)
            self._safe_destroy(old_vmid, computer_id)

            node_free_mb = _extract_free_memory_mb(self.pve.node_status(self.node))
            usable_node_mb = node_free_mb - self.reserve_memory_mb
            if usable_node_mb < type_def["memory_mb"]:
                raise ControllerError(
                    "Memoria libera insufficiente sul nodo dopo la rimozione: richiesti %d MB, disponibili %d MB."
                    % (type_def["memory_mb"], max(0, usable_node_mb))
                )

            others = [c for c in self.list_computers() if c["id"] != computer_id]
            ip = self._pick_ip(others, preferred=old_ip)
            return self._clone_configure_start(computer_id, type_def, old_vmid, stage, stage_offset=2, guest=guest, ip=ip)

        return self._start_job("reset", computer_id, RESET_STAGES, work, hold_create_lock=True)

    def power_action(self, computer_id, action):
        if not COMPUTER_ID_RE.match(computer_id):
            raise ControllerError("Identificativo computer non valido.", 400)
        with self._computer_lock(computer_id):
            comp = self.find_computer(computer_id)
            if comp is None:
                raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
            vmid = comp["vmid"]
            ok, _, _ = self.verify_ownership(vmid, expected_computer_id=computer_id)
            if not ok:
                raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
            status_info = self.pve.vm_status(self.node, vmid)
            current = status_info.get("status", "")
            if action == "start":
                if current != "running":
                    upid = self.pve.start_vm(self.node, vmid)
                    self.pve.wait_task(self.node, upid)
                return {"ok": True, "id": computer_id, "vmid": vmid, "status": "running"}
            if action == "stop":
                if current != "stopped":
                    upid = self.pve.stop_vm(self.node, vmid)
                    self.pve.wait_task(self.node, upid)
                return {"ok": True, "id": computer_id, "vmid": vmid, "status": "stopped"}
            raise ControllerError("Azione non supportata.", 400)

    def create_vnc_session(self, computer_id):
        if not COMPUTER_ID_RE.match(computer_id):
            raise ControllerError("Identificativo computer non valido.", 400)
        comp = self.find_computer(computer_id)
        if comp is None:
            raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
        vmid = comp["vmid"]
        ok, _, _ = self.verify_ownership(vmid, expected_computer_id=computer_id)
        if not ok:
            raise ControllerError("Computer '%s' non trovato." % computer_id, 404)
        proxy = self.pve.vncproxy(self.node, vmid)
        port = proxy.get("port")
        ticket = proxy.get("ticket")
        password = proxy.get("password")
        if not port or not ticket or password is None:
            raise ControllerError("Risposta vncproxy di Proxmox incompleta.", 502)
        session_id = self.vnc_sessions.create(computer_id, vmid, port, ticket)
        return {"session": session_id, "password": str(password)}


def _is_bad_path(raw_path):
    path_only = raw_path.split("?", 1)[0]
    lowered = path_only.lower()
    return (
        ".." in path_only
        or "//" in path_only
        or "\\" in path_only
        or "/./" in path_only
        or path_only.endswith("/.")
        or "%2e" in lowered
        or "%2f" in lowered
        or "%5c" in lowered
        or "%00" in lowered
    )


MAX_HANDLERS = 32


class ControllerHTTPServer(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer hosting the node controller."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class, controller):
        self.controller = controller
        self._handler_lock = threading.Lock()
        self._handler_threads = []
        self._slots = threading.BoundedSemaphore(MAX_HANDLERS)
        super().__init__(server_address, handler_class)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def process_request(self, request, client_address):
        # At most MAX_HANDLERS connections at a time; one more is closed at once. A client that keeps a connection
        # alive with slow progress can hold one thread, never all of them (review round 2, finding 9).
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        thread = threading.Thread(
            target=self.process_request_thread,
            args=(request, client_address),
            daemon=self.daemon_threads,
        )
        with self._handler_lock:
            self._handler_threads = [t for t in self._handler_threads if t.is_alive()]
            self._handler_threads.append(thread)
        try:
            thread.start()
        except BaseException:
            # No thread runs, so nothing else gives the slot back (review round 3, #18).
            with self._handler_lock:
                self._handler_threads = [t for t in self._handler_threads if t is not thread]
            self._slots.release()
            self.shutdown_request(request)
            raise

    def server_close(self):
        with self._handler_lock:
            threads = list(self._handler_threads)
        deadline = time.monotonic() + 2.0
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
        super().server_close()

    def handle_error(self, request, client_address):
        # Suppress noisy tracebacks on abrupt client disconnects.
        pass


def _read_exact(stream, length):
    """Read exactly length bytes (or until EOF) from a raw or buffered stream."""
    chunks = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _make_handler(controller):
    class ControllerHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        rbufsize = 0  # Unbuffered so WebSocket upgrades never lose pipelined bytes.
        timeout = 60  # a client that sends nothing (or stalls in the TLS handshake) frees its thread; the relay sets its own

        def log_message(self, format, *args):
            # Never log raw headers, paths with secrets, or bodies.
            pass

        def _send_empty(self, status):
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def _send_json(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self):
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return b""
            try:
                length = int(raw_len.strip())
            except ValueError:
                raise ControllerError("Intestazione Content-Length non valida.", 400) from None
            if length < 0:
                raise ControllerError("Intestazione Content-Length non valida.", 400)
            if length > MAX_BODY_BYTES:
                raise ControllerError("Corpo della richiesta troppo grande.", 413)
            if length == 0:
                return b""
            data = _read_exact(self.rfile, length)
            if len(data) != length:
                raise ControllerError("Corpo della richiesta incompleto.", 400)
            return data

        def _dispatch(self, method):
            try:
                body = self._read_body()
            except ControllerError as err:
                self._send_json(err.status, {"error": str(err)})
                return

            path_only = self.path.split("?", 1)[0]
            if method == "GET" and path_only == "/v1/health" and not _is_bad_path(self.path):
                self._send_json(200, controller.health())
                return

            client_ip = self.client_address[0]
            if not controller.auth.verify(client_ip, method, self.path, self.headers, body):
                self._send_empty(401)
                return

            if _is_bad_path(self.path):
                self._send_json(400, {"error": "Percorso non valido."})
                return

            try:
                self._route(method, path_only, body)
            except ControllerError as err:
                self._send_json(err.status, {"error": str(err)})
            except PveError as err:
                status = 502 if (err.status is None or err.status >= 500) else err.status
                self._send_json(status, {"error": str(err)})
            except Exception as err:  # noqa: BLE001 - never leak tracebacks to HTTP clients
                self._send_json(500, {"error": "Errore interno del controller: %s." % type(err).__name__})

        def _route(self, method, path_only, body):
            if method == "GET":
                if path_only == "/v1/catalog":
                    self._send_json(200, controller.catalog())
                    return
                if path_only == "/v1/quota":
                    self._send_json(200, controller.quota())
                    return
                if path_only == "/v1/computers":
                    self._send_json(200, {"computers": controller.list_computers()})
                    return
                match = JOB_PATH_RE.match(path_only)
                if match:
                    job = controller.get_job(match.group(1))
                    if job is None:
                        self._send_json(404, {"error": "Attività non trovata."})
                    else:
                        self._send_json(200, job)
                    return
                match = COMP_VNC_WS_RE.match(path_only)
                if match:
                    self._handle_vnc_ws(match.group(1), match.group(2))
                    return
                self._send_json(404, {"error": "Risorsa non trovata."})
                return

            if method == "POST":
                if path_only == "/v1/computers":
                    try:
                        payload = json.loads(body.decode("utf-8")) if body else {}
                    except (UnicodeDecodeError, ValueError):
                        raise ControllerError("Corpo JSON non valido.", 400) from None
                    if not isinstance(payload, dict):
                        raise ControllerError("Corpo JSON non valido.", 400)
                    job_id = controller.start_create(payload.get("id"), payload.get("type"), payload.get("guest"))
                    self._send_json(202, {"job": job_id})
                    return
                match = COMP_ACTION_RE.match(path_only)
                if match:
                    cid, action = match.group(1), match.group(2)
                    if action in ("start", "stop"):
                        self._send_json(200, controller.power_action(cid, action))
                        return
                    if action == "reset":
                        try:
                            reset_body = json.loads(body.decode("utf-8")) if body else {}
                        except (UnicodeDecodeError, ValueError):
                            raise ControllerError("Corpo JSON non valido.", 400) from None
                        if not isinstance(reset_body, dict):
                            raise ControllerError("Corpo JSON non valido.", 400)
                        job_id = controller.start_reset(cid, reset_body.get("guest"))
                        self._send_json(202, {"job": job_id})
                        return
                    if action == "vnc":
                        self._send_json(200, controller.create_vnc_session(cid))
                        return
                    if action == "resize":
                        try:
                            sizes = json.loads(body.decode("utf-8")) if body else {}
                        except (UnicodeDecodeError, ValueError):
                            raise ControllerError("Corpo JSON non valido.", 400) from None
                        if not isinstance(sizes, dict):
                            raise ControllerError("Corpo JSON non valido.", 400)
                        self._send_json(200, controller.resize(
                            cid, sizes.get("cores"), sizes.get("memory_mb"), sizes.get("disk_gb")))
                        return
                self._send_json(404, {"error": "Risorsa non trovata."})
                return

            if method == "DELETE":
                match = COMP_ITEM_RE.match(path_only)
                if match:
                    job_id = controller.start_destroy(match.group(1))
                    self._send_json(202, {"job": job_id})
                    return
                self._send_json(404, {"error": "Risorsa non trovata."})
                return

            self._send_json(405, {"error": "Metodo HTTP non consentito."})

        def _handle_vnc_ws(self, computer_id, session_id):
            if not COMPUTER_ID_RE.match(computer_id):
                self._send_json(400, {"error": "Identificativo computer non valido."})
                return
            upgrade = (self.headers.get("Upgrade") or "").strip().lower()
            if upgrade != "websocket":
                self._send_json(400, {"error": "Richiesto upgrade WebSocket."})
                return
            session = controller.vnc_sessions.consume(computer_id, session_id)
            if session is None:
                self._send_json(404, {"error": "Sessione VNC non valida o scaduta."})
                return
            ok, err_msg = relay_websocket(
                self.connection,
                self.headers,
                controller.pve,
                controller.node,
                session,
            )
            self.close_connection = True
            if not ok:
                self._send_json(502, {"error": err_msg})

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_PATCH(self):
            self._dispatch("PATCH")

    return ControllerHandler


def create_server(config, auth_clock=time.time, vnc_clock=time.monotonic, poll_interval=0.5, vnc_ttl=30.0):
    """Instantiate Controller and ControllerHTTPServer bound to config.listen."""
    controller = Controller(
        config,
        auth_clock=auth_clock,
        vnc_clock=vnc_clock,
        poll_interval=poll_interval,
        vnc_ttl=vnc_ttl,
    )
    handler = _make_handler(controller)
    listen = config["listen"]
    server = ControllerHTTPServer((listen["host"], listen["port"]), handler, controller)
    tls = config.get("tls")
    if not tls and not _is_loopback(listen["host"]):
        raise ConfigError("Il controller non serve HTTP in chiaro su %s: serve il blocco tls." % listen["host"])
    if tls:
        # HTTPS with the controller's own certificate; the console accepts only its SHA-256 (pinned).
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(tls["cert"], tls["key"])
        # The handshake happens on the first read, in the request's own thread: a slow client never holds accept().
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server
