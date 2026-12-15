"""baton report: a short, plain-English status brief of every workflow, written for the person who owns the work.

It gathers facts (relayed runs and their steps, results and QA scores, what's queued, account headroom, peer jobs
and spend), asks a peer model (Codex by default) to write the brief from those facts only, and falls back to a
built-in template when no model answers. Each brief is saved as Markdown, and `--notify` shows a desktop notice.

Run it every hour with `baton report --install-timer` (a systemd user timer).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import peer as _peer
from . import relay as _relay
from . import watch as _watch

OUT = Path(os.path.expanduser(os.environ.get("BATON_REPORT_DIR", "~/Documents/baton-reports")))
HEADROOM_5H, HEADROOM_WEEK = 90.0, 97.0


def _ago(secs: float) -> str:
    secs = max(0, int(secs))
    if secs < 3600:
        return f"{secs // 60} min"
    if secs < 86400:
        return f"{secs // 3600} h {secs % 3600 // 60} min"
    return f"{secs // 86400} d {secs % 86400 // 3600} h"


def facts(hours: float = 24.0) -> dict:
    """Everything the brief may say, as plain data. Nothing here is invented: each field is read from a file."""
    now = time.time()
    projects = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    journals = []
    for path in _watch.find_journals(projects, hours * 60):
        try:
            journals.append(_watch.read_journal(path))
        except OSError:
            continue
    runs = []
    for r in _watch.relay_runs():
        updated = _watch._ts(r.get("updatedAt")) or 0
        if not r["alive"] and now - updated > hours * 3600:
            continue
        j = next((x for x in journals if r.get("workflowId") and f"/{r['workflowId']}/" in x["path"]), None)
        steps = {"done": 0, "running": 0, "failed": 0}
        running, recent = [], []
        if j:
            for s in j["steps"]:
                if s["label"].startswith("baton:"):
                    continue
                steps[s["state"]] = steps.get(s["state"], 0) + 1
                if s["state"] == "running":
                    running.append(s["label"])
            recent = [s["label"] for s in j["steps"] if s["state"] == "done" and s.get("end") and now - s["end"] < 3600]
        result = None
        rp = Path.home() / ".local/share/baton/relay" / r["runId"] / "result.json"
        if rp.exists():
            try:
                d = json.loads(rp.read_text())
                result = {"status": d.get("status"),
                          "scores": {k: v for k, v in (d.get("scores") or {}).items() if v is not None},
                          "threshold": d.get("threshold"),
                          "reasons": [str(x)[:240] for x in (d.get("reasons") or [])[:3]]}
            except (OSError, ValueError):
                pass
        state = r.get("state") or "?"
        runs.append({
            "run": r["runId"], "state": state, "live": bool(r["alive"]), "account": r.get("account"),
            "handoffs": max(0, len(r.get("hops", [])) - 1),
            "started": _ago(now - (_watch._ts(r.get("startedAt")) or now)) + " ago",
            "last_change": _ago(now - updated) + " ago" if updated else None,
            "steps": steps, "running_now": running[:4], "finished_last_hour": recent[:6], "result": result,
        })
    # A run re-run under a new id (<id>-2, -3...) replaces the old one: drop the old one from the brief.
    ids = {r["run"] for r in runs}
    runs = [r for r in runs if not any(i != r["run"] and re.fullmatch(re.escape(r["run"]) + r"-\d+", i) for i in ids)]
    accounts = []
    try:
        accounts = _relay.read_accounts("cswap")
    except Exception:  # noqa: BLE001 - usage is optional
        pass
    acct = {int(a.get("number", 0)): a for a in accounts}
    lanes = {}
    try:
        cfg = json.loads(_relay.CONFIG.read_text()).get("lanes") or {}
    except (OSError, ValueError):
        cfg = {}
    for name, nums in cfg.items():
        ok = [n for n in nums if n in acct and _relay._pct(acct[n], "fiveHour") < HEADROOM_5H
              and _relay._pct(acct[n], "sevenDay") < HEADROOM_WEEK]
        lanes[name] = {"accounts": len(nums), "with_headroom": len(ok)}
    jobs = []
    try:
        for line in _peer.LEDGER.read_text().splitlines()[-500:]:
            rec = json.loads(line)
            t = time.mktime(time.strptime(rec["at"], "%Y-%m-%dT%H:%M:%S"))
            if now - t < 3600:
                jobs.append(rec)
    except (OSError, ValueError):
        pass
    s = _peer.settings()
    peers = {}
    for p in s.get("order", []):
        mine = [j for j in jobs if j.get("provider") == p]
        peers[p] = {"model": (s.get(p) or {}).get("model"), "jobs_last_hour": len(mine),
                    "ok_last_hour": sum(1 for j in mine if j.get("ok")),
                    "spent_today_usd": round(_peer.spent_today(p), 2),
                    "daily_cap_usd": (s.get(p) or {}).get("dailyUsdCap")}
    return {"at": time.strftime("%Y-%m-%d %H:%M %Z"), "runs": runs, "lanes": lanes, "peers": peers}


PROMPT = """Write an hourly status brief for the owner of this work, the way a chief of staff briefs a CEO.
Use ONLY the facts in the JSON below. Never guess at anything the facts don't show; say "unknown" instead.

Format (Markdown, under 350 words):
# Status, {at}
**Headline:** one sentence: the single most important thing right now.
## Needs you
Bullets of decisions or actions only the owner can take (blocked runs, results below their QA threshold, anything
waiting a long time). Write "Nothing." when there is none.
## Progress
One bullet per active run: plain name (turn the run id into words), what it is doing now, progress in steps.
## Finished or stopped
Runs that are done, with their result in plain words (passed, below threshold with the weakest scores, blocked and why).
## Capacity and cost
Accounts with headroom per lane, peer jobs in the last hour, spend today against any cap.

Plain words, no jargon, no filler, no praise. Short sentences.

FACTS:
{facts}
"""


def template(f: dict) -> str:
    """The brief without a model: same sections, mechanical wording."""
    out = [f"# Status, {f['at']}", ""]
    needs, live, ended = [], [], []
    for r in f["runs"]:
        res = r.get("result") or {}
        st = res.get("status")
        if st in ("blocked", "below-threshold", "failed"):
            low = sorted(res.get("scores", {}).items(), key=lambda kv: kv[1])[:3]
            why = "; ".join(res.get("reasons") or []) or ", ".join(f"{k} {v}" for k, v in low)
            needs.append(f"- **{r['run']}**: {st}. {why[:300]}")
        if r["live"]:
            sp = r["steps"]
            now = ", ".join(r["running_now"]) or r["state"]
            live.append(f"- **{r['run']}**: {now}. Steps done {sp.get('done', 0)}, running {sp.get('running', 0)}"
                        + (f", failed {sp['failed']}" if sp.get("failed") else "") + f". Started {r['started']}.")
        elif r["state"] == "done" or st:
            ended.append(f"- **{r['run']}**: {st or r['state']}.")
    head = needs[0].split(":")[0].strip("- *") + " needs a decision" if needs else \
        f"{len(live)} runs active, nothing needs you."
    out += [f"**Headline:** {head}", "", "## Needs you", *(needs or ["Nothing."]), "", "## Progress",
            *(live or ["No active runs."]), "", "## Finished or stopped", *(ended or ["None in this window."]), "",
            "## Capacity and cost"]
    for n, l in f["lanes"].items():
        out.append(f"- Lane {n}: {l['with_headroom']} of {l['accounts']} accounts have headroom.")
    for p, d in f["peers"].items():
        cap = f" of ${d['daily_cap_usd']} cap" if d.get("daily_cap_usd") else ""
        out.append(f"- {p} ({d['model']}): {d['ok_last_hour']}/{d['jobs_last_hour']} jobs ok in the last hour, "
                   f"${d['spent_today_usd']} today{cap}.")
    return "\n".join(out) + "\n"


def write_brief(f: dict, use_model: bool = True) -> tuple[str, str]:
    """(markdown, who wrote it). Tries Codex with a read-only sandbox; falls back to the template."""
    if use_model:
        exe = _peer.binary("codex", _peer.settings().get("codex"))
        if exe:
            d = _peer.STATE / "report"
            d.mkdir(parents=True, exist_ok=True)
            prompt = PROMPT.format(at=f["at"], facts=json.dumps(f, indent=1))
            model = str((_peer.settings().get("codex") or {}).get("model") or "gpt-6.3-astra")
            try:
                subprocess.run([exe, "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-m", model,
                                "-C", str(d), "-o", str(d / "brief.md"), prompt], cwd=d, capture_output=True,
                               text=True, timeout=240, stdin=subprocess.DEVNULL)
                text = (d / "brief.md").read_text().strip()
                if text.startswith("#") and "Needs you" in text:
                    return text + "\n", f"codex ({model})"
            except (OSError, subprocess.SubprocessError):
                pass
    return template(f), "template"


def _headline(md: str) -> str:
    m = re.search(r"\*\*Headline:\*\*\s*(.+)", md)
    return (m.group(1).strip() if m else md.splitlines()[0])[:240]


def cmd_report(ns: argparse.Namespace) -> int:
    if ns.install_timer:
        return install_timer(ns)
    f = facts(ns.hours)
    if ns.json:
        print(json.dumps(f, indent=1))
        return 0
    md, by = write_brief(f, use_model=not ns.no_model)
    md += f"\n<sub>Written by {by} from baton's run files. Facts: `baton report --json`.</sub>\n"
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / time.strftime("%Y-%m-%d-%H%M.md")
    path.write_text(md)
    (OUT / "latest.md").write_text(md)
    for old in sorted(OUT.glob("20*.md"))[:-ns.keep]:
        old.unlink(missing_ok=True)
    if ns.notify:
        try:
            subprocess.run(["notify-send", "-a", "baton", "-i", "dialog-information", "Workflow status",
                            _headline(md) + f"\n{path}"], timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    print(md if not ns.quiet else str(path))
    return 0


def install_timer(ns: argparse.Namespace) -> int:
    """An hourly systemd user timer that runs `baton report --notify --quiet` with this baton build."""
    import sys
    d = Path.home() / ".config/systemd/user"
    d.mkdir(parents=True, exist_ok=True)
    src = Path(__file__).resolve().parents[1]
    (d / "baton-report.service").write_text(f"""[Unit]
Description=baton hourly workflow status brief

[Service]
Type=oneshot
Environment=PYTHONPATH={src}
Environment=BATON_REPORT_DIR={OUT}
ExecStart={sys.executable} -m baton report --notify --quiet
""")
    (d / "baton-report.timer").write_text("""[Unit]
Description=baton status brief every hour

[Timer]
OnCalendar=hourly
Persistent=true
RandomizedDelaySec=60

[Install]
WantedBy=timers.target
""")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", "baton-report.timer"], check=False)
    print(f"hourly brief on: systemctl --user list-timers baton-report.timer; briefs in {OUT}")
    return 0


def add_parser(sub) -> None:
    p = sub.add_parser("report", help="plain-English status brief of every workflow (hourly with --install-timer)")
    p.add_argument("--hours", type=float, default=24, help="include runs that changed in this many hours (default 24)")
    p.add_argument("--json", action="store_true", help="print the facts only")
    p.add_argument("--no-model", action="store_true", help="use the built-in template, not a model")
    p.add_argument("--notify", action="store_true", help="show a desktop notification with the headline")
    p.add_argument("--quiet", action="store_true", help="print only the saved file's path")
    p.add_argument("--keep", type=int, default=168, help="briefs to keep (default 168, one week of hours)")
    p.add_argument("--install-timer", action="store_true", help="run it every hour (systemd user timer)")
    p.set_defaults(fn=cmd_report)
