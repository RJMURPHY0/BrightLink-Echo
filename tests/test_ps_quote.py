"""A profile path with a curly apostrophe must stay inside its PowerShell
single-quoted string (PowerShell ends the string at those characters too)."""
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app_install
import system_tools


class PsQuoteTests(unittest.TestCase):
    def test_every_single_quote_character_is_doubled(self):
        for c in "'\u2018\u2019\u201a\u201b":
            self.assertEqual(f"a{c}{c}b", system_tools.ps_quote(f"a{c}b"))
            self.assertEqual(f"a{c}{c}b", app_install._ps_quote(f"a{c}b"))

    def test_other_text_is_untouched(self):
        self.assertEqual(r"C:\Users\Jos\u00e9 \"x\" `$y", system_tools.ps_quote(r"C:\Users\Jos\u00e9 \"x\" `$y"))

    def test_no_single_apostrophe_replace_is_left_in_the_app(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("app.py", "app_install.py", "updater.py", "installer.py"):
            with open(os.path.join(root, name), encoding="utf-8") as f:
                self.assertNotIn('replace("\'", "\'\'")', f.read(), name)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_powershell_reads_the_path_back(self):
        path = "C:\\Users\\O\u2019Brien \u2018x\u201a\u201b'"
        script = f"$p = '{system_tools.ps_quote(path)}'; [int[]][char[]]$p -join ','"
        out = subprocess.run(
            [system_tools.powershell_exe(), "-NoProfile", "-Command", script],
            capture_output=True, text=True, timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(",".join(str(ord(c)) for c in path), out.stdout.strip(), out.stderr)


if __name__ == "__main__":
    unittest.main()
