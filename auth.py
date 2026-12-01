"""
Authentication manager for BrightLink Echo.
Handles sign-up, sign-in, session persistence, and token refresh via Supabase Auth.
Session tokens are encrypted on disk using Windows DPAPI so they are only readable
by the same Windows user account.
"""

import ctypes
import ctypes.wintypes
import json
import brand
import data_paths
import mfa
import os
import threading
import time
from typing import Optional

import runtime_log



# ---------------------------------------------------------------------------
# Windows DPAPI helpers — encrypt/decrypt bytes using the current user's key
# ---------------------------------------------------------------------------


class _BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


_CRYPTPROTECT_UI_FORBIDDEN = 0x01


def _dpapi_encrypt(plaintext: bytes) -> bytes:
    buf_in = _BLOB(
        len(plaintext),
        ctypes.cast(
            ctypes.create_string_buffer(plaintext), ctypes.POINTER(ctypes.c_char)
        ),
    )
    buf_out = _BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(buf_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(buf_out),
    ):
        raise OSError(f"CryptProtectData failed (error {ctypes.GetLastError()})")
    enc = bytes(ctypes.string_at(buf_out.pbData, buf_out.cbData))
    ctypes.windll.kernel32.LocalFree(buf_out.pbData)
    return enc


def _dpapi_decrypt(ciphertext: bytes) -> bytes:
    buf_in = _BLOB(
        len(ciphertext),
        ctypes.cast(
            ctypes.create_string_buffer(ciphertext), ctypes.POINTER(ctypes.c_char)
        ),
    )
    buf_out = _BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(buf_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(buf_out),
    ):
        raise OSError(f"CryptUnprotectData failed (error {ctypes.GetLastError()})")
    dec = bytes(ctypes.string_at(buf_out.pbData, buf_out.cbData))
    ctypes.windll.kernel32.LocalFree(buf_out.pbData)
    return dec


# ---------------------------------------------------------------------------
# Session file path
# ---------------------------------------------------------------------------


def _session_path() -> str:
    # Store in the roaming data folder so the session survives EXE reinstalls
    # or moves to a different folder.
    folder = data_paths.roaming_dir()
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, ".session")


def _last_email_path() -> str:
    """Plain-text file holding the last email that signed in — used only to
    prefill the login field. No password is ever stored here (the DPAPI
    session file handles credentials / auto-login)."""
    folder = data_paths.roaming_dir()
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "last-email.txt")


def _read_last_email() -> str:
    # Prefer this app's own remembered email; fall back to a shared FTC email
    # file if a sibling FTC app (e.g. FTC Contacts) left one in the same folder.
    for path in (_last_email_path(),
                 os.path.join(os.path.dirname(_last_email_path()), "..",
                              "FTC", "last-email.txt")):
        try:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    v = f.read().strip()
                if v:
                    return v
        except Exception:
            pass
    return ""


def _write_last_email(email: str) -> None:
    try:
        if not email:
            return
        with open(_last_email_path(), "w", encoding="utf-8") as f:
            f.write(email.strip())
    except Exception as e:
        print(f"[Auth] Could not save last email: {e}")


def _restore_log_path() -> str:
    """auth-restore.log lives beside startup-error.log in %LOCALAPPDATA%\\FTC
    Whisper (the app's diagnostics folder), falling back to %APPDATA% so it is
    always writable."""
    folder = data_paths.local_dir()
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        pass
    return os.path.join(folder, "auth-restore.log")


# Held for every write to auth-restore.log, so the once-per-install scrub of
# old copies (runtime_log.scrub_old_logs) never loses a line written meanwhile.
RESTORE_LOG_LOCK = threading.Lock()


def _who(user, email: str = "") -> str:
    """An account as the logs may name it: the start of its user id and a
    masked email (first character and domain), never the full address."""
    uid = str(getattr(user, "id", "") or "")[:8] or "?"
    return f"user {uid} ({runtime_log.mask_email(getattr(user, 'email', None) or email)})"


def _restore_log(msg: str) -> None:
    """Append one line recording a session-restore outcome.

    A windowed exe (console=False) discards stdout, so every
    "[Auth] Session restore failed …" print vanished and the real reason a
    reboot dropped the user back to the login form could never be diagnosed.
    This makes the outcome durable and inspectable. Best-effort, size-capped
    (~128 KB, keeping the tail), and never raises. Email addresses are masked
    and tokens hidden, whatever the message (an error text can carry them)."""
    try:
        msg = runtime_log.mask_identifiers(str(msg))
        path = _restore_log_path()
        with RESTORE_LOG_LOCK:
            try:
                if os.path.getsize(path) > 128 * 1024:
                    with open(path, "rb") as f:
                        f.seek(-64 * 1024, os.SEEK_END)
                        tail = f.read()
                    with open(path, "wb") as f:
                        f.write(b"...trimmed...\n" + tail)
            except OSError:
                pass
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"[{stamp}] {msg}\n")
    except Exception:
        pass


def _short_err(e) -> str:
    """A single-line, length-capped rendering of an exception for the log."""
    s = " ".join(str(e).split())
    return s[:240]


# ---------------------------------------------------------------------------
# AuthManager
# ---------------------------------------------------------------------------


_NETWORK_ERROR_MARKERS = (
    "getaddrinfo", "name or service not known", "temporary failure in name",
    "nodename nor servname", "connection", "connect", "timeout", "timed out",
    "unreachable", "ssl", "certificate", "handshake", "max retries",
    "network", "proxy", "remote end closed", "eof occurred", "server disconnected",
)

_AUTH_ERROR_MARKERS = (
    "invalid", "expired", "not found", "unauthorized",
    "refresh_token_not_found", "invalid_grant", "invalid_refresh_token",
)


def _is_definitive_auth_error(msg: str) -> bool:
    """True only for a server verdict that the saved tokens are dead.

    Network markers are tested FIRST and win: a DNS/TLS/connection failure can
    carry text like "not found" or "invalid", and treating that as an auth
    failure deletes a perfectly good session — which is exactly what signed the
    user out after a reboot, when the app starts before the network is up."""
    m = (msg or "").lower()
    if any(k in m for k in _NETWORK_ERROR_MARKERS):
        return False
    return any(k in m for k in _AUTH_ERROR_MARKERS)


class AuthManager:
    # Class defaults too, so a manager built without __init__ (tests) reads
    # as "no code owed".
    _pending_user = None
    _pre_pending = None

    def __init__(self, supabase_url: str, supabase_key: str):
        self._url = supabase_url
        self._key = supabase_key
        self._client = None
        self._user = None
        # Signed in with the password but the second step is still owed: the
        # aal1 session is saved (a restart comes back to the code screen) but
        # nothing counts as signed in until the code is right. `_pre_pending`
        # is who was signed in before (the offline stand-in after a sign-out),
        # put back if the person gives up on the code.
        self._pending_user = None
        self._pre_pending = None
        # Session-restore concurrency. Supabase ROTATES refresh tokens, so two
        # restores racing on the same on-disk token guarantee one of them gets
        # "Refresh Token Not Found" — see _load_saved_session.
        self._restore_state_lock = threading.Lock()
        self._restore_thread = None
        self._restore_listener = None

    def set_restore_listener(self, fn) -> None:
        """Register a callback fired from a background thread when a session
        restore succeeds AFTER the caller stopped waiting for it. A cold boot
        routinely overruns the wait (client import + DNS + TLS + token refresh);
        without this the app ends up authenticated internally while the UI still
        shows the login form."""
        self._restore_listener = fn

    def _fire_restore_listener(self) -> None:
        fn = self._restore_listener
        if fn is None:
            return
        try:
            fn()
        except Exception as e:
            print(f"[Auth] Restore listener failed: {e}")

    def _get_client(self):
        if not self._client:
            try:
                from supabase import create_client  # lazy — only loaded when auth is used
                # supabase-auth ships NO timeout of its own, so every auth
                # round trip ran on httpx's 5-SECOND default. On a machine
                # that just booted (Wi-Fi still associating, Defender
                # scanning the freshly-updated exe, OneDrive saturating the
                # link) 5s is routinely blown, and both sign-in and session
                # restore failed with "The read operation timed out" until
                # the machine settled. 30s read / 15s connect rides that out;
                # a genuinely dead network still fails fast at connect.
                options = None
                try:
                    import httpx
                    from supabase.lib.client_options import SyncClientOptions
                    options = SyncClientOptions(
                        httpx_client=httpx.Client(
                            timeout=httpx.Timeout(30.0, connect=15.0)))
                except Exception as e:  # a future SDK rename must not kill auth
                    print(f"[Auth] Timeout options unavailable ({e}), "
                          "using SDK defaults")
                if options is not None:
                    self._client = create_client(self._url, self._key,
                                                 options=options)
                else:
                    self._client = create_client(self._url, self._key)
                self._attach_auth_listener(self._client)
            except Exception as e:
                print(f"[Auth] ERROR creating Supabase client: {e}")
                raise
        return self._client

    def _attach_auth_listener(self, client) -> None:
        """Save session to disk whenever Supabase refreshes tokens."""
        def _on_state_change(event, session) -> None:
            # Only the client in use may write the session file. A client
            # that was signed out while offline keeps its session and its
            # refresh timer, and its late TOKEN_REFRESHED used to put the
            # previous person's session back on disk.
            if self._client is not client:
                return
            if session:
                event_str = str(event)
                if ("TOKEN_REFRESHED" in event_str or "SIGNED_IN" in event_str
                        or "MFA_CHALLENGE_VERIFIED" in event_str):
                    self._save_session(session)
                    print(f"[Auth] Session auto-saved ({event_str})")
        try:
            client.auth.on_auth_state_change(_on_state_change)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Session persistence (DPAPI-encrypted binary file)
    # ------------------------------------------------------------------

    def _save_session(self, session) -> None:
        try:
            payload = json.dumps(
                {
                    "access_token": session.access_token,
                    "refresh_token": session.refresh_token,
                }
            ).encode()
            encrypted = _dpapi_encrypt(payload)
            with open(_session_path(), "wb") as f:
                f.write(encrypted)
        except Exception as e:
            print(f"[Auth] Could not save session: {e}")

    def _load_saved_session(self, wait_seconds: float = 15.0) -> bool:
        """Try to restore a previous session from disk.

        Stops waiting after `wait_seconds` so a bad network never freezes
        startup — but the worker is NOT abandoned: it keeps going and calls the
        restore listener if it lands late. A cold boot routinely overruns the
        wait (lazy supabase import + DNS on a NIC that is still coming up + a
        rotating-refresh-token round trip), and the old code returned False,
        started a second restore, and ended with the user signed out.

        Only ONE restore may talk to the server at a time. Supabase rotates
        refresh tokens, so a second attempt replaying the same on-disk token
        gets "Refresh Token Not Found" — which the error heuristic below used
        to read as "these credentials are dead" and delete a session the first
        attempt had just refreshed successfully."""
        path = _session_path()
        if not os.path.exists(path):
            return False

        with self._restore_state_lock:
            running = self._restore_thread
            if running is not None and not running.is_alive():
                running = None
        if running is not None:
            running.join(timeout=wait_seconds)
            return self.is_authenticated or self.needs_second_step

        handoff = threading.Lock()
        state = {"done": False, "ok": False, "abandoned": False}

        def _finish(ok: bool) -> None:
            with handoff:
                state["done"] = True
                state["ok"] = ok
                late = state["abandoned"]
            if late and ok:
                print("[Auth] Session restored after the startup wait, promoting.")
                _restore_log("OK (late): restored after the startup wait "
                             ", promoting the dashboard")
                self._fire_restore_listener()

        def _restore() -> None:
            ok = False
            try:
                ok = self._restore_once(path)
            finally:
                _finish(ok)

        t = threading.Thread(target=_restore, daemon=True, name="auth-restore")
        with self._restore_state_lock:
            self._restore_thread = t
        t.start()
        t.join(timeout=wait_seconds)

        with handoff:
            if state["done"]:
                return state["ok"]
            state["abandoned"] = True

        # Still in flight. Keep the session file — the worker owns the outcome
        # now and will promote the UI itself if it succeeds.
        print(f"[Auth] Session restore still running after {wait_seconds:.0f}s "
              f"- continuing in the background (session kept)")
        return False

    def _restore_once(self, path: str) -> bool:
        """One restore attempt, run to completion. Returns True when the user
        is signed in. Never raises."""
        raw = b""
        _restore_log("restore attempt: contacting Supabase")
        try:
            with open(path, "rb") as f:
                raw = f.read()

            # Only a file this Windows account encrypted is a session. A
            # plain-JSON file is never accepted: anything able to drop a file
            # here could otherwise sign Echo into an account of its choosing.
            # (Every session since the first release has been encrypted.)
            try:
                data = json.loads(_dpapi_decrypt(raw).decode())
            except Exception:
                # Does not decrypt: a corrupt file or a transient
                # DPAPI/profile hiccup. Do NOT let this fall into the
                # auth-keyword heuristic below (the decode error text
                # contains "invalid", which used to delete the session and
                # silently sign the user out).
                print("[Auth] Session file unreadable (decrypt/parse "
                      "failed), keeping it; will retry next launch.")
                _restore_log("FAIL: session file unreadable "
                             "(decrypt/parse), kept")
                return False

            client = self._get_client()
            at = data.get("access_token") or ""
            rt = data.get("refresh_token") or ""
            if not at or not rt:
                raise KeyError("Missing tokens in session file")
            r = client.auth.set_session(at, rt)
            if r and r.user:
                session_token = getattr(r.session, "access_token", None) or at
                if mfa.owes_second_step(r.user, session_token):
                    # Password done, code still owed (the app was closed on
                    # the code screen). The session stays; the UI asks for
                    # the code instead of opening the dashboard.
                    self._enter_second_step(r.user)
                    print(f"[Auth] Restored session for {_who(r.user)} "
                          f"still needs its two-factor code")
                    _restore_log(f"OK: restored session for {_who(r.user)}, "
                                 f"two-factor code still owed")
                    return True
                self._user = r.user
                # Re-save with encryption in case it was a legacy file
                self._save_session(
                    r.session
                    or type(
                        "S",
                        (),
                        {
                            "access_token": data["access_token"],
                            "refresh_token": data["refresh_token"],
                        },
                    )()
                )
                print(f"[Auth] Restored session for {_who(self._user)}")
                _restore_log(f"OK: restored session for {_who(self._user)}")
                return True
            _restore_log("FAIL: set_session returned no user, kept")
            return False
        except Exception as e:
            if not _is_definitive_auth_error(str(e)):
                print(f"[Auth] Session restore failed (network/other): {e}")
                _restore_log(f"RETRY: network/other error, session kept: "
                             f"{_short_err(e)}")
                return False
            # A server verdict of "these tokens are dead" — but only act on it
            # if nothing else has already succeeded. Deleting a session that a
            # concurrent (or earlier, late-landing) attempt just refreshed is
            # what signed the user out for real.
            if self._user is not None or self._pending_user is not None:
                print(f"[Auth] Ignoring stale auth error (already signed in): {e}")
                _restore_log(f"IGNORED stale auth error (already signed in): "
                             f"{_short_err(e)}")
                return False
            if self._session_bytes_changed(path, raw):
                print(f"[Auth] Ignoring stale auth error (session file was "
                      f"refreshed meanwhile): {e}")
                _restore_log(f"IGNORED stale auth error (file refreshed "
                             f"meanwhile): {_short_err(e)}")
                return False
            print(f"[Auth] Session restore failed (auth error): {e}")
            _restore_log(f"DEFINITIVE auth failure, SESSION CLEARED: "
                         f"{_short_err(e)}")
            self._clear_session()
            return False

    @staticmethod
    def _session_bytes_changed(path: str, previous: bytes) -> bool:
        """True when the session file no longer holds the bytes this attempt
        read — i.e. someone wrote a fresher session while we were in flight."""
        try:
            with open(path, "rb") as f:
                return f.read() != previous
        except Exception:
            return False

    def _clear_session(self) -> None:
        path = _session_path()
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
        self._user = None
        self._pending_user = None
        self._pre_pending = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def is_authenticated(self) -> bool:
        return self._user is not None

    @property
    def user_id(self) -> Optional[str]:
        return str(self._user.id) if self._user else None

    @property
    def user_email(self) -> Optional[str]:
        return self._user.email if self._user else None

    @property
    def last_email(self) -> str:
        """Last email that successfully signed in (for prefilling the form)."""
        return _read_last_email()

    @property
    def access_token(self) -> str:
        """Current Supabase access token, for calling sibling FTC apps as this
        user. Read live from the client rather than cached: the session
        refreshes on its own, and a token captured once goes stale within the
        hour. Empty string when signed out or the session cannot be read, which
        callers must treat as "do not send", never as "send unauthenticated".
        """
        client = self._client
        if not client or self._pending_user is not None:
            # A session that still owes its second step is refused by every
            # app route; hand it to nobody.
            return ""
        try:
            session = client.auth.get_session()
            return (getattr(session, "access_token", "") or "") if session else ""
        except Exception as exc:
            print(f"[Auth] access_token unavailable (non-fatal): {exc}")
            return ""

    def refresh_session(self) -> None:
        """Ask the auth server to renew this session after an API 401."""
        if self._client is None or self.user_id == "local":
            raise RuntimeError("No signed-in session to refresh")
        response = self._get_client().auth.refresh_session()
        if not response or not response.session:
            raise RuntimeError("Session refresh returned no session")

    def try_restore_session(self, wait_seconds: float = 15.0) -> bool:
        """Called at startup: returns True if a valid saved session exists.
        True also when that session still owes its two-factor code
        (needs_second_step): the caller shows the code screen, not the
        dashboard."""
        return self._load_saved_session(wait_seconds)

    @staticmethod
    def note(msg: str) -> None:
        """Write a marker line to the restore diagnostics log — used by the UI
        to bracket a boot / manual sign-in alongside the restore attempts, so
        the log reads as a timeline."""
        _restore_log(msg)

    @property
    def restore_in_flight(self) -> bool:
        """True while a restore attempt is still talking to the server. The UI
        uses this to keep the 'Signing you in…' splash up instead of dropping
        the user onto the login form mid-attempt."""
        t = self._restore_thread
        return bool(t is not None and t.is_alive())

    def has_saved_session(self) -> bool:
        """True if an encrypted session file still exists on disk. A failed restore
        keeps the file on network/timeout errors and deletes it only on a definitive
        auth failure — so this signals whether a restore is still worth retrying."""
        return os.path.exists(_session_path())

    def sign_in_offline(self) -> None:
        """Mark as authenticated without Supabase — used when auth is disabled."""
        import types

        self._user = types.SimpleNamespace(id="local", email="")

    def sign_up(self, email: str, password: str, full_name: str = "",
                company_name: str = "") -> tuple[bool, str]:
        """Create an account.

        `full_name` and `company_name` go into the auth user's metadata, which
        is what the SHARED `handle_new_user` trigger reads (one Supabase
        project behind Echo, the CRM and Transcribe). It names the person's
        organisation from `company_name` and sets `is_personal` when there
        isn't one, which is how Super Admin decides whether to list them under
        a company or under Users. Echo used to send neither, so every account
        created here arrived as a company-less workspace named after the email
        prefix — filed in the wrong place and with no display name.

        A blank key must be ABSENT, not empty: the trigger tests
        `nullif(trim(...), '') IS NULL`, and "" would still be a value to
        anything that reads the metadata directly. Mirrors the CRM's own form
        (Brightlink src/features/warehouse-and-logistics/Auth.tsx).
        """
        try:
            client = self._get_client()
            payload: dict = {"email": email, "password": password}
            data = {}
            if (full_name or "").strip():
                data["full_name"] = full_name.strip()
            if (company_name or "").strip():
                data["company_name"] = company_name.strip()
            if data:
                payload["options"] = {"data": data}
            result = client.auth.sign_up(payload)
            print(f"[Auth] Sign-up result: user={getattr(result.user, 'id', None)}, "
                  f"session={'yes' if result.session else 'no'}")
            if result.user:
                if result.session:
                    self._user = result.user
                    self._save_session(result.session)
                    return True, "Account created and signed in!"
                # User created but email confirmation required
                return True, "Account created, confirmation email sent."
            return False, "Sign-up failed: no user returned. Please try again."
        except Exception as e:
            msg = str(e)
            print(f"[Auth] Sign-up error: {msg}")
            if "already registered" in msg.lower() or "already exists" in msg.lower():
                return False, "An account with that email already exists. Try signing in."
            if "password" in msg.lower() and "weak" in msg.lower():
                return False, "Password too weak, use at least 6 characters."
            return False, f"Sign-up failed: {msg}"

    def sign_in(self, email: str, password: str) -> tuple[bool, str]:
        msg = ""
        for attempt in (1, 2):
            try:
                client = self._get_client()
                print(f"[Auth] Signing in as {runtime_log.mask_email(email)}...")
                result = client.auth.sign_in_with_password(
                    {"email": email, "password": password}
                )
                if result.user and result.session:
                    self._save_session(result.session)
                    _write_last_email(result.user.email or email)
                    if mfa.owes_second_step(result.user,
                                            result.session.access_token):
                        self._enter_second_step(result.user)
                        _restore_log(f"MANUAL sign-in: password accepted for "
                                     f"{_who(result.user, email)}, two-factor "
                                     f"code owed")
                        return True, "Enter your two-factor code."
                    self._pending_user = None
                    self._user = result.user
                    _restore_log(f"MANUAL sign-in succeeded for "
                                 f"{_who(result.user, email)}")
                    return True, f"Welcome back, {result.user.email}"
                return False, "Sign-in failed, please check your email and password."
            except Exception as e:
                # Supabase wraps the real message in several ways
                msg = getattr(e, "message", None) or (e.args[0] if e.args else str(e))
                msg = str(msg)
                print(f"[Auth] Sign-in error (attempt {attempt}): {msg!r}")
                low = msg.lower()
                # Network markers win, same rule as _is_definitive_auth_error:
                # a TLS/proxy failure can carry words like "invalid", and
                # reading that as a wrong password would mislead the user.
                if any(k in low for k in _NETWORK_ERROR_MARKERS):
                    if attempt == 1:
                        # One transient hiccup (cold boot, Wi-Fi
                        # reassociating) must not surface as a failure.
                        time.sleep(1.5)
                        continue
                    return False, ("Can't reach the sign-in server, check "
                                   "your internet connection and try again.")
                if "email not confirmed" in low or "email_not_confirmed" in low:
                    return False, "Email not confirmed, check your inbox and click the confirmation link."
                if "invalid" in low or "credentials" in low or "wrong" in low:
                    return False, "Incorrect email or password."
                if "user not found" in low or "no user" in low:
                    return False, "No account found with that email."
                return False, f"Sign-in failed: {msg or 'unknown error, check your connection.'}"
        return False, f"Sign-in failed: {msg or 'unknown error, check your connection.'}"

    # ------------------------------------------------------------------
    # Two-factor second step
    # ------------------------------------------------------------------

    @property
    def needs_second_step(self) -> bool:
        """True while the password is done but the two-factor code is not."""
        return self._pending_user is not None

    @property
    def pending_email(self) -> str:
        return getattr(self._pending_user, "email", "") or ""

    def _enter_second_step(self, user) -> None:
        if self._pending_user is None:
            self._pre_pending = self._user
        self._pending_user = user
        self._user = None

    def _session_token(self) -> str:
        """The live session's token, aal1 included (only for the code step)."""
        try:
            session = self._get_client().auth.get_session()
            return (getattr(session, "access_token", "") or "") if session else ""
        except Exception as exc:
            print(f"[Auth] Session unavailable for the code step: {exc}")
            return ""

    def second_step_methods(self) -> dict:
        """The ways this person can finish signing in, best first.

        Returns {"methods": [...]}, or {"done": True} when two-factor was
        turned off elsewhere and a fresh token no longer owes the step.
        Raises mfa.MfaError with a message fit to show."""
        user = self._pending_user
        if user is None:
            return {"done": self.is_authenticated, "methods": []}
        try:
            data = mfa.call("methods", self._session_token())
        except mfa.MfaError as e:
            # The web app is unreachable or refused: an authenticator code
            # still works with Supabase alone, so offer that, not a dead end.
            local = mfa.local_app_methods(user)
            print(f"[Auth] Two-factor methods unavailable ({e}); "
                  f"{len(local)} authenticator method(s) from the session")
            if local:
                # "offline": the web app could not be asked, so neither can
                # it approve this sign-in.
                return {"methods": local, "offline": True}
            raise
        listed = [m for m in (data.get("methods") or []) if isinstance(m, dict)]
        usable = mfa.usable_methods(listed, bool(data.get("emailMayFinish")))
        if usable:
            return {"methods": usable}
        # Nothing usable: two-factor may have been removed elsewhere, which a
        # fresh token shows.
        session = self._refresh_after_step()
        if not mfa.owes_second_step(session.user, session.access_token):
            self._finish_second_step(session.user)
            return {"done": True, "methods": []}
        if any(m.get("kind") == "email" for m in listed):
            raise mfa.MfaError("Sign in with your password to use email "
                               "codes, or ask your admin to reset two-factor.")
        raise mfa.MfaError("No way to finish signing in is left. Ask your "
                           "admin to reset two-factor.")

    def send_second_step_code(self, factor_id: str) -> tuple[bool, str]:
        try:
            mfa.call("send", self._session_token(), {"factorId": factor_id})
            return True, ""
        except mfa.MfaError as e:
            return False, str(e) or "The code did not send."

    def verify_second_step(self, method: dict, code: str) -> tuple[bool, str]:
        """Check the code for `method` and finish signing in. Returns
        (ok, message): the error to show, or a note worth showing on success
        (few backup codes left). Never raises."""
        if self._pending_user is None:
            return self.is_authenticated, ""
        kind = method.get("kind")
        factor_id = method.get("factorId") or ""
        note = ""
        try:
            token = self._session_token()
            if kind == "app":
                totp = code
            elif kind == "backup":
                r = mfa.call("backup-use", token, {"code": code})
                factor_id, totp = r.get("factorId") or "", r.get("totp") or ""
                left = r.get("remaining")
                if isinstance(left, int) and left <= 2:
                    note = (f"{left} backup code{'' if left == 1 else 's'} "
                            f"left. Make new ones in the web app's security "
                            f"settings.")
            else:
                r = mfa.call("verify", token,
                             {"factorId": factor_id, "code": code})
                totp = r.get("totp") or ""
        except mfa.MfaError as e:
            return False, str(e)
        ok, msg = self._complete_step(factor_id, totp)
        return ok, (note if ok else msg)

    def _complete_step(self, factor_id: str, totp: str) -> tuple[bool, str]:
        """Supabase's own verify with a code for `factor_id`, then the refresh
        that puts the aal2 token on database calls. Never raises."""
        if not factor_id or not totp:
            return False, "Could not finish the check. Try again."
        try:
            self._supabase_verify(factor_id, totp)
            session = self._refresh_after_step()
        except mfa.MfaError as e:
            return False, str(e)
        if mfa.token_aal(session.access_token) != "aal2":
            _restore_log("FAIL: code accepted but the session is still aal1")
            return False, "Could not finish signing in. Try again."
        self._finish_second_step(session.user)
        return True, ""

    def request_approval(self) -> dict:
        """Ask the web app to approve this sign-in. Returns {requestId, claim,
        number, expiresInSeconds}. The claim alone can collect the answer, so
        the caller keeps it in memory only. Raises mfa.MfaError; its `code`
        says when approvals cannot be used at all (mfa.APPROVAL_UNAVAILABLE)."""
        r = mfa.call("approval-request", self._session_token(),
                     {"app": mfa.APPROVAL_APP, "device": mfa.device_label()})
        request_id, claim = str(r.get("requestId") or ""), str(r.get("claim") or "")
        number = r.get("number")
        if not request_id or not claim or not isinstance(number, int):
            raise mfa.MfaError("Could not ask for approval. Use a code.")
        seconds = r.get("expiresInSeconds")
        _restore_log("two-factor approval requested")
        return {"requestId": request_id, "claim": claim, "number": number,
                "expiresInSeconds": seconds if isinstance(seconds, int)
                and seconds > 0 else mfa.APPROVAL_SECONDS}

    def check_approval(self, request: dict) -> tuple[str, str]:
        """One look at the request. Returns (status, message): "pending",
        "denied", "expired", "none", "approved" (signed in now), or "failed"
        with the reason. Raises mfa.MfaError when the check itself failed."""
        r = mfa.call("approval-check", self._session_token(),
                     {"requestId": request.get("requestId"),
                      "claim": request.get("claim")})
        status = str(r.get("status") or "none")
        if status != "approved":
            return status, ""
        ok, msg = self._complete_step(str(r.get("factorId") or ""),
                                      str(r.get("totp") or ""))
        if ok:
            _restore_log("two-factor approved in the web app")
            return "approved", ""
        return "failed", msg

    def _supabase_verify(self, factor_id: str, code: str) -> None:
        auth_api = self._get_client().auth
        try:
            challenge = auth_api.mfa.challenge({"factor_id": factor_id})
        except Exception as e:
            raise mfa.MfaError(self._step_error(
                e, "Could not start the check. Try again.")) from e
        try:
            auth_api.mfa.verify({"factor_id": factor_id,
                                 "challenge_id": challenge.id, "code": code})
        except Exception as e:
            raise mfa.MfaError(self._step_error(e, mfa.NOT_ACCEPTED)) from e

    def _refresh_after_step(self):
        """A fresh session after the step. supabase-py answers its own
        MFA_CHALLENGE_VERIFIED event by putting the anon key back on the
        client's Authorization header, so this refresh (TOKEN_REFRESHED) is
        what puts the aal2 token on database calls; it is also saved to disk."""
        try:
            r = self._get_client().auth.refresh_session()
        except Exception as e:
            raise mfa.MfaError(self._step_error(
                e, "Could not finish signing in. Try again.")) from e
        if not r or not r.session or not r.user:
            raise mfa.MfaError("Could not finish signing in. Try again.")
        self._save_session(r.session)
        return r.session

    @staticmethod
    def _step_error(exc, fallback: str) -> str:
        print(f"[Auth] Two-factor step error: {_short_err(exc)}")
        low = str(exc).lower()
        if any(k in low for k in _NETWORK_ERROR_MARKERS):
            return mfa.NO_CONNECTION
        return fallback

    def _finish_second_step(self, user) -> None:
        self._user = user
        self._pending_user = None
        self._pre_pending = None
        _write_last_email(getattr(user, "email", "") or "")
        print(f"[Auth] Two-factor step done for {_who(user)}")
        _restore_log(f"two-factor step done for {_who(user)}")

    def cancel_second_step(self) -> None:
        """Use a different account: end the half-finished sign-in."""
        if self._pending_user is None:
            return
        before = self._pre_pending
        _restore_log("two-factor step abandoned, session ended")
        self.sign_out()
        self._user = before

    def reset_password(self, email: str) -> tuple[bool, str]:
        try:
            client = self._get_client()
            client.auth.reset_password_email(email)
            return True, "Password reset email sent, check your inbox."
        except Exception as e:
            msg = str(e)
            print(f"[Auth] Reset password error: {msg}")
            if "user not found" in msg.lower() or "no user" in msg.lower():
                return False, "No account found with that email."
            return False, "Reset failed, please try again."

    def resend_confirmation(self, email: str) -> tuple[bool, str]:
        try:
            client = self._get_client()
            client.auth.resend({"type": "signup", "email": email})
            return True, "Confirmation email resent, check your inbox."
        except Exception as e:
            msg = str(e)
            print(f"[Auth] Resend confirmation error: {msg}")
            return False, "Could not resend, please try again."

    def sign_out(self) -> None:
        # Grab client before clearing so we can revoke server-side in background
        client = self._client
        # Detach first: from here the old client's listener writes nothing.
        self._client = None
        self._clear_session()

        def _revoke():
            if not client:
                return
            try:
                # Local scope: end THIS session only. The SDK default is
                # "global", which deletes every session the user has in
                # the shared Supabase project, signing them out of the CRM
                # and Notetaker too (and theirs out of Echo, 2026-10-21).
                client.auth.sign_out({"scope": "local"})
            except Exception as e:
                print(f"[Auth] Server sign-out failed (signed out on this "
                      f"PC anyway): {_short_err(e)}")
            finally:
                # Offline, the SDK raises before it drops its own session,
                # so its refresh timer would still fire later. This is the
                # SDK's own clean-up step (what its sign_out runs).
                try:
                    client.auth._remove_session()
                except Exception as e:
                    print(f"[Auth] Could not stop the old session's "
                          f"refresh: {_short_err(e)}")

        threading.Thread(target=_revoke, daemon=True).start()
        print("[Auth] Signed out.")
