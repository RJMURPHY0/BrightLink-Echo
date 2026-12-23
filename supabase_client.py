"""
Supabase integration for BrightLink Echo.
Logs transcriptions and AI refinements. All calls are fire-and-forget
on a background thread — a Supabase outage will never block the app.
"""

import json
import brand
import data_paths
import hashlib
import os
import re
import threading
import datetime
from queue import Queue, Full
from typing import Callable, Optional
from brightlink_api import RetryingSupabaseClient
import telemetry_scrub  # stdlib only: scrubs every diagnostics row

# Table name in Supabase
_TABLE = "transcriptions"

_HISTORY_SELECT_SHAPES = (
    "id, transcribed_text, refined_text, created_at, app_name, app_exe",
    "transcribed_text, refined_text, created_at, app_name, app_exe",
    "transcribed_text, refined_text, created_at",
)
_CURRENT_USER = object()

# Provenance stamped on each LOCAL history record (never the remote row), so a
# feedback report can name the engine and model that produced the text.
_META_KEYS = ("engine", "model", "language", "app_version")

# Feedback reports: rows land in echo_feedback, the opt-in recording in this
# private bucket under the user's own folder (RLS: insert own, super admin reads).
_FEEDBACK_TABLE = "echo_feedback"
_FEEDBACK_BUCKET = "echo-feedback-audio"
_FEEDBACK_AUDIO_MAX = 25 * 1024 * 1024

# Cloud Sync (opt-in): settings and learned phrases as one jsonb row each,
# recordings in a private bucket under the user's own folder. Created by
# supabase/cloud_sync.sql (applied through the BrightLink repo's migrations).
_STATE_TABLE = "echo_user_state"
# echo_user_state keys that back up like vocabulary and snippets (always on
# when signed in). Every other key waits for the Cloud Sync switch.
LIBRARY_STATE_KEYS = ("phrases",)
_SYNC_BUCKET = "echo-sync-audio"
_SYNC_AUDIO_MAX = 25 * 1024 * 1024

# Re-entrant: loading the tombstone file may rewrite it (legacy upgrade) while
# a caller already holds the lock to add a stone.
_local_history_lock = threading.RLock()


def _is_missing_column_error(exc, *column_names: str) -> bool:
    """True only for a confirmed Postgres/PostgREST missing-column response."""
    code = str(getattr(exc, "code", "") or "")
    parts = [str(exc), str(getattr(exc, "message", "") or "")]
    text = " ".join(parts).casefold()
    missing = (
        code in {"42703", "PGRST204"}
        or ("column" in text and (
            "does not exist" in text or "schema cache" in text
        ))
    )
    if not missing:
        return False
    return not column_names or any(name.casefold() in text for name in column_names)


def _note_heard(row: dict, heard, new_text: str) -> None:
    """A person corrected this row by hand: keep what Echo first wrote beside
    the correction (`heard_text`), on this PC only, never uploaded. It is the
    one true record of a mishearing, for the accuracy bench. Later corrections
    keep the first original; putting the original back removes the note, and
    so does a fresh engine result (Retry transcription: `heard` is None),
    since nobody corrected that text."""
    if heard is None:
        row.pop("heard_text", None)
        return
    first = row.get("heard_text") or heard
    if first == new_text:
        row.pop("heard_text", None)
    else:
        row["heard_text"] = first


def _local_history_path() -> str:
    folder = data_paths.roaming_dir()
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "history.json")


# Parsed tombstone file, re-read only when it changes on disk: every filter of
# history asks for it and the file only ever grows.
_stones_cache: dict = {}


def _tombstones_path() -> str:
    return os.path.join(os.path.dirname(_local_history_path()),
                        "history-tombstones.json")


def _deletions_cursor_path() -> str:
    return os.path.join(os.path.dirname(_local_history_path()),
                        "history-deletions-cursor.json")


# ── Deleted history (tombstones) ─────────────────────────────────────────────
#
# A delete or Clear writes a stone here and, with Cloud Sync on, sends it to
# echo_history_deletions (supabase/history_deletions.sql), which deletes the
# cloud rows at once and refuses any later upload of them, including from
# old Echo versions. Every PC pulls the stones and erases its own copies, so
# a deleted dictation stays deleted everywhere. Up to v1.8.9 stones lived
# only on the PC that made them, held the deleted words, and were dropped 30
# days later, after which another PC's copy came back (issue #2).
#
# A stone holds no words: {v: 2, user_id, kind: "row" | "before",
# created_at (the row's time, or the Clear cutoff), text_sha256, audio_key,
# pending (not yet in the cloud), server_id}.
#
# Match rule, kept in step with echo_history_row_deleted in the SQL: a row is
# deleted when a "before" stone is at or after its time, or a "row" stone has
# exactly its time (Retry transcription rewrites the text, never the time),
# or a "row" stone is within 10 s with the same text hash (builds before v1.8
# minted separate local and remote timestamps).

_STONE_TOLERANCE_S = 10
_DELETE_BATCH = 500
# A page cursor only moves past stones this much older than the newest one
# seen, so a stone committed out of id order is still picked up next time.
_STONE_SETTLE_S = 60
_AUDIO_KEY_RE = re.compile(r"\d{20}")


def text_sha256(text: str) -> str:
    """The only trace of a deleted dictation's words a stone keeps. Equal to
    Postgres encode(sha256(convert_to(text, 'UTF8')), 'hex')."""
    return hashlib.sha256((text or "").encode("utf-8", "surrogatepass")).hexdigest()


def _parse_time(iso):
    try:
        dt = datetime.datetime.fromisoformat(
            str(iso or "").strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def _audio_key(created_at: str) -> str:
    import audio_store
    return audio_store.canonical_key(created_at)


def _new_stone(owner: Optional[str], kind: str, created_at: str,
               sha: Optional[str] = None, *, pending: Optional[bool] = None,
               server_id=None, audio_key: str = "") -> dict:
    return {"v": 2, "user_id": owner, "kind": kind, "created_at": created_at,
            "text_sha256": sha if kind == "row" else None,
            "audio_key": audio_key or _audio_key(created_at),
            # Signed out there is no cloud to tell: the stone stays local.
            "pending": bool(owner) if pending is None else pending,
            "server_id": server_id}


def _upgrade_stone(s) -> Optional[dict]:
    """A stone from v1.8.9 or earlier ({text, created_at, id} or {all_before},
    with purge_after) as a v2 stone without the words. Its remote delete
    never happened or was deferred, so it goes to the cloud as pending."""
    if not isinstance(s, dict):
        return None
    if s.get("v") == 2:
        return s
    owner = s.get("user_id") or None
    if s.get("all_before"):
        return _new_stone(owner, "before", s["all_before"])
    if s.get("created_at"):
        sha = text_sha256(s["text"]) if s.get("text") else None
        return _new_stone(owner, "row", s["created_at"], sha)
    return None     # no time: nothing it could ever match


def _stone_identity(s: dict):
    return (s.get("kind"), _parse_time(s.get("created_at")),
            s.get("text_sha256") or None)


class StoneIndex:
    """One account's stones, ready to test rows and recording keys."""

    def __init__(self, stones):
        self.cutoff = None
        self.exact = set()
        self.near = []
        self.audio_keys = set()
        self.audio_cutoff = ""
        for s in stones or ():
            t = _parse_time(s.get("created_at"))
            if t is None:
                continue
            if s.get("kind") == "before":
                if self.cutoff is None or t > self.cutoff:
                    self.cutoff = t
                    self.audio_cutoff = s.get("audio_key") or _audio_key(s["created_at"])
            else:
                self.exact.add(t)
                if s.get("text_sha256"):
                    self.near.append((t, s["text_sha256"]))
                self.audio_keys.add(s.get("audio_key") or _audio_key(s["created_at"]))

    def __bool__(self):
        return self.cutoff is not None or bool(self.exact)

    def hides(self, row: dict) -> bool:
        t = _parse_time(row.get("created_at"))
        if t is None:
            return False
        if self.cutoff is not None and t <= self.cutoff:
            return True
        if t in self.exact:
            return True
        sha = None
        for st, h in self.near:
            if abs((t - st).total_seconds()) <= _STONE_TOLERANCE_S:
                if sha is None:
                    sha = text_sha256(row.get("transcribed_text") or "")
                if sha == h:
                    return True
        return False

    def hides_audio_key(self, key: str) -> bool:
        if not key:
            return False
        if key in self.audio_keys:
            return True
        return bool(self.audio_cutoff and _AUDIO_KEY_RE.fullmatch(key)
                    and key <= self.audio_cutoff)


class SupabaseLogger:
    def __init__(self, url: str, key: str):
        self._url = url
        self._key = key
        self._client = None
        self._client_lock = threading.Lock()
        self._enabled = bool(url and key)
        self._user_id: Optional[str] = None
        self._write_queue: Queue[dict] = Queue(maxsize=200)
        self._worker_started = False
        self._worker_lock = threading.Lock()
        # History is local-first: callers can paint this cache immediately while
        # a remote refresh runs. Every cache bucket is account-scoped so a slow
        # response from one sign-in can never leak into the next account.
        self._history_lock = threading.RLock()
        self._history_cache: dict[Optional[str], list] = {}
        self._history_listeners: set[Callable[[list], None]] = set()
        self._history_refreshing: set[str] = set()
        # Once a select shape succeeds, reuse it for the life of this client.
        # Legacy schemas otherwise cost two guaranteed 400 responses per click.
        self._history_select_cols: Optional[str] = None
        self._app_columns_supported: Optional[bool] = None
        # Cloud Sync (Settings > Account). OFF until the user turns it on:
        # nothing the user dictated, typed or recorded is uploaded or pulled
        # down while it is off. Before v1.8.0 this all ran for every signed-in
        # user with no switch; it is now opt-in on each PC.
        self._sync_enabled = False
        # Diagnostics (Settings > Account > Send Diagnostics). ON by default,
        # as it has always been; off means no error_events row leaves this PC.
        # Every row is scrubbed by telemetry_scrub before it is sent.
        self._diagnostics_enabled = True
        # One delete flush at a time (a click and the periodic sync can race).
        self._flush_lock = threading.Lock()
        self._auth_retry = None
        self._on_session_expired = None

    def set_auth_retry(self, auth, on_session_expired) -> None:
        self._auth_retry = auth
        self._on_session_expired = on_session_expired

    def _retrying_client(self, client):
        if self._auth_retry is None:
            return client
        return RetryingSupabaseClient(
            client, self._auth_retry, self._on_session_expired)

    @property
    def is_enabled(self) -> bool:
        return self._enabled

    def set_sync_enabled(self, on: bool) -> None:
        self._sync_enabled = bool(on)

    def set_diagnostics_enabled(self, on: bool) -> None:
        """The user's Send Diagnostics choice: off stops every fault report."""
        self._diagnostics_enabled = bool(on)
        print(f"[Supabase] Diagnostics {'on' if on else 'off'}.")

    @property
    def diagnostics_enabled(self) -> bool:
        return self._diagnostics_enabled

    @property
    def sync_enabled(self) -> bool:
        """The user's Cloud Sync choice on this PC."""
        return self._sync_enabled

    @property
    def sync_active(self) -> bool:
        """Cloud Sync is on AND there is an account to sync with."""
        return bool(self._enabled and self._sync_enabled
                    and self._history_owner())

    @property
    def library_active(self) -> bool:
        """Vocabulary, snippets and learned phrases are backed up to the
        account whenever someone is signed in. This is NOT part of the opt-in
        Cloud Sync switch: it is the always-on backup, so a new or reinstalled
        PC gets the user's words back. History text and recordings stay behind
        `sync_active`."""
        return bool(self._enabled and self._history_owner())

    def set_user(self, user_id: Optional[str]) -> None:
        """Set the authenticated user ID to include in all log entries."""
        self._user_id = user_id
        items = self.get_cached_history(200)
        with self._history_lock:
            listeners = tuple(self._history_listeners)
        for callback in listeners:
            try:
                callback([dict(r) for r in items])
            except Exception as exc:
                print(f"[History] Listener failed: {exc}")

    def set_client(self, client) -> None:
        """Share the signed-in Supabase client, so requests carry the user's
        session and RLS sees who they are."""
        with self._client_lock:
            self._client = client
        with self._history_lock:
            self._history_select_cols = None
            self._app_columns_supported = None

    def _get_client(self):
        """The shared signed-in client, or an anonymous one before sign-in.

        Building the anonymous client is slow (it imports supabase), and a
        startup call used to finish building it AFTER sign-in had shared the
        real client, overwriting it: from then on every request went out
        anonymously and every user-scoped write (usage stats, diagnostics)
        was refused with 401 until Echo restarted. A client set meanwhile
        now always wins."""
        client = self._client
        if client is not None:
            return self._retrying_client(client)
        from supabase import create_client
        fresh = create_client(self._url, self._key)
        with self._client_lock:
            if self._client is None:
                self._client = fresh
            return self._retrying_client(self._client)

    def ensure_session(self) -> bool:
        """Refresh the signed-in session when its access token has expired.

        After the PC sleeps, the access token can be past its expiry when
        Cloud Sync's timer fires, and every request then fails with 401 (JWT
        expired, PGRST303) until the next run. auth.get_session() refreshes
        an expired token, and the client sends the new one on every later
        request. True when there is a usable session. Never builds a client:
        before sign-in there is nothing to refresh."""
        client = self._client
        if client is None:
            return False
        try:
            return client.auth.get_session() is not None
        except Exception as e:
            # The error names the failure (expired or reused refresh token,
            # no network); it carries no token, and the log masks any anyway.
            print(f"[Sync] session refresh failed (non-fatal): "
                  f"{type(e).__name__}: {str(e)[:200]}")
            return False

    # ------------------------------------------------------------------
    # Public API — all fire-and-forget
    # ------------------------------------------------------------------

    def log_transcription(self, text: str, app_name: str = "",
                          app_exe: str = "", created_at: str = "",
                          meta: Optional[dict] = None) -> None:
        """Save a new transcription record (with the app it was injected into).
        The caller may mint created_at itself (app.py does, so the saved audio
        clip and the history row share one identity). `meta` (engine, model,
        language, app_version) is kept on the LOCAL record only, for feedback
        reports; the remote transcriptions row is unchanged."""
        owner = self._history_owner()
        # One timestamp is the durable local/remote identity. Previously the two
        # calls to now() differed, forcing fuzzy timestamp matching forever.
        created_at = created_at or datetime.datetime.now(
            datetime.timezone.utc).isoformat()
        record = self._append_local(
            text, app_name=app_name, app_exe=app_exe,
            created_at=created_at, user_id=owner, meta=meta,
        )
        self._remember_local_record(owner, record)
        if not self._enabled or not self._sync_enabled:
            return
        payload = {
            "transcribed_text": text,
            "created_at": created_at,
        }
        if app_name:
            payload["app_name"] = app_name
        if app_exe:
            payload["app_exe"] = app_exe
        if owner:
            payload["user_id"] = owner
        self._run(payload)

    def log_refinement(self, original: str, refined: str, mode: str,
                       app_name: str = "", app_exe: str = "") -> None:
        """Insert a refinement record (Cloud Sync only)."""
        if not self._enabled or not self._sync_enabled:
            return
        payload = {
            "transcribed_text": original,
            "refined_text": refined,
            "refinement_mode": mode,
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        if app_name:
            payload["app_name"] = app_name
        if app_exe:
            payload["app_exe"] = app_exe
        owner = self._history_owner()
        if owner:
            payload["user_id"] = owner
        self._run(payload)

    def log_update_event(self, stage: str, from_version: str = "",
                         to_version: str = "", ok=None, detail: str = "") -> None:
        """Fire-and-forget: record an auto-update outcome to the update_events
        table so update success/failure can be monitored across the whole fleet
        (which devices update vs. get stuck). Best-effort — a missing table, RLS
        block, or outage is swallowed and never affects the update itself.

        stage ∈ {"download_start","download_ok","download_fail","swap_started",
                 "manual_fallback_browser","announced"}.
        """
        # An update report is a diagnostics report: the Send Diagnostics
        # switch stops it, and its free text is scrubbed like error text
        # (a failed download names a path under the Windows user folder).
        if not self._enabled or not self._diagnostics_enabled:
            return
        owner = self._user_id
        payload = {
            "stage": stage,
            "from_version": from_version,
            "to_version": to_version,
            "ok": ok,
            "detail": telemetry_scrub.scrub_log_text(str(detail or ""))[:500],
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        if owner and owner != "local":
            payload["user_id"] = owner

        def _insert():
            try:
                if not self._diagnostics_enabled or self._user_id != owner:
                    print("[Supabase] update_event discarded: diagnostics or account changed.")
                    return
                # returning=minimal: the default reads the row back, which
                # needs SELECT, and clients only have INSERT on update_events
                # (every report was refused with 401/403 until v1.8.10).
                from postgrest.types import ReturnMethod
                self._get_client().table("update_events").insert(
                    payload, returning=ReturnMethod.minimal).execute()
                print(f"[Supabase] update_event: {stage} ok={ok}")
            except Exception as e:
                print(f"[Supabase] update_event log failed (non-fatal): {e}")

        threading.Thread(target=_insert, daemon=True,
                         name="supabase-update-log").start()

    def log_error_event(self, event_type: str, detail=None, app_name: str = "",
                        app_exe: str = "", window_class: str = "",
                        app_version: str = "",
                        transcription_created_at: str = "") -> None:
        """Fire-and-forget: record a client-side reliability failure to the
        error_events table — a transcription that never landed in the target
        app, a silent mic, an evidence-based mic switch, an empty result. This
        feeds the super-admin error log so failures across the fleet are
        visible instead of dying in a console nobody sees. Best-effort — a
        missing table, RLS block, or outage is swallowed.

        event_type ∈ {"inject_failed","inject_false_success","mic_silent",
                      "mic_switched","transcribe_empty","memory_pressure"}.
        detail: dict → stored as jsonb; anything else → {"message": str}.
        transcription_created_at links the event to its transcriptions row.
        """
        if not self._enabled or not self._diagnostics_enabled:
            return
        owner = self._user_id
        if not owner or owner == "local":
            # Only signed-in people may write error_events, so a report sent
            # while signed out was refused by the database every time. It stays
            # in echo.log; a crash is kept by crash_watch and sent once signed in.
            print(f"[Supabase] error_event {event_type} not sent: signed out.")
            return
        payload = {
            "event_type": event_type,
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        if isinstance(detail, dict):
            payload["detail"] = detail
        elif detail:
            payload["detail"] = {"message": str(detail)[:500]}
        if app_name:
            payload["app_name"] = app_name
        if app_exe:
            payload["app_exe"] = app_exe
        if window_class:
            payload["window_class"] = window_class
        if app_version:
            payload["app_version"] = app_version
        if transcription_created_at:
            payload["transcription_created_at"] = transcription_created_at
        payload["user_id"] = owner
        payload = telemetry_scrub.scrub_event(payload)

        def _insert():
            try:
                if not self._diagnostics_enabled or self._user_id != owner:
                    print("[Supabase] error_event discarded: diagnostics or account changed.")
                    return
                # returning=minimal: the default reads the row back, which
                # needs SELECT, and clients only have INSERT on error_events
                # (every report was refused with 401/403 until v1.8.10).
                from postgrest.types import ReturnMethod
                self._get_client().table("error_events").insert(
                    payload, returning=ReturnMethod.minimal).execute()
                print(f"[Supabase] error_event: {event_type}")
            except Exception as e:
                print(f"[Supabase] error_event log failed (non-fatal): {e}")

        threading.Thread(target=_insert, daemon=True,
                         name="supabase-error-log").start()

    def insert_error_event_now(self, event_type: str, detail: dict,
                               app_version: str = "") -> bool:
        """Blocking insert for reports that must not be lost. False while
        signed out or on any failure, so the caller keeps the report."""
        if not self._enabled or not self._user_id or self._user_id == "local":
            return False
        if not self._diagnostics_enabled:
            # Switched off: the report is dropped on purpose, so the caller
            # must not keep it for a retry either.
            print(f"[Supabase] error_event {event_type} not sent: diagnostics off.")
            return True
        payload = {
            "event_type": event_type,
            "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "detail": detail,
            "user_id": self._user_id,
        }
        if app_version:
            payload["app_version"] = app_version
        payload = telemetry_scrub.scrub_event(payload)
        try:
            from postgrest.types import ReturnMethod
            self._get_client().table("error_events").insert(
                payload, returning=ReturnMethod.minimal).execute()
            print(f"[Supabase] error_event: {event_type}")
            return True
        except Exception as e:
            print(f"[Supabase] error_event {event_type} kept for retry: {e}")
            return False

    # ------------------------------------------------------------------
    # Feedback reports (History → flag)
    # ------------------------------------------------------------------

    @property
    def can_send_feedback(self) -> bool:
        """A report needs a signed-in account: RLS only accepts your own rows."""
        return bool(self._enabled and self._user_id
                    and self._user_id != "local")

    def local_meta(self, created_at: str) -> dict:
        """Engine/model/language/app_version stamped on the LOCAL record with
        this created_at, or {} for rows from before the stamp existed (or from
        another machine). Read straight from history.json so a remote merge
        that dropped the extra keys cannot hide them."""
        if not created_at:
            return {}
        try:
            path = _local_history_path()
            with _local_history_lock:
                if not os.path.exists(path):
                    return {}
                with open(path, "r", encoding="utf-8") as f:
                    entries = json.load(f)
        except Exception:
            return {}
        for e in entries if isinstance(entries, list) else []:
            if isinstance(e, dict) and e.get("created_at") == created_at:
                return {k: e[k] for k in _META_KEYS if e.get(k)}
        return {}

    def send_feedback(self, report: dict, wav_path: Optional[str] = None,
                      on_done: Optional[Callable[[bool], None]] = None, *,
                      user_id=_CURRENT_USER) -> None:
        """Fire-and-forget: file a transcription feedback report.

        The recording is uploaded ONLY when the caller passes wav_path, which
        it does only when the user ticked "Include the recording" on a report
        they chose to send; it is the one way dictation audio leaves the
        machine. An upload failure still files the report without audio.
        on_done(ok) is called from the worker thread with whether the ROW
        landed."""
        payload = {k: v for k, v in dict(report).items()
                   if v not in (None, "") or k in ("transcribed_text", "expected_text")}
        owner = self._user_id if user_id is _CURRENT_USER else user_id
        user_id = owner if self.can_send_feedback and owner == self._user_id else None

        def _work():
            ok = False
            try:
                if not user_id:
                    raise RuntimeError("not signed in")
                if self._user_id != user_id:
                    raise RuntimeError("account changed")
                client = self._get_client()
                payload["user_id"] = user_id
                if wav_path:
                    try:
                        if os.path.getsize(wav_path) > _FEEDBACK_AUDIO_MAX:
                            raise ValueError("recording too large")
                        import uuid
                        obj = f"{user_id}/{uuid.uuid4().hex}.wav"
                        with open(wav_path, "rb") as f:
                            data = f.read()
                        client.storage.from_(_FEEDBACK_BUCKET).upload(
                            obj, data, {"content-type": "audio/wav"})
                        payload["audio_path"] = obj
                    except Exception as e:
                        print(f"[Feedback] audio upload failed "
                              f"(filing without it): {e}")
                # returning=minimal is load-bearing: the default asks PostgREST
                # to read the new row back, which needs SELECT, and only the
                # super admin has SELECT on this table, so every other user's
                # report would be refused by RLS.
                from postgrest.types import ReturnMethod
                client.table(_FEEDBACK_TABLE).insert(
                    payload, returning=ReturnMethod.minimal).execute()
                ok = True
                print("[Feedback] report sent")
            except Exception as e:
                print(f"[Feedback] send failed: {e}")
            if on_done is not None:
                try:
                    on_done(ok)
                except Exception:
                    pass

        threading.Thread(target=_work, daemon=True,
                         name="supabase-feedback").start()

    # ------------------------------------------------------------------
    # Custom vocabulary / snippets sync
    # ------------------------------------------------------------------

    _LIBRARY_TABLES = {"vocabulary": "user_vocabulary",
                       "snippets": "user_snippets"}

    def push_library(self, kind: str, entries, *, user_id=_CURRENT_USER) -> bool:
        """Upsert this account's entries, tombstones included.

        Blocking (callers already run it on a background thread) and entirely
        best-effort. The local copy in config.json is the source of truth at
        dictation time, so a missing table, an RLS block or an outage costs the
        user nothing — which matters here because this project has shipped
        migrations that were never applied to the live project.
        """
        owner = self._user_id if user_id is _CURRENT_USER else user_id
        table = self._LIBRARY_TABLES.get(kind)
        if not table or not self.library_active or not entries:
            return False
        if not owner or owner == "local" or owner != self._user_id:
            return False
        rows = []
        for e in entries:
            if not isinstance(e, dict) or not e.get("id"):
                continue
            row = {
                "id": e["id"],
                "user_id": owner,
                "updated_at": e.get("updated_at"),
                "deleted": bool(e.get("deleted")),
            }
            if kind == "vocabulary":
                row["term"] = e.get("term") or ""
                row["sounds_like"] = list(e.get("sounds_like") or [])
            else:
                row["name"] = e.get("name") or ""
                row["trigger"] = e.get("trigger") or ""
                row["body"] = e.get("body") or ""
            rows.append(row)
        if not rows:
            return False
        try:
            self._get_client().table(table).upsert(rows).execute()
            print(f"[Supabase] {table}: pushed {len(rows)} row(s)")
            return True
        except Exception as e:
            print(f"[Supabase] {table} push failed (non-fatal): {e}")
            return False

    def fetch_library(self, kind: str, *, strict: bool = False):
        """This account's entries from Supabase, tombstones included so a
        delete made on another machine survives the merge. [] on any failure,
        which is indistinguishable from "nothing synced yet" and is exactly
        how it should behave. `strict` returns None instead, for the caller
        that must not push over an account it could not read."""
        failed = None if strict else []
        table = self._LIBRARY_TABLES.get(kind)
        if not table or not self.library_active:
            return failed
        if not self._user_id or self._user_id == "local":
            return failed
        try:
            rows = (self._get_client().table(table).select("*")
                    .eq("user_id", self._user_id).execute().data or [])
        except Exception as e:
            print(f"[Supabase] {table} fetch failed (non-fatal): {e}")
            return failed
        out = []
        for r in rows:
            entry = {
                "id": r.get("id"),
                "updated_at": r.get("updated_at") or "",
                "deleted": bool(r.get("deleted")),
            }
            if kind == "vocabulary":
                entry["term"] = r.get("term") or ""
                entry["sounds_like"] = list(r.get("sounds_like") or [])
            else:
                entry["name"] = r.get("name") or ""
                entry["trigger"] = r.get("trigger") or ""
                entry["body"] = r.get("body") or ""
            if entry["id"]:
                out.append(entry)
        return out

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def fetch_app_setting(self, key: str) -> str:
        """Fetch a single value from the app_settings table (synchronous, 8 s timeout)."""
        if not self._enabled:
            return ""
        result: list = [""]
        def _fetch():
            try:
                r = (self._get_client()
                     .table("app_settings")
                     .select("value")
                     .eq("key", key)
                     .limit(1)
                     .execute())
                if r.data:
                    result[0] = r.data[0].get("value", "")
            except Exception as e:
                print(f"[Supabase] fetch_app_setting({key!r}) failed: {e}")
        t = threading.Thread(target=_fetch, daemon=True)
        t.start()
        t.join(timeout=8.0)
        return result[0]

    def fetch_user_display_name(self) -> str:
        """The signed-in user's name from their org membership (FTC Contacts
        shares this Supabase project, so it's the same account the CRM knows them
        by). The shared `handle_new_user` trigger writes the signup name onto
        `org_members.display_name`; `sender_name` is the CRM's outreach name and
        is the fallback. Used to sign off Email refinements. Best-effort: returns
        "" when signed out, offline, or the row/column isn't there. Called from a
        background thread, so this blocks inline. RLS scopes rows to the user."""
        if not self._enabled or not self._user_id or self._user_id == "local":
            return ""
        try:
            r = (self._get_client()
                 .table("org_members")
                 .select("display_name,sender_name")
                 .eq("user_id", self._user_id)
                 # Someone in two companies gets their first one, every time.
                 .order("created_at")
                 .order("org_id")
                 .limit(1)
                 .execute())
            if r.data:
                row = r.data[0]
                return ((row.get("display_name") or row.get("sender_name") or "")
                        .strip())
        except Exception as exc:
            print(f"[Supabase] fetch_user_display_name failed (non-fatal): {exc}")
        return ""

    def fetch_contact_vocab(self, limit: int = 500) -> list:
        """Contact and company names from the estate CRM (FTC Contacts shares
        this Supabase project) — used as speech-recognition hotwords so the
        names the user actually dictates are recognised. Best-effort: returns
        [] when signed out, offline, or the table/columns aren't there. RLS
        scopes rows to the signed-in user."""
        if not self._enabled or not self._user_id or self._user_id == "local":
            return []
        # The people and companies this user actually deals with, ranked by
        # their own recent CRM activity, plus colleagues (echo_vocab_terms,
        # supabase/vocab_terms.sql). The plain contacts read below took the
        # first rows RLS returned, which for a team with scraped lead lists
        # was 150 US forklift dealers and none of the names they dictate.
        try:
            rows = (self._get_client().rpc("echo_vocab_terms", {"p_limit": 150})
                    .execute().data or [])
            ranked = [" ".join((r.get("term") or "").split()) for r in rows]
            ranked = [t for t in ranked if len(t) >= 3]
            if ranked:
                return ranked[:150]
        except Exception as exc:
            print(f"[Supabase] Ranked vocabulary unavailable, using contacts "
                  f"(non-fatal): {exc}")
        shapes = ("first_name,last_name,company",
                  "first_name,last_name,company_name",
                  "name,company",
                  "full_name,company")
        rows = []
        for cols in shapes:
            try:
                rows = (self._get_client().table("contacts").select(cols)
                        .limit(limit).execute().data or [])
                break
            except Exception as exc:
                if not _is_missing_column_error(exc):
                    return []
        terms = []
        seen = set()
        for r in rows:
            first = (r.get("first_name") or "").strip()
            last = (r.get("last_name") or "").strip()
            full = " ".join(p for p in (first, last) if p) \
                or (r.get("name") or r.get("full_name") or "").strip()
            company = (r.get("company") or r.get("company_name") or "").strip()
            for term in (full, company):
                t = " ".join(term.split())
                if len(t) >= 3 and t.lower() not in seen:
                    seen.add(t.lower())
                    terms.append(t)
        return terms[:150]

    def set_app_setting(self, key: str, value: str) -> None:
        """Fire-and-forget upsert into app_settings. RLS only grants writes to
        the super-admin account, so this is a silent no-op for everyone else."""
        if not self._enabled:
            return

        def _upsert():
            try:
                (self._get_client()
                 .table("app_settings")
                 .upsert({"key": key, "value": value})
                 .execute())
                print(f"[Supabase] app_setting saved: {key}")
            except Exception as e:
                print(f"[Supabase] set_app_setting({key!r}) failed (non-fatal): {e}")

        threading.Thread(target=_upsert, daemon=True,
                         name="app-setting-save").start()

    # ------------------------------------------------------------------
    # Local-first history cache / refresh listeners
    # ------------------------------------------------------------------

    def _history_owner(self, user_id=_CURRENT_USER) -> Optional[str]:
        value = self._user_id if user_id is _CURRENT_USER else user_id
        return value if value and value != "local" else None

    def add_history_listener(self, callback: Callable[[list], None], *,
                             replay: bool = False, limit: int = 100) -> None:
        """Subscribe to refreshed history snapshots.

        Callbacks run on the worker that changed the cache; tkinter consumers
        must marshal the snapshot through ``root.after``. ``replay`` emits the
        current local/in-memory snapshot immediately.
        """
        with self._history_lock:
            self._history_listeners.add(callback)
        if replay:
            callback(self.get_cached_history(limit))

    def remove_history_listener(self, callback: Callable[[list], None]) -> None:
        with self._history_lock:
            self._history_listeners.discard(callback)

    def get_cached_history(self, limit: int = 30) -> list:
        """Return an account-scoped local/in-memory snapshot without networking."""
        return self._cached_history_for_owner(self._history_owner(), limit)

    def _cached_history_for_owner(self, owner: Optional[str], limit: int) -> list:
        """Read disk once per account, then serve the maintained memory cache."""
        with self._history_lock:
            if owner in self._history_cache:
                return [dict(r) for r in self._history_cache[owner][:limit]]
        local = self._local_snapshot(owner, max(200, limit))
        self._store_history(owner, local, notify=False)
        return [dict(r) for r in local[:limit]]

    def fetch_history(self, limit: int = 30) -> list:
        """Return local/cached history immediately and refresh remote in flight.

        A listener receives the merged remote result. This keeps tab navigation
        independent of network latency while preserving remote-only records.
        """
        items = self.get_cached_history(limit)
        self._flush_deletions_soon()
        self.refresh_history_async(limit=max(200, limit))
        return items

    def refresh_history_async(self, limit: int = 200) -> None:
        owner = self._history_owner()
        if not self._enabled or not self._sync_enabled or owner is None:
            return
        with self._history_lock:
            if owner in self._history_refreshing:
                return
            self._history_refreshing.add(owner)

        def _worker() -> None:
            try:
                self.refresh_history(limit=limit, user_id=owner)
            finally:
                with self._history_lock:
                    self._history_refreshing.discard(owner)

        threading.Thread(target=_worker, daemon=True,
                         name="history-refresh").start()

    def refresh_history(self, limit: int = 200, *, user_id=_CURRENT_USER) -> list:
        """Synchronously refresh one account; normally use ``fetch_history``."""
        owner = self._history_owner(user_id)
        if not self._enabled or not self._sync_enabled or owner is None:
            return self._cached_history_for_owner(owner, limit)

        remote, error = self._fetch_remote_history(owner, limit)
        if error is not None:
            print(f"[Supabase] Fetch history failed: {error} - keeping local cache")
            local = self._local_snapshot(owner, max(200, limit))
            with self._history_lock:
                cached = [dict(r) for r in self._history_cache.get(owner, [])]
            merged = self._merge_history(cached, local, max(200, limit))
            return [dict(r) for r in merged[:limit]]

        local = self._fetch_local(max(200, limit), user_id=owner)
        merged = self._filter_tombstoned(
            self._merge_history(remote, local, max(200, limit)), owner)
        self._store_history(owner, merged, notify=True)
        return [dict(r) for r in merged[:limit]]

    def _fetch_remote_history(self, owner: str, limit: int) -> tuple[list, object]:
        with self._history_lock:
            cached_cols = self._history_select_cols
        shapes = (cached_cols,) if cached_cols else _HISTORY_SELECT_SHAPES
        error = None
        for cols in shapes:
            try:
                q = (
                    self._get_client()
                    .table(_TABLE)
                    .select(cols)
                    .eq("user_id", owner)
                    .order("created_at", desc=True)
                    .limit(limit)
                )
                rows = q.execute().data or []
                with self._history_lock:
                    self._history_select_cols = cols
                    self._app_columns_supported = (
                        "app_name" in cols and "app_exe" in cols)
                return [dict(r) for r in rows], None
            except Exception as exc:
                error = exc
                # A connection/RLS/server failure is not schema evidence. Stop
                # instead of issuing more guaranteed-failing select shapes or
                # downgrading metadata capability for the rest of the process.
                if not _is_missing_column_error(exc):
                    return [], exc
        return [], error

    @staticmethod
    def _parse_history_time(record: dict):
        try:
            dt = datetime.datetime.fromisoformat(
                (record.get("created_at") or "").replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt
        except Exception:
            return None

    @classmethod
    def _same_history_event(cls, left: dict, right: dict) -> bool:
        """Conservative legacy identity: exact text and exact/near timestamp.

        New rows share the exact same timestamp. The ten-second tolerance exists
        only for already-shipped builds that called ``now()`` twice; no semantic
        or nearest-neighbour guessing is performed.
        """
        if left.get("transcribed_text") != right.get("transcribed_text"):
            return False
        lraw = left.get("created_at") or ""
        rraw = right.get("created_at") or ""
        if lraw and lraw == rraw:
            return True
        lt, rt = cls._parse_history_time(left), cls._parse_history_time(right)
        return bool(lt and rt and abs((lt - rt).total_seconds()) <= 10)

    def _enrich_from_local(self, remote: list, local: Optional[list] = None) -> list:
        """Fill each missing app field from an exact local event match only."""
        rows = [dict(r) for r in remote]
        if all(r.get("app_name") and r.get("app_exe") for r in rows):
            return rows
        if local is None:
            local = self._fetch_local(200)
        for row in rows:
            need_name = not row.get("app_name")
            need_exe = not row.get("app_exe")
            if not need_name and not need_exe:
                continue
            for candidate in local:
                if not self._same_history_event(row, candidate):
                    continue
                if need_name and candidate.get("app_name"):
                    row["app_name"] = candidate["app_name"]
                    need_name = False
                if need_exe and candidate.get("app_exe"):
                    row["app_exe"] = candidate["app_exe"]
                    need_exe = False
                if not need_name and not need_exe:
                    break
        return rows

    def _merge_history(self, remote: list, local: list, limit: int) -> list:
        rows = self._enrich_from_local(remote, local)
        used_local: set[int] = set()
        for row in rows:
            for index, candidate in enumerate(local):
                if index not in used_local and self._same_history_event(row, candidate):
                    used_local.add(index)
                    break
        rows.extend(dict(row) for index, row in enumerate(local)
                    if index not in used_local)

        def _sort_key(row):
            dt = self._parse_history_time(row)
            return dt.timestamp() if dt else float("-inf")

        rows.sort(key=_sort_key, reverse=True)
        return rows[:limit]

    def _local_snapshot(self, owner: Optional[str], limit: int) -> list:
        return self._filter_tombstoned(
            self._fetch_local(limit, user_id=owner), owner)

    def _store_history(self, owner: Optional[str], items: list, *,
                       notify: bool) -> None:
        snapshot = [dict(r) for r in items]
        with self._history_lock:
            changed = self._history_cache.get(owner) != snapshot
            self._history_cache[owner] = snapshot
            listeners = tuple(self._history_listeners) if changed and notify else ()
        # Never emit an old account's slow response into the current account UI.
        if owner != self._history_owner():
            return
        for callback in listeners:
            try:
                callback([dict(r) for r in snapshot])
            except Exception as exc:
                print(f"[History] Listener failed: {exc}")

    def _publish_history(self, owner: Optional[str], items: list) -> None:
        self._store_history(
            owner, self._filter_tombstoned(items, owner), notify=True)

    def _remember_local_record(self, owner: Optional[str], record: dict) -> None:
        with self._history_lock:
            initialized = owner in self._history_cache
            cached = [dict(r) for r in self._history_cache.get(owner, [])]
        # Once primed, the cache is maintained by log/delete/clear operations;
        # adding one record should not re-read and re-parse the whole JSON file.
        local = [record] if initialized else self._local_snapshot(owner, 200)
        merged = self._merge_history(cached, local, 200)
        self._publish_history(owner, merged)

    def clear_history(self) -> bool:
        """Delete all of this account's history up to now: gone from this PC
        at once, and (Cloud Sync on) from the cloud and every other PC, which
        never upload it again. With Cloud Sync off the cutoff waits here and
        goes up when it is turned on."""
        owner = self._history_owner()
        # Drop exactly this owner's clips (a shared machine keeps other
        # accounts').
        try:
            import audio_store
            with self._history_lock:
                rows = [dict(r) for r in self._history_cache.get(owner, [])]
            rows += self._fetch_local(200, user_id=owner)
            for row in rows:
                audio_store.delete_for(row.get("created_at") or "")
        except Exception as e:
            print(f"[LocalHistory] Clearing recordings failed: {e}")
        local_ok = self._clear_local(owner)
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._add_tombstone(_new_stone(owner, "before", now))
        self._erase_orphan_clips(owner)
        self._publish_history(owner, [])
        self._flush_deletions_soon()
        return local_ok or True

    def delete_transcription(self, item: dict) -> bool:
        """Delete one transcription: gone from this PC at once, and (Cloud
        Sync on) from the cloud and every other PC, which never upload it
        again. With Cloud Sync off the delete waits here and goes up when it
        is turned on."""
        text = item.get("transcribed_text") or ""
        created = item.get("created_at") or ""
        try:
            import audio_store
            audio_store.delete_for(created)
        except Exception:
            pass
        owner = self._history_owner()
        stone = None
        if created:
            stone = _new_stone(owner, "row", created,
                               text_sha256(text) if text else None)
            self._add_tombstone(stone)
        # Remove from the local history file too: every copy the stone
        # matches (a row read back from the cloud writes its time differently).
        gone = StoneIndex([stone]) if stone else None

        def _is_it(e: dict) -> bool:
            if gone is not None and gone.hides(e):
                return True
            return (e.get("transcribed_text") == text
                    and e.get("created_at") == created)

        removed = []
        try:
            path = _local_history_path()
            with _local_history_lock:
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as f:
                        entries = json.load(f)
                    keep = []
                    for e in entries:
                        mine = ((e.get("user_id") == owner) if owner
                                else not e.get("user_id"))
                        (removed if mine and _is_it(e) else keep).append(e)
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(keep, f, ensure_ascii=False)
        except Exception as e:
            print(f"[LocalHistory] Delete failed: {e}")
        self._pin_exact_stones(owner, removed)
        with self._history_lock:
            cached = [dict(row) for row in self._history_cache.get(owner, [])]
        cached = [row for row in cached
                  if not ((item.get("id") is not None
                           and row.get("id") == item.get("id"))
                          or _is_it(row))]
        self._publish_history(owner, cached)
        self._flush_deletions_soon()
        return True

    def update_transcription(self, item: dict, new_text: str,
                             heard: Optional[str] = None) -> bool:
        """Replace one row's text (history "Retry transcription"). created_at
        is deliberately untouched — it is the row's identity and the key of
        its stored audio clip. Remote update is fire-and-forget.
        `heard` is passed only for a correction made by hand (Fix words): the
        text before it, kept locally beside the correction (_note_heard)."""
        old_text = item.get("transcribed_text") or ""
        created = item.get("created_at") or ""
        row_id = item.get("id")
        owner = self._history_owner()
        if not new_text or (new_text == old_text and not item.get("refined_text")):
            return False

        def _matches(row: dict) -> bool:
            if row_id is not None and row.get("id") == row_id:
                return True
            return (row.get("transcribed_text") == old_text
                    and row.get("created_at") == created)

        # Local file
        try:
            path = _local_history_path()
            with _local_history_lock:
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as f:
                        entries = json.load(f) or []
                    for e in entries:
                        same_owner = ((e.get("user_id") == owner) if owner
                                      else not e.get("user_id"))
                        if same_owner and _matches(e):
                            _note_heard(e, heard, new_text)
                            e["transcribed_text"] = new_text
                            e.pop("refined_text", None)
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(entries, f, ensure_ascii=False)
        except Exception as e:
            print(f"[LocalHistory] Update failed: {e}")

        # In-memory cache + listeners (UI re-renders off this publish)
        with self._history_lock:
            cached = [dict(r) for r in self._history_cache.get(owner, [])]
        for row in cached:
            if _matches(row):
                _note_heard(row, heard, new_text)
                row["transcribed_text"] = new_text
                row.pop("refined_text", None)
        self._publish_history(owner, cached)

        # Remote
        if self._enabled and self._sync_enabled and owner:
            def _update():
                try:
                    q = (self._get_client().table(_TABLE)
                         .update({"transcribed_text": new_text,
                                  "refined_text": None})
                         .eq("user_id", owner))
                    if row_id is not None:
                        q = q.eq("id", row_id)
                    else:
                        q = (q.eq("created_at", created)
                              .eq("transcribed_text", old_text))
                    q.execute()
                except Exception as e:
                    print(f"[Supabase] Update failed (non-fatal): {e}")

            threading.Thread(target=_update, daemon=True,
                             name="supabase-history-update").start()
        return True

    # ── Cloud Sync: settings/phrases, history backfill, recordings ────
    #
    # Blocking, called only from cloud_sync's background thread, and every
    # one returns a failure value instead of raising: a table or bucket that
    # is missing on the live project must cost the user a partial sync, never
    # a dictation.

    def _state_allowed(self, key: str) -> bool:
        """Learned phrases back up like vocabulary and snippets. Settings (and
        anything else in echo_user_state) wait for the Cloud Sync switch."""
        if key in LIBRARY_STATE_KEYS:
            return self.library_active
        return self.sync_active

    def fetch_state(self, key: str):
        """(data, ok). data is None when this account has no row yet; ok is
        False when the fetch itself failed (so the caller must not overwrite
        what it cannot see)."""
        owner = self._history_owner()
        if not self._state_allowed(key):
            return None, False
        try:
            rows = (self._get_client().table(_STATE_TABLE)
                    .select("data").eq("user_id", owner).eq("key", key)
                    .limit(1).execute().data or [])
            return (rows[0].get("data") if rows else None), True
        except Exception as e:
            print(f"[Sync] fetch {key} failed (non-fatal): {e}")
            return None, False

    def push_state(self, key: str, data: dict) -> bool:
        owner = self._history_owner()
        if not self._state_allowed(key):
            return False
        try:
            self._get_client().table(_STATE_TABLE).upsert(
                {"user_id": owner, "key": key, "data": data,
                 "updated_at": datetime.datetime.now(
                     datetime.timezone.utc).isoformat()},
                on_conflict="user_id,key").execute()
            return True
        except Exception as e:
            print(f"[Sync] push {key} failed (non-fatal): {e}")
            return False

    def remote_history_index(self):
        """Every (created_at, text) this account has in the cloud, paged, or
        None on failure. Only the two identity columns are read."""
        owner = self._history_owner()
        if not self.sync_active:
            return None
        out, page, start = [], 1000, 0
        try:
            while True:
                rows = (self._get_client().table(_TABLE)
                        .select("created_at, transcribed_text")
                        .eq("user_id", owner)
                        .order("created_at", desc=True)
                        .range(start, start + page - 1)
                        .execute().data or [])
                out.extend(rows)
                if len(rows) < page:
                    return out
                start += page
        except Exception as e:
            print(f"[Sync] history index failed (non-fatal): {e}")
            return None

    def upload_history_rows(self, rows: list) -> int:
        """Insert local rows the cloud does not have yet. Returns how many
        landed. The same shape log_transcription sends."""
        owner = self._history_owner()
        if not self.sync_active or not rows:
            return 0
        payload = []
        for r in rows:
            p = {"transcribed_text": r.get("transcribed_text") or "",
                 "created_at": r.get("created_at"), "user_id": owner}
            if r.get("app_name") and self._app_columns_supported is not False:
                p["app_name"] = r["app_name"]
            if r.get("app_exe") and self._app_columns_supported is not False:
                p["app_exe"] = r["app_exe"]
            if p["transcribed_text"] and p["created_at"]:
                payload.append(p)
        done = 0
        for i in range(0, len(payload), 200):
            batch = payload[i:i + 200]
            try:
                self._get_client().table(_TABLE).insert(batch).execute()
                done += len(batch)
            except Exception as e:
                if _is_missing_column_error(e, "app_name", "app_exe"):
                    stripped = [{k: v for k, v in p.items()
                                 if k not in ("app_name", "app_exe")}
                                for p in batch]
                    try:
                        self._get_client().table(_TABLE).insert(stripped).execute()
                        done += len(batch)
                        continue
                    except Exception as e2:
                        e = e2
                print(f"[Sync] history upload failed (non-fatal): {e}")
                break
        return done

    def owned_local_history(self, limit: int = 200) -> list:
        """This account's rows in history.json (never untagged ones: a legacy
        row is not assigned to whoever happens to sign in)."""
        owner = self._history_owner()
        if owner is None:
            return []
        return self._local_snapshot(owner, limit)

    def fetch_remote_history_rows(self, limit: int = 200) -> list:
        owner = self._history_owner()
        if not self.sync_active:
            return []
        rows, error = self._fetch_remote_history(owner, limit)
        return [] if error is not None else rows

    def persist_history_rows(self, rows: list) -> int:
        """Write cloud rows into history.json for this account, so a new PC
        really holds the history (offline too), not only a view of it.
        Deleted (tombstoned) rows and rows already present are skipped."""
        owner = self._history_owner()
        if owner is None or not rows:
            return 0
        rows = self._filter_tombstoned([dict(r) for r in rows], owner)
        added = 0
        try:
            path = _local_history_path()
            with _local_history_lock:
                entries = []
                if os.path.exists(path):
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            entries = json.load(f) or []
                    except Exception:
                        entries = []
                mine = [e for e in entries if e.get("user_id") == owner]
                for r in rows:
                    if any(self._same_history_event(r, e) for e in mine):
                        continue
                    rec = {"transcribed_text": r.get("transcribed_text") or "",
                           "created_at": r.get("created_at") or "",
                           "app_name": r.get("app_name") or "",
                           "app_exe": r.get("app_exe") or "",
                           "user_id": owner}
                    if not rec["transcribed_text"] or not rec["created_at"]:
                        continue
                    entries.append(rec)
                    mine.append(rec)
                    added += 1
                if added:
                    entries.sort(key=lambda e: (self._parse_history_time(e)
                                                or datetime.datetime.min.replace(
                                                    tzinfo=datetime.timezone.utc)),
                                 reverse=True)
                    entries = entries[:200]
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(entries, f, ensure_ascii=False)
        except Exception as e:
            print(f"[Sync] history save failed (non-fatal): {e}")
            return 0
        if added:
            with self._history_lock:
                self._history_cache.pop(owner, None)
            self._publish_history(owner, self._local_snapshot(owner, 200))
        return added

    def list_synced_audio(self):
        """Canonical keys of this account's recordings in the cloud, or None
        on failure."""
        owner = self._history_owner()
        if not self.sync_active:
            return None
        keys, start, page = set(), 0, 1000
        try:
            bucket = self._get_client().storage.from_(_SYNC_BUCKET)
            while True:
                items = bucket.list(owner, {"limit": page, "offset": start}) or []
                for it in items:
                    name = (it.get("name") or "") if isinstance(it, dict) else ""
                    if name.endswith(".wav"):
                        keys.add(name[:-4])
                if len(items) < page:
                    return keys
                start += page
        except Exception as e:
            print(f"[Sync] audio list failed (non-fatal): {e}")
            return None

    def upload_audio(self, key: str, path: str) -> bool:
        owner = self._history_owner()
        if not self.sync_active or not key:
            return False
        try:
            if os.path.getsize(path) > _SYNC_AUDIO_MAX:
                return False
            with open(path, "rb") as f:
                data = f.read()
            self._get_client().storage.from_(_SYNC_BUCKET).upload(
                f"{owner}/{key}.wav", data,
                {"content-type": "audio/wav", "upsert": "true"})
            return True
        except Exception as e:
            print(f"[Sync] audio upload failed (non-fatal): {e}")
            return False

    def download_audio(self, key: str, dest: str) -> bool:
        owner = self._history_owner()
        if not self.sync_active or not key:
            return False
        try:
            data = self._get_client().storage.from_(_SYNC_BUCKET).download(
                f"{owner}/{key}.wav")
            if not data:
                return False
            tmp = dest + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, dest)
            return True
        except Exception as e:
            print(f"[Sync] audio download failed (non-fatal): {e}")
            return False

    def _remove_audio(self, owner: str, keys) -> None:
        names = [f"{owner}/{k}.wav" for k in keys if k]
        if not names:
            return
        bucket = self._get_client().storage.from_(_SYNC_BUCKET)
        for i in range(0, len(names), 100):
            bucket.remove(names[i:i + 100])

    def delete_cloud_data(self) -> dict:
        """Delete everything personal Echo keeps for this account in the
        cloud: history, vocabulary, snippets, settings, learned phrases and
        synced recordings. Works whether or not Cloud Sync is on (it is how
        someone who turned it off cleans up). The daily usage counts in
        user_daily_stats are left alone on purpose: they hold no words, and
        BrightLink's Home dashboards read them. So are the deletion stones
        (echo_history_deletions): they hold no words, and they are what
        stops another PC uploading a deleted dictation again. Account
        deletion removes them. Returns {part: True/False};
        RLS refusing a delete does not raise, so each table is read back to
        confirm it is empty."""
        owner = self._history_owner()
        result = {}
        if not self._enabled or owner is None:
            return {"signed_in": False}
        client = self._get_client()
        for part, table in (("history", _TABLE),
                            ("settings", _STATE_TABLE)):
            try:
                q = client.table(table).delete().eq("user_id", owner)
                if table == _STATE_TABLE:
                    # Learned phrases are the always-on library backup.
                    q = q.neq("key", "phrases")
                q.execute()
                lq = (client.table(table).select("user_id")
                      .eq("user_id", owner))
                if table == _STATE_TABLE:
                    lq = lq.neq("key", "phrases")
                left = lq.limit(1).execute().data or []
                result[part] = not left
            except Exception as e:
                # A table that was never created holds nothing to delete.
                missing = ("does not exist" in str(e).lower()
                           or "42p01" in str(e).lower()
                           or "could not find the table" in str(e).lower())
                result[part] = missing
                if not missing:
                    print(f"[Sync] delete {table} failed: {e}")
        try:
            was = self._sync_enabled
            self._sync_enabled = True       # list/remove are sync-gated
            try:
                keys = self.list_synced_audio()
                if keys:
                    self._remove_audio(owner, keys)
                    keys = self.list_synced_audio()
                result["recordings"] = keys is not None and not keys
            finally:
                self._sync_enabled = was
        except Exception as e:
            print(f"[Sync] delete recordings failed: {e}")
            result["recordings"] = False
        return result

    # ── Tombstones (deleted history; see the notes at the top) ────────

    def _load_tombstones(self) -> list:
        """Every stone on this PC, upgraded to v2. A file still holding
        v1.8.9-or-earlier stones (with the deleted words) is rewritten
        without them the first time it is read."""
        with _local_history_lock:
            try:
                path = _tombstones_path()
                if not os.path.exists(path):
                    return []
                st = os.stat(path)
                sig = (path, st.st_mtime_ns, st.st_size)
                if _stones_cache.get("sig") == sig:
                    # Copies: callers flip "pending" on the stones they get.
                    return [dict(s) for s in _stones_cache["stones"]]
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f) or []
            except Exception as e:
                print(f"[Tombstones] Read failed: {e}")
                return []
            stones = [s for s in (_upgrade_stone(r) for r in raw) if s]
            if any(not isinstance(r, dict) or r.get("v") != 2 for r in raw):
                self._save_tombstones(stones)
            else:
                _stones_cache.update(sig=sig, stones=[dict(s) for s in stones])
            return stones

    def _save_tombstones(self, stones: list) -> bool:
        try:
            with _local_history_lock:
                _stones_cache.clear()
                with open(_tombstones_path(), "w", encoding="utf-8") as f:
                    json.dump(stones, f, ensure_ascii=False)
            return True
        except Exception as e:
            print(f"[Tombstones] Save failed: {e}")
            return False

    def _still_signed_in_as(self, owner: str) -> bool:
        """Delete traffic is only sent through the client of the account the
        stones belong to: a flush queued before an account switch must not
        run with the next account's session."""
        if self._history_owner() == owner:
            return True
        print("[Sync] account changed; deletes wait for their own account")
        return False

    def _add_tombstone(self, stone: dict) -> None:
        with _local_history_lock:
            stones = self._load_tombstones()
            ident = _stone_identity(stone)
            for s in stones:
                if (s.get("user_id") == stone.get("user_id")
                        and _stone_identity(s) == ident):
                    s["pending"] = s.get("pending") or stone.get("pending")
                    break
            else:
                stones.append(stone)
            self._save_tombstones(stones)

    def _stones_for(self, user_id=_CURRENT_USER) -> StoneIndex:
        # A stone only applies to the account that made it: a Clear by one
        # person must not blank another person's history on a shared PC.
        uid = self._history_owner(user_id)
        return StoneIndex(s for s in self._load_tombstones()
                          if s.get("user_id") == uid)

    def _filter_tombstoned(self, items: list, user_id=_CURRENT_USER) -> list:
        """Hide rows the user deleted (one by one or with Clear)."""
        if not items:
            return items
        stones = self._stones_for(user_id)
        if not stones:
            return items
        return [it for it in items if not stones.hides(it)]

    def tombstoned_audio_keys(self, keys) -> set:
        """The recording keys (audio_store.canonical_key) among `keys` that
        belong to deleted history, for this account."""
        stones = self._stones_for()
        return {k for k in keys or () if stones.hides_audio_key(k)}

    def remove_synced_audio(self, keys) -> bool:
        owner = self._history_owner()
        if not self.sync_active:
            return False
        try:
            self._remove_audio(owner, sorted(set(keys)))
            return True
        except Exception as e:
            print(f"[Sync] removing deleted recordings failed (non-fatal): {e}")
            return False

    def _flush_deletions_soon(self) -> None:
        if self.sync_active:
            threading.Thread(target=self.flush_deletions, daemon=True,
                             name="history-deletes").start()

    def flush_deletions(self) -> bool:
        """Send this account's pending deletes to the cloud. The RPC records
        each stone and deletes the matching rows in one go; then the
        recordings leave echo-sync-audio. A stone stops being pending only
        when both landed, so a failure is retried next time (both steps are
        idempotent). Blocking; True when nothing is left pending."""
        owner = self._history_owner()
        if not self.sync_active:
            return False
        with self._flush_lock:
            if not self._still_signed_in_as(owner):
                return False
            pending = [s for s in self._load_tombstones()
                       if s.get("user_id") == owner and s.get("pending")]
            if not pending:
                return True
            sendable = [s for s in pending if _parse_time(s.get("created_at"))]
            rows = [{"created_at": s["created_at"],
                     "text_sha256": s.get("text_sha256")}
                    for s in sendable if s.get("kind") == "row"]
            cutoffs = [s for s in sendable if s.get("kind") == "before"]
            latest = max(cutoffs, key=lambda s: _parse_time(s["created_at"]),
                         default=None)
            try:
                client = self._get_client()
                batches = [rows[i:i + _DELETE_BATCH]
                           for i in range(0, len(rows), _DELETE_BATCH)] or [[]]
                for i, batch in enumerate(batches):
                    if not self._still_signed_in_as(owner):
                        return False
                    client.rpc("echo_history_delete", {
                        "p_rows": batch,
                        "p_before": (latest["created_at"]
                                     if latest and i == 0 else None),
                    }).execute()
                keys = {s.get("audio_key") for s in sendable
                        if s.get("kind") == "row" and s.get("audio_key")}
                if not self._still_signed_in_as(owner):
                    return False
                if latest is not None:
                    listed = self.list_synced_audio()
                    if listed is None:
                        raise RuntimeError("could not list recordings")
                    cut = StoneIndex([latest])
                    keys |= {k for k in listed if cut.hides_audio_key(k)}
                self._remove_audio(owner, sorted(keys))
            except Exception as e:
                print(f"[Sync] sending deletes failed (will retry): {e}")
                return False
            sent = {_stone_identity(s) for s in pending}
            with _local_history_lock:
                stones = self._load_tombstones()
                for s in stones:
                    if s.get("user_id") == owner and _stone_identity(s) in sent:
                        s["pending"] = False
                self._save_tombstones(stones)
            print(f"[Sync] deletes sent: {len(rows)} row(s)"
                  + (", history cleared" if latest else ""))
            return True

    def _load_cursor(self, owner: str) -> int:
        try:
            with open(_deletions_cursor_path(), "r", encoding="utf-8") as f:
                return int((json.load(f) or {}).get(owner) or 0)
        except FileNotFoundError:
            return 0
        except Exception as e:
            print(f"[Tombstones] Cursor read failed (starting over): {e}")
            return 0

    def _save_cursor(self, owner: str, after_id: int) -> None:
        path = _deletions_cursor_path()
        try:
            with _local_history_lock:
                data = {}
                if os.path.exists(path):
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            data = json.load(f) or {}
                    except Exception:
                        data = {}
                data[owner] = int(after_id)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(data, f)
        except Exception as e:
            print(f"[Tombstones] Cursor save failed: {e}")

    def pull_deletions(self) -> bool:
        """Fetch the deletes this account made on its other PCs (keyset
        pages, so the 1,000-row PostgREST cap can never cut it short), add
        them to this PC's stones and erase the matching history and
        recordings here. Blocking; False when the fetch failed."""
        owner = self._history_owner()
        if not self.sync_active:
            return False
        cursor = self._load_cursor(owner)
        fetched, after = [], cursor
        try:
            client = self._get_client()
            while True:
                if not self._still_signed_in_as(owner):
                    return False
                page = client.rpc("echo_history_deletions_page", {
                    "p_after_id": after, "p_limit": _DELETE_BATCH,
                }).execute().data or []
                fetched.extend(page)
                if len(page) < _DELETE_BATCH:
                    break
                after = page[-1]["id"]
        except Exception as e:
            print(f"[Sync] fetching deletes failed (non-fatal): {e}")
            return False
        # The pages came from whoever is signed in now: they must be this
        # account's to be filed under it.
        if not self._still_signed_in_as(owner):
            return False

        if fetched:
            with _local_history_lock:
                stones = self._load_tombstones()
                mine = [s for s in stones if s.get("user_id") == owner]
                known_ids = {s.get("server_id") for s in mine}
                by_ident = {_stone_identity(s): s for s in mine}
                for r in fetched:
                    if r.get("id") in known_ids or not r.get("created_at"):
                        continue
                    stone = _new_stone(owner, r.get("kind") or "row",
                                       r["created_at"], r.get("text_sha256"),
                                       pending=False, server_id=r.get("id"),
                                       audio_key=r.get("audio_key") or "")
                    same = by_ident.get(_stone_identity(stone))
                    if same is not None:
                        same["server_id"] = r.get("id")
                    else:
                        stones.append(stone)
                        by_ident[_stone_identity(stone)] = stone
                if not self._save_tombstones(stones):
                    return False    # cursor stays put: re-fetched next time
            # Move the cursor only past stones well older than the newest
            # seen: one committed out of id order is then still re-read.
            times = [_parse_time(r.get("deleted_at")) for r in fetched]
            newest = max((t for t in times if t), default=None)
            if newest is not None:
                settle = newest - datetime.timedelta(seconds=_STONE_SETTLE_S)
                settled = [r["id"] for r, t in zip(fetched, times)
                           if t and t <= settle and r.get("id")]
                if settled and max(settled) > cursor:
                    self._save_cursor(owner, max(settled))
        self._erase_deleted_locally(owner)
        return True

    def _pin_exact_stones(self, owner: Optional[str], entries) -> None:
        """A local copy removed only by the 10 s rule (a build before v1.8
        gave it its own timestamp) also gets a stone at its exact time, and
        its clip here goes too. Its recording is stored under that time, so
        only such a stone removes it from the cloud and stops it coming back."""
        stones = self._stones_for(owner)
        for e in entries or ():
            t = _parse_time(e.get("created_at"))
            if t is None or t in stones.exact or (
                    stones.cutoff is not None and t <= stones.cutoff):
                continue
            try:
                import audio_store
                audio_store.delete_for(e["created_at"])
            except Exception as exc:
                print(f"[LocalHistory] Deleting a recording failed: {exc}")
            text = e.get("transcribed_text") or ""
            self._add_tombstone(_new_stone(
                owner, "row", e["created_at"], text_sha256(text) if text else None))

    def _erase_orphan_clips(self, owner: Optional[str]) -> int:
        """Recordings outlive their history rows here (audio keeps 400,
        history 200), so a deleted dictation's clip can be on disk with no
        row left to find it by. Remove every clip the stones cover that no
        history row on this PC still uses; a clip another account's history
        refers to is never touched."""
        stones = self._stones_for(owner)
        if not stones:
            return 0
        try:
            import audio_store
            folder = audio_store.audio_dir()
            names = os.listdir(folder)
            with _local_history_lock:
                path = _local_history_path()
                entries = []
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as f:
                        entries = json.load(f) or []
            used = {audio_store._key(e.get("created_at") or "") for e in entries}
            removed = 0
            for name in names:
                stem = name[:-4] if name.endswith(".wav") else ""
                if stem and stem not in used and stones.hides_audio_key(stem):
                    os.remove(os.path.join(folder, name))
                    removed += 1
            if removed:
                print(f"[Sync] recordings: erased {removed} deleted here")
            return removed
        except Exception as e:
            print(f"[LocalHistory] Erasing deleted recordings failed: {e}")
            return 0

    def _erase_deleted_locally(self, owner: str) -> int:
        """Remove this account's deleted rows from history.json, with their
        recordings, so a delete made on another PC really leaves this one."""
        stones = self._stones_for(owner)
        if not stones:
            return 0
        gone = []
        try:
            path = _local_history_path()
            with _local_history_lock:
                entries = []
                if os.path.exists(path):
                    with open(path, "r", encoding="utf-8") as f:
                        entries = json.load(f) or []
                keep = []
                for e in entries:
                    if e.get("user_id") == owner and stones.hides(e):
                        gone.append(e)
                    else:
                        keep.append(e)
                if gone:
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(keep, f, ensure_ascii=False)
        except Exception as e:
            print(f"[LocalHistory] Erasing deleted rows failed: {e}")
            return 0
        if gone:
            try:
                import audio_store
                for e in gone:
                    audio_store.delete_for(e.get("created_at") or "")
            except Exception as e:
                print(f"[LocalHistory] Erasing deleted recordings failed: {e}")
            self._pin_exact_stones(owner, gone)
            with self._history_lock:
                self._history_cache.pop(owner, None)
            self._publish_history(owner, self._local_snapshot(owner, 200))
            print(f"[Sync] history: erased {len(gone)} row(s) deleted on another PC")
        self._erase_orphan_clips(owner)
        return len(gone)

    def _clear_local(self, owner: Optional[str]) -> bool:
        try:
            path = _local_history_path()
            with _local_history_lock:
                if os.path.exists(path):
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            entries = json.load(f) or []
                    except Exception:
                        entries = []
                    if owner:
                        entries = [e for e in entries
                                   if e.get("user_id") != owner]
                    else:
                        entries = [e for e in entries if e.get("user_id")]
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(entries, f, ensure_ascii=False)
            return True
        except Exception as e:
            print(f"[LocalHistory] Clear failed: {e}")
            return False

    def _append_local(self, text: str, app_name: str = "",
                      app_exe: str = "", created_at: str = "",
                      user_id=_CURRENT_USER, meta: Optional[dict] = None) -> dict:
        owner = self._history_owner(user_id)
        record = {
            "transcribed_text": text,
            "created_at": created_at or datetime.datetime.now(
                datetime.timezone.utc).isoformat(),
            "app_name": app_name,
            "app_exe": app_exe,
        }
        for k in _META_KEYS:
            v = (meta or {}).get(k)
            if v:
                record[k] = str(v)
        if owner:
            record["user_id"] = owner
        try:
            path = _local_history_path()
            with _local_history_lock:
                entries = []
                if os.path.exists(path):
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            entries = json.load(f)
                    except Exception:
                        entries = []
                entries.insert(0, record)
                entries = entries[:200]
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(entries, f, ensure_ascii=False)
        except Exception as e:
            print(f"[LocalHistory] Write failed: {e}")
        return record

    def _fetch_local(self, limit: int = 30, user_id=_CURRENT_USER) -> list:
        try:
            path = _local_history_path()
            if not os.path.exists(path):
                return []
            with _local_history_lock:
                with open(path, "r", encoding="utf-8") as f:
                    entries = json.load(f)
            # Strict account separation: authenticated users see only their own
            # tagged rows. Untagged legacy rows remain available only offline;
            # assigning them to an arbitrary account would be a privacy leak on
            # a shared Windows profile.
            owner = self._history_owner(user_id)
            if owner:
                entries = [e for e in entries if e.get("user_id") == owner]
            else:
                entries = [e for e in entries if not e.get("user_id")]
            return entries[:limit]
        except Exception as e:
            print(f"[LocalHistory] Read failed: {e}")
            return []

    def _run(self, payload: dict) -> None:
        """Queue payload for background insert without spawning unbounded threads."""
        if not self._enabled:
            return
        self._ensure_worker()
        try:
            self._write_queue.put_nowait(payload)
        except Full:
            print("[Supabase] Log queue full, dropping oldest entry")
            try:
                _ = self._write_queue.get_nowait()
            except Exception:
                pass
            try:
                self._write_queue.put_nowait(payload)
            except Exception:
                print("[Supabase] Log drop persisted, queue saturated")

    def _ensure_worker(self) -> None:
        if self._worker_started:
            return
        with self._worker_lock:
            if self._worker_started:
                return
            threading.Thread(
                target=self._worker_loop, daemon=True, name="supabase-logger"
            ).start()
            self._worker_started = True

    def _worker_loop(self) -> None:
        while True:
            payload = self._write_queue.get()
            try:
                self._insert(payload)
            finally:
                self._write_queue.task_done()

    def _insert(self, payload: dict) -> None:
        # Checked again at send time. A dictation row is queued while Cloud
        # Sync is on, but it can wait here behind a slow insert while the
        # switch goes off or the account changes: it must not be uploaded
        # then, least of all through the next account's client.
        if (not self._sync_enabled
                or payload.get("user_id") != self._history_owner()):
            print("[Supabase] Queued history row dropped: Cloud Sync is off "
                  "or the account changed.")
            return
        has_app_fields = "app_name" in payload or "app_exe" in payload
        with self._history_lock:
            app_columns_supported = self._app_columns_supported
        if has_app_fields and app_columns_supported is False:
            payload = {k: v for k, v in payload.items()
                       if k not in ("app_name", "app_exe")}
            has_app_fields = False
        try:
            self._get_client().table(_TABLE).insert(payload).execute()
            print(f"[Supabase] Logged: {list(payload.keys())}")
            if has_app_fields:
                with self._history_lock:
                    self._app_columns_supported = True
        except Exception as e:
            # A legacy table may lack the app columns; preserve the record when
            # the server explicitly reports that schema, but not for outages.
            stripped = {k: v for k, v in payload.items()
                        if k not in ("app_name", "app_exe")}
            # Only a confirmed legacy-schema response warrants a metadata-free
            # retry. A timeout/5xx/RLS error must not disable app fields forever.
            if (stripped != payload
                    and _is_missing_column_error(e, "app_name", "app_exe")):
                try:
                    self._get_client().table(_TABLE).insert(stripped).execute()
                    with self._history_lock:
                        self._app_columns_supported = False
                    print(f"[Supabase] Logged (no app cols): {list(stripped.keys())}")
                    return
                except Exception as e2:
                    e = e2
            print(f"[Supabase] Log failed (non-fatal): {e}")
