import json
import os
from unittest import mock

from test_brief import Base, run_cli
from baton import codex_host, hooks


class CodexHostTest(Base):
    def setUp(self):
        super().setUp()
        self.home = self.root / "profile"
        self.profile = mock.patch.dict(os.environ, HOME=str(self.root), CODEX_HOME=str(self.home))
        self.profile.start()

    def tearDown(self):
        self.profile.stop()
        super().tearDown()

    def test_global_and_all(self):
        self.home.mkdir()
        override = self.home / "AGENTS.override.md"
        override.write_text("Keep this.\n")
        for assistant in ("codex", "all"):
            for command in ("hooks", "rules", "skill"):
                code, _, err = run_cli([command, "--assistant", assistant, "--write"])
                self.assertEqual(code, 0, err)
        self.assertTrue(override.read_text().startswith("Keep this."))
        self.assertEqual(override.read_text().count("<!-- baton:rules start -->"), 1)
        self.assertFalse((self.home / "AGENTS.md").exists())
        skill = self.root / ".agents/skills/baton-handoff/SKILL.md"
        self.assertIn("snap --assistant codex", skill.read_text())
        self.assertEqual(json.loads((self.home / "hooks.json").read_text()), hooks.codex_snippet())
        self.assertEqual(codex_host.check_codex_installation()["hooks_missing"], [])

    def test_project_only(self):
        project = self.project()
        path = project / ".codex/hooks.json"
        path.parent.mkdir()
        original = '{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"other"}]}]}}'
        path.write_text(original)
        for command in ("hooks", "rules", "skill"):
            args = [command, "--assistant", "codex", "--project", str(project)]
            self.assertEqual(run_cli(args)[0], 0)
            for _ in range(2):
                code, _, err = run_cli([*args, "--write"])
                self.assertEqual(code, 0, err)
        self.assertFalse(self.home.exists())
        self.assertEqual((path.parent / "hooks.json.baton-backup").read_text(), original)
        groups = json.loads(path.read_text())["hooks"]
        self.assertEqual(len(groups["Stop"]), 2)
        self.assertEqual(groups["Stop"][0]["hooks"][0]["command"], "other")
        for event in ("SessionStart", "Stop", "PreCompact", "PostCompact"):
            self.assertIn("--assistant codex", groups[event][-1]["hooks"][0]["command"])
        report = codex_host.check_codex_installation(project)
        self.assertTrue(report["rules_installed"])
        self.assertTrue(report["skill_installed"])
        self.assertFalse(report["hooks_missing"])
        self.assertFalse(codex_host.check_codex_installation()["skill_installed"])

    def test_bad_hooks_preserved(self):
        self.home.mkdir()
        path = self.home / "hooks.json"
        path.write_text("{bad")
        self.assertEqual(run_cli(["hooks", "--assistant", "codex", "--write"])[0], 1)
        self.assertEqual(path.read_text(), "{bad")
        self.assertTrue(codex_host.check_codex_installation()["errors"])

    def test_setup_preview_preflight_and_repeat(self):
        self.assertEqual(run_cli(["codex-setup"])[0], 0)
        self.assertFalse(self.home.exists())
        args = ["codex-setup", "--write"]
        with mock.patch.object(codex_host, "writable_directory", side_effect=[True, False]):
            self.assertEqual(run_cli(args)[0], 1)
        self.assertFalse(self.home.exists())
        self.home.mkdir()
        config = self.home / "hooks.json"
        config.write_text("{bad")
        self.assertEqual(run_cli(args)[0], 1)
        self.assertFalse(codex_host.rules_path().exists())
        self.assertFalse(codex_host.skill_path().exists())
        config.write_text('{"preserve":true}')
        for _ in range(2):
            self.assertEqual(run_cli(args)[0], 0)
        self.assertTrue(json.loads(config.read_text())["preserve"])
        self.assertEqual(len(json.loads(config.read_text())["hooks"]["Stop"]), 1)
        self.assertEqual(codex_host.rules_path().read_text().count("<!-- baton:rules start -->"), 1)

    def test_setup_verifies_only_selected_scope(self):
        self.home.mkdir()
        (self.home / "hooks.json").write_text("{broken")
        project = self.project()
        args = ["codex-setup", "--project", str(project), "--write"]
        self.assertEqual(run_cli(args)[0], 0)
        self.assertTrue(codex_host.check_codex_installation(project)["errors"])
        self.assertFalse(codex_host.check_codex_installation(project, selected_only=True)["errors"])
