"""The recording pill must stay on top, redraw where it moved to, and never be
dismissed by a spacebar typed mid-dictation.

Three shipped bugs, one file:

1. `-topmost` only puts a window IN the topmost band — it does not keep it at
   the front OF it. The taskbar is topmost too, so switching apps or clicking
   the taskbar buried the pill behind it.
2. tkinter's winfo_id() is a CHILD window on Windows; Z-order and repaint belong
   to its parent, so every Win32 call aimed at winfo_id() was a silent no-op.
3. Key-dismiss belongs to the post-insert badge alone, but starting a new
   dictation while the badge was up left its keyboard hook live — and the
   badge's own auto-dismiss timer bails on a mode change, so nothing took it
   down. A space typed while recording hid the pill. Now that ANY key
   dismisses, an orphaned hook would kill the recording pill on the first
   character typed, so the unhook-on-mode-change contract matters more.

Plus the badge's dismiss behaviour itself: any key (after a short grace) and
switching to another app both take it down.
"""
import inspect
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import popup as popup_mod
from popup import FloatingPopup


class _FakeUser32:
    """Records the Win32 calls the popup makes, so the Z-order contract can be
    asserted without a window manager."""

    def __init__(self, top_hwnd=4242, exstyle=0x0008):
        self.calls = []
        self._top = top_hwnd
        self._exstyle = exstyle

    def GetAncestor(self, hwnd, flag):
        self.calls.append(("GetAncestor", hwnd, flag))
        return self._top

    def GetWindowLongW(self, hwnd, index):
        return self._exstyle

    def SetWindowPos(self, hwnd, after, x, y, cx, cy, flags):
        self.calls.append(("SetWindowPos", hwnd, after, flags))
        return 1

    def RedrawWindow(self, hwnd, rect, rgn, flags):
        self.calls.append(("RedrawWindow", hwnd, flags))
        return 1

    def __getattr__(self, _name):
        return lambda *a, **k: 0


class _StubPopup(FloatingPopup):
    """A FloatingPopup with no Tk and no Win32 — just the plumbing under test."""

    def __init__(self, u32, hwnd=17):
        self._popup_hwnd = hwnd
        self._popup_top_hwnd = 0
        self._ontop_tick = None
        self._last_geometry = ""
        self._mode = None
        self.root = None
        self._u32 = u32


class _Win32Patch:
    def __init__(self, u32):
        self.u32 = u32

    def __enter__(self):
        self._real = popup_mod.ctypes.windll
        popup_mod.ctypes.windll = types.SimpleNamespace(user32=self.u32)
        return self.u32

    def __exit__(self, *exc):
        popup_mod.ctypes.windll = self._real
        return False


class TopmostTests(unittest.TestCase):
    def test_it_targets_the_real_toplevel_not_the_tk_child(self):
        u32 = _FakeUser32(top_hwnd=9001)
        p = _StubPopup(u32, hwnd=17)
        with _Win32Patch(u32):
            p._assert_topmost()
        pos = [c for c in u32.calls if c[0] == "SetWindowPos"]
        self.assertEqual(1, len(pos))
        self.assertEqual(9001, pos[0][1],
                         "Z-order belongs to the parent; winfo_id() is a child")

    def test_the_raise_uses_hwnd_top_not_hwnd_topmost(self):
        # Measured both ways: SetWindowPos(HWND_TOPMOST) on a window that is
        # ALREADY topmost returns 0 and the Z-order does not move. HWND_TOP is
        # what actually raises it — this is the whole bug.
        u32 = _FakeUser32(exstyle=0x0008)          # already topmost
        p = _StubPopup(u32)
        with _Win32Patch(u32):
            p._assert_topmost()
        pos = [c for c in u32.calls if c[0] == "SetWindowPos"]
        self.assertEqual([0], [c[2] for c in pos], "HWND_TOP")

    def test_a_window_that_lost_the_band_is_put_back_in_it_first(self):
        u32 = _FakeUser32(exstyle=0x0000)          # WS_EX_TOPMOST gone
        p = _StubPopup(u32)
        with _Win32Patch(u32):
            p._assert_topmost()
        self.assertEqual([-1, 0],
                         [c[2] for c in u32.calls if c[0] == "SetWindowPos"],
                         "HWND_TOPMOST establishes the band, HWND_TOP wins it")

    def test_it_never_moves_resizes_or_activates(self):
        u32 = _FakeUser32()
        p = _StubPopup(u32)
        with _Win32Patch(u32):
            p._assert_topmost()
        for _, _, _, flags in [c for c in u32.calls if c[0] == "SetWindowPos"]:
            for flag, name in ((0x0002, "SWP_NOMOVE"), (0x0001, "SWP_NOSIZE"),
                               (0x0010, "SWP_NOACTIVATE")):
                self.assertTrue(flags & flag, name)

    def test_the_toplevel_lookup_is_resolved_once(self):
        u32 = _FakeUser32()
        p = _StubPopup(u32)
        with _Win32Patch(u32):
            for _ in range(5):
                p._assert_topmost()
        self.assertEqual(1, len([c for c in u32.calls if c[0] == "GetAncestor"]),
                         "a 500ms tick must not re-walk the window tree")

    def test_a_repaint_never_targets_hwnd_zero(self):
        # RedrawWindow(NULL, ...) repaints the DESKTOP.
        u32 = _FakeUser32(top_hwnd=0)
        p = _StubPopup(u32, hwnd=0)
        with _Win32Patch(u32):
            p._repaint_popup()
        self.assertEqual([], [c for c in u32.calls if c[0] == "RedrawWindow"])

    def test_showing_the_popup_asserts_z_order_after_handing_focus_back(self):
        # Activating another window raises it, and the taskbar shares our band —
        # asserting before the hand-back would be undone by it.
        src = inspect.getsource(FloatingPopup._show_no_activate)
        self.assertLess(src.index("SetForegroundWindow"), src.index("_assert_topmost"))

    def test_the_recording_pill_raises_once_and_does_not_fight_the_taskbar(self):
        # v1.6.57 revert: the pill is raised ONCE at show so it appears on top,
        # but the 500ms keep-on-top loop is gone. It stays -topmost (above
        # ordinary windows, so you can see you're recording) and yields when the
        # taskbar or another topmost window is raised — instead of jumping back
        # in front every tick and burying the taskbar the user is trying to use.
        src = inspect.getsource(FloatingPopup._show_no_activate)
        self.assertIn("_assert_topmost", src, "still raised once so it appears on top")
        self.assertNotIn("_start_keep_on_top", src,
                         "the continuous re-assert is what buried the taskbar")

    def test_the_keep_on_top_tick_stops_when_the_popup_hides(self):
        self.assertIn("_stop_keep_on_top", inspect.getsource(FloatingPopup._do_hide))

    def test_the_tick_reschedules_only_while_something_is_on_screen(self):
        u32 = _FakeUser32()
        p = _StubPopup(u32)
        p._mode = None
        with _Win32Patch(u32):
            p._keep_on_top()
        self.assertEqual([], [c for c in u32.calls if c[0] == "SetWindowPos"])
        self.assertIsNone(p._ontop_tick)

    def test_the_refinement_panel_stays_on_top_too(self):
        src = inspect.getsource(FloatingPopup._expand_to_panel)
        self.assertIn("_assert_topmost", src)
        self.assertIn("_start_keep_on_top", src)


class _Mon:
    """Stand-in OverlayMonitor: 100% scale."""
    def _ratio(self):
        return 1.0, 1.0


class PositionDragTests(unittest.TestCase):
    """The pill is moved by dragging it into a slot (Wispr Flow style); the
    ▴▾◂▸ arrows it replaced are gone (2026-12-01)."""

    WORK = (0, 0, 1920, 1040)

    def _popup(self, offset=30, align="centre", height="low"):
        p = FloatingPopup.__new__(FloatingPopup)
        p._popup_offset = offset
        p._popup_align = align
        p._popup_height = height
        p._status_cx = 0
        p._status_cy = 0
        p._mode = "status"
        p._drag = None
        p._drag_ov = None
        p._last_geometry = "x"
        p._last_overlay = _Mon()
        p._is_pill_root = lambda: True
        p._get_monitor_workarea = lambda *a: self.WORK
        p._reposition = lambda *a, **k: p.__dict__.setdefault("_repos", []).append(True)
        p._settings_saver = lambda k, v: p.__dict__.setdefault("_saved", []).append((k, v))
        return p

    def test_the_arrows_are_gone(self):
        for name in ("_nudge_position", "_nudge_h_position", "set_pill_arrows",
                     "_apply_arrow_visibility"):
            self.assertFalse(hasattr(FloatingPopup, name), name)

    def test_eight_slots_and_none_in_the_middle_of_the_screen(self):
        slots = popup_mod._DRAG_SLOTS
        self.assertEqual(8, len(set(slots)))
        self.assertNotIn(("centre", "medium"), slots,
                         "a middle slot would sit over whatever is typed in")
        self.assertIn(("centre", "low"), slots, "the default spot is a slot")

    def test_each_slot_is_exactly_where_the_pill_lands(self):
        p = self._popup(offset=-60, align="right", height="high")
        p._drag = {}
        rects = FloatingPopup._drag_slot_rects(p, (100, 100, 300, 140))
        keys = FloatingPopup._drag_slot_keys(40)
        self.assertEqual(keys, [k for k, _r in rects])
        for (align, height, offset), (x0, y0, x1, y1) in rects:
            q = self._popup(offset=offset, align=align, height=height)
            want = FloatingPopup._place_xy(q, 200, 40, self.WORK, 0, 0,
                                           False, True, 1.0)
            self.assertEqual(want, (x0, y0), (align, height, offset))
            self.assertEqual((200, 40), (x1 - x0, y1 - y0))
        self.assertEqual(("right", "high", -60),
                         (p._popup_align, p._popup_height, p._popup_offset),
                         "working out the slots must not change the saved spot")

    def test_the_bottom_row_sits_flush_on_the_taskbar_never_over_it(self):
        p = self._popup()
        p._drag = {}
        rects = dict(FloatingPopup._drag_slot_rects(p, (0, 0, 200, 40)))
        bottom = self.WORK[3]
        for align in ("left", "centre", "right"):
            y1 = rects[(align, "low", popup_mod._FLUSH_OFFSET)][3]
            self.assertEqual(bottom, y1, f"{align} bottom slot meets the taskbar edge")

    def test_bottom_centre_stacks_raised_slots_that_never_overlap(self):
        keys = FloatingPopup._drag_slot_keys(40)
        centre = [k for k in keys if k[:2] == ("centre", "low")]
        self.assertEqual(popup_mod._DRAG_CENTRE_STACK, len(centre))
        self.assertEqual(popup_mod._FLUSH_OFFSET, centre[0][2])
        for lower, upper in zip(centre, centre[1:]):
            self.assertGreaterEqual(upper[2] - lower[2], 40 + popup_mod._DRAG_STACK_GAP)
        self.assertEqual(1, sum(1 for k in keys if k[:2] == ("left", "low")))

    def test_the_nearest_slot_wins(self):
        slots = [(("left", "low", -6), (0, 900, 200, 940)),
                 (("right", "low", -6), (1700, 900, 1900, 940))]
        self.assertEqual(("left", "low", -6),
                         FloatingPopup._nearest_slot(slots, 300, 800))
        self.assertEqual(("right", "low", -6),
                         FloatingPopup._nearest_slot(slots, 1500, 1000))

    def test_a_drop_moves_the_pill_and_saves_the_slot(self):
        p = self._popup(offset=-60)
        p._drag = {"active": True, "slot": ("left", "high", 8)}
        FloatingPopup._drag_finish(p, drop=True)
        self.assertIsNone(p._drag)
        self.assertEqual(("left", "high", 8),
                         (p._popup_align, p._popup_height, p._popup_offset))
        self.assertEqual([True], p._repos, "the pill snaps the instant it drops")
        self.assertEqual([("popup_align", "left"), ("popup_height", "high"),
                          ("popup_offset", 8)],
                         p._saved, "and the slot survives a restart")

    def test_escape_puts_it_back_and_saves_nothing(self):
        p = self._popup()
        p._drag = {"active": True, "slot": ("left", "high", 8)}
        with mock.patch.object(popup_mod, "_key_state",
                               lambda vk: 0x8000 if vk == popup_mod._VK_ESCAPE else 0):
            FloatingPopup._drag_tick(p)
        self.assertIsNone(p._drag)
        self.assertEqual(("centre", "low"), (p._popup_align, p._popup_height))
        self.assertEqual([True], p._repos, "back where it was")
        self.assertNotIn("_saved", p.__dict__)

    def test_letting_go_drops_it_in_the_lit_slot(self):
        p = self._popup()
        p._drag = {"active": True, "slot": ("right", "medium", 8)}
        p._primary_button_down = lambda: False
        with mock.patch.object(popup_mod, "_key_state", lambda vk: 0):
            FloatingPopup._drag_tick(p)
        self.assertEqual(("right", "medium"), (p._popup_align, p._popup_height))

    def test_a_click_that_never_moved_changes_nothing(self):
        p = self._popup()
        p._drag = {"active": False, "slot": None}
        FloatingPopup._drag_finish(p, drop=True)
        self.assertNotIn("_repos", p.__dict__)
        self.assertNotIn("_saved", p.__dict__)

    def test_the_pill_going_away_mid_drag_saves_nothing(self):
        p = self._popup()
        p._mode = "icon"
        p._drag = {"active": True, "slot": ("left", "low", -6)}
        FloatingPopup._drag_tick(p)
        self.assertIsNone(p._drag)
        self.assertNotIn("_saved", p.__dict__)
        self.assertNotIn("_repos", p.__dict__, "the badge places itself")

    def test_nothing_re_places_the_pill_while_it_is_dragged(self):
        p = FloatingPopup.__new__(FloatingPopup)
        p._drag = {"active": True}
        p._pill_edit = None  # would raise if _reposition went past its guard
        FloatingPopup._reposition(p, 1, 2)
        src = inspect.getsource(FloatingPopup._watch_pinned_size)
        self.assertIn("self._dragging()", src)

    def test_hiding_or_swapping_windows_ends_a_drag(self):
        self.assertIn("_drag_finish", inspect.getsource(FloatingPopup._do_hide))
        self.assertIn("_drag_finish", inspect.getsource(FloatingPopup._use_window))

    def test_the_drag_reads_real_pixels_not_tk_event_coordinates(self):
        # Tk's event numbers are in the app's scaled space; the pill is not
        # (the 150% screen trap in docs/decisions/popup-pill.md).
        for fn in (FloatingPopup._drag_press, FloatingPopup._drag_tick):
            src = inspect.getsource(fn)
            self.assertNotIn("x_root", src)
            self.assertNotIn("event.x", src)
        self.assertIn("_RealPixels", inspect.getsource(FloatingPopup._cursor_real))

    def test_reposition_clamps_a_negative_offset_to_the_screen_not_the_work_area(self):
        # An older install may still carry a negative lift from the retired
        # ▾ arrow; clamping it to the work area would undo it.
        src = inspect.getsource(FloatingPopup._place_xy)
        self.assertIn("_monitor_bottom", src)
        self.assertIn("self._popup_offset < 0", src)

    def test_set_popup_offset_clamps_a_stray_value(self):
        p = FloatingPopup.__new__(FloatingPopup)
        FloatingPopup.set_popup_offset(p, 99999)
        self.assertEqual(popup_mod._OFFSET_MAX, p._popup_offset)
        FloatingPopup.set_popup_offset(p, -99999)
        self.assertEqual(popup_mod._OFFSET_MIN, p._popup_offset,
                         "a corrupt value must not park the pill off-screen")
        FloatingPopup.set_popup_offset(p, -5)
        self.assertEqual(-5, p._popup_offset)
        FloatingPopup.set_popup_offset(p, "nonsense")
        self.assertEqual(popup_mod._POPUP_OFFSET_DEFAULT, p._popup_offset)

    def test_reposition_lifts_the_fixed_popup_by_the_offset(self):
        src = inspect.getsource(FloatingPopup._place_xy)
        self.assertIn("y -= round(self._popup_offset * py)", src)

    def test_set_popup_align_rejects_a_stray_value(self):
        p = FloatingPopup.__new__(FloatingPopup)
        FloatingPopup.set_popup_align(p, "sideways")
        self.assertEqual("centre", p._popup_align)
        FloatingPopup.set_popup_align(p, "right")
        self.assertEqual("right", p._popup_align)

    def test_reposition_places_the_popup_by_alignment(self):
        src = inspect.getsource(FloatingPopup._place_xy)
        self.assertIn('self._popup_align == "left"', src)
        self.assertIn('self._popup_align == "right"', src)


class RepaintOnMoveTests(unittest.TestCase):
    def test_a_move_forces_a_redraw_now_and_on_the_next_spin(self):
        # RDW_UPDATENOW only validates Tk's update region — Tk turns WM_PAINT
        # into a queued Expose and paints later, so the after(0) twin is the one
        # that drains it.
        src = inspect.getsource(FloatingPopup._reposition_now)
        self.assertIn("_repaint_popup()", src)
        self.assertIn("after(0, self._repaint_popup)", src)
        self.assertIn("winfo_ismapped", src,
                      "a withdrawn popup has nothing to repaint")

    def test_the_redraw_erases_rather_than_painting_over(self):
        # Painting over cannot clear a strip the window just uncovered.
        src = inspect.getsource(FloatingPopup._repaint_popup)
        self.assertIn("RDW_ERASE", src)
        self.assertIn("RDW_ALLCHILDREN", src)


class KeyDismissTests(unittest.TestCase):
    """ANY key dismisses the post-insert badge — and NOTHING else."""

    def _popup(self):
        p = FloatingPopup.__new__(FloatingPopup)
        p._dismiss_poll = None
        p._fg_watch_tick = None
        p.unhooked = 0

        def _unreg():
            p.unhooked += 1
            p._dismiss_poll = None
        p._unregister_key_dismiss = _unreg
        p._stop_foreground_watch = lambda: None
        return p

    def test_starting_a_recording_clears_a_badge_hook(self):
        src = inspect.getsource(FloatingPopup._enter_status_mode)
        self.assertIn("_unregister_key_dismiss", src,
                      "a key typed mid-dictation must not hide the pill")

    def test_the_hook_is_dropped_when_its_badge_is_gone(self):
        p = self._popup()
        p._mode = "status"                 # a new dictation replaced the badge
        p._icon_entered = 100.0
        FloatingPopup._auto_dismiss_icon(p, 50.0)
        self.assertEqual(1, p.unhooked)

    def test_a_stale_timer_never_unhooks_a_newer_badge(self):
        p = self._popup()
        p._mode = "icon"                   # badge #2 is up and owns the hook
        p._icon_entered = 100.0
        p._do_hide = lambda: self.fail("a stale timer must not hide a live badge")
        FloatingPopup._auto_dismiss_icon(p, 50.0)
        self.assertEqual(0, p.unhooked)

    def test_its_own_badge_still_auto_dismisses(self):
        p = self._popup()
        p._mode = "icon"
        p._icon_entered = 50.0
        hidden = []
        p._do_hide = lambda: hidden.append(True)
        FloatingPopup._auto_dismiss_icon(p, 50.0)
        self.assertEqual([True], hidden)

    def test_the_refinement_panel_never_carries_the_hook(self):
        # Enter submits the Ask box there, and the user is typing into it.
        self.assertIn("_unregister_key_dismiss",
                      inspect.getsource(FloatingPopup._expand_to_panel))

    def test_only_the_badge_registers_it(self):
        registers = [name for name, fn in vars(FloatingPopup).items()
                     if callable(fn) and not name.startswith("_register")
                     and "_register_key_dismiss()" in (
                         inspect.getsource(fn) if inspect.isfunction(fn) else "")]
        self.assertEqual(["_enter_icon_mode"], registers)

    # ── any-key dismiss ──────────────────────────────────────────────────

    def _armed(self, down=(), grace_passed=True, win_held=False):
        """A badge with the key-dismiss armed against a fake keyboard.

        Returns (popup, keys, tick, hidden): set keys[vk] to a GetAsyncKeyState
        value, call tick() to run one poll, read hidden for the result."""
        keys = {vk: 0x8000 for vk in down}
        p = FloatingPopup.__new__(FloatingPopup)
        p._dismiss_poll = None
        p._key_state = lambda vk: keys.get(vk, 0)
        p._icon_entered = 0.0 if grace_passed else popup_mod.time.time() + 60
        queued = []

        class _Root:
            def after(self, _ms, fn):
                queued.append(fn)
        p.root = _Root()
        hidden = []
        p._do_hide = lambda: hidden.append(True)
        orig = popup_mod._windows_key_held
        self.addCleanup(setattr, popup_mod, "_windows_key_held", orig)
        popup_mod._windows_key_held = lambda: win_held
        FloatingPopup._register_key_dismiss(p)

        def tick():
            if queued:
                queued.pop(0)()
        return p, keys, tick, hidden

    def test_enter_dismisses(self):
        # The reported case (2026-10-12): Enter after a dictation left the
        # badge up.
        p, keys, tick, hidden = self._armed()
        keys[0x0D] = 0x8000
        tick()
        self.assertEqual([True], hidden)

    def test_any_typing_key_dismisses(self):
        for vk in (0x20, 0x41, 0x08, 0x2E, 0x70, 0xBE):   # space, A, bksp, del, F1, .
            p, keys, tick, hidden = self._armed()
            keys[vk] = 0x8000
            tick()
            self.assertEqual([True], hidden, hex(vk))

    def test_a_tap_between_two_polls_still_dismisses(self):
        p, keys, tick, hidden = self._armed()
        keys[0x0D] = 0x0001        # up again, but pressed since the last read
        tick()
        self.assertEqual([True], hidden)

    def test_it_reads_key_state_and_hooks_nothing(self):
        # A low-level keyboard hook is what Windows removed silently, after
        # which no key dismissed the badge again.
        src = inspect.getsource(FloatingPopup._register_key_dismiss)
        self.assertNotIn("kb.hook(", src)
        self.assertNotIn("on_press_key", src)
        self.assertIn("_key_state", src)

    def test_nothing_pressed_keeps_polling(self):
        p, keys, tick, hidden = self._armed()
        for _ in range(5):
            tick()
        self.assertEqual([], hidden)
        self.assertIsNotNone(p._dismiss_poll)

    def test_unregister_stops_the_poll(self):
        p, keys, tick, hidden = self._armed()
        FloatingPopup._unregister_key_dismiss(p)
        keys[0x0D] = 0x8000
        tick()
        self.assertEqual([], hidden)

    def test_a_grace_window_guards_the_dismiss(self):
        self.assertLessEqual(
            popup_mod.KEY_DISMISS_GRACE_SECS, 0.4,
            "1.2s made the badge visibly ignore the first key the user pressed, "
            "which reads as stuck rather than as a confirmation")
        self.assertGreater(
            popup_mod.KEY_DISMISS_GRACE_SECS, 0.0,
            "some grace remains: our own injection's synthetic keystrokes are "
            "still landing as the badge is armed")
        p, keys, tick, hidden = self._armed(grace_passed=False)
        keys[0x20] = 0x8000
        tick()
        self.assertEqual([], hidden)

    def test_enter_skips_the_grace_window(self):
        # The app never sends a bare Enter, so Enter dismisses at once
        # (Ryan, 2026-10-26).
        p, keys, tick, hidden = self._armed(grace_passed=False)
        keys[0x0D] = 0x8000
        tick()
        self.assertEqual([True], hidden)

    def test_a_held_key_never_dismisses(self):
        # The hotkey's base key is still physically held when the badge
        # appears; only a key that goes down afterwards counts.
        p, keys, tick, hidden = self._armed(down=(0x56,))
        tick()
        tick()
        self.assertEqual([], hidden)
        keys[0x56] = 0             # released...
        tick()
        keys[0x56] = 0x8000        # ...and pressed again: that is the user
        tick()
        self.assertEqual([True], hidden)

    def test_a_modifier_alone_never_dismisses(self):
        # Alt is down by definition at badge time for an Alt+V hotkey, and
        # Shift held to capitalise is not the user dismissing anything.
        for vk in (0x10, 0x11, 0x12, 0xA0, 0xA4, 0x5B, 0x14):
            self.assertNotIn(vk, popup_mod._DISMISS_VKS, hex(vk))
            p, keys, tick, hidden = self._armed()
            keys[vk] = 0x8000
            tick()
            self.assertEqual([], hidden, hex(vk))

    def test_mouse_buttons_never_dismiss(self):
        # A click on the badge opens the panel instead.
        for vk in (0x01, 0x02, 0x04):
            self.assertNotIn(vk, popup_mod._DISMISS_VKS)

    def test_the_dismiss_can_be_turned_off(self):
        # Ryan asked for the behaviour AND a way to opt out of it.
        self.assertIn("self._dismiss_on_key",
                      inspect.getsource(FloatingPopup._enter_icon_mode))

    def test_the_grace_is_measured_from_the_badge_this_hook_belongs_to(self):
        # Captured at registration, not read live: a newer badge must not
        # extend an older poll's grace, and vice versa.
        self.assertIn("armed_at = self._icon_entered",
                      inspect.getsource(FloatingPopup._register_key_dismiss))

    # ── switching apps dismisses ─────────────────────────────────────────

    def test_switching_apps_hides_the_badge(self):
        p = self._popup()
        p._mode = "icon"
        p.root = object()
        hidden = []
        p._do_hide = lambda: hidden.append(True)
        p._foreground_is_target = lambda: False
        FloatingPopup._watch_target_foreground(p)
        self.assertEqual([True], hidden)

    def test_staying_in_the_target_app_keeps_the_badge(self):
        p = self._popup()
        p._mode = "icon"
        rearmed = []

        class _Root:
            def after(self, _ms, _fn):
                rearmed.append(True)
                return "tick"
        p.root = _Root()
        p._do_hide = lambda: self.fail("must not hide while still in the app")
        p._foreground_is_target = lambda: True
        FloatingPopup._watch_target_foreground(p)
        self.assertEqual([True], rearmed)

    def test_the_watch_stops_once_the_badge_is_gone(self):
        p = self._popup()
        p._mode = None
        p.root = object()
        p._do_hide = lambda: self.fail("nothing to hide")
        p._foreground_is_target = lambda: False
        FloatingPopup._watch_target_foreground(p)   # must simply return

    def test_foreground_check_fails_open(self):
        # A Win32 hiccup must never yank the badge away mid-read.
        p = FloatingPopup.__new__(FloatingPopup)
        p._target_hwnd = 0
        self.assertTrue(FloatingPopup._foreground_is_target(p),
                        "no captured target -> cannot judge -> keep showing")

    def test_the_popups_own_window_counts_as_ours(self):
        # winfo_id() is a CHILD window on Windows; both handles must be in the
        # 'ours' set or clicking the badge would dismiss it.
        src = inspect.getsource(FloatingPopup._foreground_is_target)
        self.assertIn("self._popup_hwnd", src)
        self.assertIn("self._top_hwnd()", src)

    def test_hiding_stops_the_watch(self):
        self.assertIn("_stop_foreground_watch",
                      inspect.getsource(FloatingPopup._do_hide))

    def test_a_failed_injection_badge_does_not_follow_the_user_away(self):
        # "⚠ Not inserted" is the one badge worth reading after switching apps.
        src = inspect.getsource(FloatingPopup._enter_icon_mode)
        start = src.index("_inserted_ok")
        self.assertIn("_stop_foreground_watch", src[start:])


class ScreenshotKeepsBadgeTests(unittest.TestCase):
    """Screenshotting the badge must not dismiss it. Whether it then shows in
    the capture is the Hide Popup in Screenshots setting's job alone."""

    def _armed(self, win_held=False):
        return KeyDismissTests._armed(self, win_held=win_held)

    def test_print_screen_never_dismisses(self):
        self.assertNotIn(0x2C, popup_mod._DISMISS_VKS)
        p, keys, tick, hidden = self._armed()
        keys[0x2C] = 0x8000
        tick()
        self.assertEqual([], hidden)

    def test_win_shift_s_never_dismisses(self):
        # The S of Win+Shift+S arrives while the Windows key is held.
        p, keys, tick, hidden = self._armed(win_held=True)
        keys[0x53] = 0x8000
        tick()
        self.assertEqual([], hidden)

    def _popup_with_foreground(self, fg, exe):
        p = FloatingPopup.__new__(FloatingPopup)
        p._target_hwnd, p._popup_hwnd = 100, 200
        p._top_hwnd = lambda: 201
        orig_fg = popup_mod.ctypes.windll.user32.GetForegroundWindow
        self.addCleanup(setattr, popup_mod.ctypes.windll.user32,
                        "GetForegroundWindow", orig_fg)
        popup_mod.ctypes.windll.user32.GetForegroundWindow = lambda: fg
        import injector
        self.addCleanup(setattr, injector, "_get_fg_exe", injector._get_fg_exe)
        injector._get_fg_exe = lambda: exe
        return p

    def test_the_snipping_overlay_is_not_leaving_the_app(self):
        p = self._popup_with_foreground(555, "ScreenClippingHost.exe")
        self.assertTrue(p._foreground_is_target())

    def test_a_real_app_switch_still_dismisses(self):
        p = self._popup_with_foreground(555, "chrome.exe")
        self.assertFalse(p._foreground_is_target())


if __name__ == "__main__":
    unittest.main()
