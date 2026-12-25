"""Run dispatch.py the way `amp orb provider` does, against tests/fake_pve.py.

    python3 -m unittest discover -s tests
"""

import base64
import os
import ssl
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import fake_pve  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DISPATCH = ROOT / "provider" / "dispatch.py"
CHECK_KERNEL = ROOT / "host" / "check-kernel.sh"
IMAGE = "us-central1-docker.pkg.dev/amp-prod-0/amp-orb/amp-orb:latest"

# (release, safe?) -- includes cases a naive comparison gets wrong: a higher
# ABI on an older patch level, and newer series with lower patch/ABI numbers.
KERNELS = [
    ("7.0.14-23-pve", False),
    ("7.0.14-24-pve", True),
    ("7.0.15-1-pve", True),
    ("7.0.9-30-pve", False),
    ("6.17.2-1-pve", False),
    ("6.8.12-9-pve", False),
    ("7.1.0-1-pve", True),
    ("8.0.1-1-pve", True),
    ("6.12.113", False),
]


class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.state, self.server = fake_pve.serve()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.state.add_vm(9000, "amp-orb-base-202610240000", template=True,
                          description=f"managed-by: amp-orbs-proxmox\nimage: {IMAGE}")
        self.lock = tempfile.NamedTemporaryFile()
        self.addCleanup(self.lock.close)
        self.addCleanup(Path(self.lock.name + ".hibernate").unlink, missing_ok=True)

    def dispatch(self, operation, orb_id="amp-T-1", **extra):
        env = {
            "PATH": os.environ["PATH"],
            "PVE_API_URL": f"http://127.0.0.1:{self.server.server_port}",
            "PVE_TOKEN_ID": "amp-orbs@pve!provider",
            "PVE_TOKEN_SECRET": "secret",
            "PVE_NODE": "pve",
            "ORB_LOCK_FILE": self.lock.name,
            "ORB_POLL_SECONDS": "0",
            "ORB_OPERATION": operation,
            "ORB_ID": orb_id,
            "ORB_IMAGE": IMAGE,
            **extra,
        }
        if operation == "spawn":
            env.setdefault("ORB_TOKEN", "orb-token")
        return subprocess.run([sys.executable, "-I", str(DISPATCH)], env=env,
                              capture_output=True, text=True, timeout=60)

    def orbs(self):
        return {vm["name"]: vm for vm in self.state.vms.values() if vm["name"].startswith("orb-")}

    def test_vulnerable_kernel_blocks_new_orbs(self):
        self.state.kernel = "7.0.14-23-pve"
        result = self.dispatch("spawn")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CVE-2026-99999", result.stdout)
        self.assertEqual(self.orbs(), {})
        self.assertEqual(self.state.exec_log, [])

    def test_vulnerable_kernel_blocks_resume_but_not_pause_or_delete(self):
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        self.assertEqual(self.dispatch("pause").returncode, 0)
        (orb,) = self.orbs().values()
        self.assertEqual(orb["lock"], "suspended")

        self.state.kernel = "6.17.2-1-pve"  # e.g. rebooted into an old kernel
        self.assertNotEqual(self.dispatch("spawn").returncode, 0)
        self.assertEqual(orb["status"], "stopped")
        self.assertEqual(orb["lock"], "suspended")

        # Stopping and removing orbs reduces exposure, so it keeps working.
        self.assertEqual(self.dispatch("delete").returncode, 0)
        self.assertEqual(self.orbs(), {})

    def test_fixed_kernel_spawns_orb(self):
        result = self.dispatch("spawn")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (orb,) = self.orbs().values()
        self.assertEqual(orb["status"], "running")
        self.assertIn("ORB_TOKEN=orb-token", self.state.exec_log[-1]["stdin"])

    def test_orbs_boot_with_all_their_ram_unless_ballooning_is_asked_for(self):
        # The template balloons down to 1024 MB, as templates built before did.
        cases = [({}, 4096, 4096), ({"ORB_MEMORY_MB": "8192"}, 8192, 8192),
                 ({"ORB_MEMORY_MB": "8192", "ORB_BALLOON_MB": "2048"}, 8192, 2048)]
        for i, (extra, memory, balloon) in enumerate(cases):
            with self.subTest(**extra):
                result = self.dispatch("spawn", orb_id=f"amp-T-{i}", **extra)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                config = self.orbs()[f"orb-amp-t-{i}"]["config"]
                self.assertEqual((config["memory"], config["balloon"]), (memory, balloon))

    def test_orb_type_picks_the_size_of_new_orbs(self):
        types = {"ORB_TYPES": "small=2:4096, large=8:16384", "ORB_MEMORY_MB": "8192"}
        result = self.dispatch("spawn", orb_id="amp-T-1", ORB_TYPE="large", **types)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        config = self.orbs()["orb-amp-t-1"]["config"]
        self.assertEqual((config["cores"], config["memory"], config["balloon"]), (8, 16384, 16384))

        # A type the provider has no size for is refused, not given the default.
        result = self.dispatch("spawn", orb_id="amp-T-2", ORB_TYPE="gpu", **types)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("'gpu' is not in ORB_TYPES", result.stdout)
        self.assertNotIn("orb-amp-t-2", self.orbs())

        # Without ORB_TYPES, types get the default size.
        result = self.dispatch("spawn", orb_id="amp-T-3", ORB_TYPE="large", ORB_MEMORY_MB="8192")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.orbs()["orb-amp-t-3"]["config"]["memory"], 8192)

    def test_max_total_counts_paused_orbs_and_only_blocks_new_ones(self):
        limit = {"ORB_MAX_TOTAL": "2"}
        for orb_id in ("amp-T-1", "amp-T-2"):
            self.assertEqual(self.dispatch("spawn", orb_id=orb_id, **limit).returncode, 0)
        self.assertEqual(self.dispatch("pause", orb_id="amp-T-1", **limit).returncode, 0)

        result = self.dispatch("spawn", orb_id="amp-T-3", **limit)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ORB_MAX_TOTAL=2", result.stdout)
        self.assertEqual(len(self.orbs()), 2)

        self.assertEqual(self.dispatch("spawn", orb_id="amp-T-1", **limit).returncode, 0)
        self.assertEqual(self.dispatch("delete", orb_id="amp-T-2", **limit).returncode, 0)
        self.assertEqual(self.dispatch("spawn", orb_id="amp-T-3", **limit).returncode, 0)

    def test_parallel_spawns_cannot_pass_max_total_together(self):
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(
                lambda i: self.dispatch("spawn", orb_id=f"amp-T-{i}", ORB_MAX_TOTAL="2"), range(6)))
        self.assertEqual(sum(r.returncode == 0 for r in results), 2)
        self.assertEqual(len(self.orbs()), 2)

    def test_low_disk_space_blocks_new_orbs_but_not_idle_cleanup(self):
        limit = {"ORB_MIN_FREE_GB": "100"}
        self.assertEqual(self.dispatch("spawn", **limit).returncode, 0)
        self.assertEqual(self.dispatch("pause", **limit).returncode, 0)

        self.state.free_gb["local"] = 99
        result = self.dispatch("spawn", orb_id="amp-T-2", **limit)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("storage local has 99.0 GB free", result.stdout)
        self.assertEqual(list(self.orbs()), ["orb-amp-t-1"])

        # Idle Orb Cleanup resumes an orb to save its Git work, then deletes it.
        self.assertEqual(self.dispatch("spawn", **limit).returncode, 0)
        self.assertEqual(self.dispatch("delete", **limit).returncode, 0)
        self.assertEqual(self.orbs(), {})

    def test_low_disk_space_checks_the_state_storage_and_fails_closed(self):
        limit = {"ORB_MIN_FREE_GB": "100", "ORB_STATE_STORAGE": "state"}
        result = self.dispatch("spawn", **limit)  # the token cannot read the storage
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Datastore.Audit", result.stdout)

        self.state.free_gb["state"] = 50
        result = self.dispatch("spawn", **limit)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("storage state has 50.0 GB free", result.stdout)
        self.assertEqual(self.orbs(), {})

        self.state.free_gb["state"] = 100
        self.assertEqual(self.dispatch("spawn", **limit).returncode, 0)

    def test_pause_shuts_down_when_the_ram_may_not_fit_on_the_disk(self):
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        (orb,) = self.orbs().values()
        self.state.free_gb["local"] = 5  # 4 GB RAM + 2 GB spare do not fit
        result = self.dispatch("pause")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("storage local has 5.0 GB free", result.stdout)
        self.assertEqual((orb["status"], orb["lock"]), ("stopped", None))

        self.assertEqual(self.dispatch("spawn").returncode, 0)
        self.state.free_gb["local"] = 6
        self.assertEqual(self.dispatch("pause").returncode, 0)
        self.assertEqual(orb["lock"], "suspended")

    def test_orbs_paused_at_once_cannot_fill_the_disk_together(self):
        ids = [f"amp-T-{i}" for i in range(4)]
        for orb_id in ids:
            self.assertEqual(self.dispatch("spawn", orb_id=orb_id).returncode, 0)
        self.state.free_gb["local"] = 11  # room for two orbs of 4 GB, plus 2 GB spare
        self.state.suspend_seconds = 0.5
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda orb_id: self.dispatch("pause", orb_id=orb_id), ids))
        self.assertEqual([r.returncode for r in results], [0] * 4)
        self.assertEqual({vm["status"] for vm in self.orbs().values()}, {"stopped"})
        self.assertEqual(sum(vm["lock"] == "suspended" for vm in self.orbs().values()), 2)
        self.assertGreaterEqual(self.state.free_gb["local"], 2)

    def test_pause_checks_the_state_storage_and_hibernates_if_it_cannot(self):
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        (orb,) = self.orbs().values()
        self.state.free_gb.update(local=1, state=50)
        self.assertEqual(self.dispatch("pause", ORB_STATE_STORAGE="state").returncode, 0)
        self.assertEqual(orb["lock"], "suspended")

        self.assertEqual(self.dispatch("spawn").returncode, 0)
        result = self.dispatch("pause", ORB_STATE_STORAGE="unreadable")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("could not check the free space", result.stdout)
        self.assertEqual(orb["lock"], "suspended")

    def test_orb_stopped_by_a_full_disk_resumes_without_a_reboot(self):
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        (orb,) = self.orbs().values()
        orb["qmp"] = "io-error"
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        self.assertEqual((orb["qmp"], orb["boots"]), (None, 1))

    def test_stuck_hibernation_is_explained_and_left_alone(self):
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        (orb,) = self.orbs().values()
        orb.update(qmp="io-error", lock="suspending")
        for operation in ("spawn", "pause"):
            result = self.dispatch(operation)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f"qm unlock {orb['vmid']} && qm resume {orb['vmid']}", result.stdout)
        self.assertEqual((orb["status"], orb["lock"], orb["boots"]), ("running", "suspending", 1))

    def test_values_that_could_add_env_lines_are_refused(self):
        result = self.dispatch("spawn", AMP_URL="https://ampcode.com\nLD_PRELOAD=/tmp/x.so")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state.exec_log, [])  # nothing reached the orb

    def test_pause_hibernates_and_spawn_resumes_the_same_vm(self):
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        (orb,) = self.orbs().values()
        for _ in range(2):  # every job must be safe to repeat
            result = self.dispatch("pause")
            self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((orb["status"], orb["lock"]), ("stopped", "suspended"))
        for _ in range(2):
            result = self.dispatch("spawn", ORB_TOKEN="second-token")
            self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.orbs()), 1)
        # Resumed from RAM, not rebooted, and bootstrap got the new token.
        self.assertEqual((orb["status"], orb["lock"], orb["boots"]), ("running", None, 1))
        self.assertIn("ORB_TOKEN=second-token", self.state.exec_log[-1]["stdin"])
        for _ in range(2):
            self.assertEqual(self.dispatch("delete").returncode, 0)
        self.assertEqual(self.orbs(), {})

    def test_project_snapshot_is_saved_on_pause_and_used_by_new_orbs(self):
        self.assertEqual(self.dispatch("spawn", orb_id="amp-T-1").returncode, 0)
        result = self.dispatch("pause", orb_id="amp-T-1", ORB_SNAPSHOT_ID="snap-1")
        self.assertEqual(result.returncode, 0, result.stdout)
        snaps = [vm for vm in self.state.vms.values() if vm["name"].startswith("amp-snap-")]
        self.assertEqual(len(snaps), 1)
        snap = snaps[0]
        self.assertTrue(snap["template"])
        self.assertTrue(snap["full"])  # independent of the orb it came from
        # The machine ID was reset before the copy so clones get their own.
        self.assertIn("/etc/machine-id", " ".join(self.state.exec_log[-1]["command"]))
        self.assertEqual(self.dispatch("spawn", orb_id="amp-T-1").returncode, 0)

        self.assertEqual(self.dispatch("spawn", orb_id="amp-T-2", ORB_SNAPSHOT_ID="snap-1").returncode, 0)
        self.assertEqual(self.dispatch("spawn", orb_id="amp-T-3", ORB_SNAPSHOT_ID="unknown").returncode, 0)
        sources = {vm["description"].split("orb-id: ")[1].split("\n")[0]: vm["cloned_from"]
                   for vm in self.orbs().values()}
        self.assertEqual(sources, {"amp-T-1": 9000, "amp-T-2": snap["vmid"], "amp-T-3": 9000})

    def test_vmids_used_by_invisible_vms_are_skipped(self):
        self.state.foreign_vmids = {20000, 20001}
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        self.assertEqual([vm["vmid"] for vm in self.orbs().values()], [20002])

    def host_status(self, age=timedelta(minutes=30), node="pve", reboot="", security="", updates=0,
                    firewall=""):
        checked = (datetime.now(timezone.utc) - age).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.state.pool_comment = "\n".join([
            "Amp orbs (amp-orbs-proxmox)",
            f"host-status-checked: {checked}",
            f"host-node: {node}",
            "host-kernel: 7.0.14-24-pve",
            f"host-reboot-required: {reboot}",
            f"host-updates: {updates}",
            f"host-security-updates: {security}",
            f"host-orb-firewall: {firewall}",
        ])

    def agent_notice(self):
        """The notice the last spawn handed to the orb (third stdin line), decoded."""
        line = self.state.exec_log[-1]["stdin"].split("\n")[2]
        return base64.b64decode(line).decode() if line else ""

    def test_host_maintenance_is_reported_to_the_setup_log_and_the_agent(self):
        self.host_status(reboot="7.0.15-2-pve", security="pve-qemu-kvm, proxmox-kernel-7.0", updates=12)
        result = self.dispatch("spawn")
        self.assertEqual(result.returncode, 0, result.stdout)  # warns, does not block
        notice = self.agent_notice()
        for text in ("7.0.15-2-pve", "reboot", "pve-qemu-kvm", "12 package updates"):
            self.assertIn(text, result.stdout)
            self.assertIn(text, notice)
        self.assertIn("tell the user", notice)
        # The bootstrap environment still follows the notice.
        self.assertIn("\nORB_TOKEN=orb-token\n", self.state.exec_log[-1]["stdin"])

    def test_up_to_date_host_gives_the_agent_no_notice_and_resume_clears_it(self):
        self.host_status(updates=3)
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        self.assertIn("3 package updates", self.agent_notice())
        self.dispatch("pause")
        self.host_status(updates=0)
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        self.assertEqual(self.agent_notice(), "")

    def test_stale_or_missing_host_status(self):
        self.host_status(age=timedelta(days=3))
        self.assertEqual(self.dispatch("spawn", orb_id="amp-T-1").returncode, 0)
        self.assertIn("last checked", self.agent_notice())
        # Never recorded (timer not installed): log only, nothing for the agent.
        self.state.pool_comment = "Amp orbs"
        result = self.dispatch("spawn", orb_id="amp-T-2")
        self.assertIn("no host status yet", result.stdout)
        self.assertEqual(self.agent_notice(), "")

    def test_status_of_another_node_is_not_applied(self):
        self.host_status(node="pve2", reboot="7.0.15-2-pve")
        self.assertEqual(self.dispatch("spawn").returncode, 0)
        self.assertEqual(self.agent_notice(), "")

    def test_isolated_mode_requires_the_orb_firewall_reported_since_boot(self):
        isolated = {"ORB_REQUIRE_FIREWALL": "1"}
        cases = [
            # (firewall state, status age, node uptime, allowed?)
            ("active", timedelta(minutes=30), 3600, True),
            ("active", timedelta(minutes=30), 600, False),  # reported before the last boot
            ("inactive", timedelta(minutes=5), 3600, False),
            ("", timedelta(minutes=5), 3600, False),  # host never configured the firewall
        ]
        for i, (firewall, age, uptime, allowed) in enumerate(cases):
            with self.subTest(firewall=firewall, uptime=uptime):
                self.state.uptime = uptime
                self.host_status(age=age, firewall=firewall)
                runs = len(self.state.exec_log)
                result = self.dispatch("spawn", orb_id=f"amp-T-{i}", **isolated)
                self.assertEqual(result.returncode == 0, allowed, result.stdout)
                self.assertEqual(len(self.state.exec_log) > runs, allowed)
                if not allowed:
                    self.assertIn("orb firewall", result.stdout)

        # Resuming an existing orb is checked too.
        self.state.uptime = 3600
        self.host_status(firewall="active")
        self.assertEqual(self.dispatch("spawn", orb_id="amp-T-r", **isolated).returncode, 0)
        self.assertEqual(self.dispatch("pause", orb_id="amp-T-r", **isolated).returncode, 0)
        self.host_status(firewall="inactive")
        self.assertNotEqual(self.dispatch("spawn", orb_id="amp-T-r", **isolated).returncode, 0)
        self.assertEqual(self.dispatch("delete", orb_id="amp-T-r", **isolated).returncode, 0)

    def test_kernel_verdicts_match_between_dispatch_and_host_script(self):
        sys.path.insert(0, str(DISPATCH.parent))
        import dispatch
        for release, safe in KERNELS:
            with self.subTest(release=release):
                self.assertEqual(dispatch.kernel_problem(release) is None, safe)
                script = subprocess.run(["bash", str(CHECK_KERNEL), release], capture_output=True)
                self.assertEqual(script.returncode == 0, safe)


class ClusterCaTest(unittest.TestCase):
    """The Proxmox cluster CA has no key usage extension, which Python 3.13 rejects by default."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        d = Path(self.dir.name)
        (d / "ca.cnf").write_text("[req]\ndistinguished_name=dn\n[dn]\n[ca]\nbasicConstraints=critical,CA:TRUE\n")
        (d / "srv.ext").write_text("subjectAltName=DNS:pve\nkeyUsage=digitalSignature,keyEncipherment\n")

        def run(*args):
            subprocess.run(["openssl", *args], cwd=d, check=True, capture_output=True)

        for name, cn in (("ca", "Proxmox Virtual Environment"), ("other", "Other CA")):
            run("req", "-x509", "-new", "-nodes", "-newkey", "rsa:2048", "-keyout", f"{name}.key",
                "-out", f"{name}.pem", "-days", "2", "-subj", f"/CN={cn}", "-config", "ca.cnf", "-extensions", "ca")
        run("req", "-new", "-nodes", "-newkey", "rsa:2048", "-keyout", "srv.key", "-out", "srv.csr", "-subj", "/CN=pve")
        run("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", "srv.pem", "-days", "2", "-extfile", "srv.ext")
        self.state, self.server = fake_pve.serve()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(d / "srv.pem", d / "srv.key")
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)

    def check(self, ca_file):
        env = {
            "PATH": os.environ["PATH"],
            "PVE_API_URL": f"https://127.0.0.1:{self.server.server_port}",
            "PVE_TOKEN_ID": "amp-orbs@pve!provider",
            "PVE_TOKEN_SECRET": "secret",
            "PVE_NODE": "pve",
            "PVE_CA_FILE": str(Path(self.dir.name) / ca_file),
        }
        return subprocess.run([sys.executable, "-I", str(DISPATCH), "check"], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_cluster_ca_is_trusted_and_other_cas_are_not(self):
        self.state.add_vm(9000, "amp-orb-base-202610240000", template=True)
        trusted = self.check("ca.pem")
        self.assertEqual(trusted.returncode, 0, trusted.stdout + trusted.stderr)
        self.assertIn("connected to Proxmox VE", trusted.stdout)
        untrusted = self.check("other.pem")
        self.assertNotEqual(untrusted.returncode, 0)
        self.assertIn("CERTIFICATE_VERIFY_FAILED", untrusted.stderr)


if __name__ == "__main__":
    unittest.main()
