import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from baton import relay  # noqa: E402


def acct(n, five=0.0, week=0.0, **kw):
    return {"number": n, "email": f"a{n}@x", "usage": {"fiveHour": {"pct": five}, "sevenDay": {"pct": week}}, **kw}


class PickAccount(unittest.TestCase):
    def test_most_headroom_first_and_exclusions(self):
        accounts = [acct(1, 0, disabled=True), acct(2, 0, active=True), acct(3, 40), acct(4, 10, 96), acct(5, 20), acct(6, 5)]
        self.assertEqual(relay.pick_account(accounts, {6: "other"}, 50, 95)["number"], 5)
        self.assertEqual(relay.pick_account(accounts, {}, 50, 95)["number"], 6)
        self.assertIsNone(relay.pick_account(accounts, {}, 50, 95, allow={1, 2, 4}))
        self.assertIsNone(relay.pick_account([acct(3, 60)], {}, 50, 95))


class Leases(unittest.TestCase):
    def test_a_live_lease_cannot_be_taken_twice(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "leases").mkdir()
            (root / "leases" / "4.json").write_text(json.dumps({"pid": os.getppid(), "runId": "other"}))
            self.assertFalse(relay._take_lease(root, 4, "mine"))
            self.assertTrue(relay._take_lease(root, 5, "mine"))
            self.assertTrue(relay._take_lease(root, 5, "mine"), "re-taking our own lease is fine")
            relay._drop_lease(root, 4)
            self.assertTrue((root / "leases" / "4.json").exists(), "never drop another relay's lease")
            relay._drop_lease(root, 5)
            self.assertFalse((root / "leases" / "5.json").exists())

    def test_dead_relay_leases_are_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            relay._take_lease(root, 3, "live")
            (root / "leases" / "4.json").write_text(json.dumps({"pid": 999999999, "runId": "dead"}))
            self.assertEqual(relay.leases(root), {3: "live"})
            self.assertFalse((root / "leases" / "4.json").exists())


FAKE_CSWAP = r'''#!/usr/bin/env python3
import json, os, sys, time
state = os.environ["FAKE_STATE"]
if sys.argv[1] == "list":
    print(open(os.path.join(state, "accounts.json")).read()); sys.exit(0)
n = sys.argv[2]
with open(os.path.join(state, "launches"), "a") as f: f.write(n + "\n")
with open(os.path.join(state, "argv"), "a") as f: f.write(json.dumps(sys.argv[1:]) + "\n")
prompt = sys.argv[sys.argv.index("-p") + 1]
result = prompt.split("write its full result as JSON to ")[1].split(",")[0]
if n == os.environ.get("FAKE_HANG", ""):
    time.sleep(600)
open(result, "w").write('{"ok": true}')
print(json.dumps({"type": "result", "result": "RELAY-DONE"}))
'''


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.cswap = self.d / "cswap"
        self.cswap.write_text(FAKE_CSWAP)
        self.cswap.chmod(self.cswap.stat().st_mode | stat.S_IEXEC)
        os.environ["FAKE_STATE"] = str(self.d)

    def tearDown(self):
        os.environ.pop("FAKE_HANG", None)
        self.tmp.cleanup()

    def accounts(self, rows):
        (self.d / "accounts.json").write_text(json.dumps(rows))

    def test_finishes_on_the_best_account(self):
        self.accounts([acct(2, 0, active=True), acct(5, 30), acct(6, 10)])
        code = relay.relay("/w.js", {"runId": "t1"}, self.d, 90, 95, 50, 0.2, 3, str(self.cswap), None, root=self.d / "r")
        self.assertEqual(code, 0)
        self.assertEqual((self.d / "launches").read_text().split(), ["6"])
        self.assertEqual(json.loads((self.d / "r" / "t1" / "status.json").read_text())["state"], "done")
        self.assertEqual(relay.leases(self.d / "r"), {})
        argv = json.loads((self.d / "argv").read_text().splitlines()[0])
        self.assertEqual(argv[argv.index("--add-dir") + 1], "/", "the script's folder is added so the Workflow tool can load it")

    def test_hands_off_when_the_pinned_account_fills_up(self):
        os.environ["FAKE_HANG"] = "6"
        self.accounts([acct(5, 30), acct(6, 95)])
        # 6 is over start_below at first: make it look fresh at pick time, full at the first poll.
        rows = [acct(5, 30), acct(6, 10)]
        self.accounts(rows)
        import threading
        threading.Timer(0.6, lambda: self.accounts([acct(5, 30), acct(6, 95)])).start()
        code = relay.relay("/w.js", {"runId": "t2"}, self.d, 90, 95, 50, 0.2, 3, str(self.cswap), None, root=self.d / "r")
        self.assertEqual(code, 0)
        self.assertEqual((self.d / "launches").read_text().split(), ["6", "5"])
        hops = json.loads((self.d / "r" / "t2" / "status.json").read_text())["hops"]
        self.assertIn("5-hour window at 95%", hops[0]["ended"])


class SessionSetup(unittest.TestCase):
    def test_background_work_is_not_stopped_after_ten_minutes(self):
        self.assertEqual(relay._session_env()["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"], "0")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_embedded_checkpoints_reload_exactly_without_agents(self):
        from baton.cli import kit_text
        text = kit_text()
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            run = d / "runs" / "demo" / "r1"
            run.mkdir(parents=True)
            big = {"t": "caf\u00e9 \u2713 \U0001f600 " * 3000, "n": [1.5, None, True], "r": os.urandom(3000).hex()}
            vals = {"a": big, "b": "x", "c": {}}
            for k, v in vals.items():
                (run / f"{k}-{'0' * 16}.json").write_text(json.dumps({"value": v}))
            (run / "_run.json").write_text("{}")
            (run / "bad.json").write_text("{")
            src = d / "w.js"
            src.write_text(text.replace("__BATON_NAME__", "demo"))
            args = {"runId": "r1", "runRoot": str(d / "runs")}
            out = relay.embed_checkpoints(src, args, d / "out" / "script.js")
            self.assertNotEqual(out, src)
            js = ("const args=" + json.dumps(args) + ";const log=()=>{};const agent=()=>{throw new Error('agent called')};"
                  "(async()=>{" + out.read_text() + "\nconst o={};for(const l of ['a','b','c'])o[l]=await step('p',{label:l});"
                  "process.stdout.write(JSON.stringify(o))})().catch(e=>{console.error(e);process.exit(1)})")
            (d / "t.js").write_text(js)
            r = subprocess.run(["node", str(d / "t.js")], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr[-800:])
            self.assertEqual(json.loads(r.stdout), vals)

    def test_scripts_without_a_kit_or_checkpoints_are_launched_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "w.js"
            p.write_text("export const meta = {}")
            self.assertEqual(relay.embed_checkpoints(p, {"runId": "x"}, Path(d) / "o.js"), p)


if __name__ == "__main__":
    unittest.main()


class Cswap16(unittest.TestCase):
    """cswap 1.6: `usage: null` plus a `usageStatus` when an account cannot be measured."""

    def test_unmeasured_accounts_are_never_picked(self):
        expired = {"number": 2, "usage": None, "usageStatus": "token_expired"}
        unavailable = {"number": 3, "usage": None, "usageStatus": "unavailable"}
        busy = acct(4, five=60.0)
        self.assertEqual(relay.pick_account([expired, unavailable, busy], {}, 75, 95)["number"], 4)
        self.assertIsNone(relay.pick_account([expired, unavailable], {}, 75, 95))

    def test_older_cswap_without_a_status_still_counts(self):
        a = acct(5, five=10.0)
        a.pop("usageStatus", None)
        self.assertTrue(relay.usable(a))
        self.assertFalse(relay.usable({"number": 6}))

    def test_a_failing_cswap_list_is_waited_out(self):
        calls = {"n": 0}

        def flaky(cswap):
            calls["n"] += 1
            if calls["n"] == 1:
                raise FileNotFoundError("cswap")
            raise KeyboardInterrupt  # stop the test once the relay has looked again

        sleeps = []
        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.object(relay, "read_accounts", flaky), \
                unittest.mock.patch.object(relay.time, "sleep", sleeps.append):
            with self.assertRaises(KeyboardInterrupt):
                relay.relay("/w.js", {"runId": "t9"}, Path(d), 90, 95, 75, 0.2, 2, "cswap", None, root=Path(d) / "r")
            state = json.loads((Path(d) / "r" / "t9" / "status.json").read_text())["state"]
        self.assertEqual(calls["n"], 2)
        self.assertIn("cswap list failed", state)


class StayWhenNothingCanTakeOver(unittest.TestCase):
    """Past the hand-off mark, a session only stops when another account can take the run or it is at the hard limit."""

    def test_hands_off_when_another_account_has_room(self):
        pinned, free = acct(1, five=96.0), acct(2, five=40.0)
        self.assertTrue(relay._should_hand_off(pinned, [pinned, free], {1: "me"}, 85, 98))

    def test_stays_when_every_other_account_is_busy(self):
        pinned, busy = acct(1, five=96.0), acct(2, five=90.0)
        self.assertFalse(relay._should_hand_off(pinned, [pinned, busy], {1: "me"}, 85, 98))

    def test_stays_when_the_only_free_account_is_leased(self):
        pinned, other = acct(1, five=96.0), acct(2, five=10.0)
        self.assertFalse(relay._should_hand_off(pinned, [pinned, other], {1: "me", 2: "other-run"}, 85, 98))

    def test_always_stops_at_the_hard_limit(self):
        pinned, busy = acct(1, five=99.0), acct(2, five=90.0)
        self.assertTrue(relay._should_hand_off(pinned, [pinned, busy], {1: "me"}, 85, 98))
        weekly = acct(3, five=20.0, week=99.5)
        self.assertTrue(relay._should_hand_off(weekly, [weekly], {3: "me"}, 85, 98))

    def test_new_defaults(self):
        import argparse
        p = argparse.ArgumentParser(); sub = p.add_subparsers(dest="cmd")
        relay.add_parser(sub)
        ns = p.parse_args(["relay", "start"])
        self.assertEqual((ns.start_below, ns.handoff, ns.weekly_max), (85.0, 95.0, 98.0))


class ReservedAccounts(unittest.TestCase):
    """weeklyCaps in ~/.config/baton/relay.json keep an account free for the owner's own chats."""

    def test_caps_are_read_and_bad_files_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "relay.json"
            p.write_text('{"weeklyCaps": {"13": 50}}')
            self.assertEqual(relay.weekly_caps(p), {13: 50.0})
            p.write_text("not json")
            self.assertEqual(relay.weekly_caps(p), {})
            self.assertEqual(relay.weekly_caps(Path(d) / "missing.json"), {})

    def test_a_capped_account_is_not_picked_past_its_cap(self):
        reserved, other = acct(13, five=5.0, week=55.0), acct(2, five=50.0, week=20.0)
        self.assertEqual(relay.pick_account([reserved, other], {}, 85, 98, caps={13: 50})["number"], 2)
        self.assertIsNone(relay.pick_account([reserved], {}, 85, 98, caps={13: 50}))
        self.assertEqual(relay.pick_account([reserved], {}, 85, 98, caps={})["number"], 13)

    def test_a_capped_account_is_left_even_with_nowhere_to_go(self):
        reserved = acct(13, five=5.0, week=51.0)
        with unittest.mock.patch.object(relay, "weekly_caps", lambda path=None: {13: 50.0}):
            self.assertTrue(relay._should_hand_off(reserved, [reserved], {13: "me"}, 85, 98))


class WatchOddLogLines(unittest.TestCase):
    def test_string_messages_do_not_crash_watch(self):
        from baton import watch
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "session.log"
            p.write_text('{"type":"system","subtype":"init","session_id":"s1"}\n{"type":"x","message":"plain text"}\n["a"]\n{"message":{"content":["str"]}}\n')
            self.assertEqual(watch._session_and_workflow(p), ("s1", None))


class LaneTests(unittest.TestCase):
    def test_lane_is_read_live_and_missing_lane_means_no_account(self):
        from baton import relay as r
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "relay.json"
            cfg.write_text(json.dumps({"lanes": {"work": [1, 2]}}))
            self.assertEqual(r.lane_accounts("work", cfg), {1, 2})
            cfg.write_text(json.dumps({"lanes": {"work": [1, 2, 17]}}))  # edited while running
            self.assertEqual(r.lane_accounts("work", cfg), {1, 2, 17})
            self.assertEqual(r.lane_accounts("typo", cfg), set())
            cfg.write_text("{broken")
            self.assertEqual(r.lane_accounts("work", cfg), set())

    def test_parse_accounts(self):
        from baton import relay as r
        self.assertIsNone(r.parse_accounts(None))
        self.assertEqual(r.parse_accounts("1,2,9"), {1, 2, 9})
        f = r.parse_accounts("lane:work")
        self.assertTrue(callable(f))
        with unittest.mock.patch.object(r, "lane_accounts", return_value={5}) as m:
            self.assertEqual(f(), {5})
            m.assert_called_with("work")

    def test_pick_respects_a_lane_set(self):
        from baton import relay as r
        accts = [{"number": n, "usageStatus": "ok", "usage": {"fiveHour": {"pct": 1}, "sevenDay": {"pct": 1}}} for n in (1, 17, 18)]
        self.assertEqual(r.pick_account(accts, {}, 85, 98, allow={17}, caps={})["number"], 17)
        self.assertIsNone(r.pick_account(accts, {}, 85, 98, allow=set(), caps={}))


class ModelTests(unittest.TestCase):
    def _acct(self, n, fable):
        return {"number": n, "usageStatus": "ok", "usage": {"fiveHour": {"pct": 1}, "sevenDay": {"pct": 1},
                                                            "scoped": [{"name": "Fable", "pct": fable}]}}

    def test_configured_model_until_its_window_is_spent(self):
        from baton import relay as r
        models = {3: "claude-fable-5-2"}
        self.assertEqual(r.session_model(self._acct(3, 40), models), "claude-fable-5-2")
        self.assertIsNone(r.session_model(self._acct(3, 100), models))  # falls back to the default model
        self.assertIsNone(r.session_model(self._acct(9, 0), models))    # not configured

    def test_models_file(self):
        from baton import relay as r
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "relay.json"
            cfg.write_text(json.dumps({"models": {"3": "claude-fable-5-2"}}))
            self.assertEqual(r.account_models(cfg), {3: "claude-fable-5-2"})
            cfg.write_text("{bad")
            self.assertEqual(r.account_models(cfg), {})
