"""Best-effort Codex rollout metadata. Never copy prompts or tool output."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .codex_host import codex_dir


def rollouts():
    for path in (codex_dir() / "sessions").rglob("rollout-*.jsonl"):
        try:
            yield path, path.stat().st_mtime
        except OSError:
            continue


def records(path: Path, tail: int = 0):
    with path.open("rb") as stream:
        if tail and stream.seek(0, 2) > tail:
            stream.seek(-tail, 2)
            stream.readline()
        else:
            stream.seek(0)
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("payload"), dict):
                yield row


def metadata(path: Path) -> dict:
    try:
        first = next(records(path), {})
    except OSError:
        return {}
    return first["payload"] if first.get("type") == "session_meta" else {}


def child(meta: dict) -> bool:
    source = meta.get("source")
    return bool(meta.get("parent_thread_id") or isinstance(source, dict) and "subagent" in source)


def find(session: str | None, cwd: str | None) -> Path | None:
    for path, _ in sorted(rollouts(), key=lambda pair: pair[1], reverse=True):
        if session and not path.stem.endswith("-" + session):
            continue
        meta = metadata(path)
        if session:
            if session in (meta.get("session_id"), meta.get("id")):
                return path
        elif meta and not child(meta) and (not cwd or meta.get("cwd") == str(Path(cwd).resolve())):
            return path
    return None


def parse(path: Path, tail: int = 0) -> dict:
    meta = metadata(path)
    files = {}
    tokens = compact_time = None
    compactions = 0
    compacted = False
    for row in records(path, tail):
        p = row["payload"]
        if row.get("type") == "compacted":
            compactions += 1
            compacted = True
            try:
                compact_time = dt.datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
            except (KeyError, AttributeError, ValueError, OverflowError):
                pass
        elif row.get("type") == "event_msg":
            if p.get("type") == "token_count":
                info = p.get("info")
                usage = info.get("last_token_usage") if isinstance(info, dict) else None
                if isinstance(usage, dict) and isinstance(usage.get("input_tokens"), int):
                    tokens = usage["input_tokens"]
                    compacted = False
            elif p.get("type") == "patch_apply_end" and p.get("success"):
                if isinstance(p.get("changes"), dict):
                    files.update(dict.fromkeys(p["changes"]))
        elif row.get("type") == "token_usage_record":
            usage = p.get("usage")
            if isinstance(usage, dict) and isinstance(usage.get("input_tokens"), int):
                tokens = usage["input_tokens"]
                compacted = False
    return dict(session=meta.get("session_id") or meta.get("id"), cwd=meta.get("cwd"),
                files_edited=list(files), runs=[], todos=[], context_tokens=tokens,
                compactions=compactions, compacted=compacted, compact_time=compact_time)


def session_runs(session: str, cwd: str, assistant: str = "codex") -> list[dict]:
    from .cli import run_root

    runs = []
    if not session:
        return runs
    for path in run_root().glob("*/*/_run.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (isinstance(data, dict) and data.get("assistant") == assistant
                and data.get("session") == session and data.get("cwd") == cwd):
            runs.append(dict(assistant=assistant, workflow=path.parent.parent.name,
                             runId=path.parent.name, scriptPath=data.get("workbook")))
    return runs
