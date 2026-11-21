# Gauntlet, round 3 (the last round the cap allows)

Judge: GPT-6.2 Astra through Codex, one run, fresh context. Job: confirm the round 2 fixes in release 0.1.1 and name
blockers only. Its answer is in `tmp/gauntlet/out-round3.md` (not committed).

## Verdict of the judge on release 0.1.1

| Finding | Verdict | What the judge saw |
|---|---|---|
| R7 every network card on the lab bridge | **closed** | every `netN` corrected, re-read and checked before boot |
| R1 launcher | **not closed** | a rehearsal run by root still took the interpreter from the environment; the archive was hashed in one place and reopened for unpacking |
| R3 session binding | **not closed** | a repeated `Mcp-Session-Id` header could carry one value for the check and another to the backend; sessions were tied to the desktop, not to the key |
| R4 one encoding | **not closed** | batch text inside the arguments was parsed loosely and forwarded as received; a tool name that is not text could reach a set lookup |
| R6 bridge stanza | **not closed** | a record without a digest was accepted, so an edited stanza could still be taken down |
| R8 rollback | closed, with a new problem | no lock between the identity check and the destroy; snippets and the helper were removed by path name |

The judge counted six blockers. Release 0.1.1 did not win the round.

## What was done after the round (release 0.1.2)

The cap is three rounds. **These fixes have not been seen by the judge.** They are tested by the builder only.

| Finding | Change in 0.1.2 | Test |
|---|---|---|
| R1 | The archive is copied into a folder only this run can write. That copy is hashed and that same copy is unpacked. A rehearsal run by root resets `PATH`, drops the environment overrides and uses the fixed interpreter. `TMPDIR` is ignored on a real node. | distribution checks 13 to 15 (tampered cache not run, run folder removed, static checks) |
| R3 | A request with a repeated `X-API-Key`, `Authorization`, `Mcp-Session-Id`, `Accept`, `Mcp-Protocol-Version` or `Last-Event-ID` header is refused. The session id that is forwarded is the one that was checked. A session is tied to the desktop and to a fingerprint of the key. | repeated headers refused, nothing forwarded; a session does not survive a key change |
| R4 | Tool name and action must be text. Batch text is parsed with repeated keys refused and is re-encoded before it is forwarded. | odd types refused; forwarded batch text is the re-encoded form |
| R6 | A stanza without a recorded digest is never taken down. The helper script is removed only when its digest is unchanged. | manifest without digest: bridge untouched; edited helper left in place |
| R8 | Identity is checked before the stop and again right before the destroy. A snippet is removed only when its digest is the recorded one. | edited snippet left in place |

## What stays open

1. **No lock spans the identity check and `qm destroy`.** The check is repeated immediately before the destroy, which
   narrows the gap to the time of one command. Proxmox has no conditional destroy. Residual risk: another
   administrator replaces the VM under the same VMID in that instant. Accepted for a dedicated lab node.
2. **Who starts the launcher.** `bash /root/pal-bootstrap.sh` is started by root's own shell. If root's environment is
   hostile before the script begins, nothing inside the script can help. The script fixes everything it controls.
3. **S3**: plain HTTP between node and VM on the lab bridge (decision D6).
4. **The fixes of this round were not re-judged.** A fourth round needs the owner's approval because it exceeds the cap.
5. Everything marked PENDING in the test report. No review can close those: they need real Docker or the node.

## What three rounds showed

- The judge from another vendor found defects in every round that the builder's own tests did not: 37, then 8, then 6.
  The count fell but did not reach zero. Treat this code as reviewed, not as proven.
- The most serious findings were about the builder's own additions (the console proxy and the launcher), not about the
  reused runtime. A wrapper written to add safety is itself attack surface.
- Each fix was small. Each came with a test that fails without it. The test suite grew from 88 to 118 tests and the
  download checks from 14 to 19.
