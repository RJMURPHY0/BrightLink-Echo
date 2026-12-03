"""A dictation into a console window never runs line by line.

In cmd, PowerShell (Windows Console Host), PuTTY, mintty and ConEmu a line
break is Enter: a two-paragraph dictation, a snippet with a line break or the
typed fallback ran each line as its own command, and auto-Enter ran the last
one too. Classic consoles now always get the text on one line; Windows
Terminal keeps its own paste route and its existing rule (only AI output is
flattened there); auto-Enter is withheld in every console.

Pure stubs, no real windows or keystrokes, so safe on any machine.
"""
import ctypes as C
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import injector as I

_VK_RETURN = 0x0D
_CLASSIC = ("ConsoleWindowClass", "PseudoConsoleWindow", "mintty", "PuTTY",
            "VirtualConsoleClass")


class _FakeU32:
    def __init__(self):
        self.batches = []   # each SendInput call: list of (vk, scan, flags)
        self.posted = []    # WM_CHAR codes

    def SendInput(self, n, arr, size):
        self.batches.append([(arr[i].ki.wVk, arr[i].ki.wScan, arr[i].ki.dwFlags)
                             for i in range(n)])
        return n

    def GetForegroundWindow(self):
        return 0x1111

    def GetAsyncKeyState(self, vk):
        return 0

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        self.posted.append(wparam)
        return 1

    def IsWindow(self, h):
        return True

    def GetWindowThreadProcessId(self, hwnd, p):
        return 1

    def GetFocus(self):
        return 0x2222

    def AttachThreadInput(self, a, b, c):
        return 1


class _Patched(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeU32()
        saved_windll, saved_u32 = C.windll, I._u32
        real_kernel32 = saved_windll.kernel32
        fake = self.fake

        class _FakeWinDLL:
            user32 = fake
            kernel32 = real_kernel32

        C.windll = _FakeWinDLL
        I._u32 = fake

        def _restore():
            C.windll = saved_windll
            I._u32 = saved_u32
        self.addCleanup(_restore)
        for name, value in (("_log_inject_failure", lambda detail: None),
                            ("_get_fg_exe", lambda: "console.exe")):
            p = mock.patch.object(I, name, value)
            p.start()
            self.addCleanup(p.stop)

    def set_class(self, cls):
        p = mock.patch.object(I, "_get_fg_class", lambda: cls)
        p.start()
        self.addCleanup(p.stop)

    def enter_was_sent(self) -> bool:
        keys = any(vk == _VK_RETURN for batch in self.fake.batches
                   for vk, _scan, _flags in batch)
        chars = any(code in (0x0D, 0x0A) for code in self.fake.posted)
        return keys or chars


class ConsoleClassTests(unittest.TestCase):
    def test_table(self):
        for cls in _CLASSIC + ("CASCADIA_HOSTING_WINDOW_CLASS",
                               "CASCADIA_OTHER"):
            self.assertTrue(I._is_console_class(cls), cls)
        for cls in ("", "Notepad", "Chrome_WidgetWin_1", "consolewindowclass",
                    "putty", "Mintty", "OpusApp"):
            self.assertFalse(I._is_console_class(cls), cls)

    def test_windows_terminal_is_not_a_classic_console(self):
        self.assertNotIn("CASCADIA_HOSTING_WINDOW_CLASS", I.CONSOLE_CLASSES)
        for cls in _CLASSIC:
            self.assertFalse(I._is_terminal_class(cls), cls)

    def test_foreground_is_console(self):
        for cls, expected in (("ConsoleWindowClass", True),
                              ("CASCADIA_HOSTING_WINDOW_CLASS", True),
                              ("Notepad", False), ("", False)):
            with mock.patch.object(I, "_get_fg_class", lambda c=cls: c):
                self.assertEqual(I.foreground_is_console(), expected, cls)


class ClassicConsoleTests(_Patched):
    def test_paste_route_gets_one_line(self):
        for cls in _CLASSIC:
            self.set_class(cls)
            inj = I.Injector(method="clipboard")
            seen = []
            inj._clipboard_paste = lambda text: (seen.append(text), True)[1]
            self.assertTrue(inj.inject("dir\nwhoami", release_mods=False))
            self.assertEqual(seen, ["dir whoami"], cls)

    def test_typed_fallback_sends_no_enter(self):
        # Paste refused, so the text is typed: WM_CHAR to the console.
        self.set_class("ConsoleWindowClass")
        inj = I.Injector(method="clipboard")
        inj._clipboard_paste = lambda text: False
        self.assertTrue(inj.inject("dir\r\n\r\nwhoami\n", release_mods=False))
        self.assertEqual("".join(chr(c) for c in self.fake.posted),
                         "dir whoami")
        self.assertFalse(self.enter_was_sent())

    def test_keystrokes_mode_sends_no_enter(self):
        self.set_class("ConsoleWindowClass")
        inj = I.Injector(method="keystrokes")
        self.assertTrue(inj.inject("dir\nwhoami", release_mods=False))
        self.assertEqual("".join(chr(c) for c in self.fake.posted),
                         "dir whoami")
        self.assertFalse(self.enter_was_sent())

    def test_sendinput_fallback_sends_no_enter(self):
        # WM_CHAR lands nothing, so the last resort types through SendInput.
        self.set_class("ConsoleWindowClass")
        self.fake.PostMessageW = lambda hwnd, msg, wparam, lparam: 0
        inj = I.Injector(method="keystrokes")
        self.assertTrue(inj.inject("dir\nwhoami", release_mods=False))
        self.assertTrue(self.fake.batches)
        self.assertFalse(self.enter_was_sent())

    def test_trailing_space_setting_survives(self):
        self.set_class("ConsoleWindowClass")
        inj = I.Injector(method="clipboard")
        seen = []
        inj._clipboard_paste = lambda text: (seen.append(text), True)[1]
        inj.inject("git status\n ", release_mods=False)
        inj.inject("git status ", release_mods=False)
        self.assertEqual(seen, ["git status ", "git status "])

    def test_ordinary_app_keeps_its_line_breaks(self):
        self.set_class("Notepad")
        inj = I.Injector(method="clipboard")
        seen = []
        inj._clipboard_paste = lambda text: (seen.append(text), True)[1]
        inj.inject("one\ntwo", release_mods=False)
        self.assertEqual(seen, ["one\ntwo"])


class WindowsTerminalUnchangedTests(_Patched):
    def test_single_line_still_decides(self):
        self.set_class("CASCADIA_HOSTING_WINDOW_CLASS")
        for single, expected in ((True, "a b"), (False, "a\nb")):
            inj = I.Injector()
            seen = []
            with mock.patch.object(
                    I.Injector, "_clipboard_set",
                    staticmethod(lambda t, bump=True:
                                 (seen.append(t), (False, ""))[1])), \
                    mock.patch.object(I.time, "sleep"), \
                    mock.patch.object(I, "foreground_is_elevated_blocked",
                                      return_value=False):
                inj.inject("a\nb", release_mods=False, single_line=single)
            self.assertEqual(set(seen), {expected})

    def test_still_uses_the_terminal_paste_route(self):
        self.set_class("CASCADIA_HOSTING_WINDOW_CLASS")
        inj = I.Injector()
        routes = []
        inj._terminal_paste = lambda text: (routes.append(text), True)[1]
        inj._clipboard_paste = lambda text: self.fail("wrong paste route")
        self.assertTrue(inj.inject("a\nb", release_mods=False))
        self.assertEqual(routes, ["a\nb"])


class LiveTypingConsoleTests(_Patched):
    """Live Typing types as the person speaks, so a line break there would
    run the words so far. Every console, Windows Terminal included: its
    multi-line warning covers a paste, not typing."""

    def _stream(self, cls, text):
        self.set_class(cls)
        inj = I.Injector(method="clipboard")
        seen = []
        inj._direct_inject = lambda t: (seen.append(t), True)[1]
        self.assertTrue(inj.inject_stream(text))
        return seen

    def test_no_line_break_is_typed_and_the_count_is_kept(self):
        spoken = "dir\r\nwho\nami"
        for cls in _CLASSIC + ("CASCADIA_HOSTING_WINDOW_CLASS",):
            seen = self._stream(cls, spoken)
            self.assertEqual(seen, ["dir  who ami"], cls)
            # One character for one: the reconcile counts what was typed.
            self.assertEqual(len(seen[0]), len(spoken), cls)

    def test_other_apps_keep_their_line_breaks(self):
        self.assertEqual(self._stream("Notepad", "a\nb"), ["a\nb"])


class AutoEnterTests(unittest.TestCase):
    """app.py asks before pressing Enter for the person."""

    def _allowed(self, cls):
        import app as app_mod
        with mock.patch.object(I, "_get_fg_class", lambda: cls):
            return app_mod.WhisperFlowApp._auto_enter_allowed()

    def test_withheld_in_every_console(self):
        for cls in _CLASSIC + ("CASCADIA_HOSTING_WINDOW_CLASS",):
            self.assertFalse(self._allowed(cls), cls)

    def test_still_pressed_elsewhere(self):
        for cls in ("Notepad", "Chrome_WidgetWin_1", ""):
            self.assertTrue(self._allowed(cls), cls)

    def test_the_enter_site_asks_first(self):
        import inspect
        import app as app_mod
        src = inspect.getsource(app_mod.WhisperFlowApp)
        at = src.index('kb.send("enter")')
        self.assertIn("self._auto_enter_allowed()", src[at - 400:at])
        self.assertEqual(src.count('kb.send("enter")'), 1)


if __name__ == "__main__":
    unittest.main()
