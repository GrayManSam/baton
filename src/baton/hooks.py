"""`baton hooks [--assistant claude|agy|codex|all] [--write]`: hook settings for Claude Code, Codex or Antigravity."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from . import agy, codex_host, gemini
from .brief import atomic_write, claude_dir

TIMEOUT = 10  # seconds; the hooks normally finish in well under one


def _entry(command: str, matcher: str | None = None) -> dict:
    e: dict = {}
    if matcher is not None:
        e["matcher"] = matcher
    e["hooks"] = [{"type": "command", "command": command, "timeout": TIMEOUT}]
    return e


def snippet() -> dict:
    """Hook settings. UserPromptSubmit tells a session when its account moved to another organization."""
    return {
        "hooks": {
            "SessionStart": [_entry("baton brief hook session-start", "startup|clear")],
            "UserPromptSubmit": [_entry("baton brief hook prompt")],
            "Stop": [_entry("baton brief hook stop")],
            "PreCompact": [_entry("baton brief hook pre-compact")],
            "PostCompact": [_entry("baton brief hook post-compact")],
        }
    }


def codex_snippet() -> dict:
    return {"hooks": {
        "SessionStart": [_entry("baton brief hook session-start --assistant codex", "startup|clear")],
        "Stop": [_entry("baton brief hook stop --assistant codex")],
        "PreCompact": [_entry("baton brief hook pre-compact --assistant codex")],
        "PostCompact": [_entry("baton brief hook post-compact --assistant codex")],
    }}


def _commands(groups) -> set[str]:
    out = set()
    for g in groups if isinstance(groups, list) else []:
        if not isinstance(g, dict) or not isinstance(g.get("hooks"), list):
            continue
        for h in g["hooks"]:
            if isinstance(h, dict) and isinstance(h.get("command"), str):
                out.add(h["command"].strip())
    return out


def merge(settings: dict, add: dict) -> tuple[dict, int]:
    """Add each baton hook group unless a hook with the same command is already there.

    Keeps every other key and hook, and their order. Returns (settings, groups added)."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        if hooks is not None:
            raise ValueError("hook configuration has a `hooks` value that is not an object")
        hooks = settings["hooks"] = {}
    added = 0
    for event, groups in add["hooks"].items():
        have = hooks.get(event)
        if have is not None and not isinstance(have, list):
            raise ValueError(f"hooks.{event} is not a list")
        present = _commands(have)
        for g in groups:
            if g["hooks"][0]["command"] in present:
                continue
            hooks.setdefault(event, []).append(g)
            added += 1
    return settings, added


def offload_snippet() -> dict:
    """PreToolUse hook for `baton offload` (installed on its own with `baton offload install`)."""
    return {"hooks": {"PreToolUse": [_entry("baton offload hook 2>/dev/null || true", "Bash")]}}  # fail open: a broken baton must never block every command


def write_offload_hook() -> int:
    return _write_grouped_hooks(claude_dir() / "settings.json", offload_snippet())


def _write_grouped_hooks(target: Path, add: dict) -> int:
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
        backup = target.with_name(target.name + ".baton-backup")
        if not backup.exists():  # keep the first original we saw, never overwrite it
            shutil.copy2(target, backup)
            print(f"backup: {backup}")
    atomic_write(target, json.dumps(settings, indent=2) + "\n")
    print(f"added {added} hook(s) to {target}")
    return 0


def _write_agy_hooks(target_override: str | None = None) -> int:
    add = agy.agy_hooks_snippet()
    target = Path(target_override) if target_override else (agy.agy_config_dir() / "hooks.json")
    existing: dict = {}
    if target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8") or "{}")
        except ValueError as e:
            print(f"baton: {target} is not valid JSON ({e}); nothing changed", file=sys.stderr)
            return 1
        if not isinstance(existing, dict):
            print(f"baton: {target} is not a JSON object; nothing changed", file=sys.stderr)
            return 1
    try:
        merged, added = agy.merge_agy_hooks(existing, add)
    except ValueError as e:
        print(f"baton: {e}; nothing changed", file=sys.stderr)
        return 1
    if not added:
        print(f"baton hooks already in {target}")
        return 0
    if target.exists():
        backup = target.with_name("hooks.json.baton-backup")
        if not backup.exists():
            shutil.copy2(target, backup)
            print(f"backup: {backup}")
    atomic_write(target, json.dumps(merged, indent=2) + "\n")
    print(f"added {added} hook(s) to {target}")
    return 0


def cmd_hooks(ns) -> int:
    assistant = getattr(ns, "assistant", "claude") or "claude"
    if not ns.write:
        if assistant == "agy":
            print(json.dumps(agy.agy_hooks_snippet(), indent=2))
        elif assistant == "gemini":
            print(json.dumps(gemini.snippet(), indent=2))
        elif assistant == "codex":
            print(json.dumps(codex_snippet(), indent=2))
        elif assistant == "all":
            print(json.dumps({"claude": snippet(), "agy": agy.agy_hooks_snippet(), "codex": codex_snippet(), "gemini": gemini.snippet()}, indent=2))
        else:
            print(json.dumps(snippet(), indent=2))
        return 0
    rc = 0
    if assistant in ("claude", "all"):
        rc |= _write_grouped_hooks(claude_dir() / "settings.json", snippet())
    if assistant in ("agy", "all"):
        rc |= _write_agy_hooks(getattr(ns, "target", None))
    if assistant in ("gemini", "all"):
        path = Path(ns.target) if assistant == "gemini" and ns.target else agy.gemini_dir() / "settings.json"
        rc |= _write_grouped_hooks(path, gemini.snippet())
    if assistant in ("codex", "all"):
        target = codex_host.codex_dir(ns.project) / "hooks.json"
        if assistant == "codex" and ns.target:
            target = Path(ns.target)
        result = _write_grouped_hooks(target, codex_snippet())
        if not result:
            print("Review and trust Baton hooks in Codex with /hooks.")
        rc |= result
    return rc


def add_parser(sub) -> None:
    h = sub.add_parser("hooks", help="print hook settings, or merge them into Claude settings.json / AGY or Codex hooks.json with --write")
    h.add_argument("--assistant", choices=["claude", "agy", "gemini", "codex", "all"], default="claude", help="target assistant (default: claude)")
    h.add_argument("--target", help="optional custom hooks.json path when --assistant agy or codex")
    h.add_argument("--project", type=Path, help="install Codex hooks under DIR/.codex")
    h.add_argument("--write", action="store_true")
    h.set_defaults(fn=cmd_hooks)
