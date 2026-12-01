"""Holiday tests: when an update may restart Echo.

A restart drops dictation for minutes, so the gate must stay shut until the
person is away, but still open for someone who never leaves the machine.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import update_gate as ug


class SafeToRestartTests(unittest.TestCase):
    def test_away_and_quiet_opens(self):
        self.assertTrue(ug.safe_to_restart(True, 500.0, ug.AWAY_S, 0.0))

    def test_busy_state_blocks_even_when_away(self):
        self.assertFalse(ug.safe_to_restart(False, 500.0, 9999.0, 0.0))
        self.assertFalse(ug.safe_to_restart(False, 500.0, 0.0, ug.FORCE_AFTER_S))

    def test_recent_dictation_blocks(self):
        self.assertFalse(ug.safe_to_restart(True, ug.DICTATION_QUIET_S, 9999.0, 0.0))
        self.assertTrue(ug.safe_to_restart(True, ug.DICTATION_QUIET_S + 0.1, 9999.0, 0.0))

    def test_present_person_blocks(self):
        self.assertFalse(ug.safe_to_restart(True, 500.0, ug.AWAY_S - 1, 0.0))

    def test_long_wait_forces_it_through(self):
        self.assertFalse(ug.safe_to_restart(True, 500.0, 0.0, ug.FORCE_AFTER_S - 1))
        self.assertTrue(ug.safe_to_restart(True, 500.0, 0.0, ug.FORCE_AFTER_S))

    def test_force_still_respects_recent_dictation(self):
        self.assertFalse(ug.safe_to_restart(True, 5.0, 0.0, ug.FORCE_AFTER_S * 2))


class RestartGateTests(unittest.TestCase):
    def test_first_call_is_zero_then_counts_up(self):
        t = [100.0]
        gate = ug.RestartGate(clock=lambda: t[0])
        self.assertEqual(gate.waiting_s(), 0.0)
        t[0] = 160.0
        self.assertEqual(gate.waiting_s(), 60.0)
        t[0] = 700.0
        self.assertEqual(gate.waiting_s(), 600.0)


if __name__ == "__main__":
    unittest.main()
