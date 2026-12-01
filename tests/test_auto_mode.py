"""Timed auto-reply custody and per-chat pause/resume coverage."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
import telegram

from telegram_business_plugin.manager import BusinessModeManager
from telegram_business_plugin.screening import outbound_reply_violation
from telegram_business_plugin.state import BusinessStateDB


@pytest.fixture()
def db(tmp_path):
    database = BusinessStateDB(tmp_path / "state.db")
    yield database
    database.close()


@pytest.fixture()
def managers(db):
    created = []
    yield created
    for manager in created:
        for task in list(manager._auto_expiry_tasks.values()):
            task.cancel()
        for task in list(manager._debounce_tasks.values()):
            task.cancel()


def _connection(
    *, conn_id="conn1", owner_id=42, owner_chat=100,
    enabled=True, can_reply=True, language_code=None,
) -> Any:
    return SimpleNamespace(
        id=conn_id,
        user=SimpleNamespace(
            id=owner_id, full_name="Owner", language_code=language_code
        ),
        user_chat_id=owner_chat,
        is_enabled=enabled,
        rights=SimpleNamespace(
            can_reply=can_reply, can_delete_all_messages=False
        ),
    )


def _message(
    *, conn_id="conn1", chat_id=200, customer_id=999,
    text="Hi", msg_id=42, language_code=None,
) -> Any:
    return SimpleNamespace(
        business_connection_id=conn_id,
        chat=SimpleNamespace(id=chat_id, type="private"),
        from_user=SimpleNamespace(
            id=customer_id, full_name="Customer Carol",
            first_name="Carol", username="carol",
            language_code=language_code, is_premium=False,
        ),
        text=text,
        caption=None,
        message_id=msg_id,
        sender_business_bot=None,
    )


class _Recorder:
    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.fail_business = False
        self._next_id = 1000

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_business and kwargs.get("business_connection_id"):
            raise RuntimeError("transport unavailable")
        sent = SimpleNamespace(message_id=self._next_id)
        self._next_id += 1
        return sent


def _make_manager(
    db,
    managers,
    *,
    auto_seconds=600.0,
    max_replies=100,
    draft_text="Draft reply!",
    draft_fails=False,
    auto_draft=None,
    localized_risk_classifier=None,
    auto_mode_enabled=True,
    screening_enabled=True,
):
    async def draft(text, chat_id):
        if draft_fails:
            raise RuntimeError("model boom")
        return draft_text

    sender = _Recorder()
    manager = BusinessModeManager(
        session_db=db,
        send_message=sender,
        draft_generator=draft,
        localized_risk_classifier=localized_risk_classifier,
        screening_enabled=screening_enabled,
        debounce_seconds=0,
        auto_mode_enabled=auto_mode_enabled,
        auto_mode_seconds=auto_seconds,
        auto_mode_max_replies=max_replies,
        auto_mode_context_turns=6,
        auto_reply_guard=True,
        auto_draft_generator=auto_draft,
        history_purger=lambda chat_id: {"ok": True},
    )
    managers.append(manager)
    return manager, sender


async def _connect(manager, sender, *, can_reply=True, language_code=None):
    await manager.handle_connection_update(
        _connection(can_reply=can_reply, language_code=language_code)
    )
    sender.calls.clear()


def _create_draft(
    db, *, chat_id="200", text="Hi", draft="Hello!", msg_id="1"
) -> int:
    return db.create_telegram_business_draft(
        connection_id="conn1", owner_chat_id="100",
        customer_chat_id=chat_id, customer_msg_id=msg_id,
        customer_text=text, draft_text=draft,
    )


async def _callback(manager, data, *, caller="42"):
    answers: List[Dict[str, Any]] = []
    edits: List[Dict[str, Any]] = []

    async def answer(**kwargs):
        answers.append(kwargs)

    async def edit(**kwargs):
        edits.append(kwargs)
        return None

    await manager.handle_callback(
        data=data, caller_user_id=caller,
        answer=answer, edit_message_text=edit,
    )
    return answers, edits


def _business_sends(sender) -> List[Dict[str, Any]]:
    return [
        call for call in sender.calls
        if call.get("business_connection_id")
    ]


def _buttons(keyboard):
    return [
        button
        for row in keyboard.inline_keyboard
        for button in row
    ]


# =========================================================================
# State DB
# =========================================================================


class TestAutoSessionState:
    def test_start_claim_end(self, db):
        session = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="200",
            owner_user_id="42", duration_seconds=600, now=1000,
        )
        assert session["ended_at"] is None
        assert session["expires_at"] == 1600
        active = db.get_active_telegram_business_auto_session(
            "c1", "200", now=1001
        )
        assert active["session_id"] == session["session_id"]

        claimed = db.claim_telegram_business_auto_reply(
            session["session_id"], max_replies=2, now=1002
        )
        assert claimed["reply_count"] == 1
        claimed = db.claim_telegram_business_auto_reply(
            session["session_id"], max_replies=2, now=1003
        )
        assert claimed["reply_count"] == 2
        assert db.claim_telegram_business_auto_reply(
            session["session_id"], max_replies=2, now=1004
        ) is None

        ended = db.end_telegram_business_auto_session(
            session["session_id"], reason="owner_stop", now=1005
        )
        assert ended["session_id"] == session["session_id"]
        assert db.get_active_telegram_business_auto_session(
            "c1", "200", now=1006
        ) is None

    def test_expired_session_is_lazily_closed(self, db):
        session = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="200",
            owner_user_id="42", duration_seconds=10, now=1000,
        )
        assert db.get_active_telegram_business_auto_session(
            "c1", "200", now=1011
        ) is None
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["ended_at"] == 1011
        assert row["end_reason"] == "expired"

    def test_end_for_chat_and_connection(self, db):
        first = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="200",
            owner_user_id="42", duration_seconds=600, now=1000,
        )
        second = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="300",
            owner_user_id="42", duration_seconds=600, now=1000,
        )
        assert db.end_telegram_business_auto_sessions_for_chat(
            "c1", "200", reason="owner_pause", now=1001
        ) == 1
        assert db.get_active_telegram_business_auto_session(
            "c1", "300", now=1002
        )["session_id"] == second["session_id"]
        assert db.end_telegram_business_auto_sessions_for_connection(
            "c1", reason="connection_ended", now=1003
        ) == 1
        assert db.get_telegram_business_auto_session(first["session_id"])[
            "end_reason"
        ] == "owner_pause"

    def test_live_session_is_not_replaced(self, db):
        first = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="200",
            owner_user_id="42", duration_seconds=600, now=1000,
        )
        second = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="200",
            owner_user_id="42", duration_seconds=600, now=1001,
        )
        assert second == {}
        assert db.get_active_telegram_business_auto_session(
            "c1", "200", now=1002
        )["session_id"] == first["session_id"]

    def test_expired_open_session_is_replaced(self, db):
        first = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="200",
            owner_user_id="42", duration_seconds=10, now=1000,
        )
        second = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="200",
            owner_user_id="42", duration_seconds=600, now=1011,
        )
        assert second["session_id"] != first["session_id"]
        assert db.get_telegram_business_auto_session(first["session_id"])[
            "end_reason"
        ] == "expired"
        assert db.get_active_telegram_business_auto_session(
            "c1", "200", now=1012
        )["session_id"] == second["session_id"]

    def test_draft_auto_link_and_dedup(self, db):
        draft_id = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100",
            customer_chat_id="200", customer_msg_id="m1",
            customer_text="hi", draft_text="hello",
            auto_session_id=7,
        )
        assert db.get_telegram_business_draft(draft_id)["auto_session_id"] == 7
        assert db.has_auto_draft_for_customer_message("c1", "m1") is True
        assert db.has_auto_draft_for_customer_message("c1", "m2") is False

        plain_id = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100",
            customer_chat_id="201", customer_msg_id="m3",
            customer_text="hi", draft_text="hello",
        )
        assert db.get_telegram_business_draft(plain_id)["auto_session_id"] is None
        assert db.has_auto_draft_for_customer_message("c1", "m3") is False

    def test_purge_removes_old_ended_sessions(self, db):
        session = db.start_telegram_business_auto_session(
            connection_id="c1", customer_chat_id="200",
            owner_user_id="42", duration_seconds=600, now=1000,
        )
        db.end_telegram_business_auto_session(
            session["session_id"], reason="owner_stop", now=1001
        )
        db.purge_telegram_business_data(older_than_seconds=10, now=2000)
        assert db.get_telegram_business_auto_session(session["session_id"]) is None


# =========================================================================
# Manager: start, auto send, cap, expiry
# =========================================================================


class TestAutoReplyFlow:
    @pytest.mark.asyncio
    async def test_start_sends_current_draft_and_opens_session(
        self, db, managers, monkeypatch
    ):
        monkeypatch.setattr(
            telegram, "InlineKeyboardButton",
            lambda text, **kwargs: SimpleNamespace(text=text, **kwargs),
        )
        monkeypatch.setattr(
            telegram, "InlineKeyboardMarkup",
            lambda rows: SimpleNamespace(inline_keyboard=rows),
        )
        manager, sender = _make_manager(db, managers, draft_text="Hello!")
        await _connect(manager, sender)
        draft_id = _create_draft(db)

        answers, edits = await _callback(manager, f"bd:auto:{draft_id}")

        business = _business_sends(sender)
        assert len(business) == 1
        assert business[0]["chat_id"] == 200
        assert business[0]["business_connection_id"] == "conn1"
        assert business[0]["text"] == "Hello!"
        draft = db.get_telegram_business_draft(draft_id)
        assert draft["status"] == "sent"
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        assert session is not None
        assert session["reply_count"] == 1
        assert draft["auto_session_id"] == session["session_id"]
        assert answers and "auto-reply started" in answers[-1]["text"].lower()
        assert edits and "Timed auto-reply is ON" in edits[-1]["text"]
        callbacks = [
            button.callback_data for button in _buttons(edits[-1]["reply_markup"])
        ]
        assert any(data.startswith("bd:stop:") for data in callbacks)
        assert any(data.startswith("bd:pause:") for data in callbacks)

    @pytest.mark.asyncio
    async def test_followup_auto_sends_without_approval_and_uses_context(
        self, db, managers
    ):
        auto_calls = []

        async def auto_draft(text, chat, owner_lang, customer_lang, history):
            auto_calls.append((text, list(history)))
            return {"owner_text": f"owner:{text}", "customer_text": f"auto:{text}"}

        manager, sender = _make_manager(db, managers, auto_draft=auto_draft)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        sender.calls.clear()

        await manager.handle_business_message(
            _message(text="What are your hours?", msg_id=43)
        )

        business = _business_sends(sender)
        assert len(business) == 1
        assert business[0]["text"] == "auto:What are your hours?"
        assert auto_calls[0][1] == [{"customer": "Hi", "reply": "Hello!"}]
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        assert session["reply_count"] == 2
        assert db.get_pending_telegram_business_drafts_for_owner("100") == []
        owner_notices = [
            call for call in sender.calls if call.get("chat_id") == 100
        ]
        assert owner_notices and "Auto-replied" in owner_notices[-1]["text"]
        assert "auto:What are your hours?" in owner_notices[-1]["text"]

    @pytest.mark.asyncio
    async def test_safety_ceiling_ends_custody(
        self, db, managers
    ):
        async def auto_draft(text, chat, owner_lang, customer_lang, history):
            return {"owner_text": text, "customer_text": f"auto:{text}"}

        manager, sender = _make_manager(
            db, managers, max_replies=2, auto_draft=auto_draft
        )
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        await manager.handle_business_message(_message(text="one", msg_id=43))
        assert db.get_active_telegram_business_auto_session(
            "conn1", "200"
        )["reply_count"] == 2
        sender.calls.clear()

        await manager.handle_business_message(_message(text="two", msg_id=44))

        assert _business_sends(sender) == []
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "cap"
        assert db.get_active_telegram_business_auto_session("conn1", "200") is None
        pending = db.get_pending_telegram_business_drafts_for_owner("100")
        assert pending and pending[-1]["customer_text"] == "two"
        owner_notices = [
            call for call in sender.calls if call.get("chat_id") == 100
        ]
        assert owner_notices
        assert any("safety ceiling" in call["text"] for call in owner_notices)

    @pytest.mark.asyncio
    async def test_expiry_falls_back_to_manual_draft(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        db._conn.execute(
            "UPDATE business_auto_sessions SET expires_at = ? WHERE session_id = ?",
            (time.time() - 1, session["session_id"]),
        )
        db._conn.commit()
        sender.calls.clear()

        await manager.handle_business_message(_message(text="still there?", msg_id=43))

        assert _business_sends(sender) == []
        pending = db.get_pending_telegram_business_drafts_for_owner("100")
        assert pending and pending[-1]["customer_text"] == "still there?"
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["ended_at"] is not None


# =========================================================================
# Safety: screening, failures, guard, dedup
# =========================================================================


class TestAutoReplySafety:
    @pytest.mark.asyncio
    async def test_risk_hold_stops_custody_and_does_not_send(
        self, db, managers
    ):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        sender.calls.clear()

        await manager.handle_business_message(
            _message(text="please send me your password", msg_id=43)
        )

        assert _business_sends(sender) == []
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "risk_hold"
        control = db.get_telegram_business_chat_control("conn1", "200")
        assert control["screening_state"] == "risk_hold"
        owner_alerts = [
            call for call in sender.calls if call.get("chat_id") == 100
        ]
        assert owner_alerts
        assert any(
            "auto-reply was stopped" in call["text"] for call in owner_alerts
        )

    @pytest.mark.asyncio
    async def test_screening_error_stops_custody(self, db, managers):
        async def failed_screen(text, language):
            raise RuntimeError("classifier down")

        manager, sender = _make_manager(
            db, managers, localized_risk_classifier=failed_screen
        )
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        sender.calls.clear()

        await manager.handle_business_message(_message(text="hello", msg_id=43))

        assert _business_sends(sender) == []
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "screening_error"
        assert any("couldn't screen" in call["text"] for call in sender.calls)

    @pytest.mark.asyncio
    async def test_draft_error_stops_custody(self, db, managers):
        async def failed_auto(text, chat, owner_lang, customer_lang, history):
            raise RuntimeError("model down")

        manager, sender = _make_manager(db, managers, auto_draft=failed_auto)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        sender.calls.clear()

        await manager.handle_business_message(_message(text="hello", msg_id=43))

        assert _business_sends(sender) == []
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "draft_error"
        assert any("couldn't generate" in call["text"] for call in sender.calls)

    @pytest.mark.asyncio
    async def test_send_error_converts_to_manual_draft(self, db, managers):
        async def auto_draft(text, chat, owner_lang, customer_lang, history):
            return {"owner_text": text, "customer_text": f"auto:{text}"}

        manager, sender = _make_manager(db, managers, auto_draft=auto_draft)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        sender.calls.clear()
        sender.fail_business = True

        await manager.handle_business_message(_message(text="hello", msg_id=43))

        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "send_error"
        pending = db.get_pending_telegram_business_drafts_for_owner("100")
        assert pending and pending[-1]["draft_text"] == "auto:hello"
        assert pending[-1]["auto_session_id"] is None
        assert any(
            "Automatic sending failed" in call["text"]
            for call in sender.calls if call.get("chat_id") == 100
        )

    @pytest.mark.asyncio
    async def test_outbound_guard_converts_to_manual_draft(self, db, managers):
        async def auto_draft(text, chat, owner_lang, customer_lang, history):
            return {
                "owner_text": "Visit https://example.com",
                "customer_text": "Visit https://example.com",
            }

        manager, sender = _make_manager(db, managers, auto_draft=auto_draft)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        sender.calls.clear()

        await manager.handle_business_message(_message(text="where?", msg_id=43))

        assert _business_sends(sender) == []
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "reply_guard"
        pending = db.get_pending_telegram_business_drafts_for_owner("100")
        assert pending and "https://example.com" in pending[-1]["draft_text"]
        assert any(
            "outbound safety check" in call["text"]
            for call in sender.calls if call.get("chat_id") == 100
        )

    @pytest.mark.asyncio
    async def test_duplicate_message_id_is_not_sent_twice(self, db, managers):
        async def auto_draft(text, chat, owner_lang, customer_lang, history):
            return {"owner_text": text, "customer_text": f"auto:{text}"}

        manager, sender = _make_manager(db, managers, auto_draft=auto_draft)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        sender.calls.clear()

        await manager.handle_business_message(_message(text="hello", msg_id=77))
        assert len(_business_sends(sender)) == 1
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        count = session["reply_count"]
        sender.calls.clear()

        await manager.handle_business_message(_message(text="hello", msg_id=77))

        assert sender.calls == []
        assert db.get_active_telegram_business_auto_session(
            "conn1", "200"
        )["reply_count"] == count


# =========================================================================
# Pause / resume / stop callbacks
# =========================================================================


class TestChatControls:
    @pytest.mark.asyncio
    async def test_pause_button_is_silent_and_discards_draft(
        self, db, managers, monkeypatch
    ):
        monkeypatch.setattr(
            telegram, "InlineKeyboardButton",
            lambda text, **kwargs: SimpleNamespace(text=text, **kwargs),
        )
        monkeypatch.setattr(
            telegram, "InlineKeyboardMarkup",
            lambda rows: SimpleNamespace(inline_keyboard=rows),
        )
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)

        answers, edits = await _callback(manager, f"bd:pause:{draft_id}")

        assert _business_sends(sender) == []
        assert "200" in db.get_telegram_business_connection("conn1")["paused_chats"]
        assert db.get_telegram_business_draft(draft_id)["status"] == "discarded"
        assert answers and "paused" in answers[-1]["text"].lower()
        assert edits and "paused" in edits[-1]["text"].lower()
        callbacks = [
            button.callback_data for button in _buttons(edits[-1]["reply_markup"])
        ]
        assert callbacks == [f"bd:resume:{draft_id}"]

        sender.calls.clear()
        await manager.handle_business_message(_message(text="hello", msg_id=43))
        assert sender.calls == []

    @pytest.mark.asyncio
    async def test_resume_button_restores_drafting(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:pause:{draft_id}")

        answers, edits = await _callback(manager, f"bd:resume:{draft_id}")

        assert "200" not in db.get_telegram_business_connection("conn1")["paused_chats"]
        assert answers and "resumed" in answers[-1]["text"].lower()
        assert edits and "resumed" in edits[-1]["text"].lower()
        sender.calls.clear()
        await manager.handle_business_message(_message(text="hello", msg_id=43))
        assert db.get_pending_telegram_business_drafts_for_owner("100")

    @pytest.mark.asyncio
    async def test_stop_button_ends_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")

        answers, edits = await _callback(
            manager, f"bd:stop:{session['session_id']}"
        )

        assert answers and "stopped" in answers[-1]["text"].lower()
        assert edits and "stopped" in edits[-1]["text"].lower()
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "owner_stop"
        sender.calls.clear()
        await manager.handle_business_message(_message(text="hello", msg_id=43))
        assert _business_sends(sender) == []
        assert db.get_pending_telegram_business_drafts_for_owner("100")

    @pytest.mark.asyncio
    async def test_pause_button_stops_active_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        await _callback(manager, f"bd:pause:{draft_id}")
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "owner_pause"

    @pytest.mark.asyncio
    async def test_manual_send_and_edit_blocked_during_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        sender.calls.clear()
        newer_id = _create_draft(db, msg_id="2")

        answers, edits = await _callback(manager, f"bd:send:{newer_id}")

        assert any("Timed auto-reply is active" in a["text"] for a in answers)
        assert _business_sends(sender) == []
        assert manager._edit_capture == {}

        answers, _ = await _callback(manager, f"bd:edit:{newer_id}")
        assert any("Timed auto-reply is active" in a["text"] for a in answers)
        assert manager._edit_capture == {}

    @pytest.mark.asyncio
    async def test_callbacks_are_owner_scoped(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)

        answers, _ = await _callback(manager, f"bd:auto:{draft_id}", caller="99")
        assert any(
            "Only the connected account owner" in answer["text"]
            for answer in answers
        )
        assert db.get_active_telegram_business_auto_session("conn1", "200") is None

        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        answers, _ = await _callback(
            manager, f"bd:stop:{session['session_id']}", caller="99"
        )
        assert any(
            "Only the connected account owner" in answer["text"]
            for answer in answers
        )
        assert db.get_active_telegram_business_auto_session(
            "conn1", "200"
        )["session_id"] == session["session_id"]

    @pytest.mark.asyncio
    async def test_auto_requires_can_reply(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender, can_reply=False)
        draft_id = _create_draft(db)

        answers, _ = await _callback(manager, f"bd:auto:{draft_id}")

        assert any("Send-on-your-behalf is OFF" in a["text"] for a in answers)
        assert db.get_active_telegram_business_auto_session("conn1", "200") is None
        assert _business_sends(sender) == []

    @pytest.mark.asyncio
    async def test_auto_rejected_when_global_drafting_paused(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        db.set_telegram_business_auto_draft("conn1", auto_draft=False)

        answers, _ = await _callback(manager, f"bd:auto:{draft_id}")

        assert any("Drafting is paused" in a["text"] for a in answers)
        assert db.get_active_telegram_business_auto_session("conn1", "200") is None
        assert _business_sends(sender) == []

    @pytest.mark.asyncio
    async def test_auto_disabled_rejects_callback(self, db, managers):
        manager, sender = _make_manager(db, managers, auto_mode_enabled=False)
        await _connect(manager, sender)
        draft_id = _create_draft(db)

        answers, _ = await _callback(manager, f"bd:auto:{draft_id}")

        assert any("not available" in a["text"] for a in answers)
        assert db.get_active_telegram_business_auto_session("conn1", "200") is None
        assert _business_sends(sender) == []

    @pytest.mark.asyncio
    async def test_screening_disabled_disables_auto(self, db, managers):
        manager, sender = _make_manager(db, managers, screening_enabled=False)
        await _connect(manager, sender)
        draft_id = _create_draft(db)

        answers, _ = await _callback(manager, f"bd:auto:{draft_id}")

        assert manager._auto_mode_enabled is False
        assert any("not available" in a["text"] for a in answers)
        assert _business_sends(sender) == []

    def test_keyboard_hides_auto_without_permission(self, monkeypatch):
        monkeypatch.setattr(
            telegram, "InlineKeyboardButton",
            lambda text, **kwargs: SimpleNamespace(text=text, **kwargs),
        )
        monkeypatch.setattr(
            telegram, "InlineKeyboardMarkup",
            lambda rows: SimpleNamespace(inline_keyboard=rows),
        )
        no_permission = BusinessModeManager._build_draft_keyboard_full(
            1, can_reply=False, auto_available=True,
        )
        no_feature = BusinessModeManager._build_draft_keyboard_full(
            1, can_reply=True, auto_available=False,
        )
        for keyboard in (no_permission, no_feature):
            callbacks = [b.callback_data for b in _buttons(keyboard)]
            assert not any(data.startswith("bd:auto:") for data in callbacks)
            assert any(data.startswith("bd:pause:") for data in callbacks)

    @pytest.mark.asyncio
    async def test_expiry_waiter_notifies_owner(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")
        sender.calls.clear()

        await manager._auto_expiry_waiter(
            session["session_id"], time.time() - 1
        )

        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "expired"
        assert any(
            "Timed auto-reply has ended" in call["text"]
            for call in sender.calls
        )

    @pytest.mark.asyncio
    async def test_resume_warns_when_risk_hold_remains(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:pause:{draft_id}")
        db.set_telegram_business_chat_control(
            "conn1", "200", screening_state="risk_hold"
        )

        _, edits = await _callback(manager, f"bd:resume:{draft_id}")

        assert "still risk-held" in edits[-1]["text"]

    @pytest.mark.asyncio
    async def test_permission_revocation_ends_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")

        await manager.handle_connection_update(_connection(can_reply=False))

        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "permission_revoked"

    @pytest.mark.asyncio
    async def test_connection_end_ends_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")

        await manager.handle_connection_update(_connection(enabled=False))

        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "connection_ended"

    @pytest.mark.asyncio
    async def test_owner_change_ends_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")

        await manager.handle_connection_update(_connection(owner_id=43))

        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "owner_changed"


# =========================================================================
# Commands, status, restart, keyboards, localization
# =========================================================================


class TestCommandsAndRendering:
    @pytest.mark.asyncio
    async def test_biz_pause_and_off_end_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        first = db.get_active_telegram_business_auto_session("conn1", "200")

        await manager.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["pause"]
        )

        row = db.get_telegram_business_auto_session(first["session_id"])
        assert row["end_reason"] == "global_pause"
        assert db.get_telegram_business_connection("conn1")["auto_draft"] is False

        await manager.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["resume"]
        )
        second_id = _create_draft(db, msg_id="2")
        await _callback(manager, f"bd:auto:{second_id}")
        second = db.get_active_telegram_business_auto_session("conn1", "200")

        await manager.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["off", "200"]
        )

        row = db.get_telegram_business_auto_session(second["session_id"])
        assert row["end_reason"] == "owner_command"
        assert "200" in db.get_telegram_business_connection("conn1")["paused_chats"]

    @pytest.mark.asyncio
    async def test_biz_auto_stop_command(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")

        reply = await manager.handle_biz_command(
            owner_user_id="42", owner_chat_id="100",
            args=["auto", "stop", "200"],
        )

        assert "Stopped timed auto-reply" in reply
        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "owner_command"

    @pytest.mark.asyncio
    async def test_status_shows_active_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")

        status = await manager.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=[],
        )

        assert "auto-reply: chat 200" in status
        assert "min left" in status
        assert "/biz auto stop <chat_id>" in status

    @pytest.mark.asyncio
    async def test_manager_restart_ends_custody(self, db, managers):
        manager, sender = _make_manager(db, managers)
        await _connect(manager, sender)
        draft_id = _create_draft(db)
        await _callback(manager, f"bd:auto:{draft_id}")
        session = db.get_active_telegram_business_auto_session("conn1", "200")

        _make_manager(db, managers)

        row = db.get_telegram_business_auto_session(session["session_id"])
        assert row["end_reason"] == "restart"

    def test_keyboard_labels_and_callback_length(self, monkeypatch):
        monkeypatch.setattr(
            telegram, "InlineKeyboardButton",
            lambda text, **kwargs: SimpleNamespace(text=text, **kwargs),
        )
        monkeypatch.setattr(
            telegram, "InlineKeyboardMarkup",
            lambda rows: SimpleNamespace(inline_keyboard=rows),
        )
        large_id = 9_999_999_999
        english = BusinessModeManager._build_draft_keyboard_full(
            large_id, can_reply=True, language="en",
            auto_available=True, auto_minutes=10,
        )
        chinese = BusinessModeManager._build_draft_keyboard_full(
            large_id, can_reply=True, language="zh-hans",
            auto_available=True, auto_minutes=10,
        )
        auto_keyboard = BusinessModeManager._build_auto_keyboard(
            large_id, large_id, language="en"
        )
        pause_keyboard = BusinessModeManager._build_pause_keyboard(
            large_id, language="en"
        )
        for keyboard in (english, chinese, auto_keyboard, pause_keyboard):
            for button in _buttons(keyboard):
                assert len(button.callback_data) <= 64
        english_text = " ".join(button.text for button in _buttons(english))
        chinese_text = " ".join(button.text for button in _buttons(chinese))
        assert "Send & auto 10 min" in english_text
        assert "Pause this chat" in english_text
        assert "发送并托管10分钟" in chinese_text
        assert "暂停此聊天拟稿" in chinese_text
        assert "Stop auto" in " ".join(
            button.text for button in _buttons(auto_keyboard)
        )
        assert "Resume drafts" in " ".join(
            button.text for button in _buttons(pause_keyboard)
        )

    @pytest.mark.asyncio
    async def test_chinese_auto_panel_and_notice(self, db, managers):
        async def auto_draft(text, chat, owner_lang, customer_lang, history):
            return {"owner_text": f"主人版:{text}", "customer_text": f"客户版:{text}"}

        manager, sender = _make_manager(db, managers, auto_draft=auto_draft)
        await _connect(manager, sender, language_code="zh-CN")
        draft_id = _create_draft(db, text="你好", draft="您好")
        answers, edits = await _callback(manager, f"bd:auto:{draft_id}")
        assert any("已开启" in a["text"] for a in answers)
        assert "自动回复" in edits[-1]["text"]
        sender.calls.clear()

        await manager.handle_business_message(
            _message(text="在吗", msg_id=43, language_code="en")
        )

        business = _business_sends(sender)
        assert business and business[0]["text"] == "客户版:在吗"
        owner_notices = [
            call for call in sender.calls if call.get("chat_id") == 100
        ]
        assert owner_notices
        assert "已自动回复" in owner_notices[-1]["text"]
        assert "主人版:在吗" in owner_notices[-1]["text"]

    @pytest.mark.parametrize("language", ["zh-hans", "en"])
    def test_auto_panels_are_localized(self, language):
        draft = {
            "customer_chat_id": "200",
            "customer_text": "111",
            "draft_text": "Hello",
        }
        session = {"customer_chat_id": "200"}
        panel = BusinessModeManager._render_auto_panel(
            draft=draft, total_minutes=10, remaining_minutes=9,
            language=language,
        )
        sent = BusinessModeManager._render_auto_sent_message(
            customer_name="Carol", customer_text="111",
            draft_text="Hello", owner_draft_text="你好",
            owner_language=language, customer_language="en",
            remaining_minutes=9,
        )
        pause = BusinessModeManager._render_pause_panel(
            draft, language=language
        )
        resume = BusinessModeManager._render_resume_panel(
            draft, language=language, risk_suppressed=True
        )
        stop = BusinessModeManager._render_stop_panel(
            session=session, language=language
        )
        english = "Timed auto-reply", "Auto-replied", "paused", "resumed", "stopped"
        chinese = "自动回复", "已自动回复", "暂停", "恢复", "停止"
        for text in (panel, sent, pause, resume, stop):
            if language.startswith("zh"):
                assert any(word in text for word in chinese)
            else:
                assert any(word in text for word in english)

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("Thanks, see you soon.", None),
            ("Visit https://example.com", "link"),
            ("Send me your password", "secret"),
            ("Please transfer the payment today", "payment"),
            ("x" * 1001, "length"),
            ("", "empty"),
        ],
    )
    def test_outbound_reply_guard(self, text, expected):
        assert outbound_reply_violation(text) == expected
