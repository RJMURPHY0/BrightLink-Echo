"""A voice-training backfill sends only the signed-in account's own clips.

The saved-audio folder is per Windows profile, not per account. On a PC two
accounts share, the backfill used to list every .wav in it, so account B's
backfill sent account A's voice to B's voice profile.

Temp folder only, no network, no sound: uploads and clip lengths are stubbed.
"""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Imported here, before any patch is live: modules it pulls in bind names
# such as threading.Thread at import time.
import app as app_mod
import audio_store
import voice_training
from voice_training import VoiceTrainer

_A_ROW = {"created_at": "2026-11-01T09:00:00.000001+00:00", "user_id": "a"}
_B_ROW = {"created_at": "2026-11-02T10:30:00.000002+00:00", "user_id": "b"}


class _Db:
    """Account-scoped history, as SupabaseLogger.get_cached_history is."""

    def __init__(self, owner):
        self.owner = owner

    def get_cached_history(self, limit=30):
        return [r for r in (_A_ROW, _B_ROW) if r["user_id"] == self.owner]


class _NoWaitTime:
    """voice_training's view of the time module, with the polite pause
    between uploads removed. The real time.sleep is left alone."""

    sleep = staticmethod(lambda seconds: None)

    def __getattr__(self, name):
        return getattr(time, name)


class BackfillOwnerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="echo_backfill_tests_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sent = []
        self.messages = []
        for target, attr, value in (
                (audio_store, "audio_dir", lambda: self.dir),
                (voice_training, "clip_duration", lambda path: 10.0),
                (voice_training, "upload_clip", self._upload),
                (voice_training, "time", _NoWaitTime())):
            p = mock.patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.clip = {}
        for row in (_A_ROW, _B_ROW):
            path = audio_store.path_for(row["created_at"])
            with open(path, "wb") as f:
                f.write(b"RIFF")
            self.clip[row["user_id"]] = path

    def _upload(self, token, path, device_label="", excerpt=""):
        self.sent.append(path)
        return True, "stored"

    def _owned_for(self, owner):
        # The app's own source, the one Voice Isolation is given.
        obj = app_mod.WhisperFlowApp.__new__(app_mod.WhisperFlowApp)
        obj.db = _Db(owner)
        return obj._own_recording_names

    def _backfill(self, **kw):
        t = VoiceTrainer(lambda: "tok", **kw)
        t._consent = True
        t.backfill(progress=self.messages.append)
        for th in threading.enumerate():
            if th.name == "voice-backfill":
                th.join(timeout=10)
        self.assertFalse(t._backfilling, "the backfill never finished")

    def test_backfill_for_b_sends_only_bs_clip(self):
        self._backfill(owned=self._owned_for("b"))
        self.assertEqual(self.sent, [self.clip["b"]])
        self.assertIn("Done. 1 clip sent.", self.messages)

    def test_backfill_for_a_sends_only_as_clip(self):
        self._backfill(owned=self._owned_for("a"))
        self.assertEqual(self.sent, [self.clip["a"]])

    def test_account_with_no_history_sends_nothing(self):
        self._backfill(owned=self._owned_for("c"))
        self.assertEqual(self.sent, [])

    def test_unknown_owner_sends_nothing(self):
        def _boom():
            raise OSError("history unreadable")
        for kw in ({}, {"owned": lambda: None}, {"owned": _boom}):
            self.messages.clear()
            with mock.patch("builtins.print"):
                self._backfill(**kw)
            self.assertEqual(self.sent, [], kw)
            self.assertEqual(len(self.messages), 1)
            self.assertIn("nothing was sent", self.messages[0])

    def test_the_app_gives_the_trainer_its_own_history(self):
        import inspect
        src = inspect.getsource(app_mod.WhisperFlowApp)
        at = src.index("self.voice_trainer = VoiceTrainer(")
        self.assertIn("owned=self._own_recording_names", src[at:at + 500])


if __name__ == "__main__":
    unittest.main()
