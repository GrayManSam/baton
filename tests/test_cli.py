import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import cli  # noqa: E402

WORKFLOW = """export const meta = {
  name: 'demo',
  description: 'x',
}

const a = await agent('one', {label: 'a'})
const b = await parallel([() => agent('two'), () => this.agent('no'), () => subagent('no')])
const c = await pipeline(['x', 'y'], item => agent('p:' + item), () => this.parallel('no'))
"""


class Env:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "BATON_RUN_ROOT")}
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "claude")
        os.environ["BATON_RUN_ROOT"] = str(self.root / "runs")

    def close(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.wf = self.env.root / "demo.js"
        self.wf.write_text(WORKFLOW)

    def tearDown(self):
        self.env.close()

    def test_apply_routes_calls_and_barriers_and_is_idempotent(self):
        self.assertEqual(cli.main(["apply", str(self.wf)]), 0)
        once = self.wf.read_text()
        self.assertEqual(cli.main(["apply", str(self.wf)]), 0)
        self.assertEqual(self.wf.read_text(), once)
        body = once.split("// ── end baton kit")[1]
        self.assertIn("await step('one'", body)
        self.assertIn("await stepParallel([() => step('two')", body)
        self.assertIn("await stepPipeline(['x', 'y'], item => step('p:' + item)", body)
        self.assertIn("this.agent('no')", body)
        self.assertIn("this.parallel('no')", body)
        self.assertIn("subagent('no')", body)
        self.assertIn(str(self.env.root / "runs"), once)
        self.assertNotIn("__BATON_RUN_ROOT__", once)
        self.assertNotIn("__BATON_NAME__", once)
        self.assertIn("const BATON_NAME = 'demo'", once)
        self.assertNotIn("meta.name", once)
        self.assertTrue(once.startswith("export const meta = {"))

    def test_backup_keeps_first_original(self):
        cli.main(["apply", str(self.wf)])
        cli.main(["apply", str(self.wf)])
        bk = self.env.root / "claude" / "baton" / "backups" / "demo.js.orig"
        self.assertEqual(bk.read_text(), WORKFLOW)

    def test_missing_meta_fails(self):
        bad = self.env.root / "bad.js"
        bad.write_text("const x = await agent('y')\n")
        self.assertEqual(cli.main(["apply", str(bad)]), 1)
        self.assertEqual(bad.read_text(), "const x = await agent('y')\n")

    @unittest.skipUnless(subprocess.run(["which", "node"], capture_output=True).returncode == 0, "node not installed")
    def test_applied_script_still_parses(self):
        cli.main(["apply", str(self.wf)])
        mjs = self.env.root / "demo.mjs"
        mjs.write_text(self.wf.read_text())
        r = subprocess.run(["node", "--check", str(mjs)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class RulesAndRunsTest(unittest.TestCase):
    def setUp(self):
        self.env = Env()

    def tearDown(self):
        self.env.close()

    def test_rules_write_is_idempotent_and_keeps_existing_text(self):
        md = self.env.root / "claude" / "CLAUDE.md"
        md.parent.mkdir(parents=True)
        md.write_text("# Mine\n\nkeep me\n")
        cli.main(["rules", "--write"])
        cli.main(["rules", "--write"])
        text = md.read_text()
        self.assertTrue(text.startswith("# Mine\n\nkeep me\n"))
        self.assertEqual(text.count(cli.RULES_START), 1)
        self.assertIn("stepParallel()", text)
        self.assertIn("baton doctor", text)

    def test_runs_lists_checkpoints(self):
        d = self.env.root / "runs" / "demo" / "r1"
        d.mkdir(parents=True)
        (d / "a-123.json").write_text('{"value": 1}')
        self.assertEqual(cli.main(["runs"]), 0)
        self.assertEqual(cli.main(["runs", "demo", "r1"]), 0)
        self.assertEqual(cli.main(["runs", "demo", "nope"]), 1)


if __name__ == "__main__":
    unittest.main()
