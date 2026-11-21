# Gauntlet, round 4 (one extra round, approved by the owner)

The cap is three rounds. Stefan approved one more on 2026-11-21, to get the round 3 fixes judged.

Judge: GPT-6.2 Astra through Codex, one run, fresh context, read only. Job: say for each of R1, R3, R4, R6, R8 whether
release 0.1.2 closed it, and name blockers only. Its answer is in `tmp/gauntlet/out-round4.md` (not committed).
The judge checked first that the 0.1.2 archive matched the launcher's digest and that the archived files matched the checkout.

## Verdict of the judge on release 0.1.2

| Finding | Verdict | What the judge saw |
|---|---|---|
| R3 session binding | **closed** | repeated headers refused, the checked session id is the one forwarded, sessions tied to desktop and key |
| R4 one encoding | **closed** | repeated keys refused, every message checked, batch text re-encoded for single requests and for arrays |
| R1 launcher | **not closed** | `env` in the first line, `cat` for the help text and `id` in a rehearsal ran before `PATH` was fixed. Parent folders and links on the way to the install folder, the rehearsal tree and the cache were trusted. The clean-up removed any folder named `run.*` |
| R6 bridge stanza | closed, with a new problem | `ifdown` ran the helper before the helper's digest was checked. The helper was written with a truncating open |
| R8 rollback | **not closed** | no lock between identity check and destroy. Files were removed by path name after hashing. A snippet was overwritten before its digest was recorded |

The judge counted eight blockers and wrote: "Static defects still dominate the release decision."
Release 0.1.2 did not win the round.

## What was done after the round (release 0.1.3)

**These changes have not been seen by a judge.** They are tested by the builder only. No further round was started:
round 4 was the one extra round that was approved.

| # | Finding | Change in 0.1.3 | Test |
|---|---|---|---|
| 1 | Tools looked up before `PATH` was fixed | The launcher starts itself again with `/bin/bash -p` as its first action. In that mode bash takes no function and no start-up file from the environment. For root, `PATH` is fixed and the loader and interpreter variables are dropped before the options are read. Help text and the root check use shell builtins only. The published commands call `/bin/bash -p` | distribution checks 16 and 17: order of the start sequence; hostile exported functions (`exec`, `printf`, `shift`, `set`, `cat`, `id`) with no usable `PATH`, in the published form, the plain form and with `SHELLOPTS=privileged` |
| 2 | Parent folders and links trusted | As root, every folder from `/` down to the install folder, the rehearsal folder and the cache must be a real directory of root that nobody else can write. Root creates a missing folder only below a part that passed this check. The credential file must be root's own file | distribution check 19: ten cases with stubbed owner and mode. The link cases and the real root run are checks 19b and 20: **not run on this PC** |
| 3 | Clean-up removed any `run.*` folder | Only a real directory named `pal-run.XXXXXXXX` that holds the launcher's marker file is removed, after one day | distribution check 18 |
| 4 | Helper executed before its check | The helper digest is checked before `ifdown`. A changed helper is never executed by the installer: bridge, stanza and helper stay, exit 10 | `test_a_helper_script_changed_after_install_is_not_deleted` (no `ifdown` recorded) |
| 5 | Helper written with a truncating open | Created only when the name is free (exclusive create, no link followed). An identical file is kept. Any other file under that name stops the install, untouched | `test_a_foreign_file_under_the_helper_name_is_never_overwritten` |
| 6 | Files removed by path name after hashing | The file is opened without following a link, hashed through that handle, and removed through a handle of its folder only if it is still the same file | `OwnedFiles` (4 tests; the link test needs Linux), `test_a_snippet_changed_after_install_is_not_deleted` |
| 7 | Snippet overwritten before its digest was recorded | The record (new digest and every earlier digest of this installation) is saved first. The file is created only on a free name and replaced only when its content is one of those digests. Otherwise the install stops with exit 6 and the file is untouched | three tests in `InstallAndRecovery`, one in `Rollback` |
| 8 | No lock between identity check and `qm destroy` | **Not changed.** See below | none |

Also changed, not asked for by the judge: `/etc/network/interfaces` is replaced only when it still holds the text that
was read (`test_an_interfaces_file_changed_during_the_install_is_not_overwritten`).

Each new test was run against the code with the fix removed. Each one failed there (eight mutation runs).

One defect was in a test, not in the product: the old "no redirect" check searched the whole launcher for `-L` and
matched the new file tests. It now reads the one download call. It still fails when a follow option is added.

## What stays open

1. **No lock spans the identity check and `qm destroy`.** Proxmox has no conditional destroy. One possible way exists:
   `qm set <vmid> --lock <state> --digest <config digest>` succeeds only when the configuration is unchanged, and a
   locked VM refuses other operations until `qm destroy --skiplock`. It is **not implemented**, because it cannot be
   tested without a node and a wrong guess would leave a VM locked. It is a question for the live run.
   Until then: the identity is checked twice, the second time right before the destroy.
2. **A short window remains when a file is removed or replaced.** Between the last identity check and the `unlink`
   or `rename` another root process can still swap the file. No lock is shared with other writers of a Proxmox storage.
3. **Who starts the launcher.** A start-up file named by `BASH_ENV` runs before the first line of the script if the
   operator replaces `/bin/bash -p` with plain `bash`. The download and digest commands themselves run in root's own
   shell. Nothing inside the script can change that. The guide says to keep `/bin/bash -p`.
4. **The folder check is stricter than needed.** A node where `/opt` is a symbolic link stops with exit 3 and a clear
   message. A rehearsal in `/tmp` is refused for root.
5. **Linux-only checks never ran.** WSL does not start on the development PC and GitHub Actions is blocked by billing.
   Not run: the symbolic-link cases (one Python test, one launcher check) and the launcher's root branch (check 20).
   A CI step for them exists and has never run. Expect defects in it.
6. **S3**: plain HTTP between node and VM on the lab bridge (decision D6).
7. Everything marked PENDING in the test report. No review can close those: they need real Docker or the node.

## What four rounds showed

- Findings per round: 37, 8, 6, 8. The count did not go to zero. Each round the judge looked deeper at the same places.
- Rounds 3 and 4 found nothing new in the console. They found launcher and file-handling defects that need an attacker
  who is already root, or a second administrator working at the same instant. For a dedicated lab node that risk is
  small. It is still listed, because the judge's rule was "name it if a reader can find it".
- More rounds of reading will keep finding items of this kind. The next useful evidence is a real run:
  Docker for the isolation claims, the node for everything else.
