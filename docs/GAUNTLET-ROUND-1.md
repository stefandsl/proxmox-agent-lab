# Gauntlet, round 1

Builder: Claude (Fable 5.2). Judges: GPT-6.2 Astra through Codex, five separate runs with fresh context.
Each judge got the repository and a brief with one lens. None got the builder's reasoning.
Briefs: `tmp/gauntlet/brief-*.md` (not committed). Cap: three rounds. This is round one.

A finding counts when it names file and line and what happens. Every finding below was checked against the code
before it was accepted. Status **fixed** means a code change plus a test that failed before the change, where a
test is possible without Docker or a node.

## Arena: old prompt against new prompt (blind)

Winner: the new prompt (`docs/HANDOFF.v2.md`), confidence medium. The judge's notes on what the old prompt did better
and on the new prompt's biggest gap are now in the new prompt.

## Council, lens 1: security

| # | Severity | Finding | Verdict | What was done |
|---|---|---|---|---|
| S1 | critical | The launcher let Python import modules from the launch folder, before and after verification. Root running it from a folder another user can write to would run that user's code. | real | Launcher runs Python in isolated mode (`-I`), changes to `/`, and puts only the verified release on the import path. Test: hostile launch folder with planted `tomllib.py`, `json.py` and `pal/` (distribution check 12). |
| S2 | high | Public and agent path prefixes were matched by prefix. `/mcp/../api/create` or `/lab/login/x` skipped the login check and reached the catch-all proxy, which adds the admin token. | real, and worse than rated: an anonymous request could act as admin | Exact public paths. Any path with dot segments, doubled slashes, backslashes or encoded separators is refused. The proxy itself refuses to forward without an operator session. Test: 16 path tricks, GET and POST, nothing forwarded. |
| S3 | high | Console traffic is plain HTTP between node and VM. | known limit | Stays as decision D6. Not fixed. TLS on the console is the fix if other VMs join the lab bridge. |
| S4 | high | `stack.env` with the backend token was created world-readable for a moment. | real | Created under `umask 077`. |
| S5 | high | The firewall script flushed its chains and refilled them: a window without rules. | real | Chains are replaced in one `iptables-restore --noflush` transaction. The firewall unit runs before Docker, Docker requires it, and setup installs the rules before the stack is started. |
| S6 | medium | Parallel wrong logins could exceed the limit. | real | The attempt is counted before the password check. Test: 14 parallel guesses, at most 5 are checked. |
| S7 | medium | The first-login password generator would stop setup under `pipefail` on Linux. | real, would have broken the first install | Generator reads a fixed number of random bytes. Test: 200 runs under `set -euo pipefail`. |

## Council, lens 2: Proxmox reliability

| # | Rating | Finding | Verdict | What was done |
|---|---|---|---|---|
| P1, P2 | will fail | The committed payload was older than the sources (no guided command, no guest tree). | real for the working tree at review time | New release built. The release tool now refuses a payload that misses required files or that differs from a fresh build of the same commit. |
| P3 | will fail | Purge removed every installation's network block, not only its own. | real | Only the block with this installation's exact markers is removed. Test with a second installation's block. |
| P4 | will fail | Purge ran `ifdown` before checking that the bridge stanza was still the installer's. | real | The stanza is checked first. A rewritten stanza is left alone and reported (exit 10). Test: no `ifdown` recorded. |
| P5 | will fail | A VM cloned from a cloud-init template kept the template's bridge, possibly the management bridge. | real, dangerous | The bridge is set before boot for every VM, and a VM that is not on the lab bridge is never started. Two tests. |
| P6 | likely | The console was published before its source filter, and could come back before the firewall after a reboot. | real | See S5. |
| P7 | likely | The NAT helper ended with `exit 0` even when a rule failed. | real | The helper stops on the first failure when bringing the bridge up. `ifup` then fails and the installer restores the file. |
| P8 | likely | Free memory was read from a field that excludes reclaimable cache. | real | Uses `available`, else `total - used`. Test. |
| P9 | possible | `qm destroy` asked to remove unreferenced disks with the same VMID. | real | Option removed. Test on the recorded command. |
| P10 | possible | A snippet was deleted even when its VM was not removed. | real | A snippet goes only with its VM. Test. |
| P11 | possible | Undoing the snippets setting restored the whole old list. | real | Only `snippets` is removed from the current list. Test with a later change by an administrator. |

The reviewer could not verify, and neither can the builder before the live run: disk import, resize, serial boot,
cloud-init on the Debian image, guest agent start, the pinned downloads on a real node.

## Council, lens 3: a junior operator reading the Italian guide

Twelve items. Accepted and fixed: the simulation could write to the live inventory path (now it writes inside its own
folder); "nothing was modified" was too strong before the plan (reworded to what is true); rollback did not really force
a preview first (now two steps with a preview id); advice to apply pending network changes from the GUI (now: stop and
have them checked); finding a bridge is not proof of isolation (plan warns when the bridge has physical ports, guide says
so); wording and gender errors; the tunnel direction; the exit code 4 description; the acceptance success line;
the deployment name assumed to be `lab`. Not a defect: the empty commands block (filled by the release tool).

## Devil's advocate on the test report

| # | Claim attacked | Verdict | What was done |
|---|---|---|---|
| A1 | Network isolation probe "Docker API" only checked that a name did not resolve | right | The probe now opens TCP connections to the Docker API proxy, backend, dashboard and console on the control network, and to desktop B on four ports. A missing lab gateway fails the check. Outbound Internet must match the configured policy. Three negative tests. |
| A2 | "The token appears in no output" passed the token as a `grep` argument and searched only logs | right | The token is given as a pattern file. Every file the test produced is searched. Wording changed. |
| A3 | "Guest reboot brings services back: PASS (fixture)" proves nothing about the units | right | Reworded: status reads healthy after a simulated power cycle. Unit behaviour is PENDING. |
| A4 | "Input from the human viewer reaches the same session" was fixture only | right | New check `viewer.takeover`: the operator types through the dashboard, the agent's page shows both texts. Negative test. Real run PENDING. |
| A5 | "Every tool" was nine calls | right | A test now calls every tool name the upstream server lists and every name the policy knows on the other desktop. The mixed batch has three tools. |
| A6 | "Nothing executed" relied on missing banners | right | Each case now also checks that the release folder was never created. |
| A7 | No pass criterion for working egress next to blocked private networks | right | Part of `isolation.network` (A1). |

## Open after round 1

- S3 (plain HTTP on the lab bridge): accepted limit, documented.
- Everything marked PENDING in `docs/TEST-REPORT.md`: needs real Docker or the node. No judge can close these from here.
