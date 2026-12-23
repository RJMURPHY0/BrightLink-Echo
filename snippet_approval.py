"""Hold snippets that arrive from the account until this PC approves them.

A snippet is text that gets typed for the user, so a change made on another PC
(new bank details, say) must not start being typed here without a word.

The rule: `config.snippets` only ever holds what this PC uses. An incoming row
that would add a snippet, or change its trigger or text, is not written there;
it waits in a small state file until the user approves or declines it. So a
missing or corrupt state file can never approve anything: the next sync finds
the same difference and holds it again (only remembered declines are lost, and
those are asked about once more).

Snippets typed or edited on this PC never come through here. Deletions made
elsewhere apply as they always have.
"""

import hashlib
import json
import os
import threading

import data_paths
import vocab_store

_FILE_NAME = "snippet_approvals.json"


def default_path() -> str:
    return os.path.join(data_paths.roaming_dir(), _FILE_NAME)


def version_of(row: dict) -> str:
    """Identifies what a snippet does when dictated: its trigger and text."""
    raw = json.dumps([row.get("trigger") or "", row.get("body") or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _stamp(row: dict) -> str:
    return str(row.get("updated_at") or "")


def _is_live(row) -> bool:
    return bool(row) and not row.get("deleted")


def _by_id(rows) -> dict:
    return {r["id"]: r for r in rows or []
            if isinstance(r, dict) and r.get("id")}


class SnippetApprovals:
    def __init__(self, path: str = ""):
        self._path = path or default_path()
        # The sync thread and the Snippets page both change the list.
        self._lock = threading.RLock()
        self._accounts = self._read()

    # ── State file ───────────────────────────────────────────────────────────

    def _read(self) -> dict:
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                accounts = json.load(f)["accounts"]
            if not isinstance(accounts, dict):
                raise ValueError("accounts is not a table")
            return accounts
        except FileNotFoundError:
            return {}
        except Exception as exc:
            print(f"[Snippets] approval file unreadable, incoming changes will "
                  f"be asked about again: {type(exc).__name__}: {exc}")
            return {}

    def _write(self) -> None:
        tmp = self._path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "accounts": self._accounts}, f)
            os.replace(tmp, self._path)
        except Exception as exc:
            # Held in memory meanwhile; nothing is approved by a failed write.
            print(f"[Snippets] approval file not saved: {exc}")

    def _account(self, email) -> dict:
        key = vocab_store.account_key(email)
        acc = self._accounts.get(key)
        if not isinstance(acc, dict):
            acc = self._accounts[key] = {}
        for name in ("pending", "declined", "notified"):
            if not isinstance(acc.get(name), dict):
                acc[name] = {}
        # Entries of the wrong shape are dropped; the next sync finds them again.
        acc["pending"] = {k: v for k, v in acc["pending"].items()
                          if isinstance(v, dict)}
        acc["declined"] = {k: v for k, v in acc["declined"].items()
                           if isinstance(v, list)}
        return acc

    # ── Sync ─────────────────────────────────────────────────────────────────

    def sync(self, config, email, remote) -> tuple:
        """Merge the account's rows into this PC's, holding what needs an OK.

        Returns (rows to push, whether the local list changed). Only rows this
        PC has newer than the account are pushed, so a held or declined change
        is never overwritten in the account by the older copy kept here.
        """
        with self._lock:
            acc = self._account(email)
            before = json.dumps(acc, sort_keys=True)
            local = vocab_store.load_all(config, vocab_store.SNIPPETS, email)
            mine = _by_id(local)
            theirs = _by_id(remote)
            pending, declined = acc["pending"], acc["declined"]
            accepted = []
            for rid, row in theirs.items():
                here = mine.get(rid)
                if here is not None and _stamp(row) < _stamp(here):
                    pending.pop(rid, None)      # edited here since
                elif row.get("deleted"):
                    accepted.append(row)
                    pending.pop(rid, None)
                elif _is_live(here) and version_of(here) == version_of(row):
                    accepted.append(row)        # nothing dictation would notice
                    pending.pop(rid, None)
                    declined.pop(rid, None)
                elif version_of(row) in (declined.get(rid) or []):
                    pending.pop(rid, None)
                else:
                    pending[rid] = row
            for rid in [r for r in pending if r not in theirs]:
                del pending[rid]
            merged = vocab_store.merge(local, accepted)
            changed = merged != local
            if changed:
                vocab_store.save(config, vocab_store.SNIPPETS, merged, email)
            if json.dumps(acc, sort_keys=True) != before:
                self._write()
            push = [r for r in merged
                    if r.get("id") not in theirs
                    or _stamp(r) > _stamp(theirs[r["id"]])]
            return push, changed

    # ── What the page shows and does ─────────────────────────────────────────

    def waiting(self, config, email) -> list:
        """[{id, current, incoming, version}], newest first. `current` is the
        snippet this PC is still using, or None for a new one."""
        with self._lock:
            mine = _by_id(vocab_store.load_all(config, vocab_store.SNIPPETS,
                                               email))
            out = []
            for rid, row in self._account(email)["pending"].items():
                here = mine.get(rid)
                if here is not None and (
                        _stamp(row) < _stamp(here)
                        or (_is_live(here)
                            and version_of(here) == version_of(row))):
                    continue
                out.append({"id": rid, "incoming": dict(row),
                            "current": dict(here) if _is_live(here) else None,
                            "version": version_of(row)})
            return sorted(out, key=lambda w: _stamp(w["incoming"]),
                          reverse=True)

    def approve(self, config, email, items) -> int:
        """`items` is [(id, version)] as shown to the user. One whose incoming
        text has changed since it was drawn is left waiting."""
        with self._lock:
            acc = self._account(email)
            rows = _by_id(vocab_store.load_all(config, vocab_store.SNIPPETS,
                                               email))
            done = 0
            for rid, version in items:
                row = acc["pending"].get(rid)
                if row is None or version_of(row) != version:
                    continue
                rows[rid] = acc["pending"].pop(rid)
                acc["declined"].pop(rid, None)
                done += 1
            if done:
                vocab_store.save(config, vocab_store.SNIPPETS,
                                 list(rows.values()), email)
                self._write()
            return done

    def decline(self, config, email, rid, version) -> bool:
        """Keep this PC's snippet and stop asking about this incoming version.
        The account's copy is left alone."""
        with self._lock:
            acc = self._account(email)
            row = acc["pending"].get(rid)
            if row is None or version_of(row) != version:
                return False
            del acc["pending"][rid]
            seen = list(acc["declined"].get(rid) or [])
            acc["declined"][rid] = (seen + [version])[-20:]
            self._write()
            return True

    def forget(self, email, rid) -> None:
        """The snippet was edited or deleted on this PC: that settles it."""
        with self._lock:
            acc = self._account(email)
            hit = [acc[n].pop(rid, None) for n in ("pending", "declined")]
            if any(v is not None for v in hit):
                self._write()

    def take_unannounced(self, config, email) -> int:
        """How many waiting changes have not had their notice yet, marking them
        as told so a restart or the next sync stays quiet."""
        with self._lock:
            told = self._account(email)["notified"]
            fresh = [w for w in self.waiting(config, email)
                     if told.get(w["id"]) != w["version"]]
            for w in fresh:
                told[w["id"]] = w["version"]
            if fresh:
                self._write()
            return len(fresh)
