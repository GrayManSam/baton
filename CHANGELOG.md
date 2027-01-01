# Changelog

## 0.0.9a (2027-01-01)

- **Organization switches.** A new `UserPromptSubmit` hook (`baton brief hook prompt`, added by `baton hooks --write`) notices when an account switch moved a running session to another organization, where Claude cannot reuse earlier thinking and the prompt cache is cold. It tells the session once, with its size and the brief's age, to write a fresh brief and `/clear` rather than keep re-reading a long session. Each session's organizations are logged as 8-character labels in `<state>/orgs/`, never names or emails.
- **Artifacts in briefs.** Snapshots record every artifact a session published or edited (`publish_version`, `publish_files`, `edit_version`) with the organization it was made under; the brief shows them in an `Artifacts` section, since an artifact can only be edited from its own organization.
- **`baton offload`.** Runs heavy commands (builds, test suites, headless browsers, renders, firmware builds) on another machine over ssh and copies results back; falls back to local when that machine is down. `baton offload install` adds a PreToolUse hook that declines heavy local Bash calls and names the offloaded command, so agents stop loading the laptop.
- Add Gemini CLI plan-mode workers, JSON and JSONL snapshots, hooks and recovery. Add eleven Antigravity dynamic review workflows and validate checkpoint ownership and arguments. The `all` selector includes Gemini CLI.

- Add Codex workbooks, bounded read-only swarms, checkpoint recovery, rollout snapshots, handoff rules and hooks. The `all` assistant selector now includes Codex.
- **Reserved accounts.** `weeklyCaps` in `~/.config/baton/relay.json` caps how much of an account's weekly limit relays may use, so it stays free for the owner's chats. A capped account is left at its cap even when no other account can take the run.
- **Relays use more of each account.** A session past its hand-off mark keeps going while no other account can take the run, up to 99 %, instead of stopping and leaving the run idle. New defaults: start below 85 % of the 5-hour window (was 75), hand off at 95 % (was 90), weekly cap 98 % (was 95).
- **cswap 1.6 support.** `baton relay` never starts a run on an account cswap cannot measure (`usage: null` with a `usageStatus` such as `token_expired`): read as 0 %, it looked like the account with the most headroom. A running session is not handed off while its reading is missing. If `cswap list` fails for a moment (cswap reinstalled or upgraded), a waiting relay retries instead of exiting. `baton watch` marks an unmeasured account.
- **Switch confirmation.** The resume rules say Claude Code's switch confirmation is the default, and that the owner can turn it off with cswap's `claude.disableAccountDialog`; never by any other means. `baton doctor` shows the cswap version and whether the confirmation is on.
- **Relayed workflows are no longer stopped after 10 minutes.** Claude Code stops background work 10 minutes after a headless session's last turn, so a relayed step longer than that never finished and every hand-off started it again. Relay sessions now run with `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0`.
- **Hand-offs no longer spend tokens on finished work.** The relay embeds the run's checkpoints (compressed) in the copy of the script it launches, so the kit reloads them without agents, byte for byte. Before, agents copied every result back at each hand-off. Results that would push the script past the Workflow tool's size limit are still loaded by an agent.

## 0.0.8a (2026-12-13)

- **`baton watch`: a live view of every running workflow.** Claude Code's panel shows only the workflows of its own session, so relayed runs were invisible from the chat. `baton watch` reads the files every workflow writes and redraws every 2 s:
  - each relayed run with its account, a 5-hour usage bar, weekly %, hand-offs and uptime;
  - phase counts (running, done, failed) and how many checkpoints were reloaded;
  - each running step with its elapsed time and what its agent is doing right now (its newest tool call and description);
  - the last finished steps with durations.

  It also shows live workflows of this chat and other sessions, and hides stopped ones (nothing written for 10 min) unless `--all` is given. Stdlib only; `--once` prints one frame.

## 0.0.7a (2026-12-13)

- **Resuming a long run no longer starts it over (Claude kit v0.0.7a).** The ledger agent had to copy every checkpoint's full result back to the workflow. On a run with 35 large design results it could not, returned an empty or one-entry list, and the run restarted from its first step. The ledger now returns only the index (key, size, time), and each checkpoint is loaded when its step comes up, one file at a time, validated against that step's schema.
- **Label matching on resume.** If a reloaded result differs by even one character, every later prompt changes and so would every later key. When a step's exact key has no checkpoint, the kit now reuses the newest unused checkpoint written under the same step label. `args.batonStrictKeys: true` turns this off.

## 0.0.6a (2026-12-13)

- **`baton relay`: long workflows that account switches cannot pause.** Every Claude Code session shares the global login, and when an account switcher changes it, Claude Code pauses the session's workflows until the user sends a message. `baton relay start --script FILE.js --run-id ID` runs the workflow in a headless session pinned to one account (`cswap run N --require-session`, which gives it its own `CLAUDE_CONFIG_DIR` and login), so global switches never reach it. When the pinned account nears its 5-hour or weekly limit (default 90 % / 95 %), or the session ends without finishing, the relay stops that session and starts the same workflow, with the same `args.runId`, on the enabled account with the most headroom. The kit's checkpoints make each hand-off a resume. Disabled accounts, the global account and accounts leased by other relays are never used. `baton relay status` lists relays. Several relays on different accounts run in parallel, so throughput grows with the number of accounts.

## 0.0.5a (2026-12-13)

- **Account switches no longer use up a step's retry (Claude kit v0.0.5a).** A usage limit, a "belongs to another account" refusal or a lost agent counted as one of a step's two tries, so a second switch stopped the whole run. These interruptions now have their own limit of 5 per step; real errors still stop after one retry. Claude Code still holds new agents until the user sends a message after a login change, and the kit does not work around that.
- **Restarted steps continue partial work.** A restarted step, and any step in a run resumed from checkpoints, is told to look for the branch, worktree and uncommitted files of the earlier attempt before starting.

## 0.0.4a (2026-12-12)

- **Antigravity (`agy`) Python workflow kit (`src/baton/data/kit.py`, `baton kit --assistant agy`).** Adds full `run_workflow` checkpointing (`step`, `step_all`/`stepAll`, `step_parallel`/`stepParallel`, `step_pipeline`/`stepPipeline`) supporting both single-turn (`await step(prompt, schema, role=...)`) and multi-turn stateful agents (`a = step(...); await a(prompt, schema)`). Writes checkpoints directly in Python to the shared `<runRoot>/<workflow>/<runId>/<key>.json` format with zero extra ledger-agent token cost, records `assistant: "agy"` in `_run.json`, retries transient HTTP 429 / `RESOURCE_EXHAUSTED` / limit notices once, and fails fast on missing schemas or invalid workspace setup errors.
- **`baton apply` & `baton lint` for Python `.py` workflows.** `baton apply FILE.py` tokenizes Python safely to inject/refresh the kit and route standalone `agent(`, `parallel(`, and `pipeline(` calls without touching strings, comments, or method attributes (`obj.agent(...)`). `baton lint FILE.py` performs Python AST analysis for L1–L9 (`agent`/`parallel`/`pipeline` calls, `json.dumps` prompt payloads, missing `role=`/`schema=`, wide fan-outs, missing `args["runId"]`, scratch paths, and ephemeral `workspace="branch"|"share"` reminders).
- **Antigravity transcript reader & strict protojson hooks.** `baton brief snap` and `baton ready --assistant agy` parse Antigravity `transcript.jsonl` (`PLANNER_RESPONSE`, `write_file`/`edit_file`, `run_workflow`, `update_steps`, `input_tokens + cache_read_tokens`, and `CHECKPOINT` compactions) and resolve workspace mappings from `conversation_summaries.db` and `history.jsonl`. `baton brief hook` auto-detects camelCase Antigravity hook payloads (`conversationId`, `workspacePaths`, `transcriptPath`) and emits strict protojson (`injectSteps` with nested `systemMessage` on `SessionStart` and debounced `PreInvocation`, `{}` on `Stop`).
- **Antigravity customizations & diagnostics (`--assistant agy|all`).** `baton hooks --assistant agy --write` merges the `"baton"` named hook into `~/.gemini/config/hooks.json` with a backup; `baton rules --assistant agy --write` updates `~/.gemini/config/GEMINI.md` while enforcing Antigravity's 24,000-byte per-file rule cap; `baton skill --assistant agy --write` installs `/baton-handoff` to `~/.gemini/config/skills/baton-handoff/SKILL.md`; and `baton doctor` / `baton resume` / `baton runs --resume-hint` diagnose `RESOURCE_EXHAUSTED` workflow task logs and print exact `run_workflow(...)` resume calls.

## 0.0.3a (2026-12-12)

- **Fail-fast barriers (`stepParallel`, `stepPipeline`).** Claude Code's native `parallel()` and `pipeline()` swallow thrown errors into `null`, allowing downstream stages (such as integration or QA) to keep running when parallel builders fail. `baton apply` now routes `parallel(` and `pipeline(` through `stepParallel(` and `stepPipeline(`, which let in-flight siblings settle and then propagate the failure cleanly.
- **Hardened ledger and setup-error handling (Kit v0.0.3a).** `batonReadLedger()` now retries once on `null` or account-refusal notices, clears `BATON_LEDGER` on failure so a transient error never poisons a run with an empty checkpoint map, shell-quotes paths safely, and skips `_*.json` metadata files explicitly. Deterministic setup errors thrown by `agent()` (such as `not a git repository`, `Failed to resolve base branch`, or worktree collisions) fail fast without a wasted retry and report the exact cause.
- **`baton doctor`.** Inspects `CLAUDE.md` rules, `settings.json` hooks, the `/baton-handoff` skill, saved workflow kit versions, live git `cwd` / leftover `.claude/worktrees/wf_*` worktrees, and Claude Code's `wf_*.json` + `journal.jsonl` files to pinpoint why a run failed (such as `cwd` drifting outside the git repo mid-run, worktree collisions, or swallowed `parallel` failures).
- **`baton resume`.** Lists interrupted or checkpointed runs across sessions and prints exact same-session (`resumeFromRunId`) and new-session (`args.runId`) `Workflow(...)` calls.
- **`baton lint`.** Checks workflow scripts for missing kit/`args.runId`, raw `agent(`/ `parallel(`/ `pipeline(` calls, `JSON.stringify` prompt payloads, missing step labels or schemas, wide literal fan-outs without `stepAll`, and ephemeral `/tmp/.../scratchpad` paths.
- **`baton ready`.** Exits 0 when now is a cheap moment to switch accounts (turn boundary, warm context within budget, or newest event is a `compact_boundary`), and 2 when busy or cache-warm.
- **Rules update.** Documented `stepParallel`/`stepPipeline`, `baton resume`/`baton doctor`, and keeping the main session `cd`'d inside the target git repo throughout `isolation: 'worktree'` runs.

## 0.0.2a (2026-12-12)

- Handoff briefs: `baton brief snap` (files edited, workflow runs, tasks, git state and context size, parsed from the transcript, with obvious secrets removed), `baton brief write` (merges model-written sections with the snapshot, 8 KB cap, archives the previous brief, atomic), `baton brief show [--format md|prompt|json]` (nearest parent folder), and `baton brief hook session-start|stop|pre-compact|post-compact`. Hooks exit 0 silently on any error.
- `baton skill [--write]` prints or installs the `/baton-handoff` skill.
- `baton hooks [--write]` prints the hook settings, or merges them into `settings.json` with a one-time backup, keeping other keys and hooks.
- Kit v0.0.2a: the ledger reader writes `_run.json` (workflow, runId, argsHash, startedAt) once per run; a log warning when a step result is over `maxResultChars` (default 8000); `stepAll(thunks, {width})`; the failure message names `baton runs NAME ID --resume-hint` and `baton brief show`. Steps started together now share one ledger read (before, a step started while the ledger was loading could miss its checkpoint).
- `baton runs NAME ID --resume-hint` prints the exact `Workflow(...)` call and the brief's path. `_run.json` is not counted as a checkpoint.
- Rules: five lines on compacting around account moves, `/clear` plus the brief, pinning long runs, orchestrating instead of reading, and returning paths instead of payloads.
- New setting `BATON_STATE` (default `$XDG_STATE_HOME/baton`), and optional `BATON_SLOT` for the brief title.

## 0.0.1a (unreleased)

First alpha.

- The kit: `step()` checkpoints keyed by `args.runId`, with one retry. Empty results and limit or account notices count as failures.
- `baton apply` injects or refreshes the kit and bakes in the workflow name (the workflow runtime strips `meta` at run time).
- `baton runs` lists runs and checkpoints.
- `baton rules [--write]` prints the resume rules, or adds them to `CLAUDE.md`.
- `baton kit` prints the kit.
