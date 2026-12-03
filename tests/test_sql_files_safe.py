"""The SQL files kept in this repository are safe to run again.

They are records of what the shared database holds (the BrightLink repo's
migrations apply the real thing). A record that has fallen behind the live
rules is a trap: running it again quietly puts the old, weaker rule back.
The security audit of 2026-12-01 found three such traps, pinned here:

  - a view without `security_invoker` runs as its owner and skips row level
    security, so `update_outcomes` would have shown every account's update
    history to any signed-in user;
  - admin rights keyed on an email address read from the sign-in token, where
    the live project uses the CRM's own super admin check;
  - the Cloud Sync upload rules recreated without the "a deleted recording
    stays deleted" check that history_deletions.sql added.
"""

import glob
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _sql_files():
    paths = sorted(glob.glob(os.path.join(ROOT, "*.sql")) + glob.glob(os.path.join(ROOT, "supabase", "*.sql")))
    out = {}
    for path in paths:
        with open(path, encoding="utf-8") as f:
            out[os.path.relpath(path, ROOT).replace("\\", "/")] = f.read()
    return out


def _statements(text):
    """SQL with `--` comments removed, split on `;` (good enough for these files:
    no file here puts a semicolon inside a view or policy definition)."""
    bare = re.sub(r"--[^\n]*", "", text)
    return [s.strip() for s in bare.split(";") if s.strip()]


class SqlFilesTests(unittest.TestCase):
    def setUp(self):
        self.files = _sql_files()
        self.assertGreater(len(self.files), 5, "found no SQL files: the scan is broken")

    def test_every_view_keeps_row_level_security_in_force(self):
        seen = 0
        for name, text in self.files.items():
            for stmt in _statements(text):
                if re.match(r"(?is)create\s+(or\s+replace\s+)?view\b", stmt):
                    seen += 1
                    head = stmt[:400]
                    self.assertRegex(head, r"(?is)with\s*\(\s*security_invoker\s*=\s*(true|on)\s*\)",
                                     f"{name}: view without security_invoker: {head[:80]}")
        self.assertGreaterEqual(seen, 3)

    def test_no_rule_trusts_an_email_address_from_the_token(self):
        for name, text in self.files.items():
            for stmt in _statements(text):
                self.assertNotRegex(stmt, r"(?i)jwt\(\)\s*->>\s*'email'", f"{name}: {stmt[:80]}")

    def test_the_upload_rules_exist_only_with_the_deleted_check(self):
        seen = 0
        for name, text in self.files.items():
            for stmt in _statements(text):
                m = re.match(r'(?is)create\s+policy\s+"(echo_sync_audio (?:insert|update) own)"', stmt)
                if m:
                    seen += 1
                    self.assertIn("echo_sync_audio_deleted", stmt, f"{name}: {m.group(1)}")
        self.assertEqual(2, seen)


if __name__ == "__main__":
    unittest.main()
