"""Sign-out sticks, offline included, and the next account starts clean.

Offline, the auth SDK's sign_out raises before it drops its own session, so
the signed-out client kept its refresh timer. Its late TOKEN_REFRESHED went
through Echo's listener and wrote the previous person's session back to disk:
the next launch signed them back in. The same PC shared by two accounts also
handed the second one the first one's CRM names (hotwords, email sign-off).
"""
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import auth
from auth import AuthManager

_REAL_RESTORE_LOG_PATH = auth._restore_log_path
_REAL_SESSION_PATH = auth._session_path
_SANDBOX = None


def setUpModule():
    # Never touch the user's real session file or auth-restore.log.
    global _SANDBOX
    _SANDBOX = tempfile.mkdtemp(prefix="echo_sign_out_tests_")
    auth._restore_log_path = lambda: os.path.join(_SANDBOX, "auth-restore.log")
    auth._session_path = lambda: os.path.join(_SANDBOX, ".session")


def tearDownModule():
    auth._restore_log_path = _REAL_RESTORE_LOG_PATH
    auth._session_path = _REAL_SESSION_PATH
    shutil.rmtree(_SANDBOX, ignore_errors=True)


def _session(tag: str):
    return types.SimpleNamespace(access_token=f"access-{tag}",
                                 refresh_token=f"refresh-{tag}")


class _OfflineAuth:
    """An auth client whose server sign-out fails, as it does offline."""

    def __init__(self):
        self.listeners = []
        self.sign_out_calls = []
        self.removed = threading.Event()

    def on_auth_state_change(self, fn):
        self.listeners.append(fn)

    def sign_out(self, options=None):
        self.sign_out_calls.append(options)
        raise ConnectionError("getaddrinfo failed")

    def _remove_session(self):
        self.removed.set()


def _manager():
    mgr = AuthManager("https://example.supabase.co", "anon")
    fake = _OfflineAuth()
    mgr._client = types.SimpleNamespace(auth=fake)
    mgr._attach_auth_listener(mgr._client)
    return mgr, fake


class SignOutSticksTests(unittest.TestCase):
    def setUp(self):
        try:
            os.remove(auth._session_path())
        except FileNotFoundError:
            pass

    def test_listener_saves_for_the_client_in_use(self):
        mgr, fake = _manager()
        fake.listeners[0]("TOKEN_REFRESHED", _session("live"))
        self.assertTrue(os.path.exists(auth._session_path()))

    def test_offline_sign_out_is_not_undone_by_a_late_refresh(self):
        mgr, fake = _manager()
        mgr._save_session(_session("before"))
        mgr._user = types.SimpleNamespace(id="u1", email="")

        mgr.sign_out()

        self.assertTrue(fake.removed.wait(5),
                        "the old client's refresh was never stopped")
        self.assertEqual(fake.sign_out_calls, [{"scope": "local"}])
        self.assertFalse(os.path.exists(auth._session_path()))
        # What the surviving refresh timer does later.
        fake.listeners[0]("TOKEN_REFRESHED", _session("late"))
        fake.listeners[0]("SIGNED_IN", _session("late"))
        self.assertFalse(os.path.exists(auth._session_path()),
                         "a signed-out client wrote the session file back")

    def test_old_client_cannot_overwrite_the_next_accounts_session(self):
        mgr, old = _manager()
        mgr.sign_out()
        self.assertTrue(old.removed.wait(5))
        new = _OfflineAuth()
        mgr._client = types.SimpleNamespace(auth=new)
        mgr._attach_auth_listener(mgr._client)
        new.listeners[0]("SIGNED_IN", _session("second"))
        with open(auth._session_path(), "rb") as f:
            saved = f.read()

        old.listeners[0]("TOKEN_REFRESHED", _session("first"))

        with open(auth._session_path(), "rb") as f:
            self.assertEqual(f.read(), saved)

    def test_failed_clean_up_is_printed_not_raised(self):
        mgr, fake = _manager()
        done = threading.Event()

        def boom():
            done.set()
            raise RuntimeError("no timer")
        fake._remove_session = boom
        with mock.patch("builtins.print") as printed:
            mgr.sign_out()
            self.assertTrue(done.wait(5))
            for t in threading.enumerate():
                if t is not threading.current_thread() and t.daemon:
                    t.join(timeout=2)
        lines = " ".join(str(c.args[0]) for c in printed.call_args_list if c.args)
        self.assertIn("Server sign-out failed", lines)
        self.assertIn("Could not stop", lines)


class NextAccountStartsCleanTests(unittest.TestCase):
    """app._sign_out: the logger lets go of the client, and the last
    account's CRM names and sign-off name are forgotten."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="echo_sign_out_app_")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _app(self):
        import app as app_mod

        patcher = mock.patch.object(app_mod.data_paths, "roaming_dir",
                                    return_value=self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        obj = app_mod.WhisperFlowApp.__new__(app_mod.WhisperFlowApp)
        for name in ("spoken_feedback", "_auth", "db", "stats", "cloud_sync",
                     "tray", "popup"):
            setattr(obj, name, mock.MagicMock())
        obj.app_window = types.SimpleNamespace(_root=None)
        obj._estate_terms = ["Fosseway Freight Ltd"]
        obj._estate_vocab = "Fosseway Freight Ltd"
        obj._sender_name = "First Person"
        return obj

    def test_sign_out_forgets_the_accounts_names(self):
        obj = self._app()
        cache = os.path.join(self.dir, "estate-vocab.json")
        with open(cache, "w", encoding="utf-8") as f:
            f.write('["Fosseway Freight Ltd"]')

        obj._sign_out()

        self.assertEqual(obj._estate_terms, [])
        self.assertEqual(obj._estate_vocab, "")
        self.assertEqual(obj._sender_name, "")
        obj.popup.set_sender_name.assert_called_once_with("")
        self.assertFalse(os.path.exists(cache))

    def test_sign_out_detaches_the_loggers_client(self):
        obj = self._app()
        obj._sign_out()   # no cache file: must not raise
        obj.db.set_client.assert_called_once_with(None)
        obj.db.set_user.assert_called_once_with(None)
        obj._auth.sign_out.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
