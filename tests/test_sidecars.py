"""Tests for sidecar companion outputs (Live Photo, depth map, HDR gain map)."""
import json
import types

import pytest

import imgconverter
from imgconverter import (
    _build_parser,
    _finalize_metadata_report,
    _run_cli,
    ConvertResult,
    convert_file,
    EXIT_OK,
    METADATA_KINDS,
)


def test_live_photo_mov_paired_through_conversion(rgb_image, tmp_workdir):
    """A sibling .MOV next to source should be copied next to the converted still."""
    src = tmp_workdir / "IMG_0001.bmp"
    rgb_image.save(src)
    mov = tmp_workdir / "IMG_0001.mov"
    mov.write_bytes(b"\x00\x00\x00\x14ftypqt  ")  # minimal MOV header bytes

    out_dir = tmp_workdir / "out"
    result = convert_file(src, out_dir, fmt="png")
    assert result.success

    # The mov should land next to the converted png with the same stem.
    sidecar = result.dst.with_suffix(".mov")
    assert sidecar.exists(), (
        f"Live Photo sidecar not copied: {sidecar} missing. "
        f"Out dir contents: {list(out_dir.iterdir())}"
    )
    assert sidecar.read_bytes().startswith(b"\x00\x00\x00\x14ftyp")
    assert any("live-photo" in w for w in result.warnings), (
        f"expected 'live-photo' warning; got {result.warnings}"
    )


def test_no_mov_no_sidecar(rgb_image, tmp_workdir):
    """No sibling MOV -> no sidecar, no warning."""
    src = tmp_workdir / "plain.bmp"
    rgb_image.save(src)
    out_dir = tmp_workdir / "out"
    result = convert_file(src, out_dir, fmt="png")
    assert result.success
    assert not any("live-photo" in w for w in result.warnings)


def test_metadata_report_records_provenance_drop(rgb_image, tmp_workdir):
    src = tmp_workdir / "signed.bmp"
    rgb_image.save(src)
    with src.open("ab") as fp:
        fp.write(b"\nimgconverter-test-c2pa-marker\n")

    out_dir = tmp_workdir / "out"
    report = tmp_workdir / "report.json"
    args = _build_parser().parse_args([
        "--input", str(src),
        "--output", str(out_dir),
        "--format", "png",
        "--report", str(report),
    ])

    with pytest.raises(SystemExit) as exc:
        _run_cli(args)

    assert exc.value.code == EXIT_OK
    data = json.loads(report.read_text(encoding="utf-8"))
    metadata = data["files"][0]["metadata"]
    assert set(METADATA_KINDS).issubset(metadata["before"])
    assert metadata["before"]["c2pa"] is True
    assert metadata["after"]["c2pa"] is False
    assert "c2pa" in metadata["dropped"]
    assert any("metadata dropped: c2pa" in w for w in data["files"][0]["warnings"])


def test_c2pa_sdk_only_verifier_runs_without_c2patool(tmp_workdir, monkeypatch):
    src = tmp_workdir / "sdk-only.jpg"
    src.write_bytes(b"fake-image-with-c2pa-marker")
    called = []

    def fake_verify(path):
        called.append(path)
        return {"status": "verified", "manifest_count": 1}

    monkeypatch.setattr(imgconverter, "HAS_C2PA_PYTHON", True)
    monkeypatch.setattr(imgconverter, "C2PATOOL_PATH", None)
    monkeypatch.setattr(imgconverter, "_verify_c2pa", fake_verify)
    result = ConvertResult(src=src, size_before=src.stat().st_size)
    result.metadata_report = {
        "before": {**{kind: False for kind in METADATA_KINDS}, "c2pa": True},
    }

    _finalize_metadata_report(
        result,
        {kind: False for kind in METADATA_KINDS},
        preserve_metadata=True,
        src=src,
    )

    assert called == [src]
    assert result.metadata_report["c2pa_verification"] == {
        "status": "verified",
        "manifest_count": 1,
    }


def test_c2pa_tool_fallback_still_verifies_without_sdk(tmp_workdir, monkeypatch):
    src = tmp_workdir / "tool-only.jpg"
    src.write_bytes(b"fake-image-with-c2pa-marker")
    called = []

    def fake_verify(path):
        called.append(path)
        return {"status": "invalid", "error": "test"}

    monkeypatch.setattr(imgconverter, "HAS_C2PA_PYTHON", False)
    monkeypatch.setattr(imgconverter, "C2PATOOL_PATH", "c2patool")
    monkeypatch.setattr(imgconverter, "_verify_c2pa", fake_verify)
    result = ConvertResult(src=src, size_before=src.stat().st_size)
    result.metadata_report = {
        "before": {**{kind: False for kind in METADATA_KINDS}, "c2pa": True},
    }

    _finalize_metadata_report(
        result,
        {kind: False for kind in METADATA_KINDS},
        preserve_metadata=True,
        src=src,
    )

    assert called == [src]
    assert result.metadata_report["c2pa_verification"] == {
        "status": "invalid",
        "error": "test",
    }


def test_c2pa_tool_rejects_invalid_validation_state(tmp_workdir, monkeypatch):
    src = tmp_workdir / "tampered.jpg"
    src.write_bytes(b"fake-image-with-c2pa-marker")
    monkeypatch.setattr(imgconverter, "C2PATOOL_PATH", "c2patool")
    monkeypatch.setattr(imgconverter.subprocess, "run", lambda *_args, **_kwargs: types.SimpleNamespace(
        returncode=0,
        stdout=json.dumps({"validation_state": "Invalid", "manifests": {}}),
        stderr="",
    ))

    result = imgconverter._verify_c2pa_tool(src)

    assert result == {"status": "invalid", "error": "invalid"}


def test_exiftool_copy_resets_orientation_after_pixel_transpose(tmp_workdir, monkeypatch):
    src = tmp_workdir / "source.jpg"
    dst = tmp_workdir / "output.jpg"
    calls = []
    monkeypatch.setattr(imgconverter, "HAS_EXIFTOOL", True)
    monkeypatch.setattr(imgconverter, "EXIFTOOL_PATH", "exiftool")

    def fake_run(arguments, **_kwargs):
        calls.append(arguments)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(imgconverter, "_run_exiftool", fake_run)
    ok, _message = imgconverter._run_exiftool_copy(src, dst)

    assert ok
    # Without the "#" ExifTool matches "1" against its text values and stores
    # "Rotate 180".
    assert "-IFD0:Orientation#=1" in calls[0]


def test_verify_quality_uses_distorted_then_reference_and_nested_metrics(tmp_workdir, monkeypatch):
    src = tmp_workdir / "source.jpg"
    dst = tmp_workdir / "output.jpg"
    calls = []
    monkeypatch.setattr(imgconverter, "BUTTERAUGLI_PATH", None)
    monkeypatch.setattr(imgconverter, "HAS_FQM", True)
    monkeypatch.setattr(imgconverter, "_QUALITY_WARNING_EMITTED", False)

    def fake_run(command, **_kwargs):
        calls.append(command)
        return types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "global": {
                    "psnr": {"psnr_avg": {"average": 42.5}},
                    "ssim": {"ssim_avg": {"average": 0.9876}},
                },
            }),
            stderr="",
        )

    monkeypatch.setattr(imgconverter.subprocess, "run", fake_run)
    line = imgconverter._verify_quality(src, dst)

    assert line == "ffmpeg-quality-metrics: PSNR=42.50dB SSIM=0.9876"
    assert calls[0][1:3] == [str(dst), str(src)]
    assert calls[0][-3:] == ["-m", "psnr", "ssim"]


def test_c2pa_loads_its_own_library_not_one_in_the_working_directory(tmp_path):
    """A loadable file named like c2pa's native library where the app starts is never loaded."""
    import _ctypes
    import importlib.util
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    spec = importlib.util.find_spec("c2pa")
    if spec is None:
        pytest.skip("c2pa-python isn't installed")
    for name in ("c2pa_c.dll", "libc2pa_c.so", "libc2pa_c.dylib"):
        shutil.copy(_ctypes.__file__, tmp_path / name)
    code = ("import os, sys, imgconverter; "
            "print(imgconverter.HAS_C2PA_PYTHON, os.getcwd() == sys.argv[1], sys.modules['c2pa.c2pa']._lib._name)")
    env = {**os.environ, "PYTHONPATH": str(Path(imgconverter.__file__).parent), "QT_QPA_PLATFORM": "offscreen"}
    run = subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=tmp_path,
                         env=env, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stderr[-2000:]
    loaded, same_cwd, library = run.stdout.strip().split(" ", 2)
    assert loaded == "True" and same_cwd == "True"
    assert Path(library).resolve().is_relative_to(Path(spec.origin).resolve().parent)


def test_c2pa_verification_skips_when_no_verifier(tmp_workdir, monkeypatch):
    src = tmp_workdir / "unverified.jpg"
    src.write_bytes(b"fake-image-with-c2pa-marker")

    def fail_verify(path):
        raise AssertionError(f"unexpected verification for {path}")

    monkeypatch.setattr(imgconverter, "HAS_C2PA_PYTHON", False)
    monkeypatch.setattr(imgconverter, "C2PATOOL_PATH", None)
    monkeypatch.setattr(imgconverter, "_verify_c2pa", fail_verify)
    result = ConvertResult(src=src, size_before=src.stat().st_size)
    result.metadata_report = {
        "before": {**{kind: False for kind in METADATA_KINDS}, "c2pa": True},
    }

    _finalize_metadata_report(
        result,
        {kind: False for kind in METADATA_KINDS},
        preserve_metadata=True,
        src=src,
    )

    assert "c2pa_verification" not in result.metadata_report


def test_adjacent_xmp_sidecar_ingested(rgb_image, tmp_workdir):
    """An adjacent .xmp sidecar should be ingested into meta during conversion."""
    src = tmp_workdir / "photo.bmp"
    rgb_image.save(src)
    xmp_path = tmp_workdir / "photo.xmp"
    xmp_path.write_text(
        '<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '</rdf:RDF></x:xmpmeta><?xpacket end="w"?>',
        encoding="utf-8",
    )
    out_dir = tmp_workdir / "out"
    result = convert_file(src, out_dir, fmt="png")
    assert result.success
    assert any("sidecar-import" in w and "xmp" in w.lower() for w in result.warnings)


def test_adjacent_google_photos_json_ingested(rgb_image, tmp_workdir):
    """A Google Photos JSON sidecar should be detected and ingested."""
    src = tmp_workdir / "IMG_001.bmp"
    rgb_image.save(src)
    gp_path = tmp_workdir / "IMG_001.bmp.json"
    gp_path.write_text(json.dumps({
        "title": "My Photo",
        "photoTakenTime": {"timestamp": "1718712000"},
    }), encoding="utf-8")
    out_dir = tmp_workdir / "out"
    result = convert_file(src, out_dir, fmt="png")
    assert result.success
    assert any("Google Photos" in w for w in result.warnings)


@pytest.mark.parametrize("photo, sidecar", [
    ("a.jpg", "a.jpg.supplemental-metadata.json"),
    ("a.jpg", "a.jpg.supplemental-m.json"),
    ("a.jpg", "a.jpg.suppl.json"),
    ("a(2).jpg", "a.jpg.supplemental-metadata(2).json"),
    ("a.jpg", "a.jpg.json"),
    ("a.jpg", "a.json"),
    ("b.jpg", "b.json"),
    ("c.jpg", "c.jpg.supplemental-metadata.json"),
])
def test_takeout_sidecars_are_found_under_current_names(tmp_workdir, photo, sidecar):
    from imgconverter import ConvertResult

    src = tmp_workdir / photo
    src.write_bytes(b"")
    # b.json describes b.png, so it isn't b.jpg's. c's sidecar carries the name the
    # photo had before Takeout shortened it, and is still c's.
    title = {"b.jpg": "b.png", "c.jpg": "c with its long original name.jpg"}.get(photo, "a.jpg")
    (tmp_workdir / sidecar).write_text(json.dumps({
        "title": title, "photoTakenTime": {"timestamp": "1718712000"},
    }), encoding="utf-8")
    result = ConvertResult(src=src)
    meta = imgconverter._ingest_adjacent_sidecars(src, {}, result)
    if photo == "b.jpg":
        assert "_gp_timestamp" not in meta
        assert any("describes b.png" in w for w in result.warnings)
    else:
        assert meta["_gp_timestamp"] == 1718712000, result.warnings
