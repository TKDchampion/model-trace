#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""model-trace：從 Claude Code 的 transcript 找出每次呼叫 skill / agent 時「實際」執行的 model。

用法：
  model_trace.py report [--session <session id | .jsonl 路徑>] [--cwd <專案目錄>] [--turn]
  model_trace.py hook       # 給 hooks.json 用：從 stdin 讀 PreToolUse / PostToolUse / SubagentStop / Stop 的 hook JSON

即時偵測（hook）：agent、fork skill、inline skill 開始後第一次呼叫工具時（PreToolUse），
等觸發這次工具呼叫的那筆 API 回應寫進 transcript（約 0.1～0.2 秒），讀它的 message.model，
在工具執行「之前」顯示實際 model；不符時可依 MODEL_TRACE_ON_MISMATCH 暫停詢問或擋下。

資料來源（只讀 transcript；hook 只在系統暫存目錄寫自己的狀態檔）：
  ~/.claude/projects/<專案>/<session>.jsonl                              主對話
  ~/.claude/projects/<專案>/<session>/subagents/agent-<id>.jsonl         subagent、context: fork 的 skill
  ~/.claude/projects/<專案>/<session>/subagents/agent-<id>.meta.json     agentType、要求的 model

「實際」= 每筆 assistant 紀錄的 message.model（API 回應帶回來的 model），不靠模型自己回報。
「要求」= Skill 回傳的 model、Agent 回傳的 resolvedModel、Agent 參數的 model、meta.json 的 model。
需要 Python 3.9 以上。
"""
import argparse
import collections
import fcntl
import glob
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime

FAMILIES = ("fable", "opus", "sonnet", "haiku")
AGENT_TOOLS = ("Agent", "Task")

LEGEND = (
    "判定：✅ 符合要求｜⚠️ 不符＝實際 model 和要求的不同｜⚠️ 混用＝同一段出現多個 model｜"
    "⚠️ fallback＝API 回應的 model 和送出的 requestedModel 不同｜ℹ️ 沿用＝沒指定 model，沿用呼叫端｜"
    "⏳ 還沒有回覆（背景執行中）。數字是 API 回應次數。"
)


# ---------- 讀檔 ----------

def projects_root():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.join(base, "projects")


def load_jsonl(path):
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"assistant"' not in line and '"user"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue  # 正在寫入的最後一行
                if d.get("type") in ("assistant", "user"):
                    rows.append(d)
    except OSError:
        pass
    return rows


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def to_dt(ts):
    try:
        return datetime.fromisoformat((ts or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def fmt_time(ts):
    dt = to_dt(ts)
    return dt.astimezone().strftime("%m/%d %H:%M:%S") if dt else "—"


# ---------- transcript 小工具 ----------

def blocks(e):
    c = (e.get("message") or {}).get("content")
    return [b for b in c if isinstance(b, dict)] if isinstance(c, list) else []


def tool_uses(e):
    return [b for b in blocks(e) if b.get("type") == "tool_use"]


def model_of(e):
    m = (e.get("message") or {}).get("model") or ""
    return "" if m.startswith("<") else m  # <synthetic> 是本機產生的訊息，不是 API 回應


def is_prompt(e):
    """使用者真正送出的訊息（不含 tool_result、skill 內容等 meta 訊息）。"""
    if e.get("type") != "user" or e.get("isMeta") or e.get("isCompactSummary") or "toolUseResult" in e:
        return False
    c = (e.get("message") or {}).get("content")
    if isinstance(c, str):
        return bool(c.strip())
    kinds = {b.get("type") for b in blocks(e)}
    return bool(kinds) and "tool_result" not in kinds


def family(model_id):
    s = (model_id or "").lower()
    for f in FAMILIES:
        if f in s:
            return f
    return None


def matches(expected, actual):
    """True / False；expected 沒有指定具體 model（未指定、inherit）時回傳 None。"""
    r = (expected or "").lower().strip()
    if not r or r in ("inherit", "default"):
        return None
    a = (actual or "").lower()
    if r in FAMILIES:
        return family(a) == r
    if r.startswith("claude-"):
        r = re.sub(r"\[.*\]$", "", r)  # 例如 claude-opus-5-5[1m]
        return a.startswith(r) or r.startswith(a)
    fam = family(r)
    return family(a) == fam if fam else None


class Stats(object):
    """一段回覆的實際 model 統計，以 API 回應（message.id）為單位計數。"""

    def __init__(self):
        self.models = collections.Counter()
        self.efforts = collections.Counter()
        self.fallbacks = collections.Counter()
        self._seen = set()

    def add(self, e):
        m = model_of(e)
        if not m:
            return
        key = (e.get("message") or {}).get("id") or e.get("requestId") or e.get("uuid")
        if key in self._seen:  # 同一次 API 回應會拆成多筆紀錄（thinking、text、tool_use）
            return
        self._seen.add(key)
        self.models[m] += 1
        if e.get("effort"):
            self.efforts[str(e["effort"])] += 1
        rq = e.get("requestedModel")
        if rq and rq != m:
            self.fallbacks[(rq, m)] += 1

    def model_text(self):
        if not self.models:
            return "尚無回覆"
        return "、".join("%s ×%d" % (m, n) for m, n in self.models.most_common())

    def effort_text(self):
        return "、".join(e for e, _ in self.efforts.most_common()) or "—"


def verdict(expected, st):
    if not st.models:
        return "⏳"
    if any(matches(expected, m) is False for m in st.models):
        return "⚠️ 不符"
    if len(st.models) > 1:
        return "⚠️ 混用"
    if st.fallbacks:
        return "⚠️ fallback"
    if matches(expected, next(iter(st.models))):
        return "✅"
    return "ℹ️ 沿用"


# ---------- session / thread ----------

class Thread(object):
    def __init__(self, path, agent_id=None, meta=None):
        self.path = path
        self.agent_id = agent_id
        self.meta = meta or {}
        self._entries = None
        self._calls = None

    @property
    def entries(self):
        if self._entries is None:
            self._entries = load_jsonl(self.path)
        return self._entries

    @property
    def label(self):
        if self.agent_id is None:
            return "主對話"
        return (self.meta.get("agentType") or "agent").split(":")[-1]

    def modified_since(self, since_epoch):
        try:
            return since_epoch is None or os.path.getmtime(self.path) >= since_epoch
        except OSError:
            return False

    def first_ts(self):
        for e in self.entries:
            if e.get("timestamp"):
                return e["timestamp"]
        return ""

    def first_skill(self):
        for e in self.entries:
            if e.get("type") == "assistant" and e.get("attributionSkill"):
                return e["attributionSkill"]
        return None

    def last_prompt_ts(self):
        ts = None
        for e in self.entries:
            if is_prompt(e):
                ts = e.get("timestamp") or ts
        return ts

    def info(self):
        for e in self.entries:
            if e.get("cwd") or e.get("version"):
                return e.get("cwd") or "", e.get("version") or ""
        return "", ""

    def stats(self, since=None):
        st = Stats()
        for e in self.entries:
            if e["type"] == "assistant" and (since is None or (e.get("timestamp") or "") >= since):
                st.add(e)
        return st

    def segment_stats(self, call):
        """inline skill：載入後到下一個 Skill 呼叫（含）或下一則使用者訊息之前的回覆。"""
        st = Stats()
        start = (call["ridx"] if call["ridx"] is not None else call["idx"]) + 1
        for e in self.entries[start:]:
            if is_prompt(e):
                break
            if e["type"] != "assistant":
                continue
            st.add(e)
            if any(b.get("name") == "Skill" for b in tool_uses(e)):
                break
        return st

    def calls(self):
        if self._calls is not None:
            return self._calls
        calls, by_id = [], {}
        for i, e in enumerate(self.entries):
            if e["type"] == "assistant":
                for b in tool_uses(e):
                    if b.get("name") == "Skill" or b.get("name") in AGENT_TOOLS:
                        c = {"idx": i, "ridx": None, "ts": e.get("timestamp") or "", "tool": b["name"],
                             "id": b.get("id"), "input": b.get("input") or {}, "result": {}}
                        calls.append(c)
                        by_id[c["id"]] = c
            elif "toolUseResult" in e:
                for b in blocks(e):
                    c = by_id.get(b.get("tool_use_id")) if b.get("type") == "tool_result" else None
                    if c is not None:
                        c["ridx"] = i
                        r = e.get("toolUseResult")
                        c["result"] = r if isinstance(r, dict) else {}
        self._calls = calls
        return calls


class Session(object):
    def __init__(self, main_path):
        self.main_path = main_path
        self.dir = main_path[: -len(".jsonl")]
        self.main = Thread(main_path)
        self.subs = {}
        sub_dir = os.path.join(self.dir, "subagents")
        for jp in glob.glob(os.path.join(sub_dir, "agent-*.jsonl")):
            aid = os.path.basename(jp)[len("agent-"): -len(".jsonl")]
            self.subs[aid] = Thread(jp, aid, load_json(jp[: -len(".jsonl")] + ".meta.json"))
        self.by_tool_use = {t.meta.get("toolUseId"): aid for aid, t in self.subs.items() if t.meta.get("toolUseId")}

    def parent_label(self, sub):
        parent = self.subs.get(sub.meta.get("parentAgentId") or "")
        return parent.label if parent else "主對話"


# ---------- 組出每次呼叫的結果 ----------

def describe_agent(sub, inp):
    meta = sub.meta if sub else {}
    name = inp.get("subagent_type") or meta.get("agentType") or "general-purpose"
    desc = inp.get("description") or meta.get("description")
    return "%s「%s」" % (name, desc) if desc else name


def is_background(sub, call=None):
    r = (call or {}).get("result") or {}
    inp = (call or {}).get("input") or {}
    return bool(r.get("isAsync") or inp.get("run_in_background")
                or (sub and sub.meta.get("requestShape") == "background"))


def row_for_call(sess, th, c):
    r, inp = c["result"], c["input"]
    if c["tool"] == "Skill":
        name = inp.get("skill") or r.get("commandName") or "?"
        aid = r.get("agentId")
        if r.get("status") == "forked" or aid in sess.subs:
            sub = sess.subs.get(aid)
            asked = r.get("model") or (sub.meta.get("model") if sub else None)
            agent_type = sub.meta.get("agentType") if sub else None
            return {"ts": c["ts"], "caller": th.label, "kind": "skill fork",
                    "name": "%s → %s" % (name, agent_type) if agent_type else name,
                    "asked": asked or "未指定", "expected": asked,
                    "stats": sub.stats() if sub else Stats(), "linked": aid, "running": False}
        asked = r.get("model")
        return {"ts": c["ts"], "caller": th.label, "kind": "skill inline", "name": name,
                "asked": asked or "未指定", "expected": asked, "stats": th.segment_stats(c),
                "linked": None, "running": False}

    aid = r.get("agentId") or sess.by_tool_use.get(c["id"])
    sub = sess.subs.get(aid)
    asked = inp.get("model") or (sub.meta.get("model") if sub else None)
    resolved = r.get("resolvedModel")
    if asked and resolved and asked != resolved:
        asked_text = "%s → %s" % (asked, resolved)
    elif asked or resolved:
        asked_text = asked or "未指定（解析為 %s）" % resolved
    else:
        asked_text = "未指定"
    bg = is_background(sub, c)
    return {"ts": c["ts"], "caller": th.label, "kind": "agent（背景）" if bg else "agent",
            "name": describe_agent(sub, inp), "asked": asked_text, "expected": resolved or asked,
            "stats": sub.stats() if sub else Stats(), "linked": aid,
            "running": bg and sub is not None and not sub.meta.get("finished")}


def row_for_orphan(sess, sub):
    """沒有對應到 Skill / Agent 呼叫的 subagent：多半是 slash 指令觸發的 context: fork skill。"""
    skill = sub.first_skill()
    agent_type = sub.meta.get("agentType") or "agent"
    asked = sub.meta.get("model")
    return {"ts": sub.first_ts(), "caller": sess.parent_label(sub),
            "kind": "fork（slash 指令）" if skill else "agent",
            "name": "%s → %s" % (skill, agent_type) if skill else agent_type,
            "asked": asked or "未指定", "expected": asked, "stats": sub.stats(),
            "linked": sub.agent_id, "running": False}


def build_rows(sess, since=None, main_only=False):
    since_epoch = None
    if since:
        dt = to_dt(since)
        since_epoch = dt.timestamp() - 1 if dt else None
    threads = [sess.main]
    if not main_only:
        threads += [t for t in sess.subs.values() if t.modified_since(since_epoch)]
    rows, linked = [], set()
    for th in threads:
        for c in th.calls():
            if since and c["ts"] < since:
                continue
            row = row_for_call(sess, th, c)
            linked.add(row["linked"])
            rows.append(row)
    linked |= {aid for aid in sess.by_tool_use.values()}
    for aid, sub in sess.subs.items():
        if aid in linked or not sub.modified_since(since_epoch):
            continue
        if main_only and sub.meta.get("parentAgentId"):
            continue
        row = row_for_orphan(sess, sub)
        if since and row["ts"] < since:
            continue
        rows.append(row)
    for row in rows:
        row["verdict"] = verdict(row["expected"], row["stats"])
    rows.sort(key=lambda x: x["ts"])
    return rows


# ---------- report ----------

def find_session(session=None, cwd=None):
    root = projects_root()
    if session and "$" not in session and session.strip():
        if session.endswith(".jsonl") and os.path.isfile(session):
            return session
        hits = glob.glob(os.path.join(root, "*", session + ".jsonl")) or \
            glob.glob(os.path.join(root, "*", session + "*.jsonl"))
        if hits:
            return max(hits, key=os.path.getmtime)
        sys.exit("找不到 session：%s（搜尋 %s）" % (session, root))
    path = os.path.abspath(cwd or os.getcwd())
    while True:
        files = glob.glob(os.path.join(root, re.sub(r"[^A-Za-z0-9]", "-", path), "*.jsonl"))
        if files:
            return max(files, key=os.path.getmtime)
        parent = os.path.dirname(path)
        if parent == path:
            sys.exit("找不到 %s 的 transcript，請用 --session 指定 session id 或 .jsonl 路徑" % (cwd or os.getcwd()))
        path = parent


def cell(text):
    return str(text).replace("|", "/").replace("\n", " ")


def report(args):
    path = find_session(args.session, args.cwd)
    sess = Session(path)
    since = sess.main.last_prompt_ts() if args.turn else None
    rows = build_rows(sess, since)
    main_st = sess.main.stats(since)
    cwd, version = sess.main.info()
    sid = os.path.basename(path)[: -len(".jsonl")]

    out = ["## model-trace｜session %s（%s%s）" % (
        sid[:8], os.path.basename(cwd) or "?", "，CLI %s" % version if version else "")]
    out.append("")
    out.append("- 範圍：%s" % ("最新一回合（%s 起）" % fmt_time(since) if since else "整個 session"))
    main_line = "- 主對話：實際 %s・effort %s" % (main_st.model_text(), main_st.effort_text())
    if len(main_st.models) > 1:
        main_line += "・⚠️ 混用"
    out.append(main_line)
    for (rq, m), n in main_st.fallbacks.items():
        out.append("- ⚠️ 主對話 fallback：送出 %s，API 回應 %s（%d 次）" % (rq, m, n))
    out.append("- transcript：`%s`" % path)
    out.append("")
    if not rows:
        out.append("這個範圍沒有呼叫任何 skill 或 agent。")
    else:
        out.append("| # | 時間 | 呼叫端 | 類型 | 名稱 | 要求 | 實際 model | effort | 判定 |")
        out.append("|---|---|---|---|---|---|---|---|---|")
        for i, r in enumerate(rows, 1):
            actual = r["stats"].model_text()
            if r["running"]:
                actual += "（執行中）"
            out.append("| %d | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                i, fmt_time(r["ts"]), cell(r["caller"]), r["kind"], cell(r["name"]), cell(r["asked"]),
                cell(actual), r["stats"].effort_text(), r["verdict"]))
        for r in rows:
            for (rq, m), n in r["stats"].fallbacks.items():
                out.append("")
                out.append("- ⚠️ %s fallback：送出 %s，API 回應 %s（%d 次）" % (r["name"], rq, m, n))
    out.append("")
    out.append(LEGEND)
    print("\n".join(out))


# ---------- 即時 hook ----------
#
# PreToolUse：agent / fork skill / inline skill 開始後的第一次工具呼叫，讀「觸發這次呼叫的 API 回應」的 model，
#             在工具執行前顯示；之後同一段若換了 model 再提醒一次。不符時依 MODEL_TRACE_ON_MISMATCH 處理。
# PostToolUse（Skill）：記下 inline skill 要求的 model，下一次工具呼叫時對帳。
# SubagentStop / Stop：只補報「從頭到尾沒呼叫工具、所以沒機會即時回報」的 agent / skill。

STATE_DIR = os.path.join(tempfile.gettempdir(), "claude-model-trace")
FIRST_WAIT = 3.0               # 新段落第一次工具呼叫：最多等幾秒讓 transcript 寫入那筆回應
TAIL_BYTES = 2 * 1024 * 1024   # 只讀 transcript 最後 2MB


def norm_skill(name):
    return (name or "").split(":")[-1]


def thread_path(data):
    tp = data.get("transcript_path") or ""
    aid = data.get("agent_id")
    if aid and tp.endswith(".jsonl"):
        return os.path.join(tp[: -len(".jsonl")], "subagents", "agent-%s.jsonl" % aid)
    return tp


def tail_lines(path):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            lines = f.read().split(b"\n")
    except OSError:
        return []
    return lines[1:] if size > TAIL_BYTES else lines  # 第一行可能被切斷


def parse_assistant(raw):
    try:
        e = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None
    return e if e.get("type") == "assistant" and model_of(e) else None


def find_response(path, tool_use_id, wait):
    """回傳 (entry, exact)。exact=True：找到觸發這次工具呼叫的那筆回應；
    exact=False：等不到，退而回傳這條對話最新一筆回應（可能是上一次的）。"""
    needle = (tool_use_id or "").encode()
    deadline = time.time() + wait
    while True:
        lines = tail_lines(path)
        for raw in reversed(lines):
            if needle and needle in raw and b'"assistant"' in raw:
                e = parse_assistant(raw)
                if e and any(b.get("id") == tool_use_id for b in tool_uses(e)):
                    return e, True
        if time.time() >= deadline:
            for raw in reversed(lines):
                if b'"assistant"' in raw:
                    e = parse_assistant(raw)
                    if e:
                        return e, False
            return None, False
        time.sleep(0.05)


class ThreadState(object):
    """每條對話（主對話或某個 subagent）一個狀態檔，用 flock 避免平行工具呼叫重複回報。"""

    def __init__(self, data):
        key = "%s-%s" % (data.get("session_id") or "session", data.get("agent_id") or "main")
        self.path = os.path.join(STATE_DIR, re.sub(r"[^A-Za-z0-9_-]", "_", key) + ".json")
        self.data = {}
        self._lock = None

    def peek(self):
        return load_json(self.path)

    def __enter__(self):
        if not os.path.isdir(STATE_DIR):
            os.makedirs(STATE_DIR, exist_ok=True)
        self._lock = open(self.path + ".lock", "a")
        fcntl.flock(self._lock, fcntl.LOCK_EX)
        self.data = load_json(self.path)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False)
                os.replace(tmp, self.path)
        finally:
            fcntl.flock(self._lock, fcntl.LOCK_UN)
            self._lock.close()
        return False

    def remove(self):
        for p in (self.path, self.path + ".lock"):
            try:
                os.remove(p)
            except OSError:
                pass


def agent_label(meta, entry):
    entry = entry or {}
    agent_type = meta.get("agentType") or entry.get("attributionAgent") or "general-purpose"
    skill = entry.get("attributionSkill")
    if not meta.get("toolUseId") and skill:  # 沒有 Agent 工具呼叫 → context: fork 的 skill
        name = "skill fork %s" % skill
        if agent_type != "general-purpose":
            name += "（%s）" % agent_type
    else:
        name = "agent %s" % agent_type
    desc = meta.get("description")
    return name + ("「%s」" % desc if desc else "")


def judge(asked, entry):
    model = model_of(entry)
    rq = entry.get("requestedModel")
    if rq and rq != model:
        return "⚠️ fallback（送出 %s）" % rq
    m = matches(asked, model)
    if m is None:
        return "ℹ️ 沿用"
    return "✅" if m else "⚠️ 不符"


def on_pre_tool(data, policy):
    aid = data.get("agent_id")
    prompt = data.get("prompt_id") or ""
    path = thread_path(data)
    state = ThreadState(data)
    peek = state.peek()
    if aid:
        fresh = not peek.get("seg") or not peek.get("reported")
    else:
        fresh = peek.get("prompt") != prompt or bool(peek.get("await"))
    entry, exact = find_response(path, data.get("tool_use_id"), FIRST_WAIT if fresh else 0)

    lines, newly = [], False
    with state:
        s = state.data
        if aid:
            if not s.get("seg"):
                meta = load_json(path[: -len(".jsonl")] + ".meta.json")
                label = agent_label(meta, entry if exact else None)
                s.update(seg="agent", label=label, owner=label, asked=meta.get("model"),
                         reported=None, mismatch=False)
        else:
            if s.get("prompt") != prompt:
                s.update(prompt=prompt, seg="main", label=None, asked=None, reported=None,
                         mismatch=False, pending=None, **{"await": False})
            if exact:
                skill = entry.get("attributionSkill") or s.get("pending")
                seg = "skill:" + norm_skill(skill) if skill else "main"
                if seg != s.get("seg"):
                    s.update(seg=seg, label="skill %s" % skill if skill else None,
                             asked=(s.get("asked_map") or {}).get(norm_skill(skill)),
                             reported=None, mismatch=False)
                s["await"] = False

        model = model_of(entry) if entry else ""
        if model and s.get("seg") not in (None, "main"):
            if not s.get("reported"):
                if exact:
                    v = judge(s.get("asked"), entry)
                    lines.append("▶️ model-trace｜%s 開始執行｜實際 %s・effort %s｜要求 %s %s" % (
                        s.get("label"), model, entry.get("effort") or "—", s.get("asked") or "未指定", v))
                    s.update(reported=model, mismatch=v.startswith("⚠️"))
                    newly = True
            elif model != s["reported"]:
                lines.append("⚠️ model-trace｜%s 執行中換了 model：%s → %s" % (s.get("label"), s["reported"], model))
                s.update(reported=model, mismatch=True)
                newly = True
        elif model and not aid:
            if s.get("main_model") and model != s["main_model"]:
                lines.append("ℹ️ model-trace｜主對話 model：%s → %s" % (s["main_model"], model))
            s["main_model"] = model
        mismatch = bool(s.get("mismatch")) and s.get("seg") not in (None, "main")
        label, asked, actual = s.get("label"), s.get("asked") or "未指定", s.get("reported")

    out = {}
    if lines:
        out["systemMessage"] = "\n".join(lines)
    if mismatch and (policy == "deny" or (policy == "ask" and newly)):
        reason = "model-trace：%s 實際用 %s，和要求的 %s 不符。" % (label, actual, asked)
        if policy == "deny":
            reason += "已擋下這次工具呼叫。請停止這個任務，回報 model 不符，不要再呼叫其他工具。"
        else:
            reason += "要用這個 model 繼續執行嗎？"
        out["hookSpecificOutput"] = {"hookEventName": "PreToolUse", "permissionDecision": policy,
                                     "permissionDecisionReason": reason}
    return out


def on_post_skill(data):
    resp = data.get("tool_response")
    if not isinstance(resp, dict) or resp.get("status") == "forked":
        return {}  # fork skill 是獨立 subagent，由它自己的工具呼叫回報
    name = (data.get("tool_input") or {}).get("skill") or resp.get("commandName") or "?"
    with ThreadState(data) as state:
        s = state.data
        if data.get("agent_id"):
            owner = s.get("owner") or "agent"
            s.update(seg="skill:%s" % (data.get("tool_use_id") or name),
                     label="skill %s（在 %s 內）" % (name, owner), asked=resp.get("model"),
                     reported=None, mismatch=False)
        else:
            s.setdefault("asked_map", {})[norm_skill(name)] = resp.get("model")
            if s.get("prompt") != (data.get("prompt_id") or ""):
                s.update(prompt=data.get("prompt_id") or "", seg="main", label=None, reported=None, mismatch=False)
            s.update(pending=name, **{"await": True})
    return {}


def on_subagent_stop(data):
    """agent 從頭到尾沒呼叫工具時，PreToolUse 沒機會回報，結束時補報；最後清掉它的狀態檔。"""
    state = ThreadState(data)
    s = state.peek()
    lines = []
    if not s.get("seg") or (s.get("seg") == "agent" and not s.get("reported")):
        path = data.get("agent_transcript_path") or thread_path(data)
        meta = load_json(path[: -len(".jsonl")] + ".meta.json")
        th = Thread(path, data.get("agent_id"), meta)
        st = th.stats()
        if st.models:
            last = next((e for e in reversed(th.entries) if e["type"] == "assistant" and model_of(e)), None)
            lines.append("▶️ model-trace｜%s（沒有呼叫工具，結束時才確認）｜實際 %s・effort %s｜要求 %s %s" % (
                agent_label(meta, last), st.model_text(), st.effort_text(), meta.get("model") or "未指定",
                verdict(meta.get("model"), st)))
    state.remove()
    return {"systemMessage": "\n".join(lines)} if lines else {}


def on_stop(data):
    """主對話這回合載入的 inline skill 若沒呼叫過工具，回合結束時補報。"""
    state = ThreadState(data)
    s = state.peek()
    if not (s.get("await") or (s.get("seg") not in (None, "main") and not s.get("reported"))):
        return {}
    time.sleep(0.3)  # 等最後一則回應寫進 transcript
    th = Thread(data.get("transcript_path") or "")
    since = th.last_prompt_ts() or ""
    segs = collections.OrderedDict()
    for e in th.entries:
        if e["type"] == "assistant" and (e.get("timestamp") or "") >= since and e.get("attributionSkill"):
            segs.setdefault(e["attributionSkill"], Stats()).add(e)
    reported_seg = s.get("seg") if s.get("reported") else None
    lines = []
    for skill, st in segs.items():
        if reported_seg == "skill:" + norm_skill(skill) or not st.models:
            continue
        asked = (s.get("asked_map") or {}).get(norm_skill(skill))
        lines.append("▶️ model-trace｜skill %s（沒有呼叫工具，回合結束才確認）｜實際 %s・effort %s｜要求 %s %s" % (
            skill, st.model_text(), st.effort_text(), asked or "未指定", verdict(asked, st)))
    with state:
        state.data.update(**{"await": False})
    return {"systemMessage": "\n".join(lines)} if lines else {}


def hook():
    mode = (os.environ.get("MODEL_TRACE") or "on").strip().lower()
    if mode in ("off", "0", "false", "no"):
        return
    policy = (os.environ.get("MODEL_TRACE_ON_MISMATCH") or "warn").strip().lower()
    if policy not in ("warn", "ask", "deny"):
        policy = "warn"
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    event = data.get("hook_event_name")
    if event == "PreToolUse":
        out = on_pre_tool(data, policy)
    elif event == "PostToolUse" and data.get("tool_name") == "Skill":
        out = on_post_skill(data)
    elif event == "SubagentStop":
        out = on_subagent_stop(data)
    elif event == "Stop":
        out = on_stop(data)
    elif event == "SessionEnd":
        prefix = re.sub(r"[^A-Za-z0-9_-]", "_", data.get("session_id") or "") + "-"
        for p in glob.glob(os.path.join(STATE_DIR, prefix + "*")) if len(prefix) > 1 else []:
            try:
                os.remove(p)
            except OSError:
                pass
        return
    else:
        return
    if mode == "mismatch" and "⚠️" not in out.get("systemMessage", ""):
        out.pop("systemMessage", None)
    if out:
        print(json.dumps(out, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description="找出每次呼叫 skill / agent 時實際執行的 model")
    sub = parser.add_subparsers(dest="cmd")
    rp = sub.add_parser("report", help="列出 session 內每次 skill / agent 呼叫的實際 model")
    rp.add_argument("--session", help="session id（可只給開頭）或 .jsonl 路徑；預設為目前目錄最新的 session")
    rp.add_argument("--cwd", help="專案目錄（沒給 --session 時，用這個專案最新的 session）")
    rp.add_argument("--turn", action="store_true", help="只看最新一回合")
    sub.add_parser("hook", help="hooks.json 用：從 stdin 讀 PreToolUse / PostToolUse / SubagentStop / Stop 的 hook JSON")
    args = parser.parse_args()
    if args.cmd == "hook":
        try:
            hook()
        except Exception as exc:  # hook 絕不能中斷使用者的 session
            sys.stderr.write("model-trace hook 失敗：%s\n" % exc)
        return
    if args.cmd != "report":
        parser.print_help()
        return
    report(args)


if __name__ == "__main__":
    main()
