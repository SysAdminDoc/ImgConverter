"""Colors: profiles, transparency, deep gray, HDR and lossless JPEG XL.

Expected values come from Little CMS applied to the source file, or from the
published curves, never from the code under test.
"""
import io
import struct
import zlib

import numpy as np
import pillow_heif
import pytest
from PIL import Image, ImageChops, ImageCms

import imgconverter
from imgconverter import HAS_AVIF, HAS_JXL, ConvertOptions, convert_file
from tests.test_metadata import linear_profile, srgb_profile, wide_profile

FORMATS = ["jpeg", "png", "webp", "tiff"]
FORMATS += ["avif"] if HAS_AVIF else []
FORMATS += ["jxl"] if HAS_JXL else []
EIGHT_BIT = [fmt for fmt in FORMATS if fmt in ("jpeg", "webp", "avif")]
needs_jxl = pytest.mark.skipif(not HAS_JXL, reason="no JPEG XL plugin")

SRGB = ImageCms.createProfile("sRGB")
PATCHES = [(200, 60, 30), (40, 160, 70), (50, 70, 190), (128, 128, 128)]


@pytest.fixture(autouse=True)
def pillow_only(monkeypatch):
    """ExifTool and ffprobe only add time here. Both have their own tests."""
    monkeypatch.setattr(imgconverter, "HAS_EXIFTOOL", False)
    monkeypatch.setattr(imgconverter, "FFPROBE_PATH", None)


def icc_profile(space: bytes, connection: bytes, tags: dict[bytes, bytes], kind=b"mntr") -> bytes:
    """Pack a version 2 color profile."""
    white = struct.pack(">3i", 63190, 65536, 54061)
    tags = {
        b"desc": b"desc" + bytes(4) + struct.pack(">I", 5) + b"test\0" + bytes(78),
        b"cprt": b"text" + bytes(4) + b"none\0", b"wtpt": b"XYZ " + bytes(4) + white, **tags,
    }
    table, body, start = b"", b"", 132 + 12 * len(tags)
    for name, value in tags.items():
        table += name + struct.pack(">II", start + len(body), len(value))
        body += value + bytes(-len(value) % 4)
    header = (bytes(8) + b"\x02\x10\0\0" + kind + space + connection + bytes(12) + b"acsp"
              + bytes(28) + white + bytes(48))
    data = header + struct.pack(">I", len(tags)) + table + body
    return struct.pack(">I", len(data)) + data[4:]


def gray_profile(gamma: float) -> bytes:
    curve = b"curv" + bytes(4) + struct.pack(">IH", 1, round(gamma * 256))
    return icc_profile(b"GRAY", b"XYZ ", {b"kTRC": curve})


def cmyk_profile() -> bytes:
    """Four inks with their real, muted colors instead of ideal ones."""
    inks = np.array([(0, 158, 224), (230, 0, 126), (255, 237, 0), (29, 29, 27)]) / 255
    corners = [(c, m, y, k) for c in (0, 1) for m in (0, 1) for y in (0, 1) for k in (0, 1)]
    colors = Image.new("RGB", (16, 1))
    colors.putdata([
        tuple(int(round(255 * v)) for v in np.prod(
            [ink if used else np.ones(3) for ink, used in zip(inks, corner)], axis=0))
        for corner in corners
    ])
    lab = ImageCms.profileToProfile(colors, SRGB, ImageCms.createProfile("LAB"), outputMode="LAB")
    ramp = bytes(range(256))
    table = b"mft1" + bytes(4) + bytes([4, 3, 2, 0]) + struct.pack(
        ">9i", 65536, 0, 0, 0, 65536, 0, 0, 0, 65536) + ramp * 4 + lab.tobytes() + ramp * 3
    return icc_profile(b"CMYK", b"Lab ", {b"A2B0": table}, kind=b"prtr")


def patches(size=(64, 48)) -> Image.Image:
    image = Image.new("RGB", (2, 2))
    image.putdata(PATCHES)
    return image.resize(size, Image.Resampling.NEAREST)


def looks_like(image: Image.Image, profile: bytes | None = None) -> Image.Image:
    """What a color-managed viewer shows on a white page."""
    profile = profile or image.info.get("icc_profile")
    alpha = None
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        rgba = image.convert("RGBA")
        image, alpha = rgba.convert("RGB"), rgba.getchannel("A")
    elif image.mode in ("1", "P"):
        image = image.convert("RGB")
    if profile:
        source = ImageCms.ImageCmsProfile(io.BytesIO(profile))
        space = source.profile.xcolor_space.strip()
        fits = {"RGB": "RGB", "GRAY": "L", "CMYK": "CMYK", "Lab": "LAB"}[space]
        if fits == "L" and alpha is not None:
            image = image.convert("L")
        assert image.mode == fits, f"a {space} profile on {image.mode} pixels"
        image = ImageCms.profileToProfile(image, source, SRGB, outputMode="RGB")
    image = image.convert("RGB")
    if alpha is not None:
        page = Image.new("RGB", image.size, "white")
        page.paste(image, mask=alpha)
        image = page
    return image


def spots(image: Image.Image) -> list:
    """The middle of each quarter."""
    w, h = image.size
    return [image.getpixel((x, y)) for y in (h // 4, 3 * h // 4) for x in (w // 4, 3 * w // 4)]


def convert(src, folder, fmt, **options):
    result = convert_file(src, folder / "out", opts=ConvertOptions(fmt=fmt, **options))
    assert result.success, result.error
    return result


def alpha_mask() -> Image.Image:
    """Clear on the left, half clear in the last quarter, solid in between."""
    alpha = Image.new("L", (64, 48), 255)
    alpha.paste(0, (0, 0, 32, 24))
    alpha.paste(128, (32, 24, 64, 48))
    return alpha


def source_files(folder) -> dict:
    """One file per kind of color, saved the way other programs save it."""
    rgb, files = patches(), {}

    def add(name, image, **options):
        files[name.split(".")[0]] = folder / name
        image.save(folder / name, **options)

    ink = Image.new("CMYK", (2, 2))
    ink.putdata([(20, 200, 230, 10), (190, 30, 200, 20), (230, 180, 20, 0), (0, 0, 0, 128)])
    ink = ink.resize((64, 48), Image.Resampling.NEAREST)
    add("cmyk.tif", ink, icc_profile=cmyk_profile())
    add("cmyk_photo.jpg", ink, icc_profile=cmyk_profile(), quality=98, subsampling=0)
    add("lab.tif", ImageCms.profileToProfile(rgb, SRGB, ImageCms.createProfile("LAB"), outputMode="LAB"))
    add("wide.png", rgb, icc_profile=wide_profile())
    add("linear.tif", rgb, icc_profile=linear_profile())
    add("gray.png", rgb.convert("L"), icc_profile=gray_profile(1.0))
    add("gray_rgb.jpg", rgb.convert("L"), icc_profile=wide_profile(), quality=98)
    clear = rgb.convert("RGBA")
    clear.putalpha(alpha_mask())
    add("clear.png", clear, icc_profile=wide_profile())
    add("clear_gray.png", clear.convert("LA"))
    palette = rgb.quantize(8)
    add("palette.png", palette, transparency=palette.getpixel((0, 0)))
    add("keyed.png", rgb, transparency=PATCHES[0])
    add("black_white.png", rgb.convert("1", dither=Image.Dither.NONE))
    return files


KINDS = ["cmyk", "cmyk_photo", "lab", "wide", "linear", "gray", "gray_rgb", "clear", "clear_gray",
         "palette", "keyed", "black_white"]
CLEAR_KINDS = ("clear", "clear_gray", "palette", "keyed")


@pytest.fixture(scope="module")
def sources(tmp_path_factory):
    folder = tmp_path_factory.mktemp("colors")
    return source_files(folder)


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("options", [
    {}, {"convert_to_srgb": True}, {"preserve_metadata": False}, {"icc_override": "sRGB"},
], ids=["plain", "srgb", "strip", "icc"])
def test_every_kind_of_color_survives(sources, tmp_path, fmt, options):
    assert set(sources) == set(KINDS)
    for kind, src in sources.items():
        with Image.open(src) as image:
            profile = image.info.get("icc_profile")
            if kind == "gray_rgb":
                image = image.convert("RGB")
            if kind == "lab":
                profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes()
            expected = spots(looks_like(image, profile))
        result = convert(src, tmp_path / kind, fmt, jpeg_quality=95, dpi=(72, 72), **options)
        with Image.open(result.dst) as image:
            image.load()
            repacked = b"jbrd" in result.dst.read_bytes()
            if repacked and kind == "gray_rgb":
                image = image.convert("RGB")  # an exact copy, odd profile included
            found = spots(looks_like(image))
            if options.get("preserve_metadata") is False and fmt != "jxl":
                assert "icc_profile" not in image.info, kind
            if kind in CLEAR_KINDS and fmt != "jpeg":
                rgba = image.convert("RGBA")
                assert rgba.getpixel((8, 8))[3] == 0, kind
                assert rgba.getpixel((8, 40))[3] == 255, kind
                if kind.startswith("clear"):
                    assert rgba.getpixel((60, 40))[3] == pytest.approx(128, abs=2), kind
        assert np.array(found) == pytest.approx(np.array(expected), abs=7), (kind, result.warnings)


@pytest.mark.parametrize("fmt", FORMATS)
def test_changes_keep_colors_and_transparency(sources, tmp_path, fmt):
    """Resize, border, padding and a watermark on every kind of color."""
    stamp = tmp_path / "stamp.png"
    Image.new("RGBA", (4, 4), (0, 0, 0, 255)).save(stamp)
    for kind, src in sources.items():
        with Image.open(src) as image:
            profile = image.info.get("icc_profile")
            if kind == "gray_rgb":
                image = image.convert("RGB")
            if kind == "lab":
                profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes()
            expected = spots(looks_like(image, profile))
        result = convert(
            src, tmp_path / kind, fmt, jpeg_quality=95, resize_mode="max_dim", resize_value=60,
            border_width=2, canvas=(64, 49), watermark=f"{stamp}|center|1.0")
        assert not any("failed" in warning for warning in result.warnings), result.warnings
        with Image.open(result.dst) as image:
            assert image.size == (64, 49)
            found = spots(looks_like(image))
            middle = looks_like(image).getpixel((32, 24))
            if kind in CLEAR_KINDS and fmt != "jpeg":
                assert image.convert("RGBA").getpixel((12, 12))[3] == 0, kind
        assert np.array(found) == pytest.approx(np.array(expected), abs=8), (kind, result.warnings)
        assert max(middle) < 40, kind


def test_a_profile_for_other_colors_is_left_out(tmp_path):
    """Older versions put CMYK profiles on RGB pixels."""
    src = tmp_path / "wrong.webp"
    patches().save(src, lossless=True, icc_profile=cmyk_profile())
    result = convert(src, tmp_path, "png")
    with Image.open(result.dst) as image:
        assert "icc_profile" not in image.info
        assert spots(image) == PATCHES
    assert any("CMYK" in warning for warning in result.warnings)


def test_cmyk_without_a_profile(tmp_path):
    src = tmp_path / "ink.tif"
    Image.new("CMYK", (40, 30), (0, 255, 255, 0)).save(src)
    for fmt in FORMATS:
        result = convert(src, tmp_path / fmt, fmt, dpi=(72, 72))
        with Image.open(result.dst) as image:
            if fmt == "tiff":
                assert image.mode == "CMYK"
            else:
                assert image.convert("RGB").getpixel((5, 5)) == pytest.approx((255, 0, 0), abs=6)
                assert any("CMYK" in warning for warning in result.warnings)


def test_a_chosen_profile_keeps_transparency(sources, tmp_path):
    chosen = tmp_path / "wide.icc"
    chosen.write_bytes(wide_profile())
    result = convert(sources["keyed"], tmp_path, "png", icc_override=str(chosen))
    with Image.open(result.dst) as image:
        assert image.info["icc_profile"] == wide_profile()
        assert image.convert("RGBA").getpixel((8, 8))[3] == 0
    chosen.write_bytes(cmyk_profile())
    result = convert(sources["wide"], tmp_path / "2", "png", icc_override=str(chosen))
    assert any("icc-override failed" in w and "CMYK" in w for w in result.warnings)


def test_a_tiff_page_keeps_its_own_colors(tmp_path):
    src = tmp_path / "pages.tif"
    first = Image.new("CMYK", (40, 30), (0, 200, 200, 0))
    second = Image.new("RGB", (40, 30), (200, 60, 30))
    first.save(src, save_all=True, append_images=[second], icc_profile=cmyk_profile())
    with Image.open(src) as image:
        image.seek(1)
        own = image.tag_v2.get(34675)
    result = imgconverter._convert_animated_or_sequence(
        src, tmp_path / "out", "png", extract_frames=True, opts=ConvertOptions(fmt="png"))
    assert result.success, result.error
    with Image.open(tmp_path / "out" / "pages.002.png") as image:
        assert spots(image.convert("RGB")) == [(200, 60, 30)] * 4
        assert not own or "icc_profile" not in image.info or image.info["icc_profile"][16:20] == b"RGB "


# ── Transparent areas in JPEG ───────────────────────────────────────────────


def test_clear_areas_become_the_background_color(tmp_path):
    src = tmp_path / "logo.png"
    logo = Image.new("RGBA", (64, 48), (255, 0, 0, 0))
    logo.paste((0, 0, 255, 255), (32, 0, 64, 48))
    logo.save(src)
    for name, options, expected in (
        ("default", {}, (255, 255, 255)), ("hex", {"background": "#204060"}, (32, 64, 96)),
        ("named", {"background": "black"}, (0, 0, 0)),
    ):
        result = convert(src, tmp_path / name, "jpeg", jpeg_quality=95, **options)
        with Image.open(result.dst) as image:
            assert image.getpixel((8, 24)) == pytest.approx(expected, abs=4), name
            assert image.getpixel((56, 24)) == pytest.approx((0, 0, 255), abs=4), name


def test_background_color_is_right_in_a_wide_color_photo(tmp_path):
    src = tmp_path / "clear.png"
    Image.new("RGBA", (40, 30), (9, 9, 9, 0)).save(src, icc_profile=wide_profile())
    result = convert(src, tmp_path, "jpeg", background="#c83c1e", jpeg_quality=98)
    with Image.open(result.dst) as image:
        assert image.info["icc_profile"] == wide_profile()
        assert looks_like(image).getpixel((9, 9)) == pytest.approx((200, 60, 30), abs=4)


def test_transparent_padding(tmp_path):
    src = tmp_path / "photo.bmp"
    patches((60, 30)).save(src)
    result = convert(src, tmp_path / "png", "png", canvas=(60, 60))
    with Image.open(result.dst) as image:
        assert image.mode == "RGBA" and image.getpixel((5, 5))[3] == 0
        assert image.getpixel((5, 20)) == (*PATCHES[0], 255)
    # Padding alone doesn't turn a photo into a PNG.
    result = convert(src, tmp_path / "auto", "auto", canvas=(60, 60))
    assert result.dst.suffix == ".jpg"
    with Image.open(result.dst) as image:
        assert image.getpixel((5, 5)) == pytest.approx((255, 255, 255), abs=3)


def test_padding_keeps_half_clear_pixels(tmp_path):
    src = tmp_path / "half.png"
    Image.new("RGBA", (40, 40), (200, 60, 30, 128)).save(src)
    result = convert(src, tmp_path, "png", canvas=(40, 80))
    with Image.open(result.dst) as image:
        assert image.getpixel((20, 40)) == (200, 60, 30, 128)


def test_unknown_colors_are_an_error(tmp_path):
    src = tmp_path / "photo.png"
    Image.new("RGBA", (40, 40), (1, 2, 3, 0)).save(src)
    for options in ({"background": "blurple"}, {"canvas": (80, 80), "canvas_bg": "#12"}):
        result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jpeg", **options))
        assert not result.success and "unknown color" in result.error
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jpeg", background="transparent"))
    assert not result.success and "not a solid color" in result.error


@pytest.mark.parametrize("mode", ["RGBA", "LA"])
def test_vips_uses_the_background(tmp_path, mode):
    if not imgconverter.HAS_VIPS:
        pytest.skip("pyvips not installed")
    src = tmp_path / "clear.png"
    Image.new("RGBA", (40, 40), (200, 60, 30, 0)).convert(mode).save(src)
    for color, expected in (("white", (255, 255, 255)), ("#204080", (32, 64, 128))):
        result = convert_file(src, tmp_path / color, opts=ConvertOptions(
            fmt="jpeg", backend="vips", preserve_metadata=False, background=color))
        assert result.success, result.error
        with Image.open(result.dst) as image:
            assert image.convert("RGB").getpixel((20, 20)) == pytest.approx(expected, abs=3)


def test_command_line_colors(capsys):
    from imgconverter import _build_parser, _validate_cli_args
    parse = _build_parser().parse_args
    base = ["--input", "photos", "--format", "jpeg"]
    assert parse(base).background == "white"
    for bad in (["--background", "blurple"], ["--background", "transparent"], ["--canvas-bg", "#12"]):
        assert any(bad[0] in error for error in _validate_cli_args(parse(base + bad)))
    for good in ("#204080", "204080", "navy"):
        assert not _validate_cli_args(parse([*base, "--background", good, "--canvas-bg", "#20408080"]))


def test_presets_carry_the_background():
    assert imgconverter._convert_options_from_preset({"background": "navy"}).background == "navy"
    # One bad value doesn't spoil the rest of a preset.
    options = imgconverter._convert_options_from_preset({"background": "blurple", "quality": 71})
    assert (options.background, options.jpeg_quality) == ("white", 71)


# ── Deep gray ───────────────────────────────────────────────────────────────


def deep_tiff(path, values, bits, photometric=1):
    """An uncompressed gray TIFF, stored the way scanners and X-ray programs do."""
    height, width = values.shape
    if bits == 12:
        flat = values.reshape(-1, 2).astype(np.uint32)
        whole = (flat[:, 0] << 12) | flat[:, 1]
        data = np.stack([whole >> 16, whole >> 8 & 255, whole & 255], axis=1).astype(np.uint8).tobytes()
    else:
        data = values.astype("<u2").tobytes()
    entries = [(256, width), (257, height), (258, bits), (259, 1), (262, photometric),
               (273, 200), (277, 1), (278, height), (279, len(data))]
    directory = struct.pack("<H", len(entries)) + b"".join(
        struct.pack("<HHII", tag, 4, 1, value) for tag, value in entries) + bytes(4)
    path.write_bytes((b"II*\0" + struct.pack("<I", 8) + directory).ljust(200, b"\0") + data)


@pytest.mark.parametrize("fmt", [*EIGHT_BIT, "auto"])
def test_deep_gray_is_scaled(tmp_path, fmt):
    values = np.full((30, 40), 20000)
    for name, image in {
        "sixteen.png": Image.new("I;16", (40, 30), 20000),
        "big_endian.tif": Image.new("I;16B", (40, 30), 20000),
        "whole.tif": Image.new("I", (40, 30), 20000),
        "float.tif": Image.new("F", (40, 30), 20000.0),
        "unit.tif": Image.new("F", (40, 30), 20000 / 65535),
    }.items():
        image.save(tmp_path / name)
    deep_tiff(tmp_path / "twelve.tif", values >> 4, 12)
    deep_tiff(tmp_path / "white_zero.tif", 65535 - values, 16, photometric=0)
    for src in sorted(tmp_path.glob("*.*")):
        result = convert(src, tmp_path / src.stem, fmt)
        with Image.open(result.dst) as image:
            assert image.convert("L").getpixel((9, 9)) == pytest.approx(78, abs=1), src.name
        assert any("reduced to 8-bit" in warning for warning in result.warnings), src.name


@pytest.mark.parametrize("fmt", [fmt for fmt in FORMATS if fmt not in EIGHT_BIT])
def test_deep_gray_stays_deep_where_it_can(tmp_path, fmt):
    ramp = np.arange(0, 64 * 48 * 21, 21).reshape(48, 64)
    Image.fromarray(ramp.astype(np.uint16)).save(tmp_path / "sixteen.png")
    Image.fromarray((ramp / 65535).astype(np.float32)).save(tmp_path / "unit.tif")
    deep_tiff(tmp_path / "white_zero.tif", 65535 - ramp, 16, photometric=0)
    for src in sorted(tmp_path.glob("*.*")):
        result = convert(src, tmp_path / src.stem, fmt, jpeg_quality=100, dpi=(72, 72))
        with Image.open(result.dst) as image:
            found = np.asarray(image, dtype=np.float64)
        if src.stem == "unit" and fmt == "tiff":
            found = found * 65535
        assert np.abs(found - ramp).max() <= 1.5, src.name
        assert not any("8-bit" in warning for warning in result.warnings), src.name


@pytest.mark.parametrize("change", [
    {"canvas": (80, 80)}, {"watermark": "x|top-left|0.0"}, {"border_width": 1},
    {"resize_mode": "scale", "resize_value": 50},
], ids=lambda change: next(iter(change)))
def test_changes_scale_deep_gray(tmp_path, change):
    src = tmp_path / "scan.png"
    Image.new("I;16", (60, 60), 20000).save(src)
    result = convert(src, tmp_path, "webp", jpeg_quality=95, **change)
    with Image.open(result.dst) as image:
        w, h = image.size
        assert image.convert("L").getpixel((w // 2, h // 2)) == pytest.approx(78, abs=1)


def test_unusual_float_values(tmp_path):
    ramp = np.linspace(-300, 5000, 40 * 30, dtype=np.float32).reshape(30, 40)
    ramp[0, 0] = np.nan
    Image.fromarray(ramp).save(tmp_path / "field.tif")
    result = convert(tmp_path / "field.tif", tmp_path, "jpeg", jpeg_quality=98)
    with Image.open(result.dst) as image:
        assert image.getpixel((2, 0)) < 6 and image.getpixel((39, 29)) > 249
        assert image.getpixel((20, 15)) == pytest.approx(130, abs=4)


def test_a_linear_scan_uses_all_its_bits(tmp_path):
    """Shadows of a linear 16-bit scan need more than the top 8 bits."""
    src = tmp_path / "scan.tif"
    Image.new("I;16", (40, 30), 700).save(src, icc_profile=gray_profile(1.0))
    result = convert(src, tmp_path, "webp", jpeg_quality=100)
    linear = 700 / 65535
    expected = 255 * (1.055 * linear ** (1 / 2.4) - 0.055)
    with Image.open(result.dst) as image:
        assert image.convert("L").getpixel((9, 9)) == pytest.approx(expected, abs=1.5)


def test_sixteen_bit_color_is_reported(tmp_path):
    src = tmp_path / "deep.png"
    rows = b"".join(b"\0" + struct.pack(">3H", 20000, 40000, 60000) * 40 for _ in range(30))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    src.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 40, 30, 16, 2, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    result = convert(src, tmp_path, "tiff")
    assert any("16-bit original was reduced to 8-bit" in warning for warning in result.warnings)


# ── HDR ─────────────────────────────────────────────────────────────────────


def heic(path, signal, primaries, transfer, **options):
    """A 10-bit HEIC with one signal level between 0 and 1 per color channel."""
    pixels = np.empty((48, 64, 3), np.uint16)
    pixels[:] = np.round(np.array(signal) * 65535)
    image = pillow_heif.from_bytes(mode="RGB;16", size=(64, 48), data=pixels.tobytes())
    image.save(path, quality=100, chroma=444, color_primaries=primaries,
               transfer_characteristics=transfer, matrix_coefficients=9 if primaries == 9 else 1,
               full_range_flag=1, save_nclx_profile=True, **options)
    return path


# PQ stores 100 nits as 0.508 and white paper (203 nits) as 0.581. HLG stores
# white paper as 0.75. Sources: SMPTE ST 2084 and ITU-R BT.2408.
@pytest.mark.parametrize("transfer,signal,curve,expected", [
    (16, 0.5081, "clip", 187), (16, 0.5807, "clip", 255), (16, 0.5807, "reinhard", 188),
    (16, 0.9, "reinhard", 251), (18, 0.75, "reinhard", 188), (18, 0.5, "clip", 137),
    (16, 0.5807, "hable", 185),
])
def test_hdr_photos_are_tone_mapped(tmp_path, transfer, signal, curve, expected):
    src = heic(tmp_path / "hdr.heic", (signal,) * 3, 9, transfer)
    result = convert(src, tmp_path, "png", tone_map=curve)
    assert any("tone-mapped" in warning for warning in result.warnings), result.warnings
    with Image.open(result.dst) as image:
        assert image.getpixel((30, 20)) == pytest.approx((expected,) * 3, abs=3)
        assert "icc_profile" not in image.info


def test_hdr_colors_are_converted(tmp_path):
    """sRGB red at 100 nits, written with Rec. 2020 colors, comes back as that red."""
    linear = np.array((0.6274, 0.0691, 0.0164)) * 100 / 10000  # BT.2087, sRGB to Rec. 2020
    powered = linear ** 0.1593017578125
    signal = ((0.8359375 + 18.8515625 * powered) / (1 + 18.6875 * powered)) ** 78.84375
    src = heic(tmp_path / "red.heic", signal, 9, 16)
    result = convert(src, tmp_path, "png", tone_map="clip")
    with Image.open(result.dst) as image:
        red, green, blue = image.getpixel((30, 20))
    assert red == pytest.approx(187, abs=4) and max(green, blue) < 40


def test_hdr_without_tone_mapping_is_reported(tmp_path):
    src = heic(tmp_path / "hdr.heic", (0.6,) * 3, 9, 16)
    result = convert(src, tmp_path, "jpeg")
    assert any("tone mapping" in warning for warning in result.warnings)
    assert any("10-bit original was reduced to 8-bit" in warning for warning in result.warnings)


@pytest.mark.parametrize("with_profile", [True, False])
def test_tone_mapping_leaves_a_normal_wide_photo_alone(tmp_path, with_profile):
    src = tmp_path / "photo.heic"
    options = {"icc_profile": wide_profile()} if with_profile else {}
    pillow_heif.from_pillow(patches()).save(
        src, quality=95, color_primaries=12, transfer_characteristics=13, matrix_coefficients=6,
        full_range_flag=1, save_nclx_profile=True, **options)
    plain = convert(src, tmp_path / "plain", "png")
    mapped = convert(src, tmp_path / "mapped", "png", tone_map="reinhard")
    assert not any("tone-map" in warning for warning in mapped.warnings), mapped.warnings
    with Image.open(plain.dst) as before, Image.open(mapped.dst) as after:
        assert ImageChops.difference(before, after).getbbox() is None
        # The file says "Display P3" one way or the other, and the copy still does.
        expected = looks_like(before.copy(), wide_profile())
        assert np.array(spots(looks_like(after))) == pytest.approx(np.array(spots(expected)), abs=2)


@pytest.mark.skipif(not HAS_AVIF, reason="no AVIF support")
def test_hdr_avif_and_png_are_recognized(tmp_path):
    src = tmp_path / "hdr.png"
    level = round(0.5807 * 255)
    Image.new("RGB", (40, 30), (level,) * 3).save(src)
    data = src.read_bytes()
    chunk = b"cICP" + bytes((9, 16, 0, 1))
    src.write_bytes(data[:33] + b"\0\0\0\4" + chunk + struct.pack(">I", zlib.crc32(chunk)) + data[33:])
    avif = tmp_path / "hdr.avif"
    Image.new("RGB", (40, 30), (level,) * 3).save(avif, quality=100)
    data = avif.read_bytes()
    at = data.index(b"colrnclx") + 8
    avif.write_bytes(data[:at] + struct.pack(">HH", 9, 16) + data[at + 4:])
    for path in (src, avif):
        result = convert(path, tmp_path / path.suffix[1:], "webp", tone_map="reinhard", jpeg_quality=95)
        with Image.open(result.dst) as image:
            assert image.getpixel((9, 9)) == pytest.approx((188,) * 3, abs=4), path.name


# ── JPEG to JPEG XL ─────────────────────────────────────────────────────────


@pytest.fixture
def photo(tmp_path):
    noise = np.random.default_rng(3).integers(0, 40, (64, 96, 3))
    pixels = np.linspace(0, 200, 96)[None, :, None] + noise
    src = tmp_path / "photo.jpg"
    Image.fromarray(pixels.astype(np.uint8)).save(src, quality=88)
    return src


def same_pixels(one, other) -> bool:
    with Image.open(one) as a, Image.open(other) as b:
        return a.size == b.size and np.array_equal(np.asarray(a), np.asarray(b))


def original_jpeg(path) -> bytes:
    from pillow_jxl import Decoder
    is_jpeg, _info, data, _icc, _boxes = Decoder()(path.read_bytes())
    assert is_jpeg
    return bytes(data)


@needs_jxl
def test_a_jpeg_is_repacked_bit_for_bit(photo, tmp_path):
    result = convert(photo, tmp_path, "jxl", jpeg_quality=50)
    assert original_jpeg(result.dst) == photo.read_bytes()
    assert same_pixels(result.dst, photo)
    assert result.size_after < result.size_before
    assert any("bit for bit" in warning for warning in result.warnings)


@needs_jxl
@pytest.mark.parametrize("change", [
    {"resize_mode": "scale", "resize_value": 50}, {"brightness": 5}, {"quality_mode": ("target-kb", 2)},
    {"watermark": "x"},
], ids=lambda change: next(iter(change)))
def test_a_changed_jpeg_is_not_called_lossless(photo, tmp_path, change):
    result = convert(photo, tmp_path, "jxl", **change)
    assert b"jbrd" not in result.dst.read_bytes()
    assert not any("without loss" in warning for warning in result.warnings)


@needs_jxl
def test_repacking_strips_metadata_first(photo, tmp_path):
    exif = Image.Exif()
    exif[0x0112], exif[0x010F] = 6, "SecretMake"
    exif.get_ifd(0x8825)[1] = "N"
    exif.get_ifd(0x8825)[2] = (48.0, 51.0, 29.0)
    with Image.open(photo) as image:
        image.save(photo, quality="keep", exif=exif, icc_profile=wide_profile())
    for name, options in (
        ("gps", {"strip_fields": frozenset({"gps"})}), ("all", {"preserve_metadata": False}),
    ):
        result = convert(photo, tmp_path / name, "jxl", **options)
        assert same_pixels(result.dst, photo)
        with Image.open(result.dst) as image:
            stored = image.getexif()
            assert not dict(stored.get_ifd(0x8825))
            assert (stored.get(0x010F) == "SecretMake") == (name == "gps")
            assert stored[0x0112] == 6 and image.info["icc_profile"] == wide_profile()
        assert b"SecretMake" not in original_jpeg(result.dst) or name == "gps"


@needs_jxl
def test_a_sidecar_goes_into_the_repacked_file(photo, tmp_path):
    packet = (b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF '
              b'xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"/></x:xmpmeta>')
    photo.with_suffix(".xmp").write_bytes(packet)
    result = convert(photo, tmp_path, "jxl")
    assert same_pixels(result.dst, photo)
    with Image.open(result.dst) as image:
        assert image.info["xmp"] == packet


@needs_jxl
def test_a_jpeg_that_cannot_be_repacked_is_encoded(tmp_path):
    src = tmp_path / "ink.jpg"
    Image.new("CMYK", (64, 48), (0, 200, 200, 0)).save(src)
    result = convert(src, tmp_path, "jxl")
    with Image.open(result.dst) as image:
        assert image.mode == "RGB"
    assert not any("without loss, " in warning for warning in result.warnings)


@needs_jxl
def test_a_repacked_jpeg_comes_back_bit_for_bit(photo, tmp_path):
    packed = convert(photo, tmp_path / "jxl", "jxl").dst
    result = convert(packed, tmp_path / "back", "jpeg", jpeg_quality=50)
    assert result.dst.read_bytes() == photo.read_bytes()
    assert any("came back bit for bit" in warning for warning in result.warnings)


@needs_jxl
def test_a_restored_jpeg_loses_only_the_metadata_asked_for(photo, tmp_path):
    exif = Image.Exif()
    exif[0x0112], exif[0x010F] = 6, "SecretMake"
    exif.get_ifd(0x8825)[1] = "N"
    exif.get_ifd(0x8825)[2] = (48.0, 51.0, 29.0)
    with Image.open(photo) as image:
        image.save(photo, quality="keep", exif=exif)
    packed = convert(photo, tmp_path / "jxl", "jxl").dst
    result = convert(packed, tmp_path / "back", "jpeg", strip_fields=frozenset({"gps"}))
    assert same_pixels(result.dst, photo)
    with Image.open(result.dst) as image:
        stored = image.getexif()
        assert not dict(stored.get_ifd(0x8825))
        assert stored.get(0x010F) == "SecretMake" and stored[0x0112] == 6
    assert any("pixels came back" in warning for warning in result.warnings)


@needs_jxl
@pytest.mark.parametrize("change", [
    {"resize_mode": "scale", "resize_value": 50}, {"brightness": 5}, {"quality_mode": ("target-kb", 2)},
    {"watermark": "x"},
], ids=lambda change: next(iter(change)))
def test_a_changed_jxl_is_encoded_and_says_why(photo, tmp_path, change):
    packed = convert(photo, tmp_path / "jxl", "jxl").dst
    result = convert(packed, tmp_path / "back", "jpeg", **change)
    assert result.dst.read_bytes() != photo.read_bytes()
    assert any("other settings change the image" in warning for warning in result.warnings)


@needs_jxl
def test_a_jxl_without_a_jpeg_inside_is_encoded(tmp_path):
    src = tmp_path / "plain.jxl"
    patches().save(src)
    result = convert(src, tmp_path, "jpeg")
    with Image.open(result.dst) as image:
        assert image.format == "JPEG"
    assert not any("came back" in warning or "other settings" in warning for warning in result.warnings)


@needs_jxl
def test_jxl_quality_100(tmp_path):
    src = tmp_path / "photo.png"
    patches().save(src)
    result = convert(src, tmp_path, "jxl", jpeg_quality=100)
    assert same_pixels(result.dst, src)


def test_expected_srgb_profile_is_plain():
    """The helpers above rely on this one meaning "no conversion"."""
    assert np.array(spots(looks_like(patches(), srgb_profile()))) == pytest.approx(np.array(PATCHES), abs=1)
    assert imgconverter._profile_is_srgb(srgb_profile())


# ── Less common files ───────────────────────────────────────────────────────


def png16(path, color_type, pixel, clear, extra=()):
    """A 16-bit PNG, left half ``clear`` (named as the clear color), right half ``pixel``."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    row = b"\0" + b"".join(struct.pack(f">{len(value)}H", *value) * 16 for value in (clear, pixel))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 16, 16, color_type, 0, 0, 0))
        + b"".join(chunk(*item) for item in extra)
        + chunk(b"IDAT", zlib.compress(row * 16)) + chunk(b"IEND", b""))
    return path


@pytest.mark.parametrize("change", [{}, {"resize_mode": "scale", "resize_value": 50}])
def test_highlights_do_not_darken_float_gray(tmp_path, change):
    values = np.full((64, 64), 0.5, np.float32)
    values[:4, :4] = 1.3
    edge = np.where(np.arange(64) < 31, 0.5, 1.0).astype(np.float32)
    whole = np.where(np.arange(64) < 31, 100, 255).astype(np.int32)
    for name, picture, expected in (("bright", values, 128), ("edge", np.tile(edge, (64, 1)), 128),
                                    ("whole", np.tile(whole, (64, 1)), 100)):
        Image.fromarray(picture).save(tmp_path / f"{name}.tif")
        result = convert(tmp_path / f"{name}.tif", tmp_path, "png", **change)
        with Image.open(result.dst) as image:
            level = np.asarray(image, np.float64)[image.height // 2, 4]
        assert level / (257 if level > 255 else 1) == pytest.approx(expected, abs=1.5), name


def test_a_clear_color_in_a_16_bit_png(tmp_path):
    gray = png16(tmp_path / "gray.png", 0, (20000,), (0,), [(b"tRNS", struct.pack(">H", 0))])
    key = (0x1234, 0x5678, 0x9ABC)
    color = png16(tmp_path / "color.png", 2, (65535, 32768, 0), key, [(b"tRNS", struct.pack(">3H", *key))])
    for src in (gray, color):
        for fmt in [*FORMATS, "auto"]:
            result = convert(src, tmp_path / f"{src.stem}-{fmt}", fmt, dpi=(72, 72))
            with Image.open(result.dst) as image:
                left, right = (image.convert("RGBA").getpixel((x, 8)) for x in (4, 28))
            assert min(left[:3]) > 250 if fmt == "jpeg" else left[3] == 0, (src.name, fmt)
            assert right[3] == 255, (src.name, fmt)


def incomplete_profile() -> bytes:
    return wide_profile().replace(b"rTRC", b"xTRC")


def test_a_profile_with_missing_parts_is_left_out(tmp_path):
    src = tmp_path / "clear.png"
    Image.new("RGBA", (32, 32), (200, 40, 40, 128)).save(src, icc_profile=incomplete_profile())
    for fmt in FORMATS:
        result = convert(src, tmp_path / fmt, fmt, dpi=(72, 72))
        assert result.success and any("damaged" in warning for warning in result.warnings), fmt


@needs_jxl
def test_a_repacked_jpeg_loses_a_gray_profile(tmp_path):
    src = tmp_path / "red.jpg"
    Image.new("RGB", (48, 32), (200, 30, 30)).save(src, quality=95, icc_profile=gray_profile(2.2))
    result = convert(src, tmp_path, "jxl")
    with Image.open(result.dst) as image:
        assert image.mode == "RGB"
        red, green, _blue = image.getpixel((9, 9))
    assert red > 180 and green < 50
    assert b"jbrd" in result.dst.read_bytes()


@pytest.mark.parametrize("fmt", ["webp", "png"])
def test_a_clear_animation_stays_clear(tmp_path, fmt):
    frames = []
    for number in range(3):
        frame = Image.new("RGBA", (32, 32))
        frame.paste((255, 60 * number, 0, 255), (8 * number, 8, 8 * number + 10, 24))
        frames.append(frame)
    src = tmp_path / "moving.gif"
    frames[0].save(src, save_all=True, append_images=frames[1:], duration=80, disposal=2, loop=0)
    result = imgconverter._convert_animated_or_sequence(
        src, tmp_path / "out", fmt, False, opts=ConvertOptions(fmt=fmt))
    with Image.open(result.dst) as image:
        assert image.n_frames == 3
        for number, frame in enumerate(frames):
            image.seek(number)
            found = image.convert("RGBA").getchannel("A")
            assert ImageChops.difference(found, frame.getchannel("A")).getextrema()[1] < 8, number


def test_pages_with_different_colors_in_one_animation(tmp_path):
    src = tmp_path / "pages.tif"
    page = Image.new("RGB", (32, 32), (200, 40, 40))
    for order in ((wide_profile(), None), (None, wide_profile())):
        with Image.TiffImagePlugin.AppendingTiffWriter(str(src), True) if hasattr(Image, "TiffImagePlugin") \
                else imgconverter.TiffImagePlugin.AppendingTiffWriter(str(src), True) as writer:
            for profile in order:
                page.save(writer, "TIFF", **({"icc_profile": profile} if profile else {}))
                writer.newFrame()
        result = imgconverter._convert_animated_or_sequence(
            src, tmp_path / "out", "png", False, opts=ConvertOptions(fmt="png"))
        with Image.open(result.dst) as image:
            for number, profile in enumerate(order):
                image.seek(number)
                found = image.convert("RGB").getpixel((9, 9))
                assert found == pytest.approx(looks_like(page, profile).getpixel((9, 9)), abs=2)


def named_profile(name: str) -> bytes:
    text = name.encode("ascii") + b"\0"
    return icc_profile(b"RGB ", b"XYZ ", {
        b"desc": b"desc" + bytes(4) + struct.pack(">I", len(text)) + text + bytes(78)})


def test_hdr_is_told_by_real_names_only():
    for name in ("Dell P2084H", "HP EliteDisplay UHB67", "EPSON SPQ Gloss", "HP Z27q (PQ27)", "Display P3"):
        assert imgconverter._detect_hdr({"icc_profile": named_profile(name)}) is None, name
    for name, curve in (("Rec2100PQ", "pq"), ("RGB_D65_202_Rel_PeQ", "pq"), ("Rec. ITU-R BT.2100 HLG", "hlg")):
        assert imgconverter._detect_hdr({"icc_profile": named_profile(name)}) == curve, name


def test_tone_mapping_gray_and_with_a_chosen_profile(tmp_path):
    level = 38000
    pq = [(b"cICP", bytes([9, 16, 0, 1]))]
    gray = png16(tmp_path / "gray.png", 0, (level,), (level,), pq)
    color = png16(tmp_path / "color.png", 2, (level,) * 3, (level,) * 3, pq)
    levels = []
    for src in (gray, color):
        with Image.open(convert(src, tmp_path / "out", "tiff", tone_map="reinhard").dst) as image:
            levels.append(image.convert("RGB").getpixel((9, 9)))
    assert levels[0] == pytest.approx(levels[1], abs=1)

    (tmp_path / "wide.icc").write_bytes(wide_profile())
    red = png16(tmp_path / "red.png", 2, (38000, 20000, 15000), (38000, 20000, 15000), pq)
    plain = convert(red, tmp_path / "plain", "tiff", tone_map="reinhard")
    chosen = convert(red, tmp_path / "chosen", "tiff", tone_map="reinhard", icc_override=str(tmp_path / "wide.icc"))
    with Image.open(plain.dst) as one, Image.open(chosen.dst) as other:
        seen = looks_like(other.convert("RGB"), other.info["icc_profile"]).getpixel((9, 9))
        assert seen == pytest.approx(one.convert("RGB").getpixel((9, 9)), abs=2)


def test_hdr_png_keeps_its_hdr_tags_unless_tone_mapped(tmp_path):
    tags = [(b"cICP", bytes([9, 16, 0, 1])), (b"mDCV", bytes(range(24))),
            (b"cLLI", struct.pack(">II", 10_000_000, 4_000_000))]
    src = png16(tmp_path / "pq.png", 2, (38000,) * 3, (38000,) * 3, tags)

    def chunks(path):
        data, at, found = path.read_bytes(), 8, {}
        while at < len(data):
            size, kind = struct.unpack_from(">I4s", data, at)
            found[kind] = data[at + 8:at + 8 + size]
            at += 12 + size
        return found

    kept = convert(src, tmp_path / "kept", "png", resize_mode="scale", resize_value=50)
    assert {kind: chunks(kept.dst).get(kind) for kind, _ in tags} == dict(tags)
    assert not any("look pale" in w for w in kept.warnings)
    mapped = convert(src, tmp_path / "mapped", "png", resize_mode="scale", resize_value=50, tone_map="reinhard")
    assert not set(dict(tags)) & set(chunks(mapped.dst))
