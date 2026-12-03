"""Hardening: the Whisper fallback model is pinned to a commit like Parakeet,
never fetched from a repo's moving "main", and an offline PC still loads the
copy it already has without any unpinned download."""
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import transcriber
from transcriber import Transcriber


class WhisperPinTests(unittest.TestCase):
    def test_every_offered_model_has_a_full_commit_pin(self):
        self.assertEqual(set(transcriber._PINNED_REVISION), set(Transcriber.VALID_MODELS))
        for name, rev in transcriber._PINNED_REVISION.items():
            self.assertRegex(rev, r"^[0-9a-f]{40}$", name)

    def _load(self, fake_model):
        fake = types.ModuleType("faster_whisper")
        fake.WhisperModel = fake_model
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}):
            t = Transcriber(model_size="base.en", device="cpu", compute_type="int8")
            t.load_model()
        return t

    def test_load_asks_for_the_pinned_commit(self):
        calls = []
        self._load(lambda size, **kw: calls.append((size, kw)) or object())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["revision"], transcriber._PINNED_REVISION["base.en"])

    def test_unreachable_pin_uses_the_local_copy_and_never_downloads_unpinned(self):
        calls = []

        def model(size, **kw):
            calls.append(kw)
            if "revision" in kw:
                raise OSError("no network")
            return object()
        t = self._load(model)
        self.assertIsNotNone(t._model)
        self.assertTrue(calls[1]["local_files_only"])
        self.assertNotIn("revision", calls[1])


class BothFailTests(unittest.TestCase):
    def test_the_real_error_is_kept_when_the_local_copy_fails_too(self):
        def model(size, **kw):
            if "revision" in kw:
                raise RuntimeError("ctranslate2.dll was blocked")
            raise OSError("no cached snapshot")
        fake = types.ModuleType("faster_whisper")
        fake.WhisperModel = model
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}):
            t = Transcriber(model_size="base.en", device="cpu", compute_type="int8")
            with self.assertRaises(RuntimeError):
                t.load_model()
        self.assertIn("ctranslate2.dll was blocked", t.last_load_error)
        self.assertIn("no cached snapshot", t.last_load_error)


if __name__ == "__main__":
    unittest.main()
