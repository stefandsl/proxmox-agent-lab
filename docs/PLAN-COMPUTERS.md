# Plan: "New computer" in the lab console (Proxmox VMs on demand)

Owner request, 2026-11-22: a button in the console that deploys an environment as a real Proxmox VM, like Orgo.
Linux, Windows, Android and macOS (from the owner's own template). iOS is out: no emulator runs iOS on this hardware.

Status words of `docs/TEST-REPORT.md` apply. Everything here is PENDING on a real node until the live run.

## 1. What the operator sees

- **New computer** opens a picker with one card per type: Linux desktop (container, as today), and every VM type that
  the inventory defines (for example Linux VM, Windows 11, Android, macOS).
- A card shows CPU, RAM and disk of the type and whether it can start now ("12 of 32 GB RAM in use").
  A type whose template is missing is shown greyed out with the reason.
- After the click: progress stages (capacity check, clone, network check, start, screen ready), then the agent key once.
- Each computer card has **Open** (screen in the browser, mouse and keyboard), **Stop**, **Start**, **Reset**
  (back to the clean template), **Delete**, **Agent access**.
- A card says what the computer is: "VM Proxmox 9301 (QEMU), clone of template 9001". Containers keep their label.

## 2. Parts

```
browser --HTTPS/HTTP--> lab console (app VM, aiohttp)  --signed HTTP + WS-->  node controller (Proxmox node)
                          |  agent MCP for VM computers                         |  Proxmox API token, pool only
                          |  RFB client (screenshot, mouse, keys)               v
agent  --MCP-----------> /mcp                                          Proxmox API 127.0.0.1:8006
```

### 2.1 Node controller (`pal/controller/`, new; runs on the Proxmox node)

- Python standard library only. Runs as system user `pal-ctl` (no shell, no sudo), unit `pal-controller@<deployment>.service`.
- Listens on `<lab gateway IP>:8790` only. A firewall rule lets only the app VM address reach that port.
- Holds a Proxmox API token `pal-ctl-<deployment>@pve!lab` with privilege separation. The token's ACLs cover only:
  the pool `pal-<deployment>`, the template VMIDs (`VM.Clone`, `VM.Audit`), the VM storage (`Datastore.AllocateSpace`,
  `Datastore.Audit`), the lab bridge (`SDN.Use` on `/sdn/zones/localnetwork/<bridge>`) and the node itself read only
  (`Sys.Audit` on `/nodes/<node>`, for the free memory of the quota check). It cannot touch any other VM.
- TLS to `https://127.0.0.1:8006` is pinned to the SHA-256 fingerprint of the node certificate, read at install time.
- Every request from the console is signed: headers `X-PAL-Time` (unix seconds), `X-PAL-Nonce` (32 random hex
  digits) and `X-PAL-Signature` = hex HMAC-SHA256(secret, METHOD + "\n" + PATH_WITH_QUERY + "\n" + TIME + "\n" +
  NONCE + "\n" + hex SHA-256(body)). Refused when the time is more than 60 s off, when the nonce repeats within
  120 s, or when the signature does not match. (Without the nonce two equal requests in one second would collide.)
- Config file `/etc/pal-controller/<deployment>/config.json` (root:pal-ctl 0640). Schema in section 3.

API (JSON, all under `/v1`):

| Method and path | Meaning |
|---|---|
| `GET /v1/health` | `{"ok": true, "node": ..., "version": ...}`. Unsigned. Says nothing else |
| `GET /v1/catalog` | the types: `id, label, os, cores, memory_mb, disk_gb, template_vmid, available, reason` |
| `GET /v1/quota` | limits and use: `computers, cores, memory_mb, disk_gb` each `{used, max}`, plus `node_free_memory_mb` |
| `GET /v1/computers` | computers of this deployment: `id, type, vmid, name, status, cores, memory_mb, disk_gb, created` |
| `POST /v1/computers` `{"id": "win-1", "type": "windows"}` | starts a job, answers `202 {"job": "<id>"}` |
| `GET /v1/jobs/<job>` | `{state: running|done|failed, stage, stages, error, result}` |
| `POST /v1/computers/<id>/start`, `/stop`, `/reset` | `stop` = hard stop. `reset` = destroy and clone again (job) |
| `DELETE /v1/computers/<id>` | destroy (job) |
| `POST /v1/computers/<id>/vnc` | asks Proxmox `vncproxy` (websocket=1, generate-password=1). Answers `{"session": "<id>", "password": "..."}` |
| `GET /v1/computers/<id>/vnc/<session>` (WebSocket upgrade) | relays bytes to Proxmox `vncwebsocket`. The session is single use and expires after 30 s |

Rules that every action follows:

- Computer ids match `^[a-z0-9][a-z0-9-]{0,30}$`. VM name is `pal-<deployment>-<id>`.
- VMIDs come only from `vmid_range` in the config. A VMID is "ours" only when all hold: in the range, in the pool,
  tag `pal-<deployment>` and tag `pal-computer`, and the description holds the line `pal-deployment-id <id>` and
  `pal-computer <computer id>`. Anything else is never started, stopped or destroyed. Identity is checked again right
  before every destroy.
- Create: check quota and node free memory (keep `reserve_memory_mb`), pick the lowest free VMID in the range, full clone of
  the template into the pool on the VM storage, set name, tags, description, cores, memory, then set every `netN` to
  the lab bridge and read the config back. If any card is not on the lab bridge, destroy the clone and fail. Then start.
- Jobs for one computer run one at a time. One create at a time for the whole controller.
- Errors carry Italian text for the operator (the console shows them as they are).

### 2.2 Installer changes (`pal/` engine)

- New optional inventory section `[computers]` and list `[[computer_type]]` (section 3). Off when absent.
- `plan` shows a new group "Computer su richiesta": pool, user, role, token, ACLs, controller service, firewall rule.
- `install` creates them (journaled, idempotent, reruns repair), writes the controller config and the token secret,
  installs and starts the unit, and passes `PAL_CONTROLLER_URL` and `PAL_CONTROLLER_SECRET` to the app VM stack.
- `status` and `diagnose` include the controller health. `rollback --mode purge` removes the computers of this
  deployment (same ownership rules), the token, ACLs, role, user, pool, unit, config and firewall rule.
- The simulator learns `pveum`, `pvesh` pool calls and the controller unit, so all of this is fixture-tested.

### 2.3 Console changes (`guest/gateway/palgw/`)

- `controller.py`: signed client for the API above (aiohttp).
- Store: table `computer (id, type, vmid, label, key_hash, key_created, created)`. Agent keys work as for desktops.
- Overview shows containers and VM computers together, with the quota.
- `POST /lab/api/computers {"id", "type"}`; actions as in 2.1; jobs reuse the job view of the console.
- Screen: page `/lab/computer/<id>` with vendored noVNC; WebSocket `/lab/ws/computer/<id>` asks the controller for a
  VNC session and relays. Operator session required, same origin required.
- Agent endpoint: a key that belongs to a VM computer is answered by the console itself (no Screenbox involved).

### 2.4 Agent control for VM computers (`guest/gateway/palgw/rfb.py`, `vmagent.py`)

- Minimal RFB 3.8 client over the WebSocket relay: VNC authentication (DES, pure Python), raw encoding,
  32-bit pixel format, full framebuffer request, pointer and key events.
- MCP over HTTP (JSON responses, no streaming), protocol `2025-06-18`. Tools, all for the key's own computer only:
  `screenshot` (PNG, optional scale), `click {x, y, button?, double?}`, `move {x, y}`, `drag {x1, y1, x2, y2}`,
  `scroll {x, y, dy}`, `type {text}`, `key {keys}` (for example `ctrl+alt+t`, `Return`), `wait {seconds<=30}`,
  `status`, `power {action: start|stop}`.
- `tools/list` lists exactly these. No tool takes a computer id: the key decides.

## 3. Inventory and controller config

```toml
[computers]
enabled = true
vmid_range = [9300, 9399]
max_computers = 4
max_cores = 16
max_memory_mb = 32768
max_disk_gb = 400
reserve_memory_mb = 4096        # left free for the node, on top of [reserve]

[[computer_type]]
id = "windows"                  # a-z 0-9 -
label = "Windows 11"
os = "windows"                  # linux | windows | android | macos
template_vmid = 9001            # prepared by the operator (license, drivers, VNC not needed: Proxmox shows the screen)
cores = 4
memory_mb = 8192
disk_gb = 80
```

Controller `config.json`: `deployment, deployment_id, node, pool, bridge, storage, vmid_range, quota{...},
reserve_memory_mb, types[...], listen {host, port}, app_vm_ip, api {url, token_id, token_file, tls_sha256},
secret_file, version`.

## 4. Who builds what (Gemini workers, one folder set each, no overlap)

| Worker | Files it owns | Done when |
|---|---|---|
| W1 controller | `pal/controller/**`, `tests/test_controller.py`, `tests/fake_pve.py` | controller passes its tests against the fake Proxmox API, incl. signature, quota, ownership, network check, relay |
| W2 agent control | `guest/gateway/palgw/rfb.py`, `des.py`, `png.py`, `vmagent.py`, `tests/test_rfb.py`, `tests/fake_rfb.py` | RFB client and MCP tools pass against the fake RFB server; DES passes the published test vectors |
| W3 installer | `pal/inventory.py`, `pal/preflight.py`, `pal/provision.py`, `pal/computers.py` (new), `pal/sim.py`, `pal/ops.py`, `tests/test_computers.py` (new) | plan, install, rerun, status, purge of the new section pass on the simulator; existing tests stay green |
| Claude (orchestrator) | console `app.py`, `store.py`, `controller.py`, `static/**`, noVNC vendoring, docs, release | console tests with fake controller pass; UI checked in the browser |

Review: a Gemini model with a different lens than the builders, blind to this plan's rationale, checks each part.

## 5. Assumptions the live run must settle

1. Proxmox accepts an API token for `vncproxy` and for the `vncwebsocket` upgrade, and `generate-password=1`
   gives a password for VNC authentication.
2. The privilege names above exist on the node's PVE version (PVE 9 renamed some VM privileges).
3. A full clone of each template boots with its network card on the lab bridge and shows a screen within 5 minutes.
4. macOS templates built with OSX-PROXMOX keep working after a clone (the owner's own template and license decision).
5. Android-x86/Bliss templates show the screen through the Proxmox VNC (no GPU passthrough).
