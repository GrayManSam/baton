"""Antigravity (`agy`) adapter for baton: paths, workflow kit injection, transcript parsing, hooks, and diagnostics."""
from __future__ import annotations

import ast
import datetime as _dt
import io
import json
import os
import re
import sqlite3
import tokenize
from importlib import resources
from pathlib import Path
from urllib.parse import unquote, urlparse

PY_START = "# ── baton kit v"
PY_END = "# ── end baton kit"
APP_DIRS = ("antigravity-cli", "antigravity", "antigravity-ide")
MAX_RULE_BYTES = 24000

_TASK_ID_RE = re.compile(r"task id:\s*([A-Za-z0-9_-]+/task-\d+)", re.I)
_TASK_LOG_RE = re.compile(r"file://(/[^\s\"'<>]+/task-\d+\.log)")
_BATON_NAME_RE = re.compile(r'^\s*BATON_NAME\s*=\s*(["\'])(.+?)\1', re.M)


def gemini_dir() -> Path:
    """Root `~/.gemini` directory (override via `GEMINI_CONFIG_DIR`)."""
    env = os.environ.get("GEMINI_CONFIG_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".gemini"


def agy_config_dir() -> Path:
    """Global Antigravity customization directory (`~/.gemini/config`, override via `AGY_CONFIG_DIR`)."""
    env = os.environ.get("AGY_CONFIG_DIR")
    if env:
        return Path(env).expanduser()
    return gemini_dir() / "config"


def agy_app_dirs() -> list[Path]:
    """Existing Antigravity app-data directories (`antigravity-cli`, `antigravity`, `antigravity-ide`)."""
    env = os.environ.get("AGY_APP_DATA_DIR")
    if env:
        p = Path(env).expanduser()
        return [p] if p.is_dir() else [p]
    base = gemini_dir()
    found = [base / name for name in APP_DIRS if (base / name).is_dir()]
    return found or [base / "antigravity-cli"]


def kit_py_text() -> str:
    return resources.files("baton").joinpath("data/kit.py").read_text(encoding="utf-8")


def kit_for_root(root: Path) -> str:
    """Embed a run directory as a Python literal, even when it contains quotes."""
    return kit_py_text().replace('"__BATON_RUN_ROOT__"', repr(str(root)))


def rules_agy_text() -> str:
    return resources.files("baton").joinpath("data/rules_agy.md").read_text(encoding="utf-8")


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


# ── Python workflow apply (`baton apply FILE.py`) ────────────────────────────
def _extract_py_workflow_name(src: str, file_path: Path | None = None) -> str:
    """Determine workflow name from `META = {'name': ...}`, `__workflow_name__ = ...`, sibling `workflow.json`, or filename."""
    m_existing = _BATON_NAME_RE.search(src)
    try:
        tree = compile(src, "<script>", "exec", flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in ("META", "meta") and isinstance(node.value, ast.Dict):
                        for k, v in zip(node.value.keys, node.value.values):
                            if isinstance(k, ast.Constant) and k.value == "name" and isinstance(v, ast.Constant) and isinstance(v.value, str):
                                return v.value
                    if isinstance(target, ast.Name) and target.id in ("WORKFLOW_NAME", "__workflow_name__"):
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                            return node.value.value
    except SyntaxError:
        pass

    if file_path is not None:
        wf_json = file_path.parent / "workflow.json"
        if wf_json.is_file():
            try:
                meta = json.loads(wf_json.read_text(encoding="utf-8"))
                if isinstance(meta, dict) and isinstance(meta.get("name"), str) and meta["name"].strip():
                    return meta["name"].strip()
            except (OSError, ValueError):
                pass
        if file_path.stem and file_path.stem not in ("workflow", "main", "__init__"):
            return file_path.stem
        if file_path.parent.name:
            return file_path.parent.name

    if m_existing and m_existing.group(2) != "__BATON_NAME__":
        return m_existing.group(2)
    return "agy-workflow"


def _insertion_line_offset(src: str) -> int:
    """Character index right after module docstring and any `from __future__ import ...` lines."""
    try:
        tree = compile(src, "<script>", "exec", flags=ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    except SyntaxError as exc:
        raise ValueError(f"invalid Python syntax: {exc}") from exc

    insert_after_line = 0
    lines = src.splitlines(keepends=True)
    # Keep shebang / encoding cookies at top
    idx = 0
    while idx < min(2, len(lines)) and (lines[idx].startswith("#!") or "coding" in lines[idx]):
        idx += 1
        insert_after_line = idx

    for node in tree.body:
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and insert_after_line <= (node.lineno - 1)
        ):
            insert_after_line = max(insert_after_line, node.end_lineno or node.lineno)
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            insert_after_line = max(insert_after_line, node.end_lineno or node.lineno)
            continue
        break

    return sum(len(ln) for ln in lines[:insert_after_line])


def _rewrite_py_calls(body: str) -> tuple[str, int]:
    """Tokenize Python body and rewrite standalone calls `agent(`, `parallel(`, `pipeline(` safely.

    Leaves strings, comments, attribute accesses (`self.agent(`), keyword arg names (`agent=...`),
    and function/class definitions (`def agent(`) untouched. Returns (rewritten_body, step_call_count).
    """
    tokens = list(tokenize.generate_tokens(io.StringIO(body).readline))
    replacements: list[tuple[tuple[int, int], tuple[int, int], str]] = []
    mapping = {"agent": "step", "parallel": "step_parallel", "pipeline": "step_pipeline"}

    def prev_sig(i: int):
        j = i - 1
        while j >= 0 and tokens[j].type in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT):
            j -= 1
        return tokens[j] if j >= 0 else None

    def next_sig(i: int):
        j = i + 1
        while j < len(tokens) and tokens[j].type in (tokenize.NL, tokenize.COMMENT):
            j += 1
        return tokens[j] if j < len(tokens) else None

    for i, tok in enumerate(tokens):
        if tok.type != tokenize.NAME:
            continue
        if tok.string not in mapping:
            continue
        nxt = next_sig(i)
        if nxt is None or nxt.exact_type != tokenize.LPAR:
            continue
        prv = prev_sig(i)
        if prv is not None:
            if prv.exact_type == tokenize.DOT:
                continue
            if prv.type == tokenize.NAME and prv.string in ("def", "class", "import", "as"):
                continue
        replacements.append((tok.start, tok.end, mapping[tok.string]))

    if replacements:
        lines = body.splitlines(keepends=True)
        # Apply from end to start so earlier coordinates stay valid
        line_offsets = [0]
        for ln in lines:
            line_offsets.append(line_offsets[-1] + len(ln))

        chars = list(body)
        for (s_row, s_col), (e_row, e_col), rep in reversed(replacements):
            s_idx = line_offsets[s_row - 1] + s_col
            e_idx = line_offsets[e_row - 1] + e_col
            chars[s_idx:e_idx] = list(rep)
        body = "".join(chars)

    # Count total standalone `step(` calls in resulting body
    step_count = 0
    out_tokens = list(tokenize.generate_tokens(io.StringIO(body).readline))
    for i, tok in enumerate(out_tokens):
        if tok.type == tokenize.NAME and tok.string == "step":
            j = i + 1
            while j < len(out_tokens) and out_tokens[j].type in (tokenize.NL, tokenize.COMMENT):
                j += 1
            k = i - 1
            while k >= 0 and out_tokens[k].type in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT):
                k -= 1
            if j < len(out_tokens) and out_tokens[j].exact_type == tokenize.LPAR:
                if k < 0 or (out_tokens[k].exact_type != tokenize.DOT and not (out_tokens[k].type == tokenize.NAME and out_tokens[k].string in ("def", "class"))):
                    step_count += 1
    return body, step_count


def inject_py(src: str, kit: str, file_path: Path | None = None) -> tuple[str, int]:
    """Insert or refresh the Python baton kit in an Antigravity workflow script."""
    wf_name = _extract_py_workflow_name(src, file_path)
    # Match only real unindented marker comments, never text in a string.
    try:
        markers = [t for t in tokenize.generate_tokens(io.StringIO(src).readline)
                   if t.type == tokenize.COMMENT and t.start[1] == 0
                   and t.string.startswith((PY_START, PY_END))]
    except (tokenize.TokenError, SyntaxError) as exc:
        raise ValueError(f"invalid Python syntax: {exc}") from exc
    if markers:
        if len(markers) != 2 or not markers[0].string.startswith(PY_START) or not markers[1].string.startswith(PY_END):
            raise ValueError("incomplete or duplicate Python baton kit markers")
        lines = src.splitlines(keepends=True)
        prefix = "".join(lines[:markers[0].start[0] - 1]).rstrip("\n")
        suffix = "".join(lines[markers[1].start[0]:]).lstrip("\n")
        src = (prefix + "\n\n" + suffix) if prefix else suffix

    cut = _insertion_line_offset(src)
    header = src[:cut]
    rest = src[cut:]
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "-", wf_name)
    if safe_name in ("", ".", ".."):
        raise ValueError("invalid Antigravity workflow name")
    kit_filled = kit.replace('BATON_NAME = "__BATON_NAME__"', f'BATON_NAME = "{safe_name}"').rstrip()
    rewritten_body, n_steps = _rewrite_py_calls(rest)

    parts = []
    if header.strip():
        parts.append(header.rstrip("\n"))
    elif header:
        # Preserve leading comments/shebangs
        parts.append(header.rstrip("\n"))
    parts.append(kit_filled)
    if rewritten_body.strip():
        parts.append(rewritten_body.lstrip("\n"))
    out = "\n\n".join(p for p in parts if p)
    if not out.endswith("\n"):
        out += "\n"
    try:
        compile(out, "<baton workflow>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    except SyntaxError as exc:
        raise ValueError(f"invalid Python workflow after injection: {exc}") from exc
    return out, n_steps


# ── Antigravity transcript discovery & parsing ───────────────────────────────
def is_agy_transcript(path: Path) -> bool:
    """Return True if `path` looks like an Antigravity `transcript.jsonl`."""
    if ".system_generated" in path.parts or "brain" in path.parts:
        return True
    try:
        with open(path, "rb") as fh:
            for _ in range(10):
                line = fh.readline()
                if not line:
                    break
                if b'"step_index"' in line and (b'"PLANNER_RESPONSE"' in line or b'"USER_INPUT"' in line or b'"SYSTEM_MESSAGE"' in line):
                    return True
    except OSError:
        pass
    return False


def _uri_to_path(uri: str) -> str | None:
    if not uri:
        return None
    if uri.startswith("file://"):
        parsed = urlparse(uri)
        return unquote(parsed.path)
    return uri if uri.startswith("/") else None


def _conversation_workspaces() -> tuple[dict[str, str], dict[str, int]]:
    """Return ({conversation_id: primary_workspace_path}, {conversation_id: nesting_depth}) from AGY metadata."""
    ws_map: dict[str, str] = {}
    depth_map: dict[str, int] = {}
    for app_dir in agy_app_dirs():
        db = app_dir / "conversation_summaries.db"
        if db.is_file():
            try:
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.5)
                try:
                    rows = con.execute(
                        "SELECT conversation_id, workspace_uris, nesting_depth FROM conversation_summaries"
                    ).fetchall()
                finally:
                    con.close()
                for cid, raw_uris, depth in rows:
                    if not isinstance(cid, str):
                        continue
                    depth_map[cid] = int(depth or 0)
                    if isinstance(raw_uris, str) and raw_uris:
                        try:
                            uris = json.loads(raw_uris)
                            if isinstance(uris, list) and uris:
                                p = _uri_to_path(str(uris[0]))
                                if p:
                                    ws_map[cid] = p
                        except ValueError:
                            pass
            except sqlite3.Error:
                pass

        hist = app_dir / "history.jsonl"
        if hist.is_file():
            try:
                with open(hist, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if '"conversationId"' not in line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        cid = rec.get("conversationId")
                        ws = rec.get("workspace")
                        if isinstance(cid, str) and isinstance(ws, str) and ws and cid not in ws_map:
                            ws_map[cid] = ws
            except OSError:
                pass
    return ws_map, depth_map


def _session_id_from_transcript_path(path: Path) -> str:
    """Extract `<conversation-id>` from `<appDataDir>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`."""
    parts = path.parts
    if "brain" in parts:
        idx = parts.index("brain")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return path.stem


def find_agy_transcript(session: str | None = None, cwd: str | None = None) -> Path | None:
    """Locate an Antigravity `transcript.jsonl` by conversation ID or workspace directory."""
    app_dirs = agy_app_dirs()
    if session:
        for app_dir in app_dirs:
            cand = app_dir / "brain" / session / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.is_file():
                return cand
        return None

    ws_map, depth_map = _conversation_workspaces()
    target = str(Path(cwd).resolve()) if cwd and Path(cwd).exists() else (str(cwd) if cwd else None)

    candidates: list[tuple[int, float, Path]] = []
    for app_dir in app_dirs:
        brain = app_dir / "brain"
        if not brain.is_dir():
            continue
        for tp in brain.glob("*/.system_generated/logs/transcript.jsonl"):
            cid = tp.parent.parent.parent.name
            if depth_map.get(cid, 0) > 0:
                continue  # skip subagent transcripts when choosing main session
            ws = ws_map.get(cid)
            if target:
                if ws:
                    ws_norm = str(Path(ws).resolve()) if Path(ws).exists() else ws
                    if target == ws_norm or target.startswith(ws_norm.rstrip("/") + "/"):
                        rank = 2 if target == ws_norm else 1
                        candidates.append((rank, _mtime(tp), tp))
            else:
                candidates.append((1, _mtime(tp), tp))

    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return candidates[0][2]
    return None


def _unquote_arg(val):
    """AGY `transcript.jsonl` records tool_calls.args values as JSON-encoded strings (e.g. `'\"/path\"'`)."""
    if isinstance(val, str):
        s = val.strip()
        if s and s[0] in ('"', "{", "[", "t", "f", "n") or (s and s[0].isdigit()):
            try:
                return json.loads(s)
            except ValueError:
                return val
    return val


def _decode_tool_args(raw_args) -> dict:
    if not isinstance(raw_args, dict):
        return {}
    return {k: _unquote_arg(v) for k, v in raw_args.items()}


def parse_agy_transcript(path: Path) -> dict:
    """Extract mechanical handoff facts from an Antigravity `transcript.jsonl`."""
    files: list[str] = []
    runs: list[dict] = []
    pending_wf_steps: list[dict] = []
    todos: list[dict] = []
    compactions = 0
    last_ctx: int | None = None
    session = _session_id_from_transcript_path(path)
    ws_map, _ = _conversation_workspaces()
    cwd: str | None = ws_map.get(session)

    def touch(p):
        if isinstance(p, str) and p:
            if p in files:
                files.remove(p)
            files.append(p)

    with open(path, "rb") as fh:
        for raw in fh:
            if (
                b'"tool_calls"' not in raw
                and b'"CHECKPOINT"' not in raw
                and b'"input_tokens"' not in raw
                and b"task id:" not in raw
                and not pending_wf_steps
            ):
                continue
            try:
                r = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue

            t = r.get("type")
            if t == "CHECKPOINT":
                compactions += 1

            in_tok = int(r.get("input_tokens") or 0)
            cache_tok = int(r.get("cache_read_tokens") or 0)
            if in_tok + cache_tok > 0:
                last_ctx = in_tok + cache_tok

            if t == "PLANNER_RESPONSE":
                pending_wf_steps = []
                for tc in r.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    name = tc.get("name")
                    args = _decode_tool_args(tc.get("args"))
                    if name in ("write_file", "edit_file"):
                        p = args.get("Path") or args.get("file_path")
                        touch(p)
                        pending_wf_steps.append(None)
                    elif name == "update_steps":
                        steps_val = args.get("steps")
                        if isinstance(steps_val, str):
                            try:
                                steps_val = json.loads(steps_val)
                            except ValueError:
                                steps_val = None
                        if isinstance(steps_val, list):
                            todos = [
                                {
                                    "text": str(x.get("title") or x.get("content") or ""),
                                    "status": str(x.get("status") or "pending"),
                                }
                                for x in steps_val
                                if isinstance(x, dict)
                            ]
                        pending_wf_steps.append(None)
                    elif name == "run_workflow":
                        wf_args = args.get("Args")
                        if isinstance(wf_args, str):
                            try:
                                wf_args = json.loads(wf_args)
                            except ValueError:
                                wf_args = None
                        run_id = str(wf_args["runId"]) if isinstance(wf_args, dict) and wf_args.get("runId") is not None else None
                        sp = args.get("ScriptPath") if isinstance(args.get("ScriptPath"), str) else None
                        wf_name = None
                        if isinstance(args.get("Script"), str):
                            wf_name = _extract_py_workflow_name(args["Script"], Path(sp) if sp else None)
                        if not wf_name and sp:
                            p_obj = Path(sp)
                            wf_name = _extract_py_workflow_name(p_obj.read_text(encoding="utf-8"), p_obj) if p_obj.is_file() else p_obj.stem
                        if not wf_name:
                            wf_name = "agy-workflow"
                        if not cwd and isinstance(args.get("Cwd"), str):
                            cwd = args["Cwd"]
                        rec = {
                            "workflow": wf_name,
                            "runId": run_id,
                            "scriptPath": sp,
                            "wfRunId": None,
                            "assistant": "agy",
                        }
                        runs.append(rec)
                        pending_wf_steps.append(rec)
                    else:
                        pending_wf_steps.append(None)
            elif t == "GENERIC" and pending_wf_steps:
                slot = pending_wf_steps.pop(0)
                if slot is not None:
                    content = str(r.get("content") or "")
                    m = _TASK_ID_RE.search(content)
                    if m:
                        slot["wfRunId"] = m.group(1)

    # Deduplicate runs keeping newest metadata
    seen: set[tuple[str | None, str | None, str | None]] = set()
    deduped: list[dict] = []
    for rec in reversed(runs):
        k = (rec["workflow"], rec["runId"], rec["scriptPath"])
        if k in seen:
            continue
        seen.add(k)
        deduped.append(rec)
    deduped.reverse()

    return {
        "session": session,
        "cwd": cwd,
        "files_edited": files,
        "runs": deduped,
        "todos": todos,
        "context_tokens": last_ctx,
        "compactions": compactions,
    }


def agy_tail_context_and_compaction(path: Path, tail_bytes: int = 512 * 1024) -> tuple[int | None, bool, float | None]:
    """Return `(context_tokens, newest_event_is_compaction, last_compaction_ts)` from an AGY transcript tail."""
    try:
        st = path.stat()
        with open(path, "rb") as fh:
            fh.seek(max(0, st.st_size - tail_bytes))
            chunk = fh.read().decode("utf-8", "replace")
    except OSError:
        return None, False, None

    ctx: int | None = None
    newest_is_compact: bool | None = None
    last_compact_ts: float | None = None

    for line in reversed(chunk.splitlines()):
        if '"input_tokens"' not in line and '"CHECKPOINT"' not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        t = r.get("type")
        in_tok = int(r.get("input_tokens") or 0)
        cache_tok = int(r.get("cache_read_tokens") or 0)
        total = in_tok + cache_tok
        if t == "CHECKPOINT":
            if last_compact_ts is None:
                ts = r.get("created_at")
                if isinstance(ts, str):
                    try:
                        last_compact_ts = _dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        last_compact_ts = st.st_mtime
                else:
                    last_compact_ts = st.st_mtime
            if newest_is_compact is None:
                newest_is_compact = True
            if ctx is None and total > 0:
                ctx = total
        elif total > 0:
            if newest_is_compact is None:
                newest_is_compact = False
            if ctx is None:
                ctx = total
        if ctx is not None and newest_is_compact is not None and last_compact_ts is not None:
            break

    return ctx, bool(newest_is_compact), last_compact_ts


# ── Antigravity `hooks.json` generation & merging ────────────────────────────
def agy_hooks_snippet() -> dict:
    """Antigravity `hooks.json` named hook definition for baton (strict flat arrays for SessionStart & Stop)."""
    return {
        "baton": {
            "SessionStart": [
                {
                    "type": "command",
                    "command": "baton brief hook session-start --assistant agy",
                    "timeout": 10,
                }
            ],
            "Stop": [
                {
                    "type": "command",
                    "command": "baton brief hook stop --assistant agy",
                    "timeout": 10,
                }
            ],
        }
    }


def merge_agy_hooks(existing: dict, add: dict | None = None) -> tuple[dict, int]:
    """Merge baton's named hook block into an Antigravity `hooks.json` dict without disturbing other hooks."""
    if not isinstance(existing, dict):
        raise ValueError("hooks.json root must be a JSON object")
    snippet = add or agy_hooks_snippet()
    added = 0
    for hook_name, spec in snippet.items():
        cur = existing.get(hook_name)
        if cur is None:
            existing[hook_name] = json.loads(json.dumps(spec))
            added += sum(len(v) for v in spec.values() if isinstance(v, list))
            continue
        if not isinstance(cur, dict):
            raise ValueError(f"hooks.json entry `{hook_name}` is not an object")
        for event, handlers in spec.items():
            if not isinstance(handlers, list):
                continue
            have = cur.get(event)
            if have is not None and not isinstance(have, list):
                raise ValueError(f"hooks.json `{hook_name}.{event}` is not a list")
            present = {
                h.get("command", "").strip()
                for h in (have or [])
                if isinstance(h, dict) and isinstance(h.get("command"), str)
            }
            for h in handlers:
                if h["command"] not in present:
                    cur.setdefault(event, []).append(dict(h))
                    added += 1
    return existing, added


# ── Antigravity workflow & setup diagnostics (`doctor` / `resume`) ───────────
def check_agy_installation() -> dict:
    """Inspect `~/.gemini/config` for GEMINI.md rules, 24 KB limit, `hooks.json`, `/baton-handoff` skill, and workflows."""
    cfg = agy_config_dir()
    gemini_md = cfg / "GEMINI.md"
    rules_installed = False
    gemini_md_bytes = 0
    if gemini_md.is_file():
        raw = gemini_md.read_bytes()
        gemini_md_bytes = len(raw)
        rules_installed = "<!-- baton:rules start -->" in raw.decode("utf-8", "replace")

    skill_md = cfg / "skills" / "baton-handoff" / "SKILL.md"
    skill_installed = skill_md.is_file()

    hooks_path = cfg / "hooks.json"
    hooks_installed: list[str] = []
    if hooks_path.is_file():
        try:
            data = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for _, spec in data.items():
                    if not isinstance(spec, dict) or spec.get("enabled") is False:
                        continue
                    for ev in ("SessionStart", "Stop", "PreInvocation", "PostInvocation"):
                        items = spec.get(ev)
                        if isinstance(items, list):
                            for h in items:
                                if isinstance(h, dict) and "baton brief hook" in str(h.get("command") or ""):
                                    hooks_installed.append(ev)
        except (OSError, ValueError):
            pass

    wf_dir = cfg / "workflows"
    saved_workflows: list[dict] = []
    if wf_dir.is_dir():
        for py in sorted(list(wf_dir.glob("*.py")) + list(wf_dir.glob("*/*.py"))):
            if py.name.startswith("_"):
                continue
            try:
                txt = py.read_text(encoding="utf-8")
            except OSError:
                continue
            m = re.search(r"# ── baton kit (v\S+)", txt)
            saved_workflows.append({
                "file": str(py),
                "name": py.name,
                "kit_version": m.group(1) if m else None,
                "has_barrier_wrappers": "def step_parallel" in txt,
            })

    required_hooks = ("SessionStart", "Stop")
    return {
        "config_dir": str(cfg),
        "rules_installed": rules_installed,
        "gemini_md_bytes": gemini_md_bytes,
        "gemini_md_under_24kb": gemini_md_bytes < MAX_RULE_BYTES,
        "skill_installed": skill_installed,
        "hooks_installed": sorted(set(hooks_installed)),
        "hooks_missing": [e for e in required_hooks if e not in hooks_installed],
        "saved_workflows": saved_workflows,
    }


def _diagnose_agy_causes(script_text: str, log_text: str, baton_run_id: str | None) -> list[str]:
    causes: list[str] = []
    low = log_text.lower()
    if "resource_exhausted" in low or "http 429" in low or "individual quota reached" in low:
        action = "resume with the same Args.runId" if baton_run_id else "inspect partial work before restarting"
        causes.append(f"quota-exhausted: wait for access to return, then {action}")
    if "without calling finish" in low or "did not call finish" in low:
        causes.append("missing-finish-call: a workflow agent exited without calling its `finish` tool")
    if "not a git repository" in low:
        causes.append("cwd-outside-git-repo: workflow command or branch workspace ran outside a git repository")
    if script_text and PY_START not in script_text:
        causes.append("no-baton-kit: Python workflow ran without the baton kit applied (`baton apply FILE.py`)")
    elif PY_START in script_text and not baton_run_id:
        causes.append("missing-args-runId: workflow has baton kit but was started without `Args={\"runId\": ...}`")
    return causes


def scan_agy_workflows(run_root: Path, limit: int = 30, cwd: str | None = None) -> list[dict]:
    """Scan Antigravity transcripts and task logs for `run_workflow` invocations and correlate with checkpoints."""
    records: list[dict] = []
    transcripts: list[Path] = []
    workspaces, depth_map = _conversation_workspaces()
    for app_dir in agy_app_dirs():
        brain = app_dir / "brain"
        if not brain.is_dir():
            continue
        for tp in brain.glob("*/.system_generated/logs/transcript.jsonl"):
            cid = tp.parent.parent.parent.name
            if depth_map.get(cid, 0) > 0:
                continue
            if cwd and workspaces.get(cid) and Path(workspaces[cid]).resolve() != Path(cwd).resolve():
                continue
            transcripts.append(tp)

    transcripts.sort(key=_mtime, reverse=True)
    for tp in transcripts[:limit]:
        cid = _session_id_from_transcript_path(tp)
        brain_conv = tp.parent.parent.parent
        pending: list[dict] = []
        conv_runs: list[dict] = []
        task_map: dict[str, dict] = {}
        try:
            with open(tp, "rb") as fh:
                for raw in fh:
                    if b"run_workflow" not in raw and b"task-" not in raw and not pending:
                        continue
                    try:
                        r = json.loads(raw.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    t = r.get("type")
                    if t == "PLANNER_RESPONSE":
                        pending = []
                        for tc in r.get("tool_calls") or []:
                            if not isinstance(tc, dict):
                                continue
                            if tc.get("name") != "run_workflow":
                                pending.append(None)  # placeholder so GENERIC step indices align with parallel tool_calls
                                continue
                            args = _decode_tool_args(tc.get("args"))
                            wf_args = args.get("Args")
                            if isinstance(wf_args, str):
                                try:
                                    wf_args = json.loads(wf_args)
                                except ValueError:
                                    wf_args = None
                            baton_id = str(wf_args["runId"]) if isinstance(wf_args, dict) and wf_args.get("runId") is not None else None
                            sp = args.get("ScriptPath") if isinstance(args.get("ScriptPath"), str) else None
                            inline_script = args.get("Script") if isinstance(args.get("Script"), str) else ""
                            script_txt = inline_script
                            if not script_txt and sp and Path(sp).is_file():
                                try:
                                    script_txt = Path(sp).read_text(encoding="utf-8")
                                except OSError:
                                    script_txt = ""
                            wf_name = _extract_py_workflow_name(script_txt, Path(sp) if sp else None) if (script_txt or sp) else "agy-workflow"
                            rec = {
                                "assistant": "agy",
                                "wfRunId": None,
                                "workflow": wf_name,
                                "status": "completed",
                                "interrupted": False,
                                "session": cid,
                                "timestamp": r.get("created_at"),
                                "scriptPath": sp,
                                "batonRunId": baton_id,
                                "checkpoints": 0,
                                "runDir": None,
                                "error": None,
                                "logs": [],
                                "journal": None,
                                "_script": script_txt,
                                "_task_log": "",
                            }
                            if r.get("status") == "ERROR":
                                rec["status"] = "failed"
                                rec["error"] = r.get("error")
                            conv_runs.append(rec)
                            pending.append(rec)
                    elif t == "GENERIC" and pending:
                        rec = pending.pop(0)
                        if rec is None:
                            continue
                        content = str(r.get("content") or "")
                        m = _TASK_ID_RE.search(content)
                        m_log = _TASK_LOG_RE.search(content)
                        if m:
                            rec["wfRunId"] = m.group(1)
                            task_map[m.group(1)] = rec
                            rec["status"] = "running"
                        elif r.get("status") == "ERROR" or "Encountered error" in content:
                            rec["status"] = "failed"
                            rec["error"] = r.get("error") or content[:300]
                        if m_log and Path(m_log.group(1)).is_file():
                            try:
                                rec["_task_log"] = Path(m_log.group(1)).read_text(encoding="utf-8", errors="replace")
                            except OSError:
                                pass
                    elif t == "SYSTEM_MESSAGE" and task_map:
                        content = str(r.get("content") or "")
                        for tid, rec in list(task_map.items()):
                            if tid in content and "finished with result" in content:
                                if "Workflow failed" in content or "Traceback" in content or "Encountered error" in content:
                                    rec["status"] = "failed"
                                else:
                                    rec["status"] = "completed"
                                if not rec["_task_log"]:
                                    tname = tid.split("/")[-1]
                                    lp = brain_conv / ".system_generated" / "tasks" / f"{tname}.log"
                                    if lp.is_file():
                                        try:
                                            rec["_task_log"] = lp.read_text(encoding="utf-8", errors="replace")
                                        except OSError:
                                            pass
        except OSError:
            continue

        for rec in conv_runs:
            if rec["wfRunId"] and not rec["_task_log"]:
                tname = rec["wfRunId"].split("/")[-1]
                lp = brain_conv / ".system_generated" / "tasks" / f"{tname}.log"
                if lp.is_file():
                    try:
                        rec["_task_log"] = lp.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        pass

            log_txt = rec.pop("_task_log", "")
            script_txt = rec.pop("_script", "")
            if log_txt:
                rec["logs"] = log_txt.splitlines()[-20:]
                if ("RESOURCE_EXHAUSTED" in log_txt or "HTTP 429" in log_txt or "error (" in log_txt) and rec["status"] == "completed":
                    # Partial failure logged inside workflow agents (e.g. quota hit mid-batch)
                    if "RESOURCE_EXHAUSTED" in log_txt or "HTTP 429" in log_txt:
                        rec["status"] = "partial-failure"

            if rec["status"] == "running" and (_mtime(tp) < (_dt.datetime.now(_dt.timezone.utc).timestamp() - 600)):
                # Stale running task in an old idle transcript was interrupted when agy exited/hit quota
                rec["status"] = "stopped"

            if rec["batonRunId"]:
                safe_id = re.sub(r"[^A-Za-z0-9._-]", "-", rec["batonRunId"])
                safe_name = re.sub(r"[^A-Za-z0-9._-]", "-", rec["workflow"])
                rdir = run_root / safe_name / safe_id
                rec["runDir"] = str(rdir)
                if rdir.is_dir() and safe_id not in (".", "..") and safe_name not in (".", ".."):
                    try:
                        state = json.loads((rdir / "_run.json").read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        state = {}
                    if (isinstance(state, dict) and state.get("assistant") == "agy"
                            and state.get("workflow") == safe_name and state.get("runId") == safe_id
                            and state.get("status") == "completed"):
                        rec["status"] = "completed"
                    rec["checkpoints"] = len([f for f in rdir.glob("*.json") if not f.name.startswith("_")])

            rec["causes"] = _diagnose_agy_causes(script_txt, log_txt + "\n" + str(rec.get("error") or ""), rec["batonRunId"])
            rec["interrupted"] = rec["status"] in ("failed", "stopped", "partial-failure", "error")
            records.append(rec)
            if len(records) >= limit:
                return records
    return records
