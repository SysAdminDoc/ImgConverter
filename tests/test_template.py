"""Output filename template substitution tests."""
import os
import re

import pytest
from PIL import Image

import imgconverter
from imgconverter import ConvertOptions, _apply_output_template, convert_file
from pathlib import Path


def test_basic_token_substitution(tmp_workdir):
    src = tmp_workdir / "vacation.jpg"
    src.write_bytes(b"x")
    out = _apply_output_template(
        "{stem}_{width}x{height}.{ext}", src, tmp_workdir,
        width=1920, height=1080, fmt="jpeg", ext=".jpg", seq=7,
    )
    assert out == "vacation_1920x1080.jpg"


def test_seq_zero_padded(tmp_workdir):
    src = tmp_workdir / "x.jpg"
    src.write_bytes(b"")
    out = _apply_output_template(
        "img_{seq:####}.{ext}", src, tmp_workdir,
        width=1, height=1, fmt="jpeg", ext=".jpg", seq=42,
    )
    assert out == "img_0042.jpg"


def test_date_format_token(tmp_workdir):
    src = tmp_workdir / "x.jpg"
    src.write_bytes(b"")
    out = _apply_output_template(
        "{date:%Y}/photo.{ext}", src, tmp_workdir,
        width=1, height=1, fmt="jpeg", ext=".jpg", seq=1,
    )
    # Match YYYY/photo.jpg — exact year depends on the test machine
    assert re.match(r"\d{4}/photo\.jpg$", out), out


def test_rel_dir_token_preserves_subdirs(tmp_workdir):
    base = tmp_workdir / "scan_root"
    sub = base / "2026" / "march"
    sub.mkdir(parents=True)
    src = sub / "shot.bmp"
    src.write_bytes(b"")
    out = _apply_output_template(
        "{rel_dir}/{stem}.{ext}", src, base,
        width=1, height=1, fmt="png", ext=".png", seq=1,
    )
    assert out == "2026/march/shot.png"


def test_unknown_token_left_intact(tmp_workdir):
    src = tmp_workdir / "x.jpg"
    src.write_bytes(b"")
    out = _apply_output_template(
        "{stem}_{nonsense}.{ext}", src, tmp_workdir,
        width=1, height=1, fmt="jpeg", ext=".jpg", seq=1,
    )
    assert "{nonsense}" in out


def test_convert_file_with_template(rgb_image, tmp_workdir):
    src = tmp_workdir / "src.bmp"
    rgb_image.save(src)
    out_dir = tmp_workdir / "out"
    result = convert_file(
        src, out_dir, fmt="png",
        name_template="{stem}_{width}x{height}",
        seq=3,
    )
    assert result.success
    assert result.dst.name == "src_200x150.png"


def test_template_collision_stays_in_template_subdirectory(rgb_image, tmp_workdir):
    src = tmp_workdir / "src.bmp"
    rgb_image.save(src)
    out_dir = tmp_workdir / "out"
    existing_dir = out_dir / "nested"
    existing_dir.mkdir(parents=True)
    (existing_dir / "src.png").write_bytes(b"existing")

    result = convert_file(
        src, out_dir, fmt="png",
        name_template="nested/{stem}",
    )

    assert result.success
    assert result.dst == existing_dir / "src_1.png"
    assert result.dst.exists()


def test_template_path_traversal_blocked(rgb_image, tmp_workdir):
    """Template containing '../' must not escape the output directory."""
    src = tmp_workdir / "src.bmp"
    rgb_image.save(src)
    out_dir = tmp_workdir / "out"

    result = convert_file(
        src, out_dir, fmt="png",
        name_template="../../escape/{stem}",
    )
    assert result.success
    assert result.dst.resolve().is_relative_to(out_dir.resolve()), \
        f"output {result.dst} escaped {out_dir}"
    assert any("path escapes" in w for w in result.warnings)


def test_template_absolute_path_rejected(rgb_image, tmp_workdir):
    """Template producing an absolute path must be flattened."""
    import sys
    src = tmp_workdir / "src.bmp"
    rgb_image.save(src)
    out_dir = tmp_workdir / "out"

    abs_template = "C:/{stem}" if sys.platform == "win32" else "/etc/{stem}"
    result = convert_file(
        src, out_dir, fmt="png",
        name_template=abs_template,
    )
    assert result.success
    assert result.dst.resolve().is_relative_to(out_dir.resolve())
    assert any("absolute" in w for w in result.warnings)


def named(src, out_dir, template, **options):
    result = convert_file(src, out_dir, opts=ConvertOptions(name_template=template, **{"fmt": "png", **options}))
    assert result.success, result.error
    return result


@pytest.fixture
def photo(rgb_image, tmp_workdir):
    src = tmp_workdir / "Scan 2026.01.05.bmp"
    rgb_image.save(src)
    return src


@pytest.mark.parametrize(("template", "expected"), [
    # The part after the last dot isn't an extension.
    ("{stem}", "Scan 2026.01.05.png"),
    ("{stem}.{ext}", "Scan 2026.01.05.png"),
    ("v1.5", "v1.5.png"),
    ("{stem}.PNG", "Scan 2026.01.05.png"),
    ('a:b*c?d"e<f>g|h', "a-b-c-d-e-f-g-h.png"),
    ("{seq}:{stem}", "1-Scan 2026.01.05.png"),
    ("con", "_con.png"),
    ("Com1.old", "_Com1.old.png"),
    ("console", "console.png"),
    ("trip. /{seq}", "trip/1.png"),
    ("nul/{seq}", "_nul/1.png"),
    ("{nonsense}", "{nonsense}.png"),
])
def test_names_windows_accepts(photo, tmp_workdir, template, expected):
    out = tmp_workdir / "out"
    result = named(photo, out, template)
    assert result.dst == out / expected
    assert [p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()] == [expected]
    with Image.open(result.dst) as image:
        assert image.size == (200, 150)
    assert not any("template" in note for note in result.warnings)


def test_time_in_a_name(photo, tmp_workdir):
    """A colon used to write the picture into a hidden stream of an empty file."""
    os.utime(photo, (1767614645, 1767614645))
    result = named(photo, tmp_workdir / "out", "{date:%H:%M}")
    assert re.fullmatch(r"\d\d-\d\d\.png", result.dst.name)
    assert result.dst.stat().st_size > 100


def test_other_spellings_of_the_extension(photo, tmp_workdir):
    for template, fmt, expected in (
        ("a.jpeg", "jpeg", "a.jpg"), ("b.tif", "tiff", "b.tiff"), ("c.png", "jpeg", "c.png.jpg"),
    ):
        assert named(photo, tmp_workdir / "out", template, fmt=fmt).dst.name == expected


def test_auto_is_named_by_its_real_format(photo, tmp_workdir):
    assert named(photo, tmp_workdir / "out", "{fmt}/{stem}", fmt="auto").dst.parent.name == "jpeg"


def test_rel_dir_of_a_top_level_file(photo, tmp_workdir):
    """An empty {rel_dir} leaves a slash in front, which isn't an absolute path."""
    result = named(photo, tmp_workdir / "out", "{rel_dir}/{stem}", base_dir=tmp_workdir)
    assert result.dst == tmp_workdir / "out" / "Scan 2026.01.05.png"
    assert not any("template" in note for note in result.warnings)


def test_a_template_that_renders_empty_uses_the_source_name(photo, rgb_image, tmp_workdir):
    """{rel_dir} alone is empty for a file at the top, which used to give ".png" and ".png_1"."""
    out = tmp_workdir / "out"
    first = named(photo, out, "{rel_dir}", base_dir=tmp_workdir)
    assert first.dst == out / "Scan 2026.01.05.png"
    assert any("template" in note and "empty" in note for note in first.warnings)
    twin = tmp_workdir / "Scan 2026.01.05.tif"
    rgb_image.save(twin)
    assert named(twin, out, "{rel_dir}", base_dir=tmp_workdir).dst == out / "Scan 2026.01.05_1.png"


def test_a_name_longer_than_the_file_system_allows_is_shortened(photo, tmp_workdir):
    result = named(photo, tmp_workdir / "out", "{stem}-" + "long" * 80)
    name = result.dst.name
    assert name.startswith("Scan 2026.01.05-longlong") and name.endswith("long.png")
    assert len(name) <= 240
    assert any("template" in note and "shortened" in note for note in result.warnings)


def test_prefix_and_suffix(photo, tmp_workdir):
    for number, backend in enumerate(("pillow", "vips")):
        if backend == "vips" and not imgconverter.HAS_VIPS:
            continue
        out = tmp_workdir / str(number)
        result = convert_file(photo, out, opts=ConvertOptions(
            fmt="png", prefix="../a:", suffix="?", backend=backend, preserve_metadata=False))
        assert result.success, result.error
        assert result.dst == out / "..-a-Scan 2026.01.05-.png"


@pytest.mark.parametrize("template", ["{stem}", "{sequence}", "page", "v1.5", "{seq}", "p{seq:###}", "x.tiff"])
def test_every_page_gets_its_own_number(tmp_workdir, template):
    src = tmp_workdir / "book.tiff"
    pages = [Image.new("RGB", (40, 40), (n, 0, 0)) for n in (10, 90, 170)]
    pages[0].save(src, save_all=True, append_images=pages[1:])
    out = tmp_workdir / "out"
    result = imgconverter._convert_animated_or_sequence(
        src, out, "png", extract_frames=True, opts=ConvertOptions(fmt="png", name_template=template))
    assert result.success, result.error
    files = sorted(out.iterdir())
    assert [re.search(r"(\d+)\.png$", path.name)[1].lstrip("0") for path in files] == ["1", "2", "3"]
    reds = []
    for path in files:
        with Image.open(path) as image:
            reds.append(image.convert("RGB").getpixel((5, 5))[0])
    assert reds == [10, 90, 170]
