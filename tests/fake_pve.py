"""In-process HTTPS fake of the Proxmox VE API2 for controller tests.

Uses the repository's test-only self-signed certificate pair under tests/data/.
Supports VMs, templates, pools, async tasks, fault injection knobs, and a
WebSocket vncwebsocket endpoint that completes the RFC 6455 handshake and
echoes raw bytes back.
"""

import base64
import contextlib
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import ssl
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CERT_PATH = os.path.join(DATA_DIR, "fake-pve-cert.pem")
KEY_PATH = os.path.join(DATA_DIR, "fake-pve-key.pem")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_RE_NODE_STATUS = re.compile(r"^/api2/json/nodes/([^/]+)/status$")
_RE_VM_CONFIG = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)/config$")
_RE_VM_PENDING = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)/pending$")
_RE_VM_RESIZE = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)/resize$")
_INT_KEYS = ("cores", "memory", "vcpus", "numa")


def _hot(cfg):
    """The hotplug classes of a config, as Proxmox reads the value."""
    text = str(cfg.get("hotplug", "1"))
    if text == "1":
        return {"network", "disk", "usb"}
    return {part for part in text.split(",") if part and part != "0"}


def apply_sizes(vm):
    """The figures of the resource list follow the config: the running CPUs are vcpus, or cores without it."""
    cfg = vm["config"]
    vm["maxcpu"] = int(cfg.get("vcpus") or cfg.get("cores") or 0)
    vm["maxmem"] = int(cfg.get("memory") or 0) * 1024 * 1024


def start_applies_waiting(vm):
    """A start (never a guest reboot) puts every waiting change into the config."""
    waiting = vm.pop("pending", {})
    for key, val in waiting.items():
        if val is None:
            vm["config"].pop(key, None)
        else:
            vm["config"][key] = val
    apply_sizes(vm)
_RE_VM_CLONE = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)/clone$")
_RE_TASK_STATUS = re.compile(r"^/api2/json/nodes/([^/]+)/tasks/([^/]+)/status$")
_RE_VM_POWER = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)/status/(start|stop|current)$")
_RE_VM_ITEM = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)$")
_RE_VM_VNCPROXY = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)/vncproxy$")
_RE_VM_VNCWS = re.compile(r"^/api2/json/nodes/([^/]+)/qemu/(\d+)/vncwebsocket$")


def cert_sha256(cert_path=CERT_PATH):
    """Compute lowercase hex SHA-256 of the DER certificate in cert_path."""
    with open(cert_path, "r", encoding="utf-8") as fh:
        pem = fh.read()
    der = ssl.PEM_cert_to_DER_cert(pem)
    return hashlib.sha256(der).hexdigest()


class FakePveState:
    """Mutable Proxmox node state and fault-injection knobs for tests."""

    def __init__(self, node="pve-lab-01", pool="pal-lab", token_id="pal-ctl-lab@pve!lab", token_secret="tok-secret"):
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.node = node
        self.pool = pool
        self.token_id = token_id
        self.token_secret = token_secret
        self.memory_total = 32 * 1024 * 1024 * 1024
        self.memory_free = 24 * 1024 * 1024 * 1024
        self.vms = {}
        self.tasks = {}
        self.vnc_tickets = {}
        self._task_seq = 0

        # Audit logs for assertions
        self.requests = []
        self.started_vmids = []
        self.stopped_vmids = []
        self.deleted_vmids = []
        self.cloned_vmids = []

        # Fault-injection knobs
        self.fail_clone = None          # False/None or truthy/str exitstatus
        self.clone_polls = 1            # Number of "running" polls before "stopped"
        self.clone_extra_net = {}       # Extra netN entries injected into cloned VMs
        # Bridges the token may use (SDN.Use). Like real Proxmox, a clone is refused with HTTP 403 when the template
        # has a card on another bridge (first real node: 403 on vmbr0).
        self.usable_bridges = {"vmbr1"}
        self.sticky_net_keys = set()    # netN keys whose updates are silently ignored
        self.on_stop = None             # Optional callback(state, vmid) called during stop
        self.on_before_config = None    # Optional callback(state, vmid) called on GET config
        self.cpus = 0                   # CPUs of the node in GET status; 0 leaves the field out
        self.resize_fails = False       # the storage refuses a disk resize
        self.memory_unplug_fails = False  # a running guest does not give memory back
        self.resized = []               # (vmid, disk, size) of every disk resize

    def expected_auth(self):
        return "PVEAPIToken=%s=%s" % (self.token_id, self.token_secret)

    def add_vm(
        self,
        vmid,
        name,
        *,
        node=None,
        vm_type="qemu",
        template=0,
        status="stopped",
        pool="",
        tags="",
        cores=2,
        memory_mb=2048,
        disk_gb=40,
        description="",
        net0="virtio=AA:BB:CC:DD:EE:01,bridge=vmbr1",
        extra_config=None,
    ):
        """Insert a VM, template, or container into the fake state."""
        cfg = {
            "name": name,
            "cores": int(cores),
            "memory": int(memory_mb),
            "description": description,
            "tags": tags,
        }
        if net0 is not None:
            cfg["net0"] = net0
        if vm_type == "qemu":
            cfg["boot"] = "order=scsi0"
            cfg["scsi0"] = "local-lvm:vm-%d-disk-0,size=%dG" % (int(vmid), int(disk_gb))
        if extra_config:
            cfg.update(extra_config)
        vm = {
            "vmid": int(vmid),
            "node": node or self.node,
            "type": vm_type,
            "name": name,
            "status": status,
            "template": int(template),
            "pool": pool,
            "tags": tags,
            "maxcpu": int(cores),
            "maxmem": int(memory_mb) * 1024 * 1024,
            "maxdisk": int(disk_gb) * 1024 * 1024 * 1024,
            "config": cfg,
        }
        with self.lock:
            self.vms[int(vmid)] = vm
        return vm

    def new_task_locked(self, kind, vmid, exitstatus="OK", polls_left=0):
        self._task_seq += 1
        upid = "UPID:%s:%08x:%08x:65000000:%s:%d:%s:" % (
            self.node,
            self._task_seq,
            self._task_seq * 17,
            kind,
            int(vmid),
            self.token_id,
        )
        self.tasks[upid] = {
            "upid": upid,
            "status": "stopped" if polls_left <= 0 else "running",
            "exitstatus": exitstatus,
            "polls_left": int(polls_left),
        }
        return upid


class FakePveServer(http.server.ThreadingHTTPServer):
    """In-process HTTPS server backed by FakePveState."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, state=None, cert_path=CERT_PATH, key_path=KEY_PATH):
        self.state = state or FakePveState()
        self._handler_lock = threading.Lock()
        self._handler_threads = []
        handler = _make_pve_handler(self.state)
        super().__init__(("127.0.0.1", 0), handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
        self.socket = ctx.wrap_socket(self.socket, server_side=True)
        self._thread = None

    def process_request(self, request, client_address):
        thread = threading.Thread(
            target=self.process_request_thread,
            args=(request, client_address),
            daemon=self.daemon_threads,
        )
        with self._handler_lock:
            self._handler_threads = [t for t in self._handler_threads if t.is_alive()]
            self._handler_threads.append(thread)
        thread.start()

    @property
    def url(self):
        host, port = self.server_address[:2]
        return "https://%s:%d" % (host, port)

    def start(self):
        self._thread = threading.Thread(target=self.serve_forever, name="fake-pve", daemon=True)
        self._thread.start()
        return self

    def close(self):
        self.state.stopping.set()
        self.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        with self._handler_lock:
            threads = list(self._handler_threads)
        deadline = time.monotonic() + 2.0
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
        self.server_close()

    def handle_error(self, request, client_address):
        # Expected when a pinned client drops the connection after rejecting the certificate.
        pass


def _read_exact(stream, length):
    chunks = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _make_pve_handler(state):
    class FakePveHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        rbufsize = 0

        def log_message(self, format, *args):
            pass

        def _send_json(self, status, data):
            raw = json.dumps(data).encode("utf-8")
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _read_form(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = _read_exact(self.rfile, length) if length > 0 else b""
            parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
            return {k: v[-1] for k, v in parsed.items()}

        def _check_auth(self):
            auth = self.headers.get("Authorization") or ""
            if not hmac.compare_digest(auth, state.expected_auth()):
                self._send_json(401, {"message": "authentication failure"})
                return False
            return True

        def _record(self, method):
            with state.lock:
                state.requests.append((method, self.path))

        def do_GET(self):
            self._record("GET")
            if not self._check_auth():
                return
            split = urlsplit(self.path)
            path = split.path
            query = parse_qs(split.query, keep_blank_values=True)

            if path == "/api2/json/cluster/resources":
                with state.lock:
                    items = [
                        {
                            "vmid": vm["vmid"],
                            "node": vm["node"],
                            "type": vm["type"],
                            "name": vm["name"],
                            "status": vm["status"],
                            "template": vm["template"],
                            "pool": vm["pool"],
                            "tags": vm["tags"],
                            "maxcpu": vm["maxcpu"],
                            "maxmem": vm["maxmem"],
                            "maxdisk": vm["maxdisk"],
                        }
                        for vm in state.vms.values()
                    ]
                self._send_json(200, {"data": items})
                return

            m = _RE_NODE_STATUS.match(path)
            if m:
                with state.lock:
                    used = max(0, state.memory_total - state.memory_free)
                    mem = {"free": state.memory_free, "total": state.memory_total, "used": used}
                    data = {"memory": mem}
                    if state.cpus:
                        data["cpuinfo"] = {"cpus": state.cpus}
                self._send_json(200, {"data": data})
                return

            m = _RE_VM_PENDING.match(path)
            if m:
                with state.lock:
                    vm = state.vms.get(int(m.group(2)))
                    if vm is None:
                        self._send_json(500, {"message": "VM does not exist"})
                        return
                    waiting = vm.get("pending", {})
                    items = []
                    for key in sorted(set(vm["config"]) | set(waiting)):
                        item = {"key": key}
                        if key in vm["config"]:
                            item["value"] = vm["config"][key]
                        if key in waiting:
                            if waiting[key] is None:
                                item["delete"] = 1
                            else:
                                item["pending"] = waiting[key]
                        items.append(item)
                self._send_json(200, {"data": items})
                return

            m = _RE_VM_CONFIG.match(path)
            if m:
                vmid = int(m.group(2))
                cb = state.on_before_config
                if cb is not None:
                    cb(state, vmid)
                with state.lock:
                    vm = state.vms.get(vmid)
                    if vm is None:
                        self._send_json(500, {"message": "Configuration file for VM %d does not exist" % vmid})
                        return
                    cfg = dict(vm["config"])
                self._send_json(200, {"data": cfg})
                return

            m = _RE_TASK_STATUS.match(path)
            if m:
                upid = unquote(m.group(2))
                with state.lock:
                    task = state.tasks.get(upid)
                    if task is None:
                        self._send_json(404, {"message": "task not found"})
                        return
                    if task["polls_left"] > 0:
                        task["polls_left"] -= 1
                        resp = {"upid": upid, "status": "running"}
                    else:
                        task["status"] = "stopped"
                        resp = {"upid": upid, "status": "stopped", "exitstatus": task["exitstatus"]}
                self._send_json(200, {"data": resp})
                return

            m = _RE_VM_POWER.match(path)
            if m and m.group(3) == "current":
                vmid = int(m.group(2))
                with state.lock:
                    vm = state.vms.get(vmid)
                    if vm is None:
                        self._send_json(500, {"message": "VM %d does not exist" % vmid})
                        return
                    info = {"vmid": vmid, "name": vm["name"], "status": vm["status"]}
                self._send_json(200, {"data": info})
                return

            m = _RE_VM_VNCWS.match(path)
            if m:
                self._handle_vncwebsocket(int(m.group(2)), query)
                return

            self._send_json(404, {"message": "not found"})

        def do_PUT(self):
            self._record("PUT")
            if not self._check_auth():
                return
            path = urlsplit(self.path).path
            m = _RE_VM_RESIZE.match(path)
            if m:
                vmid = int(m.group(2))
                form = self._read_form()
                with state.lock:
                    vm = state.vms.get(vmid)
                    disk, size = form.get("disk", ""), form.get("size", "")
                    if vm is None or disk not in vm["config"] or not re.match(r"^\d+G$", size):
                        self._send_json(400, {"message": "bad resize request"})
                        return
                    if state.resize_fails:
                        self._send_json(500, {"message": "no space left in the storage"})
                        return
                    new_bytes = int(size[:-1]) * 1024 ** 3
                    if new_bytes < vm["maxdisk"]:
                        self._send_json(400, {"message": "shrinking disks is not supported"})
                        return
                    vm["maxdisk"] = new_bytes
                    vm["config"][disk] = re.sub(r"size=\d+G", "size=" + size, str(vm["config"][disk]))
                    state.resized.append((vmid, disk, size))
                    upid = state.new_task_locked("resize", vmid, exitstatus="OK")
                self._send_json(200, {"data": upid})
                return
            m = _RE_VM_CONFIG.match(path)
            if not m:
                self._send_json(404, {"message": "not found"})
                return
            vmid = int(m.group(2))
            form = self._read_form()
            problems = {}
            with state.lock:
                vm = state.vms.get(vmid)
                if vm is None:
                    self._send_json(500, {"message": "VM %d does not exist" % vmid})
                    return
                cfg, running = vm["config"], vm["status"] == "running"
                waiting = vm.setdefault("pending", {})
                for key in [k for k in form.pop("delete", "").split(",") if k]:
                    if running and key in cfg:
                        waiting[key] = None
                    else:
                        cfg.pop(key, None)
                        waiting.pop(key, None)
                for key, val in form.items():
                    if key in state.sticky_net_keys:
                        continue
                    val = int(val) if key in _INT_KEYS else val
                    if cfg.get(key) == val:
                        waiting.pop(key, None)  # the same value as now: an older waiting change goes away
                        continue
                    if not running:
                        cfg[key] = val
                        waiting.pop(key, None)
                        continue
                    # A running VM: Proxmox puts in what it can and keeps the rest for the next start.
                    if key in ("cores", "hotplug", "numa"):
                        waiting[key] = val
                    elif key == "vcpus":
                        if "cpu" not in _hot(cfg):
                            waiting[key] = val
                        elif val > int(cfg.get("cores") or 0):
                            waiting[key] = val
                            problems[key] = "hotplug problem - unable to hotplug more vcpus than maxcpus"
                        else:
                            cfg[key] = val
                            waiting.pop(key, None)
                    elif key == "memory":
                        if "memory" not in _hot(cfg) or not int(cfg.get("numa") or 0):
                            waiting[key] = val
                        elif val < int(cfg.get("memory") or 0) and state.memory_unplug_fails:
                            waiting[key] = val
                            problems[key] = "hotplug problem - error unplugging memory"
                        else:
                            cfg[key] = val
                            waiting.pop(key, None)
                    else:
                        cfg[key] = val
                if "name" in form:
                    vm["name"] = form["name"]
                if "tags" in form:
                    vm["tags"] = form["tags"]
                apply_sizes(vm)
            if problems:
                self._send_json(400, {"message": "Parameter verification failed.", "errors": problems})
                return
            self._send_json(200, {"data": None})

        def do_POST(self):
            self._record("POST")
            if not self._check_auth():
                return
            path = urlsplit(self.path).path
            form = self._read_form()

            m = _RE_VM_CLONE.match(path)
            if m:
                tmpl_id = int(m.group(2))
                newid = int(form["newid"])
                name = form.get("name", "vm-%d" % newid)
                pool = form.get("pool", "")
                description = form.get("description", "")
                with state.lock:
                    tmpl = state.vms.get(tmpl_id)
                    if tmpl is None or not tmpl["template"]:
                        self._send_json(500, {"message": "VM %d is not a template" % tmpl_id})
                        return
                    if newid in state.vms:
                        self._send_json(500, {"message": "VM %d already exists" % newid})
                        return
                    blocked = sorted({b for k, v in tmpl["config"].items() if re.match(r"^net\d+$", k)
                                      for b in re.findall(r"bridge=([^,]+)", str(v)) if b not in state.usable_bridges})
                    if blocked:
                        self._send_json(403, {"message": "Permission check failed (/sdn/zones/localnetwork/%s, SDN.Use)" % blocked[0]})
                        return
                    if state.fail_clone:
                        reason = state.fail_clone if isinstance(state.fail_clone, str) else "ERROR: clone failed"
                        upid = state.new_task_locked("qmclone", newid, exitstatus=reason, polls_left=0)
                    else:
                        cfg = dict(tmpl["config"])
                        cfg["name"] = name
                        cfg["description"] = description
                        cfg["tags"] = ""
                        for net_key, net_val in state.clone_extra_net.items():
                            cfg[net_key] = net_val
                        state.vms[newid] = {
                            "vmid": newid,
                            "node": state.node,
                            "type": "qemu",
                            "name": name,
                            "status": "stopped",
                            "template": 0,
                            "pool": pool,
                            "tags": "",
                            "maxcpu": tmpl["maxcpu"],
                            "maxmem": tmpl["maxmem"],
                            "maxdisk": tmpl["maxdisk"],
                            "config": cfg,
                        }
                        state.cloned_vmids.append(newid)
                        upid = state.new_task_locked("qmclone", newid, exitstatus="OK", polls_left=state.clone_polls)
                self._send_json(200, {"data": upid})
                return

            m = _RE_VM_POWER.match(path)
            if m and m.group(3) in ("start", "stop"):
                vmid = int(m.group(2))
                action = m.group(3)
                cb = None
                with state.lock:
                    vm = state.vms.get(vmid)
                    if vm is None:
                        self._send_json(500, {"message": "VM %d does not exist" % vmid})
                        return
                    if action == "start":
                        if vm["status"] != "running":
                            start_applies_waiting(vm)
                        vm["status"] = "running"
                        state.started_vmids.append(vmid)
                    else:
                        vm["status"] = "stopped"
                        state.stopped_vmids.append(vmid)
                        cb = state.on_stop
                    upid = state.new_task_locked("qm" + action, vmid, exitstatus="OK")
                if cb is not None:
                    cb(state, vmid)
                self._send_json(200, {"data": upid})
                return

            m = _RE_VM_VNCPROXY.match(path)
            if m:
                vmid = int(m.group(2))
                if form.get("websocket") != "1" or form.get("generate-password") != "1":
                    self._send_json(400, {"message": "expected websocket=1 and generate-password=1"})
                    return
                with state.lock:
                    if vmid not in state.vms:
                        self._send_json(500, {"message": "VM %d does not exist" % vmid})
                        return
                    port = 5900 + (vmid % 100)
                    # Include characters that require URL encoding to exercise vncticket quoting.
                    ticket = "PVEVNC:%s+/%s==" % (secrets.token_hex(6), secrets.token_hex(4))
                    password = secrets.token_hex(4)
                    state.vnc_tickets[(vmid, str(port), ticket)] = {"password": password}
                self._send_json(200, {"data": {"port": port, "ticket": ticket, "password": password}})
                return

            self._send_json(404, {"message": "not found"})

        def do_DELETE(self):
            self._record("DELETE")
            if not self._check_auth():
                return
            path = urlsplit(self.path).path
            m = _RE_VM_ITEM.match(path)
            if not m:
                self._send_json(404, {"message": "not found"})
                return
            vmid = int(m.group(2))
            with state.lock:
                if vmid not in state.vms:
                    self._send_json(500, {"message": "VM %d does not exist" % vmid})
                    return
                del state.vms[vmid]
                state.deleted_vmids.append(vmid)
                upid = state.new_task_locked("qmdestroy", vmid, exitstatus="OK")
            self._send_json(200, {"data": upid})

        def _handle_vncwebsocket(self, vmid, query):
            upgrade = (self.headers.get("Upgrade") or "").strip().lower()
            ws_key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
            ws_proto = (self.headers.get("Sec-WebSocket-Protocol") or "").strip()
            port = (query.get("port") or [""])[0]
            ticket = (query.get("vncticket") or [""])[0]
            if upgrade != "websocket" or not ws_key:
                self._send_json(400, {"message": "missing websocket upgrade headers"})
                return
            with state.lock:
                valid = (vmid, port, ticket) in state.vnc_tickets
            if not valid:
                self._send_json(401, {"message": "invalid vnc ticket"})
                return

            accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            lines = [
                "HTTP/1.1 101 Switching Protocols",
                "Upgrade: websocket",
                "Connection: Upgrade",
                "Sec-WebSocket-Accept: %s" % accept,
            ]
            if ws_proto:
                lines.append("Sec-WebSocket-Protocol: %s" % ws_proto)
            raw_resp = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

            self.close_connection = True
            self.connection.sendall(raw_resp)
            self.connection.settimeout(0.2)
            while not state.stopping.is_set():
                try:
                    chunk = self.connection.recv(4096)
                except TimeoutError:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                with contextlib.suppress(OSError):
                    self.connection.sendall(chunk)

    return FakePveHandler
