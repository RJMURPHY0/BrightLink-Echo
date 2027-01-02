"""
BrightLink Echo, Main application window.

Dashboard: Home / Hotkey / History tabs.
Dark theme with rounded-corner cards via Canvas.
"""

import brand
from glass import GLASS_ALPHA
import bisect
import json
import threading
import time
import weakref
import app_search
import tkinter as tk
import tkinter.font as tkfont
import bookmark_tabs
import word_fixes
from latest_worker import LatestWorker
import ui_render
import snapshot_cover
from datetime import date as _date, datetime, timedelta
from typing import Callable, Optional
import ctypes

try:
    from app_icons import (get_app_icon, get_brand_icon, get_site_icon,
                           get_monogram_icon, get_fallback_icon,
                           is_local_exe_path)
except Exception:
    is_local_exe_path = lambda *a, **k: False  # noqa: E731
    get_app_icon = lambda *a, **k: None        # noqa: E731
    get_brand_icon = lambda *a, **k: None      # noqa: E731
    get_site_icon = lambda *a, **k: None       # noqa: E731
    get_monogram_icon = lambda *a, **k: None   # noqa: E731
    get_fallback_icon = lambda *a, **k: None   # noqa: E731

# ── Dark colour palette ───────────────────────────────────────────────────────
C = {
    "bg":            "#0d0d0d",   # near-black window background
    "surface":       "#1a1a1a",   # card surface
    "surface_hover": "#242424",   # card hover / active
    "input_bg":      "#141414",   # entry fields
    "text":          "#ffffff",   # primary text
    "subtext":       "#777777",   # secondary / hint text
    "accent":        "#f39200",   # FTC orange
    "accent_hover":  "#e08200",   # darker orange
    "accent_dim":    "#3d2600",   # very muted orange (badge bg)
    "error":         "#ff5555",
    "success":       "#4ade80",
    "divider":       "#1f1f1f",   # hairline separator
    "border":        "#2d2d2d",   # card border
    "scrollbar":     "#2d2d2d",
    "window_edge":   "#555555",   # Win11 window border — subtle but visible on a dark desktop
}

WINDOW_W = 420
# Home's natural height at _GAP_DEFAULTS (measured 663, pinned by
# tests/test_app_window_sizing) plus a few px under the words bar. The v1.6.90
# design at 680 actually needed ~703 and clipped; trimming the gaps (22 above
# and 34 below the logo, mostly) is what fits it. The Hotkey tab scrolls its
# last few px on its ScrollPane, like Settings.
DASH_H   = 670
# Bump when the dashboard's natural height changes, so sizes saved against the
# old layout are brought to the new one once (_migrate_window_sizes). Rev 1 was
# the v1.6.91 compact layout (568); rev 2 restores the v1.6.90 design.
_WINDOW_LAYOUT_REV = 2

# ── Dashboard spacing ─────────────────────────────────────────────────────────
# Every vertical gap in the dashboard chrome and on Home, by name, in px. The
# defaults are the v1.6.90 design with its dead space trimmed (the logo had 22
# above and 22 below it, plus 12 more before the search bar). The super admin
# drags these in the app (footer: Spacing) and the result is pushed to
# app_settings["dashboard_gaps"], which every install applies on launch.
# DASH_H is the natural height at these defaults; a changed gap moves the
# window height by the same amount (_natural_dash_h), so nothing clips and no
# empty band appears.
_GAP_DEFAULTS = {
    "logo_top": 14,        # window top -> logo
    "logo_search": 20,     # logo -> search bar
    "search_line": 10,     # search bar -> separation line
    "line_tabs": 8,        # separation line -> tabs
    "tabs_content": 8,     # tabs -> first card
    "status_impact": 14,   # status card -> "Your impact"
    "impact_cards": 6,     # "Your impact" -> words bar
    "cards_words": 8,      # words bar -> the three cards
    "footer": 8,           # footer padding, above and below
}
_GAP_MIN, _GAP_MAX = 0, 60

# Resizable-window bounds. Content reflows down to MIN_W; anything narrower
# would clip the impact cards and the hotkey pills.
MIN_W = 400
MIN_H = 520

# The account whose resizes become the shipped install default (pushed to the
# app_settings table; every fresh install reads it once at first sign-in).
SUPER_ADMIN_EMAIL = "ryan.murphy@ftc-ss.com"

# Impact card box height — must fit icon, caption, value and sub-label with
# the reference's breathing room; the layout draws against this constant.
_IMPACT_CARD_H = 148

# The impact breakdown panel has no height constant on purpose: it is measured
# from the block it replaces (the three cards plus the words bar) at open time,
# so a breakdown never changes the window's height. Each drawer lays itself out
# against that measurement — see _panel_h().
# Panel-only tones. C["border"] (#2d2d2d) is a hairline colour — as TEXT on the
# card surface it is effectively invisible, and as an empty bar track it reads
# as a missing element rather than an empty one.
_PANEL_TRACK = "#333333"
_PANEL_DIM = "#5a5a5a"
# Baseline of the panel's headline figure (and of the calendar's month picker,
# which occupies the same row). Far enough below the icon/caption line that the
# number is not crowded by the glyph above it.
_PANEL_VALUE_Y = 50

# How long the "Signing you in…" splash waits before falling back to the login
# form. A cold boot (app launched by the logon task before DHCP/DNS are up)
# needs far longer than the old 6s: the lazy supabase import alone can take
# seconds, then DNS, TLS and a token refresh. The reveal is ALSO suppressed
# while an attempt is still in flight (see _reveal_login_if_pending), so this
# is a floor, not a deadline — and a "Sign in manually" escape appears early so
# nobody is ever trapped watching dots.
_SIGNIN_GRACE_MS = 20000
_SIGNIN_ESCAPE_MS = 7000
# Sign-in hand-over: the picture of the sign-in page stays up until the
# dashboard behind it reads the same _COVER_STABLE_READS times in a row,
# _COVER_POLL_MS apart, and never longer than _COVER_MAX_MS in all.
_COVER_POLL_MS = 35
_COVER_STABLE_READS = 3
_COVER_MAX_MS = 1500
# A page change (tab, gear, library page) is covered the same way, read more
# often (a read is ~5-10ms since the BitBlt switch). The cap is only a safety
# net (the reads end it ~50ms after the last paint): at 600ms a slow moment on
# a busy PC dropped the cover over a half-drawn page, which IS the glitch.
_PAGE_COVER_POLL_MS = 10
_PAGE_COVER_MAX_MS = _COVER_MAX_MS
# Scrolling a page of widgets runs behind the same cover, refreshed once per
# scroll step with the finished frame (_scroll_step). It is handed to the
# page-change watch this long after the last step, which drops it once the
# window stops changing.
_SCROLL_COVER_END_MS = 60


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


_idle_api = None


def _input_idle_ms() -> int:
    """Milliseconds since the last mouse or keyboard input anywhere, or 0
    when it cannot be read (so the caller treats the person as busy). A
    private WinDLL: argtypes on the shared ctypes.windll leak everywhere."""
    global _idle_api
    try:
        if _idle_api is None:
            u32 = ctypes.WinDLL("user32")
            k32 = ctypes.WinDLL("kernel32")
            u32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
            k32.GetTickCount.restype = ctypes.c_uint
            _idle_api = (u32, k32)
        u32, k32 = _idle_api
        info = _LASTINPUTINFO(ctypes.sizeof(_LASTINPUTINFO), 0)
        if not u32.GetLastInputInfo(ctypes.byref(info)):
            return 0
        return (k32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
    except Exception:
        return 0


# ── Multi-monitor geometry ────────────────────────────────────────────────────
# winfo_screenwidth()/winfo_screenheight() report the PRIMARY display only, so
# every popup clamp and every window recentre built on them dragged the thing
# back onto the main monitor whenever the app was sitting on a second screen
# (the "Today" dropdown opening on another display). Ask Windows which monitor
# the widget is actually on instead.

class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", _RECT),
                ("rcWork", _RECT), ("dwFlags", ctypes.c_ulong)]


_MONITOR_DEFAULTTONEAREST = 2

# user32 on a PRIVATE WinDLL instance. ctypes.windll is CACHED: windll.user32
# is one object shared by every module in the process, so pinning argtypes on
# its functions rewrites the signature for every other caller too. This module
# doing exactly that (v1.6.51) is what sent every popup to the main display:
# GetMonitorInfoW was pinned to THIS module's _MONITORINFO class, so popup.py's
# call with its own struct raised ArgumentError, was swallowed, and fell back
# to the primary screen. ctypes.WinDLL() builds a fresh instance with its own
# function objects, so these signatures are invisible outside this module.
_U32 = None


def _user32():
    global _U32
    if _U32 is None:
        u32 = ctypes.WinDLL("user32")
        u32.MonitorFromWindow.restype = ctypes.c_void_p
        u32.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        u32.GetMonitorInfoW.restype = ctypes.c_int
        u32.GetMonitorInfoW.argtypes = [ctypes.c_void_p,
                                        ctypes.POINTER(_MONITORINFO)]
        u32.GetForegroundWindow.restype = ctypes.c_void_p
        u32.GetAncestor.restype = ctypes.c_void_p
        u32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        _U32 = u32
    return _U32


def _monitor_work_area(widget) -> tuple:
    """(left, top, right, bottom) of the work area of the monitor *widget* is
    on — taskbar excluded, and in virtual-screen coordinates, so `left`/`top`
    are negative on a monitor placed left of or above the primary."""
    try:
        u32 = _user32()
        mon = u32.MonitorFromWindow(ctypes.c_void_p(widget.winfo_id()),
                                    _MONITOR_DEFAULTTONEAREST)
        if mon:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if u32.GetMonitorInfoW(ctypes.c_void_p(mon), ctypes.byref(info)):
                r = info.rcWork
                if r.right > r.left and r.bottom > r.top:
                    return (r.left, r.top, r.right, r.bottom)
    except Exception:
        pass
    try:
        return (0, 0, widget.winfo_screenwidth(), widget.winfo_screenheight())
    except Exception:
        return (0, 0, 1920, 1080)


def show_toast(root: tk.Misc, message: str, duration_ms: int = 5000) -> None:
    """Transient bottom-right notification that never takes focus.
    Must be called on the tkinter main thread."""
    toast = tk.Toplevel(root)
    toast.overrideredirect(True)
    toast.attributes("-topmost", True)
    toast.attributes("-alpha", 0.0)
    toast.configure(bg=C["accent"])  # 1px accent border via padding frame

    inner = tk.Frame(toast, bg=C["surface"])
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    tk.Label(
        inner, text=message,
        fg=C["text"], bg=C["surface"],
        font=("Segoe UI", 10), padx=18, pady=12,
    ).pack()

    toast.update_idletasks()
    w, h = toast.winfo_reqwidth(), toast.winfo_reqheight()
    # Bottom-right of the monitor the APP is on, above the taskbar — anchoring
    # to the primary display put the toast on another screen entirely whenever
    # the window had been dragged to a second monitor.
    _l, _t, _r, _b = _monitor_work_area(root)
    x = _r - w - 16
    y = _b - h - 16
    toast.geometry(f"{w}x{h}+{x}+{y}")

    # Borderless Toplevels get square corners by default, so the toast needs the
    # same DWM treatment as the floating popup or it reads as a different app.
    # Must run after update_idletasks()/geometry(): before the window is realised
    # GetAncestor(GA_ROOT) resolves to the wrong handle and the call is a silent
    # no-op that still returns S_OK. Imported lazily because popup.py pulls
    # _rr/RoundedButton from this module — a module-level import closes the cycle.
    toast.update_idletasks()
    try:
        from popup import _apply_popup_corners
        _apply_popup_corners(toast.winfo_id())
    except Exception:
        pass

    def _fade(alpha: float, step: float):
        try:
            alpha = max(0.0, min(GLASS_ALPHA, alpha + step))
            toast.attributes("-alpha", alpha)
            if step > 0 and alpha < GLASS_ALPHA:
                toast.after(25, _fade, alpha, step)
            elif step < 0:
                if alpha > 0.0:
                    toast.after(25, _fade, alpha, step)
                else:
                    toast.destroy()
        except tk.TclError:
            pass  # root died mid-animation

    _fade(0.0, 0.1)
    toast.after(duration_ms, lambda: _fade(1.0, -0.1))
    toast.bind("<Button-1>", lambda _e: toast.destroy())


def show_action_toast(root: tk.Misc, message: str, button_text: str,
                      on_click: Callable[[], None],
                      duration_ms: int = 30000) -> None:
    """show_toast with one action button and an × to dismiss. The button runs
    on_click and closes the toast. Must be called on the tkinter main thread."""
    toast = tk.Toplevel(root)
    toast.overrideredirect(True)
    toast.attributes("-topmost", True)
    toast.configure(bg=C["accent"])

    inner = tk.Frame(toast, bg=C["surface"])
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    row = tk.Frame(inner, bg=C["surface"])
    row.pack(padx=(18, 10), pady=12)
    tk.Label(row, text=message, fg=C["text"], bg=C["surface"],
             font=("Segoe UI", 10), justify="left").pack(side="left")

    def _close():
        try:
            toast.destroy()
        except tk.TclError:
            pass

    def _act():
        _close()
        on_click()

    RoundedButton(row, text=button_text, command=_act, fill=C["accent"],
                  fg="#ffffff", font=("Segoe UI", 10, "bold"),
                  bg=C["surface"]).pack(side="left", padx=(14, 6))
    close = tk.Label(row, text="×", fg=C["subtext"], bg=C["surface"],
                     font=("Segoe UI", 13), cursor="hand2")
    close.pack(side="left")
    close.bind("<Button-1>", lambda _e: _close())

    toast.update_idletasks()
    w, h = toast.winfo_reqwidth(), toast.winfo_reqheight()
    _l, _t, _r, _b = _monitor_work_area(root)
    toast.geometry(f"{w}x{h}+{_r - w - 16}+{_b - h - 16}")
    toast.update_idletasks()
    try:
        from popup import _apply_popup_corners
        _apply_popup_corners(toast.winfo_id())
    except Exception:
        pass
    toast.after(duration_ms, _close)


# ── Blit-free scroll pane ─────────────────────────────────────────────────────

class ScrollPane(tk.Frame):
    """Vertically scrollable widget pane that scrolls by MOVING the content
    frame with place() — never by canvas pixel-blit.

    Replaces the Canvas + create_window pattern for the Settings/Hotkey tabs.
    A tk.Canvas scrolls by bit-copying its own pixels, and the cards inside
    those tabs are real child HWNDs: every blit could stamp a stale copy of
    a card into a region Windows then considered valid (the duplicated-card
    ghost). Moving a child window makes Windows track the vacated and newly
    uncovered regions itself. It still copies the moved frame's pixels, and
    Tk draws the uncovered strip on a later pass of its event loop, so a
    step taken before that paint lands carries half-drawn cards along (the
    scroll glitch, 2026-11-02). Never scroll one directly: every step goes
    through AppWindow._scroll_step, which paints at once and shows the
    finished frame through the scroll cover.

    Duck-types the slice of the Canvas scroll API the shared wheel /
    scrollbar / scrollregion machinery drives (yview, yview_moveto,
    cget("scrollregion"), bbox, configure) so callers don't care which
    surface they're scrolling. Build content into `.content`.
    """

    def __init__(self, parent, bg, stepper=None):
        super().__init__(parent, bg=bg)
        self.content = tk.Frame(self, bg=bg)
        self._top = 0.0
        self._yscrollcommand = None
        # AppWindow._scroll_step: a move this pane makes itself (the content
        # shrank under a scrolled page) goes through it too.
        self.stepper = stepper
        self._last_h = None
        # relwidth=1.0 keeps the content exactly viewport-wide (the old
        # itemconfigure(width=e.width) sync); height follows reqheight.
        self.content.place(x=0, y=0, relwidth=1.0)
        # Content growth (cards packing in, wraplength reflow) and viewport
        # resizes both re-clamp the offset and refresh the scrollbar.
        self.content.bind("<Configure>", lambda _e: self._refresh(), add="+")
        self.bind("<Configure>", lambda _e: self._refresh(), add="+")

    def _content_h(self) -> float:
        try:
            return max(float(self.content.winfo_reqheight()), 1.0)
        except tk.TclError:
            return 1.0

    def _view_h(self) -> float:
        try:
            return max(float(self.winfo_height()), 1.0)
        except tk.TclError:
            return 1.0

    def _max_top(self) -> float:
        return max(self._content_h() - self._view_h(), 0.0)

    def _refresh(self) -> None:
        h = self._view_h()
        resized, self._last_h = h != self._last_h, h
        top = max(0.0, min(self._max_top(), self._top))
        if self.stepper is not None and not resized and abs(top - self._top) >= 0.5:
            # The content shrank under a scrolled page (a card collapsed, a
            # search hid rows): the clamp moves the cards, so it is a scroll
            # step like any other. A window resize keeps the plain path: the
            # whole window redraws then anyway.
            self.stepper(self, lambda: self._apply(top))
        else:
            self._apply(self._top)

    def _apply(self, top: float) -> None:
        self._top = max(0.0, min(self._max_top(), float(top)))
        try:
            self.content.place_configure(y=-int(round(self._top)))
        except tk.TclError:
            return
        if self._yscrollcommand is not None:
            h = self._content_h()
            try:
                self._yscrollcommand(
                    self._top / h, min(1.0, (self._top + self._view_h()) / h))
            except tk.TclError:
                pass

    # ── Canvas-compatible scroll API ─────────────────────────────────────────
    def yview(self, *args):
        if not args:
            h = self._content_h()
            return (self._top / h, min(1.0, (self._top + self._view_h()) / h))
        if args[0] == "moveto":
            self._apply(float(args[1]) * self._content_h())
        elif args[0] == "scroll":
            n = int(float(args[1]))
            unit = 30.0 if str(args[2]).startswith("unit") else self._view_h()
            self._apply(self._top + n * unit)
        return None

    def yview_moveto(self, fraction) -> None:
        self._apply(float(fraction) * self._content_h())

    def bbox(self, _tag=None):
        return (0, 0, int(self.winfo_width()), int(self._content_h()))

    def cget(self, key):
        if key == "scrollregion":
            return f"0 0 {int(self.winfo_width())} {int(self._content_h())}"
        return super().cget(key)

    def configure(self, cnf=None, **kw):
        # scrollregion is self-measured; accepting the kw keeps
        # _queue_scrollregion_sync working unchanged on both surface kinds.
        refresh = kw.pop("scrollregion", None) is not None
        cmd = kw.pop("yscrollcommand", None)
        if cmd is not None:
            self._yscrollcommand = cmd
            refresh = True
        result = super().configure(cnf, **kw) if (cnf is not None or kw) else None
        if refresh:
            self._refresh()
        return result


# ── Modern scrollbar ──────────────────────────────────────────────────────────

class ModernScrollbar(tk.Canvas):
    """Thin, rounded, light-grey scrollbar that syncs with a Canvas/Text yview.

    Replaces tk.Scrollbar (which renders as a chunky white/native box on
    Windows) with a clean grey thumb like the FTC Contacts scrollbars —
    clearly visible, comfortable width, no arrow buttons or native chrome.
    Drop-in: pass the scrolled widget's ``yview`` as ``command`` and set the
    widget's ``yscrollcommand`` to this scrollbar's ``set``."""

    WIDTH = 12
    THUMB = "#4a4a4a"        # light grey, clearly visible on the near-black bg
    THUMB_HOVER = "#5f5f5f"

    def __init__(self, parent, command, track=None, **kw):
        super().__init__(parent, width=self.WIDTH, bg=track or C["bg"],
                         highlightthickness=0, bd=0, takefocus=0, **kw)
        self._command = command      # the scrolled widget's yview
        self._first = 0.0
        self._last = 1.0
        self._hover = False
        self._drag_dy = 0
        # Keep three persistent canvas items instead of deleting/recreating the
        # thumb on every animated yview update.  At 60+ updates/second the old
        # implementation generated avoidable Tcl object churn.
        self._thumb_top = self.create_oval(0, 0, 0, 0, outline="", state="hidden")
        self._thumb_mid = self.create_rectangle(0, 0, 0, 0, outline="", state="hidden")
        self._thumb_bottom = self.create_oval(0, 0, 0, 0, outline="", state="hidden")
        self.bind("<Configure>", lambda _e: self._redraw())
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)

    def set(self, first, last):
        # Called by the scrolled widget via yscrollcommand.
        self._first, self._last = float(first), float(last)
        self._redraw()

    def _set_hover(self, v):
        self._hover = v
        self._redraw()

    def _thumb_bounds(self):
        h = self.winfo_height()
        return self._first * h, self._last * h

    def _redraw(self):
        # Fully visible content → no thumb (nothing to scroll)
        if self._first <= 0.0 and self._last >= 1.0:
            for item in (self._thumb_top, self._thumb_mid, self._thumb_bottom):
                self.itemconfigure(item, state="hidden")
            return
        w = self.winfo_width()
        pad = 2
        y0, y1 = self._thumb_bounds()
        y0 += pad
        y1 -= pad
        if y1 - y0 < 16:                       # keep a grabbable minimum
            y1 = y0 + 16
        r = (w - 2 * pad) / 2
        color = self.THUMB_HOVER if self._hover else self.THUMB
        items = (self._thumb_top, self._thumb_mid, self._thumb_bottom)
        self.coords(self._thumb_top, pad, y0, w - pad, y0 + 2 * r)
        self.coords(self._thumb_mid, pad, y0 + r, w - pad, y1 - r)
        self.coords(self._thumb_bottom, pad, y1 - 2 * r, w - pad, y1)
        for item in items:
            self.itemconfigure(item, fill=color, state="normal")

    def _round_rect(self, x0, y0, x1, y1, r, **kw):
        r = max(0, min(r, (y1 - y0) / 2))
        self.create_oval(x0, y0, x1, y0 + 2 * r, outline="", **kw)
        self.create_oval(x0, y1 - 2 * r, x1, y1, outline="", **kw)
        self.create_rectangle(x0, y0 + r, x1, y1 - r, outline="", **kw)

    def _on_press(self, e):
        y0, y1 = self._thumb_bounds()
        if y0 <= e.y <= y1:
            self._drag_dy = e.y - y0            # grab offset within the thumb
        else:
            # Click on the track → center the thumb on the cursor and jump
            h = max(self.winfo_height(), 1)
            span = y1 - y0
            self._command("moveto", max(0.0, min(1.0, (e.y - span / 2) / h)))
            self._drag_dy = span / 2

    def _on_drag(self, e):
        h = max(self.winfo_height(), 1)
        self._command("moveto", max(0.0, min(1.0, (e.y - self._drag_dy) / h)))


# ── Pill toggle widget ────────────────────────────────────────────────────────

class TogglePill(tk.Frame):
    """Capsule-shaped boolean toggle. FTC orange when ON, border-grey when OFF."""
    W, H = 48, 28

    def __init__(self, parent, value: bool = False, command=None, **kw):
        bg = kw.pop("bg", C["surface"])
        super().__init__(parent, bg=bg, width=self.W, height=self.H)
        self._value = bool(value)
        self._cmd   = command
        self._cv    = tk.Canvas(
            self, width=self.W, height=self.H,
            bg=bg, highlightthickness=0, cursor="hand2",
        )
        self._cv.pack()
        self._cv.bind("<Button-1>", lambda _e: self.toggle())
        self.bind("<Button-1>",     lambda _e: self.toggle())
        self._draw()

    def _draw(self):
        self._cv.delete("all")
        # PIL-rendered pill (anti-aliased, cached) — canvas ovals have hard
        # jagged edges because tk.Canvas can't anti-alias.
        photo = None
        try:
            import ui_render
            photo = ui_render.toggle_pill(
                self._cv, self._value, self.W, self.H,
                accent=C["accent"], off_track=C["border"],
                dot=C["text"], bg=self._cv.cget("bg"))
        except Exception:
            photo = None
        if photo is not None:
            self._cv.create_image(0, 0, image=photo, anchor="nw")
            return
        track = C["accent"] if self._value else C["border"]
        r = self.H // 2
        # True pill: filled rect + two semicircle caps
        self._cv.create_rectangle(r, 0, self.W - r, self.H, fill=track, outline="")
        self._cv.create_oval(0, 0, self.H, self.H, fill=track, outline="")
        self._cv.create_oval(self.W - self.H, 0, self.W, self.H, fill=track, outline="")
        # Dot
        m = 3
        d = self.H - m * 2
        tx = self.W - m - d if self._value else m
        self._cv.create_oval(tx, m, tx + d, self.H - m, fill=C["text"], outline="")

    def get(self) -> bool:
        return self._value

    def set(self, v: bool):
        self._value = bool(v)
        self._draw()

    def toggle(self):
        self._value = not self._value
        self._draw()
        if self._cmd:
            self._cmd(self._value)


# ── Rounded card helper ───────────────────────────────────────────────────────

def _is_weekend_date(d) -> bool:
    return d.weekday() >= 5


def _rr(canvas, x1, y1, x2, y2, r, **kw):
    """Draw a smooth rounded rectangle on a Canvas."""
    pts = (
        x1+r, y1,   x2-r, y1,   x2,   y1,
        x2,   y1+r, x2,   y2-r, x2,   y2,
        x2-r, y2,   x1+r, y2,   x1,   y2,
        x1,   y2-r, x1,   y1+r, x1,   y1,
    )
    return canvas.create_polygon(pts, smooth=True, **kw)


class Dropdown(tk.Canvas):
    """Dark, rounded select control.

    tk.OptionMenu posts a NATIVE Win32 menu: on Windows it ignores the bg/fg
    you configure and renders as a white box with a black border, which is what
    the words-range, microphone and popup-position selectors all looked like
    against this app's near-black UI. This draws the closed control itself and
    posts an overrideredirect Toplevel for the list, so the whole thing obeys
    the house palette and can carry a tick on the current value.

    Behaves like the OptionMenu it replaces: a StringVar holds the visible
    label, so existing trace_add() handlers keep working unchanged."""

    _PAD_X = 10
    _CHEV_W = 16
    # Every live control, so a page change can close whatever list is open
    # (close_all). Weak, so a destroyed page's controls simply drop out.
    _live = weakref.WeakSet()

    @classmethod
    def close_all(cls) -> None:
        for dd in list(cls._live):
            if dd._menu is not None:
                try:
                    dd.close()
                except tk.TclError:
                    pass

    def __init__(self, parent, variable: tk.StringVar, values,
                 bg=None, font=("Segoe UI", 10, "bold"), width=None,
                 on_change=None):
        Dropdown._live.add(self)
        self._bg = bg or C["surface"]
        self._font_spec = font
        self._values = list(values)
        self._var = variable
        self._on_change = on_change
        self._menu = None
        self._menu_cv = None
        self._fg_watch = None
        self._menu_h = 0
        self._menu_scroll = 0
        self._menu_max_scroll = 0
        self._menu_hover = None
        self._menu_geom = (28, 6, 0)
        self._hover = False
        self._font = tkfont.Font(family=font[0], size=font[1],
                                 weight=font[2] if len(font) > 2 else "normal")
        w = width or self._natural_width()
        super().__init__(parent, bg=self._bg, highlightthickness=0, bd=0,
                         width=w, height=28, cursor="hand2")
        # "break" so the click that OPENS the list is not also seen by the
        # dismiss handler on the toplevel, which would shut it again instantly.
        self.bind("<Button-1>", lambda _e: (self.toggle(), "break")[1])
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<Configure>", lambda _e: self._paint())
        # Bound ONCE, for the life of the control, and a no-op while the list
        # is closed. The old code bound on open and unbound on close, but
        # Tkinter's unbind(sequence, funcid) drops EVERY binding for that
        # sequence on Python < 3.12 — so closing a dropdown silently deleted
        # unrelated toplevel click handlers (the dismiss-anywhere on the impact
        # breakdown), and CI builds on 3.11.
        try:
            self.winfo_toplevel().bind("<Button-1>", self._on_toplevel_click,
                                       add="+")
        except tk.TclError:
            pass
        self._trace = variable.trace_add("write", lambda *_a: self._paint())
        self._paint()

    def _on_toplevel_click(self, _e=None) -> None:
        """Any click elsewhere in the window dismisses an open list."""
        if self._menu is None:
            return
        try:
            self.close()
        except tk.TclError:
            pass

    def _foreground_is_ours(self) -> bool:
        """True while the app (or the open list itself) is the OS foreground.

        The list is a -topmost overrideredirect window: when the user clicks
        another application the rest of the app goes behind it, but a topmost
        window with no dismiss-on-deactivate just orphans on top of whatever
        they switched to. GetForegroundWindow is the arbiter. winfo_id() is a
        CHILD window on Windows, so resolve the real top-level via GA_ROOT (the
        gotcha popup._top_hwnd documents) before comparing. Fails OPEN — a Win32
        hiccup must never close a list the user is mid-way through reading."""
        try:
            u32 = _user32()
            fg = u32.GetForegroundWindow()
            if not fg:
                return True
            GA_ROOT = 2
            for w in (self.winfo_toplevel(), self._menu):
                if w is None:
                    continue
                try:
                    root = u32.GetAncestor(ctypes.c_void_p(w.winfo_id()),
                                           GA_ROOT)
                except tk.TclError:
                    continue
                if root and int(root) == int(fg):
                    return True
            return False
        except Exception:
            return True

    def _watch_foreground(self) -> None:
        """While the list is open, close it the moment the app is no longer the
        foreground window (switched apps, minimised, Alt-Tabbed)."""
        self._fg_watch = None
        if self._menu is None:
            return
        if not self._foreground_is_ours():
            try:
                self.close()
            except tk.TclError:
                pass
            return
        try:
            self._fg_watch = self.after(150, self._watch_foreground)
        except tk.TclError:
            self._fg_watch = None

    def _natural_width(self) -> int:
        widest = max((self._font.measure(v) for v in self._values), default=60)
        return widest + self._PAD_X * 2 + self._CHEV_W

    def _set_hover(self, on: bool) -> None:
        self._hover = on
        self._paint()

    def _paint(self) -> None:
        w = self.winfo_width() or int(self["width"])
        h = int(self["height"])
        self.delete("all")
        fill = C["surface_hover"] if (self._hover or self._menu) else self._bg
        img = None
        try:
            import ui_render
            img = ui_render.round_rect(self, w, h, 8, fill,
                                       C["accent"] if self._menu else C["border"],
                                       1, self._bg)
        except Exception:
            img = None
        if img is not None:
            self._bg_img = img
            self.create_image(0, 0, image=img, anchor="nw")
        else:
            _rr(self, 0, 0, w - 1, h - 1, 8, fill=fill, outline=C["border"])
        self.create_text(self._PAD_X, h // 2, text=self._var.get(), anchor="w",
                         fill=C["text"], font=self._font_spec)
        # Chevron — two strokes, so it stays crisp at any DPI.
        # Points the way the list opens: up when it rises over the control.
        cx = w - self._PAD_X - 5
        cy = h // 2 - 1
        col = C["accent"] if (self._hover or self._menu) else C["subtext"]
        if self._chevron_up():
            cy += 1
            self.create_line(cx - 4, cy + 1, cx, cy - 3, fill=col, width=1.6,
                             capstyle="round")
            self.create_line(cx, cy - 3, cx + 4, cy + 1, fill=col, width=1.6,
                             capstyle="round")
        else:
            self.create_line(cx - 4, cy - 1, cx, cy + 3, fill=col, width=1.6,
                             capstyle="round")
            self.create_line(cx, cy + 3, cx + 4, cy - 1, fill=col, width=1.6,
                             capstyle="round")

    def _chevron_up(self) -> bool:
        return False

    def toggle(self) -> None:
        if self._menu is not None:
            self.close()
        else:
            self.open()

    def open(self) -> None:
        if self._menu is not None:
            return
        row_h = 28
        pad = 6
        w = max(self.winfo_width(), self._natural_width())
        # Clamp against the monitor THIS control is on, not the primary display
        # — winfo_screenwidth/height are primary-only, so on a second screen the
        # old clamp posted the list back over on the main monitor.
        mon_l, mon_t, mon_r, mon_b = _monitor_work_area(self)
        screen_w = mon_r - mon_l
        screen_h = mon_b - mon_t
        w = min(w, screen_w - 24)
        full_h = row_h * len(self._values) + pad * 2
        # The mic list can run to twenty devices. Cap the popup at what the
        # screen can show and scroll inside it rather than posting a list that
        # runs off the bottom of the display.
        h = min(full_h, max(row_h * 4 + pad * 2, screen_h - 120))
        top = tk.Toplevel(self)
        top.overrideredirect(True)
        top.configure(bg=C["surface"])
        try:
            top.attributes("-topmost", True)
        except tk.TclError:
            pass
        x = self.winfo_rootx()
        y = self.winfo_rooty() + self.winfo_height() + 4
        # Flip above the control when the list would fall off the screen, then
        # clamp — a flipped tall list can overshoot the top edge just as easily.
        if y + h > mon_b - 8:
            y = self.winfo_rooty() - h - 4
        y = max(mon_t + 8, min(y, mon_b - h - 8))
        x = max(mon_l + 8, min(x, mon_r - w - 8))
        top.geometry(f"{w}x{h}+{x}+{y}")
        cv = tk.Canvas(top, bg=C["surface"], highlightthickness=0, bd=0,
                       width=w, height=h)
        cv.pack(fill="both", expand=True)
        self._menu = top
        self._menu_cv = cv
        self._menu_geom = (row_h, pad, w)
        self._menu_h = h
        self._menu_max_scroll = max(0, full_h - h)
        self._menu_scroll = 0
        self._menu_hover = None
        self._paint_menu()
        cv.bind("<Motion>", self._on_menu_motion)
        cv.bind("<Leave>", lambda _e: self._set_menu_hover(None))
        cv.bind("<Button-1>", self._on_menu_click)
        cv.bind("<MouseWheel>", self._on_menu_wheel)
        top.bind("<Escape>", lambda _e: self.close())
        # (Dismiss-on-click-elsewhere is the permanent toplevel binding set up
        # in __init__ — see _on_toplevel_click.)
        # Same DWM rounding as the floating popup and the toast — must run
        # after update_idletasks()/geometry() or GetAncestor resolves the wrong
        # handle and the call silently does nothing.
        try:
            from popup import _apply_popup_corners
            top.update_idletasks()
            _apply_popup_corners(top.winfo_id())
        except Exception:
            pass
        # Close the list as soon as the app loses foreground — a -topmost list
        # otherwise floats over whatever window the user switches to.
        self._watch_foreground()
        self._paint()

    def _paint_menu(self) -> None:
        cv = getattr(self, "_menu_cv", None)
        if cv is None:
            return
        row_h, pad, w = self._menu_geom
        cv.delete("all")
        h = self._menu_h
        scroll = self._menu_scroll
        img = None
        try:
            import ui_render
            img = ui_render.round_rect(cv, w, h, 8, C["surface"],
                                       C["border"], 1, C["surface"])
        except Exception:
            img = None
        if img is not None:
            self._menu_img = img
            cv.create_image(0, 0, image=img, anchor="nw")
        else:
            _rr(cv, 0, 0, w - 1, h - 1, 8, fill=C["surface"],
                outline=C["border"])
        current = self._var.get()
        for i, val in enumerate(self._values):
            y = pad + i * row_h - scroll
            if y < -row_h or y > h:
                continue
            if i == self._menu_hover:
                _rr(cv, 4, y + 1, w - 4, y + row_h - 1, 6,
                    fill=C["surface_hover"], outline="")
            sel = val == current
            cv.create_text(14, y + row_h // 2, text=val, anchor="w",
                           fill=C["accent"] if sel else C["text"],
                           font=("Segoe UI", 9, "bold" if sel else "normal"))
            if sel:
                cv.create_text(w - 14, y + row_h // 2, text="✓", anchor="e",
                               fill=C["accent"], font=("Segoe UI", 9, "bold"))

    def _row_at(self, y: int):
        row_h, pad, _w = self._menu_geom
        i = (y - pad + self._menu_scroll) // row_h
        return int(i) if 0 <= i < len(self._values) else None

    def _on_menu_wheel(self, event) -> None:
        if not self._menu_max_scroll:
            return
        step = -1 if event.delta > 0 else 1
        self._menu_scroll = max(0, min(self._menu_max_scroll,
                                       self._menu_scroll + step * 28))
        self._set_menu_hover(self._row_at(event.y))
        self._paint_menu()

    def _set_menu_hover(self, i) -> None:
        if i == self._menu_hover:
            return
        self._menu_hover = i
        self._paint_menu()

    def _on_menu_motion(self, event) -> None:
        self._set_menu_hover(self._row_at(event.y))

    def _on_menu_click(self, event) -> None:
        i = self._row_at(event.y)
        self.close()
        if i is None:
            return
        val = self._values[i]
        if val != self._var.get():
            self._var.set(val)
        if self._on_change:
            self._on_change(val)

    def close(self) -> None:
        top, self._menu = self._menu, None
        self._menu_cv = None
        watch, self._fg_watch = self._fg_watch, None
        if watch is not None:
            try:
                self.after_cancel(watch)
            except (tk.TclError, ValueError):
                pass
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass
        self._paint()

    def set_values(self, values) -> None:
        self._values = list(values)
        if self._menu is not None:
            self.close()
        self._paint()




def _span_label(a, b) -> str:
    """'1 Sep – 9 Sep', or a single date when the span is one day."""
    if a == b:
        return f"{a.day} {a.strftime('%b')}"
    same_year = a.year == b.year
    left = f"{a.day} {a.strftime('%b')}" + ("" if same_year else f" {a.year % 100:02d}")
    right = f"{b.day} {b.strftime('%b')}" + ("" if same_year else f" {b.year % 100:02d}")
    return f"{left} to {right}"


def _period_span_label(a, b) -> str:
    """The days a period tile covers: 'Tue 27 Oct', '19 – 25 Oct',
    '28 Jul – 27 Oct', or '28 Oct 25 – 27 Oct 26' across a year end."""
    if a == b:
        return f"{a.strftime('%a')} {a.day} {a.strftime('%b')}"
    if (a.year, a.month) == (b.year, b.month):
        return f"{a.day} to {b.day} {b.strftime('%b')}"
    return _span_label(a, b)


class RangePicker(Dropdown):
    """Dropdown with a second tab for an explicit from/to span.

    The named windows (today / this week / …) answer most questions, but not
    "how did the first week of last month go" — so the list gets a sibling tab
    with two dd/mm/yyyy fields and a month calendar, the same two-tab shape the
    CRM's date filter uses. Subclasses Dropdown for the closed control and the
    dismiss-on-click-elsewhere binding.

    The panel opens INSIDE the window, never as a floating list (v1.6.98).
    The floating version was an -topmost overrideredirect Toplevel; it hung
    off the bottom of the app over whatever was behind it, and it was
    reported still open over the Hotkey tab. Now the host hands over a canvas
    in the section the control belongs to, and `on_toggle(show, paint)` swaps
    that canvas in for the section (and back). Being a child of the page, the
    panel is clipped to the window by construction and goes wherever the page
    goes: a tab switch closes it (AppWindow._switch_dash_tab).

    A period click reports through on_period(label); an applied span through
    on_custom(start, end).
    """

    _TAB_H = 34
    _FIELD_W = 128          # From / To column on the custom tab (right side)

    def __init__(self, parent, variable: tk.StringVar, values, *, panel,
                 on_toggle, bg=None, font=("Segoe UI", 10, "bold"),
                 on_period=None, on_custom=None, describe=None):
        self._panel = panel
        self._on_toggle = on_toggle
        self._on_period = on_period
        self._on_custom = on_custom
        self._describe = describe       # label -> the dates it covers, or ""
        self._tile_imgs = []
        self._tab = "periods"
        self._hits = []                 # [(x0, y0, x1, y1, fn, hoverable)]
        self._sel_start = None
        self._sel_end = None
        self._cal_month = _date.today().replace(day=1)
        self._entries = {}
        self._focus_field = "start"
        self._menu_w = 0
        super().__init__(parent, variable, values, bg=bg, font=font)
        panel.bind("<Motion>", self._on_panel_motion)
        panel.bind("<Leave>", lambda _e: self._set_panel_hover(None))
        panel.bind("<Button-1>", self._on_panel_click)
        panel.bind("<Escape>", lambda _e: self.close())

    # ── the closed control ───────────────────────────────────────────────────

    def _natural_width(self) -> int:
        # The span label is not in _values, so measure the live value too or a
        # custom range overflows the control that has to show it.
        widest = max([self._font.measure(v) for v in self._values]
                     + [self._font.measure(self._var.get() or "")], default=60)
        return widest + self._PAD_X * 2 + self._CHEV_W

    def _paint(self) -> None:
        want = self._natural_width()
        try:
            if int(self["width"]) != want:
                self.configure(width=want)   # re-enters via <Configure>, once
        except (tk.TclError, ValueError):
            pass
        super()._paint()

    def set_custom(self, start, end) -> None:
        """Seed the calendar from a saved span (restoring config at startup)."""
        self._sel_start, self._sel_end = start, end
        if start is not None:
            self._cal_month = start.replace(day=1)
            self._tab = "custom"

    # ── open / close ─────────────────────────────────────────────────────────

    def _on_toplevel_click(self, event=None) -> None:
        """A click anywhere else in the window closes the panel. The panel's
        own clicks (its canvas, and the date fields embedded in it) share the
        window's bindtag now that it lives in the page, so they are told apart
        by ancestry, never by returning "break" from an Entry, which would
        also stop the Entry placing its caret."""
        if self._menu is None:
            return
        w = getattr(event, "widget", None)
        while w is not None:
            if w is self._panel:
                return
            w = getattr(w, "master", None)
        try:
            self.close()
        except tk.TclError:
            pass

    def open(self) -> None:
        if self._menu is not None:
            return
        self._menu = self._panel         # Dropdown's "is open" marker
        self._menu_cv = self._panel
        self._menu_hover = None
        self._on_toggle(True, self._paint_panel_sized)
        try:
            self._panel.focus_set()      # so Escape reaches it
        except tk.TclError:
            pass
        self._paint()

    def close(self) -> None:
        if self._menu is None:
            return
        self._menu = None
        self._menu_cv = None
        for e in self._entries.values():
            try:
                e.destroy()
            except tk.TclError:
                pass
        self._entries = {}
        self._hits = []
        # The host repaints this control inside its own covered change. Painted
        # after it, the control lost its open outline one frame (12ms) after
        # the cards were back (page_change_check, 2026-12-31).
        self._on_toggle(False, self._paint)

    def _paint_panel_sized(self) -> None:
        """Called by the host once the panel canvas is packed and realised."""
        cv = self._panel
        try:
            self._menu_w = max(cv.winfo_width(), 1)
            self._menu_h = max(int(cv["height"]), 1)
        except (tk.TclError, ValueError):
            return
        self._paint_panel()

    def _set_tab(self, tab: str) -> None:
        if tab == self._tab or self._menu is None:
            return
        self._tab = tab
        # Same canvas, same size, so nothing moves under the pointer; only a
        # hover outline from the old layout would sit on the wrong thing.
        self._menu_hover = None
        self._paint_panel()

    # ── painting ─────────────────────────────────────────────────────────────

    def _hit(self, x0, y0, x1, y1, fn, hover=True) -> None:
        self._hits.append((x0, y0, x1, y1, fn, hover))

    def _paint_panel(self) -> None:
        cv = self._menu_cv
        if cv is None:
            return
        w, h = self._menu_w, self._menu_h
        for e in self._entries.values():
            try:
                e.destroy()
            except tk.TclError:
                pass
        self._entries = {}
        cv.delete("all")
        self._hits = []
        try:
            img = ui_render.round_rect(cv, w, h, 12, C["surface"], C["border"],
                                       1, C["bg"])
        except Exception:
            img = None
        if img is not None:
            self._menu_img = img
            cv.create_image(0, 0, image=img, anchor="nw")
        else:
            _rr(cv, 0, 0, w - 1, h - 1, 12, fill=C["surface"],
                outline=C["border"])

        # Header: the two tabs, and a close control in the corner. The panel
        # hides the control that opened it, so it carries its own way out.
        tb = self._TAB_H
        half = (w - 40) // 2
        for i, (key, label) in enumerate((("periods", "Periods"),
                                          ("custom", "From / to"))):
            x0 = 4 + i * half
            x1 = x0 + half
            on = self._tab == key
            cv.create_text((x0 + x1) // 2, tb // 2 + 1, text=label,
                           fill=C["text"] if on else C["subtext"],
                           font=("Segoe UI", 9, "bold" if on else "normal"))
            if on:
                cv.create_line(x0 + 14, tb - 2, x1 - 14, tb - 2,
                               fill=C["accent"], width=2)
            self._hit(x0, 4, x1, tb - 3, lambda k=key: self._set_tab(k))
        cv.create_text(w - 20, tb // 2 + 1, text="✕", fill=C["subtext"],
                       font=("Segoe UI", 9))
        self._hit(w - 34, 6, w - 6, tb - 4, self.close)
        cv.create_line(1, tb, w - 1, tb, fill=C["divider"])

        if self._tab == "periods":
            self._paint_periods()
        else:
            self._paint_custom()
        self._paint_hover()

    def _paint_periods(self) -> None:
        # Two columns of tiles, read in pairs (Today / Yesterday, This week /
        # Last week …), so all ten fit the section's height without
        # scrolling. Each tile names the period and, under it, the exact days
        # it covers, so "Last 3 months" says which three.
        #
        # Only the chosen period is a tile (accent fill, border and tick, the
        # house Dropdown's "selected row with a Check"); the others are plain
        # text on the panel, outlined on hover. Ten bordered tiles with ten
        # radio rings in a 200px section read as busy (Ryan, 2026-10-28), and
        # the boxes, not the text, were what made it hard to scan.
        cv, w, h = self._menu_cv, self._menu_w, self._menu_h
        current = self._var.get()
        n = len(self._values)
        rows = (n + 1) // 2
        top = self._TAB_H + 8
        gap = 4                         # between rows, inside row_h
        col_gap = 12
        margin = 10
        row_h = max(20, min(46, (h - top - 8) // max(rows, 1)))
        tile_h = row_h - gap
        col_w = (w - 2 * margin - col_gap) // 2
        self._tile_imgs = []
        for i, val in enumerate(self._values):
            r, c = divmod(i, 2)
            x0 = margin + c * (col_w + col_gap)
            x1 = x0 + col_w
            y0 = top + r * row_h
            y1 = y0 + tile_h
            cy = (y0 + y1) // 2
            sel = val == current
            fill = C["accent_dim"] if sel else C["surface"]
            if sel:
                img = ui_render.round_rect(cv, col_w, tile_h, 7, fill,
                                           C["accent"], 1, C["surface"])
                if img is not None:
                    self._tile_imgs.append(img)
                    cv.create_image(x0, y0, image=img, anchor="nw")
                else:
                    _rr(cv, x0, y0, x1, y1, 7, fill=fill, outline=C["accent"])

            dates = self._describe(val) if self._describe else ""
            font = ("Segoe UI", 9, "bold" if sel else "normal")
            # Two lines fit from 26px (the tiles come out 26-28px at normal
            # text size), so the dates show on every ordinary window.
            if dates and tile_h >= 26:
                cv.create_text(x0 + 10, cy - 7, text=val, anchor="w",
                               fill=C["text"], font=font)
                cv.create_text(x0 + 10, cy + 7, text=dates, anchor="w",
                               fill=C["accent"] if sel else C["subtext"],
                               font=("Segoe UI", 8))
            else:
                cv.create_text(x0 + 10, cy, text=val, anchor="w",
                               fill=C["text"], font=font)

            if sel:
                d = 14
                tick = ui_render.icon_badge(cv, "check", glyph=11, box=d,
                                            color=C["bg"], badge=C["accent"],
                                            bg=fill, ring=0)
                if tick is not None:
                    self._tile_imgs.append(tick)
                    cv.create_image(x1 - 10 - d, cy - d // 2, image=tick,
                                    anchor="nw")
            self._hit(x0, y0, x1, y1, lambda v=val: self._choose_period(v))

    def _custom_columns(self):
        """(field column x0, x1, calendar x0, x1) for the custom tab. The
        calendar leads on the left; From / To and Clear / Apply sit on the
        right."""
        w = self._menu_w
        fx1 = w - 12
        fx0 = fx1 - min(self._FIELD_W, int((w - 24) * 0.36))
        return fx0, fx1, 10, fx0 - 14

    def _paint_custom(self) -> None:
        cv, h = self._menu_cv, self._menu_h
        tb = self._TAB_H
        lx0, lx1, rx0, rx1 = self._custom_columns()

        # Right: two dd/mm/yyyy fields (real Entries, so a span can be typed as
        # well as clicked; the calendar writes into whichever has focus), a
        # line saying what is picked, then Clear / Apply.
        for i, (key, cap) in enumerate((("start", "From"), ("end", "To"))):
            y = tb + 8 + i * 42
            cv.create_text(lx0 + 2, y + 5, text=cap, anchor="w",
                           fill=C["subtext"], font=("Segoe UI", 8))
            self._make_date_field(key, lx0, y + 13, lx1 - lx0, 26)

        a, b = self._sel_start, self._sel_end
        if a is None:
            hint = "Pick a start date"
        elif b is None:
            hint = "Now pick an end date"
        else:
            days = (b - a).days + 1
            hint = f"{days} day{'s' if days != 1 else ''}"
        cv.create_text(lx0 + 2, tb + 100, text=hint, anchor="w",
                       fill=C["subtext"], font=("Segoe UI", 8))

        by1 = h - 10
        by0 = by1 - 26
        mid = (lx0 + lx1) // 2
        _rr(cv, lx0, by0, mid - 4, by1, 7, fill=C["surface"],
            outline=C["border"])
        cv.create_text((lx0 + mid - 4) // 2, (by0 + by1) // 2, text="Clear",
                       fill=C["subtext"], font=("Segoe UI", 9))
        self._hit(lx0, by0, mid - 4, by1, self._clear_custom)
        ready = a is not None
        _rr(cv, mid + 4, by0, lx1, by1, 7,
            fill=C["accent"] if ready else C["border"], outline="")
        cv.create_text((mid + 4 + lx1) // 2, (by0 + by1) // 2, text="Apply",
                       fill=C["bg"] if ready else C["subtext"],
                       font=("Segoe UI", 9, "bold"))
        self._hit(mid + 4, by0, lx1, by1, self._apply_custom)

        # Left: the month calendar, sized to whatever height the section has.
        cv.create_line(rx1 + 7, tb + 10, rx1 + 7, h - 10, fill=C["divider"])
        m = self._cal_month
        my = tb + 15
        cv.create_text((rx0 + rx1) // 2, my, text=m.strftime("%B %Y"),
                       fill=C["text"], font=("Segoe UI", 9, "bold"))
        for dx, step, glyph in ((rx0 + 10, -1, "‹"), (rx1 - 10, 1, "›")):
            cv.create_text(dx, my - 1, text=glyph, fill=C["subtext"],
                           font=("Segoe UI", 13))
            self._hit(dx - 11, my - 11, dx + 11, my + 11,
                      lambda st=step: self._step_month(st))

        wd_y = tb + 34
        for i, name in enumerate(("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")):
            cv.create_text(self._cell_x(i), wd_y, text=name, fill=C["subtext"],
                           font=("Segoe UI", 7))

        # This month's days only, no neighbouring-month filler. The grid has
        # just the weeks the month spans (4-6) and they share the section's
        # height, so a short month gets roomier cells instead of a row of
        # another month's dates.
        grid_top = wd_y + 8
        cell_h = self._cell_h(self._grid_rows(m))
        cw = (rx1 - rx0) / 7
        lead = m.weekday()
        today = _date.today()
        for d in range(1, self._days_in_month(m) + 1):
            idx = lead + d - 1
            cx = self._cell_x(idx % 7)
            cy = grid_top + (idx // 7) * cell_h + cell_h // 2
            day = _date(m.year, m.month, d)
            edge = day == a or day == b
            inside = a is not None and b is not None and a < day < b
            hx = min(14, int(cw / 2) - 1)
            hy = min(12, cell_h // 2 - 1)
            if edge:
                _rr(cv, cx - hx, cy - hy, cx + hx, cy + hy, 6,
                    fill=C["accent"], outline="")
            elif inside:
                _rr(cv, cx - hx, cy - hy, cx + hx, cy + hy, 6,
                    fill=C["accent_dim"], outline="")
            elif day == today:
                _rr(cv, cx - hx, cy - hy, cx + hx, cy + hy, 6, fill="",
                    outline=C["accent"])
            cv.create_text(cx, cy, text=str(d),
                           fill=C["bg"] if edge else C["text"],
                           font=("Segoe UI", 8, "bold" if edge else "normal"))
            self._hit(cx - hx, cy - hy, cx + hx, cy + hy,
                      lambda dd=day: self._pick_day(dd))

    @staticmethod
    def _days_in_month(m) -> int:
        nxt = _date(m.year + (m.month == 12), m.month % 12 + 1, 1)
        return (nxt - timedelta(days=1)).day

    @classmethod
    def _grid_rows(cls, m) -> int:
        """Weeks the month spans in a Monday-start grid (4 to 6)."""
        return -(-(m.weekday() + cls._days_in_month(m)) // 7)

    def _cell_h(self, rows: int = 6) -> int:
        grid_top = self._TAB_H + 42
        return max(14, min(28, (self._menu_h - 6 - grid_top) // max(rows, 1)))

    def _cell_x(self, col: int) -> int:
        _lx0, _lx1, rx0, rx1 = self._custom_columns()
        cw = (rx1 - rx0) / 7
        return int(rx0 + col * cw + cw / 2)

    def _make_date_field(self, key: str, x: int, y: int, w: int, h: int) -> None:
        cv = self._menu_cv
        _rr(cv, x, y, x + w, y + h, 7, fill=C["input_bg"],
            outline=C["accent"] if self._focus_field == key else C["border"])
        val = self._sel_start if key == "start" else self._sel_end
        ent = tk.Entry(cv, bg=C["input_bg"], fg=C["text"], relief="flat", bd=0,
                       highlightthickness=0, insertbackground=C["text"],
                       font=("Segoe UI", 9), justify="center")
        if val is not None:
            ent.insert(0, val.strftime("%d/%m/%Y"))
        cv.create_window(x + w // 2, y + h // 2, window=ent, width=w - 12,
                         height=h - 8)
        ent.bind("<FocusIn>", lambda _e, k=key: self._set_focus_field(k))
        ent.bind("<KeyRelease>", lambda _e, k=key: self._typed_date(k))
        ent.bind("<Return>", lambda _e: self._apply_custom())
        ent.bind("<Escape>", lambda _e: self.close())
        self._entries[key] = ent

    def _set_focus_field(self, key: str) -> None:
        self._focus_field = key

    def _typed_date(self, key: str) -> None:
        ent = self._entries.get(key)
        if ent is None:
            return
        raw = ent.get().strip()
        parsed = None
        for fmt in ("%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(raw, fmt).date()
                break
            except ValueError:
                continue
        if parsed is None:
            return
        if key == "start":
            self._sel_start = parsed
        else:
            self._sel_end = parsed
        self._cal_month = parsed.replace(day=1)
        self._redraw_keeping_focus()

    def _redraw_keeping_focus(self) -> None:
        """Repaint without stealing the caret from the field being typed into
        (every paint rebuilds the Entries)."""
        keep = None
        for k, e in self._entries.items():
            try:
                if e.focus_get() is e:
                    keep = (k, e.index("insert"))
            except (tk.TclError, KeyError):
                pass
        self._paint_panel()
        if keep:
            ent = self._entries.get(keep[0])
            if ent is not None:
                try:
                    ent.focus_set()
                    ent.icursor(keep[1])
                except tk.TclError:
                    pass

    # ── interaction ──────────────────────────────────────────────────────────

    def _step_month(self, step: int) -> None:
        m = self._cal_month
        y, mo = m.year, m.month + step
        if mo < 1:
            y, mo = y - 1, 12
        elif mo > 12:
            y, mo = y + 1, 1
        self._cal_month = _date(y, mo, 1)
        self._paint_panel()

    def _pick_day(self, day) -> None:
        # Two clicks make a span: the first sets the start, the second closes
        # it. A click before the start restarts rather than inverting the range.
        if (self._sel_start is None or self._sel_end is not None
                or day < self._sel_start):
            self._sel_start, self._sel_end = day, None
        else:
            self._sel_end = day
        self._paint_panel()

    def _clear_custom(self) -> None:
        self._sel_start = self._sel_end = None
        self._paint_panel()

    def _apply_custom(self) -> None:
        a = self._sel_start
        if a is None:
            return
        b = self._sel_end or a
        self.close()
        self._var.set(_span_label(a, b))
        if self._on_custom:
            self._on_custom(a, b)

    def _choose_period(self, label: str) -> None:
        self.close()
        if label != self._var.get():
            self._var.set(label)
        if self._on_period:
            self._on_period(label)

    def _hit_at(self, x, y):
        for h in self._hits:
            if h[0] <= x <= h[2] and h[1] <= y <= h[3]:
                return h
        return None

    def _paint_hover(self) -> None:
        h = self._menu_hover
        if h is None or self._menu_cv is None:
            return
        _rr(self._menu_cv, h[0], h[1], h[2], h[3], 6, fill="",
            outline=C["accent"], tags="hoverfx")

    def _set_panel_hover(self, h) -> None:
        if h == self._menu_hover:
            return
        self._menu_hover = h
        if self._menu_cv is not None:
            try:
                self._menu_cv.delete("hoverfx")
            except tk.TclError:
                return
            self._paint_hover()

    def _on_panel_motion(self, event) -> None:
        h = self._hit_at(event.x, event.y)
        self._set_panel_hover(tuple(h[:4]) if (h and h[5]) else None)

    def _on_panel_click(self, event) -> None:
        h = self._hit_at(event.x, event.y)
        if h is not None:
            h[4]()


class RoundedButton(tk.Canvas):
    """A flat button with slightly rounded corners.

    tk's Label/Button are square-cornered, so buttons are drawn on a Canvas
    instead. Deliberately a near-drop-in for the old tk.Label buttons: the
    same call sites keep working because .configure(text=/bg=/fg=/cursor=) and
    .bind('<Button-1>'/'<Enter>'/'<Leave>') behave as before — `bg` maps to the
    rounded fill and triggers a redraw. Auto-sizes to its text.
    """

    def __init__(self, parent, text="", command=None, *,
                 fill=None, fg=None, font=("Segoe UI", 9),
                 radius=8, padx=12, pady=6, **kw):
        parent_bg = kw.pop("bg", None) or parent.cget("bg")
        super().__init__(parent, bg=parent_bg, highlightthickness=0, bd=0,
                         cursor=kw.pop("cursor", "hand2"), **kw)
        fam = font[0]
        size = font[1] if len(font) > 1 else 9
        weight = "bold" if (len(font) > 2 and font[2] == "bold") else "normal"
        self._font = tkfont.Font(family=fam, size=size, weight=weight)
        self._text = text
        self._fill = fill if fill is not None else C["surface_hover"]
        self._fg = fg if fg is not None else C["text"]
        self._radius = radius
        self._padx = padx
        self._pady = pady
        self._command = command
        if command is not None:
            self.bind("<Button-1>", lambda _e: self._command())
        self._resize_and_draw()

    def _resize_and_draw(self):
        # Emoji/symbols (✉ 🎩 ✨ …) render taller than the font's nominal line
        # height, so sizing from linespace alone clips them. Measure the ACTUAL
        # rendered glyph box and use whichever is taller — nothing gets cut off,
        # and text stays vertically centred.
        probe = self.create_text(0, 0, text=self._text or " ",
                                  font=self._font, anchor="nw")
        bx1, by1, bx2, by2 = self.bbox(probe)
        self.delete(probe)
        line_h = self._font.metrics("linespace")
        w = max(self._font.measure(self._text), bx2 - bx1) + 2 * self._padx
        h = max(line_h, by2 - by1) + 2 * self._pady
        super().configure(width=w, height=h)
        self._draw(w, h)

    def _draw(self, w=None, h=None):
        if w is None:
            w = int(self["width"])
        if h is None:
            h = int(self["height"])
        self.delete("all")
        photo = None
        try:
            import ui_render
            photo = ui_render.round_rect(self, w, h, self._radius,
                                         self._fill, bg=self.cget("bg"))
        except Exception:
            photo = None
        if photo is not None:
            self.create_image(0, 0, image=photo, anchor="nw")
        else:
            _rr(self, 1, 1, w - 1, h - 1, self._radius, fill=self._fill, outline="")
        self.create_text(w // 2, h // 2, text=self._text,
                         fill=self._fg, font=self._font)

    # Intercept the Label-style options the old call sites pass so a plain
    # .configure(bg=…, fg=…, text=…) keeps working (bg == the rounded fill).
    def configure(self, cnf=None, **kw):
        resize = redraw = False
        if "text" in kw:
            self._text = kw.pop("text"); resize = True
        for k in ("bg", "background"):
            if k in kw:
                self._fill = kw.pop(k); redraw = True
        for k in ("fg", "foreground"):
            if k in kw:
                self._fg = kw.pop(k); redraw = True
        if cnf or kw:
            super().configure(cnf, **kw)
        if resize:
            self._resize_and_draw()
        elif redraw:
            self._draw()
    config = configure


class SurfaceButton(RoundedButton):
    """A RoundedButton that owns its hover fill and can be armed or disarmed
    after construction.

    Two things call sites kept getting wrong on the bare RoundedButton: `bg=`
    now sets the RESTING fill, so a state change made while the pointer is
    over the button ("Change Hotkey" -> "Cancel") still shows once the
    pointer leaves; and `command=None` disarms it, so a Save button goes
    inert WITHOUT any call site unbinding -- unbind(seq) drops EVERY handler
    for that sequence on Python < 3.12, and CI builds on 3.11.
    """

    def __init__(self, parent, text="", command=None, *, hover=None, **kw):
        self._hovered = False
        super().__init__(parent, text=text, command=command, **kw)
        self._rest_fill = self._fill
        self._hover_fill = hover if hover is not None else C["accent"]
        # Bound unconditionally (RoundedButton only binds when a command was
        # passed) so a later configure(command=...) needs no new binding.
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))

    def _on_click(self, _e=None):
        if self._command is not None:
            self._command()

    def _set_hover(self, on):
        self._hovered = on
        if self._command is None:
            return          # a disarmed button offers no hover
        RoundedButton.configure(
            self, bg=self._hover_fill if on else self._rest_fill)

    def configure(self, cnf=None, **kw):
        if "command" in kw:
            self._command = kw.pop("command")
            if self._command is None and self._hovered:
                kw.setdefault("bg", self._rest_fill)
        for k in ("bg", "background"):
            if k in kw:
                self._rest_fill = kw[k]
                if self._hovered and self._command is not None:
                    kw[k] = self._hover_fill
        RoundedButton.configure(self, cnf, **kw)
    config = configure


# The CRM's dark `--muted-foreground` (hsl 0 0% 55%) -- the resting ink on a
# glass button. C["subtext"] is the app's hint grey and reads too dim here.
_GLASS_MUTED = "#8c8c8c"


class _HoverTip:
    """The app's one tooltip, shared by HelpDot and the History row icons.

    An overrideredirect Toplevel built the same way the Dropdown list is
    (topmost, DWM-rounded, never takes focus, clamped to the monitor it is on)
    because every Toplevel in this app that went its own way has cost a
    Z-order or DPI bug. It sits centred under its anchor and flips above it
    when the monitor runs out of room.
    """

    _TIP_W = 260
    _PAD = 10

    def __init__(self, owner: tk.Misc):
        self._owner = owner
        self._tip = None

    @property
    def showing(self) -> bool:
        return self._tip is not None

    def show(self, text: str, cx: int, top: int, bottom: int) -> None:
        """Show `text` centred on screen x `cx`, below the anchor spanning
        screen y `top`..`bottom` (or above it when there is no room)."""
        if self._tip is not None:
            return
        try:
            if not self._owner.winfo_exists():
                return
        except tk.TclError:
            return
        pad = self._PAD
        font = tkfont.Font(family="Segoe UI", size=9)
        # Measure the wrapped text so the tip is exactly as tall as it needs
        # to be — a fixed height either clips a long line or leaves a gap.
        probe = tk.Label(self._owner, text=text, font=font,
                         wraplength=self._TIP_W - 2 * pad, justify="left")
        probe.update_idletasks()
        tw = min(self._TIP_W - 2 * pad, probe.winfo_reqwidth())
        th = probe.winfo_reqheight()
        probe.destroy()
        w, h = tw + 2 * pad, th + 2 * pad

        mon_l, mon_t, mon_r, mon_b = _monitor_work_area(self._owner)
        x = cx - w // 2
        y = bottom + 6
        if y + h > mon_b - 8:                       # flip above when tight
            y = top - h - 6
        x = max(mon_l + 8, min(x, mon_r - w - 8))
        y = max(mon_t + 8, min(y, mon_b - h - 8))

        tip = tk.Toplevel(self._owner)
        tip.overrideredirect(True)
        tip.configure(bg=C["surface_hover"])
        try:
            tip.attributes("-topmost", True)
            tip.attributes("-toolwindow", True)
        except tk.TclError:
            pass
        tip.geometry("%dx%d+%d+%d" % (w, h, x, y))
        tk.Label(tip, text=text, bg=C["surface_hover"],
                 fg=C["text"], font=font, wraplength=tw, justify="left",
                 anchor="w").place(x=pad, y=pad, width=tw, height=th)
        self._tip = tip
        try:
            from popup import _apply_popup_corners
            tip.update_idletasks()
            _apply_popup_corners(tip.winfo_id())
        except Exception:
            pass

    def hide(self) -> None:
        tip, self._tip = self._tip, None
        if tip is not None:
            try:
                tip.destroy()
            except tk.TclError:
                pass


class HelpDot(tk.Canvas):
    """A small "?" bubble that explains a control on hover.

    The tip is an overrideredirect Toplevel, built the same way the Dropdown
    list is (topmost, DWM-rounded, never takes focus) because every Toplevel
    in this app that went its own way has cost a Z-order or DPI bug. It also
    follows the same rule as the dropdown list: close as soon as the app stops
    being the foreground window, or a -topmost tip floats over whatever the
    user switched to.
    """

    _SIZE       = 15
    _DELAY_MS   = 220         # long enough that sweeping past does not flash

    def __init__(self, parent, text: str, **kw):
        bg = kw.pop("bg", None) or parent.cget("bg")
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0,
                         width=self._SIZE, height=self._SIZE,
                         cursor="hand2", **kw)
        self._tip_text = text
        self._tip = _HoverTip(self)
        self._job = None
        self._hover = False
        self._photos = []
        self._draw()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        # Touch/click opens it too — a hover-only affordance is unreachable
        # for anyone driving this by keyboard-and-click.
        self.bind("<Button-1>", lambda _e: self._show())
        self.bind("<Destroy>", lambda _e: self._hide())

    # -- the dot -------------------------------------------------------------

    def _draw(self):
        self.delete("all")
        self._photos = []
        sz = self._SIZE
        ink = C["accent"] if self._hover else C["subtext"]
        ph = None
        try:
            ph = ui_render.help_dot(self, sz, ink, bg=self.cget("bg"),
                                    filled=self._hover)
        except Exception:
            ph = None
        if ph is not None:
            self._photos.append(ph)
            self.create_image(0, 0, image=ph, anchor="nw")
        else:
            self.create_oval(1, 1, sz - 1, sz - 1, outline=ink)
            self.create_text(sz // 2, sz // 2, text="?", fill=ink,
                             font=("Segoe UI", 7, "bold"))

    # -- hover ---------------------------------------------------------------

    def _on_enter(self, _e=None):
        self._hover = True
        self._draw()
        self._cancel()
        try:
            self._job = self.after(self._DELAY_MS, self._show)
        except tk.TclError:
            pass

    def _on_leave(self, _e=None):
        self._hover = False
        self._draw()
        self._cancel()
        self._hide()

    def _cancel(self):
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except (tk.TclError, ValueError):
                pass
            self._job = None

    # -- the tip -------------------------------------------------------------

    def _show(self):
        self._job = None
        try:
            if not self.winfo_exists():
                return
            x, y = self.winfo_rootx(), self.winfo_rooty()
        except tk.TclError:
            return
        self._tip.show(self._tip_text, x + self._SIZE // 2, y,
                       y + self._SIZE)

    def _hide(self):
        self._tip.hide()


class KeyCapRow(tk.Canvas):
    """A shortcut drawn as real keyboard keys: ALT + V, each in its own cap.

    A drop-in for the tk.Label it replaces -- the recorder drives it with
    .configure(text=..., fg=...) from a dozen places and none of them had to
    change. The LAST segment is the key you press and takes the accent; the
    modifiers before it stay white, which is what makes "ALT + V" read as one
    chord rather than as three equal tokens.

    Anything that is not a chord (a placeholder like "..." mid-capture, or
    "Not set") falls back to plain text: a cap drawn round an ellipsis reads
    as a key called "...".
    """

    # Size tiers, widest first: (font, cap pad each side, cap min width,
    # gap, "+" column). The row renders at the largest tier that FITS the
    # width it has been given -- CTRL+SHIFT+R at full size is 188px and the
    # hotkey column is 155, so a fixed size either clips a real bind or
    # makes every ordinary two-key chord needlessly small.
    _TIERS = ((14, 12, 42, 6, 13),
              (12, 10, 37, 5, 12),
              (11, 8,  32, 5, 11),
              (10, 6,  27, 4, 9),
              (9,  5,  23, 3, 8),
              (8,  4,  20, 2, 7))
    # Cap HEIGHT is deliberately constant across tiers: a chord that changed
    # the row height would shift everything under it when the user rebinds.
    _CAP_H   = 38
    _ROW_PAD = 4          # breathing room for the cap's own drop shadow

    def __init__(self, parent, text="", *, accent=None, ink=None,
                 font=("Segoe UI", 14, "bold"), **kw):
        bg = kw.pop("bg", None) or parent.cget("bg")
        super().__init__(parent, bg=bg, highlightthickness=0, bd=0, **kw)
        self._family = font[0]
        self._fonts = {}
        self._flat_font = tkfont.Font(
            family=self._family,
            size=(font[1] if len(font) > 1 else 12) + 4, weight="bold")
        self._text = text
        self._accent = accent or C["accent"]
        # Every cap in the chord is the accent: ALT is as much part of the
        # shortcut as V is, and a white modifier read as a label rather than
        # as a key you press.
        self._ink = ink or self._accent
        self._photos = []          # cap images must outlive the draw call
        self._drawn_for = (None, 0)
        self.configure(height=self._CAP_H + self._ROW_PAD)
        self.bind("<Configure>", self._on_configure, add="+")
        self._render()

    def _tier_fonts(self, size):
        got = self._fonts.get(size)
        if got is None:
            got = (tkfont.Font(family=self._family, size=size, weight="bold"),
                   tkfont.Font(family=self._family, size=max(8, size - 2)))
            self._fonts[size] = got
        return got

    def _on_configure(self, e):
        # Re-tier when the column actually changes width (the window is
        # resizable), not on every echo of our own redraw.
        if e.width > 10 and e.width != self._drawn_for[1]:
            self._render()

    # -- parsing -------------------------------------------------------------

    @staticmethod
    def _segments(text: str):
        """Split a chord into cap labels, or return None for a placeholder."""
        raw = (text or "").strip()
        if not raw:
            return None
        parts = [p.strip().upper() for p in raw.split("+") if p.strip()]
        if not parts:
            return None
        # A chord always has a modifier. A lone token is a cap only if it looks
        # like a key (F9, ESC, HOME) -- never for a dash, an ellipsis or a
        # sentence like "Not set".
        if len(parts) == 1:
            tok = parts[0]
            if len(tok) > 5 or not tok.replace("_", "").isalnum():
                return None
        return parts

    # -- drawing -------------------------------------------------------------

    def _measure(self, segs, tier):
        """Total drawn width of `segs` at one size tier."""
        size, pad, cap_min, gap, plus_w = tier
        cap_font = self._tier_fonts(size)[0]
        total = 0
        for i, label in enumerate(segs):
            if i:
                total += plus_w + 2 * gap
            total += max(cap_min, cap_font.measure(label) + 2 * pad)
        return total

    def _pick_tier(self, segs, avail):
        """The largest tier that fits, or None when even the smallest cannot.

        Four-modifier chords (CTRL+ALT+SHIFT+F12 is a legal bind) are wider
        than the column at any cap size worth drawing, and a row of caps too
        small to read is worse than plain text — so the caller degrades
        instead of squeezing."""
        if avail <= 10:
            return self._TIERS[0]      # not laid out yet; <Configure> re-tiers
        for tier in self._TIERS:
            if self._measure(segs, tier) <= avail:
                return tier
        return None

    def _draw_flat(self, text, avail):
        """Fallback: the chord as plain accent text, sized to fit."""
        for size in range(16, 7, -1):
            f = tkfont.Font(family=self._family, size=size, weight="bold")
            if avail <= 10 or f.measure(text) <= avail:
                break
        self.create_text(0, (self._CAP_H + self._ROW_PAD) // 2, anchor="w", text=text,
                         fill=self._accent, font=f)
        self._flat_fallback = f

    def _render(self):
        avail = self.winfo_width()
        self.delete("all")
        self._photos = []
        segs = self._segments(self._text)
        self._drawn_for = (self._text, avail)
        self.configure(height=self._CAP_H + self._ROW_PAD)
        if segs is None:
            self.create_text(0, (self._CAP_H + self._ROW_PAD) // 2, anchor="w",
                             text=self._text or "", fill=self._accent,
                             font=self._flat_font)
            return

        tier = self._pick_tier(segs, avail)
        if tier is None:
            self._draw_flat(" + ".join(segs), avail)
            return
        size, pad, cap_min, gap, plus_w = tier
        cap_font, plus_font = self._tier_fonts(size)
        h, y, x = self._CAP_H, self._ROW_PAD // 2, 0
        for i, label in enumerate(segs):
            if i:
                self.create_text(x + gap + plus_w // 2, y + h // 2,
                                 text="+", fill=_GLASS_MUTED, font=plus_font)
                x += plus_w + 2 * gap
            cw = max(cap_min, cap_font.measure(label) + 2 * pad)
            ph = None
            try:
                ph = ui_render.keycap(self, cw, h, 7, face=C["surface_hover"],
                                      border=C["border"], bg=self.cget("bg"))
            except Exception:
                ph = None
            if ph is not None:
                self._photos.append(ph)
                self.create_image(x, y, image=ph, anchor="nw")
            else:
                _rr(self, x, y, x + cw, y + h, 7,
                    fill=C["surface_hover"], outline="")
            last = (i == len(segs) - 1)
            self.create_text(x + cw // 2, y + h // 2 - 1, text=label,
                             fill=self._accent if last else self._ink,
                             font=cap_font)
            x += cw
        self.configure(height=h + self._ROW_PAD)

    # -- Label-compatible options -------------------------------------------

    def configure(self, cnf=None, **kw):
        redraw = False
        if "text" in kw:
            self._text = kw.pop("text"); redraw = True
        for k in ("fg", "foreground"):
            if k in kw:
                # The recorder recolours the whole display to say "unset" or
                # "capturing"; every cap follows it.
                self._accent = self._ink = kw.pop(k); redraw = True
        if cnf or kw:
            super().configure(cnf, **kw)
        if redraw:
            self._render()
    config = configure


class GlassButton(tk.Canvas):
    """The CRM's raised "glass" button, ported to tkinter.

    A straight port of Brightlink's `.glass-button` (its `src/index.css`) so
    the two apps' buttons are the same control: card-gradient face, hairline
    border a shade lighter than the card, soft drop shadow, inset top
    highlight, and on hover a 1.5px lift with a brighter face, a deeper
    shadow and a specular band that sweeps across. Click presses it flush.

    Deliberately a drop-in for `RoundedButton`: the same `.configure(text=,
    bg=, fg=, cursor=)` calls keep working. `bg` is read as the SELECTED
    accent (the CSS `[data-active="true"]` state), not as a flat fill -- the
    hotkey recorder's "Cancel" state passes C["error"] and gets the
    pressed-in red chip look rather than a red slab.

    Every surface is a cached PIL render, so a hover is an image swap: no
    relayout, and the sweep animation costs one itemconfigure per frame.
    """

    _SHEEN_FRAMES = 12
    _SHEEN_MS     = 50            # 12 x 50ms == the CSS 0.6s sweep

    _ICON_GAP = 6

    def __init__(self, parent, text="", command=None, *,
                 fg=None, subfg=None, card=None, font=("Segoe UI", 10),
                 icon="", icon_size=14, icon_color=None,
                 radius=8, padx=16, pady=8, **kw):
        parent_bg = kw.pop("bg", None) or parent.cget("bg")
        super().__init__(parent, bg=parent_bg, highlightthickness=0, bd=0,
                         cursor=kw.pop("cursor", "hand2"), **kw)
        fam = font[0]
        size = font[1] if len(font) > 1 else 10
        weight = "bold" if (len(font) > 2 and font[2] == "bold") else "normal"
        self._font   = tkfont.Font(family=fam, size=size, weight=weight)
        self._text   = text
        self._fg     = fg or C["text"]          # hover / active ink
        self._subfg  = subfg or C["subtext"]    # resting ink (CSS muted-fg)
        # The face has to sit ABOVE whatever it is on, so a button on a card
        # takes the hover tone as its base -- a card-coloured face on a
        # card-coloured surface is invisible however good the shadow is.
        self._card   = card or (C["surface_hover"]
                                if parent_bg == C["surface"] else C["surface"])
        # A leading glyph is painted into the surface (see ui_render), so the
        # widget only has to reserve room for it and shift the text right.
        self._icon = icon
        self._icon_size = icon_size
        self._icon_fg = icon_color            # None == follow the text ink
        self._radius = radius
        self._padx, self._pady = padx, pady
        self._command = command
        self._accent  = ""                      # "" == unselected
        self._state   = "rest"
        self._sheen   = -1.0
        self._sweep_job = None
        self._photo = None
        self._stretch = False     # set by stretch(): follow the parent width

        self.bind("<Enter>",           self._on_enter)
        self.bind("<Leave>",           self._on_leave)
        self.bind("<Button-1>",        self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Destroy>",         lambda _e: self._stop_sweep())
        self._resize_and_draw()

    # -- geometry ------------------------------------------------------------

    def _content_w(self):
        probe = self.create_text(0, 0, text=self._text or " ",
                                 font=self._font, anchor="nw")
        bx1, _by1, bx2, _by2 = self.bbox(probe)
        self.delete(probe)
        tw = max(self._font.measure(self._text), bx2 - bx1)
        if self._icon:
            tw += self._icon_size + self._ICON_GAP
        return tw

    def _resize_and_draw(self):
        probe = self.create_text(0, 0, text=self._text or " ",
                                 font=self._font, anchor="nw")
        _bx1, by1, _bx2, by2 = self.bbox(probe)
        self.delete(probe)
        line_h = self._font.metrics("linespace")
        w = self._content_w() + 2 * self._padx + 2 * ui_render.GLASS_PAD_X
        h = (max(line_h, by2 - by1) + 2 * self._pady
             + ui_render.GLASS_PAD_T + ui_render.GLASS_PAD_B)
        if self._stretch:
            # Never shrink a stretched button back to its text width when the
            # label changes (Saved -> Save): the column owns the width.
            live = self.winfo_width()
            super().configure(height=h)
            self._draw(live if live > 4 else w, h)
        else:
            super().configure(width=w, height=h)
            self._draw(w, h)

    def _face_centre(self, w, h):
        """Centre of the button FACE, not of the canvas -- the canvas carries
        shadow padding at the bottom, so a plain centre sits the text low."""
        lift = ui_render._GLASS_LIFT if (
            self._state == "hover" and not self._accent) else 0
        top = ui_render.GLASS_PAD_T - lift
        bot = h - ui_render.GLASS_PAD_B - lift
        return w // 2, (top + bot) // 2

    def _icon_ink(self, ink):
        """Glyph colour. An explicit icon_color wins (the green Save tick keeps
        its colour when the button is resting); otherwise it follows the text."""
        if self._icon_fg:
            return self._icon_fg
        return ink

    def _draw(self, w=None, h=None):
        if w is None:
            live = self.winfo_width()
            w = live if (self._stretch and live > 4) else int(self["width"])
        h = int(self["height"]) if h is None else h
        self.delete("all")
        self._photo = None
        ink = (self._accent or self._fg) if self._state != "rest" else self._subfg
        try:
            self._photo = ui_render.glass_button(
                self, w, h, self._state, self._radius,
                card=self._card, border=C["border"], accent=self._accent,
                sheen=self._sheen, bg=self.cget("bg"),
                glyph=self._icon, glyph_size=self._icon_size,
                glyph_color=self._icon_ink(ink),
                glyph_x=max(0, (w - self._content_w()) // 2))
        except Exception:
            self._photo = None
        if self._photo is not None:
            self.create_image(0, 0, image=self._photo, anchor="nw")
        else:
            _rr(self, 1, 1, w - 1, h - 1, self._radius,
                fill=self._accent or C["surface_hover"], outline="")
        ink = (self._accent or self._fg) if self._state != "rest" else self._subfg
        cx, cy = self._face_centre(w, h)
        if self._icon:
            # The glyph is baked into the surface above, so its x has to be the
            # same one the render was asked for — compute the group once.
            gap = self._ICON_GAP
            left = cx - self._content_w() // 2
            self.create_text(left + self._icon_size + gap, cy,
                             text=self._text, fill=ink, font=self._font,
                             anchor="w")
        else:
            self.create_text(cx, cy, text=self._text, fill=ink,
                             font=self._font)

    def stretch(self):
        """Fill the width the parent gives us instead of hugging the text.

        pack(fill="x") already overrides the REQUESTED width, so the surface
        has to be re-rendered at the width Tk actually settled on — otherwise
        the image stays text-width and the button paints short of its own
        right edge."""
        self._stretch = True

        def _on_cfg(e):
            if e.width > 4 and e.width != getattr(self, "_drawn_w", 0):
                self._drawn_w = e.width
                self._draw(e.width, int(self["height"]))

        self.bind("<Configure>", _on_cfg, add="+")
        return self

    # -- states --------------------------------------------------------------

    def _on_enter(self, _e=None):
        # No command == not clickable (a disarmed Save), so no hover: a lift
        # on a dead button reads as an invitation the click won't honour.
        if self._command is None:
            return
        self._state = "hover"
        self._start_sweep()

    def _on_leave(self, _e=None):
        self._state = "rest"
        self._stop_sweep()
        self._sheen = -1.0
        self._draw()

    def _on_press(self, _e=None):
        if self._command is None:
            return
        self._state = "press"
        self._stop_sweep()
        self._sheen = -1.0
        self._draw()

    def _on_release(self, _e=None):
        # Fire on release, not press, so dragging off the button cancels it --
        # and so the pressed frame is actually seen.
        inside = False
        try:
            x = self.winfo_pointerx() - self.winfo_rootx()
            y = self.winfo_pointery() - self.winfo_rooty()
            inside = (0 <= x <= self.winfo_width()
                      and 0 <= y <= self.winfo_height())
        except tk.TclError:
            pass
        self._state = "hover" if inside else "rest"
        self._draw()
        if inside and self._command is not None:
            self._command()

    # -- sheen sweep ---------------------------------------------------------

    def _start_sweep(self):
        self._stop_sweep()
        self._sheen = 0.0
        self._step_sweep(0)

    def _step_sweep(self, i):
        self._sweep_job = None
        if self._state != "hover":
            return
        self._sheen = i / float(self._SHEEN_FRAMES - 1)
        self._draw()
        if i + 1 < self._SHEEN_FRAMES:
            try:
                self._sweep_job = self.after(
                    self._SHEEN_MS, lambda n=i + 1: self._step_sweep(n))
            except tk.TclError:
                pass
        else:
            # Park with no band so the settled hover surface stays clean.
            self._sheen = -1.0
            self._draw()

    def _stop_sweep(self):
        if self._sweep_job is not None:
            try:
                self.after_cancel(self._sweep_job)
            except (tk.TclError, ValueError):
                pass
            self._sweep_job = None

    # -- RoundedButton-compatible options ------------------------------------

    def configure(self, cnf=None, **kw):
        resize = redraw = False
        if "text" in kw:
            self._text = kw.pop("text"); resize = True
        if "command" in kw:
            self._command = kw.pop("command")
        for k in ("bg", "background"):
            if k in kw:
                v = kw.pop(k)
                # The surface tones mean "unselected"; anything else is the
                # accent this button tints toward when selected.
                self._accent = "" if v in (C["surface"], C["surface_hover"],
                                           C["border"], C["bg"]) else v
                redraw = True
        for k in ("fg", "foreground"):
            if k in kw:
                self._fg = kw.pop(k); redraw = True
        if "icon" in kw:
            self._icon = kw.pop("icon"); resize = True
        if "icon_color" in kw:
            self._icon_fg = kw.pop("icon_color"); redraw = True
        if cnf or kw:
            super().configure(cnf, **kw)
        if resize:
            self._resize_and_draw()
        elif redraw:
            self._draw()
    config = configure


# The "Echo updated" card's see-through colour (its four rounded corners).
_UPDATE_CARD_KEY = "#010102"


class AppWindow:
    _STATUS = {
        "idle":       ("● Ready",         C["success"]),
        "recording":  ("● Recording…",    "#ff5555"),
        "processing": ("⚙ Transcribing…", C["accent"]),
    }

    def __init__(
        self,
        auth,
        on_authenticated: Callable,
        on_sign_out: Callable,
        on_open_config: Callable,
        on_quit: Callable,
        on_hotkey_change: Callable,
        on_refine_hotkey_change: Callable = None,
        on_hotkey_capture: Callable = None,
        on_ptt_hotkey_change: Callable = None,
        on_settings_change: Callable = None,
        on_sign_in: Callable = None,
        db=None,
        stats=None,
        hotkey: str = "alt+v",
        refine_hotkey: str = "alt+r",
        config=None,
        get_input_devices: Callable = None,
        recorder=None,
        transcriber=None,
        voice_trainer=None,
        version: str = "",
    ):
        self._version                 = version
        self._voice_trainer           = voice_trainer
        self._cloud_sync              = None   # set_cloud_sync, after build
        self._auth                    = auth
        self._on_authenticated        = on_authenticated
        self._on_sign_out             = on_sign_out
        self._open_config_cb          = on_open_config
        self._on_quit                 = on_quit
        self._on_hotkey_change        = on_hotkey_change
        self._on_refine_hotkey_change = on_refine_hotkey_change
        self._on_hotkey_capture       = on_hotkey_capture
        self._on_ptt_hotkey_change    = on_ptt_hotkey_change
        self._on_settings_change      = on_settings_change
        self._on_sign_in              = on_sign_in
        self._db                      = db
        self._stats                   = stats
        self._status_worker           = LatestWorker(self._apply_status,
                                                     "status-label")
        self._config                  = config
        self._get_input_devices       = get_input_devices
        self._recorder                = recorder
        self._transcriber             = transcriber
        self._hotkey                  = hotkey.upper()
        self._refine_hotkey           = refine_hotkey.upper()
        self._root: Optional[tk.Tk] = None

        # One coalesced animation state per scroll canvas. Wheel input updates a
        # pixel target; a single scheduled frame eases toward it.
        self._scroll_states = {}
        self._scrollregion_jobs = {}
        self._scroll_cover = None       # {"cover", "end_job"} while scrolling

        # Per-account window sizing. _applied_size is the last size WE set
        # programmatically, so its Configure echo is never mistaken for a user
        # resize. _dash_visible gates persistence: login-screen resizes are
        # transient and never saved.
        self._applied_size = None
        self._dash_visible = False
        self._win_save_job = None
        self._install_default_checked = False

        # Set the moment the window is first shown — app._init_core waits on
        # it so heavy imports/model loads never starve the UI build.
        self.first_paint = threading.Event()

        # Custom Vocabulary / Snippets pages: per-kind UI state (query, which
        # entry is open in the editor, the pane it renders into) and the count
        # labels on the Settings rows that link to them.
        self._lib = {}
        self._lib_count_labels = {}

        # History is cache-first and refreshed without clearing the visible rows.
        self._hist_all = []
        self._history_loading = False
        self._history_last_fetch_started = 0.0
        self._history_dirty = True
        self._history_pending_render = False
        self._history_rendered_once = False
        self._history_fingerprint = None

        # Expanded-row audio player / actions (playback is local-only: the
        # clip exists solely on the machine that dictated it).
        self._retranscribe = None          # attached by app._init_core
        self._engine_meta = None           # () -> {engine, model, language, app_version}
        self._hist_retry_keys = set()
        self._audio_path_cache = {}
        self._wave_cache = {}
        self._player_refs = None           # canvas ids of the drawn player
        self._play_key = None
        self._play_started = 0.0
        self._play_duration = 0.0
        self._play_filled = 0
        self._play_job = None

        # Hotkey recorder state
        self._recording_hotkey        = False
        self._pending_hotkey: Optional[str] = None
        self._recording_refine_hotkey = False
        self._pending_refine_hotkey: Optional[str] = None
        self._recording_ptt_hotkey    = False
        self._pending_ptt_hotkey: Optional[str] = None
        self._hotkeys_suspended       = False
        # A registration warning must survive the 4s "Shortcut updated" flash,
        # or the only sign that a combo didn't take gets wiped off the card.
        self._hotkey_warned           = False
        self._ptt_warned              = False
        self._ptt_hotkey = (getattr(config, "ptt_hotkey", "") or "").upper() \
            if config else ""

    # ── Public API ────────────────────────────────────────────────────────────

    def run(self) -> None:
        # Tell Windows this is its own app (not python.exe) so the taskbar uses
        # OUR icon, not the interpreter's, when running from source.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                brand.APP_USER_MODEL_ID)
        except Exception:
            pass
        # Give that id a name and icon before any notification can fire, or
        # Windows titles the toast with the raw id itself.
        try:
            import app_install
            app_install.register_notification_identity()
        except Exception:
            pass

        self._root = tk.Tk()
        try:
            import crash_watch
            if crash_watch.get():
                crash_watch.get().watch_tk(self._root)
        except Exception as e:
            print(f"[App] Window watch is off: {e}")
        self._root.withdraw()  # hide before Windows has a chance to render the default blank window
        self._root.title(brand.WINDOW_TITLE)
        # Window / taskbar icon — the BrightLink chain mark (logo.ico). Setting it at runtime is
        # what actually changes the visible title-bar + taskbar icon; the exe's
        # embedded icon alone doesn't update a running window.
        try:
            from logo_cache import get_icon_path
            _ico = get_icon_path()
            if _ico:
                self._root.iconbitmap(default=_ico)
        except Exception:
            pass
        self._root.configure(bg=C["bg"])
        # Fully resizable: edges, corners and the maximize box all work. The
        # layout reflows to fill whatever size the user drags to, and the size
        # is remembered per signed-in account (see _on_root_configure).
        self._root.resizable(True, True)
        self._root.minsize(MIN_W, MIN_H)
        self._root.protocol("WM_DELETE_WINDOW", self._hide)
        self._root.bind("<Configure>", self._on_root_configure, add="+")

        self._apply_dark_titlebar()

        try:
            self._build_header()

            self._dash_frame = tk.Frame(self._root, bg=C["bg"])
            self._build_dashboard(self._dash_frame)

            self._login_frame = tk.Frame(self._root, bg=C["bg"])
            self._build_embedded_login()

            # Brief "signing you in" splash shown to returning users while a
            # saved session is restored in the background — so they land on the
            # dashboard without ever seeing the login form.
            self._signing_in_frame = tk.Frame(self._root, bg=C["bg"])
            self._build_signing_in()

            # Impact cards follow the stats store: refresh after every
            # dictation/sync (marshalled to the tk thread) and at midnight.
            if self._stats is not None and not getattr(self, "_stats_listener_added", False):
                self._stats.add_listener(
                    lambda: self._ui_after(0, self._refresh_impact))
                self._stats_listener_added = True
            self._refresh_impact()
            self._schedule_midnight_refresh()

            if self._auth.is_authenticated:
                self._switch_to_dashboard()
                self._fire_authenticated()
            elif self._auth.has_saved_session():
                # Returning user: a saved session exists but hasn't restored yet
                # (the network token refresh runs async so it never blocks first
                # paint). Show a short "signing you in" splash and restore in the
                # background, promoting to the dashboard the moment it succeeds —
                # so the login form is never shown on a normal launch. If the
                # restore can't complete within the grace window (slow Wi-Fi
                # after a cold boot, or offline) the form is revealed so the user
                # isn't stuck; the retry keeps running and still promotes if the
                # network recovers. (Definitive auth failures delete the file,
                # so the loop stops and the form is the correct final state.)
                self._switch_to_signing_in()
                # A restore that lands after the retry loop stopped waiting for
                # it still promotes — a cold boot (app starts before the NIC is
                # up) routinely finishes late, and without this the app ends up
                # authenticated while the login form is on screen.
                try:
                    self._auth.set_restore_listener(
                        lambda: self._ui_after(0, self._promote_restored_session))
                except Exception:
                    pass
                self._start_session_restore_retry()
                self._signing_in_reveal_job = self._root.after(
                    _SIGNIN_GRACE_MS, self._reveal_login_if_pending)
            else:
                # No saved session — first run or after sign-out: show the form.
                self._switch_to_login()

        except Exception:
            import traceback
            tb = traceback.format_exc()
            print(f"[AppWindow] Startup error:\n{tb}")
            # Show the error in-window instead of leaving a blank window
            self._root.geometry(f"{WINDOW_W}x480+100+100")
            err_frame = tk.Frame(self._root, bg=C["bg"])
            err_frame.pack(fill="both", expand=True, padx=16, pady=16)
            tk.Label(
                err_frame, text=f"{brand.PRODUCT_NAME} - Startup Error",
                fg=C["error"], bg=C["bg"],
                font=("Segoe UI", 12, "bold"), anchor="w",
            ).pack(fill="x", pady=(0, 8))
            tk.Label(
                err_frame, text=tb,
                fg=C["subtext"], bg=C["bg"],
                font=("Courier New", 8), anchor="w",
                justify="left", wraplength=388,
            ).pack(fill="both", expand=True)

        # Force all pending geometry/paint then show the fully-built window.
        try:
            self._root.update()
        except Exception:
            pass
        self._root.deiconify()
        # Re-apply after the window is mapped — DWM caption attributes set while
        # the window was withdrawn don't always stick, leaving a white title bar.
        self._apply_dark_titlebar()
        self.first_paint.set()

        # Pre-draw cached History shortly after first paint so its first click is
        # only a frame raise, not a network request plus widget construction.
        self._root.after(75, self._prime_history)

        self._root.mainloop()
        # Destroy after mainloop exits (quit() was called on sign-out)
        try:
            self._root.destroy()
        except Exception:
            pass
        self._root = None
        # Cached PhotoImages die with the interpreter — drop them so a future
        # root never touches images bound to this one.
        try:
            import ui_render
            ui_render.clear_cache()
        except Exception:
            pass

    def attach_audio(self, recorder=None, transcriber=None,
                     retranscribe=None, engine_meta=None) -> None:
        """Late-bind the audio subsystem. The pipeline is built on a
        background thread after first paint (see app._init_core), so these
        arrive a moment after construction; every use site already guards
        for None in the meantime."""
        if recorder is not None:
            self._recorder = recorder
        if transcriber is not None:
            self._transcriber = transcriber
        if retranscribe is not None:
            self._retranscribe = retranscribe
        if engine_meta is not None:
            self._engine_meta = engine_meta

    def _repaint_all(self, erase: bool = False) -> None:
        """Synchronous full repaint of the whole window tree:
        RDW_INVALIDATE|RDW_ALLCHILDREN|RDW_UPDATENOW from the top-level HWND.
        Safe only while nothing carries WS_EX_COMPOSITED (synchronous repaints
        live-lock under that style).

        erase=True adds RDW_ERASE|RDW_FRAME. Repaint-over (the default) only
        clears pixels some widget draws over — after a page swap that GREW the
        window, the newly exposed strip has no widget above it, so the previous
        page's bits survive there. That strip is the login ghost. Erase costs a
        background flash, which is invisible when the whole page is changing
        anyway, so every page swap heals with erase=True."""
        try:
            hwnd = self._top_hwnd()
            if not hwnd:
                # RedrawWindow(NULL) means the DESKTOP — repainting the whole
                # screen instead of this app. Do nothing rather than that.
                return
            ctypes.windll.user32.RedrawWindow(
                hwnd, None, None, 0x585 if erase else 0x181)
        except Exception:
            pass

    def _enforce_live_exclusive(self, key: str, value: bool) -> None:
        """Live Typing and Live Captions are mutually exclusive: both consume
        the same streaming hypothesis, and with Live Typing on the words are
        already appearing in the target app so a caption bar is redundant.
        Switching either ON switches the other OFF (and persists it)."""
        if not value:
            return
        other = "live_captions" if key == "live_inject" else "live_inject"
        pill = getattr(self, "_setting_pills", {}).get(other)
        if pill is None or not pill.get():
            return
        pill.set(False)
        var = getattr(self, "_setting_vars", {}).get(other)
        if var is not None:
            var.set(False)
        if self._on_settings_change:
            self._on_settings_change(other, False)

    def show(self) -> None:
        self._ui_after(0, self._do_show)

    def _do_show(self) -> None:
        self._root.deiconify()
        try:
            u32 = ctypes.windll.user32
            # GetAncestor(GA_ROOT) resolves the real top-level for our root
            # (winfo_id alone can be a child HWND; FindWindowW by title could
            # hit another process's window during an update handoff).
            hwnd = self._top_hwnd()
            HWND_TOPMOST   = -1
            HWND_NOTOPMOST = -2
            SWP_NOMOVE     = 0x0002
            SWP_NOSIZE     = 0x0001
            u32.ShowWindow(hwnd, 9)   # SW_RESTORE — un-minimise first
            u32.ShowWindow(hwnd, 5)   # SW_SHOW    — un-hide if withdrawn to tray
            # Flash TOPMOST→NOTOPMOST: bypasses Windows focus-steal prevention.
            # Must happen after ShowWindow so the window is visible when raised.
            u32.SetWindowPos(hwnd, HWND_TOPMOST,   0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            u32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            u32.SetForegroundWindow(hwnd)
        except Exception:
            self._root.lift()
            self._root.focus_force()
        on_shown = getattr(self, "on_shown", None)
        if on_shown:
            on_shown((self._root.winfo_rootx() + self._root.winfo_width() // 2,
                      self._root.winfo_rooty() + self._root.winfo_height() // 2))

    def update_status(self, state: str) -> None:
        """Called on the hotkey thread at every press, before capture starts.
        A Tk call from another thread waits until the Tk loop is free, so the
        hand-off to the loop happens on a worker and this returns at once."""
        if self._root and hasattr(self, "_status_lbl"):
            self._status_worker.submit(state)

    def _apply_status(self, state: str) -> None:
        text, color = self._STATUS.get(state, ("● Ready", C["success"]))
        self._ui_after(0, lambda: self._status_lbl.configure(text=text, fg=color))

    def _ui_after(self, delay_ms: int, callback, *args) -> None:
        """Schedule a UI callback from a background thread. Drops the update
        silently if the mainloop has already exited (RuntimeError) or the root
        was destroyed (tk.TclError) — e.g. app closed while a daemon thread
        was still in flight; otherwise the excepthook logs it as a crash."""
        root = self._root
        if not root:
            return
        try:
            root.after(delay_ms, callback, *args)
        except (tk.TclError, RuntimeError):
            pass

    # ── Windows dark title bar ────────────────────────────────────────────────

    # Title-bar colours (Windows 11). Caption is a grey that matches the app's
    # card surface instead of the default white; text stays white.
    _TITLEBAR_GREY = "#1a1a1a"

    @staticmethod
    def _colorref(hex_color: str) -> int:
        """#RRGGBB → Win32 COLORREF (0x00BBGGRR)."""
        h = hex_color.lstrip("#")
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        return (b << 16) | (g << 8) | r

    def _apply_dark_titlebar(self) -> None:
        try:
            DWMWA_USE_IMMERSIVE_DARK_MODE = 20
            DWMWA_BORDER_COLOR = 34    # Windows 11 build 22000+
            DWMWA_CAPTION_COLOR = 35   # Windows 11 build 22000+
            DWMWA_TEXT_COLOR = 36
            u32 = ctypes.windll.user32
            # OUR root's top-level HWND (GetAncestor GA_ROOT) — never resolve
            # by title: the popup Toplevel and other processes (update
            # handoff, dev + installed) can all be titled "FTC Whisper", so a
            # title lookup applied styles to the wrong window at random.
            hwnd = self._top_hwnd()
            dwm = ctypes.windll.dwmapi

            def _set(attr, value):
                dwm.DwmSetWindowAttribute(
                    hwnd, attr,
                    ctypes.byref(ctypes.c_int(value)), ctypes.sizeof(ctypes.c_int),
                )

            _set(DWMWA_USE_IMMERSIVE_DARK_MODE, 1)
            # Explicit grey caption + white text (falls through harmlessly on
            # Windows 10, which doesn't support these attributes). The border
            # is a deliberate light-grey edge (not the near-black background)
            # so the window outline stays visible against a dark desktop —
            # matching it to the background made the window edge invisible.
            _set(DWMWA_CAPTION_COLOR, self._colorref(self._TITLEBAR_GREY))
            _set(DWMWA_TEXT_COLOR, self._colorref("#ffffff"))
            _set(DWMWA_BORDER_COLOR, self._colorref(C["window_edge"]))

            # NOTE: no WS_EX_COMPOSITED anywhere. It was tried on the
            # top-level (v1.6.26) and on the scroll canvases: both variants
            # left stale pixels on tab raises because invalidation never
            # reliably reached the buffered subtree, and RDW_UPDATENOW
            # live-locks under the style so no synchronous heal is possible.
            # Uncomposited, every ghost is fixable with plain synchronous
            # RedrawWindow calls (see _repaint/_repaint_all).
        except Exception:
            pass

    # ── Header ────────────────────────────────────────────────────────────────

    def _build_header(self) -> None:
        # Wrap header + divider in a container so it can be hidden during login
        self._header_outer = tk.Frame(self._root, bg=C["bg"])

        # Spacing above the logo is a named gap (logo_top); the space below it
        # belongs to the search bar's gap, so the header carries none.
        header = tk.Frame(self._header_outer, bg=C["bg"])
        header.pack(fill="x", pady=(self._gap("logo_top"), 0))
        self._gap_widget("logo_top", header)

        # The BrightLink | Echo lockup, centred on the WINDOW. It used to be
        # packed beside the gear, which centred it in the space left of the
        # gear and put it visibly off-centre.
        from logo_cache import get_lockup_photo
        self._logo_photo = get_lockup_photo(self._root, C["bg"], height=42)

        if self._logo_photo:
            tk.Label(header, image=self._logo_photo, bg=C["bg"]).pack()
        else:
            tk.Label(
                header, text=brand.PRODUCT_NAME,
                fg=C["accent"], bg=C["bg"],
                font=("Segoe UI", 22, "bold"),
            ).pack()

        # Gear: pinned to the right edge with place(), so it takes no room
        # from the lockup's centring.
        self._gear_btn = tk.Label(
            header, text="⚙",
            fg=C["subtext"], bg=C["bg"],
            font=("Segoe UI", 17), cursor="hand2", padx=12,
        )
        self._gear_btn.place(relx=1.0, rely=0.5, x=-4, anchor="e")
        self._gear_btn.bind("<Button-1>", lambda _e: self._switch_dash_tab("settings"))
        self._gear_btn.bind("<Enter>",    lambda _e: self._gear_btn.configure(fg=C["text"]))
        self._gear_btn.bind("<Leave>",    lambda _e: self._gear_btn.configure(
            fg=C["accent"] if getattr(self, "_current_tab", "") == "settings" else C["subtext"]))

        # No hairline under the lockup: on the dashboard the one separation line
        # sits below the search bar (Ryan's layout: logos, bar, then the line),
        # and the login/splash screens read fine without it.

    # ── Universal search ───────────────────────────────────────────────────────
    #
    # A single bar under the header that searches every page and setting and,
    # on demand, asks the AI about the app. Typing filters the catalogue built
    # by the tabs below (each toggle/link registers itself); a result jumps
    # straight to that page, or to Settings filtered to that card. Ask AI sends
    # the question plus the catalogue to the same refiner the popup uses and
    # shows a short, app-scoped answer with jump chips.
    #
    # The results float in a placed panel over the content area rather than a
    # Toplevel — every Toplevel in this app has cost a Z-order or DPI bug, and a
    # placed child inherits the window's own coordinate space and theme.

    _USEARCH_PLACE = "Search settings, features, or ask AI…"

    def _build_universal_search(self, parent: tk.Frame) -> None:
        host = tk.Frame(parent, bg=C["bg"])
        host.pack(fill="x", pady=(self._gap("logo_search"), 0))
        self._gap_widget("logo_search", host)
        self._usearch_host = host
        self._usearch_panel = None
        self._usearch_query = ""
        self._usearch_results = []
        self._usearch_ai = None
        self._usearch_job = None
        # Context: the one bar changes what it does per page. "universal" (Home
        # / Learning / Hotkey) jumps to pages/settings and asks AI; "filter"
        # (History / Settings / the library pages) filters that page's own list
        # in place, like the search bars it replaced. Ask AI works in both.
        self._usearch_mode = "universal"
        self._usearch_filter = None
        self._usearch_placeholder = self._USEARCH_PLACE
        # The chevron pins the jump/Ask AI dropdown open on any page; the panel
        # otherwise appears in filter mode only when the page found no matches.
        self._usearch_force_dropdown = False
        self._usearch_filter_hits = None

        height = 42
        cv = tk.Canvas(host, height=height, bg=C["bg"], highlightthickness=0,
                       bd=0)
        cv.pack(fill="x", padx=20)
        self._usearch_cv = cv
        inner = tk.Frame(cv, bg=C["input_bg"])

        # Crisp PIL magnifier rather than a hand-drawn canvas oval.
        mag = None
        try:
            mimg = ui_render.icon_glyph(inner, "search", 17, C["subtext"],
                                        bg=C["input_bg"])
        except Exception:
            mimg = None
        if mimg is not None:
            self._usearch_mag_img = mimg
            mag = tk.Label(inner, image=mimg, bg=C["input_bg"])
        else:
            mag = tk.Canvas(inner, width=18, height=18, bg=C["input_bg"],
                            highlightthickness=0, bd=0)
            mag.create_oval(4, 4, 12, 12, outline=C["subtext"], width=1.5)
            mag.create_line(11.5, 11.5, 15.5, 15.5, fill=C["subtext"],
                            width=1.5, capstyle="round")
        mag.pack(side="left", padx=(15, 8))

        # Chevron on the far right toggles the jump/Ask AI dropdown open on any
        # page. Packed before Ask AI so it sits to its right.
        self._usearch_caret_imgs = {}
        for _st in ("chevron_down", "chevron_up"):
            try:
                self._usearch_caret_imgs[_st] = ui_render.icon_glyph(
                    inner, _st, 16, C["subtext"], bg=C["input_bg"])
            except Exception:
                self._usearch_caret_imgs[_st] = None
        caret = tk.Label(inner, bg=C["input_bg"], cursor="hand2")
        if self._usearch_caret_imgs.get("chevron_down") is not None:
            caret.configure(image=self._usearch_caret_imgs["chevron_down"])
        else:
            caret.configure(text="▾", fg=C["subtext"], font=("Segoe UI", 10))
        caret.pack(side="right", padx=(0, 14))
        caret.bind("<Button-1>", self._usearch_toggle_dropdown)
        caret.bind("<Enter>", lambda _e: self._usearch_caret_colour(C["text"]))
        caret.bind("<Leave>", lambda _e: self._usearch_caret_colour(C["subtext"]))
        self._usearch_caret = caret

        # Ask AI on the right — a crisp PIL sparkle icon plus native ClearType
        # text, not a filled pill, matching the CRM's search bar. Clicking it
        # (or Enter on a question) runs Ask AI.
        askf = tk.Frame(inner, bg=C["input_bg"], cursor="hand2")
        askf.pack(side="right", padx=(6, 6))
        spark = None
        try:
            spark = ui_render.icon_glyph(askf, "sparkle", 15, C["accent"],
                                         bg=C["input_bg"])
        except Exception:
            spark = None
        ask_widgets = [askf]
        if spark is not None:
            self._usearch_spark_img = spark      # keep a ref so it is not GC'd
            spl = tk.Label(askf, image=spark, bg=C["input_bg"], cursor="hand2")
            spl.pack(side="left", padx=(0, 5))
            ask_widgets.append(spl)
        askt = tk.Label(askf, text="Ask AI", fg=C["accent"], bg=C["input_bg"],
                        font=("Segoe UI", 10, "bold"), cursor="hand2")
        askt.pack(side="left")
        ask_widgets.append(askt)
        for _wdg in ask_widgets:
            _wdg.bind("<Button-1>", self._usearch_ask_ai)
            _wdg.bind("<Enter>", lambda _e: askt.configure(fg=C["accent_hover"]))
            _wdg.bind("<Leave>", lambda _e: askt.configure(fg=C["accent"]))
        self._usearch_ask_btn = askf

        # takefocus=0 so the bar never grabs focus on Tab or when the window is
        # re-activated — it only ever activates when the user clicks it or
        # starts typing (both call focus_set explicitly). That is what keeps it
        # passive while the user just clicks around the app.
        entry = tk.Entry(inner, bg=C["input_bg"], fg=C["subtext"], relief="flat",
                         bd=0, highlightthickness=0, insertbackground=C["text"],
                         font=("Segoe UI", 11), takefocus=0)
        entry.insert(0, self._usearch_placeholder)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self._usearch_entry = entry

        win = cv.create_window(2, height // 2, window=inner, anchor="w")
        st = {"focus": False, "img": None}

        def _draw(_e=None):
            w = cv.winfo_width()
            if w <= 1:
                return
            cv.delete("bg")
            outline = C["accent"] if st["focus"] else C["border"]
            # Crisp PIL-rendered field (supersampled, cached) rather than the
            # canvas polygon — always high-res, like the app's cards.
            img = None
            try:
                img = ui_render.round_rect(cv, w, height, 11, C["input_bg"],
                                           outline, 1, C["bg"])
            except Exception:
                img = None
            if img is not None:
                st["img"] = img            # keep a ref so it is not GC'd
                cv.create_image(0, 0, image=img, anchor="nw", tags="bg")
            else:
                _rr(cv, 1, 1, w - 1, height - 1, 11, fill=C["input_bg"],
                    outline=outline, width=1, tags="bg")
            cv.tag_lower("bg")
            cv.itemconfigure(win, width=w - 4)

        cv.bind("<Configure>", _draw)

        def _focus_in(_e):
            if entry.get() == self._usearch_placeholder:
                entry.delete(0, "end")
                entry.configure(fg=C["text"])
            st["focus"] = True
            _draw()
            self._usearch_refresh_panel()

        def _focus_out(_e):
            st["focus"] = False
            _draw()
            self._root.after(170, self._maybe_hide_usearch)

        def _key(_e):
            raw = entry.get()
            q = "" if raw == self._usearch_placeholder else raw.strip()
            if self._usearch_job is not None:
                try:
                    self._root.after_cancel(self._usearch_job)
                except tk.TclError:
                    pass
            self._usearch_job = self._root.after(
                90, lambda: self._usearch_update(q))

        entry.bind("<FocusIn>", _focus_in)
        entry.bind("<FocusOut>", _focus_out)
        entry.bind("<KeyRelease>", _key)
        entry.bind("<Return>", self._usearch_enter)
        entry.bind("<Escape>", self._usearch_escape)
        # A click anywhere on the field puts the cursor in it, ready to type.
        cv.bind("<Button-1>", lambda _e: entry.focus_set())
        mag.bind("<Button-1>", lambda _e: entry.focus_set())
        inner.bind("<Button-1>", lambda _e: entry.focus_set())

        # Type-anywhere: start typing on the dashboard and it lands in the bar,
        # even without clicking it first.
        self._root.bind("<Key>", self._usearch_type_anywhere, add="+")
        # Clicking anywhere that is NOT the bar blurs it, so it drops back to
        # the passive grey look instead of staying accent-bordered (a click on a
        # Label/Canvas never moves focus on its own, so the entry would keep it).
        self._root.bind("<Button-1>", self._usearch_click_outside, add="+")

    def _usearch_click_outside(self, event):
        ent = getattr(self, "_usearch_entry", None)
        if ent is None:
            return
        # Inside the bar or its panel? Then leave everything as it is.
        node = event.widget
        host = getattr(self, "_usearch_host", None)
        panel = getattr(self, "_usearch_panel", None)
        while node is not None:
            if node is host or node is panel:
                return
            node = getattr(node, "master", None)
        # Clicked outside: close a chevron-pinned dropdown.
        if getattr(self, "_usearch_force_dropdown", False):
            self._usearch_force_dropdown = False
            self._set_usearch_caret(False)
            self._usearch_refresh_panel()
        # And blur the entry if it had focus (another text field takes focus by
        # itself, so leave that case alone).
        try:
            focused = self._root.focus_get() is ent
        except Exception:
            focused = False
        if focused and not isinstance(event.widget,
                                      (tk.Entry, tk.Text, tk.Spinbox)):
            try:
                self._root.focus_set()
            except tk.TclError:
                pass

    def _usearch_type_anywhere(self, event):
        """Route a printable keystroke into the search bar when nothing else is
        being typed into. Skipped when a text field already has focus, a
        modifier shortcut is held, or a hotkey is being captured — so it never
        eats a key meant for somewhere else."""
        host = getattr(self, "_usearch_host", None)
        ent = getattr(self, "_usearch_entry", None)
        if host is None or ent is None:
            return
        try:
            if not host.winfo_ismapped():
                return          # not on the dashboard (login / splash)
        except tk.TclError:
            return
        if getattr(self, "_recording_hotkey", False):
            return
        try:
            fw = self._root.focus_get()
        except Exception:
            fw = None
        if fw is ent:
            return              # already typing in the bar
        if isinstance(fw, (tk.Entry, tk.Text, tk.Spinbox)):
            return              # another field owns the keystroke
        # Ctrl (0x4) or Alt (0x20000, Windows) held → it's a shortcut, not text.
        if event.state & 0x0004 or event.state & 0x20000:
            return
        ch = event.char
        if not ch or len(ch) != 1 or ord(ch) < 32 or ord(ch) == 127:
            return              # non-printable (arrows, Enter, Backspace, …)
        ent.focus_set()
        if ent.get() == self._usearch_placeholder:
            ent.delete(0, "end")
            ent.configure(fg=C["text"])
        ent.insert("end", ch)
        ent.icursor("end")
        self._usearch_update(ent.get())
        return "break"

    def _usearch_update(self, query: str) -> None:
        q = (query or "").strip()
        # New typing supersedes any Ask AI answer on screen.
        if q != self._usearch_query:
            self._usearch_ai = None
        self._usearch_query = q

        # Filter mode: drive the current page's own filter in place, exactly
        # like the search bar this one replaced.
        if self._usearch_mode == "filter" and self._usearch_filter is not None:
            try:
                self._usearch_filter(q)
            except Exception:
                pass
        self._usearch_refresh_panel()

    def _usearch_universal_results(self, q: str):
        """Jump matches for the query, or — with an empty query (chevron opened
        with nothing typed) — the pages, so the dropdown is a quick nav menu."""
        if q:
            return app_search.match_entries(q, self._search_catalogue, limit=8)
        return [e for e in self._search_catalogue
                if e.get("kind") == "page"][:8]

    def _usearch_show_dropdown(self) -> bool:
        """Whether the jump/Ask AI dropdown should be on screen right now."""
        if self._usearch_ai is not None:
            return True
        if self._usearch_force_dropdown:
            return True
        if self._usearch_mode == "filter":
            # Fall back to the dropdown only when the page found no matches.
            hits = getattr(self, "_usearch_filter_hits", None)
            return bool(self._usearch_query and hits == 0)
        return bool(self._usearch_query)

    def _usearch_refresh_panel(self) -> None:
        if self._usearch_show_dropdown():
            self._usearch_results = self._usearch_universal_results(
                self._usearch_query)
            self._render_usearch_panel()
        else:
            self._usearch_results = []
            self._hide_usearch_panel()

    def _usearch_toggle_dropdown(self, _e=None):
        self._usearch_force_dropdown = not self._usearch_force_dropdown
        self._set_usearch_caret(self._usearch_force_dropdown)
        self._usearch_refresh_panel()
        return "break"

    def _set_usearch_caret(self, open_: bool) -> None:
        caret = getattr(self, "_usearch_caret", None)
        if caret is None:
            return
        imgs = getattr(self, "_usearch_caret_imgs", {})
        img = imgs.get("chevron_up" if open_ else "chevron_down")
        try:
            if img is not None:
                caret.configure(image=img)
            else:
                caret.configure(text="▴" if open_ else "▾")
        except tk.TclError:
            pass

    def _usearch_caret_colour(self, colour: str) -> None:
        caret = getattr(self, "_usearch_caret", None)
        if caret is None:
            return
        try:
            if caret.cget("image"):
                return          # image glyph — colour is baked in
            caret.configure(fg=colour)
        except tk.TclError:
            pass

    def _usearch_enter(self, _e=None):
        q = self._usearch_query.strip()
        if not q:
            return "break"
        # Filter mode: the page is already filtered; Enter only reaches for AI
        # when what was typed reads as a question.
        if self._usearch_mode == "filter":
            if app_search.looks_like_question(q):
                self._usearch_ask_ai()
            return "break"
        if self._usearch_results and not app_search.looks_like_question(q):
            self._usearch_navigate(self._usearch_results[0])
        else:
            self._usearch_ask_ai()
        return "break"

    def _usearch_escape(self, _e=None):
        self._usearch_force_dropdown = False
        self._set_usearch_caret(False)
        self._hide_usearch_panel()
        self._clear_usearch_entry(defocus=True)
        return "break"

    def _usearch_ask_ai(self, _e=None):
        q = self._usearch_query.strip()
        if not q:
            return "break"
        refiner = getattr(self, "_ai_refiner", None)
        if refiner is None or not getattr(refiner, "is_available", False):
            self._usearch_ai = ("answer",
                                "Add an OpenRouter or Anthropic key in Settings "
                                "to use Ask AI.")
            self._render_usearch_panel()
            return "break"
        self._usearch_ai = "thinking"
        self._render_usearch_panel()
        token = q

        def _work():
            try:
                prompt = app_search.help_prompt(self._search_catalogue)
                ans = refiner.refine(q, custom_prompt=prompt)
            except Exception as exc:
                print(f"[AppWindow] Ask AI failed: {exc}")
                ans = ""
            self._ui_after(0, lambda: self._usearch_ai_done(token, ans))

        threading.Thread(target=_work, daemon=True).start()
        return "break"

    def _usearch_ai_done(self, token: str, ans: str) -> None:
        if token != self._usearch_query.strip():
            return          # the query moved on while the model was thinking
        ans = (ans or "").strip()
        self._usearch_ai = ("answer", ans or "No answer, try rephrasing.")
        self._render_usearch_panel()

    # ── Results panel ────────────────────────────────────────────────────────

    def _usearch_panel_widget(self) -> tk.Frame:
        p = getattr(self, "_usearch_panel", None)
        if p is not None:
            try:
                if p.winfo_exists():
                    return p
            except tk.TclError:
                pass
        p = tk.Frame(self._dash_frame, bg=C["surface"], highlightthickness=1,
                     highlightbackground=C["border"], highlightcolor=C["border"])
        self._usearch_panel = p
        return p

    def _render_usearch_panel(self) -> None:
        # Whether the panel shows is decided by _usearch_refresh_panel / the
        # Ask AI handlers; this just draws the current state.
        p = self._usearch_panel_widget()
        for w in p.winfo_children():
            w.destroy()

        # Ask AI trigger / answer at the top.
        ai = self._usearch_ai
        if ai == "thinking":
            tk.Label(p, text="✦  Thinking…", fg=C["accent"], bg=C["surface"],
                     font=("Segoe UI", 9), anchor="w").pack(
                         fill="x", padx=14, pady=(10, 8))
        elif isinstance(ai, tuple) and ai[0] == "answer":
            tk.Label(p, text=ai[1], fg=C["text"], bg=C["surface"],
                     font=("Segoe UI", 9), anchor="w", justify="left",
                     wraplength=self._usearch_wrap()).pack(
                         fill="x", padx=14, pady=(10, 6))
            chips = app_search.linked_entries(ai[1], self._search_catalogue)
            if chips:
                crow = tk.Frame(p, bg=C["surface"])
                crow.pack(fill="x", padx=12, pady=(0, 8))
                for e in chips:
                    self._usearch_chip(crow, e)
        elif self._usearch_query:
            # Only offer "Ask AI: <q>" when there is a query to ask about.
            self._usearch_ask_row(p)

        results = self._usearch_results
        if results:
            self._usearch_divider(p)
            tk.Label(p, text="JUMP TO", fg=C["subtext"], bg=C["surface"],
                     font=("Segoe UI", 7, "bold"), anchor="w").pack(
                         fill="x", padx=14, pady=(6, 2))
            for e in results:
                self._usearch_result_row(p, e)
        elif not ai and self._usearch_query:
            tk.Label(p, text="No matches, press Enter to ask AI",
                     fg=C["subtext"], bg=C["surface"], font=("Segoe UI", 9),
                     anchor="w").pack(fill="x", padx=14, pady=(0, 10))

        self._show_usearch_panel()

    def _usearch_wrap(self) -> int:
        try:
            w = self._usearch_host.winfo_width() - 68
        except tk.TclError:
            w = 360
        return max(200, w)

    def _usearch_divider(self, parent) -> None:
        tk.Frame(parent, bg=C["divider"], height=1).pack(fill="x", padx=12)

    def _usearch_ask_row(self, parent) -> None:
        row = tk.Frame(parent, bg=C["surface"], cursor="hand2")
        row.pack(fill="x")
        q = self._usearch_query
        lbl = tk.Label(row, text=f"✦   Ask AI:  “{q}”", fg=C["accent"],
                       bg=C["surface"], font=("Segoe UI", 9), anchor="w")
        lbl.pack(fill="x", padx=14, pady=9)
        self._usearch_hover(row, (row, lbl), self._usearch_ask_ai)

    def _usearch_chip(self, parent, entry: dict) -> None:
        chip = tk.Label(parent, text=f"  {entry['title']}  ›  ",
                        fg=C["text"], bg=C["input_bg"], font=("Segoe UI", 8),
                        cursor="hand2")
        chip.pack(side="left", padx=(0, 6), pady=2)
        chip.bind("<Button-1>", lambda _e, en=entry: self._usearch_navigate(en))

    def _usearch_result_row(self, parent, entry: dict) -> None:
        row = tk.Frame(parent, bg=C["surface"], cursor="hand2")
        row.pack(fill="x")
        col = tk.Frame(row, bg=C["surface"])
        col.pack(side="left", fill="x", expand=True, padx=14, pady=6)
        title = tk.Label(col, text=entry.get("title", ""), fg=C["text"],
                         bg=C["surface"], font=("Segoe UI", 9), anchor="w")
        title.pack(anchor="w")
        kind = entry.get("kind")
        loc = entry.get("location") or ""
        tag = "Page" if kind == "page" else (f"Setting · {loc}" if loc
                                             else "Setting")
        tagl = tk.Label(row, text=tag, fg=C["subtext"], bg=C["surface"],
                        font=("Segoe UI", 8))
        tagl.pack(side="right", padx=(0, 14))
        self._usearch_hover(row, (row, col, title, tagl),
                            lambda _e=None, en=entry: self._usearch_navigate(en))

    def _usearch_hover(self, row, widgets, action) -> None:
        def _enter(_e):
            for w in widgets:
                try:
                    w.configure(bg=C["surface_hover"])
                except tk.TclError:
                    pass

        def _leave(_e):
            for w in widgets:
                try:
                    w.configure(bg=C["surface"])
                except tk.TclError:
                    pass
        for w in widgets:
            w.bind("<Enter>", _enter)
            w.bind("<Leave>", _leave)
            w.bind("<Button-1>", action)

    def _show_usearch_panel(self) -> None:
        p = getattr(self, "_usearch_panel", None)
        host = getattr(self, "_usearch_host", None)
        if p is None or host is None:
            return
        try:
            hh = host.winfo_height() or host.winfo_reqheight()
            y = host.winfo_y() + hh + 2
        except tk.TclError:
            return
        # relwidth spans the dashboard, minus the 20px gutter on each side that
        # the search bar itself keeps — so the panel edges line up with the bar
        # without depending on a realised pixel width.
        try:
            p.place(in_=self._dash_frame, x=20, y=y, relwidth=1.0, width=-40)
            p.lift()
        except tk.TclError:
            pass

    def _hide_usearch_panel(self) -> None:
        p = getattr(self, "_usearch_panel", None)
        if p is None:
            return
        try:
            p.place_forget()
        except tk.TclError:
            pass

    def _maybe_hide_usearch(self) -> None:
        # Keep the panel up while the AI answer is on screen, while the chevron
        # has it pinned, or while the pointer is inside the panel or the search
        # bar (a result click lands here first). Otherwise it lost focus for
        # real — hide it.
        if self._usearch_ai is not None or self._usearch_force_dropdown:
            return
        try:
            if self._root.focus_get() is self._usearch_entry:
                return
            x, y = self._root.winfo_pointerxy()
            under = self._root.winfo_containing(x, y)
        except (tk.TclError, KeyError):
            under = None
        p = getattr(self, "_usearch_panel", None)
        host = getattr(self, "_usearch_host", None)
        w = under
        while w is not None:
            if w is p or w is host:
                return
            w = getattr(w, "master", None)
        self._hide_usearch_panel()
        self._restore_usearch_placeholder()

    def _restore_usearch_placeholder(self) -> None:
        ent = getattr(self, "_usearch_entry", None)
        if ent is None:
            return
        try:
            if not ent.get().strip():
                ent.delete(0, "end")
                ent.insert(0, self._usearch_placeholder)
                ent.configure(fg=C["subtext"])
        except tk.TclError:
            pass

    def _clear_usearch_entry(self, defocus: bool = False) -> None:
        self._usearch_query = ""
        self._usearch_ai = None
        self._usearch_results = []
        self._usearch_force_dropdown = False
        self._set_usearch_caret(False)
        ent = getattr(self, "_usearch_entry", None)
        if ent is None:
            return
        try:
            ent.delete(0, "end")
            if defocus:
                ent.insert(0, self._usearch_placeholder)
                ent.configure(fg=C["subtext"])
                self._root.focus_set()
        except tk.TclError:
            pass

    def _usearch_navigate(self, entry: dict) -> None:
        self._hide_usearch_panel()
        self._clear_usearch_entry(defocus=True)
        tgt = entry.get("target") if entry else None
        if not tgt:
            return
        if tgt[0] == "tab":
            self._switch_dash_tab(tgt[1])
        elif tgt[0] == "setting":
            _, tab, title = tgt
            self._switch_dash_tab(tab)
            if tab == "settings":
                self._focus_setting(title)

    def _focus_setting(self, title: str) -> None:
        """Open Settings filtered to one card (or section). The one top bar is
        now the settings search, so drive it: show the title and filter to it."""
        q = (title or "").strip()
        ent = getattr(self, "_usearch_entry", None)
        if ent is not None:
            try:
                ent.delete(0, "end")
                ent.insert(0, title)
                ent.configure(fg=C["text"])
            except tk.TclError:
                pass
        self._usearch_query = q
        try:
            self._apply_settings_search(q.lower())
        except Exception:
            pass

    def _usearch_apply_page(self, name: str) -> None:
        """Retune the one search bar for the page just opened: filter mode with
        that page's own filter (History / Settings / the library pages), or
        universal jump + Ask AI everywhere else. Clears whatever was typed and
        resets the page's filter so it opens unfiltered."""
        ps = getattr(self, "_page_search", None)
        spec = ps.get(name) if ps else None
        if spec:
            self._usearch_mode = "filter"
            self._usearch_filter = spec["filter"]
            self._usearch_placeholder = spec["placeholder"]
        else:
            self._usearch_mode = "universal"
            self._usearch_filter = None
            self._usearch_placeholder = self._USEARCH_PLACE
        self._usearch_query = ""
        self._usearch_ai = None
        self._usearch_results = []
        self._usearch_force_dropdown = False
        self._usearch_filter_hits = None
        self._set_usearch_caret(False)
        self._hide_usearch_panel()
        ent = getattr(self, "_usearch_entry", None)
        if ent is not None:
            try:
                if self._root.focus_get() is ent:
                    self._root.focus_set()      # blur so the placeholder shows
            except Exception:
                pass
            try:
                ent.delete(0, "end")
                ent.insert(0, self._usearch_placeholder)
                ent.configure(fg=C["subtext"])
            except tk.TclError:
                pass
        # Reset the page's own filter so it opens showing everything.
        if spec:
            try:
                spec["filter"]("")
            except Exception:
                pass

    # ── Dashboard shell ───────────────────────────────────────────────────────

    # The dashboard's tabs: (page, label, glyph). Drawn as BrightLink's own
    # tab strip (bookmark_tabs), so the CRM and this app share one design.
    _DASH_TABS = (
        ("home", "Home", "home"),
        ("learning", "Learning", "brain"),
        ("hotkey", "Hotkey", "keyboard"),
        ("history", "History", "history"),
    )
    # Full pages reached from a tab rather than from the strip itself. Their
    # tab stays lit while they are open, so the user can see where they are.
    _TAB_OF_PAGE = {
        "vocabulary": "learning",
        "snippets": "learning",
        "phrases": "learning",
    }

    def _build_dashboard(self, parent: tk.Frame) -> None:
        # Universal search sits between the header and the tabs, spanning the
        # window. The catalogue it searches is filled as the tabs below build
        # their cards (each toggle/link registers itself), then topped with the
        # pages themselves.
        self._search_catalogue = []
        # page name -> {"placeholder", "filter"} for the one bar's filter mode.
        self._page_search = {}
        self._build_universal_search(parent)

        # Ryan's layout: logos, then the search bar directly beneath them, then
        # a separation line, then the tabs. C["border"] (not the near-invisible
        # divider) so the line actually reads.
        _line = tk.Frame(parent, bg=C["border"], height=1)
        _line.pack(fill="x", pady=(self._gap("search_line"), 0))
        self._gap_widget("search_line", _line)

        # Full width: the strip keeps its own side padding, because the end
        # tabs' feet reach past their boxes, and it draws the line the tabs
        # stand on across the whole window, as the old divider did.
        self._tab_strip = bookmark_tabs.BookmarkTabs(
            parent, self._DASH_TABS, on_select=self._switch_dash_tab,
            bg=C["bg"], line=C["border"])
        self._tab_strip.pack(fill="x", pady=(self._gap("line_tabs"), 0))
        self._gap_widget("line_tabs", self._tab_strip)

        # Content area — all tab frames stacked in same grid cell, tkraise() to switch
        self._dash_content = tk.Frame(parent, bg=C["bg"])
        self._dash_content.pack(fill="both", expand=True,
                                pady=(self._gap("tabs_content"), 0))
        self._gap_widget("tabs_content", self._dash_content)
        self._dash_content.grid_rowconfigure(0, weight=1)
        self._dash_content.grid_columnconfigure(0, weight=1)

        self._home_frame     = tk.Frame(self._dash_content, bg=C["bg"])
        self._hotkey_frame   = tk.Frame(self._dash_content, bg=C["bg"])
        self._history_frame  = tk.Frame(self._dash_content, bg=C["bg"])
        self._learning_frame = tk.Frame(self._dash_content, bg=C["bg"])
        self._settings_frame = tk.Frame(self._dash_content, bg=C["bg"])
        # Pages of the Learning tab, not tabs of their own (_TAB_OF_PAGE).
        self._vocabulary_frame = tk.Frame(self._dash_content, bg=C["bg"])
        self._snippets_frame   = tk.Frame(self._dash_content, bg=C["bg"])
        self._phrases_frame    = tk.Frame(self._dash_content, bg=C["bg"])

        for f in (self._home_frame, self._hotkey_frame,
                  self._history_frame, self._learning_frame,
                  self._settings_frame,
                  self._vocabulary_frame, self._snippets_frame,
                  self._phrases_frame):
            f.grid(row=0, column=0, sticky="nsew")

        self._build_home_tab(self._home_frame)
        self._build_hotkey_tab(self._hotkey_frame)
        self._build_history_tab(self._history_frame)
        self._build_learning_tab(self._learning_frame)
        self._build_settings_tab(self._settings_frame)
        self._build_library_page(self._vocabulary_frame, "vocabulary")
        self._build_library_page(self._snippets_frame, "snippets")
        self._build_phrases_page(self._phrases_frame)

        # The pages themselves, ahead of the settings so a page wins a tie with
        # a setting that merely mentions it.
        self._search_catalogue[:0] = [
            {"kind": "page", "title": "Home",
             "subtext": "Your impact: time saved, dictation speed and day "
             "streak.", "keywords": "impact stats time saved streak speed "
             "dashboard", "target": ("tab", "home")},
            {"kind": "page", "title": "Learning",
             "subtext": "The words, snippets and phrases the app has learned "
             "from you.", "keywords": "vocabulary snippets phrases learned",
             "target": ("tab", "learning")},
            {"kind": "page", "title": "Hotkey",
             "subtext": "Change the keys you hold to dictate, plus the "
             "push-to-talk and refine keys.", "keywords": "shortcut change keys "
             "push to talk ptt refine bind", "target": ("tab", "hotkey")},
            {"kind": "page", "title": "History",
             "subtext": "Every past dictation, searchable, with audio playback.",
             "keywords": "past transcripts audio playback recordings",
             "target": ("tab", "history")},
            {"kind": "page", "title": "Settings",
             "subtext": "All options and preferences.",
             "keywords": "options preferences configuration",
             "target": ("tab", "settings")},
        ]

        # Route wheel input exactly once. The previous local + bind_all Hotkey
        # bindings handled the same event twice when the pointer was over Canvas.
        self._root.bind_all("<MouseWheel>", self._route_mousewheel)

        if self._db is not None and hasattr(self._db, "add_history_listener"):
            try:
                self._db.add_history_listener(
                    lambda items: self._ui_after(
                        0, self._on_history_cache_changed, items))
            except Exception:
                pass

        # Footer
        footer = tk.Frame(parent, bg=C["bg"], padx=24, pady=self._gap("footer"))
        footer.pack(fill="x", side="bottom")
        self._gap_widget("footer", footer)

        email = self._auth.user_email or ""
        self._email_display = tk.Label(
            footer, text=email if email else "Not signed in",
            fg=C["subtext"], bg=C["bg"],
            font=("Segoe UI", 9), anchor="w",
        )
        self._email_display.pack(side="left", fill="x", expand=True)

        self._ghost_btn(footer, "Quit", self._do_quit).pack(side="right", padx=(8, 0))
        self._sign_btn = self._ghost_btn(footer, "Sign Out", self._do_sign_action)
        self._sign_btn.pack(side="right")
        # Super admin only (shown by _apply_auth_ui): drag the dashboard's gaps.
        self._spacing_btn = self._ghost_btn(footer, "Spacing",
                                            self._toggle_spacing_edit)

        tk.Frame(parent, bg=C["divider"], height=1).pack(fill="x", before=footer)

        self._switch_dash_tab("home")

    def _switch_dash_tab(self, name: str) -> None:
        # The WHOLE change runs behind the cover, not only the page swap: the
        # search bar's placeholder, closing a panel or a list are visible too,
        # and done before the cover went up they showed as a frame of their
        # own (caught by tools/page_change_check.py, 2026-10-28). Inside, the
        # body runs once with _in_atomic set and every nested cover joins.
        if not getattr(self, "_in_atomic", False):
            if not self._covered_change(lambda: self._switch_dash_tab(name)):
                # Uncovered (hidden window, Win32 failure): a late layout job
                # (scrollregion sync, banner pack) can still draw after the
                # present, so keep one mop-up pass.
                try:
                    self._root.after(50, self._repaint_all)
                except tk.TclError:
                    pass
            return
        previous = getattr(self, "_current_tab", None)
        self._current_tab = name
        # Shown once is laid out: nothing left for the warm-up to do here.
        if not hasattr(self, "_warmed_pages"):
            self._warmed_pages = set()
        self._warmed_pages.add(name)
        # The History flag's tip and feedback card belong to that page.
        self._hide_flag_tip()
        if name != "history":
            self._close_feedback()

        # A search results panel floats over the content area, so it must not
        # linger over the tab we just switched to. The one search bar also
        # retunes itself for the page (placeholder + filter vs universal).
        if hasattr(self, "_usearch_panel"):
            self._hide_usearch_panel()
            self._usearch_apply_page(name)

        # A capture left running on another tab keeps every global bind
        # suspended and swallows keystrokes meant for this one.
        if previous == "hotkey" and name != "hotkey":
            self._cancel_hotkey_capture()

        # Leaving Home with a breakdown open would strand it there: come back
        # later and the cards are still replaced by a panel you have forgotten
        # opening. Closing is a no-op when none is open. Same for any open
        # dropdown list, the range picker's panel included: a list belongs to
        # the page it was opened on and must never show over another one.
        self._close_impact_detail()
        Dropdown.close_all()

        tab_frames = {
            "home": self._home_frame,
            "hotkey": self._hotkey_frame,
            "history": self._history_frame,
            "learning": self._learning_frame,
            "settings": self._settings_frame,
            "vocabulary": self._vocabulary_frame,
            "snippets": self._snippets_frame,
            "phrases": self._phrases_frame,
        }

        # Arriving at a library page shows what is there NOW: a sync may have
        # pulled entries in since it was last drawn, and an editor left open
        # from a previous visit is not what you expect to come back to.
        if name in self._LIB_SPECS:
            st = self._lib_state(name)
            st["editing"] = None
            st["error"] = ""

        # Same reason: phrases are learned in the background, so the list on
        # arrival must be what the store holds NOW, not what it held last visit.
        # Rebuilt only when something did change: rebuilding an unchanged
        # list cost 40-270ms of every visit (measured 2026-11-20).
        if name == "phrases":
            self._render_phrases(if_changed=True)

        # Map/unmap, not just a z-order raise: an unmapped window has NO
        # pixels on screen, so a hidden tab structurally cannot bleed through
        # or survive a missed repaint (with tkraise alone the old tab's HWNDs
        # stayed mapped underneath, and any lost invalidation race showed
        # them — the "settings cards over History" ghost). grid_remove keeps
        # the grid slot config, so this is still layout-flash-free.
        # (The old note about grid_remove re-mapping as black regions applied
        # only under WS_EX_COMPOSITED, which is gone for good — see
        # _apply_dark_titlebar.)
        def _refresh_chrome_and_page():
            # Inside the swap's freeze: the tab highlight, the gear and the
            # page's own refresh land in the SAME frame as the page. Done after
            # the present, each was a second frame (a stale list, then the new
            # one; the old tab lit over the new page): the split-second glitch
            # on a page change.
            # Settings has no tab of its own (the gear lights instead), so the
            # strip shows none lit there rather than a stale one.
            self._tab_strip.set_active(self._TAB_OF_PAGE.get(name, name))
            is_settings = (name == "settings")
            self._gear_btn.configure(
                fg=C["accent"] if is_settings else C["subtext"])
            if name == "settings":
                # The session can finish restoring after these widgets were built.
                self._apply_auth_ui()
                if hasattr(self, "_update_check_btn") and hasattr(self, "_do_update_check"):
                    # Don't clobber an in-flight check — resetting the label here
                    # both swallowed the pending result and re-armed the button for
                    # overlapping checks.
                    if self._update_check_btn.cget("text") != "Checking...":
                        self._update_check_btn.configure(
                            text="Check for Updates", fg=C["accent"], cursor="hand2")
                        self._update_check_btn.bind("<Button-1>", self._do_update_check)
            elif name == "learning":
                self._refresh_library_counts()
            elif name == "history" and (
                    self._history_pending_render
                    or getattr(self, "_hist_first_job", None) is not None):
                # Dictations that landed while another page was open, or the
                # first visit's list (queued by the canvas getting its width
                # during this swap): drawn behind the cover, so the page
                # arrives current in one frame instead of the cover dropping
                # on the old or empty list (2026-11-20). Still pending (canvas
                # not laid out yet) falls through to the timer below.
                self._cancel_after(getattr(self, "_hist_first_job", None))
                self._hist_first_job = None
                self._history_pending_render = False
                self._render_history()
            elif name in self._LIB_SPECS:
                # Its own _atomic_ui joins this freeze (see _atomic_ui).
                self._render_library(name, if_changed=True)

        if name in tab_frames:
            def _swap():
                for n, f in tab_frames.items():
                    if n != name:
                        f.grid_remove()
                tab_frames[name].grid()
                tab_frames[name].tkraise()
                # The page's widths are real before it redraws (a page never
                # shown before has width 1 until laid out).
                self._root.update_idletasks()
                _refresh_chrome_and_page()

            # The freeze alone never made this one frame. Captured on
            # 2026-10-28, a click to Home showed 2 to 6 distinct frames over
            # ~150ms with the old page's cards still under the new one: Tk
            # child windows keep no pixels, so after the present every widget
            # redraws on its own pass of the event loop and Windows shows each
            # pass. So the page change runs behind a still picture of the old
            # page (the sign-in hand-over's SnapshotCover), dropped once the
            # window has stopped changing: old page, then finished new page.
            # Already inside the covered change (see the top): this joins it.
            self._covered_change(_swap)

        else:
            _refresh_chrome_and_page()

        # History is stale-while-revalidate: its already-drawn cache remains on
        # screen, and a repeat click on the active tab is intentionally a no-op.
        if name == "history":
            if self._history_pending_render:
                self._history_pending_render = False
                self._root.after(16, self._render_history)
            if previous != "history":
                self._load_history()

        # Spacing edit: the gaps on screen changed with the page.
        if getattr(self, "_spacing_edit", False):
            self._root.after_idle(self._place_gap_handles)

    def _build_embedded_login(self) -> None:
        from login_window import LoginWindow

        def _on_success(auth):
            self._switch_to_dashboard()
            self._fire_authenticated()
            if self._on_sign_in:
                threading.Thread(target=self._on_sign_in, args=(auth,), daemon=True).start()

        self._login_ui = LoginWindow(self._auth, on_success=_on_success, on_cancel=self._do_quit)
        # The login page holds the dashboard's height (so signing in or out
        # never changes the window's shape) and only asks for more when a
        # mode needs it. It owns the number; we only apply it, and only while
        # the login page is the one on screen — a late callback must never
        # resize the dashboard.
        self._login_ui.embed(self._login_frame,
                             on_height_change=self._resize_login_page,
                             base_height=lambda: self._handover_size()[1])

    def _resize_login_page(self, height: int) -> None:
        """Apply the height the login page asked for, if it is showing."""
        if not getattr(self, "_login_visible", False):
            return
        try:
            self._resize(self._handover_size()[0], int(height))
        except Exception as exc:
            print(f"[AppWindow] Login resize failed (non-fatal): {exc}")

    def _top_hwnd(self) -> int:
        """Top-level HWND of OUR root. GetAncestor(GA_ROOT) — never resolve by
        title here: during an update handoff two processes both own an
        'FTC Whisper' window, and freezing the other one's painting via
        WM_SETREDRAW would wedge it."""
        try:
            u32 = ctypes.windll.user32
            hwnd = u32.GetAncestor(self._root.winfo_id(), 2)  # GA_ROOT
            if not hwnd:
                hwnd = u32.GetParent(self._root.winfo_id()) or self._root.winfo_id()
            return hwnd
        except Exception:
            return 0

    def _atomic_ui(self, fn) -> None:
        """Run a multi-step layout change as ONE visual frame. WM_SETREDRAW
        freezes painting, fn() does its pack work, update_idletasks settles the
        layout, then a full-tree RedrawWindow presents the result atomically.
        Without this the login→dashboard swap painted each step (header pops in,
        cards reflow) as visible glitches.

        The window RESIZE is deliberately NOT done inside the freeze: calling
        geometry() while WM_SETREDRAW is off leaves the just-packed frame
        UNMAPPED — you get the previous frame's stale pixels plus a white strip
        where the window grew (the 'white box' around the sign-in page, and the
        long-standing login↔dashboard size-jump ghost). So _resize() defers to
        `_pending_geometry` while `_in_atomic`, and it is applied here once
        redraw is back on — and the geometry change is FOLLOWED by an erasing
        repaint plus a queued one, because RDW_UPDATENOW only validates Tk's
        update region (Tk turns WM_PAINT into a queued Expose and draws on a
        later mainloop spin), so the move/resize would otherwise blit the old
        page's pixels into their new position and leave them there.

        The freeze is SKIPPED while the root is still unmapped: toggling
        WM_SETREDRAW clears WS_VISIBLE, and doing that across an in-progress
        map leaves the on-screen bits and Tk's idea of what it has drawn out of
        sync — the intermittent ghost on the returning-user path, where a fast
        restore promotes the dashboard microseconds after deiconify()."""
        if getattr(self, "_in_atomic", False):
            # Nested (a page redrawing itself inside a tab swap): join the
            # outer freeze. Running the full cycle here would switch redraw
            # back on and present half-way through the outer change.
            fn()
            return
        u32 = None
        hwnd = 0
        froze = False
        self._pending_geometry = None
        try:
            mapped = bool(self._root.winfo_ismapped())
        except Exception:
            mapped = True
        try:
            u32 = ctypes.windll.user32
            hwnd = self._top_hwnd()
            if hwnd and mapped:
                u32.SendMessageW(hwnd, 0x000B, 0, 0)  # WM_SETREDRAW off
                froze = True
        except Exception:
            froze = False
        self._in_atomic = True
        try:
            fn()
            try:
                self._root.update_idletasks()
            except Exception:
                pass
        finally:
            self._in_atomic = False
            if froze:
                try:
                    u32.SendMessageW(hwnd, 0x000B, 1, 0)  # WM_SETREDRAW on
                    # RDW_INVALIDATE|RDW_ERASE|RDW_ALLCHILDREN|RDW_UPDATENOW|RDW_FRAME
                    u32.RedrawWindow(hwnd, None, None, 0x585)
                except Exception:
                    pass
            geo = getattr(self, "_pending_geometry", None)
            moved = bool(geo)
            if geo:
                self._pending_geometry = None
                try:
                    self._root.geometry(geo)
                    self._root.update_idletasks()
                except Exception:
                    pass
            # Heal the swap. update_idletasks() above drains idle callbacks,
            # NOT the Expose events the swap and any geometry change just
            # queued, so without this the old content's bits stay on screen
            # until something else happens to invalidate them.
            #
            # Erase ONLY when the window actually moved or resized: that is the
            # case where pixels end up outside every widget's area and
            # repaint-over cannot reach them. Erasing a same-size swap would
            # flash the whole window's background for one frame, which is its
            # own glitch — and same-size swaps (tab changes, opening an impact
            # breakdown) are the common case.
            self._repaint_all(erase=moved)
            try:
                self._root.after(0, lambda e=moved: self._repaint_all(erase=e))
            except Exception:
                pass

    def _covered_change(self, fn) -> bool:
        """Run a page-sized change behind a SnapshotCover, dropped once the
        window has stopped changing. Behind a cover the freeze and its
        full-window repaint heals buy nothing (nobody sees the passes) and
        cost ~100ms of redrawing every widget again, which the cover then has
        to wait out, so fn runs under _covered_ui. With no cover (window
        hidden, any Win32 failure) it is the old _atomic_ui freeze. Returns
        whether it was covered."""
        if getattr(self, "_in_atomic", False):
            fn()                # inside an outer change: it presents for both
            return True
        cover = self._cover_page_change()
        painted = None
        try:
            if cover is not None:
                self._covered_ui(fn)
                # Instant page changes (2026-11-20): left to Tk, the new page
                # drew over the next 150-300ms of event-loop passes in bands,
                # and the cover had to wait every one out (a click showed its
                # page 300-950ms later). Painting it all here, before the
                # click returns, means the window is finished the moment the
                # handler ends, so one confirming read drops the cover.
                if self._paint_now():
                    painted = snapshot_cover.window_fingerprint(
                        self._top_hwnd())
            else:
                self._atomic_ui(fn)
        finally:
            if cover is not None:
                self._drop_cover_when_drawn(cover, max_ms=_PAGE_COVER_MAX_MS,
                                            poll_ms=_PAGE_COVER_POLL_MS,
                                            painted=painted)
        return cover is not None

    # ── First visits ──────────────────────────────────────────────────────────
    #
    # Tk shows a page's widgets for the very first time on its first visit:
    # every child window maps, lays out and draws its rounded backgrounds.
    # Measured 2026-10-28 on the laptop: Settings 1.1-1.5s, Hotkey 0.7s,
    # Learning 0.5-0.6s, against 50-170ms on every later visit. So each page
    # is laid out once in the background, placed just below the content area
    # (child windows are clipped to their parent, so nothing of it is ever on
    # screen), then put back exactly as the grid had it. A later click only
    # maps the page frame itself, like a second visit. Each page blocks the
    # UI thread for its own cost, so one page runs at a time and only while
    # the window is hidden or nobody has touched mouse or keyboard for
    # _WARM_IDLE_MS: the cost a click used to pay moves to a moment nobody
    # is using the window.

    _WARM_PAGES = ("settings", "hotkey", "learning", "vocabulary",
                   "snippets", "phrases")
    _WARM_IDLE_MS = 1500
    _WARM_RETRY_MS = 1000

    def _schedule_page_warmup(self, delay_ms: int = 2000) -> None:
        if getattr(self, "_warm_job", None) is not None:
            return
        try:
            self._warm_job = self._root.after(delay_ms, self._warm_next_page)
        except tk.TclError:
            self._warm_job = None

    def _page_frame(self, name: str):
        return getattr(self, f"_{name}_frame", None)

    def _warm_next_page(self) -> None:
        self._warm_job = None
        done = getattr(self, "_warmed_pages", None)
        if done is None:
            done = self._warmed_pages = set()
        todo = [n for n in self._WARM_PAGES
                if n not in done and n != getattr(self, "_current_tab", None)]
        if not todo or not getattr(self, "_dash_visible", False):
            return
        held = getattr(self, "_held_cover", None)
        busy = (getattr(self, "_in_atomic", False)
                or (held is not None and not held["done"])
                or getattr(self, "_spacing_edit", False))
        if busy or not self._window_unused():
            self._schedule_page_warmup(self._WARM_RETRY_MS)
            return
        self._warm_page(todo[0])
        if len(todo) > 1:
            self._schedule_page_warmup(300)

    def _window_unused(self) -> bool:
        """True while nobody can be using the window: it is hidden or
        minimised, or no mouse or keyboard input has arrived for
        _WARM_IDLE_MS (GetLastInputInfo, system-wide)."""
        try:
            if (not self._root.winfo_ismapped()
                    or self._root.state() not in ("normal", "zoomed")):
                return True
        except tk.TclError:
            return False
        return _input_idle_ms() >= self._WARM_IDLE_MS

    def _warm_page(self, name: str) -> None:
        f = self._page_frame(name)
        self._warmed_pages.add(name)
        if f is None:
            return
        try:
            # A page hidden by grid_remove reports no manager at all.
            if f.winfo_manager() not in ("", "grid") or f.winfo_ismapped():
                return                  # on screen, or not ours to move
        except tk.TclError:
            return
        content = self._dash_content
        try:
            f.place(in_=content, x=0, y=content.winfo_height() + 50,
                    relwidth=1, relheight=1)
            self._root.update_idletasks()
        except tk.TclError as exc:
            print(f"[AppWindow] Page warm-up failed (non-fatal): {exc}")
        finally:
            try:
                f.place_forget()
                # Exactly how _build_dashboard grids every page.
                f.grid(row=0, column=0, sticky="nsew")
                f.grid_remove()
            except tk.TclError as exc:
                print(f"[AppWindow] Page warm-up restore failed: {exc}")

    def _covered_ui(self, fn) -> None:
        """_atomic_ui for a change already hidden behind a SnapshotCover: the
        same contract for nested _atomic_ui calls (they join, never present
        half-way) and for _resize (deferred, applied after), without the
        WM_SETREDRAW freeze or the full-tree repaints. Tk's own invalidation
        draws the change; the cover hides each pass until it settles."""
        if getattr(self, "_in_atomic", False):
            fn()
            return
        self._pending_geometry = None
        self._in_atomic = True
        try:
            fn()
            try:
                self._root.update_idletasks()
            except Exception:
                pass
        finally:
            self._in_atomic = False
            geo = getattr(self, "_pending_geometry", None)
            if geo:
                self._pending_geometry = None
                try:
                    self._root.geometry(geo)
                    self._root.update_idletasks()
                except Exception:
                    pass
                # A move/resize leaves pixels outside every widget's area.
                self._repaint_all(erase=True)

    def _switch_to_login(self) -> None:
        self._cancel_signing_in()
        self._login_visible = True
        def _swap():
            self._dash_visible = False
            self._header_outer.pack_forget()
            self._dash_frame.pack_forget()
            self._signing_in_frame.pack_forget()
            self._login_frame.pack(fill="both", expand=True)
            # The page holds the shape of the dashboard the sign-in will land
            # on, taller only when a mode needs it (_login_ui knows).
            w, h = self._handover_size()
            ui = getattr(self, "_login_ui", None)
            if ui is not None:
                try:
                    h = ui.required_height()
                except Exception:
                    pass
            self._resize(w, h)
        # Sign-out drew the login page over 4 frames uncovered (2026-10-28).
        self._covered_change(_swap)
        if hasattr(self, "_login_ui"):
            self._login_ui.reset()
            # A password sign-in (or a restored session) that still owes its
            # two-factor code lands on the code page, not the form.
            if getattr(self._auth, "needs_second_step", False):
                self._login_ui.show_second_step()

    def show_session_ended(self) -> None:
        """Show the existing sign-in status line after remote sign-out."""
        if not getattr(self, "_login_visible", False):
            self._switch_to_login()
        self._login_ui._set_status(
            "You were signed out. Sign in again with your password.")

    def _switch_to_dashboard(self) -> None:
        """Hand over from the login page or the splash to the dashboard.

        Captured frame by frame on 2026-10-28, the old swap put a half-drawn
        dashboard on screen for 200-800ms: Tk child windows keep no pixels, so
        every widget redrew over several passes of the event loop, and the
        rounded cards and impact cards only drew on <Configure> after the
        swap, leaving the old page showing through them. The splash path also
        resized 560 to 670 and re-centred the window.

        Now the window is covered by a still picture of the page it is
        showing (SnapshotCover, a separate top-level window, so DWM keeps the
        window's own pixels hidden until it is ready), the swap runs behind
        it, and the picture is dropped once Tk has nothing left to draw: one
        frame from page to finished dashboard. The page already has the
        dashboard's size (_handover_size), so nothing resizes or moves. With no
        cover (window hidden, or any Win32 failure) this is the old swap."""
        self._cancel_signing_in()
        self._login_visible = False
        cover = self._cover_window()
        def _swap():
            self._login_frame.pack_forget()
            self._signing_in_frame.pack_forget()
            self._header_outer.pack(fill="x")
            self._show_dashboard()
        try:
            self._atomic_ui(_swap)
        finally:
            if cover is not None:
                self._drop_cover_when_drawn(cover)

    def _cover_window(self):
        """A SnapshotCover over the window as it shows now, or None when the
        window is hidden or minimised (nothing on screen to protect) or the
        cover fails, in which case the caller swaps uncovered."""
        try:
            if (self._root.winfo_ismapped()
                    and self._root.state() in ("normal", "zoomed")):
                return snapshot_cover.SnapshotCover.over(self._top_hwnd())
        except Exception as exc:
            print(f"[AppWindow] Cover skipped (non-fatal): {exc}")
        return None

    def _cover_page_change(self):
        """The cover for a page change. A cover still up from the previous
        change (a fast second click) is taken over rather than replaced: it
        shows the last finished page, while a new picture would capture the
        half-drawn one behind it."""
        scroll = getattr(self, "_scroll_cover", None)
        if scroll is not None:          # mid-scroll: it shows the last frame
            self._scroll_cover = None
            self._cancel_after(scroll.get("end_job"))
            return scroll["cover"]
        held = getattr(self, "_held_cover", None)
        if held is not None and not held["done"]:
            held["done"] = True         # its watch stops; the new one owns it
            return held["cover"]
        return self._cover_window()

    def _cancel_after(self, job) -> None:
        if job is not None:
            try:
                self._root.after_cancel(job)
            except tk.TclError:
                pass

    def _drop_cover_when_drawn(self, cover, max_ms: int = _COVER_MAX_MS,
                               poll_ms: int = _COVER_POLL_MS,
                               painted=None) -> None:
        """Close `cover` once the window behind it has stopped changing.

        "Tk is idle" is not enough: some of the dashboard draws from timers
        (measured: closing at the first idle still showed half the cards for
        160ms). So the window's own pixels are read every `poll_ms` and
        the cover goes once _COVER_STABLE_READS readings in a row match. A
        hard deadline (`max_ms`) closes it regardless, so it can never be
        left up. A later page change may take the cover over
        (_cover_page_change), which ends this watch without closing it.

        `painted` is the window's fingerprint taken right after _paint_now
        finished the change: the page is already drawn, so the first read
        (at the next idle, no timer wait) that still matches it drops the
        cover. Anything that drew after it (a timer) falls back to the
        stable-reads watch."""
        hwnd = self._top_hwnd()
        state = {"done": False, "last": None, "same": 0, "cover": cover}
        need = _COVER_STABLE_READS
        first_ms = poll_ms
        if painted is not None:
            state["last"] = painted
            need = 1
            first_ms = 0
        self._held_cover = state

        def _close():
            if not state["done"]:
                state["done"] = True
                cover.close()

        def _poll_when_idle():
            # Read only once Tk has nothing left queued. A timer alone could
            # read between a long layout callback and the paint it causes:
            # equal pixels then, but not finished (caught on the recorder,
            # 2026-10-28: the cover dropped with half the change undrawn).
            try:
                self._root.after_idle(_poll)
            except tk.TclError:
                _close()

        def _poll():
            if state["done"]:
                return
            fp = snapshot_cover.window_fingerprint(hwnd)
            if fp is None:
                _close()            # cannot tell: never hold the cover blind
                return
            if fp == state["last"]:
                state["same"] += 1
            else:
                # Changed after the paint: wait for it to settle as before.
                state["same"] = 0
                state["need"] = _COVER_STABLE_READS
            state["last"] = fp
            if state["same"] >= state.get("need", need):
                _close()
                return
            try:
                self._root.after(poll_ms, _poll_when_idle)
            except tk.TclError:
                _close()

        try:
            if first_ms:
                self._root.after(first_ms, _poll_when_idle)
            else:
                _poll_when_idle()
            self._root.after(max_ms, _close)
        except tk.TclError:
            _close()

    # ── "Signing you in" splash (auto-login for returning users) ──────────────

    def _build_signing_in(self) -> None:
        """Logo + animated 'Signing you in…' — shown while a saved session
        restores, so returning users skip the login form entirely."""
        inner = tk.Frame(self._signing_in_frame, bg=C["bg"])
        inner.place(relx=0.5, rely=0.5, anchor="center")
        try:
            from logo_cache import get_lockup_photo
            self._splash_logo = get_lockup_photo(self._root, C["bg"], height=42)
        except Exception:
            self._splash_logo = None
        if self._splash_logo:
            tk.Label(inner, image=self._splash_logo, bg=C["bg"]).pack(pady=(0, 24))
        else:
            tk.Label(inner, text=brand.PRODUCT_NAME, fg=C["accent"], bg=C["bg"],
                     font=("Segoe UI", 20, "bold")).pack(pady=(0, 24))
        self._signing_in_lbl = tk.Label(
            inner, text="Signing you in…", fg=C["subtext"], bg=C["bg"],
            font=("Segoe UI", 12))
        self._signing_in_lbl.pack()

        # One restore request, nothing to measure: the bar eases toward 90%
        # while it runs and the dashboard replaces it when it lands.
        from progress_bar import ProgressBar, StepProgress
        bar_box = tk.Frame(inner, bg=C["bg"], width=200, height=4)
        bar_box.pack(pady=(14, 0))
        bar_box.pack_propagate(False)
        bar = ProgressBar(bar_box, fill=C["accent"], track=C["border"],
                          bg=C["bg"], height=4)
        bar.pack(fill="both", expand=True)
        self._signing_in_progress = StepProgress(bar, 1)

        # Escape hatch — packed by _show_signin_escape a few seconds in, so a
        # genuinely stuck restore never traps the user, while a slow-but-fine
        # one is left alone to land.
        self._signing_in_escape_lbl = tk.Label(
            inner, text="Sign in manually", fg=C["subtext"], bg=C["bg"],
            font=("Segoe UI", 9, "underline"), cursor="hand2")
        self._signing_in_escape_lbl.bind(
            "<Button-1>", lambda _e: self._reveal_login_now())
        self._signing_in_escape_lbl.bind(
            "<Enter>", lambda _e: self._signing_in_escape_lbl.configure(fg=C["accent"]))
        self._signing_in_escape_lbl.bind(
            "<Leave>", lambda _e: self._signing_in_escape_lbl.configure(fg=C["subtext"]))

    def _switch_to_signing_in(self) -> None:
        self._signing_in_active = True
        self._login_visible = False
        try:
            self._signing_in_escape_lbl.pack_forget()
            self._signing_in_escape_job = self._root.after(
                _SIGNIN_ESCAPE_MS, self._show_signin_escape)
        except (tk.TclError, AttributeError):
            pass
        def _swap():
            self._dash_visible = False
            self._header_outer.pack_forget()
            self._dash_frame.pack_forget()
            self._login_frame.pack_forget()
            self._signing_in_frame.pack(fill="both", expand=True)
            # The dashboard's size, not a splash size of its own: the
            # hand-over must not resize or re-centre the window.
            self._resize(*self._handover_size())
        self._covered_change(_swap)
        prog = getattr(self, "_signing_in_progress", None)
        if prog is not None:
            prog.start()
        self._animate_signing_in()

    def _animate_signing_in(self) -> None:
        # Runs off an explicit active-flag, not winfo_ismapped(): the splash is
        # built and shown while the root is still withdrawn at startup, so a
        # mapped-check would stop the animation before the window ever appears.
        if not getattr(self, "_signing_in_active", False):
            return
        try:
            n = (getattr(self, "_signing_dots", 0) + 1) % 4
            self._signing_dots = n
            self._signing_in_lbl.configure(text="Signing you in" + "." * n + " " * (3 - n))
        except tk.TclError:
            return
        self._signing_anim_job = self._root.after(450, self._animate_signing_in)

    def _cancel_signing_in(self) -> None:
        self._signing_in_active = False
        for attr in ("_signing_in_reveal_job", "_signing_anim_job",
                     "_signing_in_escape_job"):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    self._root.after_cancel(job)
                except Exception:
                    pass
                setattr(self, attr, None)
        prog = getattr(self, "_signing_in_progress", None)
        if prog is not None:
            prog.stop()

    def _reveal_login_if_pending(self) -> None:
        """Grace window elapsed without a restored session yet.

        As long as a valid saved session still exists on disk, a restore is
        still viable — the network is just slow or (on some docks/NICs)
        blackholed for the first minute or so after a cold boot. Keep the
        "Signing you in…" splash up and keep polling, rather than flipping the
        user to a login form that reads as "you've been signed out": that flip
        is exactly what made every reboot feel like a forced re-sign-in, and it
        made people sign in by hand while a perfectly good restore was seconds
        from landing. The background retry loop runs forever and promotes to the
        dashboard the instant the network recovers; the "Sign in manually"
        escape (shown a few seconds into the splash) is the deliberate way out
        for anyone who would rather not wait. The form is only forced up when a
        definitive auth failure has cleared the session file (see below)."""
        self._signing_in_reveal_job = None
        if self._auth.is_authenticated or self._needs_code():
            self._promote_restored_session()
            return
        if not self._auth.has_saved_session():
            # Definitive auth failure cleared the file — the login form is now
            # the correct final state.
            self._reveal_login_now()
            return
        # Saved session still present → keep the splash and keep polling.
        try:
            self._signing_in_reveal_job = self._root.after(
                2000, self._reveal_login_if_pending)
        except tk.TclError:
            pass

    def _reveal_login_now(self) -> None:
        """Show the login form (no-op once signed in)."""
        if self._auth.is_authenticated:
            return
        if getattr(self, "_login_visible", False):
            return
        self._switch_to_login()

    def _show_signin_escape(self) -> None:
        """After a few seconds of dots, offer a way out of the splash without
        taking the dashboard away from a restore that is about to land."""
        self._signing_in_escape_job = None
        if not getattr(self, "_signing_in_active", False):
            return
        lbl = getattr(self, "_signing_in_escape_lbl", None)
        if lbl is None:
            return
        try:
            lbl.pack(pady=(18, 0))
        except tk.TclError:
            pass

    def _show_dashboard(self) -> None:
        self._dash_frame.pack(fill="both", expand=True)
        self._migrate_window_sizes()
        size = self._saved_dash_size()
        if self._showing_at(size):
            # Already this size on screen (the sign-in page opened at it):
            # re-centring would only move the window under the person.
            self._applied_size = size
        else:
            self._resize(*size)
        self._dash_visible = True
        # The super admin's spacing, re-read every launch so a change reaches
        # everyone without a release.
        self._fetch_dashboard_gaps()
        # Fresh installs read the super-admin default size once (never again
        # after any size exists locally).
        self._maybe_fetch_install_default()
        # Session restore happens in a background thread, so labels populated
        # while the dashboard was built may contain the pre-restore state.
        self._apply_auth_ui()
        # Cards may be stale after a missed midnight (laptop asleep) or an
        # account switch — recompute whenever the dashboard is shown.
        self._refresh_impact()
        self._schedule_page_warmup()

    # ── Per-account window sizing ─────────────────────────────────────────────

    def _account_size_key(self) -> str:
        email = (getattr(self._auth, "user_email", "") or "").strip().lower()
        return email or "_default"

    @staticmethod
    def _parse_size(raw) -> Optional[tuple]:
        """'WxH' string to a sane (w, h) tuple, or None."""
        try:
            w_s, h_s = str(raw).lower().split("x")
            w, h = int(w_s), int(h_s)
        except (ValueError, AttributeError):
            return None
        if MIN_W <= w <= 5120 and MIN_H <= h <= 3200:
            return (w, h)
        return None

    def _migrate_window_sizes(self) -> None:
        """Once per layout revision: bring saved heights to the current layout.

        Rev 2 restores the v1.6.90 design, which is taller than the v1.6.91
        compact one that clamped everyone to 568. A height below the natural
        height clips Home (it has no ScrollPane), so it is raised to fit. A
        drag after this is the user's own choice and is kept. The super
        admin's size is pushed as the install default too."""
        cfg = self._config
        if cfg is None:
            return
        try:
            rev = int(getattr(cfg, "window_layout_rev", 0) or 0)
        except (TypeError, ValueError):
            rev = 0
        if rev >= _WINDOW_LAYOUT_REV:
            return
        natural = self._natural_dash_h()
        sizes = getattr(cfg, "window_sizes", None)
        sizes = dict(sizes) if isinstance(sizes, dict) else {}
        for key, raw in list(sizes.items()):
            size = self._parse_size(raw)
            if size and size[1] < natural:
                sizes[key] = f"{size[0]}x{natural}"
        cfg.window_sizes = sizes
        cfg.window_layout_rev = _WINDOW_LAYOUT_REV
        try:
            cfg.save_async()
        except Exception as e:
            print(f"[AppWindow] Window size migration save failed: {e}")
        value = sizes.get(SUPER_ADMIN_EMAIL)
        if (value and self._is_super_admin()
                and self._db is not None
                and hasattr(self._db, "set_app_setting")):
            try:
                self._db.set_app_setting("default_window_size", value)
            except Exception as e:
                print(f"[AppWindow] Default size push failed: {e}")

    # ── Dashboard spacing (super-admin editable) ──────────────────────────────

    def _is_super_admin(self) -> bool:
        email = (getattr(getattr(self, "_auth", None), "user_email", "")
                 or "").strip().lower()
        return email == SUPER_ADMIN_EMAIL

    @staticmethod
    def _clean_gaps(raw) -> dict:
        """Only known gap names with sane integer values survive."""
        out = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in _GAP_DEFAULTS:
                    try:
                        out[k] = max(_GAP_MIN, min(_GAP_MAX, int(v)))
                    except (TypeError, ValueError):
                        pass
        return out

    def _gaps_now(self) -> dict:
        gaps = dict(_GAP_DEFAULTS)
        cfg = getattr(self, "_config", None)
        gaps.update(self._clean_gaps(getattr(cfg, "dashboard_gaps", None)))
        return gaps

    def _gap(self, key: str) -> int:
        return self._gaps_now()[key]

    def _gap_widget(self, key: str, widget) -> None:
        if not hasattr(self, "_gap_widgets"):
            self._gap_widgets = {}
        self._gap_widgets[key] = widget

    @staticmethod
    def _gap_span(gaps: dict) -> int:
        """Height the gaps add to the window. The footer pads both sides."""
        return sum(gaps.values()) + gaps["footer"]

    def _natural_dash_h(self) -> int:
        """Home's natural height at the current gaps: DASH_H at the defaults,
        moved by exactly what the gaps add or take away."""
        return (DASH_H + self._gap_span(self._gaps_now())
                - self._gap_span(_GAP_DEFAULTS))

    def _apply_gap(self, key: str) -> None:
        """Re-pack the widget that carries one gap, at its current value."""
        w = getattr(self, "_gap_widgets", {}).get(key)
        if w is None:
            return
        g = self._gaps_now()
        try:
            if key == "footer":
                w.configure(pady=g["footer"])
            elif w.winfo_manager() != "pack":
                return          # unpacked right now; re-packs read _gap()
            elif key in ("status_impact", "impact_cards"):
                w.pack_configure(pady=(g["status_impact"], g["impact_cards"]))
            else:
                w.pack_configure(pady=(g[key], 0))
        except tk.TclError:
            pass

    def _set_gaps(self, gaps: dict) -> None:
        """Adopt a whole set of gaps: store, re-pack, and move the window height
        by the change in natural height so nothing clips and no band opens."""
        if not self._config:
            return
        before = self._natural_dash_h()
        self._config.dashboard_gaps = self._clean_gaps(gaps)
        for key in _GAP_DEFAULTS:
            self._apply_gap(key)
        self._grow_window(self._natural_dash_h() - before)
        try:
            self._config.save_async()
        except Exception:
            pass

    def _grow_window(self, delta: int) -> None:
        """Change the dashboard height by `delta`, keeping its position. The
        size lands through <Configure> like a user drag, so it is saved (and,
        for the super admin, pushed as the install default)."""
        if not delta or not getattr(self, "_dash_visible", False):
            return
        try:
            if self._root.state() == "zoomed":
                return
            w, h = self._root.winfo_width(), self._root.winfo_height()
            # winfo_height lags a geometry() call until Tk's next pass, so
            # several changes in one pass (a fast drag, a pushed set) would
            # each start from the same stale height. Build on the last request.
            pending = getattr(self, "_grow_pending", None)
            if pending is not None:
                h = pending
            h = max(MIN_H, h + delta)
            self._grow_pending = h
            self._root.geometry(f"{w}x{h}")
            job = getattr(self, "_grow_pending_job", None)
            if job is not None:
                self._root.after_cancel(job)
            self._grow_pending_job = self._root.after(
                300, lambda: setattr(self, "_grow_pending", None))
        except tk.TclError:
            pass

    def _fetch_dashboard_gaps(self) -> None:
        """Every launch: mirror the super admin's pushed spacing."""
        if (self._db is None or not hasattr(self._db, "fetch_app_setting")
                or getattr(self, "_gaps_fetching", False)):
            return
        self._gaps_fetching = True

        def _fetch():
            try:
                raw = self._db.fetch_app_setting("dashboard_gaps")
                gaps = self._clean_gaps(json.loads(raw)) if raw else None
            except Exception:
                gaps = None
            self._gaps_fetching = False
            if gaps is not None:
                self._ui_after(0, self._adopt_remote_gaps, gaps)

        threading.Thread(target=_fetch, daemon=True,
                         name="dashboard-gaps").start()

    def _adopt_remote_gaps(self, gaps: dict) -> None:
        # Never while the super admin is mid-edit: a stale fetch would undo
        # the drag they are making.
        if getattr(self, "_spacing_edit", False):
            return
        if gaps != self._clean_gaps(getattr(self._config, "dashboard_gaps", None)):
            print(f"[AppWindow] Dashboard spacing from admin: {gaps}")
            self._set_gaps(gaps)
            self._repaint_all(erase=True)

    def _push_dashboard_gaps(self) -> None:
        if (not self._is_super_admin() or self._db is None
                or not hasattr(self._db, "set_app_setting")):
            return
        try:
            self._db.set_app_setting(
                "dashboard_gaps",
                json.dumps(self._clean_gaps(self._config.dashboard_gaps),
                           sort_keys=True))
        except Exception as e:
            print(f"[AppWindow] Spacing push failed: {e}")

    def _refresh_spacing_btn(self) -> None:
        """The footer's Spacing button exists for the super admin only."""
        btn = getattr(self, "_spacing_btn", None)
        if btn is None:
            return
        try:
            if self._is_super_admin():
                if not btn.winfo_ismapped():
                    btn.pack(side="right", padx=(0, 10), before=self._sign_btn)
            else:
                self._end_spacing_edit()
                btn.pack_forget()
        except tk.TclError:
            pass

    def _toggle_spacing_edit(self) -> None:
        if getattr(self, "_spacing_edit", False):
            self._end_spacing_edit()
            return
        if not self._is_super_admin():
            return
        self._spacing_edit = True
        self._gap_handles = {}
        self._gap_handle_last = {}
        if getattr(self, "_current_tab", "") != "home":
            self._switch_dash_tab("home")
        self._style_spacing_btn("Done", C["accent"])
        self._root.after_idle(self._place_gap_handles)
        # Again once a tab switch above has mapped Home: a gap whose widget
        # is not mapped yet gets no handle on the first pass.
        self._root.after(120, self._place_gap_handles)

    def _end_spacing_edit(self) -> None:
        if not getattr(self, "_spacing_edit", False):
            return
        self._spacing_edit = False
        job = getattr(self, "_gap_handle_job", None)
        if job is not None:
            try:
                self._root.after_cancel(job)
            except tk.TclError:
                pass
            self._gap_handle_job = None
        for cv in getattr(self, "_gap_handles", {}).values():
            try:
                cv.destroy()
            except tk.TclError:
                pass
        self._gap_handles = {}
        self._style_spacing_btn("Spacing", C["subtext"])
        self._repaint_all(erase=True)

    def _style_spacing_btn(self, text: str, rest_fg: str) -> None:
        btn = getattr(self, "_spacing_btn", None)
        if btn is None:
            return
        try:
            btn.configure(text=text, fg=rest_fg)
            btn.bind("<Leave>", lambda _e: btn.configure(fg=rest_fg))
        except tk.TclError:
            pass

    def _gap_band(self, key: str):
        """(top, bottom) of a gap in root coordinates, or None when the widget
        carrying it is not on screen (another tab, a breakdown open)."""
        w = getattr(self, "_gap_widgets", {}).get(key)
        if w is None:
            return None
        try:
            if not w.winfo_ismapped():
                return None
            g = self._gap(key)
            top = w.winfo_rooty() - self._root.winfo_rooty()
            if key == "footer":
                return top, top + g
            if key == "impact_cards":
                bottom = top + w.winfo_height()
                return bottom, bottom + g
            return top - g, top
        except tk.TclError:
            return None

    _HANDLE_H = 12

    def _place_gap_handles(self) -> None:
        """Edit mode: a dashed accent handle across the middle of every gap on
        screen, labelled with its px. Drag to change it, double-click for the
        default."""
        if not getattr(self, "_spacing_edit", False):
            return
        try:
            width = self._root.winfo_width()
        except tk.TclError:
            return
        # Cards size themselves asynchronously (and a breakdown can open), so
        # a handle placed once drifts off its gap. While editing, re-place
        # every 250ms: nine canvases, nothing else.
        job = getattr(self, "_gap_handle_job", None)
        if job is not None:
            try:
                self._root.after_cancel(job)
            except tk.TclError:
                pass
        self._gap_handle_job = self._root.after(250, self._place_gap_handles)
        for key in _GAP_DEFAULTS:
            band = self._gap_band(key)
            cv = self._gap_handles.get(key)
            if band is None:
                if cv is not None:
                    cv.place_forget()
                    self._gap_handle_last.pop(key, None)
                continue
            if cv is None:
                cv = tk.Canvas(self._root, height=self._HANDLE_H, bg=C["bg"],
                               highlightthickness=0, bd=0,
                               cursor="sb_v_double_arrow")
                cv.bind("<ButtonPress-1>",
                        lambda e, k=key: self._gap_drag_start(k, e))
                cv.bind("<B1-Motion>", lambda e, k=key: self._gap_drag(k, e))
                cv.bind("<ButtonRelease-1>",
                        lambda e, k=key: self._gap_drag_end(k))
                cv.bind("<Double-Button-1>",
                        lambda e, k=key: self._gap_reset(k))
                self._gap_handles[key] = cv
            mid = (band[0] + band[1]) // 2
            state = (mid, width, self._gap(key), cv.winfo_ismapped())
            if self._gap_handle_last.get(key) == state:
                continue            # nothing moved since the last pass
            self._gap_handle_last[key] = state
            cv.place(x=0, y=mid - self._HANDLE_H // 2, width=width,
                     height=self._HANDLE_H)
            # Canvas.lift is tag_raise (canvas items), not the widget raise.
            self._root.tk.call("raise", cv._w)
            cv.delete("all")
            cy = self._HANDLE_H // 2
            cv.create_line(0, cy, width, cy, fill=C["accent"], dash=(4, 3))
            txt = f"{self._gap(key)}"
            pw = 10 + 7 * len(txt)
            cv.create_rectangle(8, 0, 8 + pw, self._HANDLE_H,
                                fill=C["accent_dim"], outline="")
            cv.create_text(8 + pw // 2, cy, text=txt, fill=C["accent"],
                           font=("Segoe UI", 7, "bold"))

    def _gap_drag_start(self, key: str, event) -> None:
        self._gap_drag_state = (key, event.y_root, self._gap(key))

    def _gap_drag(self, key: str, event) -> None:
        st = getattr(self, "_gap_drag_state", None)
        if not st or st[0] != key:
            return
        new = max(_GAP_MIN, min(_GAP_MAX, st[2] + (event.y_root - st[1])))
        if new == self._gap(key):
            return
        gaps = self._gaps_now()
        gaps[key] = new
        self._set_gaps(gaps)
        self._root.after_idle(self._place_gap_handles)

    def _gap_drag_end(self, key: str) -> None:
        self._gap_drag_state = None
        self._push_dashboard_gaps()
        self._repaint_all(erase=True)
        self._root.after_idle(self._place_gap_handles)

    def _gap_reset(self, key: str) -> None:
        gaps = self._gaps_now()
        gaps[key] = _GAP_DEFAULTS[key]
        self._set_gaps(gaps)
        self._push_dashboard_gaps()
        self._root.after_idle(self._place_gap_handles)

    def _handover_size(self) -> tuple:
        """The dashboard size the next sign-in lands on: this account's, or,
        while signed out, the last account that signed in here. The splash and
        the login page open at it, so signing in never resizes or moves the
        window."""
        email = getattr(self._auth, "user_email", "") or ""
        if not email:
            try:
                email = self._auth.last_email or ""
            except Exception:
                email = ""
        return self._saved_dash_size(email)

    def _saved_dash_size(self, email: Optional[str] = None) -> tuple:
        """Resolve the dashboard size: this account's saved size (or `email`'s),
        else the install default, else the built-in default. Clamped to the
        screen."""
        sizes = getattr(self._config, "window_sizes", None) if self._config else None
        key = (email or "").strip().lower() or self._account_size_key()
        size = None
        if isinstance(sizes, dict):
            size = (self._parse_size(sizes.get(key))
                    or self._parse_size(sizes.get("_default")))
        w, h = size or (WINDOW_W, self._natural_dash_h())
        try:
            # Clamp to the monitor the window is on, not the primary: a size
            # saved on a big screen must not survive onto a smaller second one
            # (_resize then centres it there, hanging it off both edges).
            mon_l, mon_t, mon_r, mon_b = _monitor_work_area(self._root)
            w = min(w, mon_r - mon_l)
            h = min(h, mon_b - mon_t - 40)
        except tk.TclError:
            pass
        return max(w, MIN_W), max(h, MIN_H)

    def _on_root_configure(self, event) -> None:
        """Debounced per-account size save. The root's name is in every
        descendant's bindtags, so filter to the toplevel's own events."""
        if event.widget is not self._root:
            return
        # A resize moves the search bar, so a placed results panel would sit at
        # the old spot — drop it and let the next keystroke re-place it.
        if hasattr(self, "_usearch_panel"):
            self._hide_usearch_panel()
        if getattr(self, "_spacing_edit", False):
            self._root.after_idle(self._place_gap_handles)
        # Any root size change reflows the whole layout; stale pixels from the
        # old layout are what showed as duplicated/ghost rows after a resize
        # (including the login→dashboard size jump). One debounced async
        # full-tree repaint clears them.
        size = (event.width, event.height)
        # Gate on the full GEOMETRY, not just the size: _resize() recentres, so
        # a page swap between two same-height pages is a pure MOVE — and a move
        # blits the old pixels to the new position just as happily. Gating on
        # size alone meant that swap healed never.
        geom = (event.width, event.height,
                getattr(event, "x", 0), getattr(event, "y", 0))
        if geom != getattr(self, "_last_repaint_geom", None):
            self._last_repaint_geom = geom
            self._last_repaint_size = size
            job = getattr(self, "_resize_repaint_job", None)
            if job is not None:
                try:
                    self._root.after_cancel(job)
                except tk.TclError:
                    pass
            try:
                self._resize_repaint_job = self._root.after(
                    80, lambda: self._repaint_all(erase=True))
            except tk.TclError:
                pass
        if not self._dash_visible:
            return
        if size == self._applied_size:
            return
        if self._win_save_job is not None:
            try:
                self._root.after_cancel(self._win_save_job)
            except tk.TclError:
                pass
        self._win_save_job = self._root.after(600, self._persist_window_size)

    def _persist_window_size(self) -> None:
        self._win_save_job = None
        if not self._root or not self._dash_visible or not self._config:
            return
        try:
            # A maximised window is a state, not a chosen size: restoring the
            # saved WxH must bring back the pre-maximise geometry.
            if self._root.state() == "zoomed":
                return
            w, h = self._root.winfo_width(), self._root.winfo_height()
        except tk.TclError:
            return
        if w < MIN_W or h < MIN_H:
            return
        key = self._account_size_key()
        sizes = getattr(self._config, "window_sizes", None)
        sizes = dict(sizes) if isinstance(sizes, dict) else {}
        value = f"{w}x{h}"
        if sizes.get(key) == value:
            return
        sizes[key] = value
        self._config.window_sizes = sizes
        try:
            self._config.save_async()
        except Exception as e:
            print(f"[AppWindow] Window size save failed: {e}")
        # Baseline moves to what the user chose, so only further drags re-save.
        self._applied_size = (w, h)
        # The super-admin account's size becomes the fleet-wide install
        # default. Existing installs are untouched (they only read it once,
        # at first sign-in with no local size).
        if key == SUPER_ADMIN_EMAIL and self._db is not None \
                and hasattr(self._db, "set_app_setting"):
            try:
                self._db.set_app_setting("default_window_size", value)
            except Exception as e:
                print(f"[AppWindow] Default size push failed: {e}")

    def _maybe_fetch_install_default(self) -> None:
        """Fresh install only: pull the super-admin's default window size and
        lock it in as this install's starting size. Runs at most once per
        session and never once any local size exists."""
        if self._install_default_checked or not self._config:
            return
        sizes = getattr(self._config, "window_sizes", None)
        if isinstance(sizes, dict) and sizes:
            self._install_default_checked = True
            return
        if self._db is None or not hasattr(self._db, "fetch_app_setting"):
            return
        self._install_default_checked = True

        def _fetch():
            try:
                raw = self._db.fetch_app_setting("default_window_size")
            except Exception:
                raw = ""
            size = self._parse_size(raw)
            if size:
                self._ui_after(0, self._adopt_install_default, size)

        threading.Thread(target=_fetch, daemon=True,
                         name="install-default-size").start()

    def _adopt_install_default(self, size: tuple) -> None:
        """Main thread: store the fetched default; apply it only if the user
        hasn't resized or been given a size in the meantime."""
        if not self._config:
            return
        sizes = getattr(self._config, "window_sizes", None)
        if isinstance(sizes, dict) and sizes:
            return  # a size appeared while fetching — never overwrite it
        self._config.window_sizes = {"_default": f"{size[0]}x{size[1]}"}
        try:
            self._config.save_async()
        except Exception:
            pass
        if (self._dash_visible and self._win_save_job is None
                and self._applied_size == (WINDOW_W, self._natural_dash_h())):
            self._resize(*self._saved_dash_size())

    # ── Home tab ──────────────────────────────────────────────────────────────

    def _build_home_tab(self, parent: tk.Frame) -> None:
        # Status card. The space under it is the "Your impact" heading's gap.
        sc = self._card(parent, margin=(0, 0))
        self._status_lbl = tk.Label(
            sc, text="● Ready",
            fg=C["success"], bg=C["surface"],
            font=("Segoe UI", 17, "bold"), anchor="w",
        )
        self._status_lbl.pack(fill="x")

        tk.Frame(sc, bg=C["border"], height=1).pack(fill="x", pady=(10, 10))

        hint_row = tk.Frame(sc, bg=C["surface"])
        hint_row.pack(fill="x")

        # Hotkey pill
        pill_bg = tk.Frame(hint_row, bg=C["accent_dim"], padx=8, pady=3)
        pill_bg.pack(side="left")
        hint_text = self._hotkey if self._hotkey else "-"
        self._home_hotkey_lbl = tk.Label(
            pill_bg, text=hint_text,
            fg=C["accent"], bg=C["accent_dim"],
            font=("Segoe UI", 10, "bold"),
        )
        self._home_hotkey_lbl.pack()

        # Hints are deliberately tiny: one short line each, plain words, no
        # jargon. A user should get what a key does without reading twice.
        _cur_mode = getattr(self._config, "mode", "toggle") if self._config else "toggle"
        _hint_text = (" hold to talk, let go to type" if _cur_mode != "toggle"
                      else " tap to start, tap to stop")
        self._home_mode_hint_lbl = tk.Label(
            hint_row, text=_hint_text,
            fg=C["subtext"], bg=C["surface"],
            font=("Segoe UI", 10),
        )
        self._home_mode_hint_lbl.pack(side="left")
        # A shortcut you can't change from where you read it is a dead end:
        # every hint row is a link to the Hotkey tab. Visuals are untouched
        # (the pill is the design) — only the cursor says it is clickable.
        self._link_to_hotkeys(hint_row, pill_bg, self._home_hotkey_lbl,
                              self._home_mode_hint_lbl)

        # Refine hotkey pill
        refine_hint_row = tk.Frame(sc, bg=C["surface"])
        refine_hint_row.pack(fill="x", pady=(4, 0))

        refine_pill_bg = tk.Frame(refine_hint_row, bg=C["accent_dim"], padx=8, pady=3)
        refine_pill_bg.pack(side="left")
        refine_hint_text = self._refine_hotkey if self._refine_hotkey else "-"
        self._home_refine_hotkey_lbl = tk.Label(
            refine_pill_bg, text=refine_hint_text,
            fg=C["accent"], bg=C["accent_dim"],
            font=("Segoe UI", 10, "bold"),
        )
        self._home_refine_hotkey_lbl.pack()

        _refine_hint_lbl = tk.Label(
            refine_hint_row, text=" select text, AI improves it",
            fg=C["subtext"], bg=C["surface"],
            font=("Segoe UI", 10),
        )
        _refine_hint_lbl.pack(side="left")
        self._link_to_hotkeys(refine_hint_row, refine_pill_bg,
                              self._home_refine_hotkey_lbl, _refine_hint_lbl)

        # Push-to-talk pill — packed between the two rows above only while a
        # PTT shortcut is set (see _update_home_ptt_row).
        self._refine_hint_row = refine_hint_row
        self._home_ptt_row = tk.Frame(sc, bg=C["surface"])
        _ptt_pill_bg = tk.Frame(self._home_ptt_row, bg=C["accent_dim"],
                                padx=8, pady=3)
        _ptt_pill_bg.pack(side="left")
        self._home_ptt_lbl = tk.Label(
            _ptt_pill_bg, text=self._ptt_hotkey or "-",
            fg=C["accent"], bg=C["accent_dim"],
            font=("Segoe UI", 10, "bold"),
        )
        self._home_ptt_lbl.pack()
        _ptt_hint_lbl = tk.Label(
            self._home_ptt_row, text=" hold to talk, let go to type",
            fg=C["subtext"], bg=C["surface"],
            font=("Segoe UI", 10),
        )
        _ptt_hint_lbl.pack(side="left")
        self._link_to_hotkeys(self._home_ptt_row, _ptt_pill_bg,
                              self._home_ptt_lbl, _ptt_hint_lbl)
        self._update_home_ptt_row()

        # Your impact — live per-account stats (replaces the old instructions
        # card so Home still fits on one page without scrolling)
        self._build_impact_section(parent)

    def _link_to_hotkeys(self, *widgets) -> None:
        """Make the Home hint rows open the Hotkey tab.

        No hover fill and no colour change: these rows are meant to look exactly
        as they do now, and a background swap on a tk.Label would paint a hard
        rectangle behind the pill. The pointer is the only affordance."""
        def _go(_e=None):
            self._switch_dash_tab("hotkey")
            return "break"

        for wdg in widgets:
            try:
                wdg.configure(cursor="hand2")
                wdg.bind("<Button-1>", _go)
            except tk.TclError:
                pass

    # ── Your impact section ───────────────────────────────────────────────────

    def _build_impact_section(self, parent: tk.Frame) -> None:
        title = tk.Label(
            parent, text="Your impact",
            fg=C["text"], bg=C["bg"],
            font=("Segoe UI", 12, "bold"), anchor="w",
        )
        title.pack(fill="x", padx=20, pady=(self._gap("status_impact"),
                                            self._gap("impact_cards")))
        self._impact_title = title      # the range panel borrows its height
        self._gap_widget("status_impact", title)
        self._gap_widget("impact_cards", title)

        # Stack: the three cards + the words bar, and the breakdown panel that
        # replaces BOTH of them. The panel is sized to the exact height they
        # occupied, so opening a breakdown never grows the window — a resize
        # mid-transition is both jarring and the thing that made the swap
        # flicker. Children carry their own padx (the today bar is a _card,
        # which adds its own), so the stack itself has none.
        self._impact_stack = tk.Frame(parent, bg=C["bg"])
        self._impact_stack.pack(fill="x")
        # Range bar FIRST: the control that scopes the cards sits above what
        # it scopes, and its picker drops down instead of rising over the app.
        self._build_impact_range_bar()
        row = tk.Frame(self._impact_stack, bg=C["bg"])
        row.pack(fill="x", padx=20, pady=(self._gap("cards_words"), 0))
        self._impact_row = row
        self._gap_widget("cards_words", row)
        for i in range(3):
            row.grid_columnconfigure(i, weight=1, uniform="impact")
        row.grid_rowconfigure(0, minsize=_IMPACT_CARD_H)

        self._impact_font_value = tkfont.Font(family="Segoe UI", size=18, weight="bold")
        self._impact_font_unit  = tkfont.Font(family="Segoe UI", size=10)
        # Headline that rides the panel header row (time panel), so the body has
        # room for a fourth row — measured to place the "saved so far" caption.
        self._impact_font_head  = tkfont.Font(family="Segoe UI", size=14, weight="bold")

        self._impact_cards = {}
        specs = [
            ("time",   "TIME SAVED",      self._draw_icon_clock),
            ("speed",  "DICTATION SPEED", self._draw_icon_bolt),
            ("streak", "DAY STREAK",      self._draw_icon_flame),
        ]
        for i, (key, label, icon_fn) in enumerate(specs):
            cv = tk.Canvas(row, bg=C["bg"], highlightthickness=0, bd=0,
                           height=_IMPACT_CARD_H, width=120)
            cv.grid(row=0, column=i, sticky="ew", padx=(0 if i == 0 else 8, 0))
            self._impact_cards[key] = {
                "cv": cv, "icon": icon_fn, "label": label,
                "value": "", "unit": "", "sub": "",
            }
            cv.bind("<Configure>", lambda _e, k=key: self._layout_impact_card(k))
            # Every card opens its own breakdown. The panel takes the row's
            # place rather than pushing content down, so Home still fits on one
            # page with no scrolling.
            # "break" so the click that OPENS a panel never reaches the
            # dismiss-anywhere handler bound on the toplevel below.
            cv.bind("<Button-1>",
                    lambda _e, k=key: (self._open_impact_detail(k), "break")[1])
            cv.bind("<Enter>", lambda _e, k=key: self._hover_impact_card(k, True))
            cv.bind("<Leave>", lambda _e, k=key: self._hover_impact_card(k, False))
            cv.configure(cursor="hand2")

        # Breakdown panel — same slot as the cards + words bar, one at a time.
        self._impact_detail = tk.Canvas(
            self._impact_stack, bg=C["bg"], highlightthickness=0, bd=0,
            height=_IMPACT_CARD_H)
        self._impact_detail.bind(
            "<Configure>", lambda _e: self._layout_impact_detail())
        self._impact_detail.bind("<Button-1>", self._on_impact_detail_click)
        self._impact_open = None
        self._impact_detail_hits = []
        self._impact_opened_at = 0.0
        # Clicking anywhere at all puts the cards back — the panel is a detail
        # view, not a mode, so it must never need a hunt for the right target.
        # Bound once for the life of the window (Tkinter's unbind(seq, funcid)
        # drops EVERY binding for that sequence, and the Dropdown owns one too),
        # and the handler is a single attribute test when no panel is open.
        try:
            self._root.bind("<Button-1>", self._on_click_outside_impact, add="+")
        except (AttributeError, tk.TclError):
            pass

        # Speed starts at the product's nominal 160 wpm; once the account has
        # enough voiced-speech data, _refresh_impact replaces it with the
        # user's real measured average (see StatsStore.snapshot).
        self._set_impact_card("speed", "160", "wpm", "4× faster than typing")

        self._refresh_impact()

    def _build_impact_range_bar(self) -> None:
        """Words-dictated count on the left, period picker on the right."""
        bar = self._card(self._impact_stack, inner_pad=(14, 10), margin=(0, 0))
        self._impact_today_card = bar.master  # the rounded-rect Canvas host
        brow = tk.Frame(bar, bg=C["surface"])
        brow.pack(fill="x")
        icv = tk.Canvas(brow, bg=C["surface"], highlightthickness=0, bd=0,
                        width=21, height=21)
        icv.pack(side="left")
        try:
            import ui_render
            _doc = ui_render.icon_doc(icv, 21, C["subtext"], bg=C["surface"])
        except Exception:
            _doc = None
        if _doc is not None:
            icv.create_image(0, 0, image=_doc, anchor="nw")
        else:
            _rr(icv, 3, 1, 15, 17, 3, fill=C["surface"], outline=C["subtext"], width=1.4)
            icv.create_line(6, 7, 12, 7, fill=C["subtext"], width=1.4)
            icv.create_line(6, 11, 12, 11, fill=C["subtext"], width=1.4)
        # Words-dictated range selector — replaces the static "Today" label so
        # the footer count can switch between today/week/month/year/all time.
        # Uses the shared Dropdown control (same as the mic and popup-position
        # selectors), not tk.OptionMenu — that posts a native Win32 menu which
        # ignores the configured colours and rendered as a white box. Left
        # un-widened (no fill="x") so it stays compact and inline where the
        # bold "Today" label was.
        # "Last 12 months", not "Last year": "last year" reads as 2025.
        # Ordered in pairs, because the panel reads them two to a row:
        # this / last, then the rolling windows short to long.
        _RANGE_LABELS = {
            "today":     "Today",
            "yesterday": "Yesterday",
            "week":      "This week",
            "lastweek":  "Last week",
            "month":     "This month",
            "lastmonth": "Last month",
            "3m":        "Last 3 months",
            "6m":        "Last 6 months",
            "12m":       "Last 12 months",
            "all":       "All time",
        }
        _RANGE_FROM_LABEL = {v: k for k, v in _RANGE_LABELS.items()}

        def _period_dates(label: str) -> str:
            # The exact days each tile covers, from the same bounds the cards
            # are scoped with, so the line can never disagree with the figures.
            try:
                from config import named_range_bounds
                b = named_range_bounds(_RANGE_FROM_LABEL.get(label),
                                       _date.today())
            except Exception as e:
                print(f"[AppWindow] Period dates failed: {e}")
                return ""
            return _period_span_label(*b) if b else "Every dictation"
        _cur_range = (getattr(self._config, "impact_range", "all")
                     if self._config else "all")
        # A saved span comes back as "custom:<start>:<end>"; anything else that
        # is not a known key is a stray value and falls back to lifetime.
        try:
            from config import parse_custom_range as _parse_span
        except Exception:
            _parse_span = lambda _v: None
        _span = _parse_span(_cur_range)
        if _cur_range == "year":        # "This year" left the list (v1.6.97)
            _cur_range = "12m"
        if _span is None and _cur_range not in _RANGE_LABELS:
            _cur_range = "all"
        self._impact_range = _cur_range

        self._impact_range_var = tk.StringVar(
            value=_span_label(*_span) if _span else _RANGE_LABELS[_cur_range])

        def _set_range(key: str) -> None:
            self._impact_range = key
            if self._config is not None:
                try:
                    self._config.impact_range = key
                    self._config.save_async()
                except Exception as e:
                    print(f"[AppWindow] Impact range save failed: {e}")
            self._refresh_impact()

        def _on_period(label: str) -> None:
            _set_range(_RANGE_FROM_LABEL.get(label, "all"))

        def _on_custom(start, end) -> None:
            _set_range(f"custom:{start.isoformat()}:{end.isoformat()}")

        # RangePicker, not Dropdown: the same list plus a From / to tab, so the
        # cards can be scoped to any span and not just the five named windows.
        # On the right, where a period filter sits in the CRM's cards; the
        # words count reads left to right from the icon. Its panel opens IN
        # this section (_toggle_range_panel), never as a floating list.
        self._impact_range_panel = tk.Canvas(
            self._impact_stack, bg=C["bg"], highlightthickness=0, bd=0,
            height=_IMPACT_CARD_H)
        _range_menu = RangePicker(brow, self._impact_range_var,
                                  list(_RANGE_LABELS.values()), bg=C["surface"],
                                  font=("Segoe UI", 10, "bold"),
                                  on_period=_on_period, on_custom=_on_custom,
                                  describe=_period_dates,
                                  panel=self._impact_range_panel,
                                  on_toggle=self._toggle_range_panel)
        if _span:
            _range_menu.set_custom(*_span)
        _range_menu.pack(side="right")
        self._impact_range_menu = _range_menu

        self._impact_today_lbl = tk.Label(
            brow, text="0 words dictated",
            fg=C["subtext"], bg=C["surface"], font=("Segoe UI", 10),
        )
        self._impact_today_lbl.pack(side="left", padx=(8, 0))


    def _toggle_range_panel(self, show: bool, paint=None) -> None:
        """Swap the range picker's panel in for the words bar + cards, or back.

        Same slot and same rule as the impact breakdowns: the panel takes the
        exact height the bar and cards occupied, so opening it never resizes
        the window and nothing below it moves. It lives in the page, so it can
        never spill past the window's edge or outlive the tab it belongs to."""
        panel = getattr(self, "_impact_range_panel", None)
        if panel is None:
            return
        title = getattr(self, "_impact_title", None)
        if show:
            self._close_impact_detail()
            try:
                block_h = self._impact_stack.winfo_height()
            except tk.TclError:
                return
            if block_h < 120:          # before the first layout pass
                block_h = _IMPACT_CARD_H + 56
            # The panel also takes the "Your impact" heading's line (its own
            # Periods / From / to header names what it is): ten periods with
            # their dates in the cards' height alone sat line on line, too
            # busy to scan (Ryan, 2026-10-28). The status gap above stays, so
            # the panel ends exactly where the cards did and nothing moves.
            top_gap = self._gap("status_impact")
            extra = 0
            if title is not None:
                try:
                    if title.winfo_ismapped():
                        extra = (title.winfo_height()
                                 + self._gap("impact_cards"))
                except tk.TclError:
                    extra = 0

            def _swap():
                self._impact_today_card.pack_forget()
                self._impact_row.pack_forget()
                if extra:
                    title.pack_forget()
                panel.configure(height=block_h + extra)
                panel.pack(fill="x", padx=20,
                           pady=(top_gap if extra else 0, 0))
                # Realise the width before drawing, or the first paint is at
                # width 1 and shows an empty card for a frame.
                try:
                    self._root.update_idletasks()
                except tk.TclError:
                    pass
                if paint is not None:
                    paint()
        else:
            def _swap():
                panel.pack_forget()
                if title is not None and not title.winfo_ismapped():
                    title.pack(fill="x", padx=20, before=self._impact_stack,
                               pady=(self._gap("status_impact"),
                                     self._gap("impact_cards")))
                self._impact_today_card.pack(fill="x", padx=20)
                self._impact_row.pack(fill="x", padx=20,
                                      pady=(self._gap("cards_words"), 0))
                if paint is not None:
                    paint()
            # Closing redraws the bar and three cards: 3-4 frames over ~100ms
            # uncovered (captured 2026-10-28). Opening paints one canvas and
            # was already one frame, so it stays instant.
            self._covered_change(_swap)
            return
        self._atomic_ui(_swap)

    def _set_impact_card(self, key: str, value: str, unit: str, sub: str) -> None:
        card = self._impact_cards.get(key)
        if not card:
            return
        card["value"], card["unit"], card["sub"] = value, unit, sub
        self._layout_impact_card(key)

    def _layout_impact_card(self, key: str) -> None:
        card = self._impact_cards.get(key)
        if not card:
            return
        cv = card["cv"]
        w = cv.winfo_width()
        h = _IMPACT_CARD_H
        if w < 40:
            return
        cv.delete("all")
        # Hover lifts the card so the whole tile reads as the clickable control
        # it is (it opens the breakdown). Same surface_hover token History uses.
        hovered = bool(card.get("hover"))
        surface = C["surface_hover"] if hovered else C["surface"]
        bgimg = self._impact_card_bg(cv, w, hovered)
        if bgimg is not None:
            card["bg_item"] = cv.create_image(0, 0, image=bgimg, anchor="nw")
        else:
            card["bg_item"] = None
            _rr(cv, 0, 0, w - 1, h - 1, 12, fill=surface,
                outline=C["accent"] if hovered else C["border"])
        cx = w // 2
        # The icon is an OPAQUE image with the card colour baked in (that is how
        # ui_render anti-aliases it), so it has to be re-rendered against the
        # hover surface too — leaving it on the base colour is what drew a
        # darker box around every icon the moment you hovered a card.
        photo = self._impact_icon_photo(cv, key, surface)
        if photo is not None:
            card["icon_item"] = cv.create_image(cx, 32, image=photo)
        else:
            card["icon_item"] = None
            card["icon"](cv, cx, 32, surface)
        # tkinter has no letter-spacing — hair spaces between characters give
        # the reference's tracked-out caption look.
        cv.create_text(cx, 66, text=" ".join(card["label"]),
                       fill=C["subtext"], font=("Segoe UI", 7, "bold"))
        # Value + unit centred as a pair, sharing one text baseline.
        # The figure is the card's focal point: wide gap above it, and it sits
        # tight to the description below.
        vw = self._impact_font_value.measure(card["value"])
        uw = self._impact_font_unit.measure(card["unit"]) if card["unit"] else 0
        gap = 5 if card["unit"] else 0
        x0 = cx - (vw + gap + uw) // 2
        # anchor="sw" pins the bounding-box bottom, and that box includes the
        # font's descender. The 18pt figure descends 6px and the 10pt unit only
        # 3px, so pinning both to the same y left "hrs"/"wpm"/"days" sitting 3px
        # low. Offset each by its own descent so the glyphs share a baseline.
        baseline = 110 - self._impact_font_value.metrics("descent")
        cv.create_text(x0, baseline + self._impact_font_value.metrics("descent"),
                       text=card["value"], fill=C["text"],
                       font=self._impact_font_value, anchor="sw")
        if card["unit"]:
            cv.create_text(x0 + vw + gap,
                           baseline + self._impact_font_unit.metrics("descent"),
                           text=card["unit"], fill=C["subtext"],
                           font=self._impact_font_unit, anchor="sw")
        cv.create_text(cx, 127, text=card["sub"], fill=C["subtext"],
                       font=("Segoe UI", 8))

    # ── Impact breakdown panels ───────────────────────────────────────────────
    #
    # Every headline number on Home is a claim, and a claim the user can't check
    # is just decoration. Clicking a card swaps the three-card row for a panel
    # that shows the working: where the minutes came from, what the wpm was
    # measured against, which days the streak actually covers. The panel takes
    # the row's slot rather than pushing content down, so Home keeps fitting on
    # one page with no scrolling.

    def _hover_impact_card(self, key: str, on: bool) -> None:
        """Hover swaps ONLY the cached background image. Re-running the whole
        card layout would delete("all") and redraw text and icons on every
        mouse crossing, which is a visible flicker — the same reason History
        re-fetches images instead of re-rendering rows (_sync_row_image_bg)."""
        card = self._impact_cards.get(key)
        if not card or card.get("hover") == on:
            return
        card["hover"] = on
        cv, item = card.get("cv"), card.get("bg_item")
        if cv is None or item is None:
            return
        img = self._impact_card_bg(cv, cv.winfo_width(), on)
        if img is None:
            self._layout_impact_card(key)
            return
        surface = C["surface_hover"] if on else C["surface"]
        icon_item = card.get("icon_item")
        icon_img = (self._impact_icon_photo(cv, key, surface)
                    if icon_item is not None else None)
        try:
            cv.itemconfigure(item, image=img)
            if icon_img is not None:
                cv.itemconfigure(icon_item, image=icon_img)
        except tk.TclError:
            pass

    @staticmethod
    def _impact_icon_photo(cv, key: str, bg: str):
        """The card glyph rendered against *bg*, or None without PIL. Cached in
        ui_render per (glyph, colour, bg), so a hover swap costs one dict hit
        after the first crossing."""
        try:
            import ui_render
            if key == "time":
                return ui_render.icon_clock(cv, 31, C["accent"], bg=bg)
            if key == "speed":
                return ui_render.icon_bolt(cv, 31, C["success"], bg=bg)
            return ui_render.icon_flame(cv, 31, C["accent"], cutout=bg, bg=bg)
        except Exception:
            return None

    @staticmethod
    def _impact_card_bg(cv, w: int, hovered: bool):
        """Cached rounded-rect background for an impact card, or None when PIL
        is unavailable (the caller then falls back to canvas primitives)."""
        if w < 40:
            return None
        try:
            import ui_render
            return ui_render.round_rect(
                cv, w, _IMPACT_CARD_H, 12,
                C["surface_hover"] if hovered else C["surface"],
                C["accent"] if hovered else C["border"], 1, C["bg"])
        except Exception:
            return None

    def _open_impact_detail(self, key: str) -> None:
        if getattr(self, "_impact_open", None) == key:
            self._close_impact_detail()
            return
        if getattr(self, "_impact_open", None):
            # Already showing a panel — just redraw it for the new metric.
            self._impact_open = key
            self._layout_impact_detail()
            return
        try:
            block_h = self._impact_stack.winfo_height()
        except tk.TclError:
            return
        # Fall back only before the first layout pass has run.
        if block_h < 120:
            block_h = _IMPACT_CARD_H + 56
        self._impact_open = key
        self._impact_panel_h = block_h
        self._impact_opened_at = time.monotonic()

        def _swap():
            self._impact_row.pack_forget()
            self._impact_today_card.pack_forget()
            self._impact_detail.configure(height=block_h)
            self._impact_detail.pack(fill="x", padx=20)
            # Realise the canvas width before drawing — a first-open panel has
            # no width until the layout runs, and drawing at width 1 would show
            # an empty card for one frame.
            try:
                self._root.update_idletasks()
            except tk.TclError:
                pass
            self._layout_impact_detail()

        # One frozen frame: hide, show, draw, present. Without this the swap
        # paints in stages and reads as a flicker.
        self._atomic_ui(_swap)

    def _close_impact_detail(self) -> None:
        if not getattr(self, "_impact_open", None):
            return
        self._impact_open = None

        def _swap():
            self._impact_detail.pack_forget()
            self._impact_today_card.pack(fill="x", padx=20)
            self._impact_row.pack(fill="x", padx=20,
                                  pady=(self._gap("cards_words"), 0))
            for k in self._impact_cards:
                self._impact_cards[k]["hover"] = False
                self._layout_impact_card(k)

        # Restoring the bar and three cards drew over 2-3 frames uncovered
        # (captured 2026-10-28); opening paints one canvas and stays as is.
        self._covered_change(_swap)

    # A click lands as "close" unless it hits a declared control. Guarded by a
    # short window after opening, because the second click of a double-click (or
    # a bounced one) lands on the panel that the first click just opened, and
    # closing on it reads as the panel flickering rather than as a toggle.
    _IMPACT_CLICK_GUARD = 0.25   # seconds

    def _impact_guard_open(self) -> bool:
        """True while the panel is too freshly opened to dismiss."""
        return (time.monotonic() - getattr(self, "_impact_opened_at", 0.0)
                < self._IMPACT_CLICK_GUARD)

    def _on_impact_detail_click(self, event) -> str:
        """Declared hit regions first (the calendar's month arrows and its
        Today link — the one thing that must stay clickable inside an open
        panel), and anything else closes."""
        for x0, y0, x1, y1, action in getattr(self, "_impact_detail_hits", ()):
            if x0 <= event.x <= x1 and y0 <= event.y <= y1:
                action()
                return "break"
        if not self._impact_guard_open():
            self._close_impact_detail()
        return "break"

    def _on_click_outside_impact(self, _event=None):
        """Any click elsewhere in the window closes an open breakdown. Clicks
        inside the panel never reach here — _on_impact_detail_click breaks the
        chain — so this is only the rest of the page."""
        if getattr(self, "_impact_open", None) and not self._impact_guard_open():
            self._close_impact_detail()

    # ── panel chrome ──────────────────────────────────────────────────────────

    def _panel_head(self, cv, w: int, key: str, title: str, right: str = "",
                    headline: str = "", headline_sub: str = "") -> None:
        """Card background, icon, and the close control. Normally draws the
        tracked-out title; when a `headline` is given (the time panel) the card's
        figure rides the header row instead — icon + "8.5 hrs" + "saved so far" —
        which frees the body below for an extra row."""
        h = self._panel_h()
        bgimg = None
        try:
            import ui_render
            bgimg = ui_render.round_rect(cv, w, h, 12,
                                         C["surface"], C["border"], 1, C["bg"])
        except Exception:
            bgimg = None
        if bgimg is not None:
            cv.create_image(0, 0, image=bgimg, anchor="nw")
        else:
            _rr(cv, 0, 0, w - 1, h - 1, 12,
                fill=C["surface"], outline=C["border"])
        card = self._impact_cards.get(key) or {}
        icon = card.get("icon")
        # Icon and caption share ONE line at the top, clear of the headline
        # figure below (_PANEL_VALUE_Y). At 31px on its own row the glyph ran
        # down into the "6.6 hrs" underneath it and the two read as one blob.
        if icon:
            icon(cv, 26, 20, None, 24)
        if headline:
            cv.create_text(46, 20, text=headline, anchor="w",
                           fill=C["text"], font=self._impact_font_head)
            if headline_sub:
                cv.create_text(
                    46 + self._impact_font_head.measure(headline) + 8, 22,
                    text=headline_sub, anchor="w",
                    fill=C["subtext"], font=("Segoe UI", 9))
        else:
            cv.create_text(46, 20, text=" ".join(title), anchor="w",
                           fill=C["subtext"], font=("Segoe UI", 7, "bold"))
        cv.create_text(w - 18, 20, text="✕", anchor="e",
                       fill=C["subtext"], font=("Segoe UI", 11))
        # No hit region for the ✕: every click that misses a control closes the
        # panel anyway (see _on_impact_detail_click), so the glyph is a signpost
        # rather than the only way out.
        if right:
            cv.create_text(w - 40, 20, text=right, anchor="e",
                           fill=C["subtext"], font=("Segoe UI", 9))

    @staticmethod
    def _panel_bar(cv, x: int, y: int, w: int, frac: float, colour: str) -> None:
        """Proportion bar. Always draws the full-width track so an empty
        measure still reads as 'none of this', not as a missing element."""
        _rr(cv, x, y, x + w, y + 6, 3, fill=_PANEL_TRACK, outline="")
        fill_w = int(max(0.0, min(1.0, frac)) * w)
        if fill_w >= 3:
            _rr(cv, x, y, x + fill_w, y + 6, 3, fill=colour, outline="")

    @staticmethod
    def _row_icon(cv, name: str, x: int, y: int, colour: str) -> None:
        """A small glyph in a panel row's left gutter, so each measure is
        recognisable at a glance. Reuses ui_render.icon_glyph (the same named
        icons the history rows and settings cards use), blended against the panel
        surface. Silently skips if the glyph or PIL is unavailable — the row is
        still complete without it."""
        try:
            import ui_render
            ph = ui_render.icon_glyph(cv, name, 16, colour, bg=C["surface"])
            if ph is not None:
                cv.create_image(x, y, image=ph, anchor="w")
        except Exception:
            pass

    @staticmethod
    def _fmt_span(minutes: float) -> str:
        """Human duration from minutes: '48s' / '1.5 min' / '24 min' / '5.4 hrs'.

        Small figures keep a decimal because this panel exists to be checked —
        rounding 1.5 min to '2 min' next to a '47s saved' headline makes the
        arithmetic look wrong."""
        m = max(0.0, float(minutes or 0.0))
        if m < 1:
            return f"{int(round(m * 60))}s"
        if m < 10:
            return f"{m:.1f}".rstrip("0").rstrip(".") + " min"
        if m < 90:
            return f"{int(round(m))} min"
        hrs = m / 60.0
        return f"{hrs:.1f} hrs" if hrs < 10 else f"{int(round(hrs))} hrs"

    def _panel_h(self) -> int:
        """Height of the open panel — the exact height the cards + words bar
        occupied, captured at open time so the page never changes size."""
        return int(getattr(self, "_impact_panel_h", _IMPACT_CARD_H))

    @staticmethod
    def _overall_typing_ratio(snap: dict) -> float:
        """Typing time ÷ the time you actually spent — speaking at your own
        measured rate plus the measured refine time. Under the speech-rate
        model this equals the speech multiple (effective_wpm / TYPING_WPM, e.g.
        224/40 = 5.6×), because both sides are pure production rates with
        thinking pauses excluded. That is deliberate: it means the speed panel
        and this figure AGREE, rather than the old split where the speed card
        said 5.6× and this said 3.4× (wall-clock, pauses in) and a footnote had
        to reconcile them. Computed here once from the same snapshot fields the
        time panel's 'Time using it' and 'Typing by hand' rows draw, so the two
        can never disagree."""
        import stats as stats_mod
        words = int(snap.get("total_words", 0))
        used_min = (float(snap.get("dictation_time_minutes", 0.0))
                    + float(snap.get("refine_seconds", 0.0)) / 60.0)
        if words <= 0 or used_min <= 0:
            return 0.0
        return (words / float(stats_mod.TYPING_WPM)) / used_min

    @staticmethod
    def _fmt_ratio(r: float) -> str:
        return f"{r:.1f}×".replace(".0×", "×")

    @staticmethod
    def _range_phrase(snap: dict) -> str:
        """'this week' / 'this month' … for the selected window, '' for 'all'.
        Lets the breakdown panels say which period they are showing."""
        rng = snap.get("range", "all")
        named = {"today": "today", "yesterday": "yesterday",
                 "week": "this week", "lastweek": "last week",
                 "month": "this month", "lastmonth": "last month",
                 "3m": "in the last 3 months", "6m": "in the last 6 months", "12m": "in the last 12 months",
                 "year": "this year"}.get(rng)
        if named:
            return named
        try:
            from config import parse_custom_range
            span = parse_custom_range(rng)
        except Exception:
            span = None
        return f"in {_span_label(*span)}" if span else ""

    def _layout_impact_detail(self) -> None:
        key = getattr(self, "_impact_open", None)
        cv = getattr(self, "_impact_detail", None)
        if not key or cv is None:
            return
        w = cv.winfo_width()
        if w < 60:
            return
        cv.delete("all")
        self._impact_detail_hits = []
        # Same window as the cards, so clicking a card drills into that card's
        # breakdown for the selected range.
        rng = getattr(self, "_impact_range", "all")
        snap = self._stats.snapshot(rng) if self._stats else {}
        if key == "time":
            self._draw_detail_time(cv, w, snap)
        elif key == "speed":
            self._draw_detail_speed(cv, w, snap)
        else:
            self._draw_detail_streak(cv, w, snap)

    # ── Time saved ────────────────────────────────────────────────────────────

    def _draw_detail_time(self, cv, w: int, snap: dict) -> None:
        import stats as stats_mod
        h = self._panel_h()
        dict_min = float(snap.get("dictation_saved_minutes", 0.0))
        ref_min = float(snap.get("refine_saved_minutes", 0.0))
        # What using the app cost you: the time spent speaking (your words at
        # your own measured rate, thinking pauses excluded — the same basis the
        # typing figure uses, so the comparison is like-for-like) plus the
        # measured time in the refine panel. Both are already netted off the
        # savings above.
        spoke_min = float(snap.get("dictation_time_minutes", 0.0))
        used_min = spoke_min + float(snap.get("refine_seconds", 0.0)) / 60.0
        total = dict_min + ref_min
        words = int(snap.get("total_words", 0))
        typing_min = words / float(stats_mod.TYPING_WPM) if words else 0.0
        # Typing time is the largest figure, so it anchors the bars: dictation
        # fills most of it, the time you actually spent is a small slice of it.
        biggest = max(dict_min, ref_min, used_min, typing_min, 0.0001)

        # The headline rides the header row now (icon + figure + "saved so far"),
        # which frees the body for a fourth row — see _panel_head.
        _phrase = self._range_phrase(snap)
        self._panel_head(cv, w, "time", "TIME SAVED",
                         headline=self._fmt_span(total),
                         headline_sub=f"saved {_phrase}".strip() if _phrase
                         else "saved so far")

        pad = 20
        inner = w - pad * 2
        label_x = pad + 24              # clears the row icon in the gutter

        n = int(snap.get("refine_count", 0))
        if n:
            in_app = float(snap.get("refine_seconds", 0.0)) / n
            manual = stats_mod.refine_manual_seconds(
                int(snap.get("refine_prompt_words", 0)) // max(1, n))
            ref_note = (f"{n:,} applied · ~{manual:.0f}s each by hand, "
                        f"{in_app:.0f}s here")
        else:
            ref_note = ("Nothing refined yet · about "
                        f"{stats_mod.refine_manual_seconds(0) - 9:.0f}s saved "
                        "each time")

        spent_note = f"{self._fmt_span(spoke_min)} speaking"
        if used_min - spoke_min >= 1 / 60.0:
            spent_note += f" + {self._fmt_span(used_min - spoke_min)} refining"
        spent_note += " · already deducted above"

        # The end-to-end multiple, shared with the speed panel's footnote
        # (_overall_typing_ratio) so the two panels quote the same figure.
        overall = self._overall_typing_ratio(snap)
        typing_note = f"{words:,} words at {stats_mod.TYPING_WPM} wpm"
        if overall > 0:
            typing_note += f" · {self._fmt_ratio(overall)} the time you spent"

        # Four rows, each with a leading icon: two savings (coloured), then the
        # cost and the typing-by-hand counterfactual (grey). One short line of
        # working each — the block is a fixed height and may not grow (_panel_h).
        rows = (
            ("mic", "Dictation", dict_min, C["accent"], C["text"],
             f"{words:,} words dictated"),
            ("wand", "AI refine", ref_min, C["success"], C["text"], ref_note),
            ("clock", "Time using it", used_min, _PANEL_DIM, C["subtext"],
             spent_note),
            ("keyboard", "Typing by hand", typing_min, _PANEL_DIM, C["subtext"],
             typing_note),
        )
        top = 48
        step = max(38, (h - top - 34) // 3)
        ys = tuple(top + i * step for i in range(4))
        # A hairline splits the two savings from the cost/counterfactual below,
        # so the grey figures never read as part of the total in the header.
        rule_y = (ys[1] + ys[2] + 25) // 2
        cv.create_line(pad, rule_y, w - pad, rule_y, fill=C["border"])
        for y, (icon, label, value, bar_col, label_col, note) in zip(ys, rows):
            self._row_icon(cv, icon, pad, y,
                           bar_col if bar_col != _PANEL_DIM else C["subtext"])
            cv.create_text(label_x, y, text=label, anchor="w",
                           fill=label_col, font=("Segoe UI", 9, "bold"))
            cv.create_text(w - pad, y, text=self._fmt_span(value), anchor="e",
                           fill=label_col if label_col == C["subtext"] else bar_col,
                           font=("Segoe UI", 9, "bold"))
            self._panel_bar(cv, pad, y + 11, inner, value / biggest, bar_col)
            cv.create_text(pad, y + 20, anchor="nw", width=inner, text=note,
                           fill=C["subtext"], font=("Segoe UI", 8))

    # ── Dictation speed ───────────────────────────────────────────────────────

    def _draw_detail_speed(self, cv, w: int, snap: dict) -> None:
        import stats as stats_mod
        h = self._panel_h()
        pad = 20
        inner = w - pad * 2
        wpm = int(snap.get("avg_wpm", 0) or 0)
        measured = wpm > 0
        shown = wpm or stats_mod.DICTATION_WPM
        ratio = shown / float(stats_mod.TYPING_WPM)

        # The figure rides the header row (icon + "224 wpm" + caption), the
        # same shape as the time panel's header, and the speech-rate multiple
        # takes the line the figure used to sit on. The multiple is shown
        # right above the rows it is computed from (224 / 40), so the
        # arithmetic checks at a glance.
        self._panel_head(cv, w, "speed", "DICTATION SPEED",
                         headline=f"{shown} wpm", headline_sub="dictation speed")
        cv.create_text(pad, _PANEL_VALUE_Y,
                       text=f"{self._fmt_ratio(ratio)} faster than typing",
                       anchor="w", fill=C["text"],
                       font=("Segoe UI", 12, "bold"))

        # Each row leads with an icon — you speaking, a keyboard, a pen — so the
        # three ways of getting words down read at a glance.
        rows = [
            ("mic", "You" if measured else "Dictation", shown, C["accent"]),
            ("keyboard", "Typing", stats_mod.TYPING_WPM, C["subtext"]),
            ("pen", "Handwriting", 20, _PANEL_DIM),
        ]
        fastest = max(r[2] for r in rows)
        top = 74
        label_x = pad + 24              # clears the row icon in the gutter
        # Three bars and a two-line note share whatever height is left.
        step = max(26, (h - top - 34) // 3)
        y = top
        for icon, label, value, colour in rows:
            self._row_icon(cv, icon, pad, y,
                           colour if colour != _PANEL_DIM else C["subtext"])
            cv.create_text(label_x, y, text=label, anchor="w", fill=C["text"],
                           font=("Segoe UI", 9))
            cv.create_text(w - pad, y, text=f"{value} wpm", anchor="e",
                           fill=C["subtext"], font=("Segoe UI", 9))
            self._panel_bar(cv, pad, y + 11, inner, value / float(fastest), colour)
            y += step

        win_wpm = int(snap.get("avg_wpm_window", 0) or 0)
        voiced_w = int(snap.get("voiced_words", 0))
        voiced_m = float(snap.get("voiced_seconds", 0.0)) / 60.0
        life_w = int(snap.get("lifetime_voiced_words", 0))
        life_m = float(snap.get("lifetime_voiced_seconds", 0.0)) / 60.0
        _phrase = self._range_phrase(snap)
        # Gate on the SAME `measured` flag that drives the shown figure (shown =
        # avg_wpm or nominal): when nothing is measured we show the nominal
        # number, so the body must be the unlock explainer — never a "measured
        # over N words" line. Only inside a measured result do we distinguish a
        # window rate from the lifetime fallback.
        if not measured:
            body = (f"Showing the nominal {stats_mod.DICTATION_WPM} wpm. "
                    f"Dictate 50 words ({life_w:,} so far) and this becomes "
                    f"your own measured speed.")
        elif win_wpm:
            # Measured over actual speech in the selected window, silence left
            # out. The time panel applies this same rate to the window's word
            # count, so the multiple here and the "time you spent" figure there
            # agree — no 5.6×-vs-3.4× reconciliation to explain any more.
            _p = f" {_phrase}" if _phrase else ""
            body = (f"From {voiced_w:,} words over {self._fmt_span(voiced_m)} "
                    f"of speech{_p}, silence left out.")
        else:
            # Not enough speech in this window yet, so the card shows your
            # lifetime rate rather than dropping to the nominal default.
            _p = f" for {_phrase}" if _phrase else ""
            body = (f"Your typical speed, from {life_w:,} words over "
                    f"{self._fmt_span(life_m)} of speech, not enough{_p} yet.")
        cv.create_text(pad, min(y + 2, h - 30), anchor="nw", width=inner,
                       text=body, fill=C["subtext"], font=("Segoe UI", 8))

    # ── Day streak ────────────────────────────────────────────────────────────

    def _draw_detail_streak(self, cv, w: int, snap: dict) -> None:
        """A real month calendar: fixed 6x7 grid, leading/trailing days from the
        neighbouring months greyed out, Monday first, today ringed — and a flame
        on every day dictated. The streak figure rides in the header rather than
        on its own line, because the grid needs the height."""
        import datetime
        h = self._panel_h()
        days = int(snap.get("streak_days", 0))
        best = int(snap.get("best_streak", 0))
        active = set(snap.get("active_days", ()))
        # Header matches the card face: a bounded window shows days-active-in-it,
        # 'all' shows the running streak. The calendar below is always the whole
        # picture (every burning day, navigable) regardless of the window.
        _phrase = self._range_phrase(snap)
        if _phrase:
            _n = int(snap.get("active_in_range", 0))
            _right = f"{_n} active · {_phrase}"
        else:
            _right = f"{days} day{'' if days == 1 else 's'} · best {best}"
        self._panel_head(cv, w, "streak", "DAY STREAK", right=_right)

        pad = 18
        today = datetime.date.today()
        this_month = today.replace(day=1)
        month = getattr(self, "_streak_month", None) or this_month
        self._streak_month = month

        # Month picker: arrows step either way, and the month name jumps back to
        # today when you have wandered off (the reference calendar's Today link).
        nav_y = _PANEL_VALUE_Y
        cv.create_text(w // 2, nav_y, text=month.strftime("%B %Y"),
                       fill=C["text"], font=("Segoe UI", 10, "bold"))
        for label, dx, delta in (("‹", pad + 4, -1), ("›", w - pad - 4, 1)):
            cv.create_text(dx, nav_y, text=label, fill=C["subtext"],
                           font=("Segoe UI", 14, "bold"))
            # Registered hit regions are the ONLY clicks inside a panel that
            # don't dismiss it, so the month picker has to be one.
            self._impact_detail_hits.append(
                (dx - 14, nav_y - 8, dx + 14, nav_y + 14,
                 lambda d=delta: self._step_streak_month(d)))
        if month != this_month:
            cv.create_text(w - pad - 24, nav_y, text="Today", anchor="e",
                           fill=C["accent"], font=("Segoe UI", 8, "bold"))
            self._impact_detail_hits.append(
                (w - pad - 66, nav_y - 8, w - pad - 20, nav_y + 12,
                 self._jump_streak_to_today))

        # 6 rows x 7 columns, always — a fixed grid keeps the panel the same
        # height whichever month you land on.
        head_y = nav_y + 22
        grid_top = head_y + 10
        avail = max(60, h - grid_top - 6)
        row_h = max(14, min(30, avail // 6))
        cell_w = min(36, (w - pad * 2) // 7)
        x0 = (w - cell_w * 7) // 2
        for i, name in enumerate(("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")):
            cv.create_text(x0 + i * cell_w + cell_w // 2, head_y, text=name,
                           fill=_PANEL_DIM, font=("Segoe UI", 7, "bold"))

        # Two flames: full accent for this month, muted for the neighbouring
        # months. Those days were still used — hiding them would break a run
        # that spans a month boundary — but they must not read as this month's.
        flame = flame_dim = None
        try:
            import ui_render
            size = min(row_h, cell_w) - 8
            flame = ui_render.icon_flame(cv, size, C["accent"],
                                         cutout=C["surface"], bg=C["surface"])
            flame_dim = ui_render.icon_flame(cv, size, "#6b4a12",
                                             cutout=C["surface"], bg=C["surface"])
        except Exception:
            flame = flame_dim = None

        first = month.replace(day=1)
        start = first - datetime.timedelta(days=first.weekday())  # back to Monday
        for i in range(42):
            d = start + datetime.timedelta(days=i)
            cx = x0 + (i % 7) * cell_w + cell_w // 2
            cy = grid_top + (i // 7) * row_h + row_h // 2
            in_month = (d.month == month.month and d.year == month.year)
            if d == today:
                r = min(row_h, cell_w) // 2 - 1
                _rr(cv, cx - r, cy - r, cx + r, cy + r, 5,
                    fill="", outline=C["accent"], width=1)
            if d.isoformat() in active:
                # A used day is the flame alone — the date would only compete
                # with it, and which days burn is the whole point of the grid.
                img = flame if in_month else flame_dim
                if img is not None:
                    cv.create_image(cx, cy, image=img)
                else:
                    cv.create_text(cx, cy, text="●",
                                   fill=C["accent"] if in_month else "#6b4a12",
                                   font=("Segoe UI", 10, "bold"))
                continue
            if not in_month:
                colour = "#383838"          # neighbouring month, context only
            elif d > today:
                colour = "#3f3f3f"          # not a missed day yet
            elif d == today:
                colour = C["accent"]
            elif _is_weekend_date(d):
                colour = _PANEL_DIM         # never required, so never a failure
            else:
                colour = C["subtext"]
            cv.create_text(cx, cy, text=str(d.day), fill=colour,
                           font=("Segoe UI", 8))

    def _step_streak_month(self, delta: int) -> None:
        import datetime
        month = (getattr(self, "_streak_month", None)
                 or datetime.date.today().replace(day=1))
        if delta < 0:
            month = (month - datetime.timedelta(days=1)).replace(day=1)
        else:
            month = (month + datetime.timedelta(days=32)).replace(day=1)
        self._streak_month = month
        self._layout_impact_detail()

    def _jump_streak_to_today(self) -> None:
        import datetime
        self._streak_month = datetime.date.today().replace(day=1)
        self._layout_impact_detail()

    # Impact icons are PIL-rendered (anti-aliased, cached in ui_render); the
    # canvas-primitive bodies below are the no-PIL fallback only.

    @staticmethod
    def _draw_icon_clock(cv, cx, cy, bg=None, size=31):
        bg = bg or C["surface"]
        try:
            import ui_render
            photo = ui_render.icon_clock(cv, size, C["accent"], bg=bg)
        except Exception:
            photo = None
        if photo is not None:
            cv.create_image(cx, cy, image=photo)
            return
        r = 11
        cv.create_oval(cx - r, cy - r, cx + r, cy + r,
                       outline=C["accent"], width=2)
        cv.create_line(cx, cy, cx, cy - 6, fill=C["accent"], width=2,
                       capstyle="round")
        cv.create_line(cx, cy, cx + 5, cy + 2.5, fill=C["accent"], width=2,
                       capstyle="round")

    @staticmethod
    def _draw_icon_bolt(cv, cx, cy, bg=None, size=31):
        bg = bg or C["surface"]
        try:
            import ui_render
            photo = ui_render.icon_bolt(cv, size, C["success"], bg=bg)
        except Exception:
            photo = None
        if photo is not None:
            cv.create_image(cx, cy, image=photo)
            return
        pts = [(2.5, -12), (-7, 1.5), (-1, 1.5), (-2.5, 12), (7, -1.5), (1, -1.5)]
        cv.create_polygon([(cx + dx, cy + dy) for dx, dy in pts],
                          fill=C["success"], outline="")

    @staticmethod
    def _draw_icon_flame(cv, cx, cy, bg=None, size=31):
        """Filled teardrop flame with a lick curling off the left, matching the
        reference. Filled reads far better than a stroke at this size."""
        bg = bg or C["surface"]
        try:
            import ui_render
            photo = ui_render.icon_flame(cv, size, C["accent"],
                                         cutout=bg, bg=bg)
        except Exception:
            photo = None
        if photo is not None:
            cv.create_image(cx, cy, image=photo)
            return
        outer = [
            (0.5, -12),      # tip
            (4.5, -6.5),
            (7, -1),
            (7.5, 4),
            (4.5, 9.5),
            (0, 11.5),
            (-4.5, 9.5),
            (-7.5, 4.5),
            (-7, -0.5),
            (-4, -4),
            (-2.5, -1),      # inner notch — the flame's curl
            (-1.5, -5.5),
        ]
        cv.create_polygon([(cx + dx, cy + dy) for dx, dy in outer],
                          fill=C["accent"], outline="", smooth=1)
        # Inner cut-out gives the two-tone flame depth without a second colour.
        inner = [(0.5, 1), (3.5, 4.5), (2.5, 8.5), (-0.5, 10),
                 (-3.5, 8), (-3, 4)]
        cv.create_polygon([(cx + dx, cy + dy) for dx, dy in inner],
                          fill=C["surface"], outline="", smooth=1)

    def _refresh_impact(self) -> None:
        """Recompute the impact cards from the stats store. Main thread only —
        background callers must come through _ui_after."""
        if not getattr(self, "_stats", None) or not hasattr(self, "_impact_cards"):
            return
        # All three cards follow the words-range dropdown: the snapshot is scoped
        # to the selected window so time-saved / speed / streak read for that
        # period, not lifetime (rng='all' is lifetime, the impressive default).
        rng = getattr(self, "_impact_range", "all")
        try:
            snap = self._stats.snapshot(rng)
        except Exception as e:
            print(f"[AppWindow] Impact refresh failed: {e}")
            return

        m = snap["saved_minutes"]
        if m <= 0:
            # Nothing dictated yet in this window. The "< 1" bucket below read
            # as a claim to have already saved time on a brand-new account,
            # which is the first thing a new user sees and is not true.
            v, u, s = "0", "min", "Dictate to start saving"
        elif m < 1:
            v, u, s = "< 1", "min", "A tiny moment"
        elif m < 10:
            v, u, s = str(int(m)), "min", "Every word counts"
        elif m < 60:
            v, u, s = str(int(m)), "min", "Adding up nicely"
        elif m < 600:
            v, u, s = f"{m / 60:.1f}", "hrs", "Real time back"
        else:
            v, u, s = str(int(round(m / 60))), "hrs", "Real time back"
        self._set_impact_card("time", v, u, s)

        # avg_wpm counts voiced speech only (silence excluded upstream in
        # Recorder.voiced_seconds / StatsStore), so once it unlocks the card
        # shows the user's real speed and equivalent typing multiple.
        wpm = snap.get("avg_wpm") or 0
        if wpm:
            ratio = wpm / 40.0
            ratio_txt = f"{ratio:.1f}".rstrip("0").rstrip(".")
            self._set_impact_card("speed", str(int(round(wpm))), "wpm",
                                  f"{ratio_txt}× faster than typing")
        elif int(snap.get("total_words", 0)) <= 0:
            # Never dictated: the nominal 160 below is the modelled speed the
            # savings maths uses, not this person's, and presenting it as their
            # "dictation speed" on a fresh account is the same untruth the time
            # card told. The nominal fallback still stands once there IS data
            # but the window is too thin to measure (see the v1.6.70 decision).
            self._set_impact_card("speed", "-", "wpm", "Dictate to measure")
        else:
            self._set_impact_card("speed", "160", "wpm", "4× faster than typing")

        # The streak is a running lifetime concept, so 'all' shows the true
        # streak; a bounded window instead shows how many days were dictated
        # WITHIN it ("5 days · active this week") — the honest windowed reading
        # of the same card, with the calendar breakdown still showing the whole
        # picture when clicked.
        if rng == "all":
            n = snap["streak_days"]
            if n == 0:
                sub = "Dictate today to begin"
            elif snap["streak_active_today"]:
                sub = "Keep it going"
            elif snap.get("streak_weekend_grace"):
                sub = "Safe over the weekend"
            else:
                sub = "Dictate to keep it"
        else:
            n = int(snap.get("active_in_range", 0))
            _rlabel = self._range_phrase(snap)
            sub = (f"active {_rlabel}".strip() if n
                   else f"No days yet {_rlabel}".strip())
        self._set_impact_card("streak", str(n), "day" if n == 1 else "days", sub)

        words_map = snap.get("words") or {}
        tw = int(words_map.get(rng, snap.get("today_words", 0)))
        if hasattr(self, "_impact_today_lbl"):
            self._impact_today_lbl.configure(
                text=f"{tw:,} word{'' if tw == 1 else 's'} dictated")

        # An open breakdown is showing the same numbers — keep it live.
        if getattr(self, "_impact_open", None):
            self._layout_impact_detail()

    def _schedule_midnight_refresh(self) -> None:
        """Roll the cards over at local midnight so Today resets and the
        streak flips without a restart."""
        root = self._root
        if not root:
            return
        now = datetime.now()
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5,
                                                microsecond=0)
        ms = max(1000, int((nxt - now).total_seconds() * 1000))

        def _roll():
            self._refresh_impact()
            self._schedule_midnight_refresh()

        try:
            root.after(ms, _roll)
        except Exception:
            pass

    # ── Hotkey tab ────────────────────────────────────────────────────────────

    _HELP_HANDS_FREE = (
        f"Tap the keys once and {brand.PRODUCT_SHORT_NAME} starts listening. Tap them again "
        "and it stops, then types what you said into whatever you were "
        "already working in, no need to hold anything down.\n\n"
        "Press Change Hotkey to set your own. Any single key (F9, for "
        "instance) or any combination of two works."
    )
    _HELP_PTT = (
        "Hold the keys down while you talk and let go when you are done, "
        f"the way a walkie-talkie works. {brand.PRODUCT_SHORT_NAME} types what you said the "
        "moment you release. Best when you want short bursts and nothing "
        "left listening by accident.\n\n"
        "Press Change Hotkey to set your own. Any single key (F9, for "
        "instance) or any combination of two works."
    )
    _HELP_REFINE = (
        "Highlight some text anywhere, an email, a document, a chat box, "
        f"then press these keys. {brand.PRODUCT_SHORT_NAME} reads what you selected and offers "
        "a tidier version you can drop straight back in its place.\n\n"
        "Press Change Hotkey to set your own. Any single key (F9, for "
        "instance) or any combination of two works."
    )

    def _micro_label(self, parent, text: str, help_text: str) -> tk.Frame:
        """A small-caps section label with a "?" beside it. The row is its own
        frame so the dot sits ON the baseline rather than stretching the
        label, which is what a plain side-by-side pack does to a filled one."""
        row = tk.Frame(parent, bg=C["surface"])
        tk.Label(row, text=" ".join(text), fg=C["subtext"], bg=C["surface"],
                 font=("Segoe UI", 7, "bold"), anchor="w").pack(side="left")
        HelpDot(row, help_text, bg=C["surface"]).pack(side="left", padx=(5, 0))
        return row

    def _build_hotkey_tab(self, parent: tk.Frame) -> None:
        # Scrollable container — ScrollPane, not a Canvas: cards are child
        # HWNDs and canvas blit-scroll is what minted the ghost duplicates.
        self._hk_cv = ScrollPane(parent, bg=C["bg"], stepper=self._scroll_step)
        _hk_cv = self._hk_cv
        _hk_sb = ModernScrollbar(
            parent, command=lambda *a: self._scrollbar_command(_hk_cv, *a))
        _hk_cv.configure(yscrollcommand=_hk_sb.set)
        _hk_sb.pack(side="right", fill="y")
        _hk_cv.pack(side="left", fill="both", expand=True)
        parent = _hk_cv.content

        def _card_title(card, icon: str, title: str, subtitle: str = "",
                        help_text: str = "") -> None:
            # Glyph in a tinted rounded-square badge, title and one-line
            # subtitle stacked beside it. The badge is 34px and the two text
            # lines together are ~31px, so the header costs 8px more than the
            # bare glyph did -- paid for below by dropping the refine card's
            # divider and tightening the card padding, because this tab has
            # to keep fitting on one page without scrolling.
            row = tk.Frame(card, bg=C["surface"])
            row.pack(fill="x")
            ph = None
            try:
                ph = ui_render.icon_badge(
                    row, icon, glyph=20, box=34, color=C["accent"],
                    badge=ui_render.mix(C["surface"], C["accent"], 0.10),
                    ring=0.62, bg=C["surface"])
            except Exception:
                ph = None
            if ph is not None:
                lbl = tk.Label(row, image=ph, bg=C["surface"])
                lbl.image = ph          # the cache owns it, but be explicit
                lbl.pack(side="left", padx=(0, 10))
            stack = tk.Frame(row, bg=C["surface"])
            stack.pack(side="left", fill="x", expand=True)
            title_row = tk.Frame(stack, bg=C["surface"])
            title_row.pack(fill="x")
            tk.Label(title_row, text=title, fg=C["text"], bg=C["surface"],
                     font=("Segoe UI", 10, "bold"), anchor="w").pack(side="left")
            if help_text:
                HelpDot(title_row, help_text, bg=C["surface"]).pack(
                    side="left", padx=(6, 0))
            if subtitle:
                sub = tk.Label(stack, text=subtitle, fg=C["subtext"],
                               bg=C["surface"], font=("Segoe UI", 8),
                               anchor="w", justify="left")
                sub.pack(fill="x", pady=(1, 0))
                self._autowrap(sub)
            # Hairline under the header, so the badge + strapline read as a
            # header rather than as the first item in the list below it.
            tk.Frame(card, bg=C["border"], height=1).pack(fill="x",
                                                          pady=(7, 0))

        # ── Dictation hotkeys ────────────────────────────────────────────────
        card1 = self._card(parent, inner_pad=(18, 6), margin=(0, 2))
        _card_title(card1, "mic", "Dictation",
                    "Control your dictation with ease.")

        # Mode state must exist before the description below — its wording
        # depends on hold vs toggle (legacy hold configs keep hold semantics
        # on the main bind; there is no UI to change mode any more, the
        # push-to-talk bind below covers hold-style dictation).
        _init_mode = getattr(self._config, "mode", "toggle") if self._config else "toggle"
        self._mode_toggle_on = (_init_mode == "toggle")

        # Hands-free and push-to-talk sit side by side so the refine card
        # below stays on screen without scrolling. Buttons stack vertically
        # inside each column because two columns at MIN_W leave ~155px each.
        cols = tk.Frame(card1, bg=C["surface"])
        cols.pack(fill="x", pady=(4, 0))
        cols.columnconfigure(0, weight=1, uniform="hk")
        cols.columnconfigure(2, weight=1, uniform="hk")

        col_hf = tk.Frame(cols, bg=C["surface"])
        col_hf.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        tk.Frame(cols, bg=C["border"], width=1).grid(row=0, column=1, sticky="ns")
        col_ptt = tk.Frame(cols, bg=C["surface"])
        col_ptt.grid(row=0, column=2, sticky="nsew", padx=(6, 0))

        self._micro_label(col_hf, "HANDS-FREE",
                          self._HELP_HANDS_FREE).pack(fill="x")

        self._hotkey_display_lbl = KeyCapRow(
            col_hf, text=self._hotkey or "ALT+V", bg=C["surface"])
        self._hotkey_display_lbl.pack(fill="x", pady=(0, 0))

        self._hotkey_record_msg = tk.Label(
            col_hf,
            text=self._hotkey_help_text(),
            fg=C["subtext"], bg=C["surface"],
            font=("Segoe UI", 9), justify="left", anchor="w", wraplength=150,
        )
        self._hotkey_record_msg.pack(fill="x", pady=(0, 3))
        self._autowrap(self._hotkey_record_msg)

        # Stacked, each sized to its label. "Change Hotkey" spelt out does
        # not fit beside a Save button in a ~155px column at any font this UI
        # uses, and the label is worth more than the row.
        self._record_btn = self._hotkey_btn(
            col_hf, "Change Hotkey", self._toggle_hotkey_recording)
        self._record_btn.pack(anchor="w")

        # No command until a new combo is captured -- a SurfaceButton with no
        # command is inert and doesn't offer a hover, which is the whole
        # disarmed state.
        self._save_btn = self._save_btn_new(col_hf)
        self._save_btn.pack(anchor="w", pady=(5, 0))

        self._micro_label(col_ptt, "PUSH-TO-TALK",
                          self._HELP_PTT).pack(fill="x")

        self._ptt_display_lbl = KeyCapRow(
            col_ptt, text=self._ptt_hotkey or "Not set", bg=C["surface"],
            accent=C["accent"] if self._ptt_hotkey else C["subtext"])
        self._ptt_display_lbl.pack(fill="x", pady=(0, 0))

        self._ptt_record_msg = tk.Label(
            col_ptt,
            text=self._ptt_help_text(),
            fg=C["subtext"], bg=C["surface"],
            font=("Segoe UI", 9), justify="left", anchor="w", wraplength=150,
        )
        self._ptt_record_msg.pack(fill="x", pady=(0, 3))
        self._autowrap(self._ptt_record_msg)

        self._ptt_record_btn = self._hotkey_btn(
            col_ptt, "Change Hotkey" if self._ptt_hotkey else "Set Hotkey",
            self._toggle_ptt_recording)
        self._ptt_record_btn.pack(anchor="w")

        self._ptt_save_btn = self._save_btn_new(col_ptt)
        self._ptt_save_btn.pack(anchor="w", pady=(5, 0))

        # ── Refine selection hotkey ───────────────────────────────────────────────
        card2 = self._card(parent, inner_pad=(18, 6), margin=(0, 2))
        _card_title(card2, "wand", "Refine selection",
                    "Improve any selected text instantly.",
                    help_text=self._HELP_REFINE)

        self._refine_hotkey_display_lbl = KeyCapRow(
            card2, text=self._refine_hotkey or "ALT+R", bg=C["surface"])
        self._refine_hotkey_display_lbl.pack(fill="x", pady=(2, 1))

        # The divider that used to sit here is gone: the header subtitle now
        # separates the two halves, and its 11px is part of what pays for the
        # taller header (this tab must not start scrolling).

        self._refine_record_msg = tk.Label(
            card2,
            text="Select text, then press it. AI improves the wording.",
            fg=C["subtext"], bg=C["surface"],
            font=("Segoe UI", 9), justify="left", anchor="w", wraplength=340,
        )
        self._refine_record_msg.pack(fill="x", pady=(0, 3))
        self._autowrap(self._refine_record_msg)

        # The refine card is full width, so its pair sits side by side --
        # two stacked buttons across a 344px card would read as a form, not
        # as a control.
        btn_row2 = tk.Frame(card2, bg=C["surface"])
        btn_row2.pack(fill="x")

        self._refine_record_btn = self._hotkey_btn(
            btn_row2, "Change Hotkey", self._toggle_refine_hotkey_recording)
        self._refine_record_btn.pack(side="left", padx=(0, 8))

        self._refine_save_btn = self._save_btn_new(btn_row2)
        self._refine_save_btn.pack(side="left")

        feedback_hint = tk.Label(parent,
            text="Alt+F: speak feedback, then tap again to review.",
            fg=C["subtext"], bg=C["bg"], font=("Segoe UI", 9),
            anchor="w", justify="left", wraplength=300)
        feedback_hint.pack(fill="x", padx=24, pady=(0, 2))
        self._autowrap(feedback_hint)
        self._surface_btn(parent, "Type feedback or request a feature",
            self._open_general_feedback, font=("Segoe UI", 9), padx=10,
            pady=3, bg=C["bg"]).pack(anchor="w", padx=24, pady=(0, 2))

    # Help text is one short line of plain words. It is the first thing a new
    # user reads, so it says what the key does and stops there.

    @staticmethod
    def _spaced(combo: str) -> str:
        """ALT+V -> "ALT + V", so the sentence reads like the caps above it."""
        return " + ".join(p.strip() for p in (combo or "").split("+") if p.strip())

    def _hotkey_help_text(self) -> str:
        hk = self._spaced((self._hotkey or "ALT+V").upper())
        if getattr(self, "_mode_toggle_on", True):
            return f"Tap {hk} to start, tap again to stop."
        return f"Hold {hk} to talk, let go to type."

    def _ptt_help_text(self) -> str:
        if self._ptt_hotkey:
            return f"Hold {self._spaced(self._ptt_hotkey)} to talk, let go to type."
        return "Set a key to hold while talking."

    def _update_home_ptt_row(self) -> None:
        """Show/hide the Home tab's push-to-talk hint to match the bind."""
        row = getattr(self, "_home_ptt_row", None)
        if row is None:
            return
        try:
            if self._ptt_hotkey:
                self._home_ptt_lbl.configure(text=self._ptt_hotkey)
                if not row.winfo_ismapped():
                    row.pack(fill="x", pady=(4, 0),
                             before=self._refine_hint_row)
            else:
                row.pack_forget()
        except tk.TclError:
            pass

    def _toggle_hotkey_recording(self) -> None:
        if self._recording_hotkey:
            self._stop_hotkey_recording(cancelled=True)
        else:
            self._start_hotkey_recording()

    def _start_hotkey_recording(self) -> None:
        # All recorders share the root <KeyPress> binding — only one can be
        # live, or stopping either would strand the other mid-recording.
        if self._recording_refine_hotkey:
            self._stop_refine_hotkey_recording(cancelled=True)
        if self._recording_ptt_hotkey:
            self._stop_ptt_recording(cancelled=True)
        self._recording_hotkey = True
        self._pending_hotkey = None
        self._suspend_global_hotkeys()
        self._record_btn.configure(text="Cancel", bg=C["error"],
                                   fg=C["text"])
        self._hotkey_record_msg.configure(
            text="Press your new key or combination… (Escape to cancel)",
            fg=C["accent"],
        )
        self._hotkey_display_lbl.configure(text="…")
        self._root.focus_force()
        self._root.bind("<KeyPress>",   self._on_hk_keypress)
        self._root.bind("<KeyRelease>", self._on_hk_keyrelease)

    _TK_CTRL  = 0x0004
    _TK_ALT   = 0x20000
    _TK_SHIFT = 0x0001

    # ── Shared shortcut-capture machinery ─────────────────────────────────────

    # Keys that are safe to bind on their own: they carry no character, so a
    # bare bind can't fire in the middle of ordinary typing.
    _STANDALONE_KEYS = frozenset(
        [f"f{n}" for n in range(1, 25)]
        + ["caps lock", "insert", "pause", "scroll_lock", "print", "home",
           "end", "pageup", "pagedown", "num_lock"]
    )

    # Virtual-key code → the name hotkey_manager._vk_code() understands.
    # Deliberately the inverse of its _VK_MAP: a captured key that maps to
    # anything else registers as vk 0, i.e. a shortcut that saves and then
    # never fires. tkinter's keysym is NOT good enough on its own — Alt+; comes
    # through as "semicolon", which _vk_code() cannot resolve.
    _VK_KEY_NAMES = {
        **{c: chr(c).lower() for c in range(0x41, 0x5B)},        # A–Z
        **{0x30 + d: str(d) for d in range(10)},                 # 0–9
        **{0x70 + n: f"f{n + 1}" for n in range(12)},            # F1–F12
        0x20: "space", 0x09: "tab", 0x0D: "enter", 0x1B: "esc",
        0x24: "home", 0x23: "end", 0x21: "pageup", 0x22: "pagedown",
        0x2D: "insert", 0x2E: "delete", 0x14: "caps lock",
        0x26: "up", 0x28: "down", 0x25: "left", 0x27: "right",
        0xC0: "`", 0xBD: "-", 0xBB: "=", 0xDB: "[", 0xDD: "]",
        0xDC: "\\", 0xBA: ";", 0xDE: "'", 0xBC: ",", 0xBE: ".", 0xBF: "/",
    }

    # (name, virtual-key codes) for every modifier, left and right variants.
    _MODIFIER_PROBE = (
        ("ctrl",  (0xA2, 0xA3, 0x11)),
        ("alt",   (0xA4, 0xA5, 0x12)),
        ("shift", (0xA0, 0xA1, 0x10)),
        ("super", (0x5B, 0x5C)),
    )

    def _physical_modifiers(self) -> list:
        """Modifiers actually held down, straight from Windows.

        event.state is not trustworthy here: Windows folds Ctrl+Alt into AltGr
        and Tk then reports the press with its Ctrl bit only, so capturing
        Ctrl+Alt+R silently recorded CTRL+R (measured). GetAsyncKeyState is read
        inside the key handler, so it is the state at the moment of the press."""
        held = []
        try:
            u32 = ctypes.windll.user32
            for name, vks in self._MODIFIER_PROBE:
                if any(u32.GetAsyncKeyState(vk) & 0x8000 for vk in vks):
                    held.append(name)
        except Exception:
            pass
        return held

    def _suspend_global_hotkeys(self) -> None:
        """Take the live binds down for the duration of a capture.

        Without this the recorder is blind to the very shortcuts a user is most
        likely to re-press: RegisterHotKey eats the combo at OS level, so the
        keystroke never reaches this window, and the bound ACTION runs instead.
        For refine that action synthesises Ctrl+C to copy the selection, and
        that Ctrl+C is what the recorder captured — pressing ALT+R recorded
        CTRL+C."""
        if self._hotkeys_suspended or not self._on_hotkey_capture:
            return
        self._hotkeys_suspended = True
        try:
            self._on_hotkey_capture(True)
        except Exception as e:
            print(f"[AppWindow] Could not suspend hotkeys for capture: {e}")

    def _resume_global_hotkeys(self) -> None:
        if not self._hotkeys_suspended:
            return
        self._hotkeys_suspended = False
        if not self._on_hotkey_capture:
            return
        try:
            self._on_hotkey_capture(False)
        except Exception as e:
            print(f"[AppWindow] Could not resume hotkeys after capture: {e}")

    def _cancel_hotkey_capture(self) -> None:
        """Abandon any in-flight capture. Leaving the tab or hiding the window
        must never strand the app with its hotkeys suspended — that is the whole
        app dead until restart."""
        try:
            if self._recording_hotkey:
                self._stop_hotkey_recording(cancelled=True)
            if self._recording_ptt_hotkey:
                self._stop_ptt_recording(cancelled=True)
            if self._recording_refine_hotkey:
                self._stop_refine_hotkey_recording(cancelled=True)
        except Exception as e:
            # Broad on purpose: whatever went wrong tidying the card up, the
            # binds MUST come back on the line below.
            print(f"[AppWindow] Hotkey capture cancel failed: {e}")
        # Belt and braces: whatever happened above, the binds come back.
        self._resume_global_hotkeys()

    def _combo_from_event(self, event) -> Optional[str]:
        """The pressed combination, or None for a modifier-only press."""
        keysym = event.keysym.lower()
        if keysym in ("control_l", "control_r", "alt_l", "alt_r",
                      "shift_l", "shift_r", "super_l", "super_r",
                      "meta_l", "meta_r"):
            return None
        # Union of what Tk reports and what is physically down — Tk under-reports
        # (Ctrl+Alt), and a modifier can only be missed, never invented.
        held = set(self._physical_modifiers())
        state = getattr(event, "state", 0) or 0
        if state & self._TK_CTRL:  held.add("ctrl")
        if state & self._TK_ALT:   held.add("alt")
        if state & self._TK_SHIFT: held.add("shift")
        mods = [m for m, _vks in self._MODIFIER_PROBE if m in held]

        # The VK code is authoritative for the base key; the keysym varies with
        # the modifiers held ("R" under Alt, "r" under Shift) and names some keys
        # in a way the registrar cannot resolve.
        base = self._VK_KEY_NAMES.get(getattr(event, "keycode", 0) or 0)
        if not base:
            base = self._norm_keysym(keysym)
        if base in ("shift", "control", "alt", "win", "??"):
            return None
        return "+".join(mods + [base]) if mods else base

    def _combo_conflict(self, combo: str, slot: str) -> str:
        """Why this combo can't be used for ``slot``, or "" if it's fine.

        Two rules, both of which shipped as real breakage: a bare character key
        fires every time you type it, and two binds on one combo means only one
        of them can ever register."""
        if not combo:
            return ""
        c = combo.lower()
        if c == "alt+f":
            return "Alt+F is the spoken feedback shortcut. Pick a different combo."
        base = c.split("+")[-1]
        if "+" not in c and base not in self._STANDALONE_KEYS:
            return ("Needs Ctrl, Alt or Shift, a plain key would fire "
                    "while you type.")
        others = {
            "main":   [("push-to-talk", self._ptt_hotkey),
                       ("refine", self._refine_hotkey)],
            "ptt":    [("hands-free", self._hotkey),
                       ("refine", self._refine_hotkey)],
            "refine": [("hands-free", self._hotkey),
                       ("push-to-talk", self._ptt_hotkey)],
        }.get(slot, [])
        for name, existing in others:
            if existing and c == (existing or "").lower():
                return f"Already the {name} shortcut. Pick a different combo."
        return ""

    def _describe_bind_status(self, status) -> tuple:
        """(message, colour) for what a save actually achieved."""
        if not isinstance(status, dict):
            return "", C["success"]
        combo = (status.get("combo") or "").upper()
        if not status.get("ok"):
            return (f"{combo} could not be registered, another app is "
                    "probably using it. Pick a different combo."), C["error"]
        if not status.get("os_level"):
            return (f"{combo} is shared with another app, so it may also do "
                    "that app's action. Working, but a free combo is better."
                    ), C["accent"]
        return "", C["success"]

    def _on_hk_keypress(self, event) -> str:
        keysym = event.keysym.lower()
        if keysym == "escape":
            self._stop_hotkey_recording(cancelled=True)
            return "break"
        combo = self._combo_from_event(event)
        if combo is None:
            return "break"
        self._pending_hotkey = combo
        self._hotkey_display_lbl.configure(text=combo.upper())
        self._root.after(300, lambda: self._stop_hotkey_recording(cancelled=False))
        return "break"

    def _on_hk_keyrelease(self, event) -> None:
        pass

    def _stop_hotkey_recording(self, cancelled: bool) -> None:
        self._recording_hotkey = False
        self._root.unbind("<KeyPress>")
        self._root.unbind("<KeyRelease>")
        self._resume_global_hotkeys()
        self._record_btn.configure(text="Change Hotkey",
                                   bg=C["surface_hover"], fg=C["text"],
                                   cursor="hand2")

        conflict = self._combo_conflict(self._pending_hotkey or "", "main")
        if conflict and not cancelled:
            self._pending_hotkey = None
            self._hotkey_display_lbl.configure(text=self._hotkey or "-")
            self._hotkey_record_msg.configure(text=conflict, fg=C["error"])
            self._disarm_save(self._save_btn)
            return

        if cancelled or not self._pending_hotkey:
            self._hotkey_display_lbl.configure(text=self._hotkey or "-")
            self._hotkey_record_msg.configure(
                text=self._hotkey_help_text(), fg=C["subtext"])
            self._disarm_save(self._save_btn)
        else:
            self._hotkey_display_lbl.configure(text=self._pending_hotkey.upper())
            self._hotkey_record_msg.configure(
                text=f"New shortcut: {self._pending_hotkey.upper()} - Click Save to apply.",
                fg=C["success"],
            )
            self._arm_save(self._save_btn, self._save_hotkey)

    def _save_hotkey(self) -> None:
        if not self._pending_hotkey:
            return
        new_hotkey = self._pending_hotkey
        self._hotkey = new_hotkey.upper()
        self._hotkey_display_lbl.configure(text=self._hotkey or "-")
        if hasattr(self, "_home_hotkey_lbl"):
            self._home_hotkey_lbl.configure(text=self._hotkey or "-")
        self._pending_hotkey = None
        self._disarm_save(self._save_btn)
        self._hotkey_record_msg.configure(
            text=f"Shortcut updated to {self._hotkey}.",
            fg=C["success"],
        )

        # Let the confirmation flash, then settle back to the mode-aware help.
        def _restore_help():
            try:
                if not self._recording_hotkey and not self._hotkey_warned:
                    self._hotkey_record_msg.configure(
                        text=self._hotkey_help_text(), fg=C["subtext"])
            except tk.TclError:
                pass
        self._hotkey_warned = False
        if self._root:
            self._root.after(4000, _restore_help)

        threading.Thread(
            target=self._on_hotkey_change,
            args=(new_hotkey,),
            kwargs={"report": lambda st: self._ui_after(
                0, self._report_bind_result, "main", st)},
            daemon=True,
        ).start()

    def _report_bind_result(self, slot: str, status) -> None:
        """Say what the save actually achieved, on the Tk thread.

        A shortcut that saved but never registered used to look identical to one
        that worked — the card said "Shortcut updated" either way and the key
        simply did nothing."""
        msg, colour = self._describe_bind_status(status)
        if not msg:
            return
        label = {"main": getattr(self, "_hotkey_record_msg", None),
                 "ptt": getattr(self, "_ptt_record_msg", None),
                 "refine": getattr(self, "_refine_record_msg", None)}.get(slot)
        if slot == "main":
            self._hotkey_warned = True
        elif slot == "ptt":
            self._ptt_warned = True
        try:
            if label:
                label.configure(text=msg, fg=colour)
        except tk.TclError:
            pass

    # ── Push-to-talk hotkey recorder ──────────────────────────────────────────

    def _toggle_ptt_recording(self) -> None:
        if self._recording_ptt_hotkey:
            self._stop_ptt_recording(cancelled=True)
        else:
            self._start_ptt_recording()

    def _start_ptt_recording(self) -> None:
        if self._recording_hotkey:
            self._stop_hotkey_recording(cancelled=True)
        if self._recording_refine_hotkey:
            self._stop_refine_hotkey_recording(cancelled=True)
        self._recording_ptt_hotkey = True
        self._pending_ptt_hotkey = None
        self._suspend_global_hotkeys()
        self._ptt_record_btn.configure(text="Cancel", bg=C["error"],
                                       fg=C["text"])
        self._ptt_record_msg.configure(
            text="Press your new key or combination… (Escape to cancel)",
            fg=C["accent"],
        )
        self._ptt_display_lbl.configure(text="…", fg=C["accent"])
        self._root.focus_force()
        self._root.bind("<KeyPress>",   self._on_ptt_keypress)
        self._root.bind("<KeyRelease>", self._on_ptt_keyrelease)

    def _on_ptt_keypress(self, event) -> str:
        keysym = event.keysym.lower()
        if keysym == "escape":
            self._stop_ptt_recording(cancelled=True)
            return "break"
        combo = self._combo_from_event(event)
        if combo is None:
            return "break"
        self._pending_ptt_hotkey = combo
        self._ptt_display_lbl.configure(text=combo.upper())
        self._root.after(300, lambda: self._stop_ptt_recording(cancelled=False))
        return "break"

    def _on_ptt_keyrelease(self, event) -> None:
        pass

    def _stop_ptt_recording(self, cancelled: bool) -> None:
        self._recording_ptt_hotkey = False
        self._root.unbind("<KeyPress>")
        self._root.unbind("<KeyRelease>")
        self._resume_global_hotkeys()
        self._ptt_record_btn.configure(
            text="Change Hotkey" if self._ptt_hotkey else "Set Hotkey",
            bg=C["surface_hover"], fg=C["text"], cursor="hand2")

        conflict = self._combo_conflict(self._pending_ptt_hotkey or "", "ptt")
        if conflict and not cancelled:
            self._pending_ptt_hotkey = None
            self._ptt_display_lbl.configure(
                text=self._ptt_hotkey or "Not set",
                fg=C["accent"] if self._ptt_hotkey else C["subtext"])
            self._ptt_record_msg.configure(text=conflict, fg=C["error"])
            self._disarm_save(self._ptt_save_btn)
            return

        if cancelled or not self._pending_ptt_hotkey:
            self._ptt_display_lbl.configure(
                text=self._ptt_hotkey or "Not set",
                fg=C["accent"] if self._ptt_hotkey else C["subtext"])
            self._ptt_record_msg.configure(
                text=self._ptt_help_text(), fg=C["subtext"])
            self._disarm_save(self._ptt_save_btn)
        else:
            self._ptt_display_lbl.configure(
                text=self._pending_ptt_hotkey.upper(), fg=C["accent"])
            self._ptt_record_msg.configure(
                text=f"New shortcut: {self._pending_ptt_hotkey.upper()} - Click Save to apply.",
                fg=C["success"],
            )
            self._arm_save(self._ptt_save_btn, self._save_ptt_hotkey)

    def _save_ptt_hotkey(self) -> None:
        if not self._pending_ptt_hotkey:
            return
        new_hotkey = self._pending_ptt_hotkey
        self._ptt_hotkey = new_hotkey.upper()
        self._pending_ptt_hotkey = None
        self._ptt_display_lbl.configure(text=self._ptt_hotkey, fg=C["accent"])
        self._ptt_record_btn.configure(text="Change Hotkey")
        self._disarm_save(self._ptt_save_btn)
        self._ptt_record_msg.configure(
            text=f"Shortcut updated to {self._ptt_hotkey}.", fg=C["success"])

        def _restore_help():
            try:
                if not self._recording_ptt_hotkey and not self._ptt_warned:
                    self._ptt_record_msg.configure(
                        text=self._ptt_help_text(), fg=C["subtext"])
            except tk.TclError:
                pass
        self._ptt_warned = False
        if self._root:
            self._root.after(4000, _restore_help)

        self._update_home_ptt_row()
        report = lambda st: self._ui_after(0, self._report_bind_result, "ptt", st)
        if self._on_ptt_hotkey_change:
            threading.Thread(
                target=self._on_ptt_hotkey_change,
                args=(new_hotkey.lower(),), kwargs={"report": report},
                daemon=True,
            ).start()
        elif self._on_settings_change:
            threading.Thread(
                target=self._on_settings_change,
                args=("ptt_hotkey", new_hotkey.lower()), daemon=True,
            ).start()

    # ── Refine hotkey recorder ────────────────────────────────────────────────

    def _toggle_refine_hotkey_recording(self) -> None:
        if self._recording_refine_hotkey:
            self._stop_refine_hotkey_recording(cancelled=True)
        else:
            self._start_refine_hotkey_recording()

    def _start_refine_hotkey_recording(self) -> None:
        if self._recording_hotkey:
            self._stop_hotkey_recording(cancelled=True)
        if self._recording_ptt_hotkey:
            self._stop_ptt_recording(cancelled=True)
        self._recording_refine_hotkey = True
        self._pending_refine_hotkey = None
        self._suspend_global_hotkeys()
        self._refine_record_btn.configure(text="Cancel", bg=C["error"],
                                          fg=C["text"])
        self._refine_record_msg.configure(
            text="Press your new key or combination… (Escape to cancel)",
            fg=C["accent"],
        )
        self._refine_hotkey_display_lbl.configure(text="…")
        self._root.focus_force()
        self._root.bind("<KeyPress>",   self._on_refine_hk_keypress)
        self._root.bind("<KeyRelease>", self._on_refine_hk_keyrelease)

    def _on_refine_hk_keypress(self, event) -> str:
        keysym = event.keysym.lower()
        if keysym == "escape":
            self._stop_refine_hotkey_recording(cancelled=True)
            return "break"
        combo = self._combo_from_event(event)
        if combo is None:
            return "break"
        self._pending_refine_hotkey = combo
        self._refine_hotkey_display_lbl.configure(text=combo.upper())
        self._root.after(300, lambda: self._stop_refine_hotkey_recording(cancelled=False))
        return "break"

    def _on_refine_hk_keyrelease(self, event) -> None:
        pass

    def _stop_refine_hotkey_recording(self, cancelled: bool) -> None:
        self._recording_refine_hotkey = False
        self._root.unbind("<KeyPress>")
        self._root.unbind("<KeyRelease>")
        self._resume_global_hotkeys()
        self._refine_record_btn.configure(
            text="Change Hotkey", bg=C["surface_hover"], fg=C["text"],
            cursor="hand2")

        conflict = self._combo_conflict(self._pending_refine_hotkey or "", "refine")
        if conflict and not cancelled:
            self._pending_refine_hotkey = None
            self._refine_hotkey_display_lbl.configure(text=self._refine_hotkey or "-")
            self._refine_record_msg.configure(text=conflict, fg=C["error"])
            self._disarm_save(self._refine_save_btn)
            return

        if cancelled or not self._pending_refine_hotkey:
            self._refine_hotkey_display_lbl.configure(text=self._refine_hotkey or "-")
            self._refine_record_msg.configure(
                text="Select text, then press it. AI improves the wording.",
                fg=C["subtext"],
            )
            self._disarm_save(self._refine_save_btn)
        else:
            self._refine_hotkey_display_lbl.configure(text=self._pending_refine_hotkey.upper())
            self._refine_record_msg.configure(
                text=f"New shortcut: {self._pending_refine_hotkey.upper()} - Click Save to apply.",
                fg=C["success"],
            )
            self._arm_save(self._refine_save_btn, self._save_refine_hotkey)

    def _save_refine_hotkey(self) -> None:
        if not self._pending_refine_hotkey:
            return
        new_hotkey = self._pending_refine_hotkey
        self._refine_hotkey = new_hotkey.upper()
        self._refine_hotkey_display_lbl.configure(text=self._refine_hotkey or "-")
        self._home_refine_hotkey_lbl.configure(text=self._refine_hotkey or "-")
        self._pending_refine_hotkey = None
        self._disarm_save(self._refine_save_btn)
        self._refine_record_msg.configure(
            text=f"Shortcut updated to {self._refine_hotkey}.",
            fg=C["success"],
        )
        if self._on_refine_hotkey_change:
            threading.Thread(
                target=self._on_refine_hotkey_change,
                args=(new_hotkey,),
                kwargs={"report": lambda st: self._ui_after(
                    0, self._report_bind_result, "refine", st)},
                daemon=True,
            ).start()

    @staticmethod
    def _norm_keysym(keysym: str) -> str:
        _MAP = {
            "return": "enter", "prior": "pageup", "next": "pagedown",
            "caps_lock": "caps lock", "escape": "esc",
        }
        return _MAP.get(keysym.lower(), keysym.lower())

    # ── History tab ───────────────────────────────────────────────────────────

    def _build_history_tab(self, parent: tk.Frame) -> None:
        top = tk.Frame(parent, bg=C["bg"])
        top.pack(fill="x", padx=20, pady=(0, 8))

        tk.Label(top, text="Recent transcriptions",
                 fg=C["subtext"], bg=C["bg"],
                 font=("Segoe UI", 9)).pack(side="left")

        self._ghost_btn(
            top, "↻ Refresh", lambda: self._load_history(force=True)
        ).pack(side="right")
        self._ghost_btn(top, "✕ Clear",   self._confirm_clear_history).pack(side="right", padx=(0, 8))

        # Search bar — rounded (matches the history card), filters the fetched
        # history client-side as you type. Shared control: Custom Vocabulary and
        # Snippets use the same one.
        self._hist_query = ""

        def _on_hist_query(query: str) -> None:
            self._hist_query = query
            self._apply_history_search()

        # The one top bar is the transcriptions search on this page — no second
        # bar. It filters via this same callback in place.
        self._hist_search = None
        self._register_page_search("history", "Search transcriptions…",
                                   _on_hist_query)

        # Middle row: the rounded card sits on the left and an external
        # scrollbar sits on the far right, OUTSIDE the card border (matching the
        # Settings/Hotkey tabs, where the scrollbar is on the window background).
        # padx=(20, 0): left aligns with the search bar; the scrollbar attaches
        # flush to the window's right edge like the Hotkey/Settings tabs.
        mid = tk.Frame(parent, bg=C["bg"])
        mid.pack(fill="both", expand=True, padx=(20, 0), pady=(0, 8))

        # Rounded card background canvas — packed after the scrollbar (below) so
        # the scrollbar reserves the right edge first, then the card fills the rest.
        card_cv = tk.Canvas(mid, bg=C["bg"], highlightthickness=0, bd=0)

        def _redraw_card(_e=None):
            cw, ch = card_cv.winfo_width(), card_cv.winfo_height()
            if cw < 2 or ch < 2:
                return
            card_cv.delete("bg")
            _rr(card_cv, 0, 0, cw-1, ch-1, 10,
                fill=C["surface"], outline=C["border"], tags="bg")
            card_cv.tag_lower("bg")

        # Frame embedded in card canvas to hold the scrollable list
        card_inner = tk.Frame(card_cv, bg=C["surface"])
        card_win = card_cv.create_window(1, 1, window=card_inner, anchor="nw")

        def _sync_card(_e=None):
            cw, ch = card_cv.winfo_width(), card_cv.winfo_height()
            if cw > 2 and ch > 2:
                card_cv.itemconfigure(card_win, width=cw - 2, height=ch - 2)
            _redraw_card()

        card_cv.bind("<Configure>", _sync_card)

        # Scrollable list canvas — fills the whole card (no scrollbar inside now)
        self._hist_cv = tk.Canvas(card_inner, bg=C["surface"],
                                  highlightthickness=0, bd=0,
                                  yscrollincrement=1)
        self._hist_cv.pack(fill="both", expand=True)

        # External scrollbar on the window background, to the RIGHT of the card.
        # Packed (side=right) before the card is packed (side=left, expand) so it
        # claims the right edge; the card then fills the remaining width.
        self._hist_sb = ModernScrollbar(
            mid, command=lambda *a: self._scrollbar_command(self._hist_cv, *a))
        self._hist_cv.configure(yscrollcommand=self._hist_sb.set)
        self._hist_sb.pack(side="right", fill="y")
        # Right pad 8 so the card's right edge lines up with the search bar (W-20),
        # while the 12px scrollbar sits flush at the window edge just beyond it.
        card_cv.pack(side="left", fill="both", expand=True, padx=(0, 8))

        # History rows are native Canvas items, not a thousand embedded HWND
        # widgets.  One surface eliminates child-window ghosting and keeps fast
        # scroll repaint cost essentially constant as history grows.
        self._hist_layout = []
        self._hist_row_starts = []
        self._hist_drawn_rows = {}
        self._hist_icon_refs = []
        self._hist_hover_index = None
        self._hist_expanded_key = None
        self._hist_confirm_key = None
        self._hist_cv.bind("<Configure>", self._on_history_canvas_configure)
        self._hist_cv.bind("<Motion>", self._on_history_motion)
        self._hist_cv.bind("<Leave>", lambda _e: self._set_history_hover(None))
        self._hist_cv.bind("<Button-1>", self._on_history_click)


    @staticmethod
    def _repaint(widget) -> None:
        """Windows: a tk.Canvas scrolls by blitting its pixels, but embedded row
        Frames are real child windows — fast wheel scrolling leaves torn "ghost"
        copies of rows in the uncovered regions (the expose pass never repaints
        them). Force a clean repaint of the canvas and every child after each
        scroll step. RDW_INVALIDATE|RDW_ALLCHILDREN|RDW_UPDATENOW (0x181)
        WITHOUT erase: repaint-over, so no background flash, and the heal is
        SYNCHRONOUS — the ghost never reaches the screen. UPDATENOW is safe
        only because nothing is WS_EX_COMPOSITED (under that style it
        live-locks the UI thread — verified); keep it that way."""
        try:
            ctypes.windll.user32.RedrawWindow(widget.winfo_id(), None, None, 0x181)
        except Exception:
            pass

    def _route_mousewheel(self, event):
        """Route each Windows wheel event once to the active scroll surface."""
        cv = None
        tab = self._current_tab
        fb = getattr(self, "_fb", None)
        if fb and fb.get("pane"):
            return self._wheel_scroll(fb["pane"], event)
        if tab == "history":
            cv = getattr(self, "_hist_cv", None)
        elif tab == "settings":
            cv = getattr(self, "_settings_cv", None)
        elif tab == "hotkey":
            cv = getattr(self, "_hk_cv", None)
        elif tab == "learning":
            cv = getattr(self, "_learning_cv", None)
        elif tab in ("vocabulary", "snippets", "phrases"):
            # Each library / phrases sub-page owns its OWN ScrollPane, stored in
            # its lib-state under "pane" (not a self._<tab>_cv attribute like the
            # tabs above). Without this branch the wheel had no surface to drive
            # on those pages, so they could not be scrolled at all — the reported
            # dead scroll wheel on Phrases / Custom Vocabulary / Snippets.
            cv = self._lib_state(tab).get("pane")
        if cv is not None:
            return self._wheel_scroll(cv, event)
        return None

    @staticmethod
    def _scroll_metrics(cv):
        """Return (content_height, max_top, current_top) in canvas pixels.

        Height comes from the configured scrollregion, not bbox("all"). bbox
        walks every item on the canvas, so on a long history it got slower the
        more rows existed — and it ran on every wheel event AND every animation
        frame. The scrollregion is already maintained by whoever fills the
        canvas and reading it is O(1) regardless of row count.
        """
        try:
            region = str(cv.cget("scrollregion")).split()
            content_h = max(float(region[3]) - float(region[1]), 1.0)
        except (tk.TclError, AttributeError, IndexError, ValueError):
            bbox = cv.bbox("all")
            if not bbox:
                return 1.0, 0.0, 0.0
            content_h = max(float(bbox[3] - bbox[1]), 1.0)
        viewport_h = max(float(cv.winfo_height()), 1.0)
        max_top = max(content_h - viewport_h, 0.0)
        try:
            current = float(cv.yview()[0]) * content_h
        except (tk.TclError, IndexError, TypeError):
            current = 0.0
        return content_h, max_top, max(0.0, min(max_top, current))

    # Scroll feel. The target is where the wheel says you are; the animation
    # only smooths the last hop to it, it never adds momentum — stop turning
    # the wheel and motion stops inside ~50ms rather than coasting.
    _SCROLL_PX_PER_DELTA = 0.75    # one notch (delta=120) = 90px ≈ 1.7 rows
    _SCROLL_EASE = 0.5             # fraction of the remaining gap per frame
    _SCROLL_MAX_STEP = 120.0       # px/frame ceiling for a fast wheel spin
    _SCROLL_SNAP = 1.0             # within 1px, land on the target and stop

    def _wheel_scroll(self, cv, event):
        """Accumulate precise wheel deltas and animate one pixel target.

        A standard Windows notch (delta=120) travels 90px over ~4 frames.
        Precision touchpad deltas are retained instead of truncated.
        """
        try:
            delta = float(event.delta)
            content_h, max_top, actual = self._scroll_metrics(cv)
        except (tk.TclError, TypeError, ValueError):
            return "break"
        if max_top <= 0.0 or delta == 0.0:
            return "break"

        state = self._scroll_states.setdefault(
            cv, {"current": actual, "target": actual, "job": None})
        if state["job"] is None or abs(state["current"] - actual) > 2.0:
            state["current"] = actual
            state["target"] = actual
        state["target"] = max(
            0.0, min(max_top, state["target"] - delta * self._SCROLL_PX_PER_DELTA))

        if cv is getattr(self, "_hist_cv", None):
            self._set_history_hover(None)
        if state["job"] is None:
            state["job"] = cv.after(0, self._animate_scroll, cv)
        return "break"

    def _animate_scroll(self, cv) -> None:
        state = self._scroll_states.get(cv)
        if not state:
            return
        state["job"] = None
        try:
            content_h, max_top, _actual = self._scroll_metrics(cv)
        except tk.TclError:
            self._scroll_states.pop(cv, None)
            return
        state["target"] = max(0.0, min(max_top, state["target"]))
        state["current"] = max(0.0, min(max_top, state["current"]))
        diff = state["target"] - state["current"]
        if abs(diff) <= self._SCROLL_SNAP:
            state["current"] = state["target"]
        else:
            cap = self._SCROLL_MAX_STEP
            step = max(-cap, min(cap, diff * self._SCROLL_EASE))
            # Collapse the tail instead of creeping the last few px — a slow
            # crawl after the wheel stops is what reads as lag.
            if abs(step) < 2.0:
                step = 2.0 if diff > 0 else -2.0
            state["current"] += step
        # Busy, not None: a wheel event the step's paint pass dispatches
        # must not schedule a second animation alongside this one.
        state["job"] = "step"
        started = time.perf_counter()
        try:
            self._scroll_step(
                cv, lambda: cv.yview_moveto(state["current"] / content_h))
        except tk.TclError:
            self._scroll_states.pop(cv, None)
            return
        finally:
            # Whatever the step raised, the wheel must keep working.
            if state.get("job") == "step":
                state["job"] = None
        if self._scroll_states.get(cv) is not state:
            return      # a scrollbar drag during the paint pass took over

        if abs(state["target"] - state["current"]) > self._SCROLL_SNAP:
            # Frames start 12ms apart: a step that painted for a while
            # (_scroll_step paints before it returns) waits only the rest.
            spent = int((time.perf_counter() - started) * 1000)
            state["job"] = cv.after(max(1, 12 - spent), self._animate_scroll, cv)
        elif cv is getattr(self, "_hist_cv", None):
            cv.after(16, self._refresh_history_hover)

    def _scroll_step(self, cv, move) -> None:
        """Run one scroll step (`move`) so the screen only ever shows whole
        frames.

        A ScrollPane moves a frame of real child windows. Windows copies the
        frame's pixels to the new place and asks for the uncovered strip to
        be drawn, but Tk draws it later, from its event loop: the next step's
        copy then carried half-drawn cards along and the screen showed rows
        stamped twice and cards torn in half (tools/scroll_check.py,
        2026-11-02: 58 of 60 frames of a wheel flick on Settings). So the
        step runs behind the page-change cover: move, paint everything right
        now (_paint_now), then put the finished frame on the cover in one
        UpdateLayeredWindow. The cover goes back to the page-change watch
        shortly after the last step, which drops it once the window stops
        changing.

        History is one canvas (no child windows) and scrolls as before.
        Other canvases that embed widgets keep their blit heal."""
        if not isinstance(cv, ScrollPane):
            move()
            if isinstance(cv, tk.Canvas) and cv is not getattr(self, "_hist_cv", None):
                self._repaint(cv)
            return
        if getattr(self, "_in_atomic", False):
            move()              # inside a covered or frozen change: it presents
            return
        scroll = getattr(self, "_scroll_cover", None)
        if scroll is None:
            held = getattr(self, "_held_cover", None)
            if held is not None and not held["done"]:
                if not held.get("scroll"):
                    # A page change is still drawing under its cover (some
                    # cards draw from timers): its watch shows the page once
                    # it has settled, scrolled.
                    move()
                    self._paint_now()
                    return
                held["done"] = True     # our own last scroll: carry on with it
                cover = held["cover"]
            else:
                cover = self._cover_window()
            if cover is None:   # hidden, minimised or no cover: just move
                move()
                self._paint_now()
                return
            scroll = self._scroll_cover = {"cover": cover, "end_job": None}
        # The hand-over is armed before anything can raise, so a failing step
        # still gives the cover to the watch, which never leaves it up.
        self._cancel_after(scroll["end_job"])
        try:
            scroll["end_job"] = self._root.after(
                _SCROLL_COVER_END_MS, self._end_scroll_cover)
        except tk.TclError:
            self._end_scroll_cover()
            move()
            return
        move()
        # Moved image-bearing children can retain clipped pixels (the startup
        # slider thumb was captured as a stripe). Invalidate this pane before
        # draining Expose events, so the cover only receives complete children.
        try:
            if not ctypes.windll.user32.RedrawWindow(
                    ctypes.c_void_p(cv.winfo_id()), None, None, 0x181):
                raise OSError("Windows could not invalidate the scroll pane")
        except Exception as exc:
            print(f"[AppWindow] Scroll invalidation failed: {exc}")
            self._end_scroll_cover()
            return
        painted = self._paint_now()
        if self._scroll_cover is not scroll:
            return              # the paint pass ran a page change: it owns the cover
        if not painted:
            # A half-painted window must never reach the cover.
            print("[AppWindow] Scroll paint failed; handing the cover over")
            self._end_scroll_cover()
            return
        if not scroll["cover"].refresh(self._top_hwnd(), self._scroll_region(cv)):
            print("[AppWindow] Scroll cover refresh failed; handing it over")
            self._end_scroll_cover()

    def _scroll_region(self, cv):
        """The pane and its scrollbar (the pane's parent frame) in the
        window's client pixels: all a scroll step changes."""
        try:
            box = cv.master
            return (box.winfo_rootx() - self._root.winfo_rootx(),
                    box.winfo_rooty() - self._root.winfo_rooty(),
                    box.winfo_width(), box.winfo_height())
        except tk.TclError as exc:
            print(f"[AppWindow] Scroll region unknown, copying the window: {exc}")
            return None

    def _end_scroll_cover(self) -> None:
        scroll, self._scroll_cover = getattr(self, "_scroll_cover", None), None
        if scroll is None:
            return
        self._cancel_after(scroll["end_job"])
        self._drop_cover_when_drawn(scroll["cover"], max_ms=_PAGE_COVER_MAX_MS,
                                    poll_ms=_PAGE_COVER_POLL_MS)
        held = getattr(self, "_held_cover", None)
        if held is not None and held["cover"] is scroll["cover"]:
            held["scroll"] = True   # the next wheel turn takes it straight back

    def _paint_now(self) -> bool:
        """Finish every pending layout and paint of the window before
        returning; False if Tk failed part way (logged). Tk turns WM_PAINT into a queued Expose event and draws on
        a later pass of its event loop; this asks Windows for the paint
        messages now (RDW_UPDATENOW|RDW_ALLCHILDREN, no new invalidation),
        runs the Expose events they queued, then the idle redraws, until
        nothing is left. Window events only (no timers), with a bound."""
        import _tkinter
        flags = _tkinter.WINDOW_EVENTS | _tkinter.DONT_WAIT
        hwnd = self._top_hwnd()
        for _ in range(4):
            try:
                self._root.update_idletasks()
                if hwnd:
                    ctypes.windll.user32.RedrawWindow(hwnd, None, None, 0x180)
                ran = 0
                while ran < 500 and self._root.tk.dooneevent(flags):
                    ran += 1
                self._root.update_idletasks()
            except tk.TclError as exc:
                print(f"[AppWindow] Paint pass failed: {exc}")
                return False
            if not ran:
                return True
        return True

    def _cancel_smooth_scroll(self, cv) -> None:
        state = self._scroll_states.get(cv)
        if state and state.get("job") is not None:
            try:
                cv.after_cancel(state["job"])
            except tk.TclError:
                pass
        self._scroll_states.pop(cv, None)

    def _scrollbar_command(self, cv, *args) -> None:
        """Thumb/track motion remains direct and one-to-one with the pointer."""
        self._cancel_smooth_scroll(cv)
        try:
            self._scroll_step(cv, lambda: cv.yview(*args))
        except tk.TclError:
            return

    def _queue_scrollregion_sync(self, cv) -> None:
        """Recompute a scroll canvas's scrollregion once geometry has settled.
        A bbox taken mid-layout (e.g. the moment the update banner packs in)
        under-reports the content height, leaving the page bottom cut off and
        unreachable — after_idle re-measures when the layout is final."""
        old_job = self._scrollregion_jobs.get(cv)
        if old_job is not None:
            try:
                cv.after_cancel(old_job)
            except tk.TclError:
                pass

        def _sync():
            self._scrollregion_jobs.pop(cv, None)
            try:
                cv.configure(scrollregion=cv.bbox("all"))
            except tk.TclError:
                pass  # canvas destroyed mid-shutdown
        try:
            self._scrollregion_jobs[cv] = cv.after_idle(_sync)
        except tk.TclError:
            pass

    @staticmethod
    def _history_item_key(item: dict) -> str:
        return str(item.get("id") or "|".join((
            item.get("created_at") or "",
            item.get("transcribed_text") or "",
            item.get("refined_text") or "",
        )))

    def _apply_history_search(self) -> None:
        if getattr(self, "_current_tab", "") == "history":
            self._render_history()
        else:
            self._history_pending_render = True

    @staticmethod
    def _history_items_fingerprint(items: list) -> tuple:
        return tuple((
            item.get("id"), item.get("created_at"),
            item.get("transcribed_text"), item.get("refined_text"),
            item.get("app_name"), item.get("app_exe"),
        ) for item in items)

    def _prime_history(self) -> None:
        """Draw local/in-memory rows after first paint, then refresh remotely."""
        if not self._root or not hasattr(self, "_hist_cv"):
            return
        try:
            cached = (self._db.get_cached_history(limit=200)
                      if self._db and hasattr(self._db, "get_cached_history")
                      else [])
        except Exception:
            cached = []
        if cached:
            self._populate_history(cached, render=True)
        self._load_history(force=True)

    def _on_history_cache_changed(self, cached=None) -> None:
        """A new local dictation is available; show it without waiting for sync."""
        if not self._db or not hasattr(self._db, "get_cached_history"):
            self._history_dirty = True
            return
        if cached is None:
            try:
                cached = self._db.get_cached_history(limit=200)
            except Exception:
                self._history_dirty = True
                return
        self._history_dirty = True
        self._populate_history(
            cached, render=(getattr(self, "_current_tab", "") == "history"))

    def _load_history(self, force: bool = False) -> None:
        if self._history_loading or not self._db:
            return
        now = time.monotonic()
        if (not force and not self._history_dirty
                and now - self._history_last_fetch_started < 2.0):
            return
        self._history_loading = True
        self._history_last_fetch_started = now
        if not self._hist_all:
            self._hist_set_placeholder("Loading…")

        def _fetch():
            error = None
            try:
                items = self._db.fetch_history(limit=200)
            except Exception as exc:
                print(f"[AppWindow] History fetch failed: {exc}")
                items, error = [], exc
            self._ui_after(0, self._finish_history_fetch, items, error)

        threading.Thread(
            target=_fetch, daemon=True, name="history-fetch").start()

    def _finish_history_fetch(self, items: list, error=None) -> None:
        self._history_loading = False
        if error is not None:
            if not self._hist_all:
                self._hist_set_placeholder("History unavailable offline.")
            return
        self._history_dirty = False
        self._populate_history(items)

    def _hist_set_placeholder(self, msg: str) -> None:
        cv = self._hist_cv
        self._stop_history_playback(redraw=False)
        self._player_refs = None
        cv.delete("all")
        cv.create_text(14, 16, text=msg, fill=C["subtext"],
                       font=("Segoe UI", 10, "italic"), anchor="nw")
        cv.configure(scrollregion=(0, 0, max(cv.winfo_width(), 1), 52))
        self._hist_layout = []
        self._hist_row_starts = []
        self._hist_drawn_rows = {}
        self._hist_icon_refs = []
        # Stale hover state against an empty canvas would point at a row that
        # no longer exists.
        self._hist_hover_index = None
        self._hist_bin_hot = False
        self._hist_copy_hot = False
        try:
            cv.configure(cursor="")
        except tk.TclError:
            pass

    def _populate_history(self, items: list, render=None) -> None:
        items = items or []
        fingerprint = self._history_items_fingerprint(items)
        changed = fingerprint != self._history_fingerprint
        self._hist_all = items
        self._history_fingerprint = fingerprint
        if not changed and self._history_rendered_once:
            return
        if render is None:
            render = (getattr(self, "_current_tab", "") == "history")
        if render or not self._history_rendered_once:
            self._render_history()
        else:
            self._history_pending_render = True

    @staticmethod
    def _hist_date_label(dt_local) -> str:
        today = datetime.now().date()
        d = dt_local.date()
        if d == today:
            return "Today"
        if (today - d).days == 1:
            return "Yesterday"
        label = f"{d.day} {dt_local.strftime('%B')}"
        if d.year != today.year:
            label += f" {d.year}"
        return label

    def _render_history(self) -> None:
        self._hist_clear_confirm = False
        self._hist_flag_hot = False
        self._hide_flag_tip()
        cv = self._hist_cv
        width = cv.winfo_width()
        if width <= 10:
            self._history_pending_render = True
            return
        old_query = getattr(self, "_hist_render_query", None)
        old_top = self._scroll_metrics(cv)[2]
        items = getattr(self, "_hist_all", [])
        q = getattr(self, "_hist_query", "")
        if q:
            items = [it for it in items
                     if q in ((it.get("refined_text") or it.get("transcribed_text")
                               or "").lower())
                     or q in (it.get("app_name") or "").lower()]
        self._usearch_filter_hits = len(items)
        if not items:
            self._hist_set_placeholder(
                "No matches." if q else "No transcriptions yet.")
            self._hist_render_query = q
            self._history_rendered_once = True
            return
        # A collapsed/vanished row can't keep sounding; a still-expanded row's
        # player is redrawn below and the progress ticker carries on over it.
        if self._play_key is not None and self._play_key not in (
                self._hist_expanded_key, self._hist_confirm_key):
            self._stop_history_playback(redraw=False)
        self._player_refs = None
        cv.delete("all")
        self._hist_layout = []
        self._hist_row_starts = []      # y0 per row, sorted — see _history_index_at_y
        self._hist_drawn_rows = {}
        self._hist_icon_refs = []
        self._hist_hover_index = None
        last_group = None
        y = 0
        for item in items:
            raw_ts = item.get("created_at") or ""
            try:
                dt = datetime.fromisoformat(
                    raw_ts.replace("Z", "+00:00")).astimezone()
                group = self._hist_date_label(dt)
            except Exception:
                dt, group = None, "Earlier"
            if group != last_group:
                y += 11 if last_group is None else 13
                cv.create_text(14, y, text=group.upper(), fill=C["subtext"],
                               font=("Segoe UI", 8, "bold"), anchor="nw")
                y += 22
                last_group = group
            elif y > 0:
                cv.create_line(10, y, width - 10, y, fill=C["divider"])

            key = self._history_item_key(item)
            expanded = key in (self._hist_expanded_key, self._hist_confirm_key)
            text = item.get("refined_text") or item.get("transcribed_text") or ""
            # Expanded rows drop the preview line, so the full text starts just
            # under the app name instead of below a 52px header. While the
            # Cancel/Delete pair is up it needs to clear the button (which ends
            # at y0+36), so the text starts lower.
            detail_y = 46 if key == self._hist_confirm_key else 34
            text_h = extras_h = 0
            if expanded:
                text_h = self._history_detail_height(text, max(width - 72, 80))
                extras_h = self._history_extras_height(item)
            row_h = (detail_y + text_h + extras_h) if expanded else 52
            index = len(self._hist_layout)
            entry = {"index": index, "item": item, "key": key, "dt": dt,
                     "y0": y, "y1": y + row_h, "detail_y": detail_y,
                     "text_h": text_h}
            self._hist_layout.append(entry)
            self._hist_row_starts.append(y)
            self._draw_history_canvas_row(entry, width)
            y += row_h

        total_h = max(y + 8, cv.winfo_height())
        cv.configure(scrollregion=(0, 0, width, total_h))
        if old_query == q and old_top > 0:
            cv.yview_moveto(min(old_top / max(total_h, 1), 1.0))
        else:
            cv.yview_moveto(0.0)
        self._hist_render_query = q
        self._history_rendered_once = True
        self._history_pending_render = False
        # Expand/collapse/delete re-render under a stationary pointer; restore
        # the hover highlight immediately instead of waiting for mouse motion.
        cv.after(16, self._refresh_history_hover)

    def _history_detail_height(self, text: str, width: int) -> int:
        font = getattr(self, "_hist_body_font", None)
        if font is None:
            font = self._hist_body_font = tkfont.Font(family="Segoe UI", size=9)
        # Ask the same Canvas renderer used for the real detail text. This also
        # handles long URLs/tokens that Tk wraps between characters rather than
        # at spaces, which a word-count approximation under-sized badly.
        probe = self._hist_cv.create_text(
            -10000, -10000, text=text or " ", font=font, anchor="nw",
            width=max(width, 1))
        try:
            bbox = self._hist_cv.bbox(probe)
            rendered_h = (bbox[3] - bbox[1]) if bbox else font.metrics("linespace")
        finally:
            self._hist_cv.delete(probe)
        return max(38, rendered_h + 16)

    def _history_elide(self, text: str, width: int, *, size: int) -> tuple[str, object]:
        """Return one measured line that cannot overlap the metadata below it."""
        attr = f"_hist_elide_font_{size}"
        font = getattr(self, attr, None)
        if font is None:
            font = tkfont.Font(family="Segoe UI", size=size)
            setattr(self, attr, font)
        value = " ".join((text or "").split())
        cache = getattr(self, "_hist_elide_cache", None)
        if cache is None:
            cache = self._hist_elide_cache = {}
        cache_key = (value, int(width), size)
        if cache_key in cache:
            return cache[cache_key], font
        full_width = font.measure(value)
        if full_width <= width:
            if len(cache) >= 1000:
                cache.clear()
            cache[cache_key] = value
            return value, font
        suffix = "…"
        suffix_attr = f"_hist_elide_suffix_width_{size}"
        suffix_width = getattr(self, suffix_attr, None)
        if suffix_width is None:
            suffix_width = font.measure(suffix)
            setattr(self, suffix_attr, suffix_width)
        available = max(width - suffix_width, 0)
        # Start from the full-string average width, then shrink only if the
        # prefix happens to contain wider glyphs. This needs one or two Tcl font
        # calls instead of a binary-search call for every history row.
        count = max(0, min(len(value), int(len(value) * available / full_width)))
        while count > 0:
            prefix = value[:count].rstrip()
            measured = font.measure(prefix)
            if measured <= available:
                result = prefix + suffix
                if len(cache) >= 1000:
                    cache.clear()
                cache[cache_key] = result
                return result, font
            scaled = int(count * available / max(measured, 1))
            count = min(count - 1, scaled)
        cache[cache_key] = suffix
        return suffix, font

    def _history_icon(self, item: dict, bg: str):
        app_name = item.get("app_name") or ""
        app_exe = item.get("app_exe") or ""
        if app_exe and not is_local_exe_path(app_exe):
            app_exe = ""   # a network path is never read for an icon
        return (get_site_icon(app_name, app_exe, bg)
                or get_brand_icon(app_name, bg)
                or get_app_icon(app_exe, bg)
                or get_monogram_icon(app_name, bg)
                or get_fallback_icon(bg))

    def _draw_history_canvas_row(self, entry: dict, width: int) -> None:
        cv = self._hist_cv
        item, y0, y1 = entry["item"], entry["y0"], entry["y1"]
        text = item.get("refined_text") or item.get("transcribed_text") or ""
        app_name = item.get("app_name") or "Unknown app"
        time_str = entry["dt"].strftime("%H:%M") if entry["dt"] else ""
        confirming = (entry["key"] == self._hist_confirm_key)
        expanded = entry["key"] in (self._hist_expanded_key,
                                    self._hist_confirm_key)
        base_bg = self._SEL_BG if expanded else C["surface"]
        bg_id = cv.create_rectangle(0, y0, width, y1, fill=base_bg,
                                    outline="")

        icon_n = self._history_icon(item, base_bg)
        icon_id = cv.create_image(11, y0 + 8, image=icon_n, anchor="nw")
        self._hist_icon_refs.append(icon_n)

        # While the Cancel/Delete pair is showing it eats into the header, so the
        # header text has to stop well short of it or it renders underneath.
        # (164, not the bin's old 154: the hover-only flag sits left of the bin
        # and the preview must stop short of it.)
        text_width = max((width - 227) if confirming else (width - 164), 80)

        if expanded:
            # One block of text per state: the full text is drawn below, so the
            # truncated preview is dropped and the app name takes the top slot.
            app_label, app_font = self._history_elide(
                app_name, text_width, size=8)
            cv.create_text(57, y0 + 12, text=app_label, fill=C["subtext"],
                           font=app_font, anchor="nw")
        else:
            preview, preview_font = self._history_elide(
                text, text_width, size=9)
            app_label, app_font = self._history_elide(
                app_name, text_width, size=8)
            cv.create_text(57, y0 + 8, text=preview, fill=C["text"],
                           font=preview_font, anchor="nw")
            cv.create_text(57, y0 + 28, text=app_label, fill=C["subtext"],
                           font=app_font, anchor="nw")

        time_id = None
        confirm_items = []
        if confirming:
            confirm_items.append(cv.create_text(
                width - 139, y0 + 18, text="Cancel", fill=C["subtext"],
                font=("Segoe UI", 9), anchor="center"))
            confirm_items.append(_rr(
                cv, width - 109, y0 + 8, width - 48, y0 + 36, 7,
                fill=C["error"], outline=""))
            confirm_items.append(cv.create_text(
                width - 78, y0 + 22, text="Delete", fill=C["bg"],
                font=("Segoe UI", 9, "bold"), anchor="center"))
        else:
            time_id = cv.create_text(width - 51, y0 + 20, text=time_str,
                                     fill=C["subtext"], font=("Segoe UI", 8),
                                     anchor="center")

        # Copy glyph is always stable in the far-right action slot.
        copy_items = [
            cv.create_rectangle(width - 22, y0 + 13, width - 12, y0 + 23,
                                outline=C["subtext"], width=1),
            cv.create_rectangle(width - 26, y0 + 17, width - 16, y0 + 27,
                                fill=base_bg, outline=C["subtext"], width=1),
        ]

        # Line-art trash can (never an emoji glyph — those render inconsistently
        # and clip). It occupies the TIMESTAMP's slot rather than a slot of its
        # own: on hover the time hides and the bin takes its place, so the header
        # never gets wider and nothing to its left can be pushed out or overlapped.
        # Items are drawn once and only toggled visible, so scrolling under the
        # pointer causes no geometry churn.
        bx, by = width - 62, y0 + 9      # top-left of the 22x22 glyph box
        delete_items = [
            # handle
            cv.create_line(bx + 8, by + 5, bx + 14, by + 5, fill=C["subtext"],
                           width=2, capstyle="round", state="hidden"),
            # lid
            cv.create_line(bx + 4, by + 7, bx + 18, by + 7, fill=C["subtext"],
                           width=2, capstyle="round", state="hidden"),
            # bucket body
            cv.create_line(bx + 6, by + 8, bx + 7, by + 17, bx + 15, by + 17,
                           bx + 16, by + 8, fill=C["subtext"], width=2,
                           capstyle="round", joinstyle="round", state="hidden"),
        ] + [
            # inner stripes
            cv.create_line(bx + x, by + 9, bx + x, by + 15, fill=C["subtext"],
                           width=1, capstyle="round", state="hidden")
            for x in (9, 11, 13)
        ]

        # Flag = "Send feedback". Hover-only like the bin, in its own slot to
        # the bin's left. A PIL glyph (the high-res icon rule), so its image
        # is set on hover against the hover fill it has to sit on.
        flag_id = cv.create_image(width - self._HIST_FLAG_CX, y0 + 20,
                                  anchor="center", state="hidden")

        entry["hits"] = []
        extras_refs = {}
        if expanded:
            cv.create_text(57, y0 + entry["detail_y"], text=text,
                           fill=C["text"], font=("Segoe UI", 9), anchor="nw",
                           width=max(width - 72, 80))
            self._draw_history_extras(entry, width, extras_refs)

        self._hist_drawn_rows[entry["index"]] = {
            "bg": bg_id, "icon": icon_id, "icon_n": icon_n,
            "copy": copy_items, "delete": delete_items, "flag": flag_id,
            "time": time_id, "confirm": confirm_items,
            **extras_refs,
        }

    def _history_index_at_y(self, canvas_y: float):
        """Row under a canvas y, in O(log n).

        Rows are laid out top-to-bottom so their y0 values are already sorted;
        a linear scan here ran on every single mouse-motion event and got
        slower the longer the history was.
        """
        starts = self._hist_row_starts
        if not starts:
            return None
        i = bisect.bisect_right(starts, canvas_y) - 1
        if i < 0:
            return None
        entry = self._hist_layout[i]
        return entry["index"] if canvas_y < entry["y1"] else None

    def _set_history_hover(self, index) -> None:
        if index == self._hist_hover_index:
            return
        cv = getattr(self, "_hist_cv", None)
        if cv is None:
            return
        old_index = self._hist_hover_index
        old = self._hist_drawn_rows.get(old_index)
        if old:
            old_base = self._row_base_bg(old_index)
            cv.itemconfigure(old["bg"], fill=old_base)
            cv.itemconfigure(old["icon"], image=old["icon_n"])
            for part in old["delete"]:
                # Reset the colour too — a bin left red would come back red the
                # next time this row is hovered.
                cv.itemconfigure(part, state="hidden", fill=C["subtext"])
            # Copy glyph loses its hot colour and its overlap-fill goes back
            # to the row's base.
            cv.itemconfigure(old["copy"][0], outline=C["subtext"])
            cv.itemconfigure(old["copy"][1], outline=C["subtext"],
                             fill=old_base)
            if old["time"] is not None:      # timestamp comes back
                cv.itemconfigure(old["time"], state="normal")
            if old.get("flag") is not None:
                cv.itemconfigure(old["flag"], state="hidden")
            # PIL-rendered images carry a baked-in background — re-render any
            # on this row against its un-hovered base.
            self._sync_row_image_bg(old_index, old, old_base)
        self._hist_bin_hot = False
        self._hist_copy_hot = False
        self._hist_flag_hot = False
        self._hide_flag_tip()
        self._hist_hover_index = index
        row = self._hist_drawn_rows.get(index)
        # Rows are clickable (expand/copy/delete) — show a hand as feedback.
        try:
            cv.configure(cursor="hand2" if row else "")
        except tk.TclError:
            pass
        if not row:
            return
        hover_bg = self._row_hover_bg(index)
        cv.itemconfigure(row["bg"], fill=hover_bg)
        cv.itemconfigure(row["copy"][1], fill=hover_bg)
        entry = self._hist_layout[index]
        # Hover icon is fetched once per row and kept on the row dict — the
        # old append-per-hover list grew without bound over a long session.
        icon_h = row.get("icon_h")
        if icon_h is None:
            icon_h = self._history_icon(entry["item"], hover_bg)
            row["icon_h"] = icon_h
        cv.itemconfigure(row["icon"], image=icon_h)
        self._sync_row_image_bg(index, row, hover_bg)
        if entry["key"] != self._hist_confirm_key:
            # Bin REPLACES the time in its slot — hide one before showing the
            # other or the two render on top of each other.
            if row["time"] is not None:
                cv.itemconfigure(row["time"], state="hidden")
            for part in row["delete"]:
                cv.itemconfigure(part, state="normal")
            if row.get("flag") is not None:
                photo = self._flag_photo(hover_bg, hot=False)
                if photo is not None:
                    cv.itemconfigure(row["flag"], image=photo, state="normal")

    # ── History: Send feedback flag ──────────────────────────────────────────

    _HIST_FLAG_CX = 81        # flag centre, px in from the canvas's right edge
    _HIST_FLAG_ZONE = (96, 66)  # click/hover zone: width-96 … width-66
    _FLAG_TIP_MS = 220        # same delay as HelpDot

    def _flag_photo(self, bg: str, hot: bool):
        # Held here per (bg, hot), not in ui_render's cache alone: that cache
        # empties wholesale at 512 entries, which would blank a flag on screen.
        # A handful of hover fills, so this never grows.
        photos = self.__dict__.setdefault("_flag_photos", {})
        key = (bg, hot)
        if key not in photos:
            colour = C["accent"] if hot else C["subtext"]
            try:
                photos[key] = ui_render.icon_glyph(
                    self._hist_cv, "flag", 16, colour, bg=bg)
            except Exception:
                photos[key] = None
        return photos[key]

    def _on_history_flag(self, x: int, canvas_y: float, index) -> bool:
        """True when the pointer is on the flag of the hovered row."""
        if index is None or index != self._hist_hover_index:
            return False
        entry = self._hist_layout[index]
        if entry["key"] == self._hist_confirm_key:
            return False
        width = self._hist_cv.winfo_width()
        far, near = self._HIST_FLAG_ZONE
        return (width - far <= x < width - near
                and canvas_y <= entry["y0"] + 40)

    def _feedback_available(self) -> bool:
        db = getattr(self, "_db", None)
        try:
            return bool(db is not None and db.can_send_feedback)
        except Exception:
            return False

    def _schedule_flag_tip(self, index) -> None:
        self._hide_flag_tip()
        cv = self._hist_cv

        def _show():
            self._flag_tip_job = None
            if (not getattr(self, "_hist_flag_hot", False)
                    or self._hist_hover_index != index):
                return
            try:
                entry = self._hist_layout[index]
                rx = cv.winfo_rootx() + cv.winfo_width() - self._HIST_FLAG_CX
                cy = cv.winfo_rooty() + int(entry["y0"] + 20 - cv.canvasy(0))
            except (tk.TclError, IndexError):
                return
            if getattr(self, "_flag_tip", None) is None:
                self._flag_tip = _HoverTip(cv)
            text = ("Send feedback" if self._feedback_available()
                    else "Sign in to send feedback")
            self._flag_tip.show(text, rx, cy - 10, cy + 10)

        try:
            self._flag_tip_job = self._root.after(self._FLAG_TIP_MS, _show)
        except tk.TclError:
            self._flag_tip_job = None

    def _hide_flag_tip(self) -> None:
        job = getattr(self, "_flag_tip_job", None)
        if job is not None:
            try:
                self._root.after_cancel(job)
            except (tk.TclError, ValueError):
                pass
            self._flag_tip_job = None
        tip = getattr(self, "_flag_tip", None)
        if tip is not None:
            tip.hide()

    # ── History: feedback dialog ─────────────────────────────────────────────
    #
    # A PLACED card over the dashboard, never a Toplevel: every Toplevel here
    # has cost a Z-order or DPI bug. It covers the whole dashboard because it
    # is a commit-style dialog (send or cancel), which is the one case where a
    # modal is right. The correction box is prefilled with what Echo heard, so
    # the user fixes only the wrong words and the report is an exact pair.

    def _feedback_report(self, item: dict, expected: str,
                         audio_path) -> dict:
        created = item.get("created_at") or ""
        meta, source = {}, "recorded"
        try:
            meta = self._db.local_meta(created) if self._db else {}
        except Exception:
            meta = {}
        if not meta.get("engine"):
            source = "config"
            try:
                meta = dict(self._engine_meta() if self._engine_meta else {},
                            **{k: v for k, v in meta.items() if v})
            except Exception:
                pass
        seconds = None
        if audio_path:
            try:
                seconds = round(float(self._wave_info(audio_path)[0]), 2)
            except Exception:
                seconds = None
        return {
            "transcription_created_at": created or None,
            "transcribed_text": item.get("transcribed_text") or "",
            "refined_text": item.get("refined_text") or None,
            "expected_text": expected,
            "audio_seconds": seconds,
            "app_name": item.get("app_name") or None,
            "app_exe": item.get("app_exe") or None,
            "engine": meta.get("engine"),
            "model": meta.get("model"),
            "engine_source": source,
            "language": meta.get("language"),
            "app_version": meta.get("app_version"),
            "user_email": self._account_email() or None,
        }

    def _open_general_feedback(self):
        if not self._feedback_available():
            self.show_toast("Sign in to send feedback")
            return
        self._open_feedback({})

    def _open_spoken_feedback(self, item, draft, feedback, owner, error=None):
        """Review a voice-generated correction before uploading or learning it."""
        if not self._db or self._db._user_id != owner:
            self.show_toast("Account changed. Feedback discarded")
            return
        self._open_feedback(item, spoken={"owner": owner, "draft": draft,
                                           "feedback": feedback, "error": error})

    def _open_feedback(self, item: dict, *, spoken=None) -> None:
        self._close_feedback()
        heard = item.get("refined_text") or item.get("transcribed_text") or ""
        audio_path = self._audio_path_for(item)
        st = {"item": item, "heard": heard, "audio": audio_path,
              "owner": getattr(self._db, "_user_id", None),
              "include": False, "sending": False, "drafting": False}
        if spoken:
            st["spoken_owner"] = spoken["owner"]
            st["spoken_feedback"] = spoken["feedback"]
        self._fb = st

        cover = tk.Frame(self._dash_frame, bg=C["bg"])
        st["cover"] = cover
        pane = ScrollPane(cover, bg=C["bg"], stepper=self._scroll_step)
        bar = ModernScrollbar(cover, command=lambda *a: self._scrollbar_command(pane, *a))
        pane.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        pane.pack(side="left", fill="both", expand=True)
        st["pane"] = pane
        card = self._card(pane.content, inner_pad=(18, 12), margin=(0, 0))
        bg = C["surface"]

        head = tk.Frame(card, bg=bg)
        head.pack(fill="x")
        tk.Label(head, text="Review feedback", bg=bg, fg=C["text"],
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        close = tk.Label(head, text="✕", bg=bg, fg=C["subtext"],
                         font=("Segoe UI", 10), cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda _e: self._close_feedback())
        close.bind("<Enter>", lambda _e: close.configure(fg=C["text"]))
        close.bind("<Leave>", lambda _e: close.configure(fg=C["subtext"]))
        tk.Label(card, text="Edit your feedback before choosing who it helps.", bg=bg,
                 fg=C["subtext"], font=("Segoe UI", 9), anchor="w",
                 wraplength=270).pack(fill="x", pady=(2, 10))

        def _caption(text):
            tk.Label(card, text=text, bg=bg, fg=C["subtext"],
                     font=("Segoe UI", 8), anchor="w").pack(fill="x",
                                                            pady=(0, 4))

        def _box(text, height, editable):
            t = tk.Text(card, height=height, wrap="word", relief="flat", bd=6,
                        highlightthickness=1,
                        highlightbackground=C["border"],
                        highlightcolor=C["accent"],
                        bg=C["input_bg"],
                        fg=C["text"] if editable else C["subtext"],
                        insertbackground=C["text"], font=("Segoe UI", 9))
            t.insert("1.0", text)
            if not editable:
                t.configure(state="disabled", cursor="arrow")
            t.pack(fill="x", pady=(0, 10))
            return t

        _caption("WHAT ECHO HEARD")
        _box(heard, 3, False)
        if audio_path:
            # Listen right under what it heard: the recording is the evidence
            # the correction is checked against, so it sits beside the text
            # it contradicts rather than behind the History row.
            self._build_feedback_player(card, st)
        _caption("YOUR FEEDBACK (TYPE OR PRESS ALT+F)")
        st["notes"] = _box(spoken["feedback"] if spoken else "", 3, True)
        st["draft_button"] = self._surface_btn(card, "Update correction from feedback",
            self._draft_feedback, font=("Segoe UI", 9), padx=8, pady=5, bg=bg)
        st["draft_button"].pack(fill="x", pady=(0, 10))
        _caption("CORRECTED DICTATION")
        st["entry"] = _box(spoken["draft"] if spoken else heard, 3, True)

        if audio_path:
            row = tk.Frame(card, bg=bg, cursor="hand2")
            row.pack(fill="x", pady=(0, 10))
            box = tk.Canvas(row, width=16, height=16, bg=bg,
                            highlightthickness=0, bd=0, cursor="hand2")
            box.pack(side="left")
            lbl = tk.Label(row, text="Share original recording with reviewers", bg=bg,
                           fg=C["text"], font=("Segoe UI", 9), cursor="hand2")
            lbl.pack(side="left", padx=(8, 0))
            st["tick"] = box
            for w in (row, box, lbl):
                w.bind("<Button-1>", lambda _e: self._toggle_feedback_audio())
            self._paint_feedback_tick()

        foot = tk.Frame(card, bg=bg)
        foot.pack(fill="x")
        st["status"] = tk.Label(card, text=(spoken or {}).get("error") or "",
            bg=bg, fg=C["subtext"], font=("Segoe UI", 9), anchor="w", wraplength=270)
        st["status"].pack(fill="x", pady=(6, 0))
        st["personal"] = self._surface_btn(foot, "Improve for me", self._personal_feedback,
            font=("Segoe UI", 9, "bold"), padx=8, pady=6, bg=bg)
        st["personal"].pack(fill="x", pady=(0, 6))
        st["send"] = self._surface_btn(foot, "Improve for everyone", self._send_feedback,
            font=("Segoe UI", 9, "bold"), padx=8, pady=6, bg=bg)
        st["send"].pack(fill="x")
        tk.Label(card, text="For me: account word fixes. For everyone: sends for review.",
            bg=bg, fg=C["subtext"], font=("Segoe UI", 8), wraplength=270,
            anchor="w").pack(fill="x", pady=(6, 0))
        for key in ("entry", "notes"):
            st[key].bind("<KeyRelease>", lambda _e: self._sync_feedback_send())
            st[key].bind("<Escape>", lambda _e: self._close_feedback())
        self._sync_feedback_send()

        def _show():
            cover.place(in_=self._dash_frame, x=0, y=0, relwidth=1.0,
                        relheight=1.0)
            cover.lift()
        # A whole card of new widgets over the page: covered like a page.
        self._covered_change(_show)
        try:
            st["entry"].focus_set()
            st["entry"].mark_set("insert", "end-1c")
        except tk.TclError:
            pass

    # ── feedback dialog: the recording player ────────────────────────────────
    #
    # Same player as an expanded History row (play/stop button, peak-per-bucket
    # waveform that fills as it plays, elapsed / total), drawn on its own
    # canvas. Shares winsound with History, so starting one stops the other.

    _FB_PLAYER_H = 34

    def _build_feedback_player(self, card, st: dict) -> None:
        bg = C["surface"]
        cv = tk.Canvas(card, bg=bg, highlightthickness=0, bd=0,
                       height=self._FB_PLAYER_H, cursor="hand2")
        cv.pack(fill="x", pady=(0, 12))
        st["player"] = cv
        st["playing"] = False
        st["play_job"] = None
        try:
            st["duration"], st["peaks"] = self._wave_info(st["audio"])
        except Exception:
            st["duration"], st["peaks"] = 0.0, []
        cv.bind("<Configure>", lambda _e: self._draw_feedback_player())
        cv.bind("<Button-1>", lambda _e: self._toggle_feedback_play())
        self._draw_feedback_player()

    def _draw_feedback_player(self) -> None:
        st = getattr(self, "_fb", None)
        cv = (st or {}).get("player")
        if cv is None:
            return
        try:
            w = cv.winfo_width()
            cv.delete("all")
        except tk.TclError:
            return
        if w < 60:
            return
        bg = C["surface"]
        h = self._FB_PLAYER_H
        cy = h // 2
        playing = st["playing"]
        duration = st["duration"]
        photo = None
        try:
            photo = ui_render.icon_media(cv, "stop" if playing else "play",
                                         30, C["accent"], "#0d0d0d", bg)
        except Exception:
            photo = None
        if photo is not None:
            cv.create_image(0, cy - 15, image=photo, anchor="nw")
            st["media_img"] = photo
        else:
            cv.create_oval(0, cy - 15, 30, cy + 15, fill=C["accent"],
                           outline="")
        elapsed = self._feedback_elapsed()
        st["time_item"] = cv.create_text(
            w, cy, anchor="e", fill=C["subtext"], font=("Segoe UI", 8),
            text=f"{self._fmt_clock(elapsed)} / {self._fmt_clock(duration)}")
        bx0, bx1 = 42, w - 78
        avail = max(bx1 - bx0, 40)
        n = max(16, min(70, avail // 5))
        step = avail / n
        peaks = st["peaks"]
        m = len(peaks)
        frac = (elapsed / duration) if (playing and duration > 0) else 0.0
        fill_to = int(frac * n + 0.5)
        bars = []
        for i in range(n):
            p = peaks[int(i * m / n)] if m else 0.0
            bh = 3 + (p ** 0.7) * 20
            x = bx0 + i * step
            bars.append(cv.create_rectangle(
                x, cy - bh / 2, x + 3, cy + bh / 2, outline="",
                fill=C["accent"] if i < fill_to else self._WAVE_GREY))
        st["bars"] = bars
        st["filled"] = fill_to

    def _feedback_elapsed(self) -> float:
        st = getattr(self, "_fb", None)
        if not st or not st.get("playing"):
            return 0.0
        return min(time.monotonic() - st["play_started"], st["duration"])

    def _toggle_feedback_play(self) -> None:
        st = getattr(self, "_fb", None)
        if not st or not st.get("audio"):
            return
        if st["playing"]:
            self._stop_feedback_play()
            return
        if getattr(self, "_play_key", None) is not None:
            self._stop_history_playback()     # one winsound: one player at a time
        try:
            import winsound
            winsound.PlaySound(
                st["audio"], winsound.SND_FILENAME | winsound.SND_ASYNC
                | winsound.SND_NODEFAULT)
        except Exception as e:
            print(f"[Feedback] Playback failed: {e}")
            return
        st["playing"] = True
        st["play_started"] = time.monotonic()
        self._draw_feedback_player()
        try:
            st["play_job"] = self._root.after(50, self._tick_feedback_play)
        except tk.TclError:
            st["play_job"] = None

    def _tick_feedback_play(self) -> None:
        st = getattr(self, "_fb", None)
        if not st or not st.get("playing"):
            return
        st["play_job"] = None
        duration = max(st["duration"], 0.05)
        elapsed = self._feedback_elapsed()
        frac = min(elapsed / duration, 1.0)
        cv, bars = st.get("player"), st.get("bars") or []
        fill_to = int(frac * len(bars) + 0.5)
        # The player draws nothing until its canvas is laid out (under 60px it
        # returns early), so the bars and clock may not exist yet. Playback
        # must still run to its end and stop, or the dialog stays "playing".
        if bars and "time_item" in st:
            try:
                filled = st.get("filled", 0)
                for bar in bars[filled:fill_to]:
                    cv.itemconfigure(bar, fill=C["accent"])
                st["filled"] = max(filled, fill_to)
                cv.itemconfigure(
                    st["time_item"],
                    text=f"{self._fmt_clock(elapsed)} / "
                         f"{self._fmt_clock(st['duration'])}")
            except tk.TclError:
                return
        if frac >= 1.0:
            self._stop_feedback_play()
            return
        try:
            st["play_job"] = self._root.after(50, self._tick_feedback_play)
        except tk.TclError:
            st["play_job"] = None

    def _stop_feedback_play(self, st: dict = None, *, redraw: bool = True) -> None:
        st = st or getattr(self, "_fb", None)
        if not st or not st.get("playing"):
            return
        job, st["play_job"] = st.get("play_job"), None
        if job is not None:
            try:
                self._root.after_cancel(job)
            except (tk.TclError, ValueError):
                pass
        st["playing"] = False
        try:
            import winsound
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass
        if redraw:
            self._draw_feedback_player()

    def _paint_feedback_tick(self) -> None:
        st = getattr(self, "_fb", None)
        box = (st or {}).get("tick")
        if box is None:
            return
        box.delete("all")
        on = st["include"]
        bg = C["surface"]
        photo = None
        try:
            photo = ui_render.round_rect(box, 16, 16, 4,
                                         C["accent"] if on else C["input_bg"],
                                         "" if on else C["border"],
                                         1, bg)
        except Exception:
            photo = None
        if photo is not None:
            box.create_image(0, 0, image=photo, anchor="nw")
            st["tick_bg"] = photo
        else:
            _rr(box, 1, 1, 15, 15, 4, fill=C["accent"] if on else C["input_bg"],
                outline="" if on else C["border"])
        if on:
            mark = ui_render.icon_glyph(box, "check", 14, C["bg"],
                                        bg=C["accent"])
            if mark is not None:
                box.create_image(8, 8, image=mark, anchor="center")
                st["tick_mark"] = mark

    def _toggle_feedback_audio(self) -> None:
        st = getattr(self, "_fb", None)
        if not st or st["sending"]:
            return
        st["include"] = not st["include"]
        self._paint_feedback_tick()

    def _feedback_text(self) -> str:
        st = getattr(self, "_fb", None)
        try:
            return st["entry"].get("1.0", "end-1c").strip() if st else ""
        except tk.TclError:
            return ""

    def _feedback_notes(self):
        st = getattr(self, "_fb", None)
        return st["notes"].get("1.0", "end-1c").strip() if st else ""

    def _feedback_owner(self, st):
        ok = bool(self._db and st.get("owner") and st["owner"] == self._db._user_id)
        if not ok:
            st["status"].configure(text="Account changed. Open feedback again.", fg=C["error"])
        return ok

    def _sync_feedback_send(self):
        st = getattr(self, "_fb", None)
        if not st:
            return
        text, notes = self._feedback_text(), self._feedback_notes()
        changed = bool(text) and text != st["heard"].strip()
        idle = not st["sending"] and not st.get("drafting") and self._feedback_owner(st)
        valid = len(notes) <= 4000
        for key, ready, command in (
            ("send", idle and valid and (changed or bool(notes)), self._send_feedback),
            ("personal", idle and changed, self._personal_feedback),
            ("draft_button", idle and valid and bool(notes), self._draft_feedback)):
            st[key].configure(bg=C["accent"] if ready else C["border"],
                fg=C["text"] if ready else C["subtext"], cursor="hand2" if ready else "",
                command=command if ready else None)
        if not valid:
            st["status"].configure(text="Keep feedback to 4,000 characters.", fg=C["error"])

    def _draft_feedback(self):
        st = getattr(self, "_fb", None)
        if not st or st["sending"] or st.get("drafting") or not self._feedback_owner(st):
            return
        notes, before = self._feedback_notes(), self._feedback_text()
        if not notes or len(notes) > 4000:
            return
        st["drafting"] = True
        self._sync_feedback_send()
        st["status"].configure(text="Preparing correction for review...", fg=C["subtext"])
        refiner = getattr(self, "_ai_refiner", None)
        def work():
            from spoken_feedback import correction_draft
            try:
                if self._db._user_id != st["owner"] or getattr(self, "_fb", None) is not st:
                    return
                draft, error = correction_draft(st["heard"], notes, refiner), None
            except Exception as exc:
                draft, error = None, str(exc)
            def finish():
                if getattr(self, "_fb", None) is not st or not self._feedback_owner(st):
                    return
                st["drafting"] = False
                if notes != self._feedback_notes() or before != self._feedback_text():
                    error_text = "Feedback changed. Update correction again."
                elif error:
                    error_text = error
                else:
                    st["entry"].delete("1.0", "end")
                    st["entry"].insert("1.0", draft)
                    error_text = "Review the corrected dictation before applying it."
                st["status"].configure(text=error_text, fg=C["subtext"])
                self._sync_feedback_send()
            self._ui_after(0, finish)
        threading.Thread(target=work, daemon=True, name="feedback-draft").start()

    def _learn_feedback(self, st, expected):
        import word_fixes
        if st.get("personal_text") == expected:
            return st.get("learned", [])
        result = word_fixes.learn(st["heard"], expected)
        learned = result["learned"]
        if learned:
            word_fixes.apply_learned(self._config, learned, self._account_email())
            st["personal_text"], st["learned"] = expected, learned
            self.refresh_libraries()
        return learned

    def _personal_feedback(self):
        st = getattr(self, "_fb", None)
        if not st or st["sending"] or st.get("drafting") or not self._feedback_owner(st):
            return
        expected = self._feedback_text()
        if not expected or expected == st["heard"].strip():
            return
        try:
            learned = self._learn_feedback(st, expected)
        except Exception as exc:
            print(f"[Feedback] Personal correction failed: {exc}")
            st["status"].configure(text="Could not save the word fix. Try again.", fg=C["error"])
            return
        if not learned:
            st["status"].configure(text="No safe word fix found. Use a specific word correction or send for review.", fg=C["subtext"])
            return
        st["sending"] = True
        self._sync_feedback_send()
        st["status"].configure(text="Applied. Backing up to your account...", fg=C["subtext"])
        def done(ok):
            if getattr(self, "_fb", None) is not st or not self._feedback_owner(st):
                return
            st["sending"] = False
            st["status"].configure(text=("Word fix saved to your account. No shared report sent." if ok else
                "Applied on this device. Account backup failed. Press Improve for me to retry."),
                fg=C["success"] if ok else C["error"])
            self._sync_feedback_send()
        self._sync_library("vocabulary", on_done=done)

    def _send_feedback(self):
        st = getattr(self, "_fb", None)
        if not st or st["sending"] or st.get("drafting") or not self._feedback_owner(st):
            return
        expected, notes = self._feedback_text(), self._feedback_notes()
        changed = bool(expected) and expected != st["heard"].strip()
        if len(notes) > 4000 or not (changed or notes):
            return
        st["sending"] = True
        for key in ("entry", "notes"):
            st[key].configure(state="disabled")
        self._sync_feedback_send()
        st["status"].configure(text="Sending for review...", fg=C["subtext"])
        wav = st["audio"] if changed and st["include"] else None
        report = self._feedback_report(st["item"] if changed else {}, expected if changed else "", wav)
        report["feedback_text"] = notes or None
        # Shared reports never change other users' dictionaries automatically.
        def done(ok):
            self._ui_after(0, self._feedback_sent, st, ok)
        self._db.send_feedback(report, wav_path=wav, on_done=done, user_id=st["owner"])

    def _feedback_sent(self, st, ok):
        if getattr(self, "_fb", None) is not st or not self._feedback_owner(st):
            return
        st["sending"] = False
        for key in ("entry", "notes"):
            st[key].configure(state="normal")
        st["status"].configure(text=("Sent for review. Use Improve for me to apply a personal word fix." if ok
            else "Could not send. Try again."), fg=C["success"] if ok else C["error"])
        self._sync_feedback_send()

    def _close_feedback(self) -> None:
        st, self._fb = getattr(self, "_fb", None), None
        if st:
            self._stop_feedback_play(st, redraw=False)
        if st and st.get("cover") is not None:
            self._covered_change(lambda: self._destroy_quietly(st["cover"]))

    # ── Fix words: correct a dictation, Echo learns the mishearing ──────────
    #
    # The user edits the text the way it should have read; word_fixes works
    # out which words changed and turns each real mishearing into a
    # vocabulary rule, so it is put right on every later dictation and every
    # synced PC. The row is updated either way, and the toast's Undo puts both
    # the vocabulary and the text back.

    def _open_word_fix(self, entry: dict) -> None:
        self._close_word_fix()
        item = entry["item"]
        text = item.get("refined_text") or item.get("transcribed_text") or ""
        st = {"item": item, "key": self._history_item_key(item), "text": text}
        self._wf = st

        cover = tk.Frame(self._dash_frame, bg=C["bg"])
        st["cover"] = cover
        tk.Frame(cover, bg=C["bg"]).pack(fill="both", expand=True)
        card = self._card(cover, inner_pad=(18, 16), margin=(0, 0))
        tk.Frame(cover, bg=C["bg"]).pack(fill="both", expand=True)
        bg = C["surface"]

        head = tk.Frame(card, bg=bg)
        head.pack(fill="x")
        tk.Label(head, text="Fix words", bg=bg, fg=C["text"],
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        close = tk.Label(head, text="✕", bg=bg, fg=C["subtext"],
                         font=("Segoe UI", 10), cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda _e: self._close_word_fix())
        close.bind("<Enter>", lambda _e: close.configure(fg=C["text"]))
        close.bind("<Leave>", lambda _e: close.configure(fg=C["subtext"]))
        tk.Label(card, text="Correct it and press Enter. Echo learns the fix.",
                 bg=bg, fg=C["subtext"], font=("Segoe UI", 9),
                 anchor="w").pack(fill="x", pady=(2, 12))

        box = tk.Text(card, height=5, wrap="word", relief="flat", bd=6,
                      highlightthickness=1, highlightbackground=C["border"],
                      highlightcolor=C["accent"], bg=C["input_bg"],
                      fg=C["text"], insertbackground=C["text"],
                      font=("Segoe UI", 10), undo=True)
        box.insert("1.0", text)
        box.pack(fill="x", pady=(0, 12))
        st["box"] = box

        foot = tk.Frame(card, bg=bg)
        foot.pack(fill="x")
        save = self._surface_btn(foot, "Save", self._save_word_fix,
                                 font=("Segoe UI", 9, "bold"),
                                 padx=14, pady=6, bg=bg)
        save.pack(side="right")
        cancel = self._surface_btn(foot, "Cancel", self._close_word_fix,
                                   fg=C["subtext"], font=("Segoe UI", 9),
                                   padx=14, pady=6, bg=bg)
        cancel.pack(side="right", padx=(0, 8))

        # Enter saves; Shift+Enter keeps its line break.
        box.bind("<Return>", lambda _e: (self._save_word_fix(), "break")[1])
        box.bind("<Shift-Return>", lambda _e: None)
        box.bind("<Escape>", lambda _e: self._close_word_fix())

        def _show():
            cover.place(in_=self._dash_frame, x=0, y=0, relwidth=1.0,
                        relheight=1.0)
            cover.lift()
        # A whole card of new widgets over the page: covered like a page.
        self._covered_change(_show)
        try:
            box.focus_set()
            box.mark_set("insert", "end-1c")
        except tk.TclError:
            pass

    def _close_word_fix(self) -> None:
        st, self._wf = getattr(self, "_wf", None), None
        if st and st.get("cover") is not None:
            self._covered_change(lambda: self._destroy_quietly(st["cover"]))

    @staticmethod
    def _destroy_quietly(widget) -> None:
        try:
            widget.destroy()
        except tk.TclError:
            pass

    def _save_word_fix(self) -> None:
        st = getattr(self, "_wf", None)
        if not st:
            return
        try:
            new = st["box"].get("1.0", "end-1c").strip()
        except tk.TclError:
            new = ""
        old, item = st["text"], st["item"]
        self._close_word_fix()
        if not new or new == old.strip():
            return
        result = word_fixes.learn(old, new)
        email = self._account_email()
        undo = []
        if result["learned"]:
            try:
                undo = word_fixes.apply_learned(self._config, result["learned"],
                                                email)
            except Exception as exc:
                print(f"[History] Learning the fix failed: {exc}")
                undo = []
            if undo:
                self._sync_library("vocabulary")
                self.refresh_libraries()
        # A hand fix: keep what Echo first wrote beside it (local only).
        self._replace_history_text(item, st["key"], new, heard=old)
        if undo:
            def _undo():
                try:
                    word_fixes.undo_learned(self._config, undo, email)
                except Exception as exc:
                    print(f"[History] Undoing the fix failed: {exc}")
                self._sync_library("vocabulary")
                self.refresh_libraries()
                self._replace_history_text(item, self._history_item_key(item),
                                           old)
            self.show_action_toast(word_fixes.summary(result["learned"]),
                                   "Undo", _undo)
        elif result["learned"]:
            self.show_toast("Fixed. Echo already knew that.")
        else:
            self.show_toast("Fixed. Nothing to learn from that change.")

    def _replace_history_text(self, item: dict, key: str, new_text: str,
                              heard: Optional[str] = None) -> None:
        """Give a History row new text, locally, in the cloud and on screen,
        keeping it open (a local row's key includes its text)."""
        if self._db is not None:
            try:
                extra = {"heard": heard} if heard is not None else {}
                self._db.update_transcription(item, new_text, **extra)
            except Exception as exc:
                print(f"[History] Update failed: {exc}")
        item["transcribed_text"] = new_text
        item.pop("refined_text", None)
        new_key = self._history_item_key(item)
        if self._hist_expanded_key == key:
            self._hist_expanded_key = new_key
        if self._hist_confirm_key == key:
            self._hist_confirm_key = new_key
        self._history_fingerprint = \
            self._history_items_fingerprint(self._hist_all)
        self._render_history()

    def _on_history_motion(self, event) -> None:
        cv = self._hist_cv
        canvas_y = cv.canvasy(event.y)
        index = self._history_index_at_y(canvas_y)
        self._set_history_hover(index)
        width = cv.winfo_width()
        row = self._hist_drawn_rows.get(index)
        # Copy glyph brightens to white when the pointer is actually on it,
        # so it's obvious it is its own click target. Header slot only.
        on_copy = (row is not None and event.x >= width - 34
                   and canvas_y <= self._hist_layout[index]["y0"] + 40)
        if on_copy != getattr(self, "_hist_copy_hot", False):
            self._hist_copy_hot = on_copy
            if row:
                colour = C["text"] if on_copy else C["subtext"]
                for part in row["copy"]:
                    try:
                        cv.itemconfigure(part, outline=colour)
                    except tk.TclError:
                        return
        # Flag warms to the accent on hover and, after a beat, says what it is.
        on_flag = row is not None and self._on_history_flag(
            event.x, canvas_y, index)
        if on_flag != getattr(self, "_hist_flag_hot", False):
            self._hist_flag_hot = on_flag
            if row and row.get("flag") is not None:
                photo = self._flag_photo(self._row_hover_bg(index), on_flag)
                if photo is not None:
                    try:
                        cv.itemconfigure(row["flag"], image=photo)
                    except tk.TclError:
                        return
            if on_flag:
                self._schedule_flag_tip(index)
            else:
                self._hide_flag_tip()
        # Bin turns red when the pointer is actually on it — the delete
        # affordance the widget version had. Only repaints on a state change.
        on_bin = (index is not None
                  and width - 66 <= event.x < width - 34)
        if on_bin == getattr(self, "_hist_bin_hot", False):
            return
        self._hist_bin_hot = on_bin
        if not row:
            return
        colour = C["error"] if on_bin else C["subtext"]
        for part in row["delete"]:
            try:
                cv.itemconfigure(part, fill=colour)
            except tk.TclError:
                return

    def _refresh_history_hover(self) -> None:
        cv = getattr(self, "_hist_cv", None)
        if not cv:
            return
        try:
            px, py = cv.winfo_pointerxy()
            x, y = px - cv.winfo_rootx(), py - cv.winfo_rooty()
            if 0 <= x < cv.winfo_width() and 0 <= y < cv.winfo_height():
                self._set_history_hover(
                    self._history_index_at_y(cv.canvasy(y)))
        except tk.TclError:
            pass

    def _on_history_canvas_configure(self, event) -> None:
        if not self._history_rendered_once:
            # Tabs start unmapped (grid_remove), so the canvas has no real
            # width until its first raise — a render queued before that maps
            # parks itself in _history_pending_render. Flush it the moment a
            # real width arrives or the first visit shows an empty page.
            if (getattr(self, "_history_pending_render", False)
                    and event.width > 10):
                self._history_pending_render = False
                # A page change drawing History runs this job itself behind
                # its cover (_switch_dash_tab); the timer is for any other way.
                self._hist_first_job = self._root.after(
                    16, self._render_history_first)
            return
        old = getattr(self, "_hist_canvas_width", 0)
        self._hist_canvas_width = event.width
        if abs(event.width - old) <= 2:
            return
        job = getattr(self, "_hist_resize_job", None)
        if job is not None:
            try:
                self._root.after_cancel(job)
            except tk.TclError:
                pass
        self._hist_resize_job = self._root.after(30, self._render_history)

    def _render_history_first(self) -> None:
        self._hist_first_job = None
        self._render_history()

    def _on_history_click(self, event) -> None:
        if getattr(self, "_hist_clear_confirm", False):
            if 14 <= event.x <= 126 and 76 <= event.y <= 108:
                self._clear_history()
            elif 136 <= event.x <= 210 and 76 <= event.y <= 108:
                self._hist_clear_confirm = False
                self._render_history()
            return
        index = self._history_index_at_y(self._hist_cv.canvasy(event.y))
        if index is None:
            return
        entry = self._hist_layout[index]
        key, item = entry["key"], entry["item"]
        width = self._hist_cv.winfo_width()

        if key == self._hist_confirm_key:
            entry_y = self._hist_cv.canvasy(event.y)
            if entry["y0"] <= entry_y <= entry["y0"] + 44:
                if width - 110 <= event.x <= width - 47:
                    self._delete_history_item(item)
                    return
                if width - 164 <= event.x < width - 110:
                    self._hist_confirm_key = None
                    self._hist_expanded_key = None
                    self._render_history()
                    return
        # Expanded-row controls (player / retry / download / delete)
        canvas_y = self._hist_cv.canvasy(event.y)
        for hx0, hy0, hx1, hy1, action in entry.get("hits", ()):
            if hx0 <= event.x <= hx1 and hy0 <= canvas_y <= hy1:
                if action == "play":
                    self._toggle_history_play(entry)
                elif action == "retry":
                    self._retry_history_item(entry)
                elif action == "fix":
                    self._open_word_fix(entry)
                elif action == "download":
                    self._download_transcript(entry)
                elif action == "delete":
                    self._hist_confirm_key = key
                    self._hist_expanded_key = key
                    self._render_history()
                return
        if key == self._hist_confirm_key:
            return
        if self._on_history_flag(event.x, canvas_y, index):
            self._hide_flag_tip()
            if self._feedback_available():
                self._open_feedback(item)
            return
        if event.x >= width - 34:
            text = item.get("refined_text") or item.get("transcribed_text") or ""
            self._copy_to_clipboard(text)
            self._flash_copy_tick(index)
            return
        # Bin slot = the timestamp slot (width-62 … width-40), padded a little.
        if (width - 66 <= event.x < width - 34
                and self._hist_hover_index == index):
            self._hist_confirm_key = key
            self._hist_expanded_key = key
            self._render_history()
            return
        self._hist_expanded_key = None if self._hist_expanded_key == key else key
        self._hist_confirm_key = None
        self._render_history()

    def _delete_history_item(self, item: dict) -> None:
        def _worker():
            try:
                if self._db:
                    self._db.delete_transcription(item)
            except Exception as exc:
                print(f"[History] Delete failed: {exc}")

        threading.Thread(target=_worker, daemon=True, name="history-delete").start()
        try:
            self._hist_all.remove(item)
        except ValueError:
            pass
        self._history_fingerprint = self._history_items_fingerprint(self._hist_all)
        self._hist_confirm_key = None
        self._hist_expanded_key = None
        self._render_history()

    def _copy_to_clipboard(self, text: str, btn=None) -> None:
        if self._root:
            self._root.clipboard_clear()
            self._root.clipboard_append(text)
        if btn:
            btn.configure(text="✓", fg=C["success"])
            self._root.after(1500, lambda: btn.configure(text="⎘", fg=C["subtext"]))

    # ── History row: copy tick ────────────────────────────────────────────────

    def _tick_photo(self, bg: str):
        try:
            import ui_render
            return ui_render.icon_glyph(self._hist_cv, "check", 20,
                                        C["success"], bg)
        except Exception:
            return None

    def _flash_copy_tick(self, index) -> None:
        """Swap the copy glyph for a tick for a moment — the copied cue."""
        cv = self._hist_cv
        row = self._hist_drawn_rows.get(index)
        if not row or row.get("tick") is not None:
            return
        try:
            entry = self._hist_layout[index]
        except (IndexError, TypeError):
            return
        width = cv.winfo_width()
        for part in row["copy"]:
            cv.itemconfigure(part, state="hidden")
        photo = self._tick_photo(self._row_bg(index))
        if photo is not None:
            tick = cv.create_image(width - 29, entry["y0"] + 10,
                                   image=photo, anchor="nw")
            self._hist_icon_refs.append(photo)
        else:
            tick = cv.create_line(
                width - 27, entry["y0"] + 20, width - 21, entry["y0"] + 26,
                width - 12, entry["y0"] + 13, fill=C["success"], width=2,
                capstyle="round", joinstyle="round")
        row["tick"] = tick
        gen = row["tick_gen"] = row.get("tick_gen", 0) + 1

        def _restore():
            # A re-render in the meantime replaced the row dicts and cleared
            # the canvas — item ids are never reused, so these become no-ops.
            if row.get("tick_gen") != gen:
                return
            row.pop("tick", None)
            try:
                cv.delete(tick)
                for part in row["copy"]:
                    cv.itemconfigure(part, state="normal")
            except tk.TclError:
                pass

        try:
            cv.after(1400, _restore)
        except tk.TclError:
            pass

    # ── History row: audio player + actions ───────────────────────────────────

    _HIST_PLAYER_H = 46
    _HIST_ACTIONS_H = 40
    _HIST_FOOTER_H = 44
    _WAVE_GREY = "#3a3a3a"
    # The clicked-open row keeps a lighter base so it reads as selected even
    # when the pointer moves away; its hover state steps up once more.
    _SEL_BG = "#242424"
    _SEL_HOVER = "#2e2e2e"
    _LANG_NAMES = {"": "Auto", "auto": "Auto", "en": "English", "es": "Spanish",
                   "fr": "French", "de": "German", "it": "Italian",
                   "pt": "Portuguese", "nl": "Dutch", "pl": "Polish"}

    def _row_is_selected(self, index) -> bool:
        try:
            key = self._hist_layout[index]["key"]
        except (IndexError, TypeError):
            return False
        return key in (self._hist_expanded_key, self._hist_confirm_key)

    def _row_base_bg(self, index) -> str:
        return self._SEL_BG if self._row_is_selected(index) else C["surface"]

    def _row_hover_bg(self, index) -> str:
        return self._SEL_HOVER if self._row_is_selected(index) \
            else C["surface_hover"]

    def _row_bg(self, index) -> str:
        return self._row_hover_bg(index) if self._hist_hover_index == index \
            else self._row_base_bg(index)

    @staticmethod
    def _fmt_clock(seconds: float) -> str:
        s = max(0, int(seconds + 0.5))
        return f"{s // 60}:{s % 60:02d}"

    @staticmethod
    def _hist_created_label(dt) -> str:
        if not dt:
            return "-"
        label = f"{dt.day} {dt.strftime('%b')}"
        if dt.year != datetime.now().year:
            label += f" {dt.year}"
        return f"{label}, {dt.strftime('%H:%M')}"

    def _audio_path_for(self, item: dict):
        """Stored WAV for a history row (None off this device). Cached — the
        lookup runs during row layout."""
        created = item.get("created_at") or ""
        if not created:
            return None
        cached = self._audio_path_cache.get(created, False)
        if cached is not False:
            return cached
        try:
            import audio_store
            path = audio_store.find(created)
        except Exception:
            path = None
        self._audio_path_cache[created] = path
        return path

    def _wave_info(self, path: str):
        """(duration, peak levels) for the progress bar, cached per file."""
        info = self._wave_cache.get(path)
        if info is None:
            try:
                import audio_store
                info = audio_store.waveform(path)
            except Exception as e:
                print(f"[History] waveform read failed: {e}")
                info = (0.0, [])
            self._wave_cache[path] = info
        return info

    def _media_photo(self, kind: str, bg: str):
        try:
            import ui_render
            return ui_render.icon_media(self._hist_cv, kind, 30,
                                        C["accent"], "#0d0d0d", bg)
        except Exception:
            return None

    def _sync_row_image_bg(self, index, row: dict, bg: str) -> None:
        """Hover flips the row fill; PIL images bake their background in, so
        swap any on this row for the variant rendered against the new fill."""
        cv = self._hist_cv
        if row.get("tick") is not None:
            photo = self._tick_photo(bg)
            if photo is not None:
                try:
                    cv.itemconfigure(row["tick"], image=photo)
                    self._hist_icon_refs.append(photo)
                except tk.TclError:
                    pass
        if row.get("media") is not None:
            kind = "play"
            try:
                if self._play_key == self._hist_layout[index]["key"]:
                    kind = "stop"
            except (IndexError, TypeError):
                pass
            photo = self._media_photo(kind, bg)
            if photo is not None:
                try:
                    cv.itemconfigure(row["media"], image=photo)
                    self._hist_icon_refs.append(photo)
                except tk.TclError:
                    pass

    def _history_extras_height(self, item: dict) -> int:
        """Height of everything under the full text in an expanded row. Must
        mirror _draw_history_extras exactly or rows overlap."""
        h = self._HIST_ACTIONS_H + self._HIST_FOOTER_H
        if self._audio_path_for(item):
            h += self._HIST_PLAYER_H
        return h

    def _draw_history_extras(self, entry: dict, width: int, refs: dict) -> None:
        cv = self._hist_cv
        item, key = entry["item"], entry["key"]
        x0 = 57
        ey = entry["y0"] + entry["detail_y"] + entry["text_h"]
        hits = entry["hits"]
        path = self._audio_path_for(item)
        duration = 0.0

        if path:
            duration, peaks = self._wave_info(path)
            cy = ey + self._HIST_PLAYER_H // 2
            playing = (self._play_key == key)
            photo = self._media_photo("stop" if playing else "play",
                                      self._row_bg(entry["index"]))
            if photo is not None:
                refs["media"] = cv.create_image(x0, cy - 15, image=photo,
                                                anchor="nw")
                self._hist_icon_refs.append(photo)
            else:
                cv.create_oval(x0, cy - 15, x0 + 30, cy + 15,
                               fill=C["accent"], outline="")
                if playing:
                    cv.create_rectangle(x0 + 11, cy - 4, x0 + 19, cy + 4,
                                        fill=C["bg"], outline="")
                else:
                    cv.create_polygon(x0 + 12, cy - 6, x0 + 12, cy + 6,
                                      x0 + 22, cy, fill=C["bg"], outline="")
            hits.append((x0 - 3, cy - 18, x0 + 33, cy + 18, "play"))

            elapsed = (time.monotonic() - self._play_started) if playing else 0.0
            elapsed = min(elapsed, duration)
            time_id = cv.create_text(
                width - 18, cy,
                text=f"{self._fmt_clock(elapsed)} / {self._fmt_clock(duration)}",
                fill=C["subtext"], font=("Segoe UI", 8), anchor="e")

            # Waveform: peak-per-bucket bars, so speech is tall and silence
            # flat — the accent fill tracks playback over real speaking time.
            bx0, bx1 = x0 + 42, width - 96
            avail = max(bx1 - bx0, 40)
            n = max(16, min(80, avail // 5))
            step = avail / n
            m = len(peaks)
            bars = []
            frac = (elapsed / duration) if (playing and duration > 0) else 0.0
            fill_to = int(frac * n + 0.5)
            for i in range(n):
                p = peaks[int(i * m / n)] if m else 0.0
                h = 3 + (p ** 0.7) * 22
                x = bx0 + i * step
                bars.append(cv.create_rectangle(
                    x, cy - h / 2, x + 3, cy + h / 2,
                    fill=C["accent"] if i < fill_to else self._WAVE_GREY,
                    outline=""))
            if playing:
                self._play_filled = fill_to
            self._player_refs = {"key": key, "index": entry["index"],
                                 "bars": bars, "time": time_id,
                                 "media": refs.get("media"),
                                 "duration": duration}
            ey += self._HIST_PLAYER_H

        # Action chips: Retry (audio on this device only) / Download / Delete.
        font = getattr(self, "_hist_btn_font", None)
        if font is None:
            font = self._hist_btn_font = tkfont.Font(family="Segoe UI", size=9)
        retrying = key in self._hist_retry_keys
        can_retry = bool(path) and self._retranscribe is not None
        variants = []
        for long_labels in (True, False):
            defs = []
            if can_retry:
                if retrying:
                    defs.append(("Retrying…", "retry"))
                else:
                    defs.append(("↻  Retry transcription" if long_labels
                                 else "↻ Retry", "retry"))
            defs.append(("✎  Fix words" if long_labels else "✎ Fix", "fix"))
            defs.append(("↓  Download transcript" if long_labels
                         else "↓ Download", "download"))
            defs.append(("Delete", "delete"))
            variants.append(defs)
        avail = width - x0 - 15
        defs = variants[0]
        if sum(font.measure(t) + 26 for t, _ in defs) + 8 * (len(defs) - 1) > avail:
            defs = variants[1]
        by = ey + 4
        bx = x0
        for label, action in defs:
            w = font.measure(label) + 26
            fg = C["error"] if action == "delete" else C["text"]
            _rr(cv, bx, by, bx + w, by + 28, 8,
                fill="#2a2a2a", outline=C["border"], width=1)
            cv.create_text(bx + w / 2, by + 14, text=label, fill=fg,
                           font=font, anchor="center")
            if not (action == "retry" and retrying):
                hits.append((bx, by, bx + w, by + 28, action))
            bx += w + 8
        ey += self._HIST_ACTIONS_H

        # Metadata footer: Created / Duration / Words / Language.
        text = item.get("refined_text") or item.get("transcribed_text") or ""
        lang = ""
        if self._config is not None:
            lang = (getattr(self._config, "language", "en") or "").lower()
        cols = [
            ("CREATED", self._hist_created_label(entry.get("dt"))),
            ("DURATION", self._fmt_clock(duration) if path else "-"),
            ("WORDS", str(len(text.split()))),
            ("LANGUAGE", self._LANG_NAMES.get(lang, lang.upper() or "Auto")),
        ]
        fy = ey + 8
        col_w = max((width - x0 - 20) / len(cols), 60)
        for i, (lab, val) in enumerate(cols):
            cx = x0 + i * col_w
            cv.create_text(cx, fy, text=lab, fill=C["subtext"],
                           font=("Segoe UI", 7, "bold"), anchor="nw")
            cv.create_text(cx, fy + 13, text=val, fill=C["text"],
                           font=("Segoe UI", 8), anchor="nw")

    # ── History audio playback ────────────────────────────────────────────────

    def _toggle_history_play(self, entry: dict) -> None:
        key = entry["key"]
        if self._play_key == key:
            self._stop_history_playback()
            return
        self._stop_history_playback()
        self._stop_feedback_play()
        path = self._audio_path_for(entry["item"])
        if not path:
            return
        duration, _peaks = self._wave_info(path)
        try:
            import winsound
            winsound.PlaySound(
                path, winsound.SND_FILENAME | winsound.SND_ASYNC
                | winsound.SND_NODEFAULT)
        except Exception as e:
            print(f"[History] Playback failed: {e}")
            return
        self._play_key = key
        self._play_started = time.monotonic()
        self._play_duration = max(duration, 0.05)
        self._play_filled = 0
        refs = self._player_refs
        if refs and refs.get("key") == key and refs.get("media") is not None:
            photo = self._media_photo("stop", self._row_bg(entry["index"]))
            if photo is not None:
                try:
                    self._hist_cv.itemconfigure(refs["media"], image=photo)
                    self._hist_icon_refs.append(photo)
                except tk.TclError:
                    pass
        try:
            self._play_job = self._root.after(50, self._tick_history_play)
        except tk.TclError:
            self._play_job = None

    def _stop_history_playback(self, *, redraw: bool = True) -> None:
        job = self._play_job
        self._play_job = None
        if job is not None:
            try:
                self._root.after_cancel(job)
            except tk.TclError:
                pass
        if self._play_key is None:
            return
        try:
            import winsound
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass
        key, self._play_key = self._play_key, None
        self._play_filled = 0
        refs = self._player_refs
        if redraw and refs and refs.get("key") == key:
            cv = self._hist_cv
            try:
                for bar in refs["bars"]:
                    cv.itemconfigure(bar, fill=self._WAVE_GREY)
                cv.itemconfigure(
                    refs["time"],
                    text=f"0:00 / {self._fmt_clock(refs['duration'])}")
                if refs.get("media") is not None:
                    photo = self._media_photo("play",
                                              self._row_bg(refs["index"]))
                    if photo is not None:
                        cv.itemconfigure(refs["media"], image=photo)
                        self._hist_icon_refs.append(photo)
            except tk.TclError:
                pass

    def _tick_history_play(self) -> None:
        self._play_job = None
        if self._play_key is None:
            return
        elapsed = time.monotonic() - self._play_started
        frac = min(elapsed / self._play_duration, 1.0)
        refs = self._player_refs
        cv = getattr(self, "_hist_cv", None)
        if refs and cv is not None and refs.get("key") == self._play_key:
            bars = refs["bars"]
            fill_to = int(frac * len(bars) + 0.5)
            try:
                if fill_to > self._play_filled:
                    for bar in bars[self._play_filled:fill_to]:
                        cv.itemconfigure(bar, fill=C["accent"])
                self._play_filled = fill_to
                cv.itemconfigure(
                    refs["time"],
                    text=f"{self._fmt_clock(min(elapsed, self._play_duration))}"
                         f" / {self._fmt_clock(self._play_duration)}")
            except tk.TclError:
                pass
        if frac >= 1.0:
            self._stop_history_playback()
            return
        try:
            self._play_job = self._root.after(50, self._tick_history_play)
        except tk.TclError:
            self._play_job = None

    # ── History actions: retry / download ─────────────────────────────────────

    def _retry_history_item(self, entry: dict) -> None:
        key, item = entry["key"], entry["item"]
        if (key in self._hist_retry_keys or self._retranscribe is None
                or self._db is None):
            return
        path = self._audio_path_for(item)
        if not path:
            return
        self._hist_retry_keys.add(key)
        self._render_history()

        current = item.get("refined_text") or item.get("transcribed_text") or ""

        def _worker():
            new_text = ""
            try:
                import audio_store
                audio, rate = audio_store.read(path)
                new_text = (self._retranscribe(audio, rate, current)
                            or "").strip()
            except Exception as exc:
                print(f"[History] Retry transcription failed: {exc}")

            def _done():
                self._hist_retry_keys.discard(key)
                old = item.get("refined_text") \
                    or item.get("transcribed_text") or ""
                if new_text and (new_text != old or item.get("refined_text")):
                    try:
                        self._db.update_transcription(item, new_text)
                    except Exception as exc:
                        print(f"[History] Update failed: {exc}")
                    item["transcribed_text"] = new_text
                    item.pop("refined_text", None)
                    # Text is part of a local row's key — carry the expansion
                    # over so the row doesn't snap shut on completion.
                    new_key = self._history_item_key(item)
                    if self._hist_expanded_key == key:
                        self._hist_expanded_key = new_key
                    if self._hist_confirm_key == key:
                        self._hist_confirm_key = new_key
                    self._history_fingerprint = \
                        self._history_items_fingerprint(self._hist_all)
                self._render_history()

            self._ui_after(0, _done)

        threading.Thread(target=_worker, daemon=True,
                         name="history-retry").start()

    def _download_transcript(self, entry: dict) -> None:
        item = entry["item"]
        text = item.get("refined_text") or item.get("transcribed_text") or ""
        dt = entry.get("dt")
        stamp = dt.strftime("%Y-%m-%d %H.%M") if dt else "transcript"
        from tkinter import filedialog
        try:
            path = filedialog.asksaveasfilename(
                parent=self._root, defaultextension=".txt",
                initialfile=f"{brand.PRODUCT_NAME} {stamp}.txt",
                filetypes=[("Text file", "*.txt"), ("All files", "*.*")])
        except tk.TclError:
            return
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except Exception as exc:
            print(f"[History] Transcript save failed: {exc}")

    def _confirm_clear_history(self) -> None:
        self._cancel_smooth_scroll(self._hist_cv)
        self._hist_clear_confirm = True
        cv = self._hist_cv
        cv.delete("all")
        cv.yview_moveto(0)
        cv.configure(scrollregion=(0, 0, max(cv.winfo_width(), 1), 140))
        cv.create_text(14, 14, text="Delete all history?", fill=C["text"],
                       font=("Segoe UI", 10), anchor="nw")
        cv.create_text(
            14, 37,
            text="Deleted here now, and from your other PCs with Cloud Sync.",
            fill=C["subtext"], font=("Segoe UI", 8), anchor="nw",
            width=max(cv.winfo_width() - 28, 120))
        _rr(cv, 14, 76, 126, 108, 8, fill=C["error"], outline="")
        cv.create_text(70, 92, text="Yes, delete all", fill=C["bg"],
                       font=("Segoe UI", 9, "bold"), anchor="center")
        _rr(cv, 136, 76, 210, 108, 8, fill=C["surface_hover"], outline="")
        cv.create_text(173, 92, text="Cancel", fill=C["subtext"],
                       font=("Segoe UI", 9), anchor="center")

    def _clear_history(self) -> None:
        self._hist_clear_confirm = False
        self._hist_all = []
        self._history_fingerprint = ()
        self._hist_set_placeholder("No transcriptions yet.")

        def _worker():
            if self._db:
                try:
                    self._db.clear_history()
                except Exception as exc:
                    print(f"[History] Clear failed: {exc}")

        threading.Thread(target=_worker, daemon=True, name="history-clear").start()

    # ── Settings tab ─────────────────────────────────────────────────────────

    # ── Card helpers shared by Settings and Learning ─────────────────────────

    def _page_section(self, parent, icon: str, title: str,
                      top: int = 16) -> tk.Frame:
        """A spaced-caps section header with its glyph. Returns the row."""
        row = tk.Frame(parent, bg=C["bg"])
        row.pack(fill="x", padx=22, pady=(top, 6))
        try:
            ph = ui_render.icon_glyph(row, icon, 19, C["accent"], bg=C["bg"])
        except Exception:
            ph = None
        if ph is not None:
            tk.Label(row, image=ph, bg=C["bg"]).pack(side="left", padx=(0, 7))
        tk.Label(row, text=" ".join(title.upper()),
                 fg=C["subtext"], bg=C["bg"],
                 font=("Segoe UI", 7, "bold"), anchor="w").pack(side="left")
        return row

    def _card_glyph(self, row, icon: str, bg=None) -> None:
        """Pack a glyph on the left of a card row. Silently absent if PIL or
        the glyph is unavailable. 26px reads at a glance without changing the
        row height: the two stacked text lines beside it are taller either way."""
        try:
            ph = ui_render.icon_glyph(row, icon, 26, C["accent"],
                                      bg=bg or C["surface"])
        except Exception:
            ph = None
        if ph is not None:
            tk.Label(row, image=ph, bg=bg or C["surface"]).pack(
                side="left", padx=(0, 10), anchor="n", pady=(1, 0))

    def _toggle_card(self, parent, key: str, title: str, subtext: str,
                     default: bool, icon: str = ""):
        """A card with a title, a description and a toggle bound to config."""
        cfg = self._config
        card = self._card(parent, margin=(0, 4))
        row = tk.Frame(card, bg=C["surface"]); row.pack(fill="x")
        cur = bool(getattr(cfg, key, default) if cfg else default)
        var = tk.BooleanVar(value=cur)

        def _toggle(v: bool, _k=key, _v=var):
            _v.set(v)
            if self._on_settings_change:
                self._on_settings_change(_k, v)
            if _k in ("live_inject", "live_captions"):
                self._enforce_live_exclusive(_k, v)
        pill = TogglePill(row, value=cur, bg=C["surface"], command=_toggle)
        pill.pack(side="right")
        self._setting_pills[key] = pill
        self._setting_vars[key] = var
        if icon:
            self._card_glyph(row, icon)
        col = tk.Frame(row, bg=C["surface"]); col.pack(side="left", fill="x", expand=True)
        tk.Label(col, text=title, fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 9), anchor="w").pack(anchor="w")
        desc = tk.Label(col, text=subtext, fg=C["subtext"], bg=C["surface"],
                        font=("Segoe UI", 8), anchor="w", justify="left",
                        wraplength=260)
        desc.pack(fill="x")
        self._autowrap(desc)
        self._register_search_setting(title, subtext, key)
        return var

    def _build_start_priority(self, card, enabled_var) -> None:
        """The Start with Windows card's slider: where the app sits in the
        sign-in queue. Hidden while Start with Windows is off, where it means nothing;
        the toggle that brings it back is on the same card."""
        import startup_order
        from stop_slider import StopSlider
        cfg = self._config
        current = startup_order.clamp(
            getattr(cfg, "startup_priority", startup_order.DEFAULT_STOP))
        box = tk.Frame(card, bg=C["surface"])
        title = "Start priority"
        tk.Label(box, text=title, fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 9), anchor="w").pack(anchor="w", pady=(10, 4))

        def _caption_for(stop: int) -> str:
            return startup_order.STOPS[stop].caption

        def _preview(stop: int) -> None:
            caption.configure(text=_caption_for(stop))

        def _commit(stop: int) -> None:
            if self._on_settings_change:
                self._on_settings_change("startup_priority", stop)

        slider = StopSlider(
            box, [s.label for s in startup_order.STOPS], current,
            startup_order.DEFAULT_STOP, C, C["surface"],
            on_preview=_preview, on_commit=_commit)
        slider.pack(fill="x")
        caption = tk.Label(box, text=_caption_for(current), fg=C["subtext"],
                           bg=C["surface"], font=("Segoe UI", 8), anchor="w",
                           justify="left")
        caption.pack(fill="x")
        self._autowrap(caption)
        self._register_search_setting(
            title, "When the app starts at sign-in, compared with Teams and other apps.",
            "startup_priority")

        def _sync(*_a) -> None:
            try:
                if enabled_var.get():
                    box.pack(fill="x")
                else:
                    box.pack_forget()
            except tk.TclError:
                pass

        enabled_var.trace_add("write", _sync)
        _sync()

    def _link_card(self, parent, kind: str, title: str, subtext: str,
                   icon: str) -> None:
        """A card that opens a full page. The whole row is the hit target, and
        it carries a live count so the page's contents are visible without
        opening it."""
        card = self._card(parent, margin=(0, 4))
        row = tk.Frame(card, bg=C["surface"])
        row.pack(fill="x")
        self._card_glyph(row, icon)

        chev = tk.Label(row, text="›", fg=C["subtext"], bg=C["surface"],
                        font=("Segoe UI", 13))
        chev.pack(side="right", padx=(8, 0))
        count = tk.Label(row, text="", fg=C["subtext"], bg=C["surface"],
                         font=("Segoe UI", 8))
        count.pack(side="right")
        self._lib_count_labels[kind] = count

        col = tk.Frame(row, bg=C["surface"])
        col.pack(side="left", fill="x", expand=True)
        tk.Label(col, text=title, fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 9), anchor="w").pack(anchor="w")
        desc = tk.Label(col, text=subtext, fg=C["subtext"], bg=C["surface"],
                        font=("Segoe UI", 8), anchor="w", justify="left",
                        wraplength=260)
        desc.pack(fill="x")
        self._autowrap(desc)

        def _open(_e=None):
            self._switch_dash_tab(kind)

        for w in (card, row, col, chev, count) + tuple(col.winfo_children()):
            w.configure(cursor="hand2")
            w.bind("<Button-1>", _open)

        # A link card opens a full page, so the universal search treats it as a
        # page jump rather than a setting to filter.
        cat = getattr(self, "_search_catalogue", None)
        if cat is not None:
            cat.append({"kind": "page", "title": title, "subtext": subtext,
                        "keywords": kind, "location": "",
                        "target": ("tab", kind)})

    def _register_page_search(self, name: str, placeholder: str,
                              filter_fn) -> None:
        """Register a page's own filter so the one top bar can drive it in
        filter mode. Lazily creates the map so a page built in isolation (a
        test) doesn't need the whole dashboard."""
        if not hasattr(self, "_page_search"):
            self._page_search = {}
        self._page_search[name] = {"placeholder": placeholder,
                                   "filter": filter_fn}

    def _register_search_setting(self, title: str, subtext: str,
                                 key: str = "") -> None:
        """Add a toggle/dropdown setting to the universal-search catalogue.
        `_cat_location` names the tab currently being built, so a Learning
        toggle lands there and a Settings one in Settings."""
        cat = getattr(self, "_search_catalogue", None)
        if cat is None or not title:
            return
        loc, tab = getattr(self, "_cat_location", ("Settings", "settings"))
        cat.append({"kind": "setting", "title": title, "subtext": subtext,
                    "keywords": (key or "").replace("_", " "),
                    "location": loc, "target": ("setting", tab, title)})

    # ── Learning tab ─────────────────────────────────────────────────────────

    def _build_learning_tab(self, parent: tk.Frame) -> None:
        """Everything the app knows about how YOU talk: the words you taught
        it, the snippets you expand, and the phrases it picked up by itself.
        These were three rows halfway down Settings, which is not where anyone
        looks for them. Each card still opens the same full page, and that
        page's Back returns here."""
        self._cat_location = ("Learning", "learning")
        self._setting_pills = getattr(self, "_setting_pills", {})
        self._setting_vars = getattr(self, "_setting_vars", {})
        self._learning_cv = ScrollPane(parent, bg=C["bg"], stepper=self._scroll_step)
        cv = self._learning_cv
        sb = ModernScrollbar(
            parent, command=lambda *a: self._scrollbar_command(cv, *a))
        cv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        body = cv.content

        self._page_section(body, "book", "Your words", top=6)
        self._link_card(body, "vocabulary", "Custom Vocabulary",
                        "Names and jargon it should always get right.", "book")
        self._link_card(body, "snippets", "Snippets",
                        "A short phrase expands into a block of text.",
                        "wand")
        self._build_work_card(body)

        self._page_section(body, "brain", "Learned from you")
        self._link_card(body, "phrases", "Phrases You Say Often",
                        "Picked up automatically from your own dictation.",
                        "brain")
        self._toggle_card(body, "learned_phrases", "Learn My Phrases",
                          "Learns phrases you repeat and uses them to fix ones "
                          "it mishears.",
                          True, icon="mic")

        self._build_voice_training(body)

    def _build_work_card(self, parent: tk.Frame) -> None:
        """Your Work: the jobs the user ticks (job_vocab.PACKS) and what they
        do in their own words. Ticked jobs give Echo that work's words; the
        line is handed to the AI accuracy check. Saves on every tick and as
        the line is typed (debounced, flushed on leaving the box)."""
        import job_vocab
        cfg = self._config
        card = self._card(parent, margin=(0, 4))
        row = tk.Frame(card, bg=C["surface"]); row.pack(fill="x")
        self._card_glyph(row, "person")
        col = tk.Frame(row, bg=C["surface"]); col.pack(side="left", fill="x", expand=True)
        title = "Your Work"
        sub = "Tick what you do and Echo gets that work's words right."
        tk.Label(col, text=title, fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 9), anchor="w").pack(anchor="w")
        desc = tk.Label(col, text=sub, fg=C["subtext"], bg=C["surface"],
                        font=("Segoe UI", 8), anchor="w", justify="left",
                        wraplength=260)
        desc.pack(fill="x")
        self._autowrap(desc)
        self._register_search_setting(title, sub, "work_roles")

        email = self._account_email()
        picked = set(job_vocab.effective_roles(cfg, email)) if cfg else set()
        grid = tk.Frame(card, bg=C["surface"])
        grid.pack(fill="x", pady=(10, 2))
        grid.columnconfigure(0, weight=1, uniform="work")
        grid.columnconfigure(1, weight=1, uniform="work")
        self._work_ticks = {}

        def _save() -> None:
            roles = [r for r in job_vocab.ROLE_IDS if r in picked]
            if self._on_settings_change:
                self._on_settings_change("work_roles", job_vocab.with_mine(
                    cfg, "work_roles", self._account_email(),
                    roles or [job_vocab.NONE_CHOSEN]))

        def _paint(rid: str) -> None:
            box = self._work_ticks.get(rid)
            if box is None:
                return
            on = rid in picked
            box.delete("all")
            fill = ui_render._mix(C["surface"], C["success"], 0.15) if on else C["input_bg"]
            ph = ui_render.round_rect(box, 22, 22, 6, fill,
                                      "" if on else C["border"], 1, C["surface"])
            if ph is not None:
                box.create_image(0, 0, image=ph, anchor="nw")
                box._ph = ph
            if on:
                mark = ui_render.icon_glyph(box, "check", 14, C["success"], bg=fill)
                if mark is not None:
                    box.create_image(11, 11, image=mark, anchor="center")
                    box._mark = mark

        def _reload(_e=None) -> None:
            """Re-read the signed-in account's choice. The card can be built
            before a saved session is restored, so the account it was built
            for is not necessarily the one using it (review 2026-11-20)."""
            nonlocal email
            email = self._account_email()
            picked.clear()
            picked.update(job_vocab.effective_roles(cfg, email) if cfg else ())
            for r in job_vocab.ROLE_IDS:
                _paint(r)
            if "var" in state:
                cur = str(job_vocab._mine(cfg, "work_description", email) or "")
                if cur != state["saved"] and self._root.focus_get() is not state.get("entry"):
                    state["saved"] = cur
                    state["var"].set(cur)

        def _flip(rid: str) -> None:
            if email != self._account_email():
                _reload()
            if rid in picked:
                picked.discard(rid)
            else:
                picked.add(rid)
            _paint(rid)
            _save()

        for i, rid in enumerate(job_vocab.ROLE_IDS):
            cell = tk.Frame(grid, bg=C["surface"], cursor="hand2")
            cell.grid(row=i // 2, column=i % 2, sticky="ew", padx=(0, 6), pady=3)
            box = tk.Canvas(cell, width=22, height=22, bg=C["surface"],
                            highlightthickness=0, bd=0, cursor="hand2")
            box.pack(side="left")
            self._work_ticks[rid] = box
            lbl = tk.Label(cell, text=job_vocab.label(rid), fg=C["text"],
                           bg=C["surface"], font=("Segoe UI", 8), anchor="w",
                           cursor="hand2")
            lbl.pack(side="left", padx=(7, 0), fill="x", expand=True)
            for w in (cell, box, lbl):
                w.bind("<Button-1>", lambda _e, r=rid: _flip(r))
            _paint(rid)

        tk.Label(card, text="What do you do? (optional)", fg=C["subtext"],
                 bg=C["surface"], font=("Segoe UI", 8), anchor="w").pack(
                     fill="x", pady=(10, 3))
        var = tk.StringVar(value=str(job_vocab._mine(cfg, "work_description", email) or "")
                           if cfg else "")
        # The frame carries the outline and the inner padding (tk.Entry has
        # none of its own, so the text sat against the edge).
        well = tk.Frame(card, bg=C["input_bg"], highlightthickness=1,
                        highlightbackground=C["border"], highlightcolor=C["accent"])
        well.pack(fill="x")
        entry = tk.Entry(well, textvariable=var, bg=C["input_bg"], fg=C["text"],
                         insertbackground=C["text"], relief="flat", bd=0,
                         font=("Segoe UI", 9), highlightthickness=0)
        entry.pack(fill="x", padx=9, pady=6)
        entry.bind("<FocusIn>", lambda _e: well.configure(
            highlightbackground=C["accent"]), add="+")
        entry.bind("<FocusOut>", lambda _e: well.configure(
            highlightbackground=C["border"]), add="+")
        self._work_entry = entry
        state = {"job": None, "saved": var.get(), "var": var, "entry": entry}
        # Each time Learning is shown, the card shows the signed-in account.
        card.bind("<Map>", _reload, add="+")

        def _commit(_e=None) -> None:
            if state["job"] is not None:
                try:
                    entry.after_cancel(state["job"])
                except (tk.TclError, ValueError):
                    pass
                state["job"] = None
            text = " ".join(var.get().split())[:300]
            if text == state["saved"]:
                return
            state["saved"] = text
            if self._on_settings_change:
                self._on_settings_change("work_description", job_vocab.with_mine(
                    cfg, "work_description", self._account_email(), text))

        def _typed(_e=None) -> None:
            if state["job"] is not None:
                try:
                    entry.after_cancel(state["job"])
                except (tk.TclError, ValueError):
                    pass
            state["job"] = entry.after(700, _commit)

        entry.bind("<KeyRelease>", _typed)
        entry.bind("<FocusOut>", _commit, add="+")
        entry.bind("<Destroy>", _commit, add="+")

    def _build_voice_training(self, parent: tk.Frame) -> None:
        """Voice Training, closing the Learning tab.

        It lived under Account in Settings until this pass. Learning is where
        it belongs: every other card on this tab is something the app knows
        about how this person talks, and this is the one that decides whether
        any of it leaves the machine. The handlers address these widgets by
        attribute (set_voice_training_state, _on_voice_training_toggle,
        _on_voice_backfill), so moving the block needed no rewiring."""
        self._page_section(parent, "mic", "Voice Training")
        vt_card = self._card(parent, margin=(0, 4))

        vt_row = tk.Frame(vt_card, bg=C["surface"]); vt_row.pack(fill="x")
        self._card_glyph(vt_row, "mic")

        # Starts OFF and disabled: the real answer lives on the account and
        # arrives from the server a moment later. Showing "off" before we know
        # is honest; showing "on" would not be.
        self._voice_pill = TogglePill(vt_row, value=False, bg=C["surface"],
                                      command=self._on_voice_training_toggle)
        self._voice_pill.pack(side="right")

        vt_col = tk.Frame(vt_row, bg=C["surface"])
        vt_col.pack(side="left", fill="x", expand=True)
        _vt_title = "Train my voice for BrightLink Notetaker"
        tk.Label(vt_col, text=_vt_title,
                 fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 9), anchor="w").pack(anchor="w")
        # One line. The privacy fact is not lost — the status line below says
        # it in both states ("Off. Your dictation audio never leaves this
        # computer."), which is where someone deciding will actually look.
        _vt_desc_text = "Lets BrightLink Notetaker recognise your voice in meetings."
        vt_desc = tk.Label(
            vt_col, text=_vt_desc_text,
            fg=C["subtext"], bg=C["surface"], font=("Segoe UI", 8),
            anchor="w", justify="left", wraplength=260)
        vt_desc.pack(fill="x")
        self._autowrap(vt_desc)
        self._register_search_setting(_vt_title, _vt_desc_text,
                                      "voice training transcribe")

        # Status and button on SEPARATE rows. Side by side they need the
        # status sentence and the button label to fit one ~290px card between
        # them, which they never did — the button ran off the right edge and
        # its label was cut in half ("Import my past"). Stacked, both are
        # whole at any window width, and the status can wrap like every other
        # description on this page.
        vt_actions = tk.Frame(vt_card, bg=C["surface"])
        vt_actions.pack(fill="x", pady=(8, 0))
        self._voice_status = tk.Label(vt_actions, text="Checking…",
                                      fg=C["subtext"], bg=C["surface"],
                                      font=("Segoe UI", 8), anchor="w",
                                      justify="left")
        self._voice_status.pack(fill="x")
        self._autowrap(self._voice_status)

        vt_btn_row = tk.Frame(vt_card, bg=C["surface"])
        vt_btn_row.pack(fill="x", pady=(8, 0))
        self._voice_import_btn = self._surface_btn(
            vt_btn_row, "Import my past dictations", self._on_voice_backfill)
        self._voice_import_btn.pack(side="right")

    def _build_settings_tab(self, parent: tk.Frame) -> None:
        # Scrollable container — ScrollPane, not a Canvas: cards are child
        # HWNDs and canvas blit-scroll is what minted the ghost duplicates.
        self._settings_cv = ScrollPane(parent, bg=C["bg"], stepper=self._scroll_step)
        self._settings_sb = ModernScrollbar(
            parent, command=lambda *a: self._scrollbar_command(
                self._settings_cv, *a))
        self._settings_cv.configure(yscrollcommand=self._settings_sb.set)
        # Search sits ABOVE the scroll area (packed first, so it takes the top
        # strip) — a settings page this long is unusable if the search scrolls
        # away with the content. Same shared control as History and the
        # vocabulary / snippet pages.
        self._cat_location = ("Settings", "settings")
        self._settings_query = ""
        self._settings_rows = []
        self._settings_sections = set()
        # No inline search bar: the one top bar is the settings search here.
        self._settings_search = None
        self._register_page_search("settings", "Search settings…",
                                   self._apply_settings_search)
        self._settings_sb.pack(side="right", fill="y")
        self._settings_cv.pack(side="left", fill="both", expand=True)

        # Shadow parent so all existing code below writes into the scrollable frame
        parent = self._settings_cv.content
        cfg = self._config
        # Learning builds first and registers its own toggle here too.
        self._setting_pills = getattr(self, "_setting_pills", {})
        self._setting_vars = getattr(self, "_setting_vars", {})

        # ── Section + iconed toggle-card helpers ─────────────────────────────
        def _section(icon: str, title: str) -> None:
            row = self._page_section(parent, icon, title)
            # Registered so the search filter knows which slaves are headers
            # (everything else between two headers belongs to the first).
            self._settings_sections.add(str(row))
            # A section name is a searchable jump too: filtering Settings to it
            # shows every card under it.
            cat = getattr(self, "_search_catalogue", None)
            if cat is not None:
                cat.append({"kind": "setting", "title": title,
                            "subtext": f"{title} settings.", "keywords": "",
                            "location": "Settings",
                            "target": ("setting", "settings", title)})

        def _card_icon(row, icon: str, bg=None):
            self._card_glyph(row, icon, bg)

        def _toggle_card(key: str, title: str, subtext: str, default: bool,
                         icon: str = ""):
            return self._toggle_card(parent, key, title, subtext, default, icon)

        # ── Updates — deliberately first in Settings ─────────────────────────
        # ONE compact card carries everything update-related: the check link,
        # version + status sharing a single line, and (only when an update
        # exists) an Update Now button. The old separate banner card below
        # duplicated the same message and doubled the vertical space.
        ver_card = self._card(parent, margin=(0, 4), inner_pad=(18, 10))
        ver_header = tk.Frame(ver_card, bg=C["surface"])
        ver_header.pack(fill="x")
        _card_icon(ver_header, "update")
        tk.Label(ver_header, text="Updates",
                 fg=C["subtext"], bg=C["surface"],
                 font=("Segoe UI", 9), anchor="w").pack(
                     side="left", fill="x", expand=True)

        self._update_check_btn = tk.Label(
            ver_header, text="Check for Updates",
            fg=C["accent"], bg=C["surface"],
            font=("Segoe UI", 9), cursor="hand2", anchor="e",
        )
        self._update_check_btn.pack(side="right")

        ver_row = tk.Frame(ver_card, bg=C["surface"])
        ver_row.pack(fill="x", pady=(3, 0))
        ver_lbl_text = f"Version {self._version}" if self._version else brand.PRODUCT_NAME
        tk.Label(ver_row, text=ver_lbl_text,
                 fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 10), anchor="w").pack(side="left")

        # Status lives on the version line; long messages wrap in place
        # (autowrap) instead of claiming a permanent extra row.
        self._update_status_lbl = tk.Label(
            ver_row, text="", fg=C["success"], bg=C["surface"],
            font=("Segoe UI", 9), anchor="w", justify="left",
        )
        self._update_status_lbl.pack(side="left", fill="x", expand=True,
                                     padx=(10, 0))
        self._autowrap(self._update_status_lbl)

        def _show_update_status(text, colour):
            self._update_status_lbl.configure(text=text, fg=colour)

        def _restore_check_btn():
            self._update_check_btn.configure(
                text="Check for Updates", fg=C["accent"], cursor="hand2")
            self._update_check_btn.bind("<Button-1>", _check_now)

        def _check_now(_e=None):
            self._update_check_btn.configure(text="Checking...", fg=C["subtext"], cursor="")
            self._update_check_btn.unbind("<Button-1>")
            _show_update_status("", C["subtext"])

            def _check_worker():
                from updater import get_latest_release, is_newer
                info = get_latest_release()

                def _apply():
                    if info is None:
                        _show_update_status(
                            "Check failed. No connection?", C["subtext"])
                        _restore_check_btn()
                    elif is_newer(info["version"], self._version):
                        # show_update_banner writes the status line itself.
                        _restore_check_btn()
                        self.show_update_banner(info["version"], info["download_url"])
                    else:
                        _show_update_status("You're up to date ✓", C["success"])
                        _restore_check_btn()
                self._ui_after(0, _apply)

            threading.Thread(target=_check_worker, daemon=True,
                             name="manual-update-check").start()

        self._do_update_check = _check_now
        self._update_check_btn.bind("<Button-1>", _check_now)
        self._update_check_btn.bind("<Enter>",
            lambda _e: self._update_check_btn.configure(fg=C["accent_hover"]))
        self._update_check_btn.bind("<Leave>",
            lambda _e: self._update_check_btn.configure(fg=C["accent"]))

        # Packed on demand by show_update_banner; holds the Update Now button.
        self._ver_update_row = tk.Frame(ver_card, bg=C["surface"])

        # Packed by _poll_update_progress while an update runs: the measured
        # bar and one line under it (updater.update_progress).
        from progress_bar import ProgressBar
        self._update_progress_row = tk.Frame(ver_card, bg=C["surface"])
        self._update_bar = ProgressBar(self._update_progress_row, fill=C["accent"],
                                       track=C["border"], bg=C["surface"])
        self._update_bar.pack(fill="x")
        self._update_progress_lbl = tk.Label(
            self._update_progress_row, text="", fg=C["subtext"], bg=C["surface"],
            font=("Segoe UI", 9), anchor="w", justify="left")
        self._update_progress_lbl.pack(fill="x", pady=(4, 0))
        # The full download line is wider than the card at 150% scaling.
        self._autowrap(self._update_progress_lbl)
        self._update_progress_shown = False

        _start_var = _toggle_card("start_with_windows", "Start with Windows",
                                  "Opens the app when you sign in to Windows.",
                                  True, icon="zap")
        self._build_start_priority(
            self._setting_pills["start_with_windows"].master.master, _start_var)

        # ── Microphone ────────────────────────────────────────────────────────
        _section("mic", "Microphone")
        mic_card = self._card(parent, margin=(0, 4))

        # Deduplicate by name, then sort: real mics first, virtual/system last
        def _mic_rank(d):
            n = d["name"].lower()
            if any(x in n for x in ["stereo mix", "sound mapper", "primary sound",
                                     "what u hear", "wave out", "pc speaker"]):
                return 2
            if any(x in n for x in ["microphone", "mic", "headset", "webcam",
                                     "logi", "jabra", "yeti", "rode", "shure",
                                     "usb audio", "array"]):
                return 0
            return 1

        _AUTO_PREFIX = "Auto-detect"
        unique_devs = []
        current_mic = ((cfg.input_device or "") if cfg else "").strip()
        # "" and "auto" both mean auto-detect ("" is the pre-auto default and
        # legacy "Default" selections; the recorder treats them identically).
        _auto_selected = current_mic.lower() in ("", "auto", "default")
        mic_var = tk.StringVar(
            value=_AUTO_PREFIX if _auto_selected else current_mic)

        mic_menu = Dropdown(mic_card, mic_var, [_AUTO_PREFIX],
                            bg=C["surface_hover"], font=("Segoe UI", 9))
        mic_menu.pack(fill="x", pady=(4, 0))

        # Caption under the dropdown: the button truncates long device names,
        # so this line shows the FULL name auto-detect resolved to (or flags a
        # pinned choice). Tracks selection changes via the var trace.
        _best_auto = [""]
        _mic_caption = tk.Label(mic_card, text="", fg=C["subtext"],
                                bg=C["surface"], font=("Segoe UI", 8),
                                anchor="w", justify="left")
        _mic_caption.pack(fill="x", pady=(3, 0))
        self._autowrap(_mic_caption)

        def _update_mic_caption(*_a):
            try:
                sel = mic_var.get()
                if sel.startswith(_AUTO_PREFIX) or sel == "Default":
                    name = _best_auto[0]
                    _mic_caption.configure(
                        text=(f"Best microphone right now:  {name}" if name
                              else "Picks the best available microphone "
                                   "automatically and follows device changes"))
                else:
                    _mic_caption.configure(
                        text="Pinned to this device. Choose Auto-detect to "
                             "switch automatically.")
            except tk.TclError:
                pass

        mic_var.trace_add("write", _update_mic_caption)
        _update_mic_caption()

        # Applying the choice lives here now, not on a Save button at the foot
        # of the page. `_populate_mic_menu` sets this var itself while the
        # device list is still loading, so the first write (and any write that
        # only relabels "Auto-detect (…)" as the resolved device changes) must
        # NOT be reported to the user as a change they made — `_mic_applied`
        # holds the last value actually pushed, and a no-op write is silent.
        self._mic_status = tk.Label(mic_card, text="", fg=C["success"],
                                    bg=C["surface"], font=("Segoe UI", 8),
                                    anchor="w")
        self._mic_status.pack(fill="x")

        def _mic_value(sel: str) -> str:
            return ("auto" if sel.startswith(_AUTO_PREFIX) or sel == "Default"
                    else sel)

        _mic_applied = [_mic_value(mic_var.get())]
        _mic_status_job = [None]
        # Set true once _populate_mic_menu has finished seeding the control.
        # Every write before that is the app filling the dropdown in — applying
        # or announcing those would save a device the user never chose (and a
        # pinned mic that has since been unplugged would silently rewrite the
        # config to auto). A flag, not a "first write" counter: when no devices
        # enumerate at all, the counter version would swallow the user's first
        # real change instead.
        self._mic_menu_ready = False

        def _apply_mic(*_a):
            try:
                value = _mic_value(mic_var.get())
            except tk.TclError:
                return
            if value == _mic_applied[0]:
                return
            _mic_applied[0] = value
            if not self._mic_menu_ready:
                return
            if self._on_settings_change:
                self._on_settings_change("input_device", value)
            try:
                self._mic_status.configure(text="Saved ✓")
                if _mic_status_job[0]:
                    self._root.after_cancel(_mic_status_job[0])
                _mic_status_job[0] = self._root.after(
                    3000, lambda: self._mic_status.configure(text=""))
            except (tk.TclError, AttributeError):
                pass

        mic_var.trace_add("write", _apply_mic)

        def _populate_mic_menu(devs):
            try:
                seen_names: set = set()
                for d in devs:
                    if d["name"] not in seen_names:
                        seen_names.add(d["name"])
                        unique_devs.append(d)
                unique_devs.sort(key=_mic_rank)
                # Show which device auto-detect resolves to right now, like
                # "Auto-detect (Microphone Array…)", so the choice is never a
                # black box.
                auto_label = _AUTO_PREFIX
                if self._recorder is not None and hasattr(
                        self._recorder, "pick_best_input_name"):
                    try:
                        best = self._recorder.pick_best_input_name(unique_devs)
                    except Exception:
                        best = ""
                    if best:
                        _best_auto[0] = best
                        short = best if len(best) <= 30 else best[:27] + "…"
                        auto_label = f"{_AUTO_PREFIX} ({short})"
                options = [auto_label] + [d["name"] for d in unique_devs]
                mic_menu.set_values(options)

                if not _auto_selected and current_mic in options:
                    mic_var.set(current_mic)
                else:
                    # Auto-detect is the default: pick the best available mic
                    # and keep following device changes. A pinned device stops
                    # being right the moment the user plugs in a headset.
                    mic_var.set(auto_label)
                print(f"[Settings] Mic menu populated with {len(options)} option(s)")
            except Exception as e:
                import traceback
                print(f"[Settings] _populate_mic_menu FAILED: {e}")
                traceback.print_exc()
            finally:
                # From here every write to mic_var is the user picking a
                # device, so it applies live. In `finally` because a failed
                # populate must still leave the control usable rather than
                # permanently ignoring the user.
                self._mic_menu_ready = True

        # Enumerate on a daemon thread (avoids a 200-500ms block on machines with
        # many audio/Bluetooth devices), but hand the result back via a MAIN-THREAD
        # poller. Calling .after() directly from the worker races the mainloop
        # startup and raises "main thread is not in main loop", which silently
        # dropped the update — the menu stayed stuck on "Default". Scheduling the
        # poller from the main thread here is always safe.
        _mic_devs: list = []
        _mic_done = [False]

        def _enumerate_worker():
            try:
                devs = self._get_input_devices() if self._get_input_devices else []
            except Exception as e:
                print(f"[Settings] Mic enumeration failed: {e}")
                devs = []
            _mic_devs.extend(devs)
            _mic_done[0] = True

        def _poll_mic(attempt=0):
            if _mic_done[0]:
                if not _mic_devs:
                    print("[Settings] No input devices found, dropdown shows Auto-detect only")
                _populate_mic_menu(list(_mic_devs))
            elif attempt < 100:                 # up to ~10s of polling
                self._root.after(100, lambda: _poll_mic(attempt + 1))

        threading.Thread(target=_enumerate_worker, daemon=True, name="mic-enum").start()
        self._root.after(150, _poll_mic)

        # ── Mic test button + level meter ─────────────────────────────────────
        btn_row = tk.Frame(mic_card, bg=C["surface"])
        btn_row.pack(fill="x", pady=(8, 0))

        test_btn = RoundedButton(btn_row, text="Test Mic",
                                 fg=C["text"], fill=C["surface_hover"],
                                 font=("Segoe UI", 9), padx=14, pady=6)
        test_btn.pack(side="left", padx=(0, 6))
        test_btn.bind("<Enter>", lambda _e: test_btn.configure(bg=C["accent"], fg=C["text"]))
        test_btn.bind("<Leave>", lambda _e: test_btn.configure(bg=C["surface_hover"], fg=C["text"]))

        scan_btn = RoundedButton(btn_row, text="Find Best Mic",
                                 fg=C["text"], fill=C["surface_hover"],
                                 font=("Segoe UI", 9), padx=14, pady=6)
        scan_btn.pack(side="left")

        test_status = tk.Label(mic_card, text="", fg=C["subtext"], bg=C["surface"],
                               font=("Segoe UI", 8), anchor="w", wraplength=340)
        test_status.pack(fill="x", pady=(4, 0))
        self._autowrap(test_status)

        meter_cv = tk.Canvas(mic_card, height=6, bg=C["input_bg"], highlightthickness=0)
        meter_fill_id = meter_cv.create_rectangle(0, 0, 0, 6, fill=C["success"], outline="")

        mic_test_active = [False]
        mic_test_opening = [False]
        mic_test_job = [None]
        mic_test_stamp = [0]
        scan_active = [False]

        scan_btn.bind("<Enter>", lambda _e: scan_btn.configure(bg=C["accent"], fg=C["text"]) if not scan_active[0] else None)
        scan_btn.bind("<Leave>", lambda _e: scan_btn.configure(bg=C["surface_hover"], fg=C["text"]) if not scan_active[0] else None)

        def _poll_meter():
            if not mic_test_active[0] or not self._recorder:
                return
            rms, _ = self._recorder.get_live_levels()
            total_w = max(meter_cv.winfo_width(), 1)
            bar_w = int(min(rms / 0.25, 1.0) * total_w)
            color = C["success"] if rms > 0.06 else (C["accent"] if rms > 0.015 else C["subtext"])
            meter_cv.coords(meter_fill_id, 0, 0, bar_w, 6)
            meter_cv.itemconfigure(meter_fill_id, fill=color)
            mic_test_job[0] = self._root.after(80, _poll_meter)

        def _stop_test():
            mic_test_active[0] = False
            mic_test_opening[0] = False
            mic_test_stamp[0] += 1
            if mic_test_job[0]:
                self._root.after_cancel(mic_test_job[0])
                mic_test_job[0] = None
            if self._recorder:
                threading.Thread(
                    target=self._recorder.stop_monitor, daemon=True,
                    name="mic-monitor-stop").start()
            meter_cv.pack_forget()
            meter_cv.coords(meter_fill_id, 0, 0, 0, 6)
            test_btn.configure(text="Test Mic")
            test_status.configure(text="")

        def _start_test():
            if not self._recorder:
                test_status.configure(text="Recorder unavailable", fg=C["error"])
                return
            if self._recorder.is_recording:
                test_status.configure(text="Stop recording first", fg=C["error"])
                return
            selected = mic_var.get()
            device_name = ("auto" if selected.startswith(_AUTO_PREFIX)
                           or selected == "Default" else selected)
            mic_test_stamp[0] += 1
            _stamp = mic_test_stamp[0]
            mic_test_opening[0] = True
            test_btn.configure(text="Opening…")
            test_status.configure(text="Opening microphone…", fg=C["subtext"])

            def _opened(ok: bool):
                if _stamp != mic_test_stamp[0] or not mic_test_opening[0]:
                    if ok:
                        threading.Thread(
                            target=self._recorder.stop_monitor, daemon=True,
                            name="mic-monitor-stale-stop").start()
                    return
                mic_test_opening[0] = False
                if not ok:
                    test_btn.configure(text="Test Mic")
                    test_status.configure(text="Could not open mic", fg=C["error"])
                    return
                mic_test_active[0] = True
                meter_cv.pack(fill="x", pady=(6, 0))
                test_btn.configure(text="Stop")
                test_status.configure(text="Say something…", fg=C["subtext"])
                self._root.after(
                    5000,
                    lambda: _stop_test()
                    if mic_test_active[0] and mic_test_stamp[0] == _stamp
                    else None,
                )
                _poll_meter()

            def _open_worker():
                try:
                    self._recorder.start_monitor(device_name)
                    ok = True
                except Exception:
                    ok = False
                self._ui_after(0, _opened, ok)

            threading.Thread(
                target=_open_worker, daemon=True, name="mic-monitor-open").start()

        def _toggle_test():
            if mic_test_active[0]:
                _stop_test()
            elif mic_test_opening[0]:
                _stop_test()
            else:
                _start_test()

        test_btn.bind("<Button-1>", lambda _e: _toggle_test())

        # ── Find Best Mic scan ────────────────────────────────────────────────
        def _scan_done(best_name, best_level):
            scan_active[0] = False
            scan_btn.configure(text="Find Best Mic", fg=C["text"],
                               bg=C["surface_hover"], cursor="hand2")
            scan_btn.bind("<Button-1>", lambda _e: _start_scan())
            if best_name and best_level > 0.005:
                short = best_name if len(best_name) <= 30 else best_name[:27] + "…"
                test_status.configure(text=f"Best mic: {short} - applied ✓", fg=C["success"])
                mic_var.set(best_name)
                if self._on_settings_change:
                    self._on_settings_change("input_device", best_name)
            else:
                test_status.configure(
                    text="No signal detected, try speaking louder", fg=C["error"])

        def _run_scan():
            import sounddevice as _sd
            import numpy as _np

            mics_to_test = [d for d in unique_devs if _mic_rank(d) < 2]
            if not mics_to_test:
                self._ui_after(0, lambda: _scan_done(None, 0.0))
                return

            SR = 16000
            chunks = {d["name"]: [] for d in mics_to_test}
            streams = {}

            for d in mics_to_test:
                name = d["name"]
                try:
                    def _cb(indata, frames, t, status, _n=name):
                        chunks[_n].append(indata.copy())
                    stream = _sd.InputStream(
                        samplerate=SR, channels=1, dtype="float32",
                        device=d["index"], callback=_cb, blocksize=1024,
                    )
                    streams[name] = stream
                    stream.start()
                except Exception as e:
                    print(f"[MicScan] Could not open {d['name']}: {e}")

            if not streams:
                self._ui_after(0, lambda: _scan_done(None, 0.0))
                return

            for remaining in range(3, 0, -1):
                self._ui_after(0, lambda r=remaining: test_status.configure(
                    text=f"Recording all mics… {r}s", fg=C["accent"]))
                time.sleep(1.0)

            for stream in streams.values():
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass

            results = {}
            for d in mics_to_test:
                name = d["name"]
                data = chunks[name]
                if data:
                    audio = _np.concatenate(data, axis=0).flatten()
                    rms = float(_np.sqrt(_np.mean(audio ** 2)))
                    results[name] = rms
                else:
                    results[name] = 0.0

            if results:
                best = max(results, key=results.get)
                self._ui_after(0, lambda b=best, v=results[best]: _scan_done(b, v))
            else:
                self._ui_after(0, lambda: _scan_done(None, 0.0))

        def _start_scan():
            if not self._recorder or scan_active[0]:
                return
            if self._recorder.is_recording:
                test_status.configure(text="Stop recording first", fg=C["error"])
                return
            if mic_test_active[0]:
                _stop_test()
            mics_to_test = [d for d in unique_devs if _mic_rank(d) < 2]
            if not mics_to_test:
                test_status.configure(text="No microphones found", fg=C["error"])
                return
            scan_active[0] = True
            scan_btn.configure(text="Scanning…", fg=C["subtext"],
                               bg=C["surface"], cursor="")
            scan_btn.unbind("<Button-1>")

            countdown = [3]

            def _tick():
                countdown[0] -= 1
                if countdown[0] > 0:
                    test_status.configure(
                        text=f"Get ready to speak, starting in {countdown[0]}s…",
                        fg=C["accent"])
                    self._root.after(1000, _tick)
                else:
                    test_status.configure(
                        text=f"Speak now! Recording {len(mics_to_test)} mics at once…",
                        fg=C["accent"])
                    threading.Thread(target=_run_scan, daemon=True).start()

            test_status.configure(
                text=f"Get ready to speak, starting in 3s…",
                fg=C["accent"])
            self._root.after(1000, _tick)

        scan_btn.bind("<Button-1>", lambda _e: _start_scan())

        # Instant Mic Start is deliberately NOT a toggle any more: warm mode is
        # how the first word survives stream-open latency, so it is always on
        # (config.load forces warm_mic=True for installs that disabled it).

        # Voice isolation (voice_filter.py). Off = the speech path exactly as
        # it was before the feature, and the voiceprint is deleted.
        _toggle_card("voice_isolation", "Voice Isolation",
                     "Learns your voice over your first few dictations, then "
                     "ignores other people nearby. Stays on this PC; off deletes it.",
                     False, icon="mic")

        # ── Feedback ──────────────────────────────────────────────────────────
        # Sounds now closes the page, after Popup — both are "what the app does
        # around a dictation", and neither is what you open Settings for.

        # ── Dictation ─────────────────────────────────────────────────────────
        # Custom Vocabulary, Snippets and the learned phrases live on the
        # Learning tab (_build_learning_tab), not here.
        _section("book", "Dictation")

        # Sentence endings — a three-way choice, not the old boolean. The
        # toggle governed the terminal full stop AND the pause-artefact repair,
        # so turning it off to stop the unwanted period also lost the cleanup:
        # that is why it never felt like it worked. Smart adds the stop only
        # when the utterance reads as finished (see sentence_end).
        _end_card = self._card(parent, margin=(0, 4))
        _end_top = tk.Frame(_end_card, bg=C["surface"]); _end_top.pack(fill="x")
        _card_icon(_end_top, "punct")
        _end_col = tk.Frame(_end_top, bg=C["surface"])
        _end_col.pack(side="left", fill="x", expand=True)
        tk.Label(_end_col, text="Sentence Endings", fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 9), anchor="w").pack(anchor="w")
        _end_desc = tk.Label(
            _end_col,
            text="Whether a dictation ends with a full stop. Smart keeps "
                 "one only when what you said reads as a finished sentence, so "
                 "fragments dropped mid-sentence stay open.",
            fg=C["subtext"], bg=C["surface"], font=("Segoe UI", 8),
            anchor="w", justify="left", wraplength=260)
        _end_desc.pack(fill="x")
        self._autowrap(_end_desc)

        # Kept as short as the popup-position labels: a Dropdown sizes itself
        # to its widest option, and a long one overflows the card it sits in.
        _END_LABELS = {"smart":  "Smart, finished sentences only",
                       "always": "Always add a full stop",
                       "never":  "Never add a full stop"}
        _END_FROM_LABEL = {v: k for k, v in _END_LABELS.items()}
        _cur_end = (getattr(cfg, "end_punctuation", "smart") if cfg else "smart")
        if _cur_end not in _END_LABELS:
            _cur_end = "smart"
        _end_var = tk.StringVar(value=_END_LABELS[_cur_end])
        # Cloud Sync moves this when the choice was made on another PC.
        self._end_punct_var, self._end_punct_labels = _end_var, _END_LABELS
        _end_menu = Dropdown(_end_card, _end_var, list(_END_LABELS.values()),
                             bg=C["surface_hover"], font=("Segoe UI", 9))
        _end_menu.pack(fill="x", pady=(6, 0))

        def _on_end_change(*_a):
            if getattr(self, "_reflecting", False):
                return      # set by Cloud Sync, not by the user
            if self._on_settings_change:
                self._on_settings_change(
                    "end_punctuation",
                    _END_FROM_LABEL.get(_end_var.get(), "smart"))
        _end_var.trace_add("write", _on_end_change)
        _toggle_card("auto_paragraphs", "Auto Paragraphs",
                     "Starts a new paragraph when you pause after a sentence.",
                     True, icon="punct")
        _toggle_card("auto_lists", "Auto Lists",
                     "Lays spoken lists out as numbered or bulleted lines.",
                     True, icon="punct")
        from config import AI_ACCURACY_CHECK_DEFAULT
        _toggle_card("ai_accuracy_check", "AI Accuracy Check",
                     "Fixes mistakes from context. Sends the text, never audio, to AI.",
                     AI_ACCURACY_CHECK_DEFAULT, icon="punct")
        _toggle_card("homophone_fix", "Fix Sound-Alike Words",
                     "Picks won or one, there or their, from the rest of the "
                     "sentence.",
                     True, icon="punct")
        _toggle_card("email_format", "Format Emails",
                     "In email apps, puts the greeting and sign-off on their "
                     "own lines.",
                     True, icon="mail")
        _toggle_card("trailing_space", "Add Trailing Space",
                     "Adds a space after each dictation.",
                     False, icon="space")
        _toggle_card("auto_enter", "Press Enter After Insert",
                     "Presses Enter after each dictation.",
                     False, icon="enter")
        _toggle_card("voice_commands", "Voice Commands",
                     'Say "scratch that" to drop a sentence, "press enter" to send.',
                     False, icon="enter")
        _toggle_card("copy_to_clipboard", "Copy to Clipboard",
                     "Also leaves each dictation on the clipboard.",
                     False, icon="clipboard")

        # ── Live typing ─────────────────────────────────────────────
        _section("keyboard", "Live Typing")
        _toggle_card("live_inject", "Live Typing (Beta)",
                     "Types each word as you speak, instead of all at once.",
                     False, icon="keyboard")

        # Mutually exclusive with Live Typing (see _enforce_live_exclusive):
        # with Live Typing on the words already land in the target app, so a
        # caption bar is redundant, and both read the same hypothesis stream.
        _toggle_card("live_captions", "Live Captions",
                     "Shows your words on the pill as you speak.",
                     False, icon="captions")

        # A config saved with both on (or an older build) resolves in favour of
        # Live Typing rather than leaving an impossible pair on screen.
        if (getattr(cfg, "live_inject", False) if cfg else False):
            self._enforce_live_exclusive("live_inject", True)

        # ── Popup ───────────────────────────────────────────────────
        # Split out of Dictation in this pass. Those twelve cards were two
        # unrelated concerns under one heading: how the TEXT comes out, and
        # where the PILL sits on screen. Nobody scrolling for "stop the pill
        # appearing in my screen recording" was going to look under Dictation.
        _section("wand", "Popup")
        _toggle_card("show_popup", "Show Popup After Dictation",
                     "Shows the tick badge by your cursor when text lands.",
                     True, icon="wand")

        # Popup vertical position — where the popup sits on screen. Low keeps it
        # near the taskbar, out of the way of a chatbot's input box; High lifts
        # it above the chat window. Applies live, no restart.
        _height_card = self._card(parent, margin=(0, 4))
        _height_top = tk.Frame(_height_card, bg=C["surface"]); _height_top.pack(fill="x")
        _card_icon(_height_top, "wand")
        _height_col = tk.Frame(_height_top, bg=C["surface"])
        _height_col.pack(side="left", fill="x", expand=True)
        tk.Label(_height_col, text="Popup Position", fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 9), anchor="w").pack(anchor="w")
        _height_desc = tk.Label(
            _height_col,
            text="How high the popup appears. Or drag the recording pill to "
                 "any edge or corner.",
            fg=C["subtext"], bg=C["surface"], font=("Segoe UI", 8),
            anchor="w", justify="left", wraplength=260)
        _height_desc.pack(fill="x")
        self._autowrap(_height_desc)

        _HEIGHT_LABELS = {"low": "Low, near the taskbar",
                          "medium": "Medium, mid-screen",
                          "high": "High, above the chat window"}
        _HEIGHT_FROM_LABEL = {v: k for k, v in _HEIGHT_LABELS.items()}
        _cur_height = (getattr(cfg, "popup_height", "low") if cfg else "low")
        if _cur_height not in _HEIGHT_LABELS:
            _cur_height = "low"
        _height_var = tk.StringVar(value=_HEIGHT_LABELS[_cur_height])
        _height_menu = Dropdown(_height_card, _height_var,
                                list(_HEIGHT_LABELS.values()),
                                bg=C["surface_hover"], font=("Segoe UI", 9))
        _height_menu.pack(fill="x", pady=(6, 0))

        def _on_height_change(*_a):
            if self._on_settings_change:
                self._on_settings_change(
                    "popup_height", _HEIGHT_FROM_LABEL.get(_height_var.get(), "low"))
        _height_var.trace_add("write", _on_height_change)

        _toggle_card("badge_dismiss_on_key", "Dismiss the Badge on Any Key",
                     "The badge clears as soon as you press a key.",
                     True, icon="keyboard")
        _toggle_card("compact_pill", "Shorter Recording Pill",
                     "Just the timer and bars, no words.",
                     False, icon="mic")
        _toggle_card("hide_popup_in_screenshots", "Hide Popup in Screenshots",
                     "Keeps the pill out of screenshots and recordings.",
                     False, icon="camera")

        # ── Sounds ────────────────────────────────────────────────
        # Was "Feedback", which reads as USER feedback; it is one toggle about
        # audio cues. The old description also claimed a beep when
        # "transcription finishes" — v1.6.51 deliberately made that third cue
        # SILENT, so the copy had been wrong since then.
        _section("speaker", "Sounds")
        _toggle_card("sound_feedback", "Sounds",
                     "A beep when recording starts and stops.",
                     True, icon="speaker")

        # ── Account card ──────────────────────────────────────────────────────
        _section("person", "Account")
        acct_card = self._card(parent, margin=(0, 4))

        acct_row = tk.Frame(acct_card, bg=C["surface"])
        acct_row.pack(fill="x", pady=(6, 0))

        self._settings_email_lbl = tk.Label(
            acct_row,
            text=self._auth.user_email or "Not signed in",
            fg=C["text"], bg=C["surface"],
            font=("Segoe UI", 10), anchor="w",
        )
        self._settings_email_lbl.pack(side="left", fill="x", expand=True)

        self._settings_auth_btn = tk.Label(
            acct_row,
            text="Sign Out",
            fg=C["error"], bg=C["surface"],
            font=("Segoe UI", 9), cursor="hand2", anchor="e",
        )
        self._settings_auth_btn.pack(side="right")
        self._settings_auth_btn.bind("<Button-1>", lambda _e: self._do_sign_action())
        self._settings_auth_btn.bind("<Enter>",
            lambda _e: self._settings_auth_btn.configure(
                fg="#ff8888" if self._auth.user_email else C["accent_hover"]))
        self._settings_auth_btn.bind("<Leave>",
            lambda _e: self._settings_auth_btn.configure(
                fg=C["error"] if self._auth.user_email else C["accent"]))

        self._build_cloud_sync_card(parent)
        _toggle_card("send_diagnostics", "Send Diagnostics",
                     "Reports faults like a silent mic. Never what you said.",
                     True, icon="flag")

        # Voice Training used to sit here, under Account. It now closes the
        # Learning tab (_build_voice_training), which is where everything the
        # app knows about the user's voice already lives.

        # The Save Settings button is gone. The mic dropdown was the only
        # control on this page that waited for it — every toggle has always
        # applied on touch — so the page asked you to save one setting out of
        # thirty and said nothing about the rest. app.py already applies
        # input_device fully live (re-points the recorder, clears the cached
        # device index, drops the probe's mic memory, restarts the warm stream),
        # so the button was never doing the work; the trace below is.
        self._index_settings_search()

        # Named non-toggle settings the universal search should reach directly.
        # Their titles match the card text, so the jump filters Settings to them.
        cat = getattr(self, "_search_catalogue", None)
        if cat is not None:
            cat.append({"kind": "setting", "title": "Sentence Endings",
                        "subtext": "Whether a full stop is added at the end of "
                        "a dictation: Smart, Always or Never.",
                        "keywords": "end punctuation full stop period",
                        "location": "Settings",
                        "target": ("setting", "settings", "sentence endings")})
            cat.append({"kind": "setting", "title": "Popup Position",
                        "subtext": "Where the recording pill sits on screen and "
                        "how far it is nudged from the taskbar.",
                        "keywords": "popup pill position height align nudge",
                        "location": "Settings",
                        "target": ("setting", "settings", "popup position")})

    # ── Settings search ──────────────────────────────────────────────────────

    @staticmethod
    def _widget_text(widget) -> str:
        """Every label/button caption under `widget`, lower-cased and joined.
        Read once at build time, so a keystroke costs a substring test."""
        found = []
        stack = [widget]
        while stack:
            w = stack.pop()
            try:
                t = w.cget("text")
            except (tk.TclError, AttributeError):
                t = ""
            if isinstance(t, str) and t.strip():
                found.append(t)
            try:
                stack.extend(w.winfo_children())
            except tk.TclError:
                pass
        return " ".join(found).lower()

    def _index_settings_search(self) -> None:
        """Snapshot the built page: each direct child of the scroll content, in
        order, with its pack options, the section it sits under and the text it
        carries. Filtering is then pure pack_forget/pack — nothing is rebuilt,
        so no widget keeps a stale value and the ScrollPane's wheel/scrollregion
        machinery is untouched."""
        pane = getattr(self, "_settings_cv", None)
        if pane is None:
            return
        rows, section = [], None
        for child in pane.content.pack_slaves():
            info = child.pack_info()
            info.pop("in", None)        # implied by the widget's own master
            text = self._widget_text(child)
            is_section = str(child) in self._settings_sections
            if is_section:
                section = {"title": text, "hits": 0}
            rows.append({"w": child, "pack": info, "section": section,
                         "is_section": is_section, "text": text, "show": True})
        self._settings_rows = rows

    def _apply_settings_search(self, query: str) -> None:
        """Show only the cards matching `query`; a section header survives only
        when something under it does."""
        rows = getattr(self, "_settings_rows", None)
        if not rows:
            return
        q = (query or "").strip().lower()
        if q == getattr(self, "_settings_query", ""):
            return
        self._settings_query = q
        for r in rows:
            if r["is_section"]:
                r["section"]["hits"] = 0
        for r in rows:
            if r["is_section"]:
                continue
            sec = r["section"]
            hit = (not q) or q in r["text"] or (sec is not None
                                               and q in sec["title"])
            r["show"] = hit
            if hit and sec is not None:
                sec["hits"] += 1
        for r in rows:
            if r["is_section"]:
                r["show"] = (not q) or r["section"]["hits"] > 0
        hits = sum(1 for r in rows if r["show"] and not r["is_section"])
        self._usearch_filter_hits = hits

        def _swap():
            for r in rows:
                try:
                    r["w"].pack_forget()
                except tk.TclError:
                    pass
            for r in rows:
                if r["show"]:
                    try:
                        r["w"].pack(**r["pack"])
                    except tk.TclError:
                        pass
            self._show_settings_empty(bool(q) and hits == 0, q)
            # Back to the top in the same frame: a jump on its own moves the
            # cards uncovered, which is the scroll glitch (_scroll_step).
            try:
                self._cancel_smooth_scroll(self._settings_cv)
                self._settings_cv.yview_moveto(0.0)
            except (tk.TclError, AttributeError):
                pass

        # One visual frame: a forget/pack sweep over thirty cards paints every
        # intermediate layout otherwise.
        self._atomic_ui(_swap)

    def _show_settings_empty(self, show: bool, query: str = "") -> None:
        lbl = getattr(self, "_settings_empty", None)
        if not show:
            if lbl is not None:
                try:
                    lbl.pack_forget()
                except tk.TclError:
                    pass
            return
        if lbl is None:
            lbl = tk.Label(self._settings_cv.content, text="", fg=C["subtext"],
                           bg=C["bg"], font=("Segoe UI", 9), justify="left")
            self._settings_empty = lbl
        lbl.configure(text=f"No settings match “{query}”")
        try:
            lbl.pack(fill="x", padx=22, pady=(24, 8))
        except tk.TclError:
            pass

    # ── Cloud Sync ───────────────────────────────────────────────────────────

    _CLOUD_SYNC_TITLE = "Cloud Sync"
    _CLOUD_SYNC_DESC = ("Keeps your history, recordings and settings on "
                        "every PC you sign in to.")

    def set_cloud_sync(self, cloud_sync) -> None:
        self._cloud_sync = cloud_sync

    def _build_cloud_sync_card(self, parent: tk.Frame) -> None:
        """Opt-in Cloud Sync, under Account. OFF by default on every PC.

        One switch, one line of status that always says in plain words what
        is and is not leaving this PC, and — whenever it is off and someone is
        signed in — a way to delete what is already in the cloud, behind a
        confirm. Turning it off offers that straight away."""
        cfg = self._config
        card = self._card(parent, margin=(0, 4))
        row = tk.Frame(card, bg=C["surface"])
        row.pack(fill="x")
        self._card_glyph(row, "update")
        self._cloud_pill = TogglePill(
            row, value=bool(getattr(cfg, "cloud_sync", False)) if cfg else False,
            bg=C["surface"], command=self._on_cloud_sync_toggle)
        self._cloud_pill.pack(side="right")
        col = tk.Frame(row, bg=C["surface"])
        col.pack(side="left", fill="x", expand=True)
        tk.Label(col, text=self._CLOUD_SYNC_TITLE, fg=C["text"],
                 bg=C["surface"], font=("Segoe UI", 9),
                 anchor="w").pack(anchor="w")
        desc = tk.Label(col, text=self._CLOUD_SYNC_DESC, fg=C["subtext"],
                        bg=C["surface"], font=("Segoe UI", 8), anchor="w",
                        justify="left", wraplength=260)
        desc.pack(fill="x")
        self._autowrap(desc)
        self._register_search_setting(self._CLOUD_SYNC_TITLE,
                                      self._CLOUD_SYNC_DESC,
                                      "cloud sync backup devices history")

        self._cloud_status = tk.Label(card, text="", fg=C["subtext"],
                                      bg=C["surface"], font=("Segoe UI", 8),
                                      anchor="w", justify="left")
        self._cloud_status.pack(fill="x", pady=(8, 0))
        self._autowrap(self._cloud_status)

        # Delete-from-cloud: a link, then an inline confirm in its place.
        self._cloud_del_row = tk.Frame(card, bg=C["surface"])
        self._cloud_del_link = tk.Label(
            self._cloud_del_row, text="Delete my data from the cloud",
            fg=C["error"], bg=C["surface"], font=("Segoe UI", 8),
            cursor="hand2", anchor="w")
        self._cloud_del_link.pack(anchor="w")
        self._cloud_del_link.bind("<Button-1>",
                                  lambda _e: self._cloud_confirm_delete())
        self._cloud_confirm = tk.Frame(card, bg=C["surface"])
        msg = tk.Label(
            self._cloud_confirm,
            text=("Delete the history, recordings and settings Echo keeps in "
                  "your BrightLink account. Your words, snippets and phrases "
                  "stay backed up. This PC keeps its own copy. This can't be "
                  "undone."),
            fg=C["text"], bg=C["surface"], font=("Segoe UI", 8),
            anchor="w", justify="left")
        msg.pack(fill="x")
        self._autowrap(msg)
        btns = tk.Frame(self._cloud_confirm, bg=C["surface"])
        btns.pack(fill="x", pady=(6, 0))
        self._surface_btn(btns, "Cancel", self._cloud_cancel_delete,
                          font=("Segoe UI", 9), padx=12, pady=5).pack(side="right")
        self._surface_btn(btns, "Yes, delete it", self._cloud_do_delete,
                          fg=C["bg"], fill=C["error"], font=("Segoe UI", 9, "bold"),
                          padx=12, pady=5).pack(side="right", padx=(0, 8))

        cs = getattr(self, "_cloud_sync", None)
        if cs is not None:
            text, kind = cs.last_status
            if text:
                self._apply_cloud_status(text, kind)
            else:
                cs.refresh_status()
        self._cloud_update_delete_row()

    def _signed_in(self) -> bool:
        return bool(getattr(self._auth, "user_email", "") or "")

    def _cloud_update_delete_row(self) -> None:
        """The delete link shows while sync is off and someone is signed in
        (their earlier data may still be up there, synced before v1.8.0)."""
        row = getattr(self, "_cloud_del_row", None)
        if row is None:
            return
        pill = getattr(self, "_cloud_pill", None)
        on = bool(pill.get()) if pill is not None else False
        # A flag, not winfo_ismapped(): the confirm is packed in the same
        # event, before Tk has mapped it, so ismapped still reads False.
        confirming = getattr(self, "_cloud_confirming", False)
        if not on and self._signed_in() and not confirming:
            row.pack(fill="x", pady=(6, 0))
        else:
            row.pack_forget()

    def _on_cloud_sync_toggle(self, value: bool) -> None:
        if self._on_settings_change:
            self._on_settings_change("cloud_sync", bool(value))
        if value:
            self._cloud_cancel_delete()
            self._apply_cloud_status(
                "Syncing…" if self._signed_in()
                else "Sign in to sync with your other PCs.",
                "busy" if self._signed_in() else "signed_out")
        else:
            from cloud_sync import OFF_STATUS
            self._apply_cloud_status(OFF_STATUS, "off")
            # Turning it off is exactly when someone wants to be asked about
            # what is already up there.
            if self._signed_in():
                self._cloud_confirm_delete()
        self._cloud_update_delete_row()

    def _cloud_confirm_delete(self) -> None:
        self._cloud_confirming = True
        self._cloud_del_row.pack_forget()
        self._cloud_confirm.pack(fill="x", pady=(8, 0))

    def _cloud_cancel_delete(self) -> None:
        self._cloud_confirming = False
        conf = getattr(self, "_cloud_confirm", None)
        if conf is not None:
            conf.pack_forget()
        self._cloud_update_delete_row()

    def _cloud_do_delete(self) -> None:
        cs = getattr(self, "_cloud_sync", None)
        self._cloud_confirming = False
        self._cloud_confirm.pack_forget()
        if cs is None:
            return
        self._apply_cloud_status("Deleting your data from the cloud…", "busy")

        def _done(ok: bool, detail: dict):
            if ok:
                text = "Deleted from the cloud. This PC still has its own copy."
            else:
                failed = [k for k, v in (detail or {}).items() if not v]
                text = ("Some of it could not be deleted"
                        + (f" ({', '.join(failed)})" if failed else "")
                        + ". Try again in a moment.")
            self.set_cloud_sync_status(text, "ok" if ok else "error")
            if self._root:
                self._root.after(0, self._cloud_update_delete_row)
        cs.delete_cloud_data(_done)

    def set_cloud_sync_status(self, text: str, kind: str) -> None:
        """Thread-safe: CloudSync reports from its worker thread."""
        if not self._root:
            return
        try:
            self._root.after(0, lambda: self._apply_cloud_status(text, kind))
        except Exception:
            pass

    def _apply_cloud_status(self, text: str, kind: str) -> None:
        lbl = getattr(self, "_cloud_status", None)
        if lbl is None:
            return
        color = {"ok": C["success"], "error": C["error"]}.get(kind, C["subtext"])
        try:
            lbl.configure(text=text, fg=color)
        except tk.TclError:
            pass

    def reflect_setting(self, key: str, value) -> None:
        """Show a preference Cloud Sync just brought from another PC.
        Thread-safe. Moves the control without re-firing its handler."""
        if not self._root:
            return

        def _apply():
            pill = (getattr(self, "_setting_pills", None) or {}).get(key)
            if pill is not None:
                try:
                    pill.set(bool(value))
                except tk.TclError:
                    pass
            if key == "end_punctuation":
                var = getattr(self, "_end_punct_var", None)
                labels = getattr(self, "_end_punct_labels", None) or {}
                if var is not None and value in labels:
                    self._reflecting = True
                    try:
                        var.set(labels[value])
                    finally:
                        self._reflecting = False
        try:
            self._root.after(0, _apply)
        except Exception:
            pass

    # ── Voice training ───────────────────────────────────────────────────────

    def set_voice_training_state(self, enabled) -> None:
        """Reflect the account's consent in the toggle. Thread-safe: the answer
        arrives on a network thread. `enabled` is None when the server could not
        be reached, and the switch is then left alone rather than being flipped
        to a value nobody chose."""
        if not self._root:
            return
        def _apply():
            pill = getattr(self, "_voice_pill", None)
            status = getattr(self, "_voice_status", None)
            if pill is None:
                return
            if enabled is None:
                if status is not None:
                    status.configure(text="Could not reach BrightLink Notetaker.",
                                     fg=C["subtext"])
                return
            pill.set(bool(enabled))
            if status is not None:
                status.configure(
                    text=("On. Snippets of your voice train BrightLink Notetaker."
                          if enabled else
                          "Off. Your dictation audio never leaves this computer."),
                    fg=C["success"] if enabled else C["subtext"])
        try:
            self._root.after(0, _apply)
        except Exception:
            pass

    def _on_voice_training_toggle(self, value: bool) -> None:
        trainer = self._voice_trainer
        if trainer is None:
            return
        if getattr(self, "_voice_status", None) is not None:
            self._voice_status.configure(text="Saving…", fg=C["subtext"])

        def _done(ok: bool):
            if ok:
                self.set_voice_training_state(value)
            else:
                # The account did not accept the change, so the switch must not
                # keep claiming it did.
                self.set_voice_training_state(None)
                if self._root:
                    self._root.after(
                        0, lambda: self._voice_pill.set(not value))
        trainer.set_consent(value, callback=_done)

    def _on_voice_backfill(self, _e=None) -> None:
        """Teach BrightLink Notetaker from dictations already saved on this machine."""
        trainer = self._voice_trainer
        if trainer is None:
            return
        if not trainer.enabled:
            self._voice_status.configure(
                text="Switch voice training on first.", fg=C["error"])
            return

        def _progress(msg: str):
            if self._root:
                self._root.after(
                    0, lambda: self._voice_status.configure(
                        text=msg, fg=C["subtext"]))
        self._voice_status.configure(text="Starting…", fg=C["subtext"])
        trainer.backfill(progress=_progress)

    # ── Custom Vocabulary / Snippets pages ───────────────────────────────────
    #
    # Both are full pages rather than cards inside Settings: Settings is already
    # a long scrolling page, and a list that grows to forty rows inside it
    # buries every setting below. They join _dash_content's grid like the other
    # pages, so the atomic swap, wheel routing and repaint healing all apply
    # unchanged — no Toplevel, no modal.

    _LIB_SPECS = {
        "vocabulary": {
            "title": "Custom Vocabulary",
            "icon": "book",
            "blurb": "Names, acronyms and jargon the app should always get "
                     "right, plus the ways it tends to mishear them.",
            "search": "Search words…",
            "add": "+ Add word",
            "empty": "No words added",
            "empty_sub": "Add a word and it will be recognised every time.",
            "unit": ("word", "words"),
        },
        "snippets": {
            "title": "Snippets",
            "icon": "wand",
            "blurb": "Say a short phrase and it expands into a full block of "
                     "text: an address, a sign-off, a standard paragraph.",
            "search": "Search snippets…",
            "add": "+ Add snippet",
            "empty": "No snippets added",
            "empty_sub": "Add a snippet to expand a phrase as you say it.",
            "unit": ("snippet", "snippets"),
        },
    }

    def _lib_state(self, kind: str) -> dict:
        return self._lib.setdefault(kind, {"query": "", "editing": None,
                                           "error": ""})

    def _lib_entries(self, kind: str) -> list:
        """This account's live entries, newest first. Never raises — a page that
        throws while listing is worse than a page that shows nothing."""
        try:
            import vocab_store
            rows = vocab_store.load(self._config, kind, self._account_email())
        except Exception as exc:
            print(f"[UI] {kind} load failed (non-fatal): {exc}")
            return []
        return sorted(rows, key=lambda e: str(e.get("updated_at") or ""),
                      reverse=True)

    def _account_email(self) -> str:
        return (getattr(self._auth, "user_email", "") or "")

    def set_snippet_approvals(self, approvals) -> None:
        """The app hands over the holder of snippets waiting for an OK."""
        self._snippet_approvals = approvals

    def _lib_waiting(self, kind: str) -> list:
        approvals = getattr(self, "_snippet_approvals", None)
        if kind != "snippets" or approvals is None:
            return []
        try:
            return approvals.waiting(self._config, self._account_email())
        except Exception as exc:
            print(f"[UI] waiting snippets load failed (non-fatal): {exc}")
            return []

    def _lib_matches(self, kind: str, entry: dict, query: str) -> bool:
        if not query:
            return True
        if kind == "vocabulary":
            hay = " ".join([entry.get("term") or ""]
                           + list(entry.get("sounds_like") or []))
        else:
            hay = " ".join([entry.get("name") or "", entry.get("trigger") or "",
                            entry.get("body") or ""])
        return query in hay.lower()

    def _build_library_page(self, parent: tk.Frame, kind: str) -> None:
        spec = self._LIB_SPECS[kind]
        state = self._lib_state(kind)

        # Header: back arrow and title on the row the tab bar occupies
        # elsewhere, so the page reads as a level down rather than a new tab.
        head = tk.Frame(parent, bg=C["bg"])
        head.pack(fill="x", padx=20, pady=(0, 4))

        back = tk.Label(head, text="‹  Back", fg=C["subtext"], bg=C["bg"],
                        font=("Segoe UI", 10), cursor="hand2")
        back.pack(side="left")
        back.bind("<Button-1>", lambda _e: self._switch_dash_tab("learning"))
        back.bind("<Enter>", lambda _e: back.configure(fg=C["accent"]))
        back.bind("<Leave>", lambda _e: back.configure(fg=C["subtext"]))

        tk.Label(head, text=spec["title"], fg=C["text"], bg=C["bg"],
                 font=("Segoe UI", 11, "bold")).pack(side="left", padx=(14, 0))

        state["count_lbl"] = tk.Label(head, text="", fg=C["subtext"], bg=C["bg"],
                                      font=("Segoe UI", 9))
        state["count_lbl"].pack(side="right")

        blurb = tk.Label(parent, text=spec["blurb"], fg=C["subtext"], bg=C["bg"],
                         font=("Segoe UI", 8), anchor="w", justify="left")
        blurb.pack(fill="x", padx=20, pady=(0, 8))
        self._autowrap(blurb)

        # Search + Add share a row: on a 400px-wide window they do not each
        # deserve a line of their own.
        tools = tk.Frame(parent, bg=C["bg"])
        tools.pack(fill="x", padx=0, pady=(0, 2))

        add_holder = tk.Frame(tools, bg=C["bg"])
        add_holder.pack(side="right", padx=(0, 20))
        add_btn = RoundedButton(
            add_holder, text=spec["add"],
            command=lambda: self._lib_start_add(kind),
            fg=C["bg"], fill=C["accent"], font=("Segoe UI", 9, "bold"),
            padx=12, pady=7, radius=8)
        add_btn.pack()
        add_btn.bind("<Enter>", lambda _e: add_btn.configure(bg=C["accent_hover"]))
        add_btn.bind("<Leave>", lambda _e: add_btn.configure(bg=C["accent"]))

        def _on_query(q: str) -> None:
            state["query"] = q
            self._render_library(kind)

        # No inline search bar: the one top bar searches this page. Its filter
        # is this same callback.
        state["search"] = None
        self._register_page_search(kind, spec["search"], _on_query)

        # ScrollPane, never a Canvas: canvas blit-scroll is what minted the
        # ghost duplicates the v1.6.36 structural fix removed.
        body = tk.Frame(parent, bg=C["bg"])
        body.pack(fill="both", expand=True)
        pane = ScrollPane(body, bg=C["bg"], stepper=self._scroll_step)
        bar = ModernScrollbar(
            body, command=lambda *a: self._scrollbar_command(pane, *a))
        pane.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        pane.pack(side="left", fill="both", expand=True)

        state["pane"] = pane
        state["list"] = pane.content
        self._render_library(kind)

    # ── List rendering ───────────────────────────────────────────────────────

    @staticmethod
    def _list_key(*parts) -> str:
        """What a list page was drawn from, to tell whether a redraw would
        change anything. Unserialisable values fall back to repr."""
        try:
            return json.dumps(parts, sort_keys=True, default=repr)
        except Exception:
            return repr(parts)

    def _render_library(self, kind: str, if_changed: bool = False) -> None:
        """Rebuild a library page's list. `if_changed`: keep the rows already
        on screen when the entries, the open editor, the search text and the
        error are exactly what they were drawn from (a page arrival)."""
        state = self._lib_state(kind)
        holder = state.get("list")
        if holder is None:
            return
        spec = self._LIB_SPECS[kind]
        entries = self._lib_entries(kind)
        waiting = self._lib_waiting(kind)
        key = self._list_key(entries, state.get("editing"),
                             state.get("query", ""), state.get("error", ""),
                             waiting)
        if (if_changed and key == state.get("drawn_key")
                and holder.winfo_children()):
            self._usearch_filter_hits = state.get("drawn_hits", 0)
            return

        def _draw():
            for child in holder.winfo_children():
                child.destroy()

            singular, plural = spec["unit"]
            n = len(entries)
            if state.get("count_lbl") is not None:
                state["count_lbl"].configure(
                    text=f"{n} {singular if n == 1 else plural}")

            # Above the list and never filtered by search: it needs an answer.
            if waiting:
                self._draw_waiting(holder, waiting)

            editing = state.get("editing")
            if editing == "new":
                self._draw_library_editor(holder, kind, None)

            shown = [e for e in entries
                     if self._lib_matches(kind, e, state.get("query", ""))]
            self._usearch_filter_hits = len(shown)
            state["drawn_key"] = key
            state["drawn_hits"] = len(shown)

            if not entries and editing != "new" and not waiting:
                self._draw_library_empty(holder, kind)
                return
            if entries and not shown:
                tk.Label(holder, text="No matches", fg=C["subtext"], bg=C["bg"],
                         font=("Segoe UI", 9)).pack(pady=24)

            for entry in shown:
                if entry.get("id") == editing:
                    self._draw_library_editor(holder, kind, entry)
                else:
                    self._draw_library_row(holder, kind, entry)

        # One atomic present: destroying and rebuilding rows live is exactly
        # the map/unmap churn that shows as a flicker.
        self._atomic_ui(_draw)

    def _draw_library_empty(self, holder: tk.Frame, kind: str) -> None:
        spec = self._LIB_SPECS[kind]
        wrap = tk.Frame(holder, bg=C["bg"])
        wrap.pack(fill="x", pady=(40, 0))
        try:
            import ui_render
            ph = ui_render.icon_glyph(wrap, spec["icon"], 34, C["border"],
                                      bg=C["bg"])
            if ph is not None:
                lbl = tk.Label(wrap, image=ph, bg=C["bg"])
                lbl.image = ph
                lbl.pack(pady=(0, 10))
        except Exception:
            pass
        tk.Label(wrap, text=spec["empty"], fg=C["text"], bg=C["bg"],
                 font=("Segoe UI", 11, "bold")).pack()
        sub = tk.Label(wrap, text=spec["empty_sub"], fg=C["subtext"], bg=C["bg"],
                       font=("Segoe UI", 9), justify="center")
        sub.pack(pady=(4, 14), padx=30, fill="x")
        self._autowrap(sub)
        btn = RoundedButton(
            wrap, text=spec["add"], command=lambda: self._lib_start_add(kind),
            fg=C["bg"], fill=C["accent"], font=("Segoe UI", 9, "bold"),
            padx=14, pady=7, radius=8)
        btn.pack()
        btn.bind("<Enter>", lambda _e: btn.configure(bg=C["accent_hover"]))
        btn.bind("<Leave>", lambda _e: btn.configure(bg=C["accent"]))

    # ── Snippets waiting for an OK ───────────────────────────────────────────

    def _draw_waiting(self, holder: tk.Frame, waiting: list) -> None:
        def _text(parent, text, *, fg=None, font=("Segoe UI", 8), pady=(0, 0)):
            lbl = tk.Label(parent, text=text, fg=fg or C["subtext"],
                           bg=parent.cget("bg"), font=font, anchor="w",
                           justify="left")
            lbl.pack(fill="x", pady=pady)
            self._autowrap(lbl)
            return lbl

        head = tk.Frame(holder, bg=C["bg"])
        head.pack(fill="x", padx=20, pady=(4, 6))
        if len(waiting) > 1:
            self._surface_btn(
                head, "Approve all",
                lambda: self._snippets_approve(
                    [(w["id"], w["version"]) for w in waiting]),
                font=("Segoe UI", 9), padx=12, pady=6).pack(side="right")
        tk.Label(head, text="Waiting for your OK", fg=C["accent"], bg=C["bg"],
                 font=("Segoe UI", 11, "bold")).pack(side="left")
        note = tk.Frame(holder, bg=C["bg"])
        note.pack(fill="x", padx=20, pady=(0, 8))
        _text(note, "These came from your account. Dictation will not use "
                    "them until you approve them.")

        for item in waiting:
            old, new = item["current"], item["incoming"]
            card = self._card(holder, margin=(0, 6), inner_pad=(16, 12))
            _text(card, new.get("name") or new.get("trigger") or "",
                  fg=C["text"], font=("Segoe UI", 10, "bold"))
            _text(card, "Changed snippet" if old else "New snippet")
            sides = ([("NOW ON THIS PC", old, C["subtext"])] if old else [])
            sides.append(("FROM YOUR ACCOUNT", new, C["text"]))
            for heading, row, colour in sides:
                _text(card, heading, pady=(8, 0))
                _text(card, f'say "{row.get("trigger") or ""}"',
                      fg=C["accent"])
                _text(card, row.get("body") or "", fg=colour,
                      font=("Segoe UI", 9), pady=(2, 0))
            actions = tk.Frame(card, bg=C["surface"])
            actions.pack(fill="x", pady=(10, 0))
            pair = (item["id"], item["version"])
            approve = RoundedButton(
                actions, text="Approve",
                command=lambda p=pair: self._snippets_approve([p]),
                fg=C["bg"], fill=C["accent"], font=("Segoe UI", 9, "bold"),
                padx=16, pady=7, radius=8)
            approve.pack(side="left")
            approve.bind("<Enter>", lambda _e, b=approve: b.configure(
                bg=C["accent_hover"]))
            approve.bind("<Leave>", lambda _e, b=approve: b.configure(
                bg=C["accent"]))
            self._surface_btn(
                actions, "Decline",
                lambda p=pair: self._snippets_decline(*p),
                font=("Segoe UI", 9), padx=14, pady=6,
            ).pack(side="left", padx=(10, 0))

    def _snippets_approve(self, items: list) -> None:
        self._snippets_answer(
            [rid for rid, _v in items],
            lambda a: a.approve(self._config, self._account_email(), items))

    def _snippets_decline(self, rid: str, version: str) -> None:
        self._snippets_answer(
            [], lambda a: a.decline(self._config, self._account_email(), rid,
                                    version))

    def _snippets_answer(self, replaced: list, action) -> None:
        state = self._lib_state("snippets")
        try:
            action(self._snippet_approvals)
        except Exception as exc:
            print(f"[UI] snippet approval failed: {exc}")
            self.show_toast(f"Couldn't save that: {exc}")
        # An editor open on a replaced snippet still holds the old text.
        if state.get("editing") in replaced:
            state["editing"] = None
        self._render_library("snippets")
        self._refresh_library_counts()

    def _draw_library_row(self, holder: tk.Frame, kind: str,
                          entry: dict) -> None:
        card = self._card(holder, margin=(0, 4), inner_pad=(16, 12))
        row = tk.Frame(card, bg=C["surface"])
        row.pack(fill="x")

        if kind == "vocabulary":
            title = entry.get("term") or ""
            variants = [v for v in (entry.get("sounds_like") or []) if v]
            sub = ("sounds like: " + ", ".join(variants)) if variants else ""
        else:
            title = entry.get("name") or entry.get("trigger") or ""
            sub = " ".join((entry.get("body") or "").split())

        col = tk.Frame(row, bg=C["surface"])
        col.pack(side="left", fill="x", expand=True)
        tk.Label(col, text=title, fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 10), anchor="w").pack(anchor="w")

        if kind == "snippets":
            trigger = entry.get("trigger") or ""
            tk.Label(col, text=f'say "{trigger}"', fg=C["accent"],
                     bg=C["surface"], font=("Segoe UI", 8),
                     anchor="w").pack(anchor="w", pady=(1, 0))
        if sub:
            lbl = tk.Label(col, text=sub, fg=C["subtext"], bg=C["surface"],
                           font=("Segoe UI", 8), anchor="w", justify="left")
            lbl.pack(fill="x", pady=(1, 0))
            self._autowrap(lbl)

        chev = tk.Label(row, text="›", fg=C["subtext"], bg=C["surface"],
                        font=("Segoe UI", 13))
        chev.pack(side="right", padx=(8, 0))

        # The whole row opens the editor — a 12px chevron is a miss waiting to
        # happen, the same reason the impact panel's close strip is full width.
        def _open(_e=None):
            self._lib_state(kind)["editing"] = entry.get("id")
            self._lib_state(kind)["error"] = ""
            self._render_library(kind)

        for w in (card, row, col, chev) + tuple(col.winfo_children()):
            w.configure(cursor="hand2")
            w.bind("<Button-1>", _open)

    # ── Editor ───────────────────────────────────────────────────────────────

    def _lib_start_add(self, kind: str) -> None:
        state = self._lib_state(kind)
        state["editing"] = "new"
        state["error"] = ""
        self._render_library(kind)

    def _lib_close_editor(self, kind: str) -> None:
        state = self._lib_state(kind)
        state["editing"] = None
        state["error"] = ""
        self._render_library(kind)

    def set_ai_refiner(self, refiner) -> None:
        """The app hands over its AIRefiner so the vocab editor can offer AI
        mishearing suggestions. Optional — the editor degrades gracefully to a
        'add a key' message when it is absent or has no key."""
        self._ai_refiner = refiner

    def _lib_suggest_mishearings(self, f_term, f_sounds, link, err) -> None:
        """Ask the AI for likely mishearings of the current term and MERGE them
        into the sounds-like box for the user to review. Off the dictation path;
        best-effort; the user still has to Save. Never overwrites what they typed."""
        refiner = getattr(self, "_ai_refiner", None)
        term = " ".join(self._read_field(f_term).split())

        def _say(msg, colour=None):
            try:
                err.configure(text=msg, fg=colour or C["subtext"])
            except tk.TclError:
                pass

        if not term:
            return _say("Enter the word or phrase first.", C["error"])
        if refiner is None or not getattr(refiner, "is_available", False):
            return _say("Add an OpenRouter or Anthropic key in Settings to suggest.",
                        C["error"])

        try:
            link.configure(text="✨  Suggesting…", cursor="")
            link.unbind("<Button-1>")
        except tk.TclError:
            pass
        _say("")

        def _restore():
            try:
                link.configure(text="✨  Suggest mishearings", cursor="hand2")
                link.bind("<Button-1>", lambda _e: self._lib_suggest_mishearings(
                    f_term, f_sounds, link, err))
            except tk.TclError:
                pass

        def _work():
            try:
                cands = refiner.suggest_mishearings(term)
            except Exception as exc:
                print(f"[AppWindow] suggest_mishearings failed: {exc}")
                cands = []
            self._ui_after(0, lambda: _done(cands))

        def _done(cands):
            _restore()
            from text_expansion import validate_sounds_like
            try:
                existing = {l.strip().lower()
                            for l in self._read_field(f_sounds).splitlines()
                            if l.strip()}
            except tk.TclError:
                return
            add = []
            for c in cands:
                if c.lower() in existing or c.lower() == term.lower():
                    continue
                ok, _r = validate_sounds_like(c, term)
                if ok:
                    add.append(c)
                    existing.add(c.lower())
            if not add:
                return _say("No new suggestions, add any mishearings yourself.")
            try:
                cur = self._read_field(f_sounds).rstrip()
                merged = (cur + "\n" if cur else "") + "\n".join(add)
                f_sounds.delete("1.0", "end")
                f_sounds.insert("1.0", merged)
            except tk.TclError:
                return
            _say(f"Added {len(add)} suggestion{'' if len(add) == 1 else 's'}, "
                 "review and Save.")

        threading.Thread(target=_work, daemon=True,
                         name="vocab-suggest").start()

    def _draw_library_editor(self, holder: tk.Frame, kind: str,
                             entry) -> None:
        """Inline editor, in the row's own place. A dialog would be another
        Toplevel, and every Toplevel in this app has cost a Z-order or DPI bug."""
        state = self._lib_state(kind)
        is_new = entry is None
        entry = entry or {}
        card = self._card(holder, margin=(0, 4), inner_pad=(16, 14))

        def _field(label: str, value: str, *, multiline=False, height=4):
            tk.Label(card, text=label, fg=C["subtext"], bg=C["surface"],
                     font=("Segoe UI", 8), anchor="w").pack(fill="x",
                                                            pady=(6, 2))
            if multiline:
                w = tk.Text(card, height=height, wrap="word", bg=C["input_bg"],
                            fg=C["text"], insertbackground=C["text"],
                            relief="flat", bd=6, highlightthickness=0,
                            font=("Segoe UI", 9))
                w.insert("1.0", value)
            else:
                w = tk.Entry(card, bg=C["input_bg"], fg=C["text"],
                             insertbackground=C["text"], relief="flat",
                             font=("Segoe UI", 9), bd=6)
                w.insert(0, value)
            w.pack(fill="x")
            return w

        if kind == "vocabulary":
            f_term = _field("WORD OR PHRASE", entry.get("term") or "")
            f_sounds = _field(
                "SOUNDS LIKE  (one per line, optional)",
                "\n".join(entry.get("sounds_like") or []),
                multiline=True, height=3)
            # AI can propose how this term tends to be misheard — including the
            # common-word splits ("Vercel" -> "the cell") the automatic phonetic
            # net deliberately won't guess. Merged into the box for review, never
            # saved without the user. `err` is late-bound (created below) and only
            # read when the link is clicked, so referencing it here is safe.
            suggest = tk.Label(card, text="✨  Suggest mishearings",
                               fg=C["accent"], bg=C["surface"],
                               font=("Segoe UI", 8, "bold"), cursor="hand2",
                               anchor="w")
            suggest.pack(fill="x", pady=(5, 0))
            suggest.bind("<Enter>",
                         lambda _e: suggest.configure(fg=C["accent_hover"]))
            suggest.bind("<Leave>", lambda _e: suggest.configure(fg=C["accent"]))
            suggest.bind("<Button-1>", lambda _e: self._lib_suggest_mishearings(
                f_term, f_sounds, suggest, err))
            hint = ("Leave blank if it is already recognised. Add a line for "
                    "each way it comes out wrong.")
            fields = {"term": f_term, "sounds_like": f_sounds}
        else:
            f_name = _field("NAME", entry.get("name") or "")
            f_trigger = _field("WHEN I SAY", entry.get("trigger") or "")
            f_body = _field("INSERT THIS", entry.get("body") or "",
                            multiline=True, height=4)
            hint = ("The trigger is matched as a whole phrase, so it never "
                    "fires inside another word.")
            fields = {"name": f_name, "trigger": f_trigger, "body": f_body}

        hint_lbl = tk.Label(card, text=hint, fg=C["subtext"], bg=C["surface"],
                            font=("Segoe UI", 8), anchor="w", justify="left")
        hint_lbl.pack(fill="x", pady=(6, 0))
        self._autowrap(hint_lbl)

        err = tk.Label(card, text=state.get("error", ""), fg=C["error"],
                       bg=C["surface"], font=("Segoe UI", 8), anchor="w",
                       justify="left")
        err.pack(fill="x", pady=(4, 0))
        self._autowrap(err)

        actions = tk.Frame(card, bg=C["surface"])
        actions.pack(fill="x", pady=(10, 0))

        save = RoundedButton(
            actions, text="Save",
            command=lambda: self._lib_save(kind, entry, fields, err),
            fg=C["bg"], fill=C["accent"], font=("Segoe UI", 9, "bold"),
            padx=16, pady=7, radius=8)
        save.pack(side="left")
        save.bind("<Enter>", lambda _e: save.configure(bg=C["accent_hover"]))
        save.bind("<Leave>", lambda _e: save.configure(bg=C["accent"]))

        cancel = tk.Label(actions, text="Cancel", fg=C["subtext"],
                          bg=C["surface"], font=("Segoe UI", 9), cursor="hand2")
        cancel.pack(side="left", padx=(14, 0))
        cancel.bind("<Button-1>", lambda _e: self._lib_close_editor(kind))
        cancel.bind("<Enter>", lambda _e: cancel.configure(fg=C["text"]))
        cancel.bind("<Leave>", lambda _e: cancel.configure(fg=C["subtext"]))

        if not is_new:
            delete = tk.Label(actions, text="Delete", fg=C["error"],
                              bg=C["surface"], font=("Segoe UI", 9),
                              cursor="hand2")
            delete.pack(side="right")
            delete.bind("<Button-1>",
                        lambda _e: self._lib_delete(kind, entry.get("id")))
            delete.bind("<Enter>", lambda _e: delete.configure(fg="#ff8888"))
            delete.bind("<Leave>", lambda _e: delete.configure(fg=C["error"]))

        first = fields.get("term") or fields.get("name")
        if first is not None:
            try:
                first.focus_set()
            except tk.TclError:
                pass

    @staticmethod
    def _read_field(widget) -> str:
        if isinstance(widget, tk.Text):
            return widget.get("1.0", "end-1c")
        return widget.get()

    def _lib_save(self, kind: str, entry: dict, fields: dict, err) -> None:
        from text_expansion import validate_sounds_like, validate_trigger
        state = self._lib_state(kind)
        payload = dict(entry)

        def _fail(message: str) -> None:
            state["error"] = message
            try:
                err.configure(text=message)
            except tk.TclError:
                pass

        if kind == "vocabulary":
            term = " ".join(self._read_field(fields["term"]).split())
            if not term:
                return _fail("Enter the word or phrase.")
            variants = []
            for line in self._read_field(fields["sounds_like"]).splitlines():
                line = " ".join(line.split())
                if not line:
                    continue
                ok, reason = validate_sounds_like(line, term)
                if not ok:
                    return _fail(f"“{line}”, {reason}")
                variants.append(line)
            payload.update(term=term, sounds_like=variants)
        else:
            name = " ".join(self._read_field(fields["name"]).split())
            trigger = " ".join(self._read_field(fields["trigger"]).split())
            body = self._read_field(fields["body"]).strip()
            ok, reason = validate_trigger(trigger)
            if not ok:
                return _fail(reason)
            if not body:
                return _fail("Enter the text it should insert.")
            payload.update(name=name or trigger, trigger=trigger, body=body)

        try:
            import vocab_store
            saved = vocab_store.upsert(self._config, kind, payload,
                                       self._account_email())
        except Exception as exc:
            return _fail(f"Couldn't save: {exc}")

        only = self._lib_edited_here(kind, saved.get("id"))
        state["editing"] = None
        state["error"] = ""
        self._render_library(kind)
        self._sync_library(kind, only=only)
        self._refresh_library_counts()

    def _lib_delete(self, kind: str, entry_id) -> None:
        try:
            import vocab_store
            vocab_store.soft_delete(self._config, kind, entry_id,
                                    self._account_email())
        except Exception as exc:
            print(f"[UI] {kind} delete failed (non-fatal): {exc}")
        only = self._lib_edited_here(kind, entry_id)
        self._lib_close_editor(kind)
        self._sync_library(kind, only=only)
        self._refresh_library_counts()

    def _lib_edited_here(self, kind: str, entry_id):
        """A local edit settles anything waiting on that snippet. Returns what
        to push: only that snippet, because pushing the whole list would put
        this PC's older copy of a held or declined one over the account's."""
        if kind != "snippets":
            return None
        approvals = getattr(self, "_snippet_approvals", None)
        if approvals is not None:
            approvals.forget(self._account_email(), entry_id)
        return entry_id

    def _sync_library(self, kind: str, on_done=None, only=None) -> None:
        """Push this account's entries to Supabase, fire-and-forget. The local
        copy is already saved and already live, so a missing table or a dead
        connection costs nothing."""
        if self._db is None or not hasattr(self._db, "push_library"):
            if on_done:
                on_done(False)
            return

        import vocab_store
        owner = self._db._user_id
        entries = vocab_store.load_all(self._config, kind, self._account_email())
        if only is not None:
            entries = [e for e in entries if e.get("id") == only]

        def _worker():
            try:
                ok = self._db.push_library(kind, entries, user_id=owner) is True
            except Exception as exc:
                ok = False
                print(f"[UI] {kind} sync failed (non-fatal): {exc}")
            if on_done:
                self._ui_after(0, on_done, ok)

        threading.Thread(target=_worker, daemon=True,
                         name=f"{kind}-sync").start()

    def _refresh_library_counts(self) -> None:
        """Update the Learning cards' "12 words" summaries after an edit."""
        for kind, lbl in getattr(self, "_lib_count_labels", {}).items():
            if kind == "phrases":
                n = len(self._phrase_rows())
                unit = "phrase" if n == 1 else "phrases"
            else:
                singular, plural = self._LIB_SPECS[kind]["unit"]
                n = len(self._lib_entries(kind))
                unit = singular if n == 1 else plural
            held = len(self._lib_waiting(kind))
            try:
                lbl.configure(text=f"{n} {unit}"
                              + (f", {held} waiting" if held else ""))
            except tk.TclError:
                pass

    # ── Phrases you say often ───────────────────────
    #
    # A read-only library: nothing here was typed, so there is nothing to edit.
    # A phrase is either right (leave it) or wrong (forget it), which is why the
    # row carries a Forget action instead of opening an editor. The store is the
    # APP's, handed over by set_phrase_provider — building a second one against
    # the same file would mean a phrase forgotten here climbed straight back over
    # the threshold from the copy still in memory.

    def set_phrase_provider(self, provider) -> None:
        """`provider()` returns the live phrase_learning.PhraseStore, or None
        when the feature is off / the store could not be opened."""
        self._phrase_provider = provider

    def _phrase_store(self):
        provider = getattr(self, "_phrase_provider", None)
        if provider is None:
            return None
        try:
            return provider()
        except Exception as exc:
            print(f"[UI] phrase store unavailable (non-fatal): {exc}")
            return None

    def _phrase_rows(self) -> list:
        store = self._phrase_store()
        if store is None:
            return []
        try:
            return store.phrases()
        except Exception as exc:
            print(f"[UI] phrase list failed (non-fatal): {exc}")
            return []

    def _build_phrases_page(self, parent: tk.Frame) -> None:
        state = self._lib_state("phrases")

        head = tk.Frame(parent, bg=C["bg"])
        head.pack(fill="x", padx=20, pady=(0, 4))
        back = tk.Label(head, text="‹  Back", fg=C["subtext"], bg=C["bg"],
                        font=("Segoe UI", 10), cursor="hand2")
        back.pack(side="left")
        back.bind("<Button-1>", lambda _e: self._switch_dash_tab("learning"))
        back.bind("<Enter>", lambda _e: back.configure(fg=C["accent"]))
        back.bind("<Leave>", lambda _e: back.configure(fg=C["subtext"]))
        tk.Label(head, text="Phrases You Say Often", fg=C["text"], bg=C["bg"],
                 font=("Segoe UI", 11, "bold")).pack(side="left", padx=(14, 0))
        state["count_lbl"] = tk.Label(head, text="", fg=C["subtext"], bg=C["bg"],
                                      font=("Segoe UI", 9))
        state["count_lbl"].pack(side="right")

        blurb = tk.Label(
            parent,
            text=("Picked up from your own dictation, nothing to type. A "
                  "phrase you repeat, always heard clearly, is remembered and "
                  "then used to fix the times it comes out wrong. Kept on this "
                  "computer only."),
            fg=C["subtext"], bg=C["bg"], font=("Segoe UI", 8), anchor="w",
            justify="left")
        blurb.pack(fill="x", padx=20, pady=(0, 8))
        self._autowrap(blurb)

        tools = tk.Frame(parent, bg=C["bg"])
        tools.pack(fill="x", pady=(0, 2))
        forget_holder = tk.Frame(tools, bg=C["bg"])
        forget_holder.pack(side="right", padx=(0, 20))
        state["forget_all"] = self._surface_btn(
            forget_holder, "Forget all", self._phrases_forget_all,
            font=("Segoe UI", 9))
        state["forget_all"].pack()

        def _on_query(q: str) -> None:
            state["query"] = q
            self._render_phrases()

        # No inline search bar: the one top bar searches this page.
        state["search"] = None
        self._register_page_search("phrases", "Search phrases…", _on_query)

        body = tk.Frame(parent, bg=C["bg"])
        body.pack(fill="both", expand=True)
        pane = ScrollPane(body, bg=C["bg"], stepper=self._scroll_step)
        bar = ModernScrollbar(
            body, command=lambda *a: self._scrollbar_command(pane, *a))
        pane.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        pane.pack(side="left", fill="both", expand=True)
        state["pane"] = pane
        state["list"] = pane.content
        self._render_phrases()

    def _render_phrases(self, if_changed: bool = False) -> None:
        state = self._lib_state("phrases")
        holder = state.get("list")
        if holder is None:
            return
        rows = self._phrase_rows()
        key = self._list_key(rows, state.get("query", ""),
                             bool(getattr(self._config, "learned_phrases", True)))
        if (if_changed and key == state.get("drawn_key")
                and holder.winfo_children()):
            self._usearch_filter_hits = state.get("drawn_hits", 0)
            return

        def _draw():
            for child in holder.winfo_children():
                child.destroy()
            n = len(rows)
            if state.get("count_lbl") is not None:
                state["count_lbl"].configure(
                    text=f"{n} phrase" + ("" if n == 1 else "s"))
            query = state.get("query", "")
            shown = [r for r in rows
                     if not query or query in (r.get("phrase") or "").lower()]
            self._usearch_filter_hits = len(shown)
            state["drawn_key"] = key
            state["drawn_hits"] = len(shown)
            if not rows:
                self._draw_phrases_empty(holder)
                return
            if not shown:
                tk.Label(holder, text="No matches", fg=C["subtext"], bg=C["bg"],
                         font=("Segoe UI", 9)).pack(pady=24)
            for row in shown:
                self._draw_phrase_row(holder, row)

        self._atomic_ui(_draw)

    def _draw_phrases_empty(self, holder: tk.Frame) -> None:
        wrap = tk.Frame(holder, bg=C["bg"])
        wrap.pack(fill="x", pady=(40, 0))
        try:
            import ui_render
            ph = ui_render.icon_glyph(wrap, "mic", 34, C["border"], bg=C["bg"])
            if ph is not None:
                lbl = tk.Label(wrap, image=ph, bg=C["bg"])
                lbl.image = ph
                lbl.pack(pady=(0, 10))
        except Exception:
            pass
        on = bool(getattr(self._config, "learned_phrases", True))
        tk.Label(wrap, text="Nothing learned yet" if on else "Learning is off",
                 fg=C["text"], bg=C["bg"],
                 font=("Segoe UI", 11, "bold")).pack()
        sub = tk.Label(
            wrap,
            text=("Keep dictating. A phrase appears here once you have said it "
                  "a few times and the app heard it clearly every time."
                  if on else
                  "Turn Learn My Phrases back on in Settings and the app will "
                  "start picking up the phrases you repeat."),
            fg=C["subtext"], bg=C["bg"], font=("Segoe UI", 9), justify="center")
        sub.pack(pady=(4, 14), padx=30, fill="x")
        self._autowrap(sub)

    def _draw_phrase_row(self, holder: tk.Frame, row: dict) -> None:
        phrase = row.get("phrase") or ""
        said = int(row.get("count") or 0)
        card = self._card(holder, margin=(0, 4), inner_pad=(16, 12))
        line = tk.Frame(card, bg=C["surface"])
        line.pack(fill="x")

        col = tk.Frame(line, bg=C["surface"])
        col.pack(side="left", fill="x", expand=True)
        tk.Label(col, text=phrase, fg=C["text"], bg=C["surface"],
                 font=("Segoe UI", 10), anchor="w").pack(anchor="w")
        tk.Label(col, text="said " + str(said) + (" time" if said == 1 else " times"),
                 fg=C["subtext"], bg=C["surface"], font=("Segoe UI", 8),
                 anchor="w").pack(anchor="w", pady=(1, 0))

        forget = tk.Label(line, text="Forget", fg=C["subtext"], bg=C["surface"],
                          font=("Segoe UI", 9), cursor="hand2")
        forget.pack(side="right", padx=(8, 0))
        forget.bind("<Button-1>", lambda _e, p=phrase: self._phrases_forget(p))
        forget.bind("<Enter>", lambda _e: forget.configure(fg=C["error"]))
        forget.bind("<Leave>", lambda _e: forget.configure(fg=C["subtext"]))

    def _phrases_forget(self, phrase: str) -> None:
        store = self._phrase_store()
        if store is None:
            return
        try:
            store.forget(phrase)
        except Exception as exc:
            print(f"[UI] forget phrase failed (non-fatal): {exc}")
        self._render_phrases()
        self._refresh_library_counts()

    def _phrases_forget_all(self) -> None:
        """Two-step, in the button itself — this throws away weeks of learning
        and there is no undo, so it must not be one stray click away."""
        state = self._lib_state("phrases")
        btn = state.get("forget_all")
        if btn is None:
            return
        if not state.get("confirm_all"):
            state["confirm_all"] = True
            try:
                btn.configure(text="Sure?", fg=C["error"])
            except tk.TclError:
                pass
            if self._root:
                self._root.after(4000, self._phrases_forget_reset)
            return
        self._phrases_forget_reset()
        store = self._phrase_store()
        if store is not None:
            try:
                store.clear()
            except Exception as exc:
                print(f"[UI] clear phrases failed (non-fatal): {exc}")
        self._render_phrases()
        self._refresh_library_counts()

    def _phrases_forget_reset(self) -> None:
        state = self._lib_state("phrases")
        state["confirm_all"] = False
        btn = state.get("forget_all")
        if btn is not None:
            try:
                btn.configure(text="Forget all", fg=C["text"])
            except tk.TclError:
                pass

    def refresh_libraries(self) -> None:
        """Thread-safe redraw after a background sync pulled remote changes."""
        def _apply():
            self._refresh_library_counts()
            for kind in self._LIB_SPECS:
                if self._lib_state(kind).get("list") is not None:
                    self._render_library(kind)
        self._ui_after(0, _apply)

    # ── Update banner / toast ─────────────────────────────────────────────────

    def show_toast(self, message: str, duration_ms: int = 5000) -> None:
        """Thread-safe transient notification (bottom-right, auto-dismisses)."""
        if not self._root:
            return
        self._ui_after(0, lambda: show_toast(self._root, message, duration_ms))

    def show_action_toast(self, message: str, button_text: str,
                          on_click: Callable[[], None],
                          duration_ms: int = 30000) -> None:
        """Thread-safe toast with one action button (see show_action_toast)."""
        if not self._root:
            return
        self._ui_after(0, lambda: show_action_toast(
            self._root, message, button_text, on_click, duration_ms))

    def set_update_status(self, text: str) -> None:
        """Thread-safe update of the status label in the Settings version card.
        A cleared status after a failed run shows why it failed (until the
        next run starts) instead of going blank."""
        def _apply():
            lbl = getattr(self, "_update_status_lbl", None)
            if lbl is not None:
                shown, colour = text, C["accent"]
                if not text:
                    from updater import update_failure
                    from progress_bar import describe_update_failure
                    failed = describe_update_failure(update_failure())
                    if failed:
                        shown, colour = failed, C["error"]
                try:
                    lbl.configure(text=shown, fg=colour)
                except tk.TclError:
                    pass
            if text:
                self._start_update_progress()
        self._ui_after(0, _apply)

    # How long the poller waits for a just-clicked update's thread to start
    # before an idle updater means "nothing is running".
    _UPDATE_PROGRESS_GRACE_S = 3.0

    def _start_update_progress(self) -> None:
        """Show the update in flight in the Updates card (Tk thread only).
        Reads the one shared state, so a manual Update Now that joined the
        automatic run shows the same bar."""
        self._update_progress_since = time.monotonic()
        job = getattr(self, "_update_progress_job", None)
        if job is not None:
            # A slow idle poll may be queued: poll now so the bar shows at once.
            try:
                self._root.after_cancel(job)
            except (tk.TclError, RuntimeError):
                pass
        self._poll_update_progress()

    def _poll_update_progress(self) -> None:
        self._update_progress_job = None
        row = getattr(self, "_update_progress_row", None)
        if row is None or not self._root:
            return
        from updater import update_progress
        from progress_bar import describe_update
        p = update_progress()
        shown = describe_update(p)
        try:
            if shown is None:
                if self._update_progress_shown:
                    row.pack_forget()
                    self._update_progress_shown = False
                    self._sync_settings_scroll()
            else:
                frac, text = shown
                self._update_bar.set(frac)
                self._update_progress_lbl.configure(text=text)
                if not self._update_progress_shown:
                    row.pack(fill="x", pady=(8, 0))
                    self._update_progress_shown = True
                    self._sync_settings_scroll()
        except tk.TclError:
            return
        waiting = (time.monotonic() - getattr(self, "_update_progress_since", 0.0)
                   < self._UPDATE_PROGRESS_GRACE_S)
        if not (p.get("running") or p.get("phase") or waiting):
            return
        try:
            self._update_progress_job = self._root.after(
                250 if shown else 1000, self._poll_update_progress)
        except (tk.TclError, RuntimeError):
            pass

    def _sync_settings_scroll(self) -> None:
        cv = getattr(self, "_settings_cv", None)
        if cv is not None:
            self._queue_scrollregion_sync(cv)
            self._repaint(cv)

    def show_update_banner(self, version: str, download_url: str,
                           auto: bool = False) -> None:
        """Surface an available update inside the Updates card: coloured status
        on the version line plus one Update Now button. (Replaces the old
        separate banner card, which repeated the same message below the card
        and doubled its height.) With auto=True the wording reflects that the
        update installs itself; the button stays as a manual override."""
        if not self._root:
            return


        # Instance-level, not per-banner: re-opening the banner (a second
        # "Check for Updates") must not mint a fresh guard while a download
        # thread from the previous banner is still running.
        if not hasattr(self, "_update_in_flight"):
            self._update_in_flight = False

        def _set_downloading():
            self._update_in_flight = True
            self._start_update_progress()
            for btn in _btns:
                try:
                    btn.configure(text="Updating…", bg=C["subtext"], cursor="")
                    btn.unbind("<Button-1>")
                    btn.unbind("<Enter>")
                    btn.unbind("<Leave>")
                except Exception:
                    pass

        def _reset_btns(label="Update Now"):
            # Re-enable the button(s) after a failed attempt so the user can retry.
            self._update_in_flight = False
            for btn in _btns:
                try:
                    if not btn.winfo_exists():
                        continue
                    btn.configure(text=label, bg=C["accent"], cursor="hand2")
                    btn.bind("<Button-1>", _do_update)
                    btn.bind("<Enter>", lambda _e, b=btn: b.configure(bg=C["accent_hover"]))
                    btn.bind("<Leave>", lambda _e, b=btn: b.configure(bg=C["accent"]))
                except Exception:
                    pass

        def _do_update(_e=None):
            if self._update_in_flight:
                return
            from updater import run_auto_update, current_exe_path
            from update_now import update_target
            import threading
            exe_path = current_exe_path()
            if not exe_path:
                # Running from source — no frozen exe to swap; open the release page.
                import webbrowser
                from updater import manual_download_url
                webbrowser.open(manual_download_url())
                return
            # Set synchronously — the after(0) UI update alone left a gap where
            # a second click (from a re-opened banner) started a duplicate run.
            self._update_in_flight = True
            self._root.after(0, _set_downloading)

            def _status(msg):
                # The bar under the version line carries the detail; the
                # button only says an update is under way.
                self._ui_after(0, self._start_update_progress)

            def _log_event(stage, ok, detail):
                from updater import running_version
                if self._db:
                    self._db.log_update_event(
                        stage, from_version=self._version or "",
                        to_version=running_version(version), ok=ok, detail=detail)

            def _worker():
                # The installer route needs this release's installer details
                # in the release cache. A banner raised earlier (or by an older
                # check) can face a stale or empty cache, which made the run
                # fail at once and send people to the browser: re-read the
                # latest release first so the install happens in the app.
                want, url = update_target(version, download_url)
                # Drive the exact same proven flow as the automatic updater
                # (reliable LOCALAPPDATA download + retries + verified swap script)
                # instead of a separate hand-rolled download. is_idle=True +
                # idle_samples=1 makes it apply immediately, since the user asked
                # to update NOW rather than waiting for the next idle window.
                joined = run_auto_update(
                    want, url, exe_path,
                    is_idle=lambda: True,
                    on_status=_status,
                    poll_interval=0.0,
                    idle_samples=1,
                    on_event=_log_event,
                    apply_now=True,
                )
                if joined:
                    # The automatic updater is already downloading (or holds a
                    # verified download): it installs now instead of at idle.
                    # Starting a second download here is what once installed a
                    # half-written exe.
                    _status("Installing…")
                    return
                # run_auto_update only returns when the download failed after all
                # retries (on success apply_update replaces the exe and exits the
                # process). The update stays inside the app: never open the
                # browser (Ryan, 2026-11-20). Say why on the version line and
                # bring the button back as Try again.
                from updater import update_failure
                failed = update_failure()
                stage = failed.get("stage") or "unknown"
                _log_event("manual_update_failed", False,
                           f"in-place update failed at {stage}")
                from error_reporter import report_error
                report_error(
                    f"Manual 'Update Now' failed at {stage} for v{want}",
                    context={"version": want, "url": url,
                             "stage": stage,
                             "detail": failed.get("detail", "")},
                    user_email=getattr(self._auth, "user_email", None),
                )
                self.set_update_status("")
                self._ui_after(0, lambda: _reset_btns("Try again"))

            threading.Thread(target=_worker, daemon=True, name="in-app-update").start()

        _btns = []

        # ── Status on the version line ────────────────────────────────────────
        status = (f"Update {version} ready · installs when idle"
                  if auto else f"Update {version} ready")
        lbl = getattr(self, "_update_status_lbl", None)
        if lbl is not None:
            try:
                lbl.configure(text=status, fg=C["accent"])
            except tk.TclError:
                pass

        # ── Update Now button in the card ─────────────────────────────────────
        if hasattr(self, "_ver_update_row"):
            for w in self._ver_update_row.winfo_children():
                w.destroy()

            ver_btn = RoundedButton(
                self._ver_update_row,
                text="Update Now",
                fg=C["text"], fill=C["accent"],
                font=("Segoe UI", 9, "bold"),
                padx=14, pady=5,
            )
            ver_btn.pack(side="right")
            ver_btn.bind("<Button-1>", _do_update)
            ver_btn.bind("<Enter>", lambda _e: ver_btn.configure(bg=C["accent_hover"]))
            ver_btn.bind("<Leave>", lambda _e: ver_btn.configure(bg=C["accent"]))
            _btns.append(ver_btn)

            self._ver_update_row.pack(fill="x", pady=(6, 0))

        # The button row just grew the settings page. Re-measure the scroll
        # range once layout settles or the page bottom stays cut off by
        # exactly the row's height.
        self._sync_settings_scroll()

    # ── Post-update celebration popup ───────────────────────────────────────

    def show_update_celebration(self, prev_version: str, new_version: str,
                                product_name: str,
                                anchor: tuple = (0, 0)) -> None:
        """Centre-screen 'Echo updated to vX' card with a confetti burst.

        Same design as BrightLink's "You're on Growth" pop-up (update_card.py
        draws it); the confetti plays inside the card. Called from
        app._show_update_card, over whatever app is in front: `anchor` is a
        point on the monitor being worked on. Dismissed by "Got it", any click,
        or by itself after a while (held while the pointer is over the card).
        Never blocks the user and never takes the keyboard.
        """
        if not self._root:
            return
        import threading

        import update_card

        def _render():
            try:
                from popup import overlay_monitor
                drawn = getattr(self, "_update_card_drawn", None) or {
                    hover: update_card.draw_card(
                        prev_version, new_version, product_name, hover)
                    for hover in (False, True)}
                self._update_card_drawn = None
                mon = overlay_monitor(*anchor)
                scale = mon._ratio()[1] if mon is not None else 1.0
                pil = {hover: update_card.fit_card(img, scale, _UPDATE_CARD_KEY)
                       for hover, img in drawn.items()}
            except Exception as e:
                print(f"[App] Update card render failed (non-fatal): {e}")
                return
            self._ui_after(0, self._open_update_card,
                           prev_version, new_version, pil, mon, scale)

        threading.Thread(target=_render, daemon=True,
                         name="update-card").start()

    def prepare_update_card(self, prev_version: str, new_version: str,
                            product_name: str) -> None:
        """Draw the card now, so the key press that shows it later only has to
        size it. Call from a worker thread: about a second of PIL work."""
        import update_card
        self._update_card_drawn = {
            hover: update_card.draw_card(prev_version, new_version,
                                         product_name, hover)
            for hover in (False, True)}

    def close_update_card_at(self, x: int, y: int) -> None:
        """Take the card away if it covers a point the app is about to click
        (putting focus back in a text box). Callable from any thread."""
        card = getattr(self, "_update_card_open", None)
        if card is None:
            return
        left, top, right, bottom = card["rect"]
        if left <= x < right and top <= y < bottom:
            done = threading.Event()

            def _close():
                card["close"]()
                done.set()

            self._ui_after(0, _close)
            done.wait(0.3)

    def _open_update_card(self, prev_version: str, new_version: str,
                          pil: dict, mon=None, scale: float = 1.0) -> None:
        import update_card
        from PIL import ImageTk
        from popup import _NoContext, _RealPixels

        if not self._root:
            return
        root = self._root
        # The card opens on the screen being worked on, which can have another
        # display scale than the dashboard's: like the pill, it is a real-pixel
        # window drawn at that screen's scale. Pending layout is flushed in the
        # app's own context first (see popup._make_window).
        root.update_idletasks()
        ctx = _RealPixels() if mon is not None else _NoContext()
        with ctx:
            self._build_update_card(
                root, update_card, ImageTk, prev_version, new_version, pil,
                mon, scale)

    def _build_update_card(self, root, update_card, ImageTk, prev_version: str,
                           new_version: str, pil: dict, mon, scale: float) -> None:
        pop = tk.Toplevel(root)
        pop.withdraw()
        pop.title(f"{brand.PRODUCT_NAME} Update")   # never drawn: no title bar
        pop.overrideredirect(True)
        pop.attributes("-topmost", True)
        pop.attributes("-toolwindow", True)
        # The key colour is visible only at the four rounded corners.
        _SEE_THROUGH = _UPDATE_CARD_KEY
        pop.configure(bg=_SEE_THROUGH)
        pop.attributes("-transparentcolor", _SEE_THROUGH)
        pop.attributes("-alpha", 0.0)

        _DISMISS_MS = 9000
        _MAX_HOLD_MS = 30000
        opened = time.monotonic()
        _FRAME_MS = 16

        n_rows = len(update_card.card_rows(prev_version, new_version))
        imgs = {
            hover: ImageTk.PhotoImage(pil[hover], master=pop)
            for hover in (False, True)
        }
        cw = imgs[False].width()
        ch = imgs[False].height()
        canvas = tk.Canvas(pop, width=cw, height=ch,
                           highlightthickness=0, bd=0, bg=_SEE_THROUGH)
        canvas.pack(fill="both", expand=True)
        card_id = canvas.create_image(0, 0, image=imgs[False], anchor="nw")
        pop._card_imgs = imgs  # keep the images alive with the window
        bx0, by0, bx1, by1 = (n * scale for n in update_card.button_box(n_rows))
        # The confetti runs at 1x and is drawn at the card's scale.
        conf = update_card.Confetti((update_card.CARD_W,
                                     update_card.card_height(n_rows)))

        def _shape(p):
            return [n * scale for n in update_card.Confetti.shape(p)]

        piece_ids: dict[int, int] = {}
        state = {"closing": False, "hover": False, "over_card": False}

        def _draw_pieces():
            live = {p["id"] for p in conf.pieces}
            for piece_id in piece_ids.keys() - live:
                canvas.delete(piece_ids.pop(piece_id))
            for p in conf.pieces:
                pid = piece_ids.get(p["id"])
                if pid is None:
                    make = canvas.create_oval if p["round"] else canvas.create_polygon
                    pid = make(*_shape(p), fill=p["colour"], outline="")
                    piece_ids[p["id"]] = pid
                canvas.coords(pid, *_shape(p))
                alpha = update_card.Confetti.opacity(p)
                if alpha < 1:
                    from PIL import ImageColor
                    rgb = ImageColor.getrgb(p["colour"])
                    base = ImageColor.getrgb(update_card.SURFACE)
                    fade = tuple(round(a * alpha + b * (1 - alpha)) for a, b in zip(rgb, base))
                    canvas.itemconfigure(pid, fill="#%02x%02x%02x" % fade)

        clock = {"t": time.perf_counter()}

        def _tick():
            try:
                # Real elapsed time, not the frame target: a see-through window
                # repaints at ~25-40 ms a frame, and a fixed step made the
                # burst crawl in slow motion behind the card.
                now = time.perf_counter()
                dt = min(0.1, max(0.001, now - clock["t"]))
                clock["t"] = now
                active = conf.step(dt)
                _draw_pieces()
                if active and not state["closing"]:
                    pop.after(_FRAME_MS, _tick)
            except tk.TclError:
                pass

        def _dismiss(_ev=None):
            if state["closing"]:
                return
            state["closing"] = True

            def _fade(a):
                try:
                    a -= 0.1
                    if a <= 0:
                        pop.destroy()
                        return
                    pop.attributes("-alpha", a)
                    pop.after(16, _fade, a)
                except tk.TclError:
                    pass
            _fade(GLASS_ALPHA)

        def _auto_dismiss():
            # Held while the pointer rests on the card, so it never vanishes
            # while someone is reading it. Not for ever: it can open under a
            # pointer nobody is holding.
            if (state["over_card"]
                    and time.monotonic() - opened < _MAX_HOLD_MS / 1000):
                try:
                    pop.after(1500, _auto_dismiss)
                except tk.TclError:
                    pass
                return
            _dismiss()

        def _on_motion(ev):
            on_btn = bx0 <= ev.x <= bx1 and by0 <= ev.y <= by1
            state["over_card"] = True
            if on_btn != state["hover"]:
                state["hover"] = on_btn
                canvas.itemconfigure(card_id, image=imgs[on_btn])
                canvas.configure(cursor="hand2" if on_btn else "")

        def _on_leave(_ev):
            state["over_card"] = False
            if state["hover"]:
                state["hover"] = False
                canvas.itemconfigure(card_id, image=imgs[False])
                canvas.configure(cursor="")

        canvas.bind("<Motion>", _on_motion)
        canvas.bind("<Leave>", _on_leave)
        canvas.bind("<Button-1>", _dismiss)
        pop.bind("<Escape>", _dismiss)

        left, top, right, bottom = (
            mon.work if mon is not None
            else (0, 0, root.winfo_screenwidth(), root.winfo_screenheight()))
        px = left + (right - left - cw) // 2
        py = top + (bottom - top - ch) // 2
        pop.geometry(f"{cw}x{ch}+{px}+{py}")
        pop.update_idletasks()
        # Someone is usually dictating into another app when this opens: it must
        # never become the active window, or their words land nowhere.
        from popup import show_without_focus
        show_without_focus(pop)
        corners = [(px, py), (px + cw, py + ch)]
        if mon is not None:
            corners = [mon.scaled_point(*c) for c in corners]

        def _close_now():
            _dismiss()
            try:
                pop.withdraw()
            except tk.TclError:
                pass
            _gone()

        def _gone(ev=None):
            # Tracked until it has really left the screen: a card still fading
            # out takes clicks like any other window.
            if (ev is None or ev.widget is pop) and self._update_card_open is card:
                self._update_card_open = None

        card = {"rect": (*corners[0], *corners[1]), "close": _close_now}
        self._update_card_open = card
        pop.bind("<Destroy>", _gone, add="+")
        try:
            from popup import _apply_popup_corners
            _apply_popup_corners(pop.winfo_id())
        except (ImportError, OSError, tk.TclError) as exc:
            import logging
            logging.getLogger(__name__).warning("Popup corner rounding unavailable: %s", exc)

        def _fade_in(a):
            try:
                if state["closing"]:
                    return
                a = min(GLASS_ALPHA, a + 0.14)
                pop.attributes("-alpha", a)
                if a < GLASS_ALPHA:
                    pop.after(16, _fade_in, a)
            except tk.TclError:
                pass

        _fade_in(0.0)
        _draw_pieces()
        pop.after(_FRAME_MS, _tick)
        pop.after(_DISMISS_MS, _auto_dismiss)

    # ── Auth callbacks ────────────────────────────────────────────────────────

    def _fire_authenticated(self) -> None:
        threading.Thread(
            target=self._on_authenticated, args=(self._auth,), daemon=True
        ).start()

    def _start_session_restore_retry(self) -> None:
        """Retry restoring a saved session in the background (see run())."""
        threading.Thread(
            target=self._session_restore_retry_loop,
            daemon=True, name="session-restore-retry",
        ).start()

    # Retry cadence: short at first so a cold boot recovers in seconds once the
    # network appears, then stretching out. Trailing value repeats through the
    # burst (~13 min), after which the loop settles at a steady once-a-minute
    # retry FOREVER — see below for why it must never stop.
    _RESTORE_BACKOFF = (2, 3, 5, 8, 12, 20, 30)
    _RESTORE_STEADY_GAP = 60
    _RESTORE_BURST_ATTEMPTS = 30

    def _session_restore_retry_loop(self) -> None:
        import time
        try:
            self._auth.note("--- boot: returning user — restoring saved session ---")
        except Exception:
            pass
        # This loop IS the startup session restore (main() no longer blocks on
        # it — the network token refresh used to delay first paint by seconds).
        # First attempt fires immediately; the burst covers a slow reconnect
        # after a cold boot. The loop must NEVER give up while a saved session
        # exists: the old 30-attempt budget expired after ~13 min, and on a
        # machine whose network flaps in blackhole windows after boot (measured
        # live 2026-08-13: reboot 13:01, NETLOGON dead at 13:01:20, link still
        # dropping in 30-60s windows half an hour later) every burst attempt
        # landed in a bad window — leaving the app at the login form for the
        # rest of the session with a perfectly valid session file on disk.
        # After the burst it retries quietly once a minute; a signed-in user
        # eventually gets their dashboard without touching anything. Stops
        # only when the session becomes valid, the file is cleared (definitive
        # auth failure / sign-out), or a manual sign-in lands (which makes
        # is_authenticated true → promote → return).
        attempt = 0
        while True:
            if attempt:
                gaps = self._RESTORE_BACKOFF
                if attempt <= self._RESTORE_BURST_ATTEMPTS:
                    gap = gaps[min(attempt - 1, len(gaps) - 1)]
                else:
                    gap = self._RESTORE_STEADY_GAP
                time.sleep(gap)
            if self._auth.is_authenticated or self._needs_code():
                # An earlier attempt (or the late-landing worker) already signed
                # us in. Promote — returning without promoting is what left the
                # app authenticated with the login form still on screen.
                self._ui_after(0, self._promote_restored_session)
                return
            if not self._auth.has_saved_session():
                self._ui_after(0, self._reveal_login_now)
                return  # file cleared → invalid session, leave login up
            try:
                if self._auth.try_restore_session():
                    self._ui_after(0, self._promote_restored_session)
                    return
            except Exception:
                pass
            attempt += 1
            # No burst-reveal any more: while a valid session file exists the
            # splash stays up and this loop keeps trying (the "Sign in manually"
            # escape on the splash is the way out for anyone who won't wait).
            # The form is only forced up when a definitive auth failure clears
            # the file — handled at the top of the loop and in
            # _reveal_login_if_pending. This is what stops a slow-network boot
            # from reading as a forced re-sign-in.

    def _promote_restored_session(self) -> None:
        """Main-thread: a background retry restored the session — switch to the
        dashboard and boot services, exactly as a startup restore would have.
        A restored session that still owes its two-factor code goes to the
        code page instead, and nothing starts until the code is right."""
        if self._needs_code():
            try:
                self._auth.note("restored session owes its two-factor code "
                                "→ code page")
            except Exception:
                pass
            if not getattr(self, "_login_visible", False):
                self._switch_to_login()
            elif not getattr(self._login_ui, "_step_active", False):
                self._login_ui.show_second_step()
            return
        if not self._auth.is_authenticated:
            return
        try:
            self._auth.note("promoted: auto sign-in succeeded → dashboard")
        except Exception:
            pass
        self._switch_to_dashboard()
        self._fire_authenticated()

    def _needs_code(self) -> bool:
        return bool(getattr(self._auth, "needs_second_step", False))

    def _do_sign_action(self) -> None:
        if self._auth.is_authenticated and self._auth.user_email:
            self._do_sign_out()
        else:
            self._do_sign_in()

    def _do_sign_out(self) -> None:
        if not (self._auth.is_authenticated and self._auth.user_email):
            return
        import tkinter.messagebox as mb
        if not mb.askyesno("Sign Out", "Are you sure you want to sign out?",
                           parent=self._root):
            return
        self._on_sign_out()
        self._switch_to_login()

    def _show_login_screen(self, after_login=None, after_cancel=None) -> None:
        """Hide main window, show login as the primary screen, restore on success."""
        from login_window import LoginWindow, WINDOW_W as LW, WINDOW_H as LH
        mon_l, mon_t, mon_r, mon_b = _monitor_work_area(self._root)
        # Set root geometry to login size, centred on the monitor the app is on,
        # before withdrawing — LoginWindow positions its Toplevel relative to
        # the parent, so a primary-screen centre would drag it across displays.
        self._root.geometry(f"{LW}x{LH}"
                            f"+{mon_l + (mon_r - mon_l - LW) // 2}"
                            f"+{mon_t + (mon_b - mon_t - LH) // 2}")
        self._root.withdraw()

        def _on_success(auth):
            self._root.deiconify()
            self._login_visible = False
            self._show_dashboard()
            self._apply_auth_ui()
            # Same heal the embedded path gets — this route bypasses
            # _atomic_ui, so nothing else invalidates the resized window.
            self._repaint_all(erase=True)
            try:
                self._root.after(0, lambda: self._repaint_all(erase=True))
            except tk.TclError:
                pass
            self._fire_authenticated()
            if after_login:
                after_login(auth)

        def _on_cancel():
            if after_cancel:
                after_cancel()
            else:
                self._do_quit()

        LoginWindow(self._auth, on_success=_on_success, on_cancel=_on_cancel).run(parent=self._root)

    def _apply_auth_ui(self) -> None:
        """Synchronise every account control with the live auth state."""
        feedback = getattr(self, "_fb", None)
        if feedback and feedback.get("owner") != getattr(self._db, "_user_id", None):
            self._close_feedback()
        email = self._auth.user_email or ""
        signed_in = bool(self._auth.is_authenticated and email)
        account_text = email if signed_in else "Not signed in"
        action_text = "Sign Out" if signed_in else "Sign In"
        if hasattr(self, "_email_display"):
            self._email_display.configure(text=account_text)
        if hasattr(self, "_settings_email_lbl"):
            self._settings_email_lbl.configure(text=account_text)
        if hasattr(self, "_sign_btn"):
            self._sign_btn.configure(text=action_text)
        self._refresh_spacing_btn()
        if hasattr(self, "_cloud_del_row"):
            self._cloud_update_delete_row()
        if hasattr(self, "_settings_auth_btn"):
            self._settings_auth_btn.configure(
                text=action_text, fg=C["error"] if signed_in else C["accent"])

    def _do_sign_in(self) -> None:
        """Sign In from a signed-out dashboard.

        Shown as the one sign-in window with the dashboard hidden behind it
        (_show_login_screen), never as a dialog stacked on the dashboard:
        that left the dashboard's own title bar showing above the dialog's
        (Ryan, 20 Nov 2026). Closing it brings the dashboard straight back."""

        def _after_login(auth):
            if self._on_sign_in:
                threading.Thread(target=self._on_sign_in, args=(auth,), daemon=True).start()

        try:
            before = self._root.geometry()
        except tk.TclError:
            before = ""

        def _after_cancel():
            try:
                if before:
                    self._root.geometry(before)
                self._root.deiconify()
                self._apply_auth_ui()
            except tk.TclError:
                pass

        self._show_login_screen(after_login=_after_login, after_cancel=_after_cancel)

    def _do_quit(self) -> None:
        self._on_quit()
        if self._root:
            self._root.destroy()

    def _hide(self) -> None:
        try:
            self._stop_history_playback(redraw=False)
        except Exception:
            pass
        # Closing the window mid-capture would leave the hotkeys suspended with
        # no visible recorder to cancel — the app would look completely dead.
        self._cancel_hotkey_capture()
        self._root.withdraw()

    def _showing_at(self, size: tuple) -> bool:
        """True when the window is on screen, not maximised, at exactly `size`
        and no other size is still waiting to be applied."""
        if getattr(self, "_pending_geometry", None):
            return False
        try:
            return (bool(self._root.winfo_ismapped())
                    and self._root.state() == "normal"
                    and (self._root.winfo_width(),
                         self._root.winfo_height()) == tuple(size)
                    and getattr(self, "_grow_pending", None) is None)
        except (tk.TclError, AttributeError):
            return False

    def _resize(self, w: int, h: int) -> None:
        # Record the programmatic size FIRST: the geometry call fires
        # <Configure> synchronously and _on_root_configure must not read it
        # as a user drag.
        self._applied_size = (w, h)
        # Centre on the monitor the window is ALREADY on. Centring against
        # winfo_screenwidth/height (primary-only) teleported the window back to
        # the main display on every resize when it lived on a second screen.
        mon_l, mon_t, mon_r, mon_b = _monitor_work_area(self._root)
        x  = mon_l + (mon_r - mon_l - w) // 2
        y  = mon_t + (mon_b - mon_t - h) // 2
        geo = f"{w}x{h}+{x}+{y}"
        if getattr(self, "_in_atomic", False):
            # Inside an _atomic_ui freeze — defer the actual geometry change
            # until redraw is back on (see _atomic_ui): resizing while frozen
            # leaves the newly-packed frame unmapped (white strip on the grow).
            self._pending_geometry = geo
            return
        self._root.geometry(geo)

    # ── Rounded search bar ───────────────────────────────────────────────────

    def _search_bar(self, parent: tk.Frame, placeholder: str, on_change,
                    *, padx=20, pady=(0, 10), height: int = 34):
        """Rounded search field with a magnifier, placeholder and accent focus
        ring. `on_change(query_lower)` fires 90ms after the last keystroke.

        One control for History, Custom Vocabulary and Snippets: three
        hand-rolled copies would drift apart the first time one of them was
        restyled. Returns the Entry so a caller can clear or focus it.
        """
        cv = tk.Canvas(parent, height=height, bg=C["bg"],
                       highlightthickness=0, bd=0)
        cv.pack(fill="x", padx=padx, pady=pady)
        inner = tk.Frame(cv, bg=C["input_bg"])

        mag = tk.Canvas(inner, width=18, height=18, bg=C["input_bg"],
                        highlightthickness=0, bd=0)
        mag.create_oval(4, 4, 12, 12, outline=C["subtext"], width=1.5)
        mag.create_line(11.5, 11.5, 15.5, 15.5, fill=C["subtext"], width=1.5,
                        capstyle="round")
        mag.pack(side="left", padx=(12, 6))

        entry = tk.Entry(inner, bg=C["input_bg"], fg=C["subtext"], relief="flat",
                         bd=0, highlightthickness=0, insertbackground=C["text"],
                         font=("Segoe UI", 9))
        entry.insert(0, placeholder)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 12))

        # Inset 2px so the Canvas-drawn rounded outline stays visible.
        win = cv.create_window(2, height // 2, window=inner, anchor="w")
        state = {"focus": False, "job": None}

        def _draw(_e=None):
            w = cv.winfo_width()
            if w <= 1:
                return
            cv.delete("bg")
            _rr(cv, 1, 1, w - 1, height - 1, 8, fill=C["input_bg"],
                outline=C["accent"] if state["focus"] else C["border"],
                width=1, tags="bg")
            cv.tag_lower("bg")
            cv.itemconfigure(win, width=w - 4)

        cv.bind("<Configure>", _draw)

        def _focus_in(_e):
            if entry.get() == placeholder:
                entry.delete(0, "end")
                entry.configure(fg=C["text"])
            state["focus"] = True
            _draw()

        def _focus_out(_e):
            state["focus"] = False
            _draw()
            if not entry.get().strip():
                entry.delete(0, "end")
                entry.insert(0, placeholder)
                entry.configure(fg=C["subtext"])

        def _key(_e):
            raw = entry.get()
            query = "" if raw == placeholder else raw.strip().lower()
            if state["job"] is not None:
                try:
                    self._root.after_cancel(state["job"])
                except tk.TclError:
                    pass
            state["job"] = self._root.after(90, lambda: on_change(query))

        entry.bind("<FocusIn>", _focus_in)
        entry.bind("<FocusOut>", _focus_out)
        entry.bind("<KeyRelease>", _key)
        cv.bind("<Button-1>", lambda _e: entry.focus_set())
        return entry

    # ── Rounded card ─────────────────────────────────────────────────────────

    def _card(self, parent: tk.Frame, inner_pad=(18, 14),
              radius: int = 10, margin=(0, 8)) -> tk.Frame:
        """Return an inner Frame sitting inside a rounded-corner Canvas card.

        Geometry sync is coalesced to ONE after_idle pass per layout change.
        The old handler called update_idletasks() inside <Configure>, which
        re-entered the layout engine mid-blit and was the direct cause of the
        torn/ghosted settings page (duplicated rows, stray floating labels).
        """
        cv = tk.Canvas(parent, bg=C["bg"], highlightthickness=0, bd=0)
        cv.pack(fill="x", padx=20, pady=margin)
        px, py = inner_pad
        inner = tk.Frame(cv, bg=C["surface"])
        wid = cv.create_window(px, py, window=inner, anchor="nw")
        state = {"job": None, "last": (0, 0)}

        def _sync_now():
            state["job"] = None
            try:
                cw = cv.winfo_width()
                fh = inner.winfo_reqheight()
            except tk.TclError:
                return
            if cw < 2 or fh < 2:
                return
            if (cw, fh) == state["last"]:
                return  # settled — skip the redraw and stop the Configure echo
            state["last"] = (cw, fh)
            ch = fh + 2 * py
            cv.configure(height=ch)
            cv.coords(wid, px, py)
            cv.itemconfigure(wid, width=max(1, cw - 2 * px))
            cv.delete("bg")
            img = None
            try:
                import ui_render
                img = ui_render.round_rect(cv, cw, ch, radius, C["surface"],
                                           C["border"], 1, C["bg"])
            except Exception:
                img = None
            if img is not None:
                cv.create_image(0, 0, image=img, anchor="nw", tags="bg")
            else:
                _rr(cv, 0, 0, cw - 1, ch - 1, radius,
                    fill=C["surface"], outline=C["border"], tags="bg")
            cv.tag_lower("bg")

        def sync(_=None):
            if state["job"] is None:
                try:
                    state["job"] = cv.after_idle(_sync_now)
                except tk.TclError:
                    pass

        cv.bind("<Configure>", sync)
        inner.bind("<Configure>", sync)
        return inner

    # ── Widget helpers ────────────────────────────────────────────────────────

    def _surface_btn(self, parent, text, cmd, **kw) -> SurfaceButton:
        """The app's plain button: a flat rounded rectangle sized to its
        label, accent on hover. Hover lives in the widget, so a call site
        must never bind <Enter>/<Leave> on one -- a widget-level bind
        REPLACES the widget's own handler."""
        kw.setdefault("fg", C["text"])
        kw.setdefault("fill", C["surface_hover"])
        kw.setdefault("font", ("Segoe UI", 10))
        kw.setdefault("padx", 16)
        kw.setdefault("pady", 8)
        return SurfaceButton(parent, text=text, command=cmd, **kw)

    def _hotkey_btn(self, parent, text, cmd=None, **kw) -> SurfaceButton:
        """The Hotkey tab's shortcut buttons. Deliberately the plain button,
        not the glass one: the glass treatment belongs to the keycaps above
        them, and two glass slabs stacked in a 161px column read as one.
        Sized to its label, so the pair sits left-aligned in the column
        rather than stretching across it.
        """
        return self._surface_btn(parent, text, cmd, **kw)

    def _glass_btn(self, parent, text, cmd=None, icon="",
                   icon_color=None, **kw) -> GlassButton:
        """The CRM's glass button. Hover, lift, sheen and press all live in
        the widget, so call sites never bind <Enter>/<Leave> on one -- a
        widget-level bind REPLACES the widget's own handler and would kill
        the hover."""
        kw.setdefault("fg", C["text"])
        kw.setdefault("subfg", _GLASS_MUTED)
        kw.setdefault("font", ("Segoe UI", 9))
        kw.setdefault("padx", 5)
        kw.setdefault("pady", 5)
        return GlassButton(parent, text=text, command=cmd, icon=icon,
                           icon_size=13, icon_color=icon_color, **kw)

    # The Save button has two faces. Disarmed it is a statement of fact --
    # a grey "Saved" -- because there is nothing to save; armed it is an
    # accent "Save" you can press. Same widget, and both labels measure
    # narrower than the column, so the row never reflows between them.
    SAVE_IDLE  = "Saved"
    SAVE_ARMED = "Save"

    def _save_btn_new(self, parent) -> SurfaceButton:
        return self._surface_btn(
            parent, self.SAVE_IDLE, None,
            fg=C["subtext"], fill=C["border"],
            font=("Segoe UI", 10, "bold"), hover=C["accent_hover"],
            cursor="",
        )

    def _arm_save(self, btn, cmd) -> None:
        btn.configure(text=self.SAVE_ARMED, bg=C["accent"], fg=C["text"],
                      cursor="hand2", command=cmd)

    def _disarm_save(self, btn) -> None:
        btn.configure(text=self.SAVE_IDLE, bg=C["border"], fg=C["subtext"],
                      cursor="", command=None)

    @staticmethod
    def _autowrap(lbl: tk.Label, pad: int = 4) -> tk.Label:
        """Keep a Label's wraplength tracking its real width so text reflows
        when the window is resized (fixed wraplengths either clipped at narrow
        widths or wasted space at wide ones). The label must be packed with
        fill='x' so its width follows the card."""
        state = {"w": 0}

        def _on_cfg(e):
            w = max(e.width - pad, 60)
            if abs(w - state["w"]) > 2:
                state["w"] = w
                try:
                    lbl.configure(wraplength=w)
                except tk.TclError:
                    pass

        lbl.bind("<Configure>", _on_cfg)
        return lbl

    def _ghost_btn(self, parent, text, cmd) -> tk.Label:
        btn = tk.Label(
            parent, text=text,
            fg=C["subtext"], bg=C["bg"],
            font=("Segoe UI", 9), cursor="hand2",
        )
        btn.bind("<Button-1>", lambda _e: cmd())
        btn.bind("<Enter>",    lambda _e: btn.configure(fg=C["text"]))
        btn.bind("<Leave>",    lambda _e: btn.configure(fg=C["subtext"]))
        return btn
