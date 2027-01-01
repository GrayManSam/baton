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
import base64
import datetime as _dt
import json
import os
import re
import signal
import subprocess
import time
import zlib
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


def usable(acct: dict) -> bool:
    """Does the account carry a usage reading the relay can decide on?

    cswap 1.6 sends `usage: null` with a `usageStatus` such as `token_expired` or `unavailable` when it cannot measure
    an account. Read as 0 %, such an account would look like the one with the most headroom, and a session started on
    an expired login fails at once. Older cswap versions send no `usageStatus`: a present reading counts.
    """
    return acct.get("usage") is not None and acct.get("usageStatus", "ok") == "ok"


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
                 allow: set[int] | None = None, caps: dict[int, float] | None = None) -> dict | None:
    """The account with the most 5-hour headroom that the relay may use, or None.

    Never: disabled accounts, the global (active) account, accounts leased by another relay, accounts at or over
    `start_below` on the 5-hour window or `weekly_max` on the weekly window, or accounts outside `allow`.
    """
    caps = weekly_caps() if caps is None else caps
    ok = []
    for a in accounts:
        n = int(a.get("number", 0))
        if a.get("disabled") or a.get("active") or n in held:
            continue
        if allow is not None and n not in allow:
            continue
        if not usable(a):
            continue
        if _pct(a, "fiveHour") >= start_below or _pct(a, "sevenDay") >= _weekly_limit(a, weekly_max, caps):
            continue
        if int(a.get("number", 0)) in caps and _pct(a, "fiveHour") >= caps[int(a.get("number", 0))]:
            continue  # a reserved account keeps half its 5-hour window for the owner too
        ok.append(a)
    ok.sort(key=lambda a: (_pct(a, "fiveHour"), _pct(a, "sevenDay")))
    return ok[0] if ok else None


CONFIG = Path(os.path.expanduser("~/.config/baton/relay.json"))


def lane_accounts(name: str, path: Path | None = None) -> set[int] | None:
    """Accounts of a named lane in ~/.config/baton/relay.json, e.g. {"lanes": {"work": [1, 2, 17]}}. Read on every
    check, like the caps, so adding an account to a lane reaches running relays without a restart. A missing lane
    means no account (the relay waits) rather than every account, so a typo never spills work into another lane."""
    try:
        raw = (json.loads((path or CONFIG).read_text()).get("lanes") or {}).get(name)
        return {int(x) for x in raw} if raw is not None else set()
    except (OSError, ValueError, AttributeError, TypeError):
        return set()


def parse_accounts(spec: str | None):
    """--accounts value: None (any enabled account), "1,2,9" (a fixed set) or "lane:NAME" (read live from relay.json).
    Returns a set, None, or a zero-argument function giving the current set."""
    if not spec:
        return None
    if spec.startswith("lane:"):
        name = spec[5:]
        return lambda: lane_accounts(name)
    return {int(x) for x in spec.split(",")}


def account_models(path: Path | None = None) -> dict[int, str]:
    """Per-account session model from ~/.config/baton/relay.json, e.g. {"models": {"3": "claude-fable-5-2"}}. Read at
    every launch. Accounts not listed run Claude Code's default model."""
    try:
        raw = json.loads((path or CONFIG).read_text()).get("models") or {}
        return {int(k): str(v) for k, v in raw.items() if v}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _model_window(acct: dict, model: str) -> float | None:
    """The account's own weekly window for `model` (cswap's "scoped" readings, e.g. name "Fable"), or None."""
    for w in ((acct.get("usage") or {}).get("scoped") or []):
        if isinstance(w, dict) and str(w.get("name", "")).lower() in model.lower():
            try:
                return float(w.get("pct") or 0.0)
            except (TypeError, ValueError):
                return 100.0
    return None


def session_model(acct: dict, models: dict[int, str] | None = None) -> str | None:
    """The model to start a session with on `acct`: its configured model while that model's own window has room,
    otherwise None (Claude Code's default), so a spent Fable window never blocks an account that has general room."""
    models = account_models() if models is None else models
    m = models.get(int(acct.get("number", 0)))
    if not m:
        return None
    pct = _model_window(acct, m)
    return None if pct is not None and pct >= HARD_LIMIT else m


def weekly_caps(path: Path | None = None) -> dict[int, float]:
    """Per-account weekly caps from ~/.config/baton/relay.json, e.g. {"weeklyCaps": {"13": 50}}: relays never start
    on, and always leave, an account at or over its cap, so it keeps room for the owner's own chats. Read on every
    check, so editing the file takes effect without restarting relays. A missing or broken file means no caps."""
    try:
        raw = json.loads((path or CONFIG).read_text()).get("weeklyCaps") or {}
        return {int(k): float(v) for k, v in raw.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _weekly_limit(a: dict, weekly_max: float, caps: dict[int, float]) -> float:
    return min(weekly_max, caps.get(int(a.get("number", 0)), weekly_max))


# Past the hand-off mark a session keeps going if no other account can take over, since stopping would only leave
# the run idle while this account still has room. It stops here regardless, just short of the hard limit.
HARD_LIMIT = 97.0  # cswap readings lag: at 98 % a session already hit the real limit


def _should_hand_off(a: dict, accounts: list[dict], held: dict[int, str], start_below: float, weekly_max: float,
                     allow: set[int] | None = None) -> bool:
    """True when the pinned account `a` is past its hand-off mark and handing off now is worth it: another account can
    take the run, or `a` is at the hard limit. Otherwise the session stays, so the run never sits idle waiting."""
    if _pct(a, "fiveHour") >= HARD_LIMIT or _pct(a, "sevenDay") >= HARD_LIMIT:
        return True
    cap = weekly_caps().get(int(a.get("number", 0)))
    if cap is not None and (_pct(a, "sevenDay") >= cap or _pct(a, "fiveHour") >= cap):
        return True  # a reserved account is left at its cap (either window) even if the run has to wait
    return pick_account(accounts, held, start_below, weekly_max, allow) is not None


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


# ── saved results, embedded in the script ───────────────────────────────────
# Workflow scripts cannot read files, so the kit has an agent copy each checkpoint back. On a run with hundreds of
# kilobytes of results that costs more than a hand-off saves. The relay can read files: it gives the session a copy of
# the script with the index and the values embedded (deflate + base64), and the kit's two readers use those instead.

_MAX_SCRIPT = 500_000  # the Workflow tool refuses scripts over 512 KiB
_READ_LEDGER = "async function batonReadLedger("
_LOAD_CHECKPOINT = "async function batonLoadCheckpoint("

_EMBED_JS = r"""
// ── saved results embedded by `baton relay` ──
const BATON_EMBEDDED = __DATA__
function batonInflate(b64) {
  const A = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
  const src = []
  for (let i = 0, acc = 0, n = 0; i < b64.length; i++) {
    const c = A.indexOf(b64[i])
    if (c < 0) break
    acc = ((acc << 6) | c) & 0xffffff; n += 6
    if (n >= 8) { n -= 8; src.push((acc >> n) & 255) }
  }
  let pos = 0, bit = 0
  const bits = (n) => { let v = 0; for (let i = 0; i < n; i++) { if (pos >= src.length) throw new Error('truncated'); v |= ((src[pos] >> bit) & 1) << i; if (++bit === 8) { bit = 0; pos++ } } return v }
  const tree = (lens) => {
    const count = new Array(16).fill(0), offs = new Array(16).fill(0), syms = []
    for (const l of lens) count[l]++
    count[0] = 0
    for (let i = 1; i < 16; i++) offs[i] = offs[i - 1] + count[i - 1]
    lens.forEach((l, i) => { if (l) syms[offs[l]++] = i })
    return { count, syms }
  }
  const decode = (t) => {
    let code = 0, first = 0, index = 0
    for (let l = 1; l < 16; l++) {
      code |= bits(1)
      const c = t.count[l]
      if (code - c < first) return t.syms[index + (code - first)]
      index += c; first = (first + c) << 1; code <<= 1
    }
    throw new Error('bad code')
  }
  const LB = [3,4,5,6,7,8,9,10,11,13,15,17,19,23,27,31,35,43,51,59,67,83,99,115,131,163,195,227,258]
  const LX = [0,0,0,0,0,0,0,0,1,1,1,1,2,2,2,2,3,3,3,3,4,4,4,4,5,5,5,5,0]
  const DB = [1,2,3,4,5,7,9,13,17,25,33,49,65,97,129,193,257,385,513,769,1025,1537,2049,3073,4097,6145,8193,12289,16385,24577]
  const DX = [0,0,0,0,1,1,2,2,3,3,4,4,5,5,6,6,7,7,8,8,9,9,10,10,11,11,12,12,13,13]
  const out = []
  let last = 0
  while (!last) {
    last = bits(1)
    const type = bits(2)
    if (type === 0) {
      if (bit) { bit = 0; pos++ }
      const len = src[pos] | (src[pos + 1] << 8); pos += 4
      for (let i = 0; i < len; i++) out.push(src[pos++])
      continue
    }
    let lt, dt
    if (type === 1) {
      lt = tree(Array.from({ length: 288 }, (_, i) => (i < 144 ? 8 : i < 256 ? 9 : i < 280 ? 7 : 8)))
      dt = tree(new Array(30).fill(5))
    } else {
      const hl = bits(5) + 257, hd = bits(5) + 1, hc = bits(4) + 4, cl = new Array(19).fill(0)
      for (let i = 0; i < hc; i++) cl[[16,17,18,0,8,7,9,6,10,5,11,4,12,3,13,2,14,1,15][i]] = bits(3)
      const ct = tree(cl), lens = []
      while (lens.length < hl + hd) {
        const s = decode(ct)
        if (s < 16) { lens.push(s); continue }
        const v = s === 16 ? lens[lens.length - 1] : 0
        let n = s === 16 ? 3 + bits(2) : s === 17 ? 3 + bits(3) : 11 + bits(7)
        while (n--) lens.push(v)
      }
      lt = tree(lens.slice(0, hl)); dt = tree(lens.slice(hl))
    }
    for (;;) {
      const s = decode(lt)
      if (s === 256) break
      if (s < 256) { out.push(s); continue }
      const len = LB[s - 257] + bits(LX[s - 257]), d = decode(dt), dist = DB[d] + bits(DX[d])
      for (let i = 0; i < len; i++) out.push(out[out.length - dist])
    }
  }
  let text = ''
  for (let i = 0; i < out.length; i += 4096) text += String.fromCharCode(...out.slice(i, i + 4096))
  return text
}
async function batonReadLedger() {
  if (BATON_EMBEDDED.runDir !== RUN_DIR) return batonReadLedgerByAgent()
  log(`baton: run ${BATON_RUN_ID}, ${BATON_EMBEDDED.index.length} checkpoint(s) embedded by the relay`)
  return new Map(BATON_EMBEDDED.index.map((e) => [e.key, { size: e.size, mtime: e.mtime }]))
}
async function batonLoadCheckpoint(ckKey, name, schema) {
  const packed = BATON_EMBEDDED.runDir === RUN_DIR ? BATON_EMBEDDED.values[ckKey] : undefined
  if (packed !== undefined) {
    try { return JSON.parse(batonInflate(packed)) } catch (e) { log(`baton: embedded result of ${name} is unreadable (${e.message}); loading it with an agent`) }
  }
  return batonLoadCheckpointByAgent(ckKey, name, schema)
}

"""


def _pack(value) -> str:
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    return base64.b64encode(c.compress(json.dumps(value, separators=(",", ":")).encode()) + c.flush()).decode()


def embed_checkpoints(script: Path, args: dict, out: Path) -> Path:
    """Write a copy of `script` with this run's checkpoints embedded and return it; return `script` itself when there
    is nothing to embed or the script has no baton kit (the kit then reads checkpoints with agents, as before)."""
    try:
        src = script.read_text()
    except OSError:
        return script
    name = re.search(r"^const BATON_NAME = '([^']+)'", src, re.M)
    if not name or src.count(_READ_LEDGER) != 1 or src.count(_LOAD_CHECKPOINT) != 1:
        return script
    run_id = re.sub(r"[^A-Za-z0-9._-]", "-", str(args["runId"]))
    root = re.search(r"^const BATON_RUN_ROOT = .*'([^']+)'\s*$", src, re.M)
    run_dir = args.get("runDir") or (f"{args.get('runRoot') or (root and root.group(1))}/{name.group(1)}/{run_id}")
    index, values = [], {}
    for p in sorted(Path(run_dir).glob("*.json")):
        if p.name.startswith("_"):
            continue
        try:
            v = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(v, dict) and "value" in v:
            st = p.stat()
            index.append({"key": p.stem, "size": st.st_size, "mtime": int(st.st_mtime)})
            values[p.stem] = _pack(v["value"])
    if not index:
        return script
    room = _MAX_SCRIPT - len(src.encode()) - len(_EMBED_JS) - len(json.dumps(index)) - 2000
    fit = {}
    for k in sorted(values, key=lambda k: len(values[k])):  # what does not fit is still loaded by an agent
        room -= len(values[k]) + len(k) + 8
        if room < 0:
            break
        fit[k] = values[k]
    data = json.dumps({"runDir": run_dir, "index": index, "values": fit})
    src = src.replace(_LOAD_CHECKPOINT, "async function batonLoadCheckpointByAgent(")
    src = src.replace(_READ_LEDGER, _EMBED_JS.replace("__DATA__", data) + "async function batonReadLedgerByAgent(")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(src)
    return out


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


def _session_env() -> dict[str, str]:
    """The session's environment. A headless session ends its turn once the workflow is launched, and Claude Code then
    stops background work after 10 minutes by default, which kills every step longer than that. 0 waits for the
    workflow; the relay's own usage checks (and --max-session-minutes) decide when a session ends.
    """
    return {**os.environ, "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}


def _launch(n: int, prompt: str, cwd: Path, log_path: Path, cswap: str, script_dir: Path | None = None,
            model: str | None = None) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as log:
        return subprocess.Popen(
            # The Workflow tool only loads scripts from the working directory or an added one.
            [cswap, "run", str(n), "--require-session", "--", "-p", prompt, "--output-format", "stream-json", "--verbose",
             *(["--add-dir", str(script_dir)] if script_dir else []), *(["--model", model] if model else [])],
            cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            env=_session_env(),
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
    allow_spec = allow

    def allowed() -> set[int] | None:
        return allow_spec() if callable(allow_spec) else allow_spec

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
                try:
                    accounts = read_accounts(cswap)
                except (OSError, ValueError, subprocess.SubprocessError) as e:
                    # cswap can be missing for a moment (reinstalled, upgraded) or print something that is not JSON.
                    # Waiting costs nothing; dying here would stop the run until someone restarts it.
                    save(state=f"waiting: cswap list failed ({type(e).__name__}); retrying")
                    time.sleep(max(poll, 60))
                    continue
                acct = pick_account(accounts, leases(root), start_below, weekly_max, allowed())
                if acct is not None and not _take_lease(root, int(acct["number"]), run_id):
                    acct = None  # another relay claimed it a moment ago: pick again
                    continue
                if acct is None:
                    save(state="waiting for an account with headroom")
                    time.sleep(max(poll, 60))
            current = int(acct["number"])
            offset = log_path.stat().st_size if log_path.exists() else 0
            launched = embed_checkpoints(Path(script), args, rdir / "script.js")  # fresh at every hand-off
            model = session_model(acct)
            from . import peer as _peer  # noqa: PLC0415 - avoids an import cycle
            pargs = _peer.kit_args()  # re-read on every hop, so peer routing edits apply to the next session
            run_args = {**args, "peers": pargs} if pargs and "peers" not in args else args
            proc = _launch(current, session_prompt(str(launched), run_args, result_path), cwd, log_path, cswap, launched.parent,
                           model=model)
            status["hops"].append({"hop": hop, "account": current, "email": acct.get("email"), "model": model or "default",
                                   "at": _now()})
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
                    accounts_now = read_accounts(cswap)
                    a = next((x for x in accounts_now if int(x.get("number", 0)) == current), None)
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue
                if max_session and time.monotonic() - began >= max_session:
                    reason = f"session reached its {max_session:.0f}s limit"
                elif a is None or a.get("disabled"):
                    reason = "account disabled or removed"
                elif not usable(a):
                    continue  # no reading right now (cswap could not measure it): keep the session, look again
                elif model and (_model_window(a, model) or 0.0) >= HARD_LIMIT:
                    # its own model window ran out: start again, on the default model if nothing better is free
                    reason = f"{model} window at {_model_window(a, model):.0f}%"
                elif (_pct(a, "fiveHour") >= min(handoff, weekly_caps().get(current, handoff))
                      or _pct(a, "sevenDay") >= _weekly_limit(a, weekly_max, weekly_caps())):
                    over = (f"5-hour window at {_pct(a, 'fiveHour'):.0f}%" if _pct(a, "fiveHour") >= handoff
                            else f"weekly window at {_pct(a, 'sevenDay'):.0f}%")
                    if _should_hand_off(a, accounts_now, leases(root), start_below, weekly_max, allowed()):
                        reason = over
                    elif status.get("state") != f"running: {over}, no account to hand to; staying until {HARD_LIMIT:.0f}%":
                        save(state=f"running: {over}, no account to hand to; staying until {HARD_LIMIT:.0f}%")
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
    allow = parse_accounts(ns.accounts)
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
    p.add_argument("--handoff", type=float, default=95.0, help="hand off when the pinned account's 5-hour window reaches this %% and another account can take over (default 95)")
    p.add_argument("--start-below", type=float, default=85.0, help="only start on an account whose 5-hour window is below this %% (default 85)")
    p.add_argument("--weekly-max", type=float, default=98.0, help="never start on an account whose weekly window is at or above this %%, and hand off from one when another can take over (default 98)")
    p.add_argument("--poll", type=float, default=20.0, help="seconds between usage checks (default 20)")
    p.add_argument("--max-hops", type=int, default=40, help="give up after this many hand-offs (default 40)")
    p.add_argument("--accounts", help="account numbers the relay may use: \"1,2,9\", or \"lane:NAME\" to read the lane from ~/.config/baton/relay.json on every check (default: any enabled)")
    p.add_argument("--max-session-minutes", type=float, default=0.0, help="also hand off after this many minutes in one session (0 = off; useful for testing)")
    p.add_argument("--cswap", default="cswap", help="cswap executable")
    p.set_defaults(fn=cmd_relay)
