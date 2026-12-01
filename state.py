"""Plugin-owned SQLite state for Telegram Business Mode.

Plugin tables live in the plugin's own database file
(``<HERMES_HOME>/telegram-business/state.db``) — the plugin never touches
Hermes' core ``state.db`` schema:

  business_connections — one row per Telegram Business account that linked
    the bot via BotFather Business Mode. Updated by BusinessConnection
    updates (established / edited / ended).

  business_drafts — pending owner-approval drafts. Created when a customer
    messages a connected chat and the manager produces a candidate reply;
    resolved when the owner taps Send / Edit / Discard, a risk hold blocks it,
    or when it expires.

  business_chat_controls — durable per-chat screening and enforcement state.
  business_risk_events — screening and owner-action audit trail subject to
    the configured retention window.

  business_auto_sessions — one row per explicitly started, time-limited
    auto-reply window. The row bounds the window and counts sends only for
    the abuse ceiling; conversation context itself stays in memory.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS business_owner_languages (
    owner_user_id TEXT PRIMARY KEY,
    language_code TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS business_connections (
    connection_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    owner_chat_id TEXT NOT NULL,
    can_reply INTEGER NOT NULL DEFAULT 0,
    can_delete_all_messages INTEGER NOT NULL DEFAULT 0,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    auto_draft INTEGER NOT NULL DEFAULT 1,
    paused_chats TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_biz_conn_owner
    ON business_connections(owner_user_id);

CREATE TABLE IF NOT EXISTS business_drafts (
    draft_id INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id TEXT NOT NULL,
    owner_chat_id TEXT NOT NULL,
    customer_chat_id TEXT NOT NULL,
    customer_msg_id TEXT,
    customer_text TEXT NOT NULL,
    draft_text TEXT NOT NULL,
    owner_draft_text TEXT,
    customer_language_code TEXT,
    owner_language_code TEXT,
    customer_is_premium INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    owner_message_id TEXT,
    final_sent_text TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_biz_drafts_conn_customer
    ON business_drafts(connection_id, customer_chat_id, status);

CREATE TABLE IF NOT EXISTS business_chat_controls (
    connection_id TEXT NOT NULL,
    customer_chat_id TEXT NOT NULL,
    screening_state TEXT NOT NULL DEFAULT 'active',
    enforcement_state TEXT NOT NULL DEFAULT 'none',
    blocked_until REAL,
    reason_code TEXT,
    source TEXT,
    last_risk_event_id INTEGER,
    updated_at REAL NOT NULL,
    PRIMARY KEY (connection_id, customer_chat_id)
);

CREATE INDEX IF NOT EXISTS idx_biz_controls_enforcement
    ON business_chat_controls(enforcement_state, blocked_until);

CREATE TABLE IF NOT EXISTS business_risk_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id TEXT NOT NULL,
    customer_chat_id TEXT NOT NULL,
    customer_msg_id TEXT,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,
    risk_score REAL NOT NULL,
    confidence REAL NOT NULL,
    rule_hits TEXT NOT NULL DEFAULT '[]',
    result_json TEXT NOT NULL DEFAULT '{}',
    message_excerpt TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL,
    decision TEXT NOT NULL,
    actor TEXT,
    created_at REAL NOT NULL,
    resolved_at REAL
);

CREATE INDEX IF NOT EXISTS idx_biz_risk_conn_chat
    ON business_risk_events(connection_id, customer_chat_id, created_at);

CREATE TABLE IF NOT EXISTS business_auto_sessions (
    session_id INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id TEXT NOT NULL,
    customer_chat_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    started_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    ended_at REAL,
    end_reason TEXT,
    reply_count INTEGER NOT NULL DEFAULT 0,
    last_reply_at REAL,
    source TEXT
);

CREATE INDEX IF NOT EXISTS idx_biz_auto_active
    ON business_auto_sessions(connection_id, customer_chat_id, ended_at);

CREATE INDEX IF NOT EXISTS idx_biz_auto_expiry
    ON business_auto_sessions(ended_at, expires_at);
"""


class BusinessStateDB:
    """Thread-safe SQLite store for connections + drafts."""

    def __init__(self, db_path: Path) -> None:
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Customer messages, drafts, chat IDs, and risk excerpts are sensitive
        # at rest. Enforce private permissions on both the directory and DB;
        # this also repairs files created under a permissive process umask.
        db_path.parent.chmod(0o700)
        if db_path.is_symlink():
            raise ValueError("Telegram Business state database must not be a symlink")
        if db_path.exists():
            db_path.chmod(0o600)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        db_path.chmod(0o600)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(business_connections)")}
            if "can_delete_all_messages" not in columns:
                self._conn.execute("ALTER TABLE business_connections ADD COLUMN can_delete_all_messages INTEGER NOT NULL DEFAULT 0")
            draft_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(business_drafts)")}
            for name, definition in (
                ("owner_draft_text", "TEXT"),
                ("customer_language_code", "TEXT"),
                ("owner_language_code", "TEXT"),
                ("customer_is_premium", "INTEGER NOT NULL DEFAULT 0"),
                ("auto_session_id", "INTEGER"),
            ):
                if name not in draft_columns:
                    self._conn.execute(
                        f"ALTER TABLE business_drafts ADD COLUMN {name} {definition}"
                    )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Connections
    # ------------------------------------------------------------------

    def upsert_telegram_business_connection(
        self,
        *,
        connection_id: str,
        owner_user_id: str,
        owner_chat_id: str,
        can_reply: bool,
        is_enabled: bool,
        can_delete_all_messages: bool = False,
    ) -> None:
        """Insert or update a connection row.

        Preserves ``auto_draft`` and ``paused_chats`` across updates so the
        owner's preferences survive Telegram re-issuing the connection.
        """
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO business_connections (
                    connection_id, owner_user_id, owner_chat_id,
                    can_reply, is_enabled, auto_draft, paused_chats,
                    created_at, updated_at, can_delete_all_messages
                ) VALUES (?, ?, ?, ?, ?, 1, '[]', ?, ?, ?)
                ON CONFLICT(connection_id) DO UPDATE SET
                    owner_user_id = excluded.owner_user_id,
                    owner_chat_id = excluded.owner_chat_id,
                    can_reply = excluded.can_reply,
                    is_enabled = excluded.is_enabled,
                    can_delete_all_messages = excluded.can_delete_all_messages,
                    updated_at = excluded.updated_at
                """,
                (
                    str(connection_id), str(owner_user_id), str(owner_chat_id),
                    1 if can_reply else 0, 1 if is_enabled else 0, now, now,
                    int(can_delete_all_messages),
                ),
            )
            self._conn.commit()

    def owner_language(self, owner_user_id: str, language_code: Optional[str] = None) -> str:
        """Remember Telegram's latest supplied language; absent fields preserve it."""
        with self._lock:
            if isinstance(language_code, str) and language_code:
                self._conn.execute(
                    "INSERT INTO business_owner_languages VALUES (?, ?) "
                    "ON CONFLICT(owner_user_id) DO UPDATE SET language_code = excluded.language_code",
                    (str(owner_user_id), language_code),
                )
                self._conn.commit()
            row = self._conn.execute(
                "SELECT language_code FROM business_owner_languages WHERE owner_user_id = ?",
                (str(owner_user_id),),
            ).fetchone()
        return row[0] if row else "en"

    @staticmethod
    def _conn_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["paused_chats"] = json.loads(d.get("paused_chats") or "[]")
        except (TypeError, ValueError):
            d["paused_chats"] = []
        d["can_reply"] = bool(d.get("can_reply"))
        d["can_delete_all_messages"] = bool(d.get("can_delete_all_messages"))
        d["is_enabled"] = bool(d.get("is_enabled"))
        d["auto_draft"] = bool(d.get("auto_draft", 1))
        return d

    def get_telegram_business_connection(
        self, connection_id: str
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_connections WHERE connection_id = ?",
                (str(connection_id),),
            ).fetchone()
        return self._conn_row_to_dict(row) if row is not None else None

    def list_telegram_business_connections(
        self, *, owner_user_id: Optional[str] = None, enabled_only: bool = True
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM business_connections"
        clauses: List[str] = []
        params: List[Any] = []
        if owner_user_id is not None:
            clauses.append("owner_user_id = ?")
            params.append(str(owner_user_id))
        if enabled_only:
            clauses.append("is_enabled = 1")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._conn_row_to_dict(r) for r in rows]

    def set_telegram_business_auto_draft(
        self, connection_id: str, *, auto_draft: bool
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE business_connections SET auto_draft = ?, updated_at = ? "
                "WHERE connection_id = ?",
                (1 if auto_draft else 0, time.time(), str(connection_id)),
            )
            self._conn.commit()

    def set_telegram_business_paused_chats(
        self, connection_id: str, paused_chats: List[str]
    ) -> None:
        payload = json.dumps([str(c) for c in (paused_chats or [])])
        with self._lock:
            self._conn.execute(
                "UPDATE business_connections SET paused_chats = ?, updated_at = ? "
                "WHERE connection_id = ?",
                (payload, time.time(), str(connection_id)),
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Timed auto-reply (custody) sessions.
    # ------------------------------------------------------------------

    def start_telegram_business_auto_session(
        self,
        *,
        connection_id: str,
        customer_chat_id: str,
        owner_user_id: str,
        duration_seconds: float,
        source: str = "draft_button",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Open a new custody session for one customer chat.

        A live window is never replaced (so a second button tap cannot orphan
        it); an expired-but-open row is closed first. Returns ``{}`` when a
        live window already exists.
        """
        started = now if now is not None else time.time()
        expires = started + max(1.0, float(duration_seconds))
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM business_auto_sessions "
                "WHERE connection_id = ? AND customer_chat_id = ? "
                "AND ended_at IS NULL ORDER BY session_id DESC LIMIT 1",
                (str(connection_id), str(customer_chat_id)),
            ).fetchone()
            if existing is not None:
                if float(existing["expires_at"]) > started:
                    # A live window already owns this chat; never let a
                    # second tap replace it and orphan its panel.
                    return {}
                self._conn.execute(
                    "UPDATE business_auto_sessions SET ended_at = ?, "
                    "end_reason = 'expired' WHERE session_id = ? "
                    "AND ended_at IS NULL",
                    (started, int(existing["session_id"])),
                )
            cur = self._conn.execute(
                """
                INSERT INTO business_auto_sessions (
                    connection_id, customer_chat_id, owner_user_id,
                    started_at, expires_at, reply_count, source
                ) VALUES (?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    str(connection_id), str(customer_chat_id),
                    str(owner_user_id), started, expires, str(source),
                ),
            )
            self._conn.commit()
            session_id = int(cur.lastrowid or 0)
        return self.get_telegram_business_auto_session(session_id) or {}

    def get_telegram_business_auto_session(
        self, session_id: int
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_auto_sessions WHERE session_id = ?",
                (int(session_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_active_telegram_business_auto_session(
        self,
        connection_id: str,
        customer_chat_id: str,
        *,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return the live session, closing it first when its window elapsed."""
        cutoff = now if now is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_auto_sessions "
                "WHERE connection_id = ? AND customer_chat_id = ? "
                "AND ended_at IS NULL ORDER BY session_id DESC LIMIT 1",
                (str(connection_id), str(customer_chat_id)),
            ).fetchone()
            if row is not None and float(row["expires_at"]) <= cutoff:
                self._conn.execute(
                    "UPDATE business_auto_sessions SET ended_at = ?, end_reason = 'expired' "
                    "WHERE session_id = ? AND ended_at IS NULL",
                    (cutoff, int(row["session_id"])),
                )
                self._conn.commit()
                return None
        return dict(row) if row is not None else None

    def claim_telegram_business_auto_reply(
        self,
        session_id: int,
        *,
        max_replies: int,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically reserve one auto-reply slot inside a live session.

        The 100-reply ceiling is an abuse breaker, not a regular quota: the
        session normally ends only when its wall-clock window expires.
        """
        cutoff = now if now is not None else time.time()
        ceiling = max(1, int(max_replies))
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_auto_sessions SET reply_count = reply_count + 1, "
                "last_reply_at = ? WHERE session_id = ? AND ended_at IS NULL "
                "AND expires_at > ? AND reply_count < ?",
                (cutoff, int(session_id), cutoff, ceiling),
            )
            self._conn.commit()
            if not cur.rowcount:
                return None
            row = self._conn.execute(
                "SELECT * FROM business_auto_sessions WHERE session_id = ?",
                (int(session_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def end_telegram_business_auto_session(
        self,
        session_id: int,
        *,
        reason: str,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Close one open session and return its prior row (once)."""
        ended = now if now is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_auto_sessions "
                "WHERE session_id = ? AND ended_at IS NULL",
                (int(session_id),),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE business_auto_sessions SET ended_at = ?, end_reason = ? "
                "WHERE session_id = ? AND ended_at IS NULL",
                (ended, str(reason), int(session_id)),
            )
            self._conn.commit()
        return dict(row)

    def end_telegram_business_auto_sessions_for_chat(
        self,
        connection_id: str,
        customer_chat_id: str,
        *,
        reason: str,
        now: Optional[float] = None,
    ) -> int:
        ended = now if now is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_auto_sessions SET ended_at = ?, end_reason = ? "
                "WHERE connection_id = ? AND customer_chat_id = ? AND ended_at IS NULL",
                (ended, str(reason), str(connection_id), str(customer_chat_id)),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def end_telegram_business_auto_sessions_for_connection(
        self,
        connection_id: str,
        *,
        reason: str,
        now: Optional[float] = None,
    ) -> int:
        ended = now if now is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_auto_sessions SET ended_at = ?, end_reason = ? "
                "WHERE connection_id = ? AND ended_at IS NULL",
                (ended, str(reason), str(connection_id)),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def end_all_telegram_business_auto_sessions(
        self, *, reason: str, now: Optional[float] = None
    ) -> int:
        ended = now if now is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_auto_sessions SET ended_at = ?, end_reason = ? "
                "WHERE ended_at IS NULL",
                (ended, str(reason)),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def expire_telegram_business_auto_sessions(
        self, *, now: Optional[float] = None
    ) -> int:
        cutoff = now if now is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_auto_sessions SET ended_at = ?, end_reason = 'expired' "
                "WHERE ended_at IS NULL AND expires_at <= ?",
                (cutoff, cutoff),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def list_active_telegram_business_auto_sessions(
        self,
        *,
        connection_ids: Optional[List[str]] = None,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        cutoff = now if now is not None else time.time()
        sql = (
            "SELECT * FROM business_auto_sessions "
            "WHERE ended_at IS NULL AND expires_at > ?"
        )
        params: List[Any] = [cutoff]
        if connection_ids:
            marks = ",".join("?" for _ in connection_ids)
            sql += f" AND connection_id IN ({marks})"
            params.extend(str(value) for value in connection_ids)
        sql += " ORDER BY started_at DESC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def has_auto_draft_for_customer_message(
        self, connection_id: str, customer_msg_id: Optional[str]
    ) -> bool:
        """Return whether this customer message was already auto-answered."""
        if customer_msg_id is None or str(customer_msg_id) == "":
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM business_drafts "
                "WHERE connection_id = ? AND customer_msg_id = ? "
                "AND auto_session_id IS NOT NULL LIMIT 1",
                (str(connection_id), str(customer_msg_id)),
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Per-chat screening and enforcement state.
    # ------------------------------------------------------------------

    def get_telegram_business_chat_control(
        self, connection_id: str, customer_chat_id: str
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_chat_controls "
                "WHERE connection_id = ? AND customer_chat_id = ?",
                (str(connection_id), str(customer_chat_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    def set_telegram_business_chat_control(
        self,
        connection_id: str,
        customer_chat_id: str,
        *,
        screening_state: Optional[str] = None,
        enforcement_state: Optional[str] = None,
        blocked_until: Optional[float] = None,
        reason_code: Optional[str] = None,
        source: Optional[str] = None,
        last_risk_event_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        allowed_screening = {"active", "risk_hold", "manual_pause"}
        allowed_enforcement = {"none", "temp_block", "blocked", "allowlisted"}
        if screening_state is not None and screening_state not in allowed_screening:
            raise ValueError(f"invalid screening state: {screening_state}")
        if enforcement_state is not None and enforcement_state not in allowed_enforcement:
            raise ValueError(f"invalid enforcement state: {enforcement_state}")
        current = self.get_telegram_business_chat_control(connection_id, customer_chat_id)
        values = {
            "screening_state": screening_state or (current or {}).get("screening_state", "active"),
            "enforcement_state": enforcement_state or (current or {}).get("enforcement_state", "none"),
            "blocked_until": blocked_until if blocked_until is not None else (current or {}).get("blocked_until"),
            "reason_code": reason_code if reason_code is not None else (current or {}).get("reason_code"),
            "source": source if source is not None else (current or {}).get("source"),
            "last_risk_event_id": (
                last_risk_event_id if last_risk_event_id is not None
                else (current or {}).get("last_risk_event_id")
            ),
        }
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO business_chat_controls (
                    connection_id, customer_chat_id, screening_state,
                    enforcement_state, blocked_until, reason_code, source,
                    last_risk_event_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id, customer_chat_id) DO UPDATE SET
                    screening_state = excluded.screening_state,
                    enforcement_state = excluded.enforcement_state,
                    blocked_until = excluded.blocked_until,
                    reason_code = excluded.reason_code,
                    source = excluded.source,
                    last_risk_event_id = excluded.last_risk_event_id,
                    updated_at = excluded.updated_at
                """,
                (
                    str(connection_id), str(customer_chat_id), values["screening_state"],
                    values["enforcement_state"], values["blocked_until"],
                    values["reason_code"], values["source"],
                    values["last_risk_event_id"], now,
                ),
            )
            self._conn.commit()
        return self.get_telegram_business_chat_control(connection_id, customer_chat_id) or {}

    def list_telegram_business_chat_controls(
        self, *, connection_ids: Optional[List[str]] = None
    ) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM business_chat_controls"
        params: List[Any] = []
        if connection_ids:
            marks = ",".join("?" for _ in connection_ids)
            sql += f" WHERE connection_id IN ({marks})"
            params.extend(str(value) for value in connection_ids)
        sql += " ORDER BY updated_at DESC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def clear_telegram_business_chat_control(
        self, connection_id: str, customer_chat_id: str, *, actor: str = "owner"
    ) -> Optional[Dict[str, Any]]:
        """Return a chat to active processing and clear local enforcement."""
        with self._lock:
            self._conn.execute(
                "UPDATE business_chat_controls SET screening_state = 'active', "
                "enforcement_state = 'none', blocked_until = NULL, "
                "reason_code = NULL, source = ?, updated_at = ? "
                "WHERE connection_id = ? AND customer_chat_id = ?",
                (str(actor), time.time(), str(connection_id), str(customer_chat_id)),
            )
            self._conn.commit()
        return self.get_telegram_business_chat_control(connection_id, customer_chat_id)

    def create_telegram_business_risk_event(
        self,
        *,
        connection_id: str,
        customer_chat_id: str,
        customer_msg_id: Optional[str],
        category: str,
        severity: str,
        risk_score: float,
        confidence: float,
        rule_hits: List[str],
        result_json: Dict[str, Any],
        message_excerpt: str,
        content_hash: str,
        decision: str,
        actor: Optional[str] = None,
    ) -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO business_risk_events (
                    connection_id, customer_chat_id, customer_msg_id,
                    category, severity, risk_score, confidence, rule_hits,
                    result_json, message_excerpt, content_hash, decision,
                    actor, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(connection_id), str(customer_chat_id),
                    str(customer_msg_id) if customer_msg_id is not None else None,
                    str(category), str(severity), float(risk_score), float(confidence),
                    json.dumps(rule_hits or [], ensure_ascii=False),
                    json.dumps(result_json or {}, ensure_ascii=False),
                    str(message_excerpt or "")[:600], str(content_hash), str(decision),
                    actor, now,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def list_telegram_business_risk_events(
        self, connection_id: str, customer_chat_id: str, *, limit: int = 10
    ) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM business_risk_events "
                "WHERE connection_id = ? AND customer_chat_id = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (str(connection_id), str(customer_chat_id), max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_telegram_business_risk_event(self, event_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_risk_events WHERE event_id = ?",
                (int(event_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def resolve_telegram_business_risk_event(self, event_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE business_risk_events SET resolved_at = ? "
                "WHERE event_id = ? AND resolved_at IS NULL",
                (time.time(), int(event_id)),
            )
            self._conn.commit()

    def set_telegram_business_risk_event_actor(self, event_id: int, actor: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE business_risk_events SET actor = ? WHERE event_id = ?",
                (str(actor), int(event_id)),
            )
            self._conn.commit()

    def block_pending_telegram_business_drafts(
        self, connection_id: str, customer_chat_id: str
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_drafts SET status = 'risk_blocked', updated_at = ? "
                "WHERE connection_id = ? AND customer_chat_id = ? AND status = 'pending'",
                (time.time(), str(connection_id), str(customer_chat_id)),
            )
            self._conn.commit()
            return int(cur.rowcount)

    def resolve_pending_telegram_business_drafts(
        self,
        connection_id: str,
        customer_chat_id: str,
        *,
        status: str = "discarded",
    ) -> int:
        """Close every pending draft for a chat (used by pause/custody)."""
        if status not in {"discarded", "superseded", "risk_blocked"}:
            raise ValueError(f"invalid pending draft resolution: {status}")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_drafts SET status = ?, updated_at = ? "
                "WHERE connection_id = ? AND customer_chat_id = ? AND status = 'pending'",
                (str(status), time.time(), str(connection_id), str(customer_chat_id)),
            )
            self._conn.commit()
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Drafts
    # ------------------------------------------------------------------

    def create_telegram_business_draft(
        self,
        *,
        connection_id: str,
        owner_chat_id: str,
        customer_chat_id: str,
        customer_msg_id: Optional[str],
        customer_text: str,
        draft_text: str,
        owner_draft_text: Optional[str] = None,
        customer_language_code: Optional[str] = None,
        owner_language_code: Optional[str] = None,
        customer_is_premium: bool = False,
        auto_session_id: Optional[int] = None,
        ttl_seconds: float = 86400.0,
    ) -> int:
        """Insert a pending draft row and return its draft_id.

        Any prior pending drafts for the same (connection, customer_chat)
        are marked superseded so only one Send button is ever live per
        conversation.
        """
        now = time.time()
        with self._lock:
            control = self._conn.execute(
                "SELECT screening_state, enforcement_state, blocked_until "
                "FROM business_chat_controls WHERE connection_id = ? "
                "AND customer_chat_id = ?",
                (str(connection_id), str(customer_chat_id)),
            ).fetchone()
            if control is not None:
                blocked_until = control["blocked_until"]
                temp_active = (
                    control["enforcement_state"] == "temp_block"
                    and blocked_until is not None
                    and float(blocked_until) > now
                )
                if (
                    control["screening_state"] in {"risk_hold", "manual_pause"}
                    or control["enforcement_state"] == "blocked"
                    or temp_active
                ):
                    return 0
            self._conn.execute(
                "UPDATE business_drafts SET status = 'superseded', updated_at = ? "
                "WHERE connection_id = ? AND customer_chat_id = ? AND status = 'pending'",
                (now, str(connection_id), str(customer_chat_id)),
            )
            cur = self._conn.execute(
                """
                INSERT INTO business_drafts (
                    connection_id, owner_chat_id, customer_chat_id,
                    customer_msg_id, customer_text, draft_text,
                    owner_draft_text, customer_language_code, owner_language_code,
                    customer_is_premium, auto_session_id, status,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (
                    str(connection_id), str(owner_chat_id), str(customer_chat_id),
                    str(customer_msg_id) if customer_msg_id is not None else None,
                    customer_text, draft_text,
                    owner_draft_text,
                    str(customer_language_code) if customer_language_code else None,
                    str(owner_language_code) if owner_language_code else None,
                    int(customer_is_premium),
                    int(auto_session_id) if auto_session_id is not None else None,
                    now, now, now + max(60.0, float(ttl_seconds)),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def get_telegram_business_draft(self, draft_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_drafts WHERE draft_id = ?",
                (int(draft_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def set_telegram_business_draft_owner_message(
        self, draft_id: int, owner_message_id: str
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE business_drafts SET owner_message_id = ?, updated_at = ? "
                "WHERE draft_id = ?",
                (str(owner_message_id), time.time(), int(draft_id)),
            )
            self._conn.commit()

    def set_telegram_business_draft_auto_session(
        self, draft_id: int, session_id: int
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE business_drafts SET auto_session_id = ?, updated_at = ? "
                "WHERE draft_id = ?",
                (int(session_id), time.time(), int(draft_id)),
            )
            self._conn.commit()

    def clear_telegram_business_draft_auto_session(self, draft_id: int) -> None:
        """Downgrade a failed auto-send row back to a normal manual draft."""
        with self._lock:
            self._conn.execute(
                "UPDATE business_drafts SET auto_session_id = NULL, updated_at = ? "
                "WHERE draft_id = ?",
                (time.time(), int(draft_id)),
            )
            self._conn.commit()

    def resolve_telegram_business_draft(
        self,
        draft_id: int,
        *,
        status: str,
        final_sent_text: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically mark a draft sent / edited / discarded / expired.

        Returns the prior row, or None if the draft no longer exists or was
        already resolved (so callbacks for stale buttons no-op safely).
        """
        if status not in {"sent", "edited", "discarded", "expired", "risk_blocked"}:
            raise ValueError(f"invalid business draft status: {status}")
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_drafts WHERE draft_id = ? "
                "AND status IN ('pending', 'sending', 'awaiting_edit')",
                (int(draft_id),),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE business_drafts SET status = ?, "
                "final_sent_text = COALESCE(?, final_sent_text), "
                "updated_at = ? WHERE draft_id = ?",
                (status, final_sent_text, now, int(draft_id)),
            )
            self._conn.commit()
            return dict(row)

    def claim_telegram_business_draft_for_send(
        self, draft_id: int, *, now: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """Atomically claim a live pending draft for one outbound send."""
        cutoff = now if now is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM business_drafts WHERE draft_id = ? AND status = 'pending'",
                (int(draft_id),),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= cutoff:
                self._conn.execute(
                    "UPDATE business_drafts SET status = 'expired', updated_at = ? "
                    "WHERE draft_id = ? AND status = 'pending'",
                    (cutoff, int(draft_id)),
                )
                self._conn.commit()
                return None
            self._conn.execute(
                "UPDATE business_drafts SET status = 'sending', updated_at = ? "
                "WHERE draft_id = ? AND status = 'pending'",
                (cutoff, int(draft_id)),
            )
            self._conn.commit()
            return dict(row)

    def release_telegram_business_draft_send(self, draft_id: int) -> bool:
        """Return a failed send claim to pending, if it is still owned."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_drafts SET status = 'pending', updated_at = ? "
                "WHERE draft_id = ? AND status = 'sending'",
                (time.time(), int(draft_id)),
            )
            self._conn.commit()
            return bool(cur.rowcount)

    def mark_telegram_business_draft_awaiting_edit(self, draft_id: int) -> bool:
        """Reserve a pending draft for the owner's one-message edit flow."""
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_drafts SET status = 'awaiting_edit', updated_at = ? "
                "WHERE draft_id = ? AND status = 'pending' AND expires_at > ?",
                (now, int(draft_id), now),
            )
            self._conn.commit()
            return bool(cur.rowcount)

    def get_pending_telegram_business_drafts_for_owner(
        self, owner_chat_id: str
    ) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM business_drafts WHERE owner_chat_id = ? "
                "AND status = 'pending' ORDER BY created_at ASC",
                (str(owner_chat_id),),
            ).fetchall()
        return [dict(r) for r in rows]

    def expire_telegram_business_drafts(self, *, now: Optional[float] = None) -> int:
        cutoff = now if now is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE business_drafts SET status = 'expired', updated_at = ? "
                "WHERE status IN ('pending', 'awaiting_edit') AND expires_at < ?",
                (cutoff, cutoff),
            )
            stale_send = self._conn.execute(
                "UPDATE business_drafts SET status = 'expired', updated_at = ? "
                "WHERE status = 'sending' AND updated_at < ?",
                (cutoff, cutoff - 300.0),
            )
            self._conn.commit()
            return int(cur.rowcount) + int(stale_send.rowcount)

    def purge_telegram_business_data(
        self, *, older_than_seconds: float, now: Optional[float] = None
    ) -> int:
        """Delete old message-bearing records outside active draft workflows."""
        cutoff = (now if now is not None else time.time()) - max(0.0, float(older_than_seconds))
        with self._lock:
            drafts = self._conn.execute(
                "DELETE FROM business_drafts "
                "WHERE status IN ('sent', 'edited', 'discarded', 'expired', 'risk_blocked', 'superseded', 'sending') "
                "AND updated_at < ?",
                (cutoff,),
            )
            events = self._conn.execute(
                "DELETE FROM business_risk_events "
                "WHERE created_at < ?",
                (cutoff,),
            )
            sessions = self._conn.execute(
                "DELETE FROM business_auto_sessions "
                "WHERE (ended_at IS NOT NULL AND ended_at < ?) "
                "OR (ended_at IS NULL AND expires_at < ?)",
                (cutoff, cutoff),
            )
            controls = self._conn.execute(
                "DELETE FROM business_chat_controls "
                "WHERE connection_id NOT IN (SELECT connection_id FROM business_connections) "
                "OR connection_id IN ("
                "SELECT connection_id FROM business_connections "
                "WHERE is_enabled = 0 AND updated_at < ?"
                ")",
                (cutoff,),
            )
            connections = self._conn.execute(
                "DELETE FROM business_connections WHERE is_enabled = 0 AND updated_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            return (
                int(drafts.rowcount) + int(events.rowcount)
                + int(sessions.rowcount)
                + int(controls.rowcount) + int(connections.rowcount)
            )
