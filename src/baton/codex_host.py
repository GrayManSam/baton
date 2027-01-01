"""Local Codex configuration and installation checks."""
from __future__ import annotations

import json
import os
from pathlib import Path


def codex_dir(project: Path | None = None) -> Path:
    if project is not None:
        return project / ".codex"
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def rules_path(project: Path | None = None) -> Path:
    base = project if project is not None else codex_dir()
    override = base / "AGENTS.override.md"
    if override.is_file() and override.read_text(encoding="utf-8").strip():
        return override
    return base / "AGENTS.md"


def skill_path(project: Path | None = None) -> Path:
    return (project or Path.home()) / ".agents" / "skills" / "baton-handoff" / "SKILL.md"


def check_codex_installation(project: Path | None = None, *, selected_only: bool = False) -> dict:
    """Report configured files. Codex manages hook review and trust separately."""
    from .hooks import _commands, codex_snippet

    scopes = [project] if selected_only or project is None else [None, project]
    wanted = codex_snippet()["hooks"]
    installed = set()
    rules = skill = False
    errors = []
    for scope in scopes:
        skill |= skill_path(scope).is_file()
        try:
            path = rules_path(scope)
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                rules |= "<!-- baton:rules start -->" in text and "<!-- baton:rules end -->" in text
            path = codex_dir(scope) / "hooks.json"
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
                    raise ValueError(f"invalid hooks file: {path}")
                groups = data.get("hooks", {})
                for event, expected in wanted.items():
                    if _commands(expected) <= _commands(groups.get(event)):
                        installed.add(event)
        except (ValueError, OSError) as exc:
            errors.append(str(exc))
    return {
        "rules_installed": rules,
        "skill_installed": skill,
        "hooks_installed": sorted(installed),
        "hooks_missing": [ev for ev in wanted if ev not in installed],
        "errors": errors,
    }


def writable_directory(path: Path) -> bool:
    """Check the nearest existing parent without creating a probe file."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


def runtime_report() -> dict:
    import shutil

    home = codex_dir()
    cli = shutil.which("codex")
    writable = writable_directory(home)
    restricted = os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1"
    blockers = []
    if not cli:
        blockers.append("Codex CLI missing from PATH")
    if not writable:
        blockers.append(f"Codex home is read-only: {home}")
    if restricted:
        blockers.append("Sandbox reports network disabled")
    return dict(cli=cli, home=str(home), home_writable=writable,
                user_skill_writable=writable_directory(skill_path().parent),
                direct_blockers=blockers, recommended_mode="relay" if blockers else "direct",
                hook_trust="unverified", authentication="unchecked")


def setup(ns) -> int:
    """Preflight the entire selected scope before changing any files."""
    import argparse
    import sys
    from . import cli, hooks

    project = ns.project
    rules = rules_path(project)
    skill = skill_path(project)
    config = codex_dir(project) / "hooks.json"
    targets = (rules, skill, config)
    for target in targets:
        print(target)
    if not ns.write:
        return 0
    for target in targets:
        if target.is_symlink() or (target.exists() and not target.is_file()):
            print(f"baton: refusing to replace {target}", file=sys.stderr)
            return 1
        if not writable_directory(target.parent):
            print(f"baton: {target.parent} is read-only. No files changed.", file=sys.stderr)
            return 1
    try:
        old = rules.read_text(encoding="utf-8") if rules.exists() else ""
        markers = (old.count(cli.RULES_START), old.count(cli.RULES_END))
        if markers != (0, 0) and (markers != (1, 1) or old.index(cli.RULES_START) > old.index(cli.RULES_END)):
            raise ValueError(f"ambiguous Baton rules in {rules}")
        if skill.exists() and "snap --assistant codex" not in skill.read_text(encoding="utf-8"):
            raise ValueError(f"existing skill at {skill} is not recognized as Baton's Codex skill")
        data = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
        if not isinstance(data, dict):
            raise ValueError(f"invalid hooks object at {config}")
        hooks.merge(data, hooks.codex_snippet())
    except ValueError as exc:
        print(f"baton: {exc}. No files changed.", file=sys.stderr)
        return 1
    args = argparse.Namespace(assistant="codex", project=project, write=True, target=None)
    for install in (hooks.cmd_hooks, cli.cmd_rules, cli.cmd_skill):
        if install(args):
            return 1
    check = check_codex_installation(project, selected_only=True)
    if check["errors"] or check["hooks_missing"] or not check["rules_installed"] or not check["skill_installed"]:
        print(f"baton: setup verification failed: {check}", file=sys.stderr)
        return 1
    return 0
