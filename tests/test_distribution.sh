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

T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/root/.config/pal"
PASS=0
FAIL=0
ok() { PASS=$((PASS + 1)); echo "PASS  $1"; }
ko() { FAIL=$((FAIL + 1)); echo "FAIL  $1"; }

field() { "$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d[sys.argv[2]] if sys.argv[2] in d else d["commands"][sys.argv[2]])' "$RELEASE_JSON" "$1"; }
REF="$(field ref)"
LAUNCHER_SHA="$(field launcher_sha256)"
PLAN_CMD="$(field plan)"

write_auth() { printf 'header = "Authorization: Bearer %s"\n' "$1" >"$T/root/.config/pal/github.curlrc"; }
# The published command uses /root. The test maps /root to an empty directory and adds the simulator.
published() {
  local cmd="$1" sim="${2:-sim}"
  cmd="${cmd//\/root/$T/root}"
  cmd="${cmd// plan/ --simulate $T/$sim --inventory $T/inventory.toml plan}"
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
  ok "published plan command: authenticated download, digest verified, plan printed"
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

# 3. Wrong token: nothing is executed.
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
first_commit="$(git -C "$REPO_DIR" rev-list --max-parents=0 HEAD | tail -1)"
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
printf 'header = "Authorization: Bearer %s"\nurl = "https://example.invalid/"\n' "$(cat "$TOKEN_FILE")" >"$T/root/.config/pal/github.curlrc"
bash "$T/good-bootstrap.sh" --ref "$REF" --auth-file "$T/root/.config/pal/github.curlrc" --simulate "$T/sim10" --inventory "$T/inventory.toml" plan >"$T/10.log" 2>&1
rc=$?
if [ "$rc" -eq 3 ] && ! ran_release_code "$T/10.log"; then ok "credential file with extra curl options: refused (exit 3)"; else ko "auth file injection (rc=$rc)"; fi

# 11. Static checks on the launcher: no redirect following with credentials, no token in arguments.
if ! grep -Eq -- '--location|(^|[^-])-L( |$)' "$T/good-bootstrap.sh" && grep -q -- '--max-redirs 0' "$T/good-bootstrap.sh"; then
  ok "launcher never follows a redirect on an authenticated request"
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
leftover="$(find "$T/sim12/install-root" -maxdepth 1 -name 'run.*' | wc -l)"
if [ "$leftover" -eq 0 ]; then ok "the per-run program folder is removed when the installer ends"; else ko "leftover run folders: $leftover"; fi

# 14. Static: on a real node the launcher takes interpreter, install folder and credential file from fixed values.
if grep -q '^PYTHON="/usr/bin/python3"$' "$T/good-bootstrap.sh" && grep -q '^INSTALL_ROOT="/opt/proxmox-agent-lab"$' "$T/good-bootstrap.sh" \
  && ! grep -Eq '^(PYTHON|INSTALL_ROOT|AUTH_FILE)="\$\{PAL_' "$T/good-bootstrap.sh"; then
  ok "launcher: fixed interpreter, install folder and credential path outside simulation"
else
  ko "launcher still reads its paths from the environment"
fi

# 15. Static: the launcher hashes and unpacks one private copy of the archive, and root never takes tools from the environment.
# shellcheck disable=SC2016 # the dollar signs are literal text to find in the launcher
if grep -q 'verify_sha256 "$RUN_DIR/payload.tar.gz"' "$T/good-bootstrap.sh" && grep -q 'tar -xzf "$RUN_DIR/payload.tar.gz"' "$T/good-bootstrap.sh" \
  && [ "$(grep -c 'unset PYTHONPATH' "$T/good-bootstrap.sh")" -eq 2 ]; then
  ok "launcher: the copy that is hashed is the copy that is unpacked; root rehearsal uses fixed tools too"
else
  ko "launcher hash-then-use or root rehearsal hardening missing"
fi

echo
echo "RESULT pass=$PASS fail=$FAIL"
[ "$FAIL" -eq 0 ]
