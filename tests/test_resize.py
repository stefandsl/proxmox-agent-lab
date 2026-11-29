"""Resize of a computer: CPU, memory and disk, while it runs when Proxmox and the guest can, else at the next start.

The fake Proxmox follows what a real node did (Proxmox VE 9.3, Ubuntu 24.04 guest): the number of running CPUs is
"vcpus" and changes live up to the "cores" of the start; memory changes live with the memory hotplug class and NUMA;
"cores", "hotplug" and "numa" wait for the next start; a change that cannot go in is answered with an error and kept.
"""

import unittest

from tests.test_controller import ControllerHarness


def writes(state):
    """The requests that change something on the node."""
    return [(m, p) for m, p in state.requests if m != "GET"]


class Resize(unittest.TestCase):
    def setUp(self):
        self.h = ControllerHarness()
        self.addCleanup(self.h.close)
        self.h.state.cpus = 8

    def make(self, cid="dev-1", kind="linux"):
        job = self.h.create_computer(cid, kind)
        self.assertEqual(job["state"], "done", job)
        return job["result"]["vmid"]

    def resize(self, cid, **sizes):
        status, data, _ = self.h.request("POST", "/v1/computers/%s/resize" % cid, sizes)
        return status, data

    def listed(self, cid):
        _, data, _ = self.h.request("GET", "/v1/computers")
        return next(c for c in data["computers"] if c["id"] == cid)

    def test_a_new_linux_computer_can_change_size_while_it_runs_and_other_systems_keep_plain_values(self):
        cfg = self.h.state.vms[self.make("dev-1", "linux")]["config"]
        self.assertEqual(set(cfg["hotplug"].split(",")), {"network", "disk", "usb", "cpu", "memory"})
        self.assertEqual((cfg["numa"], cfg["cores"], cfg["vcpus"], cfg["memory"]), (1, 8, 2, 4096),
                         "room up to the CPUs of the node, two of them running")
        self.assertEqual(self.listed("dev-1")["cores"], 2, "the list and the quota count the running CPUs")

        cfg = self.h.state.vms[self.make("win-1", "windows")]["config"]
        self.assertEqual((cfg["cores"], cfg["memory"]), (4, 8192))
        for key in ("vcpus", "hotplug", "numa"):
            self.assertNotIn(key, cfg, "a Windows, Android or macOS template keeps its own hardware layout")
        _, quota, _ = self.h.request("GET", "/v1/quota")
        self.assertEqual(quota["cores"]["used"], 6)
        self.assertEqual(quota["max_cores_per_computer"], 8)

    def test_grow_and_shrink_take_effect_at_once_on_a_running_linux_computer(self):
        vmid = self.make()
        status, data = self.resize("dev-1", cores=4, memory_mb=8192, disk_gb=60)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "live", "memory_mb": "live", "disk_gb": "live"})
        self.assertFalse(data["restart_needed"])
        self.assertTrue(data["running"])
        vm = self.h.state.vms[vmid]
        self.assertEqual((vm["config"]["vcpus"], vm["config"]["memory"]), (4, 8192))
        self.assertEqual(self.h.state.resized, [(vmid, "scsi0", "60G")])
        self.assertEqual(vm["status"], "running", "the computer was never stopped")
        self.assertNotIn(vmid, self.h.state.stopped_vmids)
        row = self.listed("dev-1")
        self.assertEqual((row["cores"], row["memory_mb"], row["disk_gb"]), (4, 8192, 60))

        status, data = self.resize("dev-1", cores=1, memory_mb=2048)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "live", "memory_mb": "live"})
        self.assertEqual((vm["config"]["vcpus"], vm["config"]["memory"]), (1, 2048))

    def test_memory_a_guest_does_not_give_back_waits_for_the_restart_and_the_answer_says_so(self):
        vmid = self.make()
        self.h.state.memory_unplug_fails = True
        status, data = self.resize("dev-1", cores=3, memory_mb=2048)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "live", "memory_mb": "restart"})
        self.assertTrue(data["restart_needed"])
        self.assertEqual(self.listed("dev-1")["memory_mb"], 4096, "the list shows what runs now")
        self.h.request("POST", "/v1/computers/dev-1/stop")
        self.h.request("POST", "/v1/computers/dev-1/start")
        self.assertEqual(self.h.state.vms[vmid]["config"]["memory"], 2048)
        self.assertEqual(self.listed("dev-1")["memory_mb"], 2048)

    def test_another_system_gets_the_new_size_at_the_next_start(self):
        vmid = self.make("win-1", "windows")
        status, data = self.resize("win-1", cores=6, memory_mb=4096, disk_gb=100)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "restart", "memory_mb": "restart", "disk_gb": "live"})
        self.assertTrue(data["restart_needed"])
        row = self.listed("win-1")
        self.assertEqual((row["cores"], row["memory_mb"], row["disk_gb"]), (4, 8192, 100))
        self.h.request("POST", "/v1/computers/win-1/stop")
        self.h.request("POST", "/v1/computers/win-1/start")
        row = self.listed("win-1")
        self.assertEqual((row["cores"], row["memory_mb"]), (6, 4096))
        self.assertNotIn("vcpus", self.h.state.vms[vmid]["config"])

    def test_a_change_of_mind_removes_the_waiting_change(self):
        vmid = self.make("win-1", "windows")
        self.resize("win-1", cores=6)
        self.assertEqual(self.h.state.vms[vmid]["pending"], {"cores": 6})
        status, data = self.resize("win-1", cores=4)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "same"})
        self.assertFalse(data["restart_needed"])
        self.assertEqual(self.h.state.vms[vmid]["pending"], {})

    def test_a_stopped_computer_takes_every_size_at_once(self):
        vmid = self.make("win-1", "windows")
        self.h.request("POST", "/v1/computers/win-1/stop")
        status, data = self.resize("win-1", cores=2, memory_mb=4096)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "live", "memory_mb": "live"})
        self.assertFalse(data["running"])
        cfg = self.h.state.vms[vmid]["config"]
        self.assertEqual((cfg["cores"], cfg["memory"]), (2, 4096))

    def test_a_linux_computer_made_before_this_release_is_prepared_by_one_restart(self):
        vmid = self.make()
        vm = self.h.state.vms[vmid]
        for key in ("hotplug", "numa", "vcpus"):
            vm["config"].pop(key)
        vm["config"]["cores"] = 2
        status, data = self.resize("dev-1", cores=4, memory_mb=8192)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["applied"], {"cores": "restart", "memory_mb": "restart"})
        self.h.request("POST", "/v1/computers/dev-1/stop")
        self.h.request("POST", "/v1/computers/dev-1/start")
        row = self.listed("dev-1")
        self.assertEqual((row["cores"], row["memory_mb"]), (4, 8192))
        status, data = self.resize("dev-1", cores=6, memory_mb=4096)
        self.assertEqual(data["applied"], {"cores": "live", "memory_mb": "live"}, "from now on it changes while it runs")

    def test_refusals_change_nothing_on_the_node(self):
        self.make("dev-1")
        self.make("dev-2")
        self.h.state.add_vm(9305, "foreign", status="running", pool="pal-lab", tags="pal-lab;pal-computer",
                            description="pal-deployment-id someone-else\npal-computer foreign")
        before = len(writes(self.h.state))
        cases = [
            ("dev-1", {"disk_gb": 20}, 400, "solo allargare"),
            ("dev-1", {"memory_mb": 3000}, 400, "GB interi"),
            ("dev-1", {"cores": 9}, 400, "massimo per un computer su questo nodo è 8"),
            ("dev-1", {"cores": 0}, 400, "numero intero positivo"),
            ("dev-1", {"cores": "4"}, 400, "numero intero positivo"),
            ("dev-1", {"memory_mb": True}, 400, "numero intero positivo"),
            ("dev-1", {}, 400, "Nessuna dimensione"),
            ("dev-1", {"memory_mb": 18432}, 409, "Quota memoria RAM insufficiente"),
            ("dev-1", {"disk_gb": 170}, 409, "Quota disco insufficiente"),
            ("nobody", {"cores": 2}, 404, "non trovato"),
            ("foreign", {"cores": 2}, 404, "non trovato"),
        ]
        for cid, sizes, want, text in cases:
            status, data = self.resize(cid, **sizes)
            self.assertEqual(status, want, (cid, sizes, data))
            self.assertIn(text, data["error"], (cid, sizes))
        self.h.state.memory_free = 6 * 1024 ** 3  # 6 GB free, 4 GB of them the reserve of the node
        status, data = self.resize("dev-1", memory_mb=8192)
        self.assertEqual(status, 409, data)
        self.assertIn("Memoria libera insufficiente sul nodo", data["error"])
        self.assertEqual(len(writes(self.h.state)), before, "no refused request reached Proxmox with a change")

    def test_the_core_quota_counts_the_other_computers(self):
        self.make("dev-1")
        self.make("win-1", "windows")
        status, data = self.resize("dev-1", cores=7)
        self.assertEqual(status, 409, data)
        self.assertIn("disponibili per questo computer 6 su 10", data["error"])
        status, data = self.resize("dev-1", cores=6)
        self.assertEqual(status, 200, data)

    def test_a_storage_that_refuses_the_disk_is_reported_and_cpu_and_memory_stay(self):
        vmid = self.make()
        self.h.state.resize_fails = True
        status, data = self.resize("dev-1", cores=4, disk_gb=60)
        self.assertEqual(status, 502, data)
        self.assertIn("rifiutato il nuovo disco", data["error"])
        self.assertEqual(self.h.state.vms[vmid]["config"]["vcpus"], 2)
        self.assertEqual(self.listed("dev-1")["disk_gb"], 40)

    def test_no_resize_while_a_create_or_reset_holds_the_quota(self):
        self.make()
        lock = self.h.server.controller._create_lock
        self.assertTrue(lock.acquire(timeout=5))
        try:
            status, data = self.resize("dev-1", cores=4)
        finally:
            lock.release()
        self.assertEqual(status, 409, data)
        self.assertIn("riprovare", data["error"])

    def test_the_request_must_be_signed(self):
        self.make()
        status, _, _ = self.h.request("POST", "/v1/computers/dev-1/resize", {"cores": 4}, signed=False)
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
