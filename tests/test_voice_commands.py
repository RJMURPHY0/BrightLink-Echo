"""'scratch that' and 'press enter': off by default, and only when said on
their own."""
import inspect
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import Config
from spoken_commands import apply_voice_commands


class ScratchThatTests(unittest.TestCase):
    def test_drops_the_sentence_before(self):
        self.assertEqual(("Hi Sam. See you Wednesday.", False), apply_voice_commands(
            "Hi Sam. See you Tuesday. Scratch that. See you Wednesday."))
        self.assertEqual(("Wednesday works.", False), apply_voice_commands(
            "Tuesday works, scratch that, wednesday works."))
        self.assertEqual(("Keep this.", False),
                         apply_voice_commands("Keep this. Drop this. Delete that."))

    def test_everything_scratched_is_empty(self):
        self.assertEqual(("", False), apply_voice_commands("Never mind this. Scratch that."))

    def test_the_words_in_a_sentence_are_left_alone(self):
        for text in ("Can you delete that file?", "If it is wrong, delete that.",
                     "I will scratch that itch.", "Scratch that surface gently."):
            self.assertEqual((text, False), apply_voice_commands(text))


class PressEnterTests(unittest.TestCase):
    def test_only_at_the_very_end(self):
        self.assertEqual(("On my way.", True),
                         apply_voice_commands("On my way. Press enter."))

    def test_prose_is_left_alone(self):
        for text in ("Then you press enter.", "Press enter. Then wait.", "Press enter."):
            self.assertEqual((text, False), apply_voice_commands(text))


class WiringTests(unittest.TestCase):
    def test_off_by_default_and_never_synced(self):
        import cloud_sync
        self.assertFalse(Config().voice_commands)
        self.assertNotIn("voice_commands", cloud_sync.SYNCED_SETTINGS)

    def test_the_app_only_acts_when_switched_on(self):
        import app
        src = inspect.getsource(app.WhisperFlowApp)
        at = src.index("apply_voice_commands(transcribed_text)")
        self.assertIn('getattr(self.config, "voice_commands", False)', src[at - 250:at])
        self.assertIn('press_enter or getattr(self.config, "auto_enter"', src)


if __name__ == "__main__":
    unittest.main()
