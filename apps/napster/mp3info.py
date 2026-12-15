"""Bitrate, sample rate and duration from an MP3's first audio frame.

`SharedFile` carries all three and a client displays them, so they have to be
real. The primitive has no parser for this: it is deliberately protocol only.
"""
from __future__ import annotations

from pathlib import Path

# MPEG-1 Layer III. Index 0 is "free" and 15 is reserved; both are invalid here.
_BITRATE_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_BITRATE_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
_RATES = {3: (44100, 48000, 32000),    # MPEG-1
          2: (22050, 24000, 16000),    # MPEG-2
          0: (11025, 12000, 8000)}     # MPEG-2.5


def id3v2_length(head: bytes) -> int:
    """Bytes of ID3v2 tag at the start, or 0. Refuses to guess."""
    if len(head) < 10 or head[:3] != b"ID3":
        return 0
    sz = head[6:10]
    if any(b & 0x80 for b in sz):      # not syncsafe: do not compute from it
        return 0
    return 10 + ((sz[0] << 21) | (sz[1] << 14) | (sz[2] << 7) | sz[3])


def _parse_header(b: bytes) -> tuple[int, int] | None:
    """(bitrate kbps, frequency Hz) from four header bytes, or None."""
    if len(b) < 4 or b[0] != 0xFF or (b[1] & 0xE0) != 0xE0:
        return None
    version = (b[1] >> 3) & 0x03       # 1 is reserved
    layer = (b[1] >> 1) & 0x03         # 1 == Layer III
    if version == 1 or layer != 1:
        return None
    table = _BITRATE_V1_L3 if version == 3 else _BITRATE_V2_L3
    bitrate = table[(b[2] >> 4) & 0x0F]
    rate_idx = (b[2] >> 2) & 0x03
    if bitrate == 0 or rate_idx == 3:
        return None
    return bitrate, _RATES[version][rate_idx]


def probe(path: str | Path, *, scan: int = 1 << 16) -> tuple[int, int, int]:
    """Return (bitrate, frequency, seconds). Zeros when it cannot be read.

    Duration assumes constant bitrate, which is what the period tools did and
    what a VBR file will be slightly wrong about. A wrong duration is cosmetic;
    a wrong size or checksum is not, and those come from the file itself.
    """
    p = Path(path)
    try:
        size = p.stat().st_size
        with p.open("rb") as fp:
            head = fp.read(10)
            skip = id3v2_length(head)
            fp.seek(skip)
            buf = fp.read(scan)
    except OSError:
        return 0, 0, 0

    # The tag length is not always exact and some files pad, so scan for sync.
    for i in range(len(buf) - 4):
        if buf[i] != 0xFF:
            continue
        parsed = _parse_header(buf[i:i + 4])
        if parsed:
            bitrate, freq = parsed
            audio = max(size - skip - i, 0)
            seconds = int(audio * 8 / (bitrate * 1000)) if bitrate else 0
            return bitrate, freq, seconds
    return 0, 0, 0
