# napster

A server for the original **Napster 2.0 BETA 9** client (build `02b09`,
`napster.exe` 1,548,288 bytes, 10 January 2001), built from the
`napster-sandbox` protocol primitive vendored into this directory. Three binary
TCP ports, no HTTP, no Caddy route, no state.

The primitive's observed behaviours were captured against **BETA 9.4**, which
is what the client reports as `"v2.0 BETA 9.4"` at login. Where the period
specification and that capture disagree, the primitive follows the capture --
the checksum form most of all, which is `<md5>-<bytes-hashed>` over the file
after its ID3v2 tag rather than the spec's bare MD5 over a fixed prefix. Other
point releases of BETA 9 are untested here.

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

## What it shares

Two populations at once, which a client cannot tell apart because both ride the
same 201/203/204 and the same peer wire.

**Real peers.** Anyone logged in from the tailnet. The server already records
their announced library on their session, so their files are searchable live and
transfer client-to-client; the server only brokers the rendezvous and no bytes
pass through it.

**One fabricated collection.** Downtify's download tree, mounted read-only at
`/library` and attributed to invented users who have no socket. Those transfers
are served by the primitive's own peer server, on 6700.

The fabrication follows the sandbox's rules: owners are assigned once at index
time and cluster by directory, so the same track is always offered by the same
person and browsing them shows a coherent library. Paths are restaged onto
period Windows roots (`C:\My Documents\My Music` and six others), so the real
layout never crosses the wire, and `NAPSTER_SEED` makes the whole population
reproducible across restarts.

Indexing reads every byte once, for the checksums: about **20 seconds for
10 GB**, before the port opens. A client that can connect can already search.

Set `NAPSTER_LIBRARY=` empty to serve real peers only.

## Anyone on the tailnet can log in as anyone

The primitive's default backend auto-registers: it accepts **any nick with any
password**, because period servers did and because a sandbox wants to be easy
to get into. This app keeps that default, so there is no account list and no
authentication — a client that reaches 8888 can log in as any name not already
taken, and download anything shared.

That is a deliberate choice for a tailnet of people you know, and the wrong one
anywhere else. Changing it means overriding `authenticate()` in `backend.py`;
it is not a setting.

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
