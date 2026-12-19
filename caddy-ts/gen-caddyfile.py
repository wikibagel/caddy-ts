#!/usr/bin/env python3
"""
gen-caddyfile.py — generate /etc/caddy/Caddyfile from services.toml.

Reads a simple TOML service registry and the live Tailscale hostname,
then renders a Caddyfile with one virtual host per service.

Usage:
    sudo python3 gen-caddyfile.py \
        --services ~/.config/caddy-ts/services.toml \
        --output /etc/caddy/Caddyfile \
        [--reload]
"""
import argparse
import grp
import json
import os
import subprocess
import sys
import tempfile

# The unprivileged account the caddy service runs as (see install.sh). The
# Caddyfile is written root:<this group>, mode 640: root writes it, the service
# reads it, and no other local user can see which ports back which service.
# If the group does not exist the file falls back to world-readable 644, which
# is what a host still running Caddy as root needs.
CADDY_GROUP = "caddy"


def parse_services_toml(path):
    """Return {name: {"port": int, "strip": bool}} from services.toml.

    Two accepted forms:

        [services]
        myapp = 8080            # shorthand: strip the /myapp prefix (default)

        [services.otherapp]
        port = 8180
        strip = false           # forward /otherapp/... to the backend unchanged

    strip=true  (default) sends /myapp/foo to the backend as /foo. Use it for
                apps that expect to live at the web root.
    strip=false sends /otherapp/foo to the backend as /otherapp/foo. Use it for apps
                that already serve themselves under that same path prefix.
    """
    import tomllib  # Python 3.11+
    with open(path, "rb") as f:
        data = tomllib.load(f)

    services = {}
    for name, value in data.get("services", {}).items():
        if isinstance(value, dict):
            if "port" not in value:
                print(f"ERROR: service '{name}' has no 'port' key.", file=sys.stderr)
                sys.exit(1)
            port = value["port"]
            strip = value.get("strip", True)
            https_port = value.get("https_port")
            host_header = value.get("host_header")
            unknown = set(value) - {"port", "strip", "https_port", "host_header"}
            if unknown:
                print(f"ERROR: service '{name}' has unknown key(s): "
                      f"{', '.join(sorted(unknown))}", file=sys.stderr)
                sys.exit(1)
        else:
            port, strip, https_port, host_header = value, True, None, None

        try:
            port = int(port)
        except (TypeError, ValueError):
            print(f"ERROR: service '{name}' port is not a number: {port!r}",
                  file=sys.stderr)
            sys.exit(1)
        if not 1 <= port <= 65535:
            print(f"ERROR: service '{name}' port out of range: {port}", file=sys.stderr)
            sys.exit(1)
        if not isinstance(strip, bool):
            print(f"ERROR: service '{name}' strip must be true or false, "
                  f"got {strip!r}", file=sys.stderr)
            sys.exit(1)

        if https_port is not None:
            try:
                https_port = int(https_port)
            except (TypeError, ValueError):
                print(f"ERROR: service '{name}' https_port is not a number: "
                      f"{https_port!r}", file=sys.stderr)
                sys.exit(1)
            if not 1024 <= https_port <= 65535:
                print(f"ERROR: service '{name}' https_port must be 1024-65535, "
                      f"got {https_port}", file=sys.stderr)
                sys.exit(1)
            if https_port in (80, 443):
                print(f"ERROR: service '{name}' https_port cannot be 80 or 443 "
                      f"(those serve the path-routed services).", file=sys.stderr)
                sys.exit(1)

        # Some apps check the Host header against their own server name and
        # reject anything else (qBittorrent answers "Unauthorized"). Setting
        # host_header rewrites what the backend sees. "upstream" uses the
        # address Caddy is proxying to; any other value is sent verbatim.
        if host_header is not None:
            if not isinstance(host_header, str) or not host_header:
                print(f"ERROR: service '{name}' host_header must be a non-empty "
                      f"string, got {host_header!r}", file=sys.stderr)
                sys.exit(1)
            if any(c in host_header for c in '{}"\\\n'):
                # Braces would be read as a Caddy placeholder and quotes would
                # break out of the directive, so only "upstream" may expand.
                if host_header != "upstream":
                    print(f"ERROR: service '{name}' host_header may not contain "
                          f"braces, quotes or backslashes: {host_header!r}",
                          file=sys.stderr)
                    sys.exit(1)

        services[name] = {"port": port, "strip": strip, "https_port": https_port,
                          "host_header": host_header}

    # Two services on one backend port is almost always a mistake.
    seen = {}
    for name, cfg in sorted(services.items()):
        if cfg["port"] in seen:
            print(f"ERROR: services '{seen[cfg['port']]}' and '{name}' both use "
                  f"port {cfg['port']}.", file=sys.stderr)
            sys.exit(1)
        seen[cfg["port"]] = name

    # A dedicated HTTPS port must not collide with another service's HTTPS
    # port, nor with any backend Caddy proxies to.
    https_seen = {}
    for name, cfg in sorted(services.items()):
        hp = cfg["https_port"]
        if hp is None:
            continue
        if hp in https_seen:
            print(f"ERROR: services '{https_seen[hp]}' and '{name}' both use "
                  f"https_port {hp}.", file=sys.stderr)
            sys.exit(1)
        if hp in seen:
            print(f"ERROR: service '{name}' https_port {hp} collides with the "
                  f"backend port of '{seen[hp]}'.", file=sys.stderr)
            sys.exit(1)
        https_seen[hp] = name

    return services


def get_tailscale_hostname():
    """Return the machine's Tailscale FQDN (e.g. machine.tailnet-name.ts.net)."""
    try:
        result = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True, text=True, check=True,
        )
        data = json.loads(result.stdout)
        return data["Self"]["DNSName"].rstrip(".")
    except FileNotFoundError:
        print("ERROR: tailscale command not found.", file=sys.stderr)
        sys.exit(1)
    except (KeyError, json.JSONDecodeError) as e:
        print(f"ERROR: Could not parse Tailscale status: {e}", file=sys.stderr)
        sys.exit(1)
    except subprocess.CalledProcessError as e:
        print(f"ERROR: tailscale status failed: {e}", file=sys.stderr)
        sys.exit(1)


def render_index(hostname, path_services, port_services):
    """Return an HTML index of every service, served at /.

    Kept deliberately plain: it is generated into the Caddyfile as a literal
    response, so there is no file to keep in sync and no extra service to run.
    The status dot is a client-side probe; Caddy cannot check backends itself.
    """
    rows = []
    for name in sorted(path_services):
        rows.append((name, f"/{name}/", f"localhost:{path_services[name]['port']}"))
    for name in sorted(port_services):
        cfg = port_services[name]
        rows.append((name, f"https://{hostname}:{cfg['https_port']}/",
                     f"localhost:{cfg['port']}  (own port)"))

    if rows:
        items = "\n".join(
            '      <li><a href="{href}" data-probe="{href}">'
            '<span class="dot"></span><span class="n">{name}</span>'
            '<span class="u">{sub}</span></a></li>'.format(href=h, name=n, sub=u)
            for n, h, u in rows
        )
    else:
        items = '      <li class="empty">No services defined yet.</li>'

    # No backticks anywhere: the whole document is embedded in a Caddyfile
    # backtick-quoted string.
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{host}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font: 16px/1.5 system-ui, sans-serif; margin: 0; padding: 2rem 1rem;
         display: flex; justify-content: center; }}
  main {{ width: 100%; max-width: 30rem; }}
  h1 {{ font-size: 1rem; font-weight: 600; opacity: .6; margin: 0 0 1.25rem;
       word-break: break-all; }}
  ul {{ list-style: none; margin: 0; padding: 0; }}
  li + li {{ margin-top: .5rem; }}
  a {{ display: flex; align-items: center; gap: .75rem; padding: .85rem 1rem;
      border: 1px solid color-mix(in srgb, currentColor 18%, transparent);
      border-radius: .6rem; text-decoration: none; color: inherit; }}
  a:hover {{ border-color: color-mix(in srgb, currentColor 40%, transparent); }}
  .n {{ font-weight: 600; }}
  .u {{ margin-left: auto; font-size: .8rem; opacity: .5; }}
  .dot {{ width: .5rem; height: .5rem; border-radius: 50%; flex: none;
         background: color-mix(in srgb, currentColor 30%, transparent); }}
  .dot.up {{ background: #2ea043; }}
  .dot.down {{ background: #cf4b3a; }}
  .empty {{ opacity: .5; }}
</style>
</head>
<body>
<main>
  <h1>{host}</h1>
  <ul>
{items}
  </ul>
</main>
<script>
  // Opaque no-cors probe: it resolves if something answered, rejects if not.
  for (const a of document.querySelectorAll("a[data-probe]")) {{
    const dot = a.querySelector(".dot");
    fetch(a.dataset.probe, {{ mode: "no-cors", cache: "no-store" }})
      .then(function () {{ dot.className = "dot up"; }})
      .catch(function () {{ dot.className = "dot down"; }});
  }}
</script>
</body>
</html>""".format(host=hostname, items=items)


def proxy_lines(cfg, indent):
    """reverse_proxy directive for one service, with an optional Host rewrite."""
    target = f"localhost:{cfg['port']}"
    hh = cfg.get("host_header")
    if not hh:
        return [f"{indent}reverse_proxy {target}"]
    value = "{upstream_hostport}" if hh == "upstream" else hh
    return [
        f"{indent}reverse_proxy {target} {{",
        f"{indent}    header_up Host {value}",
        f"{indent}}}",
    ]


def render_caddyfile(hostname, services):
    """Return a Caddyfile string for the given hostname and services dict.

    All services are served under a single virtual host at the Tailscale
    hostname, routed by path prefix:
        https://hostname/servicename/*  →  localhost:port

    The strip_prefix rewrite removes /servicename before forwarding so the
    backend sees requests at / rather than /servicename/.
    """
    lines = [
        "# Generated by gen-caddyfile.py — do not edit manually.",
        "# Edit ~/.config/caddy-ts/services.toml then re-run this script.",
        "",
        f"{hostname} {{",
        f"    tls {{",
        f"        get_certificate tailscale",
        f"    }}",
        "",
    ]

    # Services with their own HTTPS port get a separate site block and are not
    # part of the path-routed host. Apps whose assets use absolute URLs (no
    # base-path support) can only work this way.
    path_services = {k: v for k, v in services.items() if v["https_port"] is None}
    port_services = {k: v for k, v in services.items() if v["https_port"] is not None}
    services = path_services

    if not services:
        lines += [
            "    # No services defined yet.",
            "    # Add entries to services.toml, e.g.:",
            "    #   myapp = 8080",
            "    # Then re-run this script.",
            f"    # Result: https://{hostname}/myapp/  →  localhost:8080",
            "",
        ]
    else:
        for name in sorted(services):
            port = services[name]["port"]
            # /name (no trailing slash) would otherwise fall through to the
            # catch-all 404, which is a confusing way to greet someone who
            # typed the URL by hand.
            lines += [
                f"    handle /{name} {{",
                f"        redir * /{name}/",
                f"    }}",
                "",
            ]
            lines += [f"    handle /{name}/* {{"]
            if services[name]["strip"]:
                lines += [f"        uri strip_prefix /{name}"]
            else:
                lines += [f"        # strip = false: backend serves under /{name} itself"]
            lines += proxy_lines(services[name], "        ")
            lines += [
                f"    }}",
                "",
            ]
    # Catch-all for every undefined path, including when no services exist.
    # Without it Caddy answers an empty 200 for anything unmatched, which looks
    # like a live-but-broken service instead of "nothing is here".
    index_html = render_index(hostname, path_services, port_services)
    lines += [
        "    handle / {",
        '        header Content-Type "text/html; charset=utf-8"',
        "        respond `" + index_html + "` 200",
        "    }",
        "",
        "    handle {",
        "        respond 404",
        "    }",
    ]

    lines += ["}", ""]

    for name in sorted(port_services):
        cfg = port_services[name]
        lines += [
            "",
            f"# {name}: served on its own port because it does not support a",
            f"# URL base path (its assets use absolute paths from the root).",
            f"{hostname}:{cfg['https_port']} {{",
            "    tls {",
            "        get_certificate tailscale",
            "    }",
            "",
        ]
        lines += proxy_lines(cfg, "    ")
        lines += [
            "}",
            "",
        ]

    return "\n".join(lines) + "\n"


def validate_caddyfile(path):
    """Run 'caddy validate' on a candidate file. Returns (ok, message)."""
    try:
        result = subprocess.run(
            ["caddy", "validate", "--config", path, "--adapter", "caddyfile"],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        return True, "caddy binary not found; skipping validation"
    if result.returncode == 0:
        return True, "valid"
    err = (result.stderr or result.stdout).strip().splitlines()
    return False, "\n".join(err[-4:]) if err else "unknown validation error"


def caddy_gid():
    """GID of the group the caddy service runs under, or None if there is none."""
    try:
        return grp.getgrnam(CADDY_GROUP).gr_gid
    except KeyError:
        return None


def write_atomic(path, content):
    """Write content to path atomically, but only if Caddy accepts it.

    The candidate is validated BEFORE it replaces the live file. Without this
    a syntax error is written to /etc/caddy/Caddyfile and only discovered when
    the reload fails, leaving a broken file on disk that the next restart
    would pick up.

    Ownership and mode are set on the temp file, before the rename, so the
    live path is never briefly unreadable by the service. mkstemp makes the
    file 0600 root:root, which an unprivileged Caddy cannot read at all — the
    service would start and then fail to load its config.
    """
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".Caddyfile.tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        gid = caddy_gid()
        if gid is not None:
            try:
                os.chown(tmp_path, 0, gid)
                os.chmod(tmp_path, 0o640)
            except PermissionError:
                # Not run as root. Leave the mode alone rather than write a
                # file the service cannot read; install.sh fixes it.
                print(f"WARNING: cannot set {CADDY_GROUP} ownership on "
                      f"{path} (not running as root).", file=sys.stderr)
        else:
            # No caddy group on this host, so Caddy is still running as root.
            os.chmod(tmp_path, 0o644)
        ok, msg = validate_caddyfile(tmp_path)
        if not ok:
            print("ERROR: generated Caddyfile is invalid; live config left "
                  "untouched.", file=sys.stderr)
            print(msg, file=sys.stderr)
            os.unlink(tmp_path)
            sys.exit(1)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def main():
    parser = argparse.ArgumentParser(
        description="Generate Caddyfile from services.toml and live Tailscale hostname."
    )
    parser.add_argument(
        "--services", required=True,
        help="Path to services.toml (e.g. ~/.config/caddy-ts/services.toml)",
    )
    parser.add_argument(
        "--output", required=True,
        help="Destination Caddyfile path (e.g. /etc/caddy/Caddyfile)",
    )
    parser.add_argument(
        "--reload", action="store_true",
        help="Run 'systemctl reload caddy' after writing",
    )
    args = parser.parse_args()

    services_path = os.path.expanduser(args.services)
    if not os.path.exists(services_path):
        print(f"ERROR: services file not found: {services_path}", file=sys.stderr)
        sys.exit(1)

    services = parse_services_toml(services_path)
    hostname = get_tailscale_hostname()
    caddyfile = render_caddyfile(hostname, services)

    write_atomic(args.output, caddyfile)

    print(f"Caddyfile written  : {args.output}")
    print(f"Tailscale hostname : {hostname}")
    print(f"Services defined   : {sorted(services.keys()) or '(none)'}")

    if services:
        print()
        print("Reachable at:")
        for name in sorted(services):
            cfg = services[name]
            if cfg["https_port"]:
                print(f"  https://{hostname}:{cfg['https_port']}/  "
                      f"→  localhost:{cfg['port']}  (own port)")
            else:
                note = "" if cfg["strip"] else "  (prefix kept)"
                print(f"  https://{hostname}/{name}/  →  localhost:{cfg['port']}{note}")

    if args.reload:
        is_active = subprocess.run(
            ["systemctl", "is-active", "--quiet", "caddy"]
        ).returncode == 0
        if is_active:
            subprocess.run(["systemctl", "reload", "caddy"], check=True)
            print("\nCaddy reloaded.")
        else:
            subprocess.run(["systemctl", "start", "caddy"], check=True)
            print("\nCaddy started.")


if __name__ == "__main__":
    main()
