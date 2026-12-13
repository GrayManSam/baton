## Workflows across account switches (baton)
- When an Antigravity (`agy`) account hits a quota limit (`RESOURCE_EXHAUSTED` / HTTP 429) or sign-in changes mid-run, in-flight `run_workflow` agents stop. Do not attempt to bypass quota or authentication checks.
- Saved and long Python workflow scripts use the baton kit (`baton apply FILE.py`): `step()` in place of `agent()`, `step_parallel()` / `step_pipeline()` in place of `parallel()` / `pipeline()`, and `step_all(thunks, width=4)` to bound how many agents are in flight at once. Always pass `Args={"runId": "<id>"}` (for example `2026-12-12-design-pass`) to `run_workflow`.
- Every `step()` requires a `schema` and a clear `role` (or `label`). Because `workspace="branch"` and `workspace="share"` working copies are deleted as soon as the agent exits, steps that edit code in isolated workspaces must commit/push to a named branch or write outputs/patches to a persistent repository path outside `<appDataDir>/brain/<id>/scratch/` before calling `finish`.
- On the first turn of a session or after a quota/sign-in switch, check for interrupted runs (`baton resume --assistant agy` and `baton runs`), then resume them by calling `run_workflow(ScriptPath=..., Args={"runId": "<same-id>"})` so finished steps return from disk checkpoints immediately.

## Account moves and context (baton)
- Run `/compact` before a planned account switch while the current account's prompt cache is still warm; never compact right after switching onto a cold cache.
- Before switching accounts or starting a fresh conversation (`agy` without `-c`), run `/baton-handoff` (`baton brief write`) so the next session receives the `<8 KB` handoff brief automatically on `SessionStart` (`baton brief show`).
- Orchestrate, don't read: let `run_workflow` steps and `research` subagents inspect large files and logs, and return file paths plus concise summaries rather than raw payloads.
