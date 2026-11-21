# Gauntlet, round 2

Judge: GPT-6.2 Astra through Codex, one run, fresh context. Job: re-test every round 1 fix and attack the fixes.
The first attempt stopped without reviewing: the judge's sandbox reported 0 GB free on C: (the real value was 278 GB).
It was run again with that fact stated. Its answer is in `tmp/gauntlet/out-round2.md` (not committed).

## Verdict on round 1 findings

| Finding | Round 2 verdict | Now |
|---|---|---|
| S2 path bypass, S4 file mode, S5 firewall window, S6 login limit, S7 password generator | closed | closed |
| P3 other installation's block, P7 helper exit code, P9 disks, P10 snippet, P11 storage list | closed (P3 with a new problem, see R6) | closed |
| S1 Python import path | closed, with a new problem (R1) | fixed in 0.1.1 |
| P4 `ifdown` on a changed stanza | **not closed** | fixed in 0.1.1 (R6) |
| P5 clone on the template's bridge | **not closed**: only the first network card was checked | fixed in 0.1.1 (R7) |
| S3 plain HTTP on the lab bridge | open | accepted limit, decision D6 |

## New findings in round 2

| # | Severity | Finding | What was done in 0.1.1 |
|---|---|---|---|
| R1 | blocker | The launcher let the environment choose interpreter and install folder before verification, and ran an extracted tree after checking only the archive beside it. | On a real node: fixed interpreter `/usr/bin/python3`, fixed install folder, fixed credential path, `PATH` reset, install folder must belong to root. The program is unpacked fresh from the verified archive for every run and removed afterwards. Tests: tampered files beside the cache are not run; static check of the fixed values. Environment overrides exist only with `--simulate`. |
| R3 | major | The agent endpoint forwarded any session id on GET and DELETE. Whether agent B could attach to agent A's session depended on the backend. | The console records which key each session id was issued to. A session id that was not issued to this key gets 404 and is never forwarded. Test with POST, GET and DELETE. |
| R4 | minor | Non-object parameters raised an internal error. The original bytes were forwarded, so a repeated JSON key could be read differently by the backend. | Parameters are type-checked. Repeated keys are refused. The backend receives the checked object re-encoded, never the caller's text. Tests. |
| R6 | major | A missing end marker could match another installation whose name starts the same way (`lab`, `lab2`). A stanza edited inside the markers was still taken down. | Markers match whole lines only. The stanza must be byte for byte what was written (digest kept in the manifest). Otherwise the bridge and the file are left alone and the rollback reports it. Two tests. |
| R7 | blocker | A cloned VM with a second network card kept that card on the template's bridge. | Every `netN` is moved to the lab bridge and verified before boot. A VM with any card elsewhere is not started. Test with two cards. |
| R8 | major | The rollback preview id did not cover every field shown (two VM names gave the same id). | The id is a digest of the whole preview. Ownership and name are checked again right before each destroy. Test. |

Also fixed in 0.1.1, found by the builder while re-reading the guest path after round 1:

- The egress check used `curl` before it is installed on the Debian cloud image. It now uses `python3`.
- The console could fail to write the backend settings on a cold start and never retry. It retries in its loop.
- A batch of actions could name another desktop in a nested field. The policy walks the batch and refuses it.

## What the judge could not verify

Live Proxmox behaviour, packet ordering with real iptables, restart and reboot. Same as the builder.

## State after round 2

Open: S3 (accepted limit). Everything marked PENDING in the test report.
Round 3 is the last round the cap allows. Its job is only to confirm R1, R3, R4, R6, R7, R8 and to name blockers.
