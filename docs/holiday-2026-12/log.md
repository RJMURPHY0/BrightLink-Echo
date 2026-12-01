# Holiday log (Echo)

## 2026-12-01

**Branch**: `claude/holiday-work` did not exist on origin, so it was created from `origin/main`.

**1. Can the tests run here?** Partly. `python3 -m unittest discover -s tests -p 'test_*.py'` (Python 3.11, Linux, no extra installs, as the repo's own install is the Windows `install.bat`) ran 1295 tests: 29 failures, 148 errors, 92 skipped. The errors are Windows or missing-package causes (no tkinter, no numpy, no `ctypes.WINFUNCTYPE`/`WinDLL`, no `subprocess.CREATE_NO_WINDOW`, no keyboard, no postgrest). Pure-logic tests run fine.

**2. New tests (3 files, 24 tests, all pass)**
- `tests/test_holiday_update_version.py`: `updater._version_tuple` and `is_newer`.
- `tests/test_holiday_update_gate.py`: `update_gate.safe_to_restart` and `RestartGate`.
- `tests/test_holiday_paragraphs.py`: `paragraphs.split_local`.
(File names use `test_holiday_` so unittest discovery finds them.)

Mutation proof (each change made, test failed, restored with `git checkout -- <path>`, `git status` clean apart from the new files):
- `updater.py` `is_newer` compared as text: 3 failures.
- `update_gate.py` force-after-wait branch removed: 1 failure.
- `paragraphs.py` `MIN_WORDS_BEFORE_SHIFT` set to 1000: 1 failure.

**3. Fixes: none.** Queue read once (14 open items). Skipped:
- 91b344e9 (signed-out fault reports): a real logic fault, but `tests/test_error_events.py` pins the signed-out "local" insert, so fixing it means changing an existing test, and `supabase_client` tests cannot run here (postgrest missing). Skipped.
- Others are security hardening, config or key storage, CI or repo settings, release work, server code not in this repo, or non-code checks. All off limits or not reproducible by a no-network unit test.

**4. Audit.** Probed `disfluency.destutter` with common repeats ("had had", "that that", "very very", "on and on and on" all kept; "no no no" collapses to "no", which `tests/test_destutter.py` pins on purpose). No real bug found, so `audit.md` was not written (real bugs only).

**Bugs found**: none.

**Next**: more pure helpers (`list_format`, `spoken_commands`, `stats` date helpers, `word_confidence`), a deeper audit of `stream_session` seams if tests cannot cover them.
