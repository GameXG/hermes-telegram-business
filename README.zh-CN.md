# hermes-telegram-business

[English](README.md) · [繁體中文](README.zh-TW.md)

[Hermes Agent](https://github.com/NousResearch/hermes-agent) 的 Telegram Business 秘书插件。

它保留原有的“主人审批后发送”拟稿流程，并为 Business 来信增加风险控制层。每个会话还可以按需开启一次限时自动回复，让 AI 在固定窗口内接管对话。

## 新增风险能力

### 双层消息筛查

每条文本消息或媒体说明文字都会在生成拟稿前经过检查：

1. **关键词规则**识别诈骗、钓鱼、付款施压、广告和垃圾消息信号。
2. **宿主 LLM** 将模糊内容分类为 `scam`、`phishing`、`advertising`、`spam`、`other` 或 `benign`。
3. **本地策略**合并两类结果。硬规则不能被 LLM 结果覆盖；筛查失败时不生成拟稿。

### 告警与处置

发现可疑消息后，主人会收到告警，内容包括类别、严重性、风险分数、置信度、原因和消息摘录。该会话的待处理拟稿会失效，后续拟稿暂停，直到主人作出决定。

高置信度、高严重性的结果可以自动应用本地临时拉黑，默认 24 小时。告警提供四个仅限主人使用的操作：

| 操作 | 效果 |
|---|---|
| **Resume** | 清除风险暂停，继续筛查新消息 |
| **Block 24h** | 应用本地临时拉黑 |
| **Block** | 应用本地永久拉黑 |
| **Mark safe** | 加入本地白名单；硬性的诈骗/钓鱼规则仍然生效 |

拉黑只在本插件内生效：它会阻止该会话的拟稿和 Business 发送，不会改变 Telegram 账号层面的联系人封禁状态。

**永久**本地拉黑还可以通过主人的 MTProto 辅助会话清空双方对话（`purge_history_on_block`，默认开启）。临时拉黑永远不会清空。清空不可恢复；如果辅助会话或其 venv 不可用，拉黑仍然生效并向主人告警，失败的清空不会盲目重试。

### 限时自动回复（需手动开启）

每条草稿都带有 **🚀 发送并托管 N 分钟** 按钮。点击后会先发送当前草稿，再让 AI 在固定窗口内（默认 10 分钟）自动回复该会话，不再逐条等待主人审核。这是插件唯一的自动发送路径，必须由主人显式点击开启；托管期间发送的内容仍由主人负责。

- 每条客户消息仍会经过风险筛查。只有本地策略返回 `allow` 才会自动发送；`review`/`hold`、筛查异常、生成异常、发送异常和出站安全校验命中都会立即结束托管。
- 出站安全校验会拒绝包含链接、验证码/密码/密钥、付款指令或超长内容的生成结果；这类内容不会自动发送，而是转为普通草稿等待审核。
- 窗口固定，不因新消息延长；到期自动结束。窗口内发送达到 100 条安全上限（含开启时发送的当前草稿）时会提前结束，当前消息转为人工审核草稿，防止被刷 token。
- 托管期间只在内存保留最近 6 轮上下文，使对话连贯；窗口结束即丢弃，不写入数据库。Gateway 重启会结束托管。
- 每次自动发送都会在主人私聊中留下一条静默记录，包含客户消息、已发送内容、剩余时间以及停止/暂停按钮。
- **⏹ 停止托管** 可立即结束；命令兜底为 `/biz auto stop <chat_id>`。
- 托管期间，该会话的 **Send/Edit** 会被拒绝，避免残留草稿与 AI 自动回复竞争；请先停止或暂停托管。
- **⏸ 暂停此聊天拟稿** 也会结束托管，并让该会话完全静默：不拟稿、不自动回复，也不向主人转发新消息。暂停会丢弃点击所在的当前草稿及该会话的其他待处理草稿。

### 会话模式

| 模式 | 含义 |
|---|---|
| `active` | 消息会被筛查，并可进入拟稿流程 |
| `risk_hold` | 可疑内容触发风险暂停，等待主人审核 |
| `temp_block` | 在到期前保持本地临时拉黑 |
| `blocked` | 本地永久拉黑 |
| `allowlisted` | 放宽广告和垃圾消息阈值；硬性风险规则仍然生效 |

手动暂停是独立的单会话开关：暂停后该会话完全静默，直到点击 **▶ 恢复拟稿** 或执行 `/biz on <chat_id>`，期间不会生成草稿或自动回复。

主人命令：

| 命令 | 效果 |
|---|---|
| `/biz risk list` | 列出风险暂停和本地拉黑的会话 |
| `/biz block <chat_id>` | 永久本地拉黑会话 |
| `/biz tempblock <chat_id> <minutes>` | 按时长本地拉黑会话 |
| `/biz unblock <chat_id>` | 解除临时或永久本地拉黑 |
| `/biz allow <chat_id>` | 将会话加入本地白名单 |
| `/biz unallow <chat_id>` | 从本地白名单移除会话 |
| `/biz pause` / `/biz resume` | 暂停或恢复所有活动连接的拟稿 |
| `/biz off <chat_id>` / `/biz on <chat_id>` | 暂停或恢复单个会话的拟稿 |
| `/biz auto stop <chat_id>` | 停止单个会话的限时自动回复 |

## 拟稿与审批流程

原有流程仍由主人控制：

1. Telegram Business 客户消息会以 LLM 拟稿形式发给主人。
2. 主人选择 **Send**、**Edit** 或 **Discard**；**发送并托管** 会额外开启该会话的限时自动回复。
3. 除主人显式开启的托管窗口外，没有主人操作时不会向客户发送消息，不存在默认自动发送。

拟稿会合并连续输入，默认 24 小时后过期；只有 Telegram `can_reply` 权限开启时才会显示 Send 和“发送并托管”按钮。暂停的会话保持完全静默。

如果客户的 Telegram 语言与主人不同，主人会同时看到两种语言版本；点击 Send 或开启托管后发送客户语言版本。Telegram Premium 客户会在主人草稿中显示标识。

回复明确使用客户的 Telegram 语言；Telegram 未提供客户语言时，回退到已记录的主人语言。数字或无法判断语言的消息不会隐式选择英文，草稿标题也使用主人语言。

连接通知、审批确认、托管面板与自动回复通知、编辑说明、回调错误、风险告警和命令输出也使用主人语言（中文或英文），包括关键词规则说明和模型风险理由的目标语言。客户姓名、消息原文和实际回复内容保持原样，不由界面模板翻译。

## 安装

以命名 profile 为例：

```bash
PROFILE=dajichat
PROFILE_HOME="$HOME/.hermes/profiles/$PROFILE"
git clone https://github.com/NousResearch/hermes-telegram-business \
    "$PROFILE_HOME/plugins/telegram-business"
hermes -p "$PROFILE" plugins enable telegram-business
hermes gateway restart
```

在 [@BotFather](https://t.me/BotFather) 开启 Telegram Business Mode，在 **Telegram → 设置 → Business → Chatbots** 添加机器人，然后向机器人发送 `/biz` 检查连接状态。

## 配置

可在 `$HERMES_HOME/config.yaml` 中配置：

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

筛查和拟稿使用 Hermes 当前模型的宿主 `ctx.llm` 接口，不需要插件专用 API 密钥。

Telegram 原生回调和延迟拟稿绑定插件安装所属 profile 的运行作用域，包括该 profile 的模型凭据。筛查调用出错时会停止拟稿；这不代表客户消息被判定为风险，也不会跳过筛查。

## 状态与限制

插件使用 `$HERMES_HOME/telegram-business/state.db` 保存 Business 连接、拟稿、会话控制、限时托管会话和风险事件，不修改 Hermes 核心状态。状态目录权限为 `0700`，数据库权限为 `0600`；插件启动或处理更新时，会清理超过 `data_retention_days`（默认 30 天）的含消息记录、风险事件、已结束托管会话和已结束连接元数据。请保护 profile 目录及其备份。

永久拉黑的清空功能复用主人的 `~/.hermes/my-telegram-helper` MTProto 会话及其 venv，不会打印或保存凭据。删除不可恢复且覆盖双方，只能在主人明确确认后执行。

v1 会跳过没有说明文字的媒体消息；普通拟稿不带对话历史，托管窗口仅在内存保留最近 6 轮上下文，窗口结束或进程重启即丢弃；本地拉黑不会改变 Telegram 账号层面的联系人状态。

## 测试

```bash
python3 -m pip install pytest pytest-asyncio PyYAML
python3 -m pytest
```

测试覆盖筛查、风险暂停、拉黑/解封、白名单、连接生命周期、拟稿审批、编辑捕获、仅限主人使用的回调、限时托管的开启/停止/到期、100 条安全上限、暂停静默、权限收回、出站回复校验、重复投递抑制，以及永久拉黑清空历史（使用假 purger；临时拉黑永不清空），不连接真实 Telegram。

中英文流程矩阵覆盖成功与失败分支、缺少语言记录的旧草稿、数字消息语言回退、原生回调异常提示，以及 manifest 与 `/biz` 状态的版本一致性。部署时仍须单独核对安装副本、插件 doctor 和 gateway handler 重载；单元测试不等同于真实 Telegram 消息送达验收。

## 许可证

MIT
