"""Holiday tests: tech_terms number and version helpers and model-name rules."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tech_terms import _num, _version, apply_tech_terms


class NumberHelperTests(unittest.TestCase):
    def test_digits_pass_through(self):
        self.assertEqual(_num("12"), "12")

    def test_tens_and_ones_add(self):
        self.assertEqual(_num("twenty five"), "25")
        self.assertEqual(_num("twenty-five"), "25")
        self.assertEqual(_num("ninety"), "90")

    def test_unknown_word_is_none(self):
        self.assertIsNone(_num("banana"))

    def test_case_and_padding_ignored(self):
        self.assertEqual(_num("  FIVE "), "5")


class VersionHelperTests(unittest.TestCase):
    def test_spoken_point(self):
        self.assertEqual(_version("five point five"), "5.5")

    def test_digits_with_point_word_or_dot(self):
        self.assertEqual(_version("2 point 5"), "2.5")
        self.assertEqual(_version("2.5"), "2.5")

    def test_whole_number(self):
        self.assertEqual(_version("four"), "4")

    def test_bad_half_is_none(self):
        self.assertIsNone(_version("five point banana"))


class ModelNameTests(unittest.TestCase):
    def test_empty_and_none_like(self):
        self.assertEqual(apply_tech_terms(""), "")

    def test_versioned_family(self):
        self.assertEqual(apply_tech_terms("opus five point five"), "Opus 5.5")
        self.assertEqual(apply_tech_terms("gemini 2 point 5 pro"), "Gemini 2.5 Pro")

    def test_gpt_forms(self):
        self.assertEqual(apply_tech_terms("gpt four o"), "GPT-4o")
        self.assertEqual(apply_tech_terms("gpt five mini"), "GPT-5 mini")

    def test_deepseek_version(self):
        self.assertEqual(apply_tech_terms("deep seek v three"), "DeepSeek V3")

    def test_english_words_left_alone_without_a_version(self):
        self.assertEqual(apply_tech_terms("a haiku about spring"),
                         "a haiku about spring")
        self.assertEqual(apply_tech_terms("the llama farm"), "the llama farm")

    def test_claude_first_name_needs_a_decimal(self):
        self.assertEqual(apply_tech_terms("gave Claude four tasks"),
                         "gave Claude four tasks")
        self.assertTrue(apply_tech_terms("claude three point five").startswith("Claude 3.5"))

    def test_numbers_untouched_away_from_a_model(self):
        self.assertEqual(apply_tech_terms("at one point five people left"),
                         "at one point five people left")

    def test_split_version_with_sentence_end_is_left(self):
        self.assertEqual(apply_tech_terms("opus 5. 5"), "Opus 5. 5")

    def test_always_names_fixed_anywhere(self):
        self.assertEqual(apply_tech_terms("chat gpt and open ai"), "ChatGPT and OpenAI")
        self.assertEqual(apply_tech_terms("llms are big"), "LLMs are big")


if __name__ == "__main__":
    unittest.main()
