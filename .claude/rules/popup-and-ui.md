---
paths: ["popup.py", "app_window.py", "ui_render.py", "bookmark_tabs.py", "login_window.py", "tray.py"]
---
# Popup, window and UI

Full history: docs/decisions/popup-pill.md, docs/decisions/settings-window-ui.md and docs/decisions/history-impact.md

- Use the house `Dropdown`, never `tk.OptionMenu` (it ignores the configured colours on Windows).
- Sign-in bars are white with dark text. Ryan's explicit, final call.
- Impact breakdowns never resize the window. The impact panel dismisses on any click.
- Read `docs/decisions/popup-pill.md` before changing popup anchoring or monitor logic. Four policies failed before the root cause (shared `ctypes.windll` poisoning) was found.
- Every Settings card description is one short line saying what ON means.
- Popup widget mutations always happen via `root.after(0, ...)` from background threads
- `popup.set_upgrade_result()` must always be called with the `session=` stamp of the dictation the result belongs to
- Never call tkinter widgets from a background thread directly — always `self._root.after(0, lambda: ...)`
- Don't reintroduce a trailing-word-window truncation in `update_caption` — that's what made caption scrollback impossible
- The recording pill has its own per-monitor DPI window (small, never rescaled): every `geometry()`/`update_idletasks()` on it runs inside `popup._RealPixels()` and its size stays pinned. The badge and refine panel keep the ordinary window and Windows' sizing (Ryan, 2026-10-06). See popup-pill.md 2026-10-06.
- Every change to the pill's contents goes through `popup._pill_edit()` (app-context flush first, then edit and flush in real pixels), and the pill's frame is `place`d at (0,0), never packed: otherwise Windows rescales the pill's pieces 1.5x on a 150% screen and they show as black patches. `_heal_pill_layout` is the logged safety net, not the fix (Ryan, 2026-10-06). See popup-pill.md 2026-10-06 (v1.8.3).
- `update_idletasks()` flushes every window, not just the one it is called on: before any flush inside `_RealPixels`, flush the app's own context first, or a pending dashboard resize lands at 2/3 size on the 150% laptop (2026-10-07). See settings-window-ui.md.
- The sign-in to dashboard hand-over runs behind `snapshot_cover.SnapshotCover` and drops it only when the window's pixels stop changing; the splash and login page open at `_handover_size()`. Never swap pages there uncovered or give the splash its own size (2026-10-28). See auth-signin.md.
- Every page change (tab, gear, library page, closing the range picker) goes through `_covered_change`: a SnapshotCover over the old page, the change under `_covered_ui`, cover dropped when the pixels stop changing. A freeze alone cannot make a Tk page change one frame; never go back to it as the fix. `tests/test_page_change_guard.py` enforces it and `tools/page_change_check.py` must PASS before any UI release (2026-10-28). See settings-window-ui.md.
- Every scroll of a ScrollPane (wheel, scrollbar, any new jump) goes through `_scroll_step`: move, `_paint_now`, then the finished frame onto the scroll cover. Never move a page of child windows uncovered or leave Tk to paint it later: that is the scroll glitch (rows doubled, cards torn). `tests/test_scroll_guard.py` enforces it and `tools/scroll_check.py` must PASS before any release touching scrolling or page layout (2026-11-02). See settings-window-ui.md.
- ScrollPane child windows must be invalidated before `_paint_now` captures a scroll step. Without this, image-bearing children can retain clipped pixels (the startup slider thumb was captured as a stripe). A failed invalidation must not refresh the cover. Pinned in `tests/test_scroll_step.py`.
- The pill moves only by dragging it into a slot (no arrows). Drag maths reads real pixels through Win32 inside `_RealPixels`, never Tk event coordinates; the drop-slot overlay stays mapped at alpha 0 from start-up (mapping it mid-dictation steals focus); slots come from `_place_xy` so each is where the pill lands; the bottom row is flush on the taskbar, never over it (2026-12-01). See popup-pill.md.
- The pill and pop-up show colour from the page behind, never readable writing: `glass.Frost` sits exactly behind them (`_sync_frost` after every show, move, raise or hide) and holds only averaged colours. Never lower the window alpha without it, never rely on Windows acrylic (it drew a flat black box on Ryan's laptop and reported success), and keep labels at 4.5:1 over white and black (`tests/test_glass.py`) (Ryan, 2026-12-31).
- The pill's timer shows no needless zeros or tenths (42s, 1:05), and the word "Recording" stays unless "Shorter Recording Pill" is on (Ryan, 2026-12-31).
