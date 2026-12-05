"""Holiday tests: terminal punctuation rules (sentence_end)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sentence_end as se


class FullStopDetectionTests(unittest.TestCase):
    def test_plain_stop_detected(self):
        self.assertTrue(se.ends_with_full_stop("We are done here."))

    def test_ellipsis_question_and_exclaim_are_not_full_stops(self):
        for t in ("Well...", "Really?", "Stop!"):
            self.assertFalse(se.ends_with_full_stop(t), t)

    def test_abbreviation_dots_are_not_full_stops(self):
        for t in ("See you at 7 p.m.", "Bring chairs, tables etc.", "In the U.S."):
            self.assertFalse(se.ends_with_full_stop(t), t)

    def test_stop_behind_closing_quote(self):
        self.assertTrue(se.ends_with_full_stop('He said "no."'))

    def test_strip_keeps_closer(self):
        self.assertEqual(se.strip_full_stop('He said "no."'), 'He said "no"')

    def test_strip_leaves_abbreviation_and_lone_dot(self):
        self.assertEqual(se.strip_full_stop("Back at 7 p.m."), "Back at 7 p.m.")
        self.assertEqual(se.strip_full_stop("."), ".")


class LooksFinishedTests(unittest.TestCase):
    def test_short_utterances_are_fragments(self):
        self.assertFalse(se.looks_finished("yes"))
        self.assertFalse(se.looks_finished("one moment"))

    def test_hanging_last_word_is_unfinished(self):
        self.assertFalse(se.looks_finished("we should talk to the"))
        self.assertFalse(se.looks_finished("send it over and"))

    def test_address_last_token_is_unfinished(self):
        self.assertFalse(se.looks_finished("email me at ryan@example.com"))
        self.assertFalse(se.looks_finished("open the file report.pdf"))

    def test_trailing_comma_is_unfinished(self):
        self.assertFalse(se.looks_finished("we went to the shop,"))

    def test_plain_sentence_is_finished(self):
        self.assertTrue(se.looks_finished("we went to the shop"))


class ApplyTests(unittest.TestCase):
    def test_smart_adds_stop_to_finished_sentence(self):
        self.assertEqual(se.apply("we went to the shop"), "we went to the shop.")

    def test_smart_removes_engine_stop_from_fragment(self):
        self.assertEqual(se.apply("and then the."), "and then the")
        self.assertEqual(se.apply("yes."), "yes")

    def test_smart_keeps_question_mark(self):
        self.assertEqual(se.apply("is it ready?"), "is it ready?")

    def test_trailing_comma_never_becomes_comma_stop(self):
        self.assertEqual(se.apply("we went to the shop,"), "we went to the shop")
        self.assertEqual(se.apply("we went to the shop,", "always"), "we went to the shop.")

    def test_always_and_never(self):
        self.assertEqual(se.apply("yes", "always"), "yes.")
        self.assertEqual(se.apply("yes", "always"), "yes.")
        self.assertEqual(se.apply("we went to the shop.", "never"), "we went to the shop")
        self.assertEqual(se.apply("Really?", "always"), "Really?")

    def test_unknown_mode_falls_back_to_smart(self):
        self.assertEqual(se.apply("yes.", "bogus"), "yes")

    def test_empty(self):
        self.assertEqual(se.apply(""), "")
        self.assertEqual(se.apply(None), "")


class MatchEndingTests(unittest.TestCase):
    def test_candidate_stop_removed_when_reference_has_none(self):
        self.assertEqual(se.match_ending("We went to the shop.", "we went to the shop"),
                         "We went to the shop")

    def test_candidate_gets_stop_when_reference_has_one(self):
        self.assertEqual(se.match_ending("We went to the shop", "we went to the shop."),
                         "We went to the shop.")

    def test_question_mark_in_candidate_left_alone(self):
        self.assertEqual(se.match_ending("Is it ready?", "is it ready"), "Is it ready?")

    def test_empty_inputs_return_candidate(self):
        self.assertEqual(se.match_ending("", "abc"), "")
        self.assertEqual(se.match_ending("abc", ""), "abc")


if __name__ == "__main__":
    unittest.main()
