#!/usr/bin/env python3
"""Codex CLI の会話ログ（~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl）を読む小道具。

Claude Code と同じく、Codex も1セッションを1つの jsonl に書き続ける。1行は
{"timestamp", "type", "payload"} の形で、type は session_meta / turn_context /
response_item / event_msg / compacted など。公開された仕様ではないので、
読み方はここに閉じ込め、知らない記録は黙って読み飛ばす。

読み替えた結果は Claude 側と同じイベント名（PreToolUse など）にそろえるので、
タイムラインと要対応バーは Claude と Codex を区別せずに並べられる。
"""
import json
import os
import re

CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
SESSIONS_DIR = os.path.join(CODEX_HOME, "sessions")

# rollout-2026-12-26T21-04-05-<uuid>.jsonl の <uuid> がセッションID
ROLLOUT_RE = re.compile(r"^rollout-.*?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")

# 拒否されたときに出力へ現れる言い回し（承認を断った・サンドボックスに止められた）
DENIED_MARKERS = ("rejected by user", "user denied", "was denied", "not approved", "declined by user")

# 人の承認を待っていることを示す event_msg
WAITING_EVENTS = {"exec_approval_request", "apply_patch_approval_request",
                  "request_user_input", "elicitation_request"}


def session_id_of(filename):
    match = ROLLOUT_RE.match(filename)
    return match.group(1) if match else None


def iter_recent_files(now, window_seconds, sessions_dir=None):
    """最近更新された rollout ファイルを (セッションID, パス) で返す。

    日付のフォルダが増え続けるので、全部は歩かず直近3日分のフォルダだけを見る。
    """
    import datetime as _dt

    sessions_dir = sessions_dir or SESSIONS_DIR
    today = _dt.date.fromtimestamp(now)
    for days in range(3):
        day = today - _dt.timedelta(days=days)
        folder = os.path.join(sessions_dir, f"{day:%Y}", f"{day:%m}", f"{day:%d}")
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            session_id = session_id_of(name)
            if not session_id:
                continue
            path = os.path.join(folder, name)
            try:
                if now - os.path.getmtime(path) > window_seconds:
                    continue
            except OSError:
                continue
            yield session_id, path


SETUP_TYPES = ("session_meta", "turn_context", "world_state")


def read_head(path, limit=8):
    """先頭の数行（session_meta / turn_context）を読む。cwd とモデルはここにある。"""
    records = []
    try:
        with open(path, encoding="utf-8") as f:
            for _ in range(limit):
                line = f.readline()
                if not line:
                    break
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except (OSError, UnicodeDecodeError):
        pass
    return records


def _payload(record):
    payload = record.get("payload")
    return payload if isinstance(payload, dict) else {}


def _parse_arguments(value):
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {"input": value}
        except ValueError:
            return {"input": value}
    return {}


def tool_summary(name, args):
    """ツール呼び出しを1行の説明にする。shell はコマンドを、apply_patch は対象ファイルを出す。"""
    command = args.get("command") or args.get("cmd")
    if isinstance(command, list):
        # ["bash", "-lc", "npm test"] のような形。最後が実際のコマンド。
        command = command[-1] if command and command[0] in ("bash", "sh", "zsh", "powershell", "pwsh", "cmd") else " ".join(map(str, command))
    if command:
        return f"{name}: {command}"
    patch = args.get("input") if name == "apply_patch" else None
    if isinstance(patch, str):
        files = re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", patch, re.M)
        if files:
            return f"{name}: {', '.join(os.path.basename(f) for f in files[:3])}"
    for key in ("path", "file_path", "query", "url", "skill", "name"):
        if args.get(key):
            return f"{name}: {args[key]}"
    return name


def _output_failed(output):
    """関数の出力から (失敗したか, 拒否か, 本文) を読む。"""
    text = output
    exit_code = None
    if isinstance(output, str):
        try:
            parsed = json.loads(output)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            text = parsed.get("output") or ""
            meta = parsed.get("metadata") or {}
            exit_code = meta.get("exit_code") if isinstance(meta, dict) else None
        else:
            match = re.search(r"(?:Exit code|exit_code)[:\s]+(-?\d+)", output)
            if match:
                exit_code = int(match.group(1))
    elif isinstance(output, dict):
        text = output.get("output") or output.get("content") or ""
        exit_code = (output.get("metadata") or {}).get("exit_code")
    text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    # 拒否の言い回しは出力の先頭にだけ見る。コマンドの出力に同じ語が混じることがあるため。
    head = text[:200].lower()
    denied = any(m in head for m in DENIED_MARKERS)
    failed = exit_code not in (0, None) or denied
    return failed, denied, text


def record_events(record, state):
    """記録1件を Claude 側と同じイベント名に読み替える。

    state はセッションごとの持ち回り（call_id → ツール名、モデル、cwd、使用量）。
    """
    kind = record.get("type")
    payload = _payload(record)
    ptype = payload.get("type")
    events = []

    if kind == "session_meta":
        state["cwd"] = payload.get("cwd") or state.get("cwd")
        return events
    if kind == "turn_context":
        state["cwd"] = payload.get("cwd") or state.get("cwd")
        state["model"] = payload.get("model") or state.get("model")
        return events
    if kind == "compacted":
        # 圧縮は item_completed の ContextCompaction でも届く。二重に数えないよう、
        # そちらが来るセッションではこちらを使わない。
        if not state.get("seen_items"):
            events.append({"event": "PostCompact", "summary": "会話を圧縮しました"})
        return events

    if kind == "response_item":
        if ptype in ("function_call", "custom_tool_call", "local_shell_call"):
            name = payload.get("name") or ("shell" if ptype == "local_shell_call" else "tool")
            args = _parse_arguments(payload.get("arguments") if ptype == "function_call"
                                    else payload.get("input") if ptype == "custom_tool_call"
                                    else payload.get("action"))
            if ptype == "custom_tool_call" and isinstance(payload.get("input"), str):
                args = {"input": payload.get("input")}
            call_id = payload.get("call_id") or payload.get("id")
            state.setdefault("tool_names", {})[call_id] = name
            summary = tool_summary(name, args)
            if name == "exec" and isinstance(payload.get("input"), str):
                # exec の input は JSON ではなく実行するコマンドそのもの（2026-12 の Codex）。
                summary = exec_summary(payload["input"])
                # 結果は item_completed の CommandExecution に来るが、call_id では結べない。
                # 呼んだ順に結果が返るものとして、順番で対にする。
                state.setdefault("pending_exec", []).append(call_id)
            event = {"event": "PreToolUse", "tool_name": name, "tool_use_id": call_id,
                     "summary": summary}
            # Codex はスキルを使うとき、その SKILL.md をコマンドで読む。どのスキルかを控える。
            raw = payload.get("input") if isinstance(payload.get("input"), str) else json.dumps(args, ensure_ascii=False)
            match = SKILL_READ_RE.search(raw or "")
            if match:
                event["skill"] = match.group(1)
            events.append(event)
        elif ptype in ("function_call_output", "custom_tool_call_output"):
            call_id = payload.get("call_id")
            name = state.get("tool_names", {}).get(call_id, "tool")
            if name == "exec":
                # 成否と終了コードは CommandExecution の記録のほうにある。
                return events
            failed, denied, text = _output_failed(payload.get("output"))
            if denied:
                events.append({"event": "PermissionDenied", "tool_name": name, "tool_use_id": call_id,
                               "summary": f"{name} 拒否", "extra": text})
            elif failed:
                events.append({"event": "PostToolUseFailure", "tool_name": name, "tool_use_id": call_id,
                               "summary": f"{name} 失敗", "extra": text})
            else:
                events.append({"event": "PostToolUse", "tool_name": name, "tool_use_id": call_id,
                               "summary": f"{name} 完了"})
        return events

    if kind == "world_state":
        st = payload.get("state") or {}
        model = (st.get("model") or {}).get("model") if isinstance(st.get("model"), dict) else None
        state["model"] = model or state.get("model")
        local = ((st.get("environments") or {}).get("environments") or {}).get("local") or {}
        state["cwd"] = state.get("cwd") or local.get("cwd")
        body = (st.get("host_skills") or {}).get("body")
        if isinstance(body, str):
            state["skills"] = parse_host_skills(body)
        return events

    if kind == "token_usage_record":
        usage = payload.get("usage") or {}
        tokens = usage.get("input_tokens")
        if isinstance(tokens, (int, float)):
            state["context"] = {"tokens": int(tokens), "model": state.get("model"),
                                "limit": state.get("context_window")}
        return events

    if kind == "event_msg" and ptype == "item_completed":
        state["seen_items"] = True
        return _item_events(payload, state)

    if kind == "event_msg":
        if ptype == "task_started" and payload.get("model_context_window"):
            state["context_window"] = payload.get("model_context_window")
        if ptype == "user_message":
            message = payload.get("message") or ""
            if message:
                events.append({"event": "UserPromptSubmit", "summary": message})
        elif ptype == "task_complete":
            events.append({"event": "Stop", "summary": payload.get("last_agent_message") or "応答しました"})
        elif ptype == "turn_aborted":
            events.append({"event": "Interrupt", "summary": "中断されました",
                           "extra": payload.get("reason")})
        elif ptype in WAITING_EVENTS:
            command = payload.get("command")
            args = {"command": command} if command else {}
            events.append({"event": "PermissionRequest", "tool_name": "shell" if command else ptype,
                           "summary": f"承認待ち: {tool_summary('shell', args) if command else ptype}",
                           "extra": payload.get("reason")})
        elif ptype == "error":
            events.append({"event": "StopFailure", "summary": "エラーで停止",
                           "extra": payload.get("message")})
        elif ptype in ("context_compacted",):
            events.append({"event": "PostCompact", "summary": "会話を圧縮しました"})
        elif ptype == "token_count":
            info = payload.get("info") or {}
            last = info.get("last_token_usage") or {}
            tokens = last.get("input_tokens")
            if info.get("model_context_window"):
                state["context_window"] = info.get("model_context_window")
            if isinstance(tokens, (int, float)):
                state["context"] = {"tokens": int(tokens), "model": state.get("model"),
                                    "limit": state.get("context_window")}
    return events


EXEC_ARG_RE = re.compile(r"""\b(?:cmd|command)\s*[:=]\s*(?:\[[^\]]*?,\s*)?(["'`])((?:\\.|(?!\1).)*)\1""", re.S)


def exec_summary(raw):
    """exec の input から、実行するコマンドを1行で取り出す。

    2026-12 の Codex は input に tools.exec_command({cmd: "..."}) を呼ぶ JS を書くことがある。
    その引数が読めればコマンドを、読めなければ「exec」とだけ出す（結果の記録でコマンドが分かる）。
    素のコマンドが書かれているときはそのまま使う。
    """
    text = str(raw or "")
    match = EXEC_ARG_RE.search(text)
    if match:
        command = match.group(2).replace('\\"', '"').replace("\\n", " ")
        return f"exec: {_first_line(command)}"
    if re.search(r"\btools\.|\bawait\b|=>|\bfunction\b", text):
        return "exec"
    return f"exec: {_first_line(text)}"


def _first_line(text):
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _duration_ms(value):
    if isinstance(value, dict):
        return int(value.get("secs", 0) * 1000 + value.get("nanos", 0) / 1_000_000)
    return None


def _item_events(payload, state):
    """item_completed（2026-12 の Codex が1つの動作ごとに書く完了の記録）を読み替える。"""
    item = payload.get("item") if isinstance(payload.get("item"), dict) else {}
    itype = item.get("type")
    status = item.get("status")
    events = []

    if itype == "UserMessage":
        texts = [c.get("text", "") for c in item.get("content") or [] if isinstance(c, dict)]
        text = " ".join(t for t in texts if t)
        if text:
            events.append({"event": "UserPromptSubmit", "summary": text})
    elif itype == "CommandExecution":
        command = item.get("command")
        if isinstance(command, list) and command:
            command = command[-1]
        parsed = item.get("parsed_cmd")
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict) and parsed[0].get("cmd"):
            command = parsed[0]["cmd"]
        pending = state.get("pending_exec") or []
        call_id = pending.pop(0) if pending else item.get("id")
        exit_code = item.get("exit_code")
        failed = status == "failed" or exit_code not in (0, None)
        summary = f"exec: {_first_line(command)}"
        if failed:
            summary += f"（終了コード {exit_code}）" if exit_code is not None else "（失敗）"
        events.append({"event": "PostToolUseFailure" if failed else "PostToolUse",
                       "tool_name": "exec", "tool_use_id": call_id, "summary": summary,
                       "duration_ms": _duration_ms(item.get("duration")),
                       "extra": item.get("aggregated_output") if failed else None})
    elif itype == "McpToolCall":
        name = f"{item.get('server', 'mcp')}.{item.get('tool', '')}"
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        failed = status == "failed" or bool(result.get("isError"))
        error = (result.get("structuredContent") or {}).get("error_code") if isinstance(result.get("structuredContent"), dict) else None
        events.append({"event": "PostToolUseFailure" if failed else "PostToolUse",
                       "tool_name": name, "tool_use_id": item.get("id"),
                       "summary": f"{name} {'失敗' if failed else '完了'}",
                       "duration_ms": _duration_ms(item.get("duration")), "extra": error})
    elif itype == "FileChange":
        files = list((item.get("changes") or {}).keys()) if isinstance(item.get("changes"), dict) else []
        names = ", ".join(os.path.basename(f) for f in files[:3])
        failed = status == "failed"
        events.append({"event": "PostToolUseFailure" if failed else "PostToolUse",
                       "tool_name": "FileChange", "tool_use_id": item.get("id"),
                       "summary": f"ファイル変更: {names}" if names else "ファイル変更"})
    elif itype == "Extension":
        kind = item.get("kind") or "extension"
        events.append({"event": "PostToolUse", "tool_name": kind, "tool_use_id": item.get("id"),
                       "summary": f"{kind}: {item.get('query') or ''}".strip()})
    elif itype == "ContextCompaction":
        events.append({"event": "PostCompact", "summary": "会話を圧縮しました"})
    return events


SKILL_READ_RE = re.compile(r"[/\\\\]([^/\\\\\s\"'`]+)[/\\\\]SKILL\.md", re.I)
SKILL_ROOT_RE = re.compile(r"^- `(r\d+)` = `(.+?)`\s*$")
SKILL_LINE_RE = re.compile(r"^- (\S+?): (.*)\(file: (r\d+)/(.+?)\)\s*$")


def parse_host_skills(body):
    """world_state の host_skills.body（Markdown）から、Codex に渡ったスキルの一覧を読む。

    「### Skill roots」に rN = パス、「### Available skills」に
    「- 名前: 説明 (file: rN/相対パス/SKILL.md)」が並ぶ。
    """
    roots = {}
    found = []
    for line in body.splitlines():
        line = line.rstrip()
        match = SKILL_ROOT_RE.match(line)
        if match:
            roots[match.group(1)] = match.group(2)
            continue
        match = SKILL_LINE_RE.match(line)
        if match:
            name, description, root, rel = match.groups()
            root_path = roots.get(root, root)
            found.append({
                "name": name,
                "description": description.strip(),
                "root": root_path,
                "path": f"{root_path}/{rel}",
                "folder": rel.replace("\\", "/").rsplit("/", 2)[-2] if "/" in rel else name,
                "source": codex_skill_source(root_path),
            })
    return found


def codex_skill_source(root_path):
    path = root_path.replace("\\", "/")
    if "/.system" in path:
        return "system"
    if "/plugins/" in path:
        return "plugin"
    if "/.agents/" in path and path.startswith("~"):
        return "personal"
    if "/.agents/" in path:
        return "project"
    return "personal"
