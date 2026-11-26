# Plan: fleet API, fleet MCP, CLI, app tools with agent-desktop, guest shell

Owner request, 2026-11-26: "plan and build" the Orgo-style access for the lab: create and use computers from an agent
or a terminal, and computer use through the accessibility tree with Vercel's agent-desktop inside the VMs.
Builds on `docs/PLAN-COMPUTERS.md` (computers on demand, release 0.1.5).

Status words of `docs/TEST-REPORT.md` apply. Everything here is PENDING on a real node until the live run.

## 1. What changes for the user

| Who | Today (0.1.5) | After |
|---|---|---|
| Operator | creates computers in the dashboard | also creates **fleet API keys** in the dashboard (shown once, revocable) |
| Agent with a computer key | screen tools on one VM | screen tools in one **coordinate frame** (max 1280x800) + **app tools** (agent-desktop) + **shell** when the VM's guest agent is online |
| Agent with a fleet key | nothing | **fleet MCP**: list types, create, start, stop, reset, delete its own computers, and use any tool of them |
| Person at a terminal | nothing | **`pal-lab` CLI** (one Python file, no dependencies) with the same commands as the fleet MCP |

## 2. Parts

```
agent --MCP /mcp (computer key) --------+
agent --MCP /fleet/mcp (fleet key) -----+--> lab console --> controller (node) --> Proxmox   (VMs, screen)
pal-lab --HTTP /fleet/v1 (fleet key) ---+         ^
                                                  | guest channel, port 8091, lab network only
                                      pal-guest agent in the VM's user session --> agent-desktop / shell
```

### 2.1 Screen tools: one coordinate frame

- The frame is the VM screen scaled down to fit 1280x800 (never scaled up). `screenshot` returns that frame and says
  `{"width", "height", "screen_width", "screen_height"}`. Every coordinate a tool takes is in that frame. The console
  maps it to the screen. Models work best at this size, and the agent never has to convert coordinates itself.
- The old `scale` argument of `screenshot` is removed (no released user yet).

### 2.2 Fleet keys and the fleet API (console)

- Store: table `fleet_key (id, label, key_hash, created, last_used, revoked)`; column `computer.owner_key`.
- Dashboard section "Chiavi API": create (label), list (label, created, last use, computers), revoke. A revoked key
  stops at once. The key (`palf_...`) is shown once; only its SHA-256 is kept.
- A fleet key sees and changes **only the computers it created**. The quota of the controller still applies to all.
- REST, JSON, header `Authorization: Bearer palf_...` (no cookie, so no CSRF), under `/fleet/v1/`:

| Method and path | Meaning |
|---|---|
| `GET /fleet/v1/types` | catalog and quota |
| `GET /fleet/v1/computers` | this key's computers, with `app_tools` true/false |
| `POST /fleet/v1/computers` `{"id", "type", "label"}` | job; the finished job gives the computer's agent key once |
| `GET /fleet/v1/jobs/<id>` | job state (only jobs of this key) |
| `POST /fleet/v1/computers/<id>/start` `/stop` `/reset` | reset needs `{"confirm": "<id>"}` |
| `DELETE /fleet/v1/computers/<id>` | job; body `{"confirm": "<id>"}` |
| `GET /fleet/v1/computers/<id>/tools` | tool list of that computer (as its MCP would list it) |
| `POST /fleet/v1/computers/<id>/tools/<name>` `{arguments}` | run one tool; answer = MCP tool result |

- Fleet MCP at `/fleet/mcp`, same key: tools `computer_types`, `computers_list`, `computer_create` (waits up to 10
  minutes, then returns the job id), `computer_job`, `computer_power`, `computer_reset`, `computer_delete`,
  `computer_tools`, `computer_use` (`{computer, tool, arguments}`).
- Every fleet action is in the audit log with the key's label.

### 2.3 Guest channel (console side)

- A second listener of the console on port 8091, with **only** two routes. Published on the app VM address; the VM
  firewall lets only the lab network reach it (not the desktops, not other sources).
- The guest agent **polls** (long poll, 25 s) and posts results. No port is opened inside the VM and the console never
  needs the VM's address.
  - `POST /guest/v1/poll` `{"agent", "os", "agent_desktop"}` -> `{"jobs": [{"id", "kind": "desktop"|"shell", ...}]}`
  - `POST /guest/v1/result` `{"id", "exit", "stdout", "stderr"}`
- Authentication: `Authorization: Bearer <guest token>`. Each computer has its own token; the console keeps its hash.
  A token reaches only its own computer's jobs. Failed tokens are rate limited per source address.
- A computer counts as online when it polled in the last 40 s. Tools that need the guest are listed only then.

### 2.4 How the VM learns its token and the console address

- At create and at reset the console makes a new guest token and passes it to the controller. The controller writes it
  into the clone's SMBIOS: `serial=<token>`, `family=pal-guest <https url> <certificate sha256>` (`smbios1`, base64
  form, existing fields such as the UUID kept). This needs `VM.Config.HWType`, already in the controller's role.
- **TLS with pins** (review round 1, finding 6): the computer VMs share the lab network with the app VM and the node,
  so a VM could pose as either. The guest channel serves HTTPS with a certificate made in the app VM at setup; its
  SHA-256 travels to each VM with the token, and the guest agents accept nothing else (and no plain HTTP, no
  redirect). The controller serves HTTPS with a certificate made on the node at install; the console pins it.
- Inside the VM: Windows reads `Win32_BIOS.SerialNumber` and `Win32_ComputerSystem.SystemFamily` as the logged-in user.
  Linux: `product_family` is readable by all; `product_serial` only by root, so a tiny root unit copies it at boot to a
  file that only the desktop user can read.
- Templates need nothing lab-specific: the same template works in any lab installation.

### 2.5 Network of the computers

- New inventory keys `[computers] ip_range = ["10.77.0.100", "10.77.0.199"]` (optional). When set, the controller
  gives each new computer a free address of that range (recorded in its description as `pal-ip <addr>`) and sets
  `ipconfig0` and `nameserver` (cloud-init). If the template has no cloud-init drive, the controller adds one.
  Linux templates: cloud-init. Windows templates: cloudbase-init. Without `ip_range` the template brings its own network.

### 2.6 App tools and shell (agent side)

- `desktop` `{command, args, stdin}`: runs `agent-desktop <command> <args...>` in the VM's user session. `command` is
  one of an allow-list (observe, act on a ref, keyboard and mouse, apps and windows, notifications, clipboard, wait,
  status, version, batch, skills). Not allowed: `screenshot` (writes a file; use the screen tool), `sandbox`, `mcp`,
  `session`, `trace`, `cursor-overlay`, held key/button commands, and the global flags `--screenshot`, `--trace`,
  `--trace-strict`, `--debug`. Text goes through `stdin` (agent-desktop `--stdin`), never through arguments.
- `shell` `{command, timeout_s <= 120}`: runs one command as the desktop user (`bash -lc` on Linux, PowerShell on
  Windows). Output is capped at 1 MB. The agent already controls the VM's screen and keyboard; this adds nothing it
  could not do, only makes it faster and exact.
- Both answer as MCP text results; agent-desktop's JSON envelope is passed through unchanged.

### 2.7 Guest agent (`guest-tools/`)

- `guest-tools/windows/`: `pal-guest.ps1` (PowerShell 5.1, no modules) and `install.ps1`: copies agent-desktop
  1.3.1 (`agent-desktop-v1.3.1-x86_64-pc-windows-msvc.tar.gz`, SHA-256 checked) and the agent to
  `C:\Program Files\pal-guest\`, adds a logon task for the user.
- `guest-tools/linux/`: `pal-guest.py` (Python 3, standard library) and `install.sh`: agent-desktop 1.3.1
  (`...-x86_64-unknown-linux-gnu.tar.gz`, SHA-256 checked) in `/opt/pal-guest/`, the root identity unit, and an XDG
  autostart entry for the desktop user. agent-desktop supports Ubuntu 24.04 or later.
- Both: run commands from an argument list (never a shell string, except the `shell` job), one job at a time, cap the
  output, retry the poll with backoff, log nothing secret.

### 2.8 CLI (`client/pal_lab.py`, also served by the console at `/lab/static/pal-lab.py`)

```
pal-lab types | list | create <id> --type <t> [--label ..] | start|stop <id> | reset|delete <id> --yes
pal-lab screenshot <id> [-o file.png] | click <id> <x> <y> | type <id> <text> | key <id> <combo>
pal-lab app <id> <agent-desktop command> [args...] [--stdin-text ..] | shell <id> <command> | tools <id>
```
Settings: `PAL_LAB_URL`, `PAL_LAB_KEY` or `--key-file`. Output: JSON by default, `--pretty` for people.

## 3. Assumptions the live run must settle

1. The controller's token may set `smbios1`, `ipconfig0`, `nameserver` and add a cloud-init drive on its clones.
2. A clone of a Windows template keeps the logon task and shows the SMBIOS values to the user.
3. agent-desktop 1.3.1 sees app windows in the VMs as it does on a desktop PC (Windows UIA, Ubuntu AT-SPI).
4. The lab network lets the VMs reach the app VM on port 8091 and nothing else of it.

## 4. Who builds

Gemini and Claude pools of agy are empty until 30/11 and 01/12 (note of 25/11). The orchestrator builds this itself.
Codex (owner OK of 25/11 "use codex models") is used only as the outside reviewer.
