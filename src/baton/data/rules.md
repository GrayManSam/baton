## Workflows across account switches (baton)
- If the Claude login changes during a session, Claude Code by default refuses that session's requests until the user sends a message to choose the account, and agents in flight at that moment fail. The owner can turn that confirmation off (cswap 1.6+: `cswap config set claude.disableAccountDialog true`, which sets `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1`); `baton doctor` shows which is in force. Never get around the check any other way, and never change that setting yourself.
- Saved workflows use the baton kit (`baton apply FILE.js`): `step()` in place of `agent()`, and `stepParallel()` / `stepPipeline()` in place of `parallel()` / `pipeline()` (native `parallel`/`pipeline` swallow step errors into `null` and let QA/integration run on missing builds). Start every saved workflow with `args.runId` (for example `2026-01-31-docs-pass`).
- If a workflow uses `isolation: 'worktree'`, keep the main session `cd`'d inside the target git repo for the entire run (Claude Code resolves worktrees against the live session `cwd` when each agent spawns, not when the workflow started). Clean up colliding worktrees/branches before resuming (`baton doctor` checks both).
- After an account switch, and on the first turn of a session, look for interrupted runs (`baton resume` and `baton runs`), then resume them without asking:
  - Same session: `Workflow({scriptPath, resumeFromRunId})`. Stop the old run first if it is still running. If it uses worktree isolation, `cd` into the git repo first.
  - New session or another account: run the same workflow again with the same `args.runId`. Finished steps are reused from their checkpoints.
- Keep the worktrees and outputs of long runs outside `/tmp/.../scratchpad`, so they survive a new session or a reboot.

## Account moves and context (baton)
- Compact before a planned account move, on the old account. Never compact right after a move: the new account's prompt cache is cold, so the compaction pays full price for the whole context.
- After an account switch notice, prefer `/clear` plus the handoff brief (`baton brief show`) over continuing a long conversation. Write the brief first with `/baton-handoff` if the session is still usable.
- Run long autonomous work on an account your switcher will not move, so a switch cannot interrupt it halfway.
- Orchestrate, don't read: let workflow steps and subagents read large files and logs, and keep only their conclusions in the main conversation.
- Return paths, not payloads: steps and subagents write large results to files and return the path plus a short summary.
