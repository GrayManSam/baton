import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import brief, cli, hooks  # noqa: E402
from test_brief import Base, run_cli  # noqa: E402

EXISTING = {
    "model": "x",
    "hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "notify-send done"}]}],
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "guard.sh"}]}],
    },
    "permissions": {"allow": ["Bash(ls:*)"]},
    "zzz": 1,
}


class HooksTest(Base):
    def settings(self):
        return self.root / "claude" / "settings.json"

    def test_print_lists_the_hook_events(self):
        code, out, _ = run_cli(["hooks"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(list(data["hooks"]), ["SessionStart", "UserPromptSubmit", "Stop", "PreCompact", "PostCompact"])
        self.assertFalse(self.settings().exists(), "printing never writes")

    def test_write_into_missing_file(self):
        code, _, _ = run_cli(["hooks", "--write"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.settings().read_text()), hooks.snippet())
        self.assertFalse(self.settings().with_name("settings.json.baton-backup").exists())

    def test_write_into_existing_keeps_keys_order_and_hooks(self):
        self.settings().parent.mkdir(parents=True)
        original = json.dumps(EXISTING, indent=2)
        self.settings().write_text(original)
        self.assertEqual(run_cli(["hooks", "--write"])[0], 0)
        data = json.loads(self.settings().read_text())
        self.assertEqual(list(data), ["model", "hooks", "permissions", "zzz"])
        self.assertEqual(list(data["hooks"]), ["Stop", "PreToolUse", "SessionStart", "UserPromptSubmit", "PreCompact", "PostCompact"])
        self.assertEqual(data["hooks"]["Stop"][0], EXISTING["hooks"]["Stop"][0])
        self.assertEqual(data["hooks"]["Stop"][1]["hooks"][0]["command"], "baton brief hook stop")
        self.assertEqual(data["hooks"]["PreToolUse"], EXISTING["hooks"]["PreToolUse"])
        self.assertEqual(data["permissions"], EXISTING["permissions"])
        self.assertEqual(self.settings().with_name("settings.json.baton-backup").read_text(), original)

    def test_already_merged_is_a_no_op_and_backup_is_written_once(self):
        self.settings().parent.mkdir(parents=True)
        self.settings().write_text(json.dumps(EXISTING))
        run_cli(["hooks", "--write"])
        once = self.settings().read_text()
        backup = self.settings().with_name("settings.json.baton-backup")
        first_backup = backup.read_text()
        code, out, _ = run_cli(["hooks", "--write"])
        self.assertEqual(code, 0)
        self.assertIn("already", out)
        self.assertEqual(self.settings().read_text(), once)
        # A later partial removal re-adds only what is missing, and keeps the first backup.
        data = json.loads(once)
        del data["hooks"]["PostCompact"]
        self.settings().write_text(json.dumps(data, indent=2))
        run_cli(["hooks", "--write"])
        self.assertEqual(json.loads(self.settings().read_text())["hooks"]["PostCompact"], hooks.snippet()["hooks"]["PostCompact"])
        self.assertEqual(backup.read_text(), first_backup)
        self.assertEqual(len(json.loads(self.settings().read_text())["hooks"]["Stop"]), 2)

    def test_invalid_settings_are_left_alone(self):
        self.settings().parent.mkdir(parents=True)
        for bad in ("{not json", "[]", '{"hooks": []}'):
            self.settings().write_text(bad)
            code, _, err = run_cli(["hooks", "--write"])
            self.assertEqual(code, 1)
            self.assertIn("nothing changed", err)
            self.assertEqual(self.settings().read_text(), bad)


class RulesTest(Base):
    def test_rules_text_is_short_and_has_the_new_lines(self):
        text = cli.rules_text()
        self.assertLess(len(text.splitlines()), 40)
        for phrase in ("Compact before a planned account move", "/clear", "will not move", "Orchestrate, don't read", "Return paths, not payloads"):
            self.assertIn(phrase, text)


class ResumeHintTest(Base):
    def test_resume_hint_golden(self):
        run_dir = self.root / "runs" / "docs-pass" / "2026-01-01-docs"
        run_dir.mkdir(parents=True)
        (run_dir / "a-1.json").write_text('{"value": 1}')
        (run_dir / "_run.json").write_text('{"workflow": "docs-pass"}')
        snap = brief.snapshot(Path(__file__).resolve().parent / "fixtures" / "transcripts" / "session-basic.jsonl")
        brief.write_snap(snap)
        latest = brief.briefs_dir() / snap["project_key"] / "latest.md"
        latest.write_text("brief")
        code, out, _ = run_cli(["runs", "docs-pass", "2026-01-01-docs", "--resume-hint"])
        self.assertEqual(code, 0)
        self.assertEqual(out, (
            f"# docs-pass 2026-01-01-docs: 1 checkpoint(s) in {run_dir}\n"
            "# New session or another account (finished steps are reused):\n"
            'Workflow({scriptPath: "/home/user/.claude/workflows/docs-pass.js", args: {runId: "2026-01-01-docs"}})\n'
            "# Same session, if Claude Code still has the run:\n"
            'Workflow({scriptPath: "/home/user/.claude/workflows/docs-pass.js", resumeFromRunId: "wf_abc123-def"})\n'
            f"# Brief: {latest}  (baton brief show)\n"))

    def test_resume_hint_falls_back_to_the_workflows_folder(self):
        wf = self.root / "claude" / "workflows" / "relay.js"
        wf.parent.mkdir(parents=True)
        wf.write_text("export const meta = {name: 'x'}\nconst BATON_NAME = 'relay-demo'\n")
        with mock.patch("os.getcwd", return_value=str(self.project("nobrief"))):
            code, out, _ = run_cli(["runs", "relay-demo", "r1", "--resume-hint"])
        self.assertEqual(code, 0)
        self.assertIn(f'Workflow({{scriptPath: "{wf}", args: {{runId: "r1"}}}})', out)
        self.assertIn("Brief: none yet", out)
        self.assertEqual(run_cli(["runs", "relay-demo", "--resume-hint"])[0], 2)

    def test_run_metadata_is_not_counted_as_a_checkpoint(self):
        d = self.root / "runs" / "demo" / "r1"
        d.mkdir(parents=True)
        (d / "_run.json").write_text("{}")
        (d / "a-1.json").write_text('{"value": 1}')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["runs"])
        self.assertIn("  1 checkpoint(s)", out.getvalue())


if __name__ == "__main__":
    unittest.main()
