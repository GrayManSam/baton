"""`baton relay`: run a workflow in a session pinned to one account, and hand it to a fresh account before that one runs out.

Why: every Claude Code session shares the global login. When an account switcher (cswap) changes that login,
Claude Code pauses the session's workflows until the user sends a message. baton does not work around that check.
Instead, the relay never changes the login under a running session. Each run lives in its own headless session
started with `cswap run N --require-session`, which gives the session its own config dir (CLAUDE_CONFIG_DIR) and so
its own login. The global switcher can move freely; pinned sessions never notice.

When the pinned account nears its 5-hour or weekly limit, or the session ends without finishing, the relay stops
that session and starts the same workflow, with the same args.runId, in a new session on the account with the most
headroom. The baton kit's checkpoints turn that into a resume: finished steps are reused, and restarted steps are
told to continue their partial work. Accounts cswap marks disabled, the global account and accounts leased by other
relays are never used.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import signal
import subprocess
import time
from pathlib import Path

DONE = "RELAY-DONE"
FAILED = "RELAY-FAILED"


def relay_root() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return Path(base) / "baton" / "relay"


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(value, indent=2))
    os.replace(tmp, path)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# ── accounts ────────────────────────────────────────────────────────────────

def read_accounts(cswap: str = "cswap") -> list[dict]:
    """Accounts as `cswap list --json` reports them."""
    out = subprocess.run([cswap, "list", "--json"], capture_output=True, text=True, timeout=120).stdout
    data = json.loads(out)
    return data if isinstance(data, list) else data.get("accounts", [])


def _pct(acct: dict, window: str) -> float:
    try:
        return float(((acct.get("usage") or {}).get(window) or {}).get("pct") or 0.0)
    except (TypeError, ValueError):
        return 100.0


def leases(root: Path | None = None) -> dict[int, str]:
    """Accounts held by live relays: {account number: runId}. Leases of dead relays are dropped."""
    root = root or relay_root()
    held: dict[int, str] = {}
    for p in (root / "leases").glob("*.json"):
        try:
            v = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if _pid_alive(int(v.get("pid", 0))):
            held[int(p.stem)] = v.get("runId", "?")
        else:
            p.unlink(missing_ok=True)
    return held


def pick_account(accounts: list[dict], held: dict[int, str], start_below: float, weekly_max: float,
                 allow: set[int] | None = None) -> dict | None:
    """The account with the most 5-hour headroom that the relay may use, or None.

    Never: disabled accounts, the global (active) account, accounts leased by another relay, accounts at or over
    `start_below` on the 5-hour window or `weekly_max` on the weekly window, or accounts outside `allow`.
    """
    ok = []
    for a in accounts:
        n = int(a.get("number", 0))
        if a.get("disabled") or a.get("active") or n in held:
            continue
        if allow is not None and n not in allow:
            continue
        if _pct(a, "fiveHour") >= start_below or _pct(a, "sevenDay") >= weekly_max:
            continue
        ok.append(a)
    ok.sort(key=lambda a: (_pct(a, "fiveHour"), _pct(a, "sevenDay")))
    return ok[0] if ok else None


def _take_lease(root: Path, n: int, run_id: str) -> bool:
    """Claim account n atomically. False when a live relay already holds it (two relays started together)."""
    path = root / "leases" / f"{n}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps({"pid": os.getpid(), "runId": run_id, "since": _now()}).encode()
    for _ in range(2):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            try:
                held = json.loads(path.read_text())
            except (OSError, ValueError):
                held = {}
            if held.get("pid") == os.getpid():
                return True
            if _pid_alive(int(held.get("pid", 0))):
                return False
            path.unlink(missing_ok=True)  # a dead relay's lease
            continue
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        return True
    return False


def _drop_lease(root: Path, n: int | None) -> None:
    """Release account n, only if this relay holds it (never another relay's lease)."""
    if n is None:
        return
    path = root / "leases" / f"{n}.json"
    try:
        if json.loads(path.read_text()).get("pid") == os.getpid():
            path.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


# ── the pinned session ──────────────────────────────────────────────────────

def session_prompt(script: str, args: dict, result_path: Path) -> str:
    return (
        f"You are a relay session for a long baton workflow. Run the workflow with the Workflow tool: "
        f"scriptPath {json.dumps(script)}, args {json.dumps(args)}. Then wait for its completion notification; do "
        f"not do the workflow's work yourself and do not edit any file except the result file below.\n"
        f"- If it completes: write its full result as JSON to {result_path}, then reply with exactly the line "
        f"{DONE}.\n"
        f"- If it fails: reply with the line {FAILED} followed by the failure text. Do not retry and do not fix "
        f"anything: the relay supervisor decides what happens next, and a rerun with the same runId reuses every "
        f"finished step."
    )


def _launch(n: int, prompt: str, cwd: Path, log_path: Path, cswap: str, script_dir: Path | None = None) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "ab")
    return subprocess.Popen(
        # The Workflow tool only loads scripts from the working directory or an added one.
        [cswap, "run", str(n), "--require-session", "--", "-p", prompt, "--output-format", "stream-json", "--verbose",
         *(["--add-dir", str(script_dir)] if script_dir else [])],
        cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )


def _stop(proc: subprocess.Popen, grace: float = 20.0) -> None:
    """Stop the session and everything it started (its own process group)."""
    if proc.poll() is not None:
        return
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _session_said(log_path: Path, offset: int) -> str:
    """The final result text of the session written to the log after `offset`, or ''."""
    try:
        with open(log_path, "rb") as f:
            f.seek(offset)
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    said = ""
    for line in chunk.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("type") == "result":
            said = str(e.get("result") or "")
    return said


def relay(script: str, args: dict, cwd: Path, handoff: float, weekly_max: float, start_below: float,
          poll: float, max_hops: int, cswap: str, allow: set[int] | None, root: Path | None = None,
          max_session: float = 0.0) -> int:
    root = root or relay_root()
    run_id = str(args["runId"])
    rdir = root / run_id
    status_path, result_path, log_path = rdir / "status.json", rdir / "result.json", rdir / "session.log"
    result_path.unlink(missing_ok=True)
    status = {"runId": run_id, "script": script, "cwd": str(cwd), "pid": os.getpid(), "state": "starting",
              "account": None, "hops": [], "startedAt": _now()}

    def save(**kw):
        status.update(kw, updatedAt=_now())
        _write_json(status_path, status)

    save()
    current: int | None = None
    proc: subprocess.Popen | None = None
    try:
        for hop in range(1, max_hops + 1):
            acct = None
            while acct is None:
                acct = pick_account(read_accounts(cswap), leases(root), start_below, weekly_max, allow)
                if acct is not None and not _take_lease(root, int(acct["number"]), run_id):
                    acct = None  # another relay claimed it a moment ago: pick again
                    continue
                if acct is None:
                    save(state="waiting for an account with headroom")
                    time.sleep(max(poll, 60))
            current = int(acct["number"])
            offset = log_path.stat().st_size if log_path.exists() else 0
            proc = _launch(current, session_prompt(script, args, result_path), cwd, log_path, cswap, Path(script).parent)
            status["hops"].append({"hop": hop, "account": current, "email": acct.get("email"), "at": _now()})
            save(state="running", account=current)
            reason = ""
            began = time.monotonic()
            while True:
                if proc.poll() is not None:
                    said = _session_said(log_path, offset)
                    if said.strip().startswith(DONE) and result_path.exists():
                        save(state="done", finishedAt=_now())
                        return 0
                    if said.strip().startswith(FAILED) and "interrupted" not in said and "limit" not in said:
                        save(state="failed", error=said[:2000])
                        return 1
                    reason = f"session ended without finishing ({said[:200] or 'no result'})"
                    break
                time.sleep(poll)
                try:
                    a = next((x for x in read_accounts(cswap) if int(x.get("number", 0)) == current), None)
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue
                if max_session and time.monotonic() - began >= max_session:
                    reason = f"session reached its {max_session:.0f}s limit"
                elif a is None or a.get("disabled"):
                    reason = "account disabled or removed"
                elif _pct(a, "fiveHour") >= handoff:
                    reason = f"5-hour window at {_pct(a, 'fiveHour'):.0f}%"
                elif _pct(a, "sevenDay") >= weekly_max:
                    reason = f"weekly window at {_pct(a, 'sevenDay'):.0f}%"
                if reason:
                    break
            status["hops"][-1]["ended"] = reason
            save(state=f"handing off: {reason}")
            _stop(proc)
            _drop_lease(root, current)
            current = None
        save(state=f"stopped after {max_hops} hand-offs")
        return 1
    finally:
        if proc is not None:
            _stop(proc)
        _drop_lease(root, current)


# ── CLI ─────────────────────────────────────────────────────────────────────

def cmd_relay(ns: argparse.Namespace) -> int:
    if ns.action == "status":
        root = relay_root()
        rows = sorted(root.glob("*/status.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not rows:
            print("no relays")
        for p in rows:
            s = json.loads(p.read_text())
            alive = "live" if _pid_alive(int(s.get("pid", 0))) else "ended"
            print(f"{s['runId']:36} {alive:5} {s.get('state', '?'):40} account {s.get('account')}  hops {len(s.get('hops', []))}")
        return 0
    args = json.loads(ns.args) if ns.args else {}
    args["runId"] = ns.run_id
    allow = {int(x) for x in ns.accounts.split(",")} if ns.accounts else None
    script = str(Path(ns.script).expanduser().resolve())
    return relay(script, args, Path(ns.cwd).expanduser().resolve(), ns.handoff, ns.weekly_max, ns.start_below,
                 ns.poll, ns.max_hops, ns.cswap, allow, max_session=ns.max_session_minutes * 60)


def add_parser(sub) -> None:
    p = sub.add_parser("relay", help="run a workflow in a session pinned to one account and hand it to a fresh account before that one runs out")
    p.add_argument("action", choices=["start", "status"])
    p.add_argument("--script", help="workflow script (.js) with the baton kit applied")
    p.add_argument("--run-id", help="args.runId: the checkpoint key that makes every hand-off a resume")
    p.add_argument("--args", help="other workflow args as a JSON object")
    p.add_argument("--cwd", default=".", help="session working directory (the git repo, for worktree isolation)")
    p.add_argument("--handoff", type=float, default=90.0, help="hand off when the pinned account's 5-hour window reaches this %% (default 90)")
    p.add_argument("--start-below", type=float, default=50.0, help="only start on an account whose 5-hour window is below this %% (default 50)")
    p.add_argument("--weekly-max", type=float, default=95.0, help="never use or keep an account whose weekly window is at or above this %% (default 95)")
    p.add_argument("--poll", type=float, default=20.0, help="seconds between usage checks (default 20)")
    p.add_argument("--max-hops", type=int, default=40, help="give up after this many hand-offs (default 40)")
    p.add_argument("--accounts", help="comma-separated account numbers the relay may use (default: any enabled)")
    p.add_argument("--max-session-minutes", type=float, default=0.0, help="also hand off after this many minutes in one session (0 = off; useful for testing)")
    p.add_argument("--cswap", default="cswap", help="cswap executable")
    p.set_defaults(fn=cmd_relay)
