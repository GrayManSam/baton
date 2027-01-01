"""Run the installed scripts with a local stand-in for AGY's research agent."""
import ast
import asyncio
import json

from test_brief import Base, run_cli
from baton import agy, agy_books, lint, swarm


class AgyWorkbookTest(Base):
    def test_render_and_run_all_bundled_reviews_twice(self):
        books = sorted(swarm.BUNDLED.glob("*.json"))
        self.assertEqual(len(books), 11)
        for path in books:
            with self.subTest(name=path.stem):
                name = "agy-" + path.stem
                script = agy_books.render(path, self.root / "runs")
                self.assertEqual(lint.lint_py_source(script), [])
                code = compile(script, name + ".py", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
                calls = []
                busy = peak = 0

                async def agent(prompt, schema, role, type_name, workspace):
                    nonlocal busy, peak
                    self.assertEqual((type_name, workspace), ("research", "inherit"))
                    self.assertEqual(schema, {"type": "string"})
                    calls.append((role, prompt))
                    busy += 1
                    peak = max(peak, busy)
                    await asyncio.sleep(0)
                    busy -= 1
                    return "finding from " + role

                for _ in range(2):
                    phases, logs = [], []
                    ns = dict(agent=agent, phase=phases.append, log=logs.append, args={"runId": "test"})
                    asyncio.run(eval(code, ns))
                    self.assertIn("finding from verdict", logs)
                    self.assertEqual(ns["BATON_NAME"], name)
                    self.assertEqual(len(phases), 3)
                self.assertEqual(peak, 2)
                steps = swarm.load_workbook(path)["steps"]
                self.assertCountEqual([role for role, _ in calls], [s["label"] for s in steps])
                for step in steps:
                    prompt = dict(calls)[step["label"]]
                    self.assertIn(step["prompt"], prompt)
                    for role in step.get("needs", []):
                        self.assertIn("finding from " + role, prompt)
                meta = json.loads((self.root / "runs" / name / "test" / "_run.json").read_text())
                self.assertEqual(meta["assistant"], "agy")
                self.assertEqual(meta["status"], "completed")

    def test_preview_repeat_and_preserve_custom_scripts(self):
        directory = agy.agy_config_dir() / "workflows"
        args = ["agy-workbooks", "@agentic-systems-pass"]
        code, preview, err = run_cli(args)
        self.assertEqual(code, 0, err)
        self.assertFalse(directory.exists())
        self.assertEqual(run_cli(["agy-workbooks", "../bad", "--write"])[0], 1)
        self.assertEqual(run_cli(args + ["--write"])[0], 0)
        script = directory / "agy-agentic-systems-pass.py"
        self.assertEqual(script.read_text(), preview)
        self.assertIn("1 unchanged", run_cli(args + ["--write"])[1])
        self.assertIn(str(script), run_cli(["runs", script.stem, "test", "--resume-hint"])[1])
        custom = preview + "# my edits\n"
        script.write_text(custom)
        self.assertEqual(run_cli(["agy-workbooks", "--write"])[0], 1)
        self.assertEqual(script.read_text(), custom)
        self.assertEqual(list(directory.iterdir()), [script])
        script.unlink()
        script.symlink_to(self.root / "new-file")
        self.assertEqual(run_cli(args + ["--write"])[0], 1)
        self.assertFalse(script.resolve().exists())

    def test_require_run_id(self):
        book = next(swarm.BUNDLED.glob("*.json"))
        script = agy_books.render(book, self.root / "runs")
        code = compile(script, str(book), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        with self.assertRaisesRegex(ValueError, "runId"):
            asyncio.run(eval(code, dict(args={})))
        self.assertFalse((self.root / "runs").exists())

    def test_interrupted_review_keeps_sibling_and_retries_missing_work(self):
        book = swarm.BUNDLED / "agentic-systems-pass.json"
        name = "agy-" + book.stem
        script = agy_books.render(book, self.root / "runs")
        code = compile(script, name, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        calls = []
        interrupted = True

        async def agent(prompt, role, **kwargs):
            calls.append(role)
            if role == "recovery" and interrupted:
                raise RuntimeError("RESOURCE_EXHAUSTED")
            return "finding " + role

        def run():
            ns = dict(args={"runId": "interruption"}, agent=agent, phase=lambda _: None, log=lambda _: None)
            asyncio.run(eval(code, ns))

        with self.assertRaises(RuntimeError):
            run()
        meta = self.root / "runs" / name / "interruption" / "_run.json"
        self.assertNotEqual(json.loads(meta.read_text()).get("status"), "completed")
        self.assertNotIn("verdict", calls)
        interrupted = False
        calls.clear()
        run()
        self.assertEqual(calls, ["recovery", "verdict"])
        self.assertEqual(json.loads(meta.read_text())["status"], "completed")
