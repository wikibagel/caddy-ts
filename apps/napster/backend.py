"""A backend that serves two populations at once.

* **Real peers.** Clients logged in on the tailnet, whose shares the server
  already records on their session. Their files are indexed live and transfer
  client-to-client, with the server only brokering the rendezvous.
* **One fabricated owner.** A library on disk -- a Downtify download tree --
  attributed to invented users who have no socket, and served by the
  primitive's own `PeerServer`.

A client cannot tell the two apart: both ride the same 201/203/204 and the same
peer wire. Everything fabricated is labelled as fabricated in the log, never to
the client, because the client has no field for it.
"""
from __future__ import annotations

import hashlib
import logging
import os
import random
import re
from pathlib import Path

from napster_primitive import (
    Backend, Hit, LocalFile, Session, SharedFile, checksum_matches,
    checksum_of, ip_to_wire,
)

import mp3info

log = logging.getLogger("napster.backend")

# OpenNap's own sample.filter: searching for these alone matched everything,
# which is why the original servers dropped them.
STOPWORDS = frozenset("""
napster mp3 mp3s mp3z winamp scour scooby my music download downloads desktop
documents program windows various remix songs 01 02 03
""".split()) | frozenset("abcdefghijklmnopqrstuvwxyz")

_SPLIT = re.compile(r"[^0-9a-z]+")

# Seven roots so a result list does not look generated from one template.
WINDOWS_ROOTS = (
    r"C:\My Documents\My Music",
    r"C:\WINDOWS\Desktop\mp3",
    r"D:\Music",
    r"C:\Program Files\Napster\Music",
    r"C:\My Documents\mp3",
    r"E:\audio",
    r"C:\WINDOWS\Desktop\My Music",
)

_SYLL_A = ("dj", "mc", "lil", "big", "the", "dark", "blue", "red", "mad",
           "cyber", "neo", "star", "moon", "iron", "silver", "fast")
_SYLL_B = ("wolf", "hawk", "rider", "angel", "ninja", "surfer", "dragon",
           "pilot", "raven", "tiger", "phoenix", "coder", "moose", "bass")


def tokenize(text: str) -> set[str]:
    """Split on non-alphanumerics, fold case, drop stopwords."""
    return {t for t in _SPLIT.split(text.lower()) if t and t not in STOPWORDS}


class Collection:
    """A directory indexed as a population of invented owners."""

    def __init__(self, root: str | Path, *, seed: int = 1337,
                 spread: float = 0.12, owners: int = 24,
                 index_path_depth: int = 2) -> None:
        self.root = Path(root)
        self.seed = seed
        self.spread = spread
        self.owner_count = owners
        self.index_path_depth = index_path_depth
        #: restaged filename -> real path on disk. One way, never a join.
        self.sources: dict[str, Path] = {}
        #: restaged filename -> SharedFile
        self.files: dict[str, SharedFile] = {}
        #: restaged filename -> owner nick
        self.owner: dict[str, str] = {}
        #: owner nick -> set of restaged filenames
        self.by_owner: dict[str, set[str]] = {}
        #: token -> set of restaged filenames
        self.index: dict[str, set[str]] = {}
        self.nicks: tuple[str, ...] = ()

    # -- building ----------------------------------------------------------
    def _make_nicks(self, rng: random.Random) -> tuple[str, ...]:
        out: set[str] = set()
        while len(out) < self.owner_count:
            nick = rng.choice(_SYLL_A) + rng.choice(_SYLL_B)
            if rng.random() < 0.45:
                nick += str(rng.randint(2, 99))
            out.add(nick[:24])
        return tuple(sorted(out))

    def build(self) -> None:
        """Walk the root and index it. Reads every byte once, for checksums."""
        if not self.root.is_dir():
            log.warning("collection root %s does not exist; sharing nothing",
                        self.root)
            return
        rng = random.Random(self.seed)
        self.nicks = self._make_nicks(rng)
        # Owners cluster by directory, because a real shared folder is a
        # collection rather than a sample.
        dir_owner: dict[Path, str] = {}
        count = 0
        for path in sorted(self.root.rglob("*.mp3")):
            if any(part.startswith(".") for part in path.relative_to(self.root).parts):
                continue                      # .metadata and friends
            parent = path.parent
            if parent not in dir_owner or rng.random() < self.spread:
                dir_owner[parent] = rng.choice(self.nicks)
            self._add(path, dir_owner[parent], rng)
            count += 1
        log.info("collection: %d files, %d owners, %d tokens (fabricated)",
                 count, len(self.by_owner), len(self.index))

    def _restage(self, path: Path, nick: str, rng: random.Random) -> str:
        root = WINDOWS_ROOTS[
            int(hashlib.md5(nick.encode()).hexdigest(), 16) % len(WINDOWS_ROOTS)]
        rel = path.relative_to(self.root)
        staged = root + "\\" + "\\".join(rel.parts)
        if staged in self.sources:            # filename is identity on this wire
            stem, ext = staged.rsplit(".", 1)
            n = 2
            while f"{stem} ({n}).{ext}" in self.sources:
                n += 1
            staged = f"{stem} ({n}).{ext}"
        return staged

    def _add(self, path: Path, nick: str, rng: random.Random) -> None:
        try:
            size = path.stat().st_size
            checksum = str(checksum_of(path))
        except OSError as e:
            log.warning("skipping %s: %s", path, e)
            return
        bitrate, freq, seconds = mp3info.probe(path)
        staged = self._restage(path, nick, rng)
        self.sources[staged] = path
        self.files[staged] = SharedFile(filename=staged, checksum=checksum,
                                        size=size, bitrate=bitrate,
                                        frequency=freq, seconds=seconds)
        self.owner[staged] = nick
        self.by_owner.setdefault(nick, set()).add(staged)
        # Index only the last components, as the original did: indexing the
        # whole path makes every file match a search for "documents".
        tail = "\\".join(staged.split("\\")[-self.index_path_depth:])
        for token in tokenize(tail):
            self.index.setdefault(token, set()).add(staged)

    # -- querying ----------------------------------------------------------
    def search(self, terms):
        """ANDed posting lists; no terms matches nothing, never everything."""
        sets = [self.index.get(t, set()) for t in terms]
        if not sets or any(not s for s in sets):
            return set()
        return set.intersection(*sets)


class TailnetBackend(Backend):
    """Real peers from the registry, plus one fabricated collection."""

    def __init__(self, collection: Collection | None = None, *,
                 peer_host: str = "127.0.0.1", peer_port: int = 6700,
                 link_type: int = 6) -> None:
        self.collection = collection or Collection("/nonexistent")
        self.peer_host = peer_host
        self.peer_port = peer_port
        self.link_type = link_type
        self.registry = None

    def bind(self, registry) -> None:
        self.registry = registry

    # -- identity ----------------------------------------------------------
    def motd(self):
        n = len(self.collection.files)
        yield f"{n} files shared by this server."
        yield "Real clients on this tailnet share with each other directly."

    # -- library -----------------------------------------------------------
    def _peer_hits(self, terms, requester: str):
        """Live shares off the registry: ip and link_type come from the session."""
        if self.registry is None:
            return
        for session in self.registry:
            if session.nick == requester:
                continue                      # never the requester's own files
            for shared in session.shared.values():
                tail = shared.filename.replace("/", "\\").split("\\")
                hay = tokenize("\\".join(tail[-2:]))
                if not terms <= hay:
                    continue
                yield Hit(filename=shared.filename, checksum=shared.checksum,
                          size=shared.size, bitrate=shared.bitrate,
                          frequency=shared.frequency, seconds=shared.seconds,
                          nick=session.nick, ip=ip_to_wire(session.ip),
                          link_type=session.link_type)

    def _collection_hits(self, terms, requester: str):
        ip = ip_to_wire(self.peer_host)
        for name in self.collection.search(terms):
            nick = self.collection.owner[name]
            if nick == requester:
                continue
            f = self.collection.files[name]
            yield Hit(filename=f.filename, checksum=f.checksum, size=f.size,
                      bitrate=f.bitrate, frequency=f.frequency,
                      seconds=f.seconds, nick=nick, ip=ip,
                      link_type=self.link_type)

    def search(self, *, terms, requester: str, max_results: int):
        wanted = {t.lower() for t in terms if t}
        wanted = {t for t in wanted if t not in STOPWORDS}
        if not wanted:
            return ()
        out = []
        for hit in self._peer_hits(wanted, requester):
            out.append(hit)
            if len(out) >= max_results:
                return out
        for hit in self._collection_hits(wanted, requester):
            out.append(hit)
            if len(out) >= max_results:
                break
        return out

    def browse(self, nick: str):
        if self.registry is not None:
            session = self.registry.get(nick)
            if session is not None:
                return list(session.shared.values())
        return [self.collection.files[n]
                for n in sorted(self.collection.by_owner.get(nick, ()))]

    def resume(self, checksum: str, size: int):
        out = []
        for name, f in self.collection.files.items():
            if f.size == size and checksum_matches(f.checksum, checksum):
                out.append(Hit(filename=f.filename, checksum=f.checksum,
                               size=f.size, bitrate=f.bitrate,
                               frequency=f.frequency, seconds=f.seconds,
                               nick=self.collection.owner[name],
                               ip=ip_to_wire(self.peer_host),
                               link_type=self.link_type))
        return out

    # -- rendezvous --------------------------------------------------------
    def resolve(self, *, requester: Session, nick: str, filename: str):
        if self.registry is not None:
            session = self.registry.get(nick)
            if session is not None:
                shared = session.shared.get(filename)
                if shared is None:
                    return None
                # Read the port live: 703 takes effect immediately.
                return (ip_to_wire(session.ip), session.data_port,
                        shared.checksum, session.link_type)
        f = self.collection.files.get(filename)
        if f is None or self.collection.owner.get(filename) != nick:
            return None
        return (ip_to_wire(self.peer_host), self.peer_port, f.checksum,
                self.link_type)

    def source_for(self, filename: str):
        """Bytes for a file this backend listed. A dict lookup, never a join:
        the filename in a peer request is text the client supplies."""
        path = self.collection.sources.get(filename)
        return LocalFile(path) if path is not None else None

    def ping_ms(self, nick: str):
        if nick in self.collection.by_owner:
            return 18
        return None
