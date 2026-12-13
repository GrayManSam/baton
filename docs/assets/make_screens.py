"""Render the README's terminal pictures from made-up runs, so no real run, account or path appears.

Run from the repository root: python3 docs/assets/make_screens.py
Needs Rich (only for this script; baton itself has no dependencies). Writes docs/assets/watch.svg.
The frame is drawn by baton's own `watch.render`, so the picture matches what `baton watch` shows.
"""

import datetime as dt
import json
import sys
import tempfile
import time
from pathlib import Path

from rich.console import Console
from rich.text import Text

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from baton import watch  # noqa: E402

NOW = time.time()
iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()  # noqa: E731


def journal(root: Path, wf: str, steps: list[tuple]) -> dict:
    """steps: (label, phase, state, started seconds ago, took seconds or None, what the agent is doing)."""
    d = root / "p" / "s" / "subagents" / "workflows" / wf
    d.mkdir(parents=True)
    lines = [{"type": "launched"}]
    for i, (label, phase, state, ago, took, doing) in enumerate(steps):
        a = f"a{i}"
        lines.append({"type": "started", "agentId": a, "label": label, "phase": phase})
        if state in ("done", "loaded"):
            lines.append({"type": "result", "agentId": a, "result": "ok"})
        t0 = NOW - ago
        tr = [{"timestamp": iso(t0), "message": {"content": [{"type": "text", "text": "start"}]}},
              {"timestamp": iso(t0 + (took or ago - 2)),
               "message": {"content": [{"type": "tool_use", "name": doing.split(": ", 1)[0] if ": " in doing else "Bash",
                                                     "input": {"command": "x", "description": doing.split(": ", 1)[-1]}}]}}]
        (d / f"agent-{a}.jsonl").write_text("\n".join(json.dumps(x) for x in tr))
    (d / "journal.jsonl").write_text("\n".join(json.dumps(x) for x in lines))
    return watch.read_journal(d / "journal.jsonl")


def acct(n, five, week, active=False):
    return {"number": n, "active": active, "usage": {"fiveHour": {"pct": five}, "sevenDay": {"pct": week}}, "usageStatus": "ok"}


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    j1 = journal(root, "wf_1a2b3c4d-001", [
        ("baton:load:requirements", "Requirements", "loaded", 1500, 4, "Load one saved result"),
        ("baton:load:design-a", "Design", "loaded", 1490, 4, "Load one saved result"),
        ("baton:load:design-b", "Design", "loaded", 1480, 4, "Load one saved result"),
        ("build:api", "Implement", "done", 1400, 610, "Run the API tests"),
        ("build:web", "Implement", "running", 780, None, "Bash: Type check the web app"),
        ("review:api:types", "Implement", "running", 420, None, "Read: Check the route types"),
    ])
    j2 = journal(root, "wf_5e6f7a8b-002", [
        ("research:sources", "Research", "done", 2600, 900, "Search the standards"),
        ("draft:chapter-2", "Draft", "running", 1200, None, "Write: Draft chapter 2"),
    ])
    runs = [
        {"runId": "2026-01-31-checkout-flow", "state": "running", "alive": True, "account": 4, "startedAt": iso(NOW - 9000),
         "hops": [{"hop": 1}, {"hop": 2}, {"hop": 3}], "workflowId": "wf_1a2b3c4d-001"},
        {"runId": "2026-01-31-docs-pass", "state": "running", "alive": True, "account": 2, "startedAt": iso(NOW - 2700),
         "hops": [{"hop": 1}], "workflowId": "wf_5e6f7a8b-002"},
        {"runId": "2026-01-31-perf-audit", "state": "waiting for an account with headroom", "alive": True, "account": None,
         "startedAt": iso(NOW - 600), "hops": [], "workflowId": None},
    ]
    accounts = [acct(1, 88, 40, active=True), acct(2, 31, 22), acct(3, 96, 51), acct(4, 12, 8)]
    frame = watch.render(NOW, runs, [j1, j2], accounts, 96, watch.Paint(True), frame=3)

console = Console(record=True, width=98, force_terminal=True, color_system="truecolor", file=open("/dev/null", "w"))
console.print(Text.from_ansi(frame))
console.save_svg("docs/assets/watch.svg", title="baton watch")
print("docs/assets/watch.svg")
