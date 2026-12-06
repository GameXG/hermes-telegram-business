"""Bridge from the Telegram Business plugin to the owner-account MTProto purge.

Deleting a whole conversation is only possible from a user account, not a bot.
We reuse the existing my-telegram-helper session (owner's account) and run the
small telethon script in its venv. Failures are reported, never raised.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict

HELPER_DIR = Path.home() / ".hermes" / "my-telegram-helper"
VENV_PYTHON = Path.home() / ".hermes" / "my-telegram-helper-venv" / "bin" / "python"
SCRIPT = Path(__file__).with_name("purge_chat_history.py")


def _python() -> Path:
    override = os.environ.get("TELEGRAM_BUSINESS_PURGE_PYTHON")
    if override:
        return Path(override)
    return VENV_PYTHON


def purge_customer_chat(chat_id: int, *, timeout: float = 120.0, dry_run: bool = False) -> Dict[str, Any]:
    """Delete the chat history for both sides. Returns a JSON-ish result dict."""
    python = _python()
    if not python.exists() or not SCRIPT.exists():
        return {"ok": False, "error": "purge_runtime_missing"}
    cmd = [str(python), str(SCRIPT), str(int(chat_id))]
    if dry_run:
        cmd.append("--dry-run")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout"}
    except Exception as exc:  # noqa: BLE001 - surface the type only
        return {"ok": False, "error": type(exc).__name__}
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    if lines:
        try:
            return json.loads(lines[-1])
        except json.JSONDecodeError:
            pass
    # Keep the real reason visible: the child's traceback used to be discarded,
    # leaving only "unparsable_output" with no way to diagnose.
    tail = ""
    for line in reversed((proc.stderr or "").splitlines()):
        if line.strip():
            tail = line.strip()[:300]
            break
    return {"ok": False, "error": "unparsable_output", "returncode": proc.returncode,
            "stderr_tail": tail, "stdout_tail": (lines[-1][:300] if lines else "")}
