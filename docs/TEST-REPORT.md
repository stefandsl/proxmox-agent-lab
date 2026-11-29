# Test report - release 0.1.4, before the live run

Statuses used, and nothing else:

- **PASS (fixture)**: real project code, run against the simulated Proxmox node (`pal/sim.py`) or the fake backend
  (`tests/fake_screenbox.py`). Both stand-ins were written by the same author as the code. They prove the logic.
  They prove nothing about the real system. Section 9 lists the assumptions they copy.
- **PASS (real services)**: run against a real external service, named each time.
- **PASS (live PVE)**: run on Stefan's node. *No test has this status yet.*
- **FAIL**: ran and failed.
- **PENDING**: written, never executed. The exact missing dependency is named.

## Summary

| Area | Status | Count |
|---|---|---|
| **Real Proxmox node (nested Proxmox VE 9.3.1 in Hyper-V): install, acceptance, GUI, reboot, upgrade** | **PASS (live PVE)** | acceptance 10 of 10 twice, reboot recovered, upgrade 0.1.13 to 0.1.14. Section 14 |
| **Real stack on Docker (CI): health, acceptance, console exposure, restart, browser run** | **PASS (real services: CI)** | acceptance 10 of 10, browser run passed. `docs/evidence/ci-46151876707.txt` |
| **All suites on Linux (CI)** | **PASS (real tool, Linux)** | 285 tests; download test as root 26 of 26, none skipped |
| Installer engine on the simulated node | PASS (fixture) | 65 tests. 1 more is **PENDING**: it needs Linux (symbolic link) |
| Guided mode and node changes on the simulated node | PASS (fixture) | 23 tests |
| Lab console against the fake backend | PASS (fixture) | 39 tests |
| Computers on demand: installer on the simulated node | PASS (fixture) | 27 tests. 1 more is **PENDING**: it needs POSIX file modes |
| Computers on demand: node controller against a fake Proxmox API over pinned TLS | PASS (fixture) | 20 tests. 1 more is **PENDING**: it needs POSIX file modes |
| Computers on demand: agent control (RFB client, VNC auth, PNG, MCP tools) against a fake RFB server | PASS (fixture) | 19 tests |
| Computers on demand: console against a fake controller, end to end to the fake screen | PASS (fixture) | 18 tests |
| Computers on demand: installer config loads in the real controller; real console with real controller | PASS (fixture) | 4 tests |
| Computers on demand: dashboard, picker, card, screen page in a browser (dark, light, 375 px) | PASS (fixture) | by hand, dev stack with fakes |
| Computers on demand: outside review (Gemini, round 1) | 2 findings: 1 real blocker fixed, 1 not a defect | `docs/GAUNTLET-COMPUTERS-1.md` |
| Computers on demand: outside review (Gemini, round 2, other model) | fix of round 1 confirmed, 0 new blockers | `docs/GAUNTLET-COMPUTERS-2.md` |
| Download path against the real repository (public since 28/11; with the optional token and without) | PASS (real services: GitHub API) | 24 checks on Windows; 26 on Linux as root in CI |
| Shell lint (ShellCheck 0.11.0, style level) | PASS (real tool) | 10 scripts and 1 generated script, 0 findings |
| Compose file (`docker compose config`) | PASS (real tool, no daemon) | 1 file |
| Outside review, round 1 (different vendor) | 37 findings: 35 fixed, 1 accepted as a limit, 1 not a defect | `docs/GAUNTLET-ROUND-1.md` |
| Outside review, round 2 | 2 round 1 fixes judged not closed, 6 new findings (2 blockers): all fixed in 0.1.1 | `docs/GAUNTLET-ROUND-2.md` |
| Outside review, round 3 (last of the cap) | release 0.1.1 did **not** win: 1 fix confirmed, 5 judged still open. All 5 changed in 0.1.2 | `docs/GAUNTLET-ROUND-3.md` |
| Outside review, round 4 (one extra round, approved by the owner) | release 0.1.2 did **not** win: 2 more fixes confirmed, 3 findings judged still open (8 blockers). 7 changed in 0.1.3, 1 kept as a limit. **Not re-judged** | `docs/GAUNTLET-ROUND-4.md` |
| Computers on demand on a real node (token, clone, `vncproxy`, screen, agent tools, API keys) | PASS (live PVE) | Ubuntu 24.04 template; Windows template not tested (licence). Section 14 |
| Fleet keys, fleet API, fleet MCP, CLI against the fake controller and fake screen | PASS (fixture) | 16 tests (`tests/test_fleet.py`) |
| Guest channel over pinned TLS with the Linux guest agent and a fake agent-desktop | PASS (fixture) | 15 tests (`tests/test_guest_channel.py`) |
| Windows guest agent (PowerShell 5.1) over pinned TLS running the **real agent-desktop 1.3.1** on a Windows PC | PASS (real tool) | 1 test; skipped on other hosts |
| Outside review of fleet API, guest channel, app tools (Codex GPT-6.2 Astra, round 1) | 15 findings: 14 fixed with tests, 1 accepted | `docs/GAUNTLET-AGENT-API-1.md` |
| Outside review, round 2 (same reviewer, owner OK of 26/11) | round 1: 4 closed, 1 accepted, 10 partly closed, then fixed; 10 new findings (2 blockers) fixed | `docs/GAUNTLET-AGENT-API-2.md` |
| Outside review, round 3, last under the cap (owner OK of 26/11) | round 2: 10 closed, 10 partly closed, then fixed; 20 new findings (1 blocker) fixed or accepted (2 partly). **Not re-judged** | `docs/GAUNTLET-AGENT-API-3.md` |
| Gateway image step for noVNC (round 2 blocker 1) | PASS (fixture) + real archive | 3 tests (`tests/test_gateway_image.py`); the script also unpacked the real noVNC 1.7.0 archive |
| No redirect on the console's client sessions, WebSocket handshake included | PASS (fixture) | 2 tests (`tests/test_nofollow.py`), mutation-checked |
| Dialogs drop a key answer that arrives after the dialog closed or a newer one opened (fleet key, create) | PASS (browser, dev console) | manual checks with delayed answers (rounds 2 and 3) |
| Two-hop tunnel, image build on a real node | PASS (live PVE) | section 14 |
| Upgrade of a node installed with 0.1.5 (managed bridge); guest channel certificate rotation | PASS (live PVE) | section 14 |
| Controller: guest identity in SMBIOS, IP range with cloud-init | PASS (fixture) | 13 tests (`tests/test_controller_guest.py`) |
| Agent-desktop in a real Ubuntu VM, SMBIOS in clones, guest port through the firewall | PASS (live PVE) | section 14 |
| Agent-desktop in a real Windows VM | **PENDING** | needs a licensed Windows template |

Release: version 0.1.21, commit `d0af96b5e0a9d71acfde044d084ce8f38a31145a`.
Launcher SHA-256 `0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f`.
Payload SHA-256 `415a9bc83441a79a11bfc73dca3880097f9962b4a58d0ec7e08a5ec64ad26454`. Source: `releases/0.1.21/RELEASE.json`.
0.1.18 adds the Workspace page and the agent chat (section 15); 0.1.19 restyles the console; 0.1.20 loads noVNC in the workspace only for a VM screen;
0.1.21 adds the resize of a computer (section 16).
**0.1.11 and 0.1.12 cannot install on a real node; 0.1.5 to 0.1.14 cannot run computers on demand on a real node**
(section 14, findings 2 and 8): do not use them. Upgrade with the same `install` command.
0.1.11 is the first release whose stack passed the acceptance test and a browser run on real Docker (section 13):
upstream patches 0002 to 0004, the DNS exception, the backend alias, the console's shell envelope, retried job polls.
0.1.5 to 0.1.19 are superseded: do not install them. Without `[computers]` in the inventory an install behaves like
0.1.4 (commit `b1111c49`), apart from the console's picker and the two-hop tunnel.
Releases 0.1.0 (commit `f414462b`), 0.1.1 (commit `a7ec676e`) and 0.1.2 (commit `fce162f5`) are superseded: the outside
review found blockers in each. Do not install them.

**How much to trust this release.** An outside judge reviewed four releases and found defects each time (37, 8, 6, 8).
The last set was changed without a further review. The console findings are confirmed closed. The launcher and
file-handling changes of 0.1.3 are tested by the builder only. The code is reviewed, not proven.

**Real services since 28/11.** The repository is public, so GitHub Actions runs on every push: all suites and lint
on Linux, the launcher as root, and the real stack (pinned Screenbox and the lab console) on Docker with the
health checks, the acceptance test, the firewall checks and a browser run. The first runs found defects that no
fixture could: section 13. Linux-only checks that were pending (symbolic links, the launcher run by root) now run.

Commands to repeat everything that passed:

```bash
python -W error::ResourceWarning -m unittest tests.test_engine tests.test_guided tests.test_gateway tests.test_computers tests.test_controller tests.test_controller_guest tests.test_rfb tests.test_computers_console tests.test_computers_chain tests.test_guest_channel tests.test_fleet tests.test_gateway_image tests.test_nofollow
shellcheck -x -S style bootstrap.sh guest/*.sh tests/test_distribution.sh
TOKEN_FILE=<file with a read token> bash tests/test_distribution.sh
```

## 1. Private installation path - PASS (real services: GitHub API)

Evidence: `docs/evidence/distribution-0.1.21.txt`. The GitHub side is real: public repository, real token and no token, real HTTP
answers. The node is simulated. "Nothing executed" means two things were checked: no banner of the release program in
the output, and the release folder was never created.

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
| The one download call of the launcher forbids redirects and has no follow option, long or short | PASS (static check) |
| The token is in no file the test produced (searched with a pattern file, the credential file excluded) | PASS |
| Hostile launch folder: planted `tomllib.py`, `json.py` and `pal/` are not imported | PASS |
| Tampered program files beside the cached archive are not run (the program is unpacked fresh each run) | PASS |
| The per-run program folder is removed when the installer ends | PASS |
| Outside simulation the launcher text takes interpreter, install folder and credential path from fixed values | PASS (static check) |
| The launcher text hashes and unpacks the same private copy | PASS (static check) |
| Start sequence: restart in privileged mode first, `PATH` fixed for root before the options, no command substitution before that | PASS (static check) |
| Hostile environment (exported functions named `exec`, `printf`, `shift`, `set`, `cat`, `id`, no usable `PATH`): the help text still comes from the launcher, in the published form, the plain form and with `SHELLOPTS=privileged` | PASS |
| Old run folders: only the launcher's own old folder (name and marker) is removed. A new one, an unmarked one and other folders stay | PASS |
| Folder check taken from the launcher text: owner, group write, other write, sticky folder, file, missing folder (10 cases, owner and mode from a stub) | PASS (fixture) |
| Folder check with a real symbolic link on the way | **PENDING** (needs Linux) |
| The launcher run by root: rehearsal under `/root` works, under `/tmp` and through a link it stops with exit 3 | **PENDING** (needs Linux and root) |

Not covered: a real redirect from GitHub (the launcher refuses all redirects, so a redirect is a failed download);
the hidden token prompt of the single guided command (typed input cannot be driven by this test);
the root branch of the launcher on a real file system (fixed `PATH`, folder checks, credential owner): the two PENDING rows above.
A CI step runs the whole file as root on Linux. It has **never run**. Expect defects in it.

## 2. Host protection - PASS (fixture)

`tests/test_engine.py`, class `HostProtection`. Each case runs `plan` and `install`, checks the exit code, and checks
that the simulator recorded **zero** `qm` commands and that no snippet file was written.

Wrong node. Wrong cluster. Storage without space. VMID owned by another VM. VMID owned by an LXC container.
Lab bridge that carries the default route. Bridge missing. Snippets not enabled. Not enough available RAM.
Planned IP that already answers. Unsupported PVE (exit 4). Not root (exit 3). Management bridge used as lab bridge (exit 2).
An existing bridge with a physical port raises a warning in the plan.

Concurrency: a second installer is refused while the first holds the lock (exit 9). Two installs started together
create exactly one VM. A VMID taken by someone else between the plan and the creation is detected and left untouched.

## 3. Provisioning and recovery - PASS (fixture)

- Plan, then install. The VM carries the deployment tag, the deployment id in its description and the recorded UUID.
- A second healthy install creates **zero** resources, writes nothing to Proxmox and keeps the credentials.
- Failure after the VM exists: exit 6, the rerun reports the VM as repaired, one `qm create` in total.
- Crash between `qm create` and the journal record: the rerun adopts the VM, no second VM.
- Failure during guest setup: exit 6 with the log path, the rerun completes. Services never ready: exit 7.
- Drift: a stopped VM is repaired, a deleted VM is recreated and reported.
- Another host answering on the VM address is rejected before any file is transferred.
- Corrupt cloud image, corrupt upstream source, file altered in transit: exit 8 each.
- A clone leaves the template's bridge before it boots, with every network card it has. A VM with any card off the lab
  bridge is never started.
- Rollback is two steps: a preview with an id, then apply with that id. The id is a digest of everything shown.
  A changed list is refused.
  `disposable` removes only the diagnostic VM and leaves a foreign VM running. `last` refuses to erase user data
  without the flag. `purge` needs the confirmation and keeps manifest and journal. A VM that lost the installer's
  identity is left alone with its snippet (exit 10). Identity is checked again after the stop, right before the destroy.
  A snippet that was edited after the install is left in place. A snippet with content of an earlier run of this
  installation is removed. `last` after an upgrade returns to the previous release.
  `qm destroy` is never asked to remove unreferenced disks.
- Full-desktop profile: the clone moves to the lab bridge. A missing template skips that VM only.
- Files in folders that administrators use too (cloud-init snippet, network helper): created only on a free name,
  kept when identical, replaced or removed only when the content is content this installation wrote. A foreign file
  under the snippet name, or a snippet edited by an administrator, stops the install with exit 6 and stays untouched.
  A folder under the name is left alone. Refusing a symbolic link: **PENDING** (the test needs Linux).

Limit: the simulator answers the command lines the engine sends. It proves decisions, ordering and recovery.
It does not prove that real `qm`, `pvesh` and `pvesm` accept those command lines or answer in that format.

## 4. Application integration - split

**Console, policy, proxies: PASS (fixture).** The console is real code. Screenbox is the fake.

- Anonymous requests get nothing. 16 path tricks (dot segments, encoded separators, prefix abuse), GET and POST,
  none reaches the backend. Login, forced change of the initial password, session rules, rate limit also under
  14 parallel guesses, CSRF and origin checks.
- Create shows four stages and returns the agent key once. Only a hash of the key is stored.
- The upstream admin cookie never reaches the browser. Public share links are refused.
- A desktop created outside the console is adopted and assigned to its own agent.
- The operator session, the desktop mapping and the agent key survive a console restart.
- A session id of the agent endpoint works only with the key it was issued to (POST, GET, DELETE) and does not survive
  a key change. Repeated headers, repeated JSON keys and malformed parameters are refused before the backend.
  The backend receives the checked encoding, batch text included. A batch cannot name another desktop at any depth.

**Browser, by hand, on the fake backend: PASS (fixture).** Login, forced password change, create with progress, key
dialog, card labelled "Desktop in container Docker ... Non è una VM Proxmox", viewer page, 375 px width, light and
dark theme, no console error. Screenshots: `docs/evidence/ui-fixture/`. They were taken before the review fixes;
no page was changed by those fixes.

**Real backend and real frontend together: PENDING.** Dependency: a Docker host. Job `real-services` in
`.github/workflows/ci.yml` and `tests/ui_real.py` have **never run**. Expect defects in them.
Creating the second desktop through the real frontend is therefore **not proven**.

## 5. Agent control and the human view - PASS (fixture), real run PENDING

Fixture: through the scoped endpoint an agent uploads a page, opens it, types a marker, submits. The operator types
through the dashboard into the same page (`viewer.takeover`). The operator's screenshot changes and differs from the
other desktop. A stream frame arrives through the console.

What this does not show: that a real VNC stream carries the picture, and that real key events land in a real
browser. The same steps are in `python -m palgw.acceptance` for the real stack: PENDING.

## 6. Persistence and isolation - split

| Claim | Status | Evidence |
|---|---|---|
| Files survive stop and start, running programs do not | PASS (fixture) | `Lifecycle`, `AcceptanceScript` |
| Reset gives a clean desktop, the export stays, the key still works | PASS (fixture) | same |
| Agent B is refused on desktop A for every tool name the upstream server lists and the policy knows (20 names that take a desktop), and in a mixed batch | PASS (fixture) | `AgentScope` |
| Lifecycle, identity and overview tools are refused to agents | PASS (fixture) | `AgentScope` |
| The admin token and credentials in the URL do not open the agent endpoint | PASS (fixture) | `AgentScope` |
| The acceptance test fails when: the policy is removed; the Docker API is reachable; the lab cannot be probed; egress is not as configured; operator input does not arrive | PASS (fixture) | `AcceptanceScript`, five negative tests |
| From inside desktop A, TCP connections fail to: desktop B (4 ports, each address), backend, dashboard, Docker API proxy, console, VM, lab gateway. Outbound Internet as configured | PASS (real services: CI) and PASS (live PVE) | `isolation.network`: CI acceptance step (section 13); 19 probes on the real node, before and after a reboot (`docs/evidence/live-pve-lab-20261129/07-acceptance.txt`, `14-acceptance-after-reboot.txt`) |
| Desktop A sees only its own folder of the data volume | PASS (real services: CI) and PASS (live PVE) | `isolation.volume`, same runs |
| The upstream patch applies to the pinned file and refuses any other file | PASS (real tool) | run on the pinned file, the patched file and an altered file |

The isolation of desktops rests on three upstream gaps found by reading the source (`docs/DECISIONS.md`, D2) and on
the fixes for them. `isolation.network` and `isolation.volume` pass on real Docker in every CI run and passed on the
real node. The probes cover the listed addresses and ports only: treat the isolation as shown for those, not as proven in general.

## 7. Startup and recovery - split

- Console restart keeps state and access: PASS (fixture).
- After a simulated power cycle of the VM, `status` reads healthy: PASS (fixture). This does **not** exercise the
  systemd units. Automatic start of firewall, Docker and stack after a real reboot: **PENDING** (live run).
- Scoped rollback of disposable resources with a foreign VM intact: PASS (fixture).

## 8. Guided mode and node changes - PASS (fixture), live PENDING

Stock node: three confirmations and no other question, then bridge, snippets, VM and stack. Existing bridge reused
with no node change. Cancel changes nothing. Declining the plan writes only the inventory. Advanced answers honoured.
Pending network changes block the bridge. A failed `ifup` restores `/etc/network/interfaces` byte for byte.
A second install does not touch the node. `purge` removes only this installation's block (also when another installation's name starts the same way), leaves a
stanza that was rewritten, edited or has no recorded digest, and takes back only the `snippets` setting.
A helper script that was edited is never executed by the installer: no `ifdown`, the bridge and its stanza stay, exit 10.
A foreign file under the helper name stops the install before any interface is touched. An interfaces file that
someone else changed during the install is not overwritten. A rehearsal never uses the real inventory path.
The generated helper passes ShellCheck and stops on the first failed rule.

Not proven: real `ifup` with ifupdown2, the NAT and isolation rules on a real node, working egress for guests.

## 9. Assumptions the stand-ins copy, which the first real run must settle

1. Proxmox CLI syntax and JSON as sent and parsed: `qm create`, `qm set --scsi0 ...,import-from=`, `qm disk resize`,
   `--cicustom user=`, `pvesm path`, `pvesm set --content`, `pvesh` paths and field names.
2. cloud-init in Debian 13 genericcloud accepts the injected SSH host key and the `pal` user as written.
3. The MCP endpoint of Screenbox 0.16.1 answers single POST requests as the console and the acceptance client expect.
4. `volume-subpath` passes through the upstream Docker API proxy and the Docker CLI inside the upstream MCP image.
5. With container-to-container traffic off on the desktop bridge, the `DOCKER-USER` allow rules still let backend and
   dashboard reach the desktops, and the default-bridge setting does not break desktop egress.
6. The upstream dashboard in `token` mode accepts the Bearer header for `/view`, `/vnc/<id>` and `/api/input`.
7. `desktop_chrome` `click` and `eval`, and dashboard input of type `type`, behave as the acceptance script uses them.
8. A new desktop shows a screen within 120 seconds on the lab hardware.
9. `ifup` of a new stanza with a `post-up` helper works on the node. Docker starts only after `pal-firewall`.
10. The backend hands out session ids in a response header, or none at all. A client that sends a session id the
    console has not seen (for example after a console restart) gets 404 and must initialize again.
11. The Debian cloud image has `python3` before any package is installed (the egress check uses it).

## 10. Computers on demand - PASS (fixture), live PENDING

Contract: `docs/PLAN-COMPUTERS.md`. Built by three Gemini workers in parallel, each on its own files; every test was
run by the orchestrator. Three test layers:

- **Each part alone.** Installer on the simulator (inventory, plan group and digest, install once, rerun creates
  nothing, token secret in no output, PVE 9 privilege names dropped, foreign VM in the range blocks the plan, purge
  removes only our computers and items). Controller against the fake Proxmox API over pinned TLS (signature, nonce,
  replay, client address, quota, ownership, network check after clone, single-use screen session, relay).
  Agent control against a fake RFB server (DES vectors, VNC auth, screenshot pixels, events, timeouts, every tool).
- **Console end to end.** Agent key -> console -> fake controller -> WebSocket -> fake RFB server: screenshot,
  click and typed keys arrive; an extra `computer_id` is refused; one computer's key opens only that computer;
  a rotated key stops working; anonymous and cross-site requests get nothing.
- **Real parts together.** The config the installer writes loads in the real controller. The real console creates,
  stops and destroys a VM through the real controller and the fake Proxmox API, and the screen relay carries bytes
  through both hops.

Not shown: anything against a real Proxmox API. The fake copies the API as documented; plan section 5 lists the
assumptions the live run must settle.

## 10b. Fleet API, CLI and app tools - PASS (fixture), live PENDING

Contract: `docs/PLAN-AGENT-API.md`. Built by the orchestrator (agy pools empty); reviewed by Codex.

- **Fleet keys**: made and revoked by the operator only (session and CSRF); shown once; a revoked key gets 401 at
  once; a key lists, uses, stops, resets and deletes only the computers it created (REST and MCP, checked by removing
  the owner rule and seeing the tests fail); jobs are private to their key; 20 failures from one address give 429;
  unknown `/fleet` paths are never forwarded to the upstream dashboard.
- **CLI**: runs the real `pal-lab.py` against the console: types, create, list, screenshot to file, click, app with
  stdin, shell, delete; exit codes 0/1/2; the key never appears in output.
- **Guest channel**: per-computer tokens, only hashes stored, a reset issues a new one; the guest port serves only
  the two routes; one computer's token cannot answer another's job; app tools appear only while the guest polls;
  forbidden commands, flags, stdin misuse and extra arguments are refused before reaching the guest.
- **Real agent-desktop**: on this Windows PC the PowerShell agent ran agent-desktop 1.3.1 (`status`, `list-apps`)
  and a PowerShell shell job through the console, end to end, over pinned TLS.
- **Pinned TLS**: an agent given another pin, or a plain http address, never connects; the console refuses a
  controller whose certificate is not the pinned one; the installer makes the controller certificate once and hands
  its pin to the console.
- **Coordinate frame**: a 2560x1600 screen gives a 1280x800 image; frame points map back to screen pixels.

Not shown: agent-desktop inside real VMs, SMBIOS values in real clones, cloud-init addresses, the PAL-GUEST
firewall chain on a real Docker host, the Linux installer (needs root and systemd). The Linux guest agent ran only
on Windows with Python standing in for bash.

## 11. Optional profiles

- Full desktop (clone of a Proxmox template): clone path PASS (fixture). Browser access gateway: **not implemented**.
- LXC: **not implemented**.

## 12. Known limits

- Console traffic between node and VM is plain HTTP on the lab bridge (decision D6).
- DHCP for guests is not supported. TLS on the console is not implemented.
- No lock spans the identity check of a VM and `qm destroy`. The check runs twice, the second time right before the destroy.
- The launcher protects itself only when it is started as published, with `/bin/bash -p`. As root it refuses folders
  that others can write, `/tmp` included, and a path with a symbolic link (for example `/opt` as a link).
- Open items of the last review: `docs/GAUNTLET-ROUND-4.md`, section "What stays open".
- Computers on demand: macOS templates depend on the owner's own build and license decision; iOS is not offered.
  Agent screenshots use raw RFB encoding: a full 1920x1080 frame is about 8 MB on the lab bridge; parsing it in the
  console takes about 0.3 s, scaling and PNG encoding another second in a worker thread.
- Computers on the lab network can reach each other and the app VM's own services (for example SSH with key
  authentication). The VM firewall closes the console port to them and opens only the guest port. Isolation between
  lab VMs needs the Proxmox firewall; it is not configured by the installer.
- Computers on demand: the controller's token sees only its own pool, so it picks a VMID without seeing VMs that
  someone else adds later in the same range. Proxmox then refuses the clone and the create fails with an error.
  Nothing is destroyed: every delete re-checks ownership. Keep the computer VMID range free of other VMs.
- The simulator once wrote test data to `G:\var\lib\proxmox-agent-lab` on the development PC (path bug, fixed).
  The folder holds only simulated data and can be deleted.

## 13. Continuous integration on Linux and real Docker (since 28/11) - PASS (real services: CI)

Workflow `.github/workflows/ci.yml`, GitHub-hosted Ubuntu 24.04 runners. Job `fixture`: ShellCheck 0.11.0, pyflakes,
every test suite, the launcher as root (download test with the Actions token), Compose validation, payload
determinism. Job `real-services`: the pinned upstream verified by tree digest, the guest setup on the runner's Docker,
health, a second setup that changes nothing, the acceptance test (10 checks), console exposure from two network
namespaces, listening sockets, a Docker restart, a browser run.

What the first runs found, each fixed and kept as a check:

| Found | Cause | Fix |
|---|---|---|
| Console image did not build | `typing_extensions` missing from the hash lock (aiohttp needs it on Python 3.12) | lock regenerated with it |
| Simulation wrote outside its folder | the image cache path was used as is in a rehearsal | node paths map below the simulation folder |
| Health check refused (HTTP 400) | the backend needs an MCP session; the check sent a bare request | `initialize` first, as a client does |
| Viewer "container IP not found" | the dashboard reached the backend by a name that resolved to its desktop-network address, which the firewall drops | control-only alias `mcp-control` |
| Builds and desktops lost DNS on some runners | the VM's resolver was on a private address (10.0.0.2), which the firewall drops | port 53 open to the configured and the VM's own resolvers |
| Root launcher refused the Actions token | token format check too narrow (the token has `-` and `.`) | wider safe character set |
| A failing acceptance step passed | the step piped into `tee` without `pipefail` | bash with `pipefail` for every step |
| Shell output misread | the backend answers `desktop_shell` with a JSON envelope | console and acceptance read `stdout` |
| Agent page checks failed | script evaluation is refused, and the extension does not run on `file://` | `page_read` on a page served over local HTTP; a real click for focus |
| Reset kept old files; a new desktop could inherit them | the Docker API proxy refused deleting home volumes | upstream patch `0002` (gap G7) |
| Agent file upload never worked | `docker cp` needs `HEAD` on the archive path, refused by the proxy; then the proxy dropped the chunked archive and Docker still answered success | upstream patches `0003` and `0004` (gap G8) |
| Create dialog froze | one failed poll ended the follow loop | polls retried for two minutes |
| A slow screen failed the create and hid the agent key | 120 s readiness limit | 5 minutes, then a warning instead of a failure |

The fake backend now answers in the same shapes as the real one (shell envelope, `page_read`, refused `eval`).

## 14. First run on a real Proxmox node (29/11) - PASS (live PVE)

Node: Proxmox VE 9.3.1 (kernel 7.0.14) in a Hyper-V VM on the owner's PC, nested virtualization on, 12 cores, 32 GB.
Its own private network (10.66.0.0/24, NAT). Inventory: the example, with `managed = true` and `enable_snippets = true`.
Commands: the published ones, run as root over SSH. Evidence: `docs/evidence/live-pve-lab-20261129/` (logs and findings).

| Check (`docs/LIVE-CHECKLIST.it.md`) | Result |
|---|---|
| B: version, hostname, management route, no pending network change | PASS |
| C: plan matches the inventory (new isolated bridge with NAT, snippets on, one VM) | PASS |
| C: install with 0.1.12 | **FAIL**: `AttributeError: 'LiveRunner' object has no attribute 'node_path'` (finding 2) |
| C: install with 0.1.13: bridge, image, VM, stack, services, first desktop, console check | PASS, `INSTALLAZIONE COMPLETATA` |
| D: two-hop tunnel from the operator PC, login, forced password change | PASS |
| D: **Nuovo computer** `desk-2`: steps advance, agent key shown once | PASS |
| D: **Apri** `desk-2`: screen live, mouse and keyboard reach the desktop | PASS |
| D: `acceptance` | PASS, `pass=10 fail=0` |
| D: file in `~/workspace`, **Arresta**, **Avvia**: the file is still there | PASS |
| D: desk-2's agent key on desk-1 | refused (HTTP 403) |
| D: two desktops running together; `status` code 0 | PASS |
| E: `qm reboot 9100`: `status` back to code 0 | PASS (within 10 s of the reboot command returning) |
| E: `acceptance` after the reboot | PASS, `pass=10 fail=0` (after freeing a slot, finding 6) |
| E: second `install`: every resource `RIUSATA`, credentials kept | PASS |
| E: `rollback --mode last` preview | PASS (nothing to undo, as expected) |
| Upgrade 0.1.13 to 0.1.14 with the published command: VM reused, stack repaired, credentials kept | PASS |

Findings (all fixed unless marked):

| # | Finding | Fix |
|---|---|---|
| 1 | The recommended rehearsal (`--simulate`) could never finish: the simulator had no downloads and reported a false "no Internet" | a fresh rehearsal downloads the real public files into the simulation folder only |
| 2 | **Blocker in 0.1.11 and 0.1.12**: every real install stopped at the image step (`node_path` was on `Pve`, not on `LiveRunner`). The tests drive only the simulator | moved; new test: every public runner member the engine uses exists on the real runner |
| 3 | False `W_NO_FORWARDING`: the managed bridge forwards per interface, the check read only the global switch | the check reads the two interfaces too |
| 4 | Desktop cards side by side did not line up | button rows at the bottom of every card |
| 5 | The viewer scrolled sideways at 1024 px and cut off "Torna alla dashboard" | one column as wide as the window; CI checks 1024 px |
| 6 | Acceptance failed halfway when fewer than two desktop slots were free | capacity check first (`setup.capacity`), nothing created |
| 7 | After a reboot Screenbox reported 1280x720 for 1280x800 desktops | upstream patch `0005`; CI checks the size after a Docker restart |
| 8 | **Blocker for computers on demand in every release up to 0.1.14**: the controller runs as `pal-ctl` but its code sat below `/opt/proxmox-agent-lab`, which only root may enter (systemd 200/CHDIR) | code in `/usr/local/lib/proxmox-agent-lab/controller`, every folder 755; the installer checks that `pal-ctl` can walk the path |
| 9 | Proxmox refuses to clone a template whose card is on a bridge the token may not use (HTTP 403 `SDN.Use` on vmbr0). The design cloned first and moved the card after | the type is shown unavailable with the `qm set` command, the plan warns (`W_COMPUTER_TEMPLATE_BRIDGE`), the guide says so; the fake Proxmox now refuses such a clone too |
| 10 | Revoking a key used the browser's `confirm()` popup, which some embedded browsers dismiss; errors used `alert()` | one dialog in the dashboard's style for questions and notices |
| 11 | The Proxmox table showed no address for computers; the computer page took the console's title "QEMU (...)" | address from the controller; the page keeps "Computer <id>" |
| 12 | `pal-lab.py` garbled accented text on a Windows pipe | UTF-8 output |
| 13 | The certificate note said "Reimposta"; the button is "Reset" | wording |

Computers on demand, guest agents and upgrades (same node, releases 0.1.15 to 0.1.17). Template: Ubuntu 24.04 cloud
image with Xfce, automatic login and the lab's guest agent (agent-desktop 1.3.1), built on the node for this run.

| Check (`docs/LIVE-CHECKLIST.it.md` F.8 to F.10) | Result |
|---|---|
| Plan shows pool, token, roles, ACL, controller, firewall rule; warns about the missing Windows template | PASS |
| Controller active; HTTPS health `ok`; plain HTTP does not answer; unsigned requests from the app VM: 401 except `/v1/health` | PASS (after finding 8) |
| Privileges: PVE 9.3 accepted every privilege the installer asks for (none discarded) | PASS |
| Dashboard: Ubuntu type available, Windows grey with "Template 9002 non trovato su Proxmox." | PASS |
| **Nuovo computer** Ubuntu: VM in pool `pal-lab`, card on `vmbr1`, address from `ip_range` by cloud-init, SMBIOS identity, running | PASS (after finding 9) |
| **Apri**: screen through `vncproxy` and `vncwebsocket`; operator mouse and keyboard work | PASS |
| Agent key: `status`, `screenshot` (1280x720 from 1920x1080), `type`, `key`, `click`; an extra `computer_id` is refused | PASS |
| Guest agent: "Strumenti app attivi" within a minute; `shell` as the desktop user; `desktop` list-apps, snapshot, click by ref | PASS |
| From a light desktop the guest port 8091 does not answer (HTTP and HTTPS) | PASS |
| API keys: key A creates a computer with `pal-lab.py`; A does not see dashboard computers; key B neither sees nor deletes A's; fleet MCP lists 9 tools; after revoke A gets 401 | PASS |
| **Spegni**, **Accendi**, **Reset** (new VM from the template, same key), **Elimina** | PASS |
| A VM made by hand in the computers' VMID range is never touched; the next plan refuses the range (`E_COMPUTERS_RANGE_OCCUPIED`) | PASS |
| `rollback --mode disposable`: preview, then apply of that preview; only the diagnostic VM and its snippet removed | PASS |
| Guest channel key deleted, `install`: note shown, `gateway` recreated, a computer's agent offline until **Reset**, back after it | PASS |
| Node installed with 0.1.5 (managed bridge; 0.1.5 itself stops at the console image, the known defect fixed in 0.1.9) upgraded to 0.1.17 with computers: `RIPARATA nodo regole del bridge`, `ACCEPT` to the app VM port 8091, bridge never down (carrier changes unchanged), install completed, acceptance passed | PASS |
| `rollback --mode last` after that upgrade: return to 0.1.5 declared unavailable, with the reason | PASS |

Agent screenshots: `docs/evidence/live-pve-lab-20261129/agent-screenshot-ubu-1.png` (operator and agent text in one
session) and `agent-desktop-click-ubu-1.png` (menu opened by an accessibility click).

Still **PENDING** on a real node: a Windows template and its guest agent (needs a licence), Android and macOS templates.

## 15. Workspace and agent chat (since 0.1.18) - PASS (fixture) and PASS (live PVE), real model PENDING

The Workspace page (`/lab/workspace`) lists the computers, shows the live screen of one and holds a chat. A Claude
model drives the computer through the computer use toolset of the Claude API (`guest/gateway/palgw/chat.py`).

| Claim | Status | Evidence |
|---|---|---|
| Each of the 17 members of the toolset is either mapped to the lab's screen tools or switched off; what the screen cannot do goes back to the model as an error | PASS (fixture) | `tests.test_chat.Plan` |
| A run: the model's screenshot, click, text and key reach the VM screen; every result carries the toolset name; thinking blocks go back unchanged; the history only grows | PASS (fixture) | `tests.test_chat.Run`, fake Claude API (`tests/fake_anthropic.py`) and fake VM screen |
| After a failed action the rest of the model's turn is not run and is answered as the toolset requires | PASS (fixture) | same |
| **Ferma** ends the run at once; every open call gets an answer, so the next message continues a valid conversation; one run at a time for each computer | PASS (fixture) | same |
| Errors of the model service (bad key, rate limit, refusal, cut answer) are shown to the operator; the API key appears in no answer, event or audit line | PASS (fixture) | same, `Settings` |
| The chat needs a signed-in operator and the CSRF token; an agent key does not open it; a key of the wrong form is refused | PASS (fixture) | `tests.test_chat.Settings` |
| **Nuova chat**, **Reset** and **Elimina** forget the conversation of that computer | PASS (fixture) | `tests.test_chat.Run` |
| The page shows list, screen and chat without sideways scroll at 1440, 1024 and 375 px | PASS (real services: CI) | `tests/ui_real.py` on the real stack; also checked by hand on the dev stack |
| On the real node: the upgrade builds the console with the locked SDK; the page shows the list, the live screen of a VM and the chat; the console reaches the real Claude API, and the API's refusal of a wrong key is shown to the operator | PASS (live PVE) | `docs/evidence/live-pve-lab-20261129/31-workspace-0.1.18.txt`, `workspace-ubu-3.jpg` |
| A run with a real Claude model on a real computer | **PENDING** | needs the owner's Anthropic API key |

Limits. The chat works on Proxmox VM computers only, not on container desktops. The conversation is in memory: a
restart of the console ends it. The model has the screen tools of one computer and nothing else (no `shell`, no power).
Screenshots and chat text go to the Anthropic API: the page and the guide say so.

Look of the console (since 0.1.19). The stylesheet was restyled by hand after the rules of the Hallmark design skill
for app screens (theme Console): every colour and face is a token, hairline panels with no shadow, one filled button
on a page, state as a word in a chip, figures as label and value pairs, no tracked capitals. The skill was read only:
it was not installed and its scripts (the `sloplint` linter too) were not run, because the pre-install scan rated the
package CRITICAL. Checked by hand on the dev stack in light and dark at 1440, 1024 and 375 px.

## 16. Resize of a computer (since 0.1.21) - PASS (fixture) and PASS (live PVE)

**Ridimensiona** (card of the computer in the dashboard, bar of the Workspace) changes CPU, RAM and disk. The node
controller does it (`pal/controller/server.py`, `resize`); the console passes the request and lets a Linux guest take a
live change into use (`guest/gateway/palgw/computers.py`).

How it works, as measured on the node (Proxmox VE 9.3, Ubuntu 24.04 guest, kernel 6.8): a Linux computer starts with
the hotplug classes `cpu` and `memory`, NUMA, `cores` set to the most one computer may have and `vcpus` set to the
CPUs in use. Proxmox then changes `vcpus` and the memory while the VM runs. `cores`, `hotplug` and `numa` only change
at a start. When a change cannot go in live, Proxmox answers with an error and keeps it for the next start: the lab
reports that as "after a power cycle", not as a failure. Windows, Android and macOS computers keep the hardware layout
of their template; their CPU and RAM change at the next start.

| Claim | Status | Evidence |
|---|---|---|
| A new Linux computer gets the live layout; other systems keep plain values; the list and the quota count the CPUs in use | PASS (fixture) | `tests.test_resize` |
| Grow and shrink of CPU and RAM and grow of the disk take effect on a running Linux computer, which is never stopped | PASS (fixture) and PASS (live PVE) | `tests.test_resize`; `docs/evidence/live-pve-lab-20261129/32-resize-0.1.21.txt`: 2 to 4 CPUs, 4 to 6 GB, 20 to 24 GB at 50 s of uptime, read inside the guest (`nproc` 4, 6 GB, root 23G) |
| A change Proxmox keeps for the next start is reported as such, and comes into effect after **Spegni** and **Accendi** | PASS (fixture) and PASS (live PVE) | same; live: 6 to 2 GB of RAM stopped at 4 GB, the answer said `restart`, and after the power cycle the guest had 2 GB and nothing was waiting |
| A change of mind (the old value again) removes the waiting change | PASS (fixture) | `tests.test_resize` |
| A Linux computer made by an older release is prepared by one power cycle, then changes live | PASS (fixture) | same |
| Refused with no change on the node: a smaller disk, RAM not in whole GB, more cores than one computer may have, over the quota of the lab, more RAM than the node has free, a computer of another deployment, an unsigned request | PASS (fixture); three of them PASS (live PVE) | `tests.test_resize`; live evidence, "refusals" |
| A storage that refuses the new disk is reported and CPU and RAM stay as they were | PASS (fixture) | same |
| No resize while a create or a reset holds the quota | PASS (fixture) | same |
| After a live change the console asks the Linux guest to switch on new CPUs and to grow partition and file system; without the guest agent or its `sudo` the answer says the step is left | PASS (fixture) and PASS (live PVE) | `tests.test_computers_console.Resize`; live: `"guest": {"cores": "done", "disk_gb": "done"}` |
| Only a signed-in operator resizes; an agent key does not; the change is in the audit log | PASS (fixture) | `tests.test_computers_console.Resize` |
| The dialog in both pages: limits from the quota, one line of result for each size | PASS (hand check, dev stack) | 1440 px, dark theme; the real-stack browser run checks that the script loads and that a container desktop has no such button |
| The Linux template has no screen lock and switches on hot-added CPUs by a udev rule | PASS (live PVE) | template 9001 rebuilt with the two changes of `guest-tools/linux/install.sh`; live evidence: no locker in the session, CPUs in use at once |
| Resize of a Windows, Android or macOS computer on a real node | **PENDING** | needs those templates |

Limits. A live reduction of RAM depends on the guest: Linux gives back only memory blocks it can empty. 4 to 3 GB went
in live in a probe; 6 to 2 GB and 2 to 1 GB waited for the power cycle. The list shows what runs now, so a waiting
change is not visible there until the power cycle; the quota is checked against what runs now. A disk never shrinks.
Right after a live change the list can show the old figures for about ten seconds (Proxmox refreshes its resource
list on a timer).

Findings of this round on the real node.

1. The owner pasted an Anthropic API key as the *name* of a lab API key, in the dashboard, and the chat stayed "not
   configured". A name is stored and shown in clear. Fix: a name that looks like a secret is refused with a pointer to
   **Impostazioni agente** (`tests.test_fleet`); the chat panel now has an **Imposta la chiave** button where the task is written.
2. The Ubuntu template locked its screen after some idle minutes (light-locker) and asked for the password of a user
   that logs in by itself. Fix: the guest installer hides the lockers for the desktop user.
3. Replacing a template (destroy and create the same VMID again) removes the controller's permission on it: Proxmox
   deletes the ACL with the VM, and the catalog says "Template 9001 non trovato". Running `install` again puts the
   ACL back (`E:` log 48 and 49 of the run). The guide says so.
