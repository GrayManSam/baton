"""Read Gemini CLI's legacy JSON and append-only JSONL chat records.

The on-disk format is private. Retain only session metadata, input-token
counts and paths from successful file edits, never model text or tool output.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import agy


def _rows(path: Path):
    with path.open("rb") as stream:
        records = [stream.read()] if path.suffix == ".json" else stream
        for line in records:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                yield row


def _header(path: Path) -> dict:
    try:
        first = next(_rows(path), {})
    except OSError:
        return {}
    if all(isinstance(first.get(k), str) and first[k] for k in ("sessionId", "projectHash")):
        return first
    return {}


def is_transcript(path: Path) -> bool:
    return bool(_header(path))


def rollouts():
    # Child transcripts live under chats/<parent-id>/, unlike top-level sessions.
    tmp = agy.gemini_dir() / "tmp"
    for pattern in ("*/chats/session-*.json*", "*/chats/*/*.jsonl"):
        for path in tmp.glob(pattern):
            if path.suffix not in (".json", ".jsonl") or path.is_symlink():
                continue
            try:
                if path.is_file():
                    yield path, path.stat().st_mtime
            except OSError:
                continue


def main_session(path: Path) -> bool:
    if path.parent.name != "chats":
        return False
    meta = _header(path)
    return bool(meta) and meta.get("kind", "main") == "main"


def _session(path: Path, meta: dict) -> str:
    session = meta["sessionId"]
    if path.suffix == ".jsonl":
        # Resume can assign a new session ID. Avoid decoding entire histories.
        with path.open("rb") as stream:
            for line in stream:
                if b'"$set"' not in line or b'"sessionId"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                update = row.get("$set") if isinstance(row, dict) else None
                if isinstance(update, dict) and isinstance(update.get("sessionId"), str) and update["sessionId"]:
                    session = update["sessionId"]
    return session


def _project(path: Path, project_hash: str) -> str | None:
    chats = path.parent if path.parent.name == "chats" else path.parent.parent
    if chats.name != "chats":
        return None
    try:
        root = (chats.parent / ".project_root").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    if Path(root).is_absolute() and hashlib.sha256(root.encode()).hexdigest() == project_hash:
        return root
    return None


def find(session: str | None, cwd: str | None) -> Path | None:
    if not session and not cwd:
        return None
    project_hash = hashlib.sha256(str(Path(cwd).resolve()).encode()).hexdigest() if cwd else None
    for path, _ in sorted(rollouts(), key=lambda pair: pair[1], reverse=True):
        if path.parent.name != "chats":
            continue
        meta = _header(path)
        if not meta or meta.get("kind", "main") != "main":
            continue
        if session:
            try:
                if _session(path, meta) == session:
                    return path
            except OSError:
                continue
        elif meta["projectHash"] == project_hash:
            return path
    return None


def _facts(message: dict) -> tuple[int | None, list[str]]:
    if message.get("type") != "gemini":
        return None, []
    tokens = message.get("tokens")
    count = tokens.get("input") if isinstance(tokens, dict) else None
    files = []
    calls = message.get("toolCalls")
    for call in calls if isinstance(calls, list) else []:
        if not isinstance(call, dict) or call.get("status") != "success":
            continue
        args = call.get("args")
        if call.get("name") in ("write_file", "replace") and isinstance(args, dict):
            path = args.get("file_path")
            if isinstance(path, str) and path and path.isprintable():
                files.append(path)
    # Gemini's input count already includes the cached portion.
    return count if type(count) is int and count > 0 else None, files


def parse(path: Path) -> dict:
    meta = _header(path)
    session = meta.get("sessionId")
    messages = {}
    if not meta:
        raise ValueError("unrecognized Gemini CLI chat header")
    for row in _rows(path):
        if isinstance(row.get("$rewindTo"), str):
            # Gemini drops the target and everything following it.
            target = row["$rewindTo"]
            keys = list(messages)
            for key in keys[keys.index(target) if target in messages else 0:]:
                del messages[key]
            continue
        patch = row.get("$patch")
        if isinstance(patch, dict):
            for field in ("removeIds", "orderIds"):
                ids = patch.get(field)
                for key in ids if isinstance(ids, list) else []:
                    if isinstance(key, str) and key in messages:
                        facts = messages.pop(key)
                        if field == "orderIds":
                            messages[key] = facts
            continue
        update = row.get("$set")
        if isinstance(update, dict):
            if isinstance(update.get("sessionId"), str) and update["sessionId"]:
                session = update["sessionId"]
            if not isinstance(update.get("messages"), list):
                continue
            messages.clear()
            row = update
        items = row.get("messages")
        for message in items if isinstance(items, list) else [row]:
            if not isinstance(message, dict) or not isinstance(message.get("type"), str):
                continue
            key = message.get("id")
            # A repeated ID replaces the prior message in its original position.
            messages[key if isinstance(key, str) else len(messages)] = _facts(message)
    files = dict.fromkeys(name for _, paths in messages.values() for name in paths)
    context = next((n for n, _ in reversed(messages.values()) if n), None)
    return dict(session=session, cwd=_project(path, meta.get("projectHash", "")),
                files_edited=list(files), runs=[], todos=[], context_tokens=context,
                compactions=0, compacted=False, compact_time=None)
