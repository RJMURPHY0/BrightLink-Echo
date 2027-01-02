"""
BrightLink Echo — main entry point.

Architecture
------------
Main thread  : AppWindow (tkinter) — login screen → dashboard
Daemon thread: pystray tray icon (safe on Windows)
Daemon thread: Whisper model pre-load
Daemon thread: per-transcription processing pipeline
"""

import os
import sys
import threading
import time
from collections import deque

# Before anything imports numpy. numpy's OpenBLAS commits a 32 MB buffer for
# every thread it starts, one per CPU thread by default: importing numpy cost
# 781 MB of private memory on a 24-thread laptop (measured 12 Nov 2026, 48 MB
# with one thread). Echo's only BLAS work is whisper feature extraction, which
# ran in 32 ms on one thread against 85 ms on 24. Speech models run on ONNX
# Runtime and CTranslate2, which keep their own thread settings. setdefault
# so a deliberate override still wins.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

# Fix Windows console encoding
# Removed stdout wrapping for clear logging

import ctypes

import brand  # constants only, imports nothing: safe ahead of every guard below


def _url_launch_argv(argv: list) -> list:
    """A browser opening one of our URL schemes runs `"<exe>" "%1"`. When a URL
    is on the command line, that invocation came from a web page, so it gets
    the URL and nothing else: a crafted link must never smuggle a flag
    (--uninstall, --install, --restart-audio-engine) in beside it."""
    schemes = tuple(s.lower() + ":" for s in (brand.URL_SCHEME, brand.LEGACY_URL_SCHEME))
    for a in argv[1:]:
        if a.strip().lower().startswith(schemes):
            return list(argv[:1]) + [a]
    return list(argv)


# Before anything reads a flag (including the elevated audio restart below and
# the relaunch guard, which both pass sys.argv on).
sys.argv = _url_launch_argv(sys.argv)

# The elevated copy audio_engine.restart() starts through the UAC prompt: it
# restarts Windows Audio and exits. Before every other import, the mutex and
# the version handoff, so it never touches the running copy.
if sys.platform == "win32" and sys.argv[1:2] == ["--restart-audio-engine"]:
    import audio_engine
    os._exit(audio_engine.restart_elevated(audio_engine.helper_log_path()))

# Boost to above-normal immediately — before heavy project imports (tkinter, PIL, faster-whisper)
# so the entire loading phase runs at elevated priority, not just post-import code.
if sys.platform == "win32":
    try:
        ctypes.windll.kernel32.SetPriorityClass(
            ctypes.windll.kernel32.GetCurrentProcess(), 0x00008000  # ABOVE_NORMAL_PRIORITY_CLASS
        )
    except Exception:
        pass

# BEFORE every project import: a frozen process started with another process's
# bootloader environment is running on that process's unpacked native
# libraries. Relaunch on our own (see pyi_runtime — v1.6.79 lost every
# dictation to exactly this after an auto-update).
if sys.platform == "win32":
    import pyi_runtime
    # Every powershell.exe we start (update signature and hash checks, the
    # swap script, install registration) must load Windows PowerShell's own
    # modules, even when Echo was started from a PowerShell 7 window.
    pyi_runtime.use_windows_powershell_modules()
if getattr(sys, "frozen", False) and sys.platform == "win32":
    import pyi_runtime
    import brand  # constants only, imports nothing: safe ahead of the guard
    import data_paths  # stdlib and brand only: safe ahead of the guard
    pyi_runtime.relaunch_if_foreign_runtime(log_path=os.path.join(
        data_paths.local_dir(), "startup-error.log"))

# A sign-in launch waits its turn here, ahead of the heavy imports, when the
# Start with Windows slider says so. Stdlib only.
if sys.platform == "win32":
    import startup_order
    startup_order.wait_at_sign_in(sys.argv)

import brand
import crash_watch
import data_paths
import install_layout
import update_gate
import system_tools
from config import Config, AI_ACCURACY_CHECK_DEFAULT
# Recorder / Transcriber / asr_engine / StreamingSession / Injector / TrayApp
# are deliberately NOT imported here: between them they pull in numpy,
# sounddevice and pystray — ~3s of import time that used to run before the
# window could paint. They are imported inside _init_core (background thread)
# so first paint is near-instant; _core_ready gates everything that needs them.
from spoken_commands import apply_spoken_commands, apply_voice_commands
from disfluency import destutter
import homophones
import cloud_sync  # noqa: F401  (top-level so PyInstaller always bundles it)
from list_format import format_lists
from email_format import format_email, format_signoff, is_email_app
import sentence_end
import runtime_log
from hotkey_manager import HotkeyManager, TriggerHotkeyManager, AppState
from feedback import Feedback
from popup import FloatingPopup, _MONITORINFO, _monitor_user32
from ai_refiner import AIRefiner
from supabase_client import SupabaseLogger
from stats import StatsStore
from auth import AuthManager
from voice_training import VoiceTrainer
from app_window import AppWindow

APP_VERSION = "1.8.74"


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint), ("flags", ctypes.c_uint),
        ("hwndActive", ctypes.c_void_p), ("hwndFocus", ctypes.c_void_p),
        ("hwndCapture", ctypes.c_void_p), ("hwndMenuOwner", ctypes.c_void_p),
        ("hwndMoveSize", ctypes.c_void_p), ("hwndCaret", ctypes.c_void_p),
        ("rcCaret", _RECT),
    ]


def _capture_focus_target(hwnd: int) -> tuple[int, tuple[int, int]]:
    """(focused_child_hwnd, caret_screen_xy) for hwnd's UI thread, captured at
    record start. GetGUIThreadInfo reads another thread's focus/caret WITHOUT
    AttachThreadInput, so this is race-free on the synchronous hotkey thread.
    The child lets final injection land in the exact control the user clicked,
    even if they click elsewhere mid-dictation; the caret drives the browser
    DOM-focus restore click. Returns (0, (0, 0)) on any failure."""
    try:
        u32 = ctypes.windll.user32
        if not hwnd:
            return 0, (0, 0)
        tid = u32.GetWindowThreadProcessId(hwnd, None)
        if not tid:
            return 0, (0, 0)
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if not u32.GetGUIThreadInfo(tid, ctypes.byref(info)):
            return 0, (0, 0)
        child = int(info.hwndFocus or 0)
        caret = (0, 0)
        base = info.hwndCaret or info.hwndFocus
        if base and (info.rcCaret.right or info.rcCaret.bottom):
            pt = ctypes.wintypes.POINT(
                (info.rcCaret.left + info.rcCaret.right) // 2,
                (info.rcCaret.top + info.rcCaret.bottom) // 2)
            if u32.ClientToScreen(base, ctypes.byref(pt)):
                caret = (int(pt.x), int(pt.y))
        return child, caret
    except Exception:
        return 0, (0, 0)


# Focused-control class names whose windows reliably accept injected text, and
# browser render-widget classes (browsers host DOM inputs Win32 can't see, but
# are the most common dictation target). Matched case-insensitively as substrings.
_EDITABLE_CLASS_HINTS = ("edit", "richedit", "scintilla", "textbox", "_wwg")
_BROWSER_FOCUS_HINTS = ("chrome_widgetwin", "chrome_render", "mozilla", "cef-")


def _looks_editable(caret: tuple[int, int], child_class: str,
                    top_class: str) -> bool:
    """Best-effort: can typed text land in the currently focused control?

    A visible caret (a blinking insertion point) is the strongest evidence — it
    only exists in an editable text field. Known edit-control class names and
    browser render widgets also qualify. Used at stop time to decide whether to
    redirect the injection to the box the user is actually focused on: they may
    have clicked into it mid-speech, or moved from one field to another."""
    if caret and (caret[0] or caret[1]):
        return True
    cc = (child_class or "").lower()
    tc = (top_class or "").lower()
    if any(h in cc for h in _EDITABLE_CLASS_HINTS):
        return True
    if any(h in cc for h in _BROWSER_FOCUS_HINTS) or \
            any(h in tc for h in _BROWSER_FOCUS_HINTS):
        return True
    return False


def _choose_inject_target(start_hwnd: int, start_child: int,
                          live_hwnd: int, live_child: int,
                          live_editable: bool) -> tuple[int, int, bool]:
    """(hwnd, child, is_live_focus) — where a finished dictation should land.

    Prefer the live-focused control when it can take text (the user may have
    clicked into it during dictation); otherwise keep the start capture so a
    stray click on non-editable space never strands the dictation. is_live_focus
    True means the live foreground already owns an insertable control, so no
    focus-restore dance is needed — the user's own click put focus there."""
    if live_hwnd and live_editable:
        return live_hwnd, live_child, True
    return start_hwnd, start_child, False


class _MicHealthWatch:
    """One recording's live "Mic failed" check, ticked from the mic level loop
    (never the press path). mic_health decides; this holds the per-recording
    state, asks Windows (once, off-thread) whether a silent mic is switched
    off or muted, flips the pill and logs the first failure."""

    def __init__(self, recorder, popup, log_event, opened_at):
        self._recorder = recorder
        self._popup = popup
        self._log = log_event
        # When recorder.start() returned for the current press (monotonic),
        # 0.0 while it is still opening. Nothing is judged before it returns:
        # a slow but working open (dead warm stream, Bluetooth profile switch,
        # busy process) must never flash "Mic failed".
        self._opened_at = opened_at
        self._opened_seen = 0.0
        self._t0 = 0.0
        self._start_samples = 0
        self._failed = False
        self._logged = False
        self._blocked = None      # None = not asked yet, then True/False
        self._cause = ""

    def _begin(self, opened: float) -> None:
        """A new recording's mic is open: start judging it from scratch."""
        self._opened_seen = opened
        self._t0 = opened
        self._start_samples = self._recorder.total_recorded_samples
        self._failed = False      # a new press re-draws the pill anyway
        self._logged = False
        self._blocked = None
        self._cause = ""

    def _ask_windows(self, device: str) -> None:
        self._blocked = False     # asked; stays False unless Windows says so

        def _run():
            try:
                import mic_access
                cause, _diag = mic_access.diagnose(0.0, device)
                self._cause = cause
                # Exact silence alone is not proof (noise suppression); only a
                # switch, mute or zero volume Windows reports counts.
                self._blocked = (mic_access.is_blocking(cause)
                                 and cause != mic_access.DIGITAL_SILENCE)
            except Exception as e:
                print(f"[App] Mic block check failed (non-fatal): {e}")

        threading.Thread(target=_run, daemon=True, name="mic-block-check").start()

    def tick(self) -> None:
        import mic_health
        opened = self._opened_at() or 0.0
        if opened <= 0.0:
            return                # start() has not returned yet
        if opened != self._opened_seen:
            self._begin(opened)
        heartbeat, silent, device, dead, ever_live = self._recorder.live_health()
        now = time.monotonic()
        elapsed = now - self._t0
        # Only silence inside THIS dictation counts: a mic idle all morning
        # behind noise suppression has a long dead run before the press.
        silent = min(silent, elapsed)
        dead = min(dead, elapsed)
        if self._blocked is None and mic_health.needs_block_check(silent):
            self._ask_windows(device)
        new = self._recorder.total_recorded_samples - self._start_samples
        # stop() clears _recording BEFORE it resets the sample counter, so a
        # count read while still recording is a real count. A tick that lands
        # on the release (or a counter reset) is never a verdict: Ryan's
        # 24 Nov 19:44 "Mic failed" was samples=-13824 read mid-stop on a
        # working mic.
        if new < 0 or not self._recorder.is_recording:
            return
        failed = mic_health.mic_failed(elapsed, new, heartbeat, silent,
                                       bool(self._blocked), dead, ever_live)
        if failed == self._failed:
            return
        self._failed = failed
        self._popup.set_mic_failed(failed)
        print(f"[App] Mic {'FAILED' if failed else 'back'} while recording "
              f"(device={device or 'default'}, samples={new}, "
              f"heartbeat={heartbeat:.2f}s, silent={silent:.2f}s, "
              f"dead={dead:.2f}s, ever_live={ever_live}, "
              f"cause={self._cause or '-'})")
        if failed and not self._logged:
            self._logged = True
            self._log("mic_failed_live", {
                "device": device,
                "elapsed_ms": int(elapsed * 1000),
                "new_samples": int(new),
                "heartbeat_age_ms": (int(heartbeat * 1000)
                                     if heartbeat != float("inf") else -1),
                "silent_ms": int(silent * 1000),
                "dead_ms": int(dead * 1000),
                "ever_live": bool(ever_live),
                "cause": self._cause,
            })


class WhisperFlowApp:
    """
    Main application controller.
    Created once authentication is confirmed; wires all components together.
    """

    def __init__(self, auth: AuthManager, config: Config):
        print("=" * 50)
        print(f"  {brand.PRODUCT_NAME} - Voice-to-Text Desktop App")
        print("=" * 50)

        self._auth = auth
        self.config = config
        self._started = False
        self._restart_for_reauth = False
        # _start_update_check runs from _init_core and from sign-in; once.
        self._update_check_lock = threading.Lock()
        self._update_check_started = False

        # ── Core pipeline — built by _init_core on a background thread ──
        # These stay None until _core_ready is set. Anything that can run
        # before then (settings changes, authentication) must either guard
        # for None or wait on the event.
        self._core_ready = threading.Event()
        self.transcriber = None
        self.fast_transcriber = None
        self.parakeet = None
        self.recorder = None
        self.injector = None
        self.tray = None
        self._recording_timer: threading.Timer | None = None
        # Speech-engine health: set when NO engine can transcribe (a
        # quarantined runtime DLL, a blocked download, a removed model) so the
        # silence has a visible, logged cause. Cleared the moment an engine
        # loads. See _evaluate_speech_health / _note_speech_blocked.
        self._speech_blocked_cause = ""
        self._speech_blocked_detail: dict = {}
        self._speech_blocked_last_notified = 0.0
        # The cause we've already sent a (user-consented) false-positive report
        # for, so repeated "Fix speech recognition" clicks don't spam the log.
        self._speech_reported_cause = ""
        # Guards the four fields above against the preload, hotkey and clear
        # threads that all touch them.
        self._speech_lock = threading.Lock()
        # True once the whisper fallback load has finished (loaded or failed),
        # so the parakeet download-retry loop never raises a false "no engine"
        # alarm while whisper is still coming up on a PC where it works fine.
        self._whisper_settled = False

        # ── AI + logging ───────────────────────────────────────────────
        self.ai_refiner = AIRefiner(
            api_key=config.anthropic_api_key,
            openrouter_api_key=config.openrouter_api_key,
            openrouter_model=(getattr(config, "openrouter_model", "") or "").strip()
            or AIRefiner.DEFAULT_OPENROUTER_MODEL,
            # No local key (every released build): refine goes through the
            # BrightLink relay as the signed-in user, key kept on the server.
            token_provider=lambda: auth.access_token,
            signed_in=lambda: auth.is_authenticated,
            auth_manager=auth,
            on_session_expired=self._remote_sign_out,
        )
        self.db = SupabaseLogger(url=config.supabase_url, key=config.supabase_key)
        # Send Diagnostics (Settings > Account): on unless the user switched it off.
        # Before the crash watch connects, so a report from the last run obeys it.
        self.db.set_diagnostics_enabled(bool(getattr(config, "send_diagnostics", True)))
        import error_reporter
        error_reporter.set_enabled(bool(getattr(config, "send_diagnostics", True)))
        self.db.set_auth_retry(auth, self._remote_sign_out)
        self._connect_crash_watch(auth)
        # Cloud Sync is opt-in per PC (off by default): the logger uploads and
        # pulls nothing of the user's until this is on.
        self.db.set_sync_enabled(bool(getattr(config, "cloud_sync", False)))
        self.stats = StatsStore(db=self.db)

        # Opt-in voice training for BrightLink Notetaker. Constructed always, sends
        # nothing until the user turns it on: consent lives on the server and
        # the trainer refuses to upload while it is unknown.
        def _set_voice_local(value, _cfg=config):
            _cfg.voice_training_local = value
            _cfg.save_async()

        self.voice_trainer = VoiceTrainer(
            token_provider=lambda: auth.access_token,
            device_label="desktop",
            local_flag=lambda _cfg=config: getattr(_cfg, "voice_training_local", None),
            set_local_flag=_set_voice_local,
            # A backfill sends only the signed-in account's own dictations.
            owned=self._own_recording_names,
        )

        # ── UI components ──────────────────────────────────────────────
        self.app_window = AppWindow(
            auth=auth,
            on_authenticated=self._on_authenticated,
            on_sign_out=self._sign_out,
            on_sign_in=self._on_sign_in,
            on_open_config=self._open_config,
            on_quit=self._shutdown_from_window,
            on_hotkey_change=self._on_hotkey_change,
            on_refine_hotkey_change=self._on_refine_hotkey_change,
            on_hotkey_capture=self._set_hotkey_capture,
            on_ptt_hotkey_change=self._on_ptt_hotkey_change,
            on_settings_change=self._on_settings_change,
            db=self.db,
            stats=self.stats,
            hotkey=config.hotkey,
            refine_hotkey=config.refine_hotkey,
            config=config,
            get_input_devices=self._get_input_devices_blocking,
            voice_trainer=self.voice_trainer,
            recorder=None,          # attached by _init_core once built
            transcriber=None,
            version=APP_VERSION,
        )
        # The vocab editor's "Suggest mishearings" button uses the refiner (same
        # object throughout, so live key changes are picked up without re-setting).
        self.app_window.set_ai_refiner(self.ai_refiner)
        # Snippets from the account wait for an OK on this PC; the Snippets
        # page shows them.
        self.app_window.set_snippet_approvals(self._approvals())
        # Cloud Sync (Settings > Account). Built always, does nothing until the
        # user turns it on; start() runs once an account is signed in.
        from cloud_sync import CloudSync
        self.cloud_sync = CloudSync(
            self.db, self.stats, config,
            phrase_store=self._phrases,
            apply_setting=self._apply_synced_setting,
            sync_libraries=self._sync_user_libraries,
            on_status=lambda text, kind: self.app_window.set_cloud_sync_status(
                text, kind),
        )
        self.app_window.set_cloud_sync(self.cloud_sync)
        # The Phrases page reads and edits the SAME store the dictation path
        # writes to. A provider rather than the object, because the store is
        # rebuilt when the signed-in account changes and a handed-over
        # reference would go on showing the previous person's phrases.
        self.app_window.set_phrase_provider(self._phrases)

        self.feedback = Feedback(
            sound_enabled=config.sound_feedback,
            # Tray is built by _init_core — forward lazily so early state
            # changes are simply dropped instead of crashing.
            on_icon_change=lambda s: self.tray.update_icon(s) if self.tray else None,
            on_error_notify=self._on_pipeline_error,
        )

        self.popup = FloatingPopup()
        self.popup.set_ai_refiner(self.ai_refiner)
        self.popup.set_user_context(self._user_ctx)
        self.popup.set_popup_height(getattr(self.config, "popup_height", "low"))
        self.popup.set_popup_offset(getattr(self.config, "popup_offset", 8))
        self.popup.set_popup_align(getattr(self.config, "popup_align", "centre"))
        self.popup.set_badge_dismiss_on_key(
            getattr(self.config, "badge_dismiss_on_key", True))
        self.popup.set_compact(getattr(self.config, "compact_pill", False))
        self.popup.set_capture_hidden(
            getattr(self.config, "hide_popup_in_screenshots", False))
        # The ▴▾ ◂ ▸ arrows on the pill save their nudge through the normal
        # settings path (setattr + async save + runtime apply), so the position
        # survives a restart.
        self.popup.set_settings_saver(self._on_settings_change)
        self.popup.set_voice_prompt_callback(
            lambda audio, rate, blocking=True: self._fast_engine().transcribe(audio, rate, blocking=blocking)
        )
        # Voice capture fns are wired in _init_core (they need the recorder).

        self._recording_hwnd: int = 0
        self._recording_app = None
        self._recording_email = False  # dictation started in an email client
        self._sender_name = ""         # signed-in user's name, for email sign-offs
        self._mic_loop_running = threading.Event()
        self._mic_level_smooth = 0.0

        # ── Live captions (whisper-fallback path only) ─────────────────
        # In Parakeet mode captions come from the StreamingSession worker.
        # _caption_loop_running gates whether the loop should keep going;
        # _caption_stop_event is CLEAR while running and set to stop — the
        # pacing wait uses the stop event (waiting on the running event, which
        # is set, returned immediately and busy-spun the loop).
        self._caption_loop_running = threading.Event()
        self._caption_stop_event = threading.Event()
        self._caption_thread: threading.Thread | None = None

        # Rolling context: last ~30 words from recent transcriptions fed into Whisper initial_prompt
        self._context_deque: deque = deque(maxlen=150)
        self._context_lock = threading.Lock()

        # Streaming transcription session (Parakeet mode) — one per recording
        self._session: StreamingSession | None = None
        # Live Typing (opt-in) per-dictation state
        self._live_inject_active = False   # live-inject engaged for the current dictation
        self._live_focus_lost = False      # foreground left the target while streaming
        # Monotonic id per dictation: stale upgrade results from a previous
        # dictation are discarded instead of contaminating the current popup.
        self._dictation_seq = 0
        # Per-dictation local audio persistence (history playback/retry)
        self._audio_writer = None
        # CRM contact/company names (see _load_estate_vocab). The list is the
        # real store; the comma-joined string exists only for Parakeet's casing
        # pass, which takes one. They are NOT interchangeable: real CRM rows
        # contain commas ("Forklifts Group West, Manteca"), so re-splitting the
        # string invents terms that were never in the CRM.
        self._estate_vocab = ""
        self._estate_terms: list = []
        # Learned phrases (phrase_learning). Built lazily per signed-in account
        # and rebuilt when the account changes, because these are one person's
        # speech habits and must never leak to whoever signs in next.
        self._phrase_store = None
        self._phrase_store_key = None
        # Per-user contextual booster: pre-seeds known terms (company names,
        # tech stack, product names) into the phrase store so accuracy is good
        # from dictation zero, not after weeks of learning.
        self._user_context = None
        # Model change requested while recording — applied when idle again
        self._pending_model_change: str | None = None
        # Auto-update: restart only after a stretch of inactivity. Seeded with
        # "now" so a just-launched app never restarts under the user's feet.
        self._last_dictation_ts = time.time()
        self._auto_update_versions: set = set()
        # The version the waiting "Echo updated" card counts from, "" for none.
        self._update_card_from = ""
        self._update_card_lock = threading.Lock()
        self._restart_gate = update_gate.RestartGate()
        # Throttle user-facing update notifications to max once per calendar day
        # during working hours (08–21), so repeated 6-hour checks don't spam the
        # tray/banner.  The download + install still runs silently; only the
        # banner / notification is gated.
        self._last_update_notify_ts: float = 0.0

        self.hotkey_manager = HotkeyManager(
            hotkey=config.hotkey,
            mode=config.mode,
            on_start_recording=self._on_start_recording,
            on_stop_recording=self._on_stop_recording,
            on_cancel_recording=self._on_cancel_recording,
            on_state_change=self._on_state_change,
            ptt_hotkey=getattr(config, "ptt_hotkey", ""),
        )

        self.refine_hotkey_manager = TriggerHotkeyManager(
            hotkey=config.refine_hotkey,
            on_trigger=self._on_refine_selection,
        )

        from spoken_feedback import SpokenFeedback
        self.spoken_feedback = SpokenFeedback(self)
        self.feedback_hotkey_manager = TriggerHotkeyManager(
            hotkey="alt+f", on_trigger=lambda: self.app_window._ui_after(
                0, self.spoken_feedback.toggle))

        # Build the heavy pipeline off the UI thread so the window paints
        # immediately (this is where numpy/sounddevice/pystray get imported).
        threading.Thread(target=self._init_core, daemon=True,
                         name="core-init").start()

        # ── Local HTTP server so the web app can detect + surface this window ──
        _start_local_server(self.app_window, APP_VERSION, is_idle=self._not_dictating)

    def _not_dictating(self) -> bool:
        """True when nothing is being recorded or transcribed, so a restart
        loses no words. Thread-safe; False when the state cannot be read."""
        try:
            return (self.hotkey_manager.state == AppState.IDLE
                    and not getattr(getattr(self, "spoken_feedback", None), "active", False)
                    and not getattr(getattr(self, "spoken_feedback", None), "busy", False))
        except Exception:
            return False

    def _init_core(self) -> None:
        """Construct the audio/ASR pipeline and tray on a background thread.

        Everything imported here is what made startup slow when it ran before
        first paint. Hotkeys aren't registered until _on_authenticated, which
        waits on _core_ready, so a dictation can never start on a half-built
        pipeline."""
        # Let the window get on screen first — these imports and the model
        # loads peg the CPU and would starve the UI build (measured: first
        # paint at ~4.6s when racing, ~1s when sequenced).
        self.app_window.first_paint.wait(timeout=3.0)
        try:
            from transcriber import Transcriber
            from asr_engine import ParakeetTranscriber
            from recorder import Recorder
            from injector import Injector
            from tray import TrayApp

            config = self.config
            _ap = getattr(config, "auto_punctuate", True)
            _ep = getattr(config, "end_punctuation", "smart")
            self.transcriber = Transcriber(
                model_size=config.whisper_model,
                language=config.language,
                num_workers=2,
                auto_punctuate=_ap,
                end_punctuation=_ep,
            )
            # Fast model: injects text immediately; accurate model refines in background
            # beam_size=1 = greedy decode (2-4x faster than beam search, negligible quality loss for preview)
            # vad_speech_pad_ms=30 + min_silence_duration_ms=100 = tighter VAD for lower latency
            # cpu_threads=4 = avoids thread-spawn overhead on short clips vs. using all cores
            self.fast_transcriber = Transcriber(
                model_size="base.en", beam_size=1,
                vad_speech_pad_ms=30, min_silence_duration_ms=100,
                cpu_threads=4, auto_punctuate=_ap, end_punctuation=_ep,
            )
            # Primary engine: Parakeet TDT 0.6b v2 (int8 ONNX) — better accuracy
            # than whisper-large-v3 at ~20x realtime on CPU with punctuation built
            # in. English only; whisper pipeline remains the fallback (other
            # languages, or model not yet downloaded).
            self.parakeet = ParakeetTranscriber(
                auto_punctuate=_ap,
                end_punctuation=_ep,
                vad_gate=bool(getattr(config, "noise_gate", True)),
                model_version=getattr(config, "parakeet_version", "v2"),
            )
            self.recorder = Recorder(
                sample_rate=config.sample_rate,
                input_device=getattr(config, "input_device", ""),
            )
            self.injector = Injector(method=config.inject_method)
            # With the setting off, a clipboard-paste injection must not leave
            # the dictation sitting on the clipboard (see _clipboard_restore).
            Injector.keep_clipboard = bool(
                getattr(config, "copy_to_clipboard", False))

            self.tray = TrayApp(
                on_quit=self._shutdown_and_destroy,
                on_open_config=self._open_config,
                on_sign_out=self._sign_out,
                on_open=self.app_window.show,
                on_restart_audio=self._restart_audio_engine,
                on_fix_speech=self._show_speech_fix,
            )

            # Late-bind the settings tab's device tools now the recorder exists.
            try:
                self.app_window.attach_audio(
                    recorder=self.recorder, transcriber=self.transcriber,
                    retranscribe=self._retranscribe_audio,
                    engine_meta=self._engine_meta)
            except Exception as e:
                print(f"[App] attach_audio failed (non-fatal): {e}")

            # Trim stored dictation audio past the count/size cap (we're
            # already off the UI thread here).
            try:
                import audio_store
                audio_store.prune()
            except Exception as e:
                print(f"[App] audio prune failed (non-fatal): {e}")

            self.popup.set_voice_capture_fns(
                start=lambda: (not self.spoken_feedback.active
                               and not self.spoken_feedback.busy
                               and self.recorder.start_aux_capture()),
                read=lambda: (self.recorder.read_aux_audio(),
                              self.recorder.active_sample_rate),
                stop=lambda: (self.recorder.stop_aux_capture(),
                              self.recorder.active_sample_rate),
            )

            # Warm mic: keep a persistent input stream with a ~1.5s pre-roll ring
            # buffer so recording starts instantly and the first syllable — even
            # speech that began ON the go-beep — is captured. Started BEFORE the
            # model preloads so the stream open isn't competing with their heavy
            # imports, and flagged synchronously so a hotkey press that races
            # the open waits on it instead of cold-opening with no pre-roll.
            # The cue stream opens on the same thread straight after, so the
            # two PortAudio opens never overlap (see feedback._CuePlayer).
            def _warm_audio():
                if getattr(config, "warm_mic", True):
                    self.recorder.set_warm(True)
                if self.feedback.sound_enabled:
                    self.feedback.prewarm()

            if getattr(config, "warm_mic", True):
                self.recorder.mark_warm_pending()
            threading.Thread(
                target=_warm_audio, daemon=True, name="warm-mic",
            ).start()

            # ── Pre-load models in background ─────────────────────────
            # Once Parakeet is loaded it carries English dictation and the
            # two whisper models are only its fallback (plus History Retry).
            # Holding all three cost ~500 MB working set and ~3.5 GB commit
            # (measured 2026-10-01). So when Parakeet's files are already on
            # disk the accurate model waits until a path asks for it, and
            # base.en preloads only to serve a press made during Parakeet's
            # load; _init_parakeet frees it once Parakeet is ready.
            if not self._parakeet_expected():
                threading.Thread(
                    target=self.transcriber.load_model, daemon=True,
                    name="model-preload",
                ).start()
            threading.Thread(
                target=self.fast_transcriber.load_model, daemon=True, name="fast-model-preload"
            ).start()
            threading.Thread(
                target=self._preload_parakeet, daemon=True, name="parakeet-preload"
            ).start()
            # activate.ps1 drops the rollback exe once health.json appears, so
            # it is written only after the speech runtimes' native DLLs load
            # (the files antivirus quarantines). Never waits on a model
            # download. Signed in or not.
            threading.Thread(target=self._report_activation_ready,
                             daemon=True, name="activation-ready").start()
            self._start_update_check()
        finally:
            self._core_ready.set()

    def _report_activation_ready(self) -> None:
        """Write health.json once onnxruntime and ctranslate2 import. Their
        imports are lazy, so the core loading proved nothing about them: a
        version whose speech DLL was quarantined reported healthy and the
        rollback exe was deleted. Without the report activate.ps1 keeps the
        .previous exe and its folder (the app is still running), and the
        next launch that imports cleanly reports health."""
        if not getattr(sys, "frozen", False):
            return
        err = _native_runtime_error()
        if err:
            print(f"[App] Speech runtime failed to load ({err}); "
                  f"not reporting health, the previous version is kept")
            self._log_error_event("activation_runtime_blocked",
                                  {"version": APP_VERSION, "error": err[:300]})
            return
        _report_healthy()

    def _get_input_devices_blocking(self):
        """Device enumeration for the settings tab (always called on a worker
        thread there). Waits briefly for core init so the mic dropdown fills
        even when Settings is opened seconds after launch."""
        self._core_ready.wait(timeout=20.0)
        rec = self.recorder
        return rec.get_input_devices() if rec is not None else []

    # Waits between Parakeet download attempts, then _PARAKEET_RETRY_EVERY_S
    # for as long as the app runs. One attempt per launch was the old rule: a
    # PC whose single first-run attempt failed (seen 2026-09-29: an empty
    # model folder, no .part file) ran the whole day on whisper small.en,
    # which rewrote "make sure the folder name isn't FTC Whisper" as "…is an
    # FTC whisper", with nothing on screen or in telemetry to say so.
    _PARAKEET_RETRY_WAITS_S = (30, 120, 600)
    _PARAKEET_RETRY_EVERY_S = 1800

    def _download_parakeet_with_retry(self, version: str) -> bool:
        from asr_engine import download_model, model_files_present
        last_pct = [-10]

        def _progress(frac: float, msg: str) -> None:
            pct = int(frac * 100)
            if pct - last_pct[0] >= 10:
                last_pct[0] = pct
                print(f"[App] {msg} ({pct}%)")

        attempt = 0
        while True:
            attempt += 1
            last_pct[0] = -10
            errors: list = []
            if download_model(progress=_progress, version=version,
                              error_out=errors):
                if attempt > 1:
                    self._log_error_event("parakeet_download_recovered",
                                          {"attempt": attempt})
                return True
            if model_files_present(version=version):
                return True
            # Every failed attempt up to the third is reported; after that the
            # retries are quiet so one offline PC cannot flood the log.
            if attempt <= 3:
                self._log_error_event("parakeet_download_failed", {
                    "attempt": attempt,
                    "error": errors[0] if errors else "",
                })
            # If whisper is also unavailable the user has NO engine while this
            # download keeps failing — surface it, don't just log it. Wait for
            # whisper to settle first: it loads on its own thread and takes a
            # second or two, and a download refused in well under that must not
            # raise a false alarm on a PC where whisper carries dictation fine.
            # Once settled, _note_speech_blocked's own readiness check no-ops
            # when whisper is up, so this only ever alarms a truly dead machine.
            # The `attempt >= 2` fallback bounds the wait: by the second failure
            # (30s+ in) whisper has had ample time even if slow, so a whisper
            # load that hangs can never suppress the alarm forever.
            if getattr(self, "_whisper_settled", False) or attempt >= 2:
                err_text = errors[0] if errors else ""
                import speech_health
                self._note_speech_blocked(
                    speech_health.classify_download_error(err_text),
                    "parakeet", err_text,
                    files_present=model_files_present(version=version),
                    download_tamper=speech_health.download_error_is_tamper(err_text),
                )
            waits = self._PARAKEET_RETRY_WAITS_S
            wait = (waits[attempt - 1] if attempt <= len(waits)
                    else self._PARAKEET_RETRY_EVERY_S)
            print(f"[App] Parakeet download failed (attempt {attempt}), "
                  f"whisper stays in charge; retrying in {wait}s")
            time.sleep(wait)
            if not getattr(self.config, "use_parakeet", True):
                return False

    def _init_parakeet(self) -> None:
        """Download (first run only) and load the Parakeet engine. Any failure
        leaves the whisper pipeline in charge — strictly additive. A failed
        download is retried in the background for the life of the process, and
        the engine takes over from the next dictation once it loads."""
        try:
            from asr_engine import model_files_present, verify_model_files
            if not getattr(self.config, "use_parakeet", True):
                print("[App] Parakeet disabled in config, whisper pipeline only.")
                return
            _ver = getattr(self.config, "parakeet_version", "v2")
            # Presence is a size check; verify_model_files reads the bytes
            # (once per file, then trusts a size+mtime marker) and deletes a
            # file that is not the pinned model, so the download replaces it.
            if not (model_files_present(version=_ver)
                    and verify_model_files(version=_ver)):
                print(f"[App] Parakeet model ({_ver}) missing or not the pinned "
                      f"build, downloading (~660 MB, one-time)…")
                # Whisper dictates during the download: at the usual priority.
                startup_order.restore_dictation_priority()
                # Whisper carries dictation for as long as the download takes.
                threading.Thread(target=self._load_whisper_fallback,
                                 daemon=True, name="whisper-fallback").start()
                if not self._download_parakeet_with_retry(_ver):
                    return
                verify_model_files(version=_ver)
            self.parakeet.load_model()
            if not self.parakeet.is_loaded and self._repair_parakeet_model(_ver):
                self.parakeet.load_model()
            if self.parakeet.is_loaded:
                print("[App] Parakeet engine active, near-instant transcription enabled.")
                self._start_keep_warm()
                if getattr(self.config, "voice_isolation", False):
                    self._start_voice_isolation()
                else:
                    # Off means no voiceprint on disk: finishes a delete that
                    # a locked file stopped last time.
                    self._stop_voice_isolation()
        except Exception as e:
            print(f"[App] Parakeet init failed ({e}), using Whisper pipeline.")
        finally:
            # A later Start with Windows stop loads at a lower priority; the
            # slider never touches dictation speed.
            startup_order.restore_dictation_priority()

    def _repair_parakeet_model(self, version: str) -> bool:
        """After a failed load: download the model again when its files were
        removed or changed after the startup check (antivirus, usually), as
        the model_blocked message promises. Returns True when fresh files are
        in place and the load may be retried. A runtime DLL failure never
        re-downloads (the model is not what is broken), and nor do intact
        files that still fail to load."""
        import speech_health
        from asr_engine import model_files_present, verify_model_files
        err = getattr(self.parakeet, "last_load_error", "") or ""
        if (speech_health.classify_load_error(err, files_present=True)
                == speech_health.RUNTIME_BLOCKED):
            return False
        if model_files_present(version=version) and verify_model_files(version=version):
            return False
        print(f"[App] Parakeet model ({version}) went missing or changed after "
              f"the startup check, downloading it again.")
        self._log_error_event("parakeet_model_repair", {"error": err[:300]})
        threading.Thread(target=self._load_whisper_fallback,
                         daemon=True, name="whisper-fallback").start()
        if not self._download_parakeet_with_retry(version):
            return False
        verify_model_files(version=version)
        self.parakeet.reset_load_failure()
        return True

    def _preload_parakeet(self) -> None:
        """Startup thread: bring Parakeet up, then hold exactly the whisper
        models the result needs (none beside a loaded Parakeet, both when
        whisper is in charge)."""
        try:
            self._init_parakeet()
        finally:
            if self._use_parakeet():
                self._release_whisper_fallback()
            else:
                self._load_whisper_fallback()
            # Loads have settled: either an engine is ready, or none is and the
            # user needs to know why instead of pressing into silence.
            self._evaluate_speech_health()

    def _parakeet_expected(self) -> bool:
        """True when Parakeet should take over English dictation within
        seconds of launch: enabled, English, and its files on disk."""
        try:
            if not getattr(self.config, "use_parakeet", True):
                return False
            lang = (getattr(self.config, "language", "en") or "en").lower()
            if lang not in ("", "en", "english"):
                return False
            from asr_engine import model_files_present
            return model_files_present(
                version=getattr(self.config, "parakeet_version", "v2"))
        except Exception as e:
            print(f"[App] Parakeet check failed ({e}), preloading whisper.")
            return False

    def _load_whisper_fallback(self) -> None:
        """Whisper is in charge: have both of its models loaded."""
        for eng in (self.fast_transcriber, self.transcriber):
            if eng is None or eng.is_loaded:
                continue
            try:
                eng.load_model()
            except Exception as e:
                print(f"[App] Whisper preload failed ({e}).")
        # Whisper has now either loaded or failed; the download-retry loop may
        # judge "no engine" from this point without racing a still-loading
        # whisper on a machine where whisper works.
        self._whisper_settled = True

    # Waits between attempts to free the whisper models while a dictation
    # that began on whisper (pressed during Parakeet's load) is still running.
    _WHISPER_RELEASE_WAIT_S = 5
    _WHISPER_RELEASE_TRIES = 120

    def _release_whisper_fallback(self) -> None:
        """Parakeet is in charge: free the whisper models. Waits for an idle
        moment, so a dictation that started on whisper finishes on it."""
        for _ in range(self._WHISPER_RELEASE_TRIES):
            if not self._use_parakeet():
                return
            try:
                idle = self.hotkey_manager.state == AppState.IDLE
            except Exception:
                idle = False
            if idle:
                freed = [eng.unload() for eng in
                         (self.fast_transcriber, self.transcriber)
                         if eng is not None]
                if all(freed):
                    return
            time.sleep(self._WHISPER_RELEASE_WAIT_S)
        print("[App] Whisper models still busy, left loaded.")

    def _use_parakeet(self) -> bool:
        """Parakeet handles English; anything else stays on the whisper path."""
        if not getattr(self.config, "use_parakeet", True):
            return False
        lang = (getattr(self.config, "language", "en") or "en").lower()
        return (lang in ("", "en", "english")
                and self.parakeet is not None and self.parakeet.is_loaded)

    def _engine_meta(self) -> dict:
        """What is transcribing right now: stamped on each local history record
        so a feedback report can say which engine and model got it wrong."""
        lang = getattr(self.config, "language", "en") or "en"
        if self._use_parakeet():
            engine = "parakeet"
            model = f"parakeet-tdt-0.6b-{getattr(self.config, 'parakeet_version', 'v2')}"
        else:
            engine = "whisper"
            model = getattr(self.config, "whisper_model", "") or ""
        return {"engine": engine, "model": model, "language": lang,
                "app_version": APP_VERSION}

    def _fix_homophones(self, text: str, source: str, conf=None) -> str:
        """homophones.fix behind its kill switch. Never raises: a failure here
        must cost the correction, not the dictation. `conf` is the engine's
        (word, confidence) record; rules that need an unsure word only fire
        with it."""
        if not text or not getattr(self.config, "homophone_fix", True):
            return text
        try:
            return homophones.fix(text, source=source, word_conf=conf)
        except Exception as e:
            print(f"[App] Sound-alike fix failed (non-fatal): {e}")
            return text

    @staticmethod
    def _restrict_fix(original: str, proposed: str, recorded) -> str:
        """word_confidence.restrict_to_unsure, never raising: a failure keeps
        the LLM's proposal as before (it is only ever an offer in the popup)."""
        try:
            import word_confidence
            kept = word_confidence.restrict_to_unsure(original, proposed, recorded)
            if kept != proposed:
                print("[App] LLM fix limited to the words the engine was unsure of")
            return kept
        except Exception as e:
            print(f"[App] Confidence gate failed (non-fatal): {e}")
            return proposed

    def _fast_engine(self):
        """Engine used for immediate/injection transcription."""
        return self.parakeet if self._use_parakeet() else self.fast_transcriber

    def _retranscribe_audio(self, audio, rate: int, current_text: str = "") -> str:
        """History "Retry transcription": a genuinely different pass, not a
        rerun. The original text usually came from Parakeet's streamed
        commits, so retry transcribes the WHOLE clip in one window with both
        engines (Parakeet full-clip + the accurate whisper model), prefers a
        reading that differs from the text the user just rejected, and
        finishes with the word-count-guarded LLM context fix. No rolling
        context — it belongs to the current session, not an old recording.
        Serialised internally by each engine's _transcribe_lock."""
        # Each engine gets the list that is safe for it: Parakeet the full set
        # (casing fix only), whisper the user's own terms alone (its hotwords
        # become decoder prompt). See _get_prompt_hotwords.
        hw = self._get_hotwords()
        prompt_hw = self._get_prompt_hotwords()
        candidates = []
        whisper = self.transcriber
        on_parakeet = self._use_parakeet()
        if on_parakeet:
            # Beside Parakeet the accurate whisper model is not kept loaded;
            # load it while the Parakeet pass runs so it adds no wait.
            if whisper is not None and not whisper.is_loaded:
                threading.Thread(target=whisper.load_model, daemon=True,
                                 name="retry-whisper-load").start()
            try:
                candidates.append(self.parakeet.transcribe(
                    audio, rate, hotwords_str=hw).strip())
            except Exception as e:
                print(f"[App] Retry parakeet pass failed: {e}")
        if whisper is not None:
            try:
                candidates.append(whisper.transcribe(
                    audio, rate, hotwords_str=prompt_hw).strip())
            except Exception as e:
                print(f"[App] Retry whisper pass failed: {e}")
            if on_parakeet:
                whisper.unload()
        candidates = [self._fix_homophones(c, "retry") for c in candidates if c]
        if not candidates:
            return ""

        def _norm(s: str) -> str:
            return " ".join("".join(ch.lower() for ch in s
                                    if ch.isalnum() or ch.isspace()).split())

        # The user pressed Retry because the current text is wrong — a
        # candidate that reads the same is not an answer if any other differs.
        fresh = [c for c in candidates if _norm(c) != _norm(current_text)]
        pick = fresh[0] if fresh else candidates[0]
        if self.ai_refiner.is_available and len(pick.split()) >= 4:
            try:
                # The engines already settled the full stop for the user's
                # Sentence Endings mode; the correction must not reopen it.
                pick = sentence_end.match_ending(
                    self.ai_refiner.context_fix(pick, self._names_block(pick)) or pick, pick)
            except Exception as e:
                print(f"[App] Retry context_fix failed: {e}")
        return pick.strip()

    # ------------------------------------------------------------------
    # Startup
    # ------------------------------------------------------------------

    def run(self) -> None:
        """
        Start the application.
        If already authenticated (restored session), kick off background
        services immediately. Then block on the tkinter mainloop.
        """
        if self._auth.is_authenticated:
            # Session was restored — start services; AppWindow will fire
            # _on_authenticated via after() once mainloop is running.
            pass

        self.app_window.run()  # blocks on main thread

    def _on_authenticated(self, auth: AuthManager) -> None:
        """
        Called (in a daemon thread) after login or session restore.
        Starts pystray, hotkeys, and Whisper pre-load.
        """
        if self._started:
            return
        self._started = True

        # The pipeline is built by _init_core on another thread — everything
        # below (tray, hotkeys, popup wiring) needs it finished.
        self._core_ready.wait(timeout=60.0)

        # Share the authenticated Supabase client with the logger so RLS passes
        if auth._client:
            self.db.set_client(auth._client)
        self.db.set_user(auth.user_id)
        self.stats.set_user(auth.user_id)
        self.tray.set_user_email(auth.user_email or "")

        print(f"[App] Authenticated as {runtime_log.mask_email(auth.user_email)}")

        # Vocabulary/snippets are per account. Anything typed while signed out
        # belongs to whoever just signed in, and a pre-existing comma-separated
        # custom_vocabulary becomes real entries. Both are local, cheap and
        # idempotent, so they run inline before any sync can race them.
        self._adopt_user_libraries(auth.user_email or "")

        if self.db.is_enabled:
            # Accuracy: fold the user's CRM contact/company names into the
            # hotwords (needs the authenticated client for RLS).
            threading.Thread(
                target=self._load_estate_vocab, daemon=True, name="estate-vocab"
            ).start()
            # Email refine sign-off: pull the user's real name from their FTC
            # profile so it signs off with the name, not "[Sender's Name]".
            threading.Thread(
                target=self._load_sender_name, daemon=True, name="sender-name"
            ).start()
        # Cloud Sync, if the user turned it on for this PC: history,
        # recordings, vocabulary, snippets, phrases and preferences from their
        # other PCs (libraries included, so no separate sync here).
        self.cloud_sync.start()

        # Voice-training consent, so a change made in BrightLink Notetaker shows up
        # here. Fetched rather than assumed: this app never decides on its own
        # that it may upload the user's voice.
        self.voice_trainer.refresh_consent(callback=self._on_voice_consent)

        if self.ai_refiner.has_local_key:
            print("[App] AI refinement enabled (local key).")
        elif self.ai_refiner.is_available:
            print("[App] AI refinement enabled (BrightLink relay).")
        else:
            print("[App] AI refinement needs sign-in (BrightLink relay).")

        if self.db.is_enabled:
            print(f"[App] Supabase logging enabled.")
        else:
            print("[App] Supabase logging disabled, set supabase_url/key in config.")

        print("[App] Ready! Hold the hotkey and start speaking.")

        # Initialize popup Toplevel on the main thread (avoids dual-Tk deadlock)
        root = self.app_window._root
        if root:
            root.after(0, lambda: self.popup.initialize(root))

        # Register global hotkeys
        self.hotkey_manager.register()
        self.refine_hotkey_manager.register()
        feedback_conflict = "alt+f" in {
            str(self.config.hotkey).lower(), str(self.config.refine_hotkey).lower(),
            str(getattr(self.config, "ptt_hotkey", "")).lower()}
        if feedback_conflict or not self.feedback_hotkey_manager.register():
            print("[SpokenFeedback] Alt+F unavailable")
            self.app_window._ui_after(0, lambda: self.app_window.show_toast(
                "Alt+F feedback unavailable. Check shortcut conflicts."))
        print(f"[App] Hotkey: '{self.config.hotkey}' | Mode: {self.config.mode}")
        print(f"[App] Refine hotkey: '{self.config.refine_hotkey}'")

        # Start tray in daemon thread (safe on Windows)
        threading.Thread(target=self.tray.run, daemon=True, name="tray").start()

        # Check for updates in the background; show banner in Settings if found
        self._start_update_check()

        # Watch for system-wide memory exhaustion (Tk paints fail with a
        # modal CreateDIBSection error box when the machine runs dry)
        self._start_memory_guard()

        # Surface ASR decoder-loop hallucinations in the fleet error log. The
        # guard itself is engine-side and independent of this; wiring it here
        # only makes a loop that fires in the wild visible instead of dying in
        # a console nobody reads.
        self._wire_hallucination_reporter()

        # If this launch is the first run of a new version, toast it
        self._announce_update_if_any()

        # If config.json was corrupt and reset to defaults, tell the user
        self._announce_config_reset_if_any()

    def _start_update_check(self) -> None:
        """Check GitHub at launch and every 6 h. Starts ONCE per process, as
        soon as the core has loaded, signed in or not: until v1.7.x it
        started only after sign-in, so a machine whose session had expired
        never updated at all (and could never be migrated). Updating needs no
        account."""
        with self._update_check_lock:
            if self._update_check_started:
                return
            self._update_check_started = True
        from updater import (get_latest_release, is_known_bad, is_newer,
                             migration_due)

        def _on_update_found(version: str, url: str) -> None:
            print(f"[App] Update available: {version}")
            auto = getattr(self.config, "auto_update", True)
            # Throttle user-facing notifications: max once per calendar day,
            # and only during working hours (08–21 local time).  The download
            # + install always proceeds silently regardless.
            now = time.time()
            hour = time.localtime(now).tm_hour
            last = self._last_update_notify_ts
            day_changed = (last == 0.0
                           or (now - last) > 24 * 3600
                           or (time.localtime(last).tm_yday
                               != time.localtime(now).tm_yday))
            if day_changed and 8 <= hour <= 21:
                self._last_update_notify_ts = now
                self.app_window._ui_after(
                    0, lambda: self.app_window.show_update_banner(version, url, auto=auto)
                )
            else:
                print(f"[App] Update notification throttled "
                      f"(hour={hour}, last_notify={last:.0f})")
            if auto:
                self._start_auto_update(version, url)

        # Re-check periodically, not just at launch: the app runs for days via
        # the logon task, so a startup-only check leaves users on a stale build
        # until they happen to restart. show_update_banner is idempotent.
        def _check_loop():
            while True:
                try:
                    info = get_latest_release()
                    if info and is_newer(info["version"], APP_VERSION) \
                            and not is_known_bad(info["version"]):
                        _on_update_found(info["version"], info["download_url"])
                    elif info and migration_due(APP_VERSION):
                        # The onefile bridge, at the latest version already:
                        # move this machine to the installed layout. Silent,
                        # like any update, and only when the release's
                        # rollout file includes this machine.
                        print(f"[App] Moving to the installed layout ({info['version']}).")
                        self._start_auto_update(info["version"], info["download_url"])
                except Exception as e:
                    print(f"[App] Update check failed: {e}")
                time.sleep(6 * 3600)

        threading.Thread(
            target=_check_loop, daemon=True, name="update-check-loop"
        ).start()

    def _start_memory_guard(self) -> None:
        from memory_guard import MemoryGuard

        def _trim_caches():
            # Regenerate-on-demand caches only. PhotoImage caches stay: a
            # cleared image still displayed on a canvas blanks that widget.
            try:
                import app_icons
                app_icons._raw_icon_cache.clear()
            except Exception:
                pass
            try:
                cache = getattr(self.app_window, "_hist_elide_cache", None)
                if cache:
                    cache.clear()
            except Exception:
                pass

        def _report(detail: dict) -> None:
            self._log_error_event("memory_pressure", detail)

        def _busy() -> bool:
            try:
                return self.hotkey_manager.state != AppState.IDLE
            except Exception:
                return False

        self._memory_guard = MemoryGuard(
            trims=[_trim_caches], on_pressure=_report, is_busy=_busy)
        self._memory_guard.start()

    def _start_keep_warm(self) -> None:
        """Keep the speech model in memory between dictations (model_warmth)."""
        from memory_guard import own_process_stats, sample_memory
        from model_warmth import ModelKeepWarm

        def _busy() -> bool:
            try:
                return self.hotkey_manager.state != AppState.IDLE
            except Exception:
                return False

        def _paged_in(ms: int, reason: str) -> None:
            if self._telemetry_budget("model_paged_in"):
                self._log_error_event("model_paged_in", {
                    "ms": ms, "reason": reason,
                    **(sample_memory() or {}), **own_process_stats()})

        self._keep_warm = ModelKeepWarm(
            self.parakeet, is_busy=_busy, is_active=self._use_parakeet,
            on_paged_in=_paged_in)
        self._keep_warm.start()

    def _start_voice_isolation(self) -> None:
        """Voice isolation (voice_filter.py): learn the user's voice in the
        background and cut out other people talking. Never on the hot path."""
        if getattr(self, "_voice_isolation", None) is None:
            import audio_store
            from voice_filter import PROFILE_FILE, VoiceIsolation

            def _busy() -> bool:
                try:
                    return self.hotkey_manager.state != AppState.IDLE
                except Exception:
                    return False

            def _report(event: str, details: dict) -> None:
                if self._telemetry_budget(event):
                    self._log_error_event(event, details)

            self._voice_isolation = VoiceIsolation(
                model_dir=os.path.join(data_paths.local_dir(), "models"),
                profile_path=os.path.join(data_paths.local_dir(), PROFILE_FILE),
                audio_dir=audio_store.audio_dir(),
                is_busy=_busy, report=_report,
                # The voiceprint belongs to the signed-in account only.
                owner=lambda: getattr(self._auth, "user_id", None) or "",
                owned=self._own_recording_names)
        self._voice_isolation.start()

    def _own_recording_names(self):
        """File names of the signed-in account's saved dictations (its own
        history rows), or None when the history cannot be read."""
        import audio_store
        db = getattr(self, "db", None)
        if db is None:
            return None
        rows = db.get_cached_history(audio_store._MAX_FILES)
        return {os.path.basename(audio_store.path_for(r["created_at"]))
                for r in rows if r.get("created_at")}

    def _stop_voice_isolation(self) -> None:
        vi = getattr(self, "_voice_isolation", None)
        if vi is not None:
            vi.stop(forget=True)
            self._voice_isolation = None
        else:
            # Never started this run: still honour "off deletes the voiceprint".
            from voice_filter import PROFILE_FILE, forget_file
            err = forget_file(os.path.join(data_paths.local_dir(), PROFILE_FILE))
            if err:
                print(f"[VoiceIsolation] {err}")
                if self._telemetry_budget("voice_isolation_failed"):
                    self._log_error_event("voice_isolation_failed",
                                          {"reason": err[:200]})

    def _new_voice_track(self, live: bool):
        """This dictation's voice tracker, or None: feature off, not enough
        dictations learned yet, or Live Typing. None runs the session exactly
        as it was before voice isolation."""
        if live or not getattr(self.config, "voice_isolation", False):
            return None
        vi = getattr(self, "_voice_isolation", None)
        if vi is None:
            return None
        try:
            return vi.new_track()
        except Exception as e:
            print(f"[VoiceIsolation] no track for this dictation: {e}")
            return None

    def _connect_crash_watch(self, auth) -> None:
        """Crash, hang and uncaught-error reports go to error_events and to the
        BrightLink error log. Hermes reads the feed and tells Ryan on Telegram."""
        watch = crash_watch.get()
        if not watch:
            return

        def _report(kind: str, detail: dict) -> bool:
            if not self.db.diagnostics_enabled:
                # Send Diagnostics is off: the report is dropped, not kept.
                print(f"[App] {kind} report not sent: diagnostics off.")
                return True
            if not self.db.insert_error_event_now(kind, detail, app_version=APP_VERSION):
                return False
            if kind in crash_watch.LOGGED_KINDS:
                from error_reporter import report_error
                from telemetry_scrub import scrub_detail
                safe = scrub_detail(detail)
                reason = safe.get("cause") or safe.get("exception") or ""
                report_error(
                    f"{brand.PRODUCT_NAME} {kind}: {reason}".strip(),
                    context={k: v for k, v in safe.items() if k != "log_tail"},
                    user_email=getattr(auth, "user_email", None),
                    token=getattr(auth, "access_token", "") or None,
                )
            return True

        watch.set_busy_check(
            lambda: self.hotkey_manager.state != AppState.IDLE)
        watch.set_reporter(_report)

    def _start_auto_update(self, version: str, url: str) -> None:
        """Download + install *version* in the background, restarting only once
        the app has been idle for a while. One attempt per version per process —
        the periodic check loop must not stack duplicate workers."""
        from updater import current_exe_path, run_auto_update, running_version

        exe_path = current_exe_path()
        if not exe_path:
            print("[App] Auto-update skipped, running from source.")
            return
        if version in self._auto_update_versions:
            return
        self._auto_update_versions.add(version)

        def _log_event(stage, ok, detail):
            if stage == "swap_started" and crash_watch.get():
                crash_watch.get().mark_exit("update")
            try:
                self.db.log_update_event(
                    stage, from_version=APP_VERSION,
                    to_version=running_version(version), ok=ok, detail=detail)
            except Exception:
                pass

        def _worker():
            try:
                run_auto_update(
                    version, url, exe_path,
                    is_idle=self._safe_to_restart,
                    on_status=self._update_status,
                    on_event=_log_event,
                )
                # run_auto_update only returns on download failure — allow the
                # next 6-hour check to retry this version from scratch.
                self._auto_update_versions.discard(version)
            except Exception as exc:
                self._auto_update_versions.discard(version)
                from error_reporter import report_error
                report_error(
                    f"Auto-update failed: {exc}",
                    context={"version": version, "url": url},
                    user_email=getattr(self._auth, "user_email", None),
                )

        threading.Thread(target=_worker, daemon=True, name="auto-update").start()

    def _safe_to_restart(self) -> bool:
        """True when an update-restart won't interrupt the user: nothing is
        recording/processing and the last dictation was a while ago (which also
        keeps the post-dictation popup with its Insert/Undo buttons usable)."""
        return update_gate.safe_to_restart(
            self.hotkey_manager.state == AppState.IDLE,
            time.time() - self._last_dictation_ts,
            update_gate.input_idle_seconds(),
            self._restart_gate.waiting_s(),
        )

    def _update_status(self, message: str) -> None:
        self.app_window.set_update_status(message)
        if message.startswith("Installing"):
            # A restart with no word looks like a crash.
            from app_window import show_toast
            self.app_window._ui_after(0, lambda: show_toast(
                self.app_window._root,
                f"{brand.PRODUCT_NAME} is updating and will reopen by itself."))

    # Someone who touched the keyboard or mouse this recently is at the desk.
    _UPDATE_CARD_PRESENT_S = 60.0

    def _announce_update_if_any(self) -> None:
        """First run after an update: the "Echo updated" card, or 'Old name is
        now New name' when the product was renamed in between.

        An automatic update installs only once the person has been away for ten
        minutes, so a card shown at launch closed itself in front of an empty
        chair (Ryan, 2027-01-02). It is shown at once only to someone who is
        there (Update Now); otherwise it waits for the next time they use Echo,
        over whatever app they are in. The last-run version is recorded when
        the card is shown, so updates that stack up unseen, or a restart before
        the card, still give one card: the version last seen to the newest."""
        from updater import (read_last_run_name, read_last_run_version,
                             update_announcement, write_last_run_name,
                             write_last_run_version)

        try:
            prev = read_last_run_version()
            prev_name = read_last_run_name()
            write_last_run_name(brand.PRODUCT_NAME)
            notice = update_announcement(
                prev, prev_name, APP_VERSION, brand.PRODUCT_NAME
            )
            if not notice:
                write_last_run_version(APP_VERSION)
                return
            print(f"[App] Updated {prev} to {APP_VERSION}: {notice['title']}")
            present = (update_gate.input_idle_seconds()
                       < self._UPDATE_CARD_PRESENT_S)
            renamed = notice["title"] != brand.PRODUCT_NAME

            def _announce():
                if present:
                    self._show_update_card()
                # A new name in the tray needs explaining at once.
                if not self.tray.notify(notice["toast"], notice["title"]):
                    self.app_window.show_toast(
                        notice["toast"], notice["toast_ms"]
                    )

            self._update_card_from = prev
            self.app_window.on_shown = self._show_update_card
            if present or renamed:
                self.app_window._ui_after(1500, _announce)
            self.app_window.prepare_update_card(
                prev, APP_VERSION, brand.PRODUCT_NAME)
        except Exception as e:
            print(f"[App] Update announce failed (non-fatal): {e}")

    def _show_update_card(self, anchor: tuple = (0, 0)) -> None:
        """Show the waiting "Echo updated" card, once, on the screen holding
        `anchor`. Cheap when none waits, so every use of Echo calls it. Any
        thread; never raises into the press."""
        try:
            with self._update_card_lock:
                prev, self._update_card_from = self._update_card_from, ""
            if not prev:
                return
            # Recorded first: a card that fails to draw never comes back at
            # every press and every launch.
            from updater import write_last_run_version
            write_last_run_version(APP_VERSION)
            self.app_window.show_update_celebration(
                prev, APP_VERSION, brand.PRODUCT_NAME, anchor)
        except Exception as e:
            print(f"[App] Update card not shown (non-fatal): {e}")

    def _announce_config_reset_if_any(self) -> None:
        """Config.load() fell back to defaults because config.json was corrupt:
        record it in the app log and tell the user (tray notification, toast
        fallback — same pattern as _announce_update_if_any). The reset itself
        already happened in Config.load(); this only surfaces it."""
        warning = getattr(self.config, "_load_warning", "")
        if not warning:
            return
        try:
            with open(_startup_log_path(), "a", encoding="utf-8") as f:
                f.write(
                    f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Config reset: {warning}\n"
                )
        except Exception:
            pass
        try:
            def _announce():
                if not self.tray.notify(warning, f"{brand.PRODUCT_NAME} - settings reset"):
                    self.app_window.show_toast(f"{brand.PRODUCT_NAME}: {warning}", 8000)

            self.app_window._ui_after(1500, _announce)
        except Exception as e:
            print(f"[App] Config reset announce failed (non-fatal): {e}")

    # Press timing. Every press records, in ms from the key going down, when
    # the start cue fired, when the pill was handed to the Tk loop, when
    # capture started and when the pill was on screen. A slow press is
    # reported (press_slow) so "it didn't start straight away" has numbers
    # behind it; the hotkey thread only stores floats, never waits.
    _PRESS_SLOW_MS = {"cue": 150, "pill_shown": 250, "capture": 500}

    def _press_mark(self, name: str) -> None:
        try:
            t0 = getattr(self, "_press_t0", None)
            marks = getattr(self, "_press_marks", None)
            if t0 is not None and marks is not None and name not in marks:
                marks[name] = int((time.perf_counter() - t0) * 1000)
        except Exception:
            pass

    def press_timing(self) -> dict:
        """The latest press's marks plus the pill's on-screen time."""
        marks = dict(getattr(self, "_press_marks", None) or {})
        t0 = getattr(self, "_press_t0", None)
        shown = getattr(self.popup, "status_shown_at", None)
        if t0 is not None and shown is not None and shown >= t0:
            marks["pill_shown"] = int((shown - t0) * 1000)
        return marks

    def _schedule_press_report(self) -> None:
        t0 = getattr(self, "_press_t0", None)

        def _report():
            if getattr(self, "_press_t0", None) is not t0:
                return          # a newer press owns the marks now
            marks = self.press_timing()
            print(f"[Press] {marks}")
            slow = {k: v for k, v in marks.items()
                    if k in self._PRESS_SLOW_MS and v > self._PRESS_SLOW_MS[k]}
            # A cue after capture is the cold-mic path by design (it waits for
            # proven audio) and is already logged as mic_press_recovered.
            if marks.get("cue", 0) >= marks.get("capture", 1 << 30):
                slow.pop("cue", None)
            if slow and self._telemetry_budget("press_slow"):
                self._log_error_event("press_slow", {
                    "marks_ms": marks, "slow": sorted(slow),
                    "seed_ms": getattr(self.recorder, "last_seed_ms", 0),
                })

        try:
            t = threading.Timer(1.5, _report)
            t.daemon = True
            t.start()
        except Exception as e:
            print(f"[Press] timing report not scheduled: {e}")

    # Stop timing. Numbers only. Wall time far above CPU time means the process
    # sat waiting (page-ins, a busy disk); the two close together means it was
    # short of CPU. Without this a slow stop could only be guessed at from the
    # log's one-second timestamps.
    _STOP_SLOW_MS = 3000

    def _report_stop_timing(self, release_ts: float, before: dict,
                            tail_seconds: float) -> None:
        try:
            from memory_guard import own_process_stats, sample_memory
            ms = int((time.monotonic() - release_ts) * 1000)
            after = own_process_stats()
            used = {f"{k}_used": after[k] - before[k]
                    for k in ("cpu_ms", "faults") if k in after and k in before}
            print(f"[Stop] {ms} ms for {tail_seconds:.1f}s tail, {used}")
            if ms >= self._STOP_SLOW_MS and self._telemetry_budget("stop_slow"):
                self._log_error_event("stop_slow", {
                    "ms": ms, "tail_s": round(tail_seconds, 1), **used,
                    "ws_mb_before": before.get("ws_mb"),
                    "ws_mb_after": after.get("ws_mb"),
                    "private_mb": after.get("private_mb"),
                    **(sample_memory() or {})})
        except Exception as e:
            print(f"[Stop] timing report failed: {e}")

    _TELEMETRY_CAP = 20     # per event type per run: a log, not a firehose

    def _telemetry_budget(self, kind: str) -> bool:
        counts = self.__dict__.setdefault("_telemetry_counts", {})
        counts[kind] = counts.get(kind, 0) + 1
        return counts[kind] <= self._TELEMETRY_CAP

    def _report_empty_dictation(self, error: str) -> None:
        """A dictation that came back empty is the symptom users describe as
        "it didn't pick me up"; it was only ever written to the local log."""
        if not self._telemetry_budget("dictation_empty"):
            return
        try:
            self._log_error_event("dictation_empty", {
                "error": error,
                "seconds": round(float(getattr(
                    self.recorder, "last_recording_seconds", 0.0) or 0.0), 2),
                "seed_ms": getattr(self.recorder, "last_seed_ms", 0),
                "marks_ms": self.press_timing(),
            })
        except Exception as e:
            print(f"[App] empty-dictation report failed: {e}")

    # Benign end-of-dictation outcomes that already have deliberate feedback
    # (error buzz + idle icon) — logged, but not worth a popup notification.
    _EXPECTED_PIPELINE_ERRORS = ("Recording too short", "No speech detected")

    def _on_pipeline_error(self, error: str) -> None:
        """Called by Feedback.error_occurred IN ADDITION to the error buzz.

        The frozen build is console=False, so the print in error_occurred
        vanishes and report_error no-ops when unconfigured — a failed dictation
        was invisible beyond a 300 Hz buzz. Always append to the app log;
        unexpected errors also get a tray notification (toast fallback — same
        pattern as _announce_update_if_any)."""
        try:
            with open(_startup_log_path(), "a", encoding="utf-8") as f:
                f.write(
                    f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Pipeline error: {error}\n"
                )
        except Exception:
            pass
        if error in self._EXPECTED_PIPELINE_ERRORS:
            self._report_empty_dictation(error)
            return
        if error == self._AUDIO_ENGINE_DOWN_MSG:
            self.app_window.show_action_toast(
                error, "Restart audio", self._restart_audio_engine)
            return
        fix = getattr(self, "_mic_fix", None)
        if fix and error == fix[0]:
            _msg, button, uri, cause, device = fix
            self.app_window.show_action_toast(
                error, button,
                lambda: self._open_mic_fix(uri, cause, device), 60000)
            return
        short = error if len(error) <= 200 else error[:200] + "…"
        try:
            def _notify():
                if not self.tray.notify(
                    f"Dictation failed: {short}", brand.PRODUCT_NAME
                ):
                    self.app_window.show_toast(
                        f"{brand.PRODUCT_NAME} - dictation failed: {short}", 6000
                    )

            self.app_window._ui_after(0, _notify)
        except Exception as e:
            print(f"[App] Pipeline error notify failed (non-fatal): {e}")

    # ── Fleet error log (super-admin reliability telemetry) ──────────────────

    def _log_error_event(self, event_type: str, detail: dict,
                         window_class: str = "",
                         transcription_created_at: str = "") -> None:
        """Best-effort remote record of a reliability failure (error_events
        table). The Supabase insert runs fire-and-forget on its own thread;
        this never raises and never blocks the dictation path."""
        try:
            _app = getattr(self, "_recording_app", None) or {}
            self.db.log_error_event(
                event_type, detail=detail,
                app_name=_app.get("app_name", ""),
                app_exe=_exe_basename(_app.get("app_exe", "")),
                window_class=window_class,
                app_version=APP_VERSION,
                transcription_created_at=transcription_created_at,
            )
        except Exception as e:
            print(f"[App] error-event log failed (non-fatal): {e}")

    def _retain_dictation_for_recovery(self, text: str, injected: bool) -> bool:
        """Record failed recovery copies without sending dictated words."""
        try:
            if self.injector.retain_dictation(text, injected):
                print("[App] Dictation left on clipboard for manual Ctrl+V")
                return True
            reason = "write_not_verified"
        except Exception:
            # An exception may contain clipboard contents. Report a fixed code.
            reason = "write_exception"
        print(f"[App] Copy-to-clipboard failed: {reason}")
        self._log_error_event("clipboard_copy_failed", {
            "chars": len(text), "injected": bool(injected), "reason": reason,
        })
        return False

    # ── Speech-engine health (visible + logged when nothing can transcribe) ──

    # Re-show the "speech blocked" notice at most this often while the user
    # keeps pressing the hotkey into a dead engine: enough to explain the
    # silence, not so often it becomes the new nuisance.
    _SPEECH_BLOCKED_RENOTIFY_S = 180

    def _any_engine_ready(self) -> bool:
        """True when an engine that can serve the CONFIGURED language is
        loaded. Parakeet is English only, so a loaded Parakeet does not help a
        French user — they route through whisper (see _use_parakeet). Checking
        raw is_loaded across all engines would call a non-English user 'ready'
        while their whisper engine is quarantined: the exact silent failure
        this feature exists to catch."""
        if self._use_parakeet():
            return True
        # Non-English, or Parakeet not up yet: a whisper model must be loaded
        # (whisper also carries English dictation while Parakeet is loading).
        for eng in (self.fast_transcriber, self.transcriber):
            if eng is not None and getattr(eng, "is_loaded", False):
                return True
        return False

    def _note_speech_blocked(self, cause: str, engine: str, exc_text: str,
                             files_present=None, download_tamper: bool = False,
                             force_notify: bool = False) -> None:
        """Record and (when nothing can transcribe) surface a speech-engine
        failure. Logs once per distinct cause to the fleet error log, and
        shows an actionable toast the first time then at most every
        _SPEECH_BLOCKED_RENOTIFY_S while the block persists. Never raises and
        never blocks — this is the whole point: a silent failure becomes a
        visible, logged one."""
        try:
            import speech_health
            if not speech_health.is_blocked(cause):
                return
            # Only alarm when the user truly has no engine. Parakeet blocked
            # but whisper carrying dictation is not a user-visible failure.
            if self._any_engine_ready():
                return
            detail = speech_health.log_detail(
                cause, engine=engine, exc_text=exc_text,
                files_present=files_present, download_tamper=download_tamper)
            # Decide under the lock; do all I/O (log, toast) outside it so the
            # fire-and-forget calls never serialise on this state. Multiple
            # threads reach here — the parakeet-preload retry loop, the hotkey
            # start path — plus _clear_speech_blocked.
            with self._speech_lock:
                new_cause = (cause != self._speech_blocked_cause)
                self._speech_blocked_cause = cause
                self._speech_blocked_detail = detail
                now = time.monotonic()
                do_notify = force_notify or new_cause or (
                    now - self._speech_blocked_last_notified
                    >= self._SPEECH_BLOCKED_RENOTIFY_S)
                if do_notify:
                    self._speech_blocked_last_notified = now
            if new_cause and getattr(self, "tray", None) is not None:
                # Only on a new cause: the item stays shown until recovery, so
                # re-notify calls need not re-touch the tray cross-thread.
                try:
                    self.tray.set_speech_blocked(True)
                except Exception:
                    pass
            if new_cause:
                self._log_error_event("speech_engine_blocked", detail)
                try:
                    with open(_startup_log_path(), "a", encoding="utf-8") as f:
                        f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                                f"Speech engine blocked: {detail}\n")
                except Exception:
                    pass
            if do_notify:
                headline, hint = speech_health.message_for(
                    cause, download_tamper=download_tamper)
                self._show_speech_blocked_toast(cause, headline, hint, detail)
        except Exception as e:
            print(f"[App] speech-health note failed (non-fatal): {e}")

    def _show_speech_blocked_toast(self, cause: str, headline: str, hint: str,
                                   detail: dict) -> None:
        """An action toast carrying the plain-English cause and a one-click
        'How to fix' (the self-service allow-list flow), with a tray-notice
        fallback. Thread-safe."""
        msg = f"{headline} {hint}"

        def _notify():
            try:
                self.app_window.show_action_toast(
                    msg, "How to fix", self._show_speech_fix, 30000)
            except Exception:
                try:
                    self.tray.notify(headline, brand.PRODUCT_NAME)
                except Exception:
                    pass

        try:
            self.app_window._ui_after(0, _notify)
        except Exception:
            pass

    def _show_speech_fix(self) -> None:
        """The self-service fix for an antivirus block: show the exact folder
        to allow-list, open it in Explorer, and send a detailed false-positive
        report so the detection is also cleared at source. The fleet error log
        already has the bare event (see _note_speech_blocked); this is the
        richer, user-consented report. Safe from any thread (tray or UI)."""
        try:
            import av_report
            # Snapshot the shared state, and decide whether to report, under
            # the lock — repeated clicks must not each POST a duplicate report.
            with self._speech_lock:
                cause = self._speech_blocked_cause or ""
                detail = dict(self._speech_blocked_detail or {})
                should_report = bool(cause) and cause != self._speech_reported_cause
                if should_report:
                    self._speech_reported_cause = cause
            if should_report:
                try:
                    from error_reporter import report_error
                    _auth = getattr(self, "_auth", None)
                    report = av_report.build_report(
                        cause=cause, detail=detail, app_version=APP_VERSION)
                    report_error(
                        f"AV false positive: {cause or 'speech blocked'}",
                        context=report,
                        user_email=getattr(_auth, "user_email", "") or None,
                    )
                except Exception:
                    pass
            folder = av_report.primary_allowlist_dir()
            self._open_folder(folder)
            # Single source of the fix copy (av_report), so it carries the
            # "restore any quarantined file" step and never drifts from the doc.
            # Pass the resolved folder so it is not re-walked and the opened
            # folder and the message can never disagree.
            msg = av_report.fix_message_compact(folder)

            def _notify():
                try:
                    self.app_window.show_action_toast(
                        msg, "Open folder",
                        lambda: self._open_folder(folder), 60000)
                except Exception:
                    try:
                        self.tray.notify(msg, brand.PRODUCT_NAME)
                    except Exception:
                        pass

            try:
                self.app_window._ui_after(0, _notify)
            except Exception:
                pass
        except Exception as e:
            print(f"[App] speech-fix flow failed (non-fatal): {e}")

    def _open_folder(self, path: str) -> None:
        """Open a folder in Explorer. Windows-only (os.startfile); a no-op with
        a logged note anywhere else. Never raises."""
        try:
            os.startfile(path)
        except Exception as e:
            print(f"[App] open folder failed (non-fatal): {e}")

    def _clear_speech_blocked(self) -> None:
        """An engine loaded after a block — recovery. Record it once and tell
        the user dictation is back, so a notice they saw is not left hanging."""
        with self._speech_lock:
            if not self._speech_blocked_cause:
                return
            prev = self._speech_blocked_cause
            self._speech_blocked_cause = ""
            self._speech_blocked_detail = {}
            # Allow a fresh report if it breaks again later this session.
            self._speech_reported_cause = ""
        if getattr(self, "tray", None) is not None:
            try:
                self.tray.set_speech_blocked(False)
            except Exception:
                pass
        try:
            self._log_error_event("speech_engine_recovered", {"from": prev})
        except Exception:
            pass
        try:
            self.app_window.show_toast(
                f"{brand.PRODUCT_NAME}: speech recognition is ready.", 4000)
        except Exception:
            pass

    def _evaluate_speech_health(self) -> None:
        """Called once the startup engine loads have settled. If at least one
        engine is ready, clear any prior block; otherwise classify why nothing
        can transcribe and surface it. Never raises."""
        try:
            if self._any_engine_ready():
                self._clear_speech_blocked()
                return
            import speech_health
            from asr_engine import model_files_present
            _ver = getattr(self.config, "parakeet_version", "v2")
            try:
                files = bool(model_files_present(version=_ver))
            except Exception:
                files = False
            # Prefer whichever engine recorded a failure; the Parakeet error is
            # the most informative on the English path.
            par_err = getattr(self.parakeet, "last_load_error", "") or ""
            exc = (par_err
                   or getattr(self.fast_transcriber, "last_load_error", "")
                   or getattr(self.transcriber, "last_load_error", ""))
            engine = "parakeet" if par_err else "whisper"
            cause = speech_health.classify_load_error(exc, files_present=files)
            self._note_speech_blocked(cause, engine, exc, files_present=files)
        except Exception as e:
            print(f"[App] speech-health evaluation failed (non-fatal): {e}")

    def _wire_hallucination_reporter(self) -> None:
        """Route degenerate-repetition detections into the fleet error log.

        Runs on the engines' transcription threads, so it must never raise and
        never block — _log_error_event is already fire-and-forget. event_type
        has no CHECK constraint on error_events, so "transcribe_repetition"
        needs no migration."""
        try:
            import hallucination
            import disfluency

            def _report(event_type: str, detail: dict) -> None:
                try:
                    # Diagnostics never carry what the user said unless they
                    # chose Cloud Sync (PRIVACY.md): the quality guards attach
                    # a text sample, which is dropped here otherwise.
                    if not self.db.sync_enabled and isinstance(detail, dict):
                        detail = {k: v for k, v in detail.items()
                                  if k not in ("sample", "text", "excerpt")}
                    self._log_error_event(event_type, detail)
                except Exception:
                    pass

            hallucination.set_reporter(_report)
            disfluency.set_reporter(_report)
            homophones.set_reporter(_report)
        except Exception as e:
            print(f"[App] hallucination reporter wiring failed (non-fatal): {e}")

    def _handle_no_speech(self, reason: str, duration_s: float,
                          peak: float) -> bool:
        """A dictation produced no usable text. If the in-recording probe
        found another mic hearing the user (chosen mic not worn / muted /
        wrong device), switch to it now and tell the user to repeat;
        otherwise just record the failure in the fleet error log. Returns
        True when a switch happened — the caller then skips the generic
        'No speech detected' feedback."""
        # Device name BEFORE consume — consuming advice clears the recorder's
        # cached name, which used to leave every mic_switched event with an
        # empty device field.
        device_name = getattr(self.recorder, "_active_device_name", "")
        # A short dictation can end before the ~0.9s probe has its verdict —
        # wait briefly rather than consuming None and losing the switch.
        try:
            _deadline = time.monotonic() + 1.0
            while (getattr(self.recorder, "probe_in_flight", False)
                   and time.monotonic() < _deadline):
                time.sleep(0.05)
        except Exception:
            pass
        advice = None
        try:
            advice = self.recorder.consume_mic_advice()
        except Exception:
            pass
        try:
            _voiced = self.recorder.voiced_seconds
        except Exception:
            _voiced = 0.0
        detail = {
            "reason": reason,
            "duration_s": round(duration_s, 2),
            "peak": round(peak, 5),
            "voiced_s": round(_voiced, 2),
            "device": device_name or (advice or {}).get("from", ""),
        }
        if advice:
            detail["switched_to"] = advice.get("to", "")
            detail["from_rms"] = advice.get("from_rms")
            detail["to_rms"] = advice.get("to_rms")
            self._log_error_event("mic_switched", detail)
            # Background thread like every other restart_warm call site — a
            # PortAudio re-init can take seconds and must not delay the toast
            # or hold the stop path.
            threading.Thread(target=self.recorder.restart_warm, daemon=True,
                             name="warm-restart-switch").start()
            _from = advice.get("from") or "the selected mic"
            _to = advice.get("to") or "another mic"
            # Deliberately NOT in _EXPECTED_PIPELINE_ERRORS: the user must see
            # this one (their words were lost; the next attempt will work).
            self.feedback.error_occurred(
                f"No audio on '{_from}', switched to '{_to}'. "
                "Please dictate again.")
            return True
        mic_side = peak < 0.004 or _voiced < 0.2
        # Only a near-silent clip can be Windows' doing: audible audio proves
        # the switches, mute and volume let sound through.
        if peak < 0.004 and self._handle_mic_blocked(
                peak, detail["device"], detail):
            return True
        self._log_error_event(
            "mic_silent" if mic_side else "transcribe_empty", detail)
        return False

    def _handle_mic_blocked(self, peak: float, device: str, detail: dict,
                            privacy_only: bool = False) -> bool:
        """A dictation heard nothing: ask Windows whether it is the reason (a
        microphone privacy switch off, the mic muted or at 0 volume, or a clip
        of pure zeros). When it is, log the exact cause, tell the user in one
        line with a button to the right Settings page, and return True so the
        caller skips its generic feedback. Only ever runs after a failed
        dictation, so a working setup never sees it. Never raises.

        detail is the caller's event payload; the Windows state is added to it
        either way so the fleet log can tell these cases apart."""
        try:
            import mic_access
            cause, diag = mic_access.diagnose(
                peak, device, privacy_only=privacy_only,
                duration_s=detail.get("duration_s"))
            detail["privacy"] = diag.get("privacy")
            if "endpoint" in diag:
                detail["endpoint"] = diag["endpoint"]
            detail["mic_cause"] = cause
            if not mic_access.is_blocking(cause):
                return False
            if privacy_only and not mic_access.is_privacy(cause):
                return False
            if (cause == mic_access.DIGITAL_SILENCE
                    and self._switch_from_dead_mic(device, detail)):
                return True
            message, button, uri = mic_access.message_for(cause, device)
            event = dict(detail, cause=cause)
            event.update({k: v for k, v in diag.items()
                          if k in ("endpoints", "endpoint_error")})
            self._log_error_event("mic_blocked", event)
            self._report_mic_blocked(cause, message, event)
            if cause == mic_access.DIGITAL_SILENCE:
                # A stream left silent by a sample-rate change or a driver
                # reset only recovers when reopened. Never here: a press right
                # after the toast would wait on the reopen and lose its first
                # words. The watchdog does it in a quiet spell, with backoff.
                self.recorder.request_dead_input_reopen()
            self._mic_fix = (message, button, uri, cause, device)
            self.feedback.error_occurred(message)
            return True
        except Exception as e:
            print(f"[App] mic check failed (non-fatal): {e}")
            return False

    def _switch_from_dead_mic(self, device: str, detail: dict) -> bool:
        """Auto mode: the mic sent pure silence, so move to the next mic and
        prove it carries sound (Recorder.switch_to_next_input), off the stop
        path. A pinned mic is the user's choice and is never switched.
        Returns True when a switch was started and the user told."""
        try:
            to = self.recorder.switch_from_dead_input()
        except Exception as e:
            print(f"[App] dead-mic switch failed (non-fatal): {e}")
            return False
        if not to:
            return False
        self._log_error_event("mic_switched", dict(
            detail, reason="dead_input", switched_to=to))
        threading.Thread(target=self.recorder.switch_to_next_input,
                         daemon=True, name="warm-restart-dead").start()
        self.feedback.error_occurred(
            f"No sound from '{device or 'the selected mic'}', switched to "
            f"'{to}'.\nPlease dictate again.")
        return True

    def _report_mic_blocked(self, cause: str, message: str, event: dict) -> None:
        """Once per cause per session to the BrightLink error log (Admin >
        Feedback & Reports > Errors), as the signed-in user."""
        reported = getattr(self, "_mic_blocked_reported", set())
        if cause in reported:
            return
        reported.add(cause)
        self._mic_blocked_reported = reported
        try:
            from error_reporter import report_error
            _auth = getattr(self, "_auth", None)
            report_error(
                f"{brand.PRODUCT_SHORT_NAME}: microphone blocked ({cause})",
                context=dict(event, shown=message, app_version=APP_VERSION),
                user_email=getattr(_auth, "user_email", "") or None,
                token=getattr(_auth, "access_token", "") or None,
            )
        except Exception as e:
            print(f"[App] mic-blocked report failed (non-fatal): {e}")

    def _open_mic_fix(self, uri: str, cause: str, device: str) -> None:
        """The toast button: open the Settings page, then watch for the fix
        for a few minutes. When Windows reports it fixed, reopen the mic (a
        stream opened while blocked can stay silent) and say so."""
        import mic_access
        mic_access.open_settings(uri)
        if cause == mic_access.DIGITAL_SILENCE:
            return  # nothing Windows reports; the next dictation tells

        def _fixed() -> bool:
            if mic_access.is_privacy(cause):
                return mic_access.privacy_cause(mic_access.privacy_state()) == mic_access.OK
            # Any audible peak: only the switch/volume state decides here.
            return not mic_access.is_blocking(mic_access.diagnose(1.0, device)[0])

        def _watch():
            deadline = time.monotonic() + self._MIC_FIX_WATCH_S
            while time.monotonic() < deadline:
                time.sleep(2.0)
                try:
                    if not _fixed():
                        continue
                except Exception as e:
                    print(f"[App] mic fix watch failed: {e}")
                    return
                try:
                    self.recorder.restart_warm()
                except Exception as e:
                    print(f"[App] mic reopen after fix failed: {e}")
                    self._log_error_event("mic_blocked_fixed", {
                        "cause": cause, "reopen_error": str(e)[:200]})
                    self.app_window.show_toast(
                        "Microphone is allowed now. Restart "
                        f"{brand.PRODUCT_SHORT_NAME} to use it.", 10000)
                    return
                self._log_error_event("mic_blocked_fixed", {"cause": cause})
                self.app_window.show_toast(
                    "Microphone is on. Dictate again.", 6000)
                return

        threading.Thread(target=_watch, daemon=True, name="mic-fix-watch").start()

    _MIC_FIX_WATCH_S = 300.0

    # A hotkey held at least this long should have produced far more audio than
    # the 0.3s floor. Below it, a near-empty clip is an accidental tap and there
    # is nothing wrong with the mic.
    _DEAD_CAPTURE_HELD_SECONDS = 1.0

    def _handle_dead_capture(self, captured_seconds: float) -> bool:
        """A dictation ended with essentially no audio. Tell an accidental tap
        (hotkey held about as briefly as the audio it produced) apart from a
        stream that was open, callbacking and carrying nothing — the state a
        Windows audio-engine restart leaves a live warm stream in.

        Only the second is recoverable, and it is the one that used to cost the
        rest of the session: every later press hit the same corpse and got a
        buzz, with nothing ever trying to reopen the stream (observed
        2026-08-07 — five dead presses over three minutes after Audiosrv was
        killed under the app). Returns True when a reconnect was started, in
        which case the caller skips the generic 'Recording too short' feedback.
        """
        try:
            held = float(getattr(self.recorder, "last_recording_seconds", 0.0))
        except Exception:
            held = 0.0
        if held < self._DEAD_CAPTURE_HELD_SECONDS:
            return False
        print(f"[App] Held {held:.1f}s but captured {captured_seconds:.2f}s, "
              f"mic stream is dead; reconnecting.")
        _dead = {
            "held_seconds": round(held, 2),
            "captured_seconds": round(captured_seconds, 2),
            "device": getattr(self.recorder, "_active_device_name", ""),
        }
        # A privacy switch can refuse the stream outright rather than feed it
        # zeros: that is not a dead stream, and reconnecting will not help.
        if self._handle_mic_blocked(0.0, _dead["device"], _dead,
                                    privacy_only=True):
            return True
        self._log_error_event("capture_dead", _dead)
        # Background thread like every other restart_warm call site — a
        # PortAudio re-init can take seconds and must not hold the stop path.
        threading.Thread(target=self.recorder.restart_warm, daemon=True,
                         name="warm-restart-dead-capture").start()
        # A second dead capture soon after the first means reopening our own
        # stream did not help: the Windows audio engine itself is hung
        # (2026-10-05). Same when Windows Audio is not running at all. Only a
        # restart of the engine fixes that, so offer it as a button.
        now = time.monotonic()
        last = getattr(self, "_last_dead_capture_ts", 0.0)
        self._last_dead_capture_ts = now
        import audio_engine
        repeated = bool(last) and now - last < self._DEAD_CAPTURE_REPEAT_SECONDS
        if repeated or not audio_engine.service_running():
            self.feedback.error_occurred(self._AUDIO_ENGINE_DOWN_MSG)
        else:
            self.feedback.error_occurred(
                "Microphone stopped responding, reconnected. Please dictate again.")
        return True

    _DEAD_CAPTURE_REPEAT_SECONDS = 300.0
    _AUDIO_ENGINE_DOWN_MSG = "Windows audio has stopped responding."

    def _restart_audio_engine(self) -> None:
        """Kill the hung Windows audio engine and restart Windows Audio
        (one UAC prompt), then reopen our mic stream. Safe from any thread;
        the work runs on its own so neither the UI nor the tray menu blocks."""
        if getattr(self, "_audio_restart_running", False):
            return
        self._audio_restart_running = True

        def _run():
            import audio_engine
            try:
                self.app_window.show_toast(
                    "Restarting Windows audio. Click Yes on the Windows prompt.",
                    8000)
                code = audio_engine.restart(log_path=_startup_log_path())
                with open(_startup_log_path(), "a", encoding="utf-8") as f:
                    f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                            f"Audio engine restart: exit {code}\n")
                self._log_error_event("audio_engine_restart", {"exit_code": code})
                if code == audio_engine.RESTARTED:
                    self._last_dead_capture_ts = 0.0
                    self.recorder.restart_warm()
                    self.app_window.show_toast(
                        "Windows audio restarted. Dictate again.", 6000)
                elif code == audio_engine.CANCELLED:
                    self.app_window.show_action_toast(
                        "Audio not restarted. Dictation stays off until it is.",
                        "Restart audio", self._restart_audio_engine)
                else:
                    self.app_window.show_toast(
                        "Couldn't restart Windows audio. Restart your PC.", 10000)
            except Exception as e:
                print(f"[App] Audio engine restart failed: {e}")
                self.app_window.show_toast(
                    "Couldn't restart Windows audio. Restart your PC.", 10000)
            finally:
                self._audio_restart_running = False

        threading.Thread(target=_run, daemon=True,
                         name="audio-engine-restart").start()

    def _set_hotkey_capture(self, active: bool) -> None:
        """Suspend every global bind while the dashboard records a new shortcut.

        RegisterHotKey swallows its combo before any window sees it, so with the
        binds live the recorder can never observe the very keys the user is most
        likely to press — their current shortcuts. Worse, the press FIRES the
        action: the refine trigger copies the selection with a synthetic Ctrl+C,
        which the focused capture window then recorded as the new shortcut (the
        "pressed ALT+R, got CTRL+C" bug)."""
        try:
            if active:
                if self.hotkey_manager.state == AppState.RECORDING:
                    self._on_cancel_recording()
                self.spoken_feedback.cancel()
                self.feedback_hotkey_manager.suspend()
                self.hotkey_manager.suspend()
                self.refine_hotkey_manager.suspend()
                print("[App] Global hotkeys suspended for shortcut capture.")
            else:
                if "alt+f" not in {str(self.config.hotkey).lower(),
                                    str(self.config.refine_hotkey).lower(),
                                    str(getattr(self.config, "ptt_hotkey", "")).lower()}:
                    self.feedback_hotkey_manager.resume()
                self.hotkey_manager.resume()
                self.refine_hotkey_manager.resume()
                print("[App] Global hotkeys resumed.")
        except Exception as e:
            print(f"[App] Hotkey capture toggle failed: {e}")
            # Never leave the app with no hotkeys because a suspend half-failed.
            if not active:
                try:
                    self.hotkey_manager.register()
                    self.refine_hotkey_manager.register()
                except Exception:
                    pass

    def _on_hotkey_change(self, new_hotkey: str, report=None) -> None:
        """Called when the user saves a new hotkey in the dashboard."""
        print(f"[App] Updating hotkey to: {new_hotkey}")
        # Re-registering mid-recording kills the release-poll thread without
        # firing key-up, wedging the state machine at RECORDING — cancel first.
        if self.hotkey_manager.state == AppState.RECORDING:
            self._on_cancel_recording()
        self.config.hotkey = new_hotkey
        self.config.save_async()
        status = self.hotkey_manager.update_hotkey(new_hotkey)
        if report:
            report(status)

    def _on_refine_hotkey_change(self, new_hotkey: str, report=None) -> None:
        """Called when the user saves a new refine hotkey in the dashboard."""
        print(f"[App] Updating refine hotkey to: {new_hotkey}")
        self.config.refine_hotkey = new_hotkey
        self.config.save_async()
        status = self.refine_hotkey_manager.update_hotkey(new_hotkey)
        if report:
            report(status)

    def _on_ptt_hotkey_change(self, new_hotkey: str, report=None) -> None:
        """Called when the user saves the push-to-talk bind in the dashboard.

        Its own callback rather than the generic settings path, so the save can
        report back whether the combo actually registered."""
        print(f"[App] Updating push-to-talk hotkey to: {new_hotkey!r}")
        self.config.ptt_hotkey = new_hotkey
        self.config.save_async()
        if not self._core_ready.is_set():
            # Core still building — the value is saved and picked up on init.
            if report:
                report({"ok": True, "os_level": True, "combo": new_hotkey,
                        "detail": "pending"})
            return
        if self.hotkey_manager.state == AppState.RECORDING:
            self._on_cancel_recording()
        status = self.hotkey_manager.update_ptt_hotkey(new_hotkey or "")
        if report:
            report(status)

    def _ai_accuracy_check_on(self) -> bool:
        """Whether the background AI check on dictations is enabled."""
        return bool(getattr(self.config, "ai_accuracy_check", AI_ACCURACY_CHECK_DEFAULT))

    def _new_spec_fixer(self, live: bool):
        """The AI check that runs while the user talks (speculative_fix.py),
        or None: Live Typing (the words are already typed), the AI check off,
        or no AI to ask. Same switch and same data as the post-paste check,
        which it moves earlier; nothing new leaves the PC."""
        old = getattr(self, "_spec", None)
        if old is not None:
            old.stop()
        self._spec = None
        try:
            if live or not self._ai_accuracy_check_on() or not self.ai_refiner.is_available:
                return None
            from speculative_fix import SpeculativeFixer
            self._spec = SpeculativeFixer(
                self.ai_refiner, self._names_block,
                paragraphs=bool(getattr(self.config, "auto_paragraphs", True)))
        except Exception as e:
            print(f"[App] Live AI check unavailable: {e}")
            self._spec = None
        return self._spec

    def _names_block(self, text: str) -> str:
        """The names and work words the AI check gets with `text`
        (vocab_context.py): the user's own vocabulary, CRM names, job words
        and everyday tool names that bear on it. "" on any failure, which
        only costs the check its hints."""
        try:
            import job_vocab
            import vocab_context
            email = self._account_email()
            roles = job_vocab.effective_roles(self.config, email)
            user_terms = [e.get("term") for e in self._user_entries("vocabulary")
                          if isinstance(e, dict)]
            # CRM names only while the CRM-names switch is on: turning it off
            # must take them out of every correction path, this one included.
            crm = (list(getattr(self, "_estate_terms", None) or [])
                   if getattr(self.config, "managed_vocab", True) else [])
            return vocab_context.block(
                text, user_terms, crm,
                job_vocab.terms_for(roles, email),
                job_vocab.job_line(self.config, email))
        except Exception as e:
            print(f"[App] Names for the AI check skipped: {e}")
            return ""

    def _on_voice_consent(self, enabled) -> None:
        """Push the server's answer into the Settings toggle. `enabled` is None
        when the server could not be reached, and the switch then stays in its
        unknown state rather than claiming the user opted out."""
        try:
            self.app_window.set_voice_training_state(enabled)
        except Exception as e:
            print(f"[VoiceTraining] could not update settings UI: {e}")

    def _on_settings_change(self, key: str, value) -> None:
        """Called when the user saves a setting in the Settings panel."""
        print(f"[App] Setting changed: {key} = {runtime_log.safe_value(value)}")
        setattr(self.config, key, value)
        # Cloud Sync: remember when a synced preference changed here, so the
        # newer change wins on the user's other PCs.
        from cloud_sync import SYNCED_SETTINGS, now_iso
        if key in SYNCED_SETTINGS:
            stamps = dict(getattr(self.config, "sync_stamps", None) or {})
            stamps[key] = now_iso()
            self.config.sync_stamps = stamps
        self.config.save_async()
        if key == "cloud_sync":
            self.cloud_sync.set_enabled(bool(value))
            return
        if key == "send_diagnostics":
            self.db.set_diagnostics_enabled(bool(value))
            import error_reporter
            error_reporter.set_enabled(bool(value))
            return
        if key in SYNCED_SETTINGS:
            self.cloud_sync.push_settings_soon()
        if self._core_ready.is_set():
            self._apply_runtime_setting(key, value)
        else:
            # Core still building (first seconds after launch) — apply the
            # runtime side once it exists. The config value is already saved.
            threading.Thread(
                target=lambda: (self._core_ready.wait(30.0),
                                self._apply_runtime_setting(key, value)),
                daemon=True, name="deferred-setting",
            ).start()

    def _apply_synced_setting(self, key: str, value) -> None:
        """Adopt a preference Cloud Sync brought from another PC. Same effect
        as the user changing it here, minus the new timestamp (the change was
        made there, at the time it carries)."""
        print(f"[Sync] Setting from another PC: {key} = {runtime_log.safe_value(value)}")
        setattr(self.config, key, value)
        self.config.save_async()
        if self._core_ready.is_set():
            self._apply_runtime_setting(key, value)
        try:
            self.app_window.reflect_setting(key, value)
        except Exception as e:
            print(f"[Sync] could not update settings UI for {key}: {e}")

    def _apply_runtime_setting(self, key: str, value) -> None:
        if key == "voice_isolation":
            if value and getattr(self, "parakeet", None) is not None \
                    and self.parakeet.is_loaded:
                self._start_voice_isolation()
            elif not value:
                self._stop_voice_isolation()
            return
        if key == "anthropic_api_key":
            self.ai_refiner.update_api_key(value)
            self.popup.set_ai_refiner(self.ai_refiner)
        elif key == "openrouter_api_key":
            self.ai_refiner.update_openrouter_key(value)
            self.popup.set_ai_refiner(self.ai_refiner)
        elif key == "input_device":
            self.recorder.input_device = value.strip() if value else ""
            # Clear cached device index so next recording re-enumerates with the new choice
            self.recorder._active_device_index = None
            self.recorder._active_device_name = ""
            # The user's explicit choice outranks anything the probe learned.
            self.recorder.clear_mic_memory()
            # Warm stream is bound to the old device — reopen on the new one
            threading.Thread(
                target=self.recorder.restart_warm, daemon=True, name="warm-restart"
            ).start()
        elif key == "warm_mic":
            threading.Thread(
                target=lambda: self.recorder.set_warm(bool(value)),
                daemon=True, name="warm-toggle",
            ).start()
        elif key == "whisper_model":
            self._apply_model_change(value)
        elif key == "sound_feedback":
            self.feedback.sound_enabled = bool(value)
        elif key == "start_with_windows":
            threading.Thread(
                target=_sync_startup, args=(bool(value),),
                daemon=True, name="startup-entry",
            ).start()
        elif key == "popup_height":
            self.popup.set_popup_height(value)
        elif key == "popup_offset":
            self.popup.set_popup_offset(value)
        elif key == "popup_align":
            self.popup.set_popup_align(value)
        elif key == "badge_dismiss_on_key":
            self.popup.set_badge_dismiss_on_key(value)
        elif key == "compact_pill":
            self.popup.set_compact(value)
        elif key == "hide_popup_in_screenshots":
            self.popup.set_capture_hidden(value)
        elif key == "openrouter_model":
            self.ai_refiner.openrouter_model = (value or "").strip() or self.ai_refiner.openrouter_model
        elif key == "auto_punctuate":
            self.transcriber.auto_punctuate = bool(value)
            self.fast_transcriber.auto_punctuate = bool(value)
            self.parakeet.auto_punctuate = bool(value)
        elif key == "end_punctuation":
            import sentence_end
            mode = value if value in sentence_end.MODES else sentence_end.DEFAULT_MODE
            for eng in (self.transcriber, self.fast_transcriber, self.parakeet):
                eng.end_punctuation = mode
        elif key == "live_captions":
            # Live update, no restart. Captions reuse the already-loaded fast
            # model, so there's nothing to build — the next recording picks it up.
            self.config.live_captions = bool(value)
        elif key == "copy_to_clipboard":
            from injector import Injector
            Injector.keep_clipboard = bool(value)
        elif key == "inject_method":
            # Injector is built once; update its strategy in place (whitelist-guarded).
            self.injector.method = value if value in {"clipboard", "keystrokes", "auto"} else "clipboard"
        elif key == "mode":
            if self.hotkey_manager.state == AppState.RECORDING:
                self._on_cancel_recording()
            self.hotkey_manager.mode = value
        elif key == "ptt_hotkey":
            # Re-registering mid-recording wedges the state machine (same
            # reason _on_hotkey_change cancels first).
            if self.hotkey_manager.state == AppState.RECORDING:
                self._on_cancel_recording()
            self.hotkey_manager.update_ptt_hotkey(value or "")

    def _apply_model_change(self, value: str) -> None:
        """Swap the accurate whisper model. No-op when unchanged (every Save
        used to discard and reload the model). Deferred while recording."""
        if value == self.transcriber.model_size:
            return
        if self.hotkey_manager.state == AppState.RECORDING:
            self._pending_model_change = value
            print(f"[App] Model change to '{value}' queued until recording ends.")
            return
        self._pending_model_change = None
        from transcriber import Transcriber
        _ap = getattr(self.config, "auto_punctuate", True)
        new_t = Transcriber(
            model_size=value,
            language=self.config.language,
            auto_punctuate=_ap,
            end_punctuation=getattr(self.config, "end_punctuation", "smart"),
        )
        self.transcriber = new_t
        if self._use_parakeet():
            # Same rule as startup: beside Parakeet it loads when a path needs it.
            print(f"[App] Accurate model set to '{value}' (loads on demand).")
            return
        threading.Thread(
            target=new_t.load_model, daemon=True, name="model-reload"
        ).start()
        print(f"[App] Transcriber reloading model '{value}' in background…")

    # ------------------------------------------------------------------
    # Recording pipeline
    # ------------------------------------------------------------------

    def _on_stream_inject(self, chunk: str):
        """Type a locked chunk into the target app live (called from the
        StreamingSession worker thread — Win32 only, no tkinter).

        Injects ONLY while the original recording target is still the
        foreground window. A focus change returns None: the session SKIPS the
        chunk and retries next tick, so a transient flick (toast, alt-tab and
        back) pauses the stream instead of killing it. It also flips
        _live_focus_lost so the finalize reconcile never backspaces after any
        focus wobble. Returning False (transport failure) freezes the stream."""
        try:
            fg = ctypes.windll.user32.GetForegroundWindow()
        except Exception:
            fg = 0
        if not self._recording_hwnd or fg != self._recording_hwnd:
            self._live_focus_lost = True
            return None
        try:
            return bool(self.injector.inject_stream(chunk))
        except Exception as e:
            print(f"[App] Live stream-inject error: {e}")
            return False

    def _reconcile_live(self, streamed: str, target: str, can_backspace: bool) -> tuple[bool, int]:
        """Converge the live-streamed text already in the document to the final
        `target` text. Returns (ok, our_char_count_in_doc).

        The ONLY place a backspace is ever sent for live-inject — and it deletes
        strictly OUR OWN streamed characters (bounded by len(streamed)), never the
        user's content. When backspacing isn't safe (focus left the field / stream
        froze), append the missing tail words with ZERO deletions instead."""
        if streamed == target:
            return True, len(streamed)

        if can_backspace:
            common = os.path.commonprefix([streamed, target])
            # Back off to the last word boundary so we never re-type a word fragment
            # (e.g. "ice"→"ice cream" must not leave "ic" + "e cream").
            if common and common[-1] != " " and (len(common) < len(streamed)
                                                  and len(common) < len(target)):
                cut = common.rfind(" ")
                common = common[: cut + 1] if cut >= 0 else ""
            n_del = len(streamed) - len(common)
            tail = target[len(common):]
            # delete_stream, NOT send_backspaces: deletions must ride the same
            # transport as the streamed text (WM_CHAR queue for native apps) or
            # trailing backspaces can interleave AFTER the tail and eat it.
            ok_del = self.injector.delete_stream(n_del) if n_del > 0 else True
            if not ok_del:
                # The deletion did not land (target window busy or hung). Typing
                # the corrected tail now would append it AFTER the characters we
                # failed to remove — a visible mash of both versions. Leave what
                # is on screen: it is still what the user said, just less
                # polished, which beats garbled text every time. Same rule the
                # direct-inject paths follow after a partial send.
                print(f"[App] Live reconcile: delete of {n_del} chars failed, "
                      "leaving the streamed text as-is, no retype")
                return False, len(streamed)
            ok_type = self.injector.inject_stream(tail) if tail else True
            return ok_type, len(target)

        # Append-only fallback: never delete. Align by CONTENT, not word count:
        # find where the tail of what we actually typed appears in the target
        # and append only what follows it. The old count-based slice re-inserted
        # whole passages whenever the live wording diverged from the final
        # transcription (the "it typed my line again at the end" bug).
        def _nw(w: str) -> str:
            return w.strip(".,!?;:\"'").lower()

        sw = streamed.split()
        tw = target.split()
        idx = None
        k = min(8, len(sw))
        if k:
            probe = [_nw(w) for w in sw[-k:]]
            tn = [_nw(w) for w in tw]
            for i in range(len(tw) - k, -1, -1):  # rightmost match wins
                if tn[i:i + k] == probe:
                    idx = i + k
                    break
        remainder = tw[idx:] if idx is not None else tw[len(sw):]
        # The junction word may have gained punctuation in the final pass
        # ("end" → "end.") — carry it across since we can't backspace.
        lead = " " if streamed else ""
        if idx is not None and idx > 0 and sw:
            bp = tw[idx - 1]
            if bp and bp[-1] in ".,!?;:" and sw[-1][-1:] != bp[-1]:
                lead = bp[-1] + (" " if remainder else "")
        if not remainder:
            if idx is not None and lead not in ("", " "):
                ok = self.injector.inject_stream(lead.rstrip())
                return ok, len(streamed) + len(lead.rstrip())
            return True, len(streamed)
        add = lead + " ".join(remainder)
        if getattr(self.config, "trailing_space", False):
            add += " "
        ok = self.injector.inject_stream(add)
        return ok, len(streamed) + len(add)

    def _on_start_recording(self) -> None:
        self._last_dictation_ts = time.time()
        mic_open = False
        try:
            # _on_state_change captures the target synchronously on the hotkey
            # thread. Preserve that snapshot: by the time this daemon callback
            # runs, focus may already have moved to the popup or another window.
            # These reads are fallback-only if the normal capture was missing.
            try:
                if not self._recording_hwnd:
                    self._recording_hwnd = ctypes.windll.user32.GetForegroundWindow()
                print(f"[App] Recording started, target hwnd={self._recording_hwnd:#x}")
            except Exception:
                if not getattr(self, "_recording_hwnd", 0):
                    self._recording_hwnd = 0
            # If the synchronous identity lookup failed, retry against its
            # preserved HWND rather than whichever window is foreground now.
            try:
                _app_snapshot = getattr(self, "_recording_app", None) or {}
                if not (_app_snapshot.get("app_name") or _app_snapshot.get("app_exe")):
                    from app_icons import capture_app_info
                    self._recording_app = capture_app_info(self._recording_hwnd)
                    self._recording_email = self._is_email_window(
                        self._recording_hwnd, self._recording_app)
            except Exception:
                if not getattr(self, "_recording_app", None):
                    self._recording_app = {"app_name": "", "app_exe": ""}
            # Capture mouse position now — user is hovering near the target text field
            if not (hasattr(self, "_rec_cursor_x") and hasattr(self, "_rec_cursor_y")):
                try:
                    pt = ctypes.wintypes.POINT()
                    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                    self._rec_cursor_x, self._rec_cursor_y = pt.x, pt.y
                except Exception:
                    self._rec_cursor_x, self._rec_cursor_y = 0, 0
            # Per-dictation audio persistence (history playback/retry). The
            # writer is a cheap object here — the WAV opens lazily on the
            # first background write, never on this hotkey-press path.
            from audio_store import DictationAudioWriter
            self._audio_writer = DictationAudioWriter()
            # Start capture FIRST, beep second — the beep is the user's cue to
            # speak, so audio must already be flowing when they hear it. (With
            # the warm mic this also captures ~0.8s of pre-roll.)
            self.recorder.start()
            mic_open = True
            self._mic_open_ts = time.monotonic()
            # Whose dictation this is, read while they are the one speaking
            # (an attribute read): a name learned from it later goes to
            # nobody else (_learn_accepted_names).
            self._rec_owner = self._account_email()
            self._press_mark("capture")
            # Instant press = warm stream was live + pre-roll seeded: nothing
            # lost. Any other start had a window where speech was dropped —
            # log it so those events are countable in the fleet log instead of
            # anecdotal ("it missed my first words").
            _recovery = getattr(self.recorder, "last_start_recovery", None)
            if _recovery:
                self._log_error_event("mic_press_recovered", dict(_recovery))
            # Watchdog reopened a stream that was callbacking but carrying only
            # silence. Cleared here because nothing else does — unlike
            # last_start_recovery, which start() resets on every press.
            _silent = getattr(self.recorder, "last_silence_recovery", None)
            if _silent:
                self.recorder.last_silence_recovery = None

                def _log_silent(_s=dict(_silent)):
                    # Registry read off the press path; tells a privacy
                    # switch apart from a muted or broken mic in the log.
                    try:
                        import mic_access
                        _s["privacy"] = mic_access.privacy_state()
                    except Exception:
                        pass
                    self._log_error_event("mic_stream_silent", _s)

                threading.Thread(target=_log_silent, daemon=True,
                                 name="log-mic-silent").start()
            # No engine can turn this recording into text. Remind the user why
            # (throttled, no disk I/O) so a press into silence is explained
            # rather than mysterious — the exact symptom users report. Snapshot
            # the shared state under the lock so a concurrent recovery can't
            # hand us a set cause with an already-cleared detail.
            with self._speech_lock:
                _cause = self._speech_blocked_cause
                _d = dict(self._speech_blocked_detail or {})
            if _cause and not self._any_engine_ready():
                self._note_speech_blocked(
                    _cause,
                    _d.get("engine", ""), _d.get("signature", ""),
                    files_present=_d.get("files_present"),
                    download_tamper=bool(_d.get("tamper")),
                )
            # Normally already played on the hotkey thread the moment the key
            # went down (see _on_state_change). This is the cold/recovered path,
            # where the cue waits until audio is proven to be flowing.
            if not getattr(self, "_start_cue_played", False):
                self.feedback.recording_started()
                self._press_mark("cue")
            self._start_cue_played = False
            self._schedule_press_report()
            # The status pill went up as "Starting…" on the hotkey thread;
            # audio is now proven flowing, so flip it to "Recording".
            self.popup.set_status_text("Recording")

            # Auto-stop timer: toggle_timeout (toggle mode only) and max_recording_duration (all modes)
            _timeouts = []
            if self.config.mode == "toggle" and getattr(self.config, "toggle_timeout", 0) > 0:
                _timeouts.append(self.config.toggle_timeout)
            if getattr(self.config, "max_recording_duration", 0) > 0:
                _timeouts.append(self.config.max_recording_duration)
            if _timeouts:
                self._recording_timer = threading.Timer(min(_timeouts), self._auto_stop_recording)
                self._recording_timer.daemon = True
                self._recording_timer.start()

            # Parakeet mode: incremental committed-prefix transcription. Long
            # dictations are transcribed while you speak, so the tail left at
            # hotkey-release is always small — stop latency stays constant.
            if self._use_parakeet():
                # Live Typing (opt-in): words are injected into the target app AS
                # you speak. Only in Parakeet mode (needs the stable incremental
                # stream). Reset per-dictation focus state; suppress the caption
                # bar since the app itself now shows the text.
                live = bool(getattr(self.config, "live_inject", False))
                self._live_inject_active = live
                self._live_focus_lost = False
                from stream_session import StreamingSession
                spec = self._new_spec_fixer(live)
                self.parakeet.set_boost_terms(
                    self._own_hotwords().split(",")
                    if getattr(self.config, "name_boost", False) else ())
                session = StreamingSession(
                    self.recorder,
                    self.parakeet,
                    context_words=self._get_context_words(),
                    hotwords=self._get_hotwords(),
                    on_caption=self.popup.update_caption,
                    captions_enabled=bool(getattr(self.config, "live_captions", False)) and not live,
                    on_inject=self._on_stream_inject if live else None,
                    live_inject=live,
                    audio_sink=self._audio_writer,
                    auto_paragraphs=bool(getattr(self.config, "auto_paragraphs", True)),
                    trim_silence=bool(getattr(self.config, "trim_silence", True)),
                    voice_track=self._new_voice_track(live),
                    on_hypothesis=spec.feed if spec is not None else None,
                )
                self._session = session
                session.start()
                # After a quiet spell, bring the model back into memory while
                # they talk, so it is ready when they stop.
                _warm = getattr(self, "_keep_warm", None)
                if _warm is not None:
                    _warm.note_press()
            else:
                self._live_inject_active = False
            # Last, once the mic and the stream are running.
            self._show_update_card((getattr(self, "_rec_anchor_x", 0),
                                    getattr(self, "_rec_anchor_y", 0)))
        except Exception as e:
            print(f"[App] Failed to start recording: {e}")
            # The pill went up as "Starting…"; never leave it implying the
            # mic is listening. Say it failed, then clear it. Only when the mic
            # itself would not open: any later error is not the mic's fault.
            try:
                if not mic_open:
                    self.popup.flash_mic_failed(
                        hwnd=getattr(self, "_recording_hwnd", 0) or 0,
                        cursor_x=getattr(self, "_rec_anchor_x", 0),
                        cursor_y=getattr(self, "_rec_anchor_y", 0))
            except Exception as pe:
                print(f"[App] Mic failed pill not shown: {pe}")
            self.feedback.error_occurred(str(e))
            self.hotkey_manager.set_idle()

    def _on_stop_recording(self) -> None:
        # The key-up moment, before any stop-path work: the recorder keeps the
        # end of a word still being spoken at the release (Recorder.mark_release).
        release_ts = time.monotonic()
        self._last_dictation_ts = time.time()
        from memory_guard import own_process_stats
        _stats_at_stop = own_process_stats()
        # Which keys the stop press is holding, so the badge that follows can
        # tell them from a key pressed after the text lands (Enter). Here, not
        # on the hotkey thread: it reads every key's state (1-2 ms).
        try:
            self.popup.note_dictation_stop_keys()
        except Exception as e:
            print(f"[App] stop-key snapshot failed: {e}")
        self._cancel_recording_timer()
        session = self._session
        self._session = None
        # The live AI check: no new calls from here. What it already knows is
        # read below without waiting; a call still in flight may still land
        # before the tail decode finishes.
        spec = getattr(self, "_spec", None)
        self._spec = None
        if spec is not None:
            spec.stop()
        # Take ownership of this dictation's audio writer. Every discard path
        # below must abort() it; the success path finish()es it under the
        # history row's created_at so playback/retry can find the clip.
        audio_writer = getattr(self, "_audio_writer", None)
        self._audio_writer = None

        # Stop the whisper-fallback caption loop (Parakeet captions live inside
        # the streaming session) and wait for any in-flight tick, so no caption
        # tick still holds the fast model's lock when the final pass needs it.
        self._caption_stop_event.set()
        self._caption_loop_running.clear()
        _ct = self._caption_thread
        if _ct is not None and _ct.is_alive():
            _ct.join(timeout=0.5)

        self._dictation_seq += 1
        seq = self._dictation_seq

        transcribed_text: str = ""
        # The recogniser's own (word, confidence) record for this dictation.
        # Empty is a valid state (whisper preview paths, a build with no
        # log-prob support), and every phrase-learning gate fails closed on it.
        _conf: list = []
        hwnd = self._recording_hwnd
        upgrading = False
        final_audio = None
        capture_rate = max(1, self.recorder.active_sample_rate)

        try:
            # A quick-tap can race the async start thread: this handler may run
            # before recorder.start() executed. Wait briefly so we stop the real
            # stream instead of leaving an orphaned always-on recording.
            if not self.recorder.is_recording:
                for _ in range(25):
                    if self.recorder.is_recording:
                        break
                    time.sleep(0.02)
            try:
                self.recorder.mark_release(release_ts)
            except Exception as e:
                print(f"[App] release tail mark failed: {e}")

            total_samples = self.recorder.total_recorded_samples
            self.feedback.recording_stopped()

            _ctx = self._get_context_words()
            # Whisper only: the managed/CRM set must never reach a decoder
            # prompt (see _get_prompt_hotwords). Parakeet's own call sites keep
            # the full list, where it can only fix casing.
            _hw = self._get_prompt_hotwords()

            if session is not None:
                # ── Parakeet path: committed prefix + tail-only final pass ──
                text, tail_audio, capture_rate = session.finalize()
                final_audio = tail_audio
                # Committed chunks are already in the writer (session sink);
                # the tail completes the clip. Discard paths abort() below.
                if audio_writer is not None and tail_audio is not None:
                    audio_writer.write(tail_audio, capture_rate)
                _streamed = session.injected_text if self._live_inject_active else ""
                # Near-silence gate: when nothing was committed while speaking
                # and the whole result came from an essentially silent tail,
                # it's a hallucination (dead/muted mic), not dictation. Skip the
                # gate if live-inject already typed real words on screen.
                if text and not session.committed_text and not _streamed:
                    import numpy as _np
                    _peak = (float(_np.max(_np.abs(tail_audio)))
                             if tail_audio is not None and len(tail_audio) else 0.0)
                    if _peak < 0.004:
                        print(f"[App] Discarding near-silence result ({len(text)} chars) "
                              f"(peak={_peak:.4f}), mic delivered no speech.")
                        text = ""
                if not text:
                    if _streamed:
                        # Final pass came back empty but we already typed live from
                        # real hypotheses — keep what's on screen rather than
                        # backspacing it out. Reconcile below becomes a no-op.
                        text = _streamed
                        print(f"[App] Empty final pass; keeping streamed text ({len(_streamed)} chars).")
                    else:
                        if total_samples < capture_rate * 0.3:
                            if not self._handle_dead_capture(
                                    total_samples / float(capture_rate)):
                                print("[App] Recording too short, ignoring.")
                                self.feedback.error_occurred("Recording too short")
                        else:
                            print("[App] Empty transcription result.")
                            import numpy as _np
                            _pk = (float(_np.max(_np.abs(tail_audio)))
                                   if tail_audio is not None and len(tail_audio)
                                   else 0.0)
                            if not self._handle_no_speech(
                                    "empty_result",
                                    total_samples / float(capture_rate), _pk):
                                self.feedback.error_occurred("No speech detected")
                        if audio_writer is not None:
                            audio_writer.abort()
                        self.hotkey_manager.set_idle()
                        return
                transcribed_text = text
                _conf = session.confidence
                # Fixes the AI check found while the user talked: word swaps
                # applied with no wait (speculative_fix.py). Never under Live
                # Typing (no fixer then): those words are already typed. The
                # engine's word scores go with it: a misspelt name is put
                # right only where the engine itself was unsure of it.
                if spec is not None:
                    try:
                        _sf, _n, _hit, _tot = spec.apply_fixes(transcribed_text, _conf)
                        if _n:
                            transcribed_text = _sf
                        print(f"[SpecFix] hit {_hit}/{_tot} sentences, {_n} fix(es) applied, "
                              f"{spec.stats['fix_calls']} check(s) "
                              f"({spec.stats['tail_calls']} on the sentence being spoken), "
                              f"{spec.stats['plan_calls']} paragraph plan(s)")
                    except Exception as e:
                        print(f"[SpecFix] apply failed, engine text kept: {e}")
                # Upgrade = LLM context-fix only. Parakeet already beats the
                # local whisper models on English accuracy, so a whisper
                # re-pass would usually be a downgrade, so skip it. Still
                # offered after a full live check: the live check applies name
                # fixes only, and the offer is where other fixes are decided.
                upgrading = (self.ai_refiner.is_available
                             and self._ai_accuracy_check_on()
                             and len(text.split()) >= 4)
                print(f"[App] Transcription (parakeet): {len(text)} chars")
                self._report_stop_timing(
                    release_ts, _stats_at_stop,
                    (len(tail_audio) / capture_rate) if tail_audio is not None else 0.0)
            else:
                # ── Whisper fallback path ──
                audio = self.recorder.stop()

                if audio is None or len(audio) < capture_rate * 0.3:
                    _got = (len(audio) / float(capture_rate)
                            if audio is not None else 0.0)
                    if audio_writer is not None:
                        audio_writer.abort()
                    self.hotkey_manager.set_idle()
                    if not self._handle_dead_capture(_got):
                        print("[App] Recording too short, ignoring.")
                        self.feedback.error_occurred("Recording too short")
                    return

                final_audio = audio
                # Silence gate BEFORE the fast pass — near-silent clips must
                # never reach the model at all: whisper invents fluent text on
                # silence/noise, and anything it returns here gets injected.
                # (The old gate only ran when the fast pass came back empty.)
                import numpy as _np
                _clip_peak = float(_np.max(_np.abs(final_audio))) if len(final_audio) else 0.0
                if _clip_peak < 0.002:
                    print(f"[App] Near-silent clip (peak={_clip_peak:.4f}), "
                          "skipping transcription entirely.")
                    if audio_writer is not None:
                        audio_writer.abort()
                    self.hotkey_manager.set_idle()
                    if not self._handle_no_speech(
                            "near_silence", len(final_audio) / capture_rate,
                            _clip_peak):
                        self.feedback.error_occurred("No speech detected")
                    return
                if audio_writer is not None:
                    audio_writer.write(final_audio, capture_rate)
                print(
                    f"[App] Transcribing {len(final_audio) / capture_rate:.1f}s of audio at {capture_rate} Hz..."
                )
                fast_text = self.fast_transcriber.transcribe(
                    final_audio, capture_rate, context_words=_ctx,
                    hotwords_str=_hw, conf_out=_conf).strip()
                if fast_text:
                    transcribed_text = fast_text
                    upgrading = True
                    print(f"[App] Fast transcription: {len(fast_text)} chars")
                else:
                    # Fast model found nothing. If the clip is essentially
                    # silence, report immediately — the old behaviour queued a
                    # synchronous accurate pass behind any in-flight upgrade on
                    # the same lock, freezing "Transcribing…" for 10-30s.
                    import numpy as _np
                    peak = float(_np.max(_np.abs(final_audio))) if len(final_audio) else 0.0
                    if peak < 0.002:
                        print("[App] Silence detected, skipping accurate fallback.")
                        if audio_writer is not None:
                            audio_writer.abort()
                        self.hotkey_manager.set_idle()
                        if not self._handle_no_speech(
                                "near_silence",
                                len(final_audio) / capture_rate, peak):
                            self.feedback.error_occurred("No speech detected")
                        return
                    # The fast pass left its own words in _conf; this is a
                    # different decode of the same audio, so start clean rather
                    # than align the final text against two overlapping records.
                    del _conf[:]
                    text = self.transcriber.transcribe(
                        final_audio, capture_rate, context_words=_ctx,
                        hotwords_str=_hw, conf_out=_conf).strip()
                    if not text:
                        print("[App] Empty transcription result.")
                        if audio_writer is not None:
                            audio_writer.abort()
                        self.hotkey_manager.set_idle()
                        if not self._handle_no_speech(
                                "empty_result",
                                len(final_audio) / capture_rate, peak):
                            self.feedback.error_occurred("No speech detected")
                        return
                    transcribed_text = text
                    self._update_context(text)
                    print(f"[App] Transcription: {len(text)} chars")

        except Exception as e:
            print(f"[App] Transcription pipeline error: {e}")
            import traceback

            traceback.print_exc()
            if audio_writer is not None:
                audio_writer.abort()
            self.feedback.error_occurred(str(e))
            self.hotkey_manager.set_idle()
            return

        # Stutters and restarts once more over the WHOLE dictation. The engines
        # already run destutter per streamed chunk, so a double that straddles
        # a chunk join ("…you" | "you click…") used to survive. Idempotent on
        # text it already cleaned. Skipped under Live Typing: those words are
        # already in the document.
        if transcribed_text and not getattr(self.config, "live_inject", False):
            _ds = destutter(transcribed_text, source="assembled")
            if _ds != transcribed_text:
                transcribed_text = _ds

        # Sound-alike words picked from the rest of the sentence ("Revenue one
        # this quarter" -> "won"). Over the WHOLE dictation, so a shape that
        # straddles a streamed chunk join is still seen, and before spoken
        # commands so every later pass works on the corrected words. Skipped
        # under Live Typing for the same reason as destutter.
        if transcribed_text and not getattr(self.config, "live_inject", False):
            _hf = self._fix_homophones(transcribed_text, "assembled", _conf)
            if _hf != transcribed_text:
                print(f"[App] Sound-alike fix: {len(transcribed_text)} -> {len(_hf)} chars")
                transcribed_text = _hf

        # Spoken symbol commands: "slash settings" -> "/settings". Applied once
        # here so injection, the popup, history logging, the upgrade passes and
        # the live-typing reconcile all see the same converted text.
        if transcribed_text and getattr(self.config, "spoken_punctuation", True):
            _sc = apply_spoken_commands(transcribed_text)
            if _sc != transcribed_text:
                print(f"[App] Spoken symbols: {len(transcribed_text)} -> {len(_sc)} chars")
                transcribed_text = _sc

        # "scratch that" and "press enter", only when switched on. Never under
        # Live Typing: those words are already in the document.
        press_enter = False
        if (transcribed_text and getattr(self.config, "voice_commands", False)
                and not getattr(self.config, "live_inject", False)):
            _vc, press_enter = apply_voice_commands(transcribed_text)
            if _vc != transcribed_text:
                transcribed_text = _vc
                upgrading = False   # a second pass would bring the words back
                if not transcribed_text:
                    print("[App] Voice command: everything scratched")
                    if audio_writer is not None:
                        audio_writer.abort()
                    self.hotkey_manager.set_idle()
                    self.feedback.error_occurred("Scratched, nothing typed")
                    return

        # Spoken lists: "first … second …" becomes a numbered list, an
        # announced comma series becomes bullets. Before the user libraries so
        # a snippet BODY is never re-shaped — a body is verbatim, and one
        # holding "First Floor, Second Avenue" is not a list. Skipped under
        # Live Typing, where the words are already in the user's document and
        # a restructure would mean deleting and retyping most of them.
        if (transcribed_text and getattr(self.config, "auto_lists", True)
                and not getattr(self.config, "live_inject", False)):
            _lf = format_lists(transcribed_text)
            if _lf != transcribed_text:
                print("[App] Spoken list laid out")
                transcribed_text = _lf

        # Email layout: greeting, sign-off and name on their own lines, but
        # only when the dictation started in an email client. Same position
        # and same Live Typing exemption as the list layout, for the same
        # reasons (a snippet body is verbatim; live-typed words are already in
        # the document).
        _email_ctx = self._email_layout_on()
        _signoff_ctx = not _email_ctx and self._signoff_layout_on()
        if transcribed_text and _email_ctx:
            _ef = format_email(transcribed_text, self._sender_name)
            if _ef != transcribed_text:
                print("[App] Email laid out")
                transcribed_text = _ef
        elif transcribed_text and _signoff_ctx:
            # Anywhere else only an unmistakable close with a name after it
            # ("kind regards Ryan") moves onto its own lines.
            _sf = format_signoff(transcribed_text, self._sender_name)
            if _sf != transcribed_text:
                print("[App] Sign-off laid out")
                transcribed_text = _sf

        # The user's own vocabulary corrections, then their snippets — same
        # single post-processing point, for the same reason. Vocabulary first,
        # so a corrected term can complete a snippet trigger ("pipe drive link"
        # -> "Pipedrive link" -> the URL) but never the reverse.
        # Paragraphs where the topic changes: the AI plan made while the user
        # talked, then the local rules for whatever it never saw (the last
        # sentences, or no AI). Parakeet path only, like the pause breaks;
        # never under Live Typing; a list or email layout is left alone
        # (single line breaks), and it runs before snippets so a snippet
        # body is never split.
        if (transcribed_text and session is not None
                and getattr(self.config, "auto_paragraphs", True)
                and not getattr(self.config, "live_inject", False)):
            try:
                from paragraphs import split_local
                from speculative_fix import apply_paragraphs, sentence_key
                _keys, _covered = (spec.paragraph_plan() if spec is not None
                                   else (set(), set()))
                _pp = apply_paragraphs(
                    transcribed_text, _keys, _covered,
                    local_rules=lambda t, c: split_local(t, c, sentence_key))
                if _pp != transcribed_text:
                    print(f"[App] Paragraphs: {transcribed_text.count(chr(10) * 2) + 1}"
                          f" -> {_pp.count(chr(10) * 2) + 1}")
                    transcribed_text = _pp
            except Exception as e:
                print(f"[App] Paragraph layout skipped: {e}")

        _spoken = transcribed_text
        transcribed_text = self._apply_user_libraries(transcribed_text, _conf)
        # The words are final now, so judge the full stop on them: the engine
        # judged "localhost three one zero four", not "localhost:3104".
        transcribed_text = self._resettle_ending(transcribed_text, _spoken)

        # ── Injection — isolated so a failure never prevents the popup ──────────
        # Whole block in try/finally: even if focus/release/inject/feedback throw,
        # set_idle() ALWAYS fires, so the "Transcribing…" pill is never orphaned
        # on screen (it hides via the is_user_facing guard in _on_state_change).
        result = False
        _live_del = 0   # chars we put in the doc via live-inject (for popup Replace)
        # Pre-set so the failure log below can read them even when the try
        # block threw before assigning them.
        _inject_exc = ""
        _streamed_live = ""
        focus_unchanged = False
        try:
            # Fast path: in the overwhelmingly common case the target window
            # never lost focus during recording (the popup is WS_EX_NOACTIVATE),
            # so both the SetForegroundWindow dance AND the browser DOM-focus
            # click are unnecessary — skipping them saves ~0.5-0.7s per dictation
            # and avoids the synthetic click pressing arbitrary page UI.
            fg_now = 0
            try:
                fg_now = ctypes.windll.user32.GetForegroundWindow()
            except Exception:
                pass

            _rec_child = getattr(self, "_recording_child", 0)

            # ── Dynamic injection re-targeting ──────────────────────────────
            # The target is captured at record START, but the user may not have
            # clicked into a text box until DURING dictation — or may have moved
            # from one field into another. Re-read the live focus now and, if it
            # points at a control that can actually take text, send the dictation
            # THERE instead of the stale start capture. If the live foreground is
            # somewhere text can't go (a click on empty space or a button) keep
            # the start capture, so a stray click never strands the text. Live
            # Typing is exempt: its words already streamed into the start target
            # as the user spoke, so retargeting would strand them.
            _target_is_live_focus = False
            _live_typing = session is not None and self._live_inject_active
            if not _live_typing and fg_now:
                try:
                    live_child, live_caret = _capture_focus_target(fg_now)
                    live_editable = _looks_editable(
                        live_caret,
                        self._get_window_class(live_child),
                        self._get_window_class(fg_now))
                    _new_hwnd, _new_child, _target_is_live_focus = \
                        _choose_inject_target(hwnd, _rec_child,
                                              fg_now, live_child, live_editable)
                    if _target_is_live_focus and (
                            _new_hwnd != hwnd or _new_child != _rec_child):
                        print(f"[App] Inject retarget: start hwnd={hwnd:#x} "
                              f"child={_rec_child:#x} -> live hwnd={_new_hwnd:#x} "
                              f"child={_new_child:#x}")
                        # The live control drives the browser DOM-focus click too,
                        # if it's ever needed — keep the caret consistent with it.
                        self._recording_caret = live_caret
                    hwnd, _rec_child = _new_hwnd, _new_child
                except Exception as e:
                    print(f"[App] Inject retarget check failed (non-fatal): {e}")

            # In hold mode the user's hand is on the hotkey — they can't have
            # clicked elsewhere. In toggle mode, require the mouse to be where
            # it was at recording start: a click inside the same browser window
            # would have moved DOM focus without changing the Win32 foreground.
            same_cursor = True
            if self.config.mode != "hold":
                try:
                    pt = ctypes.wintypes.POINT()
                    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                    same_cursor = (
                        abs(pt.x - getattr(self, "_rec_cursor_x", 0))
                        + abs(pt.y - getattr(self, "_rec_cursor_y", 0))
                    ) < 4
                except Exception:
                    same_cursor = False
            # When the live foreground already owns an insertable control (the
            # user's most-recent click put focus there) focus is already correct
            # — skip the SetForegroundWindow dance AND the browser DOM-focus
            # click. Otherwise fall back to the start-capture focus contract.
            focus_unchanged = _target_is_live_focus or (
                bool(hwnd) and fg_now == hwnd and same_cursor)

            if not focus_unchanged:
                self._focus_window(hwnd, child=_rec_child)

            # Release modifier keys BEFORE the browser focus click so Chrome never
            # receives a spurious Alt key-up that would activate its menu bar and
            # steal focus away from the search/input element we're about to click.
            from injector import _release_modifiers
            _release_modifiers()

            # Browser windows (ChatGPT, Gmail, Outlook web, etc.) — Win32
            # SetForegroundWindow restores the Chrome/Firefox Win32 focus but does
            # NOT restore the JS/DOM focus of the contenteditable or ProseMirror
            # input. Simulate a click at the recording-start cursor position to
            # re-establish the browser's internal focus before Ctrl+V. Only needed
            # when focus was actually lost — if the browser stayed foreground the
            # DOM focus is still intact.
            _BROWSER_PREFIXES = ("Chrome_WidgetWin_", "Mozilla", "CEF-")
            _BROWSER_EXACT = {
                "Chrome_WidgetWin_1",
                "MozillaWindowClass",
                "MozillaDialogClass",
                "Chrome_RenderWidgetHostHWND",
            }
            if not focus_unchanged:
                try:
                    cls = self._get_window_class(hwnd)
                    if cls and (
                        cls in _BROWSER_EXACT
                        or any(cls.startswith(p) for p in _BROWSER_PREFIXES)
                    ):
                        # Click the CARET position captured at record start, not
                        # the mouse position: the mouse may have hovered a link or
                        # button, and clicking there unfocuses the input (or fires
                        # page UI). Fall back to the mouse only if no caret.
                        _caret = getattr(self, "_recording_caret", (0, 0))
                        if _caret and (_caret[0] or _caret[1]):
                            _cx, _cy = _caret
                        else:
                            _cx, _cy = self._rec_cursor_x, self._rec_cursor_y
                        self._click_to_restore_focus(_cx, _cy, hwnd)
                except Exception as e:
                    print(f"[App] Browser focus click error: {e}")

            try:
                _text_to_inject = transcribed_text
                if (getattr(self.config, "trailing_space", False)
                        and not _text_to_inject.endswith("\n")):
                    _text_to_inject += " "
                _streamed_live = (session.injected_text
                                  if (session is not None and self._live_inject_active)
                                  else "")
                if _streamed_live:
                    # Live Typing: text is already in the app as the user spoke.
                    # Converge it to the final result — backspacing ONLY our own
                    # streamed characters, and only when the target field is
                    # provably still focused (else append the tail, no deletes).
                    can_bs = (not self._live_focus_lost
                              and not session.stream_frozen
                              and focus_unchanged)
                    print(f"[App] Live reconcile: streamed={len(_streamed_live)} "
                          f"target={len(_text_to_inject)} backspace={can_bs}")
                    result, _live_del = self._reconcile_live(
                        _streamed_live, _text_to_inject, can_bs)
                    print(f"[App] Live reconcile result={result} del={_live_del}")
                else:
                    print(f"[App] Injecting: {len(_text_to_inject)} chars")
                    # Modifiers already released above — skip the second release.
                    # Pass the capture target so the paste refuses a wrong
                    # foreground and native WM_CHAR posts to the original control.
                    result = self.injector.inject(
                        _text_to_inject, release_mods=False,
                        target_hwnd=hwnd, target_child=_rec_child)
                    print(f"[App] Inject result: {result}")
            except Exception as e:
                _inject_exc = str(e)
                print(f"[App] Injection error (popup will still appear): {e}")

            if (result and (press_enter or getattr(self.config, "auto_enter", False))
                    and self._auto_enter_allowed()):
                import keyboard as kb
                time.sleep(0.05)
                try:
                    self.popup.note_synthetic_enter()
                except Exception:
                    pass
                kb.send("enter")

            # Keep a manual Ctrl+V fallback when enabled. A successful paste
            # already left its verified text there: rewriting it now races the
            # target's queued Ctrl+V. Direct input and failures still need a copy.
            if getattr(self.config, "copy_to_clipboard", False) and transcribed_text:
                self._retain_dictation_for_recovery(
                    _text_to_inject, result and not _streamed_live)

            self.feedback.transcription_complete(transcribed_text)
            # Impact stats: count this dictation for the signed-in account.
            # total_samples is the monotonic capture length; voiced_seconds is
            # the speech-only portion (recorder energy gate) so the wpm stat
            # reflects how fast the user actually talks, not their pauses.
            try:
                try:
                    _voiced = self.recorder.voiced_seconds
                except Exception:
                    _voiced = 0.0
                self.stats.record_dictation(
                    len(transcribed_text.split()),
                    total_samples / float(capture_rate or 1),
                    voiced_seconds=_voiced,
                )
            except Exception as e:
                print(f"[Stats] record failed (non-fatal): {e}")
            _app = getattr(self, "_recording_app", None) or {}
            # The timestamp is minted HERE so the saved clip and the history
            # row share one identity — audio_store keys the WAV by created_at.
            import datetime as _dt
            _created_at = _dt.datetime.now(_dt.timezone.utc).isoformat()
            try:
                _meta = self._engine_meta()
            except Exception:
                _meta = {}
            if audio_writer is not None:
                audio_writer.finish(_created_at)
                # Offer the clip to voice training. Silent no-op unless the
                # user has switched it on: the trainer checks consent itself
                # rather than trusting this call site to remember to.
                try:
                    self.voice_trainer.offer(_created_at, excerpt=transcribed_text)
                except Exception as e:
                    print(f"[VoiceTraining] offer failed (non-fatal): {e}")
            threading.Thread(
                target=self.db.log_transcription,
                args=(transcribed_text,),
                kwargs={"app_name": _app.get("app_name", ""),
                        "app_exe": _app.get("app_exe", ""),
                        "created_at": _created_at,
                        "meta": _meta},
                daemon=True,
            ).start()
            # Cloud Sync: this dictation's recording to the user's other PCs.
            # No-op unless they turned Cloud Sync on.
            if audio_writer is not None:
                try:
                    self.cloud_sync.upload_clip(_created_at)
                except Exception as e:
                    print(f"[Sync] clip upload failed (non-fatal): {e}")

            # ── Fleet error log ──────────────────────────────────────────────
            if not result and transcribed_text:
                # The user SAW a transcription but it never landed in their app
                # — exactly the failure class the super-admin error log exists
                # to catch. The injector's structured detail says why: elevated
                # target, moved foreground, partial WM_CHAR, clipboard refusal.
                # Live Typing never calls inject(), so last_failure would be a
                # STALE record from a previous dictation — skip it there.
                _fail = ({} if _streamed_live
                         else dict(getattr(self.injector, "last_failure",
                                           None) or {}))
                if _inject_exc:
                    _fail["exception"] = _inject_exc[:300]
                _fail.setdefault("chars", len(transcribed_text))
                _fail["live_typing"] = bool(_streamed_live)
                _fail["focus_unchanged"] = bool(focus_unchanged)
                self._log_error_event(
                    "inject_failed", _fail,
                    window_class=self._get_window_class(hwnd),
                    transcription_created_at=_created_at)
            elif (result and not _streamed_live
                    and not press_enter
                    and not getattr(self.config, "auto_enter", False)):
                # A claimed success is not always the truth ("cursor stays,
                # text never appears"). Classic Edit controls can be read back
                # cheaply — verify in the background and log a false success.
                # Telemetry only: NEVER re-inject on a failed check (a false
                # negative would duplicate the text). Skipped under auto_enter:
                # the Enter we just sent submits-and-clears chat inputs, which
                # would read back empty and flood the log with phantoms.
                _v_cls = self._get_window_class(hwnd)

                def _verify(_t=_text_to_inject, _c=_rec_child, _cls=_v_cls,
                            _ca=_created_at,
                            _m=getattr(self.injector, "last_method", "")):
                    time.sleep(0.5)  # let the WM_CHAR queue / paste settle
                    try:
                        from injector import verify_text_landed
                        landed = verify_text_landed(_c, _t)
                    except Exception:
                        return
                    if landed is False:
                        print("[App] Inject verify: text NOT found in target control.")
                        self._log_error_event(
                            "inject_false_success",
                            {"method": _m, "chars": len(_t)},
                            window_class=_cls,
                            transcription_created_at=_ca)

                threading.Thread(target=_verify, daemon=True,
                                 name="inject-verify").start()
        except Exception as e:
            print(f"[App] Finalize error (popup will still appear): {e}")
        finally:
            self.hotkey_manager.set_idle()
            if self._pending_model_change:
                self._apply_model_change(self._pending_model_change)

        # ── Popup — shown unless the user turned it off in Settings ──────────────
        # It doubles as the manual-insert fallback when injection failed, so when
        # show_popup is off but injection ALSO failed, still show it: silently
        # losing text is worse than an unwanted popup. undo_count=0 when injection
        # failed: Replace must NOT Ctrl+Z the user's own prior edits.
        _undo_n = 1 if result else 0
        # Live-injected dictations were typed as many keystroke bursts, so Replace
        # must delete exactly the chars we put in (backspace) rather than one Ctrl+Z.
        _live_dc = _live_del if (result and _live_del) else 0
        if getattr(self.config, "show_popup", True) or not result:
            self.popup.show_cursor_icon(
                transcribed_text,
                on_insert=lambda t=transcribed_text, h=hwnd, c=_rec_child: self._insert_text(t, h, c),
                on_replace=lambda new_text, t=transcribed_text, h=hwnd, uc=_undo_n, dc=_live_dc, c=_rec_child, rc=list(_conf), who=getattr(self, "_rec_owner", None): self._replace_text(new_text, h, t, undo_count=uc, del_chars=dc, child=c, heard_conf=rc, heard_owner=who),
                on_insert_result=lambda new_text, h=hwnd, c=_rec_child: self._insert_refined(new_text, h, c),
                inserted=result,
                hwnd=hwnd,
                cursor_x=0,
                cursor_y=0,
                upgrading=upgrading,
                session=seq,
            )

        # Background upgrade — session-stamped so a slow upgrade from dictation
        # N can never attach its text to dictation N+1's popup.
        if upgrading:
            if session is not None:
                def _upgrade_llm(_text=transcribed_text, _seq=seq,
                                 _rec=list(_conf)):
                    final = _text
                    try:
                        # Same ending as the inserted text: the correction
                        # likes to close sentences, and accepting it would
                        # otherwise put back a stop Sentence Endings removed.
                        fixed = sentence_end.match_ending(
                            self.ai_refiner.context_fix(_text, self._names_block(_text)), _text)
                        # The LLM decides only the words the engine itself was
                        # unsure of; every word it heard clearly keeps the
                        # injected spelling (word_confidence.py).
                        fixed = self._restrict_fix(_text, fixed, _rec)
                        if fixed and fixed != _text:
                            print(f"[App] LLM context-fix: {len(_text)} -> {len(fixed)} chars")
                            final = fixed
                            self.popup.set_upgrade_result(final, session=_seq)
                        else:
                            self.popup.clear_upgrading(session=_seq)
                    except Exception as e:
                        print(f"[App] LLM context-fix error: {e}")
                        self.popup.clear_upgrading(session=_seq)
                    self._update_context(final)
                threading.Thread(target=_upgrade_llm, daemon=True, name="context-fix").start()
            elif final_audio is not None:
                _fast = transcribed_text
                _upg_ctx = _ctx
                _upg_hw = _hw
                def _upgrade(_audio=final_audio, _rate=capture_rate, _ft=_fast,
                             _ctx=_upg_ctx, _hw=_upg_hw, _seq=seq,
                             _email=_email_ctx, _signoff=_signoff_ctx):
                    accurate = self.transcriber.transcribe(
                        _audio, _rate, context_words=_ctx, hotwords_str=_hw).strip()
                    if not accurate:
                        self.popup.clear_upgrading(session=_seq)
                        return
                    # Same sound-alike fix as the injected text, or the
                    # upgrade would offer "one" back in place of "won".
                    accurate = self._fix_homophones(accurate, "upgrade")
                    # Same spoken-symbol conversion as the injected text — the
                    # upgrade must not undo "/settings" back into "slash settings".
                    if getattr(self.config, "spoken_punctuation", True):
                        accurate = apply_spoken_commands(accurate)
                    accurate = self._resettle_ending(accurate, accurate)
                    # ...and the same email layout, or accepting it would put
                    # the greeting and sign-off back on one line.
                    if _email:
                        accurate = format_email(accurate, self._sender_name)
                    elif _signoff:
                        accurate = format_signoff(accurate, self._sender_name)
                    offered = False
                    # Show Whisper result immediately so the upgrade button appears fast
                    if accurate != _ft:
                        print(f"[App] Accurate transcription: {len(accurate)} chars")
                        self.popup.set_upgrade_result(accurate, session=_seq)
                        offered = True
                    final = accurate
                    if self.ai_refiner.is_available and self._ai_accuracy_check_on():
                        try:
                            fixed = sentence_end.match_ending(
                                self.ai_refiner.context_fix(accurate, self._names_block(accurate)), accurate)
                            if fixed and fixed != accurate:
                                print(f"[App] LLM context-fix: {len(accurate)} -> {len(fixed)} chars")
                                final = fixed
                                self.popup.set_upgrade_result(final, session=_seq)
                                offered = True
                        except Exception as e:
                            print(f"[App] LLM context-fix error, using Whisper result: {e}")
                    if not offered:
                        self.popup.clear_upgrading(session=_seq)
                    self._update_context(final)
                threading.Thread(target=_upgrade, daemon=True, name="accurate-transcription").start()
        else:
            # No upgrade pass — the injected text is the best we'll have; feed
            # it to the rolling context now.
            if session is not None:
                self._update_context(transcribed_text)

    def _on_cancel_recording(self) -> None:
        session = self._session
        self._session = None
        _writer = getattr(self, "_audio_writer", None)
        self._audio_writer = None
        if _writer is not None:
            _writer.abort()
        self._caption_stop_event.set()
        self._caption_loop_running.clear()
        try:
            if session is not None:
                session.abort()
            # Wait briefly for an in-flight async start before deciding there is
            # nothing to stop — otherwise a quick tap leaves an orphaned stream
            # recording forever (and prepends stale audio to the next dictation).
            if not self.recorder.is_recording:
                for _ in range(25):
                    if self.recorder.is_recording:
                        break
                    time.sleep(0.02)
            if self.recorder.is_recording:
                self.recorder.stop()
            self.feedback.recording_stopped()
            print("[App] Recording cancelled (short tap).")
        except Exception as e:
            print(f"[App] Error cancelling recording: {e}")
        finally:
            self._cancel_recording_timer()
            self.hotkey_manager.set_idle()
            if self._pending_model_change:
                self._apply_model_change(self._pending_model_change)

    def _cancel_recording_timer(self) -> None:
        t = self._recording_timer
        if t is not None:
            t.cancel()
            self._recording_timer = None

    def _auto_stop_recording(self) -> None:
        """Fired by the auto-stop timer — behaves like the user releasing the
        hotkey that STARTED this recording.

        The owning bind matters: both handlers ignore a source that doesn't own
        the recording, so the old source-less calls silently no-opped whenever
        the push-to-talk bind had started it — and this timer is the only thing
        that recovers a recording whose key-up was never seen (stuck key, driver
        hiccup). Without it the app sits on "Recording" and ignores the hotkey
        until it is restarted, which is the exact failure the cap exists for."""
        hm = self.hotkey_manager
        if hm.state != AppState.RECORDING:
            return
        source = getattr(hm, "_rec_source", "main") or "main"
        print(f"[App] Auto-stopping recording (timeout reached, source={source})")
        # PTT is hold semantics whatever the global mode says; only the main
        # bind in toggle mode stops on a second press.
        if source == "main" and hm.mode == "toggle":
            hm._on_key_down(source="main")
        else:
            hm._on_key_up(source=source)

    def _get_context_words(self) -> str:
        with self._context_lock:
            return " ".join(self._context_deque)

    def _update_context(self, text: str) -> None:
        with self._context_lock:
            self._context_deque.extend(text.split()[-30:])

    def _account_email(self) -> str:
        return (getattr(self._auth, "user_email", "") or "")

    def _adopt_user_libraries(self, email: str) -> None:
        """Claim signed-out entries for this account and migrate the legacy
        comma-separated vocabulary field. Best-effort — a failure here must
        never stop the app finishing sign-in."""
        try:
            import vocab_store
            moved = vocab_store.adopt_local_entries(self.config, email)
            migrated = vocab_store.migrate_legacy_vocabulary(self.config, email)
            if moved or migrated:
                print(f"[App] User libraries: adopted {moved}, "
                      f"migrated {migrated} legacy term(s)")
        except Exception as exc:
            print(f"[App] User library setup failed (non-fatal): {exc}")

    def _approvals(self):
        """The one holder of snippets waiting for an OK."""
        store = getattr(self, "_snippet_approvals", None)
        if store is None:
            from snippet_approval import SnippetApprovals
            store = self._snippet_approvals = SnippetApprovals()
        return store

    def _announce_waiting_snippets(self, email: str) -> None:
        """One quiet notice per incoming change: tray, else corner toast."""
        count = self._approvals().take_unannounced(self.config, email)
        if not count:
            return
        noun = "snippet" if count == 1 else "snippets"
        verb = "is" if count == 1 else "are"
        message = (f"{count} {noun} from your account {verb} waiting for your "
                   f"OK. Open Snippets in the Learning tab.")

        def _notify():
            tray = getattr(self, "tray", None)
            if tray is None or not tray.notify(message, brand.PRODUCT_NAME):
                self.app_window.show_toast(message, 8000)

        self.app_window._ui_after(0, _notify)

    def _sync_user_libraries(self) -> None:
        """Two-way merge of vocabulary and snippets with Supabase.

        Pull, merge by `updated_at`, write the result back locally, then push
        the merged set so the other machine converges too. Entirely optional:
        if the tables do not exist the fetch returns [] and everything carries
        on from the local copy, which is what actually drives dictation.

        Snippets differ: an incoming new or changed one waits for an OK on this
        PC (snippet_approval) and only what is newer here is pushed.
        """
        try:
            import vocab_store
        except Exception as exc:
            print(f"[App] Library sync unavailable (non-fatal): {exc}")
            return
        email = self._account_email()
        changed = False
        for kind in ("vocabulary", "snippets"):
            try:
                if kind == "snippets":
                    remote = self.db.fetch_library(kind, strict=True)
                    if remote is None:
                        continue    # unread account: keep, push nothing
                    approvals = self._approvals()
                    held = approvals.waiting(self.config, email)
                    push, updated = approvals.sync(self.config, email, remote)
                    # Redraw only for something new to show: a redraw empties
                    # an editor somebody is typing in.
                    changed = (changed or updated
                               or approvals.waiting(self.config, email) != held)
                    self.db.push_library(kind, push)
                    self._announce_waiting_snippets(email)
                    continue
                remote = self.db.fetch_library(kind)
                local = vocab_store.load_all(self.config, kind, email)
                merged = vocab_store.merge(local, remote)
                if merged != local:
                    vocab_store.save(self.config, kind, merged, email)
                    changed = True
                # Push unconditionally: a first sync has nothing remote to
                # merge, and the local rows still need to get up there.
                self.db.push_library(kind, merged)
            except Exception as exc:
                print(f"[App] {kind} sync failed (non-fatal): {exc}")
        if changed:
            try:
                self.app_window.refresh_libraries()
            except Exception:
                pass

    def _user_entries(self, kind: str) -> list:
        """This account's live vocabulary/snippet entries. Read straight from
        the in-memory config — the dictation path must never wait on a network
        call, so sync only ever writes here in the background."""
        try:
            import vocab_store
            return vocab_store.load(self.config, kind, self._account_email())
        except Exception as exc:
            print(f"[App] {kind} load failed (non-fatal): {exc}")
            return []

    def _phrases(self):
        """This account's learned-phrase store, or None when the feature is off
        or the store cannot be opened. Rebuilt on an account change."""
        if not getattr(self.config, "learned_phrases", True):
            return None
        try:
            key = (self._account_email() or "").strip().lower()
        except Exception:
            return None     # auth not up yet — the caller is on the dictation
                            # path and must never raise for a missing store
        if self._phrase_store is not None and self._phrase_store_key == key:
            return self._phrase_store
        try:
            import phrase_learning
            self._phrase_store = phrase_learning.PhraseStore(key)
            self._phrase_store_key = key
        except Exception as exc:
            print(f"[App] Phrase store unavailable (non-fatal): {exc}")
            self._phrase_store = None
            self._phrase_store_key = None

        # Seed per-user contextual boost into the fresh store.
        self._init_user_context(key)
        return self._phrase_store

    def _user_ctx(self):
        """The UserContext booster for this account, or None (also before
        __init__ has set it, as in tests that build a bare app)."""
        return getattr(self, "_user_context", None)

    def _init_user_context(self, key: str) -> None:
        """Build and seed the user context booster."""
        try:
            from user_context import build_for
            email = self._account_email() or ""
            # Role: super_admin for known addresses / BrightLink team.
            role = ""
            if email.endswith("@ftc.co.uk") or "ryan" in email.lower():
                role = "super_admin"
            # Check Supabase role if available.
            try:
                supa_role = getattr(self, "db", None)
                if hasattr(supa_role, "get_role"):
                    r = supa_role.get_role()
                    if r:
                        role = r
            except Exception:
                pass
            self._user_context = build_for(
                email=email,
                role=role,
                phrase_store=self._phrase_store,
            )
            seeded = self._user_context.stats.get("term_count", 0) + \
                     self._user_context.stats.get("phrase_count", 0)
            if seeded > 0:
                print(f"[UserContext] seeded {seeded} terms for {email or 'local'}"
                      f" ({'super_admin' if self._user_context._is_bl else 'user'})")
        except Exception as exc:
            print(f"[UserContext] seed failed (non-fatal): {exc}")

    def _resettle_ending(self, text: str, before: str) -> str:
        """sentence_end.resettle under the user's Sentence Endings setting."""
        if not text or not getattr(self.config, "auto_punctuate", True):
            return text
        return sentence_end.resettle(
            text, before, getattr(self.config, "end_punctuation", "smart"))

    def _apply_user_libraries(self, text: str, conf=None) -> str:
        """Vocabulary corrections then snippet expansion. Never raises: a bad
        entry must degrade to the raw transcript, never lose the dictation.

        `conf` is the recogniser's own (word, confidence) record for this
        dictation. It drives phrase_learning only — nothing else here reads it,
        and its absence costs a dictation's worth of learning, never the text."""
        if not text:
            return text
        try:
            from text_expansion import (apply_snippets, apply_vocabulary,
                                         apply_vocabulary_fuzzy)
            vocab = self._user_entries("vocabulary")
            # Exact mishearing pairs are a user-only concept: managed entries
            # carry no sounds_like, so including them here would only cost
            # regex branches.
            fixed = apply_vocabulary(text, vocab)
            # The user's job words with their own capitals ("riddor" ->
            # "RIDDOR"). Distinctive terms only; the rest of each pack goes to
            # the AI accuracy check (job_vocab.py). Its own guard: a bad pack
            # must not cost the user their own vocabulary above.
            try:
                import job_vocab
                fixed = job_vocab.apply_job_casing(
                    fixed, job_vocab.effective_roles(self.config, self._account_email()),
                    self._account_email())
            except Exception as exc:
                print(f"[App] Job word casing skipped: {exc}")
            # Phonetic safety net for close mishearings nobody listed
            # ("vercell" -> "Vercel"). Additive, bounded, and off the
            # transcription/injection path entirely; a kill switch each in case
            # either tier misfires.
            if getattr(self.config, "vocab_fuzzy", True):
                # User entries FIRST: the precompute dedups case-insensitively
                # and keeps the first spelling it sees, so a hand-typed term
                # always beats a managed one that collides with it.
                # With the engine's confidence record, company and CRM names
                # may only rewrite a span it was unsure of (see the docstring
                # there). No record: exactly the old behaviour.
                _wc = None
                if conf:
                    import word_confidence
                    _wc = word_confidence.aligned(fixed, conf)
                fixed = apply_vocabulary_fuzzy(
                    fixed, vocab + self._managed_entries(), word_conf=_wc)
            # Phrases this user actually repeats: rescue the spans the engine
            # itself was unsure about, then learn from what is left. Learning
            # runs on the CORRECTED text and BEFORE snippets — a snippet body is
            # text the user typed once, not something they say, and counting it
            # would teach the app its own output.
            # Its own try/except, not the outer one: a bug in the newest pass
            # here must not cost the user the vocabulary corrections that
            # already ran above.
            try:
                store = self._phrases()
                if store is not None:
                    import phrase_learning
                    word_conf = phrase_learning.align(fixed, conf)
                    rescued = phrase_learning.apply_learned_phrases(
                        fixed, store.phrases(), word_conf)
                    if rescued != fixed:
                        print(f"[App] Learned phrases: {len(fixed)} -> {len(rescued)} chars")
                        word_conf = phrase_learning.align(rescued, conf)
                        fixed = rescued
                    # Whole phrases said all the time ("push everything to
                    # main"): repair the one word the engine slipped on.
                    heard = []
                    repaired = phrase_learning.apply_habits(
                        fixed, store.habit_counts(), word_conf,
                        store.habit_index(), store.forgotten_norms(),
                        heard=heard)
                    if repaired != fixed:
                        print(f"[App] Habit phrases: {len(fixed)} -> {len(repaired)} chars")
                        word_conf = phrase_learning.align(repaired, conf)
                        fixed = repaired
                    learned = store.observe(fixed, word_conf)
                    # What was really said, where a sure word was repaired.
                    for said_run, said_conf in heard:
                        learned += store.observe(said_run, said_conf) or []
                    if learned:
                        print(f"[App] Phrases learned: {len(learned)}")
            except Exception as exc:
                print(f"[App] Learned phrases failed (non-fatal): {exc}")
            fixed = apply_snippets(fixed, self._user_entries("snippets"))
        except Exception as exc:
            print(f"[App] User libraries failed (non-fatal): {exc}")
            return text
        if fixed != text:
            print(f"[App] User libraries: {len(text)} -> {len(fixed)} chars")
        return fixed

    def _managed_entries(self) -> list:
        """CRM-derived terms shaped as vocabulary entries for the phonetic
        corrector, tagged `managed` so it applies the strict tier.

        This is where managed terms earn their keep. Correction is the only
        place they can safely act: the corrector rewrites a span that already
        exists in the transcript, so the worst case is a wrong correction of
        something the user did say. Putting the same terms in a decoder prompt
        risks the strictly worse failure of inventing a sentence nobody said,
        which is why _get_prompt_hotwords keeps them out.

        No sounds_like: the phonetic net derives the near-misses itself, which
        is also why the CRM side never needs to supply mishearing pairs.
        Reads the in-memory list, so the dictation path never waits on a
        network call."""
        if not getattr(self.config, "managed_vocab", True):
            return []
        try:
            from text_expansion import managed_variants
            import vocab_profiles
            out, seen = [], set()
            # The account's company profile first (industry terms and
            # BrightLink's product names, reviewed by hand in vocab_profiles),
            # then the CRM's names.
            # Its own try: no account (or no auth yet) must cost the profile,
            # never the CRM names.
            try:
                _profile = vocab_profiles.terms_for(self._account_email())
            except Exception:
                _profile = []
            for raw in _profile + list(getattr(self, "_estate_terms", None) or []):
                if not isinstance(raw, str) or not raw.strip():
                    continue
                for term in managed_variants(raw):
                    low = term.lower()
                    if low in seen:
                        continue
                    seen.add(low)
                    out.append({"term": term, "sounds_like": [],
                                "managed": True})
            return out
        except Exception as exc:
            print(f"[App] Managed vocabulary unavailable (non-fatal): {exc}")
            return []

    def _own_hotwords(self) -> str:
        """The user's OWN vocabulary terms plus the legacy comma-separated
        field. Terms only, never their mishearings — feeding "pipe drive" to an
        engine biases it towards the very output the entry exists to correct."""
        custom = (getattr(self.config, "custom_vocabulary", "") or "").strip()
        try:
            from text_expansion import vocabulary_hotwords
            own = vocabulary_hotwords(self._user_entries("vocabulary"))
        except Exception:
            own = ""
        return ", ".join(p for p in (own, custom) if p)

    def _get_hotwords(self) -> str:
        """Terms for PARAKEET, which has no prompt of any kind. `hotwords_str`
        drives exactly one thing there: a case-insensitive whole-word casing fix
        applied to text the model already produced (`asr_engine._post_process`).
        A term in this list can therefore only ever correct the CASING of a word
        that was genuinely spoken; it can never put a new word into a
        transcript. That is precisely why the managed/CRM set is safe here and
        is NOT safe in `_get_prompt_hotwords` — see that docstring before moving
        anything between the two.

        Built from the same variant list the corrector uses, so the trading name
        ("Fosseway Freight") gets cased as well as the registered one. The two
        halves divide the work: this fixes a name the engine spelt correctly but
        lower-cased, the corrector fixes one it misheard."""
        managed = ", ".join(e["term"] for e in self._managed_entries())
        ctx = self._user_ctx()
        ctx_hw = ctx.hotwords() if ctx else ""
        return ", ".join(p for p in (self._own_hotwords(), ctx_hw, managed) if p)

    def _get_prompt_hotwords(self) -> str:
        """Terms for WHISPER's `hotwords=` parameter. EXCLUDES the managed/CRM
        set, deliberately.

        faster-whisper does not treat hotwords as a separate hint channel: it
        encodes them into the decoder prompt under `sot_prev`, the same token
        slot as previous-transcript context (`get_prompt` in its transcribe.py).
        Whisper therefore cannot distinguish "term to watch for" from "text that
        was just spoken", and on unclear or quiet audio it emits prompt content
        back as though it had been dictated. With ~150 arbitrary CRM business
        names in that prompt, the failure surfaces as a fluent transcript about
        a company the user has never mentioned.

        The user's own vocabulary stays: it is small, hand-reviewed and made of
        words they actually say, biasing genuinely helps whisper produce them,
        and the echo guard in `transcriber._run` covers the residual risk.
        Managed terms lose nothing by leaving — they still reach Parakeet's
        casing pass above, and the phonetic corrector in `_apply_user_libraries`
        is where they do their real work, correcting only spans that exist.

        Learned phrases join the user's own terms for the same reason: they are
        by construction things this person has said, repeatedly and clearly, so
        biasing towards them is biasing towards the truth. Capped (see
        phrase_learning.MAX_HOTWORDS) so the prompt stays small."""
        own = self._own_hotwords()
        store = self._phrases()
        if store is None:
            return own
        try:
            import phrase_learning
            learned = phrase_learning.hotwords(store.phrases())
        except Exception:
            return own
        ctx = self._user_ctx()
        ctx_hw = ctx.hotwords() if ctx else ""
        return ", ".join(p for p in (own, learned, ctx_hw) if p)

    def _load_estate_vocab(self) -> None:
        """Names the user actually dictates — their CRM contacts and companies
        from the shared FTC Supabase project — folded into the hotwords for
        both engines and the LLM fix. Best-effort: cached locally for offline,
        silently absent when signed out or the table isn't reachable."""
        import json as _json
        cache_path = os.path.join(data_paths.roaming_dir(), "estate-vocab.json")
        if not getattr(self, "_estate_vocab", ""):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    cached = _json.load(f)
                if isinstance(cached, list) and cached:
                    self._estate_terms = [str(t) for t in cached]
                    self._estate_vocab = ", ".join(self._estate_terms)
            except Exception:
                pass
        try:
            terms = self.db.fetch_contact_vocab()
        except Exception as e:
            print(f"[App] Estate vocab fetch failed (non-fatal): {e}")
            return
        if terms:
            self._estate_terms = list(terms)
            self._estate_vocab = ", ".join(terms)
            print(f"[App] Estate vocab: {len(terms)} CRM terms loaded")
            try:
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as f:
                    _json.dump(terms, f, ensure_ascii=False)
            except Exception:
                pass

    @staticmethod
    def _auto_enter_allowed() -> bool:
        """Auto-Enter is never pressed into a console window (Windows Terminal,
        cmd, PowerShell, PuTTY and the like): there Enter runs whatever was
        just dictated as a command, so the person presses it themselves."""
        from injector import foreground_is_console
        if foreground_is_console():
            print("[App] Auto-Enter withheld: the text went into a console "
                  "window.")
            return False
        return True

    @staticmethod
    def _is_email_window(hwnd: int, app: dict) -> bool:
        """True when hwnd belongs to an email client (see email_format)."""
        try:
            from app_icons import _window_title
            return is_email_app((app or {}).get("app_exe", ""),
                                _window_title(hwnd))
        except Exception:
            return False

    def _email_layout_on(self) -> bool:
        """Email layout applies to THIS dictation: setting on, started in an
        email client, and not Live Typing (its words are already typed)."""
        return bool(getattr(self.config, "email_format", True)
                    and not getattr(self.config, "live_inject", False)
                    and self._recording_email)

    def _signoff_layout_on(self) -> bool:
        """The any-app sign-off rule: same setting and same Live Typing
        exemption as the email layout, in every app."""
        return bool(getattr(self.config, "email_format", True)
                    and not getattr(self.config, "live_inject", False))

    def _load_sender_name(self) -> None:
        """Fetch the signed-in user's name from their FTC profile and hand it to
        the popup, so Email refinements sign off with the real name instead of a
        '[Sender's Name]' placeholder. Best-effort and non-blocking."""
        try:
            name = self.db.fetch_user_display_name()
        except Exception as e:
            print(f"[App] Sender-name fetch failed (non-fatal): {e}")
            return
        if name:
            self._sender_name = name
            self.popup.set_sender_name(name)
            print(f"[App] Email sign-off name set ({len(name)} chars)")

    def _on_state_change(self, state: AppState) -> None:
        if state == AppState.RECORDING:
            self._press_t0 = time.perf_counter()
            self._press_marks = {}
            self._mic_open_ts = 0.0   # the live mic check waits for start()
        self.app_window.update_status(
            state.value
        )  # "idle" / "recording" / "processing"
        if state == AppState.RECORDING:
            # Start cue FIRST, before any Win32 capture work — this runs on the
            # hotkey thread, microseconds after the key went down, where
            # _on_start_recording is a spawned thread that only gets there after
            # recorder.start() has waited for the next audio callback (measured
            # 30-95 ms). That wait is what made the press feel like it lagged.
            #
            # Only when the warm stream is ALREADY carrying audio: the pre-roll
            # ring then holds the moment of the press and everything for ~0.8 s
            # before it, so "go" is true at the instant it is played. If the
            # stream has to be opened or recovered, the cue stays where it was —
            # after start() proves audio is flowing — because cueing someone to
            # speak into a stream that is not up yet is how first words vanish.
            # The sound itself is untouched; only when it fires has changed.
            self._start_cue_played = False
            try:
                _rec = getattr(self, "recorder", None)
                if _rec is not None and _rec.warm_capture_live:
                    self.feedback.recording_started()
                    self._start_cue_played = True
                    self._press_mark("cue")
            except Exception as e:
                print(f"[App] Early start cue skipped (non-fatal): {e}")
            # Capture cursor and foreground window RIGHT NOW, synchronously on the
            # hotkey thread. _on_start_recording runs in a daemon thread and has
            # NOT fired yet — reading _rec_cursor_x/y or _recording_hwnd here
            # would return stale values from the previous recording session.
            try:
                hwnd = ctypes.windll.user32.GetForegroundWindow()
                self._recording_hwnd = hwnd
            except Exception:
                hwnd = self._recording_hwnd
            # Capture the focused control + caret NOW (synchronous hotkey thread,
            # race-free). Final injection uses the child so text lands in the box
            # the user clicked even after a mid-speech click elsewhere.
            try:
                self._recording_child, self._recording_caret = \
                    _capture_focus_target(hwnd)
            except Exception:
                self._recording_child, self._recording_caret = 0, (0, 0)
            try:
                from app_icons import capture_app_info
                self._recording_app = capture_app_info(hwnd)
            except Exception:
                self._recording_app = {"app_name": "", "app_exe": ""}
            # Read NOW, like the app identity: a browser's title follows the
            # active tab, and by release it may name a different page.
            self._recording_email = self._is_email_window(
                hwnd, self._recording_app)
            try:
                pt = ctypes.wintypes.POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                self._rec_cursor_x, self._rec_cursor_y = pt.x, pt.y
            except Exception:
                pass
            # The pill's monitor comes from the WINDOW being dictated into,
            # never the mouse (_popup_anchor). _rec_cursor_x/y above stays the
            # true mouse position — injection's same-cursor check and the
            # browser DOM-focus click depend on it.
            ax, ay = self._popup_anchor(hwnd)
            self._rec_anchor_x, self._rec_anchor_y = ax, ay
            _captions_on = self._captions_active()
            self.popup.set_captions_enabled(_captions_on)
            # Honest cue: this fires on the hotkey thread BEFORE recorder.start()
            # has proven the stream live. Say "Starting" until it has, then
            # _on_start_recording flips the pill to "Recording" right after the
            # go-beep. On a warm stream the flip lands within a frame; on a cold
            # or slow device the user is told the mic is not listening yet.
            _mic_live = self.recorder is not None and self.recorder.is_recording
            self.popup.show_status(
                "Recording" if _mic_live else "Starting…",
                hwnd=hwnd,
                recording=True,
                cursor_x=ax,
                cursor_y=ay,
            )
            self._press_mark("pill_queued")
            # Always feed mic levels to the popup waveform while recording — the
            # waveform now animates in caption mode too (captions render in a bar
            # beneath it, no longer replacing it).
            if not self._mic_loop_running.is_set():
                self._mic_loop_running.set()
                threading.Thread(target=self._mic_level_loop, daemon=True).start()
            if _captions_on:
                # Live captions render beneath the waveform. In Parakeet mode
                # captions are pushed by the StreamingSession worker; the whisper
                # fallback runs its own caption loop.
                if not self._use_parakeet() and not self._caption_loop_running.is_set():
                    self._caption_stop_event.clear()
                    self._caption_loop_running.set()
                    self._caption_thread = threading.Thread(
                        target=self._caption_loop, daemon=True, name="caption-loop")
                    self._caption_thread.start()
        elif state == AppState.PROCESSING:
            # Stop captions immediately so no caption tick holds the fast model
            # while the final injection pass needs it.
            self._caption_stop_event.set()
            self._caption_loop_running.clear()
            self.popup.show_status(
                "Transcribing…",
                hwnd=self._recording_hwnd,
                recording=False,
                cursor_x=getattr(self, "_rec_anchor_x", 0),
                cursor_y=getattr(self, "_rec_anchor_y", 0),
            )
        elif state == AppState.IDLE:
            self._mic_loop_running.clear()
            self._caption_stop_event.set()
            self._caption_loop_running.clear()
            if not (self.popup.is_user_facing
                    or getattr(self.popup, "holding_mic_failed", False)):
                self.popup.hide()

    def _mic_level_loop(self) -> None:
        """Sample the recorder's audio buffer for RMS level and push to popup."""
        # recorder.start() runs in a separate thread; wait for it to actually begin
        # before entering the poll loop (up to 1 s) — otherwise is_recording is
        # still False on the first check and the loop exits immediately.
        for _ in range(25):
            if self.recorder.is_recording:
                break
            time.sleep(0.04)

        health = _MicHealthWatch(
            self.recorder, self.popup, self._log_error_event,
            lambda: getattr(self, "_mic_open_ts", 0.0))
        while self.recorder.is_recording and self._mic_loop_running.is_set():
            try:
                health.tick()
            except Exception as e:
                print(f"[App] Mic health check failed (non-fatal): {e}")
            try:
                rms, peak = self.recorder.get_live_levels()
                # High gain — typical Windows mic RMS is 0.001-0.02 at default
                # gain settings; multiply aggressively so bars are always visible.
                # No floor: even very quiet audio moves the bars.
                raw = max(rms * 80.0, peak * 25.0)
                level = min(1.0, raw)
                # Fast attack (75 % new) so bars snap up immediately on speech
                self._mic_level_smooth = (self._mic_level_smooth * 0.25) + (
                    level * 0.75
                )
                self.popup.update_mic_level(self._mic_level_smooth)
                # Silent-mic recovery: one flag check per tick; only ever acts
                # when the recording has run voice-free past the trigger window.
                self.recorder.maybe_probe_alternatives()
            except Exception:
                pass
            time.sleep(0.04)
        self._mic_loop_running.clear()
        self._mic_level_smooth = 0.0
        self.popup.update_mic_level(0.0)

    def _captions_active(self) -> bool:
        """True only when live captions are enabled AND a caption-capable engine
        is loaded. If no model is ready yet we fall back to the waveform for
        that recording so the user always gets visual feedback (never a blank bar)."""
        return bool(getattr(self.config, "live_captions", False)) \
            and (self._use_parakeet() or self.fast_transcriber.is_loaded)

    def _caption_loop(self) -> None:
        """Show live captions of what the user is saying while recording.

        Mirrors _mic_level_loop: a daemon gated by _caption_loop_running. Each
        tick re-transcribes the recent tail of the audio buffer with the already
        -loaded fast model (blocking=False, so it never queues ahead of the final
        injection pass) and pushes the text to the popup. It NEVER injects, NEVER
        calls _update_context, and NEVER touches stream state — the post-stop
        injection pipeline is completely unaffected.
        """
        TICK_INTERVAL = 0.7
        TAIL_SECONDS = 8.0
        MIN_AUDIO_SECS = 0.4

        # Wait for recording to actually begin (recorder.start runs in its own thread)
        for _ in range(25):
            if self.recorder.is_recording:
                break
            time.sleep(0.04)

        produced_any = False
        while (
            self.recorder.is_recording
            and self._caption_loop_running.is_set()
            and not self._caption_stop_event.is_set()
        ):
            tick_start = time.time()
            try:
                audio = self.recorder.get_current_audio(max_seconds=TAIL_SECONDS)
                rate = self.recorder.active_sample_rate
                if audio is not None and len(audio) >= rate * MIN_AUDIO_SECS:
                    text = self.fast_transcriber.transcribe(
                        audio, rate,
                        context_words=self._get_context_words(),
                        hotwords_str=self._get_prompt_hotwords(),
                        blocking=False,  # never queue — skip the tick if model busy
                    ).strip()
                    if text:
                        produced_any = True
                        self.popup.update_caption(text)
            except Exception as e:
                print(f"[Caption] Tick error: {e}")

            elapsed = time.time() - tick_start
            remaining = TICK_INTERVAL - elapsed
            if remaining > 0:
                # Wait on the STOP event (clear while running) — waiting on the
                # running event returned immediately and busy-spun the loop,
                # pegging cores and starving the final pass of the model lock.
                self._caption_stop_event.wait(remaining)

        self._caption_loop_running.clear()
        if not produced_any:
            print("[Caption] loop ended with no caption text produced")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _get_window_class(hwnd: int) -> str:
        """Return the Win32 class name of the given window (empty string on failure)."""
        if not hwnd:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(128)
            ctypes.windll.user32.GetClassNameW(hwnd, buf, 128)
            return buf.value
        except Exception:
            return ""

    def _click_to_restore_focus(self, x: int, y: int, hwnd: int = 0) -> None:
        """
        Simulate a left-click at (x, y) to restore DOM focus inside browser
        contenteditable / ProseMirror elements (ChatGPT, Gmail, etc.).

        Only fires if (x, y) is actually within the target window rect — this
        prevents accidentally clicking links, buttons, or empty page areas when
        the cursor was outside the input box when recording started.
        """
        if not x and not y:
            return
        try:
            u32 = ctypes.windll.user32

            # Safety check: only click if the point is inside the target window.
            # If the recording-start cursor was outside Chrome (e.g. on another
            # monitor or on the taskbar), skip the click entirely.
            if hwnd:
                rect = ctypes.wintypes.RECT()
                if u32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    if not (
                        rect.left <= x <= rect.right and rect.top <= y <= rect.bottom
                    ):
                        print(
                            f"[App] Click pos ({x},{y}) outside window rect, skipping"
                        )
                        return

            MOUSEEVENTF_LEFTDOWN = 0x0002
            MOUSEEVENTF_LEFTUP = 0x0004
            self.app_window.close_update_card_at(x, y)
            # Save current cursor so we can restore it — prevents visible cursor
            # jump from wherever the user moved their mouse during transcription.
            saved_pt = ctypes.wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(saved_pt))
            u32.SetCursorPos(x, y)
            time.sleep(0.03)
            u32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            time.sleep(0.02)
            u32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            time.sleep(0.15)  # let Chrome process click and fire JS focus events
            u32.SetCursorPos(saved_pt.x, saved_pt.y)
            print(f"[App] Browser DOM focus click at ({x}, {y})")
        except Exception as e:
            print(f"[App] Click to restore focus failed: {e}")

    def _focus_window(self, hwnd: int, short: bool = False,
                      child: int = 0) -> bool:
        """Bring hwnd to the foreground so injected keystrokes land there.
        Retries once if focus doesn't land on the first attempt. When `child`
        is a valid control HWND, restore focus to it too (cross-thread) so the
        caret returns to the exact box the user was in.
        Returns True if the window is confirmed foreground after the call."""
        if not hwnd:
            return False

        u32 = ctypes.windll.user32

        # Already foreground — nothing to do (saves the full dance + sleeps).
        try:
            if u32.GetForegroundWindow() == hwnd:
                return True
        except Exception:
            pass

        # Detect fullscreen-exclusive windows (games, presentations) —
        # they already own the display; attempting SetForegroundWindow can
        # cause a jarring mode-switch. If the window is TOPMOST and has no
        # title bar (WS_CAPTION absent), treat it as fullscreen-exclusive and
        # skip the focus dance entirely.
        try:
            WS_CAPTION = 0x00C00000
            WS_EX_TOPMOST = 0x00000008
            style = u32.GetWindowLongW(hwnd, -16)    # GWL_STYLE
            ex_style = u32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
            if (ex_style & WS_EX_TOPMOST) and not (style & WS_CAPTION):
                print(f"[App] Window {hwnd:#x} appears fullscreen-exclusive, skipping SetForegroundWindow")
                return True
        except Exception:
            pass

        for attempt in range(2):
            try:
                kernel32 = ctypes.windll.kernel32

                # Only restore if minimised — avoids un-maximise flicker.
                WS_MINIMIZE = 0x20000000
                style = u32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
                if style & WS_MINIMIZE:
                    u32.ShowWindow(hwnd, 9)  # SW_RESTORE

                # AllowSetForegroundWindow(-1) unlocks the focus lock globally
                u32.AllowSetForegroundWindow(-1)

                # AttachThreadInput bypasses Windows focus-steal restrictions.
                fg_hwnd = u32.GetForegroundWindow()
                fg_tid = u32.GetWindowThreadProcessId(fg_hwnd, None)
                our_tid = kernel32.GetCurrentThreadId()

                attached = bool(fg_tid and fg_tid != our_tid)
                if attached:
                    u32.AttachThreadInput(our_tid, fg_tid, True)

                u32.SetForegroundWindow(hwnd)
                u32.BringWindowToTop(hwnd)
                u32.SetFocus(hwnd)

                if attached:
                    u32.AttachThreadInput(our_tid, fg_tid, False)

                # Poll instead of a single fixed sleep: SetForegroundWindow is
                # asynchronous, and on a loaded machine the switch can take longer
                # than a flat 120ms — polling lands as soon as it's actually done.
                actual = 0
                deadline = time.monotonic() + (0.10 if short else 0.30)
                while time.monotonic() < deadline:
                    actual = u32.GetForegroundWindow()
                    if actual == hwnd:
                        break
                    time.sleep(0.02)

                if actual == hwnd:
                    # Foreground is ours — now put the caret back in the exact
                    # control the user was typing in. SetFocus is cross-thread,
                    # so attach to the TARGET window's own thread (not the old
                    # foreground's) for the call to take effect.
                    if child:
                        try:
                            tgt_tid = u32.GetWindowThreadProcessId(hwnd, None)
                            att2 = bool(tgt_tid and tgt_tid != our_tid
                                        and u32.IsWindow(child))
                            if att2:
                                u32.AttachThreadInput(our_tid, tgt_tid, True)
                            if u32.IsWindow(child):
                                u32.SetFocus(child)
                            if att2:
                                u32.AttachThreadInput(our_tid, tgt_tid, False)
                        except Exception:
                            pass
                    return True
                print(
                    f"[App] Focus attempt {attempt + 1}: expected {hwnd:#x}, got {actual:#x}"
                )
            except Exception as e:
                print(f"[App] Focus error (attempt {attempt + 1}): {e}")

        # Retries exhausted. If the target hwnd is still a valid window, the
        # foreground app may be a fullscreen/exclusive window that owns the
        # display (and already has focus). Proceed so injection still fires.
        actual = u32.GetForegroundWindow()
        if actual and u32.IsWindow(hwnd):
            print(
                f"[App] Using current foreground {actual:#x} - target {hwnd:#x} may be fullscreen/exclusive"
            )
            return True

        print(f"[App] Focus failed after retries, injecting anyway")
        return False

    def _get_caret_screen_pos(self, hwnd: int) -> tuple[int, int]:
        """Return caret location in screen coordinates for the target UI thread."""
        try:

            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            class _GUITHREADINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_uint),
                    ("flags", ctypes.c_uint),
                    ("hwndActive", ctypes.c_void_p),
                    ("hwndFocus", ctypes.c_void_p),
                    ("hwndCapture", ctypes.c_void_p),
                    ("hwndMenuOwner", ctypes.c_void_p),
                    ("hwndMoveSize", ctypes.c_void_p),
                    ("hwndCaret", ctypes.c_void_p),
                    ("rcCaret", _RECT),
                ]

            u32 = ctypes.windll.user32
            target = hwnd or u32.GetForegroundWindow()
            if not target:
                return self._get_cursor_pos_fallback()

            tid = u32.GetWindowThreadProcessId(target, None)
            if not tid:
                return self._get_cursor_pos_fallback()

            info = _GUITHREADINFO()
            info.cbSize = ctypes.sizeof(_GUITHREADINFO)
            if not u32.GetGUIThreadInfo(tid, ctypes.byref(info)):
                return self._get_cursor_pos_fallback()

            caret_hwnd = int(info.hwndCaret or info.hwndFocus or target)
            pt = ctypes.wintypes.POINT(info.rcCaret.right, info.rcCaret.bottom)
            if caret_hwnd:
                u32.ClientToScreen(caret_hwnd, ctypes.byref(pt))

            if pt.x or pt.y:
                return int(pt.x), int(pt.y)
        except Exception:
            pass
        return self._get_cursor_pos_fallback()

    @staticmethod
    def _get_cursor_pos_fallback() -> tuple[int, int]:
        try:
            pt = ctypes.wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            return int(pt.x), int(pt.y)
        except Exception:
            return 0, 0

    def _restore_target_focus(self, hwnd: int, child: int = 0) -> None:
        """Popup Insert/Replace paths: wait for the popup to withdraw, focus the
        target, and (for browsers) click to re-establish DOM focus — the popup's
        refinement panel takes real focus, which clears contenteditable focus.

        `child` is the editor control the dictation went into. Activating the
        top-level window alone leaves focus on the frame in apps like Outlook
        (compose editor is a child), so the paste lands nowhere. The recorded
        child is only restored when focus is on the frame itself; if the user
        has since clicked into another control, that choice wins."""
        time.sleep(0.25)  # let popup withdraw and OS settle focus
        self._focus_window(hwnd)
        if child:
            try:
                from injector import _get_focused_child
                u32 = ctypes.windll.user32
                if u32.IsWindow(child) and _get_focused_child(hwnd) in (0, hwnd):
                    tgt_tid = u32.GetWindowThreadProcessId(hwnd, None)
                    our_tid = ctypes.windll.kernel32.GetCurrentThreadId()
                    att = bool(tgt_tid and tgt_tid != our_tid
                               and u32.AttachThreadInput(our_tid, tgt_tid, True))
                    try:
                        u32.SetFocus(child)
                    finally:
                        if att:
                            u32.AttachThreadInput(our_tid, tgt_tid, False)
            except Exception as e:
                print(f"[App] Child focus restore error: {e}")
        try:
            cls = self._get_window_class(hwnd)
            if cls and (
                cls in ("Chrome_WidgetWin_1", "MozillaWindowClass",
                        "MozillaDialogClass", "Chrome_RenderWidgetHostHWND")
                or cls.startswith(("Chrome_WidgetWin_", "Mozilla", "CEF-"))
            ):
                self._click_to_restore_focus(
                    getattr(self, "_rec_cursor_x", 0),
                    getattr(self, "_rec_cursor_y", 0),
                    hwnd,
                )
        except Exception as e:
            print(f"[App] Focus-restore click error: {e}")

    def _insert_text(self, text: str, hwnd: int, child: int = 0) -> None:
        """Manual insert — called when user clicks Insert in the popup."""
        self._restore_target_focus(hwnd, child)
        self.injector.inject(text, single_line=True)
        print(f"[App] Manual insert: {len(text)} chars")

    def _insert_refined(self, text: str, hwnd: int, child: int = 0) -> None:
        """Insert the AI result without undoing anything (popup's 'Insert
        result'). Same injection as _insert_text, but this one is an APPLIED
        refinement so it counts towards the time-saved breakdown."""
        self._insert_text(text, hwnd, child)
        self._record_refine_applied()

    def _record_refine_applied(self) -> None:
        """Bank one applied refinement. Reads the popup's own measurements, so
        the saving is computed from what the refine actually cost. Silent no-op
        when no refinement ran this popup session (a plain re-insert of the
        dictated text is not a refine)."""
        stats = getattr(self, "stats", None)
        popup = getattr(self, "popup", None)
        if stats is None or popup is None:
            return
        try:
            m = popup.refine_stats()
            if not m:
                return
            stats.record_refine(
                m.get("elapsed_seconds", 0.0),
                prompt_words=m.get("prompt_words", 0),
                prompt_spoken=m.get("prompt_spoken", False),
            )
            print(f"[App] Refine applied, {m.get('elapsed_seconds', 0):.1f}s in-app, "
                  f"{m.get('prompt_words', 0)} prompt words")
        except Exception as e:
            print(f"[App] Refine stat failed (non-fatal): {e}")

    def _learn_accepted_names(self, original: str, accepted: str, conf=None,
                              owner=None) -> None:
        """A name the accepted text put right is only got wrong once
        (name_learning.py): it goes into the person's Custom Vocabulary
        through the same module History's Fix words teaches with, and a toast
        says so with an Undo. Never raises: the replacement already happened,
        and a failure here costs the lesson only.

        `owner` is the account that dictated it. An offer accepted after the
        account changed teaches nothing: one person's names never land in
        another's vocabulary (review 4, 2 Jan 2027)."""
        if not getattr(self.config, "learn_accepted_names", True):
            return
        try:
            import name_learning
            import word_fixes
            email = self._account_email()
            if owner is not None and owner != email:
                print("[App] Accepted fix was dictated under another account: "
                      "no name learned")
                return
            own = [e.get("term") for e in self._user_entries("vocabulary")
                   if isinstance(e, dict)]
            lessons = name_learning.accepted_name_lessons(
                original, accepted, conf, own)
            if not lessons:
                return
            undo = word_fixes.apply_learned(self.config, lessons, email)
            if not undo:
                return          # every name was already known
            print(f"[App] Learned {len(undo)} name(s) from an accepted fix")
            win = getattr(self, "app_window", None)
            if win is None:
                return

            def _refresh():
                try:
                    win._sync_library("vocabulary")
                    win.refresh_libraries()
                except Exception as exc:
                    print(f"[App] Vocabulary refresh after learning failed: {exc}")

            def _undo():
                try:
                    word_fixes.undo_learned(self.config, undo, email)
                except Exception as exc:
                    print(f"[App] Undoing a learned name failed: {exc}")
                _refresh()

            _refresh()
            win.show_action_toast(word_fixes.summary(lessons), "Undo", _undo)
        except Exception as e:
            print(f"[App] Learning a name from an accepted fix failed (non-fatal): {e}")

    def _replace_text(self, new_text: str, hwnd: int, original_text: str = "",
                      undo_count: int = 1, del_chars: int = 0, child: int = 0,
                      heard_conf=None, heard_owner=None) -> None:
        import keyboard as kb

        self._restore_target_focus(hwnd, child)
        if del_chars > 0:
            # Live-injected dictation: our text landed as many keystroke bursts, so
            # a single Ctrl+Z won't cleanly remove it. Delete exactly the characters
            # we put in (they end at the caret), then inject the replacement.
            # delete_stream = same-transport deletion (see injector docstring).
            self.injector.delete_stream(del_chars)
            time.sleep(0.10)  # let the deletions process before the paste lands
        else:
            # undo_count=0 means the original injection failed — there is nothing of
            # ours to undo, and Ctrl+Z would destroy the user's own last edit.
            for _ in range(max(0, undo_count)):
                kb.send("ctrl+z")
                time.sleep(0.05)
        self.injector.inject(new_text, single_line=True)
        print(f"[App] Replaced with refined text: {len(new_text)} chars")
        self._record_refine_applied()
        if original_text:
            _app = getattr(self, "_recording_app", None) or {}
            self.db.log_refinement(
                original_text,
                new_text,
                "replace",
                app_name=_app.get("app_name", ""),
                app_exe=_app.get("app_exe", ""),
            )
            self._learn_accepted_names(original_text, new_text, heard_conf,
                                       owner=heard_owner)

    def _popup_hwnds(self) -> tuple:
        """Every window handle the popup owns (tkinter's child AND the real
        top-level wrapper), so a foreground check can't miss it."""
        try:
            owned = getattr(self.popup, "owned_hwnds", None)
            if owned is not None:
                return owned()
            return (int(self.popup._popup_hwnd or 0),
                    int(self.popup._top_hwnd() or 0))
        except Exception:
            return (int(getattr(self.popup, "_popup_hwnd", 0) or 0),)

    def _popup_anchor(self, hwnd: int) -> tuple:
        """Where the popup opens: a point on the monitor the user is actually
        working on, derived from the window receiving the text.

        Priority order, and every step is there because a simpler policy
        shipped and failed on a multi-monitor desk:

        1. The MOUSE, when it sits INSIDE the target window's rect. The user
           just clicked or selected there, and for a window STRADDLING two
           monitors it is the only signal that says which side they are on.
           (Screens sharing an edge make this real: a wide restored window
           hanging across the boundary puts every window-derived point on
           whichever half the user is NOT looking at — the v1.6.63 window-
           centre anchor still opened refine on the wrong screen this way.)
        2. The target window's own monitor via MonitorFromWindow (largest
           intersection — the canonical "which screen is this window on"),
           returned as that monitor's work-area centre. This is the parked-
           mouse case: dictation and refine are keyboard flows, so the mouse
           is routinely on ANOTHER screen and must be ignored here (the
           pre-v1.6.63 raw-mouse anchor failed exactly there).
        3. The mouse wherever it is (no usable window at all).

        NEVER the caret: Chromium/Electron apps expose none via
        GetGUIThreadInfo, so the v1.6.53 caret anchor silently fell back
        towards (0,0) and opened on the primary display."""
        u32 = ctypes.windll.user32
        cursor = None
        try:
            pt = ctypes.wintypes.POINT()
            if u32.GetCursorPos(ctypes.byref(pt)):
                cursor = (int(pt.x), int(pt.y))
        except Exception:
            cursor = None
        rect = None
        try:
            if hwnd and not u32.IsIconic(hwnd):
                r = ctypes.wintypes.RECT()
                if u32.GetWindowRect(hwnd, ctypes.byref(r)) \
                        and r.right > r.left and r.bottom > r.top:
                    rect = (int(r.left), int(r.top),
                            int(r.right), int(r.bottom))
        except Exception:
            rect = None
        anchor, why = cursor or (0, 0), "cursor"
        if rect is not None:
            if cursor and rect[0] <= cursor[0] < rect[2] \
                    and rect[1] <= cursor[1] < rect[3]:
                anchor, why = cursor, "cursor-in-window"
            else:
                anchor, why = self._window_monitor_centre(hwnd, rect)
        try:
            from popup import pos_log
            pos_log(f"anchor hwnd={hwnd:#x} rect={rect} cursor={cursor} "
                    f"-> {anchor} via={why}")
        except Exception:
            pass
        return anchor

    @staticmethod
    def _window_monitor_centre(hwnd: int, rect: tuple) -> tuple:
        """Work-area centre of the monitor MonitorFromWindow assigns to hwnd
        (largest intersection). Falls back to the window's own centre, which
        resolves to the same monitor whenever the window doesn't straddle."""
        try:
            # PRIVATE typed instance (popup._monitor_user32) — the shared
            # ctypes.windll.user32 GetMonitorInfoW could be re-typed by any
            # module, which is exactly how every placement collapsed to the
            # primary display for four releases (v1.6.51→v1.6.64).
            u32 = _monitor_user32()
            MONITOR_DEFAULTTONEAREST = 2
            hmon = u32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
            if hmon:
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    wa = mi.rcWork
                    return (((wa.left + wa.right) // 2,
                             (wa.top + wa.bottom) // 2), "window-monitor")
        except Exception:
            pass
        return (((rect[0] + rect[2]) // 2,
                 (rect[1] + rect[3]) // 2), "window-centre")

    def _on_refine_selection(self) -> None:
        """Fires when the refine-selection hotkey is pressed.

        Copies the user's current selection into our own buffer, then opens the
        refine panel on it. The capture has to survive the two things that used
        to break it on browser / Electron targets (where the old WM_COPY-first
        path silently returned nothing, so the panel then asked the AI to refine
        an empty string):

          1. The hotkey chord (e.g. Alt+R) leaves Alt PHYSICALLY DOWN when this
             fires, so a raw Ctrl+C SendInput is read by the OS as Ctrl+Alt+C and
             copies nothing. We force every modifier up first (_release_modifiers).
          2. WM_COPY is a no-op for Chromium / Gecko render widgets, so we ALSO
             send a clean Ctrl+C and wait on the clipboard SEQUENCE NUMBER (not a
             fixed sleep) to know the copy actually landed.

        The user's own clipboard is saved and restored so refining never eats it.
        """
        try:
            if self.hotkey_manager.state != AppState.IDLE:
                # Dictating (or still transcribing) — say so instead of doing
                # nothing at all, which reads as a dead hotkey.
                print("[App] Refine selection ignored, "
                      f"state is {self.hotkey_manager.state.value}.")
                try:
                    self.popup.flash_status("Finish dictating first")
                except Exception:
                    pass
                return
            self._last_dictation_ts = time.time()

            hwnd = ctypes.windll.user32.GetForegroundWindow()
            # Compare against the REAL top-level popup window: _popup_hwnd is
            # tkinter's child handle, which GetForegroundWindow never returns,
            # so this guard used to let the panel refine its own contents.
            if hwnd and hwnd in self._popup_hwnds():
                return

            cx, cy = self._popup_anchor(hwnd)

            self._focus_window(hwnd)
            time.sleep(0.05)

            from injector import (
                _Input, _KbdInput, _INPUT_KEYBOARD, _KEYEVENTF_KEYUP,
                _get_focused_child, _release_modifiers, Injector,
                _clipboard_snapshot, _clipboard_write_snapshot,
            )
            # Private WinDLL instance: typing a function on the CACHED
            # ctypes.windll.user32 rewrites it for every module (the
            # wrong-screen root cause) — user32 is already loaded, so this
            # is just a refcount bump.
            u32 = ctypes.WinDLL("user32")
            u32.GetClipboardSequenceNumber.restype = ctypes.wintypes.DWORD

            # Preserve whatever the user had copied, every format (an image or
            # copied files as well as text). Refining a selection must never
            # silently eat their clipboard.
            original_clip = _clipboard_snapshot()
            seq0 = u32.GetClipboardSequenceNumber()

            # The chord modifier (Alt / Ctrl / Shift / Win) may still be held; a
            # Ctrl+C sent while Alt is down is Ctrl+Alt+C and copies nothing.
            _release_modifiers()

            # Native controls answer WM_COPY; browsers ignore it. Send both.
            WM_COPY = 0x0301
            child = _get_focused_child(hwnd)
            if child:
                u32.SendMessageW(child, WM_COPY, 0, 0)

            VK_CTRL, VK_C = 0x11, 0x43
            ctrl_dn = _Input(type=_INPUT_KEYBOARD, ki=_KbdInput(wVk=VK_CTRL))
            c_dn    = _Input(type=_INPUT_KEYBOARD, ki=_KbdInput(wVk=VK_C))
            c_up    = _Input(type=_INPUT_KEYBOARD, ki=_KbdInput(wVk=VK_C, dwFlags=_KEYEVENTF_KEYUP))
            ctrl_up = _Input(type=_INPUT_KEYBOARD, ki=_KbdInput(wVk=VK_CTRL, dwFlags=_KEYEVENTF_KEYUP))
            u32.SendInput(4, (_Input * 4)(ctrl_dn, c_dn, c_up, ctrl_up), ctypes.sizeof(_Input))

            # Poll the clipboard sequence number: the copy has landed only once
            # the clipboard actually changes. Up to ~750ms, then give up.
            text = ""
            for _ in range(30):
                time.sleep(0.025)
                if u32.GetClipboardSequenceNumber() != seq0:
                    candidate = self._read_clipboard().strip()
                    if candidate:
                        text = candidate
                        break

            # Put the user's clipboard back (bump=False so the restore is not
            # mistaken for a fresh paste by the delayed-restore guard).
            try:
                if original_clip:
                    if (not _clipboard_write_snapshot(original_clip)
                            and original_clip.text):
                        Injector._clipboard_set(original_clip.text, bump=False)
                else:
                    Injector._clipboard_clear()
            except Exception:
                pass

            if not text:
                # Nothing selected, or the app blocked the copy. Tell the user
                # instead of opening the panel on an empty string (which used to
                # make the AI reply "please provide the text to refine").
                print("[App] Refine selection: no text captured (nothing selected or copy blocked).")
                try:
                    self.popup.flash_status(
                        "No text selected. Highlight text first",
                        hwnd=hwnd, cursor_x=cx, cursor_y=cy,
                    )
                except Exception:
                    pass
                return

            print(f"[App] Refine selection: captured {len(text)} chars.")

            def _do_replace(new_text: str, _hwnd: int = hwnd) -> None:
                time.sleep(0.25)
                self._focus_window(_hwnd)
                time.sleep(0.1)
                self.injector.inject(new_text, single_line=True)
                self._record_refine_applied()

            self.popup.show_cursor_icon(
                text,
                on_insert=lambda t=text, h=hwnd: self._insert_text(t, h),
                on_replace=_do_replace,
                inserted=True,
                hwnd=hwnd,
                cursor_x=cx,
                cursor_y=cy,
                direct_panel=True,
            )
            self._show_update_card((cx, cy))

        except Exception as e:
            print(f"[App] Refine selection error: {e}")

    def _read_clipboard(self) -> str:
        """Read text from clipboard using properly typed ctypes (64-bit safe)."""
        from injector import _u32, _k32
        CF_UNICODETEXT = 13
        if not _u32.OpenClipboard(None):
            return ""
        try:
            h = _u32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return ""
            ptr = _k32.GlobalLock(h)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                _k32.GlobalUnlock(h)
        except Exception:
            return ""
        finally:
            _u32.CloseClipboard()

    def _open_config(self) -> None:
        config_path = self.config._config_path
        if os.path.exists(config_path):
            os.startfile(config_path)
            print(f"[App] Opened config: {config_path}")

    def _on_sign_in(self, auth) -> None:
        """Called (on a daemon thread) after the user signs in via the overlay."""
        if auth._client:
            self.db.set_client(auth._client)
        self.db.set_user(auth.user_id)
        self.stats.set_user(auth.user_id)
        if self.tray:
            self.tray.set_user_email(auth.user_email or "")
        print(f"[App] Signed in as {runtime_log.mask_email(auth.user_email)}")
        self._adopt_user_libraries(auth.user_email or "")
        if self.db.is_enabled:
            # Sign-out forgets the last account's CRM names and sign-off
            # name, so load this account's (as _on_authenticated does).
            threading.Thread(
                target=self._load_estate_vocab, daemon=True, name="estate-vocab"
            ).start()
            threading.Thread(
                target=self._load_sender_name, daemon=True, name="sender-name"
            ).start()
        self.cloud_sync.start()

    def _sign_out(self) -> None:
        self.spoken_feedback.cancel()
        print("[App] Signing out...")
        self._auth.sign_out()
        self._auth.sign_in_offline()   # back to offline state immediately
        # The reverse of sign-in: the logger must not keep sending through
        # the signed-out person's client.
        self.db.set_client(None)
        self.db.set_user(None)
        self.stats.set_user(None)
        self._forget_account_names()
        self.cloud_sync.stop()
        self.cloud_sync.refresh_status()
        if self.tray:
            self.tray.set_user_email("")
        if self.app_window._root:
            self.app_window._root.after(0, self.app_window._apply_auth_ui)
        print("[App] Signed out, running in offline mode.")

    def _forget_account_names(self) -> None:
        """Drop the signed-out account's CRM names and sign-off name, in
        memory and in the offline cache, so the next account on this PC never
        gets them as hotwords or as its email sign-off."""
        self._estate_terms = []
        self._estate_vocab = ""
        self._sender_name = ""
        popup = getattr(self, "popup", None)
        if popup is not None:
            popup.set_sender_name("")
        cache_path = os.path.join(data_paths.roaming_dir(), "estate-vocab.json")
        try:
            os.remove(cache_path)
        except FileNotFoundError:
            return
        except OSError as e:
            print(f"[App] Could not delete the CRM names cache: {e}")

    def _remote_sign_out(self) -> None:
        """End a rejected session and show the existing sign-in page."""
        if not self._auth.is_authenticated or self._auth.user_id == "local":
            return
        self._sign_out()
        root = getattr(self.app_window, "_root", None)
        if root:
            root.after(0, self.app_window.show_session_ended)

    def _shutdown(self) -> None:
        print("[App] Shutting down...")
        if crash_watch.get():
            crash_watch.get().mark_exit("quit")
        self.feedback_hotkey_manager.unregister()
        self.spoken_feedback.cancel()
        self.hotkey_manager.unregister()
        self.refine_hotkey_manager.unregister()
        if self.recorder is not None and self.recorder.is_recording:
            self.recorder.stop()

    def _shutdown_from_window(self) -> None:
        """Called from the window's Quit button. Same teardown as tray Quit,
        including stopping the tray icon, which this path used to leave in
        the notification area. The caller (AppWindow._do_quit) destroys the
        Tk root itself."""
        self._shutdown()
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.stop()
            except Exception as e:
                print(f"[App] Tray stop failed (non-fatal): {e}")

    def _shutdown_and_destroy(self) -> None:
        """Called from tray Quit — shuts down and ends the tkinter mainloop."""
        self._shutdown()
        if self.app_window._root:
            self.app_window._root.after(0, self.app_window._root.destroy)


# ------------------------------------------------------------------
# Entry point
# ------------------------------------------------------------------


_SINGLETON_MUTEX = None  # kept alive at module level so the handle isn't GC'd
_LOCAL_PORT = 47832
_INSTALL_COPY_LOCK = threading.Lock()  # serialises _ensure_installed_copy across startup threads


# The local server answers only requests addressed to it by these names (a
# DNS-rebinding page arrives with its own host name) and only web pages from
# these origins (the CRM). A request with no Origin is a local tool (the
# second-instance launcher, the CI self-test) unless the browser says it came
# from a web page: an <img> or link on any site sends no Origin on a GET but
# does send Sec-Fetch-Site.
_LOCAL_HOSTS = (f"127.0.0.1:{_LOCAL_PORT}", f"localhost:{_LOCAL_PORT}")
_LOCAL_ALLOWED_ORIGINS = ("https://app.brightlink.io",)


def _local_request_origin(headers) -> "str | None":
    """Who may make this request to the local server: None = refuse it,
    "" = allowed with no CORS header (a local tool), else the allowed origin
    to reflect in Access-Control-Allow-Origin."""
    host = (headers.get("Host") or "").strip().lower()
    if host not in _LOCAL_HOSTS:
        return None
    origin = (headers.get("Origin") or "").strip()
    if origin:
        return origin if origin in _LOCAL_ALLOWED_ORIGINS else None
    site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site and site != "none":
        return None
    return ""


def _exe_basename(path) -> str:
    """The file name of an app's exe, for telemetry: the folder (which can hold
    a user name or a project) never leaves the machine."""
    import ntpath
    return ntpath.basename(str(path or "").replace("/", "\\"))


def _start_local_server(app_window, version: str, is_idle=None) -> None:
    """
    Tiny localhost-only HTTP server so the BrightLink CRM can detect whether
    the app is running and surface its window without needing a custom
    URL protocol registration.  Binds to 127.0.0.1 only, not reachable
    from the network, and answers only the CRM's origin or local tools
    (_local_request_origin).

    Endpoints:
      GET /ping    → {"ok": true, "version": "x.y.z"}
      GET /show    → brings the window to the front, returns {"ok": true}
      GET /update  → if GitHub has a newer release, starts (or joins) the one
                     update run, which installs once nothing is being
                     recorded or transcribed (*is_idle*); returns
                     {"action":"updating"} or {"action":"up_to_date"}
    """
    import http.server
    import json
    import socket
    import socketserver

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # silence access log spam

        def _allowed(self):
            """The origin to reflect ("" for none), or None after sending 403."""
            origin = _local_request_origin(self.headers)
            if origin is None:
                print(f"[App] Local server refused {self.command} {self.path.split('?')[0]} "
                      f"(Host {self.headers.get('Host')!r}, Origin {self.headers.get('Origin')!r}, "
                      f"Sec-Fetch-Site {self.headers.get('Sec-Fetch-Site')!r})")
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
            return origin

        def _cors(self, origin):
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Vary", "Origin")

        def do_OPTIONS(self):
            origin = self._allowed()
            if origin is None:
                return
            self.send_response(204)
            self._cors(origin)
            self.end_headers()

        def do_GET(self):
            origin = self._allowed()
            if origin is None:
                return
            if self.path.startswith("/show"):
                app_window.show()
                self.send_response(200)
                self._cors(origin)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
            elif self.path.startswith("/ping"):
                self.send_response(200)
                self._cors(origin)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps({"ok": True, "version": version}).encode()
                )
            elif self.path.startswith("/update"):
                from updater import cached_release, is_newer, current_exe_path, run_auto_update
                info = cached_release()
                if info and is_newer(info["version"], version):
                    # Respond immediately so the CRM never times out
                    self.send_response(200)
                    self._cors(origin)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok":true,"action":"updating"}')
                    exe_path = current_exe_path()
                    if exe_path:
                        # The one update run (joined if one is already going).
                        # It installs only once nothing is being recorded or
                        # transcribed: a web request must never cut a
                        # dictation off. A private download to %TEMP% here was
                        # a second writer racing the automatic updater.
                        def _update_now(v=info["version"], url=info["download_url"], dst=exe_path):
                            try:
                                run_auto_update(v, url, dst,
                                                is_idle=is_idle or (lambda: False),
                                                poll_interval=1.0, idle_samples=1)
                            except Exception as exc:
                                print(f"[App] Update requested by the CRM failed: {exc}")
                        threading.Thread(target=_update_now, daemon=True, name="in-app-update").start()
                    else:
                        import webbrowser
                        from updater import manual_download_url
                        webbrowser.open(manual_download_url())
                else:
                    self.send_response(200)
                    self._cors(origin)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok":true,"action":"up_to_date"}')
            else:
                self.send_response(404)
                self.end_headers()

    class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
        # Windows: SO_REUSEADDR lets another process bind the same port and
        # share the traffic, so take the port exclusively instead. Other
        # platforms keep the usual reuse.
        allow_reuse_address = sys.platform != "win32"
        daemon_threads = True

        def server_bind(self):
            if sys.platform == "win32":
                self.socket.setsockopt(
                    socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()

    # A client that connects and says nothing must not hold a thread for ever.
    _Handler.timeout = 10

    try:
        server = None
        for _try in range(4):
            try:
                server = _Server(("127.0.0.1", _LOCAL_PORT), _Handler)
                break
            except OSError:
                if _try == 3:
                    raise
                time.sleep(0.25)   # the previous copy's port can take a moment to free
        threading.Thread(
            target=server.serve_forever, daemon=True, name="local-server"
        ).start()
        print(f"[App] Local server listening on http://127.0.0.1:{_LOCAL_PORT}")
    except OSError as e:
        print(f"[App] Local server unavailable (port {_LOCAL_PORT} in use?): {e}")


def _ensure_single_instance() -> None:
    """
    Use a named Windows mutex to enforce one running instance.
    If another instance already owns the mutex, bring its window to the
    foreground and exit immediately instead of launching a second copy.
    """
    global _SINGLETON_MUTEX
    ERROR_ALREADY_EXISTS = 183
    MUTEX_NAME = brand.MUTEX_NAME

    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, True, MUTEX_NAME)
    err = kernel32.GetLastError()
    # Also hold the name v1.8.4 and older use, so an old copy (a stale
    # shortcut, a leftover exe) and this one never run side by side.
    legacy = kernel32.CreateMutexW(None, True, brand.LEGACY_MUTEX_NAME)
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        err = ERROR_ALREADY_EXISTS

    if err == ERROR_ALREADY_EXISTS and _launched_at_sign_in():
        # The other sign-in launcher got there first: nothing to show.
        _report_healthy(cleanup=False)
        os._exit(0)

    if err == ERROR_ALREADY_EXISTS:
        # Another instance is running — ask it to show itself via the local HTTP
        # server (/show calls app_window.show() → deiconify() + Win32 focus).
        # Using the HTTP endpoint is essential: raw Win32 ShowWindow bypasses
        # tkinter's state machine and produces a blank/tiny window when the
        # existing instance hid itself via withdraw().
        import urllib.request
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{_LOCAL_PORT}/show", timeout=2
            )
        except Exception:
            pass
        # Reaching the mutex means this build imports and runs. Without this a
        # launch that merely found another instance (another Windows user's,
        # say: the mutex is Global) would look like a crash to activate.ps1,
        # and a good update would be rolled back.
        _report_healthy(cleanup=False)
        # os._exit, not sys.exit: a duplicate instance owns nothing and must die
        # immediately. sys.exit only raises SystemExit, which a non-daemon thread
        # or a wedged DLL-init (e.g. an OOM during model preload) can swallow,
        # leaving a 1-thread zombie that keeps the installed exe's image locked —
        # which then makes the auto-update swap's Copy-Item fail every retry.
        os._exit(0)

    # We are the first instance — hold the mutex for the process lifetime.
    _SINGLETON_MUTEX = (mutex, legacy)
    try:
        crash_watch.start(data_paths.local_dir(), APP_VERSION,
                          frozen=bool(getattr(sys, "frozen", False)))
    except Exception as e:
        print(f"[App] Crash watch is off: {e}")


TASK_NAME = brand.TASK_NAME


def _app_data_dir() -> str:
    """Stable per-user data dir (logs + the canonical installed exe copy)."""
    d = data_paths.local_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def _scrub_old_logs() -> None:
    """Once per install, rewrite echo.log, its rotated copy and
    auth-restore.log as this version would have written them: v1.8.12 and
    earlier could leave dictated words and email addresses in them.

    Runs after the single-instance mutex (so no other copy of the app is
    writing these files) on its own thread; runtime_log holds each writer's
    lock while it swaps a file in, so lines printed meanwhile are kept. Both
    data folders are covered, current and legacy, without creating either.
    Never raises; a failure is logged by error type only and retried next
    launch."""
    try:
        import auth as _auth
        result = runtime_log.scrub_old_logs(
            data_paths.all_local_dirs(), data_paths.local_dir(),
            restore_lock=_auth.RESTORE_LOG_LOCK)
        if result["errors"]:
            print(f"[App] Old log scrub incomplete, will retry next launch: "
                  f"{', '.join(sorted(set(result['errors'])))}")
        elif not result["skipped"]:
            print(f"[App] Old logs scrubbed: {result['rewritten']} rewritten, "
                  f"{result['deleted']} deleted")
    except Exception as e:
        print(f"[App] Old log scrub failed: {type(e).__name__}")


def _clean_stale_runtime_dirs() -> None:
    """Remove leftover onefile unpack folders.

    The build unpacks into %LOCALAPPDATA%\\BrightLink Echo\\runtime rather than
    %TEMP% (see echo.spec — temp-folder execution is a major AV
    heuristic). The bootloader deletes its own folder on a clean exit, but a
    crash or a kill leaves one behind, and unlike %TEMP% nothing else ever
    cleans this location. Only touches _MEI* folders that are not ours and are
    over a day old; a folder still in use simply fails to delete and is left."""
    if not getattr(sys, "frozen", False):
        return
    if install_layout.running_layout() == "onedir":
        return   # _report_healthy cleans up the installed layout
    try:
        import shutil
        runtime_dir = os.path.join(_app_data_dir(), "runtime")
        if not os.path.isdir(runtime_dir):
            return
        live = os.path.normcase(os.path.abspath(getattr(sys, "_MEIPASS", "")))
        cutoff = time.time() - 86400
        for entry in os.listdir(runtime_dir):
            if not entry.startswith("_MEI"):
                continue
            path = os.path.join(runtime_dir, entry)
            if os.path.normcase(os.path.abspath(path)) == live:
                continue          # the folder we are running from
            try:
                if os.path.getmtime(path) > cutoff:
                    continue      # possibly another instance still starting
                shutil.rmtree(path, ignore_errors=True)
                print(f"[App] Removed stale runtime folder {entry}")
            except OSError:
                pass              # locked = in use, leave it
    except Exception as e:
        print(f"[App] Runtime cleanup skipped (non-fatal): {e}")


_NATIVE_RUNTIME_MODULES = ("onnxruntime", "ctranslate2")


def _native_runtime_error(importer=None) -> str:
    """'' when every speech runtime imports, else '<module>: <error>' for the
    first that does not. Never raises."""
    import importlib
    importer = importer or importlib.import_module
    for name in _NATIVE_RUNTIME_MODULES:
        try:
            importer(name)
        except BaseException as e:   # a DLL init failure can be SystemError
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            return f"{name}: {type(e).__name__}: {e}"
    return ""


def _report_healthy(cleanup: bool = True) -> None:
    """Tell activate.ps1 this version started, then (installed layout only)
    remove what earlier versions left: their app-* folders, pending-* folders
    and every onefile unpack folder under runtime\\ it can.

    Cleaning waits for health on purpose: until then the previous version's
    folder is the rollback. Never raises; nothing here is on the dictation
    path."""
    if not getattr(sys, "frozen", False):
        return
    try:
        install_layout.write_health(APP_VERSION)
    except Exception:
        pass
    if not cleanup or install_layout.running_layout() != "onedir":
        return

    def _clean():
        import shutil
        root = os.path.dirname(os.path.abspath(sys.executable))
        own = os.path.basename(getattr(sys, "_MEIPASS", ""))
        # activate.ps1 drops the backup exe (the roll back) only once it reads
        # the health report just written, a moment from now. Until then
        # stale_paths keeps the old version's folder for that roll back, so
        # cleaning straight away left it until the next launch (CI 2026-10-08:
        # app-1.8.5 outlived the 1.8.6 update). A backup that stays (a slow
        # start activate.ps1 kept without health) still keeps its folder.
        prev = install_layout.canonical_exe(root) + install_layout.PREVIOUS_SUFFIX
        deadline = time.time() + 300
        while os.path.exists(prev) and time.time() < deadline:
            time.sleep(2)
        for path in install_layout.stale_paths(root, own):
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.exists(path):
                print(f"[App] Removed {path}")

    threading.Thread(target=_clean, daemon=True, name="layout-cleanup").start()


def _startup_log_path() -> str:
    return os.path.join(_app_data_dir(), "startup-error.log")


def _stable_exe_path() -> str:
    # The legacy folder (not migrated yet) keeps the legacy exe name.
    return data_paths.canonical_exe(_app_data_dir())


def _ensure_installed_copy() -> str:
    """
    Frozen builds only: keep a canonical copy of the exe at a STABLE path
    (%LOCALAPPDATA%\\BrightLink Echo) and return that path.

    Auto-launch must never point at the volatile location the user happened to
    double-click from (Downloads, a temp dir, a USB stick). If the running exe
    lives elsewhere, copy it to the stable location (refreshing it when the
    running exe is newer, e.g. right after an update). Returns the current exe
    path if anything goes wrong, so registration still works.
    """
    if not getattr(sys, "frozen", False):
        return sys.executable

    import shutil

    current = sys.executable
    target = _stable_exe_path()
    # Serialised: the startup-task and url-protocol threads both call this at
    # launch. Two concurrent 130MB copy2 calls made one thread hit the half-
    # written/locked file, fall into the exception path, and register the
    # VOLATILE current path (Downloads, dist, ...) as the boot target.
    with _INSTALL_COPY_LOCK:
        try:
            if os.path.normcase(os.path.abspath(current)) == os.path.normcase(target):
                return target  # already running from the stable copy
            from updater import pyi_archive_intact
            if install_layout.running_layout() == "onedir":
                # NEVER copy a onedir exe: without its app-<version> folder it
                # cannot start, and every launcher points at the copy. Only
                # the installer and activate.ps1 put the installed layout in
                # place. A dev build or a pending copy registers the install
                # if there is a whole one, else itself.
                if (os.path.exists(target) and pyi_archive_intact(target)
                        and install_layout.layout_ok(target)):
                    return target
                return current
            if (install_layout.is_installed_layout_exe(target)
                    and pyi_archive_intact(target) and install_layout.layout_ok(target)):
                # A onefile copy (Downloads, the Store's temp download) never
                # overwrites a whole installed layout: the installed copy
                # updates itself, and a onefile exe over it would undo the
                # migration.
                return target
            # A cut-off canonical exe (header intact, app archive missing)
            # cannot start at all; any whole copy that runs repairs it,
            # whatever the timestamps say.
            needs_copy = (not os.path.exists(target)) or (
                not pyi_archive_intact(target)) or (
                # An installed-layout exe whose folder is gone cannot start.
                not install_layout.layout_ok(target)) or (
                os.path.getmtime(current) > os.path.getmtime(target)) or (
                # A newer version with an older timestamp (a copy that kept
                # its build time) still replaces an older installed copy.
                _file_version_tuple(current) > _file_version_tuple(target)
            )
            if needs_copy:
                # Copy to a temp name then atomically replace — a crash mid-copy
                # can never leave a truncated exe at the stable path.
                tmp = target + ".staging"
                shutil.copy2(current, tmp)
                os.replace(tmp, target)
                print(f"[App] Installed canonical copy at {target}")
            return target
        except Exception as e:
            # Typically the installed copy is running and therefore locked (a
            # Store install while the app is open). An intact installed copy
            # still beats the volatile path for every registration: the
            # updater moves it forward, a Downloads or Store temp path dies.
            try:
                from updater import pyi_archive_intact
                if os.path.exists(target) and pyi_archive_intact(target):
                    print(f"[App] Could not refresh stable exe ({e}); keeping {target}.")
                    return target
            except Exception:
                pass
            print(f"[App] Could not stage stable exe copy ({e}); using current path.")
            return current


def _startup_target() -> str:
    """The path (frozen) used by every auto-launch mechanism — always stable."""
    if getattr(sys, "frozen", False):
        return _ensure_installed_copy()
    return os.path.join(os.path.dirname(sys.executable), "pythonw.exe")


def _file_version_tuple(path: str) -> tuple:
    """Read the FileVersion resource of a Windows exe. (0,0,0,0) on failure."""
    try:
        ver = ctypes.windll.version
        size = ver.GetFileVersionInfoSizeW(path, None)
        if not size:
            return (0, 0, 0, 0)
        buf = ctypes.create_string_buffer(size)
        if not ver.GetFileVersionInfoW(path, 0, size, buf):
            return (0, 0, 0, 0)
        ptr = ctypes.c_void_p()
        plen = ctypes.c_uint()
        if not ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(plen)):
            return (0, 0, 0, 0)

        class _FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", ctypes.c_uint32),
                ("dwStrucVersion", ctypes.c_uint32),
                ("dwFileVersionMS", ctypes.c_uint32),
                ("dwFileVersionLS", ctypes.c_uint32),
            ]

        ffi = ctypes.cast(ptr, ctypes.POINTER(_FIXEDFILEINFO)).contents
        ms, ls = ffi.dwFileVersionMS, ffi.dwFileVersionLS
        return (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except Exception:
        return (0, 0, 0, 0)


def _version4(version: str) -> tuple:
    """'1.8.12' as a FileVersion-shaped tuple: (1, 8, 12, 0)."""
    from updater import _version_tuple
    parts = tuple(_version_tuple(version))[:4]
    return parts + (0,) * (4 - len(parts))


def _version_text(v: tuple) -> str:
    """(1, 8, 12, 0) as '1.8.12', the form APP_VERSION and Installed apps use."""
    parts = list(v)
    while len(parts) > 3 and parts[-1] == 0:
        parts.pop()
    return ".".join(str(p) for p in parts)


def _exe_version(path: str) -> tuple:
    """The version the exe at *path* runs, (0, 0, 0, 0) when unknown. An
    installed-layout exe runs its app-<version> folder, so that name decides;
    any other exe is read from its FileVersion resource."""
    name = install_layout.exe_contents_dir(path)
    if name.startswith(brand.CONTENTS_DIR_PREFIX):
        v = _version4(name[len(brand.CONTENTS_DIR_PREFIX):])
        if v != (0, 0, 0, 0):
            return v
    return _file_version_tuple(path)


def _installed_copy_version(target: str) -> tuple:
    """(ok, version on disk) for the installed copy at *target* after an
    install by this exe. ok when it is this exe, this version or newer; the
    version is "" when it cannot be read. An older copy left in place (the
    replace failed because it is running) is not ok: reporting success then
    left a Store install on the old release (issue #1)."""
    current = os.path.abspath(sys.executable)
    if os.path.normcase(current) == os.path.normcase(os.path.abspath(target)):
        return True, APP_VERSION
    on_disk = _exe_version(target)
    if on_disk != (0, 0, 0, 0):
        return on_disk >= _version4(APP_VERSION), _version_text(on_disk)
    # No version to read: only the very same file counts.
    try:
        same = install_layout.file_sha256(current) == install_layout.file_sha256(target)
    except OSError:
        same = False
    return same, (APP_VERSION if same else "")


def _handoff_to_canonical_if_newer() -> None:
    """If this frozen exe is an OLD copy (Downloads, a stale shortcut target)
    and the canonical installed exe is a newer version — because auto-update
    refreshed it — launch the canonical exe and exit. Double-clicking any old
    link therefore always ends up running the updated version."""
    if not getattr(sys, "frozen", False):
        return
    current = os.path.abspath(sys.executable)
    target = _stable_exe_path()
    if os.path.normcase(current) == os.path.normcase(target):
        return
    if not os.path.exists(target):
        return
    cur_v = _file_version_tuple(current)
    tgt_v = _file_version_tuple(target)
    # Defer to a strictly newer install: when we're newer the normal path runs
    # (and _ensure_installed_copy refreshes a onefile canonical copy from us).
    # A onefile copy also defers to the installed layout at the SAME version:
    # that is the copy that updates itself. Never the other way round, so
    # handoff ping-pong stays impossible.
    installed = install_layout.is_installed_layout_exe(target)
    same_but_installed = (tgt_v == cur_v and installed
                          and install_layout.running_layout() == "onefile")
    if tgt_v == (0, 0, 0, 0) or (tgt_v <= cur_v and not same_but_installed):
        return
    # The version resource sits in the first few KB, so a canonical exe cut
    # off mid-update still reports the new version. Never hand off to one:
    # carry on here, and _ensure_installed_copy repairs it from this copy.
    # An installed-layout exe also needs its whole app-<version> folder.
    from updater import pyi_archive_intact
    if not pyi_archive_intact(target) or not install_layout.layout_ok(target):
        print(f"[App] Installed exe at {target} is incomplete, not handing off.")
        return
    try:
        import subprocess
        import pyi_runtime
        # Clean environment: inheriting our bootloader variables would start
        # the installed exe on THIS copy's unpacked libraries.
        subprocess.Popen(
            [target] + sys.argv[1:],
            cwd=os.path.dirname(target),
            close_fds=True,
            env=pyi_runtime.clean_launch_env(),
        )
        print(f"[App] This copy is v{'.'.join(map(str, cur_v))}; handing off to "
              f"installed v{'.'.join(map(str, tgt_v))} at {target}.")
        os._exit(0)
    except Exception as e:
        print(f"[App] Handoff to installed version failed ({e}), continuing.")


# Every sign-in launcher passes this. Two of them fire at sign-in (the logon
# task early, the Run entry later), so the one that finds the app already
# running must exit silently instead of opening its window.
_STARTUP_ARG = "--startup"


def _launched_at_sign_in() -> bool:
    return any(a.lower() == _STARTUP_ARG for a in sys.argv[1:])


def _startup_command() -> str:
    target = _startup_target()
    if getattr(sys, "frozen", False):
        return f'"{target}" {_STARTUP_ARG}'
    return f'"{target}" "{os.path.abspath(__file__)}" {_STARTUP_ARG}'


def _startup_registry_state(name: str = brand.RUN_VALUE_NAME):
    """Start with Windows as Task Manager's Startup apps shows it: True
    (enabled), False (disabled there) or None (no Run entry yet: a first run,
    or an install from before the Run entry was added)."""
    import winreg
    from app_install import RUN_KEY as _RUN_KEY, STARTUP_APPROVED_KEY as _APPROVED_KEY
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            winreg.QueryValueEx(k, name)
    except OSError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY) as k:
            data, _ = winreg.QueryValueEx(k, name)
    except OSError:
        return True  # no approval record: Windows runs it
    # Task Manager's encoding: an odd first byte means disabled.
    return not (data and data[0] & 1)


def _task_manager_startup_state():
    """_startup_registry_state(), carrying a disable over from the legacy
    name. The first launch after the v1.8.5 rename finds no Run entry under
    the current name yet; if the person had switched the legacy one off in
    Task Manager, Start with Windows stays off. Read before
    app_install.register() deletes the legacy values."""
    state = _startup_registry_state()
    if (state is None and brand.LEGACY_RUN_VALUE_NAME != brand.RUN_VALUE_NAME
            and _startup_registry_state(brand.LEGACY_RUN_VALUE_NAME) is False):
        return False
    return state


def _sync_startup(enabled: bool) -> None:
    """Make Start with Windows match the setting, with two launchers.

    The HKCU Run entry is what Task Manager lists under Startup apps (as the
    exe's FileDescription, signed by our publisher) and its on/off switch.
    Off keeps the entry and marks it disabled the way Task Manager does, so
    it stays listed and either side can turn it back on.

    The logon task is what starts the app early: it fires at sign-in, before
    Explorer gets round to Run entries. It exists only while the setting is
    on, and a task launch still checks the Run entry first (_main), so a
    disable in Task Manager holds even before the app next syncs.

    Frozen builds only. A source run (a dev checkout or a chat's preview
    worktree) pointed both launchers at its own app.py on 20 Nov 2026, so
    after a restart Windows started that copy instead of the installed app:
    no server settings, the user shown signed out, every password refused."""
    if not getattr(sys, "frozen", False):
        print("[App] Start with Windows left alone: running from source.")
        return
    import winreg
    from app_install import RUN_KEY as _RUN_KEY, STARTUP_APPROVED_KEY as _APPROVED_KEY
    cmd = _startup_command()
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            winreg.SetValueEx(k, brand.RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
        # Rewrite the approval only on a change, so a disable keeps the time
        # Task Manager stamped on it.
        if _startup_registry_state() is not enabled:
            if enabled:
                data = bytes([2]) + bytes(11)
            else:
                filetime = int((time.time() + 11644473600) * 10_000_000)
                data = bytes([3]) + bytes(3) + filetime.to_bytes(8, "little")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _APPROVED_KEY) as k:
                winreg.SetValueEx(k, brand.RUN_VALUE_NAME, 0,
                                  winreg.REG_BINARY, data)
        print(f"[App] Start with Windows {'on' if enabled else 'off'}: {cmd}")
    except OSError as e:
        _log_startup_error(RuntimeError(f"Start with Windows not saved: {e}"))
    if enabled:
        _ensure_logon_task()
    else:
        _remove_logon_task()
    _reconcile_legacy_launchers()
    _repair_desktop_shortcut(_startup_target())


def _ensure_logon_task() -> None:
    """The early launcher: a Task Scheduler logon task for the stable exe at
    above-normal priority. Re-registered when missing, pointing elsewhere,
    without --startup, or at the old below-normal priority."""
    import subprocess
    from xml.sax.saxutils import escape
    target = _startup_target()
    _NO_WIN = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(
            [system_tools.system_tool("schtasks.exe"), "/query", "/tn", TASK_NAME, "/xml"],
            capture_output=True, text=True, creationflags=_NO_WIN,
        )
        # lower(), not normcase(): normcase also turns the XML's / into \.
        out = result.stdout.lower()
        if (result.returncode == 0 and escape(target).lower() in out
                and _STARTUP_ARG in out and "<priority>4</priority>" in out):
            return  # already correct
    except Exception:
        pass

    user = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    user_id = f"{domain}\\{user}" if domain and user else user
    if getattr(sys, "frozen", False):
        args = _STARTUP_ARG
    else:
        args = f'"{os.path.abspath(__file__)}" {_STARTUP_ARG}'

    # ONLOGON, current user, no elevation needed. Priority 4 is above normal
    # on Task Scheduler's scale (0 highest, 10 lowest).
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(user_id)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
    <Priority>4</Priority>
  </Settings>
  <Actions>
    <Exec>
      <Command>{escape(target)}</Command>
      <Arguments>{escape(args)}</Arguments>
    </Exec>
  </Actions>
</Task>"""
    try:
        import tempfile
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".xml", delete=False, encoding="utf-16"
        ) as tf:
            tf.write(xml)
            xml_path = tf.name
        try:
            result = subprocess.run(
                [system_tools.system_tool("schtasks.exe"), "/create", "/tn", TASK_NAME, "/xml", xml_path, "/f"],
                capture_output=True, text=True, creationflags=_NO_WIN,
            )
        finally:
            os.unlink(xml_path)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip())
        print(f"[App] Logon task registered: {target} {args}")
    except Exception as e:
        # The Run entry still starts the app, only later in sign-in.
        _log_startup_error(RuntimeError(f"Logon task not registered: {e}"))


def _remove_logon_task() -> None:
    import subprocess
    try:
        r = subprocess.run(
            [system_tools.system_tool("schtasks.exe"), "/delete", "/tn", TASK_NAME, "/f"],
            capture_output=True, text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if r.returncode == 0:
            print("[App] Logon task removed (Start with Windows is off).")
    except Exception as e:
        print(f"[App] Could not remove the logon task: {e}")


def _startup_setting_at_launch(config) -> bool:
    """Task Manager can switch the entry on or off while the app is closed.
    Its choice wins, and the saved setting is updated so Settings agrees.
    With no entry yet, the saved setting is applied as it is, unless the
    legacy-named entry was disabled (see _task_manager_startup_state)."""
    try:
        state = _task_manager_startup_state()
    except Exception as e:
        print(f"[App] Could not read Start with Windows from the registry: {e}")
        state = None
    if state is None or state == bool(config.start_with_windows):
        return bool(config.start_with_windows)
    print(f"[App] Start with Windows was turned {'on' if state else 'off'} "
          "in Task Manager; Settings now matches.")
    config.start_with_windows = state
    try:
        config.save()
    except Exception as e:
        print(f"[App] Could not save Start with Windows: {e}")
    return state


def _install_requested() -> bool:
    return any(a.lower() in ("--install", "/install") for a in sys.argv[1:])


def _installed_start_with_windows() -> bool:
    """Read Start with Windows from the INSTALLED copy's config, without
    Config.load(): that bootstraps a config.json beside the running exe, and
    the installer runs from wherever the Store downloaded it. Default on."""
    import json
    path = os.path.join(_app_data_dir(), "config.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return bool(json.load(f).get("start_with_windows", True))
    except Exception:
        return True


def _run_silent_install() -> int:
    """`BrightLink-Echo.exe --install /S`: install and exit, no window.

    The Microsoft Store runs the installer silently (policy 10.2.9), so this
    must never show UI, open the mic or register hotkeys. It puts the
    canonical copy in place, registers the Start-menu entry, Installed apps
    entry, URL protocol and (if enabled) the logon task, then exits.

    Returns 0 only when an intact installed copy of THIS version (or a newer
    one) is in place afterwards. If the app is running, its locked exe cannot
    be replaced and the older copy stays: everything is still registered
    against that copy, under the version actually on disk, and the exit code
    is 3, so the Store or updater retries instead of recording the new
    version as installed (issue #1). 1 = no intact copy at all."""
    if not getattr(sys, "frozen", False):
        print("[App] --install only applies to the packaged exe.")
        return 2
    from updater import pyi_archive_intact
    # Installed layout: the installer (activate.ps1) already put the files in
    # place and runs this from the canonical exe, so it only registers.
    _ensure_installed_copy()
    target = _stable_exe_path()
    if not (os.path.exists(target) and pyi_archive_intact(target)
            and install_layout.layout_ok(target)):
        _log_startup_error(RuntimeError(f"install failed: no intact copy at {target}"))
        return 1
    current_ok, on_disk = _installed_copy_version(target)
    if current_ok:
        print(f"[Install] Installed copy is v{on_disk}; this installer is v{APP_VERSION}.")
    else:
        msg = (f"Installed copy is v{on_disk or 'unknown'}, not v{APP_VERSION}: it was not "
               f"replaced (in use, or an installed layout this copy never overwrites). "
               f"Registering v{on_disk or 'unknown'} and exiting 3 so the install is retried.")
        print(f"[Install] {msg}")
        install_layout.log(msg)
    _apply_installer_choices()
    # Before _register_application(), which deletes the legacy-named Run
    # entry: with no tick passed, a disable made in Task Manager under the
    # legacy name holds. A tick passed by the installer is a choice made now.
    enabled = _installed_start_with_windows()
    if _install_option("start-with-windows") is None:
        try:
            if _task_manager_startup_state() is False:
                enabled = False
        except Exception as e:
            print(f"[App] Could not read Start with Windows from the registry: {e}")
    if on_disk == APP_VERSION:
        _register_application()
    elif on_disk:
        # Installed apps shows what is really there (older after a failed
        # replace, or newer), never a version this installer did not put there.
        _register_application(version=on_disk)
    else:
        print("[Install] Installed apps entry left as it was: the installed version is unreadable.")
    _register_url_protocol()
    _sync_startup(enabled)
    if not current_ok:
        return 3
    print(f"[App] Installed at {target}")
    return 0


def _install_option(name: str):
    """The value of --<name>=<value> on the command line, "" for a bare
    --<name>, None when absent."""
    flag = "--" + name
    for a in sys.argv[1:]:
        low = a.lower()
        if low == flag:
            return ""
        if low.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None


def _apply_installer_choices() -> None:
    """The installer's two ticks, passed through activate.ps1:

    --no-desktop-shortcut      latch the desktop shortcut as already handled,
                               so registration never creates one
    --start-with-windows=0|1   the Store's consent to start at sign-in
                               (policy 10.2.8), written to the installed
                               config before the logon task is synced

    Written straight into the installed files, never through Config.load():
    that bootstraps a config beside the RUNNING exe."""
    import json
    root = _app_data_dir()
    if _install_option("no-desktop-shortcut") is not None:
        try:
            import app_install
            state = app_install.load_state(root)
            state["desktop_shortcut"] = True
            app_install.save_state(root, state)
        except Exception as e:
            print(f"[App] Could not record the desktop shortcut choice: {e}")
    value = _install_option("start-with-windows")
    if value not in ("0", "1"):
        return
    path = os.path.join(root, "config.json")
    try:
        if not os.path.exists(path):
            # First install: start from the shipped defaults, exactly as the
            # app's own first run would, so no default is lost.
            bundled = os.path.join(getattr(sys, "_MEIPASS", ""), "config.json")
            data = {}
            if os.path.exists(bundled):
                with open(bundled, "r", encoding="utf-8") as f:
                    data = json.load(f)
        else:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        data["start_with_windows"] = value == "1"
        tmp = path + ".install"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[App] Could not record Start with Windows ({e}); keeping the default.")


def _repair_desktop_shortcut(target: str) -> None:
    """If our desktop shortcut exists but points anywhere other than the
    canonical installed exe (an old Downloads copy, a moved file), retarget it,
    so the user's original link always opens the version that auto-update
    maintains. Checks today's name and every older one: registration renames
    an old-named shortcut on another thread, and either order must end
    retargeted. Never creates a shortcut that isn't there."""
    if not getattr(sys, "frozen", False):
        return
    import subprocess
    t = system_tools.ps_quote(target)
    names = ", ".join(
        "'" + system_tools.ps_quote(f"{name}.lnk") + "'"
        for name in brand.product_names()
    )
    ps = (
        "$sh = New-Object -ComObject WScript.Shell; "
        f"foreach ($n in @({names})) {{ "
        "$p = Join-Path $sh.SpecialFolders('Desktop') $n; "
        "if (Test-Path -LiteralPath $p) { $lnk = $sh.CreateShortcut($p); "
        f"if ($lnk.TargetPath -ne '{t}') {{ $lnk.TargetPath = '{t}'; "
        f"$lnk.WorkingDirectory = '{os.path.dirname(target).replace(chr(39), chr(39)*2)}'; "
        "$lnk.Arguments = ''; $lnk.Save(); Write-Output 'retargeted' } } }"
    )
    try:
        r = subprocess.run(
            [system_tools.powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True, text=True, timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if "retargeted" in (r.stdout or ""):
            print(f"[App] Desktop shortcut retargeted to {target}")
    except Exception as e:
        print(f"[App] Desktop shortcut repair skipped ({e})")


def _uninstall_requested() -> bool:
    return any(a.lower() in ("--uninstall", "/uninstall")
               for a in sys.argv[1:])


def _uninstall_silent() -> bool:
    return any(a.lower() in ("/s", "--silent") for a in sys.argv[1:])


def _register_application(version: str = "") -> None:
    """Register the installed copy with Windows: Start-menu entry, a first-run
    desktop shortcut, an Installed-apps entry with a working uninstaller, and
    App Paths. Frozen builds only: a source run has no canonical exe to point
    at and would litter the dev's Start menu.

    Everything points at the CANONICAL exe path, which the auto-updater swaps
    in place, so no shortcut or registry value goes stale after an update; the
    version shown in Installed apps is refreshed here on the next launch.
    *version* is what Installed apps shows (default APP_VERSION): a silent
    install that could not replace an older copy passes the one on disk.
    """
    if not getattr(sys, "frozen", False):
        return
    version = version or APP_VERSION
    watchdog = None
    try:
        import app_install

        target = _startup_target()
        install_layout.log(f"Registering {version} with Windows from {target}.")
        # CI saw this thread stop before its first registry write (2026-10-08,
        # 1 run in 4). If it ever takes 90 s, every thread's stack goes to
        # register-hang.log beside the exe, so the cause can be read.
        try:
            import faulthandler
            watchdog = open(os.path.join(os.path.dirname(target), "register-hang.log"), "w",
                            encoding="utf-8")
            faulthandler.dump_traceback_later(90, repeat=False, file=watchdog)
        except Exception:
            watchdog = None
        app_install.register(target, version)
        install_layout.log(f"Registered {version} with Windows.")
    except Exception as e:
        print(f"[App] Application registration skipped (non-fatal): {e}")
        # In update.log, not just stdout: a windowed build has no console, and a
        # skipped registration leaves the Installed apps entry and the legacy
        # launchers behind with nothing to say why (v1.8.5 CI, 2026-10-07).
        import traceback
        install_layout.log("Registration failed: " + "".join(
            traceback.format_exception_only(type(e), e)).strip()
            + " | " + traceback.format_exc().strip().splitlines()[-3][:200])
    finally:
        if watchdog is not None:
            try:
                import faulthandler
                faulthandler.cancel_dump_traceback_later()
                watchdog.close()
                # faulthandler writes to the file descriptor directly, so ask the
                # file system, not the file object, whether anything was dumped.
                if os.path.getsize(watchdog.name) == 0:   # finished in time
                    os.remove(watchdog.name)
            except Exception:
                pass


def _reconcile_legacy_launchers() -> None:
    """
    Remove Startup-folder shortcuts (current and historical names) that older
    versions created: they raced the real launchers at boot, and one pointed
    at a path that no longer exists.
    """
    try:
        startup_dir = os.path.join(
            os.environ.get("APPDATA", ""),
            r"Microsoft\Windows\Start Menu\Programs\Startup",
        )
        names = ([f"{n}.lnk" for n in brand.product_names()]
                 + ["BrightLink Notetaker.lnk", "FTC Transcribe.lnk"])
        for name in names:
            lnk = os.path.join(startup_dir, name)
            if os.path.exists(lnk):
                os.remove(lnk)
                print(f"[App] Removed stale Startup shortcut: {name}")
    except Exception as e:
        print(f"[App] Could not clean Startup folder: {e}")


def _register_url_protocol() -> None:
    """
    Register our URL protocols so browsers can launch the app: the current
    scheme and the legacy one the CRM still opens. Runs each startup so the
    path stays current after an update or move.

    Frozen builds only: a source run would take the links over from the
    installed app (see _sync_startup).
    """
    if not getattr(sys, "frozen", False):
        return
    import winreg

    target = _startup_target()
    if getattr(sys, "frozen", False):
        cmd = f'"{target}" "%1"'
    else:
        script = os.path.abspath(__file__)
        cmd    = f'"{target}" "{script}" "%1"'

    # The CRM opens the legacy scheme until the fleet is on v1.8.5+; only the
    # friendly name a browser shows in "Open ...?" follows the brand.
    for scheme in (brand.URL_SCHEME, brand.LEGACY_URL_SCHEME):
        try:
            base = "Software\\Classes\\" + scheme
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as k:
                winreg.SetValueEx(k, "",             0, winreg.REG_SZ, f"URL:{brand.PRODUCT_NAME}")
                winreg.SetValueEx(k, "URL Protocol", 0, winreg.REG_SZ, "")
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\shell\open\command") as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
            print(f"[App] Registered {scheme}:// URL protocol handler.")
        except Exception as e:
            print(f"[App] Could not register {scheme}:// URL protocol: {e}")


def _log_startup_error(exc: BaseException) -> None:
    """Append an uncaught startup exception to a log file next to the app data.

    The frozen build is console=False, so a launch-then-crash (e.g. when the
    Task Scheduler logon task fires at boot) is otherwise completely invisible
    and reports only a non-zero task result. This makes 'launched but died'
    diagnosable.
    """
    import traceback
    try:
        with open(_startup_log_path(), "a", encoding="utf-8") as f:
            f.write("=" * 60 + "\n")
            f.write(f"{brand.PRODUCT_NAME} {APP_VERSION} startup crash\n")
            f.write(f"argv={sys.argv} exe={sys.executable}\n")
            f.write(traceback.format_exc() if exc else "")
            f.write("\n")
    except Exception:
        pass


def _thread_excepthook(args) -> None:
    """Log uncaught exceptions from ANY daemon thread.

    Pipeline work (the _upgrade() upgrade pass, _mic_level_loop, caption loop,
    Supabase logging) all run in daemon threads. In the frozen console=False
    build an exception that escapes their inner try-blocks otherwise vanishes
    with no trace, leaving the app silently degraded. Route them to the same
    log file so failures are diagnosable.
    """
    import traceback
    if args.exc_type is SystemExit:
        return
    try:
        with open(_startup_log_path(), "a", encoding="utf-8") as f:
            f.write("-" * 60 + "\n")
            f.write(f"Uncaught exception in thread {args.thread.name if args.thread else '?'}\n")
            f.write("".join(traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback)))
            f.write("\n")
    except Exception:
        pass
    watch = crash_watch.get()
    if watch:
        watch.note_exception("thread_error", args.exc_type, args.exc_value,
                             args.exc_traceback)
    # Still print so it shows in a console/source run.
    print(f"[App] Uncaught thread exception in {args.thread.name if args.thread else '?'}: {args.exc_value}")


def main() -> None:
    # The windowed exe has no console: without this every diagnostic print
    # was lost, so a press that recorded nothing left no trace of why.
    try:
        import runtime_log
        runtime_log.install(os.path.join(data_paths.local_dir(), "echo.log"))
    except Exception:
        pass
    try:
        threading.excepthook = _thread_excepthook
    except Exception:
        pass
    try:
        _main()
    except SystemExit:
        raise
    except BaseException as e:
        _log_startup_error(e)
        watch = crash_watch.get()
        if watch:
            watch.on_fatal(e)
        raise


def _selftest(args: list) -> int:
    """`BrightLink Echo.exe --selftest <wav> <report.json>`: prove the PACKAGED
    engine works without a microphone, a hotkey or the UI.

    Unit tests run from source and cannot see the frozen bundle. v1.6.79
    passed every test and still transcribed nothing on a real install, because
    the exe was running on another build's native libraries. This loads the
    real Parakeet model through the bundle's onnxruntime, runs the Silero gate
    and one transcription, and writes what happened. Exit 0 only when words
    came back. Touches no config, no mutex and no registration."""
    import json
    report: dict = {"version": APP_VERSION,
                    "meipass": getattr(sys, "_MEIPASS", ""),
                    "frozen": bool(getattr(sys, "frozen", False)),
                    "layout": install_layout.running_layout(),
                    "exe": sys.executable}
    code = 1
    out = args[1] if len(args) > 1 else ""
    try:
        import pyi_runtime
        report["foreign_runtime"] = pyi_runtime.running_on_foreign_runtime()
        import onnxruntime
        report["onnxruntime"] = onnxruntime.__version__
        # The build ships no loose .py copies (echo.spec _LOOSE_SOURCE), so each
        # package must come out of the PYZ archive. The AI SDKs are imported
        # lazily by the refine path: without this a bundle that lost one would
        # only fail at someone's first dictation that used it.
        import importlib
        sdk = {}
        for mod in ("openai", "anthropic", "httpx", "httpcore", "anyio", "supabase",
                    "supabase_auth", "postgrest", "storage3", "realtime", "huggingface_hub",
                    "onnx_asr", "tokenizers", "faster_whisper", "ctranslate2",
                    "sounddevice", "pystray", "PIL.Image", "PIL.ImageDraw", "tqdm",
                    "packaging.version", "filelock"):
            try:
                importlib.import_module(mod)
                sdk[mod] = "ok"
            except BaseException as e:
                sdk[mod] = f"{type(e).__name__}: {e}"[:200]
        try:
            import openai
            import anthropic
            openai.OpenAI(api_key="selftest", base_url="https://127.0.0.1")
            anthropic.Anthropic(api_key="selftest")
            from openai.types.chat import ChatCompletion  # noqa: F401
            from anthropic.types import Message  # noqa: F401
            sdk["clients"] = "ok"
        except BaseException as e:
            sdk["clients"] = f"{type(e).__name__}: {e}"[:200]
        try:
            import io
            from PIL import Image
            Image.init()
            buf = io.BytesIO()
            Image.new("RGBA", (8, 8), (243, 146, 0, 255)).save(buf, "PNG")
            buf.seek(0)
            sdk["PIL png round trip"] = "ok" if Image.open(buf).size == (8, 8) else "wrong size"
        except BaseException as e:
            sdk["PIL png round trip"] = f"{type(e).__name__}: {e}"[:200]
        try:
            import tkinter
            tcl = tkinter.Tcl()
            tcl.eval("package require msgcat")
            sdk["tcl"] = "ok" if tcl.eval("expr {1+1}") == "2" else "wrong"
        except BaseException as e:
            sdk["tcl"] = f"{type(e).__name__}: {e}"[:200]
        report["sdk_imports"] = sdk
        bad = {k: v for k, v in sdk.items() if v != "ok"}
        if bad:
            raise RuntimeError(f"packaged imports failed: {bad}")
        import audio_store
        from asr_engine import ParakeetTranscriber
        audio, rate = audio_store.read(args[0])
        report["seconds"] = round(len(audio) / float(rate or 1), 2)
        eng = ParakeetTranscriber(auto_punctuate=True, end_punctuation="smart")
        report["model_loaded"] = bool(eng.load_model())
        t0 = time.time()
        text = eng.transcribe(audio, rate)
        report["elapsed"] = round(time.time() - t0, 2)
        report["vad_ok"] = not getattr(eng, "_vad_failed", True)
        report["text"] = text
        code = 0 if (text and report["vad_ok"]) else 1
    except BaseException as e:
        report["error"] = f"{type(e).__name__}: {e}"
    report["passed"] = code == 0
    try:
        if out:
            with open(out, "w", encoding="utf-8") as f:
                json.dump(report, f, indent=2)
    except Exception:
        pass
    return code


def _main() -> None:
    config = None
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        os._exit(_selftest(sys.argv[2:]))
    if sys.platform == "win32":
        # BEFORE anything else, including the mutex and the version handoff.
        # This is the UninstallString Windows runs from Installed apps, and the
        # resident copy is normally already running, so the single-instance
        # check would kill the uninstaller before it did anything.
        if _uninstall_requested():
            from app_install import run_uninstall
            os._exit(run_uninstall(silent=_uninstall_silent()))
        # An uninstall started moments ago and its cleanup is still removing
        # this folder. Starting now would register the app again over it and
        # leave a window with no model behind; exit without a trace.
        if getattr(sys, "frozen", False):
            try:
                from app_install import uninstall_pending
                if uninstall_pending():
                    os._exit(0)
            except Exception as e:
                print(f"[App] Uninstall check skipped: {e}")
        # Same place and same reason: the Store's silent install may run while
        # the app is open, and must neither hand off nor show anything.
        if _install_requested():
            os._exit(_run_silent_install())
        # The logon task fires even when Startup apps in Task Manager has the
        # app disabled (it only governs the Run entry), so check first.
        if _launched_at_sign_in():
            try:
                if _task_manager_startup_state() is False:
                    os._exit(0)
            except Exception as e:
                print(f"[App] Could not read Start with Windows: {e}")
        # BEFORE the mutex: an old copy that defers to the installed version
        # must not be holding the single-instance mutex when the new exe starts.
        _handoff_to_canonical_if_newer()
        _ensure_single_instance()
        threading.Thread(
            target=_scrub_old_logs, daemon=True, name="log-scrub"
        ).start()
        config = Config.load()
        # Off the UI thread: schtasks can be slow on first launch.
        threading.Thread(
            target=_sync_startup,
            args=(_startup_setting_at_launch(config),),
            daemon=True, name="startup-entry",
        ).start()
        threading.Thread(target=_register_url_protocol, daemon=True, name="url-protocol").start()
        threading.Thread(
            target=_register_application, daemon=True, name="app-register"
        ).start()
        threading.Thread(
            target=_clean_stale_runtime_dirs, daemon=True, name="runtime-cleanup"
        ).start()
        # Priority already boosted to ABOVE_NORMAL at module import time (top of file).
        try:
            if not ctypes.windll.shell32.IsUserAnAdmin():
                print(
                    "[App] Note: running without admin, some hotkeys may not work "
                    "in elevated windows."
                )
        except Exception:
            pass

    if config is None:
        config = Config.load()
    auth = AuthManager(config.supabase_url, config.supabase_key)

    auth_enabled = bool(config.supabase_url and config.supabase_key)

    if not auth_enabled:
        auth.sign_in_offline()  # No Supabase configured — skip login
    # else: a saved session is restored ASYNCHRONOUSLY by AppWindow's
    # session-restore loop (first attempt fires immediately). set_session()
    # refreshes the usually-expired access token over the network — doing it
    # here blocked the first paint for seconds (or the full network timeout
    # when launched at boot before Wi-Fi is up).

    app = WhisperFlowApp(auth, config)
    app.run()


if __name__ == "__main__":
    main()
