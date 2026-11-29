"""Install: acquire inputs, provision VMs, configure the guest, start services.

Every step is idempotent and decides from the current Proxmox state, so a rerun
after a crash continues instead of starting again.
"""

import hashlib
import ipaddress
import json
import os
import re
import time
import uuid

from . import computers, nodeprep, preflight, term
from .errors import Blocked, IntegrityFailed, NotReady, ProvisionFailed
from .integrity import file_digest, tree_sha256
from .state import write_owned, write_private

ADMIN_USER = "pal"
SSH_PORT = 22

# Remote commands are fixed strings so that they can be audited and simulated.
CMD_TRUE = "true"
CMD_CLOUD_INIT = "sudo cloud-init status --wait"
CMD_CLOUD_INIT_LOG = "sudo tail -n 30 /var/log/cloud-init-output.log"
CMD_IDENTITY = "cat /etc/pal/identity"
CMD_SHA256 = "sha256sum /tmp/pal-upload/*"
CMD_PREPARE_UPLOAD = "rm -rf /tmp/pal-upload && mkdir -m 700 /tmp/pal-upload"
CMD_UNPACK = "sudo bash /tmp/pal-upload/unpack.sh"
CMD_SETUP = "sudo bash /opt/pal/current/guest/setup.sh"
CMD_HEALTH = "sudo /opt/pal/current/guest/health.sh"
CMD_CREDENTIALS = "sudo /opt/pal/current/guest/credentials.sh"
CMD_ACCEPTANCE = "sudo /opt/pal/current/guest/acceptance.sh"

DEADLINES = {"ssh": 420, "cloud_init": 900, "setup": 5400, "backend": 300, "agent": 180, "frontend": 180, "desktop": 420, "console_from_node": 120, "controller": 30}


def _log(msg):
    print(msg, flush=True)


class Installer:
    def __init__(self, pve, inv, state, release, lock, payload, sleep=time.sleep, deadlines=None):
        self.pve = pve
        self.inv = inv
        self.state = state
        self.release = release
        self.lock = lock
        self.payload = payload
        self.sleep = sleep
        self.deadlines = dict(DEADLINES, **(deadlines or {}))
        self.run_id = uuid.uuid4().hex[:12]
        self.manifest = None
        self.results = []
        self._controller_secret = ""
        self._guest_tls_rotated = False

    # ------------------------------------------------------------------ util
    def _journal(self, step, phase, **data):
        self.state.journal(self.run_id, step, phase, **data)

    def _note(self, kind, what, outcome, detail=""):
        self.results.append({"kind": kind, "what": what, "outcome": outcome, "detail": detail})
        _log(term.step("[%s] %s %s%s" % (outcome.upper(), kind, what, (": " + detail) if detail else "")))

    def _save(self):
        self.state.save(self.manifest)

    # ------------------------------------------------------------------ main
    def run(self, facts):
        node = self.inv["node"]
        backend = "simulation" if self.pve.r.simulated else "live"
        self.state.ensure_dirs()
        self.manifest = self.state.load()
        if self.manifest is None:
            self.manifest = self.state.new_manifest(node, backend, self.release)
            self._save()
        elif self.manifest.get("backend") != backend:
            raise Blocked("Lo stato in %s appartiene a un'installazione '%s': non si mescola con '%s'."
                          % (self.state.dir, self.manifest.get("backend"), backend))
        run = {"run_id": self.run_id, "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "release": self.release, "result": "running", "created": [], "previous_release": self.manifest.get("release")}
        self.manifest["runs"].append(run)
        self.manifest["runs"] = self.manifest["runs"][-30:]
        self._save()
        self._reconcile_journal(facts)
        try:
            self._prepare_node(facts)
            self._keys()
            image = self._acquire_image()
            upstream = self._acquire_upstream()
            for vm in self.inv["vms"]:
                self._ensure_vm(vm, image, facts, run)
            if self.inv.get("computers"):
                self._setup_computers()
            app = self.inv["vms"][0]
            self._configure_guest(app, upstream)
            for vm in self.inv["vms"][1:]:
                if vm["role"] in ("service", "diagnostic"):
                    self._wait_guest(vm)
            self._readiness(app)
            self._clear_rotation_notice(app)
            run["result"] = "ok"
            self.manifest["release"] = self.release
        except BaseException as err:
            run["result"] = "failed: %s" % type(err).__name__
            raise
        finally:
            run["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            run["outcomes"] = self.results
            self._save()
        return self.results

    # ------------------------------------------------------------ reconcile
    def _reconcile_journal(self, facts):
        """Close steps that a crashed run left open, using what Proxmox shows now."""
        for (step, target), rec in sorted(self.state.open_intents().items(), key=lambda kv: str(kv[0])):
            if rec.get("run") == self.run_id:
                continue
            if step == "vm_create":
                vmid = int(target)
                vm = next((v for v in self.inv["vms"] if v["vmid"] == vmid), {"vmid": vmid})
                owner, _ = preflight.ownership(vm, facts, self.manifest)
                if owner == "owned":
                    self.manifest["vms"].setdefault(str(vmid), {"vmid": vmid, "name": rec.get("name", ""), "role": rec.get("role", ""),
                                                               "created_by_run": rec.get("run")})
                    self._journal(step, "done", target=target, note="adopted after interrupted run")
                    _log(term.warn("[RIPRESA] la VM %d esisteva già da un'esecuzione interrotta: viene adottata." % vmid))
                else:
                    self._journal(step, "abandoned", target=target, note="nothing was created")
            else:
                self._journal(step, "abandoned", target=target, note="reconciled")
        self._save()

    # ----------------------------------------------------------------- node
    def _prepare_node(self, facts):
        """Changes to the node that the inventory asked for. Each is shown in the plan first."""
        net = self.inv["network"]
        journal = lambda step, phase, **kw: self._journal(step, phase, **kw)  # noqa: E731
        live = {n["iface"]: n for n in self.pve.networks(self.inv["node"])}
        if net["managed"] and net["bridge"] not in live:
            blocking = [f for f in nodeprep.bridge_findings(self.inv, dict(facts, networks=live)) if f[0] == "block"]
            if blocking:
                raise Blocked(blocking[0][2], hint=blocking[0][3])
            nodeprep.create_bridge(self.pve, self.inv, self.state, self.manifest, journal)
            self._note("nodo", "bridge isolato %s" % net["bridge"], "creata", "NAT verso %s, nessuna interfaccia esistente modificata" % net["uplink"])
        elif net["managed"]:
            # A bridge of an earlier release: bring its helper and live rules up to this release.
            if nodeprep.refresh_bridge_helper(self.pve, self.inv, self.state, self.manifest, journal) == "updated":
                self._note("nodo", "regole del bridge %s" % net["bridge"], "riparata", "regole nuove applicate al bridge attivo")
        store = {s["storage"]: s for s in self.pve.storages(self.inv["node"])}.get(self.inv["storage"]["snippets"])
        if self.inv["storage"]["enable_snippets"] and store is not None and "snippets" not in str(store.get("content", "")).split(","):
            nodeprep.enable_snippets(self.pve, self.inv, self.state, self.manifest, journal, store)
            self._note("nodo", "snippet sullo storage %s" % self.inv["storage"]["snippets"], "creata", "contenuto precedente registrato")

    def _setup_computers(self):
        """Install and start the node controller for on-demand VM computers."""
        journal = lambda step, phase, **kw: self._journal(step, phase, **kw)  # noqa: E731
        self._controller_secret = computers.install(
            self.pve, self.inv, self.state, self.manifest, self.release,
            self.payload, journal, self._note, self.sleep, self.deadlines,
        )

    # ----------------------------------------------------------------- keys
    def _keys(self):
        key = os.path.join(self.state.keys_dir, "installer_ed25519")
        if not os.path.isfile(key):
            res = self.pve.r.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "pal-installer-" + self.inv["deployment"], "-f", key])
            if not res.ok:
                raise ProvisionFailed("ssh-keygen fallito: %s" % res.err.strip()[:200])
            self._note("chiave", "SSH installer", "creata")
        else:
            self._note("chiave", "SSH installer", "riusata")
        self.installer_key = key

    def _host_key(self, vm):
        key = os.path.join(self.state.keys_dir, "hostkey_%d_ed25519" % vm["vmid"])
        if not os.path.isfile(key):
            res = self.pve.r.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "pal-host-" + vm["name"], "-f", key])
            if not res.ok:
                raise ProvisionFailed("ssh-keygen fallito: %s" % res.err.strip()[:200])
        with open(key, "r", encoding="utf-8") as fh:
            private = fh.read()
        with open(key + ".pub", "r", encoding="utf-8") as fh:
            public = " ".join(fh.read().split()[:2])
        return private, public

    # -------------------------------------------------------------- acquire
    def _download(self, url, dest):
        tmp = dest + ".part"
        res = self.pve.r.run(["curl", "--fail", "--silent", "--show-error", "--location", "--proto", "=https", "--tlsv1.2",
                              "--retry", "3", "--retry-delay", "5", "--output", tmp, url], timeout=3600)
        if not res.ok:
            raise ProvisionFailed("Download fallito (%s): %s" % (url, res.err.strip()[:300]),
                                  hint="Il nodo deve raggiungere Internet per scaricare l'immagine cloud.")
        return tmp

    def _acquire_image(self):
        if self.inv["image"].get("template_vmid") is not None:
            self._note("immagine", "template %d" % self.inv["image"]["template_vmid"], "riusata")
            return None
        spec = self.inv["image"] or self.lock["cloud_image"]
        cache = self.pve.r.node_path(self.inv["storage"]["image_cache"])
        os.makedirs(cache, mode=0o755, exist_ok=True)
        dest = os.path.join(cache, os.path.basename(spec["url"]))
        if os.path.isfile(dest) and file_digest(dest, "sha512") == spec["sha512"]:
            self._note("immagine", os.path.basename(dest), "riusata", "digest verificato")
            return dest
        self._journal("image", "intent", target=dest)
        tmp = self._download(spec["url"], dest)
        actual = file_digest(tmp, "sha512")
        if actual != spec["sha512"]:
            os.unlink(tmp)
            self._journal("image", "failed", target=dest, note="digest mismatch")
            raise IntegrityFailed("L'immagine cloud scaricata non corrisponde al digest fissato nel rilascio.",
                                  hint="Atteso sha512 %s..., ottenuto %s.... Il file è stato eliminato." % (spec["sha512"][:16], actual[:16]))
        os.replace(tmp, dest)
        self._journal("image", "done", target=dest)
        self._note("immagine", os.path.basename(dest), "creata", "scaricata e verificata (sha512)")
        return dest

    def _acquire_upstream(self):
        spec = self.lock["screenbox"]
        cache = self.pve.r.node_path(self.inv["storage"]["image_cache"])
        os.makedirs(cache, mode=0o755, exist_ok=True)
        dest = os.path.join(cache, "screenbox-%s.tar.gz" % spec["commit"][:12])
        if os.path.isfile(dest):
            try:
                if tree_sha256(dest)[0] == spec["tree_sha256"]:
                    self._note("sorgente", "Screenbox %s" % spec["commit"][:12], "riusata", "contenuto verificato")
                    return dest
            except Exception:  # noqa: BLE001 - a broken cached file is replaced
                pass
        tmp = self._download(spec["archive_url"], dest)
        try:
            actual = tree_sha256(tmp)[0]
        except Exception:  # noqa: BLE001
            actual = "illeggibile"
        if actual != spec["tree_sha256"]:
            os.unlink(tmp)
            raise IntegrityFailed("Il sorgente Screenbox scaricato non corrisponde alla revisione fissata %s." % spec["commit"][:12])
        os.replace(tmp, dest)
        self._note("sorgente", "Screenbox %s" % spec["commit"][:12], "creata", "scaricato e verificato")
        return dest

    # ------------------------------------------------------------------ VMs
    def _description(self, vm):
        return ("Gestita da proxmox-agent-lab (%s). Non modificare a mano.\n%s %s\nruolo: %s"
                % (self.inv["deployment"], preflight.ID_MARK, self.manifest["deployment_id"], vm["role"]))

    def _tags(self):
        return "pal;" + preflight.deployment_tag(self.inv["deployment"])

    def _user_data(self, vm):
        private, public = self._host_key(vm)
        with open(self.installer_key + ".pub", "r", encoding="utf-8") as fh:
            installer_pub = fh.read().strip()
        indent = "\n".join("    " + line for line in private.strip().splitlines())
        return "\n".join([
            "#cloud-config",
            "hostname: %s" % vm["name"],
            "manage_etc_hosts: true",
            "ssh_pwauth: false",
            "disable_root: true",
            "users:",
            "  - name: %s" % ADMIN_USER,
            "    gecos: proxmox-agent-lab admin",
            "    shell: /bin/bash",
            "    sudo: \"ALL=(ALL) NOPASSWD:ALL\"",
            "    lock_passwd: true",
            "    ssh_authorized_keys:",
            "      - %s" % installer_pub,
            *(["      - %s" % self.inv["access"]["operator_ssh_public_key"]] if self.inv["access"]["operator_ssh_public_key"] else []),
            "ssh_deletekeys: true",
            "ssh_genkeytypes: [ed25519]",
            "ssh_keys:",
            "  ed25519_private: |",
            indent,
            "  ed25519_public: %s" % public,
            "write_files:",
            "  - path: /etc/pal/identity",
            "    permissions: \"0644\"",
            "    content: |",
            "      deployment=%s" % self.inv["deployment"],
            "      deployment_id=%s" % self.manifest["deployment_id"],
            "      vmid=%d" % vm["vmid"],
            "      role=%s" % vm["role"],
            "",
        ]), public

    def _write_snippet(self, vm):
        store = self.inv["storage"]["snippets"]
        volid = "%s:snippets/pal-%s-%d-user.yaml" % (store, self.inv["deployment"], vm["vmid"])
        path = self.pve.storage_path(volid)
        text, host_pub = self._user_data(vm)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        wanted = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # Every digest this installation ever wrote to this name. Only such content may be replaced.
        ours = []
        for item in self.manifest["files"]:
            if item.get("path") == path:
                ours += [item.get("sha256")] + list(item.get("earlier_sha256", []))
        ours = [d for d in dict.fromkeys(ours) if d and d != wanted]
        # The record is saved before the file is written: after a crash between the two, the file on disk
        # is still one that the record names.
        self.manifest["files"] = [f for f in self.manifest["files"] if f.get("path") != path]
        self.manifest["files"].append({"kind": "snippet", "volid": volid, "path": path, "vmid": vm["vmid"],
                                       "sha256": wanted, "earlier_sha256": ours})
        self._save()
        if write_owned(path, text, accepted=ours) == "foreign":
            raise ProvisionFailed("Il file %s esiste già e non è stato scritto da questa installazione: non viene sovrascritto." % path,
                                  hint="Controllare chi lo ha creato o modificato. Per farlo riscrivere dall'installer, spostarlo altrove e ripetere.")
        self._pin_host(vm, host_pub)
        return volid

    def _pin_host(self, vm, host_pub):
        lines = []
        if os.path.isfile(self.state.known_hosts):
            with open(self.state.known_hosts, "r", encoding="utf-8") as fh:
                lines = [ln for ln in fh.read().splitlines() if ln and not ln.startswith(vm["ip"] + " ")]
        lines.append("%s %s" % (vm["ip"], host_pub))
        write_private(self.state.known_hosts, "\n".join(lines) + "\n")

    def _ensure_vm(self, vm, image, facts, run):
        node, vmid = self.inv["node"], vm["vmid"]
        label = "%d %s" % (vmid, vm["name"])
        # Recheck the VMID now: the plan may be old and another admin may have used the ID.
        fresh = {int(g["vmid"]): g for g in self.pve.guests()}
        live = dict(facts, guests={k: {"vmid": k, "name": g.get("name", ""), "type": g.get("type", ""), "status": g.get("status", ""),
                                       "tags": g.get("tags", "") or "", "template": int(g.get("template", 0) or 0)} for k, g in fresh.items()},
                    guest_details={})
        if vmid in fresh:
            cfg = self.pve.vm_config(node, vmid) or {}
            live["guest_details"][vmid] = {"description": cfg.get("description", ""), "smbios1": cfg.get("smbios1", "")}
        owner, why = preflight.ownership(vm, live, self.manifest)
        if owner == "foreign":
            raise Blocked("VMID non utilizzabile: %s." % why, hint="Nessuna risorsa estranea è stata modificata.")
        changed = []
        created = False
        if owner == "free" and vm["role"] == "full-desktop" and not preflight.template_ready(vm, live):
            self._note("VM", label, "saltata", "template %d assente: profilo desktop completo non attivato" % vm["template_vmid"])
            return
        if owner == "free":
            self._journal("vm_create", "intent", target=str(vmid), name=vm["name"], role=vm["role"])
            base = ["--name", vm["name"], "--memory", vm["memory_mb"], "--cores", vm["cores"],
                    "--onboot", 1 if vm["autostart"] else 0, "--tags", self._tags(), "--description", self._description(vm)]
            if vm["role"] == "full-desktop":
                self.pve.qm("clone", vm["template_vmid"], vmid, "--name", vm["name"], "--full", 1, "--storage", self.inv["storage"]["vm_disks"], timeout=3600)
                self.pve.qm("set", vmid, *base[2:])
            elif image is None:
                self.pve.qm("clone", self.inv["image"]["template_vmid"], vmid, "--name", vm["name"], "--full", 1,
                            "--storage", self.inv["storage"]["vm_disks"], timeout=3600)
                self.pve.qm("set", vmid, *base[2:])
            else:
                self.pve.qm("create", vmid, *base, "--cpu", "x86-64-v2-AES", "--ostype", "l26", "--scsihw", "virtio-scsi-single",
                            "--net0", "virtio,bridge=%s" % self.inv["network"]["bridge"], "--serial0", "socket", "--vga", "serial0",
                            "--agent", "enabled=1")
            created = True
            run["created"].append(vmid)
            self.manifest["vms"][str(vmid)] = {"vmid": vmid, "name": vm["name"], "role": vm["role"], "ip": vm["ip"],
                                               "created_by_run": self.run_id, "disposable": vm["disposable"]}
            self._save()
            self._journal("vm_create", "done", target=str(vmid))
        entry = self.manifest["vms"].setdefault(str(vmid), {"vmid": vmid, "name": vm["name"], "role": vm["role"], "created_by_run": "adopted"})
        entry.update({"name": vm["name"], "role": vm["role"], "ip": vm["ip"], "disposable": vm["disposable"]})
        cfg = self.pve.vm_config(node, vmid) or {}
        match = re.search(r"uuid=([0-9a-fA-F-]{36})", str(cfg.get("smbios1", "")))
        if match and not entry.get("smbios_uuid"):
            entry["smbios_uuid"] = match.group(1)
        self._save()

        if vm["role"] == "full-desktop":
            net0 = str(cfg.get("net0", ""))
            want = re.sub(r"bridge=[^,]+", "bridge=%s" % self.inv["network"]["bridge"], net0) if "bridge=" in net0 \
                else "virtio,bridge=%s" % self.inv["network"]["bridge"]
            if want != net0:
                self.pve.qm("set", vmid, "--net0", want)
                changed.append("rete")
        else:
            net0 = str(cfg.get("net0", ""))
            if "bridge=%s" % self.inv["network"]["bridge"] not in net0.split(","):
                want = re.sub(r"bridge=[^,]+", "bridge=%s" % self.inv["network"]["bridge"], net0) if "bridge=" in net0 \
                    else "virtio,bridge=%s" % self.inv["network"]["bridge"]
                self.pve.qm("set", vmid, "--net0", want)
                changed.append("rete")
            if "scsi0" not in cfg:
                if image is None:
                    raise ProvisionFailed("La VM %s non ha un disco e non c'è un'immagine da importare." % label)
                self.pve.qm("set", vmid, "--scsi0", "%s:0,import-from=%s,discard=on,ssd=1" % (self.inv["storage"]["vm_disks"], image), timeout=3600)
                changed.append("disco")
                cfg = self.pve.vm_config(node, vmid) or {}
            size = re.search(r"size=(\d+)([MGT])", str(cfg.get("scsi0", "")))
            if size:
                gib = int(size.group(1)) * {"M": 1 / 1024, "G": 1, "T": 1024}[size.group(2)]
                if gib < vm["disk_gb"]:
                    self.pve.qm("disk", "resize", vmid, "scsi0", "%dG" % vm["disk_gb"])
                    changed.append("dimensione disco")
            volid = self._write_snippet(vm)
            prefix = self.inv["network"]["net"].prefixlen
            ipconfig = "ip=%s/%d,gw=%s" % (vm["ip"], prefix, self.inv["network"]["gateway"])
            cicustom = "user=%s" % volid
            has_ci = any("cloudinit" in str(cfg.get(k, "")) for k in ("ide2", "ide0", "scsi1"))
            args = []
            if not has_ci:
                args += ["--ide2", "%s:cloudinit" % self.inv["storage"]["vm_disks"]]
            if cfg.get("ipconfig0") != ipconfig:
                args += ["--ipconfig0", ipconfig]
            if cfg.get("cicustom") != cicustom:
                args += ["--cicustom", cicustom]
            if cfg.get("nameserver") != " ".join(self.inv["network"]["dns"]):
                args += ["--nameserver", " ".join(self.inv["network"]["dns"])]
            if "order=scsi0" not in str(cfg.get("boot", "")):
                args += ["--boot", "order=scsi0"]
            if args:
                self.pve.qm("set", vmid, *args)
                changed.append("cloud-init")
        lab_bridge = "bridge=%s" % self.inv["network"]["bridge"]
        final = self.pve.vm_config(node, vmid) or {}
        for key in sorted(k for k in final if re.fullmatch(r"net\d+", k)):
            # A cloned template can bring more than one card. None may stay on another bridge.
            card = str(final[key])
            if lab_bridge not in card.split(","):
                want = re.sub(r"bridge=[^,]+", lab_bridge, card) if "bridge=" in card else card + "," + lab_bridge
                self.pve.qm("set", vmid, "--%s" % key, want)
                changed.append("rete %s" % key)
        final = self.pve.vm_config(node, vmid) or {}
        cards = {k: str(v) for k, v in final.items() if re.fullmatch(r"net\d+", k)}
        wrong = [k for k, v in cards.items() if lab_bridge not in v.split(",")]
        if not cards or wrong:
            raise ProvisionFailed("La VM %s non è collegata solo al bridge del lab %s: non viene avviata." % (label, self.inv["network"]["bridge"]),
                                  hint="Schede di rete: %s" % (", ".join("%s=%s" % kv for kv in sorted(cards.items())) or "nessuna"))
        if self.pve.vm_status(node, vmid) != "running":
            self._journal("vm_start", "intent", target=str(vmid))
            self.pve.qm("start", vmid, timeout=300)
            self._journal("vm_start", "done", target=str(vmid))
            changed.append("avvio")
        if created:
            self._note("VM", label, "creata", ROLE_NOTE.get(vm["role"], ""))
        elif changed:
            self._note("VM", label, "riparata", ", ".join(changed))
        else:
            self._note("VM", label, "riusata")

    # ---------------------------------------------------------------- guest
    def ssh_base(self, vm):
        return ["-i", self.installer_key, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "UserKnownHostsFile=%s" % self.state.known_hosts, "-o", "HostKeyAlgorithms=ssh-ed25519",
                "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=30"]

    def ssh(self, vm, command, timeout=120):
        argv = ["ssh", *self.ssh_base(vm), "-p", str(SSH_PORT), "%s@%s" % (ADMIN_USER, vm["ip"]), "--", command]
        return self.pve.r.run(argv, timeout=timeout)

    def scp(self, vm, src, dest, timeout=900):
        argv = ["scp", "-q", *self.ssh_base(vm), "-P", str(SSH_PORT), src, "%s@%s:%s" % (ADMIN_USER, vm["ip"], dest)]
        return self.pve.r.run(argv, timeout=timeout)

    def _until(self, name, check, what, hint=""):
        deadline = self.deadlines[name]
        waited = 0
        delay = 3
        last = ""
        while True:
            ok, last = check()
            if ok:
                return last
            if waited >= deadline:
                raise NotReady("%s non pronto dopo %d secondi. Ultimo esito: %s" % (what, deadline, str(last).strip()[:300]), hint=hint)
            self.sleep(delay)
            waited += delay
            delay = min(delay + 2, 15)

    def _wait_guest(self, vm):
        self._until("ssh", lambda: (lambda r: (r.ok, r.err or r.out))(self.ssh(vm, CMD_TRUE, timeout=20)),
                    "Accesso SSH alla VM %s (%s)" % (vm["name"], vm["ip"]),
                    hint="Controllare la console: qm terminal %d. Verificare bridge, IP e gateway." % vm["vmid"])
        res = self.ssh(vm, CMD_CLOUD_INIT, timeout=self.deadlines["cloud_init"])
        if res.rc not in (0, 2):
            tail = self.ssh(vm, CMD_CLOUD_INIT_LOG, timeout=30).out
            raise ProvisionFailed("cloud-init non è terminato correttamente nella VM %s.\n%s" % (vm["name"], tail[-800:]))
        ident = self.ssh(vm, CMD_IDENTITY, timeout=30).out
        if "deployment_id=%s" % self.manifest["deployment_id"] not in ident or "vmid=%d" % vm["vmid"] not in ident:
            raise ProvisionFailed("La macchina che risponde su %s non è la VM %d di questa installazione." % (vm["ip"], vm["vmid"]),
                                  hint="Un altro host usa lo stesso indirizzo. Nessun file è stato trasferito.")

    def guest_env(self, node_ip):
        acc, desk = self.inv["access"], self.inv["desktops"]
        sources = sorted(set(acc["console_allowed_sources"]) | ({str(ipaddress.ip_network(node_ip))} if node_ip else set()))
        env = {
            "PAL_DEPLOYMENT": self.inv["deployment"],
            "PAL_RELEASE": self.release,
            "PAL_CONSOLE_PORT": str(acc["console_port"]),
            "PAL_CONSOLE_BIND": self.inv["vms"][0]["ip"],
            # The guest channel is published on the lab address only with computers on demand; otherwise on
            # loopback, where it cannot clash with a console that uses port 8091 (review round 2, finding 8).
            "PAL_GUEST_BIND": self.inv["vms"][0]["ip"] if self.inv.get("computers") and self._controller_secret else "127.0.0.1",
            "PAL_CONSOLE_ALLOWED_SOURCES": ",".join(sources),
            "PAL_OPERATOR_USERNAME": acc["operator_username"],
            "PAL_MAX_DESKTOPS": str(desk["max"]),
            "PAL_DESKTOP_MEMORY_MB": str(desk["memory_mb"]),
            "PAL_FIRST_DESKTOP": desk["first_desktop_id"],
            "PAL_DESKTOP_EGRESS": desk["egress"],
            "PAL_LAB_CIDR": self.inv["network"]["cidr"],
            "PAL_LAB_GATEWAY": self.inv["network"]["gateway"],
            "PAL_DNS": ",".join(self.inv["network"]["dns"]),
            "PAL_SCREENBOX_COMMIT": self.lock["screenbox"]["commit"],
            "PAL_SCREENBOX_TREE_SHA256": self.lock["screenbox"]["tree_sha256"],
        }
        if self.inv.get("computers") and self._controller_secret:
            env["PAL_CONTROLLER_URL"] = "https://%s:%d" % (self.inv["network"]["gateway"], computers.CONTROLLER_PORT)
            env["PAL_CONTROLLER_TLS_SHA256"] = computers.controller_pin(self.pve.r, self.inv)
            env["PAL_CONTROLLER_SECRET"] = self._controller_secret
            env["PAL_GUEST_PORT"] = str(computers.GUEST_PORT)
            env["PAL_GUEST_URL"] = "https://%s:%d" % (self.inv["vms"][0]["ip"], computers.GUEST_PORT)
        return "".join("%s=%s\n" % (k, v) for k, v in sorted(env.items()))

    def lab_inventory(self):
        """What the console shows about Proxmox resources. No secrets."""
        return json.dumps({
            "deployment": self.inv["deployment"], "node": self.inv["node"],
            "vms": [{"vmid": v["vmid"], "name": v["name"], "role": v["role"], "ip": v["ip"], "resource_type": "proxmox-vm"}
                    for v in self.inv["vms"]],
        }, indent=1)

    def _configure_guest(self, vm, upstream):
        self._wait_guest(vm)
        stage = os.path.join(self.state.dir, "upload")
        os.makedirs(stage, mode=0o700, exist_ok=True)
        node_ip = preflight.node_lab_ip(self.inv, {"networks": {n["iface"]: n for n in self.pve.networks(self.inv["node"])}})
        write_private(os.path.join(stage, "install.env"), self.guest_env(node_ip))
        write_private(os.path.join(stage, "inventory.json"), self.lab_inventory())
        write_private(os.path.join(stage, "unpack.sh"), UNPACK_SH % {"release": self.release})
        files = {"payload.tar.gz": self.payload, "screenbox.tar.gz": upstream,
                 "install.env": os.path.join(stage, "install.env"), "inventory.json": os.path.join(stage, "inventory.json"),
                 "unpack.sh": os.path.join(stage, "unpack.sh")}
        res = self.ssh(vm, CMD_PREPARE_UPLOAD)
        if not res.ok:
            raise ProvisionFailed("Preparazione del trasferimento fallita: %s" % res.err.strip()[:200])
        expected = {}
        for name, src in files.items():
            expected[name] = file_digest(src)
            res = self.scp(vm, src, "/tmp/pal-upload/%s" % name)
            if not res.ok:
                raise ProvisionFailed("Trasferimento di %s fallito: %s" % (name, res.err.strip()[:200]))
        sums = self.ssh(vm, CMD_SHA256).out
        for name, digest in expected.items():
            if not re.search(r"^%s\s+\S*/%s$" % (digest, re.escape(name)), sums, re.M):
                raise IntegrityFailed("Il file %s è arrivato alterato nella VM." % name)
        self._journal("guest_setup", "intent", target=str(vm["vmid"]))
        res = self.ssh(vm, CMD_UNPACK, timeout=600)
        if not res.ok:
            self._journal("guest_setup", "failed", target=str(vm["vmid"]), note="unpack")
            raise ProvisionFailed("Estrazione del rilascio nella VM fallita: %s" % (res.err or res.out).strip()[-400:])
        res = self.ssh(vm, CMD_SETUP, timeout=self.deadlines["setup"])
        log_path = os.path.join(self.state.logs_dir, "guest-setup-%s.log" % self.run_id)
        write_private(log_path, (res.out or "") + "\n--- stderr ---\n" + (res.err or ""))
        if not res.ok:
            self._journal("guest_setup", "failed", target=str(vm["vmid"]), note="setup rc=%d" % res.rc)
            raise ProvisionFailed("La configurazione della VM applicazione è fallita (codice %d).\n%s" % (res.rc, (res.err or res.out).strip()[-600:]),
                                  hint="Log completo: %s. Dopo la correzione rieseguire lo stesso comando install." % log_path)
        self._journal("guest_setup", "done", target=str(vm["vmid"]))
        outcome = "riusata" if "PAL_SETUP_RESULT=unchanged" in res.out else ("riparata" if "PAL_SETUP_RESULT=updated" in res.out else "creata")
        self._note("stack", "applicazione nella VM %s" % vm["name"], outcome,
                   "credenziali conservate" if "PAL_SECRETS=kept" in res.out else "credenziali generate nella VM")
        self._guest_tls_rotated = "PAL_GUEST_TLS=rotated" in res.out
        if self._guest_tls_rotated:
            # The guest channel has a new certificate: computers made before still pin the old one.
            self._note("certificato", "canale ospite", "riparata",
                       "certificato nuovo: i computer creati prima ricevono la nuova impronta solo dopo un Reset (pulsante nella dashboard)")

    def _clear_rotation_notice(self, vm):
        """The guest certificate notice was shown in this run's results: the whole install worked, drop it."""
        if self._guest_tls_rotated:
            self.ssh(vm, "sudo rm -f /var/lib/pal/guest-tls.rotated", timeout=60)

    # ------------------------------------------------------------ readiness
    def _health(self, vm, check):
        def probe():
            res = self.ssh(vm, "%s %s" % (CMD_HEALTH, check), timeout=90)
            return res.ok and "PAL_HEALTH %s ok" % check in res.out, res.out + res.err
        return probe

    def _readiness(self, vm):
        hint = "Diagnosi: rieseguire lo stesso comando con 'diagnose'."
        self._until("backend", self._health(vm, "backend"), "Backend (API dei desktop)", hint)
        self._note("servizio", "backend", "pronto")
        self._until("agent", self._health(vm, "agent"), "Endpoint agenti autenticato", hint)
        self._note("servizio", "endpoint agenti", "pronto", "autenticazione verificata")
        self._until("frontend", self._health(vm, "frontend"), "Dashboard (login e sessione)", hint)
        self._note("servizio", "dashboard", "pronto", "login verificato")
        self._until("desktop", self._health(vm, "desktop"), "Desktop di prova", hint)
        self._note("desktop", self.inv["desktops"]["first_desktop_id"], "pronto", "container desktop, non una VM")
        url = "http://%s:%d/lab/healthz" % (vm["ip"], self.inv["access"]["console_port"])

        def from_node():
            status, body = self.pve.r.http("GET", url, timeout=8)
            return status == 200 and '"gateway"' in body, "HTTP %s %s" % (status, body[:120])
        self._until("console_from_node", from_node, "Console raggiungibile dal nodo (%s)" % url,
                    "Il firewall della VM ammette solo le sorgenti in access.console_allowed_sources.")
        self._note("accesso", "console dal nodo", "verificato", url)


ROLE_NOTE = {"app": "VM applicazione", "service": "VM di servizio", "diagnostic": "VM diagnostica usa e getta", "full-desktop": "clone del template"}

UNPACK_SH = """#!/bin/bash
# Generated by the installer. Unpacks a verified release inside the guest.
set -euo pipefail
rel=/opt/pal/releases/%(release)s
install -d -m 0755 /opt/pal/releases /etc/pal /var/lib/pal
rm -rf "$rel.new"
install -d -m 0755 "$rel.new/upstream"
tar -xzf /tmp/pal-upload/payload.tar.gz -C "$rel.new"
tar -xzf /tmp/pal-upload/screenbox.tar.gz -C "$rel.new/upstream" --strip-components=1
install -m 0600 /tmp/pal-upload/install.env /etc/pal/install.env
install -m 0644 /tmp/pal-upload/inventory.json /etc/pal/inventory.json
if [ -L /opt/pal/current ] && [ "$(readlink /opt/pal/current)" != "$rel" ]; then
  ln -sfn "$(readlink /opt/pal/current)" /opt/pal/previous
fi
rm -rf "$rel"
mv "$rel.new" "$rel"
ln -sfn "$rel" /opt/pal/current
rm -rf /tmp/pal-upload
echo "PAL_UNPACK ok $rel"
"""
