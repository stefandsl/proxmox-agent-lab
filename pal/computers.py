"""Installer support for on-demand Proxmox VM computers ("Computer su richiesta").

Sets up and tears down the node controller, its Proxmox pool/user/roles/token/ACLs,
systemd unit, firewall helper, configuration, and secret files. Every step is
idempotent, journaled, and uses owned-file checks so administrator edits are never
overwritten or executed blindly.
"""

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import tarfile
import uuid

from .errors import NotReady, ProvisionFailed
from .state import owned_state, unlink_owned, write_owned

CONTROLLER_PORT = 8790
# Guest channel of the console in the app VM (docs/PLAN-AGENT-API.md 2.3). The VMs on the lab network poll it.
GUEST_PORT = 8091
SYS_USER = "pal-ctl"
TOKEN_NAME = "lab"
COMPUTER_TAG = "pal-computer"
COMPUTER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

COMPUTER_PRIVS = (
    "VM.Allocate",
    "VM.Clone",
    "VM.Config.CPU",
    "VM.Config.Memory",
    "VM.Config.Network",
    "VM.Config.Options",
    "VM.Config.Disk",
    "VM.Config.HWType",
    "VM.Config.Cloudinit",
    "VM.Config.CDROM",
    "VM.PowerMgmt",
    "VM.Console",
    "VM.Audit",
    "Datastore.AllocateSpace",
    "Datastore.Audit",
    "SDN.Use",
    "Pool.Audit",
)
TEMPLATE_PRIVS = ("VM.Clone", "VM.Audit")
# GET /nodes/{node}/status (free memory for the quota check) needs Sys.Audit on /nodes/{node}. Read only.
NODE_PRIVS = ("Sys.Audit",)


def names(inv):
    """Return the fixed Proxmox and node names derived from one inventory."""
    dep = inv["deployment"]
    comp = inv["computers"]
    pool = "pal-%s" % dep
    pve_user = "pal-ctl-%s@pve" % dep
    role = "PALComputer-%s" % dep
    template_role = "PALTemplate-%s" % dep
    node_role = "PALNode-%s" % dep
    token_id = "%s!%s" % (pve_user, TOKEN_NAME)
    unit = "pal-controller@%s.service" % dep
    bridge = inv["network"]["bridge"]
    storage = inv["storage"]["vm_disks"]
    host = inv["network"]["gateway"]
    app_ip = inv["vms"][0]["ip"]
    templates = sorted({t["template_vmid"] for t in comp["types"]})
    acls = [
        ("/pool/%s" % pool, role),
        ("/storage/%s" % storage, role),
        ("/sdn/zones/localnetwork/%s" % bridge, role),
        ("/nodes/%s" % inv["node"], node_role),
    ] + [("/vms/%d" % tid, template_role) for tid in templates]
    return {
        "deployment": dep,
        "pool": pool,
        "user": pve_user,
        "role": role,
        "template_role": template_role,
        "node_role": node_role,
        "token": TOKEN_NAME,
        "token_id": token_id,
        "sys_user": SYS_USER,
        "unit": unit,
        "bridge": bridge,
        "storage": storage,
        "host": host,
        "port": CONTROLLER_PORT,
        "app_vm_ip": app_ip,
        "templates": templates,
        "acls": acls,
        "vmid_range": list(comp["vmid_range"]),
    }


def plan_summary(inv, facts):
    """Build the plan section and digest seed for the 'Computer su richiesta' group."""
    info = names(inv)
    guests = facts.get("guests", {})
    types_info = []
    for t in inv["computers"]["types"]:
        tmpl = guests.get(t["template_vmid"])
        ready = bool(tmpl and tmpl.get("template"))
        types_info.append({
            "id": t["id"], "label": t["label"], "os": t["os"], "template_vmid": t["template_vmid"],
            "cores": t["cores"], "memory_mb": t["memory_mb"], "disk_gb": t["disk_gb"], "ready": ready,
        })
    lines = [
        "Pool Proxmox: %s (intervallo VMID %d..%d)" % (info["pool"], info["vmid_range"][0], info["vmid_range"][1]),
        "Utente Proxmox: %s   Token: %s (privsep)" % (info["user"], info["token"]),
        "Ruoli Proxmox: %s, %s, %s" % (info["role"], info["template_role"], info["node_role"]),
    ]
    for path, role in info["acls"]:
        lines.append("ACL (utente e token): %s -> %s" % (path, role))
    lines.append("Utente di sistema: %s" % info["sys_user"])
    lines.append("Unità systemd: %s (ascolto %s:%d)" % (info["unit"], info["host"], info["port"]))
    lines.append("Regola firewall: accetta TCP da %s verso %s:%d su %s, blocca il resto"
                 % (info["app_vm_ip"], info["host"], info["port"], info["bridge"]))
    digest_seed = {
        "pool": info["pool"],
        "user": info["user"],
        "role": info["role"],
        "template_role": info["template_role"],
        "token": info["token"],
        "acls": info["acls"],
        "sys_user": info["sys_user"],
        "unit": info["unit"],
        "host": info["host"],
        "port": info["port"],
        "app_vm_ip": info["app_vm_ip"],
        "bridge": info["bridge"],
        "vmid_range": info["vmid_range"],
        "types": types_info,
    }
    return {
        "info": info,
        "lines": lines,
        "types": types_info,
        "digest_seed": digest_seed,
    }


def computer_ownership(guest, details, manifest, vmid_range, pool):
    """Classify whether a Proxmox guest is a VM computer belonging to this deployment.

    Returns (is_ours: bool, computer_id: str, reason: str).
    Every condition of plan section 2.1 must hold: qemu non-template, inside vmid_range,
    in the deployment pool, tagged with pal-<deployment> and pal-computer, and with
    description lines naming this deployment_id and a valid computer id.
    """
    if guest is None:
        return False, "", "risorsa assente"
    vmid = int(guest["vmid"])
    if guest.get("type") != "qemu":
        return False, "", "il VMID %d appartiene a un container LXC" % vmid
    if int(guest.get("template", 0) or 0):
        return False, "", "il VMID %d è un template" % vmid
    lo, hi = vmid_range
    if not (lo <= vmid <= hi):
        return False, "", "il VMID %d è fuori dall'intervallo %d..%d" % (vmid, lo, hi)
    if manifest is None or not manifest.get("deployment_id"):
        return False, "", "il VMID %d ('%s') è già occupato e non esiste uno stato locale" % (vmid, guest.get("name", ""))
    if (guest.get("pool") or "") != pool:
        return False, "", "il VMID %d ('%s') non appartiene al pool %s" % (vmid, guest.get("name", ""), pool)
    tags = [t.strip() for t in str(guest.get("tags", "") or "").replace(",", ";").split(";") if t.strip()]
    dep_tag = "pal-" + manifest["deployment"]
    if dep_tag not in tags or COMPUTER_TAG not in tags:
        return False, "", "il VMID %d ('%s') non porta i tag %s e %s" % (vmid, guest.get("name", ""), dep_tag, COMPUTER_TAG)
    desc = str((details or {}).get("description", "") or "")
    dep_id = manifest["deployment_id"]
    dep_re = re.compile(r"^pal-deployment-id:?\s+%s$" % re.escape(dep_id))
    cid_re = re.compile(r"^pal-computer:?\s+([a-z0-9][a-z0-9-]{0,30})$")
    has_dep = False
    computer_id = ""
    for raw_line in desc.splitlines():
        line = raw_line.strip()
        if dep_re.match(line):
            has_dep = True
        m_cid = cid_re.match(line)
        if m_cid:
            computer_id = m_cid.group(1)
    if not has_dep or not computer_id:
        return False, "", "il VMID %d ('%s') non porta l'identità di questa installazione nella descrizione" % (vmid, guest.get("name", ""))
    return True, computer_id, ""


def controller_pin(runner, inv):
    """SHA-256 of the controller's certificate on this node, or "" when it is missing."""
    path = os.path.join(runner.controller_etc_dir, names(inv)["deployment"], "tls.crt")
    if not os.path.isfile(path):
        return ""
    try:
        return cert_sha256(path)
    except ProvisionFailed:
        return ""


def _ensure_controller_tls(runner, state, manifest, record, info, journal, note, pal_gid):
    """Make the controller's certificate and key once (openssl on the node) and record the certificate's pin.
    The key never leaves the node: root and the pal-ctl group may read it, nobody else."""
    cert_path, key_path = record["tls_cert_path"], record["tls_key_path"]
    if record.get("tls_sha256") and os.path.isfile(cert_path) and os.path.isfile(key_path):
        # The pair is one generation: its digest is recorded only after both files are written. A stop between the
        # two writes leaves files whose pair digest matches nothing, so the pair is made again (review round 2,
        # finding 5; round 3, #8).
        if cert_sha256(cert_path) == record["tls_sha256"] and record.get("tls_pair_sha256") == _pair_sha256(cert_path, key_path):
            note("certificato", "controller", "riusata")
            return False
        # Records of 0.1.6 and 0.1.7 have no pair digest: adopt the pair when both files are the recorded ones.
        if (not record.get("tls_pair_sha256") and cert_sha256(cert_path) == record["tls_sha256"]
                and record.get("tls_key_sha256") and owned_state(key_path, [record["tls_key_sha256"]]) == "same"
                and owned_state(cert_path, [record.get("tls_cert_sha256")]) == "same"):
            record["tls_pair_sha256"] = _pair_sha256(cert_path, key_path)
            _save_record(manifest, state, record)
            note("certificato", "controller", "riusata")
            return False
    journal("computers_tls", "intent", target=cert_path)
    work = os.path.join(state.dir, "tls-new")
    os.makedirs(work, mode=0o700, exist_ok=True)
    tmp_key, tmp_cert = os.path.join(work, "tls.key"), os.path.join(work, "tls.crt")
    try:
        res = runner.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                          "-days", "3650", "-subj", "/CN=pal-controller-%s" % info["deployment"],
                          "-addext", "subjectAltName=IP:%s" % info["host"], "-keyout", tmp_key, "-out", tmp_cert], timeout=60)
        if not res.ok or not os.path.isfile(tmp_key) or not os.path.isfile(tmp_cert):
            journal("computers_tls", "failed", target=cert_path)
            raise ProvisionFailed("Creazione del certificato del controller fallita: %s" % (res.err or res.out).strip()[:200])
        with open(tmp_key, encoding="ascii") as fh:
            key_text = fh.read()
        with open(tmp_cert, encoding="ascii") as fh:
            cert_text = fh.read()
    finally:
        for path in (tmp_key, tmp_cert):
            if os.path.exists(path):
                os.unlink(path)
    _write_tracked(key_path, key_text, record, "tls_key_sha256", "tls_key_earlier_sha256", manifest, state, 0o640, runner, gid=pal_gid)
    _write_tracked(cert_path, cert_text, record, "tls_cert_sha256", "tls_cert_earlier_sha256", manifest, state, 0o644, runner)
    record["tls_sha256"] = cert_sha256(cert_path)
    record["tls_pair_sha256"] = _pair_sha256(cert_path, key_path)
    # Saved with the pair: a run that stops before the restart still restarts on the next run (review round 3, #9).
    record["restart_pending"] = True
    _save_record(manifest, state, record)
    journal("computers_tls", "done", target=cert_path)
    note("certificato", "controller", "creata")
    return True


def _pair_sha256(cert_path, key_path):
    digest = hashlib.sha256()
    for path in (cert_path, key_path):
        with open(path, "rb") as fh:
            digest.update(hashlib.sha256(fh.read()).digest())
    return digest.hexdigest()


def cert_sha256(cert_path):
    """Return the lowercase SHA-256 hex digest of the first DER certificate in a PEM file."""
    try:
        with open(cert_path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError as err:
        raise ProvisionFailed("Impossibile leggere il certificato del nodo %s: %s" % (cert_path, err.strerror or err))
    match = re.search(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", text, re.S)
    if not match:
        raise ProvisionFailed("Il file %s non contiene un certificato PEM valido." % cert_path)
    try:
        der = base64.b64decode("".join(match.group(1).split()), validate=True)
    except ValueError:
        raise ProvisionFailed("Certificato PEM corrotto in %s." % cert_path)
    if not der:
        raise ProvisionFailed("Certificato vuoto in %s." % cert_path)
    return hashlib.sha256(der).hexdigest()


def firewall_helper_path(runner, deployment):
    return os.path.join(runner.sbin_dir, "pal-ctl-net-%s" % deployment)


def firewall_helper_script(inv):
    """Return the idempotent POSIX sh firewall helper for the node controller."""
    info = names(inv)
    return """#!/bin/sh
# Managed by proxmox-agent-lab (%(deployment)s). Firewall for the node controller on %(bridge)s.
# Only the app VM (%(app_vm_ip)s) may reach %(host)s:%(port)d over %(bridge)s; local loopback stays allowed.
BR=%(bridge)s
GW=%(host)s
APP=%(app_vm_ip)s
PORT=%(port)d
ACTION="$1"
[ "$ACTION" = up ] && set -e
rule() {
  if [ "$ACTION" = up ]; then
    iptables -w 5 -t filter -C "$@" 2>/dev/null || iptables -w 5 -t filter -I "$@"
  else
    iptables -w 5 -t filter -D "$@" 2>/dev/null || true
  fi
}
# Insert DROP first, then ACCEPT above it, so ACCEPT always comes before DROP on INPUT.
rule INPUT ! -i lo -p tcp --dport "$PORT" -m conntrack --ctstate NEW -j DROP
rule INPUT -i "$BR" -s "$APP" -d "$GW" -p tcp --dport "$PORT" -m conntrack --ctstate NEW -j ACCEPT
""" % info


def unit_file_path(runner):
    return os.path.join(runner.systemd_dir, "pal-controller@.service")


def unit_file_text(runner, release_dir):
    """Return the hardened systemd template unit for pal-controller@<deployment>.service."""
    helper_tpl = os.path.join(runner.sbin_dir, "pal-ctl-net-%i")
    etc_tpl = os.path.join(runner.controller_etc_dir, "%i")
    cfg_tpl = os.path.join(etc_tpl, "config.json")
    py_cmd = (
        "import runpy, sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "sys.argv = ['pal.controller'] + sys.argv[2:]; "
        "runpy.run_module('pal.controller', run_name='__main__')"
    )
    return "\n".join([
        "[Unit]",
        "Description=proxmox-agent-lab node controller (%i)",
        "After=network-online.target pveproxy.service",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        "User=%s" % SYS_USER,
        "Group=%s" % SYS_USER,
        "WorkingDirectory=%s" % release_dir,
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectHome=yes",
        "PrivateTmp=yes",
        "ReadOnlyPaths=%s" % etc_tpl,
        "ExecStartPre=+%s up" % helper_tpl,
        'ExecStart=/usr/bin/python3 -I -B -c "%s" %s --config %s' % (py_cmd, release_dir, cfg_tpl),
        "ExecStopPost=+%s down" % helper_tpl,
        "Restart=on-failure",
        "RestartSec=3",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ])


def controller_config(inv, manifest, release, runner, tls_sha256):
    """Build the controller config.json dict matching plan section 3."""
    info = names(inv)
    comp = inv["computers"]
    dep_etc = os.path.join(runner.controller_etc_dir, info["deployment"])
    return {
        "deployment": info["deployment"],
        "deployment_id": manifest["deployment_id"],
        "node": inv["node"],
        "pool": info["pool"],
        "bridge": info["bridge"],
        "storage": info["storage"],
        "vmid_range": list(comp["vmid_range"]),
        "quota": {
            "computers": comp["max_computers"],
            "cores": comp["max_cores"],
            "memory_mb": comp["max_memory_mb"],
            "disk_gb": comp["max_disk_gb"],
        },
        "reserve_memory_mb": comp["reserve_memory_mb"],
        "types": [dict(t) for t in comp["types"]],
        "listen": {
            "host": info["host"],
            "port": info["port"],
        },
        "app_vm_ip": info["app_vm_ip"],
        "api": {
            "url": "https://127.0.0.1:8006",
            "token_id": info["token_id"],
            "token_file": os.path.join(dep_etc, "token"),
            "tls_sha256": tls_sha256,
        },
        "secret_file": os.path.join(dep_etc, "secret"),
        "version": release,
        "network": _controller_network(inv),
    }


def _controller_network(inv):
    """Network block of the controller config when the inventory gives computers an address range."""
    rng = inv["computers"].get("ip_range")
    if not rng:
        return None
    net = inv["network"]
    return {"ip_range": list(rng), "gateway": net["gateway"], "prefix": net["net"].prefixlen, "dns": list(net["dns"])}


# ------------------------------------------------------------------ helpers
def _split_privs(text):
    return [p.strip() for p in re.split(r"[,;\s]+", str(text or "")) if p.strip()]


def _json_cmd(pve, argv, what):
    res = pve.r.run(argv)
    if not res.ok:
        raise ProvisionFailed("Lettura fallita (%s): %s" % (what, (res.err or res.out).strip()[:300]))
    try:
        return json.loads(res.out)
    except ValueError:
        raise ProvisionFailed("Risposta non JSON da %s" % what)


def _sys_user_gid(runner, username):
    if runner.simulated or not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return None
    try:
        import pwd
        return pwd.getpwnam(username).pw_gid
    except (ImportError, KeyError):
        return None


def _chown_if_live_root(runner, path, uid, gid):
    if runner.simulated or not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    if gid is None or not hasattr(os, "chown"):
        return
    with contextlib.suppress(OSError):
        os.chown(path, uid, gid)


def _chmod_safe(path, mode):
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def _blocked_ancestor(path):
    """The first folder on the way to `path` that other users cannot enter, or None. The controller runs as pal-ctl,
    not root: a folder without the 'others may enter' bit stops it before Python starts (systemd 200/CHDIR)."""
    import stat
    current = os.path.abspath(path)
    chain = []
    while True:
        chain.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for folder in reversed(chain):
        try:
            if not os.stat(folder).st_mode & stat.S_IXOTH:
                return folder
        except OSError:
            return folder
    return None


def _safe_release_dir(runner, release):
    safe = re.sub(r"[^A-Za-z0-9_.+-]", "-", str(release or "dev")).strip(".")
    if not safe:
        safe = "dev"
    return os.path.join(runner.controller_opt_dir, safe)


def _read_controller_tree(payload_path):
    """Read pal/controller files from the verified unpacked tree, or from payload tar.gz."""
    here = os.path.dirname(os.path.abspath(__file__))
    unpacked = os.path.join(here, "controller")
    files = {}
    if os.path.isdir(unpacked):
        for root, dirs, names_list in os.walk(unpacked, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for fname in sorted(names_list):
                if fname.endswith((".pyc", ".pyo")):
                    continue
                full = os.path.join(root, fname)
                if os.path.islink(full) or not os.path.isfile(full):
                    raise ProvisionFailed("File non valido nel codice del controller: %s" % full)
                rel = os.path.relpath(full, unpacked).replace("\\", "/")
                with open(full, "rb") as fh:
                    files[rel] = fh.read()
        if files:
            return files
    if payload_path and os.path.isfile(payload_path):
        with tarfile.open(payload_path, "r:*") as tar:
            for member in tar.getmembers():
                raw_name = member.name.lstrip("./")
                if raw_name.startswith("/") or ".." in raw_name.split("/"):
                    continue
                if not raw_name.startswith("pal/controller/"):
                    continue
                rel = raw_name[len("pal/controller/"):]
                if not rel or "__pycache__" in rel.split("/") or rel.endswith((".pyc", ".pyo")):
                    continue
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ProvisionFailed("Voce non ammessa in pal/controller nel payload: %s" % raw_name)
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                with extracted:
                    files[rel] = extracted.read()
        if files:
            return files
    raise ProvisionFailed("Il payload verificato non contiene il codice del controller (pal/controller).")


def _tree_digest(files):
    h = hashlib.sha256()
    for rel, data in sorted(files.items()):
        h.update(("%s\0%s\n" % (rel, hashlib.sha256(data).hexdigest())).encode("utf-8"))
    return h.hexdigest()


def _installed_tree_matches(release_dir, expected_files):
    init_file = os.path.join(release_dir, "pal", "__init__.py")
    ctl_dir = os.path.join(release_dir, "pal", "controller")
    if not os.path.isfile(init_file) or not os.path.isdir(ctl_dir):
        return False
    actual = {}
    for root, dirs, names_list in os.walk(ctl_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for fname in sorted(names_list):
            if fname.endswith((".pyc", ".pyo")):
                continue
            full = os.path.join(root, fname)
            if os.path.islink(full) or not os.path.isfile(full):
                return False
            rel = os.path.relpath(full, ctl_dir).replace("\\", "/")
            with open(full, "rb") as fh:
                actual[rel] = fh.read()
    return actual == expected_files


def _install_controller_code(runner, release_dir, payload_path):
    """Install pal/controller into release_dir atomically. Return 'created', 'updated', or 'unchanged'."""
    files = _read_controller_tree(payload_path)
    if _installed_tree_matches(release_dir, files):
        return "unchanged", _tree_digest(files)
    existed = os.path.exists(release_dir)
    # Every folder created here gets 755 explicitly: the launcher may run with a strict umask, and the controller user
    # must be able to walk the whole path to its code.
    parent = os.path.dirname(runner.controller_opt_dir)
    for folder in (parent, runner.controller_opt_dir):
        os.makedirs(folder, mode=0o755, exist_ok=True)
        _chmod_safe(folder, 0o755)
        _chown_if_live_root(runner, folder, 0, 0)
    stage = "%s.new-%s" % (release_dir, uuid.uuid4().hex[:8])
    try:
        pal_dir = os.path.join(stage, "pal")
        ctl_dir = os.path.join(pal_dir, "controller")
        os.makedirs(ctl_dir, mode=0o755, exist_ok=True)
        init_path = os.path.join(pal_dir, "__init__.py")
        with open(init_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("")
        _chmod_safe(init_path, 0o644)
        for rel, data in sorted(files.items()):
            dest = os.path.join(ctl_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), mode=0o755, exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(data)
            _chmod_safe(dest, 0o644)
        for root, dirs, names_list in os.walk(stage):
            _chmod_safe(root, 0o755)
            _chown_if_live_root(runner, root, 0, 0)
            for fname in names_list:
                fpath = os.path.join(root, fname)
                _chmod_safe(fpath, 0o644)
                _chown_if_live_root(runner, fpath, 0, 0)
        old = None
        if os.path.exists(release_dir):
            old = "%s.old-%s" % (release_dir, uuid.uuid4().hex[:8])
            os.replace(release_dir, old)
        try:
            os.replace(stage, release_dir)
        except BaseException:
            if old and os.path.exists(old) and not os.path.exists(release_dir):
                os.replace(old, release_dir)
            raise
        if old:
            shutil.rmtree(old, ignore_errors=True)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return ("updated" if existed else "created"), _tree_digest(files)


def _get_or_init_record(manifest, info, runner, release_dir):
    existing = next((c for c in manifest.get("node_changes", []) if c.get("kind") == "computers"), None)
    record = dict(existing) if existing else {"kind": "computers"}
    dep_etc = os.path.join(runner.controller_etc_dir, info["deployment"])
    record.update({
        "kind": "computers",
        "deployment": info["deployment"],
        "pool": info["pool"],
        "user": info["user"],
        "roles": [info["role"], info["template_role"], info["node_role"]],
        "token": info["token"],
        "token_id": info["token_id"],
        "acls": [{"path": path, "role": role, "user": info["user"], "token": info["token_id"]} for path, role in info["acls"]],
        "sys_user": info["sys_user"],
        "unit": info["unit"],
        "unit_path": unit_file_path(runner),
        "helper": firewall_helper_path(runner, info["deployment"]),
        "etc_dir": dep_etc,
        "config_path": os.path.join(dep_etc, "config.json"),
        "secret_path": os.path.join(dep_etc, "secret"),
        "token_path": os.path.join(dep_etc, "token"),
        "tls_cert_path": os.path.join(dep_etc, "tls.crt"),
        "tls_key_path": os.path.join(dep_etc, "tls.key"),
        "release_dir": release_dir,
        "listen_host": info["host"],
        "listen_port": info["port"],
        "vmid_range": list(info["vmid_range"]),
    })
    prev_dirs = list(record.get("release_dirs", []))
    if release_dir not in prev_dirs:
        prev_dirs.append(release_dir)
    record["release_dirs"] = prev_dirs
    return record


def _save_record(manifest, state, record):
    manifest["node_changes"] = [c for c in manifest.get("node_changes", []) if c.get("kind") != "computers"]
    manifest["node_changes"].append(record)
    state.save(manifest)


def _safe_owned_state(path, accepted):
    parent = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(parent):
        return "absent"
    return owned_state(path, accepted)


def _safe_unlink_owned(path, accepted):
    parent = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(parent):
        return "absent"
    return unlink_owned(path, accepted)


def _write_tracked(path, text, record, sha_key, earlier_key, manifest, state, mode, runner, gid=None, journal=None, step=None):
    """Record digest before writing via write_owned; refuse to overwrite foreign content."""
    wanted = hashlib.sha256(text.encode("utf-8")).hexdigest()
    prev_sha = record.get(sha_key)
    prev_earlier = list(record.get(earlier_key, []))
    if _safe_owned_state(path, [wanted]) == "same":
        if prev_sha != wanted:
            ours = [d for d in dict.fromkeys(([prev_sha] if prev_sha else []) + prev_earlier) if d and d != wanted]
            record[sha_key] = wanted
            record[earlier_key] = ours
            _save_record(manifest, state, record)
        return "unchanged"
    ours = []
    if prev_sha:
        ours.append(prev_sha)
    ours.extend(prev_earlier)
    ours = [d for d in dict.fromkeys(ours) if d and d != wanted]
    if journal and step:
        journal(step, "intent", target=path)
    record[sha_key] = wanted
    record[earlier_key] = ours
    _save_record(manifest, state, record)
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    outcome = write_owned(path, text, accepted=ours, mode=mode)
    if outcome == "foreign":
        if prev_sha is None:
            record.pop(sha_key, None)
        else:
            record[sha_key] = prev_sha
        record[earlier_key] = prev_earlier
        _save_record(manifest, state, record)
        if journal and step:
            journal(step, "failed", target=path, note="foreign file")
        raise ProvisionFailed(
            "Il file %s esiste già e non è stato scritto da questa installazione: non viene sovrascritto." % path,
            hint="Controllare chi lo ha creato o modificato. Per farlo riscrivere dall'installer, spostarlo altrove e ripetere.",
        )
    if gid is not None:
        _chown_if_live_root(runner, path, 0, gid)
    else:
        _chown_if_live_root(runner, path, 0, 0)
    if journal and step:
        journal(step, "done", target=path)
    return outcome


# ------------------------------------------------------------------ install
def install(pve, inv, state, manifest, release, payload, journal, note, sleep, deadlines):
    """Install and start the node controller and all its Proxmox objects idempotently.

    Returns the shared HMAC secret (64 hex chars) for guest_env without ever logging it.
    """
    runner = pve.r
    info = names(inv)
    release_dir = _safe_release_dir(runner, release)
    record = _get_or_init_record(manifest, info, runner, release_dir)
    _save_record(manifest, state, record)

    # 1. Pool
    pools = {p["poolid"] for p in pve.pvesh("/pools")}
    if info["pool"] not in pools:
        journal("computers_pool", "intent", target=info["pool"])
        res = runner.run(["pvesh", "create", "/pools", "--poolid", info["pool"],
                          "--comment", "proxmox-agent-lab %s" % info["deployment"]])
        if not res.ok:
            journal("computers_pool", "failed", target=info["pool"])
            raise ProvisionFailed("Creazione del pool %s fallita: %s" % (info["pool"], (res.err or res.out).strip()[:200]))
        journal("computers_pool", "done", target=info["pool"])
        note("pool PVE", info["pool"], "creata")
    else:
        note("pool PVE", info["pool"], "riusata")

    # 2. Roles (read node's known privilege set first and drop unknown names)
    roles_raw = _json_cmd(pve, ["pveum", "role", "list", "--output-format", "json"], "pveum role list")
    existing_roles = {r["roleid"]: set(_split_privs(r.get("privs", ""))) for r in roles_raw}
    known_privs = set().union(*existing_roles.values()) if existing_roles else set()
    for role_name, wanted_privs in ((info["role"], COMPUTER_PRIVS), (info["template_role"], TEMPLATE_PRIVS),
                                    (info["node_role"], NODE_PRIVS)):
        kept = [p for p in wanted_privs if not known_privs or p in known_privs]
        dropped = [p for p in wanted_privs if known_privs and p not in known_privs]
        if not kept:
            raise ProvisionFailed("Nessun privilegio riconosciuto sul nodo per il ruolo %s." % role_name)
        detail = ("privilegi non riconosciuti sul nodo omessi: %s" % ", ".join(dropped)) if dropped else ""
        priv_arg = ",".join(kept)
        if role_name not in existing_roles:
            journal("computers_role", "intent", target=role_name)
            res = runner.run(["pveum", "role", "add", role_name, "-privs", priv_arg])
            if not res.ok:
                journal("computers_role", "failed", target=role_name)
                raise ProvisionFailed("Creazione del ruolo %s fallita: %s" % (role_name, (res.err or res.out).strip()[:200]))
            journal("computers_role", "done", target=role_name)
            note("ruolo PVE", role_name, "creata", detail)
        elif existing_roles[role_name] != set(kept):
            journal("computers_role", "intent", target=role_name)
            res = runner.run(["pveum", "role", "modify", role_name, "-privs", priv_arg])
            if not res.ok:
                journal("computers_role", "failed", target=role_name)
                raise ProvisionFailed("Aggiornamento del ruolo %s fallito: %s" % (role_name, (res.err or res.out).strip()[:200]))
            journal("computers_role", "done", target=role_name)
            note("ruolo PVE", role_name, "riparata", detail)
        else:
            note("ruolo PVE", role_name, "riusata", detail)

    # 3. Proxmox user
    users = {u["userid"] for u in _json_cmd(pve, ["pveum", "user", "list", "--output-format", "json"], "pveum user list")}
    if info["user"] not in users:
        journal("computers_user", "intent", target=info["user"])
        res = runner.run(["pveum", "user", "add", info["user"],
                          "--comment", "proxmox-agent-lab controller (%s)" % info["deployment"]])
        if not res.ok:
            journal("computers_user", "failed", target=info["user"])
            raise ProvisionFailed("Creazione dell'utente Proxmox %s fallita: %s" % (info["user"], (res.err or res.out).strip()[:200]))
        journal("computers_user", "done", target=info["user"])
        note("utente PVE", info["user"], "creata")
    else:
        note("utente PVE", info["user"], "riusata")

    # 4. System user pal-ctl (needed before writing root:pal-ctl 0640 files)
    if not runner.run(["id", "-u", SYS_USER]).ok:
        journal("computers_sysuser", "intent", target=SYS_USER)
        res = runner.run(["useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin", SYS_USER])
        if not res.ok:
            journal("computers_sysuser", "failed", target=SYS_USER)
            raise ProvisionFailed("Creazione dell'utente di sistema %s fallita: %s" % (SYS_USER, (res.err or res.out).strip()[:200]))
        journal("computers_sysuser", "done", target=SYS_USER)
        note("utente sistema", SYS_USER, "creata")
    else:
        note("utente sistema", SYS_USER, "riusata")

    pal_gid = _sys_user_gid(runner, SYS_USER)
    dep_etc = record["etc_dir"]
    os.makedirs(runner.controller_etc_dir, mode=0o755, exist_ok=True)
    _chmod_safe(runner.controller_etc_dir, 0o755)
    _chown_if_live_root(runner, runner.controller_etc_dir, 0, 0)
    os.makedirs(dep_etc, mode=0o750, exist_ok=True)
    _chmod_safe(dep_etc, 0o750)
    _chown_if_live_root(runner, dep_etc, 0, pal_gid)

    restart_needed = False

    # 5. Proxmox API token (privsep=1; secret written directly to 0640 file, never logged)
    tokens_raw = _json_cmd(pve, ["pveum", "user", "token", "list", info["user"], "--output-format", "json"], "pveum user token list")
    existing_tokens = {t["tokenid"] for t in tokens_raw}
    token_path = record["token_path"]
    token_file_ok = False
    if os.path.isfile(token_path) and not os.path.islink(token_path):
        with open(token_path, "r", encoding="utf-8") as fh:
            token_content = fh.read()
        if token_content.strip():
            token_file_ok = True
            token_digest = hashlib.sha256(token_content.encode("utf-8")).hexdigest()
            if not record.get("token_sha256"):
                record["token_sha256"] = token_digest
                _save_record(manifest, state, record)
    if info["token"] in existing_tokens and token_file_ok:
        note("token PVE", info["token_id"], "riusata")
    else:
        journal("computers_token", "intent", target=info["token_id"])
        if info["token"] in existing_tokens:
            rem = runner.run(["pveum", "user", "token", "remove", info["user"], info["token"]])
            if not rem.ok:
                journal("computers_token", "failed", target=info["token_id"])
                raise ProvisionFailed("Rimozione del token esistente %s fallita: %s"
                                      % (info["token_id"], (rem.err or rem.out).strip()[:200]))
        add_res = runner.run(["pveum", "user", "token", "add", info["user"], info["token"],
                              "--privsep", "1", "--output-format", "json"])
        if not add_res.ok:
            journal("computers_token", "failed", target=info["token_id"])
            raise ProvisionFailed("Creazione del token %s fallita (codice %d)." % (info["token_id"], add_res.rc))
        try:
            token_payload = json.loads(add_res.out)
            token_value = str(token_payload.get("value", "")).strip()
        except ValueError:
            token_value = ""
        if not token_value:
            journal("computers_token", "failed", target=info["token_id"])
            raise ProvisionFailed("Proxmox non ha restituito il valore del token %s." % info["token_id"])
        _write_tracked(token_path, token_value + "\n", record, "token_sha256", "token_earlier_sha256",
                       manifest, state, 0o640, runner, gid=pal_gid)
        token_value = ""  # drop reference promptly
        restart_needed = True
        journal("computers_token", "done", target=info["token_id"])
        note("token PVE", info["token_id"], "creata")

    # 6. ACLs for user AND token
    acls_raw = _json_cmd(pve, ["pveum", "acl", "list", "--output-format", "json"], "pveum acl list")
    existing_acls = {(a.get("path"), a.get("type"), a.get("ugid"), a.get("roleid")) for a in acls_raw}
    missing_acls = []
    for path, role_name in info["acls"]:
        if (path, "user", info["user"], role_name) not in existing_acls:
            missing_acls.append(("user", path, info["user"], role_name))
        if (path, "token", info["token_id"], role_name) not in existing_acls:
            missing_acls.append(("token", path, info["token_id"], role_name))
    if missing_acls:
        journal("computers_acls", "intent", target=info["deployment"])
        for kind, path, ugid, role_name in missing_acls:
            flag = "--users" if kind == "user" else "--tokens"
            res = runner.run(["pveum", "acl", "modify", path, flag, ugid, "--roles", role_name])
            if not res.ok:
                journal("computers_acls", "failed", target=path)
                raise ProvisionFailed("Impostazione ACL %s (%s) fallita: %s"
                                      % (path, ugid, (res.err or res.out).strip()[:200]))
        journal("computers_acls", "done", target=info["deployment"])
        note("ACL PVE", "%d voci" % len(missing_acls), "creata")
    else:
        note("ACL PVE", "%d percorsi" % len(info["acls"]), "riusata")

    # 7. Shared HMAC secret (32 random bytes hex, 0640 root:pal-ctl, never logged)
    secret_path = record["secret_path"]
    shared_secret = ""
    if os.path.isfile(secret_path) and not os.path.islink(secret_path):
        with open(secret_path, "r", encoding="utf-8") as fh:
            raw_sec = fh.read()
        cand = raw_sec.strip()
        if HEX64_RE.match(cand):
            shared_secret = cand
            sec_digest = hashlib.sha256(raw_sec.encode("utf-8")).hexdigest()
            if not record.get("secret_sha256"):
                record["secret_sha256"] = sec_digest
                _save_record(manifest, state, record)
    if shared_secret:
        note("segreto", "controller", "riusata")
    else:
        journal("computers_secret", "intent", target=secret_path)
        shared_secret = secrets.token_hex(32)
        _write_tracked(secret_path, shared_secret + "\n", record, "secret_sha256", "secret_earlier_sha256",
                       manifest, state, 0o640, runner, gid=pal_gid)
        restart_needed = True
        journal("computers_secret", "done", target=secret_path)
        note("segreto", "controller", "creata")

    # 7b. The controller's own TLS certificate (made once with openssl on the node; the console pins it)
    _ensure_controller_tls(runner, state, manifest, record, info, journal, note, pal_gid)
    if record.get("restart_pending"):
        restart_needed = True  # a running controller keeps the old pair in memory (review round 2, finding 5)
    # Releases whose console speaks to the controller over pinned TLS. A release rollback to any other release
    # would pair an HTTP-only console with this HTTPS controller (review round 2, finding 4): ops refuses it.
    tls_releases = manifest.setdefault("controller_tls_releases", [])
    if release not in tls_releases:
        tls_releases.append(release)
        state.save(manifest)

    # 8. Controller code in /usr/local/lib/proxmox-agent-lab/controller/<release>/pal/controller
    files = _read_controller_tree(payload)
    code_sha = _tree_digest(files)
    if _installed_tree_matches(release_dir, files):
        if record.get("code_sha256") != code_sha:
            record["code_sha256"] = code_sha
            _save_record(manifest, state, record)
        note("codice", "controller %s" % release, "riusata")
    else:
        journal("computers_code", "intent", target=release_dir)
        code_outcome, code_sha = _install_controller_code(runner, release_dir, payload)
        record["code_sha256"] = code_sha
        _save_record(manifest, state, record)
        journal("computers_code", "done", target=release_dir)
        restart_needed = True
        note("codice", "controller %s" % release, "creata" if code_outcome == "created" else "riparata")
    if not runner.simulated and os.name == "posix":
        blocked = _blocked_ancestor(os.path.join(release_dir, "pal", "controller"))
        if blocked:
            raise ProvisionFailed("L'utente pal-ctl non può entrare nella cartella %s, sul percorso del codice del controller." % blocked,
                                  "Dare il permesso di attraversamento (chmod o+x %s) oppure segnalare il problema." % blocked)

    # 9. Controller config.json (0640 root:pal-ctl) with pinned TLS fingerprint
    tls_sha = cert_sha256(runner.pve_cert_path)
    config_doc = controller_config(inv, manifest, release, runner, tls_sha)
    config_doc["tls"] = {"cert": record["tls_cert_path"], "key": record["tls_key_path"]}
    cfg_text = json.dumps(config_doc, indent=2, sort_keys=True) + "\n"
    cfg_outcome = _write_tracked(record["config_path"], cfg_text, record, "config_sha256", "config_earlier_sha256",
                                 manifest, state, 0o640, runner, gid=pal_gid, journal=journal, step="computers_config")
    if cfg_outcome == "unchanged":
        note("configurazione", "controller", "riusata")
    else:
        restart_needed = True
        note("configurazione", "controller", "creata" if cfg_outcome == "created" else "riparata")

    # 10. Firewall helper /usr/local/sbin/pal-ctl-net-<deployment>
    helper_text = firewall_helper_script(inv)
    helper_outcome = _write_tracked(record["helper"], helper_text, record, "helper_sha256", "helper_earlier_sha256",
                                    manifest, state, 0o755, runner, journal=journal, step="computers_firewall")
    if helper_outcome == "unchanged":
        note("firewall", "helper controller", "riusata")
    else:
        restart_needed = True
        note("firewall", "helper controller", "creata" if helper_outcome == "created" else "riparata")

    # 11. Systemd template unit /etc/systemd/system/pal-controller@.service
    unit_text = unit_file_text(runner, release_dir)
    unit_outcome = _write_tracked(record["unit_path"], unit_text, record, "unit_sha256", "unit_earlier_sha256",
                                  manifest, state, 0o644, runner, journal=journal, step="computers_unit")
    unit_changed = unit_outcome != "unchanged"
    if unit_changed:
        restart_needed = True
        note("unità systemd", "pal-controller@.service", "creata" if unit_outcome == "created" else "riparata")
    else:
        note("unità systemd", "pal-controller@.service", "riusata")

    # 12. Enable and start (or restart if anything changed)
    active = runner.run(["systemctl", "is-active", info["unit"]]).ok
    if unit_changed or restart_needed or not active:
        journal("computers_service", "intent", target=info["unit"])
        if unit_changed:
            dr = runner.run(["systemctl", "daemon-reload"])
            if not dr.ok:
                journal("computers_service", "failed", target=info["unit"])
                raise ProvisionFailed("systemctl daemon-reload fallito: %s" % (dr.err or dr.out).strip()[:200])
        if active and restart_needed:
            res = runner.run(["systemctl", "restart", info["unit"]])
        else:
            res = runner.run(["systemctl", "enable", "--now", info["unit"]])
        if not res.ok:
            journal("computers_service", "failed", target=info["unit"])
            raise ProvisionFailed("Avvio del servizio %s fallito: %s" % (info["unit"], (res.err or res.out).strip()[:200]))
        journal("computers_service", "done", target=info["unit"])
        note("servizio", info["unit"], "riparata" if active else "creata")
    else:
        note("servizio", info["unit"], "riusata")

    # 13. Health check GET /v1/health from the node over HTTPS with the pinned certificate (retry up to 30 s)
    url = "https://%s:%d/v1/health" % (info["host"], info["port"])
    deadline = (deadlines or {}).get("controller", 30)
    waited = 0
    delay = 2
    last = ""
    while True:
        status, body = runner.http("GET", url, timeout=5, pin=record["tls_sha256"])
        ok = False
        if status == 200:
            try:
                ok = bool(json.loads(body).get("ok"))
            except ValueError:
                ok = False
        if ok:
            break
        last = "HTTP %s %s" % (status, body[:120])
        if waited >= deadline:
            raise NotReady(
                "Controller computer su richiesta non pronto dopo %d secondi (%s). Ultimo esito: %s" % (deadline, url, last),
                hint="Controllare il servizio sul nodo: systemctl status %s" % info["unit"],
            )
        sleep(delay)
        waited += delay
    if record.pop("restart_pending", None):
        _save_record(manifest, state, record)  # the running controller answered with the pinned certificate
    note("controller", "salute %s:%d" % (info["host"], info["port"]), "pronto")
    return shared_secret


# ------------------------------------------------------------------- status
def controller_status(pve, inv):
    """Return (ok, one_line_summary) for the node controller unit and /v1/health."""
    info = names(inv)
    res = pve.r.run(["systemctl", "is-active", info["unit"]])
    unit_state = (res.out or res.err).strip().splitlines()[0] if (res.out or res.err).strip() else "inactive"
    unit_ok = res.ok and unit_state == "active"
    url = "https://%s:%d/v1/health" % (info["host"], info["port"])
    pin = controller_pin(pve.r, inv)
    status, body = pve.r.http("GET", url, timeout=5, pin=pin) if pin else (0, "certificato del controller assente")
    health_ok = False
    health_desc = "HTTP %s" % status
    if status == 200:
        try:
            parsed = json.loads(body)
            health_ok = bool(parsed.get("ok"))
            health_desc = "ok (nodo=%s, versione=%s)" % (parsed.get("node", "?"), parsed.get("version", "?")) if health_ok else "risposta ok=false"
        except ValueError:
            health_desc = "risposta non JSON"
    elif status == 0:
        health_desc = "irraggiungibile"
    ok = unit_ok and health_ok
    line = "  %-4s controller %s (%s:%d): unità=%s, salute=%s" % (
        "OK" if ok else "KO", info["unit"], info["host"], info["port"], unit_state, health_desc
    )
    return ok, line


# ------------------------------------------------------------------- remove
def _accepted_digests(change, sha_key, earlier_key):
    out = []
    if change.get(sha_key):
        out.append(change[sha_key])
    out.extend(change.get(earlier_key, []))
    return [d for d in out if d]


def remove_computers(pve, change):
    """Tear down controller unit, helper, files, code, ACLs, token, user, roles and empty pool.

    Returns a list of Italian failure messages (empty when everything was removed cleanly).
    Anything modified by someone else after installation is left untouched and reported.
    """
    runner = pve.r
    failures = []
    unit = change["unit"]
    unit_path = change["unit_path"]
    helper = change["helper"]

    helper_ours = _accepted_digests(change, "helper_sha256", "helper_earlier_sha256")
    unit_ours = _accepted_digests(change, "unit_sha256", "unit_earlier_sha256")
    helper_state = _safe_owned_state(helper, helper_ours)
    unit_state = _safe_owned_state(unit_path, unit_ours)

    # Check BOTH helper and unit BEFORE calling systemctl disable --now: ExecStopPost runs the
    # helper as root, so an edited helper or edited unit file must never be executed.
    if helper_state == "changed":
        failures.append(
            "lo script %s è stato modificato dopo l'installazione: lasciato al suo posto e non eseguito. "
            "L'unità %s non è stata fermata: controllare lo script, poi rimuoverli a mano" % (helper, unit)
        )
    if unit_state == "changed":
        failures.append(
            "il file di unità %s è stato modificato dopo l'installazione: lasciato al suo posto e non eseguito" % unit_path
        )

    if helper_state != "changed" and unit_state != "changed":
        res = runner.run(["systemctl", "disable", "--now", unit])
        if not res.ok and runner.run(["systemctl", "is-active", unit]).ok:
            failures.append("arresto di %s fallito: %s" % (unit, (res.err or res.out).strip()[:200]))
        if _safe_unlink_owned(helper, helper_ours) == "changed":
            failures.append("lo script %s è stato modificato dopo l'installazione: lasciato al suo posto" % helper)
        if _safe_unlink_owned(unit_path, unit_ours) == "changed":
            failures.append("il file di unità %s è stato modificato dopo l'installazione: lasciato al suo posto" % unit_path)
        runner.run(["systemctl", "daemon-reload"])

    # Config and secret files (removed only when digest matches ours)
    for path_key, sha_key, earlier_key in (
        ("config_path", "config_sha256", "config_earlier_sha256"),
        ("secret_path", "secret_sha256", "secret_earlier_sha256"),
        ("token_path", "token_sha256", "token_earlier_sha256"),
        ("tls_cert_path", "tls_cert_sha256", "tls_cert_earlier_sha256"),
        ("tls_key_path", "tls_key_sha256", "tls_key_earlier_sha256"),
    ):
        path = change.get(path_key, "")
        if not path:
            continue
        ours = _accepted_digests(change, sha_key, earlier_key)
        if _safe_unlink_owned(path, ours) == "changed":
            failures.append("il file %s è stato modificato dopo l'installazione: lasciato al suo posto" % path)
    etc_dir = change.get("etc_dir", "")
    if etc_dir and os.path.isdir(etc_dir) and not os.path.islink(etc_dir):
        with contextlib.suppress(OSError):
            os.rmdir(etc_dir)

    # Controller code folder(s)
    # Code installed by 0.1.14 or earlier sits in the legacy folder: it is ours too.
    opt_roots = [os.path.abspath(p) for p in (runner.controller_opt_dir, *getattr(runner, "legacy_controller_opt_dirs", ()))]
    release_dirs = list(change.get("release_dirs", []))
    if change.get("release_dir") and change["release_dir"] not in release_dirs:
        release_dirs.append(change["release_dir"])
    for rdir in release_dirs:
        abs_rdir = os.path.abspath(rdir)
        inside = False
        for opt_root in opt_roots:
            try:
                inside = inside or (os.path.commonpath([opt_root, abs_rdir]) == opt_root and abs_rdir != opt_root)
            except ValueError:
                pass
        if inside and os.path.isdir(abs_rdir) and not os.path.islink(abs_rdir):
            try:
                shutil.rmtree(abs_rdir)
            except OSError as err:
                failures.append("rimozione della cartella %s fallita: %s" % (rdir, err))

    # ACLs
    acl_res = runner.run(["pveum", "acl", "list", "--output-format", "json"])
    existing_acls = set()
    if acl_res.ok:
        try:
            existing_acls = {(a.get("path"), a.get("type"), a.get("ugid"), a.get("roleid")) for a in json.loads(acl_res.out)}
        except ValueError:
            pass
    for acl in change.get("acls", []):
        path, role = acl["path"], acl["role"]
        if (path, "token", acl["token"], role) in existing_acls:
            res = runner.run(["pveum", "acl", "delete", path, "--tokens", acl["token"], "--roles", role])
            if not res.ok:
                failures.append("rimozione ACL token %s fallita: %s" % (path, (res.err or res.out).strip()[:200]))
        if (path, "user", acl["user"], role) in existing_acls:
            res = runner.run(["pveum", "acl", "delete", path, "--users", acl["user"], "--roles", role])
            if not res.ok:
                failures.append("rimozione ACL utente %s fallita: %s" % (path, (res.err or res.out).strip()[:200]))

    # Token and Proxmox user
    user = change["user"]
    token = change["token"]
    users_res = runner.run(["pveum", "user", "list", "--output-format", "json"])
    existing_users = set()
    if users_res.ok:
        try:
            existing_users = {u["userid"] for u in json.loads(users_res.out)}
        except ValueError:
            pass
    if user in existing_users:
        tok_res = runner.run(["pveum", "user", "token", "list", user, "--output-format", "json"])
        if tok_res.ok:
            try:
                toks = {t["tokenid"] for t in json.loads(tok_res.out)}
            except ValueError:
                toks = set()
            if token in toks:
                res = runner.run(["pveum", "user", "token", "remove", user, token])
                if not res.ok:
                    failures.append("rimozione del token %s!%s fallita: %s" % (user, token, (res.err or res.out).strip()[:200]))
        res = runner.run(["pveum", "user", "delete", user])
        if not res.ok:
            failures.append("rimozione dell'utente %s fallita: %s" % (user, (res.err or res.out).strip()[:200]))

    # Roles
    roles_res = runner.run(["pveum", "role", "list", "--output-format", "json"])
    existing_roles = set()
    if roles_res.ok:
        try:
            existing_roles = {r["roleid"] for r in json.loads(roles_res.out)}
        except ValueError:
            pass
    for role in change.get("roles", []):
        if role in existing_roles:
            res = runner.run(["pveum", "role", "delete", role])
            if not res.ok:
                failures.append("rimozione del ruolo %s fallita: %s" % (role, (res.err or res.out).strip()[:200]))

    # Pool (only when empty!)
    pool = change["pool"]
    pools_res = runner.run(["pvesh", "get", "/pools", "--output-format", "json"])
    existing_pools = set()
    if pools_res.ok:
        try:
            existing_pools = {p["poolid"] for p in json.loads(pools_res.out)}
        except ValueError:
            pass
    if pool in existing_pools:
        pool_info_res = runner.run(["pvesh", "get", "/pools/%s" % pool, "--output-format", "json"])
        members = []
        if pool_info_res.ok:
            try:
                members = json.loads(pool_info_res.out).get("members", [])
            except ValueError:
                members = []
        if members:
            failures.append("il pool %s non è vuoto (%d risorse rimaste): lasciato al suo posto" % (pool, len(members)))
        else:
            res = runner.run(["pvesh", "delete", "/pools/%s" % pool])
            if not res.ok:
                failures.append("rimozione del pool %s fallita: %s" % (pool, (res.err or res.out).strip()[:200]))

    return failures
