import json
import os
from pathlib import Path
import shlex
from unittest.mock import patch

from test_brief import Base, run_cli
from baton import brief, ready


class CodexSessions(Base):
    def setUp(self):
        super().setUp()
        self.cwd = str(self.project("repo name"))
        self.path = Path(os.environ["CODEX_HOME"]) / "sessions/2026/11/01/rollout-date-sid.jsonl"
        self.path.parent.mkdir(parents=True)
        rows = [
            ("session_meta", dict(id="sid", cwd=self.cwd)),
            ("response_item", dict(type="message", content="private")),
            ("event_msg", dict(type="patch_apply_end", success=True, changes={"a.py": "private"})),
            ("event_msg", dict(type="token_count", info=dict(last_token_usage=dict(input_tokens=90000)))),
        ]
        self.path.write_text("".join(json.dumps(dict(type=t, payload=p)) + "\n" for t, p in rows))
        self.folder = self.root / "runs/demo/r1"
        self.folder.mkdir(parents=True)
        self.meta = dict(assistant="codex", cwd=self.cwd, workbook=self.cwd + "/it's mine.json",
                         session="sid", status="failed", width=3)
        (self.folder / "_run.json").write_text(json.dumps(self.meta))

    def test_snapshot_and_hooks(self):
        self.assertIsNone(brief.find_transcript(None, "/", "codex"))
        self.assertEqual(brief.find_transcript(None, self.cwd, "codex"), self.path)
        payload = dict(session_id="sid", cwd=self.cwd)
        brief._hook("stop", payload, 24, "codex")
        snap = brief.latest_snap(brief.briefs_dir() / brief.project_key(self.cwd))
        self.assertEqual(snap["files_edited"], ["a.py"])
        self.assertEqual(snap["runs"][0]["runId"], "r1")
        self.assertNotIn("private", json.dumps(snap))
        self.put_brief(self.cwd, "other", brief.now_utc())
        payload.update(source="startup")
        self.assertIn("additionalContext", brief._hook("session-start", payload, 24, "codex"))
        with patch.dict(os.environ, BATON_CODEX_WORKER="1"):
            self.assertIsNone(brief._hook("session-start", payload, 24, "codex"))

    def test_readiness(self):
        self.assertIn("cache-warm", ready.evaluate(assistant="codex")["reasons"])
        with self.path.open("a") as out:
            out.write('{"type":"compacted","payload":{}}\n{')
        self.assertTrue(ready.evaluate(assistant="codex", quiet_seconds=0)["ready"])

    def test_resume_with_zero_checkpoints(self):
        args = ["resume", "--assistant", "codex", "--cwd", self.cwd, "--json"]
        with patch("baton.swarm.runtime_report", return_value={"direct_blockers": []}):
            row = json.loads(run_cli(args)[1])["interrupted"][0]
        command = row["resume"]["newSession"]
        self.assertEqual(shlex.split(command), ["baton", "swarm", self.meta["workbook"],
                                              "--run-id", "r1", "--width", "3"])
        self.assertIn(command, run_cli(["runs", "demo", "r1", "--resume-hint"])[1])
        self.assertNotIn("demo", run_cli(["resume", "--assistant", "claude"])[1])
        self.meta.update(status="completed")
        (self.folder / "_run.json").write_text(json.dumps(self.meta))
        self.assertFalse(json.loads(run_cli(args)[1])["interrupted"])

    def test_catalog_and_lint(self):
        code, listing, err = run_cli(["workbooks"])
        self.assertEqual(code, 0, err)
        self.assertIn("@agentic-systems-pass", listing)
        for line in listing.splitlines():
            name = line.split()[0]
            code, text, err = run_cli(["workbooks", name])
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(text)["steps"])
            self.assertEqual(run_cli(["swarm", name, "--run-id", "test", "--dry-run"])[0], 0)
        self.assertEqual(run_cli(["workbooks", "../other"])[0], 1)
        invalid = self.root / "bad.json"
        invalid.write_text('{"workflow":"empty","steps":[]}')
        self.assertEqual(run_cli(["lint", str(invalid)])[0], 1)
