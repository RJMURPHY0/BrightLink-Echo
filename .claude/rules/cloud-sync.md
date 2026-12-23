---
paths: ["supabase_client.py", "cloud_sync.py", "stats.py", "audio_store.py", "phrase_learning.py", "vocab_store.py", "snippet_approval.py", "voice_training.py"]
---
# Cloud Sync

Full history: docs/decisions/cloud-sync.md

- Vocabulary, snippets and learned phrases back up whenever signed in (`SupabaseLogger.library_active`, no switch). Nothing else the user said or recorded may leave the PC unless `config.cloud_sync` is on: the phrase store's `candidates` are dictated fragments and stay local while it is off.
- Everything else personal: a new remote read or write of personal data must be gated on `SupabaseLogger.sync_enabled` / `sync_active` (default False), and needs a default-off test in `tests/test_cloud_sync.py`.
- `user_daily_stats` (counts only) is deliberately NOT gated: BrightLink Home reads it. Never put text in it, and "delete my data" must keep leaving it alone.
- Diagnostics may carry a text sample only when Cloud Sync is on (the app.py reporter strips `sample`/`text`/`excerpt`).
- Synced recordings are named `audio_store.canonical_key(created_at)`, never the raw digits of the timestamp string.
- Only preferences go in `cloud_sync.SYNCED_SETTINGS`: never hardware, hotkeys, popup geometry, install behaviour, engine/model or secrets.
- A snippet from the account is never written to `config.snippets` when it adds one or changes its trigger or text: it goes through `snippet_approval` and waits for the user. Never push this PC's whole snippet list after a local edit.
