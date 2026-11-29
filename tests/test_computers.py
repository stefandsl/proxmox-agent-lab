"""Installer tests for on-demand Proxmox VM computers ("Computer su richiesta")."""

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)
TESTS_DIR = os.path.join(REPO, "tests")
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from pal import computers, inventory  # noqa: E402
from pal.errors import BadInput  # noqa: E402
from pal.sim import SIM_CERT_DER  # noqa: E402
from test_engine import INVENTORY, Lab  # noqa: E402

COMPUTERS_TOML = """
[computers]
enabled = true
vmid_range = [9300, 9399]
max_computers = 4
max_cores = 16
max_memory_mb = 32768
max_disk_gb = 400
reserve_memory_mb = 4096

[[computer_type]]
id = "windows"
label = "Windows 11"
os = "windows"
template_vmid = 9001
cores = 4
memory_mb = 8192
disk_gb = 80
"""

TWO_TYPES_TOML = COMPUTERS_TOML + """
[[computer_type]]
id = "linux-vm"
label = "Debian Desktop"
os = "linux"
template_vmid = 9002
cores = 2
memory_mb = 4096
disk_gb = 40
"""


def _base_inventory(extra=""):
    return INVENTORY.format(
        node="pve-lab-01", bridge="vmbr1", cache="/var/lib/proxmox-agent-lab/cache",
        image_url="https://images.example.invalid/cloud.qcow2", sha512="a" * 128, extra=extra,
    )


def _add_template(state, vmid, name="win11-tmpl"):
    state["vms"][str(vmid)] = {
        "config": {"name": name, "net0": "e1000=AA:BB:CC:00:11:22,bridge=vmbr1", "memory": "8192"},
        "status": "stopped", "type": "qemu", "template": 1,
    }


def _add_computer_vm(state, vmid, name, deployment_id, computer_id, deployment="lab", pool="pal-lab", status="running"):
    state["vms"][str(vmid)] = {
        "config": {
            "name": name,
            "tags": "pal-%s;pal-computer" % deployment,
            "description": "Computer su richiesta\npal-deployment-id %s\npal-computer %s\n" % (deployment_id, computer_id),
            "net0": "virtio,bridge=vmbr1",
        },
        "status": status, "type": "qemu", "template": 0, "pool": pool,
    }


class ComputersLab(Lab):
    """Simulated node whose payload archive also carries pal/controller files."""

    def __init__(self, extra=COMPUTERS_TOML, with_template=True, node="pve-lab-01", bridge="vmbr1"):
        super().__init__(extra=extra, node=node, bridge=bridge)
        self._rebuild_payload_with_controller()
        if with_template:
            self.edit(lambda s: _add_template(s, 9001, "win11-tmpl"))

    def _rebuild_payload_with_controller(self):
        with tarfile.open(self.payload, "w:gz") as tar:
            tar.add(self.lock, arcname="lock/upstream.lock.json")
            for rel, content in (
                ("pal/controller/__init__.py", b'"""Simulated controller package."""\n'),
                ("pal/controller/__main__.py", b'print("controller")\n'),
            ):
                info = tarfile.TarInfo(name=rel)
                info.size = len(content)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(content))


class ControllerCodeIsReachable(unittest.TestCase):
    """The controller runs as pal-ctl. Its code must not sit below the launcher's root-only install folder (the first
    real node failed with systemd status 200/CHDIR), and every folder on the way must let other users enter."""

    def test_live_code_folder_is_outside_the_launcher_install_root(self):
        from pal.backend import LiveRunner
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bootstrap.sh"), encoding="utf-8") as fh:
            root = [ln.split("=", 1)[1].strip('"') for ln in fh.read().splitlines() if ln.startswith("INSTALL_ROOT=")][0]
        code = LiveRunner.controller_opt_dir
        import posixpath
        self.assertNotEqual(posixpath.commonpath([root, code]), root, "controller code below %s" % root)

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_a_folder_without_the_enter_bit_for_others_is_reported(self):
        import tempfile
        top = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, top, True)
        inner = os.path.join(top, "a", "b")
        os.makedirs(inner)
        os.chmod(top, 0o755)
        os.chmod(os.path.join(top, "a"), 0o700)
        self.addCleanup(os.chmod, os.path.join(top, "a"), 0o755)
        self.assertEqual(computers._blocked_ancestor(inner), os.path.join(top, "a"))
        os.chmod(os.path.join(top, "a"), 0o755)
        self.assertIsNone(computers._blocked_ancestor(inner))


class InventoryComputers(unittest.TestCase):
    """Inventory loading and validation for [computers] and [[computer_type]]."""

    def test_ip_range_is_checked_against_the_lab_network(self):
        good = inventory.parse(_base_inventory(COMPUTERS_TOML.replace("reserve_memory_mb = 4096\n",
                                                                       "reserve_memory_mb = 4096\nip_range = [\"10.77.0.100\", \"10.77.0.199\"]\n")))
        self.assertEqual(good["computers"]["ip_range"], ["10.77.0.100", "10.77.0.199"])
        self.assertIsNone(inventory.parse(_base_inventory(COMPUTERS_TOML))["computers"]["ip_range"])
        for bad, words in ((["10.88.0.1", "10.88.0.9"], "dentro la rete del lab"),
                           (["10.77.0.199", "10.77.0.100"], "primo <= ultimo"),
                           (["10.77.0.5", "10.77.0.20"], "10.77.0.10"),
                           (["10.77.0.1", "10.77.0.3"], "10.77.0.1"),
                           (["x", "y"], "IPv4")):
            text = COMPUTERS_TOML.replace("reserve_memory_mb = 4096\n", "reserve_memory_mb = 4096\nip_range = %s\n" % str(bad).replace("'", '"'))
            with self.assertRaises(BadInput) as caught:
                inventory.parse(_base_inventory(text))
            self.assertIn(words, str(caught.exception) + str(getattr(caught.exception, "hint", "")), bad)

    def test_the_console_cannot_take_the_guest_channel_port(self):
        # Review round 2, finding 8: with computers on, both would publish 8091 on the app VM.
        self.assertEqual(inventory.GUEST_PORT, computers.GUEST_PORT)
        clash = _base_inventory(COMPUTERS_TOML).replace("[access]\n", "[access]\nconsole_port = 8091\n", 1)
        self.assertIn("console_port = 8091", clash)
        with self.assertRaises(BadInput) as caught:
            inventory.parse(clash)
        self.assertIn("canale ospite", str(caught.exception) + str(getattr(caught.exception, "hint", "")))
        # Without computers the guest channel is published on loopback only, so 8091 stays allowed for the console.
        plain = _base_inventory("").replace("[access]\n", "[access]\nconsole_port = 8091\n", 1)
        self.assertEqual(inventory.parse(plain)["access"]["console_port"], 8091)

    def test_absent_section_disables_feature(self):
        inv = inventory.parse(_base_inventory(""))
        self.assertIsNone(inv["computers"])
        self.assertNotIn("computers", inventory.normalized(inv))

    def test_enabled_false_disables_feature(self):
        inv = inventory.parse(_base_inventory("\n[computers]\nenabled = false\n"))
        self.assertIsNone(inv["computers"])

    def test_valid_sections_and_all_supported_os_values(self):
        extra = """
[computers]
enabled = true
vmid_range = [9300, 9399]
max_computers = 4
max_cores = 16
max_memory_mb = 32768
max_disk_gb = 400
reserve_memory_mb = 4096

[[computer_type]]
id = "lin-1"
label = "Linux"
os = "linux"
template_vmid = 9001
cores = 2
memory_mb = 4096
disk_gb = 40

[[computer_type]]
id = "win-1"
label = "Windows 11"
os = "windows"
template_vmid = 9002
cores = 4
memory_mb = 8192
disk_gb = 80

[[computer_type]]
id = "and-1"
label = "Android"
os = "android"
template_vmid = 9003
cores = 2
memory_mb = 4096
disk_gb = 32

[[computer_type]]
id = "mac-1"
label = "macOS"
os = "macos"
template_vmid = 9004
cores = 4
memory_mb = 8192
disk_gb = 80
"""
        inv = inventory.parse(_base_inventory(extra))
        self.assertTrue(inv["computers"]["enabled"])
        self.assertEqual(inv["computers"]["vmid_range"], [9300, 9399])
        self.assertEqual([t["os"] for t in inv["computers"]["types"]], ["linux", "windows", "android", "macos"])

    def test_range_bounds_and_order_are_validated(self):
        for bad_range in ("[50, 9399]", "[9400, 9300]", "[9300, 1000000000]", "[9300]"):
            with self.assertRaises(BadInput) as ctx:
                inventory.parse(_base_inventory(COMPUTERS_TOML.replace("[9300, 9399]", bad_range)))
            self.assertIn("computers.vmid_range", str(ctx.exception))

    def test_range_overlapping_inventory_vmid_is_rejected(self):
        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(COMPUTERS_TOML.replace("[9300, 9399]", "[9050, 9150]")))
        self.assertIn("9100", str(ctx.exception))

    def test_range_overlapping_template_vmid_is_rejected(self):
        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(COMPUTERS_TOML.replace("template_vmid = 9001", "template_vmid = 9350")))
        self.assertIn("9350", str(ctx.exception))

    def test_invalid_or_duplicate_ids_and_unsupported_os_rejected(self):
        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(COMPUTERS_TOML.replace('id = "windows"', 'id = "Bad_ID"')))
        self.assertIn("computer_type[0].id", str(ctx.exception))

        dup = COMPUTERS_TOML + """
[[computer_type]]
id = "windows"
label = "Windows Alt"
os = "windows"
template_vmid = 9002
cores = 2
memory_mb = 4096
disk_gb = 40
"""
        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(dup))
        self.assertIn("duplicato", str(ctx.exception))

        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(COMPUTERS_TOML.replace('os = "windows"', 'os = "ios"')))
        self.assertIn("computer_type[0].os", str(ctx.exception))

    def test_non_positive_sizes_and_max_below_largest_type_rejected(self):
        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(COMPUTERS_TOML.replace("cores = 4", "cores = 0")))
        self.assertIn("computer_type[0].cores", str(ctx.exception))

        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(COMPUTERS_TOML.replace("max_memory_mb = 32768", "max_memory_mb = 4096")))
        self.assertIn("computers.max_memory_mb", str(ctx.exception))

        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(COMPUTERS_TOML.replace("max_cores = 16", "max_cores = 2")))
        self.assertIn("computers.max_cores", str(ctx.exception))

        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(COMPUTERS_TOML.replace("max_disk_gb = 400", "max_disk_gb = 40")))
        self.assertIn("computers.max_disk_gb", str(ctx.exception))

    def test_enabled_without_any_type_rejected(self):
        only_header = COMPUTERS_TOML.split("[[computer_type]]")[0]
        with self.assertRaises(BadInput) as ctx:
            inventory.parse(_base_inventory(only_header))
        self.assertIn("computer_type", str(ctx.exception))


class PlanComputers(unittest.TestCase):
    """Preflight findings, plan rendering, and plan digest binding."""

    def test_plan_shows_group_and_digest_changes_with_it(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        code, text = lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertEqual(lab.pve_writes(), [], "plan must stay read-only")
        for expected in (
            "Computer su richiesta",
            "pal-lab",
            "pal-ctl-lab@pve",
            "PALComputer-lab",
            "PALTemplate-lab",
            "Token: lab",
            "/pool/pal-lab",
            "/storage/local-lvm",
            "/sdn/zones/localnetwork/vmbr1",
            "/vms/9001",
            "pal-ctl",
            "pal-controller@lab.service",
            "8790",
            "10.77.0.1",
            "firewall",
        ):
            self.assertIn(expected, text)
        first_id = lab.plan_id()
        with open(lab.inventory, "r", encoding="utf-8") as fh:
            raw = fh.read()
        with open(lab.inventory, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(raw.replace("template_vmid = 9001", "template_vmid = 9005"))
        second_id = lab.plan_id()
        self.assertNotEqual(first_id, second_id, "changing computer ACL/template set must change plan_id")

    def test_missing_template_is_a_warning_not_a_block(self):
        lab = ComputersLab(with_template=False)
        self.addCleanup(lab.close)
        code, text = lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertIn("W_COMPUTER_TEMPLATE_MISSING", text)
        self.assertIn("9001", text)

    def test_template_on_another_bridge_warns_with_the_command(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        code, text = lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertNotIn("W_COMPUTER_TEMPLATE_BRIDGE", text)
        lab.edit(lambda s: s["vms"]["9001"]["config"].update(net0="e1000=AA:BB:CC:00:11:22,bridge=vmbr0"))
        code, text = lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertIn("W_COMPUTER_TEMPLATE_BRIDGE", text)
        self.assertIn("qm set 9001 --net0 virtio,bridge=vmbr1", text)

    def test_non_template_vm_at_template_vmid_warns(self):
        lab = ComputersLab(with_template=False)
        self.addCleanup(lab.close)
        lab.edit(lambda s: s["vms"].update({"9001": {"config": {"name": "plain-vm"}, "status": "stopped", "type": "qemu", "template": 0}}))
        code, text = lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertIn("W_COMPUTER_TEMPLATE_MISSING", text)

    def test_foreign_guest_in_range_blocks_plan_and_install(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        lab.edit(lambda s: s["vms"].update({"9350": {"config": {"name": "other-team-vm"}, "status": "running", "type": "qemu"}}))
        for cmd in (("plan",), ("install", "--plan-id", "0000000000000000", "--yes")):
            code, text = lab.run(*cmd)
            self.assertEqual(code, 5, text)
            self.assertIn("E_COMPUTERS_RANGE_OCCUPIED", text)
            self.assertIn("9350", text)
        self.assertEqual(lab.pve_writes(), [])

    def test_missing_pveum_exits_unsupported(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        lab.edit(lambda s: s.update(pveum_missing=True))
        code, text = lab.run("plan")
        self.assertEqual(code, 4, text)
        self.assertIn("pveum", text)

    def test_pve_below_8_1_exits_unsupported(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        lab.edit(lambda s: s.update(version="pve-manager/8.0.4/abcdef (running kernel: 6.2.16-pve)"))
        code, text = lab.run("plan")
        self.assertEqual(code, 4, text)

    def test_feature_off_runs_no_new_simulator_commands(self):
        lab = Lab()
        self.addCleanup(lab.close)
        self.assertEqual(lab.run("plan")[0], 0)
        self.assertEqual(lab.install()[0], 0)
        self.assertEqual(lab.run("status")[0], 0)
        self.assertEqual(lab.run("diagnose")[0], 0)
        self.assertEqual(lab.rollback("purge", "--erase-user-data", "--confirm", "lab")[0], 0)
        for op in lab.sim.ops():
            argv = op["argv"]
            self.assertNotIn(argv[0], ("pveum", "useradd", "id", "systemctl"), "unexpected op when feature is off: %s" % argv)
            if argv[0] == "pvesh":
                self.assertNotIn("/pools", argv[2] if len(argv) > 2 else "")
                self.assertNotIn("/access/", argv[2] if len(argv) > 2 else "")
            if argv[0] == "http":
                self.assertNotIn("/v1/health", argv[2])


class InstallComputers(unittest.TestCase):
    """Install, idempotent rerun, secret hygiene, PVE 9 privilege filtering and hardening."""

    def test_install_creates_every_item_once_and_rerun_creates_nothing(self):
        lab = ComputersLab(extra=TWO_TYPES_TOML)
        self.addCleanup(lab.close)
        lab.edit(lambda s: _add_template(s, 9002, "debian-tmpl"))

        code, text = lab.install()
        self.assertEqual(code, 0, text)

        state = lab.state()
        self.assertIn("pal-lab", state["pools"])
        self.assertIn("PALComputer-lab", state["roles"])
        self.assertIn("PALTemplate-lab", state["roles"])
        self.assertEqual(set(state["roles"]["PALComputer-lab"]["privs"]), set(computers.COMPUTER_PRIVS))
        self.assertEqual(set(state["roles"]["PALTemplate-lab"]["privs"]), set(computers.TEMPLATE_PRIVS))
        self.assertEqual(set(state["roles"]["PALNode-lab"]["privs"]), {"Sys.Audit"}, "node status for the quota, read only")
        self.assertIn("pal-ctl-lab@pve", state["users"])
        self.assertEqual(state["users"]["pal-ctl-lab@pve"]["tokens"]["lab"]["privsep"], 1)
        self.assertIn("pal-ctl", state["sys_users"])
        self.assertEqual(state["services"]["pal-controller@lab.service"], {"enabled": True, "active": True})

        acl_set = {(a["path"], a["type"], a["ugid"], a["roleid"]) for a in state["acls"]}
        for path, role in (
            ("/pool/pal-lab", "PALComputer-lab"),
            ("/storage/local-lvm", "PALComputer-lab"),
            ("/sdn/zones/localnetwork/vmbr1", "PALComputer-lab"),
            ("/nodes/pve-lab-01", "PALNode-lab"),
            ("/vms/9001", "PALTemplate-lab"),
            ("/vms/9002", "PALTemplate-lab"),
        ):
            self.assertIn((path, "user", "pal-ctl-lab@pve", role), acl_set)
            self.assertIn((path, "token", "pal-ctl-lab@pve!lab", role), acl_set)

        etc_dir = os.path.join(lab.sim.controller_etc_dir, "lab")
        cfg_path = os.path.join(etc_dir, "config.json")
        secret_path = os.path.join(etc_dir, "secret")
        token_path = os.path.join(etc_dir, "token")
        helper_path = os.path.join(lab.sim.sbin_dir, "pal-ctl-net-lab")
        unit_path = os.path.join(lab.sim.systemd_dir, "pal-controller@.service")
        rel_dir = os.path.join(lab.sim.controller_opt_dir, "rel-1")

        for path in (cfg_path, secret_path, token_path, helper_path, unit_path, os.path.join(rel_dir, "pal", "__init__.py")):
            self.assertTrue(os.path.isfile(path), "missing expected file: %s" % path)
        ctl_files = os.listdir(os.path.join(rel_dir, "pal", "controller"))
        self.assertTrue(any(f.endswith(".py") for f in ctl_files))

        with open(cfg_path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        expected_tls = hashlib.sha256(SIM_CERT_DER).hexdigest()
        self.assertEqual(cfg["deployment"], "lab")
        self.assertEqual(cfg["deployment_id"], lab.manifest()["deployment_id"])
        self.assertEqual(cfg["node"], "pve-lab-01")
        self.assertEqual(cfg["pool"], "pal-lab")
        self.assertEqual(cfg["bridge"], "vmbr1")
        self.assertEqual(cfg["storage"], "local-lvm")
        self.assertEqual(cfg["vmid_range"], [9300, 9399])
        self.assertEqual(cfg["quota"], {"computers": 4, "cores": 16, "memory_mb": 32768, "disk_gb": 400})
        self.assertEqual(cfg["reserve_memory_mb"], 4096)
        self.assertEqual(cfg["listen"], {"host": "10.77.0.1", "port": 8790})
        self.assertEqual(cfg["app_vm_ip"], "10.77.0.10")
        self.assertEqual(cfg["api"]["url"], "https://127.0.0.1:8006")
        self.assertEqual(cfg["api"]["token_id"], "pal-ctl-lab@pve!lab")
        self.assertEqual(cfg["api"]["tls_sha256"], expected_tls)
        self.assertEqual(cfg["version"], "rel-1")

        with open(unit_path, "r", encoding="utf-8") as fh:
            unit_text = fh.read()
        for directive in (
            "User=pal-ctl",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "PrivateTmp=yes",
            "ExecStartPre=+",
            "ExecStopPost=+",
            "/usr/bin/python3 -I -B -c",
            "WorkingDirectory=",
        ):
            self.assertIn(directive, unit_text)

        with open(secret_path, "r", encoding="utf-8") as fh:
            shared_secret = fh.read().strip()
        with open(token_path, "r", encoding="utf-8") as fh:
            token_secret = fh.read().strip()
        self.assertEqual(len(shared_secret), 64)
        self.assertTrue(len(token_secret) >= 8)

        # Guest handover carries URL and secret, and install.env stays private inside guest.
        guest_env = state["guests"]["10.77.0.10"]["env"]
        self.assertIn("PAL_CONTROLLER_URL=https://10.77.0.1:8790\n", guest_env)
        pin = computers.cert_sha256(os.path.join(etc_dir, "tls.crt"))
        self.assertIn("PAL_CONTROLLER_TLS_SHA256=%s\n" % pin, guest_env, "the console pins the certificate made on the node")
        with open(cfg_path, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["tls"], {"cert": os.path.join(etc_dir, "tls.crt"), "key": os.path.join(etc_dir, "tls.key")})
        self.assertEqual([o["argv"][0] for o in lab.sim.ops()].count("openssl"), 1, "the certificate is made once")
        self.assertIn("PAL_CONTROLLER_SECRET=%s\n" % shared_secret, guest_env)
        self.assertIn("PAL_GUEST_URL=https://10.77.0.10:8091\n", guest_env)
        self.assertIn("PAL_GUEST_PORT=8091\n", guest_env)
        with open(cfg_path, "r", encoding="utf-8") as fh:
            self.assertIsNone(json.load(fh)["network"], "no ip_range in the inventory: templates bring their own network")

        # Neither secret may appear in plan/install output, journal, manifest, or ops log.
        with open(os.path.join(lab.dir, "state", "lab", "journal.jsonl"), "r", encoding="utf-8") as fh:
            journal_text = fh.read()
        with open(os.path.join(lab.dir, "state", "lab", "manifest.json"), "r", encoding="utf-8") as fh:
            manifest_text = fh.read()
        with open(lab.sim.ops_path, "r", encoding="utf-8") as fh:
            ops_text = fh.read()
        for sec in (shared_secret, token_secret):
            self.assertNotIn(sec, text)
            self.assertNotIn(sec, journal_text)
            self.assertNotIn(sec, manifest_text)
            self.assertNotIn(sec, ops_text)

        # Second install must be completely idempotent: zero mutating writes and secrets kept.
        writes_before = len(lab.pve_writes())
        code2, text2 = lab.install()
        self.assertEqual(code2, 0, text2)
        self.assertEqual(len(lab.pve_writes()), writes_before, "healthy rerun must not write to Proxmox or node services")
        with open(secret_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), shared_secret)
        with open(token_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), token_secret)
        for sec in (shared_secret, token_secret):
            self.assertNotIn(sec, text2)

    def test_secret_and_config_file_modes_on_posix(self):
        if os.name != "posix":
            self.skipTest("POSIX file mode bits are not enforced on Windows")
        lab = ComputersLab()
        self.addCleanup(lab.close)
        self.assertEqual(lab.install()[0], 0)
        etc_dir = os.path.join(lab.sim.controller_etc_dir, "lab")
        for name in ("config.json", "secret", "token"):
            mode = stat.S_IMODE(os.stat(os.path.join(etc_dir, name)).st_mode)
            self.assertEqual(mode, 0o640, "%s must be mode 0640" % name)

    def test_unknown_privilege_names_dropped_on_pve9(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        lab.edit(lambda s: s.update(version="pve-manager/9.0.1/deadbeef (running kernel: 6.14.0-pve)"))
        code, text = lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("VM.Config.HWType", text, "dropped privilege must be noted in step output")
        privs = lab.state()["roles"]["PALComputer-lab"]["privs"]
        self.assertNotIn("VM.Config.HWType", privs)
        self.assertIn("VM.Allocate", privs)
        self.assertIn("VM.Clone", privs)

    def test_foreign_helper_file_is_never_overwritten(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        helper = os.path.join(lab.sim.sbin_dir, "pal-ctl-net-lab")
        os.makedirs(os.path.dirname(helper), exist_ok=True)
        theirs = "#!/bin/sh\n# local admin helper\n"
        with open(helper, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(theirs)
        code, text = lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("non viene sovrascritto", text)
        with open(helper, "r", encoding="utf-8", newline="") as fh:
            self.assertEqual(fh.read(), theirs)

    def test_controller_health_failure_exits_not_ready(self):
        lab = ComputersLab()
        self.addCleanup(lab.close)
        lab.edit(lambda s: s.update(controller_health={"status": 503, "body": "starting"}))
        code, text = lab.install()
        self.assertEqual(code, 7, text)
        self.assertIn("Controller computer su richiesta non pronto", text)

    def test_firewall_helper_script_passes_shellcheck(self):
        inv = inventory.parse(_base_inventory(COMPUTERS_TOML))
        script_text = computers.firewall_helper_script(inv)
        self.assertIn('[ "$ACTION" = up ] && set -e', script_text)
        self.assertIn("-s \"$APP\" -d \"$GW\" -p tcp --dport \"$PORT\"", script_text)
        self.assertIn("! -i lo -p tcp --dport \"$PORT\"", script_text)
        shellcheck = os.path.join(REPO, "tmp", "shellcheck", "bin", "shellcheck.exe")
        if not os.path.isfile(shellcheck):
            shellcheck = shutil.which("shellcheck")
        if not shellcheck:
            self.skipTest("shellcheck not installed")
        lab = ComputersLab()
        self.addCleanup(lab.close)
        script = os.path.join(lab.dir, "ctl-helper.sh")
        with open(script, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(script_text)
        res = subprocess.run([shellcheck, "-s", "sh", "-S", "style", script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout)


class DayTwoComputers(unittest.TestCase):
    """Status, diagnose, and purge rollback behavior for on-demand computers."""

    def setUp(self):
        self.lab = ComputersLab()
        self.addCleanup(self.lab.close)
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)

    def _record(self):
        return next(c for c in self.lab.manifest()["node_changes"] if c.get("kind") == "computers")

    def _save_record(self, record):
        path = os.path.join(self.lab.dir, "state", "lab", "manifest.json")
        manifest = self.lab.manifest()
        manifest["node_changes"] = [c for c in manifest["node_changes"] if c.get("kind") != "computers"] + [record]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)

    def test_a_restart_pending_from_a_stopped_run_still_happens(self):
        # Review round 3, #9: the pair was written, the run stopped before "systemctl restart".
        record = self._record()
        record["restart_pending"] = True
        self._save_record(record)
        before = len([o for o in self.lab.sim.ops() if o["argv"][:2] == ["systemctl", "restart"]])
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        after = len([o for o in self.lab.sim.ops() if o["argv"][:2] == ["systemctl", "restart"]])
        self.assertEqual(after, before + 1)
        self.assertNotIn("restart_pending", self._record(), "cleared once the pinned health check passed")

    def test_a_pair_from_an_interrupted_repair_is_made_again(self):
        # Review round 3, #8: a new key with the old certificate, each file matching its own record.
        record = self._record()
        with open(record["tls_key_path"], "a", encoding="ascii") as fh:
            fh.write("# key of an interrupted repair\n")
        with open(record["tls_key_path"], "rb") as fh:
            record["tls_key_sha256"] = hashlib.sha256(fh.read()).hexdigest()
        self._save_record(record)
        openssl_before = len([o for o in self.lab.sim.ops() if o["argv"][:1] == ["openssl"]])
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertGreater(len([o for o in self.lab.sim.ops() if o["argv"][:1] == ["openssl"]]), openssl_before)
        self.assertIn("certificato controller", text)

    def test_status_and_diagnose_report_controller_health(self):
        code, text = self.lab.run("status")
        self.assertEqual(code, 0, text)
        self.assertIn("OK   controller pal-controller@lab.service (10.77.0.1:8790): unità=active, salute=ok", text)

        code, diag = self.lab.run("diagnose")
        self.assertEqual(code, 0, diag)
        self.assertIn("Controller computer su richiesta", diag)
        self.assertIn("unità=active", diag)

        # Stopping the unit causes status to report KO with exit 7.
        self.lab.sim.run(["systemctl", "stop", "pal-controller@lab.service"])
        code, text = self.lab.run("status")
        self.assertEqual(code, 7, text)
        self.assertIn("KO   controller pal-controller@lab.service", text)

    def test_purge_removes_our_computers_and_all_items_but_leaves_foreign_vm(self):
        dep_id = self.lab.manifest()["deployment_id"]
        self.lab.edit(lambda s: (
            _add_computer_vm(s, 9301, "pal-lab-win-1", dep_id, "win-1"),
            s["vms"].update({
                "9302": {
                    "config": {"name": "foreign-in-range", "tags": "prod", "description": "belongs to another admin"},
                    "status": "running", "type": "qemu", "template": 0,
                }
            }),
        ))
        code, preview = self.lab.run("rollback", "--mode", "purge")
        self.assertEqual(code, 0, preview)
        self.assertIn("9301 'pal-lab-win-1'", preview)
        self.assertNotIn("9302", preview, "foreign VM in range must never appear in rollback")
        self.assertLess(preview.index("9301"), preview.index("9100"), "computer VMs are destroyed before inventory VMs")

        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 0, text)

        # Verify destroy order: 9301 destroyed before 9100.
        destroyed = [op[2] for op in self.lab.qm_ops("destroy")]
        self.assertEqual(destroyed, ["9301", "9100"])

        state = self.lab.state()
        self.assertNotIn("9301", state["vms"])
        self.assertNotIn("9100", state["vms"])
        self.assertIn("9302", state["vms"], "foreign VM in range must remain untouched")
        self.assertEqual(state["vms"]["9302"]["status"], "running")
        self.assertEqual(state["pools"], {})
        self.assertEqual(state["roles"], {})
        self.assertNotIn("pal-ctl-lab@pve", state["users"])
        self.assertEqual(state["acls"], [])
        self.assertEqual(state["services"]["pal-controller@lab.service"], {"enabled": False, "active": False})

        self.assertFalse(os.path.exists(os.path.join(self.lab.sim.sbin_dir, "pal-ctl-net-lab")))
        self.assertFalse(os.path.exists(os.path.join(self.lab.sim.systemd_dir, "pal-controller@.service")))
        self.assertFalse(os.path.exists(os.path.join(self.lab.sim.controller_etc_dir, "lab")))
        self.assertFalse(os.path.exists(os.path.join(self.lab.sim.controller_opt_dir, "rel-1")))

    def test_purge_also_removes_code_left_in_the_legacy_folder(self):
        # Releases up to 0.1.14 put the controller code below /opt/proxmox-agent-lab/controller.
        legacy = os.path.join(self.lab.sim.legacy_controller_opt_dirs[0], "rel-0")
        os.makedirs(os.path.join(legacy, "pal", "controller"))
        path = os.path.join(self.lab.dir, "state", "lab", "manifest.json")
        with open(path) as fh:
            manifest = json.load(fh)
        record = [c for c in manifest["node_changes"] if c.get("kind") == "computers"][0]
        record["release_dirs"] = list(record.get("release_dirs", [])) + [legacy]
        with open(path, "w") as fh:
            json.dump(manifest, fh)
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 0, text)
        self.assertFalse(os.path.exists(legacy), "legacy controller code removed")

    def test_purge_leaves_edited_helper_script_untouched_and_exits_10(self):
        helper = os.path.join(self.lab.sim.sbin_dir, "pal-ctl-net-lab")
        with open(helper, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("# edited by administrator\n")
        disables_before = [o for o in self.lab.sim.ops() if o["argv"][:2] == ["systemctl", "disable"]]
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 10, text)
        self.assertIn("lasciato al suo posto e non eseguito", text)
        self.assertTrue(os.path.isfile(helper))
        disables_after = [o for o in self.lab.sim.ops() if o["argv"][:2] == ["systemctl", "disable"]]
        self.assertEqual(disables_after, disables_before, "edited helper must never be executed via systemctl disable")

    def test_purge_leaves_edited_unit_file_untouched_and_exits_10(self):
        unit = os.path.join(self.lab.sim.systemd_dir, "pal-controller@.service")
        with open(unit, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("# edited by administrator\n")
        disables_before = [o for o in self.lab.sim.ops() if o["argv"][:2] == ["systemctl", "disable"]]
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 10, text)
        self.assertIn("lasciato al suo posto", text)
        self.assertTrue(os.path.isfile(unit))
        disables_after = [o for o in self.lab.sim.ops() if o["argv"][:2] == ["systemctl", "disable"]]
        self.assertEqual(disables_after, disables_before, "edited unit file must never be executed via systemctl disable")

    def test_purge_leaves_non_empty_pool_when_foreign_vm_is_in_pool(self):
        self.lab.edit(lambda s: s["vms"].update({
            "9305": {
                "config": {"name": "manual-vm-in-pool", "tags": "manual", "description": "not a pal computer"},
                "status": "running", "type": "qemu", "template": 0, "pool": "pal-lab",
            }
        }))
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 10, text)
        self.assertIn("non è vuoto", text)
        state = self.lab.state()
        self.assertIn("9305", state["vms"])
        self.assertIn("pal-lab", state["pools"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
