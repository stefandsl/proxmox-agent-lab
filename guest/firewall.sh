#!/bin/bash
# Firewall of the application VM. Idempotent. Run by setup.sh and by pal-firewall.service,
# which starts before Docker so that no container ever runs without these rules.
#
# What it guarantees (each line is checked by guest/acceptance):
#   1. Only the allowed sources reach the published console port.
#   2. A desktop cannot open a connection to another desktop.
#   3. A desktop cannot open a connection to the backend, the dashboard, the Docker API proxy or this VM.
#   4. A desktop cannot reach the lab network, the Proxmox node or any private range.
#   5. Backend and dashboard can reach the desktops (control, screen stream).
#   6. Only the lab network reaches the guest channel port (agents in the computer VMs); desktops do not.
#
# Desktop containers sit on two bridges: docker0 (their default route) and pal-desk.
# The three chains are replaced in one transaction: there is no moment without rules.
set -euo pipefail

ENV_FILE="${PAL_ENV_FILE:-/etc/pal/install.env}"
# shellcheck disable=SC1090
. "$ENV_FILE"

DESK_IF="pal-desk"
DESK_RANGE="172.30.0.128/25"
MCP_IP="172.30.0.10"
DASH_IP="172.30.0.11"
PRIVATE_NETS="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10"

ipt() { iptables -w 10 "$@"; }

if [ "${1:-}" = "--show" ]; then
  for chain in PAL-FWD PAL-CONSOLE PAL-GUEST PAL-IN; do ipt -S "$chain" 2>/dev/null || echo "# chain $chain missing"; done
  exit 0
fi

# Bridged traffic must pass through iptables, or rules 2 and 3 would see nothing.
modprobe br_netfilter
sysctl -q -w net.bridge.bridge-nf-call-iptables=1
printf 'br_netfilter\n' >/etc/modules-load.d/pal.conf
printf 'net.bridge.bridge-nf-call-iptables = 1\n' >/etc/sysctl.d/90-pal.conf

RULES="$(mktemp)"
trap 'rm -f "$RULES"' EXIT
{
  echo "*filter"
  echo ":PAL-FWD - [0:0]"
  echo ":PAL-CONSOLE - [0:0]"
  echo ":PAL-IN - [0:0]"
  echo ":PAL-GUEST - [0:0]"

  # ---- 1. console exposure
  IFS=',' read -r -a SOURCES <<<"${PAL_CONSOLE_ALLOWED_SOURCES}"
  for src in "${SOURCES[@]}"; do
    [ -n "$src" ] && echo "-A PAL-CONSOLE -s $src -j RETURN"
  done
  echo "-A PAL-CONSOLE -j DROP"
  echo "-A PAL-FWD -p tcp -m conntrack --ctstate NEW --ctorigdst $PAL_CONSOLE_BIND --ctorigdstport $PAL_CONSOLE_PORT -j PAL-CONSOLE"

  # ---- 6. guest channel: the lab network only (the computer VMs), never a desktop container
  echo "-A PAL-GUEST -s $PAL_LAB_CIDR -j RETURN"
  echo "-A PAL-GUEST -j DROP"
  if [ "${PAL_GUEST_BIND:-127.0.0.1}" != "127.0.0.1" ]; then
    echo "-A PAL-FWD -p tcp -m conntrack --ctstate NEW --ctorigdst $PAL_GUEST_BIND --ctorigdstport ${PAL_GUEST_PORT:-8091} -j PAL-GUEST"
  fi

  # ---- 5. control plane to desktops, and the replies
  for ip in "$MCP_IP" "$DASH_IP"; do
    echo "-A PAL-FWD -i $DESK_IF -o $DESK_IF -s $ip -d $DESK_RANGE -j ACCEPT"
    echo "-A PAL-FWD -i $DESK_IF -o $DESK_IF -s $DESK_RANGE -d $ip -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT"
  done

  # ---- 2 and 3. nothing else moves between containers on the desktop bridges
  echo "-A PAL-FWD -i $DESK_IF -o $DESK_IF -j DROP"
  echo "-A PAL-FWD -i docker0 -o docker0 -j DROP"
  echo "-A PAL-FWD -i docker0 -o $DESK_IF -j DROP"
  echo "-A PAL-FWD -i $DESK_IF -o docker0 -j DROP"

  # ---- 4. desktops never reach private networks, except the DNS servers on port 53 only: image builds and
  #         desktops need name resolution, and a resolver may sit on a private address (the router of the LAN,
  #         or a cloud resolver such as 10.0.0.2, which cost two CI runs). The servers are the configured ones
  #         plus the ones this VM really uses (Docker gives containers the same, without the loopback ones).
  IFS=',' read -r -a RESOLVERS <<<"${PAL_DNS:-}"
  for file in /run/systemd/resolve/resolv.conf /etc/resolv.conf; do
    [ -r "$file" ] || continue
    while read -r key value _; do
      [ "$key" = "nameserver" ] && RESOLVERS+=("$value")
    done <"$file"
  done
  declare -A SEEN=()
  for dns in "${RESOLVERS[@]}"; do
    # IPv4 only (the rules are iptables), never a loopback address, each once.
    [[ "$dns" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || continue
    case "$dns" in 127.*) continue ;; esac
    [ -z "${SEEN[$dns]:-}" ] || continue
    SEEN[$dns]=1
    for proto in udp tcp; do
      echo "-A PAL-FWD -i docker0 -d $dns/32 -p $proto --dport 53 -j RETURN"
      echo "-A PAL-FWD -i $DESK_IF -s $DESK_RANGE -d $dns/32 -p $proto --dport 53 -j RETURN"
    done
  done
  for net in $PAL_LAB_CIDR $PRIVATE_NETS; do
    echo "-A PAL-FWD -i docker0 -d $net -j DROP"
    echo "-A PAL-FWD -i $DESK_IF -s $DESK_RANGE -d $net -j DROP"
  done
  if [ "${PAL_DESKTOP_EGRESS:-internet}" = "none" ]; then
    echo "-A PAL-FWD -i docker0 -j DROP"
    echo "-A PAL-FWD -i $DESK_IF -s $DESK_RANGE -j DROP"
  fi
  echo "-A PAL-FWD -j RETURN"

  # ---- 3. desktops never open a connection to this VM
  echo "-A PAL-IN -i docker0 -m conntrack --ctstate NEW -j DROP"
  echo "-A PAL-IN -i $DESK_IF -m conntrack --ctstate NEW -j DROP"
  echo "-A PAL-IN -j RETURN"
  echo "COMMIT"
} >"$RULES"

# --noflush keeps every other rule of the table. The chains named above are replaced atomically.
iptables-restore -w 10 --noflush <"$RULES"

ipt -N DOCKER-USER 2>/dev/null || true
ipt -C DOCKER-USER -j PAL-FWD 2>/dev/null || ipt -I DOCKER-USER 1 -j PAL-FWD
ipt -C INPUT -j PAL-IN 2>/dev/null || ipt -I INPUT 1 -j PAL-IN
# DOCKER-USER is reached from FORWARD only after Docker has started. A direct hook covers the time before.
ipt -C FORWARD -j PAL-FWD 2>/dev/null || ipt -I FORWARD 1 -j PAL-FWD

echo "PAL_FIREWALL ok sources=${PAL_CONSOLE_ALLOWED_SOURCES} egress=${PAL_DESKTOP_EGRESS:-internet}"
