"""Smoke-test: every supported output format produces a valid file with matching dimensions."""
import os
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from imgconverter import convert_file, HAS_JXL
from imgconverter import ConvertOptions as imgconverter_options


OUTPUT_FORMATS_BASE = ["jpeg", "png", "webp", "avif", "tiff"]
OUTPUT_FORMATS_OPT = ["jxl"] if HAS_JXL else []
EXT_FOR_FMT = {"jpeg": ".jpg", "png": ".png", "webp": ".webp",
               "avif": ".avif", "tiff": ".tiff", "jxl": ".jxl"}


@pytest.mark.parametrize("fmt", OUTPUT_FORMATS_BASE + OUTPUT_FORMATS_OPT)
def test_roundtrip_rgb_to_format(rgb_image, tmp_workdir, fmt):
    """RGB source -> every output format -> output exists, dims match, size > 0.

    Source is saved as BMP (a format we don't target) so the same-format
    no-op guard never fires regardless of the target.
    """
    src = tmp_workdir / "src.bmp"
    rgb_image.save(src)
    out_dir = tmp_workdir / "out"

    result = convert_file(src, out_dir, fmt=fmt, jpeg_quality=85)

    assert result.success, f"convert failed: {result.error}"
    assert result.dst is not None
    assert result.dst.exists()
    assert result.dst.suffix == EXT_FOR_FMT[fmt]
    assert result.dst.stat().st_size > 0

    # Re-open the saved file and confirm dimensions match the source.
    from PIL import Image
    with Image.open(result.dst) as out_img:
        assert out_img.size == rgb_image.size, (
            f"{fmt}: size mismatch — source {rgb_image.size}, output {out_img.size}"
        )


def test_rgba_to_jpeg_falls_back_to_png(rgba_image, tmp_workdir):
    """auto-mode RGBA input should pick PNG, not JPEG (transparency would be lost)."""
    src = tmp_workdir / "alpha.tiff"
    rgba_image.save(src)
    out_dir = tmp_workdir / "out"

    result = convert_file(src, out_dir, fmt="auto")
    assert result.success
    assert result.dst.suffix == ".png"


def test_heic_input_roundtrips_to_png(rgb_image, tmp_workdir):
    """The required HEIC decoder can feed the normal conversion pipeline."""
    import pillow_heif
    from PIL import Image

    src = tmp_workdir / "source.heic"
    pillow_heif.from_pillow(rgb_image).save(src)
    result = convert_file(src, tmp_workdir / "out", fmt="png")

    assert result.success, result.error
    assert result.dst is not None
    with Image.open(result.dst) as output:
        assert output.size == rgb_image.size


def test_raw_input_roundtrips_through_the_rawpy_decoder(tmp_workdir, monkeypatch):
    """The RAW branch is covered without requiring a binary camera fixture."""
    import numpy as np
    import imgconverter
    from PIL import Image

    source = tmp_workdir / "source.dng"
    source.write_bytes(b"synthetic raw payload")
    calls = {}

    class FakeRaw:
        def postprocess(self, **kwargs):
            calls["postprocess"] = kwargs
            return np.full((6, 8, 3), (40, 80, 120), dtype=np.uint8)

        def close(self):
            calls["closed"] = True

    class FakeRawPy:
        @staticmethod
        def imread(path):
            calls["path"] = path
            return FakeRaw()

    monkeypatch.setattr(imgconverter, "HAS_RAWPY", True)
    monkeypatch.setattr(imgconverter, "rawpy", FakeRawPy)
    # The stand-in only exists in this process.
    monkeypatch.setattr(imgconverter, "ISOLATE_DECODERS", False)
    result = convert_file(source, tmp_workdir / "out", fmt="png")

    assert result.success, result.error
    assert result.dst is not None
    assert calls["path"] == str(source)
    assert calls["postprocess"] == {"use_camera_wb": True, "output_bps": 8, "gamma": (2.4, 12.92)}
    assert calls["closed"] is True
    with Image.open(result.dst) as output:
        assert output.size == (8, 6)


def _tiff_directory(entries, at):
    """One big-endian TIFF directory placed at ``at``; entries are (tag, type, count, bytes)."""
    data_at = at + 2 + 12 * len(entries) + 4
    body, data = b"", b""
    for tag, kind, count, payload in sorted(entries):
        if len(payload) <= 4:
            body += struct.pack(">HHI", tag, kind, count) + payload.ljust(4, b"\0")
        else:
            body += struct.pack(">HHII", tag, kind, count, data_at + len(data))
            data += payload + b"\0" * (len(payload) % 2)
    return struct.pack(">H", len(entries)) + body + b"\0\0\0\0" + data


def _gain_table(gains, spacing=(1.0, 1.0), origin=(0.0, 0.0), weights=(0, 0, 0, 0, 1)):
    """A ProfileGainTableMap: rows x columns x brightness steps of gains."""
    import numpy as np
    gains = np.asarray(gains, dtype=">f4")
    rows, cols, steps = gains.shape
    return struct.pack(">IIddddI5f", rows, cols, *spacing, *origin, steps, *weights) + gains.tobytes()


def _write_proraw_dng(path, curve=None, exposure=None, table=None, table_in_ifd0=False):
    """A pixel-less DNG holding the tags ProRAW renders with, laid out like an iPhone's."""
    ifd0 = [(254, 4, 1, struct.pack(">I", 1))]
    if curve is not None:
        flat = [value for point in curve for value in point]
        ifd0.append((50940, 11, len(flat), struct.pack(f">{len(flat)}f", *flat)))
    if exposure is not None:
        ifd0.append((50730, 10, 1, struct.pack(">ii", *exposure)))
    raw_ifd = [(254, 4, 1, struct.pack(">I", 0))]
    if table is not None:
        (ifd0 if table_in_ifd0 else raw_ifd).append((52525, 7, len(table), table))
    sub_at = 8 + len(_tiff_directory(ifd0 + [(330, 4, 1, b"\0" * 4)], 8))
    first = _tiff_directory(ifd0 + [(330, 4, 1, struct.pack(">I", sub_at))], 8)
    path.write_bytes(b"MM\0*" + struct.pack(">I", 8) + first + _tiff_directory(raw_ifd, sub_at))
    return path


def test_a_proraw_dng_gives_its_tone_curve_exposure_and_gain_table(tmp_workdir):
    import numpy as np
    import imgconverter

    gains = np.arange(24, dtype=np.float32).reshape(2, 3, 4) / 8
    src = _write_proraw_dng(tmp_workdir / "IMG_0001.DNG", curve=[(0, 0), (0.5, 0.25), (1, 1)],
                            exposure=(-3, 10), table=_gain_table(gains, (0.5, 0.25), (0.25, 0.125)))

    rendering = imgconverter._proraw_rendering(src)

    assert rendering is not None
    assert rendering["exposure"] == pytest.approx(-0.3)
    assert rendering["curve"][0].tolist() == [0, 0.5, 1]
    assert rendering["curve"][1].tolist() == [0, 0.25, 1]
    assert rendering["gains"].tolist() == gains.tolist()
    assert rendering["spacing"] == (0.5, 0.25)
    assert rendering["origin"] == (0.25, 0.125)
    assert rendering["weights"].tolist() == [0, 0, 0, 0, 1]
    moved = _write_proraw_dng(tmp_workdir / "IMG_0002.DNG", curve=[(0, 0), (1, 1)],
                              table=_gain_table(gains), table_in_ifd0=True)
    assert imgconverter._proraw_rendering(moved)["exposure"] == 0


def test_a_raw_file_without_both_proraw_tags_is_not_rendered_as_proraw(tmp_workdir):
    import numpy as np
    import imgconverter

    curve = [(0, 0), (0.5, 0.25), (1, 1)]
    table = _gain_table(np.ones((2, 2, 3)))
    unread = {
        "no_table.dng": dict(curve=curve, exposure=(1, 2)),
        "no_curve.dng": dict(exposure=(1, 2), table=table),
        "short_table.dng": dict(curve=curve, table=table[:-4]),
        "empty_table.dng": dict(curve=curve, table=_gain_table(np.ones((0, 2, 3)))),
        "backwards_curve.dng": dict(curve=[(0, 0), (1, 1), (0.5, 0.25)], table=table),
    }
    for name, tags in unread.items():
        assert imgconverter._proraw_rendering(_write_proraw_dng(tmp_workdir / name, **tags)) is None, name
    for name, data in {"cr2.cr2": b"II*\0\x10\0\0\0CR\x02\0", "junk.dng": b"synthetic raw payload",
                       "empty.dng": b""}.items():
        (tmp_workdir / name).write_bytes(data)
        assert imgconverter._proraw_rendering(tmp_workdir / name) is None, name


def test_a_gain_table_scales_each_pixel_by_its_place_and_brightness():
    import numpy as np
    import imgconverter

    # Two columns sit on the two table columns. The left one's gain rises
    # from 1 to 3 with the brightest channel; the right one's is always 2.
    rendering = {
        "gains": np.array([[[1, 3], [2, 2]]], dtype=np.float32),
        "spacing": (1.0, 0.5), "origin": (0.0, 0.25),
        "weights": np.array([0, 0, 0, 0, 1], dtype=np.float32),
    }
    pixels = np.array([[[0.5, 0.25, 0.1], [0.5, 0.5, 0.5]]], dtype=np.float32)

    gains = imgconverter._proraw_gains(pixels, rendering, 0, 1)

    assert gains.shape == (1, 2)
    assert gains[0].tolist() == pytest.approx([2.0, 2.0])
    rendering["weights"] = np.array([1, 0, 0, 0, 0], dtype=np.float32)
    pixels[0, 0, 0] = 0.25
    assert imgconverter._proraw_gains(pixels, rendering, 0, 1)[0].tolist() == pytest.approx([1.5, 2.0])


def test_a_proraw_file_is_rendered_with_its_own_curve_gain_table_and_exposure(tmp_workdir, monkeypatch):
    import numpy as np
    import imgconverter
    from PIL import Image

    source = _write_proraw_dng(tmp_workdir / "IMG_0001.DNG", curve=[(0, 0), (0.5, 0.25), (1, 1)],
                               exposure=(1, 1), table=_gain_table(np.full((1, 1, 2), 1.0)))
    linear = np.full((6, 8, 3), 16384, dtype=np.uint16)
    linear[0, 0] = 32768
    calls = {}

    class FakeRaw:
        sizes = SimpleNamespace(width=8, height=6, flip=6)

        def postprocess(self, **kwargs):
            calls["postprocess"] = kwargs
            return linear

        def close(self):
            calls["closed"] = True

    class FakeRawPy:
        ColorSpace = SimpleNamespace(ProPhoto="prophoto")

        @staticmethod
        def imread(path):
            return FakeRaw()

    monkeypatch.setattr(imgconverter, "HAS_RAWPY", True)
    monkeypatch.setattr(imgconverter, "rawpy", FakeRawPy)
    monkeypatch.setattr(imgconverter, "ISOLATE_DECODERS", False)
    result = convert_file(source, tmp_workdir / "out", fmt="png")

    assert result.success, result.error
    assert calls["postprocess"] == {"use_camera_wb": True, "output_bps": 16, "gamma": (1, 1),
                                    "no_auto_bright": True, "user_flip": 0, "output_color": "prophoto"}
    assert calls["closed"] is True
    with Image.open(result.dst) as output:
        # Turned a quarter clockwise, as LibRaw would have: the stored
        # top-left corner is now top right.
        assert output.size == (6, 8)
        # 0.25 linear, +1 EV, through the curve to 0.25, sRGB-encoded.
        assert all(abs(value - 137) <= 1 for value in output.getpixel((0, 0)))
        # 0.5 linear, +1 EV, is white.
        assert output.getpixel((5, 0)) == (255, 255, 255)


@pytest.mark.skipif(not os.environ.get("IMGCONVERTER_PRORAW_SAMPLE"),
                    reason="set IMGCONVERTER_PRORAW_SAMPLE to a ProRAW DNG, e.g. raw.pixls.us "
                           "Apple/iPhone 12 Pro/IMG_1361.DNG")
def test_the_proraw_sample_comes_closer_to_apples_own_rendering():
    import numpy as np
    import imgconverter
    from PIL import Image
    rawpy = pytest.importorskip("rawpy")
    pytest.importorskip("ssimulacra2")

    sample = Path(os.environ["IMGCONVERTER_PRORAW_SAMPLE"])
    with rawpy.imread(str(sample)) as raw:
        thumb = raw.extract_thumb()
        flip = raw.sizes.flip
        before = Image.fromarray(raw.postprocess(use_camera_wb=True, output_bps=8, gamma=(2.4, 12.92)))
    assert thumb.format == rawpy.ThumbFormat.JPEG
    import io
    with Image.open(io.BytesIO(thumb.data)) as preview:
        apple = Image.fromarray(imgconverter._libraw_flip(np.asarray(preview.convert("RGB")), flip))
    header, data = imgconverter._decode_raw_pixels(str(sample), imgconverter.DecodeResourcePolicy())
    after = Image.frombytes(header[0], header[1], data)

    size = (apple.width // 4, apple.height // 4)
    apple, before, after = (image.resize(size, Image.BOX) for image in (apple, before, after))
    assert imgconverter._ssimulacra2_score(apple, after) > 45 > imgconverter._ssimulacra2_score(apple, before)


@pytest.mark.skipif(not HAS_JXL, reason="pillow-jxl-plugin missing")
def test_a_decoder_that_crashes_or_hangs_fails_only_that_file(rgb_image, tmp_workdir):
    import os
    import time
    import imgconverter
    from PIL import Image

    limit = imgconverter.DECODE_HELPER_MIN_MEMORY
    with pytest.raises(imgconverter._DecoderStopped, match="stopped unexpectedly on a.dng"):
        imgconverter._run_in_decoder_helper(os._exit, (3,), limit, 60, "a.dng")
    with pytest.raises(imgconverter.DecodeResourceLimitError, match="b.jxl was still decoding"):
        imgconverter._run_in_decoder_helper(time.sleep, (60,), limit, 2, "b.jxl")

    source = tmp_workdir / "next.jxl"
    rgb_image.save(source)
    result = convert_file(source, tmp_workdir / "out", fmt="png")
    assert result.success, result.error
    assert imgconverter._DECODE_HELPERS, "the JPEG XL file was decoded in a helper"
    with Image.open(result.dst) as output:
        assert output.size == rgb_image.size


def test_jpeg_2000_and_c2pa_run_in_the_helper(rgb_image, tmp_workdir, monkeypatch):
    import imgconverter

    def here(*args, **kwargs):
        raise AssertionError("ran in the app's own process")

    source = tmp_workdir / "photo.jp2"
    rgb_image.save(source)
    monkeypatch.setattr(imgconverter, "_open_picture", here)
    picture, _meta = imgconverter._open_image(source)
    assert picture.size == rgb_image.size and picture.format == "JPEG2000"
    if imgconverter.HAS_C2PA_PYTHON:
        plain = tmp_workdir / "plain.jpg"
        rgb_image.save(plain)
        monkeypatch.setattr(imgconverter, "_verify_c2pa_sdk", here)
        assert imgconverter._verify_c2pa(plain) == {"status": "no-manifest"}


@pytest.mark.parametrize("ext, size, how", [
    (".webp", (37, 29), {"lossless": True}), (".webp", (640, 480), {"quality": 80}),
    (".webp", (300, 200), {"exif": b"Exif\0\0MM\0*\0\0\0\x08\0\0"}),
    (".jxl", (37, 29), {}), (".jxl", (640, 480), {}), (".jxl", (1600, 900), {}),
    (".jxl", (2400, 16), {}), (".jxl", (64, 48), {}), (".jxl", (300, 200), {"use_container": True}),
])
def test_oversized_jxl_and_webp_are_refused_from_their_header(tmp_workdir, monkeypatch, ext, size, how):
    import imgconverter
    from PIL import Image

    if ext == ".jxl" and not HAS_JXL:
        pytest.skip("pillow-jxl-plugin missing")
    source = tmp_workdir / f"big{ext}"
    Image.new("RGB", size, (90, 120, 150)).save(source, **how)
    assert imgconverter._declared_size(source) == size

    def never(*args, **kwargs):
        raise AssertionError("the decoder ran")

    monkeypatch.setattr(imgconverter, "_open_picture", never)
    monkeypatch.setattr(imgconverter, "_decode_isolated", never)
    policy = imgconverter.DecodeResourcePolicy(max_pixels=size[0] * size[1] - 1)
    with pytest.raises(imgconverter.DecodeResourceLimitError, match="max-pixels exceeded"):
        imgconverter._open_image(source, policy)
    assert imgconverter.count_frames(source) == 1


@pytest.mark.parametrize("quality", [50, 90, 95, 100])
def test_a_noise_image_saves_as_jpeg_at_any_quality(tmp_workdir, quality):
    import numpy as np
    from PIL import Image
    from imgconverter import ConvertOptions

    noise = np.random.default_rng(7).integers(0, 256, (2250, 3000, 3), dtype=np.uint8)
    source = tmp_workdir / "noise.bmp"
    Image.fromarray(noise, "RGB").save(source)
    opts = ConvertOptions(fmt="jpeg", jpeg_quality=quality, progressive_jpeg=quality == 95)
    result = convert_file(source, tmp_workdir / "out", opts=opts)
    assert result.success, result.error
    with Image.open(result.dst) as output:
        assert output.size == (3000, 2250)


def test_auto_rgb_selects_jpeg(rgb_image, tmp_workdir):
    """auto-mode RGB input (no alpha) should pick JPEG, not PNG."""
    src = tmp_workdir / "solid.bmp"
    rgb_image.save(src)
    out_dir = tmp_workdir / "out"

    result = convert_file(src, out_dir, fmt="auto")
    assert result.success
    assert result.dst.suffix == ".jpg"


def test_same_format_no_op_skip(rgb_image, tmp_workdir):
    """JPEG source -> JPEG target with no processing -> skipped, source untouched."""
    src = tmp_workdir / "src.jpg"
    rgb_image.save(src, "JPEG", quality=90)
    out_dir = tmp_workdir / "out"
    original_size = src.stat().st_size

    result = convert_file(src, out_dir, fmt="jpeg")
    assert result.skipped
    assert src.stat().st_size == original_size


def test_output_validation_catches_truncated_write(rgb_image, tmp_workdir, monkeypatch):
    """If the saved file has wrong dimensions, convert_file must surface the error."""
    src = tmp_workdir / "src.bmp"
    rgb_image.save(src)
    out_dir = tmp_workdir / "out"

    # Patch Image.save to write a different-size image (simulates truncation/corruption).
    from PIL import Image as PILImage
    real_save = PILImage.Image.save

    def bad_save(self, fp, *args, **kwargs):
        # write a 1x1 instead of original to force the dim-match check to fail
        return real_save(PILImage.new("RGB", (1, 1), (0, 0, 0)), fp, *args, **kwargs)

    monkeypatch.setattr(PILImage.Image, "save", bad_save)
    result = convert_file(src, out_dir, fmt="png")

    assert not result.success
    assert "size" in result.error.lower()


def test_zero_byte_file_fails_gracefully(tmp_workdir):
    """A zero-byte file should fail with a clear error, not crash."""
    src = tmp_workdir / "empty.jpg"
    src.write_bytes(b"")
    out_dir = tmp_workdir / "out"
    result = convert_file(src, out_dir, fmt="png")
    assert not result.success
    assert result.error


def test_1x1_pixel_converts_to_all_formats(tmp_workdir):
    """1x1 pixel images must convert without crashing."""
    from PIL import Image as PILImage
    src = tmp_workdir / "tiny.bmp"
    PILImage.new("RGB", (1, 1), (42, 42, 42)).save(src)
    for fmt in ["jpeg", "png", "webp"]:
        result = convert_file(src, tmp_workdir / f"out_{fmt}", fmt=fmt)
        assert result.success, f"1x1 -> {fmt} failed: {result.error}"


@pytest.mark.parametrize("in_place", [False, True], ids=["to a folder", "in place"])
def test_converted_files_keep_the_original_dates(tmp_workdir, in_place, fake_trash):
    import os
    import imgconverter
    from PIL import Image

    source = tmp_workdir / "photo.png"
    Image.new("RGB", (40, 30), "teal").save(source)
    taken = 1_500_000_000_000_000_000  # 2017
    os.utime(source, ns=(taken, taken))
    if os.name == "nt":
        imgconverter._set_creation_time(source, taken)
    out = tmp_workdir if in_place else tmp_workdir / "out"
    opts = imgconverter.ConvertOptions(fmt="jpeg", in_place=in_place, base_dir=tmp_workdir)

    result = imgconverter.convert_file(source, out, opts=opts)

    assert result.success, result.error
    written = result.dst.stat()
    assert written.st_mtime_ns == taken
    if os.name == "nt":
        assert getattr(written, "st_birthtime_ns", written.st_ctime_ns) == taken
    again = imgconverter.convert_file(
        result.dst, tmp_workdir / "today", opts=imgconverter.ConvertOptions(fmt="png", keep_dates=False))
    assert again.dst.stat().st_mtime_ns > taken


@pytest.mark.parametrize("kind", ["JPEG", "HEIF"])
def test_capture_dates_come_from_date_time_original(tmp_workdir, kind):
    import os
    from datetime import datetime, timezone
    import imgconverter
    from PIL import Image

    exif = Image.Exif()
    exif.get_ifd(0x8769).update({0x9003: "2019:07:04 15:30:00", 0x9011: "+02:00"})
    photo = tmp_workdir / ("photo.jpg" if kind == "JPEG" else "photo.heic")
    Image.new("RGB", (40, 30), "teal").save(photo, kind, exif=exif.tobytes())
    plain = tmp_workdir / "plain.jpg"
    Image.new("RGB", (40, 30), "teal").save(plain)
    copied = 1_500_000_000_000_000_000
    os.utime(plain, ns=(copied, copied))
    if os.name == "nt":
        imgconverter._set_creation_time(plain, copied)
    taken = round(datetime(2019, 7, 4, 13, 30, tzinfo=timezone.utc).timestamp()) * 1_000_000_000

    for source, expected in ((photo, taken), (plain, copied)):
        result = imgconverter.convert_file(
            source, tmp_workdir / "out", opts=imgconverter.ConvertOptions(fmt="png", capture_dates=True))
        assert result.success, result.error
        written = result.dst.stat()
        assert written.st_mtime_ns == expected, source.name
        if os.name == "nt":
            assert getattr(written, "st_birthtime_ns", written.st_ctime_ns) == expected, source.name


def test_htj2k_is_lossless_at_quality_100_and_smaller_below(tmp_workdir, monkeypatch, capsys):
    import imgconverter
    if imgconverter._htj2k_codec() is None:
        pytest.skip("imagecodecs isn't installed")
    import imagecodecs
    import numpy as np
    from PIL import Image

    source = tmp_workdir / "photo.png"
    picture = Image.merge("RGB", (
        Image.linear_gradient("L").resize((96, 64)),
        Image.radial_gradient("L").resize((96, 64)),
        Image.linear_gradient("L").rotate(90).resize((96, 64)),
    ))
    picture.save(source)
    pixels = np.asarray(picture)

    lossless = convert_file(source, tmp_workdir / "lossless",
                            opts=imgconverter.ConvertOptions(fmt="htj2k", jpeg_quality=100))
    lossy = convert_file(source, tmp_workdir / "lossy",
                         opts=imgconverter.ConvertOptions(fmt="htj2k", jpeg_quality=60))
    assert lossless.success and lossy.success, (lossless.error, lossy.error)
    assert lossless.dst.suffix == ".j2c"
    data = lossless.dst.read_bytes()
    assert data[:4] == b"\xff\x4f\xff\x51"
    assert (imagecodecs.htj2k_decode(data) == pixels).all()
    assert lossy.dst.stat().st_size < lossless.dst.stat().st_size
    decoded = imagecodecs.htj2k_decode(lossy.dst.read_bytes())
    assert 0 < np.abs(decoded.astype(int) - pixels).mean() < 4

    monkeypatch.setattr(imgconverter, "_htj2k_codec", lambda: None)
    args = imgconverter._build_parser().parse_args(
        ["--input", str(source), "--format", "htj2k", "--output", str(tmp_workdir / "none")])
    with pytest.raises(SystemExit) as exc:
        imgconverter._run_cli(args)
    assert exc.value.code == imgconverter.EXIT_DEP_MISSING
    assert "pip install imagecodecs" in capsys.readouterr().err


def test_svg_keeps_its_transparency_and_draws_at_the_dpi_asked(tmp_workdir):
    import imgconverter
    from PIL import Image
    if not imgconverter.HAS_RESVG:
        pytest.skip("resvg-py isn't installed")
    svg = tmp_workdir / "icon.svg"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20">'
                   '<rect width="20" height="20" fill="red"/></svg>', encoding="utf-8")
    own = convert_file(svg, tmp_workdir / "own", opts=imgconverter.ConvertOptions(fmt="png"))
    big = convert_file(svg, tmp_workdir / "big", opts=imgconverter.ConvertOptions(fmt="png", render_dpi=192))
    assert own.success and big.success, (own.error, big.error)
    with Image.open(own.dst) as image:
        assert image.size == (40, 20) and image.mode == "RGBA"
        assert image.getpixel((5, 5)) == (255, 0, 0, 255)
        assert image.getpixel((30, 10))[3] == 0
    with Image.open(big.dst) as image:
        assert image.size == (80, 40)


def test_each_pdf_page_becomes_its_own_picture(tmp_workdir):
    import imgconverter
    from PIL import Image
    if not imgconverter.HAS_PDFIUM:
        pytest.skip("pypdfium2 isn't installed")
    pdf = tmp_workdir / "scan.pdf"
    pages = [Image.new("RGB", (144, 72), color) for color in ("red", "blue")]  # 2 by 1 inches at 72 DPI
    pages[0].save(pdf, save_all=True, append_images=pages[1:], resolution=72)
    result = convert_file(pdf, tmp_workdir / "out", opts=imgconverter.ConvertOptions(fmt="png"))
    assert result.success, result.error
    written = sorted((tmp_workdir / "out").rglob("*.png"))
    assert [path.name for path in written] == ["scan-p1.png", "scan-p2.png"]
    with Image.open(written[1]) as image:
        assert image.size == (300, 150)  # 150 DPI unless --render-dpi says otherwise
        red, green, blue = image.getpixel((150, 75))
        assert blue > 200 and red < 50


def test_a_pdf_page_keeps_its_pixel_size_when_points_are_fractional(tmp_workdir):
    import imgconverter
    from PIL import Image
    if not imgconverter.HAS_PDFIUM:
        pytest.skip("pypdfium2 isn't installed")
    pdf = tmp_workdir / "page.pdf"
    Image.new("RGB", (256, 192), "blue").save(pdf, resolution=150)  # 122.88 by 92.16 points
    result = convert_file(pdf, tmp_workdir / "out", opts=imgconverter.ConvertOptions(fmt="png"))
    assert result.success, result.error
    with Image.open(tmp_workdir / "out" / "page-p1.png") as image:
        assert image.size == (256, 192)


def test_a_scan_names_the_add_on_a_left_out_file_needs(tmp_workdir, monkeypatch):
    import imgconverter
    from PIL import Image
    monkeypatch.setitem(imgconverter.FORMAT_FAMILIES, "PDF", (imgconverter.PDF_EXTS, False))
    monkeypatch.setattr(imgconverter, "HAS_PDFIUM", False)
    (tmp_workdir / "doc.pdf").write_bytes(b"%PDF-1.4")
    Image.new("RGB", (4, 4)).save(tmp_workdir / "a.png")
    scan = imgconverter.scan_directory(tmp_workdir)
    assert [path.name for path in scan.files] == ["a.png"]
    assert scan.missing == {"PDF (pip install pypdfium2)": 1}
    assert "pip install pypdfium2" in imgconverter._missing_note(scan.missing)


def test_a_photoshop_file_converts_as_its_flattened_image(tmp_workdir):
    import struct
    from PIL import Image
    psd = tmp_workdir / "layout.psd"
    planes = bytes([255, 0, 0, 255]) + bytes([0, 255, 0, 0]) + bytes([0, 0, 255, 0])  # R, G and B planes
    psd.write_bytes(
        b"8BPS" + struct.pack(">H6xHIIHH", 1, 3, 2, 2, 8, 3)  # version, channels, height, width, depth, RGB
        + struct.pack(">III", 0, 0, 0)  # no color table, resources or layers
        + struct.pack(">H", 0) + planes)  # raw pixel data
    result = convert_file(psd, tmp_workdir / "out", opts=imgconverter_options(fmt="png"))
    assert result.success, result.error
    with Image.open(result.dst) as image:
        assert image.size == (2, 2)
        assert [image.getpixel(xy) for xy in ((0, 0), (1, 0), (0, 1), (1, 1))] == [
            (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 0, 0)]


def test_unsigned_16_bit_fits_keeps_its_values(tmp_workdir):
    import struct
    from PIL import Image

    def cards(*lines):
        header = b"".join(line.ljust(80).encode("ascii") for line in (*lines, "END"))
        return header.ljust(-(-len(header) // 2880) * 2880)

    values = [0, 1000, 40000, 65535]  # 2 by 2, bottom row first as FITS stores it
    fits = tmp_workdir / "m42.fits"
    data = struct.pack(">4h", *(value - 32768 for value in values))
    fits.write_bytes(cards("SIMPLE  =                    T", "BITPIX  =                   16",
                           "NAXIS   =                    2", "NAXIS1  =                    2",
                           "NAXIS2  =                    2", "BZERO   =                32768",
                           "BSCALE  =                    1") + data.ljust(2880, b"\0"))
    result = convert_file(fits, tmp_workdir / "out", opts=imgconverter_options(fmt="png"))
    assert result.success, result.error
    with Image.open(result.dst) as image:
        assert image.mode in ("I;16", "I")
        assert [image.getpixel(xy) for xy in ((0, 1), (1, 1), (0, 0), (1, 0))] == values


def test_exr_and_dpx_come_out_as_8_bit_srgb(tmp_workdir):
    import imgconverter
    from PIL import Image
    if not imgconverter.HAS_OIIO:
        pytest.skip("OpenImageIO isn't installed")
    import numpy as np
    import OpenImageIO as oiio

    def write(path, pixels, kind, **attributes):
        spec = oiio.ImageSpec(pixels.shape[1], pixels.shape[0], pixels.shape[2], kind)
        for name, value in attributes.items():
            spec.attribute(name, value)
        out = oiio.ImageOutput.create(str(path))
        assert out.open(str(path), spec), oiio.geterror()
        out.write_image(pixels)
        out.close()

    light = np.zeros((4, 6, 3), np.float32)
    light[...] = np.array([0.0, 0.05, 0.18, 1.0, 4.0, 16.0], np.float32)[None, :, None]
    write(tmp_workdir / "render.exr", light, "half")
    display = np.zeros((4, 6, 3), np.float32)
    display[...] = np.linspace(0, 1, 6, dtype=np.float32)[None, :, None]
    write(tmp_workdir / "scan.dpx", display, "uint16", **{"oiio:BitsPerSample": 10})

    for name in ("render.exr", "scan.dpx"):
        result = convert_file(tmp_workdir / name, tmp_workdir / "out", opts=imgconverter_options(fmt="png"))
        assert result.success, (name, result.error)
        with Image.open(result.dst) as image:
            row = [image.getpixel((x, 1))[0] for x in range(6)]
        assert image.mode == "RGB" and row == sorted(row) and row[0] == 0, (name, row)
        if name == "scan.dpx":
            assert row == [round(255 * value) for value in np.linspace(0, 1, 6)]
        else:
            assert row[-1] == 255 and 100 < row[2] < 130  # 18% gray stays mid-gray


def test_a_gimp_file_converts_as_its_flattened_image(tmp_workdir):
    import shutil
    import imgconverter
    from pathlib import Path
    from PIL import Image
    if not imgconverter.HAS_GIMPFORMATS:
        pytest.skip("gimpformats isn't installed")
    xcf = tmp_workdir / "drawing.xcf"
    shutil.copy(Path(__file__).parent / "data" / "gimp-64x64.xcf", xcf)
    result = convert_file(xcf, tmp_workdir / "out", opts=imgconverter_options(fmt="png"))
    assert result.success, result.error
    with Image.open(result.dst) as image:
        assert image.size == (64, 64)
        assert image.convert("RGB").getpixel((32, 32)) == (73, 77, 79)  # the file's tiles are one run of this color
