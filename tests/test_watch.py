import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import watch  # noqa: E402


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


class Watch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.wf = Path(self.tmp.name) / "proj" / "sess" / "subagents" / "workflows" / "wf_1"
        self.wf.mkdir(parents=True)
        now = time.time()
        j = [{"type": "launched"},
             {"type": "started", "agentId": "a1", "label": "build:a", "phase": "Build"},
             {"type": "result", "agentId": "a1", "result": "ok"},
             {"type": "started", "agentId": "a2", "label": "build:b", "phase": "Build"},
             {"type": "started", "agentId": "a3", "label": "baton:load:x", "phase": "Build"},
             {"type": "result", "agentId": "a3", "result": {"value": 1}},
             {"type": "started", "agentId": "a4", "label": "qa", "phase": "QA"},
             {"type": "failed", "agentId": "a4"}]
        (self.wf / "journal.jsonl").write_text("\n".join(json.dumps(x) for x in j))
        for a, t0 in (("a1", now - 300), ("a2", now - 120), ("a3", now - 60), ("a4", now - 50)):
            lines = [{"timestamp": iso(t0), "message": {"content": [{"type": "text", "text": "start"}]}},
                     {"timestamp": iso(t0 + 30), "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "x", "description": "Run kicad-cli ERC"}}]}}]
            (self.wf / f"agent-{a}.jsonl").write_text("\n".join(json.dumps(x) for x in lines))

    def tearDown(self):
        self.tmp.cleanup()

    def test_journal_states(self):
        j = watch.read_journal(self.wf / "journal.jsonl")
        self.assertEqual([(s["label"], s["state"]) for s in j["steps"]],
                         [("build:a", "done"), ("build:b", "running"), ("baton:load:x", "loaded"), ("qa", "failed")])
        self.assertAlmostEqual(j["steps"][0]["end"] - j["steps"][0]["start"], 30, delta=1)

    def test_agent_doing_uses_the_tool_description(self):
        self.assertEqual(watch.agent_doing(self.wf / "agent-a2.jsonl"), "Bash: Run kicad-cli ERC")

    def test_render_live_and_stopped(self):
        j = watch.read_journal(self.wf / "journal.jsonl")
        p = watch.Paint(False)
        out = watch.render(time.time(), [], [j], [], 100, p)
        self.assertIn("Build ●1 ✓1", out)
        self.assertIn("QA ✓0 ✗1", out)
        self.assertIn("↺ 1 reloaded", out)
        self.assertIn("build:b", out)
        self.assertIn("Run kicad-cli ERC", out)
        old = dict(j, updated=time.time() - 3600)
        out2 = watch.render(time.time(), [], [old], [], 100, p)
        self.assertIn("1 stopped workflow(s) hidden", out2)
        out3 = watch.render(time.time(), [], [old], [], 100, p, show_all=True)
        self.assertIn("stopped: Bash", out3)

    def test_relay_runs_link_their_workflow(self):
        root = Path(self.tmp.name) / "relay"
        (root / "r1").mkdir(parents=True)
        (root / "r1" / "status.json").write_text(json.dumps({"runId": "r1", "pid": 999999999, "state": "running", "account": 4, "hops": [], "updatedAt": iso(time.time()), "startedAt": iso(time.time())}))
        log = [{"type": "system", "subtype": "init", "session_id": "s1"},
               {"type": "user", "message": {"content": [{"type": "tool_result", "content": "Workflow launched in background. Run ID: wf_5d98eae1-647\nmore"}]}}]
        (root / "r1" / "session.log").write_text("\n".join(json.dumps(x) for x in log))
        runs = watch.relay_runs(root)
        view = watch.render(time.time(), runs, [], [], 100, watch.Paint(False))
        self.assertIn("hand-offs 0", view)
        self.assertEqual((runs[0]["sessionId"], runs[0]["workflowId"], runs[0]["alive"]), ("s1", "wf_5d98eae1-647", False))


if __name__ == "__main__":
    unittest.main()
