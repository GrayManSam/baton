"""`baton doctor` and `baton resume`: diagnose workflow failures, worktree collisions, and interrupted runs."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import shlex
from pathlib import Path

from . import agy, brief, codex_host, gemini, swarm

_WF_WT_NAME = re.compile(r"^(wf_[A-Za-z0-9_-]+)-\d+$")


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def run_root() -> Path:
    env = os.environ.get("BATON_RUN_ROOT")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "baton" / "runs"


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _checkpoints(d: Path) -> list[Path]:
    return [f for f in d.glob("*.json") if not f.name.startswith("_")] if d.is_dir() else []


def _parse_journal(journal_path: Path) -> dict:
    """Summarize a workflow run's subagents/workflows/<wf_id>/journal.jsonl."""
    events: list[dict] = []
    if not journal_path.is_file():
        return {"exists": False, "events": 0, "started": [], "results": [], "failed": [], "in_flight": [], "swallowed_failures": False}

    key_state: dict[str, str] = {}
    key_label: dict[str, str] = {}
    key_worktree: dict[str, str] = {}
    failed_keys_before_later_starts = False
    had_unresolved_failure = False

    try:
        with open(journal_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                events.append(ev)
                t = ev.get("type")
                k = ev.get("key") or ""
                if ev.get("label"):
                    key_label[k] = str(ev["label"])
                if ev.get("worktree"):
                    key_worktree[k] = str(ev["worktree"])
                if t == "started" and k:
                    if had_unresolved_failure and k not in key_state:
                        # A brand-new step started even after an earlier step failed!
                        failed_keys_before_later_starts = True
                    key_state[k] = "started"
                elif t == "result" and k:
                    key_state[k] = "result"
                    # Recompute whether any other key is still in 'failed'
                    had_unresolved_failure = any(v == "failed" for v in key_state.values())
                elif t == "failed" and k:
                    key_state[k] = "failed"
                    had_unresolved_failure = True
    except OSError:
        pass

    started = [key_label.get(k, k[:16]) for k in key_state]
    results = [key_label.get(k, k[:16]) for k, v in key_state.items() if v == "result"]
    failed = [key_label.get(k, k[:16]) for k, v in key_state.items() if v == "failed"]
    in_flight = [key_label.get(k, k[:16]) for k, v in key_state.items() if v == "started"]
    worktrees = sorted(set(key_worktree.values()))

    return {
        "exists": True,
        "path": str(journal_path),
        "events": len(events),
        "started": started,
        "results": results,
        "failed": failed,
        "in_flight": in_flight,
        "worktrees": worktrees,
        "swallowed_failures": failed_keys_before_later_starts,
    }


def _diagnose_error_causes(wf_data: dict, journal_info: dict) -> list[str]:
    """Identify specific root causes from workflow logs, agent errors, script text, and journal events."""
    causes: list[str] = []
    logs = [str(x) for x in (wf_data.get("logs") or [])]
    progress = wf_data.get("workflowProgress") or []
    agent_errors = [str(p.get("error")) for p in progress if isinstance(p, dict) and p.get("error")]
    top_err = str(wf_data.get("error") or "")
    all_errs = "\n".join(logs + agent_errors + ([top_err] if top_err else []))

    if "not a git repository" in all_errs.lower() or "failed to resolve base branch" in all_errs.lower():
        m = re.search(r"not a git repository:\s*['\"“]?([^'\"”\n]+)", all_errs, re.I)
        bad_dir = m.group(1) if m else "current working directory"
        causes.append(
            f"cwd-outside-git-repo: worktree isolation failed because the main session's cwd was outside the git repo ({bad_dir}) when the agent spawned"
        )

    if re.search(r"already (exists|checked out|registered)", all_errs, re.I):
        causes.append(
            "worktree-or-branch-collision: a leftover git worktree or branch from an earlier interrupted run blocked agent startup"
        )

    if "ReferenceError: meta is not defined" in all_errs:
        causes.append("stripped-meta-reference: script referenced `meta` at runtime (upgrade kit with `baton apply`)")

    if any(re.search(r"parallel\[\d+\] failed|pipeline.*failed", lg, re.I) for lg in logs) or journal_info.get("swallowed_failures"):
        causes.append(
            "swallowed-parallel-failure: native `parallel()`/`pipeline()` caught a step failure and returned null so downstream stages kept running on incomplete work (apply baton kit v0.0.3a+ to route through `stepParallel`/`stepPipeline`)"
        )

    script = str(wf_data.get("script") or "")
    if script and "// ── baton kit v" not in script:
        causes.append("no-baton-kit: workflow ran without the baton kit applied (no step checkpoints or fail-fast barriers)")
    elif script and "function stepParallel" not in script and ("parallel(" in script or "pipeline(" in script):
        causes.append("outdated-baton-kit: workflow uses an older baton kit without `stepParallel`/`stepPipeline` barrier protection (re-run `baton apply`)")

    args = wf_data.get("args")
    has_run_id = isinstance(args, dict) and bool(args.get("runId"))
    if "// ── baton kit v" in script and not has_run_id:
        causes.append("missing-args-runId: workflow has baton kit but was started without `args.runId`, so step checkpoints were disabled")

    return causes


def scan_claude_workflows(limit: int = 50) -> list[dict]:
    """Scan $CLAUDE_CONFIG_DIR/projects/*/*/workflows/wf_*.json and correlate with journals and baton checkpoints."""
    projects = claude_dir() / "projects"
    if not projects.is_dir():
        return []

    wf_files = sorted(projects.glob("*/*/workflows/wf_*.json"), key=_mtime, reverse=True)[:limit]
    records: list[dict] = []
    root = run_root()

    for wf_file in wf_files:
        try:
            data = json.loads(wf_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        wf_run_id = str(data.get("runId") or wf_file.stem)
        session_dir = wf_file.parent.parent
        session_id = session_dir.name
        journal_path = session_dir / "subagents" / "workflows" / wf_run_id / "journal.jsonl"
        jinfo = _parse_journal(journal_path)

        # Notice if journal is newer than wf_*.json (live run after resume!)
        j_mtime = _mtime(journal_path) if jinfo["exists"] else 0.0
        wf_mtime = _mtime(wf_file)
        status = str(data.get("status") or "unknown")
        if j_mtime > wf_mtime + 1.0 and (jinfo["in_flight"] or (jinfo["results"] and not jinfo["failed"])):
            if jinfo["in_flight"]:
                status = "running (resumed)"

        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        baton_run_id = str(args["runId"]) if args and args.get("runId") is not None else None
        wf_name = str(data.get("workflowName") or "unknown")
        script_path = data.get("scriptPath") if isinstance(data.get("scriptPath"), str) else None

        ck_count = 0
        run_dir_str = None
        if baton_run_id:
            safe_id = re.sub(r"[^A-Za-z0-9._-]", "-", baton_run_id)
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "-", wf_name)
            rdir = root / safe_name / safe_id
            run_dir_str = str(rdir)
            ck_count = len(_checkpoints(rdir))

        causes = _diagnose_error_causes(data, jinfo)

        interrupted = status in ("failed", "killed", "stopped", "error") or (bool(jinfo["failed"]) and not status.startswith("running"))
        if status.startswith("running"):
            interrupted = False
        if status == "completed" and not jinfo["failed"] and not causes:
            interrupted = False

        records.append({
            "wfRunId": wf_run_id,
            "workflow": wf_name,
            "status": status,
            "interrupted": interrupted,
            "session": session_id,
            "timestamp": data.get("timestamp"),
            "scriptPath": script_path,
            "batonRunId": baton_run_id,
            "checkpoints": ck_count,
            "runDir": run_dir_str,
            "error": data.get("error"),
            "logs": data.get("logs") or [],
            "journal": jinfo,
            "causes": causes,
        })
    return records


def inspect_git_worktrees(cwd: str, active_wf_ids: set[str] | None = None) -> dict:
    """Inspect git worktrees of cwd (if it is a git repo) for leftover `.claude/worktrees/wf_*` copies."""
    try:
        top = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return {"is_git_repo": False, "cwd": cwd, "repo": None, "worktrees": [], "stale_workflow_worktrees": []}

    if top.returncode != 0:
        return {"is_git_repo": False, "cwd": cwd, "repo": None, "worktrees": [], "stale_workflow_worktrees": []}

    repo = top.stdout.strip()
    try:
        wt_out = subprocess.run(["git", "-C", repo, "worktree", "list", "--porcelain"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return {"is_git_repo": True, "cwd": cwd, "repo": repo, "worktrees": [], "stale_workflow_worktrees": []}

    worktrees: list[dict] = []
    cur: dict = {}
    for line in (wt_out.stdout or "").splitlines():
        if not line.strip():
            if cur:
                worktrees.append(cur)
                cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[5:].strip()[:12]
        elif line.startswith("branch "):
            b = line[7:].strip()
            cur["branch"] = b[len("refs/heads/") :] if b.startswith("refs/heads/") else b
        elif line == "detached":
            cur["detached"] = True
        elif line.startswith("locked"):
            cur["locked"] = True
        elif line.startswith("prunable"):
            cur["prunable"] = True
    if cur:
        worktrees.append(cur)

    active = active_wf_ids or set()
    stale: list[dict] = []
    for wt in worktrees:
        p = Path(wt.get("path") or "")
        m = _WF_WT_NAME.match(p.name)
        if m or "/.claude/worktrees/wf_" in str(p):
            wf_id = m.group(1) if m else p.name.rsplit("-", 1)[0]
            exists_on_disk = p.exists()
            is_active = wf_id in active or bool(wt.get("locked"))
            if not is_active:
                stale.append({
                    "path": str(p),
                    "wfRunId": wf_id,
                    "branch": wt.get("branch"),
                    "head": wt.get("head"),
                    "missing_on_disk": not exists_on_disk,
                    "prunable": bool(wt.get("prunable")),
                })

    return {
        "is_git_repo": True,
        "cwd": cwd,
        "repo": repo,
        "worktrees": worktrees,
        "stale_workflow_worktrees": stale,
    }


def _account_dialog(settings_path: Path) -> str:
    """'off' when Claude Code continues sessions through a login change without asking, else 'on' (the default)."""
    try:
        env = json.loads(settings_path.read_text(encoding="utf-8")).get("env") or {}
    except (OSError, ValueError, AttributeError):
        env = {}
    flag = str(env.get("CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG") or os.environ.get("CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG") or "")
    return "off" if flag.lower() in ("1", "true", "yes") else "on"


def _cswap_version() -> str | None:
    """`cswap --version` ("1.6.0"), or None without cswap. `baton relay` needs `cswap run --require-session`."""
    try:
        out = subprocess.run(["cswap", "--version"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"(\d+\.\d+\.\d+)", out)
    return m.group(1) if m else None


def check_installation() -> dict:
    """Check whether baton rules, hooks, skill, and saved workflows are installed and up to date."""
    cdir = claude_dir()
    claude_md = cdir / "CLAUDE.md"
    has_rules = claude_md.is_file() and "<!-- baton:rules start -->" in claude_md.read_text(encoding="utf-8", errors="replace")

    skill_md = cdir / "skills" / "baton-handoff" / "SKILL.md"
    has_skill = skill_md.is_file()

    settings_path = cdir / "settings.json"
    hooks_installed: list[str] = []
    if settings_path.is_file():
        try:
            s = json.loads(settings_path.read_text(encoding="utf-8"))
            h = s.get("hooks") if isinstance(s, dict) else None
            if isinstance(h, dict):
                for ev in ("SessionStart", "Stop", "PreCompact", "PostCompact"):
                    groups = h.get(ev) if isinstance(h.get(ev), list) else []
                    for g in groups:
                        for item in (g.get("hooks") if isinstance(g, dict) else None) or []:
                            if isinstance(item, dict) and "baton brief hook" in str(item.get("command") or ""):
                                hooks_installed.append(ev)
        except (OSError, ValueError):
            pass

    wf_dir = cdir / "workflows"
    saved_workflows: list[dict] = []
    if wf_dir.is_dir():
        for js in sorted(wf_dir.glob("*.js")):
            try:
                txt = js.read_text(encoding="utf-8")
            except OSError:
                continue
            m = re.search(r"// ── baton kit (v\S+)", txt)
            kit_ver = m.group(1) if m else None
            has_barriers = "function stepParallel" in txt
            saved_workflows.append({
                "file": str(js),
                "name": js.name,
                "kit_version": kit_ver,
                "has_barrier_wrappers": has_barriers,
            })

    return {
        "claude_dir": str(cdir),
        "account_dialog": _account_dialog(settings_path),
        "cswap": _cswap_version(),
        "rules_installed": has_rules,
        "skill_installed": has_skill,
        "hooks_installed": sorted(set(hooks_installed)),
        "hooks_missing": [e for e in ("SessionStart", "Stop", "PreCompact", "PostCompact") if e not in hooks_installed],
        "saved_workflows": saved_workflows,
    }


def _resume_calls_for_record(rec: dict, repo_hint: str | None) -> dict:
    if rec.get("assistant") == "agy" or (rec.get("scriptPath") or "").endswith(".py"):
        sp = rec.get("scriptPath") or f"<path to {rec['workflow']}.py>"
        baton_id = rec.get("batonRunId") or "pick-a-run-id"
        call = f'run_workflow(ScriptPath={json.dumps(sp)}, Description={json.dumps("Resume " + rec["workflow"])}, Args={{"runId": {json.dumps(baton_id)}}})'
        if not rec.get("batonRunId") and not rec.get("checkpoints"):
            call = "No checkpoint or run ID. Reopen the original conversation and review partial work before restarting."
        conv_hint = shlex.join(["agy", "--conversation=" + str(rec["session"])]) if rec.get("session") else None
        return {
            "cdHint": f"cd {repo_hint}" if repo_hint else "",
            "sameSession": conv_hint,
            "newSession": call,
        }

    sp = rec.get("scriptPath") or f"<path to {rec['workflow']}.js>"
    wf_id = rec["wfRunId"]
    baton_id = rec.get("batonRunId")
    cd_prefix = f"cd {repo_hint}  # required before resuming worktree-isolated steps\n" if repo_hint else ""
    same_session = f'Workflow({{scriptPath: {json.dumps(sp)}, resumeFromRunId: {json.dumps(wf_id)}}})'
    if baton_id:
        new_session = f'Workflow({{scriptPath: {json.dumps(sp)}, args: {{runId: {json.dumps(baton_id)}}}}})'
    else:
        new_session = f'Workflow({{scriptPath: {json.dumps(sp)}, args: {{runId: "pick-a-run-id"}}}})'
    return {
        "cdHint": cd_prefix.strip(),
        "sameSession": same_session,
        "newSession": new_session,
    }


def find_interrupted_runs(cwd: str, assistant: str = "claude") -> list[dict]:
    """Return interrupted Claude / Antigravity workflow runs plus uncompleted baton checkpoint runs."""
    wf_records: list[dict] = []
    if assistant in ("claude", "all"):
        wf_records.extend(scan_claude_workflows())
    if assistant in ("agy", "all"):
        wf_records.extend(agy.scan_agy_workflows(run_root(), cwd=cwd))
    active_ids = {r["wfRunId"] for r in wf_records if r.get("wfRunId") and "running" in r["status"]}
    git_info = inspect_git_worktrees(cwd, active_ids)
    repo_hint = git_info["repo"]

    out: list[dict] = []
    seen_baton: set[tuple[str, str]] = set()
    completed_baton: set[tuple[str, str]] = set()
    latest_by_script: dict[str, str] = {}
    for r in wf_records:
        bkey = (r["workflow"], str(r["batonRunId"])) if r.get("batonRunId") else None
        if bkey and r["status"] == "completed":
            completed_baton.add(bkey)
        sp_key = r.get("scriptPath") or r["workflow"]
        if sp_key not in latest_by_script:
            latest_by_script[sp_key] = r["status"]

    for r in wf_records:
        bkey = (r["workflow"], str(r["batonRunId"])) if r.get("batonRunId") else None
        if bkey:
            seen_baton.add(bkey)
            if bkey in completed_baton:
                continue
        sp_key = r.get("scriptPath") or r["workflow"]
        if latest_by_script.get(sp_key) == "completed" and not bkey:
            continue
        if not r["interrupted"]:
            continue
        calls = _resume_calls_for_record(r, repo_hint)
        out.append({**r, "resume": calls})

    # Also include baton checkpoint folders that weren't seen in recent records
    root = run_root()
    if root.is_dir():
        for wdir in sorted(root.iterdir()):
            if not wdir.is_dir():
                continue
            for rdir in sorted(wdir.iterdir(), key=_mtime, reverse=True):
                if not rdir.is_dir():
                    continue
                key = (wdir.name, rdir.name)
                if key in seen_baton:
                    continue
                cks = _checkpoints(rdir)
                run_meta: dict = {}
                meta_file = rdir / "_run.json"
                if meta_file.is_file():
                    try:
                        run_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        run_meta = {}
                if not isinstance(run_meta, dict):
                    continue
                rec_assistant = str(run_meta.get("assistant") or "claude")
                if assistant not in ("all", rec_assistant):
                    continue
                if rec_assistant == "agy" and (run_meta.get("status") == "completed" or run_meta.get("cwd") not in (None, str(Path(cwd).resolve()))):
                    continue
                if rec_assistant == "agy" and swarm.active(rdir):
                    continue
                if not cks and rec_assistant not in ("gemini", "codex") and not (rec_assistant == "agy" and run_meta.get("status") in ("failed", "running")):
                    continue

                sp = None
                cd_hint = f"cd {repo_hint}" if repo_hint else ""
                if rec_assistant in ("gemini", "codex"):
                    if run_meta.get("status") == "completed" or swarm.active(rdir):
                        continue
                    sp = run_meta.get("workbook")
                    location = run_meta.get("cwd")
                    if location and location != str(Path(cwd).resolve()):
                        continue
                    cd_hint = "cd -- " + shlex.quote(location) if location else ""
                    new_call = swarm.resume_command(run_meta, rdir.name)
                elif rec_assistant == "agy":
                    if run_meta.get("cwd"):
                        cd_hint = "cd -- " + shlex.quote(str(run_meta["cwd"]))
                    py_marker = f'BATON_NAME = "{wdir.name}"'
                    wf_py_dir = agy.agy_config_dir() / "workflows"
                    if wf_py_dir.is_dir():
                        for py in sorted(list(wf_py_dir.glob("*.py")) + list(wf_py_dir.glob("*/*.py"))):
                            try:
                                if py_marker in py.read_text(encoding="utf-8"):
                                    sp = str(py)
                                    break
                            except OSError:
                                continue
                    new_call = f'run_workflow(ScriptPath={json.dumps(sp or f"<path to {wdir.name}.py>")}, Description={json.dumps("Resume " + wdir.name)}, Args={{"runId": {json.dumps(rdir.name)}}})'
                else:
                    marker = f"const BATON_NAME = '{wdir.name}'"
                    for js in sorted((claude_dir() / "workflows").glob("*.js")):
                        try:
                            if marker in js.read_text(encoding="utf-8"):
                                sp = str(js)
                                break
                        except OSError:
                            continue
                    new_call = f'Workflow({{scriptPath: {json.dumps(sp or f"<path to {wdir.name}.js>")}, args: {{runId: {json.dumps(rdir.name)}}}}})'

                out.append({
                    "assistant": rec_assistant,
                    "wfRunId": None,
                    "workflow": wdir.name,
                    "status": ("waiting" if run_meta.get("status") == "waiting" else
                               "interrupted" if rec_assistant in ("gemini", "codex") else "checkpointed"),
                    "interrupted": True,
                    "session": run_meta.get("session"),
                    "timestamp": run_meta.get("startedAt"),
                    "scriptPath": sp,
                    "batonRunId": rdir.name,
                    "checkpoints": len(cks),
                    "runDir": str(rdir),
                    "error": None,
                    "logs": [],
                    "journal": None,
                    "causes": [],
                    "resume": {
                        "cdHint": cd_hint,
                        "sameSession": None,
                        "newSession": new_call,
                    },
                })
    return out


def _doctor_agy(cwd: str, limit: int, as_json: bool) -> tuple[dict, int]:
    install = agy.check_agy_installation()
    runs = agy.scan_agy_workflows(run_root(), limit=limit, cwd=cwd)
    git_info = inspect_git_worktrees(cwd, set())
    brief_path = brief.find_brief(cwd)

    issues: list[str] = []
    if not install["rules_installed"]:
        issues.append("GEMINI.md lacks baton resume rules (fix: `baton rules --assistant agy --write`)")
    if not install["gemini_md_under_24kb"]:
        issues.append(f"GEMINI.md is {install['gemini_md_bytes']} bytes (exceeds Antigravity's 24,000-byte per-file rule cap)")
    if install["hooks_missing"]:
        issues.append(f"hooks.json is missing baton hooks: {', '.join(install['hooks_missing'])} (fix: `baton hooks --assistant agy --write`)")
    if not install["skill_installed"]:
        issues.append("/baton-handoff skill is not installed for Antigravity (fix: `baton skill --assistant agy --write`)")

    outdated_wfs = [w["name"] for w in install["saved_workflows"] if not w["kit_version"] or not w["has_barrier_wrappers"]]
    if outdated_wfs:
        issues.append(f"{len(outdated_wfs)} saved AGY workflow(s) lack baton Python kit: {', '.join(outdated_wfs)} (fix: `baton apply ~/.gemini/config/workflows/*.py`)")

    problem_runs = [r for r in runs if r["interrupted"] or r["causes"]]
    report = {
        "ok": len(issues) == 0 and len([r for r in runs if r["interrupted"]]) == 0,
        "assistant": "agy",
        "cwd": cwd,
        "installation": install,
        "git": git_info,
        "brief": str(brief_path) if brief_path else None,
        "issues": issues,
        "recent_runs": runs[:limit],
    }

    if not as_json:
        print(f"baton doctor (agy) — cwd: {cwd}")
        print(f"  rules in GEMINI.md: {'yes' if install['rules_installed'] else 'NO  (run `baton rules --assistant agy --write`)'} ({install['gemini_md_bytes']}/24000 bytes)")
        print(f"  handoff skill:      {'yes' if install['skill_installed'] else 'NO  (run `baton skill --assistant agy --write`)'}")
        if not install["hooks_missing"]:
            print(f"  hooks in hooks.json: yes ({', '.join(install['hooks_installed'])})")
        else:
            print(f"  hooks in hooks.json: missing {', '.join(install['hooks_missing'])}  (run `baton hooks --assistant agy --write`)")
        if install["saved_workflows"]:
            up = sum(1 for w in install["saved_workflows"] if w["kit_version"] and w["has_barrier_wrappers"])
            print(f"  saved workflows:    {up}/{len(install['saved_workflows'])} on v0.0.4a+ Python kit")
        print(f"  git repo:           {git_info['repo'] if git_info['is_git_repo'] else 'NONE'}")
        print(f"  handoff brief:      {brief_path or 'none for this folder'}")

        if problem_runs:
            print("\nAntigravity workflow diagnostics (newest first):")
            for r in problem_runs[:5]:
                tag = f" ({r['wfRunId']})" if r.get("wfRunId") else ""
                print(f"  - {r['workflow']}{tag} status={r['status']} checkpoints={r['checkpoints']}")
                for c in r["causes"]:
                    print(f"      cause: {c}")

        if issues:
            print("\nAction items:")
            for item in issues:
                print(f"  ! {item}")
        else:
            print("\nNo setup issues found.")

    return report, (0 if report["ok"] else 1)


def _doctor_workbooks(cwd: str, limit: int, as_json: bool, assistant: str = "codex") -> tuple[dict, int]:
    if assistant == "gemini":
        install = gemini.check_installation()
        runtime = gemini.runtime_report()
    else:
        install = codex_host.check_codex_installation(Path(brief.project_root(cwd)))
        runtime = codex_host.runtime_report()
    issues = list(install["errors"])
    for action, missing in (("rules", not install["rules_installed"]),
                            ("skill", not install["skill_installed"]),
                            ("hooks", install["hooks_missing"])):
        if missing:
            fix = f"baton {action} --assistant gemini --write" if assistant == "gemini" else "baton codex-setup --project . --write"
            issues.append(f"Missing {action}. Run {fix}")
    if not runtime["cli"]:
        issues.append(f"{assistant} CLI missing from PATH")
    runs = find_interrupted_runs(cwd, assistant)[:limit]
    report = dict(assistant=assistant, cwd=cwd, ok=not issues and not runs, installation=install,
                  issues=issues, interrupted=runs, runtime=runtime)
    if not as_json:
        print(f"baton doctor ({assistant}) — {cwd}")
        for issue in issues:
            print(f"  {issue}")
        for blocker in runtime["direct_blockers"]:
            print(f"  Direct worker limitation: {blocker}")
        print(f"  Suggested worker mode: {runtime['recommended_mode']}")
        print(f"  {len(runs)} resumable workbook(s). Check hooks in {assistant}.")
    return report, int(not report["ok"])


def cmd_doctor(ns: argparse.Namespace) -> int:
    cwd = ns.cwd or os.getcwd()
    assistant = getattr(ns, "assistant", "claude") or "claude"
    if assistant in ("codex", "gemini"):
        rep, code = _doctor_workbooks(cwd, ns.limit, ns.json, assistant)
        if ns.json:
            print(json.dumps(rep, indent=2))
        return code
    if assistant == "agy":
        rep, code = _doctor_agy(cwd, ns.limit, ns.json)
        if ns.json:
            print(json.dumps(rep, indent=2))
        return code
    if assistant == "all":
        ns_claude = argparse.Namespace(cwd=cwd, limit=ns.limit, json=True, assistant="claude")
        # Collect both reports cleanly
        import io as _io
        import contextlib as _cl
        buf = _io.StringIO()
        with _cl.redirect_stdout(buf):
            rc_c = cmd_doctor(ns_claude)
        rep_c = json.loads(buf.getvalue())
        rep_g, rc_g = _doctor_workbooks(cwd, ns.limit, ns.json, "gemini")
        rep_x, rc_x = _doctor_workbooks(cwd, ns.limit, ns.json)
        rep_a, rc_a = _doctor_agy(cwd, ns.limit, as_json=ns.json)
        if ns.json:
            print(json.dumps({"ok": rep_c["ok"] and rep_a["ok"] and rep_x["ok"] and rep_g["ok"], "gemini": rep_g, "codex": rep_x, "claude": rep_c, "agy": rep_a}, indent=2))
        else:
            print()
            cmd_doctor(argparse.Namespace(cwd=cwd, limit=ns.limit, json=False, assistant="claude"))
        return 0 if (rc_c == 0 and rc_a == 0 and rc_x == 0 and rc_g == 0) else 1

    install = check_installation()
    runs = scan_claude_workflows(limit=ns.limit)
    active_ids = {r["wfRunId"] for r in runs if "running" in r["status"]}
    git_info = inspect_git_worktrees(cwd, active_ids)
    brief_path = brief.find_brief(cwd)

    issues: list[str] = []
    if not install["rules_installed"]:
        issues.append("CLAUDE.md lacks baton resume rules (fix: `baton rules --write`)")
    if install["hooks_missing"]:
        issues.append(f"settings.json is missing baton hooks: {', '.join(install['hooks_missing'])} (fix: `baton hooks --write`)")
    if not install["skill_installed"]:
        issues.append("/baton-handoff skill is not installed (fix: `baton skill --write`)")

    outdated_wfs = [w["name"] for w in install["saved_workflows"] if not w["kit_version"] or not w["has_barrier_wrappers"]]
    if outdated_wfs:
        issues.append(f"{len(outdated_wfs)} saved workflow(s) lack baton v0.0.3a+ barrier wrappers: {', '.join(outdated_wfs)} (fix: `baton apply ~/.claude/workflows/*.js`)")

    if not git_info["is_git_repo"]:
        issues.append(f"cwd ({cwd}) is NOT inside a git repository; workflows using `isolation: 'worktree'` will fail immediately with `not a git repository` unless you `cd` into the target repo first")

    stale_wts = git_info["stale_workflow_worktrees"]
    if stale_wts:
        issues.append(f"{len(stale_wts)} unlocked workflow worktree(s) left in {git_info['repo']} ({', '.join(Path(w['path']).name for w in stale_wts)}); prune/remove before re-running if branches collide")

    problem_runs = [r for r in runs if r["interrupted"] or r["causes"]]

    report = {
        "ok": len(issues) == 0 and len([r for r in runs if r["interrupted"]]) == 0,
        "cwd": cwd,
        "installation": install,
        "git": git_info,
        "brief": str(brief_path) if brief_path else None,
        "issues": issues,
        "recent_runs": runs[: ns.limit],
    }

    if ns.json:
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    print(f"baton doctor — cwd: {cwd}")
    print(f"  rules in CLAUDE.md: {'yes' if install['rules_installed'] else 'NO  (run `baton rules --write`)'}")
    print(f"  handoff skill:      {'yes' if install['skill_installed'] else 'NO  (run `baton skill --write`)'}")
    print(f"  cswap:              {install['cswap'] or 'not found (baton relay needs it)'}")
    print("  switch confirmation: " + ("off (sessions continue through a login change)" if install["account_dialog"] == "off" else "on (a login change pauses open sessions until you send a message)"))
    if not install["hooks_missing"]:
        print("  hooks in settings:  yes (SessionStart, Stop, PreCompact, PostCompact)")
    else:
        print(f"  hooks in settings:  missing {', '.join(install['hooks_missing'])}  (run `baton hooks --write`)")

    if install["saved_workflows"]:
        up_to_date = sum(1 for w in install["saved_workflows"] if w["kit_version"] and w["has_barrier_wrappers"])
        print(f"  saved workflows:    {up_to_date}/{len(install['saved_workflows'])} on v0.0.3a+ kit (with stepParallel/stepPipeline)")
    if git_info["is_git_repo"]:
        print(f"  git repo:           {git_info['repo']} ({len(git_info['worktrees'])} worktrees, {len(stale_wts)} unlocked wf_* worktrees)")
    else:
        print("  git repo:           NONE (warning: `isolation: 'worktree'` agents will fail if launched from here)")
    print(f"  handoff brief:      {brief_path or 'none for this folder'}")

    if stale_wts:
        print("\nLeftover workflow worktrees (unlocked):")
        for w in stale_wts:
            b = f" [{w['branch']}]" if w.get("branch") else ""
            flag = " (missing on disk: run `git worktree prune`)" if w.get("missing_on_disk") else ""
            print(f"  - {w['path']}{b}{flag}")

    if problem_runs:
        print("\nWorkflow run diagnostics (newest first):")
        for r in problem_runs[:5]:
            j = r["journal"]
            j_note = f", journal: {len(j['results'])} done / {len(j['failed'])} failed / {len(j['in_flight'])} running" if j and j.get("exists") else ""
            print(f"  - {r['workflow']} ({r['wfRunId']}) status={r['status']} checkpoints={r['checkpoints']}{j_note}")
            for c in r["causes"]:
                print(f"      cause: {c}")

    if issues:
        print("\nAction items:")
        for item in issues:
            print(f"  ! {item}")
        return 1

    print("\nNo setup issues found.")
    return 0


def cmd_resume(ns: argparse.Namespace) -> int:
    cwd = ns.cwd or os.getcwd()
    assistant = getattr(ns, "assistant", "claude") or "claude"
    items = find_interrupted_runs(cwd, assistant=assistant)
    if ns.json:
        print(json.dumps({"cwd": cwd, "assistant": assistant, "interrupted": items}, indent=2))
        return 0
    if not items:
        print("no interrupted or checkpointed runs found")
        return 0
    for r in items:
        wf_tag = f" ({r['wfRunId']})" if r.get("wfRunId") else ""
        b_tag = f" runId={r['batonRunId']}" if r.get("batonRunId") else ""
        print(f"# {r['workflow']}{wf_tag}{b_tag} — status: {r['status']}, {r['checkpoints']} baton checkpoint(s)")
        for c in r.get("causes") or []:
            print(f"#   note: {c}")
        res = r["resume"]
        if res.get("cdHint"):
            print(f"#   ensure git cwd: {res['cdHint']}")
        if res.get("sameSession"):
            print(f"#   same session:   {res['sameSession']}")
        print(f"#   new session:    {res['newSession']}")
        print()
    return 0


def add_parsers(sub) -> None:
    d = sub.add_parser("doctor", help="diagnose baton setup, git worktree collisions, and failed workflow runs")
    d.add_argument("--assistant", choices=["claude", "agy", "gemini", "codex", "all"], default="claude", help="target assistant (default: claude)")
    d.add_argument("--cwd", help="directory to check (defaults to current directory)")
    d.add_argument("--limit", type=int, default=15, help="max recent workflow runs to inspect")
    d.add_argument("--json", action="store_true", help="print full diagnostic report as JSON")
    d.set_defaults(fn=cmd_doctor)

    r = sub.add_parser("resume", help="list interrupted or checkpointed runs and print the exact call to resume each")
    r.add_argument("--assistant", choices=["claude", "agy", "gemini", "codex", "all"], default="claude", help="target assistant (default: claude)")
    r.add_argument("--cwd", help="directory to check for git repo context")
    r.add_argument("--json", action="store_true", help="print interrupted runs as JSON")
    r.set_defaults(fn=cmd_resume)
