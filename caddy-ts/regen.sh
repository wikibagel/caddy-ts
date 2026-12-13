#!/usr/bin/env bash
# Regenerate /etc/caddy/Caddyfile from services.toml and reload Caddy.
# Run with: sudo bash regen.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REAL_HOME="$(getent passwd "${SUDO_USER:-$USER}" | cut -d: -f6)"
SERVICES_FILE="${REAL_HOME}/.config/caddy-ts/services.toml"
CADDYFILE="/etc/caddy/Caddyfile"

python3 "${SCRIPT_DIR}/gen-caddyfile.py" \
    --services "${SERVICES_FILE}" \
    --output "${CADDYFILE}" \
    --reload

echo ""
echo "Caddyfile:"
cat "${CADDYFILE}"
