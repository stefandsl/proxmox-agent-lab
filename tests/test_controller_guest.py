"""Node controller: guest identity in SMBIOS and addresses from the IP range (docs/PLAN-AGENT-API.md 2.4, 2.5).
Evidence level: PASS (fixture), against the fake Proxmox API."""

import base64
import os
import sys
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tests"))

from pal.controller.server import SMBIOS_MAX, ConfigError, _network_config, check_smbios_room, smbios_with_guest  # noqa: E402
from test_controller import ControllerHarness  # noqa: E402

TOKEN = "pg_" + "A" * 43
URL = "https://10.77.0.10:8091"
PIN = "ab" * 32
GUEST = {"token": TOKEN, "url": URL, "pin": PIN}


def b64(text):
    return base64.b64encode(text.encode()).decode()


def smbios_fields(value):
    return dict(part.split("=", 1) for part in value.split(","))


class Base(unittest.TestCase):
    def setUp(self):
        self.h = ControllerHarness()
        self.addCleanup(self.h.close)
        # The Linux template carries an SMBIOS UUID and a manufacturer, as a real VM does.
        self.h.state.vms[9002]["config"]["smbios1"] = "uuid=11111111-2222-3333-4444-555555555555,manufacturer=Proxmox"

    def create(self, cid, guest=None):
        body = {"id": cid, "type": "linux"}
        if guest is not None:
            body["guest"] = guest
        status, data, _ = self.h.request("POST", "/v1/computers", body)
        if status != 202:
            return status, data
        return status, self.h.wait_job(data["job"])

    def config_of(self, job):
        return self.h.state.vms[job["result"]["vmid"]]["config"]


class GuestIdentity(Base):
    def test_token_and_console_address_reach_the_clone_smbios(self):
        status, job = self.create("g-1", dict(GUEST))
        self.assertEqual(job["state"], "done", job)
        fields = smbios_fields(self.config_of(job)["smbios1"])
        self.assertEqual(fields["uuid"], "11111111-2222-3333-4444-555555555555", "the clone keeps its UUID")
        self.assertEqual(fields["manufacturer"], b64("Proxmox"), "existing text fields are re-encoded, not lost")
        self.assertEqual(fields["serial"], b64(TOKEN))
        self.assertEqual(fields["family"], b64("pal-guest %s %s" % (URL, PIN)), "the VM learns the address and the certificate pin")
        self.assertEqual(fields["base64"], "1")

    def test_without_guest_the_smbios_is_untouched(self):
        status, job = self.create("g-1")
        self.assertEqual(self.config_of(job)["smbios1"], "uuid=11111111-2222-3333-4444-555555555555,manufacturer=Proxmox")

    def test_reset_writes_the_new_token(self):
        status, job = self.create("g-1", dict(GUEST))
        new = "pg_" + "B" * 43
        status, data, _ = self.h.request("POST", "/v1/computers/g-1/reset", {"guest": dict(GUEST, token=new)})
        self.assertEqual(status, 202, data)
        job = self.h.wait_job(data["job"])
        self.assertEqual(job["state"], "done", job)
        self.assertEqual(smbios_fields(self.config_of(job)["smbios1"])["serial"], b64(new))

    def test_bad_guest_records_are_refused_before_any_clone(self):
        bad = [dict(GUEST, token="not-a-token"), dict(GUEST, url="https://10.77.0.10:8091,serial=x"),
               dict(GUEST, url="http://10.77.0.10:8091"), dict(GUEST, url="ftp://x"), dict(GUEST, extra=1),
               {"token": TOKEN, "url": URL}, "string", dict(GUEST, token=TOKEN + ",family=x"),
               dict(GUEST, pin="AB" * 32), dict(GUEST, pin="ab" * 31), dict(GUEST, pin="ab" * 32 + ",x=1")]
        for guest in bad:
            status, data = self.create("g-1", guest)
            self.assertEqual(status, 400, guest)
        self.assertEqual(self.h.state.cloned_vmids, [])

    def test_a_template_with_long_smbios_fields_is_refused_before_cloning(self):
        # Review round 2, finding 7: Proxmox takes at most 512 characters of smbios1.
        long_text = "M" * 150
        self.h.state.vms[9002]["config"]["smbios1"] = "uuid=11111111-2222-3333-4444-555555555555,manufacturer=%s,product=%s" % (long_text, long_text)
        status, job = self.create("g-1", dict(GUEST))
        self.assertEqual(job["state"], "failed", job)
        self.assertIn("512", job["error"])
        self.assertEqual(self.h.state.cloned_vmids, [])

    def test_reset_keeps_the_old_vm_when_the_template_no_longer_fits(self):
        # Review round 3, #12: the check comes before the old VM is destroyed.
        status, job = self.create("g-1", dict(GUEST))
        self.assertEqual(job["state"], "done", job)
        old_vmid = job["result"]["vmid"]
        long_text = "M" * 150
        self.h.state.vms[9002]["config"]["smbios1"] = "manufacturer=%s,product=%s" % (long_text, long_text)
        status, data, _ = self.h.request("POST", "/v1/computers/g-1/reset", {"guest": dict(GUEST)})
        self.assertEqual(status, 202, data)
        job = self.h.wait_job(data["job"])
        self.assertEqual(job["state"], "failed", job)
        self.assertIn("512", job["error"])
        self.assertIn(old_vmid, self.h.state.vms, "the old VM is still there")

    def test_the_largest_value_that_fits_is_accepted(self):
        room = check_smbios_room(self.h.state.vms[9002]["config"]["smbios1"], dict(GUEST))
        self.assertLessEqual(room, SMBIOS_MAX)
        status, job = self.create("g-1", dict(GUEST))
        self.assertEqual(job["state"], "done", job)
        self.assertLessEqual(len(self.config_of(job)["smbios1"]), SMBIOS_MAX)

    def test_smbios_value_rules(self):
        already = "uuid=u,manufacturer=%s,base64=1" % b64("ACME")
        fields = smbios_fields(smbios_with_guest(already, dict(GUEST)))
        self.assertEqual(fields["manufacturer"], b64("ACME"), "an already encoded value is not encoded twice")
        fields = smbios_fields(smbios_with_guest("uuid=u,serial=old,family=old", dict(GUEST)))
        self.assertEqual((fields["serial"], fields["family"]), (b64(TOKEN), b64("pal-guest %s %s" % (URL, PIN))))
        self.assertEqual(smbios_fields(smbios_with_guest(None, dict(GUEST)))["base64"], "1")


class Addresses(Base):
    def setUp(self):
        super().setUp()
        network = _network_config({"ip_range": ["10.77.0.100", "10.77.0.101"], "gateway": "10.77.0.1", "prefix": 24,
                                   "dns": ["1.1.1.1", "9.9.9.9"]})
        controller = self.h.server.controller
        controller.network, controller.ip_range = network, network["ip_range"]

    def test_each_computer_gets_a_free_address_and_cloud_init(self):
        status, one = self.create("a-1")
        status, two = self.create("a-2")
        cfg_one, cfg_two = self.config_of(one), self.config_of(two)
        self.assertEqual(cfg_one["ipconfig0"], "ip=10.77.0.100/24,gw=10.77.0.1")
        self.assertEqual(cfg_two["ipconfig0"], "ip=10.77.0.101/24,gw=10.77.0.1")
        self.assertEqual(cfg_one["nameserver"], "1.1.1.1 9.9.9.9")
        self.assertEqual(cfg_one["ide2"], "local-lvm:cloudinit", "a template without a cloud-init drive gets one")
        self.assertIn("pal-ip 10.77.0.100", cfg_one["description"])
        status, three = self.create("a-3")
        self.assertEqual(three["state"], "failed")
        self.assertIn("Nessun indirizzo libero", three["error"])
        self.assertEqual(len(self.h.state.cloned_vmids), 2, "nothing was cloned for the third one")

    def test_reset_keeps_the_address(self):
        status, one = self.create("a-1")
        self.create("a-2")
        status, data, _ = self.h.request("POST", "/v1/computers/a-1/reset", {})
        job = self.h.wait_job(data["job"])
        self.assertEqual(job["state"], "done", job)
        self.assertEqual(self.config_of(job)["ipconfig0"], "ip=10.77.0.100/24,gw=10.77.0.1")

    def test_network_block_validation(self):
        good = {"ip_range": ["10.77.0.100", "10.77.0.199"], "gateway": "10.77.0.1", "prefix": 24, "dns": ["1.1.1.1"]}
        self.assertEqual(_network_config(good)["prefix"], 24)
        self.assertIsNone(_network_config(None))
        for bad in ({}, dict(good, ip_range=["10.77.0.199", "10.77.0.100"]), dict(good, prefix=33),
                    dict(good, gateway="x"), dict(good, ip_range=["fd00::1", "fd00::2"])):
            with self.assertRaises(ConfigError):
                _network_config(bad)



class Hardening(unittest.TestCase):
    """Review round 2: plain HTTP only on loopback (round 1 #6); bounded connections (finding 9)."""

    def setUp(self):
        self.h = ControllerHarness()
        self.addCleanup(self.h.close)

    def load(self, **changes):
        import json
        from pal.controller.server import load_config
        raw = dict(self.h.raw_config, **changes)
        path = os.path.join(self.h.tmpdir, "config-2.json")
        self.h._write_private(path, json.dumps(raw))
        return load_config(path)

    def test_no_plain_http_on_a_lab_address(self):
        with self.assertRaises(ConfigError) as caught:
            self.load(listen={"host": "10.77.0.1", "port": 8790})
        self.assertIn("tls", str(caught.exception))
        self.assertIsNone(self.load(listen={"host": "127.0.0.1", "port": 0})["tls"], "loopback without TLS stays allowed")

    def test_connections_beyond_the_limit_are_closed_at_once(self):
        import socket
        from pal.controller import server as ctl
        held = []
        self.addCleanup(lambda: [c.close() for c in held])
        host, port = self.h.server.server_address[:2]
        for _ in range(ctl.MAX_HANDLERS):
            held.append(socket.create_connection((host, port), timeout=5))
        deadline = time.time() + 5
        while time.time() < deadline and self.h.server._slots._value > 0:
            time.sleep(0.02)
        self.assertEqual(self.h.server._slots._value, 0, "every slot is held by a silent client")
        extra = socket.create_connection((host, port), timeout=5)
        held.append(extra)
        extra.settimeout(5)
        self.assertEqual(extra.recv(1), b"", "the connection over the limit is closed without a thread")
        for c in held[:-1]:
            c.close()
        deadline = time.time() + 5
        while time.time() < deadline:
            status, _, _ = self.h.request("GET", "/v1/health", signed=False)
            if status == 200:
                break
            time.sleep(0.05)
        self.assertEqual(status, 200, "slots come back when the clients leave")


if __name__ == "__main__":
    unittest.main()
