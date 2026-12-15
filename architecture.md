# Caddy + Tailscale + Podman homelab

A description of the system as built: how services are exposed, how they are
packaged, and the conventions that keep it predictable.

## Shape

```
tailnet  ──TLS──>  Caddy (user "caddy", :80/:443 + extra ports)
                      │  reverse_proxy to 127.0.0.1:<port>
                      v
                   rootless Podman containers, Quadlet-managed
                   systemd user units, bound to loopback only
```

One machine, one hostname: the node's own `*.ts.net` MagicDNS name. Nothing
listens on a public interface and no router ports are opened.

## Security model

- `*.ts.net` names resolve only for devices on the tailnet. No home IP in
  public DNS, no dynamic DNS.
- Certificates are publicly trusted, issued through Tailscale's integration.
  Caddy handles renewal.
- Machine and tailnet names appear in public certificate transparency logs. The
  names are public; access is not.
- Containers publish to `127.0.0.1` only, so Caddy is the sole way in.
- The credential that matters is the Tailscale account.
- **Nothing here runs as root.** Caddy is the one process tailnet traffic
  reaches directly, and it is a custom build with a third-party plugin, so it
  runs as an unprivileged `caddy` user with `CAP_NET_BIND_SERVICE` and nothing
  else. Apps are rootless Podman user units.
- **What is still shared.** Every app runs under your login user, through
  `keep-id` or as container-root, so a container escape lands as *you* and can
  reach `~/srv` and `~/.config`. A `caddy-ts` service user would separate that;
  it is not built yet.
- Images are pinned to a tag and an `@sha256:` digest, and source builds are
  checked against `source_sha256`, so an upgrade is something you choose rather
  than something that arrives.

## Layout

```
caddy-ts/
├── install.sh          one-shot, idempotent host setup
├── gen-caddyfile.py    services.toml -> /etc/caddy/Caddyfile
├── regen.sh            sudo wrapper: regenerate + reload
└── services.toml       example registry (the live one is in ~/.config)

apps/
├── deploy.sh           generic driver for every app
├── README.md           methodology and accumulated gotchas
└── <name>/
    ├── app.toml        declarative description of the app
    ├── <name>.container  Quadlet unit (plus companions)
    └── ...             optional config files, patch Dockerfiles, scripts

tools/                  operational scripts (setup, checks, backups)

~/.config/caddy-ts/services.toml        the live route registry
~/.config/containers/systemd/           installed Quadlet units
~/srv/<app>/{config,data,...}           per-app state on the host
```

## The proxy

`install.sh` verifies Tailscale is connected, installs Podman, installs Go,
**builds Caddy with `xcaddy --with github.com/tailscale/caddy-tailscale`** into
`/usr/local/bin/caddy`, creates the `caddy` system user, permits that user to
fetch tailnet certificates, writes an initial Caddyfile, installs a systemd
unit, and enables `loginctl linger` so user services survive logout.

### Running it unprivileged

The proxy is the piece most worth constraining: it is the only thing tailnet
traffic reaches directly, it is a build nobody else is running, and it carries a
third-party plugin. So it is `User=caddy`, and three things make that work:

- **`AmbientCapabilities=CAP_NET_BIND_SERVICE`** in the unit, for ports 80 and
  443. Ambient, not a file capability on the binary: `xcaddy` replaces the
  binary on every rebuild, which would drop a `setcap`, and `NoNewPrivileges=`
  in the same unit would make a file capability ineffective anyway.
  `CapabilityBoundingSet` is the same single capability, so that is all it can
  ever hold.
- **`TS_PERMIT_CERT_UID=caddy`** in `/etc/default/tailscaled`, with
  `tailscaled` restarted. Without it `tailscaled` refuses to hand a certificate
  to a uid that is not root, and this breaks in the confusing direction: the
  service starts cleanly and then fails every TLS handshake, with nothing in
  `systemctl status` to say why. Only one uid can be permitted at a time, so
  `install.sh` refuses to overwrite an existing value. It ends with an actual
  HTTPS request to the node rather than trusting `is-active`.
- **The Caddyfile has to be readable by that user.** `/etc/caddy` is
  `root:caddy` mode 750 and the Caddyfile is `root:caddy` mode 640, so the
  service reads its config and other local users cannot see which internal port
  backs which service. `gen-caddyfile.py` sets owner and mode on the temp file
  *before* the rename, so the live path is never briefly unreadable — the
  default from `mkstemp` is 0600 root:root, which the service cannot read at
  all. A host with no `caddy` group falls back to 644, for a Caddy still
  running as root.

`HOME=/var/lib/caddy` with `StateDirectory=caddy` keeps certificate storage in a
stable place rather than the working directory; systemd creates it owned by
`caddy`, mode 700. The rest of the unit is ordinary systemd sandboxing:
`ProtectSystem=full`, `ProtectHome=true` (so a bug in the proxy cannot read
`~/srv` or the registry in `~/.config/caddy-ts`), `PrivateTmp`,
`PrivateDevices`, the `Protect*` kernel options, and
`RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK` — `AF_UNIX` is
load-bearing, because that is how it reaches tailscaled's local API.

What is **not** constrained: the admin endpoint on `127.0.0.1:2019` has no
authentication, as Caddy ships it. It is loopback-only, so the exposure is to
local users, and it now reconfigures an unprivileged process rather than a root
one.

Certificates are requested explicitly per site block:

```
tls {
    get_certificate tailscale
}
```

### The route registry

`~/.config/caddy-ts/services.toml` is the single source of truth. Each entry:

| Key | Meaning |
|---|---|
| `port` | the loopback port the app listens on (required) |
| `strip` | with path routing, whether to strip the `/name` prefix before forwarding (default `true`) |
| `https_port` | give the app its own HTTPS port instead of a path prefix |
| `host_header` | rewrite the `Host` header sent upstream; `"upstream"` means the backend's own address |

### Two routing modes

**Path prefix** on 443 — `https://host/name/` — is the default and keeps
everything under one hostname and one port.

**Own HTTPS port** — `https://host:8443/` — is for apps that cannot live under a
sub-path. This turns out to be the majority. Any app whose HTML references
assets absolutely (`src="/assets/app.js"`) with no `<base>` tag will request
them from the root, miss the prefix, and get the 404 handler. Check for a
documented base-path or URL-base setting; if there isn't one, give it a port and
stop fighting it.

`strip` exists because apps split three ways: some want the prefix removed, some
are configured to serve under the prefix themselves and need it kept, and some
need a base-path setting **and** stripping together. Getting the combination
wrong usually shows as a blank page with 404s on asset requests.

### What the generator produces

Beyond the proxy directives:

- A `/name` → `/name/` redirect per path-routed service. Without it, the
  bare path falls through to the catch-all. Inside a `handle` block this must be
  written `redir * /name/` — a bare `redir /name/` parses as a path matcher with
  no destination and fails to adapt.
- A generated HTML index at `/` listing every service, with client-side
  `no-cors` probes as status dots.
- An unconditional 404 catch-all. Without it, Caddy answers an empty 200 for
  unmatched paths, which reads as a live-but-broken service.

Writes are atomic and validated: render to a temp file, run `caddy validate`, and
only then move it into place and reload. A generated file that fails validation
aborts with the error and leaves the live config untouched.

## Packaging an app

An app is described entirely by `apps/<name>/app.toml` plus one or more Quadlet
unit files. `deploy.sh <name> [<name>...]` does the rest.

| Key | Purpose |
|---|---|
| `app_name` | unit name, container name, and `~/srv/<name>` |
| `image_source` | `registry` (pull a published image), `source` (download a tarball and build it), or `local` (build this app's own Dockerfile, beside its app.toml) |
| `image`, `image_tag` | image to pull, or tag to build |
| `extra_images` | companion images for a multi-container app |
| `source_tarball` | upstream source when no usable image exists |
| `source_sha256` | sha256 of that tarball, checked before anything is built |
| `patch_dockerfile` | build a layer on top of upstream to patch its bugs |
| `route_name` | path segment; empty means internal-only, no Caddy route |
| `backend_port` | loopback port, used for the route and the readiness check |
| `https_port` | give it its own port instead of a path prefix |
| `strip_prefix` | prefix handling for path routing |
| `host_header` | `upstream` for apps that validate the `Host` header |
| `secrets_env` | env var names to fill with generated secrets, mode 600, once |
| `config_files` | files to copy into the app's config directory |
| `extra_dirs` | host directories the unit bind-mounts that nothing else creates |
| `start_timeout` | how long to wait for it to come up |
| `direct_ports` | host ports the app serves itself, unproxied, for protocols Caddy cannot carry |
| `direct_bind` | `"tailscale4"` to publish those ports on the node's tailnet address instead of `0.0.0.0` |

`app.toml` is read as data, not sourced: a helper parses it, rejects unknown
keys, and emits shell-quoted assignments. The list-valued keys (`extra_images`,
`secrets_env`, `config_files`, `extra_dirs`, `direct_ports`) are TOML arrays and
become bash arrays, so a value containing a space stays one value.

### Apps that are not behind Caddy

Caddy reverse-proxies HTTP. An app whose protocol is not HTTP — a game server, a
chat protocol, anything speaking raw TCP — cannot be routed through it, because
this build has no `layer4` plugin. Such an app still belongs here for everything
else caddy-ts does: units, secrets, directories, `check`, `deploy`, `doctor`.

`direct_ports` names the host ports it serves itself:

```toml
route_name = "oscar"          # its HTTP half, proxied as usual
backend_port = 8081
direct_ports = [5190, 9898]   # its protocol ports, dialed directly
```

Per-port, not per-app, because an app can need both at once. A port named here
is exempt from the loopback-only rule and is never proxied; every other port
stays loopback-only and the rule still applies to it.

What confines these ports is the firewall, not Caddy. `install.sh` allows all
inbound traffic on `tailscale0` and ufw denies inbound elsewhere, so a port
published on `0.0.0.0` is reachable from the tailnet and nowhere else. No
per-port rule is needed. The corollary is that **ufw being active is the whole
boundary** for these apps, so `deploy.sh` warns when it cannot confirm that, and
`nav check` reports each direct port as an `info` line rather than passing it
silently. Before trusting a new direct port, confirm from another device that
the tailnet address answers and the LAN address does not.

`direct_bind = "tailscale4"` takes the firewall out of that sentence. The port
is then published on this node's own tailnet address rather than `0.0.0.0`, so
it is not on the LAN even with ufw stopped. The address identifies the machine
and cannot be committed, so the unit in the repo keeps `0.0.0.0` and `deploy.sh`
substitutes the real address into the copy it installs under
`~/.config/containers/systemd/`. Two costs, which is why it is opt-in per app:

- **IPv4 only.** A client reaching the node over the tailnet's IPv6 address
  stops finding these ports. For protocols whose clients are IPv4 anyway — AIM
  and TOC, for instance — that costs nothing.
- **The installed unit names an address.** If the node leaves and rejoins the
  tailnet with a different address, the container fails to start with "cannot
  assign requested address" until it is redeployed. A deploy re-reads the
  address every time; a reboot does not.

What a run does:

1. Pull the image, or download the source and build it — optionally through a
   patch layer that fixes upstream bugs without forking.
2. Generate any declared secrets, once, outside the project tree, mode 600.
3. Install every `.network`, `.volume` and `.container` file in the app
   directory, networks first.
4. `daemon-reload`, restart `<APP_NAME>.service`, and wait for it.
5. Add or repair its `services.toml` entry.
6. Reload Caddy **once** at the end of the whole run, so a multi-app deploy
   asks for sudo a single time.

Two properties worth preserving: every app is validated before anything is
deployed, so a typo in the second app cannot leave the first half-installed; and
existing `services.toml` entries are rewritten from `app.toml` on every run, so
a live route cannot silently drift from the app's own definition.

### Patching upstream rather than forking

When an app has usable code but broken behaviour, build the upstream image, then
build a thin layer on top that replaces the offending files. The patch lives in
the app directory next to `app.toml`, upstream stays pristine and re-downloadable,
and an upgrade is one rebuild away.

## Conventions

- **Rootless Podman throughout.** Containers are systemd *user* units; nothing
  runs as a system service except Caddy.
- **Publish to `127.0.0.1` only.** Caddy is the only listener on a routable
  address.
- **Ownership.** Rootless subuid mapping means container UIDs do not match host
  UIDs. Either `UserNS=keep-id:uid=1000,gid=1000` to make the container see your
  own UID, or — for images that start as root and drop privileges themselves —
  run as container-root, which rootless Podman maps to your host user. Both keep
  files on the host owned by you. Mismatches surface as `EACCES` or
  `PermissionError` on a mounted path.
- **`:Z` on volumes** for SELinux relabelling.
- **State under `~/srv/<app>/`**, never in the project tree. `config/` and
  `data/` are created automatically; anything else must be declared.
- **Secrets never live in units.** Prefer a file read at runtime over an
  environment variable, so the value stays out of `podman inspect`.
- **Images are pinned to a tag and an `@sha256:` digest.** A tag can be
  repointed at a different build; a digest cannot. `nav check` treats a missing
  or `:latest` tag as an error and a missing digest as a warning, and reports
  two units of one app that name different builds as an error — a worker running
  code the app has already migrated past is the failure that catches. A
  `localhost/` image is built here and has no registry digest; `source_sha256`
  pins that one instead.
- **Containers are hardened where the image allows it.** `NoNewPrivileges=true`
  on everything: nothing in a container should need to *gain* privilege, and
  giving it up (`gosu`, `su-exec`) still works with it set. `DropCapability=ALL`
  except where the entrypoint starts as root and drops privileges itself, which
  needs `CHOWN`, `SETUID`, `SETGID` and `DAC_OVERRIDE` — the database and cache
  images are the examples here. `ReadOnly=true` with `ReadOnlyTmpfs=true` where
  the app writes only to its volumes, which in practice means a static binary.
  `nav check` reports each of these when it is missing.

## Gotchas

**An app behind a reverse proxy may not know it is behind one.** Two symptoms:

- *Host header validation.* Some apps compare `Host` against their own server
  name and reject anything else, which rejects every request arriving through
  the proxy. Rewriting `Host` to the backend address fixes it without disabling
  CSRF or clickjacking protection — and incidentally makes the app immune to DNS
  rebinding, since it then only ever sees localhost.
- *Scheme-building redirects.* An app that builds an absolute redirect needs to
  know the external scheme, which it learns from `X-Forwarded-Proto`. Frameworks
  only honour that header from a trusted proxy. Under rootless Podman the
  connection does **not** arrive from `127.0.0.1` — it arrives from the
  user-mode networking address inside the namespace — so the app's trusted-proxy
  setting has to name that address, or it will emit `http://` URLs for an
  HTTPS-only port and the browser gets a 400. This only appears once something
  triggers a redirect, such as enabling authentication.

**Containers that share another container's network namespace** (`Network=
container:<name>`) are a useful pattern — routing an app's traffic through a
tunnel, for instance — and have sharp edges:

- Only the namespace **owner** can publish ports, so every dependent's port must
  be declared on the owner's unit.
- Use `After=` + `BindsTo=` + `PartOf=` on each dependent. `BindsTo` stops them
  if the owner stops, `PartOf` restarts them when it restarts. Re-creating the
  owner destroys the namespace, and a container still attached to a dead
  namespace keeps running with no network rather than failing visibly.
- Add `Wants=` on the owner for the dependents, otherwise starting the owner
  alone leaves them stopped — their dependencies only point one way.
- **A reboot will deadlock the group** unless the owner's unit removes its
  dependents first (`ExecStartPre=-/usr/bin/podman rm -f -i <dependent>`). A
  dependent holds a reference to the owner, `podman run --replace` refuses to
  remove a container that still has dependents, and a hard reboot never runs the
  dependents' cleanup — so their containers survive in storage, the owner can
  never start, and they can never start without it.
- **A published port proves nothing about the app.** The namespace owner binds
  it as soon as *it* is up, so a readiness check on the port alone will report
  success over a crash-looping container. Check that the unit is active too.

**`After=network-online.target` does nothing in a user unit.** That target
belongs to the system manager, and a user unit cannot reliably order against it.
A unit that genuinely needs working DNS or connectivity at startup needs its own
`ExecStartPre` gate that polls for readiness and fails if it never arrives.

**Prefer failing and retrying over staying up broken.** A container that catches
its own fatal error and keeps running will sit there dead until somebody
notices. Letting it exit, with `Restart=on-failure`, makes it self-healing — and
where dependents are bound to it, they stop with it, so there is no window in
which they run without whatever the owner provides.

**Errexit is suspended inside a function called as `f x || handler`.** A failed
command in the middle of such a function does not abort it; the function runs on
and can report success. Failures there have to be caught by hand.

## Operating it

```bash
bash apps/deploy.sh                     # list available apps
bash apps/deploy.sh <name> [<name>...]  # deploy or update
bash apps/deploy.sh <name> --rebuild    # re-pull or rebuild first
bash apps/deploy.sh <name> --no-build   # refresh config and unit only
sudo bash caddy-ts/regen.sh             # regenerate the Caddyfile and reload

systemctl --user status <name>.service
journalctl --user -u <name>.service -n 40
```

Adding a service by hand means editing `~/.config/caddy-ts/services.toml` and
running `regen.sh`; `deploy.sh` does both as part of a deploy.

## Out of scope

- Multi-user or multi-tenant setups
- TLS between Caddy and backends (loopback only)
- Exposing anything outside the tailnet
- Sharing services with people who are not on it
