"""Popup options.

1. The pill's ▴▾◂▸ arrows (and their show_pill_arrows toggle, v1.6.64) were
   replaced by drag to move on 2026-12-01. The drop-slot overlay is built at
   start-up, kept invisible and click-through, and follows the screenshot
   setting like the pill does.
2. hide_popup_in_screenshots — SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)
   on the popup's REAL top-level. winfo_id() is the CHILD window on Windows
   (the _top_hwnd gotcha): the affinity call on the child succeeds yet the
   popup still shows in captures, so the test reads the affinity back from
   the top-level the setter must have targeted.
"""
import ctypes
import ctypes.wintypes
import inspect
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from popup import FloatingPopup

_WDA_EXCLUDEFROMCAPTURE = 0x11


def _tk_root():
    import tkinter as tk
    existing = getattr(tk, "_default_root", None)
    if existing is not None:
        try:
            if existing.winfo_exists():
                return existing
        except Exception:
            pass
    try:
        return tk.Tk()
    except Exception as e:                          # no window station (CI)
        raise unittest.SkipTest(f"Tk unavailable: {e}")


class ConfigDefaultTests(unittest.TestCase):
    def test_capture_hiding_default_off(self):
        from config import Config
        self.assertFalse(Config().hide_popup_in_screenshots)

    def test_an_old_config_with_the_arrows_key_still_loads(self):
        from config import Config
        self.assertTrue(hasattr(Config(), "show_pill_arrows"))


class DragOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = _tk_root()
        cls.popup = FloatingPopup()
        cls.popup.initialize(cls.root)
        cls.root.update()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.popup.root.destroy()
        except Exception:
            pass

    def test_overlay_is_built_invisible_and_click_through(self):
        ov = self.popup._drag_ov
        self.assertIsNotNone(ov, "the drop-slot overlay is built at start-up")
        win, _canvas, top = ov
        self.assertEqual(0.0, float(win.attributes("-alpha")),
                         "invisible until a drag starts")
        style = ctypes.windll.user32.GetWindowLongW(top, -20)
        self.assertTrue(style & 0x20, "WS_EX_TRANSPARENT: clicks go through it")
        self.assertTrue(style & 0x08000000, "WS_EX_NOACTIVATE: never takes focus")

    def test_the_pill_pieces_pick_it_up(self):
        p = self.popup
        for w in (p._status_frame, p._timer_lbl, p._wave_canvas, p._status_label):
            self.assertTrue(w.bind("<ButtonPress-1>"), w)
            self.assertEqual("fleur", str(w.cget("cursor")))
        self.assertFalse(p._caption_text.bind("<ButtonPress-1>"),
                         "the caption keeps its clicks for scrollback")


class BadgeDragTests(unittest.TestCase):
    """The post-insert badge drags into the pill's slots (Ryan, 2026-12-20);
    a plain click still opens the refine panel."""

    @classmethod
    def setUpClass(cls):
        cls.root = _tk_root()
        cls.popup = FloatingPopup()
        cls.popup.initialize(cls.root)
        cls.root.update()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.popup.root.destroy()
        except Exception:
            pass

    def setUp(self):
        self.opened = []
        self.popup._expand_to_panel = lambda: self.opened.append(True)
        self.popup._mode = "icon"
        self.popup._drag = None

    def tearDown(self):
        self.popup._mode = None
        self.popup._drag = None
        del self.popup._expand_to_panel

    def _armed(self, active=False):
        return {"start": (0, 0), "rect": (0, 0, 10, 10), "top": 0,
                "active": active, "mode": "icon", "threshold": 5,
                "slots": [], "slot": None, "items": {}}

    def test_badge_press_arms_a_drag_not_an_instant_open(self):
        p = self.popup
        for w in (p._icon_frame, p._icon_lbl):
            self.assertTrue(w.bind("<ButtonPress-1>"), w)
            self.assertTrue(w.bind("<ButtonRelease-1>"), w)
            self.assertIn("_drag_press", w.bind("<ButtonPress-1>"),
                          "no open-on-press: the click is decided on release")

    def test_a_plain_click_opens_the_panel(self):
        self.popup._drag = self._armed()
        self.popup._drag_finish(drop=True)
        self.root.update()
        self.assertEqual([True], self.opened)

    def test_escape_on_a_held_badge_does_not_open(self):
        self.popup._drag = self._armed()
        self.popup._drag_finish(drop=False)
        self.root.update()
        self.assertEqual([], self.opened)

    def test_a_drag_does_not_open_the_panel(self):
        self.popup._drag = self._armed(active=True)
        self.popup._drag_finish(drop=True)
        self.root.update()
        self.assertEqual([], self.opened)

    def test_the_watchdog_never_hides_a_held_badge(self):
        import time as _t
        p = self.popup
        hidden = []
        p._do_hide = lambda: hidden.append(True)
        p._icon_entered = _t.time() - 3600
        p._drag = self._armed(active=True)
        try:
            p._watchdog()
            self.assertEqual([], hidden, "held: stays")
            p._drag = None
            p._watchdog()
            self.assertEqual([True], hidden, "let go: the old badge goes")
        finally:
            del p._do_hide
            p._drag = None

    def test_only_pill_and_badge_drag(self):
        p = self.popup
        self.assertTrue(p._draggable())
        p._mode = "refinement"
        self.assertFalse(p._draggable(), "the refine panel keeps its own clicks")
        self.assertIsNone(p._drag_press())

    def test_drop_saves_the_shared_slot(self):
        saved = {}
        p = self.popup
        p._settings_saver = lambda k, v: saved.__setitem__(k, v)
        p._reposition = lambda *a, **k: None
        try:
            p._commit_slot("left", "high", 20)
        finally:
            p._settings_saver = None
            del p._reposition
        self.assertEqual({"popup_align": "left", "popup_height": "high",
                          "popup_offset": 20}, saved)
        self.assertEqual(("left", "high"), (p._popup_align, p._popup_height))


class CaptureAffinityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = _tk_root()
        cls.popup = FloatingPopup()
        # Config is pushed BEFORE the window exists on the real startup path —
        # the flag must survive until initialize applies it.
        cls.popup.set_capture_hidden(True)
        cls.popup.initialize(cls.root)
        cls.root.update()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.popup.root.destroy()
        except Exception:
            pass

    def _affinity(self) -> int:
        aff = ctypes.wintypes.DWORD(0)
        hw = self.popup._top_hwnd()
        ok = ctypes.windll.user32.GetWindowDisplayAffinity(
            hw, ctypes.byref(aff))
        if not ok:
            raise unittest.SkipTest("GetWindowDisplayAffinity unavailable")
        return aff.value

    def test_set_before_initialize_is_applied_on_creation(self):
        self.assertEqual(_WDA_EXCLUDEFROMCAPTURE, self._affinity())

    def test_toggling_updates_the_real_toplevel_live(self):
        self.popup.set_capture_hidden(False)
        self.assertEqual(0, self._affinity())
        self.popup.set_capture_hidden(True)
        self.assertEqual(_WDA_EXCLUDEFROMCAPTURE, self._affinity())


class WiringTests(unittest.TestCase):
    def test_runtime_setting_keys_are_wired(self):
        import app as app_mod
        src = inspect.getsource(app_mod.WhisperFlowApp._apply_runtime_setting)
        self.assertIn('"hide_popup_in_screenshots"', src)
        self.assertIn("set_capture_hidden", src)
        self.assertNotIn("set_pill_arrows", src)

    def test_startup_pushes_the_flag_to_the_popup(self):
        import app as app_mod
        src = inspect.getsource(app_mod.WhisperFlowApp.__init__)
        self.assertIn("set_capture_hidden", src)
        self.assertNotIn("set_pill_arrows", src)

    def test_settings_ui_has_no_arrows_toggle(self):
        import app_window
        with open(app_window.__file__, encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn('_toggle_card("show_pill_arrows"', text)
        self.assertIn('_toggle_card("hide_popup_in_screenshots"', text)

    def test_the_retired_key_no_longer_syncs(self):
        from cloud_sync import SYNCED_SETTINGS
        self.assertNotIn("show_pill_arrows", SYNCED_SETTINGS)

    def test_the_affinity_targets_the_real_toplevel_not_the_child(self):
        src = inspect.getsource(FloatingPopup._apply_capture_affinity)
        self.assertIn("_top_hwnd", src)
        self.assertNotIn("_popup_hwnd,", src)


if __name__ == "__main__":
    unittest.main()
