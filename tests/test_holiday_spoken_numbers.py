"""Spoken number helpers: words to digits, digit runs, percentages, times."""
import unittest

from spoken_commands import _words_to_number, apply_spoken_commands as sc


class WordsToNumber(unittest.TestCase):
    def test_units_and_tens(self):
        self.assertEqual(_words_to_number("zero"), 0)
        self.assertEqual(_words_to_number("forty"), 40)
        self.assertEqual(_words_to_number("twenty one"), 21)

    def test_hundreds_and_thousands(self):
        self.assertEqual(_words_to_number("one hundred and five"), 105)
        self.assertEqual(_words_to_number("two thousand"), 2000)
        self.assertEqual(_words_to_number("three hundred thousand"), 300000)

    def test_not_a_number(self):
        self.assertIsNone(_words_to_number("hello"))


class DigitRuns(unittest.TestCase):
    def test_digit_run_joins(self):
        self.assertEqual(sc("call five five five one two three four"), "call 5551234")

    def test_short_run_of_words_left_alone(self):
        self.assertEqual(sc("one two three"), "one two three")


class PercentAndTimes(unittest.TestCase):
    def test_zero_percent(self):
        self.assertEqual(sc("zero percent"), "0%")

    def test_percent_mid_sentence(self):
        self.assertEqual(sc("twelve percent of it"), "12% of it")

    def test_times_speed(self):
        self.assertEqual(sc("3 times speed"), "3x speed")

    def test_times_without_speed_left_alone(self):
        self.assertEqual(sc("five times"), "five times")

    def test_empty(self):
        self.assertEqual(sc(""), "")

    @unittest.expectedFailure
    def test_decimal_percent_words(self):
        # BUG found by holiday tests 2026-12-03: "three point five percent"
        # becomes "three point 5%" instead of "3.5%".
        self.assertEqual(sc("three point five percent"), "3.5%")


if __name__ == "__main__":
    unittest.main()
