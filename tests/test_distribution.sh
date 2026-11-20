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
  local cmd="$1"
  cmd="${cmd//\/root/$T/root}"
  cmd="${cmd// plan/ --simulate $T/sim --inventory $T/inventory.toml plan}"
  printf '%s' "$cmd"
}
ran_release_code() { grep -Eq 'Piano di installazione|SIMULAZIONE|INSTALLAZIONE' "$1"; }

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
if grep -q 'gia presente e verificato' "$T/2.log"; then ok "second run reuses the verified release"; else ko "release not reused"; fi

# 3. Wrong token: nothing is executed.
rm -rf "$T/root/pal-bootstrap.sh" "$T/sim"
write_auth "ghp_0000000000000000000000000000000000000000"
bash -c "$(published "$PLAN_CMD")" >"$T/3.log" 2>&1
rc=$?
if [ "$rc" -ne 0 ] && [ ! -e "$T/root/pal-bootstrap.sh" ] && ! ran_release_code "$T/3.log"; then
  ok "wrong token: download refused (rc=$rc), no file kept, nothing executed"
else
  ko "wrong token (rc=$rc)"
fi

# 4. Wrong digest: the file arrives but is never executed.
write_auth "$(cat "$TOKEN_FILE")"
bad="$(published "${PLAN_CMD//$LAUNCHER_SHA/0000000000000000000000000000000000000000000000000000000000000000}")"
bash -c "$bad" >"$T/4.log" 2>&1
rc=$?
if [ "$rc" -ne 0 ] && ! ran_release_code "$T/4.log" && grep -Eqi 'FAILED|NON RIUSCIT|did NOT match|non corrisponde' "$T/4.log"; then
  ok "wrong digest: sha256sum refused the launcher (rc=$rc), nothing executed"
else
  ko "wrong digest (rc=$rc)"; tail -5 "$T/4.log"
fi

# 5. HTTP error (a commit that does not exist): the error body is never saved or run.
rm -f "$T/root/pal-bootstrap.sh"
missing_ref="$(published "${PLAN_CMD//$REF/0123456789abcdef0123456789abcdef01234567}")"
bash -c "$missing_ref" >"$T/5.log" 2>&1
rc=$?
if [ "$rc" -ne 0 ] && [ ! -e "$T/root/pal-bootstrap.sh" ] && ! ran_release_code "$T/5.log"; then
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
if grep -Rqs "$(cat "$TOKEN_FILE")" "$T"/*.log; then ko "token leaked into output"; else ok "token appears in no output"; fi

echo
echo "RESULT pass=$PASS fail=$FAIL"
[ "$FAIL" -eq 0 ]
