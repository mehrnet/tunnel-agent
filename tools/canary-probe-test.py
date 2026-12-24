import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("probe", Path(__file__).with_name("canary-probe.py"))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

BOOT = "a" * 32
INITIAL = {"pid": 42, "restarts": 1, "boot": BOOT, "invocation": "b" * 32, "start_monotonic_us": 200}
ACTIVATION = [{"_BOOT_ID": BOOT, "_SYSTEMD_INVOCATION_ID": "c" * 32,
               "__MONOTONIC_TIMESTAMP": "100", "__REALTIME_TIMESTAMP": "100000"}]


def event(kind, timestamp):
    return {"_BOOT_ID": BOOT, "MESSAGE_ID": kind, "__MONOTONIC_TIMESTAMP": str(timestamp)}


RESTART = event(probe.UNIT_RESTART, 199)
STARTED = event(probe.UNIT_STARTED, 201)


class UpgradeUptime(unittest.TestCase):
    def test_allows_only_the_expected_restart(self):
        proof = probe.verify_handoff(ACTIVATION, [RESTART, STARTED], INITIAL)
        self.assertEqual(proof, {"activated_at_us": 100000, "expected_restarts": 1})

    def test_missing_history_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "history is missing"):
            probe.verify_handoff([], [RESTART, STARTED], INITIAL)
        with self.assertRaisesRegex(ValueError, "one successful"):
            probe.verify_handoff(ACTIVATION, [STARTED], INITIAL)

    def test_automatic_restart_before_first_poll_fails(self):
        recovered = [RESTART, STARTED, event(probe.UNIT_RESTART, 250), event(probe.UNIT_STARTED, 300)]
        with self.assertRaisesRegex(ValueError, "one successful"):
            probe.verify_handoff(ACTIVATION, recovered, {**INITIAL, "start_monotonic_us": 299})

    def test_failed_start_or_process_exit_fails(self):
        for kind in (probe.UNIT_START_FAILED, probe.UNIT_FAILURE_RESULT):
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "one successful"):
                probe.verify_handoff(ACTIVATION, [event(kind, 150), RESTART, STARTED], INITIAL)

    def test_pid_reuse_or_restart_counter_change_fails(self):
        for changed in ({"invocation": "d" * 32}, {"restarts": 2}, {"boot": "e" * 32},
                        {"start_monotonic_us": 300}, {"pid": 63}):
            with self.subTest(changed=changed), patch.object(probe, "service_sample", return_value={**INITIAL, **changed}):
                with self.assertRaisesRegex(ValueError, "changed invocation"):
                    probe.check_running_image({}, INITIAL)

    def test_observation_does_not_pass_after_a_bad_sample(self):
        failed = ValueError("agent service is not active and running successfully")
        result = {"uptime": {"samples": 0, "observed_ms": 0}}
        with patch.object(probe, "check_running_image", side_effect=[None, failed]), \
                patch.object(probe.time, "monotonic", side_effect=[100, 100]), \
                patch.object(probe.time, "sleep"):
            with self.assertRaisesRegex(ValueError, "not active"):
                probe.observe_uptime({"observe_seconds": 10}, INITIAL, result)
        self.assertEqual(result["uptime"]["samples"], 1)
        self.assertNotIn("process_uptime_ms", result["uptime"])


if __name__ == "__main__":
    unittest.main()
