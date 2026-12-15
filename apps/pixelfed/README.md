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

`deploy.sh` cannot generate this app's secrets, so one file has to exist first.
The unit asserts it, and the deploy fails with a readable message if it is
missing rather than crash-looping.

Two reasons it cannot be automated by `secrets_env`:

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
IMAGE_DRIVER=vips
PF_OPTIMIZE_IMAGES=true

CACHE_STORE=redis
QUEUE_DRIVER=redis
SESSION_DRIVER=database
ENVEOF
chmod 600 ~/srv/pixelfed/config/instance.env
```

Then:

```bash
nav deploy pixelfed
```

First start is slow — three images, an empty MySQL datadir to initialise, then
every Laravel migration and a cache rebuild before it answers. `start_timeout`
allows 420s.

## Creating the admin account

Registration is closed by default, so make the first user from the CLI:

```bash
podman exec -it pixelfed-app php artisan user:create
```

Then grant admin on it:

```bash
podman exec -it pixelfed-app php artisan user:admin <username>
```

## Gotchas

- **It cannot live under a sub-path.** Laravel builds URLs from `APP_URL`, and
  ActivityPub actor and inbox endpoints must sit at the domain root. Hence
  `https_port` rather than `/pixelfed/`.
- **`host_header` is deliberately not `upstream`.** Rewriting `Host` to
  `127.0.0.1:8080` would make Laravel issue links and session cookies for the
  wrong origin — a login that appears to succeed and then bounces you back.
- **Web routes 404 while the API answers 200** means a port crept into
  `APP_DOMAIN`. See the env file above — `APP_URL` takes the port, `APP_DOMAIN`
  must not. After correcting it, clear *both* caches: the domain is baked into
  the route cache as well. `php artisan config:clear && php artisan route:clear`,
  then restart.
- **The database must be MariaDB, not MySQL,** despite upstream's compose file
  specifying `mysql:9`. Laravel Pulse's first migration creates a generated
  column as `unhex(md5(key))`; MySQL rejects md5() there with error 3763 and the
  app crash-loops before it ever serves. MariaDB permits it.
- **`storage/` must be seeded from the image before first start.** The image
  ships a populated tree (`framework/views`, `framework/cache`, `app/...`), and
  a bind mount over it masks all of that — podman bind mounts do not copy image
  content the way named volumes do. The symptom is `InvalidArgumentException:
  Please provide a valid cache path`. Seed it with:
  `podman run --rm --entrypoint sh <image> -c 'cd /var/www/html && tar cf - storage' | tar xf - -C ~/srv/pixelfed/`
- **Change `APP_URL` and you must clear the config cache.** The value is baked
  into `bootstrap/cache` on start: `podman exec pixelfed-app php artisan
  config:clear`, then restart. This bites after any change of tailnet or port.
- **The app image never runs as root.** It starts as `www-data` (uid 33) and
  cannot chown its own storage, which is why the unit sets
  `UserNS=keep-id:uid=33,gid=33`. The database and cache images are the opposite
  — they start as root and drop privileges themselves, so they get no `UserNS=`.
- **Horizon missing is a quiet failure.** The site looks healthy; uploads just
  sit in "processing" forever. Check it first when media never appears:
  `journalctl --user -u pixelfed-horizon.service -n 40`.
- **No version tags are published upstream** — only `latest`, `dev`, `staging`
  and commit-SHA tags. Combined with `AUTORUN_LARAVEL_MIGRATION=true`, a
  redeploy can migrate the database one way with no pinned version to return to.
  Take a copy of `~/srv/pixelfed/` before any deliberate update.
- **Back up the database and `storage/` together.** Either one alone is useless:
  the database holds the posts, `storage/` holds the images they point at.
