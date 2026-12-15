# caddy-ts

**Self-host apps on your tailnet from a TOML file: one deploy script turns it into a rootless container, a systemd service and an HTTPS route. Nothing is public, there is no daemon, and an agent can do the packaging.**

caddy-ts is the glue between four things you may already trust: Tailscale, Caddy, rootless Podman and systemd. It adds almost no software of its own: a declaration per app (`app.toml` and a Quadlet unit), one deploy script, and a generator that writes the Caddyfile and a roster page. Think Docker Compose, Traefik and a Tailscale sidecar collapsed into plain files.
Most apps are reached over HTTPS through Caddy; one whose protocol Caddy cannot
carry declares `direct_ports` and serves those itself, still tailnet-only.

**[The apps](APPS.md)** — three worked examples ship with the repo:

- **[zimi](apps/zimi/)** — a searchable offline library of Kiwix ZIM files
  (Wikipedia and the like), and the single-container example to copy when
  packaging your own app.
- **[pixelfed](apps/pixelfed/)** — federated photo sharing, and the
  multi-container example: a web app, queue worker, scheduler, database and
  cache on a private network, from one `app.toml`.
- **[open-oscar-server](apps/open-oscar-server/)** — an AIM/ICQ server for
  vintage chat clients, and the example for an app Caddy cannot fully proxy:
  its protocol ports are served directly, its web API routed as usual. As
  packaged, accounts are created deliberately with a `curl` to its management
  API rather than by anyone who signs on, and the vintage ICQ protocols (v2–v5,
  which are UDP) are off; ICQ clients that speak OSCAR still work.

The first two deploy as they are; the third needs one file written by hand
first. Anything else you package stays on your own machine by design.

The rest of this page is the technical detail: how the pieces fit, how to set up
the host, and how to package an app of your own.

What sets it apart:

- **Tailnet-only by construction.** Caddy gets real certificates from Tailscale, and every container publishes to `127.0.0.1`. There is no public listener to misconfigure.
- **No daemon, no root process.** Rootless Podman runs each app as a systemd user service, and Caddy runs as an unprivileged `caddy` user with one capability: binding 80 and 443. No socket is handed to anything.
- **Declarative and repeatable.** The app and its route are plain files you can read and version. Deploying pulls or builds the image, installs the unit, waits until the port answers, then reloads Caddy once.
- **Packaged by an agent, then learned by you.** `AGENTS.md` lets Claude Code, Codex or any agent write the unit and deploy. `nav` lints the files and `nav doctor` turns platform errors into plain hints. Teaching mode narrates the work, so after a few apps you can do it without the agent.
- **Few pieces, built-ins first.** systemd supervises, Quadlet defines containers, Caddy proxies. The only code is shell and one Python generator, with no extra daemon, database or dashboard.

`architecture.md` describes how it works and the conventions it assumes. Read it before changing anything structural.

## If it were built from the usual parts

| caddy-ts | The usual pieces |
|---|---|
| `app.toml` plus Quadlet unit | A `docker-compose.yml` service |
| `deploy.sh` (pull, secrets, install, wait until ready, route) | `docker compose up -d` plus your own glue scripts |
| `services.toml`, generated into a Caddyfile | Traefik or caddy-docker-proxy, discovering containers by labels |
| Caddy with Tailscale certificates, running unprivileged | A Tailscale sidecar per service, or TSDProxy |
| Rootless Podman and systemd user units | The Docker daemon, run as root, with restart policies |
| `nav pack` (drafts the files from a `podman run` or compose file) | Hand-converting a compose file, or running `podlet` yourself |
| `nav check` (lints the unit and `app.toml` before deploy) | Finding out from a failed start, or a `hadolint`-style linter plus your own notes |
| `nav doctor` (plain-language hints from the journal) | Reading `journalctl` and searching the error text |
| `AGENTS.md` and teaching mode | A runbook you follow by hand |

## Where caddy-ts is stronger

- **No daemon socket:** label-based proxies read the Docker socket, which gives the proxy root-equivalent reach. Here nothing touches a socket, and the proxy is not root either.
- **One hostname:** one machine name and one proxy, instead of a sidecar or tailnet node per service.
- **Real lifecycle:** systemd supervises each app, and `deploy.sh` waits until the unit is active and its port answers before it reloads Caddy.
- **Declarations are plain files:** the route and the app are TOML you can read and version, not labels buried in a compose file.
- **Guardrails before deploy:** `nav check` lints the unit against the checklist and `nav deploy` refuses to continue on errors, so mistakes like a public port or a missing bind-mount folder are caught before anything starts.
- **Errors in plain language:** `nav doctor` matches the journal against known platform failures and says what to check. Every failure you fix can become a new rule, so the tool gets better as you use it.
- **An agent can do the packaging, and teach it:** `AGENTS.md` gives any agent the steps and rules, and teaching mode narrates them until you no longer need it.

The tradeoff is that nothing is discovered automatically. Every app goes through a deploy step, and that is what makes it repeatable. `nav doctor` only knows the failures that have been added to it.

## Getting started

Prerequisites: a Debian/Ubuntu-based distro with systemd and sudo, Tailscale
installed and connected (`tailscale status` works), and HTTPS enabled for your
tailnet — Tailscale admin console, DNS page, "Enable HTTPS".

Built and tested on **Linux Mint 22.3** (Ubuntu 24.04 "noble" base) with Podman
4.9.3. Older releases are not recommended, and the reason is concrete rather
than cautious: every app here is a Quadlet unit, and Quadlet arrived in **Podman
4.4**. `install.sh` installs Podman from the distro's own repositories, so the
distro decides which version you get. Ubuntu 22.04 and anything derived from it,
Mint 21.x included, ship Podman 3.4.4 — no Quadlet generator at all, so no unit
would ever be read and no app would start. Confirm with `podman --version`
before you begin; 4.4 or newer is the floor.

**1. Install the host side.** Run as your normal user, not root. It verifies
Tailscale, installs Podman and Go, builds Caddy with the Tailscale plugin,
creates the unprivileged `caddy` user it runs as, permits that user to fetch
tailnet certificates, and starts it. Idempotent, so it is safe to re-run.

It touches two things outside this project: it adds `TS_PERMIT_CERT_UID=caddy`
to `/etc/default/tailscaled` and restarts `tailscaled`, which briefly drops the
tailnet connection. If something else on the host already holds
`TS_PERMIT_CERT_UID`, it stops and says so rather than taking it away.

```bash
bash caddy-ts/install.sh
```

**2. Create the route registry.**

```bash
mkdir -p ~/.config/caddy-ts
cp caddy-ts/services.toml ~/.config/caddy-ts/
```

**3. Deploy an app.** The included example, [zimi](apps/zimi/), can be deployed as is. This pulls its image, installs its Quadlet unit, starts it, waits until it answers, registers its route and reloads Caddy (it asks for sudo once, for Caddy):

```bash
bash apps/deploy.sh zimi
```

Zimi is now at `https://<machine>.<tailnet>.ts.net:8444/`, and
`https://<machine>.<tailnet>.ts.net/` serves a generated index of everything
registered. The script prints the exact address when it finishes.

On first run, zimi asks for a one-time setup key to claim the admin account.
Find it with `journalctl --user -u zimi.service | grep "SETUP KEY"`, or in the
setup-key file under `~/srv/zimi/config/`. The key stops working once setup is
done.

To package your own app, see [Packaging an app](#packaging-an-app).

### Routing something you already run

For a service that is already listening on a loopback port, skip `deploy.sh` and add the route by hand. Edit `~/.config/caddy-ts/services.toml`, then regenerate:

```bash
sudo bash caddy-ts/regen.sh
```

The route entry decides where the app lives. Compare a sub-path route with zimi's, which has its own port:

| | Sub-path | Own port (zimi) |
|---|---|---|
| Route entry | `[services.myapp]`<br>`port = 8080`<br>`strip = true` | `[services.zimi]`<br>`port = 8899`<br>`https_port = 8444` |
| Address | `https://<machine>.<tailnet>.ts.net/myapp/` | `https://<machine>.<tailnet>.ts.net:8444/` |
| Use when | the app works under a path prefix | the app's HTML references assets from the root, which is most apps |

Two ports appear in an entry:

- `port` is the loopback port the app listens on. It is in every entry, and visitors never see it.
- `https_port` is the public port Caddy opens for the app. Leave it out and the app is served under a sub-path on the main address. Set it and the app lives at the root of its own port, with no path prefix.

Why that matters: with `strip = true`, Caddy removes the `/myapp` prefix, so the app believes it lives at `/`. Its pages still link to `/static/logo.png`, which the browser resolves against the host root, where no route exists, and it 404s. Apps with relative links, or a base-path setting, work fine under a prefix. Apps without them need a root of their own.

An `https_port` gives them one. The main address's root belongs to the index page and is shared by every sub-path app, but each port is a separate root, so apps on their own ports never compete for `/`. Each needs a distinct `https_port`, and `strip` does not apply to them.

## Packaging an app

`apps/deploy.sh` builds or pulls an image, installs Quadlet units, waits for the
app to come up, registers its route, and reloads Caddy — once per run, however
many apps you pass it.

`nav` ([navigator](#navigator)) packages and debugs apps from one command: `nav pack` drafts the files, `nav check` lints them, `nav deploy` ships them and `nav doctor` explains a failure. If you delegate packaging to an agent ([`AGENTS.md`](AGENTS.md) has its instructions), its teaching mode lets you learn `nav` as it works, until you can do it on your own.

[By hand](#writing-the-files-by-hand), create `apps/<name>/app.toml` and `apps/<name>/<name>.container`, then:

```bash
nav check <name>               # lint the files first
bash apps/deploy.sh <name>     # or: nav deploy <name>, which checks first
bash apps/deploy.sh            # with no arguments, lists available apps
```

> **What `deploy.sh` actually does**
>
> It doesn't run `podman run`. It prepares everything, and systemd creates the container:
>
> 1. **Get the image.** It pulls a published image (`image_source = "registry"`), downloads a source tarball and builds it (`"source"`, which needs a Dockerfile in the source), or builds the app's own Dockerfile from `apps/<name>/` (`"local"`, for an app written here rather than fetched).
> 2. **Install the Quadlet unit.** It copies your `.container` file into `~/.config/containers/systemd/` and runs `systemctl --user daemon-reload`. Quadlet turns that file into a systemd service.
> 3. **Start it.** `systemctl --user restart <name>.service` makes systemd create and run the container from that unit. Podman only does so because the unit tells it to.
> 4. **Wait and route.** It waits until the unit is active and the port answers, then registers the route and reloads Caddy.
>
> So the unit file is the real definition of the container, and `deploy.sh` is the driver that gets the image, installs the unit and starts the service. That's also why containers survive reboots and get restarted by systemd, with no Docker daemon involved.

`apps/zimi/` is included as a worked example, and it can be deployed as is:

```bash
bash apps/deploy.sh zimi
```

[Zimi](https://github.com/epheterson/Zimi) is a server that makes Kiwix ZIM files (offline copies of Wikipedia and other sites) searchable and browsable in a web UI. It uses a published image, is routed to its own HTTPS port, and runs under `UserNS=keep-id` so bind-mounted data stays owned by you. It also works as a template for your own app: copy the `apps/zimi/` folder, rename it and `zimi.container` after your app, and edit the values inside `app.toml` and the unit.

Note its `extra_dirs`. Podman will not create a missing bind-mount source — it
fails with `statfs ...: no such file or directory` — and `deploy.sh` only makes
`config/` and `data/` by itself. Any other host directory a unit mounts has to
be declared, or the app works on your machine and fails on a clean one.

`apps/pixelfed/` is the second worked example, for an app that is **more than
one container**: a web app, a queue worker, a scheduler, a database and a cache
on a private podman network, all installed from one `app.toml`. Only the web
container publishes a port; the rest are reachable by container name on the
network and nothing else. It also shows the two things `deploy.sh` cannot do for
you — a key that must be a specific format, and one password that has to appear
under two names — handled in a `config/instance.env` created once by hand rather
than through `config_files`, which is re-copied on every run. Read
[`apps/pixelfed/README.md`](apps/pixelfed/README.md) before deploying it: the
one-time setup is a prerequisite, and the unit asserts it so a missing file
fails fast instead of crash-looping.

`apps/open-oscar-server/` is the third, for an app that **Caddy cannot fully
proxy**. Caddy reverse-proxies HTTP; this one speaks OSCAR and TOC, raw TCP
protocols, and there is no `layer4` plugin in this build. Those ports are named
in `direct_ports` and served by the app itself, while its web API is routed as
usual — per-port, because it needs both at once. What confines the direct ports
is ufw's `tailscale0` rule rather than Caddy, so they are reachable from the
tailnet and nowhere else; `nav check` reports each one instead of letting it
pass silently. It is also the first app built from source rather than pulled,
which is what `image_source = "source"` and `Pull=never` are for. See
[`apps/open-oscar-server/README.md`](apps/open-oscar-server/README.md) and
[Apps that are not behind Caddy](architecture.md#apps-that-are-not-behind-caddy).

### Writing the files by hand

Each app is two files in `apps/<name>/`. Copy `apps/zimi/` and edit it.

**`app.toml`** says what the app is and how it is routed:

```toml
app_name = "myapp"                          # unit, container and ~/srv/<name> name
image_source = "registry"                   # or "source" (tarball), "local" (build apps/<name>/)
image = "docker.io/me/myapp:1.2.3"
route_name = "myapp"
backend_port = 8080                         # the port the app listens on
https_port = 8445                           # its own HTTPS port; omit for a sub-path
extra_dirs = ["myapp/media"]                # host folders the unit mounts, besides config/ and data/
start_timeout = 120
```

All keys are listed in [`architecture.md`](architecture.md); a key that isn't known is an error.

**`<name>.container`** is the Quadlet unit, the container's real definition. It has `[Unit]`, `[Container]`, `[Service]` and `[Install]` sections; `apps/zimi/zimi.container` shows each, and the checklist below covers what to get right.

Where the information usually comes from:

| You need | Look in |
|---|---|
| Image name, a version tag and its digest | The project's README or its registry page (Docker Hub, ghcr.io). Pin both: `name:tag@sha256:...`, from `podman image inspect <image> --format '{{.Digest}}'` after pulling it. |
| Listening port | The Dockerfile's `EXPOSE`, the README, or `ports:` in a compose file |
| Volumes | The Dockerfile's `VOLUME`, `volumes:` in a compose file, or the README's notes on data |
| Environment variables | `environment:` in a compose file, `.env.example`, or the README. Names like `PASSWORD`, `KEY` and `TOKEN` are secrets. |
| Which user it runs as | The Dockerfile's `USER`. A non-root user usually means `UserNS=keep-id`. |
| Sub-path support | The app's docs or `--help`. If it has none, give it an `https_port`. |
| No image at all | The source repo's Dockerfile, with `image_source = "source"` |
| No upstream project at all | A Dockerfile beside `app.toml`, with `image_source = "local"` |

Run `nav check <name>` when both files exist, and it tells you what's wrong before anything starts. Teaching mode covers all of this too: ask an agent to walk you through it, and it says where it found each value and why it went where it did, as part of the [navigator](#navigator) workflow.

### Unit file checklist

Whoever writes the `.container` file, a person or an agent, check these before deploying:

- `PublishPort=127.0.0.1:<port>:<port>`, never a bare port
- `Image=` pinned to a tag *and* an `@sha256:` digest, and the same digest in every unit of a multi-container app
- No secrets in `Environment=` lines; declare them in `secrets_env` and read them from a file at runtime
- Volumes under `%h/srv/<name>/` with `:Z`, and any extra host directory listed in `extra_dirs`
- Files on the host stay yours: `UserNS=keep-id:uid=...,gid=...`, or run as container-root
- `NoNewPrivileges=true` always, `DropCapability=ALL` unless the entrypoint starts as root and drops privileges itself, and `ReadOnly=true` with `ReadOnlyTmpfs=true` where the app writes only to its volumes
- `Restart=on-failure`, and a generous `TimeoutStartSec` for a slow first boot
- No `After=network-online.target`; it does nothing in a user unit
- Behind the proxy: set a base path, the `Host` header handling and the trusted proxy where the app needs them (see Gotchas in `architecture.md`)

### Resources on writing Quadlet units

- [podman-systemd.unit(5)](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html): the file types, search paths and how units are generated
- [podman-container.unit(5)](https://docs.podman.io/en/latest/markdown/podman-container.unit.5.html): every `[Container]` option, with its `podman run` equivalent
- [podlet](https://github.com/containers/podlet): generates Quadlet files from `podman run` commands and compose files, a useful first draft
- [Deep Dive: How To Install Podman and Setup Quadlets (Rootless Guide)](https://www.youtube.com/watch?v=3lHFxnh2rJg): a video walkthrough of rootless Podman with Quadlets

The `app.toml` keys and what a run does are documented in
`architecture.md` under "Packaging an app".

## The index page

The root of your host, `https://<machine>.<tailnet>.ts.net/`, serves a generated page listing every registered app, each with a status dot. It's built from `services.toml` each time the Caddyfile is regenerated, so a new app appears without any extra step.

The dot comes from a check your browser runs against each app: green means something answered. It doesn't confirm the app is healthy. The page is deliberately plain, and `render_index()` in `caddy-ts/gen-caddyfile.py` is where to extend it.

## Navigator

`nav`, navigator (`tools/nav.py`), wraps the packaging and debugging steps. It needs only Python; `pack` also needs [podlet](https://github.com/containers/podlet).

`install.sh` links it to `~/.local/bin/nav`. On a machine that's already installed, run `chmod +x tools/nav.py && ln -sf "$PWD/tools/nav.py" ~/.local/bin/nav` from the repo.

```bash
nav pack myapp --run "podman run -p 8080:8080 docker.io/me/myapp" --https-port 8445
nav check myapp     # lint the unit and app.toml against the checklist
nav deploy myapp    # check, then apps/deploy.sh
nav status myapp    # unit state, port, recent log lines
nav doctor myapp    # plain-language hints for a failing app
```

`pack` drafts `apps/myapp/` from a `podman run` command or compose file. `doctor` matches the journal against known failures and says what to check; with nothing matched it shows the last log lines. Add a row to `RULES` in the script for each new platform failure you meet.

### Doctor

`nav doctor <name>` reads the unit's last 200 journal lines and checks them against the `RULES` table in `tools/nav.py`. Each rule is a regex for text the platform prints, paired with a plain-language hint. For every rule that matches, it prints the log line and what to check:

```
log:    statfs /home/me/srv/myapp/data: no such file or directory
likely: A bind-mount folder does not exist on the host and Podman will not create it. Add it to extra_dirs in app.toml (or mkdir it), then redeploy.
```

It also checks state: whether Quadlet generated the unit at all, and whether the unit is active while nothing answers on its port. With no match it shows the last 15 log lines. `--log FILE` reads a saved log instead, which is how you test a new rule.

**Adding a rule.** When a deploy fails in a way `doctor` doesn't recognize, an agent or a person adds one:

1. Copy the exact error line from the journal into a file.
2. Add a row to `RULES`: `(r"regex", "likely cause and what to check")`. Match platform wording (Podman, systemd, Quadlet), not one app's name, so the rule helps the next app too.
3. Use `{name}` in the hint where the app name belongs. Write any literal brace as `{{` or `}}`.
4. Run `nav doctor <name> --log saved.txt` and confirm the row matches. Rules are case-insensitive.
5. Commit the row with the fix.

`doctor` only prints advice. It never edits files or restarts anything, so it is always safe to run. New lints for `nav check` go in `check_app` the same way.

### Teaching mode

Ask the agent to teach you ("walk me through it", "explain as you go") and it does the same packaging job, but narrates it. It still drives: it runs every command and writes every file, and you watch. As it goes, it says:

- **What it found, and where.** For example, "the Dockerfile exposes 8080 on line 14, so `backend_port = 8080`."
- **How the pieces connect.** `app.toml` describes the app, the unit file is the container's real definition, `deploy.sh` installs it, systemd runs it, then the route is registered and Caddy reloads.
- **Each `nav` command.** What it is about to run and why, then what the output means.
- **Each failure, by layer.** Whether it surfaced in the unit file, the pull or build, systemd, the app's port or Caddy, what `nav doctor` said, and the fix.
- **A new `doctor` rule**, when nothing matched, so the next failure of that kind gets a hint.

It ends with a three-line recap: what the app needed, what changed from the zimi example, and what broke.

The aim is that you stop needing it. After a few apps you know the steps and can read the output: `nav pack` drafts the files, `nav check` lints them, `nav deploy` ships them, and `nav doctor` explains a failure. From there the agent is optional. `nav` and the checklist do the work, and the agent is just a faster way to draft the unit file.

## Layout

```
caddy-ts/install.sh         one-shot host setup
caddy-ts/gen-caddyfile.py   services.toml -> /etc/caddy/Caddyfile
caddy-ts/regen.sh           sudo wrapper: regenerate and reload
caddy-ts/services.toml      example registry
apps/deploy.sh              generic app deployment driver
apps/read-app-toml.py       parses app.toml for deploy.sh
apps/zimi/                  worked example app (single container)
apps/pixelfed/              worked example app (five containers)
apps/open-oscar-server/     worked example app (not behind Caddy)
tools/nav.py                navigator: pack, check, deploy, status, logs, doctor

~/.config/caddy-ts/services.toml   the live registry
~/.config/containers/systemd/      installed Quadlet units
~/srv/<app>/                       per-app state
```

## Data persistence

A container here is disposable. The unit file is its definition, and everything
worth keeping lives in host directories bind-mounted into it under
`~/srv/<app>/`. Removing a container, redeploying it, changing its unit, or
rebuilding the whole host leaves that directory untouched, so an app normally
comes back with its library, database and settings intact and nothing to
migrate.

Generated secrets persist the same way: `deploy.sh` writes them to
`~/srv/<app>/config/secrets.env` and skips any variable already present rather
than issuing a new one, so a redeploy does not invalidate data encrypted under
the old value.

This is worth testing rather than assuming. Some apps do not survive it:

- **Named volumes are not covered.** Only bind mounts under `%h/srv` are host
  directories. A `Volume=` naming a Podman volume is destroyed with the
  container, so keep state on bind mounts.
- **Persisted config can carry stale values.** An app that records its own
  external hostname, base URL or allowed-host list keeps whatever was true when
  it was written. After a move to a different tailnet, or a host rename, that
  file still names the old address and the app may refuse every request until
  it is edited. Here persistence is the problem, not the protection.
- **Absolute paths recorded in a database.** An app that stores full paths to
  its media or data will break if the `~/srv` layout changes underneath it, even
  though the files themselves survived. Settle the directory layout before
  letting an app index it.
- **An unpinned image can migrate your data one way.** Redeploying pulls a newer
  `:latest`, and a schema migration that runs on first start is rarely
  reversible. Every image here is pinned to a tag *and* an `@sha256:` digest, and
  `nav check` reports an unpinned one as an error — a tag can be repointed at a
  different build, a digest cannot. Take a copy before a deliberate upgrade.
- **Ownership has to stay consistent.** Switching a unit between
  `UserNS=keep-id` and running as container-root changes which uid owns the
  files already on disk. Pick one per app and stay with it, or `chown` the tree
  to match.
- **Some apps keep state outside any mount.** Anything written inside the
  container filesystem, or keyed to an install identifier generated on first
  run, is lost when the container is replaced. Verify with a throwaway redeploy
  before you rely on it.

The rule that holds: data persists, but configuration recorded *inside* that
data is not corrected by persisting it.

## Day to day

```bash
sudo bash caddy-ts/regen.sh            # after editing services.toml
systemctl --user status <name>.service
journalctl --user -u <name>.service -n 40
systemctl status caddy
```

The generated Caddyfile is validated with `caddy validate` before it replaces
the live one, so a bad edit fails loudly and leaves the running config alone.

## One thing not to change

The Caddy service runs as the unprivileged `caddy` user, and that depends on two
settings that have to move together:

- `AmbientCapabilities=CAP_NET_BIND_SERVICE` in the unit, so it can bind 80
  and 443.
- `TS_PERMIT_CERT_UID=caddy` in `/etc/default/tailscaled`, so `tailscaled` will
  hand a certificate to a uid that is not root. Only one uid can be permitted
  at a time.

`install.sh` writes both. Removing either breaks it, and the second breaks it in
the confusing direction: the service starts cleanly, then fails every TLS
handshake with nothing in `systemctl status` to say why. `install.sh` ends by
making an HTTPS request to the node, for exactly that reason.

The Caddyfile is `root:caddy` mode 640 and `/etc/caddy` is mode 750, so the
service can read its config and other local users cannot. `gen-caddyfile.py`
sets that on every write — it has to, because `regen.sh` replaces the file.

## License

MIT, see [LICENSE](LICENSE).
