#!/bin/bash
# Install the lab's guest agent into a Linux computer TEMPLATE (docs/PLAN-AGENT-API.md 2.7).
# Run once as root inside the template VM, before converting it to a template:
#
#   sudo bash install.sh <desktop user> <agent-desktop archive> [pal-guest.py]
#
# The archive is agent-desktop-v1.3.1-x86_64-unknown-linux-gnu.tar.gz from
# https://github.com/vercel-labs/agent-desktop/releases/tag/v1.3.1 . Its SHA-256 is checked before anything is
# installed. agent-desktop supports Ubuntu 24.04 or later (X11 or Wayland).
#
# What it installs:
#   /opt/pal-guest/agent-desktop (+ its clipboard helper), /opt/pal-guest/pal-guest.py      root-owned, read-only
#   /etc/systemd/system/pal-guest-identity.service   copies the SMBIOS serial (the lab's token for THIS clone)
#                                                    at boot to /run/pal-guest/token, readable by the user only
#   /etc/xdg/autostart/pal-guest.desktop             starts the agent in the user's desktop session
#   /etc/udev/rules.d/80-pal-hotplug-cpu.rules       switches on a CPU the lab adds while the computer runs
#   ~/.config/autostart/<locker>.desktop (Hidden)    no screen lock for the desktop user: a locked screen stops
#                                                    the agent, and the operator has no password to type
# Nothing here knows the lab: every clone learns its token and the console address from its own SMBIOS.
set -euo pipefail

AD_SHA256="ca77b6b75034eeb12e537dd8c0a4f2a3424119253f38b7e6bd79ba0d2fef1264"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

die() { echo "install.sh: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || die "run as root"
[ "$#" -ge 2 ] || die "usage: install.sh <desktop user> <agent-desktop archive> [pal-guest.py]"
USER_NAME="$1"
ARCHIVE="$2"
AGENT="${3:-$HERE/pal-guest.py}"
id -u "$USER_NAME" >/dev/null 2>&1 || die "user $USER_NAME does not exist"
[ -f "$ARCHIVE" ] || die "archive not found: $ARCHIVE"
[ -f "$AGENT" ] || die "pal-guest.py not found: $AGENT"
command -v python3 >/dev/null || die "python3 is required"

actual="$(sha256sum "$ARCHIVE" | cut -d' ' -f1)"
[ "$actual" = "$AD_SHA256" ] || die "agent-desktop archive digest mismatch: $actual"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
tar -xzf "$ARCHIVE" -C "$WORK" --no-same-owner
[ -f "$WORK/agent-desktop" ] || die "agent-desktop missing in the archive"

install -d -m 0755 -o root -g root /opt/pal-guest
install -m 0755 -o root -g root "$WORK/agent-desktop" /opt/pal-guest/agent-desktop
[ ! -f "$WORK/agent-desktop-linux-clipboard-owner" ] \
  || install -m 0755 -o root -g root "$WORK/agent-desktop-linux-clipboard-owner" /opt/pal-guest/agent-desktop-linux-clipboard-owner
install -m 0755 -o root -g root "$AGENT" /opt/pal-guest/pal-guest.py

cat >/etc/systemd/system/pal-guest-identity.service <<EOF
[Unit]
Description=Lab guest identity: SMBIOS serial to a file only the desktop user can read
DefaultDependencies=no
After=local-fs.target
Before=display-manager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'install -d -m 0700 -o "$USER_NAME" /run/pal-guest && install -m 0400 -o "$USER_NAME" /sys/class/dmi/id/product_serial /run/pal-guest/token'

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable pal-guest-identity.service >/dev/null

install -d -m 0755 /etc/xdg/autostart
cat >/etc/xdg/autostart/pal-guest.desktop <<'EOF'
[Desktop Entry]
Type=Application
Name=pal-guest
Comment=Lab guest agent (accessibility tools and shell for the lab's AI agents)
Exec=/usr/bin/python3 -I /opt/pal-guest/pal-guest.py
NoDisplay=true
X-GNOME-Autostart-enabled=true
EOF

# Resize while the computer runs ("Ridimensiona" in the console): memory comes into use by itself on Ubuntu, a new CPU
# arrives switched off. This rule switches it on (measured on Ubuntu 24.04, kernel 6.8, Proxmox VE 9.3).
cat >/etc/udev/rules.d/80-pal-hotplug-cpu.rules <<'RULE'
SUBSYSTEM=="cpu", ACTION=="add", TEST=="online", ATTR{online}=="0", ATTR{online}="1"
RULE
chmod 0644 /etc/udev/rules.d/80-pal-hotplug-cpu.rules
udevadm control --reload 2>/dev/null || true

# No screen lock: after some idle minutes the desktop asked for the password of a user that logs in by itself.
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
USER_GROUP="$(id -gn "$USER_NAME")"
[ -d "$USER_HOME" ] || die "home directory of $USER_NAME not found"
install -d -m 0755 -o "$USER_NAME" -g "$USER_GROUP" "$USER_HOME/.config" "$USER_HOME/.config/autostart"
for locker in light-locker xscreensaver xfce4-screensaver; do
  [ -f "/etc/xdg/autostart/$locker.desktop" ] || continue
  printf '[Desktop Entry]\nType=Application\nName=%s\nHidden=true\n' "$locker" >"$USER_HOME/.config/autostart/$locker.desktop"
  chown "$USER_NAME:$USER_GROUP" "$USER_HOME/.config/autostart/$locker.desktop"
done

# AT-SPI must be on for agent-desktop to read the apps (Ubuntu desktop has it on by default).
echo "Installed. Check after the next login: ps -u $USER_NAME -f | grep pal-guest ; /opt/pal-guest/agent-desktop status"
echo "Then shut down and convert this VM to a template (qm template <vmid>)."
