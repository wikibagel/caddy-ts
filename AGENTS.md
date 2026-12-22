# AGENTS.md

Instructions for any coding agent that works on caddy-ts. There are three jobs: set up the host once, bring an already-set-up host up to date after a change to this repo, then package apps. Read `architecture.md` first; this file is the working checklist.

## Setting up caddy-ts (once per machine)

Do this when `command -v caddy` finds nothing or `~/.config/caddy-ts/services.toml` does not exist. If both already exist, this section does **not** apply and "Upgrading a host that is already set up" does. Follow "Getting started" in `README.md`. In order:

1. **Check the prerequisites.** Debian or Ubuntu with systemd and sudo, and Tailscale installed and connected (`tailscale status` works). Run as the person's normal user, never root.
2. **Ask the person for the one step you cannot do.** HTTPS must be enabled for their tailnet: Tailscale admin console, DNS page, "Enable HTTPS". `install.sh` stops with a message if it is not, so ask first rather than after.
3. **Run `bash caddy-ts/install.sh`.** It installs Podman and Go, builds Caddy with the Tailscale plugin, creates the unprivileged `caddy` user it runs as, permits that user to fetch tailnet certificates, starts it, links `nav` into `~/.local/bin`, and adds a firewall rule for `tailscale0` only. It asks for sudo. Let the person enter the password; do not work around it. It is safe to re-run. Say beforehand that it adds `TS_PERMIT_CERT_UID=caddy` to `/etc/default/tailscaled` and restarts `tailscaled`, which drops the tailnet connection for a moment.
4. **Create the route registry.** `mkdir -p ~/.config/caddy-ts && cp caddy-ts/services.toml ~/.config/caddy-ts/`.
5. **Verify.** `systemctl status caddy` shows active, `tailscale status` shows connected, and `nav` runs. If something is off, read `journalctl -u caddy -n 40` before changing anything.
6. **Offer the zimi example as a first test:** `bash apps/deploy.sh zimi`. The script prints the address when it finishes. Give the person that address and say what the index page at the machine's main address shows.

In teaching mode, explain each step as you take it: what `install.sh` builds and why Caddy runs unprivileged (and the two settings that make that possible), what `services.toml` is for, and what the first deploy proves.

## Upgrading a host that is already set up

When `git pull` brings in changes to `install.sh`, a unit file or `app.toml`, the host does not have them yet: the live Caddy unit is in `/etc/systemd/system/`, the live Quadlet units are in `~/.config/containers/systemd/`, and both are copies made at install or deploy time. Nothing takes effect until the relevant script re-runs.

Read `git log --oneline` and the commit messages for what changed and why before touching anything. Then, in this order:

1. **Re-run `bash caddy-ts/install.sh` if anything under `caddy-ts/` changed.** It is idempotent and it is the only thing that rewrites the Caddy unit, so a change there is inert until it runs. Tell the person first that it restarts `tailscaled`, which drops the tailnet for a moment — if you are working over the tailnet, your own connection goes with it.
2. **Treat its closing TLS check as a gate, not a note.** The script ends by making a real HTTPS request to the node. If that warns instead of reporting a certificate in hand, stop. Do not deploy apps behind a proxy that is not serving: read `sudo journalctl -u caddy -n 50` and `grep TS_PERMIT_CERT_UID /etc/default/tailscaled`, and fix that first. Caddy running unprivileged fails this way — active, and then failing every handshake — so `systemctl is-active` is not evidence.
3. **Deploy changed apps one at a time, simplest first.** `nav deploy <name>` per app, reading the result before starting the next. Not one command with several app names: that gives you one sudo prompt but no safe stopping point. Leave a multi-container app until last.
4. **Back up before an app that migrates.** Any app whose first start after an image change runs a schema migration, Pixelfed included, needs a copy of its `~/srv/<name>/` database and media directories taken first. A migration is rarely reversible, and `--rebuild` on a newly pinned image is exactly when one runs.
5. **Pin what a source build prints.** `deploy.sh` prints the sha256 of a downloaded tarball when `app.toml` has no `source_sha256`. After a build that worked, paste it into `app.toml` and commit it, so every later deploy verifies the download instead of trusting it.
6. **Verify, then report.** `systemctl status caddy`, `nav status <name>` per app, and the app's own address in a browser if the person can check it. Say which apps moved to which image, and name anything you did not deploy.

### When a hardened unit will not start

Some options in a unit are judgements about what an image tolerates, not facts derived from it, and `nav check` cannot tell the difference. If a unit fails after an upgrade, suspect those before suspecting the app:

- `ReadOnly=true` — a write outside the volumes. Take this out first.
- `DropCapability=ALL`, for an entrypoint that starts as root and drops privileges. It needs `CHOWN`, `SETUID`, `SETGID` and `DAC_OVERRIDE`.
- `DropCapability=ALL` again, for a different reason: a binary that carries **file capabilities** cannot be `exec`ed at all when they are outside the bounding set. The container dies before the app runs, with `exec: <binary>: Operation not permitted` and exit 126, which reads like a missing binary rather than a capability. The four above are not the fix — add back the one that binary actually holds. `pixelfed.container` is the worked example: `frankenphp` needs `NET_BIND_SERVICE`, and not because it binds a low port. Bisect rather than guess: run the image under `--cap-drop=ALL` alone and under `--security-opt no-new-privileges` alone, and see which reproduces it.
- `PublishPort=` naming a tailnet address, from `direct_bind` — the node's address has changed; redeploy re-reads it.

`nav doctor <name>` recognises all four. Run it before reading the journal by hand. When you remove one of these, say in a comment on that line why the image cannot take it, so the next agent does not add it back.

## Your job

Given an app (a Dockerfile, an image name, or its docs), produce two files in `apps/<name>/` and deploy them:

- `app.toml`: the declarative description
- `<name>.container`: the Podman Quadlet unit, which is the container's definition

`deploy.sh` does the rest: it pulls or builds the image, generates secrets, installs the units, restarts `<name>.service`, waits until it is active and its port answers, registers the route and reloads Caddy once.

That last step is the one thing it cannot do unattended. Writing the Caddyfile needs sudo, so `deploy.sh` ends with `sudo bash caddy-ts/regen.sh`, and with no terminal to read a password that fails with `sudo: a terminal is required`. Everything before it has already succeeded, so read this failure correctly: the image is built, the unit is installed and the app is running, and only the route is unwritten. Whether that matters depends on the change — compare the `app.toml`s against the last deployed commit, and if no `route_name`, `https_port` or port changed, the live Caddyfile is already correct and the step was a no-op. Say which it was rather than reporting the deploy as failed. To finish it, have the person run `sudo bash caddy-ts/regen.sh`, which is idempotent.

## Steps

1. Read the app's Dockerfile or docs. Find the image (or that there is none), the listening port, the volumes, the environment variables, which of those are secrets, and whether it supports a base path.
2. Copy `apps/zimi/` as the worked example and edit it. Do not start from a blank file.
3. Write `app.toml`. Use only the keys documented in `architecture.md` under "Packaging an app"; unknown keys are rejected.
4. Write `<name>.container`. Go through the checklist below, then run `nav check <name>`. Fix every error it reports.
5. Deploy with `bash apps/deploy.sh <name>` (or `nav deploy <name>`, which checks first). If it fails, run `nav doctor <name>` and read the hints, then check `systemctl --user status <name>.service` and `journalctl --user -u <name>.service -n 40`.

## Unit file checklist

- `PublishPort=127.0.0.1:<port>:<port>`, never a bare port. Caddy is the only listener on a routable address. The one exception is an app whose protocol Caddy cannot proxy: name those host ports in `direct_ports` and publish them on `0.0.0.0`. ufw's `tailscale0` rule is then the only thing confining them, so use it only when the protocol genuinely rules out proxying, never for convenience.
- No secrets in `Environment=` lines. Name them in `secrets_env` and have the app read them from a file at runtime.
- Volumes under `%h/srv/<name>/` with `:Z`. List any directory beyond `config/` and `data/` in `extra_dirs`, because Podman will not create a missing bind-mount source.
- Keep host files owned by the user: `UserNS=keep-id:uid=<uid>,gid=<gid>`, or run as container-root for images that drop privileges themselves.
- Pin `Image=` to a version tag **and** an `@sha256:` digest. Get the digest with `podman image inspect <image> --format '{{.Digest}}'` after pulling, or `skopeo inspect docker://<image>`. Every unit of a multi-container app names the same digest, and `app.toml` repeats it. A `localhost/` image built from source has no registry digest; pin `source_sha256` in `app.toml` instead — deploy once, and `deploy.sh` prints the hash to paste in.
- Harden the container as far as the image allows:
  - `NoNewPrivileges=true` on every unit. It blocks *gaining* privilege, not giving it up, so an entrypoint that drops to another user with `gosu` or `su-exec` is unaffected.
  - `DropCapability=ALL` unless the entrypoint starts as root and drops privileges itself. Those need `CHOWN`, `SETUID`, `SETGID` and `DAC_OVERRIDE`, so dropping all of them stops the container before it starts; `pixelfed-db` and `pixelfed-redis` are the worked examples of leaving it off and saying why.
  - `ReadOnly=true` with `ReadOnlyTmpfs=true` where the app writes only to its volumes. A static binary usually tolerates it; anything that compiles caches into its own tree (Laravel, most PHP) does not. If a start fails with a read-only or permission error from outside a volume, this is the line to remove first.
  Do not add one of these because the checklist says so — say in a comment why the image can or cannot take it.
- `Restart=on-failure`, and a `TimeoutStartSec` large enough for a slow first boot or pull.
- `Pull=never` for an image built from source (`localhost/...`). Without it a missing image is reported as a failed registry lookup for a host called "localhost", which names nothing useful.
- No `After=network-online.target`; it does nothing in a user unit.
- If the app cannot live under a sub-path, set `https_port` so it gets its own HTTPS port. If it validates `Host`, set `host_header = "upstream"`. If it builds redirects, set its trusted proxy to the user-mode networking address, not `127.0.0.1`.
- For an app with `direct_ports`, consider `direct_bind = "tailscale4"`, which publishes them on the node's tailnet address instead of `0.0.0.0` so ufw stops being the only boundary. It is IPv4-only and the installed unit then names an address, so check the app's clients can live with that before setting it.

## Teaching `nav doctor` a new failure

When a deploy fails and `nav doctor <name>` says "No known problem matched", fix the app, then add the failure to `doctor` so the next agent gets a hint:

1. Save the error line from `journalctl --user -u <name>.service` to a file.
2. Add a row to `RULES` in `tools/nav.py`: `(r"regex", "likely cause and what to check")`.
3. Match platform wording (Podman, systemd, Quadlet), not the app's name. Use `{name}` for the app name; escape literal braces as `{{` `}}`.
4. Prove it: `nav doctor <name> --log <file>` must print your hint.
5. Keep the hint to what to check or change, one or two sentences. Do not add rules that run commands or edit files.

A new lint for `<name>.container` or `app.toml` goes in `check_app` in the same file, as an error, warning or info line, and must come from the checklist above.

## Teaching mode

If the person asks to be shown how it works ("teach me", "explain as you go", "walk me through it"), do the same job but narrate it. You still drive: you run every command and write every file. They watch and learn `nav`.

Annotate in short lines, as you go:

- **What you found, and where.** Say which source gave each fact: "The Dockerfile has `EXPOSE 8080` on line 14, so `backend_port = 8080`." "The README says data lives in `/data`, so that becomes a `Volume=` under `%h/srv/<name>/`."
- **How the pieces connect.** Once the files exist, say it in one pass: `app.toml` describes the app, the `.container` is the container's real definition, `deploy.sh` installs the unit and systemd runs it, then the route is registered and Caddy reloads.
- **Each `nav` command, before and after.** Say what you are about to run and why, run it, then read the output aloud: which lines are errors, warnings or info, and what each means.
- **Each failure, by layer.** When something breaks, say where it surfaced: the unit file (`nav check`), the build or pull, systemd starting the unit, the app answering on its port, or Caddy routing to it. Then show what `nav doctor` said, why it likely happened, and the fix you are making.
- **What is new to this system.** If the failure had no `doctor` match, say so, then add the rule (see above) and point out the row you added.

Keep each note to a sentence or two, use the person's app as the example, and don't lecture about things they didn't hit. When it is deployed, finish with a three-line recap: what the app needed, what you changed from the zimi example, and what broke.

## Rules

- Do not edit the Caddyfile. It is generated from `services.toml`.
- Do not hand-edit the live `~/.config/caddy-ts/services.toml` for an app that has an `app.toml`; `deploy.sh` rewrites that entry from `app.toml` on every run.
- Caddy runs as the unprivileged `caddy` user, and that depends on `AmbientCapabilities=CAP_NET_BIND_SERVICE` in the unit and `TS_PERMIT_CERT_UID=caddy` in `/etc/default/tailscaled`. Never change one without the other: dropping the second leaves a service that starts cleanly and then fails every TLS handshake. Do not give the unit back any capability beyond binding ports.
- Nothing is exposed outside the tailnet. Do not add public listeners, port forwards or tunnels.
- Do not put secrets, tailnet names or personal paths in files in this repo. That includes the node's tailnet address: `direct_bind` exists because `deploy.sh` substitutes it into the installed unit instead.
- If the app needs a fix that upstream lacks, patch it with a thin layer (`patch_dockerfile`) instead of forking it.
- Do not invent `app.toml` keys or unit options. If the docs do not say, look at the Quadlet reference in the README, or ask.

## References

- `README.md`: getting started, packaging and day-to-day commands
- `architecture.md`: the shape of the system, conventions and gotchas
- [podman-systemd.unit(5)](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html) and [podman-container.unit(5)](https://docs.podman.io/en/latest/markdown/podman-container.unit.5.html)
