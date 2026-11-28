# Design decisions and findings

Each entry says what was decided, why, and what evidence it rests on.
Evidence labels: **observed** (read or run directly), **derived** (computed from observations), **inferred** (judgment).

## D1. Screenbox 0.16.1 is the desktop runtime, behind a lab console

- **Decision:** reuse Screenbox at commit `4ed01c4c` for desktops, the MCP server and the screen viewer.
  Put an original console (`guest/gateway`) in front of it as the only published entry point.
- **Why a console:** three requirements are not met by Screenbox alone.
  1. *Operator login.* The upstream dashboard default (`SCREENBOX_DASHBOARD_AUTH=auto`) gives every browser visitor the
     admin token as a cookie. There is no login screen. (observed: `dashboard/server.py` lines 43-83, `dashboard/config.py`)
  2. *One agent, one desktop.* Upstream lets any authenticated agent use any desktop that is not assigned. Desktops created
     with the admin token are not assigned. (observed: `src/screenbox/access.py` `check_desktop_access`)
  3. *Lifecycle words.* Upstream has stop, pause, destroy, delete-data and snapshots that restore themselves on create.
     The lab needs four words with one meaning each: stop, start, reset, export.
- **What the console adds:** operator account and sessions, one agent identity per desktop with a default-deny tool
  policy, fixed lifecycle meanings, an inventory that names the resource type, and an authenticated proxy to the upstream viewer.

## D2. Upstream isolation gaps and how each is closed

| # | Gap in upstream 0.16.1 | Evidence | Closed by |
|---|---|---|---|
| G1 | Every desktop mounts the whole shared data volume read-write. The desktop user has uid 1000, the same as the MCP server. A shell in desktop A can read B's snapshots and logs and edit `screenbox.db` (agent keys, assignments). | observed: `manager.py` `create()` `-v {data_volume}:/data/screenbox`; `globals.py` `Registry(config.base_dir / "screenbox.db")`; both Dockerfiles use uid 1000 | `guest/patches/0001`: mount only the desktop's own folder (`volume-subpath`). Checked by `isolation.volume`. |
| G2 | The desktop VNC server has no password (`-SecurityTypes None`, not bound to localhost). Desktops share a Docker network, so A can connect to B's screen. | observed: `docker/entrypoint.sh` lines 183-192; `manager.py` `docker network connect` | Compose: `enable_icc=false` on the desktop bridge, `icc=false` on the default bridge. `firewall.sh` rules 2-3. Checked by `isolation.network`. |
| G3 | The Docker API proxy is on the same network as the desktops and has no authentication. A desktop can reach it and create containers on the host. | observed: upstream `docker-compose.yml` (one network `screenbox`), `docker/proxy/docker-proxy.py` filters only method and path | Compose: the proxy lives on an internal `control` network. No desktop is attached to it. |
| G4 | Unassigned desktops are usable by every agent. | observed: `access.py` | Console assigns each desktop to its own agent and repairs the invariant every 10 seconds. |
| G5 | Public share links give stream access by URL token, without login. | observed: `dashboard/server.py` lines 61-67 | Console refuses `/s/`, `/share-vnc/` and the share API. |
| G6 | The admin token is accepted in the query string. | observed: `auth_middleware.py` | Console refuses credentials in the URL on `/mcp`. Upstream ports are not published. |
| G7 | A desktop's home volume is never deleted: the Docker API proxy allows no `DELETE` on volumes, and `delete_data()` ignores the failure. A reset keeps the old files; a new desktop with the same name gets them. | observed on real Docker (CI acceptance `reset.clean`, 28/11); `manager.py` `delete_data()`; `docker-proxy.py` `ALLOWED` | `guest/patches/0002`: the proxy may delete `screenbox-<id>-home` volumes only. Checked by `reset.clean`. |
| G8 | The agent file upload never works: `docker cp` first stats the target with `HEAD` on the container archive path, which the Docker API proxy refuses; then the proxy drops the chunked archive body, so Docker extracts nothing and still answers success. | observed on real Docker (CI acceptance, 28/11: `uploaded: false`); `manager.py` `file_upload()`; `docker-proxy.py` `ALLOWED` | `guest/patches/0003` (`HEAD` on that path only) and `0004` (chunked bodies forwarded). Checked by `files.upload`. |

G1-G3 rest on source evidence and the CI acceptance on real Docker (public repository since 28/11); G7 was found there.
The live run must confirm them on the node. G1 deserves a private report to the upstream author.

## D3. The engine is Python (standard library), the launcher is Bash

- **Decision:** `bootstrap.sh` checks the node, downloads, verifies and starts. Everything with state (plan, journal,
  reconcile, rollback) is in `pal/`, Python 3.11+, no third-party package.
- **Why:** a journal with crash recovery and ownership checks is fragile in shell. Python 3.11 is present on every
  supported Proxmox VE (8.x ships 3.11, 9.x ships 3.13). `tomllib` gives a commentable inventory with no dependency.

## D4. Private distribution: commit-pinned Contents API, two digests

- The operator command fetches `bootstrap.sh` at a full commit SHA through the GitHub Contents API (raw media type)
  and checks its SHA-256 before running it.
- `bootstrap.sh` carries the SHA-256 of the payload, stamped at release. It verifies the payload (download or local
  bundle, same function) before unpacking.
- No request with a credential follows a redirect. The credential file is validated as one header line before use.
- Verified against the real private repository: `docs/evidence/`.

## D5. Guest identity without trust on first use

- The installer generates the guest's SSH host key and injects it with cloud-init (`cicustom`, snippets storage).
  The first SSH connection already pins that key. Then it reads `/etc/pal/identity` and compares the deployment id.
- Cost: a storage with `snippets` content is required. The installer can enable it when the inventory says so.

## D6. Access route: SSH tunnel through the node, plain HTTP inside the lab bridge

- The console is published on the VM's lab address. The VM firewall admits only the allowed sources (default: the node).
- The operator uses `ssh -L` through the node. Browsers treat `localhost` as a secure context.
- **Known limit:** between node and VM the traffic is HTTP. Another VM on the same lab bridge that can spoof ARP could
  read it. Acceptable for a lab with one operator. TLS on the console is the fix if full-desktop VMs join the bridge.

## D7. Guided mode and node changes (after Stefan's note about community-scripts.org)

- Running the launcher with no command gives the flow of the Proxmox community helper scripts: confirm, default
  settings read from the node, optional advanced questions, plan, install.
- On a stock node there is no isolated bridge. The inventory can ask the installer to create one (`network.managed`)
  and to enable snippets (`storage.enable_snippets`). Both appear in the plan under "Modifiche al nodo".
- The bridge is one marked block appended to `/etc/network/interfaces` plus one helper script. Only the new bridge is
  brought up. The file is replaced atomically, restored on failure, and removed by `rollback --mode purge`.
- Lab guests get NAT to the Internet. They cannot open connections to the node or to private networks.

## D8. What "stop" means

`docker stop`: the processes end. **Disk is kept** (home volume and container file system). **RAM is not kept.**
Upstream "pause" (freeze with RAM) and idle auto-pause are switched off, so the word has one meaning in the UI,
in the tests and in this document.

## D9. Simulator ships with the product

`--simulate DIR` runs the same engine against a simulated node. It is explicit, prints a banner, writes its state
under DIR, and a live run refuses a state directory created by a simulation. It is also a rehearsal tool for the operator.

## D10. Tools used to study the upstream

- **Source reading** did the main work: Screenbox is open source, and both reverse-engineering skills say to read
  the source when the question is about source.
- **craft-anything 0.6.1** (`js-app-map`, deep mode) mapped the browser side of the upstream dashboard: 66 source
  files, 6 network endpoints, coverage partial (62 of 78 examined), evidence id `ev_283a5632a98f61f7...`.
  Derived fact used in the design: the dashboard pages use root-absolute paths (`/api/...`, `/ws/events`,
  `/vnc/<id>`, `/novnc/...`), so the console must serve them at the same paths and cannot move them under a prefix.
  Cross-checked with a text search of the same files (observed).
- **REA (reverse-engineer-anything)** was loaded and not run: no claim in this project depended on a shipped binary.
  Its evidence discipline (observed, derived, inferred; state what was not searched) is used in this file and in the test report.
- Both tools can record a live web application. That would have been the right use on a running Screenbox.
  It was not possible: no Docker host was available.

## D11. Changes made because of the outside review

See `docs/GAUNTLET-ROUND-1.md`. The ones that changed the design:

- The firewall unit starts before Docker and Docker requires it. If the rules cannot be installed, no container starts.
- Rollback is two steps. `--apply` needs the id printed by the preview, so nothing is removed that the operator did not see.
- The console checks the raw request path and refuses to forward anything without an operator session, whatever route matched.
- A VM is started only when its network card is on the lab bridge.

## D13. Files and folders that the installer shares with other people (round 4)

See `docs/GAUNTLET-ROUND-4.md`.

- The launcher starts itself again with `/bin/bash -p` before anything else. In that mode bash imports no function and
  no start-up file. As root it then fixes `PATH` and drops the loader and interpreter variables, before the options are read.
- As root the launcher creates and uses folders only when every folder from `/` down is a real directory of root that
  nobody else can write. A sticky folder such as `/tmp` is refused. This is stricter than needed. It is simple to check.
- A file in a shared folder (snippet, network helper) is created only when the name is free. It is replaced or removed
  only when its content is content that this installation wrote. The record is saved before the file is written.
- A changed network helper is never executed by the installer: the check comes before `ifdown`.
- `/etc/network/interfaces` is replaced only when it still holds the text that was read.
- Not done: a lock between the identity check and `qm destroy`. Proxmox has no conditional destroy. A possible way
  (`qm set --lock` with `--digest`, then `qm destroy --skiplock`) is not used because it cannot be tested without a
  node, and a wrong guess would leave a locked VM. It is a question for the live run.

## D12. Not done, on purpose

- LXC profile: not implemented.
- Browser access to full-desktop VMs (Guacamole): not implemented. The clone path is implemented and fixture-tested.
- DHCP for guests: not supported in this version. Static addresses from the inventory.
- TLS on the console: see D6.

## D15. Fleet API, CLI and app tools with agent-desktop (owner request, 2026-11-26)

Plan and contract: `docs/PLAN-AGENT-API.md`.

- **agent-desktop (Vercel Labs, Apache-2.0) over open-computer-use.** Stable Windows and Linux support, 57 commands, headless
  by default, one JSON envelope per command. Its sandbox providers are compiled in, so the lab uses it inside the VMs and
  is not itself an agent-desktop provider.
- **The guest agent polls the console.** No port opens in the VM and the console never needs a VM's address. The console
  answers it on a second listener (port 8091) with two routes only; the VM firewall lets only the lab network reach it.
- **Identity through SMBIOS.** The controller writes a per-computer token and the console address into the clone's
  `smbios1` (serial, family). Templates stay generic. A reset issues a new token. The console keeps only hashes.
- **One coordinate frame.** Screenshots are scaled to fit 1280x800 and every coordinate is a point of that image, so
  agents never convert coordinates. Scaling runs in a worker thread, not on the event loop.
- **Fleet keys see only their own computers.** Revocation is immediate. Quota stays in the controller.
- **Built by the orchestrator itself.** Both agy pools were empty (note of 25/11); Codex was kept for the review.

## D14. Computers on demand (owner request, 2026-11-22)

Plan and contract: `docs/PLAN-COMPUTERS.md`.

- **A separate controller on the node, not the console.** Creating VMs needs a Proxmox credential. The console runs in
  the same VM as the agent desktops, so it must not hold one. A small controller on the node holds a token that Proxmox
  itself limits to one pool, the templates, the VM storage and the lab bridge. The console signs each request with a
  shared secret, a timestamp and a random nonce; the controller also checks the client address.
- **Proxmox draws the screen.** The VM's screen comes from Proxmox's own VNC console (`vncproxy` and `vncwebsocket`),
  relayed byte for byte by the controller and the console. No VNC server or agent is needed inside the guest, so every
  template type works the same way. The operator sees it with noVNC; agents use the same stream through a small RFB client.
- **The key decides the computer.** Agent tools take no computer id. Any extra argument is refused.
- **Templates are the operator's.** The installer never downloads an operating system for a computer type. Licenses
  (Windows, macOS) stay the owner's decision. iOS is not offered: nothing runs iOS on this hardware.
- **Built by three Gemini workers in parallel** (owner rule of 2026-11-22: Gemini only, Codex saved for later). Each worker
  owned separate files. The workers could edit files but not run commands; the orchestrator ran every test. Integration
  found two defects that the separate parts could not show alone: a signature collision for equal requests in the same
  second (fixed with the nonce), and an agent screen connection that was never closed (typed keys were lost).
