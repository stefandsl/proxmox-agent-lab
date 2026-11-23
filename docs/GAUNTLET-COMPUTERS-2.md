# Outside review of computers on demand, round 2

Approved by the owner on 2026-11-23 ("Yes, round 2"). Reviewer: Gemini 4 Argon (High) through the Antigravity CLI,
one run, fresh context, in a separate copy of release 0.1.5 (commit `390ae4e`). It is a different model from the round 1
reviewer (Hydrogen) and from the builders (Neon). It could read files but not run commands. Its answer is in
`G:\pal-wt\review2\tmp\review-answer.md` (not committed).

## Verdict

| Item | Verdict | What the reviewer checked |
|---|---|---|
| R1 `pveum acl modify` / `acl delete` | not a defect | both subcommands exist; the installer uses the documented `--users`, `--tokens`, `--roles` |
| R2 `Sys.Audit` on `/nodes/<node>` | closed | role `PALNode-<deployment>`, ACL for user and token, recorded in the manifest, removed by purge |
| New blockers | **0** | agent key isolation, operator session and CSRF, signature with nonce and client address, ownership rule before every destroy, secret file modes, foreign-file protection, pool removal only when empty, PVE 9 privilege names |

## What stays open

- Everything about a real Proxmox node: plan section 5 and `docs/LIVE-CHECKLIST.it.md` F.8. Both reviews assumed that
  a privilege-separated API token may use `vncproxy` and `vncwebsocket`; only the live run can show it.
- A review reads code. Two rounds found 1 real blocker in total; the integration tests found 3 defects the reviews did
  not. The next useful evidence is a run on the node.
