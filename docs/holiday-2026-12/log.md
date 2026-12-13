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

## 2026-12-03

**Branch**: `claude/holiday-work` existed; checked out from origin and merged `origin/main` cleanly.

**1. Can the tests run here?** Partly, same as 2026-12-01. `python3 -m unittest discover -s tests -p 'test_*.py'`: 1377 tests, 31 failures, 163 errors, 100 skipped (Windows-only or missing packages). Pure-logic tests run.

**2. New tests (1 file, 11 tests, all pass, 1 expected failure)**
- `tests/test_holiday_spoken_numbers.py`: `spoken_commands._words_to_number`, digit runs, percent, "times speed".

Mutation proof (restored with `git checkout -- spoken_commands.py`, `git status` clean apart from the new file):
- percent output changed from `%` to `pct`: 2 failures.
- hundred scale changed from x100 to x10: 1 failure.
- Existing `tests/test_spoken_symbols.py` still passes with the new file.

**3. Fixes: none.** Queue not re-read (database tool not needed; 2026-12-01 found nothing safe and reproducible).

**4. Audit.** Not needed tonight.

**Bugs found (1)**: `apply_spoken_commands("three point five percent")` gives "three point 5%", not "3.5%". Marked `expectedFailure` in the new test with a `BUG found by holiday tests 2026-12-03:` comment. Also noted: `_words_to_number("nineteen ninety nine")` gives 118 (only used before "percent", so low impact). No code changed.

**Next**: tests for `sentence_end`, `word_fixes` gaps, `stats` date helpers; audit of `stream_session` seams.

## 2026-12-05

**Branch**: `claude/holiday-work` existed; checked out from origin, `origin/main` merge was already up to date.

**1. Can the tests run here?** Partly, same as before. `python3 -m unittest discover -s tests -p 'test_*.py'` (Python 3.13): 1738 tests, 32 failures, 164 errors, 102 skipped, 1 expected failure. The failures and errors are Windows or missing-package causes; pure-logic tests run.

**2. New tests (1 file, 22 tests, all pass)**
- `tests/test_holiday_sentence_end.py`: `sentence_end` full-stop detection, `looks_finished`, `apply` (smart, always, never, unknown mode, trailing comma), `match_ending`.

Mutation proof (restored with `git checkout -- sentence_end.py`, `git status` clean apart from the new file):
- `looks_finished` minimum word count changed from 3 to 1: 3 failures.
- `match_ending` stop-adding condition inverted: 1 failure.
- Existing `tests/test_sentence_end.py` still passes alongside (55 tests OK, 2 skipped).

**3. Fixes: none.** Queue not re-read: earlier nights found nothing safe and reproducible, and the database tool was not needed.

**4. Audit.** Not needed tonight.

**Bugs found**: none.

**Next**: `stats` date helpers, `list_format`, `word_confidence`; audit of `stream_session` seams.

## 2026-12-07

**Branch**: `claude/holiday-work` existed; checked out from origin, `origin/main` merge was already up to date.

**1. Can the tests run here?** Partly, same as before. `python3 -m unittest discover -s tests -p 'test_*.py'`: 1786 tests, 32 failures, 164 errors, 102 skipped, 1 expected failure (Windows or missing packages, e.g. no tkinter).

**2. New tests (1 file, 26 tests, all pass)**
- `tests/test_holiday_stats_helpers.py`: `stats._saved_minutes`, `refine_saved_seconds`, `refine_manual_seconds`, `_best_streak`, `_words_by_range` edge cases, `_utc_iso_to_local_date`, `config._months_back`, `named_range_bounds`, `parse_custom_range`.

Mutation proof (restored with `git checkout -- <path>`, `git status` clean apart from the new file):
- `stats._saved_minutes` floor at zero removed: 1 failure.
- `stats._best_streak` weekday reset disabled: 1 failure.
- `config._months_back` month-end clamp removed: 1 error.
- Existing `test_stats_streak` and `test_refine_savings` still pass; `test_range_picker` cannot import here (no tkinter), same with or without my file.

**3. Fixes: none.** Queue not re-read: earlier nights found nothing safe and reproducible.

**4. Audit.** Not needed tonight.

**Bugs found**: none.

**Next**: `list_format`, `word_confidence.restrict_to_unsure`, `email_format`; audit of `stream_session` seams.

## 2026-12-09

**Branch**: `claude/holiday-work` existed; checked out from origin, `origin/main` merge was already up to date.

**1. Can the tests run here?** Partly, same as before. `python3 -m unittest discover -s tests -p 'test_*.py'` (Python 3.13): see the counts in the commit run below; failures and errors are Windows or missing-package causes (no tkinter and similar).

**2. New tests (1 file, 20 tests, all pass)**
- `tests/test_holiday_word_confidence.py`: `word_confidence.is_unsure`, `aligned`, `by_offset`, `restrict_to_unsure` edge cases (insertion, deletion, no record, layout, custom limit), and `list_format.format_lists` basics.

Mutation proof (restored with `git checkout -- word_confidence.py`, `git status` clean apart from the new file):
- `is_unsure` made to treat unknown as unsure: 1 failure.
- `restrict_to_unsure` opcode filter changed so insert and delete are no longer skipped: 1 failure, 1 error.
- Existing `test_word_confidence` and `test_list_format` still pass alongside (84 tests OK, 8 skipped).

**3. Fixes: none.** Queue read once (14 open items, same set as 1 December). Nothing is both safe and reproducible by a no-network unit test: 91b344e9 would need an existing test changed (as noted on 1 December); d5c2a0a7 is info only and needs stored audio; the rest are security, CI, installer, config or server work, all off limits.

**4. Audit.** Not needed tonight.

**Bugs found**: none.

**Next**: `email_format` helpers, `text_expansion` pure helpers, `word_fixes` gaps; audit of `stream_session` seams.

## 2026-12-11

**Branch**: `claude/holiday-work` existed; checked out from origin, `origin/main` merge was already up to date.

**1. Can the tests run here?** Partly, same as before. `python3 -m unittest discover -s tests -p 'test_*.py'`: 1806 tests, 33 failures, 164 errors, 102 skipped, 1 expected failure (Windows or missing packages, e.g. no tkinter), before tonight's new file.

**2. New tests (1 file, 17 tests, all pass)**
- `tests/test_holiday_text_expansion.py`: `text_expansion` whole-word matching, sentence-start casing, snippet bodies never recased, deleted and malformed entries, longest trigger wins, `validate_trigger` and `validate_sounds_like`.

Mutation proof (each restored with `git checkout -- text_expansion.py`, `git status` clean apart from the new file):
- leading word boundary removed from `_pattern_for`: 1 failure.
- `_cased` deliberate-casing guard disabled: 1 failure.
- `_starts_sentence` newline no longer counts: 1 failure.
- Existing `test_text_expansion` passes alongside (61 tests OK, 14 skipped).

**3. Fixes: none.** Queue not re-read: earlier nights found nothing safe and reproducible.

**4. Audit.** Not needed tonight.

**Bugs found**: none.

**Next**: `email_format` helpers, `word_fixes.learn` gaps; audit of `stream_session` seams.

## 2026-12-13

**Branch**: `claude/holiday-work` existed; checked out from origin, `origin/main` merge was already up to date.

**1. Can the tests run here?** Partly, same as before. `python3 -m unittest discover -s tests -p 'test_*.py'`: 1823 tests, 33 failures, 164 errors, 102 skipped, 1 expected failure (Windows or missing packages, e.g. no tkinter), before tonight's new file.

**2. New tests (1 file, 17 tests, all pass)**
- `tests/test_holiday_tech_terms_helpers.py`: `tech_terms._num`, `_version`, and `apply_tech_terms` rules (versioned families, GPT forms, English words left alone, Claude first-name guard, split versions, always-fixed names).

Mutation proof (each restored with `git checkout -- tech_terms.py`, `git status` clean apart from the new file):
- Claude first-name guard disabled: 1 failure.
- tens added as 1 instead of their value: 1 failure.
- Existing `test_tech_terms` passes alongside.

**3. Fixes: none.** Queue not re-read: earlier nights found nothing safe and reproducible.

**4. Audit.** Not needed tonight.

**Bugs found**: none. Quirk, not asserted: "claude three point five sonnet" gives "Claude 3.5 sonnet" (lower-case tier word), a cosmetic choice.

**Next**: `email_format`/`word_fixes.learn` gaps, `user_context` (no tests yet); audit of `stream_session` seams.
