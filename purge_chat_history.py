#!/usr/bin/env python3
"""Delete one chat's history on the owner's Telegram account via MTProto.

Usage: purge_chat_history.py <chat_id> [--dry-run]

Revokes for both sides (messages.deleteHistory with revoke=true), so the
customer's client loses the conversation too. Prints a single JSON object.

Requires the my-telegram-helper session (telethon). Run with that venv's
python; never prints credentials.
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

HELPER = Path.home() / ".hermes" / "my-telegram-helper"
CONFIG = HELPER / "config.json"
SESSION = HELPER / "session.session"


async def resolve(client, chat_id: int):
    """Return an InputPeer for chat_id, tolerating missing access hashes."""
    try:
        return await client.get_input_entity(chat_id)
    except Exception:
        pass
    async for dialog in client.iter_dialogs(limit=1500):
        try:
            if int(dialog.id) == int(chat_id):
                return dialog.input_entity
        except Exception:
            continue
    return None


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("chat_id", type=int)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    from telethon import TelegramClient
    from telethon.tl.functions.messages import DeleteHistoryRequest

    cfg = json.loads(CONFIG.read_text())
    client = TelegramClient(str(SESSION), cfg["api_id"], cfg["api_hash"])
    try:
        # connect/auth are inside the guard: a locked session DB or a network
        # wobble must still emit one JSON line instead of a bare traceback.
        await client.connect()
        if not await client.is_user_authorized():
            print(json.dumps({"ok": False, "error": "session_not_authorized"}))
            return 2
        peer = await resolve(client, args.chat_id)
        if peer is None:
            print(json.dumps({"ok": False, "error": "peer_not_found", "chat_id": args.chat_id}))
            return 3
        if args.dry_run:
            count = 0
            async for _ in client.iter_messages(peer, limit=200):
                count += 1
            print(json.dumps({"ok": True, "dry_run": True, "chat_id": args.chat_id, "sampled": count}))
            return 0
        await client(DeleteHistoryRequest(peer=peer, max_id=0, revoke=True))
        print(json.dumps({"ok": True, "deleted": True, "revoke": True, "chat_id": args.chat_id}))
        return 0
    except Exception as exc:  # noqa: BLE001 - report type only, never payloads
        print(json.dumps({"ok": False, "error": type(exc).__name__, "chat_id": args.chat_id}))
        return 1
    finally:
        await client.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
