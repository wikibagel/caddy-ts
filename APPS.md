# Apps

Every app in caddy-ts is two or three plain files: an `app.toml` describing it,
and the Quadlet unit (or units) that define its containers. `deploy.sh` reads
those, installs the units, waits for the app to answer, registers its route and
reloads Caddy.

Not every app is proxied. One whose protocol is not HTTP — raw TCP, a chat or
game protocol — cannot pass through Caddy, and names the ports it serves itself
in `direct_ports`. It still gets everything else: a unit, secrets, directories,
`check`, `deploy` and `doctor`. See
[Apps that are not behind Caddy](architecture.md#apps-that-are-not-behind-caddy).

Three are tracked here as worked examples. Everything else you package stays local
to your machine by design — `.gitignore` keeps `apps/*/` out of the repo, so your
own apps and the addresses they run at are never committed.

| App | Shape | Route |
|---|---|---|
| [zimi](apps/zimi/) | one container | own HTTPS port, 8444 |
| [pixelfed](apps/pixelfed/) | five containers on a private network | own HTTPS port, 8445 |
| [open-oscar-server](apps/open-oscar-server/) | one container, built from source | own HTTPS port 8446, plus two ports it serves itself |
| [napster](apps/napster/) | one container, built from this repo, reading another app's library | none: three ports it serves itself, no HTTP at all |

---

## zimi

[Zimi](https://github.com/epheterson/Zimi) serves Kiwix ZIM files — offline
copies of Wikipedia and other sites — as a searchable, browsable web library.

**The single-container example.** A published image, one port, two bind mounts,
and `UserNS=keep-id` so the ZIM files stay owned by you rather than by a
subordinate uid. If you are packaging your own app, copy this folder and edit it;
it is the shortest complete thing in the repo.

It is worth reading for `extra_dirs` alone. Podman will not create a missing
bind-mount source — it fails with `statfs ...: no such file or directory` — and
`deploy.sh` only makes `config/` and `data/` by itself. `zimi/zims` has to be
declared, or the app works on the machine you built it on and fails on a clean
one.

Deployable as is:

```bash
bash apps/deploy.sh zimi
```

On first run it prints a one-time setup key for the admin account:

```bash
journalctl --user -u zimi.service | grep "SETUP KEY"
```

## pixelfed

[Pixelfed](https://pixelfed.org) is federated photo sharing — an ActivityPub
image host with albums, timelines and an API.

**The multi-container example**, and the reason it is tracked. Five containers
installed from one `app.toml`: the web app, a Horizon queue worker, a scheduler,
MariaDB and Redis, joined by a `.network` unit. Only the web container publishes
a port; the rest resolve each other by container name and are reachable from
nothing else.

It shows the things that only appear at that size:

- a storage mount **shared** between the app and its worker, because the worker
  writes the optimised images the app serves
- **mixed `UserNS`** — `keep-id:uid=33` for an image that runs as `www-data` and
  never as root, so it cannot chown its own mount; and none at all for images
  that start as root and drop privileges themselves
- **hardening that differs per image for the same reason** — the three
  containers that run as `www-data` take `DropCapability=ALL`; the database and
  cache keep their capabilities, because `gosu` and `su-exec` need them to drop
  to an unprivileged user at all. All five take `NoNewPrivileges=true`.
- **one digest across three units** — the app, the worker and the scheduler
  share an image, and `nav check` errors if they drift apart, because a worker
  running code the app has already migrated past is a quiet failure
- migrations confined to **one** unit, so three containers off the same image do
  not race the same database
- two secrets `deploy.sh` cannot generate: a key with a required format, and one
  password needed under two different names

Those secrets live in a `config/instance.env` you create once. It is not
`config_files`, which is re-copied on every deploy and would overwrite your
edits. **Read [apps/pixelfed/README.md](apps/pixelfed/README.md) before
deploying** — the setup is a prerequisite, and the unit asserts the file so a
missing one fails immediately instead of crash-looping.

Two things to know going in. The database is **MariaDB, not the `mysql:9` that
upstream's own compose file names**: MySQL 9.6 removed `md5()` from
generated-column expressions, which Laravel Pulse's first migration needs, so on
9.7 the app never finishes starting. And **federation is off**, because a
tailnet-only instance has no publicly resolvable name and no inbound route for
other servers to deliver to — it runs as a private library, which is the honest
trade for keeping nothing exposed.

## open-oscar-server

An AIM/ICQ server for vintage instant messaging clients, built from source
because upstream publishes no image. The worked example for an app **Caddy
cannot fully proxy**: OSCAR and TOC are raw TCP, so those ports are named in
`direct_ports` and served by the app itself, while its WebAPI is routed as
usual. Read
[Apps that are not behind Caddy](architecture.md#apps-that-are-not-behind-caddy)
alongside it.

What it shows that the other two do not:

- **`direct_ports`**, per-port rather than per-app, because this app needs both
  shapes at once: HTTP through Caddy and protocol ports dialed directly.
- **A source build**, pinned to a release tag, with `Pull=never` because a
  locally built image exists in no registry. A locally built image has no
  registry digest to pin, so `source_sha256` pins the downloaded tarball
  instead — what arrives over the wire is what gets compiled and run.
- **The full hardening set.** A static Go binary that writes only to its SQLite
  database on a bind mount, so it takes `NoNewPrivileges`, `DropCapability=ALL`
  and `ReadOnly=true` together. The other apps show why that combination is
  rarer than it looks.
- **An upstream default that had to be overridden.** `config/settings.env` ships
  `DISABLE_AUTH=true`, which skips the password check and creates an account for
  any screen name offered at login — fine on a laptop, wrong when everyone on
  the tailnet can reach port 5190. With it `false`, accounts are created
  deliberately through the management API and an unknown screen name is simply
  rejected.
- **A management API kept off the tailnet.** It creates accounts and has no
  authentication, so it stays on loopback and is reached over SSH.

Its ports are confined by ufw's `tailscale0` rule and nothing else, so keep ufw
active. See [its README](apps/open-oscar-server/README.md) for setup, which
needs one file written by hand: the address the server tells clients to dial
contains your tailnet name and so is never committed.

---

## napster

A server for the original Napster 2.0 BETA 9 client — build `02b09`, with the
primitive's observed behaviours captured against BETA 9.4 specifically — built
from a protocol substrate vendored into this repo. The worked example for an app with **no HTTP
surface whatsoever**: every one of its three ports is binary TCP, so there is no
Caddy route at all and `route_name` is empty.

What it shows that the others do not:

- **`image_source = "local"`**, which builds the Dockerfile sitting beside
  `app.toml` rather than pulling an image or fetching a tarball. For an app
  written here there is no upstream to download, and this is the mode for it.
- **An app Caddy does not touch.** open-oscar-server mixes proxied HTTP with
  direct ports; this one is direct ports only. `deploy.sh` registers no route
  and skips the Caddy reload entirely.
- **A vendored dependency with recorded provenance.** The primitive is one
  stdlib-only file written to be vendored, so `PROVENANCE.md` records which
  commit it came from and says not to edit the copy.
- **Reading another app's data.** Downtify's library is mounted read-only. That
  directory belongs to Downtify, so napster must neither create it nor relabel
  it — `nav check` knows this shape and says so as info rather than erroring on
  the missing `extra_dirs` entry.

It serves two populations at once: **real peers** on the tailnet, whose files
transfer client-to-client with the server only brokering, and **one fabricated
collection** — Downtify's library, mounted read-only and attributed to invented
users who have no socket. A client cannot tell them apart.

It also **accepts any nick with any password**, which is the primitive's
auto-register default and is only reasonable on a tailnet of people you know.
Its ports are confined by ufw's `tailscale0` rule and nothing else, so keep ufw
active. See
[its README](apps/napster/README.md) for the one file to write by hand, which
holds the address the metaserver tells clients to dial.
