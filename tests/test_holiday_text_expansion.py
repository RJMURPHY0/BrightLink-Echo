"""Holiday tests: vocabulary and snippet expansion helpers (text_expansion)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import text_expansion as te


class PatternTests(unittest.TestCase):
    def test_whole_word_only(self):
        out = te.apply_vocabulary(
            "pipe drivers", [{"term": "Pipedrive", "sounds_like": ["pipe drive"]}])
        self.assertEqual(out, "pipe drivers")

    def test_no_match_inside_a_longer_word_at_the_start(self):
        out = te.apply_vocabulary(
            "unpipe drive", [{"term": "Pipedrive", "sounds_like": ["pipe drive"]}])
        self.assertEqual(out, "unpipe drive")

    def test_whitespace_tolerant_phrase(self):
        out = te.apply_snippets(
            "use email   sig now", [{"trigger": "email sig", "body": "x@y.co"}])
        self.assertEqual(out, "use x@y.co now")

    def test_punctuation_edged_trigger(self):
        out = te.apply_snippets(
            "see e.g. now", [{"trigger": "e.g.", "body": "for example"}])
        self.assertEqual(out, "see for example now")


class CaseTests(unittest.TestCase):
    def test_starts_sentence(self):
        self.assertTrue(te._starts_sentence("Hi. there", 4))
        self.assertTrue(te._starts_sentence("x\n y", 3))
        self.assertFalse(te._starts_sentence("a b", 2))

    def test_lower_term_capitalised_at_sentence_start(self):
        out = te.apply_vocabulary(
            "we use pipe drive daily. pipe drive rocks",
            [{"term": "pipedrive", "sounds_like": ["pipe drive"]}])
        self.assertEqual(out, "we use pipedrive daily. Pipedrive rocks")

    def test_deliberate_casing_is_kept(self):
        self.assertEqual(te._cased("iPhone", "x. i phone", 3), "iPhone")

    def test_snippet_body_never_recased(self):
        out = te.apply_snippets(
            "Email sig here", [{"trigger": "email sig", "body": "ryan@x.co"}])
        self.assertEqual(out, "ryan@x.co here")


class EntryHandlingTests(unittest.TestCase):
    def test_deleted_and_bad_entries_ignored(self):
        entries = [{"term": "A b"}, {"term": "a B"}, {"term": ""},
                   {"term": "C", "deleted": True}, "junk", None,
                   {"term": "D"}]
        self.assertEqual(te.vocabulary_hotwords(entries), "A b, D")

    def test_none_entries(self):
        self.assertEqual(te.vocabulary_hotwords(None), "")
        self.assertEqual(te.apply_snippets("hello", None), "hello")

    def test_short_trigger_and_empty_body_skipped(self):
        entries = [{"trigger": "hi", "body": "x"},
                   {"trigger": "hello there", "body": ""}]
        self.assertEqual(te.apply_snippets("hi hello there", entries),
                         "hi hello there")

    def test_deleted_snippet_not_expanded(self):
        entries = [{"trigger": "say hello", "body": "Hi", "deleted": True}]
        self.assertEqual(te.apply_snippets("say hello", entries), "say hello")

    def test_longest_trigger_wins(self):
        entries = [{"trigger": "sign off", "body": "SHORT"},
                   {"trigger": "sign off now", "body": "LONG"}]
        self.assertEqual(te.apply_snippets("please sign off now", entries),
                         "please LONG")

    def test_empty_text(self):
        self.assertEqual(te.apply_vocabulary("", [{"term": "x"}]), "")


class ValidationTests(unittest.TestCase):
    def test_trigger_reserved_ignoring_case_and_spacing(self):
        ok, why = te.validate_trigger("Thank  You")
        self.assertFalse(ok)
        self.assertIn("too common", why)

    def test_trigger_too_short_empty_and_fine(self):
        self.assertFalse(te.validate_trigger("ab")[0])
        self.assertEqual(te.validate_trigger(None), (False, "Enter a trigger phrase."))
        self.assertEqual(te.validate_trigger("sign off"), (True, ""))

    def test_sounds_like_rules(self):
        self.assertFalse(te.validate_sounds_like("PIPEDRIVE", "pipedrive")[0])
        self.assertFalse(te.validate_sounds_like("")[0])
        self.assertFalse(te.validate_sounds_like("ab")[0])
        self.assertEqual(te.validate_sounds_like("pipe drive", "pipedrive"), (True, ""))


if __name__ == "__main__":
    unittest.main()
