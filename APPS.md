# Apps

Every app in caddy-ts is two or three plain files: an `app.toml` describing it,
and the Quadlet unit (or units) that define its containers. `deploy.sh` reads
those, installs the units, waits for the app to answer, registers its route and
reloads Caddy.

Two are tracked here as worked examples. Everything else you package stays local
to your machine by design — `.gitignore` keeps `apps/*/` out of the repo, so your
own apps and the addresses they run at are never committed.

| App | Shape | Route |
|---|---|---|
| [zimi](apps/zimi/) | one container | own HTTPS port, 8444 |
| [pixelfed](apps/pixelfed/) | five containers on a private network | own HTTPS port, 8445 |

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
