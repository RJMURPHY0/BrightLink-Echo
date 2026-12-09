"""Holiday tests: word_confidence helpers and the list_format entry point.

Pure functions, no network. The rule pinned here: an unknown confidence counts
as sure, and a proposal may never change a word the engine was sure about.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import word_confidence as wc
from list_format import format_lists

REC = [("the", 0.99), ("cat", 0.5), ("sat", 0.95)]


class IsUnsureTests(unittest.TestCase):
    def test_unknown_is_never_unsure(self):
        self.assertFalse(wc.is_unsure(None))

    def test_limit_is_exclusive(self):
        self.assertTrue(wc.is_unsure(0.79))
        self.assertFalse(wc.is_unsure(wc.UNSURE))

    def test_custom_limit(self):
        self.assertFalse(wc.is_unsure(0.5, limit=0.4))
        self.assertTrue(wc.is_unsure(0.3, limit=0.4))


class AlignedTests(unittest.TestCase):
    def test_empty_text(self):
        self.assertEqual(wc.aligned("", REC), [])

    def test_no_record_gives_unknowns(self):
        self.assertEqual(wc.aligned("hello there", []), [None, None])
        self.assertEqual(wc.aligned("hello there", None), [None, None])

    def test_punctuation_and_case_ignored(self):
        self.assertEqual(
            wc.aligned("Hello, there", [("hello", 0.5), ("there", 0.9)]),
            [0.5, 0.9])

    def test_by_offset_keys_are_word_starts(self):
        self.assertEqual(
            wc.by_offset("hello there", [("hello", 0.5), ("there", 0.9)]),
            {0: 0.5, 6: 0.9})

    def test_by_offset_empty(self):
        self.assertEqual(wc.by_offset("", None), {})
        self.assertEqual(wc.by_offset(None, None), {})


class RestrictToUnsureTests(unittest.TestCase):
    def test_unsure_word_may_change(self):
        self.assertEqual(
            wc.restrict_to_unsure("the cat sat", "the cut sat", REC),
            "the cut sat")

    def test_sure_word_change_is_undone(self):
        self.assertEqual(
            wc.restrict_to_unsure("the cat sat", "the cat sit", REC),
            "the cat sat")

    def test_pure_insertion_refused(self):
        self.assertEqual(
            wc.restrict_to_unsure("the cat sat", "the cat sat now", REC),
            "the cat sat")

    def test_pure_deletion_refused(self):
        self.assertEqual(
            wc.restrict_to_unsure("the cat sat", "the sat", REC),
            "the cat sat")

    def test_no_record_returns_proposal(self):
        self.assertEqual(
            wc.restrict_to_unsure("the cat sat", "the cut sat", []),
            "the cut sat")
        self.assertEqual(
            wc.restrict_to_unsure("the cat sat", "the cut sat", None),
            "the cut sat")

    def test_layout_of_original_survives(self):
        self.assertEqual(
            wc.restrict_to_unsure("the cat\nsat", "the cut sat", REC),
            "the cut\nsat")

    def test_empty_inputs_pass_proposal_through(self):
        self.assertEqual(wc.restrict_to_unsure("", "x", REC), "x")
        self.assertEqual(wc.restrict_to_unsure("a", "", REC), "")

    def test_identical_proposal(self):
        self.assertEqual(
            wc.restrict_to_unsure("the cat sat", "the cat sat", REC),
            "the cat sat")

    def test_custom_limit_makes_word_sure(self):
        self.assertEqual(
            wc.restrict_to_unsure("the cat sat", "the cut sat", REC, limit=0.4),
            "the cat sat")


class FormatListsTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(format_lists(""), "")

    def test_plain_prose_untouched(self):
        for t in ("hello world", "We need milk, eggs and bread"):
            self.assertEqual(format_lists(t), t)

    def test_spoken_ordinals_become_numbered_list(self):
        self.assertEqual(
            format_lists("Here are the steps: first, open the door. "
                         "Second, walk in. Third, sit down."),
            "Here are the steps:\n\n1. Open the door\n2. Walk in\n3. Sit down")


if __name__ == "__main__":
    unittest.main()
