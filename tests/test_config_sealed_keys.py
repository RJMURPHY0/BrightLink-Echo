"""Hardening: an AI key a person types in is never readable in config.json.
It is sealed with Windows DPAPI on save, opened on load, a plain one left by
an older version is sealed on first load, and one that cannot be opened reads
as empty."""
import base64
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config as config_mod
from config import Config

FAKE = "sk-test-not-a-real-key-000"
# A sealed value this Windows account never made (built here so no
# key-shaped text sits in the file).
NOT_OURS = "dpapi:" + base64.b64encode(b"not a real blob").decode()


def _disk(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(sys.platform == "win32", "DPAPI is Windows only")
class SealedKeyTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "config.json")

    def test_saved_key_is_not_readable_and_round_trips(self):
        cfg = Config.load(self.path)
        cfg.openrouter_api_key = FAKE
        cfg.anthropic_api_key = FAKE + "-a"
        cfg.save()
        raw = _disk(self.path)
        self.assertNotIn("sk-", raw)
        self.assertTrue(json.loads(raw)["openrouter_api_key"].startswith("dpapi:"))
        again = Config.load(self.path)
        self.assertEqual(again.openrouter_api_key, FAKE)
        self.assertEqual(again.anthropic_api_key, FAKE + "-a")
        self.assertEqual(cfg.openrouter_api_key, FAKE, "the running app keeps the usable key")

    def test_plain_key_from_an_older_version_is_sealed_on_first_load(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"openrouter_api_key": FAKE, "hotkey": "alt+7"}, f)
        cfg = Config.load(self.path)
        self.assertEqual(cfg.openrouter_api_key, FAKE)
        self.assertEqual(cfg.hotkey, "alt+7")
        self.assertNotIn("sk-", _disk(self.path))

    def test_key_sealed_elsewhere_reads_as_empty(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"openrouter_api_key": NOT_OURS}, f)
        self.assertEqual(Config.load(self.path).openrouter_api_key, "")

    def test_key_that_cannot_be_sealed_is_never_written_plain(self):
        cfg = Config.load(self.path)
        cfg.openrouter_api_key = FAKE
        with mock.patch("auth._dpapi_encrypt", side_effect=OSError("no DPAPI")):
            cfg.save()
        self.assertNotIn("sk-", _disk(self.path))

    def test_a_key_this_account_cannot_open_is_kept_not_wiped(self):
        # Review 2026-12-01: one failed open (a profile hiccup) must not let
        # the next ordinary save write an empty key over the stored one.
        blob = NOT_OURS
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"openrouter_api_key": blob, "hotkey": "alt+7"}, f)
        cfg = Config.load(self.path)
        self.assertEqual(cfg.openrouter_api_key, "")
        cfg.hotkey = "alt+8"
        cfg.save()
        self.assertEqual(json.loads(_disk(self.path))["openrouter_api_key"], blob)
        cfg.openrouter_api_key = FAKE          # typing a new key replaces it
        cfg.save()
        self.assertEqual(Config.load(self.path).openrouter_api_key, FAKE)

    def test_a_failed_seal_keeps_the_copy_already_stored(self):
        cfg = Config.load(self.path)
        cfg.openrouter_api_key = FAKE
        cfg.save()
        stored = json.loads(_disk(self.path))["openrouter_api_key"]
        with mock.patch("auth._dpapi_encrypt", side_effect=OSError("no DPAPI")):
            cfg.hotkey = "alt+9"
            cfg.save()
        self.assertEqual(json.loads(_disk(self.path))["openrouter_api_key"], stored)
        self.assertEqual(Config.load(self.path).openrouter_api_key, FAKE)

    def test_a_sealed_key_is_never_sealed_twice(self):
        cfg = Config.load(self.path)
        cfg.openrouter_api_key = FAKE
        cfg.save()
        stored = json.loads(_disk(self.path))
        # A legacy stored password makes load() save during its migrations.
        stored["supabase_password"] = "not-a-real-password"
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(stored, f)
        self.assertEqual(Config.load(self.path).openrouter_api_key, FAKE)
        self.assertEqual(Config.load(self.path).openrouter_api_key, FAKE)

    def test_no_key_stays_empty(self):
        Config.load(self.path).save()
        self.assertEqual(json.loads(_disk(self.path))["openrouter_api_key"], "")
        self.assertEqual(config_mod._seal(""), "")


if __name__ == "__main__":
    unittest.main()
