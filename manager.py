"""Telegram Business Mode (Secretary Bots) — owner-approved drafting.

When a Telegram Business account owner connects this bot via BotFather's
Business Mode, the bot starts receiving messages addressed to the owner
in chats the owner has whitelisted. This module turns those incoming
customer messages into drafted replies that the owner approves before
they go out. The owner can also explicitly start a time-limited auto-reply
window for one chat; it still screens every message and stops on expiry,
risk findings, or failures.

User flow (the simplest path that works end-to-end):

  1. Owner enables Business Mode in BotFather and connects this bot.
     → bot receives ``BusinessConnection`` update, persists it, DMs the
     owner an onboarding message with a quick how-it-works summary.

  2. Customer messages the owner in a chat covered by the connection.
     → bot debounces ``debounce_seconds`` (default 8s) to coalesce
     typing bursts, then drafts a single reply using the most-recent
     customer text.
     → bot DMs the draft to the *owner's* chat with this bot, with
     inline buttons: [✓ Send]  [✎ Edit]  [✕ Discard].

  3. Owner taps:
       Send    → bot sends the draft to the customer chat using
                 ``business_connection_id``. Owner gets a "✓ Sent" confirmation.
       Edit    → bot replies "send me the text you want delivered" and
                 captures the owner's next text DM as the outgoing reply.
       Discard → draft dropped, nothing goes to the customer.
       Send & auto → the current draft is sent and a fixed auto-reply
                 window opens for that chat. Every incoming message is
                 still screened; the window ends on time, risk, or failure.

The owner is always in control: ``can_reply`` from Telegram is required
for the Send button to appear, ``/biz pause`` globally suspends drafting,
and per-chat pauses live in ``telegram_business_connections.paused_chats``.

State lives in two SQLite tables in the plugin's own database file
(``<HERMES_HOME>/telegram-business/state.db``) — see ``state.py`` for the
schema. Hermes' core state.db is never touched.

This module is glued onto the Hermes Telegram adapter by ``__init__.py``
via ``ctx.register_telegram_handler`` — the adapter invokes the plugin's
factory at connect() time and the factory wires PTB update handlers plus
an inline-button callback prefix (``bd:`` for "business draft"). The host
adapter owns all Telegram I/O — this module just calls back into it for
sending.
"""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Dict, List, Optional

try:  # package import
    from .purge import purge_customer_chat
except ImportError:  # pragma: no cover - bare-module load used by the plugin loader
    try:
        from purge import purge_customer_chat  # type: ignore
    except ImportError:  # purge support absent: feature degrades to a no-op
        purge_customer_chat = None  # type: ignore

try:
    from .screening import (
        ScreeningResult,
        combine_results,
        content_hash,
        outbound_reply_violation,
        scan_keywords,
    )
except ImportError:  # pragma: no cover - bare-module plugin loading
    from screening import (
        ScreeningResult,
        combine_results,
        content_hash,
        outbound_reply_violation,
        scan_keywords,
    )

logger = logging.getLogger(__name__)


# Callback-data prefixes for the inline buttons. Keep them short — Telegram
# caps callback_data at 64 bytes.
CALLBACK_PREFIX = "bd:"
RISK_CALLBACK_PREFIX = "br:"


# Choice values rendered on the inline keyboard.
CHOICE_SEND = "send"
CHOICE_EDIT = "edit"
CHOICE_DISCARD = "discard"
CHOICE_AUTO = "auto"
CHOICE_PAUSE = "pause"
CHOICE_RESUME = "resume"
CHOICE_STOP = "stop"

RISK_RESUME = "resume"
RISK_TEMP_BLOCK = "temp"
RISK_BLOCK = "block"
RISK_ALLOW = "allow"
PLUGIN_VERSION = "1.2.0"


def _is_chinese(language: Optional[str]) -> bool:
    """Return whether a Telegram language code should use Chinese UI text."""
    return str(language or "").lower().startswith("zh")


def _localized(language: Optional[str], english: str, chinese: str) -> str:
    return chinese if _is_chinese(language) else english


def _risk_label(code: Optional[str], language: Optional[str]) -> str:
    if not _is_chinese(language):
        return code or "unknown"
    return {
        "benign": "正常", "scam": "诈骗", "phishing": "钓鱼", "advertising": "广告",
        "spam": "垃圾信息", "other": "其他", "risk": "风险",
        "owner_command": "主人手动设置", "owner_allowlist": "主人白名单",
    }.get(code, "未知")


def _language_family(language: Optional[str]) -> Optional[str]:
    normalized = str(language or "").strip().lower().replace("_", "-")
    return normalized.split("-", 1)[0] if normalized else None


def _languages_differ(first: Optional[str], second: Optional[str]) -> bool:
    first_family = _language_family(first)
    second_family = _language_family(second)
    return bool(first_family and second_family and first_family != second_family)


# Onboarding text the bot DMs the owner the first time a BusinessConnection
# arrives. Plain text (Telegram MarkdownV2 escaping is fragile, and this
# message is content-stable enough to hand-author).
ONBOARDING_MESSAGE = (
    "🤝 You've connected me as your Telegram Business assistant.\n\n"
    "Here's how it works:\n"
    "• When someone messages you in a chat I have access to, I'll draft "
    "a reply and send it to you here.\n"
    "• You'll see [✓ Send] [✎ Edit] [✕ Discard] buttons. Outside a timed "
    "auto-reply window you start, nothing goes to your contact until you "
    "tap Send.\n"
    "• Tap Edit to override the draft with your own wording.\n"
    "• Tap Discard to drop the draft entirely.\n"
    "• Tap 🚀 Send & auto to send this draft and let me answer that chat "
    "automatically for a limited time (10 minutes by default). It stops on "
    "time, risk findings, or failures.\n"
    "• Tap ⏸ Pause this chat to stop all drafts and auto-replies for that "
    "customer; paused chats stay completely silent.\n\n"
    "Useful commands:\n"
    "  /biz             — show status and active connections\n"
    "  /biz pause       — pause drafting for every chat\n"
    "  /biz resume      — resume drafting\n"
    "  /biz off <chat_id> — pause one chat (stays completely silent)\n"
    "  /biz auto stop <chat_id> — stop a timed auto-reply window\n\n"
    "Risk controls: /biz risk list · /biz block <chat_id> · /biz unblock <chat_id>\n\n"
    "Outside a window you explicitly start, every reply is yours to approve."
)


# ---------------------------------------------------------------------------
# Type aliases for the adapter callbacks the manager depends on.
# Defined as Callables so this module stays import-light and decoupled
# from the rest of the telegram.py module.
# ---------------------------------------------------------------------------

# Generates a draft reply text for a given customer message.
# Returns the draft text, or raises on failure.
DraftGenerator = Callable[[str, str], Awaitable[str]]  # (customer_text, customer_chat_id) -> draft
LocalizedDraftGenerator = Callable[
    [str, str, str, str], Awaitable[Any]
]  # text, chat, owner language, customer language -> {owner_text, customer_text}
AutoDraftGenerator = Callable[
    [str, str, str, str, List[Dict[str, str]]], Awaitable[Any]
]  # text, chat, owner language, customer language, history -> localized draft

# Sends a message to a chat. For owner DMs, business_connection_id is None.
# For customer chats reached via business mode, business_connection_id is set.
SendMessage = Callable[..., Awaitable[Any]]  # delegates to bot.send_message kwargs


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class BusinessModeManager:
    """Owns Business Mode state and orchestrates drafting + approval.

    One instance per Telegram adapter. The adapter wires up handlers in
    ``connect()`` and calls into this manager for every business update.
    """

    def __init__(
        self,
        *,
        session_db: Any,
        send_message: SendMessage,
        draft_generator: DraftGenerator,
        localized_draft_generator: Optional[LocalizedDraftGenerator] = None,
        debounce_seconds: float = 8.0,
        draft_ttl_hours: float = 24.0,
        max_customer_text_chars: int = 4000,
        risk_classifier: Optional[Callable[[str], Awaitable[Any]]] = None,
        localized_risk_classifier: Optional[Callable[[str, str], Awaitable[Any]]] = None,
        screening_enabled: bool = True,
        risk_threshold: float = 0.65,
        risk_confidence_threshold: float = 0.60,
        temp_block_seconds: float = 24.0 * 3600.0,
        auto_temp_block: bool = True,
        data_retention_days: float = 30.0,
        auto_mode_enabled: bool = True,
        auto_mode_seconds: float = 600.0,
        auto_mode_max_replies: int = 100,
        auto_mode_context_turns: int = 6,
        auto_reply_guard: bool = True,
        auto_draft_generator: Optional[AutoDraftGenerator] = None,
        history_purger: Optional[Callable[[int], Dict[str, Any]]] = None,
        purge_history_on_block: bool = True,
    ) -> None:
        self._db = session_db
        self._send = send_message
        self._draft_generator = draft_generator
        self._localized_draft_generator = localized_draft_generator
        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._draft_ttl_seconds = max(60.0, float(draft_ttl_hours) * 3600.0)
        self._max_customer_text_chars = int(max_customer_text_chars)
        self._risk_classifier = risk_classifier
        self._localized_risk_classifier = localized_risk_classifier
        self._screening_enabled = bool(screening_enabled)
        self._risk_threshold = max(0.0, min(1.0, float(risk_threshold)))
        self._risk_confidence_threshold = max(0.0, min(1.0, float(risk_confidence_threshold)))
        self._temp_block_seconds = max(60.0, float(temp_block_seconds))
        self._auto_temp_block = bool(auto_temp_block)
        self._data_retention_seconds = max(1.0, float(data_retention_days) * 86400.0)

        # Timed auto-reply (custody) mode. Screening may not be bypassed:
        # disabling screening also disables automatic sending.
        self._auto_mode_enabled = bool(auto_mode_enabled) and bool(screening_enabled)
        self._auto_mode_seconds = max(1.0, min(3600.0, float(auto_mode_seconds)))
        self._auto_mode_max_replies = max(1, min(1000, int(auto_mode_max_replies)))
        self._auto_mode_context_turns = max(0, min(20, int(auto_mode_context_turns)))
        self._auto_reply_guard = bool(auto_reply_guard)
        self._auto_draft_generator = auto_draft_generator
        self._history_purger = history_purger
        self._purge_history_on_block = bool(purge_history_on_block)

        # Keep unresolved records for active workflows, while bounding the
        # lifetime of completed message-bearing records in the local DB.
        self._db.expire_telegram_business_drafts()
        self._db.expire_telegram_business_auto_sessions()
        self._db.end_all_telegram_business_auto_sessions(reason="restart")
        self._db.purge_telegram_business_data(
            older_than_seconds=self._data_retention_seconds,
        )

        # In-flight debounce tasks, keyed by (connection_id, customer_chat_id).
        # New customer messages reset the timer so a typing burst yields one draft.
        self._debounce_tasks: Dict[str, asyncio.Task] = {}
        self._debounce_buffers: Dict[str, Dict[str, Any]] = {}

        # Owner DMs that are in "next message = edited reply" mode.
        # Keyed by owner_chat_id → draft_id awaiting the override text.
        self._edit_capture: Dict[str, int] = {}

        # Auto-reply expiry timers and the short in-memory context that keeps
        # a custody conversation coherent. Neither survives a restart.
        self._auto_expiry_tasks: Dict[int, asyncio.Task] = {}
        self._auto_history: Dict[int, List[Dict[str, str]]] = {}

    # ------------------------------------------------------------------
    # BusinessConnection updates (established / edited / ended).
    # ------------------------------------------------------------------

    async def handle_connection_update(self, business_connection: Any) -> None:
        """Persist or remove a connection row.

        ``business_connection`` is a PTB ``BusinessConnection`` object.
        On Telegram Bot API 9.0+, ``rights`` is an object with ``can_reply``
        among other flags; on older versions a ``can_reply`` bool sits on
        the connection itself.  We tolerate both shapes.
        """
        conn_id = getattr(business_connection, "id", None)
        user = getattr(business_connection, "user", None)
        owner_user_id = getattr(user, "id", None)
        owner_chat_id = getattr(business_connection, "user_chat_id", None)
        is_enabled = bool(getattr(business_connection, "is_enabled", False))
        if conn_id is None or owner_user_id is None or owner_chat_id is None:
            logger.warning("BusinessConnection update missing required fields")
            return

        # ``can_reply`` location moved in API 9.0 from connection root to
        # ``rights.can_reply``.  Probe rights first.
        can_reply = False
        can_delete_all_messages = False
        rights = getattr(business_connection, "rights", None)
        if rights is not None:
            can_reply = bool(getattr(rights, "can_reply", False))
            can_delete_all_messages = bool(getattr(rights, "can_delete_all_messages", False))
        else:
            can_reply = bool(getattr(business_connection, "can_reply", False))

        previous = self._db.get_telegram_business_connection(str(conn_id))
        self._db.upsert_telegram_business_connection(
            connection_id=str(conn_id),
            owner_user_id=str(owner_user_id),
            owner_chat_id=str(owner_chat_id),
            can_reply=can_reply,
            is_enabled=is_enabled,
            can_delete_all_messages=can_delete_all_messages,
        )
        language = getattr(user, "language_code", None)
        language = self._db.owner_language(
            str(owner_user_id),
            language if isinstance(language, str) and language else None,
        )

        # Automatic sending must stop the moment Telegram withdraws the
        # connection or the send-on-owner's-behalf permission.
        auto_stopped = 0
        if not is_enabled:
            auto_stopped = self._end_auto_sessions_for_connection(
                str(conn_id), reason="connection_ended"
            )
        elif not can_reply:
            auto_stopped = self._end_auto_sessions_for_connection(
                str(conn_id), reason="permission_revoked"
            )
        if (
            previous is not None
            and str(previous.get("owner_user_id")) != str(owner_user_id)
        ):
            auto_stopped += self._end_auto_sessions_for_connection(
                str(conn_id), reason="owner_changed"
            )

        # First-time onboarding DM.
        if previous is None and is_enabled:
            try:
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=self._localized_onboarding(str(owner_user_id)),
                    disable_notification=False,
                )
            except Exception as exc:
                logger.warning("Failed to deliver business-mode onboarding DM (%s)", type(exc).__name__)

        # Connection ended → DM the owner a confirmation.
        if previous is not None and previous.get("is_enabled") and not is_enabled:
            try:
                text = _localized(
                    language,
                    "🔌 Business connection ended. I won't draft any more replies.",
                    "🔌 Business 连接已结束，将不再生成回复草稿。",
                )
                if auto_stopped:
                    text += _localized(
                        language,
                        "\n⏹ Timed auto-reply was stopped.",
                        "\n⏹ 限时自动回复已停止。",
                    )
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=text,
                    disable_notification=True,
                )
            except Exception as exc:
                logger.debug("Disconnection notice send failed (%s)", type(exc).__name__)

        # can_reply changed → tell the owner.
        if previous is not None and previous.get("is_enabled") and is_enabled:
            if previous.get("can_reply") != can_reply:
                msg = _localized(
                    language,
                    (
                        "✅ Send-on-your-behalf permission enabled — Send buttons are now live."
                        if can_reply else
                        "⚠️ Send-on-your-behalf permission is OFF in your Telegram Business "
                        "settings. I'll still draft replies but you'll need to copy and "
                        "send them yourself."
                    ),
                    "✅ 代发权限已开启，可以使用发送按钮。" if can_reply else
                    "⚠️ Telegram Business 代发权限已关闭，仍会生成草稿，但需要你手动发送。",
                )
                if not can_reply and auto_stopped:
                    msg += _localized(
                        language,
                        "\n⏹ Timed auto-reply was stopped.",
                        "\n⏹ 限时自动回复已停止。",
                    )
                try:
                    await self._send(
                        chat_id=int(owner_chat_id), text=msg, disable_notification=True,
                    )
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Screening, local enforcement, and owner alerts.
    # ------------------------------------------------------------------

    def _chat_control(self, conn_id: str, customer_chat_id: str) -> Optional[Dict[str, Any]]:
        control = self._db.get_telegram_business_chat_control(conn_id, customer_chat_id)
        if (
            control
            and control.get("enforcement_state") == "temp_block"
            and control.get("blocked_until") is not None
            and float(control["blocked_until"]) <= time.time()
        ):
            self._db.clear_telegram_business_chat_control(
                conn_id, customer_chat_id, actor="temp_block_expired"
            )
            if control.get("last_risk_event_id"):
                self._db.resolve_telegram_business_risk_event(control["last_risk_event_id"])
            control = self._db.get_telegram_business_chat_control(conn_id, customer_chat_id)
        return control

    def _chat_suppressed(
        self, conn: Dict[str, Any], customer_chat_id: str
    ) -> bool:
        if str(customer_chat_id) in (conn.get("paused_chats") or []):
            return True
        control = self._chat_control(conn["connection_id"], customer_chat_id)
        if not control:
            return False
        return control.get("screening_state") in {"risk_hold", "manual_pause"} or control.get(
            "enforcement_state"
        ) in {"temp_block", "blocked"}

    def _cancel_chat_buffer(self, key: str) -> None:
        prior = self._debounce_tasks.pop(key, None)
        if prior is not None and not prior.done():
            prior.cancel()
        self._debounce_buffers.pop(key, None)

    def _clear_edit_capture_for_draft(self, draft: Dict[str, Any]) -> None:
        owner_chat_id = str(draft.get("owner_chat_id") or "")
        if self._edit_capture.get(owner_chat_id) == draft.get("draft_id"):
            self._edit_capture.pop(owner_chat_id, None)

    async def _show_owner_panel(
        self,
        *,
        edit_message_text: Callable[..., Awaitable[Any]],
        owner_chat_id: Optional[str],
        text: str,
        reply_markup: Any,
    ) -> None:
        """Edit the originating owner DM, falling back to a fresh message."""
        try:
            await edit_message_text(text=text, reply_markup=reply_markup)
            return
        except Exception:
            pass
        if not owner_chat_id:
            return
        try:
            await self._send(
                chat_id=int(owner_chat_id),
                text=text,
                reply_markup=reply_markup,
                disable_notification=True,
                disable_web_page_preview=True,
            )
        except Exception:
            pass

    async def _apply_screening_result(
        self,
        *,
        buf: Dict[str, Any],
        result: ScreeningResult,
        alert_if_suppressed: bool = True,
    ) -> None:
        """Persist a finding and apply the local enforcement policy."""
        if result.action == "allow":
            return

        auto_ended = False
        if result.action in {"hold", "review"}:
            auto_ended = self._end_auto_session_for_chat(
                buf["conn_id"], buf["customer_chat_id"], reason="risk_hold"
            )

        high_confidence = (
            result.action == "hold"
            and result.severity == "high"
            and result.confidence >= self._risk_confidence_threshold
            and self._auto_temp_block
        )
        enforcement = "temp_block" if high_confidence else "none"
        decision = "temp_block" if enforcement == "temp_block" else "risk_hold"
        prior = self._chat_control(buf["conn_id"], buf["customer_chat_id"])
        prior_suppressed = bool(
            prior
            and (
                prior.get("screening_state") in {"risk_hold", "manual_pause"}
                or prior.get("enforcement_state") in {"temp_block", "blocked"}
            )
        )
        event_id = self._db.create_telegram_business_risk_event(
            connection_id=buf["conn_id"],
            customer_chat_id=buf["customer_chat_id"],
            customer_msg_id=buf.get("customer_msg_id") or None,
            category=result.category,
            severity=result.severity,
            risk_score=result.risk_score,
            confidence=result.confidence,
            rule_hits=list(result.rule_hits),
            result_json=result.as_dict(),
            message_excerpt=buf["customer_text"],
            content_hash=content_hash(buf["customer_text"]),
            decision=decision,
        )

        # Remove the offending customer message when Telegram granted the
        # business bot can_delete_all_messages. This is best effort: the
        # risk hold must still be recorded if deletion is unavailable.
        if result.action != "allow" and buf.get("customer_msg_id"):
            conn = self._db.get_telegram_business_connection(buf["conn_id"])
            if conn and conn.get("can_delete_all_messages"):
                try:
                    await self._send(
                        business_connection_id=buf["conn_id"],
                        message_ids=[int(buf["customer_msg_id"])],
                        _method="delete_business_messages",
                    )
                except Exception as exc:
                    logger.info("Could not delete blocked business message (%s)", type(exc).__name__)

        if result.action in {"hold", "review"}:
            blocked_until = time.time() + self._temp_block_seconds if enforcement == "temp_block" else None
            self._db.set_telegram_business_chat_control(
                buf["conn_id"],
                buf["customer_chat_id"],
                screening_state="risk_hold",
                enforcement_state=enforcement,
                blocked_until=blocked_until,
                reason_code=result.category,
                source=result.source,
                last_risk_event_id=event_id,
            )
            self._db.block_pending_telegram_business_drafts(
                buf["conn_id"], buf["customer_chat_id"]
            )

        if alert_if_suppressed and (not prior_suppressed or result.action == "review"):
            try:
                language = self._db.owner_language(buf["owner_user_id"])
                if str(language).lower().startswith("zh"):
                    keyboard = self._build_risk_keyboard(event_id, language=language)
                else:
                    keyboard = self._build_risk_keyboard(event_id)
                await self._send(
                    chat_id=int(buf["owner_chat_id"]),
                    text=self._render_risk_alert(
                        customer_name=buf["customer_name"],
                        customer_chat_id=buf["customer_chat_id"],
                        result=result,
                        excerpt=buf["customer_text"],
                        enforcement=enforcement,
                        customer_is_premium=bool(buf.get("customer_is_premium")),
                        language=language,
                        auto_ended=auto_ended,
                    ),
                    reply_markup=keyboard,
                    disable_notification=False,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                logger.debug("Risk alert send failed (%s)", type(exc).__name__)

    # ------------------------------------------------------------------
    # Timed auto-reply session lifecycle.
    # ------------------------------------------------------------------

    def _auto_minutes(self) -> int:
        return max(1, int(round(self._auto_mode_seconds / 60.0)))

    @staticmethod
    def _remaining_minutes(expires_at: float) -> int:
        return max(0, int(math.ceil((float(expires_at) - time.time()) / 60.0)))

    def _auto_history_snapshot(self, session_id: int) -> List[Dict[str, str]]:
        if self._auto_mode_context_turns <= 0:
            return []
        turns = self._auto_history.get(int(session_id)) or []
        return [dict(turn) for turn in turns[-self._auto_mode_context_turns:]]

    def _remember_auto_turn(
        self, session_id: int, customer_text: str, reply_text: str
    ) -> None:
        if self._auto_mode_context_turns <= 0:
            return
        turns = self._auto_history.setdefault(int(session_id), [])
        turns.append({
            "customer": str(customer_text or "")[:2000],
            "reply": str(reply_text or "")[:2000],
        })
        del turns[:-self._auto_mode_context_turns]

    def _cancel_auto_expiry(self, session_id: int) -> None:
        task = self._auto_expiry_tasks.pop(int(session_id), None)
        if task is not None and not task.done():
            task.cancel()

    def _prune_closed_auto_runtime(self) -> None:
        for session_id in list(self._auto_expiry_tasks):
            session = self._db.get_telegram_business_auto_session(session_id)
            if session is None or session.get("ended_at") is not None:
                self._cancel_auto_expiry(session_id)
                self._auto_history.pop(int(session_id), None)

    def _end_auto_session(
        self, session_id: int, *, reason: str
    ) -> Optional[Dict[str, Any]]:
        session = self._db.end_telegram_business_auto_session(
            int(session_id), reason=reason
        )
        self._cancel_auto_expiry(int(session_id))
        self._auto_history.pop(int(session_id), None)
        return session

    def _end_auto_session_for_chat(
        self, connection_id: str, customer_chat_id: str, *, reason: str
    ) -> bool:
        session = self._db.get_active_telegram_business_auto_session(
            str(connection_id), str(customer_chat_id)
        )
        if not session:
            return False
        self._end_auto_session(session["session_id"], reason=reason)
        return True

    def _end_auto_sessions_for_connection(
        self, connection_id: str, *, reason: str
    ) -> int:
        sessions = self._db.list_active_telegram_business_auto_sessions(
            connection_ids=[str(connection_id)]
        )
        for session in sessions:
            self._end_auto_session(session["session_id"], reason=reason)
        return len(sessions)

    def _schedule_auto_expiry(self, session: Dict[str, Any]) -> None:
        session_id = int(session["session_id"])
        self._cancel_auto_expiry(session_id)
        self._auto_expiry_tasks[session_id] = asyncio.create_task(
            self._auto_expiry_waiter(session_id, float(session["expires_at"]))
        )

    async def _auto_expiry_waiter(self, session_id: int, expires_at: float) -> None:
        try:
            await asyncio.sleep(max(0.0, expires_at - time.time()))
        except asyncio.CancelledError:
            return
        try:
            session = self._db.end_telegram_business_auto_session(
                int(session_id), reason="expired"
            )
            if session is None:
                session = self._db.get_telegram_business_auto_session(int(session_id))
                if not session or session.get("end_reason") != "expired":
                    return
            self._auto_history.pop(int(session_id), None)
            current = self._db.get_active_telegram_business_auto_session(
                session["connection_id"], session["customer_chat_id"]
            )
            if current is not None and int(current["session_id"]) != int(session_id):
                return
            conn = self._db.get_telegram_business_connection(
                session["connection_id"]
            )
            if not conn:
                return
            if self._chat_suppressed(conn, session["customer_chat_id"]):
                # Paused/risk-held chats stay completely silent; a racing
                # expiry must not produce a notification either.
                return
            language = self._db.owner_language(conn["owner_user_id"])
            chat_id = session["customer_chat_id"]
            await self._send(
                chat_id=int(conn["owner_chat_id"]),
                text=_localized(
                    language,
                    "⏱ Timed auto-reply has ended for chat "
                    f"{chat_id}. New messages will return to owner-approved drafts.",
                    "⏱ 限时自动回复已结束（聊天 "
                    f"{chat_id}）。新消息将恢复为人工审核草稿。",
                ),
                disable_notification=True,
                disable_web_page_preview=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(
                "telegram-business: auto-reply expiry notice failed (%s)",
                type(exc).__name__,
            )
        finally:
            self._auto_expiry_tasks.pop(int(session_id), None)

    async def _classify_message(
        self, text: str, rules: ScreeningResult, *, allowlisted: bool = False, language: str = "en",
    ) -> ScreeningResult:
        if not self._screening_enabled or (
            self._risk_classifier is None and self._localized_risk_classifier is None
        ):
            result = rules
        else:
            if self._localized_risk_classifier is not None:
                raw = await self._localized_risk_classifier(text, language)
            else:
                raw = await self._risk_classifier(text)
            result = combine_results(
                rules,
                raw,
                risk_threshold=self._risk_threshold,
                confidence_threshold=self._risk_confidence_threshold,
            )
        hard_hits = {
            "phishing_login", "secret_request", "urgent_payment", "guaranteed_return"
        }
        if allowlisted and result.category in {"advertising", "spam"} and not (
            set(result.rule_hits) & hard_hits
        ):
            return replace(result, action="allow")
        return result

    @staticmethod
    def _render_risk_alert(
        *,
        customer_name: str,
        customer_chat_id: str,
        result: ScreeningResult,
        excerpt: str,
        enforcement: str,
        customer_is_premium: bool = False,
        language: str = "en",
        auto_ended: bool = False,
    ) -> str:
        if enforcement == "temp_block":
            state = _localized(language, "Temporary local block applied.", "已实施临时本地封禁。")
        elif result.action in {"hold", "review"}:
            state = _localized(language, "Drafting paused for this conversation.", "此会话的拟稿已暂停。")
        else:
            state = _localized(
                language, "This message was held for review; no draft was created.",
                "此消息已暂停并等待审核，未生成草稿。",
            )
        if auto_ended:
            state = (
                f"{state}\n"
                + _localized(
                    language,
                    "⏹ Timed auto-reply was stopped for this chat.",
                    "⏹ 此聊天的限时自动回复已停止。",
                )
            )
        reasons = "; ".join(result.reasons[:3]) or _localized(
            language, "The content matched risk signals.", "消息内容触发了风险信号。",
        )
        premium = (
            "⭐ Telegram Premium 用户\n"
            if customer_is_premium and _is_chinese(language) else
            "⭐ Telegram Premium customer\n"
            if customer_is_premium else ""
        )
        if _is_chinese(language):
            severity = {"low": "低", "medium": "中", "high": "高"}.get(result.severity, "未知")
            return (
                "⚠️ Business 消息风险告警\n\n"
                f"{premium}客户：{customer_name} ({customer_chat_id})\n"
                f"类别：{_risk_label(result.category, language)} · {severity}\n"
                f"风险评分：{result.risk_score:.2f} · 置信度：{result.confidence:.2f}\n"
                f"原因：{reasons}\n\n"
                f"消息摘录：\n{_quote_block(excerpt, max_len=600, language=language)}\n\n"
                f"{state}"
            )
        return (
            "⚠️ Business message risk alert\n\n"
            f"{premium}Customer: {customer_name} ({customer_chat_id})\n"
            f"Category: {result.category} · {result.severity}\n"
            f"Score: {result.risk_score:.2f} · confidence: {result.confidence:.2f}\n"
            f"Reasons: {reasons}\n\n"
            f"Message excerpt:\n{_quote_block(excerpt, max_len=600)}\n\n"
            f"{state}"
        )

    @staticmethod
    def _build_risk_keyboard(event_id: int, language: str = "en"):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        zh = str(language).lower().startswith("zh")
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    ("恢复" if zh else "Resume"), callback_data=f"{RISK_CALLBACK_PREFIX}{RISK_RESUME}:{event_id}"
                ),
                InlineKeyboardButton(
                    ("封禁24小时" if zh else "Block 24h"), callback_data=f"{RISK_CALLBACK_PREFIX}{RISK_TEMP_BLOCK}:{event_id}"
                ),
            ],
            [
                InlineKeyboardButton(
                    ("封禁" if zh else "Block"), callback_data=f"{RISK_CALLBACK_PREFIX}{RISK_BLOCK}:{event_id}"
                ),
                InlineKeyboardButton(
                    ("标记安全" if zh else "Mark safe"), callback_data=f"{RISK_CALLBACK_PREFIX}{RISK_ALLOW}:{event_id}"
                ),
            ],
        ])

    # ------------------------------------------------------------------
    # business_message updates (customer talks to owner).
    # ------------------------------------------------------------------

    async def handle_business_message(self, message: Any) -> None:
        """Schedule a debounced draft for an incoming customer message.

        ``message`` is a PTB ``Message`` from a business_message update.
        It has ``business_connection_id``, ``chat`` (the customer chat),
        ``from_user`` (the customer), and ``text``/``caption``.
        """
        self._db.expire_telegram_business_drafts()
        self._db.expire_telegram_business_auto_sessions()
        conn_id = getattr(message, "business_connection_id", None)
        if not conn_id:
            return

        conn = self._db.get_telegram_business_connection(str(conn_id))
        if not conn:
            logger.debug("Received business_message for unknown connection")
            return
        # Business updates can include messages sent by the connected owner,
        # as well as messages previously sent by this bot on the owner's
        # behalf. Neither should start a new customer draft.
        sender_business_bot = getattr(message, "sender_business_bot", None)
        if sender_business_bot is not None:
            logger.debug("Ignoring business message sent by the connected bot")
            return
        sender = getattr(message, "from_user", None)
        sender_user_id = getattr(sender, "id", None)
        if sender_user_id is not None and str(sender_user_id) == str(conn.get("owner_user_id")):
            logger.debug("Ignoring business message sent by the connected owner")
            return
        customer_language_code = getattr(sender, "language_code", None)
        customer_is_premium = bool(getattr(sender, "is_premium", False))
        owner_language_code = self._db.owner_language(conn["owner_user_id"])
        if not conn.get("is_enabled"):
            return
        if not conn.get("auto_draft", True):
            logger.debug("Business connection has auto_draft=False; skipping draft")
            return

        chat = getattr(message, "chat", None)
        customer_chat_id = getattr(chat, "id", None)
        if customer_chat_id is None:
            return
        if self._chat_suppressed(conn, str(customer_chat_id)):
            # Pausing or a risk hold also revokes any custody window for the
            # chat; a paused chat stays completely silent.
            self._end_auto_session_for_chat(
                str(conn_id), str(customer_chat_id), reason="suppressed"
            )
            logger.debug("Customer chat is paused; skipping draft")
            return

        # Pull text. Captions on media count too — they're often the only
        # part the customer typed.
        text = (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
        if not text:
            # Pure media without caption — out of scope for v1 (no vision pipeline).
            return
        if len(text) > self._max_customer_text_chars:
            text = text[: self._max_customer_text_chars]

        key = f"{conn_id}:{customer_chat_id}"

        # High-confidence rules stop the conversation before the debounce
        # timer can produce a draft.  Softer findings travel with the buffer
        # and are combined with the LLM result at fire time.
        rules = scan_keywords(text, language=owner_language_code) if self._screening_enabled else ScreeningResult()
        if rules.action == "hold":
            self._cancel_chat_buffer(key)
            await self._apply_screening_result(
                buf={
                    "conn_id": str(conn_id),
                    "owner_user_id": str(conn.get("owner_user_id")),
                    "owner_chat_id": str(conn.get("owner_chat_id")),
                    "customer_chat_id": str(customer_chat_id),
                    "customer_msg_id": str(getattr(message, "message_id", "") or ""),
                    "customer_text": text,
                    "customer_name": _customer_display_name(message, language=owner_language_code),
                    "customer_language_code": customer_language_code,
                    "owner_language_code": owner_language_code,
                    "customer_is_premium": customer_is_premium,
                },
                result=rules,
            )
            return

        # Cancel any in-flight debounce for this (connection, customer chat) so
        # rapid bursts coalesce into a single draft against the latest text.
        prior = self._debounce_tasks.pop(key, None)
        if prior is not None and not prior.done():
            prior.cancel()

        # Buffer the latest message info — the timer will read this at fire time.
        self._debounce_buffers[key] = {
            "conn_id": str(conn_id),
            "owner_user_id": str(conn.get("owner_user_id")),
            "owner_chat_id": str(conn.get("owner_chat_id")),
            "customer_chat_id": str(customer_chat_id),
            "customer_msg_id": str(getattr(message, "message_id", "") or ""),
            "customer_text": text,
            "customer_name": _customer_display_name(message, language=owner_language_code),
            "customer_language_code": customer_language_code,
            "owner_language_code": owner_language_code,
            "customer_is_premium": customer_is_premium,
            "screening_rules": rules,
        }

        # Schedule the actual draft.  If debounce is zero (test mode), fire
        # immediately so the test doesn't have to wait.
        if self._debounce_seconds <= 0:
            await self._run_draft(key)
        else:
            self._debounce_tasks[key] = asyncio.create_task(
                self._debounce_then_draft(key)
            )

    async def _debounce_then_draft(self, key: str) -> None:
        try:
            await asyncio.sleep(self._debounce_seconds)
        except asyncio.CancelledError:
            return
        try:
            await self._run_draft(key)
        finally:
            self._debounce_tasks.pop(key, None)

    async def _run_draft(self, key: str) -> None:
        buf = self._debounce_buffers.pop(key, None)
        if not buf:
            return

        # Re-check the connection state — owner may have hit /biz pause
        # during the debounce window.
        conn = self._db.get_telegram_business_connection(buf["conn_id"])
        if not conn or not conn.get("is_enabled") or not conn.get("auto_draft", True):
            return
        if self._chat_suppressed(conn, buf["customer_chat_id"]):
            self._end_auto_session_for_chat(
                buf["conn_id"], buf["customer_chat_id"], reason="suppressed"
            )
            return

        control = self._chat_control(buf["conn_id"], buf["customer_chat_id"])
        allowlisted = bool(control and control.get("enforcement_state") == "allowlisted")
        try:
            screening = await self._classify_message(
                buf["customer_text"],
                buf.get("screening_rules") or scan_keywords(
                    buf["customer_text"],
                    language=buf.get("owner_language_code") or self._db.owner_language(buf["owner_user_id"]),
                ),
                allowlisted=allowlisted,
                language=buf.get("owner_language_code") or self._db.owner_language(buf["owner_user_id"]),
            )
        except Exception as exc:
            logger.warning("Business-mode message screening failed (%s)", type(exc).__name__)
            auto_ended = self._end_auto_session_for_chat(
                buf["conn_id"], buf["customer_chat_id"], reason="screening_error"
            )
            try:
                language = buf.get("owner_language_code") or self._db.owner_language(
                    buf.get("owner_user_id", "")
                )
                if _is_chinese(language):
                    notice = (
                        "⚠️ 我无法完成这条消息的风险筛查，因此没有生成草稿。\n\n"
                        f"客户：{buf['customer_name']}\n\n"
                        f"消息内容：\n\n{_quote_block(buf['customer_text'], language=language)}"
                    )
                else:
                    notice = (
                        "⚠️ I couldn't screen this message, so no draft was created.\n\n"
                        f"Customer: {buf['customer_name']}\n\n"
                        f"Their message was:\n\n{_quote_block(buf['customer_text'])}"
                    )
                if auto_ended:
                    notice += _localized(
                        language,
                        "\n\n⏹ Timed auto-reply was stopped for this chat.",
                        "\n\n⏹ 此聊天的限时自动回复已停止。",
                    )
                await self._send(
                    chat_id=int(buf["owner_chat_id"]),
                    text=notice,
                    disable_notification=True,
                    disable_web_page_preview=True,
                )
            except Exception:
                pass
            return

        # Re-read the durable state after the classifier call.  An owner may
        # have blocked the chat while the model was running.
        conn = self._db.get_telegram_business_connection(buf["conn_id"])
        if not conn or not conn.get("is_enabled") or not conn.get("auto_draft", True):
            return
        if self._chat_suppressed(conn, buf["customer_chat_id"]):
            self._end_auto_session_for_chat(
                buf["conn_id"], buf["customer_chat_id"], reason="suppressed"
            )
            return
        if screening.action != "allow":
            await self._apply_screening_result(buf=buf, result=screening)
            return

        session = self._db.get_active_telegram_business_auto_session(
            buf["conn_id"], buf["customer_chat_id"]
        )
        if session is not None:
            if not self._auto_mode_enabled:
                self._end_auto_session(session["session_id"], reason="disabled")
            elif not conn.get("can_reply"):
                self._end_auto_session(
                    session["session_id"], reason="permission_revoked"
                )
            else:
                if await self._run_auto_reply(buf=buf, conn=conn, session=session):
                    return

        owner_draft_text = None
        try:
            owner_language = buf.get("owner_language_code") or self._db.owner_language(
                conn["owner_user_id"]
            )
            customer_language = buf.get("customer_language_code") or owner_language
            if self._localized_draft_generator is not None:
                localized = await self._localized_draft_generator(
                    buf["customer_text"],
                    buf["customer_chat_id"],
                    owner_language,
                    customer_language,
                )
                owner_draft_text, draft_text = self._unpack_localized_draft(localized)
                if not _languages_differ(owner_language, customer_language):
                    owner_draft_text = None
            else:
                draft_text = await self._draft_generator(
                    buf["customer_text"], buf["customer_chat_id"]
                )
        except Exception as exc:
            logger.error("Business-mode draft generator failed (%s)", type(exc).__name__)
            try:
                language = buf.get("owner_language_code") or self._db.owner_language(
                    buf.get("owner_user_id", "")
                )
                notice = (
                    "⚠️ 无法生成回复草稿，未创建草稿，也未发送任何消息。\n\n"
                    f"客户：{buf['customer_name']}\n\n"
                    f"消息内容：\n\n{_quote_block(buf['customer_text'], language=language)}"
                    if _is_chinese(language) else
                    "⚠️ I couldn't draft a reply. No draft was created and nothing was sent.\n\n"
                    f"Customer: {buf['customer_name']}\n\n"
                    f"Their message was:\n\n{_quote_block(buf['customer_text'])}"
                )
                await self._send(
                    chat_id=int(buf["owner_chat_id"]),
                    text=notice,
                    disable_notification=True,
                )
            except Exception:
                pass
            return

        draft_text = (draft_text or "").strip()
        owner_draft_text = (owner_draft_text or "").strip() or None
        if not draft_text:
            logger.debug("Empty draft — skipping")
            return

        # The owner or another update may have changed the chat state while
        # the draft model was running.  Never persist a draft after a hold.
        conn = self._db.get_telegram_business_connection(buf["conn_id"])
        if not conn or not conn.get("is_enabled") or not conn.get("auto_draft", True):
            return
        if self._chat_suppressed(conn, buf["customer_chat_id"]):
            return

        draft_id = self._db.create_telegram_business_draft(
            connection_id=buf["conn_id"],
            owner_chat_id=buf["owner_chat_id"],
            customer_chat_id=buf["customer_chat_id"],
            customer_msg_id=buf["customer_msg_id"] or None,
            customer_text=buf["customer_text"],
            draft_text=draft_text,
            owner_draft_text=owner_draft_text,
            customer_language_code=customer_language,
            owner_language_code=owner_language,
            customer_is_premium=bool(buf.get("customer_is_premium")),
            ttl_seconds=self._draft_ttl_seconds,
        )
        if not draft_id:
            return

        owner_message = self._render_draft_owner_message(
            customer_name=buf["customer_name"],
            customer_text=buf["customer_text"],
            draft_text=draft_text,
            owner_draft_text=owner_draft_text,
            owner_language=owner_language,
            customer_language=customer_language,
            customer_is_premium=bool(buf.get("customer_is_premium")),
        )
        language = self._db.owner_language(conn["owner_user_id"])
        keyboard = self._build_draft_keyboard_full(
            draft_id,
            can_reply=bool(conn.get("can_reply")),
            language=language,
            auto_available=self._auto_mode_enabled,
            auto_minutes=self._auto_minutes(),
        )

        try:
            sent = await self._send(
                chat_id=int(buf["owner_chat_id"]),
                text=owner_message,
                reply_markup=keyboard,
                disable_notification=False,
            )
        except Exception as exc:
            logger.warning("Failed to deliver business-mode draft to owner (%s)", type(exc).__name__)
            # Mark the draft expired so we don't leave an unactionable row.
            self._db.resolve_telegram_business_draft(draft_id, status="expired")
            return

        owner_msg_id = getattr(sent, "message_id", None)
        if owner_msg_id is not None:
            self._db.set_telegram_business_draft_owner_message(draft_id, str(owner_msg_id))

    async def _notify_auto_failure(
        self,
        buf: Dict[str, Any],
        *,
        english: str,
        chinese: str,
    ) -> None:
        language = buf.get("owner_language_code") or self._db.owner_language(
            buf.get("owner_user_id", "")
        )
        text = (
            f"{_localized(language, english, chinese)}\n\n"
            f"{_localized(language, 'Customer', '客户')}：{buf['customer_name']}\n\n"
            f"{_quote_block(buf['customer_text'], language=language)}"
        )
        try:
            await self._send(
                chat_id=int(buf["owner_chat_id"]),
                text=text,
                disable_notification=True,
                disable_web_page_preview=True,
            )
        except Exception:
            pass

    async def _deliver_manual_draft(
        self,
        *,
        buf: Dict[str, Any],
        conn: Dict[str, Any],
        draft_text: str,
        owner_draft_text: Optional[str],
        owner_language: str,
        customer_language: str,
        notice: Optional[str] = None,
    ) -> Optional[int]:
        """Create an owner-approved draft outside the automatic send path."""
        draft_id = self._db.create_telegram_business_draft(
            connection_id=buf["conn_id"],
            owner_chat_id=buf["owner_chat_id"],
            customer_chat_id=buf["customer_chat_id"],
            customer_msg_id=buf["customer_msg_id"] or None,
            customer_text=buf["customer_text"],
            draft_text=draft_text,
            owner_draft_text=owner_draft_text,
            customer_language_code=customer_language,
            owner_language_code=owner_language,
            customer_is_premium=bool(buf.get("customer_is_premium")),
            ttl_seconds=self._draft_ttl_seconds,
        )
        if not draft_id:
            return None
        await self._deliver_existing_draft_to_owner(
            draft_id=draft_id,
            buf=buf,
            conn=conn,
            draft_text=draft_text,
            owner_draft_text=owner_draft_text,
            owner_language=owner_language,
            customer_language=customer_language,
            notice=notice,
        )
        return draft_id

    async def _deliver_existing_draft_to_owner(
        self,
        *,
        draft_id: int,
        buf: Dict[str, Any],
        conn: Dict[str, Any],
        draft_text: str,
        owner_draft_text: Optional[str],
        owner_language: str,
        customer_language: str,
        notice: Optional[str] = None,
    ) -> None:
        owner_message = self._render_draft_owner_message(
            customer_name=buf["customer_name"],
            customer_text=buf["customer_text"],
            draft_text=draft_text,
            owner_draft_text=owner_draft_text,
            owner_language=owner_language,
            customer_language=customer_language,
            customer_is_premium=bool(buf.get("customer_is_premium")),
        )
        if notice:
            owner_message = f"{notice}\n\n{owner_message}"
        keyboard = self._build_draft_keyboard_full(
            draft_id,
            can_reply=bool(conn.get("can_reply")),
            language=owner_language,
            auto_available=self._auto_mode_enabled,
            auto_minutes=self._auto_minutes(),
        )
        try:
            sent = await self._send(
                chat_id=int(buf["owner_chat_id"]),
                text=owner_message,
                reply_markup=keyboard,
                disable_notification=False,
            )
        except Exception as exc:
            logger.warning(
                "Failed to deliver business-mode draft to owner (%s)",
                type(exc).__name__,
            )
            self._db.resolve_telegram_business_draft(draft_id, status="expired")
            return
        owner_msg_id = getattr(sent, "message_id", None)
        if owner_msg_id is not None:
            self._db.set_telegram_business_draft_owner_message(
                draft_id, str(owner_msg_id)
            )

    async def _run_auto_reply(
        self,
        *,
        buf: Dict[str, Any],
        conn: Dict[str, Any],
        session: Dict[str, Any],
    ) -> bool:
        """Generate and send one reply without owner approval.

        Returns True when the auto path handled the message. False tells the
        caller to continue with the normal owner-approval draft path.
        """
        session_id = int(session["session_id"])
        owner_language = buf.get("owner_language_code") or self._db.owner_language(
            conn["owner_user_id"]
        )
        customer_language = buf.get("customer_language_code") or owner_language

        if self._db.has_auto_draft_for_customer_message(
            buf["conn_id"], buf.get("customer_msg_id")
        ):
            logger.debug("Duplicate auto-reply update ignored")
            return True

        # The ceiling is an abuse breaker; the session normally ends on time.
        if int(session.get("reply_count") or 0) >= self._auto_mode_max_replies:
            self._end_auto_session(session_id, reason="cap")
            await self._notify_auto_failure(
                buf,
                english=(
                    "⏹ Automatic replies stopped: this custody window reached "
                    f"the safety ceiling of {self._auto_mode_max_replies} replies. "
                    "The message is now waiting for your approval."
                ),
                chinese=(
                    "⏹ 自动回复已停止：本次托管达到 "
                    f"{self._auto_mode_max_replies} 条安全上限。"
                    "这条消息已转为人工审核草稿。"
                ),
            )
            return False

        try:
            if self._auto_draft_generator is not None:
                localized = await self._auto_draft_generator(
                    buf["customer_text"],
                    buf["customer_chat_id"],
                    owner_language,
                    customer_language,
                    self._auto_history_snapshot(session_id),
                )
                owner_draft_text, draft_text = self._unpack_localized_draft(localized)
                if not _languages_differ(owner_language, customer_language):
                    owner_draft_text = None
            elif self._localized_draft_generator is not None:
                localized = await self._localized_draft_generator(
                    buf["customer_text"],
                    buf["customer_chat_id"],
                    owner_language,
                    customer_language,
                )
                owner_draft_text, draft_text = self._unpack_localized_draft(localized)
                if not _languages_differ(owner_language, customer_language):
                    owner_draft_text = None
            else:
                draft_text = await self._draft_generator(
                    buf["customer_text"], buf["customer_chat_id"]
                )
                owner_draft_text = None
        except Exception as exc:
            logger.error(
                "Business-mode auto draft generator failed (%s)",
                type(exc).__name__,
            )
            self._end_auto_session(session_id, reason="draft_error")
            await self._notify_auto_failure(
                buf,
                english=(
                    "⚠️ I couldn't generate the automatic reply. Auto-reply was "
                    "stopped and nothing was sent."
                ),
                chinese=(
                    "⚠️ 无法生成自动回复，托管已停止，未发送任何消息。"
                ),
            )
            return True

        draft_text = (draft_text or "").strip()
        owner_draft_text = (owner_draft_text or "").strip() or None
        if not draft_text:
            self._end_auto_session(session_id, reason="draft_error")
            await self._notify_auto_failure(
                buf,
                english=(
                    "⚠️ The automatic reply was empty. Auto-reply was stopped "
                    "and nothing was sent."
                ),
                chinese=(
                    "⚠️ 自动回复内容为空，托管已停止，未发送任何消息。"
                ),
            )
            return True

        # Re-read after generation: the owner may have paused, blocked, or
        # revoked the permission while the model was running.
        conn = self._db.get_telegram_business_connection(buf["conn_id"])
        if (
            not conn
            or not conn.get("is_enabled")
            or not conn.get("auto_draft", True)
            or not conn.get("can_reply")
            or self._chat_suppressed(conn, buf["customer_chat_id"])
        ):
            self._end_auto_session(session_id, reason="suppressed")
            return True

        if self._auto_reply_guard:
            violation = outbound_reply_violation(draft_text)
            if violation:
                logger.info(
                    "Business-mode auto reply blocked by outbound guard (%s)",
                    violation,
                )
                self._end_auto_session(session_id, reason="reply_guard")
                await self._deliver_manual_draft(
                    buf=buf,
                    conn=conn,
                    draft_text=draft_text,
                    owner_draft_text=owner_draft_text,
                    owner_language=owner_language,
                    customer_language=customer_language,
                    notice=_localized(
                        owner_language,
                        "⚠️ Automatic sending was stopped because the generated "
                        "reply failed the outbound safety check. Please review it "
                        "and send manually.",
                        "⚠️ 自动回复未通过出站安全检查，托管已停止。"
                        "请审核下面的内容并手动发送。",
                    ),
                )
                return True

        claimed_session = self._db.claim_telegram_business_auto_reply(
            session_id, max_replies=self._auto_mode_max_replies
        )
        if claimed_session is None:
            latest = self._db.get_telegram_business_auto_session(session_id)
            if latest is not None and latest.get("ended_at") is None:
                self._end_auto_session(session_id, reason="cap")
                notice = _localized(
                    owner_language,
                    "⏹ Automatic replies stopped at the safety ceiling. "
                    "Please review and send this reply manually.",
                    "⏹ 自动回复达到安全上限，托管已停止。"
                    "请审核下面的内容并手动发送。",
                )
            else:
                notice = _localized(
                    owner_language,
                    "⏱ Auto-reply ended before this message could be sent. "
                    "Please review and send this reply manually.",
                    "⏱ 托管在发送这条消息前已结束。"
                    "请审核下面的内容并手动发送。",
                )
            await self._deliver_manual_draft(
                buf=buf,
                conn=conn,
                draft_text=draft_text,
                owner_draft_text=owner_draft_text,
                owner_language=owner_language,
                customer_language=customer_language,
                notice=notice,
            )
            return True

        draft_id = self._db.create_telegram_business_draft(
            connection_id=buf["conn_id"],
            owner_chat_id=buf["owner_chat_id"],
            customer_chat_id=buf["customer_chat_id"],
            customer_msg_id=buf["customer_msg_id"] or None,
            customer_text=buf["customer_text"],
            draft_text=draft_text,
            owner_draft_text=owner_draft_text,
            customer_language_code=customer_language,
            owner_language_code=owner_language,
            customer_is_premium=bool(buf.get("customer_is_premium")),
            auto_session_id=session_id,
            ttl_seconds=self._draft_ttl_seconds,
        )
        if not draft_id:
            self._end_auto_session(session_id, reason="suppressed")
            return True

        claimed_draft = self._db.claim_telegram_business_draft_for_send(draft_id)
        if claimed_draft is None:
            self._end_auto_session(session_id, reason="send_error")
            await self._notify_auto_failure(
                buf,
                english=(
                    "⚠️ The automatic reply could not be claimed for sending. "
                    "Auto-reply was stopped."
                ),
                chinese=(
                    "⚠️ 无法锁定待发送的自动回复，托管已停止。"
                ),
            )
            return True

        try:
            await self._send(
                chat_id=int(buf["customer_chat_id"]),
                text=draft_text,
                business_connection_id=buf["conn_id"],
            )
        except Exception as exc:
            logger.warning(
                "Business auto-send failed (%s)", type(exc).__name__
            )
            self._db.release_telegram_business_draft_send(draft_id)
            self._db.clear_telegram_business_draft_auto_session(draft_id)
            self._end_auto_session(session_id, reason="send_error")
            await self._deliver_existing_draft_to_owner(
                draft_id=draft_id,
                buf=buf,
                conn=conn,
                draft_text=draft_text,
                owner_draft_text=owner_draft_text,
                owner_language=owner_language,
                customer_language=customer_language,
                notice=_localized(
                    owner_language,
                    "⚠️ Automatic sending failed. Auto-reply was stopped; "
                    "please review and send this reply manually.",
                    "⚠️ 自动发送失败，托管已停止。"
                    "请审核下面的内容并手动发送。",
                ),
            )
            return True

        self._db.resolve_telegram_business_draft(
            draft_id, status="sent", final_sent_text=draft_text
        )
        latest_session = self._db.get_telegram_business_auto_session(session_id)
        if latest_session is not None and latest_session.get("ended_at") is None:
            self._remember_auto_turn(
                session_id, buf["customer_text"], draft_text
            )
        else:
            # Stop/expiry raced the send; do not retain context for a closed
            # session.
            self._auto_history.pop(session_id, None)

        remaining = self._remaining_minutes(claimed_session["expires_at"])
        try:
            await self._send(
                chat_id=int(buf["owner_chat_id"]),
                text=self._render_auto_sent_message(
                    customer_name=buf["customer_name"],
                    customer_text=buf["customer_text"],
                    draft_text=draft_text,
                    owner_draft_text=owner_draft_text,
                    owner_language=owner_language,
                    customer_language=customer_language,
                    remaining_minutes=remaining,
                ),
                reply_markup=self._build_auto_keyboard(
                    session_id, draft_id, language=owner_language
                ),
                disable_notification=True,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.debug(
                "Business auto-reply owner notice failed (%s)",
                type(exc).__name__,
            )
        return True

    @staticmethod
    def _unpack_localized_draft(value: Any) -> tuple[str, str]:
        if isinstance(value, dict):
            owner_text = value.get("owner_text")
            customer_text = value.get("customer_text")
        elif isinstance(value, (tuple, list)) and len(value) == 2:
            owner_text, customer_text = value
        else:
            raise ValueError("localized draft generator must return owner_text and customer_text")
        if not isinstance(owner_text, str) or not owner_text.strip():
            raise ValueError("localized draft is missing owner_text")
        if not isinstance(customer_text, str) or not customer_text.strip():
            raise ValueError("localized draft is missing customer_text")
        return owner_text, customer_text

    def _launch_history_purge(
        self,
        chat_id: Any,
        owner_chat_id: Any = None,
        *,
        language: Optional[str] = None,
    ) -> None:
        """Permanent local block: clear the conversation on both sides.

        Runs off the event loop (subprocess + MTProto) so the owner's button
        callback returns immediately. Any failure is logged and reported to the
        owner; a purge failure never undoes the block.
        """
        if not self._purge_history_on_block:
            return
        purger = self._history_purger or purge_customer_chat
        if purger is None:
            logger.warning("telegram-business: history purge unavailable")
            return
        try:
            cid = int(chat_id)
        except (TypeError, ValueError):
            return

        async def _run() -> None:
            try:
                result = await asyncio.to_thread(purger, cid)
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "error": type(exc).__name__}
            logger.info(
                "telegram-business: history purge chat=%s ok=%s error=%s",
                cid,
                result.get("ok") if isinstance(result, dict) else None,
                result.get("error") if isinstance(result, dict) else None,
            )
            if owner_chat_id:
                ok = isinstance(result, dict) and result.get("ok")
                if ok:
                    text = _localized(
                        language,
                        "🧹 Cleared the conversation on both sides.",
                        "🧹 已清空与该聊天的对话（双方）。",
                    )
                else:
                    error = (
                        (result or {}).get("error")
                        if isinstance(result, dict) else result
                    )
                    text = _localized(
                        language,
                        f"⚠️ Block applied, but clearing the conversation failed: {error}",
                        f"⚠️ 封禁已生效，但清空对话失败：{error}",
                    )
                try:
                    target = int(owner_chat_id)
                except (TypeError, ValueError):
                    target = owner_chat_id
                try:
                    await self._send(chat_id=target, text=text)
                except Exception:
                    logger.debug(
                        "telegram-business: purge notice failed", exc_info=True
                    )

        try:
            asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            threading.Thread(
                target=lambda: asyncio.run(_run()), daemon=True
            ).start()

    # ------------------------------------------------------------------
    # Inline-button callback dispatch (bd:choice:draft_id)
    # ------------------------------------------------------------------

    async def _handle_risk_callback(
        self,
        *,
        data: str,
        caller_user_id: Optional[str],
        answer: Callable[..., Awaitable[Any]],
        edit_message_text: Callable[..., Awaitable[Any]],
    ) -> bool:
        language = self._db.owner_language(str(caller_user_id or ""))

        async def localized_answer(english: str, chinese: str) -> None:
            await answer(text=_localized(language, english, chinese))

        parts = data.split(":", 2)
        if len(parts) != 3:
            await localized_answer("Invalid risk action.", "无效的风险操作。")
            return True
        action = parts[1]
        try:
            event_id = int(parts[2])
        except ValueError:
            await localized_answer("Invalid risk action.", "无效的风险操作。")
            return True

        event = self._db.get_telegram_business_risk_event(event_id)
        if event is None:
            await localized_answer("That risk event has expired.", "风险事件已过期。")
            return True
        if event.get("resolved_at") is not None:
            await localized_answer("That risk event has already been resolved.", "风险事件已经处理。")
            return True
        conn = self._db.get_telegram_business_connection(event["connection_id"])
        if not conn or str(caller_user_id) != str(conn.get("owner_user_id")):
            await localized_answer(
                "⛔ Only the connected account owner can manage this chat.",
                "⛔ 只有已连接账户的主人可以管理此聊天。",
            )
            return True

        connection_id = event["connection_id"]
        customer_chat_id = event["customer_chat_id"]
        if action == RISK_RESUME:
            self._db.clear_telegram_business_chat_control(
                connection_id, customer_chat_id, actor="owner_callback"
            )
            message = _localized(
                language, "▶ Drafting resumed for this chat. New messages will be screened.",
                "▶ 此聊天已恢复拟稿，新消息将继续进行风险筛查。",
            )
        elif action == RISK_TEMP_BLOCK:
            self._db.set_telegram_business_chat_control(
                connection_id,
                customer_chat_id,
                screening_state="risk_hold",
                enforcement_state="temp_block",
                blocked_until=time.time() + self._temp_block_seconds,
                reason_code=event.get("category") or "risk",
                source="owner_callback",
                last_risk_event_id=event_id,
            )
            self._db.block_pending_telegram_business_drafts(connection_id, customer_chat_id)
            self._end_auto_session_for_chat(
                connection_id, customer_chat_id, reason="owner_callback"
            )
            message = _localized(language, "⏱ Temporary local block applied.", "⏱ 已实施临时本地封禁。")
        elif action == RISK_BLOCK:
            self._db.set_telegram_business_chat_control(
                connection_id,
                customer_chat_id,
                screening_state="risk_hold",
                enforcement_state="blocked",
                blocked_until=None,
                reason_code=event.get("category") or "risk",
                source="owner_callback",
                last_risk_event_id=event_id,
            )
            self._db.block_pending_telegram_business_drafts(connection_id, customer_chat_id)
            self._end_auto_session_for_chat(
                connection_id, customer_chat_id, reason="owner_callback"
            )
            message = _localized(language, "⛔ Permanent local block applied.", "⛔ 已实施永久本地封禁。")
            # Permanent block only (never the temporary one): clear the whole
            # conversation on both sides via the owner's MTProto session.
            self._launch_history_purge(
                customer_chat_id,
                conn.get("owner_chat_id"),
                language=language,
            )
        elif action == RISK_ALLOW:
            self._db.set_telegram_business_chat_control(
                connection_id,
                customer_chat_id,
                screening_state="active",
                enforcement_state="allowlisted",
                blocked_until=None,
                reason_code="owner_allowlist",
                source="owner_callback",
                last_risk_event_id=event_id,
            )
            message = _localized(
                language,
                "✅ Chat marked safe. Advertising and spam thresholds are relaxed; hard risk rules still apply.",
                "✅ 聊天已标记为安全，广告和垃圾信息阈值已放宽，强风险规则仍然生效。",
            )
        else:
            await localized_answer("Unknown risk action.", "未知风险操作。")
            return True

        self._db.set_telegram_business_risk_event_actor(
            event_id, f"owner:{conn.get('owner_user_id')}"
        )
        self._db.resolve_telegram_business_risk_event(event_id)
        await answer(text=message[:200])
        try:
            await edit_message_text(
                text=f"{message}\n\n" + _localized(language, f"Chat: {customer_chat_id}", f"聊天：{customer_chat_id}"),
                reply_markup=None,
            )
        except Exception:
            pass
        return True

    async def handle_callback(
        self,
        *,
        data: str,
        caller_user_id: Optional[str],
        answer: Callable[..., Awaitable[Any]],
        edit_message_text: Callable[..., Awaitable[Any]],
    ) -> bool:
        """Handle a callback_query whose data starts with ``bd:``.

        Returns True if the callback was dispatched (caller should stop
        further handling), False if it wasn't ours.
        """
        self._db.expire_telegram_business_drafts()
        self._db.expire_telegram_business_auto_sessions()
        if data.startswith(RISK_CALLBACK_PREFIX):
            return await self._handle_risk_callback(
                data=data,
                caller_user_id=caller_user_id,
                answer=answer,
                edit_message_text=edit_message_text,
            )
        if not data.startswith(CALLBACK_PREFIX):
            return False

        language = self._db.owner_language(str(caller_user_id or ""))

        async def localized_answer(english: str, chinese: str) -> None:
            await answer(text=_localized(language, english, chinese))

        parts = data.split(":", 2)
        if len(parts) != 3:
            await localized_answer("Invalid draft action.", "无效的草稿操作。")
            return True
        choice = parts[1]

        # Stop buttons identify a custody session, not a draft.
        if choice == CHOICE_STOP:
            try:
                session_id = int(parts[2])
            except ValueError:
                await localized_answer("Invalid auto-reply action.", "无效的自动回复操作。")
                return True
            session = self._db.get_telegram_business_auto_session(session_id)
            if session is None:
                await localized_answer(
                    "That auto-reply session has expired.", "托管会话已结束。"
                )
                return True
            if str(caller_user_id) != str(session.get("owner_user_id")):
                await localized_answer(
                    "⛔ Only the connected account owner can stop this.",
                    "⛔ 只有已连接账户的主人可以停止托管。",
                )
                return True
            ended = self._end_auto_session(session_id, reason="owner_stop")
            if ended is None:
                await localized_answer(
                    "That auto-reply session has already ended.", "托管已经结束。"
                )
                await self._show_owner_panel(
                    edit_message_text=edit_message_text,
                    owner_chat_id=(
                        self._db.get_telegram_business_connection(
                            session["connection_id"]
                        ) or {}
                    ).get("owner_chat_id"),
                    text=self._render_stop_panel(session=session, language=language),
                    reply_markup=None,
                )
                return True
            await localized_answer(
                "⏹ Timed auto-reply stopped.", "⏹ 已停止限时自动回复。"
            )
            await self._show_owner_panel(
                edit_message_text=edit_message_text,
                owner_chat_id=(
                    self._db.get_telegram_business_connection(
                        ended["connection_id"]
                    ) or {}
                ).get("owner_chat_id"),
                text=self._render_stop_panel(session=ended, language=language),
                reply_markup=None,
            )
            return True

        try:
            draft_id = int(parts[2])
        except ValueError:
            await localized_answer("Invalid draft action.", "无效的草稿操作。")
            return True

        draft = self._db.get_telegram_business_draft(draft_id)
        if draft is None:
            await localized_answer("That draft has expired.", "草稿已过期。")
            return True

        # Only the owner of this connection may act on the buttons. Reject
        # whenever the caller's identity doesn't match the connection owner —
        # including when caller_user_id is missing/falsy. The previous
        # `caller_user_id and ...` form skipped this check entirely for a
        # falsy caller_user_id, which is a fail-open authorization bug: it
        # would let anyone act on the draft instead of rejecting them.
        conn = self._db.get_telegram_business_connection(draft["connection_id"])
        if not conn:
            await localized_answer("Connection no longer exists.", "连接已不存在。")
            return True
        if str(caller_user_id) != str(conn.get("owner_user_id")):
            await localized_answer(
                "⛔ Only the connected account owner can use these buttons.",
                "⛔ 只有已连接账户的主人可以使用这些按钮。",
            )
            return True

        if choice in {CHOICE_PAUSE, CHOICE_RESUME}:
            connections = self._db.list_telegram_business_connections(
                owner_user_id=str(conn["owner_user_id"]), enabled_only=True,
            )
            if not connections:
                await localized_answer(
                    "You don't have any active business connections.",
                    "当前没有已启用的 Telegram Business 连接。",
                )
                return True
            chat_id = str(draft["customer_chat_id"])
            if choice == CHOICE_PAUSE:
                for active_conn in connections:
                    paused = list(active_conn.get("paused_chats") or [])
                    if chat_id not in paused:
                        paused.append(chat_id)
                        self._db.set_telegram_business_paused_chats(
                            active_conn["connection_id"], paused,
                        )
                    self._cancel_chat_buffer(
                        f"{active_conn['connection_id']}:{chat_id}"
                    )
                    self._end_auto_session_for_chat(
                        active_conn["connection_id"], chat_id,
                        reason="owner_pause",
                    )
                    self._db.resolve_pending_telegram_business_drafts(
                        active_conn["connection_id"], chat_id, status="discarded",
                    )
                self._clear_edit_capture_for_draft(draft)
                await localized_answer(
                    "⏸ Drafting paused for this chat.",
                    "⏸ 已暂停此聊天的拟稿。",
                )
                await self._show_owner_panel(
                    edit_message_text=edit_message_text,
                    owner_chat_id=conn.get("owner_chat_id"),
                    text=self._render_pause_panel(draft, language=language),
                    reply_markup=self._build_pause_keyboard(
                        draft_id, language=language
                    ),
                )
                return True

            for active_conn in connections:
                paused = list(active_conn.get("paused_chats") or [])
                if chat_id in paused:
                    paused.remove(chat_id)
                    self._db.set_telegram_business_paused_chats(
                        active_conn["connection_id"], paused,
                    )
            risk_suppressed = self._chat_suppressed(conn, chat_id)
            await localized_answer(
                "▶ Drafting resumed for this chat.",
                "▶ 已恢复此聊天的拟稿。",
            )
            await self._show_owner_panel(
                edit_message_text=edit_message_text,
                owner_chat_id=conn.get("owner_chat_id"),
                text=self._render_resume_panel(
                    draft, language=language, risk_suppressed=risk_suppressed,
                ),
                reply_markup=None,
            )
            return True

        if choice not in {
            CHOICE_SEND, CHOICE_EDIT, CHOICE_DISCARD, CHOICE_AUTO,
        }:
            await localized_answer("Unknown action.", "未知操作。")
            return True

        if draft.get("status") != "pending":
            await localized_answer(
                "That draft has expired." if draft.get("status") == "expired"
                else "That draft has already been resolved.",
                "草稿已过期。" if draft.get("status") == "expired" else "草稿已经处理。",
            )
            return True
        if float(draft.get("expires_at") or 0) <= time.time():
            self._db.resolve_telegram_business_draft(draft_id, status="expired")
            await localized_answer("That draft has expired.", "草稿已过期。")
            return True

        if self._chat_suppressed(conn, draft["customer_chat_id"]):
            await localized_answer(
                "This chat is blocked or paused. Resume it before sending.",
                "此聊天已封禁或暂停，请恢复后再发送。",
            )
            return True

        if choice in {CHOICE_SEND, CHOICE_EDIT}:
            active_session = self._db.get_active_telegram_business_auto_session(
                draft["connection_id"], draft["customer_chat_id"]
            )
            if active_session is not None:
                await localized_answer(
                    "Timed auto-reply is active for this chat. Stop it before "
                    "sending or editing a manual draft.",
                    "此聊天正在限时自动回复中，请先停止托管再手动发送或编辑草稿。",
                )
                return True

        if choice == CHOICE_DISCARD:
            self._db.resolve_telegram_business_draft(draft_id, status="discarded")
            self._clear_edit_capture_for_draft(draft)
            await localized_answer("✕ Discarded", "✕ 已丢弃")
            try:
                await edit_message_text(
                    text=self._render_resolved_message(draft, status="discarded", language=language),
                    reply_markup=None,
                )
            except Exception:
                pass
            return True

        if choice == CHOICE_EDIT:
            if not self._db.mark_telegram_business_draft_awaiting_edit(draft_id):
                await localized_answer(
                    "That draft has expired or was already resolved.", "草稿已过期或已经处理。",
                )
                return True
            draft = self._db.get_telegram_business_draft(draft_id) or draft
            self._edit_capture[str(conn["owner_chat_id"])] = draft_id
            await localized_answer("✎ Send me the text to deliver", "✎ 请发来要发送的内容")
            try:
                await edit_message_text(
                    text=(
                        self._render_resolved_message(draft, status="awaiting_edit", language=language)
                        + _localized(
                            language,
                            "\n\n✎ Reply to this DM with the text you want delivered.",
                            "\n\n✎ 请回复这条私信，输入要发送给客户的内容。",
                        )
                    ),
                    reply_markup=None,
                )
            except Exception:
                pass
            return True

        if choice == CHOICE_AUTO:
            if not conn.get("is_enabled"):
                await localized_answer(
                    "Connection no longer exists.", "连接已不存在。"
                )
                return True
            if not self._auto_mode_enabled:
                await localized_answer(
                    "Timed auto-reply is not available.",
                    "限时自动回复当前不可用。",
                )
                return True
            if not conn.get("auto_draft", True):
                await localized_answer(
                    "Drafting is paused. Resume drafting before starting auto-reply.",
                    "自动拟稿已暂停，请先恢复拟稿再开启自动回复。",
                )
                return True
            if not conn.get("can_reply"):
                await localized_answer(
                    (
                        "⚠️ Send-on-your-behalf is OFF — enable it in Telegram → "
                        "Business → Chatbots, then try again."
                    ),
                    "⚠️ 代发权限未开启，请在 Telegram → Business → Chatbots 中开启后重试。",
                )
                return True
            active_session = self._db.get_active_telegram_business_auto_session(
                draft["connection_id"], draft["customer_chat_id"]
            )
            if active_session is not None:
                remaining = self._remaining_minutes(
                    active_session["expires_at"]
                )
                await localized_answer(
                    f"Timed auto-reply is already active ({remaining} min left).",
                    f"该聊天已处于托管中，剩余约 {remaining} 分钟。",
                )
                return True
            self._prune_closed_auto_runtime()
            session = self._db.start_telegram_business_auto_session(
                connection_id=draft["connection_id"],
                customer_chat_id=draft["customer_chat_id"],
                owner_user_id=conn["owner_user_id"],
                duration_seconds=self._auto_mode_seconds,
                source="draft_button",
            )
            if not session:
                live_session = self._db.get_active_telegram_business_auto_session(
                    draft["connection_id"], draft["customer_chat_id"]
                )
                if live_session is not None:
                    remaining = self._remaining_minutes(
                        live_session["expires_at"]
                    )
                    await localized_answer(
                        f"Timed auto-reply is already active ({remaining} min left).",
                        f"该聊天已处于托管中，剩余约 {remaining} 分钟。",
                    )
                else:
                    await localized_answer(
                        "Could not start timed auto-reply.",
                        "无法开启限时自动回复。",
                    )
                return True
            self._cancel_chat_buffer(
                f"{draft['connection_id']}:{draft['customer_chat_id']}"
            )
            self._clear_edit_capture_for_draft(draft)
            claimed_session = self._db.claim_telegram_business_auto_reply(
                session["session_id"], max_replies=self._auto_mode_max_replies,
            )
            if claimed_session is None:
                self._end_auto_session(session["session_id"], reason="start_failed")
                await localized_answer(
                    "Could not start timed auto-reply.",
                    "无法开启限时自动回复。",
                )
                return True
            self._db.set_telegram_business_draft_auto_session(
                draft_id, session["session_id"]
            )
            claimed = self._db.claim_telegram_business_draft_for_send(draft_id)
            if claimed is None:
                self._end_auto_session(session["session_id"], reason="start_failed")
                await localized_answer(
                    "That draft has expired.",
                    "草稿已过期。",
                )
                return True
            # Only one live path into the chat may remain: the auto window.
            # Any newer pending draft is superseded before the current one is
            # sent, so an old Send button cannot race the AI.
            self._db.resolve_pending_telegram_business_drafts(
                draft["connection_id"], draft["customer_chat_id"],
                status="superseded",
            )
            try:
                await self._send(
                    chat_id=int(draft["customer_chat_id"]),
                    text=draft["draft_text"],
                    business_connection_id=draft["connection_id"],
                )
            except Exception as exc:
                logger.warning(
                    "Business auto-reply start send failed (%s)",
                    type(exc).__name__,
                )
                self._db.release_telegram_business_draft_send(draft_id)
                self._db.clear_telegram_business_draft_auto_session(draft_id)
                self._end_auto_session(session["session_id"], reason="send_error")
                await localized_answer(
                    "⚠️ Send failed. Telegram did not accept the message.",
                    "⚠️ 发送失败，Telegram 未接受此消息。",
                )
                return True
            self._db.resolve_telegram_business_draft(
                draft_id, status="sent", final_sent_text=draft["draft_text"],
            )
            latest_session = self._db.get_telegram_business_auto_session(
                session["session_id"]
            )
            if (
                latest_session is not None
                and latest_session.get("ended_at") is None
            ):
                self._remember_auto_turn(
                    session["session_id"],
                    draft["customer_text"],
                    draft["draft_text"],
                )
                self._schedule_auto_expiry(session)
            remaining = self._remaining_minutes(session["expires_at"])
            await localized_answer(
                "🚀 Current draft sent; timed auto-reply started.",
                "🚀 当前草稿已发送，已开启限时自动回复。",
            )
            await self._show_owner_panel(
                edit_message_text=edit_message_text,
                owner_chat_id=conn.get("owner_chat_id"),
                text=self._render_auto_panel(
                    draft=draft,
                    total_minutes=self._auto_minutes(),
                    remaining_minutes=remaining,
                    language=language,
                ),
                reply_markup=self._build_auto_keyboard(
                    session["session_id"], draft_id, language=language,
                ),
            )
            return True

        if choice == CHOICE_SEND:
            if not conn.get("can_reply"):
                await localized_answer(
                    (
                        "⚠️ Send-on-your-behalf is OFF — enable it in Telegram → "
                        "Business → Chatbots, then try again."
                    ),
                    "⚠️ 代发权限未开启，请在 Telegram → Business → Chatbots 中开启后重试。",
                )
                return True
            claimed = self._db.claim_telegram_business_draft_for_send(draft_id)
            if claimed is None:
                latest = self._db.get_telegram_business_draft(draft_id)
                expired = not latest or latest.get("status") == "expired"
                await localized_answer(
                    "That draft has expired." if expired else "That draft is already being sent or was resolved.",
                    "草稿已过期。" if expired else "草稿正在发送或已经处理。",
                )
                return True
            draft = claimed
            try:
                await self._send(
                    chat_id=int(draft["customer_chat_id"]),
                    text=draft["draft_text"],
                    business_connection_id=draft["connection_id"],
                )
            except Exception as exc:
                logger.warning("Business send failed (%s)", type(exc).__name__)
                self._db.release_telegram_business_draft_send(draft_id)
                await localized_answer(
                    "⚠️ Send failed. Telegram did not accept the message.",
                    "⚠️ 发送失败，Telegram 未接受此消息。",
                )
                return True

            self._db.resolve_telegram_business_draft(
                draft_id, status="sent", final_sent_text=draft["draft_text"],
            )
            self._clear_edit_capture_for_draft(draft)
            await localized_answer("✓ Sent", "✓ 已发送")
            try:
                await edit_message_text(
                    text=self._render_resolved_message(draft, status="sent", language=language),
                    reply_markup=None,
                )
            except Exception:
                pass
            return True

        await localized_answer("Unknown action.", "未知操作。")
        return True

    # ------------------------------------------------------------------
    # Owner-side "next message after Edit = the actual reply text" capture.
    # ------------------------------------------------------------------

    async def maybe_handle_edit_capture(
        self,
        *,
        owner_chat_id: str,
        text: str,
    ) -> bool:
        """If the owner just tapped Edit, treat their next DM as the override.

        Returns True if the message was consumed by the edit-capture flow
        (so the caller shouldn't dispatch it to the normal command path).
        """
        draft_id = self._edit_capture.pop(str(owner_chat_id), None)
        if draft_id is None:
            return False

        draft = self._db.get_telegram_business_draft(draft_id)
        conn = self._db.get_telegram_business_connection(draft["connection_id"]) if draft else None
        language = (draft or {}).get("owner_language_code") or "en"
        if conn:
            language = self._db.owner_language(conn["owner_user_id"])
        override = (text or "").strip()
        if not override:
            # Empty edit attempt → restore capture and let the user retry.
            self._edit_capture[str(owner_chat_id)] = draft_id
            try:
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=_localized(
                        language,
                        "✎ Edit cancelled (empty text). Tap Edit again if you want to try.",
                        "✎ 编辑内容为空，请重新发来要发送给客户的内容。",
                    ),
                    disable_notification=True,
                )
            except Exception:
                pass
            return True

        if not draft or draft.get("status") not in {"pending", "awaiting_edit"}:
            try:
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=_localized(language, "That draft has expired or was already resolved.", "草稿已过期或已经处理。"),
                    disable_notification=True,
                )
            except Exception:
                pass
            return True
        if float(draft.get("expires_at") or 0) <= time.time():
            self._db.resolve_telegram_business_draft(draft_id, status="expired")
            try:
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=_localized(language, "That draft has expired.", "草稿已过期。"),
                    disable_notification=True,
                )
            except Exception:
                pass
            return True

        if not conn:
            return True
        active_session = self._db.get_active_telegram_business_auto_session(
            draft["connection_id"], draft["customer_chat_id"]
        )
        if active_session is not None:
            try:
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=_localized(
                        language,
                        "Timed auto-reply is active for this chat. Stop it "
                        "before sending an edited reply.",
                        "此聊天正在限时自动回复中，请先停止托管再发送编辑后的回复。",
                    ),
                    disable_notification=False,
                )
            except Exception:
                pass
            return True
        if self._chat_suppressed(conn, draft["customer_chat_id"]):
            try:
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=_localized(
                        language,
                        "This chat is blocked or paused. Resume it before sending an edited reply.",
                        "此聊天已封禁或暂停，请恢复后再发送编辑后的回复。",
                    ),
                    disable_notification=False,
                )
            except Exception:
                pass
            return True
        if not conn.get("can_reply"):
            try:
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=_localized(
                        language,
                        (
                            "⚠️ Send-on-your-behalf is OFF in Telegram → Business → "
                            "Chatbots. I can't deliver this — copy the text and send it "
                            "manually."
                        ),
                        "⚠️ Telegram → Business → Chatbots 中的代发权限未开启，无法代发，请手动发送。",
                    ),
                    disable_notification=False,
                )
            except Exception:
                pass
            return True

        try:
            await self._send(
                chat_id=int(draft["customer_chat_id"]),
                text=override,
                business_connection_id=draft["connection_id"],
            )
        except Exception as exc:
            logger.warning("Business edit-send failed (%s)", type(exc).__name__)
            try:
                await self._send(
                    chat_id=int(owner_chat_id),
                    text=_localized(
                        language, "⚠️ Send failed. Telegram did not accept the message.",
                        "⚠️ 发送失败，Telegram 未接受此消息。",
                    ),
                    disable_notification=False,
                )
            except Exception:
                pass
            return True

        self._db.resolve_telegram_business_draft(
            draft_id, status="edited", final_sent_text=override,
        )
        try:
            await self._send(
                chat_id=int(owner_chat_id),
                text=_localized(language, "✓ Sent (edited):", "✓ 已发送（已编辑）：") + f"\n\n{override}",
                disable_notification=True,
            )
        except Exception:
            pass
        return True

    # ------------------------------------------------------------------
    # /biz slash command (owner-only).
    # ------------------------------------------------------------------

    async def handle_biz_command(
        self,
        *,
        owner_user_id: str,
        owner_chat_id: str,
        args: List[str],
        language_code: Optional[str] = None,
    ) -> str:
        """Process /biz subcommands.  Returns text the adapter should send back.

        Supported:
          /biz                 — status dashboard
          /biz pause           — set auto_draft=False on all this user's connections
          /biz resume          — set auto_draft=True on all this user's connections
          /biz off <chat_id>   — add a customer chat to the paused list
          /biz on  <chat_id>   — remove a customer chat from the paused list
        """
        connections = self._db.list_telegram_business_connections(
            owner_user_id=str(owner_user_id), enabled_only=False,
        )
        if language_code:
            self._db.owner_language(str(owner_user_id), language_code)
        language = language_code or self._db.owner_language(str(owner_user_id))
        if connections and not any(
            str(connection.get("owner_chat_id")) == str(owner_chat_id)
            for connection in connections
        ):
            return _localized(
                language,
                "⚠️ /biz commands are available only in the connected owner's private chat.",
                "⚠️ /biz 命令只能在已连接账户主人的私聊中使用。",
            )
        active = [c for c in connections if c.get("is_enabled")]

        if not args:
            return self._render_status(
                connections=connections,
                owner_chat_id=owner_chat_id,
                language=language,
                auto_sessions=self._db.list_active_telegram_business_auto_sessions(
                    connection_ids=[c["connection_id"] for c in active]
                ),
            )

        sub = args[0].lower()
        if sub == "auto":
            if len(args) >= 3 and args[1].lower() == "stop":
                chat_arg = args[2].strip()
                if not chat_arg:
                    return _localized(
                        language,
                        "Usage: /biz auto stop <chat_id>",
                        "用法：/biz auto stop <chat_id>",
                    )
                if not active:
                    return _localized(
                        language,
                        "You don't have any active business connections.",
                        "当前没有已启用的 Telegram Business 连接。",
                    )
                stopped = 0
                for conn in active:
                    if self._end_auto_session_for_chat(
                        conn["connection_id"], chat_arg, reason="owner_command"
                    ):
                        stopped += 1
                if stopped:
                    return _localized(
                        language,
                        f"⏹ Stopped timed auto-reply for chat {chat_arg}.",
                        f"⏹ 已停止聊天 {chat_arg} 的限时自动回复。",
                    )
                return _localized(
                    language,
                    f"No active timed auto-reply for chat {chat_arg}.",
                    f"聊天 {chat_arg} 当前没有进行中的限时自动回复。",
                )
            return _localized(
                language,
                "Usage: /biz auto stop <chat_id>",
                "用法：/biz auto stop <chat_id>",
            )

        if sub == "risk":
            if len(args) == 1 or args[1].lower() == "list":
                return self._render_risk_status(
                    connections=connections,
                    controls=self._db.list_telegram_business_chat_controls(
                        connection_ids=[c["connection_id"] for c in connections]
                    ),
                    language=language,
                )
            if len(args) >= 3:
                nested = args[1].lower()
                mapped = {"resume": "unblock"}.get(nested, nested)
                if mapped in {"block", "unblock", "tempblock", "allow", "unallow"}:
                    return await self.handle_biz_command(
                        owner_user_id=owner_user_id,
                        owner_chat_id=owner_chat_id,
                        args=[mapped, *args[2:]],
                        language_code=language,
                    )
            return _localized(
                language,
                (
                    "Usage:\n"
                    "  /biz risk list\n"
                    "  /biz risk resume <chat_id>\n"
                    "  /biz risk block <chat_id>\n"
                    "  /biz risk tempblock <chat_id> <minutes>\n"
                    "  /biz risk allow <chat_id>\n"
                    "  /biz risk unallow <chat_id>\n"
                ),
                (
                    "用法：\n"
                    "  /biz risk list\n"
                    "  /biz risk resume <chat_id>\n"
                    "  /biz risk block <chat_id>\n"
                    "  /biz risk tempblock <chat_id> <minutes>\n"
                    "  /biz risk allow <chat_id>\n"
                    "  /biz risk unallow <chat_id>\n"
                ),
            )

        if sub in {"block", "tempblock", "unblock", "allow", "unallow"}:
            chat_arg = args[1].strip() if len(args) >= 2 else ""
            if not chat_arg:
                return _localized(
                    language,
                    f"Usage: /biz {sub} <chat_id>",
                    f"用法：/biz {sub} <chat_id>",
                )
            if not active:
                return _localized(
                    language,
                    "You don't have any active business connections.",
                    "当前没有已启用的 Telegram Business 连接。",
                )
            seconds = self._temp_block_seconds
            if sub == "tempblock":
                try:
                    minutes = max(1, min(60 * 24 * 30, int(args[2])))
                except (IndexError, ValueError):
                    return _localized(
                        language,
                        "Usage: /biz tempblock <chat_id> <minutes>",
                        "用法：/biz tempblock <chat_id> <minutes>",
                    )
                seconds = minutes * 60.0
            changed = 0
            for conn in active:
                conn_id = conn["connection_id"]
                existing = self._db.get_telegram_business_chat_control(conn_id, chat_arg)
                if sub == "unblock":
                    if existing and existing.get("enforcement_state") in {"blocked", "temp_block"}:
                        self._db.clear_telegram_business_chat_control(
                            conn_id, chat_arg, actor="owner_command"
                        )
                        if existing.get("last_risk_event_id"):
                            self._db.resolve_telegram_business_risk_event(
                                existing["last_risk_event_id"]
                            )
                        changed += 1
                elif sub == "allow":
                    self._db.set_telegram_business_chat_control(
                        conn_id, chat_arg, screening_state="active",
                        enforcement_state="allowlisted", blocked_until=None,
                        reason_code="owner_allowlist", source="owner_command",
                    )
                    changed += 1
                elif sub == "unallow":
                    if existing and existing.get("enforcement_state") == "allowlisted":
                        self._db.clear_telegram_business_chat_control(
                            conn_id, chat_arg, actor="owner_command"
                        )
                        changed += 1
                else:
                    enforcement = "blocked" if sub == "block" else "temp_block"
                    self._db.set_telegram_business_chat_control(
                        conn_id, chat_arg, screening_state="risk_hold",
                        enforcement_state=enforcement,
                        blocked_until=(time.time() + seconds if enforcement == "temp_block" else None),
                        reason_code="owner_command", source="owner_command",
                    )
                    self._db.block_pending_telegram_business_drafts(conn_id, chat_arg)
                    self._end_auto_session_for_chat(
                        conn_id, chat_arg, reason="owner_command"
                    )
                    changed += 1
            if sub == "block" and changed:
                # CLI permanent block: same purge as the inline button.
                owner_chat_id = active[0].get("owner_chat_id") if active else None
                self._launch_history_purge(
                    chat_arg, owner_chat_id, language=language
                )
            if sub == "unblock":
                return _localized(
                    language,
                    f"▶ Unblocked chat {chat_arg}. New messages will be screened.",
                    f"▶ 已解除聊天 {chat_arg} 的封禁，新消息将继续进行风险筛查。",
                )
            if sub == "allow":
                return _localized(
                    language,
                    f"✅ Chat {chat_arg} added to the local allowlist.",
                    f"✅ 聊天 {chat_arg} 已加入本地白名单。",
                )
            if sub == "unallow":
                return _localized(
                    language,
                    f"✅ Chat {chat_arg} removed from the local allowlist.",
                    f"✅ 聊天 {chat_arg} 已移出本地白名单。",
                )
            if sub == "tempblock":
                return _localized(
                    language,
                    f"⏱ Chat {chat_arg} locally blocked for {int(seconds / 60)} minute(s).",
                    f"⏱ 聊天 {chat_arg} 已本地封禁 {int(seconds / 60)} 分钟。",
                )
            return _localized(
                language,
                f"⛔ Chat {chat_arg} permanently blocked locally.",
                f"⛔ 聊天 {chat_arg} 已永久本地封禁。",
            )

        if sub in {"pause", "resume"}:
            target = (sub == "resume")
            if not active:
                return _localized(
                    language,
                    "You don't have any active business connections.",
                    "当前没有已启用的 Telegram Business 连接。",
                )
            for conn in active:
                self._db.set_telegram_business_auto_draft(
                    conn["connection_id"], auto_draft=target,
                )
                if not target:
                    self._end_auto_sessions_for_connection(
                        conn["connection_id"], reason="global_pause"
                    )
            verb = _localized(
                language,
                "▶ Resumed drafting." if target else "⏸ Paused drafting.",
                "▶ 已恢复自动拟稿。" if target else "⏸ 已暂停自动拟稿。",
            )
            count = (
                f"{len(active)} 个连接" if _is_chinese(language)
                else f"{len(active)} connection{'s' if len(active) != 1 else ''}"
            )
            return f"{verb}  ({count})"

        if sub in {"off", "on"} and len(args) >= 2:
            chat_arg = args[1].strip()
            if not active:
                return _localized(
                    language,
                    "You don't have any active business connections.",
                    "当前没有已启用的 Telegram Business 连接。",
                )
            updated = 0
            for conn in active:
                paused = list(conn.get("paused_chats") or [])
                if sub == "off":
                    self._cancel_chat_buffer(
                        f"{conn['connection_id']}:{chat_arg}"
                    )
                    self._end_auto_session_for_chat(
                        conn["connection_id"], chat_arg, reason="owner_command"
                    )
                    self._db.resolve_pending_telegram_business_drafts(
                        conn["connection_id"], chat_arg, status="discarded",
                    )
                if sub == "off" and chat_arg not in paused:
                    paused.append(chat_arg)
                    self._db.set_telegram_business_paused_chats(
                        conn["connection_id"], paused,
                    )
                    updated += 1
                elif sub == "on" and chat_arg in paused:
                    paused.remove(chat_arg)
                    self._db.set_telegram_business_paused_chats(
                        conn["connection_id"], paused,
                    )
                    updated += 1
            if updated:
                return _localized(
                    language,
                    (
                        f"✓ Chat {chat_arg} "
                        f"{'muted in' if sub == 'off' else 're-enabled for'} "
                        f"{updated} connection(s)."
                    ),
                    (
                        f"✓ 聊天 {chat_arg} 已在 {updated} 个连接中"
                        f"{'暂停拟稿' if sub == 'off' else '恢复拟稿'}。"
                    ),
                )
            return _localized(
                language,
                f"No change — {chat_arg} was already in that state.",
                f"无需更改：聊天 {chat_arg} 已经处于该状态。",
            )

        return self._render_biz_menu(
            language,
            heading="用法：" if _is_chinese(language) else "Usage:",
        )

    # ------------------------------------------------------------------
    # Rendering helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _render_draft_owner_message(
        *, customer_name: str, customer_text: str, draft_text: str,
        owner_draft_text: Optional[str] = None,
        owner_language: Optional[str] = None,
        customer_language: Optional[str] = None,
        customer_is_premium: bool = False,
    ) -> str:
        """Build the plain-text owner-DM body that carries one draft."""
        premium = (
            "⭐ Telegram Premium 用户\n\n"
            if _is_chinese(owner_language) else
            "⭐ Telegram Premium customer\n\n"
        ) if customer_is_premium else ""
        if owner_draft_text and _languages_differ(owner_language, customer_language):
            if _is_chinese(owner_language):
                draft_section = (
                    "📝 你的语言版本：\n"
                    f"{owner_draft_text}\n\n"
                    "🌐 客户语言版本（点击发送时使用）：\n"
                    f"{draft_text}"
                )
            else:
                draft_section = (
                    "📝 Draft in your language:\n"
                    f"{owner_draft_text}\n\n"
                    "🌐 Customer-language version (sent on approval):\n"
                    f"{draft_text}"
                )
        else:
            title = _localized(owner_language, "📝 Suggested reply:", "📝 建议回复：")
            draft_section = f"{title}\n{draft_text}"
        customer_heading = _localized(
            owner_language,
            f"💬 {customer_name} wrote:",
            f"💬 {customer_name} 发来消息：",
        )
        return (
            f"{premium}"
            f"{customer_heading}\n"
            f"{_quote_block(customer_text, language=owner_language)}\n\n"
            f"{draft_section}"
        )

    @staticmethod
    def _render_auto_sent_message(
        *,
        customer_name: str,
        customer_text: str,
        draft_text: str,
        owner_draft_text: Optional[str],
        owner_language: Optional[str],
        customer_language: Optional[str],
        remaining_minutes: int,
    ) -> str:
        chinese = _is_chinese(owner_language)
        if chinese:
            text = (
                f"🤖 已自动回复（托管剩余 {int(remaining_minutes)} 分钟）\n\n"
                f"客户：{customer_name}\n"
                f"客户消息：\n{_quote_block(customer_text, language=owner_language)}\n\n"
                f"已发送：\n{draft_text}"
            )
            if owner_draft_text and _languages_differ(owner_language, customer_language):
                text += f"\n\n📝 你的语言版本：\n{owner_draft_text}"
            return text
        text = (
            f"🤖 Auto-replied ({int(remaining_minutes)} min left in custody)\n\n"
            f"Customer: {customer_name}\n"
            f"Their message:\n{_quote_block(customer_text)}\n\n"
            f"Sent:\n{draft_text}"
        )
        if owner_draft_text and _languages_differ(owner_language, customer_language):
            text += f"\n\n📝 Your-language version:\n{owner_draft_text}"
        return text

    @staticmethod
    def _render_auto_panel(
        *,
        draft: Dict[str, Any],
        total_minutes: int,
        remaining_minutes: int,
        language: Optional[str],
    ) -> str:
        chat_id = draft.get("customer_chat_id", "")
        if _is_chinese(language):
            return (
                f"✅ 当前草稿已发送，并开启 {int(total_minutes)} 分钟自动回复\n"
                f"剩余约 {int(remaining_minutes)} 分钟\n"
                f"聊天：{chat_id}\n\n"
                "后续消息会自动筛查并回复，无需你审核。\n"
                "风险拦截、发送失败或达到安全上限时会自动停止。"
            )
        return (
            f"✅ Current draft sent. Timed auto-reply is ON for "
            f"{int(total_minutes)} minutes.\n"
            f"About {int(remaining_minutes)} min left.\n"
            f"Chat: {chat_id}\n\n"
            "New messages will be screened and answered without your approval.\n"
            "It stops automatically on a risk finding, send failure, or the "
            "safety ceiling."
        )

    @staticmethod
    def _render_pause_panel(
        draft: Dict[str, Any], *, language: Optional[str]
    ) -> str:
        chat_id = draft.get("customer_chat_id", "")
        if _is_chinese(language):
            return (
                "⏸ 已暂停此聊天的拟稿\n\n"
                f"聊天：{chat_id}\n"
                "后续客户消息不会生成草稿、不会自动回复，也不会打扰你。"
            )
        return (
            "⏸ Drafting is paused for this chat.\n\n"
            f"Chat: {chat_id}\n"
            "New customer messages will not create drafts or auto-replies, "
            "and will not notify you."
        )

    @staticmethod
    def _render_resume_panel(
        draft: Dict[str, Any], *, language: Optional[str], risk_suppressed: bool
    ) -> str:
        chat_id = draft.get("customer_chat_id", "")
        if _is_chinese(language):
            text = (
                "▶ 已恢复此聊天的拟稿\n\n"
                f"聊天：{chat_id}\n"
                "新消息会重新生成草稿，仍需你审核发送。"
            )
            if risk_suppressed:
                text += "\n\n⚠️ 此聊天仍处于风险暂停或本地封禁，需先解除风险限制。"
            return text
        text = (
            "▶ Drafting resumed for this chat.\n\n"
            f"Chat: {chat_id}\n"
            "New messages will create drafts for your approval again."
        )
        if risk_suppressed:
            text += (
                "\n\n⚠️ This chat is still risk-held or locally blocked. "
                "Clear the risk control first."
            )
        return text

    @staticmethod
    def _render_stop_panel(
        *, session: Dict[str, Any], language: Optional[str]
    ) -> str:
        chat_id = session.get("customer_chat_id", "")
        if _is_chinese(language):
            return (
                "⏹ 已停止限时自动回复\n\n"
                f"聊天：{chat_id}\n"
                "后续消息将恢复为人工审核草稿。"
            )
        return (
            "⏹ Timed auto-reply stopped.\n\n"
            f"Chat: {chat_id}\n"
            "New messages will return to owner-approved drafts."
        )

    @staticmethod
    def _render_resolved_message(
        draft: Dict[str, Any], *, status: str, language: Optional[str] = None,
    ) -> str:
        """Re-render the owner DM after a button decision."""
        language = language or draft.get("owner_language_code") or "en"
        headers = {
            "sent": ("✓ Sent", "✓ 已发送"),
            "edited": ("✓ Sent (edited)", "✓ 已发送（已编辑）"),
            "discarded": ("✕ Discarded", "✕ 已丢弃"),
            "expired": ("⏰ Expired", "⏰ 已过期"),
            "risk_blocked": ("⚠️ Blocked by risk screening", "⚠️ 风险筛查拦截"),
            "awaiting_edit": ("✎ Edit", "✎ 待编辑"),
        }
        header = _localized(language, *headers.get(status, (status, status)))
        customer_heading = _localized(language, "💬 Customer wrote:", "💬 客户消息：")
        draft_heading = _localized(language, "📝 Draft was:", "📝 回复草稿：")
        return (
            f"{header}\n\n"
            f"{customer_heading}\n{_quote_block(draft.get('customer_text', ''), language=language)}\n\n"
            f"{draft_heading}\n{draft.get('draft_text', '')}"
        )

    @staticmethod
    def _render_status(
        *, connections: List[Dict[str, Any]], owner_chat_id: str,
        language: str = "en",
        auto_sessions: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        if not connections:
            status = _localized(
                language,
                (
                    "You haven't connected this bot to any Telegram Business account yet.\n\n"
                    "Open Telegram → Settings → Business → Chatbots, paste my @username, "
                    "and pick which chats I can see."
                ),
                (
                    "你还没有将此机器人连接到任何 Telegram Business 账户。\n\n"
                    "打开 Telegram → 设置 → Business → Chatbots，添加我的机器人，"
                    "然后选择我可以访问的聊天。"
                ),
            )
            version = (
                f"Version: v{PLUGIN_VERSION}" if not _is_chinese(language)
                else f"版本：v{PLUGIN_VERSION}"
            )
            return f"{version}\n\n{status}"
        chinese = _is_chinese(language)
        lines = [
            "📋 Business Mode 状态" if chinese else "📋 Business Mode status",
            f"版本：v{PLUGIN_VERSION}" if chinese else f"Version: v{PLUGIN_VERSION}",
            "",
        ]
        sessions_by_connection: Dict[str, List[Dict[str, Any]]] = {}
        for session in auto_sessions or []:
            sessions_by_connection.setdefault(
                str(session.get("connection_id")), []
            ).append(session)
        for c in connections:
            if chinese:
                state = "🟢 已启用" if c.get("is_enabled") else "⚪ 已结束"
                auto = "自动拟稿开启" if c.get("auto_draft") else "自动拟稿已暂停"
                send_perm = "代发权限开启" if c.get("can_reply") else "代发权限关闭"
            else:
                state = "🟢 active" if c.get("is_enabled") else "⚪ ended"
                auto = "drafting ON" if c.get("auto_draft") else "drafting PAUSED"
                send_perm = "send ON" if c.get("can_reply") else "send OFF"
            paused = c.get("paused_chats") or []
            paused_note = (
                (f" — 已暂停聊天：{', '.join(paused)}" if chinese else
                 f" — muted chats: {', '.join(paused)}")
                if paused else ""
            )
            lines.append(
                f"• {state}  ·  {auto}  ·  {send_perm}{paused_note}"
            )
            for session in sessions_by_connection.get(
                str(c.get("connection_id")), []
            ):
                remaining = BusinessModeManager._remaining_minutes(
                    session["expires_at"]
                )
                lines.append(
                    (
                        f"  🤖 托管中：聊天 {session['customer_chat_id']}，"
                        f"剩余约 {remaining} 分钟"
                    ) if chinese else (
                        f"  🤖 auto-reply: chat {session['customer_chat_id']}, "
                        f"about {remaining} min left"
                    )
                )
        lines.append("")
        lines.append(
            BusinessModeManager._render_biz_menu(
                language,
                heading="命令：" if chinese else "Commands:",
            )
        )
        return "\n".join(lines)

    @staticmethod
    def _render_biz_menu(language: str = "en", *, heading: str = "Commands:") -> str:
        """Render the complete /biz command menu in the owner's language."""
        if _is_chinese(language):
            return (
                f"{heading}\n"
                "  /biz — 查看状态和此菜单\n"
                "  /biz pause — 暂停所有聊天的自动拟稿\n"
                "  /biz resume — 恢复所有聊天的自动拟稿\n"
                "  /biz off <chat_id> — 暂停某个聊天的拟稿\n"
                "  /biz on <chat_id> — 恢复某个聊天的拟稿\n"
                "  /biz auto stop <chat_id> — 停止某个聊天的限时自动回复\n"
                "  /biz risk list — 查看风险暂停和本地封禁聊天\n"
                "  /biz risk resume <chat_id> — 恢复风险筛查\n"
                "  /biz risk block <chat_id> — 永久本地封禁聊天\n"
                "  /biz risk tempblock <chat_id> <minutes> — 临时本地封禁\n"
                "  /biz risk unblock <chat_id> — 解除本地封禁\n"
                "  /biz risk allow <chat_id> — 加入本地白名单\n"
                "  /biz risk unallow <chat_id> — 移出本地白名单"
            )
        return (
            f"{heading}\n"
            "  /biz — show status and this menu\n"
            "  /biz pause — pause automatic drafting for all chats\n"
            "  /biz resume — resume automatic drafting for all chats\n"
            "  /biz off <chat_id> — pause drafting for one chat\n"
            "  /biz on <chat_id> — resume drafting for one chat\n"
            "  /biz auto stop <chat_id> — stop timed auto-reply for one chat\n"
            "  /biz risk list — show risk-held and locally blocked chats\n"
            "  /biz risk resume <chat_id> — resume risk screening\n"
            "  /biz risk block <chat_id> — permanently block a chat locally\n"
            "  /biz risk tempblock <chat_id> <minutes> — temporary local block\n"
            "  /biz risk unblock <chat_id> — release a local block\n"
            "  /biz risk allow <chat_id> — add a chat to the local allowlist\n"
            "  /biz risk unallow <chat_id> — remove a chat from the local allowlist"
        )

    @staticmethod
    def _render_risk_status(
        *, connections: List[Dict[str, Any]], controls: List[Dict[str, Any]],
        language: str = "en",
    ) -> str:
        active_ids = {c["connection_id"] for c in connections if c.get("is_enabled")}
        visible = [
            row for row in controls
            if row["connection_id"] in active_ids
            and (
                row.get("screening_state") != "active"
                or row.get("enforcement_state") not in {"none", "allowlisted"}
            )
        ]
        if not visible:
            return _localized(
                language,
                "✅ No risk-held or locally blocked chats.",
                "✅ 没有风险暂停或本地封禁的聊天。",
            )
        chinese = _is_chinese(language)
        lines = ["📋 风险聊天状态\n" if chinese else "📋 Risk chat status\n"]
        screening_labels = {
            "active": "正常",
            "risk_hold": "风险暂停",
            "manual_pause": "手动暂停",
        }
        enforcement_labels = {
            "none": "无",
            "temp_block": "临时封禁",
            "blocked": "已封禁",
            "allowlisted": "已加白名单",
        }
        for row in visible:
            blocked_until = row.get("blocked_until")
            if chinese:
                expiry = f"，截至 {int(blocked_until)}" if blocked_until else ""
                lines.append(
                    f"• 聊天 {row['customer_chat_id']} · "
                    f"{screening_labels.get(row.get('screening_state'), '未知')} · "
                    f"{enforcement_labels.get(row.get('enforcement_state'), '未知')}"
                    f"{expiry} · 原因：{_risk_label(row.get('reason_code'), language)}"
                )
            else:
                expiry = f" until {int(blocked_until)}" if blocked_until else ""
                lines.append(
                    f"• chat {row['customer_chat_id']} · "
                    f"{row.get('screening_state')} · {row.get('enforcement_state')}{expiry} · "
                    f"reason: {row.get('reason_code') or 'unknown'}"
                )
        lines.append("")
        lines.append(
            "使用 /biz unblock <chat_id> 或 /biz allow <chat_id> 恢复处理。"
            if chinese else
            "Use /biz unblock <chat_id> or /biz allow <chat_id> to restore handling."
        )
        return "\n".join(lines)

    @staticmethod
    def _build_draft_keyboard_full(
        draft_id: int,
        *,
        can_reply: bool,
        language: str = "en",
        auto_available: bool = False,
        auto_minutes: int = 10,
    ):
        """Draft keyboard with the custody and pause controls appended."""
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        zh = str(language).lower().startswith("zh")
        if zh:
            base = BusinessModeManager._build_draft_keyboard(
                draft_id, can_reply=can_reply, language=language,
            )
        else:
            # Preserve the long-standing call shape for integrations that wrap
            # or replace this helper and only accept ``can_reply``.
            base = BusinessModeManager._build_draft_keyboard(
                draft_id, can_reply=can_reply,
            )
        rows = list(base.inline_keyboard)
        row = []
        if can_reply and auto_available:
            row.append(InlineKeyboardButton(
                (
                    f"🚀 发送并托管{int(auto_minutes)}分钟" if zh else
                    f"🚀 Send & auto {int(auto_minutes)} min"
                ),
                callback_data=f"{CALLBACK_PREFIX}{CHOICE_AUTO}:{draft_id}",
            ))
        row.append(InlineKeyboardButton(
            ("⏸ 暂停此聊天拟稿" if zh else "⏸ Pause this chat"),
            callback_data=f"{CALLBACK_PREFIX}{CHOICE_PAUSE}:{draft_id}",
        ))
        rows.append(row)
        return InlineKeyboardMarkup(rows)

    @staticmethod
    def _build_auto_keyboard(
        session_id: int, draft_id: int, *, language: str = "en"
    ):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        zh = str(language).lower().startswith("zh")
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(
                ("⏹ 停止托管" if zh else "⏹ Stop auto"),
                callback_data=f"{CALLBACK_PREFIX}{CHOICE_STOP}:{session_id}",
            ),
            InlineKeyboardButton(
                ("⏸ 暂停此聊天拟稿" if zh else "⏸ Pause this chat"),
                callback_data=f"{CALLBACK_PREFIX}{CHOICE_PAUSE}:{draft_id}",
            ),
        ]])

    @staticmethod
    def _build_pause_keyboard(draft_id: int, *, language: str = "en"):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        zh = str(language).lower().startswith("zh")
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(
                ("▶ 恢复拟稿" if zh else "▶ Resume drafts"),
                callback_data=f"{CALLBACK_PREFIX}{CHOICE_RESUME}:{draft_id}",
            ),
        ]])

    @staticmethod
    def _build_draft_keyboard(draft_id: int, *, can_reply: bool, language: str = "en"):
        """Construct the inline keyboard for one draft.

        Imported lazily so the module is importable when python-telegram-bot
        is missing (matches the lazy-deps pattern used elsewhere in the
        adapter).
        """
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        zh = str(language).lower().startswith("zh")
        row = []
        if can_reply:
            row.append(InlineKeyboardButton(
                ("✓ 发送" if zh else "✓ Send"), callback_data=f"{CALLBACK_PREFIX}{CHOICE_SEND}:{draft_id}",
            ))
        row.append(InlineKeyboardButton(
            ("✎ 编辑" if zh else "✎ Edit"), callback_data=f"{CALLBACK_PREFIX}{CHOICE_EDIT}:{draft_id}",
        ))
        row.append(InlineKeyboardButton(
            ("✕ 丢弃" if zh else "✕ Discard"), callback_data=f"{CALLBACK_PREFIX}{CHOICE_DISCARD}:{draft_id}",
        ))
        return InlineKeyboardMarkup([row])

    def _localized_onboarding(self, owner_user_id: str) -> str:
        if self._db.owner_language(owner_user_id).lower().startswith("zh"):
            return ("🤝 已连接 Telegram Business 助手。\n\n"
                    "收到客户消息后，我会生成回复草稿并发送给你审核。\n"
                    "请点击【发送】【编辑】或【丢弃】；除你主动开启的托管窗口外，不会自动发送。\n"
                    "【发送并托管】会先发送当前草稿，再在限时窗口内自动回复该聊天；"
                    "到期、触发风险或发送失败会自动停止。\n"
                    "【暂停此聊天拟稿】后，该客户的消息不会拟稿、不会自动回复，也不会提醒你。\n\n"
                    "常用命令：/biz、/biz pause、/biz resume、/biz auto stop <chat_id>、/biz risk list")
        return ONBOARDING_MESSAGE


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _customer_display_name(message: Any, *, language: Optional[str] = None) -> str:
    """Best-effort human name for the customer who sent ``message``."""
    user = getattr(message, "from_user", None)
    if user is not None:
        for attr in ("full_name", "first_name", "username"):
            val = getattr(user, attr, None)
            if val:
                return str(val)
    chat = getattr(message, "chat", None)
    if chat is not None:
        for attr in ("full_name", "title", "username"):
            val = getattr(chat, attr, None)
            if val:
                return str(val)
    return _localized(language, "Customer", "未知客户")


def _quote_block(text: str, *, max_len: int = 600, language: Optional[str] = None) -> str:
    """Render a customer message as a quoted block for the owner DM."""
    if not text:
        return _localized(language, "  (no text)", "  （无内容）")
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return "\n".join(f"  > {line}" for line in text.splitlines())
