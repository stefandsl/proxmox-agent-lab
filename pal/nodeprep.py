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
import uuid

from .errors import ProvisionFailed
from .computers import GUEST_PORT
from .state import owned_state, unlink_owned, write_owned, write_private

SNIPPET_CAPABLE = ("dir", "nfs", "cifs", "cephfs", "glusterfs", "btrfs")
PRIVATE_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10")


class FileChanged(Exception):
    """The system file is no longer the text that was read: someone else wrote to it meanwhile."""


def replace_file(path, text, expect):
    """Replace a system file in one step, keeping its mode. A crash never leaves a half-written file.

    `expect` is the text that was read before. If the file holds anything else now, nothing is written:
    a change made by an administrator in the meantime is never overwritten.
    """
    tmp = "%s.pal-tmp-%s" % (path, uuid.uuid4().hex)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        with open(path, "r", encoding="utf-8") as fh:
            if fh.read() != expect:
                raise FileChanged(path)
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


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
""" % {"deployment": inv["deployment"], "bridge": net["bridge"], "uplink": net["uplink"], "cidr": net["cidr"], "private": " ".join(PRIVATE_NETS)} + _guest_rule(inv)


def _guest_rule(inv):
    """With computers on demand, the VMs on the lab bridge reach the console's guest channel on the app VM.
    Inserted last, so it sits above the REJECT rules (they matter only where bridged traffic passes iptables)."""
    line = 'filter FORWARD -i "$BR" -o "$BR" -d %s -p tcp --dport %d -j ACCEPT' % (inv["vms"][0]["ip"], GUEST_PORT)
    if not inv.get("computers"):
        # "up" only inserts rules: a guest rule from a run with computers on would stay. Remove it explicitly
        # (review round 3, #5).
        return ('# Computers on demand are off: no guest channel rule.\n'
                'iptables -w 5 -t %s -D %s 2>/dev/null || true\n' % tuple(line.split(" ", 1)))
    return ('# Computers on demand: the guest agents reach the guest channel of the app VM, and nothing else of it.\n'
            'rule %s\n' % line)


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
    script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    manifest["node_changes"] = [c for c in manifest.get("node_changes", []) if c.get("kind") != "bridge"]
    block = bridge_block(inv, helper)
    with_block = original.rstrip("\n") + "\n\n" + block
    # The record is saved before anything is written, so every file on disk is one that the record names.
    manifest["node_changes"].append({"kind": "bridge", "bridge": net["bridge"], "interfaces": path, "helper": helper, "backup": backup,
                                     "deployment": inv["deployment"], "block_sha256": hashlib.sha256(block.strip().encode()).hexdigest(),
                                     "helper_sha256": script_sha})
    state.save(manifest)

    def forget(note, message, hint):
        manifest["node_changes"] = [c for c in manifest["node_changes"] if c.get("kind") != "bridge"]
        state.save(manifest)
        journal("node_bridge", "failed", target=net["bridge"], note=note[:200])
        raise ProvisionFailed(message, hint=hint)

    # The helper runs as root at every ifup and ifdown. It is created only when the name is free, or kept
    # when it already holds exactly this text. A different file under this name is never overwritten.
    made = write_owned(helper, script, mode=0o755)
    if made == "foreign":
        forget("helper name taken", "Il file %s esiste già e non è stato scritto da questa installazione: non viene sovrascritto." % helper,
               "Controllare chi lo ha creato. Se non serve, spostarlo altrove e ripetere. Nessuna interfaccia è stata toccata.")
    try:
        replace_file(path, with_block, expect=original)
    except FileChanged:
        if made == "created":
            unlink_owned(helper, [script_sha])
        forget("interfaces file changed", "Il file %s è stato modificato da qualcun altro durante l'installazione: non è stato toccato." % path,
               "Attendere che la modifica di rete in corso sia conclusa, poi ripetere.")
    res = runner.run(["ifup", net["bridge"]], timeout=60)
    live = {n["iface"]: n for n in pve.networks(inv["node"])}
    ok = res.ok and net["bridge"] in live and str(live[net["bridge"]].get("address", "")) == net["gateway"]
    if not ok:
        runner.run(["ifdown", net["bridge"]], timeout=60)
        why = (res.err or res.out).strip()[:300] or "il bridge non risulta attivo"
        try:
            replace_file(path, original, expect=with_block)
        except FileChanged:
            # Keep the record: a later 'rollback --mode purge' can still find and judge the block.
            journal("node_bridge", "failed", target=net["bridge"], note="interfaces file changed during restore")
            raise ProvisionFailed("Creazione del bridge %s non riuscita: %s" % (net["bridge"], why),
                                  hint="Il file %s è stato modificato da qualcun altro nel frattempo e non è stato ripristinato. "
                                       "Confrontarlo con la copia %s." % (path, backup))
        if made == "created":
            unlink_owned(helper, [script_sha])
        forget(why, "Creazione del bridge %s non riuscita: %s" % (net["bridge"], why),
               "Il file %s è stato ripristinato dalla copia %s. Le altre interfacce non sono state toccate." % (path, backup))
    journal("node_bridge", "done", target=net["bridge"])


def refresh_bridge_helper(pve, inv, state, manifest, journal):
    """A bridge made by an earlier release keeps its old helper, so new rules (the guest channel of 0.1.6) would never
    reach it (outside review round 2, finding 3). Rewrite the helper when it still holds a text this installation
    wrote, then apply its rules to the live bridge with "up": every rule is checked first and inserted only when
    missing, so the bridge never goes down. Return "unchanged", "updated" or raise ProvisionFailed."""
    change = next((c for c in manifest.get("node_changes", []) if c.get("kind") == "bridge"
                   and c.get("bridge") == inv["network"]["bridge"]), None)
    if change is None:
        return "unchanged"  # not a bridge this installation made
    script = helper_script(inv)
    wanted = hashlib.sha256(script.encode("utf-8")).hexdigest()
    if (change.get("helper_sha256") == wanted and not change.get("helper_apply_pending")
            and owned_state(change["helper"], [wanted]) == "same"):
        return "unchanged"
    ours = [change.get("helper_sha256")] + list(change.get("helper_earlier_sha256", []))
    journal("node_bridge_helper", "intent", target=change["helper"])
    earlier = [d for d in dict.fromkeys(ours) if d and d != wanted]
    before = (change.get("helper_sha256"), change.get("helper_earlier_sha256"))
    # The record names the new text before the file changes: after a crash the file is one the record knows.
    change["helper_earlier_sha256"] = earlier
    change["helper_sha256"] = wanted
    change["helper_apply_pending"] = True  # cleared only after "up" succeeds (review round 3, #3)
    state.save(manifest)
    made = write_owned(change["helper"], script, accepted=earlier, mode=0o755)
    if made == "foreign":
        change["helper_sha256"] = before[0]
        change.pop("helper_apply_pending", None)
        if before[1] is None:
            change.pop("helper_earlier_sha256", None)
        else:
            change["helper_earlier_sha256"] = before[1]
        state.save(manifest)
        journal("node_bridge_helper", "failed", target=change["helper"])
        raise ProvisionFailed("Lo script %s è stato modificato dopo l'installazione: non viene sovrascritto né eseguito." % change["helper"],
                              hint="Controllare lo script. Senza l'aggiornamento i computer non raggiungono il canale ospite.")
    res = pve.r.run([change["helper"], "up"], timeout=60)
    if not res.ok:
        journal("node_bridge_helper", "failed", target=change["helper"])
        raise ProvisionFailed("Applicazione delle regole del bridge %s fallita: %s" % (change["bridge"], (res.err or res.out).strip()[:200]),
                              hint="Il bridge resta attivo con le regole di prima. Rieseguire install dopo la correzione.")
    change.pop("helper_apply_pending", None)
    state.save(manifest)
    journal("node_bridge_helper", "done", target=change["helper"])
    return "updated"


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
        # ifdown runs the helper as root (post-down). Check the helper BEFORE that: a helper that is not the
        # text this installation wrote is never executed by the installer. Bridge and file stay as they are.
        ours = [change.get("helper_sha256")] + list(change.get("helper_earlier_sha256", []))  # review round 3, #4
        if owned_state(change["helper"], ours) == "changed":
            return ("lo script %s è stato modificato dopo l'installazione: lasciato al suo posto e non eseguito. "
                    "Il bridge %s e il suo blocco in %s non sono stati toccati: controllare lo script, poi rimuoverli a mano"
                    % (change["helper"], change["bridge"], path))
        res = runner.run(["ifdown", change["bridge"]], timeout=60)
        cleaned = text[:block.start()] + "\n" + text[block.end():]
        try:
            replace_file(path, cleaned.rstrip("\n") + "\n", expect=text)
        except FileChanged:
            return ("il file %s è stato modificato da qualcun altro durante il rollback: non è stato toccato. "
                    "Il blocco del bridge %s è ancora lì: rimuoverlo a mano" % (path, change["bridge"]))
        if unlink_owned(change["helper"], ours) == "changed":
            return "lo script %s è stato modificato dopo l'installazione: lasciato al suo posto" % change["helper"]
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
