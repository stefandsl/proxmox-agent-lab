#!/bin/bash
# First login of the dashboard operator. Run through the installer: "<installer> credentials".
#   credentials.sh           show the user name and, while it is still valid, the initial password
#   credentials.sh --reset   create a new one-time password (use when the password is lost)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=guest/lib.sh
. "$HERE/lib.sh"
[ "$(id -u)" -eq 0 ] || fail "run as root"
# shellcheck disable=SC1091
. "$PAL_ETC/install.env"

new_password() {
  umask 077
  tr -dc 'a-hj-km-np-z2-9' </dev/urandom | head -c 20 | sed -E 's/(.{5})(.{5})(.{5})(.{5})/\1-\2-\3-\4/' >"$PAL_ETC/first-login"
  echo >>"$PAL_ETC/first-login"
  umask 022
}

if [ "${1:-}" = "--reset" ]; then
  new_password
  gw_admin ensure-operator --username "$PAL_OPERATOR_USERNAME" --password-file /dev/stdin --reset <"$PAL_ETC/first-login" >/dev/null
  echo "Password azzerata. Tutte le sessioni aperte sono state chiuse."
fi

state="$(gw_admin operator-status | awk -F= '$1 == "state" {print $2}')"
echo "username=$PAL_OPERATOR_USERNAME"
case "$state" in
  initial-password)
    echo "primo_accesso=$(cat "$PAL_ETC/first-login")"
    echo "Questa password vale solo per il primo accesso: la dashboard chiede subito di cambiarla."
    ;;
  password-changed)
    rm -f "$PAL_ETC/first-login"
    echo "La password iniziale e gia stata cambiata dall'operatore e non e piu leggibile."
    echo "Se e stata dimenticata, rieseguire il comando con: credentials --reset"
    ;;
  *)
    echo "Account operatore assente: rieseguire install."
    exit 1
    ;;
esac
