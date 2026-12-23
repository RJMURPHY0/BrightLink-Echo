"""History's Fix words hands the text Echo first wrote to the store, so the
correction can be measured later; undo and retries do not."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app_window


class _Db:
    def __init__(self):
        self.calls = []

    def update_transcription(self, item, new_text, heard=None):
        self.calls.append((new_text, heard))


def _window(db):
    w = app_window.AppWindow.__new__(app_window.AppWindow)
    w._db = db
    w._hist_all = []
    w._hist_expanded_key = w._hist_confirm_key = None
    w._history_item_key = lambda item: item.get("transcribed_text")
    w._history_items_fingerprint = lambda items: ""
    w._render_history = lambda: None
    return w


class ReplaceHistoryTextTests(unittest.TestCase):
    def test_heard_is_passed_to_the_store(self):
        db = _Db()
        _window(db)._replace_history_text({"transcribed_text": "a"}, "a", "b", heard="a")
        self.assertEqual([("b", "a")], db.calls)

    def test_without_heard_nothing_is_recorded(self):
        db = _Db()
        _window(db)._replace_history_text({"transcribed_text": "a"}, "a", "b")
        self.assertEqual([("b", None)], db.calls)

    def test_fix_words_passes_the_old_text_and_undo_does_not(self):
        with open(app_window.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertEqual(1, src.count('st["key"], new, heard=old)'))
        self.assertEqual(1, src.count("heard=old)"))


if __name__ == "__main__":
    unittest.main()
