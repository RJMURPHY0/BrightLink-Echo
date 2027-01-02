"""The "Echo updated" card waits for the person, over whatever app they are in.

An automatic update installs only after ten minutes away, so a card shown at
launch closed itself before anyone was back (Ryan, 2027-01-02).
"""
import ctypes
import os
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app  # noqa: E402
import app_window  # noqa: E402
import brand  # noqa: E402
import update_card  # noqa: E402
import updater  # noqa: E402


class WaitingCardTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        p = mock.patch.object(updater, "_app_data_dir", lambda: self.dir)
        p.start()
        self.addCleanup(p.stop)

    def launch(self, version, idle_s, name=brand.PRODUCT_NAME):
        """One start of the app at *version*, *idle_s* after the last input."""
        a = app.WhisperFlowApp.__new__(app.WhisperFlowApp)
        a._update_card_from = ""
        a._update_card_lock = threading.Lock()
        a.app_window = mock.Mock()
        a.app_window._ui_after = lambda _ms, fn, *args: fn(*args)
        a.tray = mock.Mock()
        for p in (mock.patch.object(app, "APP_VERSION", version),
                  mock.patch.object(app.update_gate, "input_idle_seconds", lambda: idle_s)):
            p.start()
            self.addCleanup(p.stop)
        a._announce_update_if_any()
        return a

    def cards(self, a):
        return [c.args for c in a.app_window.show_update_celebration.call_args_list]

    def test_away_at_launch_then_shown_once_at_the_next_press(self):
        updater.write_last_run_version("1.8.70")
        updater.write_last_run_name(brand.PRODUCT_NAME)
        a = self.launch("1.8.73", idle_s=900)
        self.assertEqual([], self.cards(a))
        a.tray.notify.assert_not_called()
        a._show_update_card((40, 50))
        a._show_update_card((40, 50))
        self.assertEqual([("1.8.70", "1.8.73", brand.PRODUCT_NAME, (40, 50))], self.cards(a))

    def test_stacked_unseen_updates_give_one_card_from_the_last_seen(self):
        updater.write_last_run_version("1.8.70")
        updater.write_last_run_name(brand.PRODUCT_NAME)
        for v in ("1.8.71", "1.8.72"):
            self.assertEqual([], self.cards(self.launch(v, idle_s=900)))
        a = self.launch("1.8.73", idle_s=900)
        a._show_update_card()
        self.assertEqual([("1.8.70", "1.8.73")], [c[:2] for c in self.cards(a)])
        again = self.launch("1.8.73", idle_s=900)
        again._show_update_card()
        self.assertEqual([], self.cards(again))

    def test_someone_at_the_desk_sees_it_at_launch(self):
        updater.write_last_run_version("1.8.72")
        updater.write_last_run_name(brand.PRODUCT_NAME)
        a = self.launch("1.8.73", idle_s=5)
        self.assertEqual(1, len(self.cards(a)))
        a.tray.notify.assert_called_once()

    def test_a_first_install_shows_nothing_and_is_recorded(self):
        a = self.launch("1.8.73", idle_s=900)
        a._show_update_card()
        self.assertEqual([], self.cards(a))
        self.assertEqual("1.8.73", updater.read_last_run_version())

    def test_a_press_never_fails_because_of_the_card(self):
        a = app.WhisperFlowApp.__new__(app.WhisperFlowApp)
        a._show_update_card()       # no lock, no window: reported, not raised

    def test_the_press_shows_it_only_after_the_mic_and_stream_run(self):
        import inspect
        src = inspect.getsource(app.WhisperFlowApp._on_start_recording)
        self.assertLess(src.index("self.recorder.start()"), src.index("session.start()"))
        self.assertLess(src.index("session.start()"), src.index("self._show_update_card("))


class CardWindowTests(unittest.TestCase):
    """The real window: no keyboard focus taken, right size, out of the way."""

    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
        self.addCleanup(self.root.destroy)
        self.root.withdraw()
        self.win = app_window.AppWindow.__new__(app_window.AppWindow)
        self.win._root = self.root

    def open_card(self, scale=1.0, mon=None):
        pil = {h: update_card.fit_card(
            update_card.draw_card("1.8.70", "1.8.73", brand.PRODUCT_NAME, h),
            scale, app_window._UPDATE_CARD_KEY) for h in (False, True)}
        self.win._open_update_card("1.8.70", "1.8.73", pil, mon, scale)
        return [w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)][-1]

    def test_it_never_becomes_the_active_window(self):
        u32 = ctypes.WinDLL("user32")
        before = u32.GetForegroundWindow()
        pop = self.open_card()
        for _ in range(20):
            self.root.update()
            time.sleep(0.01)
        ours = {pop.winfo_id(), u32.GetAncestor(pop.winfo_id(), 2)}
        self.assertNotIn(u32.GetForegroundWindow(), ours)
        if before:
            self.assertEqual(before, u32.GetForegroundWindow())
        for hwnd in ours:
            self.assertTrue(u32.GetWindowLongW(hwnd, -20) & 0x08000000)

    def test_it_is_drawn_at_the_screens_own_scale(self):
        pop = self.open_card(scale=1.5)
        self.root.update()
        self.assertEqual(round(update_card.CARD_W * 1.5), pop.winfo_width())

    def test_it_gives_way_to_a_click_the_app_is_about_to_make(self):
        self.open_card()
        left, top, right, bottom = self.win._update_card_open["rect"]
        self.win._ui_after = lambda _ms, fn, *a: fn(*a)
        self.win.close_update_card_at(left - 5, top - 5)
        self.assertIsNotNone(self.win._update_card_open)
        self.win.close_update_card_at((left + right) // 2, (top + bottom) // 2)
        self.assertIsNone(self.win._update_card_open)

    def test_a_card_still_fading_out_gives_way_too(self):
        pop = self.open_card()
        self.root.update()
        pop.winfo_children()[0].event_generate("<Button-1>", x=5, y=5)
        self.assertEqual("normal", pop.state())
        left, top, right, bottom = self.win._update_card_open["rect"]
        self.win._ui_after = lambda _ms, fn, *a: fn(*a)
        self.win.close_update_card_at((left + right) // 2, (top + bottom) // 2)
        self.assertEqual("withdrawn", pop.state())


if __name__ == "__main__":
    unittest.main()
