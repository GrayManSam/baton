# Roadmap

baton is early (`0.0.4a`). This page lists what's done, what's next, and what
we'd like to reach. Nothing below the first section is a promise.

## Where baton is now

- Checkpointed `step()` for Claude Code workflows, keyed by `runId`.
- Empty results and limit or account notices treated as failures, with one
  retry.
- `baton apply`, `baton runs`, `baton rules`.
- Tested against a fake runtime, plus an end-to-end rerun in real Claude Code.

### Done in 0.0.2a

- **F1 Handoff briefs.** `baton brief snap|write|show|hook` and the
  `/baton-handoff` skill (`baton skill --write`). Hooks for `SessionStart`,
  `Stop`, `PreCompact` and `PostCompact`.
- **F4 Kit 0.0.2a.** `_run.json` per run, a warning for step results over
  `maxResultChars` (8,000), `stepAll` with a width limit, resume hints in the
  failure message, and `baton runs NAME ID --resume-hint`.
- **F6 Rules text.** Five lines on compaction around moves, `/clear` plus the
  brief, pinning long runs, orchestrating instead of reading, and returning
  paths instead of payloads.
- **F7 Hook snippet.** `baton hooks [--write]`, merging into `settings.json`
  with a backup.

### Done in 0.0.3a

- **Barrier failure propagation & setup-error hardening (Kit 0.0.3a).**
  `stepParallel()` and `stepPipeline()` (routed by `baton apply` so native
  `parallel`/`pipeline` cannot swallow step errors into `null`), hardened
  `batonReadLedger()` with retry and cache-poisoning protection, and fast-fail
  detection of git `cwd` / worktree setup errors.
- **F2 Switch readiness.** `baton ready [--json]`: exit 0 when now is a cheap
  moment to switch (no turn in progress, little warm context, or newest event
  is a `compact_boundary`), 2 when not.
- **F5 Workflow lint.** `baton lint FILE.js`: raw `agent(`/ `parallel(`/
  `pipeline(` calls, `JSON.stringify` prompt payloads, steps without a label
  or schema, wide fan-outs without `stepAll`, missing `args.runId`, and
  ephemeral scratchpad paths.
- **Diagnostics & interrupted-run finder.** `baton doctor` (diagnoses setup,
  leftover `.claude/worktrees/wf_*` collisions, non-git `cwd`, and Claude
  workflow journals) and `baton resume` (lists failed/stopped/checkpointed
  runs and prints exact resume calls).

### Done in 0.0.4a

- **Antigravity (`agy`) full adapter.** Python `run_workflow` kit (`step`,
  `step_all`, `step_parallel`, `step_pipeline`, single-turn + multi-turn agent
  checkpoints in the shared `<runRoot>/<workflow>/<runId>/<key>.json` format),
  `baton apply FILE.py`, AST-based `baton lint FILE.py`, `transcript.jsonl` +
  `conversation_summaries.db` reader for `baton brief snap` and `baton ready`,
  strict camelCase protojson hooks for `hooks.json`, `GEMINI.md` rules with
  24 KB cap enforcement, and `baton doctor` / `baton resume` support via
  `--assistant agy|all`.

## Next: cheaper account switches (Claude Code)

A new account starts with a cold prompt cache, so a switch in the middle of a
long conversation re-sends the whole context at full price.

- **F3 Advice hook.** `baton advise hook user-prompt-submit`: one line of
  context when the conversation passes a size (default 120k tokens), or when
  a user-supplied usage command says an account move is near, telling Claude
  to write the brief and compact. Once per session per condition. This adds
  the `UserPromptSubmit` entry to `baton hooks`.
- **F8 Other CLIs.** Antigravity (`agy`) is done in `0.0.4a`; next are
  transcript readers and adapters for Grok Build and GitHub Copilot. Codex support is available in the working tree.
- **Idempotent steps.** Helpers that let a step skip work it already did on
  disk, such as an existing branch or worktree.
- **Cost report.** Cache-write and cache-read tokens before and after each
  switch, read from local transcripts, so the gains can be measured.

## Later: other coding assistants

The same problem exists wherever an assistant runs long jobs on accounts with
usage limits. The plan is one checkpoint format (`<run root>/<workflow>/<runId>/<key>.json`)
and one resume rule set, with a thin adapter for each assistant. Each adapter
gets built only after we've checked that assistant's own resume, session and
multi-account behaviour against its current release.

| Assistant | What baton would add |
|---|---|
| **Codex CLI** | JSON review workbooks, bounded workers, checkpoints, resume commands, rollout snapshots, hooks, handoff skill and AGENTS.md rules implemented. |
| **Antigravity (`agy`)** | **Done in `0.0.4a`:** Python `run_workflow` checkpoints, AST lint, `transcript.jsonl` snap/ready, `hooks.json` protojson hooks, `GEMINI.md` rules, and `doctor`/`resume`. |
| **Grok Build** | Checkpoints and resume rules for long build jobs, plus handoff briefs. |
| **GitHub Copilot CLI** | Checkpoints and resume rules for agent sessions, plus handoff briefs between accounts or seats. |

Each adapter should work in three ways:

1. **Standalone:** no account switcher, just checkpoints and resume.
2. **With [cswap](https://github.com/realiti4/claude-swap):** read its
   switch events, if it exposes them, to time handoffs. Never drive the
   switch.
3. **With [First Chair](https://github.com/GrayManSam/firstchair)**
   (`fchair`): when First Chair moves a part of a job to another assistant
   or account, it hands over the baton brief and the checkpoints with it.

## Not planned

- Switching accounts, or getting around any assistant's account or usage
  checks. baton makes interruptions cheap; it doesn't hide them.
- A hosted service. Everything stays on your machine.
