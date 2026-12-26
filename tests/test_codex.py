"""Codex の会話ログの読み替え（codexlog.py）と、ロビーへの反映のテスト。"""
import datetime
import json
import os
import sys
import tempfile
import time
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import codexlog  # noqa: E402
import skills  # noqa: E402

SID = "0199a213-81c0-7800-8aa1-bbab2a035a53"


def rec(kind, payload):
    return {"timestamp": "2026-12-26T12:00:00.000Z", "type": kind, "payload": payload}


SAMPLE = [
    rec("session_meta", {"id": SID, "cwd": "/w/myapp", "originator": "codex_cli_rs"}),
    rec("turn_context", {"cwd": "/w/myapp", "model": "gpt-5.3-codex"}),
    rec("event_msg", {"type": "user_message", "message": "テストを直して"}),
    rec("response_item", {"type": "function_call", "name": "shell", "call_id": "c1",
                          "arguments": json.dumps({"command": ["bash", "-lc", "npm test"]})}),
    rec("response_item", {"type": "function_call_output", "call_id": "c1",
                          "output": json.dumps({"output": "1 failed", "metadata": {"exit_code": 1}})}),
    rec("response_item", {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c2",
                          "input": "*** Begin Patch\n*** Update File: src/app.py\n@@\n*** End Patch"}),
    rec("response_item", {"type": "custom_tool_call_output", "call_id": "c2",
                          "output": json.dumps({"output": "Success", "metadata": {"exit_code": 0}})}),
    rec("event_msg", {"type": "token_count", "info": {
        "last_token_usage": {"input_tokens": 54000, "cached_input_tokens": 50000},
        "model_context_window": 272000}}),
    rec("compacted", {"message": "要約"}),
    rec("event_msg", {"type": "task_complete", "last_agent_message": "直しました"}),
]


class RecordEventsTest(unittest.TestCase):
    def test_maps_to_claude_event_names(self):
        state = {}
        events = [e for r in SAMPLE for e in codexlog.record_events(r, state)]
        self.assertEqual([e["event"] for e in events], [
            "UserPromptSubmit", "PreToolUse", "PostToolUseFailure", "PreToolUse",
            "PostToolUse", "PostCompact", "Stop"])
        self.assertEqual(events[1]["summary"], "shell: npm test")
        self.assertEqual(events[3]["summary"], "apply_patch: app.py")
        self.assertEqual(state["cwd"], "/w/myapp")
        self.assertEqual(state["context"], {"tokens": 54000, "model": "gpt-5.3-codex", "limit": 272000})

    def test_denied_and_waiting(self):
        state = {"tool_names": {"c9": "shell"}}
        denied = rec("response_item", {"type": "function_call_output", "call_id": "c9",
                                       "output": "exec command rejected by user"})
        self.assertEqual(codexlog.record_events(denied, state)[0]["event"], "PermissionDenied")
        waiting = rec("event_msg", {"type": "exec_approval_request", "command": ["bash", "-lc", "rm -rf build"]})
        event = codexlog.record_events(waiting, state)[0]
        self.assertEqual(event["event"], "PermissionRequest")
        self.assertIn("rm -rf build", event["summary"])

    def test_output_mentioning_denied_later_is_not_denial(self):
        state = {"tool_names": {"c1": "shell"}}
        ok = rec("response_item", {"type": "function_call_output", "call_id": "c1",
                                   "output": json.dumps({"output": "x" * 300 + " access denied in log",
                                                         "metadata": {"exit_code": 0}})})
        self.assertEqual(codexlog.record_events(ok, state)[0]["event"], "PostToolUse")


class LobbyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        import sessionscan
        self.scan = sessionscan
        self.saved = (sessionscan.PROJECTS_DIR, sessionscan.OFFSETS_PATH, sessionscan.HOOKED_DIR,
                      codexlog.SESSIONS_DIR)
        sessionscan.PROJECTS_DIR = os.path.join(self.tmp.name, "projects")
        sessionscan.OFFSETS_PATH = os.path.join(self.tmp.name, "offsets.json")
        sessionscan.HOOKED_DIR = os.path.join(self.tmp.name, "hooked")
        codexlog.SESSIONS_DIR = os.path.join(self.tmp.name, "codex")
        sessionscan._TRACKERS.clear()
        sessionscan._LAST_SAVED.clear()
        day = datetime.date.today()
        folder = os.path.join(codexlog.SESSIONS_DIR, f"{day:%Y}", f"{day:%m}", f"{day:%d}")
        os.makedirs(folder)
        self.log = os.path.join(folder, f"rollout-{day:%Y-%m-%d}T12-00-00-{SID}.jsonl")

    def tearDown(self):
        (self.scan.PROJECTS_DIR, self.scan.OFFSETS_PATH, self.scan.HOOKED_DIR,
         codexlog.SESSIONS_DIR) = self.saved
        self.tmp.cleanup()

    def write(self, records, mode="w"):
        with open(self.log, mode, encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def test_codex_session_appears_with_error_and_events(self):
        self.write(SAMPLE[:3])
        self.scan.scan_with_events()
        self.write(SAMPLE[3:5], mode="a")
        guests, events = self.scan.scan_with_events()
        guest = guests[SID]
        self.assertEqual(guest["harness"], "codex")
        self.assertEqual(guest["folder"], "myapp")
        self.assertEqual(guest["state"], "error")
        self.assertEqual([e["event"] for e in events], ["PreToolUse", "PostToolUseFailure"])
        self.assertTrue(all(e["harness"] == "codex" for e in events))
        _, again = self.scan.scan_with_events()
        self.assertEqual(again, [])

    def test_waiting_for_approval(self):
        self.write(SAMPLE[:3] + [rec("event_msg", {"type": "exec_approval_request",
                                                   "command": ["bash", "-lc", "npm publish"]})])
        guests, _ = self.scan.scan_with_events(now=time.time())
        self.assertEqual(guests[SID]["state"], "waiting")


class CodexSkillsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.saved = (skills.HOME_CLAUDE, os.environ.get("CODEX_HOME"))
        skills.HOME_CLAUDE = os.path.join(t, "home", ".claude")
        os.environ["CODEX_HOME"] = os.path.join(t, "home", ".codex")
        self.repo = os.path.join(t, "repo")
        os.makedirs(os.path.join(self.repo, ".git"))

    def tearDown(self):
        skills.HOME_CLAUDE = self.saved[0]
        if self.saved[1] is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = self.saved[1]
        self.tmp.cleanup()

    def make(self, root, folder, name=None):
        os.makedirs(os.path.join(root, folder))
        with open(os.path.join(root, folder, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write(f"---\nname: {name or folder}\ndescription: {folder} の説明\n---\n")

    def test_locations_disabled_and_reads(self):
        home = os.path.dirname(skills.HOME_CLAUDE)
        self.make(os.path.join(self.repo, ".agents", "skills"), "deploy")
        self.make(os.path.join(home, ".agents", "skills"), "notes")
        self.make(os.path.join(home, ".codex", "skills", ".system"), "skill-creator")
        with open(os.path.join(home, ".codex", "config.toml"), "w", encoding="utf-8") as f:
            f.write('[[skills.config]]\nname = "notes"\nenabled = false\n')
        found = {s["invoke"]: s for s in skills.discover_codex(self.repo)}
        self.assertEqual(set(found), {"$deploy", "$notes", "$skill-creator"})
        self.assertFalse(found["$notes"]["enabled"])
        self.assertEqual(found["$skill-creator"]["source"], "system")
        events = [{"event": "PreToolUse", "summary": "shell: cat .agents/skills/deploy/SKILL.md"},
                  {"event": "PreToolUse", "summary": r"shell: Get-Content C:\r\.agents\skills\deploy\SKILL.md"}]
        self.assertEqual(skills.count_codex_skill_reads(events, list(found.values())), {"deploy": 2})


if __name__ == "__main__":
    unittest.main()


# 2026-12-26 に KAI の PC で見た新しい形（item_completed が正、exec の input は生のコマンド）。
HOST_SKILLS = """## Skills
### Skill roots
- `r0` = `~/.codex/skills/.system`
- `r1` = `~/.agents/skills`
### Available skills
- imagegen: Generate images (file: r0/imagegen/SKILL.md)
- deploy: 本番に出す (file: r1/deploy/SKILL.md)
"""

NEW_SAMPLE = [
    rec("session_meta", {"id": SID, "cwd": "/w/myapp", "originator": "codex_exec"}),
    rec("world_state", {"state": {"host_skills": {"body": HOST_SKILLS}}}),
    rec("turn_context", {"cwd": "/w/myapp", "model": "gpt-6-astra"}),
    rec("event_msg", {"type": "task_started", "model_context_window": 400000}),
    rec("event_msg", {"type": "item_completed", "item": {
        "type": "UserMessage", "content": [{"type": "text", "text": "exit 3 して"}]}}),
    rec("response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "call_A",
                          "input": "Get-Content ~/.agents/skills/deploy/SKILL.md"}),
    rec("response_item", {"type": "custom_tool_call_output", "call_id": "call_A",
                          "output": [{"type": "input_text", "text": "..."}]}),
    rec("event_msg", {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "item_1", "status": "completed", "exit_code": 0,
        "command": ["powershell.exe", "-Command", "Get-Content ~/.agents/skills/deploy/SKILL.md"],
        "duration": {"secs": 0, "nanos": 250000000}}}),
    rec("response_item", {"type": "custom_tool_call", "name": "exec", "call_id": "call_B",
                          "input": "exit 3"}),
    rec("event_msg", {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "item_2", "status": "failed", "exit_code": 3,
        "command": ["powershell.exe", "-Command", "exit 3"], "aggregated_output": ""}}),
    rec("event_msg", {"type": "item_completed", "item": {
        "type": "McpToolCall", "id": "item_3", "server": "notion", "tool": "search",
        "status": "completed", "result": {"isError": True, "structuredContent": {"error_code": "x"}}}}),
    rec("event_msg", {"type": "token_count", "info": None}),
    rec("token_usage_record", {"usage": {"input_tokens": 12000}}),
    rec("event_msg", {"type": "item_completed", "item": {"type": "ContextCompaction"}}),
    rec("compacted", {"message": "要約"}),
    rec("event_msg", {"type": "task_complete"}),
]


class NewFormatTest(unittest.TestCase):
    def test_item_completed_is_authoritative(self):
        state = {}
        events = [e for r in NEW_SAMPLE for e in codexlog.record_events(r, state)]
        self.assertEqual([e["event"] for e in events], [
            "UserPromptSubmit", "PreToolUse", "PostToolUse", "PreToolUse",
            "PostToolUseFailure", "PostToolUseFailure", "PostCompact", "Stop"])
        self.assertEqual(events[0]["summary"], "exit 3 して")
        self.assertEqual(events[1]["skill"], "deploy")
        self.assertEqual(events[2]["tool_use_id"], "call_A")
        self.assertEqual(events[2]["duration_ms"], 250)
        self.assertEqual(events[4]["tool_use_id"], "call_B")
        self.assertIn("終了コード 3", events[4]["summary"])
        self.assertEqual(state["model"], "gpt-6-astra")
        self.assertEqual(state["context"], {"tokens": 12000, "model": "gpt-6-astra", "limit": 400000})
        self.assertEqual([s["name"] for s in state["skills"]], ["imagegen", "deploy"])
        self.assertEqual(state["skills"][0]["source"], "system")

    def test_skill_reads_counted_from_event(self):
        state = {}
        events = [e for r in NEW_SAMPLE for e in codexlog.record_events(r, state)]
        found, missing = skills.merge_codex(state["skills"], [])
        self.assertEqual(skills.count_codex_skill_reads(events, found), {"deploy": 1})


class StartOffsetTest(unittest.TestCase):
    def test_new_session_read_from_start_old_from_tail(self):
        import sessionscan
        import transcript
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.jsonl")
            big = "x" * (transcript.TAIL_BYTES + 1000)
            def write(ts):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"timestamp": ts, "type": "user"}) + "\n")
                    f.write(json.dumps({"type": "attachment", "pad": big}) + "\n")
            now = datetime.datetime.fromtimestamp(sessionscan.STARTED_AT + 5, datetime.timezone.utc)
            write(now.isoformat().replace("+00:00", "Z"))
            self.assertEqual(sessionscan._start_offset(path), 0)
            write("2026-01-01T00:00:00.000Z")
            self.assertGreater(sessionscan._start_offset(path), 0)


class ExecSummaryTest(unittest.TestCase):
    def test_js_wrapper_and_plain(self):
        self.assertEqual(codexlog.exec_summary('const r = await tools.exec_command({cmd: "exit 3", workdir: "."});\ntext(r)'),
                         "exec: exit 3")
        self.assertEqual(codexlog.exec_summary("text(await tools.exec_command(args))"), "exec")
        self.assertEqual(codexlog.exec_summary("npm test"), "exec: npm test")
