#!/usr/bin/env python3
"""Claude Codeのフックから呼ばれ、エージェントの状態を state/agents.json に書き込む。
サブエージェントが並行実行されると、このスクリプトが同時に複数プロセスで動く
（例: coder/testerが同時にツールを使う）。そのため read-modify-write を
ファイルロックで直列化し、一時ファイル名もプロセスごとに一意にしている。"""
import json
import os
import re
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(BASE_DIR, "state", "agents.json")
LOCK_PATH = STATE_PATH + ".lock"

# フックはリポジトリ外の作業ディレクトリから起動されうるため、
# 共有ヘルパーを import できるようリポジトリルートを明示的に通す。
sys.path.insert(0, BASE_DIR)
from statefile import load_state, state_lock, write_state  # noqa: E402
import eventlog  # noqa: E402
import transcript  # noqa: E402

# ~/.claude/settings.json に足した全体フック（任意）から呼ばれたときの目印。
# オフィスのセッションは --settings のフックでも呼ばれるので、二重に数えない。
GLOBAL_FLAG = "--office-monitor"
HOOKED_DIR = os.path.join(BASE_DIR, "state", "hooked_sessions")
DEFAULT_CONTEXT_LIMIT = 200_000

# 設定が読めなくてもフックは落とさない。ここで例外を投げると、
# セッション中のあらゆるツール実行が巻き添えで失敗するため。
FALLBACK_META = {"name": "不明", "dept": "未設定", "role": ""}


def load_registry():
    try:
        import officeconfig
        cfg = officeconfig.load()
        return {a["id"]: {"name": a["name"], "dept": a["dept"], "role": a["role"]}
                for a in cfg.get("agents", [])}
    except Exception:
        return {}


AGENT_REGISTRY = load_registry()
SESSION_DIR = os.path.join(BASE_DIR, "state", "sessions")

MAX_LOG = 30


def agent_from_session(session_id):
    """記録済みのセッションIDから、どのキャラのものかを引く。

    server.py はキャラごとのセッションIDを state/sessions/<ID>.txt に控えている。
    環境変数が届かない経路（サブエージェントなど）でも、ここから本人が分かる。
    """
    if not session_id:
        return None
    try:
        names = os.listdir(SESSION_DIR)
    except OSError:
        return None
    for filename in names:
        if not filename.endswith(".txt"):
            continue
        try:
            with open(os.path.join(SESSION_DIR, filename), encoding="utf-8") as f:
                if f.read().strip() == session_id:
                    return filename[:-len(".txt")]
        except OSError:
            continue
    return None


def resolve_agent(data):
    """このフックがどのキャラのものかを決める。無関係なら None。

    以前は分からないときに先頭のキャラへ書き込んでいた。そのため、この
    リポジトリで手元の claude を開いただけで、秘書が勝手に働いているように
    見えていた。誰か分からないものは、誰でもないものとして扱う。
    """
    agent_id = os.environ.get("AI_MIERUKA_AGENT")
    if not agent_id:
        agent_id = agent_from_session(data.get("session_id"))
    if not agent_id:
        return None
    return agent_id


def load_stdin():
    try:
        raw = sys.stdin.read()
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


# 他部署への相談は、claude を子プロセスとして起動するBashコマンドで行う。
# 宛先は AI_MIERUKA_AGENT で渡しているので、そこから相手を読み取る。
CONSULT_RE = re.compile(r"AI_MIERUKA_AGENT=([A-Za-z0-9_-]+)\s+\S*claude\b")


def consult_target(command):
    """相談コマンドなら宛先の表示名を返す。違えば None。

    コマンド文には if 分岐の両側が入るので、同じIDが2回現れる。宛先は
    1つなので最初の1件だけを見る。
    """
    match = CONSULT_RE.search(command or "")
    if not match:
        return None
    agent_id = match.group(1)
    return AGENT_REGISTRY.get(agent_id, {}).get("name", agent_id)


# ツールを「何をしている様子か」に束ねる。画面の動きはこの分類で決まる。
# ツール名そのままだと種類が多すぎて、見た目を作り分けられない。
ACTIVITY_BY_TOOL = {
    "Edit": "edit", "Write": "edit", "NotebookEdit": "edit",
    "Read": "read", "Grep": "read", "Glob": "read",
    "Bash": "run", "PowerShell": "run",
    "WebFetch": "web", "WebSearch": "web",
    "Agent": "delegate", "Task": "delegate",
}


def tool_activity(tool_name, tool_input):
    if tool_name == "Bash" and consult_target((tool_input or {}).get("command")):
        return "consult"
    return ACTIVITY_BY_TOOL.get(tool_name, "think")


def tool_detail(tool_name, tool_input):
    ti = tool_input or {}
    if tool_name == "Bash":
        command = ti.get("command") or ""
        # 生のコマンドを出しても、社内の誰と話しているのかは読み取れない。
        target = consult_target(command)
        return f"{target}に相談中" if target else command[:40]
    if tool_name in ("Read", "Edit", "Write", "NotebookEdit"):
        fp = ti.get("file_path") or ti.get("notebook_path") or ""
        return os.path.basename(fp)
    if tool_name in ("Agent", "Task"):
        return ti.get("description") or "サブエージェント起動"
    if tool_name == "Grep":
        return ti.get("pattern") or ""
    if tool_name == "WebSearch":
        return ti.get("query") or ""
    if tool_name == "WebFetch":
        return ti.get("url") or ""
    if tool_name == "TodoWrite":
        return "タスク更新"
    return tool_name or ""


NOTIFICATION_LABEL = {
    "permission_prompt": "権限の確認待ち",
    "idle_prompt": "入力待ち",
    "agent_needs_input": "入力待ち",
    "elicitation_dialog": "入力待ち（MCP）",
    "elicitation_url_dialog": "入力待ち（MCP）",
}


def build_update(data):
    """フックの入力から (状態, 説明, 動き) を決める。状態を変えないイベントは None。"""
    event = data.get("hook_event_name", "")
    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input", {})
    prompt = data.get("prompt", "")

    if event == "SessionStart":
        return "idle", "出社しました", "rest"
    if event == "SessionEnd":
        return "offline", "退勤しました", "rest"
    if event == "UserPromptSubmit":
        return "thinking", f"社長の指示を検討中: {prompt[:30]}", "think"
    # 他部署への相談は、ツール名を頭に付けず状態も分ける。
    # 「Bash: ...」では、社内で誰と話しているのかが画面から読めない。
    consulting = consult_target(tool_input.get("command")) if tool_name == "Bash" else None

    if event == "PreToolUse":
        if consulting:
            return "consulting", f"{consulting}に相談中", "consult"
        return ("working", f"{tool_name}: {tool_detail(tool_name, tool_input)}",
                tool_activity(tool_name, tool_input))
    if event == "PostToolUse":
        if consulting:
            return "working", f"{consulting}から回答を受領", "consult"
        return "working", f"{tool_name} 完了", tool_activity(tool_name, tool_input)
    if event == "PostToolUseFailure":
        if data.get("is_interrupt"):
            return "idle", f"{tool_name} を中断しました", "rest"
        return "error", f"{tool_name} 失敗: {first_line(data.get('error'))}", "error"
    if event == "PermissionRequest":
        return "waiting", f"権限の確認待ち: {tool_name}: {tool_detail(tool_name, tool_input)}", "wait"
    if event == "PermissionDenied":
        return "blocked", f"拒否されました: {tool_name}: {tool_detail(tool_name, tool_input)}", "blocked"
    if event == "Notification":
        label = NOTIFICATION_LABEL.get(data.get("notification_type"))
        if label:
            return "waiting", f"{label}: {data.get('message', '')}"[:80], "wait"
        return None, None, None
    if event == "StopFailure":
        return "error", f"APIエラーで停止: {data.get('error', '')}", "error"
    if event == "Interrupt":
        return "idle", "中断されました", "rest"
    if event == "PreCompact":
        return "compacting", f"会話を整理中（{data.get('trigger', '')}）", "compact"
    if event == "PostCompact":
        return "working", "会話の整理が終わりました", "think"
    if event == "Stop":
        return "reporting", "社長へ報告中", "report"
    if event == "SubagentStart":
        return "working", f"部下({data.get('agent_type', '?')})に作業を依頼", "delegate"
    if event == "SubagentStop":
        return "working", f"部下({data.get('agent_type', '?')})から報告を受領", "delegate"
    return None, None, None


def first_line(text):
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()[:60]
    return ""


def event_record(data, agent_id, source):
    """フックの入力を eventlog の1行にする。"""
    event = data.get("hook_event_name", "")
    tool_name = data.get("tool_name") or None
    tool_input = data.get("tool_input") or {}
    _, detail, _ = build_update(data)
    summary = detail
    if tool_name and event in ("PreToolUse", "PermissionRequest", "PermissionDenied"):
        summary = transcript.tool_summary(tool_name, tool_input)
    extra = (data.get("error") or data.get("reason") or data.get("trigger")
             or data.get("message") or data.get("error_details"))
    if event == "PostModelSwitch":
        summary = f"モデル切替: {data.get('from_model', '?')} → {data.get('to_model', '?')}"
        extra = data.get("source")
    if event == "UserPromptSubmit":
        summary = data.get("prompt", "")
    if event == "Stop":
        summary = data.get("last_assistant_message") or "応答しました"
    return eventlog.make_record(
        event=event, source=source, agent=agent_id, session_id=data.get("session_id"),
        tool_name=tool_name, tool_use_id=data.get("tool_use_id"),
        summary=summary or event, extra=extra,
        agent_type=data.get("agent_type"), subagent_id=data.get("agent_id"),
        notification_type=data.get("notification_type"),
        duration_ms=data.get("duration_ms"),
    )


def note_hooked_session(data, state, detail):
    """全体フックで見えた管理外セッションの最新状態を控える。

    sessionscan はこれがあるセッションを「フックで見えている」とみなし、
    会話ログからの推定をやめてこちらの状態を使う。
    """
    session_id = data.get("session_id")
    if not session_id or not all(c.isalnum() or c == "-" for c in session_id):
        return
    try:
        os.makedirs(HOOKED_DIR, exist_ok=True)
        path = os.path.join(HOOKED_DIR, f"{session_id}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"state": state, "detail": detail,
                       "updated_at": datetime.now().timestamp()}, f, ensure_ascii=False)
    except OSError:
        pass


def context_settings():
    try:
        import officeconfig
        monitor = officeconfig.monitor_settings(officeconfig.load())
        return int(monitor.get("context_limit") or DEFAULT_CONTEXT_LIMIT)
    except Exception:
        return DEFAULT_CONTEXT_LIMIT


def main():
    data = load_stdin()
    from_global = GLOBAL_FLAG in sys.argv[1:]
    harness = "codex" if "--codex" in sys.argv[1:] else "claude"
    agent_id = resolve_agent(data)
    event = data.get("hook_event_name", "")
    state, detail, activity = build_update(data)

    if from_global:
        if agent_id is not None:
            # オフィスのセッション。--settings のフックが同じイベントを書くので何もしない。
            return
        # 管理外のセッション。キャラは無いので、時系列とロビーの状態だけを残す。
        record = event_record(data, None, "hook")
        if harness == "codex":
            record["harness"] = "codex"
        eventlog.append(record)
        if state is not None:
            note_hooked_session(data, state, detail)
        return

    if agent_id is None:
        # このオフィスと関係のないセッション。誰の状態も書き換えない。
        return

    eventlog.append(event_record(data, agent_id, "office"))

    # コンテキスト量は会話ログにしか無い。読むのは区切りの良いときだけにする。
    usage = None
    if event in ("Stop", "PostToolUse", "PostCompact", "SessionStart"):
        tokens, model = transcript.context_usage(data.get("transcript_path"))
        if tokens is not None:
            usage = {"tokens": tokens, "model": model,
                     "limit": transcript.context_limit(model, context_settings(), tokens)}

    if state is None and usage is None and event != "PostModelSwitch":
        return

    meta = AGENT_REGISTRY.get(agent_id, FALLBACK_META)
    with state_lock(LOCK_PATH):
        store = load_state(STATE_PATH)

        agents = store.setdefault("agents", {})
        now = datetime.now()
        agent = agents.setdefault(agent_id, {**meta, "log": []})
        agent.update(meta)
        if usage is not None:
            agent["context"] = usage
        if event == "PostModelSwitch" and data.get("to_model"):
            agent["model"] = data.get("to_model")
        if event == "PreCompact":
            agent["compactions"] = agent.get("compactions", 0) + 1

        if state is not None:
            agent["state"] = state
            agent["detail"] = detail
            agent["activity"] = activity
            agent["updated_at"] = now.timestamp()
            if event == "PreToolUse":
                agent["current_tool"] = data.get("tool_name", "")
            elif event in ("PostToolUse", "PostToolUseFailure", "Stop", "StopFailure",
                           "Interrupt", "SessionEnd"):
                agent["current_tool"] = ""

            active = agent.setdefault("active_subagents", [])
            if event == "SubagentStart":
                active.append({"id": data.get("agent_id", ""), "type": data.get("agent_type", "agent")})
            elif event == "SubagentStop":
                stopped_id = data.get("agent_id", "")
                agent["active_subagents"] = [a for a in active if a.get("id") != stopped_id]
            elif event in ("Stop", "StopFailure", "Interrupt", "SessionEnd"):
                # 親が止まったら部下も残らない。Stop の前に SubagentStop が来ない経路の取りこぼし対策。
                agent["active_subagents"] = []

            log = agent.setdefault("log", [])
            log.append({"time": now.strftime("%H:%M:%S"), "state": state, "detail": detail})
            del log[:-MAX_LOG]

        write_state(STATE_PATH, store)


if __name__ == "__main__":
    main()
