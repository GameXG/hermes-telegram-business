# hermes-telegram-business

[English](README.md) · [简体中文](README.zh-CN.md)

[Hermes Agent](https://github.com/NousResearch/hermes-agent) 的 Telegram Business 秘書外掛。

它保留原有的「主人核准後發送」擬稿流程，並為 Business 來信增加風險控制層。每個對話還可以按需開啟一次限時自動回覆，讓 AI 在固定視窗內接管對話。

## 新增風險能力

### 雙層訊息篩查

每則文字訊息或媒體說明文字都會在產生擬稿前經過檢查：

1. **關鍵字規則**識別詐騙、釣魚、付款施壓、廣告和垃圾訊息訊號。
2. **宿主 LLM** 將模糊內容分類為 `scam`、`phishing`、`advertising`、`spam`、`other` 或 `benign`。
3. **本地策略**合併兩類結果。硬規則不能被 LLM 結果覆蓋；篩查失敗時不產生擬稿。

### 告警與處置

發現可疑訊息後，主人會收到告警，內容包括類別、嚴重性、風險分數、信心度、原因和訊息摘錄。該對話的待處理擬稿會失效，後續擬稿暫停，直到主人作出決定。

高信心度、高嚴重性的結果可以自動套用本地臨時封鎖，預設 24 小時。告警提供四個僅限主人使用的操作：

| 操作 | 效果 |
|---|---|
| **Resume** | 清除風險暫停，繼續篩查新訊息 |
| **Block 24h** | 套用本地臨時封鎖 |
| **Block** | 套用本地永久封鎖 |
| **Mark safe** | 加入本地允許清單；硬性的詐騙/釣魚規則仍然生效 |

封鎖只在本外掛內生效：它會阻止該對話的擬稿和 Business 發送，不會改變 Telegram 帳號層面的聯絡人封鎖狀態。

**永久**本地封鎖還可以透過主人的 MTProto 輔助工作階段清空雙方對話（`purge_history_on_block`，預設開啟）。臨時封鎖永遠不會清空。清空不可復原；如果輔助工作階段或其 venv 不可用，封鎖仍然生效並向主人告警，失敗的清空不會盲目重試。

### 限時自動回覆（需手動開啟）

每則草稿都帶有 **🚀 發送並託管 N 分鐘** 按鈕。點擊後會先發送目前草稿，再讓 AI 在固定視窗內（預設 10 分鐘）自動回覆該對話，不再逐則等待主人核准。這是外掛唯一的自動發送路徑，必須由主人明確點擊開啟；託管期間發送的內容仍由主人負責。

- 每則客戶訊息仍會經過風險篩查。只有本地策略回傳 `allow` 才會自動發送；`review`/`hold`、篩查異常、產生異常、發送異常和出站安全檢查命中都會立即結束託管。
- 出站安全檢查會拒絕包含連結、驗證碼/密碼/金鑰、付款指令或過長內容的產生結果；這類內容不會自動發送，而是轉為一般草稿等待審核。
- 視窗固定，不因新訊息延長；到期自動結束。視窗內發送達到 100 則安全上限（含開啟時發送的目前草稿）時會提前結束，目前訊息轉為人工審核草稿，防止被刷 token。
- 託管期間只在記憶體保留最近 6 輪上下文，使對話連貫；視窗結束即丟棄，不寫入資料庫。Gateway 重啟會結束託管。
- 每次自動發送都會在主人私聊中留下一則靜默記錄，包含客戶訊息、已發送內容、剩餘時間以及停止/暫停按鈕。
- **⏹ 停止託管** 可立即結束；指令備援為 `/biz auto stop <chat_id>`。
- 託管期間，該對話的 **Send/Edit** 會被拒絕，避免殘留草稿與 AI 自動回覆競爭；請先停止或暫停託管。
- **⏸ 暫停此對話擬稿** 也會結束託管，並讓該對話完全靜默：不擬稿、不自動回覆，也不向主人轉發新訊息。暫停會丟棄點擊所在的目前草稿及該對話的其他待處理草稿。

### 對話模式

| 模式 | 含義 |
|---|---|
| `active` | 訊息會被篩查，並可進入擬稿流程 |
| `risk_hold` | 可疑內容觸發風險暫停，等待主人審核 |
| `temp_block` | 在到期前保持本地臨時封鎖 |
| `blocked` | 本地永久封鎖 |
| `allowlisted` | 放寬廣告和垃圾訊息閾值；硬性風險規則仍然生效 |

手動暫停是獨立的單一對話開關：暫停後該對話完全靜默，直到點擊 **▶ 恢復擬稿** 或執行 `/biz on <chat_id>`，期間不會產生草稿或自動回覆。

主人指令：

| 指令 | 效果 |
|---|---|
| `/biz risk list` | 列出風險暫停和本地封鎖的對話 |
| `/biz block <chat_id>` | 永久本地封鎖對話 |
| `/biz tempblock <chat_id> <minutes>` | 按時長本地封鎖對話 |
| `/biz unblock <chat_id>` | 解除臨時或永久本地封鎖 |
| `/biz allow <chat_id>` | 將對話加入本地允許清單 |
| `/biz unallow <chat_id>` | 從本地允許清單移除對話 |
| `/biz pause` / `/biz resume` | 暫停或恢復所有活動連線的擬稿 |
| `/biz off <chat_id>` / `/biz on <chat_id>` | 暫停或恢復單一對話的擬稿 |
| `/biz auto stop <chat_id>` | 停止單一對話的限時自動回覆 |

## 擬稿與審批流程

原有流程仍由主人控制：

1. Telegram Business 客戶訊息會以 LLM 擬稿形式發給主人。
2. 主人選擇 **Send**、**Edit** 或 **Discard**；**發送並託管** 會額外開啟該對話的限時自動回覆。
3. 除主人明確開啟的託管視窗外，沒有主人操作時不會向客戶發送訊息，不存在預設自動發送。

擬稿會合併連續輸入，預設 24 小時後過期；只有 Telegram `can_reply` 權限開啟時才會顯示 Send 和「發送並託管」按鈕。暫停的對話保持完全靜默。

如果客戶的 Telegram 語言與主人不同，主人會同時看到兩種語言版本；點擊 Send 或開啟託管後發送客戶語言版本。Telegram Premium 客戶會在主人擬稿中顯示標識。

回覆明確使用客戶的 Telegram 語言；Telegram 未提供客戶語言時，回退到已記錄的主人語言。數字或無法判斷語言的訊息不會隱式選擇英文，草稿標題也使用主人語言。

連線通知、審批確認、託管面板與自動回覆通知、編輯說明、回呼錯誤、風險告警和命令輸出也使用主人語言（中文或英文），包括關鍵字規則說明和模型風險理由的目標語言。客戶姓名、訊息原文和實際回覆內容保持原樣，不由介面範本翻譯。

## 安裝

以命名 profile 為例：

```bash
PROFILE=dajichat
PROFILE_HOME="$HOME/.hermes/profiles/$PROFILE"
git clone https://github.com/NousResearch/hermes-telegram-business \
    "$PROFILE_HOME/plugins/telegram-business"
hermes -p "$PROFILE" plugins enable telegram-business
hermes gateway restart
```

在 [@BotFather](https://t.me/BotFather) 開啟 Telegram Business Mode，在 **Telegram → 設定 → Business → Chatbots** 新增機器人，然後向機器人發送 `/biz` 檢查連線狀態。

## 設定

可在 `$HERMES_HOME/config.yaml` 中設定：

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

篩查和擬稿使用 Hermes 目前模型的宿主 `ctx.llm` 介面，不需要外掛專用 API 金鑰。

Telegram 原生回呼和延遲擬稿綁定外掛安裝所屬 profile 的執行作用域，包括該 profile 的模型憑據。篩查呼叫出錯時會停止擬稿；這不代表客戶訊息被判定為風險，也不會跳過篩查。

## 狀態與限制

外掛使用 `$HERMES_HOME/telegram-business/state.db` 儲存 Business 連線、擬稿、對話控制、限時託管對話和風險事件，不修改 Hermes 核心狀態。狀態目錄權限為 `0700`，資料庫權限為 `0600`；外掛啟動或處理更新時，會清理超過 `data_retention_days`（預設 30 天）的訊息記錄、風險事件、已結束託管對話和已結束連線中繼資料。請保護 profile 目錄及其備份。

永久封鎖的清空功能重用主人的 `~/.hermes/my-telegram-helper` MTProto 工作階段及其 venv，不會列印或儲存憑據。刪除不可復原且涵蓋雙方，只能在主人明確確認後執行。

v1 會跳過沒有說明文字的媒體訊息；一般擬稿不帶對話歷史，託管視窗僅在記憶體保留最近 6 輪上下文，視窗結束或程序重啟即丟棄；本地封鎖不會改變 Telegram 帳號層面的聯絡人狀態。

## 測試

```bash
python3 -m pip install pytest pytest-asyncio PyYAML
python3 -m pytest
```

測試涵蓋篩查、風險暫停、封鎖/解封、允許清單、連線生命週期、擬稿審批、編輯捕獲、僅限主人使用的回呼、限時託管的開啟/停止/到期、100 則安全上限、暫停靜默、權限收回、出站回覆檢查、重複投遞抑制，以及永久封鎖清空歷史（使用假 purger；臨時封鎖永不清空），不連線真實 Telegram。

中英文流程矩陣涵蓋成功與失敗分支、缺少語言記錄的舊草稿、數字訊息語言回退、原生回呼異常提示，以及 manifest 與 `/biz` 狀態的版本一致性。部署時仍須單獨核對安裝副本、外掛 doctor 和 gateway handler 重載；單元測試不等同於真實 Telegram 訊息送達驗收。

## 授權條款

MIT
