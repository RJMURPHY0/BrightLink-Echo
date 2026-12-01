"""Holiday tests: local paragraph rules (paragraphs.split_local)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import paragraphs as p

# Two sentences, 44 words in total: enough to allow a topic shift.
_LEAD = ("We went through the plan for the new office layout and agreed that the "
         "desks should face the windows. "
         "Then we talked about the budget for chairs and lighting and decided to "
         "wait for two more quotes before ordering anything at all.")


class SplitLocalTests(unittest.TestCase):
    def test_empty_and_short_text_untouched(self):
        self.assertEqual(p.split_local(""), "")
        self.assertEqual(p.split_local("Hello there. Also, hi."), "Hello there. Also, hi.")

    def test_opener_after_enough_text_starts_paragraph(self):
        out = p.split_local(_LEAD + " Also, we need to book the room.")
        self.assertEqual(out, _LEAD + "\n\nAlso, we need to book the room.")

    def test_non_opener_stays_in_paragraph(self):
        text = _LEAD + " We need to book the room."
        self.assertEqual(p.split_local(text), text)

    def test_single_newline_layout_is_left_alone(self):
        text = "- one\n- two. Also, three."
        self.assertEqual(p.split_local(text), text)

    def test_judged_sentence_is_not_split(self):
        text = _LEAD + " Also, we need to book the room."
        out = p.split_local(text, skip_keys={"also, we need to book the room."},
                            key=lambda s: s.lower())
        self.assertEqual(out, text)

    def test_long_paragraph_breaks_before_next_sentence(self):
        sent = " ".join(["word"] * 59) + "."   # 59 words
        out = p.split_local(" ".join([sent, sent, sent]))
        # 118 words is under the cap, so the third joins; no break yet.
        self.assertEqual(out.count("\n\n"), 0)
        sent60 = " ".join(["word"] * 60) + "."
        out = p.split_local(" ".join([sent60, sent60, sent60]))
        self.assertEqual(out, "\n\n".join([sent60 + " " + sent60, sent60]))

    def test_existing_paragraph_breaks_are_kept(self):
        text = "First para here.\n\nSecond para here."
        self.assertEqual(p.split_local(text), text)


if __name__ == "__main__":
    unittest.main()
