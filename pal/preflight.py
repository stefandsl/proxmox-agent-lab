"""Read-only inspection of the node, the checks that block mutation, and the plan."""

import hashlib
import ipaddress
import json
import re

from . import computers
from . import inventory as inv_mod
from . import nodeprep
from .errors import Unsupported

GIB = 1024 ** 3
MIB = 1024 ** 2
IMAGE_SPACE_BYTES = 2 * GIB

TAG_PREFIX = "pal-"
ID_MARK = "pal-deployment-id:"


def deployment_tag(name):
    return TAG_PREFIX + name


def collect_facts(pve, inv, is_root):
    (major, minor), raw_version = pve.version()
    node = pve.hostname()
    cluster, nodes = pve.cluster()
    facts = {
        "is_root": bool(is_root),
        "pve_version": "%d.%d" % (major, minor),
        "pve_version_raw": raw_version,
        "hostname": node,
        "cluster": cluster,
        "cluster_nodes": nodes,
        "default_route_devices": pve.default_route_devices(),
    }
    if node != inv["node"]:
        # The inventory is for another node. Read nothing else from this one.
        return facts
    status = pve.node_status(node)
    memory = status.get("memory", {})
    if memory.get("available") is not None:
        facts["memory_free"] = int(memory["available"])
    elif memory.get("total") is not None and memory.get("used") is not None:
        facts["memory_free"] = int(memory["total"]) - int(memory["used"])  # Proxmox counts cache as not used
    else:
        facts["memory_free"] = int(memory.get("free", 0))
    facts["memory_total"] = int(status.get("memory", {}).get("total", 0))
    facts["cpus"] = int(status.get("cpuinfo", {}).get("cpus", 0))
    facts["rootfs_avail"] = int(status.get("rootfs", {}).get("avail", 0))
    facts["storages"] = {s["storage"]: s for s in pve.storages(node)}
    facts["networks"] = {n["iface"]: n for n in pve.networks(node)}
    guests = {}
    for g in pve.guests():
        guests[int(g["vmid"])] = {
            "vmid": int(g["vmid"]), "name": g.get("name", ""), "type": g.get("type", ""),
            "node": g.get("node", ""), "status": g.get("status", ""), "tags": g.get("tags", "") or "",
            "template": int(g.get("template", 0) or 0), "pool": g.get("pool", "") or "",
        }
    facts["guests"] = guests
    facts["guest_details"] = {}
    for vm in inv["vms"]:
        if vm["vmid"] in guests and guests[vm["vmid"]]["type"] == "qemu":
            cfg = pve.vm_config(node, vm["vmid"]) or {}
            facts["guest_details"][vm["vmid"]] = {
                "description": cfg.get("description", ""), "smbios1": cfg.get("smbios1", ""),
                "has_disk": "scsi0" in cfg, "has_cloudinit": any("cloudinit" in str(cfg.get(k, "")) for k in ("ide2", "ide0", "scsi1")),
                "cicustom": cfg.get("cicustom", ""), "net0": cfg.get("net0", ""),
            }
    if inv.get("computers"):
        # Bridges of each template's network cards: Proxmox refuses to clone a template that has a card on a bridge the
        # controller's token may not use (only the lab bridge, on purpose).
        facts["template_bridges"] = {}
        for ctype in inv["computers"]["types"]:
            tid = ctype["template_vmid"]
            if tid in guests and guests[tid]["template"]:
                cfg = pve.vm_config(node, tid) or {}
                facts["template_bridges"][tid] = sorted({m for k, v in cfg.items() if re.match(r"^net\d+$", k)
                                                         for m in re.findall(r"bridge=([^,]+)", str(v))})
        res = pve.r.run(["pveum", "role", "list", "--output-format", "json"])
        if res.rc == 127:
            raise Unsupported("Comando pveum non trovato sul nodo: necessario per i computer su richiesta.")
        lo, hi = inv["computers"]["vmid_range"]
        for vmid, guest in guests.items():
            if lo <= vmid <= hi and guest["type"] == "qemu" and vmid not in facts["guest_details"]:
                cfg = pve.vm_config(node, vmid) or {}
                facts["guest_details"][vmid] = {
                    "description": cfg.get("description", ""), "smbios1": cfg.get("smbios1", ""),
                }
    facts["network_pending"] = pve.r.run(["test", "-e", pve.r.interfaces_path + ".new"]).ok
    try:
        with open(pve.r.interfaces_path, "r", encoding="utf-8") as fh:
            facts["interfaces_text"] = fh.read()
    except OSError:
        facts["interfaces_text"] = ""
    facts["ping"] = {}
    for vm in inv["vms"]:
        if vm["ip"] and vm["vmid"] not in guests:
            facts["ping"][vm["ip"]] = pve.answers_ping(vm["ip"])
    return facts


def ownership(vm, facts, manifest):
    """Classify a VMID: 'free', 'owned', or 'foreign' with the reason."""
    guest = facts.get("guests", {}).get(vm["vmid"])
    if guest is None:
        return "free", ""
    if guest["type"] != "qemu":
        return "foreign", "il VMID %d appartiene a un container LXC" % vm["vmid"]
    if manifest is None:
        return "foreign", "il VMID %d è già occupato da '%s' e non esiste uno stato locale di questa installazione" % (vm["vmid"], guest["name"])
    tag = deployment_tag(manifest["deployment"])
    tags = [t for t in guest["tags"].replace(",", ";").split(";") if t]
    details = facts.get("guest_details", {}).get(vm["vmid"], {})
    marker = ID_MARK + " " + manifest["deployment_id"]
    recorded = manifest.get("vms", {}).get(str(vm["vmid"]), {})
    if tag not in tags or marker not in details.get("description", ""):
        return "foreign", "il VMID %d ('%s') non porta l'identità di questa installazione" % (vm["vmid"], guest["name"])
    uuid = recorded.get("smbios_uuid")
    if uuid and uuid not in details.get("smbios1", ""):
        return "foreign", "il VMID %d ha un UUID diverso da quello registrato" % vm["vmid"]
    return "owned", ""


def template_ready(vm, facts):
    tmpl = facts.get("guests", {}).get(vm.get("template_vmid"))
    return bool(tmpl and tmpl.get("template"))


def _finding(level, code, message, hint=""):
    return {"level": level, "code": code, "message": message, "hint": hint}


def evaluate(inv, facts, manifest):
    """Return findings. Any 'block' finding forbids every mutation."""
    out = []
    if not facts["is_root"]:
        out.append(_finding("block", "E_NOT_ROOT", "L'installer deve essere eseguito come root sul nodo.", "Usare la shell root del nodo Proxmox."))
    if facts["hostname"] != inv["node"]:
        out.append(_finding("block", "E_NODE_MISMATCH",
                            "Questo host si chiama '%s' ma l'inventario è per il nodo '%s'." % (facts["hostname"], inv["node"]),
                            "Eseguire il comando sul nodo giusto oppure correggere target.node."))
        return out
    if facts["cluster"] != inv["cluster"]:
        out.append(_finding("block", "E_CLUSTER_MISMATCH",
                            "Cluster rilevato '%s', inventario '%s'." % (facts["cluster"] or "(nessuno)", inv["cluster"] or "(nessuno)"),
                            "Verificare di essere sul nodo dedicato al lab e allineare target.cluster."))

    nets = facts["networks"]
    bridge = inv["network"]["bridge"]
    mgmt = inv["management_bridge"]
    if mgmt not in nets:
        out.append(_finding("block", "E_MGMT_BRIDGE_UNKNOWN", "Il bridge di gestione '%s' non esiste su questo nodo." % mgmt,
                            "Correggere target.management_bridge con il bridge che porta l'IP di gestione."))
    lab = nets.get(bridge)
    if lab is None and inv["network"]["managed"]:
        for level, code, message, hint in nodeprep.bridge_findings(inv, facts):
            out.append(_finding(level, code, message, hint))
    elif lab is None or lab.get("type") not in ("bridge", "OVSBridge"):
        out.append(_finding("block", "E_BRIDGE_MISSING", "Il bridge del lab '%s' non esiste." % bridge,
                            "Impostare network.managed = true per farlo creare all'installer, oppure crearlo a mano (README.it.md, Prerequisiti di rete)."))
    else:
        if bridge in facts["default_route_devices"] or lab.get("gateway"):
            out.append(_finding("block", "E_BRIDGE_PRODUCTION_ROUTE",
                                "Il bridge '%s' porta la rotta di default del nodo: non è una rete di lab isolata." % bridge,
                                "Usare un bridge dedicato al lab, senza gateway del nodo."))
        if not int(lab.get("active", 0) or 0):
            out.append(_finding("block", "E_BRIDGE_DOWN", "Il bridge '%s' non è attivo." % bridge, "Attivarlo con ifreload -a."))
        ports = str(lab.get("bridge_ports") or "").strip()
        if ports and ports != "none":
            out.append(_finding("warn", "W_BRIDGE_HAS_PORTS",
                                "Il bridge '%s' ha porte fisiche (%s): è isolato solo se quella porta non raggiunge altre reti." % (bridge, ports),
                                "Verificare a cosa è collegata la porta prima di approvare il piano. Un bridge senza porte è isolato per costruzione."))
        node_ip = _bridge_ip(lab)
        if node_ip is None or node_ip not in inv["network"]["net"]:
            out.append(_finding("block", "E_NO_LAB_ADDRESS",
                                "Il nodo non ha un indirizzo nella rete %s sul bridge '%s': non può raggiungere i guest." % (inv["network"]["cidr"], bridge),
                                "Assegnare al bridge un indirizzo della rete del lab (di norma il gateway %s)." % inv["network"]["gateway"]))

    stores = facts["storages"]
    disks = stores.get(inv["storage"]["vm_disks"])
    snip = stores.get(inv["storage"]["snippets"])
    if disks is None or "images" not in str(disks.get("content", "")).split(","):
        out.append(_finding("block", "E_STORAGE_DISKS", "Lo storage '%s' non esiste o non accetta dischi VM (content images)." % inv["storage"]["vm_disks"],
                            "Scegliere uno storage con contenuto 'images' (pvesm status)."))
    snippets_ok = snip is not None and "snippets" in str(snip.get("content", "")).split(",")
    if not snippets_ok and inv["storage"]["enable_snippets"] and snip is not None and snip.get("type") in nodeprep.SNIPPET_CAPABLE:
        pass  # the plan lists this as a change to the node
    elif not snippets_ok:
        out.append(_finding("block", "E_STORAGE_SNIPPETS", "Lo storage '%s' non accetta snippet cloud-init." % inv["storage"]["snippets"],
                            "Abilitare gli snippet: pvesm set %s --content %s,snippets"
                            % (inv["storage"]["snippets"], (snip or {}).get("content", "iso,vztmpl,backup"))))

    need_mem = need_disk = need_cores = 0
    for vm in inv["vms"]:
        state, why = ownership(vm, facts, manifest)
        vm_state = facts["guests"].get(vm["vmid"], {}).get("status")
        if state == "foreign":
            out.append(_finding("block", "E_VMID_OCCUPIED", "VMID occupato: %s." % why,
                                "Scegliere un VMID libero nell'inventario. L'installer non tocca risorse non sue."))
            continue
        if state == "free" and vm["role"] == "full-desktop" and not template_ready(vm, facts):
            out.append(_finding("warn", "W_TEMPLATE_MISSING", "Il template %d per '%s' non esiste o non è un template: questa VM verrà saltata." % (vm["template_vmid"], vm["name"]),
                                "Il resto dell'installazione Linux procede. Per Windows serve il template preparato e licenziato."))
            continue
        if state == "free":
            need_disk += vm["disk_gb"] * GIB
            if facts["ping"].get(vm["ip"]):
                out.append(_finding("block", "E_IP_IN_USE", "L'indirizzo %s risponde già al ping ma la VM '%s' non esiste ancora." % (vm["ip"], vm["name"]),
                                    "Scegliere un indirizzo libero nella rete del lab."))
        if state == "free" or vm_state != "running":
            need_mem += vm["memory_mb"] * MIB
            need_cores = max(need_cores, vm["cores"])
    tmpl_id = inv["image"].get("template_vmid")
    if tmpl_id is not None:
        tmpl = facts["guests"].get(tmpl_id)
        if tmpl is None or not tmpl["template"]:
            out.append(_finding("block", "E_TEMPLATE_MISSING", "image.template_vmid %d non è un template esistente." % tmpl_id, ""))

    reserve_mem = inv["reserve"]["node_memory_mb"] * MIB
    if need_mem and facts["memory_free"] - need_mem < reserve_mem:
        out.append(_finding("block", "E_MEMORY", "RAM libera insufficiente: servono %d MB più %d MB di riserva per il nodo, liberi %d MB."
                            % (need_mem // MIB, reserve_mem // MIB, facts["memory_free"] // MIB),
                            "Ridurre memory_mb nell'inventario o liberare RAM sul nodo."))
    if need_cores > facts["cpus"]:
        out.append(_finding("block", "E_CPU", "Una VM chiede %d core, il nodo ne ha %d." % (need_cores, facts["cpus"]), "Ridurre cores."))
    if disks is not None and need_disk and int(disks.get("avail", 0)) - need_disk < inv["reserve"]["node_disk_gb"] * GIB:
        out.append(_finding("block", "E_STORAGE_SPACE", "Spazio insufficiente su '%s': servono %d GB più %d GB di riserva, liberi %d GB."
                            % (inv["storage"]["vm_disks"], need_disk // GIB, inv["reserve"]["node_disk_gb"], int(disks.get("avail", 0)) // GIB),
                            "Ridurre disk_gb o liberare spazio."))
    if tmpl_id is None and facts["rootfs_avail"] < IMAGE_SPACE_BYTES:
        out.append(_finding("block", "E_CACHE_SPACE", "Meno di 2 GB liberi sul disco di sistema per l'immagine cloud.", "Liberare spazio o cambiare storage.image_cache."))

    if lab is not None:
        node_ip = _bridge_ip(lab)
        if node_ip is not None and str(node_ip) == inv["network"]["gateway"] and facts.get("ip_forward") == "0":
            out.append(_finding("warn", "W_NO_FORWARDING", "Il nodo è il gateway del lab ma l'inoltro IP è disattivato: i guest non avranno uscita verso Internet.",
                                "Vedi README.it.md, sezione Prerequisiti di rete (NAT del lab)."))

    if inv.get("computers"):
        comp = inv["computers"]
        lo, hi = comp["vmid_range"]
        pool = computers.names(inv)["pool"]
        for ctype in comp["types"]:
            tmpl = facts["guests"].get(ctype["template_vmid"])
            if tmpl is None or not tmpl.get("template"):
                out.append(_finding(
                    "warn", "W_COMPUTER_TEMPLATE_MISSING",
                    "Il template %d per il tipo di computer '%s' (%s) non esiste o non è un template: questo tipo non sarà disponibile."
                    % (ctype["template_vmid"], ctype["id"], ctype["label"]),
                    "Preparare il template %d su Proxmox per abilitare questo tipo di computer." % ctype["template_vmid"],
                ))
            wrong = [b for b in facts.get("template_bridges", {}).get(ctype["template_vmid"], []) if b != inv["network"]["bridge"]]
            if wrong:
                out.append(_finding(
                    "warn", "W_COMPUTER_TEMPLATE_BRIDGE",
                    "Il template %d per il tipo '%s' ha una scheda di rete sul bridge %s, non sul bridge del lab %s: Proxmox "
                    "non lo lascia clonare al controller e questo tipo non sarà disponibile."
                    % (ctype["template_vmid"], ctype["id"], ", ".join(wrong), inv["network"]["bridge"]),
                    "qm set %d --net0 virtio,bridge=%s" % (ctype["template_vmid"], inv["network"]["bridge"]),
                ))
        for vmid in sorted(facts["guests"]):
            if lo <= vmid <= hi:
                guest = facts["guests"][vmid]
                details = facts.get("guest_details", {}).get(vmid, {})
                ours, _, why = computers.computer_ownership(guest, details, manifest, (lo, hi), pool)
                if not ours:
                    out.append(_finding(
                        "block", "E_COMPUTERS_RANGE_OCCUPIED",
                        "L'intervallo VMID dei computer (%d..%d) è occupato da una risorsa estranea: %s." % (lo, hi, why),
                        "Scegliere un intervallo libero in computers.vmid_range. L'installer non tocca risorse non sue.",
                    ))
    return out


def _bridge_ip(net):
    addr = net.get("address")
    if not addr and net.get("cidr"):
        addr = str(net["cidr"]).split("/")[0]
    try:
        return ipaddress.ip_address(addr) if addr else None
    except ValueError:
        return None


def node_lab_ip(inv, facts):
    lab = facts.get("networks", {}).get(inv["network"]["bridge"])
    ip = _bridge_ip(lab) if lab else None
    if ip is None and lab is None and inv["network"]["managed"]:
        return inv["network"]["gateway"]  # the bridge the installer will create
    return str(ip) if ip else ""


def node_changes(inv, facts):
    """Changes to the node itself that this inventory asks for and that are still to do."""
    out = []
    if facts.get("hostname") != inv["node"]:
        return out
    net = inv["network"]
    if net["managed"] and net["bridge"] not in facts["networks"]:
        out.append({"kind": "bridge", "text": "CREA il bridge isolato %s (%s/%d, nessuna porta fisica) con uscita NAT verso %s. "
                    "Aggiunge un blocco marcato a /etc/network/interfaces e attiva solo il nuovo bridge."
                    % (net["bridge"], net["gateway"], net["net"].prefixlen, net["uplink"])})
    snip = facts["storages"].get(inv["storage"]["snippets"])
    if inv["storage"]["enable_snippets"] and snip is not None and "snippets" not in str(snip.get("content", "")).split(","):
        out.append({"kind": "snippets", "text": "ABILITA il contenuto 'snippets' sullo storage %s (oggi: %s)."
                    % (inv["storage"]["snippets"], snip.get("content", ""))})
    return out


def build_plan(inv, facts, manifest, findings, release):
    actions = []
    totals = {"new_vms": 0, "memory_mb": 0, "disk_gb": 0}
    blocked = any(f["level"] == "block" for f in findings)
    if facts["hostname"] == inv["node"]:
        for vm in inv["vms"]:
            state, _ = ownership(vm, facts, manifest)
            status = facts["guests"].get(vm["vmid"], {}).get("status", "")
            if state == "free" and vm["role"] == "full-desktop" and not template_ready(vm, facts):
                actions.append({"verb": "skip", "vmid": vm["vmid"], "name": vm["name"], "role": vm["role"], "ip": vm["ip"],
                                "cores": vm["cores"], "memory_mb": vm["memory_mb"], "disk_gb": vm["disk_gb"], "current": "template assente"})
                continue
            if state == "free":
                verb = "clone" if vm["role"] == "full-desktop" else "create"
                totals["new_vms"] += 1
                totals["memory_mb"] += vm["memory_mb"]
                totals["disk_gb"] += vm["disk_gb"]
            elif state == "owned":
                verb = "reuse" if status == "running" else "repair"
            else:
                verb = "blocked"
            actions.append({"verb": verb, "vmid": vm["vmid"], "name": vm["name"], "role": vm["role"], "ip": vm["ip"],
                            "cores": vm["cores"], "memory_mb": vm["memory_mb"], "disk_gb": vm["disk_gb"], "current": status})
    comp_plan = computers.plan_summary(inv, facts) if (inv.get("computers") and facts["hostname"] == inv["node"]) else None
    seed = {
        "release": release,
        "inventory": inv_mod.normalized(inv),
        "node": facts["hostname"], "cluster": facts["cluster"], "pve": facts["pve_version"],
        "deployment_id": (manifest or {}).get("deployment_id", ""),
        "actions": [(a["verb"], a["vmid"]) for a in actions],
        "node_changes": [c["kind"] for c in node_changes(inv, facts)],
        "blocks": sorted(f["code"] for f in findings if f["level"] == "block"),
    }
    if comp_plan is not None:
        seed["computers"] = comp_plan["digest_seed"]
    plan_id = hashlib.sha256(json.dumps(seed, sort_keys=True).encode()).hexdigest()[:16]
    plan = {"plan_id": plan_id, "blocked": blocked, "actions": actions, "totals": totals, "findings": findings,
            "node_changes": node_changes(inv, facts),
            "node": facts["hostname"], "pve": facts.get("pve_version_raw", ""), "release": release,
            "bridge": inv["network"]["bridge"], "cidr": inv["network"]["cidr"],
            "storage": inv["storage"]["vm_disks"], "node_lab_ip": node_lab_ip(inv, facts)}
    if comp_plan is not None:
        plan["computers"] = comp_plan
    return plan


VERB_IT = {"skip": "SALTA", "create": "CREA", "clone": "CLONA", "reuse": "RIUSA", "repair": "RIPARA", "blocked": "BLOCCATA"}
ROLE_IT = {"app": "VM applicazione", "service": "VM di servizio", "diagnostic": "VM diagnostica (usa e getta)", "full-desktop": "VM desktop completo"}


def render_plan(plan, simulated=False):
    lines = []
    if simulated:
        lines.append("*** SIMULAZIONE: nessun nodo Proxmox reale viene letto o modificato ***")
    lines.append("Piano di installazione  [id piano: %s]" % plan["plan_id"])
    lines.append("  Nodo: %s   (%s)" % (plan["node"], plan["pve"]))
    lines.append("  Rilascio: %s" % plan["release"])
    lines.append("  Rete del lab: bridge %s, %s   Storage dischi: %s" % (plan["bridge"], plan["cidr"], plan["storage"]))
    if plan.get("node_changes"):
        lines.append("")
        lines.append("Modifiche al nodo (richieste dall'inventario, annullabili con rollback --mode purge):")
        for change in plan["node_changes"]:
            lines.append("  * %s" % change["text"])
    if plan.get("computers"):
        lines.append("")
        lines.append("Computer su richiesta (controller sul nodo, porta %d su %s):"
                     % (plan["computers"]["info"]["port"], plan["computers"]["info"]["host"]))
        for line in plan["computers"]["lines"]:
            lines.append("  * %s" % line)
    lines.append("")
    lines.append("Risorse Proxmox (tipo: macchina virtuale QEMU):")
    for a in plan["actions"]:
        lines.append("  [%-7s] VM %-6d %-16s %-30s %s  %d core, %d MB RAM, %d GB disco%s"
                     % (VERB_IT[a["verb"]], a["vmid"], a["name"], ROLE_IT[a["role"]], a["ip"] or "(IP dal template)",
                        a["cores"], a["memory_mb"], a["disk_gb"], ("  stato attuale: " + a["current"]) if a["current"] else ""))
    t = plan["totals"]
    lines.append("")
    lines.append("Stima nuove risorse: %d VM, %d MB RAM, %d GB disco, più circa 1 GB per l'immagine cloud." % (t["new_vms"], t["memory_mb"], t["disk_gb"]))
    lines.append("Dentro la VM applicazione: Docker, backend, dashboard, endpoint agenti e un desktop di prova (container, non VM).")
    blocks = [f for f in plan["findings"] if f["level"] == "block"]
    warns = [f for f in plan["findings"] if f["level"] == "warn"]
    if warns:
        lines.append("")
        lines.append("Avvisi:")
        for f in warns:
            lines.append("  ! %s  %s" % (f["code"], f["message"]))
            if f["hint"]:
                lines.append("      -> %s" % f["hint"])
    lines.append("")
    if blocks:
        lines.append("BLOCCATO: nessuna modifica verrà eseguita.")
        for f in blocks:
            lines.append("  x %s  %s" % (f["code"], f["message"]))
            if f["hint"]:
                lines.append("      -> %s" % f["hint"])
    else:
        lines.append("Esito: il piano è eseguibile. Questo comando non ha modificato nulla.")
    return "\n".join(lines)
