"""`baton lint FILE.js... [--json]`: catch durable-workflow anti-patterns before running."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

START = "// ── baton kit v"
END = "// ── end baton kit"

_RAW_AGENT = re.compile(r"(?<![\w.$])agent\s*\(")
_RAW_PARALLEL = re.compile(r"(?<![\w.$])parallel\s*\(")
_RAW_PIPELINE = re.compile(r"(?<![\w.$])pipeline\s*\(")
_STEP_CALL = re.compile(r"(?<![\w.$])step\s*\(")
_JSON_STRINGIFY = re.compile(r"\$\{\s*JSON\.stringify\s*\(")
_SCRATCHPAD_WT = re.compile(r"/tmp/claude-[^`'\"\s]*scratchpad")
_ISOLATION_WT = re.compile(r"\bisolation\s*:\s*['\"]worktree['\"]")
_RUN_ID_READ = re.compile(r"\bargs\s*(?:\.\s*runId|\?\.\s*runId|&&\s*args\.runId|\[\s*['\"]runId['\"]\s*\])")


def _strip_comments(src: str) -> str:
    """Blank out // line comments and /* block comments */ while preserving line numbers."""
    out: list[str] = []
    i, n = 0, len(src)
    in_str: str | None = None
    while i < n:
        ch = src[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n and not (src[i] == "*" and i + 1 < n and src[i + 1] == "/"):
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            if i + 1 < n:
                out.append("  ")
                i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_kit(src: str) -> tuple[bool, str, int]:
    """Return (has_kit, body_after_kit, line_offset_of_body)."""
    if START in src and END in src:
        end_idx = src.index(END)
        nl = src.find("\n", end_idx)
        cut = nl + 1 if nl != -1 else len(src)
        line_offset = src[:cut].count("\n")
        return True, src[cut:], line_offset
    return False, src, 0


def _line_of(text: str, pos: int, offset: int) -> int:
    return offset + text[:pos].count("\n") + 1


def _extract_call_args(text: str, open_paren: int) -> str:
    """Return substring inside matching parentheses starting at open_paren."""
    depth = 0
    in_str: str | None = None
    i, n = open_paren, len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_paren + 1 : i]
        i += 1
    return text[open_paren + 1 :]


def _split_top_args(arg_str: str) -> list[str]:
    """Split top-level comma-separated arguments inside a call."""
    parts: list[str] = []
    cur: list[str] = []
    depth_p = depth_b = depth_c = 0
    in_str: str | None = None
    i, n = 0, len(arg_str)
    while i < n:
        ch = arg_str[i]
        if in_str:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(arg_str[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "(":
            depth_p += 1
        elif ch == ")":
            depth_p = max(0, depth_p - 1)
        elif ch == "[":
            depth_b += 1
        elif ch == "]":
            depth_b = max(0, depth_b - 1)
        elif ch == "{":
            depth_c += 1
        elif ch == "}":
            depth_c = max(0, depth_c - 1)
        elif ch == "," and depth_p == 0 and depth_b == 0 and depth_c == 0:
            parts.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def lint_source(src: str, path: str = "<script>") -> list[dict]:
    """Lint one workflow source string and return structured findings."""
    findings: list[dict] = []
    has_kit, body_raw, offset = _split_kit(src)
    full_clean = _strip_comments(src)
    body = _strip_comments(body_raw)

    def add(rule: str, severity: str, line: int, message: str) -> None:
        findings.append({"file": path, "line": line, "rule": rule, "severity": severity, "message": message})

    # L6: missing baton kit / never reads args.runId
    if not has_kit and not _RUN_ID_READ.search(full_clean):
        add("L6", "error", 1, "script does not have the baton kit applied and never reads args.runId (run `baton apply`)")

    # L1: raw agent( left in body
    for m in _RAW_AGENT.finditer(body):
        add("L1", "error", _line_of(body, m.start(), offset), "raw `agent(` call bypasses baton checkpoints and retry; use `step(` (or run `baton apply`)")

    # L7: raw parallel( or pipeline( swallows step failures into null
    for m in _RAW_PARALLEL.finditer(body):
        ln = _line_of(body, m.start(), offset)
        add("L7", "error", ln, "raw `parallel(` swallows thrown step errors into null so downstream stages keep running; use `stepParallel(` or `stepAll(` (or run `baton apply`)")
        # L5: check literal array width > 6
        open_p = body.find("(", m.start())
        if open_p != -1:
            inner = _extract_call_args(body, open_p).strip()
            if inner.startswith("[") and inner.endswith("]"):
                elems = _split_top_args(inner[1:-1])
                if len(elems) > 6:
                    add("L5", "warning", ln, f"wide literal fan-out ({len(elems)} items) without `stepAll(..., {{width}})`; an account switch mid-fan-out kills every in-flight agent")

    for m in _RAW_PIPELINE.finditer(body):
        add("L7", "error", _line_of(body, m.start(), offset), "raw `pipeline(` swallows thrown step errors into null so downstream stages keep running; use `stepPipeline(` (or run `baton apply`)")

    # Check stepParallel literal array width > 6 as well (L5)
    for m in re.finditer(r"(?<![\w.$])stepParallel\s*\(", body):
        ln = _line_of(body, m.start(), offset)
        open_p = body.find("(", m.start())
        if open_p != -1:
            inner = _extract_call_args(body, open_p).strip()
            if inner.startswith("[") and inner.endswith("]"):
                elems = _split_top_args(inner[1:-1])
                if len(elems) > 6:
                    add("L5", "warning", ln, f"wide literal fan-out ({len(elems)} items) in `stepParallel`; prefer `stepAll(..., {{width}})` to bound switch exposure")

    # Inspect every step(...) call for L2 (JSON.stringify in prompt), L3 (missing label), L4 (assigned result without schema)
    for m in _STEP_CALL.finditer(body):
        ln = _line_of(body, m.start(), offset)
        open_p = body.find("(", m.start())
        if open_p == -1:
            continue
        call_inner = _extract_call_args(body, open_p)
        top_args = _split_top_args(call_inner)
        prompt_arg = top_args[0] if top_args else ""
        opts_arg = top_args[1] if len(top_args) > 1 else ""

        if _JSON_STRINGIFY.search(prompt_arg):
            add("L2", "warning", ln, "prompt interpolates `JSON.stringify(...)`; pass file paths and short summaries instead of inlining large payloads")

        if not opts_arg or not re.search(r"\blabel\s*:", opts_arg):
            add("L3", "warning", ln, "`step(` call has no `label` option; checkpoint keys and logs are harder to read")

        # Check if return value appears assigned (`const x = await step(...)` or `=> step(...)` inside a chain)
        line_prefix = body[max(0, body.rfind("\n", 0, m.start()) + 1) : m.start()]
        is_assigned = bool(re.search(r"(?:const|let|var)\s+[\w$\[\]{}]+\s*=\s*(?:await\s+)?$", line_prefix) or re.search(r"\b\w+\s*=\s*(?:await\s+)?$", line_prefix))
        has_schema = bool(opts_arg and re.search(r"\bschema\s*:", opts_arg))
        if is_assigned and not has_schema:
            add("L4", "warning", ln, "`step(` result is assigned to a variable without a `schema`; downstream steps should consume structured schemas or file paths")

    # L8: session scratchpad paths for worktrees or screenshots don't survive reboots / new sessions
    for m in _SCRATCHPAD_WT.finditer(body_raw):
        add("L8", "warning", _line_of(body_raw, m.start(), offset), "ephemeral `/tmp/claude-.../scratchpad` path will not survive a reboot or new session; keep worktrees and outputs in a persistent workspace path")

    # L9: isolation: 'worktree' depends on the main session's live cwd remaining inside a git repository
    wt_hits = list(_ISOLATION_WT.finditer(body))
    if wt_hits:
        ln = _line_of(body, wt_hits[0].start(), offset)
        add("L9", "info", ln, f"uses `isolation: 'worktree'` ({len(wt_hits)} place(s)); Claude Code resolves worktrees against the main session's live cwd when each agent spawns — keep the session `cd`'d inside the git repo for the entire run")

    findings.sort(key=lambda f: (f["line"], f["rule"]))
    return findings


def cmd_lint(ns: argparse.Namespace) -> int:
    all_findings: list[dict] = []
    had_io_error = False
    for name in ns.files:
        p = Path(name)
        try:
            src = p.read_text(encoding="utf-8")
        except OSError as e:
            print(f"baton: {name}: {e}", file=sys.stderr)
            had_io_error = True
            continue
        all_findings.extend(lint_source(src, str(p)))

    if ns.json:
        print(json.dumps({"findings": all_findings, "errors": sum(1 for f in all_findings if f["severity"] == "error"),
                          "warnings": sum(1 for f in all_findings if f["severity"] == "warning")}, indent=2))
    else:
        for f in all_findings:
            if f["severity"] == "info" and not ns.verbose:
                continue
            print(f"{f['file']}:{f['line']}: [{f['severity']}] {f['rule']}: {f['message']}")
        errs = sum(1 for f in all_findings if f["severity"] == "error")
        warns = sum(1 for f in all_findings if f["severity"] == "warning")
        if not all_findings:
            print(f"baton lint: {len(ns.files)} file(s) clean")
        elif errs or warns:
            print(f"baton lint: {errs} error(s), {warns} warning(s) across {len(ns.files)} file(s)")

    has_fail = had_io_error or any(f["severity"] == "error" or (ns.strict and f["severity"] == "warning") for f in all_findings)
    return 1 if has_fail else 0


def add_parser(sub) -> None:
    p = sub.add_parser("lint", help="check workflow scripts for durable-execution anti-patterns")
    p.add_argument("files", nargs="+", help="workflow .js files to inspect")
    p.add_argument("--json", action="store_true", help="output findings as JSON")
    p.add_argument("--strict", action="store_true", help="exit 1 on warnings as well as errors")
    p.add_argument("--verbose", action="store_true", help="include informational notes (such as worktree cwd reminders)")
    p.set_defaults(fn=cmd_lint)
