# Test report - before the live run

Statuses used, and nothing else:

- **PASS (fixture)**: real project code, run against the simulated Proxmox node (`pal/sim.py`) or the fake backend (`tests/fake_screenbox.py`).
- **PASS (real services)**: run against real external services. The service is named each time.
- **PASS (live PVE)**: run on Stefan's node. *No test has this status yet.*
- **FAIL**: ran and failed.
- **PENDING**: written, never executed. The exact missing dependency is named.

A simulated VM, a synthetic image or the fake backend can only earn fixture status.

## Summary

| Area | Status | Count |
|---|---|---|
| Installer engine on the simulated node | PASS (fixture) | 47 tests |
| Guided mode and node changes on the simulated node | PASS (fixture) | 13 tests |
| Lab console against the fake backend | PASS (fixture) | 28 tests |
| Private download path against the real private repository | PASS (real services: GitHub API) | 14 checks |
| Shell lint (ShellCheck 0.11.0, style level) | PASS (real tool) | 9 scripts, 0 findings |
| Compose file validation (`docker compose config`) | PASS (real tool, no daemon) | 1 file |
| Real stack: Screenbox + console in Docker | **PENDING** | job `real-services` |
| Anything on a real Proxmox node | **PENDING** | live run |

Why real services are pending: two independent ways to run Docker were closed on 2026-11-20.
(1) GitHub Actions does not start jobs on private repositories of this account: *"recent account payments have failed
or your spending limit needs to be increased"* (seen on four runs). (2) WSL on the development PC hangs when a
distribution starts, so there is no local Docker. Either one being fixed unblocks `gh workflow run ci`.

Commands to repeat everything that passed:

```bash
python -W error::ResourceWarning -m unittest tests.test_engine tests.test_guided tests.test_gateway
shellcheck -x -S style bootstrap.sh guest/*.sh tests/test_distribution.sh
TOKEN_FILE=<file with a read token> bash tests/test_distribution.sh
```

## 1. Private installation path - PASS (real services: GitHub API)

Release, commit and digests: `releases/<version>/RELEASE.json`. Evidence: `docs/evidence/distribution-<version>.txt`.
The node is simulated in these checks. The GitHub side is real: private repository, real token, real HTTP answers.

| Check | Result |
|---|---|
| The published plan command downloads the launcher with a credential, the digest matches, the plan prints | PASS |
| The launcher verifies the payload digest before unpacking | PASS |
| A second run reuses the verified release | PASS |
| Wrong token: curl stops (exit 22), no file kept, nothing executed | PASS |
| Wrong digest: `sha256sum --check` refuses, nothing executed | PASS |
| HTTP error (commit that does not exist): no body saved, nothing executed | PASS |
| Launcher with a wrong token: exit 3, nothing unpacked | PASS |
| Launcher with the payload missing at the commit: exit 3 (HTTP 404), nothing executed | PASS |
| Local bundle with one byte added: exit 8, nothing unpacked | PASS |
| Local bundle intact: verified and run with no credential | PASS |
| Credential file with an extra curl option: refused, exit 3 | PASS |
| The launcher follows no redirect on a request that carries the credential | PASS (static check of the launcher) |
| The token appears in no output | PASS |

Not covered: a real redirect from GitHub. The launcher refuses all redirects, so a redirect means a failed download.

## 2. Host protection - PASS (fixture)

`tests/test_engine.py`, class `HostProtection`. Each case runs `plan` and `install`, checks the exit code, and checks
that the simulator recorded **zero** `qm` commands and that no snippet file was written.

Wrong node. Wrong cluster. Storage without space. VMID owned by another VM. VMID owned by an LXC container.
Lab bridge that carries the default route. Bridge missing. Snippets not enabled. Not enough free RAM.
Planned IP that already answers. Unsupported PVE (exit 4). Not root (exit 3). Management bridge used as lab bridge (exit 2).

Concurrency (`Concurrency`): a second installer is refused while the first holds the lock (exit 9). Two installs
started together create exactly one VM. A VMID taken by someone else between the plan and the creation is detected
and left untouched.

## 3. Provisioning and recovery - PASS (fixture)

`InstallAndRecovery`, `Integrity`, `Rollback`, `Profiles`.

- Plan, then install. The VM carries the deployment tag, the deployment id in its description and the recorded UUID.
- A second healthy install creates **zero** resources, writes nothing to Proxmox and keeps the credentials.
- Failure after the VM exists (start fails): exit 6. The rerun reports the VM as repaired. One `qm create` in total.
- Crash between `qm create` and the journal record: the rerun adopts the VM and does not create a second one.
- Failure during guest setup: exit 6 with the log path. The rerun completes.
- Services never ready: exit 7. Slow boot: retried.
- Drift: a stopped VM is repaired, a deleted VM is recreated and reported as created.
- Another host answering on the VM address is rejected before any file is transferred.
- Corrupt cloud image, corrupt upstream source, file altered in transit: exit 8 each, nothing built from them.
- Rollback: the preview lists exact objects and changes nothing. `disposable` removes only the diagnostic VM and
  leaves a foreign VM running. `last` refuses to erase user data without the flag. `purge` needs the confirmation
  and keeps manifest and journal. A VM that lost the installer's identity is left alone (exit 10, evidence kept).
  `last` after an upgrade returns to the previous release.
- Full-desktop profile: the clone moves to the lab bridge. A missing template skips that VM only.

Limit of this evidence: the simulator answers the command lines the engine sends. It proves the engine's decisions,
ordering and recovery. It does not prove that real `qm`, `pvesh` and `pvesm` accept those command lines.

## 4. Application integration - split

**Console, policy, proxies: PASS (fixture).** `tests/test_gateway.py`. The console is real code. Screenbox is the fake.

- Anonymous requests get nothing. Login, forced change of the initial password, session rules, rate limit, CSRF and origin checks.
- Create shows four stages and returns the agent key once. Only a hash of the key is stored.
- The upstream admin cookie never reaches the browser. Public share links are refused.
- A desktop created outside the console is adopted and assigned to its own agent.
- The operator session, the desktop mapping and the agent key survive a console restart.
- A backend that is down is reported, not hidden.

**Browser, by hand, on the fake backend: PASS (fixture).** Login, forced password change, create with progress, key
dialog, card labelled "Desktop in container Docker ... Non è una VM Proxmox", viewer page with the stream arriving
through the console, 375 px width without horizontal scroll, light and dark theme, no console error.
Screenshots: `docs/evidence/ui-fixture/`. One defect found and fixed in this pass (page overflow at phone width).

**Real backend and real frontend together: PENDING.** Dependency: a Docker host (see Summary). Job `real-services`
in `.github/workflows/ci.yml` builds the pinned stack, runs setup twice, runs the acceptance test, checks the console
port from two network namespaces, restarts Docker, and drives the frontend with Playwright (`tests/ui_real.py`).
This job has **never run**. Expect defects in it.

## 5. Agent control - PASS (fixture), real run PENDING

Fixture: through the scoped endpoint an agent uploads a page, opens it, types a marker, submits, and reads the
changed page. The operator's screenshot of that desktop changes and differs from the other desktop. The stream
frame arrives through the console. An input from the human viewer reaches the same session.

The same steps are in `python -m palgw.acceptance` (`agent.control`, `viewer.same_session`) for the real stack: PENDING.
It uses no model and no paid key.

## 6. Persistence and isolation - split

| Claim | Status | Evidence |
|---|---|---|
| Files survive stop and start, running programs do not | PASS (fixture) | `Lifecycle`, `AcceptanceScript` |
| Reset gives a clean desktop, the export stays, the key still works | PASS (fixture) | same |
| Agent B is refused on desktop A by every tool, single call and batch | PASS (fixture) | `AgentScope`, 9 tools, refusals never reach the backend |
| Lifecycle and identity tools are refused to agents | PASS (fixture) | `AgentScope` |
| The admin token and URL credentials do not open the agent endpoint | PASS (fixture) | `AgentScope` |
| The acceptance test fails when the policy is removed, and when a port is reachable | PASS (fixture) | `AcceptanceScript`, two negative tests |
| From inside desktop A: no connection to desktop B, backend, dashboard, Docker API, VM, lab | **PENDING** | `isolation.network`, needs real Docker and iptables |
| Desktop A sees only its own folder of the data volume | **PENDING** | `isolation.volume`, needs real Docker 26+ |
| The upstream patch applies to the pinned file and refuses any other file | PASS (real tool) | run on the pinned `manager.py`, on the patched file, and on an altered file |

The three upstream gaps behind these rows are in `docs/DECISIONS.md`, D2. They were found by reading the source.
None has been reproduced on a running stack.

## 7. Startup and recovery - split

- Console restart keeps state and access: PASS (fixture).
- Guest reboot brings services back: PASS (fixture) on the simulator only. On a real guest: **PENDING** (live run).
  The units are `pal-firewall.service` and `pal-stack.service`, plus Docker restart policies.
- Scoped rollback of disposable resources with a foreign VM intact: PASS (fixture).

## 8. Guided mode and node changes - PASS (fixture), live PENDING

Stock node (one bridge, no snippets): three confirmations and no other question, then bridge, snippets, VM and stack.
Existing isolated bridge reused with no node change. Cancel at the first question changes nothing. Declining the
plan writes only the inventory. Advanced answers honoured. Pending network changes block the bridge. A failed
`ifup` restores `/etc/network/interfaces` byte for byte and a retry works. A second install does not touch the node.
`purge` removes the block, the helper and the snippets setting. The generated helper script passes ShellCheck.

Not proven: real `ifup` with ifupdown2, the NAT and isolation rules on a real node, the Proxmox GUI rewriting the file.

## 9. Assumptions the first real run must settle

Read from documentation or source, not yet seen working:

1. Proxmox CLI syntax as sent: `qm create`, `qm set --scsi0 ...,import-from=`, `qm disk resize`, `--cicustom user=`, `pvesm path`, `pvesm set --content`.
2. cloud-init in Debian 13 genericcloud accepts the injected SSH host key and the `pal` user as written.
3. The MCP endpoint of Screenbox 0.16.1 answers single POST requests the way the console and the acceptance client expect (session header, SSE framing).
4. `volume-subpath` passes through the upstream Docker API proxy and the Docker CLI inside the upstream MCP image.
5. With container-to-container traffic off on the desktop bridge, the `DOCKER-USER` allow rules still let backend and dashboard reach the desktops.
6. The upstream dashboard in `token` mode accepts the Bearer header for `/view` and `/vnc/<id>`.
7. `desktop_chrome` `click` and `eval` behave as the acceptance script uses them.
8. A new desktop shows a screen within 120 seconds on the lab hardware.
9. `ifup` of a new stanza with a `post-up` helper works on the node's ifupdown2.

## 10. Optional profiles

- Full desktop (clone of a Proxmox template): clone path PASS (fixture). Browser access gateway (Guacamole): **not implemented**.
- LXC: **not implemented**.

## 11. Found while testing

- `tests` wrote simulator state to `G:\var\lib\proxmox-agent-lab` once, because of a path comparison that failed on
  Windows. Fixed in `cli.py` (a simulation never uses the live state directory). The folder still exists on the
  development PC and holds only simulated data.
- The console page overflowed at phone width. Fixed.
- The workflow file had a YAML quoting error. Fixed and validated with a YAML parser.
