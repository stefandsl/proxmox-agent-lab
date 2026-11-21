"""Guided mode: one command, a short dialog, then plan and install.

It follows the flow people know from the Proxmox community helper scripts:
confirm, "use default settings?", optional advanced questions, summary, go.
The answers are written to the inventory file, so every later run (status,
rerun, rollback) is reproducible and needs no questions.
"""

import ipaddress
import os
import shutil
import subprocess
import sys

from . import inventory, nodeprep
from .errors import BadInput

TITLE = "Lab agenti su Proxmox VE"
LAB_NETS = ("10.77.0.0/24", "10.78.0.0/24", "10.79.0.0/24", "172.31.77.0/24", "192.168.177.0/24")


class Cancelled(Exception):
    pass


class PlainUi:
    """Prompts on a plain terminal. Also the fallback when whiptail is missing."""

    def __init__(self, stream_in=None, stream_out=None):
        self.inp = stream_in or sys.stdin
        self.out = stream_out or sys.stdout

    def _ask(self, text):
        self.out.write(text)
        self.out.flush()
        line = self.inp.readline()
        if not line:
            raise Cancelled()
        return line.strip()

    def info(self, text):
        self.out.write("\n%s\n" % text)

    def yesno(self, question, default=True):
        answer = self._ask("\n%s [%s] " % (question, "S/n" if default else "s/N")).lower()
        if not answer:
            return default
        return answer in ("s", "si", "sì", "y", "yes")

    def text(self, question, default=""):
        answer = self._ask("%s [%s]: " % (question, default))
        return answer or str(default)

    def choice(self, question, options, default):
        self.out.write("\n%s\n" % question)
        for i, (value, label) in enumerate(options, 1):
            self.out.write("  %d) %s%s\n" % (i, label, "  (predefinito)" if value == default else ""))
        answer = self._ask("Scelta [%d]: " % ([v for v, _ in options].index(default) + 1))
        if not answer:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][0]
        raise BadInput("Scelta non valida: %s" % answer)


class WhiptailUi:
    """Dialog boxes, as in the community helper scripts."""

    def _run(self, *args):
        res = subprocess.run(["whiptail", "--backtitle", TITLE, *args], stderr=subprocess.PIPE, text=True)
        return res.returncode, res.stderr.strip()

    def info(self, text):
        self._run("--title", "Riepilogo", "--msgbox", text, "22", "78")

    def yesno(self, question, default=True):
        args = ["--title", TITLE, "--yesno", question, "12", "74"]
        if not default:
            args.insert(0, "--defaultno")
        code, _ = self._run(*args)
        if code == 255:
            raise Cancelled()
        return code == 0

    def text(self, question, default=""):
        code, value = self._run("--title", TITLE, "--inputbox", question, "10", "74", str(default))
        if code != 0:
            raise Cancelled()
        return value or str(default)

    def choice(self, question, options, default):
        items = []
        for value, label in options:
            items += [value, label, "ON" if value == default else "OFF"]
        code, value = self._run("--title", TITLE, "--radiolist", question, "16", "78", str(min(len(options), 8)), *items)
        if code != 0:
            raise Cancelled()
        return value or default


def pick_ui():
    if sys.stdin.isatty() and sys.stdout.isatty() and shutil.which("whiptail") and os.environ.get("TERM", "dumb") != "dumb":
        return WhiptailUi()
    return PlainUi()


def _free_bridge_name(networks):
    n = 1
    while "vmbr%d" % n in networks:
        n += 1
    return "vmbr%d" % n


def _free_lab_net(networks):
    used = []
    for info in networks.values():
        try:
            used.append(ipaddress.ip_interface(info["cidr"]).network)
        except (KeyError, ValueError):
            continue
    for candidate in LAB_NETS:
        net = ipaddress.ip_network(candidate)
        if not any(net.overlaps(u) for u in used):
            return net
    raise BadInput("Nessuna rete libera tra quelle proposte: indicare la rete del lab con le impostazioni avanzate.")


def suggest(pve):
    """Defaults read from the node. Nothing is changed."""
    pve.version()
    node = pve.hostname()
    cluster, _ = pve.cluster()
    networks = {n["iface"]: n for n in pve.networks(node)}
    stores = pve.storages(node)
    status = pve.node_status(node)
    route = pve.default_route_devices()
    mgmt = next((d for d in route if d in networks), next(iter(networks), "vmbr0"))
    isolated = [n for n, i in networks.items() if i.get("type") in ("bridge", "OVSBridge") and n not in route
                and not i.get("gateway") and i.get("cidr") and int(i.get("active", 0) or 0)]
    if isolated:
        bridge, managed = isolated[0], False
        net = ipaddress.ip_interface(networks[bridge]["cidr"]).network
        gateway = str(ipaddress.ip_interface(networks[bridge]["cidr"]).ip)
    else:
        bridge, managed = _free_bridge_name(networks), True
        net = _free_lab_net(networks)
        gateway = str(net.network_address + 1)
    disk_stores = sorted((s for s in stores if "images" in str(s.get("content", "")).split(",") and int(s.get("active", 1) or 0)),
                         key=lambda s: -int(s.get("avail", 0)))
    if not disk_stores:
        raise BadInput("Nessuno storage attivo accetta dischi VM (contenuto 'images'). Controllare con: pvesm status")
    snip = next((s for s in stores if "snippets" in str(s.get("content", "")).split(",")), None)
    enable_snippets = False
    if snip is None:
        snip = next((s for s in stores if s.get("type") in nodeprep.SNIPPET_CAPABLE), None)
        enable_snippets = snip is not None
    if snip is None:
        raise BadInput("Nessuno storage può contenere snippet cloud-init (serve uno storage di tipo directory, per esempio 'local').")
    memory = status.get("memory", {})
    free_bytes = memory.get("available")
    if free_bytes is None:
        free_bytes = int(memory.get("total", 0)) - int(memory.get("used", 0)) if memory.get("used") is not None else memory.get("free", 0)
    free_mb = int(free_bytes) // (1024 * 1024)
    cpus = int(status.get("cpuinfo", {}).get("cpus", 4))
    desktops = 3
    while desktops > 1 and desktops * 2048 + 2048 + 4096 > free_mb:
        desktops -= 1
    try:
        vmid = int(str(pve.pvesh("/cluster/nextid")).strip('"'))
    except (ValueError, TypeError):
        vmid = 9100
    return {
        "node": node, "cluster": cluster, "mgmt": mgmt, "bridge": bridge, "managed": managed, "uplink": mgmt,
        "cidr": str(net), "gateway": gateway, "ip": str(net.network_address + 10), "dns": "1.1.1.1, 9.9.9.9",
        "disks": disk_stores[0]["storage"], "disk_choices": [(s["storage"], "%s (%s, %d GB liberi)" % (s["storage"], s.get("type", "?"), int(s.get("avail", 0)) // 1024 ** 3)) for s in disk_stores],
        "snippets": snip["storage"], "enable_snippets": enable_snippets,
        "bridge_choices": [(n, "%s (esistente, %s)" % (n, networks[n]["cidr"])) for n in isolated],
        "vmid": vmid, "name": "pal-app", "cores": min(4, max(2, cpus)), "memory_mb": desktops * 2048 + 2048, "disk_gb": 64,
        "desktops": desktops, "desktop_memory_mb": 2048, "user": "operator", "key": "", "free_mb": free_mb,
    }


def advanced(ui, v):
    v["vmid"] = int(ui.text("VMID della VM applicazione", v["vmid"]))
    v["name"] = ui.text("Nome della VM", v["name"])
    v["cores"] = int(ui.text("Core della VM", v["cores"]))
    v["desktops"] = int(ui.text("Desktop contemporanei", v["desktops"]))
    v["desktop_memory_mb"] = int(ui.text("RAM per desktop (MB)", v["desktop_memory_mb"]))
    v["memory_mb"] = int(ui.text("RAM della VM (MB), minimo %d" % (v["desktops"] * v["desktop_memory_mb"] + 2048), max(v["memory_mb"], v["desktops"] * v["desktop_memory_mb"] + 2048)))
    v["disk_gb"] = int(ui.text("Disco della VM (GB)", v["disk_gb"]))
    if len(v["disk_choices"]) > 1:
        v["disks"] = ui.choice("Storage per il disco della VM", v["disk_choices"], v["disks"])
    new_label = "crea un nuovo bridge isolato con NAT"
    options = v["bridge_choices"] + [("__new__", new_label)]
    picked = ui.choice("Rete del lab", options, v["bridge"] if not v["managed"] else "__new__")
    if picked == "__new__":
        if not v["managed"]:
            v["managed"] = True
            v["bridge"] = ui.text("Nome del nuovo bridge", "vmbr9")
        else:
            v["bridge"] = ui.text("Nome del nuovo bridge", v["bridge"])
        v["cidr"] = ui.text("Rete del lab (CIDR)", v["cidr"])
        net = ipaddress.ip_network(v["cidr"], strict=False)
        v["cidr"], v["gateway"], v["ip"] = str(net), str(net.network_address + 1), str(net.network_address + 10)
        v["uplink"] = ui.text("Interfaccia di uscita verso Internet", v["uplink"])
    else:
        v["managed"], v["bridge"] = False, picked
    v["ip"] = ui.text("Indirizzo IP della VM applicazione", v["ip"])
    v["dns"] = ui.text("Server DNS per i guest (separati da virgola)", v["dns"])
    v["user"] = ui.text("Nome utente della dashboard", v["user"])
    v["key"] = ui.text("Chiave pubblica SSH dell'operatore (facoltativa)", v["key"])
    return v


def render_inventory(v):
    dns = ", ".join('"%s"' % d.strip() for d in v["dns"].split(",") if d.strip())
    lines = [
        "# Inventario del lab, scritto dalla modalità guidata. Non contiene segreti.",
        "# Definisce il perimetro: l'installer tocca solo ciò che è scritto qui.",
        "[deployment]", 'name = "lab"', "",
        "[target]", 'node = "%s"' % v["node"], 'cluster = "%s"' % v["cluster"], 'management_bridge = "%s"' % v["mgmt"], "",
        "[network]", 'bridge = "%s"' % v["bridge"], 'cidr = "%s"' % v["cidr"], 'gateway = "%s"' % v["gateway"], "dns = [%s]" % dns,
        'mode = "static"', "managed = %s" % ("true" if v["managed"] else "false"), 'uplink = "%s"' % v["uplink"], "",
        "[storage]", 'vm_disks = "%s"' % v["disks"], 'snippets = "%s"' % v["snippets"],
        "enable_snippets = %s" % ("true" if v["enable_snippets"] else "false"), "",
        "[vm.app]", "vmid = %d" % v["vmid"], 'name = "%s"' % v["name"], 'ip = "%s"' % v["ip"], "cores = %d" % v["cores"],
        "memory_mb = %d" % v["memory_mb"], "disk_gb = %d" % v["disk_gb"], "",
        "[access]", 'operator_username = "%s"' % v["user"], 'operator_ssh_public_key = "%s"' % v["key"].replace('"', ""), "",
        "[desktops]", "max = %d" % v["desktops"], "memory_mb = %d" % v["desktop_memory_mb"], 'first_desktop_id = "desk-1"', "",
    ]
    return "\n".join(lines)


def summary(v):
    net = ("%s, creato dall'installer: isolato, NAT verso %s" % (v["bridge"], v["uplink"])) if v["managed"] else "%s (esistente)" % v["bridge"]
    return "\n".join([
        "Nodo:            %s" % v["node"],
        "VM applicazione: VMID %d, %s, %d core, %d MB RAM, %d GB disco" % (v["vmid"], v["name"], v["cores"], v["memory_mb"], v["disk_gb"]),
        "Storage:         dischi su %s, snippet su %s%s" % (v["disks"], v["snippets"], " (da abilitare)" if v["enable_snippets"] else ""),
        "Rete del lab:    %s" % net,
        "                 %s, gateway %s, VM su %s" % (v["cidr"], v["gateway"], v["ip"]),
        "Desktop:         fino a %d, %d MB di RAM ciascuno (container nella VM)" % (v["desktops"], v["desktop_memory_mb"]),
        "Dashboard:       utente '%s', accesso dal proprio computer con un tunnel SSH verso il nodo" % v["user"],
    ])


def run(pve, inventory_path, ui):
    """Ask, write the inventory and return its path. Raises Cancelled when the operator stops."""
    if os.path.isfile(inventory_path):
        if ui.yesno("Esiste già un inventario in %s.\nUsarlo così com'è?" % inventory_path, True):
            return inventory_path
        if not ui.yesno("Sostituirlo con uno nuovo? Il file attuale viene conservato con estensione .bak.", False):
            raise Cancelled()
        shutil.copy2(inventory_path, inventory_path + ".bak")
    if not ui.yesno("Questo script crea il Lab agenti su questo nodo:\nuna VM con Docker, la dashboard e i desktop per gli agenti.\n\nProcedere?", True):
        raise Cancelled()
    values = suggest(pve)
    if not ui.yesno("Usare le impostazioni predefinite?\n\n%s" % summary(values), True):
        values = advanced(ui, values)
    text = render_inventory(values)
    inventory.parse(text)
    ui.info("Impostazioni scelte:\n\n%s\n\nInventario: %s" % (summary(values), inventory_path))
    with open(inventory_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return inventory_path
