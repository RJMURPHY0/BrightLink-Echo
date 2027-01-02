"""The "Echo updated" card shows inside Echo's own window, when the person opens
it, and never by itself (Ryan, 2027-01-02)."""
import ctypes
import inspect
import os
import shutil
import sys
import tempfile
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

    def launch(self, version):
        """One start of the app; returns it with what opening the window does."""
        a = app.WhisperFlowApp.__new__(app.WhisperFlowApp)
        a.app_window = mock.Mock()
        a.app_window._ui_after = lambda _ms, fn, *args: fn(*args)
        a.tray = mock.Mock()
        p = mock.patch.object(app, "APP_VERSION", version)
        p.start()
        self.addCleanup(p.stop)
        a._announce_update_if_any()
        calls = a.app_window.when_opened_by_hand.call_args_list
        return a, (calls[0].args[0] if calls else None)

    def cards(self, a):
        return [c.args[:2] for c in a.app_window.show_update_celebration.call_args_list]

    def seen(self, version):
        updater.write_last_run_version(version)
        updater.write_last_run_name(brand.PRODUCT_NAME)

    def test_nothing_comes_up_by_itself(self):
        self.seen("1.8.72")
        a, open_window = self.launch("1.8.73")
        self.assertEqual([], self.cards(a))
        a.tray.notify.assert_not_called()
        a.app_window.show_toast.assert_not_called()
        open_window()
        self.assertEqual([("1.8.72", "1.8.73")], self.cards(a))

    def test_stacked_unseen_updates_give_one_card_from_the_last_seen(self):
        self.seen("1.8.70")
        for v in ("1.8.71", "1.8.72"):
            self.launch(v)
        a, open_window = self.launch("1.8.73")
        open_window()
        self.assertEqual([("1.8.70", "1.8.73")], self.cards(a))
        # Left before the card opened, then restarted: still waiting.
        self.assertIsNotNone(self.launch("1.8.73")[1])
        a.app_window.show_update_celebration.call_args.kwargs["on_open"]()
        self.assertIsNone(self.launch("1.8.73")[1])

    def test_a_first_install_shows_nothing_and_is_recorded(self):
        self.assertIsNone(self.launch("1.8.73")[1])
        self.assertEqual("1.8.73", updater.read_last_run_version())

    def test_dictating_never_shows_it(self):
        for fn in (app.WhisperFlowApp._on_start_recording,
                   app.WhisperFlowApp._on_refine_selection):
            src = inspect.getsource(fn)
            self.assertNotIn("show_update_celebration", src)
            self.assertNotIn("update_card", src)


class CardWindowTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as e:
            self.skipTest(f"no display: {e}")
        self.addCleanup(self.root.destroy)
        self.root.title("Echo card test")
        self.root.geometry("480x560+60+60")
        self.root.update()
        self.win = app_window.AppWindow.__new__(app_window.AppWindow)
        self.win._root = self.root
        # A test window is not the active one; the tests below say when it is.
        self.in_front = True
        self.win._window_in_front = lambda: self.in_front

    def open_card(self, **kw):
        pil = {h: update_card.render_card("1.8.70", "1.8.73", brand.PRODUCT_NAME, h,
                                          app_window._UPDATE_CARD_KEY)
               for h in (False, True)}
        self.win._open_update_card("1.8.70", "1.8.73", pil, **kw)
        self.root.update()
        return [w for w in self.root.winfo_children() if isinstance(w, tk.Toplevel)][-1]

    def centred(self, pop):
        r = self.root
        return (abs(pop.winfo_rootx() + pop.winfo_width() // 2
                    - r.winfo_rootx() - r.winfo_width() // 2) <= 1
                and abs(pop.winfo_rooty() + pop.winfo_height() // 2
                        - r.winfo_rooty() - r.winfo_height() // 2) <= 1)

    def test_it_sits_in_the_middle_of_the_window_and_moves_with_it(self):
        pop = self.open_card()
        self.assertTrue(self.centred(pop))
        self.root.geometry("480x560+220+120")
        self.root.update()
        self.assertTrue(self.centred(pop))

    def test_it_is_not_over_everything_and_comes_back_with_the_window(self):
        pop = self.open_card()
        u32 = ctypes.WinDLL("user32")
        u32.GetAncestor.restype = u32.GetWindow.restype = ctypes.c_void_p
        u32.GetAncestor.argtypes = u32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        card, window = (u32.GetAncestor(w.winfo_id(), 2) for w in (pop, self.root))

        def card_above():
            above = u32.GetWindow(window, 3)        # GW_HWNDPREV, going up
            while above and above != card:
                above = u32.GetWindow(above, 3)
            return bool(above)
        self.assertFalse(u32.GetWindowLongW(ctypes.c_void_p(card), -20) & 0x8)    # WS_EX_TOPMOST
        self.assertTrue(card_above())
        self.root.lift()
        self.root.update()
        self.root.event_generate("<FocusIn>")
        self.root.update()
        self.assertTrue(card_above())

    def test_leaving_echo_while_it_is_drawn_keeps_it_for_next_time(self):
        p = mock.patch("update_gate.input_idle_seconds", lambda: 0.1)
        p.start()
        self.addCleanup(p.stop)
        cards = lambda: [w for w in self.root.winfo_children()
                         if isinstance(w, tk.Toplevel)]
        self.in_front, opened = False, []
        with self.assertRaises(IndexError):
            self.open_card(on_open=lambda: opened.append(1))
        self.assertEqual(([], []), (cards(), opened))
        self.in_front = True
        self.root.event_generate("<FocusIn>")
        self.assertEqual((1, [1]), (len(cards()), opened))

    def test_a_hidden_window_is_never_in_front(self):
        del self.win._window_in_front
        self.root.withdraw()
        self.root.update()
        self.assertFalse(self.win._window_in_front())

    def test_minimising_the_window_closes_it(self):
        pop = self.open_card()
        self.root.iconify()
        for _ in range(60):
            self.root.update()
            if not pop.winfo_exists():
                break
            self.root.after(10)
        self.assertFalse(pop.winfo_exists())

    def wait_for_hand(self, idle_s):
        hits = []
        p = mock.patch("update_gate.input_idle_seconds", lambda: idle_s)
        p.start()
        self.addCleanup(p.stop)
        self.win.when_opened_by_hand(lambda: hits.append(1))
        return hits

    def test_a_window_that_came_up_by_itself_shows_nothing(self):
        hits = self.wait_for_hand(idle_s=900)
        self.root.event_generate("<FocusIn>")
        self.assertEqual([], hits)
        self.root.event_generate("<Button-1>", x=5, y=5)
        self.assertEqual([1], hits)

    def test_opening_the_window_shows_it_once(self):
        hits = self.wait_for_hand(idle_s=0.1)
        for _ in range(3):
            self.root.event_generate("<FocusIn>")
            self.root.event_generate("<Button-1>", x=5, y=5)
        self.assertEqual([1], hits)


if __name__ == "__main__":
    unittest.main()
