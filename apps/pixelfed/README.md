# Pixelfed

Five containers on one private podman network:

```
pixelfed-app        FrankenPHP, the only published port (127.0.0.1:8080)
pixelfed-horizon    queue worker: media processing, fanout, federation delivery
pixelfed-scheduler  Laravel's cron: retention, crawling, cleanup
pixelfed-db         MariaDB 11     ─ no published port
pixelfed-redis      Redis 8        ─ no published port
```

The app, worker and scheduler all run the **same image** and share the same
`storage/` mount — the worker writes the optimised images the app serves.
Only the app container runs migrations.

## Before the first deploy

Two things have to exist before the first deploy: a file `deploy.sh` cannot
generate, and a directory it cannot populate. Both are one command each.

First, the instance env file. The unit asserts it, so a missing one fails
immediately with a readable message instead of crash-looping. `secrets_env`
cannot produce it, for two reasons:

- **`APP_KEY` must be base64-encoded 32 bytes.** `deploy.sh` generates
  `openssl rand -hex 32`, which Laravel rejects as the wrong key length.
- **The database password has to appear under two names** — `DB_PASSWORD` for
  Pixelfed and `MYSQL_PASSWORD` for the database image — with the *same* value.
  `secrets_env` would generate two unrelated values.

Run this once. It derives the instance URL from the live Tailscale hostname, so
no address is hardcoded anywhere:

```bash
mkdir -p ~/srv/pixelfed/config
HOST=$(tailscale status --json | python3 -c "import json,sys;print(json.load(sys.stdin)['Self']['DNSName'].rstrip('.'))")
DBPASS=$(openssl rand -hex 24)
umask 077
cat > ~/srv/pixelfed/config/instance.env <<ENVEOF
# Generated once. Not in the repo. Mode 600.
APP_NAME="Pixelfed"
APP_ENV=production
APP_DEBUG=false
APP_KEY=base64:$(openssl rand -base64 32)

# APP_URL carries the port: Laravel builds every link, asset URL and session
# cookie from it, so it must match the address the browser uses.
#
# APP_DOMAIN and ADMIN_DOMAIN must NOT carry the port. Pixelfed registers its
# web routes domain-scoped against APP_DOMAIN, and Laravel matches those against
# $request->getHost(), which strips the port. A domain of "host:8445" therefore
# matches no request ever: every web route 404s while the API, which is not
# domain-scoped, answers 200. That asymmetry is the signature of this mistake.
APP_URL=https://${HOST}:8445
APP_DOMAIN=${HOST}
ADMIN_DOMAIN=${HOST}
SESSION_DOMAIN=null

# One value, two names: Pixelfed reads the first, the mysql image the second.
DB_PASSWORD=${DBPASS}
MYSQL_PASSWORD=${DBPASS}
MYSQL_ROOT_PASSWORD=$(openssl rand -hex 24)

# A tailnet instance cannot federate: other servers have no route to it and no
# publicly resolvable name. Leave ActivityPub off and run it as a private
# library. Turning it on later changes how posts are addressed, so decide now.
ACTIVITY_PUB=false
AP_REMOTE_FOLLOW=false
AP_INBOX=false
AP_OUTBOX=false
AP_SHAREDINBOX=false

OPEN_REGISTRATION=false
ENFORCE_EMAIL_VERIFICATION=false
MAIL_DRIVER=log

# Kilobytes. Must stay under PHP_UPLOAD_MAX_FILE_SIZE in the unit (500M).
MAX_PHOTO_SIZE=15000
MAX_ALBUM_LENGTH=4
IMAGE_DRIVER=imagick
PF_OPTIMIZE_IMAGES=true

CACHE_STORE=redis
QUEUE_DRIVER=redis
SESSION_DRIVER=database
ENVEOF
chmod 600 ~/srv/pixelfed/config/instance.env
```

Second, seed `storage/` from the image. The image ships that tree populated
(`framework/views`, `framework/cache`, `app/...`), and a bind mount over it hides
all of it — podman bind mounts do not copy image content the way named volumes
do. Skip this and the app dies on start with
`InvalidArgumentException: Please provide a valid cache path`:

```bash
mkdir -p ~/srv/pixelfed/storage
podman run --rm --entrypoint sh ghcr.io/pixelfed/pixelfed:latest \
  -c 'cd /var/www/html && tar cf - storage' | tar xf - -C ~/srv/pixelfed/
```

Then deploy:

```bash
nav deploy pixelfed
```

First start is slow — three images, an empty database directory to initialise,
then every Laravel migration and a cache rebuild before it answers.
`start_timeout` allows 420s.

## Creating the admin account

Registration is closed by default, so make the first user from the CLI:

```bash
podman exec -it pixelfed-app php artisan user:create
```

Then grant admin on it:

```bash
podman exec -it pixelfed-app php artisan user:admin <username>
```

## Why it is built this way

Nothing here needs action — these are settled choices, recorded so the next
person does not "fix" them back.

- **Its own HTTPS port, not a sub-path.** Laravel builds every URL from
  `APP_URL`, and ActivityPub actor and inbox endpoints must sit at the domain
  root, so `/pixelfed/` is not available to it.
- **`host_header` is left alone, unlike qbittorrent's.** Rewriting `Host` to
  `127.0.0.1:8080` would make Laravel issue links and session cookies for the
  wrong origin — a login that appears to succeed and then bounces you back.
- **MariaDB, not the `mysql:9` upstream's compose file names.** MySQL 9.6
  removed `md5()` from generated-column expressions and Laravel Pulse's first
  migration needs it (`key_hash` is `unhex(md5(key))`), so on 9.7 the app never
  finishes starting. MariaDB permits it.
- **Mixed `UserNS` across the stack.** The app image runs as `www-data` (uid 33)
  and never as root, so it cannot chown its own storage — hence
  `UserNS=keep-id:uid=33,gid=33`. The database and cache images are the
  opposite: they start as root and drop privileges themselves, so they get none.
- **Only the app container migrates.** The worker and scheduler run the same
  image with `AUTORUN_LARAVEL_MIGRATION=false`, or three processes race the same
  database.
- **Federation is off.** A tailnet instance has no publicly resolvable name and
  no inbound route, so other servers cannot deliver to it. It runs as a private
  library.

## If something looks wrong

Symptoms and their usual cause. None of these is a known defect; they are what
the common misconfigurations look like from the outside.

- **Web routes 404 while `/api/v1/instance` answers 200** — a port has crept
  into `APP_DOMAIN`. `APP_URL` takes the port; `APP_DOMAIN` and `ADMIN_DOMAIN`
  must not, because Laravel matches route domains on `getHost()`, which strips
  it. Fix the env file, then clear *both* caches, since the domain is baked into
  the route cache too: `php artisan config:clear && php artisan route:clear`,
  then restart.
- **`InvalidArgumentException: Please provide a valid cache path` on start** —
  `storage/` was not seeded, so the bind mount is masking the tree the image
  ships. See the setup steps above.
- **An upload succeeds but the image never renders** — check the queue worker
  before anything else. The web container accepts uploads and returns success
  immediately; the resizing and thumbnails happen in a queued job that Horizon
  drains, and if Horizon is down those jobs simply sit in Redis with nothing
  logged and no error raised. Queue depth is the better signal than the journal:

  ```bash
  podman exec pixelfed-horizon php artisan horizon:status
  podman exec pixelfed-redis redis-cli llen horizon-queues:mmo
  ```

  `Horizon is running` with `mmo` at or near zero is healthy. A non-zero and
  growing `mmo` means jobs are arriving and nobody is draining them — then read
  `journalctl --user -u pixelfed-horizon.service -n 40` to find out why. Note
  that account deletion is queued the same way, on the `high` queue.
- **A deploy reports success while a worker is dead.** `deploy.sh` only waits on
  `pixelfed.service`, and the workers are attached with a deliberately weak
  `Wants=` so a failing worker leaves the site up rather than taking it down.
  Worth a glance at `systemctl --user is-active pixelfed-horizon.service` after
  any deploy.

## Operating it

- **`IMAGE_DRIVER` must be `imagick` or `gd`, not `vips`.** Upstream's
  `.env.example` lists `vips` first, but the published image does not ship the
  vips PHP extension — it has `gd` and `imagick` only. Setting `vips` gives no
  error: the optimisation jobs run, mark themselves processed, and leave the
  media unoptimised. Confirm with
  `podman exec pixelfed-app php -r 'var_dump(extension_loaded("vips"));'`.
- **Changing `APP_URL` means clearing the config cache.** The value is baked into
  `bootstrap/cache` on start: `podman exec pixelfed-app php artisan config:clear`,
  then restart. This bites after any change of tailnet or port.
- **Back up the database and `storage/` together.** Either alone is useless: the
  database holds the posts, `storage/` holds the images they point at.
- **Upstream publishes no version tags** — only `latest`, `dev`, `staging` and
  commit SHAs. With `AUTORUN_LARAVEL_MIGRATION=true`, a redeploy can migrate the
  database one way with no pinned version to return to. Take a copy of
  `~/srv/pixelfed/` before any deliberate update.
