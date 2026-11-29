"""Tests for the Proxmox node controller against the in-process fake PVE API."""

import base64
import contextlib
import hashlib
import http.client
import io
import json
import os
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tests"))

from fake_pve import FakePveServer, FakePveState, WS_GUID, cert_sha256  # noqa: E402
from pal.controller.__main__ import main as cli_main  # noqa: E402
from pal.controller.auth import sign_request  # noqa: E402
from pal.controller.pve import PveClient, PveTlsError  # noqa: E402
from pal.controller.server import ConfigError, create_server, load_config  # noqa: E402

TMP_ROOT = os.path.join(REPO, "tmp")


class MutableClock:
    """Controllable clock for deterministic time-window and TTL tests."""

    def __init__(self, start=1700000000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class ControllerHarness:
    """Starts a FakePveServer and a node controller on ephemeral 127.0.0.1 ports."""

    def __init__(self, *, app_vm_ip="127.0.0.1", quota=None, reserve_memory_mb=4096, tls_sha256=None):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.tmpdir = tempfile.mkdtemp(prefix="ctl-", dir=TMP_ROOT)
        self.secret = "super-secret-hmac-key-0123456789"
        self.token_secret = "pve-api-token-secret-abcdef"
        self.auth_clock = MutableClock(1700000000.0)
        self.vnc_clock = MutableClock(1000.0)

        self.state = FakePveState(
            node="pve-lab-01",
            pool="pal-lab",
            token_id="pal-ctl-lab@pve!lab",
            token_secret=self.token_secret,
        )
        # Two valid templates + one non-template VM for catalog availability tests.
        self.state.add_vm(
            9001, "tmpl-win11", template=1, cores=4, memory_mb=8192, disk_gb=80,
            net0="virtio=AA:BB:CC:DD:EE:01,bridge=vmbr1",
        )
        self.state.add_vm(
            9002, "tmpl-linux", template=1, cores=2, memory_mb=4096, disk_gb=40,
            net0="virtio=AA:BB:CC:DD:EE:02,bridge=vmbr1",
        )
        self.state.add_vm(
            9003, "not-a-template", template=0, cores=2, memory_mb=4096, disk_gb=40,
        )

        self.pve_server = FakePveServer(self.state).start()

        self.secret_file = os.path.join(self.tmpdir, "hmac.secret")
        self.token_file = os.path.join(self.tmpdir, "pve.token")
        self.config_file = os.path.join(self.tmpdir, "config.json")
        self._write_private(self.secret_file, self.secret + "\n")
        self._write_private(self.token_file, self.token_secret + "\n")

        pin = tls_sha256 if tls_sha256 is not None else cert_sha256()
        # Format with colons to verify colon-separated fingerprints are accepted.
        formatted_pin = ":".join(pin[i:i + 2] for i in range(0, len(pin), 2)).upper()

        self.raw_config = {
            "deployment": "lab",
            "deployment_id": "dep-uuid-1234",
            "node": "pve-lab-01",
            "pool": "pal-lab",
            "bridge": "vmbr1",
            "storage": "local-lvm",
            "vmid_range": [9300, 9309],
            "quota": quota or {"computers": 4, "cores": 10, "memory_mb": 20480, "disk_gb": 200},
            "reserve_memory_mb": reserve_memory_mb,
            "types": [
                {
                    "id": "windows",
                    "label": "Windows 11",
                    "os": "windows",
                    "template_vmid": 9001,
                    "cores": 4,
                    "memory_mb": 8192,
                    "disk_gb": 80,
                },
                {
                    "id": "linux",
                    "label": "Linux VM",
                    "os": "linux",
                    "template_vmid": 9002,
                    "cores": 2,
                    "memory_mb": 4096,
                    "disk_gb": 40,
                },
                {
                    "id": "android",
                    "label": "Android",
                    "os": "android",
                    "template_vmid": 9003,
                    "cores": 2,
                    "memory_mb": 4096,
                    "disk_gb": 40,
                },
                {
                    "id": "macos",
                    "label": "macOS",
                    "os": "macos",
                    "template_vmid": 9099,
                    "cores": 4,
                    "memory_mb": 8192,
                    "disk_gb": 80,
                },
            ],
            "listen": {"host": "127.0.0.1", "port": 0},
            "app_vm_ip": app_vm_ip,
            "api": {
                "url": self.pve_server.url,
                "token_id": "pal-ctl-lab@pve!lab",
                "token_file": self.token_file,
                "tls_sha256": formatted_pin,
            },
            "secret_file": self.secret_file,
            "version": "0.1.0-test",
        }
        self._write_private(self.config_file, json.dumps(self.raw_config, indent=2))
        self.config = load_config(self.config_file)
        self.server = create_server(
            self.config,
            auth_clock=self.auth_clock,
            vnc_clock=self.vnc_clock,
            poll_interval=0.01,
            vnc_ttl=30.0,
        )
        self.host, self.port = self.server.server_address[:2]
        self._ctl_thread = threading.Thread(target=self.server.serve_forever, name="test-controller", daemon=True)
        self._ctl_thread.start()
        self._req_lock = threading.Lock()

    def next_timestamp(self):
        """Return a strictly increasing fresh timestamp synchronized with auth_clock."""
        with self._req_lock:
            self.auth_clock.advance(1.0)
            return int(self.auth_clock.now)

    @staticmethod
    def _write_private(path, text):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        if os.name == "posix":
            os.chmod(path, 0o600)

    def close(self):
        self.server.controller.wait_all_jobs(timeout=5.0)
        self.server.shutdown()
        self._ctl_thread.join(timeout=5.0)
        self.server.server_close()
        self.pve_server.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def request(self, method, path, body=None, *, signed=True, secret=None, timestamp=None, extra_headers=None, nonce=None):
        raw_body = b""
        headers = {}
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else body
            headers["Content-Type"] = "application/json"
        if signed:
            ts = self.next_timestamp() if timestamp is None else int(timestamp)
            nonce = nonce or secrets.token_hex(16)
            sig = sign_request(secret or self.secret, method, path, ts, raw_body, nonce)
            headers["X-PAL-Time"] = str(ts)
            headers["X-PAL-Nonce"] = nonce
            headers["X-PAL-Signature"] = sig
        if extra_headers:
            headers.update(extra_headers)

        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        try:
            conn.request(method, path, body=raw_body if raw_body else None, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
        finally:
            conn.close()

        parsed = None
        if data:
            try:
                parsed = json.loads(data.decode("utf-8"))
            except ValueError:
                parsed = None
        return status, parsed, data

    def wait_job(self, job_id, timeout=5.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            status, payload, _ = self.request("GET", "/v1/jobs/%s" % job_id)
            if status != 200:
                raise AssertionError("Unexpected status polling job %s: %d" % (job_id, status))
            last = payload
            if payload["state"] in ("done", "failed"):
                return payload
            time.sleep(0.01)
        raise AssertionError("Timed out waiting for job %s (last=%r)" % (job_id, last))

    def create_computer(self, cid, type_id="linux"):
        status, data, _ = self.request("POST", "/v1/computers", {"id": cid, "type": type_id})
        if status != 202:
            raise AssertionError("Expected 202 on create, got %d: %r" % (status, data))
        return self.wait_job(data["job"])


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.h = ControllerHarness()
        self.addCleanup(self.h.close)

    # -------------------------------------------------------- auth & health
    def test_health_is_unsigned_and_minimal(self):
        status, data, _ = self.h.request("GET", "/v1/health", signed=False)
        self.assertEqual(status, 200)
        self.assertEqual(set(data.keys()), {"ok", "node", "version"})
        self.assertEqual(data, {"ok": True, "node": "pve-lab-01", "version": "0.1.0-test"})

    def test_signature_ok_bad_old_and_replayed(self):
        now = int(self.h.auth_clock.now)
        # Valid signature
        nonce = "0123456789abcdef0123456789abcdef"
        status, data, _ = self.h.request("GET", "/v1/computers", timestamp=now, nonce=nonce)
        self.assertEqual(status, 200)
        self.assertEqual(data, {"computers": []})

        # The same request in the same second with a new nonce is a new request, not a replay
        status, _, _ = self.h.request("GET", "/v1/computers", timestamp=now)
        self.assertEqual(status, 200)

        # Missing or malformed nonce
        sig = sign_request(self.h.secret, "GET", "/v1/computers", now, b"")
        status, _, raw = self.h.request("GET", "/v1/computers", signed=False,
                                        extra_headers={"X-PAL-Time": str(now), "X-PAL-Signature": sig})
        self.assertEqual((status, raw), (401, b""))
        status, _, raw = self.h.request("GET", "/v1/computers", timestamp=now, nonce="not-hex")
        self.assertEqual((status, raw), (401, b""))

        # Exact replay (same nonce) within 120s must be refused with 401 and no detail
        status, _, raw = self.h.request("GET", "/v1/computers", timestamp=now, nonce=nonce)
        self.assertEqual(status, 401)
        self.assertEqual(raw, b"")

        # Bad secret
        status, _, raw = self.h.request("GET", "/v1/computers", secret="wrong-secret", timestamp=now + 1)
        self.assertEqual(status, 401)
        self.assertEqual(raw, b"")

        # Tampered body (signature computed over different body)
        bad_nonce = secrets.token_hex(16)
        bad_sig = sign_request(self.h.secret, "POST", "/v1/computers", now + 2, b'{"id":"a","type":"linux"}', bad_nonce)
        status, _, raw = self.h.request(
            "POST",
            "/v1/computers",
            body=b'{"id":"b","type":"linux"}',
            signed=False,
            extra_headers={"X-PAL-Time": str(now + 2), "X-PAL-Nonce": bad_nonce, "X-PAL-Signature": bad_sig},
        )
        self.assertEqual(status, 401)
        self.assertEqual(raw, b"")

        # Too old (> 60 s in the past)
        status, _, raw = self.h.request("GET", "/v1/computers", timestamp=now - 61)
        self.assertEqual(status, 401)
        self.assertEqual(raw, b"")

        # Too far in the future (> 60 s ahead)
        status, _, raw = self.h.request("GET", "/v1/computers", timestamp=now + 61)
        self.assertEqual(status, 401)
        self.assertEqual(raw, b"")

        # Missing signature headers
        status, _, raw = self.h.request("GET", "/v1/computers", signed=False)
        self.assertEqual(status, 401)
        self.assertEqual(raw, b"")

    def test_wrong_client_address_refused_except_health(self):
        other = ControllerHarness(app_vm_ip="10.77.0.10")
        self.addCleanup(other.close)

        # Health still succeeds unsigned from 127.0.0.1
        status, data, _ = other.request("GET", "/v1/health", signed=False)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

        # Signed request from 127.0.0.1 (not app_vm_ip 10.77.0.10) is refused with empty 401
        status, _, raw = other.request("GET", "/v1/computers")
        self.assertEqual(status, 401)
        self.assertEqual(raw, b"")

    # -------------------------------------------------------------- catalog
    def test_catalog_availability(self):
        status, data, _ = self.h.request("GET", "/v1/catalog")
        self.assertEqual(status, 200)
        by_id = {t["id"]: t for t in data["types"]}

        self.assertTrue(by_id["windows"]["available"])
        self.assertEqual(by_id["windows"]["reason"], "")
        self.assertTrue(by_id["linux"]["available"])

        # VMID 9003 exists, but is not a template
        self.assertFalse(by_id["android"]["available"])
        self.assertIn("template", by_id["android"]["reason"].lower())

        # VMID 9099 does not exist
        self.assertFalse(by_id["macos"]["available"])
        self.assertIn("9099", by_id["macos"]["reason"])

    def test_template_on_another_bridge_is_unavailable_with_the_reason(self):
        # Real Proxmox refuses the clone (SDN.Use on vmbr0, HTTP 403): the type is shown unavailable instead.
        with self.h.state.lock:
            self.h.state.vms[9001]["config"]["net0"] = "virtio=AA:BB:CC:DD:EE:01,bridge=vmbr0"
        status, data, _ = self.h.request("GET", "/v1/catalog")
        self.assertEqual(status, 200)
        windows = {t["id"]: t for t in data["types"]}["windows"]
        self.assertFalse(windows["available"])
        self.assertIn("net0 su 'vmbr0'", windows["reason"])
        self.assertIn("bridge=vmbr1", windows["reason"])
        status, data, _ = self.h.request("POST", "/v1/computers", {"id": "win-9", "type": "windows"})
        job = self.h.wait_job(data["job"]) if status == 202 else data
        self.assertNotEqual(job.get("state"), "done", job)
        self.assertIn("bridge del lab", json.dumps(job, ensure_ascii=False))
        self.assertEqual(self.h.state.cloned_vmids, [], "no clone attempted")

    # ---------------------------------------------------- create happy path
    def test_create_happy_path_sets_identity_pool_tags_and_bridge(self):
        # Template 9001 is on the lab bridge; the clone's cards end on vmbr1.
        job = self.h.create_computer("win-1", "windows")
        self.assertEqual(job["state"], "done", job)
        self.assertEqual(job["stage"], len(job["stages"]))
        self.assertEqual(len(job["stages"]), 4)
        self.assertEqual(job["result"]["id"], "win-1")
        self.assertEqual(job["result"]["vmid"], 9300)
        self.assertEqual(job["result"]["name"], "pal-lab-win-1")

        vm = self.h.state.vms[9300]
        self.assertEqual(vm["pool"], "pal-lab")
        self.assertEqual(vm["status"], "running")
        tags = set(vm["tags"].split(";"))
        self.assertEqual(tags, {"pal-lab", "pal-computer"})
        desc_lines = [line.strip() for line in vm["config"]["description"].splitlines()]
        self.assertIn("pal-deployment-id dep-uuid-1234", desc_lines)
        self.assertIn("pal-computer win-1", desc_lines)
        self.assertIn("bridge=vmbr1", vm["config"]["net0"])
        self.assertNotIn("bridge=vmbr0", vm["config"]["net0"])

        # Listed in GET /v1/computers and counted in GET /v1/quota
        status, comps, _ = self.h.request("GET", "/v1/computers")
        self.assertEqual(status, 200)
        self.assertEqual(len(comps["computers"]), 1)
        self.assertEqual(comps["computers"][0]["id"], "win-1")
        self.assertEqual(comps["computers"][0]["type"], "windows")
        self.assertEqual(comps["computers"][0]["vmid"], 9300)

        status, quota, _ = self.h.request("GET", "/v1/quota")
        self.assertEqual(status, 200)
        self.assertEqual(quota["computers"], {"used": 1, "max": 4})
        self.assertEqual(quota["cores"], {"used": 4, "max": 10})
        self.assertEqual(quota["memory_mb"], {"used": 8192, "max": 20480})
        self.assertEqual(quota["disk_gb"], {"used": 80, "max": 200})
        self.assertGreater(quota["node_free_memory_mb"], 0)

    def test_clone_failure_reports_failed_job(self):
        self.h.state.fail_clone = "ERROR: disk full"
        job = self.h.create_computer("lin-fail", "linux")
        self.assertEqual(job["state"], "failed")
        self.assertIn("disk full", job["error"])
        self.assertNotIn(9300, self.h.state.vms)

    # ------------------------------------------------------- quota refusals
    def test_quota_refusal_computer_count(self):
        h = ControllerHarness(quota={"computers": 1, "cores": 32, "memory_mb": 65536, "disk_gb": 1000})
        self.addCleanup(h.close)
        self.assertEqual(h.create_computer("c1", "linux")["state"], "done")
        job2 = h.create_computer("c2", "linux")
        self.assertEqual(job2["state"], "failed")
        self.assertIn("computer", job2["error"].lower())
        self.assertEqual(len(h.state.cloned_vmids), 1)

    def test_quota_refusal_cores(self):
        h = ControllerHarness(quota={"computers": 4, "cores": 3, "memory_mb": 65536, "disk_gb": 1000})
        self.addCleanup(h.close)
        job = h.create_computer("w1", "windows")  # needs 4 cores
        self.assertEqual(job["state"], "failed")
        self.assertIn("cpu", job["error"].lower())
        self.assertEqual(h.state.cloned_vmids, [])

    def test_quota_refusal_memory(self):
        h = ControllerHarness(quota={"computers": 4, "cores": 32, "memory_mb": 4096, "disk_gb": 1000})
        self.addCleanup(h.close)
        job = h.create_computer("w1", "windows")  # needs 8192 MB
        self.assertEqual(job["state"], "failed")
        self.assertIn("ram", job["error"].lower())
        self.assertEqual(h.state.cloned_vmids, [])

    def test_quota_refusal_disk(self):
        h = ControllerHarness(quota={"computers": 4, "cores": 32, "memory_mb": 65536, "disk_gb": 60})
        self.addCleanup(h.close)
        job = h.create_computer("w1", "windows")  # needs 80 GB
        self.assertEqual(job["state"], "failed")
        self.assertIn("disco", job["error"].lower())
        self.assertEqual(h.state.cloned_vmids, [])

    def test_quota_refusal_node_free_memory_with_reserve(self):
        # Free memory 10 GB - reserve 4 GB = 6 GB usable; windows needs 8 GB -> refused.
        self.h.state.memory_free = 10 * 1024 * 1024 * 1024
        job = self.h.create_computer("w1", "windows")
        self.assertEqual(job["state"], "failed")
        self.assertIn("memoria libera", job["error"].lower())
        self.assertEqual(self.h.state.cloned_vmids, [])

    # ----------------------------------------------- foreign VM never touched
    def test_foreign_vms_in_range_are_never_listed_counted_or_touched(self):
        # Missing pal-deployment-id (same pool, same tags, same pal-computer line!)
        self.h.state.add_vm(
            9300,
            "pal-lab-foreign-desc",
            status="running",
            pool="pal-lab",
            tags="pal-lab;pal-computer",
            description="pal-deployment-id other-dep\npal-computer foreign-desc\npal-type linux",
        )
        # Missing pal-computer tag (right pool and description)
        self.h.state.add_vm(
            9301,
            "pal-lab-foreign-tag",
            status="running",
            pool="pal-lab",
            tags="pal-lab",
            description="pal-deployment-id dep-uuid-1234\npal-computer foreign-tag\npal-type linux",
        )
        # Wrong pool (right tags and description)
        self.h.state.add_vm(
            9302,
            "pal-lab-foreign-pool",
            status="running",
            pool="other-pool",
            tags="pal-lab;pal-computer",
            description="pal-deployment-id dep-uuid-1234\npal-computer foreign-pool\npal-type linux",
        )
        # Outside vmid_range (right pool, tags, description)
        self.h.state.add_vm(
            9400,
            "pal-lab-foreign-range",
            status="running",
            pool="pal-lab",
            tags="pal-lab;pal-computer",
            description="pal-deployment-id dep-uuid-1234\npal-computer foreign-range\npal-type linux",
        )

        # None appear in /v1/computers or /v1/quota
        status, comps, _ = self.h.request("GET", "/v1/computers")
        self.assertEqual(status, 200)
        self.assertEqual(comps["computers"], [])
        status, quota, _ = self.h.request("GET", "/v1/quota")
        self.assertEqual(status, 200)
        self.assertEqual(quota["computers"]["used"], 0)

        # Start, stop, delete, reset, vnc all refuse with 404 and perform zero PVE mutations
        for fid in ("foreign-desc", "foreign-tag", "foreign-pool", "foreign-range"):
            for method, path in (
                ("POST", "/v1/computers/%s/start" % fid),
                ("POST", "/v1/computers/%s/stop" % fid),
                ("POST", "/v1/computers/%s/reset" % fid),
                ("POST", "/v1/computers/%s/vnc" % fid),
                ("DELETE", "/v1/computers/%s" % fid),
            ):
                st, _, _ = self.h.request(method, path)
                self.assertEqual(st, 404, "%s %s should return 404" % (method, path))

        self.assertEqual(self.h.state.started_vmids, [])
        self.assertEqual(self.h.state.stopped_vmids, [])
        self.assertEqual(self.h.state.deleted_vmids, [])

        # Creating a real computer skips foreign VMIDs 9300-9302 and picks 9303
        job = self.h.create_computer("mine-1", "linux")
        self.assertEqual(job["state"], "done")
        self.assertEqual(job["result"]["vmid"], 9303)

    # ---------------------------------- identity changed before destroy
    def test_identity_changed_between_check_and_destroy_aborts_delete(self):
        job = self.h.create_computer("lin-1", "linux")
        self.assertEqual(job["state"], "done")
        vmid = job["result"]["vmid"]

        # Mutate the VM's description during the stop step right before destroy re-checks identity
        def tamper(state, stopped_vmid):
            if stopped_vmid == vmid:
                with state.lock:
                    state.vms[vmid]["config"]["description"] = "reassigned to someone else"

        self.h.state.on_stop = tamper

        status, data, _ = self.h.request("DELETE", "/v1/computers/lin-1")
        self.assertEqual(status, 202)
        del_job = self.h.wait_job(data["job"])
        self.assertEqual(del_job["state"], "failed")
        self.assertIn("identità", del_job["error"].lower())
        # VM must still exist and delete_vm must never have been called
        self.assertIn(vmid, self.h.state.vms)
        self.assertNotIn(vmid, self.h.state.deleted_vmids)

    # --------------------------------------- network card on another bridge
    def test_network_card_stuck_on_wrong_bridge_destroys_clone_and_fails(self):
        # Inject a net1 on vmbr0 that refuses to change during PUT /config
        self.h.state.clone_extra_net = {"net1": "virtio=AA:BB:CC:DD:EE:99,bridge=vmbr0"}
        self.h.state.sticky_net_keys = {"net1"}

        job = self.h.create_computer("bad-net", "linux")
        self.assertEqual(job["state"], "failed")
        self.assertIn("net1", job["error"])
        self.assertIn("vmbr1", job["error"])
        # The clone was destroyed and never started
        self.assertNotIn(9300, self.h.state.vms)
        self.assertIn(9300, self.h.state.deleted_vmids)
        self.assertNotIn(9300, self.h.state.started_vmids)

    # -------------------------------------------------- start, stop, reset
    def test_start_stop_and_reset_keeps_id_and_vmid(self):
        created = self.h.create_computer("dev-1", "linux")
        self.assertEqual(created["state"], "done")
        vmid = created["result"]["vmid"]
        self.assertEqual(vmid, 9300)

        st, data, _ = self.h.request("POST", "/v1/computers/dev-1/stop")
        self.assertEqual(st, 200)
        self.assertEqual(data["status"], "stopped")
        self.assertEqual(self.h.state.vms[vmid]["status"], "stopped")

        st, data, _ = self.h.request("POST", "/v1/computers/dev-1/start")
        self.assertEqual(st, 200)
        self.assertEqual(data["status"], "running")
        self.assertEqual(self.h.state.vms[vmid]["status"], "running")

        # Reset destroys and clones again, keeping id "dev-1" and reusing VMID 9300
        st, data, _ = self.h.request("POST", "/v1/computers/dev-1/reset")
        self.assertEqual(st, 202)
        reset_job = self.h.wait_job(data["job"])
        self.assertEqual(reset_job["state"], "done", reset_job)
        self.assertEqual(reset_job["result"]["id"], "dev-1")
        self.assertEqual(reset_job["result"]["vmid"], 9300)
        self.assertIn(9300, self.h.state.deleted_vmids)
        self.assertEqual(self.h.state.vms[9300]["status"], "running")

        # Delete removes the VM and frees quota
        st, data, _ = self.h.request("DELETE", "/v1/computers/dev-1")
        self.assertEqual(st, 202)
        del_job = self.h.wait_job(data["job"])
        self.assertEqual(del_job["state"], "done", del_job)
        self.assertNotIn(9300, self.h.state.vms)
        st, quota, _ = self.h.request("GET", "/v1/quota")
        self.assertEqual(st, 200)
        self.assertEqual(quota["computers"]["used"], 0)

    # ---------------------------------------------- VNC session & WS relay
    def _ws_upgrade_raw(self, path, *, signed=True, ws_key="dGhlIHNhbXBsZSBub25jZQ==", proto="binary"):
        ts = self.h.next_timestamp()
        lines = [
            "GET %s HTTP/1.1" % path,
            "Host: %s:%d" % (self.h.host, self.h.port),
            "Upgrade: websocket",
            "Connection: Upgrade",
            "Sec-WebSocket-Key: %s" % ws_key,
            "Sec-WebSocket-Version: 13",
        ]
        if proto:
            lines.append("Sec-WebSocket-Protocol: %s" % proto)
        if signed:
            nonce = secrets.token_hex(16)
            sig = sign_request(self.h.secret, "GET", path, ts, b"", nonce)
            lines.append("X-PAL-Time: %d" % ts)
            lines.append("X-PAL-Nonce: %s" % nonce)
            lines.append("X-PAL-Signature: %s" % sig)
        raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

        sock = socket.create_connection((self.h.host, self.h.port), timeout=5.0)
        try:
            sock.sendall(raw_req)
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf.extend(chunk)
        except Exception:
            sock.close()
            raise
        head, _, leftover = bytes(buf).partition(b"\r\n\r\n")
        return sock, head, leftover

    def test_vnc_session_single_use_expiry_and_signed_relay_both_ways(self):
        job = self.h.create_computer("scr-1", "linux")
        self.assertEqual(job["state"], "done")

        # 1. Create VNC session
        st, vnc, _ = self.h.request("POST", "/v1/computers/scr-1/vnc")
        self.assertEqual(st, 200)
        self.assertTrue(vnc["session"])
        self.assertTrue(vnc["password"])
        ws_path = "/v1/computers/scr-1/vnc/%s" % vnc["session"]

        # Unsigned upgrade must be refused with 401 and must NOT consume the session
        sock, head, _ = self._ws_upgrade_raw(ws_path, signed=False)
        sock.close()
        self.assertTrue(head.startswith(b"HTTP/1.1 401"), head)

        # Signed upgrade succeeds with 101 and relays bytes both ways unchanged
        ws_key = "dGhlIHNhbXBsZSBub25jZQ=="
        expected_accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        sock, head, leftover = self._ws_upgrade_raw(ws_path, signed=True, ws_key=ws_key, proto="binary")
        try:
            self.assertTrue(head.startswith(b"HTTP/1.1 101"), head)
            self.assertIn(("Sec-WebSocket-Accept: %s" % expected_accept).encode("ascii"), head)
            self.assertIn(b"Sec-WebSocket-Protocol: binary", head)

            payload_a = b"RFB 003.008\n\x00\x01\x02hello-vnc"
            sock.sendall(payload_a)
            received = bytearray(leftover)
            while len(received) < len(payload_a):
                chunk = sock.recv(4096)
                self.assertTrue(chunk, "connection closed before echo completed")
                received.extend(chunk)
            self.assertEqual(bytes(received), payload_a)

            payload_b = b"second-frame-\xff\x00\xfe"
            sock.sendall(payload_b)
            received2 = bytearray()
            while len(received2) < len(payload_b):
                chunk = sock.recv(4096)
                self.assertTrue(chunk)
                received2.extend(chunk)
            self.assertEqual(bytes(received2), payload_b)
        finally:
            sock.close()

        # Reusing the same session a second time fails (single use)
        sock2, head2, _ = self._ws_upgrade_raw(ws_path, signed=True)
        sock2.close()
        self.assertTrue(head2.startswith(b"HTTP/1.1 404"), head2)

        # Expiry: create another session, advance VNC clock past 30s -> rejected
        st, vnc2, _ = self.h.request("POST", "/v1/computers/scr-1/vnc")
        self.assertEqual(st, 200)
        self.h.vnc_clock.advance(31.0)
        sock3, head3, _ = self._ws_upgrade_raw("/v1/computers/scr-1/vnc/%s" % vnc2["session"], signed=True)
        sock3.close()
        self.assertTrue(head3.startswith(b"HTTP/1.1 404"), head3)

    # ---------------------------------------------- TLS certificate pinning
    def test_tls_pin_mismatch_sends_no_request_to_pve(self):
        wrong_pin = "0" * 64
        client = PveClient(
            url=self.h.pve_server.url,
            token_id="pal-ctl-lab@pve!lab",
            token_secret=self.h.token_secret,
            tls_sha256=wrong_pin,
            poll_interval=0.01,
        )
        before = len(self.h.state.requests)
        with self.assertRaises(PveTlsError):
            client.cluster_resources("vm")
        self.assertEqual(len(self.h.state.requests), before, "no HTTP request may be sent on TLS pin mismatch")

    # --------------------------------------------- concurrency & validation
    def test_concurrent_creates_serialize_and_get_distinct_vmids(self):
        results = {}

        def worker(cid):
            results[cid] = self.h.create_computer(cid, "linux")

        t1 = threading.Thread(target=worker, args=("par-1",))
        t2 = threading.Thread(target=worker, args=("par-2",))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        self.assertEqual(results["par-1"]["state"], "done", results["par-1"])
        self.assertEqual(results["par-2"]["state"], "done", results["par-2"])
        vmids = {results["par-1"]["result"]["vmid"], results["par-2"]["result"]["vmid"]}
        self.assertEqual(vmids, {9300, 9301})

    def test_config_missing_key_is_refused(self):
        bad = dict(self.h.raw_config)
        del bad["bridge"]
        bad_path = os.path.join(self.h.tmpdir, "missing-key.json")
        self.h._write_private(bad_path, json.dumps(bad))
        with self.assertRaises(ConfigError):
            load_config(bad_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli_main(["--config", bad_path])
        self.assertEqual(code, 2)
        self.assertIn("bridge", err.getvalue())

    @unittest.skipUnless(os.name == "posix", "POSIX file mode bits are not enforced on Windows")
    def test_config_or_secret_readable_by_others_is_refused_on_posix(self):
        os.chmod(self.h.config_file, 0o644)
        try:
            with self.assertRaises(ConfigError):
                load_config(self.h.config_file)
        finally:
            os.chmod(self.h.config_file, 0o600)

        os.chmod(self.h.secret_file, 0o644)
        try:
            with self.assertRaises(ConfigError):
                load_config(self.h.config_file)
        finally:
            os.chmod(self.h.secret_file, 0o600)


if __name__ == "__main__":
    unittest.main()
