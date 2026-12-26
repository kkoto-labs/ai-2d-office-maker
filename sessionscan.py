#!/usr/bin/env python3
"""このマシンで動いている、オフィス管理外の Claude Code セッションを見つける。

フックはこのオフィスが起動したセッションしか教えてくれない。手元のターミナルで
開いた claude は、どこにも現れないまま裏で働いていることになる。
Claude Code は会話を ~/.claude/projects/<作業ディレクトリ>/<セッションID>.jsonl に
書き続けているので、その末尾だけを覗いて「いま誰が何をしているか」を拾う。

何をしているか分かるよう、ツールの入力（コマンドやファイル名など）や直近の
応答テキストも短く覗くが、いずれも先頭の数十文字に切り詰めて画面に出すだけで、
どこかに保存したり別セッションへ転送したりはしない。
"""
import json
import os
import time
from datetime import datetime

import codexlog
import eventlog
import officeconfig
import transcript

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

PROJECTS_DIR = os.path.join(os.path.expanduser("~"), ".claude", "projects")
# 末尾から読む量。1件の記録が数KBあるので、これだけあれば直近の数件は入る。
TAIL_BYTES = 64 * 1024
# これ以上更新が無いセッションは、もう終わったものとして扱う。
# 長いツール実行中はログが暫く追記されないことがあるため、短すぎると
# 動いているセッションを誤って「終わった」と見なしてしまう。
ACTIVE_WINDOW = 600.0


def scan(exclude_sessions=(), now=None):
    """稼働中の外部セッションを {セッションID: 情報} で返す。"""
    guests, _ = scan_with_events(exclude_sessions, now, collect_events=False)
    return guests


def _iter_sessions(exclude_sessions, now):
    try:
        projects = os.listdir(PROJECTS_DIR)
    except OSError:
        return

    for project in projects:
        project_dir = os.path.join(PROJECTS_DIR, project)
        try:
            names = os.listdir(project_dir)
        except OSError:
            continue

        for name in names:
            if not name.endswith(".jsonl"):
                continue
            session_id = name[: -len(".jsonl")]
            if session_id in exclude_sessions:
                continue

            path = os.path.join(project_dir, name)
            try:
                if now - os.path.getmtime(path) > ACTIVE_WINDOW:
                    continue
            except OSError:
                continue
            yield session_id, path


def scan_with_events(exclude_sessions=(), now=None, collect_events=True):
    """外部セッションの一覧と、前回から増えた分のイベントを返す。

    会話ログは前回読んだ位置から差分だけを読む。読んだ位置は state/scan_offsets.json
    に控えるので、サーバーを再起動しても同じイベントを二度書かない。
    全体フック（任意）で見えているセッションは、フックの記録のほうが確かなので
    会話ログからのイベントは作らず、状態もフックのものを使う。
    """
    now = now or time.time()
    found = {}
    events = []
    offsets = _load_offsets() if collect_events else {}
    seen = set()

    for session_id, path in _iter_sessions(exclude_sessions, now):
        seen.add(session_id)
        hooked = _hooked_state(session_id)
        tracker = _TRACKERS.setdefault(session_id, _Tracker())

        if collect_events:
            if session_id not in offsets:
                offsets[session_id] = _start_offset(path)
                if offsets[session_id] is None:
                    offsets.pop(session_id, None)
                    continue
            records, offsets[session_id] = transcript.read_from(path, offsets[session_id])
            for record in records:
                for item in transcript.record_events(record, tracker.tool_names):
                    tracker.observe(item, now)
                    if hooked is None:
                        events.append(eventlog.make_record(
                            source="scan", session_id=session_id, ts=_record_ts(record, now),
                            **item))
                tokens = transcript.usage_tokens(record)
                if tokens is not None and not record.get("isSidechain"):
                    tracker.context = {"tokens": tokens,
                                       "model": (record.get("message") or {}).get("model")}

        record = _read_last_record(path)
        if record:
            info = _summarize(session_id, record, path)
            state, detail = tracker.attention(now)
            if state:
                info["state"], info["detail"] = state, detail
            if hooked is not None and hooked.get("updated_at", 0) >= info["updated_at"] - 5:
                info["state"] = hooked.get("state") or info["state"]
                info["detail"] = hooked.get("detail") or info["detail"]
                info["hooked"] = True
            if tracker.context:
                info["context"] = dict(tracker.context)
                info["context"]["limit"] = transcript.context_limit(
                    tracker.context.get("model"), _context_limit(), tracker.context.get("tokens"))
            info["harness"] = "claude"
            info["transcript"] = path
            found[session_id] = info

    for session_id, path in codexlog.iter_recent_files(now, ACTIVE_WINDOW):
        if session_id in exclude_sessions:
            continue
        seen.add(session_id)
        hooked = _hooked_state(session_id)
        tracker = _TRACKERS.setdefault(session_id, _Tracker())
        codex = tracker.codex
        if not codex.get("cwd"):
            for record in codexlog.read_head(path, limit=20):
                # 先頭からは設定の記録だけを読む（動作の記録は下で時系列として読む）。
                if record.get("type") in codexlog.SETUP_TYPES:
                    codexlog.record_events(record, codex)
        key = f"codex:{session_id}"
        if key not in offsets or not collect_events:
            start = _start_offset(path)
            if start is None:
                continue
            offsets.setdefault(key, start)
        records, next_offset = transcript.read_from(path, offsets[key])
        if collect_events:
            offsets[key] = next_offset
        for record in records:
            for item in codexlog.record_events(record, codex):
                tracker.observe(item, now)
                if hooked is None and collect_events:
                    events.append(eventlog.make_record(
                        source="scan", session_id=session_id, ts=_record_ts(record, now),
                        harness="codex", **item))
        if not collect_events:
            offsets.pop(key, None)

        state, detail = tracker.attention(now)
        last_state, last_detail = tracker.last or ("idle", "待機中")
        cwd = codex.get("cwd") or ""
        info = {
            "session": session_id,
            "short": session_id[:8],
            "folder": os.path.basename(cwd.replace("\\", "/").rstrip("/")) or "不明",
            "cwd": cwd,
            "state": state or last_state,
            "detail": detail or last_detail,
            "updated_at": os.path.getmtime(path),
            "harness": "codex",
            "model": codex.get("model"),
            "skills_loaded": len(codex.get("skills") or []),
            "transcript": path,
        }
        if hooked is not None and hooked.get("updated_at", 0) >= info["updated_at"] - 5:
            info["state"] = hooked.get("state") or info["state"]
            info["detail"] = hooked.get("detail") or info["detail"]
            info["hooked"] = True
        if codex.get("context"):
            info["context"] = dict(codex["context"])
            info["context"]["limit"] = info["context"].get("limit") or _context_limit()
        found[session_id] = info

    if collect_events:
        # 見張りから外れたセッションの位置も、また動き出したときに途中から
        # 読めるよう持っておく。数が増えすぎたら、いま見ていないものから捨てる。
        if len(offsets) > MAX_OFFSETS:
            for session_id in [k for k in offsets if k not in seen]:
                offsets.pop(session_id, None)
                _TRACKERS.pop(session_id, None)
        if offsets != _LAST_SAVED:
            _save_offsets(offsets)
            _LAST_SAVED.clear()
            _LAST_SAVED.update(offsets)
    return found, events


# 結果が返らないまま、この秒数を過ぎたツールは「確認待ちか、長い実行中」とみなす。
# 会話ログだけでは権限の確認待ちとコマンドの実行中を見分けられない。
PENDING_SECONDS = 60


class _Tracker:
    """管理外セッション1つ分の、会話ログから読み取った途中経過。"""

    def __init__(self):
        self.tool_names = {}
        self.pending = {}
        self.context = None
        self.problem = None  # (状態, 説明)。次の動きがあれば消える
        self.last = None  # 最後の動きから見た (状態, 説明)。Codex の一覧表示に使う
        self.codex = {}  # Codex の会話ログの持ち回り（cwd・モデル・使用量）

    def observe(self, item, now):
        event = item.get("event")
        tool_use_id = item.get("tool_use_id")
        if item.get("agent_type"):
            # サブエージェントの動きは親の状態を決めない（時系列には残る）。
            return
        summary = (item.get("summary") or "")[:DETAIL_LEN]
        self.last = {
            "PreToolUse": ("working", summary), "PostToolUse": ("working", summary),
            "UserPromptSubmit": ("thinking", summary), "Stop": ("reporting", summary),
            "Interrupt": ("idle", "中断されました"), "PostCompact": ("working", summary),
            "PermissionRequest": ("waiting", summary),
        }.get(event, self.last)
        if event == "PermissionRequest":
            self.problem = ("waiting", summary)
            return
        if event == "StopFailure":
            self.problem = ("error", summary)
            return
        if event == "PreToolUse":
            self.pending[tool_use_id] = (now, item.get("summary", ""))
            self.problem = None
        elif event in ("PostToolUse", "PostToolUseFailure", "PermissionDenied"):
            self.pending.pop(tool_use_id, None)
            if event == "PostToolUseFailure":
                self.problem = ("error", item.get("summary", "") or "ツール失敗")
            elif event == "PermissionDenied":
                self.problem = ("blocked", item.get("summary", "") or "拒否されました")
            else:
                self.problem = None
        elif event in ("UserPromptSubmit", "Stop"):
            self.pending.clear()
            self.problem = None

    def attention(self, now):
        if self.problem:
            return self.problem
        if self.pending:
            started, summary = min(self.pending.values())
            if now - started > PENDING_SECONDS:
                return "waiting", f"確認待ちか実行中: {summary}"[:DETAIL_LEN]
        return None, None


_TRACKERS = {}
_LAST_SAVED = {}
MAX_OFFSETS = 300
OFFSETS_PATH = os.path.join(BASE_DIR, "state", "scan_offsets.json")
HOOKED_DIR = os.path.join(BASE_DIR, "state", "hooked_sessions")
# 全体フックの記録がこれより古ければ、もうフックで見えていないとみなす。
HOOKED_FRESH_SECONDS = 15 * 60


# このモジュールを読み込んだ時刻 = サーバーの起動時刻。
STARTED_AT = time.time()


def _start_offset(path):
    """初めて見たセッションをどこから読むか。

    サーバーが起動してから始まったセッションは先頭から読む（最初の指示を取りこぼさない。
    起動直後に大きな添付が書かれ、末尾64KBより前に押し出されることがある）。
    それより前からあるセッションは過去を遡らず、末尾から見張り始める。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    started = transcript.first_timestamp(path)
    if started is not None and started >= STARTED_AT - 30:
        return 0
    return max(0, size - transcript.TAIL_BYTES)


def _record_ts(record, now):
    value = record.get("timestamp")
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return now


def _hooked_state(session_id):
    path = os.path.join(HOOKED_DIR, f"{session_id}.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or time.time() - data.get("updated_at", 0) > HOOKED_FRESH_SECONDS:
        return None
    return data


def _load_offsets():
    try:
        with open(OFFSETS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return {k: int(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_offsets(offsets):
    try:
        os.makedirs(os.path.dirname(OFFSETS_PATH), exist_ok=True)
        tmp = f"{OFFSETS_PATH}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(offsets, f)
        os.replace(tmp, OFFSETS_PATH)
    except OSError:
        pass


def _context_limit():
    try:
        return officeconfig.monitor_settings(officeconfig.load())["context_limit"]
    except Exception:
        return officeconfig.MONITOR_DEFAULTS["context_limit"]


def _read_last_record(path):
    """ファイル末尾から、最後に書かれた user/assistant の1件を取り出す。

    数MBに育つので、頭から読むと1秒ごとの巡回に耐えない。Claude Desktop経由の
    セッションは、queue-operationやattachmentなど画面に出す情報を持たない
    補助的な記録も書くので、それらは読み飛ばして意味のある記録まで遡る。
    """
    for record in reversed(transcript.read_tail(path, TAIL_BYTES)):
        if record.get("type") in ("user", "assistant"):
            return record
    return None


def _summarize(session_id, record, path):
    """記録1件から、画面に出す最小限の情報だけを取り出す。"""
    cwd = record.get("cwd") or ""
    state, detail = _read_activity(record)
    return {
        "session": session_id,
        "short": session_id[:8],
        "folder": os.path.basename(cwd.replace("\\", "/").rstrip("/")) or "不明",
        "cwd": cwd,
        "state": state,
        "detail": detail,
        "updated_at": os.path.getmtime(path),
    }


DETAIL_LEN = 60

# ツールごとに、何をしているかが分かる引数だけを取り出す。
TOOL_INPUT_KEY = {
    "Bash": "command", "PowerShell": "command",
    "Read": "file_path", "Edit": "file_path", "Write": "file_path",
    "NotebookEdit": "notebook_path",
    "Grep": "pattern", "Glob": "pattern",
    "WebSearch": "query", "WebFetch": "url",
}


def _tool_detail(name, tool_input):
    key = TOOL_INPUT_KEY.get(name)
    value = (tool_input or {}).get(key) if key else None
    if not value:
        return name
    if key == "file_path" or key == "notebook_path":
        value = os.path.basename(value)
    return f"{name}: {value}"[:DETAIL_LEN]


def _read_activity(record):
    """最後の記録から、いまの様子を推し量る。"""
    message = record.get("message")
    message = message if isinstance(message, dict) else {}
    blocks = [c for c in (message.get("content") or []) if isinstance(c, dict)]

    if record.get("type") == "user":
        texts = [c.get("content") for c in blocks if c.get("type") == "tool_result"]
        if texts:
            return "working", "ツール結果を確認中"
        text = message.get("content") if isinstance(message.get("content"), str) else None
        return "thinking", (text or "指示を受け取りました")[:DETAIL_LEN]

    tools = [c for c in blocks if c.get("type") == "tool_use"]
    if tools:
        tool = tools[0]
        return "working", _tool_detail(tool.get("name") or "", tool.get("input"))

    texts = [c.get("text") for c in blocks if c.get("type") == "text" and c.get("text")]
    if texts:
        return "reporting", texts[-1].strip().replace("\n", " ")[:DETAIL_LEN]
    return "reporting", "応答中"
