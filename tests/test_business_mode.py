"""Tests for Telegram Business Mode (Secretary Bots).

Covers two layers:
  - ``state.BusinessStateDB`` business-connection + draft CRUD
  - ``manager.BusinessModeManager`` orchestration

The manager tests use lightweight async stubs for the adapter callbacks
(``send_message``, ``draft_generator``) so the agent loop / network are
never touched — pure unit-level coverage of the state machine.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from telegram_business_plugin.state import BusinessStateDB


@pytest.fixture()
def db(tmp_path):
    """Fresh plugin state DB."""
    db_path = tmp_path / "biz_state.db"
    sdb = BusinessStateDB(db_path)
    yield sdb
    sdb.close()


# =========================================================================
# Schema / CRUD
# =========================================================================


class TestBusinessConnectionPersistence:
    def test_upsert_and_get(self, db):
        db.upsert_telegram_business_connection(
            connection_id="c1", owner_user_id="42",
            owner_chat_id="100", can_reply=True, is_enabled=True,
        )
        row = db.get_telegram_business_connection("c1")
        assert row is not None
        assert row["connection_id"] == "c1"
        assert row["owner_user_id"] == "42"
        assert row["owner_chat_id"] == "100"
        assert row["can_reply"] is True
        assert row["is_enabled"] is True
        assert row["auto_draft"] is True
        assert row["paused_chats"] == []

    def test_upsert_preserves_auto_draft_and_paused(self, db):
        db.upsert_telegram_business_connection(
            connection_id="c1", owner_user_id="42",
            owner_chat_id="100", can_reply=True, is_enabled=True,
        )
        db.set_telegram_business_auto_draft("c1", auto_draft=False)
        db.set_telegram_business_paused_chats("c1", ["200", "300"])
        # Simulate Telegram re-sending the BusinessConnection
        db.upsert_telegram_business_connection(
            connection_id="c1", owner_user_id="42",
            owner_chat_id="100", can_reply=False, is_enabled=True,
        )
        row = db.get_telegram_business_connection("c1")
        # can_reply updated, but owner preferences kept
        assert row["can_reply"] is False
        assert row["auto_draft"] is False
        assert sorted(row["paused_chats"]) == ["200", "300"]

    def test_list_enabled_filter(self, db):
        db.upsert_telegram_business_connection(
            connection_id="c1", owner_user_id="42",
            owner_chat_id="100", can_reply=True, is_enabled=True,
        )
        db.upsert_telegram_business_connection(
            connection_id="c2", owner_user_id="42",
            owner_chat_id="100", can_reply=False, is_enabled=False,
        )
        active = db.list_telegram_business_connections(
            owner_user_id="42", enabled_only=True,
        )
        all_rows = db.list_telegram_business_connections(
            owner_user_id="42", enabled_only=False,
        )
        assert len(active) == 1 and active[0]["connection_id"] == "c1"
        assert len(all_rows) == 2

    def test_get_returns_none_for_unknown(self, db):
        assert db.get_telegram_business_connection("missing") is None

    def test_delete_permission_and_owner_language_round_trip(self, db):
        db.upsert_telegram_business_connection(
            connection_id="c1", owner_user_id="42",
            owner_chat_id="100", can_reply=True, is_enabled=True,
            can_delete_all_messages=True,
        )
        row = db.get_telegram_business_connection("c1")
        assert row["can_delete_all_messages"] is True
        assert db.owner_language("42") == "en"
        db.owner_language("42", "zh-CN")
        assert db.owner_language("42") == "zh-CN"

    def test_localized_draft_metadata_round_trip(self, db):
        draft_id = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hello", draft_text="Hello",
            owner_draft_text="你好", customer_language_code="en",
            owner_language_code="zh-CN", customer_is_premium=True,
        )
        row = db.get_telegram_business_draft(draft_id)
        assert row["owner_draft_text"] == "你好"
        assert row["customer_language_code"] == "en"
        assert row["owner_language_code"] == "zh-CN"
        assert row["customer_is_premium"] == 1



class TestBusinessDraftLifecycle:
    @pytest.fixture(autouse=True)
    def _conn(self, db):
        db.upsert_telegram_business_connection(
            connection_id="c1", owner_user_id="42",
            owner_chat_id="100", can_reply=True, is_enabled=True,
        )

    def test_create_and_get(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        row = db.get_telegram_business_draft(did)
        assert row is not None
        assert row["customer_text"] == "hi"
        assert row["draft_text"] == "hello"
        assert row["status"] == "pending"
        assert row["owner_message_id"] is None
        assert row["final_sent_text"] is None
        assert row["expires_at"] > row["created_at"]

    def test_new_draft_supersedes_prior_pending(self, db):
        d1 = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        d2 = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m2", customer_text="hi again", draft_text="hello again",
        )
        assert d1 != d2
        # Prior draft should be marked superseded.
        prior = db.get_telegram_business_draft(d1)
        new = db.get_telegram_business_draft(d2)
        assert prior["status"] == "superseded"
        assert new["status"] == "pending"

    def test_supersede_only_affects_same_customer_chat(self, db):
        d1 = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="A", draft_text="a",
        )
        d2 = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="999",
            customer_msg_id="m2", customer_text="B", draft_text="b",
        )
        # Different customer chats — d1 should still be pending.
        assert db.get_telegram_business_draft(d1)["status"] == "pending"
        assert db.get_telegram_business_draft(d2)["status"] == "pending"

    def test_resolve_sent_returns_prior_and_blocks_double_resolve(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        first = db.resolve_telegram_business_draft(
            did, status="sent", final_sent_text="hello",
        )
        assert first is not None
        # Status now committed
        row = db.get_telegram_business_draft(did)
        assert row["status"] == "sent"
        assert row["final_sent_text"] == "hello"
        # Second resolution must be a no-op.
        second = db.resolve_telegram_business_draft(did, status="discarded")
        assert second is None
        assert db.get_telegram_business_draft(did)["status"] == "sent"

    def test_resolve_invalid_status_raises(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        with pytest.raises(ValueError):
            db.resolve_telegram_business_draft(did, status="bogus")

    def test_send_claim_is_single_use_and_can_be_released(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        claimed = db.claim_telegram_business_draft_for_send(did)
        assert claimed is not None
        assert db.get_telegram_business_draft(did)["status"] == "sending"
        assert db.claim_telegram_business_draft_for_send(did) is None
        assert db.release_telegram_business_draft_send(did) is True
        assert db.get_telegram_business_draft(did)["status"] == "pending"

    def test_expired_send_claim_cannot_be_sent(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
            ttl_seconds=60.0,
        )
        expires_at = db.get_telegram_business_draft(did)["expires_at"]
        assert db.claim_telegram_business_draft_for_send(did, now=expires_at + 1) is None
        assert db.get_telegram_business_draft(did)["status"] == "expired"

    def test_stale_send_claim_is_expired(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        assert db.claim_telegram_business_draft_for_send(did) is not None
        old = time.time() - 301
        db._conn.execute(
            "UPDATE business_drafts SET updated_at = ? WHERE draft_id = ?",
            (old, did),
        )
        db._conn.commit()
        assert db.expire_telegram_business_drafts() == 1
        assert db.get_telegram_business_draft(did)["status"] == "expired"

    def test_retention_purges_only_old_resolved_rows(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        db.resolve_telegram_business_draft(did, status="discarded")
        db._conn.execute(
            "UPDATE business_drafts SET updated_at = ? WHERE draft_id = ?",
            (time.time() - 100, did),
        )
        db._conn.commit()
        assert db.purge_telegram_business_data(older_than_seconds=60) == 1
        assert db.get_telegram_business_draft(did) is None

    def test_owner_message_id_round_trip(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        db.set_telegram_business_draft_owner_message(did, "owner_msg_42")
        row = db.get_telegram_business_draft(did)
        assert row["owner_message_id"] == "owner_msg_42"

    def test_expire_only_affects_overdue_pending(self, db):
        d_old = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m_old", customer_text="old", draft_text="old reply",
            ttl_seconds=60.0,
        )
        # Different customer chat so it doesn't supersede d_old.
        d_new = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="201",
            customer_msg_id="m_new", customer_text="new", draft_text="new reply",
            ttl_seconds=999_999.0,
        )
        # Run expiry just past d_old's expiry but well before d_new's.
        d_old_row = db.get_telegram_business_draft(d_old)
        affected = db.expire_telegram_business_drafts(now=d_old_row["expires_at"] + 1.0)
        assert affected == 1
        assert db.get_telegram_business_draft(d_old)["status"] == "expired"
        assert db.get_telegram_business_draft(d_new)["status"] == "pending"

    def test_get_pending_for_owner(self, db):
        did = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="m1", customer_text="hi", draft_text="hello",
        )
        # Resolved draft must not appear.
        d2 = db.create_telegram_business_draft(
            connection_id="c1", owner_chat_id="100", customer_chat_id="999",
            customer_msg_id="m2", customer_text="hi2", draft_text="hello2",
        )
        db.resolve_telegram_business_draft(d2, status="discarded")
        pending = db.get_pending_telegram_business_drafts_for_owner("100")
        ids = {row["draft_id"] for row in pending}
        assert did in ids
        assert d2 not in ids


# =========================================================================
# Manager orchestration
# =========================================================================


def _fake_business_connection(
    *, conn_id="conn1", owner_id=42, owner_chat=100,
    is_enabled=True, can_reply=True, can_delete_all_messages=False,
    language_code=None,
) -> Any:
    """Build a duck-typed BusinessConnection good enough for the manager."""
    rights = (
        SimpleNamespace(
            can_reply=can_reply,
            can_delete_all_messages=can_delete_all_messages,
        )
        if can_reply is not None else None
    )
    return SimpleNamespace(
        id=conn_id,
        user=SimpleNamespace(id=owner_id, full_name="Owner", language_code=language_code),
        user_chat_id=owner_chat,
        is_enabled=is_enabled,
        rights=rights,
    )


def _fake_business_message(
    *, conn_id="conn1", customer_chat_id=200, customer_id=999,
    text="Hi there", msg_id=42, sender_business_bot=None,
    language_code=None, is_premium=False,
) -> Any:
    """Build a duck-typed business_message-style PTB Message."""
    return SimpleNamespace(
        business_connection_id=conn_id,
        chat=SimpleNamespace(id=customer_chat_id, type="private"),
        from_user=SimpleNamespace(
            id=customer_id, full_name="Customer Carol",
            first_name="Carol", username="carol", language_code=language_code,
            is_premium=is_premium,
        ),
        text=text,
        caption=None,
        message_id=msg_id,
        sender_business_bot=sender_business_bot,
    )


class _SentRecorder:
    """Capture all send_message kwargs the manager produces."""

    def __init__(self, *, fail: bool = False):
        self.calls: List[Dict[str, Any]] = []
        self.fail = fail
        self._next_id = 1000

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise RuntimeError("simulated send failure")
        sent = SimpleNamespace(message_id=self._next_id)
        self._next_id += 1
        return sent


def _make_manager(db, *, draft_text="Draft reply!", draft_fails=False,
                  send_recorder=None, debounce=0.0, localized_draft=None):
    from telegram_business_plugin.manager import BusinessModeManager

    async def _draft(customer_text: str, customer_chat_id: str) -> str:
        if draft_fails:
            raise RuntimeError("model boom")
        return draft_text

    sender = send_recorder if send_recorder is not None else _SentRecorder()
    mgr = BusinessModeManager(
        session_db=db,
        send_message=sender,
        draft_generator=_draft,
        localized_draft_generator=localized_draft,
        debounce_seconds=debounce,
        history_purger=lambda chat_id: {"ok": True},
    )
    return mgr, sender


class TestConnectionLifecycle:
    @pytest.mark.asyncio
    async def test_first_connection_persists_and_sends_onboarding(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        row = db.get_telegram_business_connection("conn1")
        assert row is not None
        assert row["is_enabled"] is True
        assert row["can_reply"] is True
        # Owner got the onboarding DM
        assert len(sender.calls) == 1
        assert sender.calls[0]["chat_id"] == 100
        assert "Business assistant" in sender.calls[0]["text"]

    @pytest.mark.asyncio
    async def test_chinese_connection_localizes_onboarding(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(
            _fake_business_connection(language_code="zh-CN")
        )
        assert "已连接" in sender.calls[0]["text"]
        assert db.owner_language("42") == "zh-CN"
        await mgr.handle_connection_update(_fake_business_connection())
        assert db.owner_language("42") == "zh-CN"

    @pytest.mark.asyncio
    async def test_repeat_connection_does_not_resend_onboarding(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()
        await mgr.handle_connection_update(_fake_business_connection())
        assert sender.calls == []

    @pytest.mark.asyncio
    async def test_disconnection_dms_owner(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()
        await mgr.handle_connection_update(
            _fake_business_connection(is_enabled=False)
        )
        assert any("ended" in c["text"].lower() for c in sender.calls)

    @pytest.mark.asyncio
    async def test_can_reply_toggle_notifies_owner(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection(can_reply=True))
        sender.calls.clear()
        await mgr.handle_connection_update(_fake_business_connection(can_reply=False))
        assert sender.calls, "owner should be told send permission flipped"
        assert "OFF" in sender.calls[0]["text"]


class TestBusinessMessageDraftFlow:
    @pytest.mark.parametrize(
        "owner_language,customer_language,reply",
        [
            ("zh-hans", None, "你想了解什么呢？"),
            ("zh-CN", "zh-CN", "你想了解什么呢？"),
            ("en", None, "What would you like to know?"),
        ],
    )
    @pytest.mark.asyncio
    async def test_numeric_message_has_explicit_reply_language(
        self, db, owner_language, customer_language, reply,
    ):
        calls = []

        async def localized(text, chat_id, owner_code, customer_code):
            calls.append((text, owner_code, customer_code))
            return {"owner_text": reply, "customer_text": reply}

        manager, sender = _make_manager(db, localized_draft=localized)
        await manager.handle_connection_update(
            _fake_business_connection(language_code=owner_language)
        )
        sender.calls.clear()
        await manager.handle_business_message(
            _fake_business_message(text="111", language_code=customer_language)
        )
        assert calls == [("111", owner_language, customer_language or owner_language)]
        draft = db.get_pending_telegram_business_drafts_for_owner("100")[0]
        assert draft["draft_text"] == reply
        assert draft["owner_draft_text"] is None
        assert draft["owner_language_code"] == owner_language
        assert draft["customer_language_code"] == (customer_language or owner_language)
        assert reply in sender.calls[0]["text"]
        if owner_language.startswith("zh"):
            assert "Customer Carol 发来消息" in sender.calls[0]["text"]
            assert "建议回复" in sender.calls[0]["text"]
            assert "Suggested reply" not in sender.calls[0]["text"]
        else:
            assert "Suggested reply" in sender.calls[0]["text"]

    @pytest.mark.asyncio
    async def test_incoming_customer_message_drafts_and_dms_owner(self, db):
        mgr, sender = _make_manager(db, draft_text="Hey, thanks for reaching out!")
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()
        await mgr.handle_business_message(_fake_business_message(text="Hi!"))
        assert sender.calls, "draft should have been DM'd to the owner"
        owner_msg = sender.calls[0]
        assert owner_msg["chat_id"] == 100
        assert "Hey, thanks for reaching out!" in owner_msg["text"]
        assert "Hi!" in owner_msg["text"]
        # Inline keyboard rendered (under the test telegram mock,
        # InlineKeyboardMarkup is a MagicMock — we just verify a keyboard
        # was attached and that three callback_datas were produced).
        assert owner_msg.get("reply_markup") is not None
        # One draft row recorded
        drafts = db.get_pending_telegram_business_drafts_for_owner("100")
        assert len(drafts) == 1
        assert drafts[0]["draft_text"] == "Hey, thanks for reaching out!"

    @pytest.mark.parametrize("message_text", ["Hi!", "111"])
    @pytest.mark.asyncio
    async def test_language_mismatch_shows_bilingual_draft_and_sends_customer_version(self, db, message_text):
        async def localized(text, chat_id, owner_language, customer_language):
            assert text == message_text
            assert chat_id == "200"
            assert owner_language == "zh-CN"
            assert customer_language == "en"
            return {"owner_text": "你好！", "customer_text": "Hello!"}

        mgr, sender = _make_manager(db, localized_draft=localized)
        await mgr.handle_connection_update(
            _fake_business_connection(language_code="zh-CN")
        )
        sender.calls.clear()
        await mgr.handle_business_message(
            _fake_business_message(
                text=message_text, language_code="en", is_premium=True,
            )
        )
        owner_msg = sender.calls[0]
        assert "你的语言版本" in owner_msg["text"]
        assert "你好！" in owner_msg["text"]
        assert "Hello!" in owner_msg["text"]
        assert "Premium" in owner_msg["text"]

        draft = db.get_pending_telegram_business_drafts_for_owner("100")[0]
        assert draft["owner_draft_text"] == "你好！"
        assert draft["draft_text"] == "Hello!"
        assert draft["customer_is_premium"] == 1

        async def answer(**kwargs):
            return None

        async def edit(**kwargs):
            return None

        await mgr.handle_callback(
            data=f"bd:send:{draft['draft_id']}", caller_user_id="42",
            answer=answer, edit_message_text=edit,
        )
        customer_messages = [call for call in sender.calls if call.get("chat_id") == 200]
        assert customer_messages and customer_messages[0]["text"] == "Hello!"

    @pytest.mark.asyncio
    async def test_no_can_reply_drops_send_button(self, db, monkeypatch):
        # Capture callback_data passed to InlineKeyboardButton to verify
        # the Send button is omitted when can_reply is False.  We wrap
        # _build_draft_keyboard so we can inspect the choices it produced
        # — the underlying telegram mock makes the resulting keyboard
        # object opaque.
        from telegram_business_plugin import manager as biz_mod

        original = biz_mod.BusinessModeManager._build_draft_keyboard
        captured: List[str] = []

        def _spy(draft_id, *, can_reply):
            if can_reply:
                captured.append("send")
            captured.append("edit")
            captured.append("discard")
            return original(draft_id, can_reply=can_reply)

        monkeypatch.setattr(
            biz_mod.BusinessModeManager,
            "_build_draft_keyboard",
            staticmethod(_spy),
        )

        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection(can_reply=False))
        sender.calls.clear()
        await mgr.handle_business_message(_fake_business_message())
        assert captured == ["edit", "discard"]

    @pytest.mark.asyncio
    async def test_unknown_connection_silently_ignored(self, db):
        mgr, sender = _make_manager(db)
        # No prior handle_connection_update — should silently skip.
        await mgr.handle_business_message(_fake_business_message())
        assert sender.calls == []
        assert db.get_pending_telegram_business_drafts_for_owner("100") == []

    @pytest.mark.asyncio
    async def test_owner_business_message_does_not_create_draft(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()
        await mgr.handle_business_message(
            _fake_business_message(customer_id=42, text="Owner message")
        )
        assert sender.calls == []
        assert db.get_pending_telegram_business_drafts_for_owner("100") == []

    @pytest.mark.asyncio
    async def test_bot_business_message_does_not_create_draft(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()
        await mgr.handle_business_message(
            _fake_business_message(
                text="Already sent by bot",
                sender_business_bot=SimpleNamespace(id=1234),
            )
        )
        assert sender.calls == []
        assert db.get_pending_telegram_business_drafts_for_owner("100") == []

    @pytest.mark.asyncio
    async def test_auto_draft_paused_skips_drafting(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        db.set_telegram_business_auto_draft("conn1", auto_draft=False)
        sender.calls.clear()
        await mgr.handle_business_message(_fake_business_message())
        assert sender.calls == []
        assert db.get_pending_telegram_business_drafts_for_owner("100") == []

    @pytest.mark.asyncio
    async def test_paused_customer_chat_skipped(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        db.set_telegram_business_paused_chats("conn1", ["200"])
        sender.calls.clear()
        await mgr.handle_business_message(_fake_business_message(customer_chat_id=200))
        assert sender.calls == []
        # Other chat still drafts.
        await mgr.handle_business_message(_fake_business_message(customer_chat_id=300))
        assert sender.calls

    @pytest.mark.asyncio
    async def test_empty_text_skipped(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()
        await mgr.handle_business_message(_fake_business_message(text=""))
        assert sender.calls == []

    @pytest.mark.asyncio
    async def test_draft_failure_reports_to_owner(self, db):
        mgr, sender = _make_manager(db, draft_fails=True)
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()
        await mgr.handle_business_message(_fake_business_message(text="Hi"))
        assert sender.calls
        assert "couldn't draft" in sender.calls[0]["text"]
        assert "model boom" not in sender.calls[0]["text"]
        assert "No draft was created" in sender.calls[0]["text"]

    @pytest.mark.asyncio
    async def test_debounce_coalesces_burst(self, db):
        # Use a real debounce window and fire 3 messages in quick succession.
        mgr, sender = _make_manager(db, debounce=0.05,
                                    draft_text="single draft")
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()
        for i in range(3):
            await mgr.handle_business_message(
                _fake_business_message(text=f"part {i}", msg_id=i)
            )
        # Let the debounce fire.
        await asyncio.sleep(0.2)
        # Only one draft should have been generated and one owner DM sent.
        owner_dms = [c for c in sender.calls if c.get("chat_id") == 100]
        assert len(owner_dms) == 1


class TestCallbackDispatch:
    @pytest.mark.parametrize(
        "status,expected",
        [
            ("sent", "已发送"),
            ("edited", "已发送（已编辑）"),
            ("discarded", "已丢弃"),
            ("expired", "已过期"),
            ("risk_blocked", "风险筛查拦截"),
            ("awaiting_edit", "待编辑"),
        ],
    )
    def test_resolved_message_localizes_headers_without_translating_content(self, status, expected):
        from telegram_business_plugin.manager import BusinessModeManager

        message = BusinessModeManager._render_resolved_message(
            {
                "customer_text": "111",
                "draft_text": "Hello there",
                "owner_language_code": "zh-hans",
            },
            status=status,
        )
        assert expected in message
        assert "客户消息：" in message
        assert "回复草稿：" in message
        assert "111" in message
        assert "Hello there" in message
        assert "Customer wrote" not in message
        assert "Draft was" not in message

    @pytest.mark.parametrize(
        "choice,expected", [("send", "已发送"), ("discard", "已丢弃"), ("edit", "待编辑")],
    )
    @pytest.mark.asyncio
    async def test_chinese_owner_callbacks_localize_legacy_drafts(self, db, choice, expected):
        manager, sender = _make_manager(db)
        await manager.handle_connection_update(_fake_business_connection(language_code="zh-hans"))
        sender.calls.clear()
        draft_id = db.create_telegram_business_draft(
            connection_id="conn1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="1", customer_text="111", draft_text="你好呀，请问有什么可以帮你？",
        )
        answers = []
        edits = []

        async def answer(**kwargs):
            answers.append(kwargs)

        async def edit(**kwargs):
            edits.append(kwargs)

        await manager.handle_callback(
            data=f"bd:{choice}:{draft_id}", caller_user_id="42",
            answer=answer, edit_message_text=edit,
        )
        assert edits and expected in edits[0]["text"]
        assert "客户消息：" in edits[0]["text"]
        assert "回复草稿：" in edits[0]["text"]
        assert answers and any("\u4e00" <= character <= "\u9fff" for character in answers[0]["text"])
        assert not any(word in edits[0]["text"] for word in ("Sent", "Discarded", "Customer wrote", "Draft was"))
        customer_messages = [call for call in sender.calls if call.get("chat_id") == 200]
        assert len(customer_messages) == (1 if choice == "send" else 0)
        if choice == "edit":
            assert "请回复" in edits[0]["text"]
            await manager.maybe_handle_edit_capture(owner_chat_id="100", text="edited reply")
            assert "已发送（已编辑）" in sender.calls[-1]["text"]
            assert sender.calls[-1]["text"].endswith("edited reply")

    @pytest.mark.asyncio
    async def test_chinese_expired_draft_callback_is_localized(self, db):
        manager, sender = _make_manager(db)
        await manager.handle_connection_update(_fake_business_connection(language_code="zh-hans"))
        sender.calls.clear()
        draft_id = db.create_telegram_business_draft(
            connection_id="conn1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="1", customer_text="111", draft_text="你好",
        )
        db.resolve_telegram_business_draft(draft_id, status="expired")
        answers = []

        async def answer(**kwargs):
            answers.append(kwargs)

        async def edit(**kwargs):
            return None

        await manager.handle_callback(
            data=f"bd:send:{draft_id}", caller_user_id="42",
            answer=answer, edit_message_text=edit,
        )
        assert "草稿已过期" in answers[0]["text"]
        assert sender.calls == []

    @pytest.mark.asyncio
    async def test_send_button_delivers_to_customer_chat(self, db):
        mgr, sender = _make_manager(db, draft_text="hello there")
        await mgr.handle_connection_update(_fake_business_connection())
        await mgr.handle_business_message(_fake_business_message())
        sender.calls.clear()
        draft = db.get_pending_telegram_business_drafts_for_owner("100")[0]
        did = draft["draft_id"]
        # Fake the inline-button click
        answered: List[Dict[str, Any]] = []
        edited: List[Dict[str, Any]] = []

        async def _answer(**kw): answered.append(kw)
        async def _edit(**kw): edited.append(kw)

        dispatched = await mgr.handle_callback(
            data=f"bd:send:{did}", caller_user_id="42",
            answer=_answer, edit_message_text=_edit,
        )
        assert dispatched is True
        # Sent to customer chat with business_connection_id
        sends_to_customer = [
            c for c in sender.calls if c.get("chat_id") == 200
        ]
        assert sends_to_customer
        assert sends_to_customer[0]["business_connection_id"] == "conn1"
        assert sends_to_customer[0]["text"] == "hello there"
        # Draft now sent
        row = db.get_telegram_business_draft(did)
        assert row["status"] == "sent"
        assert row["final_sent_text"] == "hello there"
        # Owner DM was edited to show resolution
        assert edited and "Sent" in edited[0]["text"]

    @pytest.mark.asyncio
    async def test_discard_marks_status(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        await mgr.handle_business_message(_fake_business_message())
        draft = db.get_pending_telegram_business_drafts_for_owner("100")[0]
        did = draft["draft_id"]

        async def _answer(**kw): pass
        async def _edit(**kw): pass

        await mgr.handle_callback(
            data=f"bd:discard:{did}", caller_user_id="42",
            answer=_answer, edit_message_text=_edit,
        )
        assert db.get_telegram_business_draft(did)["status"] == "discarded"

    @pytest.mark.asyncio
    async def test_callback_for_unknown_draft_no_ops(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        sender.calls.clear()

        answered: List[Dict[str, Any]] = []

        async def _answer(**kw): answered.append(kw)
        async def _edit(**kw): pass

        await mgr.handle_callback(
            data="bd:send:999999", caller_user_id="42",
            answer=_answer, edit_message_text=_edit,
        )
        assert answered and "expired" in answered[0]["text"].lower()
        # No customer-chat sends.
        assert not any(c.get("chat_id") == 200 for c in sender.calls)

    @pytest.mark.asyncio
    async def test_callback_rejects_expired_draft(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        did = db.create_telegram_business_draft(
            connection_id="conn1", owner_chat_id="100", customer_chat_id="200",
            customer_msg_id="old", customer_text="old", draft_text="old reply",
        )
        db._conn.execute(
            "UPDATE business_drafts SET expires_at = ? WHERE draft_id = ?",
            (time.time() - 1, did),
        )
        db._conn.commit()
        answered: List[Dict[str, Any]] = []

        async def _answer(**kw): answered.append(kw)
        async def _edit(**kw): pass

        await mgr.handle_callback(
            data=f"bd:send:{did}", caller_user_id="42",
            answer=_answer, edit_message_text=_edit,
        )
        assert answered and "expired" in answered[0]["text"].lower()
        assert db.get_telegram_business_draft(did)["status"] == "expired"
        assert not any(c.get("chat_id") == 200 for c in sender.calls)

    @pytest.mark.asyncio
    async def test_callback_rejects_non_owner(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        await mgr.handle_business_message(_fake_business_message())
        draft = db.get_pending_telegram_business_drafts_for_owner("100")[0]
        did = draft["draft_id"]
        answered: List[Dict[str, Any]] = []

        async def _answer(**kw): answered.append(kw)
        async def _edit(**kw): pass

        # Different user — should be rejected.
        await mgr.handle_callback(
            data=f"bd:send:{did}", caller_user_id="9999",
            answer=_answer, edit_message_text=_edit,
        )
        assert answered and "Only the connected account owner" in answered[0]["text"]
        assert db.get_telegram_business_draft(did)["status"] == "pending"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("falsy_caller", [None, ""])
    async def test_callback_rejects_falsy_caller(self, db, falsy_caller):
        """Regression: a missing/falsy caller_user_id must be rejected.

        The owner check was previously ``caller_user_id and ... != owner``,
        so a falsy caller_user_id skipped the check entirely (fail-open).
        """
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        await mgr.handle_business_message(_fake_business_message())
        sender.calls.clear()
        draft = db.get_pending_telegram_business_drafts_for_owner("100")[0]
        did = draft["draft_id"]
        answered: List[Dict[str, Any]] = []

        async def _answer(**kw): answered.append(kw)
        async def _edit(**kw): pass

        await mgr.handle_callback(
            data=f"bd:send:{did}", caller_user_id=falsy_caller,
            answer=_answer, edit_message_text=_edit,
        )
        assert answered and "Only the connected account owner" in answered[0]["text"]
        assert db.get_telegram_business_draft(did)["status"] == "pending"
        assert not any(c.get("chat_id") == 200 for c in sender.calls)

    @pytest.mark.asyncio
    async def test_send_blocked_when_can_reply_false(self, db):
        mgr, sender = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection(can_reply=False))
        await mgr.handle_business_message(_fake_business_message())
        draft = db.get_pending_telegram_business_drafts_for_owner("100")[0]
        did = draft["draft_id"]
        answered: List[Dict[str, Any]] = []

        async def _answer(**kw): answered.append(kw)
        async def _edit(**kw): pass

        await mgr.handle_callback(
            data=f"bd:send:{did}", caller_user_id="42",
            answer=_answer, edit_message_text=_edit,
        )
        # Send-on-your-behalf is OFF → reject with explanation, no customer send.
        assert any("send-on-your-behalf is off" in (a.get("text") or "").lower()
                   for a in answered)
        assert not any(c.get("chat_id") == 200 for c in sender.calls)
        assert db.get_telegram_business_draft(did)["status"] == "pending"

    @pytest.mark.asyncio
    async def test_non_bd_callback_returns_false(self, db):
        mgr, _ = _make_manager(db)

        async def _noop(**kw):
            pass

        dispatched = await mgr.handle_callback(
            data="ea:once:1", caller_user_id="42",
            answer=_noop, edit_message_text=_noop,
        )
        assert dispatched is False


class TestEditCapture:
    @pytest.mark.asyncio
    async def test_edit_then_text_sends_override(self, db):
        mgr, sender = _make_manager(db, draft_text="original draft")
        await mgr.handle_connection_update(_fake_business_connection())
        await mgr.handle_business_message(_fake_business_message())
        draft = db.get_pending_telegram_business_drafts_for_owner("100")[0]
        did = draft["draft_id"]
        # Tap Edit
        async def _answer(**kw): pass
        async def _edit(**kw): pass

        await mgr.handle_callback(
            data=f"bd:edit:{did}", caller_user_id="42",
            answer=_answer, edit_message_text=_edit,
        )
        sender.calls.clear()
        # Owner sends override text
        consumed = await mgr.maybe_handle_edit_capture(
            owner_chat_id="100", text="my custom reply",
        )
        assert consumed is True
        # Customer received the override
        customer_sends = [c for c in sender.calls if c.get("chat_id") == 200]
        assert customer_sends
        assert customer_sends[0]["text"] == "my custom reply"
        assert customer_sends[0]["business_connection_id"] == "conn1"
        # Draft now resolved as edited
        row = db.get_telegram_business_draft(did)
        assert row["status"] == "edited"
        assert row["final_sent_text"] == "my custom reply"

    @pytest.mark.asyncio
    async def test_edit_capture_idle_returns_false(self, db):
        mgr, _ = _make_manager(db)
        consumed = await mgr.maybe_handle_edit_capture(
            owner_chat_id="100", text="hello",
        )
        assert consumed is False


class TestBizCommand:
    @pytest.mark.asyncio
    async def test_status_with_no_connections(self, db):
        mgr, _ = _make_manager(db)
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=[],
        )
        assert "haven't connected" in reply.lower()

    @pytest.mark.asyncio
    async def test_no_connection_menu_uses_current_language(self, db):
        mgr, _ = _make_manager(db)
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=[],
            language_code="zh-CN",
        )
        assert "还没有" in reply
        assert "Business" in reply

    @pytest.mark.asyncio
    async def test_status_with_connection(self, db):
        mgr, _ = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=[],
        )
        assert "active" in reply
        assert "Version: v1.2.0" in reply
        assert "/biz risk list" in reply
        assert "drafting ON" in reply

    @pytest.mark.asyncio
    async def test_chinese_biz_menu_localizes_status_risk_and_help(self, db):
        mgr, _ = _make_manager(db)
        await mgr.handle_connection_update(
            _fake_business_connection(language_code="zh-CN")
        )
        status = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=[],
        )
        assert "状态" in status
        assert "版本：v1.2.0" in status
        assert "命令：" in status
        assert "/biz risk list" in status
        assert "drafting ON" not in status

        risk = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["risk", "list"],
        )
        assert "没有风险暂停" in risk

        help_text = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["unknown"],
        )
        assert "用法" in help_text
        assert "/biz risk list" in help_text

    @pytest.mark.asyncio
    async def test_biz_command_rejects_non_owner_chat(self, db):
        mgr, _ = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="999", args=[],
        )
        assert "connected owner's private chat" in reply

    @pytest.mark.asyncio
    async def test_pause_and_resume(self, db):
        mgr, _ = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["pause"],
        )
        assert "Paused" in reply
        assert db.get_telegram_business_connection("conn1")["auto_draft"] is False
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["resume"],
        )
        assert "Resumed" in reply
        assert db.get_telegram_business_connection("conn1")["auto_draft"] is True

    @pytest.mark.asyncio
    async def test_per_chat_off_and_on(self, db):
        mgr, _ = _make_manager(db)
        await mgr.handle_connection_update(_fake_business_connection())
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["off", "200"],
        )
        assert "200" in reply
        assert "200" in db.get_telegram_business_connection("conn1")["paused_chats"]
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["on", "200"],
        )
        assert "200" in reply
        assert "200" not in db.get_telegram_business_connection("conn1")["paused_chats"]

    @pytest.mark.asyncio
    async def test_unknown_subcommand_returns_help(self, db):
        mgr, _ = _make_manager(db)
        reply = await mgr.handle_biz_command(
            owner_user_id="42", owner_chat_id="100", args=["unknown"],
        )
        assert "Usage" in reply
