"""Day-two operations: rollback, status, diagnosis, credentials and the handover text."""

import hashlib
import os
import re
import shlex
import shutil
import time

from . import computers, nodeprep, preflight
from .errors import BadInput, Blocked, PalError, RollbackIncomplete
from .provision import CMD_ACCEPTANCE, CMD_CREDENTIALS, CMD_HEALTH, Installer
from .state import unlink_owned

RESOURCE_TYPE_VM = "VM Proxmox (QEMU)"
RESOURCE_TYPE_DESKTOP = "desktop in container (Docker, dentro la VM applicazione)"


def _shell(pve, inv, state, release="", lock=None):
    helper = Installer(pve, inv, state, release, lock or {}, "")
    helper.manifest = state.load()
    helper.installer_key = os.path.join(state.keys_dir, "installer_ed25519")
    return helper


# ------------------------------------------------------------------ rollback
FIRST_CONTROLLER_TLS = (0, 1, 6)


def speaks_controller_tls(release, recorded=()):
    """True when the console of that release reaches the controller over pinned TLS: recorded by an install, or a
    release id ("<version>+<ref>") of 0.1.6 or later, which installed before the record existed (review round 3, #6)."""
    if release in recorded:
        return True
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:\+|$)", str(release or ""))
    return bool(match) and tuple(int(x) for x in match.groups()) >= FIRST_CONTROLLER_TLS


def rollback_plan(inv, state, facts, mode):
    """List exactly what a rollback would touch. Nothing is changed here."""
    manifest = state.load()
    if manifest is None:
        raise BadInput("Nessuno stato per l'installazione '%s' in %s." % (inv["deployment"], state.root))
    runs = [r for r in manifest.get("runs", []) if r.get("result") != "running"]
    last = runs[-1] if runs else None
    objects, notes = [], []
    refused = False

    def vm_object(entry, reason):
        vm = {"vmid": entry["vmid"]}
        owner, why = preflight.ownership(vm, facts, manifest)
        return {"kind": "vm", "vmid": entry["vmid"], "name": entry.get("name", ""), "role": entry.get("role", ""),
                "owner": owner, "why": why, "user_data": not entry.get("disposable", False), "reason": reason,
                "status": facts.get("guests", {}).get(entry["vmid"], {}).get("status", "assente")}

    entries = sorted(manifest.get("vms", {}).values(), key=lambda e: e["vmid"])
    if mode == "disposable":
        objects = [vm_object(e, "VM usa e getta") for e in entries if e.get("disposable")]
    elif mode == "purge":
        comp_change = next((c for c in manifest.get("node_changes", []) if c.get("kind") == "computers"), None)
        comp_vms = []
        if comp_change or inv.get("computers"):
            vmid_range = comp_change.get("vmid_range") if comp_change else inv["computers"]["vmid_range"]
            pool = comp_change.get("pool") if comp_change else computers.names(inv)["pool"]
            for vmid in sorted(facts.get("guests", {})):
                guest = facts["guests"][vmid]
                details = facts.get("guest_details", {}).get(vmid, {})
                ours, cid, _ = computers.computer_ownership(guest, details, manifest, vmid_range, pool)
                if ours:
                    comp_vms.append({
                        "kind": "computer-vm", "vmid": vmid, "name": guest.get("name", ""),
                        "computer_id": cid, "pool": pool, "vmid_range": list(vmid_range),
                        "owner": "owned", "why": "", "user_data": True,
                        "reason": "computer su richiesta (rimozione completa)",
                        "status": guest.get("status", "assente"),
                    })
        objects = list(comp_vms)
        if comp_change:
            objects.append({
                "kind": "node-computers", "change": comp_change, "user_data": False, "owner": "owned",
                "reason": "controller computer su richiesta (unità %s, pool %s, utente %s, ruoli, ACL, firewall)"
                % (comp_change["unit"], comp_change["pool"], comp_change["user"]),
            })
        objects.extend(vm_object(e, "rimozione completa") for e in entries)
    elif mode == "last":
        if last is None:
            notes.append("Nessuna esecuzione conclusa da annullare.")
        else:
            created = set(last.get("created", []))
            objects = [vm_object(e, "creata dall'ultima esecuzione %s" % last["run_id"]) for e in entries if e["vmid"] in created]
            prev = last.get("previous_release")
            tls = manifest.get("controller_tls_releases", [])
            if not created and prev and prev != last.get("release") and last.get("result") == "ok":
                if tls and not speaks_controller_tls(prev, tls):
                    # The node controller now speaks pinned HTTPS; the console of that release cannot reach it, so
                    # computers on demand would go offline while the rollback reports success (review round 2, finding 4).
                    notes.append("Ritorno al rilascio %s non disponibile: la sua console non parla con il controller dei computer "
                                 "su richiesta in HTTPS. Per tornare a %s, rieseguire il comando 'install' di quel rilascio." % (prev, prev))
                    refused = True
                else:
                    objects.append({"kind": "release", "from": last.get("release"), "to": prev, "user_data": False,
                                    "reason": "ritorno al rilascio precedente", "owner": "owned"})
            if not objects and not notes:
                notes.append("L'ultima esecuzione non ha creato risorse e non ha cambiato rilascio: niente da annullare.")
    else:
        raise BadInput("Modalita di rollback sconosciuta: %s" % mode)
    if mode == "purge":
        for change in manifest.get("node_changes", []):
            if change["kind"] == "bridge":
                objects.append({"kind": "node-bridge", "change": change, "user_data": False, "owner": "owned",
                                "reason": "bridge %s creato dall'installer (blocco in %s)" % (change["bridge"], change["interfaces"])})
            elif change["kind"] == "snippets":
                objects.append({"kind": "node-snippets", "change": change, "user_data": False, "owner": "owned",
                                "reason": "contenuto 'snippets' abilitato dall'installer sullo storage %s" % change["storage"]})
    vmids = {o["vmid"] for o in objects if o["kind"] == "vm"}
    for item in manifest.get("files", []):
        if item.get("vmid") in vmids:
            objects.append({"kind": "file", "path": item["path"], "vmid": item["vmid"], "user_data": False, "owner": "owned",
                            "sha256": item.get("sha256", ""), "earlier_sha256": list(item.get("earlier_sha256", [])),
                            "reason": "snippet cloud-init della VM %d" % item["vmid"]})
    return {"mode": mode, "objects": objects, "notes": notes, "last_run": (last or {}).get("run_id"), "refused": refused}


def rollback_id(plan):
    """Short digest of exactly what a rollback would touch. The operator passes it back to apply."""
    import json
    return hashlib.sha256(json.dumps([plan["mode"], plan["objects"], plan["notes"]], sort_keys=True, default=str).encode()).hexdigest()[:12]


def render_rollback(plan, simulated=False):
    title = {"last": "ANNULLA L'ULTIMA MODIFICA", "disposable": "RIMUOVI LE VM USA E GETTA", "purge": "RIMOZIONE COMPLETA (cancella i dati)"}[plan["mode"]]
    lines = ["*** SIMULAZIONE ***"] if simulated else []
    lines.append("Anteprima rollback: %s" % title)
    for note in plan["notes"]:
        lines.append("  %s" % note)
    for obj in plan["objects"]:
        data = "CONTIENE DATI UTENTE" if obj.get("user_data") else "nessun dato utente"
        if obj["kind"] == "vm":
            mark = "" if obj["owner"] == "owned" else "   [NON TOCCATA: %s]" % (obj["why"] or "risorsa assente")
            lines.append("  - %s %d '%s' (%s, stato %s): %s. Motivo: %s%s"
                         % (RESOURCE_TYPE_VM, obj["vmid"], obj["name"], obj["role"], obj["status"], data, obj["reason"], mark))
        elif obj["kind"] == "computer-vm":
            lines.append("  - %s %d '%s' (computer su richiesta '%s', stato %s): %s. Motivo: %s"
                         % (RESOURCE_TYPE_VM, obj["vmid"], obj["name"], obj.get("computer_id", ""), obj["status"], data, obj["reason"]))
        elif obj["kind"] == "file":
            lines.append("  - file %s (%s)" % (obj["path"], obj["reason"]))
        elif obj["kind"].startswith("node-"):
            lines.append("  - nodo: %s" % obj["reason"])
        else:
            lines.append("  - rilascio dello stack: da %s a %s (i dati dei desktop restano)" % (obj["from"], obj["to"]))
    if not plan["objects"]:
        lines.append("  Nessun oggetto verrebbe modificato.")
    lines.append("Le risorse non elencate qui non vengono toccate.")
    return "\n".join(lines)


def rollback_apply(pve, inv, state, plan, erase_user_data, run_id):
    manifest = state.load()
    node = inv["node"]
    holds_data = [o for o in plan["objects"] if o.get("user_data") and o["kind"] in ("vm", "computer-vm") and o["owner"] == "owned"]
    if holds_data and not erase_user_data:
        names = ", ".join("%d %s" % (o["vmid"], o["name"]) for o in holds_data)
        raise Blocked("Questo rollback cancellerebbe dati utente (%s)." % names,
                      hint="Per confermare la cancellazione definitiva aggiungere --erase-user-data. Per salvare prima i file usare 'Esporta' nella dashboard.")
    failures, removed, vm_gone = [], [], set()
    for obj in plan["objects"]:
        try:
            if obj["kind"] == "computer-vm":
                state_check, problem = _computer_not_ours_anymore(pve, node, obj, manifest)
                if state_check == "absent":
                    removed.append(obj)
                    continue
                if problem:
                    failures.append(problem)
                    continue
                state.journal(run_id, "computer_destroy", "intent", target=str(obj["vmid"]))
                if pve.vm_status(node, obj["vmid"]) == "running":
                    pve.qm("stop", obj["vmid"], timeout=180)
                    state_check, problem = _computer_not_ours_anymore(pve, node, obj, manifest)
                    if state_check == "absent":
                        state.journal(run_id, "computer_destroy", "done", target=str(obj["vmid"]))
                        removed.append(obj)
                        continue
                    if problem:
                        failures.append(problem)
                        state.journal(run_id, "computer_destroy", "abandoned", target=str(obj["vmid"]), note="identity changed")
                        continue
                pve.qm("destroy", obj["vmid"], "--purge", 1, timeout=600)
                state.journal(run_id, "computer_destroy", "done", target=str(obj["vmid"]))
                manifest.setdefault("removed", []).append({"vmid": obj["vmid"], "name": obj["name"], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
                removed.append(obj)
            elif obj["kind"] == "node-computers":
                problems = computers.remove_computers(pve, obj["change"])
                if problems:
                    failures.extend(problems)
                else:
                    manifest["node_changes"] = [c for c in manifest.get("node_changes", []) if c != obj["change"]]
                    removed.append(obj)
            elif obj["kind"] == "vm":
                if obj["owner"] == "free":
                    vm_gone.add(obj["vmid"])
                    removed.append(obj)
                    manifest["vms"].pop(str(obj["vmid"]), None)
                    continue
                if obj["owner"] != "owned":
                    failures.append("VM %d non verificata come nostra: lasciata intatta (%s)" % (obj["vmid"], obj["why"]))
                    continue
                # Look again before touching it: the VM must still carry this installation's identity.
                problem = _not_ours_anymore(pve, node, obj, manifest)
                if problem:
                    failures.append(problem)
                    continue
                state.journal(run_id, "vm_destroy", "intent", target=str(obj["vmid"]))
                if pve.vm_status(node, obj["vmid"]) == "running":
                    pve.qm("stop", obj["vmid"], timeout=180)
                    # Stopping takes time. Check once more, immediately before the destroy.
                    problem = _not_ours_anymore(pve, node, obj, manifest)
                    if problem:
                        failures.append(problem)
                        state.journal(run_id, "vm_destroy", "abandoned", target=str(obj["vmid"]), note="identity changed")
                        continue
                pve.qm("destroy", obj["vmid"], "--purge", 1, timeout=600)
                state.journal(run_id, "vm_destroy", "done", target=str(obj["vmid"]))
                vm_gone.add(obj["vmid"])
                manifest["vms"].pop(str(obj["vmid"]), None)
                manifest.setdefault("removed", []).append({"vmid": obj["vmid"], "name": obj["name"], "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
                removed.append(obj)
            elif obj["kind"] == "file":
                if obj.get("vmid") not in vm_gone:
                    continue  # its VM is still there: the snippet stays with it
                # Removed only when the content is content this installation wrote. The file is opened without
                # following a link, and the file that is removed is the file that was hashed.
                if unlink_owned(obj["path"], [obj.get("sha256")] + list(obj.get("earlier_sha256", []))) == "changed":
                    failures.append("il file %s non è più quello scritto dall'installer: lasciato al suo posto" % obj["path"])
                    continue
                manifest["files"] = [f for f in manifest["files"] if f.get("path") != obj["path"]]
                removed.append(obj)
            elif obj["kind"] in ("node-bridge", "node-snippets"):
                if obj["kind"] == "node-bridge":
                    problem = nodeprep.remove_bridge(pve, dict(obj["change"], deployment=obj["change"].get("deployment", inv["deployment"])))
                else:
                    problem = nodeprep.disable_snippets(pve, obj["change"], node)
                if problem:
                    failures.append(problem)
                else:
                    manifest["node_changes"] = [c for c in manifest.get("node_changes", []) if c != obj["change"]]
                    removed.append(obj)
            elif obj["kind"] == "release":
                helper = _shell(pve, inv, state)
                res = helper.ssh(inv["vms"][0], "sudo /opt/pal/current/guest/release.sh previous", timeout=1800)
                if not res.ok:
                    failures.append("ritorno al rilascio precedente fallito: %s" % (res.err or res.out).strip()[-200:])
                else:
                    manifest["release"] = obj["to"]
                    removed.append(obj)
        except PalError as err:
            state.journal(run_id, "rollback", "failed", target=str(obj.get("vmid", obj.get("path", ""))), note=str(err)[:200])
            failures.append(str(err))
        state.save(manifest)
    manifest.setdefault("runs", []).append({"run_id": run_id, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                           "result": "rollback-%s%s" % (plan["mode"], "-incomplete" if failures else ""), "created": [],
                                           "release": manifest.get("release"), "previous_release": manifest.get("release")})
    state.save(manifest)
    if failures:
        raise RollbackIncomplete("Rollback incompleto:\n  - " + "\n  - ".join(failures),
                                 hint="Stato e registro restano in %s come prova per il recupero." % state.dir)
    if plan["mode"] == "purge" and not manifest["vms"]:
        keep = "%s.removed-%s" % (state.dir, time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
        shutil.rmtree(state.keys_dir, ignore_errors=True)
        shutil.rmtree(os.path.join(state.dir, "upload"), ignore_errors=True)
        os.replace(state.dir, keep)
        return removed, keep
    return removed, None


def _not_ours_anymore(pve, node, obj, manifest):
    """Return a reason when the VM no longer carries this installation's identity and name, else ''."""
    guests = {int(g["vmid"]): g for g in pve.guests()}
    cfg = pve.vm_config(node, obj["vmid"]) or {}
    now = {"guests": {k: {"vmid": k, "name": g.get("name", ""), "type": g.get("type", ""), "status": g.get("status", ""),
                          "tags": g.get("tags", "") or "", "template": int(g.get("template", 0) or 0)} for k, g in guests.items()},
           "guest_details": {obj["vmid"]: {"description": cfg.get("description", ""), "smbios1": cfg.get("smbios1", "")}}}
    owner, why = preflight.ownership({"vmid": obj["vmid"]}, now, manifest)
    if owner != "owned" or guests.get(obj["vmid"], {}).get("name", "") != obj["name"]:
        return "VM %d cambiata dopo l'anteprima: lasciata intatta (%s)" % (obj["vmid"], why or "nome diverso")
    return ""


def _computer_not_ours_anymore(pve, node, obj, manifest):
    """Re-verify on-demand VM computer ownership right before stop/destroy. Return (state, reason)."""
    guests = {int(g["vmid"]): g for g in pve.guests()}
    raw = guests.get(obj["vmid"])
    if raw is None:
        return "absent", ""
    guest = {
        "vmid": int(raw["vmid"]), "name": raw.get("name", ""), "type": raw.get("type", ""),
        "status": raw.get("status", ""), "tags": raw.get("tags", "") or "",
        "template": int(raw.get("template", 0) or 0), "pool": raw.get("pool", "") or "",
    }
    cfg = pve.vm_config(node, obj["vmid"]) or {}
    details = {"description": cfg.get("description", ""), "smbios1": cfg.get("smbios1", "")}
    ours, _, why = computers.computer_ownership(guest, details, manifest, obj["vmid_range"], obj["pool"])
    if not ours or guest["name"] != obj["name"]:
        return "foreign", "VM computer %d cambiata dopo l'anteprima: lasciata intatta (%s)" % (obj["vmid"], why or "nome diverso")
    return "owned", ""


# -------------------------------------------------------------------- status
def status(pve, inv, state, facts):
    manifest = state.load()
    lines = []
    if manifest is None:
        return 1, "Nessuna installazione '%s' registrata su questo nodo (stato atteso in %s)." % (inv["deployment"], state.dir)
    lines.append("Installazione '%s'  rilascio %s  [%s]" % (manifest["deployment"], manifest.get("release"), manifest.get("backend")))
    lines.append("")
    lines.append("Risorse Proxmox:")
    healthy = True
    for vm in inv["vms"]:
        owner, why = preflight.ownership(vm, facts, manifest)
        st = facts["guests"].get(vm["vmid"], {}).get("status", "assente")
        if owner == "free" and vm["role"] == "full-desktop" and not preflight.template_ready(vm, facts):
            lines.append("  --   %s %d '%s' (%s): non attivata, template %d assente"
                         % (RESOURCE_TYPE_VM, vm["vmid"], vm["name"], vm["role"], vm["template_vmid"]))
            continue
        ok = owner == "owned" and st == "running"
        healthy = healthy and ok
        lines.append("  %-4s %s %d '%s' (%s) %s  stato: %s%s" % ("OK" if ok else "KO", RESOURCE_TYPE_VM, vm["vmid"], vm["name"],
                                                               vm["role"], vm["ip"], st, ("  " + why) if why else ""))
    if inv.get("computers"):
        ctl_ok, ctl_line = computers.controller_status(pve, inv)
        healthy = healthy and ctl_ok
        lines.append(ctl_line)
    app = inv["vms"][0]
    if facts["guests"].get(app["vmid"], {}).get("status") == "running":
        helper = _shell(pve, inv, state)
        lines.append("")
        lines.append("Servizi nella VM applicazione:")
        for check, label in (("backend", "backend"), ("agent", "endpoint agenti"), ("frontend", "dashboard"), ("desktop", "desktop di prova")):
            res = helper.ssh(app, "%s %s" % (CMD_HEALTH, check), timeout=90)
            ok = res.ok and "PAL_HEALTH %s ok" % check in res.out
            healthy = healthy and ok
            lines.append("  %-4s %s" % ("OK" if ok else "KO", label))
        res = helper.ssh(app, "%s inventory" % CMD_HEALTH, timeout=60)
        if res.ok and res.out.strip():
            lines.append("")
            lines.append("Desktop (tipo: %s):" % RESOURCE_TYPE_DESKTOP)
            lines.extend("  " + ln for ln in res.out.strip().splitlines() if not ln.startswith("PAL_HEALTH"))
    else:
        healthy = False
    lines.append("")
    lines.append("Esito: %s" % ("tutto in funzione." if healthy else "ci sono problemi. Eseguire 'diagnose'."))
    return (0 if healthy else 7), "\n".join(lines)


def acceptance(pve, inv, state):
    """Run the deterministic acceptance test inside the application VM. Return (passed, text)."""
    helper = _shell(pve, inv, state)
    res = helper.ssh(inv["vms"][0], CMD_ACCEPTANCE, timeout=3600)
    text = (res.out or "") + (("\n" + res.err) if res.err and not res.ok else "")
    return res.ok and "PAL_ACCEPT_RESULT" in text and " fail=0" in text, text


def credentials(pve, inv, state, reset=False):
    helper = _shell(pve, inv, state)
    res = helper.ssh(inv["vms"][0], CMD_CREDENTIALS + (" --reset" if reset else ""), timeout=60)
    if not res.ok:
        raise PalError("Impossibile leggere le credenziali dalla VM: %s" % (res.err or res.out).strip()[-200:])
    return res.out


def diagnose(pve, inv, state, facts):
    """Collect a redacted report. Read-only."""
    out = ["== Nodo ==", "PVE: %s" % facts.get("pve_version_raw", ""), "Nodo: %s" % facts.get("hostname", "")]
    manifest = state.load()
    out.append("Stato locale: %s" % ("presente" if manifest else "assente"))
    if manifest:
        out.append("Ultime esecuzioni:")
        for run in manifest.get("runs", [])[-5:]:
            out.append("  %s  %s  %s" % (run.get("started"), run.get("run_id"), run.get("result")))
        pending = state.open_intents()
        out.append("Passi interrotti nel registro: %d" % len(pending))
        for (step, target), rec in pending.items():
            out.append("  %s %s (esecuzione %s)" % (step, target, rec.get("run")))
    out.append("")
    out.append("== VM ==")
    node = inv["node"]
    for vm in inv["vms"]:
        owner, why = preflight.ownership(vm, facts, manifest) if facts.get("guests") is not None else ("?", "")
        cfg = pve.vm_config(node, vm["vmid"]) or {}
        out.append("VM %d %s: proprietà=%s stato=%s %s" % (vm["vmid"], vm["name"], owner, pve.vm_status(node, vm["vmid"]), why))
        for key in ("net0", "ipconfig0", "scsi0", "ide2", "cicustom", "boot", "memory", "cores", "onboot", "tags"):
            if key in cfg:
                out.append("    %s: %s" % (key, cfg[key]))
        res = pve.r.run(["pvesh", "get", "/nodes/%s/tasks" % node, "--vmid", str(vm["vmid"]), "--limit", "5", "--output-format", "json"])
        if res.ok:
            out.append("    ultimi task: %s" % res.out.strip()[:400])
    if inv.get("computers"):
        _, ctl_line = computers.controller_status(pve, inv)
        out.append("")
        out.append("== Controller computer su richiesta ==")
        out.append(ctl_line.strip())
    app = inv["vms"][0]
    out.append("")
    out.append("== Ospite applicazione ==")
    if manifest and pve.vm_status(node, app["vmid"]) == "running":
        helper = _shell(pve, inv, state)
        res = helper.ssh(app, "sudo /opt/pal/current/guest/diagnose.sh", timeout=180)
        out.append((res.out or res.err).strip()[-6000:] if (res.out or res.err) else "nessuna risposta via SSH")
    else:
        out.append("VM non in esecuzione: console con 'qm terminal %d'." % app["vmid"])
    text = "\n".join(out)
    if manifest:
        state.ensure_dirs()
        path = os.path.join(state.logs_dir, "diagnose-%s.txt" % time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        text += "\n\nRapporto salvato in %s" % path
    return text


# ------------------------------------------------------------------ handover
TUNNEL_PORT = 18080


def tunnel_command(inv, state, node_address):
    """The operator's tunnel to the console. Two SSH hops: operator -> node, then node -> app VM with the installer
    key and the pinned host key. The console's plain HTTP never crosses the lab network, where the computer VMs
    could pose as the app VM (outside review round 2, finding 2)."""
    app = inv["vms"][0]
    # Paths are quoted twice, for the operator's shell and for the node's (a --state-root with spaces works).
    inner = ("ssh -N -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519 "
             "-o UserKnownHostsFile=%s -i %s -L 127.0.0.1:%d:%s:%d pal@%s"
             % (shlex.quote(state.known_hosts), shlex.quote(os.path.join(state.keys_dir, "installer_ed25519")), TUNNEL_PORT,
                app["ip"], inv["access"]["console_port"], app["ip"]))
    return "ssh -o ExitOnForwardFailure=yes -L %d:127.0.0.1:%d root@%s %s" % (TUNNEL_PORT, TUNNEL_PORT, node_address, shlex.quote(inner))


def handover(inv, state, results, node_address, entry):
    app = inv["vms"][0]
    local = TUNNEL_PORT
    lines = ["", "=" * 72, "INSTALLAZIONE COMPLETATA", "=" * 72, "", "Esito per risorsa:"]
    for r in results:
        lines.append("  %-9s %s %s%s" % (r["outcome"].upper(), r["kind"], r["what"], (" (" + r["detail"] + ")") if r["detail"] else ""))
    lines += [
        "",
        "1) Aprire la dashboard dal proprio computer (tunnel SSH cifrato fino alla VM applicazione):",
        "     " + tunnel_command(inv, state, node_address),
        "   poi nel browser:  http://localhost:%d/" % local,
        "   Anche il tratto nodo -> VM passa in SSH (chiave host verificata), non in chiaro sulla rete del lab.",
        "   Un tunnel alla volta per nodo: il secondo si ferma subito (porta %d del nodo già occupata)." % local,
        "",
        "2) Primo accesso. Utente: %s. La password iniziale si legge solo dal nodo, con:" % inv["access"]["operator_username"],
        "     %s credentials" % entry,
        "   Al primo accesso la dashboard chiede di cambiarla.",
        "",
        "3) Endpoint per gli agenti (MCP), attraverso lo stesso tunnel:",
        "     http://localhost:%d/mcp   con intestazione  X-API-Key: <chiave del desktop>" % local,
        "   La chiave di ogni desktop si genera nella dashboard, scheda del desktop, 'Accesso agente'.",
        "",
        "4) Risorse Proxmox create (tipo: %s):" % RESOURCE_TYPE_VM,
    ]
    for vm in inv["vms"]:
        lines.append("     VMID %d  %s  %s  %s" % (vm["vmid"], vm["name"], vm["role"], vm["ip"]))
    lines += [
        "   I desktop NON sono VM Proxmox: sono container dentro la VM '%s'." % app["name"],
        "   Primo desktop di prova: %s" % inv["desktops"]["first_desktop_id"],
        "",
        "5) Controllo salute:      %s status" % entry,
        "   Diagnosi completa:     %s diagnose" % entry,
        "   Log dell'installer:    %s" % state.logs_dir,
        "   Log nella VM:          sudo journalctl -u pal-stack   e   sudo docker compose -p pal logs",
        "",
        "6) Recupero:",
        "   Rieseguire lo stesso comando 'install': riusa ciò che è sano e ripara il resto.",
        "   Anteprima rollback:    %s rollback --mode last" % entry,
        "",
        "Accesso amministrativo alla VM, indipendente dalla dashboard (dal nodo):",
        "     ssh -i %s -o UserKnownHostsFile=%s pal@%s" % (os.path.join(state.keys_dir, "installer_ed25519"), state.known_hosts, app["ip"]),
        "",
    ]
    return "\n".join(lines)
