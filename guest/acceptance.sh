#!/bin/bash
# Deterministic acceptance test of this lab. No model and no outside account are used.
# Creates two disposable desktops, checks agent control, the human view, persistence,
# isolation and reset, then removes them. Run through the installer: "<installer> acceptance".
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=guest/lib.sh
. "$HERE/lib.sh"
[ "$(id -u)" -eq 0 ] || fail "run as root"
# shellcheck disable=SC1091
. "$PAL_ETC/install.env"
dc exec -T -e "PAL_LAB_GATEWAY=${PAL_LAB_GATEWAY:-}" -e "PAL_DESKTOP_EGRESS=${PAL_DESKTOP_EGRESS:-internet}" gateway python -m palgw.acceptance
