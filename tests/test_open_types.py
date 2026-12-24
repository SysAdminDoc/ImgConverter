"""A file is opened only as the type its extension stands for."""

from __future__ import annotations

import io

import pytest
from PIL import EpsImagePlugin, Image, ImageSequence

import imgconverter
from imgconverter import ConvertOptions, convert_file


def _picture(fmt: str, size=(48, 32), **options) -> bytes:
    buffer = io.BytesIO()
    Image.linear_gradient("L").resize(size).convert("RGB").save(buffer, fmt, **options)
    return buffer.getvalue()


def _target(fmt: str) -> str:
    return "png" if fmt == "TIFF" else "tiff"  # never the type it already has


@pytest.fixture
def no_ghostscript(monkeypatch):
    def run(*args, **kwargs):
        raise AssertionError("Ghostscript was started")

    monkeypatch.setattr(EpsImagePlugin, "Ghostscript", run)


@pytest.mark.parametrize("backend", ["pillow", "vips"])
@pytest.mark.parametrize("ending", [".jpg", ".png", ".webp", ".tif", ".bmp", ".heic", ".avif", ".ico"])
@pytest.mark.parametrize("fmt", ["EPS", "PCX", "TGA", "SGI", "PPM"])
def test_a_renamed_file_is_refused(tmp_path, no_ghostscript, fmt, ending, backend):
    if backend == "vips" and not imgconverter.HAS_VIPS:
        pytest.skip("libvips isn't installed")
    source = tmp_path / f"photo{ending}"
    source.write_bytes(_picture(fmt))
    out = tmp_path / "out"

    result = convert_file(source, out, opts=ConvertOptions(fmt="jpeg", backend=backend))

    assert not result.success
    assert f"content doesn't match {ending}" in result.error
    assert not out.exists() or not list(out.iterdir())


@pytest.mark.parametrize("fmt, named, right, kind", [
    ("WEBP", ".jpg", ".webp", "a WebP file"),
    ("JPEG", ".png", ".jpg", "a JPEG file"),
    ("PNG", ".jpg", ".png", "a PNG file"),
    ("AVIF", ".jpg", ".avif", "an AVIF file"),
    ("TIFF", ".webp", ".tif", "a TIFF file"),
])
def test_a_file_named_as_another_type_converts_as_what_it_is(tmp_path, fmt, named, right, kind):
    source = tmp_path / f"photo{named}"
    source.write_bytes(_picture(fmt))
    result = convert_file(source, tmp_path / "out", opts=ConvertOptions(fmt=_target(fmt)))
    assert result.success, result.error
    assert f"photo{named} is {kind}" in result.warnings


@pytest.mark.parametrize("head, kind", [(b"%PDF-1.7\n", "a PDF file"), (b"\0\0\0\x18ftypisom", "a video file")])
def test_types_it_cannot_convert_get_no_rename_advice(tmp_path, head, kind):
    source = tmp_path / "photo.jpg"
    source.write_bytes(head + bytes(64))
    result = convert_file(source, tmp_path / "out", opts=ConvertOptions(fmt="png"))
    assert result.error.endswith(f"content doesn't match .jpg: it's {kind}")


@pytest.mark.parametrize("fmt, endings", [
    ("JPEG", imgconverter.JPEG_EXTS), ("PNG", imgconverter.PNG_EXTS), ("WEBP", imgconverter.WEBP_EXTS),
    ("TIFF", imgconverter.TIFF_EXTS), ("BMP", imgconverter.BMP_EXTS), ("JPEG2000", imgconverter.JP2_EXTS),
    ("ICO", imgconverter.ICO_EXTS), ("HEIF", imgconverter.HEIC_EXTS | imgconverter.AVIF_EXTS),
    ("AVIF", imgconverter.HEIC_EXTS | imgconverter.AVIF_EXTS), ("JXL", imgconverter.JXL_EXTS),
    ("QOI", imgconverter.QOI_EXTS), ("GIF", imgconverter.GIF_EXTS),
])
def test_every_usual_extension_still_opens(tmp_path, fmt, endings):
    Image.init()
    if fmt not in Image.SAVE:
        pytest.skip(f"no {fmt} encoder here")
    data = _picture(fmt)
    for ending in sorted(endings):
        source = tmp_path / f"{ending[1:]}{ending.upper()}"
        source.write_bytes(data)
        result = convert_file(source, tmp_path / "out", opts=ConvertOptions(fmt=_target(fmt)))
        assert result.success, f"{ending}: {result.error}"


def test_an_animated_gif_converts(tmp_path):
    source = tmp_path / "clip.gif"
    frames = [Image.new("RGB", (48, 32), colour) for colour in ("red", "green", "blue")]
    frames[0].save(source, "GIF", save_all=True, append_images=frames[1:], duration=[40, 60, 80], loop=0)
    assert ".gif" in imgconverter.get_supported_extensions()

    animated = imgconverter._convert_animated_or_sequence(
        source, tmp_path / "animated", "webp", extract_frames=False, opts=ConvertOptions(fmt="webp"))
    assert animated.success, animated.error
    with Image.open(animated.dst) as image:
        durations = []
        for frame in ImageSequence.Iterator(image):
            frame.load()  # WebP only knows a frame's duration once it's decoded
            durations.append(frame.info.get("duration"))
    assert durations == [40, 60, 80]

    still = convert_file(source, tmp_path / "still", opts=ConvertOptions(fmt="jpeg"))
    assert still.success, still.error
    with Image.open(still.dst) as image:
        red, green, blue = image.getpixel((10, 10))
        assert image.format == "JPEG" and red > 200 and green < 60 and blue < 60

    limited = imgconverter._convert_animated_or_sequence(
        source, tmp_path / "limited", "webp", extract_frames=False,
        opts=ConvertOptions(fmt="webp", max_frames=2))
    assert limited.error_code == imgconverter.ERROR_CODE_RESOURCE_LIMIT


def test_a_phone_photo_with_two_pictures_opens(tmp_path):
    source = tmp_path / "phone.jpg"
    second = Image.new("RGB", (24, 16), "red")
    Image.new("RGB", (48, 32), "blue").save(source, "MPO", save_all=True, append_images=[second])
    assert convert_file(source, tmp_path / "out", opts=ConvertOptions(fmt="png")).success


@pytest.mark.parametrize("data", [b"\xff\xd8\xff", _picture("JPEG")[:40]])
def test_a_damaged_file_is_not_called_the_wrong_type(tmp_path, data):
    source = tmp_path / "photo.jpg"
    source.write_bytes(data)
    result = convert_file(source, tmp_path / "out", opts=ConvertOptions(fmt="png"))
    assert not result.success
    assert "match" not in result.error


def test_an_empty_file_says_so(tmp_path):
    source = tmp_path / "photo.jpg"
    source.touch()
    result = convert_file(source, tmp_path / "out", opts=ConvertOptions(fmt="png"))
    assert "the file is empty" in result.error


@pytest.mark.parametrize("name, fmt, works", [
    ("logo.png", "PNG", True), ("logo.gif", "GIF", True), ("logo.mpo", "JPEG", True), ("logo", "PNG", True),
    ("logo.png", "EPS", False), ("logo.eps", "EPS", False), ("logo", "EPS", False),
])
def test_watermark_pictures_follow_the_same_rule(tmp_path, no_ghostscript, name, fmt, works):
    source = tmp_path / "photo.png"
    source.write_bytes(_picture("PNG", (200, 160)))
    logo = tmp_path / name
    logo.write_bytes(_picture(fmt, (20, 20)))
    result = convert_file(source, tmp_path / "out", opts=ConvertOptions(fmt="png", watermark=str(logo)))
    assert any("watermark: applied" in text for text in result.warnings) is works, result.warnings
