# open-oscar-server

An AIM/ICQ (OSCAR) server for vintage instant messaging clients.
[Upstream](https://github.com/mk6i/open-oscar-server).

This is the worked example for an app **Caddy cannot fully proxy**. OSCAR and
TOC are raw TCP protocols, not HTTP, so those ports are named in `direct_ports`
and served by the app itself. Its WebAPI is ordinary HTTP and is routed as
usual. Read
[Apps that are not behind Caddy](../../architecture.md#apps-that-are-not-behind-caddy)
first.

## Before the first deploy

The server publishes the address clients must dial, and the WebAPI matches
browser origins exactly. Both contain this machine's tailnet name, which is
never committed, so write them once by hand:

```sh
mkdir -p ~/srv/open-oscar-server/config
cat > ~/srv/open-oscar-server/config/instance.env <<'ENV'
OSCAR_ADVERTISED_LISTENERS_PLAIN=LOCAL://<your-host>.<your-tailnet>.ts.net:5190
WEBAPI_ALLOWED_ORIGINS=https://<your-host>.<your-tailnet>.ts.net:8446
ENV
chmod 600 ~/srv/open-oscar-server/config/instance.env
```

Bare `KEY=VALUE`, with no `export` prefix: systemd's `EnvironmentFile` is not a
shell, unlike upstream's `config/settings.env`, which is meant to be sourced.

The unit asserts this file exists. Without it the server would advertise
`127.0.0.1`, start cleanly, and be unreachable to every client — so it fails
loudly instead.

## Ports

| Port | Protocol | How it is reached |
|---|---|---|
| 5190 | OSCAR | **directly**, dialed by AIM clients |
| 9898 | TOC | **directly**, the older line-based protocol |
| 8081 | WebAPI (HTTP) | through Caddy, at `:8446` |
| 8082 | management API (HTTP) | loopback only, over SSH |

The two direct ports are confined by ufw's `tailscale0` rule and nothing else.
That is the whole boundary, so keep ufw active.

## Creating accounts

Accounts are created deliberately, never by signing on: `DISABLE_AUTH=false`
means an unknown screen name is rejected rather than provisioned.

The management API has no authentication, which is why it is not routed. Reach
it from the machine itself:

```sh
curl http://127.0.0.1:8082/user --json '{"screen_name":"me","password":"..."}'
```

Then point a client at the advertised address, port 5190.

## Why it is built this way

- **`DISABLE_AUTH=false`.** Upstream ships `true` in `config/settings.env` for
  development, which skips the password check and creates an account for any
  screen name offered at login. Fine on a laptop, wrong for anything others can
  reach — and everyone on your tailnet can reach this.
- **Built from source.** There is no published image; the Dockerfile compiles
  the Go binary. Pinned to a release tag rather than `main`, so a deploy is
  repeatable.
- **No `UserNS=keep-id`.** The image runs as root and never drops privileges,
  so under rootless Podman container root already maps to your own uid and the
  database comes out owned by you. `keep-id` would map root to a subuid that
  cannot write it.
- **Its own HTTPS port, not a sub-path.** The WebAPI has no base-path setting,
  and CORS matches on the origin — scheme, host and port — which a sub-path
  cannot change.
- **Legacy ICQ off.** `ICQ_LEGACY_ENABLED=false` turns off only the vintage ICQ
  protocols, v2–v5, which are UDP — and `direct_ports` does not understand UDP,
  so publishing that port would mean one nothing here can check or confine. It
  is not all ICQ: an ICQ client that speaks OSCAR connects on 5190 like any
  other, accounts carry an `is_icq` flag, and the management API has
  `PUT /user/{screenname}/icq` for UINs.
- **Relay off.** The rendezvous relay carries direct IM and file transfers
  through the server so clients need no port forwarding. Turning it on needs
  either its own direct port or `RELAY_SHARED_PORT_WAIT`, which delays *every*
  OSCAR connection by that long before the server says hello.

## If something looks wrong

- **Clients cannot connect, but the unit is active.** Check what the server is
  advertising: `podman exec open-oscar-server env | grep ADVERTISED`. If it
  says `127.0.0.1`, `instance.env` is missing or unreadable. Also confirm ufw
  is active — without the `tailscale0` rule nothing reaches 5190.
- **A client resolves nothing.** Vintage clients on old operating systems may
  not use MagicDNS. Put the tailnet IP in
  `OSCAR_ADVERTISED_LISTENERS_PLAIN` instead of the name.
- **The browser client fails with a CORS error.** `WEBAPI_ALLOWED_ORIGINS` must
  match the origin exactly, including the port, and the port is `8446` — the
  Caddy route — not `8081`.

## Operating it

```sh
systemctl --user status open-oscar-server.service
journalctl --user -u open-oscar-server.service -n 40
nav doctor open-oscar-server
```

The database is `~/srv/open-oscar-server/data/oscar.sqlite`: accounts, buddy
lists and offline messages. That is the thing to back up.
