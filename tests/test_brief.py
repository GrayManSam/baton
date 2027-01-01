import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import brief, cli  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
BASIC = FIX / "transcripts" / "session-basic.jsonl"
SESSION = "0f3c2a1e-0000-4000-8000-000000000001"
NOW = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
VARS = (
    "CLAUDE_CONFIG_DIR",
    "GEMINI_CONFIG_DIR",
    "AGY_CONFIG_DIR",
    "AGY_APP_DATA_DIR",
    "BATON_RUN_ROOT",
    "BATON_STATE",
    "CLAUDE_CODE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_HOME",
    "CODEX_THREAD_ID",
    "BATON_SLOT",
)


class Env:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.old = {k: os.environ.get(k) for k in VARS}
        for k in VARS:
            os.environ.pop(k, None)
        os.environ["CODEX_HOME"] = str(self.root / "codex")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.root / "claude")
        os.environ["GEMINI_CONFIG_DIR"] = str(self.root / "gemini")
        os.environ["AGY_CONFIG_DIR"] = str(self.root / "gemini" / "config")
        os.environ["AGY_APP_DATA_DIR"] = str(self.root / "gemini" / "antigravity-cli")
        os.environ["BATON_RUN_ROOT"] = str(self.root / "runs")
        os.environ["BATON_STATE"] = str(self.root / "state")

    def close(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()


def run_cli(argv, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("sys.stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def lines_of(path):
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip().startswith("{") and x.strip().endswith("}")]


class Base(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.root = self.env.root

    def tearDown(self):
        self.env.close()

    def project(self, name="proj"):
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def put_brief(self, cwd, session, written, body="## Goal\nShip it.\n"):
        p = brief.briefs_dir() / brief.project_key(str(cwd)) / "latest.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"<!-- baton:brief v1 session={session} written={written.isoformat()} -->\n# Handoff: x\n\n{body}")
        return p


class SnapTest(Base):
    def test_snap_matches_golden(self):
        snap = brief.snapshot(BASIC, now=NOW)
        golden = json.loads((FIX / "snap-basic.golden.json").read_text())
        self.assertEqual(snap, golden)

    def test_edit_tools_are_found_and_read_is_not(self):
        snap = brief.snapshot(BASIC, now=NOW)
        self.assertEqual(snap["files_edited"], ["/home/user/proj/notes/plan.md", "/home/user/proj/analysis.ipynb",
                                                "/home/user/proj/src/parser.py"])
        self.assertNotIn("/home/user/proj/README.md", snap["files_edited"])
        self.assertNotIn("/home/user/proj/sidechain-only.txt", snap["files_edited"], "subagent records are not the session's edits")

    def test_run_ids_come_from_workflow_args(self):
        runs = brief.snapshot(BASIC, now=NOW)["runs"]
        self.assertEqual([(r["workflow"], r["runId"]) for r in runs], [("docs-pass", "2026-01-01-docs"), ("relay", "r-2")])
        self.assertEqual(runs[0]["wfRunId"], "wf_abc123-def", "the runtime's id comes from the tool result")

    def test_redactor(self):
        self.assertEqual(brief.redact("key sk-ant-abcdefghijklmnop end"), "key [redacted] end")
        self.assertEqual(brief.redact("ghp_abcdefghijklmnopqrstuvwxyz0123"), "[redacted]")
        self.assertEqual(brief.redact("export API_KEY=abc123 and DB_PASSWORD='x y'"), "export API_KEY=[redacted] and DB_PASSWORD=[redacted]")
        self.assertEqual(brief.redact("api_key=abc"), "api_key=[redacted]", "lower case too: better too much than too little")
        self.assertEqual(brief.redact("plain text, size=10 branch=main"), "plain text, size=10 branch=main")
        todo = brief.snapshot(BASIC, now=NOW)["todos"][1]["text"]
        self.assertEqual(todo, "Rotate key API_KEY=[redacted] before release")

    def test_unknown_records_and_bad_lines_are_ignored(self):
        t = self.root / "t.jsonl"
        t.write_text("\n".join([
            '{"type":"brand-new-kind","sessionId":"s1","tool_use":1,"message":{"content":[{"type":"tool_use","name":"Write","input":{"file_path":"/x"}}]}}',
            "[1, 2]", "not json at all \"tool_use\"", '{"type":"assistant","message":{"content":"text"}}',
        ]) + "\n")
        snap = brief.snapshot(t, cwd=str(self.root), now=NOW)
        self.assertEqual(snap["files_edited"], [])
        self.assertEqual(snap["session"], "s1")

    def test_context_is_the_newest_nonzero_usage(self):
        self.assertEqual(brief.snapshot(BASIC, now=NOW)["context_tokens"], 32000)

    def test_snap_cli_writes_under_state_dir(self):
        code, out, _ = run_cli(["brief", "snap", "--transcript", str(BASIC)])
        self.assertEqual(code, 0)
        p = Path(out.strip())
        self.assertEqual(p, self.root / "state" / "briefs" / "-home-user-proj" / f"{SESSION}.snap.json")
        self.assertEqual(json.loads(p.read_text())["session"], SESSION)

    def test_snap_finds_a_transcript_by_session(self):
        d = self.root / "claude" / "projects" / "-home-user-proj"
        d.mkdir(parents=True)
        (d / f"{SESSION}.jsonl").write_text(BASIC.read_text())
        code, out, _ = run_cli(["brief", "snap", "--session", SESSION, "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["runs"][0]["runId"], "2026-01-01-docs")
        self.assertEqual(run_cli(["brief", "snap", "--session", "nope"])[0], 1)


SECTIONS = """# Handoff
## Goal
Parser accepts the new format.
## Decisions
- keep the old reader -- users depend on it
## Files
- model-written, must be dropped
## Owner said
- no new dependencies
## Open tasks
- [ ] run the docs pass
"""


class WriteShowTest(Base):
    def write(self, cwd, text=SECTIONS, *extra):
        return run_cli(["brief", "write", "--cwd", str(cwd), *extra], stdin=text)

    def test_write_merges_snapshot_in_order(self):
        cwd = self.project()
        snap = brief.snapshot(BASIC, cwd=str(cwd), now=NOW)
        brief.write_snap(snap)
        code, out, err = self.write(cwd)
        self.assertEqual(code, 0, err)
        text = (brief.briefs_dir() / brief.project_key(str(cwd)) / "latest.md").read_text()
        heads = [x[3:] for x in text.splitlines() if x.startswith("## ")]
        self.assertEqual(heads, ["Goal", "Decisions", "Open tasks", "Runs", "Files", "Repo", "Owner said"])
        self.assertIn(f"from session {SESSION[:8]}", text)
        self.assertIn("docs-pass runId=2026-01-01-docs", text)
        self.assertIn("baton runs docs-pass 2026-01-01-docs --resume-hint", text)
        self.assertNotIn("model-written", text)
        self.assertTrue(text.startswith(f"<!-- baton:brief v1 session={SESSION} "))

    def test_cap_is_enforced_and_reported(self):
        cwd = self.project()
        big = "## State\n" + "\n".join(f"line {i} " + "x" * 60 for i in range(400)) + "\n"
        code, out, err = self.write(cwd, big, "--max-bytes", "2048")
        self.assertEqual(code, 0)
        p = Path(out.split(" (")[0])
        self.assertLessEqual(len(p.read_bytes()), 2048)
        self.assertIn("[baton: brief truncated at 2048 bytes", p.read_text())
        self.assertIn("bytes were cut", err)

    def test_previous_brief_is_archived(self):
        cwd = self.project()
        self.write(cwd, "## Goal\nfirst\n")
        with mock.patch.object(brief, "now_utc", return_value=NOW + dt.timedelta(minutes=5)):
            self.write(cwd, "## Goal\nsecond\n")
        kdir = brief.briefs_dir() / brief.project_key(str(cwd))
        archived = list((kdir / "archive").glob("*.md"))
        self.assertEqual(len(archived), 1)
        self.assertIn("first", archived[0].read_text())
        self.assertIn("second", (kdir / "latest.md").read_text())

    def test_decisions_over_ten_go_to_archive_md(self):
        cwd = self.project()
        self.write(cwd, "## Decisions\n" + "\n".join(f"- d{i} -- r" for i in range(13)) + "\n")
        kdir = brief.briefs_dir() / brief.project_key(str(cwd))
        latest = (kdir / "latest.md").read_text()
        self.assertIn("- d9 -- r", latest)
        self.assertNotIn("- d10 -- r", latest)
        self.assertIn("- d12 -- r", (kdir / "archive.md").read_text())

    def test_write_is_atomic(self):
        cwd = self.project()
        self.write(cwd, "## Goal\nsafe\n")
        latest = brief.briefs_dir() / brief.project_key(str(cwd)) / "latest.md"
        before = latest.read_text()
        real = os.replace

        def boom(src, dst):
            if str(dst).endswith("latest.md"):
                raise KeyboardInterrupt("killed between write and rename")
            return real(src, dst)

        with mock.patch.object(brief.os, "replace", boom), self.assertRaises(KeyboardInterrupt):
            self.write(cwd, "## Goal\nhalf-written\n")
        self.assertEqual(latest.read_text(), before)
        self.assertTrue(list(latest.parent.glob("latest.md.tmp*")), "the tmp file is what is left behind")

    def test_show_resolves_the_nearest_ancestor(self):
        cwd = self.project()
        deep = cwd / "a" / "b"
        deep.mkdir(parents=True)
        self.write(cwd, "## Goal\nfrom the top\n")
        code, out, _ = run_cli(["brief", "show", "--cwd", str(deep)])
        self.assertEqual(code, 0)
        self.assertIn("from the top", out)
        self.assertNotIn("baton:brief", out, "the machine header is not shown")
        code, out, _ = run_cli(["brief", "show", "--cwd", str(deep), "--format", "prompt"])
        self.assertTrue(out.startswith("A previous session left this handoff brief"))
        code, out, _ = run_cli(["brief", "show", "--cwd", str(deep), "--format", "json"])
        self.assertEqual(set(json.loads(out)), {"path", "session", "written", "age_s", "text", "snapshot"})
        self.assertEqual(run_cli(["brief", "show", "--cwd", str(self.project("other"))])[0], 1)


class HookTest(Base):
    def hook(self, event, payload):
        stdin = payload if isinstance(payload, str) else json.dumps(payload)
        return run_cli(["brief", "hook", event], stdin=stdin)

    def test_session_start_injects_for_startup_and_clear(self):
        cwd = self.project()
        self.put_brief(cwd, "old-session", brief.now_utc() - dt.timedelta(hours=1))
        for source in ("startup", "clear"):
            code, out, err = self.hook("session-start", {"session_id": "new", "source": source, "cwd": str(cwd)})
            self.assertEqual((code, err), (0, ""))
            data = json.loads(out)
            self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "SessionStart")
            self.assertIn("Ship it.", data["hookSpecificOutput"]["additionalContext"])

    def test_session_start_is_silent_otherwise(self):
        cwd = self.project()
        self.put_brief(cwd, "old-session", brief.now_utc() - dt.timedelta(hours=1))
        for source in ("resume", "compact"):
            self.assertEqual(self.hook("session-start", {"session_id": "new", "source": source, "cwd": str(cwd)}), (0, "", ""))
        self.assertEqual(self.hook("session-start", {"session_id": "old-session", "source": "startup", "cwd": str(cwd)}), (0, "", ""))
        stale = self.project("stale")
        self.put_brief(stale, "old-session", brief.now_utc() - dt.timedelta(hours=25))
        self.assertEqual(self.hook("session-start", {"session_id": "new", "source": "startup", "cwd": str(stale)}), (0, "", ""))
        self.assertEqual(self.hook("session-start", {"session_id": "new", "source": "startup", "cwd": str(self.project("none"))}), (0, "", ""))

    def test_malformed_stdin_exits_zero_silently(self):
        for bad in ("", "{not json", "[]", "null", '"text"', '{"cwd": 5, "source": "startup"}'):
            for event in ("session-start", "stop", "pre-compact", "post-compact"):
                self.assertEqual(self.hook(event, bad), (0, "", ""), (event, bad))

    def test_internal_error_exits_zero_silently(self):
        cwd = self.project()
        with mock.patch.object(brief, "find_brief", side_effect=RuntimeError("boom")):
            self.assertEqual(self.hook("session-start", {"session_id": "n", "source": "startup", "cwd": str(cwd)}), (0, "", ""))

    def test_stop_and_compact_hooks_snapshot(self):
        cwd = self.project()
        for event in ("stop", "pre-compact", "post-compact"):
            code, out, err = self.hook(event, {"session_id": SESSION, "transcript_path": str(BASIC), "cwd": str(cwd)})
            self.assertEqual((code, out, err), (0, "", ""))
        p = brief.briefs_dir() / brief.project_key(str(cwd)) / f"{SESSION}.snap.json"
        self.assertEqual(json.loads(p.read_text())["cwd"], str(cwd))


class SkillTest(Base):
    def test_skill_prints_and_installs(self):
        code, out, _ = run_cli(["skill"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("---\nname: baton-handoff\n"))
        self.assertIn("baton brief write", out)
        run_cli(["skill", "--write"])
        p = self.root / "claude" / "skills" / "baton-handoff" / "SKILL.md"
        self.assertEqual(p.read_text(), out)


if __name__ == "__main__":
    unittest.main()
