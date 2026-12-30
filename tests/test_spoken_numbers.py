"""Spoken numbers and dates typed as figures (Ryan, 29 Dec 2026: "the
twenty-first of October" should come out as numbers, not words). A wrong
conversion changes what the user said, so the must-not-fire half matters most."""

import unittest

from spoken_commands import apply_spoken_commands as sc
from text_expansion import apply_snippets, apply_vocabulary


class Converts(unittest.TestCase):
    def check(self, pairs):
        for said, typed in pairs:
            with self.subTest(said):
                self.assertEqual(sc(said), typed)

    def test_the_reported_dictations(self):
        self.check([
            ("The twenty first of October.", "The 21st of October."),
            ("say the twenty-first of October, or like", "say the 21st of October, or like"),
            ("Use twenty-first dev MCP.", "Use 21st dev MCP."),
            ("It's twenty five stamps.", "It's 25 stamps."),
            ("it should be like 2-1. ST first", "it should be like 21st first"),
        ])

    def test_dates(self):
        self.check([
            ("the first of March", "the 1st of March"),
            ("October the third", "October the 3rd"),
            ("October third at noon", "October 3rd at noon"),
            ("October the third works for one of them", "October the 3rd works for one of them"),
            ("the twenty second of May", "the 22nd of May"),
            ("Friday the thirteenth", "Friday the 13th"),
            ("the eleventh and twelfth of June", "the 11th and 12th of June"),
            ("the twenty first of October twenty twenty six", "the 21st of October 2026"),
        ])

    def test_whole_numbers(self):
        self.check([
            ("two hundred and fifty people", "250 people"),
            ("a hundred and twenty first", "121st"),
            ("fifteen hundred", "1500"),
            ("sixty five thousand two hundred and ten", "65,210"),
            ("two million", "2 million"),
            ("one point five million", "1.5 million"),
            ("version one point eight point six five", "version 1.8.65"),
            ("zero point five percent", "0.5%"),
            ("fifty fifty", "50/50"),
            ("twenty four seven", "24/7"),
        ])

    def test_years_and_times(self):
        self.check([
            ("prices in twenty twenty seven or something", "prices in 2027 or something"),
            ("nineteen ninety nine", "1999"),
            ("by twenty thirty", "by 2030"),
            ("at nine thirty tomorrow", "at 9:30 tomorrow"),
            ("at nine oh five", "at 9:05"),
            ("nine thirty a.m. or three PM", "9:30 a.m. or 3 PM"),
            ("from one thirty to two fifteen", "from 1:30 to 2:15"),
        ])

    def test_prices(self):
        self.check([
            ("I paid one pound twenty.", "I paid £1.20."),
            ("two pounds fifty per person", "£2.50 per person"),
            ("twelve dollars ninety nine each", "$12.99 each"),
            ("twenty pounds for ten people", "20 pounds for 10 people"),
        ])

    def test_a_pair_is_written_one_way(self):
        self.check([
            ("nine out of ten", "9 out of 10"),
            ("five to ten minutes", "5 to 10 minutes"),
            ("between five and ten people", "between 5 and 10 people"),
            ("on a scale of one to ten", "on a scale of 1 to 10"),
        ])

    def test_product_names_still_win(self):
        self.check([
            ("eleven labs", "ElevenLabs"),
            ("opus five point five", "Opus 5.5"),
            ("gpt four point one", "GPT-4.1"),
        ])


class LeavesAlone(unittest.TestCase):
    def test_words_that_should_stay_words(self):
        for s in (
            # small numbers, positions, fractions
            "two things", "one of them", "the first thing", "a third of it",
            "wait one second", "a fifteenth of it", "at the tenth attempt",
            "In October first we need to", "they march first and then stop",
            "a second of may be", "the eleventh hour",
            # ranges and counting
            "ten fifteen minutes", "twenty thirty people", "eleven twelve thirteen",
            "eight, nine, ten, eleven", "ten, nine, eight", "five and ten",
            "two or three hundred people", "two to three million",
            "between two and three hundred people",
            "a third of May was spent on site",
            "the twenty first class passengers",
            # round words, decades, sayings
            "a hundred times", "a thousand", "half a million", "a hundred percent",
            "a couple hundred and fifty", "the nineteen eighties",
            "twenty twenty vision", "at one point five people left",
            # names
            "the Twenty One Club", "King Louis the Sixteenth was",
            # digits already there, streets, saints
            "won 2-1. St Mirren next", "21 St James Road", "move 8080 to two places",
        ):
            with self.subTest(s):
                self.assertEqual(sc(s), s)

    def test_a_count_before_an_ordinal_phrase(self):
        self.assertEqual(sc("twenty first class stamps"), "20 first class stamps")
        self.assertEqual(sc("twenty third party apps"), "20 third party apps")
        self.assertEqual(sc("a twenty second clip"), "a 20 second clip")
        self.assertEqual(sc("the twenty second birthday"), "the 22nd birthday")
        self.assertEqual(sc("the twenty third time I have called"), "the 23rd time I have called")
        self.assertEqual(sc("my twenty second year in the role"), "my 22nd year in the role")
        self.assertEqual(sc("The twenty first time was the charm"), "The 21st time was the charm")
        self.assertEqual(sc("the twenty first time buyers"), "the twenty first time buyers")

    def test_running_it_twice_changes_nothing(self):
        for s in ("the twenty first of October at nine thirty", "nine out of ten",
                  "two hundred and fifty", "one point five million"):
            self.assertEqual(sc(sc(s)), sc(s))


class MoneySpacing(unittest.TestCase):
    """Parakeet leaves out the space before every amount ("The invoice
    is£12,450"), heard with the real engine on 30 Dec 2026."""

    def _post(self, text):
        from asr_engine import ParakeetTranscriber
        return ParakeetTranscriber()._post_process(text, "")

    def test_space_goes_back_in(self):
        self.assertEqual(self._post("It was£4.50, not$5."), "It was £4.50, not $5.")
        self.assertEqual(self._post("The invoice is£12,450."), "The invoice is £12,450.")

    def test_nothing_else_moves(self):
        for s in ("It costs £250 now.", "That is US$50 each.", "£5 to £10", "5% of £20"):
            self.assertEqual(self._post(s), s)


class SavedPhrases(unittest.TestCase):
    """A trigger saved with number words must still fire: the text it is
    matched against now holds figures."""

    def test_snippet_and_vocabulary(self):
        snip = [{"trigger": "form twenty five", "body": "BODY", "enabled": True}]
        self.assertEqual(apply_snippets(sc("send form twenty five please"), snip),
                         "send BODY please")
        self.assertEqual(apply_snippets("send form twenty five please", snip),
                         "send BODY please")
        vocab = [{"term": "21st.dev", "sounds_like": ["twenty first dev"], "enabled": True}]
        self.assertEqual(apply_vocabulary(sc("use twenty first dev"), vocab), "use 21st.dev")


if __name__ == "__main__":
    unittest.main()
