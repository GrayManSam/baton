# Changelog

## 0.0.2a (unreleased)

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
