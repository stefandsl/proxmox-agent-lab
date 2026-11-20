"""Inventory file: load, validate and normalize. The inventory is the scope of the install."""

import ipaddress
import re
import tomllib

from .errors import BadInput

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
VM_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
USER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
DESKTOP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
IFACE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]{0,14}$")
STORAGE_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]{0,40}$")
SSH_KEY_RE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com) [A-Za-z0-9+/=]{40,}( [^\n\r]{0,120})?$")
HEX_RE = re.compile(r"^[0-9a-f]+$")

ROLES = ("app", "service", "diagnostic", "full-desktop")


class _Reader:
    """Typed access to nested TOML data that collects every problem before failing."""

    def __init__(self, data):
        self.data = data
        self.problems = []

    def get(self, path, kind, default=None, required=True):
        node = self.data
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                if required:
                    self.problems.append("%s: valore mancante" % path)
                return default
            node = node[part]
        if kind is int and isinstance(node, bool):
            self.problems.append("%s: deve essere un numero intero" % path)
            return default
        if not isinstance(node, kind):
            self.problems.append("%s: tipo errato (atteso %s)" % (path, getattr(kind, "__name__", kind)))
            return default
        return node

    def fail_if_any(self):
        if self.problems:
            raise BadInput("Inventario non valido:\n  - " + "\n  - ".join(self.problems))


def _check(problems, cond, message):
    if not cond:
        problems.append(message)


def _ip(problems, path, value):
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        problems.append("%s: '%s' non e un indirizzo IP" % (path, value))
        return None


def _vm(problems, prefix, raw, role, network, defaults):
    vm = {"role": role}
    for key, kind in (("vmid", int), ("name", str)):
        val = raw.get(key)
        if kind is int and isinstance(val, bool):
            val = None
        if not isinstance(val, kind):
            problems.append("%s.%s: valore mancante o di tipo errato" % (prefix, key))
            val = 0 if kind is int else ""
        vm[key] = val
    _check(problems, 100 <= vm["vmid"] <= 999999999, "%s.vmid: deve essere tra 100 e 999999999" % prefix)
    _check(problems, bool(VM_NAME_RE.match(vm["name"])), "%s.name: usare lettere minuscole, cifre e trattini (max 31)" % prefix)
    for key in ("cores", "memory_mb", "disk_gb"):
        val = raw.get(key, defaults[key])
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            problems.append("%s.%s: deve essere un intero positivo" % (prefix, key))
            val = defaults[key]
        vm[key] = val
    vm["autostart"] = bool(raw.get("autostart", role in ("app", "service")))
    vm["disposable"] = bool(raw.get("disposable", role == "diagnostic"))
    ip = raw.get("ip", "")
    vm["ip"] = ip
    if role != "full-desktop" or ip:
        addr = _ip(problems, prefix + ".ip", ip) if isinstance(ip, str) and ip else None
        if addr is None and not ip:
            problems.append("%s.ip: valore mancante" % prefix)
        if addr is not None and network.get("net") is not None:
            _check(problems, addr in network["net"], "%s.ip: %s non appartiene a %s" % (prefix, ip, network["net"]))
            _check(problems, str(addr) != network.get("gateway"), "%s.ip: coincide con il gateway" % prefix)
            _check(problems, addr not in (network["net"].network_address, network["net"].broadcast_address),
                   "%s.ip: indirizzo di rete o broadcast" % prefix)
    if role == "full-desktop":
        tmpl = raw.get("template_vmid")
        if isinstance(tmpl, bool) or not isinstance(tmpl, int):
            problems.append("%s.template_vmid: valore mancante" % prefix)
            tmpl = 0
        vm["template_vmid"] = tmpl
        vm["protocol"] = raw.get("protocol", "rdp")
        _check(problems, vm["protocol"] in ("rdp", "vnc"), "%s.protocol: usare rdp oppure vnc" % prefix)
        vm["os"] = raw.get("os", "linux")
        _check(problems, vm["os"] in ("linux", "windows"), "%s.os: usare linux oppure windows" % prefix)
    return vm


def parse(text):
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise BadInput("Inventario non leggibile (TOML): %s" % err)
    rd = _Reader(data)
    p = rd.problems
    inv = {}

    inv["deployment"] = rd.get("deployment.name", str, "lab", required=False)
    _check(p, bool(NAME_RE.match(inv["deployment"])), "deployment.name: lettere minuscole, cifre, trattini (max 16)")

    inv["node"] = rd.get("target.node", str, "")
    inv["cluster"] = rd.get("target.cluster", str, "", required=False)
    inv["management_bridge"] = rd.get("target.management_bridge", str, "")
    inv["forbidden_bridges"] = rd.get("target.forbidden_bridges", list, [], required=False)

    net = {}
    net["bridge"] = rd.get("network.bridge", str, "")
    _check(p, bool(IFACE_RE.match(net["bridge"] or "x" * 20)), "network.bridge: nome di bridge non valido")
    net["mode"] = rd.get("network.mode", str, "static", required=False)
    _check(p, net["mode"] == "static", "network.mode: questa versione supporta solo 'static'")
    cidr = rd.get("network.cidr", str, "")
    net["net"] = None
    try:
        net["net"] = ipaddress.ip_network(cidr, strict=True)
        _check(p, net["net"].version == 4 and net["net"].prefixlen <= 30, "network.cidr: serve una rete IPv4 con prefisso <= /30")
    except ValueError:
        p.append("network.cidr: '%s' non e una rete valida (esempio 10.77.0.0/24)" % cidr)
    net["cidr"] = cidr
    net["gateway"] = rd.get("network.gateway", str, "")
    gw = _ip(p, "network.gateway", net["gateway"]) if net["gateway"] else None
    if gw is not None and net["net"] is not None:
        _check(p, gw in net["net"], "network.gateway: non appartiene a network.cidr")
    net["dns"] = rd.get("network.dns", list, ["1.1.1.1", "9.9.9.9"], required=False)
    net["managed"] = rd.get("network.managed", bool, False, required=False)
    net["uplink"] = rd.get("network.uplink", str, inv["management_bridge"], required=False)
    _check(p, bool(IFACE_RE.match(net["uplink"] or "x" * 20)), "network.uplink: nome di interfaccia non valido")
    for i, item in enumerate(net["dns"]):
        if not isinstance(item, str):
            p.append("network.dns[%d]: deve essere una stringa" % i)
        else:
            _ip(p, "network.dns[%d]" % i, item)
    _check(p, len(net["dns"]) >= 1, "network.dns: serve almeno un DNS")
    inv["network"] = net
    _check(p, net["bridge"] != inv["management_bridge"] or not net["bridge"],
           "network.bridge: non puo coincidere con target.management_bridge")
    _check(p, net["bridge"] not in inv["forbidden_bridges"], "network.bridge: e elencato in target.forbidden_bridges")

    inv["storage"] = {
        "vm_disks": rd.get("storage.vm_disks", str, ""),
        "snippets": rd.get("storage.snippets", str, ""),
        "image_cache": rd.get("storage.image_cache", str, "/var/lib/proxmox-agent-lab/cache", required=False),
        "enable_snippets": rd.get("storage.enable_snippets", bool, False, required=False),
    }
    for key in ("vm_disks", "snippets"):
        _check(p, bool(STORAGE_RE.match(inv["storage"][key] or " ")), "storage.%s: nome di storage non valido" % key)

    vms = []
    app_raw = rd.get("vm.app", dict, {})
    vms.append(_vm(p, "vm.app", app_raw, "app", net, {"cores": 4, "memory_mb": 8192, "disk_gb": 64}))
    for i, raw in enumerate(rd.get("extra_vm", list, [], required=False)):
        role = raw.get("role", "diagnostic") if isinstance(raw, dict) else "diagnostic"
        if not isinstance(raw, dict) or role not in ("service", "diagnostic"):
            p.append("extra_vm[%d].role: usare service oppure diagnostic" % i)
            continue
        vms.append(_vm(p, "extra_vm[%d]" % i, raw, role, net, {"cores": 2, "memory_mb": 2048, "disk_gb": 16}))
    for i, raw in enumerate(rd.get("full_desktop", list, [], required=False)):
        if not isinstance(raw, dict):
            p.append("full_desktop[%d]: voce non valida" % i)
            continue
        vms.append(_vm(p, "full_desktop[%d]" % i, raw, "full-desktop", net, {"cores": 2, "memory_mb": 4096, "disk_gb": 40}))
    inv["vms"] = vms
    ids = [v["vmid"] for v in vms]
    names = [v["name"] for v in vms]
    ips = [v["ip"] for v in vms if v["ip"]]
    _check(p, len(ids) == len(set(ids)), "VMID duplicati nell'inventario")
    _check(p, len(names) == len(set(names)), "nomi VM duplicati nell'inventario")
    _check(p, len(ips) == len(set(ips)), "indirizzi IP duplicati nell'inventario")
    app = vms[0]
    _check(p, app["memory_mb"] >= 4096, "vm.app.memory_mb: minimo 4096")
    _check(p, app["disk_gb"] >= 32, "vm.app.disk_gb: minimo 32")

    acc = {}
    acc["operator_ssh_public_key"] = rd.get("access.operator_ssh_public_key", str, "", required=False).strip()
    _check(p, not acc["operator_ssh_public_key"] or bool(SSH_KEY_RE.match(acc["operator_ssh_public_key"])),
           "access.operator_ssh_public_key: incollare una chiave pubblica SSH su una riga (ssh-ed25519 AAAA...) oppure lasciare vuoto")
    acc["operator_username"] = rd.get("access.operator_username", str, "operator", required=False)
    _check(p, bool(USER_RE.match(acc["operator_username"])), "access.operator_username: nome utente non valido")
    acc["console_port"] = rd.get("access.console_port", int, 8080, required=False)
    _check(p, 1024 <= acc["console_port"] <= 65535, "access.console_port: usare una porta tra 1024 e 65535")
    sources = rd.get("access.console_allowed_sources", list, [net["gateway"]] if net["gateway"] else [], required=False)
    acc["console_allowed_sources"] = []
    for i, item in enumerate(sources):
        try:
            acc["console_allowed_sources"].append(str(ipaddress.ip_network(item, strict=False)))
        except (ValueError, TypeError):
            p.append("access.console_allowed_sources[%d]: non e un IP o una rete" % i)
    _check(p, len(acc["console_allowed_sources"]) >= 1, "access.console_allowed_sources: serve almeno una sorgente")
    inv["access"] = acc

    desk = {
        "max": rd.get("desktops.max", int, 3, required=False),
        "memory_mb": rd.get("desktops.memory_mb", int, 2048, required=False),
        "first_desktop_id": rd.get("desktops.first_desktop_id", str, "desk-1", required=False),
        "egress": rd.get("desktops.egress", str, "internet", required=False),
    }
    _check(p, 1 <= desk["max"] <= 20, "desktops.max: tra 1 e 20")
    _check(p, desk["memory_mb"] >= 1024, "desktops.memory_mb: minimo 1024")
    _check(p, bool(DESKTOP_RE.match(desk["first_desktop_id"])), "desktops.first_desktop_id: lettere minuscole, cifre, trattini")
    _check(p, desk["egress"] in ("internet", "none"), "desktops.egress: usare internet oppure none")
    need = desk["max"] * desk["memory_mb"] + 2048
    _check(p, app["memory_mb"] >= need,
           "vm.app.memory_mb: %d MB non bastano per %d desktop da %d MB (servono almeno %d MB)"
           % (app["memory_mb"], desk["max"], desk["memory_mb"], need))
    inv["desktops"] = desk

    inv["reserve"] = {
        "node_memory_mb": rd.get("reserve.node_memory_mb", int, 4096, required=False),
        "node_disk_gb": rd.get("reserve.node_disk_gb", int, 10, required=False),
    }

    image = data.get("image", {}) if isinstance(data.get("image", {}), dict) else {}
    inv["image"] = {}
    if image:
        tmpl = image.get("template_vmid")
        if tmpl is not None:
            _check(p, isinstance(tmpl, int) and not isinstance(tmpl, bool) and tmpl >= 100, "image.template_vmid: VMID non valido")
            inv["image"]["template_vmid"] = tmpl
        else:
            url = image.get("url", "")
            sha = str(image.get("sha512", "")).lower()
            _check(p, isinstance(url, str) and url.startswith("https://"), "image.url: serve un URL https")
            _check(p, len(sha) == 128 and bool(HEX_RE.match(sha)), "image.sha512: servono 128 cifre esadecimali")
            inv["image"] = {"url": url, "sha512": sha}

    rd.fail_if_any()
    return inv


def load(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as err:
        raise BadInput("Impossibile leggere l'inventario %s: %s" % (path, err.strerror or err))
    return parse(text)


def normalized(inv):
    """Stable, JSON-friendly form used for the plan identifier."""
    out = {k: v for k, v in inv.items() if k != "network"}
    out["network"] = {k: v for k, v in inv["network"].items() if k != "net"}
    return out
