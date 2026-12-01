"""Chinese and English owner UI across lifecycle, approval, and risk paths."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import telegram
import yaml

from telegram_business_plugin.manager import BusinessModeManager, PLUGIN_VERSION
from telegram_business_plugin.screening import ScreeningResult, scan_keywords
from telegram_business_plugin.state import BusinessStateDB


@pytest.fixture()
def cases(tmp_path):
    databases = []

    def create(language):
        database = BusinessStateDB(tmp_path / str(len(databases)) / "state.db")
        databases.append(database)
        database.owner_language("42", language)
        calls = []

        async def send(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(message_id=len(calls))

        async def draft(text, chat_id):
            return "reply"

        manager = BusinessModeManager(
            session_db=database, send_message=send, draft_generator=draft,
            debounce_seconds=0,
            history_purger=lambda chat_id: {"ok": True},
        )
        return SimpleNamespace(db=database, manager=manager, calls=calls, language=language)

    yield create
    for database in databases:
        database.close()


def _connection(language, *, enabled=True, can_reply=True):
    return SimpleNamespace(
        id="conn", user=SimpleNamespace(id=42, full_name="Test", language_code=language),
        user_chat_id=100, is_enabled=enabled,
        rights=SimpleNamespace(can_reply=can_reply, can_delete_all_messages=False),
    )


async def _connect(case):
    await case.manager.handle_connection_update(_connection(case.language))
    case.calls.clear()


def _draft(case):
    return case.db.create_telegram_business_draft(
        connection_id="conn", owner_chat_id="100", customer_chat_id="200",
        customer_msg_id="1", customer_text="111", draft_text="reply",
    )


def _event(case):
    return case.db.create_telegram_business_risk_event(
        connection_id="conn", customer_chat_id="200", customer_msg_id="1",
        category="phishing", severity="high", risk_score=0.9, confidence=0.9,
        rule_hits=[], result_json={}, message_excerpt="111", content_hash="test",
        decision="risk_hold",
    )


def _assert_language(text, language, english, chinese):
    if language.startswith("zh"):
        assert chinese in text
        assert english not in text
    else:
        assert english in text
        assert chinese not in text


@pytest.mark.parametrize("language", ["zh-hans", "en"])
def test_manifest_and_status_version_are_identical(language):
    manifest = yaml.safe_load((Path(__file__).parents[1] / "plugin.yaml").read_text())
    assert PLUGIN_VERSION == str(manifest["version"])
    status = BusinessModeManager._render_status(
        connections=[], owner_chat_id="100", language=language,
    )
    assert f"v{manifest['version']}" in status


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("transition", ["onboard", "permission_off", "permission_on", "ended"])
@pytest.mark.asyncio
async def test_connection_notices_follow_owner_language(cases, language, transition):
    case = cases(language)
    if transition != "onboard":
        await case.manager.handle_connection_update(
            _connection(language, can_reply=transition != "permission_on")
        )
        case.calls.clear()
    await case.manager.handle_connection_update(
        _connection(None, enabled=transition != "ended", can_reply=transition != "permission_off")
    )
    english, chinese = {
        "onboard": ("connected me", "已连接"),
        "permission_off": ("permission is OFF", "代发权限已关闭"),
        "permission_on": ("permission enabled", "代发权限已开启"),
        "ended": ("connection ended", "连接已结束"),
    }[transition]
    _assert_language(case.calls[-1]["text"], language, english, chinese)


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("failure", ["invalid", "missing", "expired", "resolved", "permission", "blocked", "send_error", "claimed", "unknown"])
@pytest.mark.asyncio
async def test_draft_callback_error_paths_are_localized(cases, monkeypatch, language, failure):
    case = cases(language)
    await _connect(case)
    draft_id = _draft(case)
    data = f"bd:send:{draft_id}"
    if failure == "invalid":
        data = "bd:send:invalid"
    elif failure == "missing":
        data = "bd:send:99999"
    elif failure in {"expired", "resolved"}:
        case.db.resolve_telegram_business_draft(draft_id, status="expired" if failure == "expired" else "discarded")
    elif failure == "permission":
        case.db.upsert_telegram_business_connection(
            connection_id="conn", owner_user_id="42", owner_chat_id="100",
            can_reply=False, is_enabled=True,
        )
    elif failure == "blocked":
        case.db.set_telegram_business_chat_control("conn", "200", screening_state="risk_hold")
    elif failure == "send_error":
        async def failed_send(**kwargs):
            raise RuntimeError("transport unavailable")
        case.manager._send = failed_send
    elif failure == "claimed":
        monkeypatch.setattr(case.db, "claim_telegram_business_draft_for_send", lambda draft_id: None)
    elif failure == "unknown":
        data = f"bd:unknown:{draft_id}"
    answers = []

    async def answer(**kwargs):
        answers.append(kwargs)

    async def edit(**kwargs):
        return None

    await case.manager.handle_callback(
        data=data, caller_user_id="42", answer=answer, edit_message_text=edit,
    )
    english, chinese = {
        "invalid": ("Invalid draft action", "无效的草稿操作"),
        "missing": ("draft has expired", "草稿已过期"),
        "expired": ("draft has expired", "草稿已过期"),
        "resolved": ("already been resolved", "草稿已经处理"),
        "permission": ("Send-on-your-behalf is OFF", "代发权限未开启"),
        "blocked": ("blocked or paused", "已封禁或暂停"),
        "send_error": ("Send failed", "发送失败"),
        "claimed": ("already being sent", "草稿正在发送"),
        "unknown": ("Unknown action", "未知操作"),
    }[failure]
    _assert_language(answers[-1]["text"], language, english, chinese)
    assert case.calls == []


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("outcome", ["sent", "empty", "expired", "past_due", "resolved", "blocked", "permission", "send_error"])
@pytest.mark.asyncio
async def test_edit_capture_notices_are_localized(cases, language, outcome):
    case = cases(language)
    await _connect(case)
    draft_id = _draft(case)
    case.db.mark_telegram_business_draft_awaiting_edit(draft_id)
    case.manager._edit_capture["100"] = draft_id
    if outcome in {"expired", "resolved"}:
        case.db.resolve_telegram_business_draft(draft_id, status="expired" if outcome == "expired" else "discarded")
    elif outcome == "past_due":
        case.db._conn.execute("UPDATE business_drafts SET expires_at = ? WHERE draft_id = ?", (time.time() - 1, draft_id))
        case.db._conn.commit()
    elif outcome == "blocked":
        case.db.set_telegram_business_chat_control("conn", "200", screening_state="risk_hold")
    elif outcome == "permission":
        case.db.upsert_telegram_business_connection(
            connection_id="conn", owner_user_id="42", owner_chat_id="100",
            can_reply=False, is_enabled=True,
        )
    elif outcome == "send_error":
        original_send = case.manager._send

        async def failed_send(**kwargs):
            if kwargs.get("business_connection_id"):
                raise RuntimeError("transport unavailable")
            return await original_send(**kwargs)

        case.manager._send = failed_send
    await case.manager.maybe_handle_edit_capture(
        owner_chat_id="100", text="" if outcome == "empty" else "unchanged reply",
    )
    english, chinese = {
        "sent": ("Sent (edited)", "已发送（已编辑）"),
        "empty": ("empty text", "编辑内容为空"),
        "expired": ("expired or was already resolved", "草稿已过期或已经处理"),
        "past_due": ("draft has expired", "草稿已过期"),
        "resolved": ("expired or was already resolved", "草稿已过期或已经处理"),
        "blocked": ("blocked or paused", "已封禁或暂停"),
        "permission": ("Send-on-your-behalf is OFF", "代发权限未开启"),
        "send_error": ("Send failed", "发送失败"),
    }[outcome]
    owner_notice = [call for call in case.calls if call.get("chat_id") == 100][-1]
    _assert_language(owner_notice["text"], language, english, chinese)
    if outcome == "sent":
        assert owner_notice["text"].endswith("unchanged reply")
    else:
        assert not any(call.get("business_connection_id") for call in case.calls)
    if outcome == "empty":
        assert case.manager._edit_capture["100"] == draft_id


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("action", ["resume", "temp", "block", "allow"])
@pytest.mark.asyncio
async def test_risk_action_confirmations_are_localized(cases, language, action):
    case = cases(language)
    await _connect(case)
    event_id = _event(case)
    answers, edits = [], []

    async def answer(**kwargs):
        answers.append(kwargs)

    async def edit(**kwargs):
        edits.append(kwargs)

    await case.manager.handle_callback(
        data=f"br:{action}:{event_id}", caller_user_id="42",
        answer=answer, edit_message_text=edit,
    )
    english, chinese = {
        "resume": ("Drafting resumed", "已恢复拟稿"),
        "temp": ("Temporary local block", "临时本地封禁"),
        "block": ("Permanent local block", "永久本地封禁"),
        "allow": ("Chat marked safe", "标记为安全"),
    }[action]
    _assert_language(answers[-1]["text"], language, english, chinese)
    _assert_language(edits[-1]["text"], language, "Chat:", "聊天：")


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("failure", ["invalid", "missing", "resolved", "unauthorized", "unknown"])
@pytest.mark.asyncio
async def test_risk_callback_errors_are_localized(cases, language, failure):
    case = cases(language)
    await _connect(case)
    event_id = _event(case)
    data, caller = f"br:block:{event_id}", "42"
    if failure == "invalid":
        data = "br:block:invalid"
    elif failure == "missing":
        data = "br:block:99999"
    elif failure == "resolved":
        case.db.resolve_telegram_business_risk_event(event_id)
    elif failure == "unauthorized":
        caller = "99"
        case.db.owner_language(caller, language)
    elif failure == "unknown":
        data = f"br:unknown:{event_id}"
    answers = []

    async def answer(**kwargs):
        answers.append(kwargs)

    async def edit(**kwargs):
        return None

    await case.manager.handle_callback(data=data, caller_user_id=caller, answer=answer, edit_message_text=edit)
    english, chinese = {
        "invalid": ("Invalid risk action", "无效的风险操作"),
        "missing": ("risk event has expired", "风险事件已过期"),
        "resolved": ("already been resolved", "风险事件已经处理"),
        "unauthorized": ("Only the connected account owner", "只有已连接账户的主人"),
        "unknown": ("Unknown risk action", "未知风险操作"),
    }[failure]
    _assert_language(answers[-1]["text"], language, english, chinese)
    assert case.db.get_telegram_business_chat_control("conn", "200") is None


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("enforcement,action", [("temp_block", "hold"), ("none", "review"), ("none", "other")])
def test_risk_alert_labels_and_default_reason_are_localized(language, enforcement, action):
    text = BusinessModeManager._render_risk_alert(
        customer_name="Test", customer_chat_id="200", excerpt="111",
        result=ScreeningResult(category="phishing", severity="high", action=action),
        enforcement=enforcement, language=language,
    )
    _assert_language(text, language, "risk alert", "风险告警")
    _assert_language(text, language, "Category:", "类别：")
    _assert_language(text, language, "matched risk signals", "触发了风险信号")
    _assert_language(text, language, "Message excerpt:", "消息摘录：")
    if language.startswith("zh"):
        assert "钓鱼 · 高" in text
        assert "phishing" not in text


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("reason", ["phishing", "scam", "advertising", "spam", "owner_command", "owner_allowlist", None])
def test_risk_status_does_not_leak_english_codes_into_chinese_labels(language, reason):
    text = BusinessModeManager._render_risk_status(
        connections=[{"connection_id": "conn", "is_enabled": True}],
        controls=[{
            "connection_id": "conn", "customer_chat_id": "200", "screening_state": "risk_hold",
            "enforcement_state": "blocked", "reason_code": reason,
        }],
        language=language,
    )
    _assert_language(text, language, "Risk chat status", "风险聊天状态")
    if language.startswith("zh") and reason:
        assert reason not in text


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("stage", ["screen", "draft"])
@pytest.mark.asyncio
async def test_model_failure_notices_are_localized_and_do_not_send(cases, language, stage):
    case = cases(language)
    await _connect(case)

    async def failure(*args):
        raise RuntimeError("unavailable")

    if stage == "screen":
        case.manager._localized_risk_classifier = failure
    else:
        case.manager._draft_generator = failure
    await case.manager.handle_business_message(SimpleNamespace(
        business_connection_id="conn", chat=SimpleNamespace(id=200),
        from_user=SimpleNamespace(id=200, full_name="Test"), text="111", caption=None, message_id=1,
    ))
    english, chinese = ("couldn't screen", "无法完成") if stage == "screen" else ("couldn't draft", "无法生成")
    _assert_language(case.calls[-1]["text"], language, english, chinese)
    assert all(call.get("chat_id") == 100 for call in case.calls)
    assert case.db.get_pending_telegram_business_drafts_for_owner("100") == []


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("kind", ["draft", "risk"])
def test_keyboard_labels_are_localized_without_changing_callback_ids(monkeypatch, language, kind):
    monkeypatch.setattr(telegram, "InlineKeyboardButton", lambda text, **kwargs: SimpleNamespace(text=text, **kwargs))
    monkeypatch.setattr(telegram, "InlineKeyboardMarkup", lambda rows: SimpleNamespace(inline_keyboard=rows))
    if kind == "draft":
        keyboard = BusinessModeManager._build_draft_keyboard(1, can_reply=True, language=language)
        english, chinese, prefix = "Send", "发送", "bd:"
    else:
        keyboard = BusinessModeManager._build_risk_keyboard(1, language=language)
        english, chinese, prefix = "Resume", "恢复", "br:"
    buttons = [button for row in keyboard.inline_keyboard for button in row]
    _assert_language(buttons[0].text, language, english, chinese)
    assert all(button.callback_data.startswith(prefix) for button in buttons)


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("args", [
    [], ["unknown"], ["pause"], ["resume"], ["off", "200"], ["on", "200"],
    ["risk"], ["risk", "list"], ["risk", "bad"], ["risk", "block", "200"],
    ["block"], ["block", "200"], ["tempblock", "200", "10"],
    ["tempblock", "200", "bad"], ["unblock", "200"], ["allow", "200"],
    ["unallow", "200"], ["off"], ["on"],
    ["auto"], ["auto", "stop"], ["auto", "stop", "200"],
])
@pytest.mark.asyncio
async def test_biz_command_matrix_is_localized(cases, language, enabled, args):
    case = cases(language)
    await case.manager.handle_connection_update(_connection(language, enabled=enabled))
    result = await case.manager.handle_biz_command(owner_user_id="42", owner_chat_id="100", args=args)
    has_chinese = any("\u4e00" <= character <= "\u9fff" for character in result)
    assert has_chinese == language.startswith("zh")
    if language.startswith("zh"):
        assert not any(phrase in result for phrase in (
            "Usage:", "No change", "You don't", "Paused drafting", "Resumed drafting",
            "Commands:", "Risk chat status", "Version:", "reason:",
        ))


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("message", ["password", "verify your account", "pay immediately", "buy now"])
def test_keyword_risk_reasons_follow_owner_language(language, message):
    result = scan_keywords(message, language=language)
    assert result.reasons
    assert result.rule_hits
    for reason in result.reasons:
        assert any("\u4e00" <= character <= "\u9fff" for character in reason) == language.startswith("zh")


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.asyncio
async def test_localized_classifier_receives_owner_language_and_localizes_alert(cases, language):
    case = cases(language)
    await _connect(case)
    reason = "可疑请求" if language.startswith("zh") else "Suspicious request"

    async def classifier(text, owner_language):
        assert text == "111"
        assert owner_language == language
        return {
            "category": "phishing", "severity": "high", "risk_score": 0.95,
            "confidence": 1, "reasons": [reason],
        }

    case.manager._localized_risk_classifier = classifier
    await case.manager.handle_business_message(SimpleNamespace(
        business_connection_id="conn", chat=SimpleNamespace(id=200),
        from_user=SimpleNamespace(id=200, full_name="Test", language_code="en"),
        text="111", caption=None, message_id=1,
    ))
    assert reason in case.calls[-1]["text"]
    _assert_language(case.calls[-1]["text"], language, "risk alert", "风险告警")
    assert case.db.get_pending_telegram_business_drafts_for_owner("100") == []
    assert all(call.get("chat_id") == 100 for call in case.calls)


@pytest.mark.parametrize("language", ["zh-hans", "en"])
def test_empty_message_and_unknown_customer_placeholders_are_localized(language):
    from telegram_business_plugin.manager import _customer_display_name, _quote_block

    _assert_language(_quote_block("", language=language), language, "no text", "无内容")
    _assert_language(_customer_display_name(SimpleNamespace(), language=language), language, "Customer", "未知客户")
