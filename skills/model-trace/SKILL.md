---
name: model-trace
description: 查出這個 session 每次呼叫 skill 與 agent（inline skill、context: fork 的 skill、subagent、巢狀 subagent）時「實際」執行的 model 與 effort，對照 skill frontmatter、agent 設定、Agent 參數要求的 model，標出不符、混用、fallback。使用者問「現在實際用什麼 model / 這個 agent 跑的是哪個 model / skill 有沒有真的切到 sonnet / model 對不對 / model-trace」時使用；也可指定別的 session id、.jsonl 路徑或專案目錄。
argument-hint: [--turn] [--session <session id 或 .jsonl 路徑>] [--cwd <專案目錄>]
---

# model-trace

用 transcript 裡每筆 API 回應帶回來的 `message.model` 判斷實際執行的 model，不靠模型自己回報（自我回報可能猜錯）。只讀檔，不改任何東西。

## 執行

用 Bash 執行（timeout 60000）：

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/model_trace.py" report --session "${CLAUDE_SESSION_ID}" $ARGUMENTS
```

- 沒帶參數：列出目前 session 從頭到現在的每次呼叫。帶 `--turn`：只看最新一回合。
- 使用者給了別的 session id（可只給開頭幾碼）或 `.jsonl` 路徑：改傳 `--session <值>`。只給專案目錄：拿掉 `--session` 那段，改傳 `--cwd <目錄>`（取該專案最新的 session）。
- 指令裡的 `${CLAUDE_SESSION_ID}` 沒被替換、還是字面文字時，腳本會自動改用目前目錄最新的 session，照跑即可。

## 回覆（繁體中文）

1. 原樣貼出腳本輸出（表格與判定說明），不要改數字、不要自己重算或補資料。
2. 表格後面，每個 ⚠️ 列用一句話說明，附上該列的「要求」與「實際」，並依下表給可能原因。沒有 ⚠️ 就寫「全部符合要求或沿用呼叫端」。
3. 不要另外猜目前的 model。表格以外的 model 資訊一律以腳本輸出為準。

| 判定 | 意思 | 可能原因與建議 |
|---|---|---|
| ⚠️ 不符（skill inline） | skill 的 `model:` 要求 A，載入後的回覆仍是 B | inline skill 的 `model:` 這次沒有生效。要確定換 model，改成 `context: fork`，或交給設了 `model:` 的 agent，再用本 skill 驗證 |
| ⚠️ 不符（agent / skill fork） | agent 設定或 Agent 參數解析出 A，API 實際回應 B | 確認組織是否開放 A、agent 的 `model:` 與 Agent 工具的 `model` 參數是否衝突 |
| ⚠️ 混用 | 同一段裡出現多個 model | 中途切換 `/model` 或 fast mode、fallback，或該段又載入了有 `model:` 的 skill |
| ⚠️ fallback | 送出的 requestedModel 和 API 回應的 model 不同 | 伺服器端改用其他 model（例如過載時的 fallback） |
| ℹ️ 沿用 | 沒指定 model | 正常：沿用呼叫端（主對話或上層 agent）的 model |

## 欄位說明（使用者問到時再解釋）

- **類型**：`skill inline` 在呼叫端的對話裡執行；`skill fork` 是 `context: fork` 的 skill，在獨立 subagent 執行；`agent` 由 Agent 工具啟動；`fork（slash 指令）` 是使用者打 slash 指令觸發的 fork skill。
- **實際 model**：`skill inline` 算的是 skill 載入後，到下一次 Skill 呼叫（含）或下一則使用者訊息之前的回覆；agent 和 fork 算的是整個 subagent 的回覆。數字是 API 回應次數。
- **要求**：inline skill 取 Skill 回傳的 `model`；agent 取 Agent 參數的 `model` 或 meta 的 `model`，箭頭後面是 Claude Code 解析後的 `resolvedModel`。
- 資料來源：`~/.claude/projects/<專案>/<session>.jsonl` 和同名資料夾下的 `subagents/agent-*.jsonl`、`agent-*.meta.json`。

## 即時顯示（plugin 的 hook）

以 plugin 安裝時，`hooks/hooks.json` 會在執行當下自動顯示，不必呼叫本 skill：

- **PreToolUse**：agent、fork skill、inline skill 開始後**第一次呼叫工具時**，在工具執行**之前**顯示 `▶️ model-trace｜<名稱> 開始執行｜實際 <model>・effort <level>｜要求 <model> <判定>`。同一段之後若換了 model，再顯示一次 ⚠️。
- **PostToolUse（Skill）**：記下 inline skill 要求的 model，給下一次工具呼叫對帳。
- **SubagentStop / Stop**：只補報從頭到尾沒呼叫工具、沒機會即時回報的 agent 或 skill。
- **SessionEnd**：清掉暫存的狀態檔。

環境變數（寫在 `~/.claude/settings.json` 的 `env`）：

| 變數 | 值 | 效果 |
|---|---|---|
| `MODEL_TRACE` | `on`（預設） | 每個 agent / skill 開始時都顯示 |
| | `mismatch` | 只在有 ⚠️ 時顯示 |
| | `off` | 關閉 hook |
| `MODEL_TRACE_ON_MISMATCH` | `warn`（預設） | 只顯示 ⚠️，工具照常執行，你可以按 Esc 中斷 |
| | `ask` | 不符時，第一次工具呼叫改成要你確認，拒絕就停下 |
| | `deny` | 不符時擋下該段所有工具呼叫，並要求模型停止、回報 model 不符 |

限制：實際 model 是從「觸發工具呼叫的那筆 API 回應」讀出來的，所以第一次工具呼叫前純文字輸出的部分來不及攔。用 slash 指令觸發的 skill 不經過 Skill 工具，拿不到它要求的 model，「要求」會顯示未指定。
