# Notices

This repository holds original integration code for a private lab, under the GNU AGPL-3.0 (`LICENSE`).
It installs and talks to the third-party components below. Their licenses stay with them.

## Components used and how

| Component | Revision | License | How it is used | Copied into this repository |
|---|---|---|---|---|
| [Screenbox](https://github.com/dklymentiev/screenbox) | 0.16.1, commit `4ed01c4cda3e65f5d49515e6a1522dfda36fd36a` | AGPL-3.0 | Desktop runtime, MCP server, upstream dashboard. Downloaded at install time, verified against `lock/upstream.lock.json`, built inside the application VM. Five patches are applied before the build, all in `guest/patches/patches.json`: `0001` and `0005` (`src/screenbox/manager.py`: one line, and the screen size of recovered desktops), `0002` to `0004` (`docker/docker-proxy.py`: two rules and the reading of chunked request bodies). | No. The patch text is in this repository |
| noVNC (inside the Screenbox dashboard) | as shipped in the Screenbox revision | MPL-2.0 | Browser VNC client served by the upstream dashboard. | No |
| pako (inside noVNC) | as shipped | MIT and zlib | Used by noVNC. | No |
| [noVNC](https://github.com/novnc/noVNC) for the screen of VM computers | 1.7.0, commit `63107bd06d9e1f6136ff21aeda8cd62cbf0d433e` | MPL-2.0 (pako inside: MIT and zlib) | Browser VNC client of the lab console. Downloaded when the console image is built, checked by SHA-256 `06dac239be3973ed79a00e357a68aab996e6ed2fd496ee2cc6e6a34020344ac9`, used unmodified. Its `LICENSE.txt` ships with it. | No |
| Debian 13 genericcloud image | build `20261116-2664` | Debian (DFSG, per package) | Operating system of the application VM. Downloaded and verified by SHA-512. | No |
| Docker Engine, Compose plugin, containerd | from Docker's apt repository | Apache-2.0 | Container engine inside the application VM. | No |
| aiohttp and its dependencies | pinned in `guest/gateway/requirements.lock` | Apache-2.0 (aiohttp), see each package | Web framework of the lab console. Installed in the gateway image. | No |
| [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python) and its dependencies | 2.14.0, pinned in `guest/gateway/requirements.lock` | MIT (SDK), see each package | Client of the Claude API for the agent chat of the workspace. Installed in the gateway image. Used only when the operator has set an API key. | No |
| Python base image | `python:3.12-slim` by digest | PSF and Debian | Base of the gateway image. | No |
| [agent-desktop](https://github.com/vercel-labs/agent-desktop) (Vercel Labs) | 1.3.1 | Apache-2.0 | Accessibility-tree computer use inside computer VMs, run by the lab's guest agent. Installed into templates by the operator from the official release archive; the installers check its SHA-256. | No |

## AGPL-3.0 note for Screenbox

- The lab runs Screenbox at the pinned commit **with five patches**. The source is public at that commit.
  `0001` changes one line of `src/screenbox/manager.py`: a desktop mounts only its own folder of the data volume,
  not the whole volume. `0002` adds one rule to `docker/docker-proxy.py`: the backend may delete a desktop's own
  home volume (`screenbox-<id>-home`), so a reset or a removal really clears it. `0003` lets the agent file upload
  check its target (`HEAD` on the container archive path), and `0004` makes the proxy forward a chunked request body
  (the upload's archive) instead of dropping it. `0005` makes `src/screenbox/manager.py` read the screen size of a
  desktop it recovers after a restart from the container's environment, instead of reporting 1280x720. The exact
  text, the reason and the digests before and after are in `guest/patches/patches.json`. The patches are AGPL-3.0, like the files they change.
- That file is part of every installation: in the application VM it is at `/opt/pal/current/guest/patches/patches.json`.
  The changed source is therefore the public commit plus this patch. Give both to anyone who uses the lab and asks.
- The lab console (`guest/gateway`) is a separate program. It talks to Screenbox over HTTP and WebSocket only.
- If someone changes Screenbox itself and lets other people use it over a network, AGPL-3.0 section 13 requires offering
  them the changed source. Keep such changes as patches under `guest/patches/` with this notice, and publish them to those users.
- Files inspected for this integration at the pinned commit: `docker-compose.yml`, `setup.sh`, `docker/Dockerfile`,
  `docker/mcp/Dockerfile`, `docker/proxy/Dockerfile`, `dashboard/Dockerfile`, `dashboard/server.py`, `dashboard/config.py`,
  `src/screenbox/access.py`, `auth.py`, `auth_middleware.py`, `request_context.py`, `http_api.py`, `manager.py`, `docker/entrypoint.sh`.
  All are AGPL-3.0 (root `LICENSE`).

## Functional reference

Orgo's public documentation was used as a reference for user-visible behaviour only. No Orgo code, text or asset is included.
The lab needs no Orgo account and no paid model key.
