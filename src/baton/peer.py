"""baton peer: run one workflow step on another provider (Codex or Grok) instead of a Claude subagent.

Workflow scripts can't read or write files, so the kit hands a step to a small dispatcher agent whose prompt holds the
task between two marker lines. That agent runs `baton peer run --nonce N ...`. baton reads the task straight from the
dispatcher's own transcript (no model ever retypes it), adds the step's persona profile, and runs the provider's
headless CLI in the step's working directory (its git worktree, when the step uses one).

A step can take longer than an agent's 10-minute shell limit, so `run` starts a detached job keyed by the nonce and
waits at most --wait seconds. If the job is still running it prints {"state": "running"} and the dispatcher runs the
same command again, which re-attaches to the same job.

Providers are tried in order. A usage limit, a missing CLI, a daily cost cap or a failure moves on to the next one; when
none succeeds the kit falls back to a normal Claude step. Settings live in ~/.config/baton/relay.json under "peers":

  "peers": {
    "order": ["codex", "grok"],
    "agentTypes": ["*"],                       # which steps go to peers ("*" = every step with an agentType)
    "codex": {"model": "gpt-6.3-astra", "maxParallel": 3, "timeoutMin": 90},
    "grok":  {"model": "grok-4.7", "maxParallel": 3, "timeoutMin": 90, "dailyUsdCap": 25}
  }
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import relay as _relay

STATE = Path(os.path.expanduser("~/.local/state/baton/peer"))
LEDGER = STATE / "ledger.jsonl"
AGENTS = Path(os.path.expanduser("~/.claude/agents"))
PROJECTS = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
DEFAULTS = {
    "order": ["codex", "grok"],
    "agentTypes": ["*"],
    "exclude": ["engagement-warden"],
    "codex": {"model": "gpt-6.3-astra", "maxParallel": 3, "timeoutMin": 90},
    # useApiKey false: run grok signed in with the grok.com subscription (flat monthly) instead of XAI_API_KEY
    # (per-use billing). The API key wins when it is set, so baton removes it from grok's environment.
    "grok": {"model": "grok-4.7", "maxParallel": 3, "timeoutMin": 90, "useApiKey": False, "dailyUsdCap": None},
}


def provider_env(provider: str, ps: dict) -> dict:
    env = dict(os.environ)
    if provider == "grok" and not ps.get("useApiKey"):
        env.pop("XAI_API_KEY", None)
    return env


def billed(provider: str, ps: dict) -> bool:
    """Whether a job's reported cost is real per-use billing (grok on an API key), not a subscription estimate."""
    return provider == "grok" and bool(ps.get("useApiKey"))
LIMIT = re.compile(r"usage limit|rate limit|quota|too many requests|\b429\b|insufficient (credit|balance|funds)|"
                   r"exceeded your|billing|out of credits|try again (later|in)", re.I)
START, END = "<<<BATON-PEER-TASK {}>>>", "<<<END BATON-PEER-TASK {}>>>"
SSTART, SEND = "<<<BATON-PEER-SCHEMA {}>>>", "<<<END BATON-PEER-SCHEMA {}>>>"


# ── settings ────────────────────────────────────────────────────────────────

def settings(path: Path | None = None) -> dict:
    """The "peers" block of relay.json over the defaults (read on every call, so edits apply to the next step)."""
    out = json.loads(json.dumps(DEFAULTS))
    try:
        cfg = json.loads((path or _relay.CONFIG).read_text()).get("peers") or {}
    except (OSError, ValueError):
        cfg = {}
    for k, v in cfg.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def kit_args(path: Path | None = None) -> dict | None:
    """What the relay passes to a workflow as args.peers (only the routing; the kit can't read files)."""
    try:
        cfg = json.loads((path or _relay.CONFIG).read_text()).get("peers")
    except (OSError, ValueError):
        return None
    if not cfg or cfg.get("enabled") is False:
        return None
    s = settings(path)
    src = Path(__file__).resolve().parents[1]
    return {"order": list(s["order"]), "agentTypes": list(s["agentTypes"]), "exclude": list(s.get("exclude") or []),
            "cmd": f"PYTHONPATH={src} {sys.executable} -m baton"}


# ── reading the task ────────────────────────────────────────────────────────

def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def _between(text: str, a: str, b: str) -> str | None:
    i = text.find(a)
    if i < 0:
        return None
    j = text.find(b, i + len(a))
    if j < 0:
        return None
    return text[i + len(a): j].strip("\n")


def find_task(nonce: str, roots: list[Path] | None = None, minutes: float = 240) -> tuple[str, dict | None]:
    """The task text (and schema, if any) between the nonce's markers in a recent subagent transcript."""
    a, b = START.format(nonce), END.format(nonce)
    sa, sb = SSTART.format(nonce), SEND.format(nonce)
    cutoff = time.time() - minutes * 60
    files = []
    for root in roots or [PROJECTS]:
        for f in root.glob("*/*/subagents/**/agent-*.jsonl"):
            try:
                if f.stat().st_mtime >= cutoff:
                    files.append(f)
            except OSError:
                continue
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    for f in files:
        try:
            raw = f.read_text(errors="replace")
        except OSError:
            continue
        if a not in raw:
            continue
        for line in raw.splitlines():
            if a not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            for s in _strings(rec):
                task = _between(s, a, b)
                if task is None:
                    continue
                schema = _between(s, sa, sb)
                return task, (json.loads(schema) if schema else None)
    raise LookupError(f"no transcript holds the task for nonce {nonce}")


def profile(agent_type: str | None) -> str:
    """The persona body of ~/.claude/agents/<type>.md (frontmatter removed), or ''."""
    if not agent_type:
        return ""
    p = AGENTS / f"{agent_type}.md"
    try:
        text = p.read_text()
    except OSError:
        return ""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end > 0:
            text = text[end + 4:]
    return text.strip()


def compose(task: str, agent_type: str | None, schema: dict | None) -> str:
    parts = []
    body = profile(agent_type)
    if body:
        parts.append(f"# Your role\n{body}")
    parts.append(f"# Your task\n{task}")
    if schema:
        parts.append("# How to answer\nWhen the task is finished, end your reply with ONE JSON object that matches this "
                     "JSON Schema, and nothing after it:\n" + json.dumps(schema))
    parts.append("Work in the current directory. Commit on the branch you are on when the task asks for commits. "
                 "Never push, tag, deploy or touch main. Never add AI or tool attribution (no Co-Authored-By lines, "
                 "no 'generated by' notes) to commits, code comments or docs.")
    return "\n\n".join(parts)


# ── output ──────────────────────────────────────────────────────────────────

def last_json(text: str):
    """The last JSON object in text (models often write a sentence before it)."""
    dec = json.JSONDecoder()
    found = None
    i = text.find("{")
    while i >= 0:
        try:
            obj, n = dec.raw_decode(text, i)
            found = obj
            i = text.find("{", i + n)
        except ValueError:
            i = text.find("{", i + 1)
    return found


def fits(obj, schema: dict | None) -> bool:
    """A light check: an object with every required key (full validation happens again at the caller)."""
    if not schema:
        return True
    if not isinstance(obj, dict):
        return False
    return all(k in obj for k in schema.get("required", []))


# ── providers ───────────────────────────────────────────────────────────────

_CANDIDATES = {
    # Background services don't get the shell's PATH (fnm's per-shell node path, ~/.grok/bin), and codex's launcher
    # is a node script; the npm package also ships the native binary, which needs no node.
    "codex": ["~/.local/share/fnm/node-versions/*/installation/lib/node_modules/@openai/codex/node_modules/"
              "@openai/codex-linux-x64/vendor/*/bin/codex",
              "~/.local/share/fnm/node-versions/*/installation/bin/codex", "~/.npm-global/bin/codex",
              "/usr/local/bin/codex"],
    "grok": ["~/.grok/bin/grok", "/usr/local/bin/grok"],
}


def binary(provider: str, ps: dict | None = None) -> str | None:
    """The provider CLI: peers.<provider>.bin, then PATH, then known install places (newest version first)."""
    import glob
    ps = ps or {}
    if ps.get("bin"):
        b = os.path.expanduser(str(ps["bin"]))
        return b if os.access(b, os.X_OK) else None
    if shutil.which(provider):
        return shutil.which(provider)
    for pat in _CANDIDATES.get(provider, []):
        hits = sorted(glob.glob(os.path.expanduser(pat)), key=lambda h: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", h)],
                      reverse=True)
        for h in hits:
            if os.access(h, os.X_OK):
                return h
    return None

def _git_dirs(cwd: Path) -> list[str]:
    """A worktree's commits land in the main repo's .git; make it writable for the provider's sandbox."""
    try:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd,
                                capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return []
    return [common] if common and not common.startswith(str(cwd)) else []


def command(provider: str, model: str, prompt: str, cwd: Path, job: Path, schema: dict | None,
            exe: str | None = None) -> list[str]:
    if provider == "codex":
        cmd = [exe or "codex", "exec", "--skip-git-repo-check", "--ephemeral", "-s", "workspace-write", "-m", model,
               "-C", str(cwd), "-o", str(job / "answer.txt")]
        for d in _git_dirs(cwd):
            cmd += ["--add-dir", d]
        if schema and schema.get("additionalProperties") is False:
            (job / "schema.json").write_text(json.dumps(schema))
            cmd += ["--output-schema", str(job / "schema.json")]
        return cmd + [prompt]
    if provider == "grok":
        cmd = [exe or "grok", "-p", prompt, "--always-approve", "--output-format", "json", "-m", model, "--cwd", str(cwd)]
        for d in _git_dirs(cwd):
            cmd += ["--add-dir", d]
        return cmd
    raise ValueError(f"unknown provider {provider}")


def answer(provider: str, job: Path, out: str) -> tuple[str, float]:
    """The provider's final text and its cost in USD (0 when the CLI does not report one)."""
    if provider == "codex":
        try:
            return (job / "answer.txt").read_text(), 0.0
        except OSError:
            return "", 0.0
    try:
        d = json.loads(out)
        return d.get("text") or "", float(d.get("total_cost_usd") or 0)
    except ValueError:
        return out, 0.0


def spent_today(provider: str) -> float:
    day = time.strftime("%Y-%m-%d")
    total = 0.0
    try:
        for line in LEDGER.read_text().splitlines():
            r = json.loads(line)
            if r.get("provider") == provider and r.get("day") == day:
                total += float(r.get("usd") or 0)
    except (OSError, ValueError):
        pass
    return total


def _record(**r) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    r.setdefault("day", time.strftime("%Y-%m-%d"))
    r.setdefault("at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    with LEDGER.open("a") as f:
        f.write(json.dumps(r) + "\n")


class Slot:
    """At most maxParallel jobs per provider across every workflow on this machine (file locks)."""

    def __init__(self, provider: str, n: int):
        self.provider, self.n, self.fh = provider, max(1, int(n)), None

    def take(self) -> bool:
        """Take a free slot now, or return False (the caller tries the next provider)."""
        d = STATE / "slots"
        d.mkdir(parents=True, exist_ok=True)
        for i in range(self.n):
            fh = open(d / f"{self.provider}-{i}.lock", "w")
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fh = fh
                return True
            except OSError:
                fh.close()
        return False

    def __enter__(self):
        while not self.take():
            time.sleep(5)
        return self

    def __exit__(self, *exc):
        if self.fh:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()


def run_job(job: Path) -> dict:
    """The detached worker: try each provider in order, write result.json in the job folder."""
    spec = json.loads((job / "spec.json").read_text())
    s = settings()
    errors: list[str] = []
    pending = list(spec["providers"])
    while pending:
        free = None
        for provider in pending:
            slot = Slot(provider, (s.get(provider) or {}).get("maxParallel", 3))
            if slot.take():
                free = (provider, slot)
                break
        if free is None:  # every remaining provider is full: wait for the first one
            free = (pending[0], Slot(pending[0], (s.get(pending[0]) or {}).get("maxParallel", 3)).__enter__())
        provider, slot = free
        pending.remove(provider)
        try:
            res = _try(provider, spec, s, job, errors)
        finally:
            slot.__exit__(None, None, None)
        if res is not None:
            return res
    return {"ok": False, "errors": errors}


def _try(provider: str, spec: dict, s: dict, job: Path, errors: list[str]) -> dict | None:
    """One provider attempt; None (with a reason in errors) when it did not produce an answer."""
    if True:
        ps = s.get(provider) or {}
        exe = binary(provider, ps)
        if not exe:
            errors.append(f"{provider}: CLI not installed")
            _record(provider=provider, model=str(ps.get("model") or ""), ok=False, why="CLI not found", secs=0, usd=0,
                    nonce=spec["nonce"])
            return None
        cap = ps.get("dailyUsdCap")
        if cap is not None and spent_today(provider) >= float(cap):
            errors.append(f"{provider}: daily cost cap ${cap} reached")
            return None
        model = str(ps.get("model") or DEFAULTS.get(provider, {}).get("model") or "")
        cmd = command(provider, model, spec["prompt"], Path(spec["cwd"]), job, spec.get("schema"), exe)
        t0 = time.time()
        try:
            p = subprocess.run(cmd, cwd=spec["cwd"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               timeout=float(ps.get("timeoutMin", 90)) * 60, env=provider_env(provider, ps))
            out, err, rc = p.stdout, p.stderr, p.returncode
        except subprocess.TimeoutExpired as e:
            out, err, rc = (e.stdout or b"").decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or ""), "timed out", -1
        (job / f"{provider}.log").write_text((out or "")[-200000:] + "\n--- stderr ---\n" + (err or "")[-50000:])
        text, usd = answer(provider, job, out or "")
        if not billed(provider, ps):
            usd = 0.0  # subscription: the CLI's figure is an estimate, nothing is charged per job
        secs = round(time.time() - t0)
        if rc != 0 or not text.strip():
            why = "usage limit" if LIMIT.search((err or "") + (out or "")[-4000:]) else f"exit {rc}"
            errors.append(f"{provider} ({model}): {why}")
            _record(provider=provider, model=model, ok=False, why=why, secs=secs, usd=usd, nonce=spec["nonce"])
            return None
        schema = spec.get("schema")
        if schema:
            obj = last_json(text)
            if not fits(obj, schema):
                errors.append(f"{provider} ({model}): answer did not match the schema")
                _record(provider=provider, model=model, ok=False, why="schema", secs=secs, usd=usd, nonce=spec["nonce"])
                return None
            value = obj
        else:
            value = text.strip()
        _record(provider=provider, model=model, ok=True, secs=secs, usd=usd, nonce=spec["nonce"])
        res = {"ok": True, "provider": provider, "model": model, "secs": secs, "result": value}
        if spec.get("checkpoint"):
            cp = Path(spec["checkpoint"])
            cp.parent.mkdir(parents=True, exist_ok=True)
            tmp = cp.with_suffix(cp.suffix + ".tmp")
            tmp.write_text(json.dumps({"value": value}))
            tmp.replace(cp)
        return res


# ── CLI ─────────────────────────────────────────────────────────────────────

def _job_dir(nonce: str) -> Path:
    return STATE / "jobs" / re.sub(r"[^A-Za-z0-9._-]", "-", nonce)


def _alive(job: Path) -> bool:
    try:
        pid = int((job / "pid").read_text())
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def cmd_run(ns: argparse.Namespace) -> int:
    job = _job_dir(ns.nonce)
    res = job / "result.json"
    if res.exists() and not _alive(job):
        try:
            if not json.loads(res.read_text()).get("ok"):
                res.unlink()  # an earlier attempt failed: try the providers again (limits may have reset)
        except (OSError, ValueError):
            res.unlink(missing_ok=True)
    if not res.exists() and not _alive(job):
        task, schema = find_task(ns.nonce)
        job.mkdir(parents=True, exist_ok=True)
        providers = [p for p in (ns.providers.split(",") if ns.providers else settings()["order"]) if p]
        spec = {"nonce": ns.nonce, "providers": providers, "cwd": str(Path(ns.cwd or os.getcwd()).resolve()),
                "prompt": compose(task, ns.agent_type, schema), "schema": schema, "checkpoint": ns.checkpoint}
        (job / "spec.json").write_text(json.dumps(spec))
        w = subprocess.Popen([sys.executable, "-c", "import sys; from baton.peer import _worker; _worker(sys.argv[1])",
                              str(job)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=open(job / "worker.err", "a"), start_new_session=True,
                             env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])})
        (job / "pid").write_text(str(w.pid))
    deadline = time.time() + ns.wait
    while time.time() < deadline:
        if res.exists():
            print("<<<RESULT>>>" + res.read_text().strip() + "<<<END RESULT>>>")
            return 0
        if not _alive(job):
            time.sleep(1)
            if res.exists():
                continue
            print('<<<RESULT>>>{"ok": false, "errors": ["worker died; see ' + str(job / "worker.err") + '"]}<<<END RESULT>>>')
            return 3
        time.sleep(3)
    print('{"state": "running", "note": "run the same command again to keep waiting"}')
    return 0


def _worker(job: str) -> None:
    j = Path(job)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        r = run_job(j)
    except Exception as e:  # noqa: BLE001 - the dispatcher must always get an answer
        r = {"ok": False, "errors": [f"worker error: {e}"]}
    tmp = j / "result.json.tmp"
    tmp.write_text(json.dumps(r))
    tmp.replace(j / "result.json")


def cmd_check(ns: argparse.Namespace) -> int:
    s = settings()
    bad = 0
    for provider in s["order"]:
        ps = s.get(provider) or {}
        model = str(ps.get("model") or DEFAULTS.get(provider, {}).get("model") or "")
        exe = binary(provider, ps)
        if not exe:
            print(f"{provider}: CLI not installed")
            bad += 1
            continue
        d = STATE / "check" / provider
        d.mkdir(parents=True, exist_ok=True)
        cmd = command(provider, model, 'Reply with ONLY this JSON: {"ok": true}', d, d, None, exe)
        try:
            p = subprocess.run(cmd, cwd=d, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL,
                               env=provider_env(provider, ps))
            text, usd = answer(provider, d, p.stdout)
            usd = usd if billed(provider, ps) else 0
            ok = p.returncode == 0 and isinstance(last_json(text), dict)
        except subprocess.TimeoutExpired:
            ok, usd = False, 0
        print(f"{provider} ({model}) [{exe}]: {'ok' if ok else 'FAILED'}" + (f", ${usd:.4f}" if usd else "")
              + (", billed per use (API key)" if billed(provider, ps) else (", subscription" if provider == "grok" else "")))
        bad += not ok
    return 1 if bad else 0


def cmd_log(ns: argparse.Namespace) -> int:
    try:
        lines = LEDGER.read_text().splitlines()[-ns.n:]
    except OSError:
        lines = []
    for line in lines:
        r = json.loads(line)
        print(f"{r['at']}  {r['provider']:<5} {r.get('model', ''):<20} {'ok ' if r['ok'] else 'NO '} "
              f"{r.get('secs', 0):>5}s  ${float(r.get('usd') or 0):.3f}  {r.get('why', '')}")
    return 0


def add_parser(sub) -> None:
    p = sub.add_parser("peer", help="run workflow steps on Codex or Grok (see `baton peer -h`)")
    ps = p.add_subparsers(dest="peer_cmd", required=True)
    r = ps.add_parser("run", help="run (or re-attach to) one step's job; prints the result or {\"state\": \"running\"}")
    r.add_argument("--nonce", required=True)
    r.add_argument("--providers", help="comma-separated, in order (default: peers.order in relay.json)")
    r.add_argument("--agent-type", help="persona profile from ~/.claude/agents to put in front of the task")
    r.add_argument("--checkpoint", help="baton checkpoint file to write when the step succeeds")
    r.add_argument("--cwd", help="working directory (default: the current one)")
    r.add_argument("--wait", type=float, default=540, help="seconds to wait before returning 'running' (default 540)")
    r.set_defaults(fn=cmd_run)
    c = ps.add_parser("check", help="smoke-test every provider in peers.order")
    c.set_defaults(fn=cmd_check)
    lg = ps.add_parser("log", help="recent peer jobs: provider, model, time, cost")
    lg.add_argument("-n", type=int, default=20)
    lg.set_defaults(fn=cmd_log)
