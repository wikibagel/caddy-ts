# napster

A server for the original **Napster 2.0 BETA 9** client, built from the
`napster-sandbox` protocol primitive vendored into this directory. Three binary
TCP ports, no HTTP, no Caddy route, no state.

## Before the first deploy

One file has to exist, because it holds an address specific to your machine and
so is never committed:

```sh
mkdir -p ~/srv/napster/config
cat > ~/srv/napster/config/instance.env <<'ENV'
NAPSTER_ADVERTISE=<your-host>.<your-tailnet>.ts.net:8888
ENV
chmod 600 ~/srv/napster/config/instance.env
```

`NAPSTER_ADVERTISE` is what the **metaserver** tells a client to dial. A client
contacts port 8875 first and is redirected to whatever this says, so it has to
be an address that client can actually reach — not `127.0.0.1`, unless the
client is on this host. The unit asserts the file exists and refuses to start
without it, rather than starting with a wrong address.

Then:

```sh
nav deploy napster
```

## Ports

| Port | What it is | Proxied |
|---|---|---|
| 8875 | the metaserver — **first contact**, hands back the address below | no |
| 8888 | the protocol itself | no |
| 6700 | the peer data port | no |

None can go through Caddy: they are binary protocols a client dials by address.
They are named in `direct_ports` and published on every address, so **ufw's
`tailscale0` rule is the only thing keeping them off the wider network.** Keep
ufw active.

6700 and not 6699 is deliberate: the client wants 6699 for its own uploads and
drops into firewall mode if it cannot bind it.

## Pointing a client at it

Set the client's server to your advertised host and port 8875, not 8888. The
metaserver is first contact and will redirect it.

Check the redirect is right before blaming the client:

```sh
nc <your-host>.<your-tailnet>.ts.net 8875
```

It should print exactly what you put in `NAPSTER_ADVERTISE`. If it prints
`127.0.0.1:8888`, the file is missing or empty and the client will dial itself.

## What it does and does not do

It is the **substrate**: framing, the message number space, the checksum
convention, the session registry, the dispatch core, the peer wire and the
metaserver. A real client logs in, chats, browses and can transfer real bytes.

It is **empty**. There are no shared files, no fabricated users and no search
results, because those live in the provider surface that is deliberately not
part of the primitive. Logging in and finding nothing is the expected result
today, not a fault.

## The primitive is vendored, not forked

`napster_primitive.py` is a copy. `PROVENANCE.md` records the repo and commit it
came from. Fixes belong upstream, where the brief and the conformance tests
live; do not edit the copy here.

## If something looks wrong

```sh
nav doctor napster
systemctl --user status napster.service
journalctl --user -u napster.service -n 40
```

A server that will not start almost always means `instance.env` is missing: the
unit's `AssertPathExists` fails before the container runs, which journalctl
reports as an assertion failure rather than an application error.
