"""Guided mode and optional node changes, on the simulated node. Evidence level: PASS (fixture)."""

import json
import os
import subprocess
import sys
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tests"))

from pal import guided, inventory, nodeprep  # noqa: E402
from test_engine import Lab  # noqa: E402


class ScriptedUi:
    """Answers the dialog from a list and records every question."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []
        self.shown = []

    def _next(self, kind, question, default):
        self.asked.append((kind, question))
        if not self.answers:
            raise AssertionError("unexpected question: %s" % question)
        answer = self.answers.pop(0)
        if answer == "<cancel>":
            raise guided.Cancelled()
        return default if answer is None else answer

    def info(self, text):
        self.shown.append(text)

    def yesno(self, question, default=True):
        return self._next("yesno", question, default)

    def text(self, question, default=""):
        return str(self._next("text", question, default))

    def choice(self, question, options, default):
        return self._next("choice", question, default)


def stock_node(state):
    """A freshly installed node: one bridge, local storage without snippets."""
    state["networks"] = [n for n in state["networks"] if n["iface"] == "vmbr0"]
    state["pingable"] = []
    state["storages"][0]["content"] = "iso,vztmpl,backup"


class Guided(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.addCleanup(self.lab.close)
        os.unlink(self.lab.inventory)
        self.original_interfaces = self.read(self.lab.sim.interfaces_path)

    @staticmethod
    def read(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def guided(self, *answers):
        ui = ScriptedUi(*answers)
        code, text = self.lab.run("guided", ui=ui)
        return code, text, ui

    def test_stock_node_default_settings_end_to_end(self):
        self.lab.edit(stock_node)
        code, text, ui = self.guided(True, True, True)
        self.assertEqual(code, 0, text)
        self.assertEqual([k for k, _ in ui.asked], ["yesno", "yesno", "yesno"], "three confirmations, no other question")
        self.assertIn("Usare le impostazioni predefinite?", ui.asked[1][1])
        inv = inventory.load(self.lab.inventory)
        self.assertEqual((inv["network"]["bridge"], inv["network"]["managed"], inv["network"]["cidr"]), ("vmbr1", True, "10.77.0.0/24"))
        self.assertEqual((inv["vms"][0]["vmid"], inv["vms"][0]["ip"], inv["storage"]["enable_snippets"]), (100, "10.77.0.10", True))
        self.assertEqual(inv["network"]["dns"], ["1.1.1.1", "9.9.9.9"])
        self.assertIn("Modifiche al nodo", text)
        self.assertIn("CREA il bridge isolato vmbr1 (10.77.0.1/24", text)
        self.assertIn("ABILITA il contenuto 'snippets' sullo storage local", text)
        self.assertIn("INSTALLAZIONE COMPLETATA", text)
        state = self.lab.state()
        bridge = [n for n in state["networks"] if n["iface"] == "vmbr1"][0]
        self.assertEqual(bridge["cidr"], "10.77.0.1/24")
        self.assertEqual(state["storages"][0]["content"], "iso,vztmpl,backup,snippets")
        self.assertEqual(state["vms"]["100"]["config"]["net0"], "virtio,bridge=vmbr1")
        after = self.read(self.lab.sim.interfaces_path)
        self.assertTrue(after.startswith(self.original_interfaces.rstrip("\n")), "existing interfaces are untouched, a block is appended")
        self.assertIn("# BEGIN proxmox-agent-lab lab", after)
        self.assertIn("\tbridge-ports none", after)
        helper = self.read(os.path.join(self.lab.sim.sbin_dir, "pal-lab-net-lab"))
        self.assertIn('rule nat POSTROUTING -s "$NET" -o "$UP" -j MASQUERADE', helper)
        self.assertIn('rule filter INPUT -i "$BR" -m conntrack --ctstate NEW -j DROP', helper)
        self.assertIn("NET=10.77.0.0/24", helper)
        backups = [f for f in os.listdir(self.lab.dir) if f.startswith("network-interfaces.pal-backup-")]
        self.assertEqual(len(backups), 1)
        self.assertEqual(self.read(os.path.join(self.lab.dir, backups[0])), self.original_interfaces)

    def test_existing_isolated_bridge_is_reused_without_node_changes(self):
        code, text, ui = self.guided(True, True, True)
        self.assertEqual(code, 0, text)
        inv = inventory.load(self.lab.inventory)
        self.assertEqual((inv["network"]["bridge"], inv["network"]["managed"], inv["storage"]["enable_snippets"]), ("vmbr1", False, False))
        self.assertNotIn("Modifiche al nodo", text)
        self.assertEqual(self.read(self.lab.sim.interfaces_path), self.original_interfaces)
        self.assertFalse(os.path.exists(self.lab.sim.sbin_dir))

    def test_a_rehearsal_writes_the_image_cache_inside_the_simulation_folder(self):
        # The guided inventory keeps the default cache /var/lib/proxmox-agent-lab/cache. In simulation it must land
        # below the simulation folder (the first CI run on Linux found it written for real).
        self.lab.edit(stock_node)
        code, text, _ = self.guided(True, True, True)
        self.assertEqual(code, 0, text)
        self.assertEqual(inventory.load(self.lab.inventory)["storage"]["image_cache"], "/var/lib/proxmox-agent-lab/cache")
        cache = os.path.join(self.lab.sim.node_root, "var", "lib", "proxmox-agent-lab", "cache")
        self.assertTrue(os.listdir(cache), "the image and the upstream source are cached inside the simulation")

    def test_cancel_at_the_first_question_changes_nothing(self):
        code, text, _ = self.guided(False)
        self.assertEqual(code, 0, text)
        self.assertIn("Annullato", text)
        self.assertFalse(os.path.exists(self.lab.inventory))
        self.assertEqual(self.lab.pve_writes(), [])

    def test_declining_the_plan_writes_the_inventory_only(self):
        self.lab.edit(stock_node)
        code, text, _ = self.guided(True, True, False)
        self.assertEqual(code, 0, text)
        self.assertIn("Installazione non avviata", text)
        self.assertTrue(os.path.isfile(self.lab.inventory))
        self.assertEqual(self.lab.pve_writes(), [])
        self.assertEqual(self.read(self.lab.sim.interfaces_path), self.original_interfaces)
        code, text = self.lab.run("plan")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.lab.pve_writes(), [], "plan with a managed network is still read-only")
        self.assertEqual(self.read(self.lab.sim.interfaces_path), self.original_interfaces)

    def test_advanced_settings(self):
        code, text, ui = self.guided(True, False, "9300", "lab-app", "2", "2", "2048", "6144", "48", "__new__", "vmbr7", "10.90.0.0/24", "vmbr0",
                                     "10.90.0.20", "9.9.9.9", "stefan", "", True)
        self.assertEqual(code, 0, text)
        inv = inventory.load(self.lab.inventory)
        app = inv["vms"][0]
        self.assertEqual((app["vmid"], app["name"], app["cores"], app["memory_mb"], app["disk_gb"], app["ip"]), (9300, "lab-app", 2, 6144, 48, "10.90.0.20"))
        self.assertEqual((inv["network"]["bridge"], inv["network"]["managed"], inv["network"]["gateway"]), ("vmbr7", True, "10.90.0.1"))
        self.assertEqual(inv["access"]["operator_username"], "stefan")
        self.assertEqual(self.lab.state()["vms"]["9300"]["config"]["net0"], "virtio,bridge=vmbr7")

    def test_existing_inventory_is_offered_for_reuse(self):
        self.lab.edit(stock_node)
        self.assertEqual(self.guided(True, True, False)[0], 0)
        code, text, ui = self.guided(True, True)
        self.assertEqual(code, 0, text)
        self.assertIn("Esiste già un inventario", ui.asked[0][1])
        self.assertIn("INSTALLAZIONE COMPLETATA", text)

    def test_lab_network_avoids_networks_already_on_the_node(self):
        def taken(state):
            stock_node(state)
            state["networks"].append({"iface": "vmbr5", "type": "bridge", "active": 1, "address": "10.77.0.1", "cidr": "10.77.0.1/24", "gateway": "10.77.0.254"})
        self.lab.edit(taken)
        self.assertEqual(self.guided(True, True, False)[0], 0)
        inv = inventory.load(self.lab.inventory)
        self.assertEqual((inv["network"]["cidr"], inv["network"]["bridge"]), ("10.78.0.0/24", "vmbr1"))

    def test_node_with_too_little_memory_gets_fewer_desktops(self):
        self.lab.edit(lambda s: s["memory"].update(free=11 * 1024 ** 3))
        self.assertEqual(self.guided(True, True, False)[0], 0)
        inv = inventory.load(self.lab.inventory)
        self.assertEqual((inv["desktops"]["max"], inv["vms"][0]["memory_mb"]), (2, 6144))


class NodeChanges(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.addCleanup(self.lab.close)
        os.unlink(self.lab.inventory)
        self.lab.edit(stock_node)
        with open(self.lab.sim.interfaces_path, encoding="utf-8") as fh:
            self.original = fh.read()
        code, text = self.lab.run("guided", ui=ScriptedUi(True, True, False))
        assert code == 0, text

    def interfaces(self):
        with open(self.lab.sim.interfaces_path, encoding="utf-8") as fh:
            return fh.read()

    def test_pending_network_changes_block_bridge_creation(self):
        with open(self.lab.sim.interfaces_path + ".new", "w") as fh:
            fh.write("pending edit from the GUI\n")
        code, text = self.lab.run("plan")
        self.assertEqual(code, 5, text)
        self.assertIn("E_NETWORK_PENDING", text)
        self.assertEqual(self.lab.pve_writes(), [])
        self.assertEqual(self.interfaces(), self.original)

    def test_failed_bridge_start_restores_the_file_and_can_be_retried(self):
        self.lab.edit(lambda s: s["faults"].append({"match": "ifup vmbr1", "times": 1, "rc": 1, "err": "error: vmbr1: bridge port missing"}))
        code, text = self.lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("è stato ripristinato dalla copia", text)
        self.assertEqual(self.interfaces(), self.original, "byte-identical restore")
        self.assertFalse(os.path.exists(os.path.join(self.lab.sim.sbin_dir, "pal-lab-net-lab")))
        self.assertEqual(self.lab.qm_ops(), [], "no VM was created")
        self.assertEqual(self.lab.manifest().get("node_changes"), [])
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("[CREATA] nodo bridge isolato vmbr1", text)

    def test_second_install_does_not_touch_the_node_again(self):
        self.assertEqual(self.lab.install()[0], 0)
        after_first = self.interfaces()
        writes = len(self.lab.pve_writes())
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertNotIn("Modifiche al nodo", text)
        self.assertEqual(self.interfaces(), after_first)
        self.assertEqual(len(self.lab.pve_writes()), writes)

    @staticmethod
    def _text(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def _age_helper(self, record=True):
        """Make the helper look like one written by an earlier release (or, with record=False, by an admin)."""
        import hashlib
        import json
        helper = os.path.join(self.lab.sim.sbin_dir, "pal-lab-net-lab")
        with open(helper, encoding="utf-8") as fh:
            text = "# earlier release\n" + fh.read()
        with open(helper, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        if record:
            path = os.path.join(self.lab.dir, "state", "lab", "manifest.json")
            manifest = self.lab.manifest()
            for change in manifest["node_changes"]:
                if change["kind"] == "bridge":
                    change["helper_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(manifest, fh)
        return helper, text

    def test_a_bridge_of_an_earlier_release_gets_the_new_rules_without_going_down(self):
        # Outside review round 2, finding 3: the helper was written only when the bridge was created.
        self.assertEqual(self.lab.install()[0], 0)
        current = self._text(os.path.join(self.lab.sim.sbin_dir, "pal-lab-net-lab"))
        after_first = self.interfaces()
        helper, _ = self._age_helper()
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertIn("regole del bridge vmbr1", text)
        self.assertEqual(self._text(helper), current)
        ran = [o["argv"] for o in self.lab.sim.ops() if o["argv"][0] == helper]
        self.assertEqual(ran[-1], [helper, "up"])
        self.assertFalse([o for o in self.lab.sim.ops() if o["argv"][:1] == ["ifdown"]], "the bridge never went down")
        self.assertEqual(self.interfaces(), after_first)

    def test_a_failed_rule_apply_is_retried_on_the_next_run(self):
        # Review round 3, #3: the helper was written, "up" failed; the next run must apply it again.
        self.assertEqual(self.lab.install()[0], 0)
        helper, _ = self._age_helper()
        self.lab.edit(lambda s: s["faults"].append({"match": "pal-lab-net-lab up", "times": 1, "rc": 1, "err": "iptables: busy"}))
        code, text = self.lab.install()
        self.assertNotEqual(code, 0, text)
        runs = len([o for o in self.lab.sim.ops() if o["argv"][0] == helper])
        code, text = self.lab.install()
        self.assertEqual(code, 0, text)
        self.assertEqual(len([o for o in self.lab.sim.ops() if o["argv"][0] == helper]), runs + 1)
        bridge = next(c for c in self.lab.manifest()["node_changes"] if c["kind"] == "bridge")
        self.assertNotIn("helper_apply_pending", bridge)

    def test_purge_after_an_interrupted_refresh_removes_the_bridge(self):
        # Review round 3, #4: the record names the new text, the file still holds the earlier one.
        import hashlib
        import json
        self.assertEqual(self.lab.install()[0], 0)
        helper, old_text = self._age_helper(record=False)
        path = os.path.join(self.lab.dir, "state", "lab", "manifest.json")
        manifest = self.lab.manifest()
        for change in manifest["node_changes"]:
            if change["kind"] == "bridge":
                change["helper_earlier_sha256"] = [hashlib.sha256(old_text.encode("utf-8")).hexdigest()]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 0, text)
        self.assertFalse(os.path.exists(helper))
        self.assertEqual(self.interfaces(), self.original)

    def test_a_helper_changed_by_an_administrator_is_neither_rewritten_nor_run(self):
        self.assertEqual(self.lab.install()[0], 0)
        helper, text = self._age_helper(record=False)
        runs = len([o for o in self.lab.sim.ops() if o["argv"][0] == helper])
        code, out = self.lab.install()
        self.assertNotEqual(code, 0, out)
        self.assertIn("non viene sovrascritto", out)
        self.assertEqual(self._text(helper), text)
        self.assertEqual(len([o for o in self.lab.sim.ops() if o["argv"][0] == helper]), runs)

    def test_purge_undoes_the_node_changes(self):
        self.assertEqual(self.lab.install()[0], 0)
        code, text = self.lab.run("rollback", "--mode", "purge")
        self.assertIn("nodo: bridge vmbr1 creato dall'installer", text)
        self.assertIn("nodo: contenuto 'snippets' abilitato dall'installer sullo storage local", text)
        code, text = self.lab.rollback("last", "--erase-user-data")
        self.assertEqual(code, 0, text)
        self.assertIn("# BEGIN proxmox-agent-lab lab", self.interfaces(), "undoing the last run does not remove node changes")
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.interfaces().rstrip("\n"), self.original.rstrip("\n"))
        self.assertFalse(os.path.exists(os.path.join(self.lab.sim.sbin_dir, "pal-lab-net-lab")))
        state = self.lab.state()
        self.assertEqual([n["iface"] for n in state["networks"]], ["vmbr0"])
        self.assertEqual(state["storages"][0]["content"], "iso,vztmpl,backup")

    def test_purge_removes_only_this_installations_block(self):
        self.assertEqual(self.lab.install()[0], 0)
        other = ("\n# BEGIN proxmox-agent-lab other (blocco gestito dall'installer: non modificare)\nauto vmbr8\n"
                 "iface vmbr8 inet static\n\taddress 10.99.0.1/24\n\tbridge-ports none\n# END proxmox-agent-lab other\n")
        with open(self.lab.sim.interfaces_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(other)
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 0, text)
        after = self.interfaces()
        self.assertIn("# BEGIN proxmox-agent-lab other", after, "another installation's bridge is not removed")
        self.assertIn("iface vmbr8 inet static", after)
        self.assertNotIn("# BEGIN proxmox-agent-lab lab", after)

    def test_an_installation_with_a_longer_name_is_not_touched(self):
        self.assertEqual(self.lab.install()[0], 0)
        other = ("\n# BEGIN proxmox-agent-lab lab2 (blocco gestito dall'installer: non modificare)\nauto vmbr8\n"
                 "iface vmbr8 inet static\n\taddress 10.99.0.1/24\n\tbridge-ports none\n# END proxmox-agent-lab lab2\n")
        with open(self.lab.sim.interfaces_path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(other)
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 0, text)
        after = self.interfaces()
        self.assertIn("# BEGIN proxmox-agent-lab lab2 ", after)
        self.assertIn("# END proxmox-agent-lab lab2", after)
        self.assertIn("iface vmbr8 inet static", after)
        self.assertNotIn("iface vmbr1 inet static", after)

    def test_a_stanza_edited_inside_the_markers_is_left_alone(self):
        self.assertEqual(self.lab.install()[0], 0)
        edited = self.interfaces().replace("\tbridge-ports none", "\tbridge-ports eno2")
        self.assertNotEqual(edited, self.interfaces())
        with open(self.lab.sim.interfaces_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(edited)
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 10, text)
        self.assertEqual(self.interfaces(), edited, "a stanza someone changed is not removed")
        self.assertFalse([o for o in self.lab.sim.ops() if o["argv"][0] == "ifdown"], "and the bridge is not taken down")

    def test_a_bridge_without_a_recorded_digest_is_left_alone(self):
        self.assertEqual(self.lab.install()[0], 0)
        path = os.path.join(self.lab.dir, "state", "lab", "manifest.json")
        with open(path) as fh:
            manifest = json.load(fh)
        for change in manifest["node_changes"]:
            change.pop("block_sha256", None)
        with open(path, "w") as fh:
            json.dump(manifest, fh)
        before = self.interfaces()
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 10, text)
        self.assertEqual(self.interfaces(), before)
        self.assertFalse([o for o in self.lab.sim.ops() if o["argv"][0] == "ifdown"])

    def test_a_helper_script_changed_after_install_is_not_deleted(self):
        self.assertEqual(self.lab.install()[0], 0)
        helper = os.path.join(self.lab.sim.sbin_dir, "pal-lab-net-lab")
        with open(helper, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("# local change by an administrator\n")
        before = self.interfaces()
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 10, text)
        self.assertIn("lasciato al suo posto e non eseguito", text)
        self.assertTrue(os.path.isfile(helper))
        self.assertEqual(self.interfaces(), before, "the block stays: the bridge was not taken down")
        self.assertFalse([o for o in self.lab.sim.ops() if o["argv"][0] == "ifdown"],
                         "ifdown would run the changed helper as root: it is never called")

    def test_a_foreign_file_under_the_helper_name_is_never_overwritten(self):
        helper = os.path.join(self.lab.sim.sbin_dir, "pal-lab-net-lab")
        os.makedirs(os.path.dirname(helper), exist_ok=True)
        theirs = "#!/bin/sh\n# script of another administrator\n"
        with open(helper, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(theirs)
        code, text = self.lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("non viene sovrascritto", text)
        with open(helper, encoding="utf-8", newline="") as fh:
            self.assertEqual(fh.read(), theirs)
        self.assertEqual(self.interfaces(), self.original, "the interfaces file was not touched")
        self.assertFalse([o for o in self.lab.sim.ops() if o["argv"][0] in ("ifup", "ifdown")])
        self.assertEqual(self.lab.manifest().get("node_changes"), [])
        self.assertEqual(self.lab.qm_ops(), [], "no VM was created")

    def test_an_interfaces_file_changed_during_the_install_is_not_overwritten(self):
        helper = os.path.join(self.lab.sim.sbin_dir, "pal-lab-net-lab")
        note = "# edited by an administrator during the install\n"
        real = nodeprep.write_owned

        def edit_meanwhile(path, text, **kw):
            with open(self.lab.sim.interfaces_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(note)
            return real(path, text, **kw)

        with mock.patch.object(nodeprep, "write_owned", edit_meanwhile):
            code, text = self.lab.install()
        self.assertEqual(code, 6, text)
        self.assertIn("modificato da qualcun altro", text)
        self.assertEqual(self.interfaces(), self.original + note, "their edit is still there and no block was added")
        self.assertFalse(os.path.exists(helper), "the helper made by this run was taken back")
        self.assertFalse([o for o in self.lab.sim.ops() if o["argv"][0] in ("ifup", "ifdown")])
        self.assertEqual(self.lab.manifest().get("node_changes"), [])
        self.assertFalse([n for n in os.listdir(os.path.dirname(self.lab.sim.interfaces_path)) if "pal-tmp" in n],
                         "no temporary file is left beside the interfaces file")

    def test_a_bridge_rewritten_by_an_administrator_is_left_alone(self):
        self.assertEqual(self.lab.install()[0], 0)
        text = self.interfaces()
        rewritten = "\n".join(line for line in text.splitlines() if "proxmox-agent-lab" not in line) + "\n"
        with open(self.lab.sim.interfaces_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(rewritten)
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 10, text)
        self.assertIn("non è stato toccato", text)
        self.assertEqual(self.interfaces(), rewritten)
        self.assertFalse([o for o in self.lab.sim.ops() if o["argv"][0] == "ifdown"], "the interface was not taken down")
        self.assertIn("vmbr1", [n["iface"] for n in self.lab.state()["networks"]])

    def test_purge_takes_back_only_the_snippets_setting(self):
        self.assertEqual(self.lab.install()[0], 0)
        self.lab.edit(lambda s: s["storages"][0].update(content="iso,vztmpl,backup,snippets,import"))
        code, text = self.lab.rollback("purge", "--erase-user-data", "--confirm", "lab")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.lab.state()["storages"][0]["content"], "iso,vztmpl,backup,import", "the administrator's later change stays")

    def test_helper_lets_lab_vms_reach_only_the_guest_channel_when_computers_are_on(self):
        inv = inventory.load(self.lab.inventory)
        off = nodeprep.helper_script(inv)
        self.assertNotIn("rule filter FORWARD -i \"$BR\" -o \"$BR\" -d 10.77.0.10 -p tcp --dport 8091", off, "no computers: no exception")
        self.assertIn("-D FORWARD -i \"$BR\" -o \"$BR\" -d 10.77.0.10 -p tcp --dport 8091 -j ACCEPT", off,
                      "an exception left by an earlier run is removed (review round 3, #5)")
        inv["computers"] = {"enabled": True}
        script = nodeprep.helper_script(inv)
        rule = 'rule filter FORWARD -i "$BR" -o "$BR" -d %s -p tcp --dport 8091 -j ACCEPT' % inv["vms"][0]["ip"]
        self.assertIn(rule, script)
        self.assertGreater(script.index(rule), script.index("-j REJECT"), "inserted after the REJECT rules, so it sits above them")

    def test_helper_fails_loudly_when_a_rule_cannot_be_installed(self):
        script = nodeprep.helper_script(inventory.load(self.lab.inventory))
        self.assertIn('[ "$ACTION" = up ] && set -e', script)
        self.assertNotIn("exit 0", script)

    def test_generated_helper_script_passes_shellcheck(self):
        inv = inventory.load(self.lab.inventory)
        script = os.path.join(self.lab.dir, "helper.sh")
        with open(script, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(nodeprep.helper_script(inv))
        shellcheck = os.path.join(REPO, "tmp", "shellcheck", "bin", "shellcheck.exe")
        if not os.path.isfile(shellcheck):
            import shutil
            shellcheck = shutil.which("shellcheck")
        if not shellcheck:
            self.skipTest("shellcheck not installed")
        res = subprocess.run([shellcheck, "-s", "sh", "-S", "style", script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=1)
