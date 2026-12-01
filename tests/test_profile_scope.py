"""Native Telegram callbacks must retain their plugin's profile scope."""

from __future__ import annotations

import asyncio
import contextvars
import sys
from contextlib import asynccontextmanager
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import telegram.ext

import telegram_business_plugin as plugin


@pytest.fixture()
def scoped_host(tmp_path, monkeypatch):
    active_home = contextvars.ContextVar("test_active_home", default=tmp_path)
    scoped_home = contextvars.ContextVar("test_scoped_home", default=None)

    @asynccontextmanager
    async def runtime_scope(home):
        home_token = active_home.set(home)
        scope_token = scoped_home.set(home)
        try:
            yield
        finally:
            scoped_home.reset(scope_token)
            active_home.reset(home_token)

    gateway = ModuleType("gateway")
    gateway.__path__ = []
    gateway_run = ModuleType("gateway.run")
    gateway_run._async_profile_runtime_scope = runtime_scope
    monkeypatch.setitem(sys.modules, "gateway", gateway)
    monkeypatch.setitem(sys.modules, "gateway.run", gateway_run)
    monkeypatch.setattr(plugin, "_hermes_home", active_home.get)
    monkeypatch.setattr(
        telegram.ext, "BusinessConnectionHandler",
        lambda callback: SimpleNamespace(callback=callback),
    )
    monkeypatch.setattr(
        telegram.ext, "MessageHandler",
        lambda filters, callback: SimpleNamespace(callback=callback),
    )
    monkeypatch.setattr(
        telegram.ext, "CallbackQueryHandler",
        lambda callback, **kwargs: SimpleNamespace(callback=callback),
    )
    monkeypatch.setattr(
        telegram.ext, "CommandHandler",
        lambda command, callback: SimpleNamespace(callback=callback),
    )
    managers = []
    original_manager = plugin.BusinessModeManager

    def create_manager(**kwargs):
        manager = original_manager(**kwargs)
        managers.append(manager)
        return manager

    monkeypatch.setattr(plugin, "BusinessModeManager", create_manager)
    yield SimpleNamespace(
        active_home=active_home, scoped_home=scoped_home, managers=managers,
    )
    for manager in managers:
        for task in manager._debounce_tasks.values():
            task.cancel()
        manager._db.close()


@pytest.mark.parametrize("debounce", [0, 0.01])
@pytest.mark.parametrize("ambient_profile", [None, "other-profile"])
@pytest.mark.parametrize("owner_language", ["zh-hans", "en"])
@pytest.mark.asyncio
async def test_short_message_screen_and_draft_use_installation_profile(
    scoped_host, tmp_path, monkeypatch, debounce, ambient_profile, owner_language,
):
    monkeypatch.setattr(plugin, "_plugin_config", lambda ctx: {"debounce_seconds": debounce})
    observations = []
    draft_ready = asyncio.Event()

    async def screen(**kwargs):
        observations.append(("screen", scoped_host.scoped_home.get()))
        assert kwargs["input"] == [{"type": "text", "text": "111"}]
        assert f"code {owner_language}" in kwargs["instructions"]
        return SimpleNamespace(parsed={
            "category": "benign", "severity": "low", "risk_score": 0,
            "confidence": 1,
        })

    async def draft(messages, **kwargs):
        observations.append(("draft", scoped_host.scoped_home.get()))
        assert f"IETF code {owner_language}" in messages[0]["content"]
        return SimpleNamespace(text="Hello")

    async def send(**kwargs):
        if kwargs.get("reply_markup"):
            draft_ready.set()
        return SimpleNamespace(message_id=1)

    factories = []
    ctx = SimpleNamespace(
        register_telegram_handler=factories.append,
        llm=SimpleNamespace(acomplete_structured=screen, acomplete=draft),
    )
    plugin.register(ctx)
    application = MagicMock()
    adapter = SimpleNamespace(_bot=SimpleNamespace(send_message=AsyncMock(side_effect=send)))
    factories[0](application, adapter)
    manager = scoped_host.managers[0]
    manager._db.upsert_telegram_business_connection(
        connection_id="scope-test", owner_user_id="42", owner_chat_id="100",
        can_reply=True, is_enabled=True,
    )
    manager._db.owner_language("42", owner_language)
    message = SimpleNamespace(
        business_connection_id="scope-test", chat=SimpleNamespace(id=200),
        from_user=SimpleNamespace(id=200, full_name="Customer"),
        text="111", caption=None, message_id=1,
    )
    callback = application.add_handler.call_args_list[1].args[0].callback
    ambient_home = tmp_path / ambient_profile if ambient_profile else None
    home_token = scoped_host.active_home.set(ambient_home or tmp_path)
    scope_token = scoped_host.scoped_home.set(ambient_home)
    try:
        await callback(SimpleNamespace(business_message=message), None)
        assert scoped_host.scoped_home.get() == ambient_home
        await asyncio.wait_for(draft_ready.wait(), timeout=1)
        assert observations == [("screen", tmp_path), ("draft", tmp_path)]
    finally:
        scoped_host.scoped_home.reset(scope_token)
        scoped_host.active_home.reset(home_token)
    assert len(manager._db.get_pending_telegram_business_drafts_for_owner("100")) == 1
    assert all("business_connection_id" not in call.kwargs for call in adapter._bot.send_message.await_args_list)


@pytest.mark.asyncio
async def test_factory_state_uses_installation_home(scoped_host, tmp_path):
    factories = []
    ctx = SimpleNamespace(register_telegram_handler=factories.append, llm=MagicMock())
    plugin.register(ctx)
    home_token = scoped_host.active_home.set(tmp_path / "other-profile")
    try:
        factories[0](MagicMock(), SimpleNamespace(_bot=MagicMock()))
    finally:
        scoped_host.active_home.reset(home_token)
    assert (tmp_path / "telegram-business" / "state.db").exists()
    assert not (tmp_path / "other-profile" / "telegram-business" / "state.db").exists()


@pytest.mark.asyncio
async def test_handler_exception_restores_callers_scope(scoped_host, tmp_path):
    async def callback(update, context):
        assert scoped_host.scoped_home.get() == tmp_path
        raise telegram.ext.ApplicationHandlerStop

    wrapped = plugin._bind_profile_handler(callback, tmp_path)
    with pytest.raises(telegram.ext.ApplicationHandlerStop):
        await wrapped(None, None)
    assert scoped_host.scoped_home.get() is None


@pytest.mark.parametrize("lane", ["complete", "structured", "structured_fallback"])
@pytest.mark.asyncio
async def test_sync_llm_compatibility_preserves_profile_context(scoped_host, tmp_path, lane):
    def complete(*args, **kwargs):
        assert scoped_host.scoped_home.get() == tmp_path
        return SimpleNamespace(text="result")

    llm = SimpleNamespace(complete=complete)
    if lane == "structured":
        llm.complete_structured = complete
    ctx = SimpleNamespace(llm=llm)

    async def callback(update, context):
        if lane == "complete":
            return await plugin._llm_complete(ctx, [])
        return await plugin._llm_complete_structured(
            ctx, instructions="Classify", input=[{"type": "text", "text": "hello"}],
        )

    result = await plugin._bind_profile_handler(callback, tmp_path)(None, None)
    assert result.text == "result"
    assert scoped_host.scoped_home.get() is None


@pytest.mark.parametrize("language", ["zh-hans", "en"])
@pytest.mark.parametrize("supplied_language", [True, False])
@pytest.mark.parametrize("handler", ["command", "callback"])
@pytest.mark.asyncio
async def test_native_handler_failure_notices_use_current_or_remembered_language(
    scoped_host, language, supplied_language, handler,
):
    factories = []
    ctx = SimpleNamespace(register_telegram_handler=factories.append, llm=MagicMock())
    plugin.register(ctx)
    application = MagicMock()
    bot = SimpleNamespace(send_message=AsyncMock())
    factories[0](application, SimpleNamespace(_bot=bot))
    manager = scoped_host.managers[0]
    manager._db.owner_language("42", language)
    user = SimpleNamespace(id=42, language_code=language if supplied_language else None)
    if handler == "command":
        manager.handle_biz_command = AsyncMock(side_effect=RuntimeError("internal detail"))
        message = SimpleNamespace(from_user=user, chat=SimpleNamespace(id=100, type="private"), text="/biz")
        callback = application.add_handler.call_args_list[4].args[0].callback
        await callback(SimpleNamespace(message=message), None)
        notice = bot.send_message.await_args.kwargs["text"]
        english, chinese = "Check the current state", "检查当前状态"
    else:
        manager.handle_callback = AsyncMock(side_effect=RuntimeError("internal detail"))
        query = SimpleNamespace(from_user=user, data="bd:send:1", answer=AsyncMock(), edit_message_text=AsyncMock())
        callback = application.add_handler.call_args_list[3].args[0].callback
        await callback(SimpleNamespace(callback_query=query), None)
        notice = query.answer.await_args.kwargs["text"]
        english, chinese = "Action failed", "操作失败"
    assert (chinese if language.startswith("zh") else english) in notice
    assert "internal detail" not in notice
