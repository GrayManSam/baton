import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import cli, doctor, lint, ready  # noqa: E402
from test_brief import Base, run_cli  # noqa: E402


class LintTest(Base):
    def test_clean_applied_workflow_passes_lint(self):
        wf = self.root / "clean.js"
        wf.write_text(
            "export const meta = {\n  name: 'clean-wf',\n  description: 'ok',\n}\n\n"
            "const S = { type: 'object', properties: { ok: { type: 'boolean' } }, required: ['ok'] }\n"
            "const a = await agent('check status', { label: 'check', schema: S })\n"
            "await parallel([() => agent('leaf 1', { label: 'l1' }), () => agent('leaf 2', { label: 'l2' })])\n"
            "return a\n"
        )
        self.assertEqual(run_cli(["apply", str(wf)])[0], 0)
        code, out, err = run_cli(["lint", str(wf)])
        self.assertEqual(code, 0, out + err)
        self.assertIn("clean", out)

    def test_lint_catches_every_anti_pattern(self):
        wf = self.root / "bad.js"
        wf.write_text(
            "export const meta = { name: 'bad', description: 'bad' }\n"
            "const plan = await agent('make plan')\n"
            "const res = await step(`use ${JSON.stringify(plan)} and /tmp/claude-1000/s/1/scratchpad/out`)\n"
            "await parallel([()=>step('1',{label:'a'}),()=>step('2',{label:'b'}),()=>step('3',{label:'c'}),"
            "()=>step('4',{label:'d'}),()=>step('5',{label:'e'}),()=>step('6',{label:'f'}),()=>step('7',{label:'g'})])\n"
            "await pipeline(['x'], x => step('p:' + x, { label: 'px', isolation: 'worktree' }))\n"
        )
        code, out, _ = run_cli(["lint", "--json", str(wf)])
        self.assertEqual(code, 1)
        data = json.loads(out)
        rules = {f["rule"] for f in data["findings"]}
        # L6 (no kit / args.runId), L1 (raw agent), L7 (raw parallel & pipeline), L5 (wide fan-out > 6),
        # L2 (JSON.stringify in prompt), L3 (step without label), L4 (assigned without schema),
        # L8 (scratchpad path), L9 (worktree cwd info)
        self.assertEqual(rules, {"L1", "L2", "L3", "L4", "L5", "L6", "L7", "L8", "L9"})

    def test_strict_mode_fails_on_warnings(self):
        wf = self.root / "warn.js"
        wf.write_text(
            "export const meta = {\n  name: 'warn-wf',\n  description: 'warn',\n}\n\n"
            "await agent('no label here')\n"
        )
        run_cli(["apply", str(wf)])
        # Default exits 0 on warnings (only L3 missing label)
        self.assertEqual(run_cli(["lint", str(wf)])[0], 0)
        # --strict exits 1 on warnings
        self.assertEqual(run_cli(["lint", "--strict", str(wf)])[0], 1)


class DoctorAndResumeTest(Base):
    def _write_failed_design_run(self):
        sess_dir = self.root / "claude" / "projects" / "-home-user" / "sess-1"
        wf_dir = sess_dir / "workflows"
        j_dir = sess_dir / "subagents" / "workflows" / "wf_af92cc19-2e7"
        wf_dir.mkdir(parents=True)
        j_dir.mkdir(parents=True)

        script_path = wf_dir / "scripts" / "design-pass.js"
        script_path.parent.mkdir(parents=True)
        script_path.write_text("export const meta = { name: 'design-pass', description: 'x' }\nawait parallel([])\n")

        wf_json = {
            "runId": "wf_af92cc19-2e7",
            "workflowName": "site-design-pass",
            "status": "killed",
            "scriptPath": str(script_path),
            "script": script_path.read_text(),
            "error": "Error: Workflow aborted",
            "logs": [
                'parallel[0] failed: Failed to resolve base branch "HEAD": git rev-parse failed (git said “fatal: not a git repository: \'/home/user/.git\'”).',
                'parallel[1] failed: Failed to resolve base branch "HEAD": git rev-parse failed (git said “fatal: not a git repository: \'/home/user/.git\'”).',
            ],
            "workflowProgress": [
                {"type": "workflow_agent", "label": "build:institute", "state": "error",
                 "error": "Failed to resolve base branch \"HEAD\": fatal: not a git repository: '/home/user/.git'"},
            ],
        }
        (wf_dir / "wf_af92cc19-2e7.json").write_text(json.dumps(wf_json))
        journal_lines = [
            {"type": "launched"},
            {"type": "started", "key": "k1", "label": "build:foundation"},
            {"type": "result", "key": "k1", "result": {"branch": "foundation"}},
            {"type": "failed", "key": "k2", "label": "build:institute"},
            {"type": "failed", "key": "k3", "label": "build:manufacturing"},
            {"type": "started", "key": "k4", "label": "qa:design-pass"},  # started AFTER failures!
        ]
        (j_dir / "journal.jsonl").write_text("\n".join(json.dumps(x) for x in journal_lines) + "\n")

    def test_doctor_pinpoints_design_failure_causes_and_missing_setup(self):
        self._write_failed_design_run()
        non_git = self.project("plain-folder")
        code, out, _ = run_cli(["doctor", "--cwd", str(non_git), "--json"])
        self.assertEqual(code, 1)
        rep = json.loads(out)
        self.assertFalse(rep["git"]["is_git_repo"])
        self.assertTrue(any("NOT inside a git repository" in i for i in rep["issues"]))
        runs = rep["recent_runs"]
        self.assertEqual(len(runs), 1)
        causes = "\n".join(runs[0]["causes"])
        self.assertIn("cwd-outside-git-repo", causes)
        self.assertIn("swallowed-parallel-failure", causes)
        self.assertIn("no-baton-kit", causes)
        self.assertTrue(runs[0]["journal"]["swallowed_failures"])

    @unittest.skipUnless(subprocess.run(["which", "git"], capture_output=True).returncode == 0, "git not installed")
    def test_doctor_detects_stale_unlocked_workflow_worktrees_and_passes_when_clean(self):
        repo = self.project("git-proj")
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        (repo / "README.md").write_text("hi\n")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

        wt_path = repo / ".claude" / "worktrees" / "wf_deadbeef-1"
        wt_path.parent.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "feat-1", str(wt_path), "main"], check=True)

        # Install rules, skill, hooks so only the stale worktree triggers doctor
        run_cli(["rules", "--write"])
        run_cli(["skill", "--write"])
        run_cli(["hooks", "--write"])

        code, out, _ = run_cli(["doctor", "--cwd", str(repo), "--json"])
        self.assertEqual(code, 1)
        rep = json.loads(out)
        self.assertEqual(len(rep["git"]["stale_workflow_worktrees"]), 1)
        self.assertIn("wf_deadbeef-1", rep["git"]["stale_workflow_worktrees"][0]["path"])

        # Remove the stale worktree -> doctor reports clean (exit 0)
        subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(wt_path)], check=True)
        code2, out2, _ = run_cli(["doctor", "--cwd", str(repo), "--json"])
        self.assertEqual(code2, 0, out2)
        self.assertTrue(json.loads(out2)["ok"])

    def test_resume_lists_interrupted_workflow_and_checkpoint_only_runs(self):
        self._write_failed_design_run()
        ck_dir = self.root / "runs" / "docs-pass" / "2026-12-12-a"
        ck_dir.mkdir(parents=True)
        (ck_dir / "step-1.json").write_text('{"value": "ok"}')

        # Completed runs with same batonRunId supersede earlier failed attempts of that same runId
        sess_dir = self.root / "claude" / "projects" / "-home-user" / "sess-1" / "workflows"
        (sess_dir / "wf_old_fail.json").write_text(json.dumps({
            "runId": "wf_old_fail", "workflowName": "relay", "status": "failed", "args": {"runId": "done-1"},
        }))
        (sess_dir / "wf_new_ok.json").write_text(json.dumps({
            "runId": "wf_new_ok", "workflowName": "relay", "status": "completed", "args": {"runId": "done-1"},
        }))

        code, out, _ = run_cli(["resume", "--cwd", str(self.root), "--json"])
        self.assertEqual(code, 0)
        items = json.loads(out)["interrupted"]
        names = [x["workflow"] for x in items]
        self.assertIn("site-design-pass", names)
        self.assertIn("docs-pass", names)
        self.assertNotIn("relay", names, "superseded completed runId must not be flagged as interrupted")
        design = next(x for x in items if x["workflow"] == "site-design-pass")
        self.assertIn("resumeFromRunId", design["resume"]["sameSession"])

        # Human-readable output prints both
        code_txt, txt, _ = run_cli(["resume", "--cwd", str(self.root)])
        self.assertEqual(code_txt, 0)
        self.assertIn("site-design-pass", txt)
        self.assertIn("docs-pass", txt)


class ReadyTest(Base):
    def _write_transcript(self, name: str, records: list[dict], age_s: float) -> Path:
        d = self.root / "claude" / "projects" / "-home-user-proj"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"{name}.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        ts = 1_800_000_000.0 - age_s
        os.utime(p, (ts, ts))
        return p

    def test_idle_tree_is_ready(self):
        res = ready.evaluate(now_ts=1_800_000_000.0)
        self.assertTrue(res["ready"])
        self.assertEqual(res["reasons"], [])

    def test_recent_write_marks_busy_and_exits_2(self):
        now = time.time()
        p = self._write_transcript("active", [
            {"type": "assistant", "message": {"usage": {"input_tokens": 1000, "cache_read_input_tokens": 20000}}},
        ], age_s=0)
        os.utime(p, (now - 3, now - 3))
        code, out, _ = run_cli(["ready", "--json"])
        self.assertEqual(code, 2)
        data = json.loads(out)
        self.assertFalse(data["ready"])
        self.assertIn("busy", data["reasons"])

    def test_fat_warm_context_is_not_ready_unless_just_compacted(self):
        now = 1_800_000_000.0
        self._write_transcript("fat", [
            {"type": "assistant", "message": {"usage": {"input_tokens": 5000, "cache_read_input_tokens": 145000}}},
        ], age_s=120)
        res = ready.evaluate(now_ts=now)
        self.assertFalse(res["ready"])
        self.assertEqual(res["reasons"], ["cache-warm"])
        self.assertEqual(res["warm_tokens"], 150000)

        # Now append a compact_boundary as the newest event (even if postTokens > budget, e.g. 75k, just-compacted counts as ready!)
        self._write_transcript("fat", [
            {"type": "assistant", "message": {"usage": {"input_tokens": 5000, "cache_read_input_tokens": 145000}}},
            {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"postTokens": 75000}},
        ], age_s=60)
        res2 = ready.evaluate(now_ts=now)
        self.assertTrue(res2["ready"], f"newest event is compact_boundary -> should be ready: {res2}")


if __name__ == "__main__":
    unittest.main()
