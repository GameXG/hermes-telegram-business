# hermes-telegram-business

[简体中文](README.zh-CN.md) · [繁體中文](README.zh-TW.md)

Telegram Business secretary plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent).

It keeps the original owner-approved drafting flow and adds a risk-control layer for incoming Business messages. An explicit, time-limited auto-reply window is available per chat for hands-off conversations.

## Added Risk Controls

### Two-stage screening

Every text or caption is checked before a draft is created:

1. **Keyword rules** detect known scam, phishing, payment-pressure, advertising, and spam signals.
2. **The host LLM** classifies softer cases as `scam`, `phishing`, `advertising`, `spam`, `other`, or `benign`.
3. **Local policy** combines both results. Hard rules cannot be overridden by an LLM response. If screening fails, no draft is created.

### Alerts and enforcement

When a message is suspicious, the owner receives an alert with the category, severity, score, confidence, reasons, and message excerpt. Pending drafts for that chat are invalidated and future drafting is paused until the owner decides.

High-confidence, high-severity findings can apply a temporary local block automatically (24 hours by default). The alert provides four owner-only actions:

| Action | Effect |
|---|---|
| **Resume** | Clear the risk hold and continue screening new messages |
| **Block 24h** | Apply a temporary local block |
| **Block** | Apply a permanent local block |
| **Mark safe** | Add the chat to the local allowlist; hard scam/phishing rules still apply |

The block is local to this plugin: it stops drafting and Business sends for the chat. It does not block the contact at Telegram account level.

A **permanent** local block can also clear the whole conversation on both sides through the owner's MTProto helper session (`purge_history_on_block`, enabled by default). Temporary blocks never purge. The purge is irreversible; if the helper session or its venv is unavailable, the block stays in place and the owner receives a warning. A failed purge is not retried blindly.

### Timed auto-reply (opt-in)

Each draft has a **🚀 Send & auto N min** button. Tapping it sends the draft currently on screen and lets the AI answer that one chat without further approval for a fixed window (10 minutes by default). This is the only automatic-send path, and it exists only after an explicit owner tap. The owner remains responsible for the content sent during that window.

- Every inbound message is still screened. Auto-send happens only when the local policy returns `allow`; `review`/`hold`, screening errors, generation errors, send errors, and outbound safety-guard hits stop the window.
- The outbound guard rejects generated text containing URLs, credentials/OTP/password material, payment instructions, or excessive length. Such a reply is not auto-sent; it becomes a normal draft for review.
- The window is fixed: new messages do not extend it. It ends automatically at expiry. A 100-send safety ceiling within the window (including the initial draft send) stops it early if a chat is being flooded; the current message then returns to owner approval.
- The bot keeps a short in-memory context (last 6 turns by default) so the conversation stays coherent. It is discarded when the window ends; it is never written to the database, and a gateway restart ends the window.
- Each auto-send leaves a silent record in the owner's DM with the customer message, the sent reply, remaining time, and stop/pause buttons.
- **⏹ Stop auto** ends the window immediately. `/biz auto stop <chat_id>` is the command fallback.
- While a window is active, normal **Send**/**Edit** actions for that chat are rejected so a stale manual draft cannot race the AI. Stop or pause first.
- **⏸ Pause this chat** also ends the window and makes the chat completely silent: no drafts, no auto-replies, and no owner notifications for new customer messages. Pausing discards the draft it was tapped on (and any other pending draft for that chat).

### Chat modes

| Mode | Meaning |
|---|---|
| `active` | Messages are screened and eligible for drafting |
| `risk_hold` | Suspicious content stopped drafting pending owner review |
| `temp_block` | Local block until the configured expiry |
| `blocked` | Permanent local block |
| `allowlisted` | Advertising and spam thresholds are relaxed; hard risk rules remain active |

Manual pause is a separate per-chat switch: a paused chat is completely silent and does not create drafts or auto-replies until **▶ Resume drafts** or `/biz on <chat_id>`.

Owner commands:

| Command | Effect |
|---|---|
| `/biz risk list` | List risk-held and locally blocked chats |
| `/biz block <chat_id>` | Permanently block a chat locally |
| `/biz tempblock <chat_id> <minutes>` | Block a chat locally for a duration |
| `/biz unblock <chat_id>` | Release a temporary or permanent local block |
| `/biz allow <chat_id>` | Add a chat to the local allowlist |
| `/biz unallow <chat_id>` | Remove a chat from the local allowlist |
| `/biz pause` / `/biz resume` | Pause or resume drafting for all active connections |
| `/biz off <chat_id>` / `/biz on <chat_id>` | Pause or resume drafting for one chat |
| `/biz auto stop <chat_id>` | Stop a timed auto-reply window for one chat |

## Drafting and Approval Flow

The existing workflow remains owner-controlled:

1. A Telegram Business customer message is sent to the owner as an LLM draft.
2. The owner chooses **Send**, **Edit**, or **Discard**. **Send & auto** additionally starts a timed auto-reply window for that chat.
3. Outside an explicitly started auto-reply window, nothing is sent to the customer without an owner action. There is no default auto-send.

Drafts coalesce typing bursts, expire after 24 hours by default, and require the Telegram `can_reply` permission for the Send and Send & auto buttons. Paused chats remain completely silent.

When the customer's Telegram language differs from the owner's, the owner sees both language versions; approving Send (or starting Send & auto) delivers the customer-language version. Telegram Premium customers are marked in the owner draft.

Replies explicitly use the customer's Telegram language, falling back to the owner's remembered language when Telegram omits the customer's language. Numeric or language-neutral messages do not implicitly select English. Draft headings follow the owner's language.

Connection notices, approval confirmations, auto-reply panels and notifications, edit instructions, callback errors, risk alerts, and command output also follow the owner's language (Chinese or English). This includes keyword-rule explanations and the language requested for model-generated risk reasons. Customer names, original messages, and outgoing reply text are preserved rather than translated by UI templates.

## Install

For a named profile:

```bash
PROFILE=dajichat
PROFILE_HOME="$HOME/.hermes/profiles/$PROFILE"
git clone https://github.com/NousResearch/hermes-telegram-business \
    "$PROFILE_HOME/plugins/telegram-business"
hermes -p "$PROFILE" plugins enable telegram-business
hermes gateway restart
```

Enable Telegram Business Mode in [@BotFather](https://t.me/BotFather), add the bot under **Telegram → Settings → Business → Chatbots**, then send `/biz` to the bot to check the connection.

## Configuration

Optional profile config in `$HERMES_HOME/config.yaml`:

```yaml
plugins:
  entries:
    telegram-business:
      screening_enabled: true
      screening_llm_enabled: true
      risk_threshold: 0.65
      risk_confidence_threshold: 0.60
      auto_temp_block: true
      temp_block_minutes: 1440
      data_retention_days: 30
      debounce_seconds: 8
      draft_ttl_hours: 24
      auto_mode_enabled: true
      auto_mode_minutes: 10
      auto_mode_max_replies: 100
      auto_mode_context_turns: 6
      auto_reply_guard: true
      purge_history_on_block: true
```

Screening and drafting use the active Hermes model through the host-owned `ctx.llm` surface; no plugin-specific API key is required.

Native Telegram callbacks and debounced drafts run in the plugin's installation-profile runtime scope, including its model credentials. A screening error stops drafting; it does not classify the customer's message as suspicious or bypass screening.

## State and Limits

The plugin owns `$HERMES_HOME/telegram-business/state.db`. It stores Business connections, drafts, chat controls, timed auto-reply sessions, and risk events without changing Hermes core state. The state directory is private (`0700`) and the database is private (`0600`); on startup or update handling, message-bearing records, risk events, ended auto-reply sessions, and ended-connection metadata older than `data_retention_days` (30 by default) are purged. Keep the profile directory and its backups private.

Permanent-block purge reuses the owner's `~/.hermes/my-telegram-helper` MTProto session and its venv. It does not print or store credentials. The deletion is irreversible and covers both sides; only run it with explicit owner confirmation.

Media without a caption is skipped in v1. Normal drafts do not include conversation history; an active auto-reply window keeps only a bounded in-memory context (last 6 turns by default), which is discarded when the window ends or the process restarts. Local blocks do not change Telegram account-level contact status.

## Tests

```bash
python3 -m pip install pytest pytest-asyncio PyYAML
python3 -m pytest
```

The tests cover screening, risk holds, block/unblock and allowlist modes, connection lifecycle, draft approval, edit capture, owner-only callbacks, timed auto-reply start/stop/expiry, the 100-send safety ceiling, pause/resume silence, permission revocation, outbound reply guarding, duplicate-update suppression, and permanent-block history purging (with a fake purger; temporary blocks never purge). They do not contact Telegram.

Chinese/English flow matrices exercise success and failure paths, legacy drafts without language metadata, numeric-message language fallback, native-handler exception notices, and equality between the manifest version and `/biz` status version. Deployment checks must separately verify the installed code mirrors, plugin doctor, and gateway handler reload; unit tests do not prove live Telegram delivery.

## License

MIT
