# Google review workflows

Use `baton workbooks` to see the review catalog. Begin in the target checkout.
Put the goal and acceptance criteria in `BATON_TASK.md` or let intake use the
current diff. Keep credentials out of the task, findings and handoff brief.
The two independent reviews start after intake. A final worker reconciles
their findings. Inspect the evidence before making changes.

## Antigravity CLI

Baton installs self-contained Python scripts in
`~/.gemini/config/workflows/`. Preview and validate them with

```sh
baton agy-workbooks @software-factory-pass
baton agy-workbooks --write
baton lint --strict ~/.gemini/config/workflows/agy-*.py
baton doctor --assistant agy
```

In Antigravity, request the following [dynamic workflow](https://antigravity.google/docs/dynamic-workflows/).

> /run-workflow Run ~/.gemini/config/workflows/agy-software-factory-pass.py in this checkout with Args {"runId":"review-01"}. Use the saved script unchanged.

Review the script and the host approval prompt. The script uses two concurrent
research agents at most. A file lock prevents two copies from running under
the same ID. A changed workbook, task file, working directory or arguments
requires a new ID. Use a fresh ID after other source changes as well.
Baton preserves edited scripts on reinstall. To compare local edits against
a fresh copy, use `baton agy-workbooks --write --directory DIR` in a new folder.

Antigravity uses `~/.gemini/config/GEMINI.md`, the baton-handoff skill and
[hooks.json](https://antigravity.google/docs/hooks/). SessionStart injects
recent context. Stop snapshots the parent conversation. Hook timeouts use
seconds. Child conversations do not replace the parent handoff.

## Gemini CLI

Gemini CLI uses `~/.gemini/GEMINI.md`, the baton-gemini-handoff skill and
[settings.json hooks](https://geminicli.com/docs/hooks/reference/).
SessionStart supplies context. AfterAgent and PreCompress save snapshots.
Timeouts use milliseconds. Start a new Gemini session after installation.
Check skill discovery with `gemini skills list --all`.

```sh
baton doctor --assistant gemini
baton swarm @software-factory-pass --assistant gemini --run-id review-01 --dry-run
baton swarm @software-factory-pass --assistant gemini --run-id review-01 --width 2
```

Live steps use the existing Gemini login, [headless JSON output](https://geminicli.com/docs/cli/headless/)
and plan mode. Review external integrations separately. Workers receive
prompts on stdin and skip Baton handoff hooks. Empty answers, error envelopes,
invalid JSON, quota messages and unsuccessful exits cannot become checkpoints.
Bundled runs use a `gemini-` workflow prefix. Custom JSON files use their
declared workflow name. Pick a unique run ID for each host.

For a trusted native coordinator, add `--relay` or use `--auto` to choose
relay when a known local blocker exists. The coordinator dispatches workers,
reviews drafts and accepts answers as described in the
[relay guide](codex/README.md#native-codex-relay). Include `--assistant gemini`
on swarm commands. Use the full workflow ID, for example
`gemini-software-factory-pass`, with `baton worker`.

## Recover and verify

```sh
baton watch --assistant agy --once --all
baton watch --assistant gemini --once --all
baton resume --assistant agy
baton resume --assistant gemini
```

Wait for access to return after a quota interruption. Keep the same run ID
and original inputs to reuse successful work. Check partial changes before
restarting older scripts that have no run ID. The Antigravity monitor uses
Baton metadata from instrumented scripts. Gemini readiness estimates use the
last recorded input count because the chat format may omit compaction markers.
A passing setup check does not verify model access or host approval.
