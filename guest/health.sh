#!/bin/bash
# Health checks of the application VM. Usage: health.sh backend|agent|frontend|desktop|viewer|inventory|all
# Prints one line per check: PAL_HEALTH <check> ok|fail <detail>. Exit 0 only when every check passed.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=guest/lib.sh
. "$HERE/lib.sh"

check="${1:-all}"
case "$check" in
  backend | agent | frontend | desktop | viewer | inventory | all) ;;
  *) fail "unknown check: $check" 2 ;;
esac
if ! systemctl is-active --quiet docker; then
  echo "PAL_HEALTH $check fail docker is not running"
  exit 1
fi
if [ -z "$(dc ps --status running --services 2>/dev/null | grep -x gateway || true)" ]; then
  echo "PAL_HEALTH $check fail the console container is not running"
  exit 1
fi
# The "desktop" check of the installer also covers the screen stream, which needs the firewall allow rules.
if [ "$check" = "desktop" ]; then
  gw_admin health desktop && gw_admin health viewer
else
  gw_admin health "$check"
fi
