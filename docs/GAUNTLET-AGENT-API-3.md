# Outside review of the fleet API, guest channel and app tools, round 3 (last under the cap)

Reviewer: Codex with GPT-6.2 Astra (effort high), one run, fresh context, read-only sandbox, on a separate copy of
release 0.1.7 (commit `f33e91a`). Owner approval: "Yes, round 3" (26/11). This is the last round the cap of 3 allows.
The reviewer ran 19 tests; its sandbox had no aiohttp and no writable folder, so it read the rest.

Its count: 1 blocker, 13 majors, 6 minors. Every claim below was checked against the code before a fix. None was refuted.

## Round 2 items, judged again

Closed by round 2: round 1 #3, #6, #7, #11, #12; round 2 #1, #2, #7, #8, #10. The rest:

| Item | Left after round 2 | Change in round 3 | Test |
|---|---|---|---|
| R1 #1 | the console guessed "nothing cloned" from the last stage it saw, also after a lost answer | only a definite answer (the controller's failed job, or a 4xx) counts; the SMBIOS check moved before the clone stage | `test_a_lost_answer_keeps_the_record_of_a_vm_that_exists` |
| R1 #2 | a computer-key batch was authenticated once; fleet MCP power skipped the lock | see finding 1; fleet MCP power runs under the lock with the owner checked inside | `test_a_key_that_loses_its_computer_mid_batch_does_nothing_more` |
| R1 #8 | `$` let a trailing line feed through | `fullmatch` for refs and flag values | refusal list (3 new cases) |
| R1 #10 | create dialogs had no opening check | finding 20 | browser check |
| R1 #13 | a desktop job pruned the shared list by start time | finding 15 | `test_a_new_desktop_job_never_drops_a_running_or_fresh_computer_job` |
| R2 #3, #4, #5, #6, #9 | see findings 3 to 11 and the accepted limit below | | |

## Round 3 findings

| # | Severity | Finding | Change | Test |
|---|---|---|---|---|
| 1 | blocker | After an awaited message of a computer-key batch, the next one ran under the old name, which could belong to a new computer | the key is checked before every message; power and status check it again inside the computer's lock | `test_a_key_that_loses_its_computer_mid_batch_does_nothing_more` |
| 2 | major | A lost create answer made the console drop the record of a VM the node did make | definite-answer rule (above). **Partly**: no durable operation id; an uncertain create keeps its record only while a VM of that name exists | `test_a_lost_answer_keeps_the_record_of_a_vm_that_exists` |
| 3 | major | A failed `up` after a helper rewrite became "unchanged" on the next run | `helper_apply_pending` in the record until `up` succeeds | `test_a_failed_rule_apply_is_retried_on_the_next_run` |
| 4 | major | Purge after an interrupted refresh took the old helper for a foreign one | purge accepts every recorded helper text | `test_purge_after_an_interrupted_refresh_removes_the_bridge` |
| 5 | major | `up` only adds rules: turning computers off left the guest rule | the helper deletes the guest rule when computers are off (the one rule that changes with the inventory) | updated `test_helper_lets_lab_vms_reach_only_the_guest_channel_when_computers_are_on` |
| 6 | major | 0.1.6 already spoke TLS but was refused as a rollback target | a release id of 0.1.6 or later counts, as do recorded releases | `test_releases_from_0_1_6_speak_tls_without_a_record` |
| 7 | minor | A refused rollback exited 0 | exit 5 (blocked) | `test_no_release_rollback_to_a_console_without_controller_tls` |
| 8 | major | An interrupted key repair could leave a new key with the old certificate, each matching its own record | one pair digest, recorded after both files; older records are adopted only when both files match | `test_a_pair_from_an_interrupted_repair_is_made_again` |
| 9 | major | A stop between the certificate write and the restart lost the restart | `restart_pending` in the record until the pinned health check passes | `test_a_restart_pending_from_a_stopped_run_still_happens` |
| 10 | major | A new guest certificate did not make Compose recreate the console | its digest is in the console's environment | (Compose behaviour; live check F.10) |
| 11 | major | The rotation notice was lost on a 0.1.6 upgrade or after a failed run | a notice file on the app VM, also set when an older stack had a guest address; removed only after a whole install succeeds | `test_a_lost_guest_certificate_is_reported_with_what_to_do` |
| 12 | major | Reset destroyed the old VM before finding that the template no longer fits SMBIOS | the check runs before the destroy | `test_reset_keeps_the_old_vm_when_the_template_no_longer_fits` |
| 13 | major | A caller hanging up could cancel a password change after the commit, before the session cleanup | **caused by round 2**: server-wide `handler_cancellation` removed. Only agent calls stop on hang-up (`computers.until_disconnect`) | - |
| 14 | major | The same for desktop-key rotation | same change | - |
| 15 | major | A desktop job pruned running or fresh computer jobs | one `prune_jobs` for every job, by end time | test above |
| 16 | minor | Two tunnels to one node clash on node port 18080; paths not quoted | paths quoted for both shells; one tunnel per node, documented in the guide and the install output | handover test |
| 17 | minor | With computers off, the guest firewall chain could drop an allowed console source on port 8091 | the guest chain only when the guest channel is published on the lab address | (ShellCheck; live) |
| 18 | minor | A thread that failed to start kept its connection slot | the slot is given back | - |
| 19 | minor | Trailing line feed accepted | `fullmatch` | refusal list |
| 20 | minor | An earlier create could close a newer create dialog and show its own key | each create opening is counted on open and on close; late answers touch no dialog | browser check (below) |

Browser check of 20 on the dev console: create A with a 1.5 s delayed answer, A closed, B opened and typed into. After A
finished, B was still open with its text and no key dialog appeared. A normal create still showed its key once. In the
hidden browser pane the dialog `close` event is never delivered (no rendering steps), so the counter is also raised on
open: the fix does not depend on that event.

## Accepted limits

- Round 2 #9: all 32 controller slots can be held by slow clients before authentication. The node firewall lets only
  the app VM reach the controller, and the app VM is trusted; a total-time deadline per request is not added.
- Finding 2 without a durable operation id (above). Finding 16: one tunnel per node at a time.

## What stays open

- The review cap is reached. These fixes are not reviewed by an outside judge; a further round needs a new owner OK.
- Findings 13, 14 and 18 have no test (the first two remove a setting; the third needs a failing thread start).
- Live checks: `docs/LIVE-CHECKLIST.it.md` F.10.
