# model-trace

即時查出每次呼叫 agent 與 skill 時**實際**執行的 model，不靠模型自己回報。

## 原理

Claude Code 會把每筆 API 回應寫進 transcript（`~/.claude/projects/<專案>/<session>.jsonl`，subagent 在同名資料夾的 `subagents/agent-<id>.jsonl`），每筆都帶有 API 回傳的 `message.model`。

- **即時（hook）**：agent、fork skill、inline skill 開始後第一次呼叫工具時，PreToolUse hook 會等觸發這次呼叫的那筆回應寫進 transcript（實測約 0.1～0.2 秒），讀出 model，在工具執行**之前**顯示：

  ```text
  ▶️ model-trace｜agent general-purpose「Run echo hi check」 開始執行｜實際 claude-sonnet-5-5・effort medium｜要求 sonnet ✅
  ▶️ model-trace｜skill dbg:probe-skill 開始執行｜實際 claude-haiku-5-5・effort medium｜要求 claude-sonnet-5-5 ⚠️ 不符
  ```

- **事後（skill）**：`/model-trace` 列出整個 session（或 `--turn` 只看最新一回合）每次呼叫的時間軸、要求與實際的 model、effort、判定。

## 結構

```text
model-trace/
├── .claude-plugin/plugin.json
├── hooks/hooks.json                       PreToolUse、PostToolUse(Skill)、SubagentStop、Stop、SessionEnd
└── skills/model-trace/
    ├── SKILL.md                           /model-trace 報表
    └── scripts/model_trace.py             report 與 hook 共用（Python 3.9+，只用標準函式庫）
```

## 設定

寫在 `~/.claude/settings.json` 的 `env`：

| 變數 | 值 | 效果 |
|---|---|---|
| `MODEL_TRACE` | `on`（預設） / `mismatch` / `off` | 全部顯示 / 只顯示 ⚠️ / 關閉 hook |
| `MODEL_TRACE_ON_MISMATCH` | `warn`（預設） / `ask` / `deny` | 只提醒 / 第一次工具呼叫要你確認 / 擋下該段所有工具呼叫並要求模型停止 |

## 直接用指令查

```bash
python3 model-trace/skills/model-trace/scripts/model_trace.py report --session <session id 開頭或 .jsonl 路徑>
```

```bash
python3 model-trace/skills/model-trace/scripts/model_trace.py report --cwd ~/Desktop/mop-console-monorepo --turn
```

## 限制

- 實際 model 取自觸發工具呼叫的那筆回應，所以第一次工具呼叫前純文字輸出的部分攔不到。整段都沒呼叫工具的 agent 或 skill，要等它結束（SubagentStop / Stop）才補報。
- 用 slash 指令觸發的 skill 不經過 Skill 工具，拿不到它要求的 model，「要求」會顯示未指定。
- 每次工具呼叫多一次 hook（約 50 毫秒；新段落第一次呼叫約 0.2 秒）。
- 狀態檔放在系統暫存目錄的 `claude-model-trace/`，session 結束時清除。
