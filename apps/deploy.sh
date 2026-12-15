#!/usr/bin/env bash
# deploy.sh — deploy containerised apps into the caddy-ts stack.
#
#   bash deploy.sh <app> [<app>...]        # deploy one or more apps
#   bash deploy.sh <app> --rebuild         # re-fetch source / re-pull image
#   bash deploy.sh <app> --no-build        # refresh config + unit only, restart
#   bash deploy.sh                         # list available apps
#
# Each app is described entirely by <app>/app.toml. Two kinds of app:
#
#   IMAGE_SOURCE=registry   upstream publishes an official image; we pull it.
#   IMAGE_SOURCE=source     no usable image; download source and build it
#                           (optionally through a PATCH_DOCKERFILE layer).
#
# With several apps, the Caddy reload happens once at the end, so you are asked
# for sudo a single time.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CADDY_TS_DIR="$(cd "${SCRIPT_DIR}/../caddy-ts" && pwd)"
SERVICES_FILE="${HOME}/.config/caddy-ts/services.toml"
UNIT_DIR="${HOME}/.config/containers/systemd"

info() { printf '\033[0;32m[INFO]\033[0m  %s\n' "$*"; }
warn() { printf '\033[0;33m[WARN]\033[0m  %s\n' "$*"; }
die()  { printf '\033[0;31m[ERROR]\033[0m %s\n' "$*" >&2; exit 1; }
hr()   { printf '\033[2m%s\033[0m\n' "──────────────────────────────────────────────"; }

list_apps() {
    for d in "${SCRIPT_DIR}"/*/; do
        [[ -f "${d}app.toml" ]] || continue
        local n; n="$(basename "$d")"
        printf '  %-12s %s\n' "$n" "$(grep -m1 '^# ' "${d}app.toml" | sed 's/^# //')"
    done
}

[[ $EUID -eq 0 ]] && die "Run as your normal user, not root. Sudo is used only for Caddy."
command -v podman >/dev/null || die "podman not found."

# ---- parse arguments: app names plus at most one mode flag ----
APPS=(); MODE="full"
for arg in "$@"; do
    case "$arg" in
        --rebuild)  MODE="rebuild" ;;
        --no-build) MODE="nobuild" ;;
        -*) die "Unknown option: $arg" ;;
        *)  APPS+=("$arg") ;;
    esac
done

if [[ ${#APPS[@]} -eq 0 ]]; then
    echo "Usage: bash deploy.sh <app> [<app>...] [--rebuild|--no-build]"
    echo "Available apps:"
    list_apps
    exit 1
fi

# Validate every app up front, so a typo in the second one does not leave the
# first half-deployed.
for app in "${APPS[@]}"; do
    [[ -f "${SCRIPT_DIR}/${app}/app.toml" ]] || {
        echo "No such app: ${app}" >&2; echo "Available:" >&2; list_apps >&2; exit 1; }
done

ROUTES_CHANGED=false

deploy_one() {
    local app="$1"
    local APP_DIR="${SCRIPT_DIR}/${app}"

    # Defaults, then the app's own settings.
    local APP_NAME IMAGE_SOURCE IMAGE IMAGE_TAG ROUTE_NAME BACKEND_PORT
    local STRIP_PREFIX SOURCE_TARBALL SOURCE_SHA256 PATCH_DOCKERFILE HTTPS_PORT
    local HOST_HEADER DIRECT_BIND
    local -a EXTRA_IMAGES=() SECRETS_ENV=() CONFIG_FILES=() EXTRA_DIRS=()
    local -a DIRECT_PORTS=()
    IMAGE_SOURCE="source"; ROUTE_NAME=""; STRIP_PREFIX="true"; HTTPS_PORT=""
    PATCH_DOCKERFILE=""; IMAGE=""; IMAGE_TAG=""
    HOST_HEADER=""; SOURCE_SHA256=""; DIRECT_BIND=""
    # Read the config as data rather than sourcing it. `source app.conf` let a
    # config file run arbitrary commands during a deploy; the reader below parses
    # TOML, rejects unknown keys, and emits shell-quoted assignments only.
    local _conf
    _conf="$(python3 -I "${SCRIPT_DIR}/read-app-toml.py" "${APP_DIR}/app.toml")" \
        || die "${app}/app.toml could not be read (see above)"
    eval "$_conf"

    [[ -n "${APP_NAME:-}" ]]     || die "${app}/app.toml: APP_NAME is required"
    [[ -n "${BACKEND_PORT:-}" ]] || die "${app}/app.toml: BACKEND_PORT is required"

    local SRV_DIR="${HOME}/srv/${APP_NAME}"
    local CFG_DIR="${SRV_DIR}/config"
    mkdir -p "${SRV_DIR}" "${CFG_DIR}" "${SRV_DIR}/data" "$UNIT_DIR"
    # Any other host directory the unit bind-mounts. Podman does not create a
    # missing source path, it fails with "statfs ...: no such file or
    # directory", so a volume this script does not know about has to be
    # declared here. Paths are relative to ~/srv, or absolute.
    for d in "${EXTRA_DIRS[@]}"; do
        case "$d" in
            /*) mkdir -p "$d" ;;
            *)  mkdir -p "${HOME}/srv/${d}" ;;
        esac
    done

    hr; info "=== ${APP_NAME} ==="

    # ---------------- image ----------------
    if [[ "$IMAGE_SOURCE" == "registry" ]]; then
        [[ -n "$IMAGE" ]] || die "${app}/app.toml: IMAGE is required with IMAGE_SOURCE=registry"
        # EXTRA_IMAGES lets a multi-container app declare its companions.
        local -a ALL_IMAGES=("$IMAGE" "${EXTRA_IMAGES[@]}")
        for img in "${ALL_IMAGES[@]}"; do
            if [[ "$MODE" == "nobuild" ]]; then
                info "Skipping pull (--no-build): ${img}"
            elif [[ "$MODE" == "rebuild" ]] || ! podman image exists "$img"; then
                info "Pulling ${img}..."
                podman pull "$img"
            else
                info "Image present: ${img}"
            fi
        done
    elif [[ "$IMAGE_SOURCE" == "local" ]]; then
        # The app's own build context. For something this repo writes itself
        # there is no upstream tarball to fetch and nothing to patch, so the
        # Dockerfile lives beside app.toml and is built in place.
        [[ -n "$IMAGE_TAG" ]] \
            || die "${app}/app.toml: IMAGE_TAG is required with IMAGE_SOURCE=local"
        [[ -f "${APP_DIR}/Dockerfile" ]] \
            || die "${app}/Dockerfile not found; IMAGE_SOURCE=local builds from the app's own directory"
        if [[ "$MODE" != "nobuild" ]]; then
            info "Building ${IMAGE_TAG} from ${app}/..."
            podman build -t "$IMAGE_TAG" -f "${APP_DIR}/Dockerfile" "$APP_DIR"
        else
            info "Skipping build (--no-build)"
        fi
    elif [[ "$IMAGE_SOURCE" == "source" ]]; then
        [[ -n "${SOURCE_TARBALL:-}" ]] || die "${app}/app.toml: SOURCE_TARBALL is required"
        [[ -n "$IMAGE_TAG" ]] || die "${app}/app.toml: IMAGE_TAG is required"
        local SRC_DIR="${SRV_DIR}/src" DL_DIR="${SRV_DIR}/dl"
        mkdir -p "$DL_DIR"
        if [[ "$MODE" != "nobuild" ]]; then
            # Upstream source is untrusted: own directory, never executed from
            # here; only podman build reads it, with the path passed in.
            info "Downloading source..."
            curl -fsSL -o "${DL_DIR}/src.tar.gz" "$SOURCE_TARBALL"
            # What arrives over the wire decides what gets built and run, so
            # check it against a pinned hash when the app declares one. Without
            # one, print what we got so it can be pinned after a build that
            # worked: trust it once, then pin it.
            local _got
            _got="$(sha256sum "${DL_DIR}/src.tar.gz" | cut -d' ' -f1)"
            if [[ -n "$SOURCE_SHA256" ]]; then
                if [[ "$_got" != "$SOURCE_SHA256" ]]; then
                    rm -f "${DL_DIR}/src.tar.gz"
                    die "${app}: source tarball does not match source_sha256.
         expected ${SOURCE_SHA256}
         got      ${_got}
         Nothing was built. Either the download was tampered with, or upstream
         re-cut the archive: check the release before changing the hash."
                fi
                info "Source checksum matches source_sha256"
            else
                warn "${app}/app.toml has no source_sha256, so the source is"
                warn "taken on trust. Once this build works, pin it with:"
                warn "  source_sha256 = \"${_got}\""
            fi
            rm -rf "$SRC_DIR"; mkdir -p "$SRC_DIR"
            tar -xzf "${DL_DIR}/src.tar.gz" -C "$SRC_DIR" --strip-components=1
            [[ -f "${SRC_DIR}/Dockerfile" ]] \
                || die "No Dockerfile in the source. Add one, or set IMAGE_SOURCE=registry."
            if [[ -n "$PATCH_DOCKERFILE" ]]; then
                local BASE_TAG="${IMAGE_TAG%%:*}:upstream"
                info "Building upstream ${BASE_TAG}..."
                podman build -t "$BASE_TAG" -f "${SRC_DIR}/Dockerfile" "$SRC_DIR"
                info "Applying patch layer ${PATCH_DOCKERFILE}..."
                podman build -t "$IMAGE_TAG" \
                    --build-arg "BASE_IMAGE=localhost/${BASE_TAG}" \
                    -f "${APP_DIR}/${PATCH_DOCKERFILE}" "${APP_DIR}"
            else
                info "Building ${IMAGE_TAG}..."
                podman build -t "$IMAGE_TAG" -f "${SRC_DIR}/Dockerfile" "$SRC_DIR"
            fi
        else
            info "Skipping fetch/build (--no-build)"
        fi
    else
        die "${app}/app.toml: IMAGE_SOURCE must be registry, local or source (got '${IMAGE_SOURCE}')"
    fi

    # ---------------- generated secrets ----------------
    # Random values for any declared env vars that do not have one yet. Kept
    # outside the project tree, mode 600, and never regenerated once set.
    if [[ ${#SECRETS_ENV[@]} -gt 0 ]]; then
        local SECRETS_FILE="${CFG_DIR}/secrets.env"
        touch "$SECRETS_FILE"; chmod 600 "$SECRETS_FILE"
        for var in "${SECRETS_ENV[@]}"; do
            if grep -q "^${var}=" "$SECRETS_FILE"; then
                info "Secret ${var} already set"
            else
                printf '%s=%s\n' "$var" "$(openssl rand -hex 32)" >> "$SECRETS_FILE"
                info "Secret ${var} generated -> ${SECRETS_FILE}"
            fi
        done
    fi

    # ---------------- config overrides ----------------
    for f in "${CONFIG_FILES[@]}"; do
        cp "${APP_DIR}/${f}" "${CFG_DIR}/${f}"
        info "Config installed: ${CFG_DIR}/${f}"
    done

    # ---------------- quadlet units ----------------
    # Some apps are several containers plus a private network. Install every
    # quadlet file in the app directory, not just <app>.container. Networks
    # must land first so the generator can resolve them.
    #
    # direct_bind narrows the direct ports from 0.0.0.0 to this node's own
    # tailnet address, so ufw stops being the only thing keeping them off the
    # LAN. The address cannot live in the repo (it identifies the machine), so
    # the unit files keep 0.0.0.0 and the copy installed under
    # ~/.config/containers/systemd gets the real one substituted in.
    local BIND_ADDR=""
    case "$DIRECT_BIND" in
        "") ;;
        tailscale4)
            [[ ${#DIRECT_PORTS[@]} -gt 0 ]] \
                || die "${app}/app.toml: direct_bind is set but direct_ports is empty"
            BIND_ADDR="$(tailscale ip -4 2>/dev/null | head -n1)"
            # 100.64.0.0/10 is the range Tailscale assigns. Anything else means
            # we asked the wrong thing, and binding to it would either fail or
            # publish the port somewhere unintended.
            [[ "$BIND_ADDR" =~ ^100\.(6[4-9]|[7-9][0-9]|1[0-1][0-9]|12[0-7])\. ]] \
                || die "${app}: direct_bind=tailscale4 needs this node's tailnet
         address, but 'tailscale ip -4' gave '${BIND_ADDR:-nothing}'.
         Check: tailscale status"
            info "direct_bind=tailscale4: publishing ${DIRECT_PORTS[*]} on ${BIND_ADDR} only"
            ;;
        *) die "${app}/app.toml: direct_bind must be \"tailscale4\" or absent, not \"${DIRECT_BIND}\"" ;;
    esac

    local installed=0
    for ext in network volume container; do
        for f in "${APP_DIR}"/*."${ext}"; do
            [[ -e "$f" ]] || continue
            local base dest
            base="$(basename "$f")"
            dest="${UNIT_DIR}/${base}"
            cp "$f" "$dest"
            if [[ -n "$BIND_ADDR" ]]; then
                local dp
                for dp in "${DIRECT_PORTS[@]}"; do
                    sed -i -E "s|^(PublishPort=)0\.0\.0\.0:(${dp}:)|\1${BIND_ADDR}:\2|" "$dest"
                done
            fi
            info "Unit installed: ${base}"
            installed=$((installed + 1))
        done
    done
    [[ $installed -gt 0 ]] || die "${APP_DIR} has no .container/.network/.volume files"

    # <app>.container is the one whose service we wait on; companions are
    # pulled in by its own Wants=/After= lines.
    [[ -f "${APP_DIR}/${APP_NAME}.container" ]] \
        || die "${APP_DIR} must contain ${APP_NAME}.container (the primary service)"

    loginctl enable-linger "$USER" >/dev/null 2>&1 || true
    systemctl --user daemon-reload
    # deploy_one is called as "deploy_one x || FAILED+=(x)", which suspends
    # errexit for the whole function, so a failed restart has to be caught by
    # hand or the run carries on and reports success.
    if ! systemctl --user restart "${APP_NAME}.service"; then
        warn "${APP_NAME}.service failed to start."
        warn "Check: journalctl --user -u ${APP_NAME}.service -n 40"
        return 1
    fi

    # A port named in direct_ports is served by the app itself, on the tailnet,
    # so it is not on loopback for us to look for. Match the port on any
    # address in that case; everything else stays loopback-only.
    local want="127.0.0.1:${BACKEND_PORT}" where="127.0.0.1:${BACKEND_PORT}"
    local pd
    for pd in "${DIRECT_PORTS[@]}"; do
        if [[ "$pd" == "$BACKEND_PORT" ]]; then
            want=":${BACKEND_PORT}"; where="port ${BACKEND_PORT} (direct)"
            break
        fi
    done

    info "Waiting for ${APP_NAME}.service on ${where}..."
    local up=false
    for i in $(seq 1 "${START_TIMEOUT:-90}"); do
        # The port alone proves nothing. A container that shares another
        # container's network namespace does not own its published port: the
        # namespace owner binds it whether or not this app is running, so
        # rootlessport answers on 8080 while qBittorrent is crash-looping.
        # The unit has to be active as well.
        if systemctl --user is-active --quiet "${APP_NAME}.service" \
           && ss -tln 2>/dev/null | grep -q "${want}"; then
            up=true; break
        fi
        sleep 1
    done
    if ! $up; then
        warn "${APP_NAME} did not come up (unit is $(systemctl --user is-active "${APP_NAME}.service" 2>/dev/null || true), port ${BACKEND_PORT})."
        warn "Check: journalctl --user -u ${APP_NAME}.service -n 40"
        return 1
    fi
    info "${APP_NAME}.service active and answering on ${where}"

    # ---------------- direct ports ----------------
    # Nothing to configure: install.sh's rule already allows every port on
    # tailscale0, and ufw denies inbound everywhere else. That rule is the whole
    # boundary for these ports, so say so loudly when it is not in force.
    if [[ ${#DIRECT_PORTS[@]} -gt 0 ]]; then
        # Not `ufw status`: that needs root, and a deploy must never prompt for
        # a password. Both signals below are readable as a normal user.
        if ! { [[ "$(systemctl is-active ufw 2>/dev/null)" == "active" ]] \
               && grep -qi '^ENABLED=yes' /etc/ufw/ufw.conf 2>/dev/null; }; then
            if [[ -n "$BIND_ADDR" ]]; then
                # Bound to the tailnet address, so ufw is no longer the only
                # thing standing between these ports and the LAN.
                warn "${APP_NAME} serves ports ${DIRECT_PORTS[*]} itself and ufw is not"
                warn "active or could not be read, but direct_bind has them on"
                warn "${BIND_ADDR} only, so they are still not on the LAN."
            else
                warn "${APP_NAME} serves ports ${DIRECT_PORTS[*]} itself, but ufw is"
                warn "not active or could not be read. Those ports are then reachable"
                warn "from every network this machine is on, not just the tailnet."
                warn "Check: sudo ufw status verbose"
                warn "To stop depending on ufw alone, set direct_bind = \"tailscale4\""
                warn "in ${app}/app.toml and redeploy."
            fi
        elif [[ -n "$BIND_ADDR" ]]; then
            info "Ports ${DIRECT_PORTS[*]} served directly on ${BIND_ADDR}, behind ufw too."
        else
            info "Ports ${DIRECT_PORTS[*]} served directly, tailnet-only via ufw."
        fi
    fi

    # ---------------- caddy route ----------------
    if [[ -z "$ROUTE_NAME" ]]; then
        info "No ROUTE_NAME: internal-only, not exposed through Caddy."
        return 0
    fi
    if grep -q "^\[services\.${ROUTE_NAME}\]" "$SERVICES_FILE" 2>/dev/null; then
        # The entry exists, but app.toml may have changed since. Rewrite its
        # port and strip values in place so the live route cannot silently
        # drift from the app's own definition.
        python3 - "$SERVICES_FILE" "$ROUTE_NAME" "$BACKEND_PORT" "$STRIP_PREFIX" "$HTTPS_PORT" "$HOST_HEADER" <<'PYFIX'
import re, sys
path, name, port, strip, https_port, host_header = sys.argv[1:7]
src = open(path).read()
pat = re.compile(r'(\[services\.' + re.escape(name) + r'\]\n)((?:[a-z_]+ = .*\n)*)')
m = pat.search(src)
if m:
    if https_port:
        body = "port = %s\nhttps_port = %s\n" % (port, https_port)
    else:
        body = "port = %s\nstrip = %s\n" % (port, strip)
    # Without this the repair would drop host_header on every redeploy, and the
    # app would start answering "Unauthorized" through Caddy again.
    if host_header:
        body += 'host_header = "%s"\n' % host_header
    if m.group(2) != body:
        open(path, 'w').write(src[:m.start(2)] + body + src[m.end(2):])
        print("  services.toml: [services.%s] updated -> port=%s strip=%s" % (name, port, strip))
PYFIX
        info "services.toml entry for ${ROUTE_NAME} checked against app.toml"
    else
        if [[ -n "$HTTPS_PORT" ]]; then
            info "Adding [services.${ROUTE_NAME}] -> ${BACKEND_PORT} on its own port ${HTTPS_PORT}"
            cat >> "$SERVICES_FILE" <<ENTRY

[services.${ROUTE_NAME}]
port = ${BACKEND_PORT}
https_port = ${HTTPS_PORT}${HOST_HEADER:+
host_header = \"${HOST_HEADER}\"}
ENTRY
        else
            info "Adding [services.${ROUTE_NAME}] -> ${BACKEND_PORT} (strip=${STRIP_PREFIX})"
            cat >> "$SERVICES_FILE" <<ENTRY

[services.${ROUTE_NAME}]
port = ${BACKEND_PORT}
strip = ${STRIP_PREFIX}${HOST_HEADER:+
host_header = \"${HOST_HEADER}\"}
ENTRY
        fi
    fi
    # Always reload for a routed app, not only when the entry is new. If a
    # previous run added the entry but failed at the sudo step, the entry would
    # already exist and the route would never reach the live Caddyfile.
    ROUTES_CHANGED=true
}

FAILED=()
for app in "${APPS[@]}"; do
    deploy_one "$app" || FAILED+=("$app")
done

# ---------------- one Caddy reload for the whole run ----------------
hr
if $ROUTES_CHANGED; then
    info "Applying Caddy routes (needs sudo)..."
    sudo bash "${CADDY_TS_DIR}/regen.sh"
else
    info "No Caddy route changes; skipping reload."
fi

hr
HOSTNAME_TS=$(tailscale status --json | python3 -c "import json,sys; print(json.load(sys.stdin)['Self']['DNSName'].rstrip('.'))" 2>/dev/null || echo "<tailscale-host>")
for app in "${APPS[@]}"; do
    # One source of truth: the same reader, not a second grep-based parser that
    # could disagree with it.
    # Clear first: this eval runs in the top-level shell, so without the unset a
    # key absent from one app.toml would silently inherit the previous app's value.
    unset ROUTE_NAME BACKEND_PORT HTTPS_PORT DIRECT_PORTS
    declare -a DIRECT_PORTS=()
    eval "$(python3 -I "${SCRIPT_DIR}/read-app-toml.py" "${SCRIPT_DIR}/${app}/app.toml")"
    rn="${ROUTE_NAME:-}"; bp="${BACKEND_PORT:-}"; hp="${HTTPS_PORT:-}"
    if [[ -n "$hp" ]]; then
        printf '  %-10s https://%s:%s/\n' "$app" "$HOSTNAME_TS" "$hp"
    elif [[ -n "$rn" ]]; then
        printf '  %-10s https://%s/%s/\n' "$app" "$HOSTNAME_TS" "$rn"
    elif [[ ${#DIRECT_PORTS[@]} -eq 0 ]]; then
        printf '  %-10s internal only, 127.0.0.1:%s\n' "$app" "$bp"
    fi
    # Not proxied and not loopback: print what a client actually dials.
    for dp in "${DIRECT_PORTS[@]}"; do
        printf '  %-10s %s:%s (direct, not proxied)\n' "$app" "$HOSTNAME_TS" "$dp"
    done
done

if [[ ${#FAILED[@]} -gt 0 ]]; then
    echo
    die "Failed to start: ${FAILED[*]}"
fi
echo
info "Done."
