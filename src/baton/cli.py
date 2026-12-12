"""baton: keep Claude Code workflows running across account switches.

Commands:
  baton apply FILE.js...   inject or refresh the kit in workflow scripts
  baton runs [NAME [ID]]   list runs, one workflow's runs, or one run's checkpoints
  baton rules [--write]    print (or add to ~/.claude/CLAUDE.md) the resume rules
  baton kit                print the kit to stdout
"""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import re
import shutil
import sys
from importlib import resources
from pathlib import Path

from . import __version__

START = "// ── baton kit v"
END = "// ── end baton kit"
RULES_START = "<!-- baton:rules start -->"
RULES_END = "<!-- baton:rules end -->"
META_RE = re.compile(r"^export const meta = \{.*?^\}[ \t]*\n", re.S | re.M)
CALL_RE = re.compile(r"(?<![\w.$])agent\(")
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
    """Return src with the kit block (re)inserted after `meta` and agent( calls routed to step(."""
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
    return src[: m.end()] + "\n" + kit.rstrip() + "\n\n" + body.lstrip("\n"), len(STEP_RE.findall(body))


def cmd_apply(ns: argparse.Namespace) -> int:
    kit = kit_text().replace("__BATON_RUN_ROOT__", str(run_root()))
    backups = claude_dir() / "baton" / "backups"
    status = 0
    for name in ns.files:
        p = Path(name)
        try:
            out, n = inject(p.read_text(encoding="utf-8"), kit)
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


def cmd_runs(ns: argparse.Namespace) -> int:
    root = run_root()
    if ns.id:
        d = root / ns.name / ns.id
        if not d.is_dir():
            print(f"no run at {d}", file=sys.stderr)
            return 1
        for f in sorted(d.glob("*.json"), key=lambda f: f.stat().st_mtime):
            print(f"{_stamp(f)}  {f.stem}")
        return 0
    runs = [r for w in sorted(root.glob(ns.name or "*")) if w.is_dir() for r in w.iterdir() if r.is_dir()]
    if not runs:
        print(f"no runs yet ({root})")
        return 0
    for r in sorted(runs, key=lambda r: r.stat().st_mtime, reverse=True):
        print(f"{r.parent.name:<28} {r.name:<32} {len(list(r.glob('*.json'))):>3} checkpoint(s)  last {_stamp(r)}")
    return 0


def _stamp(p: Path) -> str:
    return _dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")


def cmd_rules(ns: argparse.Namespace) -> int:
    block = f"{RULES_START}\n{rules_text().strip()}\n{RULES_END}\n"
    if not ns.write:
        print(block, end="")
        return 0
    target = claude_dir() / "CLAUDE.md"
    old = target.read_text(encoding="utf-8") if target.exists() else ""
    if RULES_START in old:
        i, j = old.index(RULES_START), old.index(RULES_END) + len(RULES_END)
        new = old[:i] + block.rstrip("\n") + old[j:]
    else:
        new = (old.rstrip("\n") + "\n\n" if old else "") + block
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(new, encoding="utf-8")
    print(f"resume rules written to {target}")
    return 0


def cmd_kit(_: argparse.Namespace) -> int:
    print(kit_text().replace("__BATON_RUN_ROOT__", str(run_root())), end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="baton", description="Keep Claude Code workflows running across account switches.")
    ap.add_argument("--version", action="version", version=f"baton {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply", help="inject or refresh the kit in workflow scripts")
    a.add_argument("files", nargs="+")
    a.add_argument("--no-backup", action="store_true", help="do not keep a copy of the original")
    a.set_defaults(fn=cmd_apply)
    r = sub.add_parser("runs", help="list runs and checkpoints")
    r.add_argument("name", nargs="?")
    r.add_argument("id", nargs="?")
    r.set_defaults(fn=cmd_runs)
    u = sub.add_parser("rules", help="print the resume rules, or add them to CLAUDE.md with --write")
    u.add_argument("--write", action="store_true")
    u.set_defaults(fn=cmd_rules)
    k = sub.add_parser("kit", help="print the kit")
    k.set_defaults(fn=cmd_kit)
    ns = ap.parse_args(argv)
    return ns.fn(ns)


if __name__ == "__main__":
    raise SystemExit(main())
