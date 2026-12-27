"""Files that broke other converters, through every output this app writes.

- XL Converter issue 182: a single-page TIFF exported from Lightroom wasn't converted.
- Super User 1839145: tools that treat an iPhone HEIC's tiles as separate pictures.
- ImageGlass 10.1: semi-transparent pixels came out darker after saving.
- Filee issue 2076: memory grew over a long RAW batch (opt-in soak test below).
"""
import importlib.util
import os
import re
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from PIL import Image

import imgconverter
from imgconverter import ConvertOptions, convert_file
from tests.test_roundtrip import _tiff_directory

REPO = Path(__file__).resolve().parent.parent
LIGHTROOM_COLOR = (40000, 20000, 10000)


def outputs() -> list[str]:
    found = ["jpeg", "png", "webp", "tiff"]
    found += ["avif"] * imgconverter.HAS_AVIF + ["jxl"] * imgconverter.HAS_JXL
    return found + ["htj2k"] * (imgconverter._htj2k_codec() is not None)


def lightroom_tiff(path: Path, width: int = 48, height: int = 32) -> Path:
    """One page the way Lightroom Classic exports it: 16-bit RGB, ZIP with a horizontal
    predictor, an sRGB profile, XMP and an EXIF directory."""
    row = struct.pack(">3H", *LIGHTROOM_COLOR) + bytes(6 * (width - 1))  # each sample minus the one before
    pixels = zlib.compress(row * height)
    xmp = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"/></x:xmpmeta>'

    def first(exif_at: int, pixels_at: int) -> bytes:
        return _tiff_directory([
            (256, 4, 1, struct.pack(">I", width)), (257, 4, 1, struct.pack(">I", height)),
            (258, 3, 3, struct.pack(">3H", 16, 16, 16)), (259, 3, 1, struct.pack(">H", 8)),
            (262, 3, 1, struct.pack(">H", 2)), (273, 4, 1, struct.pack(">I", pixels_at)),
            (277, 3, 1, struct.pack(">H", 3)), (278, 4, 1, struct.pack(">I", height)),
            (279, 4, 1, struct.pack(">I", len(pixels))), (284, 3, 1, struct.pack(">H", 1)),
            (305, 2, 48, b"Adobe Photoshop Lightroom Classic 14.1 (Windows)"),
            (317, 3, 1, struct.pack(">H", 2)), (700, 1, len(xmp), xmp),
            (34665, 4, 1, struct.pack(">I", exif_at)),
            (34675, 7, len(profile := imgconverter._srgb_profile()), profile),
        ], 8)

    exif_at = 8 + len(first(0, 0))
    exif = _tiff_directory([(36867, 2, 20, b"2026:12:01 10:00:00\0")], exif_at)
    path.write_bytes(b"MM\0*" + struct.pack(">I", 8) + first(exif_at, exif_at + len(exif)) + exif + pixels)
    return path


def converted(src: Path, folder: Path, fmt: str, **options) -> Image.Image:
    if src.suffix.lower()[1:] in (fmt, fmt[:3]):  # TIFF to TIFF is skipped unless something changes
        options.setdefault("dpi", (300, 300))
    result = convert_file(src, folder / fmt, opts=ConvertOptions(fmt=fmt, **options))
    assert result.success, (fmt, result.error)
    with Image.open(result.dst) as image:
        image.load()
        return image


@pytest.mark.parametrize("fmt", outputs())
def test_a_lightroom_tiff_converts_to_every_output(tmp_path, fmt):
    image = converted(lightroom_tiff(tmp_path / "export.tif"), tmp_path, fmt)
    assert image.size == (48, 32)
    expected = tuple(round(value / 257) for value in LIGHTROOM_COLOR)
    seen = image.convert("RGB").getpixel((24, 16))
    assert seen == pytest.approx(expected, abs=4), fmt


@pytest.mark.parametrize("fmt", outputs())
def test_a_tiled_iphone_heic_comes_out_whole(tmp_path, fmt):
    src = REPO / "tests" / "data" / "iphone13pro-hdr.heic"
    assert b"grid" in src.read_bytes()[:4096]  # 512 x 512 tiles, not one picture
    image = converted(src, tmp_path, fmt, resize_mode="max_dim", resize_value=256)
    assert image.size == (int(2870 * 256 / 3827), 256)


@pytest.mark.parametrize("fmt", outputs())
def test_semi_transparent_pixels_keep_their_color(tmp_path, fmt):
    src = tmp_path / "glass.png"
    picture = Image.new("RGBA", (48, 32), (30, 60, 90, 255))
    picture.paste((200, 100, 50, 128), (0, 0, 24, 32))
    picture.save(src)
    seen = converted(src, tmp_path, fmt).getpixel((12, 16))
    if fmt == "jpeg":  # no alpha: blended onto white
        assert seen == pytest.approx((227, 177, 152), abs=6)
    else:
        assert seen == pytest.approx((200, 100, 50, 128), abs=6), fmt


def _memory(pid: int) -> int:
    """A process's private bytes on Windows, its resident set on Linux."""
    if os.name != "nt":
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
        return 0
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "peak_working_set", "working_set", "peak_paged_pool", "paged_pool",
                "peak_nonpaged_pool", "nonpaged_pool", "pagefile", "peak_pagefile", "private")]

    kernel32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
    kernel32.OpenProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD)
    handle = kernel32.OpenProcess(0x1000, False, pid)  # query limited information
    try:
        counters = Counters(cb=ctypes.sizeof(Counters))
        psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        return counters.private
    finally:
        kernel32.CloseHandle(handle)


@pytest.mark.skipif(os.environ.get("IMGCONVERTER_SOAK") != "1",
                    reason="set IMGCONVERTER_SOAK=1 for the 300-file RAW batch")
@pytest.mark.skipif(sys.platform == "darwin", reason="reads memory from Windows or /proc")
def test_a_long_raw_batch_keeps_its_memory(tmp_path):
    spec = importlib.util.spec_from_file_location("tiny_dng", REPO / "packaging" / "linux" / "tiny_dng.py")
    tiny_dng = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tiny_dng)
    folder = tmp_path / "raw"
    folder.mkdir()
    for number in range(300):
        tiny_dng.main(str(folder / f"camera-{number:03d}.dng"))
    home = tmp_path / "home"
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), PYTHONUNBUFFERED="1",
               QT_QPA_PLATFORM="offscreen", IMGCONVERTER_SETTINGS=str(home / "settings.ini"))
    batch = subprocess.Popen(
        [sys.executable, str(REPO / "imgconverter.py"), "-i", str(folder), "-o", str(tmp_path / "out"),
         "-f", "jpeg", "--workers", "2"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
        text=True, encoding="utf-8", errors="replace")
    level, peak, log = 0, 0, []
    for line in batch.stdout:
        log.append(line)
        if done := re.search(r"\((\d+)/300\)", line):
            used = _memory(batch.pid)
            if int(done[1]) <= 20:
                level = used
            else:
                peak = max(peak, used)
    assert batch.wait(timeout=60) == 0, "".join(log[-20:])
    assert len(list((tmp_path / "out").rglob("*.jpg"))) == 300
    assert 0 < peak <= level * 1.10, (level, peak)
