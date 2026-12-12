---
name: baton-handoff
description: Write the handoff brief for this project so a fresh session (on any account or assistant) can pick up the work without the old transcript. Use at the end of a phase, before a planned account switch or /clear, when warned that the context is large, or when the user asks for a handoff.
---

# Write the handoff brief

A fresh session will read this brief instead of the transcript. Keep it under
2,000 tokens. Write facts, not narrative.

1. Refresh the mechanical snapshot (files edited, workflow runs, tasks, git):

   ```sh
   baton brief snap --json
   ```

   Read its output. Also run `baton brief show` to see the previous brief, if
   there is one, and carry forward what is still true.

2. Write these sections, in this order, and nothing else. Leave out a section
   that would be empty.

   ```markdown
   ## Goal
   1-3 lines: what "done" means.
   ## State
   1-5 lines: where the work is and what has been verified (by running it).
   ## Decisions
   - decision -- reason (newest first, at most 10)
   ## Open tasks
   - [ ] the very next action first, then the rest in order
   ## Don't redo
   - what was tried and failed -- one-line reason
   ## Owner said
   - short constraints the user stated in this session, verbatim, that are not in CLAUDE.md
   ```

   Do not write Runs, Files or Repo sections: baton adds them from the
   snapshot. Never include credentials, tokens, account emails or secrets.

3. Store it (baton merges the snapshot, caps the size at 8 KB and keeps the
   previous brief in an archive):

   ```sh
   baton brief write <<'BRIEF'
   ## Goal
   ...
   BRIEF
   ```

   If baton reports that it cut the brief, shorten it and write it again.

4. Reply with the path baton printed and one line on what the next session
   should do first.
