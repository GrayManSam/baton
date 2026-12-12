## Workflows across account switches (baton)
- If the Claude login changes during a session, Claude Code refuses that session's requests until the user sends a message to choose the account. Agents in flight at that moment fail. Do not try to get around that check.
- Saved workflows use the baton kit: `step()` in place of `agent()`. Start every saved workflow with `args.runId` (for example `2026-01-31-docs-pass`). Each finished step is checkpointed, and `baton runs` lists runs.
- After an account switch, and on the first turn of a session, look for interrupted runs (failed or stopped workflow tasks in this session, and `baton runs`), then resume them without asking:
  - Same session: `Workflow({scriptPath, resumeFromRunId})`. Stop the old run first if it is still running. If it uses worktree isolation, `cd` into a git repo first.
  - New session or another account: run the same workflow again with the same `args.runId`. Finished steps are reused from their checkpoints.
- Keep the worktrees and outputs of long runs outside the session scratchpad, so they survive a new session or a reboot.

## Account moves and context (baton)
- Compact before a planned account move, on the old account. Never compact right after a move: the new account's prompt cache is cold, so the compaction pays full price for the whole context.
- After an account switch notice, prefer `/clear` plus the handoff brief (`baton brief show`) over continuing a long conversation. Write the brief first with `/baton-handoff` if the session is still usable.
- Run long autonomous work on an account your switcher will not move, so a switch cannot interrupt it halfway.
- Orchestrate, don't read: let workflow steps and subagents read large files and logs, and keep only their conclusions in the main conversation.
- Return paths, not payloads: steps and subagents write large results to files and return the path plus a short summary.
