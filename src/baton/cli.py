"""baton: keep Claude Code, Codex and Antigravity (`agy`) workflows running across account switches.

Commands:
  baton apply FILE.js|FILE.py...   inject or refresh the kit in Claude (.js) or Antigravity (.py) workflows
  baton lint FILE.js|FILE.py...    check workflow scripts for durable-execution anti-patterns
  baton doctor [--assistant ...]   diagnose setup, worktree collisions, and failed workflow runs
  baton resume [--assistant ...]   list interrupted runs and print exact calls to resume them
  baton ready [--assistant ...]    exit 0 when now is a cheap moment to switch accounts, 2 when not
  baton workbooks [NAME]                list or inspect bundled Codex workbooks
  baton swarm FILE.json|@NAME --run-id ID    run a Codex workbook
  baton runs [NAME [ID]]           list runs, one workflow's runs, or one run's checkpoints
  baton runs NAME ID --resume-hint print the exact call that resumes a run
  baton brief snap|write|show|hook handoff briefs for a fresh session (Claude Code, Codex & Antigravity)
  baton skill [--assistant ...] [--write]   print (or install) the /baton-handoff skill
  baton hooks [--assistant ...] [--write]   print (or merge into settings.json / hooks.json) hook settings
  baton rules [--assistant ...] [--write]   print (or add to CLAUDE.md / GEMINI.md / AGENTS.md) resume rules
  baton kit [--assistant claude|agy]        print the workflow kit to stdout
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import shlex
import sys
from importlib import resources
from pathlib import Path

from . import __version__, agy, agy_books, brief, codex_host, doctor, gemini, hooks, lint, offload, peer, ready, relay, report, swarm, watch

START = "// ── baton kit v"
END = "// ── end baton kit"
RULES_START = "<!-- baton:rules start -->"
RULES_END = "<!-- baton:rules end -->"
META_RE = re.compile(r"^export const meta = \{.*?^\}[ \t]*\n", re.S | re.M)
CALL_RE = re.compile(r"(?<![\w.$])agent\(")
PARALLEL_RE = re.compile(r"(?<![\w.$])parallel\(")
PIPELINE_RE = re.compile(r"(?<![\w.$])pipeline\(")
NAME_RE = re.compile(r"^\s*name:\s*(['\"`])(.+?)\1", re.M)
STEP_RE = re.compile(r"(?<![\w.$])step\(")


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def run_root() -> Path:
    env = os.environ.get("BATON_RUN_ROOT")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "baton" / "runs"


def kit_text() -> str:
    return resources.files("baton").joinpath("data/kit.js").read_text(encoding="utf-8")


def rules_text() -> str:
    return resources.files("baton").joinpath("data/rules.md").read_text(encoding="utf-8")


def inject(src: str, kit: str) -> tuple[str, int]:
    """Return src with the kit block (re)inserted after `meta` and agent/parallel/pipeline calls routed."""
    if START in src:
        i = src.index(START)
        j = src.index("\n", src.index(END)) + 1
        src = src[:i].rstrip("\n") + "\n" + src[j:].lstrip("\n")
    m = META_RE.search(src)
    if not m:
        raise ValueError("no `export const meta = {...}` block at the start of a line")
    name = NAME_RE.search(m.group(0))
    if not name:
        raise ValueError("meta has no name field")
    kit = kit.replace("__BATON_NAME__", re.sub(r"[^A-Za-z0-9._-]", "-", name.group(2)))
    body = CALL_RE.sub("step(", src[m.end():])
    body = PARALLEL_RE.sub("stepParallel(", body)
    body = PIPELINE_RE.sub("stepPipeline(", body)
    return src[: m.end()] + "\n" + kit.rstrip() + "\n\n" + body.lstrip("\n"), len(STEP_RE.findall(body))


def cmd_apply(ns: argparse.Namespace) -> int:
    js_kit = kit_text().replace("__BATON_RUN_ROOT__", str(run_root()))
    py_kit = agy.kit_for_root(run_root())
    assistant = getattr(ns, "assistant", "auto") or "auto"
    status = 0
    for name in ns.files:
        p = Path(name)
        is_py = assistant == "agy" or (assistant == "auto" and p.suffix == ".py")
        try:
            src = p.read_text(encoding="utf-8")
            if is_py:
                out, n = agy.inject_py(src, py_kit, p)
                backups = agy.gemini_dir() / "baton" / "backups"
            else:
                out, n = inject(src, js_kit)
                backups = claude_dir() / "baton" / "backups"
        except (OSError, ValueError) as e:
            print(f"{name}: {e}", file=sys.stderr)
            status = 1
            continue
        if not ns.no_backup:
            backups.mkdir(parents=True, exist_ok=True)
            bk = backups / (p.name + ".orig")
            if not bk.exists():  # keep the first original we saw, never overwrite it
                shutil.copy2(p, bk)
        p.write_text(out, encoding="utf-8")
        print(f"{name}: kit applied, {n} step() call(s)")
    return status


def _checkpoints(d: Path) -> list[Path]:
    """Checkpoint files in a run folder; `_run.json` and other `_` files are run metadata."""
    return [f for f in d.glob("*.json") if not f.name.startswith("_")]


def cmd_runs(ns: argparse.Namespace) -> int:
    root = run_root()
    if ns.resume_hint and not ns.id:
        print("--resume-hint needs NAME and ID", file=sys.stderr)
        return 2
    if ns.id:
        d = root / ns.name / ns.id
        if ns.resume_hint:
            print(resume_hint(ns.name, ns.id, d, assistant=getattr(ns, "assistant", "auto") or "auto"), end="")
            return 0
        if not d.is_dir():
            print(f"no run at {d}", file=sys.stderr)
            return 1
        for f in sorted(_checkpoints(d), key=lambda f: f.stat().st_mtime):
            print(f"{_stamp(f)}  {f.stem}")
        return 0
    runs = [r for w in sorted(root.glob(ns.name or "*")) if w.is_dir() for r in w.iterdir() if r.is_dir()]
    if not runs:
        print(f"no runs yet ({root})")
        return 0
    for r in sorted(runs, key=lambda r: r.stat().st_mtime, reverse=True):
        print(f"{r.parent.name:<28} {r.name:<32} {len(_checkpoints(r)):>3} checkpoint(s)  last {_stamp(r)}")
    return 0


def _find_script(name: str, run_id: str) -> tuple[str | None, str | None, Path | None, str | None]:
    """(scriptPath, workflow runtime runId, brief path, assistant) for a run, from snapshots, _run.json, or workflows."""
    snaps = sorted(brief.briefs_dir().glob("*/*.snap.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in snaps:
        try:
            snap = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for r in reversed(snap.get("runs") or []):
            if r.get("workflow") == name and r.get("runId") == run_id:
                latest = p.parent / "latest.md"
                asst = r.get("assistant") or ("agy" if str(r.get("scriptPath") or "").endswith(".py") else "claude")
                return r.get("scriptPath"), r.get("wfRunId"), (latest if latest.is_file() else None), asst

    run_meta_file = run_root() / name / run_id / "_run.json"
    meta_asst: str | None = None
    if run_meta_file.is_file():
        try:
            meta_asst = json.loads(run_meta_file.read_text(encoding="utf-8")).get("assistant")
        except (OSError, ValueError):
            meta_asst = None

    marker = f"const BATON_NAME = '{name}'"
    for js in sorted((claude_dir() / "workflows").glob("*.js")):
        try:
            if marker in js.read_text(encoding="utf-8"):
                return str(js), None, None, "claude"
        except OSError:
            continue

    py_marker = f'BATON_NAME = "{name}"'
    wf_py_dir = agy.agy_config_dir() / "workflows"
    if wf_py_dir.is_dir():
        for py in sorted(list(wf_py_dir.glob("*.py")) + list(wf_py_dir.glob("*/*.py"))):
            try:
                if py_marker in py.read_text(encoding="utf-8"):
                    return str(py), None, None, "agy"
            except OSError:
                continue

    return None, None, None, meta_asst


def resume_hint(name: str, run_id: str, run_dir: Path, assistant: str = "auto") -> str:
    try:
        meta = json.loads((run_dir / "_run.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    if isinstance(meta, dict) and (assistant in ("gemini", "codex") or (assistant == "auto" and meta.get("assistant") in ("gemini", "codex"))):
        cd = "cd -- " + shlex.quote(str(meta["cwd"])) + "\n" if meta.get("cwd") else ""
        return cd + swarm.resume_command(meta, run_id) + "\n"
    script, wf_run, brief_path, detected_asst = _find_script(name, run_id)
    brief_path = brief_path or brief.find_brief(os.getcwd())
    n = len(_checkpoints(run_dir)) if run_dir.is_dir() else 0
    eff_asst = detected_asst if assistant == "auto" else assistant
    if eff_asst == "agy" or (script and script.endswith(".py")):
        sp = json.dumps(script or "<path to the workflow .py script>")
        out = [
            f"# {name} {run_id}: {n} checkpoint(s) in {run_dir}",
            "# New session or another account in Antigravity (finished steps are reused):",
            f'run_workflow(ScriptPath={sp}, Description={json.dumps("Resume " + name)}, Args={{"runId": {json.dumps(run_id)}}})',
        ]
        if wf_run and "/" in wf_run:
            conv_id = wf_run.split("/")[0]
            out += [
                "# Resume previous Antigravity CLI conversation:",
                f"agy --conversation={conv_id}",
            ]
        out.append(f"# Brief: {brief_path}  (baton brief show)" if brief_path else "# Brief: none yet (write one with /baton-handoff)")
        return "\n".join(out) + "\n"

    sp = json.dumps(script or "<path to the workflow script>")
    out = [f"# {name} {run_id}: {n} checkpoint(s) in {run_dir}",
           "# New session or another account (finished steps are reused):",
           f"Workflow({{scriptPath: {sp}, args: {{runId: {json.dumps(run_id)}}}}})"]
    if wf_run:
        out += ["# Same session, if Claude Code still has the run:",
                f"Workflow({{scriptPath: {sp}, resumeFromRunId: {json.dumps(wf_run)}}})"]
    out.append(f"# Brief: {brief_path}  (baton brief show)" if brief_path else "# Brief: none yet (write one with /baton-handoff)")
    return "\n".join(out) + "\n"


def _stamp(p: Path) -> str:
    return _dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")


def _write_rules_file(target: Path, block: str, check_24kb: bool = False) -> int:
    old = target.read_text(encoding="utf-8") if target.exists() else ""
    if RULES_START in old and RULES_END in old:
        i, j = old.index(RULES_START), old.index(RULES_END) + len(RULES_END)
        new = old[:i] + block.rstrip("\n") + old[j:]
    else:
        new = (old.rstrip("\n") + "\n\n" if old else "") + block
    if check_24kb and len(new.encode("utf-8")) >= agy.MAX_RULE_BYTES:
        print(
            f"baton: writing rules to {target} would reach {len(new.encode('utf-8'))} bytes "
            f"(Antigravity truncates rule files at {agy.MAX_RULE_BYTES} bytes); nothing changed",
            file=sys.stderr,
        )
        return 1
    brief.atomic_write(target, new)
    print(f"resume rules written to {target}")
    return 0


def cmd_rules(ns: argparse.Namespace) -> int:
    assistant = getattr(ns, "assistant", "claude") or "claude"
    claude_block = f"{RULES_START}\n{rules_text().strip()}\n{RULES_END}\n"
    agy_block = f"{RULES_START}\n{agy.rules_agy_text().strip()}\n{RULES_END}\n"
    codex_text = resources.files("baton").joinpath("data/rules-codex.md").read_text(encoding="utf-8")
    codex_block = f"{RULES_START}\n{codex_text.strip()}\n{RULES_END}\n"
    gemini_rules = resources.files("baton").joinpath("data/rules-gemini.md").read_text(encoding="utf-8")
    gemini_block = f"{RULES_START}\n{gemini_rules.strip()}\n{RULES_END}\n"
    if not ns.write:
        if assistant == "gemini":
            print(gemini_block, end="")
        elif assistant == "codex":
            print(codex_block, end="")
        elif assistant == "agy":
            print(agy_block, end="")
        elif assistant == "all":
            print(claude_block + "\n" + agy_block + "\n" + gemini_block + "\n" + codex_block, end="")
        else:
            print(claude_block, end="")
        return 0
    rc = 0
    if assistant in ("claude", "all"):
        rc = rc or _write_rules_file(claude_dir() / "CLAUDE.md", claude_block)
    if assistant in ("agy", "all"):
        target = Path(ns.target) if getattr(ns, "target", None) else (agy.agy_config_dir() / "GEMINI.md")
        rc = rc or _write_rules_file(target, agy_block, check_24kb=True)
    if assistant in ("gemini", "all"):
        target = Path(ns.target) if assistant == "gemini" and ns.target else agy.gemini_dir() / "GEMINI.md"
        rc |= _write_rules_file(target, gemini_block)
    if assistant in ("codex", "all"):
        target = Path(ns.target) if assistant == "codex" and ns.target else codex_host.rules_path(ns.project)
        rc |= _write_rules_file(target, codex_block)
    return rc


def skill_text() -> str:
    return resources.files("baton").joinpath("data/skill.md").read_text(encoding="utf-8")


def cmd_skill(ns: argparse.Namespace) -> int:
    text = skill_text()
    agy_text = text.replace("description: Write", "description: In Antigravity, write").replace("brief snap --json", "brief snap --assistant agy --json")
    gemini_text = text.replace("description: Write", "description: In Gemini CLI, write").replace("name: baton-handoff", "name: baton-gemini-handoff").replace(
        "brief snap --json", "brief snap --assistant gemini --json")
    codex_text = resources.files("baton").joinpath("data/skill-codex.md").read_text(encoding="utf-8")
    assistant = getattr(ns, "assistant", "claude") or "claude"
    if not ns.write:
        if assistant in ("claude", "all"):
            print(text, end="")
        if assistant in ("agy", "all"):
            print(agy_text, end="")
        if assistant in ("gemini", "all"):
            print(gemini_text, end="")
        if assistant in ("codex", "all"):
            print(codex_text, end="")
        return 0
    if assistant in ("claude", "all"):
        target = claude_dir() / "skills" / "baton-handoff" / "SKILL.md"
        brief.atomic_write(target, text)
        print(f"skill written to {target} (use it as /baton-handoff)")
    if assistant in ("agy", "all"):
        target_agy = agy.agy_config_dir() / "skills" / "baton-handoff" / "SKILL.md"
        brief.atomic_write(target_agy, agy_text)
        print(f"skill written to {target_agy} (use it as /baton-handoff)")
    if assistant in ("gemini", "all"):
        brief.atomic_write(gemini.skill_path(), gemini_text)
        print(f"skill written to {gemini.skill_path()}")
    if assistant in ("codex", "all"):
        target = codex_host.skill_path(ns.project)
        brief.atomic_write(target, codex_text)
        print(f"skill written to {target} (invoke with $baton-handoff)")
    return 0


def cmd_kit(ns: argparse.Namespace) -> int:
    assistant = getattr(ns, "assistant", "claude") or "claude"
    if assistant == "agy":
        print(agy.kit_for_root(run_root()), end="")
    else:
        print(kit_text().replace("__BATON_RUN_ROOT__", str(run_root())), end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="baton", description="Keep Claude Code, Codex and Antigravity (agy) workflows running across account switches.")
    ap.add_argument("--version", action="version", version=f"baton {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply", help="inject or refresh the kit in Claude (.js) or Antigravity (.py) workflow scripts")
    a.add_argument("files", nargs="+")
    a.add_argument("--assistant", choices=["auto", "claude", "agy"], default="auto", help="kit language (default: auto by .js/.py suffix)")
    a.add_argument("--no-backup", action="store_true", help="do not keep a copy of the original")
    a.set_defaults(fn=cmd_apply)
    lint.add_parser(sub)
    doctor.add_parsers(sub)
    ready.add_parser(sub)
    relay.add_parser(sub)
    peer.add_parser(sub)
    report.add_parser(sub)
    watch.add_parser(sub)
    swarm.add_parser(sub)
    agy_books.add_parser(sub)
    setup = sub.add_parser("codex-setup", help="preview or install the Codex rules, skill and hooks")
    setup.add_argument("--project", type=Path, help="target one project instead of the user profile")
    setup.add_argument("--write", action="store_true", help="apply the configuration")
    setup.set_defaults(fn=codex_host.setup)
    offload.add_parser(sub)
    r = sub.add_parser("runs", help="list runs and checkpoints")
    r.add_argument("name", nargs="?")
    r.add_argument("id", nargs="?")
    r.add_argument("--assistant", choices=["auto", "claude", "agy", "gemini", "codex"], default="auto", help="format for --resume-hint")
    r.add_argument("--resume-hint", action="store_true", help="print the exact workflow call that resumes NAME ID")
    r.set_defaults(fn=cmd_runs)
    brief.add_parser(sub)
    s = sub.add_parser("skill", help="print the /baton-handoff skill, or install it with --write")
    s.add_argument("--assistant", choices=["claude", "agy", "gemini", "codex", "all"], default="claude", help="target assistant (default: claude)")
    s.add_argument("--write", action="store_true")
    s.add_argument("--project", type=Path, help="install Codex skill under DIR/.agents/skills")
    s.set_defaults(fn=cmd_skill)
    hooks.add_parser(sub)
    u = sub.add_parser("rules", help="print the resume rules, or add them to CLAUDE.md / GEMINI.md / AGENTS.md with --write")
    u.add_argument("--assistant", choices=["claude", "agy", "gemini", "codex", "all"], default="claude", help="target assistant (default: claude)")
    u.add_argument("--target", help="optional custom rules file path (e.g. ./AGENTS.md or ./GEMINI.md) when --assistant agy or codex")
    u.add_argument("--write", action="store_true")
    u.add_argument("--project", type=Path, help="install Codex instructions in DIR")
    u.set_defaults(fn=cmd_rules)
    k = sub.add_parser("kit", help="print the workflow kit (JavaScript for claude, Python for agy)")
    k.add_argument("--assistant", choices=["claude", "agy"], default="claude")
    k.set_defaults(fn=cmd_kit)
    ns = ap.parse_args(argv)
    if getattr(ns, "project", None) is not None and ns.cmd in ("skill", "rules", "hooks"):
        if ns.assistant != "codex" or getattr(ns, "target", None):
            ap.error("--project requires --assistant codex and cannot be combined with --target")
    try:
        return ns.fn(ns)
    except OSError as exc:
        if ns.cmd not in ("skill", "rules", "hooks", "codex-setup"):
            raise
        print(f"baton: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
