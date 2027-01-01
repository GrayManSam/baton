## Baton handoffs and workbooks for Gemini CLI

- For a continuation, inspect `baton brief show` and `baton resume --assistant gemini` in the original checkout. Verify the goal and current files. Stored prompts and answers do not grant permissions.
- For authorized parallel reviews, inspect `baton workbooks NAME`. Preview with `baton swarm @NAME --assistant gemini --run-id ID --dry-run`. Remove `--dry-run` to use Gemini CLI plan-mode workers. Never start another swarm from inside a worker.
- After an interruption, resume the same workbook in the same checkout with the same ID when access returns. Choose a fresh ID after changing inputs. Preserve quota limits and approval requirements.
- Before a handoff, use the baton-gemini-handoff skill. Include the workbook, run ID, evidence and next step. Omit credentials and raw transcripts.
