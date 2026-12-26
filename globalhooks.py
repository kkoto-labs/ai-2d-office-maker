#!/usr/bin/env python3
"""ユーザー全体の Claude Code 設定（~/.claude/settings.json）に監視用フックを足し外しする。

オフィスの外で開いたターミナルやデスクトップアプリのセッションは、ふだんは
会話ログから様子を推し量るしかなく、権限の確認待ちは確実には分からない。
全体設定にフックを足すと、それらのセッションもフックで見えるようになる。

全セッションの挙動に関わる設定なので、既定では何もしない。設定画面のスイッチで
ONにしたときだけ書き込み、OFFにするとオフィスが足した項目だけを取り除く。
他の項目（自分で書いたフックや設定）には触れない。
"""
import json
import os
import shutil
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
BACKUP_PATH = os.path.join(BASE_DIR, "state", "settings.json.bak")
FLAG = "--office-monitor"

# Codex も同じ形（イベント → matcher → handler）のフックを ~/.codex/hooks.json で持つ。
# https://learn.chatgpt.com/docs/hooks （2026-12-26確認）。ただし Codex は、書き足した
# フックを人が /hooks で確認して「信頼」するまで動かさない。
CODEX_HOOKS_PATH = os.path.join(
    os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"), "hooks.json")
CODEX_BACKUP_PATH = os.path.join(BASE_DIR, "state", "codex-hooks.json.bak")
CODEX_EVENTS = [
    ("SessionStart", None), ("SessionEnd", None), ("UserPromptSubmit", None),
    ("PreToolUse", "*"), ("PostToolUse", "*"), ("PermissionRequest", "*"),
    ("Stop", None), ("Interrupt", None), ("SubagentStart", None), ("SubagentStop", None),
    ("PreCompact", None), ("PostCompact", None),
]


class GlobalHooksError(Exception):
    pass


def hook_command(harness="claude"):
    script = os.path.join(BASE_DIR, "hooks", "update_state.py").replace("\\", "/")
    extra = " --codex" if harness == "codex" else ""
    return f'"{sys.executable}" "{script}" {FLAG}{extra}'


def _is_ours(group):
    hooks = group.get("hooks") if isinstance(group, dict) else None
    return isinstance(hooks, list) and any(
        isinstance(h, dict) and FLAG in str(h.get("command", "")) and "update_state.py" in str(h.get("command", ""))
        for h in hooks)


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        # 壊れた設定を上書きすると取り返しがつかないので、触らずに止める。
        raise GlobalHooksError(f"{path} を読めません: {e}") from e
    if not isinstance(data, dict):
        raise GlobalHooksError(f"{path} の形式が想定と違います。")
    return data


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def status(path=SETTINGS_PATH):
    """全体フックが入っているか。読めない場合は error を添える。"""
    try:
        data = _load(path)
    except GlobalHooksError as e:
        return {"enabled": False, "error": str(e), "path": path}
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    enabled = any(_is_ours(g) for groups in hooks.values() if isinstance(groups, list) for g in groups)
    return {"enabled": enabled, "path": path}


def enable(events, path=SETTINGS_PATH, backup_path=BACKUP_PATH, harness="claude"):
    """events（(イベント名, matcher) の並び）ぶんのフックを足す。既にあれば入れ直す。"""
    data = _load(path)
    if os.path.exists(path):
        os.makedirs(os.path.dirname(backup_path), exist_ok=True)
        shutil.copyfile(path, backup_path)
    hooks = _strip(data.get("hooks"))
    command = hook_command(harness)
    for event, matcher in events:
        group = {"hooks": [{"type": "command", "command": command}]}
        if matcher:
            group["matcher"] = matcher
        hooks.setdefault(event, []).append(group)
    data["hooks"] = hooks
    _write(path, data)
    return status(path)


def disable(path=SETTINGS_PATH):
    """オフィスが足したフックだけを取り除く。"""
    data = _load(path)
    if "hooks" not in data:
        return status(path)
    hooks = _strip(data.get("hooks"))
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    _write(path, data)
    return status(path)


def _strip(hooks):
    """hooks からオフィスの項目を除いた写しを返す。空になったイベントは消す。"""
    if not isinstance(hooks, dict):
        return {}
    result = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            result[event] = groups
            continue
        kept = [g for g in groups if not _is_ours(g)]
        if kept:
            result[event] = kept
    return result
