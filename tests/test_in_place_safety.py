"""An in-place run must never lose a picture, whatever goes wrong around it."""
import io
import json
import math
import multiprocessing
import os
import stat
import struct
import subprocess
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

import pillow_heif
import pytest
from PIL import Image

import imgconverter
from imgconverter import (
    ConvertOptions,
    _build_parser,
    _convert_animated_or_sequence,
    _run_cli,
    convert_file,
    count_frames,
)
from tests.conftest import fake_trash_in

REAL_MOVE_TO_TRASH = imgconverter._move_to_trash


def _color(number: int) -> tuple[int, int, int]:
    return (number * 2, 255 - number * 2, (number * 37) % 256)


def _colliding_sources(folder: Path) -> dict[int, Path]:
    """120 images whose outputs all want one of 40 names. Each has its own color."""
    folder.mkdir(parents=True, exist_ok=True)
    sources = {}
    for number in range(120):
        ext = (".bmp", ".png", ".tiff")[number % 3]
        path = folder / f"photo{number // 3:02d}{ext}"
        Image.new("RGB", (24, 16), _color(number)).save(path)
        sources[number] = path
    return sources


def _colors_in(paths) -> set[int]:
    """Match decoded outputs back to the image numbers they came from."""
    found = set()
    for path in paths:
        with Image.open(path) as img:
            pixel = img.convert("RGB").getpixel((5, 5))
        number = min(range(120), key=lambda n: sum(abs(a - b) for a, b in zip(pixel, _color(n))))
        assert sum(abs(a - b) for a, b in zip(pixel, _color(number))) < 8, path
        found.add(number)
    return found


def _naming_options(in_place: bool) -> ConvertOptions:
    # ExifTool starts a process per file and has no say in names.
    return ConvertOptions(fmt="jpeg", in_place=in_place, use_exiftool=False)


def _convert_in_child(job):
    src, out, in_place, trash = job
    imgconverter._move_to_trash = fake_trash_in(Path(trash))
    imgconverter.FFPROBE_PATH = None
    return convert_file(src, out, opts=_naming_options(in_place))


@pytest.mark.parametrize("in_place", [True, False], ids=["in-place", "to-folder"])
@pytest.mark.parametrize("pool", ["threads", "processes"])
def test_parallel_workers_never_share_an_output_name(
        tmp_path, monkeypatch, fake_trash, in_place, pool):
    monkeypatch.setattr(imgconverter, "FFPROBE_PATH", None)
    folder = tmp_path / "in"
    sources = _colliding_sources(folder)
    out = folder if in_place else tmp_path / "out"
    if pool == "threads":
        opts = _naming_options(in_place)
        with ThreadPoolExecutor(8) as executor:
            results = list(executor.map(lambda s: convert_file(s, out, opts=opts), sources.values()))
    else:
        jobs = [(s, out, in_place, fake_trash) for s in sources.values()]
        with ProcessPoolExecutor(3) as executor:
            results = list(executor.map(_convert_in_child, jobs))

    assert [r.error for r in results if not r.success] == []
    outputs = {r.dst for r in results}
    assert len(outputs) == 120
    assert _colors_in(outputs) == set(range(120))
    left_behind = [p.name for p in out.iterdir() if p not in outputs]
    assert left_behind == []
    survivors = [s for s in sources.values() if s.exists()]
    assert len(survivors) == (0 if in_place else 120)


def _three_page_tiff(path: Path):
    pages = [Image.new("RGB", (20, 20), c) for c in ("red", "green", "blue")]
    pages[0].save(path, save_all=True, append_images=pages[1:])


def _heic_burst(path: Path):
    heif = pillow_heif.HeifFile()
    for color in ("red", "green", "blue", "white"):
        heif.add_from_pillow(Image.new("RGB", (64, 64), color))
    heif.save(path, quality=90)


def _animated_gif(path: Path):
    frames = [Image.new("RGB", (20, 20), c) for c in ("red", "green")]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=50)


def _two_image_mpo(path: Path):
    frames = [Image.new("RGB", (40, 30), c) for c in ("red", "green")]
    frames[0].save(path, "MPO", save_all=True, append_images=frames[1:])


@pytest.mark.parametrize("name, make, frames, fmt", [
    ("scan.tiff", _three_page_tiff, 3, "png"),
    ("burst.heic", _heic_burst, 4, "jpeg"),
    ("clip.gif", _animated_gif, 2, "webp"),
    ("stereo.jpg", _two_image_mpo, 2, "png"),
])
def test_source_with_unwritten_frames_is_kept(tmp_path, name, make, frames, fmt):
    src = tmp_path / name
    make(src)
    before = src.read_bytes()
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt=fmt, in_place=True))
    assert result.success, result.error
    assert src.read_bytes() == before
    assert not result.src_deleted
    assert f"kept original: 1 of {frames} frames written" in result.warnings


def test_same_name_output_with_unwritten_frames_gets_a_number(tmp_path):
    src = tmp_path / "scan.tiff"
    _three_page_tiff(src)
    before = src.read_bytes()
    result = convert_file(
        src, tmp_path,
        opts=ConvertOptions(fmt="tiff", in_place=True, tiff_compression="lzw", grayscale=True),
    )
    assert result.success, result.error
    assert src.read_bytes() == before
    assert result.dst == tmp_path / "scan_1.tiff"


def _relabel_second_mpo_image(path: Path, kind: int):
    """Write ``kind`` into the MPO index entry of the second picture."""
    with Image.open(path) as img:
        entry = img.mpinfo[0xB002][1]
    data = path.read_bytes()
    for order in "<>":
        place = struct.pack(order + "LL", entry["Size"], entry["DataOffset"])
        if place in data:
            at = data.index(place) - 4
            path.write_bytes(data[:at] + struct.pack(order + "L", kind) + data[at + 4:])
            return
    pytest.fail("MPO index entry not found")


def test_camera_previews_do_not_count_as_pictures(tmp_path, fake_trash):
    """Sony and others append a small preview as a second MPO image."""
    src = tmp_path / "camera.jpg"
    _two_image_mpo(src)
    assert count_frames(src) == 2
    _relabel_second_mpo_image(src, 0x010002)  # "Large Thumbnail (Full HD)"
    assert count_frames(src) == 1
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="png", in_place=True))
    assert result.success, result.error
    assert result.src_deleted and not src.exists()


def test_an_hdr_gain_map_does_not_count_as_a_picture(tmp_path):
    """Phones store the HDR brightness map as a second image in the JPEG."""
    marker = b'<x:xmpmeta xmlns:HDRGainMap="http://ns.apple.com/HDRGainMap/1.0/"/>'
    for name, xmp, pictures in (("hdr.jpg", marker, 1), ("two.jpg", b"<x:xmpmeta/>", 2)):
        src = tmp_path / name
        photo, second = (Image.new("RGB", (400, 300), c) for c in ("red", "gray"))
        second.encoderinfo = {"xmp": xmp}
        photo.save(src, "MPO", save_all=True, append_images=[second])
        assert xmp in src.read_bytes()
        assert count_frames(src) == pictures


def test_frames_all_in_place_retires_source_only_when_every_page_is_new(tmp_path, fake_trash):
    src = tmp_path / "scan.tiff"
    _three_page_tiff(src)
    opts = ConvertOptions(fmt="png", in_place=True)
    result = _convert_animated_or_sequence(src, tmp_path / "unused", "png", True, opts=opts)
    assert result.success, result.error
    assert result.src_deleted and not src.exists()
    assert len(list(fake_trash.iterdir())) == 1
    assert sorted(p.name for p in tmp_path.glob("*.png")) == [
        "scan.001.png", "scan.002.png", "scan.003.png",
    ]
    assert not (tmp_path / "unused").exists()

    _three_page_tiff(src)
    again = _convert_animated_or_sequence(
        src, tmp_path, "png", True,
        opts=ConvertOptions(fmt="png", in_place=True, skip_existing=True),
    )
    assert src.exists() and not again.src_deleted


def test_exported_pages_never_overwrite_or_mix_with_other_files(tmp_path):
    src = tmp_path / "scan.tiff"
    _three_page_tiff(src)
    out = tmp_path / "out"
    out.mkdir()
    (out / "scan.002.png").write_bytes(b"someone else's file")
    result = _convert_animated_or_sequence(src, out, "png", True, opts=ConvertOptions(fmt="png"))
    assert result.success, result.error
    assert (out / "scan.002.png").read_bytes() == b"someone else's file"
    assert sorted(p.name for p in out.iterdir()) == [
        "scan.002.png", "scan_1.001.png", "scan_1.002.png", "scan_1.003.png",
    ]


def test_animated_save_over_its_own_source_keeps_the_original_recoverable(tmp_path, fake_trash):
    src = tmp_path / "clip.webp"
    frames = [Image.new("RGB", (20, 20), c) for c in ("red", "green")]
    frames[0].save(src, save_all=True, append_images=frames[1:], duration=50)
    before = src.read_bytes()
    opts = ConvertOptions(fmt="webp", in_place=True, resize_mode="scale", resize_value=50)
    result = _convert_animated_or_sequence(src, tmp_path, "webp", False, opts=opts)
    assert result.success, result.error
    assert result.dst == src
    with Image.open(src) as img:
        assert (img.size, img.n_frames) == ((10, 10), 2)
    assert [p.read_bytes() for p in fake_trash.iterdir()] == [before]


def test_failed_replace_leaves_the_original_alone(tmp_path, monkeypatch, fake_trash, rgb_image):
    src = tmp_path / "photo.jpg"
    rgb_image.save(src, quality=90)
    before = src.read_bytes()

    def disk_full(_old, _new):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(imgconverter.os, "replace", disk_full)
    result = convert_file(
        src, tmp_path,
        opts=ConvertOptions(fmt="jpeg", in_place=True, sepia=True, use_exiftool=False),
    )
    assert not result.success
    assert src.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["photo.jpg"]
    assert list(fake_trash.iterdir()) == []


def test_a_replaced_source_never_loses_its_name(tmp_path, monkeypatch, fake_trash, rgb_image):
    """A crash or a second worker must find a complete photo.jpg at every step."""
    src = tmp_path / "photo.jpg"
    rgb_image.save(src, quality=90)
    before = src.read_bytes()
    steps = []

    def watched(module, name):
        real = getattr(module, name)

        def step(*args):
            result = real(*args)
            steps.append(name)
            with Image.open(src) as img:
                img.load()
            return result
        monkeypatch.setattr(module, name, step)

    watched(imgconverter, "_move_to_trash")
    watched(imgconverter.os, "replace")
    result = convert_file(
        src, tmp_path,
        opts=ConvertOptions(fmt="jpeg", in_place=True, sepia=True, use_exiftool=False),
    )
    assert result.success, result.error
    assert steps == ["_move_to_trash", "replace"]
    assert result.dst == src and result.src_replaced
    assert result.src_trash_path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["photo.jpg"]


@pytest.mark.parametrize("name", ["photo.jpg", "photo.bmp"])
def test_a_read_only_source_can_be_replaced(tmp_path, rgb_image, name):
    src = tmp_path / name
    rgb_image.save(src)
    src.chmod(0o444)
    mode = stat.S_IMODE(src.stat().st_mode)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True, sepia=True))
    assert result.success, result.error
    assert result.src_replaced or result.src_deleted
    assert not os.access(result.src_trash_path, os.W_OK)
    # The output keeps the original's permissions: read-only here.
    assert stat.S_IMODE(result.dst.stat().st_mode) == mode

    done, note = imgconverter._undo_in_place(result)
    assert done, note
    assert src.exists() and not os.access(src, os.W_OK)
    assert result.dst == src or not result.dst.exists()
    src.chmod(0o644)


def test_the_recycle_bin_needs_only_qtcore(tmp_path, monkeypatch, rgb_image):
    import sys
    import PyQt6.QtCore

    trash = tmp_path / "bin"
    trash.mkdir()

    class QFile:
        @staticmethod
        def moveToTrash(name):
            target = trash / Path(name).name
            os.replace(name, target)
            return True, str(target)

    # QtGui and QtWidgets didn't load, so the window can't start.
    monkeypatch.setattr(imgconverter, "HAS_PYQT6", False)
    monkeypatch.setattr(imgconverter, "_move_to_trash", REAL_MOVE_TO_TRASH)
    monkeypatch.setattr(PyQt6.QtCore, "QFile", QFile)
    src = tmp_path / "photo.jpg"
    rgb_image.save(src)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True, sepia=True))
    assert result.success, result.error
    assert result.src_replaced and result.dst == src, result.warnings
    assert result.src_trash_path.parent == trash
    assert sorted(p.name for p in tmp_path.glob("*.jpg")) == ["photo.jpg"]

    monkeypatch.setitem(sys.modules, "PyQt6.QtCore", None)
    other = tmp_path / "other.jpg"
    rgb_image.save(other)
    result = convert_file(other, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True, sepia=True))
    assert "needs PyQt6" in result.src_kept_reason


def _die_while_publishing(src: Path, out: Path):
    """Run one conversion that stops dead at the first step on a finished file."""
    for name in ("rename", "replace", "link"):
        real = getattr(os, name)

        def step(old, new, *args, _real=real, **kwargs):
            if imgconverter.TEMP_MARKER in str(old):
                os._exit(9)
            return _real(old, new, *args, **kwargs)
        setattr(os, name, step)
    convert_file(src, out, opts=ConvertOptions(fmt="jpeg", use_exiftool=False))
    os._exit(0)


def test_a_crash_never_leaves_an_empty_file_under_a_real_name(tmp_path, rgb_image):
    src = tmp_path / "photo.bmp"
    rgb_image.save(src)
    child = multiprocessing.get_context("spawn").Process(
        target=_die_while_publishing, args=(src, tmp_path / "out"),
    )
    child.start()
    child.join(120)
    assert child.exitcode == 9
    left = list((tmp_path / "out").iterdir())
    assert left and all(imgconverter._is_temp_output(path) for path in left)


def _permissions(path: Path):
    if os.name != "nt":
        return path.stat().st_mode
    listing = subprocess.run(["icacls", path.name], cwd=path.parent, capture_output=True, text=True)
    return listing.stdout.replace(path.name, " " * len(path.name))


def test_outputs_get_the_permissions_of_a_normal_new_file(tmp_path, rgb_image):
    src = tmp_path / "scan.tiff"
    _three_page_tiff(src)
    out = tmp_path / "out"
    out.mkdir()
    normal = out / "scan.000.png"
    normal.write_bytes(b"made the usual way")
    pages = _convert_animated_or_sequence(src, out, "png", True, opts=ConvertOptions(fmt="png"))
    assert pages.success, pages.error
    single = convert_file(src, out, opts=ConvertOptions(fmt="png"))
    assert _permissions(out / "scan.002.png") == _permissions(normal)
    single.dst.rename(out / "scan.999.png")
    assert _permissions(out / "scan.999.png") == _permissions(normal)


def test_source_edited_after_the_output_was_published_is_kept(tmp_path, monkeypatch, rgb_image):
    src = tmp_path / "photo.bmp"
    rgb_image.save(src)

    def edit(*_args, **_kwargs):
        with src.open("ab") as fp:
            fp.write(b"edited")

    monkeypatch.setattr(imgconverter, "_run_sidecar_hooks", edit)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True))
    assert result.success, result.error
    assert src.exists() and "changed during" in result.src_kept_reason


def test_a_cut_off_animation_is_never_published(tmp_path, monkeypatch):
    src = tmp_path / "clip.gif"
    frames = [Image.effect_noise((64, 64), 50 + n).convert("RGB") for n in range(4)]
    frames[0].save(src, save_all=True, append_images=frames[1:], duration=50)
    real_save = Image.Image.save

    def cut_short(self, fp, fmt=None, **kwargs):
        real_save(self, fp, fmt, **kwargs)
        data = Path(fp).read_bytes()
        Path(fp).write_bytes(data[:len(data) * 2 // 3])

    monkeypatch.setattr(Image.Image, "save", cut_short)
    result = _convert_animated_or_sequence(
        src, tmp_path, "png", False, opts=ConvertOptions(fmt="png", in_place=True),
    )
    assert not result.success and "validation failed" in result.error
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["clip.gif"]


def test_an_animation_that_lost_frames_keeps_its_source(tmp_path, monkeypatch):
    src = tmp_path / "clip.gif"
    # The first two turn into the same gray, so an encoder may merge them.
    frames = [Image.new("RGB", (20, 20), c) for c in ((255, 0, 0), (0, 130, 0), "blue", "white")]
    frames[0].save(src, save_all=True, append_images=frames[1:], duration=50)
    assert count_frames(src) == 4
    opts = ConvertOptions(fmt="png", in_place=True, grayscale=True)
    real_save = Image.Image.save

    def drop_last(self, fp, fmt=None, **kwargs):
        kwargs["append_images"] = kwargs["append_images"][:-1]
        kwargs["duration"] = kwargs["duration"][:-1]
        real_save(self, fp, fmt, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Image.Image, "save", drop_last)
        short = _convert_animated_or_sequence(src, tmp_path, "png", False, opts=opts)
    assert short.success and src.exists()
    assert short.src_kept_reason == "2 of 4 frames written"
    whole = _convert_animated_or_sequence(src, tmp_path, "png", False, opts=opts)
    assert whole.success and whole.src_deleted, whole.src_kept_reason
    assert count_frames(whole.dst) == 3


def test_a_plugin_output_nobody_can_open_keeps_the_source(tmp_path, monkeypatch, rgb_image):
    class Encoder:
        fmt, extension = "demoout", ".demoout"

        def save(self, img, path, _options):
            Path(path).write_bytes(b"not a picture")

    monkeypatch.setitem(imgconverter.PLUGIN_ENCODERS, "demoout", Encoder())
    src = tmp_path / "photo.png"
    rgb_image.save(src)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="demoout", in_place=True))
    assert result.success, result.error
    assert src.exists() and "couldn't be checked" in result.src_kept_reason


def test_an_icon_with_several_sizes_is_kept(tmp_path, rgb_image):
    src = tmp_path / "app.ico"
    rgb_image.resize((64, 64)).save(src, sizes=[(16, 16), (32, 32), (64, 64)])
    kept = convert_file(src, tmp_path, opts=ConvertOptions(fmt="png", in_place=True))
    assert kept.success and src.exists()
    assert kept.src_kept_reason == "1 of 3 icon sizes written"

    rgb_image.resize((32, 32)).save(src, sizes=[(32, 32)])
    single = convert_file(src, tmp_path, opts=ConvertOptions(fmt="png", in_place=True))
    assert single.success and single.src_deleted


def test_a_cursor_with_several_sizes_is_kept(tmp_path, rgb_image):
    """Pillow opens the largest one and doesn't mention the others."""
    import io
    images = []
    for size in (16, 32, 48):
        icon = io.BytesIO()
        rgb_image.resize((size, size)).save(icon, "ICO", sizes=[(size, size)], bitmap_format="bmp")
        images.append((size, icon.getvalue()[22:]))
    for count, expected in ((3, "1 of 3 icon sizes written"), (1, "")):
        head, body = struct.pack("<3H", 0, 2, count), b""
        for size, data in images[:count]:
            head += struct.pack("<4B2H2I", size, size, 0, 0, 1, 1, len(data), 6 + 16 * count + len(body))
            body += data
        src = tmp_path / f"arrow{count}.cur"
        src.write_bytes(head + body)
        result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="png", in_place=True))
        assert result.success, result.error
        assert result.src_kept_reason == expected
        assert src.exists() is (count > 1)


def _motion_photo(path: Path, image: Image.Image, *, samsung: bool = False) -> bytes:
    """A photo with a video behind it. Returns the video."""
    video = struct.pack(">I", 24) + b"ftypmp42" + bytes(12) + b"\xff\xd9 frames \xff\xd8" * 40
    if samsung:
        image.save(path, "JPEG", quality=90)
        video = b"MotionPhoto_Data" + video + b"SEFH" + bytes(20) + b"SEFT"
    else:
        image.save(path, "JPEG", quality=90, xmp=b"""<x:xmpmeta xmlns:x="adobe:ns:meta/">
            <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description
            xmlns:GCamera="http://ns.google.com/photos/1.0/camera/" GCamera:MotionPhoto="1"/>
            </rdf:RDF></x:xmpmeta>""")
    with path.open("ab") as fp:
        fp.write(video)
    return video


@pytest.mark.parametrize("samsung", [False, True], ids=["google", "samsung"])
def test_a_motion_photo_is_kept_when_its_video_is_not(tmp_path, rgb_image, samsung):
    src = tmp_path / "PXL_1.MP.jpg"
    _motion_photo(src, rgb_image, samsung=samsung)
    before = src.read_bytes()
    kept = convert_file(src, tmp_path, opts=ConvertOptions(fmt="webp", in_place=True))
    assert kept.success and src.read_bytes() == before
    assert kept.src_kept_reason == "the motion photo's video was left out"
    # What came out has no video any more, so it converts like any other photo.
    plain = tmp_path / "plain.jpg"
    rgb_image.save(plain, xmp=b'<x:xmpmeta GCamera:MotionPhoto="1"/>')
    assert convert_file(plain, tmp_path, opts=ConvertOptions(fmt="webp", in_place=True)).src_deleted


def _fake_optimizer(monkeypatch):
    """Rewrite a JPEG the way real tools do: same pixels, a bit smaller, nothing behind them."""
    def run(command, *, timeout, cwd):
        from types import SimpleNamespace
        path = Path(cwd) / command[-1]
        data = path.read_bytes()
        kept, tables = [], b""
        for marker, start, end in imgconverter._jpeg_segments(data):
            if marker == 0xC4:
                tables += data[start + 4:end]
                continue
            if marker == 0xDA:  # one segment for all code tables saves their headers
                kept.append(b"\xff\xc4" + struct.pack(">H", len(tables) + 2) + tables)
            # jpegoptim leaves out the index of the extra pictures (APP2) as well.
            if marker not in (0xE2, 0xFE):
                kept.append(data[start:end])
        path.write_bytes(data[:2] + b"".join(kept))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(imgconverter, "JPEGOPTIM_PATH", "jpegoptim")
    monkeypatch.setattr(imgconverter, "_run_tool", run)


@pytest.fixture(params=["stand-in", "jpegoptim", "jpegtran"])
def optimizer(request, monkeypatch):
    if request.param == "stand-in":
        _fake_optimizer(monkeypatch)
        return
    if not getattr(imgconverter, f"{request.param.upper()}_PATH"):
        pytest.skip(f"{request.param} isn't installed")
    if request.param == "jpegtran":
        monkeypatch.setattr(imgconverter, "JPEGOPTIM_PATH", None)


@pytest.mark.parametrize("samsung", [False, True], ids=["google", "samsung"])
def test_recompress_keeps_a_motion_photo_whole(tmp_path, rgb_image, optimizer, samsung):
    src = tmp_path / "PXL_1.MP.jpg"
    video = _motion_photo(src, rgb_image, samsung=samsung)
    size = src.stat().st_size
    result = convert_file(src, tmp_path, opts=ConvertOptions(
        fmt="jpeg", in_place=True, recompress_lossless=True))
    assert result.success, result.error
    assert result.src_replaced and result.dst == src
    assert src.read_bytes().endswith(video) and src.stat().st_size != size


def test_recompress_keeps_every_picture_of_an_mpo(tmp_path, rgb_image, optimizer):
    src = tmp_path / "stereo.jpg"
    second = rgb_image.rotate(180)
    rgb_image.save(src, "MPO", save_all=True, append_images=[second], quality=90)
    with Image.open(src) as image:
        before = []
        for number in range(2):
            image.seek(number)
            before.append(image.convert("RGB").tobytes())
    result = convert_file(src, tmp_path, opts=ConvertOptions(
        fmt="jpeg", in_place=True, recompress_lossless=True))
    assert result.success, result.error
    assert result.src_replaced
    with Image.open(src) as image:
        assert image.n_frames == 2
        after = []
        for number in range(2):
            image.seek(number)
            after.append(image.convert("RGB").tobytes())
        first = image.mpinfo[0xB002][0]
    assert after == before
    data = src.read_bytes()
    assert first["Size"] == next(
        end for marker, _start, end in imgconverter._jpeg_segments(data) if marker == 0xD9)


def test_recompress_with_stripping_keeps_a_motion_photo_source(tmp_path, rgb_image, optimizer):
    src = tmp_path / "PXL_1.MP.jpg"
    _motion_photo(src, rgb_image)
    before = src.read_bytes()
    result = convert_file(src, tmp_path, opts=ConvertOptions(
        fmt="jpeg", in_place=True, recompress_lossless=True, strip_fields=frozenset({"gps"})))
    assert result.success, result.error
    assert src.read_bytes() == before and result.dst != src
    assert b"ftyp" not in result.dst.read_bytes()


def test_an_edit_saved_while_the_original_is_recycled_survives(tmp_path, monkeypatch, rgb_image):
    """Editors save to a new file and move it over the old one."""
    src = tmp_path / "photo.jpg"
    rgb_image.save(src, quality=90)
    edited = rgb_image.rotate(180)
    real, moved = imgconverter._move_to_trash, []

    def recycle(path):
        answer = real(path)
        draft = tmp_path / "draft.tmp"
        edited.save(draft, "JPEG", quality=90)
        os.replace(draft, src)
        moved.append(answer[1])
        return answer

    monkeypatch.setattr(imgconverter, "_move_to_trash", recycle)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True, sepia=True))
    assert result.success, result.error
    assert result.src_kept_reason == imgconverter.SOURCE_CHANGED
    assert result.dst == tmp_path / "photo_1.jpg"
    with Image.open(src) as image:
        assert image.getpixel((150, 120))[0] > 150  # the red patch, turned around
    assert len(moved) == 1 and not moved[0].exists()


def test_a_kept_source_stays_read_only(tmp_path, monkeypatch, rgb_image):
    src = tmp_path / "photo.jpg"
    rgb_image.save(src, quality=90)
    src.chmod(0o444)
    monkeypatch.setattr(imgconverter, "_move_to_trash", lambda _path: (False, None))
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True, sepia=True))
    assert result.success, result.error
    assert result.src_kept_reason and not os.access(src, os.W_OK)
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == ["photo.jpg", "photo_1.jpg"]
    src.chmod(0o644)


@pytest.mark.parametrize("name, fmt", [("photo.jpg", "jpeg"), ("photo.bmp", "jpeg")],
                         ids=["same-name", "new-name"])
def test_source_that_cannot_be_recycled_is_kept_and_reported(
        tmp_path, monkeypatch, rgb_image, name, fmt):
    src = tmp_path / name
    rgb_image.save(src)
    before = src.read_bytes()
    monkeypatch.setattr(imgconverter, "_move_to_trash", lambda _path: (False, None))
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt=fmt, in_place=True, sepia=True))
    assert result.success, result.error
    assert src.read_bytes() == before
    assert result.dst != src and result.dst.exists()
    assert not result.src_deleted and not result.src_replaced
    assert "couldn't be moved" in result.src_kept_reason


def test_source_edited_during_conversion_is_kept(tmp_path, monkeypatch, rgb_image):
    src = tmp_path / "photo.bmp"
    rgb_image.save(src)
    real = imgconverter._verify_output

    def edit_then_verify(path, expected):
        with src.open("ab") as fp:
            fp.write(b"edited")
        return real(path, expected)

    monkeypatch.setattr(imgconverter, "_verify_output", edit_then_verify)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True))
    assert result.success
    assert src.exists() and "changed during" in result.src_kept_reason


def test_truncated_encode_never_gets_a_name(tmp_path, monkeypatch, rgb_image):
    """The header alone looks fine, so the check has to decode every pixel."""
    src = tmp_path / "photo.bmp"
    rgb_image.resize((400, 300)).save(src)
    real_save = Image.Image.save

    def cut_short(self, fp, fmt=None, **kwargs):
        real_save(self, fp, fmt, **kwargs)
        data = Path(fp).read_bytes()
        Path(fp).write_bytes(data[:len(data) // 2])

    monkeypatch.setattr(Image.Image, "save", cut_short)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True))
    assert not result.success
    assert "validation failed" in result.error
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["photo.bmp"]


@pytest.mark.parametrize("in_place", [True, False], ids=["in-place", "to-folder"])
def test_recompress_never_overwrites_a_neighbor(tmp_path, monkeypatch, rgb_image, in_place):
    src = tmp_path / "a.jpeg"
    rgb_image.save(src, "JPEG", quality=95)
    neighbor = tmp_path / "a.jpg"
    neighbor.write_bytes(b"another photo")

    def optimizer(source, target, *_strip):
        target.write_bytes(source.read_bytes())
        return True, "test tool"

    monkeypatch.setattr(imgconverter, "_recompress_jpeg_lossless", optimizer)
    result = convert_file(
        src, tmp_path,
        opts=ConvertOptions(fmt="jpeg", in_place=in_place, recompress_lossless=True),
    )
    assert result.success, result.error
    assert neighbor.read_bytes() == b"another photo"
    assert result.dst == tmp_path / "a_1.jpg"
    assert src.exists() is not in_place


def test_in_place_recompress_never_settles_for_a_lossy_copy(tmp_path, monkeypatch, rgb_image):
    src = tmp_path / "a.jpg"
    rgb_image.save(src, "JPEG", quality=95)
    before = src.read_bytes()
    monkeypatch.setattr(imgconverter, "JPEGOPTIM_PATH", None)
    monkeypatch.setattr(imgconverter, "JPEGTRAN_PATH", None)
    result = convert_file(
        src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True, recompress_lossless=True),
    )
    assert result.skipped and not result.success
    assert "lossless recompress didn't run" in result.src_kept_reason
    assert src.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["a.jpg"]


def test_recompress_steps_aside_when_the_image_is_edited(tmp_path, monkeypatch, rgb_image):
    src = tmp_path / "a.jpg"
    rgb_image.save(src, "JPEG", quality=95)
    monkeypatch.setattr(
        imgconverter, "_recompress_jpeg_lossless",
        lambda *_args: pytest.fail("a resized image can't be recompressed losslessly"),
    )
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="jpeg", recompress_lossless=True, resize_mode="max_dim", resize_value=100,
    ))
    assert result.success, result.error
    assert result.dimensions_out == (100, 75)


@pytest.mark.skipif(not imgconverter.HAS_VIPS, reason="pyvips not installed")
def test_libvips_path_has_the_same_protection(tmp_path, fake_trash, rgb_image):
    opts = ConvertOptions(fmt="jpeg", in_place=True, preserve_metadata=False, backend="vips")
    for name in ("a.png", "a.bmp"):
        rgb_image.save(tmp_path / name)
    results = [convert_file(tmp_path / name, tmp_path, opts=opts) for name in ("a.png", "a.bmp")]
    assert [r.dst.name for r in results] == ["a.jpg", "a_1.jpg"]
    assert all(r.src_deleted for r in results)

    scan = tmp_path / "scan.tiff"
    _three_page_tiff(scan)
    kept = convert_file(scan, tmp_path, opts=opts)
    assert kept.success and scan.exists()
    assert kept.src_kept_reason == "1 of 3 frames written"


@pytest.mark.skipif(not imgconverter.HAS_VIPS, reason="pyvips not installed")
def test_libvips_refuses_a_cut_off_source(tmp_path, rgb_image):
    opts = ConvertOptions(fmt="png", in_place=True, preserve_metadata=False, backend="vips")
    src = tmp_path / "photo.jpg"
    rgb_image.resize((800, 600)).save(src, quality=95)
    data = src.read_bytes()
    src.write_bytes(data[:len(data) // 2])
    result = convert_file(src, tmp_path, opts=opts)
    assert not result.success
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["photo.jpg"]


@pytest.mark.skipif(not imgconverter.HAS_VIPS, reason="pyvips not installed")
def test_libvips_refuses_a_cut_off_tiff(tmp_path, rgb_image):
    opts = ConvertOptions(fmt="png", in_place=True, preserve_metadata=False, backend="vips")
    src = tmp_path / "scan.tif"
    rgb_image.resize((800, 600)).save(src)
    data = src.read_bytes()
    whole = convert_file(src, tmp_path, opts=opts)
    assert whole.success and whole.src_deleted, whole.error
    whole.dst.unlink()
    # The directory sits in front of the pixels, so the file still opens.
    src.write_bytes(data[:len(data) // 2])
    result = convert_file(src, tmp_path, opts=opts)
    assert not result.success and "truncated" in result.error
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == ["scan.tif"]


@pytest.mark.skipif(not imgconverter.HAS_VIPS, reason="pyvips not installed")
def test_libvips_turns_large_photos_and_lets_go_of_the_source(tmp_path, rgb_image):
    opts = ConvertOptions(fmt="png", in_place=True, preserve_metadata=False, backend="vips")
    exif = Image.Exif()
    exif[0x0112] = 6
    for name in ("photo.jpg", "photo.webp"):
        src = tmp_path / name
        rgb_image.resize((2000, 1500)).save(src, exif=exif)
        result = convert_file(src, tmp_path, opts=opts)
        assert result.success, result.error
        assert result.dimensions_out == (1500, 2000)
        assert result.src_deleted, result.src_kept_reason


def test_companion_files_never_overwrite_existing_ones(tmp_path, rgb_image):
    src = tmp_path / "photo.bmp"
    rgb_image.save(src)
    (tmp_path / "photo.mov").write_bytes(b"live photo")
    (tmp_path / "photo.xmp").write_bytes(b'<x:xmpmeta xmlns:x="adobe:ns:meta/"></x:xmpmeta>')
    out = tmp_path / "out"
    out.mkdir()
    (out / "photo.mov").write_bytes(b"another video")
    (out / "photo.png.xmp").write_bytes(b"edits made elsewhere")
    result = convert_file(src, out, opts=ConvertOptions(fmt="png", emit_xmp_sidecar=True))
    assert result.success, result.error
    assert (out / "photo.mov").read_bytes() == b"another video"
    assert (out / "photo.png.xmp").read_bytes() == b"edits made elsewhere"
    assert sum("already exists" in w for w in result.warnings) == 2


def test_unfinished_files_are_never_scanned(tmp_path, rgb_image):
    temp = imgconverter._new_temp_output(tmp_path, ".jpg")
    rgb_image.save(temp, "JPEG")
    rgb_image.save(tmp_path / "real.jpg")
    page = imgconverter._new_temp_folder(tmp_path) / "1.jpg"
    rgb_image.save(page)
    assert imgconverter._is_temp_output(page)
    assert [p.name for p in imgconverter.scan_directory(tmp_path).files] == ["real.jpg"]


def test_cli_lists_the_originals_it_kept(tmp_path, capsys):
    _three_page_tiff(tmp_path / "scan.tiff")
    args = _build_parser().parse_args([
        "--input", str(tmp_path / "scan.tiff"), "--format", "png", "--in-place",
        "--report", str(tmp_path / "report.json"),
    ])
    with pytest.raises(SystemExit) as stop:
        _run_cli(args)
    assert stop.value.code == 0
    printed = capsys.readouterr().out
    assert "Originals: 1 kept" in printed
    assert "scan.tiff: 1 of 3 frames written" in printed
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["files"][0]["src_kept_reason"] == "1 of 3 frames written"


def test_real_recycle_bin_round_trip(tmp_path, monkeypatch):
    """One file goes through the system's own Recycle Bin and straight back."""
    monkeypatch.undo()
    src = tmp_path / "imgconverter-self-test.txt"
    src.write_text("restore me", encoding="utf-8")
    moved, trashed = imgconverter._move_to_trash(src)
    if not moved:
        pytest.skip("this system has no usable Recycle Bin")
    assert not src.exists()
    assert imgconverter._restore_from_trash(trashed, src)
    assert src.read_text(encoding="utf-8") == "restore me"
    assert not trashed.exists()


# What other programs do at a bad moment

@pytest.mark.skipif(os.name != "nt", reason="only Windows makes us wait for a lock")
def test_an_edit_saved_while_we_wait_for_a_lock_survives(tmp_path, monkeypatch, rgb_image):
    """The other program has the photo open, saves it, and only then lets go."""
    src = tmp_path / "photo.jpg"
    rgb_image.save(src, quality=90)
    draft = tmp_path / "draft.tmp"
    rgb_image.rotate(180).save(draft, "JPEG", quality=90)
    edited, real = draft.read_bytes(), os.replace

    def replace(old, new):
        if Path(new) == src and draft.exists():
            real(draft, src)
            raise PermissionError(13, "in use", str(new), 32)
        real(old, new)

    monkeypatch.setattr(os, "replace", replace)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="jpeg", in_place=True, sepia=True))
    assert result.success, result.error
    assert src.read_bytes() == edited
    assert result.src_kept_reason == imgconverter.SOURCE_CHANGED
    assert result.dst == tmp_path / "photo_1.jpg"


def test_an_edit_saved_right_before_the_original_is_recycled_comes_back(
        tmp_path, monkeypatch, rgb_image):
    src = tmp_path / "photo.jpg"
    rgb_image.save(src, quality=90)
    real = imgconverter._move_to_trash
    edited = b"\xff\xd8 saved in the last moment"

    def recycle(path):
        path.write_bytes(edited)
        return real(path)

    monkeypatch.setattr(imgconverter, "_move_to_trash", recycle)
    result = convert_file(src, tmp_path, opts=ConvertOptions(fmt="webp", in_place=True))
    assert result.success, result.error
    assert src.read_bytes() == edited
    assert not result.src_deleted and result.src_kept_reason == imgconverter.SOURCE_CHANGED


# Lossless recompress

def test_recompress_handles_a_jpeg_without_an_end_marker(tmp_path, rgb_image, optimizer):
    src = tmp_path / "photo.jpg"
    rgb_image.save(src, quality=90)
    with Image.open(src) as image:
        before = image.convert("RGB").tobytes()
    assert src.read_bytes()[-2:] == b"\xff\xd9"
    src.write_bytes(src.read_bytes()[:-2] + bytes(16))
    result = convert_file(src, tmp_path, opts=ConvertOptions(
        fmt="jpeg", in_place=True, recompress_lossless=True))
    if imgconverter.JPEGOPTIM_PATH:
        assert result.success, result.error
        assert result.src_replaced
    else:  # jpegtran gives up on padding, so the photo has to stay as it is
        assert result.skipped and result.src_kept_reason
    with Image.open(src) as image:
        assert image.convert("RGB").tobytes() == before


def test_recompress_leaves_a_photo_alone_that_cannot_get_smaller(tmp_path, monkeypatch, rgb_image):
    from types import SimpleNamespace
    src = tmp_path / "photo.jpg"
    rgb_image.save(src, quality=90)
    before = src.stat()
    monkeypatch.setattr(imgconverter, "JPEGOPTIM_PATH", "jpegoptim")
    monkeypatch.setattr(imgconverter, "_run_tool", lambda *args, **more: SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    options = ConvertOptions(fmt="jpeg", in_place=True, recompress_lossless=True)
    result = convert_file(src, tmp_path, opts=options)
    assert result.skipped and not result.success and not result.src_replaced
    assert src.stat().st_mtime_ns == before.st_mtime_ns
    assert [path.name for path in tmp_path.glob("*.jpg*")] == ["photo.jpg"]
    # Into another folder, a copy is still what was asked for.
    assert convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="jpeg", recompress_lossless=True)).success


# HDR layers

@pytest.mark.parametrize("mark", [
    b'<x:xmpmeta xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/"/>',
    b'<x:xmpmeta xmlns:HDRGainMap="http://ns.apple.com/HDRGainMap/1.0/"/>',
], ids=["google", "apple"])
def test_a_lost_hdr_layer_is_reported(tmp_path, rgb_image, optimizer, mark):
    src = tmp_path / "hdr.jpg"
    layer = Image.new("RGB", (75, 50), "gray")
    layer.encoderinfo = {"xmp": mark}
    rgb_image.save(src, "MPO", save_all=True, append_images=[layer], quality=90)

    def says_so(result):
        assert result.success, result.error
        return any("HDR layer was left out" in warning for warning in result.warnings)

    assert says_so(convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="webp")))
    assert not says_so(convert_file(src, tmp_path / "same", opts=ConvertOptions(
        fmt="jpeg", recompress_lossless=True)))
    plain = tmp_path / "plain.jpg"
    rgb_image.save(plain, quality=90)
    assert not says_so(convert_file(plain, tmp_path / "out", opts=ConvertOptions(fmt="webp")))


def test_gain_maps_can_be_dropped(tmp_path, rgb_image):
    from PIL import ImageChops
    src = tmp_path / "hdr.jpg"
    layer = Image.new("RGB", (75, 50), "gray")
    layer.encoderinfo = {"xmp": b'<x:xmpmeta xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/"/>'}
    rgb_image.save(src, "MPO", save_all=True, append_images=[layer], quality=95)

    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jpeg", drop_gain_maps=True))
    assert result.success and not result.skipped, (result.error, result.warnings)
    assert not any("HDR layer" in warning for warning in result.warnings), result.warnings
    data = result.dst.read_bytes()
    assert data.count(b"\xff\xd8\xff") == 1 and b"hdrgm" not in data  # one picture, no gain map XMP
    with Image.open(result.dst) as out, Image.open(src) as base:
        difference = ImageChops.difference(out.convert("RGB"), base.convert("RGB"))
        assert max(sum(band) / len(band) for band in zip(*difference.getdata())) < 3


@pytest.mark.skipif(not imgconverter.UHDR_READY, reason="needs libvips 8.18 with Ultra HDR")
def test_an_ultra_hdr_jpeg_keeps_its_gain_map_when_resized(tmp_path, monkeypatch):
    pyvips = imgconverter.pyvips
    ramp = pyvips.Image.xyz(512, 256)[0].cast("float") / 128.0  # up to 4x SDR white
    src = tmp_path / "ultra.jpg"
    ramp.bandjoin([ramp * 0.8, ramp * 0.6]).copy(interpretation="scrgb").uhdrsave(str(src))
    peak = pyvips.Image.new_from_file(str(src)).uhdr2scRGB().max()

    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="jpeg", resize_mode="scale", resize_value=50))
    assert result.success, result.error
    assert not any("HDR layer" in warning for warning in result.warnings), result.warnings
    out = pyvips.Image.new_from_file(str(result.dst))
    assert (out.width, out.height) == (256, 128)
    assert out.get_typeof("gainmap-data")
    assert out.uhdr2scRGB().max() == pytest.approx(peak, rel=0.15)
    # Both the ISO 21496-1 block and the older hdrgm XMP, with an MPF index that still adds up.
    data = result.dst.read_bytes()
    with Image.open(result.dst) as picture:  # Pillow opens Ultra HDR as a plain JPEG
        gain_entry = picture._getmp()[0xB002][1]
        start = gain_entry["DataOffset"] + picture.info["mpoffset"]
    gain_map = data[start:start + gain_entry["Size"]]
    assert gain_map[:2] == b"\xff\xd8" and gain_map[-2:] == b"\xff\xd9"
    assert b"urn:iso:std:iso:ts:21496:-1\0" in gain_map
    boost = pyvips.Image.new_from_file(str(src)).get("gainmap-max-content-boost")[0]
    assert f'hdrgm:GainMapMax="{math.log2(boost):.6g}"'.encode() in gain_map
    assert f'Item:Semantic="GainMap" Item:Mime="image/jpeg" Item:Length="{gain_entry["Size"]}"'.encode() in data

    # A camera that stores the photo sideways: the gain map turns with it.
    turned = tmp_path / "turned.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6
    sideways = pyvips.Image.new_from_file(str(src))
    sideways.set_type(pyvips.GValue.blob_type, "exif-data", exif.tobytes())
    sideways.jpegsave(str(turned))
    result = convert_file(turned, tmp_path / "turned-out", opts=ConvertOptions(
        fmt="jpeg", jpeg_quality=80, resize_mode="max_dim", resize_value=512))
    assert result.success, result.error
    out = pyvips.Image.new_from_file(str(result.dst))
    assert (out.width, out.height) == (256, 512)
    hdr = out.uhdr2scRGB()
    assert hdr.max() == pytest.approx(peak, rel=0.15)
    # The ramp's bright end was on the right, so it's at the bottom now.
    assert hdr.crop(0, 448, 256, 64).max() > 2 * hdr.crop(0, 0, 256, 128).max()

    monkeypatch.setattr(imgconverter, "UHDR_READY", False)
    result = convert_file(src, tmp_path / "plain", opts=ConvertOptions(
        fmt="jpeg", resize_mode="scale", resize_value=50))
    assert any("HDR layer was left out" in w and "pyvips" in w for w in result.warnings), result.warnings


@pytest.mark.skipif(not imgconverter.UHDR_READY, reason="needs libvips 8.18 with Ultra HDR")
def test_an_iphone_hdr_photo_becomes_an_ultra_hdr_jpeg(tmp_path):
    pyvips = imgconverter.pyvips
    src = Path(__file__).parent / "data" / "iphone13pro-hdr.heic"
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="jpeg", resize_mode="max_dim", resize_value=1024))
    assert result.success, result.error
    assert not any("HDR layer" in w for w in result.warnings), result.warnings
    assert not list((tmp_path / "out").glob("*.gainmap.heic"))
    out = pyvips.Image.new_from_file(str(result.dst))
    assert (out.width, out.height) == (767, 1024)
    assert out.get_typeof("icc-profile-data")  # still Display P3, so SDR colors match

    # Apple's documented headroom for this photo's maker note (tag 33 = 48400/65123 < 1,
    # tag 48 = 3344/542911 <= 0.01) is 2 ** (1.8 - 20 * tag48).
    headroom = 2 ** (1.8 - 20 * 3344 / 542911)
    assert out.get("gainmap-max-content-boost")[0] == pytest.approx(headroom, rel=0.001)
    # Each stored value g brightens by 1 + (headroom - 1) * srgb_to_linear(g) on an iPhone.
    # The Ultra HDR map must ask for the same boost: headroom ** (value / 255).
    heif = pillow_heif.open_heif(str(src))
    apple = heif.get_aux_image(heif.info["aux"]["urn:com:apple:photo:2020:aux:hdrgainmap"][0]).to_pillow()
    with Image.open(io.BytesIO(out.get("gainmap-data"))) as stored:
        ours = stored.convert("L")
    apple = apple.convert("L").resize(ours.size, Image.Resampling.BOX)
    checked = 0
    for x, y in ((ours.width * i // 9, ours.height * j // 9) for i in range(1, 9) for j in range(1, 9)):
        g = apple.getpixel((x, y)) / 255
        linear = g / 12.92 if g <= 0.04045 else ((g + 0.055) / 1.055) ** 2.4
        expected = 1 + (headroom - 1) * linear
        assert headroom ** (ours.getpixel((x, y)) / 255) == pytest.approx(expected, rel=0.08, abs=0.05)
        checked += expected > 1.2
    assert checked >= 3  # some sampled points really are brightened
    assert 1.5 < out.uhdr2scRGB().max() <= headroom * 1.1


def test_an_iphone_hdr_layer_is_found(tmp_path):
    photo = Image.new("RGB", (8, 8))
    assert not imgconverter._has_hdr_layer(photo, tmp_path / "x.heic")
    photo.info["aux"] = {"urn:com:apple:photo:2020:aux:hdrgainmap": [51]}
    assert imgconverter._has_hdr_layer(photo, tmp_path / "x.heic")
