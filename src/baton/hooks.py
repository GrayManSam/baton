"""`baton hooks [--write]`: the Claude Code hook settings baton needs, printed or merged into settings.json."""
from __future__ import annotations

import json
import shutil
import sys

from .brief import atomic_write, claude_dir

TIMEOUT = 10  # seconds; the hooks normally finish in well under one


def _entry(command: str, matcher: str | None = None) -> dict:
    e: dict = {}
    if matcher is not None:
        e["matcher"] = matcher
    e["hooks"] = [{"type": "command", "command": command, "timeout": TIMEOUT}]
    return e


def snippet() -> dict:
    """Hook settings. UserPromptSubmit joins when `baton advise` exists (roadmap)."""
    return {
        "hooks": {
            "SessionStart": [_entry("baton brief hook session-start", "startup|clear")],
            "Stop": [_entry("baton brief hook stop")],
            "PreCompact": [_entry("baton brief hook pre-compact")],
            "PostCompact": [_entry("baton brief hook post-compact")],
        }
    }


def _commands(groups) -> set[str]:
    out = set()
    for g in groups if isinstance(groups, list) else []:
        for h in (g.get("hooks") if isinstance(g, dict) else None) or []:
            if isinstance(h, dict) and isinstance(h.get("command"), str):
                out.add(h["command"].strip())
    return out


def merge(settings: dict, add: dict) -> tuple[dict, int]:
    """Add each baton hook group unless a hook with the same command is already there.

    Keeps every other key and hook, and their order. Returns (settings, groups added)."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        if hooks is not None:
            raise ValueError("settings.json has a `hooks` value that is not an object")
        hooks = settings["hooks"] = {}
    added = 0
    for event, groups in add["hooks"].items():
        have = hooks.get(event)
        if have is not None and not isinstance(have, list):
            raise ValueError(f"settings.json hooks.{event} is not a list")
        present = _commands(have)
        for g in groups:
            if g["hooks"][0]["command"] in present:
                continue
            hooks.setdefault(event, []).append(g)
            added += 1
    return settings, added


def cmd_hooks(ns) -> int:
    add = snippet()
    if not ns.write:
        print(json.dumps(add, indent=2))
        return 0
    target = claude_dir() / "settings.json"
    settings: dict = {}
    if target.exists():
        try:
            settings = json.loads(target.read_text(encoding="utf-8") or "{}")
        except ValueError as e:
            print(f"baton: {target} is not valid JSON ({e}); nothing changed", file=sys.stderr)
            return 1
        if not isinstance(settings, dict):
            print(f"baton: {target} is not a JSON object; nothing changed", file=sys.stderr)
            return 1
    try:
        settings, added = merge(settings, add)
    except ValueError as e:
        print(f"baton: {e}; nothing changed", file=sys.stderr)
        return 1
    if not added:
        print(f"baton hooks already in {target}")
        return 0
    if target.exists():
        backup = target.with_name("settings.json.baton-backup")
        if not backup.exists():  # keep the first original we saw, never overwrite it
            shutil.copy2(target, backup)
            print(f"backup: {backup}")
    atomic_write(target, json.dumps(settings, indent=2) + "\n")
    print(f"added {added} hook(s) to {target}")
    return 0


def add_parser(sub) -> None:
    h = sub.add_parser("hooks", help="print the Claude Code hook settings, or merge them into settings.json with --write")
    h.add_argument("--write", action="store_true")
    h.set_defaults(fn=cmd_hooks)
