"""Snippets from the account wait for an OK on this PC (to-do eea4e81b)."""

import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod  # noqa: E402
import vocab_store as vs  # noqa: E402
from text_expansion import apply_snippets  # noqa: E402

EMAIL = "someone@example.com"
OLD = "2026-12-01T10:00:00+00:00"
NEW = "2026-12-02T10:00:00+00:00"
LATER = "2026-12-03T10:00:00+00:00"


def row(rid="s1", body="Account 1111", stamp=OLD, trigger="my bank details",
        deleted=False, name="Bank"):
    return {"id": rid, "name": name, "trigger": trigger, "body": body,
            "updated_at": stamp, "deleted": deleted}


class FakeConfig:
    def __init__(self, snippets=()):
        self.vocabulary = {}
        self.snippets = {EMAIL: [dict(r) for r in snippets]}

    def save_async(self):
        pass


class FakeDb:
    def __init__(self):
        self.remote = []
        self.pushed = []
        self.fail = False

    def fetch_library(self, kind, strict=False):
        if kind != "snippets":
            return []
        if self.fail:
            return None if strict else []
        return [dict(r) for r in self.remote]

    def push_library(self, kind, entries, **_kw):
        if kind == "snippets":
            self.pushed.extend(dict(e) for e in entries)
        return True


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        # Nothing here may touch this machine's real data folders.
        env = mock.patch.dict(os.environ, {"APPDATA": self.dir,
                                           "LOCALAPPDATA": self.dir})
        env.start()
        self.addCleanup(env.stop)
        self.db = FakeDb()
        self.config = FakeConfig([row()])
        self.notices = []
        self.app = self.make_app()

    def make_app(self):
        """A fresh app over the same config and folder: a restart."""
        a = app_mod.WhisperFlowApp.__new__(app_mod.WhisperFlowApp)
        a.db, a.config = self.db, self.config
        a._account_email = lambda: EMAIL
        a.tray = types.SimpleNamespace(
            notify=lambda m, t: self.notices.append(m) or True)
        a.app_window = types.SimpleNamespace(
            refresh_libraries=lambda: None,
            _ui_after=lambda _ms, fn: fn(),
            show_toast=lambda *a: None)
        return a

    def sync(self, *remote):
        self.db.remote = list(remote)
        self.db.pushed = []
        self.app._sync_user_libraries()

    def dictate(self, text="my bank details"):
        return apply_snippets(text, vs.load(self.config, "snippets", EMAIL))

    def waiting(self):
        return self.app._approvals().waiting(self.config, EMAIL)

    def approve(self):
        items = [(w["id"], w["version"]) for w in self.waiting()]
        return self.app._approvals().approve(self.config, EMAIL, items)

    def decline(self):
        w = self.waiting()[0]
        return self.app._approvals().decline(self.config, EMAIL, w["id"],
                                             w["version"])


class HeldTests(Base):
    def test_a_changed_snippet_is_held_and_the_old_one_keeps_working(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        self.assertIn("1111", self.dictate())
        self.assertNotIn("9999", self.dictate())
        [w] = self.waiting()
        self.assertEqual(w["current"]["body"], "Account 1111")
        self.assertEqual(w["incoming"]["body"], "Account 9999")
        # The account's newer copy is not overwritten by the one held here.
        self.assertNotIn("s1", [e["id"] for e in self.db.pushed])

    def test_a_changed_trigger_is_held(self):
        self.sync(row(trigger="pay me here", stamp=NEW))
        self.assertEqual(self.dictate("pay me here"), "pay me here")
        self.assertIn("1111", self.dictate())

    def test_a_new_snippet_does_nothing_until_approved(self):
        self.sync(row(), row("s2", "Unit 4", NEW, "my office"))
        self.assertEqual(self.dictate("my office"), "my office")
        self.assertIsNone(self.waiting()[0]["current"])
        self.assertEqual(self.approve(), 1)
        self.assertIn("Unit 4", self.dictate("my office"))
        self.assertEqual(self.waiting(), [])

    def test_approving_uses_the_new_text_and_survives_a_restart(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        self.approve()
        self.app = self.make_app()
        self.sync(row(body="Account 9999", stamp=NEW))
        self.assertIn("9999", self.dictate())
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.db.pushed, [])

    def test_approve_refuses_text_that_changed_since_it_was_shown(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        shown = [(w["id"], w["version"]) for w in self.waiting()]
        self.sync(row(body="Account 6666", stamp=LATER))
        self.assertEqual(
            self.app._approvals().approve(self.config, EMAIL, shown), 0)
        self.assertIn("1111", self.dictate())

    def test_waiting_survives_a_restart(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        self.app = self.make_app()
        self.assertEqual(self.waiting()[0]["incoming"]["body"], "Account 9999")

    def test_one_notice_per_incoming_change(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        self.sync(row(body="Account 9999", stamp=NEW))
        self.app = self.make_app()
        self.sync(row(body="Account 9999", stamp=NEW))
        self.assertEqual(len(self.notices), 1)

    def test_a_name_only_change_is_applied_without_asking(self):
        self.sync(row(name="Company bank", stamp=NEW))
        self.assertEqual(self.waiting(), [])
        self.assertEqual(
            vs.load(self.config, "snippets", EMAIL)[0]["name"], "Company bank")

    def test_a_remote_delete_applies_as_before(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        self.sync(row(deleted=True, stamp=LATER))
        self.assertEqual(self.dictate(), "my bank details")
        self.assertEqual(self.waiting(), [])

    def test_an_unread_account_pushes_nothing_and_keeps_waiting(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        self.db.fail = True
        self.sync()
        self.assertEqual(self.db.pushed, [])
        self.assertEqual(len(self.waiting()), 1)


class LocalEditTests(Base):
    def test_snippets_on_this_pc_at_first_run_count_as_approved(self):
        self.sync(row())
        self.assertIn("1111", self.dictate())
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.notices, [])

    def test_a_snippet_made_here_is_used_at_once_and_pushed(self):
        made = vs.upsert(self.config, "snippets",
                         row("s3", "Unit 4", trigger="my office"), EMAIL)
        self.assertIn("Unit 4", self.dictate("my office"))
        self.sync(row())
        self.assertEqual(self.waiting(), [])
        self.assertEqual([e["id"] for e in self.db.pushed], [made["id"]])

    def test_an_edit_here_is_not_held_and_clears_what_was_waiting(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        vs.upsert(self.config, "snippets", row(body="Account 2222"), EMAIL)
        self.app._approvals().forget(EMAIL, "s1")
        self.assertIn("2222", self.dictate())
        self.assertEqual(self.waiting(), [])


class DeclineTests(Base):
    def test_declined_is_remembered_and_the_account_copy_left_alone(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        self.assertTrue(self.decline())
        self.app = self.make_app()
        self.sync(row(body="Account 9999", stamp=LATER))
        self.assertEqual(self.waiting(), [])
        self.assertIn("1111", self.dictate())
        self.assertEqual(self.db.pushed, [])

    def test_a_later_different_change_is_asked_about(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        self.decline()
        self.sync(row(body="Account 7777", stamp=LATER))
        self.assertEqual(self.waiting()[0]["incoming"]["body"], "Account 7777")
        self.assertIn("1111", self.dictate())

    def test_a_declined_new_snippet_is_neither_used_nor_tombstoned(self):
        extra = row("s2", "Unit 4", NEW, "my office")
        self.sync(row(), extra)
        self.decline()
        self.sync(row(), extra)
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.dictate("my office"), "my office")
        self.assertEqual(self.db.pushed, [])


class BrokenStateTests(Base):
    def state_file(self):
        return self.app._approvals()._path

    def check_still_held(self):
        self.app = self.make_app()
        self.sync(row(body="Account 9999", stamp=NEW))
        self.assertIn("1111", self.dictate())
        self.assertEqual(len(self.waiting()), 1)
        self.assertEqual(
            [e["body"] for e in vs.load(self.config, "snippets", EMAIL)],
            ["Account 1111"])

    def test_the_state_file_is_in_the_temporary_folder(self):
        self.assertTrue(self.state_file().startswith(self.dir))

    def test_a_missing_state_file_never_approves(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        os.remove(self.state_file())
        self.check_still_held()

    def test_a_corrupt_state_file_never_approves(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        for junk in ("{not json", "[]", '{"accounts": 5}',
                     '{"accounts": {"%s": {"pending": []}}}' % EMAIL,
                     '{"accounts": {"%s": {"pending": {"s1": 5},'
                     ' "declined": {"s1": 5}}}}' % EMAIL):
            with open(self.state_file(), "w", encoding="utf-8") as f:
                f.write(junk)
            self.check_still_held()


class PageTests(Base):
    """What the Snippets page saves and pushes."""

    def window(self):
        from app_window import AppWindow
        w = AppWindow.__new__(AppWindow)
        w._config = self.config
        w._account_email = lambda: EMAIL
        w.set_snippet_approvals(self.app._approvals())
        return w

    def test_saving_one_snippet_never_pushes_the_held_ones_old_copy(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        w = self.window()
        only = w._lib_edited_here("snippets", "s3")
        vs.upsert(self.config, "snippets",
                  row("s3", "Unit 4", trigger="my office"), EMAIL)
        pushed, done = [], __import__("threading").Event()
        w._db = types.SimpleNamespace(
            _user_id="user-a",
            push_library=lambda k, e, **_kw: pushed.extend(e) or done.set())
        w._sync_library("snippets", only=only)
        self.assertTrue(done.wait(5))
        self.assertEqual([e["id"] for e in pushed], ["s3"])
        self.assertEqual(len(w._lib_waiting("snippets")), 1)

    def test_editing_the_held_snippet_here_settles_it(self):
        self.sync(row(body="Account 9999", stamp=NEW))
        w = self.window()
        w._lib_edited_here("snippets", "s1")
        self.assertEqual(w._lib_waiting("snippets"), [])


class StrictFetchTests(unittest.TestCase):
    def test_a_failed_read_is_told_apart_from_an_empty_account(self):
        from supabase_client import SupabaseLogger
        log = SupabaseLogger.__new__(SupabaseLogger)
        log._user_id = "user-a"
        with mock.patch.object(SupabaseLogger, "library_active",
                               new=True), \
                mock.patch.object(log, "_get_client",
                                  side_effect=OSError("offline"),
                                  create=True):
            self.assertIsNone(log.fetch_library("snippets", strict=True))
            self.assertEqual(log.fetch_library("snippets"), [])


if __name__ == "__main__":
    unittest.main()
