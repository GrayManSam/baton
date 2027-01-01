<p align="center">
  <img src="docs/assets/banner.png" alt="baton: pixel-art runners on a track. A purple runner whose usage meter is full hands a brass baton to a fresh blue runner, saved checkpoints with green ticks stand behind them, and two more runners wait in their lanes" width="760">
</p>

# baton

**Keep Claude Code, Codex, Gemini CLI and Antigravity (`agy`) workflows running when your account changes or hits a quota limit mid-run.**

Long multi-agent workflows in Claude Code and Antigravity (`agy`) can run for an hour or more. If
your login changes partway through, or an account hits a usage/quota limit
(`RESOURCE_EXHAUSTED` / HTTP 429), in-flight agents stop, come back empty, or
return a limit notice as if it were real work.

baton makes those runs pick up where they stopped:

- **Checkpoints.** Each finished step saves its result to disk under one shared
  format (`<run root>/<workflow>/<runId>/<key>.json`). Run the workflow again
  with the same `runId`, in this session or a new one, on any account, and
  finished steps are reused instead of redone.
- **Honest failures.** An empty result, a quota/HTTP 429 error, or a limit or
  account notice never counts as a result. In Claude Code workflows these are
  interruptions: the step restarts, up to 5 times, and is told to continue its
  partial work. Real errors retry once. Then baton stops with a message that
  says how to resume.
- **Rules for Claude and Antigravity.** One command adds a short section to your
  `CLAUDE.md` or `GEMINI.md` that tells the assistant how to find and resume
  interrupted runs without asking.
- **Handoff briefs.** A short note, under 8 KB, that a fresh session reads
  instead of the old transcript: the goal, decisions, open tasks, and the
  runs and files the session touched. Hooks keep the mechanical part up to
  date for free in both Claude Code (`settings.json`) and Antigravity
  (`hooks.json`), and a new session picks the brief up on its own.

It's one small Python CLI, with no dependencies and no service. It works
with or without an account switcher.

> Alpha software (`0.0.8a`). Commands and file formats can change before 1.0.
> The [roadmap](ROADMAP.md) shows what's next, including Grok Build
> and GitHub Copilot.

## Contents

- [Install](#install)
- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Resuming a run after a switch](#resuming-a-run-after-a-switch)
- [Watch every run](#watch-every-run-baton-watch)
- [Limiting what a switch can kill](#limiting-what-a-switch-can-kill)
- [Linting and diagnosing runs](#linting-and-diagnosing-runs)
- [Hand off to a fresh session](#hand-off-to-a-fresh-session)
- [Install the hooks](#install-the-hooks)
- [Rules Claude follows](#rules-claude-follows)
- [Using it with cswap or First Chair](#using-it-with-cswap-or-first-chair)
- [Command reference](#command-reference)
- [Where things are kept](#where-things-are-kept)
- [Limits](#limits)
- [Safety and privacy](#safety-and-privacy)
- [Development](#development)

## Install

You need Python 3.10 or newer and
[Claude Code](https://docs.claude.com/en/docs/claude-code) with workflows
available.

```sh
pipx install 'git+https://github.com/GrayManSam/baton'
# or
uv tool install --prerelease allow 'git+https://github.com/GrayManSam/baton'

baton --version
```

baton runs on Linux and macOS.

## Quick start

### OpenAI Codex (JSON workbooks)

Use the Codex CLI with your existing login. In a trusted repository, run

```sh
codex login status
baton workbooks
baton workbooks agentic-systems-pass
baton swarm @agentic-systems-pass --run-id review-01 --dry-run
```

Remove `--dry-run` to launch workers. Each step invokes
[`codex exec`](https://developers.openai.com/codex/noninteractive/) with
`--ephemeral --sandbox read-only`. The default width is two. Workers can
consume quota. Check the configured MCP servers and hooks separately since
the shell sandbox does not limit external services. Only run reviewed workbooks.
See the [workbook catalog and authoring guide](examples/codex/README.md).

When a native coordinator is available, add `--auto` to select relay mode
if the CLI is missing, its home is read-only or the sandbox reports network
access disabled. A waiting JSON response requires the coordinator to dispatch
each pending prompt. Use [worker handoffs](examples/codex/README.md#native-codex-relay) to stage, review and accept answers by digest. The default direct mode
reports known blockers before launching a new run. No mode copies credentials.

View checkpoint counts and run state with `baton watch --assistant codex --once`.
Add `--all` for completed runs or omit `--once` for live updates.
The Codex view reads local metadata without querying Claude accounts.

For handoffs, choose **one** installation scope. This example installs into
the current repository. Omit `--project .` for user-wide configuration.
Omit `--write` to preview target paths. Skip installation if this checkout already contains the files.

```sh
baton codex-setup --project . --write
baton doctor --assistant codex --json
```

Baton updates [AGENTS.md](https://developers.openai.com/codex/guides/agents-md)
(or an active override), [.agents/skills/baton-handoff](https://developers.openai.com/codex/skills/)
and [.codex/hooks.json](https://developers.openai.com/codex/hooks/).
User-wide rules and hooks follow `CODEX_HOME`, defaulting to `~/.codex`.
The user skill lives in `~/.agents/skills`. Start a new trusted Codex session,
review the four commands in `/hooks` and invoke `$baton-handoff` before a switch.
Doctor checks files. It cannot confirm hook trust or connectivity.

Use `baton resume --assistant codex` in the original working directory after
an interruption. Rerun the printed command to reuse successful steps. A worker
failure or 30-minute timeout stops the batch after its other workers finish.
Baton does not automatically retry Codex requests. A workbook run and a
`codex resume SESSION_ID` chat have separate identifiers. Rollout parsing is
best effort. Snapshots include recognized patch events, linked workbook runs
and git state. Record shell edits and outstanding tasks in the handoff.

### Claude Code (`.js` workflows)

```sh
# 1. Add the kit to your saved workflows (it keeps a copy of each original)
baton apply ~/.claude/workflows/*.js

# 2. Tell Claude how to resume interrupted runs
baton rules --write        # adds a marked section to ~/.claude/CLAUDE.md

# 3. Optional: handoff briefs for fresh sessions
baton skill --write        # installs the /baton-handoff skill
baton hooks --write        # merges SessionStart/UserPromptSubmit/Stop/PreCompact/PostCompact into ~/.claude/settings.json
```

### Antigravity CLI and Gemini CLI

Both hosts can run the same eleven review workbooks. They use different
configuration directories, event names and worker protocols. Install only
the integrations you use. See [Google host setup and recovery](examples/google.md).

```sh
baton rules --assistant agy --write
baton skill --assistant agy --write
baton hooks --assistant agy --write
baton agy-workbooks --write
baton doctor --assistant agy

baton rules --assistant gemini --write
baton skill --assistant gemini --write
baton hooks --assistant gemini --write
baton doctor --assistant gemini
baton swarm @agentic-systems-pass --assistant gemini --run-id review-01 --dry-run
```

Use `baton apply FILE.py` on your own Antigravity Python workflows.
The generated review scripts already include the kit.

### Claude example

From then on, start saved workflows with a run ID:

> run the docs-pass workflow with runId 2026-01-31-docs

If the run is interrupted, ask Claude to resume it, or just send any message.
The rules tell Claude to look for interrupted runs first.

To see it work, try [`examples/relay-demo.js`](examples/relay-demo.js):
apply the kit to a copy and run it twice with the same `runId`. In our test,
the first run used four agents and about 126k tokens. The second used one
agent (the ledger reader) and about 31k tokens, and returned the same result.

## How it works

`baton apply` inserts a small block of JavaScript, the kit, after the
workflow's `meta` and routes its `agent(...)`, `parallel(...)` and
`pipeline(...)` calls through `step(...)`, `stepParallel(...)` and
`stepPipeline(...)`. Running it again refreshes the kit in place.
`this.agent(...)` and names such as `subagent(...)` are left alone.

Why wrap `parallel` and `pipeline` too? In Claude Code's workflow runtime,
native `parallel()` and `pipeline()` swallow any thrown error into `null` so
the workflow keeps going — which lets downstream integration or QA stages run
even when parallel builders died on a worktree collision or an account switch.
`stepParallel()` and `stepPipeline()` wait for in-flight siblings to settle
and then rethrow the step failure so the run stops cleanly and can be resumed.

For each step, the kit:

1. computes a key from the step's label, prompt and schema;
2. on the first step of a run, has one cheap agent read the run's
   checkpoint folder (the workflow runtime has no file access of its own);
3. returns the saved result if that key has one;
4. otherwise runs the agent and asks it, as its last action, to write its
   result to `<key>.json` (to a `.tmp` file first, then moved into place);
5. treats an empty result, or a limit or account notice, as an interruption:
   it restarts the step (up to 5 times) and tells the agent to continue any
   partial work. Other errors retry once, then stop the workflow. After a login
   change Claude Code holds new agents until you send a message; the kit waits
   for that. (The Antigravity kit retries once in both cases.)

Keys come from the content, so if an earlier step's output changes, every
step that depends on it gets a new key and runs again. Two identical calls
in one run get separate keys.

Without a `runId`, nothing is written and `step()` behaves like `agent()`
with the retry.

The ledger reader also writes `_run.json` in the run folder the first time
it runs: the workflow name, the `runId`, a hash of the args and the start
time. It is written by the same agent call, so it costs nothing extra.
(The workflow runtime has no clock, so the time comes from that command.)

When a step returns more than 8,000 characters, the kit logs a warning that
names the step. The step still succeeds. Big results fill the
orchestrating conversation, and that is the context a switch makes
expensive. Set `maxResultChars` in a step's options to change the limit, or
to `0` to turn the warning off.

## Resuming a run after a switch

| Situation | What to do |
|---|---|
| Same session, run failed or was stopped | `Workflow({scriptPath, resumeFromRunId})`. Claude Code's own cache replays finished agents. If the workflow uses worktree isolation, `cd` into a git repo first. |
| New session, another account, or after a reboot | Run the same workflow again with the same `args.runId`. baton reuses the checkpoints. |
| Not sure which runs were interrupted | `baton runs` lists runs, newest first, with their checkpoint counts. |
| You know the run, not the call | `baton runs NAME ID --resume-hint` prints the exact call. |

When a step gives up, the error message now names both commands to run
next: `baton runs NAME ID --resume-hint` and `baton brief show`.

`--resume-hint` looks for the script path in the handoff snapshots first,
then in `~/.claude/workflows/`. For example:

```text
# docs-pass 2026-01-31-docs: 3 checkpoint(s) in ~/.local/share/baton/runs/docs-pass/2026-01-31-docs
# New session or another account (finished steps are reused):
Workflow({scriptPath: "~/.claude/workflows/docs-pass.js", args: {runId: "2026-01-31-docs"}})
# Same session, if Claude Code still has the run:
Workflow({scriptPath: "~/.claude/workflows/docs-pass.js", resumeFromRunId: "wf_..."})
# Brief: ~/.local/state/baton/briefs/<project>/latest.md  (baton brief show)
```

The "same session" line appears only when a snapshot saw that run's own ID.

The account check itself is a Claude Code safety feature. baton doesn't try
to get around it: it makes the cost of hitting it small.

## Long runs without pauses: `baton relay`

```sh
baton relay start --script ~/.claude/workflows/x.js --run-id 2026-12-13-x --args '{"change": "..."}' --cwd ~/repo
baton relay status
```

The relay runs the workflow in a headless Claude Code session pinned to one account with `cswap run N --require-session`, so a global account switch never pauses it. Before the pinned account runs out (`--handoff`, default 95 % of the 5-hour window; `--weekly-max`, default 98 %), the relay stops that session and starts the same workflow with the same `runId` on the account with the most headroom; checkpoints make it a resume. If no other account can take over, the session keeps going until 99 % instead of stopping, so the run never sits idle while its account still has room. A new session only starts on an account under `--start-below` (default 85 %). To keep an account free for your own chats, cap it in `~/.config/baton/relay.json`, for example `{"weeklyCaps": {"13": 50}}`: relays never start on it past 50 % of its weekly limit and leave it when it gets there. Relays reread the file at every check. Run it under `systemd-run --user` (or tmux) so it outlives your terminal. It needs cswap and the baton kit in the script.

```mermaid
sequenceDiagram
    participant R as baton relay
    participant A as Session on account 3
    participant B as Session on account 7
    R->>A: cswap run 3: run the workflow (runId X)
    A-->>R: steps finish, each saved as a checkpoint
    Note over R,A: account 3 reaches 95 % of its 5-hour window
    R->>A: stop
    R->>B: cswap run 7: same workflow, same runId X
    Note over B: saved results are already in the script, so finished steps return at once
    B-->>R: the remaining steps run, then RELAY-DONE
```

- **No 10-minute cut-off.** A headless session ends its turn once the workflow starts, and Claude Code then stops background work after 10 minutes by default. Relay sessions run with `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0`, so long steps finish.
- **Cheap hand-offs.** The relay embeds the run's saved results, compressed, in the copy of the script it launches, so finished steps come back without spending tokens.
- **Only measurable accounts.** An account cswap cannot measure (an expired login, no usage reading) is never picked, and if `cswap list` fails for a moment a waiting relay tries again.

## Run heavy commands elsewhere: `baton offload`

Agents run builds, test suites and headless browsers wherever they are, and a laptop running several of them at once slows to a crawl. `baton offload` sends that work to a bigger machine you can reach over ssh.

```sh
baton offload run --back test-results -- npm test   # sync this folder, run there, copy test-results back
baton offload check npx playwright test             # heavy: offloaded  (rule ...)
baton offload install                               # add the PreToolUse hook to ~/.claude/settings.json
baton offload log -n 50                             # what the hook routed, and why
```

Configure the machine in `~/.config/baton/offload.json`, and override it per repository with a `.baton-offload.json` at the repo root (lists add up; `host` and `enabled` replace):

```json
{"host": "buildbox", "remoteDir": "baton-offload", "enabled": true,
 "heavy": ["\\bmy-sim\\b"], "light": ["\\bwest build\\b"]}
```

- **What counts as heavy** (built in): JS/TS installs, builds, type-checks and test runners (npm/pnpm/yarn install|ci|build|test, vite, astro, next, storybook, tsc -b/--noEmit, vitest, jest, Playwright, Lighthouse); Python suites and installs (pytest, uv sync, pip install -r, executed notebooks); Rust, Go and C builds (cargo, go ./..., cmake --build, make -j, ninja); firmware and electronics (west build/twister, idf.py, kicad-cli ERC/DRC/exports, ngspice -b, Qucs-S); CAD and 3D (blender -b, openscad -o, build123d scripts under `cad/`, FreeCAD headless, usdrecord, ffmpeg, montage); simulation and GIS (OpenFOAM, CalculiX, gmsh, GDAL/ogr2ogr, tippecanoe); container builds and compose stacks.
- **Always local:** git, ls, cat, grep, rg, editors, `baton` and `cswap`, `--version`/`--help`, one pytest test (`file::test`), one vitest/jest file, commands that talk to `localhost`, and any command containing `BATON_OFFLOAD=0`. Each part of a chained or multi-line command is checked separately, and heredoc bodies (scripts and files fed to another program) are ignored.
- **Never wrapped twice:** commands that already use `ssh`, `remote-run`, `cad-remote` or `baton offload` are left alone.
- `run` copies the folder with rsync (skipping `node_modules`, `.venv` and build output), reinstalls Node or uv dependencies on the far side only when the lockfile changed, streams the output, returns the command's own exit code, and copies `--back` folders home even when the command failed. If the host is unreachable or the copy fails, the command runs locally.
- The hook never rewrites or approves a command: it declines that one call and tells the agent the exact `baton offload run -- ...` line to use. With no host, offload disabled, or the host down, it lets everything through.
- Every decision on a heavy command is logged as JSON lines to `~/.local/state/baton/offload.log`.

## Watch every run: `baton watch`

![baton watch: two relayed runs with their account, 5-hour usage bar, hand-offs and running steps, and a third run waiting for an account](docs/assets/watch.svg)

`baton watch` redraws every 2 seconds: each relayed run with its account, usage and hand-offs, the steps running now and what each agent is doing, and the steps just finished. `↺` counts results reloaded from checkpoints. `--once` prints one frame.

## Limiting what a switch can kill

Every step that is running when the account changes fails and has to run
again. Steps that already finished are safe. So the fewer steps in flight,
the less a switch can cost. `stepAll` runs a list of steps in parallel, but
never more than `width` at a time:

```js
const reviews = await stepAll(
  files.map((f) => () => step(`Review ${f}. Write notes to a file and return its path.`, { label: `review:${f}` })),
  { width: 3 },
)
```

Pass functions (`() => step(...)`), not promises, so `stepAll` decides when
each one starts. Results come back in the same order as the list. The
default width is 4. If a step fails, no new ones start, and `stepAll`
throws that step's error once the running ones finish. Checkpoints work as
usual: on a rerun, finished steps return at once.

## Linting and diagnosing runs

Before starting a long run, or after an unexpected failure, three commands
check the setup and inspect Claude Code's workflow journals:

```sh
baton lint ~/.claude/workflows/*.js   # check for raw agent/parallel/pipeline, missing labels, scratchpad paths
baton doctor                          # check hooks, rules, git cwd, leftover wf_* worktrees, and recent run errors
baton resume                          # list interrupted runs and print exact same-session / new-session resume calls
baton ready                           # exit 0 when now is a cheap moment to switch accounts, 2 when busy or cache-warm
```

If a workflow uses `isolation: 'worktree'`, Claude Code resolves worktrees
against the main session's live `cwd` at the moment each agent spawns (not
when the workflow started). Keep the main session inside the git repository
while the workflow runs, and clean up unlocked leftover worktrees if a branch
collides (`baton doctor` flags both).

## Hand off to a fresh session

A long conversation is expensive to carry across an account switch,
because the new account has to read all of it again without a warm cache.
Often the cheaper path is to start fresh: `/clear`, or a new session, plus
a short brief that says where things stand.

**What the brief holds.** Two kinds of section:

- Written by Claude, with the `/baton-handoff` skill: **Goal**, **State**,
  **Decisions** (at most 10; older ones move to `archive.md`),
  **Open tasks** (the next action first), **Don't redo**, and
  **Owner said** (short constraints you gave in the session).
- Filled in by baton from a snapshot of the transcript and git: **Runs**
  (workflow, `runId` and how to resume it), **Files** (the files the
  session wrote or edited, newest first) and **Repo** (folder, branch,
  commit, uncommitted file count, context size).

**How it is made.**

1. `baton brief snap` reads the session's transcript and runs `git`. It
   uses no model tokens and takes well under a second, even on a 70 MB
   transcript. The `Stop`, `PreCompact` and `PostCompact` hooks run it for
   you after every turn.
2. At the end of a phase, before a planned switch, or whenever you ask,
   Claude runs `/baton-handoff`. That writes the sections above (about 2,000
   output tokens) and pipes them to `baton brief write`.
3. `baton brief write` adds the snapshot sections, cuts the brief to 8 KB
   if needed (and says so), keeps the previous brief in `archive/`, and
   saves `latest.md` with an atomic rename.
4. When a new session starts, or after `/clear`, the `SessionStart` hook
   runs `baton brief hook session-start`. If there is a brief for this
   folder or a parent folder, it is less than 24 hours old, and it came from
   a different session, Claude Code adds it to the new session's context.
   It stays silent on `resume` and `compact`.

**When the account moves to another organization.** An account switch (by
cswap, say) can move a running session to an account in another
organization. Claude Code then cannot reuse the session's earlier thinking,
and the new account's prompt cache is cold, so every later turn re-reads the
whole session at full price. The `UserPromptSubmit` hook notices the change
and tells the session once, with the session's size and the brief's age: the
cheap way on is a fresh brief and `/clear`, not another long turn. baton
keeps a small log of the organizations each session ran under, as 8-character
labels from the organization ID; never a name or an email.

**Artifacts.** The snapshot lists every artifact the session published or
edited, with the organization it was made under, and the brief carries them in
an `Artifacts` section. An artifact can only be edited from an account in the
organization that published it, so a session on another account knows to
republish from files or switch back.

```sh
baton skill --write              # install /baton-handoff
baton brief snap --json          # see what the snapshot holds right now
baton brief show                 # read the brief for this folder
codex exec "$(baton brief show --format prompt)"   # hand it to another assistant
```

**Sizes.** A brief is about 2,000 tokens, with a hard cap of 8 KB. A fresh
session also loads its usual system prompt and `CLAUDE.md`. That is much
less than a long transcript, which is often 150,000 tokens or more.

**What is lost.** The reasoning behind choices that nobody wrote down;
exact tool output and file contents (read them again); preferences you
said only in chat, unless they went into **Owner said**; and the half-done
work of agents that were running (only their checkpoints survive).
Uncommitted edits stay on disk, but their purpose lives only in **State**
and **Files**.

Secrets: snapshots and briefs remove text that looks like `sk-...` or
`ghp_...` keys, bearer tokens, and `NAME=value` where the name contains
KEY, TOKEN, SECRET or PASSWORD. It is a safety net, not a guarantee, so
keep secrets out of task names and briefs.

## Install the hooks

```sh
baton hooks            # print the settings
baton hooks --write    # merge them into ~/.claude/settings.json
```

The settings register five hooks:

| Event | Command | What it does |
|---|---|---|
| `SessionStart` (startup, clear) | `baton brief hook session-start` | Adds the brief to a new session's context |
| `UserPromptSubmit` | `baton brief hook prompt` | Tells the session once when its account moved to another organization |
| `Stop` | `baton brief hook stop` | Refreshes the snapshot after each turn |
| `PreCompact` | `baton brief hook pre-compact` | Snapshots before the transcript is compacted |
| `PostCompact` | `baton brief hook post-compact` | Snapshots the compacted state |

`--write` keeps a copy of your settings as `settings.json.baton-backup` (the
first time only), keeps every other key and hook as it was, and adds only
the hooks that are missing, so running it twice changes nothing. If the file
isn't valid JSON, it changes nothing and says why. You can also paste the
printed JSON into the `hooks` section by hand.

The hook commands never block a session: on any error they exit 0 and print
nothing.

## Rules Claude follows

`baton rules --write` adds a short section to `~/.claude/CLAUDE.md`,
between `baton:rules` markers, and refreshes it on later runs. It tells
Claude to:

- start saved workflows with `args.runId`, and resume interrupted runs
  without asking (same session: `resumeFromRunId`; new session: the same
  `runId`);
- compact before a planned account move, never right after one;
- after a switch notice, prefer `/clear` plus the handoff brief over
  carrying a long conversation across;
- run long autonomous work on an account the switcher will not move;
- orchestrate rather than read: leave big files and logs to steps and
  subagents;
- have steps return file paths and short summaries, not payloads.

`baton rules` prints the section without writing it.

## Using it with cswap or First Chair

baton depends on neither, and works alongside both.

- **[cswap](https://github.com/realiti4/claude-swap)** switches Claude
  accounts and can do it automatically near a limit. Every account shares
  `~/.claude`, so the workflows, the kit and the rules are the same on all of
  them. A run that one account started, another can finish.
- **[First Chair](https://github.com/GrayManSam/firstchair)** conducts
  several coding assistants and spreads work across accounts. A First Chair
  worker running Claude Code can use saved workflows with baton the same way.

## Command reference

| Command | What it does |
|---|---|
| `baton apply FILE.js\|FILE.py...` | Add or refresh the JS kit (`.js`) or Python kit (`.py`), routing `agent(`, `parallel(` and `pipeline(` through `step(`, `stepParallel`/`step_parallel` and `stepPipeline`/`step_pipeline`. Keeps the first original under `~/.claude/baton/backups/` or `~/.gemini/baton/backups/`. |
| `baton lint FILE.js\|FILE.py... [--json] [--strict]` | Check Claude (`.js`) or Antigravity (`.py`) workflow scripts for raw `agent`/`parallel`/`pipeline` calls, `JSON.stringify`/`json.dumps` prompt payloads, missing labels/roles/schemas, wide fan-outs and ephemeral scratch paths. |
| `baton agy-workbooks [NAME] [--write]` | Preview or install Antigravity Python review workflows. |
| `baton workbooks [NAME]` | List bundled reviews or print a workbook. |
| `baton swarm FILE.json --run-id ID [--assistant codex\|gemini] [--width N] [--dry-run]` | Run a file or use `@NAME` for a bundled workbook. |
| `baton doctor [--assistant claude\|agy\|gemini\|codex\|all] [--cwd DIR] [--json]` | Diagnose missing hooks/rules/skills, rule file size limits, non-git `cwd`, leftover `.claude/worktrees/wf_*` copies, and root causes in recent Claude or Antigravity workflow runs. |
| `baton resume [--assistant claude\|agy\|gemini\|codex\|all] [--cwd DIR] [--json]` | Find interrupted or checkpointed runs across sessions and print the corresponding workflow or swarm command to resume each one. |
| `baton ready [--assistant claude\|agy\|gemini\|codex\|all] [--json]` | Exit 0 when now is a cheap moment to switch accounts (idle, cold/small context or just compacted), 2 when busy or cache-warm. |
| `baton runs` | List runs, newest first. |
| `baton runs NAME` | List one workflow's runs. |
| `baton runs NAME ID` | List one run's checkpoints. |
| `baton runs NAME ID --resume-hint` | Print the corresponding workflow or swarm command that resumes the run, and the brief's path. |
| `baton brief snap [--assistant auto\|claude\|agy\|gemini\|codex] [--transcript PATH \| --session ID] [--cwd DIR] [--json]` | Snapshot the session's files, runs, tasks and git state from Claude Code, Codex, Gemini CLI or Antigravity transcripts. |
| `baton brief write [--cwd DIR] [--max-bytes 8192]` | Read sections on stdin, add the snapshot sections, and save the brief. |
| `baton brief show [--cwd DIR] [--format md\|prompt\|json]` | Print the brief for this folder or the nearest parent that has one. |
| `baton brief hook EVENT [--assistant auto\|claude\|agy\|gemini\|codex]` | Hook entry point (`session-start`, `stop`, `pre-compact`, `post-compact`, `pre-invocation`). Auto-detects Claude JSON vs Antigravity camelCase protojson. |
| `baton skill [--assistant claude\|agy\|gemini\|codex\|all] [--write]` | Print the `/baton-handoff` skill, or install it to the selected assistant’s skills directory. |
| `baton hooks [--assistant claude\|agy\|gemini\|codex\|all] [--write]` | Print the hook settings, or merge them into the selected assistant’s settings or hooks file. |
| `baton rules [--assistant claude\|agy\|gemini\|codex\|all] [--write]` | Print the resume rules, or add/refresh them in `CLAUDE.md`, `AGENTS.md` or `GEMINI.md` between `baton:rules` markers. |
| `baton kit [--assistant claude\|agy]` | Print the JavaScript (`claude`) or Python (`agy`) workflow kit. |

Settings, all optional:

| Variable | Default | Meaning |
|---|---|---|
| `BATON_RUN_ROOT` | `$XDG_DATA_HOME/baton/runs` or `~/.local/share/baton/runs` | Where checkpoints go. It's baked into the kit when you run `apply`. |
| `BATON_STATE` | `$XDG_STATE_HOME/baton` or `~/.local/state/baton` | Where snapshots and briefs go. |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Where `CLAUDE.md`, `settings.json`, skills, transcripts and Claude backups are. |
| `GEMINI_CONFIG_DIR` | `~/.gemini` | Root Gemini/Antigravity folder (`config/`, `antigravity-cli/`, backups). |
| `AGY_CONFIG_DIR` | `~/.gemini/config` | Where Antigravity `GEMINI.md`, `hooks.json`, `skills/`, and `workflows/` live. |
| `BATON_SLOT` | unset | If set, `brief write` adds it to the brief's title, for example the account slot number. |

A workflow can override the location per run with `args.runRoot` or
`args.runDir`.

## Where things are kept

| Path | Contents |
|---|---|
| `<run root>/<workflow>/<runId>/<key>.json` | One checkpoint per finished step: `{"value": ...}` |
| `~/.claude/baton/backups/<file>.orig` | The first original of each workflow you applied the kit to |
| `<run root>/<workflow>/<runId>/_run.json` | When the run started, and a hash of its args |
| `<state>/briefs/<project>/<session>.snap.json` | The newest snapshot of each session |
| `<state>/briefs/<project>/latest.md` | The current brief; earlier ones are in `archive/` |
| `<state>/orgs/<session>.json` | The organizations a session ran under (8-character labels) and when |
| `~/.claude/CLAUDE.md` | The rules section, between `baton:rules` markers |
| `~/.claude/skills/baton-handoff/SKILL.md` | The handoff skill, after `baton skill --write` |
| `~/.claude/settings.json.baton-backup` | Your settings before the first `baton hooks --write` |

Checkpoints are plain JSON. Delete a run's folder to start it over.
`<project>` is the git top folder (or the current folder) with every
character other than letters and digits turned into `-`, the same rule
Claude Code uses for its `projects` folder.

## Limits

- The Codex coordinator writes checkpoints. In Claude workflows the agents write checkpoints themselves. An agent that skips the
  instruction just leaves no checkpoint, and that step runs again next time.
- A step that was halfway through its work when the session stopped starts
  over, and anything it had changed on disk is still there. Write steps so
  they can be run twice, for example by checking whether a branch already
  exists.
- Detecting notices relies on their wording, which can change between Claude
  Code versions.
- The first request on a new account starts with a cold prompt cache, so it
  costs more. baton keeps reruns small, but it can't move a cache between
  accounts. Handoff briefs make a fresh start cheap instead; the
  [roadmap](ROADMAP.md) covers switch timing.
- The snapshot reads each assistant's transcript format, which is not a public
  interface and can change. Records it doesn't recognise are skipped.

## Safety and privacy

baton never reads, copies or stores credentials, and it never switches
accounts. Checkpoints hold whatever your agents return, so keep secrets out
of step results, and treat the run folder like any other working data.
Snapshots hold file paths, workflow names and task titles from your
transcripts (never file contents or chat text), with obvious secrets
removed. Briefs hold what Claude writes in them.

## Development

```sh
git clone https://github.com/GrayManSam/baton && cd baton
node --test tests/*.test.mjs    # the kit, against a fake agent()
python3 -m unittest discover -s tests   # the CLI, briefs and hooks
```

The kit lives in [`src/baton/data/kit.js`](src/baton/data/kit.js), and the
CLI in [`src/baton/cli.py`](src/baton/cli.py).

The README pictures are drawn by scripts, so they can be redrawn after a change:
`python3 docs/assets/make_banner.py` (needs Pillow) and `python3 docs/assets/make_screens.py`
(needs Rich; it renders `baton watch` from made-up runs, so no real run or account appears).

## License

[MIT](LICENSE)
