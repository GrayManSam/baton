"""`baton offload`: run heavy agent commands on a bigger machine instead of the laptop.

    baton offload run [--host H] [--back DIR]... -- COMMAND...   sync this folder, run there, copy results back
    baton offload check COMMAND                                  say whether a command counts as heavy, and why
    baton offload hook                                           Claude Code PreToolUse hook (reads JSON on stdin)
    baton offload install                                        add the hook to Claude Code's settings.json
    baton offload log [-n N]                                     show recent offload decisions

Configuration, merged in this order (later wins for `host`/`enabled`, lists add up):
  1. built-in defaults below
  2. `$XDG_CONFIG_HOME/baton/offload.json` (default `~/.config/baton/offload.json`)
  3. `.baton-offload.json` in the repository (searched upwards from the command's folder)

    {"host": "buildbox", "remoteDir": "baton-offload", "enabled": true,
     "heavy": ["extra regex", ...], "light": ["regex that always runs here", ...],
     "excludes": ["node_modules", ".venv"]}

With no `host`, or `"enabled": false`, the hook lets every command through.

The hook never rewrites or auto-approves a command. When a heavy command is about to run
locally and the host is reachable, it declines that one call and tells the agent the exact
`baton offload run -- ...` command to use. If the host is unreachable it lets the command
run locally, so an outage never blocks work. Every decision on a heavy command is logged to
`$XDG_STATE_HOME/baton/offload.log` (default `~/.local/state/baton/offload.log`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

# Each segment of a command line (split on && || ; |) is checked on its own: light patterns
# first, then heavy ones. Matched anywhere in the segment.
HEAVY = [
    # JavaScript / TypeScript
    r"\b(npm|pnpm|yarn|bun)\s+(install|i|ci|add)\b",
    r"\b(npm|pnpm|yarn|bun)\s+(run\s+)?(build|test|e2e|check|test:\S+|build:\S+|e2e:\S+|check:\S+)\b",
    r"\b(npx|bunx|pnpm\s+(exec|dlx)|yarn\s+(exec|dlx))\s+(playwright|lighthouse|lhci|vitest|jest|astro|vite|next|nuxt|tsc|storybook)\b",
    r"\b(vite|astro|next|nuxt|storybook)\s+(build|check)\b", r"\bbuild-storybook\b",
    r"\btsc\s+(-b|--build|--noEmit|-p)\b", r"\bvitest\b", r"\bjest\b",
    r"\bplaywright\s+(test|screenshot|install)\b", r"\blighthouse\b", r"\blhci\b",
    # Python
    r"\bpytest\b", r"\buv\s+(sync|pip\s+install)\b", r"\bpip3?\s+install\s+(-r|--requirement)\b",
    r"\bjupyter\s+nbconvert\b.*--execute\b", r"\bHYPOTHESIS_PROFILE=",
    # Rust / Go / C
    r"\bcargo\s+(build|test|bench|clippy|nextest)\b", r"\bgo\s+(build|test|vet)\s+\./\.\.\.",
    r"\bcmake\s+--build\b", r"\bmake\b.*\s-j", r"\bmake\s+(all|build|test|check)\b", r"\bninja\b",
    # Firmware and electronics
    r"\bwest\s+(build|twister)\b", r"\btwister\b", r"\bidf\.py\s+build\b",
    r"\bkicad-cli\s+(sch\s+(erc|export)|pcb\s+(drc|export|render)|jobset)\b",
    r"\bngspice\s+-b\b", r"\bqucsator\b", r"\bqucs-s\b.*\s-(n|i)\b",
    # CAD and 3D
    r"\bblender\b.*\s(-b|--background)\b", r"\bopenscad\b.*\s-o\s", r"\bpython3?\s+(\S*/)?cad/\S+\.py\b",
    r"\bfreecadcmd\b", r"\bFreeCAD(Cmd)?\b.*\s(-c|--console)\b", r"\busd(record|cat)\b",
    r"\bmeshlabserver\b", r"\bffmpeg\b", r"\bmontage\b",
    # Simulation and data
    r"\b(simpleFoam|icoFoam|pimpleFoam|interFoam|foamRun|blockMesh|snappyHexMesh)\b", r"\bccx\b",
    r"\bgmsh\b.*\s-[23]\b", r"\bpython3?\s+-m\s+twin\b",
    r"\b(gdalwarp|gdal_translate|gdal2tiles\S*|gdaladdo|gdal_merge\S*|ogr2ogr)\b", r"\btippecanoe\b",
    # Containers
    r"\b(docker|podman)\s+(build|buildx\s+build)\b", r"\b(docker\s+compose|docker-compose)\s+(up|build)\b",
]
LIGHT = [
    r"^\s*(git|ls|cat|head|tail|grep|rg|fd|find|less|bat|wc|echo|cd|baton|cswap|code|vim|nvim|nano)\b",
    r"--version\b", r"--help\b",
    r"\b(localhost|127\.0\.0\.1|\[::1\])\b",               # talks to a server on this machine
    r"\bpytest\b.*::",                                     # one test
    r"\b(vitest|jest)\s+(run\s+)?\S+\.(test|spec)\.[cm]?[jt]sx?\s*$",  # one test file
]
# Already running elsewhere: never wrap twice.
REMOTE = [r"(^|[\s;&|(])ssh\s", r"\bremote-run\b", r"\bcad-remote\b", r"\bbaton\s+offload\b"]
FORCE_LOCAL = re.compile(r"\bBATON_OFFLOAD=0\b")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(?=\n|$)", re.S)


def strip_heredocs(command: str) -> str:
    """Drop heredoc bodies: they are data (scripts, files) for another program, not commands."""
    return HEREDOC.sub("<<heredoc", command)
EXCLUDES = ["node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", "target", "dist", ".astro"]
REPO_FILE = ".baton-offload.json"
REACH_TTL = 60  # seconds a reachability answer is reused by the hook
SPLIT = re.compile(r"&&|\|\||;|\||\n")


def config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "baton" / "offload.json"


def log_path() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")) / "baton" / "offload.log"


def _read(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def repo_config(cwd: Path | None) -> tuple[dict, Path | None]:
    d = Path(cwd).resolve() if cwd else None
    while d is not None:
        f = d / REPO_FILE
        if f.is_file():
            return _read(f), f
        if (d / ".git").exists() or d.parent == d:
            return {}, None
        d = d.parent
    return {}, None


def load_config(path: Path | None = None, cwd: Path | None = None) -> dict:
    user = _read(path or config_path())
    repo, repo_file = repo_config(cwd)
    cfg = {"host": "", "remoteDir": "baton-offload", "enabled": True, "excludes": EXCLUDES}
    heavy, light = list(HEAVY), list(LIGHT)
    for layer in (user, repo):
        for k in ("host", "remoteDir", "enabled", "excludes"):
            if k in layer:
                cfg[k] = layer[k]
        heavy += list(layer.get("heavy") or [])
        light += list(layer.get("light") or [])
    cfg["heavy_re"] = [re.compile(x) for x in heavy]
    cfg["light_re"] = [re.compile(x) for x in light]
    cfg["repo_file"] = str(repo_file) if repo_file else ""
    return cfg


def classify(command: str, cfg: dict) -> tuple[str, str]:
    """('remote'|'heavy'|'light', the pattern or segment that decided it)."""
    command = strip_heredocs(command)
    if FORCE_LOCAL.search(command):
        return "light", "BATON_OFFLOAD=0"
    for r in REMOTE:
        if re.search(r, command):
            return "remote", r
    for seg in (s.strip() for s in SPLIT.split(command)):
        if not seg or any(r.search(seg) for r in cfg["light_re"]):
            continue
        for r in cfg["heavy_re"]:
            if r.search(seg):
                return "heavy", r.pattern
    return "light", ""


def is_heavy(command: str, cfg: dict) -> bool:
    return classify(command, cfg)[0] == "heavy"


def log_decision(**rec) -> None:
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **rec}
    if "command" in rec:
        rec["command"] = rec["command"][:500]
    try:
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def _cache_file() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")) / "baton" / "offload-reach.json"


def reachable(host: str, *, ttl: int = REACH_TTL, now: float | None = None) -> bool:
    """ssh BatchMode probe, cached for `ttl` seconds so the hook stays fast."""
    now = time.time() if now is None else now
    cf = _cache_file()
    c = _read(cf)
    if c.get("host") == host and now - c.get("at", 0) < ttl:
        return bool(c.get("ok"))
    try:
        ok = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", host, "true"],
                            capture_output=True, timeout=8).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    try:
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_text(json.dumps({"host": host, "at": now, "ok": ok}))
    except OSError:
        pass
    return ok


def remote_name(cwd: Path) -> str:
    return f"{cwd.name}-{hashlib.sha1(str(cwd).encode()).hexdigest()[:8]}"


def plan(cwd: Path, command: list[str], cfg: dict, back: list[str]) -> list[list[str]]:
    """The commands `run` executes, in order (kept pure so tests can check them)."""
    host, rdir = cfg["host"], f"{cfg['remoteDir']}/{remote_name(cwd)}"
    excl = [a for e in cfg["excludes"] for a in ("--exclude", e)]
    warm = ("if [ -f package-lock.json ] && ! cmp -s package-lock.json node_modules/.baton-lock 2>/dev/null; then "
            "npm ci --no-audit --no-fund >/dev/null && cp package-lock.json node_modules/.baton-lock; fi; "
            "if [ -f uv.lock ] && command -v uv >/dev/null && ! cmp -s uv.lock .venv/.baton-lock 2>/dev/null; then "
            "uv sync -q && cp uv.lock .venv/.baton-lock; fi")
    remote = f"cd ~/{rdir} && {warm}; nice -n 5 bash -lc {shlex.quote(shlex.join(command))}"
    steps = [["ssh", host, f"mkdir -p ~/{rdir}"],
             ["rsync", "-a", "--delete", *excl, "./", f"{host}:{rdir}/"],
             ["ssh", host, remote]]
    steps += [["rsync", "-a", f"{host}:{rdir}/{d.rstrip('/')}/", f"{d.rstrip('/')}/"] for d in back]
    return steps


def run(command: list[str], *, host: str | None = None, back: list[str] | None = None,
        cfg: dict | None = None, cwd: Path | None = None, runner=subprocess.call) -> int:
    cwd = cwd or Path.cwd()
    cfg = dict(cfg or load_config(cwd=cwd))
    if host:
        cfg["host"] = host
    back = back or []
    text = shlex.join(command)
    if not cfg["host"] or not cfg.get("enabled", True) or not reachable(cfg["host"], ttl=0):
        why = ("no host configured" if not cfg["host"] else "offload disabled" if not cfg.get("enabled", True)
               else f"{cfg['host']} is unreachable")
        print(f"baton offload: {why}; running locally", file=sys.stderr)
        log_decision(event="run", decision="local", reason=why, host=cfg["host"], cwd=str(cwd), command=text)
        return runner(command, cwd=cwd)
    rc = 0
    for i, step in enumerate(plan(cwd, command, cfg, back)):
        r = runner(step, cwd=cwd)
        if i < 2 and r != 0:      # setup failed: nothing ran remotely
            print(f"baton offload: setup step failed ({shlex.join(step[:2])}); running locally", file=sys.stderr)
            log_decision(event="run", decision="local", reason="setup failed", host=cfg["host"], cwd=str(cwd), command=text)
            return runner(command, cwd=cwd)
        if i == 2:
            rc = r                # the command's own exit code; results are still copied back
    log_decision(event="run", decision="remote", host=cfg["host"], cwd=str(cwd), command=text, rc=rc)
    return rc


def hook_decision(event: dict, cfg: dict | None = None, reach=reachable) -> dict | None:
    """PreToolUse: decline a heavy local Bash call and name the offloaded command. None = allow as is."""
    if event.get("tool_name") != "Bash":
        return None
    cmd = ((event.get("tool_input") or {}).get("command") or "").strip()
    cwd = event.get("cwd") or os.getcwd()
    cfg = cfg or load_config(cwd=Path(cwd))
    if not cmd:
        return None
    kind, rule = classify(cmd, cfg)
    if kind == "light":
        return None
    base = dict(event="hook", host=cfg.get("host", ""), cwd=cwd, command=cmd, rule=rule)
    if kind == "remote":
        log_decision(decision="pass", reason="already remote", **base)
        return None
    if not cfg.get("host") or not cfg.get("enabled", True):
        log_decision(decision="local", reason="offload off", **base)
        return None
    if not reach(cfg["host"]):
        log_decision(decision="local", reason="host unreachable", **base)
        return None
    log_decision(decision="offload", **base)
    wrapped = f"baton offload run -- bash -c {shlex.quote(cmd)}"
    reason = (f"Heavy command: run it on {cfg['host']} instead of this machine. Use exactly:\n{wrapped}\n"
              "Add --back DIR before -- to copy an output folder back. To force a local run, prefix BATON_OFFLOAD=0.")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def split_run_args(tokens: list[str]) -> tuple[str | None, list[str], list[str]]:
    """Parse `[--host H] [--back DIR]... [--] COMMAND...` by hand (argparse REMAINDER swallows options)."""
    host, back, i = None, [], 0
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            i += 1
            break
        if t in ("--host", "--back") and i + 1 < len(tokens):
            if t == "--host":
                host = tokens[i + 1]
            else:
                back.append(tokens[i + 1])
            i += 2
            continue
        break
    return host, back, tokens[i:]


def cmd_offload(ns: argparse.Namespace) -> int:
    tokens = list(ns.command)
    if ns.action == "run":
        host, back, cmd = split_run_args(tokens)
        if not cmd:
            print("usage: baton offload run [--host H] [--back DIR]... -- COMMAND", file=sys.stderr)
            return 2
        return run(cmd, host=host, back=back)
    if ns.action == "check":
        cfg = load_config(cwd=Path.cwd())
        kind, rule = classify(" ".join(tokens), cfg)
        msg = {"heavy": "heavy: offloaded", "light": "light: runs here", "remote": "already remote: left alone"}[kind]
        print(msg + (f"  (rule {rule})" if rule else "") + (f"  [repo config {cfg['repo_file']}]" if cfg["repo_file"] else ""))
        return 0
    if ns.action == "hook":
        try:
            event = json.loads(sys.stdin.read() or "{}")
        except ValueError:
            return 0
        out = hook_decision(event)
        if out:
            print(json.dumps(out))
        return 0
    if ns.action == "install":
        from . import hooks
        return hooks.write_offload_hook()
    if ns.action == "log":
        n = int(tokens[1]) if len(tokens) > 1 and tokens[0] == "-n" else 20
        try:
            lines = log_path().read_text(encoding="utf-8").splitlines()[-n:]
        except OSError:
            lines = []
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            print(f"{r.get('ts','')}  {r.get('event',''):4}  {r.get('decision',''):7}  {r.get('reason','') or r.get('rule','')[:30]:30}  {r.get('command','')[:90]}")
        return 0
    return 2


def add_parser(sub) -> None:
    p = sub.add_parser("offload", help="run heavy commands (builds, tests, browsers, renders) on a bigger machine")
    p.add_argument("action", choices=["run", "check", "hook", "install", "log"])
    p.add_argument("command", nargs=argparse.REMAINDER,
                   help="for run: [--host H] [--back DIR]... -- COMMAND; for check: the command; for log: -n N")
    p.set_defaults(fn=cmd_offload)
