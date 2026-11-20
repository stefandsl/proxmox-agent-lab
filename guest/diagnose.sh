#!/bin/bash
# Read-only diagnosis of the application VM. Secrets are removed from the output.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=guest/lib.sh
. "$HERE/lib.sh"

section() { printf '\n--- %s ---\n' "$1"; }
{
  section "sistema"
  uname -r
  uptime
  df -h / | tail -1
  free -m | sed -n 2p
  section "rete"
  ip -brief addr
  ip route show default
  getent hosts download.docker.com >/dev/null && echo "DNS ok" || echo "DNS KO"
  section "cloud-init"
  cloud-init status 2>&1 | head -3
  section "unita systemd"
  systemctl is-active docker pal-firewall pal-stack qemu-guest-agent 2>&1 | paste -sd' '
  systemctl --no-pager --failed 2>&1 | head -8
  section "container"
  docker ps -a --format '{{.Names}} | {{.Image}} | {{.Status}}' 2>&1
  section "rilascio"
  readlink /opt/pal/current 2>&1
  [ -f "$PAL_VAR/stack.fingerprint" ] && echo "fingerprint presente" || echo "stack mai avviato"
  section "firewall"
  bash "$HERE/firewall.sh" --show 2>&1
  section "salute"
  bash "$HERE/health.sh" all 2>&1
  section "ultimi log dei servizi"
  for svc in gateway mcp dashboard socket-proxy; do
    echo "## $svc"
    dc logs --no-color --tail 25 "$svc" 2>&1
  done
  section "ultimi log di setup"
  journalctl -u pal-stack -u pal-firewall --no-pager -n 20 2>&1
} | redact
