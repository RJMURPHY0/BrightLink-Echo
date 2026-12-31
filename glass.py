"""How see-through Echo's floating surfaces are.

Ryan (24 Nov 2026): the recording pill, the pop-up panel and the notices get a
slightly see-through glass look, "not too much". Near-solid on purpose: white
text and the orange bars must read clearly over any page behind them.

Ryan (31 Dec 2026): the colours behind should come through the pill and the
pop-up, but never readable writing. Frost does that: a second window exactly
behind the pop-up, painted with a soft wash of the colours around it, so what
shows through the pop-up is only ever colour.

Windows' own blur is not used. On Ryan's laptop every mode of it (acrylic,
blur-behind, system backdrop) drew one flat black or grey box with
transparency effects on and mains power (measured 31 Dec 2026), and nothing
tells the app when that happens.

Privacy: Windows averages the screen down to at most 16 colours before the app
reads anything. They live in memory while the pop-up is up; nothing is saved,
logged or sent.
"""

import ctypes
from ctypes import wintypes as W
from typing import Optional

import snapshot_cover as _sc

# Sharp page behind: the notices, and the pop-up if the wash cannot be made.
GLASS_ALPHA = 0.9
# Only colour behind (the pill, the badge and the pop-up panel).
FROST_ALPHA = 0.84

_WS_EX_TOPMOST = 0x00000008
_GW_HWNDNEXT = 2
_HALFTONE = 4               # StretchBlt mode that averages instead of dropping
_STRIP = 24                 # real px of page read above and below the pop-up
_GAP = 12                   # skipped next to it: its own edge and shadow
_PATCH = 110                # one patch of colour per this many real px, 2 to 8
_CORNER = 26                # corner circle, just rounder than the pop-up's
# Before the first reading: the pop-up's own background, so it looks solid.
_PLAIN = (2, bytes((0x2b, 0x2b, 0x2b, 255)) * 4)


def _api():
    u32, g32 = _sc._load()
    if not getattr(_api, "ready", False):
        u32.GetWindowRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
        u32.SetWindowRgn.argtypes = [W.HWND, W.HRGN, W.BOOL]
        g32.CreateRoundRectRgn.restype = W.HRGN
        g32.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
        g32.SetStretchBltMode.argtypes = [W.HDC, ctypes.c_int]
        g32.StretchBlt.argtypes = ([W.HDC] + [ctypes.c_int] * 4
                                   + [W.HDC] + [ctypes.c_int] * 4 + [W.DWORD])
        _api.ready = True
    return u32, g32


def colours_around(box: tuple, work: tuple) -> Optional[tuple]:
    """(columns, BGRA bytes of a columns x 2 picture): the average colours
    just above and just below `box`, inside the monitor's work area. Real
    pixels, so call it inside popup._RealPixels; any thread. None if nothing
    could be read."""
    left, right = max(box[0], work[0]), min(box[2], work[2])
    if right - left < 8:
        return None
    cols = max(2, min(8, (right - left) // _PATCH))
    u32, g32 = _api()
    screen = u32.GetDC(None)
    mem = g32.CreateCompatibleDC(screen)
    bmp, bits = _sc._dib(g32, mem, cols, 1)
    old = g32.SelectObject(mem, bmp) if bmp else None
    rows = []
    try:
        if not bmp or not bits.value:
            return None
        g32.SetStretchBltMode(mem, _HALFTONE)
        for top in (box[1] - _GAP - _STRIP, box[3] + _GAP):
            if top < work[1] or top + _STRIP > work[3]:
                continue        # off the page: the taskbar or another screen
            if g32.StretchBlt(mem, 0, 0, cols, 1, screen, left, top,
                              right - left, _STRIP, _sc._SRCCOPY):
                g32.GdiFlush()
                rows.append(ctypes.string_at(bits.value, cols * 4))
    finally:
        if old:
            g32.SelectObject(mem, old)
        if bmp:
            g32.DeleteObject(bmp)
        g32.DeleteDC(mem)
        u32.ReleaseDC(None, screen)
    return (cols, rows[0] + rows[-1]) if rows else None


def wash(colours: tuple, w: int, h: int) -> bytes:
    """The colours spread softly over w x h, as BGRA bytes."""
    from PIL import Image
    cols, data = colours
    # RGBX, not RGBA: Windows leaves the alpha bytes at 0, and an RGBA resize
    # weights every colour by them, which turned the whole wash black.
    return Image.frombytes("RGBX", (cols, 2), data).resize(
        (w, h), Image.BICUBIC).tobytes()


class Frost:
    """The wash behind the pop-up. Make and call it on the Tk thread, inside
    popup._RealPixels, so it matches the pop-up at any display scaling.
    `hwnd` is 0 if Windows refused the window; the caller keeps GLASS_ALPHA."""

    def __init__(self):
        self.hwnd = 0
        self._colours = _PLAIN
        self._drawn = None          # (size, colours) on the window now
        try:
            self._u32, self._g32 = _api()
            wash(_PLAIN, 2, 2)      # loads the imaging library (80 ms) now,
                                    # not on the first key press
            self.hwnd = int(self._u32.CreateWindowExW(
                _sc._WS_EX_LAYERED | _sc._WS_EX_TRANSPARENT
                | _sc._WS_EX_NOACTIVATE | _sc._WS_EX_TOOLWINDOW
                | _WS_EX_TOPMOST,
                "Static", "", _sc._WS_POPUP, 0, 0, 1, 1,
                None, None, None, None) or 0)
        except Exception as exc:
            print(f"[Glass] no colour wash behind the pop-up: {exc!r}")

    def _rect(self, hwnd: int) -> Optional[tuple]:
        r = W.RECT()
        if not self._u32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
        return (r.left, r.top, r.right, r.bottom)

    def set_colours(self, colours: Optional[tuple]) -> None:
        """New colours, drawn by the next follow(). None = solid look."""
        self._colours = colours or _PLAIN

    def follow(self, top: int) -> None:
        """Sit exactly behind window `top`. Cheap when nothing changed."""
        box = self._rect(top) if self.hwnd and top else None
        if box is None:
            return
        w, h = box[2] - box[0], box[3] - box[1]
        if w <= 0 or h <= 0:
            return
        if self._drawn != ((w, h), self._colours):
            pixels = wash(self._colours, w, h)
            if not _sc._push(self.hwnd, ((box[0], box[1], w, h), pixels)):
                return
            # Windows owns the region once it is set.
            self._u32.SetWindowRgn(self.hwnd, self._g32.CreateRoundRectRgn(
                0, 0, w + 1, h + 1, _CORNER, _CORNER), False)
            self._drawn = ((w, h), self._colours)
        elif (self._rect(self.hwnd) == box
                and self._u32.IsWindowVisible(self.hwnd)
                and self._u32.GetWindow(top, _GW_HWNDNEXT) == self.hwnd):
            return
        self._u32.SetWindowPos(self.hwnd, top, box[0], box[1], w, h,
                               _sc._SWP_NOACTIVATE | 0x0040)   # SHOWWINDOW

    def hide(self) -> None:
        if self.hwnd:
            self._u32.ShowWindow(self.hwnd, 0)

    def destroy(self) -> None:
        if self.hwnd:
            self._u32.DestroyWindow(self.hwnd)
            self.hwnd = 0
