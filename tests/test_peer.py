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
