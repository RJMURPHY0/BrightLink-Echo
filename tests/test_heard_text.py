"""A correction made by hand in History keeps what Echo first wrote beside it.

That pair (what was typed, what the person says it should have been) is the
only true record of a mishearing, and the accuracy bench reads it. It stays
on this PC: nothing that uploads history names the field.
"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import supabase_client
from supabase_client import _note_heard


class HeardTextTests(unittest.TestCase):
    def test_a_correction_keeps_the_original(self):
        row = {"transcribed_text": "email UNICEF"}
        _note_heard(row, "email UNICEF", "email Uniserve")
        self.assertEqual(row["heard_text"], "email UNICEF")

    def test_a_second_correction_keeps_the_first_original(self):
        row = {"transcribed_text": "email Uniserve", "heard_text": "email UNICEF"}
        _note_heard(row, "email Uniserve", "email Uniserve today")
        self.assertEqual(row["heard_text"], "email UNICEF")

    def test_putting_the_original_back_removes_the_note(self):
        row = {"transcribed_text": "email Uniserve", "heard_text": "email UNICEF"}
        _note_heard(row, "email Uniserve", "email UNICEF")
        self.assertNotIn("heard_text", row)

    def test_a_retried_transcription_is_not_a_correction(self):
        row = {"transcribed_text": "old engine words"}
        _note_heard(row, None, "new engine words")
        self.assertNotIn("heard_text", row)
        # And it drops an older pair: nobody corrected the fresh result.
        row = {"transcribed_text": "email Uniserve", "heard_text": "email UNICEF"}
        _note_heard(row, None, "fresh engine words")
        self.assertNotIn("heard_text", row)

    def test_the_field_is_never_named_by_an_upload(self):
        # Every row sent to the server is built field by field. The original
        # text may only ever be touched by the local note itself.
        src = open(supabase_client.__file__, encoding="utf-8").read()
        body = src.split("def _note_heard", 1)[1].split("\ndef ", 1)[0]
        rest = src.replace(body, "")
        self.assertEqual(re.findall(r"heard_text", rest), [])


if __name__ == "__main__":
    unittest.main()
