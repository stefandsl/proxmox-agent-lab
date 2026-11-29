"""Simulated Proxmox node and guests for rehearsal and tests.

Selected only with the explicit --simulate option. It answers the same command
lines the live runner sends, keeps its state in a JSON file and records every
command, so tests can prove what the installer did and did not do.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid

from .backend import Result

MUTATING = ("qm", "ifup", "ifdown", "useradd")

PVE8_PRIVS = [
    "Datastore.Allocate", "Datastore.AllocateSpace", "Datastore.AllocateTemplate", "Datastore.Audit",
    "Group.Allocate", "Mapping.Audit", "Mapping.Modify", "Mapping.Use", "Permissions.Modify",
    "Pool.Allocate", "Pool.Audit", "Realm.Allocate", "Realm.AllocateUser",
    "SDN.Allocate", "SDN.Audit", "SDN.Use",
    "Sys.AccessNetwork", "Sys.Audit", "Sys.Console", "Sys.Incoming", "Sys.Modify", "Sys.PowerMgmt", "Sys.Syslog",
    "User.Modify",
    "VM.Allocate", "VM.Audit", "VM.Backup", "VM.Clone", "VM.Config.CDROM", "VM.Config.CPU",
    "VM.Config.Cloudinit", "VM.Config.Disk", "VM.Config.HWType", "VM.Config.Memory",
    "VM.Config.Network", "VM.Config.Options", "VM.Console", "VM.Migrate", "VM.Monitor",
    "VM.PowerMgmt", "VM.Snapshot", "VM.Snapshot.Rollback",
]
PVE9_PRIVS = [p for p in PVE8_PRIVS if p not in ("VM.Monitor", "VM.Config.HWType")] + ["VM.GuestAgent.Audit"]
SIM_CERT_DER = b"SIMULATED-PVE-NODE-CERT-DER-BYTES-0123456789ABCDEF"
SIM_CERT_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    + base64.b64encode(SIM_CERT_DER).decode("ascii")
    + "\n-----END CERTIFICATE-----\n"
)
DEFAULT_INTERFACES = """auto lo
iface lo inet loopback

iface eno1 inet manual

auto vmbr0
iface vmbr0 inet static
\taddress 192.168.1.10/24
\tgateway 192.168.1.1
\tbridge-ports eno1
\tbridge-stp off
\tbridge-fd 0

source /etc/network/interfaces.d/*
"""


def _read(path):
    if not path or not os.path.isfile(path):
        return ""
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class SimCrash(BaseException):
    """Simulates the installer process dying in the middle of a step."""


def default_state(node="pve-lab-01"):
    gib = 1024 ** 3
    return {
        "node": node, "cluster": "", "version": "pve-manager/8.3.2/3e76eec21c4a14a7 (running kernel: 6.8.12-5-pve)",
        "memory": {"total": 64 * gib, "free": 48 * gib}, "cpus": 16, "rootfs_avail": 60 * gib, "ip_forward": "1",
        "storages": [
            {"storage": "local", "type": "dir", "content": "iso,vztmpl,backup,snippets", "avail": 60 * gib, "total": 100 * gib, "active": 1, "enabled": 1},
            {"storage": "local-lvm", "type": "lvmthin", "content": "images,rootdir", "avail": 400 * gib, "total": 500 * gib, "active": 1, "enabled": 1},
        ],
        "networks": [
            {"iface": "vmbr0", "type": "bridge", "active": 1, "address": "192.168.1.10", "cidr": "192.168.1.10/24", "gateway": "192.168.1.1"},
            {"iface": "vmbr1", "type": "bridge", "active": 1, "address": "10.77.0.1", "cidr": "10.77.0.1/24"},
        ],
        "default_route_dev": "vmbr0", "pingable": ["10.77.0.1"],
        # A rehearsal on a real node has no stand-in downloads: it fetches the real public files into the simulation
        # folder (the first live run found every rehearsal stopping at a false "no Internet" 404). Tests turn it off.
        "vms": {}, "guests": {}, "faults": [], "downloads": {}, "live_downloads": True,
        "pools": {}, "roles": {}, "users": {"root@pam": {"userid": "root@pam", "enable": 1, "tokens": {}}},
        "acls": [], "sys_users": ["root"], "services": {},
        "pveum_missing": False, "pve_privileges": None, "controller_health": None,
    }


class SimRunner:
    simulated = True

    def __init__(self, directory):
        self.dir = directory
        self.state_path = os.path.join(directory, "pve.json")
        self.ops_path = os.path.join(directory, "ops.jsonl")
        self.interfaces_path = os.path.join(directory, "network-interfaces")
        self.sbin_dir = os.path.join(directory, "sbin")
        self.systemd_dir = os.path.join(directory, "etc", "systemd", "system")
        self.controller_etc_dir = os.path.join(directory, "etc", "pal-controller")
        self.controller_opt_dir = os.path.join(directory, "usr", "local", "lib", "proxmox-agent-lab", "controller")
        self.legacy_controller_opt_dirs = (os.path.join(directory, "opt", "proxmox-agent-lab", "controller"),)
        self.pve_cert_path = os.path.join(directory, "etc", "pve", "local", "pve-ssl.pem")
        self.node_root = os.path.join(directory, "node-root")
        os.makedirs(directory, exist_ok=True)
        if not os.path.isfile(self.state_path):
            self._save(default_state())
        if not os.path.isfile(self.interfaces_path):
            with open(self.interfaces_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(DEFAULT_INTERFACES)
        if not os.path.isfile(self.pve_cert_path):
            os.makedirs(os.path.dirname(self.pve_cert_path), exist_ok=True)
            with open(self.pve_cert_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(SIM_CERT_PEM)

    # ------------------------------------------------------------- storage
    def _load(self):
        with open(self.state_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def _save(self, state):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.state_path)

    def ops(self):
        if not os.path.isfile(self.ops_path):
            return []
        with open(self.ops_path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def _record(self, argv, rc):
        with open(self.ops_path, "a", encoding="utf-8") as fh:
            mutating = (
                argv[0] in MUTATING
                or argv[:2] == ["pvesm", "set"]
                or (argv[0] == "pveum" and "list" not in argv[1:4])
                or (argv[0] == "pvesh" and len(argv) > 1 and argv[1] in ("create", "set", "delete"))
                or (argv[0] == "systemctl" and len(argv) > 1 and argv[1] in ("enable", "disable", "start", "stop", "restart", "daemon-reload"))
            )
            fh.write(json.dumps({"argv": argv, "rc": rc, "mutating": mutating}) + "\n")

    # --------------------------------------------------------------- faults
    def _fault(self, state, argv):
        line = " ".join(str(a) for a in argv)
        for fault in state["faults"]:
            if fault.get("times", 0) > 0 and fault["match"] in line:
                fault["times"] -= 1
                self._save(state)
                return fault
        return None

    def node_path(self, path):
        """A path of the simulated node. Every node path lands below the simulation folder, so a rehearsal writes
        nothing else (the image cache default /var/lib/proxmox-agent-lab/cache was written for real before; found by
        the first CI run on Linux). A path already inside the simulation folder is kept."""
        try:
            if os.path.commonpath([os.path.abspath(path), os.path.abspath(self.dir)]) == os.path.abspath(self.dir):
                return path
        except ValueError:
            pass  # another drive (Windows): not inside the simulation folder
        return os.path.join(self.node_root, *[p for p in path.replace("\\", "/").split("/") if p and not p.endswith(":")])

    # ------------------------------------------------------------------ run
    def run(self, argv, input_text=None, timeout=120):
        argv = [str(a) for a in argv]
        state = self._load()
        fault = self._fault(state, argv)
        if fault and not fault.get("after"):
            self._record(argv, fault.get("rc", 1))
            if fault.get("crash"):
                raise SimCrash(fault["match"])
            return Result(fault.get("rc", 1), "", fault.get("err", "simulated failure"))
        if os.path.dirname(argv[0]) == self.sbin_dir and os.path.basename(argv[0]).startswith("pal-"):
            # An installer helper (bridge or controller firewall): it must exist and be executable text.
            ok = os.path.isfile(argv[0])
            self._record(argv, 0 if ok else 127)
            return Result(0) if ok else Result(127, "", "%s: not found" % argv[0])
        handler = getattr(self, "_cmd_" + argv[0].replace("-", "_"), None)
        if handler is None:
            self._record(argv, 127)
            return Result(127, "", "%s: comando non simulato" % argv[0])
        state = self._load()
        result = handler(state, argv[1:], fault or {})
        self._record(argv, result.rc)
        if fault and fault.get("after") and fault.get("crash"):
            raise SimCrash(fault["match"])
        return result

    def http(self, method, url, headers=None, body=None, timeout=10, pin=None):
        state = self._load()
        match = re.match(r"https?://([\d.]+):(\d+)(/.*)", url)
        if match and url.startswith("https://") and match.group(3) == "/v1/health":
            # The simulated controller serves the certificate the installer made: the pin must match it.
            cert = os.path.join(self.controller_etc_dir, "lab", "tls.crt")
            for dep_dir in (os.listdir(self.controller_etc_dir) if os.path.isdir(self.controller_etc_dir) else []):
                cert = os.path.join(self.controller_etc_dir, dep_dir, "tls.crt")
            if not pin or not os.path.isfile(cert) or self._pem_sha256(cert) != pin:
                return 0, "certificate does not match the pin"
        with open(self.ops_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": ["http", method, url], "rc": 0, "mutating": False}) + "\n")
        fault = self._fault(state, ["http", method, url])
        if fault:
            return fault.get("status", 503), fault.get("err", "simulated http failure")
        if match and match.group(3) == "/v1/health":
            override = state.get("controller_health")
            if isinstance(override, dict):
                return int(override.get("status", 503)), str(override.get("body", ""))
            host, port = match.group(1), int(match.group(2))
            for unit, info in state.get("services", {}).items():
                if unit.startswith("pal-controller@") and unit.endswith(".service") and info.get("active"):
                    dep = unit[len("pal-controller@"):-len(".service")]
                    cfg_path = os.path.join(self.controller_etc_dir, dep, "config.json")
                    if os.path.isfile(cfg_path):
                        with open(cfg_path, "r", encoding="utf-8") as fh:
                            cfg = json.load(fh)
                        listen = cfg.get("listen", {})
                        if listen.get("host") == host and int(listen.get("port", 0)) == port:
                            return 200, json.dumps({"ok": True, "node": state["node"], "version": cfg.get("version", "dev")})
            return 0, "connection refused"
        guest = state["guests"].get(match.group(1)) if match else None
        if not guest or not guest.get("services_up"):
            return 0, "connection refused"
        if match.group(3) == "/lab/healthz":
            return 200, '{"gateway": "ok"}'
        return 404, "not found"

    # ---------------------------------------------------------- node reads
    def _cmd_pveversion(self, state, args, fault):
        return Result(0, state["version"] + "\n")

    def _cmd_hostname(self, state, args, fault):
        return Result(0, state["node"] + "\n")

    def _cmd_cat(self, state, args, fault):
        if args == ["/proc/sys/net/ipv4/ip_forward"]:
            return Result(0, state.get("ip_forward", "1") + "\n")
        m = re.fullmatch(r"/proc/sys/net/ipv4/conf/([\w.-]+)/forwarding", args[0]) if len(args) == 1 else None
        if m:
            return Result(0, state.get("if_forwarding", {}).get(m.group(1), "0") + "\n")
        return Result(1, "", "cat: not simulated")

    def _cmd_test(self, state, args, fault):
        return Result(0 if len(args) == 2 and args[0] == "-e" and os.path.exists(args[1]) else 1)

    def _cmd_ifup(self, state, args, fault):
        name = args[-1]
        text = _read(self.interfaces_path)
        match = re.search(r"^iface %s inet static\n((?:\t.*\n)+)" % re.escape(name), text, re.M)
        address = re.search(r"address (\S+)", match.group(1)) if match else None
        if not address:
            return Result(1, "", "ifup: unknown interface %s" % name)
        helper = re.search(r"post-up (\S+) up", match.group(1))
        if helper and not os.path.isfile(helper.group(1)):
            return Result(1, "", "ifup: post-up helper missing")
        state["networks"] = [n for n in state["networks"] if n["iface"] != name]
        state["networks"].append({"iface": name, "type": "bridge", "active": 1, "address": address.group(1).split("/")[0], "cidr": address.group(1)})
        state["pingable"].append(address.group(1).split("/")[0])
        self._save(state)
        return Result(0)

    def _cmd_ifdown(self, state, args, fault):
        state["networks"] = [n for n in state["networks"] if n["iface"] != args[-1]]
        self._save(state)
        return Result(0)

    def _cmd_ip(self, state, args, fault):
        return Result(0, json.dumps([{"dst": "default", "dev": state["default_route_dev"], "gateway": "192.168.1.1"}]))

    def _cmd_ping(self, state, args, fault):
        ip = args[-1]
        alive = ip in state["pingable"] or ip in state["guests"]
        return Result(0 if alive else 1)

    def _resources(self, state):
        out = []
        for vmid, vm in sorted(state["vms"].items(), key=lambda kv: int(kv[0])):
            entry = {"vmid": int(vmid), "name": vm["config"].get("name", ""), "type": vm.get("type", "qemu"), "node": state["node"],
                     "status": vm["status"], "tags": vm["config"].get("tags", ""), "template": vm.get("template", 0),
                     "id": "%s/%s" % (vm.get("type", "qemu"), vmid)}
            if vm.get("pool"):
                entry["pool"] = vm["pool"]
            out.append(entry)
        return out

    def _known_privs(self, state):
        if state.get("pve_privileges") is not None:
            return list(state["pve_privileges"])
        match = re.search(r"pve-manager/(\d+)\.", state.get("version", ""))
        if match and int(match.group(1)) >= 9:
            return list(PVE9_PRIVS)
        return list(PVE8_PRIVS)

    def _roles_list(self, state):
        out = [{"roleid": "Administrator", "privs": ",".join(sorted(self._known_privs(state))), "special": 1}]
        for roleid, info in sorted(state.setdefault("roles", {}).items()):
            out.append({"roleid": roleid, "privs": ",".join(sorted(info.get("privs", []))), "special": 0})
        return out

    def _pool_members(self, state, poolid):
        return [r for r in self._resources(state) if r.get("pool") == poolid]

    def _cmd_pvesh(self, state, args, fault):
        if len(args) < 2:
            return Result(1, "", "pvesh: missing verb or path")
        verb, path, node = args[0], args[1], state["node"]
        pools = state.setdefault("pools", {})
        if verb == "create" and path == "/pools":
            opts = self._opts(args[2:])
            poolid = opts.get("poolid", "")
            if not poolid:
                return Result(255, "", "poolid missing")
            if poolid in pools:
                return Result(255, "", "pool '%s' already exists" % poolid)
            pools[poolid] = {"poolid": poolid, "comment": opts.get("comment", "")}
            self._save(state)
            return Result(0)
        if verb == "delete":
            pm = re.match(r"^/pools/([^/]+)$", path)
            if pm:
                poolid = pm.group(1)
                if poolid not in pools:
                    return Result(255, "", "pool '%s' does not exist" % poolid)
                if self._pool_members(state, poolid):
                    return Result(255, "", "pool '%s' is not empty" % poolid)
                del pools[poolid]
                self._save(state)
                return Result(0)
            return Result(1, "", "pvesh delete: path '%s' non simulato" % path)
        if verb != "get":
            return Result(1, "", "pvesh: only get/create/delete are simulated")
        if path == "/pools":
            return Result(0, json.dumps([{"poolid": k, "comment": v.get("comment", "")} for k, v in sorted(pools.items())]))
        pm = re.match(r"^/pools/([^/]+)$", path)
        if pm:
            poolid = pm.group(1)
            if poolid not in pools:
                return Result(2, "", "pool '%s' does not exist" % poolid)
            return Result(0, json.dumps({"poolid": poolid, "comment": pools[poolid].get("comment", ""),
                                         "members": self._pool_members(state, poolid)}))
        if path == "/access/roles":
            return Result(0, json.dumps(self._roles_list(state)))
        if path == "/access/users":
            users = state.setdefault("users", {"root@pam": {"userid": "root@pam", "enable": 1, "tokens": {}}})
            return Result(0, json.dumps([{"userid": k, "enable": v.get("enable", 1), "comment": v.get("comment", "")}
                                         for k, v in sorted(users.items())]))
        if path == "/access/acl":
            return Result(0, json.dumps(state.setdefault("acls", [])))
        if path == "/cluster/status":
            items = [{"type": "node", "name": node, "local": 1, "online": 1}]
            if state["cluster"]:
                items.insert(0, {"type": "cluster", "name": state["cluster"], "nodes": 1, "quorate": 1})
            return Result(0, json.dumps(items))
        if path == "/cluster/nextid":
            vmid = 100
            while str(vmid) in state["vms"]:
                vmid += 1
            return Result(0, json.dumps(str(vmid)))
        if path == "/cluster/resources":
            return Result(0, json.dumps(self._resources(state)))
        if path == "/nodes/%s/status" % node:
            mem = state["memory"]
            memory = {"total": mem["total"], "free": mem["free"], "used": mem.get("used", mem["total"] - mem["free"])}
            if "available" in mem:
                memory["available"] = mem["available"]
            return Result(0, json.dumps({"memory": memory,
                                         "cpuinfo": {"cpus": state["cpus"]}, "rootfs": {"avail": state["rootfs_avail"]}}))
        if path == "/nodes/%s/storage" % node:
            return Result(0, json.dumps(state["storages"]))
        if path == "/nodes/%s/network" % node:
            return Result(0, json.dumps(state["networks"]))
        match = re.match(r"/nodes/%s/qemu/(\d+)/(config|status/current)$" % re.escape(node), path)
        if match:
            vm = state["vms"].get(match.group(1))
            if vm is None or vm.get("type", "qemu") != "qemu":
                return Result(2, "", "Configuration file 'nodes/%s/qemu-server/%s.conf' does not exist" % (node, match.group(1)))
            if match.group(2) == "config":
                return Result(0, json.dumps(vm["config"]))
            return Result(0, json.dumps({"status": vm["status"], "vmid": int(match.group(1))}))
        return Result(2, "", "pvesh: path '%s' non simulato" % path)

    def _storage(self, state, name):
        return next((s for s in state["storages"] if s["storage"] == name), None)

    def _snippet_path(self, state, volid):
        match = re.match(r"([^:]+):snippets/([A-Za-z0-9._-]+)$", volid)
        if not match:
            return None
        store = self._storage(state, match.group(1))
        if store is None or "snippets" not in store["content"].split(","):
            return None
        return os.path.join(self.dir, "storage", match.group(1), "snippets", match.group(2))

    def _cmd_pvesm(self, state, args, fault):
        if len(args) == 2 and args[0] == "path":
            path = self._snippet_path(state, args[1])
            if path is None:
                return Result(255, "", "unable to parse volume ID or storage does not support snippets '%s'" % args[1])
            return Result(0, path + "\n")
        if len(args) == 4 and args[0] == "set" and args[2] == "--content":
            store = self._storage(state, args[1])
            if store is None:
                return Result(255, "", "storage '%s' does not exist" % args[1])
            store["content"] = args[3]
            self._save(state)
            return Result(0)
        return Result(1, "", "pvesm: not simulated")

    # ------------------------------------------------- pveum / sys / systemd
    @staticmethod
    def _pveum_parse(args):
        pos, opts, i = [], {}, 0
        while i < len(args):
            if args[i].startswith("-") and len(args[i]) > 1 and i + 1 < len(args):
                opts[args[i].lstrip("-")] = args[i + 1]
                i += 2
            else:
                pos.append(args[i])
                i += 1
        return pos, opts

    def _cmd_pveum(self, state, args, fault):
        if state.get("pveum_missing"):
            return Result(127, "", "pveum: comando non trovato")
        pos, opts = self._pveum_parse(args)
        if len(pos) < 2:
            return Result(2, "", "pveum: comando incompleto")
        group, action = pos[0], pos[1]
        users = state.setdefault("users", {"root@pam": {"userid": "root@pam", "enable": 1, "tokens": {}}})
        roles = state.setdefault("roles", {})
        acls = state.setdefault("acls", [])
        pools = state.setdefault("pools", {})

        if group == "role":
            if action == "list":
                return Result(0, json.dumps(self._roles_list(state)))
            if len(pos) < 3:
                return Result(2, "", "pveum role: roleid missing")
            roleid = pos[2]
            if action in ("add", "modify"):
                if action == "add" and roleid in roles:
                    return Result(255, "", "role '%s' already exists" % roleid)
                if action == "modify" and roleid not in roles:
                    return Result(255, "", "role '%s' does not exist" % roleid)
                known = set(self._known_privs(state))
                privs = [p.strip() for p in re.split(r"[,;\s]+", opts.get("privs", "")) if p.strip()]
                for p in privs:
                    if p not in known:
                        return Result(255, "", "unknown privilege '%s'" % p)
                roles[roleid] = {"roleid": roleid, "privs": sorted(set(privs))}
                self._save(state)
                return Result(0)
            if action == "delete":
                if roleid not in roles:
                    return Result(255, "", "role '%s' does not exist" % roleid)
                del roles[roleid]
                self._save(state)
                return Result(0)

        if group == "user":
            if action == "token":
                if len(pos) < 4:
                    return Result(2, "", "pveum user token: arguments missing")
                tact, userid = pos[2], pos[3]
                if userid not in users:
                    return Result(255, "", "user '%s' does not exist" % userid)
                tokens = users[userid].setdefault("tokens", {})
                if tact == "list":
                    return Result(0, json.dumps([{"tokenid": k, "privsep": v.get("privsep", 1)} for k, v in sorted(tokens.items())]))
                if len(pos) < 5:
                    return Result(2, "", "pveum user token: tokenid missing")
                tokenid = pos[4]
                if tact == "add":
                    if tokenid in tokens:
                        return Result(255, "", "token '%s!%s' already exists" % (userid, tokenid))
                    privsep = int(opts.get("privsep", "1"))
                    secret = str(uuid.uuid4())
                    tokens[tokenid] = {"tokenid": tokenid, "privsep": privsep}
                    self._save(state)
                    return Result(0, json.dumps({"full-tokenid": "%s!%s" % (userid, tokenid),
                                                 "info": {"privsep": privsep}, "value": secret}))
                if tact in ("remove", "delete"):
                    if tokenid not in tokens:
                        return Result(255, "", "token '%s!%s' does not exist" % (userid, tokenid))
                    del tokens[tokenid]
                    self._save(state)
                    return Result(0)
            elif action == "list":
                return Result(0, json.dumps([{"userid": k, "enable": v.get("enable", 1), "comment": v.get("comment", "")}
                                             for k, v in sorted(users.items())]))
            elif action == "add" and len(pos) >= 3:
                userid = pos[2]
                if userid in users:
                    return Result(255, "", "user '%s' already exists" % userid)
                users[userid] = {"userid": userid, "enable": 1, "comment": opts.get("comment", ""), "tokens": {}}
                self._save(state)
                return Result(0)
            elif action == "delete" and len(pos) >= 3:
                userid = pos[2]
                if userid not in users:
                    return Result(255, "", "user '%s' does not exist" % userid)
                del users[userid]
                self._save(state)
                return Result(0)

        if group == "acl":
            if action == "list":
                return Result(0, json.dumps(acls))
            if action in ("modify", "delete") and len(pos) >= 3:
                path = pos[2]
                # Only the documented option names (man pveum: --roles, --users, --tokens).
                roleid = opts.get("roles", "")
                if not roleid:
                    return Result(255, "", "400 not enough arguments: roles")
                entries = []
                if "users" in opts:
                    entries.append(("user", opts["users"]))
                if "tokens" in opts:
                    entries.append(("token", opts["tokens"]))
                if not entries:
                    return Result(255, "", "acl: missing --users or --tokens")
                if action == "modify":
                    if roleid != "Administrator" and roleid not in roles:
                        return Result(255, "", "role '%s' does not exist" % roleid)
                    for kind, ugid in entries:
                        if kind == "user" and ugid not in users:
                            return Result(255, "", "user '%s' does not exist" % ugid)
                        if kind == "token":
                            if "!" not in ugid:
                                return Result(255, "", "invalid token '%s'" % ugid)
                            uid, tid = ugid.split("!", 1)
                            if uid not in users or tid not in users[uid].get("tokens", {}):
                                return Result(255, "", "token '%s' does not exist" % ugid)
                        rec = {"path": path, "type": kind, "ugid": ugid, "roleid": roleid, "propagate": 1}
                        if rec not in acls:
                            acls.append(rec)
                else:
                    for kind, ugid in entries:
                        acls[:] = [a for a in acls if not (a.get("path") == path and a.get("type") == kind
                                                           and a.get("ugid") == ugid and a.get("roleid") == roleid)]
                self._save(state)
                return Result(0)

        if group == "pool":
            if action == "list":
                return Result(0, json.dumps([{"poolid": k, "comment": v.get("comment", "")} for k, v in sorted(pools.items())]))
            if action == "add" and len(pos) >= 3:
                poolid = pos[2]
                if poolid in pools:
                    return Result(255, "", "pool '%s' already exists" % poolid)
                pools[poolid] = {"poolid": poolid, "comment": opts.get("comment", "")}
                self._save(state)
                return Result(0)
            if action == "delete" and len(pos) >= 3:
                poolid = pos[2]
                if poolid not in pools:
                    return Result(255, "", "pool '%s' does not exist" % poolid)
                if self._pool_members(state, poolid):
                    return Result(255, "", "pool '%s' is not empty" % poolid)
                del pools[poolid]
                self._save(state)
                return Result(0)

        return Result(1, "", "pveum %s: non simulato" % " ".join(args[:3]))

    def _cmd_id(self, state, args, fault):
        name = args[-1] if args else ""
        if name in state.setdefault("sys_users", ["root"]):
            return Result(0, "999\n")
        return Result(1, "", "id: '%s': no such user\n" % name)

    @staticmethod
    def _pem_sha256(path):
        import base64
        import hashlib
        with open(path, encoding="ascii") as fh:
            text = fh.read()
        body = text.split("-----BEGIN CERTIFICATE-----")[1].split("-----END CERTIFICATE-----")[0]
        return hashlib.sha256(base64.b64decode("".join(body.split()))).hexdigest()

    def _cmd_openssl(self, state, args, fault):
        """openssl req ... -keyout K -out C: writes a simulated key and certificate (random DER, not a real cert)."""
        import base64
        if fault:
            return Result(fault.get("rc", 1), "", fault.get("err", "simulated openssl failure"))
        opts = {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i] in ("-keyout", "-out")}
        if args[:2] != ["req", "-x509"] or set(opts) != {"-keyout", "-out"}:
            return Result(1, "", "openssl: only 'req -x509 ... -keyout K -out C' is simulated")

        def pem(label, data):
            text = base64.b64encode(data).decode("ascii")
            lines = [text[i:i + 64] for i in range(0, len(text), 64)]
            return "-----BEGIN %s-----\n%s\n-----END %s-----\n" % (label, "\n".join(lines), label)
        with open(opts["-keyout"], "w", encoding="ascii", newline="\n") as fh:
            fh.write(pem("PRIVATE KEY", os.urandom(48)))
        with open(opts["-out"], "w", encoding="ascii", newline="\n") as fh:
            fh.write(pem("CERTIFICATE", os.urandom(300)))
        return Result(0)

    def _cmd_useradd(self, state, args, fault):
        name = args[-1] if args else ""
        if not name:
            return Result(2, "", "useradd: missing username")
        sys_users = state.setdefault("sys_users", ["root"])
        if name in sys_users:
            return Result(9, "", "useradd: user '%s' already exists" % name)
        sys_users.append(name)
        self._save(state)
        return Result(0)

    def _unit_file_for(self, unit):
        direct = os.path.join(self.systemd_dir, unit)
        if os.path.isfile(direct):
            return direct, ""
        if "@" in unit and unit.endswith(".service"):
            prefix, rest = unit.split("@", 1)
            instance = rest[:-len(".service")]
            tpl = os.path.join(self.systemd_dir, "%s@.service" % prefix)
            if os.path.isfile(tpl):
                return tpl, instance
        return None, ""

    def _cmd_systemctl(self, state, args, fault):
        if not args:
            return Result(1, "", "systemctl: missing command")
        verb = args[0]
        services = state.setdefault("services", {})
        if verb == "daemon-reload":
            return Result(0)
        now = "--now" in args[1:]
        units = [a for a in args[1:] if not a.startswith("-")]
        if not units:
            return Result(1, "", "systemctl: missing unit")
        unit = units[0]
        if verb == "is-active":
            active = bool(services.get(unit, {}).get("active"))
            return Result(0, "active\n") if active else Result(3, "inactive\n")
        if verb in ("enable", "start", "restart"):
            ufile, instance = self._unit_file_for(unit)
            if ufile is None:
                return Result(1, "", "Unit %s not found." % unit)
            if now or verb in ("start", "restart"):
                text = _read(ufile)
                pre = re.search(r"^ExecStartPre=\+?(.+?)\s+up$", text, re.M)
                if pre:
                    helper = pre.group(1).replace("%i", instance)
                    if not os.path.isfile(helper):
                        return Result(1, "", "ExecStartPre helper missing: %s" % helper)
            entry = services.setdefault(unit, {"enabled": False, "active": False})
            if verb == "enable":
                entry["enabled"] = True
                if now:
                    entry["active"] = True
            else:
                entry["active"] = True
            self._save(state)
            return Result(0)
        if verb in ("disable", "stop"):
            entry = services.setdefault(unit, {"enabled": False, "active": False})
            if verb == "disable":
                entry["enabled"] = False
                if now:
                    entry["active"] = False
            else:
                entry["active"] = False
            self._save(state)
            return Result(0)
        return Result(1, "", "systemctl %s: non simulato" % verb)

    # ------------------------------------------------------------ local io
    def _cmd_ssh_keygen(self, state, args, fault):
        path = args[args.index("-f") + 1]
        comment = args[args.index("-C") + 1] if "-C" in args else ""
        body = hashlib.sha256(os.urandom(16)).hexdigest()
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("-----BEGIN OPENSSH PRIVATE KEY-----\nSIM%s\n-----END OPENSSH PRIVATE KEY-----\n" % body)
        with open(path + ".pub", "w", encoding="utf-8", newline="\n") as fh:
            fh.write("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISIM%s %s\n" % (body[:40], comment))
        return Result(0)

    def _cmd_curl(self, state, args, fault):
        out, url = args[args.index("--output") + 1], args[-1]
        if not url.startswith("https://"):
            return Result(1, "", "curl: (1) Protocol not allowed")
        if "Authorization" in " ".join(args):
            return Result(1, "", "simulator: a public download must not carry credentials")
        source = state["downloads"].get(url)
        if source is None and state.get("live_downloads"):
            return self._live_curl(args, out)
        if source is None:
            return Result(22, "", "curl: (22) The requested URL returned error: 404")
        if fault.get("corrupt"):
            with open(out, "wb") as fh:
                fh.write(b"corrupted download")
            return Result(0)
        shutil.copyfile(source, out)
        return Result(0)

    def _live_curl(self, args, out):
        """The real public download of a rehearsal. It writes only inside the simulation folder."""
        inside = False
        try:
            inside = os.path.commonpath([os.path.abspath(out), os.path.abspath(self.dir)]) == os.path.abspath(self.dir)
        except ValueError:
            pass
        if not inside:
            return Result(1, "", "simulator: a rehearsal download must stay inside %s (asked: %s)" % (self.dir, out))
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        try:
            res = subprocess.run(["curl"] + list(args), capture_output=True, text=True, timeout=3600)
        except FileNotFoundError:
            return Result(127, "", "curl: comando non trovato")
        except subprocess.TimeoutExpired:
            return Result(124, "", "curl: tempo scaduto")
        return Result(res.returncode, res.stdout, res.stderr)

    # ------------------------------------------------------------------ qm
    @staticmethod
    def _opts(args):
        opts, i = {}, 0
        while i < len(args):
            if args[i].startswith("--") and i + 1 < len(args):
                opts[args[i][2:]] = args[i + 1]
                i += 2
            else:
                i += 1
        return opts

    def _cmd_qm(self, state, args, fault):
        verb = args[0]
        if verb == "disk":
            verb, args = "resize", args[1:]
        vmid = args[1] if verb != "clone" else args[2]
        vm = state["vms"].get(vmid)
        if verb == "create":
            if vm is not None:
                return Result(255, "", "unable to create VM %s - VM %s already exists on node '%s'" % (vmid, vmid, state["node"]))
            cfg = self._opts(args[2:])
            cfg["smbios1"] = "uuid=%s" % uuid.uuid4()
            state["vms"][vmid] = {"config": cfg, "status": "stopped", "type": "qemu"}
        elif verb == "clone":
            src = state["vms"].get(args[1])
            if src is None or not src.get("template"):
                return Result(255, "", "source VM %s is not a template" % args[1])
            if vm is not None:
                return Result(255, "", "unable to create VM %s - VM %s already exists" % (vmid, vmid))
            cfg = dict(src["config"])
            cfg.update({"name": self._opts(args[3:]).get("name", ""), "smbios1": "uuid=%s" % uuid.uuid4()})
            cfg.pop("tags", None)
            cfg.pop("description", None)
            state["vms"][vmid] = {"config": cfg, "status": "stopped", "type": "qemu", "cloned_from": args[1]}
        elif vm is None:
            return Result(2, "", "Configuration file 'nodes/%s/qemu-server/%s.conf' does not exist" % (state["node"], vmid))
        elif verb == "set":
            for key, val in self._opts(args[2:]).items():
                if key == "scsi0" and "import-from=" in val:
                    src = re.search(r"import-from=([^,]+)", val).group(1)
                    if not os.path.isfile(src):
                        return Result(255, "", "import-from: file '%s' does not exist" % src)
                    val = "%s:vm-%s-disk-0,discard=on,size=3G,ssd=1" % (val.split(":")[0], vmid)
                elif key == "ide2" and val.endswith(":cloudinit"):
                    val = "%s:vm-%s-cloudinit,media=cdrom" % (val.split(":")[0], vmid)
                elif key == "cicustom":
                    path = self._snippet_path(state, val.split("=", 1)[1])
                    if path is None or not os.path.isfile(path):
                        return Result(255, "", "volume '%s' does not exist" % val)
                vm["config"][key] = val
        elif verb == "resize":
            vm["config"]["scsi0"] = re.sub(r"size=\d+[MGT]", "size=%s" % args[3], vm["config"].get("scsi0", ""))
        elif verb == "start":
            if vm["status"] == "running":
                return Result(255, "", "VM %s already running" % vmid)
            if "scsi0" not in vm["config"] and not vm.get("cloned_from"):
                return Result(255, "", "VM %s has no boot disk" % vmid)
            vm["status"] = "running"
            self._boot_guest(state, vmid, vm)
        elif verb in ("stop", "shutdown"):
            vm["status"] = "stopped"
            for guest in state["guests"].values():
                if guest["vmid"] == int(vmid):
                    guest["up"] = False
        elif verb == "destroy":
            if vm["status"] == "running":
                return Result(255, "", "VM %s is running - destroy failed" % vmid)
            del state["vms"][vmid]
            state["guests"] = {ip: g for ip, g in state["guests"].items() if g["vmid"] != int(vmid)}
        else:
            return Result(1, "", "qm %s: non simulato" % verb)
        self._save(state)
        return Result(0)

    def _boot_guest(self, state, vmid, vm):
        cfg = vm["config"]
        ip = re.search(r"ip=([\d.]+)/", cfg.get("ipconfig0", ""))
        if not ip:
            return
        guest = next((g for g in state["guests"].values() if g["vmid"] == int(vmid)), None)
        if guest is None:
            guest = {"vmid": int(vmid), "uploads": {}, "setup_runs": 0, "services_up": False, "releases": []}
            path = self._snippet_path(state, cfg.get("cicustom", "user=x").split("=", 1)[1]) or ""
            text = _read(path)
            guest["identity"] = "\n".join(line.strip() for line in text.splitlines() if re.match(r"\s+(deployment|deployment_id|vmid|role)=", line))
            guest["authorized"] = re.findall(r"^\s+- (ssh-\S+ \S+)", text, re.M)
            host = re.search(r"ed25519_public: (ssh-ed25519 \S+)", text)
            guest["host_key"] = host.group(1) if host else ""
            guest["boot_delay"] = state.get("boot_delay", 0)
        guest["up"] = True
        # Services start on boot only when a previous setup enabled them.
        guest["services_up"] = bool(guest.get("setup_runs"))
        state["guests"] = {k: g for k, g in state["guests"].items() if g["vmid"] != int(vmid)}
        state["guests"][ip.group(1)] = guest

    # ----------------------------------------------------------- ssh / scp
    @staticmethod
    def _opt_value(args, name):
        for i, arg in enumerate(args):
            if arg == "-o" and i + 1 < len(args) and args[i + 1].startswith(name + "="):
                return args[i + 1].split("=", 1)[1]
        return ""

    def _login(self, state, args, target):
        ip = target.split("@", 1)[1].split(":", 1)[0]
        guest = state["guests"].get(ip)
        if guest is None or not guest.get("up"):
            return None, Result(255, "", "ssh: connect to host %s port 22: Connection timed out" % ip)
        if guest.get("boot_delay", 0) > 0:
            guest["boot_delay"] -= 1
            self._save(state)
            return None, Result(255, "", "ssh: connect to host %s port 22: Connection refused" % ip)
        known = self._opt_value(args, "UserKnownHostsFile")
        pinned = _read(known)
        if "%s %s" % (ip, guest["host_key"]) not in pinned:
            return None, Result(255, "", "Host key verification failed.")
        key = args[args.index("-i") + 1]
        pub = " ".join(_read(key + ".pub").split()[:2])
        if pub not in guest["authorized"]:
            return None, Result(255, "", "Permission denied (publickey).")
        return guest, None

    def _cmd_scp(self, state, args, fault):
        src, dest = args[-2], args[-1]
        guest, err = self._login(state, args, dest)
        if err:
            return err
        name = dest.rsplit("/", 1)[1]
        with open(src, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        guest["uploads"][name] = "0" * 64 if fault.get("corrupt") else digest
        if name == "install.env":
            guest["env"] = _read(src)
        if name == "unpack.sh":
            rel = re.search(r"rel=/opt/pal/releases/(\S+)", _read(src))
            guest["pending_release"] = rel.group(1) if rel else "?"
        self._save(state)
        return Result(0)

    def _cmd_ssh(self, state, args, fault):
        sep = args.index("--")
        guest, err = self._login(state, args, args[sep - 1])
        if err:
            return err
        cmd = " ".join(args[sep + 1:])
        out, rc = "", 0
        if cmd == "true":
            pass
        elif cmd.startswith("sudo cloud-init status"):
            out = "status: done\n"
        elif cmd.startswith("sudo tail -n 30 /var/log/cloud-init"):
            out = "Cloud-init finished\n"
        elif cmd == "cat /etc/pal/identity":
            out = guest["identity"] + "\n"
        elif cmd.startswith("rm -rf /tmp/pal-upload"):
            guest["uploads"] = {}
        elif cmd.startswith("sha256sum /tmp/pal-upload"):
            out = "".join("%s  /tmp/pal-upload/%s\n" % (d, n) for n, d in sorted(guest["uploads"].items()))
        elif cmd == "sudo bash /tmp/pal-upload/unpack.sh":
            if "payload.tar.gz" not in guest["uploads"]:
                rc, out = 1, "payload missing"
            else:
                guest["previous_release"] = guest.get("release")
                guest["release"] = guest.get("pending_release", "?")
                guest["releases"].append(guest["release"])
                out = "PAL_UNPACK ok\n"
        elif cmd == "sudo bash /opt/pal/current/guest/setup.sh":
            unchanged = guest.get("setup_release") == guest.get("release") and guest.get("services_up")
            if not guest.get("secrets_id"):
                guest["secrets_id"] = uuid.uuid4().hex
                out += "PAL_SECRETS=generated\n"
            else:
                out += "PAL_SECRETS=kept\n"
            first = not guest["setup_runs"]
            guest["setup_runs"] += 1
            guest["setup_release"] = guest.get("release")
            guest["services_up"] = True
            env = dict(line.split("=", 1) for line in guest.get("env", "").splitlines() if "=" in line)
            guest.setdefault("desktops", [])
            if env.get("PAL_FIRST_DESKTOP") and env["PAL_FIRST_DESKTOP"] not in guest["desktops"]:
                guest["desktops"].append(env["PAL_FIRST_DESKTOP"])
            if guest.pop("guest_tls_lost", False):
                guest["guest_tls_rotated"] = True
                out += "PAL_GUEST_TLS=generated\n"
                unchanged = False
            if guest.get("guest_tls_rotated"):
                out += "PAL_GUEST_TLS=rotated\n"
            out += "PAL_SETUP_RESULT=%s\n" % ("created" if first else ("unchanged" if unchanged else "updated"))
        elif cmd.startswith("sudo /opt/pal/current/guest/health.sh"):
            check = cmd.rsplit(" ", 1)[1]
            if guest.get("services_up"):
                out = "PAL_HEALTH %s ok\n" % check
            else:
                rc, out = 1, "PAL_HEALTH %s fail\n" % check
        elif cmd.startswith("sudo /opt/pal/current/guest/acceptance.sh"):
            names = ("agent.control", "viewer.takeover", "viewer.same_session", "concurrency", "persistence.stop", "isolation.scope",
                     "isolation.network", "isolation.volume", "reset.clean")
            bad = guest.get("acceptance_fail", "")
            out = "".join("PAL_ACCEPT %s %s simulated\n" % (n, "FAIL" if n == bad else "PASS") for n in names)
            out += "PAL_ACCEPT_RESULT pass=%d fail=%d\n" % (len(names) - (1 if bad else 0), 1 if bad else 0)
            rc = 1 if bad else 0
        elif cmd.startswith("sudo /opt/pal/current/guest/credentials.sh"):
            out = "username=operator\nprimo_accesso=SIM-%s\n" % guest.get("secrets_id", "none")[:8]
        elif cmd.startswith("sudo /opt/pal/current/guest/release.sh previous"):
            if not guest.get("previous_release"):
                rc, out = 1, "no previous release"
            else:
                guest["release"], guest["previous_release"] = guest["previous_release"], guest["release"]
                guest["setup_release"] = guest["release"]
                out = "PAL_RELEASE switched\n"
        elif cmd == "sudo rm -f /var/lib/pal/guest-tls.rotated":
            guest.pop("guest_tls_rotated", None)
        elif cmd.startswith("sudo /opt/pal/current/guest/diagnose.sh"):
            out = "simulated guest diagnosis: services_up=%s desktops=%s\n" % (guest.get("services_up"), guest.get("desktops"))
        else:
            rc, out = 127, "comando remoto non simulato: %s" % cmd
        self._save(state)
        return Result(rc, out, "")
