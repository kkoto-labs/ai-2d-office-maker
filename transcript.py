#!/usr/bin/env python3
"""Claude Code の会話ログ（~/.claude/projects/**/<セッションID>.jsonl）を読む小道具。

会話ログの形式は公開された仕様ではない。読み方をここに閉じ込めておけば、
形式が変わったときに直す場所が1つで済む。知らない記録は黙って読み飛ばす。

使い道は2つ。
- フックから: 直近のコンテキスト使用量を知る（フックの入力には使用量が無い）
- sessionscan から: 管理外のセッションで何が起きたかをイベントに読み替える
"""
import json
import os

# 末尾から読む量。1件の記録が数KBあるので、これだけあれば直近の数件は入る。
TAIL_BYTES = 64 * 1024
# 差分読み込みで1回に読む上限。久しぶりに見るセッションで数MBを一度に読まない。
MAX_CHUNK = 1024 * 1024


def read_tail(path, size=TAIL_BYTES):
    """末尾 size バイトを行に分けて返す（先頭の切れた行は捨てる）。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            total = f.tell()
            f.seek(max(0, total - size))
            chunk = f.read()
    except OSError:
        return []
    lines = chunk.split(b"\n")
    if total > size:
        lines = lines[1:]
    return _decode(lines)


def read_from(path, offset):
    """offset から末尾までの完全な行と、次に読む位置を返す。

    書きかけの最終行は読まずに残し、次回に回す。ファイルが縮んでいたら
    （作り直された等）先頭から読み直す。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], offset
    if offset > size:
        offset = 0
    if offset == size:
        return [], offset
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read(MAX_CHUNK)
    except OSError:
        return [], offset
    end = chunk.rfind(b"\n")
    if end < 0:
        return [], offset
    complete = chunk[: end + 1]
    return _decode(complete.split(b"\n")), offset + len(complete)


def _decode(lines):
    records = []
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _message(record):
    message = record.get("message")
    return message if isinstance(message, dict) else {}


def usage_tokens(record):
    """assistant の記録1件から、その時点のコンテキスト量（トークン）を求める。"""
    if record.get("type") != "assistant":
        return None
    usage = _message(record).get("usage")
    if not isinstance(usage, dict):
        return None
    total = 0
    found = False
    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        value = usage.get(key)
        if isinstance(value, (int, float)):
            total += int(value)
            found = True
    return total if found else None


def latest_usage(records):
    """記録の並びから、最後のコンテキスト量とモデル名を返す。無ければ (None, None)。"""
    for record in reversed(records):
        if record.get("isSidechain"):
            # サブエージェントの会話は親のコンテキストに数えない。
            continue
        tokens = usage_tokens(record)
        if tokens is not None:
            return tokens, _message(record).get("model")
    return None, None


def context_usage(path):
    """会話ログの末尾から (トークン数, モデル名) を求める。"""
    if not path:
        return None, None
    return latest_usage(read_tail(path))


def context_limit(model, default_limit, tokens=None):
    """モデルのコンテキスト上限。

    100万トークンで使っていても、会話ログのモデル名には [1m] が付かない
    （2026-12-26 KAIのPCで確認）。名前に付いているとき、または使用量が既定の
    上限を超えたときは100万とみなす。
    """
    if model and "[1m]" in str(model):
        return 1_000_000
    if tokens and tokens > default_limit:
        return 1_000_000
    return default_limit


# --- 会話ログの記録をイベントに読み替える -------------------------------------

TOOL_INPUT_KEY = {
    "Bash": "command", "PowerShell": "command",
    "Read": "file_path", "Edit": "file_path", "Write": "file_path",
    "NotebookEdit": "notebook_path",
    "Grep": "pattern", "Glob": "pattern",
    "WebSearch": "query", "WebFetch": "url",
    "Agent": "description", "Task": "description",
    "Skill": "skill",
}

# 権限による拒否のとき、tool_result の本文に現れる言い回し。
DENIED_MARKERS = (
    "permission to use", "was blocked", "denied", "not allowed",
    "doesn't want to proceed", "rejected",
)


def tool_summary(name, tool_input):
    key = TOOL_INPUT_KEY.get(name)
    value = (tool_input or {}).get(key) if key else None
    if not value:
        return name or ""
    if key in ("file_path", "notebook_path"):
        value = os.path.basename(str(value))
    return f"{name}: {value}"


def _result_text(block):
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content
                        if isinstance(c, dict) and c.get("type") == "text")
    return ""


def is_denial(text):
    lower = (text or "").lower()
    return any(marker in lower for marker in DENIED_MARKERS)


def record_events(record, tool_names):
    """記録1件を、フックと同じ名前のイベントの並びに読み替える。

    戻り値は dict のリスト（eventlog.make_record に渡すキーワード）。
    tool_names は tool_use_id → ツール名 の対応で、呼び出し側が持ち回す
    （結果の記録にはツール名が書かれていないため）。
    """
    kind = record.get("type")
    message = _message(record)
    content = message.get("content")
    blocks = [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []
    sub = {"agent_type": "subagent"} if record.get("isSidechain") else {}
    events = []

    if kind == "system" and record.get("subtype") == "compact_boundary":
        meta = record.get("compactMetadata") or {}
        events.append({"event": "PostCompact", "summary": "会話を圧縮しました",
                       "extra": meta.get("trigger")})
        return events

    if kind == "user":
        if isinstance(content, str) and not record.get("isMeta"):
            events.append({"event": "UserPromptSubmit", "summary": content, **sub})
        for block in blocks:
            if block.get("type") == "text" and not record.get("isMeta") and not sub:
                events.append({"event": "UserPromptSubmit", "summary": block.get("text", "")})
            if block.get("type") != "tool_result":
                continue
            tool_use_id = block.get("tool_use_id")
            name = tool_names.get(tool_use_id, "")
            text = _result_text(block)
            if block.get("is_error"):
                event = "PermissionDenied" if is_denial(text) else "PostToolUseFailure"
                label = "拒否" if event == "PermissionDenied" else "失敗"
                events.append({"event": event, "tool_name": name, "tool_use_id": tool_use_id,
                               "summary": f"{name} {label}", "extra": text, **sub})
            else:
                events.append({"event": "PostToolUse", "tool_name": name,
                               "tool_use_id": tool_use_id, "summary": f"{name} 完了", **sub})
        return events

    if kind == "assistant":
        for block in blocks:
            if block.get("type") != "tool_use":
                continue
            name = block.get("name") or ""
            tool_names[block.get("id")] = name
            events.append({"event": "PreToolUse", "tool_name": name,
                           "tool_use_id": block.get("id"),
                           "summary": tool_summary(name, block.get("input")), **sub})
        if not events and message.get("stop_reason") == "end_turn" and not sub:
            texts = [c.get("text") for c in blocks if c.get("type") == "text" and c.get("text")]
            events.append({"event": "Stop", "summary": (texts[-1] if texts else "応答しました")})
    return events


# --- 実際に渡されたスキルの一覧 ----------------------------------------------
# Claude Code は起動時に、モデルへ渡したスキルの一覧を会話ログに残す
# （type=attachment, attachment.type=skill_listing, names=[...]）。2026-12-26 KAIのPCで確認。
# isInitial=true が全量、false は説明が変わったスキルの差分（追加・更新のみ、削除は無い）。
# ファイルを探して組み立てるより確かで、組み込みや claude.ai 同期のスキルも漏れない。

_LISTING_CACHE = {}


def apply_skill_listing(record, names):
    """記録が skill_listing なら names（順序付きの dict: 名前 → True）を更新して True を返す。"""
    if record.get("type") != "attachment" or record.get("isSidechain"):
        return False
    attachment = record.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "skill_listing":
        return False
    listed = [n for n in attachment.get("names") or [] if isinstance(n, str)]
    if attachment.get("isInitial", True):
        names.clear()
    for name in listed:
        names[name] = True
    return True


def skill_listing(path):
    """会話ログ全体から、いま Claude に渡っているスキル名の一覧を返す。無ければ None。

    ログは数MBになるので、skill_listing を含む行だけを JSON として読む。
    更新時刻とサイズが同じなら前回の結果を使う。
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime, stat.st_size)
    cached = _LISTING_CACHE.get(path)
    if cached and cached[0] == key:
        return cached[1]
    names = {}
    found = False
    try:
        with open(path, "rb") as f:
            for line in f:
                if b'"skill_listing"' not in line:
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(record, dict) and apply_skill_listing(record, names):
                    found = True
    except OSError:
        return None
    result = list(names) if found else None
    _LISTING_CACHE[path] = (key, result)
    return result


def first_timestamp(path):
    """会話ログの最初の記録の時刻（秒）。新しく始まったセッションかを見分けるのに使う。"""
    from datetime import datetime
    try:
        with open(path, "rb") as f:
            for _ in range(20):
                line = f.readline()
                if not line:
                    break
                try:
                    record = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                value = record.get("timestamp") if isinstance(record, dict) else None
                if isinstance(value, str):
                    try:
                        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        continue
    except OSError:
        pass
    return None


def find_session_file(session_id, projects_dir=None):
    """セッションIDから会話ログのパスを探す（~/.claude/projects/*/<ID>.jsonl）。"""
    projects_dir = projects_dir or os.path.join(os.path.expanduser("~"), ".claude", "projects")
    try:
        projects = os.listdir(projects_dir)
    except OSError:
        return None
    for project in projects:
        path = os.path.join(projects_dir, project, f"{session_id}.jsonl")
        if os.path.isfile(path):
            return path
    return None
