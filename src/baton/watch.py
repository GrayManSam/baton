"""`baton watch`: a live view of every running Claude Code workflow, in this session or any other.

Claude Code's own panel only shows the workflows of the session it sits in. Runs started by `baton relay` live in
their own headless sessions, so `baton watch` reads the files every workflow writes instead:

- `~/.local/share/baton/relay/<runId>/status.json` and `session.log`: relayed runs, their account and hand-offs;
- `~/.claude/projects/<project>/<session>/subagents/workflows/<wf>/journal.jsonl`: each step started, done or failed;
- `agent-<id>.jsonl` next to it: what a running step's agent is doing right now;
- `cswap list --json`: usage of the accounts in play (cached, refreshed every 30 s).

Stdlib only. `--once` prints one frame (for scripts and tests); otherwise it redraws until Ctrl-C.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import relay as _relay

ACTIVE_MINUTES = 30  # look at workflows whose journal changed this recently
STALE_MINUTES = 10  # ...and call one live only if its files changed this recently (or its relay is alive)
TAIL_BYTES = 96_000


# ── reading ─────────────────────────────────────────────────────────────────

_CACHE: dict[tuple[str, str], tuple[tuple[int, int], object]] = {}


def _cached(kind: str, path: Path, fn):
    """fn(path), remembered until the file changes (mtime or size). The watch redraws many times a second, but the
    logs it reads change far less often: an unchanged file costs one stat() instead of a re-read and re-parse."""
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        key = (0, -1)
    hit = _CACHE.get((kind, str(path)))
    if hit and hit[0] == key:
        return hit[1]
    val = fn(path)
    _CACHE[(kind, str(path))] = (key, val)
    if len(_CACHE) > 4000:  # long sessions: drop the oldest half
        for k in list(_CACHE)[:2000]:
            _CACHE.pop(k, None)
    return val

def _ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _tail_lines(path: Path, nbytes: int = TAIL_BYTES) -> list[str]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - nbytes))
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = chunk.splitlines()
    return lines[1:] if size > nbytes else lines


def read_journal(path: Path) -> dict:
    """Steps of one workflow run, in the order they started.

    Returns {"steps": [{agentId, label, phase, state, start, end}], "launched": ts, "updated": ts}. `state` is
    running, done, failed or loaded (a baton checkpoint reload). Times come from the agent transcripts.
    """
    steps: dict[str, dict] = {}
    order: list[str] = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        a = d.get("agentId")
        if not a:
            continue
        if d.get("type") == "started":
            if a not in steps:
                order.append(a)
            steps[a] = {"agentId": a, "label": d.get("label") or "?", "phase": d.get("phase") or "", "state": "running"}
        elif d.get("type") in ("result", "failed") and a in steps:
            ok = d.get("type") == "result"
            steps[a]["state"] = ("loaded" if steps[a]["label"].startswith("baton:load:") else "done") if ok else "failed"
    for a in order:
        s = steps[a]
        lines = _tail_lines(path.parent / f"agent-{a}.jsonl", 8_000)
        first = _cached("first", path.parent / f"agent-{a}.jsonl", _first_ts)
        last = None
        for l in reversed(lines):
            try:
                last = _ts(json.loads(l).get("timestamp"))
            except ValueError:
                continue
            if last:
                break
        s["start"], s["end"] = first, last
    newest = max((f.stat().st_mtime for f in path.parent.iterdir() if f.is_file()), default=path.stat().st_mtime)
    return {"steps": [steps[a] for a in order], "updated": newest, "path": str(path)}


def _first_ts(path: Path) -> float | None:
    try:
        with open(path, "rb") as f:
            for raw in f:
                try:
                    t = _ts(json.loads(raw).get("timestamp"))
                except ValueError:
                    continue
                if t:
                    return t
    except OSError:
        pass
    return None


def agent_doing(path: Path) -> str:
    """One line on what an agent is doing: its newest tool call (with the description it gave) or text."""
    for l in reversed(_tail_lines(path)):
        try:
            d = json.loads(l)
        except ValueError:
            continue
        c = (d.get("message") or {}).get("content")
        if not isinstance(c, list):
            continue
        for b in reversed(c):
            if b.get("type") == "tool_use":
                inp = b.get("input") or {}
                what = inp.get("description") or inp.get("file_path") or inp.get("pattern") or inp.get("command") or inp.get("url") or ""
                return f"{b.get('name')}: {' '.join(str(what).split())}"
            if b.get("type") == "text" and b.get("text", "").strip():
                return " ".join(b["text"].split())
    return ""


def relay_runs(root: Path | None = None) -> list[dict]:
    """Relayed runs, with the session and workflow they are on now."""
    root = root or _relay.relay_root()
    out = []
    for p in root.glob("*/status.json"):
        try:
            s = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        s["alive"] = _relay._pid_alive(int(s.get("pid", 0)))
        s["sessionId"], s["workflowId"] = _cached("sw", p.parent / "session.log", _session_and_workflow)
        out.append(s)
    out.sort(key=lambda s: s.get("startedAt", ""), reverse=True)
    return out


def _session_and_workflow(log: Path) -> tuple[str | None, str | None]:
    """The newest session in a relay log and the workflow it launched."""
    sid = wf = None
    for l in _tail_lines(log, 400_000):
        try:
            e = json.loads(l)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if e.get("type") == "system" and e.get("subtype") == "init":
            sid, wf = e.get("session_id"), None
        msg = e.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                m = re.search(r"Run ID: (wf_[0-9a-f]+-[0-9a-f]+)", str(b.get("content")))
                if m:
                    wf = m.group(1)
    return sid, wf


def find_journals(projects: Path, active_minutes: float = ACTIVE_MINUTES) -> list[Path]:
    """Journals of workflows that changed recently, in any session."""
    cutoff = time.time() - active_minutes * 60
    found = []
    for j in projects.glob("*/*/subagents/workflows/*/journal.jsonl"):
        try:
            if j.stat().st_mtime >= cutoff:
                found.append(j)
        except OSError:
            continue
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


class Usage:
    """`cswap list --json`, cached. With start(), a background thread refreshes it, so the screen never waits on cswap
    (a usage refresh can take seconds when cswap asks the server); get() always returns at once."""

    def __init__(self, cswap: str = "cswap", ttl: float = 30.0):
        self.cswap, self.ttl, self.at, self.rows = cswap, ttl, 0.0, []
        self._thread = None

    def _fetch(self) -> None:
        try:
            self.rows = _relay.read_accounts(self.cswap)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        self.at = time.time()

    def start(self) -> "Usage":
        import threading

        def loop():
            while True:
                self._fetch()
                time.sleep(self.ttl)
        self._thread = threading.Thread(target=loop, name="baton-watch-usage", daemon=True)
        self._thread.start()
        return self

    def get(self) -> list[dict]:
        if self._thread is None and time.time() - self.at > self.ttl:
            self._fetch()
        return self.rows


# ── drawing ─────────────────────────────────────────────────────────────────

class Paint:
    def __init__(self, on: bool):
        self.on = on

    def __call__(self, text: str, *codes: str) -> str:
        if not self.on or not codes:
            return text
        table = {"dim": "2", "bold": "1", "red": "31", "green": "32", "yellow": "33", "blue": "34", "magenta": "35", "cyan": "36", "grey": "90"}
        return "\033[" + ";".join(table[c] for c in codes) + "m" + text + "\033[0m"


SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
ICON = {"running": ("●", "cyan"), "done": ("✓", "green"), "loaded": ("↺", "blue"), "failed": ("✗", "red")}


def _dur(secs: float | None) -> str:
    if secs is None or secs < 0:
        return "–"
    secs = int(secs)
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m{secs % 60:02d}s"
    return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"


def _bar(pct: float, width: int, p: Paint) -> str:
    pct = max(0.0, min(100.0, pct))
    full = round(pct / 100 * width)
    colour = "green" if pct < 60 else ("yellow" if pct < 85 else "red")
    return p("█" * full, colour) + p("░" * (width - full), "grey") + f" {pct:3.0f}%"


def _cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


def render(now: float, runs: list[dict], journals: list[dict], accounts: list[dict], width: int, p: Paint,
           frame: int = 0, recent: int = 3, show_all: bool = False, stale_minutes: float = STALE_MINUTES) -> str:
    acct = {int(a.get("number", 0)): a for a in accounts}
    pct = _relay._pct
    out = []
    glob_acct = next((a for a in accounts if a.get("active")), None)
    head = f" baton watch · {time.strftime('%H:%M:%S', time.localtime(now))}"
    if glob_acct:
        head += f" · chat on #{glob_acct.get('number')} (5h {pct(glob_acct, 'fiveHour'):.0f}%)"
    out.append(p(head, "bold"))
    out.append(p("─" * width, "grey"))
    shown = set()
    for r in runs:
        if not r["alive"] and r.get("state") != "done" and time.time() - (_ts(r.get("updatedAt")) or 0) > 3600:
            continue
        a = acct.get(int(r.get("account") or 0), {})
        state = r.get("state", "?")
        colour = "green" if state == "done" else ("cyan" if r["alive"] else "red")
        out.append(f" {p('▶' if r['alive'] else '■', colour)} {p(r['runId'], 'bold')}  {p(_cut(state, max(12, width - len(r['runId']) - 6)), colour)}")
        line = "   "
        if r.get("account") and a and not _relay.usable(a):
            line += f"account #{r['account']}   " + p(f"usage unknown ({a.get('usageStatus') or 'no reading'})", "yellow") + "   "
        elif r.get("account"):
            line += f"account #{r['account']}   5h {_bar(pct(a, 'fiveHour'), 10, p)}   week {pct(a, 'sevenDay'):.0f}%   "
        line += p(f"hand-offs {max(0, len(r.get('hops') or []) - 1)}   up {_dur(now - (_ts(r.get('startedAt')) or now))}", "dim")
        out.append(line)
        j = next((x for x in journals if r.get("workflowId") and f"/{r['workflowId']}/" in x["path"]), None)
        if j:
            shown.add(j["path"])
            out.extend(_steps(j, now, width, p, frame, recent, live=r["alive"] and r.get("state") == "running"))
        out.append("")
    unfinished = [j for j in journals if j["path"] not in shown and any(s["state"] == "running" for s in j["steps"])]
    others = [j for j in unfinished if show_all or now - j["updated"] < stale_minutes * 60]
    hidden = len(unfinished) - len(others)
    if others:
        out.append(p(" other live workflows (this chat and other sessions)", "bold"))
        for j in others:
            wf = Path(j["path"]).parent.name
            out.append(f" {p('▶', 'cyan')} {p(wf, 'bold')}  " + p(_cut(j["path"].split("/projects/")[-1].split("/subagents")[0], width - 30), "dim"))
            out.extend(_steps(j, now, width, p, frame, recent, live=now - j["updated"] < stale_minutes * 60))
            out.append("")
    if hidden:
        out.append(p(f" {hidden} stopped workflow(s) hidden: nothing written for {stale_minutes:.0f} min (their session ended). --all shows them.", "grey"))
    if len(out) <= 3:
        out.append(p(" no live workflows", "dim"))
    return "\n".join(out)


def _steps(j: dict, now: float, width: int, p: Paint, frame: int, recent: int, live: bool = True) -> list[str]:
    steps = j["steps"]
    out = []
    phases: list[str] = []
    for s in steps:
        if s["phase"] and s["phase"] not in phases:
            phases.append(s["phase"])
    parts = []
    for ph in phases:
        mine = [s for s in steps if s["phase"] == ph and not s["label"].startswith("baton:")]
        if not mine:
            continue
        run = sum(s["state"] == "running" for s in mine)
        done = sum(s["state"] == "done" for s in mine)
        bad = sum(s["state"] == "failed" for s in mine)
        piece = p(ph, "bold") + " " + (p(f"●{run}", "cyan") + " " if run else "") + p(f"✓{done}", "green") + (" " + p(f"✗{bad}", "red") if bad else "")
        parts.append(piece)
    loaded = sum(s["state"] == "loaded" for s in steps)
    if loaded:
        parts.append(p(f"↺ {loaded} reloaded", "blue"))
    if parts:
        out.append("   " + p(" · ", "grey").join(parts))
    for s in [s for s in steps if s["state"] == "running"]:
        icon = (SPIN[frame % len(SPIN)] if p.on else "●") if live else "⏸"
        doing = _cached("doing", Path(j["path"]).parent / f"agent-{s['agentId']}.jsonl", agent_doing)
        if not live:
            doing = "stopped: " + doing
        label = _cut(s["label"], 34)
        out.append(f"   {p(icon, 'cyan')} {label:<34} {p(_dur(now - s['start']) if s.get('start') else '–', 'dim'):>8}  " + p(_cut(doing, max(10, width - 52)), "grey"))
    done = [s for s in steps if s["state"] in ("done", "failed") and not s["label"].startswith("baton:")]
    for s in done[-recent:]:
        ic, col = ICON[s["state"]]
        took = _dur((s.get("end") or 0) - (s.get("start") or 0)) if s.get("start") and s.get("end") else "–"
        ago = _dur(now - s["end"]) + " ago" if s.get("end") else ""
        out.append(f"   {p(ic, col)} {p(_cut(s['label'], 34), 'dim'):<34} {p(took, 'dim'):>8}  {p(ago, 'grey')}")
    return out


# ── CLI ─────────────────────────────────────────────────────────────────────

def codex_frame(root: Path, show_all: bool = False, assistant: str = "codex") -> str:
    """Report durable progress without reading worker prompts or answers."""
    from .swarm import active

    rows = []
    for path in root.glob("*/*/_run.json"):
        folder = path.parent
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or meta.get("assistant") != assistant:
                continue
            state = meta.get("status")
            if state == "completed" and not show_all:
                continue
            if state == "running" and not active(folder):
                state = "interrupted"
            if state not in ("running", "interrupted", "waiting", "failed", "completed"):
                state = "unknown"
            count = sum(1 for f in folder.glob("*.json") if not f.name.startswith("_"))
            total = meta.get("stepCount")
            progress = f"{count}/{total}" if isinstance(total, int) else str(count)
            mode = "dynamic" if assistant == "agy" else "relay" if meta.get("relay") else "direct"
            name = ascii(folder.parent.name + "/" + folder.name)[1:-1]
            drafts = sum(1 for _ in folder.glob("_draft-*.json")) if state == "waiting" else 0
            review = f"  {drafts} awaiting review" if drafts else ""
            rows.append((path.stat().st_mtime, f"  {name}  {mode}  {state}  {progress} checkpoints{review}"))
        except (ValueError, OSError):
            continue
    return "\n".join([f"{assistant.title()} workbooks", *(line for _, line in sorted(rows, reverse=True))]) if rows else ""


def workbooks(show_all: bool, assistant: str) -> tuple[bool, str]:
    """Codex, Gemini and Antigravity workbook panels. Returns (only these panels are wanted, their text)."""
    from .cli import run_root

    wanted = ["codex", "gemini", "agy"] if assistant == "all" else [assistant] if assistant in ("codex", "gemini", "agy") else []
    names = {"codex": "Codex", "gemini": "Gemini", "agy": "Antigravity"}
    parts = [codex_frame(run_root(), show_all, a) for a in wanted]
    if assistant in names:
        return True, parts[0] or f"No active {names[assistant]} workbooks."
    return False, "\n".join(filter(None, parts))


def collect(projects: Path, active: float) -> tuple[list[dict], list[dict]]:
    """Relayed runs and recently changed workflow journals."""
    runs = relay_runs()
    journals = []
    for path in find_journals(projects, active):
        try:
            journals.append(read_journal(path))
        except OSError:
            continue
    return runs, journals


def frame_text(projects: Path, usage: Usage, width: int, p: Paint, frame: int, recent: int, active: float,
               show_all: bool = False, assistant: str = "all") -> str:
    only, books = workbooks(show_all, assistant)
    if only:
        return books
    runs, journals = collect(projects, active)
    legacy = render(time.time(), runs, journals, usage.get(), width, p, frame, recent, show_all)
    return "\n".join(filter(None, (legacy, books)))


_SGR = re.compile(r"\033\[[0-9;?]*[A-Za-z]")


def clip_ansi(line: str, width: int) -> str:
    """Cut a coloured line to `width` visible cells, keeping its colour codes, so no line ever wraps."""
    out, used, i = [], 0, 0
    while i < len(line):
        m = _SGR.match(line, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        if used >= width:
            break
        out.append(line[i])
        used += 1
        i += 1
    return "".join(out) + "\033[0m"


def frame_rows(text: str, cols: int, lines: int) -> list[str]:
    rows = [clip_ansi(r, cols) for r in text.split("\n")[: max(1, lines)]]
    return rows + [""] * (lines - len(rows))


def draw_diff(prev: list[str], rows: list[str], full: bool) -> str:
    """Bytes that turn the screen from `prev` into `rows`: only changed rows, inside a synchronized-output block so
    the terminal never shows half a frame. Each row is cleared first, then written (a trailing erase after a
    full-width row would wipe its last cell)."""
    parts = []
    for i, r in enumerate(rows):
        if full or i >= len(prev) or prev[i] != r:
            parts.append(f"\033[{i + 1};1H\033[0m\033[2K{r}")
    if not parts:
        return ""
    return "\033[?2026h" + ("\033[2J" if full else "") + "".join(parts) + "\033[?2026l"


def cmd_watch(ns: argparse.Namespace) -> int:
    import signal

    projects = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    colour = sys.stdout.isatty() and not os.environ.get("NO_COLOR") and not ns.no_color
    p = Paint(colour)
    if ns.once:
        usage = Usage(ns.cswap)
        print(frame_text(projects, usage, shutil.get_terminal_size((120, 40)).columns, p, 0, ns.recent, ns.active_minutes, ns.all, ns.assistant))
        return 0
    usage = Usage(ns.cswap).start()
    resized = [True]
    signal.signal(signal.SIGWINCH, lambda *_: resized.__setitem__(0, True))
    frame_s = 1.0 / max(1.0, ns.fps)
    prev: list[str] = []
    runs: list[dict] = []
    journals: list[dict] = []
    data_at = 0.0
    books_only, books = False, ""
    try:
        # Alternate screen, hidden cursor, no line wrap. The data is read once a second (unchanged files cost one
        # stat); the screen is redrawn ns.fps times a second from it, so spinners and timers move smoothly and
        # only rows that changed are sent (owner, 2026-12-14: the tab froze and refreshed slowly).
        sys.stdout.write("\033[?1049h\033[?25l\033[?7l")
        nxt = time.monotonic()
        while True:
            now = time.time()
            if now - data_at >= ns.interval:
                books_only, books = workbooks(ns.all, ns.assistant)
                if not books_only:
                    runs, journals = collect(projects, ns.active_minutes)
                data_at = now
            full = resized[0]
            resized[0] = False
            size = shutil.get_terminal_size((120, 40))
            if books_only:
                text = books
            else:
                text = render(now, runs, journals, usage.get(), size.columns, p, int(now * 10), ns.recent, ns.all)
                text = "\n".join(filter(None, (text, books)))
            rows = frame_rows(text, size.columns, size.lines)
            out = draw_diff(prev, rows, full)
            if out:
                sys.stdout.write(out)
                sys.stdout.flush()
            prev = rows
            nxt += frame_s
            delay = nxt - time.monotonic()
            if delay < -frame_s:  # fell behind (machine busy): resync instead of racing to catch up
                nxt, delay = time.monotonic(), 0.0
            time.sleep(max(0.0, delay))
    except KeyboardInterrupt:
        return 0
    finally:
        sys.stdout.write("\033[0m\033[?7h\033[?25h\033[?1049l")
        sys.stdout.flush()


def add_parser(sub) -> None:
    p = sub.add_parser("watch", help="live view of every running workflow (relayed or not): steps, agents, accounts and usage")
    p.add_argument("--assistant", choices=["claude", "codex", "gemini", "agy", "all"], default="all")
    p.add_argument("--once", action="store_true", help="print one frame and exit")
    p.add_argument("--interval", type=float, default=1.0, help="seconds between reads of the logs (default 1)")
    p.add_argument("--fps", type=float, default=10.0, help="redraws a second; the spinner has 10 steps a second, so more only costs CPU (default 10)")
    p.add_argument("--recent", type=int, default=3, help="finished steps to show per run (default 3)")
    p.add_argument("--active-minutes", type=float, default=ACTIVE_MINUTES, help="show workflows changed this recently (default 30)")
    p.add_argument("--all", action="store_true", help="also show stopped workflows")
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--cswap", default="cswap")
    p.set_defaults(fn=cmd_watch)
