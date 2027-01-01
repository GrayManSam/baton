import ast
import asyncio
import fcntl
import json
import os
from pathlib import Path
from unittest.mock import patch

from test_brief import Base, run_cli
from baton import agy, brief, gemini, swarm


class GoogleHosts(Base):
    def test_separate_hooks_rules_and_skills(self):
        root = agy.gemini_dir()
        root.mkdir()
        settings = root / "settings.json"
        settings.write_text('{"security":{"preserve":true}}')
        for _ in range(2):
            for host in ("gemini", "agy"):
                for op in ("rules", "skill", "hooks"):
                    self.assertEqual(run_cli([op, "--assistant", host, "--write"])[0], 0)
        data = json.loads(settings.read_text())
        self.assertTrue(data["security"]["preserve"])
        self.assertEqual(data["hooks"], gemini.snippet()["hooks"])
        self.assertEqual(data["hooks"]["AfterAgent"][0]["hooks"][0]["timeout"], 10000)
        self.assertIn("--assistant gemini", gemini.skill_path().read_text())
        self.assertIn("--assistant agy", (root / "config/skills/baton-handoff/SKILL.md").read_text())
        self.assertEqual(json.loads((root / "config/hooks.json").read_text()), agy.agy_hooks_snippet())
        self.assertEqual((root / "GEMINI.md").read_text().count("baton:rules start"), 1)

    def test_session_boundary(self):
        cwd = str(self.project())
        self.put_brief(cwd, "previous", brief.now_utc())
        cmd = ["brief", "hook", "session-start", "--assistant", "gemini"]
        payload = json.dumps(dict(session_id="new", cwd=cwd, source="startup"))
        data = json.loads(run_cli(cmd, payload)[1])
        self.assertEqual(list(data["hookSpecificOutput"]), ["additionalContext"])
        with patch.dict(os.environ, BATON_GEMINI_WORKER="1"):
            self.assertEqual(json.loads(run_cli(cmd, payload)[1]), {})
        self.assertEqual(json.loads(run_cli(cmd, "invalid")[1]), {})
        child = dict(conversationId="child", rootConversationId="root", cwd=cwd)
        self.assertEqual(brief._hook("session-start", child, 24, "agy"), "{}")

    def test_gemini_exec_replay_and_failure(self):
        tool = self.root / "gemini"
        tool.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
assert sys.argv[1:5] == ['--approval-mode','plan','--output-format','json']
assert sys.argv[5] == '--prompt' and sys.stdin.read().startswith('You are a read-only worker')
assert os.environ['BATON_GEMINI_WORKER'] == '1'
with Path(__file__).with_name('calls').open('a') as f: print('worker', file=f)
print(json.dumps({'error':{'code':429}} if os.environ.get('FAIL') else {'response':'finding'}))
""")
        tool.chmod(0o700)
        args = ["swarm", "@software-factory-pass", "--assistant", "gemini", "--run-id", "test"]
        with patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}",
                        CODEX_SANDBOX_NETWORK_DISABLED="0", FAIL="1"):
            self.assertEqual(run_cli(args)[0], 1)
            resume = json.loads(run_cli(["resume", "--assistant", "gemini", "--json"])[1])
            self.assertIn("--assistant gemini", resume["interrupted"][0]["resume"]["newSession"])
            os.environ["FAIL"] = ""
            for _ in range(2):
                code, out, err = run_cli(args)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["verdict"], "finding")
        self.assertEqual(len((self.root / "calls").read_text().splitlines()), 5)
        self.assertFalse((self.root / "runs/codex-software-factory-pass").exists())

    def test_gemini_relay(self):
        args = ["swarm", "@site-design-pass", "--assistant", "gemini", "--run-id", "test", "--relay"]
        req = json.loads(run_cli(args)[1])["requests"][0]
        worker = ["worker", "gemini-site-design-pass", "test", req["key"]]
        self.assertEqual(json.loads(run_cli(worker)[1]), req)
        self.assertIn("waiting", run_cli(["watch", "--assistant", "gemini", "--once"])[1])
        self.assertNotIn("gemini-site-design-pass", run_cli(["watch", "--assistant", "codex", "--once"])[1])

    def test_agy_generated_lock(self):
        self.assertEqual(run_cli(["agy-workbooks", "site-design-pass", "--write"])[0], 0)
        path = agy.agy_config_dir() / "workflows/agy-site-design-pass.py"
        folder = self.root / "runs/agy-site-design-pass/test"
        folder.mkdir(parents=True)
        code = compile(path.read_text(), str(path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        with (folder / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, "already active"):
                asyncio.run(eval(code, dict(args={"runId": "test"})))
