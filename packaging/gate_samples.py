"""Samples and checks for the release gate. Runs in the gate's own environment.

    gate_samples.py make FOLDER             write one photo per format the packaged app has to open
    gate_samples.py check INPUT OUTPUT      compare what the packaged app wrote with those photos
    gate_samples.py explorer APP            print the command the Explorer menu gets for APP
"""

import struct
import sys
from pathlib import Path

SIZE = (256, 192)
COLOR = (52, 98, 148)
ENCODED = ("bmp", "heic", "avif", "jxl", "webp")


def _dng(path: Path) -> None:
    """Write a small camera RAW file: one gray picture behind a color filter."""
    width, height = SIZE
    pixels = struct.pack("<H", 12000) * (width * height)
    ascii_, short, long_, rational, byte, srational = 2, 3, 4, 5, 1, 10
    one = (1, 1)
    entries = [
        (254, long_, [0]), (256, long_, [width]), (257, long_, [height]), (258, short, [16]),
        (259, short, [1]), (262, short, [32803]), (271, ascii_, b"Gate\0"), (272, ascii_, b"Sample\0"),
        (273, long_, [0]), (274, short, [1]), (277, short, [1]), (278, long_, [height]),
        (279, long_, [len(pixels)]), (284, short, [1]), (33421, short, [2, 2]),
        (33422, byte, b"\0\1\1\2"), (50706, byte, b"\1\4\0\0"), (50708, ascii_, b"Gate Sample\0"),
        (50717, long_, [65535]),
        (50721, srational, [one, (0, 1), (0, 1), (0, 1), one, (0, 1), (0, 1), (0, 1), one]),
        (50728, rational, [one, one, one]), (50778, short, [21]),
    ]
    directory_end = 8 + 2 + 12 * len(entries) + 4
    formats = {short: "<H", long_: "<I", rational: "<II", srational: "<ii"}
    extra, table = b"", b""
    pixels_at = None
    for tag, kind, values in entries:
        if isinstance(values, bytes):
            data, count = values, len(values)
        else:
            items = [value if isinstance(value, tuple) else (value,) for value in values]
            data, count = b"".join(struct.pack(formats[kind], *item) for item in items), len(values)
        if tag == 273:
            pixels_at = len(table) + 8
        if len(data) > 4:
            field = struct.pack("<I", directory_end + len(extra))
            extra += data + b"\0" * (len(data) % 2)
        else:
            field = data.ljust(4, b"\0")
        table += struct.pack("<HHI", tag, kind, count) + field
    table = (table[:pixels_at] + struct.pack("<I", directory_end + len(extra)) + table[pixels_at + 4:])
    path.write_bytes(b"II*\0" + struct.pack("<IH", 8, len(entries)) + table + b"\0" * 4 + extra + pixels)


def make(folder: Path) -> None:
    import pillow_heif
    import pillow_jxl  # noqa: F401  adds JPEG XL to Pillow
    from PIL import Image

    pillow_heif.register_heif_opener()
    for extension in ENCODED:
        Image.new("RGB", SIZE, COLOR).save(folder / f"sample.{extension}", quality=95)
    _dng(folder / "sample.dng")


def check(source: Path, output: Path) -> None:
    import pillow_jxl  # noqa: F401
    from PIL import Image

    inputs = sorted(path.name for path in source.iterdir())
    read = sorted((output / "read").iterdir())
    if len(read) != len(inputs):
        raise SystemExit(f"{len(inputs)} samples {inputs}, but {len(read)} outputs {[p.name for p in read]}")
    written = [path for folder in sorted(output.glob("write-*")) for path in folder.iterdir()]
    if len(written) != 5:
        raise SystemExit(f"expected 5 written formats, found {[path.name for path in written]}")
    gray = 0
    for path in read + written:
        with Image.open(path) as image:
            if image.size != SIZE:
                raise SystemExit(f"{path.name} is {image.size}")
            middle = image.convert("RGB").getpixel((SIZE[0] // 2, SIZE[1] // 2))
        if all(abs(got - want) <= 6 for got, want in zip(middle, COLOR)):
            continue
        if path in read and max(middle) - min(middle) <= 40 and min(middle) > 20:
            gray += 1  # the RAW file
            continue
        raise SystemExit(f"{path.name} has the color {middle}")
    if gray != 1:
        raise SystemExit(f"{gray} outputs look like the RAW sample")
    print(f"{len(read)} formats read, {len(written)} written")


def explorer(app: str) -> None:
    """Point HKEY_CURRENT_USER at a test key, so the real Explorer menu stays as it is."""
    import ctypes
    import winreg

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import imgconverter

    test_key = r"Software\ImgConverterReleaseGate"
    command_key = r"Software\Classes\SystemFileAssociations\image\shell\ImgConverter\command"
    override = ctypes.WinDLL("advapi32").RegOverridePredefKey
    override.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user = winreg.HKEY_CURRENT_USER
    with winreg.CreateKey(user, test_key) as test_hive:
        if error := override(user, int(test_hive)):
            raise SystemExit(f"no test key: error {error}")
        try:
            sys.frozen, sys.executable = True, app
            if imgconverter._install_shell_integration():
                raise SystemExit("the Explorer menu wasn't installed")
            command = winreg.QueryValue(user, command_key)
            if imgconverter._install_shell_integration(uninstall=True):
                raise SystemExit("the Explorer menu wasn't removed")
        finally:
            override(user, None)
    _delete_tree(winreg, user, test_key)
    print(command)


def _delete_tree(winreg, root, name: str) -> None:
    with winreg.OpenKey(root, name) as key:
        children = [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
    for child in children:
        _delete_tree(winreg, root, f"{name}\\{child}")
    winreg.DeleteKey(root, name)


if __name__ == "__main__":
    action, *values = sys.argv[1:]
    if action == "make":
        make(Path(values[0]))
    elif action == "check":
        check(Path(values[0]), Path(values[1]))
    elif action == "explorer":
        explorer(values[0])
    else:
        raise SystemExit(f"unknown action {action}")
