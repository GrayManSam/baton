import hashlib
import json
import os

from test_brief import Base, run_cli
from baton import agy, gemini_sessions, ready


class GeminiSessions(Base):
    def setUp(self):
        super().setUp()
        self.cwd = str(self.project("test project"))
        self.chats = agy.gemini_dir() / "tmp" / "test-project" / "chats"
        self.chats.mkdir(parents=True)
        (self.chats.parent / ".project_root").write_text(self.cwd)
        self.meta = dict(sessionId="abc", projectHash=hashlib.sha256(self.cwd.encode()).hexdigest(), kind="main")
        self.path = self.chats / "session-date-abc.jsonl"

    def record(self, *rows):
        with self.path.open("a") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

    def test_discovery_and_updates(self):
        self.record(self.meta, {"$set": {"sessionId": "new-id"}})
        self.assertTrue(gemini_sessions.is_transcript(self.path))
        self.assertEqual(gemini_sessions.find(None, self.cwd), self.path)
        self.assertIsNone(gemini_sessions.find(None, str(self.root)))
        self.assertIsNone(gemini_sessions.find("abc", None))
        self.assertEqual(gemini_sessions.find("new-id", None), self.path)
        self.assertEqual(gemini_sessions.parse(self.path)["session"], "new-id")
        (self.chats.parent / ".project_root").write_text("/wrong")
        self.assertIsNone(gemini_sessions.parse(self.path)["cwd"])
        self.path.write_text('{"sessionId":"not-gemini","type":"user"}')
        self.assertFalse(gemini_sessions.is_transcript(self.path))

    def test_only_successful_files_no_content(self):
        def call(name, path, status):
            return dict(name=name, status=status, args=dict(file_path=path, content="private"), result="private")
        self.record(self.meta, dict(id="a", type="user", content="private"),
                    dict(id="b", type="gemini", tokens=None),
                    dict(id="b", type="gemini", tokens=dict(input=90, cached=45), toolCalls=[
                        call("write_file", "a.py", "success"), call("replace", "b.py", "success"),
                        call("read_file", "private", "success"), call("write_file", "private", "error"),
                        call("replace", "a.py", "success"), None]))
        with self.path.open("a") as out:
            out.write('{"truncated":')
        facts = gemini_sessions.parse(self.path)
        self.assertEqual(facts["files_edited"], ["a.py", "b.py"])
        self.assertEqual(facts["context_tokens"], 90)
        self.assertNotIn("private", json.dumps(facts))

    def test_history_changes(self):
        def msg(key, count):
            return dict(id=key, type="gemini", tokens={"input": count})
        self.record(self.meta, msg("a", 1), msg("b", 2), msg("a", 3))
        self.assertEqual(gemini_sessions.parse(self.path)["context_tokens"], 2)
        self.record({"$rewindTo": "b"})
        self.assertEqual(gemini_sessions.parse(self.path)["context_tokens"], 3)
        self.record({"$set": {"messages": [msg("c", 4), msg("d", 5)]}},
                    {"$patch": {"orderIds": ["d", "c"]}})
        self.assertEqual(gemini_sessions.parse(self.path)["context_tokens"], 4)
        self.record({"$patch": {"removeIds": ["c"]}})
        self.assertEqual(gemini_sessions.parse(self.path)["context_tokens"], 5)

    def test_legacy_cli(self):
        path = self.path.with_suffix(".json")
        path.write_text(json.dumps(dict(self.meta, messages=[dict(type="gemini", tokens=dict(input=62000))]), indent=2))
        self.assertEqual(gemini_sessions.find(None, self.cwd), path)
        self.assertEqual(gemini_sessions.parse(path)["cwd"], self.cwd)
        code, out, _ = run_cli(["ready", "--assistant", "gemini", "--quiet-seconds", "0", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["reasons"], ["cache-warm"])

    def test_child_busy_only(self):
        self.record(self.meta, dict(type="gemini", tokens=dict(input=40000)))
        os.utime(self.path, (900, 900))
        child = self.chats / "abc" / "child.jsonl"
        child.parent.mkdir()
        child.write_text(json.dumps(dict(self.meta, kind="subagent", sessionId="child")) +
                         '\n{"type":"gemini","tokens":{"input":50000}}\n')
        os.utime(child, (999, 999))
        self.assertEqual(gemini_sessions.find(None, self.cwd), self.path)
        for assistant in ("gemini", "all"):
            result = ready.evaluate(assistant=assistant, now_ts=1000)
            self.assertEqual(result["reasons"], ["busy"])
            self.assertEqual(result["warm_tokens"], 40000)
            self.assertEqual(result["warm_conversations"], 1)

    def test_migrated_chat_counted_once(self):
        old = self.path.with_suffix(".json")
        old.write_text(json.dumps(dict(self.meta, messages=[dict(type="gemini", tokens=dict(input=60000))])))
        self.record(self.meta, dict(type="gemini", tokens=dict(input=40000)))
        os.utime(old, (900, 900))
        os.utime(self.path, (910, 910))
        report = ready.evaluate(assistant="gemini", now_ts=1000)
        self.assertEqual(report["warm_tokens"], 40000)
        self.assertEqual(report["warm_conversations"], 1)
        self.assertTrue(report["ready"])

    def test_snap_cli(self):
        self.record(self.meta, dict(id="a", type="gemini", content="private", tokens=dict(input=62000)))
        code, out, err = run_cli(["brief", "snap", "--assistant", "gemini", "--session", "abc", "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["context_tokens"], 62000)
        self.assertNotIn("private", out)
