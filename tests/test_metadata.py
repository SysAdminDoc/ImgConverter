"""What metadata an output carries, with and without ExifTool on the machine.

Every test takes the ``exiftool`` fixture, which runs it twice: once with the
real program and once as if it weren't installed.
"""
import dataclasses
import functools
import io
import json
import os
import struct
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from PIL import Image, ImageChops, ImageCms, ImageOps

import imgconverter
from imgconverter import HAS_AVIF, HAS_JXL, ConvertOptions, convert_file

FORMATS = ["jpeg", "png", "webp", "tiff"]
FORMATS += ["avif"] if HAS_AVIF else []
FORMATS += ["jxl"] if HAS_JXL else []

SERIAL, OWNER, LENS = "SN778899", "Pat Q. Owner", "SecretLens 50mm"
XMP_SERIAL, SOFTWARE = "XSN445566", "SecretRaw 9.1"
CITY, XMP_CITY = "Smalltownville", "Hiddenburg"
CAPTION, COPYRIGHT = "Sunset over water", "Copyright 2026 Pat"
XMP = f"""<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:exif="http://ns.adobe.com/exif/1.0/"
 xmlns:tiff="http://ns.adobe.com/tiff/1.0/" xmlns:aux="http://ns.adobe.com/exif/1.0/aux/"
 xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/"
 xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/"
 xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-29/"
 xmlns:xmpDM="http://ns.adobe.com/xmp/1.0/DynamicMedia/"
 xmlns:georss="http://www.georss.org/georss"
 xmlns:dji="http://www.dji.com/drone-dji/1.0/"
 xmlns:GPano="http://ns.google.com/photos/1.0/panorama/"
 xmlns:MicrosoftPhoto="http://ns.microsoft.com/photo/1.0/"
 xmlns:exifEX="http://cipa.jp/exif/1.0/"
 xmpDM:shotLocation="{XMP_CITY}" xmpDM:cameraLabel="Secret X100" georss:point="52,13.5N"
 dji:LRFTargetLat="52,13.5N" dji:ProductName="Secret X100" Iptc4xmpExt:Sublocation="{XMP_CITY}"
 GPano:StitchingSoftware="{SOFTWARE}" MicrosoftPhoto:FlashManufacturer="SecretMake"
 exifEX:ImageEditingSoftware="{SOFTWARE}"
 exif:GPSLatitude="52,13.5N" tiff:Orientation="6" tiff:Model="Secret X100"
 aux:SerialNumber="{XMP_SERIAL}" xmp:CreatorTool="{SOFTWARE}" photoshop:City="{XMP_CITY}">
<exif:GPSLongitude>4,54.2E</exif:GPSLongitude>
<Iptc4xmpExt:LocationShown><rdf:Bag><rdf:li rdf:parseType="Resource">
<exif:GPSLatitude>52,13.5N</exif:GPSLatitude><Iptc4xmpExt:City>{XMP_CITY}</Iptc4xmpExt:City>
</rdf:li></rdf:Bag></Iptc4xmpExt:LocationShown>
<dc:rights><rdf:Alt><rdf:li xml:lang="x-default">{COPYRIGHT}</rdf:li></rdf:Alt></dc:rights>
</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>""".encode()
TAKEOUT = {
    "title": "photo.jpg", "description": "Oma's café 日本 🎉\nsecond line",
    "photoTakenTime": {"timestamp": "1718712000"},
    "geoData": {"latitude": 48.8584, "longitude": -2.2945},
}


@pytest.fixture(autouse=True)
def _no_ffprobe(monkeypatch):
    monkeypatch.setattr(imgconverter, "FFPROBE_PATH", None)


@pytest.fixture(params=["with-exiftool", "without-exiftool"])
def exiftool(request, monkeypatch) -> bool:
    if request.param == "with-exiftool":
        if not imgconverter.HAS_EXIFTOOL:
            pytest.skip("ExifTool isn't installed")
        return True
    monkeypatch.setattr(imgconverter, "HAS_EXIFTOOL", False)
    return False


@pytest.fixture
def needs_exiftool():
    if not imgconverter.HAS_EXIFTOOL:
        pytest.skip("ExifTool isn't installed")


def full_exif(orientation=6, date="2026:05:01 14:00:00") -> bytes:
    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[0x010F], exif[0x0110], exif[0x0131] = "SecretMake", "Secret X100", SOFTWARE
    exif[0x8298], exif[0x010E] = COPYRIGHT, CAPTION
    details = exif.get_ifd(0x8769)
    if date:
        details[0x9003] = date
    details[0xA430], details[0xA431], details[0xA434] = OWNER, SERIAL, LENS
    details[0x927C] = b"SECRETNOTE\0" + SERIAL.encode()
    details[0xA439], details[0xA43B] = "Secret X100 fw", SOFTWARE
    details[0xA005] = {1: "R98", 2: b"0100"}
    exif[0xC7A1] = "Secret X100"
    exif[0x8769] = details
    exif[0x8825] = {1: "N", 2: (52.0, 13.0, 30.0), 3: "E", 4: (4.0, 54.0, 12.0)}
    return exif.tobytes()


def iptc_record(number: int, text: str) -> bytes:
    return b"\x1c\x02" + bytes([number]) + struct.pack(">H", len(text)) + text.encode()


def photoshop_resource(number: int, data: bytes, name: bytes = b"") -> bytes:
    name = bytes([len(name)]) + name
    name += b"\0" * (len(name) % 2)
    return (b"8BIM" + struct.pack(">H", number) + name + struct.pack(">I", len(data)) + data
            + b"\0" * (len(data) % 2))


def iptc_block() -> bytes:
    """A Photoshop segment with a caption, a city, a program and a preview."""
    records = b"".join(iptc_record(number, text) for number, text in (
        (120, CAPTION), (90, CITY), (65, SOFTWARE), (116, COPYRIGHT)))
    return (b"Photoshop 3.0\0" + photoshop_resource(0x040C, b"preview of " + CITY.encode() + SERIAL.encode())
            + photoshop_resource(0x0404, records, b"odd"))


def picture(size=(120, 80)) -> Image.Image:
    return Image.linear_gradient("L").resize(size).convert("RGB")


def build_jpeg(path, *, profile=None, orientation=6, date="2026:05:01 14:00:00"):
    buffer = io.BytesIO()
    picture().save(
        buffer, "JPEG", quality=92, exif=full_exif(orientation, date), xmp=XMP,
        comment=f"taken by {OWNER}", icc_profile=profile or srgb_profile(),
    )
    block = iptc_block()
    segment = b"\xff\xed" + struct.pack(">H", len(block) + 2) + block
    data = buffer.getvalue()
    # After the first segment, the way cameras and Photoshop place it.
    first = 2 + 2 + struct.unpack_from(">H", data, 4)[0]
    path.write_bytes(data[:first] + segment + data[first:])
    return path


@functools.cache  # the header holds the time it was made
def srgb_profile() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def linear_profile() -> bytes:
    """Linear light, but still named "sRGB built-in" as many real ones are."""
    data = bytearray(srgb_profile())
    curve = data.index(b"para")
    assert struct.unpack_from(">H", data, curve + 8)[0] == 3
    # Y = (aX + b)^g from d on, and cX below it.
    struct.pack_into(">5i", data, curve + 12, 65536, 65536, 0, 65536, 0)
    return bytes(data)


def wide_profile() -> bytes:
    """Display P3 primaries in a copy of the sRGB profile."""
    data = bytearray(srgb_profile())
    data[:] = bytes(data).replace("sRGB built-in".encode("utf-16-be"), "P3 test space".encode("utf-16-be"))
    primaries = {
        b"rXYZ": (0.51512, 0.24120, -0.00105), b"gXYZ": (0.29198, 0.69225, 0.04189),
        b"bXYZ": (0.15710, 0.06657, 0.78407),
    }
    for index in range(struct.unpack_from(">I", data, 128)[0]):
        name, offset, _size = struct.unpack_from(">4sII", data, 132 + 12 * index)
        if name in primaries:
            struct.pack_into(">3i", data, offset + 8, *(round(v * 65536) for v in primaries[name]))
    return bytes(data)


def read_tags(paths) -> dict:
    """All tags ExifTool finds, by file name. Runs outside the code under test."""
    lines = ["-charset", "filename=UTF8", "-j", "-a", "-G1", "-struct", "-ee", "-n", *map(str, paths)]
    done = subprocess.run(
        [imgconverter.EXIFTOOL_PATH, "-@", "-"], input="\n".join(lines).encode() + b"\n",
        capture_output=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    entries = json.loads(done.stdout.decode("utf-8"))
    return {entry["SourceFile"].replace("\\", "/").rsplit("/", 1)[-1]: entry for entry in entries}


def option_values(strip: str) -> dict:
    if strip == "all":
        return {"preserve_metadata": False}
    return {"strip_fields": frozenset(strip.split("+"))}


LOCATION_TEXT = (CITY, XMP_CITY, "52,13.5N", "4,54.2E")
DEVICE_TEXT = (SERIAL, XMP_SERIAL, OWNER, LENS, SOFTWARE, "SecretMake", "Secret X100", "SECRETNOTE")


def leftovers(path, strip: str) -> list[str]:
    """Look for stripped values in the raw file, whatever tag they might sit in."""
    data = path.read_bytes()
    texts = {
        "gps": LOCATION_TEXT, "device": DEVICE_TEXT,
        "gps+device": LOCATION_TEXT + DEVICE_TEXT,
        "all": LOCATION_TEXT + DEVICE_TEXT + (CAPTION, COPYRIGHT),
    }[strip]
    if strip == "device":
        texts = tuple(text for text in texts if text != OWNER)  # the comment stays
    if strip == "gps+device":
        texts = tuple(text for text in texts if text != OWNER)
    found = [text for text in texts if text.encode() in data]
    with Image.open(path) as image:
        exif = image.getexif()
        if "gps" in strip or strip == "all":
            found += ["GPS block"] if 0x8825 in exif else []
        details = exif.get_ifd(0x8769)
        if "device" in strip or strip == "all":
            found += [hex(tag) for tag in imgconverter.DEVICE_EXIF_TAGS if tag in exif or tag in details]
    return found


@pytest.mark.parametrize("strip", ["all", "gps", "device", "gps+device"])
def test_stripped_metadata_is_gone_in_every_format(tmp_path, exiftool, strip):
    src = build_jpeg(tmp_path / "photo.jpg")
    (tmp_path / "photo.jpg.json").write_text(json.dumps(TAKEOUT), encoding="utf-8")
    (tmp_path / "photo.mov").write_bytes(b"video with " + CITY.encode())
    out = tmp_path / "out"
    outputs = []
    for fmt in FORMATS:
        result = convert_file(src, out / fmt, opts=ConvertOptions(
            fmt=fmt, emit_xmp_sidecar=True, dpi=(300, 300), **option_values(strip),
        ))
        assert result.success, result.error
        outputs.append(result.dst.replace(out / f"{fmt}-photo{result.dst.suffix}"))
        assert not (out / fmt / "photo.mov").exists()
        sidecar = out / fmt / f"photo{result.dst.suffix}.xmp"
        if strip == "all":
            assert not sidecar.exists()
        else:
            text = sidecar.read_bytes().decode()
            assert COPYRIGHT in text
            assert not [value for value in (LOCATION_TEXT if "gps" in strip else ()) if value in text]
            assert not [value for value in (DEVICE_TEXT if "device" in strip else ()) if value in text]
    assert {path.name: leftovers(path, strip) for path in outputs} == {
        path.name: [] for path in outputs
    }
    if not exiftool:
        return
    unwanted = {
        "gps": ("GPS", "Latitude", "Longitude", ":City"),
        "device": ("Make", "Model", "Serial", "Lens", "Owner", "MakerNote", "CreatorTool"),
    }
    unwanted["gps+device"] = unwanted["gps"] + unwanted["device"]
    unwanted["all"] = unwanted["gps+device"] + ("XMP", "IPTC", "Comment", "Description", "Copyright")
    for name, tags in read_tags(outputs).items():
        # The ICC header names the screen type its profile is for, not the camera.
        bad = [tag for tag in tags if not tag.startswith("ICC-header:")
               and any(word in tag for word in unwanted[strip])]
        assert not bad, (name, bad)
        if strip == "gps":
            assert tags["IFD0:Make"] == "SecretMake" and tags["ExifIFD:SerialNumber"] == SERIAL, name


@pytest.mark.parametrize("strip", ["all", "gps"])
@pytest.mark.parametrize("kind", ["PNG", "WEBP", "TIFF", "HEIF"])
def test_stripping_works_for_every_kind_of_source(tmp_path, exiftool, kind, strip):
    suffix = {"PNG": ".png", "WEBP": ".webp", "TIFF": ".tif", "HEIF": ".heic"}[kind]
    src = tmp_path / f"photo{suffix}"
    arguments = {"exif": full_exif(1)}
    if kind == "PNG":
        from PIL.PngImagePlugin import PngInfo
        text = PngInfo()
        text.add_itxt("XML:com.adobe.xmp", XMP.decode())
        arguments["pnginfo"] = text
    else:
        arguments["xmp"] = XMP
    picture().save(src, kind, **arguments)
    for fmt in ("jpeg", "png", "jxl" if HAS_JXL else "webp"):
        result = convert_file(src, tmp_path / fmt, opts=ConvertOptions(
            fmt=fmt, resize_mode="scale", resize_value=50, **option_values(strip)))
        assert result.success, result.error
        assert leftovers(result.dst, strip) == [], fmt


@pytest.mark.parametrize("strip", ["all", "gps", "device"])
def test_animation_frames_and_pages_are_stripped(tmp_path, exiftool, strip):
    src = tmp_path / "loop.webp"
    frames = [picture().rotate(angle) for angle in (0, 90)]
    frames[0].save(src, save_all=True, append_images=frames[1:], duration=50, exif=full_exif(1), xmp=XMP)
    options = option_values(strip)
    whole = imgconverter._convert_animated_or_sequence(
        src, tmp_path / "whole", "png", False, opts=ConvertOptions(fmt="png", **options))
    pages = imgconverter._convert_animated_or_sequence(
        src, tmp_path / "pages", "jpeg", True, opts=ConvertOptions(fmt="jpeg", **options))
    assert whole.success and pages.success, (whole.error, pages.error)
    for path in [whole.dst, *(tmp_path / "pages").glob("*.jpg")]:
        assert leftovers(path, strip) == [], path.name


def test_gps_strip_keeps_everything_else(tmp_path, exiftool):
    src = build_jpeg(tmp_path / "photo.jpg", profile=wide_profile())
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="jpeg", strip_fields=frozenset({"gps"})))
    assert result.success, result.error
    with Image.open(result.dst) as image:
        assert image.info["icc_profile"] == wide_profile()
        exif = image.getexif()
        assert exif[0x8298] == COPYRIGHT and exif[0x010F] == "SecretMake"
        assert COPYRIGHT.encode() in image.info["xmp"]


def test_jpegli_writes_the_jpeg_and_keeps_the_metadata(tmp_path, monkeypatch, exiftool):
    if imgconverter._jpegli_encoder() is None:
        pytest.skip("imagecodecs isn't installed")
    src = build_jpeg(tmp_path / "photo.jpg", profile=wide_profile())
    # Dropping GPS makes JPEG to JPEG re-encode instead of skipping the file.
    gps = frozenset({"gps"})
    pillow = convert_file(src, tmp_path / "pillow", opts=ConvertOptions(fmt="jpeg", strip_fields=gps))
    jpegli = convert_file(src, tmp_path / "jpegli", opts=ConvertOptions(
        fmt="jpeg", strip_fields=gps, jpegli=True, dpi=(300, 300)))
    assert pillow.success and jpegli.success, (pillow.error, jpegli.error)
    assert jpegli.dst.read_bytes() != pillow.dst.read_bytes()
    with Image.open(jpegli.dst) as image, Image.open(pillow.dst) as reference:
        assert image.size == reference.size
        assert image.info["icc_profile"] == wide_profile()
        assert image.info["dpi"] == (300, 300)
        exif = image.getexif()
        assert exif[0x8298] == COPYRIGHT and exif[0x010F] == "SecretMake"
        assert COPYRIGHT.encode() in image.info["xmp"]
        diff = ImageChops.difference(image.convert("RGB"), reference.convert("RGB"))
        assert max(high for _low, high in diff.getextrema()) < 24

    monkeypatch.setattr(imgconverter, "_jpegli_encoder", lambda: None)
    fallback = convert_file(src, tmp_path / "fallback", opts=ConvertOptions(fmt="jpeg", strip_fields=gps, jpegli=True))
    assert fallback.success, fallback.error
    assert any("imagecodecs" in warning for warning in fallback.warnings)


@pytest.mark.parametrize("strip", ["none", "gps", "device"])
@pytest.mark.parametrize("compression", ["none", "lzw", "deflate", "big"])
def test_tiff_output_keeps_xmp_and_camera_details(tmp_path, monkeypatch, exiftool, compression, strip):
    src = build_jpeg(tmp_path / "photo.jpg")
    if compression == "big":
        monkeypatch.setattr(imgconverter, "_requires_bigtiff", lambda _img: True)
        compression = "none"
    options = {} if strip == "none" else option_values(strip)
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="tiff", tiff_compression=compression, **options))
    assert result.success, result.error
    assert not [warning for warning in result.warnings if "couldn't" in warning]
    with Image.open(result.dst) as image:
        assert COPYRIGHT.encode() in image.info["xmp"]
        details = image.getexif().get_ifd(0x8769)
        assert details[0x9003] == "2026:05:01 14:00:00"
        assert (details.get(0xA431) == SERIAL) is (strip != "device")
        assert image.getexif().get_ifd(0xA005)[1] == "R98"
        turned = picture().rotate(-90, expand=True)
        assert image.getpixel((40, 60)) == pytest.approx(turned.getpixel((40, 60)), abs=4)


def test_a_photoshop_block_in_two_segments_is_cleaned(tmp_path):
    groups = frozenset({"gps"})
    records = b"".join(iptc_record(number, text) for number, text in (
        (120, "x" * 30000), (90, CITY), (120, "y" * 30000), (120, "z" * 30000), (116, COPYRIGHT)))
    block = photoshop_resource(0x0404, records)
    buffer = io.BytesIO()
    picture().save(buffer, "JPEG")
    data = buffer.getvalue()
    # The city sits right where the first segment ends.
    cut = block.index(CITY.encode()) + 4
    segments = b"".join(
        b"\xff\xed" + struct.pack(">H", len(part) + 16) + b"Photoshop 3.0\0" + part
        for part in (block[:cut], block[cut:cut + 60000], block[cut + 60000:]))
    cleaned = imgconverter._strip_jpeg_segments(data[:2] + segments + data[2:], groups)
    joined = b"".join(
        cleaned[start + 18:end] for marker, start, end in imgconverter._jpeg_segments(cleaned) if marker == 0xED)
    assert joined == photoshop_resource(0x0404, records.replace(iptc_record(90, CITY), b""))

    broken = data[:2] + segments[:cut // 2 + 18].replace(b"8BIM", b"8BIX") + data[2:]
    broken = bytearray(broken)
    struct.pack_into(">H", broken, 4, cut // 2 + 16)
    cleaned = imgconverter._strip_jpeg_segments(bytes(broken), groups)
    assert b"8BIX" not in cleaned and Image.open(io.BytesIO(cleaned)).size == (120, 80)


@pytest.mark.parametrize("make", ["Panasonic", "LEICA CAMERA AG", "Canon"])
def test_place_names_in_maker_notes_go_with_the_location(tmp_path, exiftool, make):
    note = b"Panasonic\0\0\0" + struct.pack("<H", 1)
    note += struct.pack("<HHII", 0x6D, 7, len(CITY) + 1, 0) + bytes(4) + CITY.encode() + b"\0"
    exif = Image.Exif()
    exif[0x010F] = make
    exif[0x8769] = {0x927C: note, 0x9003: "2026:05:01 14:00:00"}
    src = tmp_path / "photo.jpg"
    picture().save(src, exif=exif.tobytes())
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="jpeg", strip_fields=frozenset({"gps"})))
    assert result.success, result.error
    assert (CITY.encode() in result.dst.read_bytes()) is (make == "Canon")


@pytest.mark.parametrize("kind", ["GCamera", "GainMap"])
def test_outputs_do_not_claim_a_video_or_hdr_layer(tmp_path, exiftool, kind):
    claims = {
        "GCamera": b'''xmlns:GCamera="http://ns.google.com/photos/1.0/camera/"
            GCamera:MotionPhoto="1" GCamera:MotionPhotoVersion="1" GCamera:MicroVideoOffset="99"''',
        "GainMap": b'''xmlns:hdrgm="http://ns.adobe.com/hdr-gain-map/1.0/" hdrgm:Version="1.0"''',
    }[kind]
    src = tmp_path / "photo.jpg"
    picture().save(src, xmp=XMP.replace(b"exif:GPSLatitude=", claims + b" exif:GPSLatitude=", 1))
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="webp"))
    assert result.success, result.error
    with Image.open(result.dst) as image:
        xmp = image.info["xmp"]
    assert COPYRIGHT.encode() in xmp and XMP_CITY.encode() in xmp
    assert b"MotionPhoto" not in xmp and b"MicroVideo" not in xmp and b"hdrgm:Version" not in xmp


def test_a_linear_profile_is_converted_whatever_its_name(tmp_path, exiftool):
    gray = Image.linear_gradient("L").convert("RGB")
    for name, profile, expected in (("plain", srgb_profile(), 64), ("linear", linear_profile(), 137)):
        src = tmp_path / f"{name}.png"
        gray.save(src, icc_profile=profile)
        result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
            fmt="png", preserve_metadata=False))
        assert result.success, result.error
        with Image.open(result.dst) as image:
            assert "icc_profile" not in image.info
            assert image.convert("RGB").getpixel((5, 64)) == pytest.approx((expected,) * 3, abs=1), name


def test_a_profile_that_cannot_be_applied_is_reported(tmp_path, exiftool):
    src = tmp_path / "xray.png"
    Image.new("I;16", (40, 30), 20000).save(src, icc_profile=wide_profile())
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="png", preserve_metadata=False))
    assert result.success, result.error
    assert any("without converting" in warning for warning in result.warnings)


def test_unreadable_xmp_is_left_out_when_stripping(tmp_path, exiftool):
    src = tmp_path / "photo.jpg"
    picture().save(src, xmp=b"<x:xmpmeta GPSLatitude='52,13.5N'")
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="webp", strip_fields=frozenset({"gps"})))
    assert result.success, result.error
    assert b"52,13.5N" not in result.dst.read_bytes()
    assert any("XMP block couldn't be cleaned" in warning for warning in result.warnings)


@pytest.mark.parametrize("strip", ["all", "gps", "device"])
def test_lossless_recompress_strips_without_touching_pixels(tmp_path, monkeypatch, strip):
    src = build_jpeg(tmp_path / "photo.jpg", profile=wide_profile())
    # A motion photo keeps its video, location included, behind the picture.
    src.write_bytes(src.read_bytes() + b"MotionPhoto_Data" + CITY.encode())
    monkeypatch.setattr(imgconverter, "HAS_EXIFTOOL", False)
    monkeypatch.setattr(imgconverter, "JPEGOPTIM_PATH", "jpegoptim")
    monkeypatch.setattr(
        imgconverter, "_run_tool", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="jpeg", recompress_lossless=True, **option_values(strip)))
    assert result.success, result.error
    assert any("pixel-lossless" in warning for warning in result.warnings)
    assert leftovers(result.dst, strip) == []
    data = result.dst.read_bytes()
    kept = {
        "caption": iptc_record(120, CAPTION), "copyright": iptc_record(116, COPYRIGHT),
        "city": iptc_record(90, CITY), "program": iptc_record(65, SOFTWARE),
    }
    assert {name for name, record in kept.items() if record in data} == {
        "all": set(), "gps": {"caption", "copyright", "program"},
        "device": {"caption", "copyright", "city"},
    }[strip]
    with Image.open(src) as before, Image.open(result.dst) as after:
        assert before.tobytes() == after.tobytes()
        # Same stored pixels, so the rotation has to survive.
        assert after.getexif()[0x0112] == 6
        assert after.info["icc_profile"] == wide_profile()


@pytest.mark.parametrize("source", ["jpeg", "tiff", "sidecar"])
def test_outputs_are_upright_once(tmp_path, exiftool, source):
    if source == "jpeg":
        src = build_jpeg(tmp_path / "photo.jpg")
        size = (80, 120)
    elif source == "tiff":
        src, size = tmp_path / "photo.tif", (80, 120)
        picture().save(src, exif=full_exif(6))
    else:
        # The sidecar's rotation describes the RAW file it came from.
        src, size = tmp_path / "photo.bmp", (120, 80)
        picture().save(src)
        (tmp_path / "photo.xmp").write_bytes(XMP)
    outputs = []
    for fmt in FORMATS:
        result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt=fmt, dpi=(300, 300)))
        assert result.success, result.error
        with Image.open(result.dst) as image:
            if source == "jpeg" and fmt == "jxl":
                # A repacked JPEG keeps its stored pixels. The file itself says
                # which way is up, and Pillow hands that on as the one tag.
                assert any("repacked without loss" in note for note in result.warnings)
                assert image.getexif().get(0x0112) == 6
                assert ImageOps.exif_transpose(image).size == size
                continue
            assert image.size == size, fmt
            assert image.getexif().get(0x0112, 1) == 1, fmt
            assert b"tiff:Orientation" not in result.dst.read_bytes(), fmt
        outputs.append(result.dst)
    if exiftool:
        for name, tags in read_tags(outputs).items():
            rotations = {value for tag, value in tags.items() if tag.endswith(":Orientation")}
            assert rotations <= {1}, (name, rotations)


@pytest.mark.skipif(not HAS_JXL, reason="needs the JPEG XL plugin")
def test_jxl_without_exif_still_gets_tags(tmp_path, needs_exiftool):
    from PIL import PngImagePlugin
    plain, titled = tmp_path / "plain.png", tmp_path / "titled.png"
    picture().save(plain)
    text = PngImagePlugin.PngInfo()
    text.add_itxt("XML:com.adobe.xmp", (
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">'
        '<photoshop:Headline>Harbor at dawn</photoshop:Headline></rdf:Description></rdf:RDF></x:xmpmeta>'))
    picture().save(titled, pnginfo=text)
    outputs = []
    for src in (plain, titled):
        result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jxl", jpeg_quality=100))
        assert result.success, result.error
        assert not [note for note in result.warnings if "exiftool failed" in note]
        with Image.open(result.dst) as image, Image.open(src) as original:
            assert ImageChops.difference(image.convert("RGB"), original.convert("RGB")).getbbox() is None
        outputs.append(result.dst)
    assert "Harbor at dawn" in str(read_tags(outputs)["titled.jxl"])


def test_exiftool_does_not_restore_the_old_color_profile(tmp_path, needs_exiftool):
    src = build_jpeg(tmp_path / "photo.jpg", profile=wide_profile())
    for fmt in ("jpeg", "png", "tiff"):
        result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt=fmt, convert_to_srgb=True))
        assert result.success, result.error
        with Image.open(result.dst) as image:
            assert image.info["icc_profile"] != wide_profile(), fmt


def test_exiftool_copy_leaves_tiff_layout_alone(tmp_path, needs_exiftool):
    src = tmp_path / "scan.tif"
    picture().save(src, compression="jpeg", tiffinfo={0x010F: "Acme"})
    for compression in ("lzw", "deflate"):
        result = convert_file(src, tmp_path / compression, opts=ConvertOptions(
            fmt="tiff", tiff_compression=compression, resize_mode="scale", resize_value=50))
        assert result.success, result.error
        with Image.open(result.dst) as image:
            image.load()
            assert image.size == (60, 40)


def test_exiftool_keeps_maker_notes_gps_and_iptc(tmp_path, needs_exiftool):
    src = build_jpeg(tmp_path / "photo.jpg")
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jpeg", dpi=(300, 300)))
    assert result.success, result.error
    tags = read_tags([result.dst])["photo.jpg"]
    assert tags["IFD0:XResolution"] == 300
    assert tags["GPS:GPSLatitude"] == pytest.approx(52.225)
    assert tags["IPTC:City"] == CITY and tags["IPTC:Caption-Abstract"] == CAPTION
    with Image.open(result.dst) as image:
        assert image.getexif().get_ifd(0x8769)[0x927C].startswith(b"SECRETNOTE")


@pytest.mark.parametrize("name", ["фото 日本.jpg", "100%free.jpg", "50%.jpg", "[1] a,b.jpg"])
def test_exiftool_copy_reads_any_file_name(tmp_path, needs_exiftool, name):
    folder = tmp_path / "café 100%done"
    folder.mkdir()
    src = build_jpeg(folder / name)
    result = convert_file(src, folder / "out", opts=ConvertOptions(fmt="jpeg", dpi=(300, 300)))
    assert result.success, result.error
    assert not any("exiftool" in warning.lower() for warning in result.warnings), result.warnings
    assert read_tags([result.dst])[result.dst.name]["IPTC:City"] == CITY


def test_output_is_restored_when_exiftool_breaks_it(tmp_path, monkeypatch):
    src = build_jpeg(tmp_path / "photo.jpg")

    def broken_copy(_src, dst, *_args, **_kwargs):
        dst.rename(dst.with_name(dst.name + "_original"))
        dst.write_bytes(b"\xff\xd8 not a picture")
        return True, "metadata copied"

    monkeypatch.setattr(imgconverter, "HAS_EXIFTOOL", True)
    monkeypatch.setattr(imgconverter, "_run_exiftool_copy", broken_copy)
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jpeg", dpi=(300, 300)))
    assert result.success, result.error
    with Image.open(result.dst) as image:
        image.load()
    assert any("changes were undone" in warning for warning in result.warnings)
    assert [path.name for path in (tmp_path / "out").iterdir()] == ["photo.jpg"]


def test_takeout_keeps_the_camera_time_and_fills_a_missing_one(tmp_path, needs_exiftool):
    kept = build_jpeg(tmp_path / "kept.jpg")
    missing = build_jpeg(tmp_path / "missing.jpg", date=None)
    outputs = []
    for src in (kept, missing):
        src.with_name(src.name + ".json").write_text(json.dumps(TAKEOUT), encoding="utf-8")
        result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jpeg", dpi=(300, 300)))
        assert result.success, result.error
        outputs.append(result.dst)
    tags = read_tags(outputs)
    assert tags["kept.jpg"]["ExifIFD:DateTimeOriginal"] == "2026:05:01 14:00:00"
    assert "ExifIFD:OffsetTimeOriginal" not in tags["kept.jpg"]
    assert tags["missing.jpg"]["ExifIFD:DateTimeOriginal"] == "2024:06:18 12:00:00"
    assert tags["missing.jpg"]["ExifIFD:OffsetTimeOriginal"] == "+00:00"
    assert tags["kept.jpg"]["IFD0:ImageDescription"].replace("\r\n", "\n") == TAKEOUT["description"]
    assert tags["kept.jpg"]["GPS:GPSLatitude"] == pytest.approx(48.8584)


def test_takeout_dates_fill_only_what_is_missing(tmp_path, needs_exiftool):
    def tags_for(name, details, timestamp="1718712000"):
        exif = Image.Exif()
        exif[0x8769] = details
        src = tmp_path / name
        picture().save(src, exif=exif.tobytes())
        src.with_name(f"{name}.json").write_text(json.dumps(
            {"title": name, "photoTakenTime": {"timestamp": timestamp}}), encoding="utf-8")
        result = convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jpeg", dpi=(300, 300)))
        assert result.success, result.error
        tags = read_tags([result.dst])[result.dst.name]
        return tags.get("ExifIFD:DateTimeOriginal"), tags.get("ExifIFD:CreateDate")

    taken, scanned = "2024:06:18 12:00:00", "2026:05:01 14:00:00"
    assert tags_for("scanned.jpg", {0x9004: scanned}) == (taken, scanned)
    assert tags_for("zeros.jpg", {0x9003: "0000:00:00 00:00:00"}) == (taken, taken)
    assert tags_for("blank.jpg", {0x9003: "    :  :     :  :  "}) == (taken, taken)
    assert tags_for("old.jpg", {}, "-86400") == ("1969:12:31 00:00:00",) * 2
    # ExifTool ends its answers with a line that looks like this.
    for number in range(1, 4):
        assert tags_for(f"{{ready{number}}}.jpg", {}) == (taken, taken)


def test_exiftool_answers_after_a_flood_of_warnings(needs_exiftool):
    missing = [f"missing-{number}-{'x' * 60}.jpg" for number in range(1500)]
    answer = imgconverter._run_exiftool(["-j", *missing], timeout=20)
    assert answer.returncode == 1
    assert answer.stderr.count("File not found") == 1500
    assert imgconverter._run_exiftool(["-ver"], timeout=20).stdout.strip()


@pytest.mark.parametrize("sidecar", [
    {"title": "x", "photoTakenTime": "yesterday"},
    {"title": "x", "photoTakenTime": {"timestamp": "soon"}},
    {"title": "x", "geoData": {"latitude": "north", "longitude": None}},
])
def test_odd_takeout_values_do_not_stop_a_conversion(tmp_path, exiftool, sidecar):
    src = tmp_path / "photo.png"
    picture().save(src)
    (tmp_path / "photo.png.json").write_text(json.dumps(sidecar), encoding="utf-8")
    assert convert_file(src, tmp_path / "out", opts=ConvertOptions(fmt="jpeg")).success


def test_old_thumbnail_is_not_carried_over(tmp_path, exiftool):
    """The stored preview shows the picture before a crop, blur or watermark."""
    thumb = io.BytesIO()
    picture((40, 30)).save(thumb, "JPEG")
    data = bytearray(full_exif(1)[6:])
    (first,) = struct.unpack_from("<I" if data[:2] == b"II" else ">I", data, 4)
    order = "<" if data[:2] == b"II" else ">"
    (count,) = struct.unpack_from(order + "H", data, first)
    second = len(data) + len(data) % 2
    data += bytes(second - len(data))
    struct.pack_into(order + "I", data, first + 2 + 12 * count, second)
    data += struct.pack(order + "H", 3)
    data += struct.pack(order + "HHIHH", 0x0103, 3, 1, 6, 0)
    data += struct.pack(order + "HHII", 0x0201, 4, 1, second + 2 + 36 + 4)
    data += struct.pack(order + "HHII", 0x0202, 4, 1, len(thumb.getvalue()))
    data += struct.pack(order + "I", 0) + thumb.getvalue()
    src = tmp_path / "photo.jpg"
    picture().save(src, exif=b"Exif\0\0" + bytes(data))
    assert thumb.getvalue()[-200:] in src.read_bytes()
    result = convert_file(src, tmp_path / "out", opts=ConvertOptions(
        fmt="jpeg", resize_mode="scale", resize_value=50))
    assert result.success, result.error
    assert thumb.getvalue()[-200:] not in result.dst.read_bytes()
    with Image.open(result.dst) as image:
        assert image.getexif()[0x8298] == COPYRIGHT


def nikon_note(place: bytes) -> bytes:
    """A Nikon maker note: its own TIFF header and one LocationInfo entry."""
    value = b"\1" + place[:3].ljust(3, b"\0") + b"\0" + place[3:].ljust(70, b"\0")
    directory = struct.pack("<HHHII", 1, 0x39, 7, len(value), 26) + bytes(4)
    return b"Nikon\0\x02\x10\0\0" + b"II*\0" + struct.pack("<I", 8) + directory + value


@pytest.mark.parametrize("make, note, kept", [
    ("samsung", b"\x07\0" + b"\x30\0" + b"Old Harbor Cafe", False),
    ("NIKON CORPORATION", nikon_note(b"PLOld Harbor Cafe"), False),
    ("NIKON CORPORATION", nikon_note(b""), True),
    ("Canon", b"lens data", True),
], ids=["samsung", "nikon place", "nikon no place", "canon"])
def test_gps_stripping_covers_place_names_in_maker_notes(tmp_path, make, note, kept):
    exif = Image.Exif()
    exif[0x010F] = make
    exif.get_ifd(0x8769)[0x927C] = note
    src = tmp_path / "photo.jpg"
    picture().save(src, exif=exif)
    for number, options in enumerate((ConvertOptions(fmt="jpeg", dpi=(300, 300)),
                                      ConvertOptions(fmt="jpeg", recompress_lossless=True))):
        options = dataclasses.replace(options, strip_fields=frozenset({"gps"}))
        result = convert_file(src, tmp_path / f"out{number}", opts=options)
        assert result.success, result.error
        data = result.dst.read_bytes()
        assert b"Harbor" not in data
        assert (note[:9] in data) is kept


def test_stray_bytes_behind_the_photoshop_block_keep_the_caption():
    records = iptc_record(120, CAPTION) + iptc_record(90, CITY)
    block = photoshop_resource(0x0404, records)
    clean = imgconverter._strip_photoshop_block(block + b"stray", frozenset({"gps"}))
    assert CAPTION.encode() in clean and CITY.encode() not in clean and b"stray" not in clean


FAKE_EXIFTOOL = """
import sys
asked = open(sys.argv[1], "a", encoding="utf-8")
arguments = []
for raw in sys.stdin.buffer:
    line = raw.decode("utf-8").rstrip("\\r\\n")
    if not line.startswith("-execute"):
        arguments.append(line)
        continue
    number = line[len("-execute"):]
    asked.write(" ".join(arguments) + "\\n")
    asked.flush()
    answer = "13.67\\n" if arguments[:1] == ["-ver"] else ""
    sys.stdout.write(answer + "{ready" + number + "}\\n")
    sys.stdout.flush()
    sys.stderr.write("{done" + number + ":0}\\n")
    sys.stderr.flush()
    arguments = []
"""


@pytest.mark.skipif(os.name != "nt", reason="the stand-in ExifTool is a Windows command file")
def test_exiftool_older_than_13_68_is_never_given_a_photo(tmp_path, monkeypatch):
    asked = tmp_path / "asked.txt"
    script = tmp_path / "fake_exiftool.py"
    script.write_text(FAKE_EXIFTOOL, encoding="utf-8")
    command = tmp_path / "exiftool.cmd"
    command.write_text(f'@"{sys.executable}" "{script}" "{asked}"\n', encoding="utf-8")
    imgconverter._close_idle_exiftool()
    monkeypatch.setattr(imgconverter, "EXIFTOOL_PATH", str(command))
    monkeypatch.setattr(imgconverter, "HAS_EXIFTOOL", True)
    monkeypatch.setattr(imgconverter, "_exiftool_refused", None)
    src = tmp_path / "photo.jpg"
    exif = Image.Exif()
    exif[0x0110] = "Secret X100"
    Image.new("RGB", (40, 30), "teal").save(src, exif=exif)

    result = imgconverter.convert_file(
        src, tmp_path / "out", opts=imgconverter.ConvertOptions(fmt="png"))

    assert result.success
    assert "-tagsFromFile" not in asked.read_text(encoding="utf-8")
    assert [note for note in result.warnings if "copied without ExifTool" in note and "13.68" in note]


def test_png_text_chunks_survive_png_output_and_go_with_strip(tmp_workdir, exiftool):
    """tEXt, zTXt and iTXt come through PNG to PNG as stored; strip removes them."""
    import imgconverter
    from PIL import Image, PngImagePlugin

    info = PngImagePlugin.PngInfo()
    info.add_text("parameters", "a lighthouse at dusk, Steps: 30")
    info.add_text("Comment", "scanned in 1998 " * 20, zip=True)
    info.add_itxt("workflow", '{"nodes": [{"id": 1, "type": "KSampler"}]}', zip=True)
    src = tmp_workdir / "render.png"
    Image.new("RGB", (64, 48), (200, 120, 40)).save(src, pnginfo=info)
    stored = imgconverter._png_text_chunks(src)
    assert [kind for kind, _data in stored] == [b"tEXt", b"zTXt", b"iTXt"]

    result = convert_file(src, tmp_workdir / "out", fmt="png", sepia=True)
    assert result.success, result.error
    assert imgconverter._png_text_chunks(result.dst) == stored

    result = convert_file(src, tmp_workdir / "bare", fmt="png", sepia=True, preserve_metadata=False)
    assert result.success, result.error
    assert imgconverter._png_text_chunks(result.dst) == []

    result = convert_file(src, tmp_workdir / "web", fmt="webp")
    assert result.success, result.error
    assert any("can't store PNG text (Comment, parameters, workflow)" in w for w in result.warnings)


@pytest.mark.skipif(not HAS_JXL, reason="pillow-jxl-plugin isn't installed")
def test_xmp_in_a_jpeg_xl_source_is_read_without_exiftool(tmp_path, monkeypatch):
    """The plugin doesn't hand the packet over, so it's read from the file's own boxes."""
    monkeypatch.setattr(imgconverter, "HAS_EXIFTOOL", False)
    packet = (b'<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?><x:xmpmeta xmlns:x="adobe:ns:meta/">'
              b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:Description rdf:about="" '
              b'xmlns:dc="http://purl.org/dc/elements/1.1/" dc:title="Harbour at dusk"/></rdf:RDF></x:xmpmeta>'
              b'<?xpacket end="w"?>')
    source = tmp_path / "photo.jxl"
    Image.new("RGB", (32, 24), "teal").save(source, "JXL", xmp=packet)

    result = convert_file(source, tmp_path / "out", opts=ConvertOptions(fmt="jpeg"))
    assert result.success, result.error
    with Image.open(result.dst) as out:
        assert b"Harbour at dusk" in out.info["xmp"]

    # The same box Brotli-compressed can't be unpacked here, and the log says so.
    data = source.read_bytes()
    at = data.index(b"xml ")
    size = int.from_bytes(data[at - 4:at], "big")
    packed = tmp_path / "packed.jxl"
    # 0x06 is a complete Brotli stream that unpacks to nothing.
    packed.write_bytes(data[:at - 4] + (13).to_bytes(4, "big") + b"brobxml \x06" + data[at - 4 + size:])
    result = convert_file(packed, tmp_path / "out", opts=ConvertOptions(fmt="jpeg"))
    assert result.success, result.error
    assert any("Brotli" in warning for warning in result.warnings)
    with Image.open(result.dst) as out:
        assert "xmp" not in out.info


STUCK_EXIFTOOL = r'''
import os
import sys
import time

with open(os.environ["FAKE_EXIFTOOL_PID"], "w") as pid:
    pid.write(str(os.getpid()))
answered = False
marker = ""
for raw in sys.stdin.buffer:
    line = raw.decode("utf-8").strip()
    if line.startswith("{done"):
        marker = line
    elif line.startswith("-execute"):
        if answered:
            time.sleep(3600)  # stuck, the way a wedged ExifTool is
        number = line[len("-execute"):]
        sys.stdout.write("13.70\n{ready%s}\n" % number)
        sys.stdout.flush()
        sys.stderr.write(marker.replace("${status}", "0") + "\n")
        sys.stderr.flush()
        answered = True
'''


def _process_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    import ctypes
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def test_a_stuck_exiftool_behind_a_wrapper_ends_on_time(tmp_path, monkeypatch):
    fake = tmp_path / "fake_exiftool.py"
    fake.write_text(STUCK_EXIFTOOL, encoding="utf-8")
    pid_file = tmp_path / "pid"
    monkeypatch.setenv("FAKE_EXIFTOOL_PID", str(pid_file))
    if os.name == "nt":
        wrapper = tmp_path / "exiftool.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{fake}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "exiftool"
        wrapper.write_text(f'#!/bin/sh\n"{sys.executable}" "{fake}" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    monkeypatch.setattr(imgconverter, "EXIFTOOL_PATH", str(wrapper))

    tool = imgconverter._ExifTool()
    child = int(pid_file.read_text())
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        tool.ask(["-ver"], 1)
    assert time.monotonic() - started < 3
    tool.close()
    deadline = time.monotonic() + 2
    while _process_alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _process_alive(child)
