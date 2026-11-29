#!/usr/bin/env bash
# Private distribution test. Runs the published operator command against the
# real private repository, from an empty directory, and checks that a wrong
# token, a wrong digest, an HTTP error and corrupt bytes all stop before any
# release program runs.
#
# Needs: a token that can read the repository, in the file named by TOKEN_FILE.
# The token is never printed. Evidence level: real GitHub API, simulated node.
set -uo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(cat "$REPO_DIR/VERSION")"
RELEASE_JSON="$REPO_DIR/releases/$VERSION/RELEASE.json"
PY="${PAL_PYTHON:-python3}"
: "${TOKEN_FILE:?set TOKEN_FILE to a file that holds a read token}"
[ -f "$RELEASE_JSON" ] || { echo "missing $RELEASE_JSON: run release.py commands first"; exit 2; }

# Root may use only folders that root alone controls, so a run by root works below /root.
if [ "$EUID" -eq 0 ] && [ -d /root ]; then T="$(mktemp -d /root/pal-dist.XXXXXXXX)"; else T="$(mktemp -d)"; fi
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/root/.config/pal"
PASS=0
FAIL=0
SKIP=0
ok() { PASS=$((PASS + 1)); echo "PASS  $1"; }
ko() { FAIL=$((FAIL + 1)); echo "FAIL  $1"; }
# A check that this host cannot run is reported as skipped, never as passed.
skip() { SKIP=$((SKIP + 1)); echo "SKIP  $1"; }
# Anonymous GitHub API requests still allowed from this address, as GitHub reports it (empty if it cannot be read).
# The rate_limit endpoint itself is not counted against the limit.
anonymous_quota() {
  curl --silent --max-time 20 --proto '=https' --tlsv1.2 --max-redirs 0 https://api.github.com/rate_limit 2>/dev/null     | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["resources"]["core"]["remaining"])' 2>/dev/null
}

field() { "$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d[sys.argv[2]] if sys.argv[2] in d else d["commands"][sys.argv[2]])' "$RELEASE_JSON" "$1"; }
REF="$(field ref)"
LAUNCHER_SHA="$(field launcher_sha256)"
PLAN_CMD="$(field plan)"

write_auth() { (umask 077 && printf 'header = "Authorization: Bearer %s"\n' "$1" >"$T/root/.config/pal/github.curlrc"); }
# The published command uses /root. The test maps /root to an empty directory and adds the simulator.
published() {
  # $3 = anon: run as an operator without a credential (no --auth-file; the default file does not exist).
  local cmd="$1" sim="${2:-sim}" auth="--auth-file $T/root/.config/pal/github.curlrc "
  [ "${3:-}" != anon ] || auth=""
  cmd="${cmd//\/root/$T/root}"
  cmd="${cmd// plan/ ${auth}--simulate $T/$sim --inventory $T/inventory.toml plan}"
  printf '%s' "$cmd"
}
# Release code ran if it printed one of its banners OR left its folder behind. The launcher creates
# <simulation folder>/install-root before it starts the engine, so the folder is the stronger signal.
ran_release_code() { grep -Eq 'Piano di installazione|SIMULAZIONE|INSTALLAZIONE' "$1" || [ -e "$T/${2:-none}" ]; }

cat >"$T/inventory.toml" <<'EOF'
[target]
node = "pve-lab-01"
management_bridge = "vmbr0"
[network]
bridge = "vmbr1"
cidr = "10.77.0.0/24"
gateway = "10.77.0.1"
[storage]
vm_disks = "local-lvm"
snippets = "local"
[vm.app]
vmid = 9100
name = "pal-app"
ip = "10.77.0.10"
[access]
operator_ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOperatorKeyOperatorKeyOperatorKeyOperatorKey test@ci"
EOF

echo "release $VERSION  ref $REF"
echo "launcher sha256 $LAUNCHER_SHA"
export PAL_PYTHON="$PY"
# The launcher reads /root/.config/pal/github.curlrc by default. Point it at the mapped file.
export PAL_AUTH_FILE="$T/root/.config/pal/github.curlrc"

# 1. Exact published command, good token.
write_auth "$(cat "$TOKEN_FILE")"
bash -c "$(published "$PLAN_CMD")" >"$T/1.log" 2>&1
rc=$?
if [ "$rc" -eq 0 ] && grep -q 'Piano di installazione' "$T/1.log" && grep -q 'SIMULAZIONE' "$T/1.log"; then
  ok "published plan command with the optional token: download, digest verified, plan printed"
else
  ko "published plan command (rc=$rc)"; sed -E 's/(Bearer )[A-Za-z0-9_]+/\1<redacted>/' "$T/1.log" | tail -15
fi
actual="$(sha256sum "$T/root/pal-bootstrap.sh" | cut -d' ' -f1)"
if [ "$actual" = "$LAUNCHER_SHA" ]; then ok "downloaded launcher digest equals the published digest"; else ko "launcher digest $actual"; fi
if grep -q 'Payload verificato' "$T/1.log"; then ok "launcher verified the payload digest before unpacking"; else ko "payload verification line missing"; fi
cp "$T/root/pal-bootstrap.sh" "$T/good-bootstrap.sh"

# 2. Second run reuses the verified release, no second download.
bash -c "$(published "$PLAN_CMD")" >"$T/2.log" 2>&1
if grep -q 'già presente e verificato' "$T/2.log"; then ok "second run reuses the verified release"; else ko "release not reused"; fi

# 2b. Public repository: the same published command with no credential file downloads anonymously.
rm -rf "$T/root/pal-bootstrap.sh" "$T/root/.config/pal/github.curlrc"
bash -c "$(published "$PLAN_CMD" sim2b anon)" >"$T/2b.log" 2>&1
rc=$?
if [ "$rc" -eq 0 ] && grep -q 'dal repository pubblico' "$T/2b.log" && grep -q 'Payload verificato' "$T/2b.log"; then
  ok "no token: anonymous download from the public repository, digests verified, plan printed"
elif [ "$rc" -eq 22 ] && [ "$(anonymous_quota)" = "0" ]; then
  # Shared CI addresses often have no anonymous quota left. Only GitHub's own answer makes this a skip.
  skip "anonymous download: GitHub reports 0 anonymous requests left for this address (limit 60 an hour)"
else
  ko "anonymous download (rc=$rc)"; tail -8 "$T/2b.log"
fi

# 3. Wrong token: nothing is executed. A token that is there is used, never skipped for the anonymous path.
rm -rf "$T/root/pal-bootstrap.sh"
write_auth "ghp_0000000000000000000000000000000000000000"
bash -c "$(published "$PLAN_CMD" sim3)" >"$T/3.log" 2>&1
rc=$?
if [ "$rc" -ne 0 ] && [ ! -e "$T/root/pal-bootstrap.sh" ] && ! ran_release_code "$T/3.log" sim3; then
  ok "wrong token: download refused (rc=$rc), no file kept, nothing executed"
else
  ko "wrong token (rc=$rc)"
fi

# 4. Wrong digest: the file arrives but is never executed.
write_auth "$(cat "$TOKEN_FILE")"
bad="$(published "${PLAN_CMD//$LAUNCHER_SHA/0000000000000000000000000000000000000000000000000000000000000000}" sim4)"
bash -c "$bad" >"$T/4.log" 2>&1
rc=$?
if [ "$rc" -ne 0 ] && ! ran_release_code "$T/4.log" sim4 && grep -Eqi 'FAILED|NON RIUSCIT|did NOT match|non corrisponde' "$T/4.log"; then
  ok "wrong digest: sha256sum refused the launcher (rc=$rc), no banner printed and no release folder created"
else
  ko "wrong digest (rc=$rc)"; tail -5 "$T/4.log"
fi

# 5. HTTP error (a commit that does not exist): the error body is never saved or run.
rm -f "$T/root/pal-bootstrap.sh"
missing_ref="$(published "${PLAN_CMD//$REF/0123456789abcdef0123456789abcdef01234567}" sim5)"
bash -c "$missing_ref" >"$T/5.log" 2>&1
rc=$?
if [ "$rc" -ne 0 ] && [ ! -e "$T/root/pal-bootstrap.sh" ] && ! ran_release_code "$T/5.log" sim5; then
  ok "HTTP error: no body saved (rc=$rc), nothing executed"
else
  ko "HTTP error body (rc=$rc)"
fi

# 6. Launcher with a wrong token: stops with the permission exit code before unpacking.
write_auth "ghp_0000000000000000000000000000000000000000"
bash "$T/good-bootstrap.sh" --ref "$REF" --auth-file "$T/root/.config/pal/github.curlrc" --simulate "$T/sim6" --inventory "$T/inventory.toml" plan >"$T/6.log" 2>&1
rc=$?
if [ "$rc" -eq 3 ] && [ ! -d "$T/sim6/install-root/releases" ] && ! ran_release_code "$T/6.log"; then
  ok "launcher, wrong token: exit 3, no release unpacked"
else
  ko "launcher wrong token (rc=$rc)"; tail -5 "$T/6.log"
fi

# 7. Launcher, payload missing at the commit (first commit of the repository has no release).
write_auth "$(cat "$TOKEN_FILE")"
first_commit="$(git -c safe.directory='*' -C "$REPO_DIR" rev-list --max-parents=0 HEAD | tail -1)"
bash "$T/good-bootstrap.sh" --ref "$first_commit" --auth-file "$T/root/.config/pal/github.curlrc" --simulate "$T/sim7" --inventory "$T/inventory.toml" plan >"$T/7.log" 2>&1
rc=$?
if [ "$rc" -eq 3 ] && [ ! -d "$T/sim7/install-root/releases" ] && ! ran_release_code "$T/7.log"; then
  ok "launcher, missing payload: exit 3 (HTTP 404), nothing executed"
else
  ko "launcher missing payload (rc=$rc)"; tail -5 "$T/7.log"
fi

# 8. Local bundle with corrupt bytes: same verifier, exit 8.
cp "$REPO_DIR/releases/$VERSION/pal-payload.tar.gz" "$T/corrupt.tar.gz"
printf 'x' >>"$T/corrupt.tar.gz"
bash "$T/good-bootstrap.sh" --bundle "$T/corrupt.tar.gz" --simulate "$T/sim8" --inventory "$T/inventory.toml" plan >"$T/8.log" 2>&1
rc=$?
if [ "$rc" -eq 8 ] && [ ! -d "$T/sim8/install-root/releases" ] && ! ran_release_code "$T/8.log"; then
  ok "local bundle, corrupt bytes: exit 8, nothing unpacked or executed"
else
  ko "corrupt bundle (rc=$rc)"; tail -5 "$T/8.log"
fi

# 9. Local bundle, intact: works without any credential.
rm -f "$T/root/.config/pal/github.curlrc"
bash "$T/good-bootstrap.sh" --bundle "$REPO_DIR/releases/$VERSION/pal-payload.tar.gz" --simulate "$T/sim9" --inventory "$T/inventory.toml" plan >"$T/9.log" 2>&1
rc=$?
if [ "$rc" -eq 0 ] && grep -q 'Piano di installazione' "$T/9.log"; then
  ok "local bundle, intact: verified and executed without a credential"
else
  ko "intact bundle (rc=$rc)"; tail -5 "$T/9.log"
fi

# 10. Credential file with extra curl options is refused.
(umask 077 && printf 'header = "Authorization: Bearer %s"\nurl = "https://example.invalid/"\n' "$(cat "$TOKEN_FILE")" >"$T/root/.config/pal/github.curlrc")
bash "$T/good-bootstrap.sh" --ref "$REF" --auth-file "$T/root/.config/pal/github.curlrc" --simulate "$T/sim10" --inventory "$T/inventory.toml" plan >"$T/10.log" 2>&1
rc=$?
if [ "$rc" -eq 3 ] && ! ran_release_code "$T/10.log"; then ok "credential file with extra curl options: refused (exit 3)"; else ko "auth file injection (rc=$rc)"; fi

# 11. Static checks on the launcher: no redirect following with credentials, no token in arguments.
# The launcher has one download call, inside fetch_private. That call must forbid redirects and must not
# carry the "follow" option in its long or its short form.
fetch_fn="$(sed -n '/^fetch_release() {$/,/^}$/p' "$T/good-bootstrap.sh")"
if [ "$(grep -c 'curl --' "$T/good-bootstrap.sh")" -eq 1 ] && printf '%s\n' "$fetch_fn" | grep -q 'curl --silent' \
  && printf '%s\n' "$fetch_fn" | grep -q -- '--max-redirs 0' && ! grep -q -- '--location' "$T/good-bootstrap.sh" \
  && ! printf '%s\n' "$fetch_fn" | grep -Eq -- '(^|[[:space:]])-[A-Za-z]*L([[:space:]]|$)'; then
  ok "launcher never follows a redirect (with or without a token)"
else
  ko "launcher may follow redirects"
fi
# The token is given to grep as a pattern file, never as an argument. Every file the test produced is searched,
# except the credential file itself.
if grep -R -F -q -f "$TOKEN_FILE" --exclude=github.curlrc "$T"; then
  ko "token found in a file produced by the test"
else
  ok "token found in no log and in no file produced by the test (credential file excluded)"
fi

# 12. A hostile launch folder: Python modules planted there must never be imported by the launcher or the engine.
mkdir -p "$T/evil/pal"
for f in "$T/evil/tomllib.py" "$T/evil/pal/__init__.py" "$T/evil/pal/cli.py" "$T/evil/json.py"; do
  printf 'open(r"%s", "w").write("ran")\n' "$T/evil/CANARY" >"$f"
done
(cd "$T/evil" && bash "$T/good-bootstrap.sh" --bundle "$REPO_DIR/releases/$VERSION/pal-payload.tar.gz" --simulate "$T/sim12" --inventory "$T/inventory.toml" plan) >"$T/12.log" 2>&1
rc=$?
if [ "$rc" -eq 0 ] && [ ! -e "$T/evil/CANARY" ] && grep -q 'Piano di installazione' "$T/12.log"; then
  ok "hostile launch folder: planted Python modules were not imported, the verified release ran"
else
  ko "hostile launch folder (rc=$rc, canary: $([ -e "$T/evil/CANARY" ] && echo CREATED || echo absent))"; tail -5 "$T/12.log"
fi

# 13. A tampered copy of the program next to the cached archive is never run: the program is unpacked
#     fresh from the verified archive on every run.
cache="$(find "$T/sim12/install-root/releases" -mindepth 1 -maxdepth 1 -type d | head -1)"
mkdir -p "$cache/pal" "$T/sim12/install-root/pal"
for f in "$cache/pal/__init__.py" "$cache/pal/cli.py" "$T/sim12/install-root/pal/__init__.py" "$T/sim12/install-root/pal/cli.py"; do
  printf 'open(r"%s", "w").write("ran")\n' "$T/CANARY13" >"$f"
done
bash "$T/good-bootstrap.sh" --bundle "$REPO_DIR/releases/$VERSION/pal-payload.tar.gz" --simulate "$T/sim12" --inventory "$T/inventory.toml" plan >"$T/13.log" 2>&1
rc=$?
if [ "$rc" -eq 0 ] && [ ! -e "$T/CANARY13" ] && grep -q 'già presente e verificato' "$T/13.log" && grep -q 'Piano di installazione' "$T/13.log"; then
  ok "tampered program files beside the cached archive were not run"
else
  ko "tampered cache (rc=$rc, canary: $([ -e "$T/CANARY13" ] && echo CREATED || echo absent))"; tail -5 "$T/13.log"
fi
leftover="$(find "$T/sim12/install-root" -maxdepth 1 -name 'pal-run.*' | wc -l)"
if [ "$leftover" -eq 0 ]; then ok "the per-run program folder is removed when the installer ends"; else ko "leftover run folders: $leftover"; fi

# 14. Static: on a real node the launcher takes interpreter, install folder and credential file from fixed values.
if grep -q '^PYTHON="/usr/bin/python3"$' "$T/good-bootstrap.sh" && grep -q '^INSTALL_ROOT="/opt/proxmox-agent-lab"$' "$T/good-bootstrap.sh" \
  && ! grep -Eq '^(PYTHON|INSTALL_ROOT|AUTH_FILE)="\$\{PAL_' "$T/good-bootstrap.sh"; then
  ok "launcher: fixed interpreter, install folder and credential path outside simulation"
else
  ko "launcher still reads its paths from the environment"
fi

# 15. Static: the launcher hashes and unpacks one private copy of the archive.
# shellcheck disable=SC2016 # the dollar signs are literal text to find in the launcher
if grep -q 'verify_sha256 "$RUN_DIR/payload.tar.gz"' "$T/good-bootstrap.sh" && grep -q 'tar -xzf "$RUN_DIR/payload.tar.gz"' "$T/good-bootstrap.sh"; then
  ok "launcher: the copy that is hashed is the copy that is unpacked"
else
  ko "launcher hash-then-use missing"
fi

# 16. Static: root takes no tool from the environment. Fixed interpreter line, restart in privileged mode before
#     anything else, PATH fixed before the options are read, no external command before that point.
L="$T/good-bootstrap.sh"
line_of() { grep -n -m1 -e "$1" "$L" | cut -d: -f1; }
# shellcheck disable=SC2016
restart="$(line_of '^    exec /bin/bash -p "\$0" --pal-clean "\$@"$')"
strict="$(line_of '^set -euo pipefail$')"
fixed_path="$(line_of '^  PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"$')"
# shellcheck disable=SC2016
options="$(line_of '^while \[ "\$#" -gt 0 \]; do$')"
if [ "$(head -1 "$L")" = "#!/bin/bash -p" ] && [ -n "$restart" ] && [ -n "$strict" ] && [ -n "$fixed_path" ] && [ -n "$options" ] \
  && [ "$restart" -lt "$strict" ] && [ "$strict" -lt "$fixed_path" ] && [ "$fixed_path" -lt "$options" ] \
  && [ "$(grep -c 'unset PYTHONPATH' "$L")" -eq 1 ] && ! grep -Eq 'id -u|cat <<|/usr/bin/env' "$L" \
  && [ -z "$(sed -n "1,$((fixed_path - 1))p" "$L" | grep -Ev '^[[:space:]]*(#|$)' | grep -E '\$\(|`' || true)" ]; then
  ok "launcher: privileged restart first, PATH fixed before the options, no command substitution before that"
else
  ko "launcher start sequence (restart=$restart strict=$strict path=$fixed_path options=$options)"
fi

# 17. A hostile environment: functions exported under the names of builtins and tools, and no usable PATH.
#     The help text must still come from the launcher itself, in the published form and in the plain form.
# shellcheck disable=SC2329 # the functions are exported for the launcher to (not) pick up
hostile() {
  (
    exec() { echo HIJACKED; }
    printf() { echo HIJACKED; }
    shift() { echo HIJACKED; }
    set() { echo HIJACKED; }
    cat() { echo HIJACKED; }
    id() { echo HIJACKED; }
    export -f exec printf shift set cat id
    PATH=/nonexistent "$@"
  )
}
hostile /bin/bash -p "$L" --help >"$T/17a.log" 2>&1
rc_a=$?
hostile /bin/bash "$L" --help >"$T/17b.log" 2>&1
rc_b=$?
hostile /usr/bin/env SHELLOPTS=privileged /bin/bash "$L" --help >"$T/17c.log" 2>&1
rc_c=$?
if [ "$rc_a" -eq 0 ] && [ "$rc_b" -eq 0 ] && [ "$rc_c" -eq 0 ] && ! grep -q HIJACKED "$T"/17?.log \
  && grep -q '^Comandi:$' "$T/17a.log" && grep -q '^Comandi:$' "$T/17b.log" && grep -q '^Comandi:$' "$T/17c.log"; then
  ok "hostile environment: exported functions are not used and no external program is needed for the help text"
else
  ko "hostile environment (rc=$rc_a/$rc_b/$rc_c)"; head -3 "$T"/17?.log
fi

# 18. Old run folders: only a folder that the launcher made (name and marker file) is removed after one day.
R="$T/sim18/install-root"
mkdir -p "$R/pal-run.aaaaaaaa/tree" "$R/pal-run.bbbbbbbb" "$R/pal-run.cccccccc" "$R/run.old1" "$R/other-folder"
: >"$R/pal-run.aaaaaaaa/.pal-run"
: >"$R/pal-run.cccccccc/.pal-run"
: >"$R/pal-run.bbbbbbbb/keep.txt"
touch -d '3 days ago' "$R/pal-run.aaaaaaaa" "$R/pal-run.bbbbbbbb" "$R/run.old1" "$R/other-folder"
bash "$L" --bundle "$REPO_DIR/releases/$VERSION/pal-payload.tar.gz" --simulate "$T/sim18" --inventory "$T/inventory.toml" plan >"$T/18.log" 2>&1
rc=$?
if [ "$rc" -eq 0 ] && [ ! -e "$R/pal-run.aaaaaaaa" ] && [ -f "$R/pal-run.bbbbbbbb/keep.txt" ] && [ -d "$R/pal-run.cccccccc" ] \
  && [ -d "$R/run.old1" ] && [ -d "$R/other-folder" ]; then
  ok "old run folders: the launcher's own old folder is removed; a new one, an unmarked one and other folders stay"
else
  ko "run folder cleanup (rc=$rc)"; ls -la "$R"; tail -3 "$T/18.log"
fi

# 19. The folder check of the launcher, taken from the launcher text. Owner and mode come from a stub, so the
#     logic is tested on any host: every folder from / down must belong to the expected user and be writable
#     by nobody else.
checker="$(sed -n '/^die() {$/,/^}$/p; /^trusted_path() {$/,/^}$/p' "$L")"
declare -A STUB=()
# shellcheck disable=SC2034,SC2329 # used by the launcher functions that eval brings in
tp() {
  (
    EXIT_PERMISSION=3
    eval "$checker"
    stat() {
      local p="${*: -1}"
      echo "${STUB[$p]:-0 drwxr-xr-x}"
    }
    trusted_path "$1" "$2"
  ) >/dev/null 2>&1
}
mkdir -p "$T/tp/a/b"
: >"$T/tp/a/file"
tp_fail=""
expect() { # $1 = wanted exit code, $2 = label, rest = arguments of tp
  local want="$1" label="$2" got
  shift 2
  tp "$@"
  got=$?
  [ "$got" -eq "$want" ] || tp_fail="$tp_fail [$label: exit $got, wanted $want]"
}
expect 0 "all folders of root" "$T/tp/a/b" 0
expect 3 "other expected owner" "$T/tp/a/b" 1000
expect 3 "relative path" "tp/a/b" 0
expect 3 "a file, not a folder" "$T/tp/a/file" 0
expect 3 "missing folder" "$T/tp/a/none" 0
STUB["$T/tp/a"]="1000 drwxr-xr-x"
expect 3 "a folder of another user on the way" "$T/tp/a/b" 0
STUB["$T/tp/a"]="0 drwxrwxr-x"
expect 3 "group may write" "$T/tp/a/b" 0
STUB["$T/tp/a"]="0 drwxr-xrwx"
expect 3 "others may write" "$T/tp/a/b" 0
STUB["$T/tp/a"]="0 drwxrwxrwt"
expect 3 "sticky folder that others may write" "$T/tp/a/b" 0
STUB["$T/tp/a"]="0 drwx------"
expect 0 "private folder" "$T/tp/a/b" 0
unset "STUB[$T/tp/a]"
if [ -z "$tp_fail" ]; then ok "folder check: owner, group and other write, sticky, file and missing folder (10 cases, stubbed owner and mode)"; else ko "folder check:$tp_fail"; fi
ln -s "$T/tp/a" "$T/tp/link" 2>/dev/null
if [ -L "$T/tp/link" ]; then
  tp_fail=""
  expect 3 "symbolic link on the way" "$T/tp/link/b" 0
  expect 3 "symbolic link as the last part" "$T/tp/link" 0
  if [ -z "$tp_fail" ]; then ok "folder check: a symbolic link on the way is refused"; else ko "folder check, links:$tp_fail"; fi
else
  skip "folder check with a symbolic link: this host cannot create one (runs on Linux)"
fi

# 20. The root branch of the launcher, on Linux as root only: fixed tools, folder checks on a real file system.
if [ "$(uname -s)" = "Linux" ] && [ "$EUID" -eq 0 ]; then
  S="$(mktemp -d /root/pal-test.XXXXXXXX)"
  /bin/bash -p "$L" --bundle "$REPO_DIR/releases/$VERSION/pal-payload.tar.gz" --simulate "$S" --inventory "$T/inventory.toml" plan >"$T/20a.log" 2>&1
  rc_a=$?
  W="$(mktemp -d /tmp/pal-test.XXXXXXXX)"
  /bin/bash -p "$L" --bundle "$REPO_DIR/releases/$VERSION/pal-payload.tar.gz" --simulate "$W" --inventory "$T/inventory.toml" plan >"$T/20b.log" 2>&1
  rc_b=$?
  ln -s "$S" /root/pal-test-link.$$
  /bin/bash -p "$L" --bundle "$REPO_DIR/releases/$VERSION/pal-payload.tar.gz" --simulate "/root/pal-test-link.$$" --inventory "$T/inventory.toml" plan >"$T/20c.log" 2>&1
  rc_c=$?
  if [ "$rc_a" -eq 0 ] && grep -q 'Piano di installazione' "$T/20a.log" && [ "$rc_b" -eq 3 ] && [ ! -e "$W/install-root" ] \
    && [ "$rc_c" -eq 3 ] && [ "$(stat -c %a "$S/install-root")" = "700" ]; then
    ok "root branch: rehearsal under /root works; under /tmp and through a symbolic link it is refused (exit 3)"
  else
    ko "root branch (rc=$rc_a/$rc_b/$rc_c)"; tail -3 "$T"/20?.log
  fi
  rm -rf "$S" "$W" "/root/pal-test-link.$$"
else
  skip "root branch of the launcher: needs Linux and root (not this host)"
fi

echo
echo "RESULT pass=$PASS fail=$FAIL skip=$SKIP"
[ "$FAIL" -eq 0 ]
