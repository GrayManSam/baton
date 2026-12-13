import ast
import asyncio
import datetime as dt
import json
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import agy, brief, cli, ready  # noqa: E402
from test_brief import Base, run_cli  # noqa: E402


class FakeAgentHandle:
    """Mimics Antigravity's `run_workflow` `agent()` primitive (single-turn awaitable + multi-turn callable)."""

    def __init__(self, prompt, kwargs, handler, calls):
        self.prompt = prompt
        self.kwargs = kwargs
        self._handler = handler
        self._calls = calls
        self.conversation_id = None
        self._turns = 0

    async def _exec_single(self):
        self._calls.append(("single", self.kwargs.get("role"), self.prompt, self.kwargs.get("schema")))
        res = await self._handler(self.prompt, self.kwargs, turn=0)
        self.conversation_id = "conv-single-1"
        return res

    def __await__(self):
        return self._exec_single().__await__()

    def __call__(self, turn_prompt, schema=None):
        self._turns += 1
        t = self._turns
        eff_schema = schema if schema is not None else self.kwargs.get("schema")

        async def _exec_turn():
            self._calls.append((f"turn-{t}", self.kwargs.get("role"), turn_prompt, eff_schema, self.prompt))
            res = await self._handler(turn_prompt, {**self.kwargs, "schema": eff_schema}, turn=t, standing=self.prompt)
            self.conversation_id = "conv-multi-1"
            return res

        return _exec_turn()


async def exec_agy_kit(body: str, args: dict, handler, run_root: Path, wf_name: str = "agy-demo", host_prims: dict | None = None):
    kit = (
        agy.kit_py_text()
        .replace("__BATON_RUN_ROOT__", str(run_root))
        .replace("__BATON_NAME__", wf_name)
    )
    calls: list = []
    logs: list[str] = []

    def fake_agent(prompt=None, schema=None, **kw):
        if schema is not None:
            kw["schema"] = schema
        return FakeAgentHandle(prompt, kw, handler, calls)

    ns: dict = {
        "args": args,
        "agent": fake_agent,
        "log": lambda *a: logs.append(" ".join(str(x) for x in a)),
        "phase": lambda name: logs.append(f"[phase] {name}"),
    }
    if host_prims:
        ns.update(host_prims)

    full_code = kit + "\n\nasync def __baton_test_main():\n" + "\n".join(
        "    " + ln for ln in body.splitlines()
    ) + "\n"
    exec(compile(full_code, "<agy_kit_test>", "exec"), ns)
    result = await ns["__baton_test_main"]()
    return result, calls, logs


class AgyKitRuntimeTest(Base):
    def test_fresh_run_checkpoints_and_resumed_run_reuses_without_calling_agent(self):
        body = """
S = {"type": "string"}
a = await step("do A", S, role="build:a")
b = await step("do B " + a, S, role="build:b")
c = await step("do A", S, role="build:a")
return {"a": a, "b": b, "c": c}
"""

        async def ok_handler(prompt, kw, **_):
            return f"R({kw.get('role')})"

        res1, calls1, _ = asyncio.run(exec_agy_kit(body, {"runId": "r 1"}, ok_handler, self.root / "runs"))
        self.assertEqual(res1, {"a": "R(build:a)", "b": "R(build:b)", "c": "R(build:a)"})
        self.assertEqual(len(calls1), 3)

        run_dir = self.root / "runs" / "agy-demo" / "r-1"
        meta = json.loads((run_dir / "_run.json").read_text())
        self.assertEqual(meta["assistant"], "agy")
        self.assertEqual(meta["workflow"], "agy-demo")
        self.assertEqual(meta["runId"], "r-1")
        cks = [p for p in run_dir.glob("*.json") if not p.name.startswith("_")]
        self.assertEqual(len(cks), 3)

        # Second run with same runId skips all 3 steps with zero agent calls!
        res2, calls2, logs2 = asyncio.run(exec_agy_kit(body, {"runId": "r 1"}, ok_handler, self.root / "runs"))
        self.assertEqual(res2, res1)
        self.assertEqual(calls2, [], "resumed run must reuse Python disk checkpoints with 0 agent invocations")
        self.assertTrue(any("3 checkpoint(s)" in m for m in logs2))

    def test_multi_turn_agent_checkpoints_each_turn_and_rehydrates_context_on_partial_resume(self):
        body = """
S = {"type": "string"}
rev = step("You are a reviewer.", role="reviewer", type_name="research")
t1 = await rev("Find bugs in foo.py", S)
t2 = await rev("Verify fix for: " + t1, S)
return (t1, t2)
"""
        fail_turn_2 = True

        async def handler(prompt, kw, turn=0, standing=""):
            if "Find bugs" in prompt:
                return "bug-42"
            if "Verify fix" in prompt and fail_turn_2:
                raise RuntimeError("RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 4h.")
            return f"verified({standing})"

        with self.assertRaisesRegex(RuntimeError, r'hit quota or account limit.*Args=\{"runId": "mt-1"\}') as _:
            asyncio.run(exec_agy_kit(body, {"runId": "mt-1"}, handler, self.root / "runs"))

        # Turn 1 was saved! Now resume on another account (fail_turn_2 = False):
        fail_turn_2 = False
        res, calls, _ = asyncio.run(exec_agy_kit(body, {"runId": "mt-1"}, handler, self.root / "runs"))
        self.assertEqual(res[0], "bug-42")
        self.assertEqual(len(calls), 1, "only turn 2 should run on resume")
        self.assertEqual(calls[0][2], "Verify fix for: bug-42")
        # Turn 1's prompt and answer are rehydrated into the standing prompt of the fresh agent!
        self.assertIn("bug-42", res[1])
        self.assertIn("Find bugs in foo.py", res[1])

    def test_quota_429_retries_once_and_setup_errors_fail_fast(self):
        attempts = 0

        async def flaky_quota(prompt, kw, **_):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("transport error (ResourceExhausted, HTTP 429): Individual quota reached.")
            return "recovered"

        res, _, _ = asyncio.run(
            exec_agy_kit('return await step("hi", {"type": "string"}, role="q")', {}, flaky_quota, self.root / "runs")
        )
        self.assertEqual(res, "recovered")
        self.assertEqual(attempts, 2)

        # Missing schema fails fast on setup without calling agent()
        setup_calls = 0

        async def never_called(prompt, kw, **_):
            nonlocal setup_calls
            setup_calls += 1
            return "nope"

        with self.assertRaisesRegex(RuntimeError, "failed on setup.*schema is required"):
            asyncio.run(exec_agy_kit('return await step("hi", role="no-schema")', {}, never_called, self.root / "runs"))
        self.assertEqual(setup_calls, 0)

    def test_step_all_bounds_concurrency_and_step_parallel_propagates_errors(self):
        live = 0
        max_live = 0

        async def slow_handler(prompt, kw, **_):
            nonlocal live, max_live
            live += 1
            max_live = max(max_live, live)
            await asyncio.sleep(0.01)
            live -= 1
            return f"ok:{kw.get('role')}"

        body = """
S = {"type": "string"}
return await step_all([lambda i=i: step(f"item {i}", S, role=f"r{i}") for i in range(8)], width=3)
"""
        out, _, _ = asyncio.run(exec_agy_kit(body, {"runId": "fan-1"}, slow_handler, self.root / "runs"))
        self.assertEqual(max_live, 3)
        self.assertEqual(out, [f"ok:r{i}" for i in range(8)])

        # step_parallel with AGY (items, fn) signature propagates failure even if host parallel swallows errors
        async def swallowing_parallel(items, fn):
            res = []
            for it in items:
                try:
                    res.append(await fn(it))
                except Exception:
                    res.append(None)
            return res

        async def fail_second(prompt, kw, **_):
            if kw.get("role") == "p:b":
                return None
            return "ok"

        with self.assertRaisesRegex(RuntimeError, 'step "p:b" failed twice'):
            asyncio.run(
                exec_agy_kit(
                    'return await step_parallel(["a", "b"], lambda x: step(x, {"type": "string"}, role=f"p:{x}"))',
                    {},
                    fail_second,
                    self.root / "runs",
                    host_prims={"parallel": swallowing_parallel},
                )
            )

    def test_large_result_warns_and_max_result_chars_zero_silences(self):
        async def big_handler(prompt, kw, **_):
            return "x" * 9000

        _, _, logs = asyncio.run(
            exec_agy_kit('return await step("big", {"type": "string"}, role="fat")', {}, big_handler, self.root / "runs")
        )
        self.assertTrue(any("warning: fat returned 9000 characters" in m for m in logs))

        _, _, quiet_logs = asyncio.run(
            exec_agy_kit(
                'return await step("big", {"type": "string"}, role="fat", max_result_chars=0)',
                {},
                big_handler,
                self.root / "runs",
            )
        )
        self.assertFalse(any("warning:" in m for m in quiet_logs))


class AgyCliApplyLintTest(Base):
    def test_apply_py_is_idempotent_preserves_strings_and_methods_and_passes_lint(self):
        wf = self.root / "council.py"
        original = '''"""Council workflow docstring."""
from __future__ import annotations

META = {"name": "council-pass", "description": "2-round council"}

# Mentioning agent( and parallel( in a comment or string must NOT be rewritten!
NOTE = "Do not touch agent(x) or parallel(y) inside strings"
S = {"type": "string"}
lead = await agent("Frame the problem", schema=S, role="lead")
items = await parallel(["a", "b"], lambda x: agent(f"Check {x}", schema=S, role=f"chk:{x}"))
other = helper.agent("untouched method")
seq = await pipeline(["1"], lambda x: agent(f"Seq {x}", schema=S, role="seq"))
'''
        wf.write_text(original)
        code, out, err = run_cli(["apply", str(wf)])
        self.assertEqual(code, 0, out + err)
        applied = wf.read_text()

        # Idempotent on second apply
        self.assertEqual(run_cli(["apply", str(wf)])[0], 0)
        self.assertEqual(wf.read_text(), applied)

        # Backup preserved in GEMINI_CONFIG_DIR/baton/backups
        bk = self.root / "gemini" / "baton" / "backups" / "council.py.orig"
        self.assertEqual(bk.read_text(), original)

        # Docstring and __future__ stay at very top!
        self.assertTrue(applied.startswith('"""Council workflow docstring."""\nfrom __future__ import annotations'))
        self.assertIn('BATON_NAME = "council-pass"', applied)

        body = applied.split(agy.PY_END)[1]
        self.assertIn('NOTE = "Do not touch agent(x) or parallel(y) inside strings"', body)
        self.assertIn("helper.agent(\"untouched method\")", body)
        self.assertIn('await step("Frame the problem"', body)
        self.assertIn("await step_parallel(", body)
        self.assertIn("await step_pipeline(", body)

        # Valid top-level async Python syntax (PyCF_ALLOW_TOP_LEVEL_AWAIT) and clean baton lint!
        compile(applied, str(wf), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        l_code, l_out, l_err = run_cli(["lint", str(wf)])
        self.assertEqual(l_code, 0, l_out + l_err)
        self.assertIn("clean", l_out)

    def test_lint_py_catches_agy_anti_patterns(self):
        bad = self.root / "bad_wf.py"
        bad.write_text(
            'import json\n'
            'x = await agent(f"payload {json.dumps(data)}")\n'
            'await parallel([1, 2, 3, 4, 5, 6, 7], lambda i: step(f"do {i}", workspace="branch"))\n'
            'await pipeline([1], lambda i: step("p", {"type": "string"}, role="p"))\n'
            'out = "/home/u/.gemini/antigravity-cli/brain/123/scratch/res.json"\n'
        )
        code, out, _ = run_cli(["lint", "--json", str(bad)])
        self.assertEqual(code, 1)
        findings = json.loads(out)["findings"]
        rules = {f["rule"] for f in findings}
        self.assertEqual(rules, {"L1", "L2", "L3", "L4", "L5", "L6", "L7", "L8", "L9"})


class AgyTranscriptHooksDoctorTest(Base):
    def _create_agy_session(self, conv_id: str, workspace: Path, with_quota_error: bool = False) -> Path:
        app_dir = self.root / "gemini" / "antigravity-cli"
        app_dir.mkdir(parents=True, exist_ok=True)
        db = app_dir / "conversation_summaries.db"
        con = sqlite3.connect(str(db))
        con.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries ("
            "conversation_id text PRIMARY KEY, workspace_uris text NOT NULL, nesting_depth integer NOT NULL DEFAULT 0)"
        )
        con.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, 0)",
            (conv_id, json.dumps([f"file://{workspace}"])),
        )
        con.commit()
        con.close()

        wf_py = workspace / "analyze_wf.py"
        wf_py.write_text('META = {"name": "video-pass"}\n')

        conv_dir = app_dir / "brain" / conv_id
        logs_dir = conv_dir / ".system_generated" / "logs"
        tasks_dir = conv_dir / ".system_generated" / "tasks"
        logs_dir.mkdir(parents=True, exist_ok=True)
        tasks_dir.mkdir(parents=True, exist_ok=True)

        task_log = tasks_dir / "task-4.log"
        if with_quota_error:
            task_log.write_text(
                "- [phase] Batch\n"
                '- [agent:self] Analyze vid1: error (abc): transport error (ResourceExhausted, HTTP 429): Individual quota reached.\n'
            )
        else:
            task_log.write_text("- [phase] Batch\n- done\n")

        records = [
            {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "run workflow"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "input_tokens": 5000,
                "cache_read_tokens": 85000,
                "output_tokens": 200,
                "tool_calls": [
                    {
                        "name": "update_steps",
                        "args": {"steps": json.dumps([{"status": "in_progress", "title": "Run video analysis"}])},
                    },
                    {
                        "name": "write_file",
                        "args": {"Path": json.dumps(str(workspace / "notes.md")), "Content": json.dumps("ok")},
                    },
                    {
                        "name": "run_workflow",
                        "args": {
                            "ScriptPath": json.dumps(str(wf_py)),
                            "Description": json.dumps("Analyze videos"),
                            "Args": json.dumps({"runId": "2026-12-12-vids"}),
                        },
                    },
                ],
            },
            {
                "step_index": 2,
                "type": "GENERIC",
                "status": "DONE",
                "content": "OK",
            },
            {
                "step_index": 3,
                "type": "GENERIC",
                "status": "DONE",
                "content": "Created file.",
            },
            {
                "step_index": 4,
                "type": "GENERIC",
                "status": "RUNNING",
                "content": (
                    f"Tool is running as a background task with task id: {conv_id}/task-4\n"
                    f"Task logs are available at: file://{task_log}"
                ),
            },
            {
                "step_index": 5,
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "content": f'Task id "{conv_id}/task-4" finished with result:\nWorkflow completed.',
            },
        ]
        tp = logs_dir / "transcript.jsonl"
        tp.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        return tp

    def test_snap_parses_agy_transcript_and_discovers_by_workspace(self):
        ws = self.project("sample-lib")
        conv_id = "d9596383-3960-487d-8ba4-52dff7171ba1"
        self._create_agy_session(conv_id, ws)

        code, out, err = run_cli(["brief", "snap", "--assistant", "agy", "--cwd", str(ws), "--json"])
        self.assertEqual(code, 0, err)
        snap = json.loads(out)
        self.assertEqual(snap["session"], conv_id)
        self.assertEqual(snap["files_edited"], [str(ws / "notes.md")])
        self.assertEqual(snap["context_tokens"], 90000)
        self.assertEqual(snap["todos"], [{"text": "Run video analysis", "status": "in_progress"}])
        self.assertEqual(len(snap["runs"]), 1)
        self.assertEqual(snap["runs"][0]["workflow"], "video-pass")
        self.assertEqual(snap["runs"][0]["runId"], "2026-12-12-vids")
        self.assertEqual(snap["runs"][0]["wfRunId"], f"{conv_id}/task-4")
        self.assertEqual(snap["runs"][0]["assistant"], "agy")

        # --resume-hint prints Antigravity `run_workflow(...)` syntax and `agy --conversation=...`
        r_code, r_out, _ = run_cli(["runs", "video-pass", "2026-12-12-vids", "--resume-hint"])
        self.assertEqual(r_code, 0)
        self.assertIn("run_workflow(ScriptPath=", r_out)
        self.assertIn('"runId": "2026-12-12-vids"', r_out)
        self.assertIn(f"agy --conversation={conv_id}", r_out)

    def test_agy_hooks_emit_strict_protojson_and_merge_preserving_guard_secrets(self):
        ws = self.project("agy-proj")
        tp = self._create_agy_session("conv-old", ws)
        self.put_brief(ws, "conv-old", brief.now_utc() - dt.timedelta(minutes=30), "## Goal\nFinish AGY adapter.\n")

        # 1. SessionStart with camelCase AGY payload -> strict `injectSteps` protojson
        code, out, err = run_cli(
            ["brief", "hook", "session-start"],
            stdin=json.dumps({
                "conversationId": "conv-new",
                "workspacePaths": [str(ws)],
                "hookEventName": "SessionStart",
                "cwd": str(ws),
            }),
        )
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(set(payload.keys()), {"injectSteps"})
        self.assertIn("Finish AGY adapter.", payload["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Same conversationId -> returns `{}` (valid empty protojson)
        _, same_out, _ = run_cli(
            ["brief", "hook", "session-start"],
            stdin=json.dumps({"conversationId": "conv-old", "workspacePaths": [str(ws)], "hookEventName": "SessionStart"}),
        )
        self.assertEqual(json.loads(same_out), {})

        # 2. PreInvocation debounces strictly to invocationNum == 0 and once per conversationId+brief
        art_dir = self.root / "gemini" / "antigravity-cli" / "brain" / "conv-pre"
        _, pre_nonzero, _ = run_cli(
            ["brief", "hook", "pre-invocation"],
            stdin=json.dumps({"conversationId": "conv-pre", "invocationNum": 2, "cwd": str(ws), "artifactDirectoryPath": str(art_dir)}),
        )
        self.assertEqual(json.loads(pre_nonzero), {})

        _, pre_first, _ = run_cli(
            ["brief", "hook", "pre-invocation"],
            stdin=json.dumps({"conversationId": "conv-pre", "invocationNum": 0, "cwd": str(ws), "artifactDirectoryPath": str(art_dir)}),
        )
        pre_obj = json.loads(pre_first)
        self.assertEqual(set(pre_obj.keys()), {"injectSteps", "terminationBehavior"})
        self.assertEqual(pre_obj["terminationBehavior"], "")

        _, pre_repeat, _ = run_cli(
            ["brief", "hook", "pre-invocation"],
            stdin=json.dumps({"conversationId": "conv-pre", "invocationNum": 0, "cwd": str(ws), "artifactDirectoryPath": str(art_dir)}),
        )
        self.assertEqual(json.loads(pre_repeat), {}, "second turn must not re-inject identical brief")

        # 3. Stop hook snapshots AGY transcript and emits `{}` (never blocks stop)
        _, stop_out, _ = run_cli(
            ["brief", "hook", "stop"],
            stdin=json.dumps({
                "conversationId": "conv-old",
                "transcriptPath": str(tp),
                "cwd": str(ws),
                "terminationReason": "NO_TOOL_CALL",
            }),
        )
        self.assertEqual(json.loads(stop_out), {})
        snap_file = brief.briefs_dir() / brief.project_key(str(ws)) / "conv-old.snap.json"
        self.assertTrue(snap_file.is_file())

        # 4. `baton hooks --assistant agy --write` merges cleanly with existing `guard-secrets` hook
        hooks_json = self.root / "gemini" / "config" / "hooks.json"
        hooks_json.parent.mkdir(parents=True, exist_ok=True)
        guard = {
            "guard-secrets": {
                "PreToolUse": [{"matcher": "write_file|run_command", "hooks": [{"type": "command", "command": "./hooks/guard.sh"}]}]
            }
        }
        hooks_json.write_text(json.dumps(guard, indent=2))
        self.assertEqual(run_cli(["hooks", "--assistant", "agy", "--write"])[0], 0)
        merged = json.loads(hooks_json.read_text())
        self.assertIn("guard-secrets", merged)
        self.assertIn("baton", merged)
        self.assertIsInstance(merged["baton"]["SessionStart"], list)
        self.assertIn("command", merged["baton"]["SessionStart"][0])
        self.assertTrue(hooks_json.with_name("hooks.json.baton-backup").is_file())

    def test_rules_24kb_guard_and_doctor_resume_ready_for_agy(self):
        gemini_md = self.root / "gemini" / "config" / "GEMINI.md"
        gemini_md.parent.mkdir(parents=True, exist_ok=True)
        gemini_md.write_text("# Huge\n" + ("x" * 23900))
        code_over, _, err_over = run_cli(["rules", "--assistant", "agy", "--write"])
        self.assertEqual(code_over, 1)
        self.assertIn("24000 bytes", err_over)

        # Normal GEMINI.md succeeds, installs skill & hooks, and passes `baton doctor --assistant agy`
        gemini_md.write_text("# Global Guidelines\n- Keep thin.\n")
        self.assertEqual(run_cli(["rules", "--assistant", "agy", "--write"])[0], 0)
        self.assertEqual(run_cli(["skill", "--assistant", "agy", "--write"])[0], 0)
        self.assertEqual(run_cli(["hooks", "--assistant", "agy", "--write"])[0], 0)

        ws = self.project("clean-agy")
        d_code, d_out, _ = run_cli(["doctor", "--assistant", "agy", "--cwd", str(ws), "--json"])
        self.assertEqual(d_code, 0, d_out)
        self.assertTrue(json.loads(d_out)["ok"])

        # Now add a quota-interrupted AGY workflow run and check `doctor`, `resume`, and `ready`
        tp = self._create_agy_session("conv-quota", ws, with_quota_error=True)
        old_ts = time.time() - 120
        os.utime(tp, (old_ts, old_ts))

        d_code2, d_out2, _ = run_cli(["doctor", "--assistant", "agy", "--cwd", str(ws), "--json"])
        rep2 = json.loads(d_out2)
        self.assertEqual(d_code2, 1)
        self.assertIn("quota-exhausted", "\n".join(rep2["recent_runs"][0]["causes"]))

        res_code, res_out, _ = run_cli(["resume", "--assistant", "agy", "--cwd", str(ws), "--json"])
        self.assertEqual(res_code, 0)
        interrupted = json.loads(res_out)["interrupted"]
        self.assertEqual(len(interrupted), 1)
        self.assertIn("run_workflow(", interrupted[0]["resume"]["newSession"])

        # `ready --assistant agy` detects the 90k warm context > 60k budget -> cache-warm (exit 2)
        rdy = ready.evaluate(now_ts=time.time(), assistant="agy")
        self.assertFalse(rdy["ready"])
        self.assertIn("cache-warm", rdy["reasons"])
        self.assertEqual(rdy["warm_tokens"], 90000)

        # Append a CHECKPOINT compaction record -> `ready --assistant agy` becomes ready!
        with open(tp, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "step_index": 6,
                "type": "CHECKPOINT",
                "status": "DONE",
                "created_at": "2026-12-12T21:00:00Z",
                "input_tokens": 2000,
                "cache_read_tokens": 70000,
            }) + "\n")
        os.utime(tp, (old_ts, old_ts))
        rdy2 = ready.evaluate(now_ts=time.time(), assistant="agy")
        self.assertTrue(rdy2["ready"], f"CHECKPOINT compaction should count as ready: {rdy2}")


if __name__ == "__main__":
    unittest.main()
