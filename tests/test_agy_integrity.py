import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from test_agy import agy, exec_agy_kit
from test_brief import Base


class AgyIntegrityTest(Base):
    body = 'return await step("check", {"type": "string"}, "review", "research", "inherit", "flash")'

    def execute(self, answer="ok", body=None, **args):
        async def handler(prompt, options, **kwargs):
            self.assertEqual(options["type_name"], "research")
            self.assertEqual(options["role"], "review")
            self.assertEqual(options["model"], "flash")
            return answer

        return asyncio.run(exec_agy_kit(body or self.body, {"runId": "first", **args}, handler,
                                        self.root / "runs[1]"))

    @property
    def folder(self):
        return self.root / "runs[1]" / "agy-demo" / "first"

    def test_arguments_scope_and_foreign_metadata(self):
        self.assertEqual(self.execute(target="a")[0], "ok")
        self.assertFalse(self.execute(target="a")[1])
        with self.assertRaisesRegex(RuntimeError, "arguments"):
            self.execute(target="b")
        with patch("os.getcwd", return_value="/different"):
            with self.assertRaisesRegex(RuntimeError, "workspace"):
                self.execute(target="a")
        path = self.folder / "_run.json"
        old = json.loads(path.read_text())
        path.write_text(json.dumps(dict(old, assistant="codex")))
        with self.assertRaisesRegex(RuntimeError, "assistant"):
            self.execute(target="a")
        path.write_text("{")
        with self.assertRaisesRegex(RuntimeError, "unreadable"):
            self.execute(target="a")
        path.unlink()
        with self.assertRaisesRegex(RuntimeError, "without metadata"):
            self.execute(target="a")

    def test_no_limit_or_empty_checkpoint(self):
        for result in (" ", "HTTP 429 Too Many Requests", "Rate limit exceeded", None):
            with self.assertRaisesRegex(RuntimeError, "failed twice"):
                self.execute(result)
            self.assertEqual(list(self.folder.glob("review-*.json")), [])
        self.assertEqual(self.execute()[0], "ok")
        checkpoint = next(self.folder.glob("review-*.json"))
        for raw in ("{bad", '{"value":null}', '{"value":"  "}', '{"value":"HTTP 429"}'):
            checkpoint.write_text(raw)
            result, calls, _ = self.execute()
            self.assertEqual(result, "ok")
            self.assertEqual(len(calls), 1)

    def test_completion_signal_and_write_failure(self):
        with self.assertRaises(TypeError):
            self.execute(object())
        self.assertEqual([p.name for p in self.folder.iterdir()], ["_run.json"])
        self.execute(body=self.body.removeprefix("return ") + "\nbaton_complete()")
        self.assertEqual(json.loads((self.folder / "_run.json").read_text())["status"], "completed")

    def test_unsafe_names_and_broken_markers(self):
        for value in (".", ".."):
            with self.assertRaisesRegex(ValueError, "runId"):
                self.execute(runId=value)
            with self.assertRaisesRegex(ValueError, "workflow name"):
                agy.inject_py(f'META = {{"name": "{value}"}}', agy.kit_py_text())
        for code in (agy.PY_START, agy.PY_END, agy.PY_END + "\n" + agy.PY_START, "agent("):
            with self.assertRaises(ValueError):
                agy.inject_py(code, agy.kit_py_text())

    def test_literals_survive_refresh_and_root_is_escaped(self):
        text = f'"""Read {agy.PY_START} example\n{agy.PY_END} here."""'
        source = text + '\nawait agent("report", {"type": "string"})'
        kit = agy.kit_for_root(Path('/tmp/space "odd" \\name'))
        injected, count = agy.inject_py(source, kit)
        self.assertTrue(injected.startswith(text))
        self.assertEqual(count, 1)
        self.assertEqual(agy.inject_py(injected, kit)[0], injected)

    def test_partial_rerun_clears_previous_completion(self):
        body = self.body.removeprefix("return ") + "\nbaton_complete()"
        self.execute(body=body)
        next(self.folder.glob("review-*.json")).unlink()
        with self.assertRaisesRegex(RuntimeError, "failed twice"):
            self.execute("", body=body)
        self.assertEqual(json.loads((self.folder / "_run.json").read_text())["status"], "failed")
        self.execute(body=body)
        self.assertEqual(json.loads((self.folder / "_run.json").read_text())["status"], "completed")

    def test_failed_multiturn_handle_is_replaced(self):
        attempts = []

        async def handler(prompt, options, turn, standing=""):
            if prompt == "first":
                return "original evidence"
            attempts.append(turn)
            if len(attempts) == 1:
                raise RuntimeError("transport failed")
            return standing

        body = """
review = step("Review", role="review")
schema = {"type": "string"}
await review("first", schema)
return await review("second", schema)
"""
        result, _, _ = asyncio.run(exec_agy_kit(body, {}, handler, self.root / "runs"))
        self.assertEqual(attempts, [2, 1])
        self.assertIn("original evidence", result)
