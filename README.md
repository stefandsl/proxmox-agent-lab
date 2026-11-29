# proxmox-agent-lab

**English** | [Italiano](README.it.md) | [Română](README.ro.md) | [Русский](README.ru.md) | [日本語](README.ja.md)

Installer for an agent desktop lab on a dedicated Proxmox VE node.

One command, pasted in the root shell of the node, creates a VM with Docker, a desktop runtime and a dashboard.
From the dashboard an operator creates Linux desktops with a browser. Each desktop has one agent key.
An agent with that key sees and controls only its own desktop, through MCP.

> **Status: installed and accepted on a real Proxmox VE 9.3 node (nested, 29/11, release 0.1.17), including
> computers on demand and the guest agent with an Ubuntu 24.04 template. Windows templates are not tested yet.**
> What is proven and what is not: [docs/TEST-REPORT.md](docs/TEST-REPORT.md).

Operator guide, in Italian: **[README.it.md](README.it.md)**. Start there if you install or run the lab.

## Install in one paste

You need:

- a Proxmox VE node that is used only for the lab, version 8.1 or later (9.x too), with root shell access;
- nothing from GitHub: the repository is public, so no token is needed (an optional one helps above 60 downloads an hour);
- Internet access for the new VM (packages and images).

<!-- BEGIN GENERATED COMMANDS -->
Release **0.1.21**, commit `d0af96b5e0a9d71acfde044d084ce8f38a31145a`

SHA-256 of `bootstrap.sh`: `0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f`

Paste this in the root shell of the node. It downloads the launcher from this public repository (no token),
checks its digest and starts the guided questions. Nothing is created before you approve the plan.

```bash
curl --fail --silent --show-error --proto '=https' --tlsv1.2 --max-redirs 0 $([ -s /root/.config/pal/github.curlrc ] && echo --config /root/.config/pal/github.curlrc) --header 'Accept: application/vnd.github.raw+json' --output /root/pal-bootstrap.sh 'https://api.github.com/repos/stefandsl/proxmox-agent-lab/contents/bootstrap.sh?ref=d0af96b5e0a9d71acfde044d084ce8f38a31145a' && echo '0affcee8e431fe3cab0283f190024143f40fb21ca66b449856e6622f24cb693f  /root/pal-bootstrap.sh' | sha256sum --check --strict - \
  && /bin/bash -p /root/pal-bootstrap.sh --ref d0af96b5e0a9d71acfde044d084ce8f38a31145a
```
<!-- END GENERATED COMMANDS -->

What the command does:

1. It downloads `bootstrap.sh` at the pinned commit and checks its SHA-256. If the digest is wrong, nothing runs.
2. If `/root/.config/pal/github.curlrc` exists (the optional read-only token, made with the "Credenziale" command of the
   Italian guide), both downloads use it. A token is never a command argument.
3. The launcher downloads the release payload, checks its digest, and starts the installer.
4. The installer asks "use the default settings?". The defaults come from the node: first free VMID, storage with most space, lab network.
5. It shows the plan. Up to this point no VM exists and the network of the node is unchanged.
6. After you confirm, it creates the VM and the stack, waits until every service is ready, and prints how to open the dashboard.

A run without questions, with an inventory file, is in the guide (chapter 10). The example file is [inventory.example.toml](inventory.example.toml).

## What you get

| Thing | What it is | Where it runs |
|---|---|---|
| Application VM | Debian 13 with Docker, the desktop backend, the lab console and the agent endpoint | on the Proxmox node |
| Desktop | a Linux desktop with a browser, in a Docker container. It is not a Proxmox VM | inside the application VM |
| Lab console | login, "New computer", one agent key per desktop or computer, start, stop, reset, export, delete | inside the application VM, the only published port |
| Computer on demand (optional) | a real Proxmox VM cloned from a template you prepare: Linux, Windows, Android or macOS | on the Proxmox node, in the lab's own pool |

The desktop runtime is [Screenbox](https://github.com/dklymentiev/screenbox) 0.16.1 at a pinned commit, with five small patches (`guest/patches/`).
The lab console is this project's own code. It stands in front of Screenbox and is the only way in.

**Computers on demand.** With `[computers]` in the inventory, the **New computer** button also offers Proxmox VMs.
A small controller on the node creates them with a Proxmox token that can act only inside the lab's pool. You see the
VM's screen in the browser (noVNC), and its agent key gives an AI agent screenshot, mouse and keyboard of that VM only.
Templates and their licenses are yours; iOS is not possible on this hardware. Design: [docs/PLAN-COMPUTERS.md](docs/PLAN-COMPUTERS.md).
Status: passed on a real Proxmox VE 9.3 node with an Ubuntu 24.04 template (29/11). A template's network card
must be on the lab bridge: Proxmox does not let the controller clone it otherwise.

**Workspace and agent chat.** The **Workspace** page shows the list of computers, the live screen of one of them and a chat.
You write a task; a Claude model (Anthropic API, with your own key) looks at the screen and uses the mouse and keyboard of
that computer while you watch. You can stop it at any moment. The chat works on Proxmox VM computers, not on container desktops.
Screenshots and chat text leave the lab for the Anthropic API; the key stays in the application VM and no browser receives it.
Status: fixture-tested against a fake model API; the page ran on the real node; no run with a real model yet.
**Resize.** **Ridimensiona** changes CPU, RAM and disk of a computer. A Linux computer changes while it runs, with no restart
(checked on the real node with Ubuntu 24.04); other systems take CPU and RAM at the next power cycle. A disk only grows.

## Agents, scripts and the CLI

Like Orgo, the lab can be driven by AI agents and scripts, not only from the dashboard:

- **Fleet keys** (dashboard, section "Chiavi API"): a key creates computers within the lab's quota and uses only
  the computers it created. Revocation is immediate.
- **Fleet MCP** at `/fleet/mcp` (`computer_types`, `computers_list`, `computer_create`, `computer_use`, ...), the same
  as a **REST API** at `/fleet/v1`, and the **`pal-lab` CLI** (one Python file, served by the console).
- **Computer use**: screen tools on every computer (screenshot in a 1280x800 frame, click, type, key, ...), plus
  `desktop` (Vercel [agent-desktop](https://github.com/vercel-labs/agent-desktop): the accessibility tree of the apps)
  and `shell` when the VM's template has the lab's guest agent (`guest-tools/`).

Design: [docs/PLAN-AGENT-API.md](docs/PLAN-AGENT-API.md). Fixture-tested; the Windows guest agent also ran the real
agent-desktop on a Windows PC. Passed in a real Ubuntu VM on a real node; not yet in a Windows VM.

## Commands of the launcher

| Command | What it does |
|---|---|
| (none) | guided mode: a few questions, the plan, then the installation |
| `plan` | shows what would be done. Changes nothing |
| `install --plan-id <id> --yes` | runs exactly the plan that was shown |
| `status` | state of the VMs and services. Exit code 0 means healthy |
| `diagnose` | read-only report for support |
| `credentials` | how to log in the first time (`--reset` if the password is lost) |
| `acceptance` | end-to-end test: agent control, human view, persistence, isolation, reset |
| `rollback --mode last\|disposable\|purge` | preview first, then apply with the id of that preview |
| `--simulate <dir>` | rehearsal on a simulated node. It does not touch Proxmox |

Exit codes: `0` ok, `2` bad input, `3` permission or credential, `4` node not supported, `5` blocked before any change,
`6` provisioning failed, `7` services not ready, `8` integrity check failed, `9` another installation is running,
`10` rollback incomplete.

## Safety rules of the installer

- It changes only what the plan showed. A VMID, bridge or file that belongs to someone else is never touched.
- Rerun the same command after a failure. It continues, reuses what is healthy and repairs the rest.
- The management network of the node is never used for guests. The lab bridge is isolated, with outbound NAT only.
- Every download is pinned and checked: launcher, payload, cloud image, upstream source, Python packages.
- A credential is never sent to another host: the launcher follows no redirect.
- A live run never switches to simulation by itself. Simulation needs the explicit `--simulate` option.
- An agent key opens one desktop. The console refuses every tool call that names another desktop.
- A desktop is built so that it cannot open connections to other desktops, to the backend, to the Docker API or to
  the lab network. The acceptance test probes this from inside a desktop: it passed on real Docker (CI) and on the real node.

## Status of the evidence

The test report uses these words and no others:

| Status | Meaning | Today |
|---|---|---|
| PASS (fixture) | real project code against the simulated node or the fake backend | installer engine, guided mode, lab console |
| PASS (real services) | run against a real outside service | download path against the GitHub API, with and without a token; the CI runs |
| PASS (live PVE) | run on a real Proxmox node | install, acceptance, dashboard, reboot, upgrades, computers on demand, guest agent, API keys (nested Proxmox VE 9.3) |
| PENDING | written, never executed | Windows, Android and macOS templates on a real node |

An outside judge from another vendor reviewed four releases. It found defects each time.
The records are in `docs/GAUNTLET-ROUND-1.md` to [docs/GAUNTLET-ROUND-4.md](docs/GAUNTLET-ROUND-4.md).
Treat the code as reviewed, not as proven.

## Repository layout

| Path | Content |
|---|---|
| `bootstrap.sh` | the launcher. It only checks, downloads, verifies and starts |
| `pal/` | the installer engine. Python standard library only: plan, install, status, diagnose, rollback, guided mode, simulator |
| `pal/controller/` | the node controller for computers on demand (installed and started by the installer when enabled) |
| `guest/` | what runs in the application VM: setup, firewall, Compose file, systemd units, the lab console (`guest/gateway`) |
| `lock/` | pinned upstream revisions and digests |
| `release/` | builds the deterministic payload and writes the operator commands into the guides |
| `releases/` | the payload and the record of the current release |
| `tests/` | fixture tests, the fake backend, the download test against GitHub |
| `guest-tools/` | the guest agent and its installers for Windows and Linux computer templates |
| `docs/` | decisions, test report, live checklist, review records, evidence |

## Development

```bash
python -W error::ResourceWarning -m unittest tests.test_engine tests.test_guided tests.test_gateway tests.test_computers \
  tests.test_controller tests.test_controller_guest tests.test_rfb tests.test_computers_console tests.test_computers_chain \
  tests.test_guest_channel tests.test_fleet tests.test_gateway_image tests.test_nofollow tests.test_docs tests.test_chat tests.test_resize
shellcheck -x -S style bootstrap.sh guest/*.sh guest-tools/linux/*.sh tests/test_distribution.sh
TOKEN_FILE=<file with a read token> bash tests/test_distribution.sh
```

The console tests need the packages of `guest/gateway/requirements.lock`. ShellCheck is 0.11.0.
CI (`.github/workflows/ci.yml`) runs on every push to `main` and on pull requests: all suites and lint, the launcher
as root on Linux, and the real stack on Docker with the acceptance test and a browser run.

A release is two steps: `python release/release.py build`, commit and push, then `python release/release.py commands --ref <commit>`.
The second step writes the commit and the digests into this file, its translations, the Italian guide and the checklist.
Do not edit those blocks by hand. `tests.test_docs` checks that every translation keeps the structure of this file.

## Documents

- [README.it.md](README.it.md): operator guide (Italian)
- [README.ro.md](README.ro.md), [README.ru.md](README.ru.md), [README.ja.md](README.ja.md): this page in Romanian, Russian and Japanese
- [docs/LIVE-CHECKLIST.it.md](docs/LIVE-CHECKLIST.it.md): checklist for the first run on the real node (Italian)
- [docs/TEST-REPORT.md](docs/TEST-REPORT.md): what is proven, at which level, and what is pending
- [docs/DECISIONS.md](docs/DECISIONS.md): design decisions and the isolation gaps found in the upstream runtime
- [docs/PLAN-COMPUTERS.md](docs/PLAN-COMPUTERS.md): computers on demand, contract between installer, controller and console
- [NOTICE.md](NOTICE.md): third-party components and licenses

## License

[GNU AGPL-3.0](LICENSE). It matches Screenbox, which the lab installs and patches (`guest/patches/`): if you run a
changed copy for other people over a network, you must offer them its source. Third-party components keep their own
licenses ([NOTICE.md](NOTICE.md)).
Screenbox is AGPL-3.0: see [NOTICE.md](NOTICE.md) for how it is used and for the five patches that the installer applies.
