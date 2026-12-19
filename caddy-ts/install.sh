#!/usr/bin/env bash
# install.sh — idempotent installer for the caddy + tailscale + podman stack.
#
# Run as your normal user (not root). The script uses sudo where needed.
# Safe to run multiple times.
#
# What this does:
#   1. Verifies Tailscale is connected
#   2. Installs Podman
#   3. Installs Go (if not present) — needed to build Caddy with the Tailscale plugin
#   4. Builds Caddy with github.com/tailscale/caddy-tailscale via xcaddy
#   5. Creates the unprivileged "caddy" system user the service runs as
#   6. Permits that user to fetch tailnet certs (TS_PERMIT_CERT_UID)
#   7. Creates /etc/caddy/ and an initial Caddyfile, readable by that user
#   8. Installs and starts the caddy systemd service
#   9. Enables loginctl linger so your Podman user services survive logout
#  10. Links tools/nav.py as ~/.local/bin/nav

set -euo pipefail

# --- config ---
CADDY_BIN="/usr/local/bin/caddy"
CADDY_CONFIG_DIR="/etc/caddy"
CADDYFILE="${CADDY_CONFIG_DIR}/Caddyfile"
SERVICES_DIR="${HOME}/.config/caddy-ts"
SERVICES_FILE="${SERVICES_DIR}/services.toml"
CADDY_SERVICE_FILE="/etc/systemd/system/caddy.service"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The unprivileged account the proxy runs as. Caddy here is a custom build with
# a third-party plugin, facing tailnet traffic, so a bug in it should not be a
# root compromise. Changing this name means changing TS_PERMIT_CERT_UID below
# and the group that owns the Caddyfile, so it is one variable.
CADDY_USER="caddy"
CADDY_GROUP="caddy"
CADDY_STATE_DIR="/var/lib/caddy"
TAILSCALED_DEFAULTS="/etc/default/tailscaled"

# Go version to install if Go is not found.
# Check https://golang.org/dl/ for the latest stable release.
GO_VERSION="1.23.4"
GO_INSTALL_DIR="/usr/local/go"

# --- helpers ---
info()  { printf '\033[0;32m[INFO]\033[0m  %s\n' "$*"; }
warn()  { printf '\033[0;33m[WARN]\033[0m  %s\n' "$*"; }
die()   { printf '\033[0;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }
check() { command -v "$1" &>/dev/null; }
hr()    { printf '%s\n' "────────────────────────────────────────────────"; }

# ============================================================
# 0. Preflight
# ============================================================
hr
info "Starting caddy-ts installation"
hr

[[ $EUID -eq 0 ]] && die "Run as your normal user, not root. The script uses sudo internally."

check tailscale || die "tailscale not found. Install Tailscale and run 'tailscale up' first."

info "Checking Tailscale connection..."
tailscale status &>/dev/null || die "Tailscale is not connected. Run: sudo tailscale up"

TS_HOSTNAME=$(tailscale status --json \
    | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['Self']['DNSName'].rstrip('.'))")
info "Tailscale hostname : ${TS_HOSTNAME}"

# HTTPS certs must be enabled for the tailnet, or every TLS handshake fails
# even though Caddy itself starts cleanly. CertDomains is populated only once
# "Enable HTTPS" has been clicked on the DNS page of the admin console.
info "Checking Tailscale HTTPS certificates are enabled..."
if ! tailscale status --json \
    | python3 -c "import json,sys; sys.exit(0 if json.load(sys.stdin).get('CertDomains') else 1)"
then
    die "Tailscale HTTPS is not enabled for this tailnet.
         Open https://login.tailscale.com/admin/dns , click \"Enable HTTPS\",
         then re-run this script. Without it Caddy starts but serves no cert."
fi
info "Tailscale HTTPS  : enabled"

# ============================================================
# 1. Podman
# ============================================================
hr
if check podman; then
    info "Podman already installed: $(podman --version)"
else
    info "Installing Podman..."
    sudo apt-get update -qq
    sudo apt-get install -y podman
    info "Podman installed: $(podman --version)"
fi

# Enable linger: podman user services stay running after you log out
loginctl enable-linger "$USER"
info "loginctl linger enabled for ${USER}"

# Unqualified image names need a registry to resolve against. Debian and Ubuntu
# ship no unqualified-search-registries, so an app built from source fails on
# upstream's own Dockerfile, which almost always writes FROM plainly:
#   short-name "golang:1.27-alpine" did not resolve to an alias and no
#   unqualified-search registries are defined
# Apps that pull a published image are unaffected, because app.toml names those
# in full, which is why this only surfaces on the first source build.
# docker.io alone, so a short name cannot silently resolve somewhere else.
_reg="${HOME}/.config/containers/registries.conf"
if [[ -f "$_reg" ]]; then
    info "Registry config already present: ${_reg}"
else
    mkdir -p "$(dirname "$_reg")"
    cat > "$_reg" <<'REGCONF'
# Written by caddy-ts install.sh. Lets an upstream Dockerfile's unqualified
# "FROM golang:1.27-alpine" resolve. Only docker.io, deliberately.
unqualified-search-registries = ["docker.io"]
REGCONF
    info "Wrote ${_reg} (unqualified-search-registries = docker.io)"
fi

# ============================================================
# 2. Go
# ============================================================
hr
_go_in_path=""
if [[ -x "${GO_INSTALL_DIR}/bin/go" ]]; then
    info "Go already installed at ${GO_INSTALL_DIR}: $(${GO_INSTALL_DIR}/bin/go version)"
    _go_in_path="${GO_INSTALL_DIR}/bin"
elif check go; then
    info "Go already in PATH: $(go version)"
    _go_in_path="$(dirname "$(command -v go)")"
else
    info "Installing Go ${GO_VERSION}..."
    ARCH=$(dpkg --print-architecture)
    case "$ARCH" in
        amd64)  GO_ARCH="amd64"  ;;
        arm64)  GO_ARCH="arm64"  ;;
        armhf)  GO_ARCH="armv6l" ;;
        *) die "Unsupported architecture for automatic Go install: ${ARCH}. Install Go manually from https://golang.org/dl/ then re-run." ;;
    esac

    TMP_DIR=$(mktemp -d)
    trap 'rm -rf "$TMP_DIR"' EXIT
    TARBALL="${TMP_DIR}/go.tar.gz"

    info "Downloading go${GO_VERSION}.linux-${GO_ARCH}.tar.gz..."
    curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-${GO_ARCH}.tar.gz" -o "$TARBALL"

    sudo rm -rf "${GO_INSTALL_DIR}"
    sudo tar -C /usr/local -xzf "$TARBALL"
    _go_in_path="${GO_INSTALL_DIR}/bin"
    info "Go ${GO_VERSION} installed at ${GO_INSTALL_DIR}"

    # Persist to ~/.profile if not already there
    if ! grep -q '/usr/local/go/bin' "${HOME}/.profile" 2>/dev/null; then
        cat >> "${HOME}/.profile" <<'PROFILE'

# Go (added by caddy-ts install.sh)
export PATH=$PATH:/usr/local/go/bin:$HOME/go/bin
PROFILE
        info "Added Go paths to ~/.profile — run 'source ~/.profile' in new shells"
    fi
fi

export PATH="${_go_in_path}:${HOME}/go/bin:${PATH}"

# ============================================================
# 3. xcaddy
# ============================================================
hr
if check xcaddy; then
    info "xcaddy already installed: $(xcaddy version 2>/dev/null || echo 'version unknown')"
else
    info "Installing xcaddy..."
    go install github.com/caddyserver/xcaddy/cmd/xcaddy@latest
    info "xcaddy installed"
fi

# ============================================================
# 4. Build Caddy with the Tailscale plugin
# ============================================================
hr
NEEDS_BUILD=true
if [[ -x "$CADDY_BIN" ]]; then
    if "$CADDY_BIN" list-modules 2>/dev/null | grep -q "tls.get_certificate.tailscale"; then
        info "Caddy at ${CADDY_BIN} already has the Tailscale module — skipping build"
        NEEDS_BUILD=false
    else
        warn "Caddy found at ${CADDY_BIN} but missing tls.get_certificate.tailscale — rebuilding"
    fi
fi

if $NEEDS_BUILD; then
    info "Building Caddy with github.com/tailscale/caddy-tailscale (takes ~1–2 min)..."
    TMP_BIN=$(mktemp)
    xcaddy build \
        --with github.com/tailscale/caddy-tailscale \
        --output "$TMP_BIN"
    sudo mv "$TMP_BIN" "$CADDY_BIN"
    sudo chmod 755 "$CADDY_BIN"
    info "Caddy built and installed at ${CADDY_BIN}"
fi

# No file capabilities on the binary. The unit below grants
# CAP_NET_BIND_SERVICE through AmbientCapabilities= instead, so the one place
# that says what this process may do is the unit file — and NoNewPrivileges=
# there would make a file capability silently ineffective anyway. An earlier
# version of this script ran `setcap cap_net_bind_service=+ep`; clear it so the
# two cannot disagree after an upgrade.
if command -v getcap &>/dev/null && [[ -n "$(getcap "$CADDY_BIN" 2>/dev/null)" ]]; then
    sudo setcap -r "$CADDY_BIN" 2>/dev/null || true
    info "Cleared file capabilities from ${CADDY_BIN} (the unit grants them now)"
fi

# ============================================================
# 4b. The unprivileged user Caddy runs as
# ============================================================
hr
if id -u "$CADDY_USER" &>/dev/null; then
    info "User ${CADDY_USER} already exists"
else
    info "Creating system user ${CADDY_USER}..."
    # --user-group explicitly, rather than relying on USERGROUPS_ENAB: the
    # chown below and the Caddyfile's group both need the group to exist.
    # No --create-home: StateDirectory= and the chown below own that.
    sudo useradd --system \
        --user-group \
        --home-dir "$CADDY_STATE_DIR" \
        --shell /usr/sbin/nologin \
        --comment "caddy-ts reverse proxy" \
        "$CADDY_USER"
    info "User ${CADDY_USER} created"
fi

# Certificate storage. StateDirectory= in the unit also fixes ownership on
# every start, but do it here too: on a host upgraded from the old root-only
# setup this directory already exists owned by root, with certificates in it.
# Recursive on purpose: on such a host the certificates sit several levels
# down in .local/share/caddy, and chowning only the top directory would leave
# the service unable to read or renew the store it inherited.
sudo mkdir -p "$CADDY_STATE_DIR"
sudo chown -R "${CADDY_USER}:${CADDY_GROUP}" "$CADDY_STATE_DIR"
sudo chmod 700 "$CADDY_STATE_DIR"
info "Certificate storage: ${CADDY_STATE_DIR} (owned by ${CADDY_USER}, mode 700)"

# ============================================================
# 4c. Let that user fetch tailnet certificates
# ============================================================
hr
# tailscaled only hands a TLS certificate to root, to the configured operator,
# or to the uid named here. Without this a non-root Caddy starts cleanly and
# then fails every TLS handshake, which is a confusing way to break.
if [[ -f "$TAILSCALED_DEFAULTS" ]] \
   && sudo grep -qE "^[[:space:]]*TS_PERMIT_CERT_UID=${CADDY_USER}[[:space:]]*$" "$TAILSCALED_DEFAULTS"; then
    info "TS_PERMIT_CERT_UID=${CADDY_USER} already set in ${TAILSCALED_DEFAULTS}"
else
    if [[ -f "$TAILSCALED_DEFAULTS" ]] && sudo grep -qE "^[[:space:]]*TS_PERMIT_CERT_UID=" "$TAILSCALED_DEFAULTS"; then
        # Someone has already permitted a different uid. Replacing it could
        # take certificates away from whatever that was, so stop and say so.
        die "${TAILSCALED_DEFAULTS} already sets TS_PERMIT_CERT_UID to something
         other than ${CADDY_USER}:
           $(sudo grep -E '^[[:space:]]*TS_PERMIT_CERT_UID=' "$TAILSCALED_DEFAULTS")
         Only one uid can be permitted. Decide which service should hold it,
         set it by hand, restart tailscaled, and re-run this script."
    fi
    info "Permitting ${CADDY_USER} to fetch tailnet certificates..."
    printf '\n# Added by caddy-ts install.sh: lets the unprivileged caddy user\n# fetch this node%s TLS certificate from tailscaled.\nTS_PERMIT_CERT_UID=%s\n' \
        "'s" "$CADDY_USER" | sudo tee -a "$TAILSCALED_DEFAULTS" > /dev/null
    info "TS_PERMIT_CERT_UID=${CADDY_USER} added to ${TAILSCALED_DEFAULTS}"
    info "Restarting tailscaled so it takes effect..."
    sudo systemctl restart tailscaled
    # tailscaled takes a moment to re-establish the tunnel; Caddy's first
    # certificate request fails if it asks before then.
    for _ in $(seq 1 30); do
        tailscale status &>/dev/null && break
        sleep 1
    done
    tailscale status &>/dev/null \
        || die "tailscaled did not come back after the restart. Check:
         sudo systemctl status tailscaled"
    info "tailscaled restarted and connected"
fi

# ============================================================
# 5. Config directory and initial Caddyfile
# ============================================================
hr
sudo mkdir -p "$CADDY_CONFIG_DIR"
# root writes it, the caddy group reads it, nobody else gets in. 750 rather
# than 755 because the Caddyfile lists every internal port on this host.
sudo chown "root:${CADDY_GROUP}" "$CADDY_CONFIG_DIR"
sudo chmod 750 "$CADDY_CONFIG_DIR"

mkdir -p "$SERVICES_DIR"
if [[ ! -f "$SERVICES_FILE" ]]; then
    cp "${SCRIPT_DIR}/services.toml" "$SERVICES_FILE"
    info "Starter services.toml copied to ${SERVICES_FILE}"
else
    info "services.toml already exists at ${SERVICES_FILE} — not overwriting"
fi

info "Generating initial Caddyfile..."
# The generator writes it root:caddy mode 640 itself, because it rewrites the
# file on every `regen.sh` and a mode set only here would be lost on the first
# one. This chown is for a file left behind by an older install.
sudo python3 "${SCRIPT_DIR}/gen-caddyfile.py" \
    --services "$SERVICES_FILE" \
    --output "$CADDYFILE"
sudo chown "root:${CADDY_GROUP}" "$CADDYFILE"
sudo chmod 640 "$CADDYFILE"
info "Caddyfile is root:${CADDY_GROUP} mode 640 — readable by the service, not by other users"

# ============================================================
# 6. Caddy systemd service
# ============================================================
hr
info "Installing Caddy systemd service..."
sudo tee "$CADDY_SERVICE_FILE" > /dev/null <<EOF
[Unit]
Description=Caddy reverse proxy
Documentation=https://caddyserver.com/docs/
After=network.target tailscaled.service
Wants=tailscaled.service

[Service]
# Unprivileged. This is a custom Caddy build with a third-party plugin, and it
# is the one process on the host that tailnet traffic reaches directly, so it
# does not run as root. Two things make that work:
#   - AmbientCapabilities below, for ports 80 and 443
#   - TS_PERMIT_CERT_UID=${CADDY_USER} in ${TAILSCALED_DEFAULTS}, without which
#     tailscaled refuses to hand it a certificate and every handshake fails
# install.sh sets both. Do not add one without the other.
User=${CADDY_USER}
Group=${CADDY_GROUP}

ExecStart=${CADDY_BIN} run --config ${CADDYFILE}
ExecReload=${CADDY_BIN} reload --config ${CADDYFILE} --force
Restart=on-failure
RestartSec=5s
TimeoutStopSec=10s
LimitNOFILE=1048576

# Certificate storage. StateDirectory= creates ${CADDY_STATE_DIR} owned by
# ${CADDY_USER} and keeps it writable under ProtectSystem= below; HOME points
# the Caddy data directory at it rather than at the working directory.
Environment=HOME=${CADDY_STATE_DIR}
StateDirectory=caddy
StateDirectoryMode=0700

# --- privileges -------------------------------------------------------
# The only capability it keeps: binding 80 and 443. Ambient rather than a file
# capability on the binary, so a rebuild cannot quietly drop it and so
# NoNewPrivileges= does not make it ineffective.
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
RestrictSUIDSGID=true

# --- filesystem -------------------------------------------------------
# ProtectSystem=full makes /usr, /boot and /etc read-only: it reads the
# Caddyfile and writes nothing outside StateDirectory. ProtectHome=true hides
# /home entirely, so a bug here cannot read ~/srv app data or the registry in
# ~/.config/caddy-ts.
ProtectSystem=full
ProtectHome=true
PrivateTmp=true
PrivateDevices=true

# --- kernel and namespaces --------------------------------------------
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectKernelLogs=true
ProtectControlGroups=true
ProtectClock=true
ProtectProc=invisible
LockPersonality=true
SystemCallArchitectures=native
# AF_UNIX is load-bearing: that is how it reaches tailscaled's local API for
# the certificate. AF_NETLINK is how Go resolves addresses.
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable caddy
sudo systemctl restart caddy

# Give it a moment to start
sleep 2
if sudo systemctl is-active --quiet caddy; then
    info "Caddy service is running as ${CADDY_USER}"
else
    warn "Caddy may not have started cleanly. Check: sudo journalctl -u caddy -n 50"
fi

# A TLS handshake, not just "is-active". Running unprivileged, the way this
# breaks is that the service starts cleanly and then cannot get a certificate,
# so every request fails at the handshake and nothing in `systemctl status`
# says why. Ask for one and see.
info "Checking the TLS handshake (the certificate comes from tailscaled)..."
_tls_err=""
for _ in $(seq 1 6); do
    _tls_err="$(curl -sS --max-time 10 -o /dev/null "https://${TS_HOSTNAME}/" 2>&1)" && break
    sleep 5
done
if [[ -z "$_tls_err" ]]; then
    info "HTTPS answers on https://${TS_HOSTNAME}/ — certificate in hand"
else
    warn "Caddy is up but the HTTPS request failed: ${_tls_err}"
    warn "If this is a certificate error, check that tailscaled is permitting"
    warn "the ${CADDY_USER} user to fetch one:"
    warn "  grep TS_PERMIT_CERT_UID ${TAILSCALED_DEFAULTS}"
    warn "  sudo systemctl restart tailscaled && sudo systemctl restart caddy"
    warn "  sudo journalctl -u caddy -n 50"
fi

# ============================================================
# 6b. Firewall (ufw)
# ============================================================
hr
if check ufw && sudo ufw status 2>/dev/null | grep -q "^Status: active"; then
    # A blanket "Anywhere on tailscale0 ALLOW IN" already covers 443 (and every
    # other port), so only add a narrow rule when no tailscale0 allow exists.
    if sudo ufw status | grep -qE "(Anywhere|443).* on tailscale0"; then
        info "ufw already allows inbound traffic on tailscale0 — no rule needed"
    else
        info "Allowing HTTPS in on tailscale0 only (not the public interface)..."
        sudo ufw allow in on tailscale0 to any port 443 proto tcp comment "caddy-ts HTTPS over tailnet"
        info "ufw rule added"
    fi
else
    info "ufw not active — skipping firewall rule"
fi

# ============================================================
# 7. nav on PATH
# ============================================================
hr
NAV_SRC="$(cd "${SCRIPT_DIR}/.." && pwd)/tools/nav.py"
NAV_LINK="${HOME}/.local/bin/nav"
if [[ -f "${NAV_SRC}" ]]; then
    chmod +x "${NAV_SRC}"
    mkdir -p "${HOME}/.local/bin"
    ln -sf "${NAV_SRC}" "${NAV_LINK}"
    info "nav linked: ${NAV_LINK} -> ${NAV_SRC}"
fi

# ============================================================
# 8. Summary
# ============================================================
hr
printf '\n'
printf '  %-20s %s\n' "Tailscale hostname:" "${TS_HOSTNAME}"
printf '  %-20s %s\n' "Caddyfile:"         "${CADDYFILE}"
printf '  %-20s %s\n' "Services config:"   "${SERVICES_FILE}"
printf '  %-20s %s\n' "Caddy runs as:"     "${CADDY_USER} (unprivileged)"
printf '\n'
info "Installation complete."
printf '\n'
printf 'Next steps:\n'
printf '  1. Add a service:   edit %s\n' "${SERVICES_FILE}"
printf '  2. Regenerate:      sudo python3 %s/gen-caddyfile.py --services %s --output %s --reload\n' "${SCRIPT_DIR}" "${SERVICES_FILE}" "${CADDYFILE}"
printf '\n'
printf 'Useful commands:\n'
printf '  sudo systemctl status caddy\n'
printf '  sudo journalctl -u caddy -f\n'
printf '  sudo cat %s\n' "${CADDYFILE}"
hr
