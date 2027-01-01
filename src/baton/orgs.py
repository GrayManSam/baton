"""Which organization a Claude Code session runs under, and when that changes.

An account switch (for example by cswap) can move a running session to an account in another
organization. Claude Code then cannot reuse the session's earlier thinking, and the new account's
prompt cache is cold, so every later turn re-reads the whole session at full price. Artifacts stay
with the organization that published them.

baton keeps a small log per session of the organizations it has run under. It stores a short label
(the first 8 characters of the organization UUID), never the organization's name or an email.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
from pathlib import Path

LABEL_LEN = 8
MAX_PERIODS = 200


def _config_file() -> Path:
    """Claude Code keeps the signed-in account in .claude.json: inside CLAUDE_CONFIG_DIR when set, else in $HOME."""
    d = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(d) / ".claude.json" if d else Path.home() / ".claude.json"


def current_org(config_file: Path | None = None) -> str | None:
    """Short label of the signed-in account's organization, or None when it cannot be read."""
    try:
        data = json.loads((config_file or _config_file()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    acct = data.get("oauthAccount") if isinstance(data, dict) else None
    uuid = acct.get("organizationUuid") if isinstance(acct, dict) else None
    if not isinstance(uuid, str) or len(uuid) < LABEL_LEN:
        return None
    return uuid[:LABEL_LEN].lower()


def _ledger_path(state: Path, session: str) -> Path:
    safe = "".join(c if c.isalnum() or c == "-" else "-" for c in session) or "unknown"
    return state / "orgs" / f"{safe}.json"


def _load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("periods"), list):
            return d
    except (OSError, ValueError):
        pass
    return {"periods": [], "notified": None}


def _save(path: Path, d: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def observe(state: Path, session: str, org: str | None, now: _dt.datetime) -> tuple[str | None, bool]:
    """Record the organization seen now. Returns (previous organization, changed since the last observation)."""
    if not session or not org:
        return None, False
    path = _ledger_path(state, session)
    d = _load(path)
    periods = d["periods"]
    prev = periods[-1]["org"] if periods else None
    if prev == org:
        return prev, False
    periods.append({"org": org, "since": now.isoformat()})
    d["periods"] = periods[-MAX_PERIODS:]
    _save(path, d)
    return prev, prev is not None


def take_notice(state: Path, session: str, org: str) -> bool:
    """True once per organization change: the first caller after a change gets to tell the session."""
    path = _ledger_path(state, session)
    d = _load(path)
    if not d["periods"] or d.get("notified") == org:
        return False
    d["notified"] = org
    _save(path, d)
    return True


def org_at(state: Path, session: str, when: str | None) -> str | None:
    """The organization a session ran under at an ISO time (the newest period that started at or before it)."""
    periods = _load(_ledger_path(state, session))["periods"]
    if not periods:
        return None
    if not when:
        return periods[-1]["org"]
    try:
        t = _dt.datetime.fromisoformat(when.replace("Z", "+00:00"))
    except ValueError:
        return periods[-1]["org"]
    found = periods[0]["org"]
    for p in periods:
        try:
            since = _dt.datetime.fromisoformat(p["since"])
        except (KeyError, ValueError):
            continue
        if since <= t:
            found = p["org"]
    return found


def switch_notice(prev: str, org: str, context_tokens: int | None, brief_age_hours: float | None) -> str:
    """The text given to a session whose account moved to another organization."""
    size = f"about {context_tokens:,} tokens" if isinstance(context_tokens, int) else "of unknown size"
    if brief_age_hours is None:
        brief = "There is no handoff brief for this folder yet."
    else:
        brief = f"The newest handoff brief for this folder is {brief_age_hours:.1f} h old."
    return (
        f"baton: this session's Claude account moved from organization {prev} to {org} since the last turn. "
        "Claude cannot reuse thinking written under another organization, and the new account's prompt cache is "
        f"cold, so each turn now re-reads the whole session ({size}) at full price. {brief} "
        "If the session is long, tell the user, then: finish the current step, write a fresh brief "
        "(the baton-handoff skill), and suggest /clear; the SessionStart hook loads the brief into the new session. "
        "Artifacts published under the old organization can only be edited from an account in it: republish from "
        "files, or switch back, to change them."
    )
