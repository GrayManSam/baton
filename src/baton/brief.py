"""Handoff briefs: a short Markdown note a fresh session reads instead of the old transcript.

Three parts:
  snap   mechanical facts parsed from the Claude Code, Codex or Antigravity (`agy`) transcript plus git (no model tokens)
  write  model-written sections from stdin, merged with the newest snap, capped and stored
  show   print the brief for the nearest project (also used by the SessionStart hook)

Paths: briefs live under $BATON_STATE/briefs/<project-key>/ (default
$XDG_STATE_HOME/baton or ~/.local/state/baton). Transcripts are found under
$CLAUDE_CONFIG_DIR/projects (Claude Code) or ~/.gemini/<appDataDir>/brain (Antigravity).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import agy, codex_sessions, orgs

SNAP_VERSION = 1
DEFAULT_MAX_BYTES = 8192
MAX_AGE_HOURS = 24
MODEL_SECTIONS = ["Goal", "State", "Decisions", "Open tasks", "Don't redo"]
SNAP_SECTIONS = ["Runs", "Artifacts", "Files", "Repo"]
LAST_SECTIONS = ["Owner said"]
MAX_DECISIONS = 10
HEADER_RE = re.compile(r"^<!-- baton:brief v1 session=(\S*) written=(\S+) -->\n?")
EDIT_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
TASK_TOOLS = ("TodoWrite", "TaskCreate", "TaskUpdate")
# Artifact publishing tools (any MCP server name): the tool name ends with one of these.
ARTIFACT_TOOLS = ("__publish_version", "__publish_files", "__edit_version")
_SLUG = re.compile(r'"slug"\s*:\s*"([0-9a-fA-F-]{36})"')
_TITLE = re.compile(r'"title"\s*:\s*"([^"]{1,200})"')
# Only lines with a tool call, a wanted tool result or a compact boundary are decoded.
# Everything else is skipped by substring, which keeps a Stop hook on a large transcript cheap.
_RESULT_ID = re.compile(rb'"tool_use_id"\s*:\s*"([^"]+)"')
TAIL_BYTES = 512 * 1024

_SECRETS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
]
_KEYVAL = re.compile(r"\b([A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)[A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|\S+)", re.I)


# ── paths ────────────────────────────────────────────────────────────────────
def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def state_dir() -> Path:
    env = os.environ.get("BATON_STATE")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "baton"


def briefs_dir() -> Path:
    return state_dir() / "briefs"


def slug(path: str | os.PathLike) -> str:
    """Same rule as Claude Code's projects folder: every character outside [A-Za-z0-9] becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _git(cwd: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def project_root(cwd: str) -> str:
    """The git toplevel of cwd, else cwd itself."""
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if top:
        return top
    p = Path(cwd)
    return str(p.resolve()) if p.exists() else str(p)


def project_key(cwd: str) -> str:
    return slug(project_root(cwd))


def now_utc() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)


def atomic_write(path: Path, text: str) -> None:
    """Write text to path via a sibling tmp file and rename, so readers never see half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ── redaction ────────────────────────────────────────────────────────────────
def redact(s: str) -> str:
    for rx in _SECRETS:
        s = rx.sub("[redacted]", s)
    return _KEYVAL.sub(lambda m: f"{m.group(1)}=[redacted]", s)


def _redact_all(v):
    if isinstance(v, str):
        return redact(v)
    if isinstance(v, list):
        return [_redact_all(x) for x in v]
    if isinstance(v, dict):
        return {k: _redact_all(x) for k, x in v.items()}
    return v


# ── transcript discovery ─────────────────────────────────────────────────────
def find_transcript(session: str | None = None, cwd: str | None = None, assistant: str = "auto") -> Path | None:
    claude_hit: Path | None = None
    agy_hit: Path | None = None

    if assistant in ("auto", "claude"):
        projects = claude_dir() / "projects"
        if session:
            hits = sorted(projects.glob(f"*/{glob_escape(session)}.jsonl"), key=_mtime, reverse=True)
            claude_hit = hits[0] if hits else None
        elif cwd:
            d = projects / slug(cwd)
            hits = sorted(d.glob("*.jsonl"), key=_mtime, reverse=True) if d.is_dir() else []
            if hits:
                claude_hit = hits[0]

    if assistant in ("auto", "agy"):
        agy_hit = agy.find_agy_transcript(session, cwd)

    codex_hit = codex_sessions.find(session, cwd) if assistant in ("auto", "codex") else None
    gemini_hit = None
    if assistant in ("auto", "gemini"):
        from . import gemini_sessions
        gemini_hit = gemini_sessions.find(session, cwd)
    return max(filter(None, (claude_hit, agy_hit, codex_hit, gemini_hit)), key=_mtime, default=None)


def glob_escape(s: str) -> str:
    return re.sub(r"([*?\[\]])", r"[\1]", s)


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


# ── snapshot ─────────────────────────────────────────────────────────────────
def _args_run_id(a) -> str | None:
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            return None
    if isinstance(a, dict) and a.get("runId") is not None:
        return str(a["runId"])
    return None


_META_NAME = re.compile(r"export const meta\s*=\s*\{[^}]*?\bname:\s*(['\"`])(.+?)\1", re.S)


def parse_transcript(path: Path) -> dict:
    """Return the mechanical facts in one transcript (Claude Code, Codex or Antigravity). Unknown record types are ignored."""
    if codex_sessions.metadata(path):
        facts = codex_sessions.parse(path)
        facts["runs"] = codex_sessions.session_runs(facts["session"], facts["cwd"])
        return facts
    if agy.is_agy_transcript(path):
        return agy.parse_agy_transcript(path)
    from . import gemini_sessions
    if gemini_sessions.is_transcript(path):
        facts = gemini_sessions.parse(path)
        facts["runs"] = codex_sessions.session_runs(facts["session"], facts["cwd"], "gemini")
        return facts
    files: list[str] = []
    runs: dict[str, dict] = {}  # tool_use id -> run
    run_order: list[str] = []
    todo_list: list[dict] | None = None
    tasks: dict[str, dict] = {}
    pending_tasks: dict[str, str] = {}  # TaskCreate tool_use id -> subject
    arts: dict[str, dict] = {}  # artifact tool_use id -> {slug, title, at}
    compactions = 0
    last_ctx: int | None = None
    session = cwd = None

    def touch(p):
        if isinstance(p, str) and p:
            if p in files:
                files.remove(p)
            files.append(p)

    with open(path, "rb") as f:
        for raw in f:
            if b'"tool_use"' not in raw and b'"compact_boundary"' not in raw:
                if b'"tool_result"' not in raw:
                    continue
                # Results are large and many: decode only those we are waiting on.
                ids = _RESULT_ID.findall(raw)
                if not any(i.decode("ascii", "replace") in runs or i.decode("ascii", "replace") in pending_tasks
                           or i.decode("ascii", "replace") in arts for i in ids):
                    continue
            try:
                r = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            if r.get("isSidechain"):
                continue
            session = r.get("sessionId") or session
            cwd = r.get("cwd") or cwd
            t = r.get("type")
            if t == "system" and r.get("subtype") == "compact_boundary":
                compactions += 1
                post = (r.get("compactMetadata") or {}).get("postTokens")
                last_ctx = post if isinstance(post, int) else last_ctx
                continue
            content = (r.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for b in content:
                if not isinstance(b, dict):
                    continue
                if t == "assistant" and b.get("type") == "tool_use":
                    name, inp, tid = b.get("name"), b.get("input") or {}, b.get("id") or ""
                    if not isinstance(inp, dict):
                        continue
                    if name in EDIT_TOOLS:
                        touch(inp.get(EDIT_TOOLS[name]))
                    elif isinstance(name, str) and name.endswith(ARTIFACT_TOOLS):
                        arts[tid] = {"slug": inp.get("slug") if isinstance(inp.get("slug"), str) else None,
                                     "title": inp.get("title") if isinstance(inp.get("title"), str) else None,
                                     "at": r.get("timestamp") if isinstance(r.get("timestamp"), str) else None}
                    elif name == "Workflow":
                        run = {"workflow": None, "runId": _args_run_id(inp.get("args")),
                               "scriptPath": inp.get("scriptPath") if isinstance(inp.get("scriptPath"), str) else None,
                               "wfRunId": inp.get("resumeFromRunId") if isinstance(inp.get("resumeFromRunId"), str) else None}
                        m = _META_NAME.search(inp.get("script") or "") if isinstance(inp.get("script"), str) else None
                        if m:
                            run["workflow"] = m.group(2)
                        elif run["scriptPath"]:
                            run["workflow"] = Path(run["scriptPath"]).stem
                        runs[tid] = run
                        run_order.append(tid)
                    elif name == "TodoWrite":
                        todos = inp.get("todos")
                        if isinstance(todos, list):
                            todo_list = [{"text": str(x.get("content") or x.get("subject") or ""), "status": str(x.get("status") or "pending")}
                                         for x in todos if isinstance(x, dict)]
                    elif name == "TaskCreate":
                        pending_tasks[tid] = str(inp.get("subject") or inp.get("description") or "")
                    elif name == "TaskUpdate":
                        k = str(inp.get("taskId") or "")
                        if k in tasks:
                            if inp.get("status"):
                                tasks[k]["status"] = str(inp["status"])
                            if inp.get("subject"):
                                tasks[k]["text"] = str(inp["subject"])
                elif t == "user" and b.get("type") == "tool_result":
                    tid = b.get("tool_use_id")
                    res = r.get("toolUseResult")
                    if tid in runs and isinstance(res, dict):
                        run = runs[tid]
                        if isinstance(res.get("workflowName"), str):
                            run["workflow"] = res["workflowName"]
                        if isinstance(res.get("scriptPath"), str) and not run["scriptPath"]:
                            run["scriptPath"] = res["scriptPath"]
                        if isinstance(res.get("runId"), str):
                            run["wfRunId"] = res["runId"]
                    elif tid in arts:
                        text = b.get("content") if isinstance(b.get("content"), str) else json.dumps(b.get("content"))
                        text = (json.dumps(res) if isinstance(res, (dict, list)) else "") + (text or "")
                        m = _SLUG.search(text)
                        if m and not arts[tid]["slug"]:
                            arts[tid]["slug"] = m.group(1).lower()
                        m = _TITLE.search(text)
                        if m and not arts[tid]["title"]:
                            arts[tid]["title"] = m.group(1)
                    elif tid in pending_tasks:
                        subject = pending_tasks.pop(tid)
                        k = None
                        if isinstance(res, dict) and isinstance(res.get("task"), dict):
                            k = res["task"].get("id")
                        if k is None:
                            text = b.get("content") if isinstance(b.get("content"), str) else json.dumps(b.get("content"))
                            m = re.search(r"Task #(\w+)", text or "")
                            k = m.group(1) if m else None
                        if k is not None:
                            tasks[str(k)] = {"text": subject, "status": "pending"}

    tail_ctx = _tail_context(path)
    if tail_ctx is not None:
        last_ctx = tail_ctx
    seen, out_runs = set(), []
    for tid in reversed(run_order):
        run = runs[tid]
        k = (run["workflow"], run["runId"], run["scriptPath"])
        if k in seen:
            continue
        seen.add(k)
        out_runs.append(run)
    out_runs.reverse()
    todos = list(todo_list or []) + [v for v in tasks.values() if v["status"] != "deleted"]
    artifacts: dict[str, dict] = {}  # slug -> newest publish; a later title replaces an earlier one
    for a in arts.values():
        if not a["slug"]:
            continue
        old = artifacts.get(a["slug"], {})
        artifacts[a["slug"]] = {"slug": a["slug"], "title": a["title"] or old.get("title"), "at": a["at"] or old.get("at")}
    return {"session": session, "cwd": cwd, "files_edited": files, "runs": out_runs, "todos": todos,
            "artifacts": list(artifacts.values()), "context_tokens": last_ctx, "compactions": compactions}


def _tail_context(path: Path) -> int | None:
    """Context size at the newest main-thread usage record or compact boundary in the file's tail."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - TAIL_BYTES))
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return None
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
            post = (r.get("compactMetadata") or {}).get("postTokens")
            return post if isinstance(post, int) else None
        u = (r.get("message") or {}).get("usage") if r.get("type") == "assistant" else None
        if isinstance(u, dict):
            n = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            if n:  # synthetic messages (errors, notices) carry all-zero usage
                return n
    return None


def git_facts(cwd: str) -> dict:
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    head = _git(cwd, "rev-parse", "--short", "HEAD")
    status = _git(cwd, "status", "--porcelain")
    return {"branch": branch, "head": head, "dirty": None if status is None else len([x for x in status.splitlines() if x.strip()])}


def snapshot(transcript: Path, cwd: str | None = None, now: _dt.datetime | None = None) -> dict:
    facts = parse_transcript(transcript)
    cwd = cwd or facts["cwd"] or os.getcwd()
    g = git_facts(cwd) if Path(cwd).is_dir() else {"branch": None, "head": None, "dirty": None}
    snap = {
        "v": SNAP_VERSION,
        "session": facts["session"] or transcript.stem,
        "project_key": project_key(cwd),
        "cwd": cwd,
        "branch": g["branch"],
        "head": g["head"],
        "dirty": g["dirty"],
        "files_edited": facts["files_edited"],
        "runs": facts["runs"],
        "todos": facts["todos"],
        "artifacts": [dict(a, org=orgs.org_at(state_dir(), facts["session"] or transcript.stem, a.get("at")))
                      for a in facts.get("artifacts") or []],
        "org": orgs.current_org(),
        "context_tokens": facts["context_tokens"],
        "compactions": facts["compactions"],
        "generated_at": (now or now_utc()).isoformat(),
    }
    return _redact_all(snap)


def write_snap(snap: dict) -> Path:
    p = briefs_dir() / snap["project_key"] / f"{slug(snap['session'])}.snap.json"
    atomic_write(p, json.dumps(snap, indent=2) + "\n")
    return p


def latest_snap(key_dir: Path) -> dict | None:
    for p in sorted(key_dir.glob("*.snap.json"), key=_mtime, reverse=True):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return None


# ── brief text ───────────────────────────────────────────────────────────────
def split_sections(md: str) -> tuple[str, list[tuple[str, str]]]:
    """Split Markdown at '## ' headings. Returns (text before the first heading, [(title, body)])."""
    pre, out, cur, buf = [], [], None, []
    for line in md.splitlines():
        if line.startswith("## "):
            if cur is not None:
                out.append((cur, "\n".join(buf).strip("\n")))
            cur, buf = line[3:].strip(), []
        elif line.startswith("# ") and cur is None and not out:
            continue  # a title line from the model; we write our own
        elif cur is None:
            pre.append(line)
        else:
            buf.append(line)
    if cur is not None:
        out.append((cur, "\n".join(buf).strip("\n")))
    return "\n".join(pre).strip("\n"), out


def _canon(title: str) -> str:
    t = re.sub(r"\s*\(.*\)$", "", title).strip().lower().replace("’", "'")
    for name in MODEL_SECTIONS + SNAP_SECTIONS + LAST_SECTIONS:
        if t == name.lower():
            return name
    return title.strip()


def snap_sections(snap: dict | None, brief_path_hint: str = "") -> dict[str, str]:
    if not snap:
        return {}
    runs = []
    for r in snap.get("runs") or []:
        line = f"- {r.get('workflow') or '?'} runId={r.get('runId') or '(none)'}"
        if r.get("wfRunId"):
            line += f" wfRunId={r['wfRunId']}"
        if r.get("scriptPath"):
            line += f" scriptPath={r['scriptPath']}"
        if r.get("runId") and r.get("workflow"):
            line += f" -- resume: `baton runs {r['workflow']} {r['runId']} --resume-hint`"
        runs.append(line)
    files = [f"- {p}" for p in reversed(snap.get("files_edited") or [])]
    dirty = snap.get("dirty")
    repo = [f"- cwd: {snap.get('cwd')}",
            f"- branch: {snap.get('branch') or '(none)'} at {snap.get('head') or '(none)'}, "
            f"{'unknown' if dirty is None else dirty} dirty file(s)",
            f"- context at snapshot: {snap.get('context_tokens') if snap.get('context_tokens') is not None else 'unknown'} tokens, "
            f"{snap.get('compactions', 0)} compaction(s)"]
    arts = []
    for a in snap.get("artifacts") or []:
        line = f"- {a.get('title') or '(untitled)'} slug={a.get('slug')}"
        line += f" org={a['org']}" if a.get("org") else " org=unknown"
        arts.append(line)
    if arts:
        arts.append("- Artifacts belong to the organization that published them: edit one from an account in that "
                    "organization, or republish it from files.")
    if snap.get("org"):
        repo.append(f"- organization at snapshot: {snap['org']}")
    out = {"Runs": "\n".join(runs) or "- none"}
    if arts:
        out["Artifacts"] = "\n".join(arts)
    out.update({"Files": "\n".join(files) or "- none", "Repo": "\n".join(repo)})
    return out


def compose(sections_md: str, snap: dict | None, session: str, project: str, now: _dt.datetime,
            slot: str | None = None) -> tuple[str, list[str]]:
    """Return (brief text, decisions that overflowed into the archive)."""
    pre, parts = split_sections(sections_md)
    model: dict[str, str] = {}
    extra: list[tuple[str, str]] = []
    for title, body in parts:
        c = _canon(title)
        if c in SNAP_SECTIONS:
            continue  # the snapshot owns these
        if c in MODEL_SECTIONS or c in LAST_SECTIONS:
            model[c] = (model[c] + "\n" + body).strip("\n") if c in model else body
        else:
            extra.append((title, body))
    overflow: list[str] = []
    if "Decisions" in model:
        bullets = [x for x in model["Decisions"].splitlines() if x.strip()]
        if sum(1 for x in bullets if x.lstrip().startswith(("- ", "* "))) > MAX_DECISIONS:
            keep, n = [], 0
            for x in bullets:
                if x.lstrip().startswith(("- ", "* ")):
                    n += 1
                (keep if n <= MAX_DECISIONS else overflow).append(x)
            model["Decisions"] = "\n".join(keep)
    title = f"# Handoff: {project} — {now.astimezone().strftime('%Y-%m-%d %H:%M')} — from session {session[:8]}"
    if slot:
        title += f" (slot {slot})"
    out = [f"<!-- baton:brief v1 session={session} written={now.isoformat()} -->", title, ""]
    if pre:
        out += [pre, ""]
    for name in MODEL_SECTIONS:
        if model.get(name):
            out += [f"## {name}", model[name], ""]
    for name, body in extra:
        out += [f"## {name}", body, ""]
    for name, body in snap_sections(snap).items():
        out += [f"## {name}", body, ""]
    if model.get("Owner said"):
        out += ["## Owner said", model["Owner said"], ""]
    return redact("\n".join(out).rstrip("\n") + "\n"), overflow


def cap(text: str, max_bytes: int) -> tuple[str, int]:
    """Cut text to at most max_bytes UTF-8 bytes at a line boundary. Returns (text, bytes dropped)."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, 0
    marker = "\n[baton: brief truncated at {} bytes; {} bytes dropped]\n"
    room = max(0, max_bytes - len(marker.format(max_bytes, len(raw)).encode("utf-8")))
    cut = raw[:room].decode("utf-8", "ignore")
    if "\n" in cut:
        cut = cut[: cut.rindex("\n")]
    dropped = len(raw) - len(cut.encode("utf-8"))
    return cut + marker.format(max_bytes, dropped), dropped


def find_brief(cwd: str) -> Path | None:
    """latest.md for the nearest ancestor of cwd (starting at cwd itself) that has one."""
    root = briefs_dir()
    p = Path(cwd).resolve() if Path(cwd).exists() else Path(cwd)
    for d in [p, *p.parents]:
        f = root / slug(d) / "latest.md"
        if f.is_file():
            return f
    return None


def read_brief(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    m = HEADER_RE.match(text)
    written = None
    if m:
        try:
            written = _dt.datetime.fromisoformat(m.group(2))
        except ValueError:
            written = None
    if written is None:
        written = _dt.datetime.fromtimestamp(path.stat().st_mtime, _dt.timezone.utc)
    return {"path": str(path), "session": m.group(1) if m else "", "written": written,
            "body": text[m.end():] if m else text, "text": text}


def as_prompt(body: str) -> str:
    return ("A previous session left this handoff brief (written by baton). Use it as your starting context. "
            "Files and runs it names may have changed since: check before acting.\n\n" + body.strip() + "\n")


# ── commands ─────────────────────────────────────────────────────────────────
def cmd_snap(ns) -> int:
    assistant = getattr(ns, "assistant", "auto") or "auto"
    env_session = None
    if not ns.transcript:
        if assistant == "agy":
            env_session = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        elif assistant == "gemini":
            env_session = os.environ.get("GEMINI_SESSION_ID")
        elif assistant == "codex":
            env_session = os.environ.get("CODEX_THREAD_ID")
        elif assistant == "claude":
            env_session = os.environ.get("CLAUDE_CODE_SESSION_ID")
        else:
            env_session = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or os.environ.get("GEMINI_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    session = ns.session or env_session
    t = Path(ns.transcript) if ns.transcript else find_transcript(session, ns.cwd or os.getcwd(), assistant=assistant)
    if not t or not t.is_file():
        print("baton: no transcript found (give --transcript PATH or --session ID)", file=sys.stderr)
        return 1
    snap = snapshot(t, ns.cwd)
    p = write_snap(snap)
    if ns.json:
        print(json.dumps(snap, indent=2))
    else:
        print(p)
    return 0


def cmd_write(ns) -> int:
    cwd = ns.cwd or os.getcwd()
    key = project_key(cwd)
    kdir = briefs_dir() / key
    snap = latest_snap(kdir)
    session = (
        (snap or {}).get("session")
        or os.environ.get("CLAUDE_CODE_SESSION_ID")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or os.environ.get("GEMINI_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
        or "unknown"
    )
    now = now_utc()
    text, overflow = compose(sys.stdin.read(), snap, session, Path(project_root(cwd)).name, now,
                             os.environ.get("BATON_SLOT"))
    text, dropped = cap(text, ns.max_bytes)
    latest = kdir / "latest.md"
    if latest.is_file():
        old = latest.read_text(encoding="utf-8")
        atomic_write(kdir / "archive" / f"{now.strftime('%Y%m%dT%H%M%SZ')}.md", old)
    if overflow:
        arch = kdir / "archive.md"
        prev = arch.read_text(encoding="utf-8") if arch.is_file() else ""
        atomic_write(arch, prev + f"\n## Decisions moved out on {now.isoformat()}\n" + "\n".join(overflow) + "\n")
    atomic_write(latest, text)
    size = len(text.encode("utf-8"))
    print(f"{latest} ({size} bytes)")
    if dropped:
        print(f"baton: brief was over {ns.max_bytes} bytes; {dropped} bytes were cut. Shorten it and write again.", file=sys.stderr)
    return 0


def cmd_show(ns) -> int:
    p = find_brief(ns.cwd or os.getcwd())
    if not p:
        print("no brief for this folder or its parents", file=sys.stderr)
        return 1
    b = read_brief(p)
    if ns.format == "md":
        print(b["body"].rstrip("\n"))
    elif ns.format == "prompt":
        print(as_prompt(b["body"]), end="")
    else:
        age = (now_utc() - b["written"]).total_seconds()
        snap = latest_snap(p.parent)
        print(json.dumps({"path": b["path"], "session": b["session"], "written": b["written"].isoformat(),
                          "age_s": int(age), "text": b["body"], "snapshot": snap}, indent=2))
    return 0


def _is_agy_hook_payload(data: dict, assistant: str) -> bool:
    if assistant == "agy":
        return True
    if assistant != "auto":
        return False
    return any(k in data for k in ("conversationId", "workspacePaths", "hookEventName", "transcriptPath", "artifactDirectoryPath", "invocationNum", "terminationReason"))


def _agy_cwd_from_payload(data: dict) -> str:
    if isinstance(data.get("cwd"), str) and data["cwd"]:
        return data["cwd"]
    wps = data.get("workspacePaths")
    if isinstance(wps, list) and wps and isinstance(wps[0], str) and wps[0]:
        return wps[0]
    return os.getcwd()


def _hook_agy(event: str, data: dict, max_age_hours: float) -> str:
    """Antigravity strict protojson hook handler. Always returns valid protojson for the event."""
    cwd = _agy_cwd_from_payload(data)
    if not isinstance(cwd, str):
        return "{}"
    session = str(data.get("conversationId") or "")
    if data.get("rootConversationId") and data["rootConversationId"] != session:
        return "{}"

    if event == "session-start":
        p = find_brief(cwd)
        if not p:
            return "{}"
        b = read_brief(p)
        if session and b["session"] == session:
            return "{}"
        if (now_utc() - b["written"]).total_seconds() > max_age_hours * 3600:
            return "{}"
        return json.dumps({
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": as_prompt(b["body"]),
                    }
                }
            ]
        })

    if event == "pre-invocation":
        # Debounce strictly to invocationNum == 0 and record state in artifactDirectoryPath/scratch/.baton_hook_state.json
        if int(data.get("invocationNum") or 0) != 0:
            return "{}"
        p = find_brief(cwd)
        if not p:
            return "{}"
        b = read_brief(p)
        if session and b["session"] == session:
            return "{}"
        if (now_utc() - b["written"]).total_seconds() > max_age_hours * 3600:
            return "{}"
        art_dir = data.get("artifactDirectoryPath")
        stamp = b["written"].isoformat()
        if isinstance(art_dir, str) and art_dir:
            state_file = Path(art_dir) / "scratch" / ".baton_hook_state.json"
            seen: dict = {}
            if state_file.is_file():
                try:
                    seen = json.loads(state_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    seen = {}
            if isinstance(seen, dict) and seen.get(session) == stamp:
                return "{}"
            if isinstance(seen, dict) and session:
                seen[session] = stamp
                try:
                    atomic_write(state_file, json.dumps(seen))
                except OSError:
                    pass
        return json.dumps({
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": as_prompt(b["body"]),
                    }
                }
            ],
            "terminationBehavior": "",
        })

    if event in ("stop", "pre-compact", "post-compact"):
        tp = data.get("transcriptPath")
        t = Path(tp).expanduser() if isinstance(tp, str) and tp else find_transcript(session or None, cwd, assistant="agy")
        if t and t.is_file():
            write_snap(snapshot(t, cwd))
        return "{}"

    return "{}"


def _hook(event: str, data: dict, max_age_hours: float, assistant: str = "auto") -> str | None:
    if assistant == "gemini" and os.environ.get("BATON_GEMINI_WORKER") == "1":
        return "{}"
    if assistant == "codex" and os.environ.get("BATON_CODEX_WORKER") == "1":
        return None
    if _is_agy_hook_payload(data, assistant):
        return _hook_agy(event, data, max_age_hours)
    cwd = data.get("cwd") or os.getcwd()
    if not isinstance(cwd, str):
        return None
    session = data.get("session_id") or ""
    if event == "prompt" and assistant not in ("auto", "claude"):
        return None
    if event in ("session-start", "stop", "prompt") and assistant in ("auto", "claude"):
        # Organizations are a Claude account concept: Codex and Gemini sessions are not logged.
        prev, changed = orgs.observe(state_dir(), session, orgs.current_org(), now_utc())
        if event == "prompt":
            return _prompt_notice(session, cwd, prev, changed)
    if event == "session-start":
        if data.get("source") not in (("startup", "clear", "resume") if assistant == "gemini" else ("startup", "clear")):
            return None
        p = find_brief(cwd)
        if not p:
            return None
        b = read_brief(p)
        if session and b["session"] == session:
            return None
        if (now_utc() - b["written"]).total_seconds() > max_age_hours * 3600:
            return None
        if assistant == "gemini":
            return json.dumps({"hookSpecificOutput": {"additionalContext": as_prompt(b["body"])}})
        return json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": as_prompt(b["body"])}})
    if event in ("stop", "pre-compact", "post-compact"):
        tp = data.get("transcript_path")
        t = Path(tp).expanduser() if tp else None
        if t is None or not t.is_file():
            host = assistant if assistant in ("codex", "gemini") else "claude"
            t = find_transcript(session or None, cwd, assistant=host)
        if t and t.is_file():
            write_snap(snapshot(t, cwd))
        return None
    return None


def _prompt_notice(session: str, cwd: str, prev: str | None, changed: bool) -> str | None:
    """UserPromptSubmit: tell the session once when its account moved to another organization."""
    org = orgs.current_org()
    if not (changed and prev and org and orgs.take_notice(state_dir(), session, org)):
        return None
    snap = latest_snap(briefs_dir() / project_key(cwd))
    ctx = snap.get("context_tokens") if snap and snap.get("session") == session else None
    p = find_brief(cwd)
    age = (now_utc() - read_brief(p)["written"]).total_seconds() / 3600 if p else None
    text = orgs.switch_notice(prev, org, ctx, age)
    return json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}})


def cmd_hook(ns) -> int:
    """Hook entry point. Never fails and never prints anything except a valid hook answer."""
    assistant = getattr(ns, "assistant", "auto") or "auto"
    try:
        data = json.loads(sys.stdin.read() or "null")
        if not isinstance(data, dict):
            if assistant in ("agy", "gemini"):
                sys.stdout.write("{}\n")
            return 0
        out = _hook(ns.event, data, ns.max_age_hours, assistant=assistant)
        if assistant == "gemini" and not out:
            out = "{}"
        if out:
            sys.stdout.write(out + "\n")
    except BaseException:  # noqa: BLE001 - a hook must never block a session
        if assistant in ("agy", "gemini"):
            with suppress_io_error():
                sys.stdout.write("{}\n")
    return 0


class suppress_io_error:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return True


def add_parser(sub) -> None:
    b = sub.add_parser("brief", help="handoff briefs: snap, write, show, hook")
    bs = b.add_subparsers(dest="brief_cmd", required=True)
    s = bs.add_parser("snap", help="snapshot mechanical facts from a transcript and git")
    s.add_argument("--transcript")
    s.add_argument("--session")
    s.add_argument("--cwd")
    s.add_argument("--assistant", choices=["auto", "claude", "agy", "gemini", "codex"], default="auto", help="which assistant's transcript store to search")
    s.add_argument("--json", action="store_true", help="print the snapshot")
    s.set_defaults(fn=cmd_snap)
    w = bs.add_parser("write", help="merge sections from stdin with the newest snapshot into latest.md")
    w.add_argument("--cwd")
    w.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    w.set_defaults(fn=cmd_write)
    sh = bs.add_parser("show", help="print the brief for this folder (nearest ancestor)")
    sh.add_argument("--cwd")
    sh.add_argument("--format", choices=["md", "prompt", "json"], default="md")
    sh.set_defaults(fn=cmd_show)
    h = bs.add_parser("hook", help="Claude Code, Codex or Antigravity hook entry point; reads hook JSON on stdin")
    h.add_argument("event", choices=["session-start", "stop", "prompt", "pre-compact", "post-compact", "pre-invocation"])
    h.add_argument("--assistant", choices=["auto", "claude", "agy", "gemini", "codex"], default="auto", help="hook protocol (auto-detected from payload keys)")
    h.add_argument("--max-age-hours", type=float, default=MAX_AGE_HOURS)
    h.set_defaults(fn=cmd_hook)
