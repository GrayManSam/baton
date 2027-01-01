"""Gemini CLI configuration. Antigravity uses separate files and hook events."""
from __future__ import annotations

import json
import os
import shutil

from .agy import gemini_dir


def snippet() -> dict:
    events = {"SessionStart": "session-start", "AfterAgent": "stop", "PreCompress": "pre-compact"}
    return {"hooks": {
        event: [{"hooks": [{"type": "command", "name": f"baton-{action}",
                            "command": f"baton brief hook {action} --assistant gemini",
                            "timeout": 10000}]}]
        for event, action in events.items()
    }}


def skill_path():
    # Gemini also discovers .agents/skills, so keep the host-specific name unique.
    return gemini_dir() / "skills" / "baton-gemini-handoff" / "SKILL.md"


def runtime_report() -> dict:
    cli = shutil.which("gemini")
    blockers = []
    if not cli:
        blockers.append("Gemini CLI missing from PATH")
    if os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") == "1":
        blockers.append("Sandbox reports network disabled")
    return dict(cli=cli, direct_blockers=blockers, recommended_mode="relay" if blockers else "direct",
                authentication="unchecked")


def check_installation() -> dict:
    from .hooks import _commands

    root = gemini_dir()
    rules = root / "GEMINI.md"
    config = root / "settings.json"
    missing = []
    errors = []
    data = {}
    text = ""
    try:
        if rules.is_file():
            text = rules.read_text(encoding="utf-8")
        if config.is_file():
            raw = json.loads(config.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("hooks", {}), dict):
                raise ValueError(f"invalid hooks in {config}")
            data = raw
    except (OSError, ValueError) as exc:
        errors.append(str(exc))
    for event, groups in snippet()["hooks"].items():
        if not _commands(groups) <= _commands(data.get("hooks", {}).get(event)):
            missing.append(event)
    policy = data.get("hooksConfig")
    if isinstance(policy, dict) and policy.get("enabled") is False:
        errors.append("Gemini CLI hooks disabled in settings")
    return dict(config_dir=str(root), rules_installed="<!-- baton:rules start -->" in text
                and "<!-- baton:rules end -->" in text, skill_installed=skill_path().is_file(),
                hooks_missing=missing, hooks_installed=sorted(set(snippet()["hooks"]) - set(missing)),
                errors=errors)
