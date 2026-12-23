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

Then deploy:

```sh
nav deploy open-oscar-server
```

The first one is slower than the other apps and for a different reason: there is
no published image, so Podman compiles the Go binary from source. Later deploys
reuse the build cache and are quick.

Building from source needs a registry for upstream's unqualified `FROM
golang:...` to resolve against. `install.sh` writes
`~/.config/containers/registries.conf` for exactly this, but a host set up
before that was added will not have it, and the build fails on its first line:

```
short-name "golang:1.27.2-alpine" did not resolve to an alias and no
unqualified-search registries are defined
```

If that happens, create the file and deploy again:

```sh
mkdir -p ~/.config/containers
echo 'unqualified-search-registries = ["docker.io"]' \
  > ~/.config/containers/registries.conf
```

Apps that pull a published image name it in full in `app.toml`, which is why
nothing else here needs this.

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
curl http://127.0.0.1:8082/user \
  --json '{"screen_name":"your-screen-name","password":"your-password"}'
```

A screen name is **3-16 characters**, enforced server-side like the password
limits below. Anything shorter comes back as
`invalid screen name: screen name must be between 3 and 16 characters`, with a
`400` and no account created.

A **numeric** screen name in the range 10000-2147483646 creates an ICQ account
instead of an AIM one — `NewAccountCreator` branches on `IsUIN()`, and the
account carries an `is_icq` flag. The UIN is the identity, so it cannot be
renamed later.

Password limits differ by account type, and both are enforced server-side:

| Account | Password length |
|---|---|
| AIM | 4-16 characters |
| ICQ | **6-8 characters** |

The ICQ ceiling comes from what old ICQ clients could store, so an ICQ account
cannot be given a strong password however much you want to.

## Connecting a client

Point a client at the host and port in `OSCAR_ADVERTISED_LISTENERS_PLAIN` — not
at the Caddy route, which carries only the WebAPI. Upstream's
[AIM](https://github.com/mk6i/open-oscar-server/blob/main/docs/CLIENT.md) and
[ICQ](https://github.com/mk6i/open-oscar-server/blob/main/docs/CLIENT_ICQ.md)
guides cover each version; what follows is only what cost time here.

**AIM 5.x** takes it in the UI: sign-on screen → `Setup` → *Sign On/Off* →
*Connection* → Host and Port. This works, and is the path to start with.

**ICQ 2000b ignores the UI entirely.** It reads the server only from the
registry, and silently uses ICQ's long-dead defaults otherwise, so the symptom
is *no packets reach the server at all* rather than any error. Set:

```
HKEY_CURRENT_USER\Software\Mirabilis\ICQ\DefaultPrefs
  Default Server Host  =  <your-host>.<your-tailnet>.ts.net
```

Under Wine that lives in `<prefix>/user.reg`, not `system.reg`, and key paths
there use **doubled** backslashes. Two traps: the client must be closed while
you edit, because Wine rewrites `user.reg` when it exits and will discard the
change; and the key may not exist at all after install — only subkeys of it,
like `DefaultPrefs\Ate`. Upstream also warns not to complete the registration
wizard before setting this, as doing so triggers a bug where the client stops
remembering the hostname and saved passwords.

**ICQ 2001-2002** sit between the two. **ICQ 2003, 4 and 5** take the host in a
plain `Setup` dialog and keep contact lists server-side, but upstream says they
"do not run reliably under WINE — use native Windows."

## Clients that connect but show nothing

ICQ 2000b will authenticate, sign on, receive a relayed message and display
nothing. That is the client, not the server:

- Classic ICQ never opens a window for an incoming message. It flashes an icon
  in the Windows system tray, and under Wine that tray is often not surfaced at
  all, so the only notification there was is invisible.
- A message from someone **not on the contact list** appears nowhere else — not
  in the contact list window.
- ICQ 2000b predates AOL unifying the two networks, so its add-user dialog
  understands numeric UINs only and cannot add an AIM screen name. Cross-network
  contacts need a 2003-era client. Two ICQ accounts can add each other normally.

Before blaming a client, confirm the server's side. Set `LOG_LEVEL=debug` and
send one message; a delivered message looks like this, where the final line's
`ip` is the recipient client's own connection:

```
RelayToScreenNameActiveOnly: found session, relaying recipient=<uin>
    food_group=ICBM sub_group=ICBMChannelMsgToClient instances=1 inactive=false
client request -> server response: ICBMChannelMsgToHost -> ICBMHostAck
client request: ICBM ICBMChannelMsgToClient ip=...
```

If those appear, the server accepted, relayed and acknowledged the message, and
anything missing after that is the receiving client. Put `LOG_LEVEL` back to
`info` afterwards; debug logs every SNAC.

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
