#!/usr/bin/env python3
"""ハーネスのイベントを state/events.jsonl に1行ずつ残す。

state/agents.json は「いまの状態」だけを持つので、何がどの順で起きたかは
後から追えない。監視のためにイベントの時系列を別ファイルに積む。
agents.json はビューアが毎秒読むので、こちらを混ぜて太らせないよう分けている。

書き手はフック（オフィスのセッション）と sessionscan（管理外のセッション）の
2つ。どちらも同じ形の1行を書くので、画面はどちらから来たかを気にせず並べられる。
"""
import json
import os
import time

from statefile import state_lock

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EVENTS_PATH = os.path.join(BASE_DIR, "state", "events.jsonl")

# これを超えたら今のファイルを events.1.jsonl に回し、それより古いものは捨てる。
# 1行はおおむね300バイトなので、1ファイルで7千件ほど。
MAX_BYTES = 2 * 1024 * 1024
# 1行に残す文字数の上限。プロンプトやコマンドの全文は保存しない。
SUMMARY_LEN = 80
EXTRA_LEN = 200

# 画面がイベントを色分け・絞り込みするための分類。
KIND_BY_EVENT = {
    "SessionStart": "session", "SessionEnd": "session",
    "UserPromptSubmit": "prompt",
    "PreToolUse": "tool", "PostToolUse": "tool",
    "PostToolUseFailure": "error", "StopFailure": "error",
    "PermissionDenied": "blocked",
    "PermissionRequest": "waiting",
    "Stop": "stop", "Interrupt": "stop",
    "SubagentStart": "subagent", "SubagentStop": "subagent",
    "PreCompact": "compact", "PostCompact": "compact",
    "PostModelSwitch": "model",
}

# 通知のうち、人の手を待っているもの。
WAITING_NOTIFICATIONS = {
    "permission_prompt", "idle_prompt", "agent_needs_input",
    "elicitation_dialog", "elicitation_url_dialog",
}


def event_kind(event, notification_type=None):
    if event == "Notification":
        return "waiting" if notification_type in WAITING_NOTIFICATIONS else "info"
    return KIND_BY_EVENT.get(event, "info")


def _clip(value, limit):
    if value is None:
        return None
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    return text[:limit]


def make_record(*, event, source, agent=None, session_id=None, tool_name=None,
                tool_use_id=None, summary="", extra=None, agent_type=None,
                subagent_id=None, notification_type=None, duration_ms=None,
                ts=None, harness=None, skill=None):
    """1行分の記録を作る。値の切り詰めはここに集める。"""
    record = {
        "ts": int((ts if ts is not None else time.time()) * 1000),
        "source": source,  # "office"（フック） / "scan"（会話ログ）
        "agent": agent,
        "session": session_id,
        "event": event,
        "kind": event_kind(event, notification_type),
        "summary": _clip(summary, SUMMARY_LEN) or "",
    }
    optional = {
        "tool": tool_name, "tool_use_id": tool_use_id,
        "agent_type": agent_type, "subagent_id": subagent_id,
        "notification_type": notification_type,
        "extra": _clip(extra, EXTRA_LEN),
        "duration_ms": duration_ms,
        # Codex が SKILL.md を読んだときの、そのスキルのフォルダ名
        "skill": skill,
        # どのエージェントのハーネスか（"claude" / "codex"）。無ければ claude。
        "harness": harness if harness and harness != "claude" else None,
    }
    record.update({k: v for k, v in optional.items() if v not in (None, "")})
    return record


def append(records, path=EVENTS_PATH):
    """記録を追記する。フックから呼ばれるので、失敗しても例外は外に出さない。"""
    if isinstance(records, dict):
        records = [records]
    if not records:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lines = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
        with state_lock(path + ".lock"):
            _rotate_if_needed(path)
            with open(path, "a", encoding="utf-8") as f:
                f.write(lines)
    except Exception:
        pass


def _rotate_if_needed(path):
    try:
        if os.path.getsize(path) < MAX_BYTES:
            return
    except OSError:
        return
    rotated = path[: -len(".jsonl")] + ".1.jsonl"
    os.replace(path, rotated)


def _read_lines(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.readlines()
    except OSError:
        return []


def read_since(since_ms=0, agent=None, session=None, limit=500, path=EVENTS_PATH):
    """since_ms より新しい記録を古い順に返す（最大 limit 件、新しい側を残す）。

    PreToolUse と PostToolUse は tool_use_id で対にして、完了側に所要時間を付ける。
    フックの PostToolUse には所要時間が無いため、開始時刻との差で求める。
    """
    rotated = path[: -len(".jsonl")] + ".1.jsonl"
    records = []
    for line in _read_lines(rotated) + _read_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)

    started = {}
    for record in records:
        tool_use_id = record.get("tool_use_id")
        if not tool_use_id:
            continue
        if record.get("event") == "PreToolUse":
            started[tool_use_id] = record.get("ts", 0)
        elif record.get("event") in ("PostToolUse", "PostToolUseFailure"):
            if "duration_ms" not in record and tool_use_id in started:
                record["duration_ms"] = max(0, record.get("ts", 0) - started[tool_use_id])

    selected = [
        r for r in records
        if r.get("ts", 0) > since_ms
        and (agent is None or r.get("agent") == agent)
        and (session is None or r.get("session") == session)
    ]
    return selected[-limit:] if limit else selected
