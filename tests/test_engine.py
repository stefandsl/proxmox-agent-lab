"""Engine tests against the simulated Proxmox node. Evidence level: PASS (fixture)."""

import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from pal import cli, integrity, state as owned  # noqa: E402
from pal.sim import SimCrash, SimRunner  # noqa: E402
from pal.state import State  # noqa: E402

TMP_ROOT = os.path.join(REPO, "tmp")
IMAGE_URL = "https://images.example.invalid/sim-cloud.qcow2"
ARCHIVE_URL = "https://codeload.example.invalid/screenbox/tar.gz/simcommit"

INVENTORY = """
[deployment]
name = "lab"
[target]
node = "{node}"
cluster = ""
management_bridge = "vmbr0"
[network]
bridge = "{bridge}"
cidr = "10.77.0.0/24"
gateway = "10.77.0.1"
[storage]
vm_disks = "local-lvm"
snippets = "local"
image_cache = "{cache}"
[vm.app]
vmid = 9100
name = "pal-app"
ip = "10.77.0.10"
cores = 4
memory_mb = 8192
disk_gb = 64
[access]
operator_ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOperatorKeyOperatorKeyOperatorKeyOperatorKey stefan@pc"
[desktops]
max = 3
[image]
url = "{image_url}"
sha512 = "{sha512}"
{extra}
"""

DIAG_VM = """
[[extra_vm]]
role = "diagnostic"
vmid = 9190
name = "pal-diag"
ip = "10.77.0.90"
"""

FULL_DESKTOP = """
[[full_desktop]]
name = "pal-win-1"
vmid = 9200
template_vmid = 9001
os = "windows"
ip = "10.77.0.50"
"""


class Lab:
    """One simulated node with its inventory, lockfile and payload."""

    def __init__(self, extra="", node="pve-lab-01", bridge="vmbr1"):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="sim-", dir=TMP_ROOT)
        self.sim = SimRunner(self.dir)
        image = os.path.join(self.dir, "src-image.qcow2")
        with open(image, "wb") as fh:
            fh.write(b"SIMULATED CLOUD IMAGE " * 64)
        src = os.path.join(self.dir, "upstream")
        os.makedirs(os.path.join(src, "screenbox-sim"))
        with open(os.path.join(src, "screenbox-sim", "docker-compose.yml"), "w") as fh:
            fh.write("services: {}\n")
        archive = os.path.join(self.dir, "src-screenbox.tar.gz")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(os.path.join(src, "screenbox-sim"), arcname="screenbox-sim")
        self.lock = os.path.join(self.dir, "lock.json")
        with open(self.lock, "w") as fh:
            json.dump({"screenbox": {"commit": "simcommit0000", "archive_url": ARCHIVE_URL, "tree_sha256": integrity.tree_sha256(archive)[0]},
                       "cloud_image": {"url": IMAGE_URL, "sha512": integrity.file_digest(image, "sha512")}}, fh)
        self.payload = os.path.join(self.dir, "payload.tar.gz")
        with tarfile.open(self.payload, "w:gz") as tar:
            tar.add(self.lock, arcname="lock/upstream.lock.json")
        self.inventory = os.path.join(self.dir, "inventory.toml")
        with open(self.inventory, "w") as fh:
            fh.write(INVENTORY.format(node=node, bridge=bridge, cache=os.path.join(self.dir, "cache").replace("\\", "/"),
                                      image_url=IMAGE_URL, sha512=integrity.file_digest(image, "sha512"), extra=extra))
        self.edit(lambda s: s.update(live_downloads=False) or s["downloads"].update({IMAGE_URL: image, ARCHIVE_URL: archive}))

    def edit(self, fn):
        state = self.sim._load()
        fn(state)
        self.sim._save(state)

    def state(self):
        return self.sim._load()

    def run(self, *args, release="rel-1", extra_global=(), ui=None):
        out, err = io.StringIO(), io.StringIO()
        argv = ["--simulate", self.dir, "--inventory", self.inventory, "--lock", self.lock, "--payload", self.payload,
                "--release", release, *extra_global, *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv, ui=ui)
        return code, out.getvalue() + err.getvalue()

    def plan_id(self, release="rel-1"):
        code, text = self.run("plan", release=release)
        assert code == 0, text
        return text.split("id piano: ")[1].split("]")[0]

    def install(self, release="rel-1"):
        return self.run("install", "--plan-id", self.plan_id(release), "--yes", release=release)

    def rollback(self, mode, *flags):
        """Preview, then apply exactly that preview. Returns (exit code, output of the apply step)."""
        code, text = self.run("rollback", "--mode", mode)
        assert code == 0 and "Id anteprima: " in text, text
        preview = text.split("Id anteprima: ")[1].split()[0]
        return self.run("rollback", "--mode", mode, "--apply", "--preview-id", preview, *flags)

    def qm_ops(self, verb=None):
        ops = [o["argv"] for o in self.sim.ops() if o["argv"][0] == "qm"]
        return [o for o in ops if verb is None or o[1] == verb]

    def pve_writes(self):
        return [o["argv"] for o in self.sim.ops() if o["mutating"]]

    def manifest(self):
        with open(os.path.join(self.dir, "state", "lab", "manifest.json")) as fh:
            return json.load(fh)

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class Base(unittest.TestCase):
    extra = ""

    def setUp(self):
        self.lab = Lab(extra=self.extra)
        self.addCleanup(self.lab.close)


class PlanIsReadOnly(Base):
    def test_plan_changes_nothing(self):
        code, text = self.lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertIn("SIMULAZIONE", text)
        self.assertIn("[CREA   ] VM 9100", text)
        self.assertIn("Questo comando non ha modificato nulla", text)
        self.assertEqual(self.lab.pve_writes(), [])
        self.assertFalse(os.path.exists(os.path.join(self.lab.dir, "state")))
        self.assertFalse(os.path.exists(os.path.join(self.lab.dir, "storage")))

    def test_plan_id_is_stable_and_bound_to_inventory(self):
        first = self.lab.plan_id()
        self.assertEqual(first, self.lab.plan_id())
        with open(self.lab.inventory) as fh:
            text = fh.read()
        with open(self.lab.inventory, "w") as fh:
            fh.write(text.replace("memory_mb = 8192", "memory_mb = 12288"))
        self.assertNotEqual(first, self.lab.plan_id())


class HostProtection(Base):
    """Every case must stop before any Proxmox write, for plan and for install."""

    def blocked(self, code_name, expected_exit=5):
        for command in (("plan",), ("install", "--plan-id", "0000000000000000", "--yes")):
            code, text = self.lab.run(*command)
            self.assertEqual(code, expected_exit, text)
            self.assertIn(code_name, text)
        self.assertEqual(self.lab.pve_writes(), [])
        self.assertFalse(os.path.exists(os.path.join(self.lab.dir, "storage")), "no snippet may be written")

    def test_wrong_node(self):
        self.lab.edit(lambda s: s.update(node="pve-prod-07"))
        self.blocked("E_NODE_MISMATCH")

    def test_wrong_cluster(self):
        self.lab.edit(lambda s: s.update(cluster="production"))
        self.blocked("E_CLUSTER_MISMATCH")

    def test_exhausted_storage(self):
        self.lab.edit(lambda s: s["storages"][1].update(avail=20 * 1024 ** 3))
        self.blocked("E_STORAGE_SPACE")

    def test_occupied_vmid_unmanaged(self):
        self.lab.edit(lambda s: s["vms"].update({"9100": {"config": {"name": "prod-db"}, "status": "running", "type": "qemu"}}))
        self.blocked("E_VMID_OCCUPIED")
        self.assertEqual(self.lab.state()["vms"]["9100"]["config"]["name"], "prod-db")

    def test_vmid_used_by_lxc(self):
        self.lab.edit(lambda s: s["vms"].update({"9100": {"config": {"name": "ct"}, "status": "running", "type": "lxc"}}))
        self.blocked("E_VMID_OCCUPIED")

    def test_bridge_carries_default_route(self):
        self.lab.edit(lambda s: s["networks"][1].update(gateway="10.77.0.254"))
        self.blocked("E_BRIDGE_PRODUCTION_ROUTE")

    def test_bridge_missing(self):
        self.lab.edit(lambda s: s["networks"].pop(1))
        self.blocked("E_BRIDGE_MISSING")

    def test_snippets_not_enabled(self):
        self.lab.edit(lambda s: s["storages"][0].update(content="iso,vztmpl,backup"))
        self.blocked("E_STORAGE_SNIPPETS")

    def test_not_enough_memory(self):
        self.lab.edit(lambda s: s["memory"].update(free=6 * 1024 ** 3))
        self.blocked("E_MEMORY")

    def test_ip_already_in_use(self):
        self.lab.edit(lambda s: s["pingable"].append("10.77.0.10"))
        self.blocked("E_IP_IN_USE")

    def test_unsupported_pve_has_its_own_exit_code(self):
        self.lab.edit(lambda s: s.update(version="pve-manager/7.4-17/513c62be (running kernel: 5.15.108-1-pve)"))
        self.blocked("non è supportato", expected_exit=4)

    def test_not_root_has_its_own_exit_code(self):
        self.lab.edit(lambda s: s.update(is_root=False))
        self.blocked("root", expected_exit=3)

    def test_management_bridge_as_lab_bridge_is_bad_input(self):
        lab = Lab(bridge="vmbr0")
        self.addCleanup(lab.close)
        code, text = lab.run("plan")
        self.assertEqual(code, 2, text)
        self.assertIn("management_bridge", text)
        self.assertEqual(lab.pve_writes(), [])


class InstallAndRecovery(Base):
    def test_happy_path_then_second_install_changes_nothing(self):
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("INSTALLAZIONE COMPLETATA", text)
        # Two SSH hops: the console's plain HTTP never crosses the lab network (review round 2, finding 2).
        self.assertIn("ssh -o ExitOnForwardFailure=yes -L 18080:127.0.0.1:18080 root@192.168.1.10 'ssh -N", text)
        self.assertIn("-o StrictHostKeyChecking=yes -o HostKeyAlgorithms=ssh-ed25519", text)
        self.assertIn("-L 127.0.0.1:18080:10.77.0.10:8080 pal@10.77.0.10'", text)
        self.assertNotIn("ssh -N -L 18080:10.77.0.10:8080", text)
        self.assertIn("I desktop NON sono VM Proxmox", text)
        vm = self.lab.state()["vms"]["9100"]
        self.assertEqual(vm["status"], "running")
        self.assertEqual(vm["config"]["tags"], "pal;pal-lab")
        self.assertEqual(vm["config"]["net0"], "virtio,bridge=vmbr1")
        self.assertIn("pal-deployment-id: " + self.lab.manifest()["deployment_id"], vm["config"]["description"])
        self.assertEqual(vm["config"]["ipconfig0"], "ip=10.77.0.10/24,gw=10.77.0.1")
        self.assertIn("size=64G", vm["config"]["scsi0"])
        self.assertEqual(self.lab.manifest()["vms"]["9100"]["smbios_uuid"], vm["config"]["smbios1"].split("=")[1])
        guest = self.lab.state()["guests"]["10.77.0.10"]
        secrets_before = guest["secrets_id"]
        self.assertEqual(guest["desktops"], ["desk-1"])
        creates_before = len(self.lab.qm_ops("create"))
        writes_before = len(self.lab.pve_writes())

        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("[RIUSA  ] VM 9100", text)
        self.assertIn("[RIUSATA] VM 9100 pal-app", text)
        self.assertIn("credenziali conservate", text)
        self.assertEqual(len(self.lab.qm_ops("create")), creates_before, "second install must not create a VM")
        self.assertEqual(len(self.lab.pve_writes()), writes_before, "second healthy install must not write to Proxmox")
        self.assertEqual(self.lab.state()["guests"]["10.77.0.10"]["secrets_id"], secrets_before)
        self.assertEqual(len(self.lab.state()["vms"]), 1)

    SNIPPET = ("storage", "local", "snippets", "pal-lab-9100-user.yaml")

    def test_a_snippet_edited_by_an_administrator_is_not_overwritten_by_a_rerun(self):
        self.assertEqual(self.lab.install()[0], 0)
        path = self.lab.manifest()["files"][0]["path"]
        self.assertEqual(os.path.normpath(path), os.path.join(self.lab.dir, *self.SNIPPET))
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("# edited by an administrator\n")
        with open(path, encoding="utf-8", newline="") as fh:
            edited = fh.read()
        code, text = self.lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("non viene sovrascritto", text)
        with open(path, encoding="utf-8", newline="") as fh:
            self.assertEqual(fh.read(), edited, "the edit is still there")

    def test_a_foreign_file_under_the_snippet_name_is_never_overwritten(self):
        path = os.path.join(self.lab.dir, *self.SNIPPET)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("#cloud-config\n# file of another administrator\n")
        code, text = self.lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("non viene sovrascritto", text)
        with open(path, encoding="utf-8", newline="") as fh:
            self.assertEqual(fh.read(), "#cloud-config\n# file of another administrator\n")
        self.assertEqual(self.lab.qm_ops("start"), [], "the VM was never started with a file that is not ours")

    def test_an_unchanged_snippet_is_kept_and_a_new_text_replaces_only_our_own(self):
        self.assertEqual(self.lab.install()[0], 0)
        first = self.lab.manifest()["files"][0]
        self.assertEqual(self.lab.install()[0], 0, "a rerun with the same text changes nothing")
        self.assertEqual(self.lab.manifest()["files"][0]["sha256"], first["sha256"])
        # A new inventory value changes the text. The old text is ours, so it is replaced.
        with open(self.lab.inventory, encoding="utf-8") as fh:
            inv = fh.read()
        with open(self.lab.inventory, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(inv.replace("OperatorKeyOperatorKeyOperatorKeyOperatorKey stefan@pc", "OperatorKeyOperatorKeyOperatorKeyOperatorKey other@pc"))
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        second = self.lab.manifest()["files"][0]
        self.assertNotEqual(second["sha256"], first["sha256"])
        self.assertEqual(second["earlier_sha256"], [first["sha256"]])
        with open(second["path"], "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), second["sha256"])

    def test_changed_plan_is_refused(self):
        stale = self.lab.plan_id()
        self.lab.edit(lambda s: s["vms"].update({"555": {"config": {"name": "other"}, "status": "running", "type": "qemu"}}))
        with open(self.lab.inventory) as fh:
            text = fh.read()
        with open(self.lab.inventory, "w") as fh:
            fh.write(text.replace("cores = 4", "cores = 2"))
        code, text = self.lab.run("install", "--plan-id", stale, "--yes")
        self.assertEqual(code, 5, text)
        self.assertIn("Il piano è cambiato", text)
        self.assertEqual(self.lab.pve_writes(), [])

    def test_noninteractive_install_needs_a_plan_id(self):
        code, text = self.lab.run("install", "--yes")
        self.assertEqual(code, 2, text)
        self.assertEqual(self.lab.pve_writes(), [])

    def test_failure_after_vm_exists_then_rerun(self):
        self.lab.edit(lambda s: s["faults"].append({"match": "qm start 9100", "times": 1, "rc": 255, "err": "start failed: KVM error"}))
        code, text = self.lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("provisioning fallito", text)
        self.assertIn("9100", self.lab.state()["vms"])
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("[RIPARATA] VM 9100 pal-app", text)
        self.assertEqual(len(self.lab.qm_ops("create")), 1)

    def test_crash_between_creation_and_journal_write(self):
        self.lab.edit(lambda s: s["faults"].append({"match": "qm create 9100", "times": 1, "after": True, "crash": True}))
        plan = self.lab.plan_id()
        with self.assertRaises(SimCrash):
            self.lab.run("install", "--plan-id", plan, "--yes")
        self.assertIn("9100", self.lab.state()["vms"], "the VM exists")
        self.assertNotIn("9100", self.lab.manifest()["vms"], "but the manifest never recorded it")
        pending = State(os.path.join(self.lab.dir, "state"), "lab").open_intents()
        self.assertIn(("vm_create", "9100"), pending)
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("viene adottata", text)
        self.assertEqual(len(self.lab.qm_ops("create")), 1, "the orphan is adopted, not duplicated")
        self.assertEqual(State(os.path.join(self.lab.dir, "state"), "lab").open_intents(), {})

    def test_failure_during_guest_setup_then_rerun(self):
        self.lab.edit(lambda s: s["faults"].append({"match": "guest/setup.sh", "times": 1, "rc": 1, "err": "apt: temporary failure resolving deb.debian.org"}))
        code, text = self.lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("temporary failure", text)
        self.assertIn("Log completo", text)
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.lab.qm_ops("create")), 1)

    def test_services_never_ready_has_its_own_exit_code(self):
        self.lab.edit(lambda s: s["faults"].append({"match": "health.sh backend", "times": 9999, "rc": 1, "err": "PAL_HEALTH backend fail"}))
        code, text = self.lab.install()
        self.assertEqual(code, 7, text)
        self.assertIn("Backend", text)

    def test_slow_boot_is_retried(self):
        self.lab.edit(lambda s: s.update(boot_delay=4))
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)

    def test_drift_stopped_vm_is_repaired(self):
        self.assertEqual(self.lab.install()[0], 0)
        self.lab.sim.run(["qm", "stop", "9100"])
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("[RIPARA ] VM 9100", text)
        self.assertIn("[RIPARATA] VM 9100 pal-app: avvio", text)

    def test_drift_missing_vm_is_recreated_and_reported(self):
        self.assertEqual(self.lab.install()[0], 0)
        self.lab.sim.run(["qm", "stop", "9100"])
        self.lab.sim.run(["qm", "destroy", "9100"])
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("[CREATA] VM 9100 pal-app", text)

    def test_other_host_on_the_ip_is_rejected(self):
        self.lab.edit(lambda s: s["faults"].append({"match": "qm start 9100", "times": 1, "rc": 255, "err": "x"}))
        self.assertEqual(self.lab.install()[0], 6)
        self.assertEqual(self.lab.install()[0], 0)

        def tamper(state):
            state["guests"]["10.77.0.10"]["identity"] = "deployment=lab\ndeployment_id=someone-else\nvmid=9100"
        self.lab.edit(tamper)
        uploads_before = len([o for o in self.lab.sim.ops() if o["argv"][0] == "scp"])
        code, text = self.lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("non è la VM 9100 di questa installazione", text)
        self.assertEqual(len([o for o in self.lab.sim.ops() if o["argv"][0] == "scp"]), uploads_before, "nothing is transferred")

    def test_guest_reboot_brings_services_back(self):
        self.assertEqual(self.lab.install()[0], 0)
        self.lab.sim.run(["qm", "stop", "9100"])
        self.lab.sim.run(["qm", "start", "9100"])
        code, text = self.lab.run("status")
        self.assertEqual(code, 0, text)
        self.assertIn("tutto in funzione", text)

    def test_status_reports_problems_with_exit_7(self):
        self.assertEqual(self.lab.install()[0], 0)
        self.lab.sim.run(["qm", "stop", "9100"])
        code, text = self.lab.run("status")
        self.assertEqual(code, 7, text)

    def test_acceptance_command_reports_and_sets_the_exit_code(self):
        self.assertEqual(self.lab.install()[0], 0)
        code, text = self.lab.run("acceptance")
        self.assertEqual(code, 0, text)
        self.assertIn("PAL_ACCEPT_RESULT pass=9 fail=0", text)
        self.lab.edit(lambda s: s["guests"]["10.77.0.10"].update(acceptance_fail="isolation.network"))
        code, text = self.lab.run("acceptance")
        self.assertEqual(code, 7, text)
        self.assertIn("PAL_ACCEPT isolation.network FAIL", text)

    def test_diagnose_and_credentials(self):
        self.assertEqual(self.lab.install()[0], 0)
        code, text = self.lab.run("diagnose")
        self.assertEqual(code, 0, text)
        self.assertIn("Rapporto salvato", text)
        code, text = self.lab.run("credentials")
        self.assertEqual(code, 0, text)
        self.assertIn("primo_accesso", text)


class OwnedFiles(unittest.TestCase):
    """Files in folders that administrators use too: created only on a free name, replaced and removed
    only when the content is content that this installation wrote."""

    def setUp(self):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="owned-", dir=TMP_ROOT)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "file.txt")

    def read(self, path=None):
        with open(path or self.path, encoding="utf-8", newline="") as fh:
            return fh.read()

    @staticmethod
    def sha(text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_create_keep_replace_and_refuse(self):
        self.assertEqual(owned.write_owned(self.path, "one\n"), "created")
        self.assertEqual(owned.write_owned(self.path, "one\n"), "unchanged")
        self.assertEqual(owned.write_owned(self.path, "two\n"), "foreign", "no digest given: the old content is not ours")
        self.assertEqual(owned.write_owned(self.path, "two\n", accepted=[self.sha("zero\n"), None, ""]), "foreign")
        self.assertEqual(self.read(), "one\n")
        self.assertEqual(owned.write_owned(self.path, "two\n", accepted=[self.sha("one\n")]), "replaced")
        self.assertEqual(self.read(), "two\n")
        self.assertEqual(os.listdir(self.dir), ["file.txt"], "no temporary file is left")

    def test_remove_only_our_own_content(self):
        owned.write_owned(self.path, "one\n")
        self.assertEqual(owned.unlink_owned(self.path, [self.sha("other\n"), None, ""]), "changed")
        self.assertEqual(owned.unlink_owned(self.path, []), "changed", "no recorded digest: hands off")
        self.assertTrue(os.path.isfile(self.path))
        self.assertEqual(owned.owned_state(self.path, [self.sha("one\n")]), "same")
        self.assertEqual(owned.owned_state(self.path, [self.sha("other\n")]), "changed")
        self.assertEqual(owned.unlink_owned(self.path, [self.sha("one\n")]), "removed")
        self.assertEqual(owned.unlink_owned(self.path, [self.sha("one\n")]), "absent")
        self.assertEqual(owned.owned_state(self.path, [self.sha("one\n")]), "absent")

    def test_a_folder_under_the_name_is_left_alone(self):
        os.mkdir(self.path)
        self.assertEqual(owned.write_owned(self.path, "one\n", accepted=[self.sha("one\n")]), "foreign")
        self.assertEqual(owned.unlink_owned(self.path, [self.sha("one\n")]), "changed")
        self.assertTrue(os.path.isdir(self.path))

    def test_a_symbolic_link_is_never_followed(self):
        if not getattr(os, "O_NOFOLLOW", 0):
            self.skipTest("this platform cannot refuse a symbolic link at open time (no O_NOFOLLOW)")
        target = os.path.join(self.dir, "target.txt")
        with open(target, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("one\n")
        os.symlink(target, self.path)
        ours = [self.sha("one\n")]
        self.assertEqual(owned.write_owned(self.path, "two\n", accepted=ours), "foreign")
        self.assertEqual(owned.write_owned(self.path, "one\n", accepted=ours), "foreign", "same content behind a link is still not ours")
        self.assertEqual(owned.owned_state(self.path, ours), "changed")
        self.assertEqual(owned.unlink_owned(self.path, ours), "changed")
        self.assertEqual(self.read(target), "one\n")
        self.assertTrue(os.path.islink(self.path))


class Integrity(Base):
    def test_corrupt_image_stops_before_any_vm(self):
        self.lab.edit(lambda s: s["faults"].append({"match": IMAGE_URL, "times": 1, "after": True, "corrupt": True}))
        code, text = self.lab.install()
        self.assertEqual(code, 8, text)
        self.assertIn("non corrisponde al digest", text)
        self.assertEqual(self.lab.pve_writes(), [])
        self.assertEqual(os.listdir(os.path.join(self.lab.dir, "cache")), [], "the bad file is deleted")
        self.assertEqual(self.lab.install()[0], 0)

    def test_corrupt_upstream_source_is_rejected(self):
        self.lab.edit(lambda s: s["faults"].append({"match": ARCHIVE_URL, "times": 1, "after": True, "corrupt": True}))
        code, text = self.lab.install()
        self.assertEqual(code, 8, text)
        self.assertEqual(self.lab.pve_writes(), [])

    def test_file_altered_in_transit_is_rejected(self):
        self.lab.edit(lambda s: s["faults"].append({"match": "pal-upload/payload.tar.gz", "times": 1, "after": True, "corrupt": True}))
        code, text = self.lab.install()
        self.assertEqual(code, 8, text)
        self.assertIn("arrivato alterato", text)
        self.assertEqual(self.lab.state()["guests"]["10.77.0.10"]["setup_runs"], 0, "setup never ran")


class Concurrency(Base):
    def test_second_installer_is_refused_while_first_holds_the_lock(self):
        plan = self.lab.plan_id()
        state = State(os.path.join(self.lab.dir, "state"), "lab")
        with state.lock():
            code, text = self.lab.run("install", "--plan-id", plan, "--yes")
        self.assertEqual(code, 9, text)
        self.assertEqual(self.lab.pve_writes(), [])

    def test_parallel_installs_create_exactly_one_vm(self):
        plan = self.lab.plan_id()
        codes = []

        def worker():
            codes.append(self.lab.run("install", "--plan-id", plan, "--yes")[0])
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.lab.qm_ops("create")), 1, codes)
        self.assertIn(0, codes)
        self.assertEqual(len(self.lab.state()["vms"]), 1)

    def test_vmid_taken_after_the_plan_is_detected(self):
        plan = self.lab.plan_id()
        # Another admin takes the VMID between the plan and the creation.
        self.lab.edit(lambda s: s["faults"].append({"match": "ssh-keygen", "times": 1, "after": True}))
        original = SimRunner._cmd_ssh_keygen

        def take_vmid(sim, state, args, fault):
            result = original(sim, state, args, fault)
            fresh = sim._load()
            fresh["vms"]["9100"] = {"config": {"name": "sneaky"}, "status": "running", "type": "qemu"}
            sim._save(fresh)
            return result
        SimRunner._cmd_ssh_keygen = take_vmid
        try:
            code, text = self.lab.run("install", "--plan-id", plan, "--yes")
        finally:
            SimRunner._cmd_ssh_keygen = original
        self.assertEqual(code, 5, text)
        self.assertEqual(self.lab.pve_writes(), [])
        self.assertEqual(self.lab.state()["vms"]["9100"]["config"]["name"], "sneaky")


class Rollback(Base):
    extra = DIAG_VM

    def setUp(self):
        super().setUp()
        self.lab.edit(lambda s: s["vms"].update({"100": {"config": {"name": "foreign-fixture", "tags": "prod"}, "status": "running", "type": "qemu"}}))
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)

    def test_preview_lists_exact_objects_and_changes_nothing(self):
        writes = len(self.lab.pve_writes())
        code, text = self.lab.run("rollback", "--mode", "disposable")
        self.assertEqual(code, 0, text)
        self.assertIn("9190 'pal-diag'", text)
        self.assertNotIn("9100 'pal-app'", text)
        self.assertIn("nessun dato utente", text)
        self.assertIn("solo l'anteprima", text)
        self.assertEqual(len(self.lab.pve_writes()), writes)

    def test_disposable_rollback_removes_only_disposable_and_keeps_foreign(self):
        code, text = self.lab.rollback("disposable")
        self.assertEqual(code, 0, text)
        vms = self.lab.state()["vms"]
        self.assertNotIn("9190", vms)
        self.assertIn("9100", vms)
        self.assertEqual(vms["100"]["config"]["name"], "foreign-fixture")
        self.assertEqual(vms["100"]["status"], "running")
        self.assertNotIn("9190", self.lab.manifest()["vms"])
        self.assertFalse(any("9190" in f["path"] for f in self.lab.manifest()["files"]))

    def test_undo_last_refuses_to_erase_user_data_without_the_flag(self):
        code, text = self.lab.rollback("last")
        self.assertEqual(code, 5, text)
        self.assertIn("cancellerebbe dati utente", text)
        self.assertIn("9100", self.lab.state()["vms"])
        self.assertIn("9190", self.lab.state()["vms"])

    def test_purge_needs_confirmation_and_keeps_evidence(self):
        code, text = self.lab.rollback("purge", "--erase-user-data")
        self.assertEqual(code, 2, text)
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 0, text)
        self.assertEqual(sorted(self.lab.state()["vms"]), ["100"], "only the foreign fixture remains")
        kept = [d for d in os.listdir(os.path.join(self.lab.dir, "state")) if d.startswith("lab.removed-")]
        self.assertEqual(len(kept), 1)
        self.assertTrue(os.path.isfile(os.path.join(self.lab.dir, "state", kept[0], "journal.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(self.lab.dir, "state", kept[0], "keys")))

    def test_vm_that_lost_our_identity_is_left_alone(self):
        self.lab.edit(lambda s: s["vms"]["9190"]["config"].update(tags="reassigned", description="now used by someone else"))
        code, text = self.lab.rollback("disposable")
        self.assertEqual(code, 10, text)
        self.assertIn("lasciata intatta", text)
        self.assertIn("9190", self.lab.state()["vms"])
        self.assertTrue(os.path.isfile(os.path.join(self.lab.dir, "state", "lab", "journal.jsonl")), "evidence is kept")

    def test_apply_needs_the_preview_and_refuses_a_changed_list(self):
        code, text = self.lab.run("rollback", "--mode", "disposable", "--apply")
        self.assertEqual(code, 2, text)
        self.assertIn("--apply richiede --preview-id", text)
        code, text = self.lab.run("rollback", "--mode", "disposable")
        preview = text.split("Id anteprima: ")[1].split()[0]
        code, text = self.lab.run("rollback", "--mode", "purge", "--apply", "--preview-id", preview, "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 5, text)
        self.assertIn("L'elenco è cambiato", text)
        self.assertIn("9100", self.lab.state()["vms"])
        self.assertIn("9190", self.lab.state()["vms"])

    def test_snippet_stays_with_a_vm_that_was_not_removed(self):
        self.lab.edit(lambda s: s["vms"]["9190"]["config"].update(tags="reassigned", description="now used by someone else"))
        snippet = [f["path"] for f in self.lab.manifest()["files"] if f["vmid"] == 9190][0]
        code, text = self.lab.rollback("disposable")
        self.assertEqual(code, 10, text)
        self.assertTrue(os.path.isfile(snippet), "the cloud-init snippet of a VM that stays is not deleted")
        self.assertTrue(any(f["path"] == snippet for f in self.lab.manifest()["files"]))

    def test_a_snippet_from_an_earlier_run_of_this_installation_is_removed(self):
        path = [f["path"] for f in self.lab.manifest()["files"] if f["vmid"] == 9190][0]
        with open(path, encoding="utf-8", newline="") as fh:
            current = fh.read()
        # A crash can leave the older text on disk while the record already names the new one.
        older = current + "# text of an earlier run\n"
        manifest_path = os.path.join(self.lab.dir, "state", "lab", "manifest.json")
        manifest = self.lab.manifest()
        for item in manifest["files"]:
            if item["path"] == path:
                item["earlier_sha256"] = [hashlib.sha256(older.encode("utf-8")).hexdigest()]
        with open(manifest_path, "w") as fh:
            json.dump(manifest, fh)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(older)
        code, text = self.lab.rollback("disposable")
        self.assertEqual(code, 0, text)
        self.assertFalse(os.path.exists(path))

    def test_a_snippet_changed_after_install_is_not_deleted(self):
        snippet = [f["path"] for f in self.lab.manifest()["files"] if f["vmid"] == 9190][0]
        with open(snippet, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("# edited by an administrator\n")
        code, text = self.lab.rollback("disposable")
        self.assertEqual(code, 10, text)
        self.assertIn("lasciato al suo posto", text)
        self.assertTrue(os.path.isfile(snippet))
        self.assertNotIn("9190", self.lab.state()["vms"], "the VM itself was removed")

    def test_destroy_never_asks_for_unreferenced_disks(self):
        self.assertEqual(self.lab.rollback("disposable")[0], 0)
        destroy = self.lab.qm_ops("destroy")
        self.assertEqual(len(destroy), 1)
        self.assertNotIn("--destroy-unreferenced-disks", destroy[0])

    def test_undo_last_returns_to_previous_release(self):
        code, text = self.lab.install(release="rel-2")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.lab.state()["guests"]["10.77.0.10"]["release"], "rel-2")
        code, text = self.lab.run("rollback", "--mode", "last")
        self.assertIn("da rel-2 a rel-1", text)
        code, text = self.lab.rollback("last")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.lab.state()["guests"]["10.77.0.10"]["release"], "rel-1")
        self.assertIn("9100", self.lab.state()["vms"])

    def test_a_lost_guest_certificate_is_reported_with_what_to_do(self):
        # Review round 2, finding 6: computers made before pin the old certificate.
        self.assertEqual(self.lab.install()[0], 0)
        self.lab.edit(lambda s: s["guests"]["10.77.0.10"].update(guest_tls_lost=True))
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("canale ospite", text)
        self.assertIn("solo dopo un Reset", text)

    def test_no_release_rollback_to_a_console_without_controller_tls(self):
        # Review round 2, finding 4: rel-1 stands for 0.1.5, whose console cannot reach the HTTPS controller.
        self.assertEqual(self.lab.install(release="rel-2")[0], 0)
        path = os.path.join(self.lab.dir, "state", "lab", "manifest.json")
        manifest = self.lab.manifest()
        manifest["controller_tls_releases"] = ["rel-2"]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)
        code, text = self.lab.rollback("last")
        self.assertEqual(code, 5, "a refused switch is not a successful rollback (review round 3, #7)")
        self.assertIn("Ritorno al rilascio rel-1 non disponibile", text)
        self.assertNotIn("da rel-2 a rel-1", text)
        self.assertEqual(self.lab.state()["guests"]["10.77.0.10"]["release"], "rel-2")


class ControllerTlsReleases(unittest.TestCase):
    def test_releases_from_0_1_6_speak_tls_without_a_record(self):
        # Review round 3, #6: 0.1.6 had pinned TLS but no record of it.
        from pal.ops import speaks_controller_tls
        self.assertTrue(speaks_controller_tls("0.1.6+ef2d577b5700"))
        self.assertTrue(speaks_controller_tls("0.1.7+295a4cdbf2f2"))
        self.assertTrue(speaks_controller_tls("0.2.0+bundle"))
        self.assertFalse(speaks_controller_tls("0.1.5+9f58a57dfa1b"))
        self.assertFalse(speaks_controller_tls("rel-1"))
        self.assertTrue(speaks_controller_tls("rel-1", ["rel-1"]))


class Profiles(unittest.TestCase):
    def test_full_desktop_clone_uses_the_lab_bridge(self):
        lab = Lab(extra=FULL_DESKTOP)
        self.addCleanup(lab.close)
        lab.edit(lambda s: s["vms"].update({"9001": {"config": {"name": "win11-tmpl", "net0": "e1000=AA:BB:CC:00:11:22,bridge=vmbr0", "memory": "8192"},
                                                     "status": "stopped", "type": "qemu", "template": 1}}))
        code, text = lab.install()
        self.assertEqual(code, 0, text)
        clone = lab.state()["vms"]["9200"]
        self.assertEqual(clone["config"]["net0"], "e1000=AA:BB:CC:00:11:22,bridge=vmbr1")
        self.assertEqual(clone["config"]["tags"], "pal;pal-lab")
        self.assertEqual(clone["status"], "running")

    def test_missing_windows_template_leaves_linux_install_usable(self):
        lab = Lab(extra=FULL_DESKTOP)
        self.addCleanup(lab.close)
        code, text = lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertIn("W_TEMPLATE_MISSING", text)
        self.assertIn("[SALTA  ] VM 9200", text)
        code, text = lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("[SALTATA] VM 9200 pal-win-1", text)
        self.assertNotIn("9200", lab.state()["vms"])
        self.assertEqual(lab.state()["guests"]["10.77.0.10"]["services_up"], True)
        code, text = lab.run("status")
        self.assertEqual(code, 0, text)


class ReviewRegressions(unittest.TestCase):
    """Defects found by the outside review. Each test failed before its fix."""

    def test_clone_of_a_cloud_init_template_leaves_the_template_bridge_before_boot(self):
        lab = Lab()
        self.addCleanup(lab.close)
        with open(lab.inventory) as fh:
            text = fh.read()
        head = text.split("[image]")[0]
        with open(lab.inventory, "w") as fh:
            fh.write(head + "[image]\ntemplate_vmid = 9000\n")
        lab.edit(lambda s: s["vms"].update({"9000": {"config": {"name": "debian-tmpl", "net0": "virtio=AA:BB:CC:00:00:01,bridge=vmbr0",
                                                               "scsi0": "local-lvm:base-9000-disk-0,size=3G"},
                                                     "status": "stopped", "type": "qemu", "template": 1}}))
        code, text = lab.install()
        self.assertEqual(code, 0, text)
        vm = lab.state()["vms"]["9100"]
        self.assertEqual(vm["config"]["net0"], "virtio=AA:BB:CC:00:00:01,bridge=vmbr1", "the clone is on the lab bridge, never on the template's")
        ops = [o for o in lab.qm_ops() if o[2] == "9100" or (o[1] == "clone" and o[3] == "9100")]
        verbs = [o[1] for o in ops]
        net_set = [i for i, o in enumerate(ops) if o[1] == "set" and "--net0" in o][0]
        self.assertLess(net_set, verbs.index("start"), "the bridge is changed before the VM starts")

    def test_every_network_card_of_a_clone_moves_to_the_lab_bridge(self):
        lab = Lab()
        self.addCleanup(lab.close)
        with open(lab.inventory) as fh:
            head = fh.read().split("[image]")[0]
        with open(lab.inventory, "w") as fh:
            fh.write(head + "[image]\ntemplate_vmid = 9000\n")
        lab.edit(lambda s: s["vms"].update({"9000": {"config": {"name": "tmpl", "net0": "virtio=AA:BB:CC:00:00:01,bridge=vmbr0",
                                                               "net1": "virtio=AA:BB:CC:00:00:02,bridge=vmbr0,firewall=1",
                                                               "scsi0": "local-lvm:base-9000-disk-0,size=3G"},
                                                     "status": "stopped", "type": "qemu", "template": 1}}))
        code, text = lab.install()
        self.assertEqual(code, 0, text)
        cfg = lab.state()["vms"]["9100"]["config"]
        self.assertEqual(cfg["net0"], "virtio=AA:BB:CC:00:00:01,bridge=vmbr1")
        self.assertEqual(cfg["net1"], "virtio=AA:BB:CC:00:00:02,bridge=vmbr1,firewall=1", "a second card does not stay on the management bridge")

    def test_rollback_preview_id_covers_what_the_operator_read(self):
        from pal import ops
        base = {"mode": "disposable", "notes": [], "objects": [{"kind": "vm", "vmid": 9190, "name": "pal-diag", "role": "diagnostic",
                                                                "owner": "owned", "why": "", "user_data": False, "reason": "x", "status": "running"}]}
        other = {"mode": "disposable", "notes": [], "objects": [dict(base["objects"][0], name="someone-elses-vm")]}
        stopped = {"mode": "disposable", "notes": [], "objects": [dict(base["objects"][0], status="stopped")]}
        self.assertNotEqual(ops.rollback_id(base), ops.rollback_id(other))
        self.assertNotEqual(ops.rollback_id(base), ops.rollback_id(stopped))
        self.assertEqual(ops.rollback_id(base), ops.rollback_id(dict(base)))

    def test_a_vm_on_the_wrong_bridge_is_never_started(self):
        lab = Lab()
        self.addCleanup(lab.close)
        self.assertEqual(lab.install()[0], 0)
        lab.sim.run(["qm", "stop", "9100"])
        lab.edit(lambda s: s["faults"].append({"match": "qm set 9100 --net0", "times": 5, "rc": 255, "err": "set failed"}))
        lab.edit(lambda s: s["vms"]["9100"]["config"].update(net0="virtio,bridge=vmbr0"))
        code, text = lab.install()
        self.assertEqual(code, 6, text)
        self.assertEqual(lab.state()["vms"]["9100"]["status"], "stopped")

    def test_reclaimable_cache_does_not_count_as_used_memory(self):
        lab = Lab()
        self.addCleanup(lab.close)
        gib = 1024 ** 3
        lab.edit(lambda s: s["memory"].update(free=2 * gib, used=20 * gib))
        code, text = lab.run("plan")
        self.assertEqual(code, 0, text)
        lab.edit(lambda s: s["memory"].update(available=3 * gib))
        code, text = lab.run("plan")
        self.assertEqual(code, 5, text)
        self.assertIn("E_MEMORY", text)

    def test_existing_bridge_with_a_physical_port_is_flagged(self):
        lab = Lab()
        self.addCleanup(lab.close)
        lab.edit(lambda s: s["networks"][1].update(bridge_ports="eno2"))
        code, text = lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertIn("W_BRIDGE_HAS_PORTS", text)

    def test_a_rehearsal_never_uses_the_real_inventory_path(self):
        lab = Lab()
        self.addCleanup(lab.close)
        parser = cli.build_parser()
        args = parser.parse_args(["--simulate", lab.dir, "plan"])
        self.assertEqual(args.inventory, cli.DEFAULT_INVENTORY)
        cli._runner(args)
        self.assertEqual(args.inventory, os.path.join(lab.dir, "inventory.toml"))


class LiveRunnerMatchesSimulator(unittest.TestCase):
    """Every member the engine reaches through a runner (`.r.<name>` or `runner.<name>`) must exist on the real runner
    too. The tests drive only the simulator, so a member added to it alone breaks every real install: release 0.1.11
    put node_path on Pve, and the first real node stopped at the image step with AttributeError."""

    def test_every_runner_member_used_by_the_engine_exists_on_the_live_runner(self):
        import re
        from pal.backend import LiveRunner
        pal_dir = os.path.join(REPO, "pal")
        used = set()
        for name in os.listdir(pal_dir):
            if name.endswith(".py") and name != "sim.py":
                with open(os.path.join(pal_dir, name), encoding="utf-8") as fh:
                    used |= set(re.findall(r"\b(?:\.r|runner)\.([a-z_][a-z0-9_]*)\b", fh.read()))
        self.assertIn("node_path", used)
        # Private members (cli._is_root reads runner._load()) are reached only after a `runner.simulated` check.
        missing = sorted(m for m in used if not m.startswith("_") and hasattr(SimRunner, m) and not hasattr(LiveRunner, m))
        self.assertEqual(missing, [], "members the simulator has and the real runner lacks")


class ForwardingWarning(unittest.TestCase):
    """W_NO_FORWARDING must follow what the kernel really forwards: the managed bridge turns on forwarding for the
    lab bridge and its uplink only, and the global ip_forward stays 0 (a false warning on the first real node)."""

    def setUp(self):
        self.lab = Lab()
        self.addCleanup(self.lab.close)

    def plan(self, **state):
        self.lab.edit(lambda s: s.update(state))
        code, text = self.lab.run("plan")
        self.assertEqual(code, 0, text)
        return text

    def test_global_switch_off_and_no_interface_forwarding_warns(self):
        self.assertIn("W_NO_FORWARDING", self.plan(ip_forward="0"))

    def test_forwarding_on_the_lab_bridge_and_its_uplink_does_not_warn(self):
        self.assertNotIn("W_NO_FORWARDING", self.plan(ip_forward="0", if_forwarding={"vmbr1": "1", "vmbr0": "1"}))

    def test_forwarding_on_the_lab_bridge_alone_still_warns(self):
        self.assertIn("W_NO_FORWARDING", self.plan(ip_forward="0", if_forwarding={"vmbr1": "1"}))


class RehearsalDownloads(unittest.TestCase):
    """A rehearsal on a real node fetches the real public files, inside the simulation folder only."""

    def setUp(self):
        os.makedirs(TMP_ROOT, exist_ok=True)
        self.dir = tempfile.mkdtemp(prefix="sim-", dir=TMP_ROOT)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.sim = SimRunner(self.dir)

    def curl(self, out):
        return ["curl", "--fail", "--silent", "--output", out, "https://example.invalid/image.qcow2"]

    def test_a_fresh_rehearsal_downloads_for_real_into_the_simulation_folder(self):
        from unittest import mock
        out = self.sim.node_path("/var/lib/proxmox-agent-lab/cache/image.qcow2")
        with mock.patch("pal.sim.subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as run:
            res = self.sim.run(self.curl(out))
        self.assertTrue(res.ok, res.err)
        self.assertEqual(run.call_args[0][0], self.curl(out))
        self.assertTrue(os.path.isdir(os.path.dirname(out)))

    def test_a_rehearsal_download_outside_the_simulation_folder_is_refused(self):
        from unittest import mock
        with mock.patch("pal.sim.subprocess.run") as run:
            res = self.sim.run(self.curl(os.path.join(TMP_ROOT, "outside.qcow2")))
        self.assertFalse(res.ok)
        self.assertIn("inside", res.err)
        run.assert_not_called()

    def test_the_test_fixture_never_reaches_the_network(self):
        from unittest import mock
        lab = Lab()
        self.addCleanup(lab.close)
        with mock.patch("pal.sim.subprocess.run") as run:
            res = lab.sim.run(self.curl(os.path.join(lab.dir, "x.qcow2")))
        self.assertEqual(res.rc, 22)
        run.assert_not_called()


class SimulationIsNeverSilent(unittest.TestCase):
    def test_environment_variable_alone_does_not_enable_simulation(self):
        lab = Lab()
        self.addCleanup(lab.close)
        out, err = io.StringIO(), io.StringIO()
        os.environ["PAL_SIMULATE"] = lab.dir
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["--inventory", lab.inventory, "plan"])
        finally:
            del os.environ["PAL_SIMULATE"]
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("in modo esplicito", err.getvalue())

    def test_live_mode_on_a_non_proxmox_host_stops_without_simulating(self):
        lab = Lab()
        self.addCleanup(lab.close)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--inventory", lab.inventory, "--state-root", os.path.join(lab.dir, "live-state"), "plan"])
        self.assertIn(code, (3, 4), err.getvalue())
        self.assertNotIn("SIMULAZIONE", out.getvalue())
        self.assertEqual(lab.sim.ops(), [])

    def test_simulated_state_cannot_be_reused_by_a_live_run(self):
        from pal.provision import Installer
        from pal.backend import Pve
        from pal import inventory
        from pal.errors import Blocked
        lab = Lab()
        self.addCleanup(lab.close)
        self.assertEqual(lab.install()[0], 0)

        class FakeLive(SimRunner):
            simulated = False
        inv = inventory.load(lab.inventory)
        state = State(os.path.join(lab.dir, "state"), "lab")
        installer = Installer(Pve(FakeLive(lab.dir)), inv, state, "rel-1", {}, lab.payload)
        with self.assertRaises(Blocked):
            installer.run({})


if __name__ == "__main__":
    unittest.main(verbosity=1)
