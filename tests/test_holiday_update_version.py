"""Holiday tests: the update check's version comparison.

is_newer() decides whether anyone is offered an update, so a wrong answer
either hides a release or loops an install. Pure logic, no network.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import updater


class VersionTupleTests(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(updater._version_tuple("1.8.5"), (1, 8, 5))

    def test_leading_v_either_case(self):
        self.assertEqual(updater._version_tuple("v1.8.5"), (1, 8, 5))
        self.assertEqual(updater._version_tuple("V1.8.5"), (1, 8, 5))

    def test_suffixes_are_dropped(self):
        self.assertEqual(updater._version_tuple("1.6.0-beta"), (1, 6, 0))
        self.assertEqual(updater._version_tuple("1.6.0rc1"), (1, 6, 0))

    def test_non_numeric_segment_is_zero(self):
        self.assertEqual(updater._version_tuple("1.x.3"), (1, 0, 3))


class IsNewerTests(unittest.TestCase):
    def test_patch_bump(self):
        self.assertTrue(updater.is_newer("1.8.6", "1.8.5"))

    def test_same_version_is_not_newer(self):
        self.assertFalse(updater.is_newer("1.8.5", "1.8.5"))
        self.assertFalse(updater.is_newer("v1.8.5", "1.8.5"))

    def test_older_is_not_newer(self):
        self.assertFalse(updater.is_newer("1.8.4", "1.8.5"))

    def test_compares_numbers_not_text(self):
        # "1.8.10" sorts before "1.8.9" as text; it must still win.
        self.assertTrue(updater.is_newer("1.8.10", "1.8.9"))
        self.assertFalse(updater.is_newer("1.8.9", "1.8.10"))

    def test_minor_and_major_beat_patch(self):
        self.assertTrue(updater.is_newer("1.9.0", "1.8.99"))
        self.assertTrue(updater.is_newer("2.0.0", "1.99.99"))

    def test_garbage_never_offers_an_update(self):
        self.assertFalse(updater.is_newer(None, "1.8.5"))
        self.assertFalse(updater.is_newer("1.8.6", None))


if __name__ == "__main__":
    unittest.main()
