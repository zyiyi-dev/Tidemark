from __future__ import annotations

import struct
import sys
from pathlib import Path


CHUNKS = (
    ("icp4", "icon_16x16.png"),
    ("icp5", "icon_32x32.png"),
    ("icp6", "icon_32x32@2x.png"),
    ("ic07", "icon_128x128.png"),
    ("ic08", "icon_256x256.png"),
    ("ic09", "icon_512x512.png"),
    ("ic10", "icon_512x512@2x.png"),
)


def create_icns(iconset: Path, output: Path) -> None:
    chunks: list[bytes] = []
    for chunk_type, filename in CHUNKS:
        payload = (iconset / filename).read_bytes()
        chunks.append(struct.pack(">4sI", chunk_type.encode("ascii"), len(payload) + 8) + payload)
    body = b"".join(chunks)
    output.write_bytes(struct.pack(">4sI", b"icns", len(body) + 8) + body)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: create_icns.py ICONSET OUTPUT")
    create_icns(Path(sys.argv[1]), Path(sys.argv[2]))
