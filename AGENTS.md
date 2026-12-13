# AGENTS.md

Instructions for any coding agent that packages an app for caddy-ts. Read `architecture.md` first; this file is the working checklist.

## Your job

Given an app (a Dockerfile, an image name, or its docs), produce two files in `apps/<name>/` and deploy them:

- `app.toml`: the declarative description
- `<name>.container`: the Podman Quadlet unit, which is the container's definition

`deploy.sh` does the rest: it pulls or builds the image, generates secrets, installs the units, restarts `<name>.service`, waits until it is active and its port answers, registers the route and reloads Caddy once.

## Steps

1. Read the app's Dockerfile or docs. Find the image (or that there is none), the listening port, the volumes, the environment variables, which of those are secrets, and whether it supports a base path.
2. Copy `apps/zimi/` as the worked example and edit it. Do not start from a blank file.
3. Write `app.toml`. Use only the keys documented in `architecture.md` under "Packaging an app"; unknown keys are rejected.
4. Write `<name>.container`. Go through the checklist below, then run `python3 tools/explorer-cts.py check <name>`. Fix every error it reports.
5. Deploy with `bash apps/deploy.sh <name>` (or `python3 tools/explorer-cts.py deploy <name>`, which checks first). If it fails, run `python3 tools/explorer-cts.py doctor <name>` and read the hints, then check `systemctl --user status <name>.service` and `journalctl --user -u <name>.service -n 40`.

## Unit file checklist

- `PublishPort=127.0.0.1:<port>:<port>`, never a bare port. Caddy is the only listener on a routable address.
- No secrets in `Environment=` lines. Name them in `secrets_env` and have the app read them from a file at runtime.
- Volumes under `%h/srv/<name>/` with `:Z`. List any directory beyond `config/` and `data/` in `extra_dirs`, because Podman will not create a missing bind-mount source.
- Keep host files owned by the user: `UserNS=keep-id:uid=<uid>,gid=<gid>`, or run as container-root for images that drop privileges themselves.
- `Restart=on-failure`, and a `TimeoutStartSec` large enough for a slow first boot or pull.
- No `After=network-online.target`; it does nothing in a user unit.
- If the app cannot live under a sub-path, set `https_port` so it gets its own HTTPS port. If it validates `Host`, set `host_header = "upstream"`. If it builds redirects, set its trusted proxy to the user-mode networking address, not `127.0.0.1`.

## Rules

- Do not edit the Caddyfile. It is generated from `services.toml`.
- Do not hand-edit the live `~/.config/caddy-ts/services.toml` for an app that has an `app.toml`; `deploy.sh` rewrites that entry from `app.toml` on every run.
- Never change the Caddy unit's user. It runs as root on purpose, so it can ask `tailscaled` for certificates.
- Nothing is exposed outside the tailnet. Do not add public listeners, port forwards or tunnels.
- Do not put secrets, tailnet names or personal paths in files in this repo.
- If the app needs a fix that upstream lacks, patch it with a thin layer (`patch_dockerfile`) instead of forking it.
- Do not invent `app.toml` keys or unit options. If the docs do not say, look at the Quadlet reference in the README, or ask.

## References

- `README.md`: getting started, packaging and day-to-day commands
- `architecture.md`: the shape of the system, conventions and gotchas
- [podman-systemd.unit(5)](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html) and [podman-container.unit(5)](https://docs.podman.io/en/latest/markdown/podman-container.unit.5.html)
