# Outside review of computers on demand, round 1

Reviewer: Gemini 4 Hydrogen (High) through the Antigravity CLI, one run, fresh context, in a separate copy of the code.
It was not one of the three builder models' sessions and it did not see the builders' notes. Its answer is in
`G:\pal-wt\review\tmp\review-answer.md` (not committed). The reviewer could read files but not run commands.

Owner rule of 2026-11-22: Gemini only for workers and reviewers; Codex is saved for later.

## Findings

| # | Finding of the reviewer | Verdict after checking | Change |
|---|---|---|---|
| 1 | `pveum acl delete` does not exist, so `rollback --mode purge` cannot remove the ACLs | **Not a defect.** The Proxmox manual lists `pveum acl delete <path> --roles <string>` | The installer now uses the documented option names `--users`, `--tokens`, `--roles` instead of short forms. The simulator accepts only the documented names, so a wrong spelling fails 9 tests |
| 2 | `GET /nodes/{node}/status` (free memory for the quota check) needs `Sys.Audit` on `/nodes/{node}`; the token had no such permission, so every create, reset and quota call would fail with 403 on a real node | **Real blocker** | New read-only role `PALNode-<deployment>` with `Sys.Audit` only, granted to the user and the token on `/nodes/<node>`; shown in the plan, removed by purge. Test checks the role and the ACL; removing the ACL turns the test red |

The reviewer counted 2 blockers. One was real.

## Found by the orchestrator during integration (before the review)

1. Two equal signed requests in the same second had the same signature, and the replay check refused the second one.
   The console's overview and an agent call can do that. Fix: a random nonce in every signed request (plan 2.1).
2. The console never closed an agent's screen connection, so typed keys could be lost. Found by an end-to-end test.
3. The screen page was 518 px wide on a 375 px phone. The top bar now wraps.
4. The test certificate of the fake Proxmox API was not committed (an ignore rule for `.pem`). Narrow exception added.

## What stays open

- No real Proxmox node has run any of this. Plan section 5 lists what the live run must confirm, first of all that an
  API token may open `vncproxy` and `vncwebsocket`.
- One review round only. The fixes above were not re-judged.
