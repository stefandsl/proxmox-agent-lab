#!/usr/bin/env bash
# proxmox-agent-lab launcher.
#
# Runs on the dedicated Proxmox VE node. It checks the node, obtains the
# release payload from the private repository (or from a local bundle),
# verifies its SHA-256 against the digest stamped below, and only then starts
# the installer. Operator guide: README.it.md.
#
# The operator verifies THIS file against the published digest before running
# it. This file then verifies everything else.
set -euo pipefail

# ---- stamped by release/build_release.py - do not edit by hand --------------
PAL_VERSION="0.1.2"
PAL_PAYLOAD_SHA256="3122c9ece1cb8e7cc4600527794b4ebc9142035fd100e14f38f31e02e2f6bfa8"
PAL_PAYLOAD_PATH="releases/0.1.2/pal-payload.tar.gz"
# ------------------------------------------------------------------------------
PAL_OWNER_REPO="stefandsl/proxmox-agent-lab"
PAL_API="https://api.github.com"

EXIT_BAD_INPUT=2
EXIT_PERMISSION=3
EXIT_UNSUPPORTED=4
EXIT_INTEGRITY=8

REF=""
BUNDLE=""
# Fixed on a real node. The environment cannot change them: a variable inherited from another user must
# never choose the interpreter, the install folder or the credential file of a root installer.
AUTH_FILE="/root/.config/pal/github.curlrc"
INSTALL_ROOT="/opt/proxmox-agent-lab"
PYTHON="/usr/bin/python3"
SIMULATE=""
ENGINE_ARGS=()

say() { printf '%s\n' "$*"; }
die() {
  local code="$1"
  shift
  printf '\nERRORE: %s\n' "$*" >&2
  printf 'Codice di uscita: %s. Nessun programma del rilascio è stato eseguito.\n' "$code" >&2
  exit "$code"
}

usage() {
  cat <<'EOF'
Uso:  bash bootstrap.sh --ref <commit> [opzioni] [comando] [opzioni del comando]

Senza comando parte la modalità guidata: poche domande, il piano, poi l'installazione.

Comandi:
  guided        modalità guidata (predefinita)
  plan          mostra cosa verrebbe fatto. Non modifica nulla.
  install       esegue il piano:  install --plan-id <id> --yes
  status        stato delle VM e dei servizi
  diagnose      rapporto di diagnosi (sola lettura)
  credentials   come fare il primo accesso alla dashboard (--reset se la password è persa)
  acceptance    prova di accettazione: agente, vista, persistenza, isolamento, reset
  rollback      anteprima o esecuzione:  rollback --mode last|disposable|purge [--apply]
  init          scrive solo l'inventario, con le domande guidate
  verify        scarica e verifica il rilascio, poi si ferma

Opzioni:
  --ref <commit>       commit completo (40 cifre) del rilascio nel repository privato
  --bundle <file>      usa un payload locale invece di scaricarlo (stessa verifica SHA-256)
  --auth-file <file>   credenziale GitHub di sola lettura (predefinito /root/.config/pal/github.curlrc)
  --inventory <file>   inventario del lab (predefinito /root/pal-inventory.toml)
  --simulate <dir>     prova su un nodo simulato: non tocca Proxmox
  -h, --help           questo aiuto
EOF
}

# ---- options ----------------------------------------------------------------
while [ "$#" -gt 0 ]; do
  case "$1" in
    --ref) [ "$#" -ge 2 ] || die "$EXIT_BAD_INPUT" "--ref richiede un valore."; REF="$2"; shift 2 ;;
    --bundle) [ "$#" -ge 2 ] || die "$EXIT_BAD_INPUT" "--bundle richiede un file."; BUNDLE="$2"; shift 2 ;;
    --auth-file) [ "$#" -ge 2 ] || die "$EXIT_BAD_INPUT" "--auth-file richiede un file."; AUTH_FILE="$2"; shift 2 ;;
    --simulate) [ "$#" -ge 2 ] || die "$EXIT_BAD_INPUT" "--simulate richiede una cartella."; SIMULATE="$2"; shift 2 ;;
    --inventory) [ "$#" -ge 2 ] || die "$EXIT_BAD_INPUT" "--inventory richiede un file."; ENGINE_ARGS+=("--inventory" "$2"); shift 2 ;;
    -h | --help) usage; exit 0 ;;
    --) shift; break ;;
    -*) die "$EXIT_BAD_INPUT" "Opzione sconosciuta: $1  (vedi --help)" ;;
    *) break ;;
  esac
done
# No command: guided mode (questions, plan, install), like a community helper script.
if [ "$#" -ge 1 ]; then
  COMMAND="$1"
  shift
else
  COMMAND="guided"
fi
case "$COMMAND" in
  guided | plan | install | status | diagnose | credentials | acceptance | rollback | init | verify | version) ;;
  *) die "$EXIT_BAD_INPUT" "Comando sconosciuto: $COMMAND  (vedi --help)" ;;
esac

if [ "$PAL_PAYLOAD_SHA256" = "__UNSTAMPED__" ]; then
  die "$EXIT_INTEGRITY" "Questo bootstrap.sh non proviene da un rilascio (digest del payload assente)."
fi
if [ -z "$BUNDLE" ]; then
  case "$REF" in
    "") die "$EXIT_BAD_INPUT" "Manca --ref <commit> (oppure --bundle <file>). Copiare il comando da README.it.md." ;;
    *[!0-9a-f]*) die "$EXIT_BAD_INPUT" "--ref deve essere un commit completo: 40 cifre esadecimali minuscole." ;;
  esac
  [ "${#REF}" -eq 40 ] || die "$EXIT_BAD_INPUT" "--ref deve essere un commit completo: 40 cifre esadecimali."
fi

# ---- node preflight (read only) ---------------------------------------------
need() { command -v "$1" >/dev/null 2>&1 || die "$EXIT_UNSUPPORTED" "Comando richiesto assente sul nodo: $1"; }
if [ -z "$SIMULATE" ]; then
  # Real node: system tools only, whatever the caller's environment says.
  PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
  export PATH
  unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONUSERBASE IFS CDPATH BASH_ENV ENV TMPDIR
  umask 077
  [ "$(id -u)" -eq 0 ] || die "$EXIT_PERMISSION" "Eseguire come root nella shell del nodo Proxmox."
  command -v pveversion >/dev/null 2>&1 || die "$EXIT_UNSUPPORTED" "Questo host non è un nodo Proxmox VE (pveversion assente)."
  command -v qm >/dev/null 2>&1 || die "$EXIT_UNSUPPORTED" "Comando qm assente: nodo Proxmox VE incompleto."
  install -d -m 0755 "$INSTALL_ROOT"
  if [ "$(stat -c %u "$INSTALL_ROOT")" != "0" ] || [ -n "$(find "$INSTALL_ROOT" -maxdepth 0 -perm /022)" ]; then
    die "$EXIT_PERMISSION" "$INSTALL_ROOT deve appartenere a root e non essere scrivibile da altri utenti."
  fi
else
  # Rehearsal on a simulated node. Nothing of the real installation is read or written.
  # Only a rehearsal by a user who is not root may take the interpreter and the credential file
  # from the environment (the tests use this).
  INSTALL_ROOT="$SIMULATE/install-root"
  if [ "$(id -u)" -eq 0 ]; then
    # A rehearsal run by root gets the same fixed tools as a real run: the environment chooses nothing.
    PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    export PATH
    unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONUSERBASE IFS CDPATH BASH_ENV ENV TMPDIR
    umask 077
  else
    PYTHON="${PAL_PYTHON:-python3}"
    [ "$AUTH_FILE" != "/root/.config/pal/github.curlrc" ] || AUTH_FILE="${PAL_AUTH_FILE:-$AUTH_FILE}"
  fi
  mkdir -p "$INSTALL_ROOT"
fi
for tool in curl sha256sum tar mktemp find ssh scp ssh-keygen "$PYTHON"; do need "$tool"; done
# -I: isolated mode. Python ignores the current folder, the user site and PYTHON* variables.
if ! "$PYTHON" -I -c 'import sys, tomllib; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  die "$EXIT_UNSUPPORTED" "Serve Python 3.11 o successivo (presente su Proxmox VE 8 e 9)."
fi

# ---- obtain the payload -------------------------------------------------------
WORK="$(mktemp -d)"
RUN_DIR=""
cleanup() {
  rm -rf "$WORK"
  [ -z "$RUN_DIR" ] || rm -rf "$RUN_DIR"
}
trap cleanup EXIT

check_auth_file() {
  [ -f "$AUTH_FILE" ] || die "$EXIT_PERMISSION" "Credenziale non trovata: $AUTH_FILE. Crearla con il comando 'Credenziale' di README.it.md (capitolo 3)."
  case "$(uname -s)" in
    MINGW* | MSYS* | CYGWIN*) ;; # development hosts without POSIX file modes
    *)
      if [ -n "$(find "$AUTH_FILE" -perm /077 2>/dev/null)" ]; then
        die "$EXIT_PERMISSION" "$AUTH_FILE è leggibile da altri utenti. Eseguire: chmod 600 $AUTH_FILE"
      fi
      ;;
  esac
  # The file is passed to curl as a config file. Accept one header line and nothing else.
  if [ "$(grep -c . "$AUTH_FILE")" -ne 1 ] || ! grep -Eq '^header = "Authorization: Bearer [A-Za-z0-9_]{20,255}"$' "$AUTH_FILE"; then
    die "$EXIT_PERMISSION" "$AUTH_FILE non ha il formato atteso. Ricrearlo con il comando 'Credenziale' di README.it.md (capitolo 3)."
  fi
}

fetch_private() {
  # $1 = path in the repository, $2 = destination file.
  # No redirect is followed, so the credential never reaches another host.
  local url="${PAL_API}/repos/${PAL_OWNER_REPO}/contents/$1?ref=${REF}" code
  code="$(curl --silent --show-error --proto '=https' --tlsv1.2 --max-redirs 0 --connect-timeout 20 --max-time 600 \
    --config "$AUTH_FILE" \
    --header 'Accept: application/vnd.github.raw+json' --header 'X-GitHub-Api-Version: 2022-11-28' \
    --output "$2.part" --write-out '%{http_code}' "$url")" || {
    rm -f "$2.part"
    die "$EXIT_INTEGRITY" "Download non riuscito (rete o TLS). Riprovare."
  }
  if [ "$code" != "200" ]; then
    rm -f "$2.part"
    case "$code" in
      401) die "$EXIT_PERMISSION" "GitHub ha rifiutato la credenziale (HTTP 401). Il token è errato o scaduto." ;;
      403) die "$EXIT_PERMISSION" "Accesso negato da GitHub (HTTP 403). Il token non ha il permesso 'Contents: read' su ${PAL_OWNER_REPO}." ;;
      404) die "$EXIT_PERMISSION" "Non trovato (HTTP 404): token senza accesso a ${PAL_OWNER_REPO}, oppure commit o file inesistente." ;;
      *) die "$EXIT_INTEGRITY" "Risposta inattesa da GitHub (HTTP $code)." ;;
    esac
  fi
  mv "$2.part" "$2"
}

verify_sha256() {
  # $1 = file, $2 = expected digest. Same check for a download and for a local bundle.
  local actual
  actual="$(sha256sum "$1" | cut -d' ' -f1)"
  if [ "$actual" != "$2" ]; then
    die "$EXIT_INTEGRITY" "Il payload non corrisponde al digest del rilascio.
  atteso:   $2
  ottenuto: $actual"
  fi
}

RELEASE_ID="${PAL_VERSION}+${REF:0:12}"
[ -n "$REF" ] || RELEASE_ID="${PAL_VERSION}+bundle"
# The release folder keeps only the payload archive. Its digest is checked on every run and the program
# is unpacked fresh from it every time, so the code that runs is always the code that was verified.
RELEASE_DIR="${INSTALL_ROOT}/releases/${PAL_VERSION}-${PAL_PAYLOAD_SHA256:0:12}"
PAYLOAD="${RELEASE_DIR}/pal-payload.tar.gz"

if [ -f "$PAYLOAD" ] && [ "$(sha256sum "$PAYLOAD" | cut -d' ' -f1)" = "$PAL_PAYLOAD_SHA256" ]; then
  say "Rilascio ${PAL_VERSION} già presente e verificato: ${RELEASE_DIR}"
else
  if [ -n "$BUNDLE" ]; then
    [ -f "$BUNDLE" ] || die "$EXIT_BAD_INPUT" "Bundle non trovato: $BUNDLE"
    cp "$BUNDLE" "$WORK/payload.tar.gz"
    say "Payload dal bundle locale: $BUNDLE"
  else
    check_auth_file
    say "Scarico il rilascio ${PAL_VERSION} (commit ${REF:0:12}) dal repository privato ..."
    fetch_private "$PAL_PAYLOAD_PATH" "$WORK/payload.tar.gz"
  fi
  verify_sha256 "$WORK/payload.tar.gz" "$PAL_PAYLOAD_SHA256"
  say "Payload verificato (sha256 ${PAL_PAYLOAD_SHA256:0:16}...)."
  rm -rf "$RELEASE_DIR"
  mkdir -p "$RELEASE_DIR"
  cp "$WORK/payload.tar.gz" "$PAYLOAD.part"
  mv "$PAYLOAD.part" "$PAYLOAD"
  chmod -R go-w "$RELEASE_DIR"
fi

if [ "$COMMAND" = "verify" ]; then
  say "Verifica completata. Rilascio: ${RELEASE_ID}"
  exit 0
fi

# ---- unpack the verified archive for this run only -----------------------------------
# The archive is copied into a private folder that only this run can write. That copy is hashed, and
# that same copy is unpacked: nothing can swap the bytes between the check and the use.
find "$INSTALL_ROOT" -maxdepth 1 -name 'run.*' -mmin +1440 -exec rm -rf {} + 2>/dev/null || true
RUN_DIR="$(mktemp -d "$INSTALL_ROOT/run.XXXXXXXX")"
chmod 700 "$RUN_DIR"
cp "$PAYLOAD" "$RUN_DIR/payload.tar.gz"
verify_sha256 "$RUN_DIR/payload.tar.gz" "$PAL_PAYLOAD_SHA256"
if tar -tzf "$RUN_DIR/payload.tar.gz" | grep -Eq '(^/|(^|/)\.\.(/|$))'; then
  die "$EXIT_INTEGRITY" "Il payload contiene percorsi non ammessi."
fi
mkdir "$RUN_DIR/tree"
tar -xzf "$RUN_DIR/payload.tar.gz" -C "$RUN_DIR/tree" --no-same-owner
[ -f "$RUN_DIR/tree/pal/cli.py" ] || die "$EXIT_INTEGRITY" "Il payload verificato non contiene il programma di installazione."
PAYLOAD="$RUN_DIR/payload.tar.gz"

# ---- hand over to the installer -------------------------------------------------
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
ENTRY="bash $SELF"
[ -z "$REF" ] || ENTRY="$ENTRY --ref $REF"
[ -z "$BUNDLE" ] || ENTRY="$ENTRY --bundle $BUNDLE"
[ -z "$SIMULATE" ] || { ENTRY="$ENTRY --simulate $SIMULATE"; ENGINE_ARGS+=("--simulate" "$SIMULATE"); }
export PAL_ENTRY="$ENTRY"
export PAL_RELEASE="$RELEASE_ID"
export PAL_PAYLOAD="$PAYLOAD"
export PAL_LOCK="$RUN_DIR/tree/lock/upstream.lock.json"
# Only the folder unpacked a moment ago from the verified archive is on the import path.
# The launch folder is never searched. The folder is removed when the installer ends.
cd /
set +e
"$PYTHON" -I -B -c 'import sys; sys.path.insert(0, sys.argv[1]); from pal.cli import main; sys.exit(main(sys.argv[2:]))' \
  "$RUN_DIR/tree" "${ENGINE_ARGS[@]}" "$COMMAND" "$@"
rc=$?
set -e
cleanup
trap - EXIT
exit "$rc"
