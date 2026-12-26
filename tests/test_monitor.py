"""ハーネスの動作監視まわりのテスト。python -m unittest discover tests で動く。"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "hooks"))

import eventlog  # noqa: E402
import globalhooks  # noqa: E402
import officeconfig  # noqa: E402
import transcript  # noqa: E402
import update_state  # noqa: E402


class BuildUpdateTest(unittest.TestCase):
    def state_of(self, **data):
        return update_state.build_update(data)[0]

    def test_new_events_map_to_attention_states(self):
        self.assertEqual(self.state_of(hook_event_name="PermissionRequest", tool_name="Bash",
                                       tool_input={"command": "rm -rf x"}), "waiting")
        self.assertEqual(self.state_of(hook_event_name="PermissionDenied", tool_name="Bash",
                                       tool_input={}, reason="x"), "blocked")
        self.assertEqual(self.state_of(hook_event_name="PostToolUseFailure", tool_name="Bash",
                                       tool_input={}, error="Exit code 1"), "error")
        self.assertEqual(self.state_of(hook_event_name="StopFailure", error="rate_limit"), "error")
        self.assertEqual(self.state_of(hook_event_name="Notification",
                                       notification_type="permission_prompt", message="m"), "waiting")
        self.assertEqual(self.state_of(hook_event_name="SessionEnd", reason="other"), "offline")
        self.assertEqual(self.state_of(hook_event_name="PreCompact", trigger="auto"), "compacting")

    def test_interrupted_tool_is_not_an_error(self):
        self.assertEqual(self.state_of(hook_event_name="PostToolUseFailure", tool_name="Bash",
                                       tool_input={}, error="x", is_interrupt=True), "idle")

    def test_unrelated_notification_does_not_change_state(self):
        self.assertIsNone(self.state_of(hook_event_name="Notification",
                                        notification_type="auth_success", message="m"))
        self.assertIsNone(self.state_of(hook_event_name="PostModelSwitch"))


class EventLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "events.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_pairs_tool_start_and_end_for_duration(self):
        eventlog.append([
            eventlog.make_record(event="PreToolUse", source="office", agent="D",
                                 tool_use_id="t1", ts=100.0),
            eventlog.make_record(event="PostToolUse", source="office", agent="D",
                                 tool_use_id="t1", ts=102.5),
        ], path=self.path)
        events = eventlog.read_since(0, path=self.path)
        self.assertEqual(events[-1]["duration_ms"], 2500)

    def test_since_agent_and_limit(self):
        eventlog.append([eventlog.make_record(event="Stop", source="office", agent=a, ts=t)
                         for a, t in (("A", 1), ("B", 2), ("A", 3), ("A", 4))], path=self.path)
        events = eventlog.read_since(1500, agent="A", path=self.path)
        self.assertEqual([e["ts"] for e in events], [3000, 4000])
        self.assertEqual(len(eventlog.read_since(0, limit=1, path=self.path)), 1)

    def test_rotation_keeps_previous_file_readable(self):
        old = eventlog.MAX_BYTES
        eventlog.MAX_BYTES = 200
        try:
            for i in range(10):
                eventlog.append(eventlog.make_record(event="Stop", source="office", ts=i + 1),
                                path=self.path)
        finally:
            eventlog.MAX_BYTES = old
        self.assertTrue(os.path.exists(self.path[:-len(".jsonl")] + ".1.jsonl"))
        self.assertEqual(eventlog.read_since(0, path=self.path)[-1]["ts"], 10000)

    def test_summary_is_clipped(self):
        record = eventlog.make_record(event="UserPromptSubmit", source="office", summary="あ" * 500)
        self.assertEqual(len(record["summary"]), eventlog.SUMMARY_LEN)


def write_jsonl(path, records, mode="w"):
    with open(path, mode, encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


class TranscriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "s.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_latest_usage_skips_broken_and_sidechain_lines(self):
        write_jsonl(self.path, [
            {"type": "assistant", "message": {"model": "m1", "usage": {
                "input_tokens": 10, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 5}}},
            {"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 99999}}},
            {"type": "assistant", "message": {"content": []}},
        ])
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("{broken\n")
        self.assertEqual(transcript.context_usage(self.path), (1015, "m1"))

    def test_read_from_keeps_partial_line_and_restarts_when_truncated(self):
        write_jsonl(self.path, [{"type": "user", "message": {"content": "a"}}])
        with open(self.path, "a", encoding="utf-8") as f:
            f.write('{"type": "user"')
        records, offset = transcript.read_from(self.path, 0)
        self.assertEqual(len(records), 1)
        records, offset2 = transcript.read_from(self.path, offset)
        self.assertEqual((records, offset2), ([], offset))
        write_jsonl(self.path, [{"type": "user", "message": {"content": "b"}}])
        records, _ = transcript.read_from(self.path, offset + 1000)
        self.assertEqual(records[0]["message"]["content"], "b")

    def test_record_events(self):
        names = {}
        use = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "npm test"}}]}}
        self.assertEqual(transcript.record_events(use, names)[0]["summary"], "Bash: npm test")
        fail = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Exit code 1"}]}}
        self.assertEqual(transcript.record_events(fail, names)[0]["event"], "PostToolUseFailure")
        denied = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
             "content": "Permission to use Bash has been denied."}]}}
        self.assertEqual(transcript.record_events(denied, names)[0]["event"], "PermissionDenied")
        ok = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "done"}]}}
        self.assertEqual(transcript.record_events(ok, names)[0]["tool_name"], "Bash")
        compact = {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "auto"}}
        self.assertEqual(transcript.record_events(compact, names)[0]["event"], "PostCompact")
        self.assertEqual(transcript.context_limit("claude-opus-5-5[1m]", 200000), 1_000_000)


class SessionScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        import sessionscan
        self.scan = sessionscan
        import codexlog
        self.codexlog = codexlog
        self.saved = (sessionscan.PROJECTS_DIR, sessionscan.OFFSETS_PATH, sessionscan.HOOKED_DIR,
                      codexlog.SESSIONS_DIR)
        # 実機の ~/.codex/sessions を拾わないよう、Codex の置き場所も空のフォルダに向ける。
        codexlog.SESSIONS_DIR = os.path.join(self.tmp.name, "codex")
        sessionscan.PROJECTS_DIR = os.path.join(self.tmp.name, "projects")
        sessionscan.OFFSETS_PATH = os.path.join(self.tmp.name, "offsets.json")
        sessionscan.HOOKED_DIR = os.path.join(self.tmp.name, "hooked")
        sessionscan._TRACKERS.clear()
        sessionscan._LAST_SAVED.clear()
        os.makedirs(os.path.join(sessionscan.PROJECTS_DIR, "p"))
        self.log = os.path.join(sessionscan.PROJECTS_DIR, "p", "abc-123.jsonl")

    def tearDown(self):
        (self.scan.PROJECTS_DIR, self.scan.OFFSETS_PATH, self.scan.HOOKED_DIR,
         self.codexlog.SESSIONS_DIR) = self.saved
        self.tmp.cleanup()

    def test_failure_is_reported_once_and_marks_guest(self):
        write_jsonl(self.log, [{"type": "user", "cwd": "/w/app", "message": {"content": "テストして"}}])
        self.scan.scan_with_events()  # 初回は末尾から見張り始める（過去分も64KB以内なら読む）
        write_jsonl(self.log, [
            {"type": "assistant", "cwd": "/w/app", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "npm test"}}]}},
            {"type": "user", "cwd": "/w/app", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "Exit 1"}]}},
        ], mode="a")
        guests, events = self.scan.scan_with_events()
        self.assertEqual([e["event"] for e in events], ["PreToolUse", "PostToolUseFailure"])
        self.assertEqual(guests["abc-123"]["state"], "error")
        _, again = self.scan.scan_with_events()
        self.assertEqual(again, [])

    def test_pending_tool_becomes_waiting(self):
        write_jsonl(self.log, [{"type": "assistant", "cwd": "/w", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "rm x"}}]}}])
        now = time.time()
        self.scan.scan_with_events(now=now)
        guests, _ = self.scan.scan_with_events(now=now + self.scan.PENDING_SECONDS + 1)
        self.assertEqual(guests["abc-123"]["state"], "waiting")

    def test_hooked_session_uses_hook_state_and_skips_log_events(self):
        os.makedirs(self.scan.HOOKED_DIR)
        with open(os.path.join(self.scan.HOOKED_DIR, "abc-123.json"), "w", encoding="utf-8") as f:
            json.dump({"state": "waiting", "detail": "権限の確認待ち", "updated_at": time.time() + 10}, f)
        write_jsonl(self.log, [{"type": "user", "cwd": "/w", "message": {"content": "x"}}])
        guests, events = self.scan.scan_with_events()
        self.assertEqual(events, [])
        self.assertEqual(guests["abc-123"]["state"], "waiting")


class GlobalHooksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "settings.json")
        self.backup = os.path.join(self.tmp.name, "bak.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_enable_and_disable_keep_existing_entries(self):
        mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"model": "opus", "hooks": {"PreToolUse": [mine]}}, f)
        globalhooks.enable([("PreToolUse", "*"), ("Stop", None)], path=self.path, backup_path=self.backup)
        globalhooks.enable([("PreToolUse", "*"), ("Stop", None)], path=self.path, backup_path=self.backup)
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(len(data["hooks"]["PreToolUse"]), 2)  # 二重に足さない
        self.assertTrue(globalhooks.status(self.path)["enabled"])
        self.assertTrue(os.path.exists(self.backup))
        globalhooks.disable(path=self.path)
        with open(self.path, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data, {"model": "opus", "hooks": {"PreToolUse": [mine]}})

    def test_broken_settings_are_left_untouched(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{not json")
        with self.assertRaises(globalhooks.GlobalHooksError):
            globalhooks.enable([("Stop", None)], path=self.path, backup_path=self.backup)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")


class MonitorSettingsTest(unittest.TestCase):
    def test_defaults_and_validation(self):
        self.assertEqual(officeconfig.monitor_settings({})["stall_minutes"], 5)
        self.assertEqual(officeconfig._validate_monitor({"stall_minutes": 10})["stall_minutes"], 10)
        with self.assertRaises(officeconfig.ConfigError):
            officeconfig._validate_monitor({"stall_minutes": 0})
        with self.assertRaises(officeconfig.ConfigError):
            officeconfig._validate_monitor({"context_limit": "many"})


class HookProcessTest(unittest.TestCase):
    """フックを実際のプロセスとして呼び、管理外セッションで何も壊さないことを見る。"""

    def test_unrelated_session_without_global_flag_is_ignored(self):
        env = {**os.environ}
        env.pop("AI_MIERUKA_AGENT", None)
        result = subprocess.run(
            [sys.executable, os.path.join(BASE_DIR, "hooks", "update_state.py")],
            input=json.dumps({"hook_event_name": "Stop", "session_id": "nobody"}),
            capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
