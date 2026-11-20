#!/bin/bash
# Switch the application VM back to the previous unpacked release. Desktop data and credentials stay.
# Usage: release.sh previous
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=guest/lib.sh
. "$HERE/lib.sh"
[ "${1:-}" = "previous" ] || fail "usage: release.sh previous" 2
[ -L /opt/pal/previous ] || fail "no previous release is recorded on this VM"
target="$(readlink /opt/pal/previous)"
current="$(readlink /opt/pal/current)"
[ -d "$target" ] || fail "the previous release folder is missing: $target"
ln -sfn "$target" /opt/pal/current
ln -sfn "$current" /opt/pal/previous
sed -i -E "s|^PAL_RELEASE=.*|PAL_RELEASE=$(basename "$target")|" "$PAL_ETC/install.env"
bash /opt/pal/current/guest/setup.sh
echo "PAL_RELEASE switched to $(basename "$target")"
