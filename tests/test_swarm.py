import argparse
from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import swarm  # noqa: E402


class SwarmTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "demo" / "run"
        self.book = self.root / "book.json"
        self.steps = [
            {"label": "one", "prompt": "first"},
            {"label": "two", "prompt": "second"},
            {"label": "three", "prompt": "combine", "needs": ["one", "two"]},
        ]
        self.write()
        env = patch.dict(os.environ, BATON_RUN_ROOT=str(self.root), CODEX_HOME=str(self.root),
                         CODEX_SANDBOX_NETWORK_DISABLED="0", BATON_CODEX_WORKER="",
                         PATH=f"{self.root}:{os.environ['PATH']}")
        env.start()
        self.addCleanup(env.stop)
        codex = self.root / "codex"
        codex.write_text("""#!/usr/bin/env python3
import os, sys
from pathlib import Path
assert sys.argv[1:6] == ['exec', '--ephemeral', '--sandbox', 'read-only', '--output-last-message']
assert sys.argv[7:] == ['-']
assert os.environ['BATON_CODEX_WORKER'] == '1'
root = Path(__file__).parent
prompt = sys.stdin.read().splitlines()
name = prompt[1]
with (root / 'calls').open('a') as f:
    print(name, file=f)
if name == 'second' and (root / 'fail').exists():
    sys.exit(2)
Path(sys.argv[6]).write_text(prompt[-1] if name == 'combine' else name)
""")
        codex.chmod(0o700)

    def write(self):
        self.book.write_text(json.dumps(dict(workflow="demo", steps=self.steps)))

    def invoke(self, *args):
        parser = argparse.ArgumentParser()
        swarm.add_parser(parser.add_subparsers())
        ns = parser.parse_args(["swarm", str(self.book), "--run-id", "run", *args])
        self.out, self.err = io.StringIO(), io.StringIO()
        with redirect_stdout(self.out), redirect_stderr(self.err):
            return ns.fn(ns)

    def test_resume_barrier_and_binding(self):
        fail = self.root / "fail"
        fail.touch()
        self.assertEqual(self.invoke(), 1)
        meta = self.folder / "_run.json"
        self.assertEqual(json.loads(meta.read_text())["status"], "failed")
        self.assertEqual(len(list(self.folder.glob("one-*.json"))), 1)
        fail.unlink()
        self.assertEqual(self.invoke("--width", "1"), 0, self.err.getvalue())
        self.assertEqual(json.loads(json.loads(self.out.getvalue())["three"]),
                         {"one": "first", "two": "second"})
        self.assertEqual(self.invoke(), 0)
        self.assertEqual(json.loads(meta.read_text())["status"], "completed")
        self.steps[0]["prompt"] = "changed"
        self.write()
        self.assertEqual(self.invoke(), 1)
        self.assertCountEqual((self.root / "calls").read_text().splitlines(),
                              ["first", "second", "second", "combine"])

    def test_reject_unusable_output(self):
        self.steps = [{"label": "notice", "prompt": "You've hit your usage limit."}]
        self.write()
        self.assertEqual(self.invoke(), 1)
        self.assertFalse(list(self.folder.glob("notice-*.json")))
        for answer in ("", " ", None, "HTTP 429", "Rate limit reached"):
            self.assertFalse(swarm._valid(answer))

    def test_validation_before_launch(self):
        self.assertEqual(self.invoke("--dry-run"), 0)
        self.assertEqual(self.invoke("--run-id", "../outside"), 1)
        for needs in (["one"], ["two"], "one", [[]]):
            self.steps[0]["needs"] = needs
            self.write()
            self.assertEqual(self.invoke(), 1)
        self.assertFalse(self.folder.exists())
        self.assertFalse((self.root / "calls").exists())

    def test_active_run_and_nested_workers_refused(self):
        import fcntl

        self.folder.mkdir(parents=True)
        with (self.folder / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.invoke(), 1)
            self.assertIn("already active", self.err.getvalue())
        with patch.dict(os.environ, BATON_CODEX_WORKER="1"):
            self.assertEqual(self.invoke(), 1)
            self.assertIn("nested", self.err.getvalue())
        self.assertFalse((self.root / "calls").exists())

    def test_width_and_order(self):
        import threading

        gate = threading.Barrier(2, timeout=3)
        self.steps = [{"label": f"s{i}", "prompt": str(i)} for i in range(6)]
        self.write()

        def worker(step, inputs, folder, cancel, assistant):
            gate.wait()
            return step["label"]

        with patch.object(swarm, "_step", worker):
            self.assertEqual(self.invoke("--width", "2"), 0)
        self.assertEqual(list(json.loads(self.out.getvalue())), [s["label"] for s in self.steps])

    def test_task_change_requires_new_run(self):
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)
        task = self.root / "BATON_TASK.md"
        task.write_text("first scope")
        self.assertEqual(self.invoke(), 0)
        task.write_text("changed scope")
        self.assertEqual(self.invoke(), 1)
        task.unlink()
        self.assertEqual(self.invoke(), 1)

    def test_native_relay_resume_and_replay(self):
        self.assertEqual(self.invoke("--relay"), 0)
        first, second = json.loads(self.out.getvalue())["requests"]
        self.assertEqual(self.invoke("--relay"), 0)
        self.assertEqual(json.loads(self.out.getvalue())["requests"], [first, second])
        self.assertEqual(self.invoke(), 1)
        def submit(request, answer):
            with patch("sys.stdin", io.StringIO(answer)):
                return self.invoke("--relay", "--submit", request["key"])
        self.assertEqual(submit(second, "HTTP 429"), 1)
        self.assertEqual(submit(second, "right"), 0)
        self.assertEqual(submit(second, "overwrite"), 1)
        self.assertEqual(submit(first, "left"), 0)
        final, = json.loads(self.out.getvalue())["requests"]
        self.assertIn('"two": "right"', final["prompt"])
        self.assertEqual(submit(final, "done"), 0)
        self.assertEqual(json.loads(self.out.getvalue())["status"], "completed")
        self.assertFalse((self.root / "calls").exists())

    def test_relay_batch_and_duplicate_final(self):
        self.steps = [dict(label=k, prompt=k, needs=["a"] if k in "bc" else []) for k in "abcd"]
        self.write()
        self.assertEqual(self.invoke("--relay"), 0)
        a, d = json.loads(self.out.getvalue())["requests"]
        def submit(req):
            with patch("sys.stdin", io.StringIO("answer")):
                return self.invoke("--relay", "--submit", req["key"])
        self.assertEqual(submit(a), 0)
        self.assertEqual(json.loads(self.out.getvalue())["requests"], [d])
        self.assertEqual(submit(d), 0)
        b, c = json.loads(self.out.getvalue())["requests"]
        self.assertEqual(submit(c), 0)
        self.assertEqual(submit(b), 0)
        self.assertEqual(submit(b), 1)
        self.assertEqual(json.loads((self.folder / "_run.json").read_text())["status"], "completed")

    def test_git_review_input_change(self):
        import subprocess
        repo = self.root / "repo"
        repo.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(repo)
        subprocess.run(["git", "init", "-q"], check=True)
        source = repo / "app.py"
        source.write_text("old")
        self.assertEqual(self.invoke("--relay"), 0)
        source.write_text("new")
        self.assertEqual(self.invoke("--relay"), 1)
        source.write_text("old")
        subprocess.run(["git", "add", "app.py"], check=True)
        self.assertEqual(self.invoke("--relay"), 1)

    def test_cancel_blocked_worker(self):
        import threading
        (self.root / "codex").write_text("#!/bin/sh\nexec sleep 15\n")
        stop = threading.Event()
        stop.set()
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            swarm._step(self.steps[0], {}, self.folder, stop)
        self.assertFalse(self.folder.exists())

    def test_auto_and_cross_run_answer_isolation(self):
        with patch.dict(os.environ, CODEX_SANDBOX_NETWORK_DISABLED="1"):
            self.assertEqual(self.invoke(), 1)
            self.assertFalse(self.folder.exists())
            self.assertEqual(self.invoke("--auto"), 0)
            key = json.loads(self.out.getvalue())["requests"][0]["key"]
            self.assertEqual(self.invoke("--auto", "--run-id", "other"), 0)
            self.assertNotEqual(key, json.loads(self.out.getvalue())["requests"][0]["key"])
            with patch("sys.stdin", io.StringIO("wrong run")):
                self.assertEqual(self.invoke("--run-id", "other", "--relay", "--submit", key), 1)
        self.assertEqual(self.invoke("--auto"), 0)
        self.assertEqual(json.loads(self.out.getvalue())["requests"][0]["key"], key)
        self.assertFalse((self.root / "calls").exists())

    def test_failed_direct_to_native(self):
        (self.root / "fail").touch()
        self.assertEqual(self.invoke(), 1)
        with patch.dict(os.environ, CODEX_SANDBOX_NETWORK_DISABLED="1"):
            self.assertEqual(self.invoke("--take-over"), 0, self.err.getvalue())
            request, = json.loads(self.out.getvalue())["requests"]
            self.assertEqual(request["label"], "two")
            self.assertEqual(self.invoke("--take-over"), 1)
            with patch("sys.stdin", io.StringIO("recovered")):
                self.assertEqual(self.invoke("--relay", "--submit", request["key"]), 0)
            prompt = json.loads(self.out.getvalue())["requests"][0]["prompt"]
            self.assertIn('"one": "first"', prompt)
            self.assertIn('"two": "recovered"', prompt)
        self.assertEqual(len((self.root / "calls").read_text().splitlines()), 2)

    def test_auto_completed_cache_never_launches_blocked_workers(self):
        self.assertEqual(self.invoke(), 0)
        calls = (self.root / "calls").read_text()
        with patch.dict(os.environ, CODEX_SANDBOX_NETWORK_DISABLED="1"):
            self.assertEqual(self.invoke("--auto"), 0)
            next(self.folder.glob("one-*.json")).unlink()
            self.assertEqual(self.invoke("--auto"), 1)
            self.assertIn("Incomplete cache", self.err.getvalue())
        self.assertEqual((self.root / "calls").read_text(), calls)
        self.assertEqual(json.loads((self.folder / "_run.json").read_text())["status"], "completed")

    def test_watch_shows_only_progress(self):
        from baton.watch import codex_frame
        self.assertEqual(self.invoke("--relay"), 0)
        first = json.loads(self.out.getvalue())["requests"][0]
        with patch("sys.stdin", io.StringIO("sensitive answer")):
            self.assertEqual(self.invoke("--relay", "--submit", first["key"]), 0)
        view = codex_frame(self.root)
        self.assertIn("demo/run  relay  waiting  1/3 checkpoints", view)
        self.assertNotIn("sensitive", view)
        self.assertNotIn("second", view)

    def test_worker_round_trip(self):
        from test_brief import run_cli
        self.assertEqual(self.invoke("--relay"), 0)
        first, second = json.loads(self.out.getvalue())["requests"]
        cmd = ["worker", "demo", "run", first["key"]]
        self.assertEqual(json.loads(run_cli(cmd)[1]), first)
        self.assertEqual(run_cli(cmd + ["--report"], "HTTP 429")[0], 1)
        code, out, error = run_cli(cmd + ["--report"], "first finding")
        self.assertEqual(code, 0, error)
        digest = json.loads(out)["digest"]
        self.assertEqual(run_cli(cmd + ["--report"], "oops")[0], 1)
        self.assertEqual(run_cli(cmd + ["--accept", "wrong"])[0], 1)
        self.assertEqual(run_cli(cmd + ["--reject", digest])[0], 0)
        self.assertEqual(run_cli(cmd + ["--report"], "corrected")[0], 0)
        self.assertEqual(run_cli(cmd + ["--accept", digest])[0], 1)
        info = json.loads(run_cli(cmd + ["--inspect"])[1])
        self.assertEqual(info["answer"], "corrected")
        self.assertEqual(self.invoke("--relay"), 0)
        self.assertTrue(json.loads(self.out.getvalue())["requests"][0]["pending_review"])
        from baton.watch import codex_frame
        self.assertIn("1 awaiting review", codex_frame(self.root))
        code, out, error = run_cli(cmd + ["--accept", info["digest"]])
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(out)["requests"], [second])
        self.assertEqual(run_cli(cmd + ["--accept", info["digest"]])[0], 1)
        self.assertFalse(list(self.folder.glob("_draft-*")))
        self.assertEqual(run_cli(["worker", "..", "run", first["key"]])[0], 1)
        self.assertEqual(run_cli(["worker", "demo", "run", "../other", "--report"], "x")[0], 1)
        self.assertFalse((self.root / "calls").exists())

    def test_worker_checks_input_changes(self):
        from test_brief import run_cli
        self.assertEqual(self.invoke("--relay"), 0)
        key = json.loads(self.out.getvalue())["requests"][0]["key"]
        args = ["worker", "demo", "run", key]
        self.steps[0]["prompt"] = "changed"
        self.write()
        self.assertEqual(run_cli(args)[0], 1)
        self.assertEqual(run_cli(args + ["--report"], "old answer")[0], 1)

    def test_conflicting_submission_and_damaged_draft(self):
        import hashlib
        from test_brief import run_cli
        self.assertEqual(self.invoke("--relay"), 0)
        key = json.loads(self.out.getvalue())["requests"][0]["key"]
        cmd = ["worker", "demo", "run", key]
        self.assertEqual(run_cli(cmd + ["--report"], "original")[0], 0)
        with patch("sys.stdin", io.StringIO("conflict")):
            self.assertEqual(self.invoke("--relay", "--submit", key), 1)
        self.assertEqual(json.loads(run_cli(cmd + ["--inspect"])[1])["answer"], "original")
        draft = self.folder / f"_draft-{key}.json"
        draft.write_bytes(b"{")
        digest = hashlib.sha256(b"{").hexdigest()
        code, _, err = run_cli(cmd + ["--inspect"])
        self.assertEqual(code, 1)
        self.assertIn(digest, err)
        self.assertEqual(run_cli(cmd + ["--reject", "wrong"])[0], 1)
        self.assertTrue(draft.exists())
        self.assertEqual(run_cli(cmd + ["--reject", digest])[0], 0)
        self.assertEqual((self.folder / f"_damaged-{digest}.bin").read_bytes(), b"{")
        self.assertEqual(run_cli(cmd + ["--report"], "recovered")[0], 0)

    def test_crash_after_worker_checkpoint(self):
        from test_brief import run_cli
        self.assertEqual(self.invoke("--relay"), 0)
        first, second = json.loads(self.out.getvalue())["requests"]
        cmd = ["worker", "demo", "run", first["key"]]
        digest = json.loads(run_cli(cmd + ["--report"], "verified")[1])["digest"]
        save = swarm._save

        def crash(path, data):
            if path.name == "_run.json":
                raise OSError("disk full")
            save(path, data)

        with patch.object(swarm, "_save", crash):
            self.assertEqual(run_cli(cmd + ["--accept", digest])[0], 1)
        self.assertTrue(list(self.folder.glob("_draft-*")))
        self.assertEqual(self.invoke("--relay"), 0)
        self.assertFalse(list(self.folder.glob("_draft-*")))
        self.assertEqual(json.loads(self.out.getvalue())["requests"], [second])
        self.assertEqual(run_cli(cmd + ["--accept", digest])[0], 1)

    def test_submit_reads_before_acquiring_run_lock(self):
        from test_brief import run_cli
        self.assertEqual(self.invoke("--relay"), 0)
        first, second = json.loads(self.out.getvalue())["requests"]
        cmd = ["worker", "demo", "run", second["key"], "--report"]
        test = self

        class SlowInput:
            def read(self):
                test.assertFalse(swarm.active(test.folder))
                test.assertEqual(run_cli(cmd, "second answer")[0], 0)
                return "first answer"

        with patch("sys.stdin", SlowInput()):
            self.assertEqual(self.invoke("--relay", "--submit", first["key"]), 0)
        self.assertTrue(json.loads(self.out.getvalue())["requests"][0]["pending_review"])
