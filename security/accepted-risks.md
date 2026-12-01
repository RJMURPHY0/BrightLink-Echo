# Accepted security risks

Risks Ryan has decided to live with. The security agent does not raise these again unless the reason stops being true. Each line: what, why it is accepted, who decided, date.

Nothing is accepted yet. Add a line here only when Ryan decides, never on an agent's own judgement.

## Scanner false positives (read in the code and proved, 2026-11-20)

Not risks Ryan accepted: findings from the 13 Nov generic Semgrep pass that the code shows cannot be reached. Echo is a local desktop app with no server of its own, so a path or command built from its own install and data folders has no outside author. Remove a line if the code it names changes.

- Code generation, `app.py` Tk self-test (`tcl.eval("package require msgcat")`, `tcl.eval("expr {1+1}")`) and `app_icons.py` `Image.eval` (PIL pixel maths): both take constant text, never user or network input.
- Weak random number, `tools/term_bench.py` (`random.Random(seed)`): a seeded benchmark shuffle in a dev tool, not shipped in the exe and not used for any secret.
- Shipping check, `tools/*` (to-dos 322d3184, d0eef492, re-read 2026-12-01): `echo.spec` builds from `app.py` alone, its `datas` list names only assets, brand icons and the `installer` activate script (no `tools/` entry), and `installer/echo.iss` copies only the built exe and its contents folder. The check scripts never reach a user's machine, so their `sys.argv` output folders (`page_change_check.py`, `scroll_check.py`, `spoken_feedback_check.py`) are chosen by the developer who runs them, with no outside author, and `term_bench.py` `random.Random(7)` only picks speech templates for a benchmark.
- OS command, `app.py`, `app_install.py`, `installer.py`, `pyi_runtime.py`, `audio_engine.py`, `tools/*`: every `subprocess` call is an argument list without `shell=True`; the PowerShell `-Command` strings embed only Echo's own exe, shortcut and data paths (from `data_paths` and `install_layout`), with single quotes doubled. No dictated text, config value or synced value is placed in one.
- File path (the 227 + 7 sites in `app.py`, `app_install.py`, `tools/page_change_check.py`, `tools/scroll_check.py`): paths are built from `data_paths`, the install layout or fixed names; none comes from a dictation, a synced snippet or a network reply.

## Audit items left as they are (2026-12-01)

- `error_events` insert allows a row with no `user_id` (`supabase_error_events.sql`). Read on the live project 2026-12-01: the insert rule is for signed-in users only and the two-factor rule applies on top, so an anonymous caller cannot write to it. Left as it is; the table belongs to the Brightlink repository's migrations.
