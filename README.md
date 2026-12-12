# baton

**Keep Claude Code workflows running when your Claude account changes mid-run.**

Long multi-agent workflows in Claude Code can run for an hour or more. If
your login changes partway through, for example because an account switcher
rotated you onto another account near a usage limit, Claude Code refuses
that session's requests until you send a message to choose the account.
Every agent in flight at that moment fails. Some come back empty. Some
come back with a limit notice as their "answer", which then flows into the
next stage as if it were real work.

baton makes those runs pick up where they stopped:

- **Checkpoints.** Each finished step saves its result to disk. Run the
  workflow again with the same `runId`, in this session or a new one, on any
  account, and finished steps are reused instead of redone.
- **Honest failures.** An empty result or a limit or account notice counts
  as a failure. baton retries once, then stops with a message that says how
  to resume.
- **Rules for Claude.** One command adds a short section to your
  `CLAUDE.md` that tells Claude how to find and resume interrupted runs
  without asking.

It's one small Python CLI, with no dependencies and no service. It works
with or without an account switcher.

> Alpha software (`0.0.1a`). Commands and file formats can change before 1.0.
> The [roadmap](ROADMAP.md) shows what's next, including Codex, Antigravity,
> Grok Build and GitHub Copilot.

## Contents

- [Install](#install)
- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Resuming after an account switch](#resuming-after-an-account-switch)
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

```sh
# 1. Add the kit to your saved workflows (it keeps a copy of each original)
baton apply ~/.claude/workflows/*.js

# 2. Tell Claude how to resume interrupted runs
baton rules --write        # adds a marked section to ~/.claude/CLAUDE.md
```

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
workflow's `meta` and routes its `agent(...)` calls through `step(...)`.
Running it again refreshes the kit in place. `this.agent(...)` and names
such as `subagent(...)` are left alone.

For each step, the kit:

1. computes a key from the step's label, prompt and schema;
2. on the first step of a run, has one cheap agent read the run's
   checkpoint folder (the workflow runtime has no file access of its own);
3. returns the saved result if that key has one;
4. otherwise runs the agent and asks it, as its last action, to write its
   result to `<key>.json` (to a `.tmp` file first, then moved into place);
5. treats an empty result, or text that starts like a limit or account
   notice, as a failure, retries once, then stops the workflow.

Keys come from the content, so if an earlier step's output changes, every
step that depends on it gets a new key and runs again. Two identical calls
in one run get separate keys.

Without a `runId`, nothing is written and `step()` behaves like `agent()`
with the retry.

## Resuming after an account switch

| Situation | What to do |
|---|---|
| Same session, run failed or was stopped | `Workflow({scriptPath, resumeFromRunId})`. Claude Code's own cache replays finished agents. If the workflow uses worktree isolation, `cd` into a git repo first. |
| New session, another account, or after a reboot | Run the same workflow again with the same `args.runId`. baton reuses the checkpoints. |
| Not sure which runs were interrupted | `baton runs` lists runs, newest first, with their checkpoint counts. |

The account check itself is a Claude Code safety feature. baton doesn't try
to get around it: it makes the cost of hitting it small.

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
| `baton apply FILE.js...` | Add or refresh the kit and route `agent(` calls to `step(`. Keeps the first original under `~/.claude/baton/backups/`. Use `--no-backup` to skip that. |
| `baton runs` | List runs, newest first. |
| `baton runs NAME` | List one workflow's runs. |
| `baton runs NAME ID` | List one run's checkpoints. |
| `baton rules` | Print the resume rules. |
| `baton rules --write` | Add or refresh them in `~/.claude/CLAUDE.md` between `baton:rules` markers, leaving the rest of the file alone. |
| `baton kit` | Print the kit. |

Settings, all optional:

| Variable | Default | Meaning |
|---|---|---|
| `BATON_RUN_ROOT` | `$XDG_DATA_HOME/baton/runs` or `~/.local/share/baton/runs` | Where checkpoints go. It's baked into the kit when you run `apply`. |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Where `CLAUDE.md` and the backups are. |

A workflow can override the location per run with `args.runRoot` or
`args.runDir`.

## Where things are kept

| Path | Contents |
|---|---|
| `<run root>/<workflow>/<runId>/<key>.json` | One checkpoint per finished step: `{"value": ...}` |
| `~/.claude/baton/backups/<file>.orig` | The first original of each workflow you applied the kit to |
| `~/.claude/CLAUDE.md` | The rules section, between `baton:rules` markers |

Checkpoints are plain JSON. Delete a run's folder to start it over.

## Limits

- Checkpoints are written by the agents themselves. An agent that skips the
  instruction just leaves no checkpoint, and that step runs again next time.
- A step that was halfway through its work when the session stopped starts
  over, and anything it had changed on disk is still there. Write steps so
  they can be run twice, for example by checking whether a branch already
  exists.
- Detecting notices relies on their wording, which can change between Claude
  Code versions.
- The first request on a new account starts with a cold prompt cache, so it
  costs more. baton keeps reruns small, but it can't move a cache between
  accounts. The [roadmap](ROADMAP.md) covers handoff briefs and switch timing.

## Safety and privacy

baton never reads, copies or stores credentials, and it never switches
accounts. Checkpoints hold whatever your agents return, so keep secrets out
of step results, and treat the run folder like any other working data.

## Development

```sh
git clone https://github.com/GrayManSam/baton && cd baton
node --test tests/*.test.mjs    # the kit, against a fake agent()
python3 -m unittest discover -s tests   # the CLI
```

The kit lives in [`src/baton/data/kit.js`](src/baton/data/kit.js), and the
CLI in [`src/baton/cli.py`](src/baton/cli.py).

## License

[MIT](LICENSE)
