# Changelog

## 0.0.1a (unreleased)

First alpha.

- The kit: `step()` checkpoints keyed by `args.runId`, with one retry. Empty results and limit or account notices count as failures.
- `baton apply` injects or refreshes the kit and bakes in the workflow name (the workflow runtime strips `meta` at run time).
- `baton runs` lists runs and checkpoints.
- `baton rules [--write]` prints the resume rules, or adds them to `CLAUDE.md`.
- `baton kit` prints the kit.
