#!/usr/bin/env python3
"""あるセッションの Claude が認識しているスキルを、ファイルから組み立てる。

Claude Code はセッションの中でしか読み込み済みのスキルを教えてくれない（/skills）。
外から見るために、Claude Code と同じ場所を同じ順で探す。
読み込み元と優先順位は https://code.claude.com/docs/en/skills （2026-12-12確認）に合わせている。

- 組織（managed）: 管理用設定フォルダの .claude/skills
- 個人: ~/.claude/skills（claude.ai から同期されたものは ~/.claude/skills/synced）
- プロジェクト: 作業フォルダから repo のルートまでの各 .claude/skills
- 追加フォルダ: --add-dir で渡したフォルダの .claude/skills
- プラグイン: 有効なプラグインの skills/（/プラグイン名:スキル名 で呼ぶ）
- 旧来のコマンド: .claude/commands/*.md（同名のスキルがあればスキルが勝つ）

同名のときは 組織 > 個人 > プロジェクト。追加フォルダの同名は /<フォルダ名>:<スキル名>。
Claude Code に組み込みのスキル（/doctor など）はファイルが無いので出せない。
サブフォルダに入れ子になったスキルは、そのフォルダを触ったときに初めて読まれるので数えない。
"""
import json
import os
import sys

HOME_CLAUDE = os.path.join(os.path.expanduser("~"), ".claude")

SOURCE_LABEL = {
    "managed": "組織",
    "personal": "個人",
    "synced": "claude.ai 同期",
    "project": "プロジェクト",
    "added": "追加フォルダ",
    "plugin": "プラグイン",
}


def managed_dir():
    if sys.platform.startswith("win"):
        return os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "ClaudeCode")
    if sys.platform == "darwin":
        return "/Library/Application Support/ClaudeCode"
    return "/etc/claude-code"


# --- SKILL.md の先頭（frontmatter）-------------------------------------------

def read_frontmatter(path):
    """先頭の --- で囲まれた部分から、一覧に要る値だけを読む。

    依存を増やさないため YAML ライブラリは使わず、1行の「キー: 値」と、
    「キー: >」「キー: |」で始まる複数行の値だけを扱う。読めなければ空。
    """
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(16 * 1024)
    except (OSError, UnicodeDecodeError):
        return {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    key = None
    block = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if key and (line.startswith(" ") or line.startswith("\t") or not line.strip()):
            block.append(line.strip())
            continue
        if key:
            fields[key] = " ".join(b for b in block if b)
            key, block = None, []
        if ":" not in line or line.startswith(" "):
            continue
        name, _, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if value in (">", "|", ">-", "|-"):
            key, block = name, []
            continue
        fields[name] = _unquote(value)
    if key:
        fields[key] = " ".join(b for b in block if b)
    return fields


def _unquote(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _flag(value, default):
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("true", "yes", "1")


def _entry(name, invoke, path, source, kind, fields, origin=""):
    return {
        "name": name,
        "invoke": invoke,
        "description": (fields.get("description") or fields.get("when_to_use") or "")[:300],
        "source": source,
        "source_label": SOURCE_LABEL.get(source, source),
        "kind": kind,  # "skill" / "command"
        "path": path,
        "origin": origin,
        # Claude が自分の判断で使えるか（false なら /名前 で呼んだときだけ）
        "model_invocable": not _flag(fields.get("disable-model-invocation"), False),
        "user_invocable": _flag(fields.get("user-invocable"), True),
    }


# --- 探す ---------------------------------------------------------------------

def _skills_in(skills_dir, source, origin=""):
    """skills_dir/<名前>/SKILL.md を集める。"""
    found = []
    try:
        names = sorted(os.listdir(skills_dir))
    except OSError:
        return found
    for name in names:
        path = os.path.join(skills_dir, name, "SKILL.md")
        if not os.path.isfile(path):
            continue
        fields = read_frontmatter(path)
        found.append(_entry(name, f"/{name}", path, source, "skill", fields, origin))
    return found


def _commands_in(commands_dir, source, origin=""):
    """旧来の .claude/commands/**.md。サブフォルダは コロン区切りの名前になる。"""
    found = []
    if not os.path.isdir(commands_dir):
        return found
    for root, dirs, files in os.walk(commands_dir):
        dirs.sort()
        for filename in sorted(files):
            if not filename.endswith(".md"):
                continue
            path = os.path.join(root, filename)
            rel = os.path.relpath(path, commands_dir)[: -len(".md")]
            name = rel.replace(os.sep, ":").replace("/", ":")
            fields = read_frontmatter(path)
            found.append(_entry(name, f"/{name}", path, source, "command", fields, origin))
    return found


def project_dirs(cwd):
    """作業フォルダから repo のルート（.git のあるフォルダ）までを、近い順に返す。"""
    dirs = []
    current = os.path.abspath(cwd)
    while True:
        dirs.append(current)
        if os.path.exists(os.path.join(current, ".git")):
            break
        parent = os.path.dirname(current)
        if parent == current:
            # repo の外で動いているときは作業フォルダだけを見る。
            return dirs[:1]
        current = parent
    return dirs


def _settings_files(cwd):
    files = [os.path.join(HOME_CLAUDE, "settings.json")]
    if cwd:
        root = project_dirs(cwd)[-1]
        files += [os.path.join(root, ".claude", "settings.json"),
                  os.path.join(root, ".claude", "settings.local.json")]
    return files


def enabled_plugins(cwd):
    """settings の enabledPlugins を重ねて、有効なプラグイン名（name@marketplace）を返す。

    どこにも書かれていなければ None（= インストール済みはすべて有効とみなす）。
    """
    merged = None
    for path in _settings_files(cwd):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        value = data.get("enabledPlugins") if isinstance(data, dict) else None
        if isinstance(value, dict):
            merged = merged or {}
            merged.update(value)
    if merged is None:
        return None
    return {k for k, v in merged.items() if v}


def installed_plugins(plugins_dir=None):
    """installed_plugins.json から (プラグインID, インストール先) を返す。

    形式は公開仕様ではないので、知っている2通り（plugins が dict か list か）だけを読み、
    それ以外は空として扱う。
    """
    plugins_dir = plugins_dir or os.path.join(HOME_CLAUDE, "plugins")
    try:
        with open(os.path.join(plugins_dir, "installed_plugins.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    plugins = data.get("plugins") if isinstance(data, dict) else None
    result = []
    if isinstance(plugins, dict):
        for plugin_id, installs in plugins.items():
            installs = installs if isinstance(installs, list) else [installs]
            for install in installs:
                if isinstance(install, dict) and install.get("installPath"):
                    result.append((plugin_id, install["installPath"]))
                    break
    elif isinstance(plugins, list):
        for install in plugins:
            if isinstance(install, dict) and install.get("installPath"):
                result.append((install.get("id") or install.get("name") or "", install["installPath"]))
    return result


def discover(cwd, add_dirs=(), plugins_dir=None):
    """cwd で動くセッションが認識しているスキルを、呼び出し名の順に返す。"""
    by_name = {}
    ordered = []

    def offer(entry, namespace_on_clash=None):
        name = entry["invoke"]
        current = by_name.get(name)
        if current is None:
            by_name[name] = entry
            ordered.append(entry)
            return
        # 同名のスキルとコマンドならスキルが勝つ。
        if current["kind"] == "command" and entry["kind"] == "skill":
            ordered[ordered.index(current)] = entry
            by_name[name] = entry
            return
        if namespace_on_clash:
            renamed = {**entry, "invoke": f"/{namespace_on_clash}:{entry['name']}"}
            if renamed["invoke"] not in by_name:
                by_name[renamed["invoke"]] = renamed
                ordered.append(renamed)
        # それ以外は先に見つかった（優先度の高い）ほうが残る。

    managed = os.path.join(managed_dir(), ".claude")
    for entry in _skills_in(os.path.join(managed, "skills"), "managed"):
        offer(entry)

    personal = HOME_CLAUDE
    for entry in _skills_in(os.path.join(personal, "skills"), "personal"):
        if entry["name"] != "synced":
            offer(entry)

    if cwd:
        for directory in project_dirs(cwd):
            for entry in _skills_in(os.path.join(directory, ".claude", "skills"), "project",
                                    origin=directory):
                offer(entry)

    for directory in add_dirs or ():
        label = os.path.basename(os.path.normpath(directory))
        for entry in _skills_in(os.path.join(directory, ".claude", "skills"), "added",
                                origin=directory):
            offer(entry, namespace_on_clash=label)

    enabled = enabled_plugins(cwd)
    for plugin_id, install_path in installed_plugins(plugins_dir):
        if enabled is not None and plugin_id not in enabled:
            continue
        plugin_name = plugin_id.split("@", 1)[0]
        for entry in _skills_in(os.path.join(install_path, "skills"), "plugin", origin=plugin_id):
            entry["invoke"] = f"/{plugin_name}:{entry['name']}"
            offer(entry)

    for entry in _commands_in(os.path.join(personal, "commands"), "personal"):
        offer(entry)
    if cwd:
        for directory in project_dirs(cwd):
            for entry in _commands_in(os.path.join(directory, ".claude", "commands"), "project",
                                      origin=directory):
                offer(entry)
    for directory in add_dirs or ():
        for entry in _commands_in(os.path.join(directory, ".claude", "commands"), "added",
                                  origin=directory):
            offer(entry)

    # 同期スキルは手元のスキルやコマンドに名前を譲り、そのときは /anthropic-skills:名前 になる。
    # 置き場所は synced/<ID>/<名前>/SKILL.md と1段深い（2026-12-26 KAIのPCで確認）。
    # 古い形の synced/<名前>/SKILL.md も読む。
    synced_root = os.path.join(personal, "skills", "synced")
    synced = _skills_in(synced_root, "synced")
    try:
        groups = sorted(os.listdir(synced_root))
    except OSError:
        groups = []
    for group in groups:
        synced += _skills_in(os.path.join(synced_root, group), "synced")
    for entry in synced:
        offer(entry, namespace_on_clash="anthropic-skills")

    return sorted(ordered, key=lambda e: e["invoke"])


# --- Codex --------------------------------------------------------------------
# 読み込み元は https://learn.chatgpt.com/docs/build-skills （2026-12-26確認）。
# 作業フォルダから repo ルートまでの .agents/skills、個人の ~/.agents/skills、
# 管理者の /etc/codex/skills、Codex に同梱のスキル（~/.codex/skills/.system）。
# 同名でも統合されず両方が並ぶ。呼び出しは $名前。

CODEX_SOURCE_LABEL = {
    "plugin": "プラグイン",
    "project": "プロジェクト（.agents）",
    "personal": "個人（~/.agents）",
    "legacy": "個人（~/.codex・旧）",
    "admin": "管理者",
    "system": "Codex同梱",
}


def _codex_home():
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.dirname(HOME_CLAUDE), ".codex")


def codex_disabled(codex_home=None):
    """~/.codex/config.toml の [[skills.config]] で enabled = false のもの（名前とパス）。"""
    path = os.path.join(codex_home or _codex_home(), "config.toml")
    entries = _skills_config_entries(path)
    names, paths = set(), set()
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("enabled", True):
            continue
        if entry.get("name"):
            names.add(entry["name"])
        if entry.get("path"):
            paths.add(os.path.normcase(os.path.abspath(entry["path"])))
    return names, paths


def _skills_config_entries(path):
    """config.toml の [[skills.config]] の並びを読む。

    tomllib は Python 3.11 から。3.10 でも動くよう、無ければこの表だけを
    「キー = 値」の行で読む（文字列と true/false だけ扱えれば足りる）。
    """
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib is not None:
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except Exception:
            return []
        entries = (data.get("skills") or {}).get("config") if isinstance(data, dict) else None
        return entries if isinstance(entries, list) else []

    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    entries, current = [], None
    for raw in lines:
        line = raw.split("#", 1)[0].strip() if not raw.strip().startswith(("name", "path")) else raw.strip()
        if line.startswith("["):
            current = {} if line.replace(" ", "") == "[[skills.config]]" else None
            if current is not None:
                entries.append(current)
            continue
        if current is None or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if value in ("true", "false"):
            current[key] = value == "true"
        elif len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            current[key] = value[1:-1].replace("\\\\", "\\") if value[0] == '"' else value[1:-1]
    return entries


def discover_codex(cwd):
    """cwd で動く Codex のセッションが認識しているスキル。"""
    home = os.path.dirname(HOME_CLAUDE)
    found = []

    def add(skills_dir, source, origin=""):
        for entry in _skills_in(skills_dir, source, origin):
            fields = read_frontmatter(entry["path"])
            name = fields.get("name") or entry["name"]
            entry.update({"name": name, "invoke": f"${name}",
                          "source_label": CODEX_SOURCE_LABEL.get(source, source),
                          "folder": os.path.basename(os.path.dirname(entry["path"]))})
            found.append(entry)

    if cwd:
        for directory in project_dirs(cwd):
            add(os.path.join(directory, ".agents", "skills"), "project", origin=directory)
    add(os.path.join(home, ".agents", "skills"), "personal")
    add(os.path.join(_codex_home(), "skills"), "legacy")
    add(os.path.join(_codex_home(), "skills", ".system"), "system")
    if not sys.platform.startswith("win"):
        add("/etc/codex/skills", "admin")

    names, paths = codex_disabled()
    for entry in found:
        entry["enabled"] = not (entry["name"] in names
                                or os.path.normcase(os.path.abspath(entry["path"])) in paths)
    return sorted(found, key=lambda e: e["invoke"])


def count_codex_skill_reads(events, skills_found):
    """Codex はスキルを使うとき SKILL.md をシェルで読む。その読み取りを使用回数として数える。"""
    used = {}
    for event in events:
        if event.get("event") != "PreToolUse":
            continue
        if event.get("skill"):
            for skill in skills_found:
                if event["skill"] in (skill.get("folder"), skill["name"], skill["name"].split(":")[-1]):
                    used[skill["name"]] = used.get(skill["name"], 0) + 1
                    break
            continue
        summary = (event.get("summary") or "").replace("\\", "/")
        if "SKILL.md" not in summary:
            continue
        for skill in skills_found:
            if f"/{skill.get('folder', skill['name'])}/SKILL.md" in summary:
                used[skill["name"]] = used.get(skill["name"], 0) + 1
    return used


# --- 会話ログの一覧と突き合わせる ----------------------------------------------

def _guess_source(name):
    if name.startswith("anthropic-skills:"):
        return "synced"
    if ":" in name:
        return "plugin"
    return "builtin"


SOURCE_LABEL["builtin"] = "組み込み・その他"


def merge_claude(loaded_names, disk):
    """会話ログの「実際に渡された一覧」を正として、ファイルから分かる説明や出どころを添える。

    戻り値は (渡されたスキル, ファイルはあるのに渡されていないスキル)。
    """
    by_name = {}
    for entry in disk:
        by_name.setdefault(entry["invoke"].lstrip("/"), entry)
        if entry["source"] == "synced":
            by_name.setdefault(f"anthropic-skills:{entry['name']}", entry)
    loaded = []
    for name in loaded_names:
        entry = by_name.get(name)
        if entry:
            loaded.append({**entry, "invoke": f"/{name}", "loaded": True})
        else:
            source = _guess_source(name)
            loaded.append({"name": name.split(":")[-1], "invoke": f"/{name}", "description": "",
                           "source": source, "source_label": SOURCE_LABEL[source], "kind": "skill",
                           "path": "", "origin": "", "model_invocable": True,
                           "user_invocable": True, "loaded": True})
    loaded_keys = set(loaded_names)
    used_entries = {id(by_name[n]) for n in loaded_names if n in by_name}
    missing = [e for e in disk if e["kind"] == "skill" and id(e) not in used_entries
               and e["invoke"].lstrip("/") not in loaded_keys]
    return loaded, missing


def merge_codex(loaded, disk):
    """Codex に渡った一覧（world_state）を正として、ファイルにあるのに渡っていないものを分ける。"""
    names = {s["name"] for s in loaded}
    result = [{"name": s["name"], "invoke": f"${s['name']}", "description": s.get("description", ""),
               "source": s.get("source", "personal"),
               "source_label": CODEX_SOURCE_LABEL.get(s.get("source"), "プラグイン" if s.get("source") == "plugin" else s.get("source")),
               "kind": "skill", "path": s.get("path", ""), "folder": s.get("folder"),
               "model_invocable": True, "loaded": True}
              for s in loaded]
    missing = [e for e in disk if e["name"] not in names]
    return result, missing
