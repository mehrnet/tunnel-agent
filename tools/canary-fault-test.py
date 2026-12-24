import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("fault", Path(__file__).with_name("canary-fault.py"))
fault = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fault)

REQ = {"action": "block", "nonce": "deadbeef1234", "lease": 200, "blocked": ["hpnssh", "wstunnel"],
       "lanes": {"hpnssh": 42022, "wstunnel": 42023, "rathole": 42024}}
IPT = "/usr/sbin/iptables"


class FaultSafety(unittest.TestCase):
    def test_rule_only_matches_blocked_ipv4_loopback_ports(self):
        self.assertEqual(fault.rule(REQ), [
            "OUTPUT", "-o", "lo", "-s", "127.0.0.1/32", "-d", "127.0.0.1/32", "-p", "tcp", "-m", "multiport",
            "--dports", "42022,42023", "-m", "comment", "--comment", "ta-canary-mgmt-deadbeef1234",
            "-j", "REJECT", "--reject-with", "tcp-reset",
        ])

    def test_watchdog_is_armed_and_confirmed_before_iptables_changes(self):
        with tempfile.TemporaryDirectory() as root, patch.object(fault, "LOCK", str(Path(root) / "lock")), \
                patch.object(fault, "verify_manifest"), patch.object(fault, "execute") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b"-P OUTPUT ACCEPT\n")
            fault.change_fault(REQ, IPT)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0], [IPT, "-w", "4", "-S", "OUTPUT"])
        self.assertEqual(commands[1][-len(fault.rule(REQ))-4:], [IPT, "-w", "4", "-D", *fault.rule(REQ)])
        self.assertEqual(commands[2][:3], ["systemctl", "is-active", "--quiet"])
        self.assertEqual(commands[3][:6], [IPT, "-w", "4", "-I", "OUTPUT", "1"])

    def test_a_concurrent_fault_cannot_stack_another_rule(self):
        with tempfile.TemporaryDirectory() as root, patch.object(fault, "LOCK", str(Path(root) / "lock")), \
                patch.object(fault, "verify_manifest"), patch.object(fault, "execute") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b"existing ta-canary-mgmt-rule")
            with self.assertRaisesRegex(ValueError, "another management fault"):
                fault.change_fault(REQ, IPT)
        self.assertEqual(run.call_count, 1)

    def test_cleanup_failure_leaves_the_fallback_timer_armed(self):
        with tempfile.TemporaryDirectory() as root, patch.object(fault, "LOCK", str(Path(root) / "lock")), \
                patch.object(fault, "execute") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b"existing ta-canary-mgmt-deadbeef1234")
            with self.assertRaisesRegex(ValueError, "could not be removed"):
                fault.change_fault({**REQ, "action": "clear"}, IPT)
        self.assertFalse(any(call.args[0][0] == "systemctl" for call in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
