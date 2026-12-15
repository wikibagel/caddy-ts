#!/usr/bin/env python3
"""Entry point for the Napster primitive.

The primitive is a substrate with no entry points by design, so this file is
the whole of the app: it reads configuration from the environment and calls
serve(). Everything it can configure is a parameter of serve_async().
"""
import logging
import os
import sys

from napster_primitive import serve

from backend import Collection, TailnetBackend


def env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        sys.exit(f"{name}={raw!r} is not an integer")


def main():
    logging.basicConfig(
        level=os.environ.get("NAPSTER_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    # What the metaserver tells a client to dial. It has to be an address the
    # client can actually reach, so it is deployment-specific and comes from
    # instance.env rather than from this repo. Empty means "tell them
    # 127.0.0.1", which only works for a client on this host.
    advertise = os.environ.get("NAPSTER_ADVERTISE", "").strip() or None

    # 0 turns the peer server off. It only matters when the user sharing a file
    # is not a real client, which is exactly the fabricated-owner case.
    data_port = env_int("NAPSTER_DATA_PORT", 6700)

    # The address a client is told to dial for a fabricated owner's files. It
    # has to be reachable from the client, so it is the tailnet address and
    # comes from instance.env. 127.0.0.1 would send the client to itself.
    peer_host = os.environ.get("NAPSTER_PEER_IP", "127.0.0.1").strip() or "127.0.0.1"

    library = os.environ.get("NAPSTER_LIBRARY", "").strip()
    if library:
        # Indexing reads every byte once, for the checksums. It is seconds, not
        # minutes, and happens before the port opens: a client that can connect
        # can already search.
        collection = Collection(
            library,
            seed=env_int("NAPSTER_SEED", 1337),
            owners=env_int("NAPSTER_OWNERS", 24),
        )
        collection.build()
        backend = TailnetBackend(collection, peer_host=peer_host,
                                 peer_port=data_port or 6700)
    else:
        logging.getLogger("napster").info(
            "NAPSTER_LIBRARY unset: serving real peers only, no collection")
        backend = TailnetBackend(peer_host=peer_host,
                                 peer_port=data_port or 6700)

    serve(
        backend,
        host=os.environ.get("NAPSTER_HOST", "0.0.0.0"),
        port=env_int("NAPSTER_PORT", 8888),
        metaserver_port=env_int("NAPSTER_METASERVER_PORT", 8875) or None,
        advertise=advertise,
        data_port=data_port or None,
    )


if __name__ == "__main__":
    main()
