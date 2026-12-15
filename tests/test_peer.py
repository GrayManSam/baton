import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import peer  # noqa: E402


class PeerTests(unittest.TestCase):
    def test_finds_task_and_schema_in_a_subagent_transcript(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "proj" / "sess" / "subagents" / "workflows" / "wf1" / "agent-a1.jsonl"
            f.parent.mkdir(parents=True)
            body = ("dispatch...\n<<<BATON-PEER-TASK r.k1>>>\nBuild the thing.\nLine \"two\".\n<<<END BATON-PEER-TASK r.k1>>>"
                    "\n<<<BATON-PEER-SCHEMA r.k1>>>\n{\"type\":\"object\",\"required\":[\"a\"]}\n<<<END BATON-PEER-SCHEMA r.k1>>>")
            f.write_text(json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": body}]}}) + "\n")
            task, schema = peer.find_task("r.k1", roots=[Path(d)])
            self.assertEqual(task, 'Build the thing.\nLine "two".')
            self.assertEqual(schema["required"], ["a"])
            with self.assertRaises(LookupError):
                peer.find_task("r.other", roots=[Path(d)])

    def test_last_json_skips_leading_prose(self):
        self.assertEqual(peer.last_json('I made it. {"answer":"ok"}'), {"answer": "ok"})
        self.assertEqual(peer.last_json('{"a":1} then {"b":{"c":2}}'), {"b": {"c": 2}})
        self.assertIsNone(peer.last_json("no json here"))

    def test_fits_checks_required_keys(self):
        s = {"type": "object", "required": ["a", "b"]}
        self.assertTrue(peer.fits({"a": 1, "b": 2}, s))
        self.assertFalse(peer.fits({"a": 1}, s))
        self.assertTrue(peer.fits("text", None))

    def test_settings_merge_and_kit_args(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "relay.json"
            cfg.write_text(json.dumps({"peers": {"order": ["grok"], "grok": {"model": "grok-x"}}}))
            s = peer.settings(cfg)
            self.assertEqual(s["grok"]["model"], "grok-x")
            self.assertEqual(s["grok"]["maxParallel"], 3)
            ka = peer.kit_args(cfg)
            self.assertEqual(ka["order"], ["grok"])
            self.assertIn("-m baton", ka["cmd"])
            cfg.write_text(json.dumps({"peers": {"enabled": False}}))
            self.assertIsNone(peer.kit_args(cfg))
            cfg.write_text("{}")
            self.assertIsNone(peer.kit_args(cfg))

    def test_compose_puts_persona_first_and_schema_last(self):
        with tempfile.TemporaryDirectory() as d:
            peer.AGENTS = Path(d)
            (Path(d) / "tester.md").write_text("---\nname: tester\n---\nYou test things.")
            out = peer.compose("Do X.", "tester", {"type": "object", "required": ["a"]})
            self.assertTrue(out.index("You test things.") < out.index("Do X.") < out.index('"required"'))
            self.assertNotIn("name: tester", out)


if __name__ == "__main__":
    unittest.main()


class ReportTests(unittest.TestCase):
    def test_template_lists_blocked_runs_under_needs_you(self):
        from baton import report
        f = {"at": "2026-12-14 21:00 EST", "lanes": {"x": {"accounts": 3, "with_headroom": 1}},
             "peers": {"codex": {"model": "m", "jobs_last_hour": 2, "ok_last_hour": 2, "spent_today_usd": 0,
                                 "daily_cap_usd": None}},
             "runs": [{"run": "r-a", "state": "done", "live": False, "steps": {}, "running_now": [],
                       "started": "1 h ago", "result": {"status": "blocked", "scores": {}, "reasons": ["no signature"]}},
                      {"run": "r-b", "state": "running", "live": True, "steps": {"done": 2, "running": 1},
                       "running_now": ["build"], "started": "5 min ago", "result": None}]}
        md = report.template(f)
        needs = md.split("## Needs you")[1].split("## Progress")[0]
        self.assertIn("r-a", needs)
        self.assertIn("no signature", needs)
        self.assertIn("r-b", md.split("## Progress")[1])
        self.assertIn("1 of 3 accounts", md)
        self.assertEqual(report._headline(md), "r-a needs a decision")
