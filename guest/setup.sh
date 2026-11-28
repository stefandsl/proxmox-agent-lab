#!/bin/bash
# Configure the application VM. Run by the installer over SSH, as root, after the
# verified release was unpacked to /opt/pal/current. Safe to run again: it keeps
# existing secrets and data, and does nothing when nothing changed.
#
# Output markers read by the installer:
#   PAL_SECRETS=generated|kept
#   PAL_SETUP_RESULT=created|updated|unchanged
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=guest/lib.sh
. "$HERE/lib.sh"
[ "$(id -u)" -eq 0 ] || fail "setup.sh must run as root"
[ -f "$PAL_ETC/install.env" ] || fail "missing $PAL_ETC/install.env (the installer writes it)"
# shellcheck disable=SC1091
. "$PAL_ETC/install.env"
install -d -m 0755 "$PAL_VAR"
export DEBIAN_FRONTEND=noninteractive
APT_OPTS=(-o DPkg::Lock::Timeout=300 -o Acquire::Retries=3 -y -q)
DOCKER_FPR="9DC858229FC7DD38854AE2D88D81803C0EBFCD88"
FIRST_RUN=1
[ -f "$PAL_VAR/stack.fingerprint" ] && FIRST_RUN=0

# ---- 1. outbound access (host prerequisite, checked before anything is changed) -------------
if ! command -v docker >/dev/null 2>&1; then
  log "Checking outbound access for package downloads"
  # python3 is always in the cloud image (cloud-init needs it). curl is not: it is installed in step 2.
  if ! retry 4 5 python3 -c "import urllib.request; urllib.request.urlopen('https://download.docker.com/linux/debian/gpg', timeout=20).read(64)"; then
    fail "no-egress: this VM cannot reach download.docker.com over HTTPS. Give the lab network an outbound route (NAT on the lab bridge) and DNS, then run install again. See README.it.md, 'Prerequisiti di rete'." 20
  fi
fi

# ---- 2. packages ------------------------------------------------------------------------------
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  log "Installing Docker Engine and Compose"
  retry 5 10 apt-get "${APT_OPTS[@]}" update
  retry 3 10 apt-get "${APT_OPTS[@]}" install ca-certificates curl gnupg iptables openssl qemu-guest-agent
  install -m 0755 -d /etc/apt/keyrings
  retry 4 5 curl --fail --silent --show-error --max-time 30 --output /etc/apt/keyrings/docker.asc.new https://download.docker.com/linux/debian/gpg
  actual="$(gpg --show-keys --with-colons --fingerprint /etc/apt/keyrings/docker.asc.new | awk -F: '$1 == "fpr" {print $10; exit}')"
  if [ "$actual" != "$DOCKER_FPR" ]; then
    rm -f /etc/apt/keyrings/docker.asc.new
    fail "The Docker repository key does not match the pinned fingerprint ($DOCKER_FPR). Nothing was installed."
  fi
  mv /etc/apt/keyrings/docker.asc.new /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  # shellcheck disable=SC1091
  codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian ${codename} stable" \
    >/etc/apt/sources.list.d/docker.list
  retry 5 10 apt-get "${APT_OPTS[@]}" update
  retry 3 10 apt-get "${APT_OPTS[@]}" install docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi
systemctl enable --now qemu-guest-agent >/dev/null 2>&1 || true
major="$(docker version --format '{{.Server.Version}}' 2>/dev/null | cut -d. -f1 || echo 0)"
[ "${major:-0}" -ge 26 ] || fail "Docker Engine 26 or later is required (found major version '${major}')."

# ---- 3. Docker daemon settings ---------------------------------------------------------------
# icc=false: containers on the default bridge cannot talk to each other.
DAEMON_JSON='{
  "icc": false,
  "live-restore": true,
  "log-driver": "json-file",
  "log-opts": {"max-size": "10m", "max-file": "3"}
}'
if [ "$(cat /etc/docker/daemon.json 2>/dev/null || true)" != "$DAEMON_JSON" ]; then
  log "Writing /etc/docker/daemon.json"
  install -d -m 0755 /etc/docker
  printf '%s\n' "$DAEMON_JSON" >/etc/docker/daemon.json
  systemctl restart docker
fi
systemctl enable docker >/dev/null 2>&1

# ---- 4. upstream source: verified by the installer, patched here, checked by digest ----------
log "Applying recorded upstream patches"
python3 "$HERE/patches/apply.py" "$PAL_CURRENT/upstream"

# ---- 5. secrets (generated once, kept on every later run) ------------------------------------
umask 077
if [ -s "$PAL_ETC/secrets.env" ] && grep -Eq '^SCREENBOX_API_TOKEN=[0-9a-f]{64}$' "$PAL_ETC/secrets.env"; then
  echo "PAL_SECRETS=kept"
else
  printf 'SCREENBOX_API_TOKEN=%s\n' "$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')" >"$PAL_ETC/secrets.env"
  echo "PAL_SECRETS=generated"
fi
chmod 600 "$PAL_ETC/secrets.env"

# Guest channel certificate (computers on demand): made once, kept on every later run. The VMs pin its SHA-256,
# so it must not change by itself. The console container (uid 1000) reads the key; nobody else does.
TLS_DIR="$PAL_ETC/guest-tls"
install -d -m 0750 -o root -g 1000 "$TLS_DIR"
install -d -m 0755 "$PAL_VAR"
if [ -n "${PAL_GUEST_URL:-}" ] && { [ ! -s "$TLS_DIR/cert.pem" ] || [ ! -s "$TLS_DIR/key.pem" ]; }; then
  # A pair that existed before and is now lost: every computer still pins the old certificate. The notice stays
  # (a file) until a whole install succeeds, so a later failure cannot swallow it. An earlier run had the guest
  # channel when it left a digest, or (0.1.6, before the digest file) a guest address in stack.env
  # (review round 2, finding 6; round 3, #11).
  if [ -s "$PAL_VAR/guest-tls.sha256" ] || grep -q '^PAL_GUEST_URL=.' "$PAL_ETC/stack.env" 2>/dev/null; then
    : >"$PAL_VAR/guest-tls.rotated"
  fi
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 -subj "/CN=pal-guest" \
    -addext "subjectAltName=IP:${PAL_CONSOLE_BIND}" -keyout "$TLS_DIR/key.pem.new" -out "$TLS_DIR/cert.pem.new" 2>/dev/null \
    || fail "could not make the guest channel certificate"
  chown 1000:1000 "$TLS_DIR/key.pem.new"
  chmod 0400 "$TLS_DIR/key.pem.new"
  chmod 0644 "$TLS_DIR/cert.pem.new"
  mv "$TLS_DIR/key.pem.new" "$TLS_DIR/key.pem"
  mv "$TLS_DIR/cert.pem.new" "$TLS_DIR/cert.pem"
  echo "PAL_GUEST_TLS=generated"
fi
GUEST_TLS_SHA=none
if [ -s "$TLS_DIR/cert.pem" ]; then
  GUEST_TLS_SHA="$(sha256sum "$TLS_DIR/cert.pem" | cut -c1-64)"
  printf '%s\n' "$GUEST_TLS_SHA" >"$PAL_VAR/guest-tls.sha256"
fi
[ -e "$PAL_VAR/guest-tls.rotated" ] && echo "PAL_GUEST_TLS=rotated"
umask 022

PATCH_ID="$(sha256sum "$HERE/patches/patches.json" | cut -c1-8)"
umask 077 # stack.env holds the backend token: private from the first byte
{
  cat "$PAL_ETC/install.env"
  cat "$PAL_ETC/secrets.env"
  printf 'PAL_SCREENBOX_TAG=%s-p%s\n' "${PAL_SCREENBOX_COMMIT:0:12}" "$PATCH_ID"
  printf 'PAL_RELEASE_TAG=%s\n' "$(printf '%s' "$PAL_RELEASE" | tr -c 'A-Za-z0-9_.-' '-')"
  printf 'PAL_HOST_VM=%s\n' "$(hostname)"
  printf 'PAL_GUEST_TLS_SHA256=%s\n' "$GUEST_TLS_SHA"
} >"$PAL_ETC/stack.env.new"
chmod 600 "$PAL_ETC/stack.env.new"
mv "$PAL_ETC/stack.env.new" "$PAL_ETC/stack.env"
umask 022

# ---- 6. systemd units: firewall and stack come back after every boot --------------------------
install -m 0644 "$HERE/systemd/pal-firewall.service" /etc/systemd/system/pal-firewall.service
install -m 0644 "$HERE/systemd/pal-stack.service" /etc/systemd/system/pal-stack.service
# Docker itself depends on the firewall unit: if the rules cannot be installed, no container starts.
install -d -m 0755 /etc/systemd/system/docker.service.d
install -m 0644 "$HERE/systemd/docker-pal.conf" /etc/systemd/system/docker.service.d/pal.conf
systemctl daemon-reload
systemctl enable pal-firewall.service pal-stack.service >/dev/null 2>&1
# Rules before anything is published. This also holds on the very first run.
bash "$HERE/firewall.sh"

# Package mirrors and name resolution fail now and then (two of the first five CI runs lost DNS inside a build).
# A failed build is tried again twice. Before each retry the log shows the name servers a container on the default
# bridge sees, and whether it resolves the Debian mirror, so a repeated failure can be traced.
build_with_retry() {
  local attempt
  for attempt in 1 2 3; do
    if dc "$@"; then
      return 0
    fi
    [ "$attempt" -lt 3 ] || break
    log "Build failed (attempt $attempt of 3). Name resolution seen by a container:"
    docker run --rm --entrypoint /bin/sh debian:bookworm-slim -c 'cat /etc/resolv.conf; getent hosts deb.debian.org || echo "deb.debian.org: no answer"' 2>&1 | sed 's/^/  /' || true
    sleep $((attempt * 20))
  done
  fail "image build failed three times"
}

# ---- 7. build and start, only when something changed -----------------------------------------
# The guest certificate is part of it: a new pair must reach the running console (review round 2, finding 6).
fingerprint="$( (cat "$COMPOSE_FILE" "$PAL_ETC/stack.env" "$HERE/patches/patches.json"; printf 'guest-tls %s\n' "$GUEST_TLS_SHA"; find "$HERE/gateway" -type f -print0 | sort -z | xargs -0 sha256sum) | sha256sum | cut -d' ' -f1)"
running="$(dc ps --status running --services 2>/dev/null | sort | tr '\n' ' ' || true)"
if [ "$FIRST_RUN" -eq 0 ] && [ "$(cat "$PAL_VAR/stack.fingerprint")" = "$fingerprint" ] && [ "$running" = "dashboard gateway mcp socket-proxy " ]; then
  RESULT="unchanged"
  log "Stack unchanged and running"
else
  RESULT="updated"
  [ "$FIRST_RUN" -eq 1 ] && RESULT="created"
  if ! docker image inspect "screenbox:c-${PAL_SCREENBOX_COMMIT:0:12}" >/dev/null 2>&1; then
    log "Building the desktop image (several minutes on the first run)"
    build_with_retry --profile build build desktop-image
    docker tag screenbox:latest "screenbox:c-${PAL_SCREENBOX_COMMIT:0:12}"
  fi
  log "Building service images"
  build_with_retry build socket-proxy mcp dashboard gateway
  log "Starting the stack"
  dc up -d --remove-orphans
  printf '%s\n' "$fingerprint" >"$PAL_VAR/stack.fingerprint"
fi
bash "$HERE/firewall.sh"

# ---- 8. operator account and first desktop ---------------------------------------------------
log "Waiting for the console"
retry 60 3 dc exec -T gateway python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/lab/healthz', timeout=3)" \
  || fail "The console container did not become healthy. Run diagnose."
if [ "$(gw_admin operator-status | awk -F= '$1 == "state" {print $2}')" = "missing" ]; then
  umask 077
  new_password >"$PAL_ETC/first-login"
  umask 022
  gw_admin ensure-operator --username "$PAL_OPERATOR_USERNAME" --password-file /dev/stdin <"$PAL_ETC/first-login"
fi
log "Waiting for the backend"
retry 60 5 gw_admin health backend >/dev/null || fail "The backend did not become ready. Run diagnose."
gw_admin ensure-desktop "$PAL_FIRST_DESKTOP"

echo "PAL_SETUP_RESULT=$RESULT"
