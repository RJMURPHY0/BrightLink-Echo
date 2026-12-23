"""The small 1 Dec 2026 security audit leftovers: deleted-history file read
once, past dictations only downloaded with Cloud Sync on, auto Enter never
switched on from the account, and the installed app pinned to our backend."""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cloud_sync
import config as config_mod
import stats
import supabase_client

UID = "00000000-0000-0000-0000-000000000001"


class TombstoneCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "history-tombstones.json")
        p = mock.patch.object(supabase_client, "_tombstones_path", lambda: self.path)
        p.start()
        self.addCleanup(p.stop)
        supabase_client._stones_cache.clear()
        self.log = supabase_client.SupabaseLogger.__new__(supabase_client.SupabaseLogger)

    def _stone(self, at):
        return supabase_client._new_stone(UID, "row", at)

    def test_an_unchanged_file_is_parsed_once(self):
        self.log._save_tombstones([self._stone("2026-12-01T09:00:00+00:00")])
        with mock.patch.object(supabase_client.json, "load", wraps=json.load) as load:
            first = self.log._load_tombstones()
            first[0]["pending"] = "changed by the caller"
            second = self.log._load_tombstones()
        self.assertEqual(1, load.call_count)
        self.assertIs(True, second[0]["pending"])

    def test_a_save_is_seen_at_once(self):
        self.log._save_tombstones([self._stone("2026-12-01T09:00:00+00:00")])
        self.log._load_tombstones()
        self.log._add_tombstone(self._stone("2026-12-02T09:00:00+00:00"))
        self.assertEqual(2, len(self.log._load_tombstones()))


class SeedWaitsForCloudSync(unittest.TestCase):
    def _run(self, sync_active):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(stats, "_stats_path",
                              lambda: os.path.join(tmp.name, "stats.json"))
        p.start()
        self.addCleanup(p.stop)
        s = stats.StatsStore(types.SimpleNamespace(sync_active=sync_active))
        s._client_or_none = lambda: mock.MagicMock()
        s._execute_timeout = lambda query, timeout: []
        with mock.patch.object(s, "_seed_from_transcriptions", return_value={}) as seed:
            s._sync_remote(UID)
        return seed.call_count, s._data["users"][UID]["seeded"]

    def test_off_downloads_no_dictations_and_tries_again_later(self):
        self.assertEqual((0, False), self._run(False))

    def test_on_seeds_once(self):
        self.assertEqual((1, True), self._run(True))


class AutoEnterNeverArrivesSwitchedOn(unittest.TestCase):
    def _sync(self, local, remote):
        pushed, applied = {}, {}
        db = types.SimpleNamespace(
            fetch_state=lambda key: ({"values": {"auto_enter": remote},
                                      "stamps": {"auto_enter": "2026-12-02"}}, True),
            push_state=lambda key, data: pushed.update(data) or True)
        cfg = types.SimpleNamespace(auto_enter=local, sync_stamps={"auto_enter": "2026-12-01"},
                                    save_async=lambda: None)
        cs = cloud_sync.CloudSync(db, None, cfg, phrase_store=lambda: None,
                                  apply_setting=lambda k, v: applied.__setitem__(k, v),
                                  on_status=lambda t, k: None)
        cs._step_settings()
        return applied, pushed, cfg

    def test_on_is_not_applied_and_the_account_keeps_its_value(self):
        applied, pushed, cfg = self._sync(False, True)
        self.assertNotIn("auto_enter", applied)
        self.assertEqual("2026-12-01", cfg.sync_stamps["auto_enter"])
        self.assertIs(True, pushed["values"]["auto_enter"])
        self.assertEqual("2026-12-02", pushed["stamps"]["auto_enter"])

    def test_off_still_follows(self):
        applied, _, _ = self._sync(True, False)
        self.assertEqual(False, applied["auto_enter"])


class InstalledAppKeepsOurBackend(unittest.TestCase):
    def _load(self, frozen):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "config.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"supabase_url": "https://elsewhere.example", "supabase_key": "x"}, f)
        with mock.patch.object(config_mod, "_bootstrap_config", lambda: None), \
                mock.patch.object(config_mod.sys, "frozen", frozen, create=True):
            return config_mod.Config.load(path)

    def test_installed_copy_ignores_another_backend(self):
        cfg = self._load(True)
        self.assertEqual(config_mod._SHARED_SUPABASE_URL, cfg.supabase_url)
        self.assertEqual(config_mod._SHARED_SUPABASE_KEY, cfg.supabase_key)

    def test_a_source_run_may_point_elsewhere(self):
        self.assertEqual("https://elsewhere.example", self._load(False).supabase_url)


if __name__ == "__main__":
    unittest.main()
