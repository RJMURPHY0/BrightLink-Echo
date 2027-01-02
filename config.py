"""
Configuration management for BrightLink Echo.
Loads/saves settings from a JSON file with sensible defaults.

When running as a PyInstaller bundle:
  - Bundled defaults live in sys._MEIPASS/config.json
  - User config (writable, persists settings changes) lives next to the .exe
  - On first run the bundled defaults are copied to the user location
"""

import json
import os
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field, asdict
from typing import Optional


# AI keys a person types in are sealed on disk with Windows DPAPI (as the
# session is), so config.json never holds a readable key.
_SEALED_FIELDS = ("anthropic_api_key", "openrouter_api_key")
_SEAL_TAG = "dpapi:"


def _seal(value: str) -> str:
    """The on-disk form of a key. "" when it cannot be sealed: a key is
    re-entered rather than ever written in plain text."""
    if not value:
        return ""
    try:
        import base64
        from auth import _dpapi_encrypt
        return _SEAL_TAG + base64.b64encode(_dpapi_encrypt(value.encode())).decode()
    except Exception as e:
        print(f"[Config] Could not protect a saved AI key, it is not stored "
              f"and will need entering again: {e}")
        return ""


def _unseal(value) -> str:
    """A key as the app uses it. A value sealed by another Windows account or
    PC cannot be opened: it reads as empty, never as garbage."""
    if not isinstance(value, str) or not value.startswith(_SEAL_TAG):
        return value
    try:
        import base64
        from auth import _dpapi_decrypt
        return _dpapi_decrypt(base64.b64decode(value[len(_SEAL_TAG):])).decode()
    except Exception as e:
        print(f"[Config] A saved AI key could not be opened on this account, "
              f"enter it again in Settings: {e}")
        return ""


def get_config_path() -> str:
    """Return the writable config path (next to .exe when frozen, next to script otherwise)."""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "config.json")


def _bootstrap_config() -> None:
    """Frozen builds only: copy bundled defaults to the writable location on first run."""
    if not getattr(sys, "frozen", False):
        return
    user_cfg = get_config_path()
    if not os.path.exists(user_cfg):
        bundled = os.path.join(sys._MEIPASS, "config.json")
        if os.path.exists(bundled):
            shutil.copy(bundled, user_cfg)
            print(f"[Config] Extracted default config to {user_cfg}")


# Canonical shared auth backend. This is the SAME Supabase project as FTC Contacts,
# so a single account signs in to both apps. Older whisper builds shipped a separate
# project (below) whose user pool did NOT contain FTC Contacts accounts — so the same
# login could not sign in. Installs still pointing at a legacy project are migrated to
# the shared one on next launch (bootstrap only seeds *fresh* installs).
_SHARED_SUPABASE_URL = "https://ijeeghdxokfvlfarojlm.supabase.co"
_SHARED_SUPABASE_KEY = "sb_publishable_G96rQQGq8BEtutrsdusjlQ_R0WxNzFw"  # gitleaks:allow (publishable key, public by design)
_LEGACY_SUPABASE_URLS = ("https://mbxwqtsesxgpcfyicphs.supabase.co",)

# User-driven settings often arrive in a short burst (the Settings save button,
# for example, updates several fields back-to-back). Give those calls one tiny
# quiet window so they collapse into a single atomic disk flush.
_ASYNC_SAVE_DEBOUNCE_S = 0.03


# ── "Your impact" range keys ─────────────────────────────────────────────────
# Either one of the named windows or an explicit span written as
# "custom:YYYY-MM-DD:YYYY-MM-DD" (inclusive, start <= end). Kept here rather
# than in the UI so config.load() and stats.snapshot() agree on what is legal.
# "year" (this calendar year) is no longer offered in the picker but stays
# valid, so a saved value and old callers still resolve.
IMPACT_RANGES = ("today", "yesterday", "week", "lastweek", "month",
                 "lastmonth", "3m", "6m", "12m", "year", "all")


def _months_back(d, n: int):
    """The same day n months earlier, clamped to that month's last day."""
    import calendar
    y, m = divmod(d.year * 12 + (d.month - 1) - n, 12)
    m += 1
    return d.replace(year=y, month=m,
                     day=min(d.day, calendar.monthrange(y, m)[1]))


def named_range_bounds(key, today):
    """(start, end) inclusive for a named window, or None for lifetime.

    The one definition of every named window: stats.snapshot() scopes the
    cards with it and _words_by_range buckets the words count with it, so
    the two can never disagree. "3m"/"6m"/"12m" are rolling: the last 3, 6
    or 12 months up to and including today. "lastweek"/"lastmonth" are the
    whole previous Monday-Sunday week and calendar month."""
    import datetime as _dt
    one = _dt.timedelta(days=1)
    if key == "today":
        return today, today
    if key == "yesterday":
        return today - one, today - one
    if key == "week":                                   # Monday-start
        return today - _dt.timedelta(days=today.weekday()), today
    if key == "lastweek":
        monday = today - _dt.timedelta(days=today.weekday())
        return monday - _dt.timedelta(days=7), monday - one
    if key == "month":
        return today.replace(day=1), today
    if key == "lastmonth":
        end = today.replace(day=1) - one
        return end.replace(day=1), end
    if key == "3m":
        return _months_back(today, 3) + one, today
    if key == "6m":
        return _months_back(today, 6) + one, today
    if key == "12m":
        return _months_back(today, 12) + one, today
    if key == "year":
        return today.replace(month=1, day=1), today
    return None


def parse_custom_range(value):
    """('2026-09-01', '2026-09-09') for a valid custom key, else None."""
    import datetime as _dt
    if not isinstance(value, str) or not value.startswith("custom:"):
        return None
    parts = value.split(":")
    if len(parts) != 3:
        return None
    try:
        a = _dt.date.fromisoformat(parts[1])
        b = _dt.date.fromisoformat(parts[2])
    except ValueError:
        return None
    return (a, b) if a <= b else (b, a)


def _valid_impact_range(value) -> bool:
    return value in IMPACT_RANGES or parse_custom_range(value) is not None


# How far the recording pill sits above its baseline (just over the taskbar),
# in logical pixels; popup.py scales it to the display and keeps the same
# value as its _POPUP_OFFSET_DEFAULT (tests/test_overlay_real_pixels.py).
POPUP_OFFSET_DEFAULT = 8

# Default for the background AI accuracy check: after a dictation lands, the
# text may be sent to the AI service for a quiet context fix that the popup
# offers as an upgrade. One named constant so the default can be changed in one
# place; today's behaviour is on. Per machine it is the ai_accuracy_check
# setting.
AI_ACCURACY_CHECK_DEFAULT = True
_LEGACY_POPUP_OFFSET_DEFAULT = 30


@dataclass
class Config:
    """Application configuration with defaults."""

    hotkey: str = "alt+v"
    refine_hotkey: str = "alt+r"
    mode: str = "toggle"  # "hold" or "toggle" — toggle is the default (press to start/stop)
    ptt_hotkey: str = "alt+c"  # Second bind: hold to dictate, release to insert ("" = off)
    whisper_model: str = "small.en"  # accurate/upgrade model; was "base" (same size as the fast pass = no accuracy gain). tiny, base, small, medium, large-v3, large-v3-turbo
    language: str = "en"
    sample_rate: int = 16000
    input_device: str = "auto"  # "auto" = pick the best available mic (name-ranked, follows device changes); or a device name fragment / index. "" behaves as auto.
    inject_method: str = "clipboard"  # "clipboard" or "keystrokes"
    sound_feedback: bool = True
    auto_start: bool = False  # Unused legacy key. Existing configs carry False here, so it must never gate anything: start_with_windows does.
    start_with_windows: bool = True  # Launch at sign-in via the logon task. Off removes the task.
    startup_priority: int = 0  # Where a sign-in launch sits in the queue: index into startup_order.STOPS. 0 = first, what every install did before this setting.
    anthropic_api_key: str = ""  # Optional — enables AI text refinement
    openrouter_api_key: str = ""  # Optional — enables AI via OpenRouter (alternative to Anthropic direct)
    openrouter_model: str = "anthropic/claude-haiku-5.5"  # OpenRouter model for refinement/context-fix
    warm_mic: bool = True  # Keep mic stream open with ~1.5s pre-roll: instant start, first syllable never lost
    auto_update: bool = True  # Silently download new releases and install them when the app is idle
    # In-engine name bias (decode_boost.py): the engine leans towards the
    # user's own vocabulary while it listens. Off until the accuracy bench
    # proves it on real speech; see docs/decisions/accuracy-vocabulary.md.
    name_boost: bool = False
    use_parakeet: bool = True  # Parakeet TDT engine (near-instant, high accuracy, English) with whisper fallback
    noise_gate: bool = True  # Silero VAD gate on the Parakeet engine — background noise never reaches the model (whisper path has its own)
    voice_isolation: bool = False  # Off by default: a voiceprint is biometric data (UK GDPR special category), so each person switches it on themselves. Settings > Microphone > Voice Isolation: learns the user's voice from their own saved dictations (voiceprint kept on this PC only) and cuts out stretches that are clearly someone else talking. Off = the speech path exactly as before, and the voiceprint is deleted (voice_filter.py)
    spoken_punctuation: bool = True  # Convert dictated symbol names ("slash", "underscore", "hashtag") into the characters themselves
    custom_vocabulary: str = ""  # Comma-separated terms to boost in Whisper (names, acronyms, domain words)
    auto_punctuate: bool = True   # Master punctuation cleanup: pause-artefact repair, leading capital, terminal stop. No UI — the terminal stop is governed by end_punctuation below
    end_punctuation: str = "smart"  # Full stop at the end of a dictation: "smart" (only when the utterance reads finished — see sentence_end), "always" (the pre-1.6.75 behaviour), "never"
    live_captions: bool = False   # Show live text of what you're saying (replaces the waveform bar while recording)
    live_inject: bool = False     # Type words into the app live as you speak (Parakeet mode); corrects at hotkey-release
    cloud_sync: bool = False  # Settings > Account > Cloud Sync. OFF by default on every PC: nothing dictated, typed or recorded is uploaded or pulled down unless the user turns it on. When on, history, recordings, vocabulary, snippets, learned phrases, impact figures and preferences follow the account to its other PCs (cloud_sync.py)
    sync_stamps: dict = field(default_factory=dict)  # Cloud Sync: when each synced preference was last changed on this PC, so the newer change wins between PCs
    homophone_fix: bool = True  # Pick the right spelling of a sound-alike word from the words around it ("Revenue one this quarter" -> "won", "their is" -> "there is"). Local and instant; runs before injection. Off during Live Typing either way
    auto_lists: bool = True  # Lay out a clearly enumerated dictation as a real list: "first … second …" becomes 1. 2., an announced comma series becomes bullets. Off during Live Typing either way
    email_format: bool = True  # In an email client (Outlook, Windows Mail, Thunderbird, Gmail or Outlook in a browser), put the greeting, the sign-off and the name after it on their own lines. Off during Live Typing either way
    auto_paragraphs: bool = True  # Paragraph break after a clear pause (2s+ silence following a finished sentence); Parakeet path, off during Live Typing
    parakeet_version: str = "v2"  # Parakeet model: "v2" (English; the more accurate for English, 6.05% vs 6.34% avg WER) or "v3" (multilingual); switching triggers a one-time ~660 MB download. v2 is pinned to an exact commit and SHA-256 per file
    send_diagnostics: bool = True  # Settings > Account > Send Diagnostics. Fault reports (a silent mic, a failed insert, a crash) to the error_events log, scrubbed by telemetry_scrub (mic kinds and app categories, never names, never what was said); kept 90 days. Off = no fault report leaves this PC
    ai_accuracy_check: bool = AI_ACCURACY_CHECK_DEFAULT  # Background AI context-fix of each dictation (needs an AI account or key); off = dictated text is never sent to the AI service unless you ask for a refine
    show_popup: bool = True  # Show the cursor-icon popup (Insert/Replace/Upgrade) after each dictation; off = text is injected silently with no popup
    popup_height: str = "low"  # Vertical position of the popup: "low" (near the taskbar, default — out of the way of chatbot input boxes), "medium" (mid-screen), or "high" (near the top, above a chatbot window)
    popup_offset: int = POPUP_OFFSET_DEFAULT  # Fine-nudge (logical px, scaled with the display) that lifts the fixed popup ABOVE its popup_height baseline, so the pill clears the taskbar by default; each drag-and-drop slot sets its own (the bottom row is flush, -6). 0 = hug the baseline, NEGATIVE = pushed down into the taskbar strip (clamped to the monitor edge, not the work area)
    popup_align: str = "centre"  # Horizontal placement of the fixed popup: "left" | "centre" (default) | "right"; the ◂ ▸ arrows on the recording pill move it and it sticks. This shipped default is the first-install position for every user
    show_pill_arrows: bool = True  # RETIRED (v1.8.61): the pill is moved by dragging and has no arrows. Kept so older config.json files still load; nothing reads it
    badge_dismiss_on_key: bool = True  # The post-dictation ✓ badge disappears the moment you press any key (modifiers and auto-repeat excluded); off = it stays until its timeout, the ✕, or you switch app
    compact_pill: bool = False  # Shorter recording pill: the timer and the moving bars only, without the word "Recording"
    hide_popup_in_screenshots: bool = False  # Exclude the pill/badge/refine panel from screenshots and screen recordings (SetWindowDisplayAffinity WDA_EXCLUDEFROMCAPTURE; needs Win10 2004+, silently stays visible on older builds)
    impact_range: str = "all"  # "Your impact" window (dropdown scopes ALL three cards + words): see IMPACT_RANGES, or a custom span. Default 'all' = lifetime, the impressive first-impression figure
    trim_silence: bool = True  # Drop fully-silent committed chunks (no words transcribed) from the stored clip to save local disk
    trailing_space: bool = False  # Append a space after each injection (useful when dictating mid-sentence)
    auto_enter: bool = False      # Press Enter after injection (useful for chat/search boxes)
    voice_commands: bool = False  # "scratch that" / "press enter" act instead of being typed
    copy_to_clipboard: bool = False  # Also leave every dictation on the clipboard so a manual Ctrl+V pastes it if injection landed in the wrong place (or not at all)
    toggle_timeout: int = 0       # Seconds before auto-stopping in toggle mode (0 = disabled; long dictation must not be cut off)
    max_recording_duration: int = 0  # Hard cap on recording length in seconds (0 = unlimited)
    # Dashboard window size per signed-in account: {email_lower: "WxH"}.
    # "_default" holds the install-time default (super admin's pushed size,
    # read once from app_settings on a fresh install; never refetched).
    window_sizes: dict = field(default_factory=dict)
    # Which dashboard layout the sizes above were saved against. Sizes saved
    # against an older layout are brought to the current one once; see
    # AppWindow._migrate_window_sizes.
    window_layout_rev: int = 0
    # Dashboard spacing, {gap_name: px}, overriding app_window._GAP_DEFAULTS.
    # Set by the super admin in the app and pushed to app_settings; every
    # other install mirrors the pushed value here so it holds offline.
    dashboard_gaps: dict = field(default_factory=dict)
    # Custom vocabulary and snippets, keyed by signed-in account email exactly
    # like window_sizes above ("_local" while signed out) — two people sharing
    # a machine must not inherit each other's word lists. Entries are dicts;
    # see vocab_store.py for the shape and the sync/merge rules.
    vocabulary: dict = field(default_factory=dict)
    snippets: dict = field(default_factory=dict)
    vocab_fuzzy: bool = True  # Phonetic safety net: auto-correct close mishearings of a vocabulary term ("vercell" -> "Vercel") the user hasn't listed. Kill switch only; the exact sounds_like path is unaffected when off
    learn_accepted_names: bool = True  # When you accept a corrected name in the pop-up ("Parthy" -> "Karpathy"), save it to Custom Vocabulary so the same slip is put right locally from then on (name_learning.py). Names only, with an Undo on the toast. Kill switch only; entries already learned stay
    learned_phrases: bool = True  # Learn the phrases you actually repeat and boost them back: a phrase said enough times, always heard confidently, is remembered and used to rescue the next low-confidence span that sounds like it. Local to this machine and this account; kill switch only — turning it off stops both the learning and the correcting, the stored list is kept
    work_roles: dict = field(default_factory=dict)  # Learning > Your Work, per account (vocab_store.account_key -> job_vocab.PACKS ids ticked). Missing = never chose (a BrightLink team account gets job_vocab.BRIGHTLINK_TEAM_DEFAULT). Per account like vocabulary, and not in Cloud Sync's preferences, so one account's work never reaches another's prompts
    work_description: dict = field(default_factory=dict)  # Same keys: "What do you do?" in the user's own words; given to the AI accuracy check only, never a decoder prompt
    managed_vocab: bool = True  # Correct names synced from the CRM (contacts, companies) as well as the user's own vocabulary. Separate switch from vocab_fuzzy because the two fail for unrelated reasons: a bad CRM sync must not cost the user the safety net on their own words
    supabase_url: str = ""  # Optional — enables transcription logging
    supabase_key: str = ""  # Publishable (anon) key
    supabase_email: str = ""  # Account email for silent background auth
    supabase_password: str = ""  # Account password for silent background auth
    # This machine's own opt-in to voice training uploads. None = not yet set:
    # the first consent answer from the account seeds it once. Only the voice
    # training toggle in Settings changes it afterwards.
    voice_training_local: Optional[bool] = None

    # Derived / runtime fields (not persisted)
    _config_path: str = field(default="", repr=False)
    # Set when config.json was corrupt and settings fell back to defaults —
    # app.py surfaces it as a visible notification once the tray/UI is up.
    _load_warning: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        # Runtime-only synchronisation state. These are deliberately not
        # dataclass fields, so asdict() never tries to serialise/copy locks or a
        # live Thread into config.json.
        self._save_state_lock = threading.Lock()
        self._save_condition = threading.Condition(self._save_state_lock)
        # Sealed AI keys: field -> (key in use, its sealed form on disk), so a
        # save that did not change the key writes the same sealed text back;
        # and field -> a sealed value this account could not open, which is
        # kept on disk as it is rather than wiped by an unrelated save.
        self._sealed_disk: dict = {}
        self._unopened: dict = {}
        self._save_io_lock = threading.Lock()
        self._save_pending = None
        self._save_pending_at = 0.0
        self._save_debounce_s = _ASYNC_SAVE_DEBOUNCE_S
        # Set by flush_async() so a waiting caller (shutdown, tests) does not
        # have to sit out the debounce window before the pending write runs.
        self._save_flush_now = False
        self._save_thread = None
        self._save_sequence = 0
        self._save_last_written_sequence = 0
        self._save_last_error = None

    def _save_snapshot(self) -> tuple[dict, str]:
        """Capture the public configuration values for one disk write."""
        data = asdict(self)
        data.pop("_config_path", None)
        data.pop("_load_warning", None)
        for key in _SEALED_FIELDS:
            plain = data.get(key) or ""
            known = self._sealed_disk.get(key)
            if not plain:
                data[key] = self._unopened.get(key, "")
            elif plain.startswith(_SEAL_TAG):
                data[key] = plain          # already sealed: never seal twice
            elif known and known[0] == plain:
                data[key] = known[1]
            else:
                sealed = _seal(plain)
                if sealed:
                    self._sealed_disk[key] = (plain, sealed)
                    self._unopened.pop(key, None)
                data[key] = sealed
        return data, self._config_path or get_config_path()

    def _write_snapshot(self, sequence: int, data: dict, path: str) -> None:
        """Serialise one snapshot atomically, skipping an already-stale write."""
        # A synchronous save and the coalescing worker may overlap. Serialising
        # the complete temp-write/fsync/replace transaction prevents them from
        # sharing or replacing each other's temp file.
        with self._save_io_lock:
            with self._save_condition:
                if sequence < self._save_last_written_sequence:
                    return

            # Include the request sequence in the temp name. This also avoids
            # colliding with a stale temp file left by an interrupted older save.
            tmp = f"{path}.{os.getpid()}.{sequence}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, path)  # atomic on Windows + POSIX
                with self._save_condition:
                    self._save_last_written_sequence = max(
                        self._save_last_written_sequence, sequence
                    )
                    self._save_last_error = None
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                raise

    def save(self) -> None:
        """Persist current settings to disk atomically.

        Writes to a temp file in the same directory then os.replace()s it over
        the target, so a crash or concurrent save mid-write can never leave a
        truncated/corrupt config.json (which would silently reset every setting
        to defaults on the next load).
        """
        with self._save_condition:
            data, path = self._save_snapshot()
            self._save_sequence += 1
            sequence = self._save_sequence
        self._write_snapshot(sequence, data, path)

    def save_async(self) -> None:
        """Coalesce and persist user-driven changes without blocking the caller.

        Only the latest snapshot in a burst is kept. The short-lived writer is
        intentionally non-daemon: normal interpreter shutdown waits for its
        final fsync/replace, so a setting acknowledged by the UI is not silently
        lost if the app closes immediately afterwards.
        """
        with self._save_condition:
            data, path = self._save_snapshot()
            self._save_sequence += 1
            sequence = self._save_sequence
            self._save_pending = (sequence, data, path)
            self._save_pending_at = time.monotonic()

            worker = self._save_thread
            if worker is None or not worker.is_alive():
                worker = threading.Thread(
                    target=self._async_save_worker,
                    daemon=False,
                    name="config-save",
                )
                self._save_thread = worker
                worker.start()
            self._save_condition.notify_all()

    def _async_save_worker(self) -> None:
        while True:
            with self._save_condition:
                if self._save_pending is None:
                    self._save_thread = None
                    self._save_flush_now = False
                    self._save_condition.notify_all()
                    return

                # Restart the quiet window whenever another save_async() call
                # replaces the pending snapshot.
                remaining = (
                    self._save_pending_at + self._save_debounce_s
                    - time.monotonic()
                )
                if remaining > 0 and not self._save_flush_now:
                    self._save_condition.wait(remaining)
                    continue

                request = self._save_pending
                self._save_pending = None

            sequence, data, path = request
            try:
                self._write_snapshot(sequence, data, path)
            except Exception as e:
                with self._save_condition:
                    self._save_last_error = e
                print(f"[Config] Async save failed: {e}")

    def flush_async(self, timeout: Optional[float] = None) -> bool:
        """Wait for queued async saves; useful for orderly shutdown and tests."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            with self._save_condition:
                worker = self._save_thread
                if worker is not None and self._save_pending is not None:
                    # Write the pending snapshot now instead of waiting out the
                    # debounce window; nothing is dropped, only the delay.
                    self._save_flush_now = True
                    self._save_condition.notify_all()
            if worker is None:
                return True
            if worker is threading.current_thread():
                return False
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            worker.join(remaining)
            if worker.is_alive():
                return False
            # Normally the worker clears this reference itself. Also recover
            # from an unexpected worker-level failure so an unbounded flush can
            # never spin forever joining the same dead Thread.
            with self._save_condition:
                if self._save_thread is worker:
                    self._save_thread = None

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Config":
        """Load config from JSON, falling back to defaults for missing keys."""
        _bootstrap_config()
        path = path or get_config_path()
        config = cls()
        config._config_path = path

        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise json.JSONDecodeError("config root is not an object", "", 0)
                for key, value in data.items():
                    if hasattr(config, key) and not key.startswith("_"):
                        setattr(config, key, value)
                # Instant mic start is no longer user-configurable: warm mode
                # is how the first word survives stream-open latency, so a
                # config that disabled it via the old toggle migrates back on.
                config.warm_mic = True
                import startup_order
                config.startup_priority = startup_order.clamp(config.startup_priority)
                # Popup height must be a known preset; coerce anything else back
                # to the default so a stray value never breaks _reposition().
                if config.popup_height not in ("low", "medium", "high"):
                    config.popup_height = "low"
                # Popup fine-nudge must be a sane pixel count; clamp anything
                # odd (a corrupt value or a config from a wider screen) so it can
                # never shove the pill off the top of the work-area. The lower
                # bound is negative on purpose: ▾ can push the pill down into
                # the taskbar strip past the baseline, and _reposition clamps
                # that against the monitor edge so it stays on screen.
                try:
                    config.popup_offset = max(-120, min(int(config.popup_offset), 400))
                except (TypeError, ValueError):
                    config.popup_offset = POPUP_OFFSET_DEFAULT
                # 30 was the shipped default up to v1.8.4, saved into every
                # config whether or not anyone touched the arrows (the arrows
                # step by 18, so only an untouched pill sits at exactly 30). It
                # floated the pill too high once the lift scaled with the
                # display, so an untouched pill moves to the current default.
                if config.popup_offset == _LEGACY_POPUP_OFFSET_DEFAULT:
                    config.popup_offset = POPUP_OFFSET_DEFAULT
                # Horizontal alignment must be a known token; coerce anything
                # else back to centre so a stray value never breaks _reposition().
                if config.popup_align not in ("left", "centre", "right"):
                    config.popup_align = "centre"
                # Impact-range footer selector must be a known key; coerce
                # anything else back to the default so a stray value never
                # breaks the Home-tab dropdown.
                if not _valid_impact_range(config.impact_range):
                    config.impact_range = "all"
                # Terminal punctuation. A config written before 1.6.75 has no
                # end_punctuation key: adopt "smart" (the point of the change)
                # and force auto_punctuate back on, because that flag ALSO
                # gates the pause-artefact repair and the leading capital —
                # turning it off to stop the full stop cost the user those too,
                # which is why the old toggle never felt like it worked.
                if "end_punctuation" not in data:
                    config.end_punctuation = "smart"
                    config.auto_punctuate = True
                if config.end_punctuation not in ("smart", "always", "never"):
                    config.end_punctuation = "smart"
            except (json.JSONDecodeError, IOError) as e:
                # Reset-to-defaults fallback (kept) — but never silently:
                # preserve the bad file and flag the reset so app.py can show
                # a visible notification once the tray/UI is up.
                backup = ""
                try:
                    backup = os.path.join(
                        os.path.dirname(path) or ".", "config.corrupt.bak"
                    )
                    shutil.copy(path, backup)
                    print(f"[Config] Backed up unreadable config to {backup}")
                except Exception as be:
                    backup = ""
                    print(f"[Config] Could not back up corrupt config (non-fatal): {be}")
                print(f"[Config] Warning: Could not load {path}: {e}. Using defaults.")
                config._load_warning = (
                    "Settings file was corrupt, settings were reset to defaults."
                    + (f" Old file saved as {os.path.basename(backup)}." if backup else "")
                )
        else:
            # Create default config file
            config.save()
            print(f"[Config] Created default config at {path}")

        # Hardening: a sealed AI key is opened for use, and one saved in plain
        # text by an older version is sealed on this first load. Before every
        # migration below, so none of their saves sees a still-sealed value.
        plain = []
        for key in _SEALED_FIELDS:
            raw = getattr(config, key, "") or ""
            if isinstance(raw, str) and raw.startswith(_SEAL_TAG):
                opened = _unseal(raw)
                if opened:
                    config._sealed_disk[key] = (opened, raw)
                else:
                    config._unopened[key] = raw
                setattr(config, key, opened)
            elif raw:
                plain.append(key)
        if plain:
            try:
                config.save()
                print("[Config] Sealed a saved AI key that was stored in plain text.")
            except Exception as e:
                print(f"[Config] Could not seal the saved AI key: {e}")

        # One-time migration: repoint installs still on a legacy Supabase project at
        # the shared FTC backend so the FTC Contacts login works here too. The stale
        # silent-auth creds (for the old project) are dropped — the user re-signs in
        # once with their FTC Contacts account, then the saved session persists.
        if config.supabase_url in _LEGACY_SUPABASE_URLS:
            config.supabase_url = _SHARED_SUPABASE_URL
            config.supabase_key = _SHARED_SUPABASE_KEY
            config.supabase_email = ""
            config.supabase_password = ""
            try:
                config.save()
                print("[Config] Migrated Supabase backend to shared FTC project.")
            except Exception as e:
                print(f"[Config] Backend migration save failed (non-fatal): {e}")

        # Hardening: nothing reads a stored account password any more (sign-in
        # keeps an encrypted session instead), so a leftover one is deleted
        # from config.json whatever the project URL.
        if config.supabase_password:
            config.supabase_password = ""
            try:
                config.save()
                print("[Config] Removed a legacy stored account password.")
            except Exception as e:
                print(f"[Config] Could not remove the legacy stored password: {e}")

        # The installed app only ever talks to BrightLink's own backend: a
        # config file cannot send sign-ins and dictations somewhere else.
        if (getattr(sys, "frozen", False) and config.supabase_url
                and config.supabase_url != _SHARED_SUPABASE_URL):
            print("[Config] Ignoring a different backend address in config.json.")
            config.supabase_url = _SHARED_SUPABASE_URL
            config.supabase_key = _SHARED_SUPABASE_KEY

        # One-time migration: the hold/toggle mode UI is gone. Hands-free
        # (toggle) belongs to the main bind and hold-to-talk to the
        # push-to-talk bind, so a legacy "hold" main bind is coerced to
        # toggle whenever a PTT bind exists to carry hold semantics. A
        # hold-mode config with NO PTT bind is left alone: hold is that
        # user's only way to dictate.
        if config.mode == "hold" and config.ptt_hotkey:
            config.mode = "toggle"
            try:
                config.save()
                print("[Config] Migrated main bind to hands-free (toggle); "
                      "hold lives on the push-to-talk bind.")
            except Exception as e:
                print(f"[Config] Mode migration save failed (non-fatal): {e}")

        return config
