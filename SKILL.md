---
name: telegram-business
description: Operate the Hermes Telegram Business approval plugin for owner-reviewed drafts, timed auto-reply custody, per-chat pause/resume, risk screening, and local chat controls.
---

# Telegram Business

Use this skill when configuring or testing the Hermes Telegram Business plugin.

- Keep the owner approval flow as the default: customer replies are drafted, and only an explicit owner action sends them.
- Timed auto-reply is the only automatic-send exception. It starts only from an explicit owner tap, is fixed to the configured window (10 minutes by default), and must stop on expiry, any `review`/`hold` screening result, screening/generation/send errors, outbound guard hits, permission loss, connection end, pause, or restart. The stop button and `/biz auto stop <chat_id>` are the manual ends.
- Auto-reply never bypasses screening. Only local `allow` results may be sent automatically. The 100-reply ceiling is an abuse breaker, not a normal quota; reaching it ends custody and returns the current message to owner approval. The owner remains responsible for content sent during the window.
- Treat `risk_hold`, `temp_block`, `blocked`, `allowlisted`, and manual pause as local plugin controls; they do not ban or modify Telegram account contacts. A paused chat stays completely silent: no drafts, auto-replies, or owner notifications.
- A permanent local block may purge the conversation on both sides through the owner's `~/.hermes/my-telegram-helper` MTProto session (`purge_history_on_block`, default true). Temporary blocks never purge. Purge is irreversible (`revoke=true`); confirm explicitly, dry-run first, and never blindly retry a failure. The block stays if purge fails and the owner is warned.
- Purge bridge files are `purge.py` (subprocess) and `purge_chat_history.py` (Telethon). Missing helper/venv degrades to a warning; credentials are never printed.
- Purge failures must stay diagnosable. The child script guarantees one JSON line for connect, authorization, resolve, and delete failures (never a bare traceback); the bridge reports `stderr_tail` and `stdout_tail` when stdout is unparsable. Read those tails first: they name the real exception. If they are missing, the running gateway still has the pre-fix bridge — restart it before diagnosing further. Never diagnose a purge from `unparsable_output` alone. Regression coverage: `tests/test_purge_bridge.py`.
- Keep plugin code under the Hermes global plugin directory and keep runtime state under the active Hermes home in `telegram-business/state.db`.
- Protect runtime state with a private directory (`0700`) and database (`0600`); do not expose customer messages, chat IDs, or risk excerpts. Auto-reply context is memory-only (last 6 turns by default) and must not be persisted.
- Use the repository README files for configuration and test commands, and report when real Telegram acceptance has not been performed.
