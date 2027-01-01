import datetime as dt
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import brief, hooks, orgs  # noqa: E402

from test_brief import Base, run_cli  # noqa: E402

ORG_A = "aaaaaaaa-1111-4111-8111-111111111111"
ORG_B = "bbbbbbbb-2222-4222-8222-222222222222"


class OrgBase(Base):
    def sign_in(self, org_uuid, name="Someone's Organization", email="someone@example.com"):
        """Write .claude.json the way Claude Code does, inside CLAUDE_CONFIG_DIR."""
        d = Path(os.environ["CLAUDE_CONFIG_DIR"])
        d.mkdir(parents=True, exist_ok=True)
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "organizationUuid": org_uuid, "organizationName": name, "emailAddress": email}}))

    def hook(self, event, payload):
        return run_cli(["brief", "hook", event], stdin=json.dumps(payload))


class CurrentOrgTest(OrgBase):
    def test_label_is_the_uuid_prefix_and_nothing_else(self):
        self.sign_in(ORG_A)
        self.assertEqual(orgs.current_org(), "aaaaaaaa")

    def test_missing_or_broken_config_reads_as_none(self):
        self.assertIsNone(orgs.current_org())
        Path(os.environ["CLAUDE_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True)
        (Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json").write_text("{not json")
        self.assertIsNone(orgs.current_org())


class LedgerTest(OrgBase):
    def test_observe_reports_a_change_only_after_a_first_sighting(self):
        st, t0 = brief.state_dir(), dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
        self.assertEqual(orgs.observe(st, "s1", "aaaaaaaa", t0), (None, False))
        self.assertEqual(orgs.observe(st, "s1", "aaaaaaaa", t0 + dt.timedelta(minutes=1)), ("aaaaaaaa", False))
        self.assertEqual(orgs.observe(st, "s1", "bbbbbbbb", t0 + dt.timedelta(minutes=2)), ("aaaaaaaa", True))

    def test_org_at_picks_the_period_covering_a_time(self):
        st, t0 = brief.state_dir(), dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
        orgs.observe(st, "s1", "aaaaaaaa", t0)
        orgs.observe(st, "s1", "bbbbbbbb", t0 + dt.timedelta(hours=1))
        self.assertEqual(orgs.org_at(st, "s1", "2027-01-01T00:30:00Z"), "aaaaaaaa")
        self.assertEqual(orgs.org_at(st, "s1", "2027-01-01T01:30:00Z"), "bbbbbbbb")
        self.assertEqual(orgs.org_at(st, "s1", None), "bbbbbbbb")
        self.assertIsNone(orgs.org_at(st, "other", None))

    def test_ledger_never_holds_names_or_emails(self):
        self.sign_in(ORG_A)
        self.hook("prompt", {"session_id": "s1", "cwd": str(self.project())})
        text = "".join(p.read_text() for p in (brief.state_dir() / "orgs").glob("*.json"))
        self.assertIn("aaaaaaaa", text)
        for leak in (ORG_A, "Someone", "example.com"):
            self.assertNotIn(leak, text)


class PromptHookTest(OrgBase):
    def test_no_notice_while_the_organization_stays_the_same(self):
        cwd = self.project()
        self.sign_in(ORG_A)
        self.assertEqual(self.hook("prompt", {"session_id": "s1", "cwd": str(cwd)}), (0, "", ""))
        self.assertEqual(self.hook("prompt", {"session_id": "s1", "cwd": str(cwd)}), (0, "", ""))

    def test_one_notice_after_a_move_to_another_organization(self):
        cwd = self.project()
        self.sign_in(ORG_A)
        self.hook("session-start", {"session_id": "s1", "source": "startup", "cwd": str(cwd)})
        self.sign_in(ORG_B)
        code, out, err = self.hook("prompt", {"session_id": "s1", "cwd": str(cwd)})
        self.assertEqual((code, err), (0, ""))
        data = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(data["hookEventName"], "UserPromptSubmit")
        text = data["additionalContext"]
        for part in ("aaaaaaaa", "bbbbbbbb", "cold", "baton-handoff", "/clear", "no handoff brief"):
            self.assertIn(part, text)
        self.assertNotIn("example.com", text)
        self.assertEqual(self.hook("prompt", {"session_id": "s1", "cwd": str(cwd)}), (0, "", ""), "told twice")

    def test_notice_gives_the_brief_age_when_there_is_one(self):
        cwd = self.project()
        self.put_brief(cwd, "old", brief.now_utc() - dt.timedelta(hours=2))
        self.sign_in(ORG_A)
        self.hook("prompt", {"session_id": "s1", "cwd": str(cwd)})
        self.sign_in(ORG_B)
        text = json.loads(self.hook("prompt", {"session_id": "s1", "cwd": str(cwd)})[1])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("2.0 h old", text)

    def test_moving_back_is_a_new_change_and_is_told_again(self):
        cwd = self.project()
        for org in (ORG_A, ORG_B):
            self.sign_in(org)
            self.hook("prompt", {"session_id": "s1", "cwd": str(cwd)})
        self.sign_in(ORG_A)
        self.assertIn("bbbbbbbb to aaaaaaaa", self.hook("prompt", {"session_id": "s1", "cwd": str(cwd)})[1])

    def test_codex_and_gemini_sessions_are_not_logged(self):
        cwd = self.project()
        self.sign_in(ORG_A)
        for a in ("codex", "gemini"):
            run_cli(["brief", "hook", "stop", "--assistant", a], stdin=json.dumps({"session_id": "p-" + a, "cwd": str(cwd)}))
            code, out, err = run_cli(["brief", "hook", "prompt", "--assistant", a],
                                     stdin=json.dumps({"session_id": "p-" + a, "cwd": str(cwd)}))
            self.assertEqual((code, err), (0, ""))
            self.assertIn(out.strip(), ("", "{}"), "no notice for another assistant (Gemini hooks always answer {})")
        self.assertFalse((brief.state_dir() / "orgs").exists())

    def test_unreadable_account_is_silent(self):
        self.assertEqual(self.hook("prompt", {"session_id": "s1", "cwd": str(self.project())}), (0, "", ""))


def _line(**r):
    return json.dumps(r) + "\n"


class ArtifactTest(OrgBase):
    def transcript(self):
        p = self.root / "t.jsonl"
        p.write_text(
            _line(type="assistant", sessionId="s1", cwd=str(self.root), timestamp="2027-01-01T00:10:00Z",
                  message={"content": [{"type": "tool_use", "id": "t1", "name": "mcp__claude-artifacts__publish_version",
                                        "input": {"title": "Cargo report", "content": "<!DOCTYPE html>"}}]})
            + _line(type="user", sessionId="s1", toolUseResult={"slug": "11111111-2222-4333-8444-555555555555", "version": "v1"},
                    message={"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "published"}]})
            + _line(type="assistant", sessionId="s1", timestamp="2027-01-01T01:30:00Z",
                    message={"content": [{"type": "tool_use", "id": "t2", "name": "mcp__claude-artifacts__edit_version",
                                          "input": {"slug": "66666666-7777-4888-8999-000000000000", "base_version": "v3", "edits": []}}]})
            + _line(type="assistant", sessionId="s1", timestamp="2027-01-01T01:40:00Z",
                    message={"content": [{"type": "tool_use", "id": "t3", "name": "mcp__claude-artifacts__read_artifact",
                                          "input": {"slug": "99999999-7777-4888-8999-000000000000"}}]}))
        return p

    def test_published_and_edited_artifacts_are_recorded_reads_are_not(self):
        facts = brief.parse_transcript(self.transcript())
        self.assertEqual({a["slug"] for a in facts["artifacts"]},
                         {"11111111-2222-4333-8444-555555555555", "66666666-7777-4888-8999-000000000000"})
        self.assertEqual(next(a for a in facts["artifacts"] if a["title"])["title"], "Cargo report")

    def test_snapshot_and_brief_name_each_artifacts_organization(self):
        st, t0 = brief.state_dir(), dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
        orgs.observe(st, "s1", "aaaaaaaa", t0)
        orgs.observe(st, "s1", "bbbbbbbb", t0 + dt.timedelta(hours=1))
        self.sign_in(ORG_B)
        snap = brief.snapshot(self.transcript(), str(self.root))
        by_slug = {a["slug"][:8]: a["org"] for a in snap["artifacts"]}
        self.assertEqual(by_slug, {"11111111": "aaaaaaaa", "66666666": "bbbbbbbb"})
        self.assertEqual(snap["org"], "bbbbbbbb")
        sections = brief.snap_sections(snap)
        self.assertIn("Cargo report slug=11111111-2222-4333-8444-555555555555 org=aaaaaaaa", sections["Artifacts"])
        self.assertIn("organization at snapshot: bbbbbbbb", sections["Repo"])
        self.assertEqual(list(sections), ["Runs", "Artifacts", "Files", "Repo"])

    def test_no_artifacts_means_no_section(self):
        self.assertNotIn("Artifacts", brief.snap_sections({"runs": [], "files_edited": [], "artifacts": []}))


class HookSnippetTest(unittest.TestCase):
    def test_prompt_hook_is_installed(self):
        cmds = [h["command"] for g in hooks.snippet()["hooks"]["UserPromptSubmit"] for h in g["hooks"]]
        self.assertEqual(cmds, ["baton brief hook prompt"])


if __name__ == "__main__":
    unittest.main()
