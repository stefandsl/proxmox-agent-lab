# Outside review of the fleet API, guest channel and app tools, round 1

Reviewer: Codex with GPT-6.2 Astra (effort high), one run, fresh context, read-only sandbox, on a separate copy of
commit `7a0ad82`. A different vendor from the builder (the orchestrator built this part itself: both agy pools were
empty). The sandbox could not write the answer file; the answer came as the run's last message (not committed).

## Findings and what was done

| # | Finding | Verdict | Change | Test |
|---|---|---|---|---|
| 1 | A failed create could leave a record that gives a fleet key a VM that already existed on the node | real | create refuses a name the controller already has; a failed create removes its record unless a VM really exists | `FailedCreate` (2 tests) |
| 2 | A computer name reused while a request waited could act on the new computer | real | owner checked again after the body is read and when a queued job starts | owner rule mutations (fleet tests) |
| 3 | A key revoked during a batch or a long create kept working | real | every fleet call checks the key again; a create checks it before returning the agent key | `test_batches_are_bounded_and_the_key_is_checked_per_call` |
| 4 | An old guest token could receive the new token's job after a reset | real | jobs, queues and answers are bound to the token generation (hash), checked again after every wait | `test_an_old_token_gets_nothing_after_a_reset` |
| 5 | The guest token is visible in the VM config and in the QEMU command line on the node | accepted | documented: whoever reads that administers the node already; the token is single-purpose and replaced at every reset | - |
| 6 | Guest and controller traffic in clear HTTP on a network the computer VMs share: a VM could pose as the console and send shell jobs to the others | **real, the most serious** | guest channel and controller on TLS with pinned certificates; the pin of the guest certificate reaches each VM through SMBIOS; agents refuse any other certificate and plain HTTP | `Pinning` (2 tests), chain test with a wrong pin, Windows agent with the real agent-desktop over TLS |
| 7 | Credentialed requests followed redirects | real | no redirect in the CLI, the guest agents (http.client, `-MaximumRedirection 0`) or the installer | (code path removed) |
| 8 | `batch` let nested commands escape the allow-list; text could go through arguments | real | `batch` removed; type, set-value and clipboard-set take text only through stdin | refusal list in `test_refused_before_reaching_the_guest` |
| 9 | Finished create jobs kept serving the agent key | real | the key is delivered once and then removed from the job | `test_the_agent_key_is_delivered_once` |
| 10 | Escape left keys in the dialogs | real | dialogs clear their secrets on every close | checked in the browser |
| 11 | Unbounded guest queues; expired jobs could run late | real | at most 8 waiting jobs per computer; an expired or abandoned job is never delivered | `test_expired_jobs_are_never_delivered_and_the_queue_is_bounded` |
| 12 | Unbounded JSON-RPC batches | real | at most 16 messages per batch | batch test |
| 13 | Unbounded computer jobs | real | one running job per computer (409 otherwise); finished jobs expire after 30 minutes | `test_a_busy_computer_refuses_a_second_operation` |
| 14 | WebSocket messages without a size limit | real | 64 MB per message on every screen relay | - |
| 15 | Adding a cloud-init drive needs `VM.Config.CDROM` | real | privilege added to the controller's role | role test |

Also found while fixing: the node controller had no request timeout (a silent client held a thread) and would have done
the TLS handshake inside `accept()`; both fixed.

## What stays open

- No re-review of these fixes yet.
- Everything here is fixture-tested; the live run must show agent-desktop in real VMs, SMBIOS values in clones, the
  firewall chains, and TLS between real hosts (`docs/LIVE-CHECKLIST.it.md` F.8 and F.9).
- Lab VMs can still reach each other on the lab network (no Proxmox firewall rules are set by the installer).
