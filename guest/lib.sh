#!/bin/bash
# Shared helpers for the guest scripts. Sourced, not executed.

PAL_ETC="${PAL_ETC:-/etc/pal}"
PAL_VAR="${PAL_VAR:-/var/lib/pal}"
PAL_CURRENT="${PAL_CURRENT:-/opt/pal/current}"
COMPOSE_FILE="$PAL_CURRENT/guest/compose/docker-compose.yml"

log() { printf '[pal %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() {
  printf 'PAL_ERROR %s\n' "$*" >&2
  exit "${2:-1}"
}

# docker compose for the lab project, with the private environment file.
dc() { docker compose -p pal --env-file "$PAL_ETC/stack.env" -f "$COMPOSE_FILE" "$@"; }

# Run a palgw.admin command inside the running console container.
gw_admin() { dc exec -T gateway python -m palgw.admin "$@"; }

# retry <attempts> <delay seconds> <command...>
retry() {
  local attempts="$1" delay="$2" n=1
  shift 2
  until "$@"; do
    if [ "$n" -ge "$attempts" ]; then
      return 1
    fi
    n=$((n + 1))
    sleep "$delay"
  done
}

# A one-time password such as abcde-fghjk-mnpqr-stuvw. The input is a fixed number of random bytes, so no
# command in the pipe is cut short (a cut pipe would stop a script that runs with pipefail).
new_password() {
  head -c 4096 /dev/urandom | tr -dc 'a-hj-km-np-z2-9' | cut -c1-20 | sed -E 's/(.{5})(.{5})(.{5})(.{5})/\1-\2-\3-\4/'
}

# Hide secrets in anything that is printed or stored as a log.
redact() { sed -E 's/[0-9a-f]{64}/<hex64>/g; s/sbk_[A-Za-z0-9]+/<agent-key>/g; s/(Bearer )[A-Za-z0-9._-]+/\1<redacted>/g; s/(TOKEN=)[^ ]+/\1<redacted>/g'; }
