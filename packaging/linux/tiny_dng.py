"""Write a small camera RAW file (a Bayer DNG) for the Linux guests and the RAW soak test.

    python3 packaging/linux/tiny_dng.py out.dng

Only the standard library, so it runs in a bare guest. The picture is a
64 by 48 RGGB mosaic of a gradient, 16 bits per sample.
"""
import struct
import sys

WIDTH, HEIGHT = 64, 48
FORMATS = {1: "B", 3: "H", 4: "I", 5: "II", 10: "ii"}


def mosaic() -> bytes:
    rows = []
    for y in range(HEIGHT):
        red, blue = [4096 + x * 800 for x in range(WIDTH)], 6000 + y * 400
        green = [30000 - x * 300 for x in range(WIDTH)]
        row = [(red[x], green[x])[x % 2] if y % 2 == 0 else (green[x], blue)[x % 2] for x in range(WIDTH)]
        rows.append(struct.pack(f"<{WIDTH}H", *row))
    return b"".join(rows)


def encode(kind, values) -> tuple[bytes, int]:
    if kind == 2:
        return values.encode() + b"\0", len(values) + 1
    if kind in (5, 10):
        return b"".join(struct.pack("<" + FORMATS[kind], *pair) for pair in values), len(values)
    return struct.pack(f"<{len(values)}{FORMATS[kind]}", *values), len(values)


def tiff(entries, pixels: bytes) -> bytes:
    """A little-endian TIFF with one directory and one strip; entries are (tag, type, values)."""
    entries = sorted(entries + [(273, 4, [0]), (279, 4, [len(pixels)])])
    encoded = [(tag, kind, *encode(kind, values)) for tag, kind, values in entries]
    head = 8 + 2 + 12 * len(entries) + 4
    pixels_at = head + sum(len(payload) + len(payload) % 2 for *_, payload, _ in encoded if len(payload) > 4)
    body, data = b"", b""
    for tag, kind, payload, count in encoded:
        if tag == 273:
            payload = struct.pack("<I", pixels_at)
        if len(payload) <= 4:
            body += struct.pack("<HHI", tag, kind, count) + payload.ljust(4, b"\0")
        else:
            body += struct.pack("<HHII", tag, kind, count, head + len(data))
            data += payload + b"\0" * (len(payload) % 2)
    return b"II*\0" + struct.pack("<IH", 8, len(entries)) + body + b"\0\0\0\0" + data + pixels


def main(path: str) -> None:
    identity = [(1, 1), (0, 1), (0, 1), (0, 1), (1, 1), (0, 1), (0, 1), (0, 1), (1, 1)]
    entries = [
        (254, 4, [0]), (256, 4, [WIDTH]), (257, 4, [HEIGHT]), (258, 3, [16]), (259, 3, [1]),
        (262, 3, [32803]), (271, 2, "ImgConverter"), (272, 2, "Test Camera"), (274, 3, [1]),
        (277, 3, [1]), (278, 4, [HEIGHT]), (284, 3, [1]), (33421, 3, [2, 2]), (33422, 1, [0, 1, 1, 2]),
        (50706, 1, [1, 4, 0, 0]), (50708, 2, "ImgConverter Test Camera"), (50714, 3, [0]),
        (50717, 3, [65535]), (50721, 10, identity), (50728, 5, [(1, 1)] * 3), (50778, 3, [21]),
    ]
    with open(path, "wb") as out:
        out.write(tiff(entries, mosaic()))


if __name__ == "__main__":
    main(sys.argv[1])
