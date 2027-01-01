"""`baton ready [--json]`: advisory check for whether now is a cheap moment to switch accounts."""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import time
from pathlib import Path

from . import agy, brief, codex_sessions, gemini_sessions

DEFAULT_WARM_SECONDS = 3600
DEFAULT_BUDGET = 60000
DEFAULT_QUIET_SECONDS = 20


def _last_event_is_compaction(path: Path) -> bool:
    """True when the newest main-thread usage/compaction event in the transcript is a compact_boundary."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - brief.TAIL_BYTES))
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return False
    for line in reversed(chunk.splitlines()):
        if '"usage"' not in line and "compact_boundary" not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or r.get("isSidechain"):
            continue
        if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
            return True
        u = (r.get("message") or {}).get("usage") if r.get("type") == "assistant" else None
        if isinstance(u, dict):
            n = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if n:
                return False
    return False


def _last_compaction_age(path: Path, now_ts: float) -> float | None:
    """Seconds since the newest compact_boundary timestamp in the tail, or file mtime if unlabeled."""
    try:
        size = path.stat().st_size
        mtime = path.stat().st_mtime
        with open(path, "rb") as f:
            f.seek(max(0, size - brief.TAIL_BYTES))
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(chunk.splitlines()):
        if "compact_boundary" not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or r.get("isSidechain"):
            continue
        if r.get("type") == "system" and r.get("subtype") == "compact_boundary":
            ts = r.get("timestamp")
            if isinstance(ts, str):
                try:
                    dt = _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    return max(0.0, now_ts - dt.timestamp())
                except ValueError:
                    pass
            return max(0.0, now_ts - mtime)
    return None


def evaluate(
    warm_seconds: float = DEFAULT_WARM_SECONDS,
    budget: int = DEFAULT_BUDGET,
    quiet_seconds: float = DEFAULT_QUIET_SECONDS,
    now_ts: float | None = None,
    assistant: str = "claude",
) -> dict:
    """Inspect recent assistant transcripts and return switch-readiness metrics."""
    now = time.time() if now_ts is None else now_ts

    warm_tokens = 0
    warm_conversations = 0
    largest_context = 0
    newest_write_age: float | None = None
    newest_compact_age: float | None = None
    busy = False
    all_just_compacted = True

    if assistant in ("claude", "all"):
        projects = brief.claude_dir() / "projects"
        if projects.is_dir():
            # Include top-level session transcripts and subagent transcripts for busy detection
            all_jsonl = list(projects.glob("*/*.jsonl")) + list(projects.glob("*/*/subagents/**/*.jsonl"))
            for p in all_jsonl:
                try:
                    st = p.stat()
                except OSError:
                    continue
                age = max(0.0, now - st.st_mtime)
                if newest_write_age is None or age < newest_write_age:
                    newest_write_age = age
                if age < quiet_seconds:
                    busy = True

                # Only top-level session files represent warm main-thread conversation caches
                is_subagent = "subagents" in p.parts
                if is_subagent or age > warm_seconds:
                    continue

                ctx = brief._tail_context(p) or 0
                c_age = _last_compaction_age(p, now)
                if c_age is not None and (newest_compact_age is None or c_age < newest_compact_age):
                    newest_compact_age = c_age

                if ctx > 0:
                    warm_conversations += 1
                    warm_tokens += ctx
                    largest_context = max(largest_context, ctx)
                    if not _last_event_is_compaction(p):
                        all_just_compacted = False

    if assistant in ("agy", "all"):
        _, depth_map = agy._conversation_workspaces()
        for app_dir in agy.agy_app_dirs():
            brain = app_dir / "brain"
            if not brain.is_dir():
                continue
            for p in brain.glob("*/.system_generated/logs/transcript.jsonl"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                age = max(0.0, now - st.st_mtime)
                if newest_write_age is None or age < newest_write_age:
                    newest_write_age = age
                if age < quiet_seconds:
                    busy = True

                cid = p.parent.parent.parent.name
                is_subagent = depth_map.get(cid, 0) > 0
                if is_subagent or age > warm_seconds:
                    continue

                ctx_opt, just_compacted, last_c_ts = agy.agy_tail_context_and_compaction(p, brief.TAIL_BYTES)
                ctx = ctx_opt or 0
                if last_c_ts is not None:
                    c_age = max(0.0, now - last_c_ts)
                    if newest_compact_age is None or c_age < newest_compact_age:
                        newest_compact_age = c_age

                if ctx > 0:
                    warm_conversations += 1
                    warm_tokens += ctx
                    largest_context = max(largest_context, ctx)
                    if not just_compacted:
                        all_just_compacted = False

    for name, store in (("codex", codex_sessions), ("gemini", gemini_sessions)):
        if assistant not in (name, "all"):
            continue
        sessions = store.rollouts()
        seen = set()
        if name == "gemini":
            sessions = sorted(sessions, key=lambda pair: pair[1], reverse=True)
        for path, modified in sessions:
            age = max(0.0, now - modified)
            if newest_write_age is None or age < newest_write_age:
                newest_write_age = age
            busy |= age < quiet_seconds
            if age > warm_seconds:
                continue
            try:
                if name == "gemini":
                    if not gemini_sessions.main_session(path):
                        continue
                    facts = gemini_sessions.parse(path)
                    # Migrated JSON chats may coexist with a newer JSONL copy.
                    if facts["session"] in seen:
                        continue
                    seen.add(facts["session"])
                else:
                    if codex_sessions.child(codex_sessions.metadata(path)):
                        continue
                    facts = codex_sessions.parse(path, brief.TAIL_BYTES)
            except (OSError, ValueError):
                continue
            if facts["compact_time"] is not None:
                c_age = max(0.0, now - facts["compact_time"])
                if newest_compact_age is None or c_age < newest_compact_age:
                    newest_compact_age = c_age
            ctx = facts["context_tokens"] or 0
            if ctx > 0:
                warm_conversations += 1
                warm_tokens += ctx
                largest_context = max(largest_context, ctx)
                all_just_compacted &= facts["compacted"]

    reasons: list[str] = []
    if busy:
        reasons.append("busy")
    if warm_tokens > budget and not (warm_conversations > 0 and all_just_compacted):
        reasons.append("cache-warm")

    ready = len(reasons) == 0
    return {
        "ready": ready,
        "reasons": reasons,
        "warm_tokens": warm_tokens,
        "warm_conversations": warm_conversations,
        "busy": busy,
        "largest_context": largest_context,
        "last_write_age_s": round(newest_write_age, 1) if newest_write_age is not None else None,
        "last_compaction_age_s": round(newest_compact_age, 1) if newest_compact_age is not None else None,
    }


def cmd_ready(ns: argparse.Namespace) -> int:
    try:
        res = evaluate(
            warm_seconds=ns.warm_seconds,
            budget=ns.budget,
            quiet_seconds=ns.quiet_seconds,
            assistant=getattr(ns, "assistant", "claude") or "claude",
        )
    except Exception as e:  # noqa: BLE001
        print(f"baton: ready check failed: {e}", file=os.sys.stderr)
        return 1

    if ns.json:
        print(json.dumps(res, indent=2))
    else:
        state = "ready" if res["ready"] else f"not ready ({', '.join(res['reasons'])})"
        print(
            f"baton ready: {state} — {res['warm_conversations']} warm session(s), "
            f"{res['warm_tokens']} warm tokens (largest {res['largest_context']})"
        )
    return 0 if res["ready"] else 2


def add_parser(sub) -> None:
    p = sub.add_parser("ready", help="exit 0 when now is a cheap moment to switch accounts, 2 when busy or cache-warm")
    p.add_argument("--assistant", choices=["claude", "agy", "codex", "gemini", "all"], default="claude", help="transcript store to evaluate (default: claude)")
    p.add_argument("--warm-seconds", type=float, default=DEFAULT_WARM_SECONDS, help="cache TTL window in seconds (default 3600)")
    p.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="max warm context tokens for an optional switch (default 60000)")
    p.add_argument("--quiet-seconds", type=float, default=DEFAULT_QUIET_SECONDS, help="minimum seconds since last transcript write (default 20)")
    p.add_argument("--json", action="store_true", help="print readiness metrics as JSON")
    p.set_defaults(fn=cmd_ready)
