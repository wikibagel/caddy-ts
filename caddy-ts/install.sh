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
#   5. Sets cap_net_bind_service on the binary (belt-and-braces; the service runs as root)
#   6. Creates /etc/caddy/ and an initial Caddyfile
#   7. Installs and starts the caddy systemd service
#   8. Enables loginctl linger so your Podman user services survive logout
#   9. Links tools/nav.py as ~/.local/bin/nav

set -euo pipefail

# --- config ---
CADDY_BIN="/usr/local/bin/caddy"
CADDY_CONFIG_DIR="/etc/caddy"
CADDYFILE="${CADDY_CONFIG_DIR}/Caddyfile"
SERVICES_DIR="${HOME}/.config/caddy-ts"
SERVICES_FILE="${SERVICES_DIR}/services.toml"
CADDY_SERVICE_FILE="/etc/systemd/system/caddy.service"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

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

# Allow the binary to bind ports 80/443 even if run as a non-root user.
# NOTE: the systemd unit below has no User= line, so Caddy runs as ROOT.
# Do NOT add User=caddy without also setting TS_PERMIT_CERT_UID=caddy in
# /etc/default/tailscaled — running as root is what lets Caddy fetch the
# TLS cert from tailscaled. Adding User= alone breaks HTTPS immediately.
sudo setcap cap_net_bind_service=+ep "$CADDY_BIN"
info "setcap applied to the binary (service itself runs as root — see note above)"

# ============================================================
# 5. Config directory and initial Caddyfile
# ============================================================
hr
sudo mkdir -p "$CADDY_CONFIG_DIR"
sudo chmod 755 "$CADDY_CONFIG_DIR"

mkdir -p "$SERVICES_DIR"
if [[ ! -f "$SERVICES_FILE" ]]; then
    cp "${SCRIPT_DIR}/services.toml" "$SERVICES_FILE"
    info "Starter services.toml copied to ${SERVICES_FILE}"
else
    info "services.toml already exists at ${SERVICES_FILE} — not overwriting"
fi

info "Generating initial Caddyfile..."
sudo python3 "${SCRIPT_DIR}/gen-caddyfile.py" \
    --services "$SERVICES_FILE" \
    --output "$CADDYFILE"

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
ExecStart=/usr/local/bin/caddy run --config /etc/caddy/Caddyfile
ExecReload=/usr/local/bin/caddy reload --config /etc/caddy/Caddyfile
Restart=on-failure
RestartSec=5s
LimitNOFILE=1048576
Environment=HOME=/var/lib/caddy
StateDirectory=caddy

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable caddy
sudo systemctl restart caddy

# Give it a moment to start
sleep 2
if sudo systemctl is-active --quiet caddy; then
    info "Caddy service is running"
else
    warn "Caddy may not have started cleanly. Check: sudo journalctl -u caddy -n 50"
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
