# Roadmap

baton is early (`0.0.1a`). This page lists what's done, what's next, and what
we'd like to reach. Nothing below the first section is a promise.

## Where baton is now

- Checkpointed `step()` for Claude Code workflows, keyed by `runId`.
- Empty results and limit or account notices treated as failures, with one
  retry.
- `baton apply`, `baton runs`, `baton rules`.
- Tested against a fake runtime, plus an end-to-end rerun in real Claude Code.

## Next: cheaper account switches (Claude Code)

A new account starts with a cold prompt cache, so a switch in the middle of a
long conversation re-sends the whole context at full price.

- **Handoff brief.** A command, plus a Claude Code hook or skill, that writes a
  short brief from the current session: goal, decisions, open tasks, file
  pointers and run IDs. A fresh session on the next account then starts from
  the brief and the checkpoints instead of the full transcript.
- **Switch timing.** Advice, and optional checks, for switching at cheap
  moments: between turns, right after `/compact`, while the context is small,
  and never in the middle of a workflow step.
- **Interrupted-run finder.** `baton resume` lists failed or stopped runs
  across sessions and prints the exact call to resume each one.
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
| **Codex CLI** | Step checkpoints and resume rules for multi-step jobs (in `AGENTS.md`), mapped onto Codex's own session resume. |
| **Antigravity (`agy`)** | Checkpoints and resume rules for agent runs, plus handoff briefs between sign-ins. |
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
