"""Optional changes to the node itself, done only when the inventory asks for them.

- An isolated lab bridge with outbound NAT (network.managed = true).
- The 'snippets' content type on a storage (storage.enable_snippets = true).

Both are shown in the plan, journaled, and undone by a full rollback. The
existing interfaces of the node are never touched: the installer adds one
marked block to /etc/network/interfaces and brings up only the new bridge.
"""

import hashlib
import ipaddress
import os
import re
import shutil
import time

from .errors import ProvisionFailed
from .state import write_private

SNIPPET_CAPABLE = ("dir", "nfs", "cifs", "cephfs", "glusterfs", "btrfs")
PRIVATE_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10")


def replace_file(path, text):
    """Replace a system file in one step, keeping its mode. A crash never leaves a half-written file."""
    tmp = "%s.pal-tmp-%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    try:
        shutil.copymode(path, tmp)
    except OSError:
        pass
    os.replace(tmp, path)


def markers(deployment):
    return ("# BEGIN proxmox-agent-lab %s (blocco gestito dall'installer: non modificare)" % deployment,
            "# END proxmox-agent-lab %s" % deployment)


def helper_path(runner, deployment):
    return os.path.join(runner.sbin_dir, "pal-lab-net-%s" % deployment)


def bridge_block(inv, helper):
    net = inv["network"]
    begin, end = markers(inv["deployment"])
    return "\n".join([
        begin,
        "auto %s" % net["bridge"],
        "iface %s inet static" % net["bridge"],
        "\taddress %s/%d" % (net["gateway"], net["net"].prefixlen),
        "\tbridge-ports none",
        "\tbridge-stp off",
        "\tbridge-fd 0",
        "\tpost-up %s up" % helper,
        "\tpost-down %s down" % helper,
        end,
        "",
    ])


def helper_script(inv):
    net = inv["network"]
    return """#!/bin/sh
# Managed by proxmox-agent-lab (%(deployment)s). NAT and isolation for the lab bridge %(bridge)s.
# Lab guests reach the Internet through %(uplink)s. They reach neither this node nor private networks.
BR=%(bridge)s
UP=%(uplink)s
NET=%(cidr)s
ACTION="$1"
# On "up" any failure stops the script: a bridge without NAT or without isolation must not report success.
[ "$ACTION" = up ] && set -e
rule() {
  table="$1"
  shift
  if [ "$ACTION" = up ]; then
    iptables -w 5 -t "$table" -C "$@" 2>/dev/null || iptables -w 5 -t "$table" -I "$@"
  else
    iptables -w 5 -t "$table" -D "$@" 2>/dev/null || true
  fi
}
if [ "$ACTION" = up ]; then
  echo 1 >"/proc/sys/net/ipv4/conf/$BR/forwarding"
  echo 1 >"/proc/sys/net/ipv4/conf/$UP/forwarding"
fi
rule nat POSTROUTING -s "$NET" -o "$UP" -j MASQUERADE
rule filter INPUT -i "$BR" -m conntrack --ctstate NEW -j DROP
rule filter FORWARD -i "$UP" -o "$BR" -m conntrack --ctstate NEW -j DROP
for dst in %(private)s; do
  rule filter FORWARD -i "$BR" -d "$dst" -j REJECT
done
""" % {"deployment": inv["deployment"], "bridge": net["bridge"], "uplink": net["uplink"], "cidr": net["cidr"], "private": " ".join(PRIVATE_NETS)}


def bridge_findings(inv, facts):
    """Checks for creating the bridge. Return a list of (level, code, message, hint)."""
    out = []
    net = inv["network"]
    if facts.get("network_pending"):
        out.append(("block", "E_NETWORK_PENDING", "Sul nodo ci sono modifiche di rete non applicate (/etc/network/interfaces.new).",
                    "Fermarsi: farle controllare da chi le ha preparate. Applicarle alla cieca può scollegare il nodo. Poi ripetere."))
    if net["uplink"] not in facts["networks"]:
        out.append(("block", "E_UPLINK_MISSING", "L'interfaccia di uscita '%s' non esiste su questo nodo." % net["uplink"],
                    "Correggere network.uplink (di norma il bridge di gestione)."))
    for iface, info in facts["networks"].items():
        cidr = info.get("cidr")
        if not cidr:
            continue
        try:
            other = ipaddress.ip_interface(cidr).network
        except ValueError:
            continue
        if other.overlaps(net["net"]):
            out.append(("block", "E_CIDR_OVERLAP", "La rete del lab %s si sovrappone a %s (%s) già presente sul nodo." % (net["cidr"], iface, cidr),
                        "Scegliere un'altra rete per il lab, per esempio 10.78.0.0/24."))
    if re.search(r"^iface %s\b" % re.escape(net["bridge"]), facts.get("interfaces_text", ""), re.M):
        out.append(("block", "E_BRIDGE_DEFINED", "'%s' è già definito in /etc/network/interfaces ma non è attivo." % net["bridge"],
                    "Attivarlo (ifup %s) oppure scegliere un altro nome." % net["bridge"]))
    return out


def create_bridge(pve, inv, state, manifest, journal):
    """Add the marked block, bring up only the new bridge, and verify it."""
    runner = pve.r
    net = inv["network"]
    path = runner.interfaces_path
    helper = helper_path(runner, inv["deployment"])
    begin, _ = markers(inv["deployment"])
    with open(path, "r", encoding="utf-8") as fh:
        original = fh.read()
    if begin in original:
        raise ProvisionFailed("Il blocco di rete del lab esiste già in %s ma il bridge %s non è attivo." % (path, net["bridge"]),
                              hint="Provare: ifup %s. Se fallisce, eseguire 'rollback --mode purge' e ripetere." % net["bridge"])
    backup = "%s.pal-backup-%s" % (path, time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    journal("node_bridge", "intent", target=net["bridge"], backup=backup)
    shutil.copy2(path, backup)
    os.makedirs(os.path.dirname(helper), exist_ok=True)
    script = helper_script(inv)
    with open(helper, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(script)
    os.chmod(helper, 0o755)
    manifest["node_changes"] = [c for c in manifest.get("node_changes", []) if c.get("kind") != "bridge"]
    block = bridge_block(inv, helper)
    manifest["node_changes"].append({"kind": "bridge", "bridge": net["bridge"], "interfaces": path, "helper": helper, "backup": backup,
                                     "deployment": inv["deployment"], "block_sha256": hashlib.sha256(block.strip().encode()).hexdigest(),
                                     "helper_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest()})
    state.save(manifest)
    replace_file(path, original.rstrip("\n") + "\n\n" + block)
    res = runner.run(["ifup", net["bridge"]], timeout=60)
    live = {n["iface"]: n for n in pve.networks(inv["node"])}
    ok = res.ok and net["bridge"] in live and str(live[net["bridge"]].get("address", "")) == net["gateway"]
    if not ok:
        runner.run(["ifdown", net["bridge"]], timeout=60)
        replace_file(path, original)
        if os.path.isfile(helper):
            os.unlink(helper)
        manifest["node_changes"] = [c for c in manifest["node_changes"] if c.get("kind") != "bridge"]
        state.save(manifest)
        journal("node_bridge", "failed", target=net["bridge"], note=(res.err or res.out).strip()[:200])
        raise ProvisionFailed("Creazione del bridge %s non riuscita: %s" % (net["bridge"], (res.err or res.out).strip()[:300] or "il bridge non risulta attivo"),
                              hint="Il file %s è stato ripristinato dalla copia %s. Le altre interfacce non sono state toccate." % (path, backup))
    journal("node_bridge", "done", target=net["bridge"])


def remove_bridge(pve, change):
    """Undo create_bridge. Return an error text, or '' on success."""
    runner = pve.r
    path = change["interfaces"]
    begin, end = markers(change.get("deployment", ""))
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
        # Whole lines only ("lab" must not match "lab2"), and the text between them must be byte for byte
        # what this installation wrote. Anything else means someone changed it: hands off.
        block = re.search(r"(?:\n*)(^%s$\n.*?^%s$)\n?" % (re.escape(begin), re.escape(end)), text, re.S | re.M)
        same = (block is not None and block.group(1).count("# BEGIN proxmox-agent-lab") == 1 and bool(change.get("block_sha256"))
                and hashlib.sha256(block.group(1).strip().encode()).hexdigest() == change["block_sha256"])
        if not same:
            # The stanza is no longer the one this installation wrote. Leave the interface and the file alone.
            return ("il blocco di rete di questa installazione non è più in %s (file riscritto, per esempio dalla GUI): "
                    "il bridge %s non è stato toccato, rimuoverlo a mano se non serve" % (path, change["bridge"]))
        res = runner.run(["ifdown", change["bridge"]], timeout=60)
        cleaned = text[:block.start()] + "\n" + text[block.end():]
        replace_file(path, cleaned.rstrip("\n") + "\n")
        leftover = ""
        if os.path.isfile(change["helper"]):
            with open(change["helper"], "rb") as fh:
                unchanged = bool(change.get("helper_sha256")) and hashlib.sha256(fh.read()).hexdigest() == change["helper_sha256"]
            if unchanged:
                os.unlink(change["helper"])
            else:
                leftover = "lo script %s è stato modificato dopo l'installazione: lasciato al suo posto" % change["helper"]
        if leftover:
            return leftover
    except OSError as err:
        return "ripristino di %s non riuscito: %s" % (path, err)
    return "" if res.ok else "ifdown %s: %s" % (change["bridge"], (res.err or res.out).strip()[:200])


def enable_snippets(pve, inv, state, manifest, journal, storage):
    name = inv["storage"]["snippets"]
    before = str(storage.get("content", ""))
    wanted = ",".join([c for c in before.split(",") if c] + ["snippets"])
    journal("node_snippets", "intent", target=name, before=before)
    manifest["node_changes"] = [c for c in manifest.get("node_changes", []) if c.get("kind") != "snippets"]
    manifest["node_changes"].append({"kind": "snippets", "storage": name, "content_before": before})
    state.save(manifest)
    res = pve.r.run(["pvesm", "set", name, "--content", wanted], timeout=60)
    if not res.ok:
        manifest["node_changes"] = [c for c in manifest["node_changes"] if c.get("kind") != "snippets"]
        state.save(manifest)
        journal("node_snippets", "failed", target=name)
        raise ProvisionFailed("Impossibile abilitare gli snippet sullo storage %s: %s" % (name, (res.err or res.out).strip()[:200]))
    journal("node_snippets", "done", target=name)


def disable_snippets(pve, change, node):
    """Take back only what was added. Other changes an administrator made to the list since then stay."""
    store = {s["storage"]: s for s in pve.storages(node)}.get(change["storage"])
    if store is None:
        return ""
    current = [c for c in str(store.get("content", "")).split(",") if c]
    if "snippets" not in current or "snippets" in change["content_before"].split(","):
        return ""
    wanted = ",".join(c for c in current if c != "snippets")
    res = pve.r.run(["pvesm", "set", change["storage"], "--content", wanted], timeout=60)
    return "" if res.ok else "pvesm set %s: %s" % (change["storage"], (res.err or res.out).strip()[:200])


def write_state_note(state, text):
    write_private(os.path.join(state.dir, "node-changes.txt"), text)
