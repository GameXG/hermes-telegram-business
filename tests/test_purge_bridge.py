"""Regression tests for the MTProto purge bridge.

A purge failure must stay diagnosable:

* ``purge_chat_history.py`` emits one JSON line even when ``connect()`` or
  authorization fails (a locked session DB must not produce a bare traceback).
* ``purge.py`` keeps the child's last stderr/stdout lines when stdout cannot be
  parsed, so ``unparsable_output`` is never the only clue.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import telegram_business_plugin.purge as purge_bridge

REPO_ROOT = Path(__file__).resolve().parents[1]
CHILD = REPO_ROOT / "purge_chat_history.py"


def _completed(stdout: str = "", stderr: str = "", returncode: int = 1):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def _fake_bridge(monkeypatch, completed):
    monkeypatch.setattr(purge_bridge, "_python", lambda: Path(sys.executable))
    monkeypatch.setattr(purge_bridge, "SCRIPT", CHILD)
    monkeypatch.setattr(purge_bridge.subprocess, "run", lambda *a, **k: completed)


def test_bridge_parses_last_stdout_line(monkeypatch):
    _fake_bridge(monkeypatch, _completed('noise\n{"ok": true, "sampled": 1}\n', "", 0))

    result = purge_bridge.purge_customer_chat(42, dry_run=True)

    assert result == {"ok": True, "sampled": 1}


def test_bridge_surfaces_stderr_when_stdout_unparsable(monkeypatch):
    _fake_bridge(
        monkeypatch,
        _completed(
            "Traceback (most recent call last):\nRuntimeError: child failed\n",
            "warning: deprecated\nsqlite3.OperationalError: database is locked\n",
            1,
        ),
    )

    result = purge_bridge.purge_customer_chat(42)

    assert result["error"] == "unparsable_output"
    assert result["returncode"] == 1
    assert result["stderr_tail"] == "sqlite3.OperationalError: database is locked"
    assert result["stdout_tail"] == "RuntimeError: child failed"


def test_bridge_tails_are_truncated(monkeypatch):
    _fake_bridge(
        monkeypatch,
        _completed("x" * 500 + "\n", "y" * 500 + "\n", 1),
    )

    result = purge_bridge.purge_customer_chat(42)

    assert len(result["stdout_tail"]) == 300
    assert len(result["stderr_tail"]) == 300


def _write_fake_telethon(root: Path) -> Path:
    """Create a telethon stub whose connect() fails like a locked session DB."""
    pkg = root / "telethon"
    tl = pkg / "tl"
    functions = tl / "functions"
    messages = functions / "messages"
    messages.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        "class TelegramClient:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "    async def connect(self):\n"
        "        raise RuntimeError('session database is locked')\n"
        "    async def is_user_authorized(self):\n"
        "        return True\n"
        "    async def disconnect(self):\n"
        "        pass\n"
    )
    (tl / "__init__.py").write_text("")
    (functions / "__init__.py").write_text("")
    (messages / "__init__.py").write_text(
        "class DeleteHistoryRequest:\n"
        "    def __init__(self, **kwargs):\n"
        "        pass\n"
    )
    return root


def test_child_still_prints_one_json_line_when_connect_fails(tmp_path):
    helper = tmp_path / ".hermes" / "my-telegram-helper"
    helper.mkdir(parents=True)
    (helper / "config.json").write_text(json.dumps({"api_id": 1, "api_hash": "x"}))
    stubs = _write_fake_telethon(tmp_path / "stubs")

    env = {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": str(stubs)}
    proc = subprocess.run(
        [sys.executable, str(CHILD), "123"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )

    assert proc.returncode == 1, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, proc.stdout + proc.stderr
    assert json.loads(lines[0]) == {
        "ok": False,
        "error": "RuntimeError",
        "chat_id": 123,
    }
    assert "Traceback" not in proc.stdout
