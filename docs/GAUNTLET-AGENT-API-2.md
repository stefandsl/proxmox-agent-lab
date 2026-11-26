# Outside review of the fleet API, guest channel and app tools, round 2

Reviewer: Codex with GPT-6.2 Astra (effort high), one run, fresh context, read-only sandbox, on a separate copy of
release 0.1.6 (commit `28394dc`). Owner approval for round 2: "Yes, round 2" (26/11). This is round 2 of the cap of 3.

The reviewer judged each round 1 fix, then looked for new defects. Its count: 2 blockers, 12 majors, 6 minors. Every
claim below was checked against the code before a fix was written. None was refuted.

## Round 1 fixes, judged again

| # | Verdict of round 2 | What was left | Change | Test |
|---|---|---|---|---|
| 1 | partly | one unreadable VM config dropped that VM from the listing, so a create could claim it | the listing fails closed; a create that fails before cloning never keeps a record | `test_a_create_that_fails_before_cloning_never_keeps_a_vm_that_exists` |
| 2 | partly | the computer-key MCP route resolved the key before reading the body; fleet power checked the owner before the lock | key resolved again after the body; owner checked again inside the lock | (logic; no reliable race fixture) |
| 3 | partly | the fleet MCP create was queued without a new key check | key checked right before queueing, and again when a queued job starts | `test_a_create_queued_behind_a_lock_stops_when_its_key_is_revoked` |
| 4 | closed | - | - | - |
| 5 | accepted | - | - | - |
| 6 | partly | a controller config without `tls` served plain HTTP on any address | plain HTTP only on loopback, refused at load and at start | `test_no_plain_http_on_a_lab_address` |
| 7 | partly | `ws_connect` follows redirects (no `allow_redirects` argument) | every console client session refuses a redirect before a second request (`palgw/nofollow.py`) | `tests/test_nofollow.py` (fails with a plain session) |
| 8 | partly | any string could be the "ref" of `type` and `set-value` | only `@<snapshot>:eN` refs; flag values checked | refusal list in `test_refused_before_reaching_the_guest` |
| 9 | closed | - | - | - |
| 10 | partly | a key answer arriving after Escape was written into the closed dialog | each close starts a new opening; late answers are dropped | browser check on the dev console: a key answer delayed 1.5 s after the close left the dialog empty; a normal opening still shows the key |
| 11 | partly | a caller that hung up did not cancel its handler, so its shell job stayed deliverable | `handler_cancellation=True` on the console runner; the waiting future is cancelled with it | (aiohttp behaviour; existing skip-cancelled test) |
| 12 | partly | desktop (Screenbox) keys had no batch limit on `/mcp` | 16 messages for every key type | `test_desktop_keys_have_the_same_batch_limit` |
| 13 | partly | creates with different names were unbounded; an unread agent key outlived 30 minutes on an idle console | at most 2 creates at a time (429); jobs expire 30 minutes after they end, checked on every read | `test_only_a_few_creates_run_at_once`, `test_an_unread_agent_key_expires_after_the_job_ends` |
| 14 | closed | - | - | - |
| 15 | closed | - | - | - |

## New findings

| # | Severity | Finding | Change | Test |
|---|---|---|---|---|
| 1 | blocker | The Dockerfile's noVNC step was a `python -c` string with literal `\n` text: a syntax error, so no clean gateway build could succeed (broken since 0.1.5) | the step runs `guest/gateway/fetch_novnc.py` | `tests/test_gateway_image.py`; the script also ran against the real noVNC 1.7.0 archive (digest checked, 57 files) |
| 2 | blocker | The documented tunnel ended at the node, which then sent the console's plain HTTP (passwords, API keys) over the lab network, where a computer VM could pose as the app VM | the printed tunnel is two SSH hops; the node-to-app hop uses the installer key and the pinned host key | `test_happy_path_then_second_install_changes_nothing` |
| 3 | major | A bridge made by an earlier release kept its old helper, so the guest channel rule never reached it | the helper is rewritten when it is still ours and applied with `up` (rules checked, then inserted; the bridge stays up). A helper changed by an admin is neither rewritten nor run | two tests in `tests/test_guided.py` |
| 4 | major | A release rollback to 0.1.5 would pair its HTTP-only console with the HTTPS controller and report success | the manifest lists the releases whose console speaks TLS; a rollback to any other release is refused with what to do | `test_no_release_rollback_to_a_console_without_controller_tls` |
| 5 | major | A repaired controller certificate did not restart the controller; reuse checked only the certificate | a new pair restarts the controller; reuse checks both files against the record | (installer path; covered by the computers install tests) |
| 6 | major | A lost guest-channel pair was made again silently: old VMs keep the old pin, the running console keeps the old pair | the certificate digest is part of the stack fingerprint (the console restarts); the installer reports the rotation and says to reset the existing computers | `test_a_lost_guest_certificate_is_reported_with_what_to_do` |
| 7 | major | Template SMBIOS fields plus the guest identity could pass Proxmox's 512-character limit after the full clone | the final length is computed from the template before cloning | two tests in `tests/test_controller_guest.py` |
| 8 | major | A console on port 8091 clashed with the guest channel's published port | the guest port is published on loopback unless computers are on; with computers, console port 8091 is refused | `test_the_console_cannot_take_the_guest_channel_port` |
| 9 | minor | Slow-progress clients could hold controller threads before authentication | at most 32 connections; one more is closed at once | `test_connections_beyond_the_limit_are_closed_at_once` |
| 10 | minor | The chain test failed on POSIX with umask 022 (files 0644, key from Git) | the fixture writes every secret and a copy of the key with mode 0600 | the chain tests (Linux run pending with CI) |

## What stays open

- Round 3 is the last allowed by the cap. It is not started.
- Round 1 findings 2 and 11 have no race fixture: the fixes are short and read, not proven by a test.
- Everything is fixture-tested. The live run must show the two-hop tunnel, the bridge refresh on an upgraded node,
  and agent-desktop in real VMs (`docs/LIVE-CHECKLIST.it.md`).
- The console still also listens on the lab address for the node's health check (no secrets). The old one-hop tunnel
  would still work but is no longer documented.
