"""スキル一覧（skills.py）のテスト。"""
import json
import os
import sys
import tempfile
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import skills  # noqa: E402


def make_skill(root, name, front="", body="本文"):
    folder = os.path.join(root, name)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "SKILL.md"), "w", encoding="utf-8") as f:
        f.write(f"---\n{front}---\n{body}\n")


class DiscoverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.home = os.path.join(t, "home", ".claude")
        self.repo = os.path.join(t, "repo")
        self.cwd = os.path.join(self.repo, "packages", "web")
        os.makedirs(os.path.join(self.repo, ".git"))
        os.makedirs(self.cwd)
        self.saved = (skills.HOME_CLAUDE, skills.managed_dir)
        skills.HOME_CLAUDE = self.home
        skills.managed_dir = lambda: os.path.join(t, "managed")

    def tearDown(self):
        skills.HOME_CLAUDE, skills.managed_dir = self.saved
        self.tmp.cleanup()

    def invokes(self, **kw):
        return {s["invoke"]: s for s in skills.discover(self.cwd, **kw)}

    def test_sources_and_precedence(self):
        make_skill(os.path.join(self.home, "skills"), "deploy", "description: 個人の deploy\n")
        make_skill(os.path.join(self.repo, ".claude", "skills"), "deploy", "description: プロジェクトの deploy\n")
        make_skill(os.path.join(self.repo, ".claude", "skills"), "review",
                   "description: >\n  複数行の\n  説明\ndisable-model-invocation: true\n")
        make_skill(os.path.join(self.cwd, ".claude", "skills"), "lint", "name: lint\n")
        found = self.invokes()
        self.assertEqual(found["/deploy"]["source"], "personal")  # 個人 > プロジェクト
        self.assertEqual(found["/review"]["description"], "複数行の 説明")
        self.assertFalse(found["/review"]["model_invocable"])
        self.assertIn("/lint", found)  # 作業フォルダから repo ルートまで遡る

    def test_skill_beats_command_and_commands_use_colon_names(self):
        commands = os.path.join(self.repo, ".claude", "commands")
        os.makedirs(os.path.join(commands, "frontend"))
        for rel in ("review.md", os.path.join("frontend", "component.md")):
            with open(os.path.join(commands, rel), "w", encoding="utf-8") as f:
                f.write("---\ndescription: コマンド\n---\n")
        make_skill(os.path.join(self.repo, ".claude", "skills"), "review")
        found = self.invokes()
        self.assertEqual(found["/review"]["kind"], "skill")
        self.assertEqual(found["/frontend:component"]["kind"], "command")

    def test_added_dir_clash_is_namespaced(self):
        extra = os.path.join(self.tmp.name, "shared")
        make_skill(os.path.join(extra, ".claude", "skills"), "deploy")
        make_skill(os.path.join(extra, ".claude", "skills"), "only-here")
        make_skill(os.path.join(self.repo, ".claude", "skills"), "deploy")
        found = self.invokes(add_dirs=[extra])
        self.assertEqual(found["/deploy"]["source"], "project")
        self.assertEqual(found["/shared:deploy"]["source"], "added")
        self.assertIn("/only-here", found)

    def test_enabled_plugins_only(self):
        plugins = os.path.join(self.home, "plugins")
        on = os.path.join(plugins, "cache", "tools")
        off = os.path.join(plugins, "cache", "other")
        make_skill(os.path.join(on, "skills"), "fmt")
        make_skill(os.path.join(off, "skills"), "nope")
        os.makedirs(plugins, exist_ok=True)
        with open(os.path.join(plugins, "installed_plugins.json"), "w", encoding="utf-8") as f:
            json.dump({"version": 2, "plugins": {
                "tools@mk": [{"scope": "user", "installPath": on}],
                "other@mk": [{"scope": "user", "installPath": off}]}}, f)
        with open(os.path.join(self.home, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"enabledPlugins": {"tools@mk": True, "other@mk": False}}, f)
        found = self.invokes()
        self.assertIn("/tools:fmt", found)
        self.assertNotIn("/other:nope", found)

    def test_synced_yields_short_name(self):
        make_skill(os.path.join(self.home, "skills", "synced"), "notes")
        make_skill(os.path.join(self.home, "skills", "synced"), "pdf")
        make_skill(os.path.join(self.repo, ".claude", "skills"), "notes")
        found = self.invokes()
        self.assertEqual(found["/notes"]["source"], "project")
        self.assertEqual(found["/anthropic-skills:notes"]["source"], "synced")
        self.assertEqual(found["/pdf"]["source"], "synced")
        self.assertNotIn("/synced", found)

    def test_broken_frontmatter_still_lists_skill(self):
        folder = os.path.join(self.repo, ".claude", "skills", "raw")
        os.makedirs(folder)
        with open(os.path.join(folder, "SKILL.md"), "w", encoding="utf-8") as f:
            f.write("見出しだけ\n")
        self.assertEqual(self.invokes()["/raw"]["description"], "")


if __name__ == "__main__":
    unittest.main()
