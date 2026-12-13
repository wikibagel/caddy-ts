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
4. Write `<name>.container`. Go through the checklist below, then run `nav check <name>`. Fix every error it reports.
5. Deploy with `bash apps/deploy.sh <name>` (or `nav deploy <name>`, which checks first). If it fails, run `nav doctor <name>` and read the hints, then check `systemctl --user status <name>.service` and `journalctl --user -u <name>.service -n 40`.

## Unit file checklist

- `PublishPort=127.0.0.1:<port>:<port>`, never a bare port. Caddy is the only listener on a routable address.
- No secrets in `Environment=` lines. Name them in `secrets_env` and have the app read them from a file at runtime.
- Volumes under `%h/srv/<name>/` with `:Z`. List any directory beyond `config/` and `data/` in `extra_dirs`, because Podman will not create a missing bind-mount source.
- Keep host files owned by the user: `UserNS=keep-id:uid=<uid>,gid=<gid>`, or run as container-root for images that drop privileges themselves.
- `Restart=on-failure`, and a `TimeoutStartSec` large enough for a slow first boot or pull.
- No `After=network-online.target`; it does nothing in a user unit.
- If the app cannot live under a sub-path, set `https_port` so it gets its own HTTPS port. If it validates `Host`, set `host_header = "upstream"`. If it builds redirects, set its trusted proxy to the user-mode networking address, not `127.0.0.1`.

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
- Never change the Caddy unit's user. It runs as root on purpose, so it can ask `tailscaled` for certificates.
- Nothing is exposed outside the tailnet. Do not add public listeners, port forwards or tunnels.
- Do not put secrets, tailnet names or personal paths in files in this repo.
- If the app needs a fix that upstream lacks, patch it with a thin layer (`patch_dockerfile`) instead of forking it.
- Do not invent `app.toml` keys or unit options. If the docs do not say, look at the Quadlet reference in the README, or ask.

## References

- `README.md`: getting started, packaging and day-to-day commands
- `architecture.md`: the shape of the system, conventions and gotchas
- [podman-systemd.unit(5)](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html) and [podman-container.unit(5)](https://docs.podman.io/en/latest/markdown/podman-container.unit.5.html)
