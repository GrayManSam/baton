# Codex review workbooks

Each JSON workbook runs a four-step review in the repository where you start
Baton. Intake identifies the task, two specialists independently review it,
then a final worker checks their findings against the acceptance criteria.
Ten workbooks adapt Claude review stages. The agentic systems workbook reviews orchestration itself. They
leave branch creation, implementation, test execution and release to the
coordinator. No Claude or Antigravity runtime is required.

## Install and preview

Baton bundles the catalog. Use a built-in directly or export a copy for editing.

```sh
books="${XDG_DATA_HOME:-$HOME/.local/share}/baton/workbooks"
mkdir -p "$books"
baton workbooks
test -e "$books/software-factory-pass.json" || baton workbooks software-factory-pass > "$books/software-factory-pass.json"
baton swarm "$books/software-factory-pass.json" --run-id demo-01 --dry-run
```

## Run a review

Change to the target Git checkout. For a focused review, add a local
`BATON_TASK.md` describing the goal, scope and criteria. For example,

> Review the cart subtotal change in src/cart. Verify that empty carts
> show zero and that rounding happens once per order. Exclude tax rules.

Otherwise intake uses the current diff and project documentation. Inspect the
workbook before running. Each uncached step starts a read-only `codex exec`
worker using your Codex login and may consume quota. Results are stored locally.

```sh
books="${XDG_DATA_HOME:-$HOME/.local/share}/baton/workbooks"
baton swarm "$books/software-factory-pass.json" --run-id cart-subtotal-01 --width 2
```

Repeat the command after an interruption. Keep the workbook path, contents,
checkout and task unchanged. Choose a new run ID after changing any inputs,
including working files. Baton checks workbook contents, path, working directory
and BATON_TASK.md. Git input checks are described below. Read the JSON `verdict` before proceeding. A completed
run can still report failed criteria or missing evidence.

## Choose a review

| File stem | Independent reviews |
|---|---|
| agentic-systems-pass | Delegation boundaries and failure recovery |
| software-factory-pass | Interface compatibility and regression coverage |
| site-design-pass | Visual hierarchy and accessibility |
| hardware-firmware-pass | Protocol compatibility and offline test coverage |
| physics-lab-pass | Dimensional analysis and replication evidence |
| mathematics-pass | Proof audit and counterexamples |
| computer-science-pass | Algorithm complexity and benchmark quality |
| research-thesis-pass | Evidence and argument structure |
| security-assessment-pass | Defensive policy and compliance records |
| simulation-twin-pass | Numerical verification and model validation |
| aerospace-vehicles-pass | Civil aviation requirements and environmental reporting |

## Author a workbook

Copy an example and give it a distinct `workflow` name. Every step needs a
unique `label` and a nonempty `prompt`. List prior labels in `needs` to wait
for their results and include them as data. Independent steps can run together
up to `--width` (1–8). Use letters, digits, periods, underscores and hyphens
for names and run IDs, starting with a letter or digit, at most 96 characters.
Validate the edited file with `--dry-run` before starting workers.

## Native Codex relay

Use one trusted coordinator when the host provides its own subagents.
The coordinator manages worker identity, permissions and dispatch. Baton
prints pending prompts as JSON and validates checkpoint keys and dependencies.
A key links an answer to a request. It does not authenticate the author.

```sh
baton swarm @agentic-systems-pass --run-id native-01 --width 2 --relay
# Give the assigned worker the workflow ID, run ID and one returned key.
baton worker codex-agentic-systems-pass native-01 "$key"
# Worker stages the answer on stdin and returns its digest to the coordinator.
baton worker codex-agentic-systems-pass native-01 "$key" --report < "$answer_file"
# Coordinator checks the draft and compares its digest with the worker's reply.
baton worker codex-agentic-systems-pass native-01 "$key" --inspect
baton worker codex-agentic-systems-pass native-01 "$key" --accept "$digest"
```

Workers can pipe text directly into `--report`. Keep any answer files outside
the checkout. The original working directory and shared run storage must be
available to the worker. If the worker lacks storage access, the coordinator
can still pipe a reviewed answer into the original swarm command with
`--relay --submit KEY` when no draft exists.

A draft is private working data in the run directory. Review any
`pending_review` request before redispatch. Use `--reject "$digest"` to remove
that draft and reopen the task. For a damaged draft, `--inspect` reports its
digest and `--reject` with that digest moves the unreadable file into
quarantine. Use `baton watch --assistant codex --once` to see draft counts. A digest verifies content only. Anyone with
write access to the same local account can act as coordinator. A reported
thread ID is advisory. Check the worker response in the host session as well.

Dispatch each outstanding request
once, even if repeated polls list it again. Verify the source and evidence
before accepting each answer. The next batch appears when the current batch
finishes. Resume from the same folder with the original width and run ID.
To continue an interrupted direct run through native agents, use the original
workbook and run ID with `--take-over` once. This keeps successful checkpoints
and emits the first unanswered batch. Use `--relay` thereafter. Switching
back to direct execution requires a new run ID. This Codex protocol is
separate from the Claude `baton relay` command.

Git runs check HEAD, the index and modified or nonignored untracked files.
Baton hashes these inputs locally. Changes in ignored files, external services
and nested repositories may go undetected. Start a new run after any such
change. A completed run means every answer was recorded. The coordinator
still decides whether the evidence supports acceptance.
